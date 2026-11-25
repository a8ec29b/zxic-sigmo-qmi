import struct
import unittest

from zxic_qmi.qmux import Request, translate
from zxic_qmi.uim import UIM


def request(message, tlvs, transaction=0x1234):
    payload = b''.join(struct.pack('<BH', tag, len(value)) + value for tag, value in tlvs)
    body = struct.pack('<BHHH', 0, transaction, message, len(payload)) + payload
    return struct.pack('<BHBBB', 1, len(body) + 5, 0, 0x0B, 7) + body


def decode_response(frame):
    assert len(frame) == int.from_bytes(frame[1:3], 'little') + 1
    kind, transaction, message, length = struct.unpack_from('<BHHH', frame, 6)
    assert kind == 2 and length == len(frame) - 13
    payload = frame[13:]
    values = {}
    while payload:
        tag, size = struct.unpack_from('<BH', payload)
        values[tag] = payload[3:3 + size]
        payload = payload[3 + size:]
    return transaction, message, values


class FakeAT:
    def __init__(self):
        self.commands = []

    def at(self, command):
        self.commands.append(command)
        if command.startswith('AT+CCHO='):
            return '\r\n1\r\n\r\nOK\r\n'
        if command.startswith('AT+ZSIM='):
            return '\r\n+ZSIM: 8,"12346A82",0\r\n\r\nOK\r\n'
        if command == 'AT+CCHC=1':
            return '\r\nOK\r\n'
        raise RuntimeError('failed')


