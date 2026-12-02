"""Experimental activation of the firmware's predefined IMS PDP."""
from pathlib import Path
import ipaddress
import re
import subprocess
import time

from .pdp import active_runtime_contexts, context_activity, context_definitions


def shared_default_route(routes, rules, interface, address):
    """Return whether a default on interface may serve sources other than address."""
    for line in routes.splitlines():
        fields = line.split()
        if not fields or fields[0] != 'default' or 'dev' not in fields:
            continue
        if fields[fields.index('dev') + 1] != interface:
            continue
        table = fields[fields.index('table') + 1] if 'table' in fields else 'main'
        if table == 'main':
            return True
        matching = []
        for line in rules.splitlines():
            if ':' not in line:
                continue
            rule = line.split(':', 1)[1].split()
            if 'lookup' in rule and rule.index('lookup') + 1 < len(rule) and rule[rule.index('lookup') + 1] == table:
                matching.append(rule)
        if not matching:
            return True
        for rule in matching:
            if len(rule) != 4 or rule[0] != 'from' or rule[2] != 'lookup':
                return True
            try:
                source = ipaddress.ip_network(rule[1], strict=False)
            except ValueError:
                return True
            if source.num_addresses != 1 or source.network_address != address:
                return True
    return False


class IMSActivator:
    def __init__(self, at, serial, release_on_stop=False):
        self.at = at
        self.serial = serial
        self.attempted = False
        self.release_on_stop = release_on_stop
        self.created = {}

    def acquire(self, cid=None):
        definitions = [item for item in context_definitions(self.at.at('AT+CGDCONT?'))
                       if item.apn.casefold() == 'ims']
        if len(definitions) != 1 or (cid is not None and definitions[0].cid != cid):
            raise RuntimeError('cannot identify a unique IMS PDP for activation')
        definition = definitions[0]
        if definition.pdp_type != 'IPV4V6':
            raise RuntimeError('IMS PDP is not configured for IPv4v6')
        activity = context_activity(self.at.at('AT+CGACT?'))
        if activity.get(definition.cid) is None:
            raise RuntimeError('IMS PDP activity is unknown')
        accepted = False
        if not activity[definition.cid]:
            if self.attempted:
                raise RuntimeError('IMS activation already attempted; outcome is not confirmed')
            deploy = Path(__file__).resolve().parent.parent / 'scripts/deploy-ims-activate.sh'
            print(f'IMS PDP {definition.cid} 未激活，正在请求厂商建立。', flush=True)
            subprocess.run([str(deploy), self.serial], check=True, timeout=30, stdout=subprocess.DEVNULL)
            self.attempted = True
            result = subprocess.run(['adb', '-s', self.serial, 'shell',
                                     '/tmp/zxic-ims-activate; status=$?; echo; echo ZXIC_ACTIVATE_STATUS:$status'],
                                    timeout=25, capture_output=True, text=True)
            match = re.search(r'(?m)^ZXIC_ACTIVATE_STATUS:(\d+)\s*$', result.stdout)
            if result.returncode != 0 or not match:
                raise RuntimeError('IMS activation result unknown')
            status = int(match.group(1))
            print(f'IMS PDP {definition.cid} 激活 IPC 结果: {status}。', flush=True)
            if status in (2, 3, 4):
                raise RuntimeError(f'IMS activation request failed: {status}')
            if status not in (0, 5):
                raise RuntimeError(f'IMS activation result unknown: {status}')
            accepted = status == 0
        deadline = time.monotonic() + 15
        while True:
            contexts = [(item, context) for item, context in active_runtime_contexts(self.at, 'ims')
                        if item.cid == definition.cid and context.local is not None]
            if contexts:
                if accepted:
                    self.created[definition.cid] = self.identity(contexts)
                print(f'IMS PDP {definition.cid} 运行时地址已就绪。', flush=True)
                self.attempted = False
                return contexts
            if time.monotonic() >= deadline:
                raise RuntimeError('IMS PDP did not become ready')
            time.sleep(1)

    @staticmethod
    def identity(contexts):
        return frozenset((item.cid, context.bearer_id, context.apn.casefold(), context.local)
                         for item, context in contexts if context.local is not None)

    def release(self, cid, interface, address):
        if not self.release_on_stop or cid not in self.created:
            return
        activity = context_activity(self.at.at('AT+CGACT?')).get(cid)
        if activity is False:
            self.created.pop(cid)
            return
        if activity is None:
            raise RuntimeError('IMS PDP activity is unknown')
        contexts = [(item, context) for item, context in active_runtime_contexts(self.at, None)
                    if item.cid == cid]
        if not self.created[cid].issubset(self.identity(contexts)):
            self.created.pop(cid)
            raise RuntimeError('IMS PDP changed since activation')
        adb = ['adb', '-s', self.serial, 'shell', 'ip']
        for family in ('-4', '-6'):
            routes = subprocess.run(adb + [family, 'route', 'show', 'table', 'all'],
                                    check=True, capture_output=True, text=True, timeout=5).stdout
            rules = subprocess.run(adb + [family, 'rule', 'show'],
                                   check=True, capture_output=True, text=True, timeout=5).stdout
            if shared_default_route(routes, rules, interface, address):
                raise RuntimeError('IMS PDP interface carries a shared default route')
        self.created.pop(cid)
        self.at.at(f'AT+ZPDPDEACT={cid}', timeout=25)
        if context_activity(self.at.at('AT+CGACT?')).get(cid) is not False:
            raise RuntimeError('IMS PDP deactivation was not confirmed')
        print(f'IMS PDP {cid} 已释放。', flush=True)


