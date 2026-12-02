#!/bin/sh
set -eu

project=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
serial=$1
suffix=${2:-}
build_dir=$(mktemp -d)
trap 'rm -rf "$build_dir"' EXIT HUP INT TERM

clang --target=arm-linux-gnueabi -march=armv7-a -mfloat-abi=soft -mfpu=none \
    -fno-vectorize -fno-slp-vectorize -fno-builtin -O2 -Wall -Wextra -Werror \
    -nostdlib -static -fuse-ld=lld -Wl,-s "$project/device/tun_relay_arm.c" \
    -o "$build_dir/zxic-tun-relay-arm"
adb -s "$serial" push "$build_dir/zxic-tun-relay-arm" /tmp/zxic-tun-relay-arm"$suffix" >/dev/null
adb -s "$serial" push "$project/device/tun_relay_run.sh" /tmp/zxic-tun-relay-run"$suffix".sh >/dev/null
adb -s "$serial" shell chmod 755 /tmp/zxic-tun-relay-arm"$suffix" /tmp/zxic-tun-relay-run"$suffix".sh
