#!/usr/bin/env bash
# Boot the Podman unit bundle rootless, as the guide's commands do, and check
# it from the setup code to a good poll (#346). First, when a previous
# release's bundle is given, upgrade from it and go back, with the checks of
# the Compose upgrade test (scripts/upgrade_checks.sh, #507): the engines'
# health, their token and link files, and a poll that reads both engines and
# a simulated device. Going back changes the image of patchbay's own three
# units and leaves the engines on the newer release (#504). The commands that
# docs/podman.md tells the reader to run are the ones this script runs (#348).
#
#   scripts/podman_ci.sh NEW_BUNDLE [PREVIOUS_BUNDLE [PREVIOUS_VERSION]]
#
# NEW_BUNDLE is patchbay-quadlet.tar.gz built from this checkout
# (scripts/stack_file.py --bundle). The caller has loaded the three images into
# the user's Podman storage with the tag "ci":
#
#   ghcr.io/dsmorgan/patchbay:ci
#   ghcr.io/dsmorgan/patchbay-monitor:ci
#   ghcr.io/dsmorgan/patchbay-config-backup:ci
#
# The only change to the new bundle's units is the image tag, from the
# release to "ci", so the units boot this checkout's images. The previous
# bundle runs as released, with images pulled from the registry.
#
# The script must run as an unprivileged user with sudo. It turns on lingering
# for that user (no login session exists on a CI runner), uses the default
# user namespace, and removes everything it made, volumes included, on exit.
set -Eeuo pipefail

new_bundle=$(readlink -f "${1:?usage: $0 NEW_BUNDLE [PREVIOUS_BUNDLE [PREVIOUS_VERSION]]}")
old_bundle=${2:+$(readlink -f "$2")}
old_version=${3:-}
# in CI the upgrade and the go back always run: every release from 0.36.0 has
# a bundle, so a missing one is a broken lookup, never a reason to skip (#508)
if [ "${CI:-}" = true ] && { [ -z "$old_bundle" ] || [ -z "$old_version" ]; }; then
    echo "::error::podman_ci: no previous release's bundle and version were given; every release from 0.36.0 has a bundle" >&2
    exit 1
fi
here=$(cd "$(dirname "$0")/.." && pwd)
# shellcheck source=scripts/upgrade_checks.sh
. "$here/scripts/upgrade_checks.sh"

port=8113
base=http://127.0.0.1:$port
units=$HOME/.config/containers/systemd
env_dir=$HOME/.config/patchbay
password="ci-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
echo "::add-mask::$password"

# the script removes every container, the patchbay volumes, and ~/.config/patchbay
# on exit, so it runs only on a CI runner or a host that has none of them
if [ "${CI:-}" != true ]; then
    if [ -n "$(podman ps -aq 2> /dev/null)" ] || [ -n "$(podman volume ls -q --filter name=patchbay 2> /dev/null)" ] \
        || [ -e "$HOME/.config/patchbay" ] || ls "$HOME"/.config/containers/systemd/patchbay* > /dev/null 2>&1; then
        echo "refusing to run: this host already has Podman containers, patchbay volumes, or a patchbay install, and the script removes them" >&2
        exit 2
    fi
fi

scratch=$(mktemp -d)
jar=$scratch/cookies
uid=$(id -u)
override_dir=/etc/containers/systemd/users/$uid

step() { printf '\n== %s\n' "$*"; }
fail() { echo "::error::$*"; exit 1; }
sctl() { systemctl --user "$@"; }
# what scripts/upgrade_checks.sh runs in the containers
in_poller() { podman exec patchbay-poller "$@"; }
in_config_backup() { podman exec patchbay-config-backup "$@"; }
lnms() { podman exec -u librenms patchbay-monitor lnms "$@"; }
sim=ci-snmp-sim

# lingering starts the user's systemd manager and keeps it, with no login
step "the user session"
sudo loginctl enable-linger "$USER"
export XDG_RUNTIME_DIR=/run/user/$uid
export DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus
for _ in $(seq 1 30); do
    [ -S "$XDG_RUNTIME_DIR/bus" ] && sctl is-system-running --wait > /dev/null 2>&1 && break
    sleep 1
done
[ -S "$XDG_RUNTIME_DIR/bus" ] || fail "the user's systemd manager has no bus at $XDG_RUNTIME_DIR/bus"
sctl is-system-running || true

step "Podman and the rootless setup"
podman --version
version=$(podman version --format '{{.Client.Version}}')
echo "podman $version"
# a rootless user needs a subordinate range (the default user namespace)
grep -q "^$USER:" /etc/subuid && grep -q "^$USER:" /etc/subgid || {
    sudo usermod --add-subuids 100000-165535 --add-subgids 100000-165535 "$USER"
}
grep "^$USER:" /etc/subuid /etc/subgid
backend=$(podman info --format '{{.Host.NetworkBackend}}')
echo "network backend: $backend"
[ "$backend" = netavark ] || fail "Podman's network backend is $backend, and the bundle needs netavark (aliases)"
echo "user namespace: $(podman unshare cat /proc/self/uid_map | tr -s ' ' | tr '\n' ';')"
for image in patchbay patchbay-monitor patchbay-config-backup; do
    podman image exists "ghcr.io/dsmorgan/$image:ci" || fail "ghcr.io/dsmorgan/$image:ci isn't in Podman's storage"
done

diagnose() {
    echo "::group::the stack's state at the failure"
    sctl list-units 'patchbay*' --all --no-pager || true
    podman ps -a || true
    for name in $(podman ps -a --format '{{.Names}}' 2> /dev/null); do
        echo "---- $name"
        podman logs --tail 60 "$name" 2>&1 || true
    done
    journalctl --user --no-pager -n 120 2> /dev/null || true
    echo "::endgroup::"
    diagnose_dns
}

