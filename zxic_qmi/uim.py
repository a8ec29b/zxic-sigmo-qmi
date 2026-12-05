"""QMI UIM logical-channel operations backed by the modem's AT interface."""
import hashlib
import logging
import re
import sqlite3
import struct
import threading
import time
from contextlib import contextmanager

from .usb_at import ATCommandError


class Unsupported(Exception):
    pass


class Malformed(Exception):
    pass


class PINError(Exception):
    def __init__(self, code):
        self.code = code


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


def _file_status(sw):
    # The modem reports pending proactive commands separately through ZUPCI.
    return b'\x90\x00' if sw[0] == 0x91 else sw


def _ber_items(data):
    while data and data[0] != 0xFF:
        if len(data) < 2 or data[1] & 0x80 or len(data) < 2 + data[1]:
            raise RuntimeError('invalid SIM TLV')
        tag, length = data[:2]
        yield tag, data[2:2 + length]
        data = data[2 + length:]


class UIM:
    def __init__(self, at, auth_database=':memory:', sim_command='zsim'):
        self.at = at
        self.sim_command = sim_command
        self.lock = threading.Lock()
        self.channels = set()
        self.euicc_channels = set()
        self.channel_clients = {}
        self.uncertain_closes = set()
        self.eid_pending = set()
        self.profile_reads = {}
        self.profile_remainders = {}
        self.event_clients = {}
        self.event_snapshot = None
        self.event_iccid = b''
        self.event_pin = None
        self.monitor_card = False
        self.observed_sms_identity = None
        self.next_event_poll = 0
        self.on_card_change = None
        self.auth_db = sqlite3.connect(auth_database)
        self.auth_db.execute('CREATE TABLE IF NOT EXISTS attempts (digest BLOB PRIMARY KEY)')

    def detect_sim_command(self):
        """Probe a fixed SELECT MF before the QMI endpoint starts serving requests."""
        command = bytes.fromhex('00A40000023F00')
        request = {0x10: b'\x00', 0x02: len(command).to_bytes(2, 'little') + command}
        for mode in ('zsim', 'zsim-quoted', 'csim', 'csim-quoted'):
            self.sim_command = mode
            try:
                response = self.send(request)[0][1][2:]
            except ATCommandError:
                continue
            if response[-2:] == b'\x90\x00' or response[-2] in (0x61, 0x9f, 0x91):
                logging.warning('SIM 命令探测选择 %s；逻辑通道及其他功能仍需验证', mode)
                return mode
            raise RuntimeError('SIM 命令探测的 SELECT MF 未成功: ' + response[-2:].hex().upper())
        raise RuntimeError('SIM 命令探测失败：所有格式均被设备拒绝')

    def register_events(self, client, tlvs):
        mask = tlvs[1]
        if len(mask) != 4:
            raise Malformed()
        mask = int.from_bytes(mask, 'little')
        if mask & ~0x11:
            raise Unsupported()
        if mask:
            self.event_clients[client] = mask
        else:
            self.event_clients.pop(client, None)
        if not self.event_clients and not self.monitor_card:
            self.event_snapshot = None
            self.event_iccid = b''
            self.event_pin = None
        return []

    def release(self, client):
        with self.lock:
            for channel, owner in list(self.channel_clients.items()):
                if owner != client or channel in self.uncertain_closes:
                    continue
                try:
                    self.close({0x11: bytes([channel])})
                except RuntimeError as error:
                    logging.warning('cannot close SIM channel %d for released client %d: %s', channel, client, error)
                else:
                    logging.warning('closed SIM channel %d left open by released client %d', channel, client)
        self.event_clients.pop(client, None)
        if not self.event_clients and not self.monitor_card:
            self.event_snapshot = None
            self.event_iccid = b''
            self.event_pin = None

    def client_in_use(self, client):
        return client in self.channel_clients.values()

    def poll_events(self, now=None):
        now = time.monotonic() if now is None else now
        if (not self.event_clients and not self.monitor_card) or now < self.next_event_poll:
            return []
        self.next_event_poll = now + 10
        try:
            with self.lock:
                state = self.pin_state()
                iccid = b''
                if state == 7:
                    sw, iccid = self.crsm(176, 0x2FE2, 0, 0, 10)
                    if sw != b'\x90\x00' or len(iccid) != 10:
                        raise RuntimeError('cannot read ICCID for card monitoring')
                snapshot = (state, iccid)
                old = self.event_snapshot
                pin = self.pin_status(state) if state is not None else None
                if pin and not pin[1]:
                    pin = None
                pin_changed = pin is not None and pin != self.event_pin
                if old is None or (old == snapshot and not pin_changed):
                    self.event_snapshot = snapshot
                    if iccid:
                        self.event_iccid = iccid
                    if pin is not None:
                        self.event_pin = pin
                    self.observed_sms_identity = iccid or None
                    return []
                mask = 0
                for value in self.event_clients.values():
                    mask |= value
                card = self.card_status() if mask & 1 else []
                slot_changed = (old[0] is None) != (state is None)
                slot = self.slot_status() if mask & 0x10 and slot_changed else []
                card_changed = state is None or (self.event_iccid and iccid and self.event_iccid != iccid)
                if state is None:
                    self.channels.clear()
                    self.euicc_channels.clear()
                    self.channel_clients.clear()
                    self.uncertain_closes.clear()
                    self.eid_pending.clear()
                    self.profile_reads.clear()
                    self.profile_remainders.clear()
                    self.event_iccid = b''
                    self.event_pin = None
                elif iccid:
                    self.event_iccid = iccid
                if pin is not None:
                    self.event_pin = pin
                else:
                    self.event_pin = None
                if card_changed and self.on_card_change:
                    self.on_card_change()
                self.event_snapshot = snapshot
                self.observed_sms_identity = iccid or None
        except RuntimeError as error:
            self.observed_sms_identity = None
            logging.warning('SIM status monitoring failed: %s', error)
            return []
        indications = []
        for client, mask in self.event_clients.items():
            for event_mask, message, values in ((1, 0x32, card), (0x10, 0x48, slot)):
                if not mask & event_mask or not values:
                    continue
                payload = b''.join(struct.pack('<BH', tag, len(value)) + value for tag, value in values)
                body = struct.pack('<BHHH', 4, 0, message, len(payload)) + payload
                indications.append(struct.pack('<BHBBB', 1, len(body) + 5, 0x80, 0x0b, client) + body)
        return indications

    def shutdown(self, close_channels=True):
        try:
            if close_channels:
                with self.lock:
                    for channel in list(self.channels):
                        if channel not in self.uncertain_closes:
                            self.close({0x11: bytes([channel])})
        finally:
            self.auth_db.close()

    def request(self, message, tlvs, client=None):
        with self.lock:
            if message == 0x2F:
                return self.card_status()
            if message == 0x47:
                return self.slot_status()
            if message == 0x41:
                if _one(tlvs[0x01]) != 1:
                    raise Unsupported()
                atr = self.at.get_atr()
                if not atr:
                    raise Unsupported()
                return [(0x10, bytes([len(atr)]) + atr)]
            if message == 0x20:
                return self.read_transparent(tlvs)
            if message == 0x21:
                return self.read_record(tlvs)
            if message in (0x22, 0x23):
                return self.write_file(message, tlvs)
            if message == 0x24:
                return self.file_attributes(tlvs)
            if message == 0x34:
                return self.authenticate(tlvs)
            if message in (0x25, 0x26, 0x27, 0x28):
                return self.pin_operation(message, tlvs)
            if message not in (0x42, 0x3F, 0x3B):
                raise Unsupported()
            if _one(tlvs[0x01]) != 1:
                raise Unsupported()
            if message == 0x42:
                values = self.open(tlvs)
                if client is not None:
                    self.channel_clients[values[0][1][0]] = client
                return values
            if message == 0x3F:
                channel = _one(tlvs[0x11])
                if client is not None and self.channel_clients.get(channel) != client:
                    raise Malformed()
                return self.close(tlvs)
            if message == 0x3B:
                channel = _one(tlvs[0x10])
                if channel and client is not None and self.channel_clients.get(channel) != client:
                    raise Malformed()
                return self.send(tlvs)
            raise Unsupported()

    def pin_operation(self, message, tlvs):
        if set(tlvs) != {1, 2} or tlvs[1] != b'\x00\x00':
            raise Unsupported()
        value = tlvs[2]
        if not value:
            raise Malformed()
        if value[0] != 1:
            raise Unsupported()
        pos = 1
        if message == 0x25:
            if len(value) < 2 or value[1] not in (0, 1):
                raise Malformed()
            enable = value[1]
            pos += 1

        def credential():
            nonlocal pos
            if pos >= len(value):
                raise Malformed()
            size = value[pos]
            pos += 1
            part = value[pos:pos + size]
            pos += size
            if len(part) != size or not 4 <= size <= 8 or not all(48 <= c <= 57 for c in part):
                raise Malformed()
            return part.decode('ascii')

        first = credential()
        second = credential() if message in (0x27, 0x28) else None
        if pos != len(value) or (message == 0x27 and len(first) != 8):
            raise Malformed()
        if message == 0x25:
            command = f'AT+CLCK="SC",{enable},"{first}"'
        elif message == 0x26:
            command = f'AT+CPIN="{first}"'
        elif message == 0x27:
            command = f'AT+CPIN="{first}","{second}"'
        else:
            command = f'AT+CPWD="SC","{first}","{second}"'
        try:
            self.at.at(command)
        except RuntimeError as error:
            match = re.search(r'\+CME ERROR:\s*(\d+)', str(error))
            code = {11: 104, 12: 106, 16: 12}.get(int(match.group(1)), 3) if match else 3
            raise PINError(code) from None
        return []

    def crsm(self, command, file_id, p1, p2, p3, data=None):
        argument = f'AT+CRSM={command},{file_id},{p1},{p2},{p3}'
        if data is not None:
            argument += f',"{data.hex().upper()}"'
        result = self.at.at(argument)
        match = re.search(r'\+CRSM:\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*"?([0-9a-fA-F]+)"?)?', result)
        if not match:
            raise RuntimeError('invalid CRSM response')
        return _file_status(bytes([int(match.group(1)), int(match.group(2))])), bytes.fromhex(match.group(3) or '')

    def sms_identity(self):
        with self.lock:
            sw, iccid = self.crsm(176, 0x2FE2, 0, 0, 10)
        if sw != b'\x90\x00' or len(iccid) != 10:
            raise RuntimeError('cannot read ICCID for SMS storage')
        return iccid

    def pin_state(self):
        try:
            result = self.at.at('AT+CPIN?')
        except RuntimeError as error:
            if re.search(r'\+CME ERROR:\s*10(?:\D|$)', str(error)):
                self.at.atr = None
                return None
            raise
        match = re.search(r'\+CPIN:\s*([^\r\n]+)', result)
        states = {'READY': 7, 'SIM PIN': 2, 'SIM PUK': 3}
        if not match or match.group(1).strip() not in states:
            raise RuntimeError('unknown CPIN state')
        return states[match.group(1).strip()]

    def card_status(self):
        state = self.pin_state()
        indexes = b'\xff\xff' * 4
        if state is None:
            return [(0x10, indexes + b'\x01\x00\x00\x00\x00\x00\x00')]
        prefixes = ((bytes.fromhex('A0000000871002'), 2), (bytes.fromhex('A0000000871004'), 5))
        apps = [(aid, kind) for aid in self.directory_applications()
                for prefix, kind in prefixes if aid.startswith(prefix)]
        usim_indexes = [index for index, (_, kind) in enumerate(apps) if kind == 2]
        pin = self.pin_status(state) if len(usim_indexes) == 1 else b'\x00' * 7
        if len(usim_indexes) == 1:
            indexes = bytes((usim_indexes[0], 0)) + indexes[2:]
        card = b'\x01\x00\x00\x00\x00' + bytes([len(apps)])
        for aid, kind in apps:
            app_state = state if kind == 2 else 0
            card += bytes([kind, app_state, 0, 0, 0, 0, len(aid)]) + aid + (pin if kind == 2 else b'\x00' * 7)
        return [(0x10, indexes + b'\x01' + card)]

    def pin_status(self, state):
        unknown = b'\x00' * 7
        try:
            retries = self.at.at('AT+ZRAP?')
            match = re.search(r'\+ZRAP:\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)', retries)
            if not match:
                return unknown
            pin1, _pin2, puk1, _puk2 = map(int, match.groups())
            if pin1 > 255 or puk1 > 255:
                return unknown
            if state == 7:
                protection = self.at.at('AT+CLCK="SC",2')
                match = re.search(r'\+CLCK:\s*([01])(?:\s|$)', protection)
                if not match:
                    return unknown
                pin_state = 2 if match.group(1) == '1' else 3
            else:
                pin_state = {2: 1, 3: 4}.get(state, 0)
                if not pin_state:
                    return unknown
            return bytes((0, pin_state, pin1, puk1, 0, 0, 0))
        except RuntimeError:
            return unknown

    def directory_applications(self):
        sw, fcp = self.crsm(192, 0x2F00, 0, 0, 15)
        if sw != b'\x90\x00':
            raise RuntimeError('cannot read EF.DIR attributes')
        outer = dict(_ber_items(fcp))
        descriptor = dict(_ber_items(outer[0x62]))[0x82]
        if len(descriptor) < 5 or descriptor[0] & 7 != 2:
            raise RuntimeError('unexpected EF.DIR structure')
        size, count = int.from_bytes(descriptor[2:4], 'big'), descriptor[4]
        apps = []
        for first in range(1, count + 1, 4):
            records = range(first, min(first + 4, count + 1))
            commands = [f'+CRSM=178,12032,{record},4,{size}' for record in records]
            results = []
            if len(commands) > 1:
                try:
                    response = self.at.at('AT' + ';'.join(commands))
                except ATCommandError:
                    pass
                else:
                    matches = re.findall(r'\+CRSM:\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*"?([0-9a-fA-F]+)"?)?', response)
                    if len(matches) == len(commands):
                        results = [(_file_status(bytes((int(sw1), int(sw2)))), bytes.fromhex(data)) for sw1, sw2, data in matches]
            if not results:
                results = [self.crsm(178, 0x2F00, record, 4, size) for record in records]
            for sw, data in results:
                if sw != b'\x90\x00':
                    raise RuntimeError('cannot read EF.DIR record')
                for tag, template in _ber_items(data):
                    if tag != 0x61:
                        continue
                    aid = dict(_ber_items(template)).get(0x4F, b'')
                    if aid:
                        apps.append(aid)
        return apps

    def usim_applications(self):
        return [aid for aid in self.directory_applications() if aid.startswith(bytes.fromhex('A0000000871002'))]

    def slot_status(self):
        state = self.pin_state()
        physical = 1 if state is None else 2
        return [(0x10, b'\x01' + struct.pack('<IIBB', physical, 1, 1, 0))]

    @contextmanager
    def file_access(self, tlvs):
        session = tlvs[0x01]
        if len(session) < 2 or session[1] != len(session) - 2:
            raise Malformed()
        value = tlvs[0x02]
        if len(value) < 3 or value[2] != len(value) - 3:
            raise Malformed()
        file_id = int.from_bytes(value[:2], 'little')
        if session in (b'\x00\x00', b'\x04\x00', b'\x06\x00') and value[3:] == b'\x00\x3f' and file_id in (0x2F00, 0x2FE2, 0x2F06):
            yield file_id, self.crsm
            return
        path = value[3:]
        if session[0] not in (0, 4) or path not in (b'\x00\x3f\xff\x7f', b'\x00\x3f\xff\x7f\x10\x7f'):
            raise Unsupported()
        aid = session[2:]
        if session[0] == 4 and aid.startswith(bytes.fromhex('A0000000871004')):
            apps = self.directory_applications()
            if apps.count(aid) != 1:
                raise Unsupported()
        else:
            apps = self.usim_applications()
            if len(apps) != 1 or (session[0] == 4 and not aid) or (aid and aid != apps[0]):
                raise Unsupported()
            aid = apps[0]
        channel = self.open({0x10: bytes([len(aid)]) + aid})[0][1][0]
        try:
            selected_id, selected_fcp = None, None

            def apdu(command):
                response = self.send({0x10: bytes([channel]), 0x02: struct.pack('<H', len(command)) + command})[0][1][2:]
                return _file_status(response[-2:]), response[:-2]

            def read(command, current_id, p1, p2, p3, data=None):
                nonlocal selected_id, selected_fcp
                if current_id == selected_id:
                    if command == 192:
                        return b'\x90\x00', selected_fcp
                    return apdu(bytes([0, command, p1, p2, p3]) + (data or b''))
                selected_id, selected_fcp = None, None
                if len(path) > 4:
                    sw, selected = apdu(b'\x00\xa4\x04\x04' + bytes([len(aid)]) + aid)
                    if sw[0] in (0x61, 0x9F):
                        sw, selected = apdu(bytes([0, 0xC0, 0, 0, sw[1]]))
                    if sw != b'\x90\x00':
                        return sw, selected
                    target = b'\x7f\x10' + current_id.to_bytes(2, 'big')
                    sw, selected = apdu(b'\x00\xa4\x08\x04' + bytes([len(target)]) + target)
                else:
                    sw, selected = apdu(b'\x00\xa4\x00\x04\x02' + current_id.to_bytes(2, 'big'))
                if sw[0] in (0x61, 0x9F):
                    sw, selected = apdu(bytes([0, 0xC0, 0, 0, sw[1]]))
                if sw != b'\x90\x00':
                    selected_id, selected_fcp = None, None
                    return sw, selected
                selected_id, selected_fcp = current_id, selected
                if command == 192:
                    return sw, selected
                return apdu(bytes([0, command, p1, p2, p3]) + (data or b''))

            yield file_id, read
        finally:
            self.close({0x11: bytes([channel])})

    def file_attributes(self, tlvs):
        with self.file_access(tlvs) as (file_id, read):
            return self._file_attributes(file_id, read, 0x2F06 if tlvs[0x02][3:] == b'\x00\x3f' else 0x6F06)

    def _file_attributes(self, file_id, read, expected_arr):
        sw, fcp = read(192, file_id, 0, 0, 15)
        if sw != b'\x90\x00':
            return [(0x10, sw)]
        outer = dict(_ber_items(fcp))
        fields = dict(_ber_items(outer[0x62]))
        descriptor, size, identity, access = (fields[x] for x in (0x82, 0x80, 0x83, 0x8B))
        if not descriptor or not size or len(size) > 2 or identity != file_id.to_bytes(2, 'big') or len(access) != 3:
            raise Unsupported()
        structure = descriptor[0] & 7
        if structure == 1:
            kind, record_size, records = 0, 0, 0
        elif structure in (2, 6) and len(descriptor) >= 5:
            kind = 2 if structure == 2 else 1
            record_size, records = int.from_bytes(descriptor[2:4], 'big'), descriptor[4]
        else:
            raise Unsupported()
        arr = int.from_bytes(access[:2], 'big')
        if arr != expected_arr:
            raise Unsupported()
        sw_arr, arr_fcp = read(192, arr, 0, 0, 15)
        if sw_arr != b'\x90\x00':
            raise Unsupported()
        arr_fields = dict(_ber_items(dict(_ber_items(arr_fcp))[0x62]))
        arr_descriptor = arr_fields[0x82]
        if len(arr_descriptor) < 5 or arr_descriptor[0] & 7 != 2:
            raise Unsupported()
        sw_arr, rules = read(178, arr, access[2], 4, int.from_bytes(arr_descriptor[2:4], 'big'))
        if sw_arr != b'\x90\x00':
            raise Unsupported()
        items = list(_ber_items(rules))
        if len(items) % 2:
            raise Unsupported()
        security = [b'\x01\x00\x00'] * 5
        assigned = set()
        for (tag, modes), (condition_tag, condition) in zip(items[::2], items[1::2]):
            if len(modes) != 1:
                raise Unsupported()
            if tag == 0x84 and modes == b'\xd4':
                # RESIZE FILE has no corresponding QMI file-security field.
                continue
            if tag == 0x80:
                indexes = [index for index, bit in ((0, 1), (1, 2), (3, 8), (4, 16)) if modes[0] & bit]
            elif tag == 0x84 and modes == b'\x32':
                indexes = [2]
            else:
                raise Unsupported()
            if assigned.intersection(indexes):
                raise Unsupported()
            assigned.update(indexes)
            if condition_tag == 0x90 and not condition:
                rule = b'\x00\x00\x00'
            elif condition_tag == 0x97 and not condition:
                rule = b'\x01\x00\x00'
            elif condition_tag == 0xA4:
                key = dict(_ber_items(condition))
                if key.get(0x95) != b'\x08' or key.get(0x83) not in (b'\x01', b'\x0a'):
                    raise Unsupported()
                rule = b'\x04' + (b'\x01\x00' if key[0x83] == b'\x01' else b'\x08\x00')
            else:
                raise Unsupported()
            for index in indexes:
                security[index] = rule
        if kind == 1 and 2 not in assigned:
            raise Unsupported()
        encoded = struct.pack('<HHBHH', int.from_bytes(size, 'big'), file_id, kind, record_size, records)
        encoded += b''.join(security) + struct.pack('<H', len(fcp)) + fcp
        return [(0x10, sw), (0x11, encoded)]

    def write_file(self, message, tlvs):
        if set(tlvs) != {1, 2, 3}:
            raise Unsupported()
        value = tlvs[3]
        if len(value) < 4:
            raise Malformed()
        position, length = struct.unpack('<HH', value[:4])
        data = value[4:]
        if len(data) != length:
            raise Malformed()
        if not 1 <= length <= 255:
            raise Unsupported()
        if message == 0x22:
            if position > 0x7fff or position + length > 0x8000:
                raise Unsupported()
            command, p1, p2 = 0xD6, position >> 8, position & 255
        else:
            if not 1 <= position <= 255:
                raise Unsupported()
            command, p1, p2 = 0xDC, position, 4
        with self.file_access(tlvs) as (file_id, access):
            sw, _ = access(command, file_id, p1, p2, length, data)
        return [(0x10, sw)]

    def read_record(self, tlvs):
        if 0x10 in tlvs:
            raise Unsupported()
        if len(tlvs[0x03]) != 4:
            raise Malformed()
        record, length = struct.unpack('<HH', tlvs[0x03])
        if not 1 <= record <= 255 or not 1 <= length <= 255:
            raise Unsupported()
        with self.file_access(tlvs) as (file_id, read):
            sw, data = read(178, file_id, record, 4, length)
        values = [(0x10, sw)]
        if sw == b'\x90\x00':
            values.append((0x11, struct.pack('<H', len(data)) + data))
        return values

    def read_transparent(self, tlvs):
        if 0x11 in tlvs:
            raise Unsupported()
        if len(tlvs[0x03]) != 4:
            raise Malformed()
        offset, length = struct.unpack('<HH', tlvs[0x03])
        if offset > 0x7fff or length > 255 or offset + length > 0x8000:
            raise Unsupported()
        with self.file_access(tlvs) as (file_id, read):
            if length == 0:
                sw, fcp = read(192, file_id, 0, 0, 15)
                if sw != b'\x90\x00':
                    return [(0x10, sw)]
                fields = dict(_ber_items(dict(_ber_items(fcp))[0x62]))
                size = int.from_bytes(fields[0x80], 'big')
                if size < offset or size > 0x8000:
                    raise Unsupported()
                length = size - offset
            data = b''
            sw = b'\x90\x00'
            while length:
                count = min(length, 255)
                sw, part = read(176, file_id, offset >> 8, offset & 255, count)
                if sw != b'\x90\x00':
                    break
                if len(part) != count:
                    raise RuntimeError('short SIM file response')
                data += part
                offset += count
                length -= count
        values = [(0x10, sw)]
        if sw == b'\x90\x00':
            values.append((0x11, struct.pack('<H', len(data)) + data))
        return values

    def open(self, tlvs):
        if 0x10 not in tlvs or 0x11 in tlvs:
            raise Unsupported()
        aid = _length8(tlvs[0x10])
        if not aid or len(aid) > 32:
            raise Malformed()
        response = self._exchange(0, b'\x00\x70\x00\x00\x01')
        if _file_status(response[-2:]) != b'\x90\x00' or len(response) != 3:
            raise RuntimeError(f'MANAGE CHANNEL failed: {response.hex().upper()}, tracked={sorted(self.channels)}')
        channel = response[0]
        if not 1 <= channel <= 3:
            raise RuntimeError(f'MANAGE CHANNEL returned channel {channel}, tracked={sorted(self.channels)}')
        if channel in self.channels:
            # The card reallocated an ID that we still associate with an older
            # session. Close the new allocation before dropping that stale ID.
            self.close({0x11: bytes([channel])})
            raise RuntimeError(f'MANAGE CHANNEL reallocated stale channel {channel}')
        self.channels.add(channel)
        try:
            command = b'\x00\xa4\x04\x00' + bytes([len(aid)]) + aid + b'\x00'
            selected = self._exchange(channel, command)
            if selected[-2:] == b'\x6a\x86':
                selected = self._exchange(channel, command[:3] + b'\x04' + command[4:])
            if selected[-2:] == b'\x6a\x82':
                raise Unsupported()
            if _file_status(selected[-2:]) != b'\x90\x00' and selected[-2] not in (0x61, 0x9F):
                raise RuntimeError('SELECT application failed')
        except (RuntimeError, Unsupported):
            self.close({0x11: bytes([channel])})
            raise
        if aid.startswith(bytes.fromhex('A0000005591010')):
            self.euicc_channels.add(channel)
        return [(0x10, bytes([channel]))]

    def close(self, tlvs):
        channel = _one(tlvs[0x11])
        if channel not in self.channels:
            raise Malformed()
        try:
            response = self._exchange(0, bytes([0, 0x70, 0x80, channel]))
            if _file_status(response[-2:]) != b'\x90\x00':
                raise RuntimeError('MANAGE CHANNEL close failed')
        except RuntimeError:
            self.uncertain_closes.add(channel)
            raise
        self.channels.remove(channel)
        self.euicc_channels.discard(channel)
        self.eid_pending.discard(channel)
        self.profile_reads.pop(channel, None)
        self.profile_remainders.pop(channel, None)
        self.channel_clients.pop(channel, None)
        self.uncertain_closes.discard(channel)
        return []

    def _exchange(self, channel, command):
        return self.send({0x10: bytes([channel]), 0x02: struct.pack('<H', len(command)) + command})[0][1][2:]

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
        continuation = len(command) == 5 and command[1:4] == b'\xc0\x00\x00'
        if continuation and channel in self.profile_remainders:
            response = self.profile_response(channel, command[4])
            return [(0x10, struct.pack('<H', len(response)) + response)]
        if not continuation:
            self.profile_reads.pop(channel, None)
            self.profile_remainders.pop(channel, None)
        if len(command) == 39 and command[1:5] == b'\x88\x00\x81\x22' and command[5] == 16 and command[22] == 16:
            command += b'\x00'
        if command[1] == 0x88:
            previous = [hashlib.sha256(command[1:]).digest()]
            if len(command) in (39, 40) and command[4] == 34 and command[5] == 16 and command[22] == 16:
                data = command[5:39]
                challenge = hashlib.sha256(b'AKA\0' + data).digest()
                previous.append(hashlib.sha256(b'\x88\x00\x81\x22' + data + b'\x00').digest())
            else:
                challenge = previous[0]
            try:
                with self.auth_db:
                    if self.auth_db.execute('SELECT 1 FROM attempts WHERE digest IN (?, ?)', (previous[0], previous[-1])).fetchone():
                        raise RuntimeError('authentication challenge already attempted')
                    self.auth_db.execute('INSERT INTO attempts VALUES (?)', (challenge,))
            except sqlite3.IntegrityError:
                raise RuntimeError('authentication challenge already attempted') from None
            except sqlite3.Error as error:
                raise RuntimeError('unable to record authentication attempt') from error
        eid_read = (channel in self.euicc_channels and
                    command[1:] == bytes.fromhex('E2910006BF3E035C015A'))
        eid_response = (channel in self.eid_pending and
                        command[1:] == bytes.fromhex('C0000015'))
        self.eid_pending.discard(channel)
        try:
            response = self._send_command(command)
        except (OSError, RuntimeError, ValueError):
            self.profile_reads.pop(channel, None)
            raise
        profile_query = (channel in self.euicc_channels and command[1:] ==
                         bytes.fromhex('E2910010BF2D0D5C0B5A4F9F70909192939495B7'))
        if profile_query:
            self.profile_reads[channel] = (command, b'')
        if (profile_query or continuation) and channel in self.profile_reads:
            query, prefix = self.profile_reads[channel]
            if response[-2] in (0x61, 0x9f):
                self.profile_reads[channel] = (query, prefix + response[:-2])
            else:
                self.profile_reads.pop(channel)
                data = prefix + response[:-2]
                invalid_first = not prefix and data and self.profile_size(data) != len(data)
                if (response[-2:] == b'\x90\x00' or response[-2] == 0x91) and (self.profile_truncated(data) or invalid_first):
                    logging.warning('invalid eUICC profile list; repeating read-only query')
                    full = self.read_profile_list(query)
                    if not full.startswith(prefix):
                        raise RuntimeError('eUICC profile list changed during recovery')
                    self.profile_remainders[channel] = full[len(prefix):]
                    response = self.profile_response(channel, command[4] if continuation else 0)
        if eid_read and response == b'\x61\x15':
            self.eid_pending.add(channel)
        if (eid_response and len(response) == 23 and response[-2:] == b'\x90\x00' and
                not response.startswith(bytes.fromhex('BF3E125A10'))):
            logging.warning('invalid eUICC EID response; repeating read-only EID query')
            query = bytes([command[0]]) + bytes.fromhex('E2910006BF3E035C015A')
            if self._send_command(query) != b'\x61\x15':
                raise RuntimeError('cannot recover eUICC EID response')
            response = self._send_command(command)
            if (len(response) != 23 or response[-2:] != b'\x90\x00' or
                    not response.startswith(bytes.fromhex('BF3E125A10'))):
                raise RuntimeError('cannot recover eUICC EID response')
        if channel in self.euicc_channels and response[-2] == 0x91:
            # 91xx reports APDU success and a pending proactive SIM command.
            # Preserve the application data for the LPA, which expects 9000.
            response = response[:-2] + b'\x90\x00'
        return [(0x10, struct.pack('<H', len(response)) + response)]

    @staticmethod
    def profile_size(data):
        if len(data) < 3 or data[:2] != b'\xbf\x2d':
            return None
        size = data[2]
        if size < 0x80:
            return 3 + size
        count = size & 0x7f
        if count not in (1, 2) or len(data) < 3 + count:
            return None
        return 3 + count + int.from_bytes(data[3:3 + count], 'big')

    @classmethod
    def profile_truncated(cls, data):
        size = cls.profile_size(data)
        return size is not None and len(data) < size

    def read_profile_list(self, query):
        response = self._send_command(query)
        data = bytearray(response[:-2])
        for _ in range(256):
            if response[-2] not in (0x61, 0x9f):
                if ((response[-2:] != b'\x90\x00' and response[-2] != 0x91) or
                        self.profile_size(data) != len(data)):
                    raise RuntimeError('cannot recover eUICC profile list')
                return bytes(data)
            response = self._send_command(bytes([query[0], 0xc0, 0, 0, response[-1]]))
            data.extend(response[:-2])
        raise RuntimeError('eUICC profile list recovery exceeded segment limit')

    def profile_response(self, channel, le):
        remaining = self.profile_remainders[channel]
        length = le or 256
        chunk, remaining = remaining[:length], remaining[length:]
        if remaining:
            self.profile_remainders[channel] = remaining
            return chunk + bytes([0x61, min(len(remaining), 256) % 256])
        del self.profile_remainders[channel]
        return chunk + b'\x90\x00'

    def _send_command(self, command):
        data = command.hex().upper()
        name = 'CSIM' if self.sim_command.startswith('csim') else 'ZSIM'
        argument = f'"{data}"' if self.sim_command.endswith('-quoted') else data
        suffix = ',0' if name == 'ZSIM' else ''
        result = self.at.at(f'AT+{name}={len(data)},{argument}{suffix}')
        match = re.search(r'\+' + name + r':\s*(\d+),"?([0-9a-fA-F]+)"?(?:,(\d+))?', result)
        if not match or int(match.group(1)) != len(match.group(2)) or match.group(3) not in (None, '0'):
            raise RuntimeError('invalid ZSIM response')
        response = bytes.fromhex(match.group(2))
        if not 2 <= len(response) <= 1024:
            raise RuntimeError('invalid ZSIM response length')
        return response

    def authenticate(self, tlvs):
        session = tlvs[0x01]
        if len(session) < 2 or session[1] != len(session) - 2:
            raise Malformed()
        if session[0] not in (0, 4, 6):
            raise Unsupported()
        aid = session[2:]
        if not aid:
            apps = self.usim_applications()
            if len(apps) != 1:
                raise Unsupported()
            aid = apps[0]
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
            if _file_status(response[-2:]) != b'\x90\x00':
                return [(0x10, response[-2:])]
            return [(0x11, struct.pack('<H', len(data)) + data)]
        finally:
            self.close({0x11: bytes([channel])})
