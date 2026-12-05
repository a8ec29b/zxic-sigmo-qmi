#!/bin/sh
set -eu

if [ "${1:-}" != --worker ]; then
    [ "$#" -eq 9 ] || exit 2
    sh "$0" --worker "$@" &
    worker=$!
    stop_worker() {
        kill "$worker" 2>/dev/null || :
        wait "$worker" 2>/dev/null || :
    }
    trap 'stop_worker; exit 129' HUP
    trap 'stop_worker; exit 130' INT
    trap 'stop_worker; exit 143' TERM
    status=0
    wait "$worker" || status=$?
    exit "$status"
fi
shift

# RELAY TUN WAN DEVICE_IP UDP_PORT HOST_IP VIRTUAL_IP GATEWAY MTU
[ "$#" -eq 9 ] || exit 2
relay=$1 tun=$2 wan=$3 device_ip=$4 port=$5 host_ip=$6 virtual=$7 gateway=$8 mtu=$9
node=/tmp/zxic-net-tun-$port
table=1$port
pid= node_created=0 route_added=0 rule_added=0 nat_added=0 out_added=0 in_added=0 input_added=0

cleanup() {
    cleanup_failed=0
    [ -z "$pid" ] || { kill "$pid" 2>/dev/null || :; wait "$pid" 2>/dev/null || :; }
    [ "$input_added" -eq 0 ] || iptables -D INPUT -i "$tun" -s "$virtual/32" -j DROP || cleanup_failed=1
    [ "$in_added" -eq 0 ] || iptables -D FORWARD -i "$wan" -o "$tun" -d "$virtual/32" -m state --state ESTABLISHED,RELATED -j ACCEPT || cleanup_failed=1
    [ "$out_added" -eq 0 ] || iptables -D FORWARD -i "$tun" -o "$wan" -s "$virtual/32" -j ACCEPT || cleanup_failed=1
    [ "$nat_added" -eq 0 ] || iptables -t nat -D POSTROUTING -s "$virtual/32" -o "$wan" -j MASQUERADE || cleanup_failed=1
    [ "$rule_added" -eq 0 ] || ip rule del pref 10000 from "$virtual/32" lookup "$table" || cleanup_failed=1
    [ "$route_added" -eq 0 ] || ip route del default dev "$wan" table "$table" || cleanup_failed=1
    [ "$node_created" -eq 0 ] || rm -f "$node" || cleanup_failed=1
    command printf 'ZXIC_RELAY_CLEANUP:%s\n' "$cleanup_failed"
    [ "$cleanup_failed" -eq 0 ]
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

[ ! -e "$node" ] && [ ! -e "/sys/class/net/$tun" ]
[ -z "$(ip route show table "$table" 2>/dev/null || :)" ]
mknod "$node" c 10 200
node_created=1
chmod 600 "$node"
address_hex=$(printf '%02x%02x%02x%02x' $(echo "$virtual" | tr . ' ') || :)
"$relay" "$tun" "$device_ip" "$port" "$host_ip" "$address_hex" "$node" &
pid=$!
for attempt in 1 2 3 4 5 6 7 8 9 10; do
    [ ! -e "/sys/class/net/$tun" ] || break
    kill -0 "$pid"
    sleep 0.1
done
[ -e "/sys/class/net/$tun" ]
ip link set "$tun" mtu "$mtu"
ip addr add "$gateway" peer "$virtual" dev "$tun"
ip route add default dev "$wan" table "$table"
route_added=1
ip rule add pref 10000 from "$virtual/32" lookup "$table"
rule_added=1
iptables -t nat -I POSTROUTING 1 -s "$virtual/32" -o "$wan" -j MASQUERADE
nat_added=1
iptables -I FORWARD 1 -i "$tun" -o "$wan" -s "$virtual/32" -j ACCEPT
out_added=1
iptables -I FORWARD 1 -i "$wan" -o "$tun" -d "$virtual/32" -m state --state ESTABLISHED,RELATED -j ACCEPT
in_added=1
iptables -I INPUT 1 -i "$tun" -s "$virtual/32" -j DROP
input_added=1
ip link set "$tun" up
status=0
wait "$pid" || status=$?
pid=
exit "$status"
