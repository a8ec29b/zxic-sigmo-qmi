import struct
import sqlite3
import threading
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from zxic_qmi.control import Control
from zxic_qmi.qmux import translate
from zxic_qmi.wms import WMS


def request(service, message, values=()):
    payload = b''.join(struct.pack('<BH', tag, len(value)) + value for tag, value in values)
    body = struct.pack('<BHHH', 0, 3, message, len(payload)) + payload
    return struct.pack('<BHBBB', 1, len(body) + 5, 0, service, 1) + body


def response(frame):
    data, result = frame[13:], {}
    while data:
        tag, size = struct.unpack_from('<BH', data)
        result[tag], data = data[3:3 + size], data[3 + size:]
    return result


class FakeAT:
    def __init__(self):
        self.lock = threading.Lock()
        self.commands = []

    def _at(self, command):
        self.commands.append(command)
        if command == 'AT+CNMI?':
            return '\r\n+CNMI: 1,1,0,0,0\r\n\r\nOK\r\n'
        if command == 'AT+CPMS?':
            return '\r\n+CPMS: "SM",3,70,"SM",3,70,"SM",3,70\r\n\r\nOK\r\n'
        if command == 'AT+CMGL=4':
            return '\r\n+CMGL: 7,0,,4\r\n0001020304\r\n+CMGL: 9,3,,2\r\n000102\r\n\r\nOK\r\n'
        if command == 'AT+CMGR=7':
            return '\r\n+CMGR: 0,,4\r\n0001020304\r\n\r\nOK\r\n'
        return '\r\nOK\r\n'

    def _at_pdu(self, command, pdu):
        self.commands.append((command, pdu))
        if command.startswith('AT+CMGW='):
            return '\r\n+CMGW: 7\r\n\r\nOK\r\n'
        return '\r\n+CMGS: 31\r\n\r\nOK\r\n'


