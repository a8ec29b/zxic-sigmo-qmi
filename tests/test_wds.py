import struct
import ipaddress
import tempfile
import unittest
from unittest.mock import Mock
from pathlib import Path

from test_uim import decode_response
from zxic_qmi.control import Control
from zxic_qmi.qmux import translate
from zxic_qmi.wds import WDS
from zxic_qmi.vendor_apn import VendorAPN, parse_vendor_apns
from zxic_qmi.wda import WDA
from zxic_qmi.pdp import runtime_contexts
from zxic_qmi.uim import Malformed, Unsupported


def request(message, tlvs=()):
    payload = b''.join(struct.pack('<BH', tag, len(value)) + value for tag, value in tlvs)
    body = struct.pack('<BHHH', 0, 1, message, len(payload)) + payload
    return struct.pack('<BHBBB', 1, len(body) + 5, 0, 1, 1) + body


class AT:
    def at(self, command):
        if command != 'AT+CGDCONT?':
            raise AssertionError(command)
        return ('+CGDCONT: 1,"IPV4V6","web","0.0.0.0",0,0\r\n'
                '+CGDCONT: 2,"IPV4V6","ims","0.0.0.0",0,0\r\nOK')


class WDSTest(unittest.TestCase):
    def test_direct_profile_create_and_delete_reject_unrepresentable_fields(self):
        control = Mock()
        control.create_profile.return_value = 3
        wds = WDS(AT(), direct_profiles=control)
        fields = {1: b'\0', 0x11: b'\x03', 0x14: b'cmhk'}
        self.assertEqual(wds.request(1, 0x27, fields), [(1, b'\0\x03')])
        control.create_profile.assert_called_once_with('cmhk', 'IPV4V6', '')
        self.assertEqual(wds.request(1, 0x29, {1: b'\0\x03'}), [])
        control.delete_profile.assert_called_once_with(3)
        for tag, value in ((0x1d, b'\x04'), (0x1b, b'user'),
                           (0x2f, b'\x01'), (0xdd, b'\x01' + bytes(7))):
            with self.subTest(tag=tag), self.assertRaises(Unsupported):
                wds.request(1, 0x27, fields | {tag: value})

    def test_direct_profile_create_translates_authentication(self):
        control = Mock()
        control.create_profile.return_value = 3
        wds = WDS(AT(), direct_profiles=control)
        fields = {1: b'\0', 0x11: b'\x03', 0x14: b'cmhk', 0x1d: b'\x02',
                  0x1b: b'user', 0x1c: b'secret'}
        self.assertEqual(wds.request(1, 0x27, fields), [(1, b'\0\x03')])
        control.create_profile.assert_called_once_with('cmhk', 'IPV4V6', '',
                                                       authentication=(2, 'user', 'secret'))

    def test_direct_profile_name_round_trip(self):
        control = Mock()
        control.create_profile.return_value = 3
        control.profile_name.return_value = 'wwan-go-3'
        control.profile_names.return_value = {1: 'wwan-go-3'}
        control.profile_authentication.return_value = (2, 'user')
        wds = WDS(AT(), direct_profiles=control)
        fields = {1: b'\0', 0x10: b'wwan-go-3', 0x11: b'\x03', 0x14: b'cmhk',
                  0x2f: b'\0', 0xdd: bytes(8)}
        wds.request(1, 0x27, fields)
        control.create_profile.assert_called_once_with('cmhk', 'IPV4V6', 'wwan-go-3')
        settings = dict(wds.request(1, 0x2b, {1: b'\0\x01'}))
        self.assertEqual(settings[0x10], b'wwan-go-3')
        self.assertEqual((settings[0x1d], settings[0x1b]), (b'\x02', b'user'))
        self.assertNotIn(0x1c, settings)
        listing = dict(wds.request(1, 0x2a, {}))[1]
        self.assertEqual(listing, b'\x02\x00\x01\x09wwan-go-3\x00\x02\x00')

    def test_direct_profile_update_translates_apn_and_pdp_type(self):
        control = Mock()
        wds = WDS(AT(), direct_profiles=control)
        self.assertEqual(wds.request(1, 0x28, {1: b'\0\x03', 0x14: b'internet', 0x11: b'\x03'}), [])
        control.update_profile.assert_called_once_with(3, 'internet', 'IPV4V6', None)
        wds.request(1, 0x28, {1: b'\0\x03', 0x10: b'new name'})
        control.update_profile.assert_called_with(3, None, None, 'new name')
        with self.assertRaises(Unsupported):
            wds.request(1, 0x28, {1: b'\0\x03', 0x1d: b'\x01'})

    def test_direct_profile_update_requires_complete_credentials(self):
        control = Mock()
        wds = WDS(AT(), direct_profiles=control)
        wds.request(1, 0x28, {1: b'\0\x03', 0x1d: b'\x01', 0x1b: b'user', 0x1c: b'secret'})
        control.update_profile.assert_called_once_with(3, None, None, None,
                                                       authentication=(1, 'user', 'secret'))
        for fields in ({0x1b: b'user'}, {0x1d: b'\x01', 0x1b: b'user'},
                       {0x1d: b'\0', 0x1c: b'secret'}):
            with self.subTest(fields=fields), self.assertRaises(Unsupported):
                wds.request(1, 0x28, {1: b'\0\x03'} | fields)
        wds.request(1, 0x28, {1: b'\0\x03', 0x1d: b'\0'})
        control.update_profile.assert_called_with(3, None, None, None, authentication=(0, None, None))
        wds.request(1, 0x28, {1: b'\0\x03', 0x1c: b'new-secret'})
        control.update_profile.assert_called_with(3, None, None, None,
                                                  authentication=(None, None, 'new-secret'))

    def test_profile_snapshot_matches_visible_dual_stack_profiles(self):
        first = VendorAPN(0, 4, 'example', 'internet', 'none', '', 'IPv4v6')
        second = VendorAPN(0, 6, 'example', 'internet', 'none', '', 'IPv4v6')
        wds = WDS(AT(), vendor_control=Mock())
        wds.profiles = Mock(return_value=([], {128: first, 129: second}))
        snapshot = wds.profile_snapshot()
        self.assertEqual(set(snapshot), {128})
        self.assertEqual(snapshot[128], (first, second))

    def test_direct_profile_name_change_emits_modified_event(self):
        control = Mock()
        control.profile_names.side_effect = [{1: 'old'}, {1: 'new'}, {1: 'new'}]
        wds = WDS(AT(), direct_profiles=control)
        wds.request(1, 0xA7, {0x10: b'\x01\x00\x01'})
        wds.request(1, 0x03, {0x19: b'\x01'})
        self.assertEqual(wds.poll_events(0)[0][13:], bytes.fromhex('100300000103'))
        self.assertEqual(wds.poll_events(10), [])
        self.assertEqual(control.profile_names.call_count, 3)

    def test_direct_profile_authentication_changes_emit_modified_event(self):
        control = Mock()
        control.profile_names.return_value = {}
        control.profile_authentications.return_value = {1: (1, 'old')}
        wds = WDS(AT(), direct_profiles=control)
        wds.request(1, 0xA7, {0x10: b'\x01\x00\x01'})
        wds.request(1, 0x03, {0x19: b'\x01'})
        control.profile_authentications.return_value = {1: (2, 'new')}
        self.assertEqual(wds.poll_events(0)[0][13:], bytes.fromhex('100300000103'))
        wds.request(2, 0x28, {1: b'\0\x01', 0x1c: b'new-secret'})
        self.assertEqual(wds.poll_events(10)[0][13:], bytes.fromhex('100300000103'))
        self.assertEqual(wds.poll_events(20), [])

    def test_profile_change_subscription_reports_filtered_changes(self):
        wds = WDS(AT())
        snapshots = [{1: 'old', 2: 'unchanged'}, {1: 'new', 3: 'created'},
                     {1: 'new', 3: 'created'}]
        wds.profile_snapshot = Mock(side_effect=snapshots)
        wds.request(1, 0xA7, {0x10: bytes([3, 0, 1, 0, 2, 0, 3])})
        wds.request(1, 0x03, {0x19: b'\x01'})
        events = wds.poll_events(0)
        self.assertEqual([frame[13:] for frame in events], [
            bytes.fromhex('100300000103'), bytes.fromhex('100300000202'),
            bytes.fromhex('100300000301')])
        self.assertEqual(wds.poll_events(10), [])
        wds.release(1)
        self.assertEqual(wds.poll_events(20), [])
        self.assertEqual(wds.profile_snapshot.call_count, 3)

    def test_profile_monitor_keeps_baseline_after_read_failure(self):
        wds = WDS(AT())
        wds.profile_snapshot = Mock(side_effect=[{1: 'old'}, RuntimeError('read failed'), {1: 'new'}])
        wds.request(1, 0xA7, {0x10: b'\x01\x00\x01'})
        wds.request(1, 0x03, {0x19: b'\x01'})
        with self.assertLogs(level='WARNING'):
            self.assertEqual(wds.poll_events(0), [])
        self.assertEqual(wds.poll_events(10)[0][13:], bytes.fromhex('100300000103'))

    def test_profile_subscription_rejects_bad_filter_and_cleans_up(self):
        wds = WDS(AT())
        with self.assertRaises(Malformed):
            wds.request(1, 0xA7, {0x10: b'\x02\x00\x01'})
        with self.assertRaises(Unsupported):
            wds.request(1, 0xA7, {0x10: b'\x01\x01\x01'})
        wds.request(1, 0xA7, {0x10: b'\x01\x00\x01'})
        wds.request(1, 3, {0x19: b'\x01'})
        wds.request(1, 3, {0x19: b'\x00'})
        self.assertNotIn(1, wds.profile_clients)
        self.assertNotIn(1, wds.profile_snapshots)
        wds.release(1)
        self.assertNotIn(1, wds.profile_filters)

    def test_shutdown_retries_only_unattached_owned_contexts(self):
        activator = Mock()
        relay = Mock(running=True)
        relay.close.side_effect = RuntimeError('relay did not stop')
        context, = runtime_contexts('+CGCONTRDP: 3,6,"cmhk","10.0.0.1"')
        wds = WDS(AT(), activator=activator)
        wds.sessions[1] = (1, relay, context, ipaddress.IPv4Interface('10.0.0.1/24'))
        with self.assertLogs(level='WARNING'):
            wds.shutdown()
        activator.retry_unattached.assert_called_once_with({3})
        activator.release.assert_not_called()

    def test_disconnect_notifies_without_waiting_for_cleanup(self):
        context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","fe80::1"')
        address = ipaddress.IPv6Interface('2001:db8::1/64')
        first = Mock(running=False)
        first.close.side_effect = AssertionError('cleanup must not block notifications')
        second = Mock(running=False)
        wds = WDS(AT())
        wds.sessions[1] = (1, first, context, address)
        wds.sessions[2] = (2, second, context, address)
        indications = wds.poll_events(0)
        self.assertEqual([frame[5] for frame in indications], [1, 2])
        self.assertEqual(wds.disconnected, {1, 2})
        first.request_stop.assert_called_once()
        second.request_stop.assert_called_once()
        first.close.assert_not_called()
        second.close.assert_not_called()
        self.assertEqual(wds.poll_events(5), [])

    def test_confirmed_ims_relay_failure_requests_one_recovery(self):
        context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","fe80::1"')
        relay = Mock(running=False, is_ims=True, error=RuntimeError('relay exited'), cleanup_error=None)
        relay.thread.is_alive.return_value = True
        recovery = Mock()
        wds = WDS(AT(), relay_failure=recovery)
        wds.sessions[1] = (1, relay, context, ipaddress.IPv6Interface('2001:db8::1/64'))
        self.assertEqual(len(wds.poll_events(0)), 1)
        self.assertEqual(wds.poll_events(5), [])
        recovery.assert_not_called()
        relay.thread.is_alive.return_value = False
        relay.cleanup_error = RuntimeError('cleanup unknown')
        wds.poll_events(10)
        recovery.assert_not_called()
        relay.cleanup_error = None
        wds.poll_events(15)
        wds.poll_events(20)
        recovery.assert_called_once_with()

    def test_non_ims_and_normal_relay_exit_do_not_request_recovery(self):
        context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","fe80::1"')
        address = ipaddress.IPv6Interface('2001:db8::1/64')
        data = Mock(running=False, is_ims=False, error=RuntimeError('relay exited'), cleanup_error=None)
        normal = Mock(running=False, is_ims=True, error=None, cleanup_error=None)
        data.thread.is_alive.return_value = normal.thread.is_alive.return_value = False
        recovery = Mock()
        wds = WDS(AT(), relay_failure=recovery)
        wds.sessions[1] = (1, data, context, address)
        wds.sessions[2] = (2, normal, context, address)
        self.assertEqual(len(wds.poll_events(0)), 2)
        wds.poll_events(5)
        recovery.assert_not_called()

    def test_failed_stale_cleanup_preserves_disconnected_state(self):
        context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","fe80::1"')
        address = ipaddress.IPv6Interface('2001:db8::1/64')
        relay = Mock(running=False)
        relay.close.side_effect = RuntimeError('relay did not stop')
        wds = WDS(AT())
        wds.sessions[1] = (1, relay, context, address)
        wds.disconnected.add(1)
        with self.assertLogs(level='WARNING'):
            with self.assertRaises(Unsupported):
                wds.request(2, 0x20, {})
        self.assertIn(1, wds.sessions)
        self.assertIn(1, wds.disconnected)

    def test_failed_relay_close_retains_session_until_cleanup_succeeds(self):
        context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","fe80::1"')
        address = ipaddress.IPv6Interface('2001:db8::1/64')
        relay = Mock(interface='wan2')
        relay.close.side_effect = [RuntimeError('relay did not stop'), None]
        activator = Mock()
        wds = WDS(AT(), activator=activator)
        wds.sessions[1] = (10, relay, context, address)
        with self.assertRaisesRegex(RuntimeError, 'relay did not stop'):
            wds.request(1, 0x21, {1: struct.pack('<I', 10)})
        self.assertIn(1, wds.sessions)
        activator.release.assert_not_called()
        wds.request(1, 0x21, {1: struct.pack('<I', 10)})
        self.assertNotIn(1, wds.sessions)
        activator.release.assert_called_once_with(2, 'wan2', address.ip)

    def test_client_release_does_not_forget_relay_that_failed_to_close(self):
        context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","fe80::1"')
        address = ipaddress.IPv6Interface('2001:db8::1/64')
        relay = Mock(interface='wan2', running=True)
        relay.close.side_effect = [RuntimeError('relay did not stop'), None]
        activator = Mock()
        wds = WDS(AT(), activator=activator)
        wds.sessions[1] = (10, relay, context, address)
        wds.release(1)
        self.assertIn(1, wds.sessions)
        self.assertIn(1, wds.disconnected)
        self.assertEqual(dict(wds.request(1, 0x22, {}))[1], b'\x01')
        with self.assertRaises(RuntimeError):
            wds.live_session(1)
        activator.release.assert_not_called()
        wds.release(1)
        self.assertNotIn(1, wds.sessions)
        self.assertNotIn(1, wds.disconnected)
        activator.release.assert_called_once_with(2, 'wan2', address.ip)

    def test_failed_pdp_release_retains_session_for_retry(self):
        context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","fe80::1"')
        address = ipaddress.IPv6Interface('2001:db8::1/64')
        relay = Mock(interface='wan2', running=False)
        activator = Mock()
        activator.release.side_effect = [RuntimeError('cannot inspect routes'), None]
        wds = WDS(AT(), activator=activator)
        wds.sessions[1] = (10, relay, context, address)
        with self.assertRaisesRegex(RuntimeError, 'cannot inspect routes'):
            wds.request(1, 0x21, {1: struct.pack('<I', 10)})
        self.assertIn(1, wds.sessions)
        wds.request(1, 0x21, {1: struct.pack('<I', 10)})
        self.assertNotIn(1, wds.sessions)
        self.assertEqual(activator.release.call_count, 2)

    def test_failed_relay_releases_created_pdp_only_without_another_session(self):
        context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","fe80::1"')
        address = ipaddress.IPv6Interface('2001:db8::1/64')

        class FailedRelay:
            interface = 'wan2'
            local = address
            start_cleanup_complete = True
            def start(self, mux, **kwargs):
                self.context = context
                raise RuntimeError('relay failed')

        for shared in (False, True):
            activator = Mock()
            wds = WDS(AT(), relay_factory=FailedRelay, activator=activator)
            wds.bindings[1] = 2
            if shared:
                wds.sessions[2] = (3, type('Relay', (), {'running': True})(), context, address)
            with self.assertRaisesRegex(RuntimeError, 'relay failed'):
                wds.request(1, 0x20, {0x14: b'ims', 0x19: b'\x04'})
            if shared:
                activator.release.assert_not_called()
            else:
                activator.release.assert_called_once_with(2, 'wan2', address.ip)

        FailedRelay.start_cleanup_complete = False
        FailedRelay.cid = 2
        activator = Mock()
        wds = WDS(AT(), relay_factory=FailedRelay, activator=activator)
        wds.bindings[1] = 2
        with self.assertRaisesRegex(RuntimeError, 'relay failed'):
            wds.request(1, 0x20, {0x14: b'ims'})
        activator.release.assert_not_called()
        wds.shutdown()
        activator.retry_unattached.assert_called_once_with({2})

    def test_replacing_stopped_relay_releases_its_pdp(self):
        context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","fe80::1"')
        address = ipaddress.IPv6Interface('2001:db8::1/64')
        class Relay:
            interface = 'wan2'
            running = False
            def close(self):
                pass
            def start(self, mux, **kwargs):
                self.running = True
                return context, address
        activator = Mock()
        wds = WDS(AT(), relay_factory=Relay, activator=activator)
        wds.bindings.update({1: 2, 2: 2})
        wds.sessions[1] = (1, Relay(), context, address)
        wds.request(2, 0x20, {0x14: b'ims', 0x19: b'\x06'})
        activator.release.assert_called_once_with(2, 'wan2', address.ip)

    def test_shared_pdp_is_released_after_last_client(self):
        class Relay:
            interface = 'wan2'
            def close(self):
                pass
        context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","fe80::1"')
        activator = Mock()
        wds = WDS(AT(), activator=activator)
        address = ipaddress.IPv6Interface('2001:db8::1/64')
        wds.sessions[1] = (10, Relay(), context, address)
        wds.sessions[2] = (11, Relay(), context, address)
        wds.request(1, 0x21, {1: struct.pack('<I', 10)})
        activator.release.assert_not_called()
        wds.release(2)
        activator.release.assert_called_once_with(2, 'wan2', address.ip)

    def test_status_subscriptions_detect_dns_changes_and_suppress_disconnect(self):
        class RuntimeAT:
            dns = '2001:db8::53'
            active = True

            def at(self, command):
                if command == 'AT+CGACT?':
                    return f'+CGACT: 2,{int(self.active)}\r\nOK'
                if command == 'AT+CGCONTRDP=2':
                    return f'+CGCONTRDP: 2,6,"ims","fe80::1",,"{self.dns}"\r\nOK'
                raise AssertionError(command)

        class Relay:
            running = True
            mtu = 1400

            def request_stop(self):
                self.running = False

            def close(self):
                self.running = False

        at, relay = RuntimeAT(), Relay()
        context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","fe80::1"')
        wds = WDS(at)
        wds.sessions[7] = (1, relay, context, ipaddress.IPv6Interface('2001:db8::1/64'))
        self.assertEqual(wds.request(7, 3, {0x11: b'\x01', 0x12: b'\x01'}), [])
        self.assertEqual(wds.poll_events(0), [])
        at.dns = '2001:db8::54'
        indication, = wds.poll_events(5)
        self.assertEqual(struct.unpack_from('<H', indication, 9)[0], 0x8C)
        self.assertEqual(indication[13:], struct.pack('<BHI', 0x10, 4, 1 << 4))
        self.assertEqual(wds.poll_events(10), [])
        at.active = False
        self.assertEqual(wds.poll_events(15), [])
        self.assertFalse(relay.running)
        self.assertNotIn(7, wds.runtime_snapshots)
        wds.release(7)
        self.assertNotIn(7, wds.extended)
        self.assertNotIn(7, wds.suppressed)

    def test_status_subscription_validation_is_atomic(self):
        wds = WDS(AT())
        wds.profile_snapshot = Mock(side_effect=RuntimeError('read failed'))
        with self.assertRaisesRegex(RuntimeError, 'read failed'):
            wds.request(1, 3, {0x11: b'\x01', 0x19: b'\x01'})
        with self.assertRaises(Malformed):
            wds.request(1, 3, {0x12: b'\x02'})
        self.assertEqual(wds.suppressed, set())
        self.assertEqual(wds.extended, set())

    def test_packet_statistics_are_scoped_to_live_session_and_requested_fields(self):
        class Relay:
            running = True
            statistics = (5, 7, 1000, 2000)

        wds = WDS(AT())
        wds.sessions[7] = (42, Relay(), None, None)
        values = dict(wds.request(7, 0x24, {1: struct.pack('<I', 0x3ff)}))
        self.assertEqual(values, {0x10: struct.pack('<I', 5), 0x11: struct.pack('<I', 7),
                                  0x19: struct.pack('<Q', 1000), 0x1a: struct.pack('<Q', 2000)})
        self.assertEqual(dict(wds.request(7, 0x24, {1: struct.pack('<I', 0x40)})),
                         {0x19: struct.pack('<Q', 1000)})
        with self.assertRaises(RuntimeError):
            wds.request(8, 0x24, {1: struct.pack('<I', 0x3ff)})

    def test_pdp_loss_emits_one_disconnect_indication(self):
        class ActivityAT:
            response = '+CGACT: 2,1\r\nOK'

            def at(self, command):
                self.assert_command = command
                return self.response

        class Relay:
            running = True

            def request_stop(self):
                self.running = False

            def close(self):
                self.running = False

        at, relay = ActivityAT(), Relay()
        wds = WDS(at)
        wds.sessions[7] = (42, relay, type('Context', (), {'cid': 2})(), None)
        self.assertEqual(wds.poll_events(0), [])
        at.response = 'OK'
        self.assertEqual(wds.poll_events(5), [])
        self.assertTrue(relay.running)
        at.response = '+CGACT: 1,1\r\nOK'
        self.assertEqual(wds.poll_events(10), [])
        self.assertTrue(relay.running)
        at.response = '+CGACT: 2,0\r\nOK'
        indication, = wds.poll_events(15)
        self.assertEqual(indication, bytes.fromhex('011100800107040000220005000102000100'))
        self.assertFalse(relay.running)
        self.assertEqual(wds.poll_events(20), [])
        self.assertEqual(dict(wds.request(7, 0x22, {}))[1], b'\x01')

    def test_relay_exit_emits_disconnect_without_at_query(self):
        class Relay:
            running = False

            def request_stop(self):
                pass

            def close(self):
                pass

        wds = WDS(AT())
        wds.sessions[3] = (1, Relay(), type('Context', (), {'cid': 2})(), None)
        self.assertEqual(len(wds.poll_events(0)), 1)
        self.assertEqual(wds.poll_events(5), [])

    def test_stopped_relay_does_not_block_a_new_session(self):
        context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","fe80::1"')

        class Relay:
            running = False
            closed = False

            def start(self, mux, family=None):
                self.running = True
                return context, ipaddress.IPv6Interface('2001:db8::1/64')

            def close(self):
                self.closed = True
                self.running = False

        old, new = Relay(), Relay()
        relays = iter((old, new))
        wds = WDS(AT(), relay_factory=lambda: next(relays))
        wds.bindings.update({1: 2, 2: 2})
        request_tlvs = {0x14: b'ims', 0x19: b'\x06'}
        wds.request(1, 0x20, request_tlvs)
        with self.assertRaises(Unsupported):
            wds.request(2, 0x20, request_tlvs)
        old.running = False
        self.assertEqual(dict(wds.request(1, 0x22, {}))[1], b'\x01')
        result = dict(wds.request(2, 0x20, request_tlvs))
        self.assertTrue(old.closed)
        self.assertEqual(result[1], struct.pack('<I', 2))
        self.assertEqual(set(wds.sessions), {2})
        self.assertEqual(wds.bindings[1], 2)

    def test_distinct_ims_profiles_can_run_and_stop_independently(self):
        class TwoIMS(AT):
            def at(self, command):
                if command == 'AT+CGDCONT?':
                    return ('+CGDCONT: 2,"IPV6","ims"\r\n'
                            '+CGDCONT: 3,"IPV6","ims"\r\nOK')
                return super().at(command)
        class Relay:
            running = False
            def start(self, mux, cid=None, family=None):
                self.mux = mux
                self.running = True
                return runtime_contexts(f'+CGCONTRDP: {cid},6,"ims","fe80::{cid}"')[0], \
                    ipaddress.IPv6Interface(f'2001:db8::{cid}/64')
            def close(self):
                self.running = False
        relays = [Relay(), Relay()]
        wds = WDS(TwoIMS(), relay_factory=iter(relays).__next__)
        wds.bindings.update({1: 2, 2: 3})
        first = dict(wds.request(1, 0x20, {0x31: b'\x02'}))[1]
        second = dict(wds.request(2, 0x20, {0x31: b'\x03'}))[1]
        self.assertNotEqual(first, second)
        with self.assertRaises(Unsupported):
            wds.request(1, 0x4D, {1: b'\x06'})
        wds.request(1, 0x21, {1: first})
        self.assertFalse(relays[0].running)
        self.assertTrue(relays[1].running)
        self.assertEqual(dict(wds.request(2, 0x22, {}))[1], b'\x02')
        wds.request(2, 0x21, {1: second})
        self.assertFalse(relays[1].running)

    def test_dual_stack_same_mux_has_separate_family_settings(self):
        class DualAT(AT):
            def at(self, command):
                if command == 'AT+CGACT?':
                    return '+CGACT: 2,1\r\nOK'
                if command == 'AT+CGCONTRDP=2':
                    return ('+CGCONTRDP: 2,6,"ims","10.23.1.2","10.23.1.1","1.1.1.1"\r\n'
                            '+CGCONTRDP: 2,6,"ims","fe80::1",,"2001:db8::53"\r\nOK')
                return super().at(command)
        class Relay:
            running = False
            mtu = 1280
            def start(self, mux, cid=None, family=6):
                self.running = True
                if family == 4:
                    context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","10.23.1.2"')
                    return context, ipaddress.IPv4Interface('10.23.1.2/30')
                context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","fe80::1"')
                return context, ipaddress.IPv6Interface('2001:db8::1/64')
            def close(self):
                self.running = False
        relays = [Relay(), Relay()]
        wds = WDS(DualAT(), relay_factory=iter(relays).__next__)
        wds.bindings.update({1: 2, 2: 2})
        wds.families.update({1: 4, 2: 6})
        first = dict(wds.request(1, 0x20, {0x31: b'\x02', 0x19: b'\x04'}))[1]
        second = dict(wds.request(2, 0x20, {0x31: b'\x02', 0x19: b'\x06'}))[1]
        runtime = dict(wds.request(1, 0x2D, {}))
        self.assertEqual(runtime[0x29], struct.pack('<I', 1280))
        self.assertEqual(runtime[0x1e], bytes([2, 1, 23, 10]))
        self.assertEqual(runtime[0x21], bytes([252, 255, 255, 255]))
        self.assertEqual(runtime[0x2b], b'\x04')
        mask = (1 << 4) | (1 << 8) | (1 << 9) | (1 << 15)
        status = dict(wds.request(1, 0x22, {0x10: struct.pack('<I', mask)}))
        self.assertEqual(status[0x11], runtime[0x1e])
        self.assertEqual(status[0x13], runtime[0x20])
        self.assertEqual(status[0x14], runtime[0x21])
        self.assertEqual(status[0x16], runtime[0x15])
        wds.request(1, 0x21, {1: first})
        self.assertEqual(dict(wds.request(2, 0x22, {}))[1], b'\x02')
        wds.request(2, 0x21, {1: second})

    def test_ipv4_runtime_supplies_virtual_peer_when_pdp_has_no_gateway(self):
        class NoGatewayAT(AT):
            def at(self, command):
                if command == 'AT+CGACT?':
                    return '+CGACT: 2,1\r\nOK'
                if command == 'AT+CGCONTRDP=2':
                    return '+CGCONTRDP: 2,6,"ims","10.23.1.2"\r\nOK'
                return super().at(command)
        context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","10.23.1.2"')
        relay = type('Relay', (), {'running': True, 'mtu': 1400, 'statistics': (0, 0, 0, 0)})()
        wds = WDS(NoGatewayAT())
        wds.sessions[1] = (1, relay, context, ipaddress.IPv4Interface('10.23.1.2/32'))
        settings = dict(wds.request(1, 0x2D, {}))
        self.assertEqual(settings[0x20], ipaddress.IPv4Address('10.23.1.3').packed[::-1])
        self.assertEqual(settings[0x21], ipaddress.IPv4Address('255.255.255.254').packed[::-1])

    def test_shared_ipv4_reports_virtual_address_but_tracks_real_pdp(self):
        class SharedAT(AT):
            address = '10.23.1.2'
            def at(self, command):
                if command == 'AT+CGACT?':
                    return '+CGACT: 1,1\r\nOK'
                if command == 'AT+CGCONTRDP=1':
                    return f'+CGCONTRDP: 1,5,"web","{self.address}","10.23.1.1","1.1.1.1"\r\nOK'
                return super().at(command)
        at = SharedAT()
        context, = runtime_contexts('+CGCONTRDP: 1,5,"web","10.23.1.2"')
        relay = type('Relay', (), {'running': True, 'mtu': 1400, 'shared_ipv4': True,
                                  'pdp_address': ipaddress.IPv4Address('10.23.1.2'),
                                  'virtual_gateway': ipaddress.IPv4Address('198.18.0.1')})()
        wds = WDS(at)
        wds.sessions[1] = (1, relay, context, ipaddress.IPv4Interface('198.18.0.2/30'))
        settings = dict(wds.request(1, 0x2D, {}))
        self.assertEqual(settings[0x1e], ipaddress.IPv4Address('198.18.0.2').packed[::-1])
        self.assertEqual(settings[0x20], ipaddress.IPv4Address('198.18.0.1').packed[::-1])
        self.assertEqual(settings[0x15], ipaddress.IPv4Address('1.1.1.1').packed[::-1])
        at.address = '10.23.1.3'
        with self.assertRaisesRegex(RuntimeError, 'runtime no longer matches'):
            wds.request(1, 0x2D, {})

    def test_shared_ipv4_disconnects_after_confirmed_pdp_change_without_subscription(self):
        class SharedAT:
            response = '+CGCONTRDP: 1,5,"web","10.23.1.2"\r\nOK'
            def at(self, command):
                if command == 'AT+CGACT?':
                    return '+CGACT: 1,1\r\nOK'
                if command == 'AT+CGCONTRDP=1':
                    if isinstance(self.response, Exception):
                        raise self.response
                    return self.response
                raise AssertionError(command)
        context, = runtime_contexts('+CGCONTRDP: 1,5,"web","10.23.1.2"')
        relay = Mock(running=True, mtu=1400, shared_ipv4=True,
                     pdp_address=ipaddress.IPv4Address('10.23.1.2'),
                     virtual_gateway=ipaddress.IPv4Address('198.18.0.1'))
        at = SharedAT()
        wds = WDS(at)
        wds.sessions[1] = (1, relay, context, ipaddress.IPv4Interface('198.18.0.2/30'))
        self.assertEqual(wds.poll_events(0), [])
        at.response = ('+CGCONTRDP: 1,5,"web","10.23.1.2"\r\n'
                       '+CGCONTRDP: 1,5,"web","10.23.1.2"\r\nOK')
        with self.assertLogs(level='WARNING'):
            self.assertEqual(wds.poll_events(5), [])
        self.assertNotIn(1, wds.disconnected)
        at.response = RuntimeError('temporary AT failure')
        with self.assertLogs(level='WARNING'):
            self.assertEqual(wds.poll_events(10), [])
        self.assertNotIn(1, wds.disconnected)
        at.response = '+CGCONTRDP: 1,5,"web","10.23.1.3"\r\nOK'
        with self.assertLogs(level='WARNING'):
            indication, = wds.poll_events(15)
        self.assertEqual(indication[13:], bytes.fromhex('0102000100'))
        self.assertIn(1, wds.disconnected)
        relay.request_stop.assert_called_once()
        relay.close.assert_not_called()
        self.assertEqual(wds.poll_events(20), [])

    def test_start_uses_explicit_family_without_prior_client_preference(self):
        context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","10.23.1.2"')
        class Relay:
            running = False
            def start(self, mux, family=6):
                self.running = True
                self.family = family
                return context, ipaddress.IPv4Interface('10.23.1.2/30')
            def close(self):
                self.running = False
        relay = Relay()
        wds = WDS(AT(), relay_factory=lambda: relay)
        wds.bindings[1] = 2
        handle = dict(wds.request(1, 0x20, {0x14: b'ims', 0x19: b'\x04'}))[1]
        self.assertEqual(relay.family, 4)
        wds.request(1, 0x21, {1: handle})
        wds.families[1] = 6
        with self.assertRaises(Unsupported):
            wds.request(1, 0x20, {0x14: b'ims', 0x19: b'\x04'})
        with self.assertRaises(Malformed):
            wds.request(1, 0x20, {0x14: b'ims', 0x19: b'\x04\x06'})

    def test_unspecified_family_reports_negotiated_ipv4_and_checks_mux(self):
        context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","10.23.1.2"')
        class Relay:
            running = False
            def start(self, mux, family=None):
                self.family = family
                self.running = True
                return context, ipaddress.IPv4Interface('10.23.1.2/30')
            def close(self):
                self.running = False
        relays = [Relay(), Relay()]
        wds = WDS(AT(), relay_factory=iter(relays).__next__)
        wds.bindings.update({1: 2, 2: 2})
        handle = dict(wds.request(1, 0x20, {0x14: b'ims', 0x19: b'\x08'}))[1]
        self.assertIsNone(relays[0].family)
        with self.assertRaises(Unsupported):
            wds.request(2, 0x20, {0x14: b'ims', 0x19: b'\x08'})
        self.assertFalse(relays[1].running)
        self.assertTrue(relays[0].running)
        wds.request(1, 0x21, {1: handle})

    def test_raw_ip_session_does_not_require_mux_binding(self):
        context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","fe80::1"')
        class Relay:
            running = False
            def start(self, mux, family=None):
                self.mux = mux
                self.running = True
                return context, ipaddress.IPv6Interface('2001:db8::1/64')
            def close(self):
                self.running = False
        with tempfile.TemporaryDirectory() as directory:
            mode = Path(directory) / 'aggregation'
            mode.write_text('0')
            relay = Relay()
            wds = WDS(AT(), WDA(mode, 4), relay_factory=lambda: relay)
            handle = dict(wds.request(1, 0x20, {0x14: b'ims', 0x19: b'\x06'}))[1]
            self.assertIsNone(relay.mux)
            wds.request(1, 0x21, {1: handle})
            mode.write_text('5')
            with self.assertRaises(Unsupported):
                wds.request(1, 0x20, {0x14: b'ims', 0x19: b'\x06'})

    def test_existing_non_ims_profile_is_forwarded_to_relay(self):
        context, = runtime_contexts('+CGCONTRDP: 1,5,"web","fe80::1234"')
        class Relay:
            running = False
            def start(self, mux, cid=None, family=None, apn=None):
                self.options = mux, cid, family, apn
                self.running = True
                return context, ipaddress.IPv6Interface('2001:db8::1234/64')
            def close(self):
                self.running = False
        with tempfile.TemporaryDirectory() as directory:
            mode = Path(directory) / 'aggregation'
            mode.write_text('0')
            relay = Relay()
            wds = WDS(AT(), WDA(mode, 4), relay_factory=lambda: relay)
            handle = dict(wds.request(1, 0x20, {0x31: b'\x01', 0x19: b'\x06'}))[1]
            self.assertEqual(relay.options, (None, 1, None, 'web'))
            wds.request(1, 0x21, {1: handle})
            with self.assertRaises(Unsupported):
                wds.request(1, 0x20, {0x14: b'web', 0x17: b'user'})

    def test_start_forwards_authentication_to_direct_pdp_relay(self):
        context, = runtime_contexts('+CGCONTRDP: 1,5,"web","10.0.0.1"')
        relay = Mock(running=True)
        relay.start.return_value = (context, ipaddress.IPv4Interface('10.0.0.1/24'))
        with tempfile.TemporaryDirectory() as directory:
            mode = Path(directory) / 'aggregation'
            mode.write_text('0')
            wds = WDS(AT(), WDA(mode, 4), relay_factory=lambda: relay, direct_profiles=Mock())
            wds.request(1, 0x20, {0x14: b'web', 0x19: b'\x04', 0x16: b'\x03',
                                  0x17: b'user', 0x18: b'password'})
        relay.start.assert_called_once_with(None, apn='web', family=4,
                                           authentication=(3, 'user', 'password'))

    def test_ims_session_requires_live_relay_and_releases_it(self):
        class ActiveAT(AT):
            def at(self, command):
                if command == 'AT+CGACT?':
                    return '+CGACT: 2,1\r\nOK'
                if command == 'AT+CGCONTRDP=2':
                    return '+CGCONTRDP: 2,6,"ims","fe80::1",,"2001:db8::53",,"2001:db8::3"\r\nOK'
                return super().at(command)

        context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","fe80::1",,,,"2001:db8::2"')
        class Relay:
            running = False
            closed = False
            mtu = 1400
            def start(self, mux, cid=None, family=None):
                self.mux = mux
                self.cid = cid
                self.running = True
                return context, ipaddress.IPv6Interface('2001:db8::1/64')
            def close(self):
                self.closed = True
                self.running = False

        relay = Relay()
        wds = WDS(ActiveAT(), relay_factory=lambda: relay)
        wds.bindings[1] = 2
        wds.families[1] = 6
        started = dict(wds.request(1, 0x20, {0x14: b'ims', 0x19: b'\x06', 0x31: b'\x02'}))
        self.assertEqual(relay.mux, 2)
        self.assertEqual(relay.cid, 2)
        self.assertEqual(started[1], struct.pack('<I', 1))
        values = dict(wds.request(1, 0x2D, {}))
        self.assertEqual(values[0x25], ipaddress.IPv6Address('2001:db8::1').packed + b'\x40')
        self.assertEqual(values[0x26], ipaddress.IPv6Address('fe80::1').packed + b'\x80')
        self.assertEqual(values[0x2B], b'\x06')
        self.assertEqual(values[0x2e], b'\x01' + ipaddress.IPv6Address('2001:db8::3').packed)
        self.assertEqual(dict(wds.request(1, 0x22, {}))[1], b'\x02')
        mask = (1 << 4) | (1 << 8) | (1 << 9) | (1 << 13) | (1 << 15)
        status = dict(wds.request(1, 0x22, {0x10: struct.pack('<I', mask)}))
        self.assertEqual(status, {1: b'\x02', 0x10: b'\x06',
                                  0x12: values[0x25], 0x15: values[0x26],
                                  0x18: values[0x27], 0x1A: values[0x29]})
        with self.assertRaises(Malformed):
            wds.request(1, 0x22, {0x10: b'\x01'})
        with self.assertRaises(Malformed):
            wds.request(1, 0x21, {1: struct.pack('<I', 2)})
        wds.request(1, 0x21, {1: started[1]})
        self.assertTrue(relay.closed)
        self.assertEqual(dict(wds.request(1, 0x22, {}))[1], b'\x01')
        self.assertEqual(dict(wds.request(1, 0x22, {0x10: struct.pack('<I', mask)})), {1: b'\x01'})

    def test_runtime_rejects_changed_or_missing_ims_context(self):
        class RuntimeAT:
            activity = '+CGACT: 2,1\r\nOK'
            runtime = '+CGCONTRDP: 2,6,"ims","fe80::2"\r\nOK'
            def at(self, command):
                return self.activity if command == 'AT+CGACT?' else self.runtime
        class Relay:
            running = True
            mtu = 1400
        at = RuntimeAT()
        wds = WDS(at)
        context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","fe80::1"')
        wds.sessions[1] = (1, Relay(), context, ipaddress.IPv6Interface('2001:db8::1/64'))
        with self.assertRaisesRegex(RuntimeError, 'no longer matches'):
            wds.request(1, 0x2D, {})
        with self.assertRaisesRegex(RuntimeError, 'no longer matches'):
            wds.request(1, 0x22, {0x10: struct.pack('<I', 1 << 8)})
        at.runtime = ('+CGCONTRDP: 2,6,"ims","10.1.2.3"\r\n'
                      '+CGCONTRDP: 2,6,"ims","fe80::1"\r\nOK')
        self.assertEqual(dict(wds.request(1, 0x2D, {}))[0x25], ipaddress.IPv6Address('2001:db8::1').packed + b'\x40')
        at.activity = '+CGACT: 1,1\r\nOK'
        with self.assertRaisesRegex(RuntimeError, 'activity is unknown'):
            wds.request(1, 0x2D, {})
        at.activity = '+CGACT: 2,0\r\nOK'
        with self.assertRaisesRegex(RuntimeError, 'PDP is inactive'):
            wds.request(1, 0x2D, {})

    def test_ims_rejects_conflicting_family_and_missing_transport(self):
        wds = WDS(AT())
        wds.bindings[1] = 2
        with self.assertRaises(Unsupported):
            wds.request(1, 0x20, {0x14: b'ims', 0x19: b'\x06'})
        wds.relay_factory = lambda: self.fail('must not start relay')
        wds.families[1] = 6
        with self.assertRaises(Unsupported):
            wds.request(1, 0x20, {0x14: b'ims', 0x19: b'\x04'})

    def test_vendor_profiles_list_and_use_apn_without_conflating_cid(self):
        record = 'one nz($)web($)($)*99#($)none($)($)cipher($)IPv4v6'
        profiles = parse_vendor_apns({'APN_config6': record, 'ipv6_APN_config6': record})
        context, = runtime_contexts('+CGCONTRDP: 1,5,"web","fe80::1234"')
        class Relay:
            running = False
            def start(self, mux, family=None, apn=None):
                self.options = mux, family, apn
                self.running = True
                return context, ipaddress.IPv6Interface('2001:db8::1234/64')
            def close(self):
                self.running = False
        with tempfile.TemporaryDirectory() as directory:
            mode = Path(directory) / 'aggregation'
            mode.write_text('0')
            relay = Relay()
            wds = WDS(AT(), WDA(mode, 4), lambda: relay, lambda: profiles)
            listing = dict(wds.request(1, 0x2A, {}))[1]
            self.assertEqual(listing[0], 4)
            self.assertIn(bytes((0, 140)), listing)
            self.assertIn(bytes((0, 141)), listing)
            settings = dict(wds.request(1, 0x2B, {1: bytes((0, 140))}))
            self.assertEqual(settings[0x14], b'web')
            self.assertEqual(settings[0x11], b'\x03')
            self.assertEqual(settings[0x1d], b'\x00')
            self.assertNotIn(0x1c, settings)
            handle = dict(wds.request(1, 0x20, {0x31: bytes([140]), 0x19: b'\x06'}))[1]
            self.assertEqual(relay.options, (None, None, 'web'))
            wds.request(1, 0x21, {1: handle})
            with self.assertRaises(Unsupported):
                wds.request(1, 0x20, {0x31: bytes([140]), 0x14: b'other'})

    def test_vendor_profile_authentication_is_not_assumed_for_existing_pdp(self):
        profiles = parse_vendor_apns({'APN_config6':
            'test($)web($)($)*99#($)pap($)alice($)cipher($)IP'})
        with tempfile.TemporaryDirectory() as directory:
            mode = Path(directory) / 'aggregation'
            mode.write_text('0')
            wds = WDS(AT(), WDA(mode, 4), lambda: self.fail('unexpected relay'), lambda: profiles)
            settings = dict(wds.request(1, 0x2B, {1: bytes((0, 140))}))
            self.assertEqual(settings[0x1d], b'\x01')
            self.assertEqual(settings[0x1b], b'alice')
            with self.assertRaises(Unsupported):
                wds.request(1, 0x20, {0x31: bytes([140])})

    def test_experimental_vendor_profile_create_list_and_delete(self):
        record = 'test($)web($)($)*99#($)none($)($)cipher($)IPv4v6'
        profiles = parse_vendor_apns({'APN_config6': record, 'ipv6_APN_config6': record})
        control = Mock()
        control.create.return_value = 6
        wds = WDS(AT(), vendor_profiles=lambda: profiles, vendor_control=control)
        fields = {1: b'\0', 0x10: b'test', 0x11: b'\x03', 0x14: b'web',
                  0x2f: b'\0', 0xdd: b'\0' * 8}
        self.assertEqual(wds.request(1, 0x27, fields), [(1, bytes((0, 140)))])
        control.create.assert_called_once_with('test', 'web', {1, 2}, 'none', '', '', 'IPv4v6')
        listing = dict(wds.request(1, 0x2A, {}))[1]
        self.assertEqual(listing[0], 3)
        self.assertIn(bytes((0, 140)), listing)
        self.assertNotIn(bytes((0, 141)), listing)
        self.assertEqual(wds.request(1, 0x29, {1: bytes((0, 140))}), [])
        control.delete_last.assert_called_once_with(6, 'test')
        with self.assertRaises(Unsupported):
            wds.request(1, 0x29, {1: bytes((0, 141))})
        for tag, value in ((0x1d, b'\x04'), (0x2f, b'\x01'), (0xdd, b'\x01' + b'\0' * 7)):
            with self.assertRaises(Unsupported):
                wds.request(1, 0x27, fields | {tag: value})
        control.create.assert_called_once()

    def test_experimental_vendor_profile_authentication_round_trip(self):
        record = 'test($)web($)($)*99#($)pap($)alice($)cipher($)IPv4v6'
        profiles = parse_vendor_apns({'APN_config6': record, 'ipv6_APN_config6': record})
        control = Mock()
        control.create.return_value = 6
        control.credentials.return_value = 'secret'
        wds = WDS(AT(), vendor_profiles=lambda: profiles, vendor_control=control)
        fields = {1: b'\0', 0x10: b'test', 0x11: b'\x03', 0x14: b'web',
                  0x1b: b'alice', 0x1c: b'secret', 0x1d: b'\x01'}
        profile = dict(wds.request(1, 0x27, fields))[1]
        control.create.assert_called_once_with('test', 'web', {1, 2}, 'pap', 'alice', 'secret', 'IPv4v6')
        settings = dict(wds.request(1, 0x2B, {1: profile}))
        self.assertEqual((settings[0x1b], settings[0x1c], settings[0x1d]),
                         (b'alice', b'secret', b'\x01'))
        wds.request(1, 0x29, {1: profile})
        control.delete_last.assert_called_once_with(6, 'test')

    def test_single_stack_profiles_have_one_identifier_and_can_be_deleted(self):
        for family, pdp, tag in ((4, 'IP', 0), (6, 'IPv6', 2)):
            with self.subTest(family=family):
                active = f'test($)web($)($)*99#($)none($)($)cipher($){pdp}'
                placeholder = 'test($)($)($)($)($)($)cipher($)'
                records = {'APN_config6': active if family == 4 else placeholder,
                           'ipv6_APN_config6': active if family == 6 else placeholder}
                profiles = parse_vendor_apns(records)
                control = Mock()
                control.create.return_value = 6
                wds = WDS(AT(), vendor_profiles=lambda: profiles, vendor_control=control)
                fields = {1: b'\0', 0x10: b'test', 0x11: bytes([tag]), 0x14: b'web'}
                profile = dict(wds.request(1, 0x27, fields))[1]
                self.assertEqual(profile, bytes((0, 140 + (family == 6))))
                self.assertEqual(dict(wds.request(1, 0x2B, {1: profile}))[0x11], bytes([tag]))
                wds.request(1, 0x29, {1: profile})
                control.delete_last.assert_called_once_with(6, 'test')

    def test_modify_vendor_profile_maps_selected_fields(self):
        record = 'test($)web($)($)*99#($)pap($)alice($)cipher($)IPv4v6'
        profiles = parse_vendor_apns({'APN_config6': record, 'ipv6_APN_config6': record})
        control = Mock()
        wds = WDS(AT(), vendor_profiles=lambda: profiles, vendor_control=control)
        self.assertEqual(wds.request(1, 0x28, {1: bytes((0, 140)), 0x14: b'new.apn', 0x1d: b'\x02'}), [])
        control.update.assert_called_once_with(profiles[0], {'apn': 'new.apn', 'authentication': 'chap'})
        with self.assertRaises(Unsupported):
            wds.request(1, 0x28, {1: bytes((0, 140)), 0x11: b'\x02'})
        with self.assertRaises(Unsupported):
            wds.request(1, 0x28, {1: bytes((0, 140)), 0x1f: b'\x01'})

    def test_vendor_default_profile_get_set_and_unqualified_start(self):
        record = 'test($)web($)($)*99#($)none($)($)cipher($)IPv4v6'
        profiles = parse_vendor_apns({'APN_config6': record, 'ipv6_APN_config6': record})
        context, = runtime_contexts('+CGCONTRDP: 1,5,"web","fe80::1234"')
        class Relay:
            running = False
            def start(self, mux, **options):
                self.options = options
                self.running = True
                return context, ipaddress.IPv6Interface('2001:db8::1234/64')
            def close(self):
                self.running = False
        control, relay = Mock(), Relay()
        control.selection.return_value = {'apn_mode': 'manual', 'apn_index': '6', 'APN_configtmp6': record}
        with tempfile.TemporaryDirectory() as directory:
            mode = Path(directory) / 'aggregation'
            mode.write_text('0')
            wds = WDS(AT(), WDA(mode, 4), lambda: relay, lambda: profiles, control)
            self.assertEqual(wds.request(1, 0x49, {1: b'\0\x01'}), [(1, b'\x8c')])
            self.assertEqual(wds.request(1, 0x4a, {1: b'\0\x01\x8c'}), [])
            control.set_default.assert_called_once_with(profiles[0])
            handle = dict(wds.request(1, 0x20, {0x19: b'\x06'}))[1]
            self.assertEqual(relay.options, {'apn': 'web'})
            wds.request(1, 0x21, {1: handle})
            for message, payload in ((0x49, b'\0\0'), (0x4a, b'\0\0\x8c')):
                with self.assertRaises(Unsupported):
                    wds.request(1, message, {1: payload})
            control.selection.return_value['apn_mode'] = 'auto'
            with self.assertRaises(Unsupported):
                wds.request(1, 0x49, {1: b'\0\x01'})

    def test_profile_discovery_and_settings_match_current_pdp_definitions(self):
        wds = WDS(AT())
        listing = decode_response(translate(request(0x2A, [(0x10, b'\0')]), None, wds=wds))[2]
        self.assertEqual(listing[1], b'\x02\x00\x01\x00\x00\x02\x00')
        settings = decode_response(translate(request(0x2B, [(1, b'\0\x02')]), None, wds=wds))[2]
        self.assertEqual(settings[0x14], b'ims')
        self.assertEqual(settings[0x11], b'\x03')

    def test_mutation_and_other_profile_types_remain_unsupported(self):
        wds = WDS(AT())
        for frame in (request(0x28, [(1, b'\0\x02')]), request(0x2A, [(0x10, b'\x01')])):
            self.assertEqual(decode_response(translate(frame, None, wds=wds))[2][2],
                             struct.pack('<HH', 1, 94))

    def test_control_allocates_wds_only_when_available(self):
        self.assertIn(1, Control(wds=WDS(AT())).clients)
        self.assertNotIn(1, Control().clients)

    def test_mux_and_ip_family_are_per_client_and_released(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'aggregation'
            path.write_text('5')
            path.with_name('add_mux').write_text('0x02\n')
            wds = WDS(AT(), WDA(path, 4))
            control = Control(wds=wds)
            for client, family in ((1, 4), (2, 6)):
                control.request(0x22, {1: b'\x01'})
                wds.request(client, 0xA2, {0x10: struct.pack('<II', 2, 4), 0x11: b'\x02'})
                wds.request(client, 0x4D, {1: bytes([family])})
            self.assertEqual(wds.bindings, {1: 2, 2: 2})
            self.assertEqual(wds.families, {1: 4, 2: 6})
            control.request(0x23, {1: b'\x01\x01'})
            self.assertEqual(control.request(0x22, {1: b'\x01'}), [(1, b'\x01\x01')])
            self.assertNotIn(1, wds.bindings)
            self.assertNotIn(1, wds.families)
            self.assertEqual(wds.bindings[2], 2)

    def test_invalid_mux_binding_does_not_succeed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'aggregation'
            path.write_text('5')
            path.with_name('add_mux').write_text('0x02\n')
            wds = WDS(AT(), WDA(path, 4))
            for tlvs in (
                [(0x10, struct.pack('<II', 2, 3)), (0x11, b'\x02')],
                [(0x11, b'\x03')],
                [(0x11, b'\x02'), (0x12, b'\x01')],
            ):
                result = decode_response(translate(request(0xA2, tlvs), None, wds=wds))[2][2]
                self.assertEqual(result, struct.pack('<HH', 1, 94))
            path.write_text('0')
            result = decode_response(translate(request(0xA2, [(0x11, b'\x02')]), None, wds=wds))[2][2]
            self.assertEqual(result, struct.pack('<HH', 1, 94))

    def test_mux_binding_accepts_tethered_client_and_normal_direction(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'aggregation'
            path.write_text('5')
            path.with_name('add_mux').write_text('0x02\n')
            wds = WDS(AT(), WDA(path, 4))
            wds.request(1, 0xA2, {0x10: struct.pack('<II', 2, 4), 0x11: b'\x02',
                                   0x12: b'\x00', 0x13: struct.pack('<I', 1)})
            self.assertEqual(wds.bindings[1], 2)
            for tag, value, error in ((0x12, b'\x01', Unsupported),
                                      (0x12, b'\x00\x00', Malformed),
                                      (0x13, struct.pack('<I', 2), Unsupported),
                                      (0x13, b'\x01', Malformed)):
                with self.subTest(tag=tag, value=value), self.assertRaises(error):
                    wds.request(2, 0xA2, {0x11: b'\x02', tag: value})


if __name__ == '__main__':
    unittest.main()
