import unittest
import ipaddress

from zxic_qmi.pdp import qmi_runtime_tlvs, runtime_contexts


class PDPTest(unittest.TestCase):
    def test_inactive_context_does_not_create_runtime(self):
        self.assertEqual(runtime_contexts('\r\nOK\r\n'), [])

    def test_ipv6_pcscf_and_verified_local_prefix(self):
        response = ('+CGCONTRDP: 2,5,"ims.mnc011.mcc460.3gppnetwork.org",'
                    '"32.1.13.184.0.0.0.0.0.0.0.0.0.0.0.1","","","",'
                    '"32.1.13.184.0.0.0.0.0.0.0.0.0.0.0.2","2001:db8::3"\r\nOK')
        context, = runtime_contexts(response)
        self.assertEqual(str(context.local), '2001:db8::1')
        self.assertIsNone(context.prefix)
        values = dict(qmi_runtime_tlvs(context, 6))
        self.assertNotIn(0x25, values)
        self.assertEqual(values[0x2e], b'\x02' + ipaddress.IPv6Address('2001:db8::2').packed + ipaddress.IPv6Address('2001:db8::3').packed)
        values = dict(qmi_runtime_tlvs(context, 6, local='2001:db8::1/64'))
        self.assertEqual(values[0x25], ipaddress.IPv6Address('2001:db8::1').packed + b'\x40')

    def test_ipv4_address_mask_gateway_dns_and_pcscf(self):
        context, = runtime_contexts('+CGCONTRDP: 1,5,"internet","10.2.3.4.255.255.255.0","10.2.3.1","8.8.8.8","1.1.1.1","192.0.2.9",""')
        values = dict(qmi_runtime_tlvs(context, 4))
        self.assertEqual(values[0x1e], bytes([4, 3, 2, 10]))
        self.assertEqual(values[0x21], bytes([0, 255, 255, 255]))
        self.assertEqual(values[0x20], bytes([1, 3, 2, 10]))
        self.assertEqual(values[0x15], bytes([8, 8, 8, 8]))
        self.assertEqual(values[0x23], bytes([1, 9, 2, 0, 192]))

    def test_link_local_not_reported_as_global_runtime(self):
        context, = runtime_contexts('+CGCONTRDP: 2,5,"ims","fe80::1234","","","","2001:db8::2",""')
        self.assertNotIn(0x25, dict(qmi_runtime_tlvs(context, 6, local='fe80::1234/64')))

    def test_rejects_malformed_mask(self):
        with self.assertRaises(ValueError):
            runtime_contexts('+CGCONTRDP: 1,5,"internet","10.2.3.4.255.0.255.0"')


if __name__ == '__main__':
    unittest.main()
