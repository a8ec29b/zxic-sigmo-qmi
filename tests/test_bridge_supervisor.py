import importlib.util
from pathlib import Path
import tempfile
import unittest


spec = importlib.util.spec_from_file_location('bridge_supervisor', Path(__file__).parents[1] / 'scripts/bridge-supervisor.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class SupervisorTest(unittest.TestCase):
    def test_restart_stops_old_bridge_and_starts_new_one(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'bridge'
            script.write_text('#!/bin/sh\nexec sleep 300\n')
            script.chmod(0o700)
            with (Path(directory) / 'bridge.log').open('w') as log:
                supervisor = module.Supervisor(script, '3-4', log)
                first = supervisor.start()
                try:
                    second = supervisor.restart()
                    self.assertTrue(first['running'])
                    self.assertTrue(second['running'])
                    self.assertNotEqual(first['pid'], second['pid'])
                finally:
                    supervisor.stop()
                self.assertFalse(supervisor.status()['running'])


if __name__ == '__main__':
    unittest.main()
