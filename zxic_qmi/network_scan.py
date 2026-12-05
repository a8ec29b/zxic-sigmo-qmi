"""Run network operations on the modem's second AT interface."""
import csv
import json
import signal
import logging
import pathlib
import re
import struct
import subprocess
import sys
import time
from contextlib import contextmanager

from .uim import Malformed, Unsupported, _one


def registration_command(message, tlvs):
    if message == 0x33:
        if 0x16 not in tlvs or set(tlvs) - {0x16, 0x1a, 0x22}:
            raise Unsupported()
        value = tlvs[0x16]
        if len(value) != 5:
            raise Malformed()
        mode, mcc, mnc = struct.unpack('<BHH', value)
        digit_tag, radio_tag = 0x1a, 0x22
    else:
        if set(tlvs) - {1, 0x10, 0x12}:
            raise Unsupported()
        if 1 not in tlvs:
            raise Malformed()
        action = _one(tlvs[1])
        if action == 1:
            mode, mcc, mnc = 0, 0, 0
        elif action == 2:
            value = tlvs.get(0x10, b'')
            if len(value) != 5:
                raise Malformed()
            mcc, mnc, radio = struct.unpack('<HHB', value)
            mode = 1
        else:
            raise Malformed()
        digit_tag, radio_tag = 0x12, None
    if mode == 0:
        if set(tlvs) != ({0x16} if message == 0x33 else {1}):
            raise Unsupported()
        return 'AT+COPS=0'
    if mode != 1:
        raise Malformed()
    if mcc > 999 or mnc > 999:
        raise Unsupported()
    if digit_tag not in tlvs and mnc < 100:
        raise Unsupported()
    three = _one(tlvs[digit_tag]) if digit_tag in tlvs else 1
    if three not in (0, 1) or (not three and mnc > 99):
        raise Malformed()
    command = f'AT+COPS=1,2,"{mcc:03d}{mnc:0{3 if three else 2}d}"'
    if radio_tag is not None:
        radio = _one(tlvs[radio_tag]) if radio_tag in tlvs else 0xff
    if radio != 0xff:
        rat = {4: 0, 5: 2, 8: 7}.get(radio)
        if rat is None:
            raise Unsupported()
        command += f',{rat}'
    return command


def mode_selection(tlvs):
    if set(tlvs) - {0x11, 0x17} or 0x11 not in tlvs:
        raise Unsupported()
    value = tlvs[0x11]
    if len(value) != 2:
        raise Malformed()
    if 0x17 in tlvs:
        duration = _one(tlvs[0x17])
        if duration != 1:
            raise Unsupported()
    preference = int.from_bytes(value, 'little')
    mode = {8: 'Only_WCDMA', 16: 'Only_LTE', 24: 'NETWORK_auto'}.get(preference)
    if mode is None:
        raise Unsupported()
    return mode, preference


def roaming_selection(tlvs):
    if set(tlvs) - {0x14, 0x17} or 0x14 not in tlvs:
        raise Unsupported()
    value = tlvs[0x14]
    if len(value) != 2:
        raise Malformed()
    if 0x17 in tlvs and _one(tlvs[0x17]) != 1:
        raise Unsupported()
    preference = int.from_bytes(value, 'little')
    if preference not in (1, 255):
        raise Unsupported()
    return preference


def apply_roaming(device, serial, peer, preference):
    from .nas import _system_configuration
    from .usb_at import USBAT
    from .vendor_apn_control import VendorAPNControl

    at = USBAT(device)
    at.port = 5
    with at, wait_for_terminal(at):
        control = VendorAPNControl(serial, peer)
        control.login()
        before = control.request({'cmd': 'ConnectionMode'})
        mode, current = before.get('connectionMode'), before.get('autoConnectWhenRoaming')
        if mode not in ('auto_dial', 'manual_dial') or current not in ('on', 'off'):
            raise Unsupported()
        target = 'on' if preference == 255 else 'off'
        if current != target:
            result = control.request({'goformId': 'SET_CONNECTION_MODE', 'ConnectionMode': mode,
                                      'roam_setting_option': target}, post=True)
            if result.get('result') != 'success':
                raise RuntimeError('vendor roaming selection failed')
        after = control.request({'cmd': 'ConnectionMode'})
        if after.get('connectionMode') != mode or after.get('autoConnectWhenRoaming') != target:
            raise RuntimeError('vendor roaming setting was not saved')
        deadline = time.monotonic() + 8
        while _system_configuration(at)[2] != preference:
            if time.monotonic() >= deadline:
                raise RuntimeError('baseband roaming preference does not match vendor setting')
            time.sleep(0.5)


