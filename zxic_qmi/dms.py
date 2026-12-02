"""QMI DMS identity and operating-mode queries backed by AT."""
import csv
import re
import struct
import logging
import subprocess

from .uim import Unsupported, _one
from .usb_at import ATCommandError
from .bands import capabilities, qmi_capabilities


class DMS:
    _identity = {
        0x21: ('AT+CGMI', 'CGMI', 0x01),
        0x22: ('AT+CGMM', 'CGMM', 0x01),
        0x23: ('AT+CGMR', 'CGMR', 0x01),
        0x25: ('AT+CGSN', 'CGSN', 0x11),
    }

    def __init__(self, at, hardware_revision=None, cpnv_identity=None):
        self.at = at
        self.hardware_revision = hardware_revision
        self.cpnv_identity = cpnv_identity
        self.identity_cache = {}
        self.hardware_revision_cache = None

    def request(self, message, tlvs):
        if message == 0x45:
            return qmi_capabilities(self.at)
        if message == 0x20:
            response = self.at.at('AT+CEREG=?')
            if '+CEREG:' not in response:
                raise Unsupported()
            radios = [8]
            try:
                legacy, lte = capabilities(self.at)
            except (ATCommandError, Unsupported):
                pass
            else:
                radios = ([5] if legacy & (1 << 22) else []) + ([8] if lte else [])
                if not radios:
                    raise Unsupported()
            # The AT interface does not report QMI's maximum-rate fields.
            core = struct.pack('<IIBBB', 0, 0, 2, 2, len(radios)) + bytes(radios)
            return [(0x01, core)]
        if message in self._identity:
            command, prefix, tag = self._identity[message]
            try:
                response = self.at.at(command)
            except ATCommandError as error:
                if message not in (0x22, 0x23) or not re.search(r'(?m)^\s*\+CME ERROR:\s*6003\s*$', str(error).split('：', 1)[-1]):
                    raise
                if message not in self.identity_cache and self.cpnv_identity is not None:
                    try:
                        self.identity_cache.update(self.cpnv_identity())
                    except (OSError, subprocess.SubprocessError, ValueError) as failure:
                        raise RuntimeError('cannot read CPNV identity') from failure
                    logging.warning('using device CPNV model and firmware revision')
                if message not in self.identity_cache:
                    raise
                logging.warning('%s unavailable; using value cached for this USB connection', prefix)
                return [(tag, self.identity_cache[message])]
            match = re.search(r'(?m)^\s*\+' + prefix + r':\s*([^\r\n]+)', response)
            if not match:
                raise RuntimeError('missing AT identity response')
            value = match.group(1).strip().encode('ascii')
            if message in (0x22, 0x23):
                self.identity_cache[message] = value
            return [(tag, value)]
        if message == 0x2C:
            try:
                revision = self.hardware_revision() if self.hardware_revision else ''
                if revision:
                    self.hardware_revision_cache = revision.encode('ascii')
                return [(0x01, revision.encode('ascii'))]
            except (OSError, subprocess.SubprocessError, ValueError) as error:
                logging.warning('cannot read vendor hardware revision: %s', error)
                return [(0x01, self.hardware_revision_cache or b'')]
        if message == 0x24:
            try:
                response = self.at.at('AT+CNUM')
            except ATCommandError:
                return [(0x01, b'')]
            numbers = {True: set(), False: set()}
            for line in response.splitlines():
                if not line.strip().startswith('+CNUM:'):
                    continue
                fields = next(csv.reader([line.split(':', 1)[1].strip()], skipinitialspace=True, strict=True))
                if len(fields) < 3:
                    raise RuntimeError('invalid AT subscriber number response')
                number = fields[1].strip()
                if not number:
                    continue
                if not re.fullmatch(r'\+?[0-9]+', number):
                    raise RuntimeError('invalid AT subscriber number')
                number_type = int(fields[2].strip())
                if number_type == 145 and not number.startswith('+'):
                    number = '+' + number
                service = fields[4].strip() if len(fields) > 4 else ''
                if service in ('', '4'):
                    numbers[service == '4'].add(number)
            candidates = numbers[True] or numbers[False]
            number = next(iter(candidates)) if len(candidates) == 1 else ''
            return [(0x01, number.encode('ascii'))]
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
