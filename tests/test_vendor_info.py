import unittest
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


if __name__ == '__main__':
    unittest.main()
