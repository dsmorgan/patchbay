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
admin_password="ci-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
echo "::add-mask::$password"
echo "::add-mask::$admin_password"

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

step "the monitoring engine: an admin, an API token, and one simulated SNMP device"
until_ok 300 "the monitoring engine's web service" \
    dc exec -T monitor curl -fsS -o /dev/null http://localhost:8000/login
lnms() { dc exec -T -u librenms monitor lnms "$@"; }
lnms user:add -p "$admin_password" -r admin -e ci@example.net --no-interaction ciadmin > /dev/null
token=$(lnms api:token-create ciadmin --name patchbay-ci | sed -n '/^[0-9][0-9]*|/p' | tr -d '\r')
[ -n "$token" ] || fail "no API token"
echo "::add-mask::$token"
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

step "sources: patchbay saves both engines' addresses"
save() { # save <json>: a Settings request, as the page sends it
    local status
    status=$(curl -s --max-time 20 -o answer -w '%{http_code}' -H "Origin: $base" \
        -H 'Content-Type: application/json' -b "$jar" -d "$1" "$base/settings/source")
    [ "$status" = 200 ] || { cat answer; echo; fail "Settings answered $status"; }
}
save "{\"source\":\"librenms\",\"inputs\":{\"address\":\"http://librenms:8000\",\"token\":\"$token\"}}"
save '{"source":"oxidized","inputs":{"address":"http://oxidized:8888"}}'

step "a poll: both engines answer through their aliases; the model has the device and its ports"
poll=$(dc exec -T poller patchbay poll) || { echo "$poll"; fail "the poll failed"; }
echo "$poll"
grep -q '^\[ok\]   librenms: 1 devices, [1-9][0-9]* ports' <<< "$poll" \
    || fail "the poll didn't read the device and its ports from LibreNMS"
grep -q '^\[ok\]   oxidized: ' <<< "$poll" || fail "the poll didn't read Oxidized"
! grep -q '^\[fail\]' <<< "$poll" || fail "the poll has a source error"
counts=$(dc exec -T poller python -c "
import sqlite3
c = sqlite3.connect('file:/data/patchbay.db?mode=ro', uri=True)
print(c.execute('select count(*) from devices').fetchone()[0],
      c.execute('select count(*) from interfaces').fetchone()[0])" | tr -d '\r')
read -r devices ports <<< "$counts"
[ "$devices" = 1 ] && [ "$ports" -gt 0 ] || fail "the model has $devices devices and $ports ports"
echo "the model has $devices device and $ports ports"

step "everything is still up"
[ "$(code "$base/healthz")" = 200 ] || fail "/healthz isn't 200 after the poll"
for service in monitor monitor-poller monitor-db monitor-cache config-backup patchbay poller; do
    running "$service" || fail "$service isn't running"
done
finish
