"""QMI WDA format negotiation for the translator's raw-IP data device."""
import struct

from .uim import Malformed, Unsupported


class WDA:
    def __init__(self, aggregation_path, interface_number):
        self.path = aggregation_path
        self.interface_number = interface_number

    def endpoint(self, value):
        if len(value) != 8:
            raise Malformed()
        if struct.unpack('<II', value) != (2, self.interface_number):
            raise Unsupported()

    def mode(self):
        try:
            return int(self.path.read_text().strip())
        except OSError as error:
            raise RuntimeError('cannot read data format') from error

    def request(self, message, tlvs):
        if message not in (0x20, 0x21):
            raise Unsupported()
        endpoint_tag = 0x17 if message == 0x20 else 0x10
        if endpoint_tag in tlvs:
            self.endpoint(tlvs[endpoint_tag])
        mode = self.mode()
        if message == 0x20:
            if set(tlvs) - {0x10, 0x11, 0x12, 0x13, 0x17}:
                raise Unsupported()
            if 0x10 in tlvs and tlvs[0x10] != b'\0':
                raise Unsupported()
            def uint32(tag, default):
                value = tlvs.get(tag)
                if value is None:
                    return default
                if len(value) != 4:
                    raise Malformed()
                return int.from_bytes(value, 'little')
            link = uint32(0x11, 2)
            uplink = uint32(0x12, mode)
            downlink = uint32(0x13, mode)
            if link != 2 or uplink != downlink or uplink not in (0, 5):
                raise Unsupported()
            if uplink != mode:
                try:
                    self.path.write_text(str(uplink))
                except OSError as error:
                    raise RuntimeError('cannot switch data format') from error
                mode = self.mode()
        return [(0x11, struct.pack('<I', 2)), (0x12, struct.pack('<I', mode)),
                (0x13, struct.pack('<I', mode))]
