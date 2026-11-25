import struct
import unittest

from zxic_qmi.control import Control
from zxic_qmi.qmux import translate


def ctl_request(message, values=()):
    payload = b''.join(struct.pack('<BH', tag, len(value)) + value for tag, value in values)
    body = struct.pack('<BBHH', 0, 9, message, len(payload)) + payload
    return struct.pack('<BHBBB', 1, len(body) + 5, 0, 0, 0) + body


def values(frame):
    assert frame[6] == 1 and frame[7] == 9
    payload = frame[12:]
    out = {}
    while payload:
        tag, size = struct.unpack_from('<BH', payload)
        out[tag] = payload[3:3 + size]
        payload = payload[3 + size:]
    return out


class ControlTest(unittest.TestCase):
    def test_allocate_and_release(self):
        ctl = Control()
        allocate = ctl_request(0x22, [(1, b'\x0b')])
        first = values(translate(allocate, None, control=ctl))
        second = values(translate(allocate, None, control=ctl))
        self.assertEqual(first[1], b'\x0b\x01')
        self.assertEqual(second[1], b'\x0b\x02')
        release = ctl_request(0x23, [(1, first[1])])
        self.assertEqual(values(translate(release, None, control=ctl))[1], first[1])
        self.assertEqual(values(translate(allocate, None, control=ctl))[1], first[1])

    def test_unimplemented_service_is_not_allocated(self):
        ctl = Control()
        result = values(translate(ctl_request(0x22, [(1, b'\x05')]), None, control=ctl))
        self.assertEqual(result[2], struct.pack('<HH', 1, 94))


if __name__ == '__main__':
    unittest.main()
