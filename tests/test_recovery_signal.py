import os
import unittest

from zxic_qmi.recovery_signal import RecoverySignal


class RecoverySignalTest(unittest.TestCase):
    def test_recovery_events_are_rate_limited(self):
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        self.addCleanup(os.close, write)
        now = [0]
        signal = RecoverySignal(write, lambda: now[0])
        signal()
        signal()
        signal()
        with self.assertLogs(level='WARNING'):
            signal()
        self.assertEqual(os.read(read, 100), b'lost\nready\n' * 3)
        now[0] = 300
        signal()
        self.assertEqual(os.read(read, 100), b'lost\nready\n')
