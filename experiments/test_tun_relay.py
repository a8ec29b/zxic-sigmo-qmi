"""Temporary end-to-end IPv4 probe for the experimental device TUN relay."""
import socket
import struct
import subprocess


def checksum(data):
    if len(data) % 2:
        data += b'\0'
    value = sum(struct.unpack(f'!{len(data) // 2}H', data))
    value = (value & 0xffff) + (value >> 16)
    value = (value & 0xffff) + (value >> 16)
    return (~value) & 0xffff


remote = '''set -e
test ! -e /tmp/zxic-net-tun
mknod /tmp/zxic-net-tun c 10 200
chmod 600 /tmp/zxic-net-tun
trap 'kill "$pid" 2>/dev/null || :; rm -f /tmp/zxic-net-tun /tmp/zxic-tun-relay-arm' EXIT
/tmp/zxic-tun-relay-arm zxicprobe 192.168.0.1 46999 192.168.0.100 c6120002 &
pid=$!
sleep 1
ip link set zxicprobe up
ip addr add 198.18.0.1 peer 198.18.0.2 dev zxicprobe
echo ZXIC_READY
wait "$pid"
'''
subprocess.run(['adb', '-s', '1234567890ABCDEF', 'push', '/tmp/zxic-tun-relay-arm',
                '/tmp/zxic-tun-relay-arm'], check=True, stdout=subprocess.DEVNULL)
proc = subprocess.Popen(['adb', '-s', '1234567890ABCDEF', 'shell', remote],
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
try:
    line = proc.stdout.readline().strip()
    if line != 'ZXIC_READY':
        raise RuntimeError(f'device setup failed: {line}')
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(('192.168.0.100', 0))
        sock.settimeout(5)
        peer = ('192.168.0.1', 46999)
        address = socket.inet_aton('198.18.0.2')
        handshake = b'ZXIC1' + address
        sock.sendto(handshake, peer)
        response, _ = sock.recvfrom(2048)
        if response != handshake:
            raise RuntimeError('unexpected handshake')
        payload = b'zxic-tun-probe'
        icmp = struct.pack('!BBHHH', 8, 0, 0, 0x7149, 1) + payload
        icmp = icmp[:2] + struct.pack('!H', checksum(icmp)) + icmp[4:]
        target = socket.inet_aton('1.1.1.1')
        ip = struct.pack('!BBHHHBBH4s4s', 0x45, 0, 20 + len(icmp), 42, 0, 64, 1, 0, address, target)
        ip = ip[:10] + struct.pack('!H', checksum(ip)) + ip[12:]
        sock.sendto(ip + icmp, peer)
        packet, _ = sock.recvfrom(2048)
        if packet[12:20] != target + address or packet[20:22] != b'\0\0' or packet[24:28] != b'\x71\x49\0\x01':
            raise RuntimeError('unexpected IPv4 echo response')
        print('IPv4 echo reply returned through device TUN and NAT')
        sock.sendto(b'ZXIC0' + address, peer)
    proc.wait(timeout=5)
    if proc.returncode:
        raise RuntimeError(f'device relay exited with {proc.returncode}')
finally:
    if proc.poll() is None:
        proc.terminate()
        proc.wait(timeout=5)
