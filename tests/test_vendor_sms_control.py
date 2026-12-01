import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).parents[1] / 'device/vendor_sms_control.sh'


class VendorSMSControlTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.value = root / 'nv-value'
        self.value.write_text('yes\n')
        nv = root / 'nv'
        nv.write_text('''#!/bin/sh
case "$1" in
  get) cat "$TEST_NV_VALUE" ;;
  set) echo "${2#*=}" > "$TEST_NV_VALUE" ;;
  save) : ;;
esac
''')
        nv.chmod(0o755)
        self.env = dict(os.environ, PATH=str(root) + ':' + os.environ['PATH'],
                        TEST_NV_VALUE=str(self.value), ZXIC_SMS_STATE_DIR=str(root / 'state'))

    def run_control(self, action):
        return subprocess.run(['sh', str(SCRIPT), action], env=self.env,
                              capture_output=True, text=True)

    def test_disable_saves_and_restore_reinstates_original(self):
        self.assertEqual(self.run_control('disable').returncode, 0)
        self.assertEqual(self.value.read_text().strip(), 'no')
        self.assertNotEqual(self.run_control('disable').returncode, 0)
        self.assertEqual(self.run_control('restore').returncode, 0)
        self.assertEqual(self.value.read_text().strip(), 'yes')
        self.assertNotEqual(self.run_control('restore').returncode, 0)

    def test_unexpected_value_is_not_overwritten(self):
        self.value.write_text('unexpected\n')
        self.assertNotEqual(self.run_control('disable').returncode, 0)
        self.assertEqual(self.value.read_text().strip(), 'unexpected')
        self.assertFalse((Path(self.temp.name) / 'state/vendor-sms-original').exists())


if __name__ == '__main__':
    unittest.main()