class UIMTest(unittest.TestCase):
    def test_logical_channel_and_status_word(self):
        at = FakeAT()
        uim = UIM(at)
        opened = translate(request(0x42, [(1, b'\x01'), (0x10, b'\x02\xA0\x00')]), uim)
        transaction, message, values = decode_response(opened)
        self.assertEqual((transaction, message), (0x1234, 0x42))
        self.assertEqual(values[2], b'\0\0\0\0')
        self.assertEqual(values[0x10], b'\x01')
        apdu = b'\x80\xE2\x91\x00'
        sent = translate(request(0x3B, [(1, b'\x01'), (0x10, b'\x01'), (2, struct.pack('<H', len(apdu)) + apdu)]), uim)
        self.assertEqual(decode_response(sent)[2][0x10], b'\x04\x00\x12\x34\x6A\x82')
        self.assertEqual(at.commands[-1], 'AT+ZSIM=8,81E29100,0')
        closed = translate(request(0x3F, [(1, b'\x01'), (0x11, b'\x01')]), uim)
        self.assertEqual(decode_response(closed)[2][2], b'\0\0\0\0')
        self.assertEqual(at.commands[-1], 'AT+CCHC=1')

    def test_failed_apdu_is_not_retried(self):
        class FailingAT(FakeAT):
            def at(self, command):
                self.commands.append(command)
                raise RuntimeError('timeout')
        at = FailingAT()
        frame = request(0x3B, [(1, b'\x01'), (0x10, b'\x00'), (2, b'\x04\x00\x00\xA4\x00\x00')])
        result = translate(frame, UIM(at))
        self.assertEqual(decode_response(result)[2][2], struct.pack('<HH', 1, 3))
        self.assertEqual(len(at.commands), 1)

    def test_authentication_is_not_replayed_after_timeout(self):
        class FailingAT(FakeAT):
            def at(self, command):
                self.commands.append(command)
                raise RuntimeError('timeout')
        at = FailingAT()
        uim = UIM(at)
        command = b'\x00\x88\x00\x81\x22\x10' + bytes(range(16)) + b'\x10' + bytes(range(16))
        frame = request(0x3B, [(1, b'\x01'), (0x10, b'\x00'), (2, struct.pack('<H', len(command)) + command)])
        translate(frame, uim)
        translate(frame, uim)
        self.assertEqual(len(at.commands), 1)
        self.assertTrue(at.commands[0].endswith('00,0'))

    def test_unsupported_slot_does_not_use_device(self):
        at = FakeAT()
        result = translate(request(0x42, [(1, b'\x02'), (0x10, b'\x02\xA0\x00')]), UIM(at))
        self.assertEqual(decode_response(result)[2][2], struct.pack('<HH', 1, 94))
        self.assertEqual(at.commands, [])

    def test_card_and_slot_status_and_iccid_use_observed_values(self):
        class CardAT(FakeAT):
            def at(self, command):
                self.commands.append(command)
                if command == 'AT+CPIN?':
                    return '+CPIN: READY\r\nOK\r\n'
                if command == 'AT+CRSM=192,12032,0,0,15':
                    return '+CRSM: 144,0,"620782054221002601"\r\nOK\r\n'
                if command == 'AT+CRSM=178,12032,1,4,38':
                    return '+CRSM: 144,0,"61094F07A0000000871002FFFFFFFF"\r\nOK\r\n'
                if command == 'AT+CRSM=176,12258,0,0,10':
                    return '+CRSM: 144,0,"01020304050607080910"\r\nOK\r\n'
                raise RuntimeError('unexpected command')
        at = CardAT()
        uim = UIM(at)
        card = decode_response(translate(request(0x2F, []), uim))[2][0x10]
        self.assertEqual(card[:9], b'\x00\x00' + b'\xff\xff' * 3 + b'\x01')
        self.assertEqual(card[9:15], b'\x01\x00\x00\x00\x00\x01')
        self.assertEqual(card[15:22], b'\x02\x07\x00\x00\x00\x00\x07')
        self.assertEqual(card[-7:], b'\x00' * 7)
        slot = decode_response(translate(request(0x47, []), uim))[2][0x10]
        self.assertEqual(slot, b'\x01' + struct.pack('<IIBB', 2, 1, 1, 0))
        values = decode_response(translate(request(0x20, [(1, b'\x00\x00'), (2, b'\xe2\x2f\x02\x00\x3f'), (3, b'\x00\x00\x0a\x00')]), uim))[2]
        self.assertEqual(values[0x10], b'\x90\x00')
        self.assertEqual(values[0x11], b'\x0a\x00\x01\x02\x03\x04\x05\x06\x07\x08\x09\x10')

    def test_absent_card_does_not_claim_an_application(self):
        class AbsentAT(FakeAT):
            def at(self, command):
                raise RuntimeError('设备命令失败：+CME ERROR: 10')
        uim = UIM(AbsentAT())
        card = decode_response(translate(request(0x2F, []), uim))[2][0x10]
        self.assertEqual(card, b'\xff\xff' * 4 + b'\x01\x00\x00\x00\x00\x00\x00')
        slot = decode_response(translate(request(0x47, []), uim))[2][0x10]
        self.assertEqual(slot, b'\x01' + struct.pack('<IIBB', 1, 1, 1, 0))

    def test_qmux_rejects_truncated_tlv(self):
        frame = request(0x42, [(1, b'\x01')])
        broken = frame[:-1]
        with self.assertRaises(Exception):
            Request.parse(broken)


if __name__ == '__main__':
    unittest.main()

class AuthenticateTest(unittest.TestCase):
    def test_authentication_get_response_and_status(self):
        class AuthAT(FakeAT):
            def at(self, command):
                if command.startswith('AT+ZSIM='):
                    self.commands.append(command)
                    if command.startswith('AT+ZSIM=80,0188'):
                        return '\r\n+ZSIM: 4,"6104",0\r\n\r\nOK\r\n'
                    return '\r\n+ZSIM: 12,"DC00AABB9000",0\r\n\r\nOK\r\n'
                return super().at(command)
        at = AuthAT()
        auth = b'\x03\x22\x00\x10' + bytes(range(16)) + b'\x10' + bytes(range(16))
        result = translate(request(0x34, [(1, b'\x00\x00'), (2, auth)]), UIM(at))
        values = decode_response(result)[2]
        self.assertEqual(values[0x11], b'\x04\x00\xDC\x00\xAA\xBB')
        self.assertEqual(at.commands[-1], 'AT+CCHC=1')
        self.assertIn('AT+ZSIM=10,01C0000004,0', at.commands)
