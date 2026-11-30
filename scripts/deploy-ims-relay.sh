#!/bin/sh
set -eu

project=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
serial=$1
suffix=${2:-}
build_dir=$(mktemp -d)
trap 'rm -rf "$build_dir"' EXIT HUP INT TERM

clang --target=arm-linux-gnueabi -march=armv7-a -mfloat-abi=soft -mfpu=none \
    -fno-vectorize -fno-slp-vectorize -fno-builtin -O2 -Wall -Wextra -Werror \
    -nostdlib -static -fuse-ld=lld -Wl,-s "$project/device/ipv6_relay_arm.c" \
    -o "$build_dir/zxic-ipv6-relay-arm"
adb -s "$serial" push "$build_dir/zxic-ipv6-relay-arm" /tmp/zxic-ipv6-relay-arm"$suffix" >/dev/null
adb -s "$serial" push "$project/device/ipv6_relay_run.sh" /tmp/zxic-ipv6-relay-run"$suffix".sh >/dev/null
adb -s "$serial" shell chmod 755 /tmp/zxic-ipv6-relay-arm"$suffix" /tmp/zxic-ipv6-relay-run"$suffix".sh
