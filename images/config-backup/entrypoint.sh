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
#
# Before either wait, the script writes the link file
# /run/patchbay/link-config-backup/config-backup.json (#408): it tells patchbay that this
# engine is managed and where it is. The address is valid whether or not
# Oxidized is running yet, so the file comes first and never waits for the
# device list. It holds no token, because Oxidized has no authentication.
# The file is written whole to a temporary file, then renamed, owned by
# patchbay's uid and gid 10001 with mode 0400, like the monitoring engine's
# monitor.json. The folder is a volume of its own, which only this container
# writes and patchbay reads, so this container (the one that connects to
# devices) never sees the monitoring token in the `link` volume. The script
# doesn't change the folder's owner or mode.
set -eu

link_dir=/run/patchbay/link-config-backup
link=$link_dir/config-backup.json
address=http://config-backup:8888
reader=10001                           # patchbay's uid and gid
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

write_link() {
    created=$(sed -n 's/^  "created": "\([^"]*\)",\{0,1\}$/\1/p' "$link" 2>/dev/null | head -n 1)
    [ -n "$created" ] || created=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    tmp=$link_dir/.config-backup.json.$$
    (
        umask 077
        printf '{\n  "format": 1,\n  "role": "config-backup",\n  "engine": "oxidized",\n  "address": "%s",\n  "created": "%s"\n}\n' \
            "$address" "$created" > "$tmp"
    ) &&
    chmod 0400 "$tmp" && chown "$reader:$reader" "$tmp" && mv -f "$tmp" "$link" || {
        rm -f "$tmp"
        return 1
    }
}

if [ ! -d "$link_dir" ]; then
    echo "patchbay-config-backup: no link volume at $link_dir: patchbay won't count this engine as managed"
else
    rm -f "$link_dir"/.config-backup.json.*    # a write that a stop cut off
    # a failure doesn't stop the engine: it backs up configs either way
    write_link && echo "patchbay-config-backup: wrote $link" \
        || echo "patchbay-config-backup: couldn't write $link: patchbay won't count this engine as managed"
fi

if gated; then
    # leave at once on a stop signal; `wait` lets the trap run mid-sleep
    trap 'kill "$sleeper" 2>/dev/null || true; echo "patchbay-config-backup: stopped while waiting for devices"; exit 0' TERM INT
    sleeper=0
    n=0
    until usable; do
        if [ $((n % log_every)) -eq 0 ]; then
            echo "patchbay-config-backup: waiting for a device list: $list $(why). Add one name:ip:model line to that file (see docs/deployment.md); checking every ${wait_s}s."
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
