"""Share one QMAP data descriptor between relay channels."""
import logging
import os
import threading

from .l3_relay import RelayChannelError, forward_qmap_once


class QmapRouter:
    def __init__(self, data_fd):
        self.data_fd = data_fd
        self.channels = {}
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.error = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def add(self, mux, address, udp, on_ack, on_traffic, on_error):
        key = mux, address.version
        with self.lock:
            if self.error is not None:
                raise RuntimeError('QMAP router stopped') from self.error
            if self.stopping.is_set():
                raise RuntimeError('QMAP router closed')
            if (key in self.channels or any(item[0] is udp for item in self.channels.values()) or
                    any((existing[0] is None) != (mux is None) for existing in self.channels)):
                raise ValueError('QMAP channel already registered or data format conflicts')
            self.channels[key] = (udp, address, on_ack, on_traffic, on_error)

    def remove(self, mux, family):
        with self.lock:
            self.channels.pop((mux, family), None)

    def _run(self):
        while not self.stopping.is_set():
            with self.lock:
                if self.channels:
                    entries = {key: item[:3] for key, item in self.channels.items()}
                    try:
                        counts = forward_qmap_once(self.data_fd, entries, 0.05)
                    except RelayChannelError as error:
                        logging.warning('QMAP relay channel %s stopped: %s', error.key, error)
                        self.channels.pop(error.key)[4](error)
                        continue
                    except (OSError, ValueError) as error:
                        self.error = error
                        logging.warning('QMAP router stopped: %s', error)
                        for item in self.channels.values():
                            item[4](error)
                        self.channels.clear()
                        return
                    for key, (sent, received) in counts.items():
                        if sent or received:
                            self.channels[key][3](sent, received)
            # Give add/remove callers a chance to acquire the lock.
            self.stopping.wait(0.001 if self.channels else 0.05)

    def close(self):
        self.stopping.set()
        self.thread.join()


class QmapRouterPool:
    """Open the kernel data device while at least one relay uses it."""
    def __init__(self, path='/dev/zxic-ip-bridge'):
        self.path = path
        self.lock = threading.Lock()
        self.router = None
        self.keys = set()

    def add(self, mux, address, udp, on_ack, on_traffic, on_error):
        key = mux, address.version
        with self.lock:
            if key in self.keys:
                raise ValueError('QMAP channel already registered')
            if self.router is None:
                self.fd = os.open(self.path, os.O_RDWR)
                self.router = QmapRouter(self.fd)
            try:
                self.router.add(mux, address, udp, on_ack, on_traffic, on_error)
            except Exception:
                if not self.keys:
                    self.router.close()
                    os.close(self.fd)
                    self.router = None
                raise
            self.keys.add(key)

    def remove(self, mux, family):
        key = mux, family
        with self.lock:
            if key not in self.keys:
                return
            self.router.remove(mux, family)
            self.keys.remove(key)
            if not self.keys:
                self.router.close()
                os.close(self.fd)
                self.router = None
