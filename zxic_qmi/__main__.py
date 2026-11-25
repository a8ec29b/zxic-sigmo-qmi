import argparse
import os
import signal

from .control import Control
from .dms import DMS
from .qmux import translate
from .uim import UIM
from .usb_at import USBAT


def main():
    parser = argparse.ArgumentParser(description='ZXIC QMI translator')
    parser.add_argument('--device', required=True, help='USB sysfs device name, for example 3-4')
    parser.add_argument('--bridge', default='/dev/zxic-qmi-bridge')
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: raise_exit())
    with USBAT(args.device) as at:
        uim, dms, control = UIM(at), DMS(at), Control()
        try:
            with open(args.bridge, 'r+b', buffering=0) as bridge:
                while True:
                    request = os.read(bridge.fileno(), 65536)
                    response = translate(request, uim, dms, control)
                    os.write(bridge.fileno(), response)
        finally:
            uim.shutdown()


def raise_exit():
    raise SystemExit(0)


if __name__ == '__main__':
    main()
