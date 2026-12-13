#!/usr/bin/env bash
# Start the stack file as a user would, with the images this checkout built,
# and check it from the setup code to a good poll (#338).
#
#   scripts/stack_ci.sh full   compose.yaml: patchbay and both engines
#   scripts/stack_ci.sh app    compose.app.yaml: patchbay alone
#
# The caller builds the three images first and tags them as the stack file
# names them, with the tag "ci":
#
#   ghcr.io/dsmorgan/patchbay:ci
#   ghcr.io/dsmorgan/patchbay-monitor:ci
#   ghcr.io/dsmorgan/patchbay-config-backup:ci
#
# The file runs unchanged, from a scratch directory with no .env, as the quick
# start runs it. PATCHBAY_PORT, if set, is the stack file's own published-port
# key (default 8113). The script removes the stack and its volumes on exit,
# passing or failing, and on a pass checks that nothing is left.
set -euo pipefail

mode=${1:?usage: $0 full|app}
here=$(cd "$(dirname "$0")/.." && pwd)
case "$mode" in
    full) file=compose.yaml ;;
    app) file=compose.app.yaml ;;
    *) echo "usage: $0 full|app" >&2; exit 2 ;;
esac

# the caller's own stack settings must not reach the file
unset PATCHBAY_DATA PATCHBAY_SHARE PATCHBAY_CONFIGS PATCHBAY_BIND MYSQL_PASSWORD TZ
export COMPOSE_PROJECT_NAME=pbci-$mode
export PATCHBAY_VERSION=ci PATCHBAY_ENGINES=ci
export PATCHBAY_PORT=${PATCHBAY_PORT:-8113}
base=http://127.0.0.1:$PATCHBAY_PORT
password="ci-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
echo "::add-mask::$password"

scratch=$(mktemp -d)
cp "$here/$file" "$scratch/compose.yaml"
cd "$scratch"
jar=$scratch/cookies
sim=$COMPOSE_PROJECT_NAME-sim

step() { printf '\n== %s\n' "$*"; }
fail() { echo "::error::$*"; exit 1; }
dc() { docker compose "$@"; }

remove() {
    docker rm -f "$sim" > /dev/null 2>&1 || true
    dc down -v --remove-orphans 2>&1 || true
}

cleanup() {
    rc=$?
    if [ "$rc" -ne 0 ]; then
        echo "::group::stack state at the failure"
        dc ps -a || true
        dc logs --no-color --tail 150 || true
        echo "::endgroup::"
    fi
    remove > /dev/null
    cd / && rm -rf "$scratch"
    exit "$rc"
}
trap cleanup EXIT

# until_ok <seconds> <what> <command...>: run the command every 3 seconds
# until it succeeds
until_ok() {
    local limit=$1 what=$2
    shift 2
    local end=$((SECONDS + limit))
    until "$@" > /dev/null 2>&1; do
        [ "$SECONDS" -lt "$end" ] || fail "timed out after ${limit}s waiting for $what"
        sleep 3
    done
}

healthy() {
    local id
    id=$(dc ps -q "$1")
    [ -n "$id" ] && [ "$(docker inspect --format '{{.State.Health.Status}}' "$id")" = healthy ]
}

running() {
    local id
    id=$(dc ps -q "$1")
    [ -n "$id" ] && [ "$(docker inspect --format '{{.State.Status}} {{.State.Restarting}} {{.RestartCount}}' "$id")" = "running false 0" ]
}

code() { curl -s --max-time 20 -o /dev/null -w '%{http_code}' "$@"; }
# the Origin header is what a browser sends with a form post
post() { curl -s --max-time 20 -o /dev/null -w '%{http_code} %{redirect_url}' -H "Origin: $base" "$@"; }

finish() {
    step "down -v leaves nothing"
    remove
    local left
    left=$( { docker ps -aq --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME"
              docker volume ls -q --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME"
              docker network ls -q --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME"
              docker ps -aq --filter "name=^$sim\$"; } | grep -c . || true)
    [ "$left" = 0 ] || fail "down -v left $left containers, volumes, or networks"
    trap - EXIT
    cd / && rm -rf "$scratch"
    echo "ok: $mode"
    exit 0
}

