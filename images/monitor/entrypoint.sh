#!/bin/sh
# patchbay-monitor startup. Phase 3 of the install plan adds first-start setup
# here. Until then the script hands over to upstream unchanged: `exec` keeps
# /init as PID 1, which s6-overlay requires, and the environment and arguments
# arrive as they would without this script. The dispatcher role uses the same
# image and the same path.
set -eu

exec /init "$@"
