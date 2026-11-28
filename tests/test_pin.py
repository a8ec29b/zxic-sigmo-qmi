import struct
import unittest

from test_uim import decode_response, request
from zxic_qmi.qmux import translate
from zxic_qmi.uim import UIM


class FakeAT:
    def __init__(self):
        self.commands = []
        self.error = None

    def at(self, command):
        self.commands.append(command)
        if self.error:
            raise RuntimeError(self.error)
        return '\r\nOK\r\n'


class PINTest(unittest.TestCase):
    def setUp(self):
        self.at = FakeAT()
        self.uim = UIM(self.at)
        self.addCleanup(self.uim.shutdown)

    def send(self, message, value, session=b'\0\0', extra=()):
        frame = request(message, [(1, session), (2, value), *extra])
        return decode_response(translate(frame, self.uim))[2][2]

    def test_pin_requests_translate_to_single_at_operation(self):
        examples = [
            (0x25, b'\x01\x01\x041234', 'AT+CLCK="SC",1,"1234"'),
            (0x25, b'\x01\x00\x041234', 'AT+CLCK="SC",0,"1234"'),
            (0x26, b'\x01\x041234', 'AT+CPIN="1234"'),
            (0x27, b'\x01\x0812345678\x044321', 'AT+CPIN="12345678","4321"'),
            (0x28, b'\x01\x041234\x044321', 'AT+CPWD="SC","1234","4321"'),
        ]
        for message, payload, command in examples:
            with self.subTest(message=message, command=command):
                self.at.commands.clear()
                self.assertEqual(self.send(message, payload), b'\0' * 4)
                self.assertEqual(self.at.commands, [command])

    def test_invalid_credentials_and_unsupported_session_never_reach_device(self):
        for payload in (b'\x01\x0412"4', b'\x01\x04123', b'\x01\x03123', b'\x01\x041234x'):
            self.assertEqual(self.send(0x26, payload), struct.pack('<HH', 1, 1))
        self.assertEqual(self.send(0x26, b'\x02\x041234'), struct.pack('<HH', 1, 94))
        self.assertEqual(self.send(0x26, b'\x01\x041234', session=b'\x01\0'), struct.pack('<HH', 1, 94))
        self.assertEqual(self.send(0x26, b'\x01\x041234', extra=((0x11, b'\1'),)), struct.pack('<HH', 1, 94))
        self.assertEqual(self.at.commands, [])

    def test_explicit_cme_errors_map_without_retry(self):
        for cme, qmi in ((11, 104), (12, 106), (16, 12), (100, 3)):
            self.at.error = f'+CME ERROR: {cme}'
            before = len(self.at.commands)
            self.assertEqual(self.send(0x26, b'\x01\x041234'), struct.pack('<HH', 1, qmi))
            self.assertEqual(len(self.at.commands), before + 1)


if __name__ == '__main__':
    unittest.main()
