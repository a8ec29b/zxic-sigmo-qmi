import ipaddress
import socket
import threading
import unittest

from zxic_qmi.l3_relay import Heartbeat, forward_once, handshake


class L3RelayTest(unittest.TestCase):
    def test_handshake_retries_while_listener_starts(self):
        address = ipaddress.IPv6Address('2001:db8::1')
        host, device = socket.socketpair(type=socket.SOCK_DGRAM)
        self.addCleanup(host.close)
        self.addCleanup(device.close)

        class StartingSocket:
            def __init__(self):
                self.first = True
            def fileno(self):
                return host.fileno()
            def send(self, packet):
                if self.first:
                    self.first = False
                    raise ConnectionRefusedError()
                return host.send(packet)
            def recv(self, size):
                return host.recv(size)

        responder = threading.Thread(target=lambda: device.send(device.recv(100)))
        responder.start()
        handshake(StartingSocket(), address, timeout=3)
        responder.join()

    def test_handshake_requires_echo_from_device(self):
        address = ipaddress.IPv6Address('2001:db8::1')
        host, device = socket.socketpair(type=socket.SOCK_DGRAM)
        self.addCleanup(host.close)
        self.addCleanup(device.close)
        responder = threading.Thread(target=lambda: device.send(device.recv(100)))
        responder.start()
        handshake(host, address, timeout=1)
        responder.join()

    def test_heartbeat_probes_and_expires_without_ack(self):
        address = ipaddress.IPv6Address('2001:db8::1')

        class UDP:
            def __init__(self):
                self.sent = []
            def send(self, data):
                self.sent.append(data)

        now = [0]
        udp = UDP()
        heartbeat = Heartbeat(udp, address, lambda: now[0])
        self.assertEqual(heartbeat.timeout(), 3)
        now[0] = 3
        self.assertEqual(heartbeat.timeout(), 3)
        self.assertEqual(udp.sent, [b'ZXIC1' + address.packed])
        now[0] = 11
        heartbeat.ack()
        now[0] = 23
        with self.assertRaises(TimeoutError):
            heartbeat.timeout()

    def test_ipv6_forwarding_and_address_filtering(self):
        local = ipaddress.IPv6Address('2001:db8::1')
        remote = ipaddress.IPv6Address('2001:db8::2')
        data, kernel = socket.socketpair(type=socket.SOCK_DGRAM)
        udp, device = socket.socketpair(type=socket.SOCK_DGRAM)
        self.addCleanup(data.close)
        self.addCleanup(kernel.close)
        self.addCleanup(udp.close)
        self.addCleanup(device.close)
        device.settimeout(0.01)
        kernel.settimeout(0.01)

        def packet(src, dst):
            return b'\x60\0\0\0\0\x03\x11\x40' + src.packed + dst.packed + b'abc'

        outbound = packet(local, remote)
        kernel.send(outbound)
        forward_once(data.fileno(), udp, local, 0.1)
        self.assertEqual(device.recv(1500), outbound)
        inbound = packet(remote, local)
        device.send(inbound)
        forward_once(data.fileno(), udp, local, 0.1)
        self.assertEqual(kernel.recv(1500), inbound)
        kernel.send(packet(remote, local))
        forward_once(data.fileno(), udp, local, 0.1)
        with self.assertRaises(TimeoutError):
            device.recv(1500)
        device.send(inbound[:-1])
        forward_once(data.fileno(), udp, local, 0.1)
        with self.assertRaises(TimeoutError):
            kernel.recv(1500)


if __name__ == '__main__':
    unittest.main()
