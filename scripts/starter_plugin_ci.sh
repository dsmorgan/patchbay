#!/usr/bin/env bash
# The starter plugin (#653), from a copy of its folder to devices in patchbay,
# the way its README and the install guides say:
#
# 1. Its tests run on a copy of the folder, with patchbay installed.
# 2. A patchbay image builds from this checkout, and builds the plugin's wheel.
# 3. patchbay starts with the wheel folder mounted at /plugins, installing it
#    offline at startup, and sign-in on. The made-up server starts beside it,
#    and the plugin's settings go in through the routes that Settings uses: the
#    connection test, a save, a poll, and a command run with exec. The devices
#    appear, and the token is in no log, page, or database file.
# 4. The starter plugin's Dockerfile builds an image with the plugin baked in.
#
#   scripts/starter_plugin_ci.sh docker|podman [BASE_TAG]
#
# BASE_TAG names an image ghcr.io/dsmorgan/patchbay:BASE_TAG that the engine
# already has; without it, the script builds one and removes it at the end.
# Docker must build with its own builder, which sees the local base image: after
# `docker buildx create --use`, set BUILDX_BUILDER=default (CI does).
# PORT is the host port (default 8765). It needs uv, curl, and python3, and
# with docker, Compose. It removes only what it made, by name.
set -Eeuo pipefail

engine=${1:?usage: $0 docker|podman [BASE_TAG]}
case "$engine" in docker | podman) ;; *) echo "usage: $0 docker|podman [BASE_TAG]" >&2; exit 2 ;; esac
here=$(cd "$(dirname "$0")/.." && pwd)
run=pbstarter-$$
tag=${2:-$run}
port=${PORT:-8765}
base=http://127.0.0.1:$port
server=$run-server
work=$(mktemp -d)
plugin=$work/patchbay-starter
jar=$work/cookies
password=ci-starter-password
token=FAKE-starter-$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
# the caller's own stack settings must not reach compose.yaml
unset PATCHBAY_DATA PATCHBAY_SHARE MYSQL_PASSWORD TZ COMPOSE_FILE
export PATCHBAY_VERSION=$tag PATCHBAY_PORT=$port PATCHBAY_BIND=127.0.0.1 COMPOSE_PROJECT_NAME=$run

step() { echo; echo "== $*"; }
fail() { echo "::error::$*" >&2; exit 1; }
hide() { sed "s/$token/<THE TOKEN>/g"; }
compose() { (cd "$work" && docker compose "$@"); }

logs() {
    if [ "$engine" = docker ]; then
        compose logs --no-color 2>&1
        docker logs "$server" 2>&1
    else
        podman logs "$run-web" 2>&1
        podman logs "$server" 2>&1
    fi
}

in_web() {  # a command in patchbay's container, with standard input
    if [ "$engine" = docker ]; then
        docker exec -i "$(compose ps -q patchbay)" "$@"
    else
        podman exec -i "$run-web" "$@"
    fi
}

cleanup() {
    rc=$?
    set +e
    trap - ERR
    [ "$rc" -eq 0 ] || { echo "== logs"; logs | tail -80 | hide; }
    "$engine" rm -f "$server" > /dev/null 2>&1
    if [ "$engine" = docker ]; then
        [ -f "$work/compose.yaml" ] && compose down -v > /dev/null 2>&1
    else
        podman rm -f "$run-web" > /dev/null 2>&1
        podman volume rm "$run-data" > /dev/null 2>&1
        podman network rm "$run" > /dev/null 2>&1
    fi
    [ -n "${built:-}" ] && "$engine" image rm "ghcr.io/dsmorgan/patchbay:$tag" > /dev/null 2>&1
    [ -n "${plugin_image:-}" ] && "$engine" image rm "$plugin_image" > /dev/null 2>&1
    rm -rf "$work"
    exit "$rc"
}
trap 'echo "::error::failed at line $LINENO" >&2' ERR
trap cleanup EXIT

step "copy the folder out, and run its tests with patchbay installed"
cp -R "$here/examples/starter-plugin" "$plugin"
find "$plugin" \( -name .venv -o -name __pycache__ -o -name .pytest_cache \) -prune -exec rm -rf {} +
if [ "$engine" = docker ]; then     # once is enough
    uv venv -q "$work/venv"
    uv pip install -q --python "$work/venv/bin/python" "$here" "${plugin}[test]"
    (cd "$plugin" && "$work/venv/bin/python" -m pytest -q -p no:cacheprovider)
    find "$plugin" \( -name __pycache__ -o -name '*.egg-info' \) -prune -exec rm -rf {} +
fi

