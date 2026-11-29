#!/bin/sh
# Run from a local terminal with pkexec. The QMI endpoint exists only while
# the translator is running; closing this script tears down the endpoint.
set -eu

if [ "$(id -u)" -ne 0 ] || [ -z "${PKEXEC_UID:-}" ] || { [ "$#" -ne 1 ] && [ "$#" -ne 3 ]; }; then
    echo "用法: pkexec $0 USB设备名 [--sim-command 格式]" >&2
    exit 2
fi

project=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
device=$1
shift
if [ "$#" -eq 2 ]; then
    if [ "$1" != '--sim-command' ]; then
        echo "不支持的参数: $1" >&2
        exit 2
    fi
    case "$2" in zsim|zsim-quoted|csim|csim-quoted|auto) ;; *) echo "不支持的 SIM 命令格式: $2" >&2; exit 2 ;; esac
fi
modprobe wwan
loaded_interface=
worker=
bridge_event() {
    if [ -n "${ZXIC_BRIDGE_EVENTS:-}" ]; then
        printf '%s\n' "$1" > "/proc/self/fd/$ZXIC_BRIDGE_EVENTS"
    fi
}
cleanup() {
    if [ -n "$worker" ]; then
        kill -TERM "$worker" 2>/dev/null || true
        wait "$worker" 2>/dev/null || true
    fi
    if [ -n "$loaded_interface" ]; then
        rmmod zxic_wwan || echo "无法卸载实验模块，请检查仍在使用的进程。" >&2
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

cd "$project"
if [ -f .experimental-ims-relay.json ]; then
    set -- "$@" --experimental-ims-relay .experimental-ims-relay.json
fi
run_worker() {
    python3 -m zxic_qmi --device "$device" "$@" &
    worker=$!
    port=
    attempt=0
    while [ "$attempt" -lt 100 ]; do
        if ! kill -0 "$worker" 2>/dev/null; then
            status=0
            wait "$worker" || status=$?
            worker=
            return "$status"
        fi
        for entry in /sys/class/wwan/*qmi*; do
            [ -e "$entry" ] || continue
            case "$(readlink -f "$entry")" in
                */zxic-qmi:1.*/*)
                    node=/dev/$(basename "$entry")
                    if [ -c "$node" ]; then port=$node; break; fi
                    ;;
            esac
        done
        [ -n "$port" ] && break
        attempt=$((attempt + 1))
        sleep 0.1
    done
    if [ -z "$port" ]; then
        echo "实验 QMI 端口未出现。" >&2
        kill -TERM "$worker" 2>/dev/null || true
        wait "$worker" || true
        worker=
        return 1
    fi

    if ! udevadm settle --timeout=5 ||
       ! chown "$PKEXEC_UID" "$port" || ! chmod 0600 "$port" ||
       ! chown "$PKEXEC_UID" /dev/zxic-ip-bridge || ! chmod 0600 /dev/zxic-ip-bridge; then
        kill -TERM "$worker" 2>/dev/null || true
        wait "$worker" || true
        worker=
        return 1
    fi
    for qmi in /sys/class/net/zxic*/qmi; do
        [ -d "$qmi" ] || continue
        case "$(readlink -f "$qmi/../device")" in
            */zxic-qmi:1.*)
                if ! chown "$PKEXEC_UID" "$qmi/add_mux" "$qmi/del_mux" "$qmi/raw_ip"; then
                    kill -TERM "$worker" 2>/dev/null || true
                    wait "$worker" || true
                    worker=
                    return 1
                fi
                ;;
        esac
    done
    echo "实验 QMI 端口: $port；按 Ctrl+C 停止并清理。"
    bridge_event ready
    status=0
    wait "$worker" || status=$?
    bridge_event lost
    worker=
    return "$status"
}

while :; do
    while [ ! -r "/sys/bus/usb/devices/$device/idVendor" ] ||
          [ "$(cat "/sys/bus/usb/devices/$device/idVendor")" != 19d2 ]; do
        sleep 1
    done
    if [ "$(cat "/sys/bus/usb/devices/$device/idProduct")" = 0536 ]; then
        interface_number=3
    else
        interface_number=4
    fi
    if [ "$loaded_interface" != "$interface_number" ]; then
        if [ -n "$loaded_interface" ]; then
            rmmod zxic_wwan || { sleep 5; continue; }
            loaded_interface=
        fi
        insmod "$project/kernel/zxic_wwan.ko" data_port=1 interface_number="$interface_number" || { sleep 5; continue; }
        loaded_interface=$interface_number
    fi
    status=0
    run_worker "$@" || status=$?
    if [ "$status" -eq 78 ]; then
        echo "SIM 命令探测已停止；请检查设备后手动重启。" >&2
        exit "$status"
    fi
    echo "桥接进程已退出（$status）；等待设备后重试。" >&2
    sleep 5
done
