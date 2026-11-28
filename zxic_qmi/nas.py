"""Selected QMI NAS queries backed by AT."""
import csv
import re
import struct

from .uim import Unsupported


class NAS:
    def __init__(self, at):
        self.at = at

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
        if message == 0x43:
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
            return [(0x27, struct.pack('<I', earfcn))]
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
            return values
        if message == 0x4F:
            signal = self.at.at('AT+CSQ')
            match = re.search(r'\+CSQ:\s*(\d+)\s*,', signal)
            if not match:
                raise RuntimeError('missing signal response')
            # CSQ does not supply the complete LTE tuple required by QMI.
            # An empty response keeps the status watcher alive without
            # inventing the unavailable measurements.
            return []
        if message != 0x24:
            raise Unsupported()
        registration = self.at.at('AT+CEREG?')
        match = re.search(r'(?m)^\s*\+CEREG:\s*(\d+\s*,\s*\d+(?:\s*,[^\r\n]*)?)\s*$', registration)
        if not match:
            raise RuntimeError('missing EPS registration response')
        fields = next(csv.reader([match.group(1)], skipinitialspace=True))
        if len(fields) < 2:
            raise RuntimeError('invalid EPS registration response')
        state = int(fields[1])
        qmi_state = {0: 0, 1: 1, 2: 2, 3: 3, 4: 4, 5: 1}.get(state)
        if qmi_state is None:
            raise Unsupported()
        attached = self.at.at('AT+CGATT?')
        match = re.search(r'\+CGATT:\s*([01])', attached)
        if not match:
            raise RuntimeError('missing packet attachment response')
        ps = 1 if match.group(1) == '1' else 2
        radios = [8] if len(fields) > 4 and fields[4].strip() == '7' else []
        values = [(1, bytes([qmi_state, 0, ps, 2 if state in (1, 5) else 0, len(radios), *radios]))]
        if state in (1, 5):
            values.append((0x10, bytes([0 if state == 5 else 1])))
            if len(fields) > 3 and fields[2] and fields[3]:
                values.append((0x24, struct.pack('<H', int(fields[2], 16))))
                values.append((0x1D, struct.pack('<I', int(fields[3], 16))))
            try:
                operator = self.at.at('AT+COPS?')
            except RuntimeError:
                operator = ''
            match = re.search(r'\+COPS:\s*\d+\s*,\s*2\s*,\s*"(\d{5,6})"', operator)
            if match:
                code = match.group(1)
                mcc, mnc = int(code[:3]), int(code[3:])
                values.append((0x12, struct.pack('<HHB', mcc, mnc, 0)))
                values.append((0x27, struct.pack('<HHB', mcc, mnc, len(code) == 6)))
        return values
