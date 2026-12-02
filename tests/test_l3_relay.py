import ipaddress
import os
import socket
import threading
import unittest
from unittest.mock import patch

from zxic_qmi.l3_relay import Heartbeat, RelayChannelError, forward_once, forward_qmap_once, handshake


class L3RelayTest(unittest.TestCase):
    def test_udp_send_error_identifies_affected_channel(self):
        local = ipaddress.ip_address('2001:db8::1')
        remote = ipaddress.ip_address('2001:db8::2')
        data, kernel = socket.socketpair(type=socket.SOCK_DGRAM)
        udp, device = socket.socketpair(type=socket.SOCK_DGRAM)
        for sock in (data, kernel, udp, device):
            self.addCleanup(sock.close)

        class FailedSocket:
            def fileno(self):
                return udp.fileno()
            def send(self, packet):
                raise ConnectionRefusedError('unreachable')

        packet = b'\x60\0\0\0\0\x03\x11\x40' + local.packed + remote.packed + b'abc'
        kernel.send(b'\0\x02' + len(packet).to_bytes(2, 'big') + packet)
        with self.assertRaises(RelayChannelError) as raised:
            forward_qmap_once(data.fileno(), {(2, 6): (FailedSocket(), local, None)}, 1)
        self.assertEqual(raised.exception.key, (2, 6))

    def test_ipv4_forwarding_validates_source_destination_and_length(self):
        local = ipaddress.IPv4Address('192.0.2.1')
        remote = ipaddress.IPv4Address('198.51.100.2')
        data, kernel = socket.socketpair(type=socket.SOCK_DGRAM)
        udp, device = socket.socketpair(type=socket.SOCK_DGRAM)
        for sock in (data, kernel, udp, device):
            self.addCleanup(sock.close)
        device.settimeout(0.05)
        def packet(src, dst):
            return bytes.fromhex('450000170001000040110000') + src.packed + dst.packed + b'abc'
        outgoing, incoming = packet(local, remote), packet(remote, local)
        kernel.send(b'\0\x02' + len(outgoing).to_bytes(2, 'big') + outgoing)
        self.assertEqual(forward_once(data.fileno(), udp, local, 0.1, mux=2), (len(outgoing), 0))
        self.assertEqual(device.recv(1500), outgoing)
        device.send(incoming)
        self.assertEqual(forward_once(data.fileno(), udp, local, 0.1, mux=2), (0, len(incoming)))
        self.assertEqual(kernel.recv(1500), b'\0\x02' + len(incoming).to_bytes(2, 'big') + incoming)
        kernel.send(b'\0\x02' + len(incoming).to_bytes(2, 'big') + incoming)
        self.assertEqual(forward_once(data.fileno(), udp, local, 0.1, mux=2), (0, 0))
        with self.assertRaises(TimeoutError):
            device.recv(1500)
        for invalid in (outgoing[:-1], b'\x44' + outgoing[1:]):
            kernel.send(b'\0\x02' + len(invalid).to_bytes(2, 'big') + invalid)
            self.assertEqual(forward_once(data.fileno(), udp, local, 0.1, mux=2), (0, 0))
            with self.assertRaises(TimeoutError):
                device.recv(1500)

    def test_ipv4_handshake(self):
        address = ipaddress.IPv4Address('192.0.2.1')
        host, device = socket.socketpair(type=socket.SOCK_DGRAM)
        self.addCleanup(host.close)
        self.addCleanup(device.close)
        responder = threading.Thread(target=lambda: device.send(device.recv(100)))
        responder.start()
        handshake(host, address, timeout=1)
        responder.join()

    def test_qmap_frames_only_selected_mux(self):
        local = ipaddress.IPv6Address('2001:db8::1')
        remote = ipaddress.IPv6Address('2001:db8::2')
        data, kernel = socket.socketpair(type=socket.SOCK_DGRAM)
        udp, device = socket.socketpair(type=socket.SOCK_DGRAM)
        self.addCleanup(data.close)
        self.addCleanup(kernel.close)
        self.addCleanup(udp.close)
        self.addCleanup(device.close)
        device.settimeout(0.01)
        outgoing = b'\x60\0\0\0\0\x03\x11\x40' + local.packed + remote.packed + b'abc'
        incoming = b'\x60\0\0\0\0\x03\x11\x40' + remote.packed + local.packed + b'abc'
        frame = lambda mux, packet: bytes((0, mux)) + len(packet).to_bytes(2, 'big') + packet
        kernel.send(frame(1, outgoing))
        self.assertEqual(forward_once(data.fileno(), udp, local, 0.1, mux=2), (0, 0))
        with self.assertRaises(TimeoutError):
            device.recv(1500)
        kernel.send(frame(2, outgoing))
        self.assertEqual(forward_once(data.fileno(), udp, local, 0.1, mux=2), (len(outgoing), 0))
        self.assertEqual(device.recv(1500), outgoing)
        device.send(incoming)
        self.assertEqual(forward_once(data.fileno(), udp, local, 0.1, mux=2), (0, len(incoming)))
        self.assertEqual(kernel.recv(1500), frame(2, incoming))

    def test_multiple_muxes_and_dual_stack_share_data_fd(self):
        data, kernel = socket.socketpair(type=socket.SOCK_DGRAM)
        pairs = [socket.socketpair(type=socket.SOCK_DGRAM) for _ in range(3)]
        for sock in (data, kernel, *(sock for pair in pairs for sock in pair)):
            self.addCleanup(sock.close)
        local4 = ipaddress.ip_address('192.0.2.1')
        remote4 = ipaddress.ip_address('198.51.100.1')
        local6 = ipaddress.ip_address('2001:db8::1')
        remote6 = ipaddress.ip_address('2001:db8::2')
        other6 = ipaddress.ip_address('2001:db8::3')
        channels = {(2, 4): (pairs[0][0], local4, None),
                    (2, 6): (pairs[1][0], local6, None),
                    (3, 6): (pairs[2][0], other6, None)}
        packet4 = bytes.fromhex('450000170001000040110000') + local4.packed + remote4.packed + b'abc'
        packet6 = b'\x60\0\0\0\0\x03\x11\x40' + local6.packed + remote6.packed + b'abc'
        other = b'\x60\0\0\0\0\x03\x11\x40' + other6.packed + remote6.packed + b'abc'
        frame = lambda mux, packet: bytes((0, mux)) + len(packet).to_bytes(2, 'big') + packet
        for key, packet, (_, device) in zip(channels, (packet4, packet6, other), pairs):
            kernel.send(frame(key[0], packet))
            result = forward_qmap_once(data.fileno(), channels, 0.1)
            self.assertEqual(result[key], (len(packet), 0))
            self.assertEqual(device.recv(1500), packet)
        incoming = b'\x60\0\0\0\0\x03\x11\x40' + remote6.packed + other6.packed + b'abc'
        incoming4 = bytes.fromhex('450000170001000040110000') + remote4.packed + local4.packed + b'abc'
        pairs[0][1].send(incoming4)
        pairs[2][1].send(incoming)
        result = forward_qmap_once(data.fileno(), channels, 0.1)
        self.assertEqual(result[(2, 4)], (0, len(incoming4)))
        self.assertEqual(result[(3, 6)], (0, len(incoming)))
        self.assertEqual({kernel.recv(1500), kernel.recv(1500)}, {frame(2, incoming4), frame(3, incoming)})
        kernel.send(frame(3, packet6))
        self.assertEqual(forward_qmap_once(data.fileno(), channels, 0.1)[(3, 6)], (0, 0))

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

    def test_oversized_qmap_frame_does_not_block_following_packets(self):
        local = ipaddress.IPv6Address('2001:db8::1')
        remote = ipaddress.IPv6Address('2001:db8::2')
        data, kernel = socket.socketpair(type=socket.SOCK_DGRAM)
        udp, device = socket.socketpair(type=socket.SOCK_DGRAM)
        for sock in (data, kernel, udp, device):
            self.addCleanup(sock.close)
        large = b'\x60\0\0\0' + (1460).to_bytes(2, 'big') + b'\x11\x40' + local.packed + remote.packed + bytes(1460)
        kernel.send(b'\x00\x02' + len(large).to_bytes(2, 'big') + large)
        real_read = os.read
        def kernel_read(fd, size):
            if size < 1504:
                raise OSError(90, 'Message too long')
            return real_read(fd, size)
        with patch('zxic_qmi.l3_relay.os.read', side_effect=kernel_read):
            self.assertEqual(forward_once(data.fileno(), udp, local, 0.1, mux=2), (0, 0))
        small = b'\x60\0\0\0\0\x03\x11\x40' + local.packed + remote.packed + b'abc'
        kernel.send(b'\x00\x02' + len(small).to_bytes(2, 'big') + small)
        self.assertEqual(forward_once(data.fileno(), udp, local, 0.1, mux=2), (len(small), 0))
        self.assertEqual(device.recv(1500), small)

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
