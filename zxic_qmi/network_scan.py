"""Run a network scan on the modem's second AT interface."""
import csv
import logging
import pathlib
import re
import struct
import subprocess
import sys

from .uim import Unsupported


def scan_tlvs(response):
    if '+COPS:' not in response:
        raise RuntimeError('missing network scan response')
    groups = re.findall(r'\(((?:[^()"]|"[^"]*")*)\)', response)
    networks = {}
    radios = []
    for group in groups:
        if not re.match(r'^\s*[0-3]\s*,\s*"', group):
            continue
        fields = next(csv.reader([group], skipinitialspace=True))
        if len(fields) not in (4, 5, 6) or not re.fullmatch(r'[0-3]', fields[0].strip()):
            raise RuntimeError('invalid operator in network scan')
        code = fields[3].strip()
        if not re.fullmatch(r'\d{5,6}', code):
            raise RuntimeError('invalid operator code in network scan')
        mcc, mnc = int(code[:3]), int(code[3:])
        key = (mcc, mnc)
        status = {0: 0, 1: 0x22, 2: 0x21, 3: 0x10}[int(fields[0])]
        name = (fields[1] or fields[2]).encode('utf-8')
        if len(name) > 255:
            raise RuntimeError('operator name too long')
        if key in networks and networks[key][2] != (len(code) == 6):
            raise RuntimeError('ambiguous network codes in scan')
        if key not in networks or status == 0x21 or (status == 0x22 and networks[key][0] != 0x21):
            networks[key] = (status, name, len(code) == 6)
        if len(fields) >= 5:
            rat = {0: 4, 1: 4, 2: 5, 3: 4, 4: 5, 5: 5, 6: 5, 7: 8}.get(int(fields[4]))
            if rat is not None and (mcc, mnc, rat) not in radios:
                radios.append((mcc, mnc, rat))
    if len(networks) > 40 or len(radios) > 40:
        raise RuntimeError('too many networks in scan')
    entries = struct.pack('<H', len(networks))
    digits = struct.pack('<H', len(networks))
    for (mcc, mnc), (status, name, three_digits) in networks.items():
        entries += struct.pack('<HHBB', mcc, mnc, status, len(name)) + name
        digits += struct.pack('<HHB', mcc, mnc, three_digits)
    radio_entries = struct.pack('<H', len(radios)) + b''.join(struct.pack('<HHB', *radio) for radio in radios)
    return [(0x10, entries), (0x11, radio_entries), (0x12, digits), (0x13, struct.pack('<I', 0))]


class NetworkScan:
    def __init__(self, device):
        self.device = device
        self.process = None
        self.request = None

    def start(self, request):
        if request.tlvs or (pathlib.Path('/sys/bus/usb/devices') / self.device / 'idProduct').read_text().strip() != '0581':
            raise Unsupported()
        if self.process is not None:
            raise RuntimeError('network scan already in progress')
        self.process = subprocess.Popen([sys.executable, '-m', 'zxic_qmi.network_scan', self.device],
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.request = request

    def poll(self):
        if self.process is None or self.process.poll() is None:
            return []
        out, err = self.process.communicate()
        request, self.request = self.request, None
        returncode, self.process = self.process.returncode, None
        try:
            if returncode:
                raise RuntimeError(err.decode('utf-8', 'replace').strip())
            return [request.response(scan_tlvs(out.decode('utf-8', 'replace')))]
        except (ValueError, RuntimeError) as error:
            logging.warning('network scan failed: %s', error)
            return [request.response(error=3)]

    def cancel(self):
        if self.process is not None:
            self.process.terminate()
            self.process.communicate()
            self.process = self.request = None


if __name__ == '__main__':
    from .usb_at import USBAT

    at = USBAT(sys.argv[1])
    at.port = 5
    with at:
        print(at.at('AT+COPS=?', timeout=170), flush=True)
