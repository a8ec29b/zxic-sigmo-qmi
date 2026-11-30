"""Relay an experimental raw-IP bridge to the device over a UDP tunnel."""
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


def matches_ip(packet, address, outgoing):
    if address.version == 6:
        return matches_ipv6(packet, address, outgoing)
    if len(packet) < 20 or len(packet) > 1400 or packet[0] >> 4 != 4:
        return False
    header_length = (packet[0] & 15) * 4
    if header_length < 20 or header_length > len(packet) or int.from_bytes(packet[2:4], 'big') != len(packet):
        return False
    offset = 12 if outgoing else 16
    return packet[offset:offset + 4] == address.packed


def forward_once(data_fd, udp, address, timeout=None, on_ack=None, mux=None):
    sent = received = 0
    readable, _, _ = select.select([data_fd, udp], [], [], timeout)
    if data_fd in readable:
        packet = os.read(data_fd, 1504)
        if mux is not None:
            if (len(packet) < 4 or packet[0] & 0xc0 or packet[1] != mux or
                    int.from_bytes(packet[2:4], 'big') != len(packet) - 4 or
                    packet[0] & 0x3f > len(packet) - 4):
                packet = b''
            else:
                padding = packet[0] & 0x3f
                packet = packet[4:len(packet) - padding if padding else None]
        if matches_ip(packet, address, True):
            udp.send(packet)
            sent = len(packet)
    if udp in readable:
        packet = udp.recv(1500)
        if on_ack and packet == b'ZXIC1' + address.packed:
            on_ack()
        elif matches_ip(packet, address, False):
            received = len(packet)
            if mux is not None:
                packet = bytes((0, mux)) + len(packet).to_bytes(2, 'big') + packet
            os.write(data_fd, packet)
    return sent, received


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
    raise TimeoutError('device IP relay did not acknowledge')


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
            raise TimeoutError('device IP relay stopped responding')
        if now >= self.next_ping:
            self.udp.send(self.token)
            self.next_ping = now + 3
        return min(self.next_ping - now, self.last_ack + 12 - now)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=ipaddress.ip_address)
    parser.add_argument('--bind', required=True, help='local ECM IPv4 address')
    parser.add_argument('--bind-port', type=int, default=0)
    parser.add_argument('--peer', required=True, help='device ECM IPv4 address')
    parser.add_argument('--peer-port', required=True, type=int)
    parser.add_argument('--data', default='/dev/zxic-ip-bridge')
    parser.add_argument('--mux', type=int, help='QMAP mux ID for this IMS relay')
    args = parser.parse_args()
    if args.mux is not None and not 1 <= args.mux <= 254:
        parser.error('mux must be between 1 and 254')
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.bind((args.bind, args.bind_port))
        udp.connect((args.peer, args.peer_port))
        handshake(udp, args.source)
        data = os.open(args.data, os.O_RDWR)
        try:
            heartbeat = Heartbeat(udp, args.source)
            while True:
                forward_once(data, udp, args.source, heartbeat.timeout(), heartbeat.ack, args.mux)
        finally:
            os.close(data)


if __name__ == '__main__':
    main()
