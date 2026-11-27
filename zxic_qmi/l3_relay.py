"""Relay an experimental raw-IP bridge to the device's IPv6 UDP tunnel."""
import argparse
import ipaddress
import os
import select
import socket
import time


def matches_ipv6(packet, address, outgoing):
    if len(packet) < 40 or len(packet) > 1400 or packet[0] >> 4 != 6:
        return False
    if len(packet) != 40 + int.from_bytes(packet[4:6], 'big'):
        return False
    offset = 8 if outgoing else 24
    return packet[offset:offset + 16] == address.packed


def forward_once(data_fd, udp, address, timeout=None, on_ack=None):
    readable, _, _ = select.select([data_fd, udp], [], [], timeout)
    if data_fd in readable:
        packet = os.read(data_fd, 1500)
        if matches_ipv6(packet, address, True):
            udp.send(packet)
    if udp in readable:
        packet = udp.recv(1500)
        if on_ack and packet == b'ZXIC1' + address.packed:
            on_ack()
        elif matches_ipv6(packet, address, False):
            os.write(data_fd, packet)


def handshake(udp, address, timeout=5):
    token = b'ZXIC1' + address.packed
    now = time.monotonic()
    deadline = now + timeout
    next_ping = now
    while (remaining := deadline - time.monotonic()) > 0:
        now = time.monotonic()
        if now >= next_ping:
            try:
                udp.send(token)
            except ConnectionRefusedError:
                pass  # The device listener may still be starting.
            next_ping = now + 1
        if not select.select([udp], [], [], min(remaining, max(0, next_ping - now)))[0]:
            continue
        try:
            if udp.recv(1500) == token:
                return
        except ConnectionRefusedError:
            pass
    raise TimeoutError('device IPv6 relay did not acknowledge')


class Heartbeat:
    def __init__(self, udp, address, clock=time.monotonic):
        self.udp, self.token, self.clock = udp, b'ZXIC1' + address.packed, clock
        self.last_ack = clock()
        self.next_ping = self.last_ack + 3

    def ack(self):
        self.last_ack = self.clock()

    def timeout(self):
        now = self.clock()
        if now - self.last_ack >= 12:
            raise TimeoutError('device IPv6 relay stopped responding')
        if now >= self.next_ping:
            self.udp.send(self.token)
            self.next_ping = now + 3
        return min(self.next_ping - now, self.last_ack + 12 - now)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=ipaddress.IPv6Address)
    parser.add_argument('--bind', required=True, help='local ECM IPv4 address')
    parser.add_argument('--bind-port', type=int, default=0)
    parser.add_argument('--peer', required=True, help='device ECM IPv4 address')
    parser.add_argument('--peer-port', required=True, type=int)
    parser.add_argument('--data', default='/dev/zxic-ip-bridge')
    args = parser.parse_args()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.bind((args.bind, args.bind_port))
        udp.connect((args.peer, args.peer_port))
        handshake(udp, args.source)
        data = os.open(args.data, os.O_RDWR)
        try:
            heartbeat = Heartbeat(udp, args.source)
            while True:
                forward_once(data, udp, args.source, heartbeat.timeout(), heartbeat.ack)
        finally:
            os.close(data)


if __name__ == '__main__':
    main()
