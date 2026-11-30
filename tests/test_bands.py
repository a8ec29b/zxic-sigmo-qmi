import struct
import unittest

from zxic_qmi.bands import qmi_capabilities, qmi_preference
from zxic_qmi.dms import DMS
from zxic_qmi.nas import NAS
from zxic_qmi.uim import Unsupported


class BandAT:
    def __init__(self):
        self.values = {
            'ZGSMAMTBAND': '0',
            'ZFDDAMTBAND': '1,0,0',
            'ZLTEAMTBAND': '149,0,0,0,224,1,0,0,0',
            'ZFDDBAND': '191,0,4',
            'ZLTEBAND': '255,60,31,127,226,17,0,52,2',
        }

    def at(self, command):
        name = command.removeprefix('AT+').removesuffix('?')
        return f'+{name}: {self.values[name]}\r\nOK\r\n'


class BandTest(unittest.TestCase):
    def test_capabilities_and_current_vendor_sample(self):
        at = BandAT()
        caps = dict(qmi_capabilities(at))
        bands = (1, 3, 5, 8, 38, 39, 40, 41)
        self.assertEqual(caps[1], struct.pack('<Q', 1 << 22))
        self.assertEqual(caps[0x12], struct.pack('<H8H', len(bands), *bands))
        current = dict(qmi_preference(at))
        self.assertEqual(current[0x12], caps[1])
        self.assertEqual(int.from_bytes(current[0x23], 'little'),
                         sum(1 << (band - 1) for band in bands))

    def test_unverified_legacy_mask_and_invalid_lte_are_not_reported(self):
        at = BandAT()
        at.values['ZFDDAMTBAND'] = '3,0,0'
        with self.assertRaises(Unsupported):
            qmi_capabilities(at)
        at.values['ZFDDAMTBAND'] = '1,0,0'
        at.values['ZLTEAMTBAND'] = '256,0,0,0,0,0,0,0,0'
        with self.assertRaises(Unsupported):
            qmi_capabilities(at)

    def test_qmi_queries_include_band_fields(self):
        at = BandAT()
        at.values['COPS'] = '1'
        self.assertEqual(dict(DMS(at).request(0x45, {})), dict(qmi_capabilities(at)))
        values = dict(NAS(at).request(0x34, {}))
        self.assertEqual(values[0x16], b'\1')
        self.assertEqual(values[0x23], dict(qmi_preference(at))[0x23])
