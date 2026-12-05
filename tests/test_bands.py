import struct
import unittest

from zxic_qmi.bands import qmi_capabilities, qmi_preference, selection_masks, set_selection
from zxic_qmi.dms import DMS
from zxic_qmi.nas import NAS
from zxic_qmi.uim import Malformed, Unsupported
from zxic_qmi.usb_at import ATCommandError


class BandAT:
    def __init__(self):
        self.values = {
            'ZGSMAMTBAND': '0',
            'ZFDDAMTBAND': '1,0,0',
            'ZLTEAMTBAND': '149,0,0,0,224,1,0,0,0',
            'ZFDDBAND': '191,0,4',
            'ZLTEBAND': '255,60,31,127,226,17,0,52,2',
        }

    def at(self, command):
        name = command.removeprefix('AT+').removesuffix('?')
        if name not in self.values:
            raise ATCommandError('unsupported command')
        return f'+{name}: {self.values[name]}\r\nOK\r\n'


class BandTest(unittest.TestCase):
    def test_capabilities_and_current_vendor_sample(self):
        at = BandAT()
        caps = dict(qmi_capabilities(at))
        bands = (1, 3, 5, 8, 38, 39, 40, 41)
        self.assertEqual(caps[1], struct.pack('<Q', 1 << 22))
        self.assertEqual(caps[0x12], struct.pack('<H8H', len(bands), *bands))
        current = dict(qmi_preference(at))
        self.assertEqual(current[0x12], caps[1])
        self.assertEqual(int.from_bytes(current[0x23], 'little'),
                         sum(1 << (band - 1) for band in bands))

    def test_unverified_legacy_mask_and_invalid_lte_are_not_reported(self):
        at = BandAT()
        at.values['ZFDDAMTBAND'] = '3,0,0'
        with self.assertRaises(Unsupported):
            qmi_capabilities(at)
        at.values['ZFDDAMTBAND'] = '1,0,0'
        at.values['ZLTEAMTBAND'] = '256,0,0,0,0,0,0,0,0'
        with self.assertRaises(Unsupported):
            qmi_capabilities(at)

    def test_plan_band_selection_preserves_unreported_vendor_bits(self):
        at = BandAT()
        tlvs = {0x12: struct.pack('<Q', 0), 0x24: (1 << 2).to_bytes(32, 'little'), 0x17: b'\1'}
        fdd, lte = selection_masks(at, tlvs)
        self.assertEqual(fdd, bytes((190, 0, 4)))
        old = int.from_bytes(bytes((255, 60, 31, 127, 226, 17, 0, 52, 2)), 'little')
        supported = int.from_bytes(bytes((149, 0, 0, 0, 224, 1, 0, 0, 0)), 'little')
        self.assertEqual(int.from_bytes(lte, 'little'), (old & ~supported) | (1 << 2))
        self.assertEqual(selection_masks(at, {0x12: struct.pack('<Q', 1 << 22),
                                               0x15: struct.pack('<Q', 1 << 2)})[1], lte)

    def test_plan_band_selection_rejects_unknown_and_malformed_fields(self):
        at = BandAT()
        for tlvs in ({0x12: bytes(8), 0x24: (1 << 1).to_bytes(32, 'little')},
                     {0x12: bytes(8), 0x24: bytes(32)},
                     {0x12: bytes(8), 0x24: bytes(32), 0x11: bytes(2)},
                     {0x12: bytes(8), 0x24: bytes(32), 0x17: b'\0'}):
            with self.subTest(tlvs=tlvs), self.assertRaises(Unsupported):
                selection_masks(at, tlvs)
        with self.assertRaises(Malformed):
            selection_masks(at, {0x12: bytes(8), 0x24: bytes(31)})

    def test_band_write_restores_radio_and_preserves_raw_bits(self):
        class WritableAT(BandAT):
            def __init__(self):
                super().__init__()
                self.commands = []
            def at(self, command):
                self.commands.append(command)
                if command == 'AT+CFUN?':
                    return '+CFUN: 1\r\nOK'
                if command.startswith('AT+CFUN='):
                    return 'OK'
                if command.startswith(('AT+ZLTEBAND=', 'AT+ZFDDBAND=')):
                    name, value = command[3:].split('=', 1)
                    self.values[name] = value
                    return 'OK'
                return super().at(command)
        at = WritableAT()
        tlvs = {0x12: bytes(8), 0x24: (1 << 2).to_bytes(32, 'little'), 0x17: b'\1'}
        expected = selection_masks(at, tlvs)
        at.commands.clear()
        set_selection(at, tlvs)
        self.assertEqual(at.values['ZFDDBAND'], ','.join(map(str, expected[0])))
        self.assertEqual(at.values['ZLTEBAND'], ','.join(map(str, expected[1])))
        self.assertIn('AT+CFUN=0', at.commands)
        self.assertEqual(at.commands[-1], 'AT+CFUN=1')

    def test_band_write_failure_rolls_back_attempted_masks_and_radio(self):
        class FailingAT(BandAT):
            def __init__(self):
                super().__init__()
                self.commands = []
                self.failed = False
            def at(self, command):
                self.commands.append(command)
                if command == 'AT+CFUN?':
                    return '+CFUN: 1\r\nOK'
                if command.startswith('AT+CFUN='):
                    return 'OK'
                if command.startswith(('AT+ZLTEBAND=', 'AT+ZFDDBAND=')):
                    name, value = command[3:].split('=', 1)
                    self.values[name] = value
                    if name == 'ZFDDBAND' and not self.failed:
                        self.failed = True
                        raise ATCommandError('write outcome uncertain')
                    return 'OK'
                return super().at(command)
        at = FailingAT()
        original = at.values.copy()
        tlvs = {0x12: bytes(8), 0x24: (1 << 2).to_bytes(32, 'little'), 0x17: b'\1'}
        with self.assertRaises(ATCommandError):
            set_selection(at, tlvs)
        self.assertEqual(at.values, original)
        self.assertEqual(at.commands[-1], 'AT+CFUN=1')

    def test_interrupted_band_write_restores_original_mask_and_radio(self):
        class InterruptedAT(BandAT):
            def __init__(self):
                super().__init__()
                self.commands = []
                self.interrupted = False
            def at(self, command):
                self.commands.append(command)
                if command == 'AT+CFUN?':
                    return '+CFUN: 1\r\nOK'
                if command.startswith('AT+CFUN='):
                    return 'OK'
                if command.startswith('AT+ZLTEBAND='):
                    self.values['ZLTEBAND'] = command.split('=', 1)[1]
                    if not self.interrupted:
                        self.interrupted = True
                        raise SystemExit('interrupted')
                    return 'OK'
                return super().at(command)
        at = InterruptedAT()
        original = at.values.copy()
        tlvs = {0x12: bytes(8), 0x24: (1 << 2).to_bytes(32, 'little'), 0x17: b'\1'}
        with self.assertRaises(SystemExit):
            set_selection(at, tlvs)
        self.assertEqual(at.values, original)
        self.assertEqual(at.commands[-1], 'AT+CFUN=1')

    def test_timed_out_band_write_waits_before_rollback_and_radio_restore(self):
        class TimedOutAT(BandAT):
            def __init__(self):
                super().__init__()
                self.commands = []
                self.awaiting_terminal = False
                self.failed = False

            def at(self, command):
                if self.awaiting_terminal:
                    raise AssertionError('command sent before previous terminal response')
                self.commands.append(command)
                if command == 'AT+CFUN?':
                    return '+CFUN: 1\r\nOK'
                if command.startswith('AT+CFUN='):
                    return 'OK'
                if command.startswith(('AT+ZLTEBAND=', 'AT+ZFDDBAND=')):
                    name, value = command[3:].split('=', 1)
                    self.values[name] = value
                    if name == 'ZLTEBAND' and not self.failed:
                        self.failed = True
                        self.awaiting_terminal = True
                        raise RuntimeError('write timed out')
                    return 'OK'
                return super().at(command)

            def read(self, timeout):
                self.commands.append('late terminal')
                self.awaiting_terminal = False

        at = TimedOutAT()
        original = at.values.copy()
        tlvs = {0x12: bytes(8), 0x24: (1 << 2).to_bytes(32, 'little'), 0x17: b'\1'}
        with self.assertRaisesRegex(RuntimeError, 'write timed out'):
            set_selection(at, tlvs)
        self.assertEqual(at.values, original)
        self.assertLess(at.commands.index('late terminal'),
                        at.commands.index('AT+ZLTEBAND=' + original['ZLTEBAND']))
        self.assertEqual(at.commands[-1], 'AT+CFUN=1')

    def test_timed_out_radio_shutdown_waits_before_restoring_radio(self):
        class TimedOutAT(BandAT):
            awaiting_terminal = False
            def __init__(self):
                super().__init__()
                self.commands = []

            def at(self, command):
                if self.awaiting_terminal:
                    raise AssertionError('command sent before terminal response')
                self.commands.append(command)
                if command == 'AT+CFUN?':
                    return '+CFUN: 1\r\nOK'
                if command == 'AT+CFUN=0':
                    self.awaiting_terminal = True
                    raise RuntimeError('radio shutdown timed out')
                if command == 'AT+CFUN=1':
                    return 'OK'
                return super().at(command)

            def read(self, timeout):
                self.commands.append('late terminal')
                self.awaiting_terminal = False

        at = TimedOutAT()
        tlvs = {0x12: bytes(8), 0x24: (1 << 2).to_bytes(32, 'little'), 0x17: b'\1'}
        with self.assertRaisesRegex(RuntimeError, 'radio shutdown timed out'):
            set_selection(at, tlvs)
        self.assertEqual(at.commands[-3:], ['AT+CFUN=0', 'late terminal', 'AT+CFUN=1'])

    def test_qmi_queries_include_band_fields(self):
        at = BandAT()
        at.values['COPS'] = '1'
        self.assertEqual(dict(DMS(at).request(0x45, {})), dict(qmi_capabilities(at)))
        values = dict(NAS(at).request(0x34, {}))
        self.assertEqual(values[0x16], b'\1')
        self.assertEqual(values[0x23], dict(qmi_preference(at))[0x23])

    def test_modes_are_backed_by_vendor_capability_and_sysconfig(self):
        at = BandAT()
        at.values['COPS'] = '1'
        original = at.at
        def response(command):
            if command == 'AT+CEREG=?':
                return '+CEREG: (0-2)\r\nOK'
            if command == 'AT^SYSCONFIG?':
                return '^SYSCONFIG: 2,12,1,2\r\nOK'
            return original(command)
        at.at = response
        self.assertEqual(dict(DMS(at).request(0x20, {}))[1],
                         struct.pack('<IIBBB', 0, 0, 2, 2, 2) + b'\x05\x08')
        self.assertEqual(dict(NAS(at).request(0x34, {}))[0x11], struct.pack('<H', 0x18))
        at.at = lambda command: '^SYSCONFIG: 2,99,1,2\r\nOK' if command == 'AT^SYSCONFIG?' else response(command)
        self.assertNotIn(0x11, dict(NAS(at).request(0x34, {})))
        at.at = lambda command: '^SYSCONFIG: 14,12,1,2\r\nOK' if command == 'AT^SYSCONFIG?' else response(command)
        self.assertEqual(dict(NAS(at).request(0x34, {}))[0x11], struct.pack('<H', 0x08))
