#!/usr/bin/env python3
"""Temporarily replace the vendor daemon while this host process is alive."""
import argparse
import os
from pathlib import Path
import selectors
import signal
import subprocess
import tempfile
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('serial', help='ADB serial number')
    args = parser.parse_args()
    event_fd = int(os.environ['ZXIC_TAKEOVER_EVENTS']) if 'ZXIC_TAKEOVER_EVENTS' in os.environ else None
    owner = int(os.environ['ZXIC_TAKEOVER_OWNER_PID']) if 'ZXIC_TAKEOVER_OWNER_PID' in os.environ else None
    root = Path(__file__).resolve().parent.parent
    adb = ['adb', '-s', args.serial]
    with tempfile.TemporaryDirectory(prefix='zxic-rpm-') as directory:
        binary = Path(directory) / 'zxic-rpm-usb-multi'
        subprocess.run(['clang', '--target=arm-linux-gnueabi', '-march=armv7-a', '-mfloat-abi=soft',
                        '-mfpu=none', '-fno-vectorize', '-fno-slp-vectorize', '-fno-builtin', '-O2',
                        '-Wall', '-Wextra', '-Werror', '-nostdlib', '-static', '-fuse-ld=lld',
                        '-Wl,-s', '-o', str(binary), str(root / 'experiments/rpm_usb_multi.c')], check=True)
        subprocess.run(adb + ['push', str(binary), '/tmp/zxic-rpm-usb-multi'], check=True)
        subprocess.run(adb + ['push', str(root / 'device/rpm_takeover_lease.sh'),
                              '/tmp/zxic-rpm-takeover-lease.sh'], check=True)
        subprocess.run(adb + ['shell', 'chmod', '755', '/tmp/zxic-rpm-usb-multi'], check=True)
    if owner is not None and os.getppid() != owner:
        raise SystemExit('桥接管理器已退出，取消设备接管')
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    process = subprocess.Popen(adb + ['shell', 'sh', '/tmp/zxic-rpm-takeover-lease.sh'],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    ready = False
    deadline = time.monotonic() + 20
    pending = b''
    next_heartbeat = 0
    try:
        while not stopping:
            now = time.monotonic()
            if owner is not None and os.getppid() != owner:
                break
            if process.poll() is not None:
                raise RuntimeError('设备端接管进程已退出')
            if not ready and now >= deadline:
                raise RuntimeError('设备端接管未就绪')
            if ready and now >= next_heartbeat:
                process.stdin.write(b'HEARTBEAT\n')
                process.stdin.flush()
                next_heartbeat = now + 3
            for key, _ in selector.select(timeout=1):
                data = key.fileobj.read1(4096)
                if not data:
                    if pending:
                        print('设备端接管输出：' + pending.decode('utf-8', 'replace'), flush=True)
                    raise RuntimeError('设备端接管连接已关闭')
                pending += data
                if b'ZXIC_TAKEOVER_READY' in pending and not ready:
                    ready = True
                    if event_fd is not None:
                        os.write(event_fd, b'ready\n')
                    print('厂商后台已临时停用；接管进程结束后设备会自动重启恢复。', flush=True)
                pending = pending[-2048:]
    finally:
        selector.close()
        if process.poll() is None:
            try:
                process.stdin.write(b'STOP\n')
                process.stdin.flush()
                process.wait(timeout=10)
            except (BrokenPipeError, subprocess.TimeoutExpired):
                process.terminate()
                process.wait(timeout=5)
        if event_fd is not None:
            try:
                os.write(event_fd, b'lost\n')
            except BrokenPipeError:
                pass
        print('接管控制已结束；请检查设备恢复状态。', flush=True)


if __name__ == '__main__':
    main()
