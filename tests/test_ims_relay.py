import ipaddress
import io
import subprocess
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from zxic_qmi.ims_relay import IMSRelay, RelayResources, network_in_routes
from zxic_qmi.pdp import runtime_contexts

wait_remote = IMSRelay.wait_remote


def device_output(output, mtu='1400'):
    def run(args, **kwargs):
        return SimpleNamespace(stdout=mtu if args[-1].endswith('/mtu') else output)
    return run


class IMSRelayTests(unittest.TestCase):
    def setUp(self):
        def device(serial, args, timeout):
            return subprocess.run(['adb', '-s', serial, 'shell', *args], check=True,
                                  capture_output=True, text=True, timeout=timeout).stdout
        patcher = patch('zxic_qmi.ims_relay.device_command', side_effect=device)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(IMSRelay, 'wait_remote')
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch('zxic_qmi.ims_relay.tempfile.TemporaryFile')
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_relay_exit_requires_device_cleanup_status(self):
        remote = MagicMock()
        wait_remote(remote, io.BytesIO(b'ZXIC_RELAY_CLEANUP:0\nZXIC_RELAY_STATUS:7\n'))
        remote.wait.assert_called_once_with(timeout=20)
        for output in (b'', b'ZXIC_RELAY_STATUS:0\n',
                       b'ZXIC_RELAY_CLEANUP:1\nZXIC_RELAY_STATUS:0\n', b'ZXIC_RELAY_CLEANUP:0\n'):
            with self.subTest(output=output), self.assertRaisesRegex(RuntimeError, 'cleanup'):
                wait_remote(remote, io.BytesIO(output))

    def test_unconfirmed_cleanup_keeps_resources_and_close_fails(self):
        resources, pool = MagicMock(), MagicMock()
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234,
                         router_pool=pool, resources=resources)
        relay.local = ipaddress.IPv6Interface('2001:db8::1/64')
        relay.remote = MagicMock()
        relay.remote_output = MagicMock()
        relay.udp = MagicMock()
        relay.mux, relay.cid, relay.port = 1, 2, 1234
        relay.stop_event.set()
        IMSRelay.wait_remote.side_effect = RuntimeError('missing status')
        relay._pump()
        resources.release.assert_not_called()
        relay.thread = MagicMock()
        relay.thread.is_alive.return_value = False
        with self.assertRaisesRegex(RuntimeError, 'cleanup is unconfirmed'):
            relay.close()

    def test_missing_heartbeat_attempts_link_repair_before_timeout(self):
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234,
                         router_pool=MagicMock(), resources=MagicMock())
        relay.local = ipaddress.IPv6Interface('2001:db8::1/64')
        relay.remote = MagicMock()
        relay.remote.poll.return_value = None
        relay.remote_output = MagicMock()
        relay.udp = MagicMock()
        relay.mux, relay.cid, relay.port = 1, 2, 1234
        relay.heartbeat = MagicMock()
        relay.heartbeat.last_ack = time.monotonic() - 5
        relay.heartbeat.timeout.return_value = 1
        relay.recover_link = MagicMock(side_effect=relay.stop_event.set)
        relay._pump()
        relay.recover_link.assert_called_once_with()
        relay.heartbeat.timeout.assert_called_once_with()

    def test_missing_host_address_does_not_activate_pdp(self):
        activator = MagicMock()
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234, activator=activator)
        with (patch('zxic_qmi.ims_relay.active_runtime_contexts', return_value=[]),
              patch('zxic_qmi.ims_relay.socket.socket') as sock):
            sock.return_value.__enter__.return_value.bind.side_effect = OSError('address unavailable')
            with self.assertRaisesRegex(RuntimeError, 'host address 192.0.2.1 is unavailable'):
                relay.start(1, family=4, apn='cmnet')
        activator.acquire_data.assert_not_called()

    def test_shared_network_collision_detection_ignores_default_routes(self):
        network = ipaddress.IPv4Network('198.18.0.0/30')
        self.assertFalse(network_in_routes(network, 'default via 192.0.2.1\n192.0.2.0/24 dev eth0'))
        self.assertTrue(network_in_routes(network, 'local 198.18.0.2 dev lo table local'))
        self.assertTrue(network_in_routes(network, '198.18.0.0/24 dev eth0'))

    def test_shared_ipv4_uses_existing_default_pdp_and_virtual_tunnel(self):
        context, = runtime_contexts('+CGCONTRDP: 1,5,"web","10.23.1.2"')
        definition = SimpleNamespace(cid=1)
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234,
                         shared_ipv4='198.18.0.0/30')
        def command(args, **kwargs):
            if args[-1].endswith('/mtu'):
                return SimpleNamespace(stdout='1500')
            if args[-5:] == ['ip', '-o', '-4', 'addr', 'show']:
                return SimpleNamespace(stdout='5: wan1 inet 10.23.1.2/24 scope global wan1\n')
            return SimpleNamespace(stdout='Iface Destination Gateway Flags\nwan1 00000000 00000000 0001\n')
        with (patch('zxic_qmi.ims_relay.active_runtime_contexts', return_value=[(definition, context)]),
              patch('zxic_qmi.ims_relay.subprocess.run', side_effect=command) as run,
              patch('zxic_qmi.ims_relay.subprocess.Popen') as popen,
              patch('zxic_qmi.ims_relay.socket.socket'),
              patch('zxic_qmi.ims_relay.handshake'),
              patch('zxic_qmi.qmap_router.os.open', side_effect=OSError('stop before forwarding'))):
            with self.assertRaisesRegex(OSError, 'stop before forwarding'):
                relay.start(1, cid=1, family=4, apn='web')
        self.assertEqual(str(relay.local), '198.18.0.2/30')
        self.assertEqual(relay.pdp_address, ipaddress.IPv4Address('10.23.1.2'))
        self.assertEqual(relay.interface, 'wan1')
        self.assertTrue(any('deploy-tun-relay.sh' in str(call.args[0][0]) for call in run.call_args_list))
        self.assertIn('198.18.0.2 198.18.0.1 1400', popen.call_args.args[0][-1])

    def test_pump_counts_forwarded_packets_per_session(self):
        pool = MagicMock()
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234, router_pool=pool)
        relay.local = ipaddress.IPv6Interface('2001:db8::1/64')
        relay.remote = MagicMock()
        relay.remote_output = MagicMock()
        relay.udp = MagicMock()
        relay.mux = 2
        relay.cid = 2
        relay.port = relay.resources.reserve(relay.cid, relay.local.ip)
        relay._count(60, 0)
        relay._count(0, 80)
        relay.stop_event.set()
        relay._pump()
        self.assertEqual(relay.statistics, (1, 1, 60, 80))
        pool.remove.assert_called_once_with(2, 6)
        relay.udp.close.assert_called_once()

    def test_dual_stack_pdp_selects_ipv6_runtime(self):
        ipv4, ipv6 = runtime_contexts(
            '+CGCONTRDP: 2,5,"ims","10.0.0.1"\r\n'
            '+CGCONTRDP: 2,5,"ims","fe80::1234",,,,"2001:db8::2"\r\nOK')
        definition = SimpleNamespace(cid=2)
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234)
        proc = '20010db8000000000000000000001234 06 40 00 80 wan2\n'
        with (patch('zxic_qmi.ims_relay.active_runtime_contexts',
                    return_value=[(definition, ipv4), (definition, ipv6)]),
              patch('zxic_qmi.ims_relay.subprocess.run', side_effect=device_output(proc)),
              patch('zxic_qmi.ims_relay.subprocess.Popen'),
              patch('zxic_qmi.ims_relay.socket.socket'),
              patch('zxic_qmi.ims_relay.handshake'),
              patch('zxic_qmi.qmap_router.os.open', side_effect=OSError('stop before forwarding'))):
            with self.assertRaisesRegex(OSError, 'stop before forwarding'):
                relay.start(1)
        self.assertEqual(relay.context, ipv6)
        self.assertEqual(str(relay.local), '2001:db8::1234/64')

    def test_ipv6_data_activation_passes_requested_family(self):
        ipv6, = runtime_contexts('+CGCONTRDP: 3,5,"cmhk","fe80::1234"')
        definition = SimpleNamespace(cid=3)
        activator = MagicMock()
        activator.acquire_data.return_value = [(definition, ipv6)]
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234, activator=activator)
        proc = '20010db8000000000000000000001234 06 40 00 80 wan3\n'
        def command(args, **kwargs):
            if args[-1] == '/proc/net/ipv6_route':
                return SimpleNamespace(stdout='')
            return device_output(proc)(args, **kwargs)
        with (patch('zxic_qmi.ims_relay.active_runtime_contexts', side_effect=[[], [(definition, ipv6)]]),
              patch.object(relay, 'check_host_address'),
              patch('zxic_qmi.ims_relay.subprocess.run', side_effect=command),
              patch.object(relay, 'start_transport', return_value=(ipv6, 'started'))):
            self.assertEqual(relay.start(1, family=6, apn='cmhk'), (ipv6, 'started'))
        activator.acquire_data.assert_called_once_with('cmhk', None, 6)
        self.assertEqual(str(relay.local), '2001:db8::1234/64')

    def test_ipv6_data_without_global_address_attempts_cleanup(self):
        ipv4, ipv6 = runtime_contexts('+CGCONTRDP: 3,5,"cmhk","10.0.0.1"\n'
                                      '+CGCONTRDP: 3,5,"cmhk","fe80::1234"')
        definition = SimpleNamespace(cid=3)
        contexts = [(definition, ipv4), (definition, ipv6)]
        activator = MagicMock()
        activator.acquire_data.return_value = contexts
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234, activator=activator)
        with (patch('zxic_qmi.ims_relay.active_runtime_contexts', return_value=[]),
              patch.object(relay, 'check_host_address'),
              patch('zxic_qmi.ims_relay.subprocess.run', return_value=SimpleNamespace(stdout='')),
              patch('zxic_qmi.ims_relay.time.monotonic', side_effect=[0, 11])):
            with self.assertRaisesRegex(RuntimeError, 'cannot uniquely match'):
                relay.start(1, family=6, apn='cmhk')
        activator.release_reservation_safely.assert_called_once_with(3, contexts)

    def test_data_interface_query_failure_attempts_cleanup(self):
        ipv4, = runtime_contexts('+CGCONTRDP: 3,5,"cmhk","10.0.0.1"')
        contexts = [(SimpleNamespace(cid=3), ipv4)]
        activator = MagicMock()
        activator.acquire_data.return_value = contexts
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234, activator=activator)
        with (patch('zxic_qmi.ims_relay.active_runtime_contexts', return_value=[]),
              patch.object(relay, 'check_host_address'),
              patch('zxic_qmi.ims_relay.subprocess.run', side_effect=OSError('ADB unavailable'))):
            with self.assertRaisesRegex(OSError, 'ADB unavailable'):
                relay.start(1, family=4, apn='cmhk')
        activator.release_reservation_safely.assert_called_once_with(3, contexts)

    def test_direct_ims_interface_query_failure_attempts_cleanup(self):
        ipv4, = runtime_contexts('+CGCONTRDP: 2,5,"ims","10.0.0.1"')
        contexts = [(SimpleNamespace(cid=2), ipv4)]
        activator = MagicMock()
        activator.acquire_ims.return_value = contexts
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234, activator=activator)
        with (patch('zxic_qmi.ims_relay.active_runtime_contexts', return_value=[]),
              patch.object(relay, 'check_host_address'),
              patch('zxic_qmi.ims_relay.subprocess.run', side_effect=OSError('ADB unavailable'))):
            with self.assertRaisesRegex(OSError, 'ADB unavailable'):
                relay.start(1, cid=2, family=4)
        activator.acquire_ims.assert_called_once_with(2, 4)
        activator.release_reservation_safely.assert_called_once_with(2, contexts)

    def test_multiple_active_ims_contexts_remain_ambiguous(self):
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234)
        contexts = [(SimpleNamespace(cid=2), object()), (SimpleNamespace(cid=3), object())]
        with patch('zxic_qmi.ims_relay.active_runtime_contexts', return_value=contexts):
            with self.assertRaisesRegex(RuntimeError, 'one active IMS PDP'):
                relay.start(1)

    def test_relay_limits_mtu_to_device_interface_and_tunnel_capacity(self):
        context, = runtime_contexts('+CGCONTRDP: 2,5,"ims","fe80::1234"')
        definition = SimpleNamespace(cid=2)
        proc = '20010db8000000000000000000001234 06 40 00 80 wan2\n'
        for reported, expected in (('1500', 1400), ('1280', 1280)):
            relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234)
            with (self.subTest(mtu=reported),
                  patch('zxic_qmi.ims_relay.active_runtime_contexts', return_value=[(definition, context)]),
                  patch('zxic_qmi.ims_relay.subprocess.run', side_effect=device_output(proc, reported)),
                  patch('zxic_qmi.ims_relay.subprocess.Popen'),
                  patch('zxic_qmi.ims_relay.socket.socket'),
                  patch('zxic_qmi.ims_relay.handshake'),
                  patch('zxic_qmi.qmap_router.os.open', side_effect=OSError('stop before forwarding'))):
                with self.assertRaisesRegex(OSError, 'stop before forwarding'):
                    relay.start(1)
                self.assertEqual(relay.mtu, expected)
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234)
        with (patch('zxic_qmi.ims_relay.active_runtime_contexts', return_value=[(definition, context)]),
              patch('zxic_qmi.ims_relay.subprocess.run', side_effect=device_output(proc, '1200')),
              patch('zxic_qmi.ims_relay.subprocess.Popen') as popen):
            with self.assertRaisesRegex(RuntimeError, 'MTU is too small'):
                relay.start(1)
            popen.assert_not_called()
        self.assertTrue(relay.start_cleanup_complete)
        self.assertEqual(relay.context, context)
        self.assertEqual(relay.interface, 'wan2')

    def test_resource_reservation_failure_allows_pdp_cleanup(self):
        resources = MagicMock()
        resources.reserve.side_effect = RuntimeError('address in use')
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234, resources=resources)
        relay.cid = 3
        relay.local = ipaddress.IPv4Interface('10.0.0.1/24')
        relay.context = object()
        with self.assertRaisesRegex(RuntimeError, 'address in use'):
            relay.start_transport(1, False)
        self.assertTrue(relay.start_cleanup_complete)

    def test_selected_profile_disambiguates_active_ims_contexts(self):
        context2, context3 = runtime_contexts(
            '+CGCONTRDP: 2,5,"ims","fe80::1234"\r\n'
            '+CGCONTRDP: 3,6,"ims","fe80::5678"\r\nOK')
        contexts = [(SimpleNamespace(cid=2), context2), (SimpleNamespace(cid=3), context3)]
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234)
        proc = ('20010db8000000000000000000001234 06 40 00 80 wan2\n'
                '20010db8000000000000000000005678 07 40 00 80 wan3\n')
        with (patch('zxic_qmi.ims_relay.active_runtime_contexts', return_value=contexts),
              patch('zxic_qmi.ims_relay.subprocess.run', side_effect=device_output(proc)),
              patch('zxic_qmi.ims_relay.subprocess.Popen'),
              patch('zxic_qmi.ims_relay.socket.socket'),
              patch('zxic_qmi.ims_relay.handshake'),
              patch('zxic_qmi.qmap_router.os.open', side_effect=OSError('stop before forwarding'))):
            with self.assertRaisesRegex(OSError, 'stop before forwarding'):
                relay.start(1, cid=3)
        self.assertEqual(relay.cid, 3)
        self.assertEqual(relay.context, context3)
        self.assertEqual(str(relay.local), '2001:db8::5678/64')

    def test_resources_assign_ports_and_prevent_duplicate_pdp_or_address(self):
        resources = RelayResources(46001)
        one = ipaddress.ip_address('2001:db8::1')
        two = ipaddress.ip_address('2001:db8::2')
        self.assertEqual(resources.reserve(2, one), 46001)
        self.assertEqual(resources.reserve(3, two), 46002)
        with self.assertRaises(RuntimeError):
            resources.reserve(2, two)
        with self.assertRaises(RuntimeError):
            resources.reserve(4, one)
        resources.release(2, one, 46001)
        self.assertEqual(resources.reserve(4, one), 46001)

    def test_two_relays_use_separate_device_ports_and_release_resources(self):
        context2, context3 = runtime_contexts(
            '+CGCONTRDP: 2,5,"ims","fe80::1234"\r\n'
            '+CGCONTRDP: 3,6,"ims","fe80::5678"\r\nOK')
        contexts = [(SimpleNamespace(cid=2), context2), (SimpleNamespace(cid=3), context3)]
        proc = ('20010db8000000000000000000001234 06 40 00 80 wan2\n'
                '20010db8000000000000000000005678 07 40 00 80 wan3\n')
        resources, pool = RelayResources(46001), MagicMock()
        relays = [IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 46001,
                           router_pool=pool, resources=resources) for _ in range(2)]
        with (patch('zxic_qmi.ims_relay.active_runtime_contexts', return_value=contexts),
              patch('zxic_qmi.ims_relay.subprocess.run', side_effect=device_output(proc)) as run,
              patch('zxic_qmi.ims_relay.subprocess.Popen') as popen,
              patch('zxic_qmi.ims_relay.socket.socket'),
              patch('zxic_qmi.ims_relay.handshake')):
            popen.return_value.poll.return_value = None
            relays[0].start(2, cid=2)
            relays[1].start(3, cid=3)
            try:
                self.assertEqual([relay.port for relay in relays], [46001, 46002])
                deployments = [call.args[0] for call in run.call_args_list if 'deploy-ims-relay.sh' in str(call.args[0][0])]
                self.assertEqual([args[-1] for args in deployments], ['-46001', '-46002'])
                commands = [call.args[0][-1] for call in popen.call_args_list]
                self.assertIn('/tmp/zxic-ipv6-relay-arm-46001', commands[0])
                self.assertIn('/tmp/zxic-ipv6-relay-arm-46002', commands[1])
                relays[0].close()
                self.assertTrue(relays[1].running)
                self.assertEqual(resources.ports, {46002})
            finally:
                relays[0].close()
                relays[1].close()
        self.assertFalse(resources.ports)

    def test_ipv4_selects_non_default_interface_and_rejects_other_pdp_alias(self):
        context, = runtime_contexts('+CGCONTRDP: 2,5,"ims","10.23.1.2"')
        definition = SimpleNamespace(cid=2)
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234)
        addresses = '16: wan2    inet 10.23.1.2/30 scope global wan2\n'
        routes = 'Iface Destination Gateway Flags RefCnt Use Metric Mask\n'
        def command(args, **kwargs):
            if args[-1].endswith('/mtu'):
                return SimpleNamespace(stdout='1400')
            if args[-5:] == ['ip', '-o', '-4', 'addr', 'show']:
                return SimpleNamespace(stdout=addresses)
            if args[-1] == '/proc/net/route':
                return SimpleNamespace(stdout=routes)
            return SimpleNamespace(stdout='')
        with (patch('zxic_qmi.ims_relay.active_runtime_contexts', return_value=[(definition, context)]),
              patch('zxic_qmi.ims_relay.subprocess.run', side_effect=command),
              patch('zxic_qmi.ims_relay.subprocess.Popen'),
              patch('zxic_qmi.ims_relay.socket.socket'),
              patch('zxic_qmi.ims_relay.handshake'),
              patch('zxic_qmi.qmap_router.os.open', side_effect=OSError('stop before forwarding'))):
            with self.assertRaisesRegex(OSError, 'stop before forwarding'):
                relay.start(2, cid=2, family=4)
        self.assertEqual(str(relay.local), '10.23.1.2/30')
        other, = runtime_contexts('+CGCONTRDP: 3,7,"web","10.23.1.2"')
        with (patch('zxic_qmi.ims_relay.active_runtime_contexts',
                    side_effect=[[(definition, context)], [(definition, context), (SimpleNamespace(cid=3), other)]]),
              patch('zxic_qmi.ims_relay.subprocess.run', side_effect=command)):
            with self.assertRaisesRegex(RuntimeError, 'another active PDP'):
                relay.start(2, cid=2, family=4)

    def test_automatic_family_uses_available_ipv4(self):
        context, = runtime_contexts('+CGCONTRDP: 2,5,"ims","10.23.1.2"')
        definition = SimpleNamespace(cid=2)
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234)
        def command(args, **kwargs):
            if args[-1].endswith('/mtu'):
                return SimpleNamespace(stdout='1280')
            if args[-5:] == ['ip', '-o', '-4', 'addr', 'show']:
                return SimpleNamespace(stdout='16: wan2 inet 10.23.1.2/30 scope global wan2\n')
            return SimpleNamespace(stdout='Iface Destination Gateway Flags\n')
        with (patch('zxic_qmi.ims_relay.active_runtime_contexts', return_value=[(definition, context)]),
              patch('zxic_qmi.ims_relay.subprocess.run', side_effect=command),
              patch('zxic_qmi.ims_relay.subprocess.Popen'),
              patch('zxic_qmi.ims_relay.socket.socket'),
              patch('zxic_qmi.ims_relay.handshake'),
              patch('zxic_qmi.qmap_router.os.open', side_effect=OSError('stop before forwarding'))):
            with self.assertRaisesRegex(OSError, 'stop before forwarding'):
                relay.start(2, cid=2, family=None)
        self.assertEqual(str(relay.local), '10.23.1.2/30')
        self.assertEqual(relay.mtu, 1280)

    def test_automatic_family_does_not_hide_ambiguous_ipv6_addresses(self):
        ipv4, ipv6 = runtime_contexts('+CGCONTRDP: 2,5,"ims","10.23.1.2"\r\n'
                                      '+CGCONTRDP: 2,5,"ims","fe80::1234"')
        definition = SimpleNamespace(cid=2)
        proc = ('20010db8000000000000000000001234 06 40 00 80 wan2\n'
                '20010db9000000000000000000001234 06 40 00 80 wan2\n')
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234)
        with (patch('zxic_qmi.ims_relay.active_runtime_contexts',
                    return_value=[(definition, ipv4), (definition, ipv6)]),
              patch('zxic_qmi.ims_relay.subprocess.run', return_value=SimpleNamespace(stdout=proc)) as run):
            with self.assertRaisesRegex(RuntimeError, 'uniquely match'):
                relay.start(2, cid=2, family=None)
        self.assertEqual(run.call_count, 1)

    def test_non_ims_relay_rejects_default_route_and_shared_address(self):
        context, = runtime_contexts('+CGCONTRDP: 1,5,"web","fe80::1234"')
        definition = SimpleNamespace(cid=1)
        proc = '20010db8000000000000000000001234 06 40 00 80 wan1\n'
        route = ('00000000000000000000000000000000 00 00000000000000000000000000000000 '
                 '00 00000000000000000000000000000000 00000010 00000000 00000000 00000001 wan1\n')
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234)
        def command(args, **kwargs):
            return SimpleNamespace(stdout=route if args[-1] == '/proc/net/ipv6_route' else proc)
        with (patch('zxic_qmi.ims_relay.active_runtime_contexts', return_value=[(definition, context)]),
              patch('zxic_qmi.ims_relay.subprocess.run', side_effect=command),
              patch('zxic_qmi.ims_relay.subprocess.Popen') as popen):
            with self.assertRaisesRegex(RuntimeError, 'default IPv6 route'):
                relay.start(None, cid=1, apn='web')
            popen.assert_not_called()
        other, = runtime_contexts('+CGCONTRDP: 2,6,"ims","fe80::1234"')
        with (patch('zxic_qmi.ims_relay.active_runtime_contexts',
                    side_effect=[[(definition, context)], [(definition, context), (SimpleNamespace(cid=2), other)]]),
              patch('zxic_qmi.ims_relay.subprocess.run', return_value=SimpleNamespace(stdout=proc))):
            with self.assertRaisesRegex(RuntimeError, 'another active PDP'):
                relay.start(None, cid=1, apn='web')

    def test_resources_allow_separate_families_of_one_pdp(self):
        resources = RelayResources(46001)
        ipv4 = ipaddress.ip_address('10.23.1.2')
        ipv6 = ipaddress.ip_address('2001:db8::1')
        self.assertEqual(resources.reserve(2, ipv4), 46001)
        self.assertEqual(resources.reserve(2, ipv6), 46002)
        with self.assertRaises(RuntimeError):
            resources.reserve(2, ipaddress.ip_address('10.23.1.3'))

    def test_data_open_failure_stops_handshaken_device_relay(self):
        address = ipaddress.IPv6Interface('2001:db8::1/64')
        remote = MagicMock()
        udp = MagicMock()
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234)
        with (patch('zxic_qmi.ims_relay.active_runtime_contexts', return_value=[(SimpleNamespace(cid=2),
                    runtime_contexts('+CGCONTRDP: 2,6,"ims","fe80::1"')[0])]),
              patch('zxic_qmi.ims_relay.subprocess.run', side_effect=device_output('entry wan2')),
              patch('zxic_qmi.ims_relay.ipv6_interfaces', return_value=[address]),
              patch('zxic_qmi.ims_relay.subprocess.Popen', return_value=remote),
              patch('zxic_qmi.ims_relay.socket.socket', return_value=udp),
              patch('zxic_qmi.ims_relay.handshake'),
              patch('zxic_qmi.qmap_router.os.open', side_effect=OSError('data unavailable'))):
            with self.assertRaisesRegex(OSError, 'data unavailable'):
                relay.start(1)
        udp.send.assert_called_once_with(b'ZXIC0' + address.ip.packed)
        udp.close.assert_called_once()
        IMSRelay.wait_remote.assert_called_once()
        self.assertTrue(relay.start_cleanup_complete)


if __name__ == '__main__':
    unittest.main()
