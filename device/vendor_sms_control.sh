#!/bin/sh
# Preserve and restore the vendor SMS setting without stopping zte_ufi.
set -eu
state_dir=${ZXIC_SMS_STATE_DIR:-/mnt/userdata/zxic-sigmo-qmi}
backup=$state_dir/vendor-sms-original
current=$(nv get need_support_sms)
case "${1:-}" in
    status)
        echo "need_support_sms=$current"
        if [ -f "$backup" ]; then
            echo "saved_need_support_sms=$(cat "$backup")"
        fi
        ;;
    disable)
        case "$current" in yes|no) ;; *) echo 'Unknown vendor SMS setting.' >&2; exit 1 ;; esac
        [ ! -e "$backup" ] || { echo 'Vendor SMS backup already exists; restore it first.' >&2; exit 1; }
        mkdir -p "$state_dir"
        umask 077
        echo "$current" > "$backup"
        if [ "$current" != no ]; then
            nv set need_support_sms=no
            [ "$(nv get need_support_sms)" = no ]
            nv save
            [ "$(nv get need_support_sms)" = no ]
        fi
        echo 'Vendor SMS setting disabled; original value saved.'
        ;;
    restore)
        [ -f "$backup" ] || { echo 'Vendor SMS backup is missing.' >&2; exit 1; }
        saved=$(cat "$backup")
        case "$saved" in yes|no) ;; *) echo 'Invalid vendor SMS backup.' >&2; exit 1 ;; esac
        nv set "need_support_sms=$saved"
        [ "$(nv get need_support_sms)" = "$saved" ]
        nv save
        [ "$(nv get need_support_sms)" = "$saved" ]
        rm "$backup"
        echo 'Vendor SMS setting restored.'
        ;;
    *) echo "Usage: $0 <status|disable|restore>" >&2; exit 2 ;;
esac
