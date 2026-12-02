import struct
import unittest

from zxic_qmi.dms import DMS
from zxic_qmi.qmux import translate
from test_uim import decode_response


def dms_request(message, tlvs=b''):
    body = struct.pack('<BHHH', 0, 1, message, len(tlvs)) + tlvs
    return struct.pack('<BHBBB', 1, len(body) + 5, 0, 2, 1) + body


class FakeAT:
    def __init__(self, value):
        self.value = value
        self.commands = []

    def at(self, command):
        self.commands.append(command)
        return self.value


class DMSTest(unittest.TestCase):
    def test_capabilities_uses_lte_query(self):
        at = FakeAT('\r\n+CEREG: (0-2)\r\n\r\nOK\r\n')
        values = decode_response(translate(dms_request(0x20), None, DMS(at)))[2]
        self.assertEqual(values[1], struct.pack('<IIBBBB', 0, 0, 2, 2, 1, 8))
        self.assertEqual(at.commands, ['AT+CEREG=?', 'AT+ZGSMAMTBAND?'])

    def test_imei_is_in_correct_tlv(self):
        at = FakeAT('\r\n+CGSN: 123456789012345\r\n\r\nOK\r\n')
        values = decode_response(translate(dms_request(0x25), None, DMS(at)))[2]
        self.assertEqual(values[0x11], b'123456789012345')
        self.assertEqual(at.commands, ['AT+CGSN'])

    def test_model_fallback_is_limited_to_prior_value_and_specific_error(self):
        from zxic_qmi.usb_at import ATCommandError

        class ModelAT:
            response = '+CGMM: 7520V3_MIFI\r\nOK\r\n'

            def at(self, command):
                if isinstance(self.response, Exception):
                    raise self.response
                return self.response

        at = ModelAT()
        dms = DMS(at)
        self.assertEqual(dms.request(0x22, {})[0][1], b'7520V3_MIFI')
        at.response = ATCommandError('设备命令失败：+CME ERROR: 6003')
        with self.assertLogs(level='WARNING'):
            self.assertEqual(dms.request(0x22, {})[0][1], b'7520V3_MIFI')
        with self.assertRaises(ATCommandError):
            DMS(at).request(0x22, {})
        at.response = '+CGMR: TEST_REV\r\nOK\r\n'
        self.assertEqual(dms.request(0x23, {})[0][1], b'TEST_REV')
        at.response = ATCommandError('设备命令失败：+CME ERROR: 6003')
        with self.assertLogs(level='WARNING'):
            self.assertEqual(dms.request(0x23, {})[0][1], b'TEST_REV')
        at.response = ATCommandError('设备命令失败：+CME ERROR: 10')
        with self.assertRaises(ATCommandError):
            dms.request(0x22, {})

    def test_cpnv_fallback_serves_model_and_firmware_after_explicit_rejection(self):
        from zxic_qmi.usb_at import ATCommandError
        from unittest.mock import Mock

        class RejectingAT:
            def at(self, command):
                raise ATCommandError('设备命令失败：+CME ERROR: 6003')

        reader = Mock(return_value={0x22: b'7520V3_MIFI', 0x23: b'FW_REV'})
        dms = DMS(RejectingAT(), cpnv_identity=reader)
        with self.assertLogs(level='WARNING'):
            self.assertEqual(dms.request(0x22, {})[0][1], b'7520V3_MIFI')
            self.assertEqual(dms.request(0x23, {})[0][1], b'FW_REV')
        reader.assert_called_once()

    def test_cpnv_fallback_failure_returns_qmi_error(self):
        from zxic_qmi.usb_at import ATCommandError
        class RejectingAT:
            def at(self, command):
                raise ATCommandError('设备命令失败：+CME ERROR: 6003')
        def fail():
            raise OSError('adb unavailable')
        with self.assertLogs(level='WARNING'):
            result = translate(dms_request(0x22), None, DMS(RejectingAT(), cpnv_identity=fail))
        self.assertEqual(decode_response(result)[2][2], struct.pack('<HH', 1, 3))

    def test_subscriber_number_uses_voice_entry(self):
        at = FakeAT('+CNUM: "fax","555000",129,,5\r\n'
                    '+CNUM: "main","12025550123",145,,4\r\nOK\r\n')
        values = decode_response(translate(dms_request(0x24), None, DMS(at)))[2]
        self.assertEqual(values[1], b'+12025550123')
        self.assertEqual(at.commands, ['AT+CNUM'])

    def test_subscriber_number_absent_ambiguous_and_unsupported(self):
        from zxic_qmi.usb_at import ATCommandError

        for response in ('OK\r\n', '+CNUM: ,"123",129\r\n+CNUM: ,"456",129\r\nOK\r\n'):
            values = decode_response(translate(dms_request(0x24), None, DMS(FakeAT(response))))[2]
            self.assertEqual(values[1], b'')
        class UnsupportedAT:
            def at(self, command):
                raise ATCommandError('ERROR')
        values = decode_response(translate(dms_request(0x24), None, DMS(UnsupportedAT())))[2]
        self.assertEqual(values[1], b'')

    def test_hardware_revision_does_not_return_subscriber_number(self):
        at = FakeAT('unexpected')
        values = decode_response(translate(dms_request(0x2C), None, DMS(at)))[2]
        self.assertEqual(values[1], b'')
        self.assertEqual(at.commands, [])

    def test_hardware_revision_uses_vendor_source_when_available(self):
        at = FakeAT('unexpected')
        values = decode_response(translate(dms_request(0x2C), None,
                                           DMS(at, lambda: 'MF761W_V1.1_OM_QX')))[2]
        self.assertEqual(values[1], b'MF761W_V1.1_OM_QX')
        self.assertEqual(at.commands, [])

    def test_hardware_revision_source_failure_keeps_empty_value(self):
        def fail():
            raise OSError('ADB unavailable')
        with self.assertLogs(level='WARNING'):
            values = decode_response(translate(dms_request(0x2C), None, DMS(FakeAT(''), fail)))[2]
        self.assertEqual(values[1], b'')

    def test_hardware_revision_uses_connection_cache_on_failure(self):
        from subprocess import TimeoutExpired

        def revisions():
            yield 'MF761W_V1.1_OM_QX'
            raise TimeoutExpired('nv', 5)
        values = revisions()
        dms = DMS(FakeAT(''), lambda: next(values))
        self.assertEqual(dms.request(0x2C, {})[0][1], b'MF761W_V1.1_OM_QX')
        with self.assertLogs(level='WARNING'):
            self.assertEqual(dms.request(0x2C, {})[0][1], b'MF761W_V1.1_OM_QX')

    def test_operating_mode_maps_radio_off(self):
        at = FakeAT('\r\n+CFUN: 4\r\n\r\nOK\r\n')
        values = decode_response(translate(dms_request(0x2D), None, DMS(at)))[2]
        self.assertEqual(values[1], b'\x01')

    def test_unknown_mode_is_not_reported_as_online(self):
        at = FakeAT('\r\n+CFUN: 7\r\n\r\nOK\r\n')
        values = decode_response(translate(dms_request(0x2D), None, DMS(at)))[2]
        self.assertEqual(values[2], struct.pack('<HH', 1, 94))

    def test_set_operating_modes(self):
        for qmi_mode, cfun_mode in ((0, 1), (1, 4), (3, 0)):
            at = FakeAT('\r\nOK\r\n')
            values = decode_response(translate(dms_request(0x2E, b'\x01\x01\x00' + bytes([qmi_mode])), None, DMS(at)))[2]
            self.assertEqual(values[2], b'\0\0\0\0')
            self.assertEqual(at.commands, [f'AT+CFUN={cfun_mode}'])
        at = FakeAT('\r\nOK\r\n')
        values = decode_response(translate(dms_request(0x2E, b'\x01\x01\x00\x02'), None, DMS(at)))[2]
        self.assertEqual(values[2], struct.pack('<HH', 1, 94))
        self.assertEqual(at.commands, [])


if __name__ == '__main__':
    unittest.main()
