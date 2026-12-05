"""Translate QMI WMS stored-message requests to 3GPP SMS AT commands."""
import re
import logging
import queue
import sqlite3
import struct
import time

from .uim import Malformed, Unsupported, _one


TAGS = {0: 1, 1: 0, 2: 3, 3: 2}


def _storage(value):
    storage = _one(value)
    if storage not in (0, 1):
        raise Unsupported()
    return storage


def _mode(tlvs, tag):
    if tag in tlvs and _one(tlvs[tag]) != 1:
        raise Unsupported()


def _tpdu_length(pdu):
    length = len(pdu) - 1 - pdu[0]
    if length <= 0:
        raise Malformed()
    return length


def _pdu_after(lines, start):
    direct = False
    for line in lines[start:]:
        line = line.strip()
        if not line:
            continue
        if line.startswith(('+CMGL:', '+CMGR:')):
            raise RuntimeError('missing SMS PDU')
        if line.startswith('+CMT:'):
            direct = True
            continue
        if line.startswith('+'):
            continue
        if re.fullmatch(r'[0-9A-Fa-f]+', line) and len(line) % 2 == 0:
            if direct:
                direct = False
                continue
            return bytes.fromhex(line)
        raise RuntimeError('missing SMS PDU')
    raise RuntimeError('missing SMS PDU')


def _messages(response):
    lines = response.splitlines()
    messages = []
    for i, line in enumerate(lines):
        match = re.match(r'^\s*\+CMGL:\s*(\d+)\s*,\s*(\d+)\s*,', line)
        if not match:
            continue
        index, status = map(int, match.groups())
        if status not in TAGS:
            raise RuntimeError('unsupported SMS list response')
        messages.append((index, TAGS[status], _pdu_after(lines, i + 1)))
    return messages


