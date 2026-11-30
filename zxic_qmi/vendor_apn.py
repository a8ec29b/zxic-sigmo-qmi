"""Read the vendor's persisted APN entries without treating them as PDP CIDs."""
from dataclasses import dataclass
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


def parse_vendor_apns(values):
    profiles = []
    for index in range(20):
        for family, prefix in ((4, 'APN_config'), (6, 'ipv6_APN_config')):
            value = values.get(f'{prefix}{index}', '')
            if not value:
                continue
            fields = value.split('($)')
            if len(fields) < 8:
                raise ValueError(f'incomplete vendor APN record {index}/{family}')
            profiles.append(VendorAPN(index, family, fields[0], fields[1],
                                      fields[4].lower(), fields[5], fields[7]))
    return profiles


def read_vendor_apns(serial):
    command = ('for i in 0 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19; do '
               'for prefix in APN_config ipv6_APN_config; do '
               'key="$prefix$i"; value=$(nv get "$key"); printf "%s=%s\\n" "$key" "$value"; done; done')
    result = subprocess.run(['adb', '-s', serial, 'shell', command], check=True,
                            capture_output=True, text=True, timeout=15)
    values = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    return parse_vendor_apns(values)