if [ $# -lt 2 ]; then
    step "build patchbay from this checkout"
    built=1
    "$engine" build -q -t "ghcr.io/dsmorgan/patchbay:$tag" "$here"
fi

step "build a wheel from the plugin folder, with patchbay's image"
mkdir -p "$work/plugins"
if [ "$engine" = docker ]; then
    docker run --rm --user "$(id -u):$(id -g)" \
        -v "$plugin:/src:ro" -v "$work/plugins:/out" \
        --entrypoint sh "ghcr.io/dsmorgan/patchbay:$tag" \
        -c 'cp -R /src /tmp/src && uv build --no-cache --wheel -o /out /tmp/src'
else
    podman run --rm --userns=keep-id:uid=10001,gid=10001 \
        -v "$plugin:/src:ro,z" -v "$work/plugins:/out:z" \
        --entrypoint sh "ghcr.io/dsmorgan/patchbay:$tag" \
        -c 'cp -R /src /tmp/src && uv build --no-cache --wheel -o /out /tmp/src'
fi
ls "$work/plugins"/*.whl > /dev/null || fail "no wheel built from the plugin folder"
cp "$plugin/made_up_server.py" "$work/plugins/made_up_server.py"

step "start patchbay with the wheels mounted at /plugins"
if [ "$engine" = docker ]; then
    # patchbay alone, with the guide's own override lines, and the wheels as
    # plugins/ beside it, as the README says
    cp "$here/compose.app.yaml" "$work/compose.yaml"
    awk '/^### Install a plugin$/ { in_part = 1 } in_part && /^ *```yaml$/ { grab = 1; match($0, /^ */); cut = RLENGTH; next }
         grab && /^ *```$/ { exit } grab { print substr($0, cut + 1) }' \
        "$here/docs/deployment.md" > "$work/compose.override.yaml"
    grep -q './plugins:/plugins:ro' "$work/compose.override.yaml" \
        || fail "no plugins mount under Install a plugin in docs/deployment.md"
    compose up -d
else
    # plain containers in place of the units, with the same mount the Podman
    # guide's drop-ins add
    podman network create "$run" > /dev/null
    # PATCHBAY_STACK as the units set it: a new install then asks for a password
    podman run -d --name "$run-web" --network "$run" -p "127.0.0.1:$port:8080" -e PATCHBAY_STACK=2 \
        -v "$run-data:/data" \
        -v "$work/plugins:/plugins:ro,z" \
        "ghcr.io/dsmorgan/patchbay:$tag" > /dev/null
fi

step "start the made-up server"
if [ "$engine" = docker ]; then
    # the README's command, so that the two can't drift
    command=$(awk '/^## Install it with Docker$/ { in_part = 1 } in_part && /^docker compose run / { grab = 1 }
                   grab && /^```$/ { exit } grab { print }' "$plugin/README.md")
    [ -n "$command" ] || fail "no 'docker compose run' in the README"
    (cd "$work" && bash -euo pipefail -c "${command//starter-server/$server} --token $token" > /dev/null)
else
    podman run -d --name "$server" --network "$run" \
        -v "$plugin/made_up_server.py:/srv/made_up_server.py:ro,z" \
        --entrypoint python "ghcr.io/dsmorgan/patchbay:$tag" \
        /srv/made_up_server.py --host 0.0.0.0 --token "$token" > /dev/null
fi

get() { curl -sS --max-time 30 -b "$jar" "$base$1"; }
status() { curl -sS --max-time 30 -o /dev/null -w '%{http_code}' -b "$jar" "$base$1"; }
form() { curl -sS --max-time 30 -o /dev/null -w '%{http_code}' -c "$jar" -b "$jar" -H "Origin: $base" -d "$2" "$base$1"; }
# settings PATH TOKEN: what the form on Settings sends
settings() {
    printf '{"source":"starter","id":"","inputs":{"own.address":"http://%s:8000","own.token":"%s","own.clients":"on"}}' \
        "$server" "$2" |
        curl -sS --max-time 60 -b "$jar" -H "Origin: $base" -H 'Content-Type: application/json' \
            --data-binary @- "$base$1"
}

step "set a password, which turns sign-in on"
for _ in $(seq 60); do
    [ "$(curl -s -o /dev/null -w '%{http_code}' "$base/healthz")" = 200 ] && break
    sleep 2
done
code=
for _ in $(seq 30); do
    code=$(logs | sed -n 's/.*enter the setup code \([A-Z0-9-]*\).*/\1/p' | tail -1)
    [ -n "$code" ] && break
    sleep 2
done
[ -n "$code" ] || fail "no setup code in patchbay's log"
[ "$(form /setup "code=$code&password=$password&again=$password")" = 303 ] || fail "setup failed"
[ "$(status /settings/sources)" = 200 ] || fail "the password didn't sign in"
[ "$(curl -s -o /dev/null -w '%{http_code}' "$base/ops")" != 200 ] || fail "sign-in isn't on"
# has PATH TEXT: the whole page first, then the search. `get | grep -q` would end
# at the first match, and curl's write to the closed pipe fails the line
has() { local body; body=$(get "$1") && grep -qF -- "$2" <<< "$body"; }
has /settings/sources '<template data-kind="starter"' || fail "Settings doesn't offer the plugin"

