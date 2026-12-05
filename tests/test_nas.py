import struct
import unittest

from zxic_qmi.nas import NAS
from zxic_qmi.qmux import translate
from zxic_qmi.control import Control
from zxic_qmi.uim import Unsupported
from zxic_qmi.usb_at import ATCommandError
from test_uim import decode_response


def nas_request():
    body = struct.pack('<BHHH', 0, 7, 0x24, 0)
    return struct.pack('<BHBBB', 1, len(body) + 5, 0, 3, 1) + body


class FakeAT:
    def __init__(self, cereg, cgatt, cops='+COPS: 0\r\nOK'):
        self.responses = {'AT+CEREG?': cereg, 'AT+CGATT?': cgatt, 'AT+COPS?': cops,
                          'AT+CGREG?': '+CGREG: 2,2\r\nOK', 'AT+CREG?': '+CREG: 1,2\r\nOK'}

    def at(self, command):
        if command not in self.responses:
            raise ATCommandError('unsupported command')
        return self.responses[command]


class NASTest(unittest.TestCase):
    def test_serving_indications_follow_changes_and_client_lifetime(self):
        at = FakeAT('+CEREG: 2,2\r\nOK', '+CGATT: 0\r\nOK')
        nas = NAS(at)
        control = Control(nas=nas)
        control.clients[3].update({1, 2})
        nas.register_events(1, {0x13: b'\1'})
        nas.register_events(2, {0x13: b'\1'})
        first = nas.poll_events(0)
        self.assertEqual([frame[5] for frame in first], [1, 2])
        self.assertEqual(nas.poll_events(5), [])
        at.responses['AT+CEREG?'] = '+CEREG: 2,5,"1234","1234567",7\r\nOK'
        at.responses['AT+CGATT?'] = '+CGATT: 1\r\nOK'
        at.responses['AT+COPS?'] = '+COPS: 0,2,"310001",7\r\nOK'
        changed = nas.poll_events(10)
        self.assertEqual(len(changed), 2)
        frame = changed[0]
        self.assertEqual(frame[3:6], b'\x80\x03\x01')
        self.assertEqual(frame[6:13], struct.pack('<BHHH', 4, 0, 0x24, len(frame) - 13))
        payload = frame[13:]
        fields = {}
        while payload:
            tag, size = struct.unpack_from('<BH', payload)
            fields[tag], payload = payload[3:3 + size], payload[3 + size:]
        self.assertEqual(fields[1], bytes([1, 0, 1, 2, 1, 8]))
        self.assertEqual(fields[0x1e], struct.pack('<I', 0x1234567))
        self.assertEqual(fields[0x25], struct.pack('<H', 0x1234))
        self.assertEqual(fields[0x29], struct.pack('<HHB', 310, 1, 1))
        control.request(0x23, {1: b'\x03\x01'})
        nas.register_events(2, {0x13: b'\0'})
        self.assertEqual(nas.clients, set())
        self.assertEqual(nas.poll_events(15), [])
        with self.assertRaises(Unsupported):
            nas.register_events(1, {0x1a: b'\1'})

    def test_late_subscriber_receives_current_serving_state_once(self):
        at = FakeAT('+CEREG: 2,2\r\nOK', '+CGATT: 0\r\nOK')
        nas = NAS(at)
        nas.register_events(1, {0x13: b'\1'})
        self.assertEqual([frame[5] for frame in nas.poll_events(0)], [1])
        nas.register_events(2, {0x13: b'\1'})
        self.assertEqual([frame[5] for frame in nas.poll_events(5)], [2])
        nas.register_events(2, {0x13: b'\1'})
        self.assertEqual(nas.poll_events(10), [])
        nas.release(2)
        nas.register_events(2, {0x13: b'\1'})
        at.responses['AT+CEREG?'] = 'ERROR'
        with self.assertLogs(level='WARNING'):
            self.assertEqual(nas.poll_events(15), [])
        at.responses['AT+CEREG?'] = '+CEREG: 2,2\r\nOK'
        self.assertEqual([frame[5] for frame in nas.poll_events(20)], [2])
        nas.register_events(3, {0x13: b'\1'})
        nas.release(3)
        at.responses['AT+CEREG?'] = '+CEREG: 2,3\r\nOK'
        self.assertEqual([frame[5] for frame in nas.poll_events(25)], [1, 2])

    def test_serving_poll_failure_does_not_emit_a_false_change(self):
        at = FakeAT('+CEREG: 2,2\r\nOK', '+CGATT: 0\r\nOK')
        nas = NAS(at)
        nas.register_events(1, {0x13: b'\1'})
        self.assertEqual(len(nas.poll_events(0)), 1)
        at.responses['AT+CEREG?'] = 'ERROR'
        with self.assertLogs(level='WARNING'):
            self.assertEqual(nas.poll_events(5), [])
        at.responses['AT+CEREG?'] = '+CEREG: 2,2\r\nOK'
        self.assertEqual(nas.poll_events(10), [])

    def test_signal_indications_and_serving_subscriptions_are_independent(self):
        at = FakeAT('+CEREG: 2,2\r\nOK', '+CGATT: 0\r\nOK', '+COPS: 0,2,"53001",0\r\nOK')
        at.responses['AT+CSQ'] = '+CSQ: 15,99\r\nOK'
        nas = NAS(at)
        nas.register_events(1, {0x13: b'\1', 0x19: b'\1'})
        events = nas.poll_events(0)
        self.assertEqual([struct.unpack_from('<H', item, 9)[0] for item in events], [0x24, 0x51])
        self.assertEqual(events[1][13:], bytes.fromhex('120100AD'))
        nas.register_events(2, {0x19: b'\1'})
        events = nas.poll_events(5)
        self.assertEqual([(event[5], struct.unpack_from('<H', event, 9)[0]) for event in events], [(2, 0x51)])
        nas.register_events(1, {0x19: b'\0'})
        at.responses['AT+CSQ'] = '+CSQ: 99,99\r\nOK'
        events = nas.poll_events(10)
        self.assertEqual([(event[5], struct.unpack_from('<H', event, 9)[0]) for event in events], [(2, 0x51)])
        self.assertEqual(events[0][13:], b'')
        self.assertEqual(nas.clients, {1})
        nas.release(1)
        nas.release(2)
        self.assertEqual(nas.poll_events(15), [])

    def test_system_info_reports_known_lte_data_without_inventing_vops(self):
        at = FakeAT('+CEREG: 2,1,"59AC","04309168",7,0\r\nOK', '+CGATT: 1\r\nOK')
        values = dict(NAS(at).request(0x4D, {}))
        info = values[0x19]
        self.assertEqual(info[0:2], b'\x01\x02')
        self.assertEqual(info[4:6], b'\x01\x00')
        self.assertEqual(struct.unpack_from('<I', info, 12)[0], 0x04309168)
        self.assertEqual(struct.unpack_from('<H', info, 27)[0], 0x59ac)
        self.assertNotIn(0x29, values)

    def test_serving_cell_earfcn_matches_registration(self):
        at = FakeAT('+CEREG: 2,1,"59AC","04309168",7,0\r\nOK', '')
        at.responses['AT+ZEMSCIQ=1'] = '+ZEMSCIQ: 1,16,70291816,255,22956,"46000",259,39148,40,44,25,255,5,0,0\r\nOK'
        self.assertEqual(dict(NAS(at).request(0x43, {}))[0x27], struct.pack('<I', 39148))

    def test_stale_or_unregistered_cell_does_not_supply_earfcn(self):
        from zxic_qmi.uim import Unsupported
        for registration in ('+CEREG: 2,1,"59AD","04309168",7\r\nOK',
                             '+CEREG: 2,1,"59AC","04309169",7\r\nOK',
                             '+CEREG: 2,2\r\nOK'):
            at = FakeAT(registration, '')
            at.responses['AT+ZEMSCIQ=1'] = '+ZEMSCIQ: 1,16,70291816,255,22956,"46000",259,39148,40,44,25,255,5,0,0\r\nOK'
            with self.assertRaises(Unsupported):
                NAS(at).request(0x43, {})

    def test_rf_band_uses_matching_lte_cell_and_known_band(self):
        at = FakeAT('+CEREG: 2,1,"59AC","0057DD89",7\r\nOK', '')
        at.responses['AT+ZEMSCIQ=1'] = '+ZEMSCIQ: 1,16,5758345,255,22956,"46000",372,1300,3,52,25,255,5,0,0\r\nOK'
        self.assertEqual(NAS(at).request(0x31, {}), [(1, struct.pack('<BBHH', 1, 8, 122, 1300))])
        at.responses['AT+ZEMSCIQ=1'] = at.responses['AT+ZEMSCIQ=1'].replace(',1300,3,', ',1300,40,')
        with self.assertRaises(Unsupported):
            NAS(at).request(0x31, {})
        at.responses['AT+ZEMSCIQ=1'] = at.responses['AT+ZEMSCIQ=1'].replace(',1300,40,', ',1300,99,')
        with self.assertRaises(Unsupported):
            NAS(at).request(0x31, {})
        at.responses['AT+ZEMSCIQ=1'] = at.responses['AT+ZEMSCIQ=1'].replace(',1300,99,', ',39148,40,')
        self.assertEqual(NAS(at).request(0x31, {}), [(1, struct.pack('<BBHH', 1, 8, 142, 39148))])
        at.responses['AT+CEREG?'] = '+CEREG: 2,1,"59AD","0057DD89",7\r\nOK'
        with self.assertRaises(Unsupported):
            NAS(at).request(0x31, {})

    def test_unknown_signal_reports_no_radio_measurements(self):
        at = FakeAT('+CEREG: 2,2\r\nOK', '')
        at.responses['AT+CSQ'] = '+CSQ: 99,99,0\r\nOK\r\n'
        self.assertEqual(NAS(at).request(0x4F, {}), [])

    def test_vendor_signal_code_does_not_fail_status_query(self):
        at = FakeAT('+CEREG: 2,2\r\nOK', '')
        at.responses['AT+CSQ'] = '+CSQ: 144,99,17\r\nOK\r\n'
        self.assertEqual(NAS(at).request(0x4F, {}), [])

    def test_standard_gsm_signal_is_returned_as_signed_rssi(self):
        for strength, expected in ((0, -113), (15, -83), (31, -51)):
            with self.subTest(strength=strength):
                at = FakeAT('', '', '+COPS: 0,2,"53001",0\r\nOK')
                at.responses['AT+CSQ'] = f'+CSQ: {strength},99\r\nOK'
                self.assertEqual(dict(NAS(at).request(0x4F, {}))[0x12], struct.pack('<b', expected))

    def test_wcdma_signal_uses_standard_csq_and_cesq(self):
        for technology in ('2', '4', '5', '6'):
            with self.subTest(technology=technology):
                at = FakeAT('', '', f'+COPS: 0,2,"53001",{technology}\r\nOK')
                at.responses['AT+CSQ'] = '+CSQ: 15,99\r\nOK'
                at.responses['AT+CESQ'] = '+CESQ: 99,99,41,31,255,255\r\nOK'
                values = dict(NAS(at).request(0x4F, {}))
                self.assertEqual(values[0x13], struct.pack('<bh', -83, -18))
                self.assertEqual(values[0x19], struct.pack('<h', -80))

    def test_wcdma_unknown_ecno_is_not_invented(self):
        at = FakeAT('', '', '+COPS: 0,2,"53001",2\r\nOK')
        at.responses['AT+CSQ'] = '+CSQ: 15,99\r\nOK'
        at.responses['AT+CESQ'] = '+CESQ: 99,99,41,255,255,255\r\nOK'
        self.assertEqual(NAS(at).request(0x4F, {}), [])
        at.responses['AT+CESQ'] = '+CESQ: 99,99,255,31,255,255\r\nOK'
        self.assertEqual(NAS(at).request(0x4F, {}), [(0x13, struct.pack('<bh', -83, -18))])

    def test_wcdma_signal_bounds_and_indication(self):
        at = FakeAT('', '', '+COPS: 0,2,"53001",2\r\nOK')
        at.responses['AT+CSQ'] = '+CSQ: 0,99\r\nOK'
        at.responses['AT+CESQ'] = '+CESQ: 99,99,0,0,255,255\r\nOK'
        nas = NAS(at)
        nas.register_events(1, {0x19: b'\1'})
        frame, = nas.poll_events(0)
        expected = [(0x13, struct.pack('<bh', -113, -49)), (0x19, struct.pack('<h', -121))]
        self.assertEqual(frame[13:], b''.join(struct.pack('<BH', tag, len(value)) + value
                                            for tag, value in expected))
        at.responses['AT+CSQ'] = '+CSQ: 31,99\r\nOK'
        at.responses['AT+CESQ'] = '+CESQ: 99,99,96,49,255,255\r\nOK'
        self.assertEqual(nas.request(0x4F, {}),
                         [(0x13, struct.pack('<bh', -51, 0)), (0x19, struct.pack('<h', -25))])

    def test_registered_lte_signal_uses_cesq_and_unavailable_placeholders(self):
        at = FakeAT('+CEREG: 2,5,"5908","08057704",7\r\nOK', '', '+COPS: 1,2,"46001",7\r\nOK')
        at.responses['AT+CSQ'] = '+CSQ: 142,99,17\r\nOK'
        at.responses['AT+CESQ'] = '+CESQ: 99,99,255,255,24,42\r\nOK'
        nas = NAS(at)
        expected = struct.pack('<bbhh', -128, -8, -99, -32768)
        self.assertEqual(dict(nas.request(0x4F, {}))[0x14], expected)
        nas.register_events(1, {0x19: b'\1'})
        frame, = nas.poll_events(0)
        self.assertEqual(frame[13:], struct.pack('<BH', 0x14, len(expected)) + expected)
        at.responses['AT+CSQ'] = '+CSQ: 15,99\r\nOK'
        self.assertEqual(dict(nas.request(0x4F, {}))[0x14], expected)
        at.responses['AT+CSQ'] = '+CSQ: 99,99\r\nOK'
        self.assertEqual(dict(nas.request(0x4F, {}))[0x14], expected)

    def test_signal_poll_keeps_last_value_on_failed_read(self):
        class InterruptibleAT(FakeAT):
            def at(self, command):
                if command == 'AT+CESQ' and self.fail:
                    raise RuntimeError('transport timeout')
                return super().at(command)
        at = InterruptibleAT('+CEREG: 2,5,"5908","08057704",7\r\nOK', '')
        at.fail = False
        at.responses['AT+CSQ'] = '+CSQ: 142,99\r\nOK'
        at.responses['AT+CESQ'] = '+CESQ: 99,99,255,255,24,42\r\nOK'
        nas = NAS(at)
        nas.register_events(1, {0x19: b'\1'})
        self.assertEqual(len(nas.poll_events(0)), 1)
        at.fail = True
        with self.assertLogs(level='WARNING'):
            self.assertEqual(nas.poll_events(5), [])
        at.fail = False
        self.assertEqual(nas.poll_events(10), [])
        at.responses['AT+CESQ'] = 'OK'
        with self.assertLogs(level='WARNING'):
            self.assertEqual(nas.poll_events(15), [])
        at.responses['AT+CEREG?'] = '+CEREG: 2,2\r\nOK'
        frame, = nas.poll_events(20)
        self.assertEqual(frame[13:], b'')

    def test_lte_signal_requires_registration_and_valid_rsrp(self):
        at = FakeAT('+CEREG: 2,5,"5908","08057704",7\r\nOK', '')
        at.responses['AT+CSQ'] = '+CSQ: 142,99,17\r\nOK'
        for code, expected in ((0, -140), (1, -140), (42, -99), (97, -44)):
            at.responses['AT+CESQ'] = f'+CESQ: 99,99,255,255,24,{code}\r\nOK'
            self.assertEqual(struct.unpack('<bbhh', dict(NAS(at).request(0x4F, {}))[0x14])[2], expected)
        at.responses['AT+CESQ'] = '+CESQ: 99,99,255,255,255,255\r\nOK'
        self.assertEqual(NAS(at).request(0x4F, {}), [])
        at.responses['AT+CESQ'] = '+CESQ: 99,99,255,255,255,42\r\nOK'
        self.assertEqual(struct.unpack('<bbhh', dict(NAS(at).request(0x4F, {}))[0x14])[1], -128)
        at.responses['AT+CEREG?'] = '+CEREG: 2,2\r\nOK'
        self.assertEqual(NAS(at).request(0x4F, {}), [])

    def test_vendor_signal_fields_follow_vendor_display(self):
        at = FakeAT('+CEREG: 2,5,"5908","08057704",7\r\nOK', '')
        at.responses['AT+CSQ'] = '+CSQ: 142,99,17\r\nOK'
        at.responses['AT+CESQ'] = '+CESQ: 99,99,255,255,23,41\r\nOK'
        at.responses['AT+ZEMSCIQ=1'] = '+ZEMSCIQ: 1,16,134575876,255,22792,"46001",80,1650,3,41,23,255,5,0,0\r\nOK'
        at.responses['AT+ZEPCG=31,1,0'] = '+ZEPCG: 31,1,1,6\r\nOK'
        self.assertEqual(struct.unpack('<bbhh', dict(NAS(at).request(0x4F, {}))[0x14]),
                         (-41, -23, -100, 60))

    def test_stale_vendor_cell_does_not_override_current_signal(self):
        at = FakeAT('+CEREG: 2,5,"5908","08057704",7\r\nOK', '')
        at.responses['AT+CSQ'] = '+CSQ: 142,99,17\r\nOK'
        at.responses['AT+CESQ'] = '+CESQ: 99,99,255,255,23,41\r\nOK'
        at.responses['AT+ZEMSCIQ=1'] = '+ZEMSCIQ: 1,16,134575877,255,22792,"46001",80,1650,3,41,23,255,5,0,0\r\nOK'
        at.responses['AT+ZEPCG=31,1,0'] = '+ZEPCG: 31,1,1,6\r\nOK'
        self.assertEqual(struct.unpack('<bbhh', dict(NAS(at).request(0x4F, {}))[0x14]),
                         (-128, -9, -100, 60))

    def test_standard_csq_is_not_reported_as_gsm_on_lte_or_unknown_rat(self):
        for cops in ('+COPS: 0,2,"53001",7\r\nOK', '+COPS: 0\r\nOK'):
            at = FakeAT('+CEREG: 2,2\r\nOK', '', cops)
            at.responses['AT+CSQ'] = '+CSQ: 15,99\r\nOK'
            self.assertEqual(NAS(at).request(0x4F, {}), [])

    def test_signal_query_survives_unavailable_radio_technology(self):
        class UnavailableRAT:
            def at(self, command):
                if command == 'AT+CSQ':
                    return '+CSQ: 15,99\r\nOK'
                raise ATCommandError('operator unavailable')
        self.assertEqual(NAS(UnavailableRAT()).request(0x4F, {}), [])

    def test_roaming_registered_lte(self):
        at = FakeAT('+CEREG: 2,5,"1234","1234567",7\r\nOK', '+CGATT: 1\r\nOK')
        values = decode_response(translate(nas_request(), None, nas=NAS(at)))[2]
        self.assertEqual(values[1], bytes([1, 0, 1, 2, 1, 8]))
        self.assertEqual(values[0x10], b'\x00')
        self.assertEqual(values[0x24], struct.pack('<H', 0x1234))
        self.assertEqual(values[0x1D], struct.pack('<I', 0x1234567))

    def test_searching_does_not_report_lte_service(self):
        at = FakeAT('+CEREG: 2,2\r\nOK', '+CGATT: 0\r\nOK')
        values = decode_response(translate(nas_request(), None, nas=NAS(at)))[2]
        self.assertEqual(values[1], bytes([2, 2, 2, 0, 0]))
        self.assertNotIn(0x10, values)

    def test_umts_packet_registration_when_eps_is_searching(self):
        at = FakeAT('+CEREG: 2,2\r\nOK', '+CGATT: 1\r\nOK', '+COPS: 0,2,"53001",2\r\nOK')
        at.responses['AT+CGREG?'] = '+CGREG: 2,5,"1234","02345678",2\r\nOK'
        at.responses['AT+CREG?'] = '+CREG: 1,5\r\nOK'
        values = dict(NAS(at).request(0x24, {}))
        self.assertEqual(values[1], bytes([1, 1, 1, 2, 1, 5]))
        self.assertEqual(values[0x10], b'\x00')
        self.assertEqual(values[0x1C], struct.pack('<H', 0x1234))
        self.assertEqual(values[0x1D], struct.pack('<I', 0x02345678))
        self.assertNotIn(0x24, values)

    def test_circuit_registration_uses_operator_radio_when_not_reported_by_creg(self):
        at = FakeAT('+CEREG: 2,2\r\nOK', '+CGATT: 0\r\nOK', '+COPS: 0,2,"53001",0\r\nOK')
        at.responses['AT+CREG?'] = '+CREG: 1,1\r\nOK'
        values = dict(NAS(at).request(0x24, {}))
        self.assertEqual(values[1], bytes([1, 1, 2, 2, 1, 4]))
        self.assertNotIn(0x1C, values)

    def test_unavailable_legacy_registration_keeps_eps_state(self):
        class EPSOnly(FakeAT):
            def at(self, command):
                if command in ('AT+CREG?', 'AT+CGREG?'):
                    raise RuntimeError('unsupported')
                return super().at(command)
        at = EPSOnly('+CEREG: 2,2\r\nOK', '+CGATT: 0\r\nOK')
        self.assertEqual(dict(NAS(at).request(0x24, {}))[1], bytes([2, 0, 2, 0, 0]))

    def test_registration_ignores_unsolicited_single_field_line(self):
        at = FakeAT('+CEREG: 2\r\n+CEREG: 2,5,"1234","1234567",7\r\nOK',
                    '+CGATT: 1\r\nOK')
        values = dict(NAS(at).request(0x24, {}))
        self.assertEqual(values[1], bytes([1, 0, 1, 2, 1, 8]))
        self.assertEqual(values[0x10], b'\x00')

    def test_registered_numeric_operator_preserves_mnc_length(self):
        for code, three_digits in [('31001', 0), ('310001', 1)]:
            with self.subTest(code=code):
                at = FakeAT('+CEREG: 2,1,"1234","1234567",7\r\nOK',
                            '+CGATT: 1\r\nOK', f'+COPS: 0,2,"{code}",7\r\nOK')
                values = dict(NAS(at).request(0x24, {}))
                self.assertEqual(values[0x12], struct.pack('<HHB', 310, 1, 0))
                self.assertEqual(values[0x27], struct.pack('<HHB', 310, 1, three_digits))

    def test_operator_name_is_not_mistaken_for_numeric_plmn(self):
        at = FakeAT('+CEREG: 2,1\r\nOK', '+CGATT: 1\r\nOK', '+COPS: 0,0,"310001",7\r\nOK')
        values = dict(NAS(at).request(0x24, {}))
        self.assertNotIn(0x12, values)

    def test_network_selection_mode_and_manual_operator(self):
        for response, expected in [
            ('+COPS: 0\r\nOK', {0x16: b'\0'}),
            ('+COPS: 1,2,"310001",7\r\nOK',
             {0x16: b'\1', 0x1b: struct.pack('<HHB', 310, 1, 1)}),
            ('+COPS: 1,0,"Some operator",7\r\nOK', {0x16: b'\1'}),
        ]:
            with self.subTest(response=response):
                at = FakeAT('', '', response)
                self.assertEqual(dict(NAS(at).request(0x34, {})), expected)

    def test_deregistered_and_fallback_selection_are_not_misreported(self):
        from zxic_qmi.uim import Unsupported
        for mode in (2, 4):
            at = FakeAT('', '', f'+COPS: {mode}\r\nOK')
            with self.assertRaises(Unsupported):
                NAS(at).request(0x34, {})

    def test_roaming_preference_follows_vendor_sysconfig(self):
        at = FakeAT('', '')
        for raw, expected in [('2,12,0,2', 1), ('2,12,1,2', 0xff)]:
            at.responses['AT^SYSCONFIG?'] = f'^SYSCONFIG: {raw}\r\nOK'
            self.assertEqual(dict(NAS(at).request(0x34, {}))[0x14], struct.pack('<H', expected))
        at.responses['AT^SYSCONFIG?'] = '^SYSCONFIG: 2,12,2,2\r\nOK'
        self.assertNotIn(0x14, dict(NAS(at).request(0x34, {})))


if __name__ == '__main__':
    unittest.main()
