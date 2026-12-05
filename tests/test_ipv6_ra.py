import ipaddress
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from zxic_qmi.ipv6_ra import address_from_prefix, discover_prefix, slaac_prefix


FRAME = bytes.fromhex(
    '426afaa18496426afaa1849686dd6000000000303aff'
    'fe800000000000000000000000000001ff020000000000000000000000000001'
    '860085810040ffff0000000000000000'
    '03044040ffffffffffffffff000000002409893404c801040000000000000000'
)


class RouterAdvertisementTests(unittest.TestCase):
    def test_observed_advertisement(self):
        self.assertEqual(slaac_prefix(FRAME), ipaddress.IPv6Network('2409:8934:4c8:104::/64'))

    def test_combine_prefix_with_modem_identifier(self):
        result = address_from_prefix(slaac_prefix(FRAME), ipaddress.IPv6Address('fe80::18ee:5165:4927:3790'))
        self.assertEqual(str(result), '2409:8934:4c8:104:18ee:5165:4927:3790/126')

    def test_rejects_corrupt_or_truncated_advertisement(self):
        self.assertIsNone(slaac_prefix(FRAME[:-1]))
        altered = bytearray(FRAME)
        altered[-1] ^= 1
        self.assertIsNone(slaac_prefix(bytes(altered)))

    @patch('subprocess.run')
    def test_discovery_validates_frame_and_removes_probe(self, run):
        run.side_effect = [None, SimpleNamespace(stdout=FRAME.hex() + '\n'), None]
        prefix = discover_prefix('serial', 'wan3', ipaddress.IPv6Address('fe80::1234'))
        self.assertEqual(prefix, ipaddress.IPv6Network('2409:8934:4c8:104::/64'))
        self.assertEqual(run.call_args.args[0], ['adb', '-s', 'serial', 'shell', 'rm', '-f',
                                               '/tmp/zxic-ipv6-ra-probe-wan3'])

    @patch('subprocess.run')
    def test_discovery_cleans_up_when_no_prefix_arrives(self, run):
        run.side_effect = [None, SimpleNamespace(stdout=''), None]
        with self.assertRaisesRegex(RuntimeError, 'unique IPv6'):
            discover_prefix('serial', 'wan3', ipaddress.IPv6Address('fe80::1234'))
        self.assertEqual(run.call_count, 3)

    def test_rejects_wrong_hop_limit(self):
        altered = bytearray(FRAME)
        altered[21] = 64
        self.assertIsNone(slaac_prefix(bytes(altered)))


if __name__ == '__main__':
    unittest.main()
