import struct
import ipaddress
import unittest
from unittest.mock import Mock

from zxic_qmi.control import Control
from zxic_qmi.qmux import translate
from zxic_qmi.pdp import runtime_contexts
from zxic_qmi.wds import WDS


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

    def test_client_exhaustion_and_release_of_unknown_client_use_qmi_errors(self):
        ctl = Control()
        ctl.clients[2].update(range(1, 256))
        exhausted = values(translate(ctl_request(0x22, [(1, b'\x02')]), None, control=ctl))
        self.assertEqual(exhausted[2], struct.pack('<HH', 1, 5))
        invalid = values(translate(ctl_request(0x23, [(1, b'\x03\x01')]), None, control=ctl))
        self.assertEqual(invalid[2], struct.pack('<HH', 1, 7))
        malformed = values(translate(ctl_request(0x23, [(1, b'\x02')]), None, control=ctl))
        self.assertEqual(malformed[2], struct.pack('<HH', 1, 1))

    def test_retained_wds_session_reserves_released_client_id(self):
        wds = WDS(None)
        ctl = Control(wds=wds)
        self.assertEqual(ctl.request(0x22, {1: b'\x01'}), [(1, b'\x01\x01')])
        context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","fe80::1"')
        relay = Mock(running=False, interface='wan2')
        relay.close.side_effect = [RuntimeError('relay did not stop'), None]
        wds.sessions[1] = (1, relay, context, ipaddress.IPv6Interface('2001:db8::1/64'))
        with self.assertLogs(level='WARNING'):
            self.assertEqual(ctl.request(0x23, {1: b'\x01\x01'}), [(1, b'\x01\x01')])
        self.assertEqual(ctl.request(0x22, {1: b'\x01'}), [(1, b'\x01\x02')])
        wds.release(1)
        self.assertEqual(ctl.request(0x22, {1: b'\x01'}), [(1, b'\x01\x01')])


if __name__ == '__main__':
    unittest.main()
