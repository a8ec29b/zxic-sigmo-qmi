#!/usr/bin/env python3
"""Run the experimental bridge under a locally controlled supervisor."""
import json
import argparse
import os
from pathlib import Path
import pwd
import re
import signal
import socket
import stat
import struct
import subprocess
import sys
import time


class Supervisor:
    def __init__(self, script, device, log, sim_command='zsim'):
        self.script, self.device, self.log = script, device, log
        self.sim_command = sim_command
        self.child = None
        self.stopping = False
        self.event_read, self.event_write = os.pipe()
        os.set_blocking(self.event_read, False)
        self.event_buffer = b''
        self.ready = False
        self.recovering = False

    def events(self):
        try:
            self.event_buffer += os.read(self.event_read, 4096)
        except BlockingIOError:
            pass
        lines = self.event_buffer.split(b'\n')
        self.event_buffer = lines.pop()
        recover = False
        for event in lines:
            if event == b'lost' and self.ready:
                self.ready, self.recovering = False, True
            elif event == b'ready':
                self.ready = True
                recover, self.recovering = recover or self.recovering, False
        return recover and self.ready

    def status(self):
        return {'running': self.child is not None and self.child.poll() is None,
                'pid': self.child.pid if self.child is not None else None,
                'exit_code': self.child.poll() if self.child is not None else None}

    def start(self):
        env = os.environ | {'ZXIC_BRIDGE_EVENTS': str(self.event_write)}
        self.child = subprocess.Popen([str(self.script), self.device, '--sim-command', self.sim_command], stdout=self.log,
                                      stderr=subprocess.STDOUT, start_new_session=True, env=env,
                                      pass_fds=(self.event_write,))
        self.stopping = False
        return self.status()

    def stop(self):
        if self.child is not None and self.child.poll() is None:
            if not self.stopping:
                self.child.terminate()
                self.stopping = True
            self.child.wait(timeout=30)
        self.events()
        if self.ready:
            self.ready, self.recovering = False, True

    def restart(self):
        self.events()
        if self.ready:
            self.ready, self.recovering = False, True
        self.stop()
        return self.start()


class SigmoSupervisor:
    def __init__(self, executable, uid, log):
        self.executable = executable
        self.user = pwd.getpwuid(uid)
        self.log = log
        self.child = None
        self.recovering = False

    def status(self):
        return {'running': self.child is not None and self.child.poll() is None,
                'pid': self.child.pid if self.child is not None else None,
                'exit_code': self.child.poll() if self.child is not None else None}

    def start(self):
        if self.child is not None and self.child.poll() is None:
            return self.status()
        user = self.user
        environment = {'HOME': user.pw_dir, 'USER': user.pw_name, 'LOGNAME': user.pw_name,
                       'PATH': '/usr/local/bin:/usr/bin:/bin', 'XDG_RUNTIME_DIR': f'/run/user/{user.pw_uid}'}
        command = ['setpriv', '--reuid', str(user.pw_uid), '--regid', str(user.pw_gid), '--init-groups',
                   '--bounding-set=-all,+net_admin,+net_raw', '--inh-caps=-all,+net_admin,+net_raw',
                   '--ambient-caps=+net_admin,+net_raw', '--no-new-privs', str(self.executable),
                   '-listen-address', '127.0.0.1:9527', '-debug']
        self.child = subprocess.Popen(command, stdout=self.log, stderr=subprocess.STDOUT,
                                      env=environment, cwd=Path(__file__).resolve().parent.parent,
                                      start_new_session=True)
        return self.status()

    def stop(self):
        self.recovering = False
        if self.child is not None and self.child.poll() is None:
            self.child.terminate()
            self.child.wait(timeout=50)
        return self.status()

    def restart(self):
        self.stop()
        return self.start()

    def begin_recovery(self):
        if not self.recovering and self.status()['running']:
            self.child.terminate()
            self.recovering = True

    def finish_recovery(self):
        if not self.recovering or self.status()['running']:
            return False
        self.start()
        self.recovering = False
        return True