# name resolution inside the stack (#418): aardvark-dns answers for every
# container name and alias, and a lookup can fail while it reloads its records
diagnose_dns() {
    echo "::group::name resolution: aardvark-dns, the networks, restarts"
    aardvark-dns --version 2>&1 || /usr/lib/podman/aardvark-dns --version 2>&1 || true
    dpkg-query -W -f='${Package} ${Version}\n' aardvark-dns netavark podman 2> /dev/null || true
    for n in patchbay-default patchbay-engines; do
        echo "---- podman network inspect $n"
        podman network inspect "$n" 2>&1 || true
    done
    echo "---- restarts and start times"
    for name in $(podman ps -a --format '{{.Names}}' 2> /dev/null); do
        podman inspect --format '{{.Name}} {{.RestartCount}} {{.State.StartedAt}}' "$name" 2>&1 || true
    done
    for name in patchbay patchbay-poller; do
        echo "---- $name: /etc/resolv.conf"
        timeout 20 podman exec "$name" cat /etc/resolv.conf 2>&1 || true
    done
    echo "---- aardvark-dns in the user's journal"
    journalctl --user --no-pager -n 400 2> /dev/null | grep -i -E 'aardvark|netavark|dns' || true
    echo "---- aardvark-dns process and records"
    pgrep -a aardvark || true
    for f in "${XDG_RUNTIME_DIR:-/run/user/$uid}"/containers/networks/aardvark-dns/*; do
        [ -f "$f" ] && { echo "-- $f"; cat "$f"; }
    done 2>&1 || true
    echo "::endgroup::"
}

# stop and remove everything the bundle made, volumes included
remove() {
    sctl stop 'patchbay*' > /dev/null 2>&1 || true
    sctl reset-failed > /dev/null 2>&1 || true
    podman rm -f $(podman ps -aq 2> /dev/null) > /dev/null 2>&1 || true
    rm -f "$units"/patchbay*
    sudo rm -rf "$override_dir"
    sctl daemon-reload > /dev/null 2>&1 || true
    podman volume rm -f $(podman volume ls -q --filter name=patchbay 2> /dev/null) > /dev/null 2>&1 || true
    podman network rm -f patchbay-default patchbay-engines > /dev/null 2>&1 || true
    rm -rf "$env_dir"
}

# guide_remove: the commands of the guide's **Remove** section, run as written,
# not a copy of them, so the guide and this script can't drift (#523). The
# simulated device and the test's own override copy aren't the bundle's, and go
# first.
guide_remove() {
    local block
    block=$(awk '/^## Remove$/ { in_remove = 1; next } in_remove && /^```sh$/ { grab = 1; next }
        grab && /^```$/ { exit } grab { print }' "$here/docs/podman.md")
    [ -n "$block" ] || fail "no sh block under Remove in docs/podman.md"
    grep -q "stop 'patchbay-\*-network.service' 'patchbay-\*-volume.service'" <<< "$block" || fail "the guide's Remove doesn't stop the network and volume units"
    podman rm -f "$sim" > /dev/null 2>&1 || true
    sudo rm -rf "$override_dir"
    bash -euo pipefail -c "$block" || fail "the guide's Remove commands failed"
}

cleanup() {
    rc=$?
    [ "$rc" -eq 0 ] || diagnose
    remove > /dev/null 2>&1 || true
    rm -rf "$scratch"
    exit "$rc"
}
# name any command that fails unchecked (no `|| fail`), before the failure dump (#534);
# -E carries the trap into functions and subshells
trap 'echo "::error::failed at line $LINENO: $BASH_COMMAND" >&2' ERR
trap cleanup EXIT

until_ok() { # until_ok <seconds> <what> <command...>
    local limit=$1 what=$2
    shift 2
    local end=$((SECONDS + limit))
    until "$@" > /dev/null 2>&1; do
        [ "$SECONDS" -lt "$end" ] || fail "timed out after ${limit}s waiting for $what"
        sleep 3
    done
}

# resolve_retry <container> <name>: a name inside the stack resolves from the
# container, within a bound. aardvark-dns can drop queries while it reloads
# its records after a container on the network starts or restarts (#418), so a
# first failure isn't a verdict; the bound is.
resolve_retry() {
    until_ok 90 "$2 to resolve from $1" px "$1" python -c "import socket,sys; socket.gethostbyname(sys.argv[1])" "$2"
}

health() { podman inspect --format '{{.State.Health.Status}}' "$1" 2> /dev/null; }
is_healthy() { [ "$(health "$1")" = healthy ]; }
code() { curl -s --max-time 20 -o /dev/null -w '%{http_code}' "$@"; }
post() { curl -s --max-time 20 -o /dev/null -w '%{http_code} %{redirect_url}' -H "Origin: $base" "$@"; }
px() { podman exec "$@"; }
# check_link_dir <volume>: the volume's folder, in the user namespace, is root's
# with group 10001 and mode 0750 (#438)
check_link_dir() {
    local dir got
    dir=$(podman volume inspect --format '{{.Mountpoint}}' "$1") || fail "can't find the $1 volume"
    got=$(podman unshare stat -c '%u:%g %a' "$dir") || fail "can't stat the $1 volume's folder"
    [ "$got" = "0:10001 750" ] || fail "the $1 volume's folder is $got after the first start, not 0:10001 750"
    echo "the $1 volume's folder: $got"
}
# volume_dir <volume>: owner and mode of a volume's folder, in the user namespace
volume_dir() {
    local dir
    dir=$(podman volume inspect --format '{{.Mountpoint}}' "$1") || fail "can't find the $1 volume"
    podman unshare stat -c '%u:%g %a' "$dir" || fail "can't stat the $1 volume's folder"
}
# check_requests_dir <when>: the requests folder is patchbay's alone, and both
# of patchbay's containers write it (#671)
check_requests_dir() {
    local got c
    got=$(volume_dir patchbay-requests)
    [ "$got" = "10001:10001 700" ] || fail "$1: the requests folder is $got, not 10001:10001 700"
    for c in patchbay patchbay-poller; do
        px -u 10001 "$c" sh -c 'touch /run/patchbay/requests/.ci && rm /run/patchbay/requests/.ci' \
            || fail "$1: $c can't write the requests folder"
    done
    echo "$1: the requests folder is $got"
}
# check_first_mount <image> <path> <owner> <mode>: a new volume that this
# image alone mounts gets that owner and mode. In the stack, which image mounts
# a volume first is a race, and Podman 4.9 sets the owner only then (Podman 5
# does again while the volume is empty), so each image is checked by itself.
check_first_mount() {
    local got
    podman volume create patchbay-ci-mount > /dev/null
    podman run --rm --network none --entrypoint /bin/true -v "patchbay-ci-mount:$2" "ghcr.io/dsmorgan/$1:ci" \
        || fail "$1 didn't start with a new volume at $2"
    got=$(volume_dir patchbay-ci-mount)
    podman volume rm patchbay-ci-mount > /dev/null
    [ "$got" = "$3 $4" ] || fail "a new volume that $1 mounts at $2 is $got, not $3 $4"
    echo "$1, $2: $got"
}
running() {
    [ "$(podman inspect --format '{{.State.Status}} {{.State.Restarting}}' "$1" 2> /dev/null)" = "running false" ]
}

# install <bundle> <retag>: the guide's commands. retag=1 points the units at
# this checkout's images.
install_bundle() {
    local bundle=$1 retag=$2
    rm -f "$units"/patchbay*.container "$units"/patchbay*.volume "$units"/patchbay*.network
    mkdir -p "$units" "$env_dir" && touch "$env_dir/.env"
    tar -xz -C "$units" -f "$bundle"
    if [ "$retag" = 1 ]; then
        sed -i -E 's#^(Image=ghcr\.io/dsmorgan/patchbay[a-z-]*):[^:]+$#\1:ci#' "$units"/patchbay*.container
        ! grep -h '^Image=ghcr.io/dsmorgan/' "$units"/patchbay*.container | grep -qv ':ci$' \
            || fail "a unit still names a published patchbay image"
    fi
    sctl daemon-reload || { sctl status patchbay --no-pager || true; fail "systemctl daemon-reload failed after extracting the bundle"; }
    sctl cat patchbay.service > /dev/null || fail "systemd didn't generate patchbay.service from the bundle"
}

# the whole stack is up: what a start or a restart of patchbay brings back
stack_up() {
    wait_for_patchbay
    until_ok 600 "the monitoring database to be healthy" is_healthy patchbay-monitor-db
    for c in patchbay-poller patchbay-monitor patchbay-monitor-poller patchbay-config-backup; do
        until_ok 300 "$c to run" running "$c"
    done
}

# stop_stack: the guide's `systemctl --user stop patchbay`; every other unit is
# PartOf it (the simulated device isn't the stack's, and keeps running)
stop_stack() {
    sctl stop patchbay
    until_ok 120 "every container of the stack to stop" sh -c '[ -z "$(podman ps -q --filter name=patchbay)" ]'
}

# the previous release's monitoring unit has no health check: ask its web service
monitor_answers() {
    until_ok 600 "the monitoring engine's web service" \
        px patchbay-monitor curl -fsS -o /dev/null http://localhost:8000/login
}

# image_of <container>: the image that a running container was started from
image_of() { podman inspect --format '{{.ImageName}}' "$1"; }

# until patchbay answers, signed out: the unit start waits for the image's
# own waits, not for health
healthz_ok() { [ "$(code "$base/healthz")" = 200 ]; }
wait_for_patchbay() {
    until_ok 600 "patchbay to answer /healthz" healthz_ok
    until_ok 60 "patchbay's container" running patchbay
}

setup_code() {
    local logs code
    logs=$(podman logs patchbay 2>&1)
    code=$(sed -n 's/.*enter the setup code \([A-Z0-9-]*\).*/\1/p' <<< "$logs" | tail -1)
    [[ "$code" =~ ^[A-Z0-9]{4}-[A-Z0-9]{4}$ ]] || return 1
    echo "$code"
}