step "images"
for image in patchbay patchbay-monitor patchbay-config-backup; do
    [ "$mode" = app ] && [ "$image" != patchbay ] && continue
    docker image inspect "ghcr.io/dsmorgan/$image:ci" > /dev/null 2>&1 \
        || fail "ghcr.io/dsmorgan/$image:ci isn't built"
done

step "up -d, with no env file"
[ ! -e .env ] || fail "a .env is in the scratch directory"
# the engines' database and cache come from their registries; this checkout's
# images are already here, and --pull never keeps compose from fetching the
# published ones in their place
[ "$mode" = app ] || dc pull monitor-db monitor-cache
dc up -d --pull never

step "patchbay and its poller are healthy"
until_ok 240 "patchbay to be healthy" healthy patchbay
until_ok 240 "the poller to be healthy" healthy poller
[ "$(code "$base/healthz")" = 200 ] || fail "/healthz isn't 200"

step "the layout: one published port"
published=$(docker ps --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME" \
    --format '{{.Label "com.docker.compose.service"}} {{.Ports}}' | grep -- '->' || true)
echo "$published"
[ "$(printf '%s\n' "$published" | grep -o -- '->' | wc -l)" -eq 1 ] || fail "the host publishes more than one port"
case "$published" in
    "patchbay "*":$PATCHBAY_PORT->8080/tcp"*) ;;
    *) fail "the one published port isn't patchbay's" ;;
esac

step "the setup code, from the log"
logs=$(dc logs --no-color --no-log-prefix patchbay)
grep -q '^patchbay .*, stack revision 1$' <<< "$logs" || fail "the log doesn't name the stack revision"
setup_code=$(sed -n 's/.*enter the setup code \([A-Z0-9-]*\).*/\1/p' <<< "$logs" | tail -1)
[[ "$setup_code" =~ ^[A-Z0-9]{4}-[A-Z0-9]{4}$ ]] || fail "no setup code in the log"
echo "::add-mask::$setup_code"
[ "$(code "$base/")" = 303 ] || fail "setup mode doesn't send the home page to /setup"
[ "$(code "$base/setup")" = 200 ] || fail "the setup page isn't served"

step "setup: a wrong code is refused, the right one sets the password"
wrong=$(post -d "code=ZZZZ-ZZZZ&password=$password&again=$password" "$base/setup")
case "$wrong" in
    "303 "*"error=code") ;;
    *) fail "a wrong setup code gave: $wrong" ;;
esac
right=$(post -c "$jar" -d "code=$setup_code&password=$password&again=$password" "$base/setup")
[ "$right" = "303 $base/" ] || fail "the setup code gave: $right"
[ "$(code -b "$jar" "$base/")" = 200 ] || fail "the browser that set the password isn't signed in"
[ "$(code "$base/")" = 303 ] || fail "sign-in isn't required after setup"
[ "$(code "$base/setup")" != 200 ] || fail "the setup page is still served"
[ "$(post -d "code=$setup_code&password=$password&again=$password" "$base/setup")" != "303 $base/" ] \
    || fail "setup ran twice"

step "sign-in with the password"
[ "$(post -d "password=wrong-$password" "$base/login")" != "303 $base/" ] || fail "a wrong password signed in"
rm -f "$jar"
[ "$(post -c "$jar" -d "password=$password" "$base/login")" = "303 $base/" ] || fail "sign-in failed"
[ "$(code -b "$jar" "$base/")" = 200 ] || fail "the sign-in cookie isn't accepted"
[ "$(code "$base/healthz")" = 200 ] || fail "/healthz isn't 200 after setup"

if [ "$mode" = app ]; then
    step "compose.app.yaml has patchbay and its poller, and no engines"
    services=$(dc config --services | sort | tr '\n' ' ')
    [ "$services" = "patchbay poller " ] || fail "the services are: $services"
    running poller || fail "the poller isn't running"
    finish
fi

