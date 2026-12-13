#!/usr/bin/env bash
# Move the public stack of the previous release to the stack file with the
# commands of docs/migration.md, check that the data survived, and go back
# (#343). CI runs it in the stack-migration job of stack-test.yml.
#
#   scripts/rehearse_migration.sh [NEW_TAG]
#
# NEW_TAG (default: ci) is the tag of this checkout's patchbay,
# patchbay-monitor, and patchbay-config-backup images, which the caller builds
# first, as for scripts/stack_ci.sh. The old stack is the previous release's
# own docker-compose.stack.yml (OLD_RELEASE, default: the newest release tag
# before this commit), with its images pinned: patchbay at that release, and
# LibreNMS and Oxidized at the versions the engine images carry. Nothing runs
# from `latest`.
#
# The old file runs patchbay from a moving tag of its own that stands for
# `latest`: it names the old release until the guide's pull, and the new one
# after it, so the way back has to pin the earlier tag, as the guide says.
#
# The move is a real upgrade. Between releases this checkout still carries the
# previous release's number, so the script stamps its patchbay image one minor
# above it (one layer that changes __version__), as the next release will be:
# the first start then takes the pre-upgrade backup, and the way back restores
# it with `patchbay restore --pre-upgrade`.
#
# The script works in a scratch directory whose name is the Compose project, as
# a user's is, takes free host ports, and removes everything it made, volumes
# included. Needs Docker with Compose 2.20.1 or later, and git with the tags.
set -euo pipefail

new=${1:-ci}
here=$(cd "$(dirname "$0")/.." && pwd)
registry=ghcr.io/dsmorgan

step() { printf '\n== %s\n' "$*"; }
fail() { echo "::error::rehearse_migration: $*"; exit 1; }

# --- the two releases ---------------------------------------------------------------------