# in_setup_mode <when>: a new install is never open. Signed out, the home
# page goes to /setup, not 200 with sign-in off (#528)
in_setup_mode() {
    local got
    got=$(curl -s --max-time 20 -o /dev/null -w '%{http_code} %{redirect_url}' "$base/")
    [ "$got" = "303 $base/setup" ] || fail "$1: a signed-out GET / gave '$got', not 303 to /setup"
}

# set_password: the setup page, with the code from the log; returns after
# sign-in works
set_password() {
    local code wrong right
    code=$(setup_code) || fail "no setup code in podman logs patchbay"
    echo "::add-mask::$code"
    # the guide says to read it with journalctl --user -u patchbay
    journalctl --user -u patchbay --no-pager 2> /dev/null | grep -q "setup code $code" \
        || fail "the setup code isn't in journalctl --user -u patchbay"
    echo "the setup code is in journalctl --user -u patchbay"
    [ "$(code "$base/")" = 303 ] || fail "setup mode doesn't send the home page to /setup"
    [ "$(code "$base/setup")" = 200 ] || fail "the setup page isn't served"
    wrong=$(post -d "code=ZZZZ-ZZZZ&password=$password&again=$password" "$base/setup")
    case "$wrong" in
        "303 "*"error=code") ;;
        *) fail "a wrong setup code gave: $wrong" ;;
    esac
    rm -f "$jar"
    right=$(post -c "$jar" -d "code=$code&password=$password&again=$password" "$base/setup")
    # 0.39.0 and later go on into the setup wizard (#358); the previous bundle may not
    case "$right" in
        "303 $base/" | "303 $base/setup/wizard") ;;
        *) fail "the setup code gave: $right" ;;
    esac
    [ "$(code -b "$jar" "$base/")" = 200 ] || fail "the browser that set the password isn't signed in"
    [ "$(code "$base/")" = 303 ] || fail "sign-in isn't required after setup"
    rm -f "$jar"
    [ "$(post -c "$jar" -d "password=$password" "$base/login")" = "303 $base/" ] || fail "sign-in failed"
    [ "$(code -b "$jar" "$base/")" = 200 ] || fail "the sign-in cookie isn't accepted"
}

signed_in() {
    rm -f "$jar"
    [ "$(post -c "$jar" -d "password=$password" "$base/login")" = "303 $base/" ] \
        && [ "$(code -b "$jar" "$base/")" = 200 ]
}

