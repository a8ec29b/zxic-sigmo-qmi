import unittest
from types import SimpleNamespace
from unittest.mock import patch

from zxic_qmi.vendor_apn import parse_vendor_apns, read_vendor_apns


class VendorAPNTest(unittest.TestCase):
    def test_persisted_records_keep_vendor_slot_and_family_separate(self):
        profiles = parse_vendor_apns({
            'APN_config6': 'one nz($)web($)($)*99#($)none($)alice($)encrypted($)IPv4v6($)auto',
            'ipv6_APN_config6': 'one nz($)web6($)($)*99#($)pap($)bob($)encrypted($)IPv6($)auto',
            'APN_config7': '',
        })
        self.assertEqual([(p.index, p.family, p.name, p.apn, p.authentication, p.username, p.pdp_type)
                          for p in profiles],
                         [(6, 4, 'one nz', 'web', 'none', 'alice', 'IPv4v6'),
                          (6, 6, 'one nz', 'web6', 'pap', 'bob', 'IPv6')])
        self.assertNotIn('encrypted', repr(profiles))

    def test_read_uses_persisted_nv_values(self):
        output = ('APN_config6=one nz($)web($)($)*99#($)none($)($)cipher($)IPv4v6\r\n'
                  'ipv6_APN_config6=one nz($)web($)($)*99#($)none($)($)cipher($)IPv4v6\r\n'
                  'APN_config7=\r\nipv6_APN_config7=\r\n')
        with patch('zxic_qmi.vendor_apn.subprocess.run', return_value=SimpleNamespace(stdout=output)) as run:
            profiles = read_vendor_apns('device')
        self.assertEqual([(p.index, p.family, p.apn) for p in profiles], [(6, 4, 'web'), (6, 6, 'web')])
        self.assertEqual(run.call_args.args[0][:4], ['adb', '-s', 'device', 'shell'])

    def test_incomplete_record_is_not_silently_interpreted(self):
        with self.assertRaises(ValueError):
            parse_vendor_apns({'APN_config6': 'broken($)web'})


if __name__ == '__main__':
    unittest.main()
