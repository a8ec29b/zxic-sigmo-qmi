"""QMI control service and client-ID allocation."""
import struct

from .uim import Malformed, Unsupported, _one


class ControlError(Exception):
    def __init__(self, code):
        self.code = code


class Control:
    def __init__(self, cat=None, wms=None, voice=None, wds=None, wda=None, uim=None, nas=None):
        self.clients = {2: set(), 3: set(), 11: set()}
        self.cat = cat
        self.uim = uim
        self.nas = nas
        self.wms = wms
        self.voice = voice
        self.wds = wds
        if cat is not None:
            self.clients[10] = set()
        if wms is not None:
            self.clients[5] = set()
        if voice is not None:
            self.clients[9] = set()
        if wds is not None:
            self.clients[1] = set()
        if wda is not None:
            self.clients[0x1A] = set()

    def request(self, message, tlvs):
        if message == 0x21:
            versions = bytes([len(self.clients)]) + b''.join(struct.pack('<BHH', service, 1, 0) for service in self.clients)
            return [(1, versions)]
        if message == 0x22:
            service = _one(tlvs[1])
            if service not in self.clients:
                raise Unsupported()
            for client in range(1, 256):
                if (client not in self.clients[service] and
                        (service != 1 or not self.wds.client_in_use(client)) and
                        (service != 11 or self.uim is None or not self.uim.client_in_use(client))):
                    self.clients[service].add(client)
                    return [(1, bytes([service, client]))]
            raise ControlError(5)
        if message == 0x23:
            value = tlvs[1]
            if len(value) != 2 or value[0] not in self.clients:
                raise Malformed()
            if value[1] not in self.clients[value[0]]:
                raise ControlError(7)
            if value[0] == 3 and self.nas is not None:
                self.nas.release(value[1])
            if value[0] == 11 and self.uim is not None:
                self.uim.release(value[1])
            if value[0] == 10 and self.cat.client == value[1]:
                self.cat.client = None
            if value[0] == 5:
                self.wms.release(value[1])
            if value[0] == 9:
                self.voice.release(value[1])
            if value[0] == 1:
                self.wds.release(value[1])
            self.clients[value[0]].remove(value[1])
            return [(1, value)]
        if message == 0x27:
            return []
        raise Unsupported()
