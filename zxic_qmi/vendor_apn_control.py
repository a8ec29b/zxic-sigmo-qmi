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

    def selection(self):
        self.login()
        return self.state()

    def set_default(self, profile):
        before = self.selection()
        record = self.records(before)[profile.index][0 if profile.family == 4 else 1].split('($)')
        identity = (profile.name, profile.apn, profile.authentication, profile.username, profile.pdp_type)
        if len(record) < 8 or (record[0], record[1], record[4].lower(), record[5], record[7]) != identity:
            raise RuntimeError('vendor default APN target changed')
        if before['apn_mode'] == 'manual' and before['apn_index'] == str(profile.index):
            return
        response = self.request({'goformId': 'APN_PROC_EX', 'apn_action': 'set_default',
                                 'apn_mode': 'manual', 'set_default_flag': '1',
                                 'pdp_type': profile.pdp_type, 'index': profile.index}, post=True)
        if response.get('result') != 'success':
            raise RuntimeError('vendor default APN selection failed')
        after = self.state()
        if (after['apn_mode'] != 'manual' or after['apn_index'] != str(profile.index) or
                self.records(after) != self.records(before)):
            raise RuntimeError('vendor default APN selection could not be verified')

    def update(self, profile, changes):
        self.login()
        before = self.state()
        records = self.records(before)
        index = profile.index
        if index < 1 or (before['apn_mode'] == 'manual' and before['apn_index'] == str(index)):
            raise RuntimeError('vendor default APN cannot be modified')
        old = [entry.split('($)') for entry in records[index]]
        pdp_type = {'IP': 'IP', 'IPV6': 'IPv6', 'IPV4V6': 'IPv4v6'}.get(profile.pdp_type.upper())
        if pdp_type is None or any(len(fields) < 13 for fields in old):
            raise RuntimeError('vendor APN fields cannot be preserved')
        active = (0, 1) if pdp_type == 'IPv4v6' else ((0,) if pdp_type == 'IP' else (1,))
        selected = old[0 if profile.family == 4 else 1]
        identity = (selected[0], selected[1], selected[4].lower(), selected[5], selected[7])
        if identity != (profile.name, profile.apn, profile.authentication, profile.username, profile.pdp_type):
            raise RuntimeError('vendor APN changed before modification')
        base = old[active[0]]
        if any((old[i][3], old[i][8]) != (base[3], base[8]) for i in active):
            raise RuntimeError('vendor APN dial settings differ between families')
        if pdp_type == 'IPv4v6' and any(old[1][i] for i in (10, 11, 12)):
            raise RuntimeError('vendor IPv6 DNS settings cannot be preserved')
        if pdp_type != 'IPv4v6' and any(base[i] for i in (10, 11, 12)):
            raise RuntimeError('vendor single-stack DNS settings cannot be preserved')
        name = changes.get('name', profile.name)
        apn = changes.get('apn', profile.apn)
        authentication = changes.get('authentication', profile.authentication)
        username = changes.get('username', profile.username)
        password = changes.get('password', selected[6])
        if (not name or not apn or authentication not in ('none', 'pap', 'chap', 'pap_chap') or
                any('($)' in value for value in (name, apn, username, password))):
            raise ValueError('invalid vendor APN settings')
        if name != profile.name and any(entry.split('($)', 1)[0] == name
                                        for i, record in enumerate(records) if i != index
                                        for entry in record if entry):
            raise RuntimeError('vendor APN name already exists')
        values = {'goformId': 'APN_PROC_EX', 'apn_action': 'save', 'apn_mode': 'manual',
                  'profile_name': name, 'wan_dial': base[3], 'pdp_type': pdp_type,
                  'pdp_select': base[8], 'index': index}
        for i in active:
            prefix = '' if i == 0 else 'ipv6_'
            values.update({prefix + 'wan_apn': apn, prefix + 'ppp_auth_mode': authentication,
                           prefix + 'ppp_username': username, prefix + 'ppp_passtmp': password})
        if pdp_type == 'IPv4v6':
            values.update({'dns_mode': base[10], 'prefer_dns_manual': base[11], 'standby_dns_manual': base[12]})
        if self.request(values, post=True).get('result') != 'success':
            raise RuntimeError('vendor APN modification failed')
        after = self.state()
        updated = self.records(after)
        expected = [fields.copy() for fields in old]
        for fields in expected:
            fields[0] = name
        for i in active:
            expected[i][1], expected[i][4], expected[i][5], expected[i][6] = apn, authentication, username, password
        if (updated[index] != tuple('($)'.join(fields) for fields in expected) or
                updated[:index] != records[:index] or updated[index + 1:] != records[index + 1:] or
                (after['apn_mode'], after['apn_index']) != (before['apn_mode'], before['apn_index'])):
            raise RuntimeError('vendor APN modification could not be verified')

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
