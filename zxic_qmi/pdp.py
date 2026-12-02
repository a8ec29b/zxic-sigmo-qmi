"""Decode PDP runtime data returned by ZXIC AT+CGCONTRDP."""
import csv
import ipaddress
from dataclasses import dataclass

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


@dataclass(frozen=True)
class ContextDefinition:
    cid: int
    pdp_type: str
    apn: str


@dataclass(frozen=True)
class RuntimeContext:
    cid: int
    bearer_id: int
    apn: str
    local: IPAddress | None
    prefix: int | None
    gateway: IPAddress | None
    dns: tuple[IPAddress, ...]
    pcscf: tuple[IPAddress, ...]


def context_definitions(response):
    """Read PDP context definitions, which are distinct from saved APN profiles."""
    definitions = []
    for line in response.splitlines():
        if not line.strip().startswith('+CGDCONT:'):
            continue
        fields = next(csv.reader([line.split(':', 1)[1].strip()], skipinitialspace=True, strict=True))
        if len(fields) < 3:
            raise ValueError('incomplete PDP definition')
        cid = int(fields[0])
        if not 1 <= cid <= 255:
            raise ValueError('invalid PDP context identifier')
        definitions.append(ContextDefinition(cid, fields[1].upper(), fields[2]))
    return definitions


def context_activity(response):
    states = {}
    for line in response.splitlines():
        if not line.strip().startswith('+CGACT:'):
            continue
        fields = next(csv.reader([line.split(':', 1)[1].strip()], skipinitialspace=True, strict=True))
        if len(fields) != 2:
            raise ValueError('invalid PDP activity response')
        cid, status = map(int, fields)
        if not 1 <= cid <= 255 or status not in (0, 1):
            raise ValueError('invalid PDP activity state')
        states[cid] = bool(status)
    return states


def active_context_ids(response):
    return {cid for cid, active in context_activity(response).items() if active}


def active_runtime_contexts(at, apn):
    """Read active contexts for an APN without assuming their CID or ownership."""
    definitions = context_definitions(at.at('AT+CGDCONT?'))
    active = active_context_ids(at.at('AT+CGACT?'))
    contexts = []
    for definition in definitions:
        if definition.cid not in active or (apn is not None and definition.apn.casefold() != apn.casefold()):
            continue
        for context in runtime_contexts(at.at(f'AT+CGCONTRDP={definition.cid}')):
            if context.cid == definition.cid:
                contexts.append((definition, context))
    return contexts


def _address(value, with_mask=False):
    if not value:
        return None, None
    if ':' in value:
        address = ipaddress.ip_address(value)
        return (None, None) if address.is_unspecified else (address, None)
    parts = value.split('.')
    if len(parts) not in ((4, 8, 16, 32) if with_mask else (4, 16)):
        raise ValueError('unsupported PDP address format')
    raw = bytes(int(part) for part in parts)
    size = 4 if len(parts) in (4, 8) else 16
    address = ipaddress.ip_address(raw[:size])
    if address.is_unspecified:
        return None, None
    prefix = None
    if len(raw) == size * 2:
        mask = int.from_bytes(raw[size:], 'big')
        bits = ''.join(f'{byte:08b}' for byte in raw[size:])
        if '01' in bits:
            raise ValueError('non-contiguous PDP subnet mask')
        prefix = mask.bit_count()
    return address, prefix


def runtime_contexts(response):
    """Parse all runtime lines; an inactive context has no runtime line."""
    contexts = []
    for line in response.splitlines():
        if not line.strip().startswith('+CGCONTRDP:'):
            continue
        fields = next(csv.reader([line.split(':', 1)[1].strip()], skipinitialspace=True, strict=True))
        if len(fields) < 4:
            raise ValueError('incomplete PDP runtime response')
        cid, bearer = int(fields[0]), int(fields[1])
        if not 1 <= cid <= 255 or not 0 <= bearer <= 255:
            raise ValueError('invalid PDP runtime identifiers')
        fields += [''] * max(0, 9 - len(fields))
        local, prefix = _address(fields[3], with_mask=True)
        gateway, _ = _address(fields[4])
        dns = tuple(address for value in fields[5:7] if (address := _address(value)[0]) is not None)
        pcscf = tuple(address for value in fields[7:9] if (address := _address(value)[0]) is not None)
        contexts.append(RuntimeContext(cid, bearer, fields[2], local, prefix, gateway, dns, pcscf))
    return contexts


