"""Read the band masks reported by the vendor AT interface."""
import re
import struct

from .uim import Unsupported


def _bytes(at, name, count):
    response = at.at(f'AT+{name}?')
    match = re.search(r'(?m)^\s*\+' + name + r':\s*([0-9, ]+)\s*$', response)
    if not match:
        raise Unsupported()
    fields = [int(value) for value in match.group(1).split(',')]
    if len(fields) != count or any(value > 255 for value in fields):
        raise Unsupported()
    return bytes(fields)


def capabilities(at):
    gsm = _bytes(at, 'ZGSMAMTBAND', 1)
    fdd = _bytes(at, 'ZFDDAMTBAND', 3)
    lte = _bytes(at, 'ZLTEAMTBAND', 9)
    # Only these legacy masks have been cross-checked against the vendor UI.
    if gsm != b'\0' or fdd not in (b'\0\0\0', b'\1\0\0'):
        raise Unsupported()
    legacy = (1 << 22) if fdd[0] else 0
    return legacy, int.from_bytes(lte, 'little')


def current(at):
    legacy, supported = capabilities(at)
    fdd = _bytes(at, 'ZFDDBAND', 3)
    selected = int.from_bytes(_bytes(at, 'ZLTEBAND', 9), 'little')
    return legacy if fdd[0] & 1 else 0, selected & supported


def qmi_capabilities(at):
    legacy, lte = capabilities(at)
    numbers = [i + 1 for i in range(72) if lte & (1 << i)]
    return [(1, struct.pack('<Q', legacy)),
            (0x12, struct.pack('<H', len(numbers)) + b''.join(struct.pack('<H', n) for n in numbers))]


def qmi_preference(at):
    legacy, lte = current(at)
    return [(0x12, struct.pack('<Q', legacy)), (0x23, lte.to_bytes(32, 'little'))]
