"""Convert observed ZXIC proactive-command notifications to SIM Toolkit BER."""

import csv
import logging
import queue
import struct
import time

from .uim import Malformed, Unsupported, _length8, _length16, _one


def _tlv(tag, value):
    length = len(value)
    if length < 0x80:
        encoded = bytes([length])
    elif length <= 0xff:
        encoded = bytes([0x81, length])
    else:
        encoded = b'\x82' + length.to_bytes(2, 'big')
    return bytes([tag]) + encoded + value


def proactive_command(line):
    prefix = '+ZUPCI:'
    if not line.startswith(prefix):
        raise ValueError('not a proactive-command notification')
    fields = next(csv.reader([line[len(prefix):].strip()]))
    command, number, qualifier = (int(value) for value in fields[:3])
    details = _tlv(0x81, bytes([number, command, qualifier]))
    if command in (0x24, 0x25):
        details += _tlv(0x82, b'\x81\x82')
        details += _tlv(0x85, bytes.fromhex(fields[3]))
        count = int(fields[4])
        for index in range(count):
            item = fields[5 + 5 * index:10 + 5 * index]
            if len(item) != 5 or item[1] or item[2] or item[4]:
                raise ValueError('unsupported menu item attributes')
            details += _tlv(0x8f, bytes([int(item[0])]) + bytes.fromhex(item[3]))
    elif command in (0x21, 0x23):
        details += _tlv(0x82, b'\x81\x02')
        details += _tlv(0x8d, bytes([int(fields[3])]) + bytes.fromhex(fields[4]))
        if command == 0x23:
            details += _tlv(0x91, bytes([int(fields[5]), int(fields[6])]))
    else:
        raise ValueError('unsupported proactive command')
    return _tlv(0xd0, details)


class CAT:
    def __init__(self, uim, notifications=None):
        self.uim = uim
        self.notifications = notifications if notifications is not None else queue.SimpleQueue()
        self.uim.at.stk_event = self.notifications.put
        self.profile = b''
        self.mode = 0
        self.client = None
        self.cached_menu = None
        self.cached_read = False
        self.configuration_changed = False
        self.ref = 0
        self.indications = []
        self.next_poll = None

    def card_changed(self):
        self.profile = b''
        self.mode = 0
        self.cached_menu = None
        self.cached_read = False
        self.configuration_changed = False
        self.next_poll = None
        self.indications.clear()
        while not self.notifications.empty():
            self.notifications.get()

    def release(self, client):
        if self.client == client:
            self.client = None
            self.indications.clear()
            self.cached_read = False

    def poll(self):
        if self.next_poll is not None and (self.client is not None or self.cached_menu is None) and time.monotonic() >= self.next_poll:
            self.next_poll = time.monotonic() + 5
            try:
                self.uim._exchange(0, bytes.fromhex('80F2000000'))
            except RuntimeError as error:
                logging.warning('STK status query failed: %s', error)

    def process_notifications(self):
        while not self.notifications.empty():
            line = self.notifications.get()
            if not line.startswith('+ZUPCI:'):
                continue
            try:
                command = proactive_command(line)
            except (ValueError, IndexError) as error:
                logging.warning('unsupported STK notification %r: %s', line, error)
                continue
            self.ref += 1
            value = struct.pack('<IH', self.ref, len(command)) + command
            is_menu = int(line[len('+ZUPCI:'):].split(',', 1)[0]) == 0x25
            if is_menu:
                self.cached_menu = value
                self.cached_read = False
            if self.client is not None:
                payload = struct.pack('<BH', 0x10, len(value)) + value
                body = struct.pack('<BHHH', 4, 0, 1, len(payload)) + payload
                self.indications.append(struct.pack('<BHBBB', 1, len(body) + 5, 0x80, 0x0a, self.client) + body)
                if is_menu:
                    self.cached_read = True
                    self.configuration_changed = False
        result, self.indications = self.indications, []
        return result

    def request(self, client, message, tlvs):
        if message == 0x2e:
            return [(0x10, bytes([self.mode])), (0x11, bytes([len(self.profile)]) + self.profile)]
        if message == 0x2d:
            if _one(tlvs[1]) != 5:
                raise Unsupported()
            profile = _length8(tlvs[0x10])
            response = self.uim._exchange(0, b'\x80\x10\x00\x00' + bytes([len(profile)]) + profile)
            if response[-2] not in (0x90, 0x91):
                raise RuntimeError('STK terminal profile rejected')
            self.mode, self.profile = 5, profile
            self.cached_menu = None
            self.configuration_changed = True
            self.next_poll = time.monotonic()
            return []
        if message == 0x2f:
            if int.from_bytes(tlvs[1], 'little') != 1 or self.cached_menu is None:
                raise Unsupported()
            self.cached_read = True
            return [(0x10, self.cached_menu)]
        if message == 1:
            enabled = bool(int.from_bytes(tlvs.get(0x10, b''), 'little'))
            if not enabled:
                self.release(client)
                return []
            if self.client is not None and self.client != client:
                self.release(self.client)
            self.client = client
            if self.client is not None and self.cached_menu is not None and (not self.cached_read or self.configuration_changed):
                value = self.cached_menu
                payload = struct.pack('<BH', 0x10, len(value)) + value
                body = struct.pack('<BHHH', 4, 0, 1, len(payload)) + payload
                self.indications.append(struct.pack('<BHBBB', 1, len(body) + 5, 0x80, 0x0a, self.client) + body)
                self.cached_read = True
            self.configuration_changed = False
            return []
        if message == 0x21:
            value = tlvs[1]
            response = _length16(value[4:])
            result = self.uim._exchange(0, b'\x80\x14\x00\x00' + bytes([len(response)]) + response)
            if result[-2] not in (0x90, 0x91):
                raise RuntimeError('STK terminal response rejected')
            return []
        if message == 0x22:
            envelope = _length16(tlvs[1][2:])
            result = self.uim._exchange(0, b'\x80\xc2\x00\x00' + bytes([len(envelope)]) + envelope + b'\x00')
            return [(0x10, result[-2:] + bytes([len(result) - 2]) + result[:-2])]
        raise Unsupported()
