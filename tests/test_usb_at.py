import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

from zxic_qmi.usb_at import USBAT


class ATRTest(unittest.TestCase):
    def test_queries_atr_after_enabling_notifications(self):
        at = object.__new__(USBAT)
        at.atr, at.lines = None, b''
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
