"""QMI DMS identity and operating-mode queries backed by AT."""
import re
import struct

from .uim import Unsupported, _one


class DMS:
    _identity = {
        0x21: ('AT+CGMI', 'CGMI', 0x01),
        0x22: ('AT+CGMM', 'CGMM', 0x01),
        0x23: ('AT+CGMR', 'CGMR', 0x01),
        0x25: ('AT+CGSN', 'CGSN', 0x11),
    }

    def __init__(self, at):
        self.at = at

    def request(self, message, tlvs):
        if message == 0x20:
            response = self.at.at('AT+CEREG=?')
            if '+CEREG:' not in response:
                raise Unsupported()
            # The AT interface does not report QMI's maximum-rate fields.
            core = struct.pack('<IIBBBB', 0, 0, 2, 2, 1, 8)
            return [(0x01, core)]
        if message in self._identity:
            command, prefix, tag = self._identity[message]
            response = self.at.at(command)
            match = re.search(r'(?m)^\s*\+' + prefix + r':\s*([^\r\n]+)', response)
            if not match:
                raise RuntimeError('missing AT identity response')
            return [(tag, match.group(1).strip().encode('ascii'))]
        if message == 0x2C:
            return [(0x01, b'')]
        if message == 0x2D:
            response = self.at.at('AT+CFUN?')
            match = re.search(r'\+CFUN:\s*(\d+)', response)
            if not match:
                raise RuntimeError('missing AT operating mode')
            modes = {0: 3, 1: 0, 4: 1}
            mode = modes.get(int(match.group(1)))
            if mode is None:
                raise Unsupported()
            return [(0x01, bytes([mode]))]
        if message == 0x2E:
            modes = {0: 1, 1: 4, 3: 0}
            mode = _one(tlvs[0x01])
            if mode not in modes:
                raise Unsupported()
            if mode == 3:
                self.at.atr = None
            self.at.at(f'AT+CFUN={modes[mode]}')
            return []
        raise Unsupported()
