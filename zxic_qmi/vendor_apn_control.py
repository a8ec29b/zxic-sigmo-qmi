"""Manage vendor APN entries through the device's management service."""
import base64
import http.cookiejar
import json
import subprocess
import urllib.parse
import urllib.request


class VendorAPNControl:
    def __init__(self, serial, address):
        self.serial = serial
        self.base = 'http://' + address
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def request(self, values, *, post=False):
        data = urllib.parse.urlencode(values)
        endpoint = 'goform_set_cmd_process' if post else 'goform_get_cmd_process'
        url = self.base + '/goform/' + endpoint
        request = urllib.request.Request(url if post else url + '?' + data,
                                         data=data.encode() if post else None,
                                         headers={'Referer': self.base + '/index.html'})
        try:
            with self.opener.open(request, timeout=12) as response:
                return json.load(response)
        except (OSError, ValueError) as error:
            raise RuntimeError('vendor APN management request failed') from error

    def login(self):
        try:
            result = subprocess.run(['adb', '-s', self.serial, 'shell', 'nv', 'get', 'admin_Password'],
                                    check=True, capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.SubprocessError) as error:
            raise RuntimeError('cannot read vendor management credentials') from error
        password = base64.b64encode(result.stdout.strip().encode()).decode()
        response = self.request({'goformId': 'LOGIN', 'password': password}, post=True)
        if response.get('result') not in ('0', '4'):
            raise RuntimeError('vendor management login failed')

    def state(self):
        keys = ['apn_mode', 'apn_index', 'apn_num_preset']
        keys += [prefix + str(index) for index in range(20)
                 for prefix in ('APN_configtmp', 'ipv6_APN_configtmp')]
        state = self.request({'multi_data': 1, 'cmd': ','.join(keys)})
        if any(key not in state for key in keys):
            raise RuntimeError('incomplete vendor APN list')
        return state

    @staticmethod
    def records(state):
        return [(state['APN_configtmp' + str(index)],
                 state['ipv6_APN_configtmp' + str(index)]) for index in range(20)]

    def create(self, name, apn, used_indices=(), authentication='none', username='', password='', pdp_type='IPv4v6'):
        """Append an APN and return its slot."""
        self.login()
        before = self.state()
        records = self.records(before)
        occupied = [index for index, record in enumerate(records) if any(record)]
        index = len(occupied)
        limit = int(before['apn_num_preset'] or 10)
        if occupied != list(range(index)) or index >= min(limit, 20):
            raise RuntimeError('vendor APN list has no appendable slot')
        ids = {'IP': (128 + 2 * index,), 'IPv6': (129 + 2 * index,),
               'IPv4v6': (128 + 2 * index, 129 + 2 * index)}
        if pdp_type not in ids:
            raise ValueError('invalid PDP type')
        if any(qmi_id in used_indices for qmi_id in ids[pdp_type]):
            raise RuntimeError('vendor APN identifier conflicts with a PDP context')
        if (not name or not apn or authentication not in ('none', 'pap', 'chap', 'pap_chap') or
                any('($)' in value for value in (name, apn, username, password))):
            raise ValueError('invalid vendor APN name or APN')
        if any(entry.split('($)', 1)[0] == name for record in records for entry in record if entry):
            raise RuntimeError('vendor APN name already exists')
        values = {'goformId': 'APN_PROC_EX', 'apn_action': 'save', 'apn_mode': 'manual',
                  'profile_name': name, 'wan_dial': '*99#', 'pdp_type': pdp_type,
                  'pdp_select': 'auto', 'index': index}
        for prefix in (('',) if pdp_type == 'IP' else ('ipv6_',) if pdp_type == 'IPv6' else ('', 'ipv6_')):
            values.update({prefix + 'wan_apn': apn, prefix + 'ppp_auth_mode': authentication,
                           prefix + 'ppp_username': username, prefix + 'ppp_passtmp': password})
        if pdp_type == 'IPv4v6':
            values.update({'dns_mode': 'auto', 'prefer_dns_manual': '', 'standby_dns_manual': ''})
        response = self.request(values, post=True)
        if response.get('result') != 'success':
            raise RuntimeError('vendor APN creation failed')
        after = self.state()
        created = self.records(after)
        expected = (name, apn, authentication, username, password, pdp_type)
        active = {0, 1} if pdp_type == 'IPv4v6' else {0 if pdp_type == 'IP' else 1}
        for family, entry in enumerate(created[index]):
            fields = entry.split('($)')
            actual = (fields[0], fields[1], fields[4].lower(), fields[5], fields[6], fields[7]) if len(fields) >= 8 else None
            placeholder = (name, '', '', '', '', '')
            if actual != (expected if family in active else placeholder):
                raise RuntimeError('vendor APN creation could not be verified')
        if (created[:index] != records[:index] or created[index + 1:] != records[index + 1:] or
                (after['apn_mode'], after['apn_index']) != (before['apn_mode'], before['apn_index'])):
            raise RuntimeError('vendor APN list changed during creation')
        return index

    def credentials(self, profile):
        self.login()
        record = self.records(self.state())[profile.index][0 if profile.family == 4 else 1]
        fields = record.split('($)')
        expected = (profile.name, profile.apn, profile.authentication, profile.username, profile.pdp_type)
        if len(fields) < 8 or (fields[0], fields[1], fields[4].lower(), fields[5], fields[7]) != expected:
            raise RuntimeError('vendor APN credentials do not match the profile')
        return fields[6]

    def delete_last(self, index, name):
        """Delete the named last entry without renumbering other APN entries."""
        self.login()
        before = self.state()
        records = self.records(before)
        occupied = [i for i, record in enumerate(records) if any(record)]
        if (not occupied or index != occupied[-1] or index < 1 or
                (before['apn_mode'] == 'manual' and before['apn_index'] == str(index)) or
                any(not entry or entry.split('($)', 1)[0] != name for entry in records[index])):
            raise RuntimeError('vendor APN entry cannot be safely deleted')
        response = self.request({'goformId': 'APN_PROC_EX', 'apn_action': 'delete',
                                 'apn_mode': 'manual', 'index': index}, post=True)
        if response.get('result') != 'success':
            raise RuntimeError('vendor APN deletion failed')
        after = self.state()
        remaining = self.records(after)
        if (remaining[:index] != records[:index] or any(remaining[index]) or
                remaining[index + 1:] != records[index + 1:] or
                (after['apn_mode'], after['apn_index']) != (before['apn_mode'], before['apn_index'])):
            raise RuntimeError('vendor APN deletion could not be verified')
