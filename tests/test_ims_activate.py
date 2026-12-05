import unittest
import ipaddress
from types import SimpleNamespace
from unittest.mock import patch

from zxic_qmi.ims_activate import IMSActivator


class AT:
    def __init__(self, active):
        self.active = active

    def at(self, command):
        if command == 'AT+CGDCONT?':
            return '+CGDCONT: 2,"IPV4V6","ims"\r\nOK'
        if command == 'AT+CGACT?':
            return f'+CGACT: 2,{self.active}\r\nOK'
        raise AssertionError(command)


class IMSActivatorTests(unittest.TestCase):
    def setUp(self):
        self.at = AT(0)
        self.activator = IMSActivator(self.at, 'device')
        self.contexts = [(SimpleNamespace(cid=2), SimpleNamespace(local='fe80::1', bearer_id=6, apn='ims'))]
        self.address = ipaddress.ip_address('2001:db8::1')

    def test_inactive_context_is_activated_then_discovered(self):
        with (patch('zxic_qmi.ims_activate.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='ZXIC_ACTIVATE_STATUS:0\r\n')) as run,
              patch('zxic_qmi.ims_activate.active_runtime_contexts', return_value=self.contexts)):
            self.assertEqual(self.activator.acquire(2), self.contexts)
        self.assertEqual(run.call_count, 2)
        self.assertFalse(self.activator.attempted)
        self.assertEqual(self.activator.created[2], self.activator.identity(self.contexts))

    def test_active_context_is_waited_for_without_activation(self):
        self.at.active = 1
        with (patch('zxic_qmi.ims_activate.subprocess.run') as run,
              patch('zxic_qmi.ims_activate.active_runtime_contexts', return_value=self.contexts)):
            self.assertEqual(self.activator.acquire(), self.contexts)
        run.assert_not_called()

    def test_failed_or_uncertain_request_is_not_repeated(self):
        with patch('zxic_qmi.ims_activate.subprocess.run', side_effect=[None, SimpleNamespace(returncode=0, stdout='ZXIC_ACTIVATE_STATUS:4\r\n')]) as run:
            with self.assertRaisesRegex(RuntimeError, 'request failed'):
                self.activator.acquire()
            with self.assertRaisesRegex(RuntimeError, 'already attempted'):
                self.activator.acquire()
        self.assertEqual(run.call_count, 2)

    def test_mismatched_context_does_not_activate(self):
        with patch('zxic_qmi.ims_activate.subprocess.run') as run:
            with self.assertRaisesRegex(RuntimeError, 'unique IMS PDP'):
                self.activator.acquire(3)
        run.assert_not_called()

    def test_timeout_result_still_requires_actual_pdp(self):
        with (patch('zxic_qmi.ims_activate.subprocess.run', side_effect=[None, SimpleNamespace(returncode=0, stdout='ZXIC_ACTIVATE_STATUS:5\r\n')]),
              patch('zxic_qmi.ims_activate.active_runtime_contexts', return_value=[]),
              patch('zxic_qmi.ims_activate.time.monotonic', side_effect=[0, 16])):
            with self.assertRaisesRegex(RuntimeError, 'did not become ready'):
                self.activator.acquire()
        self.assertTrue(self.activator.attempted)

    def test_missing_remote_status_is_not_treated_as_success(self):
        with (patch('zxic_qmi.ims_activate.subprocess.run', side_effect=[None, SimpleNamespace(returncode=0, stdout='')]),
              patch('zxic_qmi.ims_activate.active_runtime_contexts') as contexts):
            with self.assertRaisesRegex(RuntimeError, 'result unknown'):
                self.activator.acquire()
        self.assertTrue(self.activator.attempted)
        self.assertEqual(self.activator.created, {})
        contexts.assert_not_called()

    def test_remote_timeout_does_not_claim_created_pdp(self):
        with (patch('zxic_qmi.ims_activate.subprocess.run', side_effect=[None, SimpleNamespace(returncode=0, stdout='ZXIC_ACTIVATE_STATUS:5\r\n')]),
              patch('zxic_qmi.ims_activate.active_runtime_contexts', return_value=self.contexts)):
            self.assertEqual(self.activator.acquire(), self.contexts)
        self.assertEqual(self.activator.created, {})

    def test_release_requires_matching_created_context_and_nondefault_interface(self):
        activator = IMSActivator(self.at, 'device', release_on_stop=True)
        activator.created[2] = activator.identity(self.contexts)
        self.at.active = 1
        commands = []
        original = self.at.at

        def at(command, **kwargs):
            commands.append(command)
            if command == 'AT+ZPDPDEACT=2':
                self.at.active = 0
                return 'OK'
            return original(command)

        self.at.at = at
        routes = ['default dev wan1\n', '',
                  'default dev wan2 table 12\ndefault dev wan1\n',
                  '16383: from 2001:db8::1 lookup 12\n']
        with (patch('zxic_qmi.ims_activate.active_runtime_contexts', return_value=self.contexts),
              patch('zxic_qmi.ims_activate.device_command', side_effect=routes)):
            activator.release(2, 'wan2', self.address)
        self.assertIn('AT+ZPDPDEACT=2', commands)
        self.assertNotIn(2, activator.created)

    def test_release_preserves_preexisting_changed_and_default_routed_pdp(self):
        activator = IMSActivator(self.at, 'device', release_on_stop=True)
        self.at.active = 1
        activator.release(2, 'wan2', self.address)
        activator.created[2] = activator.identity(self.contexts)
        with patch('zxic_qmi.ims_activate.active_runtime_contexts', return_value=[]):
            with self.assertRaisesRegex(RuntimeError, 'changed'):
                activator.release(2, 'wan2', self.address)
        activator.created[2] = activator.identity(self.contexts)
        routes = ['default dev wan2\n', '']
        with (patch('zxic_qmi.ims_activate.active_runtime_contexts', return_value=self.contexts),
              patch('zxic_qmi.ims_activate.device_command', side_effect=routes)):
            with self.assertRaisesRegex(RuntimeError, 'default route'):
                activator.release(2, 'wan2', self.address)

    def test_release_rejects_policy_route_for_other_sources(self):
        activator = IMSActivator(self.at, 'device', release_on_stop=True)
        self.at.active = 1
        activator.created[2] = activator.identity(self.contexts)
        routes = ['', '',
                  'default dev wan2 table 12\n',
                  '100: from all lookup 12\n']
        with (patch('zxic_qmi.ims_activate.active_runtime_contexts', return_value=self.contexts),
              patch('zxic_qmi.ims_activate.device_command', side_effect=routes)):
            with self.assertRaisesRegex(RuntimeError, 'shared default route'):
                activator.release(2, 'wan2', self.address)

    def test_release_rejects_another_rule_with_additional_selectors(self):
        activator = IMSActivator(self.at, 'device', release_on_stop=True)
        self.at.active = 1
        activator.created[2] = activator.identity(self.contexts)
        routes = ['', '',
                  'default dev wan2 table 12\n',
                  '100: from 2001:db8::1 lookup 12\n'
                  '101: from all lookup 12 suppress_prefixlength 0\n']
        with (patch('zxic_qmi.ims_activate.active_runtime_contexts', return_value=self.contexts),
              patch('zxic_qmi.ims_activate.device_command', side_effect=routes)):
            with self.assertRaisesRegex(RuntimeError, 'shared default route'):
                activator.release(2, 'wan2', self.address)

    def test_release_preserves_pdp_when_route_query_fails(self):
        activator = IMSActivator(self.at, 'device', release_on_stop=True)
        self.at.active = 1
        activator.created[2] = activator.identity(self.contexts)
        with (patch('zxic_qmi.ims_activate.active_runtime_contexts', return_value=self.contexts),
              patch('zxic_qmi.ims_activate.device_command', side_effect=RuntimeError('device command failed'))):
            with self.assertRaisesRegex(RuntimeError, 'device command failed'):
                activator.release(2, 'wan2', self.address)
        self.assertIn(2, activator.created)
        self.assertEqual(self.at.active, 1)

    def test_uncertain_release_is_not_repeated_and_can_be_reconciled(self):
        activator = IMSActivator(self.at, 'device', release_on_stop=True)
        self.at.active = 1
        activator.created[2] = activator.identity(self.contexts)
        original = self.at.at
        calls = []

        def at(command, **kwargs):
            if command == 'AT+ZPDPDEACT=2':
                calls.append(command)
                raise RuntimeError('timeout')
            return original(command)

        self.at.at = at
        with (patch('zxic_qmi.ims_activate.active_runtime_contexts', return_value=self.contexts),
              patch('zxic_qmi.ims_activate.device_command', return_value='')):
            with self.assertRaisesRegex(RuntimeError, 'timeout'):
                activator.release(2, 'wan2', self.address)
            self.assertIn(2, activator.created)
            with self.assertRaisesRegex(RuntimeError, 'outcome is not confirmed'):
                activator.release(2, 'wan2', self.address)
            self.at.active = 0
            activator.release(2, 'wan2', self.address)
        self.assertEqual(len(calls), 1)
        self.assertNotIn(2, activator.created)
        self.assertNotIn(2, activator.release_attempted)


if __name__ == '__main__':
    unittest.main()
