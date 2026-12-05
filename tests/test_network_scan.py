import struct
import threading
import unittest
from unittest.mock import MagicMock, patch

from test_uim import decode_response, request
from zxic_qmi.dispatch import Dispatcher
from zxic_qmi.network_scan import NetworkScan, apply_direct_mode, apply_direct_roaming, apply_mode, apply_roaming, attach_command, mode_selection, registration_command, roaming_selection, scan_tlvs, wait_for_terminal
from zxic_qmi.qmux import Request
from zxic_qmi.uim import Malformed, Unsupported


def nas_scan(client=1):
    body = struct.pack('<BHHH', 0, 9, 0x21, 0)
    return struct.pack('<BHBBB', 1, len(body) + 5, 0, 3, client) + body


class NetworkScanTest(unittest.TestCase):
    def test_roaming_preferences_reject_unmapped_or_combined_settings(self):
        for preference in (1, 255):
            self.assertEqual(roaming_selection({0x14: struct.pack('<H', preference), 0x17: b'\1'}), preference)
        for value in (2, 3):
            with self.assertRaises(Unsupported):
                roaming_selection({0x14: struct.pack('<H', value)})
        with self.assertRaises(Unsupported):
            roaming_selection({0x14: b'\xff\0', 0x11: b'\x10\0'})
        with self.assertRaises(Unsupported):
            roaming_selection({0x14: b'\xff\0', 0x17: b'\0'})
        with self.assertRaises(Malformed):
            roaming_selection({0x14: b'\xff'})

    def test_roaming_write_preserves_dial_mode_and_checks_baseband(self):
        at = MagicMock()
        at.__enter__.return_value = at
        control = MagicMock()
        control.request.side_effect = [
            {'connectionMode': 'auto_dial', 'autoConnectWhenRoaming': 'off'},
            {'result': 'success'},
            {'connectionMode': 'auto_dial', 'autoConnectWhenRoaming': 'on'},
        ]
        with patch('zxic_qmi.usb_at.USBAT', return_value=at), \
                patch('zxic_qmi.nas._system_configuration', return_value=(2, 12, 255)), \
                patch('zxic_qmi.vendor_apn_control.VendorAPNControl', return_value=control):
            apply_roaming('3-4', 'serial', '192.0.2.1', 255)
        self.assertEqual(control.request.call_args_list[1].args[0],
                         {'goformId': 'SET_CONNECTION_MODE', 'ConnectionMode': 'auto_dial',
                          'roam_setting_option': 'on'})
        self.assertEqual(control.request.call_args_list[1].kwargs, {'post': True})

    def test_roaming_fails_if_dial_mode_changed(self):
        at = MagicMock()
        at.__enter__.return_value = at
        control = MagicMock()
        control.request.side_effect = [
            {'connectionMode': 'auto_dial', 'autoConnectWhenRoaming': 'off'},
            {'result': 'success'},
            {'connectionMode': 'manual_dial', 'autoConnectWhenRoaming': 'on'},
        ]
        with patch('zxic_qmi.usb_at.USBAT', return_value=at), \
                patch('zxic_qmi.vendor_apn_control.VendorAPNControl', return_value=control):
            with self.assertRaisesRegex(RuntimeError, 'not saved'):
                apply_roaming('3-4', 'serial', '192.0.2.1', 255)

    def test_roaming_worker_runs_asynchronously(self):
        req = Request(3, 1, 9, 0x33, {0x14: b'\xff\0', 0x17: b'\1'})
        with patch('zxic_qmi.network_scan.pathlib.Path.read_text', return_value='0581'), \
                patch('zxic_qmi.network_scan.subprocess.Popen') as launch:
            worker = NetworkScan('3-4', ('serial', '192.0.2.1'))
            worker.start(req)
            self.assertEqual(launch.call_args.args[0][-4:], ['ROAM:', '255', 'serial', '192.0.2.1'])

    def test_direct_roaming_preserves_other_sysconfig_fields(self):
        at = MagicMock()
        at.__enter__.return_value = at
        at.at.side_effect = ['^SYSCONFIG: 2,12,1,2\r\nOK', 'OK',
                             '^SYSCONFIG: 2,12,0,2\r\nOK']
        with patch('zxic_qmi.usb_at.USBAT', return_value=at):
            apply_direct_roaming('3-4', 1)
        self.assertEqual(at.at.call_args_list[1].args, ('AT^SYSCONFIG=2,12,0,2',))

    def test_direct_roaming_rejects_mismatched_readback(self):
        at = MagicMock()
        at.__enter__.return_value = at
        at.at.side_effect = ['^SYSCONFIG: 2,12,1,2\r\nOK', 'OK',
                             '^SYSCONFIG: 17,12,0,2\r\nOK']
        with patch('zxic_qmi.usb_at.USBAT', return_value=at):
            with self.assertRaisesRegex(RuntimeError, 'not confirmed'):
                apply_direct_roaming('3-4', 1)

    def test_direct_roaming_waits_for_terminal_before_releasing_interface(self):
        class AT:
            awaiting_terminal = False
            released = False

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.released = True

            def at(self, command, **kwargs):
                if command == 'AT^SYSCONFIG?':
                    return '^SYSCONFIG: 2,12,1,2\r\nOK'
                self.awaiting_terminal = True
                raise RuntimeError('timeout')

            def read(self, timeout):
                self.assert_not_released()
                self.awaiting_terminal = False

            def assert_not_released(self):
                if self.released:
                    raise AssertionError('interface already released')

        at = AT()
        with patch('zxic_qmi.usb_at.USBAT', return_value=at):
            with self.assertRaisesRegex(RuntimeError, 'timeout'):
                apply_direct_roaming('3-4', 1)
        self.assertTrue(at.released)

    def test_direct_roaming_worker_does_not_require_vendor_control(self):
        req = Request(3, 1, 9, 0x33, {0x14: b'\xff\0', 0x17: b'\1'})
        with patch('zxic_qmi.network_scan.pathlib.Path.read_text', return_value='0581'), \
                patch('zxic_qmi.network_scan.subprocess.Popen') as launch:
            NetworkScan('3-4', direct_network=True).start(req)
        self.assertEqual(launch.call_args.args[0][-2:], ['ROAM-DIRECT:', '255'])

    def test_mode_preferences_require_known_permanent_values(self):
        for bits, target in ((8, 'Only_WCDMA'), (16, 'Only_LTE'), (24, 'NETWORK_auto')):
            self.assertEqual(mode_selection({0x11: struct.pack('<H', bits), 0x17: b'\1'}), (target, bits))
        for request in ({0x11: b'\x08\0', 0x17: b'\0'},
                        {0x11: b'\x08\0', 0x16: b'\0'}, {0x11: b'\x04\0'}):
            with self.subTest(request=request), self.assertRaises(Unsupported):
                mode_selection(request)
        with self.assertRaises(Malformed):
            mode_selection({0x11: b'\x08'})

    def test_mode_uses_vendor_save_and_checks_baseband_readback(self):
        at = MagicMock()
        at.__enter__.return_value = at
        control = MagicMock()
        control.request.side_effect = [{'net_select': 'NETWORK_auto'}, {'result': 'success'},
                                       {'net_select': 'Only_LTE'}]
        with patch('zxic_qmi.usb_at.USBAT', return_value=at), \
                patch('zxic_qmi.bands.capabilities', return_value=(1 << 22, 1)), \
                patch('zxic_qmi.nas._system_configuration', return_value=(17, 12, 255)), \
                patch('zxic_qmi.vendor_apn_control.VendorAPNControl', return_value=control):
            apply_mode('3-4', 'serial', '192.0.2.1', 'Only_LTE', 16)
        self.assertEqual(control.request.call_args_list[1].args[0],
                         {'goformId': 'SET_BEARER_PREFERENCE', 'BearerPreference': 'Only_LTE'})
        self.assertEqual(control.request.call_args_list[1].kwargs, {'post': True})

    def test_mode_refuses_unsupported_radio_before_vendor_write(self):
        at = MagicMock()
        at.__enter__.return_value = at
        with patch('zxic_qmi.usb_at.USBAT', return_value=at), \
                patch('zxic_qmi.bands.capabilities', return_value=(0, 1)), \
                patch('zxic_qmi.vendor_apn_control.VendorAPNControl') as vendor:
            with self.assertRaises(Unsupported):
                apply_mode('3-4', 'serial', '192.0.2.1', 'Only_WCDMA', 8)
            vendor.assert_not_called()

    def test_mode_reports_failure_when_vendor_did_not_save(self):
        at = MagicMock()
        at.__enter__.return_value = at
        control = MagicMock()
        control.request.side_effect = [{'net_select': 'NETWORK_auto'}, {'result': 'success'},
                                       {'net_select': 'NETWORK_auto'}]
        with patch('zxic_qmi.usb_at.USBAT', return_value=at), \
                patch('zxic_qmi.bands.capabilities', return_value=(1 << 22, 1)), \
                patch('zxic_qmi.vendor_apn_control.VendorAPNControl', return_value=control):
            with self.assertRaisesRegex(RuntimeError, 'not saved'):
                apply_mode('3-4', 'serial', '192.0.2.1', 'Only_LTE', 16)

    def test_mode_worker_runs_asynchronously(self):
        req = Request(3, 1, 9, 0x33, {0x11: b'\x10\0', 0x17: b'\1'})
        with patch('zxic_qmi.network_scan.pathlib.Path.read_text', return_value='0581'), \
                patch('zxic_qmi.network_scan.subprocess.Popen') as launch:
            worker = NetworkScan('3-4', ('serial', '192.0.2.1'))
            worker.start(req)
            self.assertEqual(launch.call_args.args[0][-4:], ['MODE:Only_LTE', '16', 'serial', '192.0.2.1'])

    def test_direct_mode_preserves_roaming_and_domain(self):
        at = MagicMock()
        at.__enter__.return_value = at
        at.at.side_effect = ['^SYSCONFIG: 2,12,1,2\r\nOK', 'OK',
                             '^SYSCONFIG: 17,12,1,2\r\nOK']
        with patch('zxic_qmi.usb_at.USBAT', return_value=at), \
                patch('zxic_qmi.bands.capabilities', return_value=(1 << 22, 1)):
            apply_direct_mode('3-4', 16)
        self.assertEqual(at.at.call_args_list[1].args, ('AT^SYSCONFIG=17,12,1,2',))

    def test_direct_mode_worker_does_not_require_vendor_control(self):
        req = Request(3, 1, 9, 0x33, {0x11: b'\x10\0', 0x17: b'\1'})
        with patch('zxic_qmi.network_scan.pathlib.Path.read_text', return_value='0581'), \
                patch('zxic_qmi.network_scan.subprocess.Popen') as launch:
            NetworkScan('3-4', direct_network=True).start(req)
        self.assertEqual(launch.call_args.args[0][-2:], ['MODE-DIRECT:', '16'])

    def test_band_write_requires_explicit_experimental_enable(self):
        req = Request(3, 1, 9, 0x33, {0x12: bytes(8), 0x24: (1).to_bytes(32, 'little'), 0x17: b'\1'})
        with patch('zxic_qmi.network_scan.pathlib.Path.read_text', return_value='0581'), \
                patch('zxic_qmi.network_scan.subprocess.Popen') as launch:
            with self.assertRaises(Unsupported):
                NetworkScan('3-4').start(req)
            worker = NetworkScan('3-4', band_write=True)
            worker.start(req)
            self.assertTrue(launch.call_args.args[0][-2].startswith('BANDS:'))
            self.assertEqual(worker.request, req)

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

            def request(self, message, tlvs, client=None):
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

    def test_releasing_scan_client_abandons_worker_until_it_finishes(self):
        class Scan:
            request = None
            abandoned = False

            def start(self, req):
                self.request = req

            def poll(self):
                return []

            def abandon(self):
                self.abandoned = True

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
        self.assertTrue(scan.abandoned)
        self.assertIsNotNone(scan.request)

    def test_abandoned_worker_discards_reply_and_remains_busy(self):
        req = Request(3, 1, 9, 0x21, {})
        with patch('zxic_qmi.network_scan.pathlib.Path.read_text', return_value='0581'), \
                patch('zxic_qmi.network_scan.subprocess.Popen') as launch:
            process = launch.return_value
            process.poll.return_value = None
            operation = NetworkScan('3-4')
            operation.start(req)
            operation.abandon()
            with self.assertRaisesRegex(RuntimeError, 'already in progress'):
                operation.start(req)
            process.terminate.assert_not_called()
            process.poll.return_value = 0
            process.returncode = 0
            process.communicate.return_value = (b'+COPS: \r\nOK\r\n', b'')
            self.assertEqual(operation.poll(), [])
            self.assertIsNone(operation.request)
            self.assertFalse(operation.abandoned)
            operation.start(req)

    def test_timed_out_network_command_remains_busy_until_late_terminal(self):
        req = Request(3, 1, 9, 0x21, {})
        now = [0]
        with patch('zxic_qmi.network_scan.pathlib.Path.read_text', return_value='0581'), \
                patch('zxic_qmi.network_scan.subprocess.Popen') as launch:
            process = launch.return_value
            process.poll.return_value = None
            operation = NetworkScan('3-4', clock=lambda: now[0])
            operation.start(req)
            now[0] = 174
            with self.assertLogs(level='WARNING'):
                response = operation.poll()
            self.assertEqual(decode_response(response[0])[2][2], struct.pack('<HH', 1, 3))
            self.assertEqual(operation.poll(), [])
            with self.assertRaisesRegex(RuntimeError, 'already in progress'):
                operation.start(req)
            process.poll.return_value = 1
            process.returncode = 1
            process.communicate.return_value = (b'', b'AT timeout')
            with self.assertLogs(level='WARNING'):
                self.assertEqual(operation.poll(), [])
            self.assertIsNone(operation.request)
            operation.start(req)

    def test_bridge_shutdown_waits_for_network_worker(self):
        req = Request(3, 1, 9, 0x21, {})
        with patch('zxic_qmi.network_scan.pathlib.Path.read_text', return_value='0581'), \
                patch('zxic_qmi.network_scan.subprocess.Popen') as launch:
            process = launch.return_value
            operation = NetworkScan('3-4')
            operation.start(req)
            operation.cancel()
            process.terminate.assert_not_called()
            process.communicate.assert_called_once()
            self.assertIsNone(operation.request)
            self.assertIsNone(operation.process)

    def test_shutdown_keeps_worker_until_operation_finishes(self):
        started, finish = threading.Event(), threading.Event()
        process = MagicMock()
        def wait_for_process():
            started.set()
            if not finish.wait(2):
                raise AssertionError('test did not release worker')
            return b'', b''
        process.communicate.side_effect = wait_for_process
        operation = NetworkScan('3-4')
        operation.process = process
        operation.request = Request(3, 1, 9, 0x21, {})
        thread = threading.Thread(target=operation.cancel)
        thread.start()
        try:
            self.assertTrue(started.wait(1))
            self.assertTrue(thread.is_alive())
            self.assertIs(operation.process, process)
            process.terminate.assert_not_called()
        finally:
            finish.set()
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(operation.process)

    def test_timeout_waits_for_terminal_before_closing_at_interface(self):
        class AT:
            awaiting_terminal = False
            reads = 0

            def at(self, command, timeout):
                self.awaiting_terminal = True
                raise RuntimeError('timeout')

            def read(self, timeout):
                self.reads += 1
                if self.reads == 2:
                    self.awaiting_terminal = False

        at = AT()
        with self.assertRaisesRegex(RuntimeError, 'timeout'):
            with wait_for_terminal(at):
                at.at('AT+COPS=?', 170)
        self.assertEqual(at.reads, 2)


if __name__ == '__main__':
    unittest.main()
