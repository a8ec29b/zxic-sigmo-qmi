import unittest
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from zxic_qmi.uim import Malformed, Unsupported
from zxic_qmi.ussd import at_request, parse_notification
from zxic_qmi.usb_at import ATCommandError


class USSDHelpersTest(unittest.TestCase):
    def test_qmi_ascii_dial_string_to_at(self):
        self.assertEqual(at_request(b'\x01\x05*123#'), 'AT+CUSD=1,"*123#",15')

    def test_invalid_or_unsupported_payloads(self):
        for value in (b'', b'\x01\x02*', b'\x01\x00'):
            with self.subTest(value=value), self.assertRaises(Malformed):
                at_request(value)
        for value in (b'\x03\x02\x00A', b'\x01\x01"', b'\x01\x01@', b'\x01\x01_'):
            with self.subTest(value=value), self.assertRaises(Unsupported):
                at_request(value)

    def test_parse_status_text_with_comma_and_dcs(self):
        self.assertEqual(parse_notification('+CUSD: 1,"Hello, world",15'), (1, 'Hello, world', 15))
        self.assertEqual(parse_notification('+CUSD: 2'), (2, None, None))
        self.assertEqual(parse_notification('+CUSD: 0,"0041",72'), (0, '0041', 72))

    def test_reject_invalid_notification(self):
        for line in ('+CUSD: 6', '+CUSD: 0,"x",256', '+CUSD: 0,"x",bad'):
            with self.subTest(line=line), self.assertRaises(ValueError):
                parse_notification(line)


