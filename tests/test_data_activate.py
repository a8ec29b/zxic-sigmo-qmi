import ipaddress
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from zxic_qmi.ims_activate import DataActivator


class AT:
    def __init__(self, ims_active=True):
        self.ims_active = ims_active

    def at(self, command):
        if command == 'AT+CGDCONT?':
            return '+CGDCONT: 1,"IPV4V6","web"\n+CGDCONT: 2,"IPV4V6","ims"\n+CGDCONT: 3,"IPV4V6","cmhk"\nOK'
        if command == 'AT+CGACT?':
            return f'+CGACT: 1,1\n+CGACT: 2,{int(self.ims_active)}\n+CGACT: 3,0\nOK'
        raise AssertionError(command)


class DataActivatorTests(unittest.TestCase):
    def setUp(self):
        self.at = AT()
        self.activator = DataActivator(self.at, 'device', True)
        self.contexts = [(SimpleNamespace(cid=3), SimpleNamespace(
            cid=3, bearer_id=7, apn='cmhk', local=ipaddress.ip_address('10.1.2.3')))]

    def test_records_new_cid_after_confirmed_activation(self):
        result = SimpleNamespace(returncode=0, stdout='ZXIC_ACTIVATE_STATUS:0\n')
        with (patch('zxic_qmi.ims_activate.subprocess.run', return_value=result) as run,
              patch('zxic_qmi.ims_activate.active_runtime_contexts', return_value=self.contexts)):
            self.assertEqual(self.activator.acquire_data('cmhk'), self.contexts)
        self.assertIn('data cmhk;', run.call_args.args[0][-1])
        self.assertEqual(self.activator.created[3], self.activator.identity(self.contexts))
        self.assertFalse(self.activator.data_attempted)

    def test_ipv6_waits_for_requested_family_on_new_context(self):
        ipv6 = (SimpleNamespace(cid=3), SimpleNamespace(
            cid=3, bearer_id=7, apn='cmhk', local=ipaddress.ip_address('fe80::1234')))
        result = SimpleNamespace(returncode=0, stdout='ZXIC_ACTIVATE_STATUS:0\n')
        with (patch('zxic_qmi.ims_activate.subprocess.run', return_value=result),
              patch('zxic_qmi.ims_activate.time.sleep'),
              patch('zxic_qmi.ims_activate.active_runtime_contexts',
                    side_effect=[self.contexts, self.contexts + [ipv6]])):
            contexts = self.activator.acquire_data('cmhk', family=6)
        self.assertEqual(contexts, self.contexts + [ipv6])
        self.assertEqual(self.activator.created[3], self.activator.identity(self.contexts))
        self.assertFalse(self.activator.data_attempted)

    def test_missing_ipv6_releases_owned_ipv4_context(self):
        result = SimpleNamespace(returncode=0, stdout='ZXIC_ACTIVATE_STATUS:0\n')
        def release(cid, contexts):
            self.activator.created.pop(cid)
        with (patch('zxic_qmi.ims_activate.subprocess.run', return_value=result),
              patch('zxic_qmi.ims_activate.active_runtime_contexts', return_value=self.contexts),
              patch('zxic_qmi.ims_activate.time.monotonic', side_effect=[0, 16]),
              patch.object(self.activator, 'release_reservation', side_effect=release) as cleanup):
            with self.assertRaisesRegex(RuntimeError, 'uniquely ready'):
                self.activator.acquire_data('cmhk', family=6)
        cleanup.assert_called_once_with(3, self.contexts)
        self.assertEqual(self.activator.created, {})
        self.assertFalse(self.activator.data_attempted)

    def test_missing_ipv6_retains_uncertain_ownership_if_cleanup_fails(self):
        result = SimpleNamespace(returncode=0, stdout='ZXIC_ACTIVATE_STATUS:0\n')
        with (patch('zxic_qmi.ims_activate.subprocess.run', return_value=result),
              patch('zxic_qmi.ims_activate.active_runtime_contexts', return_value=self.contexts),
              patch('zxic_qmi.ims_activate.time.monotonic', side_effect=[0, 16]),
              patch.object(self.activator, 'release_reservation', side_effect=RuntimeError('no interface')),
              self.assertLogs(level='WARNING')):
            with self.assertRaisesRegex(RuntimeError, 'uniquely ready'):
                self.activator.acquire_data('cmhk', family=6)
        self.assertIn(3, self.activator.created)
        self.assertTrue(self.activator.data_attempted)

    def test_failed_deactivation_does_not_allow_an_automatic_retry(self):
        result = SimpleNamespace(returncode=0, stdout='ZXIC_ACTIVATE_STATUS:0\n')
        def release(cid, contexts):
            self.activator.created.pop(cid)
            raise RuntimeError('deactivation outcome unknown')
        with (patch('zxic_qmi.ims_activate.subprocess.run', return_value=result),
              patch('zxic_qmi.ims_activate.active_runtime_contexts', return_value=self.contexts),
              patch('zxic_qmi.ims_activate.time.monotonic', side_effect=[0, 16]),
              patch.object(self.activator, 'release_reservation', side_effect=release),
              self.assertLogs(level='WARNING')):
            with self.assertRaisesRegex(RuntimeError, 'uniquely ready'):
                self.activator.acquire_data('cmhk', family=6)
        self.assertTrue(self.activator.data_attempted)

    def test_refuses_to_overwrite_inactive_ims_or_request_specific_cid(self):
        with patch('zxic_qmi.ims_activate.subprocess.run') as run:
            self.at.ims_active = False
            with self.assertRaisesRegex(RuntimeError, 'IMS PDP must be active'):
                self.activator.acquire_data('cmhk')
            self.at.ims_active = True
            with self.assertRaisesRegex(RuntimeError, 'specific CID'):
                self.activator.acquire_data('cmhk', 3)
            with self.assertRaises(ValueError):
                self.activator.acquire_data('cmhk;reboot')
        run.assert_not_called()

    def test_uncertain_result_cannot_be_retried_or_claimed(self):
        result = SimpleNamespace(returncode=0, stdout='ZXIC_ACTIVATE_STATUS:5\n')
        with patch('zxic_qmi.ims_activate.subprocess.run', return_value=result) as run:
            with self.assertRaisesRegex(RuntimeError, 'not confirmed'):
                self.activator.acquire_data('cmhk')
            with self.assertRaisesRegex(RuntimeError, 'already attempted'):
                self.activator.acquire_data('cmhk')
        self.assertEqual(run.call_count, 2)
        self.assertEqual(self.activator.created, {})

    def test_existing_active_cid_is_not_claimed(self):
        self.contexts[0][0].cid = 1
        with (patch('zxic_qmi.ims_activate.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='ZXIC_ACTIVATE_STATUS:0\n')),
              patch('zxic_qmi.ims_activate.active_runtime_contexts', return_value=self.contexts),
              patch('zxic_qmi.ims_activate.time.monotonic', side_effect=[0, 16])):
            with self.assertRaisesRegex(RuntimeError, 'uniquely ready'):
                self.activator.acquire_data('cmhk')
        self.assertEqual(self.activator.created, {})

    def test_inactive_ims_can_be_reserved_then_released_after_data_ready(self):
        self.at.ims_active = False
        activator = DataActivator(self.at, 'device', True, reserve_ims=True)
        reservation = [(SimpleNamespace(cid=2), SimpleNamespace(
            cid=2, bearer_id=6, apn='ims', local=ipaddress.ip_address('10.2.3.4')))]

        def acquire(cid):
            self.at.ims_active = True
            activator.created[cid] = activator.identity(reservation)
            return reservation

        result = SimpleNamespace(returncode=0, stdout='ZXIC_ACTIVATE_STATUS:0\n')
        with (patch.object(activator, 'acquire', side_effect=acquire),
              patch.object(activator, 'release_reservation') as release,
              patch('zxic_qmi.ims_activate.subprocess.run', return_value=result),
              patch('zxic_qmi.ims_activate.active_runtime_contexts', return_value=self.contexts)):
            self.assertEqual(activator.acquire_data('cmhk'), self.contexts)
        release.assert_called_once_with(2, reservation)
        self.assertIn(3, activator.created)

    def test_uncertain_data_result_keeps_ims_reservation(self):
        self.at.ims_active = False
        activator = DataActivator(self.at, 'device', True, reserve_ims=True)
        reservation = [(SimpleNamespace(cid=2), SimpleNamespace(
            cid=2, bearer_id=6, apn='ims', local=ipaddress.ip_address('10.2.3.4')))]

        def acquire(cid):
            self.at.ims_active = True
            activator.created[cid] = activator.identity(reservation)
            return reservation

        result = SimpleNamespace(returncode=0, stdout='ZXIC_ACTIVATE_STATUS:5\n')
        with (patch.object(activator, 'acquire', side_effect=acquire),
              patch.object(activator, 'release_reservation') as release,
              patch('zxic_qmi.ims_activate.subprocess.run', return_value=result)):
            with self.assertRaisesRegex(RuntimeError, 'not confirmed'):
                activator.acquire_data('cmhk')
        release.assert_not_called()
        self.assertIn(2, activator.created)

    def test_deploy_failure_releases_reservation_before_data_request(self):
        self.at.ims_active = False
        activator = DataActivator(self.at, 'device', True, reserve_ims=True)
        reservation = [(SimpleNamespace(cid=2), SimpleNamespace(
            cid=2, bearer_id=6, apn='ims', local=ipaddress.ip_address('10.2.3.4')))]

        def acquire(cid):
            self.at.ims_active = True
            activator.created[cid] = activator.identity(reservation)
            return reservation

        with (patch.object(activator, 'acquire', side_effect=acquire),
              patch.object(activator, 'release_reservation') as release,
              patch('zxic_qmi.ims_activate.subprocess.run', side_effect=OSError('deploy failed'))):
            with self.assertRaisesRegex(OSError, 'deploy failed'):
                activator.acquire_data('cmhk')
        release.assert_called_once_with(2, reservation)
        self.assertFalse(activator.data_attempted)


if __name__ == '__main__':
    unittest.main()
