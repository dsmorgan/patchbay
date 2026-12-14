#!/usr/bin/env bash
# Upgrade a running stack from the previous release to this checkout (#338):
# start the previous release's compose.yaml as a user does, with no env file;
# set it up, add a simulated device, and get a good poll; then switch to this
# checkout's compose.yaml and images, run `docker compose up -d`, and check
# what the upgrade has to keep: the pre-upgrade backup, the password, the
# engines' link files and token, the device and its ports, and the config
# backup engine.
#
#   scripts/stack_upgrade_ci.sh
#
# The caller builds the three images first and tags them ghcr.io/dsmorgan/
# {patchbay,patchbay-monitor,patchbay-config-backup}:ci, as for
# scripts/stack_ci.sh. CI runs this in the stack-upgrade job of
# stack-test.yml, under Compose 2.20.1.
#
# The previous release is the newest GitHub release, not newer than this
# checkout's version, that has compose.yaml as an asset (the first is 0.36.0),
# so the choice moves with each release. Set PREVIOUS_VERSION and
# PREVIOUS_COMPOSE (a file) to test against a given release; `gh` isn't
# needed then. With no such release the script says so and exits 0.
#
# A user's stack runs `latest`. Here both stacks run the tag `live`, which
# starts as the previous release's images and then moves to this checkout's
# images, so the file never changes between the two starts but the images do,
# as they do when `latest` moves. Between releases this checkout still carries
# the previous release's number, so the script stamps its patchbay image one
# minor above it (one layer that changes __version__), as the next release
# will be: the first start then takes the pre-upgrade backup.
set -euo pipefail

here=$(cd "$(dirname "$0")/.." && pwd)
registry=ghcr.io/dsmorgan

step() { printf '\n== %s\n' "$*"; }
fail() { echo "::error::stack_upgrade_ci: $*"; exit 1; }

# --- the previous release ------------------------------------------------------------------

