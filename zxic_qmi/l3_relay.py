"""Relay an experimental raw-IP bridge to the device over a UDP tunnel."""
import argparse
import ipaddress
import os
import select
import socket
import time


class RelayChannelError(OSError):
    def __init__(self, key, error):
        super().__init__(str(error))
        self.key = key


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


def forward_qmap_once(data_fd, channels, timeout=None):
    """Forward one round; mux None selects raw-IP rather than QMAP."""
    counts = {key: (0, 0) for key in channels}
    sockets = {entry[0]: key for key, entry in channels.items()}
    readable, _, _ = select.select([data_fd, *sockets], [], [], timeout)
    if data_fd in readable:
        frame = os.read(data_fd, 1504)
        if any(key[0] is None for key in channels):
            packet = frame
            mux = None
        elif (len(frame) >= 4 and not frame[0] & 0xc0 and
              int.from_bytes(frame[2:4], 'big') == len(frame) - 4 and
              (frame[0] & 0x3f) <= len(frame) - 4):
            padding = frame[0] & 0x3f
            packet = frame[4:len(frame) - padding if padding else None]
            mux = frame[1]
        else:
            packet = b''
            mux = None
        if packet:
            key = mux, packet[0] >> 4
            if key in channels:
                udp, address, _ack = channels[key]
                if matches_ip(packet, address, True):
                    try:
                        udp.send(packet)
                    except OSError as error:
                        raise RelayChannelError(key, error) from error
                    counts[key] = (len(packet), 0)
    for udp in readable:
        if udp == data_fd:
            continue
        key = sockets[udp]
        _udp, address, on_ack = channels[key]
        try:
            packet = udp.recv(1500)
        except OSError as error:
            raise RelayChannelError(key, error) from error
        if on_ack and packet == b'ZXIC1' + address.packed:
            on_ack()
        elif matches_ip(packet, address, False):
            frame = packet if key[0] is None else bytes((0, key[0])) + len(packet).to_bytes(2, 'big') + packet
            os.write(data_fd, frame)
            counts[key] = (counts[key][0], len(packet))
    return counts


def forward_once(data_fd, udp, address, timeout=None, on_ack=None, mux=None):
    if mux is not None:
        key = mux, address.version
        return forward_qmap_once(data_fd, {key: (udp, address, on_ack)}, timeout)[key]
    sent = received = 0
    readable, _, _ = select.select([data_fd, udp], [], [], timeout)
    if data_fd in readable:
        packet = os.read(data_fd, 1504)
        if matches_ip(packet, address, True):
            udp.send(packet)
            sent = len(packet)
    if udp in readable:
        packet = udp.recv(1500)
        if on_ack and packet == b'ZXIC1' + address.packed:
            on_ack()
        elif matches_ip(packet, address, False):
            received = len(packet)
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
