"""QMI control service and client-ID allocation."""
import struct

from .uim import Malformed, Unsupported, _one


class Control:
    def __init__(self):
        self.clients = {2: set(), 3: set(), 11: set()}

    def request(self, message, tlvs):
        if message == 0x21:
            versions = bytes([3]) + struct.pack('<BHHBHHBHH', 2, 1, 0, 3, 1, 0, 11, 1, 0)
            return [(1, versions)]
        if message == 0x22:
            service = _one(tlvs[1])
            if service not in self.clients:
                raise Unsupported()
            for client in range(1, 256):
                if client not in self.clients[service]:
                    self.clients[service].add(client)
                    return [(1, bytes([service, client]))]
            raise RuntimeError('QMI client IDs exhausted')
        if message == 0x23:
            value = tlvs[1]
            if len(value) != 2 or value[0] not in self.clients or value[1] not in self.clients[value[0]]:
                raise Malformed()
            self.clients[value[0]].remove(value[1])
            return [(1, value)]
        if message == 0x27:
            return []
        raise Unsupported()
