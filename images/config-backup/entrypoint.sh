#!/bin/sh
# patchbay-config-backup startup: start the engine only when the device list
# is usable, so an install with no devices waits quietly instead of restarting
# in a loop. Oxidized exits at once when its device list has no device, and a
# restart policy turns that into a crash loop.
#
# Usable means the file exists, is readable, and has at least one line that is
# not blank and not a comment. The script checks again every 10 seconds and
# logs that it is waiting about once a minute, then hands over to upstream's
# own entrypoint with the original command.
#
# The script gates only when Oxidized reads its devices from that file: the
# config beside it is missing (a new install), or has a line `default: csv`
# (the source Oxidized's CSV reader uses, as in docs/deployment.md). Any other
# source (http, sql) starts the engine at once.
set -eu

dir=/home/oxidized/.config/oxidized
list=$dir/router.db
config=$dir/config
wait_s=10
log_every=6   # one "waiting" line per this many checks

gated() {
    [ ! -e "$config" ] || grep -q -E '^[[:space:]]*default:[[:space:]]*csv([[:space:]]|$)' "$config" 2>/dev/null
}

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

if gated; then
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
