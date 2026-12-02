import unittest
import subprocess
from unittest.mock import patch

from zxic_qmi.vendor_info import hardware_revision


class VendorInfoTest(unittest.TestCase):
    def test_custom_hardware_version_takes_priority(self):
        with patch('zxic_qmi.vendor_info.subprocess.run') as run:
            run.return_value.stdout = 'custom\nstandard\n'
            self.assertEqual(hardware_revision('serial'), 'custom')
            self.assertEqual(run.call_args.args[0][:4], ['adb', '-s', 'serial', 'shell'])
            run.return_value.stdout = '\nstandard\n'
            self.assertEqual(hardware_revision('serial'), 'standard')
            run.return_value.stdout = 'incomplete\n'
            with self.assertRaises(ValueError):
                hardware_revision('serial')

    def test_direct_mode_falls_back_to_persistent_revision_on_nv_timeout(self):
        with patch('zxic_qmi.vendor_info.subprocess.run') as run:
            run.side_effect = [subprocess.TimeoutExpired('nv', 5),
                               subprocess.CompletedProcess([], 0, b'other=value\0hw_version=standard\0cstm_hw_version=custom\0')]
            with self.assertLogs(level='WARNING'):
                self.assertEqual(hardware_revision('serial', persistent_fallback=True), 'custom')
            self.assertEqual(run.call_args.args[0][-1], '/etc_rw/nv/main/cfg')

    def test_persistent_revision_is_not_used_in_regular_mode(self):
        with patch('zxic_qmi.vendor_info.subprocess.run', side_effect=subprocess.TimeoutExpired('nv', 5)) as run:
            with self.assertRaises(subprocess.TimeoutExpired):
                hardware_revision('serial')
            self.assertEqual(run.call_count, 1)

    def test_duplicate_persistent_revision_is_rejected(self):
        with patch('zxic_qmi.vendor_info.subprocess.run') as run:
            run.side_effect = [subprocess.TimeoutExpired('nv', 5),
                               subprocess.CompletedProcess([], 0, b'hw_version=one\0hw_version=two\0')]
            with self.assertRaises(ValueError):
                hardware_revision('serial', persistent_fallback=True)


if __name__ == '__main__':
    unittest.main()
