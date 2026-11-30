import unittest
from types import SimpleNamespace
from unittest.mock import patch

from zxic_qmi.vendor_apn import parse_vendor_apns, qmi_vendor_profiles, read_vendor_apns, vendor_families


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
        record = 'one nz($)web($)($)*99#($)none($)($)cipher($)IPv4v6'
        output = ''.join(f'{prefix}{i}={record if i == 6 else ""}\r\n'
                         for i in range(20) for prefix in ('APN_config', 'ipv6_APN_config'))
        with patch('zxic_qmi.vendor_apn.subprocess.run', return_value=SimpleNamespace(stdout=output)) as run:
            profiles = read_vendor_apns('device')
        self.assertEqual([(p.index, p.family, p.apn) for p in profiles], [(6, 4, 'web'), (6, 6, 'web')])
        self.assertEqual(run.call_args.args[0][:4], ['adb', '-s', 'device', 'shell'])

    def test_stable_ids_and_dual_stack_requires_matching_credentials(self):
        v4 = 'one nz($)web($)($)*99#($)none($)($)cipher($)IPv4v6'
        profiles = qmi_vendor_profiles(parse_vendor_apns({'APN_config6': v4, 'ipv6_APN_config6': v4}), {1, 2})
        self.assertEqual(set(profiles), {140, 141})
        self.assertEqual(vendor_families(profiles[140], profiles), {4, 6})
        different = v4.replace('cipher', 'other')
        profiles = qmi_vendor_profiles(parse_vendor_apns({'APN_config6': v4, 'ipv6_APN_config6': different}), set())
        self.assertEqual(vendor_families(profiles[140], profiles), {4})
        self.assertEqual(vendor_families(profiles[141], profiles), {6})
        with self.assertRaisesRegex(RuntimeError, 'conflicts'):
            qmi_vendor_profiles(list(profiles.values()), {140})

    def test_incomplete_record_is_not_silently_interpreted(self):
        with self.assertRaises(ValueError):
            parse_vendor_apns({'APN_config6': 'broken($)web'})

    def test_single_stack_placeholder_is_not_a_profile(self):
        placeholder = 'test($)($)($)($)($)($)cipher($)'
        for family, pdp in ((4, 'IP'), (6, 'IPv6')):
            active = f'test($)web($)($)*99#($)none($)($)cipher($){pdp}'
            profiles = parse_vendor_apns({'APN_config1': active if family == 4 else placeholder,
                                          'ipv6_APN_config1': active if family == 6 else placeholder})
            self.assertEqual([(p.family, p.apn) for p in profiles], [(family, 'web')])


if __name__ == '__main__':
    unittest.main()
