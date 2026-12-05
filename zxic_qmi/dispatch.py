"""Keep a card's segmented eUICC response together across QMI requests."""
import struct
import time
import logging
from concurrent.futures import ThreadPoolExecutor

from .qmux import Request, translate
from .uim import Malformed, Unsupported


class Dispatcher:
    def __init__(self, uim, dms, control, nas, clock=time.monotonic, cat=None, wms=None, scan=None, voice=None, wds=None, wda=None):
        self.uim, self.dms, self.control, self.nas = uim, dms, control, nas
        self.cat = cat
        self.wms = wms
        self.scan = scan
        self.voice = voice
        self.wds = wds
        self.wda = wda
        self.clock = clock
        self.queue = []
        self.pending = None
        self.deadline = None
        self.wds_executor = ThreadPoolExecutor(max_workers=1) if wds is not None else None
        self.wds_start = None

    def shutdown(self):
        if self.wds_executor is not None:
            self.wds_executor.shutdown(wait=True)

    def wds_busy(self):
        return self.wds_start is not None

    @staticmethod
    def conflicts_with_wds_start(req):
        if req.service in (1, 5, 10, 11, 0x1a):
            return True
        if req.service == 0:
            return req.message not in (0x21, 0x22, 0x27)
        return ((req.service == 2 and req.message == 0x2e) or
                (req.service == 3 and req.message in (0x21, 0x22, 0x23, 0x33)))

    def blocked(self, req):
        if self.wds_busy() and self.conflicts_with_wds_start(req):
            return True
        if self.scan is not None and self.scan.request is not None:
            return req.service == 1 or (req.service == 0 and req.message == 0x23 and
                                        req.tlvs.get(1, b'')[:1] == b'\x01')
        return False

    def submit(self, frame):
        try:
            request = Request.parse(frame)
        except Malformed:
            logging.warning('discarding malformed QMI frame')
            return self.drain()
        self.queue.append((frame, request))
        return self.drain()

    def timeout(self):
        if self.pending is None:
            return None
        return max(0, self.deadline - self.clock())

    def drain(self):
        replies = self.scan.poll() if self.scan else []
        if self.voice:
            replies.extend(self.voice.poll())
        if self.wds_start is not None and self.wds_start.done():
            future, self.wds_start = self.wds_start, None
            try:
                replies.append(future.result())
            except Exception:
                logging.exception('WDS start worker failed')
                replies.append(self.wds_start_request.response(error=3))
        if self.pending is not None and self.timeout() == 0:
            self.pending, self.deadline = None, None
        while self.queue:
            index = next((i for i, (_, req) in enumerate(self.queue)
                          if (self.pending is None or self.is_continuation(req)) and
                          not self.blocked(req)), None)
            if index is None:
                break
            frame, req = self.queue.pop(index)
            if (self.control is not None and req.service in self.control.clients and
                    req.client not in self.control.clients[req.service]):
                replies.append(req.response(error=7))
                continue
            is_wds_close = (req.service == 0 and req.message == 0x23 and
                            req.tlvs.get(1, b'')[:1] == b'\x01')
            if self.wds_executor is not None and ((req.service == 1 and req.message in (0x20, 0x21)) or is_wds_close):
                self.wds_start_request = req
                self.wds_start = self.wds_executor.submit(
                    translate, frame, self.uim, self.dms, self.control, self.nas,
                    self.cat, self.wms, self.wds, self.wda)
                continue
            if req.service == 9 and self.voice is not None:
                try:
                    response = self.voice.request(req)
                    if response is not None:
                        replies.append(response)
                except Unsupported:
                    replies.append(req.response(error=94))
                except (Malformed, KeyError, ValueError):
                    replies.append(req.response(error=1))
                except RuntimeError as error:
                    logging.warning('QMI Voice message 0x%04x: %s', req.message, error)
                    replies.append(req.response(error=3))
                continue
            if req.service == 3 and req.message in (0x21, 0x22, 0x23, 0x33) and self.scan is not None:
                try:
                    self.scan.start(req)
                except Unsupported:
                    replies.append(req.response(error=94))
                except (Malformed, ValueError):
                    replies.append(req.response(error=1))
                except (OSError, RuntimeError):
                    replies.append(req.response(error=3))
                continue
            response = translate(frame, self.uim, self.dms, self.control, self.nas, self.cat, self.wms, self.wds, self.wda)
            replies.append(response)
            if (self.scan is not None and self.scan.request is not None and
                    self.scan.request.client not in self.control.clients[3]):
                self.scan.abandon()
            if self.pending is not None:
                self.pending, self.deadline = None, None
            channel = self.euicc_channel(req)
            if channel is not None and self.more_response(response):
                self.pending = (req.client, channel)
                self.deadline = self.clock() + 2
        return replies

    def euicc_channel(self, req):
        if req.service != 0x0B or req.message != 0x3B:
            return None
        channel = req.tlvs.get(0x10, b'')
        if len(channel) != 1 or channel[0] not in self.uim.euicc_channels:
            return None
        return channel[0]

    def is_continuation(self, req):
        if (req.client, self.euicc_channel(req)) != self.pending:
            return False
        apdu = req.tlvs.get(0x02, b'')
        return len(apdu) >= 4 and apdu[3] == 0xC0

    @staticmethod
    def more_response(response):
        payload = response[13:]
        while payload:
            tag, length = struct.unpack_from('<BH', payload)
            value, payload = payload[3:3 + length], payload[3 + length:]
            if tag == 0x10:
                return len(value) >= 4 and value[-2] in (0x61, 0x9F)
        return False
