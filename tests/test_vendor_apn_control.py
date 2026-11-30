import unittest
from unittest.mock import Mock

from zxic_qmi.vendor_apn_control import VendorAPNControl
from zxic_qmi.vendor_apn import parse_vendor_apns


def state(records, current='0'):
    values = {'apn_mode': 'manual', 'apn_index': current, 'apn_num_preset': ''}
    for index in range(20):
        v4, v6 = records.get(index, ('', ''))
        values['APN_configtmp' + str(index)] = v4
        values['ipv6_APN_configtmp' + str(index)] = v6
    return values


def entry(name, apn, auth='none', username='', password=''):
    return f'{name}($){apn}($)($)*99#($){auth}($){username}($){password}($)IPv4v6'


class VendorAPNControlTest(unittest.TestCase):
    def test_append_and_delete_last_preserve_existing_records(self):
        control = VendorAPNControl('serial', '192.0.2.1')
        control.login = Mock()
        original = state({0: (entry('old', 'old.example'), '')})
        added = state({0: (entry('old', 'old.example'), ''),
                       1: (entry('new', 'new.example'), entry('new', 'new.example'))})
        control.state = Mock(side_effect=[original, added, added, original])
        control.request = Mock(return_value={'result': 'success'})
        self.assertEqual(control.create('new', 'new.example'), 1)
        params = control.request.call_args.args[0]
        self.assertEqual((params['index'], params['wan_apn'], params['ipv6_wan_apn']),
                         (1, 'new.example', 'new.example'))
        control.delete_last(1, 'new')
        self.assertEqual(control.request.call_args.args[0]['index'], 1)

    def test_rejects_non_last_or_current_entry_before_writing(self):
        control = VendorAPNControl('serial', '192.0.2.1')
        control.login = Mock()
        control.request = Mock()
        a, b = entry('a', 'a.example'), entry('b', 'b.example')
        control.state = Mock(return_value=state({0: (a, a), 1: (b, b)}, current='1'))
        with self.assertRaises(RuntimeError):
            control.delete_last(1, 'b')
        with self.assertRaises(RuntimeError):
            control.delete_last(0, 'a')
        control.request.assert_not_called()

    def test_create_does_not_report_success_for_wrong_readback(self):
        control = VendorAPNControl('serial', '192.0.2.1')
        control.login = Mock()
        control.request = Mock(return_value={'result': 'success'})
        a = entry('a', 'a.example')
        wrong = entry('b', 'wrong.example')
        control.state = Mock(side_effect=[state({0: (a, a)}),
                                          state({0: (a, a), 1: (wrong, wrong)})])
        with self.assertRaisesRegex(RuntimeError, 'could not be verified'):
            control.create('b', 'b.example')

    def test_create_checks_pdp_identifier_collision_before_writing(self):
        control = VendorAPNControl('serial', '192.0.2.1')
        control.login = Mock()
        control.request = Mock()
        a = entry('a', 'a.example')
        control.state = Mock(return_value=state({0: (a, a)}))
        with self.assertRaisesRegex(RuntimeError, 'conflicts'):
            control.create('b', 'b.example', {130})
        control.request.assert_not_called()

    def test_authentication_is_written_and_checked_in_both_families(self):
        control = VendorAPNControl('serial', '192.0.2.1')
        control.login = Mock()
        old = entry('old', 'old.example')
        added = entry('new', 'new.example', 'pap', 'alice', 'secret')
        control.state = Mock(side_effect=[state({0: (old, '')}),
                                          state({0: (old, ''), 1: (added, added)})])
        control.request = Mock(return_value={'result': 'success'})
        self.assertEqual(control.create('new', 'new.example', (), 'pap', 'alice', 'secret'), 1)
        params = control.request.call_args.args[0]
        self.assertEqual((params['ppp_auth_mode'], params['ipv6_ppp_auth_mode'],
                          params['ppp_username'], params['ipv6_ppp_passtmp']),
                         ('pap', 'pap', 'alice', 'secret'))

    def test_credentials_are_bound_to_the_requested_profile(self):
        control = VendorAPNControl('serial', '192.0.2.1')
        control.login = Mock()
        item, = parse_vendor_apns({'APN_config1': entry('new', 'new.example', 'pap', 'alice', 'encrypted')})
        current = entry('new', 'new.example', 'pap', 'alice', 'secret')
        control.state = Mock(return_value=state({1: (current, current)}))
        self.assertEqual(control.credentials(item), 'secret')
        control.state.return_value = state({1: (entry('different', 'new.example', 'pap', 'alice', 'secret'), current)})
        with self.assertRaisesRegex(RuntimeError, 'do not match'):
            control.credentials(item)

    def test_create_single_stack_writes_only_its_address_family(self):
        for pdp, active in (('IP', 0), ('IPv6', 1)):
            with self.subTest(pdp=pdp):
                control = VendorAPNControl('serial', '192.0.2.1')
                control.login = Mock()
                old = entry('old', 'old.example')
                single = f'new($)new.example($)($)*99#($)none($)($)($){pdp}'
                placeholder = 'new($)($)($)($)($)($)($)'
                pair = (single, placeholder) if active == 0 else (placeholder, single)
                control.state = Mock(side_effect=[state({0: (old, '')}), state({0: (old, ''), 1: pair})])
                control.request = Mock(return_value={'result': 'success'})
                self.assertEqual(control.create('new', 'new.example', pdp_type=pdp), 1)
                values = control.request.call_args.args[0]
                self.assertEqual('wan_apn' in values, active == 0)
                self.assertEqual('ipv6_wan_apn' in values, active == 1)

    def test_modify_preserves_password_and_dns(self):
        control = VendorAPNControl('serial', '192.0.2.1')
        control.login = Mock()
        original = entry('test', 'old.example', 'pap', 'alice', 'secret') + '($)auto($)($)manual($)1.1.1.1($)8.8.8.8($)'
        original6 = entry('test', 'old.example', 'pap', 'alice', 'secret') + '($)auto($)($)($)($)($)'
        changed = original.replace('old.example', 'new.example')
        changed6 = original6.replace('old.example', 'new.example')
        control.state = Mock(side_effect=[state({1: (original, original6)}), state({1: (changed, changed6)})])
        control.request = Mock(return_value={'result': 'success'})
        item, = parse_vendor_apns({'APN_config1': original})
        control.update(item, {'apn': 'new.example'})
        values = control.request.call_args.args[0]
        self.assertEqual((values['ppp_passtmp'], values['ipv6_ppp_passtmp'], values['dns_mode'],
                          values['prefer_dns_manual'], values['standby_dns_manual']),
                         ('secret', 'secret', 'manual', '1.1.1.1', '8.8.8.8'))

    def test_modify_rejects_current_profile_before_write(self):
        control = VendorAPNControl('serial', '192.0.2.1')
        control.login = Mock()
        control.request = Mock()
        record = entry('test', 'old.example') + '($)auto($)($)auto($)($)($)'
        control.state = Mock(return_value=state({1: (record, record)}, current='1'))
        item, = parse_vendor_apns({'APN_config1': record})
        with self.assertRaisesRegex(RuntimeError, 'default APN'):
            control.update(item, {'apn': 'new.example'})
        control.request.assert_not_called()

    def test_modify_does_not_discard_single_stack_dns(self):
        control = VendorAPNControl('serial', '192.0.2.1')
        control.login = Mock()
        control.request = Mock()
        active = 'test($)old.example($)($)*99#($)none($)($)($)IP($)auto($)($)manual($)1.1.1.1($)($)'
        placeholder = 'test($)($)($)($)($)($)($)($)($)($)($)($)($)'
        control.state = Mock(return_value=state({1: (active, placeholder)}))
        item, = parse_vendor_apns({'APN_config1': active})
        with self.assertRaisesRegex(RuntimeError, 'DNS settings'):
            control.update(item, {'apn': 'new.example'})
        control.request.assert_not_called()

    def test_set_default_confirms_target_and_result(self):
        control = VendorAPNControl('serial', '192.0.2.1')
        control.login = Mock()
        record = entry('target', 'web') + '($)auto($)($)auto($)($)($)'
        old = state({1: (record, record)}, current='0')
        new = state({1: (record, record)}, current='1')
        control.state = Mock(side_effect=[old, new])
        control.request = Mock(return_value={'result': 'success'})
        item, = parse_vendor_apns({'APN_config1': record})
        control.set_default(item)
        self.assertEqual(control.request.call_args.args[0]['index'], 1)
        self.assertEqual(control.request.call_args.args[0]['apn_action'], 'set_default')


if __name__ == '__main__':
    unittest.main()
