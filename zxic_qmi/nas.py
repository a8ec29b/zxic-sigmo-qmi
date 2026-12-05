"""Selected QMI NAS queries backed by AT."""
import csv
import logging
import time
import re
import struct

from .uim import Malformed, Unsupported, _one
from .usb_at import ATCommandError
from .bands import capabilities, qmi_preference


def _registration(response, prefix):
    match = re.search(r'(?m)^\s*\+' + prefix + r':\s*(\d+\s*,\s*\d+(?:\s*,[^\r\n]*)?)\s*$', response)
    if not match:
        raise RuntimeError(f'missing {prefix} registration response')
    return next(csv.reader([match.group(1)], skipinitialspace=True))


def _raw_system_configuration(at):
    response = at.at('AT^SYSCONFIG?')
    match = re.search(r'(?m)^\s*\^SYSCONFIG:\s*(\d+)\s*,\s*(\d+)\s*,\s*([01])\s*,\s*(\d+)\s*$', response)
    if not match:
        raise Unsupported()
    return tuple(map(int, match.groups()))


def _system_configuration(at):
    mode, order, roaming, _domain = _raw_system_configuration(at)
    return mode, order, 0xff if roaming else 0x01


def _lte_signal(at):
    try:
        registration = _registration(at.at('AT+CEREG?'), 'CEREG')
        if len(registration) < 5 or registration[1].strip() not in ('1', '5') or registration[4].strip() != '7':
            return []
        response = at.at('AT+CESQ')
    except ATCommandError:
        return []
    match = re.search(r'(?m)^\s*\+CESQ:\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*$', response)
    if not match:
        raise RuntimeError('missing CESQ response')
    rsrq, rsrp = map(int, match.group(5, 6))
    if rsrp > 97:
        return []
    # Match the vendor web display where its raw fields are available.
    rsrq_db = (rsrq - 40) // 2 if rsrq <= 34 else -128
    rsrp_dbm = -140 if rsrp == 0 else rsrp - 141
    rssi_dbm, snr_tenths = -128, -32768
    try:
        cell = at.at('AT+ZEMSCIQ=1')
        match = re.search(r'(?m)^\s*\+ZEMSCIQ:\s*([^\r\n]+)', cell)
        if match:
            fields = next(csv.reader([match.group(1)], skipinitialspace=True))
            if (len(fields) > 10 and fields[0].strip() == '1' and
                    int(fields[2]) == int(registration[3], 16) and
                    int(fields[4]) == int(registration[2], 16)):
                raw_rssi, raw_rsrq = int(fields[9]), int(fields[10])
                if 0 <= raw_rssi <= 127:
                    rssi_dbm = -raw_rssi
                if 0 <= raw_rsrq <= 127:
                    rsrq_db = -raw_rsrq
    except (ATCommandError, ValueError):
        pass
    try:
        response = at.at('AT+ZEPCG=31,1,0')
        match = re.search(r'(?m)^\s*\+ZEPCG:\s*31\s*,\s*1\s*,\s*1\s*,\s*(-?\d+)\s*$', response)
        if match and -3276 <= int(match.group(1)) <= 3276:
            snr_tenths = int(match.group(1)) * 10
    except ATCommandError:
        pass
    return [(0x14, struct.pack('<bbhh', rssi_dbm, rsrq_db, rsrp_dbm, snr_tenths))]


def _wcdma_signal(at, strength):
    try:
        response = at.at('AT+CESQ')
    except ATCommandError:
        return []
    match = re.search(r'(?m)^\s*\+CESQ:\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*$', response)
    if not match:
        raise RuntimeError('missing CESQ response')
    rscp, ecno = map(int, match.group(3, 4))
    if ecno > 49:
        return []
    values = [(0x13, struct.pack('<bh', -113 + 2 * strength, ecno - 49))]
    if rscp <= 96:
        values.append((0x19, struct.pack('<h', rscp - 121)))
    return values


