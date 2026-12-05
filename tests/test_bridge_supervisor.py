import importlib.util
import os
import sys
from io import StringIO
from pathlib import Path
import tempfile
import subprocess
import unittest
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location('bridge_supervisor', Path(__file__).parents[1] / 'scripts/bridge-supervisor.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
takeover_spec = importlib.util.spec_from_file_location('rpm_takeover', Path(__file__).parents[1] / 'scripts/rpm-takeover.py')
takeover_module = importlib.util.module_from_spec(takeover_spec)
takeover_spec.loader.exec_module(takeover_module)


class SupervisorTest(unittest.TestCase):
    def test_direct_pdp_config_enables_automatic_takeover(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'relay.json'
            self.assertFalse(module.direct_pdp_configured(path))
            path.write_text('{"activate_ims": true}')
            self.assertFalse(module.direct_pdp_configured(path))
            path.write_text('{"direct_pdp": {"interfaces": {"3": "wan3"}}}')
            self.assertTrue(module.direct_pdp_configured(path))

    def test_automatic_takeover_starts_before_bridge_and_retries_after_usb_reenumeration(self):
        auto = module.AutomaticTakeover('3-4')
        takeover, bridge, log = Mock(), Mock(), StringIO()
        takeover.status.return_value = {'running': False}
        bridge.ready = False
        identity = {'idVendor': '19d2', 'busnum': '3', 'devnum': '10', 'serial': 'test'}
        with patch.object(Path, 'read_text', lambda path: identity[path.name]), \
             patch.object(module.subprocess, 'run', return_value=Mock(returncode=0, stdout='device\n')):
            auto.poll(takeover, bridge, log)
            auto.poll(takeover, bridge, log)
            self.assertEqual(takeover.start.call_count, 1)
            identity['devnum'] = '11'
            auto.poll(takeover, bridge, log)
            self.assertEqual(takeover.start.call_count, 2)
            auto.enabled = False
            identity['devnum'] = '12'
            auto.poll(takeover, bridge, log)
            self.assertEqual(takeover.start.call_count, 2)

    def test_automatic_takeover_stops_reboot_loop(self):
        auto = module.AutomaticTakeover('3-4', clock=lambda: 100)
        takeover, bridge, log = Mock(), Mock(ready=True), StringIO()
        takeover.status.return_value = {'running': False}
        identity = {'idVendor': '19d2', 'busnum': '3', 'devnum': '10', 'serial': 'test'}
        with patch.object(Path, 'read_text', lambda path: identity[path.name]), \
             patch.object(module.subprocess, 'run', return_value=Mock(returncode=0, stdout='device\n')):
            for number in range(10, 14):
                identity['devnum'] = str(number)
                auto.poll(takeover, bridge, log)
        self.assertEqual(takeover.start.call_count, 3)
        self.assertFalse(auto.enabled)

    def test_automatic_takeover_does_not_repeat_failed_start_on_same_device(self):
        auto = module.AutomaticTakeover('3-4')
        takeover, bridge, log = Mock(), Mock(ready=True), StringIO()
        takeover.status.return_value = {'running': False}
        takeover.start.side_effect = RuntimeError('configuration unavailable')
        with patch.object(Path, 'read_text', lambda path: {'idVendor': '19d2', 'busnum': '3', 'devnum': '10', 'serial': 'test'}[path.name]), \
             patch.object(module.subprocess, 'run', return_value=Mock(returncode=0, stdout='device\n')):
            auto.poll(takeover, bridge, log)
            auto.poll(takeover, bridge, log)
        takeover.start.assert_called_once()
        self.assertIn('configuration unavailable', log.getvalue())

    def test_automatic_takeover_waits_for_adb_after_usb_appears(self):
        auto = module.AutomaticTakeover('3-4')
        takeover, bridge, log = Mock(), Mock(), StringIO()
        takeover.status.return_value = {'running': False}
        responses = [Mock(returncode=1, stdout=''), Mock(returncode=0, stdout='device\n')]
        with patch.object(Path, 'read_text', lambda path: {'idVendor': '19d2', 'busnum': '3', 'devnum': '10', 'serial': 'test'}[path.name]), \
             patch.object(module.subprocess, 'run', side_effect=responses):
            auto.poll(takeover, bridge, log)
            takeover.start.assert_not_called()
            auto.poll(takeover, bridge, log)
            takeover.start.assert_called_once()

    def test_automatic_takeover_does_not_target_other_usb_vendor(self):
        auto = module.AutomaticTakeover('3-4')
        takeover, bridge, log = Mock(), Mock(), StringIO()
        takeover.status.return_value = {'running': False}
        with patch.object(Path, 'read_text', return_value='1234'), \
             patch.object(module.subprocess, 'run') as adb:
            auto.poll(takeover, bridge, log)
        adb.assert_not_called()
        takeover.start.assert_not_called()

    def test_automatic_takeover_keeps_first_device_identity_after_replug(self):
        auto = module.AutomaticTakeover('3-4')
        takeover, bridge, log = Mock(), Mock(), StringIO()
        takeover.status.return_value = {'running': False}
        identity = {'idVendor': '19d2', 'busnum': '3', 'devnum': '10', 'serial': 'first'}
        with patch.object(Path, 'read_text', lambda path: identity[path.name]), \
             patch.object(module.subprocess, 'run', return_value=Mock(returncode=0, stdout='device\n')):
            auto.poll(takeover, bridge, log)
            identity.update(devnum='11', serial='different')
            auto.poll(takeover, bridge, log)
        takeover.start.assert_called_once()

    def test_takeover_does_not_stop_vendor_after_owner_exits_during_deployment(self):
        with patch.object(sys, 'argv', ['rpm-takeover.py', 'serial']), \
             patch.dict(os.environ, {'ZXIC_TAKEOVER_OWNER_PID': '123'}), \
             patch.object(takeover_module.subprocess, 'run'), \
             patch.object(takeover_module.subprocess, 'Popen') as popen, \
             patch.object(takeover_module.os, 'getppid', return_value=1):
            with self.assertRaisesRegex(SystemExit, '取消设备接管'):
                takeover_module.main()
        popen.assert_not_called()

    def test_takeover_rejects_non_object_configuration(self):
        takeover = module.TakeoverSupervisor('3-4', None)
        self.addCleanup(os.close, takeover.event_read)
        self.addCleanup(os.close, takeover.event_write)
        with patch.object(Path, 'read_text', return_value='[]'):
            with self.assertRaisesRegex(RuntimeError, 'direct_pdp'):
                takeover.start()

    def test_takeover_events_and_dead_process(self):
        takeover = module.TakeoverSupervisor('3-4', None)
        self.addCleanup(os.close, takeover.event_read)
        self.addCleanup(os.close, takeover.event_write)
        takeover.child = Mock(pid=45)
        takeover.child.poll.return_value = None
        os.write(takeover.event_write, b'ready\n')
        self.assertTrue(takeover.events())
        self.assertTrue(takeover.status()['ready'])
        os.write(takeover.event_write, b'lost\n')
        self.assertFalse(takeover.events())
        self.assertFalse(takeover.status()['ready'])
        os.write(takeover.event_write, b'ready\n')
        takeover.child.poll.return_value = 1
        self.assertFalse(takeover.events())
        self.assertFalse(takeover.status()['ready'])

    def test_takeover_ready_restarts_bridge_and_recovers_sigmo(self):
        takeover, supervisor, sigmo, log = Mock(), Mock(), Mock(), StringIO()
        takeover.events.return_value = True
        module.recover_takeover(takeover, supervisor, sigmo, log)
        sigmo.begin_recovery.assert_called_once()
        supervisor.restart.assert_called_once()
        supervisor.restart.side_effect = OSError('failed')
        module.recover_takeover(takeover, supervisor, sigmo, log)
        takeover.stop.assert_called_once()

    def test_lost_required_takeover_stops_bridge_and_waits_for_recovery(self):
        takeover, supervisor, sigmo, log = Mock(), Mock(), Mock(), StringIO()
        takeover.ready = True
        def lost():
            takeover.ready = False
            return False
        takeover.events.side_effect = lost
        module.recover_takeover(takeover, supervisor, sigmo, log, require_takeover=True)
        sigmo.begin_recovery.assert_called_once()
        supervisor.stop.assert_called_once()
        supervisor.restart.assert_not_called()

    def test_lost_takeover_retries_stopping_bridge_after_timeout(self):
        takeover, supervisor, log = Mock(), Mock(), StringIO()
        takeover.ready = False
        takeover.events.return_value = False
        supervisor.status.return_value = {'running': True}
        supervisor.stop.side_effect = [subprocess.TimeoutExpired('bridge', 30), None]
        with self.assertRaises(subprocess.TimeoutExpired):
            module.recover_takeover(takeover, supervisor, None, log, require_takeover=True)
        module.recover_takeover(takeover, supervisor, None, log, require_takeover=True)
        self.assertEqual(supervisor.stop.call_count, 2)

    def test_bridge_stop_does_not_repeat_signal_after_timeout(self):
        supervisor = module.Supervisor('/script', '3-4', StringIO())
        self.addCleanup(os.close, supervisor.event_read)
        self.addCleanup(os.close, supervisor.event_write)
        supervisor.child = Mock()
        supervisor.child.poll.return_value = None
        supervisor.child.wait.side_effect = [subprocess.TimeoutExpired('bridge', 30), None]
        with self.assertRaises(subprocess.TimeoutExpired):
            supervisor.stop()
        supervisor.stop()
        supervisor.child.terminate.assert_called_once()

    def test_requested_takeover_stop_survives_slow_bridge_shutdown(self):
        pending = module.PendingTakeoverStop()
        supervisor, takeover = Mock(), Mock()
        pending.requested = True
        supervisor.stop.side_effect = [subprocess.TimeoutExpired('bridge', 30), None]
        with self.assertRaises(subprocess.TimeoutExpired):
            pending.finish(supervisor, takeover)
        self.assertTrue(pending.requested)
        takeover.stop.assert_not_called()
        pending.finish(supervisor, takeover)
        self.assertFalse(pending.requested)
        takeover.stop.assert_called_once()

    def test_takeover_passes_owner_and_event_pipe_to_child(self):
        takeover = module.TakeoverSupervisor('3-4', None)
        self.addCleanup(os.close, takeover.event_read)
        self.addCleanup(os.close, takeover.event_write)
        child = Mock(pid=45)
        child.poll.return_value = None
        def read_text(path):
            return ('{"host":"192.168.0.100","peer":"192.168.0.1","port":46001,'
                    '"direct_pdp":{"interfaces":{"3":"wan3"}}}') if path.name == '.experimental-ims-relay.json' else 'serial\n'
        with patch.object(Path, 'read_text', read_text), \
             patch.object(module.subprocess, 'Popen', return_value=child) as popen:
            takeover.start()
            takeover.start()
        popen.assert_called_once()
        self.assertEqual(popen.call_args.args[0][-1], 'serial')
        self.assertEqual(popen.call_args.kwargs['pass_fds'], (takeover.event_write,))
        self.assertEqual(popen.call_args.kwargs['env']['ZXIC_TAKEOVER_OWNER_PID'], str(os.getpid()))

    def test_takeover_rejects_invalid_direct_config_before_starting_child(self):
        takeover = module.TakeoverSupervisor('3-4', None)
        self.addCleanup(os.close, takeover.event_read)
        self.addCleanup(os.close, takeover.event_write)
        with patch.object(Path, 'read_text', return_value='{"direct_pdp": {}}'), \
             patch.object(module.subprocess, 'Popen') as popen:
            with self.assertRaisesRegex(RuntimeError, '配置不完整'):
                takeover.start()
        popen.assert_not_called()

    def test_proxy_lifecycle_owns_only_the_process_it_starts(self):
        proxy = module.ProxySupervisor(None)
        child = Mock(pid=44)
        child.poll.return_value = None
        with patch.object(proxy, 'socket_ready', side_effect=[False, True]), \
             patch.object(module.subprocess, 'Popen', return_value=child) as popen:
            self.assertEqual(proxy.start()['pid'], 44)
            self.assertTrue(proxy.start()['running'])
            popen.assert_called_once()
            self.assertEqual(popen.call_args.args[0], ['/usr/libexec/qmi-proxy', '--no-exit'])
            proxy.stop()
            child.terminate.assert_called_once()
            child.wait.assert_called_once_with(timeout=10)

    def test_existing_proxy_is_not_adopted_or_stopped(self):
        proxy = module.ProxySupervisor(None)
        with patch.object(proxy, 'socket_ready', return_value=True), \
             patch.object(module.subprocess, 'Popen') as popen:
            with self.assertRaisesRegex(RuntimeError, '已有 QMI 代理'):
                proxy.start()
            self.assertFalse(proxy.stop()['running'])
            popen.assert_not_called()

    def test_recovery_restarts_only_running_managed_sigmo(self):
        supervisor, log = Mock(), StringIO()
        user = Mock(pw_uid=1000, pw_gid=1001, pw_name='tester', pw_dir='/home/tester')
        child = Mock(pid=43)
        child.poll.return_value = None
        with patch.object(module.pwd, 'getpwuid', return_value=user):
            sigmo = module.SigmoSupervisor(Path('/opt/sigmo'), 1000, None)
        supervisor.events.return_value = False
        supervisor.ready = True
        module.recover_sigmo(supervisor, sigmo, log)
        supervisor.events.return_value = True
        module.recover_sigmo(supervisor, sigmo, log)
        self.assertFalse(sigmo.recovering)
        sigmo.child = child
        module.recover_sigmo(supervisor, sigmo, log)
        self.assertTrue(sigmo.recovering)
        child.terminate.assert_called_once()
        supervisor.events.return_value = False
        module.recover_sigmo(supervisor, sigmo, log)
        child.terminate.assert_called_once()
        child.poll.return_value = 1
        with patch.object(sigmo, 'start') as start:
            supervisor.ready = False
            module.recover_sigmo(supervisor, sigmo, log)
            start.assert_not_called()
            self.assertTrue(sigmo.recovering)
            supervisor.ready = True
            module.recover_sigmo(supervisor, sigmo, log)
        start.assert_called_once()
        self.assertFalse(sigmo.recovering)
        self.assertIn('已重启', log.getvalue())

    def test_manual_stop_cancels_pending_recovery(self):
        user = Mock(pw_uid=1000, pw_gid=1001, pw_name='tester', pw_dir='/home/tester')
        with patch.object(module.pwd, 'getpwuid', return_value=user):
            sigmo = module.SigmoSupervisor(Path('/opt/sigmo'), 1000, None)
        sigmo.child = Mock(pid=43)
        sigmo.child.poll.return_value = None
        sigmo.begin_recovery()
        sigmo.stop()
        self.assertFalse(sigmo.recovering)
        sigmo.child.poll.return_value = 0
        with patch.object(sigmo, 'start') as start:
            self.assertFalse(sigmo.finish_recovery())
        start.assert_not_called()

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

    def test_manual_restart_does_not_restart_sigmo_started_after_bridge_restart(self):
        child = Mock(pid=42)
        child.poll.return_value = None
        with patch.object(module.subprocess, 'Popen', return_value=child):
            supervisor = module.Supervisor(Path('/bridge'), '3-4', None)
            self.addCleanup(os.close, supervisor.event_read)
            self.addCleanup(os.close, supervisor.event_write)
            supervisor.start()
            os.write(supervisor.event_write, b'ready\n')
            sigmo = Mock()
            sigmo.status.return_value = {'running': False}
            module.restart_bridge(supervisor, sigmo)
            sigmo.status.return_value = {'running': True}
            os.write(supervisor.event_write, b'ready\n')
            module.recover_sigmo(supervisor, sigmo, StringIO())
            sigmo.begin_recovery.assert_not_called()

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
            child.wait.assert_called_once_with(timeout=50)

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
