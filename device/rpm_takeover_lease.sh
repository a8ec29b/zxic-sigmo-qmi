#!/bin/sh
# The host keeps this ADB shell alive with heartbeats; any failure restores stock by reboot.
set -eu

relay=/tmp/zxic-rpm-usb-multi
[ -x "$relay" ] && [ -x /sbin/reboot ] || exit 1
trap '' HUP INT TERM

killall -9 zte_ufi hostapd 2>/dev/null || true
"$relay" /dev/rpm3 /dev/ttyGS1 /dev/rpm4 /dev/ttyGS0 &
pid=$!
if kill -0 "$pid" 2>/dev/null; then
    echo 'ZXIC_TAKEOVER_READY'
    while IFS= read -r -t 15 command; do
        [ "$command" = HEARTBEAT ] || break
        kill -0 "$pid" 2>/dev/null || break
    done
fi
/sbin/reboot -f