version_of() { docker run --rm --entrypoint python "$1" -c 'import patchbay; print(patchbay.__version__)'; }
old=${OLD_RELEASE:-$(git -C "$here" describe --tags --abbrev=0 --match 'v[0-9]*.[0-9]*.[0-9]*' HEAD~1 2>/dev/null || true)}
old=${old#v}
[[ "$old" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "no previous release tag (fetch the tags, or set OLD_RELEASE)"
old_file=$(git -C "$here" show "v$old:docker-compose.stack.yml") || fail "v$old has no docker-compose.stack.yml"
for image in patchbay patchbay-monitor patchbay-config-backup; do
    docker image inspect "$registry/$image:$new" > /dev/null 2>&1 || fail "$registry/$image:$new isn't built"
done
newimg=$registry/patchbay:$new
newver=$(version_of "$newimg")
if [ "$newver" = "$old" ]; then
    IFS=. read -r major minor _ <<< "$old"
    newver="$major.$((minor + 1)).0"
    newimg=$registry/patchbay:$new-next
    printf 'FROM %s\nUSER root\nRUN sed -i "s/^__version__ = .*/__version__ = \\"%s\\"/" "$(python -c "import patchbay; print(patchbay.__file__)")"\nUSER 10001:10001\n' \
        "$registry/patchbay:$new" "$newver" | docker build -q -t "$newimg" - > /dev/null
    [ "$(version_of "$newimg")" = "$newver" ] || fail "the stamped image doesn't say $newver"
    new_tag=$new-next
else
    new_tag=$new
fi
# the engines' upstream versions, from the images' FROM lines (tag and digest)
lnms=$(sed -n 's/^FROM \(librenms\/librenms:[^ ]*\).*/\1/p' "$here/images/monitor/Dockerfile")
oxi=$(sed -n 's/^FROM \(oxidized\/oxidized:[^ ]*\).*/\1/p' "$here/images/config-backup/Dockerfile")
[ -n "$lnms" ] && [ -n "$oxi" ] || fail "can't read the engine versions"
echo "old: patchbay $old, $lnms, $oxi (docker-compose.stack.yml of v$old)"
echo "new: patchbay $newver ($newimg), engines $new (compose.yaml of this checkout)"

# --- the scratch install -----------------------------------------------------------------

work=$(mktemp -d)
proj=pbmove$$
moving=$registry/patchbay:rehearse-moving-$$
dir=$work/$proj
mkdir -p "$dir/data" "$dir/oxidized"
cd "$dir"
old() { docker compose -f docker-compose.stack.yml "$@"; }
dc() { docker compose "$@"; }
# a root shell on the directory, for files that belong to uid 10001 or 30000
root() { docker run --rm -v "$dir":/w -w /w debian:12-slim sh -c "$1"; }

cleanup() {
    rc=$?
    if [ "$rc" -ne 0 ]; then
        echo "::group::state at the failure"
        docker ps -a --filter "label=com.docker.compose.project=$proj" || true
        for c in $(docker ps -aq --filter "label=com.docker.compose.project=$proj"); do
            echo "--- $(docker inspect --format '{{.Name}}' "$c")"
            docker logs --tail 60 "$c" 2>&1 || true
        done
        cat check.txt 2>/dev/null || true
        echo "::endgroup::"
    fi
    docker ps -aq --filter "label=com.docker.compose.project=$proj" | xargs -r docker rm -f > /dev/null 2>&1 || true
    docker volume ls -q --filter "label=com.docker.compose.project=$proj" | xargs -r docker volume rm > /dev/null 2>&1 || true
    docker network ls -q --filter "label=com.docker.compose.project=$proj" | xargs -r docker network rm > /dev/null 2>&1 || true
    [ "$new_tag" = "$new" ] || docker image rm "$newimg" > /dev/null 2>&1 || true
    docker image rm "$moving" > /dev/null 2>&1 || true
    docker run --rm -v "$work":/w debian:12-slim rm -rf "/w/$proj" > /dev/null 2>&1 || true
    rm -rf "$work"
    exit "$rc"
}
trap cleanup EXIT

port() { python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])'; }
web=$(port); lnms_port=$(port); oxi_port=$(port)
# the release's file, with its images pinned and free host ports
printf '%s\n' "$old_file" | sed \
    -e "s#ghcr.io/dsmorgan/patchbay:latest#$moving#" \
    -e "s#librenms/librenms:latest#$lnms#" \
    -e "s#oxidized/oxidized:latest#$oxi#" \
    -e "s/\"8113:8080\"/\"$web:8080\"/" -e "s/\"8000:8000\"/\"$lnms_port:8000\"/" \
    -e "s/127.0.0.1:8888:8888/127.0.0.1:$oxi_port:8888/" > docker-compose.stack.yml
! grep -nE '^\s+image: .*:latest' docker-compose.stack.yml || fail "the old file still runs latest"
docker pull -q "ghcr.io/dsmorgan/patchbay:$old" > /dev/null
docker tag "ghcr.io/dsmorgan/patchbay:$old" "$moving"

step "the old install, set up as docker-compose.stack.yml's header says"
printf 'TZ=UTC\nMYSQL_PASSWORD=%s\n' "$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')" > .env
git -C "$here" show "v$old:.env.example" > data/.env
cat > oxidized/config <<'EOF'
# hand-written: the move must keep it as it is
rest: 0.0.0.0:8888
model: ios
username: rehearsal
password: rehearsal
interval: 3600
input:
  default: ssh
output:
  default: git
  git:
    user: oxidized
    email: oxidized@example.net
    repo: /home/oxidized/.config/oxidized/repo/configs.git
source:
  default: csv
  csv:
    file: /home/oxidized/.config/oxidized/router.db
    delimiter: !ruby/regexp /:/
    map:
      name: 0
      ip: 1
      model: 2
EOF
echo "sw1.example.net:198.51.100.1:ios" > oxidized/router.db
mkdir oxidized/repo && echo kept > oxidized/repo/marker
root 'chown -R 10001:10001 data && chmod 700 data && chmod 600 data/.env && chown -R 30000:30000 oxidized'

healthy() {  # FILE-FUNCTION SERVICE
    local id
    id=$("$1" ps -q "$2" 2>/dev/null) && [ -n "$id" ] \
        && [ "$(docker inspect --format '{{.State.Health.Status}}' "$id")" = healthy ]
}
until_ok() {  # SECONDS WHAT COMMAND...
    local limit=$1 what=$2
    local end=$((SECONDS + limit))
    shift 2
    until "$@" > /dev/null 2>&1; do
        [ "$SECONDS" -lt "$end" ] || fail "timed out after ${limit}s waiting for $what"
        sleep 5
    done
}
sql() {  # FILE-FUNCTION SERVICE PASSWORD-EXPRESSION QUERY
    "$1" exec -T "$2" sh -c "exec mariadb -N -ulibrenms -p\"$3\" librenms -e \"$4\"" | tr -d '\r'
}
old_sql() { sql old db '$MYSQL_PASSWORD' "$1"; }
new_sql() { sql dc monitor-db '$(cat /run/patchbay/engine/db-password)' "$1"; }
pb_py() {  # FILE-FUNCTION SERVICE CODE
    "$1" exec -T "$2" python -c "$3" | tr -d '\r'
}
aliases() { pb_py "$1" "$2" "
import sqlite3
c = sqlite3.connect('file:/data/patchbay.db?mode=ro', uri=True)
print(' '.join(r[0] for r in c.execute('select alias from aliases order by alias')))"; }
# the release that the database records, read with this checkout's image
recorded() { docker run --rm --network none -v "$dir/data":/data --entrypoint python "$newimg" -c "
import sqlite3
c = sqlite3.connect('file:/data/patchbay.db?mode=ro', uri=True)
print(c.execute(\"select value from app_state where key = 'db_release'\").fetchone()[0])" | tr -d '\r'; }
sums() { root 'cd data && sha256sum patchbay.key .env && cd ../oxidized && sha256sum config router.db repo/marker'; }

old up -d --quiet-pull 2>&1 | tail -3
until_ok 600 "the old LibreNMS" healthy old librenms
until_ok 240 "the old patchbay" healthy old patchbay
pb_py old patchbay "
import sqlite3; c = sqlite3.connect('/data/patchbay.db')
c.execute(\"insert into aliases(alias, canonical) values('rehearsal-alias', 'sw1.example.net')\"); c.commit()"
old_sql "create table pb_rehearsal(x varchar(20)); insert into pb_rehearsal values ('kept')"
old exec -T librenms sh -c 'mkdir -p /data/rrd && echo kept > /data/rrd/marker.rrd'
[ "$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$web/")" = 200 ] || fail "the old install isn't on sign-in none"
sums > before.sum
echo "seeded: alias, a table in the LibreNMS database, a file in lnms_data, Oxidized's files"

# --- docs/migration.md, layout 2 ----------------------------------------------------------

step "1. the check, with the new image"
set +e
# the check sees the file as a user's: patchbay on `latest`
old config --format json | sed "s#$moving#ghcr.io/dsmorgan/patchbay:latest#" \
    | docker run --rm -i --network none --entrypoint patchbay \
    "$newimg" stack check --dir "$PWD" - > check.txt
rc=$?
set -e
cat check.txt
[ "$rc" = 0 ] || fail "the check exited $rc"
! grep -qF "$(sed -n 's/^MYSQL_PASSWORD=//p' .env)" check.txt || fail "the check printed the password"
envlines=$(sed -n '/^Add to .env:$/,/^$/p' check.txt | sed -n 's/^  \([A-Z_][A-Z_]*=[^ ]*\).*/\1/p')
grep -qx 'PATCHBAY_DATA=./data' <<< "$envlines" || fail "the check's PATCHBAY_DATA"
grep -qx 'PATCHBAY_CONFIGS=./oxidized' <<< "$envlines" || fail "the check's PATCHBAY_CONFIGS"
grep -qx "PATCHBAY_PORT=$web" <<< "$envlines" || fail "the check's PATCHBAY_PORT"
! grep -q '^Save as compose.override.yaml' check.txt || fail "the public stack needs no override"

step "2. the password, the volumes, and the LibreNMS version"
grep -q '^MYSQL_PASSWORD=.' .env || fail "no MYSQL_PASSWORD in .env"
# the line that the guide pastes: VOLS='...' FOLDERS='...' OX_VOLS='...' OX_FOLDERS='...'
line=$(grep -E "^  VOLS='[^']*' FOLDERS='[^']*' OX_VOLS='[^']*' OX_FOLDERS='[^']*'\$" check.txt) \
    || fail "the check printed no VOLS= line"
eval "$line"
[ "$(printf '%s\n' $VOLS | sort | tr '\n' ' ')" = "${proj}_dbdata ${proj}_lnms_data " ] || fail "the volumes are: $VOLS"
[ -z "$FOLDERS" ] && [ -z "$OX_VOLS" ] && [ "$OX_FOLDERS" = ./oxidized ] \
    || fail "the folders are: $FOLDERS / $OX_VOLS / $OX_FOLDERS"
for v in $VOLS; do docker volume inspect "$v" > /dev/null || fail "no volume $v"; done
was=$(old exec -T librenms /opt/librenms/lnms --version | tr -d '\r')
will=$(docker run --rm --entrypoint /opt/librenms/lnms "$registry/patchbay-monitor:$new" --version | tr -d '\r')
echo "LibreNMS: $was -> $will"
[ "$was" = "$will" ] || fail "the old LibreNMS isn't the engine image's"

step "3. back up"
umask 077
old exec -T patchbay patchbay backup /data/backups/
old exec -T db sh -c 'exec mariadb-dump -u"$MYSQL_USER" -p"$MYSQL_PASSWORD" --single-transaction --no-tablespaces "$MYSQL_DATABASE"' \
    | gzip > librenms-before-move.sql.gz
# grep -c reads to the end: a grep -q that stops early fails the pipe
[ "$(gunzip -c librenms-before-move.sql.gz | grep -c 'pb_rehearsal')" -gt 0 ] || fail "the dump hasn't the table"

step "4. the stack file and the .env lines"
[ ! -e compose.yaml ] || fail "compose.yaml exists"
cp "$here/compose.yaml" compose.yaml
{ echo; printf '%s\n' "$envlines"; printf 'PATCHBAY_VERSION=%s\nPATCHBAY_ENGINES=%s\n' "$new_tag" "$new"; } >> .env
dc config -q
newvols=$(dc config --format json | grep -oE '"name": "[^"]+_(dbdata|lnms_data)"' | cut -d'"' -f4)
docker volume inspect $newvols > /dev/null || fail "the new file would use volumes that don't exist: $newvols"
[ "$(printf '%s\n' $newvols | sort)" = "$(printf '%s\n' $VOLS | sort)" ] || fail "the new file names other volumes"
# the guide's `docker compose pull`: here only the images that come from a
# registry; this checkout's images are already on the host
dc pull -q monitor-db monitor-cache
# and the pull moves `latest` to the new release
docker tag "$newimg" "$moving"

step "5. stop the old stack, and copy the volumes cold"
[ -n "$(old ps -q)" ] || fail "the old file sees no running container"
old down -t 120 2>&1 | tail -2
for v in $VOLS $OX_VOLS; do
    docker run --rm -v "$v":/v:ro -v "$PWD":/b debian:12-slim sh -c \
        "umask 077 && tar czf /b/volume-$v-before-move.tgz -C /v . && tar tzf /b/volume-$v-before-move.tgz > /dev/null" \
        || fail "the copy of $v"
done
for f in $FOLDERS $OX_FOLDERS; do
    n="folder-$(printf '%s' "$f" | tr / %)-before-move.tgz"     # the guide's name
    root "umask 077 && tar czf '$n' -C '$(dirname "$f")' '$(basename "$f")' && tar tzf '$n' > /dev/null" \
        || fail "the copy of $f"
done
[ "$(root "stat -c %a volume-${proj}_dbdata-before-move.tgz")" = 600 ] || fail "the copy isn't private"
root "test -s 'folder-.%oxidized-before-move.tgz'" || fail "no copy of Oxidized's folder"

step "6. start the stack file"
started=$SECONDS
dc up -d --pull never 2>&1 | tail -3
for s in patchbay poller monitor-db monitor monitor-poller; do
    until_ok 600 "$s to be healthy" healthy dc "$s"
done
echo "healthy after $((SECONDS - started))s"

step "7. verify"
sums > after.sum
diff before.sum after.sum || fail "the key file, data/.env, or Oxidized's files changed"
grep -q 'adopted MYSQL_PASSWORD' <<< "$(dc logs init)" || fail "init didn't adopt MYSQL_PASSWORD"
! grep -qi 'setup code\|has no password yet' <<< "$(dc logs patchbay)" || fail "patchbay started in setup mode"
[ "$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$web/")" = 200 ] || fail "the sign-in mode changed"
[ "$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$web/ops")" = 200 ] || fail "/ops"
[ "$(aliases dc patchbay)" = rehearsal-alias ] || fail "patchbay's database"
backup=$(root "ls data/backups | grep -E '^pre-upgrade-$old-to-$newver-.*\\.db\$'" || true)
[ -n "$backup" ] || { root 'ls -l data/backups'; fail "no pre-upgrade backup from $old to $newver"; }
echo "the first start wrote $backup"
[ "$(recorded)" = "$newver" ] || fail "the database doesn't record $newver"
[ "$(new_sql 'select x from pb_rehearsal')" = kept ] || fail "the LibreNMS database"
[ "$(dc exec -T monitor cat /data/rrd/marker.rrd | tr -d '\r')" = kept ] || fail "lnms_data"
dc exec -T config-backup test -f /home/oxidized/.config/oxidized/repo/marker || fail "Oxidized's folder"
dc exec -T poller python -c "import urllib.request; urllib.request.urlopen('http://librenms:8000/login', timeout=10)" \
    || fail "the librenms alias"
until_ok 120 "the oxidized alias" dc exec -T poller python -c \
    "import urllib.request; urllib.request.urlopen('http://oxidized:8888/nodes.json', timeout=5)"
published=$(docker ps --filter "label=com.docker.compose.project=$proj" --format '{{.Ports}}' | grep -o -- '->' | wc -l)
[ "$published" -eq 1 ] || fail "the host publishes $published ports, not 1"
echo "volumes: $(docker volume ls -q --filter "label=com.docker.compose.project=$proj" | tr '\n' ' ')"

step "what the move changed after it: a row in each database"
new_sql "insert into pb_rehearsal values ('after')"
pb_py dc patchbay "
import sqlite3; c = sqlite3.connect('/data/patchbay.db')
c.execute(\"insert into aliases(alias, canonical) values('after-move', 'sw1.example.net')\"); c.commit()"

# --- docs/migration.md, Go back: both cases ---------------------------------------------

step "back, 1: restore the pre-upgrade backup with the stack file"
dc stop patchbay poller
dc run --rm --no-deps patchbay patchbay restore --pre-upgrade
dc down 2>&1 | tail -2
mv compose.yaml compose.yaml.off
# the guide's pin of the earlier tag: `latest` is the new release now
sed -i.bak "s#$moving#ghcr.io/dsmorgan/patchbay:$old#" docker-compose.stack.yml
grep -q "ghcr.io/dsmorgan/patchbay:$old" docker-compose.stack.yml || fail "the pin"

step "back, 2: put the volume copies back"
unset VOLS FOLDERS OX_VOLS OX_FOLDERS
eval "$line"                    # a new shell pastes the line again
[ -n "${OX_FOLDERS+x}" ] || fail "the line isn't set"
for v in $VOLS; do              # LibreNMS's only: Oxidized's stays as it is
    docker run --rm -v "$v":/v -v "$PWD":/b:ro debian:12-slim sh -c \
        "tar tzf /b/volume-$v-before-move.tgz > /dev/null && find /v -mindepth 1 -delete && tar xzf /b/volume-$v-before-move.tgz -C /v" \
        || fail "restoring $v"
done

step "back, 3: the old file on $old"
old up -d 2>&1 | tail -3
until_ok 600 "the old LibreNMS" healthy old librenms
until_ok 240 "the old patchbay" healthy old patchbay
[ "$(old_sql 'select x from pb_rehearsal order by x')" = kept ] || fail "go back: the LibreNMS database"
[ "$(aliases old patchbay)" = rehearsal-alias ] || fail "go back: patchbay's database isn't the backup's"
[ "$(recorded)" = "$old" ] || fail "go back: the database doesn't record $old"
[ "$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$web/")" = 200 ] || fail "go back: the sign-in mode"
sums > back.sum
diff before.sum back.sum || fail "go back: the key file, data/.env, or Oxidized's files changed"
echo "OK: $old to $newver and back: patchbay.db, patchbay.key, data/.env, the sign-in mode, LibreNMS's database and files, and Oxidized's folder"
