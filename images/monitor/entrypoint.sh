#!/bin/sh
# patchbay-monitor startup. The engine's container first finishes any change
# of its database password that patchbay asked for (#353), because upstream's
# scripts read the password file only when the container starts. Then it sets
# the engine up for patchbay in the background (#350) and serves rotation
# requests. The dispatcher's container first waits for a password change
# under way and until that setup has set the discovery interval, which the
# dispatcher reads only when it starts, and then watches the password file.
# Then `exec` hands over to upstream: /init stays PID 1, which s6-overlay
# requires, and the environment and arguments arrive as they would without
# this script. The setup is in patchbay-setup.
set -eu

# fg <command...>: run it before upstream starts. This shell is PID 1, which
# ignores a stop signal it has no trap for: pass it on, and stop.
fg() {
    "$@" < /dev/null &
    child=$!
    trap 'kill "$child" 2>/dev/null || true; exit 143' TERM INT
    wait "$child" || true
    trap - TERM INT
}

if [ "${SIDECAR_DISPATCHER:-0}" = 1 ]; then
    fg /usr/local/bin/patchbay-setup wait
    # the password file as upstream is about to read it
    seen=$(cksum < "${DB_PASSWORD_FILE:-/dev/null}" 2>/dev/null || true)
    /usr/local/bin/patchbay-setup watch "$seen" < /dev/null &
elif [ "${SIDECAR_SYSLOGNG:-0}" != 1 ] && [ "${SIDECAR_SNMPTRAPD:-0}" != 1 ]; then
    fg /usr/local/bin/patchbay-setup rotate-db --at-start
    /usr/local/bin/patchbay-setup start < /dev/null &
fi

exec /init "$@"
