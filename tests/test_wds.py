import struct
import unittest

from test_uim import decode_response
from zxic_qmi.control import Control
from zxic_qmi.qmux import translate
from zxic_qmi.wds import WDS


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


if __name__ == '__main__':
    unittest.main()
