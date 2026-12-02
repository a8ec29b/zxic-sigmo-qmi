"""Read device information exposed by the vendor's local configuration."""
import subprocess
import logging
import tempfile
from pathlib import Path


def cpnv_identity(serial):
    source = Path(__file__).resolve().parent.parent / 'device'
    flags = ['clang', '--target=arm-linux-gnueabi', '-march=armv7-a', '-mfloat-abi=soft',
             '-nostdlib', '-fuse-ld=lld']
    with tempfile.TemporaryDirectory(prefix='zxic-cpnv-') as tmp:
        library = str(Path(tmp) / 'libcpnv-stub.so')
        program = str(Path(tmp) / 'cpnv-identity')
        subprocess.run(flags + ['-shared', '-Wl,-soname,libcpnv.so', '-o', library,
                                str(source / 'cpnv_identity_link_stub.S')], check=True, capture_output=True, timeout=15)
        subprocess.run(flags + ['-no-pie', '-Wl,-e,_start,--dynamic-linker=/lib/ld-uClibc.so.0',
                                '-o', program, str(source / 'cpnv_identity_arm.S'), library],
                       check=True, capture_output=True, timeout=15)
        adb = ['adb', '-s', serial]
        subprocess.run(adb + ['push', program, '/tmp/zxic-cpnv-identity'], check=True, capture_output=True, timeout=10)
        result = subprocess.run(adb + ['shell', '/tmp/zxic-cpnv-identity'], check=True, capture_output=True, timeout=10)
    if len(result.stdout) != 132:
        raise ValueError('invalid CPNV identity response')
    def field(data):
        value = data.split(b'\0', 1)[0]
        if not value or any(c < 0x20 or c > 0x7e for c in value):
            raise ValueError('invalid CPNV identity value')
        return value
    return {0x22: field(result.stdout[100:]), 0x23: field(result.stdout[:100])}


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
