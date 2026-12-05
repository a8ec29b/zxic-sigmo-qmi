import struct
import unittest
import hashlib
import tempfile
import os
import sqlite3
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

from zxic_qmi.qmux import Request, translate
from zxic_qmi.control import Control
from zxic_qmi.uim import UIM
from zxic_qmi.usb_at import ATCommandError, USBAT


def request(message, tlvs, transaction=0x1234, client=7):
    payload = b''.join(struct.pack('<BH', tag, len(value)) + value for tag, value in tlvs)
    body = struct.pack('<BHHH', 0, transaction, message, len(payload)) + payload
    return struct.pack('<BHBBB', 1, len(body) + 5, 0, 0x0B, client) + body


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
        self.atr = None

    def at(self, command):
        self.commands.append(command)
        if command.startswith('AT+ZSIM='):
            if command == 'AT+ZSIM=10,0070000001,0':
                return '\r\n+ZSIM: 6,"019000",0\r\n\r\nOK\r\n'
            if command == 'AT+ZSIM=8,00708001,0' or command.startswith('AT+ZSIM=') and bytes.fromhex(command.split(',')[1])[1:3] == b'\xa4\x04':
                return '\r\n+ZSIM: 4,"9000",0\r\n\r\nOK\r\n'
            return '\r\n+ZSIM: 8,"12346A82",0\r\n\r\nOK\r\n'
        raise RuntimeError('failed')

    def get_atr(self):
        return self.atr


