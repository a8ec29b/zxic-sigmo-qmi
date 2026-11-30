"""Read the vendor's persisted APN entries without treating them as PDP CIDs."""
from dataclasses import dataclass, field, replace
import subprocess


@dataclass(frozen=True)
class VendorAPN:
    index: int
    family: int
    name: str
    apn: str
    authentication: str
    username: str
    pdp_type: str
    password_token: str = field(default='', repr=False)


def parse_vendor_apns(values):
    profiles = []
    for index in range(20):
        records = {family: values.get(f'{prefix}{index}', '').split('($)')
                   for family, prefix in ((4, 'APN_config'), (6, 'ipv6_APN_config'))}
        for family, prefix in ((4, 'APN_config'), (6, 'ipv6_APN_config')):
            value = values.get(f'{prefix}{index}', '')
            if not value:
                continue
            fields = records[family]
            if len(fields) < 8:
                raise ValueError(f'incomplete vendor APN record {index}/{family}')
            other = records[6 if family == 4 else 4]
            other_type = 'IP' if family == 6 else 'IPV6'
            if (len(other) >= 8 and fields[0] == other[0] and other[7].upper() == other_type and
                    not any(fields[pos] for pos in (1, 3, 4, 5, 7))):
                continue
            profiles.append(VendorAPN(index, family, fields[0], fields[1],
                                      fields[4].lower(), fields[5], fields[7], fields[6]))
    return profiles


def read_vendor_apns(serial):
    command = ('command -v nv >/dev/null || exit 1; for i in 0 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19; do '
               'for prefix in APN_config ipv6_APN_config; do '
               'key="$prefix$i"; value=$(nv get "$key"); printf "%s=%s\\n" "$key" "$value"; done; done')
    result = subprocess.run(['adb', '-s', serial, 'shell', command], check=True,
                            capture_output=True, text=True, timeout=15)
    values = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    expected = {f'{prefix}{i}' for i in range(20) for prefix in ('APN_config', 'ipv6_APN_config')}
    if set(values) != expected:
        raise ValueError('incomplete vendor APN response')
    return parse_vendor_apns(values)



def qmi_vendor_profiles(profiles, used_indices):
    """Assign stable QMI IDs without equating vendor slots with modem CIDs."""
    result = {}
    for profile in profiles:
        qmi_id = 128 + profile.index * 2 + (profile.family == 6)
        if qmi_id in used_indices:
            raise RuntimeError('vendor APN identifier conflicts with a PDP context')
        result[qmi_id] = profile
    return result


def vendor_families(profile, profiles):
    if profile.pdp_type.casefold() == 'ipv4v6':
        for other in profiles.values():
            if (other.index == profile.index and other.family != profile.family and
                    replace(other, family=profile.family) == profile):
                return {4, 6}
    return {profile.family}
