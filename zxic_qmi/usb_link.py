"""Prepare the explicitly configured USB Ethernet transport for direct PDP."""
import ipaddress
import json
import logging
import re
import subprocess
import threading
import uuid
from pathlib import Path

from .adb_shell import device_command


class USBLink:
    def __init__(self, device, serial, host, peer, config, sysfs=Path('/sys/bus/usb/devices')):
        self.device, self.serial, self.sysfs = device, serial, sysfs
        self.host = ipaddress.IPv4Interface(f"{host}/{config['prefix']}")
        self.peer = ipaddress.IPv4Interface(f"{peer}/{config['prefix']}")
        if self.host.network != self.peer.network or self.host.ip == self.peer.ip:
            raise ValueError('USB relay addresses must be distinct and in the same subnet')
        self.number = int(config['usb_interface'])
        self.bridge, self.port = config['device_bridge'], config['device_interface']
        if not all(re.fullmatch(r'[A-Za-z0-9_.-]{1,15}', name) for name in (self.bridge, self.port)):
            raise ValueError('invalid device network interface')
        self.profile = None
        self.previous_profile = None
        self.added_address = False
        self.added_port = False
        self.port_was_down = False
        self.bridge_was_down = False
        self.initialized = False
        self.lock = threading.RLock()
        self.adb = ['adb', '-s', serial, 'shell']

    def run(self, command):
        return subprocess.run(command, check=True, capture_output=True, text=True, timeout=10).stdout

    def device_run(self, *args):
        return device_command(self.serial, args, timeout=8)

    def __enter__(self):
        try:
            self.setup()
        except BaseException:
            self.close()
            raise
        return self

    def setup(self):
        with self.lock:
            self._setup()

    def _setup(self):
        interfaces = list((self.sysfs / f'{self.device}:1.{self.number}' / 'net').iterdir())
        if len(interfaces) != 1:
            raise RuntimeError('USB interface does not identify exactly one network device')
        self.interface = interfaces[0].name
        link = self.device_run('ip', '-o', 'link', 'show', self.port)
        master = re.search(r'\bmaster\s+(\S+)', link)
        if master and master.group(1) != self.bridge:
            raise RuntimeError('device USB network interface belongs to another bridge')
        bridge_link = self.device_run('ip', '-o', 'link', 'show', self.bridge)
        device_addresses = self.device_run('ip', '-o', '-4', 'addr', 'show', self.bridge)
        addresses = re.findall(r'\binet\s+(\S+)', device_addresses)
        if addresses and str(self.peer) not in addresses:
            raise RuntimeError('device bridge has a different IPv4 address')
        host_addresses = json.loads(self.run(['ip', '-j', '-4', 'addr', 'show', 'dev', self.interface]))
        host_ips = [a for link in host_addresses for a in link.get('addr_info', []) if a['family'] == 'inet']
        existing = [a for a in host_ips if a['local'] == str(self.host.ip)]
        if existing and existing[0]['prefixlen'] != self.host.network.prefixlen:
            raise RuntimeError('host relay address has a different prefix')
        if not existing:
            if host_ips:
                raise RuntimeError('USB network device already has a different IPv4 address')
            routes = json.loads(self.run(['ip', '-j', '-4', 'route', 'show', 'table', 'all']))
            for route in routes:
                destination = route.get('dst', 'default')
                if destination == 'default' or route.get('dev') == self.interface:
                    continue
                if self.host.network.overlaps(ipaddress.IPv4Network(destination, strict=False)):
                    raise RuntimeError('USB relay subnet conflicts with another route')
            nm = self.run(['nmcli', '-g', 'GENERAL.NM-MANAGED,GENERAL.CON-UUID', 'device', 'show', self.interface]).splitlines()
            if len(nm) < 2 or nm[0] != 'yes':
                raise RuntimeError('USB network device is not managed by NetworkManager')
            current = nm[1] if nm[1] not in ('', '--') else None
            if self.profile and current not in (None, self.profile):
                raise RuntimeError('USB network connection changed since relay setup')
            if not self.profile:
                self.previous_profile = current
        if str(self.peer) not in addresses:
            self.device_run('ip', 'addr', 'add', str(self.peer), 'dev', self.bridge)
            if not self.initialized:
                self.added_address = True
        if not master:
            self.device_run('ip', 'link', 'set', self.port, 'master', self.bridge)
            if not self.initialized:
                self.added_port = True
        if 'UP' not in link.partition('<')[2].partition('>')[0].split(','):
            self.device_run('ip', 'link', 'set', self.port, 'up')
            if not self.initialized:
                self.port_was_down = True
        if 'UP' not in bridge_link.partition('<')[2].partition('>')[0].split(','):
            self.device_run('ip', 'link', 'set', self.bridge, 'up')
            if not self.initialized:
                self.bridge_was_down = True
        if not existing:
            if not self.profile:
                self.profile = str(uuid.uuid4())
                self.run(['nmcli', 'connection', 'add', 'type', 'ethernet', 'ifname', self.interface,
                          'con-name', f'zxic-relay-{self.profile}', 'autoconnect', 'no', 'save', 'no',
                          'ipv4.method', 'manual', 'ipv4.addresses', str(self.host), 'ipv4.never-default', 'yes',
                          'ipv6.method', 'disabled', 'connection.uuid', self.profile])
            self.run(['nmcli', 'connection', 'up', 'uuid', self.profile, 'ifname', self.interface])
        self.initialized = True

    def close(self):
        with self.lock:
            self._close()

    def _close(self):
        if self.profile:
            current = None
            try:
                current = self.run(['nmcli', '-g', 'GENERAL.CON-UUID', 'device', 'show', self.interface]).strip()
            except (OSError, subprocess.SubprocessError) as error:
                logging.warning('cannot inspect USB relay connection during cleanup: %s', error)
            try:
                self.run(['nmcli', 'connection', 'delete', 'uuid', self.profile])
                if current == self.profile and self.previous_profile:
                    self.run(['nmcli', 'connection', 'up', 'uuid', self.previous_profile, 'ifname', self.interface])
            except (OSError, subprocess.SubprocessError) as error:
                logging.warning('USB relay connection cleanup failed: %s', error)
            self.profile = None
        for enabled, command in ((self.bridge_was_down, ('ip', 'link', 'set', self.bridge, 'down')),
                                 (self.port_was_down, ('ip', 'link', 'set', self.port, 'down')),
                                 (self.added_port, ('ip', 'link', 'set', self.port, 'nomaster')),
                                 (self.added_address, ('ip', 'addr', 'del', str(self.peer), 'dev', self.bridge))):
            if enabled:
                try:
                    self.device_run(*command)
                except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                    logging.warning('device USB link cleanup failed: %s', error)

    def __exit__(self, *_):
        self.close()
