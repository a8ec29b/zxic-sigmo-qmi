import ipaddress
import os
import socket
import threading
import unittest
from unittest.mock import patch

from zxic_qmi.qmap_router import QmapRouter, QmapRouterPool


class QmapRouterTest(unittest.TestCase):
    def test_shared_data_fd_and_independent_channel_removal(self):
        data, kernel = socket.socketpair(type=socket.SOCK_DGRAM)
        first, device1 = socket.socketpair(type=socket.SOCK_DGRAM)
        second, device2 = socket.socketpair(type=socket.SOCK_DGRAM)
        for sock in (data, kernel, first, device1, second, device2):
            self.addCleanup(sock.close)
            sock.settimeout(1)
        router = QmapRouter(data.fileno())
        self.addCleanup(router.close)
        local1 = ipaddress.ip_address('2001:db8::1')
        local2 = ipaddress.ip_address('2001:db8::2')
        remote = ipaddress.ip_address('2001:db8::3')
        traffic = []
        received = threading.Event()
        def count(mux, sent, received_bytes):
            traffic.append((mux, sent, received_bytes))
            received.set()
        def error(exc):
            self.fail(str(exc))
        router.add(2, local1, first, None, lambda s, r: count(2, s, r), error)
        router.add(3, local2, second, None, lambda s, r: count(3, s, r), error)
        packet1 = b'\x60\0\0\0\0\x03\x11\x40' + local1.packed + remote.packed + b'abc'
        packet2 = b'\x60\0\0\0\0\x03\x11\x40' + local2.packed + remote.packed + b'abc'
        frame = lambda mux, packet: bytes((0, mux)) + len(packet).to_bytes(2, 'big') + packet
        kernel.send(frame(2, packet1))
        self.assertEqual(device1.recv(1500), packet1)
        self.assertTrue(received.wait(1))
        self.assertIn((2, len(packet1), 0), traffic)
        router.remove(2, 6)
        first.close()
        kernel.send(frame(3, packet2))
        self.assertEqual(device2.recv(1500), packet2)
        incoming = b'\x60\0\0\0\0\x03\x11\x40' + remote.packed + local2.packed + b'abc'
        device2.send(incoming)
        self.assertEqual(kernel.recv(1500), frame(3, incoming))
        with self.assertRaises(ValueError):
            router.add(3, local2, second, None, lambda *_: None, error)


    def test_raw_ip_dual_stack_shares_data_device(self):
        data, kernel = socket.socketpair(type=socket.SOCK_DGRAM)
        first, device1 = socket.socketpair(type=socket.SOCK_DGRAM)
        second, device2 = socket.socketpair(type=socket.SOCK_DGRAM)
        for sock in (data, kernel, first, device1, second, device2):
            self.addCleanup(sock.close)
            sock.settimeout(1)
        router = QmapRouter(data.fileno())
        self.addCleanup(router.close)
        local4, remote4 = map(ipaddress.ip_address, ('192.0.2.1', '198.51.100.1'))
        local6, remote6 = map(ipaddress.ip_address, ('2001:db8::1', '2001:db8::2'))
        router.add(None, local4, first, None, lambda *_: None, lambda *_: None)
        router.add(None, local6, second, None, lambda *_: None, lambda *_: None)
        with self.assertRaises(ValueError):
            router.add(3, local6, second, None, lambda *_: None, lambda *_: None)
        v4 = bytes.fromhex('450000170001000040110000') + local4.packed + remote4.packed + b'abc'
        v6 = b'\x60\0\0\0\0\x03\x11\x40' + local6.packed + remote6.packed + b'abc'
        kernel.send(v4)
        self.assertEqual(device1.recv(1500), v4)
        kernel.send(v6)
        self.assertEqual(device2.recv(1500), v6)
        incoming4 = bytes.fromhex('450000170001000040110000') + remote4.packed + local4.packed + b'abc'
        incoming6 = b'\x60\0\0\0\0\x03\x11\x40' + remote6.packed + local6.packed + b'abc'
        device1.send(incoming4)
        device2.send(incoming6)
        self.assertEqual({kernel.recv(1500), kernel.recv(1500)}, {incoming4, incoming6})
        router.remove(None, 4)
        first.close()
        kernel.send(v6)
        self.assertEqual(device2.recv(1500), v6)

    def test_pool_opens_once_and_closes_after_last_session(self):
        data, kernel = socket.socketpair(type=socket.SOCK_DGRAM)
        one, dev1 = socket.socketpair(type=socket.SOCK_DGRAM)
        two, dev2 = socket.socketpair(type=socket.SOCK_DGRAM)
        for sock in (data, kernel, one, dev1, two, dev2):
            self.addCleanup(sock.close)
            sock.settimeout(1)
        pool = QmapRouterPool('/test/data')
        addr1 = ipaddress.ip_address('2001:db8::1')
        addr2 = ipaddress.ip_address('2001:db8::2')
        remote = ipaddress.ip_address('2001:db8::3')
        with patch('zxic_qmi.qmap_router.os.open', return_value=os.dup(data.fileno())) as opened:
            try:
                pool.add(2, addr1, one, None, lambda *_: None, lambda *_: None)
                pool.add(3, addr2, two, None, lambda *_: None, lambda *_: None)
                opened.assert_called_once_with('/test/data', os.O_RDWR)
                fd = pool.fd
                pool.remove(2, 6)
                packet = b'\x60\0\0\0\0\x03\x11\x40' + addr2.packed + remote.packed + b'abc'
                kernel.send(b'\0\x03' + len(packet).to_bytes(2, 'big') + packet)
                self.assertEqual(dev2.recv(1500), packet)
                os.fstat(fd)
                pool.remove(3, 6)
                with self.assertRaises(OSError):
                    os.fstat(fd)
            finally:
                pool.remove(2, 6)
                pool.remove(3, 6)


if __name__ == '__main__':
    unittest.main()
