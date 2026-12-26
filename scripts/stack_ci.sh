#!/usr/bin/env bash
# Start the stack file as a user would, with the images this checkout built,
# and check it from the setup code to a good poll (#338), the rotation of the
# monitoring engine's token and database password from Ops (#353), the change
# of a device's SNMP community from Settings (#415), and of its credential from
# Edit (#748), the way back from an older
# dbdata restored without its engine-secrets, and an engine-secrets volume
# removed, with and without MYSQL_PASSWORD in .env (#404, #424), the config
# backup engine's device list that patchbay writes (#356), and the device SSH
# host keys that the engine records and checks (#425), with a login's enable
# password (#426) and a device whose model Oxidized hasn't got, and a backup of
# a device that offers only legacy SSH algorithms, with no SSH settings (#448),
# and a simulated Cisco switch on Overview and Topology (#681).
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
set -Eeuo pipefail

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
ios_sim=$COMPOSE_PROJECT_NAME-ios
ssh_sim=$COMPOSE_PROJECT_NAME-ssh
legacy_sim=$COMPOSE_PROJECT_NAME-legacy
legacy_net=$COMPOSE_PROJECT_NAME-legacy

step() { printf '\n== %s\n' "$*"; }
fail() { echo "::error::$*"; exit 1; }
dc() { docker compose "$@"; }

remove() {
    docker rm -fv "$sim" "$ios_sim" "$ssh_sim" "$legacy_sim" > /dev/null 2>&1 || true
    dc down -v --remove-orphans 2>&1 || true
    docker network rm "$legacy_net" > /dev/null 2>&1 || true
}

cleanup() {
    rc=$?
    if [ "$rc" -ne 0 ]; then
        echo "::group::stack state at the failure"
        dc ps -a || true
        dc logs --no-color --tail 150 || true
        docker logs --tail 100 "$legacy_sim" 2>&1 || true
        echo "::endgroup::"
    fi
    remove > /dev/null
    cd / && rm -rf "$scratch"
    exit "$rc"
}
# name any command that fails unchecked (no `|| fail`), before the failure dump (#534);
# -E carries the trap into functions and subshells
trap 'echo "::error::failed at line $LINENO: $BASH_COMMAND" >&2' ERR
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
              docker ps -aq --filter "name=^$sim\$"
              docker ps -aq --filter "name=^$ios_sim\$"
              docker ps -aq --filter "name=^$ssh_sim\$"
              docker ps -aq --filter "name=^$legacy_sim\$"
              docker network ls -q --filter "name=^$legacy_net\$"; } | grep -c . || true)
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
grep -q '^patchbay .*, stack revision 2$' <<< "$logs" || fail "the log doesn't name the stack revision"
setup_code=$(sed -n 's/.*enter the setup code \([A-Z0-9-]*\).*/\1/p' <<< "$logs" | tail -1)
[[ "$setup_code" =~ ^[A-Z0-9]{4}-[A-Z0-9]{4}$ ]] || fail "no setup code in the log"
echo "::add-mask::$setup_code"
# a new install is never open: signed out, the home page goes to /setup (#528)
got=$(curl -s --max-time 20 -o /dev/null -w '%{http_code} %{redirect_url}' "$base/")
[ "$got" = "303 $base/setup" ] || fail "a signed-out GET / gave '$got', not 303 to /setup"
[ "$(code "$base/setup")" = 200 ] || fail "the setup page isn't served"

step "setup: a wrong code is refused, the right one sets the password"
wrong=$(post -d "code=ZZZZ-ZZZZ&password=$password&again=$password" "$base/setup")
case "$wrong" in
    "303 "*"error=code") ;;
    *) fail "a wrong setup code gave: $wrong" ;;
esac
right=$(post -c "$jar" -d "code=$setup_code&password=$password&again=$password" "$base/setup")
# a new install goes on into the setup wizard (#358)
[ "$right" = "303 $base/setup/wizard" ] || fail "the setup code gave: $right"
[ "$(code -b "$jar" "$base/setup/wizard")" = 303 ] || fail "the wizard doesn't open for the browser that set the password"
[ "$(code -b "$jar" "$base/setup/wizard/finish")" = 200 ] || fail "the wizard's last screen isn't served"
[ "$(code "$base/setup/wizard/finish")" = 303 ] || fail "the wizard is served without sign-in"
[ "$(code -b "$jar" "$base/")" = 200 ] || fail "the browser that set the password isn't signed in"
[ "$(code "$base/")" = 303 ] || fail "sign-in isn't required after setup"
[ "$(code "$base/setup")" != 200 ] || fail "the setup page is still served"
# the form again goes home (#724): nobody is signed in by it, and the password stays
second="$jar.second"
post -c "$second" -d "code=$setup_code&password=other-$password&again=other-$password" "$base/setup" > /dev/null
! grep -q patchbay_session "$second" 2> /dev/null || fail "setup ran twice: the second post signed in"
rm -f "$second"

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
# the device is the engine image's own snmpd, so no other image is pulled. Its
# folder is mounted, not the file, so that a HUP reads a new config (#415)
# The device answers the community ci-error-only, but with an error for all but
# its name, so with one for what the engine asks (#754)
mkdir snmp
cat > snmp/snmpd.conf <<'EOF'
agentaddress udp:161
rocommunity cipublic default
rocommunity ci-error-only default .1.3.6.1.2.1.1.5
sysName sim1.example.net
EOF
docker run -d --name "$sim" --network "${COMPOSE_PROJECT_NAME}_default" \
    --network-alias snmp-sim -v "$scratch/snmp:/etc/snmp:ro" \
    --entrypoint snmpd ghcr.io/dsmorgan/patchbay-monitor:ci -f -Lo -C -c /etc/snmp/snmpd.conf > /dev/null
until_ok 60 "the simulated device to answer" \
    dc exec -T monitor snmpget -v2c -c cipublic -t 2 -r 0 snmp-sim 1.3.6.1.2.1.1.5.0

step "Settings adds the simulated device to the engine, with its IP override (#354)"
sim_ip=$(docker inspect --format "{{(index .NetworkSettings.Networks \"${COMPOSE_PROJECT_NAME}_default\").IPAddress}}" "$sim")
[ -n "$sim_ip" ] || fail "the simulated device has no address"
added=$(post -b "$jar" -d "name=ci&version=v2c&community=cipublic" "$base/settings/devices/credential" | cut -d' ' -f1)
[ "$added" = 303 ] || fail "Settings didn't take the SNMP credential: HTTP $added"
answer=$(curl -s --max-time 150 -b "$jar" -H "Origin: $base" -w '\n%{http_code}' \
    -d "name=snmp-sim&address=$sim_ip&snmp=ci" "$base/settings/devices/add")
[ "${answer##*$'\n'}" = 200 ] || { echo "$answer" | sed 's/<[^>]*>//g' | grep -v '^\s*$' | tail -20; fail "Settings didn't add the device"; }
grep -q 'Device added' <<< "$answer" || fail "the page doesn't say that the device was added"
grep -q 'sim1.example.net' <<< "$answer" || fail "the page doesn't show what the engine found"
! grep -qF cipublic <<< "$answer" || fail "the page shows the SNMP community"
for section in devices snmp; do
    ! grep -qF cipublic <<< "$(curl -s --max-time 20 -b "$jar" "$base/settings/$section")" \
        || fail "Settings > $section shows the SNMP community"