class VoiceUSSDTest(unittest.TestCase):
    def setUp(self):
        from zxic_qmi.ussd import VoiceUSSD

        class AT:
            def __init__(self):
                self.commands = []
                self.on_command = None

            def at(self, command):
                self.commands.append(command)
                if self.on_command:
                    self.on_command(command)

        self.at = AT()
        self.now = 0
        self.voice = VoiceUSSD(self.at, lambda: self.now)

    @staticmethod
    def req(message, values=None, client=1, transaction=7):
        from zxic_qmi.qmux import Request
        return Request(9, client, transaction, message, values or {})

    @staticmethod
    def values(frame):
        import struct
        values = {}
        payload = frame[13:]
        while payload:
            tag, size = struct.unpack_from('<BH', payload)
            values[tag] = payload[3:3 + size]
            payload = payload[3 + size:]
        return values

    def test_notification_during_at_command_completes_pending_request(self):
        self.voice.request(self.req(3, {0x16: b'\1'}))
        self.at.on_command = lambda _: self.voice.notifications.put('+CUSD: 1,"Choose, please",15')
        self.assertIsNone(self.voice.request(self.req(0x3a, {1: b'\1\5*123#'})))
        frames = self.voice.poll()
        self.assertEqual(len(frames), 2)
        self.assertEqual(frames[0][7:11], b'\x07\x00\x3a\x00')
        self.assertEqual(self.values(frames[0])[0x12], b'\x01\x0eChoose, please')
        self.assertEqual(frames[1][9:11], b'\x3e\x00')
        self.assertEqual(self.values(frames[1])[1], b'\2')
        self.assertTrue(self.voice.waiting)
        response = self.voice.request(self.req(0x3b, {1: b'\1\1' + b'1'}))
        self.assertEqual(self.values(response)[2], b'\0\0\0\0')

    def test_timeout_fails_without_replaying_and_requires_cancel(self):
        req = self.req(0x3a, {1: b'\1\5*123#'})
        self.voice.request(req)
        self.now = 25
        self.assertNotEqual(self.values(self.voice.poll()[0])[2], b'\0\0\0\0')
        with self.assertRaises(RuntimeError):
            self.voice.request(req)
        self.voice.request(self.req(0x3c))
        self.voice.request(req)
        self.assertEqual(self.at.commands, ['AT+CUSD=1,"*123#",15', 'AT+CUSD=2', 'AT+CUSD=1,"*123#",15'])

    def test_explicit_originate_rejection_allows_new_request(self):
        req = self.req(0x3a, {1: b'\1\5*123#'})
        self.at.on_command = lambda _: (_ for _ in ()).throw(ATCommandError('rejected'))
        with self.assertRaises(ATCommandError):
            self.voice.request(req)
        self.assertFalse(self.voice.uncertain)
        self.assertIsNone(self.voice.owner)
        self.assertIsNone(self.voice.pending)
        self.at.on_command = None
        self.assertIsNone(self.voice.request(req))

    def test_explicit_answer_rejection_preserves_interactive_session(self):
        self.voice.request(self.req(0x3a, {1: b'\1\5*123#'}))
        self.voice.notifications.put('+CUSD: 1,"Choose",15')
        self.voice.poll()
        self.at.on_command = lambda _: (_ for _ in ()).throw(ATCommandError('rejected'))
        answer = self.req(0x3b, {1: b'\1\1' + b'1'})
        with self.assertRaises(ATCommandError):
            self.voice.request(answer)
        self.assertTrue(self.voice.waiting)
        self.assertFalse(self.voice.uncertain)
        self.assertEqual(self.voice.owner, 1)
        self.at.on_command = None
        self.voice.request(answer)
        self.assertFalse(self.voice.waiting)

    def test_cancel_fails_pending_transaction(self):
        self.voice.request(self.req(0x3a, {1: b'\1\5*123#'}))
        self.voice.request(self.req(0x3c))
        frames = self.voice.poll()
        self.assertEqual(len(frames), 1)
        self.assertNotEqual(self.values(frames[0])[2], b'\0\0\0\0')

    def test_device_reports_unsupported_request(self):
        self.voice.request(self.req(0x3a, {1: b'\1\5*123#'}))
        self.voice.notifications.put('+CUSD: 4')
        frame, = self.voice.poll()
        self.assertEqual(self.values(frame)[2], b'\x01\x00\x5e\x00')
        self.assertFalse(self.voice.uncertain)

    def test_late_notification_after_timeout_does_not_resume_session(self):
        self.voice.request(self.req(3, {0x16: b'\1'}))
        req = self.req(0x3a, {1: b'\1\5*123#'})
        self.voice.request(req)
        self.now = 25
        self.voice.poll()
        self.voice.notifications.put('+CUSD: 1,"Late menu",15')
        self.assertEqual(self.voice.poll(), [])
        self.assertTrue(self.voice.uncertain)
        self.assertFalse(self.voice.waiting)
        with self.assertRaises(RuntimeError):
            self.voice.request(req)
        self.voice.request(self.req(0x3c))
        self.voice.request(req)

    def test_cancel_discards_queued_response_before_new_session(self):
        self.voice.request(self.req(3, {0x16: b'\1'}))
        self.voice.request(self.req(0x3a, {1: b'\1\5*123#'}))
        self.voice.notifications.put('+CUSD: 1,"Old menu",15')
        self.at.on_command = lambda command: (
            self.voice.notifications.put('+CUSD: 2') if command == 'AT+CUSD=2' else None
        )
        self.voice.request(self.req(0x3c))
        self.voice.request(self.req(0x3a, {1: b'\1\5*456#'}, transaction=8))
        cancelled = self.voice.poll()
        self.assertEqual(len(cancelled), 1)
        self.assertEqual(cancelled[0][7:11], b'\x07\x00\x3a\x00')
        self.assertFalse(self.voice.waiting)
        self.voice.notifications.put('+CUSD: 0,"New result",15')
        frames = self.voice.poll()
        self.assertEqual(frames[0][7:11], b'\x08\x00\x3a\x00')
        self.assertEqual(self.values(frames[0])[0x12], b'\1\x0aNew result')

    def test_unknown_network_encoding_is_not_reported_as_success(self):
        self.voice.request(self.req(0x3a, {1: b'\1\5*123#'}))
        self.voice.notifications.put('+CUSD: 0,"0041",72')
        self.assertNotEqual(self.values(self.voice.poll()[0])[2], b'\0\0\0\0')
        self.assertTrue(self.voice.uncertain)

    def test_releasing_client_discards_pending_response(self):
        self.voice.request(self.req(0x3a, {1: b'\1\5*123#'}))
        self.voice.release(1)
        self.now = 30
        self.assertEqual(self.voice.poll(), [])
        self.assertTrue(self.voice.uncertain)

    def test_releasing_client_discards_queued_reply_and_its_indications(self):
        self.voice.request(self.req(3, {0x16: b'\1'}, client=1))
        self.voice.request(self.req(3, {0x16: b'\1'}, client=2))
        self.voice.request(self.req(0x3a, {1: b'\1\5*123#'}, client=1))
        self.voice.event(0x3d)
        self.voice.request(self.req(0x3c, client=1))
        self.voice.release(1)
        self.voice.request(self.req(3, {0x16: b'\1'}, client=1))
        frames = self.voice.poll()
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0][5], 2)
        self.assertEqual(frames[0][9:11], b'\x3d\x00')

    def test_only_owner_can_answer_or_cancel_an_interactive_session(self):
        self.voice.request(self.req(0x3a, {1: b'\1\5*123#'}))
        self.voice.notifications.put('+CUSD: 1,"Choose",15')
        self.voice.poll()
        for request in (self.req(0x3b, {1: b'\1\1' + b'1'}, client=2),
                        self.req(0x3c, client=2)):
            with self.subTest(message=request.message), self.assertRaisesRegex(RuntimeError, 'another client'):
                self.voice.request(request)
        self.assertEqual(self.at.commands, ['AT+CUSD=1,"*123#",15'])
        self.voice.release(1)
        self.assertFalse(self.voice.waiting)
        self.assertTrue(self.voice.uncertain)
        self.voice.request(self.req(0x3c, client=2))
        self.assertFalse(self.voice.uncertain)

    def test_unsolicited_menu_can_be_claimed_by_responding_client(self):
        self.voice.notifications.put('+CUSD: 1,"Choose",15')
        self.voice.poll()
        self.voice.request(self.req(0x3b, {1: b'\1\1' + b'1'}, client=2))
        self.assertEqual(self.voice.owner, 2)
        with self.assertRaisesRegex(RuntimeError, 'not ready'):
            self.voice.request(self.req(0x3a, {1: b'\1\5*123#'}, client=2))
        self.now = 25
        self.assertEqual(self.voice.poll(), [])
        self.assertTrue(self.voice.uncertain)
        self.assertIsNone(self.voice.owner)