class WMS:
    def __init__(self, at, database=':memory:', sim_identity=None, notifications=None, observed_identity=None):
        self.at = at
        self.sim_identity = sim_identity
        self.observed_identity = observed_identity
        self.db = sqlite3.connect(database)
        self.db.execute('CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, tag INTEGER NOT NULL, pdu BLOB NOT NULL, iccid BLOB)')
        if 'iccid' not in {column[1] for column in self.db.execute('PRAGMA table_info(messages)')}:
            self.db.execute('ALTER TABLE messages ADD COLUMN iccid BLOB')
        self.notifications = notifications if notifications is not None else queue.SimpleQueue()
        self.at.sms_event = self.receive_notification
        self.clients = set()
        self.original_cnmi = None
        self.sms_retry_at = 0

    def receive_notification(self, event):
        kind, value = event
        if kind == 'direct':
            identity = self.observed_identity() if self.observed_identity else None
            event = ('direct_observed', (value, identity))
        self.notifications.put(event)

    def release(self, client):
        if client not in self.clients:
            return
        if len(self.clients) == 1:
            with self.at.lock:
                self.at._at('AT+CNMI=' + self.original_cnmi)
            self.original_cnmi = None
        self.clients.remove(client)

    def shutdown(self, restore_cnmi=True):
        try:
            if restore_cnmi:
                for client in tuple(self.clients):
                    self.release(client)
        finally:
            self.db.close()

    def _identity(self):
        identity = self.sim_identity() if self.sim_identity else None
        if not identity:
            raise RuntimeError('SIM identity unavailable for device SMS storage')
        return identity

    def _store(self, tag, pdu, identity):
        with self.db:
            return self.db.execute('INSERT INTO messages (tag, pdu, iccid) VALUES (?, ?, ?)', (tag, pdu, identity)).lastrowid

    def process_notifications(self):
        result = []
        if time.monotonic() < self.sms_retry_at:
            return result
        while not self.notifications.empty():
            kind, value = self.notifications.get()
            if kind in ('direct', 'direct_observed', 'direct_retry'):
                identity = None
                if kind in ('direct_observed', 'direct_retry'):
                    value, identity = value
                if not value or len(value) <= value[0] + 1:
                    logging.warning('invalid direct SMS PDU')
                    continue
                if kind == 'direct_observed' and identity is not None:
                    try:
                        if identity != self._identity():
                            identity = None
                    except RuntimeError as error:
                        logging.warning('cannot associate received SMS with a SIM: %s', error)
                        identity = None
                if kind != 'direct_retry' and identity is None:
                    logging.warning('received SMS stored without a confirmed SIM identity')
                try:
                    index = self._store(1, value, identity)
                except sqlite3.Error as error:
                    logging.warning('cannot persist received SMS; will retry: %s', error)
                    self.notifications.put(('direct_retry', (value, identity)))
                    self.sms_retry_at = time.monotonic() + 1
                    break
                if identity is None:
                    continue
                if kind == 'direct_retry':
                    try:
                        current_identity = self._identity()
                    except RuntimeError:
                        continue
                    if identity != current_identity:
                        continue
                data = struct.pack('<BI', 1, index)
                tag = 0x10
            else:
                match = re.fullmatch(r'\+CMTI:\s*"(SM|ME)"\s*,\s*(\d+)', value)
                if not match:
                    logging.warning('unsupported SMS notification: %s', value)
                    continue
                if match.group(1) != 'SM':
                    logging.warning('SMS notification references inaccessible modem ME store: %s', value)
                    continue
                data = struct.pack('<BI', 0, int(match.group(2)))
                tag = 0x10
            payload = struct.pack('<BH', tag, len(data)) + data
            payload += struct.pack('<BHB', 0x12, 1, 1)
            body = struct.pack('<BHHH', 4, 0, 1, len(payload)) + payload
            for client in self.clients:
                result.append(struct.pack('<BHBBB', 1, len(body) + 5, 0x80, 5, client) + body)
        return result

    def _select(self):
        self._command('AT+CMGF=0')
        self._command('AT+CPMS="SM"')

    def _command(self, command):
        try:
            return self.at._at(command)
        except RuntimeError as error:
            raise RuntimeError(f'{command}: {error}') from error

    def request(self, client, message, tlvs):
        if message == 1:
            if any(tag != 0x10 for tag in tlvs):
                raise Unsupported()
            enabled = _one(tlvs[0x10])
            if enabled not in (0, 1):
                raise Malformed()
            if not enabled:
                self.release(client)
            elif client not in self.clients:
                if not self.clients:
                    with self.at.lock:
                        current = self.at._at('AT+CNMI?')
                        match = re.search(r'\+CNMI:\s*(\d+\s*,\s*\d+\s*,\s*\d+\s*,\s*\d+\s*,\s*\d+)', current)
                        if not match:
                            raise RuntimeError('invalid CNMI response')
                        self.at._at('AT+CMGF=0')
                        self.at._at('AT+CNMI=2,2,0,0,0')
                        self.original_cnmi = match.group(1)
                self.clients.add(client)
            return []
        if message == 0x20:
            value = tlvs[1]
            if len(value) < 4 or len(value) != 3 + int.from_bytes(value[1:3], 'little'):
                raise Malformed()
            if value[0] != 6 or len(tlvs) != 1:
                raise Unsupported()
            pdu = value[3:]
            tpdu_length = _tpdu_length(pdu)
            with self.at.lock:
                self.at._at('AT+CMGF=0')
                result = self.at._at_pdu(f'AT+CMGS={tpdu_length}', pdu)
            match = re.search(r'\+CMGS:\s*(\d+)', result)
            if not match:
                raise RuntimeError('SMS send response missing message reference')
            return [(1, struct.pack('<H', int(match.group(1))))]
        if message == 0x21:
            value = tlvs[1]
            if len(value) < 5 or len(value) != 4 + int.from_bytes(value[2:4], 'little'):
                raise Malformed()
            storage = _storage(value[:1])
            if value[1] != 6 or any(key not in (1, 0x10) for key in tlvs):
                raise Unsupported()
            tag = _one(tlvs[0x10]) if 0x10 in tlvs else 3
            if tag not in TAGS.values():
                raise Malformed()
            pdu = value[4:]
            if storage == 1:
                return [(1, struct.pack('<I', self._store(tag, pdu, self._identity())))]
            if tag not in (2, 3):
                raise Unsupported()
            length = _tpdu_length(pdu)
            with self.at.lock:
                self._command('AT+CMGF=0')
                self._command('AT+CPMS="SM","SM","SM"')
                result = self.at._at_pdu(f'AT+CMGW={length},{TAGS[tag]}', pdu)
            match = re.search(r'\+CMGW:\s*(\d+)', result)
            if not match:
                raise RuntimeError('SMS write response missing storage index')
            return [(1, struct.pack('<I', int(match.group(1))))]
        if message == 0x31:
            storage = _storage(tlvs[1])
            _mode(tlvs, 0x11)
            tag = _one(tlvs[0x10]) if 0x10 in tlvs else None
            if storage == 1:
                messages = self.db.execute('SELECT id, tag FROM messages WHERE iccid = ? ORDER BY id', (self._identity(),)).fetchall()
            else:
                with self.at.lock:
                    self._select()
                    messages = [(index, state) for index, state, _ in _messages(self._command('AT+CMGL=4'))]
            messages = [(index, state) for index, state in messages if tag is None or tag == state]
            data = struct.pack('<I', len(messages)) + b''.join(struct.pack('<IB', index, state) for index, state in messages)
            return [(1, data)]
        if message == 0x36:
            storage = _storage(tlvs[1])
            _mode(tlvs, 0x10)
            if set(tlvs) - {1, 0x10} or storage != 0:
                raise Unsupported()
            with self.at.lock:
                self._select()
                response = self._command('AT+CPMS?')
            match = re.search(r'\+CPMS:\s*"SM"\s*,\s*(\d+)\s*,\s*(\d+)', response)
            if not match:
                raise RuntimeError('invalid SIM SMS capacity response')
            used, total = map(int, match.groups())
            if used > total or total > 0xffffffff:
                raise RuntimeError('invalid SIM SMS capacity')
            return [(1, struct.pack('<I', total)), (0x10, struct.pack('<I', total - used))]
        if message == 0x22:
            reference = tlvs[1]
            if len(reference) != 5:
                raise Malformed()
            storage = _storage(reference[:1])
            index = int.from_bytes(reference[1:], 'little')
            _mode(tlvs, 0x10)
            if 0x11 in tlvs and _one(tlvs[0x11]):
                raise Unsupported()
            if storage == 1:
                row = self.db.execute('SELECT tag, pdu FROM messages WHERE id = ? AND iccid = ?', (index, self._identity())).fetchone()
                if row is None:
                    raise RuntimeError('SMS not found')
                tag, pdu = row
                return [(1, bytes([tag, 6]) + struct.pack('<H', len(pdu)) + pdu)]
            with self.at.lock:
                self._select()
                response = self._command(f'AT+CMGR={index}')
            lines = response.splitlines()
            for i, line in enumerate(lines):
                match = re.match(r'^\s*\+CMGR:\s*(\d+)\s*,', line)
                if match:
                    status = int(match.group(1))
                    if status not in TAGS:
                        break
                    pdu = _pdu_after(lines, i + 1)
                    return [(1, bytes([TAGS[status], 6]) + struct.pack('<H', len(pdu)) + pdu)]
            raise RuntimeError('unsupported SMS read response')
        if message == 0x23:
            reference = tlvs[1]
            if len(reference) != 6:
                raise Malformed()
            storage = _storage(reference[:1])
            _mode(tlvs, 0x10)
            if set(tlvs) - {1, 0x10}:
                raise Unsupported()
            tag = reference[5]
            if tag not in TAGS.values():
                raise Malformed()
            if storage == 0:
                raise Unsupported()
            index = int.from_bytes(reference[1:5], 'little')
            with self.db:
                updated = self.db.execute('UPDATE messages SET tag = ? WHERE id = ? AND iccid = ?', (tag, index, self._identity()))
            if not updated.rowcount:
                raise RuntimeError('SMS not found')
            return []
        if message == 0x24:
            storage = _storage(tlvs[1])
            _mode(tlvs, 0x12)
            index = tlvs.get(0x10)
            if index is None or len(index) != 4 or 0x11 in tlvs:
                raise Unsupported()
            if storage == 1:
                with self.db:
                    deleted = self.db.execute('DELETE FROM messages WHERE id = ? AND iccid = ?', (int.from_bytes(index, 'little'), self._identity()))
                if not deleted.rowcount:
                    raise RuntimeError('SMS not found')
                return []
            with self.at.lock:
                self._select()
                self._command(f'AT+CMGD={int.from_bytes(index, "little")}')
            return []
        raise Unsupported()