current=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$here/src/patchbay/__init__.py")
[[ "$current" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "can't read this checkout's version"
scratch=$(mktemp -d)
# removes the scratch directory if the lookup fails; the full cleanup replaces it below
trap 'rm -rf "$scratch"' EXIT
if [ -n "${PREVIOUS_COMPOSE:-}" ]; then
    previous=${PREVIOUS_VERSION:?set PREVIOUS_VERSION with PREVIOUS_COMPOSE}
    cp "$PREVIOUS_COMPOSE" "$scratch/previous.yaml"
else
    # The previous release is the newest one with a compose.yaml asset whose
    # version is lower than this checkout's: the release pull request and the
    # tag push of X.Y.Z both upgrade from the release before X.Y.Z. Only when
    # there is none, a release equal to this version stands in (between
    # releases, main still carries the last release's number), and the script
    # stamps the new image one minor higher below.
    previous=""
    tags=$(gh release list --exclude-drafts --exclude-pre-releases --limit 20 --json tagName -q '.[].tagName' | sort -Vr) \
        || fail "can't list the releases"
    for want in lower equal; do
        for tag in $tags; do
            v=${tag#v}
            if [ "$v" = "$current" ]; then
                [ "$want" = equal ] || continue
            else
                [ "$want" = lower ] || continue
                [ "$(printf '%s\n%s\n' "$v" "$current" | sort -V | head -n 1)" = "$v" ] || continue
            fi
            assets=$(gh release view "$tag" --json assets -q '.assets[].name') || fail "can't read release $tag"
            if grep -qx compose.yaml <<< "$assets"; then
                gh release download "$tag" --pattern compose.yaml --dir "$scratch/download"
                mv "$scratch/download/compose.yaml" "$scratch/previous.yaml"
                previous=$v
                break 2
            fi
        done
    done
    if [ -z "$previous" ]; then
        echo "::notice::No release up to $current has a compose.yaml yet, so the upgrade test is skipped."
        exit 0
    fi
fi
[[ "$previous" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "the previous release's version is '$previous'"
echo "Upgrading from $previous."

for image in patchbay patchbay-monitor patchbay-config-backup; do
    docker image inspect "$registry/$image:ci" > /dev/null 2>&1 || fail "$registry/$image:ci isn't built"
done

# --- the previous release's images, as `live` ----------------------------------------------

unset PATCHBAY_DATA PATCHBAY_SHARE PATCHBAY_CONFIGS PATCHBAY_BIND MYSQL_PASSWORD TZ
export COMPOSE_PROJECT_NAME=pbci-upgrade
export PATCHBAY_VERSION=live PATCHBAY_ENGINES=live
export PATCHBAY_PORT=${PATCHBAY_PORT:-8113}
base=http://127.0.0.1:$PATCHBAY_PORT
password="ci-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
echo "::add-mask::$password"
sim=$COMPOSE_PROJECT_NAME-sim

cp "$scratch/previous.yaml" "$scratch/compose.yaml"
cd "$scratch"
jar=$scratch/cookies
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
    for image in patchbay patchbay-monitor patchbay-config-backup; do
        docker image rm "$registry/$image:live" > /dev/null 2>&1 || true
    done
    docker image rm "$registry/patchbay:ci-next" > /dev/null 2>&1 || true
    cd / && rm -rf "$scratch"
    exit "$rc"
}
trap cleanup EXIT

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
post() { curl -s --max-time 20 -o /dev/null -w '%{http_code} %{redirect_url}' -H "Origin: $base" "$@"; }
lnms() { dc exec -T -u librenms monitor lnms "$@"; }
py() { dc exec -T poller python -c "$@" | tr -d '\r'; }
# the link files, as patchbay reads them: a digest of each
link_sum() { py "import hashlib,sys; print(hashlib.sha256(open(sys.argv[1], 'rb').read()).hexdigest())" "$1"; }
# counts of devices and ports in the model
model() {
    py "
import sqlite3
c = sqlite3.connect('file:/data/patchbay.db?mode=ro', uri=True)
print(c.execute('select count(*) from devices').fetchone()[0],
      c.execute('select count(*) from interfaces').fetchone()[0])"
}
api() { # api <token> <path>: the HTTP status of one read from the engine
    py "
import sys, json, urllib.request as u, urllib.error as e
address = json.load(open('/run/patchbay/link/monitor.json'))['address']
r = u.Request(address + sys.argv[2], headers={'X-Auth-Token': sys.argv[1]})
try: print(u.urlopen(r, timeout=10).status)
except e.HTTPError as x: print(x.code)" "$1" "$2"
}
link() { py "import json,sys; print(json.load(open('/run/patchbay/link/monitor.json'))[sys.argv[1]])" "$1"; }

# the previous release's images (published ones), under the moving tag
for image in patchbay patchbay-monitor patchbay-config-backup; do
    docker pull -q "$registry/$image:$previous" > /dev/null
    docker tag "$registry/$image:$previous" "$registry/$image:live"
done

step "up -d the previous release's compose.yaml, with no env file"
[ ! -e .env ] || fail "a .env is in the scratch directory"
dc pull -q monitor-db monitor-cache
dc up -d --pull never
until_ok 240 "patchbay to be healthy" healthy patchbay
until_ok 240 "the poller to be healthy" healthy poller
until_ok 300 "the monitoring database to be healthy" healthy monitor-db

step "setup with the setup code, and sign-in"
logs=$(dc logs --no-color --no-log-prefix patchbay)
setup_code=$(sed -n 's/.*enter the setup code \([A-Z0-9-]*\).*/\1/p' <<< "$logs" | tail -1)
[[ "$setup_code" =~ ^[A-Z0-9]{4}-[A-Z0-9]{4}$ ]] || fail "no setup code in the log"
echo "::add-mask::$setup_code"
# the previous release goes home, or on into the setup wizard (#358) from 0.39.0
case "$(post -c "$jar" -d "code=$setup_code&password=$password&again=$password" "$base/setup")" in
    "303 $base/" | "303 $base/setup/wizard") ;;
    *) fail "the setup code didn't set the password" ;;
esac
rm -f "$jar"
[ "$(post -c "$jar" -d "password=$password" "$base/login")" = "303 $base/" ] || fail "sign-in failed"
[ "$(code -b "$jar" "$base/")" = 200 ] || fail "the sign-in cookie isn't accepted"

step "the engines set themselves up; a simulated device; a good poll"
until_ok 600 "the monitoring engine's link file" dc exec -T poller test -r /run/patchbay/link/monitor.json
until_ok 120 "the config backup engine's link file" dc exec -T poller test -r /run/patchbay/link-config-backup/config-backup.json
token=$(link token)
echo "::add-mask::$token"
[ "$(api "$token" /api/v0/system)" = 200 ] || fail "the engine refuses the token from the link file"
cat > snmpd.conf <<'CONF'
agentaddress udp:161
rocommunity cipublic default
sysName sim1.example.net
CONF
docker run -d --name "$sim" --network "${COMPOSE_PROJECT_NAME}_default" \
    --network-alias snmp-sim -v "$scratch/snmpd.conf:/etc/snmp/snmpd.conf:ro" \
    --entrypoint snmpd "$registry/patchbay-monitor:live" -f -Lo -C -c /etc/snmp/snmpd.conf > /dev/null
until_ok 60 "the simulated device to answer" \
    dc exec -T monitor snmpget -v2c -c cipublic -t 2 -r 0 snmp-sim 1.3.6.1.2.1.1.5.0
lnms device:add --v2c -c cipublic snmp-sim
lnms device:discover snmp-sim > /dev/null
lnms device:poll snmp-sim > /dev/null
# the config backup engine waits with no device list; give it one, the way
# docs/deployment.md writes one, so that patchbay's poll reads Oxidized too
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
poll=$(dc exec -T poller patchbay poll) || { echo "$poll"; fail "the poll before the upgrade failed"; }
echo "$poll"
grep -q '^\[ok\]   oxidized: ' <<< "$poll" || fail "the poll before the upgrade didn't read Oxidized"
grep -q '^\[ok\]   librenms: 1 devices, [1-9][0-9]* ports' <<< "$poll" \
    || fail "the poll before the upgrade didn't read the device and its ports"
! grep -q '^\[fail\]' <<< "$poll" || fail "the poll before the upgrade has a source error"
read -r devices ports <<< "$(model)"
[ "$devices" = 1 ] && [ "$ports" -gt 0 ] || fail "the model has $devices devices and $ports ports"
monitor_sum=$(link_sum /run/patchbay/link/monitor.json)
backup_sum=$(link_sum /run/patchbay/link-config-backup/config-backup.json)
running config-backup || fail "the config backup engine isn't running before the upgrade"
echo "before the upgrade: $devices device, $ports ports"

# --- this checkout's images, as `live` ------------------------------------------------------

step "this checkout's images take the tag live"
newimg=$registry/patchbay:ci
version_of() { docker run --rm --entrypoint python "$1" -c 'import patchbay; print(patchbay.__version__)'; }
newver=$(version_of "$newimg")
if [ "$newver" = "$previous" ]; then
    IFS=. read -r major minor _ <<< "$previous"
    newver="$major.$((minor + 1)).0"
    newimg=$registry/patchbay:ci-next
    printf 'FROM %s\nUSER root\nRUN sed -i "s/^__version__ = .*/__version__ = \\"%s\\"/" "$(python -c "import patchbay; print(patchbay.__file__)")"\nUSER 10001:10001\n' \
        "$registry/patchbay:ci" "$newver" | docker build -q -t "$newimg" - > /dev/null
fi
echo "new: patchbay $newver"
docker tag "$newimg" "$registry/patchbay:live"
docker tag "$registry/patchbay-monitor:ci" "$registry/patchbay-monitor:live"
docker tag "$registry/patchbay-config-backup:ci" "$registry/patchbay-config-backup:live"

step "this checkout's compose.yaml, and up -d"
cp "$here/compose.yaml" compose.yaml
dc pull -q monitor-db monitor-cache
dc up -d --pull never
until_ok 240 "patchbay to be healthy after the upgrade" healthy patchbay
until_ok 240 "the poller to be healthy after the upgrade" healthy poller
until_ok 600 "the monitoring engine to be healthy after the upgrade" healthy monitor
[ "$(dc exec -T patchbay python -c 'import patchbay; print(patchbay.__version__)' | tr -d '\r')" = "$newver" ] \
    || fail "patchbay isn't running $newver after the upgrade"

step "the upgrade kept what it has to keep"
backups=$(py "import glob,os; print(' '.join(sorted(os.path.basename(p) for p in glob.glob('/data/backups/pre-upgrade-*.db'))))")
case "$backups" in
    "pre-upgrade-$previous-to-$newver-"*.db) ;;
    *) fail "the pre-upgrade backup is missing; the backups are: $backups" ;;
