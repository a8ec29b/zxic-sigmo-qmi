import struct
import unittest

from test_dms import dms_request, decode_response
from test_uim import FakeAT, request
from zxic_qmi.dispatch import Dispatcher
from zxic_qmi.uim import UIM


def apdu(command):
    return request(0x3B, [(1, b'\x01'), (0x10, b'\x01'), (2, struct.pack('<H', len(command)) + command)])


class SegmentedAT(FakeAT):
    def __init__(self):
        super().__init__()
        self.responses = iter(('6100', 'aa6101', 'bb9000'))

    def at(self, command):
        self.commands.append(command)
        result = next(self.responses)
        return f'+ZSIM: {len(result)},"{result}",0\r\nOK\r\n'


class DMS:
    def __init__(self):
        self.calls = []

    def request(self, message, tlvs):
        self.calls.append(message)
        return []


class DispatcherTest(unittest.TestCase):
    def test_malformed_frame_does_not_stop_following_requests(self):
        dms = DMS()
        dispatcher = Dispatcher(None, dms, None, None)
        with self.assertLogs(level='WARNING'):
            self.assertEqual(dispatcher.submit(b'\x00'), [])
        self.assertEqual(len(dispatcher.submit(dms_request(0x2D))), 1)
        self.assertEqual(dms.calls, [0x2D])

    def test_euicc_response_segments_are_not_interrupted_by_dms(self):
        at, dms = SegmentedAT(), DMS()
        uim = UIM(at)
        uim.channels.add(1)
        uim.euicc_channels.add(1)
        dispatcher = Dispatcher(uim, dms, None, None)
        start = apdu(b'\x80\xe2\x91\x00')
        continuation = apdu(b'\x00\xc0\x00\x00\x00')

        self.assertEqual(len(dispatcher.submit(start)), 1)
        self.assertEqual(dispatcher.submit(dms_request(0x2D)), [])
        self.assertEqual(dms.calls, [])
        self.assertEqual(len(dispatcher.submit(continuation)), 1)
        self.assertEqual(dms.calls, [])
        replies = dispatcher.submit(continuation)
        self.assertEqual(len(replies), 2)
        self.assertEqual(decode_response(replies[0])[2][0x10], b'\x03\x00\xbb\x90\x00')
        self.assertEqual(dms.calls, [0x2D])

    def test_abandoned_response_releases_other_requests(self):
        now = [0]
        uim, dms = UIM(SegmentedAT()), DMS()
        uim.channels.add(1)
        uim.euicc_channels.add(1)
        dispatcher = Dispatcher(uim, dms, None, None, clock=lambda: now[0])
        dispatcher.submit(apdu(b'\x80\xe2\x91\x00'))
        self.assertEqual(dispatcher.submit(dms_request(0x2D)), [])
        now[0] = 2
        self.assertEqual(len(dispatcher.drain()), 1)
        self.assertEqual(dms.calls, [0x2D])


if __name__ == '__main__':
    unittest.main()