class DataActivator(IMSActivator):
    """Experimental independent, unauthenticated IPv4v6 PDP activation."""

    def __init__(self, at, serial, release_on_stop=False):
        super().__init__(at, serial, release_on_stop)
        self.data_attempted = False

    def acquire_data(self, apn, cid=None):
        if not re.fullmatch(r'[A-Za-z0-9.-]{1,100}', apn) or apn.casefold() == 'ims':
            raise ValueError('invalid data APN')
        definitions = context_definitions(self.at.at('AT+CGDCONT?'))
        activity = context_activity(self.at.at('AT+CGACT?'))
        ims = [item for item in definitions if item.apn.casefold() == 'ims']
        if len(ims) != 1 or activity.get(ims[0].cid) is not True:
            raise RuntimeError('IMS PDP must be active before data activation')
        if any(item.cid not in activity for item in definitions):
            raise RuntimeError('PDP activity is unknown')
        if cid is not None:
            raise RuntimeError('cannot request a specific CID for data activation')
        if self.data_attempted:
            raise RuntimeError('data activation already attempted; outcome is not confirmed')
        active_before = {key for key, value in activity.items() if value}
        deploy = Path(__file__).resolve().parent.parent / 'scripts/deploy-ims-activate.sh'
        subprocess.run([str(deploy), self.serial], check=True, timeout=30, stdout=subprocess.DEVNULL)
        self.data_attempted = True
        result = subprocess.run(['adb', '-s', self.serial, 'shell',
                                 f'/tmp/zxic-ims-activate data {apn}; status=$?; echo; echo ZXIC_ACTIVATE_STATUS:$status'],
                                timeout=25, capture_output=True, text=True)
        match = re.search(r'(?m)^ZXIC_ACTIVATE_STATUS:(\d+)\s*$', result.stdout)
        if result.returncode != 0 or not match:
            raise RuntimeError('data activation result unknown')
        status = int(match.group(1))
        if status != 0:
            raise RuntimeError(f'data activation result not confirmed: {status}')
        deadline = time.monotonic() + 15
        while True:
            contexts = [(item, context) for item, context in active_runtime_contexts(self.at, apn)
                        if context.local is not None]
            ids = {item.cid for item, _ in contexts}
            if len(ids) == 1 and not ids & active_before:
                created_cid = ids.pop()
                self.created[created_cid] = self.identity(contexts)
                self.data_attempted = False
                print(f'数据 PDP {created_cid} 运行时地址已就绪。', flush=True)
                return contexts
            if time.monotonic() >= deadline:
                raise RuntimeError('data PDP did not become uniquely ready')
            time.sleep(1)
