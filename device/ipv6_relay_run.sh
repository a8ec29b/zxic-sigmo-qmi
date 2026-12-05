#!/bin/sh
# Keep the device's IP stack from consuming packets belonging to the host.
set -eu

if [ "$#" -ne 6 ]; then
    echo "usage: $0 RELAY WAN LOCAL_IPV4 UDP_PORT HOST_IPV4 RELAY_IP_HEX" >&2
    exit 2
fi
relay=$1
wan=$2
local_ip=$3
port=$4
host_ip=$5
address_hex=$6
case "$address_hex" in *[!0-9a-fA-F]*|'') exit 2 ;; esac
case "${#address_hex}" in
    32)
        address=$(printf '%s' "$address_hex" | sed 's/..../&:/g;s/:$//')
        iptables=${IP6TABLES:-ip6tables}
        ;;
    8)
        set -- $(printf '%s' "$address_hex" | sed 's/../& /g')
        address=$(printf '%d.%d.%d.%d' "0x$1" "0x$2" "0x$3" "0x$4" || :)
        iptables=${IPTABLES:-iptables}
        ;;
    *) exit 2 ;;
esac
chain=ZXIC_IMS_$$
created=0
attached=0
child=

cleanup() {
    cleanup_failed=0
    if [ -n "$child" ]; then
        kill "$child" 2>/dev/null || :
        wait "$child" 2>/dev/null || :
    fi
    if [ "$attached" -eq 1 ]; then
        "$iptables" -D INPUT -i "$wan" -d "$address" -j "$chain" || cleanup_failed=1
    fi
    if [ "$created" -eq 1 ]; then
        "$iptables" -F "$chain" || cleanup_failed=1
        "$iptables" -X "$chain" || cleanup_failed=1
    fi
    command printf 'ZXIC_RELAY_CLEANUP:%s\n' "$cleanup_failed"
    [ "$cleanup_failed" -eq 0 ]
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

"$iptables" -N "$chain"
created=1
"$iptables" -A "$chain" -j DROP
"$iptables" -I INPUT 1 -i "$wan" -d "$address" -j "$chain"
attached=1
"$relay" "$wan" "$local_ip" "$port" "$host_ip" "$address_hex" &
child=$!
status=0
wait "$child" || status=$?
child=
exit "$status"
