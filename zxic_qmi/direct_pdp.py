"""Experimental direct AT activation for PDP contexts."""
import csv
from contextlib import contextmanager
import ipaddress
import logging
import re
import sqlite3
import subprocess
import time

from .adb_shell import device_command
from .ims_activate import IMSActivator, shared_default_route
from .ipv6_ra import address_from_prefix, discover_prefix
from .pdp import active_runtime_contexts, context_activity, context_definitions
from .usb_at import ATCommandError


class DirectPDPActivator(IMSActivator):
    """Own a configured CID/interface pair for one bridge process lifetime."""

    def __init__(self, at, serial, interfaces, prefix=24, create_profiles=False, profile_db=None):
        super().__init__(at, serial, release_on_stop=True)
        self.interfaces = {int(cid): name for cid, name in interfaces.items()}
        if (not self.interfaces or any(not 1 <= cid <= 255 or
                not re.fullmatch(r'wan[1-9][0-9]*', name)
                for cid, name in self.interfaces.items()) or
                len(set(self.interfaces.values())) != len(self.interfaces)):
            raise ValueError('invalid direct PDP interface mapping')
        self.prefix = int(prefix)
        if not 1 <= self.prefix <= 32:
            raise ValueError('invalid direct PDP IPv4 prefix')
        self.pending = set()
        self.configured = {}
        self.ipv6_owned = {}
        self.ipv4_owned = {}
        self.auth_owned = {}
        self.create_profiles = create_profiles
        self.profile_db = profile_db

    @contextmanager
    def _profile_store(self):
        if self.profile_db is None:
            raise RuntimeError('direct profile metadata storage is unavailable')
        response = self.at.at('AT+CGSN')
        match = re.search(r'(?m)^\s*\+CGSN:\s*(\d{15})\s*$', response)
        if not match:
            raise RuntimeError('cannot identify modem for profile metadata')
        try:
            db = sqlite3.connect(self.profile_db)
            try:
                db.execute('CREATE TABLE IF NOT EXISTS names (imei TEXT, cid INTEGER, apn TEXT, '
                           'pdp_type TEXT, name TEXT, PRIMARY KEY (imei, cid))')
                db.execute('CREATE TABLE IF NOT EXISTS pending_profiles (imei TEXT, cid INTEGER, operation TEXT, '
                           'PRIMARY KEY (imei, cid))')
                with db:
                    yield db, match.group(1)
            finally:
                db.close()
        except sqlite3.Error as error:
            raise RuntimeError('direct profile metadata storage failed') from error

    def pending_profiles(self):
        if self.profile_db is None:
            return set(self.pending)
        with self._profile_store() as (db, imei):
            rows = db.execute('SELECT cid FROM pending_profiles WHERE imei=?', (imei,)).fetchall()
        return self.pending | {row[0] for row in rows}

    def reconcile_inactive(self):
        """Clear old activation records only after confirming their resources are idle."""
        with self._profile_store() as (db, imei):
            records = db.execute('SELECT cid FROM pending_profiles WHERE imei=? AND operation=?',
                                 (imei, 'activate')).fetchall()
        if not records:
            return
        processes = self.device('ps')
        if re.search(r'zxic-(?:ipv6|tun)-relay', processes):
            logging.warning('pending PDP reconciliation skipped: device relay is running')
            return
        for command in (('iptables', '-S'), ('ip6tables', '-S')):
            if re.search(r'ZXIC_IMS_|\bzxic[0-9]+\b', self.device(*command)):
                logging.warning('pending PDP reconciliation skipped: relay rules remain')
                return
        nat_rules = self.device('iptables', '-t', 'nat', '-S')
        active = context_activity(self.at.at('AT+CGACT?'))
        for (cid,) in records:
            interface = self.interfaces.get(cid)
            if interface is None or active.get(cid) is not False:
                continue
            if any(re.search(r'(?:^|\s)-o\s+' + re.escape(interface) + r'(?:\s|$)', line)
                   for line in nat_rules.splitlines()):
                continue
            link = self.device('ip', '-o', 'link', 'show', interface)
            match = re.search(r'<([^>]*)>', link)
            addresses = self.device('ip', '-o', 'addr', 'show', 'dev', interface)
            if not match or 'UP' in match.group(1).split(',') or re.search(r'\binet6?\s', addresses):
                continue
            for version in ('-4', '-6'):
                routes = self.device('ip', version, 'route', 'show', 'table', 'all')
                if re.search(r'\bdev\s+' + re.escape(interface) + r'(?:\s|$)', routes):
                    break
                rules = self.device('ip', version, 'rule', 'show')
                if re.search(r'\b(?:iif|oif)\s+' + re.escape(interface) + r'(?:\s|$)', rules):
                    break
            else:
                self._finish_profile_change(cid)
                logging.warning('cleared inactive, idle direct PDP activation record for CID %d', cid)

    def _begin_profile_change(self, cid, operation):
        if self.profile_db is not None:
            with self._profile_store() as (db, imei):
                db.execute('INSERT INTO pending_profiles VALUES (?,?,?)', (imei, cid, operation))
        self.pending.add(cid)

    def _finish_profile_change(self, cid):
        if self.profile_db is not None:
            with self._profile_store() as (db, imei):
                db.execute('DELETE FROM pending_profiles WHERE imei=? AND cid=?', (imei, cid))
        self.pending.discard(cid)

    def profile_names(self, definitions):
        if self.profile_db is None or not definitions:
            return {}
        with self._profile_store() as (db, imei):
            rows = db.execute('SELECT cid, apn, pdp_type, name FROM names WHERE imei=?',
                              (imei,)).fetchall()
        names = {(cid, apn, pdp_type): name for cid, apn, pdp_type, name in rows}
        return {item.cid: names.get((item.cid, item.apn, item.pdp_type), '') for item in definitions}

    def profile_name(self, definition):
        return self.profile_names([definition]).get(definition.cid, '')

    def device(self, *args):
        return device_command(self.serial, args)

    def acquire(self, cid=None):
        raise RuntimeError('direct IMS activation is not implemented')

    def acquire_ims(self, cid, family):
        if family not in (None, 4, 6):
            raise RuntimeError('unsupported direct IMS address family')
        return self._acquire('ims', cid, family, allow_create=False)

    def create_profile(self, apn, pdp_type, name='', authentication=None):
        if not self.create_profiles:
            raise RuntimeError('direct profile creation is disabled')
        if not re.fullmatch(r'[A-Za-z0-9.-]{1,100}', apn) or apn.casefold() == 'ims':
            raise ValueError('invalid data APN')
        if pdp_type not in ('IP', 'IPV6', 'IPV4V6'):
            raise ValueError('unsupported PDP type')
        if len(name.encode('utf-8')) > 255:
            raise ValueError('profile name is too long')
        if authentication is not None:
            self._validate_authentication(authentication)
            if self.profile_db is None:
                raise RuntimeError('PDP authentication requires persistent operation tracking')
        if name or self.profile_db is not None:
            with self._profile_store():
                pass
        definitions = context_definitions(self.at.at('AT+CGDCONT?'))
        activities = context_activity(self.at.at('AT+CGACT?'))
        if not activities:
            raise RuntimeError('PDP activity is unknown')
        available = set(self.interfaces) - {item.cid for item in definitions} - self.pending_profiles() - self.created.keys()
        available = {cid for cid in available if activities.get(cid) is not True}
        if not available:
            raise RuntimeError('no mapped PDP profile is available')
        if authentication is not None:
            available -= self._authentication().keys()
            if not available:
                raise RuntimeError('no mapped PDP profile without existing authentication is available')
        cid = min(available)
        self._begin_profile_change(cid, 'create')
        self.at.at(f'AT+CGDCONT={cid},"{pdp_type}","{apn}",,0,0,0,0,0,0')
        matches = [item for item in context_definitions(self.at.at('AT+CGDCONT?')) if item.cid == cid]
        if len(matches) != 1 or (matches[0].pdp_type, matches[0].apn) != (pdp_type, apn):
            raise RuntimeError('direct PDP definition was not confirmed')
        if authentication is not None:
            mode, username, password = authentication
            try:
                self.at.at(f'AT+ZGPCOAUTH={cid},"{username}","{password}",{mode}')
            except Exception:
                raise RuntimeError('PDP authentication setting failed or is unconfirmed') from None
            if self._authentication().get(cid) != (mode, username):
                raise RuntimeError('PDP authentication setting was not confirmed')
        if self.profile_db is not None:
            with self._profile_store() as (db, imei):
                if name:
                    db.execute('INSERT OR REPLACE INTO names VALUES (?,?,?,?,?)',
                               (imei, cid, apn, pdp_type, name))
                else:
                    db.execute('DELETE FROM names WHERE imei=? AND cid=?', (imei, cid))
        self._finish_profile_change(cid)
        return cid

    def delete_profile(self, cid):
        if not self.create_profiles or cid not in self.interfaces or cid in self.pending_profiles() or cid in self.created:
            raise RuntimeError('PDP profile is not available for deletion')
        definitions = context_definitions(self.at.at('AT+CGDCONT?'))
        selected = [item for item in definitions if item.cid == cid]
        if len(selected) != 1 or selected[0].apn.casefold() == 'ims':
            raise RuntimeError('PDP profile is not available for deletion')
        if context_activity(self.at.at('AT+CGACT?')).get(cid) is not False:
            raise RuntimeError('PDP profile is not confirmed inactive')
        self._begin_profile_change(cid, 'delete')
        self.at.at(f'AT+CGDCONT={cid}')
        after = context_definitions(self.at.at('AT+CGDCONT?'))
        if sorted(after, key=lambda item: item.cid) != sorted(
                (item for item in definitions if item.cid != cid), key=lambda item: item.cid):
            raise RuntimeError('direct PDP deletion was not confirmed')
        if self.profile_db is not None:
            with self._profile_store() as (db, imei):
                db.execute('DELETE FROM names WHERE imei=? AND cid=?', (imei, cid))
        self._finish_profile_change(cid)

    def update_profile(self, cid, apn=None, pdp_type=None, name=None, authentication=None):
        if cid not in self.interfaces or cid in self.pending_profiles() or cid in self.created:
            raise RuntimeError('PDP profile is not available for modification')
        if context_activity(self.at.at('AT+CGACT?')).get(cid) is not False:
            raise RuntimeError('PDP profile is not confirmed inactive')
        response = self.at.at('AT+CGDCONT?')
        rows = [next(csv.reader([line.split(':', 1)[1].strip()], skipinitialspace=True, strict=True))
                for line in response.splitlines() if line.strip().startswith('+CGDCONT:')]
        rows = [row for row in rows if row and row[0].strip() == str(cid)]
        if len(rows) != 1 or len(rows[0]) != 10:
            raise RuntimeError('PDP profile parameters are not supported')
        row = rows[0]
        original_name = self.profile_name(next(item for item in context_definitions(response) if item.cid == cid))
        address = row[3].strip()
        zero_address = not address or all(part == '0' for part in address.split('.'))
        if (row[2].casefold() == 'ims' or not zero_address or
                not all(re.fullmatch(r'\d+', value.strip()) for value in row[4:])):
            raise RuntimeError('PDP profile parameters are not supported')
        apn = row[2] if apn is None else apn
        pdp_type = row[1].upper() if pdp_type is None else pdp_type
        if not re.fullmatch(r'[A-Za-z0-9.-]{1,100}', apn) or apn.casefold() == 'ims':
            raise ValueError('invalid data APN')
        if pdp_type not in ('IP', 'IPV6', 'IPV4V6'):
            raise ValueError('unsupported PDP type')
        if name is not None and len(name.encode('utf-8')) > 255:
            raise ValueError('profile name is too long')
        if authentication is not None:
            if self.profile_db is None:
                raise RuntimeError('PDP authentication requires persistent operation tracking')
            mode, username, password = authentication
            existing_auth = self._authentication().get(cid)
            if mode is None or (mode != 0 and username is None):
                if existing_auth is None:
                    raise RuntimeError('existing PDP authentication is unavailable')
                old_mode, old_username = existing_auth
                mode = old_mode if mode is None else mode
                username = old_username if username is None else username
            if mode == 0:
                username = '' if username is None else username
                password = '' if password is None else password
            authentication = (mode, username, password)
            self._validate_authentication(authentication, allow_none=True)
        if name is not None:
            with self._profile_store():
                pass
        definition_changed = apn != row[2] or pdp_type != row[1].upper()
        if authentication is None and name is not None and not definition_changed:
            with self._profile_store() as (db, imei):
                db.execute('INSERT OR REPLACE INTO names VALUES (?,?,?,?,?)',
                           (imei, cid, apn, pdp_type, name))
            return
        parameters = ','.join(value.strip() for value in row[4:])
        self._begin_profile_change(cid, 'modify')
        if definition_changed:
            self.at.at(f'AT+CGDCONT={cid},"{pdp_type}","{apn}",,{parameters}')
            response = self.at.at('AT+CGDCONT?')
            rows = [next(csv.reader([line.split(':', 1)[1].strip()], skipinitialspace=True, strict=True))
                    for line in response.splitlines() if line.strip().startswith('+CGDCONT:')]
            matches = [item for item in rows if item and item[0].strip() == str(cid)]
            if (len(matches) != 1 or len(matches[0]) != 10 or
                    (matches[0][1].upper(), matches[0][2]) != (pdp_type, apn) or
                    [v.strip() for v in matches[0][4:]] != [v.strip() for v in row[4:]]):
                raise RuntimeError('PDP profile modification was not confirmed')
        if authentication is not None:
            mode, username, password = authentication
            command = (f'AT+ZGPCOAUTH={cid},"{username}","{password}",{mode}' if mode
                       else f'AT+ZGPCOAUTH={cid}')
            try:
                self.at.at(command)
            except Exception:
                raise RuntimeError('PDP authentication setting failed or is unconfirmed') from None
            actual = self._authentication().get(cid)
            if actual != ((mode, username) if mode else None):
                raise RuntimeError('PDP authentication setting was not confirmed')
        if name is not None or original_name:
            with self._profile_store() as (db, imei):
                db.execute('INSERT OR REPLACE INTO names VALUES (?,?,?,?,?)',
                           (imei, cid, apn, pdp_type, original_name if name is None else name))
        self._finish_profile_change(cid)

    def _authentication(self):
        response = self.at.at('AT+ZGPCOAUTH?')
        values = {}
        for line in response.splitlines():
            if line.strip().startswith('+ZGPCOAUTH:'):
                fields = next(csv.reader([line.split(':', 1)[1].strip()], skipinitialspace=True, strict=True))
                if len(fields) != 3:
                    raise RuntimeError('invalid PDP authentication response')
                cid, username, mode = int(fields[0]), fields[1], int(fields[2])
                if cid in values or mode not in (0, 1, 2, 3):
                    raise RuntimeError('invalid PDP authentication response')
                values[cid] = (mode, username)
        return values

    def profile_authentications(self):
        try:
            return self._authentication()
        except ATCommandError:
            return {}

    def profile_authentication(self, cid):
        return self.profile_authentications().get(cid)

    @staticmethod
    def _validate_authentication(authentication, allow_none=False):
        mode, username, password = authentication
        if (mode not in ((0, 1, 2, 3) if allow_none else (1, 2, 3)) or
                (mode == 0 and (username or password)) or any(len(value) > 64 or
                any(ord(ch) < 32 or ord(ch) > 126 or ch in '\\"' for ch in value)
                for value in (username, password))):
            raise ValueError('unsupported PDP authentication')

    def _clear_authentication(self, cid):
        if cid not in self.auth_owned:
            return
        mode, username, _ = self.auth_owned[cid]
        records = self._authentication()
        if cid in records:
            if records[cid] != (mode, username):
                raise RuntimeError('PDP authentication changed since activation')
            self.at.at(f'AT+ZGPCOAUTH={cid}')
            if cid in self._authentication():
                raise RuntimeError('PDP authentication removal was not confirmed')
        del self.auth_owned[cid]

    def check_authentication(self, contexts, authentication):
        for definition, _ in contexts:
            if definition.cid in self.auth_owned:
                if self.auth_owned[definition.cid] != authentication:
                    raise RuntimeError('PDP authentication differs from existing session')
            elif authentication is not None:
                raise RuntimeError('cannot verify authentication of existing PDP')

    def acquire_data(self, apn, cid=None, family=None, authentication=None):
        if family not in (None, 4, 6) or not apn or apn.casefold() == 'ims':
            raise RuntimeError('direct PDP requires a supported data family')
        return self._acquire(apn, cid, family, allow_create=self.create_profiles, authentication=authentication)

    def _acquire(self, apn, cid, family, allow_create, authentication=None):
        if authentication is not None:
            self._validate_authentication(authentication)
            if self.profile_db is None:
                raise RuntimeError('PDP authentication requires persistent operation tracking')
        existing = context_definitions(self.at.at('AT+CGDCONT?'))
        definitions = [item for item in existing
                       if item.apn.casefold() == apn.casefold() and item.cid in self.interfaces
                       and (cid is None or item.cid == cid)
                       and item.pdp_type in (('IP', 'IPV4V6') if family == 4 else
                                             ('IPV6', 'IPV4V6') if family == 6 else
                                             ('IP', 'IPV6', 'IPV4V6'))]
        create = False
        if not definitions and allow_create and cid is None:
            if not re.fullmatch(r'[A-Za-z0-9.-]{1,100}', apn):
                raise ValueError('invalid data APN')
            unused = set(self.interfaces) - {item.cid for item in existing} - self.pending_profiles() - self.created.keys()
            create = bool(unused)
        if not create and len(definitions) != 1:
            raise RuntimeError('cannot identify one mapped predefined PDP')
        if not create:
            target = definitions[0].cid
        activities = context_activity(self.at.at('AT+CGACT?'))
        if not activities:
            raise RuntimeError('PDP activity is unknown')
        if create:
            unused = {candidate for candidate in unused if activities.get(candidate) is not True}
            if not unused:
                raise RuntimeError('no inactive mapped PDP profile is available')
            target = min(unused)
        interface = self.interfaces[target]
        if target in self.pending_profiles() or target in self.created:
            raise RuntimeError('PDP activation outcome or ownership already recorded')
        activity = activities.get(target)
        if (not create and activity is not False) or (create and activity is True):
            raise RuntimeError('mapped PDP is not confirmed inactive')
        link = self.device('ip', '-o', 'link', 'show', interface)
        match = re.search(r'<([^>]*)>', link)
        addresses = self.device('ip', '-o', 'addr', 'show', 'dev', interface)
        if not match or 'UP' in match.group(1).split(',') or re.search(r'\binet6?\s', addresses):
            raise RuntimeError('mapped interface is not idle')
        for version in ('-4', '-6'):
            routes = self.device('ip', version, 'route', 'show', 'table', 'all')
            if re.search(r'\bdev\s+' + re.escape(interface) + r'(?:\s|$)', routes):
                raise RuntimeError('mapped interface already has routes')
        if authentication is not None and target in self._authentication():
            raise RuntimeError('PDP already has authentication that cannot be restored')
        self.pending.add(target)
        if create:
            self._begin_profile_change(target, 'create')
            self.at.at(f'AT+CGDCONT={target},"IPV4V6","{apn}",,0,0,0,0,0,0')
            definitions = [item for item in context_definitions(self.at.at('AT+CGDCONT?'))
                           if item.cid == target]
            if len(definitions) != 1 or (definitions[0].apn, definitions[0].pdp_type) != (apn, 'IPV4V6'):
                raise RuntimeError('direct PDP definition was not confirmed')
            self._finish_profile_change(target)
        self._begin_profile_change(target, 'activate-auth' if authentication is not None else 'activate')
        if authentication is not None:
            mode, username, password = authentication
            self.auth_owned[target] = authentication
            try:
                self.at.at(f'AT+ZGPCOAUTH={target},"{username}","{password}",{mode}')
            except RuntimeError:
                raise RuntimeError('PDP authentication setting failed or is unconfirmed') from None
            if self._authentication().get(target) != (mode, username):
                raise RuntimeError('PDP authentication setting was not confirmed')
        try:
            self.at.at(f'AT+CGACT=1,{target}', timeout=25)
        except ATCommandError:
            if context_activity(self.at.at('AT+CGACT?')).get(target) is False:
                self._clear_authentication(target)
                self._finish_profile_change(target)
            raise
        deadline = time.monotonic() + 15
        try:
            while True:
                runtime = [(item, context) for item, context in active_runtime_contexts(self.at, apn)
                           if item.cid == target and context.local is not None]
                available = {context.local.version for _, context in runtime}
                selected = family if family is not None else next((v for v in (6, 4) if v in available), None)
                contexts = [(item, context) for item, context in runtime if context.local.version == selected]
                if len(contexts) == 1:
                    family = selected
                    break
                if time.monotonic() >= deadline:
                    logging.warning('direct PDP %d requested family %s; available address families: %s',
                                    target, family, sorted(available))
                    raise RuntimeError('direct PDP activation result is not confirmed')
                time.sleep(1)
        except (OSError, RuntimeError, ValueError) as error:
            try:
                self.release_unaddressed(target, definitions[0], interface)
            except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as cleanup_error:
                logging.warning('cannot release unaddressed direct PDP after %s: %s', error, cleanup_error)
            raise
        address = contexts[0][1].local
        self.created[target] = self.identity(contexts)
        self.configured[target] = (interface, address)
        try:
            if family == 4:
                self.device('ip', 'addr', 'add', f'{address}/{self.prefix}', 'dev', interface)
                self.device('ip', 'link', 'set', interface, 'up')
            else:
                if not address.is_link_local:
                    raise RuntimeError('direct IPv6 PDP did not provide a link-local identifier')
                link_address = ipaddress.IPv6Interface(f'{address}/64')
                self.ipv6_owned[target] = {link_address}
                self.device('ip', 'link', 'set', interface, 'up')
                self.device('ip', '-6', 'addr', 'add', str(link_address), 'dev', interface)
                prefix = discover_prefix(self.serial, interface, address)
                global_address = address_from_prefix(prefix, address)
                self.ipv6_owned[target].add(global_address)
                self.configured[target] = (interface, global_address.ip)
                self.device('ip', '-6', 'addr', 'add', str(global_address), 'dev', interface)
        except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
            self.release_reservation_safely(target, contexts)
            raise
        self.pending.remove(target)
        return contexts

    def prepare_family(self, contexts, family):
        """Add the second address family to an already owned dual-stack PDP."""
        uncertain = self.pending_profiles() - self.created.keys()
        if any(definition.cid in uncertain for definition, _ in contexts):
            raise RuntimeError('active PDP has an unverified prior operation')
        if family not in (4, 6):
            return
        candidates = [(definition, context) for definition, context in contexts
                      if context.local is not None and context.local.version == family]
        if len(candidates) != 1:
            return
        definition, context = candidates[0]
        cid = definition.cid
        if cid not in self.configured:
            return
        interface, primary = self.configured[cid]
        if primary.version == family or (family == 6 and cid in self.ipv6_owned) or (family == 4 and cid in self.ipv4_owned):
            return
        if not self.created[cid].issubset(self.identity(contexts)):
            raise RuntimeError('direct PDP changed before adding address family')
        if family == 4:
            owned = ipaddress.IPv4Interface(f'{context.local}/{self.prefix}')
            self.ipv4_owned[cid] = owned
            try:
                self.device('ip', 'addr', 'add', str(owned), 'dev', interface)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                current = self.device('ip', '-o', 'addr', 'show', 'dev', interface)
                if str(owned) in re.findall(r'\binet\s+(\S+)', current):
                    self.device('ip', 'addr', 'del', str(owned), 'dev', interface)
                del self.ipv4_owned[cid]
                raise
            return
        if not context.local.is_link_local:
            raise RuntimeError('direct PDP did not provide a link-local IPv6 identifier')
        link_address = ipaddress.IPv6Interface(f'{context.local}/64')
        self.ipv6_owned[cid] = {link_address}
        try:
            self.device('ip', '-6', 'addr', 'add', str(link_address), 'dev', interface)
            prefix = discover_prefix(self.serial, interface, context.local)
            global_address = address_from_prefix(prefix, context.local)
            self.ipv6_owned[cid].add(global_address)
            self.device('ip', '-6', 'addr', 'add', str(global_address), 'dev', interface)
        except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
            addresses = self.device('ip', '-o', 'addr', 'show', 'dev', interface)
            current = {ipaddress.IPv6Interface(a) for a in re.findall(r'\binet6\s+(\S+)', addresses)}
            for owned in self.ipv6_owned[cid] & current:
                self.device('ip', '-6', 'addr', 'del', str(owned), 'dev', interface)
            del self.ipv6_owned[cid]
            raise

    def release_unaddressed(self, cid, definition, interface):
        definitions = [item for item in context_definitions(self.at.at('AT+CGDCONT?')) if item.cid == cid]
        if definitions != [definition]:
            raise RuntimeError('direct PDP definition changed during activation')
        active = context_activity(self.at.at('AT+CGACT?')).get(cid)
        if active is None:
            raise RuntimeError('direct PDP activity is unknown')
        if not active:
            self._clear_authentication(cid)
            self._finish_profile_change(cid)
            return
        link = self.device('ip', '-o', 'link', 'show', interface)
        match = re.search(r'<([^>]*)>', link)
        addresses = self.device('ip', '-o', 'addr', 'show', 'dev', interface)
        if not match or 'UP' in match.group(1).split(',') or re.search(r'\binet6?\s', addresses):
            raise RuntimeError('direct PDP interface is no longer idle')
        for version in ('-4', '-6'):
            routes = self.device('ip', version, 'route', 'show', 'table', 'all')
            if re.search(r'\bdev\s+' + re.escape(interface) + r'(?:\s|$)', routes):
                raise RuntimeError('direct PDP interface acquired routes')
        self.at.at(f'AT+CGACT=0,{cid}', timeout=25)
        if context_activity(self.at.at('AT+CGACT?')).get(cid) is not False:
            raise RuntimeError('direct PDP deactivation was not confirmed')
        self._clear_authentication(cid)
        self._finish_profile_change(cid)
        print(f'Unaddressed direct PDP {cid} released.', flush=True)

    def release_reservation_safely(self, cid, contexts):
        if cid not in self.configured:
            return False
        interface, address = self.configured[cid]
        try:
            self.release(cid, interface, address)
        except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as error:
            logging.warning('cannot release direct PDP: %s', error)
            return False
        return cid not in self.created

    def retry_unattached(self, attached):
        for cid in set(self.configured) - set(attached):
            self.release_reservation_safely(cid, ())

    def release(self, cid, interface, address):
        if cid not in self.created:
            return
        stored_interface, stored_address = self.configured[cid]
        owned_addresses = {stored_address} | {item.ip for item in self.ipv6_owned.get(cid, set())}
        if cid in self.ipv4_owned:
            owned_addresses.add(self.ipv4_owned[cid].ip)
        if interface != stored_interface or address not in owned_addresses:
            raise RuntimeError('direct PDP interface ownership is uncertain')
        active = context_activity(self.at.at('AT+CGACT?')).get(cid)
        if active is None:
            raise RuntimeError('direct PDP activity is unknown')
        if active:
            contexts = [(item, context) for item, context in active_runtime_contexts(self.at, None)
                        if item.cid == cid]
            if not self.created[cid].issubset(self.identity(contexts)):
                raise RuntimeError('direct PDP changed since activation')
        for version in ('-4', '-6'):
            routes = self.device('ip', version, 'route', 'show', 'table', 'all')
            rules = self.device('ip', version, 'rule', 'show')
            if shared_default_route(routes, rules, interface, address):
                raise RuntimeError('direct PDP interface carries a shared default route')
        addresses = self.device('ip', '-o', 'addr', 'show', 'dev', interface)
        ipv4 = re.findall(r'\binet\s+(\S+)', addresses)
        ipv6 = re.findall(r'\binet6\s+(\S+)', addresses)
        owned6 = self.ipv6_owned.get(cid, set())
        expected4 = ([f'{stored_address}/{self.prefix}'] if stored_address.version == 4 else
                     [str(self.ipv4_owned[cid])] if cid in self.ipv4_owned else [])
        if (ipv4 not in ([], expected4) or
                any(not ipaddress.IPv6Interface(a).ip.is_link_local and
                    ipaddress.IPv6Interface(a) not in owned6 for a in ipv6)):
            raise RuntimeError('direct PDP interface addresses changed')
        if ipv4:
            self.device('ip', 'addr', 'del', expected4[0], 'dev', interface)
        for owned in owned6:
            if str(owned) in ipv6:
                self.device('ip', '-6', 'addr', 'del', str(owned), 'dev', interface)
        link = self.device('ip', '-o', 'link', 'show', interface)
        match = re.search(r'<([^>]*)>', link)
        if not match:
            raise RuntimeError('direct PDP interface state is unknown')
        if 'UP' in match.group(1).split(','):
            self.device('ip', 'link', 'set', interface, 'down')
        if active:
            self.at.at(f'AT+CGACT=0,{cid}', timeout=25)
            if context_activity(self.at.at('AT+CGACT?')).get(cid) is not False:
                raise RuntimeError('direct PDP deactivation was not confirmed')
        self._clear_authentication(cid)
        del self.configured[cid]
        self.ipv6_owned.pop(cid, None)
        self.ipv4_owned.pop(cid, None)
        del self.created[cid]
        self._finish_profile_change(cid)
        print(f'Direct PDP {cid} and interface {interface} released.', flush=True)
