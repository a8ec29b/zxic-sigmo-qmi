import struct
import unittest

from test_uim import FakeAT, decode_response, request
from zxic_qmi.control import Control
from zxic_qmi.qmux import translate
from zxic_qmi.stk import CAT
from zxic_qmi.uim import UIM


class TestUIM(UIM):
    def __init__(self):
        super().__init__(FakeAT())
        self.state = 7
        self.iccid = b'1234567890'
        self.pin = b'\x00' * 7

    def pin_state(self):
        return self.state

    def crsm(self, *args):
        return b'\x90\x00', self.iccid

    def pin_status(self, state):
        return self.pin

    def card_status(self):
        return [(0x10, b'card' + bytes([self.state or 0]))]

    def slot_status(self):
        return [(0x10, b'slot' + bytes([self.state is not None]))]


class UIMEventsTest(unittest.TestCase):
    def test_profile_change_and_removal_emit_to_registered_clients(self):
        uim = TestUIM()
        try:
            self.assertEqual(decode_response(translate(request(0x2e, [(1, struct.pack('<I', 0x11))]), uim))[2][2], b'\0' * 4)
            self.assertEqual(uim.poll_events(0), [])
            uim.channels.add(1)
            uim.euicc_channels.add(1)
            cat = CAT(uim)
            cat.cached_menu = b'old menu'
            cat.profile = b'old profile'
            uim.on_card_change = cat.card_changed
            uim.iccid = b'9876543210'
            self.assertEqual(uim.poll_events(9), [])
            frames = uim.poll_events(10)
            self.assertEqual(len(frames), 1)
            self.assertEqual(frames[0][4:6], b'\x0b\x07')
            self.assertEqual(struct.unpack_from('<BHHH', frames[0], 6)[:3], (4, 0, 0x32))
            self.assertEqual(frames[0][13:], b'\x10\x05\x00card\x07')
            self.assertEqual(uim.channels, {1})
            self.assertEqual(uim.euicc_channels, {1})
            self.assertIsNone(cat.cached_menu)
            self.assertEqual(cat.profile, b'')
            uim.state = None
            frames = uim.poll_events(20)
            self.assertEqual([struct.unpack_from('<H', frame, 9)[0] for frame in frames], [0x32, 0x48])
            self.assertEqual(uim.channels, set())
            self.assertEqual(uim.euicc_channels, set())
            control = Control(uim=uim)
            control.clients[11].add(7)
            control.request(0x23, {1: b'\x0b\x07'})
            self.assertEqual(uim.event_clients, {})
        finally:
            uim.shutdown()

    def test_failed_iccid_read_does_not_invent_card_change(self):
        uim = TestUIM()
        try:
            uim.register_events(7, {1: struct.pack('<I', 1)})
            uim.poll_events(0)
            uim.iccid = b''
            with self.assertLogs(level='WARNING'):
                self.assertEqual(uim.poll_events(10), [])
            self.assertEqual(uim.event_snapshot, (7, b'1234567890'))
            self.assertIsNone(uim.observed_sms_identity)
        finally:
            uim.shutdown()

    def test_internal_card_monitor_runs_without_qmi_subscribers(self):
        uim = TestUIM()
        cat = CAT(uim)
        try:
            uim.monitor_card = True
            uim.on_card_change = cat.card_changed
            self.assertEqual(uim.poll_events(0), [])
            self.assertEqual(uim.observed_sms_identity, b'1234567890')
            uim.register_events(7, {1: struct.pack('<I', 1)})
            uim.release(7)
            cat.cached_menu = b'old menu'
            uim.iccid = b'9876543210'
            self.assertEqual(uim.poll_events(10), [])
            self.assertEqual(uim.observed_sms_identity, b'9876543210')
            self.assertIsNone(cat.cached_menu)
        finally:
            uim.shutdown()

    def test_profile_change_after_pin_lock_clears_cached_stk(self):
        uim = TestUIM()
        cat = CAT(uim)
        try:
            uim.on_card_change = cat.card_changed
            uim.register_events(7, {1: struct.pack('<I', 1)})
            uim.poll_events(0)
            cat.cached_menu = b'old menu'
            uim.state = 2
            uim.poll_events(10)
            self.assertEqual(cat.cached_menu, b'old menu')
            uim.iccid = b'9876543210'
            uim.state = 7
            uim.poll_events(20)
            self.assertIsNone(cat.cached_menu)
        finally:
            uim.shutdown()

    def test_pin_protection_and_retries_trigger_card_event(self):
        uim = TestUIM()
        try:
            uim.pin = bytes((0, 3, 3, 10, 0, 0, 0))
            uim.register_events(7, {1: struct.pack('<I', 0x11)})
            self.assertEqual(uim.poll_events(0), [])
            uim.pin = bytes((0, 2, 3, 10, 0, 0, 0))
            frames = uim.poll_events(10)
            self.assertEqual([struct.unpack_from('<H', frame, 9)[0] for frame in frames], [0x32])
            uim.pin = b'\x00' * 7
            self.assertEqual(uim.poll_events(20), [])
            uim.pin = bytes((0, 2, 2, 10, 0, 0, 0))
            frames = uim.poll_events(30)
            self.assertEqual([struct.unpack_from('<H', frame, 9)[0] for frame in frames], [0x32])
        finally:
            uim.shutdown()


if __name__ == '__main__':
    unittest.main()
