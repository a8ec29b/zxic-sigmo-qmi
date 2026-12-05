"""Run device commands with a status marker for older ADB daemons."""
import re
import shlex
import subprocess


def device_command(serial, args, timeout=8):
    command = shlex.join(args) + '; result=$?; printf "\\nZXIC_COMMAND_STATUS:%s\\n" "$result"'
    result = subprocess.run(['adb', '-s', serial, 'shell', command], check=True,
                            capture_output=True, text=True, timeout=timeout)
    match = re.search(r'\nZXIC_COMMAND_STATUS:(\d+)\s*$', result.stdout)
    if not match or int(match.group(1)) != 0:
        raise RuntimeError(f'device command failed: {shlex.join(args)}')
    return result.stdout[:match.start()]
