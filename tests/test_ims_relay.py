import ipaddress
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from zxic_qmi.ims_relay import IMSRelay
from zxic_qmi.pdp import runtime_contexts


class IMSRelayTests(unittest.TestCase):
    def test_pump_counts_forwarded_packets_per_session(self):
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234)
        relay.local = ipaddress.IPv6Interface('2001:db8::1/64')
        relay.remote = MagicMock()
        relay.remote.poll.return_value = None
        relay.udp = MagicMock()
        relay.fd, relay.mux = 10, 2
        traffic = iter(((60, 0), (0, 80), (0, 0)))

        def forward(*_args):
            result = next(traffic)
            if result == (0, 0):
                relay.stop_event.set()
            return result

        with patch('zxic_qmi.ims_relay.forward_once', side_effect=forward), \
                patch('zxic_qmi.ims_relay.os.close'):
            relay._pump()
        self.assertEqual(relay.statistics, (1, 1, 60, 80))

    def test_dual_stack_pdp_selects_ipv6_runtime(self):
        ipv4, ipv6 = runtime_contexts(
            '+CGCONTRDP: 2,5,"ims","10.0.0.1"\r\n'
            '+CGCONTRDP: 2,5,"ims","fe80::1234",,,,"2001:db8::2"\r\nOK')
        definition = SimpleNamespace(cid=2)
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234)
        proc = '20010db8000000000000000000001234 06 40 00 80 wan2\n'
        with (patch('zxic_qmi.ims_relay.active_runtime_contexts',
                    return_value=[(definition, ipv4), (definition, ipv6)]),
              patch('zxic_qmi.ims_relay.subprocess.run', return_value=SimpleNamespace(stdout=proc)),
              patch('zxic_qmi.ims_relay.subprocess.Popen'),
              patch('zxic_qmi.ims_relay.socket.socket'),
              patch('zxic_qmi.ims_relay.handshake'),
              patch('zxic_qmi.ims_relay.os.open', side_effect=OSError('stop before forwarding'))):
            with self.assertRaisesRegex(OSError, 'stop before forwarding'):
                relay.start(1)
        self.assertEqual(relay.context, ipv6)
        self.assertEqual(str(relay.local), '2001:db8::1234/64')

    def test_multiple_active_ims_contexts_remain_ambiguous(self):
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234)
        contexts = [(SimpleNamespace(cid=2), object()), (SimpleNamespace(cid=3), object())]
        with patch('zxic_qmi.ims_relay.active_runtime_contexts', return_value=contexts):
            with self.assertRaisesRegex(RuntimeError, 'one active IMS PDP'):
                relay.start(1)

    def test_selected_profile_disambiguates_active_ims_contexts(self):
        context2, context3 = runtime_contexts(
            '+CGCONTRDP: 2,5,"ims","fe80::1234"\r\n'
            '+CGCONTRDP: 3,6,"ims","fe80::5678"\r\nOK')
        contexts = [(SimpleNamespace(cid=2), context2), (SimpleNamespace(cid=3), context3)]
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234)
        proc = ('20010db8000000000000000000001234 06 40 00 80 wan2\n'
                '20010db8000000000000000000005678 07 40 00 80 wan3\n')
        with (patch('zxic_qmi.ims_relay.active_runtime_contexts', return_value=contexts),
              patch('zxic_qmi.ims_relay.subprocess.run', return_value=SimpleNamespace(stdout=proc)),
              patch('zxic_qmi.ims_relay.subprocess.Popen'),
              patch('zxic_qmi.ims_relay.socket.socket'),
              patch('zxic_qmi.ims_relay.handshake'),
              patch('zxic_qmi.ims_relay.os.open', side_effect=OSError('stop before forwarding'))):
            with self.assertRaisesRegex(OSError, 'stop before forwarding'):
                relay.start(1, cid=3)
        self.assertEqual(relay.cid, 3)
        self.assertEqual(relay.context, context3)
        self.assertEqual(str(relay.local), '2001:db8::5678/64')

    def test_data_open_failure_stops_handshaken_device_relay(self):
        address = ipaddress.IPv6Interface('2001:db8::1/64')
        remote = MagicMock()
        udp = MagicMock()
        relay = IMSRelay(MagicMock(), 'serial', '192.0.2.1', '192.0.2.2', 1234)
        with (patch('zxic_qmi.ims_relay.active_runtime_contexts', return_value=[(SimpleNamespace(cid=2), object())]),
              patch('zxic_qmi.ims_relay.subprocess.run', return_value=SimpleNamespace(stdout='entry wan2')),
              patch('zxic_qmi.ims_relay.ipv6_interface', return_value=address),
              patch('zxic_qmi.ims_relay.subprocess.Popen', return_value=remote),
              patch('zxic_qmi.ims_relay.socket.socket', return_value=udp),
              patch('zxic_qmi.ims_relay.handshake'),
              patch('zxic_qmi.ims_relay.os.open', side_effect=OSError('data unavailable'))):
            with self.assertRaisesRegex(OSError, 'data unavailable'):
                relay.start(1)
        udp.send.assert_called_once_with(b'ZXIC0' + address.ip.packed)
        udp.close.assert_called_once()
        remote.wait.assert_called_once_with(timeout=5)


if __name__ == '__main__':
    unittest.main()