esac
[ "$(code "$base/healthz")" = 200 ] || fail "/healthz isn't 200 after the upgrade"
rm -f "$jar"
[ "$(post -d "password=wrong-$password" "$base/login")" != "303 $base/" ] || fail "a wrong password signed in"
[ "$(post -c "$jar" -d "password=$password" "$base/login")" = "303 $base/" ] \
    || fail "sign-in with the same password fails after the upgrade"
[ "$(code -b "$jar" "$base/")" = 200 ] || fail "the sign-in cookie isn't accepted after the upgrade"
[ "$(code "$base/setup")" != 200 ] || fail "the setup page is served after the upgrade"
[ "$(link_sum /run/patchbay/link/monitor.json)" = "$monitor_sum" ] || fail "the monitoring engine's link file changed"
[ "$(link_sum /run/patchbay/link-config-backup/config-backup.json)" = "$backup_sum" ] \
    || fail "the config backup engine's link file changed"
[ "$(link token)" = "$token" ] || fail "the token in the link file changed"
[ "$(api "$token" /api/v0/system)" = 200 ] || fail "the engine refuses the token after the upgrade"
poll=$(dc exec -T poller patchbay poll) || { echo "$poll"; fail "the poll after the upgrade failed"; }
echo "$poll"
grep -q '^\[ok\]   oxidized: ' <<< "$poll" || fail "the poll after the upgrade didn't read Oxidized"
grep -q '^\[ok\]   librenms: 1 devices, [1-9][0-9]* ports' <<< "$poll" \
    || fail "the poll after the upgrade didn't read the device and its ports"
! grep -q '^\[fail\]' <<< "$poll" || fail "the poll after the upgrade has a source error"
read -r devices_after ports_after <<< "$(model)"
[ "$devices_after" = "$devices" ] && [ "$ports_after" -ge "$ports" ] \
    || fail "the model had $devices devices and $ports ports, and has $devices_after and $ports_after"
# it stays up through the upgrade's restarts, not just at the first look
sleep 10
for service in monitor monitor-db monitor-cache config-backup patchbay poller; do
    running "$service" || fail "$service isn't running after the upgrade"
done

step "down -v leaves nothing"
remove
left=$( { docker ps -aq --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME"
          docker volume ls -q --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME"
          docker network ls -q --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME"
          docker ps -aq --filter "name=^$sim\$"; } | grep -c . || true)
[ "$left" = 0 ] || fail "down -v left $left containers, volumes, or networks"
echo "ok: upgrade from $previous to $newver"