# ---------------------------------------------------------------------------
# The upgrade, when there is a previous bundle
# ---------------------------------------------------------------------------
if [ -n "$old_bundle" ]; then
    step "upgrade: the previous release's bundle ($old_version) starts, and sets a password"
    install_bundle "$old_bundle" 0
    sctl start patchbay
    stack_up
    [ "$(px patchbay python -c "import patchbay; print(patchbay.__version__)" | tr -d '\r')" = "$old_version" ] \
        || fail "the previous bundle didn't start release $old_version"
    set_password
    px patchbay sh -c 'echo marker > /data/ci-upgrade-marker'

    step "upgrade: the engines set themselves up; a simulated device; a good poll"
    monitor_answers
    engines_ready
    snmpd_conf "$scratch/snmpd.conf"
    podman run -d --name "$sim" --network patchbay-default --network-alias snmp-sim \
        -v "$scratch/snmpd.conf:/etc/snmp/snmpd.conf:ro" \
        --entrypoint snmpd "ghcr.io/dsmorgan/patchbay-monitor:$old_version" -f -Lo -C -c /etc/snmp/snmpd.conf > /dev/null
    until_ok 120 "the simulated device to answer" \
        px patchbay-monitor snmpget -v2c -c cipublic -t 2 -r 0 snmp-sim 1.3.6.1.2.1.1.5.0
    # LibreNMS pings a device before it adds it, which needs NET_RAW (#520):
    # a previous bundle without it gets the device after the upgrade instead
    if grep -qx 'AddCapability=NET_RAW' "$units/patchbay-monitor.container"; then
        add_sim snmp-sim
    else
        case "$old_version" in
            0.3[6-9].* | 0.4[0-2].*) ;;
            *) fail "the previous bundle ($old_version) has no NET_RAW for the monitoring engine, and every release from 0.43.0 has it (#520)" ;;
        esac
        echo "the previous bundle's monitoring engine can't ping (#520): the device is added after the upgrade"
        sim_devices=0
    fi
    hand_written_oxidized
    engines_before

    step "upgrade: stop, put the new bundle over it, and start, as the guide does"
    # a later release can drop a unit, so the stack stops and the old ones go
    # first (#344, #515)
    stop_stack
    install_bundle "$new_bundle" 1
    sctl start patchbay
    stack_up
    monitor_answers

    step "upgrade: the image took its backup and migrated; the data, the password, and the engines came through"
    now=$(px patchbay python -c "import patchbay; print(patchbay.__version__)" | tr -d '\r')
    backups=$(px patchbay sh -c 'ls /data/backups' | tr -d '\r')
    echo "$backups"
    grep -qF "pre-upgrade-$old_version-to-$now-" <<< "$backups" || fail "no pre-upgrade backup from $old_version to $now in /data/backups"
    recorded=$(px patchbay python -c "
import sqlite3
from patchbay import release
c = sqlite3.connect('file:/data/patchbay.db?mode=ro', uri=True)
print(release.recorded_release(c))" | tr -d '\r')
    [ "$recorded" = "$now" ] || fail "the database records release $recorded, and the image is $now"
    [ "$(px patchbay cat /data/ci-upgrade-marker | tr -d '\r')" = marker ] || fail "the data volume lost a file"
    signed_in || fail "the password from before the upgrade doesn't sign in"
    [ "$(code "$base/setup")" != 200 ] || fail "the upgrade put patchbay back in setup mode"
    engines_kept "after the upgrade"
    if [ "$sim_devices" = 0 ]; then
        step "upgrade: the new monitoring engine pings, so it takes the simulated device (#520)"
        grep -qx 'AddCapability=NET_RAW' "$units/patchbay-monitor.container" || fail "the new bundle's monitoring engine has no NET_RAW"
        add_sim snmp-sim
        sim_devices=1
        engines_before "after the upgrade, with the device"
    fi
    echo "upgraded from $old_version to $now"

    step "go back, as the guide does: stop, restore the pre-upgrade backup by name with the newer image, set the earlier image on patchbay's three units"
    stop_stack
    # the guide's command shows the newer image, which runs the restore
    newer=$(sctl cat patchbay | grep -o 'ghcr.io/dsmorgan/patchbay:[^ ]*' | sort -u)
    [ "$newer" = ghcr.io/dsmorgan/patchbay:ci ] || fail "the patchbay unit runs '$newer', not this checkout's image"
    name=$(podman run --rm -v patchbay-data:/data "$newer" ls /data/backups | tr -d '\r' \
        | grep "^pre-upgrade-$old_version-to-" | sort | tail -n 1)
    [ -n "$name" ] || fail "no pre-upgrade backup from $old_version in /data/backups"
    restored=$(podman run --rm -v patchbay-data:/data "$newer" patchbay restore "/data/backups/$name" 2>&1) \
        || { echo "$restored"; fail "patchbay restore of $name failed"; }
    echo "$restored"
    VERSION=$old_version
    for unit in patchbay patchbay-poller patchbay-init; do
        sed -i "s#^Image=ghcr.io/dsmorgan/patchbay:.*#Image=ghcr.io/dsmorgan/patchbay:$VERSION#" "$units/$unit.container"
    done
    sctl daemon-reload
    # the guide's check: each unit prints one line, naming the earlier release
    shown=$(for unit in patchbay patchbay-poller patchbay-init; do
        echo "$unit: $(systemctl --user cat $unit | grep -o 'ghcr.io/dsmorgan/patchbay:[^ ]*' | sort -u)"
    done)
    echo "$shown"
    [ "$shown" = "$(printf 'patchbay: %s\npatchbay-poller: %s\npatchbay-init: %s' "ghcr.io/dsmorgan/patchbay:$VERSION" \
        "ghcr.io/dsmorgan/patchbay:$VERSION" "ghcr.io/dsmorgan/patchbay:$VERSION")" ] \
        || fail "the guide's check doesn't show release $VERSION for each of patchbay's units"
    sctl start patchbay
    stack_up
    monitor_answers

    step "go back: the earlier release runs on the newer engines, and keeps the data, the password, and the engines' token"
    for unit in patchbay patchbay-poller patchbay-init; do
        grep -qx "Image=ghcr.io/dsmorgan/patchbay:$old_version" "$units/$unit.container" || fail "$unit.container doesn't name release $old_version"
    done
    for c in patchbay patchbay-poller; do
        [ "$(image_of "$c")" = "ghcr.io/dsmorgan/patchbay:$old_version" ] || fail "$c runs $(image_of "$c") after going back"
    done
    for c in patchbay-monitor patchbay-monitor-poller patchbay-config-backup; do
        case "$(image_of "$c")" in
            *:ci) ;;
            *) fail "$c runs $(image_of "$c") after going back: the engines must stay on the newer release" ;;
        esac
    done
    [ "$(px patchbay python -c "import patchbay; print(patchbay.__version__)" | tr -d '\r')" = "$old_version" ] \
        || fail "going back didn't leave release $old_version running"
    [ "$(px patchbay cat /data/ci-upgrade-marker | tr -d '\r')" = marker ] || fail "going back lost a file of the data volume"
    signed_in || fail "the password doesn't sign in after going back"
    is_healthy patchbay-monitor-db || fail "the monitoring database isn't healthy after going back"
    engines_kept "after going back"
    for c in patchbay patchbay-poller patchbay-monitor patchbay-monitor-poller patchbay-monitor-db patchbay-monitor-cache patchbay-config-backup; do
        running "$c" || fail "$c isn't running after going back"
    done
    echo "went back to $old_version, with the engines of $now"

    step "upgrade: removing the stack leaves nothing"
    remove
    left=$( { podman ps -aq; podman volume ls -q --filter name=patchbay; podman network ls -q --filter name=patchbay; } | grep -c . || true)
    [ "$left" = 0 ] || fail "the upgrade run left $left containers or volumes"
fi

# ---------------------------------------------------------------------------
# A fresh install of the new bundle
# ---------------------------------------------------------------------------
step "each image gives a new volume the right owner, whichever mounts it first (#438, #671)"
# tests/test_stack.py checks that this list's images agree on every shared volume
for image in patchbay patchbay-monitor; do
    check_first_mount "$image" /run/patchbay/requests 10001:10001 700
    check_first_mount "$image" /run/patchbay/engine 10001:10001 700
    check_first_mount "$image" /run/patchbay/link 0:10001 750
done
for image in patchbay patchbay-config-backup; do
    check_first_mount "$image" /run/patchbay/requests-config-backup 10001:10001 700
    check_first_mount "$image" /run/patchbay/link-config-backup 0:10001 750
done

step "install the bundle, as the guide does, and start patchbay"
[ ! -e "$env_dir/init.env" ] || fail "init.env exists before the first start"
install_bundle "$new_bundle" 1
ls "$units"
sctl start patchbay

step "patchbay answers, and its units are up"
wait_for_patchbay
for unit in patchbay-init patchbay-poller patchbay-monitor-db patchbay-monitor-cache patchbay-monitor patchbay-monitor-poller patchbay-config-backup; do
    until_ok 300 "$unit.service to be active" sctl is-active --quiet "$unit.service"
done
until_ok 600 "the monitoring database to be healthy" is_healthy patchbay-monitor-db

step "init started with no init.env: the unit made one, owner-only, and it is empty"
[ -f "$env_dir/init.env" ] && [ ! -s "$env_dir/init.env" ] || fail "the first start didn't leave an empty $env_dir/init.env"
[ "$(stat -c %a "$env_dir/init.env")" = 600 ] || fail "init.env isn't mode 600: $(stat -c %a "$env_dir/init.env")"

step "one published port"
published=$(podman ps --format '{{.Names}} {{.Ports}}' | grep -- '->' || true)
echo "$published"
[ "$(printf '%s\n' "$published" | grep -o -- '->' | wc -l)" -eq 1 ] || fail "the host publishes more than one port"
case "$published" in
    "patchbay "*":$port->8080/tcp"*) ;;
    *) fail "the one published port isn't patchbay's" ;;
esac

step "the setup code, from the log; the password; sign-in; /healthz"
logs=$(podman logs patchbay 2>&1)
grep -q '^patchbay .*, stack revision 2$' <<< "$logs" || fail "the log doesn't name the stack revision"
in_setup_mode "the first install"
set_password
[ "$(code "$base/healthz")" = 200 ] || fail "/healthz isn't 200 after setup"

