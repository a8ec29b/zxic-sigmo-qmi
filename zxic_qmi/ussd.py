"""Experimental QMI Voice to AT+CUSD adapter."""
import csv
import logging
import queue
import re
import struct

from .uim import Malformed, Unsupported
from .usb_at import ATCommandError


# Only characters with the same representation in GSM's default alphabet and
# ASCII are accepted until the modem's character-set conversion is verified.
_COMMON = frozenset(' !"#%&\'()*+,-./0123456789:;<=>?ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz')


def at_request(value):
    """Translate a QMI Voice USSD payload into a conservative AT request."""
    if len(value) < 2 or not 1 <= value[1] <= 182 or len(value) != value[1] + 2:
        raise Malformed()
    if value[0] != 1:
        raise Unsupported()
    try:
        text = value[2:].decode('ascii')
    except UnicodeDecodeError as error:
        raise Malformed() from error
    if not all(char in _COMMON and char != '"' for char in text):
        raise Unsupported()
    return f'AT+CUSD=1,"{text}",15'


def parse_notification(line):
    """Return status, raw text and DCS; leave DCS decoding to the caller."""
    if not line.startswith('+CUSD:'):
        raise ValueError('not a CUSD notification')
    fields = next(csv.reader([line[6:].strip()], skipinitialspace=True, strict=True))
    if not 1 <= len(fields) <= 3 or not re.fullmatch(r'[0-5]', fields[0].strip()):
        raise ValueError('invalid CUSD status')
    status = int(fields[0])
    text = fields[1] if len(fields) >= 2 else None
    if len(fields) == 3:
        if not re.fullmatch(r'\d+', fields[2].strip()) or int(fields[2]) > 255:
            raise ValueError('invalid CUSD data coding scheme')
        dcs = int(fields[2])
    else:
        dcs = None
    return status, text, dcs


class VoiceUSSD:
    """QMI USSD session state, driven by AT notifications and a monotonic clock."""

    def __init__(self, at, clock):
        self.at = at
        self.clock = clock
        self.notifications = queue.SimpleQueue()
        self.clients = set()
        self.pending = None
        self.deadline = None
        self.waiting = False
        self.uncertain = False
        self.owner = None
        self.out = []

    @staticmethod
    def indication(client, message, values=()):
        payload = b''.join(struct.pack('<BH', tag, len(value)) + value for tag, value in values)
        body = struct.pack('<BHHH', 4, 0, message, len(payload)) + payload
        return struct.pack('<BHBBB', 1, len(body) + 5, 0x80, 9, client) + body

    def event(self, message, values=()):
        self.out.extend(self.indication(client, message, values) for client in self.clients)

    def request(self, req):
        from .uim import _one
        if req.message == 3:
            if set(req.tlvs) != {0x16}:
                raise Unsupported()
            enabled = _one(req.tlvs[0x16])
            if enabled not in (0, 1):
                raise Malformed()
            if enabled:
                self.clients.add(req.client)
            else:
                self.clients.discard(req.client)
            return req.response()
        if req.message in (0x3a, 0x3b):
            if set(req.tlvs) != {1}:
                raise Malformed()
            command = at_request(req.tlvs[1])
            if (self.pending or self.uncertain or
                    (req.message == 0x3a and (self.waiting or self.owner is not None)) or
                    (req.message == 0x3b and not self.waiting)):
                raise RuntimeError('USSD session is not ready for this request')
            if req.message == 0x3b and self.owner is not None and self.owner != req.client:
                raise RuntimeError('USSD session belongs to another client')
            previous_owner = self.owner
            self.owner = req.client
            if req.message == 0x3a:
                self.pending = req
                self.deadline = self.clock() + 25
            try:
                self.at.at(command)
            except ATCommandError:
                if req.message == 0x3a:
                    self.pending = self.deadline = None
                self.owner = previous_owner
                raise
            except RuntimeError:
                if req.message == 0x3a:
                    self.pending = self.deadline = None
                self.uncertain = True
                raise
            self.waiting = False
            if req.message == 0x3b:
                self.deadline = self.clock() + 25
                return req.response()
            return None
        if req.message == 0x3c:
            if req.tlvs:
                raise Malformed()
            if not self.uncertain and self.owner is not None and self.owner != req.client:
                raise RuntimeError('USSD session belongs to another client')
            self.at.at('AT+CUSD=2')
            while not self.notifications.empty():
                self.notifications.get()
            if self.pending:
                self.out.append(self.pending.response(error=3))
            self.pending = self.deadline = None
            self.waiting = self.uncertain = False
            self.owner = None
            return req.response()
        raise Unsupported()

    def release(self, client):
        self.clients.discard(client)
        self.out = [frame for frame in self.out if frame[5] != client]
        if self.owner == client:
            self.pending = self.deadline = None
            self.waiting = False
            self.uncertain = True
            self.owner = None

    def poll(self):
        while not self.notifications.empty():
            line = self.notifications.get()
            try:
                status, text, dcs = parse_notification(line)
                if status in (0, 1):
                    if self.uncertain:
                        logging.warning('discarding USSD notification after an uncertain request')
                        continue
                    if text is None or dcs != 15 or not all(c in _COMMON for c in text):
                        raise ValueError(f'unverified CUSD response encoding (status={status}, dcs={dcs}, length={len(text) if text is not None else None})')
                    data = text.encode('ascii')
                    if len(data) > 182:
                        raise ValueError('CUSD response too long')
                    value = bytes((1, len(data))) + data
                    if self.pending:
                        self.out.append(self.pending.response([(0x12, value)]))
                        self.pending = self.deadline = None
                    if status == 1:
                        self.event(0x3e, [(1, b'\x02'), (0x10, value)])
                    else:
                        self.event(0x3e, [(1, b'\x01'), (0x10, value)])
                    self.waiting = status == 1
                    self.uncertain = False
                    self.deadline = None
                    if not self.waiting:
                        self.owner = None
                elif status in (2, 3, 4, 5):
                    logging.warning('USSD session ended with status %d', status)
                    if self.pending:
                        self.out.append(self.pending.response(error=94 if status == 4 else 3))
                        self.pending = self.deadline = None
                    self.waiting = self.uncertain = False
                    self.deadline = None
                    self.owner = None
                    self.event(0x3d)
            except (ValueError, csv.Error) as error:
                logging.warning('cannot process USSD notification: %s', error)
                if self.pending:
                    self.out.append(self.pending.response(error=94))
                    self.pending = self.deadline = None
                self.uncertain = True
                self.deadline = None
                self.owner = None
        if self.pending and self.clock() >= self.deadline:
            logging.warning('USSD request timed out without a usable notification')
            self.out.append(self.pending.response(error=3))
            self.pending = self.deadline = None
            self.uncertain = True
            self.owner = None
        elif self.deadline is not None and self.clock() >= self.deadline:
            logging.warning('USSD response timed out without a usable notification')
            self.deadline = None
            self.uncertain = True
            self.owner = None
        result, self.out = self.out, []
        return result
