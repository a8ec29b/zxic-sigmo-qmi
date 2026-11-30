"""Experimental activation of the firmware's predefined IMS PDP."""
from pathlib import Path
import subprocess
import time

from .pdp import active_runtime_contexts, context_activity, context_definitions


class IMSActivator:
    def __init__(self, at, serial):
        self.at = at
        self.serial = serial
        self.attempted = False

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
        if not activity[definition.cid]:
            if self.attempted:
                raise RuntimeError('IMS activation already attempted; outcome is not confirmed')
            deploy = Path(__file__).resolve().parent.parent / 'scripts/deploy-ims-activate.sh'
            print(f'IMS PDP {definition.cid} 未激活，正在请求厂商建立。', flush=True)
            subprocess.run([str(deploy), self.serial], check=True, timeout=30, stdout=subprocess.DEVNULL)
            self.attempted = True
            result = subprocess.run(['adb', '-s', self.serial, 'shell', '/tmp/zxic-ims-activate'],
                                    timeout=25, stdout=subprocess.DEVNULL)
            print(f'IMS PDP {definition.cid} 激活 IPC 结果: {result.returncode}。', flush=True)
            if result.returncode in (2, 3, 4):
                raise RuntimeError(f'IMS activation request failed: {result.returncode}')
            if result.returncode not in (0, 5):
                raise RuntimeError(f'IMS activation result unknown: {result.returncode}')
        deadline = time.monotonic() + 15
        while True:
            contexts = [(item, context) for item, context in active_runtime_contexts(self.at, 'ims')
                        if item.cid == definition.cid and context.local is not None]
            if contexts:
                print(f'IMS PDP {definition.cid} 运行时地址已就绪。', flush=True)
                self.attempted = False
                return contexts
            if time.monotonic() >= deadline:
                raise RuntimeError('IMS PDP did not become ready')
            time.sleep(1)
