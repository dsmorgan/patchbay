#!/bin/sh
# patchbay-config-backup watcher (#356): picks up a change to the device list
# or the config without operator action. runit runs it beside Oxidized
# (/etc/service/patchbay-watch), as root, like upstream's own services.
#
# Every few seconds it compares both files with what it saw last, while
# Oxidized reads its devices from router.db (`gated`):
#
# - The list has no usable device: it stops Oxidized. Oxidized
#   exits when it reloads into an empty list, and runit would restart it in a
#   loop, each start failing with "source returns no usable nodes".
# - The list has one again, and Oxidized is down: it starts Oxidized.
# - The config changed: it restarts Oxidized, which reads its config only at
#   its start.
# - The list changed: it sends Oxidized a HUP, on which Oxidized reloads its
#   device list and keeps each device's last backup time. The list is the
#   one that Oxidized reads (`reads`): with patchbay's config, the engine's
#   copy of router.db, which holds the devices with a recorded SSH host key
#   (hostkeys.rb, #425). A device whose login, model, or address changed
#   leaves that copy for a moment and comes back, so Oxidized tries it at
#   once (#682): it would keep the last run of a device that stayed.
#
# It never reads a password into a log line, never writes either file, and
# sends nothing over the network.
set -u

. /usr/local/lib/patchbay/devices.sh

svc=/etc/service/oxidized
every=5


# whether runit keeps Oxidized up: running and not being stopped, or down
# for a moment between a crash and its restart
wanted() {
    case $(sv status "$svc" 2>/dev/null) in
        *"want down"*) return 1 ;;
        run:*|*"want up"*) return 0 ;;
        *) return 1 ;;
    esac
}

say() { echo "patchbay-config-backup: $*"; }

# Signal Oxidized as its own user. runsv runs as root, but the container
# has no KILL capability, so neither runsv nor root may signal another
# user's process: `sv down`, `sv restart`, and `sv hup` alone would only
# change what runit wants. chpst switches to Oxidized's user (SETUID and
# SETGID, which the container has) and signals from there.
signal() {
    pid=$(cat "$svc/supervise/pid" 2>/dev/null)
    [ -n "$pid" ] && chpst -u oxidized:oxidized kill "-$1" "$pid" 2>/dev/null
}

# runsv may not have its control pipe yet in the first second
sleep 1
last_list=$(list_sum)
last_config=$(file_sum "$config")

while :; do
    sleep "$every"
    now_list=$(list_sum)
    now_config=$(file_sum "$config")
    if gated; then
        if ! usable; then
            if wanted; then
                say "the device list $list $(why): stopping Oxidized until it has a device"
                sv down "$svc" >/dev/null       # so runit doesn't start it again
            fi
            # until it has stopped
            sv status "$svc" 2>/dev/null | grep -q '^run:' && signal TERM
        elif ! wanted; then
            say "the device list has a device again: starting Oxidized"
            sv up "$svc" >/dev/null
        elif [ "$now_config" != "$last_config" ]; then
            say "the config changed: restarting Oxidized"
            signal TERM                     # runit starts it again
        elif [ "$now_list" != "$last_list" ]; then
            say "the device list changed: Oxidized reloads it"
            signal HUP
        fi
    fi
    last_list=$now_list
    last_config=$now_config
done
