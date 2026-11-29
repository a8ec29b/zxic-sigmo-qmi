import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import unittest


class BridgeRecoveryTest(unittest.TestCase):
    def test_worker_exit_recreates_endpoint(self):
        source = Path(__file__).parents[1] / 'scripts/experiment-bridge.sh'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scripts = root / 'scripts'
            scripts.mkdir()
            devices = root / 'sys/bus/usb/devices/3-4'
            devices.mkdir(parents=True)
            (devices / 'idProduct').write_text('0581')
            entry_target = root / 'sys/devices/zxic-qmi:1.4/wwan/wwan0qmi0'
            entry_target.parent.mkdir(parents=True)
            entry_target.touch()
            wwan = root / 'sys/class/wwan'
            wwan.mkdir(parents=True)
            (wwan / 'wwan0qmi0').symlink_to(entry_target)
            (root / 'sys/class/net').mkdir(parents=True)
            dev = root / 'dev'
            dev.mkdir()
            (dev / 'wwan0qmi0').symlink_to('/dev/null')
            (dev / 'zxic-ip-bridge').symlink_to('/dev/null')
            bindir = root / 'bin'
            bindir.mkdir()
            for name in ('modprobe', 'insmod', 'rmmod', 'udevadm', 'chown', 'chmod'):
                path = bindir / name
                path.write_text('#!/bin/sh\nexit 0\n')
                path.chmod(0o755)
            (bindir / 'insmod').write_text('#!/bin/sh\necho "$*" >> "$TEST_MODULES"\n')
            identity = bindir / 'id'
            identity.write_text('#!/bin/sh\necho 0\n')
            identity.chmod(0o755)
            worker = bindir / 'python3'
            worker.write_text('#!/bin/sh\necho "$$" >> "$TEST_WORKERS"\nexec sleep 300\n')
            worker.chmod(0o755)
            script = scripts / 'experiment-bridge.sh'
            text = source.read_text().replace('/sys/bus/usb/devices/', str(root / 'sys/bus/usb/devices') + '/')
            text = text.replace('/sys/class/wwan/', str(wwan) + '/')
            text = text.replace('/sys/class/net/', str(root / 'sys/class/net') + '/')
            text = text.replace('/dev/', str(dev) + '/')
            script.write_text(text)
            script.chmod(0o755)
            log = root / 'workers'
            env = os.environ | {'PATH': str(bindir) + ':' + os.environ['PATH'],
                                'PKEXEC_UID': '1000', 'TEST_WORKERS': str(log),
                                'TEST_MODULES': str(root / 'modules')}
            event_read, event_write = os.pipe()
            os.set_blocking(event_read, False)
            self.addCleanup(os.close, event_read)
            self.addCleanup(os.close, event_write)
            env['ZXIC_BRIDGE_EVENTS'] = str(event_write)
            process = subprocess.Popen([str(script), '3-4'], env=env, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, start_new_session=True, pass_fds=(event_write,))
            try:
                def workers():
                    return log.read_text().splitlines() if log.exists() else []

                deadline = time.monotonic() + 20
                time.sleep(1.2)
                self.assertEqual(workers(), [])
                (devices / 'idVendor').write_text('19d2')
                while not workers() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertEqual(len(workers()), 1)
                (devices / 'idVendor').unlink()
                os.kill(int(workers()[0]), signal.SIGKILL)
                time.sleep(5.5)
                self.assertEqual(len(workers()), 1)
                (devices / 'idProduct').write_text('0536')
                (devices / 'idVendor').write_text('19d2')
                while len(workers()) < 2 and time.monotonic() < deadline:
                    self.assertIsNone(process.poll())
                    time.sleep(0.05)
                self.assertEqual(len(workers()), 2)
                self.assertNotEqual(workers()[0], workers()[1])
                modules = (root / 'modules').read_text().splitlines()
                self.assertEqual(len(modules), 2)
                self.assertTrue(modules[0].endswith('interface_number=4'))
                self.assertTrue(modules[1].endswith('interface_number=3'))
                deadline = time.monotonic() + 3
                events = b''
                while events.count(b'\n') < 3 and time.monotonic() < deadline:
                    try:
                        events += os.read(event_read, 4096)
                    except BlockingIOError:
                        time.sleep(0.05)
                self.assertEqual(events.splitlines(), [b'ready', b'lost', b'ready'])
            finally:
                process.terminate()
                try:
                    process.communicate(timeout=4)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.communicate()


if __name__ == '__main__':
    unittest.main()
