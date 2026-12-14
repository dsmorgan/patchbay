#!/bin/sh
# patchbay-config-backup startup: start the engine only when the device list
# is usable, so an install with no devices waits quietly instead of restarting
# in a loop. Oxidized exits at once when its device list has no device, and a
# restart policy turns that into a crash loop.
#
# Usable means the file exists, is readable, and has at least one line that is
# not blank and not a comment; in a list that patchbay wrote (#356), that line
# also names a model that Oxidized has (devices.sh). The script checks again
# every 10 seconds and logs that it is waiting about once a minute, then hands
# over to upstream's own entrypoint with the original command. After the
# start, the watcher (watch.sh, a runit service) takes over: it stops
# Oxidized when the list empties, starts it again, and has it pick up each
# change.
#
# With patchbay's config (#425), Oxidized reads the engine's copy of the list,
# which holds only the devices whose SSH host key the engine has recorded,
# and that copy is what must be usable. The engine records the keys
# (hostkeys.rb, a runit service), and runit starts only after this wait, so
# each check runs one pass of it first.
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
# devices) never sees the monitoring token in the `link` volume. The folder is
# root's, group 10001, mode 0750, like the monitoring engine's: the image
# makes it so, and the script sets it again at each start and each write, and
# says so when it had to (#438), because a new volume's first mount under
# Podman can leave another owner.
set -eu

link_dir=/run/patchbay/link-config-backup
link=$link_dir/config-backup.json
address=http://config-backup:8888
reader=10001                           # patchbay's uid and gid
wait_s=10
log_every=6   # one "waiting" line per this many checks

# dir, list, config, gated, owned, usable, why
. /usr/local/lib/patchbay/devices.sh
hostkeys=/etc/service/patchbay-hostkeys/run

# record_keys: one pass of hostkeys.rb, for a list that patchbay wrote. In
# the background, and waited for, so that a stop signal ends the wait at once
# even while the pass waits on a device that doesn't answer
keys_pid=0
record_keys() {
    [ -f "$hostkeys" ] && owned "$list" || return 0
    ruby "$hostkeys" --once &
    keys_pid=$!
    wait "$keys_pid" || true
    keys_pid=0
}

# set_dir: root, group 10001, 0750: only root and patchbay's group open it
set_dir() {
    was=$(stat -c '%u %g %a' "$link_dir" 2>/dev/null || echo unknown)
    [ "$was" != "0 $reader 750" ] || return 0
    if chown "0:$reader" "$link_dir" && chmod 0750 "$link_dir"; then
        echo "patchbay-config-backup: set the owner and mode of $link_dir to 0:$reader, 0750 (it was: $was)"
    else
        echo "patchbay-config-backup: couldn't set the owner and mode of $link_dir (it is: $was)"
        return 1
    fi
}

write_link() {
    set_dir || return 1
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

# patchbay (uid 10001, in group 30000) writes the device list into the
# folder (#356), so the folder must be writable by group 30000, whichever
# container made the volume. A volume that the engine made first is a copy of
# the image's folder, mode 0770; one that patchbay's container made first is
# patchbay's, mode 0755, and Oxidized's own start gives it to 30000 but keeps
# that mode. So make it the engine's, 2770 (setgid: what patchbay creates there
# stays in the group), every start. chmod as the folder's owner: this
# container has no CAP_FOWNER. The files in it keep their modes.
if [ -d "$dir" ]; then
    chown oxidized:oxidized "$dir" 2>/dev/null \
        && chpst -u oxidized:oxidized chmod 2770 "$dir" 2>/dev/null \
        && echo "patchbay-config-backup: $dir is writable by the engine's group, which patchbay is in" \
        || echo "patchbay-config-backup: couldn't make $dir writable by the engine's group: patchbay can't write the device list there"
fi

# patchbay reads the engine's git repository and the hook's status files
# (#357), as group 30000, and never writes to them. What Oxidized writes is
# readable by its group with the usual umask, which this keeps for group
# read. A repository from before, or from a stricter umask, gets group read
# here, as its owner (no CAP_FOWNER), at each start. Owner and others keep
# what they have.
umask g+rx 2>/dev/null || true
if [ -d "$dir" ] && [ ! -e "$dir/status" ]; then
    chpst -u oxidized:oxidized mkdir -m 2750 "$dir/status" 2>/dev/null \
        || echo "patchbay-config-backup: couldn't make $dir/status: patchbay can't tell how each device's last run went"
fi
for sub in "$dir/repo" "$dir/status"; do
    [ -d "$sub" ] || continue
    chpst -u oxidized:oxidized chmod -R g+rX "$sub" 2>/dev/null \
        || echo "patchbay-config-backup: couldn't make $sub readable by the engine's group: patchbay can't read the config history there"
done

if gated; then
    # leave at once on a stop signal; `wait` lets the trap run mid-sleep
    trap 'for p in "$sleeper" "$keys_pid"; do [ "$p" = 0 ] || kill "$p" 2>/dev/null || true; done; echo "patchbay-config-backup: stopped while waiting for devices"; exit 0' TERM INT
    sleeper=0
    n=0
    until record_keys; usable; do
        if [ $((n % log_every)) -eq 0 ]; then
            echo "patchbay-config-backup: waiting for a device list: $list $(why). Give a device a config backup login on patchbay's Settings, or write the file yourself (see docs/deployment.md); checking every ${wait_s}s."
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
