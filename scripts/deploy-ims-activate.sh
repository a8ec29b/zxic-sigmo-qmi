#!/bin/sh
set -eu

project=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
serial=$1
build_dir=$(mktemp -d)
trap 'rm -rf "$build_dir"' EXIT HUP INT TERM

for lib in libc libdl; do
    clang --target=arm-linux-gnueabi -march=armv7-a -mfloat-abi=soft \
        -nostdlib -fuse-ld=lld -shared -Wl,-soname,"$lib".so.0 \
        "$project/device/ims_activate_link_$lib.S" -o "$build_dir/$lib.so.0"
done
clang --target=arm-linux-gnueabi -march=armv7-a -mfloat-abi=soft -mfpu=none \
    -fno-vectorize -fno-slp-vectorize -fno-builtin -fno-stack-protector -O2 -Wall -Wextra -Werror \
    -nostdlib -fuse-ld=lld -Wl,-e,_start,--dynamic-linker=/lib/ld-uClibc.so.0 \
    "$project/device/ims_activate_arm.c" "$build_dir/libdl.so.0" "$build_dir/libc.so.0" \
    -o "$build_dir/zxic-ims-activate"
adb -s "$serial" push "$build_dir/zxic-ims-activate" /tmp/zxic-ims-activate >/dev/null
adb -s "$serial" shell chmod 755 /tmp/zxic-ims-activate
