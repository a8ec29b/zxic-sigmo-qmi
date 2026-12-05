import struct
import threading
import unittest
from unittest.mock import Mock

from test_dms import dms_request, decode_response
from test_uim import FakeAT, request
from zxic_qmi.dispatch import Dispatcher
from zxic_qmi.uim import UIM
from zxic_qmi.control import Control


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
    def test_wds_start_does_not_block_other_services_and_release_waits(self):
        started, finish = threading.Event(), threading.Event()

        class WDS:
            def __init__(self):
                self.calls = []

            def request(self, client, message, tlvs):
                self.calls.append(('request', client, message))
                started.set()
                if not finish.wait(5):
                    raise RuntimeError('test timed out')
                return [(1, struct.pack('<I', 123))]

            def release(self, client):
                self.calls.append(('release', client))

            def client_in_use(self, client):
                return False

        class UIMStub:
            euicc_channels = set()

            def __init__(self):
                self.calls = []

            def request(self, message, tlvs, client=None):
                self.calls.append(message)
                return []

        wds, dms, uim = WDS(), DMS(), UIMStub()
        control = Control(wds=wds)
        control.clients[1].add(1)
        control.clients[2].add(1)
        control.clients[11].add(7)
        dispatcher = Dispatcher(uim, dms, control, None, wds=wds)
        body = struct.pack('<BHHH', 0, 7, 0x20, 0)
        start = struct.pack('<BHBBB', 1, len(body) + 5, 0, 1, 1) + body
        payload = b'\x01\x02\x00\x01\x01'
        body = struct.pack('<BBHH', 0, 8, 0x23, len(payload)) + payload
        release = struct.pack('<BHBBB', 1, len(body) + 5, 0, 0, 0) + body
        try:
            self.assertEqual(dispatcher.submit(start), [])
            self.assertTrue(started.wait(2))
            self.assertEqual(dispatcher.submit(request(0x3f, [])), [])
            self.assertEqual(dispatcher.submit(release), [])
            alloc_payload = b'\x01\x01\x00\x01'
            alloc_body = struct.pack('<BBHH', 0, 9, 0x22, len(alloc_payload)) + alloc_payload
            allocate = struct.pack('<BHBBB', 1, len(alloc_body) + 5, 0, 0, 0) + alloc_body
            allocated, = dispatcher.submit(allocate)
            self.assertEqual(allocated[-5:], b'\x01\x02\x00\x01\x02')
            self.assertEqual(len(dispatcher.submit(dms_request(0x2D))), 1)
            self.assertEqual(dms.calls, [0x2D])
            self.assertEqual(uim.calls, [])
            self.assertEqual(wds.calls, [('request', 1, 0x20)])
            finish.set()
            dispatcher.wds_start.result(timeout=2)
            replies = dispatcher.drain()
            self.assertEqual([reply[4] for reply in replies], [1, 11])
            dispatcher.wds_start.result(timeout=2)
            replies = dispatcher.drain()
            self.assertEqual([reply[4] for reply in replies], [0])
            self.assertEqual(uim.calls, [0x3f])
            self.assertEqual(wds.calls, [('request', 1, 0x20), ('release', 1)])
        finally:
            finish.set()
            dispatcher.shutdown()

    def test_malformed_frame_does_not_stop_following_requests(self):
        dms = DMS()
        dispatcher = Dispatcher(None, dms, None, None)
        with self.assertLogs(level='WARNING'):
            self.assertEqual(dispatcher.submit(b'\x00'), [])
        self.assertEqual(len(dispatcher.submit(dms_request(0x2D))), 1)
        self.assertEqual(dms.calls, [0x2D])

    def test_released_client_cannot_issue_service_requests(self):
        dms = DMS()
        control = Control()
        dispatcher = Dispatcher(None, dms, control, None)
        frame = dms_request(0x2D)
        reply, = dispatcher.submit(frame)
        self.assertEqual(decode_response(reply)[2][2], struct.pack('<HH', 1, 7))
        self.assertEqual(dms.calls, [])
        control.request(0x22, {1: b'\x02'})
        reply, = dispatcher.submit(frame)
        self.assertEqual(decode_response(reply)[2][2], b'\0' * 4)
        control.request(0x23, {1: b'\x02\x01'})
        reply, = dispatcher.submit(frame)
        self.assertEqual(decode_response(reply)[2][2], struct.pack('<HH', 1, 7))
        self.assertEqual(dms.calls, [0x2D])

    def test_unallocated_async_clients_are_rejected_before_dispatch(self):
        wds, voice = Mock(), Mock()
        voice.poll.side_effect = lambda: []
        scan = Mock(request=None)
        scan.poll.side_effect = lambda: []
        control = Control(wds=wds, voice=voice)
        dispatcher = Dispatcher(None, None, control, None, wds=wds, voice=voice, scan=scan)
        try:
            for service, message in ((1, 0x20), (3, 0x33), (9, 0x20)):
                body = struct.pack('<BHHH', 0, 1, message, 0)
                frame = struct.pack('<BHBBB', 1, len(body) + 5, 0, service, 1) + body
                reply, = dispatcher.submit(frame)
                self.assertEqual(decode_response(reply)[2][2], struct.pack('<HH', 1, 7))
            wds.request.assert_not_called()
            voice.request.assert_not_called()
            scan.start.assert_not_called()
        finally:
            dispatcher.shutdown()

    def test_euicc_response_segments_are_not_interrupted_by_dms(self):
        at, dms = SegmentedAT(), DMS()
        uim = UIM(at)
        uim.channels.add(1)
        uim.euicc_channels.add(1)
        uim.channel_clients[1] = 7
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
        uim.channel_clients[1] = 7
        dispatcher = Dispatcher(uim, dms, None, None, clock=lambda: now[0])
        dispatcher.submit(apdu(b'\x80\xe2\x91\x00'))
        self.assertEqual(dispatcher.submit(dms_request(0x2D)), [])
        now[0] = 2
        self.assertEqual(len(dispatcher.drain()), 1)
        self.assertEqual(dms.calls, [0x2D])


if __name__ == '__main__':
    unittest.main()
