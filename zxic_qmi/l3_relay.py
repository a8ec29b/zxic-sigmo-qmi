"""Relay an experimental raw-IP bridge to the device's IPv6 UDP tunnel."""
import argparse
import ipaddress
import os
import select
import socket


def matches_ipv6(packet, address, outgoing):
    if len(packet) < 40 or len(packet) > 1400 or packet[0] >> 4 != 6:
        return False
    if len(packet) != 40 + int.from_bytes(packet[4:6], 'big'):
        return False
    offset = 8 if outgoing else 24
    return packet[offset:offset + 16] == address.packed


def forward_once(data_fd, udp, address, timeout=None):
    readable, _, _ = select.select([data_fd, udp], [], [], timeout)
    if data_fd in readable:
        packet = os.read(data_fd, 1500)
        if matches_ipv6(packet, address, True):
            udp.send(packet)
    if udp in readable:
        packet = udp.recv(1500)
        if matches_ipv6(packet, address, False):
            os.write(data_fd, packet)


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
        data = os.open(args.data, os.O_RDWR)
        try:
            while True:
                forward_once(data, udp, args.source)
        finally:
            os.close(data)


if __name__ == '__main__':
    main()