step "each container writes its volumes, as its own user (10001, 30000, 1000, 999)"
for d in /data /share /run/patchbay/requests /run/patchbay/requests-config-backup; do
    px -u 10001 patchbay sh -c "touch $d/.ci && rm $d/.ci" || fail "patchbay can't write $d as 10001"
done
px -u 10001 patchbay-poller sh -c 'touch /data/.ci && rm /data/.ci' || fail "the poller can't write /data as 10001"
[ "$(px patchbay id -u | tr -d '\r')" = 10001 ] || fail "patchbay isn't uid 10001"
px patchbay id -G | tr ' ' '\n' | grep -qx 30000 || fail "patchbay isn't in group 30000"
# the engines own these two volumes; patchbay reads them as group 30000
px patchbay ls /run/patchbay/link /run/patchbay/configs > /dev/null || fail "patchbay can't read the engines' volumes as group 30000"
echo "monitoring engine user: $(px -u librenms patchbay-monitor id)"
px -u librenms patchbay-monitor sh -c 'touch /data/.ci && rm /data/.ci' || fail "the monitoring engine can't write /data as its user"
# the config backup engine starts as root, and gives the device list and the
# files it writes to 30000 (the oxidized user) once there is a list; a new
# volume holds nothing yet, so its owner is only shown here and the later
# steps show that Oxidized serves from it
echo "config backup volume: $(px patchbay-config-backup ls -ldn /home/oxidized/.config/oxidized)"
# patchbay writes the device list there (#356): whichever container made the
# volume (here it is often patchbay's, as 10001 with mode 0755), the engine
# makes it its own and writable by its group at each start
cb_modes() { px patchbay-config-backup stat -c '%a %u %g' /home/oxidized/.config/oxidized | tr -d '\r'; }
cb_writable() { [ "$(cb_modes)" = "2770 30000 30000" ]; }
until_ok 60 "the config backup engine to make its volume writable by its group" cb_writable
for c in patchbay patchbay-poller; do
    px "$c" sh -c 'touch /run/patchbay/configs/.ci && rm /run/patchbay/configs/.ci' \
        || fail "$c can't write the config backup volume as group 30000"
done
px patchbay-config-backup sh -c 'touch /home/oxidized/.config/oxidized/.ci && rm /home/oxidized/.config/oxidized/.ci' \
    || fail "the config backup engine can't write its volume"
px -u 999 patchbay-monitor-db sh -c 'touch /var/lib/mysql/.ci && rm /var/lib/mysql/.ci' \
    || fail "the monitoring database can't write its volume as 999"
echo "ok"

step "the layout: the monitoring database and cache are on the internal network only"
[ "$(podman network inspect --format '{{.Internal}}' patchbay-engines)" = true ] || fail "the engines network isn't internal"
# the names that must not resolve stay strict: one answer is the verdict (the
# three positive checks above show that DNS answers)
resolves() { px patchbay python -c "import socket,sys; socket.gethostbyname(sys.argv[1])" "$1" > /dev/null 2>&1; }
resolve_retry patchbay poller
resolve_retry patchbay librenms
resolve_retry patchbay oxidized
for c in patchbay-monitor-db patchbay-monitor-cache; do
    nets=$(podman inspect --format '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$c")
    [ "$nets" = "patchbay-engines " ] || fail "$c is on: $nets"
done
for name in monitor-db monitor-cache; do
    if resolves "$name"; then fail "patchbay resolves $name, which is on the internal network only"; fi
done

step "the monitoring engine answers"
until_ok 600 "the monitoring engine's web service" \
    px patchbay-monitor curl -fsS -o /dev/null http://localhost:8000/login
if px patchbay-monitor sh -c 'command -v patchbay-setup' > /dev/null 2>&1; then
    # the image sets itself up (#350): the link file holds the address and a token
    step "the link file (#350): owners, modes, who can read it, and the token against the engine"
    until_ok 600 "the link file" px patchbay-poller test -r /run/patchbay/link/monitor.json
    modes=$(px patchbay-monitor stat -c '%u %g %a' /run/patchbay/link /run/patchbay/link/monitor.json | tr -d '\r' | tr '\n' ' ')
    [ "$modes" = "0 10001 750 10001 10001 400 " ] || fail "the link volume's owners and modes are: $modes"
    echo "the link volume, as the engine sees it: $modes"
    # the first start alone, with no restart (#438): Podman gives a new volume
    # the owner of the first mount point it copies, so the folder, seen from
    # the user namespace, must already be the setup's, whichever container won
    check_link_dir patchbay-link
    # the images' mount points did it, not the engine's repair
    check_requests_dir "after the first start"
    ! podman logs patchbay-monitor 2>&1 | grep 'set the owner and mode of /run/patchbay/requests' \
        || fail "the first start had to repair the requests folder"
    for c in patchbay patchbay-poller; do
        px -u 10001 "$c" python -c "import json; json.load(open('/run/patchbay/link/monitor.json'))" \
            || fail "$c can't read the link file as 10001"
    done
    if px -u librenms patchbay-monitor cat /run/patchbay/link/monitor.json > /dev/null 2>&1; then
        fail "the engine's librenms user can read the link file"
    fi
    # one try: the engine's status, or "error ..." (a lookup that fails
    # while aardvark-dns reloads gives a gaierror, which is retried below)
    token_status() {
        px patchbay-poller python -c "
import json, urllib.request as u
d = json.load(open('/run/patchbay/link/monitor.json'))
r = u.Request('http://librenms:8000/api/v0/system', headers={'X-Auth-Token': d['token']})
try:
    print(u.urlopen(r, timeout=20).status)
except u.HTTPError as e:
    print(e.code)
except Exception as e:
    print('error', type(e).__name__)" 2> /dev/null | tr -d '\r'
    }
    status=
    end=$((SECONDS + 90))
    while :; do
        status=$(token_status || true)
        case "$status" in error*) ;; *) break ;; esac
        [ "$SECONDS" -lt "$end" ] || fail "the engine's API didn't answer at http://librenms:8000 within 90s ($status)"
        sleep 3
    done
    [ "$status" = 200 ] || fail "the link file's token gave $status from the engine"
    token=$(px patchbay-poller python -c "import json; print(json.load(open('/run/patchbay/link/monitor.json'))['token'])" | tr -d '\r')
else
    # patchbay polls the engines only from the link file (#351)
    fail "the engine image has no patchbay-setup, so it writes no link file for patchbay to poll from"
fi
[ -n "$token" ] || fail "no API token"
echo "::add-mask::$token"

step "the config backup engine serves its API once it has a device list"
hand_written_oxidized
until_ok 180 "Oxidized to serve its API through the alias" \
    px patchbay-poller python -c "import urllib.request as u; u.urlopen('http://oxidized:8888/nodes.json', timeout=5)"
px -u oxidized patchbay-config-backup sh -c 'touch /home/oxidized/.config/oxidized/.ci && rm /home/oxidized/.config/oxidized/.ci' \
    || fail "the config backup engine can't write its volume as 30000 once it has a device list"

