import unittest

from zxic_qmi.uim import Malformed, Unsupported
from zxic_qmi.ussd import at_request, parse_notification


class USSDHelpersTest(unittest.TestCase):
    def test_qmi_ascii_dial_string_to_at(self):
        self.assertEqual(at_request(b'\x01\x05*123#'), 'AT+CUSD=1,"*123#",15')

    def test_invalid_or_unsupported_payloads(self):
        for value in (b'', b'\x01\x02*', b'\x01\x00'):
            with self.subTest(value=value), self.assertRaises(Malformed):
                at_request(value)
        for value in (b'\x03\x02\x00A', b'\x01\x01"', b'\x01\x01@'):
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