step "the connection test"
# every answer and output goes into this file, which is searched for the token below
keep() { printf '%s\n' "$1" >> "$work/seen.answers"; }
answer=$(settings /settings/source/test FAKE-wrong-token)
keep "$answer"
echo "$answer" | hide
grep -q '"connected":false' <<< "$answer" && grep -q 'HTTP 401' <<< "$answer" \
    || fail "a wrong token wasn't refused"
answer=$(settings /settings/source/test "$token")
keep "$answer"
echo "$answer" | hide
grep -q '"connected":true' <<< "$answer" || fail "the connection test failed"

step "save the settings, and poll"
answer=$(settings /settings/source "$token")
keep "$answer"
grep -q '"ok":true' <<< "$answer" || fail "the save failed: $(hide <<< "$answer")"
answer=$(curl -sS --max-time 60 -b "$jar" -H "Origin: $base" -X POST "$base/ops/poll?source=starter")
keep "$answer"
echo "$answer" | hide
grep -q '3 devices, 2 clients' <<< "$answer" || fail "the poll didn't read the server"
for device in starter-sw1 starter-ap1 starter-ap2; do
    [ "$(status "/device/$device")" = 200 ] || fail "no page for $device"
done
has /topology starter-ap2 || fail "the map lacks starter-ap2"
has /clients starter-laptop || fail "the clients page lacks starter-laptop"
step "a command run with exec sees the plugin too"
set +e
answer=$(in_web patchbay poll --source starter 2>&1)
rc=$?
set -e
echo "poll exit code: $rc"
echo "$answer"
keep "$answer"
diag=$(in_web python -c 'import sys; from importlib.metadata import entry_points; from patchbay.collectors import all_collectors; print("sys.path =", sys.path); print("collectors =", sorted(all_collectors())); print("entry points =", sorted(e.name for e in entry_points(group="patchbay.collectors")))' 2>&1) || true
echo "$diag"
keep "$diag"
[ "$rc" -eq 0 ] || fail "exec poll exited $rc: $(hide <<< "$answer")"
grep -q '3 devices, 2 clients' <<< "$answer" \
    || fail "exec didn't see the plugin: $(hide <<< "$answer")"
if [ "$engine" = docker ]; then
    step "the poller has the plugin too"
    answer=$(docker exec -i "$(compose ps -q poller)" patchbay poll --source starter 2>&1) \
        || fail "$(hide <<< "$answer")"
    keep "$answer"
    grep -q '3 devices, 2 clients' <<< "$answer" || fail "the poller didn't poll: $(hide <<< "$answer")"
fi

step "the token is in no log, answer, page, or database file"
logs > "$work/seen.logs"
for page in / /ops '/ops?tab=collect' /settings/sources /settings/file /settings/export/settings.toml \
    /ops/support-bundle /topology /clients /device/starter-ap1 /alerts /configs /api/freshness; do
    [ "$(status "$page")" = 200 ] || fail "$page didn't answer 200"
    echo "-- $page"
    get "$page"
done > "$work/seen.pages"
grep -q 'name = "starter"\|source = "starter"' "$work/seen.pages" || fail "the pages that were searched lack the source"
for seen in "$work/seen.logs" "$work/seen.answers" "$work/seen.pages"; do
    ! grep -qF "$token" "$seen" || fail "the token is in ${seen##*.}: $(grep -F "$token" "$seen" | head -3 | hide)"
done
printf %s "$token" | in_web sh -c 'cat > /tmp/find && test -s /data/patchbay.db && ! grep -qaF -f /tmp/find /data/patchbay.db*; r=$?; rm /tmp/find; exit $r' \
    || fail "the token is in the database as text"

step "the same plugin baked into an image"
plugin_image=$run-image
if [ "$engine" = docker ]; then
    docker build -q -t "$plugin_image" -f "$plugin/Dockerfile" \
        --build-arg "PATCHBAY_IMAGE=ghcr.io/dsmorgan/patchbay:$tag" "$plugin"
    docker run --rm --entrypoint python "$plugin_image" -c \
        "from importlib.metadata import entry_points; assert any(ep.name == 'starter' for ep in entry_points(group='patchbay.collectors'))"
else
    podman build -q -t "$plugin_image" -f "$plugin/Dockerfile" \
        --build-arg "PATCHBAY_IMAGE=ghcr.io/dsmorgan/patchbay:$tag" "$plugin"
    podman run --rm --entrypoint python "$plugin_image" -c \
        "from importlib.metadata import entry_points; assert any(ep.name == 'starter' for ep in entry_points(group='patchbay.collectors'))"
fi

echo
echo "The starter plugin works with $engine."
