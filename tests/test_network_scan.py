import struct
import unittest
from unittest.mock import patch

from test_uim import decode_response, request
from zxic_qmi.dispatch import Dispatcher
from zxic_qmi.network_scan import NetworkScan, attach_command, registration_command, scan_tlvs
from zxic_qmi.qmux import Request
from zxic_qmi.uim import Malformed, Unsupported


def nas_scan(client=1):
    body = struct.pack('<BHHH', 0, 9, 0x21, 0)
    return struct.pack('<BHBBB', 1, len(body) + 5, 0, 3, client) + body


class NetworkScanTest(unittest.TestCase):
    def test_packet_attach_and_detach_commands(self):
        self.assertEqual(attach_command({0x10: b'\x01'}), 'AT+CGATT=1')
        self.assertEqual(attach_command({0x10: b'\x02'}), 'AT+CGATT=0')
        for tlvs in ({}, {0x10: b'\x00'}, {0x10: b'\x01\x00'}, {0x10: b'\x01', 0x11: b'\x00'}):
            with self.subTest(tlvs=tlvs), self.assertRaises(Malformed):
                attach_command(tlvs)

    def test_packet_attach_waits_for_device_result(self):
        req = Request(3, 1, 9, 0x23, {0x10: b'\x01'})
        with patch('zxic_qmi.network_scan.pathlib.Path.read_text', return_value='0581'), \
                patch('zxic_qmi.network_scan.subprocess.Popen') as launch:
            process = launch.return_value
            process.poll.return_value = None
            operation = NetworkScan('3-4')
            operation.start(req)
            self.assertEqual(launch.call_args.args[0][-2:], ['AT+CGATT=1', '25'])
            self.assertEqual(operation.poll(), [])
            process.poll.return_value = 0
            process.returncode = 0
            process.communicate.return_value = (b'\r\nOK\r\n', b'')
            self.assertEqual(decode_response(operation.poll()[0])[2][2], b'\0\0\0\0')

    def test_dispatch_routes_packet_attach_to_network_worker(self):
        class Worker:
            def __init__(self):
                self.request = None

            def poll(self):
                return []

            def start(self, req):
                self.request = req

        worker = Worker()
        dispatcher = Dispatcher(None, None, None, None, scan=worker)
        tlv = struct.pack('<BHB', 0x10, 1, 1)
        body = struct.pack('<BHHH', 0, 9, 0x23, len(tlv)) + tlv
        frame = struct.pack('<BHBBB', 1, len(body) + 5, 0, 3, 1) + body
        self.assertEqual(dispatcher.submit(frame), [])
        self.assertEqual(worker.request.message, 0x23)
        self.assertEqual(worker.request.tlvs, {0x10: b'\x01'})

    def test_registration_commands_preserve_mnc_and_radio(self):
        self.assertEqual(registration_command(0x33, {0x16: b'\0\0\0\0\0'}), 'AT+COPS=0')
        self.assertEqual(registration_command(0x33, {0x16: struct.pack('<BHH', 1, 310, 1),
                                                       0x1a: b'\1', 0x22: b'\x08'}),
                         'AT+COPS=1,2,"310001",7')
        self.assertEqual(registration_command(0x22, {1: b'\2', 0x10: struct.pack('<HHB', 460, 1, 0xff),
                                                       0x12: b'\0'}), 'AT+COPS=1,2,"46001"')
        self.assertEqual(registration_command(0x22, {1: b'\1'}), 'AT+COPS=0')
        self.assertEqual(registration_command(0x33, {0x16: struct.pack('<BHH', 1, 310, 260)}),
                         'AT+COPS=1,2,"310260"')
        self.assertEqual(registration_command(0x22, {1: b'\2', 0x10: struct.pack('<HHB', 310, 260, 8)}),
                         'AT+COPS=1,2,"310260",7')

    def test_registration_rejects_unmapped_preferences_and_ambiguous_mnc(self):
        selection = struct.pack('<BHH', 1, 310, 1)
        with self.assertRaises(Unsupported):
            registration_command(0x33, {0x16: selection})
        with self.assertRaises(Unsupported):
            registration_command(0x33, {0x16: selection, 0x1a: b'\1', 0x17: b'\1'})
        with self.assertRaises(Unsupported):
            registration_command(0x33, {0x16: selection, 0x1a: b'\1', 0x22: b'\x0c'})
        with self.assertRaises(Malformed):
            registration_command(0x33, {0x16: selection, 0x1a: b'\2'})

    def test_registration_waits_for_at_result_and_propagates_failure(self):
        req = Request(3, 1, 9, 0x33, {0x16: b'\0\0\0\0\0'})
        with patch('zxic_qmi.network_scan.pathlib.Path.read_text', return_value='0581'), \
                patch('zxic_qmi.network_scan.subprocess.Popen') as launch:
            process = launch.return_value
            process.poll.return_value = None
            operation = NetworkScan('3-4')
            operation.start(req)
            self.assertEqual(launch.call_args.args[0][-2:], ['AT+COPS=0', '25'])
            self.assertEqual(operation.poll(), [])
            process.poll.return_value = 1
            process.returncode = 1
            process.communicate.return_value = (b'', b'AT command failed')
            with self.assertLogs(level='WARNING'):
                result = operation.poll()
            self.assertEqual(decode_response(result[0])[2][2], struct.pack('<HH', 1, 3))
            operation.start(req)
            process.poll.return_value = 0
            process.returncode = 0
            process.communicate.return_value = (b'\r\nOK\r\n', b'')
            self.assertEqual(decode_response(operation.poll()[0])[2][2], b'\0\0\0\0')

    def test_operator_status_rat_and_mnc_length(self):
        response = ('+COPS: (2,"Current (LTE)","Cur","310001",7),'
                    '(1,"Available, Inc","Avail","31001",0),'
                    '(3,"Forbidden","Forbid","50501",7),,(0-4),(0-2)\r\nOK')
        # Two- and three-digit MNCs with the same numeric value cannot be
        # distinguished by the client's radio and digit aggregates.
        with self.assertRaisesRegex(RuntimeError, 'ambiguous'):
            scan_tlvs(response)
        response = response.replace('31001",0', '31101",0')
        values = dict(scan_tlvs(response))
        self.assertEqual(values[0x10], struct.pack('<H', 3)
                         + struct.pack('<HHBB', 310, 1, 0x21, 13) + b'Current (LTE)'
                         + struct.pack('<HHBB', 311, 1, 0x22, 14) + b'Available, Inc'
                         + struct.pack('<HHBB', 505, 1, 0x10, 9) + b'Forbidden')
        self.assertEqual(values[0x11], struct.pack('<H', 3)
                         + struct.pack('<HHB', 310, 1, 8)
                         + struct.pack('<HHB', 311, 1, 4)
                         + struct.pack('<HHB', 505, 1, 8))
        self.assertEqual(values[0x12], struct.pack('<H', 3)
                         + struct.pack('<HHB', 310, 1, 1)
                         + struct.pack('<HHB', 311, 1, 0)
                         + struct.pack('<HHB', 505, 1, 0))

    def test_merge_multiple_radio_technologies(self):
        values = dict(scan_tlvs('+COPS: (1,"Carrier","C","46001",0),'
                                '(2,"Carrier","C","46001",7),,(0-4),(0-2)'))
        self.assertEqual(values[0x10], struct.pack('<HHHBB', 1, 460, 1, 0x21, 7) + b'Carrier')
        self.assertEqual(values[0x11], struct.pack('<H', 2)
                         + struct.pack('<HHB', 460, 1, 4) + struct.pack('<HHB', 460, 1, 8))

    def test_vendor_six_field_scan_response(self):
        response = ('+CEREG: 4\r\n+COPS: (1,"CHINA-UNICOM","UNICOM","46001",7,1),'
                    '(1,"CHN-CT","CT","46011",7,1),,(0-4),(0-2)\r\nOK')
        values = dict(scan_tlvs(response))
        self.assertEqual(values[0x10], struct.pack('<H', 2)
                         + struct.pack('<HHBB', 460, 1, 0x22, 12) + b'CHINA-UNICOM'
                         + struct.pack('<HHBB', 460, 11, 0x22, 6) + b'CHN-CT')
        self.assertEqual(values[0x11], struct.pack('<H', 2)
                         + struct.pack('<HHB', 460, 1, 8) + struct.pack('<HHB', 460, 11, 8))

    def test_scan_does_not_block_other_qmi_requests(self):
        class Scan:
            request = None
            finished = False

            def start(self, req):
                self.request = req

            def poll(self):
                if not self.finished:
                    return []
                response = self.request.response([(0x10, b'\0\0')])
                self.request = None
                return [response]

        class UIM:
            euicc_channels = set()

            def request(self, message, tlvs):
                return [(0x10, b'card')]

        class Control:
            clients = {3: {1}}

        scan = Scan()
        dispatcher = Dispatcher(UIM(), None, Control(), None, scan=scan)
        self.assertEqual(dispatcher.submit(nas_scan()), [])
        result = dispatcher.submit(request(0x2f, []))
        self.assertEqual(decode_response(result[0])[2][0x10], b'card')
        scan.finished = True
        result = dispatcher.drain()
        self.assertEqual(Request.parse(nas_scan()).transaction, 9)
        self.assertEqual(result[0][7:9], struct.pack('<H', 9))
        self.assertEqual(decode_response(result[0])[2][0x10], b'\0\0')

    def test_releasing_scan_client_cancels_worker(self):
        class Scan:
            request = None
            cancelled = False

            def start(self, req):
                self.request = req

            def poll(self):
                return []

            def cancel(self):
                self.cancelled = True
                self.request = None

        class Control:
            clients = {3: {1}}

            def request(self, message, tlvs):
                self.clients[3].remove(1)
                return []

        scan = Scan()
        dispatcher = Dispatcher(None, None, Control(), None, scan=scan)
        dispatcher.submit(nas_scan())
        body = struct.pack('<BBHH', 0, 1, 0x23, 0)
        dispatcher.submit(struct.pack('<BHBBB', 1, len(body) + 5, 0, 0, 0) + body)
        self.assertTrue(scan.cancelled)


if __name__ == '__main__':
    unittest.main()
