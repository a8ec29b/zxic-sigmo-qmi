"""Read device information exposed by the vendor's local configuration."""
import subprocess
import logging


def hardware_revision(serial, persistent_fallback=False):
    command = ('for key in cstm_hw_version hw_version; do '
               'value=$(nv get "$key") || exit 1; printf "%s\\n" "$value"; done')
    try:
        result = subprocess.run(['adb', '-s', serial, 'shell', command], check=True,
                                capture_output=True, text=True, timeout=5)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        if not persistent_fallback:
            raise
        result = subprocess.run(['adb', '-s', serial, 'shell', 'cat', '/etc_rw/nv/main/cfg'],
                                check=True, capture_output=True, timeout=5)
        values = {}
        for record in result.stdout.split(b'\0'):
            key, separator, value = record.partition(b'=')
            if separator and key in (b'cstm_hw_version', b'hw_version'):
                if key in values:
                    raise ValueError('duplicate persistent hardware revision')
                values[key] = value.decode('ascii').strip()
        revision = values.get(b'cstm_hw_version') or values.get(b'hw_version', '')
        if revision:
            logging.warning('using persistent hardware revision; it may be stale')
        return revision
    lines = result.stdout.splitlines()
    if len(lines) != 2:
        raise ValueError('invalid vendor hardware revision response')
    return lines[0].strip() or lines[1].strip()
