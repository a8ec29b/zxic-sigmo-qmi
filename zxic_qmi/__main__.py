import argparse
import os
import select
import signal

from .control import Control
from .dms import DMS
from .nas import NAS
from .dispatch import Dispatcher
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
        uim, dms, control, nas = UIM(at), DMS(at), Control(), NAS(at)
        dispatcher = Dispatcher(uim, dms, control, nas)
        try:
            with open(args.bridge, 'r+b', buffering=0) as bridge:
                while True:
                    ready, _, _ = select.select([bridge.fileno()], [], [], dispatcher.timeout())
                    if ready:
                        replies = dispatcher.submit(os.read(bridge.fileno(), 65536))
                    else:
                        replies = dispatcher.drain()
                    for response in replies:
                        os.write(bridge.fileno(), response)
        finally:
            uim.shutdown()


def raise_exit():
    raise SystemExit(0)


if __name__ == '__main__':
    main()