step "the config backup engine's own link file (#408): owner, mode, and no mount of the token's volume"
cbm=$(px patchbay-config-backup stat -c '%u %g %a' /run/patchbay/link-config-backup/config-backup.json | tr -d '\r')
[ "$cbm" = "10001 10001 400" ] || fail "the config backup link file's owner and mode are: $cbm"
! px patchbay-config-backup test -e /run/patchbay/link || fail "the config backup engine mounts the link volume"
check_link_dir patchbay-link-config-backup    # after the first start, with no restart (#438)

step "sources: no source entry; Settings lists both engines as managed (#351)"
# patchbay reads the link file itself: nothing is typed, saved, or set
signed_in || fail "sign-in failed"
page=$(curl -s --max-time 20 -b "$jar" "$base/settings/sources") || fail "Settings didn't answer"
for role in monitor config-backup; do
    grep -q "id=\"managed-$role\"" <<< "$page" || fail "Settings doesn't list the $role engine as managed"
done
grep -q 'managed by the stack file' <<< "$page" || fail "Settings doesn't say that the engines are managed"
! grep -q 'class="row" id="row-' <<< "$page" || fail "Settings lists a data source that nobody typed"
! grep -qF -e "$token" <<< "$page" || fail "Settings shows the token"

step "a poll with no source entry reaches both engines through the link volume"
# the poll resolves both engines' names, so a dropped lookup (#418) shows as a
# [fail] line; the poll repeats within a bound, and the last result is the verdict
end=$((SECONDS + 90))
while :; do
    poll=$(px patchbay-poller patchbay poll) && ! grep -q '^\[fail\]' <<< "$poll" && break
    echo "$poll"
    [ "$SECONDS" -lt "$end" ] || break
    echo "the poll had an error; trying again"
    sleep 5
done
echo "$poll"
! grep -q "can't open the link file" <<< "$poll" || fail "the poll can't open a link file (#438)"
grep -q '^\[ok\]   librenms: ' <<< "$poll" || fail "the poll didn't read LibreNMS"
grep -q '^\[ok\]   oxidized: ' <<< "$poll" || fail "the poll didn't read Oxidized"
! grep -q '^\[fail\]' <<< "$poll" || fail "the poll has a source error"

step "config backup logins: patchbay writes the engine's list, and the engine loads it (#356, #357)"
login_pw="ci-login-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
echo "::add-mask::$login_pw"
cbdir=/home/oxidized/.config/oxidized
# the hand-written files above aren't patchbay's: out of the way
# (a rename within the volume: across filesystems, mv can't keep the owner)
px patchbay-config-backup sh -c "mkdir -p $cbdir/hand && mv $cbdir/config $cbdir/router.db $cbdir/hand/" \
    || fail "the hand-written files didn't move"
px -i -e "CI_LOGIN_PASSWORD=$login_pw" patchbay-poller sh -c \
    'patchbay settings export > /tmp/ci.toml && cat >> /tmp/ci.toml && patchbay settings import /tmp/ci.toml > /dev/null && rm /tmp/ci.toml' <<'EOF_TOML' \
    || fail "the settings import of a login failed"
[[devices]]
name = "sim2"
address = "192.0.2.2"

[[logins]]
name = "ci"
user = "backup"
password_env = "CI_LOGIN_PASSWORD"

[[device_logins]]
device = "sim2"
login = "ci"
model = "ios"
EOF_TOML
# with the hand-written list gone, the engine stops Oxidized until patchbay's
# list is there, so this poll may find Oxidized down: that source alone may fail
poll=$(px patchbay-poller patchbay poll 2>&1) || true
! grep -v '^\[fail\] oxidized: ' <<< "$poll" | grep -q '^\[fail\]' \
    || { echo "$poll"; fail "the poll that writes the list has a source error"; }
grep -q '^\[ok\]   config backup engine: wrote its device list (1 device)' <<< "$poll" \
    || { echo "$poll"; fail "patchbay didn't write the engine's device list"; }
for f in config router.db; do
    modes=$(px patchbay-config-backup stat -c '%a %g' "$cbdir/$f" | tr -d '\r')
    [ "$modes" = "440 30000" ] || fail "the engine's $f has mode and group: $modes"
done
# the engine asks the device for its SSH host key (#425): 192.0.2.2 doesn't
# answer, so it stays out of Oxidized's list, and the poll says why
waiting() { px patchbay-config-backup sh -c "grep -q '\"state\": \"waiting\"' $cbdir/hostkeys/state.json && grep -q '\"tried\"' $cbdir/hostkeys/state.json"; }
until_ok 120 "the engine to try the device for its SSH host key" waiting
poll=$(px patchbay-poller patchbay poll 2>&1) || true
grep -q "^\[warn\] config backup engine: sim2: the engine hasn't recorded its SSH host key yet" <<< "$poll" \
    || { echo "$poll"; fail "the poll doesn't say that the device has no host key"; }
! px --user oxidized patchbay-config-backup grep -q '^sim2' "$cbdir/hostkeys/router.db" \
    || fail "a device without a host key is in Oxidized's list"
# a key recorded for it, as the engine's user, as if it had answered: the
# engine lists the device, Oxidized tries it, and its hook records the run
record_key() {
    px --user oxidized patchbay-config-backup sh -c "
        grep -q '^192.0.2.2 ' $cbdir/hostkeys/known_hosts 2> /dev/null || {
            rm -f /tmp/ci-key /tmp/ci-key.pub && ssh-keygen -q -t ed25519 -N '' -f /tmp/ci-key &&
            awk '{print \"192.0.2.2\", \$1, \$2}' /tmp/ci-key.pub >> $cbdir/hostkeys/known_hosts; }
        grep -q '^sim2' $cbdir/hostkeys/router.db"
}
until_ok 120 "the engine to list the device once it has a key" record_key
# patchbay's config has no web listener (#357): the engine loads the list,
# tries the device (192.0.2.2 doesn't answer), and its hook records the run
run_recorded() { px patchbay-config-backup test -s "$cbdir/status/sim2"; }
until_ok 300 "the engine's hook to record the device's run" run_recorded
listens() { px patchbay-config-backup sh -c "awk '\$4 == \"0A\" && \$2 ~ /:22B8\$/' /proc/net/tcp /proc/net/tcp6 2> /dev/null" | grep -q .; }
! listens || fail "the config backup engine listens on 8888 with patchbay's config"
poll=$(px patchbay-poller patchbay poll 2>&1) || true     # another source's trouble is checked elsewhere
grep -q '^\[ok\]   oxidized: ' <<< "$poll" || { echo "$poll"; fail "the poll didn't read the engine's files"; }
logs=$(journalctl --user --no-pager -u 'patchbay*' 2>&1)
! grep -qF "$login_pw" <<< "$logs" || fail "a unit's log holds the login's password"

step "everything is up"
[ "$(code "$base/healthz")" = 200 ] || fail "/healthz isn't 200 after the poll"
# a unit may restart while it waits for its database (Restart=always), so
# the restarts are shown, and the end state is what counts
for c in patchbay patchbay-poller patchbay-monitor patchbay-monitor-poller patchbay-monitor-db patchbay-monitor-cache patchbay-config-backup; do
    echo "$c: restarts $(sctl show --property=NRestarts --value "$c.service" 2> /dev/null)"
    running "$c" || fail "$c isn't running"
done