class NAS:
    def __init__(self, at):
        self.at = at
        self.clients = set()
        self.pending_clients = set()
        self.last_serving = None
        self.next_poll = 0
        self.signal_clients = set()
        self.pending_signal_clients = set()
        self.last_signal = None
        self.next_signal_poll = 0

    def register_events(self, client, tlvs):
        if not tlvs or set(tlvs) - {0x13, 0x19}:
            raise Unsupported()
        values = {tag: _one(value) for tag, value in tlvs.items()}
        if any(value not in (0, 1) for value in values.values()):
            raise Malformed()
        for tag, clients, pending in ((0x13, self.clients, self.pending_clients),
                                       (0x19, self.signal_clients, self.pending_signal_clients)):
            if tag not in values:
                continue
            if values[tag]:
                if client not in clients:
                    pending.add(client)
                clients.add(client)
            else:
                clients.discard(client)
                pending.discard(client)
        if not self.clients:
            self.last_serving = None
            self.next_poll = 0
        if not self.signal_clients:
            self.last_signal = None
            self.next_signal_poll = 0
        return []

    def release(self, client):
        self.register_events(client, {0x13: b'\0', 0x19: b'\0'})

    def poll_events(self, now=None):
        now = time.monotonic() if now is None else now
        indications = []
        if self.clients and now >= self.next_poll:
            self.next_poll = now + 5
            try:
                values = self.request(0x24, {})
            except (RuntimeError, ValueError, Unsupported) as error:
                logging.warning('cannot poll NAS serving system: %s', error)
            else:
                recipients = self.clients if values != self.last_serving else self.pending_clients
                if recipients:
                    self.last_serving = values
                    tags = {0x1c: 0x1d, 0x1d: 0x1e, 0x24: 0x25, 0x27: 0x29}
                    indications.extend(self._indications(0x24, values, recipients, tags))
                    self.pending_clients.clear()
        if self.signal_clients and now >= self.next_signal_poll:
            self.next_signal_poll = now + 5
            try:
                values = self.request(0x4F, {})
            except (RuntimeError, ValueError, Unsupported) as error:
                logging.warning('cannot poll NAS signal: %s', error)
            else:
                recipients = self.signal_clients if values != self.last_signal else self.pending_signal_clients
                if recipients:
                    self.last_signal = values
                    indications.extend(self._indications(0x51, values, recipients, {}))
                    self.pending_signal_clients.clear()
        return indications

    @staticmethod
    def _indications(message, values, recipients, tags):
        payload = b''.join(struct.pack('<BH', tags.get(tag, tag), len(value)) + value
                           for tag, value in values)
        body = struct.pack('<BHHH', 4, 0, message, len(payload)) + payload
        return [struct.pack('<BHBBB', 1, len(body) + 5, 0x80, 3, client) + body
                for client in sorted(recipients)]

    def request(self, message, tlvs):
        if message == 0x4D:
            registration = self.at.at('AT+CEREG?')
            match = re.search(r'(?m)^\s*\+CEREG:\s*(\d+\s*,\s*\d+(?:\s*,[^\r\n]*)?)\s*$', registration)
            if not match:
                raise RuntimeError('missing EPS registration response')
            fields = next(csv.reader([match.group(1)], skipinitialspace=True))
            if len(fields) < 5 or fields[1].strip() not in ('1', '5') or fields[4].strip() != '7':
                return []
            attached = self.at.at('AT+CGATT?')
            match = re.search(r'\+CGATT:\s*([01])', attached)
            if not match:
                raise RuntimeError('missing packet attachment response')
            info = bytearray(29)
            if match.group(1) == '1':
                info[0:2] = b'\x01\x02'
            info[4:6] = bytes((1, int(fields[1].strip() == '5')))
            if fields[3]:
                info[11] = 1
                struct.pack_into('<I', info, 12, int(fields[3], 16))
            if fields[2]:
                info[26] = 1
                struct.pack_into('<H', info, 27, int(fields[2], 16))
            return [(0x19, bytes(info))]
        if message in (0x31, 0x43):
            registration = self.at.at('AT+CEREG?')
            match = re.search(r'(?m)^\s*\+CEREG:\s*(\d+\s*,\s*\d+(?:\s*,[^\r\n]*)?)\s*$', registration)
            if not match:
                raise RuntimeError('missing EPS registration response')
            serving = next(csv.reader([match.group(1)], skipinitialspace=True))
            if len(serving) < 5 or serving[1].strip() not in ('1', '5') or serving[4].strip() != '7':
                raise Unsupported()
            response = self.at.at('AT+ZEMSCIQ=1')
            match = re.search(r'(?m)^\s*\+ZEMSCIQ:\s*([^\r\n]+)', response)
            if not match:
                raise RuntimeError('missing LTE cell response')
            fields = next(csv.reader([match.group(1)], skipinitialspace=True))
            if len(fields) < 9 or fields[0].strip() != '1':
                raise Unsupported()
            cell, tac, earfcn = int(fields[2]), int(fields[4]), int(fields[7])
            if (not serving[2] or not serving[3] or tac != int(serving[2], 16) or
                    cell != int(serving[3], 16) or not 0 <= earfcn < 262144):
                raise Unsupported()
            if message == 0x43:
                return [(0x27, struct.pack('<I', earfcn))]
            # These band and channel pairs have both been observed on this firmware.
            band = int(fields[8])
            bands = {3: (122, 1200, 1949), 40: (142, 38650, 39649)}
            if band not in bands:
                raise Unsupported()
            qmi_band, first, last = bands[band]
            if not first <= earfcn <= last:
                raise Unsupported()
            return [(1, struct.pack('<BBHH', 1, 8, qmi_band, earfcn))]
        if message == 0x34:
            response = self.at.at('AT+COPS?')
            match = re.search(r'(?m)^\s*\+COPS:\s*([^\r\n]+)', response)
            if not match:
                raise RuntimeError('missing network selection response')
            fields = next(csv.reader([match.group(1)], skipinitialspace=True))
            mode = int(fields[0])
            if mode not in (0, 1):
                raise Unsupported()
            values = [(0x16, bytes([mode]))]
            if mode == 1 and len(fields) >= 3 and fields[1].strip() == '2':
                code = fields[2].strip()
                if re.fullmatch(r'\d{5,6}', code):
                    values.append((0x1B, struct.pack('<HHB', int(code[:3]), int(code[3:]), len(code) == 6)))
            band_values = {}
            try:
                band_values = dict(qmi_preference(self.at))
                values.extend(band_values.items())
            except (ATCommandError, Unsupported):
                pass
            try:
                mode, order, roaming = _system_configuration(self.at)
                values.append((0x14, struct.pack('<H', roaming)))
                if band_values:
                    legacy, lte = capabilities(self.at)
                    supported = (8 if legacy & (1 << 22) else 0) | (16 if lte else 0)
                    allowed = (supported if (mode, order) == (2, 12) else {14: 8, 17: 16}.get(mode, 0)) & supported
                    if allowed:
                        values.append((0x11, struct.pack('<H', allowed)))
            except (ATCommandError, Unsupported):
                pass
            return values
        if message == 0x4F:
            signal = self.at.at('AT+CSQ')
            match = re.search(r'\+CSQ:\s*(\d+)\s*,', signal)
            if not match:
                raise RuntimeError('missing signal response')
            strength = int(match.group(1))
            if strength == 99 or 100 <= strength <= 197:
                return _lte_signal(self.at)
            if 0 <= strength <= 31:
                try:
                    operator = self.at.at('AT+COPS?')
                except ATCommandError:
                    return []
                match = re.search(r'(?m)^\s*\+COPS:\s*([^\r\n]+)', operator)
                if match:
                    fields = next(csv.reader([match.group(1)], skipinitialspace=True))
                    if len(fields) > 3 and fields[3].strip() in ('0', '1', '3'):
                        return [(0x12, struct.pack('<b', -113 + 2 * strength))]
                    if len(fields) > 3 and fields[3].strip() in ('2', '4', '5', '6'):
                        return _wcdma_signal(self.at, strength)
                    if len(fields) > 3 and fields[3].strip() == '7':
                        return _lte_signal(self.at)
            # The LTE and WCDMA aggregates require measurements CSQ lacks.
            return []
        if message != 0x24:
            raise Unsupported()
        fields = _registration(self.at.at('AT+CEREG?'), 'CEREG')
        if len(fields) < 2:
            raise RuntimeError('invalid EPS registration response')
        source = 'CEREG'
        cs = 0
        if fields[1].strip() not in ('1', '5'):
            registrations = {}
            for domain in ('CGREG', 'CREG'):
                try:
                    registrations[domain] = _registration(self.at.at(f'AT+{domain}?'), domain)
                except RuntimeError:
                    continue
            circuit = registrations.get('CREG')
            if circuit:
                cs = {'0': 2, '1': 1, '2': 2, '3': 2, '5': 1}.get(circuit[1].strip(), 0)
            for domain in ('CGREG', 'CREG'):
                candidate = registrations.get(domain)
                if candidate and candidate[1].strip() in ('1', '5'):
                    fields, source = candidate, domain
                    break
        state = int(fields[1])
        qmi_state = {0: 0, 1: 1, 2: 2, 3: 3, 4: 4, 5: 1}.get(state)
        if qmi_state is None:
            raise Unsupported()
        attached = self.at.at('AT+CGATT?')
        match = re.search(r'\+CGATT:\s*([01])', attached)
        if not match:
            raise RuntimeError('missing packet attachment response')
        ps = 1 if match.group(1) == '1' else 2
        rat = fields[4].strip() if len(fields) > 4 else ''
        radios = []
        operator = ''
        if state in (1, 5):
            try:
                operator = self.at.at('AT+COPS?')
            except RuntimeError:
                pass
            if not rat:
                match = re.search(r'(?m)^\s*\+COPS:\s*([^\r\n]+)', operator)
                if match:
                    cops = next(csv.reader([match.group(1)], skipinitialspace=True))
                    rat = cops[3].strip() if len(cops) > 3 else ''
        radio = {'0': 4, '1': 4, '3': 4, '2': 5, '4': 5, '5': 5, '6': 5, '7': 8}.get(rat)
        if radio is not None:
            radios.append(radio)
        values = [(1, bytes([qmi_state, cs, ps, 2 if state in (1, 5) else 0, len(radios), *radios]))]
        if state in (1, 5):
            values.append((0x10, bytes([0 if state == 5 else 1])))
            if len(fields) > 3 and fields[2] and fields[3]:
                values.append((0x24 if source == 'CEREG' else 0x1C, struct.pack('<H', int(fields[2], 16))))
                values.append((0x1D, struct.pack('<I', int(fields[3], 16))))
            match = re.search(r'\+COPS:\s*\d+\s*,\s*2\s*,\s*"(\d{5,6})"', operator)
            if match:
                code = match.group(1)
                mcc, mnc = int(code[:3]), int(code[3:])
                values.append((0x12, struct.pack('<HHB', mcc, mnc, 0)))
                values.append((0x27, struct.pack('<HHB', mcc, mnc, len(code) == 6)))
        return values
