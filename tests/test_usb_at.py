import unittest
import threading
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

from zxic_qmi.usb_at import USBAT


class ATRTest(unittest.TestCase):
    def test_get_atr_queries_current_value_and_discards_old_value(self):
        at = object.__new__(USBAT)
        at.lock, at.lines, at.atr, at.stk_event = threading.Lock(), b'', b'old', None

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


if __name__ == '__main__':
    unittest.main()