step "the layout: the monitoring database and cache are on the internal network only"
[ "$(docker network inspect --format '{{.Internal}}' "${COMPOSE_PROJECT_NAME}_engines")" = true ] \
    || fail "the engines network isn't internal"
resolves() { dc exec -T patchbay python -c "import socket,sys; socket.gethostbyname(sys.argv[1])" "$1" > /dev/null 2>&1; }
resolves poller || fail "the control name doesn't resolve from patchbay"
resolves librenms || fail "the librenms alias doesn't resolve from patchbay"
for service in monitor-db monitor-cache; do
    nets=$(docker inspect --format '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$(dc ps -q "$service")")
    [ "$nets" = "${COMPOSE_PROJECT_NAME}_engines " ] || fail "$service is on: $nets"
    if resolves "$service"; then
        fail "patchbay resolves $service, which is on the internal network only"
    fi
done
until_ok 300 "the monitoring database to be healthy" healthy monitor-db

step "the monitoring engine sets itself up: discovery interval, service account, token, link file (#350)"
lnms() { dc exec -T -u librenms monitor lnms "$@"; }
# link <key>: one value of the link file, read the way patchbay reads it: as
# patchbay's user, in the poller, from the read-only mount
link() {
    dc exec -T poller python -c "import json,sys; print(json.load(open('/run/patchbay/link/monitor.json'))[sys.argv[1]])" "$1" | tr -d '\r'
}
until_ok 600 "the link file" dc exec -T poller test -r /run/patchbay/link/monitor.json
[ "$(link format)" = 1 ] || fail "the link file isn't format 1"
[ "$(link role)" = monitor ] && [ "$(link engine)" = librenms ] && [ "$(link account)" = patchbay ] \
    || fail "the link file names the wrong role, engine, or account"
address=$(link address)
token=$(link token)
echo "::add-mask::$token"
[[ "$token" =~ ^[0-9]+\|[A-Za-z0-9]+$ ]] || fail "the link file has no token"
[ "$(link token_id)" = "${token%%|*}" ] || fail "token_id isn't the token's id"
modes=$(dc exec -T monitor stat -c '%u %g %a' /run/patchbay/link /run/patchbay/link/monitor.json | tr -d '\r' | tr '\n' ' ')
[ "$modes" = "0 10001 750 10001 10001 400 " ] || fail "the link volume's owners and modes are: $modes"
if dc exec -T -u librenms monitor cat /run/patchbay/link/monitor.json > /dev/null 2>&1; then
    fail "the engine's own user reads the link file"
fi
[ "$(dc exec -T monitor-poller ls -A /run/patchbay/link | tr -d '\r')" = monitor.json ] \
    || fail "the link volume holds more than the link file"
api() { # api <token> <path>: the HTTP status of one read from patchbay's poller
    dc exec -T poller python -c "
import sys, urllib.request as u, urllib.error as e
r = u.Request(sys.argv[1] + sys.argv[3], headers={'X-Auth-Token': sys.argv[2]})
try: print(u.urlopen(r, timeout=10).status)
except e.HTTPError as x: print(x.code)" "$address" "$1" "$2" | tr -d '\r'
}
[ "$(api "$token" /api/v0/system)" = 200 ] || fail "the engine refuses the token from the link file"
[ "$(lnms config:get service_discovery_frequency | tr -d '\r')" = 3600 ] \
    || fail "the discovery interval isn't one hour"
grep -q 'patchbay-setup: made an API token' <<< "$(dc logs --no-color monitor)" \
    || fail "the engine's log doesn't say that it made the token"
# the service account works through its token alone (#399): no password signs
# in to the engine's UI, and the engine's breach check of new passwords has
# its earlier value, the default (on), after the setup turned it off for one
# command
[ "$(lnms config:get --dump password.uncompromised | tr -d '\r')" = true ] \
    || fail "the breach check of new passwords isn't back on"
# who_signs_in <user> <password>: "in" when the engine's own sign-in check
# (the web guard, which checks the account's password hash) accepts the pair.
# The engine's sign-in page redirects to its installer until someone finishes
# it, so the check runs through the guard.
who_signs_in() {
    lnms tinker --execute='echo \Illuminate\Support\Facades\Auth::guard("web")->validate(["username"=>"'"$1"'","password"=>"'"$2"'"]) ? "in" : "out";' \
        | tail -n 1 | tr -d '\r'
}
# a control account with a password, so a refused sign-in means something
control_password="ci-$(od -An -N12 -tx1 /dev/urandom | tr -d ' \n')"
echo "::add-mask::$control_password"
lnms user:add citest -p "$control_password" -r user --no-interaction > /dev/null
[ "$(who_signs_in citest "$control_password")" = in ] || fail "the control account can't sign in to the engine"
[ "$(who_signs_in citest "wrong-$control_password")" = out ] || fail "a wrong password signed in to the engine"
for attempt in "" patchbay "$control_password" "${token#*|}"; do
    [ "$(who_signs_in patchbay "$attempt")" = out ] || fail "the service account signed in to the engine with a password"
done
[ "$(lnms config:get --dump password.uncompromised | tr -d '\r')" = true ] \
    || fail "the breach check changed after a later user:add"
# and the hash itself: NULL, where the control account's isn't
hashes=$(dc exec -T monitor sh -c 'MYSQL_PWD=$(cat "$DB_PASSWORD_FILE") mariadb -N -B -h "$DB_HOST" -u "$DB_USER" "$DB_NAME" \
    -e "select username, password is null from users order by username"' | tr -d '\r' | tr '\t\n' ' ')
[ "$hashes" = "citest 0 patchbay 1 " ] || fail "the accounts' password hashes are not as expected: $hashes"
# the device is the engine image's own snmpd, so no other image is pulled
cat > snmpd.conf <<'EOF'
agentaddress udp:161
rocommunity cipublic default
sysName sim1.example.net
EOF
docker run -d --name "$sim" --network "${COMPOSE_PROJECT_NAME}_default" \
    --network-alias snmp-sim -v "$scratch/snmpd.conf:/etc/snmp/snmpd.conf:ro" \
    --entrypoint snmpd ghcr.io/dsmorgan/patchbay-monitor:ci -f -Lo -C -c /etc/snmp/snmpd.conf > /dev/null
until_ok 60 "the simulated device to answer" \
    dc exec -T monitor snmpget -v2c -c cipublic -t 2 -r 0 snmp-sim 1.3.6.1.2.1.1.5.0
lnms device:add --v2c -c cipublic snmp-sim
lnms device:discover snmp-sim > /dev/null
lnms device:poll snmp-sim > /dev/null

step "the config backup engine starts and stays up"
# with no device list it waits, and waiting is staying up
sleep 5
running config-backup || fail "the config backup engine isn't running"
started=$(docker inspect --format '{{.State.StartedAt}}' "$(dc ps -q config-backup)")
# then a device list, the way docs/deployment.md writes one
dc exec -T config-backup sh -c 'd=/home/oxidized/.config/oxidized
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
chown oxidized:oxidized $d/config $d/router.db'
until_ok 120 "Oxidized to serve its API" \
    dc exec -T poller python -c "import urllib.request as u; u.urlopen('http://oxidized:8888/nodes.json', timeout=5)"
sleep 10
running config-backup || fail "the config backup engine stopped"
[ "$(docker inspect --format '{{.State.StartedAt}}' "$(dc ps -q config-backup)")" = "$started" ] \
    || fail "the config backup engine restarted"

step "sources: no source entry; Settings lists both engines as managed (#351)"
# patchbay reads the link file itself: nothing is typed, saved, or set
page=$(curl -s --max-time 20 -b "$jar" "$base/settings") || fail "Settings didn't answer"
for role in monitor config-backup; do
    grep -q "id=\"managed-$role\"" <<< "$page" || fail "Settings doesn't list the $role engine as managed"
done
grep -q 'managed by the stack file' <<< "$page" || fail "Settings doesn't say that the engines are managed"
! grep -q 'class="row" id="row-' <<< "$page" || fail "Settings lists a data source that nobody typed"
! grep -qF -e "$token" <<< "$page" || fail "Settings shows the token"
status=$(curl -s --max-time 20 -o /dev/null -w '%{http_code}' -H "Origin: $base" \
    -H 'Content-Type: application/json' -b "$jar" "$base/settings/source" \
    -d '{"source":"librenms","inputs":{"address":"http://monitor:8000","token":"x"}}')
[ "$status" = 400 ] || fail "Settings took a source for a managed engine: HTTP $status"

step "a poll with no source entry: both engines answer; the model has the device and its ports"
poll=$(dc exec -T poller patchbay poll) || { echo "$poll"; fail "the poll failed"; }
echo "$poll"
grep -q '^\[ok\]   librenms: 1 devices, [1-9][0-9]* ports' <<< "$poll" \
    || fail "the poll didn't read the device and its ports from LibreNMS"
grep -q '^\[ok\]   oxidized: ' <<< "$poll" || fail "the poll didn't read Oxidized"
! grep -q '^\[fail\]' <<< "$poll" || fail "the poll has a source error"
# the service account may edit devices: the pin writes from the first poll
grep -q '^\[ok\]   pin: 1 LibreNMS devices, 1 pinned now' <<< "$poll" \
    || fail "the poll didn't pin the device: the service account's token may not edit devices"
! grep -q '^\[warn\] pin' <<< "$poll" || fail "the pin step warned"
counts=$(dc exec -T poller python -c "
import sqlite3
c = sqlite3.connect('file:/data/patchbay.db?mode=ro', uri=True)
print(c.execute('select count(*) from devices').fetchone()[0],
      c.execute('select count(*) from interfaces').fetchone()[0])" | tr -d '\r')
read -r devices ports <<< "$counts"
[ "$devices" = 1 ] && [ "$ports" -gt 0 ] || fail "the model has $devices devices and $ports ports"
echo "the model has $devices device and $ports ports"

step "a restart keeps the token; a token that stops working is replaced at the next start"
setup_lines() { dc logs --no-color monitor | grep -c "patchbay-setup: $1" || true; }
before=$(dc exec -T monitor sha256sum /run/patchbay/link/monitor.json | tr -d '\r')
kept=$(setup_lines "the API token works")
checked_again() { [ "$(setup_lines "the API token works")" -gt "$kept" ]; }
dc restart monitor
until_ok 600 "the engine to check its token after a restart" checked_again
[ "$(dc exec -T monitor sha256sum /run/patchbay/link/monitor.json | tr -d '\r')" = "$before" ] \
    || fail "a restart changed the link file"
[ "$(api "$token" /api/v0/system)" = 200 ] || fail "the token stopped working after a restart"
old=$token
lnms api:token-revoke patchbay "${old%%|*}" > /dev/null
[ "$(api "$old" /api/v0/system)" = 401 ] || fail "the engine still takes a revoked token"
dc restart monitor
replaced() { [ "$(link token_id)" != "${old%%|*}" ]; }
until_ok 600 "a new token in the link file" replaced
token=$(link token)
echo "::add-mask::$token"
[ "$(api "$token" /api/v0/system)" = 200 ] || fail "the engine refuses the new token"
# patchbay reads the link file again for each poll: no restart picks up the new token
poll=$(dc exec -T poller patchbay poll) || { echo "$poll"; fail "the poll after the new token failed"; }
grep -q '^\[ok\]   librenms: ' <<< "$poll" || fail "the poll didn't use the new token from the link file"
[ "$(lnms api:token-list patchbay | grep -c '^| [0-9]')" = 1 ] \
    || fail "the service account has more than one token"
step "no token in any log"
logs=$(dc logs --no-color 2>&1)
for t in "$old" "$token"; do
    ! grep -qF "${t#*|}" <<< "$logs" || fail "a container log holds an API token"
    # and the engine's own log files
    if dc exec -T monitor grep -rqF "${t#*|}" /data/logs; then
        fail "the engine's log files hold an API token"
    fi
done

step "everything is still up"
[ "$(code "$base/healthz")" = 200 ] || fail "/healthz isn't 200 after the poll"
for service in monitor monitor-poller monitor-db monitor-cache config-backup patchbay poller; do
    running "$service" || fail "$service isn't running"
done
finish
