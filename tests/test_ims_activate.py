import unittest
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
        self.contexts = [(SimpleNamespace(cid=2), SimpleNamespace(local='fe80::1'))]

    def test_inactive_context_is_activated_then_discovered(self):
        with (patch('zxic_qmi.ims_activate.subprocess.run', return_value=SimpleNamespace(returncode=0)) as run,
              patch('zxic_qmi.ims_activate.active_runtime_contexts', return_value=self.contexts)):
            self.assertEqual(self.activator.acquire(2), self.contexts)
        self.assertEqual(run.call_count, 2)
        self.assertFalse(self.activator.attempted)

    def test_active_context_is_waited_for_without_activation(self):
        self.at.active = 1
        with (patch('zxic_qmi.ims_activate.subprocess.run') as run,
              patch('zxic_qmi.ims_activate.active_runtime_contexts', return_value=self.contexts)):
            self.assertEqual(self.activator.acquire(), self.contexts)
        run.assert_not_called()

    def test_failed_or_uncertain_request_is_not_repeated(self):
        with patch('zxic_qmi.ims_activate.subprocess.run', side_effect=[None, SimpleNamespace(returncode=4)]) as run:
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
        with (patch('zxic_qmi.ims_activate.subprocess.run', side_effect=[None, SimpleNamespace(returncode=5)]),
              patch('zxic_qmi.ims_activate.active_runtime_contexts', return_value=[]),
              patch('zxic_qmi.ims_activate.time.monotonic', side_effect=[0, 16])):
            with self.assertRaisesRegex(RuntimeError, 'did not become ready'):
                self.activator.acquire()
        self.assertTrue(self.activator.attempted)


if __name__ == '__main__':
    unittest.main()
