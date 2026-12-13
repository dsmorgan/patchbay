#!/bin/sh
# patchbay-monitor setup (#350): sets the monitoring engine up for patchbay,
# so nobody opens its UI to make an account or copy a token.
#
#   patchbay-setup setup   the engine's own container, in the background of
#                          the startup script: waits for the engine's API, then
#                          sets the discovery interval, makes the service
#                          account and its API token, and writes the link file
#   patchbay-setup wait    the dispatcher's container, before the engine
#                          starts: waits until the discovery interval is set,
#                          because the dispatcher reads it only when it starts
#
# What it writes, and nothing else (ADR-0007, "Setup by the image"; the list
# in tests/test_read_only.py):
#
#   - the setting service_discovery_frequency = 3600, when the engine's
#     database has no value for it. The engine's default is 21600, 6 hours.
#     A value that an operator saved stays.
#   - an admin account named patchbay, marked by its description. Admin, so
#     the API token may edit devices: patchbay pins devices to their DNS
#     addresses from its first poll. On an install that moved from the public
#     stack, it goes beside the accounts there, and the script never changes
#     or removes another account or another account's token. When any account
#     named `patchbay` exists that isn't one local account with the mark, the
#     script stops and logs the fallback command. Upstream's `user:add` takes
#     the password only as an argument, so the random password shows in the
#     container's process list while that command runs; nothing uses it, and
#     right after the account exists the script sets its password to NULL,
#     which no sign-in accepts (#399). The account works through its token
#     alone.
#   - around that one `user:add` call, the setting password.uncompromised =
#     false, so the engine doesn't send the random password to the public
#     breach check (a range request to Have I Been Pwned). The script puts
#     back the earlier value, or removes the row when there was none, also
#     when the call fails or a stop cuts the script off. Passwords that people
#     set keep the check.
#   - one API token for that account, made when the link file has none or
#     the engine refuses it (HTTP 401). After it writes a new token, it
#     revokes the account's earlier tokens, which nothing reads. A token that
#     works is kept, across restarts and upgrades.
#   - the link file, /run/patchbay/link/monitor.json: written whole to a
#     temporary file, then renamed, owned by patchbay's uid and gid 10001 with
#     mode 0400, in a folder that only root and gid 10001 can open. Its format
#     is in docs/deployment.md ("What the engines share with patchbay").
#
# The token never reaches a log, a process list, or an error message: it
# passes between commands in variables and in files that only root reads and
# that the script removes at once, and the SQL goes in on stdin.
set -eu

link_dir=/run/patchbay/link
link=$link_dir/monitor.json
api=http://localhost:8000/api/v0
address=http://monitor:8000            # the service name, from patchbay's containers
account=patchbay
mark="made by the patchbay stack"      # the account's description: 30 characters at most
reader=10001                           # patchbay's uid and gid
interval=3600
wait_s=5                               # between checks
api_wait_s=1800                        # for the engine's API: a first start migrates
discovery_wait_s=900                   # in the dispatcher, for the setting

breach_set=0                           # 1 while the breach check is off
breach_prior=                          # its saved value: empty when the engine had none

log() { echo "patchbay-setup: $*"; }

fallback() {
    log "to finish by hand, make a token and save it as the LibreNMS source on Settings, address http://monitor:8000:"
    log "  docker compose exec monitor sh -c 'lnms user:add -r admin -p \"\$(head -c 24 /dev/urandom | base64)\" patchbay-manual && lnms api:token-create patchbay-manual'"
}

# sql <statement>: the rows, tab-separated. The statement goes in on stdin and
# the password through the environment, so neither shows in a process list.
sql() {
    if [ -n "${DB_PASSWORD_FILE:-}" ]; then
        pw=$(cat "$DB_PASSWORD_FILE")
    else
        pw=${DB_PASSWORD:-}
    fi
    printf '%s\n' "$1" | MYSQL_PWD=$pw mariadb -N -B -h "${DB_HOST:-monitor-db}" \
        -P "${DB_PORT:-3306}" -u "${DB_USER:-librenms}" "${DB_NAME:-librenms}"
}