class ProxySupervisor:
    def __init__(self, log):
        self.log = log
        self.child = None

    def status(self):
        return {'running': self.child is not None and self.child.poll() is None,
                'pid': self.child.pid if self.child is not None else None,
                'exit_code': self.child.poll() if self.child is not None else None}

    @staticmethod
    def socket_ready():
        with socket.socket(socket.AF_UNIX) as probe:
            try:
                probe.connect('\0qmi-proxy')
                return True
            except ConnectionRefusedError:
                return False

    def start(self):
        if self.status()['running']:
            return self.status()
        if self.socket_ready():
            raise RuntimeError('已有 QMI 代理运行，管理器不会接管它')
        self.child = subprocess.Popen(['/usr/libexec/qmi-proxy', '--no-exit'],
                                      stdout=self.log, stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.child.poll() is not None:
                raise RuntimeError('QMI 代理启动失败，请查看桥接日志')
            if self.socket_ready():
                return self.status()
            time.sleep(0.05)
        self.stop()
        raise RuntimeError('QMI 代理启动超时')

    def stop(self):
        if self.status()['running']:
            self.child.terminate()
            self.child.wait(timeout=10)
        return self.status()


class TakeoverSupervisor:
    def __init__(self, device, log):
        self.device, self.log = device, log
        self.child = None
        self.ready = False
        self.event_read, self.event_write = os.pipe()
        os.set_blocking(self.event_read, False)
        self.event_buffer = b''

    def status(self):
        running = self.child is not None and self.child.poll() is None
        return {'running': running, 'ready': running and self.ready,
                'pid': self.child.pid if self.child is not None else None,
                'exit_code': self.child.poll() if self.child is not None else None}

    def start(self):
        if self.status()['running']:
            return self.status()
        self.events()
        root = Path(__file__).resolve().parent.parent
        config = json.loads((root / '.experimental-ims-relay.json').read_text())
        if not isinstance(config, dict) or not isinstance(config.get('direct_pdp'), dict):
            raise RuntimeError('接管需要先配置 direct_pdp 数据路径')
        direct = config['direct_pdp']
        interfaces = direct.get('interfaces')
        if (not isinstance(interfaces, dict) or not interfaces or
                any(not str(cid).isdigit() or not 1 <= int(cid) <= 255 or
                    not isinstance(name, str) or not re.fullmatch(r'wan[1-9][0-9]*', name)
                    for cid, name in interfaces.items()) or
                len(set(interfaces.values())) != len(interfaces) or
                any(config.get(key) for key in ('activate_ims', 'activate_data', 'shared_ipv4')) or
                not all(key in config for key in ('host', 'peer', 'port'))):
            raise RuntimeError('direct_pdp 配置不完整或与其他拨号模式冲突')
        try:
            prefix = int(direct.get('prefix', 24))
        except (TypeError, ValueError) as error:
            raise RuntimeError('direct_pdp 前缀无效') from error
        if not 1 <= prefix <= 32:
            raise RuntimeError('direct_pdp 前缀无效')
        serial = (Path('/sys/bus/usb/devices') / self.device / 'serial').read_text().strip()
        if not serial:
            raise RuntimeError('无法读取设备 ADB 序列号')
        self.ready = False
        env = os.environ | {'ZXIC_TAKEOVER_EVENTS': str(self.event_write),
                            'ZXIC_TAKEOVER_OWNER_PID': str(os.getpid())}
        self.child = subprocess.Popen([sys.executable, str(root / 'scripts/rpm-takeover.py'), serial],
                                      stdout=self.log, stderr=subprocess.STDOUT, env=env,
                                      pass_fds=(self.event_write,), start_new_session=True)
        return self.status()

    def events(self):
        try:
            self.event_buffer += os.read(self.event_read, 4096)
        except BlockingIOError:
            pass
        lines = self.event_buffer.split(b'\n')
        self.event_buffer = lines.pop()
        became_ready = False
        for event in lines:
            if event == b'ready':
                became_ready = not self.ready
                self.ready = True
            elif event == b'lost':
                self.ready = False
                became_ready = False
        if not self.status()['running']:
            self.ready = False
            became_ready = False
        return became_ready

    def stop(self):
        if self.status()['running']:
            self.child.terminate()
            self.child.wait(timeout=20)
        self.ready = False
        return self.status()


class AutomaticTakeover:
    def __init__(self, device, clock=time.monotonic):
        self.device = device
        self.clock = clock
        self.enabled = True
        self.last_device = None
        self.serial = None
        self.attempts = []

    def poll(self, takeover, supervisor, log):
        if not self.enabled or takeover.status()['running']:
            return
        path = Path('/sys/bus/usb/devices') / self.device
        try:
            if (path / 'idVendor').read_text().strip().lower() != '19d2':
                return
            identity = ((path / 'busnum').read_text().strip(),
                        (path / 'devnum').read_text().strip())
            serial = (path / 'serial').read_text().strip()
        except OSError:
            return
        if not serial or (self.serial is not None and serial != self.serial):
            return
        if identity == self.last_device:
            return
        try:
            adb = subprocess.run(['adb', '-s', serial, 'get-state'], capture_output=True, text=True, timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            return
        if adb.returncode != 0 or adb.stdout.strip() != 'device':
            return
        self.serial = serial
        self.attempts = [when for when in self.attempts if self.clock() - when < 300]
        if len(self.attempts) >= 3:
            self.enabled = False
            print('自动接管频繁重试，已暂停；请检查设备和日志。', file=log, flush=True)
            return
        self.last_device = identity
        self.attempts.append(self.clock())
        try:
            takeover.start()
            print('已启动自动设备接管。', file=log, flush=True)
        except (OSError, ValueError, RuntimeError) as error:
            print(f'自动接管启动失败：{error}', file=log, flush=True)


class PendingTakeoverStop:
    def __init__(self):
        self.requested = False

    def finish(self, supervisor, takeover):
        supervisor.stop()
        result = takeover.stop()
        self.requested = False
        return result


def direct_pdp_configured(path):
    try:
        config = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    return isinstance(config, dict) and isinstance(config.get('direct_pdp'), dict)


def recover_sigmo(supervisor, sigmo, log):
    event = supervisor.events()
    if sigmo is None:
        return
    try:
        if event:
            sigmo.begin_recovery()
        if supervisor.ready and sigmo.finish_recovery():
            print('桥接恢复后已重启受管理的 Sigmo。', file=log, flush=True)
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f'桥接恢复后重启 Sigmo 失败：{error}', file=log, flush=True)


def restart_bridge(supervisor, sigmo):
    sigmo_was_running = sigmo is not None and sigmo.status()['running']
    result = supervisor.restart()
    if not sigmo_was_running:
        supervisor.recovering = False
    return result


def recover_takeover(takeover, supervisor, sigmo, log, require_takeover=False):
    was_ready = takeover.ready
    became_ready = takeover.events()
    if require_takeover and not takeover.ready and (was_ready or supervisor.status()['running']):
        if sigmo:
            sigmo.begin_recovery()
        supervisor.stop()
        print('设备接管已失效，桥接已停止。', file=log, flush=True)
    if not became_ready:
        return
    try:
        if sigmo:
            sigmo.begin_recovery()
        supervisor.restart()
        print('设备接管就绪，正在重新启动桥接。', file=log, flush=True)
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f'设备接管后重启桥接失败：{error}', file=log, flush=True)
        takeover.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('device', help='USB 设备名')
    parser.add_argument('--sim-command', choices=('zsim', 'zsim-quoted', 'csim', 'csim-quoted', 'auto'), default='zsim')
    parser.add_argument('--sigmo', type=Path, help='Sigmo 可执行文件；允许通过管理器启动并授予网络管理能力')
    parser.add_argument('--auto-takeover', action='store_true', help='桥接就绪后自动临时停用厂商后台并接管设备')
    args = parser.parse_args()
    if os.geteuid() != 0 or 'PKEXEC_UID' not in os.environ:
        raise SystemExit('请使用 pkexec 启动桥接管理器')
    uid = int(os.environ['PKEXEC_UID'])
    runtime = Path('/run/user') / str(uid)
    if not runtime.is_dir() or runtime.stat().st_uid != uid:
        raise SystemExit('用户运行时目录不可用')
    endpoint = runtime / 'zxic-sigmo-qmi-bridge.sock'
    logpath = runtime / 'zxic-sigmo-qmi-bridge.log'
    if endpoint.exists() or endpoint.is_symlink():
        if not stat.S_ISSOCK(endpoint.lstat().st_mode):
            raise SystemExit('控制路径已被占用')
        probe = socket.socket(socket.AF_UNIX)
        try:
            probe.connect(str(endpoint))
        except ConnectionRefusedError:
            endpoint.unlink()
        else:
            raise SystemExit('桥接管理器已经运行')
        finally:
            probe.close()
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
    fd = os.open(logpath, flags, 0o600)
    os.fchown(fd, uid, -1)
    os.fchmod(fd, 0o600)
    sigmo_fd = None
    if args.sigmo is not None:
        sigmo_fd = os.open(runtime / 'zxic-sigmo.log', flags, 0o600)
        os.fchown(sigmo_fd, uid, -1)
        os.fchmod(sigmo_fd, 0o600)
    script = Path(__file__).resolve().parent / 'experiment-bridge.sh'
    stopping = False

    def stop_signal(_number, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop_signal)
    signal.signal(signal.SIGINT, stop_signal)
    with os.fdopen(fd, 'a', buffering=1) as log, socket.socket(socket.AF_UNIX) as server:
        server.bind(str(endpoint))
        os.chown(endpoint, uid, -1)
        os.chmod(endpoint, 0o600)
        server.listen(4)
        server.settimeout(1)
        supervisor = Supervisor(script, args.device, log, args.sim_command)
        sigmo_log = os.fdopen(sigmo_fd, 'a', buffering=1) if sigmo_fd is not None else None
        sigmo = SigmoSupervisor(args.sigmo.resolve(), uid, sigmo_log) if sigmo_log else None
        proxy = ProxySupervisor(log)
        takeover = TakeoverSupervisor(args.device, log)
        direct_config = Path(__file__).resolve().parent.parent / '.experimental-ims-relay.json'
        automatic = AutomaticTakeover(args.device) if args.auto_takeover or direct_pdp_configured(direct_config) else None
        pending_stop = PendingTakeoverStop()
        try:
            if automatic is None:
                supervisor.start()
            print(f'桥接管理器运行中；日志: {logpath}；按 Ctrl+C 停止。', flush=True)
            while not stopping:
                try:
                    if pending_stop.requested:
                        pending_stop.finish(supervisor, takeover)
                    else:
                        recover_takeover(takeover, supervisor, sigmo, log, automatic is not None)
                        recover_sigmo(supervisor, sigmo, log)
                        if automatic:
                            automatic.poll(takeover, supervisor, log)
                except (OSError, subprocess.TimeoutExpired) as error:
                    print(f'管理器恢复操作失败：{error}', file=log, flush=True)
                try:
                    connection, _ = server.accept()
                except TimeoutError:
                    continue
                with connection:
                    _pid, peer_uid, _gid = struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                    if peer_uid != uid:
                        continue
                    connection.settimeout(5)
                    try:
                        command = connection.recv(128).decode('ascii').strip()
                        if command == 'status':
                            result = supervisor.status()
                        elif command == 'restart':
                            if automatic and (pending_stop.requested or not takeover.ready):
                                raise RuntimeError('设备尚未接管，无法启动直接模式桥接')
                            result = restart_bridge(supervisor, sigmo)
                        elif command in ('sigmo-status', 'sigmo-start', 'sigmo-stop', 'sigmo-restart') and sigmo:
                            if automatic and command in ('sigmo-start', 'sigmo-restart') and (pending_stop.requested or not takeover.ready):
                                raise RuntimeError('设备尚未接管，无法启动 Sigmo')
                            result = getattr(sigmo, command.removeprefix('sigmo-'))()
                        elif command in ('proxy-status', 'proxy-start', 'proxy-stop'):
                            action = command.removeprefix('proxy-')
                            if action != 'status' and sigmo and sigmo.status()['running']:
                                raise RuntimeError('请先停止受管理的 Sigmo')
                            result = getattr(proxy, action)()
                        elif command in ('takeover-status', 'takeover-start', 'takeover-stop'):
                            if pending_stop.requested and command == 'takeover-start':
                                raise RuntimeError('设备接管正在停止')
                            if automatic and command == 'takeover-stop':
                                automatic.enabled = False
                                pending_stop.requested = True
                                if sigmo:
                                    sigmo.begin_recovery()
                                result = pending_stop.finish(supervisor, takeover)
                            else:
                                result = getattr(takeover, command.removeprefix('takeover-'))()
                            if automatic and command == 'takeover-start':
                                automatic.enabled = True
                                automatic.attempts.clear()
                            result['automatic'] = bool(automatic and automatic.enabled)
                            result['stopping'] = pending_stop.requested
                        else:
                            result = {'error': 'unsupported command'}
                        connection.sendall((json.dumps(result) + '\n').encode())
                    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
                        try:
                            connection.sendall((json.dumps({'error': str(error)}) + '\n').encode())
                        except OSError:
                            pass
        finally:
            try:
                if sigmo:
                    sigmo.stop()
                    sigmo_log.close()
            finally:
                try:
                    proxy.stop()
                finally:
                    try:
                        takeover.stop()
                    finally:
                        try:
                            supervisor.stop()
                        finally:
                            os.close(takeover.event_read)
                            os.close(takeover.event_write)
                            os.close(supervisor.event_read)
                            os.close(supervisor.event_write)
                            endpoint.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
