import struct
import unittest

from test_uim import decode_response, request
from zxic_qmi.dispatch import Dispatcher
from zxic_qmi.network_scan import scan_tlvs
from zxic_qmi.qmux import Request


def nas_scan(client=1):
    body = struct.pack('<BHHH', 0, 9, 0x21, 0)
    return struct.pack('<BHBBB', 1, len(body) + 5, 0, 3, client) + body


class NetworkScanTest(unittest.TestCase):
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