# status <token>: the HTTP status of one API read with the token, or 000 when
# nothing answers. An empty token sends no token. The header goes through a
# file, so the token isn't an argument of curl.
status() {
    : > "$work/header"
    [ -z "$1" ] || printf 'X-Auth-Token: %s\n' "$1" > "$work/header"
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 -H "@$work/header" \
        "$api/system" 2>/dev/null || true)
    rm -f "$work/header"
    echo "${code:-000}"
}

# first_line [file]: the first line of an error, without its colors and
# without the SQL that a database error quotes, which can hold a password hash
first_line() {
    cat "$@" | tr -d '\r\033' | sed 's/\[[0-9;]*m//g' | grep -v '^[[:space:]]*$' | head -n 1 \
        | sed 's/ (Connection: .*//' | cut -c 1-200
}

# a token as the engine prints it: <id>|<secret>
token_form='^[0-9]+\|[^[:space:]"\\]+$'
is_token() { printf '%s' "$1" | grep -qE "$token_form"; }

# field <name>: one value of the link file, empty when the file, the field,
# or valid JSON is missing. The engine image carries python3 for its
# dispatcher.
field() {
    [ -f "$link" ] || return 0
    python3 -c '
import json, sys
try:
    v = json.load(open(sys.argv[1])).get(sys.argv[2])
except (OSError, ValueError, AttributeError):
    v = None
print("" if v is None else v)' "$link" "$1" 2>/dev/null || true
}

wait_for_api() {
    end=$(( $(date +%s) + api_wait_s ))
    n=0
    # with no token the API answers 401 once the engine serves it
    until [ "$(status "")" = 401 ]; do
        [ "$(date +%s)" -lt "$end" ] || { log "the engine's API didn't answer in ${api_wait_s}s: nothing set up"; return 1; }
        [ $((n % 24)) -ne 1 ] || log "waiting for the engine's API"
        n=$((n + 1))
        sleep "$wait_s"
    done
}

set_discovery() {
    if ! saved=$(sql "select 1 from config where config_name = 'service_discovery_frequency'"); then
        log "couldn't read the engine's database: the discovery interval is unchanged"
        return 0
    fi
    [ -z "$saved" ] || return 0
    if lnms config:set --no-interaction service_discovery_frequency "$interval" > /dev/null; then
        log "set the discovery interval to one hour (the engine's default is 6 hours)"
    else
        log "couldn't set the discovery interval"
    fi
}

accounts() {
    sql "select user_id, ifnull(auth_type, ''), ifnull(descr, '') from users where username = '$account'"
}

# breach_off: turns the engine's breach check of new passwords off, after it
# saves the value that the database has. Fails, changing nothing, when it
# can't read the value.
breach_off() {
    if ! breach_prior=$(sql "select ifnull(config_value, '') from config where config_name = 'password.uncompromised'"); then
        log "couldn't read the engine's database" >&2
        return 1
    fi
    breach_set=1    # from here on, a stop restores the value
    if ! lnms config:set --no-interaction password.uncompromised false > /dev/null 2>&1; then
        log "couldn't turn off the engine's breach check of new passwords" >&2
        breach_restore
        return 1
    fi
}

# breach_restore: puts the saved value back, once. The traps call it too.
breach_restore() {
    [ "$breach_set" = 1 ] || return 0
    breach_set=0
    if [ -z "$breach_prior" ]; then
        # the engine had no value: its default (on) comes back with no row
        sql "delete from config where config_name = 'password.uncompromised'" > /dev/null \
            && lnms config:clear > /dev/null 2>&1 \
            && return 0
    else
        lnms config:set --no-interaction password.uncompromised "$breach_prior" > /dev/null 2>&1 && return 0
    fi
    log "couldn't restore the setting password.uncompromised: set it back by hand (was ${breach_prior:-unset})" >&2
    return 1
}