step "health: the units carry the image's health check, which Podman ignores otherwise (#348)"
podman healthcheck run patchbay || fail "podman healthcheck run patchbay failed: the unit has no HealthCmd, or patchbay is unhealthy"
podman healthcheck run patchbay-poller || fail "podman healthcheck run patchbay-poller failed"
# podman ps shows it once the first timed check has run
until_ok 300 "podman to report patchbay healthy" is_healthy patchbay
until_ok 300 "podman to report the poller healthy" is_healthy patchbay-poller
# the engine's upstream check, which the units spell out too (#515)
for c in patchbay-monitor patchbay-monitor-poller; do
    until_ok 600 "podman to report $c healthy" is_healthy "$c"
done

step "a requests folder that belongs to root: a restart of the monitoring engine gives it back to patchbay (#671)"
podman unshare chown 0:0 "$(podman volume inspect --format '{{.Mountpoint}}' patchbay-requests)"
[ "$(volume_dir patchbay-requests)" = "0:0 700" ] || fail "the test didn't give the requests folder to root"
! px -u 10001 patchbay-poller sh -c 'touch /run/patchbay/requests/.ci' 2> /dev/null || fail "patchbay still writes root's requests folder"
poll=$(px patchbay-poller patchbay poll 2>&1) || true
grep -q "couldn't acknowledge the engine's API token" <<< "$poll" || { echo "$poll"; fail "the poll doesn't warn about the requests folder"; }
sctl restart patchbay-monitor
repaired() { podman logs patchbay-monitor 2>&1 | grep 'set the owner and mode of /run/patchbay/requests to 10001:10001, 0700 (it was: 0 0 700)'; }
until_ok 180 "the monitoring engine to repair the requests folder" repaired
check_requests_dir "after the restart"
monitor_answers
# the engine's name can fail to resolve just after the restart (#418)
acked() {
    poll=$(px patchbay-poller patchbay poll 2>&1) || true
    grep -q '^\[ok\]   librenms: ' <<< "$poll" && ! grep -q "couldn't acknowledge" <<< "$poll"
}
until_ok 180 "a poll that acknowledges the engine's API token" acked

step "a crash of patchbay restarts the whole stack under Podman, and it comes back by itself (#514)"
# Every other unit is PartOf=patchbay.service, and systemd passes the restart job
# that Restart=always queues after a crash on to them. Compose restarts patchbay
# alone; under Podman the decision (#514) is to document the difference. This
# pins what happens today, so a systemd or Quadlet change shows up here.
started() { podman inspect --format '{{.State.StartedAt}}' "$1"; }
others="patchbay-monitor-db patchbay-poller patchbay-monitor patchbay-config-backup"
declare -A before
for c in $others; do before[$c]=$(started "$c"); done
pb_before=$(started patchbay)
n_before=$(sctl show --property=NRestarts --value patchbay.service)
mark=$(date '+%Y-%m-%d %H:%M:%S')
podman kill patchbay > /dev/null
until_ok 120 "systemd to restart patchbay after the crash" \
    sh -c "[ \"\$(systemctl --user show --property=NRestarts --value patchbay.service)\" -gt $n_before ]"
# no one restarts the stack by hand: every unit is up and healthy again within a bound
stack_up
until_ok 300 "patchbay to be healthy again" is_healthy patchbay
until_ok 300 "the poller to be healthy again" is_healthy patchbay-poller
[ "$(started patchbay)" != "$pb_before" ] || fail "patchbay's StartedAt didn't change: the crash didn't restart it"
for c in $others; do
    [ "$(started "$c")" != "${before[$c]}" ] || {
        journalctl --user --no-pager --since "$mark" -u 'patchbay*' 2>&1 | grep -E 'Stopp|Started|Scheduled restart|Main process exited|Failed' | head -60 || true
        fail "$c wasn't restarted by patchbay's crash: systemd or Quadlet changed what PartOf= passes on, so update the note in docs/podman.md (#514)"
    }
done
echo "a crash of patchbay restarted the whole stack; it is up again:$others"
for c in patchbay $others; do running "$c" || fail "$c isn't running after patchbay's crash"; done

step "go back to a backup: back up, stop, restore with a one-off container, start (the guide's restore)"
grep -q '^Image=ghcr.io/dsmorgan/patchbay:' "$units/patchbay.container" || fail "patchbay.container doesn't name the image that the guide's grep shows"
px patchbay patchbay backup /data/backups/ci-before-restore.db
stop_stack
restored=$(podman run --rm -v patchbay-data:/data ghcr.io/dsmorgan/patchbay:ci patchbay restore /data/backups/ci-before-restore.db 2>&1) \
    || { echo "$restored"; fail "patchbay restore failed"; }
echo "$restored"

# (in the same stop, to spare a second stack start)
step "both networks deleted under their active units: starting patchbay alone creates them again (#668)"
for net in default engines; do
    sctl is-active --quiet "patchbay-$net-network.service" || fail "the $net network unit isn't active with the stack stopped"
    podman network rm "patchbay-$net" > /dev/null || fail "can't delete the $net network"
done
sctl start patchbay
stack_up
until_ok 300 "patchbay to be healthy on the new networks" is_healthy patchbay
[ "$(podman network inspect --format '{{.Internal}}' patchbay-engines)" = true ] || fail "the recreated engines network isn't internal"
[ "$(podman network inspect --format '{{.Internal}}' patchbay-default)" = false ] || fail "the recreated default network is internal"
resolve_retry patchbay librenms
networks_made() { podman network inspect --format '{{.Name}} {{.Created}}' patchbay-default patchbay-engines; }
made=$(networks_made)
signed_in || fail "the password doesn't sign in after a restore"

step "refresh the units, as the guide does: stop, remove the old ones, extract, daemon-reload, start"
stop_stack
install_bundle "$new_bundle" 1
sctl start patchbay || { sctl status patchbay --no-pager || true; fail "systemctl start patchbay failed after the refresh"; }
stack_up
[ "$(networks_made)" = "$made" ] || fail "a restart replaced a network that existed: $(networks_made), was $made"
signed_in || fail "the password doesn't sign in after the refresh"
[ "$(code "$base/healthz")" = 200 ] || fail "/healthz isn't 200 after the refresh"
[ "$(px patchbay python -c "import os; print(os.environ['container'])" | tr -d '\r')" = podman ] \
    || fail "the container doesn't see container=podman, which Ops reads to show the Podman steps"

