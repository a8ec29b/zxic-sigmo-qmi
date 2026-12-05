import ipaddress
import tempfile
import unittest
from unittest.mock import patch

from zxic_qmi.direct_pdp import DirectPDPActivator
from zxic_qmi.usb_at import ATCommandError


class AT:
    def __init__(self):
        self.active = False
        self.commands = []

    def at(self, command, timeout=None):
        self.commands.append(command)
        if command == 'AT+CGDCONT?':
            return '+CGDCONT: 3,"IPV4V6","cmhk"\r\nOK\r\n'
        if command == 'AT+CGACT?':
            return f'+CGACT: 3,{int(self.active)}\r\nOK\r\n'
        if command == 'AT+CGACT=1,3':
            self.active = True
            return 'OK'
        if command == 'AT+CGACT=0,3':
            self.active = False
            return 'OK'
        if command == 'AT+CGCONTRDP=3':
            return '+CGCONTRDP: 3,6,"cmhk","10.1.2.3.255.0.0.0",,"8.8.8.8"\r\nOK'
        raise AssertionError(command)


class DirectPDPTest(unittest.TestCase):
    def setUp(self):
        self.at = AT()
        self.activator = DirectPDPActivator(self.at, 'serial', {'3': 'wan3'})
        self.address = False
        self.up = False
        self.shared = False
        self.actions = []

    def device(self, *args):
        self.actions.append(args)
        if args == ('ip', '-o', 'link', 'show', 'wan3'):
            return '7: wan3: <BROADCAST,MULTICAST,NOARP' + (',UP' if self.up else '') + '> state DOWN'
        if args == ('ip', '-o', 'addr', 'show', 'dev', 'wan3'):
            return '7: wan3 inet 10.1.2.3/24 scope global wan3' if self.address else '7: wan3'
        if args[1:4] == ('-4', 'route', 'show') or args[1:4] == ('-6', 'route', 'show'):
            return 'default dev wan3' if self.shared else ''
        if args[1:3] in (('-4', 'rule'), ('-6', 'rule')):
            return ''
        if args[:3] == ('ip', 'addr', 'add'):
            self.address = True
        elif args[:3] == ('ip', 'addr', 'del'):
            self.address = False
        elif args == ('ip', 'link', 'set', 'wan3', 'up'):
            self.up = True
        elif args == ('ip', 'link', 'set', 'wan3', 'down'):
            self.up = False
        else:
            raise AssertionError(args)
        return ''

    def test_activate_and_release_preserves_predefined_context(self):
        with patch.object(self.activator, 'device', side_effect=self.device):
            contexts = self.activator.acquire_data('cmhk', family=4)
            self.assertEqual(contexts[0][1].local, ipaddress.ip_address('10.1.2.3'))
            self.assertTrue(self.address and self.up and self.at.active)
            self.activator.release(3, 'wan3', contexts[0][1].local)
        self.assertFalse(self.address or self.up or self.at.active)
        self.assertEqual(self.activator.created, {})
        self.assertNotIn('AT+CGDCONT=3', self.at.commands)

    def test_unspecified_data_family_uses_available_ipv4(self):
        with patch.object(self.activator, 'device', side_effect=self.device):
            contexts = self.activator.acquire_data('cmhk')
            self.assertEqual(contexts[0][1].local, ipaddress.IPv4Address('10.1.2.3'))
            self.assertTrue(self.address and self.up and self.at.active)
            self.activator.release(3, 'wan3', contexts[0][1].local)
        self.assertFalse(self.address or self.up or self.at.active)

    def test_authentication_lifecycle_and_dual_stack_consistency(self):
        class AuthAT(AT):
            def __init__(self):
                super().__init__()
                self.auth = False

            def at(self, command, timeout=None):
                if command == 'AT+CGSN':
                    return '+CGSN: 123456789012345\r\nOK\r\n'
                if command == 'AT+ZGPCOAUTH?':
                    return ('+ZGPCOAUTH: 3,"user",3\r\n' if self.auth else '') + 'OK\r\n'
                if command == 'AT+ZGPCOAUTH=3,"user","secret",3':
                    self.commands.append(command)
                    self.auth = True
                    return 'OK\r\n'
                if command == 'AT+ZGPCOAUTH=3':
                    self.commands.append(command)
                    self.auth = False
                    return 'OK\r\n'
                return super().at(command, timeout)

        at = AuthAT()
        with tempfile.TemporaryDirectory() as directory:
            activator = DirectPDPActivator(at, 'serial', {'3': 'wan3'}, profile_db=directory + '/profiles.db')
            with patch.object(activator, 'device', side_effect=self.device):
                auth = (3, 'user', 'secret')
                contexts = activator.acquire_data('cmhk', family=4, authentication=auth)
                self.assertTrue(at.auth)
                activator.check_authentication(contexts, auth)
                with self.assertRaisesRegex(RuntimeError, 'differs'):
                    activator.check_authentication(contexts, (3, 'user', 'other'))
                activator.release(3, 'wan3', contexts[0][1].local)
                self.assertFalse(at.auth)
                self.assertEqual(activator.pending_profiles(), set())

    def test_existing_authentication_is_never_overwritten(self):
        original = self.at.at
        def at(command, timeout=None):
            if command == 'AT+CGSN':
                return '+CGSN: 123456789012345\r\nOK\r\n'
            if command == 'AT+ZGPCOAUTH?':
                return '+ZGPCOAUTH: 3,"existing",1\r\nOK\r\n'
            return original(command, timeout)
        with tempfile.TemporaryDirectory() as directory:
            activator = DirectPDPActivator(self.at, 'serial', {'3': 'wan3'}, profile_db=directory + '/profiles.db')
            with patch.object(self.at, 'at', side_effect=at), patch.object(activator, 'device', side_effect=self.device):
                with self.assertRaisesRegex(RuntimeError, 'cannot be restored'):
                    activator.acquire_data('cmhk', family=4, authentication=(3, 'user', 'secret'))
                self.assertEqual(activator.pending_profiles(), set())
        self.assertFalse(self.at.active)

    def test_auth_write_timeout_leaves_persistent_pending_without_secret(self):
        original = self.at.at
        def at(command, timeout=None):
            if command == 'AT+CGSN':
                return '+CGSN: 123456789012345\r\nOK\r\n'
            if command == 'AT+ZGPCOAUTH?':
                return 'OK\r\n'
            if command.startswith('AT+ZGPCOAUTH=3,'):
                raise RuntimeError(command)
            return original(command, timeout)
        with tempfile.TemporaryDirectory() as directory:
            database = directory + '/profiles.db'
            activator = DirectPDPActivator(self.at, 'serial', {'3': 'wan3'}, profile_db=database)
            with patch.object(self.at, 'at', side_effect=at), patch.object(activator, 'device', side_effect=self.device):
                with self.assertRaises(RuntimeError) as error:
                    activator.acquire_data('cmhk', family=4, authentication=(3, 'user', 'secret'))
                self.assertNotIn('secret', str(error.exception))
                restarted = DirectPDPActivator(self.at, 'serial', {'3': 'wan3'}, profile_db=database)
                self.assertEqual(restarted.pending_profiles(), {3})
            with open(database, 'rb') as file:
                self.assertNotIn(b'secret', file.read())
        self.assertFalse(self.at.active)

    def test_changed_authentication_is_not_cleared(self):
        activator = DirectPDPActivator(self.at, 'serial', {'3': 'wan3'})
        activator.auth_owned[3] = (3, 'user', 'secret')
        with patch.object(activator, '_authentication', return_value={3: (1, 'other')}):
            with self.assertRaisesRegex(RuntimeError, 'changed'):
                activator._clear_authentication(3)
        self.assertIn(3, activator.auth_owned)
        self.assertNotIn('AT+ZGPCOAUTH=3', self.at.commands)

    def test_ipv6_activation_and_release(self):
        self._check_ipv6_activation()

    def test_ipv6_discovery_failure_releases_owned_pdp(self):
        self._check_ipv6_activation(fail=True)

    def test_ims_unspecified_family_uses_available_ipv6(self):
        self._check_ipv6_activation(ims=True)

    def test_data_unspecified_family_uses_available_ipv6(self):
        self._check_ipv6_activation(automatic=True)

    def test_ipv6_address_timeout_after_success_is_cleaned(self):
        self._check_ipv6_activation(fail='address')

    def _check_ipv6_activation(self, fail=False, ims=False, automatic=False):
        original = self.at.at
        addresses = set()
        def at(command, timeout=None):
            if command == 'AT+CGCONTRDP=3':
                return '+CGCONTRDP: 3,6,"' + ('ims' if ims else 'cmhk') + '","fe80::1234",,"2409:8034:2000::4"\r\nOK'
            result = original(command, timeout)
            return result.replace('cmhk', 'ims') if ims else result
        def device(*args):
            if args == ('ip', '-o', 'addr', 'show', 'dev', 'wan3'):
                return '\n'.join(f'7: wan3 inet6 {a} scope global' for a in addresses)
            if args[:4] == ('ip', '-6', 'addr', 'add'):
                addresses.add(args[4])
                if fail == 'address' and args[4].startswith('2409:'):
                    raise TimeoutError('address add result lost')
                return ''
            if args[:4] == ('ip', '-6', 'addr', 'del'):
                addresses.remove(args[4]); return ''
            return self.device(*args)
        result = ipaddress.IPv6Network('2409:8934:4c8:104::/64')
        probe = RuntimeError('no RA') if fail is True else result
        with patch.object(self.at, 'at', side_effect=at), \
             patch.object(self.activator, 'device', side_effect=device), \
             patch('zxic_qmi.direct_pdp.discover_prefix', side_effect=probe if fail is True else None,
                   return_value=None if fail is True else probe):
            if fail:
                with self.assertRaisesRegex((RuntimeError, TimeoutError), 'no RA|result lost'):
                    self.activator.acquire_data('cmhk', family=6)
            else:
                contexts = (self.activator.acquire_ims(3, None) if ims else
                            self.activator.acquire_data('cmhk', family=None if automatic else 6))
                self.assertEqual(contexts[0][1].local, ipaddress.IPv6Address('fe80::1234'))
                self.assertIn('2409:8934:4c8:104::1234/126', addresses)
                self.activator.release(3, 'wan3', ipaddress.IPv6Address('2409:8934:4c8:104::1234'))
        self.assertFalse(self.at.active or self.up or addresses)
        self.assertEqual(self.activator.created, {})
        self.assertEqual(self.activator.ipv6_owned, {})

    def test_second_ipv6_family_shares_owned_ipv4_pdp(self):
        original = self.at.at
        addresses = set()
        def at(command, timeout=None):
            result = original(command, timeout)
            if command == 'AT+CGCONTRDP=3':
                result = result.replace('\r\nOK', '\r\n+CGCONTRDP: 3,6,"cmhk","fe80::1234"\r\nOK')
            return result
        def device(*args):
            if args == ('ip', '-o', 'addr', 'show', 'dev', 'wan3'):
                result = self.device(*args)
                return result + ''.join(f'\n7: wan3 inet6 {a} scope global' for a in addresses)
            if args[:4] == ('ip', '-6', 'addr', 'add'):
                addresses.add(args[4]); return ''
            if args[:4] == ('ip', '-6', 'addr', 'del'):
                addresses.remove(args[4]); return ''
            return self.device(*args)
        with patch.object(self.at, 'at', side_effect=at), \
             patch.object(self.activator, 'device', side_effect=device), \
             patch('zxic_qmi.direct_pdp.discover_prefix', return_value=ipaddress.IPv6Network('2409:8934:4c8:104::/64')):
            self.activator.acquire_data('cmhk', family=4)
            from zxic_qmi.pdp import active_runtime_contexts
            contexts = active_runtime_contexts(self.at, 'cmhk')
            self.activator.prepare_family(contexts, 6)
            self.assertTrue(self.at.active and self.address and self.up)
            self.assertIn('2409:8934:4c8:104::1234/126', addresses)
            self.activator.release(3, 'wan3', ipaddress.IPv6Address('2409:8934:4c8:104::1234'))
        self.assertFalse(self.at.active or self.address or self.up or addresses)

    def test_second_ipv4_family_shares_owned_ipv6_pdp(self):
        original = self.at.at
        addresses = set()
        def at(command, timeout=None):
            result = original(command, timeout)
            if command == 'AT+CGCONTRDP=3':
                result = result.replace('\r\nOK', '\r\n+CGCONTRDP: 3,6,"cmhk","fe80::1234"\r\nOK')
            return result
        def device(*args):
            if args == ('ip', '-o', 'addr', 'show', 'dev', 'wan3'):
                return self.device(*args) + ''.join(f'\n7: wan3 inet6 {a}' for a in addresses)
            if args[:4] == ('ip', '-6', 'addr', 'add'):
                addresses.add(args[4]); return ''
            if args[:4] == ('ip', '-6', 'addr', 'del'):
                addresses.remove(args[4]); return ''
            return self.device(*args)
        with patch.object(self.at, 'at', side_effect=at), \
             patch.object(self.activator, 'device', side_effect=device), \
             patch('zxic_qmi.direct_pdp.discover_prefix', return_value=ipaddress.IPv6Network('2409:8934:4c8:104::/64')):
            self.activator.acquire_data('cmhk', family=6)
            from zxic_qmi.pdp import active_runtime_contexts
            self.activator.prepare_family(active_runtime_contexts(self.at, 'cmhk'), 4)
            self.assertTrue(self.at.active and self.address and self.up)
            self.activator.release(3, 'wan3', ipaddress.IPv4Address('10.1.2.3'))
        self.assertFalse(self.at.active or self.address or self.up or addresses)

    def test_failed_second_family_preserves_ipv4_session(self):
        original = self.at.at
        addresses = set()
        def at(command, timeout=None):
            result = original(command, timeout)
            if command == 'AT+CGCONTRDP=3':
                result = result.replace('\r\nOK', '\r\n+CGCONTRDP: 3,6,"cmhk","fe80::1234"\r\nOK')
            return result
        def device(*args):
            if args == ('ip', '-o', 'addr', 'show', 'dev', 'wan3'):
                return self.device(*args) + ''.join(f'\n7: wan3 inet6 {a}' for a in addresses)
            if args[:4] == ('ip', '-6', 'addr', 'add'):
                addresses.add(args[4]); return ''
            if args[:4] == ('ip', '-6', 'addr', 'del'):
                addresses.remove(args[4]); return ''
            return self.device(*args)
        with patch.object(self.at, 'at', side_effect=at), \
             patch.object(self.activator, 'device', side_effect=device), \
             patch('zxic_qmi.direct_pdp.discover_prefix', side_effect=RuntimeError('no RA')):
            self.activator.acquire_data('cmhk', family=4)
            from zxic_qmi.pdp import active_runtime_contexts
            with self.assertRaisesRegex(RuntimeError, 'no RA'):
                self.activator.prepare_family(active_runtime_contexts(self.at, 'cmhk'), 6)
            self.assertTrue(self.at.active and self.address and self.up)
            self.assertFalse(addresses)
            self.activator.release(3, 'wan3', ipaddress.IPv4Address('10.1.2.3'))
        self.assertFalse(self.at.active or self.address or self.up)

    def test_failed_second_ipv4_add_cleans_up_and_preserves_ipv6_session(self):
        original = self.at.at
        addresses = set()
        def at(command, timeout=None):
            result = original(command, timeout)
            if command == 'AT+CGCONTRDP=3':
                result = result.replace('\r\nOK', '\r\n+CGCONTRDP: 3,6,"cmhk","fe80::1234"\r\nOK')
            return result
        def device(*args):
            if args == ('ip', '-o', 'addr', 'show', 'dev', 'wan3'):
                return self.device(*args) + ''.join(f'\n7: wan3 inet6 {a}' for a in addresses)
            if args[:4] == ('ip', '-6', 'addr', 'add'):
                addresses.add(args[4]); return ''
            if args[:4] == ('ip', '-6', 'addr', 'del'):
                addresses.remove(args[4]); return ''
            if args[:3] == ('ip', 'addr', 'add'):
                self.address = True
                raise RuntimeError('device command failed')
            return self.device(*args)
        with patch.object(self.at, 'at', side_effect=at), \
             patch.object(self.activator, 'device', side_effect=device), \
             patch('zxic_qmi.direct_pdp.discover_prefix', return_value=ipaddress.IPv6Network('2409:8934:4c8:104::/64')):
            self.activator.acquire_data('cmhk', family=6)
            from zxic_qmi.pdp import active_runtime_contexts
            with self.assertRaisesRegex(RuntimeError, 'device command failed'):
                self.activator.prepare_family(active_runtime_contexts(self.at, 'cmhk'), 4)
            self.assertFalse(self.address)
            self.assertNotIn(3, self.activator.ipv4_owned)
            self.assertTrue(self.at.active and self.up and addresses)
            self.activator.release(3, 'wan3', ipaddress.IPv6Address('2409:8934:4c8:104::1234'))
        self.assertFalse(self.at.active or self.up or addresses)

    def test_active_context_remains_reserved_across_restart_until_release(self):
        original = self.at.at
        self.at.at = lambda command, timeout=None: ('+CGSN: 123456789012345\r\nOK' if command == 'AT+CGSN'
                                                    else original(command, timeout))
        with tempfile.TemporaryDirectory() as directory:
            path = directory + '/profiles.sqlite3'
            activator = DirectPDPActivator(self.at, 'serial', {'3': 'wan3'}, profile_db=path)
            with patch.object(activator, 'device', side_effect=self.device):
                contexts = activator.acquire_data('cmhk', family=4)
                restarted = DirectPDPActivator(self.at, 'serial', {'3': 'wan3'}, profile_db=path)
                self.assertEqual(restarted.pending_profiles(), {3})
                with self.assertRaisesRegex(RuntimeError, 'ownership already recorded'):
                    restarted.acquire_data('cmhk', family=4)
                with self.assertRaisesRegex(RuntimeError, 'unverified prior operation'):
                    restarted.prepare_family(contexts, None)
                activator.prepare_family(contexts, 4)
                activator.release(3, 'wan3', contexts[0][1].local)
                self.assertEqual(restarted.pending_profiles(), set())

    def test_reconcile_only_inactive_idle_activation_records(self):
        original = self.at.at
        self.at.at = lambda command, timeout=None: ('+CGSN: 123456789012345\r\nOK' if command == 'AT+CGSN'
                                                    else original(command, timeout))
        for situation in ('idle', 'active', 'link-up', 'relay', 'rule', 'nat-rule', 'modify'):
            with self.subTest(situation=situation), tempfile.TemporaryDirectory() as directory:
                self.at.active = situation == 'active'
                self.up = situation == 'link-up'
                self.address = False
                activator = DirectPDPActivator(self.at, 'serial', {'3': 'wan3'}, profile_db=directory+'/profiles.db')
                activator._begin_profile_change(3, 'modify' if situation == 'modify' else 'activate')
                activator.pending.clear()
                def device(*args):
                    if args == ('ps',):
                        return '/tmp/zxic-ipv6-relay-arm' if situation == 'relay' else ''
                    if args in (('iptables', '-S'), ('ip6tables', '-S')):
                        return '-N ZXIC_IMS_123' if situation == 'rule' else ''
                    if args == ('iptables', '-t', 'nat', '-S'):
                        return '-A POSTROUTING -s 198.18.0.2/32 -o wan3 -j MASQUERADE' if situation == 'nat-rule' else ''
                    return self.device(*args)
                with patch.object(activator, 'device', side_effect=device):
                    activator.reconcile_inactive()
                    self.assertEqual(activator.pending_profiles(), set() if situation == 'idle' else {3})

    def test_ims_uses_existing_definition_and_releases(self):
        original = self.at.at
        def ims_at(command, timeout=None):
            return original(command, timeout).replace('cmhk', 'ims')
        with patch.object(self.at, 'at', side_effect=ims_at), \
             patch.object(self.activator, 'device', side_effect=self.device):
            contexts = self.activator.acquire_ims(3, None)
            self.activator.release(3, 'wan3', contexts[0][1].local)
        self.assertFalse(self.at.active or self.address or self.up)
        self.assertFalse(any(command.startswith('AT+CGDCONT=') for command in self.at.commands))
        with self.assertRaisesRegex(RuntimeError, 'unsupported direct IMS'):
            self.activator.acquire_ims(3, 5)

    def test_shutdown_retry_skips_attached_then_releases_unattached(self):
        with patch.object(self.activator, 'device', side_effect=self.device):
            self.activator.acquire_data('cmhk', family=4)
            self.activator.retry_unattached({3})
            self.assertTrue(self.at.active and self.address)
            self.activator.retry_unattached(set())
        self.assertFalse(self.at.active or self.address or self.up)

    def test_busy_route_prevents_release(self):
        with patch.object(self.activator, 'device', side_effect=self.device):
            self.activator.acquire_data('cmhk', family=4)
            self.shared = True
            with self.assertRaisesRegex(RuntimeError, 'shared default'):
                self.activator.release(3, 'wan3', ipaddress.ip_address('10.1.2.3'))
        self.assertTrue(self.at.active and self.address)

    def test_address_timeout_after_success_is_cleaned(self):
        import subprocess
        def fail_after_add(*args):
            result = self.device(*args)
            if args[:3] == ('ip', 'addr', 'add'):
                raise subprocess.TimeoutExpired('adb', 8)
            return result
        with patch.object(self.activator, 'device', side_effect=fail_after_add):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.activator.acquire_data('cmhk', family=4)
        self.assertFalse(self.address or self.up or self.at.active)
        self.assertEqual(self.activator.created, {})
        self.assertEqual(self.activator.pending, set())

    def test_link_timeout_after_success_is_cleaned(self):
        import subprocess
        def fail_after_up(*args):
            result = self.device(*args)
            if args == ('ip', 'link', 'set', 'wan3', 'up'):
                raise subprocess.TimeoutExpired('adb', 8)
            return result
        with patch.object(self.activator, 'device', side_effect=fail_after_up):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.activator.acquire_data('cmhk', family=4)
        self.assertFalse(self.address or self.up or self.at.active)
        self.assertEqual(self.activator.created, {})

    def test_deactivation_timeout_can_be_verified_and_cleanup_retried(self):
        def fail_after_deactivation(command, timeout=None):
            result = AT.at(self.at, command, timeout)
            if command == 'AT+CGACT=0,3':
                raise TimeoutError('response lost')
            return result
        with patch.object(self.activator, 'device', side_effect=self.device):
            self.activator.acquire_data('cmhk', family=4)
            with patch.object(self.at, 'at', side_effect=fail_after_deactivation):
                with self.assertRaises(TimeoutError):
                    self.activator.release(3, 'wan3', ipaddress.ip_address('10.1.2.3'))
            self.activator.release(3, 'wan3', ipaddress.ip_address('10.1.2.3'))
        self.assertFalse(self.address or self.up or self.at.active)
        self.assertEqual(self.activator.created, {})
        self.assertEqual(self.at.commands.count('AT+CGACT=0,3'), 1)

    def test_unknown_activation_result_is_not_retried(self):
        def fail(command, timeout=None):
            if command == 'AT+CGACT=1,3':
                raise TimeoutError('unknown outcome')
            return AT.at(self.at, command, timeout)
        with patch.object(self.activator, 'device', side_effect=self.device), patch.object(self.at, 'at', side_effect=fail):
            with self.assertRaises(TimeoutError):
                self.activator.acquire_data('cmhk', family=4)
            with self.assertRaisesRegex(RuntimeError, 'already recorded'):
                self.activator.acquire_data('cmhk', family=4)

    def test_addressless_activation_is_released_on_timeout(self):
        with patch.object(self.activator, 'device', side_effect=self.device), \
             patch('zxic_qmi.direct_pdp.active_runtime_contexts', return_value=[]), \
             patch('zxic_qmi.direct_pdp.time.monotonic', side_effect=[0, 16]):
            with self.assertRaisesRegex(RuntimeError, 'not confirmed'):
                self.activator.acquire_data('cmhk', family=4)
        self.assertFalse(self.at.active)
        self.assertEqual(self.activator.pending, set())
        self.assertIn('AT+CGACT=0,3', self.at.commands)

    def test_addressless_activation_with_new_route_is_not_released(self):
        def acquire_route(*_args):
            self.shared = True
            return []
        with patch.object(self.activator, 'device', side_effect=self.device), \
             patch('zxic_qmi.direct_pdp.active_runtime_contexts', side_effect=acquire_route), \
             patch('zxic_qmi.direct_pdp.time.monotonic', side_effect=[0, 16]), \
             self.assertLogs(level='WARNING'):
            with self.assertRaisesRegex(RuntimeError, 'not confirmed'):
                self.activator.acquire_data('cmhk', family=4)
        self.assertTrue(self.at.active)
        self.assertEqual(self.activator.pending, {3})
        self.assertNotIn('AT+CGACT=0,3', self.at.commands)

    def test_runtime_query_error_releases_confirmed_unaddressed_pdp(self):
        with patch.object(self.activator, 'device', side_effect=self.device), \
             patch('zxic_qmi.direct_pdp.active_runtime_contexts', side_effect=ATCommandError('not ready')):
            with self.assertRaises(ATCommandError):
                self.activator.acquire_data('cmhk', family=4)
        self.assertFalse(self.at.active)
        self.assertEqual(self.activator.pending, set())

    def test_rejected_activation_can_be_retried_only_after_confirmed_inactive(self):
        def reject(command, timeout=None):
            if command == 'AT+CGACT=1,3':
                raise ATCommandError('CME ERROR')
            return AT.at(self.at, command, timeout)
        with patch.object(self.activator, 'device', side_effect=self.device):
            with patch.object(self.at, 'at', side_effect=reject):
                with self.assertRaises(ATCommandError):
                    self.activator.acquire_data('cmhk', family=4)
            self.assertEqual(self.activator.pending, set())
            self.activator.acquire_data('cmhk', family=4)
            self.activator.release(3, 'wan3', ipaddress.ip_address('10.1.2.3'))

    def test_rejected_activation_with_unknown_activity_remains_pending(self):
        queries = 0
        def reject(command, timeout=None):
            nonlocal queries
            if command == 'AT+CGACT=1,3':
                raise ATCommandError('CME ERROR')
            if command == 'AT+CGACT?':
                queries += 1
                if queries == 2:
                    return 'OK\r\n'
            return AT.at(self.at, command, timeout)
        with patch.object(self.activator, 'device', side_effect=self.device), patch.object(self.at, 'at', side_effect=reject):
            with self.assertRaises(ATCommandError):
                self.activator.acquire_data('cmhk', family=4)
            with self.assertRaisesRegex(RuntimeError, 'already recorded'):
                self.activator.acquire_data('cmhk', family=4)

    def test_activation_timeout_keeps_persistent_record(self):
        original = self.at.at
        def timeout(command, timeout=None):
            if command == 'AT+CGSN':
                return '+CGSN: 123456789012345\r\nOK'
            if command == 'AT+CGACT=1,3':
                raise RuntimeError('device command failed: +ZLTENOCELL')
            return original(command, timeout)
        self.at.at = timeout
        with tempfile.TemporaryDirectory() as directory:
            path = directory + '/profiles.sqlite3'
            first = DirectPDPActivator(self.at, 'serial', {'3': 'wan3'}, profile_db=path)
            with patch.object(first, 'device', side_effect=self.device):
                with self.assertRaisesRegex(RuntimeError, 'ZLTENOCELL'):
                    first.acquire_data('cmhk', family=4)
            restarted = DirectPDPActivator(self.at, 'serial', {'3': 'wan3'}, profile_db=path)
            self.assertEqual(restarted.pending_profiles(), {3})
            with self.assertRaisesRegex(RuntimeError, 'ownership already recorded'):
                restarted.acquire_data('cmhk', family=4)

    def test_rejects_unmapped_or_unsupported_requests(self):
        with self.assertRaises(RuntimeError):
            self.activator.acquire_data('cmhk', family=5)
        with self.assertRaises(RuntimeError):
            self.activator.acquire_data('other', family=4)
        with self.assertRaises(ValueError):
            DirectPDPActivator(self.at, 'serial', {'3': 'wan3;reboot'})

    def test_update_profile_preserves_other_parameters_and_reads_back(self):
        class ProfileAT:
            def __init__(self):
                self.apn = 'cmhk'
                self.commands = []

            def at(self, command):
                self.commands.append(command)
                if command == 'AT+CGACT?':
                    return '+CGACT: 3,0\r\nOK\r\n'
                if command == 'AT+CGDCONT?':
                    return f'+CGDCONT: 3,"IPV4V6","{self.apn}","0.0.0.0",0,0,0,0,1,1\r\nOK\r\n'
                if command == 'AT+CGDCONT=3,"IPV4V6","internet",,0,0,0,0,1,1':
                    self.apn = 'internet'
                    return 'OK\r\n'
                raise AssertionError(command)

        at = ProfileAT()
        DirectPDPActivator(at, 'serial', {'3': 'wan3'}).update_profile(3, 'internet')
        self.assertEqual(at.apn, 'internet')
        self.assertEqual(at.commands[-1], 'AT+CGDCONT?')

    def test_update_profile_rejects_active_context(self):
        self.at.active = True
        with self.assertRaisesRegex(RuntimeError, 'not confirmed inactive'):
            self.activator.update_profile(3, 'internet')
        self.assertEqual(self.at.commands, ['AT+CGACT?'])

    def test_update_profile_detects_changed_extra_parameters(self):
        class ProfileAT:
            def __init__(self):
                self.modified = False

            def at(self, command):
                if command == 'AT+CGACT?':
                    return '+CGACT: 3,0\r\nOK\r\n'
                if command == 'AT+CGDCONT?':
                    apn = 'internet' if self.modified else 'cmhk'
                    extra = '1' if self.modified else '0'
                    return f'+CGDCONT: 3,"IPV4V6","{apn}","0.0.0.0",0,0,0,0,0,{extra}\r\nOK\r\n'
                self.modified = True
                return 'OK\r\n'

        with self.assertRaisesRegex(RuntimeError, 'not confirmed'):
            DirectPDPActivator(ProfileAT(), 'serial', {'3': 'wan3'}).update_profile(3, 'internet')

    def test_create_missing_profile_on_mapped_idle_cid(self):
        class NewProfileAT(AT):
            def __init__(self):
                super().__init__()
                self.defined = False

            def at(self, command, timeout=None):
                if command == 'AT+CGDCONT?':
                    return super().at(command, timeout) if self.defined else '+CGDCONT: 1,"IPV4V6","web"\r\nOK\r\n'
                if command == 'AT+CGDCONT=3,"IPV4V6","cmhk",,0,0,0,0,0,0':
                    self.commands.append(command)
                    self.defined = True
                    return 'OK\r\n'
                return super().at(command, timeout)

        at = NewProfileAT()
        activator = DirectPDPActivator(at, 'serial', {'3': 'wan3'}, create_profiles=True)
        with patch.object(activator, 'device', side_effect=self.device):
            contexts = activator.acquire_data('cmhk', family=4)
            activator.release(3, 'wan3', contexts[0][1].local)
        self.assertTrue(at.defined)
        self.assertIn('AT+CGDCONT=3,"IPV4V6","cmhk",,0,0,0,0,0,0', at.commands)
        self.assertFalse(at.active)

    def test_create_profile_unknown_outcome_is_not_retried(self):
        class UnknownProfileAT(AT):
            def at(self, command, timeout=None):
                if command == 'AT+CGDCONT?':
                    return '+CGDCONT: 1,"IPV4V6","web"\r\nOK\r\n'
                if command.startswith('AT+CGDCONT=3,'):
                    self.commands.append(command)
                    raise TimeoutError('result unknown')
                return super().at(command, timeout)

        at = UnknownProfileAT()
        activator = DirectPDPActivator(at, 'serial', {'3': 'wan3'}, create_profiles=True)
        with patch.object(activator, 'device', side_effect=self.device):
            with self.assertRaises(TimeoutError):
                activator.acquire_data('cmhk', family=4)
            with self.assertRaisesRegex(RuntimeError, 'cannot identify'):
                activator.acquire_data('cmhk', family=4)
        self.assertEqual(sum(command.startswith('AT+CGDCONT=3,') for command in at.commands), 1)

    def test_create_skips_active_undefined_cid(self):
        class ProfileAT(AT):
            def at(self, command, timeout=None):
                self.commands.append(command)
                if command == 'AT+CGDCONT?':
                    return '+CGDCONT: 1,"IPV4V6","web"\r\nOK\r\n'
                if command == 'AT+CGACT?':
                    return '+CGACT: 3,1\r\n+CGACT: 4,0\r\nOK\r\n'
                if command.startswith('AT+CGDCONT=4,'):
                    raise RuntimeError('stop after selection')
                raise AssertionError(command)

        at = ProfileAT()
        activator = DirectPDPActivator(at, 'serial', {'3': 'wan3', '4': 'wan4'}, create_profiles=True)

        def device(*args):
            if args == ('ip', '-o', 'link', 'show', 'wan4'):
                return '8: wan4: <BROADCAST,MULTICAST> state DOWN'
            return ''

        with patch.object(activator, 'device', side_effect=device):
            with self.assertRaisesRegex(RuntimeError, 'stop after selection'):
                activator.acquire_data('cmhk', family=4)
        self.assertIn('AT+CGDCONT=4,"IPV4V6","cmhk",,0,0,0,0,0,0', at.commands)
        self.assertFalse(any(command.startswith('AT+CGDCONT=3,') for command in at.commands))

    def test_profile_write_uncertainty_survives_new_activator(self):
        class UnknownProfileAT(AT):
            def at(self, command, timeout=None):
                if command == 'AT+CGSN':
                    return '+CGSN: 123456789012345\r\nOK'
                if command == 'AT+CGDCONT?':
                    return '+CGDCONT: 1,"IPV4V6","web"\r\nOK'
                if command.startswith('AT+CGDCONT=3,'):
                    self.commands.append(command)
                    raise TimeoutError('result unknown')
                return super().at(command, timeout)

        at = UnknownProfileAT()
        with tempfile.TemporaryDirectory() as directory:
            path = directory + '/profiles.sqlite3'
            first = DirectPDPActivator(at, 'serial', {'3': 'wan3'}, create_profiles=True, profile_db=path)
            with self.assertRaises(TimeoutError):
                first.create_profile('cmhk', 'IPV4V6', 'test')
            restarted = DirectPDPActivator(at, 'serial', {'3': 'wan3'}, create_profiles=True, profile_db=path)
            self.assertEqual(restarted.pending_profiles(), {3})
            with self.assertRaisesRegex(RuntimeError, 'no mapped PDP'):
                restarted.create_profile('cmhk', 'IPV4V6', 'test')
            with self.assertRaisesRegex(RuntimeError, 'not available'):
                restarted.delete_profile(3)
            at_result = at.at
            at.at = lambda command, timeout=None: ('+CGDCONT: 3,"IPV4V6","cmhk"\r\nOK'
                                                    if command == 'AT+CGDCONT?' else at_result(command, timeout))
            with self.assertRaisesRegex(RuntimeError, 'ownership already recorded'):
                restarted.acquire_data('cmhk', family=4)
            self.assertEqual(sum(command.startswith('AT+CGDCONT=3,') for command in at.commands), 1)

    def test_update_authentication_tracks_uncertain_write(self):
        class ProfileAT:
            def __init__(self, fail):
                self.fail = fail
                self.auth = None

            def at(self, command):
                if command == 'AT+CGSN':
                    return '+CGSN: 123456789012345\r\nOK'
                if command == 'AT+CGACT?':
                    return '+CGACT: 3,0\r\nOK'
                if command == 'AT+CGDCONT?':
                    return '+CGDCONT: 3,"IPV4V6","cmhk","0.0.0.0",0,0,0,0,0,0\r\nOK'
                if command == 'AT+ZGPCOAUTH?':
                    return ('+ZGPCOAUTH: 3,"user",1\r\n' if self.auth else '') + 'OK'
                if command == 'AT+ZGPCOAUTH=3,"user","secret",1':
                    self.auth = True
                    if self.fail:
                        raise RuntimeError(command)
                    return 'OK'
                if command == 'AT+ZGPCOAUTH=3,"user","new-secret",1':
                    self.auth = True
                    return 'OK'
                if command == 'AT+ZGPCOAUTH=3':
                    self.auth = False
                    return 'OK'
                raise AssertionError(command)

        for fail in (False, True):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as directory:
                path = directory + '/profiles.sqlite3'
                at = ProfileAT(fail)
                activator = DirectPDPActivator(at, 'serial', {'3': 'wan3'}, profile_db=path)
                if fail:
                    with self.assertRaises(RuntimeError) as error:
                        activator.update_profile(3, authentication=(1, 'user', 'secret'))
                    self.assertNotIn('secret', str(error.exception))
                else:
                    with self.assertRaisesRegex(RuntimeError, 'unavailable'):
                        activator.update_profile(3, authentication=(None, None, 'new-secret'))
                    self.assertEqual(activator.pending_profiles(), set())
                    activator.update_profile(3, authentication=(1, 'user', 'secret'))
                    self.assertTrue(at.auth)
                    activator.update_profile(3, authentication=(None, None, 'new-secret'))
                    self.assertTrue(at.auth)
                    activator.update_profile(3, authentication=(0, '', ''))
                    self.assertFalse(at.auth)
                restarted = DirectPDPActivator(at, 'serial', {'3': 'wan3'}, profile_db=path)
                self.assertEqual(restarted.pending_profiles(), {3} if fail else set())
                with open(path, 'rb') as file:
                    self.assertNotIn(b'secret', file.read())

    def test_create_authenticated_profile_and_track_failed_write(self):
        class ProfileAT:
            def __init__(self, fail=False):
                self.defined = False
                self.auth = False
                self.fail = fail

            def at(self, command):
                if command == 'AT+CGSN':
                    return '+CGSN: 123456789012345\r\nOK'
                if command == 'AT+CGACT?':
                    return '+CGACT: 1,1\r\nOK'
                if command == 'AT+CGDCONT?':
                    return '+CGDCONT: 3,"IPV4V6","cmhk"\r\nOK' if self.defined else 'OK'
                if command == 'AT+ZGPCOAUTH?':
                    return '+ZGPCOAUTH: 3,"user",2\r\nOK' if self.auth else 'OK'
                if command.startswith('AT+CGDCONT=3,'):
                    self.defined = True
                    return 'OK'
                if command == 'AT+ZGPCOAUTH=3,"user","secret",2':
                    self.auth = True
                    if self.fail:
                        raise RuntimeError(command)
                    return 'OK'
                raise AssertionError(command)

        for fail in (False, True):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as directory:
                path = directory + '/profiles.sqlite3'
                at = ProfileAT(fail)
                activator = DirectPDPActivator(at, 'serial', {'3': 'wan3'}, create_profiles=True, profile_db=path)
                if fail:
                    with self.assertRaises(RuntimeError) as error:
                        activator.create_profile('cmhk', 'IPV4V6', authentication=(2, 'user', 'secret'))
                    self.assertNotIn('secret', str(error.exception))
                else:
                    self.assertEqual(activator.create_profile('cmhk', 'IPV4V6', authentication=(2, 'user', 'secret')), 3)
                restarted = DirectPDPActivator(at, 'serial', {'3': 'wan3'}, create_profiles=True, profile_db=path)
                self.assertEqual(restarted.pending_profiles(), {3} if fail else set())
                with open(path, 'rb') as file:
                    self.assertNotIn(b'secret', file.read())

    def test_create_and_delete_inactive_mapped_profile(self):
        class ProfileAT:
            def __init__(self):
                self.defined = False

            def at(self, command):
                if command == 'AT+CGACT?':
                    return '+CGACT: 1,1\r\n' + ('+CGACT: 3,0\r\n' if self.defined else '') + 'OK'
                if command == 'AT+CGDCONT?':
                    return '+CGDCONT: 1,"IPV4V6","web"\r\n' + ('+CGDCONT: 3,"IPV4V6","cmhk"\r\n' if self.defined else '') + 'OK'
                if command == 'AT+CGDCONT=3,"IPV4V6","cmhk",,0,0,0,0,0,0':
                    self.defined = True
                    return 'OK'
                if command == 'AT+CGDCONT=3':
                    self.defined = False
                    return 'OK'
                raise AssertionError(command)

        at = ProfileAT()
        activator = DirectPDPActivator(at, 'serial', {'3': 'wan3'}, create_profiles=True)
        self.assertEqual(activator.create_profile('cmhk', 'IPV4V6'), 3)
        self.assertTrue(at.defined)
        activator.delete_profile(3)
        self.assertFalse(at.defined)
        self.assertEqual(activator.pending, set())

    def test_named_profile_persists_and_is_bound_to_its_definition(self):
        class ProfileAT:
            defined = False
            apn = 'cmhk'
            def at(self, command):
                if command == 'AT+CGSN':
                    return '+CGSN: 123456789012345\r\nOK'
                if command == 'AT+CGACT?':
                    return '+CGACT: 1,1\r\n' + ('+CGACT: 3,0\r\n' if self.defined else '')
                if command == 'AT+CGDCONT?':
                    return ('+CGDCONT: 1,"IPV4V6","web"\r\n' +
                            (f'+CGDCONT: 3,"IPV4V6","{self.apn}","0.0.0.0",0,0,0,0,0,0\r\n' if self.defined else ''))
                if command.startswith('AT+CGDCONT=3,"'):
                    self.apn = command.split('"')[3]
                    self.defined = True
                    return 'OK'
                if command == 'AT+CGDCONT=3':
                    self.defined = False
                    return 'OK'
                raise AssertionError(command)
        from zxic_qmi.pdp import context_definitions
        at = ProfileAT()
        with tempfile.TemporaryDirectory() as directory:
            db = directory + '/profiles.sqlite3'
            activator = DirectPDPActivator(at, 'serial', {'3': 'wan3'}, create_profiles=True, profile_db=db)
            self.assertEqual(activator.create_profile('cmhk', 'IPV4V6', 'wwan-go-3'), 3)
            restarted = DirectPDPActivator(at, 'serial', {'3': 'wan3'}, create_profiles=True, profile_db=db)
            definition = context_definitions(at.at('AT+CGDCONT?'))[1]
            self.assertEqual(restarted.profile_name(definition), 'wwan-go-3')
            restarted.update_profile(3, 'internet')
            definition = context_definitions(at.at('AT+CGDCONT?'))[1]
            self.assertEqual(restarted.profile_name(definition), 'wwan-go-3')
            restarted.update_profile(3, name='renamed')
            self.assertEqual(restarted.profile_name(definition), 'renamed')
            restarted.update_profile(3, name='')
            self.assertEqual(restarted.profile_name(definition), '')
            at.apn = 'external'
            self.assertEqual(restarted.profile_name(context_definitions(at.at('AT+CGDCONT?'))[1]), '')
            at.apn = 'internet'
            restarted.delete_profile(3)
            restarted.create_profile('internet', 'IPV4V6')
            self.assertEqual(restarted.profile_name(context_definitions(at.at('AT+CGDCONT?'))[1]), '')


if __name__ == '__main__':
    unittest.main()