def ipv6_interfaces(context, interface, proc_if_inet6):
    """Find the global address belonging to a PDP's reported IPv6 identifier.

    The caller must establish that interface belongs to context.cid.
    """
    local = context.local
    if not isinstance(local, ipaddress.IPv6Address):
        return []
    matches = []
    for line in proc_if_inet6.splitlines():
        fields = line.split()
        if len(fields) != 6 or fields[5] != interface:
            continue
        raw, _index, prefix, scope, flags, _name = fields
        address = ipaddress.IPv6Address(int(raw, 16))
        prefix, scope, flags = int(prefix, 16), int(scope, 16), int(flags, 16)
        if (len(raw) != 32 or not 0 < prefix <= 128 or scope != 0 or flags & 0x68 or
                address.is_unspecified or address.is_multicast or address.is_loopback or address.is_link_local):
            continue
        if (local.is_link_local and address.packed[8:] == local.packed[8:]) or address == local:
            matches.append(ipaddress.IPv6Interface(f'{address}/{prefix}'))
    return matches


def ipv6_interface(context, interface, proc_if_inet6):
    matches = ipv6_interfaces(context, interface, proc_if_inet6)
    return matches[0] if len(matches) == 1 else None


def ipv4_interface(context, ip_address_output, route_output, allow_default=False):
    """Match a PDP IPv4 address to a unique device interface."""
    if not isinstance(context.local, ipaddress.IPv4Address):
        return None
    defaults = {fields[0] for line in route_output.splitlines()[1:]
                if len(fields := line.split()) >= 4 and fields[1] == '00000000'
                and int(fields[3], 16) & 1}
    matches = []
    for line in ip_address_output.splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[2] != 'inet':
            continue
        name = fields[1].split('@', 1)[0]
        address = ipaddress.IPv4Interface(fields[3])
        if address.ip == context.local:
            matches.append((name, address))
    return matches[0] if len(matches) == 1 and (allow_default or matches[0][0] not in defaults) else None


def ipv6_default_interfaces(route_output):
    return {fields[-1] for line in route_output.splitlines()
            if len(fields := line.split()) >= 10 and fields[0] == '0' * 32
            and fields[1] == '00' and int(fields[8], 16) & 1}


def qmi_runtime_tlvs(context, family, local=None):
    """Encode known fields for WDS Get Runtime Settings.

    IPv6 local is an optional interface address with a verified prefix; a bare
    CGCONTRDP IPv6 address does not supply the prefix QMI requires.
    """
    if family not in (4, 6):
        raise ValueError('invalid IP family')
    values = [(0x14, context.apn.encode('ascii'))] if context.apn else []
    address, prefix = context.local, context.prefix
    if local is not None:
        local = ipaddress.ip_interface(local)
        address, prefix = local.ip, local.network.prefixlen
    if address is not None and address.version == family and not address.is_unspecified:
        if family == 4:
            values.append((0x1e, address.packed[::-1]))
            if prefix is not None:
                mask = ipaddress.IPv4Network(f'0.0.0.0/{prefix}').netmask
                values.append((0x21, mask.packed[::-1]))
        elif prefix is not None and not address.is_link_local:
            values.append((0x25, address.packed + bytes([prefix])))
    if context.gateway is not None and context.gateway.version == family and family == 4:
        values.append((0x20, context.gateway.packed[::-1]))
    dns = [address for address in context.dns if address.version == family]
    for tag, address in zip((0x15, 0x16) if family == 4 else (0x27, 0x28), dns):
        values.append((tag, address.packed[::-1] if family == 4 else address.packed))
    pcscf = [address for address in context.pcscf if address.version == family]
    if pcscf:
        data = b''.join(address.packed[::-1] if family == 4 else address.packed for address in pcscf)
        values.append((0x23 if family == 4 else 0x2e, bytes([len(pcscf)]) + data))
    return values
