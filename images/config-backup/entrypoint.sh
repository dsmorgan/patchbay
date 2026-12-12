#!/bin/sh
# patchbay-config-backup startup: start the engine only when the device list
# is usable, so an install with no devices waits quietly instead of restarting
# in a loop. Oxidized exits at once when its device list has no device, and a
# restart policy turns that into a crash loop.
#
# Usable means the file exists, is readable, and has at least one line that is
# not blank and not a comment. The script checks again every WAIT seconds and
# logs that it is waiting, then hands over to upstream's own entrypoint with
# the original command.
#
# Two image-level settings, both optional (not patchbay settings):
#   PATCHBAY_DEVICE_LIST  the file to check. Default: Oxidized's router.db.
#                         Set it empty when the Oxidized config reads devices
#                         from somewhere else (an http or sql source): the
#                         script then starts the engine without waiting.
#   PATCHBAY_WAIT_SECONDS seconds between checks. Default 10.
set -eu

list=${PATCHBAY_DEVICE_LIST-/home/oxidized/.config/oxidized/router.db}
wait_s=${PATCHBAY_WAIT_SECONDS:-10}
case $wait_s in ''|*[!0-9]*|0) wait_s=10 ;; esac   # a bad value falls back, never spins
log_every=$((60 / wait_s))   # one "waiting" line about every minute, not one per check
[ "$log_every" -ge 1 ] || log_every=1

usable() {
    [ -f "$list" ] && [ -r "$list" ] || return 1
    # a device line has something other than whitespace before any '#'
    grep -q -E '^[[:space:]]*[^[:space:]#]' "$list" 2>/dev/null
}

why() {
    if [ ! -e "$list" ]; then echo "does not exist"
    elif [ -d "$list" ]; then echo "is a directory, not a file"
    elif [ ! -r "$list" ]; then echo "is not readable by uid $(id -u)"
    else echo "has no device lines"
    fi
}

if [ -n "$list" ]; then
    # leave at once on a stop signal; `wait` lets the trap run mid-sleep
    trap 'kill "$sleeper" 2>/dev/null; echo "patchbay-config-backup: stopped while waiting for devices"; exit 0' TERM INT
    sleeper=0
    n=0
    until usable; do
        if [ $((n % log_every)) -eq 0 ]; then
            echo "patchbay-config-backup: waiting for a device list: $list $(why). Add a device on patchbay's Settings page, or one name:ip:model line to that file; checking every ${wait_s}s."
        fi
        n=$((n + 1))
        sleep "$wait_s" &
        sleeper=$!
        wait "$sleeper" || true
    done
    trap - TERM INT
    echo "patchbay-config-backup: device list found, starting Oxidized"
fi

exec dumb-init -- "$@"