done
# the engine has the device, monitored by its address
override=$(dc exec -T poller python -c "
import json, sys, urllib.request as u
r = u.Request(sys.argv[1] + '/api/v0/devices/snmp-sim', headers={'X-Auth-Token': sys.argv[2]})
print(json.load(u.urlopen(r, timeout=10))['devices'][0]['overwrite_ip'])" "$address" "$token" | tr -d '\r')
[ "$override" = "$sim_ip" ] || fail "the engine's IP override is '$override', not the device's address"
lnms device:discover snmp-sim > /dev/null
lnms device:poll snmp-sim > /dev/null

step "the config backup engine starts and stays up"
# with no device list it waits, and waiting is staying up
sleep 5
running config-backup || fail "the config backup engine isn't running"
# the folder that patchbay writes the device list into: the engine's, and
# writable by its group, which patchbay is in, whichever container made it (#356)
modes=$(dc exec -T config-backup stat -c '%a %u %g' /home/oxidized/.config/oxidized | tr -d '\r')
[ "$modes" = "2770 30000 30000" ] || fail "the config backup volume's mode and owner are: $modes"
dc exec -T poller sh -c 'touch /run/patchbay/configs/.ci && rm /run/patchbay/configs/.ci' \
    || fail "the poller can't write the config backup volume as group 30000"
started=$(docker inspect --format '{{.State.StartedAt}}' "$(dc ps -q config-backup)")
# then a device list, the way docs/own-engines.md writes one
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

step "the config backup engine writes its own link file (#408)"
cbfile=/run/patchbay/link-config-backup/config-backup.json
cbmodes=$(dc exec -T config-backup stat -c '%u %g %a' $cbfile | tr -d '\r')
[ "$cbmodes" = "10001 10001 400" ] || fail "the config backup link file's owner and mode are: $cbmodes"
cbdir_modes=$(dc exec -T config-backup stat -c '%u %g %a' /run/patchbay/link-config-backup | tr -d '\r')
[ "$cbdir_modes" = "0 10001 750" ] || fail "the config backup link folder's owner and mode are: $cbdir_modes (#438)"
cbdoc=$(dc exec -T poller python -c "import json; d = json.load(open('$cbfile')); print(d['format'], d['role'], d['engine'], d['address'], sorted(d))" | tr -d '\r')
cbversion=$(dc exec -T poller python -c "import json; print(json.load(open('$cbfile')).get('version', ''))" | tr -d '\r')
# the config backup engine never sees the monitoring token's volume
if dc exec -T config-backup test -e /run/patchbay/link; then
    fail "the config backup engine mounts the link volume"
fi
[ "$(dc exec -T poller ls -A /run/patchbay/link-config-backup | tr -d '\r')" = config-backup.json ] \
    || fail "the config backup link volume holds more than its link file"
if dc exec -T poller sh -c ': > /run/patchbay/link-config-backup/x' 2> /dev/null; then
    fail "patchbay writes the config backup link volume"
fi
[ "$cbdoc" = "1 config-backup oxidized http://config-backup:8888 ['address', 'created', 'engine', 'format', 'role', 'version']" ] \
    || fail "the config backup link file says: $cbdoc"
# the image records the Oxidized version that it was built with (#595)
[[ "$cbversion" =~ ^[0-9]+(\.[0-9]+)+$ ]] || fail "the config backup link file's version is: '$cbversion'"

step "sources: no source entry; Settings lists both engines as managed (#351)"
# patchbay reads the link file itself: nothing is typed, saved, or set
page=$(curl -s --max-time 20 -b "$jar" "$base/settings/sources") || fail "Settings didn't answer"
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
grep -q '^\[ok\]   librenms: 1 devices\?, [1-9][0-9]* ports\?' <<< "$poll" \
    || fail "the poll didn't read the device and its ports from LibreNMS"
grep -q '^\[ok\]   oxidized: ' <<< "$poll" || fail "the poll didn't read Oxidized"
! grep -q '^\[fail\]' <<< "$poll" || fail "the poll has a source error"
# Settings set the IP override when it added the device (#354), to the
# address that DNS gives for its name, so the pin step adopts it
grep -q '^\[ok\]   pin: 1 LibreNMS devices\?, 0 pinned now, 0 to fix' <<< "$poll" \
    || fail "the pin step didn't adopt the IP override that Settings set"
! grep -q '^\[warn\] pin' <<< "$poll" || fail "the pin step warned"
counts=$(dc exec -T poller python -c "
import sqlite3
c = sqlite3.connect('file:/data/patchbay.db?mode=ro', uri=True)
print(c.execute('select count(*) from devices').fetchone()[0],
      c.execute('select count(*) from interfaces').fetchone()[0])" | tr -d '\r')
read -r devices ports <<< "$counts"
[ "$devices" = 1 ] && [ "$ports" -gt 0 ] || fail "the model has $devices devices and $ports ports"
echo "the model has $devices device and $ports ports"

step "a switch of a make that patchbay has no entry for is on Overview and Topology (#681)"
# the simulated device is a plain Linux host: on Overview, apart, and no switch
overview=$(curl -s --max-time 20 -b "$jar" "$base/")
! grep -q 'Nothing to show yet' <<< "$overview" || fail "Overview says that there's nothing to show after a poll that read a device"
grep -q 'Other monitored devices' <<< "$overview" || fail "Overview doesn't list the Linux host"
! grep -q 'class="card switch"' <<< "$overview" || fail "Overview shows a switch before there is one"
# snmpd again, with the description and the object ID of a Cisco Catalyst
mkdir snmp-ios
cat > snmp-ios/snmpd.conf <<'EOF'
agentaddress udp:161
rocommunity cipublic default
sysName iossw1.example.net
sysDescr Cisco IOS Software, C2960X Software (C2960X-UNIVERSALK9-M), Version 15.2(7)E3, RELEASE SOFTWARE (fc3)
sysObjectID .1.3.6.1.4.1.9.1.1208
EOF
docker run -d --name "$ios_sim" --network "${COMPOSE_PROJECT_NAME}_default" \
    --network-alias snmp-ios -v "$scratch/snmp-ios:/etc/snmp:ro" \
    --entrypoint snmpd ghcr.io/dsmorgan/patchbay-monitor:ci -f -Lo -C -c /etc/snmp/snmpd.conf > /dev/null
until_ok 60 "the simulated switch to answer" \
    dc exec -T monitor snmpget -v2c -c cipublic -t 2 -r 0 snmp-ios 1.3.6.1.2.1.1.5.0
ios_ip=$(docker inspect --format "{{(index .NetworkSettings.Networks \"${COMPOSE_PROJECT_NAME}_default\").IPAddress}}" "$ios_sim")
answer=$(curl -s --max-time 150 -b "$jar" -H "Origin: $base" \
    -d "name=snmp-ios&address=$ios_ip&snmp=ci" "$base/settings/devices/add")
grep -q 'Device added' <<< "$answer" \
    || { sed 's/<[^>]*>//g' <<< "$answer" | grep -v '^\s*$' | tail -20; fail "Settings didn't add the simulated switch"; }
lnms device:discover snmp-ios > /dev/null
lnms device:poll snmp-ios > /dev/null
found=$(dc exec -T poller python -c "
import json, sys, urllib.request as u
r = u.Request(sys.argv[1] + '/api/v0/devices/snmp-ios', headers={'X-Auth-Token': sys.argv[2]})
d = json.load(u.urlopen(r, timeout=10))['devices'][0]
print(d['os'], d['type'])" "$address" "$token" | tr -d '\r')
[ "$found" = "ios network" ] || fail "the engine takes the simulated switch for: $found"
poll=$(dc exec -T poller patchbay poll) || { echo "$poll"; fail "the poll with the simulated switch failed"; }
overview=$(curl -s --max-time 20 -b "$jar" "$base/")
grep -q 'class="card switch"' <<< "$overview" && grep -q 'href="/device/iossw1"' <<< "$overview" \
    || fail "Overview doesn't show the simulated switch"
grep -q '"name": "iossw1"' <<< "$(curl -s --max-time 20 -b "$jar" "$base/topology")" \
    || fail "Topology doesn't show the simulated switch"
# the steps below count one device
curl -s --max-time 60 -o /dev/null -b "$jar" -H "Origin: $base" -d "name=snmp-ios&confirmed=yes" "$base/settings/devices/remove"
[ "$(api "$token" /api/v0/devices/snmp-ios)" = 404 ] || fail "Settings didn't remove the simulated switch"
docker rm -fv "$ios_sim" > /dev/null
poll=$(dc exec -T poller patchbay poll) || { echo "$poll"; fail "the poll without the simulated switch failed"; }
! grep -q 'href="/device/iossw1"' <<< "$(curl -s --max-time 20 -b "$jar" "$base/")" \
    || fail "Overview still shows the switch that was removed"

step "the engine loses the device; the next poll adds it again (#354)"
lnms device:remove snmp-sim > /dev/null
poll=$(dc exec -T poller patchbay poll) || { echo "$poll"; fail "the poll after the removal failed"; }
echo "$poll"
grep -q '^\[ok\]   devices: added 1 that the monitoring engine lacked: snmp-sim' <<< "$poll" \
    || fail "the poll didn't add the device again"
lnms device:discover snmp-sim > /dev/null
lnms device:poll snmp-sim > /dev/null

step "a device whose IP override someone cleared: the poll pins it again"
# the pin step's own write (#307): the service account's token may edit devices
dc exec -T monitor sh -c 'MYSQL_PWD=$(cat "$DB_PASSWORD_FILE") mariadb -N -B -h "$DB_HOST" -u "$DB_USER" "$DB_NAME" \
    -e "update devices set overwrite_ip = NULL where hostname = '"'snmp-sim'"'"'
poll=$(dc exec -T poller patchbay poll) || { echo "$poll"; fail "the poll after clearing the override failed"; }
echo "$poll"
grep -q '^\[ok\]   pin: 1 LibreNMS devices\?, 1 pinned now' <<< "$poll" \
    || fail "the poll didn't pin the device: the service account's token may not edit devices"
! grep -q '^\[warn\] pin' <<< "$poll" || fail "the pin step warned"
override=$(dc exec -T poller python -c "
import json, sys, urllib.request as u
r = u.Request(sys.argv[1] + '/api/v0/devices/snmp-sim', headers={'X-Auth-Token': sys.argv[2]})
print(json.load(u.urlopen(r, timeout=10))['devices'][0]['overwrite_ip'])" "$address" "$token" | tr -d '\r')
[ "$override" = "$sim_ip" ] || fail "the pin set the IP override to '$override', not the device's address"

step "Settings changes the simulated device's SNMP community; the engine keeps its graphs (#415)"
# device <key>: one value of the engine's record of the simulated device
device() {
    dc exec -T poller python -c "
import json, sys, urllib.request as u
r = u.Request(sys.argv[1] + '/api/v0/devices/snmp-sim', headers={'X-Auth-Token': sys.argv[2]})
print(json.load(u.urlopen(r, timeout=10))['devices'][0][sys.argv[3]])" "$address" "$token" "$1" | tr -d '\r'
}
rrds() { dc exec -T monitor sh -c 'find /data/rrd/snmp-sim -name "*.rrd" | wc -l' | tr -d '\r '; }
snmp_request() { dc exec -T poller test -e /run/patchbay/requests/monitor-snmp.json; }
change_secret() { # change_secret <community>: the page's answer, then its status
    curl -s --max-time 180 -b "$jar" -H "Origin: $base" -w '\n%{http_code}' \
        -d "name=ci&step=save&community=$1" "$base/settings/devices/credential/rotate"
}
device_id=$(device device_id)
graphs=$(rrds)
[ "$graphs" -gt 0 ] || fail "the engine has no graphs for the device"
echo "the engine has device $device_id with $graphs graph files"
# a community that the device refuses: the engine keeps the old one, and
# Settings shows why
answer=$(change_secret ci-wrong-community)
[ "${answer##*$'\n'}" = 409 ] || { echo "$answer" | sed 's/<[^>]*>//g' | grep -v '^\s*$' | tail -20; fail "a refused community didn't fail"; }
grep -q "kept the old secret of ci" <<< "$answer" || fail "the page doesn't say that the engine kept the old secret"
grep -q "snmp-sim didn.*t answer over SNMP with the new secret" <<< "$answer" \
    || fail "the page doesn't show the engine's reason"
grep -q "snmp-sim didn.*t answer over SNMP" <<< "$(curl -s --max-time 20 -b "$jar" "$base/settings/snmp")" \
    || fail "Settings doesn't show the engine's reason"
! snmp_request || fail "the request, which holds the secret, is still there after the failure"
# a community that the device answers only with an error is refused too (#754)
answer=$(change_secret ci-error-only)
[ "${answer##*$'\n'}" = 409 ] && grep -q "snmp-sim answered over SNMP with the new secret, but only with an error" <<< "$answer" \
    || { echo "$answer" | sed 's/<[^>]*>//g' | grep -v '^\s*$' | tail -20; fail "the engine took a community that the device answers only with an error"; }
lnms device:poll snmp-sim > /dev/null
[ "$(device sysName)" = sim1.example.net ] || fail "the engine doesn't poll the device with the old community"
# the device moves to a new community, with a new name to tell its answers apart
printf 'agentaddress udp:161\nrocommunity cinewcommunity default\nsysName sim2.example.net\n' > snmp/snmpd.conf
docker kill -s HUP "$sim" > /dev/null
until_ok 60 "the simulated device to take the new community" \
    dc exec -T monitor snmpget -v2c -c cinewcommunity -t 2 -r 0 snmp-sim 1.3.6.1.2.1.1.5.0
answer=$(change_secret cinewcommunity)
[ "${answer##*$'\n'}" = 200 ] || { echo "$answer" | sed 's/<[^>]*>//g' | grep -v '^\s*$' | tail -20; fail "Settings didn't change the community"; }
grep -q 'Secret changed' <<< "$answer" || fail "the page doesn't say that the secret changed"
! grep -qF cinewcommunity <<< "$answer" || fail "the page shows the new community"
! snmp_request || fail "the request, which holds the secret, is still there after the change"
# the engine polls with the new community, and the device refuses the old one
lnms device:discover snmp-sim > /dev/null
lnms device:poll snmp-sim > /dev/null
[ "$(device sysName)" = sim2.example.net ] || fail "the engine doesn't poll the device with the new community"
if dc exec -T monitor snmpget -v2c -c cipublic -t 2 -r 0 snmp-sim 1.3.6.1.2.1.1.5.0 > /dev/null 2>&1; then
    fail "the device still answers the old community"
fi
# the same device, with its graphs
[ "$(device device_id)" = "$device_id" ] || fail "the device has another id after the change"
[ "$(rrds)" -ge "$graphs" ] || fail "the device lost graphs in the change"
for text in "$(curl -s --max-time 20 -b "$jar" "$base/settings/snmp")" \
            "$(dc logs --no-color patchbay poller monitor 2>&1)"; do
    ! grep -qF cinewcommunity <<< "$text" || fail "a page or a log holds the new community"
done
if dc exec -T monitor grep -rqF cinewcommunity /data/logs; then
    fail "the engine's own log holds the new community"
fi
changes=$(dc exec -T poller python -c "
import sqlite3
c = sqlite3.connect('file:/data/patchbay.db?mode=ro', uri=True)
print(' '.join(r[0] for r in c.execute(\"select coalesce(new, '') from settings_history where setting = 'snmp_secret'\")))" | tr -d '\r')
grep -q 'rotation requested' <<< "$changes" && grep -q '"rotated"' <<< "$changes" \
    && grep -q 'rotation failed' <<< "$changes" || fail "the history doesn't record the changes: $changes"
! grep -qF cinewcommunity <<< "$changes" || fail "the history holds the new community"
# patchbay saved the new community: the restore step adds the device again
# with it, and the engine checks it with the device's only community
lnms device:remove snmp-sim > /dev/null
poll=$(dc exec -T poller patchbay poll) || { echo "$poll"; fail "the poll after the community change failed"; }
grep -q '^\[ok\]   devices: added 1 that the monitoring engine lacked: snmp-sim' <<< "$poll" \
    || { echo "$poll"; fail "patchbay didn't add the device again with the new community"; }
lnms device:discover snmp-sim > /dev/null
lnms device:poll snmp-sim > /dev/null

step "Edit gives the simulated device another SNMP credential; the engine keeps its graphs (#748)"
sql() { # sql <statement>: from the engine's database
    dc exec -T monitor sh -c 'MYSQL_PWD=$(cat "$DB_PASSWORD_FILE") mariadb -N -B -h "$DB_HOST" -u "$DB_USER" "$DB_NAME" -e "$1"' sh "$1" | tr -d '\r'
}
v3_user='createUser cimonitor SHA ci-auth-password AES ci-privacy-password\nrouser cimonitor priv\n'
v3_get="-v3 -u cimonitor -l authPriv -a SHA -A ci-auth-password -x AES -X ci-privacy-password"
sim_config() { # sim_config <sysName> <snmpget options> <access lines>: the device's new config, once it answers with it
    printf "agentaddress udp:161\n$3sysName $1\n" > snmp/snmpd.conf
    until_ok 60 "the simulated device to answer as $1" sim_answers "$1" "$2"
}
sim_answers() { # a HUP on each try: the first can come before the container sees the new file
    docker kill -s HUP "$sim" > /dev/null
    # shellcheck disable=SC2086
    dc exec -T monitor snmpget $2 -t 2 -r 1 snmp-sim 1.3.6.1.2.1.1.5.0 | grep -qF "$1"
}
edit_device() { # edit_device <had> <credential> [<more fields>]: the page's answer, then its status and address
    curl -s --max-time 180 -b "$jar" -H "Origin: $base" -w '\n%{http_code} %{redirect_url}' \
        -d "device=snmp-sim&seen=$sim_ip&was_snmp=$1&snmp=$2${3:-}" "$base/settings/devices/edit"
}
for form in "name=ci3&version=v3&user=cimonitor&level=authPriv&auth_protocol=SHA&auth_password=ci-auth-password&privacy_protocol=AES&privacy_password=ci-privacy-password" \
            "name=cibad&version=v2c&community=ci-bad-community"; do
    [ "$(post -b "$jar" -d "$form" "$base/settings/devices/credential" | cut -d' ' -f1)" = 303 ] \
        || fail "Settings didn't take another SNMP credential"
done
device_id=$(device device_id)
graphs=$(rrds)
[ "$graphs" -gt 0 ] || fail "the engine has no graphs for the device"
row=$(sql "select secret_id from device_polling_methods where method_type = 'snmp' and device_id = $device_id")
# a second device that shares the engine's row of the credential
sql "insert into devices (hostname, status_reason, disabled) values ('snmp-shares', '', 1);
     insert into device_polling_methods (device_id, method_type, secret_id) select device_id, 'snmp', $row from devices where hostname = 'snmp-shares'"
kept=$(sql "select secret_type, md5(data) from secrets where id = $row")
events=$(sql "select count(*) from eventlog where device_id = $device_id")
# the device doesn't answer to it: nothing changes, not even the note
answer=$(edit_device ci cibad "&was_note=&note=ci-note")
[ "${answer##*$'\n'}" = "409 " ] || { echo "$answer" | sed 's/<[^>]*>//g' | grep -v '^\s*$' | tail -20; fail "a refused credential didn't fail"; }
grep -q "snmp-sim didn.*t answer over SNMP with the credential cibad" <<< "$answer" || fail "the page doesn't show the engine's reason"
grep -q '<option value="cibad" selected>' <<< "$answer" && grep -q 'value="ci-note"' <<< "$answer" || fail "the form didn't keep the picks"
! snmp_request || fail "the request, which holds the secret, is still there after the failure"
[ "$(sql "select secret_id from device_polling_methods where method_type = 'snmp' and device_id = $device_id")" = "$row" ] \
    || fail "the engine changed the device after a refused credential"
! grep -q 'ci-note' <<< "$(curl -s --max-time 20 -b "$jar" "$base/settings/devices")" || fail "patchbay saved the note after a refused credential"
# the device takes SNMPv3 too, and gets it with a note in one save
sim_config simboth.example.net "$v3_get" "rocommunity cinewcommunity default\nrocommunity ci-error-only default .1.3.6.1.2.1.1.5\n$v3_user"
# a secret for two devices: one doesn't answer, the other only with an error, and the
# engine names both (#754). patchbay has only one of them, so this asks the engine's script itself
rotate_script() { # rotate_script <devices> <the new secret>, both as JSON: what the script says
    local nonce=00000000000000000000000000000754
    dc exec -T monitor gosu librenms:librenms php /usr/local/lib/patchbay/rotate-snmp.php "$nonce" \
        <<< '{"format": 1, "rotate": "monitor-snmp", "nonce": "'"$nonce"'", "credential": "ci", "devices": '"$1"', "snmp": '"$2"'}' || true
}
said=$(rotate_script '["snmp-shares", "snmp-sim"]' '{"version": "v2c", "community": "ci-error-only"}')
grep -q '^failed' <<< "$said" && grep -q "snmp-shares didn't answer over SNMP with the new secret. snmp-sim answered over SNMP with the new secret, but only with an error" <<< "$said" \
    || fail "the engine doesn't name both devices: $said"
[ "$(sql "select secret_type, md5(data) from secrets where id = $row")" = "$kept" ] || fail "the engine changed the secret that two devices refused"
# without an IP override, the engine polls the device at its name's address in DNS
sql "update devices set overwrite_ip = null where device_id = $device_id"
grep -q "snmp-sim has no IP override in the engine" <<< "$(edit_device ci ci3)" || fail "the page doesn't say that the device has no IP override"
# the engine polls it elsewhere, here by a name that leads to the same device, which
# would answer: the engine sends nothing to an address that the form didn't show
sql "update devices set overwrite_ip = 'snmp-sim' where device_id = $device_id"
answer=$(edit_device ci ci3 "&was_note=&note=ci-note")
[ "${answer##*$'\n'}" = "409 " ] && grep -q "polls snmp-sim at another address" <<< "$answer" \
    || { echo "$answer" | sed 's/<[^>]*>//g' | grep -v '^\s*$' | tail -20; fail "the engine took a credential for another address"; }
[ "$(sql "select secret_id from device_polling_methods where method_type = 'snmp' and device_id = $device_id")" = "$row" ] \
    || fail "the engine changed a device that it polls at another address"
sql "update devices set overwrite_ip = '$sim_ip' where device_id = $device_id"
answer=$(edit_device ci ci3 "&was_note=&note=ci-note")
case "${answer##*$'\n'}" in
    "303 $base/settings/devices?edit=saved&snmp=changed"*) ;;
    *) echo "$answer" | sed 's/<[^>]*>//g' | grep -v '^\s*$' | tail -20; fail "Edit didn't change the SNMP credential" ;;
esac
! snmp_request || fail "the request, which holds the secret, is still there after the change"
grep -q 'ci-note' <<< "$(curl -s --max-time 20 -b "$jar" "$base/settings/devices")" || fail "patchbay didn't save the note"
# now only SNMPv3, so an answer shows that the engine uses it; only a discovery reads the name
sim_config sim3.example.net "$v3_get" "$v3_user"
lnms device:discover snmp-sim > /dev/null
lnms device:poll snmp-sim > /dev/null
[ "$(device sysName)" = sim3.example.net ] || fail "the engine doesn't poll the device with the new credential"
[ "$(device snmpver)" = v3 ] || fail "the engine doesn't use SNMPv3 for the device"
[ "$(device device_id)" = "$device_id" ] || fail "the device has another id after Edit"
[ "$(rrds)" -ge "$graphs" ] || fail "the device lost graphs with Edit"
[ "$(sql "select count(*) from eventlog where device_id = $device_id")" -ge "$events" ] || fail "the device lost events with Edit"
[ "$(sql "select m.secret_id from device_polling_methods m join devices d using (device_id) where d.hostname = 'snmp-shares'")" = "$row" ] \
    && [ "$(sql "select secret_type, md5(data) from secrets where id = $row")" = "$kept" ] \
    || fail "the device that shares the row changed too"
# SNMPv3 at a lower level than the device wants: it answers with authorizationError (#754)
said=$(rotate_script '["snmp-sim"]' '{"version": "v3", "user": "cimonitor", "level": "authNoPriv", "auth_protocol": "SHA", "auth_password": "ci-auth-password"}')
grep -q '^failed' <<< "$said" && grep -q "snmp-sim answered over SNMP with the new secret, but only with an error" <<< "$said" \
    || fail "the engine took a secret that the device answers with authorizationError: $said"
# and back, while its polling is paused; its own row changes in place
sim_config sim4.example.net "-v2c -c cinewcommunity" "rocommunity cinewcommunity default\n$v3_user"
sql "delete from devices where hostname = 'snmp-shares'"
rows=$(sql "select count(*) from secrets")
curl -s --max-time 60 -o /dev/null -b "$jar" -H "Origin: $base" -d "name=snmp-sim&to=paused" "$base/settings/devices/polling"
answer=$(edit_device ci3 ci "&was_note=ci-note&note=")
[[ "${answer##*$'\n'}" = "303 "*"snmp=changed"* ]] || { echo "$answer" | sed 's/<[^>]*>//g' | grep -v '^\s*$' | tail -20; fail "Edit didn't change the credential of a paused device"; }
paused=$(sql "select disabled from devices where device_id = $device_id")
curl -s --max-time 60 -o /dev/null -b "$jar" -H "Origin: $base" -d "name=snmp-sim&to=on" "$base/settings/devices/polling"
[ "$paused" = 1 ] || fail "the device's polling wasn't paused during the change back"
[ "$(sql "select count(*) from secrets")" = "$rows" ] || fail "Edit left an unused secret in the engine"
lnms device:discover snmp-sim > /dev/null
lnms device:poll snmp-sim > /dev/null
[ "$(device sysName)" = sim4.example.net ] && [ "$(device snmpver)" = v2c ] && [ "$(device device_id)" = "$device_id" ] && [ "$(rrds)" -ge "$graphs" ] \
    || fail "the device isn't as it was after the change back"
for text in "$(curl -s --max-time 20 -b "$jar" "$base/settings/devices")" "$(dc logs --no-color patchbay poller monitor 2>&1)"; do
    ! grep -qE 'ci-auth-password|ci-privacy-password|ci-bad-community|cinewcommunity' <<< "$text" || fail "a page or a log holds an SNMP secret"
done
if dc exec -T monitor grep -rqE 'ci-auth-password|ci-privacy-password|ci-bad-community' /data/logs; then
    fail "the engine's own log holds an SNMP secret"
fi
for name in ci3 cibad; do
    curl -s --max-time 20 -o /dev/null -b "$jar" -H "Origin: $base" -d "name=$name" "$base/settings/devices/credential/remove"
done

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
first=$token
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
step "Ops rotates the API token: the old one works until the poller acknowledges the new one (#353)"
# state <kind> <key>: one value of the engine's state file for a rotation,
# read as patchbay reads it
state() {
    dc exec -T poller python -c "
import json, sys
try: print(json.load(open('/run/patchbay/link/' + sys.argv[1] + '-state.json')).get(sys.argv[2], ''))
except OSError: print('')" "$1" "$2" | tr -d '\r'
}
in_state() { [ "$(state "$1" state)" = "$2" ]; }
rotate() { post -b "$jar" -d "kind=$1" "$base/ops/rotate" | cut -d' ' -f1; }
old=$token
[ "$(rotate monitor-token)" = 303 ] || fail "Ops didn't take the request to rotate the token"
[ "$(dc exec -T poller python -c "import json; d = json.load(open('/run/patchbay/requests/monitor-token.json')); print(d['format'], d['rotate'])" | tr -d '\r')" = "1 monitor-token" ] \
    || fail "the request file isn't format 1"
until_ok 120 "the engine to write a new token" in_state monitor-token waiting
token=$(link token)
echo "::add-mask::$token"
[ "$(link token_id)" != "${old%%|*}" ] || fail "the link file still has the old token"
[ "$(state monitor-token token_id)" = "$(link token_id)" ] || fail "the state file names another token"
[ "$(api "$token" /api/v0/system)" = 200 ] || fail "the engine refuses the new token"
# a few of the engine's looks pass with no acknowledgment
sleep 25
in_state monitor-token waiting || fail "the rotation ended without an acknowledgment"
[ "$(api "$old" /api/v0/system)" = 200 ] || fail "the engine revoked the old token before the acknowledgment"
# patchbay reads the new token from the link file (#351)
poll=$(dc exec -T poller patchbay poll) || { echo "$poll"; fail "the poll with the new token failed"; }
echo "$poll"
# this poll, or the poller's own poll before it, acknowledged the token
acked=$(dc exec -T poller python -c "import json; print(json.load(open('/run/patchbay/requests/monitor-token-ack.json'))['token_id'])" | tr -d '\r')
[ "$acked" = "${token%%|*}" ] || fail "no poll acknowledged the new token (the file names $acked)"
until_ok 120 "the engine to revoke the old token" in_state monitor-token done
[ "$(api "$old" /api/v0/system)" = 401 ] || fail "the old token works after the acknowledgment"
[ "$(api "$token" /api/v0/system)" = 200 ] || fail "the new token stopped working"
[ "$(lnms api:token-list patchbay | grep -c '^| [0-9]')" = 1 ] \
    || fail "the service account has more than one token after the rotation"
ops=$(curl -s --max-time 20 -b "$jar" "$base/ops")
grep -q 'Rotated' <<< "$ops" || fail "Ops doesn't say that the token was rotated"
! grep -qF "${token#*|}" <<< "$ops" || fail "Ops shows the token"

step "a copy of dbdata from before the password rotations, for the restore at the end (#404)"
# the database's image has tar; its server stops first, so the copy is whole
db_image=$(docker inspect --format '{{.Config.Image}}' "$(dc ps -q monitor-db)")
dbdata=${COMPOSE_PROJECT_NAME}_dbdata
kept=$(setup_lines "the API token works")
dc stop monitor-poller monitor monitor-db
docker run --rm -v "$dbdata:/v:ro" -v "$scratch:/b" --entrypoint tar "$db_image" -C /v -cf /b/dbdata-old.tar .
dc up -d --pull never
until_ok 300 "the monitoring database to be healthy again" healthy monitor-db
# the engine serves requests again once its setup has checked the token
until_ok 600 "the engine to check its token after the copy" checked_again

step "Ops rotates the database password; after the restart that Ops names, the engine still polls (#353)"
pw() { dc exec -T monitor cat /run/patchbay/engine/db-password | tr -d '\r'; }
old_pw=$(pw)
echo "::add-mask::$old_pw"
[ "$(rotate monitor-db-password)" = 303 ] || fail "Ops didn't take the request to rotate the password"
until_ok 60 "the engine to see the request" in_state monitor-db-password waiting
grep -qF 'docker compose restart monitor monitor-poller' <<< "$(curl -s --max-time 20 -b "$jar" "$base/ops")" \
    || fail "Ops doesn't name the restart"
[ "$(pw)" = "$old_pw" ] || fail "the password changed before a restart"
dc restart monitor monitor-poller
until_ok 300 "the engine to change its database password" in_state monitor-db-password done
new_pw=$(pw)
echo "::add-mask::$new_pw"
[ -n "$new_pw" ] && [ "$new_pw" != "$old_pw" ] || fail "the password file didn't change"
# db <service> <password>: whether the password signs in to the engine's
# database from the service; the password goes in on stdin
db() {
    printf '%s' "$2" | dc exec -T "$1" sh -c 'MYSQL_PWD=$(cat) mariadb -N -B -h monitor-db -u librenms librenms -e "select 1"' > /dev/null 2>&1
}
if db monitor "$old_pw"; then fail "the old database password still works"; fi
db monitor-poller "$(dc exec -T monitor-poller cat /run/patchbay/engine/db-password | tr -d '\r')" \
    || fail "the dispatcher's container doesn't sign in with the password file"
# both containers' health checks run `lnms health:check`, with the password
# that upstream's scripts read at the restart
until_ok 300 "the engine to be healthy after the restart" healthy monitor
until_ok 300 "the dispatcher to be healthy after the restart" healthy monitor-poller
# the dispatcher itself polls the device, after the restart, with the new
# password (every five minutes)
started_at=$(docker inspect --format '{{.State.StartedAt}}' "$(dc ps -q monitor-poller)")
dispatcher_polled() { dc logs --no-color --since "$started_at" monitor-poller | grep -qE 'Completed poller run for [0-9]+ in'; }
until_ok 420 "the dispatcher to poll the device after the restart" dispatcher_polled
dc exec -T -u librenms monitor-poller lnms device:poll snmp-sim > /dev/null \
    || fail "the dispatcher's container can't poll the device"
api_ok() { [ "$(api "$token" /api/v0/system)" = 200 ]; }
until_ok 300 "the engine's API after the restart" api_ok
poll=$(dc exec -T poller patchbay poll) || { echo "$poll"; fail "the poll after the password change failed"; }
grep -q '^\[ok\]   librenms: 1 devices\?' <<< "$poll" || { echo "$poll"; fail "patchbay didn't poll the engine after the password change"; }
running monitor-poller || fail "the dispatcher's container restarted itself after the planned restart"

step "a start of the engine alone changes the password: the dispatcher's container restarts itself (#353)"
second_pw_before=$(pw)
[ "$(rotate monitor-db-password)" = 303 ] || fail "Ops didn't take the second request"
until_ok 60 "the engine to see the second request" in_state monitor-db-password waiting
dc restart monitor
until_ok 300 "the engine to change its database password again" in_state monitor-db-password done
third_pw=$(pw)
echo "::add-mask::$third_pw"
[ "$third_pw" != "$second_pw_before" ] || fail "the password file didn't change"
restarted_by_policy() {
    [ "$(docker inspect --format '{{.RestartCount}}' "$(dc ps -q monitor-poller)")" -ge 1 ]
}
until_ok 120 "the dispatcher's container to restart itself" restarted_by_policy
grep -q 'patchbay-setup: the monitoring database.s password changed: restarting this container' \
    <<< "$(dc logs --no-color monitor-poller)" || fail "the dispatcher's container doesn't say why it restarted"
until_ok 300 "the engine to be healthy after its own restart" healthy monitor
until_ok 300 "the dispatcher to be healthy after it restarted itself" healthy monitor-poller
dc exec -T -u librenms monitor-poller lnms device:poll snmp-sim > /dev/null \
    || fail "the dispatcher's container can't poll the device after it restarted itself"
until_ok 300 "the engine's API after its own restart" api_ok

step "config backup logins: patchbay leaves a hand-written config alone (#356)"
login_pw="ci-login-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
echo "::add-mask::$login_pw"
enable_pw="ci-enable-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
echo "::add-mask::$enable_pw"
# the device that the config backup engine backs up: an SSH server in the
# monitoring engine's image (Alpine), with the login's user and password.
# Its shell isn't a switch's, so Oxidized signs in and then fails at the
# prompt: what counts here is the host key, and whether the login reached it
docker run -d --name "$ssh_sim" --network "${COMPOSE_PROJECT_NAME}_default" \
    -e "CI_LOGIN=$login_pw" --entrypoint sh ghcr.io/dsmorgan/patchbay-monitor:ci -c \
    'apk add --no-cache openssh-server > /dev/null && ssh-keygen -A > /dev/null &&
     adduser -D backup && printf "backup:%s\n" "$CI_LOGIN" | chpasswd > /dev/null 2>&1 &&
     exec /usr/sbin/sshd -D -e' > /dev/null
ssh_ready() { docker logs "$ssh_sim" 2>&1 | grep -q 'Server listening'; }
until_ok 120 "the simulated SSH device to listen" ssh_ready
ssh_ip=$(docker inspect --format "{{(index .NetworkSettings.Networks \"${COMPOSE_PROJECT_NAME}_default\").IPAddress}}" "$ssh_sim")
[ -n "$ssh_ip" ] || fail "the simulated SSH device has no address"
# sim_prints: the SHA-256 fingerprints of the device's host keys, as it has them
sim_prints() { docker exec "$ssh_sim" sh -c 'for f in /etc/ssh/ssh_host_*_key.pub; do ssh-keygen -lf "$f"; done' | awk '{print $2}'; }
accepted() { docker logs "$ssh_sim" 2>&1 | grep -c 'Accepted password for backup' || true; }
cbdir=/home/oxidized/.config/oxidized
sums() { dc exec -T config-backup sh -c "cat $cbdir/config $cbdir/router.db 2>/dev/null | cksum" | tr -d '\r'; }
hand=$(sums)
# a device and a login, through the settings file: the password comes from
# the variable that the file names
settings_import() { # settings_import <extra TOML>
    dc exec -T -e "CI_LOGIN_PASSWORD=$login_pw" -e "CI_ENABLE_SECRET=$enable_pw" \
        -e "CI_LEGACY_PASSWORD=${legacy_pw:-unset}" poller sh -c \
        'patchbay settings export > /tmp/ci.toml && cat >> /tmp/ci.toml && patchbay settings import /tmp/ci.toml && rm /tmp/ci.toml'
}
sed "s/SSH_IP/$ssh_ip/" <<'EOF_TOML' | settings_import > /dev/null || fail "the settings import of a login failed"
[[devices]]
name = "sim2"
address = "SSH_IP"

[[devices]]
name = "sim3"
address = "192.0.2.3"

[[logins]]
name = "ci"
user = "backup"
password_env = "CI_LOGIN_PASSWORD"
enable_env = "CI_ENABLE_SECRET"

[[device_logins]]
device = "sim2"
login = "ci"
model = "ios"

# a typo for a model (#425)
[[device_logins]]
device = "sim3"
login = "ci"
model = "iso"
EOF_TOML

step "a hand-written config that the engine's group can't read: patchbay names it, and the engine's start gives the group read (#480)"
# as the files' owner: the container has no CAP_FOWNER, so root can't
dc exec -T -u oxidized config-backup sh -c "chmod 0700 $cbdir/config && chmod 0600 $cbdir/router.db" \
    || fail "couldn't take the group's read away from the hand-written files"
poll=$(dc exec -T poller patchbay poll 2>&1) || { echo "$poll"; fail "the poll with an unreadable config failed"; }
grep -q "^\[warn\] config backup engine: patchbay can't read the config backup engine's config at /run/patchbay/configs/config: .*(mode 700).*\`chmod g+r config\`" <<< "$poll" \
    || { echo "$poll"; fail "patchbay didn't name the unreadable config and its fix"; }
! grep -q '^\[warn\] config backup engine: .*Download the stack file' <<< "$poll" \
    || { echo "$poll"; fail "patchbay gave the stack file's advice for an unreadable config"; }
[ "$(sums)" = "$hand" ] || fail "patchbay changed a hand-written config or device list"
dc restart config-backup > /dev/null
gave() { grep -q "gave the engine's group read on $cbdir/router.db (mode 0600, now 0640)" <<< "$(dc logs --no-color config-backup 2>&1)"; }
until_ok 60 "the engine's start to give its group read on the device list" gave
grep -q "gave the engine's group read on $cbdir/config (mode 0700, now 0740)" <<< "$(dc logs --no-color config-backup 2>&1)" \
    || fail "the engine's start didn't give its group read on the config"
for f in config:740 router.db:640; do
    modes=$(dc exec -T config-backup stat -c '%a %U %G' "$cbdir/${f%%:*}" | tr -d '\r')
    [ "$modes" = "${f#*:} oxidized oxidized" ] || fail "the engine's ${f%%:*} has mode and owner: $modes"
done
! grep -qF "$login_pw" <<< "$(dc logs --no-color config-backup 2>&1)" || fail "the engine's log has the login's password"
until_ok 120 "Oxidized to serve its API after the restart" \
    dc exec -T poller python -c "import urllib.request as u; u.urlopen('http://oxidized:8888/nodes.json', timeout=5)"
[ "$(sums)" = "$hand" ] || fail "the engine's start changed a hand-written config or device list"

poll=$(dc exec -T poller patchbay poll 2>&1) || { echo "$poll"; fail "the poll with a login failed"; }
grep -q "^\[warn\] config backup engine: The config backup engine's config and router.db are not patchbay's" <<< "$poll" \
    || { echo "$poll"; fail "patchbay didn't say that it leaves the hand-written files alone"; }
[ "$(sums)" = "$hand" ] || fail "patchbay changed a hand-written config or device list"

step "config backup logins: patchbay writes the list, and the engine picks it up by itself (#356)"
# (a rename within the volume: across filesystems, mv can't keep the owner)
dc exec -T config-backup sh -c "mkdir -p $cbdir/hand && mv $cbdir/config $cbdir/router.db $cbdir/hand/" \
    || fail "the hand-written files didn't move"
cb_started=$(docker inspect --format '{{.State.StartedAt}}' "$(dc ps -q config-backup)")
# with the hand-written list gone, the engine stops Oxidized until patchbay's
# list is there, so this poll may find Oxidized down: that source alone may fail
poll=$(dc exec -T poller patchbay poll 2>&1) || true
! grep -v '^\[fail\] oxidized: ' <<< "$poll" | grep -q '^\[fail\]' \
    || { echo "$poll"; fail "the poll that writes the list has a source error"; }
grep -q '^\[ok\]   config backup engine: wrote its device list (2 devices)' <<< "$poll" \
    || { echo "$poll"; fail "patchbay didn't write the engine's device list"; }
for f in config router.db; do
    modes=$(dc exec -T config-backup stat -c '%a %g' "$cbdir/$f" | tr -d '\r')
    [ "$modes" = "440 30000" ] || fail "the engine's $f has mode and group: $modes"
done
dc exec -T config-backup grep -qF "$login_pw" "$cbdir/router.db" || fail "the list lacks the login"
! dc exec -T config-backup grep -qF "$login_pw" "$cbdir/config" || fail "the config holds the password"
# the enable password (#426): in the device list, as its sixth field, and
# nowhere else
[ "$(dc exec -T config-backup awk -F '\t' '$1 == "sim2" { print $6 }' "$cbdir/router.db" | tr -d '\r')" = "$enable_pw" ] \
    || fail "the device list lacks the enable password"
! dc exec -T config-backup grep -qF "$enable_pw" "$cbdir/config" || fail "the config holds the enable password"

step "the engine records the device's SSH host key, and Oxidized signs in with it (#425)"
recorded() { dc exec -T config-backup grep -q "^$ssh_ip " "$cbdir/hostkeys/known_hosts"; }
until_ok 120 "the engine to record the device's host key" recorded
# the key that the engine recorded is one that the device has
recorded_print() { dc exec -T config-backup ssh-keygen -lf "$cbdir/hostkeys/known_hosts" | awk -v ip="$ssh_ip" '$3 == ip {print $2}' | head -n 1 | tr -d '\r'; }
first_print=$(recorded_print)
grep -qxF "$first_print" <<< "$(sim_prints)" || fail "the recorded key ($first_print) isn't the device's"
for f in known_hosts state.json router.db; do
    echo "hostkeys/$f: $(dc exec -T config-backup stat -c '%a %U' "$cbdir/hostkeys/$f" | tr -d '\r')"
done
[ "$(dc exec -T config-backup stat -c '%a %U' "$cbdir/hostkeys/router.db" | tr -d '\r')" = "400 oxidized" ] \
    || fail "the engine's copy of the list, which holds the logins, isn't the engine user's alone"
signed_in() { [ "$(accepted)" -gt 0 ]; }
until_ok 180 "Oxidized to sign in to the device with the recorded key" signed_in
# patchbay's config has no web listener (#357): the engine's hook records the run
run_recorded() { dc exec -T config-backup test -s "$cbdir/status/sim2"; }
until_ok 300 "the engine's hook to record the device's run" run_recorded

step "a check of the engine's folder ends within its time limit, without the KILL capability (#425)"
# the shell gate and the watcher read the engine's folder as its user, under
# a limit that runs as that user too: a FIFO swapped in for a file blocks a
# check for 10 seconds at most. A limit that ran as root couldn't signal the
# engine user's read, and it would block for good
took=$(timeout 60 docker compose exec -T config-backup sh -c 'rm -f /tmp/ci-fifo && mkfifo -m 644 /tmp/ci-fifo &&
    . /usr/local/lib/patchbay/devices.sh && s=$(date +%s) && { as_engine cat /tmp/ci-fifo; echo "$? $(( $(date +%s) - s ))"; }
    rm -f /tmp/ci-fifo' | tr -d '\r') || true
case "$took" in
    "124 1"[0-3]|"137 1"[0-3]) echo "a check blocked on a FIFO ended (status, seconds): $took" ;;
    *) fail "a check blocked on a FIFO didn't end within its limit: ${took:-no answer in 60s}" ;;
esac

step "a device whose model Oxidized hasn't got stays out of its list, and its login out of every log (#425)"
# sim3's model is a typo, iso. For a model that it hasn't got, Oxidized logs
# the whole node, password and enable password included (lib/oxidized/nodes.rb,
# `rescue ModelNotFound`), so the engine keeps the device out of Oxidized's
# list. A host key recorded for it by hand, as the engine's user, as if it had
# answered, so that only its model keeps it out
odd_key() {
    dc exec -T -u oxidized config-backup sh -c "
        grep -q '^192.0.2.3 ' $cbdir/hostkeys/known_hosts && exit 0
        rm -f /tmp/ci-odd /tmp/ci-odd.pub && ssh-keygen -q -t ed25519 -N '' -f /tmp/ci-odd &&
            awk '{print \"192.0.2.3\", \$1, \$2}' /tmp/ci-odd.pub >> $cbdir/hostkeys/known_hosts
        exit 1"
}
until_ok 60 "a host key recorded for the device with a typo for a model" odd_key
odd_state() { dc exec -T config-backup grep -q '"state": "unknown_model"' "$cbdir/hostkeys/state.json"; }
until_ok 60 "the engine to leave out the device with a typo for a model" odd_state
[ "$(dc exec -T config-backup awk -F '\t' '$1 == "sim3" { print $3 }' "$cbdir/router.db" | tr -d '\r')" = iso ] \
    || fail "patchbay's list lacks the device with a typo for a model"
# grep -c prints 0 for a file without the line, and nothing for a missing one
[ "$(dc exec -T -u oxidized config-backup grep -c '^sim3' "$cbdir/hostkeys/router.db" | tr -d '\r')" = 0 ] \
    || fail "the device with a typo for a model is in Oxidized's list, or the list is missing"
# Oxidized loads its list at its start: restart it, and wait until it has
loads() { dc logs --no-color config-backup 2>&1 | grep -c 'Oxidized::Nodes -- Loaded' || true; }
loaded=$(loads)
dc exec -T config-backup sh -c 'chpst -u oxidized:oxidized kill -TERM "$(cat /etc/service/oxidized/supervise/pid)"' \
    || fail "Oxidized didn't restart"
loaded_again() { [ "$(loads)" -gt "$loaded" ]; }
until_ok 120 "Oxidized to load its list again" loaded_again
cblogs=$(dc logs --no-color config-backup 2>&1; dc exec -T config-backup sh -c "cat $cbdir/logs/* 2> /dev/null" || true)
for secret in "$login_pw" "$enable_pw"; do
    ! grep -qF "$secret" <<< "$cblogs" || fail "the config backup engine's log holds a login's secret"
done
! grep -q 'ModelNotFound' <<< "$cblogs" || fail "Oxidized was given a model that it hasn't got"
grep -q "left sim3 out of Oxidized's list: Oxidized has no model iso" <<< "$cblogs" \
    || fail "the engine's log doesn't say why it left the device out"
poll=$(dc exec -T poller patchbay poll 2>&1) || true
grep -q "^\[warn\] config backup engine: sim3: the engine's Oxidized has no model iso" <<< "$poll" \
    || { echo "$poll"; fail "the poll doesn't say that the engine has no such model"; }
grep -q 'Oxidized has no model iso' <<< "$(curl -s --max-time 20 -b "$jar" "$base/settings/logins")" \
    || fail "Settings doesn't say that the engine has no such model"
page=$(curl -s --max-time 20 -b "$jar" "$base/settings/logins") || fail "Settings didn't answer"
grep -qF "$first_print" <<< "$page" || fail "Settings doesn't show the recorded fingerprint"
grep -q 'Forget key' <<< "$page" || fail "Settings doesn't offer to forget the key"
for secret in "$login_pw" "$enable_pw"; do
    ! grep -qF "$secret" <<< "$page" || fail "Settings shows a login's secret"
done
# nor does anything else that patchbay serves (#426)
for path in /configs /configs/sim2 /ops /healthz /settings /settings/file /settings/devices; do
    ! curl -s --max-time 20 -b "$jar" "$base$path" | grep -qF "$enable_pw" \
        || fail "$path shows the login's enable password"
done
! dc exec -T poller patchbay settings export | grep -qF "$enable_pw" \
    || fail "the settings export holds the login's enable password"

step "a model file in the engine's folder that Oxidized's loader doesn't take keeps its device out too (#425)"
# Oxidized's loader takes model/iso.rb only with a class named iso, in any
# case. Without one, it falls back to its own models, finds none, and logs
# the node, logins included, as for a model it hasn't got
local_model() { # local_model <class>: model/iso.rb, as the engine's user
    dc exec -T -u oxidized config-backup sh -c "mkdir -p $cbdir/model &&
        printf 'class %s < Oxidized::Model\nend\n' '$1' > $cbdir/model/.iso.rb && mv -f $cbdir/model/.iso.rb $cbdir/model/iso.rb"
}
keyed_has() { # keyed_has <name> <count>: lines for it in Oxidized's list
    [ "$(dc exec -T -u oxidized config-backup grep -c "^$1	" "$cbdir/hostkeys/router.db" | tr -d '\r')" = "$2" ]
}
asked_loader() { dc logs --no-color config-backup 2>&1 | grep -q "left sim3 out of Oxidized's list: Oxidized's loader doesn't take model/iso.rb"; }
restart_oxidized() {
    loaded=$(loads)
    dc exec -T config-backup sh -c 'chpst -u oxidized:oxidized kill -TERM "$(cat /etc/service/oxidized/supervise/pid)"' \
        || fail "Oxidized didn't restart"
    until_ok 120 "Oxidized to load its list again" loaded_again
}
no_login_in_logs() {
    cblogs=$(dc logs --no-color config-backup 2>&1; dc exec -T config-backup sh -c "cat $cbdir/logs/* 2> /dev/null" || true)
    for secret in "$login_pw" "$enable_pw"; do
        ! grep -qF "$secret" <<< "$cblogs" || fail "the config backup engine's log holds a login's secret ($1)"
    done
    ! grep -q 'ModelNotFound' <<< "$cblogs" || fail "Oxidized was given a model that it hasn't got ($1)"
}
local_model IsoModel || fail "couldn't write a model file in the engine's folder"
until_ok 60 "the engine to ask Oxidized's loader about model/iso.rb" asked_loader
keyed_has sim3 0 || fail "the device whose model file the loader doesn't take is in Oxidized's list"
restart_oxidized
no_login_in_logs "a model file without its class"
# with its class, the loader takes it: the device joins Oxidized's list, and
# Oxidized loads it without a word about it
local_model Iso || fail "couldn't write a model file in the engine's folder"
until_ok 60 "the device with the engine's own model in Oxidized's list" keyed_has sim3 1
restart_oxidized
no_login_in_logs "a model file of the engine's own"
dc exec -T -u oxidized config-backup rm -f "$cbdir/model/iso.rb" || fail "couldn't remove the model file"
until_ok 60 "the device to leave Oxidized's list again" keyed_has sim3 0

step "a changed host key: the engine refuses it and sends no login (#425)"
docker exec "$ssh_sim" sh -c 'for t in ed25519 ecdsa rsa; do printf "y\n" | ssh-keygen -q -t $t -N "" -f /etc/ssh/ssh_host_${t}_key > /dev/null; done; kill -HUP 1' \
    || fail "the simulated device's host keys didn't change"
! grep -qxF "$first_print" <<< "$(sim_prints)" || fail "the simulated device still has its first key"
before=$(accepted)
# Oxidized tries each device at its start: restart it, as the watcher does
dc exec -T config-backup sh -c 'chpst -u oxidized:oxidized kill -TERM "$(cat /etc/service/oxidized/supervise/pid)"' \
    || fail "Oxidized didn't restart"
refused() { dc exec -T config-backup grep -q 'Net::SSH::HostKeyMismatch' "$cbdir/status/sim2"; }
until_ok 240 "Oxidized to refuse the changed key" refused
[ "$(accepted)" = "$before" ] || fail "the login reached the device that presented another key"
poll=$(dc exec -T poller patchbay poll 2>&1) || true
grep -q '^\[warn\] config backup engine: sim2: its SSH host key changed' <<< "$poll" \
    || { echo "$poll"; fail "the poll doesn't say that the device's key changed"; }
grep -q 'its SSH host key changed' <<< "$(curl -s --max-time 20 -b "$jar" "$base/settings/logins")" \
    || fail "Settings doesn't say that the device's key changed"
[ "$(recorded_print)" = "$first_print" ] || fail "the engine replaced the recorded key by itself"

step "Forget key on Settings: the engine records the new key, and Oxidized signs in again (#425)"
forget_requests() { dc exec -T poller sh -c 'ls /run/patchbay/requests-config-backup/ | grep -c "^host-key-forget-" || true' | tr -d '\r'; }
# it takes a signed-in session: sign-in refuses the request (401), and the
# route itself checks the session too (403)
case "$(post -d "device=sim2" "$base/settings/logins/host-key/forget" | cut -d' ' -f1)" in
    401|403) ;;
    *) fail "Settings forgot a key without a signed-in session" ;;
esac
[ "$(forget_requests)" = 0 ] || fail "a request to forget a key without a signed-in session"
# Forget key confirms the fingerprint that the page shows with the warning,
# the key that Oxidized refused (#460): without it, the route refuses
[ "$(post -b "$jar" -d "device=sim2" "$base/settings/logins/host-key/forget" | cut -d' ' -f1)" = 409 ] \
    || fail "Settings forgot the key without the fingerprint that it showed"
[ "$(forget_requests)" = 0 ] || fail "a request to forget a key without the fingerprint shown"
shown=$(curl -s --max-time 20 -b "$jar" "$base/settings/logins" \
        | grep -o 'name="fingerprint" value="SHA256:[A-Za-z0-9+/]\{43\}"' | head -n 1 | cut -d'"' -f4)
grep -qxF "$shown" <<< "$(sim_prints)" || fail "Settings shows no fingerprint of the device's new keys ($shown)"
[ "$(post -b "$jar" -d "device=sim2" --data-urlencode "fingerprint=$shown" \
      "$base/settings/logins/host-key/forget" | cut -d' ' -f1)" = 303 ] \
    || fail "Settings didn't forget the key"
[ "$(forget_requests)" = 1 ] || fail "Settings wrote no request to forget the key"
request=$(dc exec -T poller sh -c 'cat /run/patchbay/requests-config-backup/host-key-forget-*.json')
grep -qF "$first_print" <<< "$request" || fail "the request doesn't name the key it forgets"
grep -qF "\"expect\": \"$shown\"" <<< "$request" || fail "the request doesn't name the key to record"
for secret in "$login_pw" "$enable_pw"; do
    ! grep -qF "$secret" <<< "$request" || fail "the request holds a login's secret"
done
new_print() { p=$(recorded_print); [ -n "$p" ] && [ "$p" != "$first_print" ]; }
until_ok 180 "the engine to record the device's new key" new_print
grep -qxF "$(recorded_print)" <<< "$(sim_prints)" || fail "the new recorded key isn't the device's"
[ "$(recorded_print)" = "$shown" ] || fail "the engine recorded another key than the one confirmed"
grep -q 'forgot the SSH host key of sim2' <<< "$(dc logs --no-color config-backup)" \
    || fail "the engine's log doesn't say that it forgot the key"
# (counted before the change of keys, above: Oxidized may have signed in by now)
signed_in_again() { [ "$(accepted)" -gt "$before" ]; }
until_ok 240 "Oxidized to sign in to the device with its new key" signed_in_again
grep -qF "sim2 at $ssh_ip: forgotten" <<< "$(curl -s --max-time 20 -b "$jar" "$base/settings/file")" \
    || fail "the history doesn't record the forgotten key"
[ "$(dc exec -T config-backup cut -f1,2 "$cbdir/status/sim2" | tr -d '\r')" = "$(printf '1\tsim2')" ] \
    || fail "the hook's record of the run says: $(dc exec -T config-backup cat "$cbdir/status/sim2")"
[ "$(docker inspect --format '{{.State.StartedAt}}' "$(dc ps -q config-backup)")" = "$cb_started" ] \
    || fail "the config backup engine's container restarted"
! dc exec -T config-backup grep -rqF "$login_pw" /home/oxidized/.config/oxidized/logs 2> /dev/null \
    || fail "the engine's log holds the login's password"

step "a device that offers only legacy SSH algorithms: the engine backs it up with no SSH settings (#448)"
# (a login of its own, legacy, without an enable password: with one,
# linuxgeneric runs su, which root's locked password fails, and times out.
# The step removes the login at its end, so a later step's removal of the
# login ci empties the list; the network that the engine joins here lasts as
# long as its container, which no later step recreates)
# legacy-sw.example.net at 192.0.2.20, on a network of its own that the
# config backup engine joins: an SSH server that offers only the key exchange
# diffie-hellman-group1-sha1, the cipher aes256-cbc, and an ssh-rsa host key,
# in the monitoring engine's image (Alpine), as the device above. Its login
# shell is bash, which Oxidized's linuxgeneric model backs up: busybox's sh
# asks the terminal for its cursor position after the prompt, so the prompt
# that Oxidized waits for doesn't end the line, and the backup times out
# (a /28, so that the engine gets no route to the other 192.0.2.x addresses
# that this script uses as ones where nothing answers)
docker network create --subnet 192.0.2.16/28 "$legacy_net" > /dev/null || fail "the legacy device's network failed"
docker run -d --name "$legacy_sim" --network "$legacy_net" --ip 192.0.2.20 --hostname legacy-sw \
    -e "CI_LOGIN=$login_pw" --entrypoint sh ghcr.io/dsmorgan/patchbay-monitor:ci -c \
    'apk add --no-cache openssh-server bash > /dev/null && ssh-keygen -q -t rsa -b 3072 -N "" -f /etc/ssh/ssh_host_rsa_key &&
     adduser -D -s /bin/bash backup && printf "backup:%s\n" "$CI_LOGIN" | chpasswd > /dev/null 2>&1 &&
     set -- -o HostKey=/etc/ssh/ssh_host_rsa_key -o KexAlgorithms=diffie-hellman-group1-sha1 \
            -o Ciphers=aes256-cbc -o HostKeyAlgorithms=ssh-rsa -o LogLevel=DEBUG1 &&
     /usr/sbin/sshd -T "$@" | tr A-Z a-z | grep -E "^(kexalgorithms|ciphers|hostkeyalgorithms) " &&
     exec /usr/sbin/sshd -D -e "$@"' > /dev/null
legacy_ready() { grep -q 'Server listening' <<< "$(docker logs "$legacy_sim" 2>&1)"; }
until_ok 120 "the legacy SSH device to listen" legacy_ready
offers=$(docker logs "$legacy_sim" 2>&1 | grep -E '^(kexalgorithms|ciphers|hostkeyalgorithms) ' | sort)
[ "$offers" = "$(printf 'ciphers aes256-cbc\nhostkeyalgorithms ssh-rsa\nkexalgorithms diffie-hellman-group1-sha1')" ] \
    || fail "the legacy device offers more than the legacy algorithms: $offers"
docker network connect "$legacy_net" "$(dc ps -q config-backup)" || fail "the config backup engine didn't join the legacy device's network"
# Oxidized's SSH library with only its default algorithms can't reach it;
# Oxidized itself adds every algorithm that the library supports
modern=$(dc exec -T -u oxidized config-backup ruby -rnet/ssh -rlogger -e '
    begin
      Net::SSH::Transport::Session.new("192.0.2.20", timeout: 10, verify_host_key: :never, logger: Logger.new(File::NULL)).close
      puts "reached"
    rescue Net::SSH::Exception => e
      puts "refused: #{e.message[/could not settle on \w+ algorithm/]}"
    end' 2>&1 | tr -d '\r')
[ "$modern" = "refused: could not settle on kex algorithm" ] \
    || fail "a client with only modern algorithms didn't fail on the key exchange: $modern"
# first with a wrong password (#682): the next step corrects it
legacy_pw="ci-wrong-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
echo "::add-mask::$legacy_pw"
sed "s/LEGACY_IP/192.0.2.20/" <<'EOF_TOML' | settings_import > /dev/null || fail "the settings import of the legacy device failed"
[[devices]]
name = "legacy-sw.example.net"
address = "LEGACY_IP"

[[logins]]
name = "legacy"
user = "backup"
password_env = "CI_LEGACY_PASSWORD"

[[device_logins]]
device = "legacy-sw.example.net"
login = "legacy"
model = "linuxgeneric"
EOF_TOML
# the poll writes the config and the list (or the poller's own poll did)
poll=$(dc exec -T poller patchbay poll 2>&1) || true     # another source's trouble is checked elsewhere
# the engine's config names no SSH algorithm, for any model
! dc exec -T config-backup grep -qE '^models:|ssh_(kex|encryption|hmac|host_key)' "$cbdir/config" \
    || fail "the engine's config has SSH settings"
dc exec -T config-backup grep -q '^legacy-sw\.example\.net	192\.0\.2\.20	linuxgeneric	backup	' "$cbdir/router.db" \
    || { echo "$poll"; fail "patchbay's list lacks the legacy device"; }
legacy_key() { dc exec -T config-backup grep -q '^192.0.2.20 ssh-rsa ' "$cbdir/hostkeys/known_hosts"; }
until_ok 180 "the engine to record the legacy device's ssh-rsa host key" legacy_key
legacy_print=$(dc exec -T config-backup ssh-keygen -lf "$cbdir/hostkeys/known_hosts" | awk '$3 == "192.0.2.20" {print $2}' | head -n 1 | tr -d '\r')
[ "$legacy_print" = "$(docker exec "$legacy_sim" ssh-keygen -lf /etc/ssh/ssh_host_rsa_key.pub | awk '{print $2}')" ] \
    || fail "the recorded key ($legacy_print) isn't the legacy device's"

step "a refused config backup login: each page says so, and the engine tries the corrected one at once (#682)"
legacy_status() { dc exec -T config-backup cat "$cbdir/status/legacy-sw.example.net" 2> /dev/null | tr -d '\r'; }
legacy_refused() { grep -q 'Net::SSH::AuthenticationFailed' <<< "$(legacy_status)"; }
until_ok 180 "the engine to record the refused login" legacy_refused
refusals() { docker logs "$legacy_sim" 2>&1 | grep -c 'Failed password for backup' || true; }
sleep 10        # Oxidized's own three more tries came within seconds
[ "$(refusals)" = 1 ] || fail "the engine sent the refused login $(refusals) times"
for path in /configs /settings/devices /ops/stack-health; do
    page=$(curl -s --max-time 30 -b "$jar" "$base$path") || fail "$path didn't answer"
    grep -q 'The device refused the login legacy' <<< "$page" || fail "$path doesn't say that the device refused the login"
    grep -q 'Fix the login legacy</a>' <<< "$page" || fail "$path has no link to the login to fix"
    ! grep -qF "$legacy_pw" <<< "$page" || fail "$path shows the login's password"
done
poll=$(dc exec -T poller patchbay poll 2>&1) || true
grep -q '^\[warn\] config backup engine: legacy-sw.example.net: the device refused the login legacy' <<< "$poll" \
    || { echo "$poll"; fail "the poll doesn't say that the device refused the login"; }
# the right password, on Settings, as you would. sim2 has another login: the
# engine tries only the device whose login changed. sim2 has no run in progress
# first: each of its runs takes 20 seconds here, and Oxidized tries a device
# again whose run a reload of the list interrupts
sim2_idle() { sim2_tries=$(accepted); sleep 30; [ "$(accepted)" = "$sim2_tries" ]; }
until_ok 180 "Oxidized to finish with sim2" sim2_idle
page=$(curl -s --max-time 20 -b "$jar" "$base/settings/logins") || fail "Settings didn't answer"
rid=$(grep -o 'name="name" value="legacy"><input type="hidden" name="rid" value="[0-9a-f]*"' <<< "$page" \
      | sed 's/.*value="//; s/"$//')
[ -n "$rid" ] || fail "Settings doesn't list the login legacy"
corrected=$(date +%s)
[ "$(post -b "$jar" --data-urlencode "old=legacy" --data-urlencode "rid=$rid" --data-urlencode "name=legacy" \
      --data-urlencode "user=backup" --data-urlencode "password_env=CI_LEGACY_PASSWORD" \
      --data-urlencode "password=$login_pw" --data-urlencode "device=legacy-sw.example.net" \
      --data-urlencode "model.legacy-sw.example.net=linuxgeneric" "$base/settings/logins" | cut -d' ' -f1)" = 303 ] \
    || fail "Settings didn't save the corrected password"
legacy_pw=$login_pw
backed_up() { [ "$(dc exec -T config-backup cut -f3 "$cbdir/status/legacy-sw.example.net" 2> /dev/null | tr -d '\r')" = success ]; }
until_ok 120 "the engine to back the device up with the corrected login" backed_up
echo "a good backup $(( $(date +%s) - corrected ))s after the correction"
[ "$(refusals)" = 1 ] || fail "the engine sent a refused login again after the correction"
[ "$(accepted)" = "$sim2_tries" ] || fail "the engine tried another device after the change to the login legacy"
[ "$(docker inspect --format '{{.State.StartedAt}}' "$(dc ps -q config-backup)")" = "$cb_started" ] \
    || fail "the config backup engine's container restarted"
! curl -s --max-time 30 -b "$jar" "$base/configs" | grep -q 'refused the login legacy' \
    || fail "Configs still says that the device refused the login"
grep -q 'class="lbl">backed up<' <<< "$(curl -s --max-time 30 -b "$jar" "$base/settings/devices")" \
    || fail "Settings > Devices doesn't say that the device is backed up"
legacy_logs=$(docker logs "$legacy_sim" 2>&1)
grep -q 'Accepted password for backup' <<< "$legacy_logs" || fail "the login didn't reach the legacy device"
grep -q 'kex: algorithm: diffie-hellman-group1-sha1' <<< "$legacy_logs" || fail "the legacy device's log names no group1 key exchange"
grep -q 'kex: client->server cipher: aes256-cbc' <<< "$legacy_logs" || fail "the legacy device's log names no aes256-cbc"
poll=$(dc exec -T poller patchbay poll 2>&1) || true
current=$(curl -s --max-time 20 -b "$jar" "$base/configs/legacy-sw.example.net?v=current") \
    || fail "the legacy device's config page didn't answer"
grep -q 'THE HOSTNAME' <<< "$current" && grep -q 'legacy-sw' <<< "$current" \
    || fail "the legacy device's page doesn't show its backed-up config"
! grep -qF "$login_pw" <<< "$current" || fail "the legacy device's page shows the login's password"
page=$(curl -s --max-time 20 -b "$jar" "$base/settings/logins") || fail "Settings didn't answer"
rid=$(grep -o 'name="name" value="legacy"><input type="hidden" name="rid" value="[0-9a-f]*"' <<< "$page" \
      | sed 's/.*value="//; s/"$//')
[ -n "$rid" ] || fail "Settings doesn't list the login legacy"
[ "$(post -b "$jar" --data-urlencode "name=legacy" --data-urlencode "rid=$rid" "$base/settings/logins/delete" | cut -d' ' -f1)" = 303 ] \
    || fail "Settings didn't remove the login legacy"
! dc exec -T config-backup grep -q '^legacy-sw.example.net	' "$cbdir/router.db" \
    || fail "the list still holds the legacy device after its login went"

step "the config backup engine has no listener, and patchbay reads its repository (#357)"
# no socket listens on 8888 (0x22B8) in the engine's container, and nothing answers there
listens() { dc exec -T config-backup sh -c "awk '\$4 == \"0A\" && \$2 ~ /:22B8\$/' /proc/net/tcp /proc/net/tcp6 2> /dev/null" | grep -q .; }
! listens || fail "the config backup engine listens on 8888 with patchbay's config"
if dc exec -T poller python -c "import socket; socket.create_connection(('config-backup', 8888), 5)" 2> /dev/null; then
    fail "something answers at config-backup:8888 with patchbay's config"
fi
# a commit as Oxidized's git output writes one (Rugged, as the engine's user),
# since no device answers in CI: patchbay reads it as group 30000
dc exec -T -u oxidized -e HOME=/home/oxidized config-backup ruby - <<'EOF_RUBY' || fail "the commit by Rugged failed"
require "rugged"
path = "/home/oxidized/.config/oxidized/repo/configs.git"
repo = File.directory?(path) ? Rugged::Repository.new(path) : Rugged::Repository.init_at(path, :bare)
index = repo.index
index.read_tree(repo.head.target.tree) unless repo.empty?
text = "hostname sim2\nsnmp-server community ci-community-secret RO\ninterface Gi1\n"
index.add(path: "sim2", oid: repo.write(text, :blob), mode: 0100644)
who = {name: "oxidized", email: "oxidized@example.net", time: Time.now}
Rugged::Commit.create(repo, tree: index.write_tree(repo), author: who, committer: who,
                      message: "update sim2\n", parents: repo.empty? ? [] : [repo.head.target],
                      update_ref: "HEAD")
index.write
EOF_RUBY
poll=$(dc exec -T poller patchbay poll 2>&1) || true     # another source's trouble is checked elsewhere
grep -q '^\[ok\]   oxidized: ' <<< "$poll" || { echo "$poll"; fail "the poll didn't read the engine's files"; }
configs=$(curl -s --max-time 20 -b "$jar" "$base/configs") || fail "Configs didn't answer"
grep -q 'sim2' <<< "$configs" || fail "Configs doesn't list the engine's device"
! grep -q 'Oxidized unreachable' <<< "$configs" || fail "Configs says that Oxidized is unreachable"
current=$(curl -s --max-time 20 -b "$jar" "$base/configs/sim2?v=current") || fail "the device's config page didn't answer"
grep -q 'hostname sim2' <<< "$current" || fail "the device's page doesn't show its config from the repository"
! grep -qF ci-community-secret <<< "$current" || fail "the device's page shows the community, unredacted"
! dc exec -T poller sh -c 'find /run/patchbay/configs/repo -newer /run/patchbay/configs/router.db -user 10001' | grep -q . \
    || fail "patchbay wrote into the engine's repository"

step "config backup logins: an emptied list stops the engine, without a restart loop (#356)"
# removed on Settings, by a signed-in session: patchbay writes the list at once
page=$(curl -s --max-time 20 -b "$jar" "$base/settings/logins") || fail "Settings didn't answer"
! grep -qF "$login_pw" <<< "$page" || fail "Settings shows the login's password"
rid=$(grep -o 'name="name" value="ci"><input type="hidden" name="rid" value="[0-9a-f]*"' <<< "$page" \
      | sed 's/.*value="//; s/"$//')
[ -n "$rid" ] || fail "Settings doesn't list the login"
[ "$(post -b "$jar" --data-urlencode "name=ci" --data-urlencode "rid=$rid" "$base/settings/logins/delete" | cut -d' ' -f1)" = 303 ] \
    || fail "Settings didn't remove the login"
oxidized_down() { dc exec -T config-backup sv status /etc/service/oxidized | grep -q '^down:'; }
until_ok 60 "the engine to stop Oxidized" oxidized_down
sleep 15
oxidized_down || fail "Oxidized started again with an empty list"
running config-backup || fail "the config backup engine's container stopped"
[ "$(docker inspect --format '{{.State.StartedAt}}' "$(dc ps -q config-backup)")" = "$cb_started" ] \
    || fail "the config backup engine's container restarted"
grep -q 'stopping Oxidized until it has a device' <<< "$(dc logs --no-color config-backup)" \
    || fail "the engine doesn't say why Oxidized stopped"
# the hand-written files back, for the steps below: the engine starts Oxidized
# again by itself
dc exec -T config-backup sh -c "rm $cbdir/config $cbdir/router.db && mv $cbdir/hand/config $cbdir/hand/router.db $cbdir/" \
    || fail "the hand-written files didn't move back"
oxidized_answers() {
    dc exec -T poller python -c "import urllib.request as u; u.urlopen('http://oxidized:8888/nodes.json', timeout=5)"
}
until_ok 120 "Oxidized to start again with the hand-written list" oxidized_answers

step "no token or database password in any log"
logs=$(dc logs --no-color 2>&1)
! grep -qF "$login_pw" <<< "$logs" || fail "a container log holds the login's password"
! grep -qF "$enable_pw" <<< "$logs" || fail "a container log holds the login's enable password"
for t in "$first" "$old" "$token"; do
    ! grep -qF "${t#*|}" <<< "$logs" || fail "a container log holds an API token"
    # and the engine's own log files
    if dc exec -T monitor grep -rqF "${t#*|}" /data/logs; then
        fail "the engine's log files hold an API token"
    fi
done
for p in "$old_pw" "$new_pw" "$third_pw"; do
    ! grep -qF "$p" <<< "$logs" || fail "a container log holds a database password"
    if dc exec -T monitor grep -rqF "$p" /data/logs; then
        fail "the engine's log files hold a database password"
    fi
done

step "Settings removes the device from the engine, after a confirmation (#354)"
asked=$(curl -s --max-time 20 -b "$jar" -H "Origin: $base" -d "name=snmp-sim" "$base/settings/devices/remove")
grep -q 'its graphs' <<< "$asked" || fail "the confirmation doesn't say what the engine deletes"
[ "$(api "$token" /api/v0/devices/snmp-sim)" = 200 ] \
    || fail "the engine lost the device before the confirmation"
removed=$(curl -s --max-time 60 -b "$jar" -H "Origin: $base" -d "name=snmp-sim&confirmed=yes" "$base/settings/devices/remove")
grep -qE '(Removed|Deleted) snmp-sim from patchbay and from the monitoring engine' <<< "$removed" \
    || fail "Settings didn't remove the device"
[ "$(api "$token" /api/v0/devices/snmp-sim)" = 404 ] || fail "the engine still has the device"
! grep -qF cipublic <<< "$(dc logs --no-color patchbay poller 2>&1)" || fail "patchbay's log holds the SNMP community"

step "everything is still up"
[ "$(code "$base/healthz")" = 200 ] || fail "/healthz isn't 200 after the poll"
for service in monitor monitor-db monitor-cache config-backup patchbay poller; do
    running "$service" || fail "$service isn't running"
done
# monitor-poller restarted itself once, through its restart policy, above
[ "$(docker inspect --format '{{.State.Status}} {{.State.Restarting}} {{.RestartCount}}' "$(dc ps -q monitor-poller)")" = "running false 1" ] \
    || fail "monitor-poller isn't running, or restarted more than once"

step "an older dbdata restored without its engine-secrets: Ops shows the reset, which brings the engine back (#404)"
dc stop monitor-poller monitor monitor-db
docker run --rm -v "$dbdata:/v" -v "$scratch:/b:ro" --entrypoint sh "$db_image" \
    -c 'find /v -mindepth 1 -delete && tar -C /v -xpf /b/dbdata-old.tar'
dc up -d --pull never
until_ok 300 "the monitoring database to be healthy after the restore" healthy monitor-db
# from the database's own container, which stays up: the restored database
# takes the password from before the rotations, and not the file's
db_direct() {
    printf '%s' "$1" | dc exec -T monitor-db sh -c 'MYSQL_PWD=$(cat) mariadb -N -B -h 127.0.0.1 -u librenms librenms -e "select 1"' > /dev/null 2>&1
}
db_direct "$old_pw" || fail "the restored database doesn't take the password from before the rotations"
if db_direct "$third_pw"; then fail "the restored database takes the current password: nothing to recover"; fi
db_refused() { [ "$(dc exec -T poller python -c "
import json
try: print(json.load(open('/run/patchbay/link/monitor-db-state.json')).get('state', ''))
except OSError: print('')" | tr -d '\r')" = refused ]; }
until_ok 300 "the engine to say that its database refuses its password" db_refused
grep -q "patchbay-setup: the engine's database refuses the password in engine-secrets" \
    <<< "$(dc logs --no-color monitor)" || fail "the engine's log doesn't say that its database refuses its password"
# shown <id>: the text of the <pre> with that id on Ops, as a browser shows it
shown() {
    python3 -c '
import html, re, sys
m = re.search(r"<pre[^>]*\bid=\"" + sys.argv[1] + r"\"[^>]*>(.*?)</pre>", sys.stdin.read(), re.S)
print(html.unescape(m.group(1)) if m else "")' "$1"
}
ops=$(curl -s --max-time 20 -b "$jar" "$base/ops")
grep -q 'id="engine-db-refused"' <<< "$ops" || fail "Ops doesn't say that the engine's database refuses its password"
reset=$(shown engine-db-reset <<< "$ops")
grep -q '^docker compose run ' <<< "$reset" || fail "Ops doesn't show the reset: $reset"
for p in "$old_pw" "$new_pw" "$third_pw"; do
    ! grep -qF "$p" <<< "$ops" || fail "Ops shows a database password"
done
# the operator's step: the commands as Ops shows them, where the stack file is
said=$(bash -c "$reset" 2>&1) || { echo "$said"; fail "the reset from Ops failed"; }
echo "$said"
grep -q 'takes the password in engine-secrets again' <<< "$said" || fail "the reset didn't say that it worked"
db_direct "$third_pw" || fail "the database doesn't take the file's password after the reset"
if db_direct "$old_pw"; then fail "the database still takes the password from before the rotations"; fi
no_refusal() { ! dc exec -T poller test -e /run/patchbay/link/monitor-db-state.json; }
until_ok 300 "the engine to find that its database takes its password again" no_refusal
until_ok 300 "the engine to be healthy after the reset" healthy monitor
until_ok 300 "the dispatcher to be healthy after the reset" healthy monitor-poller
until_ok 300 "the engine's API after the reset" api_ok
db monitor "$third_pw" || fail "the engine doesn't sign in to its database after the reset"
dc exec -T -u librenms monitor-poller lnms device:poll snmp-sim > /dev/null \
    || fail "the dispatcher's container can't poll the device after the reset"
poll=$(dc exec -T poller patchbay poll) || { echo "$poll"; fail "the poll after the reset failed"; }
grep -q '^\[ok\]   librenms: 1 devices\?' <<< "$poll" || { echo "$poll"; fail "patchbay didn't poll the engine after the reset"; }
! grep -q 'id="engine-db-refused"' <<< "$(curl -s --max-time 20 -b "$jar" "$base/ops")" \
    || fail "Ops still shows the reset after the engine came back"
logs=$(dc logs --no-color 2>&1)
for p in "$old_pw" "$new_pw" "$third_pw"; do
    ! grep -qF "$p" <<< "$logs$said" || fail "a container log or the reset's output holds a database password"
done
for service in monitor monitor-db monitor-cache config-backup patchbay poller monitor-poller; do
    [ "$(docker inspect --format '{{.State.Status}} {{.State.Restarting}}' "$(dc ps -q "$service")")" = "running false" ] \
        || fail "$service isn't running after the reset"
done

step "the reset says to stop monitor-db first, and changes nothing while it runs (#424)"
# the commands from Ops without their first line (the stop) and their last (the
# start): the one-off server can't open the database that monitor-db holds
running_reset=$(sed -e 1d -e '$d' -e '2s/ &&$//' <<< "$reset")
grep -q '^docker compose run ' <<< "$running_reset" || fail "the reset's second line isn't the run: $running_reset"
if said=$(bash -c "$running_reset" 2>&1); then echo "$said"; fail "the reset worked beside a running monitor-db"; fi
grep -q 'stop monitor-db first' <<< "$said" || { echo "$said"; fail "the reset doesn't say to stop monitor-db first"; }
db_direct "$third_pw" || fail "the database stopped taking the file's password"
running monitor-db || fail "monitor-db isn't running after the refused reset"

# remove_secrets: the engine-secrets volume goes, with the containers that
# hold it; the database and its data stay
remove_secrets() {
    dc stop monitor-poller monitor monitor-db
    dc rm -f init monitor-poller monitor monitor-db > /dev/null
    docker volume rm "${COMPOSE_PROJECT_NAME}_engine-secrets" > /dev/null || fail "the engine-secrets volume didn't go"
}

step "engine-secrets removed, with the database's password in .env: init adopts it, and nothing refuses (#424)"
remove_secrets
printf 'MYSQL_PASSWORD=%s\n' "$third_pw" > .env
dc up -d --pull never
until_ok 300 "the monitoring database to be healthy" healthy monitor-db
until_ok 60 "the engine's container" running monitor
grep -q 'adopted MYSQL_PASSWORD from .env' <<< "$(dc logs --no-color init)" \
    || fail "init doesn't say that it adopted MYSQL_PASSWORD"
[ "$(pw)" = "$third_pw" ] || fail "engine-secrets doesn't hold the password from .env"
until_ok 300 "the engine to be healthy with the adopted password" healthy monitor
until_ok 300 "the dispatcher to be healthy with the adopted password" healthy monitor-poller
until_ok 300 "the engine's API after the adoption" api_ok
! db_refused || fail "the engine says that its database refuses a password that .env gave it"
! grep -qF "$third_pw" <<< "$(dc logs --no-color 2>&1)" || fail "a container log holds the password that .env gave init"
rm -f .env

step "engine-secrets removed, with no .env: the engine's token rotation fails with the reset, and the reset recovers (#424)"
remove_secrets
dc up -d --pull never
until_ok 300 "the monitoring database to be healthy" healthy monitor-db
grep -q 'made a new password for the monitoring database' <<< "$(dc logs --no-color init)" \
    || fail "init doesn't say that it made a new password"
fourth_pw=$(pw)
echo "::add-mask::$fourth_pw"
[ -n "$fourth_pw" ] && [ "$fourth_pw" != "$third_pw" ] || fail "init didn't make a new password"
until_ok 300 "the engine to say that its database refuses its password" db_refused
# a token rotation asked for now ends at once, with the way out
[ "$(rotate monitor-token)" = 303 ] || fail "Ops didn't take the request to rotate the token"
until_ok 120 "the engine to answer the token rotation" in_state monitor-token failed
grep -q 'run the reset on Ops' <<< "$(state monitor-token reason)" \
    || fail "the failed rotation doesn't say to run the reset: $(state monitor-token reason)"
ops=$(curl -s --max-time 20 -b "$jar" "$base/ops")
grep -q 'id="engine-db-refused"' <<< "$ops" || fail "Ops doesn't offer the reset after engine-secrets was removed"
reset=$(shown engine-db-reset <<< "$ops")
said=$(bash -c "$reset" 2>&1) || { echo "$said"; fail "the reset from Ops failed after engine-secrets was removed"; }
grep -q 'takes the password in engine-secrets again' <<< "$said" || fail "the reset didn't say that it worked"
db_direct "$fourth_pw" || fail "the database doesn't take the new file's password after the reset"
until_ok 300 "the engine to find that its database takes its password again" no_refusal
until_ok 300 "the engine to be healthy after the reset" healthy monitor
until_ok 300 "the engine's API after the reset" api_ok
logs=$(dc logs --no-color 2>&1)
for p in "$fourth_pw"; do
    ! grep -qF "$p" <<< "$logs$said" || fail "a container log or the reset's output holds a database password"
done
finish
