#!/bin/sh
# Temporary takeover experiment. Always reboot to restore the stock services.
set -eu

relay=/tmp/zxic-rpm-usb-multi
log=/tmp/zxic-rpm-takeover.log
[ -x "$relay" ] && [ -x /sbin/reboot ] || exit 1

(
    trap '' HUP INT TERM
    sleep 120
    /sbin/reboot -f
) </dev/null >>"$log" 2>&1 &
watchdog=$!
sleep 1
kill -0 "$watchdog"
echo "watchdog=$watchdog" >>"$log"

# The Wi-Fi child inherits the RPM descriptors from zte_ufi.
killall -9 zte_ufi hostapd >>"$log" 2>&1 || true
"$relay" /dev/rpm3 /dev/ttyGS1 /dev/rpm4 /dev/ttyGS0 >>"$log" 2>&1 || true
echo 'relay exited; restoring by reboot' >>"$log"
/sbin/reboot -f