class USSDDispatchTest(unittest.TestCase):
    def test_relay_configuration_enables_experimental_ussd(self):
        from zxic_qmi.__main__ import main

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'relay.json'
            config.write_text('{"experimental_ussd": true}')
            at = MagicMock()
            at.__enter__.return_value = at
            args = ['zxic_qmi', '--device', '3-4', '--experimental-ims-relay', str(config),
                    '--auth-db', str(Path(directory) / 'auth.db'), '--wms-db', str(Path(directory) / 'wms.db')]
            with patch('sys.argv', args), patch('zxic_qmi.__main__.USBAT', return_value=at), \
                 patch('zxic_qmi.__main__.UIM'), patch('zxic_qmi.__main__.DMS'), \
                 patch('zxic_qmi.__main__.NAS'), patch('zxic_qmi.__main__.CAT'), \
                 patch('zxic_qmi.__main__.WMS'), \
                 patch('zxic_qmi.__main__.VoiceUSSD', side_effect=RuntimeError('voice configured')) as voice:
                with self.assertRaisesRegex(RuntimeError, 'voice configured'):
                    main()
                voice.assert_called_once()

    def test_pending_ussd_does_not_block_sim_and_uses_original_transaction(self):
        import struct
        from zxic_qmi.dispatch import Dispatcher
        from zxic_qmi.ussd import VoiceUSSD

        class AT:
            def at(self, command):
                pass

        class UIM:
            euicc_channels = set()
            def request(self, message, tlvs, client=None):
                return [(0x10, b'card')]

        def frame(service, message, tlvs, transaction):
            payload = b''.join(struct.pack('<BH', tag, len(data)) + data for tag, data in tlvs)
            body = struct.pack('<BHHH', 0, transaction, message, len(payload)) + payload
            return struct.pack('<BHBBB', 1, len(body) + 5, 0, service, 1) + body

        voice = VoiceUSSD(AT(), lambda: 0)
        dispatcher = Dispatcher(UIM(), None, None, None, voice=voice)
        self.assertEqual(dispatcher.submit(frame(9, 0x3a, [(1, b'\1\5*123#')], 19)), [])
        self.assertEqual(VoiceUSSDTest.values(dispatcher.submit(frame(11, 0x2f, [], 20))[0])[0x10], b'card')
        voice.notifications.put('+CUSD: 0,"Balance",15')
        reply = dispatcher.drain()[0]
        self.assertEqual(reply[7:11], b'\x13\x00\x3a\x00')
        self.assertEqual(VoiceUSSDTest.values(reply)[0x12], b'\1\7Balance')

    def test_usb_observer_reassembles_ussd_notification(self):
        from zxic_qmi.usb_at import USBAT
        at = object.__new__(USBAT)
        at.lines, at.sms_pending, at.sms_event, at.stk_event, at.awaiting_terminal = b'', False, None, None, False
        events = []
        at.ussd_event = events.append
        at._observe(b'\r\n+CUSD: 1,"Choose,')
        at._observe(b' please",15\r\n')
        self.assertEqual(events, ['+CUSD: 1,"Choose, please",15'])


if __name__ == '__main__':
    unittest.main()
