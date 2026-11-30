"""Experimental ADB transport for an already-active IPv6 IMS PDP."""
import ipaddress
import logging
import os
from pathlib import Path
import shlex
import socket
import subprocess
import threading

from .l3_relay import Heartbeat, forward_once, handshake
from .pdp import active_runtime_contexts, ipv6_interface


class IMSRelay:
    def __init__(self, at, serial, host, peer, port, data='/dev/zxic-ip-bridge'):
        self.at = at
        self.adb = ['adb', '-s', serial]
        self.serial = serial
        self.host = str(ipaddress.IPv4Address(host))
        self.peer = str(ipaddress.IPv4Address(peer))
        self.port = int(port)
        self.data = data
        self.running = False
        self.error = None
        self.statistics = (0, 0, 0, 0)
        self.stop_event = threading.Event()

    def start(self, mux, cid=None):
        contexts = active_runtime_contexts(self.at, 'ims')
        if cid is not None:
            contexts = [(definition, context) for definition, context in contexts if definition.cid == cid]
        if len({definition.cid for definition, _ in contexts}) != 1:
            raise RuntimeError('expected one active IMS PDP')
        proc = subprocess.run(self.adb + ['shell', 'cat', '/proc/net/if_inet6'], check=True,
                              capture_output=True, text=True, timeout=5).stdout
        names = {line.split()[-1] for line in proc.splitlines() if line.split()}
        matches = [(definition, context, name, address)
                   for definition, context in contexts for name in names
                   if (address := ipv6_interface(context, name, proc)) is not None]
        if len(matches) != 1:
            raise RuntimeError('cannot uniquely match IMS PDP to device interface')
        definition, context, interface, self.local = matches[0]
        self.context = context
        self.cid = definition.cid
        deploy = Path(__file__).resolve().parent.parent / 'scripts/deploy-ims-relay.sh'
        subprocess.run([str(deploy), self.serial], check=True, timeout=30,
                       stdout=subprocess.DEVNULL)
        args = ['/tmp/zxic-ipv6-relay-run.sh', '/tmp/zxic-ipv6-relay-arm', interface,
                self.peer, str(self.port), self.host, self.local.ip.packed.hex()]
        self.remote = subprocess.Popen(self.adb + ['shell', shlex.join(args)],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        connected = False
        try:
            self.udp.bind((self.host, 0))
            self.udp.connect((self.peer, self.port))
            handshake(self.udp, self.local.ip, timeout=8)
            connected = True
            self.fd = os.open(self.data, os.O_RDWR)
        except BaseException:
            if connected:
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
            raise
        self.mux = mux
        self.running = True
        self.thread = threading.Thread(target=self._pump, daemon=True)
        self.thread.start()
        return context, self.local

    def _pump(self):
        heartbeat = Heartbeat(self.udp, self.local.ip)
        try:
            while not self.stop_event.is_set():
                if self.remote.poll() is not None:
                    raise RuntimeError('device IMS relay exited')
                sent, received = forward_once(self.fd, self.udp, self.local.ip,
                                              min(heartbeat.timeout(), 0.2), heartbeat.ack, self.mux)
                tx_packets, rx_packets, tx_bytes, rx_bytes = self.statistics
                self.statistics = (tx_packets + bool(sent), rx_packets + bool(received),
                                   tx_bytes + sent, rx_bytes + received)
        except (OSError, TimeoutError, RuntimeError) as error:
            self.error = error
            logging.warning('IMS relay stopped: %s', error)
        finally:
            self.running = False
            try:
                self.udp.send(b'ZXIC0' + self.local.ip.packed)
            except OSError:
                pass
            os.close(self.fd)
            self.udp.close()
            try:
                self.remote.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.remote.terminate()
                self.remote.wait(timeout=5)

    def close(self):
        self.stop_event.set()
        self.thread.join(timeout=12)
        if self.thread.is_alive():
            raise RuntimeError('IMS relay did not stop')
