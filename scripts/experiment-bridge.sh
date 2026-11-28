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
    case "$2" in zsim|zsim-quoted|csim|csim-quoted) ;; *) echo "不支持的 SIM 命令格式: $2" >&2; exit 2 ;; esac
fi
if [ ! -r "/sys/bus/usb/devices/$device/idVendor" ] ||
   [ "$(cat "/sys/bus/usb/devices/$device/idVendor")" != 19d2 ]; then
    echo "未找到指定的中兴 USB 设备: $device" >&2
    exit 1
fi

modprobe wwan
if [ "$(cat "/sys/bus/usb/devices/$device/idProduct")" = 0536 ]; then
    interface_number=3
else
    interface_number=4
fi
insmod "$project/kernel/zxic_wwan.ko" data_port=1 interface_number="$interface_number"
worker=
cleanup() {
    if [ -n "$worker" ]; then
        kill -TERM "$worker" 2>/dev/null || true
        wait "$worker" 2>/dev/null || true
    fi
    rmmod zxic_wwan || echo "无法卸载实验模块，请检查仍在使用的进程。" >&2
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

cd "$project"
if [ -f .experimental-ims-relay.json ]; then
    set -- "$@" --experimental-ims-relay .experimental-ims-relay.json
fi
python3 -m zxic_qmi --device "$device" "$@" &
worker=$!
port=
attempt=0
while [ "$attempt" -lt 100 ]; do
    kill -0 "$worker" 2>/dev/null || { wait "$worker"; exit 1; }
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
    exit 1
fi

udevadm settle --timeout=5
chown "$PKEXEC_UID" "$port"
chmod 0600 "$port"
chown "$PKEXEC_UID" /dev/zxic-ip-bridge
chmod 0600 /dev/zxic-ip-bridge
for qmi in /sys/class/net/zxic*/qmi; do
    [ -d "$qmi" ] || continue
    case "$(readlink -f "$qmi/../device")" in
        */zxic-qmi:1.*)
            chown "$PKEXEC_UID" "$qmi/add_mux" "$qmi/del_mux" "$qmi/raw_ip"
            ;;
    esac
done
echo "实验 QMI 端口: $port；按 Ctrl+C 停止并清理。"
wait "$worker"
