"""Experimental ADB transport for an already-active PDP."""
import ipaddress
import logging
from pathlib import Path
import shlex
import socket
import subprocess
import threading
import time

from .l3_relay import Heartbeat, handshake
from .qmap_router import QmapRouterPool
from .pdp import active_runtime_contexts, ipv4_interface, ipv6_default_interfaces, ipv6_interfaces


def network_in_routes(network, routes):
    for line in routes.splitlines():
        fields = line.split()
        if not fields or fields[0] == 'default':
            continue
        destination = fields[1] if fields[0] in ('local', 'broadcast', 'unreachable', 'prohibit', 'blackhole') and len(fields) > 1 else fields[0]
        try:
            route = ipaddress.ip_network(destination, strict=False)
        except ValueError:
            continue
        if route.version == 4 and route.prefixlen and network.overlaps(route):
            return True
    return False


class RelayResources:
    def __init__(self, base_port):
        self.base_port = int(base_port)
        self.lock = threading.Lock()
        self.ports = set()
        self.contexts = set()
        self.addresses = set()

    def reserve(self, cid, address):
        with self.lock:
            key = cid, address.version
            if key in self.contexts or address in self.addresses:
                raise RuntimeError('IMS PDP or address already used by a relay')
            port = next((p for p in range(self.base_port, 65536) if p not in self.ports), None)
            if port is None:
                raise RuntimeError('no relay UDP port available')
            self.ports.add(port)
            self.contexts.add(key)
            self.addresses.add(address)
            return port

    def release(self, cid, address, port):
        with self.lock:
            self.ports.remove(port)
            self.contexts.remove((cid, address.version))
            self.addresses.remove(address)


