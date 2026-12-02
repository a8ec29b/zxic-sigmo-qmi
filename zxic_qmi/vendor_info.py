"""Read device information exposed by the vendor's local configuration."""
import subprocess


def hardware_revision(serial):
    command = ('for key in cstm_hw_version hw_version; do '
               'value=$(nv get "$key") || exit 1; printf "%s\\n" "$value"; done')
    result = subprocess.run(['adb', '-s', serial, 'shell', command], check=True,
                            capture_output=True, text=True, timeout=5)
    lines = result.stdout.splitlines()
    if len(lines) != 2:
        raise ValueError('invalid vendor hardware revision response')
    return lines[0].strip() or lines[1].strip()
