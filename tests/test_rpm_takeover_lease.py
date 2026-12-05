import os
import select
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path


class TakeoverLeaseTest(unittest.TestCase):
    def run_lease(self, relay_source):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name)
        relay = path / 'relay'
        relay.write_text('#!/bin/sh\n' + relay_source)
        relay.chmod(0o755)
        reboot = path / 'reboot'
        reboot.write_text('#!/bin/sh\nexit 0\n')
        reboot.chmod(0o755)
        source = (Path(__file__).resolve().parents[1] / 'device/rpm_takeover_lease.sh').read_text()
        source = source.replace('/tmp/zxic-rpm-usb-multi', str(relay))
        source = source.replace('/sbin/reboot', str(reboot))
        source = source.replace('killall -9 zte_ufi hostapd 2>/dev/null || true', ':')
        script = path / 'lease.sh'
        script.write_text(source)
        process = subprocess.Popen(['bash', str(script)], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   start_new_session=True)
        def cleanup():
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
        self.addCleanup(cleanup)
        return process

    def test_waits_for_relay_ready_before_announcing_takeover(self):
        process = self.run_lease('sleep 2\necho READY >&2\nsleep 20\n')
        self.assertFalse(select.select([process.stdout], [], [], 1)[0])
        self.assertTrue(select.select([process.stdout], [], [], 5)[0])
        self.assertEqual(process.stdout.readline(), b'ZXIC_TAKEOVER_READY\n')
        process.stdin.write(b'STOP\n')
        process.stdin.flush()
        self.assertEqual(process.wait(timeout=5), 0)

    def test_failed_relay_never_announces_ready(self):
        process = self.run_lease('echo "open failed" >&2\nexit 1\n')
        self.assertEqual(process.wait(timeout=5), 0)
        self.assertNotIn(b'ZXIC_TAKEOVER_READY', process.stdout.read())
        self.assertIn(b'open failed', process.stderr.read())