class IMSRelay:
    def __init__(self, at, serial, host, peer, port, data='/dev/zxic-ip-bridge', router_pool=None, resources=None, activator=None, shared_ipv4=None):
        self.at = at
        self.adb = ['adb', '-s', serial]
        self.serial = serial
        self.host = str(ipaddress.IPv4Address(host))
        self.peer = str(ipaddress.IPv4Address(peer))
        self.port = int(port)
        self.router_pool = router_pool or QmapRouterPool(data)
        self.resources = resources or RelayResources(port)
        self.activator = activator
        self.shared_network = ipaddress.IPv4Network(shared_ipv4) if shared_ipv4 else None
        if self.shared_network and self.shared_network.prefixlen != 30:
            raise ValueError('shared IPv4 network must be a /30')
        self.shared_ipv4 = False
        self.running = False
        self.error = None
        self.statistics = (0, 0, 0, 0)
        self.stop_event = threading.Event()
        self.start_cleanup_complete = False

    def start(self, mux, cid=None, family=6, apn='ims'):
        if self.shared_network and apn.casefold() != 'ims' and family == 4:
            return self.start_shared_ipv4(mux, cid, apn)
        contexts = active_runtime_contexts(self.at, apn)
        activated_data = False
        if cid is not None:
            contexts = [(definition, context) for definition, context in contexts if definition.cid == cid]
        if (self.activator is not None and apn.casefold() == 'ims' and
                not any(context.local is not None for _, context in contexts)):
            self.check_host_address()
            direct_ims = getattr(self.activator, 'acquire_ims', None)
            if direct_ims is not None:
                contexts = direct_ims(cid, family)
                activated_data = True
            else:
                contexts = self.activator.acquire(cid)
        elif (self.activator is not None and apn.casefold() != 'ims' and
              hasattr(self.activator, 'acquire_data') and
              not any(context.local is not None for _, context in contexts)):
            self.check_host_address()
            contexts = self.activator.acquire_data(apn, cid, family)
            activated_data = True
        try:
            prepare = getattr(self.activator, 'prepare_family', None)
            if prepare is not None and not activated_data:
                prepare(contexts, family)
            if len({definition.cid for definition, _ in contexts}) != 1:
                raise RuntimeError('expected one active IMS PDP')
            if family not in (None, 4, 6):
                raise ValueError('invalid IP family')
            matches = []
            for candidate in ((6, 4) if family is None else (family,)):
                if not any(context.local is not None and context.local.version == candidate
                           for _, context in contexts):
                    continue
                if candidate == 6:
                    deadline = time.monotonic() + 10 if activated_data else None
                    while True:
                        proc = subprocess.run(self.adb + ['shell', 'cat', '/proc/net/if_inet6'], check=True,
                                              capture_output=True, text=True, timeout=5).stdout
                        names = {line.split()[-1] for line in proc.splitlines() if line.split()}
                        matches = [(definition, context, name, address)
                                   for definition, context in contexts for name in names
                                   for address in ipv6_interfaces(context, name, proc)]
                        if matches or deadline is None or time.monotonic() >= deadline:
                            break
                        time.sleep(1)
                else:
                    addresses = subprocess.run(self.adb + ['shell', 'ip', '-o', '-4', 'addr', 'show'],
                                               check=True, capture_output=True, text=True, timeout=5).stdout
                    routes = subprocess.run(self.adb + ['shell', 'cat', '/proc/net/route'],
                                            check=True, capture_output=True, text=True, timeout=5).stdout
                    matches = [(definition, context, name, address)
                               for definition, context in contexts
                               if (match := ipv4_interface(context, addresses, routes)) is not None
                               for name, address in [match]]
                if len(matches) > 1:
                    raise RuntimeError('cannot uniquely match IMS PDP to device interface')
                if matches:
                    break
            if not matches:
                raise RuntimeError('cannot uniquely match IMS PDP to device interface')
        except Exception:
            if activated_data and contexts:
                self.activator.release_reservation_safely(contexts[0][0].cid, contexts)
            raise
        definition, context, interface, self.local = matches[0]
        self.interface = interface
        self.context = context
        self.cid = definition.cid
        try:
            if self.local.version == 4 or apn.casefold() != 'ims':
                all_contexts = active_runtime_contexts(self.at, None)
                if any(other.cid != context.cid and other.local is not None and
                       (other.local == self.local.ip or
                        (other.local.version == 6 and self.local.version == 6 and other.local.is_link_local and
                         other.local.packed[8:] == self.local.ip.packed[8:])) for _, other in all_contexts):
                    raise RuntimeError('PDP address also belongs to another active PDP')
            if self.local.version == 6 and apn.casefold() != 'ims':
                routes = subprocess.run(self.adb + ['shell', 'cat', '/proc/net/ipv6_route'],
                                        check=True, capture_output=True, text=True, timeout=5).stdout
                if interface in ipv6_default_interfaces(routes):
                    raise RuntimeError('PDP interface carries a default IPv6 route')
            mtu = subprocess.run(self.adb + ['shell', 'cat', f'/sys/class/net/{interface}/mtu'],
                                 check=True, capture_output=True, text=True, timeout=5).stdout.strip()
            self.mtu = min(int(mtu), 1400)
            if self.mtu < (1280 if self.local.version == 6 else 576):
                raise RuntimeError('PDP interface MTU is too small for the IP family')
        except Exception:
            self.start_cleanup_complete = True
            raise
        return self.start_transport(mux, False)

    def check_host_address(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            try:
                probe.bind((self.host, 0))
            except OSError as error:
                raise RuntimeError(f'relay host address {self.host} is unavailable') from error

    def start_shared_ipv4(self, mux, cid, apn):
        for command in (['ip', '-4', 'route', 'show', 'table', 'all'],
                        self.adb + ['shell', 'ip', '-4', 'route', 'show', 'table', 'all']):
            routes = subprocess.run(command, check=True, capture_output=True, text=True, timeout=5).stdout
            if network_in_routes(self.shared_network, routes):
                raise RuntimeError('shared IPv4 network conflicts with an existing route')
        contexts = [(definition, context) for definition, context in active_runtime_contexts(self.at, apn)
                    if isinstance(context.local, ipaddress.IPv4Address) and (cid is None or definition.cid == cid)]
        if len(contexts) != 1:
            raise RuntimeError('expected one active IPv4 PDP for shared relay')
        definition, context = contexts[0]
        addresses = subprocess.run(self.adb + ['shell', 'ip', '-o', '-4', 'addr', 'show'], check=True,
                                   capture_output=True, text=True, timeout=5).stdout
        routes = subprocess.run(self.adb + ['shell', 'cat', '/proc/net/route'], check=True,
                                capture_output=True, text=True, timeout=5).stdout
        match = ipv4_interface(context, addresses, routes, allow_default=True)
        if match is None:
            raise RuntimeError('cannot uniquely match shared PDP to device interface')
        self.interface, _ = match
        self.mtu = min(int(subprocess.run(self.adb + ['shell', 'cat', f'/sys/class/net/{self.interface}/mtu'],
                                          check=True, capture_output=True, text=True, timeout=5).stdout), 1400)
        if self.mtu < 576:
            raise RuntimeError('PDP interface MTU is too small for IPv4')
        self.context, self.cid = context, definition.cid
        self.pdp_address = context.local
        self.local = ipaddress.IPv4Interface(f'{self.shared_network[2]}/30')
        self.virtual_gateway = self.shared_network[1]
        self.shared_ipv4 = True
        return self.start_transport(mux, True)

    def start_transport(self, mux, shared):
        context = self.context
        try:
            self.port = self.resources.reserve(self.cid, self.local.ip)
        except Exception:
            self.start_cleanup_complete = True
            raise
        suffix = f'-{self.port}'
        remote = udp = None
        connected = False
        try:
            deploy = Path(__file__).resolve().parent.parent / 'scripts' / ('deploy-tun-relay.sh' if shared else 'deploy-ims-relay.sh')
            subprocess.run([str(deploy), self.serial, suffix], check=True, timeout=30,
                           stdout=subprocess.DEVNULL)
            if shared:
                args = [f'/tmp/zxic-tun-relay-run{suffix}.sh', f'/tmp/zxic-tun-relay-arm{suffix}',
                        f'zxic{self.port}', self.interface, self.peer, str(self.port), self.host,
                        str(self.local.ip), str(self.virtual_gateway), str(self.mtu)]
            else:
                args = [f'/tmp/zxic-ipv6-relay-run{suffix}.sh', f'/tmp/zxic-ipv6-relay-arm{suffix}',
                        self.interface, self.peer, str(self.port), self.host, self.local.ip.packed.hex()]
            command = shlex.join(args) + '; status=$?; echo "device IP relay exit status: $status" >&2; exit "$status"'
            remote = self.remote = subprocess.Popen(self.adb + ['shell', command])
            udp = self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            udp.bind((self.host, 0))
            udp.connect((self.peer, self.port))
            handshake(udp, self.local.ip, timeout=8)
            connected = True
            self.heartbeat = Heartbeat(udp, self.local.ip)
            self.router_pool.add(mux, self.local.ip, udp, self.heartbeat.ack,
                                 self._count, self._router_error)
        except BaseException:
            if udp is not None:
                if connected:
                    try:
                        udp.send(b'ZXIC0' + self.local.ip.packed)
                    except OSError:
                        pass
                udp.close()
            if remote is not None:
                if remote.poll() is not None:
                    logging.warning('ADB session for device IMS relay exited during startup: %s', remote.returncode)
                try:
                    remote.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    remote.terminate()
                    remote.wait(timeout=5)
            self.resources.release(self.cid, self.local.ip, self.port)
            self.start_cleanup_complete = True
            raise
        self.mux = mux
        self.running = True
        self.thread = threading.Thread(target=self._pump, daemon=True)
        self.thread.start()
        return context, self.local

    def _count(self, sent, received):
        tx_packets, rx_packets, tx_bytes, rx_bytes = self.statistics
        self.statistics = (tx_packets + bool(sent), rx_packets + bool(received),
                           tx_bytes + sent, rx_bytes + received)

    def _router_error(self, error):
        self.error = error
        self.stop_event.set()

    def _pump(self):
        try:
            while not self.stop_event.is_set():
                if self.remote.poll() is not None:
                    raise RuntimeError('device IMS relay exited')
                self.stop_event.wait(min(self.heartbeat.timeout(), 0.2))
        except (OSError, TimeoutError, RuntimeError) as error:
            self.error = error
            logging.warning('IMS relay stopped: %s', error)
        finally:
            self.running = False
            self.router_pool.remove(self.mux, self.local.ip.version)
            try:
                self.udp.send(b'ZXIC0' + self.local.ip.packed)
            except OSError:
                pass
            self.udp.close()
            try:
                self.remote.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.remote.terminate()
                self.remote.wait(timeout=5)
            self.resources.release(self.cid, self.local.ip, self.port)

    def close(self):
        self.stop_event.set()
        self.thread.join(timeout=12)
        if self.thread.is_alive():
            raise RuntimeError('IMS relay did not stop')
