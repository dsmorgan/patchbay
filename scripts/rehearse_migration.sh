#!/bin/sh
# Rehearse the public stack's move to the stack file (#343, docs/migration.md):
# start docker-compose.stack.yml with seeded data, move it to compose.yaml with
# the guide's commands, check that the data survived, and go back.
#
#   scripts/rehearse_migration.sh [NEW_TAG]
#
# NEW_TAG (default: latest) is the tag of the patchbay, patchbay-monitor, and
# patchbay-config-backup images to move to. The old stack runs the images that
# docker-compose.stack.yml names. Needs Docker with Compose 2.20.1 or later.
# Works in a scratch directory, takes free host ports by rewriting the old
# file's ports, and removes everything it made, volumes included.
set -eu

new=${1:-latest}
here=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
dir=$work/pbrehearse$$
mkdir -p "$dir/data" "$dir/oxidized"
cd "$dir"
fail() { echo "FAIL: $*" >&2; exit 1; }
old() { docker compose -f docker-compose.stack.yml "$@"; }
cleanup() {
    cd "$dir" 2>/dev/null || return 0
    docker compose down -v >/dev/null 2>&1 || true
    old down -v >/dev/null 2>&1 || true
    cd / && rm -rf "$work"
}
trap cleanup EXIT

# free ports: the old file publishes 8113, 8000, and 8888
port() { python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])'; }
web=$(port); lnms=$(port); oxi=$(port)
sed -e "s/\"8113:8080\"/\"$web:8080\"/" -e "s/\"8000:8000\"/\"$lnms:8000\"/" \
    -e "s/127.0.0.1:8888:8888/127.0.0.1:$oxi:8888/" "$here/docker-compose.stack.yml" > docker-compose.stack.yml
printf 'TZ=UTC\nMYSQL_PASSWORD=%s\n' "$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')" > .env
cp "$here/.env.example" data/.env
chmod 777 data oxidized
printf 'rest: 0.0.0.0:8888\nsource:\n  default: csv\n  csv:\n    file: /home/oxidized/.config/oxidized/router.db\n    delimiter: !ruby/regexp /:/\n    map:\n      name: 0\n      ip: 1\n      model: 2\nmodel: ios\nusername: rehearsal\npassword: rehearsal\n' > oxidized/config
echo "sw1.example.net:198.51.100.1:ios" > oxidized/router.db
mkdir oxidized/repo && echo kept > oxidized/repo/marker

wait_healthy() {  # SERVICE...
    for i in $(seq 1 60); do
        ok=1
        for s in "$@"; do
            [ "$(docker inspect --format '{{.State.Health.Status}}' "$(docker compose ps -q "$s" 2>/dev/null || old ps -q "$s")" 2>/dev/null)" = healthy ] || ok=0
        done
        [ $ok = 1 ] && return 0
        sleep 5
    done
    return 1
}

echo "== old stack"
old up -d >/dev/null 2>&1
for i in $(seq 1 60); do
    [ "$(docker inspect --format '{{.State.Health.Status}}' "$(old ps -q librenms)")" = healthy ] && break
    sleep 5
done
old exec -T patchbay python -c "
import sqlite3; c = sqlite3.connect('/data/patchbay.db')
c.execute(\"insert into aliases(alias, canonical) values('rehearsal-alias', 'sw1.example.net')\"); c.commit()"
old exec -T db sh -c 'exec mariadb -u"$MYSQL_USER" -p"$MYSQL_PASSWORD" "$MYSQL_DATABASE" -e "create table pb_rehearsal(x varchar(20)); insert into pb_rehearsal values (\"kept\")"'
old exec -T librenms sh -c 'mkdir -p /data/rrd && echo kept > /data/rrd/marker.rrd'
sums() { (cd data && shasum patchbay.key .env) ; shasum oxidized/config oxidized/router.db oxidized/repo/marker; }
sums > before.sum

echo "== check"
old config --format json | docker run --rm -i --network none --entrypoint patchbay \
    "ghcr.io/dsmorgan/patchbay:$new" stack check --dir "$PWD" - > check.txt || fail "check exited $?"
grep -q 'PATCHBAY_DATA=./data' check.txt && grep -q 'PATCHBAY_CONFIGS=./oxidized' check.txt || fail "check's .env lines"
grep -q "PATCHBAY_PORT=$web" check.txt || fail "check's port line"

echo "== move"
old exec patchbay patchbay backup /data/backups/ >/dev/null
cp "$here/compose.yaml" .
printf '\nPATCHBAY_DATA=./data\nPATCHBAY_CONFIGS=./oxidized\nPATCHBAY_PORT=%s\nPATCHBAY_VERSION=%s\nPATCHBAY_ENGINES=%s\n' "$web" "$new" "$new" >> .env
docker compose config -q
before_volumes=$(docker volume ls --format '{{.Name}}' | grep -E '_(dbdata|lnms_data)$' | sort)
old down >/dev/null 2>&1
docker compose up -d >/dev/null 2>&1
wait_healthy patchbay poller monitor monitor-db monitor-poller || fail "services didn't become healthy"
[ "$(docker volume ls --format '{{.Name}}' | grep -E '_(dbdata|lnms_data)$' | sort)" = "$before_volumes" ] || fail "volumes differ"

echo "== data"
sums > after.sum; diff before.sum after.sum || fail "files changed"
docker compose logs init | grep -q 'adopted MYSQL_PASSWORD' || fail "init didn't adopt the password"
docker compose logs patchbay | grep -q 'setup code' && fail "patchbay started in setup mode"
[ "$(docker compose exec -T patchbay python -c "
import sqlite3; print(sqlite3.connect('/data/patchbay.db').execute('select canonical from aliases').fetchone()[0])")" = sw1.example.net ] || fail "alias"
[ "$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$web/")" = 200 ] || fail "sign-in mode changed"
[ "$(docker compose exec -T monitor-db sh -c 'exec mariadb -N -ulibrenms -p"$(cat /run/patchbay/engine/db-password)" librenms -e "select x from pb_rehearsal"')" = kept ] || fail "LibreNMS database"
[ "$(docker compose exec -T monitor cat /data/rrd/marker.rrd)" = kept ] || fail "lnms_data"
docker compose exec -T poller python -c "import urllib.request; urllib.request.urlopen('http://librenms:8000/login')" || fail "librenms alias"
docker compose exec -T poller python -c "import urllib.request; urllib.request.urlopen('http://oxidized:8888/')" || fail "oxidized alias"

echo "== back"
docker compose down >/dev/null 2>&1
old up -d >/dev/null 2>&1
for i in $(seq 1 60); do
    [ "$(docker inspect --format '{{.State.Health.Status}}' "$(old ps -q librenms)")" = healthy ] && break
    sleep 5
done
[ "$(old exec -T db sh -c 'exec mariadb -N -u"$MYSQL_USER" -p"$MYSQL_PASSWORD" "$MYSQL_DATABASE" -e "select x from pb_rehearsal"')" = kept ] || fail "go back: LibreNMS database"
[ "$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$web/")" = 200 ] || fail "go back: patchbay"
echo "OK: the database, the key file, data/.env, LibreNMS's database and files, and Oxidized's folder survived the move and the way back"
