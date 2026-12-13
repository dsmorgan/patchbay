#!/bin/sh
# patchbay-monitor startup. The engine's container sets the engine up for
# patchbay in the background (#350); the dispatcher's container first waits
# until that setup has set the discovery interval, which the dispatcher reads
# only when it starts. Then `exec` hands over to upstream: /init stays PID 1,
# which s6-overlay requires, and the environment and arguments arrive as they
# would without this script. The setup is in patchbay-setup.
set -eu

if [ "${SIDECAR_DISPATCHER:-0}" = 1 ]; then
    # this shell is PID 1, which ignores a stop signal it has no trap for:
    # pass it on, and stop
    /usr/local/bin/patchbay-setup wait &
    waiter=$!
    trap 'kill "$waiter" 2>/dev/null; exit 143' TERM INT
    wait "$waiter" || true
    trap - TERM INT
elif [ "${SIDECAR_SYSLOGNG:-0}" != 1 ] && [ "${SIDECAR_SNMPTRAPD:-0}" != 1 ]; then
    /usr/local/bin/patchbay-setup setup < /dev/null &
fi

exec /init "$@"