# make_account: makes the service account when there is none, then makes its
# password unusable. Fails when the database can't be read or the account
# can't be made. It runs in the script's own shell, not a subshell, so that
# the traps restore the breach setting.
make_account() {
    rows=$(accounts) || { log "couldn't read the engine's database" >&2; return 1; }
    [ -z "$rows" ] || return 0
    # nobody signs in with the password: the account works through its
    # token alone
    password=$(head -c 24 /dev/urandom | base64 | tr -d '\n')
    breach_off || return 1
    made=0
    lnms user:add "$account" -p "$password" -r admin -s "$mark" -l patchbay --no-interaction > "$work/out" 2>&1 && made=1
    breach_restore || true
    password=
    if [ "$made" != 1 ]; then
        log "couldn't make the service account $account: $(first_line "$work/out")" >&2
        rm -f "$work/out"
        return 1
    fi
    rm -f "$work/out"
    log "made the service account $account" >&2
    rows=$(accounts) || { log "couldn't read the engine's database" >&2; return 1; }
    # only the row that was just made: by id and by the mark
    if [ "$(printf '%s\n' "$rows" | grep -c .)" = 1 ] \
            && [ "$(printf '%s\n' "$rows" | cut -f2-)" = "$(printf 'mysql\t%s' "$mark")" ]; then
        id=$(printf '%s\n' "$rows" | cut -f1)
        if sql "update users set password = null where user_id = $id and username = '$account' and auth_type = 'mysql' and descr = '$mark'" > /dev/null; then
            log "made the password of $account unusable: the account signs in with its token alone" >&2
        else
            log "couldn't make the password of $account unusable: nothing uses it" >&2
        fi
    fi
}

# account: prints the service account's user id. Fails, changing nothing,
# when an account with the name isn't the one local account that the stack
# made, or when the database can't be read. LibreNMS finds an account for a
# token by its name alone, so any other account with the name, local or not,
# stops the script.
account() {
    rows=$(accounts) || { log "couldn't read the engine's database" >&2; return 1; }
    if [ "$(printf '%s\n' "$rows" | grep -c .)" != 1 ] \
            || [ "$(printf '%s\n' "$rows" | cut -f2-)" != "$(printf 'mysql\t%s' "$mark")" ]; then
        log "an account named $account exists that the stack didn't make: left as it is, and no token made" >&2
        return 1
    fi
    printf '%s\n' "$rows" | cut -f1
}

write_link() { # write_link <token> <created>
    tmp=$link_dir/.monitor.json.$$
    (
        umask 077
        printf '{\n  "format": 1,\n  "role": "monitor",\n  "engine": "librenms",\n  "address": "%s",\n  "account": "%s",\n  "token_id": %s,\n  "token": "%s",\n  "created": "%s"\n}\n' \
            "$address" "$account" "${1%%|*}" "$1" "$2" > "$tmp"
    )
    chown "$reader:$reader" "$tmp" && chmod 0400 "$tmp" && mv -f "$tmp" "$link" || {
        rm -f "$tmp"
        log "couldn't write $link"
        return 1
    }
}

# new_token <uid>: make a token, check that the engine takes it, write the
# link file, then revoke the account's other tokens
new_token() {
    now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    if ! lnms api:token-create "$account" --name "patchbay $now" > "$work/out" 2>&1; then
        # a failed command printed no token; drop any token-shaped line anyway
        log "couldn't make an API token: $(grep -vE '[0-9]+\|[^[:space:]]{16,}' "$work/out" | first_line)"
        return 1
    fi
    token=$(tr -d '\r' < "$work/out" | grep -E "$token_form" | head -n 1 || true)
    rm -f "$work/out"
    if ! is_token "$token"; then
        log "the engine printed no API token in the form <id>|<secret>: revoking what it made"
        for id in $(sql "select id from personal_access_tokens where tokenable_id = $1 and tokenable_type like '%User' and name = 'patchbay $now'" || true); do
            lnms api:token-revoke "$account" "$id" > /dev/null 2>&1 || true
        done
        return 1
    fi
    owner=$(sql "select tokenable_id from personal_access_tokens where id = ${token%%|*}" || true)
    if [ "$owner" != "$1" ]; then
        # LibreNMS finds the account by name, and another one took the name
        # since the check: take back the token that the script just made
        log "the engine gave the new token (id ${token%%|*}) to another account: revoking it"
        lnms api:token-revoke "$account" "${token%%|*}" > /dev/null 2>&1 || true
        return 1
    fi
    code=$(status "$token")
    if [ "$code" != 200 ]; then
        log "the engine refused its new token (HTTP $code): revoking it"
        lnms api:token-revoke "$account" "${token%%|*}" > /dev/null 2>&1 || true
        return 1
    fi
    write_link "$token" "$now" || return 1
    log "made an API token (id ${token%%|*}) and wrote it to $link"
    for id in $(sql "select id from personal_access_tokens where tokenable_id = $1 and tokenable_type like '%User' and id <> ${token%%|*}" || true); do
        if lnms api:token-revoke "$account" "$id" > /dev/null 2>&1; then
            log "revoked the service account's earlier token (id $id)"
        fi
    done
}

