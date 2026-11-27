import unittest
import threading
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

from zxic_qmi.usb_at import USBAT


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
        at.lock, at.lines, at.atr, at.stk_event = threading.Lock(), b'', b'old', None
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
        at.atr, at.lines, at.stk_event = None, b'', None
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

    def test_sms_notifications_survive_split_usb_reads(self):
        at = object.__new__(USBAT)
        at.lines, at.stk_event, at.sms_pending = b'', None, False
        events = []
        at.sms_event = events.append
        at._observe(b'\r\n+CMT: ,4\r\n0001')
        at._observe(b'020304\r\n+CMTI: "SM",7\r\n')
        self.assertEqual(events, [('direct', bytes.fromhex('0001020304')), ('stored', '+CMTI: "SM",7')])


if __name__ == '__main__':
    unittest.main()
