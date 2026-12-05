import unittest
import threading
import ctypes
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

from zxic_qmi.usb_at import ATCommandError, USBAT


class ATWriteTest(unittest.TestCase):
    def test_interruption_during_write_or_read_leaves_command_pending(self):
        def full_write(_handle, _port, _wire, length, count, _timeout):
            ctypes.cast(count, ctypes.POINTER(ctypes.c_int))[0] = length
            return 0

        for stage in ('write', 'read'):
            with self.subTest(stage=stage):
                at = object.__new__(USBAT)
                at.handle, at.port, at.awaiting_terminal = None, 4, False
                with patch('zxic_qmi.usb_at.usb.libusb_bulk_transfer') as transfer, \
                        patch.object(at, 'read') as read:
                    transfer.side_effect = SystemExit('interrupted') if stage == 'write' else full_write
                    read.side_effect = SystemExit('interrupted')
                    with self.assertRaises(SystemExit):
                        at._at('AT+CFUN=0')
                    self.assertTrue(at.awaiting_terminal)

    def test_short_write_fails_without_reading_or_retrying(self):
        at = object.__new__(USBAT)
        at.handle, at.port, at.awaiting_terminal = None, 4, False
        with patch.object(at, 'read') as read, patch('zxic_qmi.usb_at.usb.libusb_bulk_transfer') as transfer:
            def short_write(_handle, _port, _wire, length, count, _timeout):
                ctypes.cast(count, ctypes.POINTER(ctypes.c_int))[0] = length - 1
                return 0
            transfer.side_effect = short_write
            with self.assertRaisesRegex(RuntimeError, '已写入 2/3 字节'):
                at._at('AT')
            transfer.assert_called_once()
            read.assert_not_called()

    def test_timeout_blocks_next_command_until_late_terminal(self):
        at = object.__new__(USBAT)
        at.handle, at.port, at.awaiting_terminal = None, 4, False
        at.lines, at.sms_pending, at.sms_event, at.stk_event = b'', False, None, None
        def full_write(_handle, _port, _wire, length, count, _timeout):
            ctypes.cast(count, ctypes.POINTER(ctypes.c_int))[0] = length
            return 0
        with patch('zxic_qmi.usb_at.usb.libusb_bulk_transfer', side_effect=full_write) as transfer:
            with self.assertRaises(RuntimeError):
                at._at('AT+CGACT=1,3', timeout=0)
            with self.assertRaisesRegex(RuntimeError, '尚未收到结束响应'):
                at._at('AT+CGACT?')
            self.assertEqual(transfer.call_count, 1)
            at._observe(b'\r\n+CEREG: 2\r\n')
            self.assertTrue(at.awaiting_terminal)
            at._observe(b'\r\n+CME ERROR: 30\r')
            self.assertTrue(at.awaiting_terminal)
            at._observe(b'\n')
            self.assertFalse(at.awaiting_terminal)
            with patch.object(at, 'read', return_value=b'\r\nOK\r\n'):
                self.assertIn('OK', at._at('AT+CGACT?'))

    def test_sms_prompt_timeout_blocks_followup_command(self):
        at = object.__new__(USBAT)
        at.handle, at.port, at.awaiting_terminal = None, 4, False
        def full_write(_handle, _port, _wire, length, count, _timeout):
            ctypes.cast(count, ctypes.POINTER(ctypes.c_int))[0] = length
            return 0
        with patch('zxic_qmi.usb_at.usb.libusb_bulk_transfer', side_effect=full_write) as transfer, \
             patch('zxic_qmi.usb_at.time.monotonic', side_effect=[0, 11]):
            with self.assertRaisesRegex(RuntimeError, '短信输入提示'):
                at._at_pdu('AT+CMGS=1', b'\0\1')
            with self.assertRaisesRegex(RuntimeError, '尚未收到结束响应'):
                at._at('AT')
            self.assertEqual(transfer.call_count, 1)

    def test_full_write_reads_response(self):
        at = object.__new__(USBAT)
        at.handle, at.port, at.awaiting_terminal = None, 4, False
        with patch.object(at, 'read', return_value=b'\r\nOK\r\n') as read, patch('zxic_qmi.usb_at.usb.libusb_bulk_transfer') as transfer:
            def full_write(_handle, _port, _wire, length, count, _timeout):
                ctypes.cast(count, ctypes.POINTER(ctypes.c_int))[0] = length
                return 0
            transfer.side_effect = full_write
            self.assertEqual(at._at('AT'), '\r\nOK\r\n')
            transfer.assert_called_once()
            read.assert_called_once()

    def test_terminal_error_is_distinguished_from_timeout(self):
        at = object.__new__(USBAT)
        at.handle, at.port, at.awaiting_terminal = None, 4, False
        def full_write(_handle, _port, _wire, length, count, _timeout):
            ctypes.cast(count, ctypes.POINTER(ctypes.c_int))[0] = length
            return 0
        with patch('zxic_qmi.usb_at.usb.libusb_bulk_transfer', side_effect=full_write):
            with patch.object(at, 'read', return_value=b'\r\n+CME ERROR: 15\r\n'):
                with self.assertRaises(ATCommandError):
                    at._at('AT')
            with patch.object(at, 'read', return_value=b''):
                with self.assertRaises(RuntimeError) as caught:
                    at._at('AT', timeout=0)
                self.assertNotIsInstance(caught.exception, ATCommandError)
            at.awaiting_terminal = False
            with patch.object(at, 'read', return_value=b'\r\n+NOTICE: ERROR status\r\n\r\nOK\r\n'):
                self.assertIn('OK', at._at('AT'))


