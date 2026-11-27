import struct
import tempfile
import unittest
from pathlib import Path

from test_uim import decode_response
from zxic_qmi.control import Control
from zxic_qmi.qmux import translate
from zxic_qmi.wds import WDS
from zxic_qmi.wda import WDA


def request(message, tlvs=()):
    payload = b''.join(struct.pack('<BH', tag, len(value)) + value for tag, value in tlvs)
    body = struct.pack('<BHHH', 0, 1, message, len(payload)) + payload
    return struct.pack('<BHBBB', 1, len(body) + 5, 0, 1, 1) + body


class AT:
    def at(self, command):
        if command != 'AT+CGDCONT?':
            raise AssertionError(command)
        return ('+CGDCONT: 1,"IPV4V6","web","0.0.0.0",0,0\r\n'
                '+CGDCONT: 2,"IPV4V6","ims","0.0.0.0",0,0\r\nOK')


class WDSTest(unittest.TestCase):
    def test_profile_discovery_and_settings_match_current_pdp_definitions(self):
        wds = WDS(AT())
        listing = decode_response(translate(request(0x2A, [(0x10, b'\0')]), None, wds=wds))[2]
        self.assertEqual(listing[1], b'\x02\x00\x01\x00\x00\x02\x00')
        settings = decode_response(translate(request(0x2B, [(1, b'\0\x02')]), None, wds=wds))[2]
        self.assertEqual(settings[0x14], b'ims')
        self.assertEqual(settings[0x11], b'\x03')

    def test_mutation_and_other_profile_types_remain_unsupported(self):
        wds = WDS(AT())
        for frame in (request(0x28, [(1, b'\0\x02')]), request(0x2A, [(0x10, b'\x01')])):
            self.assertEqual(decode_response(translate(frame, None, wds=wds))[2][2],
                             struct.pack('<HH', 1, 94))

    def test_control_allocates_wds_only_when_available(self):
        self.assertIn(1, Control(wds=WDS(AT())).clients)
        self.assertNotIn(1, Control().clients)

    def test_mux_and_ip_family_are_per_client_and_released(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'aggregation'
            path.write_text('5')
            path.with_name('add_mux').write_text('0x02\n')
            wds = WDS(AT(), WDA(path, 4))
            control = Control(wds=wds)
            for client, family in ((1, 4), (2, 6)):
                control.request(0x22, {1: b'\x01'})
                wds.request(client, 0xA2, {0x10: struct.pack('<II', 2, 4), 0x11: b'\x02'})
                wds.request(client, 0x4D, {1: bytes([family])})
            self.assertEqual(wds.bindings, {1: 2, 2: 2})
            self.assertEqual(wds.families, {1: 4, 2: 6})
            control.request(0x23, {1: b'\x01\x01'})
            self.assertEqual(control.request(0x22, {1: b'\x01'}), [(1, b'\x01\x01')])
            self.assertNotIn(1, wds.bindings)
            self.assertNotIn(1, wds.families)
            self.assertEqual(wds.bindings[2], 2)

    def test_invalid_mux_binding_does_not_succeed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'aggregation'
            path.write_text('5')
            path.with_name('add_mux').write_text('0x02\n')
            wds = WDS(AT(), WDA(path, 4))
            for tlvs in (
                [(0x10, struct.pack('<II', 2, 3)), (0x11, b'\x02')],
                [(0x11, b'\x03')],
                [(0x11, b'\x02'), (0x12, b'\x01')],
            ):
                result = decode_response(translate(request(0xA2, tlvs), None, wds=wds))[2][2]
                self.assertEqual(result, struct.pack('<HH', 1, 94))
            path.write_text('0')
            result = decode_response(translate(request(0xA2, [(0x11, b'\x02')]), None, wds=wds))[2][2]
            self.assertEqual(result, struct.pack('<HH', 1, 94))


if __name__ == '__main__':
    unittest.main()