step "the reset that Ops shows for a database that refuses its password runs under Podman (#404)"
# The stack test restores an older dbdata for real; here the engine's state
# file is written in its place, and the reset sets the password that the
# database already takes, which checks the Podman commands themselves: they
# stop the units, reset through the database's image and volumes, and start
# the units again, and the engine's next start removes the state file.
# The engine's start also removes that file, once its database takes the
# password, which after the restart above can be seconds after every unit
# runs (#623). Write it only when that start is past the check: its setup,
# which comes next, has said that the token works.
engine_started() {
    local logs
    logs=$(podman logs patchbay-monitor 2>&1) || return 1
    grep -q '^patchbay-setup: the API token works' <<< "$logs"
}
until_ok 600 "the monitoring engine's start to check its database" engine_started
px patchbay-monitor sh -c 'd=/run/patchbay/link
printf "{\"format\": 1, \"state\": \"refused\", \"at\": \"2026-01-01T00:00:00Z\"}\n" > $d/.monitor-db-state.json.ci
chown 10001:10001 $d/.monitor-db-state.json.ci && chmod 0400 $d/.monitor-db-state.json.ci
mv $d/.monitor-db-state.json.ci $d/monitor-db-state.json'
signed_in || fail "sign-in failed"
ops=$(curl -s --max-time 20 -b "$jar" "$base/ops")
grep -q 'id="engine-db-refused"' <<< "$ops" || fail "Ops doesn't say that the engine's database refuses its password"
reset=$(python3 -c '
import html, re, sys
m = re.search(r"<pre[^>]*\bid=\"engine-db-reset-units\"[^>]*>(.*?)</pre>", sys.stdin.read(), re.S)
print(html.unescape(m.group(1)) if m else "")' <<< "$ops")
grep -q '^podman run ' <<< "$reset" || fail "Ops doesn't show the Podman reset: $reset"
said=$(bash -c "$reset" 2>&1) || { echo "$said"; fail "the Podman reset from Ops failed"; }
echo "$said"
grep -q 'takes the password in engine-secrets again' <<< "$said" || fail "the reset didn't say that it worked"
no_refusal() { ! px patchbay-monitor test -e /run/patchbay/link/monitor-db-state.json; }
until_ok 300 "the engine's start to remove the state file" no_refusal
stack_up
until_ok 600 "the monitoring engine's web service after the reset" \
    px patchbay-monitor curl -fsS -o /dev/null http://localhost:8000/login
# patchbay reaches the engine by its name again
last_poll=$scratch/last-poll
polled() {
    px patchbay-poller patchbay poll > "$last_poll" 2>&1 || true
    grep -q '^\[ok\]   librenms: ' "$last_poll"
}
end=$((SECONDS + 300))
until polled; do
    [ "$SECONDS" -lt "$end" ] || { cat "$last_poll"; fail "no poll read LibreNMS in 300s after the reset"; }
    sleep 3
done
signed_in || fail "the password doesn't sign in after the reset"

step "init.env: only init's container has MYSQL_PASSWORD"
# last but one: init writes the engine's password, so the engines are not
# expected to work after this step
(umask 077; printf 'MYSQL_PASSWORD=%s\n' 'ci-init-only-secret' > "$env_dir/init.env")
echo "::add-mask::ci-init-only-secret"
sctl restart patchbay-init
until_ok 120 "init to finish" sctl is-active --quiet patchbay-init.service
# init runs once and its container is removed, so its log is the check: with
# a password already in engine-secrets it says that it kept it and names the
# MYSQL_PASSWORD it was given; without the variable it says nothing of it
until_ok 60 "init's log to name MYSQL_PASSWORD" \
    sh -c "journalctl --user -u patchbay-init --no-pager | grep -q 'MYSQL_PASSWORD in .env'"
for c in patchbay patchbay-poller patchbay-monitor patchbay-config-backup; do
    if podman inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$c" | grep -q '^MYSQL_PASSWORD='; then
        fail "$c has MYSQL_PASSWORD, which only init's file may carry"
    fi
done

step "Podman 4.9's override: a full copy in a directory Quadlet reads first survives an upgrade"
# the bundle goes where a root-installed bundle goes, and a copy of one unit,
# with a change, stays in the user's own directory
sudo mkdir -p "$override_dir"
sudo cp -a "$units"/patchbay* "$override_dir"/
rm -f "$units"/patchbay*
cp "$override_dir/patchbay-poller.container" "$units/patchbay-poller.container"
sed -i 's/^\(Environment=PATCHBAY_STACK=[0-9]*\)$/\1\nEnvironment=PATCHBAY_CI_OVERRIDE=kept/' "$units/patchbay-poller.container"
grep -q PATCHBAY_CI_OVERRIDE "$units/patchbay-poller.container" || fail "the override copy didn't change"
sctl daemon-reload
sctl restart patchbay-poller
until_ok 120 "the poller" running patchbay-poller
px patchbay-poller printenv PATCHBAY_CI_OVERRIDE | grep -qx kept || fail "the copy in the user's directory didn't win"
# an upgrade: the old units go, the new ones go in
sudo rm -f "$override_dir"/patchbay*
sudo tar -xz -C "$override_dir" -f "$new_bundle"
sudo sed -i -E 's#^(Image=ghcr\.io/dsmorgan/patchbay[a-z-]*):[^:]+$#\1:ci#' "$override_dir"/patchbay*.container
sctl daemon-reload
sctl restart patchbay-poller
until_ok 120 "the poller" running patchbay-poller
px patchbay-poller printenv PATCHBAY_CI_OVERRIDE | grep -qx kept || fail "the override didn't survive the upgrade"
# the guide's diff of the new unit against the copy shows the override
! diff "$override_dir/patchbay-poller.container" "$units/patchbay-poller.container" > "$scratch/override.diff" || fail "the copy doesn't differ from the new unit"
grep -q PATCHBAY_CI_OVERRIDE "$scratch/override.diff" || fail "the diff doesn't show the override"
[ "$(code "$base/healthz")" = 200 ] || fail "/healthz isn't 200 after the override test"

step "Remove, as the guide says, and install again in the same session (#523)"
# no reboot and no new login session: the network and volume units were
# active before the Remove, which is what broke a reinstall
sctl is-active --quiet patchbay-default-network.service || fail "the network unit isn't active before the Remove"
guide_remove
left=$( { podman ps -aq; podman volume ls -q --filter name=patchbay; podman network ls -q --filter name=patchbay; } | grep -c . || true)
[ "$left" = 0 ] || fail "the guide's Remove left $left containers, volumes, or networks"
[ -z "$(ls "$units" 2> /dev/null | grep '^patchbay' || true)" ] || fail "the guide's Remove left units in $units"
[ ! -e "$env_dir" ] || fail "the guide's Remove left $env_dir"
for unit in patchbay-default-network.service patchbay-engines-network.service; do
    ! sctl is-active --quiet "$unit" || fail "$unit is still active after the guide's Remove"
done
install_bundle "$new_bundle" 1
sctl start patchbay
stack_up
until_ok 60 "the network to exist again" podman network exists patchbay-default
[ "$(code "$base/healthz")" = 200 ] || fail "/healthz isn't 200 after the reinstall"
setup_code > /dev/null || fail "the reinstall shows no setup code"
in_setup_mode "the reinstall"
echo "the reinstall started, in setup mode"

step "stop, remove, and leave nothing"
remove
left=$( { podman ps -aq; podman volume ls -q --filter name=patchbay; podman network ls -q --filter name=patchbay; } | grep -c . || true)
[ "$left" = 0 ] || fail "stop and remove left $left containers, volumes, or networks"
[ -z "$(ls "$units" 2> /dev/null | grep '^patchbay' || true)" ] || fail "units are left in $units"
[ -z "$(sctl list-units 'patchbay*' --all --no-legend 2> /dev/null)" ] || fail "units are still loaded"
trap - EXIT
rm -rf "$scratch"
echo "ok: podman $version, bundle booted${old_bundle:+, upgraded from $old_version}"
