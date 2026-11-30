import unittest
import ipaddress

from zxic_qmi.pdp import active_runtime_contexts, ipv4_interface, ipv6_default_interfaces, ipv6_interface, qmi_runtime_tlvs, runtime_contexts


class PDPTest(unittest.TestCase):
    def test_finds_active_ims_without_treating_default_context_as_ims(self):
        class AT:
            def at(self, command):
                responses = {
                    'AT+CGDCONT?': '+CGDCONT: 1,"IPV4V6","web","0.0.0.0",0,0\r\n'
                                    '+CGDCONT: 2,"IPV4V6","ims","0.0.0.0",0,0\r\n'
                                    '+CGDCONT: 3,"IPV6","ims","",0,0\r\nOK',
                    'AT+CGACT?': '+CGACT: 1,1\r\n+CGACT: 2,1\r\n+CGACT: 3,0\r\nOK',
                    'AT+CGCONTRDP=2': '+CGCONTRDP: 2,6,"ims.MNC000.MCC460.GPRS",'
                                      '"fe80::1234",,,,"2001:db8::1","2001:db8::2"\r\nOK',
                }
                return responses[command]

        (definition, context), = active_runtime_contexts(AT(), 'IMS')
        self.assertEqual((definition.cid, definition.pdp_type, definition.apn), (2, 'IPV4V6', 'ims'))
        self.assertEqual(context.cid, 2)
        self.assertEqual([str(address) for address in context.pcscf], ['2001:db8::1', '2001:db8::2'])

    def test_ipv4_requires_unique_address_on_non_default_interface(self):
        context, = runtime_contexts('+CGCONTRDP: 2,6,"ims","10.23.1.2"')
        addresses = ('1: lo    inet 127.0.0.1/8 scope host lo\n'
                     '13: br0    inet 192.168.0.1/24 scope global br0\n'
                     '16: wan2    inet 10.23.1.2/30 scope global wan2\n')
        routes = ('Iface Destination Gateway Flags RefCnt Use Metric Mask\n'
                  'br0 0000A8C0 00000000 0001 0 0 0 00FFFFFF\n')
        name, address = ipv4_interface(context, addresses, routes)
        self.assertEqual(name, 'wan2')
        self.assertEqual(str(address), '10.23.1.2/30')
        self.assertIsNone(ipv4_interface(context, addresses,
            routes + 'wan2 00000000 0101170A 0003 0 0 0 00000000\n'))
        self.assertIsNone(ipv4_interface(context, addresses +
            '17: wan3    inet 10.23.1.2/30 scope global wan3\n', routes))
        self.assertIsNone(ipv4_interface(context, addresses +
            '17: wan3    inet 10.23.1.2/30 scope global wan3\n',
            routes + 'wan3 00000000 0101170A 0003 0 0 0 00000000\n'))
        self.assertIsNone(ipv4_interface(context, addresses.replace('10.23.1.2', '10.23.1.3'), routes))

    def test_ipv6_default_route_identifies_only_active_default(self):
        routes = ('00000000000000000000000000000000 00 00000000000000000000000000000000 '
                  '00 00000000000000000000000000000000 00000010 00000000 00000000 00000001 wan1\n'
                  '00000000000000000000000000000000 00 00000000000000000000000000000000 '
                  '00 00000000000000000000000000000000 ffffffff 00000001 00000001 00200200 lo\n')
        self.assertEqual(ipv6_default_interfaces(routes), {'wan1'})

    def test_finds_only_matching_stable_ipv6_interface_for_ims(self):
        context, = runtime_contexts('+CGCONTRDP: 2,6,"ims",'
                                    '"254.128.0.0.0.0.0.0.24.235.243.180.179.141.188.150.'
                                    '0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0"')
        lines = ('20010db80000000018ebf3b4b38dbc96 06 7e 00 80 wan2\n'
                 'fe8000000000000018ebf3b4b38dbc96 06 40 20 80 wan2\n'
                 '20010db80000000018ebf3b4b38dbc96 05 40 00 80 wan1\n')
        actual = ipv6_interface(context, 'wan2', lines)
        self.assertEqual(str(actual), '2001:db8::18eb:f3b4:b38d:bc96/126')
        self.assertEqual(dict(qmi_runtime_tlvs(context, 6, actual))[0x25], actual.ip.packed + b'\x7e')
        self.assertIsNone(ipv6_interface(context, 'wan3', lines))
        self.assertIsNone(ipv6_interface(context, 'wan2', lines +
                          '20010db90000000018ebf3b4b38dbc96 06 40 00 80 wan2\n'))
        self.assertIsNone(ipv6_interface(context, 'wan2',
                          '20010db80000000018ebf3b4b38dbc96 06 7e 00 40 wan2\n'))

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
