import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest


RUNNER = Path(__file__).parents[1] / 'device/ipv6_relay_run.sh'


class RelayRunnerTest(unittest.TestCase):
    def test_cleanup_failure_is_reported_after_remaining_rules_are_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            commands = root / 'commands'
            iptables = root / 'ip6tables'
            iptables.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$COMMANDS"\n[ "$1" != -D ]\n')
            iptables.chmod(0o755)
            relay = root / 'relay'
            relay.write_text('#!/bin/sh\nexit 0\n')
            relay.chmod(0o755)
            env = dict(os.environ, IP6TABLES=str(iptables), COMMANDS=str(commands))
            result = subprocess.run(['sh', str(RUNNER), str(relay), 'wan2', '192.0.2.1',
                                     '46001', '192.0.2.2', '20010db8000000000000000000000001'], env=env)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(commands.read_text().splitlines()[-1].startswith('-X '))

    def test_termination_stops_relay_and_removes_rule(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            commands = root / 'commands'
            iptables = root / 'ip6tables'
            iptables.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$COMMANDS"\n')
            iptables.chmod(0o755)
            relay = root / 'relay'
            relay.write_text('#!/bin/sh\nprintf "started\\n" >> "$COMMANDS"\nexec sleep 300\n')
            relay.chmod(0o755)
            env = dict(os.environ, IP6TABLES=str(iptables), COMMANDS=str(commands))
            process = subprocess.Popen(['sh', str(RUNNER), str(relay), 'wan2', '192.0.2.1',
                                        '46001', '192.0.2.2', '20010db8000000000000000000000001'], env=env)
            try:
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    if commands.exists() and 'started' in commands.read_text():
                        break
                    time.sleep(0.01)
                else:
                    self.fail('relay did not start')
                process.terminate()
                self.assertEqual(process.wait(timeout=3), 143)
                lines = commands.read_text().splitlines()
                chain = lines[0].split()[1]
                self.assertEqual(lines[-3:], [
                    f'-D INPUT -i wan2 -d 2001:0db8:0000:0000:0000:0000:0000:0001 -j {chain}',
                    f'-F {chain}', f'-X {chain}'])
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()

    def test_ipv4_rule_and_relay_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            commands = root / 'commands'
            iptables = root / 'iptables'
            iptables.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$COMMANDS"\n')
            iptables.chmod(0o755)
            relay = root / 'relay'
            relay.write_text('#!/bin/sh\nprintf "relay %s\\n" "$*" >> "$COMMANDS"\nexit 23\n')
            relay.chmod(0o755)
            env = dict(os.environ, IPTABLES=str(iptables), COMMANDS=str(commands))
            runner = root / 'runner.sh'
            runner.write_text(RUNNER.read_text().replace('set -eu',
                'printf() { command printf "$@"; return 1; }\nset -eu', 1))
            result = subprocess.run(['sh', str(runner), str(relay), 'wan2', '192.0.2.1',
                                     '46001', '192.0.2.2', 'c0000201'], env=env)
            self.assertEqual(result.returncode, 23)
            lines = commands.read_text().splitlines()
            chain = lines[0].split()[1]
            self.assertEqual(lines, [f'-N {chain}', f'-A {chain} -j DROP',
                                     f'-I INPUT 1 -i wan2 -d 192.0.2.1 -j {chain}',
                                     'relay wan2 192.0.2.1 46001 192.0.2.2 c0000201',
                                     f'-D INPUT -i wan2 -d 192.0.2.1 -j {chain}',
                                     f'-F {chain}', f'-X {chain}'])

    def test_rule_is_removed_when_relay_exits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            commands = root / 'commands'
            iptables = root / 'ip6tables'
            iptables.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$COMMANDS"\n')
            iptables.chmod(0o755)
            relay = root / 'relay'
            relay.write_text('#!/bin/sh\nprintf "relay %s\\n" "$*" >> "$COMMANDS"\nexit 23\n')
            relay.chmod(0o755)
            env = dict(os.environ, IP6TABLES=str(iptables), COMMANDS=str(commands))
            result = subprocess.run(['sh', str(RUNNER), str(relay), 'wan2', '192.0.2.1',
                                     '46001', '192.0.2.2', '20010db8000000000000000000000001'], env=env)
            self.assertEqual(result.returncode, 23)
            lines = commands.read_text().splitlines()
            chain = lines[0].split()[1]
            self.assertEqual(lines, [f'-N {chain}', f'-A {chain} -j DROP',
                                     f'-I INPUT 1 -i wan2 -d 2001:0db8:0000:0000:0000:0000:0000:0001 -j {chain}',
                                     'relay wan2 192.0.2.1 46001 192.0.2.2 20010db8000000000000000000000001',
                                     f'-D INPUT -i wan2 -d 2001:0db8:0000:0000:0000:0000:0000:0001 -j {chain}',
                                     f'-F {chain}', f'-X {chain}'])


if __name__ == '__main__':
    unittest.main()