def apply_direct_roaming(device, preference):
    from .nas import _raw_system_configuration
    from .usb_at import USBAT

    at = USBAT(device)
    at.port = 5
    with at, wait_for_terminal(at):
        mode, order, current, domain = _raw_system_configuration(at)
        target = 1 if preference == 255 else 0
        expected = (mode, order, target, domain)
        if current != target:
            at.at('AT^SYSCONFIG=' + ','.join(map(str, expected)), timeout=25)
        if _raw_system_configuration(at) != expected:
            raise RuntimeError('baseband roaming preference was not confirmed')


def apply_direct_mode(device, preference):
    from .bands import capabilities
    from .nas import _raw_system_configuration
    from .usb_at import USBAT

    at = USBAT(device)
    at.port = 5
    with at, wait_for_terminal(at):
        legacy, lte = capabilities(at)
        supported = (8 if legacy & (1 << 22) else 0) | (16 if lte else 0)
        if preference & supported != preference:
            raise Unsupported()
        mode, order, roaming, domain = _raw_system_configuration(at)
        target_mode = {8: 14, 16: 17, 24: 2}[preference]
        expected = (target_mode, 12 if preference == 24 else order, roaming, domain)
        if (mode, order, roaming, domain) != expected:
            at.at('AT^SYSCONFIG=' + ','.join(map(str, expected)), timeout=25)
        if _raw_system_configuration(at) != expected:
            raise RuntimeError('baseband network mode was not confirmed')


def apply_mode(device, serial, peer, mode, preference):
    from .bands import capabilities
    from .nas import _system_configuration
    from .usb_at import USBAT
    from .vendor_apn_control import VendorAPNControl

    at = USBAT(device)
    at.port = 5
    with at, wait_for_terminal(at):
        legacy, lte = capabilities(at)
        supported = (8 if legacy & (1 << 22) else 0) | (16 if lte else 0)
        if preference & supported != preference:
            raise Unsupported()
        control = VendorAPNControl(serial, peer)
        control.login()
        state = control.request({'cmd': 'net_select'})
        if state.get('net_select') != mode:
            result = control.request({'goformId': 'SET_BEARER_PREFERENCE',
                                      'BearerPreference': mode}, post=True)
            if result.get('result') != 'success':
                raise RuntimeError('vendor network mode selection failed')
        if control.request({'cmd': 'net_select'}).get('net_select') != mode:
            raise RuntimeError('vendor network mode was not saved')
        deadline = time.monotonic() + 8
        while True:
            current, order, _roaming = _system_configuration(at)
            if ((mode == 'NETWORK_auto' and (current, order) == (2, 12)) or
                    (mode == 'Only_WCDMA' and current == 14) or
                    (mode == 'Only_LTE' and current == 17)):
                break
            if time.monotonic() >= deadline:
                raise RuntimeError('baseband network mode does not match vendor setting')
            time.sleep(0.5)


def attach_command(tlvs):
    if set(tlvs) != {0x10}:
        raise Malformed()
    action = _one(tlvs[0x10])
    if action not in (1, 2):
        raise Malformed()
    return f'AT+CGATT={2 - action}'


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


@contextmanager
def wait_for_terminal(at):
    try:
        yield
    except SystemExit:
        raise
    except BaseException:
        while at.awaiting_terminal is True:
            at.read(500)
        raise
    else:
        while at.awaiting_terminal is True:
            at.read(500)


