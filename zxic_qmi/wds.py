"""Expose current AT PDP definitions as read-only QMI WDS profiles."""
from .pdp import context_definitions
from .uim import Malformed, Unsupported


class WDS:
    def __init__(self, at, wda=None):
        self.at = at
        self.wda = wda
        self.bindings = {}
        self.families = {}

    def release(self, client):
        self.bindings.pop(client, None)
        self.families.pop(client, None)

    def request(self, client, message, tlvs):
        if message == 0xA2:
            if self.wda is None or set(tlvs) - {0x10, 0x11}:
                raise Unsupported()
            if 0x10 in tlvs:
                self.wda.endpoint(tlvs[0x10])
            mux = tlvs[0x11]
            if len(mux) != 1:
                raise Malformed()
            try:
                muxes = {int(item, 0) for item in self.wda.path.with_name('add_mux').read_text().split()}
            except OSError as error:
                raise RuntimeError('cannot read data muxes') from error
            if self.wda.mode() != 5 or mux[0] not in muxes:
                raise Unsupported()
            self.bindings[client] = mux[0]
            return []
        if message == 0x4D:
            family = tlvs[1]
            if len(family) != 1:
                raise Malformed()
            if set(tlvs) != {1} or family[0] not in (4, 6):
                raise Unsupported()
            self.families[client] = family[0]
            return []
        if message == 0x2A:
            profile_type = tlvs.get(0x10, b'\0')
            if len(profile_type) != 1:
                raise Malformed()
            if profile_type != b'\0':
                raise Unsupported()
            definitions = context_definitions(self.at.at('AT+CGDCONT?'))
            entries = b''.join(bytes((0, item.cid, 0)) for item in definitions)
            return [(1, bytes((len(definitions),)) + entries)]
        if message == 0x2B:
            profile = tlvs[1]
            if len(profile) != 2:
                raise Malformed()
            if profile[0] != 0:
                raise Unsupported()
            definitions = context_definitions(self.at.at('AT+CGDCONT?'))
            definition = next((item for item in definitions if item.cid == profile[1]), None)
            if definition is None:
                raise Malformed()
            values = [(0x14, definition.apn.encode('ascii'))]
            pdp_type = {'IP': 0, 'IPV6': 2, 'IPV4V6': 3, 'NON-IP': 4}.get(definition.pdp_type)
            if pdp_type is not None:
                values.append((0x11, bytes((pdp_type,))))
            return values
        raise Unsupported()