class ATRTest(unittest.TestCase):
    def test_monitor_failure_is_reported_to_main_loop(self):
        at = object.__new__(USBAT)
        at.lock = threading.Lock()
        at.monitor_stop = threading.Event()
        at.monitor_error = None
        def disconnect(_timeout):
            raise RuntimeError('USB 读取失败：-4')
        at.read = disconnect
        at._monitor_atr()
        with self.assertRaisesRegex(RuntimeError, 'USB AT 监听已停止') as error:
            at.check_health()
        self.assertIn('-4', str(error.exception.__cause__))

    def test_get_atr_queries_current_value_and_discards_old_value(self):
        at = object.__new__(USBAT)
        at.lock, at.lines, at.atr, at.stk_event, at.awaiting_terminal = threading.Lock(), b'', b'old', None, False
        at.atr_supported = True
        at.sms_event, at.sms_pending = None, False

        def query(command):
            self.assertEqual(command, 'AT+ZCARDATR?')
            at._observe(b'+ZCARDATR: 1,"3B80812F82AC"\r\n')

        at._at = query
        with redirect_stdout(StringIO()):
            self.assertEqual(at.get_atr(), bytes.fromhex('3B80812F82AC'))
        at._at = lambda command: None
        self.assertIsNone(at.get_atr())

    def test_queries_atr_after_enabling_notifications(self):
        at = object.__new__(USBAT)
        at.atr, at.lines, at.stk_event, at.awaiting_terminal = None, b'', None, False
        at.sms_event, at.sms_pending = None, False
        commands = []

        def command(value):
            commands.append(value)
            if value == 'AT+ZCARDATR?' and len(commands) == 1:
                return '+ZCARDATR: 0\r\nOK\r\n'
            if value == 'AT+ZCARDATR?':
                at._observe(b'+ZCARDATR: 1,"3B80812F82AC"\r\n')
                return '+ZCARDATR: 1,"3B80812F82AC"\r\nOK\r\n'
            return 'OK\r\n'

        at.at = command
        with patch('zxic_qmi.usb_at.threading.Thread') as thread, redirect_stdout(StringIO()):
            at.start_atr_notifications()
        self.assertEqual(commands, ['AT+ZCARDATR?', 'AT+ZCARDATR=1', 'AT+ZCARDATR?'])
        self.assertEqual(at.atr, bytes.fromhex('3B80812F82AC'))
        thread.return_value.start.assert_called_once()

    def test_unsupported_atr_does_not_disable_notification_monitor(self):
        at = object.__new__(USBAT)
        at.atr_supported, at.atr_mode, at.lock = True, None, threading.Lock()
        at.at = lambda command: (_ for _ in ()).throw(ATCommandError('ERROR'))
        with patch('zxic_qmi.usb_at.threading.Thread') as thread, self.assertLogs(level='WARNING'):
            at.start_atr_notifications()
        self.assertFalse(at.atr_supported)
        self.assertIsNone(at.get_atr())
        thread.return_value.start.assert_called_once()

    def test_atr_transport_failure_is_not_ignored(self):
        at = object.__new__(USBAT)
        at.at = lambda command: (_ for _ in ()).throw(RuntimeError('USB timeout'))
        with patch('zxic_qmi.usb_at.threading.Thread') as thread:
            with self.assertRaisesRegex(RuntimeError, 'USB timeout'):
                at.start_atr_notifications()
        thread.assert_not_called()

    def test_unsupported_atr_notification_still_allows_query(self):
        at = object.__new__(USBAT)
        at.atr_supported, at.atr_mode, at.atr = True, None, None
        def command(value):
            if value == 'AT+ZCARDATR?':
                return '+ZCARDATR: 0\r\nOK\r\n'
            raise ATCommandError('ERROR')
        at.at = command
        with patch('zxic_qmi.usb_at.threading.Thread') as thread, self.assertLogs(level='WARNING'):
            at.start_atr_notifications()
        self.assertTrue(at.atr_supported)
        self.assertIsNone(at.atr_mode)
        thread.return_value.start.assert_called_once()

    def test_sms_notifications_survive_split_usb_reads(self):
        at = object.__new__(USBAT)
        at.lines, at.stk_event, at.sms_pending, at.awaiting_terminal = b'', None, False, False
        events = []
        at.sms_event = events.append
        at._observe(b'\r\n+CMT: ,4\r\n0001')
        at._observe(b'020304\r\n+CMTI: "SM",7\r\n')
        self.assertEqual(events, [('direct', bytes.fromhex('0001020304')), ('stored', '+CMTI: "SM",7')])

    def test_sms_pdu_length_and_interleaved_notifications(self):
        at = object.__new__(USBAT)
        at.lines, at.stk_event, at.sms_pending, at.awaiting_terminal = b'', None, False, False
        events = []
        at.sms_event = events.append
        at._observe(b'+CMT: ,4\r\n+CMTI: "SM",7\r\n02912101020304\r\n')
        self.assertEqual(events, [('stored', '+CMTI: "SM",7'),
                                  ('direct', bytes.fromhex('02912101020304'))])
        with self.assertLogs(level='WARNING'):
            at._observe(b'+CMT: ,4\r\n00010203\r\n')
        self.assertEqual(len(events), 2)

    def test_incomplete_sms_does_not_capture_an_at_response_pdu(self):
        at = object.__new__(USBAT)
        at.lines, at.stk_event, at.sms_pending, at.awaiting_terminal = b'', None, False, False
        events = []
        at.sms_event = events.append
        at._observe(b'+CMT: ,4\r\n+CMGR: 0,,4\r\n0001020304\r\nOK\r\n')
        self.assertEqual(events, [])
        self.assertFalse(at.sms_pending)

    def test_registration_notifications_do_not_interrupt_direct_sms(self):
        at = object.__new__(USBAT)
        at.lines, at.stk_event, at.sms_pending, at.awaiting_terminal = b'', None, False, False
        events = []
        at.sms_event = events.append
        at._observe(b'+CMT: ,4\r\n+CREG: 1\r\n+CGREG: 5\r\n+CEREG: 5\r\n0001020304\r\n')
        self.assertEqual(events, [('direct', bytes.fromhex('0001020304'))])

    def test_vendor_refresh_notification_survives_split_usb_reads(self):
        at = object.__new__(USBAT)
        at.lines, at.stk_event, at.sms_pending, at.awaiting_terminal = b'', None, False, False
        at.sms_event = None
        output = StringIO()
        with redirect_stdout(output):
            at._observe(b'\r\n+ZREFRESH')
            at._observe(b'IND: 1,2\r\n')
        self.assertEqual(output.getvalue(), '疑似 SIM 刷新通知：+ZREFRESHIND: 1,2\n')


if __name__ == '__main__':
    unittest.main()
