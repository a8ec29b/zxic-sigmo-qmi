import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from zxic_qmi.adb_shell import device_command


class DeviceCommandTest(unittest.TestCase):
    def test_returns_output_only_after_device_success(self):
        with patch('zxic_qmi.adb_shell.subprocess.run', return_value=SimpleNamespace(stdout='result\nZXIC_COMMAND_STATUS:0\n')) as run:
            self.assertEqual(device_command('serial', ('ip', 'link', 'show', 'wan3')), 'result')
        self.assertIn('ZXIC_COMMAND_STATUS', run.call_args.args[0][-1])

    def test_rejects_device_failure_even_when_adb_exits_zero(self):
        with patch('zxic_qmi.adb_shell.subprocess.run', return_value=SimpleNamespace(stdout='failure\nZXIC_COMMAND_STATUS:2\n')):
            with self.assertRaisesRegex(RuntimeError, 'device command failed'):
                device_command('serial', ('ip', 'link', 'show', 'missing'))

    def test_rejects_missing_status_marker(self):
        with patch('zxic_qmi.adb_shell.subprocess.run', return_value=SimpleNamespace(stdout='partial')):
            with self.assertRaisesRegex(RuntimeError, 'device command failed'):
                device_command('serial', ('ip', 'link', 'show', 'wan3'))


if __name__ == '__main__':
    unittest.main()
