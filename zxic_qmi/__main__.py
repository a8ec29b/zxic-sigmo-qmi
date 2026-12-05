import argparse
from contextlib import ExitStack, nullcontext
import json
import logging
import os
import queue
from pathlib import Path
import select
import signal
import time

from .control import Control
from .dms import DMS
from .nas import NAS
from .network_scan import NetworkScan
from .dispatch import Dispatcher
from .stk import CAT
from .uim import UIM
from .usb_at import USBAT
from .wms import WMS
from .wds import WDS
from .wda import WDA
from .ussd import VoiceUSSD
from .ims_relay import IMSRelay, RelayResources
from .ims_activate import DataActivator, IMSActivator
from .direct_pdp import DirectPDPActivator
from .qmap_router import QmapRouterPool
from .vendor_apn import read_vendor_apns
from .vendor_apn_control import VendorAPNControl
from .vendor_info import cpnv_identity, hardware_revision
from .usb_link import USBLink
from .recovery_signal import RecoverySignal


def main():
    parser = argparse.ArgumentParser(description='ZXIC QMI translator')
    parser.add_argument('--device', required=True, help='USB sysfs device name, for example 3-4')
    parser.add_argument('--bridge', default='/dev/zxic-qmi-bridge')
    parser.add_argument('--wms-db', default='state/wms.sqlite3')
    parser.add_argument('--auth-db', default='state/auth.sqlite3')
    parser.add_argument('--sim-command', choices=('zsim', 'zsim-quoted', 'csim', 'csim-quoted', 'auto'), default='zsim',
                        help='SIM APDU command and quoting format; CSIM modes are experimental')
    parser.add_argument('--experimental-ussd', action='store_true', help='enable unverified QMI Voice USSD translation')
    parser.add_argument('--experimental-ims-relay', type=Path, help='JSON configuration for the ADB IMS relay')
    args = parser.parse_args()
    config = json.loads(args.experimental_ims_relay.read_text()) if args.experimental_ims_relay else {}
    signal.signal(signal.SIGTERM, lambda *_: raise_exit())
    stk_notifications = queue.SimpleQueue()
    sms_notifications = queue.SimpleQueue()
    at = USBAT(args.device)
    at.stk_event = stk_notifications.put
    at.sms_event = sms_notifications.put
    usb_config = config.get('usb_link')
    if usb_config is not None and config.get('direct_pdp') is None:
        raise ValueError('usb_link requires direct_pdp')
    link = (USBLink(args.device, (at.path / 'serial').read_text().strip(), config['host'], config['peer'], usb_config)
            if usb_config is not None else nullcontext())
    with at, ExitStack() as stack:
        at.start_atr_notifications()
        stack.enter_context(link)
        os.makedirs(os.path.dirname(os.path.abspath(args.auth_db)), exist_ok=True)
        uim, dms, nas = UIM(at, args.auth_db, args.sim_command), DMS(at), NAS(at)
        uim.monitor_card = True
        if args.sim_command == 'auto':
            try:
                uim.detect_sim_command()
            except Exception as error:
                logging.error('SIM 命令探测停止: %s', error)
                uim.shutdown()
                raise SystemExit(78) from error
        cat = CAT(uim, stk_notifications)
        uim.on_card_change = cat.card_changed
        os.makedirs(os.path.dirname(os.path.abspath(args.wms_db)), exist_ok=True)
        wms = WMS(at, args.wms_db, uim.sms_identity, sms_notifications,
                  lambda: uim.observed_sms_identity)
        voice = VoiceUSSD(at, time.monotonic) if args.experimental_ussd or config.get('experimental_ussd') is True else None
        if voice:
            at.ussd_event = voice.notifications.put
        data_paths = list(Path(f'/sys/devices/zxic-qmi:1.{at.port}/net').glob('*/qmi/aggregation'))
        wda = WDA(data_paths[0], at.port) if len(data_paths) == 1 else None
        relay_factory = None
        vendor_profiles = None
        vendor_control = None
        activator = None
        band_write = False
        if args.experimental_ims_relay:
            serial = (at.path / 'serial').read_text().strip()
            band_write = config.get('vendor_band_write') is True
            router_pool = QmapRouterPool()
            relay_resources = RelayResources(config['port'])
            direct = config.get('direct_pdp')
            dms.hardware_revision = lambda: hardware_revision(serial, persistent_fallback=direct is not None)
            if direct is not None and direct.get('cpnv_identity') is True:
                dms.cpnv_identity = lambda: cpnv_identity(serial)
            if direct is not None:
                if config.get('shared_ipv4') or config.get('activate_data') or config.get('activate_ims'):
                    raise ValueError('direct_pdp cannot be combined with other activation paths')
                activator = DirectPDPActivator(at, serial, direct['interfaces'], direct.get('prefix', 24),
                                               direct.get('create_profiles') is True,
                                               os.path.join(os.path.dirname(os.path.abspath(args.wms_db)), 'direct-profiles.sqlite3'))
                if direct.get('reconcile_inactive') is True:
                    activator.reconcile_inactive()
            elif config.get('activate_data') is True:
                if config.get('activate_ims') is not True or config.get('shared_ipv4'):
                    raise ValueError('activate_data requires activate_ims and no shared_ipv4')
                activator = DataActivator(at, serial, config.get('release_ims') is True,
                                          config.get('reserve_ims_for_data') is True)
            elif config.get('activate_ims') is True:
                activator = IMSActivator(at, serial, config.get('release_ims') is True)
            if direct is None:
                vendor_profiles = lambda: read_vendor_apns(serial)
            if direct is None and config.get('vendor_apn_write') is True:
                vendor_control = VendorAPNControl(serial, config['peer'])
            def relay_factory():
                if usb_config is not None:
                    link.setup()
                return IMSRelay(at, serial, config['host'], config['peer'], config['port'],
                                router_pool=router_pool, resources=relay_resources, activator=activator,
                                shared_ipv4=config.get('shared_ipv4'),
                                recover_link=link.setup if usb_config is not None else None)
        event_fd = os.environ.get('ZXIC_BRIDGE_EVENTS')
        wds = WDS(at, wda, relay_factory, vendor_profiles, vendor_control, activator,
                  direct_profiles=activator if isinstance(activator, DirectPDPActivator) else None,
                  relay_failure=RecoverySignal(int(event_fd) if event_fd is not None else None))
        control = Control(cat, wms, voice, wds, wda, uim, nas)
        mode_control = (serial, config['peer']) if vendor_control is not None else None
        scan = NetworkScan(args.device, mode_control, band_write,
                           direct_network=isinstance(activator, DirectPDPActivator))
        dispatcher = Dispatcher(uim, dms, control, nas, cat=cat, wms=wms, scan=scan, voice=voice, wds=wds, wda=wda)
        try:
            with open(args.bridge, 'r+b', buffering=0) as bridge:
                while True:
                    timeout = dispatcher.timeout()
                    ready, _, _ = select.select([bridge.fileno()], [], [], min(timeout, 0.2) if timeout is not None else 0.2)
                    at.check_health()
                    if ready:
                        replies = dispatcher.submit(os.read(bridge.fileno(), 65536))
                    else:
                        replies = dispatcher.drain()
                    for response in replies:
                        os.write(bridge.fileno(), response)
                    if dispatcher.pending is None:
                        if not dispatcher.wds_busy():
                            cat.poll()
                            for indication in uim.poll_events():
                                os.write(bridge.fileno(), indication)
                        if not dispatcher.wds_busy():
                            for indication in nas.poll_events():
                                os.write(bridge.fileno(), indication)
                            for indication in wds.poll_events():
                                os.write(bridge.fileno(), indication)
                            for indication in wms.process_notifications():
                                os.write(bridge.fileno(), indication)
                    if not dispatcher.wds_busy():
                        for indication in cat.process_notifications():
                            os.write(bridge.fileno(), indication)
        finally:
            try:
                scan.cancel()
            finally:
                try:
                    dispatcher.shutdown()
                    wds.shutdown()
                finally:
                    try:
                        wms.shutdown(restore_cnmi=at.monitor_error is None)
                    finally:
                        uim.shutdown(close_channels=at.monitor_error is None)


def raise_exit():
    raise SystemExit(0)


if __name__ == '__main__':
    main()
