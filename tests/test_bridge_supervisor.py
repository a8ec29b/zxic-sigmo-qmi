import importlib.util
import os
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location('bridge_supervisor', Path(__file__).parents[1] / 'scripts/bridge-supervisor.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class SupervisorTest(unittest.TestCase):
    def test_recovery_restarts_only_running_managed_sigmo(self):
        supervisor, sigmo, log = Mock(), Mock(), StringIO()
        supervisor.events.return_value = False
        module.recover_sigmo(supervisor, sigmo, log)
        sigmo.restart.assert_not_called()
        supervisor.events.return_value = True
        sigmo.status.return_value = {'running': False}
        module.recover_sigmo(supervisor, sigmo, log)
        sigmo.restart.assert_not_called()
        sigmo.status.return_value = {'running': True}
        module.recover_sigmo(supervisor, sigmo, log)
        sigmo.restart.assert_called_once()

    def test_recovery_only_after_ready_then_loss_and_ready(self):
        supervisor = module.Supervisor(Path('/bridge'), '3-4', None)
        self.addCleanup(os.close, supervisor.event_read)
        self.addCleanup(os.close, supervisor.event_write)
        os.write(supervisor.event_write, b'ready\n')
        self.assertFalse(supervisor.events())
        os.write(supervisor.event_write, b'lost\nready\nready\n')
        self.assertTrue(supervisor.events())
        self.assertFalse(supervisor.events())
        os.write(supervisor.event_write, b'lost\nready\nlost\n')
        self.assertFalse(supervisor.events())
        os.write(supervisor.event_write, b'ready\n')
        self.assertTrue(supervisor.events())

    def test_manual_restart_marks_a_ready_bridge_for_recovery(self):
        child = Mock(pid=42)
        child.poll.return_value = None
        with patch.object(module.subprocess, 'Popen', return_value=child):
            supervisor = module.Supervisor(Path('/bridge'), '3-4', None)
            self.addCleanup(os.close, supervisor.event_read)
            self.addCleanup(os.close, supervisor.event_write)
            supervisor.start()
            os.write(supervisor.event_write, b'ready\n')
            supervisor.restart()
            os.write(supervisor.event_write, b'ready\n')
            self.assertTrue(supervisor.events())

    def test_sigmo_runs_as_user_with_network_and_raw_socket_capabilities(self):
        user = Mock(pw_uid=1000, pw_gid=1001, pw_name='tester', pw_dir='/home/tester')
        child = Mock(pid=43)
        child.poll.return_value = None
        with patch.object(module.pwd, 'getpwuid', return_value=user), \
             patch.object(module.subprocess, 'Popen', return_value=child) as popen:
            sigmo = module.SigmoSupervisor(Path('/opt/sigmo'), 1000, None)
            self.assertEqual(sigmo.start()['pid'], 43)
            sigmo.start()
            self.assertEqual(popen.call_count, 1)
            command = popen.call_args.args[0]
            self.assertEqual(command[:7], ['setpriv', '--reuid', '1000', '--regid', '1001',
                                           '--init-groups', '--bounding-set=-all,+net_admin,+net_raw'])
            self.assertIn('--ambient-caps=+net_admin,+net_raw', command)
            self.assertIn('--no-new-privs', command)
            self.assertEqual(popen.call_args.kwargs['env']['HOME'], '/home/tester')
            sigmo.stop()
            child.terminate.assert_called_once()
            child.wait.assert_called_once()

    def test_restart_preserves_sim_command(self):
        child = Mock(pid=42)
        child.poll.return_value = None
        with patch.object(module.subprocess, 'Popen', return_value=child) as popen:
            supervisor = module.Supervisor(Path('/bridge'), '3-4', None, 'csim-quoted')
            supervisor.start()
            supervisor.restart()
        self.assertEqual(popen.call_count, 2)
        for call in popen.call_args_list:
            self.assertEqual(call.args[0], ['/bridge', '3-4', '--sim-command', 'csim-quoted'])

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