setup() {
    if [ ! -d "$link_dir" ]; then
        log "no link volume at $link_dir: nothing to set up"
        return 0
    fi
    # one setup at a time, also across containers: the lock is on the shared
    # folder itself, so it adds no file
    exec 9< "$link_dir"
    if ! flock -n 9; then
        log "another setup is running"
        return 0
    fi
    work=$(mktemp -d)
    trap 'breach_restore || true; rm -rf "$work"' EXIT
    trap 'breach_restore || true; rm -rf "$work"; exit 143' TERM INT HUP
    # only root and patchbay's group open the folder
    if ! { chown "0:$reader" "$link_dir" && chmod 0750 "$link_dir"; }; then
        log "couldn't set the owner and mode of $link_dir: run the setup as root"
        fallback
        return 1
    fi
    rm -f "$link_dir"/.monitor.json.*    # a write that a stop cut off

    wait_for_api || { fallback; return 1; }
    set_discovery
    make_account || { fallback; return 1; }
    uid=$(account) || { fallback; return 1; }

    token=$(field token)
    if [ -n "$token" ] && is_token "$token"; then
        code=$(status "$token")
        case "$code" in
            200)
                created=$(field created)
                # an older layout of the same token: write it again, same token
                if [ "$(field address)" != "$address" ] || [ "$(field format)" != 1 ] || [ -z "$created" ] \
                        || [ "$(stat -c '%u %g %a' "$link")" != "$reader $reader 400" ]; then
                    write_link "$token" "${created:-$(date -u +%Y-%m-%dT%H:%M:%SZ)}" || return 1
                    log "rewrote $link with the same token"
                fi
                log "the API token works (id ${token%%|*}): nothing to change"
                return 0 ;;
            401)
                log "the engine refuses the saved token (id ${token%%|*}): making a new one" ;;
            *)
                log "couldn't check the saved token (HTTP $code): kept it; the next start checks again"
                return 0 ;;
        esac
    fi
    new_token "$uid" || { fallback; return 1; }
}

wait_discovery() {
    # without the link volume the engine sets nothing up: nothing to wait for
    [ -d "$link_dir" ] || return 0
    trap 'kill "$sleeper" 2>/dev/null; exit 0' TERM INT
    sleeper=0
    end=$(( $(date +%s) + discovery_wait_s ))
    n=0
    until [ -n "$(sql "select 1 from config where config_name = 'service_discovery_frequency'" 2>/dev/null)" ]; do
        if [ "$(date +%s)" -ge "$end" ]; then
            log "the discovery interval isn't set after ${discovery_wait_s}s: starting with the engine's default"
            return 0
        fi
        [ "$n" -ne 0 ] || log "waiting for the monitoring engine to set its discovery interval"
        n=$((n + 1))
        sleep "$wait_s" &
        sleeper=$!
        wait "$sleeper" || true
    done
    trap - TERM INT
}

case "${1:-}" in
    setup) setup ;;
    wait) wait_discovery ;;
    *) echo "usage: $0 setup|wait" >&2; exit 2 ;;
esac