class UIMTest(unittest.TestCase):
    def test_proactive_status_keeps_directory_and_file_data(self):
        class PendingAT(FakeAT):
            def at(self, command):
                self.commands.append(command)
                if command == 'AT+CRSM=192,12032,0,0,15':
                    return '+CRSM: 145,69,"620782054221000D02"\r\nOK\r\n'
                if ';' in command:
                    return '+CRSM: 145,69,"610A4F08A000000087100201FF"\r\n+CRSM: 144,0,"FFFFFFFFFFFFFFFFFFFFFFFFFF"\r\nOK\r\n'
                if command == 'AT+CRSM=176,12258,0,0,10':
                    return '+CRSM: 145,69,"01020304050607080910"\r\nOK\r\n'
                raise AssertionError(command)

        uim = UIM(PendingAT())
        self.assertEqual(uim.usim_applications(), [bytes.fromhex('A000000087100201')])
        tlvs = [(1, b'\x00\x00'), (2, bytes.fromhex('E22F02003F')), (3, bytes.fromhex('00000A00'))]
        values = decode_response(translate(request(0x20, tlvs), uim))[2]
        self.assertEqual(values[0x10], b'\x90\x00')
        self.assertEqual(values[0x11], bytes.fromhex('0A0001020304050607080910'))
        uim.shutdown()

    def test_directory_records_are_read_together_or_individually_on_rejection(self):
        aid = bytes.fromhex('A000000087100201')
        class DirectoryAT(FakeAT):
            def __init__(self, reject=False):
                super().__init__()
                self.reject = reject
            def at(self, command):
                self.commands.append(command)
                if command == 'AT+CRSM=192,12032,0,0,15':
                    return '+CRSM: 144,0,"620782054221000D02"\r\nOK\r\n'
                if ';' in command:
                    if self.reject:
                        raise ATCommandError('ERROR')
                    return '+CRSM: 144,0,"610A4F08A000000087100201FF"\r\n+CRSM: 144,0,"FFFFFFFFFFFFFFFFFFFFFFFFFF"\r\nOK\r\n'
                if command == 'AT+CRSM=178,12032,1,4,13':
                    return '+CRSM: 144,0,"610A4F08A000000087100201FF"\r\nOK\r\n'
                if command == 'AT+CRSM=178,12032,2,4,13':
                    return '+CRSM: 144,0,"FFFFFFFFFFFFFFFFFFFFFFFFFF"\r\nOK\r\n'
                raise AssertionError(command)
        for reject in (False, True):
            with self.subTest(reject=reject):
                at = DirectoryAT(reject)
                uim = UIM(at)
                self.assertEqual(uim.usim_applications(), [aid])
                self.assertEqual(len(at.commands), 4 if reject else 2)
                uim.shutdown()

    def test_write_record_uses_selected_usim_channel_once(self):
        class WriteAT(FakeAT):
            def at(self, command):
                self.commands.append(command)
                apdu = bytes.fromhex(command.split(',')[1])
                if apdu == bytes.fromhex('0070000001'):
                    result = '019000'
                elif apdu[1] == 0xDC:
                    result = '6982'
                else:
                    result = '9000'
                return f'+ZSIM: {len(result)},"{result}",0\r\nOK\r\n'

        at = WriteAT()
        uim = UIM(at)
        uim.usim_applications = lambda: [bytes.fromhex('A000000087100201')]
        payload = bytes.fromhex('FF0791683108108300F8FFFF')
        value = struct.pack('<HH', 1, len(payload)) + payload
        tlvs = [(1, b'\x00\x00'), (2, bytes.fromhex('406F04003FFF7F')), (3, value)]
        values = decode_response(translate(request(0x23, tlvs), uim))[2]
        self.assertEqual(values[0x10], bytes.fromhex('6982'))
        writes = [cmd for cmd in at.commands if cmd.startswith('AT+ZSIM=') and bytes.fromhex(cmd.split(',')[1])[1] == 0xDC]
        self.assertEqual(len(writes), 1)
        self.assertEqual(bytes.fromhex(writes[0].split(',')[1]), bytes.fromhex('01DC01040C') + payload)
        self.assertFalse(uim.channels)
        uim.shutdown()

    def test_write_transparent_mf_uses_crsm_and_rejects_malformed_write(self):
        class WriteAT(FakeAT):
            def at(self, command):
                self.commands.append(command)
                return '+CRSM: 144,0\r\nOK\r\n'
        at = WriteAT()
        uim = UIM(at)
        file_tlv = bytes.fromhex('E22F02003F')
        tlvs = [(1, b'\x00\x00'), (2, file_tlv), (3, bytes.fromhex('02000300112233'))]
        values = decode_response(translate(request(0x22, tlvs), uim))[2]
        self.assertEqual(values[0x10], bytes.fromhex('9000'))
        self.assertEqual(at.commands, ['AT+CRSM=214,12258,0,2,3,"112233"'])
        tlvs[-1] = (3, bytes.fromhex('02000400112233'))
        self.assertEqual(decode_response(translate(request(0x22, tlvs), uim))[2][2], struct.pack('<HH', 1, 1))
        self.assertEqual(len(at.commands), 1)
        uim.shutdown()

    def test_write_transport_failure_is_not_retried(self):
        class WriteAT(FakeAT):
            def at(self, command):
                self.commands.append(command)
                raise RuntimeError('response timeout')
        at = WriteAT()
        uim = UIM(at)
        tlvs = [(1, b'\x00\x00'), (2, bytes.fromhex('E22F02003F')), (3, bytes.fromhex('00000100AA'))]
        values = decode_response(translate(request(0x22, tlvs), uim))[2]
        self.assertEqual(values[2], struct.pack('<HH', 1, 3))
        self.assertEqual(len(at.commands), 1)
        uim.shutdown()

    def test_shutdown_after_transport_failure_skips_channel_io_and_closes_database(self):
        at = FakeAT()
        uim = UIM(at)
        uim.channels.update((1, 2))
        uim.shutdown(close_channels=False)
        self.assertEqual(at.commands, [])
        with self.assertRaises(sqlite3.ProgrammingError):
            uim.auth_db.execute('SELECT 1')

    def test_normal_shutdown_closes_open_channels(self):
        at = FakeAT()
        uim = UIM(at)
        uim.channels.add(1)
        uim.shutdown()
        self.assertEqual(at.commands, ['AT+ZSIM=8,00708001,0'])

    def test_client_release_closes_only_its_channel(self):
        at = FakeAT()
        uim = UIM(at)
        control = Control(uim=uim)
        control.clients[11].update((7, 8))
        try:
            translate(request(0x42, [(1, b'\x01'), (0x10, b'\x02\xa0\x00')]), uim)
            self.assertEqual(uim.channel_clients, {1: 7})
            control.request(0x23, {1: b'\x0b\x08'})
            self.assertEqual(uim.channels, {1})
            control.request(0x23, {1: b'\x0b\x07'})
            self.assertEqual(at.commands[-1], 'AT+ZSIM=8,00708001,0')
            self.assertFalse(uim.channels)
            self.assertFalse(uim.channel_clients)
        finally:
            uim.shutdown()

    def test_reallocated_channel_rejects_other_client(self):
        at = FakeAT()
        uim = UIM(at)
        opened = [(1, b'\x01'), (0x10, b'\x02\xa0\x00')]
        close = [(1, b'\x01'), (0x11, b'\x01')]
        send = [(1, b'\x01'), (0x10, b'\x01'), (2, b'\x04\x00\x00\xc0\x00\x00')]
        try:
            translate(request(0x42, opened), uim)
            translate(request(0x3f, close), uim)
            translate(request(0x42, opened, client=8), uim)
            before = list(at.commands)
            for message, tlvs in ((0x3b, send), (0x3f, close)):
                response = translate(request(message, tlvs), uim)
                self.assertEqual(decode_response(response)[2][2], struct.pack('<HH', 1, 1))
            self.assertEqual(at.commands, before)
            self.assertEqual(uim.channel_clients, {1: 8})
            self.assertEqual(decode_response(translate(request(0x3b, send, client=8), uim))[2][2], b'\0' * 4)
            basic = [(1, b'\x01'), (0x10, b'\x00'), (2, b'\x04\x00\x00\xc0\x00\x00')]
            self.assertEqual(decode_response(translate(request(0x3b, basic), uim))[2][2], b'\0' * 4)
            self.assertEqual(decode_response(translate(request(0x3f, close, client=8), uim))[2][2], b'\0' * 4)
        finally:
            uim.shutdown()

    def test_failed_close_is_not_retried_on_client_release(self):
        class FailingCloseAT(FakeAT):
            def at(self, command):
                if command == 'AT+ZSIM=8,00708001,0':
                    self.commands.append(command)
                    raise RuntimeError('close result unknown')
                return super().at(command)

        at = FailingCloseAT()
        uim = UIM(at)
        control = Control(uim=uim)
        control.clients[11].add(7)
        try:
            translate(request(0x42, [(1, b'\x01'), (0x10, b'\x02\xa0\x00')]), uim)
            result = translate(request(0x3f, [(1, b'\x01'), (0x11, b'\x01')]), uim)
            self.assertEqual(decode_response(result)[2][2], struct.pack('<HH', 1, 3))
            control.request(0x23, {1: b'\x0b\x07'})
            self.assertEqual(at.commands.count('AT+ZSIM=8,00708001,0'), 1)
            self.assertTrue(uim.client_in_use(7))
            control.clients[11].update(range(1, 7))
            self.assertEqual(control.request(0x22, {1: b'\x0b'}), [(1, b'\x0b\x08')])
        finally:
            uim.shutdown()
        self.assertEqual(at.commands.count('AT+ZSIM=8,00708001,0'), 1)

    def test_failed_release_cleanup_reserves_client_without_retry(self):
        class FailingCloseAT(FakeAT):
            def at(self, command):
                if command == 'AT+ZSIM=8,00708001,0':
                    self.commands.append(command)
                    raise RuntimeError('close result unknown')
                return super().at(command)

        at = FailingCloseAT()
        uim = UIM(at)
        control = Control(uim=uim)
        control.clients[11].add(7)
        try:
            translate(request(0x42, [(1, b'\x01'), (0x10, b'\x02\xa0\x00')]), uim)
            with self.assertLogs(level='WARNING'):
                control.request(0x23, {1: b'\x0b\x07'})
            self.assertTrue(uim.client_in_use(7))
            self.assertEqual(at.commands.count('AT+ZSIM=8,00708001,0'), 1)
        finally:
            uim.shutdown()
        self.assertEqual(at.commands.count('AT+ZSIM=8,00708001,0'), 1)

    def test_open_retries_select_only_after_explicit_parameter_error(self):
        aid = bytes.fromhex('A000000087100201')
        class SelectAT(FakeAT):
            def at(self, command):
                self.commands.append(command)
                if command == 'AT+ZSIM=10,0070000001,0':
                    return '+ZSIM: 6,019000,0\r\nOK\r\n'
                if command.startswith('AT+ZSIM='):
                    apdu = bytes.fromhex(command.split(',')[1])
                    if apdu[1:4] == b'\xa4\x04\x00':
                        return '+ZSIM: 4,6A86,0\r\nOK\r\n'
                    if apdu[1:4] == b'\xa4\x04\x04':
                        return '+ZSIM: 4,9000,0\r\nOK\r\n'
                    if apdu[1:3] == b'\x70\x80':
                        return '+ZSIM: 4,9000,0\r\nOK\r\n'
                raise RuntimeError('unexpected APDU')
        at = SelectAT()
        uim = UIM(at)
        self.assertEqual(uim.open({0x10: bytes([len(aid)]) + aid}), [(0x10, b'\x01')])
        self.assertEqual(len(at.commands), 3)
        uim.shutdown()

    def test_zero_length_reads_the_rest_of_transparent_file_in_chunks(self):
        class FileAT(FakeAT):
            def at(self, command):
                self.commands.append(command)
                if command == 'AT+CRSM=192,12258,0,0,15':
                    return '+CRSM: 144,0,"62048002012D"\r\nOK\r\n'
                if command == 'AT+CRSM=176,12258,0,0,255':
                    return '+CRSM: 144,0,"' + 'AB' * 255 + '"\r\nOK\r\n'
                if command == 'AT+CRSM=176,12258,0,255,46':
                    return '+CRSM: 144,0,"' + 'CD' * 46 + '"\r\nOK\r\n'
                raise RuntimeError(command)
        at = FileAT()
        uim = UIM(at)
        tlvs = [(1, b'\x00\x00'), (2, b'\xe2\x2f\x02\x00\x3f'), (3, b'\0\0\0\0')]
        result = decode_response(translate(request(0x20, tlvs), uim))[2]
        self.assertEqual(result[0x11], struct.pack('<H', 301) + b'\xab' * 255 + b'\xcd' * 46)
        self.assertEqual(len(at.commands), 3)
        uim.shutdown()

    def test_atr_notification_and_qmi_response(self):
        at = FakeAT()
        uim = UIM(at)
        frame = request(0x41, [(1, b'\x01')])
        self.assertEqual(decode_response(translate(frame, uim))[2][2], struct.pack('<HH', 1, 94))
        observer = object.__new__(USBAT)
        observer.lines, observer.atr, observer.awaiting_terminal = b'', None, False
        observer.sms_pending, observer.sms_event = False, None
        observer._observe(b'\r\n+ZCARDATR: "3B80')
        self.assertIsNone(observer.atr)
        with redirect_stdout(StringIO()):
            observer._observe(b'812F82AC"\r\n')
        at.atr = observer.atr
        response = decode_response(translate(frame, uim))[2]
        self.assertEqual(response[0x10], b'\x06\x3b\x80\x81\x2f\x82\xac')
        with redirect_stdout(StringIO()):
            observer._observe(b'+ZCARDATR: 1,"3B80812F82AC"\r\n')
        self.assertEqual(observer.atr, at.atr)

    def test_ef_dir_attributes_and_record(self):
        class DirectoryAT(FakeAT):
            def at(self, command):
                replies = {
                    'AT+CRSM=192,12032,0,0,15': '621A8205422100260283022F008A01058B032F060A8002004C8801F0',
                    'AT+CRSM=192,12038,0,0,15': '62198205422100301083022F068A01058B032F060A800203008800',
                    'AT+CRSM=178,12038,10,4,48': '800101900080015AA40683010A950108' + 'FF' * 32,
                    'AT+CRSM=178,12032,1,4,38': '61094F07A0000000871002' + 'FF' * 27,
                }
                return '+CRSM: 144,0,"' + replies[command] + '"\r\nOK\r\n'
        uim = UIM(DirectoryAT())
        file_tlvs = [(1, b'\x00\x00'), (2, b'\x00\x2f\x02\x00\x3f')]
        attrs = decode_response(translate(request(0x24, file_tlvs), uim))[2]
        self.assertEqual(attrs[2], b'\0\0\0\0')
        self.assertEqual(struct.unpack('<HHBHH', attrs[0x11][:9]), (76, 0x2f00, 2, 38, 2))
        self.assertEqual(attrs[0x11][9:24], b'\x00\x00\x00' + b'\x04\x08\x00' + b'\x01\x00\x00' + b'\x04\x08\x00' * 2)
        record = decode_response(translate(request(0x21, file_tlvs + [(3, b'\x01\x00\x26\x00')]), uim))[2]
        self.assertEqual(record[0x10], b'\x90\x00')
        self.assertEqual(len(record[0x11]), 40)

    def test_rejects_other_sim_file_paths(self):
        uim = UIM(FakeAT())
        result = translate(request(0x24, [(1, b'\x00\x00'), (2, b'\x00\x2f\x04\x00\x3f\x20\x7f')]), uim)
        self.assertEqual(decode_response(result)[2][2], struct.pack('<HH', 1, 94))

    def test_usim_telecom_file_access_reselects_application_and_path(self):
        aid = bytes.fromhex('A000000087100201')
        class USIM(UIM):
            def usim_applications(self):
                return [aid]
            def open(self, tlvs):
                return [(0x10, b'\x01')]
            def close(self, tlvs):
                self.closed = True
                return []
            def send(self, tlvs):
                command = tlvs[2][2:]
                self.commands.append(command)
                data = b'\x90\x00' if command[1] == 0xA4 else b'abc\x90\x00'
                return [(0x10, struct.pack('<H', len(data)) + data)]
        uim = USIM(FakeAT())
        uim.commands, uim.closed = [], False
        tlvs = {1: b'\x00\x00', 2: bytes.fromhex('E56F06003FFF7F107F')}
        with uim.file_access(tlvs) as (file_id, read):
            self.assertEqual(read(192, file_id, 0, 0, 15), (b'\x90\x00', b''))
            self.assertEqual(read(178, file_id, 1, 4, 3), (b'\x90\x00', b'abc'))
        select_aid = bytes.fromhex('00A4040408') + aid
        select_path = bytes.fromhex('00A40804047F106FE5')
        self.assertEqual(uim.commands, [select_aid, select_path, bytes.fromhex('00B2010403')])
        self.assertTrue(uim.closed)
        uim.shutdown()

    def test_isim_file_access_uses_explicit_directory_aid(self):
        isim = bytes.fromhex('A000000087100401')
        class Card(UIM):
            def directory_applications(self):
                return [bytes.fromhex('A000000087100201'), isim]
            def open(self, tlvs):
                self.opened = tlvs[0x10]
                return [(0x10, b'\x01')]
            def close(self, tlvs):
                return []
            def send(self, tlvs):
                command = tlvs[2][2:]
                self.commands.append(command)
                result = bytes.fromhex('620582014183026F029000') if command[1] == 0xA4 else b'abc\x90\x00'
                return [(0x10, struct.pack('<H', len(result)) + result)]
        uim = Card(FakeAT())
        uim.commands = []
        session = b'\x04' + bytes([len(isim)]) + isim
        with uim.file_access({1: session, 2: bytes.fromhex('026F04003FFF7F')}) as (file_id, read):
            self.assertEqual(read(176, file_id, 0, 0, 3), (b'\x90\x00', b'abc'))
        self.assertEqual(uim.opened, bytes([len(isim)]) + isim)
        self.assertEqual(uim.commands, [bytes.fromhex('00A40004026F02'), bytes.fromhex('00B0000003')])
        from zxic_qmi.uim import Unsupported
        with self.assertRaises(Unsupported):
            with uim.file_access({1: session[:-1] + b'\x02', 2: bytes.fromhex('026F04003FFF7F')}):
                pass
        uim.shutdown()

    def test_isim_attributes_return_card_access_rules(self):
        isim = bytes.fromhex('A000000087100401')
        class Card(UIM):
            def directory_applications(self):
                return [isim]
            def open(self, tlvs):
                return [(0x10, b'\x01')]
            def close(self, tlvs):
                return []
            def send(self, tlvs):
                command = tlvs[2][2:]
                if command[1] == 0xA4:
                    result = {
                        b'\x6f\x02': '62178202412183026F028A01058B036F060580020009880138',
                        b'\x6f\x06': '621A8205422100361683026F068A01058B036F0614800204A48801B8',
                    }[command[-2:]]
                else:
                    result = '800102A40683010A950108800101A406830101950108'
                response = bytes.fromhex(result + '9000')
                return [(0x10, struct.pack('<H', len(response)) + response)]
        uim = Card(FakeAT())
        session = b'\x04' + bytes([len(isim)]) + isim
        attrs = dict(uim.file_attributes({1: session, 2: bytes.fromhex('026F04003FFF7F')}))
        self.assertEqual(attrs[0x10], b'\x90\x00')
        self.assertEqual(struct.unpack('<HH', attrs[0x11][:4]), (9, 0x6f02))
        self.assertEqual(attrs[0x11][9:15], bytes.fromhex('040100040800'))
        uim.shutdown()

    def test_increase_security_is_not_append_security(self):
        uim = UIM(FakeAT())
        fcp = bytes.fromhex('621482054621000a0283022f008b032f060180020014')
        arr_fcp = bytes.fromhex('620782054221003001')
        rules = bytes.fromhex('800101900080010497008401329000')
        def read(command, fid, *args):
            if command == 192:
                return b'\x90\x00', fcp if fid == 0x2F00 else arr_fcp
            return b'\x90\x00', rules
        attrs = dict(uim._file_attributes(0x2F00, read, 0x2F06))[0x11]
        self.assertEqual(attrs[15:18], b'\x00\x00\x00')

    def test_directory_attributes_ignore_resize_rule(self):
        uim = UIM(FakeAT())
        fcp = bytes.fromhex('621a8205422100230383022f008a01058b032f0608800200698801f0')
        arr_fcp = bytes.fromhex('621a8205422100280a83022f068a01058b032f060280020190880130')
        rules = bytes.fromhex('8401d4a40683010a950108800102a40683010a9501088001019000')
        def read(command, fid, *args):
            if command == 192:
                return b'\x90\x00', fcp if fid == 0x2F00 else arr_fcp
            return b'\x90\x00', rules
        attrs = dict(uim._file_attributes(0x2F00, read, 0x2F06))[0x11]
        self.assertEqual(struct.unpack('<HHBHH', attrs[:9]), (105, 0x2f00, 2, 35, 3))
        self.assertEqual(attrs[9:15], bytes.fromhex('000000040800'))

    def test_imsi_attributes_preserve_pin1_and_adm_rules(self):
        uim = UIM(FakeAT())
        fcp = bytes.fromhex('62178202412183026f078a01058b036f060580020009880138')
        arr_fcp = bytes.fromhex('621a8205422100361683026f068a01058b036f0614800204a48801b8')
        rules = bytes.fromhex('800102a40683010a950108800101a406830101950108')
        def read(command, fid, *args):
            if command == 192:
                return b'\x90\x00', fcp if fid == 0x6F07 else arr_fcp
            return b'\x90\x00', rules
        attrs = dict(uim._file_attributes(0x6F07, read, 0x6F06))[0x11]
        self.assertEqual(attrs[9:15], bytes.fromhex('040100040800'))

    def test_usim_file_access_uses_selected_application(self):
        aid = bytes.fromhex('A000000087100201')
        class USIM(UIM):
            def usim_applications(self):
                return [aid]
        class USIMAT(FakeAT):
            def at(self, command):
                if command in ('AT+ZSIM=10,0070000001,0', 'AT+ZSIM=8,00708001,0') or command.startswith('AT+ZSIM=') and bytes.fromhex(command.split(',')[1])[1:3] == b'\xa4\x04':
                    return super().at(command)
                if not command.startswith('AT+ZSIM='):
                    return super().at(command)
                self.commands.append(command)
                apdu = bytes.fromhex(command.split(',')[1])
                if apdu[1] == 0xA4:
                    fid = apdu[-2:]
                    payload = {
                        b'\x6f\xad': '62178202412183026FAD8A01058B036F060A80020004880118',
                        b'\x6f\x06': '621A8205422100301083026F068A01058B036F060A800203008801B8',
                    }[fid]
                elif apdu[1] == 0xB2:
                    payload = '800101900080015AA40683010A950108' + 'FF' * 32
                elif apdu[1] == 0xB0:
                    payload = '01020304'
                else:
                    raise RuntimeError('unexpected APDU')
                payload += '9000'
                return f'+ZSIM: {len(payload)},"{payload}",0\r\nOK\r\n'
        at = USIMAT()
        uim = USIM(at)
        file_tlvs = [(1, b'\x00\x00'), (2, b'\xad\x6f\x04\x00\x3f\xff\x7f')]
        attrs = decode_response(translate(request(0x24, file_tlvs), uim))[2]
        self.assertEqual(struct.unpack('<HHBHH', attrs[0x11][:9]), (4, 0x6fad, 0, 0, 0))
        data = decode_response(translate(request(0x20, file_tlvs + [(3, b'\x00\x00\x04\x00')]), uim))[2]
        self.assertEqual(data[0x11], b'\x04\x00\x01\x02\x03\x04')
        self.assertEqual(at.commands.count('AT+ZSIM=8,00708001,0'), 2)
        wrong_aid = b'\x04\x02\xa0\x00'
        result = translate(request(0x20, [(1, wrong_aid), *file_tlvs[1:], (3, b'\x00\x00\x04\x00')]), uim)
        self.assertEqual(decode_response(result)[2][2], struct.pack('<HH', 1, 94))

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
        self.assertEqual(at.commands[-1], 'AT+ZSIM=8,00708001,0')

    def test_channel_lifecycle_with_pending_proactive_command(self):
        class PendingAT(FakeAT):
            def at(self, command):
                self.commands.append(command)
                apdu = bytes.fromhex(command.split(',')[1])
                result = '01913A' if apdu == bytes.fromhex('0070000001') else '913A'
                return f'+ZSIM: {len(result)},"{result}",0\r\nOK\r\n'

        at = PendingAT()
        uim = UIM(at)
        for _ in range(4):
            opened = translate(request(0x42, [(1, b'\x01'), (0x10, b'\x02\xa0\x00')]), uim)
            self.assertEqual(decode_response(opened)[2][0x10], b'\x01')
            self.assertEqual(uim.channels, {1})
            self.assertEqual(uim.channel_clients, {1: 7})
            closed = translate(request(0x3F, [(1, b'\x01'), (0x11, b'\x01')]), uim)
            self.assertEqual(decode_response(closed)[2][2], b'\0\0\0\0')
            self.assertFalse(uim.channels)
            self.assertFalse(uim.channel_clients)
        self.assertEqual(at.commands.count('AT+ZSIM=8,00708001,0'), 4)
        uim.shutdown()

    def test_vendor_apdu_manages_channel_and_preserves_missing_status(self):
        class ManagedAT(FakeAT):
            def at(self, command):
                self.commands.append(command)
                apdu = bytes.fromhex(command.split(',')[1])
                if apdu == bytes.fromhex('0070000001'):
                    result = '019000'
                elif apdu == bytes.fromhex('00708001'):
                    result = '9000'
                elif apdu[1] == 0xA4:
                    result = '6A82' if apdu[5] == 0xFF else '610A'
                else:
                    raise AssertionError(command)
                return f'+ZSIM: {len(result)},"{result}",0\r\nOK\r\n'
        at = ManagedAT()
        uim = UIM(at)
        missing = translate(request(0x42, [(1, b'\x01'), (0x10, b'\x01\xff')]), uim)
        self.assertEqual(decode_response(missing)[2][2], struct.pack('<HH', 1, 94))
        self.assertFalse(uim.channels)
        opened = translate(request(0x42, [(1, b'\x01'), (0x10, b'\x01\xa0')]), uim)
        self.assertEqual(decode_response(opened)[2][0x10], b'\x01')
        self.assertEqual(uim.channels, {1})
        closed = translate(request(0x3F, [(1, b'\x01'), (0x11, b'\x01')]), uim)
        self.assertEqual(decode_response(closed)[2][2], b'\0\0\0\0')
        self.assertFalse(uim.channels)

    def test_reallocated_stale_channel_is_closed_before_next_open(self):
        at = FakeAT()
        uim = UIM(at)
        uim.channels.add(1)
        uim.euicc_channels.add(1)
        with self.assertRaisesRegex(RuntimeError, 'reallocated stale channel 1'):
            uim.open({0x10: b'\x02\xa0\x00'})
        self.assertEqual(at.commands[-1], 'AT+ZSIM=8,00708001,0')
        self.assertFalse(uim.channels)
        self.assertFalse(uim.euicc_channels)
        self.assertEqual(uim.open({0x10: b'\x02\xa0\x00'})[0][1], b'\x01')
        uim.close({0x11: b'\x01'})
        uim.shutdown()

    def test_euicc_proactive_status_preserves_result_data(self):
        class ProactiveAT(FakeAT):
            def at(self, command):
                apdu = bytes.fromhex(command.split(',')[1])
                if apdu[1] == 0xE2:
                    return '+ZSIM: 8,"1234910B",0\r\nOK\r\n'
                return super().at(command)

        uim = UIM(ProactiveAT())
        aid = bytes.fromhex('A0000005591010FFFFFFFF8900000100')
        uim.open({0x10: bytes([len(aid)]) + aid})
        command = b'\x80\xe2\x91\x00'
        tlvs = {0x10: b'\x01', 0x02: struct.pack('<H', len(command)) + command}
        self.assertEqual(dict(uim.send(tlvs))[0x10], b'\x04\x00\x12\x34\x90\x00')
        uim.close({0x11: b'\x01'})
        self.assertFalse(uim.euicc_channels)
        uim.open({0x10: b'\x02\xa0\x00'})
        self.assertEqual(dict(uim.send(tlvs))[0x10], b'\x04\x00\x12\x34\x91\x0b')

    def test_truncated_profile_list_recovers_only_matching_prefix(self):
        class ProfileAT:
            def __init__(self, mismatch=False, status='9000'):
                self.commands = []
                self.responses = iter(('6105', 'BF2D0611226104', '3344' + status,
                                       '6105', 'BF2D0611996104' if mismatch else 'BF2D0611226104',
                                       '33445566' + status))

            def at(self, command):
                self.commands.append(command)
                response = next(self.responses)
                return f'+ZSIM: {len(response)},{response},0\r\nOK\r\n'

        def send(uim, command):
            return dict(uim.send({0x10: b'\x01', 0x02: len(command).to_bytes(2, 'little') + command}))[0x10][2:]

        query = bytes.fromhex('81E2910010BF2D0D5C0B5A4F9F70909192939495B7')
        get = bytes.fromhex('81C0000005')
        for mismatch, status in ((False, '9000'), (False, '9101'), (True, '9000')):
            at = ProfileAT(mismatch, status)
            uim = UIM(at)
            uim.channels.add(1)
            uim.euicc_channels.add(1)
            self.assertEqual(send(uim, query), bytes.fromhex('6105'))
            self.assertEqual(send(uim, get), bytes.fromhex('BF2D0611226104'))
            with self.assertLogs(level='WARNING'):
                if mismatch:
                    with self.assertRaisesRegex(RuntimeError, 'changed during recovery'):
                        send(uim, bytes.fromhex('81C0000004'))
                else:
                    self.assertEqual(send(uim, bytes.fromhex('81C0000004')), bytes.fromhex('334455669000'))
            self.assertEqual(sum('E2910010BF2D' in command for command in at.commands), 2)
            uim.shutdown(close_channels=False)

    def test_invalid_first_profile_segment_recovers_read_only_query(self):
        class ProfileAT:
            def __init__(self):
                self.responses = iter(('6105', 'DEADBEEF9000', '6105', 'BF2D0211229000'))

            def at(self, command):
                response = next(self.responses)
                return f'+ZSIM: {len(response)},{response},0\r\nOK\r\n'

        uim = UIM(ProfileAT())
        uim.channels.add(1)
        uim.euicc_channels.add(1)
        def send(command):
            return dict(uim.send({0x10: b'\x01', 0x02: len(command).to_bytes(2, 'little') + command}))[0x10][2:]

        self.assertEqual(send(bytes.fromhex('81E2910010BF2D0D5C0B5A4F9F70909192939495B7')), bytes.fromhex('6105'))
        with self.assertLogs(level='WARNING'):
            self.assertEqual(send(bytes.fromhex('81C0000005')), bytes.fromhex('BF2D0211229000'))
        uim.shutdown(close_channels=False)

    def test_failed_profile_continuation_discards_partial_list(self):
        at = FakeAT()
        uim = UIM(at)
        uim.channels.add(1)
        uim.profile_reads[1] = (b'query', b'prefix')
        command = bytes.fromhex('81C0000000')
        tlvs = {0x10: b'\x01', 0x02: len(command).to_bytes(2, 'little') + command}
        with patch.object(uim, '_send_command', side_effect=TimeoutError('unknown result')):
            with self.assertRaises(TimeoutError):
                uim.send(tlvs)
        self.assertNotIn(1, uim.profile_reads)
        uim.shutdown(close_channels=False)

    def test_recovered_profile_remainder_respects_get_response_lengths(self):
        uim = UIM(FakeAT())
        uim.channels.add(1)
        uim.profile_remainders[1] = b'a' * 300
        get = bytes.fromhex('81C0000000')
        tlvs = {0x10: b'\x01', 0x02: len(get).to_bytes(2, 'little') + get}
        self.assertEqual(dict(uim.send(tlvs))[0x10][2:], b'a' * 256 + b'\x61\x2c')
        get = bytes.fromhex('81C000002C')
        tlvs[0x02] = len(get).to_bytes(2, 'little') + get
        self.assertEqual(dict(uim.send(tlvs))[0x10][2:], b'a' * 44 + b'\x90\x00')
        self.assertNotIn(1, uim.profile_remainders)
        uim.shutdown(close_channels=False)

    def test_corrupted_eid_response_retries_only_the_read_only_query(self):
        eid = bytes.fromhex('BF3E125A10') + bytes.fromhex('89' * 16) + b'\x90\x00'
        class EIDAT(FakeAT):
            def __init__(self):
                super().__init__()
                self.replies = iter((b'\x61\x15', b'\x00' + b'\xff' * 20 + b'\x90\x00',
                                     b'\x61\x15', eid))
            def at(self, command):
                if command.startswith('AT+ZSIM=') and bytes.fromhex(command.split(',')[1])[1] in (0xe2, 0xc0):
                    self.commands.append(command)
                    response = next(self.replies).hex().upper()
                    return f'+ZSIM: {len(response)},"{response}",0\r\nOK\r\n'
                return super().at(command)
        at = EIDAT()
        uim = UIM(at)
        aid = bytes.fromhex('A0000005591010FFFFFFFF8900000100')
        uim.open({0x10: bytes([len(aid)]) + aid})
        query = bytes.fromhex('81E2910006BF3E035C015A')
        get = bytes.fromhex('81C0000015')
        def send(command):
            return dict(uim.send({0x10: b'\x01', 0x02: struct.pack('<H', len(command)) + command}))[0x10][2:]
        try:
            self.assertEqual(send(query), b'\x61\x15')
            with self.assertLogs(level='WARNING'):
                self.assertEqual(send(get), eid)
            apdus = [bytes.fromhex(cmd.split(',')[1]) for cmd in at.commands if cmd.startswith('AT+ZSIM=')]
            self.assertEqual(apdus[-4:], [query, get, query, get])
        finally:
            uim.shutdown()

    def test_eid_recovery_does_not_apply_to_other_apdus(self):
        class ReplyAT(FakeAT):
            def at(self, command):
                if command.startswith('AT+ZSIM=') and bytes.fromhex(command.split(',')[1])[1] in (0xe2, 0xc0):
                    self.commands.append(command)
                    result = '6115' if bytes.fromhex(command.split(',')[1])[1] == 0xe2 else '00' + 'FF' * 20 + '9000'
                    return f'+ZSIM: {len(result)},"{result}",0\r\nOK\r\n'
                return super().at(command)
        at = ReplyAT()
        uim = UIM(at)
        aid = bytes.fromhex('A0000005591010FFFFFFFF8900000100')
        uim.open({0x10: bytes([len(aid)]) + aid})
        try:
            for command in (bytes.fromhex('81E2910003BF2200'), bytes.fromhex('81C0000015')):
                uim.send({0x10: b'\x01', 0x02: struct.pack('<H', len(command)) + command})
            self.assertEqual(len(at.commands), 4)
        finally:
            uim.shutdown()

    def test_eid_recovery_stops_after_one_unsuccessful_attempt(self):
        class CorruptAT(FakeAT):
            def at(self, command):
                if command.startswith('AT+ZSIM=') and bytes.fromhex(command.split(',')[1])[1] in (0xe2, 0xc0):
                    self.commands.append(command)
                    result = '6115' if bytes.fromhex(command.split(',')[1])[1] == 0xe2 else '00' + 'FF' * 20 + '9000'
                    return f'+ZSIM: {len(result)},"{result}",0\r\nOK\r\n'
                return super().at(command)
        at = CorruptAT()
        uim = UIM(at)
        aid = bytes.fromhex('A0000005591010FFFFFFFF8900000100')
        uim.open({0x10: bytes([len(aid)]) + aid})
        query = bytes.fromhex('81E2910006BF3E035C015A')
        get = bytes.fromhex('81C0000015')
        try:
            uim.send({0x10: b'\x01', 0x02: struct.pack('<H', len(query)) + query})
            with self.assertLogs(level='WARNING'):
                with self.assertRaisesRegex(RuntimeError, 'cannot recover eUICC EID response'):
                    uim.send({0x10: b'\x01', 0x02: struct.pack('<H', len(get)) + get})
            self.assertEqual(len(at.commands), 6)
        finally:
            uim.shutdown()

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

    def test_card_status_includes_isim_and_points_to_usim(self):
        isim = bytes.fromhex('A000000087100401')
        usim = bytes.fromhex('A000000087100201')
        class Card(UIM):
            def pin_state(self):
                return 7
            def directory_applications(self):
                return [isim, usim]
            def pin_status(self, state):
                return bytes((0, 3, 3, 10, 0, 0, 0))
        uim = Card(FakeAT())
        try:
            card = dict(uim.card_status())[0x10]
            self.assertEqual(card[:9], b'\x01\x00' + b'\xff\xff' * 3 + b'\x01')
            self.assertEqual(card[9:15], b'\x01\x00\x00\x00\x00\x02')
            self.assertEqual(card[15:30], b'\x05\x00\x00\x00\x00\x00\x08' + isim)
            self.assertEqual(card[30:37], b'\x00' * 7)
            self.assertEqual(card[37:52], b'\x02\x07\x00\x00\x00\x00\x08' + usim)
            self.assertEqual(card[52:], bytes((0, 3, 3, 10, 0, 0, 0)))
        finally:
            uim.shutdown()

    def test_card_pin_status_uses_vendor_retry_counts_and_protection(self):
        class PINAT:
            def __init__(self, enabled):
                self.enabled = enabled

            def at(self, command):
                if command == 'AT+ZRAP?':
                    return '+ZRAP: 3,3,10,10\r\nOK\r\n'
                if command == 'AT+CLCK="SC",2':
                    return f'+CLCK: {self.enabled}\r\nOK\r\n'
                raise AssertionError(command)

        for enabled, pin_state in ((0, 3), (1, 2)):
            uim = UIM(PINAT(enabled))
            try:
                self.assertEqual(uim.pin_status(7), bytes((0, pin_state, 3, 10, 0, 0, 0)))
                self.assertEqual(uim.pin_status(2), bytes((0, 1, 3, 10, 0, 0, 0)))
                self.assertEqual(uim.pin_status(3), bytes((0, 4, 3, 10, 0, 0, 0)))
            finally:
                uim.shutdown()

    def test_qmux_rejects_truncated_tlv(self):
        frame = request(0x42, [(1, b'\x01')])
        broken = frame[:-1]
        with self.assertRaises(Exception):
            Request.parse(broken)


