"""Extract an IPv6 SLAAC prefix from an Ethernet router advertisement."""
import ipaddress
import struct


def slaac_prefix(frame):
    if len(frame) < 70 or frame[12:14] != b'\x86\xdd':
        return None
    packet = frame[14:]
    length = int.from_bytes(packet[4:6], 'big')
    if packet[0] >> 4 != 6 or packet[6:8] != b'\x3a\xff' or len(packet) < 40 + length:
        return None
    source = ipaddress.IPv6Address(packet[8:24])
    if not source.is_link_local:
        return None
    body = packet[40:40 + length]
    if len(body) < 16 or body[:2] != b'\x86\x00':
        return None
    pseudo = packet[8:40] + struct.pack('!I3xB', length, 58) + body
    if len(pseudo) % 2:
        pseudo += b'\0'
    total = sum(struct.unpack(f'!{len(pseudo) // 2}H', pseudo))
    while total >> 16:
        total = (total & 0xffff) + (total >> 16)
    if total != 0xffff:
        return None
    prefixes = set()
    options = body[16:]
    while options:
        if len(options) < 2 or options[1] == 0 or len(options) < options[1] * 8:
            return None
        size = options[1] * 8
        option = options[:size]
        if (option[0] == 3 and size == 32 and option[2] == 64 and
                option[3] & 0x40 and int.from_bytes(option[4:8], 'big')):
            prefix = ipaddress.IPv6Network((ipaddress.IPv6Address(option[16:32]), 64), strict=False)
            if prefix.network_address.is_global:
                prefixes.add(prefix)
        options = options[size:]
    return prefixes.pop() if len(prefixes) == 1 else None


def address_from_prefix(prefix, identifier):
    """Combine an advertised /64 with the IPv6 identifier returned by the modem."""
    if prefix.prefixlen != 64 or not prefix.network_address.is_global or not identifier.is_link_local:
        raise ValueError('expected a global /64 prefix and link-local IPv6 identifier')
    address = ipaddress.IPv6Address(int(prefix.network_address) | (int(identifier) & ((1 << 64) - 1)))
    return ipaddress.IPv6Interface(f'{address}/126')


def discover_prefix(serial, interface, identifier):
    """Send solicitations on an already configured link and validate returned frames."""
    from pathlib import Path
    import re
    import subprocess

    if not re.fullmatch(r'wan[1-9][0-9]*', interface) or not identifier.is_link_local:
        raise ValueError('expected a mapped WAN and link-local IPv6 identifier')
    suffix = '-' + interface
    remote = '/tmp/zxic-ipv6-ra-probe' + suffix
    adb = ['adb', '-s', serial]
    deploy = Path(__file__).resolve().parent.parent / 'scripts' / 'deploy-ipv6-ra-probe.sh'
    try:
        subprocess.run([str(deploy), serial, suffix], check=True, timeout=30, stdout=subprocess.DEVNULL)
        result = subprocess.run(adb + ['shell', remote, interface, identifier.packed.hex()], check=True,
                                capture_output=True, text=True, timeout=15)
        prefixes = {prefix for line in result.stdout.splitlines()
                    if (prefix := slaac_prefix(bytes.fromhex(line))) is not None}
        if len(prefixes) != 1:
            raise RuntimeError('cannot identify a unique IPv6 router advertisement prefix')
        return prefixes.pop()
    finally:
        subprocess.run(adb + ['shell', 'rm', '-f', remote], check=True, timeout=5)
