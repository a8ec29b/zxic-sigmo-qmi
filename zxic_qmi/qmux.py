"""QMUX request parsing and UIM response encoding."""
import struct
import logging
from dataclasses import dataclass

from .uim import Malformed, PINError, Unsupported
from .control import ControlError


@dataclass(frozen=True)
class Request:
    service: int
    client: int
    transaction: int
    message: int
    tlvs: dict

    @classmethod
    def parse(cls, frame):
        if len(frame) < 12 or frame[0] != 1 or len(frame) != int.from_bytes(frame[1:3], 'little') + 1 or frame[3] != 0:
            raise Malformed()
        service, client = frame[4:6]
        fmt = '<BBHH' if service == 0 else '<BHHH'
        size = struct.calcsize(fmt)
        if len(frame) < 6 + size:
            raise Malformed()
        kind, transaction, message, length = struct.unpack_from(fmt, frame, 6)
        payload = frame[6 + size:]
        if kind != 0 or len(payload) != length:
            raise Malformed()
        tlvs = {}
        while payload:
            if len(payload) < 3:
                raise Malformed()
            tag, length = struct.unpack_from('<BH', payload)
            if len(payload) < 3 + length or tag in tlvs:
                raise Malformed()
            tlvs[tag] = payload[3:3 + length]
            payload = payload[3 + length:]
        return cls(service, client, transaction, message, tlvs)

    def response(self, values=(), error=0):
        result = struct.pack('<HH', int(error != 0), error)
        payload = b''.join(struct.pack('<BH', tag, len(value)) + value for tag, value in [(2, result), *values])
        fmt = '<BBHH' if self.service == 0 else '<BHHH'
        body = struct.pack(fmt, 1 if self.service == 0 else 2, self.transaction, self.message, len(payload)) + payload
        return struct.pack('<BHBBB', 1, len(body) + 5, 0x80, self.service, self.client) + body


def translate(frame, uim, dms=None, control=None, nas=None, cat=None, wms=None, wds=None, wda=None):
    request = Request.parse(frame)
    try:
        if request.service == 0 and control is not None:
            values = control.request(request.message, request.tlvs)
        elif request.service == 0x0B:
            values = (uim.register_events(request.client, request.tlvs) if request.message == 0x2E
                      else uim.request(request.message, request.tlvs, client=request.client))
        elif request.service == 0x03 and nas is not None:
            values = (nas.register_events(request.client, request.tlvs) if request.message == 0x03
                      else nas.request(request.message, request.tlvs))
        elif request.service == 0x02 and dms is not None:
            values = dms.request(request.message, request.tlvs)
        elif request.service == 0x0A and cat is not None:
            values = cat.request(request.client, request.message, request.tlvs)
        elif request.service == 0x05 and wms is not None:
            values = wms.request(request.client, request.message, request.tlvs)
        elif request.service == 0x01 and wds is not None:
            values = wds.request(request.client, request.message, request.tlvs)
        elif request.service == 0x1A and wda is not None:
            values = wda.request(request.message, request.tlvs)
        else:
            raise Unsupported()
        return request.response(values)
    except (KeyError, ValueError, Malformed):
        return request.response(error=1)
    except Unsupported:
        return request.response(error=94)
    except PINError as error:
        return request.response(error=error.code)
    except ControlError as error:
        return request.response(error=error.code)
    except RuntimeError as error:
        logging.warning('QMI service 0x%02x message 0x%04x: %s', request.service, request.message, error)
        return request.response(error=3)
