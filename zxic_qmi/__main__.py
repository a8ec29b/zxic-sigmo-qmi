import argparse
import os
import select
import signal

from .control import Control
from .dms import DMS
from .nas import NAS
from .dispatch import Dispatcher
from .stk import CAT
from .uim import UIM
from .usb_at import USBAT


def main():
    parser = argparse.ArgumentParser(description='ZXIC QMI translator')
    parser.add_argument('--device', required=True, help='USB sysfs device name, for example 3-4')
    parser.add_argument('--bridge', default='/dev/zxic-qmi-bridge')
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: raise_exit())
    with USBAT(args.device) as at:
        at.start_atr_notifications()
        uim, dms, nas = UIM(at), DMS(at), NAS(at)
        cat = CAT(uim)
        control = Control(cat)
        dispatcher = Dispatcher(uim, dms, control, nas, cat=cat)
        try:
            with open(args.bridge, 'r+b', buffering=0) as bridge:
                while True:
                    timeout = dispatcher.timeout()
                    ready, _, _ = select.select([bridge.fileno()], [], [], min(timeout, 0.2) if timeout is not None else 0.2)
                    if ready:
                        replies = dispatcher.submit(os.read(bridge.fileno(), 65536))
                    else:
                        replies = dispatcher.drain()
                    for response in replies:
                        os.write(bridge.fileno(), response)
                    if dispatcher.pending is None:
                        cat.poll()
                    for indication in cat.process_notifications():
                        os.write(bridge.fileno(), indication)
        finally:
            uim.shutdown()


def raise_exit():
    raise SystemExit(0)


if __name__ == '__main__':
    main()
