# The checks that an upgrade, and a go back, must keep (#338, #507), for the
# Compose upgrade test (scripts/stack_upgrade_ci.sh) and the Podman one
# (scripts/podman_ci.sh). Source this file; it runs nothing by itself.
#
# The caller defines, for its own container runtime:
#
#   fail MESSAGE          prints the error and exits 1
#   until_ok SECONDS WHAT COMMAND...
#   in_poller CMD...      runs CMD in the poller's container, with no TTY
#   in_config_backup CMD...
#   lnms ARGS...          runs LibreNMS's lnms in the monitoring engine, as librenms
#
# Names inside a rootless Podman stack can fail to resolve for a moment while
# aardvark-dns reloads its records (#418), so a check that reaches an engine
# by name repeats within a bound, and the last answer is the verdict. An HTTP
# status from the engine is a verdict at once.

# poll_retry_s: how long good_poll repeats while a poll fails, and add_sim
# repeats an add that fails. 90 under Podman, whose DNS can drop a lookup; a
# Docker caller sets 0, because a failing poll there is a verdict (#418).
poll_retry_s=${poll_retry_s:-90}

# sim_devices: 1 once the monitoring engine monitors the simulated device, 0
# before. A caller whose previous release can't add it (a Podman bundle from
# before #520 has no NET_RAW, so LibreNMS can't ping) sets 0 and adds it after
# the upgrade.
sim_devices=1

# py CODE [ARGS...]: Python in the poller
py() { in_poller python -c "$@" | tr -d '\r'; }

# link_sum FILE [skip]: a digest of a link file, as patchbay reads it. With
# `skip`, the digest leaves out the file's `version` key: the config backup
# engine rewrites that at each start with the version of its image, so it
# changes with an upgrade or a rollback (#595); every other key must not.
link_sum() {
    py "import hashlib,json,sys
raw = open(sys.argv[1], 'rb').read()
if len(sys.argv) > 2:
    d = json.loads(raw)
    d.pop('version', None)
    raw = json.dumps(d, sort_keys=True).encode()
print(hashlib.sha256(raw).hexdigest())" "$1" ${2:+"$2"}
}

# link KEY: one key of the monitoring engine's link file
link() { py "import json,sys; print(json.load(open('/run/patchbay/link/monitor.json'))[sys.argv[1]])" "$1"; }

# model: the counts of devices and ports in patchbay's model
model() {
    py "
import sqlite3
c = sqlite3.connect('file:/data/patchbay.db?mode=ro', uri=True)
print(c.execute('select count(*) from devices').fetchone()[0],
      c.execute('select count(*) from interfaces').fetchone()[0])"
}

# api TOKEN PATH: the HTTP status of one read from the monitoring engine, at
# the link file's address, or "error NAME" when no answer came
api() {
    py "
import sys, json, urllib.request as u, urllib.error as e
address = json.load(open('/run/patchbay/link/monitor.json'))['address']
r = u.Request(address + sys.argv[2], headers={'X-Auth-Token': sys.argv[1]})
try: print(u.urlopen(r, timeout=10).status)
except e.HTTPError as x: print(x.code)
except Exception as x: print('error', type(x).__name__)" "$1" "$2" || echo "error exec"
}

# api_status TOKEN PATH: api, again while the engine gives no answer, for 90 s
api_status() {
    local status end=$((SECONDS + 90))
    while :; do
        status=$(api "$1" "$2")
        case "$status" in error*) ;; *) break ;; esac
        [ "$SECONDS" -lt "$end" ] || break
        sleep 3
    done
    echo "$status"
}

# good_poll WHEN: a poll reads LibreNMS (the simulated device and its ports,
# once sim_devices is 1) and Oxidized, it exits 0, and no source fails; it
# repeats for poll_retry_s while it exits otherwise or a source fails. Leaves the
# poll's output in $poll.
good_poll() {
    local when=$1 end=$((SECONDS + poll_retry_s)) rc
    while :; do
        rc=0
        poll=$(in_poller patchbay poll 2>&1) || rc=$?
        [ "$rc" != 0 ] || ! grep -q '^\[fail\]' <<< "$poll" || rc=fail
        [ "$rc" != 0 ] || break
        [ "$SECONDS" -lt "$end" ] || break
        echo "the poll $when had an error; trying again"
        sleep 5
    done
    echo "$poll"
    [ "$rc" = 0 ] || [ "$rc" = fail ] || fail "the poll $when exited $rc"
    ! grep -q '^\[fail\]' <<< "$poll" || fail "the poll $when has a source error"
    grep -q '^\[ok\]   oxidized: ' <<< "$poll" || fail "the poll $when didn't read Oxidized"
    grep -q '^\[ok\]   librenms: ' <<< "$poll" || fail "the poll $when didn't read LibreNMS"
    [ "$sim_devices" = 0 ] || grep -q '^\[ok\]   librenms: 1 devices\?, [1-9][0-9]* ports\?' <<< "$poll" \
        || fail "the poll $when didn't read the device and its ports"
}