if __name__ == '__main__':
    unittest.main()

class AuthenticateTest(unittest.TestCase):
    def test_same_aka_challenge_with_different_apdu_parameters_is_not_replayed(self):
        class FailedAT:
            def __init__(self):
                self.commands = []
            def at(self, command):
                self.commands.append(command)
                raise RuntimeError('transport lost')

        data = b'\x10' + bytes(range(16)) + b'\x10' + bytes(range(16))
        first_command = b'\x00\x88\x00\x81\x22' + data + b'\x00'
        second_command = b'\x00\x88\x00\x80\x22' + data
        def request_for(command):
            return {0x10: b'\x00', 0x02: len(command).to_bytes(2, 'little') + command}
        with tempfile.TemporaryDirectory() as directory:
            database = os.path.join(directory, 'auth.sqlite3')
            first = UIM(FailedAT(), database)
            with self.assertRaisesRegex(RuntimeError, 'transport lost'):
                first.send(request_for(first_command))
            first.shutdown()
            at = FailedAT()
            second = UIM(at, database, 'csim-quoted')
            with self.assertRaisesRegex(RuntimeError, 'already attempted'):
                second.send(request_for(second_command))
            self.assertEqual(at.commands, [])
            second.shutdown()

            legacy_database = os.path.join(directory, 'legacy.sqlite3')
            legacy = UIM(FailedAT(), legacy_database)
            with legacy.auth_db:
                legacy.auth_db.execute('INSERT INTO attempts VALUES (?)', (hashlib.sha256(first_command[1:]).digest(),))
            with self.assertRaisesRegex(RuntimeError, 'already attempted'):
                legacy.send(request_for(second_command))
            legacy.shutdown()

    def test_apdu_command_formats_are_selected_without_retry(self):
        class FormatAT:
            def __init__(self):
                self.commands = []
            def at(self, command):
                self.commands.append(command)
                name = 'CSIM' if command.startswith('AT+CSIM') else 'ZSIM'
                return f'+{name}: 4,"9000"\r\nOK\r\n'

        tlvs = {0x10: b'\x00', 0x02: b'\x04\x00\x00\xa4\x00\x00'}
        formats = {
            'zsim': 'AT+ZSIM=8,00A40000,0',
            'zsim-quoted': 'AT+ZSIM=8,"00A40000",0',
            'csim': 'AT+CSIM=8,00A40000',
            'csim-quoted': 'AT+CSIM=8,"00A40000"',
        }
        for mode, expected in formats.items():
            with self.subTest(mode=mode):
                at = FormatAT()
                uim = UIM(at, sim_command=mode)
                self.assertEqual(uim.send(tlvs)[0][1], b'\x02\x00\x90\x00')
                self.assertEqual(at.commands, [expected])
                uim.shutdown()

    def test_auto_detect_only_falls_back_after_explicit_at_rejection(self):
        from zxic_qmi.usb_at import ATCommandError

        class ProbeAT:
            def __init__(self, replies):
                self.replies = iter(replies)
                self.commands = []
            def at(self, command):
                self.commands.append(command)
                reply = next(self.replies)
                if isinstance(reply, Exception):
                    raise reply
                return reply

        at = ProbeAT([ATCommandError('ERROR'), ATCommandError('ERROR'), '+CSIM: 4,"6104"\r\nOK\r\n'])
        uim = UIM(at, sim_command='auto')
        self.assertEqual(uim.detect_sim_command(), 'csim')
        self.assertEqual(at.commands, ['AT+ZSIM=14,00A40000023F00,0', 'AT+ZSIM=14,"00A40000023F00",0', 'AT+CSIM=14,00A40000023F00'])
        uim.shutdown()

        for reply in (RuntimeError('timeout'), '+ZSIM: malformed\r\nOK\r\n', '+ZSIM: 4,"6A82",0\r\nOK\r\n'):
            with self.subTest(reply=reply):
                at = ProbeAT([reply])
                uim = UIM(at, sim_command='auto')
                with self.assertRaises(RuntimeError):
                    uim.detect_sim_command()
                self.assertEqual(len(at.commands), 1)
                uim.shutdown()

    def test_failed_transport_is_not_replayed_after_restart(self):
        class FailedAT(FakeAT):
            def at(self, command):
                self.commands.append(command)
                raise RuntimeError('transport lost')

        command = b'\x00\x88\x00\x81\x22\x10' + bytes(range(16)) + b'\x10' + bytes(range(16)) + b'\x00'
        tlvs = {0x10: b'\x00', 0x02: len(command).to_bytes(2, 'little') + command}
        with tempfile.TemporaryDirectory() as directory:
            database = os.path.join(directory, 'auth.sqlite3')
            first_at = FailedAT()
            first = UIM(first_at, database)
            with self.assertRaisesRegex(RuntimeError, 'transport lost'):
                first.send(tlvs)
            first.shutdown()
            second_at = FailedAT()
            second = UIM(second_at, database)
            with self.assertRaisesRegex(RuntimeError, 'already attempted'):
                second.send(tlvs)
            self.assertEqual(second_at.commands, [])
            second.shutdown()

    def test_authentication_get_response_and_status(self):
        class AuthAT(FakeAT):
            def at(self, command):
                if command in ('AT+ZSIM=10,0070000001,0', 'AT+ZSIM=8,00708001,0') or command.startswith('AT+ZSIM=') and bytes.fromhex(command.split(',')[1])[1:3] == b'\xa4\x04':
                    return super().at(command)
                if command.startswith('AT+ZSIM='):
                    self.commands.append(command)
                    if command.startswith('AT+ZSIM=80,0188'):
                        return '\r\n+ZSIM: 4,"6104",0\r\n\r\nOK\r\n'
                    return '\r\n+ZSIM: 12,"DC00AABB913A",0\r\n\r\nOK\r\n'
                return super().at(command)
        at = AuthAT()
        auth = b'\x03\x22\x00\x10' + bytes(range(16)) + b'\x10' + bytes(range(16))
        uim = UIM(at)
        uim.usim_applications = lambda: [bytes.fromhex('A000000087100201')]
        result = translate(request(0x34, [(1, b'\x00\x00'), (2, auth)]), uim)
        self.assertTrue(any('A000000087100201' in command for command in at.commands))
        values = decode_response(result)[2]
        self.assertEqual(values[0x11], b'\x04\x00\xDC\x00\xAA\xBB')
        self.assertEqual(at.commands[-1], 'AT+ZSIM=8,00708001,0')
        self.assertIn('AT+ZSIM=10,01C0000004,0', at.commands)
