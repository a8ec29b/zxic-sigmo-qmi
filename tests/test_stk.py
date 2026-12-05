import unittest
import struct
import queue
from unittest.mock import patch

from zxic_qmi.stk import CAT, proactive_command
from zxic_qmi.__main__ import main
from zxic_qmi.control import Control


class FakeUIM:
    def __init__(self):
        self.at = type('AT', (), {})()
        self.commands = []

    def _exchange(self, channel, command):
        self.commands.append((channel, command))
        return bytes.fromhex('9100')


class ProactiveCommandTest(unittest.TestCase):
    def test_usb_open_notifications_reach_cat_queue(self):
        event = '+ZUPCI: 37,1,0,6553544B2E6D65,1,240,,,50726F66696C6573,,0'

        class FakeAT:
            def __enter__(self):
                self.stk_event(event)  # USBAT reads its initial buffer during open.
                return self

            def __exit__(self, *_args):
                pass

            def start_atr_notifications(self):
                raise RuntimeError('stop after USB open')

        at = FakeAT()
        with patch('sys.argv', ['zxic_qmi', '--device', '3-4']), \
             patch('zxic_qmi.__main__.USBAT', return_value=at), \
             self.assertRaisesRegex(RuntimeError, 'stop after USB open'):
            main()
        notifications = at.stk_event.__self__
        cat = CAT(FakeUIM(), notifications)
        cat.process_notifications()
        cat.request(4, 1, {0x10: b'\x08\x00\x00\x00'})
        self.assertIn(proactive_command(event), cat.process_notifications()[0])

    def test_events_captured_before_cat_initialization_are_retained(self):
        uim = FakeUIM()
        notifications = queue.SimpleQueue()
        event = '+ZUPCI: 37,1,0,6553544B2E6D65,1,240,,,50726F66696C6573,,0'
        notifications.put(event)
        cat = CAT(uim, notifications)
        cat.process_notifications()
        cat.request(4, 1, {0x10: b'\x08\x00\x00\x00'})
        self.assertIn(proactive_command(event), cat.process_notifications()[0])

    def test_observed_setup_menu(self):
        event = '+ZUPCI: 37,1,0,6553544B2E6D65,2,240,,,50726F66696C6573,,241,,,446F776E6C6F6164,,0'
        self.assertEqual(proactive_command(event), bytes.fromhex(
            'D02881030125008202818285076553544B2E6D65'
            '8F09F050726F66696C65738F09F1446F776E6C6F6164'))

    def test_observed_display_text(self):
        event = '+ZUPCI: 33,1,0,4,"5345205354413A204F4B"'
        self.assertEqual(proactive_command(event), bytes.fromhex(
            'D0168103012100820281028D0B045345205354413A204F4B'))

    def test_observed_get_input(self):
        event = '+ZUPCI: 35,1,1,4,"496E707574204368616C6C656E6765",0,64'
        self.assertEqual(proactive_command(event), bytes.fromhex(
            'D01F8103012301820281028D1004496E707574204368616C6C656E6765'
            '91020040'))

    def test_long_select_item_uses_ber_long_length(self):
        event = '+ZUPCI: 36,1,0,546F6F6C73,9,255,,,2A2A45584954204D454E552A2A,,1,,,4279706173732053544B204D656E75,,2,,,50726F63657373204E6F74696669636174696F6E,,3,,,52656D6F7465204D616E6167656D656E74,,4,,,4163746976617465204C6963656E7365,,5,,,5365727669636520436F6465,,6,,,446562756720496E666F,,222,,,5265626F6F74,,223,,,466163746F7279205265736574,,,0'
        command = proactive_command(event)
        self.assertEqual(command[:2], b'\xd0\x81')
        self.assertEqual(command[2], len(command) - 3)
        self.assertIn(bytes.fromhex('8F0B06446562756720496E666F'), command)

    def test_rejects_unmapped_command(self):
        with self.assertRaises(ValueError):
            proactive_command('+ZUPCI: 99,1,0')

    def test_event_after_cache_read_is_delivered_to_cat_client(self):
        uim = FakeUIM()
        cat = CAT(uim)
        event = '+ZUPCI: 37,1,0,6553544B2E6D65,1,240,,,50726F66696C6573,,0'
        uim.at.stk_event(event)
        self.assertEqual(cat.process_notifications(), [])
        cat.request(4, 1, {0x10: b'\x08\x00\x00\x00'})
        frames = cat.process_notifications()
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0][4:7], b'\x0a\x04\x04')
        self.assertIn(proactive_command(event), frames[0])

    def test_repeated_subscription_does_not_replay_menu_already_delivered(self):
        uim = FakeUIM()
        cat = CAT(uim)
        event = '+ZUPCI: 37,1,0,6553544B2E6D65,1,240,,,50726F66696C6573,,0'
        cat.request(1, 1, {0x10: b'\x08'})
        cat.request(1, 0x2d, {1: b'\x05', 0x10: b'\x01\x09'})
        uim.at.stk_event(event)
        self.assertEqual(len(cat.process_notifications()), 1)
        cat.request(1, 1, {0x10: b'\x08'})
        self.assertEqual(cat.process_notifications(), [])
        cat.release(1)
        cat.request(1, 1, {0x10: b'\x08'})
        self.assertEqual(len(cat.process_notifications()), 1)

    def test_cat_envelope_and_terminal_response_use_zsim(self):
        uim = FakeUIM()
        cat = CAT(uim)
        envelope = bytes.fromhex('D307820201819001F2')
        value = struct.pack('<HH', 0, len(envelope)) + envelope
        self.assertEqual(cat.request(1, 0x22, {1: value}), [(0x10, bytes.fromhex('910000'))])
        self.assertEqual(uim.commands[-1][1], bytes.fromhex('80C2000009D307820201819001F200'))
        response = bytes.fromhex('810301240082028281830100900106')
        cat.request(1, 0x21, {1: struct.pack('<IH', 7, len(response)) + response})
        self.assertEqual(uim.commands[-1][1], bytes.fromhex('801400000F810301240082028281830100900106'))

    def test_new_profile_replays_menu_even_if_cache_was_queried(self):
        uim = FakeUIM()
        cat = CAT(uim)
        cat.request(1, 0x2d, {1: b'\x05', 0x10: b'\x01\x09'})
        uim.at.stk_event('+ZUPCI: 37,1,0,6553544B2E6D65,1,240,,,50726F66696C6573,,0')
        cat.process_notifications()
        cat.request(1, 0x2f, {1: struct.pack('<I', 1)})
        cat.request(1, 1, {0x10: b'\x08\x00\x00\x00'})
        self.assertEqual(len(cat.process_notifications()), 1)

    def test_released_client_drops_queued_events_and_replays_menu(self):
        uim = FakeUIM()
        cat = CAT(uim)
        control = Control(cat=cat)
        control.request(0x22, {1: b'\x0a'})
        cat.request(1, 1, {0x10: b'\x08'})
        menu = '+ZUPCI: 37,1,0,6553544B2E6D65,1,240,,,50726F66696C6573,,0'
        uim.at.stk_event(menu)
        cat.process_notifications()
        cat.request(1, 1, {0x10: b'\x08'})
        control.request(0x23, {1: b'\x0a\x01'})
        self.assertEqual(cat.process_notifications(), [])
        self.assertEqual(control.request(0x22, {1: b'\x0a'}), [(1, b'\x0a\x01')])
        cat.request(1, 1, {0x10: b'\x08'})
        frames = cat.process_notifications()
        self.assertEqual(len(frames), 1)
        self.assertIn(proactive_command(menu), frames[0])

    def test_other_client_cannot_unsubscribe_current_client(self):
        cat = CAT(FakeUIM())
        cat.request(1, 1, {0x10: b'\x08'})
        cat.request(2, 1, {0x10: b'\x00'})
        self.assertEqual(cat.client, 1)


if __name__ == '__main__':
    unittest.main()
