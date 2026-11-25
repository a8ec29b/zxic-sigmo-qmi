"""QMI UIM logical-channel operations backed by the modem's AT interface."""
import hashlib
import re
import struct
import threading


class Unsupported(Exception):
    pass


class Malformed(Exception):
    pass


def _one(value):
    if len(value) != 1:
        raise Malformed()
    return value[0]


def _length8(value):
    if not value or value[0] != len(value) - 1:
        raise Malformed()
    return value[1:]


def _length16(value):
    if len(value) < 2 or int.from_bytes(value[:2], 'little') != len(value) - 2:
        raise Malformed()
    return value[2:]


class UIM:
    def __init__(self, at):
        self.at = at
        self.lock = threading.Lock()
        self.channels = set()
        self.auth_attempts = set()

    def shutdown(self):
        with self.lock:
            for channel in list(self.channels):
                self.close({0x11: bytes([channel])})

    def request(self, message, tlvs):
        with self.lock:
            if message == 0x34:
                return self.authenticate(tlvs)
            if message not in (0x42, 0x3F, 0x3B):
                raise Unsupported()
            if _one(tlvs[0x01]) != 1:
                raise Unsupported()
            if message == 0x42:
                return self.open(tlvs)
            if message == 0x3F:
                return self.close(tlvs)
            if message == 0x3B:
                return self.send(tlvs)
            raise Unsupported()

    def open(self, tlvs):
        if 0x10 not in tlvs or 0x11 in tlvs:
            raise Unsupported()
        aid = _length8(tlvs[0x10])
        if not aid or len(aid) > 32:
            raise Malformed()
        response = self.at.at('AT+CCHO="' + aid.hex().upper() + '"')
        match = re.search(r'(?:^|\n)\s*(?:\+CCHO:\s*)?(\d+)\s*\r?\n', response)
        if not match:
            raise RuntimeError('AT+CCHO returned no channel')
        channel = int(match.group(1))
        if not 1 <= channel <= 3 or channel in self.channels:
            raise RuntimeError('AT+CCHO returned an unexpected channel')
        self.channels.add(channel)
        return [(0x10, bytes([channel]))]

    def close(self, tlvs):
        channel = _one(tlvs[0x11])
        if channel not in self.channels:
            raise Malformed()
        self.at.at(f'AT+CCHC={channel}')
        self.channels.remove(channel)
        return []

    def send(self, tlvs):
        channel = _one(tlvs[0x10])
        command = _length16(tlvs[0x02])
        if channel not in self.channels and channel != 0:
            raise Malformed()
        if not 4 <= len(command) <= 1024:
            raise Malformed()
        if 0x11 in tlvs:
            raise Unsupported()
        # The QMI channel is separate from the APDU; ZSIM sends the CLA as-is.
        cla = command[0]
        if cla & 0x40:
            raise Unsupported()
        command = bytes([(cla & 0xFC) | channel]) + command[1:]
        if len(command) == 39 and command[1:5] == b'\x88\x00\x81\x22' and command[5] == 16 and command[22] == 16:
            command += b'\x00'
        if command[1] == 0x88:
            challenge = hashlib.sha256(command[1:]).digest()
            if challenge in self.auth_attempts:
                raise RuntimeError('authentication challenge already attempted')
            self.auth_attempts.add(challenge)
        data = command.hex().upper()
        result = self.at.at(f'AT+ZSIM={len(data)},{data},0')
        match = re.search(r'\+ZSIM:\s*(\d+),"?([0-9a-fA-F]+)"?(?:,(\d+))?', result)
        if not match or int(match.group(1)) != len(match.group(2)) or match.group(3) not in (None, '0'):
            raise RuntimeError('invalid ZSIM response')
        response = bytes.fromhex(match.group(2))
        if not 2 <= len(response) <= 1024:
            raise RuntimeError('invalid ZSIM response length')
        return [(0x10, struct.pack('<H', len(response)) + response)]

    def authenticate(self, tlvs):
        session = tlvs[0x01]
        if len(session) < 2 or session[1] != len(session) - 2:
            raise Malformed()
        if session[0] not in (0, 4, 6):
            raise Unsupported()
        aid = session[2:] or bytes.fromhex('A0000000871002')
        auth = tlvs[0x02]
        if len(auth) != 37 or auth[0] not in (3, 11) or auth[1:3] != b'\x22\x00' or auth[3] != 16 or auth[20] != 16:
            raise Unsupported()
        channel = self.open({0x10: bytes([len(aid)]) + aid})[0][1][0]
        try:
            command = b'\x00\x88\x00\x81\x22' + auth[3:] + b'\x00'
            response = self.send({0x10: bytes([channel]), 0x02: struct.pack('<H', len(command)) + command})[0][1][2:]
            data = response[:-2]
            for _ in range(16):
                if response[-2] not in (0x61, 0x9F):
                    break
                command = bytes([0, 0xC0, 0, 0, response[-1]])
                response = self.send({0x10: bytes([channel]), 0x02: struct.pack('<H', len(command)) + command})[0][1][2:]
                data += response[:-2]
            if response[-2:] != b'\x90\x00':
                return [(0x10, response[-2:])]
            return [(0x11, struct.pack('<H', len(data)) + data)]
        finally:
            self.close({0x11: bytes([channel])})
