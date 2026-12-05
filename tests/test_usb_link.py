import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from zxic_qmi.usb_link import USBLink


class USBLinkTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        (root / '3-4:1.0/net/usb0').mkdir(parents=True)
        self.link = USBLink('3-4', 'serial', '192.168.0.100', '192.168.0.1',
                            {'prefix': 24, 'usb_interface': 0, 'device_bridge': 'br0',
                             'device_interface': 'usblan0'}, root)
        self.commands = []
        self.addresses = [{'family': 'inet', 'local': '192.168.0.100', 'prefixlen': 24}]
        self.device_address = '13: br0 inet 192.168.0.1/24 scope global br0'
        self.port = '14: usblan0: <UP,LOWER_UP> master br0 state UP'
        self.previous = 'old-profile'
        self.current = 'new-profile'

    def run_command(self, command):
        self.commands.append(command)
        if command[:4] == ['ip', '-j', '-4', 'addr']:
            return json.dumps([{'addr_info': self.addresses}])
        if command[:4] == ['ip', '-j', '-4', 'route']:
            return '[]'
        if command[:3] == ['nmcli', '-g', 'GENERAL.NM-MANAGED,GENERAL.CON-UUID']:
            return 'yes\n' + self.previous + '\n'
        if command[:3] == ['nmcli', '-g', 'GENERAL.CON-UUID']:
            return self.current
        return ''

    def device_command(self, *args):
        self.commands.append(list(args))
        if args[-2:] == ('show', 'usblan0'):
            return self.port
        if args[-4:] == ('-4', 'addr', 'show', 'br0'):
            return self.device_address
        if args[-2:] == ('show', 'br0'):
            return '13: br0: <UP,LOWER_UP> state UP'
        return ''

    def test_existing_addresses_and_bridge_are_left_untouched(self):
        with patch.object(self.link, 'run', side_effect=self.run_command), \
             patch.object(self.link, 'device_run', side_effect=self.device_command):
            with self.link:
                self.assertIsNone(self.link.profile)
        self.assertFalse(any(c[:3] == ['nmcli', 'connection', 'add'] for c in self.commands))
        self.assertFalse(any(' set ' in ' '.join(c) or ' add ' in ' '.join(c) for c in self.commands))

    def test_missing_link_is_created_then_prior_connection_restored(self):
        self.addresses = []
        self.device_address = ''
        self.port = '14: usblan0: <BROADCAST> state DOWN'
        with patch.object(self.link, 'run', side_effect=self.run_command), \
             patch.object(self.link, 'device_run', side_effect=self.device_command), \
             patch('zxic_qmi.usb_link.uuid.uuid4', return_value='new-profile'):
            with self.link:
                self.assertEqual(self.link.profile, 'new-profile')
            self.assertIn(['nmcli', 'connection', 'up', 'uuid', 'old-profile', 'ifname', 'usb0'], self.commands)
        calls = [' '.join(c) for c in self.commands]
        self.assertTrue(any('ip link set usblan0 nomaster' in c for c in calls))
        self.assertTrue(any('ip addr del 192.168.0.1/24 dev br0' in c for c in calls))
        self.assertTrue(any(c[:3] == ['nmcli', 'connection', 'add'] and 'save' in c and 'no' in c for c in self.commands))

    def test_never_restores_old_connection_over_a_new_user_connection(self):
        self.addresses = []
        self.current = 'user-profile'
        with patch.object(self.link, 'run', side_effect=self.run_command), \
             patch.object(self.link, 'device_run', side_effect=self.device_command), \
             patch('zxic_qmi.usb_link.uuid.uuid4', return_value='new-profile'):
            with self.link:
                pass
        self.assertNotIn(['nmcli', 'connection', 'up', 'uuid', 'old-profile', 'ifname', 'usb0'], self.commands)

    def test_missing_address_reuses_owned_connection(self):
        self.addresses = []
        with patch.object(self.link, 'run', side_effect=self.run_command), \
             patch.object(self.link, 'device_run', side_effect=self.device_command), \
             patch('zxic_qmi.usb_link.uuid.uuid4', return_value='new-profile'):
            with self.link:
                self.previous = 'new-profile'
                self.link.setup()
                adds = [c for c in self.commands if c[:3] == ['nmcli', 'connection', 'add']]
                self.assertEqual(len(adds), 1)
                self.assertEqual(self.link.previous_profile, 'old-profile')
                self.assertEqual(self.commands.count(
                    ['nmcli', 'connection', 'up', 'uuid', 'new-profile', 'ifname', 'usb0']), 2)

    def test_missing_address_does_not_replace_new_connection(self):
        self.addresses = []
        with patch.object(self.link, 'run', side_effect=self.run_command), \
             patch.object(self.link, 'device_run', side_effect=self.device_command), \
             patch('zxic_qmi.usb_link.uuid.uuid4', return_value='new-profile'):
            with self.link:
                self.previous = 'user-profile'
                with self.assertRaisesRegex(RuntimeError, 'connection changed'):
                    self.link.setup()

    def test_device_bridge_is_repaired_on_next_setup(self):
        with patch.object(self.link, 'run', side_effect=self.run_command), \
             patch.object(self.link, 'device_run', side_effect=self.device_command):
            with self.link:
                self.device_address = ''
                self.port = '14: usblan0: <BROADCAST> state DOWN'
                self.link.setup()
                self.assertIn(['ip', 'addr', 'add', '192.168.0.1/24', 'dev', 'br0'], self.commands)
                self.assertIn(['ip', 'link', 'set', 'usblan0', 'master', 'br0'], self.commands)
                self.assertIn(['ip', 'link', 'set', 'usblan0', 'up'], self.commands)
            self.assertNotIn(['ip', 'addr', 'del', '192.168.0.1/24', 'dev', 'br0'], self.commands)
            self.assertNotIn(['ip', 'link', 'set', 'usblan0', 'nomaster'], self.commands)
            self.assertNotIn(['ip', 'link', 'set', 'usblan0', 'down'], self.commands)

    def test_other_bridge_is_not_modified(self):
        self.port = '14: usblan0: <UP> master other0 state UP'
        with patch.object(self.link, 'run', side_effect=self.run_command), \
             patch.object(self.link, 'device_run', side_effect=self.device_command):
            with self.assertRaisesRegex(RuntimeError, 'another bridge'):
                with self.link:
                    pass
        self.assertFalse(any(' set ' in ' '.join(c) for c in self.commands))

    def test_overlapping_other_route_prevents_changes(self):
        self.addresses = []
        def command(args):
            if args[:4] == ['ip', '-j', '-4', 'route']:
                return '[{"dst":"192.168.0.0/24","dev":"eth0"}]'
            return self.run_command(args)
        with patch.object(self.link, 'run', side_effect=command), \
             patch.object(self.link, 'device_run', side_effect=self.device_command):
            with self.assertRaisesRegex(RuntimeError, 'conflicts'):
                with self.link:
                    pass
        self.assertFalse(any(' set ' in ' '.join(c) or ' add ' in ' '.join(c) for c in self.commands))



if __name__ == '__main__':
    unittest.main()
