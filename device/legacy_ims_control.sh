#!/bin/sh
set -eu
dir=/mnt/userdata/zxct-ims-start
current=$(nv get path_sh)
case "$1" in
    status)
        echo "path_sh=$current"
        ps | grep '[z]xct-ims' || :
        ;;
    disable)
        [ "$current" = "$dir" ] || { echo 'Unexpected path_sh; no change made.' >&2; exit 1; }
        [ -f "$dir/global.sh" ] && [ -f "$dir/aka.state" ] || {
            echo 'Legacy startup or AKA state is missing; no change made.' >&2; exit 1;
        }
        processes=$(ps | awk '$0 ~ /\/tmp\/zxct-ims --/ && $0 !~ /--webui/ {print $1}')
        [ -z "$processes" ] || { echo 'Legacy IMS daemon is active; no change made.' >&2; exit 1; }
        nv set path_sh=/sbin
        [ "$(nv get path_sh)" = /sbin ]
        nv save
        [ "$(nv get path_sh)" = /sbin ]
        for pid in $(ps | awk '$0 ~ /\/tmp\/zxct-ims --webui/ {print $1}'); do
            kill "$pid"
        done
        if grep -q ' /etc_ro/web/index.html ' /proc/mounts &&
           grep -q '<!-- zxct-ims-injection -->' /etc_ro/web/index.html; then
            umount /etc_ro/web/index.html
        fi
        echo 'Legacy IMS startup disabled; files and AKA state retained.'
        ;;
    restore)
        [ "$current" = /sbin ] && [ -f "$dir/global.sh" ] || {
            echo 'Unexpected path_sh or missing startup file; no change made.' >&2; exit 1;
        }
        nv set "path_sh=$dir"
        [ "$(nv get path_sh)" = "$dir" ]
        nv save
        [ "$(nv get path_sh)" = "$dir" ]
        echo 'Legacy IMS startup restored for the next device boot.'
        ;;
esac