class WMSTest(unittest.TestCase):
    def setUp(self):
        self.at = FakeAT()
        self.identity = b'1234567890'
        self.wms = WMS(self.at, sim_identity=lambda: self.identity, observed_identity=lambda: self.identity)

    def send(self, message, values):
        return response(translate(request(5, message, values), None, wms=self.wms))

    def test_sms_received_before_wms_initialization_is_stored(self):
        from zxic_qmi.usb_at import USBAT
        from zxic_qmi.__main__ import main

        class OpeningAT(USBAT):
            def __enter__(self):
                self._observe(b'\r\n+CMT: ,3\r\n00010203\r\n')
                return self

            def __exit__(self, *_args):
                pass

            def start_atr_notifications(self):
                raise RuntimeError('stop after USB open')

        at = object.__new__(OpeningAT)
        at.lines, at.sms_pending, at.awaiting_terminal = b'', False, False
        at.ussd_event = None
        with patch('sys.argv', ['zxic_qmi', '--device', '3-4']), \
             patch('zxic_qmi.__main__.USBAT', return_value=at), \
             self.assertRaisesRegex(RuntimeError, 'stop after USB open'):
            main()
        wms = WMS(at, sim_identity=lambda: b'1234567890', notifications=at.sms_event.__self__)
        try:
            self.assertEqual(wms.process_notifications(), [])
            self.assertEqual(wms.request(1, 0x31, {1: b'\x01'}), [(1, struct.pack('<I', 0))])
            self.assertEqual(wms.db.execute('SELECT pdu, iccid FROM messages').fetchall(),
                             [(bytes.fromhex('00010203'), None)])
        finally:
            wms.shutdown()

    def test_lists_and_filters_stored_messages(self):
        result = self.send(0x31, [(1, b'\x00'), (0x11, b'\x01')])
        self.assertEqual(result[1], struct.pack('<IIBIB', 2, 7, 1, 9, 2))
        self.assertEqual(self.at.commands, ['AT+CMGF=0', 'AT+CPMS="SM"', 'AT+CMGL=4'])
        result = self.send(0x31, [(1, b'\x01'), (0x10, b'\x02')])
        self.assertEqual(result[1], struct.pack('<I', 0))

    def test_read_preserves_pdu_and_message_status(self):
        result = self.send(0x22, [(1, b'\x00' + struct.pack('<I', 7)), (0x10, b'\x01')])
        self.assertEqual(result[1], bytes.fromhex('010605000001020304'))

    def test_sim_capacity_comes_from_selected_at_store(self):
        result = self.send(0x36, [(1, b'\x00'), (0x10, b'\x01')])
        self.assertEqual(result[1], struct.pack('<I', 70))
        self.assertEqual(result[0x10], struct.pack('<I', 67))
        self.assertEqual(self.at.commands, ['AT+CMGF=0', 'AT+CPMS="SM"', 'AT+CPMS?'])
        self.assertEqual(self.send(0x36, [(1, b'\x01')])[2], struct.pack('<HH', 1, 94))

    def test_invalid_sim_capacity_is_not_reported(self):
        original = self.at._at
        self.at._at = lambda command: '+CPMS: "SM",71,70\r\nOK' if command == 'AT+CPMS?' else original(command)
        with self.assertLogs(level='WARNING'):
            result = self.send(0x36, [(1, b'\x00')])
        self.assertEqual(result[2], struct.pack('<HH', 1, 3))

    def test_sms_read_and_list_skip_interleaved_notifications(self):
        class InterleavedAT(FakeAT):
            def _at(self, command):
                if command == 'AT+CMGL=4':
                    return ('+CMGL: 7,0,,4\r\n+CMT: ,2\r\n00AABB\r\n'
                            '+CMTI: "SM",8\r\n0001020304\r\nOK\r\n')
                if command == 'AT+CMGR=7':
                    return ('+CMGR: 0,,4\r\n+CMT: ,2\r\n00AABB\r\n'
                            '+CUSD: 0,"notice",15\r\n0001020304\r\nOK\r\n')
                return super()._at(command)
        wms = WMS(InterleavedAT(), sim_identity=lambda: self.identity)
        try:
            listed = wms.request(1, 0x31, {1: b'\x00'})
            self.assertEqual(listed[0][1], struct.pack('<IIB', 1, 7, 1))
            read = wms.request(1, 0x22, {1: b'\x00' + struct.pack('<I', 7)})
            self.assertEqual(read[0][1], bytes.fromhex('010605000001020304'))
        finally:
            wms.shutdown()

    def test_missing_list_pdu_is_not_taken_from_next_message(self):
        from zxic_qmi.wms import _messages
        with self.assertRaisesRegex(RuntimeError, 'missing SMS PDU'):
            _messages('+CMGL: 7,0,,4\r\n+CMGL: 8,0,,4\r\n0001020304\r\nOK\r\n')

    def test_delete_requires_specific_index(self):
        result = self.send(0x24, [(1, b'\x00'), (0x10, struct.pack('<I', 9))])
        self.assertEqual(result[2], b'\0\0\0\0')
        self.assertEqual(self.at.commands[-1], 'AT+CMGD=9')
        result = self.send(0x24, [(1, b'\x01')])
        self.assertEqual(result[2], struct.pack('<HH', 1, 94))

    def test_send_keeps_smsc_and_uses_tpdu_length(self):
        pdu = bytes.fromhex('02912101020304')
        result = self.send(0x20, [(1, b'\x06' + struct.pack('<H', len(pdu)) + pdu)])
        self.assertEqual(result[1], struct.pack('<H', 31))
        self.assertEqual(self.at.commands, ['AT+CMGF=0', ('AT+CMGS=4', pdu)])

    def test_virtual_device_store_write_read_list_and_delete(self):
        pdu = bytes.fromhex('00010203')
        raw = b'\x01\x06' + struct.pack('<H', len(pdu)) + pdu
        index = self.send(0x21, [(1, raw), (0x10, b'\x03')])[1]
        self.assertEqual(self.send(0x31, [(1, b'\x01')])[1], struct.pack('<I', 1) + index + b'\x03')
        self.assertEqual(self.send(0x22, [(1, b'\x01' + index)])[1], b'\x03\x06\x04\x00' + pdu)
        self.assertEqual(self.send(0x24, [(1, b'\x01'), (0x10, index)])[2], b'\0\0\0\0')
        self.assertEqual(self.send(0x31, [(1, b'\x01')])[1], struct.pack('<I', 0))

    def test_modify_virtual_message_tag_is_scoped_to_current_sim(self):
        self.send(1, [(0x10, b'\x01')])
        self.at.sms_event(('direct', bytes.fromhex('00010203')))
        frame, = self.wms.process_notifications()
        reference = response(frame)[0x10]
        self.identity = b'abcdefghij'
        self.assertEqual(self.send(0x23, [(1, reference + b'\x00'), (0x10, b'\x01')])[2], struct.pack('<HH', 1, 3))
        self.identity = b'1234567890'
        self.assertEqual(self.send(0x23, [(1, reference + b'\x00'), (0x10, b'\x01')])[2], b'\0\0\0\0')
        self.assertEqual(self.send(0x22, [(1, reference)])[1], bytes.fromhex('0006040000010203'))
        self.assertEqual(self.send(0x31, [(1, b'\x01'), (0x10, b'\x00')])[1], struct.pack('<I', 1) + reference[1:] + b'\x00')
        self.assertEqual(self.send(0x23, [(1, b'\x00' + reference[1:] + b'\x00')])[2], struct.pack('<HH', 1, 94))

    def test_sim_store_writes_sent_and_unsent_pdu(self):
        pdu = bytes.fromhex('0011000A9121436587090000AA0141')
        raw = b'\x00\x06' + struct.pack('<H', len(pdu)) + pdu
        for qmi_tag, at_status in ((2, 3), (3, 2)):
            with self.subTest(qmi_tag=qmi_tag):
                self.at.commands.clear()
                result = self.send(0x21, [(1, raw), (0x10, bytes([qmi_tag]))])
                self.assertEqual(result[1], struct.pack('<I', 7))
                self.assertEqual(self.at.commands, ['AT+CMGF=0', 'AT+CPMS="SM","SM","SM"',
                                                    (f'AT+CMGW=14,{at_status}', pdu)])
        self.assertEqual(self.send(0x21, [(1, raw), (0x10, b'\x01')])[2], struct.pack('<HH', 1, 94))

    def test_events_and_original_cnmi_are_restored(self):
        result = self.send(1, [(0x10, b'\x01')])
        self.assertEqual(result[2], b'\0\0\0\0')
        self.at.sms_event(('direct', bytes.fromhex('00010203')))
        self.at.sms_event(('stored', '+CMTI: "SM",7'))
        frames = self.wms.process_notifications()
        self.assertEqual(len(frames), 2)
        self.assertEqual(response(frames[0])[0x10], bytes.fromhex('0101000000'))
        self.assertEqual(self.send(0x22, [(1, bytes.fromhex('0101000000'))])[1], bytes.fromhex('0106040000010203'))
        self.assertEqual(response(frames[1])[0x10], bytes.fromhex('0007000000'))
        self.send(1, [(0x10, b'\x00')])
        self.assertEqual(self.at.commands[-1], 'AT+CNMI=1,1,0,0,0')
        self.assertIn(5, Control(wms=self.wms).clients)

    def test_failed_cnmi_restore_keeps_client_for_retry(self):
        def ctl(message, value):
            payload = struct.pack('<BH', 1, len(value)) + value
            body = struct.pack('<BBHH', 0, 9, message, len(payload)) + payload
            return struct.pack('<BHBBB', 1, len(body) + 5, 0, 0, 0) + body

        def ctl_values(frame):
            data, result = frame[12:], {}
            while data:
                tag, size = struct.unpack_from('<BH', data)
                result[tag], data = data[3:3 + size], data[3 + size:]
            return result

        control = Control(wms=self.wms)
        client = ctl_values(translate(ctl(0x22, b'\x05'), None, control=control))[1]
        self.send(1, [(0x10, b'\x01')])
        original = self.at._at
        failed = False

        def restore_once(command):
            nonlocal failed
            if command == 'AT+CNMI=1,1,0,0,0' and not failed:
                failed = True
                raise RuntimeError('CNMI restore failed')
            return original(command)

        self.at._at = restore_once
        release = ctl(0x23, client)
        with self.assertLogs(level='WARNING'):
            self.assertEqual(ctl_values(translate(release, None, control=control))[2], struct.pack('<HH', 1, 3))
        self.assertIn(1, control.clients[5])
        self.assertIn(1, self.wms.clients)
        self.assertEqual(ctl_values(translate(release, None, control=control))[1], client)
        self.assertNotIn(1, control.clients[5])
        self.assertFalse(self.wms.clients)
        self.assertEqual(self.at.commands[-1], 'AT+CNMI=1,1,0,0,0')

    def test_shutdown_after_usb_monitor_failure_skips_cnmi_restore(self):
        self.send(1, [(0x10, b'\x01')])
        self.at.commands.clear()
        self.wms.shutdown(restore_cnmi=False)
        self.assertEqual(self.at.commands, [])
        with self.assertRaises(sqlite3.ProgrammingError):
            self.wms.db.execute('SELECT 1')

    def test_device_store_survives_restarting_bridge(self):
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / 'wms.sqlite3')
            first = WMS(FakeAT(), database, lambda: b'1234567890')
            pdu = bytes.fromhex('00010203')
            index = first.request(1, 0x21, {1: b'\x01\x06\x04\x00' + pdu})[0][1]
            first.shutdown()
            second = WMS(FakeAT(), database, lambda: b'1234567890')
            try:
                value = second.request(1, 0x22, {1: b'\x01' + index})[0][1]
                self.assertEqual(value, b'\x03\x06\x04\x00' + pdu)
            finally:
                second.shutdown()

    def test_device_store_is_scoped_to_sim_and_preserves_unknown_messages(self):
        self.send(1, [(0x10, b'\x01')])
        self.at.sms_event(('direct', bytes.fromhex('00010203')))
        frame, = self.wms.process_notifications()
        index = response(frame)[0x10][1:]
        self.identity = b'abcdefghij'
        self.assertEqual(self.send(0x31, [(1, b'\x01')])[1], struct.pack('<I', 0))
        self.assertEqual(self.send(0x22, [(1, b'\x01' + index)])[2], struct.pack('<HH', 1, 3))
        self.assertEqual(self.send(0x24, [(1, b'\x01'), (0x10, index)])[2], struct.pack('<HH', 1, 3))
        self.identity = None
        self.at.sms_event(('direct', bytes.fromhex('00040506')))
        self.assertEqual(self.wms.process_notifications(), [])
        self.identity = b'1234567890'
        self.assertEqual(self.send(0x31, [(1, b'\x01')])[1], struct.pack('<I', 1) + index + b'\x01')
        self.assertEqual(self.wms.db.execute('SELECT count(*) FROM messages WHERE iccid IS NULL').fetchone()[0], 1)

    def test_received_sms_retries_after_database_error(self):
        self.send(1, [(0x10, b'\x01')])
        pdu = bytes.fromhex('00010203')
        self.at.sms_event(('direct', pdu))
        store = self.wms._store
        attempts = []
        def fail_once(*args):
            attempts.append(args)
            if len(attempts) == 1:
                raise sqlite3.OperationalError('disk full')
            return store(*args)
        with patch.object(self.wms, '_store', side_effect=fail_once), \
             patch('zxic_qmi.wms.time.monotonic', side_effect=[0, 0, 0.5, 1]):
            with self.assertLogs(level='WARNING'):
                self.assertEqual(self.wms.process_notifications(), [])
            self.identity = b'abcdefghij'
            self.assertEqual(self.wms.process_notifications(), [])
            self.assertEqual(self.wms.process_notifications(), [])
        self.assertEqual(self.wms.db.execute('SELECT pdu, iccid FROM messages').fetchall(), [(pdu, b'1234567890')])

    def test_card_change_before_processing_keeps_message_unassigned(self):
        self.send(1, [(0x10, b'\x01')])
        pdu = bytes.fromhex('00010203')
        self.at.sms_event(('direct', pdu))
        self.identity = b'abcdefghij'
        self.assertEqual(self.wms.process_notifications(), [])
        self.assertEqual(self.wms.db.execute('SELECT pdu, iccid FROM messages').fetchall(), [(pdu, None)])

    def test_unobserved_card_at_arrival_remains_unassigned(self):
        self.identity = None
        pdu = bytes.fromhex('00010203')
        self.at.sms_event(('direct', pdu))
        self.identity = b'1234567890'
        self.assertEqual(self.wms.process_notifications(), [])
        self.assertEqual(self.wms.db.execute('SELECT pdu, iccid FROM messages').fetchall(), [(pdu, None)])

    def test_legacy_messages_are_preserved_without_assigning_a_sim(self):
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / 'wms.sqlite3')
            with sqlite3.connect(database) as db:
                db.execute('CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, tag INTEGER NOT NULL, pdu BLOB NOT NULL)')
                db.execute('INSERT INTO messages (tag, pdu) VALUES (?, ?)', (1, b'old'))
            wms = WMS(FakeAT(), database, lambda: b'1234567890')
            try:
                self.assertEqual(wms.request(1, 0x31, {1: b'\x01'}), [(1, struct.pack('<I', 0))])
                self.assertEqual(wms.db.execute('SELECT pdu, iccid FROM messages').fetchone(), (b'old', None))
            finally:
                wms.shutdown()


if __name__ == '__main__':
    unittest.main()