class NetworkScan:
    def __init__(self, device, mode_control=None, band_write=False, direct_network=False, clock=time.monotonic):
        self.device = device
        self.mode_control = mode_control
        self.band_write = band_write
        self.direct_network = direct_network
        self.process = None
        self.request = None
        self.abandoned = False
        self.deadline = None
        self.clock = clock

    def start(self, request):
        if (pathlib.Path('/sys/bus/usb/devices') / self.device / 'idProduct').read_text().strip() != '0581':
            raise Unsupported()
        if request.message == 0x21:
            if request.tlvs:
                raise Unsupported()
            command, timeout = 'AT+COPS=?', '170'
        elif request.message == 0x23:
            command, timeout = attach_command(request.tlvs), '25'
        elif request.message == 0x33 and any(tag in request.tlvs for tag in (0x12, 0x15, 0x24)):
            if not self.band_write:
                raise Unsupported()
            from .bands import parse_selection
            parse_selection(request.tlvs)
            command = 'BANDS:' + json.dumps({str(tag): value.hex() for tag, value in request.tlvs.items()})
            timeout = '0'
        elif request.message == 0x33 and 0x11 in request.tlvs:
            if self.mode_control is None and not self.direct_network:
                raise Unsupported()
            mode, preference = mode_selection(request.tlvs)
            command = 'MODE-DIRECT:' if self.direct_network else 'MODE:' + mode
            timeout = str(preference)
        elif request.message == 0x33 and 0x14 in request.tlvs:
            if self.mode_control is None and not self.direct_network:
                raise Unsupported()
            command = 'ROAM-DIRECT:' if self.direct_network else 'ROAM:'
            timeout = str(roaming_selection(request.tlvs))
        else:
            command, timeout = registration_command(request.message, request.tlvs), '25'
        if self.process is not None:
            raise RuntimeError('network operation already in progress')
        arguments = [sys.executable, '-m', 'zxic_qmi.network_scan', self.device, command, timeout]
        if command.startswith(('MODE:', 'ROAM:')):
            arguments.extend(self.mode_control)
        self.process = subprocess.Popen(arguments,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.request = request
        self.deadline = self.clock() + int(timeout) + 4 if command.startswith('AT+') else None

    def poll(self):
        if self.process is None:
            return []
        if self.process.poll() is None:
            if self.deadline is not None and self.clock() >= self.deadline and not self.abandoned:
                self.abandoned = True
                logging.warning('network operation timed out; waiting for the AT interface to finish')
                return [self.request.response(error=3)]
            return []
        out, err = self.process.communicate()
        request, self.request = self.request, None
        returncode, self.process = self.process.returncode, None
        self.deadline = None
        abandoned, self.abandoned = self.abandoned, False
        if abandoned:
            if returncode:
                logging.warning('abandoned network operation failed: %s', err.decode('utf-8', 'replace').strip())
            return []
        try:
            if returncode:
                raise RuntimeError(err.decode('utf-8', 'replace').strip())
            values = scan_tlvs(out.decode('utf-8', 'replace')) if request.message == 0x21 else []
            return [request.response(values)]
        except (ValueError, RuntimeError) as error:
            logging.warning('network operation failed: %s', error)
            return [request.response(error=3)]

    def abandon(self):
        self.abandoned = True

    def cancel(self):
        if self.process is not None:
            print('等待网络操作结束后关闭桥接。', flush=True)
            self.process.communicate()
            print(f'网络操作子进程已结束：{self.process.returncode}。', flush=True)
            self.process = self.request = None
            self.abandoned = False
            self.deadline = None


if __name__ == '__main__':
    from .usb_at import USBAT

    command, timeout = (sys.argv[2], int(sys.argv[3])) if len(sys.argv) > 2 else ('AT+COPS=?', 170)
    if command.startswith('BANDS:'):
        from .bands import set_selection

        def terminate(_signum, _frame):
            raise SystemExit('band selection interrupted')

        signal.signal(signal.SIGTERM, terminate)
        tlvs = {int(tag): bytes.fromhex(value) for tag, value in json.loads(command[6:]).items()}
        at = USBAT(sys.argv[1])
        at.port = 5
        with at, wait_for_terminal(at):
            set_selection(at, tlvs)
    elif command.startswith('MODE:'):
        apply_mode(sys.argv[1], sys.argv[4], sys.argv[5], command[5:], timeout)
    elif command == 'MODE-DIRECT:':
        apply_direct_mode(sys.argv[1], timeout)
    elif command == 'ROAM:':
        apply_roaming(sys.argv[1], sys.argv[4], sys.argv[5], timeout)
    elif command == 'ROAM-DIRECT:':
        apply_direct_roaming(sys.argv[1], timeout)
    else:
        at = USBAT(sys.argv[1])
        at.port = 5
        with at, wait_for_terminal(at):
            print(at.at(command, timeout=timeout), flush=True)
