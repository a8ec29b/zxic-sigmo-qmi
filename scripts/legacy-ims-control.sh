#!/bin/sh
# Disable or restore the legacy on-device IMS startup without deleting its data.
set -eu
if [ "$#" -ne 2 ]; then
    echo "Usage: $0 <adb-serial> <status|disable|restore>" >&2
    exit 2
fi
serial=$1
case "$2" in status|disable|restore) action=$2 ;; *) exit 2 ;; esac
script=$(CDPATH= cd -- "$(dirname -- "$0")/../device" && pwd)/legacy_ims_control.sh
adb -s "$serial" push "$script" /tmp/zxic-legacy-ims-control.sh >/dev/null
result=$(adb -s "$serial" shell "sh /tmp/zxic-legacy-ims-control.sh $action; printf '\\nZXIC_RESULT=%s\\n' \$?" | tr -d '\r')
printf '%s\n' "$result"
[ "$(printf '%s\n' "$result" | tail -n 1)" = ZXIC_RESULT=0 ]
