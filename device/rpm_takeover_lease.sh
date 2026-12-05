#!/bin/sh
# The host keeps this ADB shell alive with heartbeats.
set -eu

relay=/tmp/zxic-rpm-usb-multi
[ -x "$relay" ] && [ -x /sbin/reboot ] || exit 1
trap '' HUP INT TERM

owner=$$
(
    while kill -0 "$owner" 2>/dev/null; do
        sleep 3
    done
    /sbin/reboot -f
) </dev/null >/dev/null 2>&1 &
watchdog=$!
kill -0 "$watchdog"

killall -9 zte_ufi hostapd 2>/dev/null || true
relay_log=/tmp/zxic-rpm-usb-multi.$$.log
"$relay" /dev/rpm3 /dev/ttyGS1 /dev/rpm4 /dev/ttyGS0 2>"$relay_log" &
pid=$!
relay_ready=false
for attempt in 1 2 3 4 5 6 7 8 9 10; do
    kill -0 "$pid" 2>/dev/null || break
    if IFS= read -r relay_status <"$relay_log" && [ "$relay_status" = READY ]; then
        relay_ready=true
        break
    fi
    sleep 1
done
if [ "$relay_ready" = true ] && kill -0 "$pid" 2>/dev/null; then
    echo 'ZXIC_TAKEOVER_READY'
    while IFS= read -r -t 15 command; do
        [ "$command" = HEARTBEAT ] || break
        kill -0 "$watchdog" 2>/dev/null || break
        kill -0 "$pid" 2>/dev/null || break
    done
else
    cat "$relay_log" >&2
fi
/sbin/reboot -f
