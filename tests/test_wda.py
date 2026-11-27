from pathlib import Path
import struct
import tempfile
import unittest

from test_uim import decode_response
from zxic_qmi.control import Control
from zxic_qmi.qmux import translate
from zxic_qmi.wda import WDA


def request(message, tlvs=()):
    payload = b''.join(struct.pack('<BH', tag, len(value)) + value for tag, value in tlvs)
    body = struct.pack('<BHHH', 0, 1, message, len(payload)) + payload
    return struct.pack('<BHBBB', 1, len(body) + 5, 0, 0x1a, 1) + body


class WDATest(unittest.TestCase):
    def test_qmi_switches_and_reads_the_underlying_data_format(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'aggregation'
            path.write_text('0')
            wda = WDA(path, 4)
            self.assertIn(0x1a, Control(wda=wda).clients)
            fields = [(0x11, struct.pack('<I', 2)), (0x12, struct.pack('<I', 5)),
                      (0x13, struct.pack('<I', 5)), (0x17, struct.pack('<II', 2, 4))]
            set_result = decode_response(translate(request(0x20, fields), None, wda=wda))[2]
            self.assertEqual(set_result[2], b'\0\0\0\0')
            self.assertEqual(path.read_text(), '5')
            get_result = decode_response(translate(request(0x21), None, wda=wda))[2]
            self.assertEqual(get_result[0x11], struct.pack('<I', 2))
            self.assertEqual(get_result[0x12], struct.pack('<I', 5))
            self.assertEqual(get_result[0x13], struct.pack('<I', 5))
            disabled = [(0x12, struct.pack('<I', 0)), (0x13, struct.pack('<I', 0))]
            self.assertEqual(decode_response(translate(request(0x20, disabled), None, wda=wda))[2][2], b'\0\0\0\0')
            self.assertEqual(path.read_text(), '0')

    def test_rejects_unsupported_formats_without_changing_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'aggregation'
            path.write_text('0')
            wda = WDA(path, 4)
            for fields in ([(0x11, struct.pack('<I', 1))],
                           [(0x12, struct.pack('<I', 5))],
                           [(0x17, struct.pack('<II', 2, 3))],
                           [(0x10, b'\1')]):
                self.assertEqual(decode_response(translate(request(0x20, fields), None, wda=wda))[2][2],
                                 struct.pack('<HH', 1, 94))
                self.assertEqual(path.read_text(), '0')


if __name__ == '__main__':
    unittest.main()