# snmpd_conf FILE: the simulated device's agent, which answers as sim1
snmpd_conf() {
    cat > "$1" <<'CONF'
agentaddress udp:161
rocommunity cipublic default
sysName sim1.example.net
CONF
}

# add_sim HOST: the monitoring engine monitors the simulated device
add_sim() {
    local end=$((SECONDS + poll_retry_s))
    until lnms device:add --v2c -c cipublic "$1"; do    # a name can fail to resolve for a moment
        [ "$SECONDS" -lt "$end" ] || fail "the monitoring engine didn't add $1"
        sleep 3
    done
    lnms device:discover "$1" > /dev/null || fail "the monitoring engine didn't discover $1"
    lnms device:poll "$1" > /dev/null || fail "the monitoring engine didn't poll $1"
}

# hand_written_oxidized: the config backup engine waits with no device list;
# give it one, the way docs/own-engines.md writes one, so that patchbay's poll
# reads Oxidized too
hand_written_oxidized() {
    in_config_backup sh -c 'd=/home/oxidized/.config/oxidized
cat > $d/config <<EOF
username: ci
password: ci
model: ios
interval: 3600
rest: 0.0.0.0:8888
input:
  default: ssh
output:
  default: git
  git:
    user: oxidized
    email: oxidized@example.net
    repo: "$d/repo/configs.git"
source:
  default: csv
  csv:
    file: "$d/router.db"
    delimiter: !!str ":"
    map:
      name: 0
      ip: 1
      model: 2
EOF
echo "sim1:192.0.2.1:ios" > $d/router.db
chown oxidized:oxidized $d/config $d/router.db' || fail "the config backup engine's hand-written files weren't written"
}

# engines_ready: both engines have set themselves up and written their link
# files, so the monitoring engine takes a device
engines_ready() {
    until_ok 600 "the monitoring engine's link file" in_poller test -r /run/patchbay/link/monitor.json
    until_ok 120 "the config backup engine's link file" in_poller test -r /run/patchbay/link-config-backup/config-backup.json
}

# engines_before [WHEN]: with the engines set up, the simulated device added, and
# Oxidized given its list, record what an upgrade must keep: the token (which
# the engine takes), both link files, and the model after a good poll. Sets
# token, monitor_sum, backup_sum, devices, and ports.
engines_before() {
    local when=${1:-before the upgrade}
    engines_ready
    token=$(link token) || fail "can't read the token from the monitoring engine's link file"
    [ -n "$token" ] || fail "no token in the link file"
    echo "::add-mask::$token"
    [ "$(api_status "$token" /api/v0/system)" = 200 ] || fail "the engine refuses the token from the link file"
    until_ok 180 "Oxidized to serve its API" \
        in_poller python -c "import urllib.request as u; u.urlopen('http://oxidized:8888/nodes.json', timeout=5)"
    good_poll "$when"
    read -r devices ports <<< "$(model)"
    [ "$sim_devices" = 0 ] || { [ "$devices" = 1 ] && [ "$ports" -gt 0 ]; } \
        || fail "the model has $devices devices and $ports ports $when"
    monitor_sum=$(link_sum /run/patchbay/link/monitor.json) || fail "can't read the monitoring engine's link file"
    backup_sum=$(link_sum /run/patchbay/link-config-backup/config-backup.json skip) || fail "can't read the config backup engine's link file"
    echo "$when: $devices device, $ports ports"
}

# engines_kept WHEN: what engines_before recorded is still so, and a poll
# reads both engines
engines_kept() {
    local when=$1 devices_now ports_now
    [ "$(link_sum /run/patchbay/link/monitor.json)" = "$monitor_sum" ] || fail "the monitoring engine's link file changed $when"
    [ "$(link_sum /run/patchbay/link-config-backup/config-backup.json skip)" = "$backup_sum" ] \
        || fail "the config backup engine's link file changed $when"
    [ "$(link token)" = "$token" ] || fail "the token in the link file changed $when"
    [ "$(api_status "$token" /api/v0/system)" = 200 ] || fail "the engine refuses the token $when"
    good_poll "$when"
    read -r devices_now ports_now <<< "$(model)"
    [ "$devices_now" = "$devices" ] && [ "$ports_now" -ge "$ports" ] \
        || fail "the model had $devices devices and $ports ports, and has $devices_now and $ports_now $when"
    echo "$when: $devices_now device, $ports_now ports"
}
