"""Expose current AT PDP definitions as read-only QMI WDS profiles."""
import struct
import subprocess
import logging
import ipaddress
import time

from .pdp import context_activity, context_definitions, qmi_runtime_tlvs, runtime_contexts
from .uim import Malformed, Unsupported
from .vendor_apn import qmi_vendor_profiles, vendor_families


class PDPChanged(RuntimeError):
    """A fresh runtime response identifies a different underlying PDP."""


class WDS:
    def __init__(self, at, wda=None, relay_factory=None, vendor_profiles=None, vendor_control=None, activator=None, direct_profiles=None, relay_failure=None):
        self.at = at
        self.wda = wda
        self.bindings = {}
        self.families = {}
        self.relay_factory = relay_factory
        self.vendor_profiles = vendor_profiles
        self.vendor_control = vendor_control
        self.activator = activator
        self.direct_profiles = direct_profiles
        self.relay_failure = relay_failure
        self.reported_failures = set()
        self.sessions = {}
        self.uncertain_relays = set()
        self.next_handle = 1
        self.disconnected = set()
        self.next_status_poll = 0
        self.suppressed = set()
        self.extended = set()
        self.runtime_snapshots = {}
        self.profile_filters = {}
        self.profile_clients = set()
        self.profile_snapshots = {}
        self.profile_auth_revisions = {}
        self.next_profile_poll = 0

    def profile_snapshot(self):
        definitions, vendor = self.profiles()
        names = self.direct_profiles.profile_names(definitions) if self.direct_profiles is not None else {}
        auth = self.direct_profiles.profile_authentications() if self.direct_profiles is not None else {}
        snapshot = {item.cid: (item, names.get(item.cid, ''), auth.get(item.cid),
                               self.profile_auth_revisions.get(item.cid, 0)) for item in definitions}
        snapshot.update({index: (item, vendor.get(index + 1) if item.family == 4 and
                                vendor_families(item, vendor) == {4, 6} else None)
                         for index, item in vendor.items()
                         if not (self.vendor_control is not None and item.family == 6 and
                                 vendor_families(item, vendor) == {4, 6})})
        return snapshot

    def poll_profile_events(self, now):
        if not self.profile_clients or now < self.next_profile_poll:
            return []
        self.next_profile_poll = now + 10
        try:
            current = self.profile_snapshot()
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as error:
            logging.warning('cannot poll WDS profiles: %s', error)
            return []
        indications = []
        for client in self.profile_clients:
            previous = self.profile_snapshots.get(client, current)
            for index in sorted(self.profile_filters.get(client, set())):
                before, after = previous.get(index), current.get(index)
                if before == after:
                    continue
                change = 1 if before is None else 2 if after is None else 3
                if change:
                    payload = struct.pack('<BHBBB', 0x10, 3, 0, index, change)
                    body = struct.pack('<BHHH', 4, 0, 0xA8, len(payload)) + payload
                    indications.append(struct.pack('<BHBBB', 1, len(body) + 5, 0x80, 1, client) + body)
            self.profile_snapshots[client] = current
        return indications

    def profiles(self):
        definitions = context_definitions(self.at.at('AT+CGDCONT?'))
        if self.vendor_profiles is None:
            return definitions, {}
        try:
            vendor = qmi_vendor_profiles(self.vendor_profiles(), {item.cid for item in definitions})
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            raise RuntimeError('cannot read vendor APN profiles') from error
        return definitions, vendor

    def default_profile(self, vendor):
        if self.vendor_control is None:
            raise Unsupported()
        state = self.vendor_control.selection()
        if state['apn_mode'] != 'manual':
            raise Unsupported()
        try:
            index = int(state['apn_index'])
        except ValueError as error:
            raise RuntimeError('invalid vendor default APN index') from error
        candidates = [(qmi_id, item) for qmi_id, item in vendor.items() if item.index == index]
        if len(candidates) == 2:
            candidates = [(qmi_id, item) for qmi_id, item in candidates
                          if item.family == 4 and vendor_families(item, vendor) == {4, 6}]
        if len(candidates) != 1:
            raise Unsupported()
        qmi_id, item = candidates[0]
        prefix = 'APN_configtmp' if item.family == 4 else 'ipv6_APN_configtmp'
        fields = state[prefix + str(index)].split('($)')
        identity = (item.name, item.apn, item.authentication, item.username, item.pdp_type)
        if len(fields) < 8 or (fields[0], fields[1], fields[4].lower(), fields[5], fields[7]) != identity:
            raise RuntimeError('vendor default APN changed during query')
        return qmi_id, item

    def end_session(self, client):
        session = self.sessions.get(client)
        if session:
            started = time.monotonic()
            session[1].close()
            relay_elapsed = time.monotonic() - started
            if self.activator is not None:
                self.release_pdp(session[2].cid, session[1].interface, session[3].ip, client)
            elapsed = time.monotonic() - started
            if elapsed >= 3:
                logging.warning('WDS session release took %.1fs (relay %.1fs, PDP %.1fs)',
                                elapsed, relay_elapsed, elapsed - relay_elapsed)
            del self.sessions[client]
            self.reported_failures.discard(client)

    def release_pdp(self, cid, interface, address, excluding=None):
        if self.activator is not None and not any(owner != excluding and other[2].cid == cid
                                                  for owner, other in self.sessions.items()):
            self.activator.release(cid, interface, address)

    def client_in_use(self, client):
        return client in self.sessions

    def release(self, client):
        try:
            self.end_session(client)
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as error:
            logging.warning('cannot release WDS session: %s', error)
        self.bindings.pop(client, None)
        self.families.pop(client, None)
        if client in self.sessions:
            self.disconnected.add(client)
        else:
            self.disconnected.discard(client)
        self.suppressed.discard(client)
        self.extended.discard(client)
        self.runtime_snapshots.pop(client, None)
        self.profile_filters.pop(client, None)
        self.profile_clients.discard(client)
        self.profile_snapshots.pop(client, None)

    def poll_events(self, now=None):
        now = time.monotonic() if now is None else now
        indications = self.poll_profile_events(now)
        if not self.sessions or now < self.next_status_poll:
            return indications
        self.next_status_poll = now + 5
        activity = {}
        if any(session[1].running for session in self.sessions.values()):
            try:
                response = self.at.at('AT+CGACT?')
                if '+CGACT:' not in response:
                    raise RuntimeError('missing PDP activity response')
                activity = context_activity(response)
            except (RuntimeError, ValueError) as error:
                logging.warning('cannot poll WDS PDP status: %s', error)
        for client, session in self.sessions.items():
            if client in self.disconnected:
                relay = session[1]
                if (self.relay_failure and client not in self.reported_failures and
                        getattr(relay, 'is_ims', False) is True and relay.error is not None and
                        not relay.thread.is_alive() and relay.cleanup_error is None):
                    self.reported_failures.add(client)
                    self.relay_failure()
                continue
            if session[1].running and activity.get(session[2].cid) is not False:
                changed = False
                current = None
                if (activity.get(session[2].cid) is True and
                        (client in self.extended or getattr(session[1], 'shared_ipv4', False) is True)):
                    try:
                        current = dict(self.request(client, 0x2D, {}))
                    except PDPChanged as error:
                        logging.warning('WDS PDP changed: %s', error)
                        changed = True
                    except (RuntimeError, ValueError) as error:
                        logging.warning('cannot poll WDS runtime settings: %s', error)
                if current is not None and client in self.extended:
                    previous = self.runtime_snapshots.get(client)
                    self.runtime_snapshots[client] = current
                    if previous is not None:
                        fields = ((3, (0x14,)), (4, (0x15, 0x16, 0x27, 0x28)), (8, (0x1E, 0x25)),
                                  (9, (0x20, 0x21, 0x26)), (11, (0x23, 0x2E)), (13, (0x29,)), (15, (0x2B,)))
                        mask = sum(1 << bit for bit, tags in fields
                                   if any(previous.get(tag) != current.get(tag) for tag in tags))
                        if mask:
                            payload = struct.pack('<BHI', 0x10, 4, mask)
                            body = struct.pack('<BHHH', 4, 0, 0x8C, len(payload)) + payload
                            indications.append(struct.pack('<BHBBB', 1, len(body) + 5, 0x80, 1, client) + body)
                if not changed:
                    continue
            session[1].request_stop()
            self.disconnected.add(client)
            self.runtime_snapshots.pop(client, None)
            if client in self.suppressed:
                continue
            payload = struct.pack('<BHBB', 1, 2, 1, 0)
            body = struct.pack('<BHHH', 4, 0, 0x22, len(payload)) + payload
            indications.append(struct.pack('<BHBBB', 1, len(body) + 5, 0x80, 1, client) + body)
        return indications

    def shutdown(self):
        for client in list(self.sessions):
            self.release(client)
        retry = getattr(self.activator, 'retry_unattached', None)
        if retry is not None:
            retry({session[2].cid for session in self.sessions.values()} | self.uncertain_relays)

    def live_session(self, client):
        session = self.sessions.get(client)
        if session is None or client in self.disconnected or not session[1].running:
            raise RuntimeError('IMS data session is not running')
        return session

    def request(self, client, message, tlvs):
        if message == 0x03:
            if set(tlvs) - {0x11, 0x12, 0x19}:
                raise Unsupported()
            for value in tlvs.values():
                if len(value) != 1 or value[0] not in (0, 1):
                    raise Malformed()
            if 0x19 in tlvs:
                if tlvs[0x19] == b'\x01' and client not in self.profile_clients:
                    self.profile_snapshots[client] = self.profile_snapshot()
                    self.profile_clients.add(client)
                elif tlvs[0x19] == b'\x00':
                    self.profile_clients.discard(client)
                    self.profile_snapshots.pop(client, None)
            if 0x11 in tlvs:
                (self.suppressed.add if tlvs[0x11] == b'\x01' else self.suppressed.discard)(client)
            if 0x12 in tlvs:
                was_enabled = client in self.extended
                (self.extended.add if tlvs[0x12] == b'\x01' else self.extended.discard)(client)
                if was_enabled != (client in self.extended):
                    self.runtime_snapshots.pop(client, None)
            return []
        if message == 0xA7:
            if set(tlvs) != {0x10}:
                raise Unsupported()
            value = tlvs[0x10]
            if not value or len(value) != 1 + 2 * value[0]:
                raise Malformed()
            profiles = [(value[i], value[i + 1]) for i in range(1, len(value), 2)]
            if any(kind != 0 for kind, _ in profiles):
                raise Unsupported()
            if client in self.profile_clients:
                snapshot = self.profile_snapshot()
                self.profile_snapshots[client] = snapshot
            self.profile_filters[client] = {index for _, index in profiles}
            return []
        if message == 0x20:
            logging.info('WDS start client=%d mux=%s family=%s tags=%s', client,
                         self.bindings.get(client), self.families.get(client), sorted(tlvs))
            for owner, session in list(self.sessions.items()):
                if not session[1].running:
                    try:
                        self.end_session(owner)
                    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as error:
                        logging.warning('cannot release WDS session: %s', error)
                    else:
                        self.disconnected.discard(owner)
                        self.runtime_snapshots.pop(owner, None)
            if self.relay_factory is None or client in self.sessions:
                raise Unsupported()
            mux = self.bindings.get(client)
            if mux is None and (self.wda is None or self.wda.mode() != 0):
                raise Unsupported()
            unsupported_tlvs = set(tlvs) - {0x14, 0x16, 0x17, 0x18, 0x19, 0x30, 0x31, 0x35}
            if unsupported_tlvs:
                logging.warning('unsupported WDS start TLVs: %s', sorted(unsupported_tlvs))
                raise Unsupported()
            authentication = None
            if set(tlvs) & {0x16, 0x17, 0x18}:
                if self.direct_profiles is None:
                    raise Unsupported()
                mask = tlvs.get(0x16, b'')
                if len(mask) != 1:
                    raise Malformed()
                if mask[0] not in (1, 2, 3):
                    raise Unsupported()
                try:
                    username = tlvs.get(0x17, b'').decode('ascii')
                    password = tlvs.get(0x18, b'').decode('ascii')
                except UnicodeDecodeError:
                    raise Unsupported() from None
                authentication = (mask[0], username, password)
            preference = tlvs.get(0x19)
            if preference is not None and len(preference) != 1:
                raise Malformed()
            if preference is not None and preference[0] not in (4, 6, 8):
                raise Unsupported()
            selected = preference[0] if preference is not None and preference[0] in (4, 6) else None
            configured = self.families.get(client)
            if selected is not None and configured is not None and selected != configured:
                raise Unsupported()
            family = selected or configured
            if family is not None and any(self.bindings.get(owner) == mux and session[3].version == family
                   for owner, session in self.sessions.items()):
                raise Unsupported()
            if tlvs.get(0x30, b'\x01') != b'\x01' or tlvs.get(0x35, b'\x01') != b'\x01':
                raise Unsupported()
            definitions, vendor = self.profiles()
            profile = tlvs.get(0x31)
            if profile is not None and len(profile) != 1:
                raise Malformed()
            requested = tlvs.get(0x14, b'').decode('ascii')
            cid = None
            if profile is not None:
                definition = next((d for d in definitions if d.cid == profile[0]), None)
                vendor_profile = vendor.get(profile[0])
                if definition is not None:
                    cid = definition.cid
                    profile_apn = definition.apn
                elif vendor_profile is not None:
                    profile_apn = vendor_profile.apn
                    supported = vendor_families(vendor_profile, vendor)
                    if family is not None and family not in supported:
                        raise Unsupported()
                    if family is None and len(supported) == 1:
                        family = vendor_profile.family
                    if vendor_profile.authentication != 'none' or vendor_profile.username:
                        raise Unsupported()
                else:
                    raise Unsupported()
                if requested and requested.casefold() != profile_apn.casefold():
                    raise Unsupported()
                requested = profile_apn
            elif not requested and self.vendor_control is not None:
                _, vendor_profile = self.default_profile(vendor)
                supported = vendor_families(vendor_profile, vendor)
                if ((family is not None and family not in supported) or
                        vendor_profile.authentication != 'none' or vendor_profile.username):
                    raise Unsupported()
                if family is None and len(supported) == 1:
                    family = vendor_profile.family
                requested = vendor_profile.apn
            if not requested:
                raise Unsupported()
            relay = self.relay_factory()
            try:
                options = {}
                if cid is not None:
                    options['cid'] = cid
                if requested.casefold() != 'ims':
                    options['apn'] = requested
                if authentication is not None:
                    if requested.casefold() == 'ims':
                        raise Unsupported()
                    options['authentication'] = authentication
                if family != 6:
                    options['family'] = family
                context, address = relay.start(mux, **options)
            except Exception as error:
                if getattr(relay, 'start_cleanup_complete', False):
                    try:
                        self.release_pdp(relay.context.cid, relay.interface, relay.local.ip)
                    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as cleanup_error:
                        logging.warning('cannot release IMS PDP after relay failure: %s', cleanup_error)
                elif isinstance(getattr(relay, 'cid', None), int):
                    self.uncertain_relays.add(relay.cid)
                if isinstance(error, (OSError, subprocess.SubprocessError, TimeoutError)):
                    raise RuntimeError(f'cannot start IMS relay: {type(error).__name__}: {error}') from error
                raise
            if ((cid is not None and cid != context.cid) or
                    (family is not None and family != address.version) or
                    any(self.bindings.get(owner) == mux and session[3].version == address.version
                        for owner, session in self.sessions.items())):
                relay.close()
                if self.activator is not None:
                    self.release_pdp(context.cid, relay.interface, address.ip)
                raise Unsupported()
            handle = self.next_handle
            self.next_handle = self.next_handle % 0xffffffff + 1
            self.sessions[client] = (handle, relay, context, address)
            return [(1, struct.pack('<I', handle))]
        if message == 0x21:
            handle = tlvs[1]
            if len(handle) != 4:
                raise Malformed()
            session = self.sessions.get(client)
            if session is None or struct.unpack('<I', handle)[0] != session[0]:
                raise Malformed()
            self.end_session(client)
            self.disconnected.discard(client)
            self.runtime_snapshots.pop(client, None)
            return []
        if message == 0x22:
            session = self.sessions.get(client)
            connected = bool(session and client not in self.disconnected and session[1].running)
            values = [(1, b'\x02' if connected else b'\x01')]
            if set(tlvs) - {0x10}:
                raise Unsupported()
            mask = tlvs.get(0x10, b'\0\0\0\0')
            if len(mask) != 4:
                raise Malformed()
            mask = int.from_bytes(mask, 'little')
            if connected and mask:
                runtime = dict(self.request(client, 0x2D, {}))
                fields = ((15, 0x2B, 0x10), (8, 0x1E, 0x11), (8, 0x25, 0x12),
                          (9, 0x20, 0x13), (9, 0x21, 0x14), (9, 0x26, 0x15),
                          (4, 0x15, 0x16), (4, 0x16, 0x17), (4, 0x27, 0x18),
                          (4, 0x28, 0x19), (13, 0x29, 0x1A))
                values.extend((target, runtime[source]) for bit, source, target in fields
                              if mask & (1 << bit) and source in runtime)
            return values
        if message == 0x24:
            value = tlvs[1]
            if len(value) != 4:
                raise Malformed()
            if set(tlvs) != {1}:
                raise Unsupported()
            mask = int.from_bytes(value, 'little')
            if mask & ~0x3ff:
                raise Unsupported()
            _handle, relay, _context, _address = self.live_session(client)
            counters = relay.statistics
            fields = ((0, 0x10, '<I', counters[0] & 0xffffffff),
                      (1, 0x11, '<I', counters[1] & 0xffffffff),
                      (6, 0x19, '<Q', counters[2]), (7, 0x1a, '<Q', counters[3]))
            return [(tag, struct.pack(fmt, count)) for bit, tag, fmt, count in fields if mask & (1 << bit)]
        if message == 0x2D:
            _handle, relay, context, address = self.live_session(client)
            activity = context_activity(self.at.at('AT+CGACT?')).get(context.cid)
            if activity is not True:
                raise RuntimeError('IMS PDP is inactive' if activity is False else 'IMS PDP activity is unknown')
            candidates = runtime_contexts(self.at.at(f'AT+CGCONTRDP={context.cid}'))
            family = address.version
            source = relay.pdp_address if getattr(relay, 'shared_ipv4', False) is True else address.ip
            current = [item for item in candidates
                       if item.cid == context.cid and item.bearer_id == context.bearer_id
                       and item.apn.casefold() == context.apn.casefold()
                       and item.local is not None and item.local.version == family
                       and (item.local == source or
                            (family == 6 and item.local.is_link_local and
                             item.local.packed[8:] == address.ip.packed[8:]))]
            if len(current) != 1:
                if not current and any(item.cid == context.cid and item.local is not None and item.local.version == family
                                       for item in candidates):
                    raise PDPChanged('IMS PDP runtime no longer matches relay address')
                raise RuntimeError('IMS PDP runtime no longer matches relay address')
            values = qmi_runtime_tlvs(current[0], family, address)
            if getattr(relay, 'shared_ipv4', False) is True:
                values = [(tag, value) for tag, value in values if tag != 0x20]
                values.append((0x20, relay.virtual_gateway.packed[::-1]))
            if family == 6:
                values.append((0x26, ipaddress.IPv6Address('fe80::1').packed + b'\x80'))
            elif not any(tag == 0x20 for tag, _ in values):
                # Raw IP uses a virtual point-to-point peer, not a carrier gateway.
                peer = ipaddress.IPv4Address(int(address.ip) ^ 1)
                values = [(tag, value) for tag, value in values if tag != 0x21]
                values.extend(((0x20, peer.packed[::-1]), (0x21, b'\xfe\xff\xff\xff')))
            return values + [(0x29, struct.pack('<I', relay.mtu)), (0x2B, bytes([family]))]
        if message == 0xA2:
            if client in self.sessions:
                raise Unsupported()
            if self.wda is None or set(tlvs) - {0x10, 0x11, 0x12, 0x13}:
                raise Unsupported()
            if 0x10 in tlvs:
                self.wda.endpoint(tlvs[0x10])
            if 0x12 in tlvs:
                if len(tlvs[0x12]) != 1:
                    raise Malformed()
                if tlvs[0x12] != b'\x00':
                    raise Unsupported()
            if 0x13 in tlvs:
                if len(tlvs[0x13]) != 4:
                    raise Malformed()
                if tlvs[0x13] != struct.pack('<I', 1):
                    raise Unsupported()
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
            if client in self.sessions:
                raise Unsupported()
            family = tlvs[1]
            if len(family) != 1:
                raise Malformed()
            if set(tlvs) != {1} or family[0] not in (4, 6):
                raise Unsupported()
            self.families[client] = family[0]
            return []
        if message == 0x49 and self.vendor_control is not None:
            selector = tlvs[1]
            if len(selector) != 2:
                raise Malformed()
            if set(tlvs) != {1} or selector != b'\0\x01':
                raise Unsupported()
            _, vendor = self.profiles()
            qmi_id, _ = self.default_profile(vendor)
            return [(1, bytes([qmi_id]))]
        if message == 0x4a and self.vendor_control is not None:
            selector = tlvs[1]
            if len(selector) != 3:
                raise Malformed()
            if set(tlvs) != {1} or selector[:2] != b'\0\x01':
                raise Unsupported()
            _, vendor = self.profiles()
            item = vendor.get(selector[2])
            if item is None:
                raise Unsupported()
            families = vendor_families(item, vendor)
            other = vendor.get(128 + 2 * item.index + (item.family == 4))
            if ((len(families) == 2 and item.family != 4) or
                    (len(families) == 1 and (other is not None or
                     item.pdp_type.upper() != ('IP' if item.family == 4 else 'IPV6')))):
                raise Unsupported()
            self.vendor_control.set_default(item)
            return []
        if message == 0x27 and self.direct_profiles is not None:
            if set(tlvs) - {1, 0x10, 0x11, 0x14, 0x1b, 0x1c, 0x1d, 0x2f, 0xdd}:
                raise Unsupported()
            for tag, size in ((1, 1), (0x11, 1), (0x1d, 1), (0x2f, 1), (0xdd, 8)):
                if tag in tlvs and len(tlvs[tag]) != size:
                    raise Malformed()
            if (tlvs[1] != b'\0' or tlvs.get(0x1d, b'\0')[0] not in (0, 1, 2, 3) or
                    tlvs.get(0x2f, b'\0') != b'\0' or tlvs.get(0xdd, bytes(8)) != bytes(8)):
                raise Unsupported()
            mode = tlvs.get(0x1d, b'\0')[0]
            username = tlvs.get(0x1b, b'').decode('ascii')
            password = tlvs.get(0x1c, b'').decode('ascii')
            if not mode and (username or password):
                raise Unsupported()
            types = {0: 'IP', 2: 'IPV6', 3: 'IPV4V6'}
            pdp_type = types.get(tlvs.get(0x11, b'\0')[0])
            if pdp_type is None or 0x14 not in tlvs:
                raise Unsupported()
            args = (tlvs[0x14].decode('ascii'), pdp_type, tlvs.get(0x10, b'').decode('utf-8'))
            if mode:
                cid = self.direct_profiles.create_profile(*args, authentication=(mode, username, password))
            else:
                cid = self.direct_profiles.create_profile(*args)
            return [(1, bytes((0, cid)))]
        if message == 0x27 and self.vendor_control is not None:
            if set(tlvs) - {1, 0x10, 0x11, 0x14, 0x1b, 0x1c, 0x1d, 0x2f, 0xdd}:
                raise Unsupported()
            for tag, size in ((1, 1), (0x11, 1), (0x1d, 1), (0x2f, 1), (0xdd, 8)):
                if tag in tlvs and len(tlvs[tag]) != size:
                    raise Malformed()
            if (tlvs[1] != b'\0' or tlvs.get(0x11) not in (b'\0', b'\x02', b'\x03') or
                    tlvs.get(0x1d, b'\0')[0] not in (0, 1, 2, 3) or
                    tlvs.get(0x2f, b'\0') != b'\0' or
                    int.from_bytes(tlvs.get(0xdd, b'\0' * 8), 'little') != 0):
                raise Unsupported()
            name = tlvs[0x10].decode('utf-8')
            apn = tlvs[0x14].decode('ascii')
            authentication = ('none', 'pap', 'chap', 'pap_chap')[tlvs.get(0x1d, b'\0')[0]]
            username = tlvs.get(0x1b, b'').decode('utf-8')
            password = tlvs.get(0x1c, b'').decode('utf-8')
            if authentication == 'none' and (username or password):
                raise Unsupported()
            pdp_type = {0: 'IP', 2: 'IPv6', 3: 'IPv4v6'}[tlvs[0x11][0]]
            definitions, _ = self.profiles()
            index = self.vendor_control.create(name, apn, {item.cid for item in definitions},
                                               authentication, username, password, pdp_type)
            return [(1, bytes((0, 128 + 2 * index + (pdp_type == 'IPv6'))))]
        if message == 0x28 and self.direct_profiles is not None:
            if set(tlvs) - {1, 0x10, 0x11, 0x14, 0x1b, 0x1c, 0x1d} or not (set(tlvs) - {1}):
                raise Unsupported()
            profile = tlvs[1]
            if len(profile) != 2 or any(len(tlvs[tag]) != 1 for tag in (0x11, 0x1d) if tag in tlvs):
                raise Malformed()
            if profile[0] != 0:
                raise Unsupported()
            types = {0: 'IP', 2: 'IPV6', 3: 'IPV4V6'}
            pdp_type = types.get(tlvs[0x11][0]) if 0x11 in tlvs else None
            if 0x11 in tlvs and pdp_type is None:
                raise Unsupported()
            apn = tlvs[0x14].decode('ascii') if 0x14 in tlvs else None
            name = tlvs[0x10].decode('utf-8') if 0x10 in tlvs else None
            authentication = None
            if {0x1b, 0x1c, 0x1d} & set(tlvs):
                mode = tlvs[0x1d][0] if 0x1d in tlvs else None
                if mode is not None and mode not in (0, 1, 2, 3):
                    raise Unsupported()
                if mode != 0 and 0x1c not in tlvs:
                    raise Unsupported()
                username = tlvs[0x1b].decode('ascii') if 0x1b in tlvs else None
                password = tlvs[0x1c].decode('ascii') if 0x1c in tlvs else None
                if mode == 0 and (username or password):
                    raise Unsupported()
                authentication = (mode, username, password)
            if authentication is not None:
                self.direct_profiles.update_profile(profile[1], apn, pdp_type, name, authentication=authentication)
                self.profile_auth_revisions[profile[1]] = self.profile_auth_revisions.get(profile[1], 0) + 1
            else:
                self.direct_profiles.update_profile(profile[1], apn, pdp_type, name)
            return []
        if message == 0x28 and self.vendor_control is not None:
            if set(tlvs) - {1, 0x10, 0x11, 0x14, 0x1b, 0x1c, 0x1d}:
                raise Unsupported()
            profile = tlvs[1]
            if len(profile) != 2 or any(len(tlvs[tag]) != 1 for tag in (0x11, 0x1d) if tag in tlvs):
                raise Malformed()
            if profile[0] != 0:
                raise Unsupported()
            _, vendor = self.profiles()
            item = vendor.get(profile[1])
            if item is None:
                raise Unsupported()
            families = vendor_families(item, vendor)
            other = vendor.get(128 + 2 * item.index + (item.family == 4))
            if ((len(families) == 2 and item.family != 4) or
                    (len(families) == 1 and (other is not None or
                     item.pdp_type.upper() != ('IP' if item.family == 4 else 'IPV6')))):
                raise Unsupported()
            pdp = 3 if len(families) == 2 else (0 if item.family == 4 else 2)
            if 0x11 in tlvs and tlvs[0x11][0] != pdp:
                raise Unsupported()
            if 0x1d in tlvs and tlvs[0x1d][0] not in (0, 1, 2, 3):
                raise Unsupported()
            changes = {key: tlvs[tag].decode(encoding) for tag, key, encoding in
                       ((0x10, 'name', 'utf-8'), (0x14, 'apn', 'ascii'),
                        (0x1b, 'username', 'utf-8'), (0x1c, 'password', 'utf-8')) if tag in tlvs}
            if 0x1d in tlvs:
                changes['authentication'] = ('none', 'pap', 'chap', 'pap_chap')[tlvs[0x1d][0]]
            if changes:
                self.vendor_control.update(item, changes)
            return []
        if message == 0x29 and self.direct_profiles is not None:
            profile = tlvs[1]
            if len(profile) != 2:
                raise Malformed()
            if set(tlvs) != {1} or profile[0] != 0:
                raise Unsupported()
            self.direct_profiles.delete_profile(profile[1])
            return []
        if message == 0x29 and self.vendor_control is not None:
            profile = tlvs[1]
            if len(profile) != 2:
                raise Malformed()
            if set(tlvs) != {1} or profile[0] != 0:
                raise Unsupported()
            _, vendor = self.profiles()
            item = vendor.get(profile[1])
            if item is None:
                raise Unsupported()
            families = vendor_families(item, vendor)
            other = vendor.get(128 + 2 * item.index + (item.family == 4))
            if ((len(families) == 2 and item.family != 4) or
                    (len(families) == 1 and (other is not None or
                     item.pdp_type.upper() != ('IP' if item.family == 4 else 'IPV6')))):
                raise Unsupported()
            self.vendor_control.delete_last(item.index, item.name)
            return []
        if message == 0x2A:
            profile_type = tlvs.get(0x10, b'\0')
            if len(profile_type) != 1:
                raise Malformed()
            if profile_type != b'\0':
                raise Unsupported()
            definitions, vendor = self.profiles()
            names = self.direct_profiles.profile_names(definitions) if self.direct_profiles is not None else {}
            entries = []
            for item in definitions:
                name = names.get(item.cid, '').encode('utf-8')
                entries.append(bytes((0, item.cid, len(name))) + name)
            for qmi_id, item in vendor.items():
                if self.vendor_control is not None and item.family == 6 and vendor_families(item, vendor) == {4, 6}:
                    continue
                family = ('IPv4v6' if self.vendor_control is not None and
                          vendor_families(item, vendor) == {4, 6} else f'IPv{item.family}')
                name = f'{item.name} ({family})'.encode('utf-8')
                if len(name) > 255:
                    raise RuntimeError('vendor APN name is too long')
                entries.append(bytes((0, qmi_id, len(name))) + name)
            return [(1, bytes((len(entries),)) + b''.join(entries))]
        if message == 0x2B:
            profile = tlvs[1]
            if len(profile) != 2:
                raise Malformed()
            if profile[0] != 0:
                raise Unsupported()
            definitions, vendor = self.profiles()
            definition = next((item for item in definitions if item.cid == profile[1]), None)
            if definition is not None:
                values = [(0x14, definition.apn.encode('ascii'))]
                if self.direct_profiles is not None:
                    name = self.direct_profiles.profile_name(definition)
                    if name:
                        values.append((0x10, name.encode('utf-8')))
                    authentication = self.direct_profiles.profile_authentication(definition.cid)
                    if authentication is not None:
                        mode, username = authentication
                        values.extend(((0x1d, bytes((mode,))), (0x1b, username.encode('ascii'))))
                pdp_type = {'IP': 0, 'IPV6': 2, 'IPV4V6': 3, 'NON-IP': 4}.get(definition.pdp_type)
            elif (item := vendor.get(profile[1])) is not None:
                families = vendor_families(item, vendor)
                family = 'IPv4v6' if self.vendor_control is not None and len(families) == 2 else f'IPv{item.family}'
                values = [(0x10, f'{item.name} ({family})'.encode('utf-8')),
                          (0x14, item.apn.encode('ascii'))]
                pdp_type = 3 if len(families) == 2 else (0 if item.family == 4 else 2)
                auth = {'none': 0, 'pap': 1, 'chap': 2, 'pap_chap': 3}.get(item.authentication)
                if auth is not None:
                    values.append((0x1d, bytes([auth])))
                if item.username:
                    values.append((0x1b, item.username.encode('utf-8')))
                if self.vendor_control is not None and (item.authentication != 'none' or item.username):
                    password = self.vendor_control.credentials(item)
                    if password:
                        values.append((0x1c, password.encode('utf-8')))
            else:
                raise Malformed()
            if pdp_type is not None:
                values.append((0x11, bytes((pdp_type,))))
            return values
        raise Unsupported()
