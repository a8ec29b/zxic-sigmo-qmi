import ipaddress
import socket
import unittest

from zxic_qmi.l3_relay import forward_once


class L3RelayTest(unittest.TestCase):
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
