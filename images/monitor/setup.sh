#!/bin/sh
# patchbay-monitor setup (#350): sets the monitoring engine up for patchbay,
# so nobody opens its UI to make an account or copy a token.
#
#   patchbay-setup setup   waits for the engine's API, then sets the
#                          discovery interval, makes the service account and
#                          its API token, and writes the link file
#   patchbay-setup start   the engine's own container, in the background of
#                          the startup script: setup, then serves rotation
#                          requests for the API token (#353) and changes of
#                          an SNMP credential that devices use (#415), or of
#                          the credential that one device uses (#748)
#   patchbay-setup rotate-token
#                          one step of the API token's rotation, at once
#   patchbay-setup rotate-snmp
#                          one step of an SNMP credential's change, at once
#   patchbay-setup rotate-db --at-start
#                          the engine's own container, before upstream starts:
#                          changes the database password when patchbay asked
#                          for it, or finishes a change that a stop cut off
#   patchbay-setup wait    the dispatcher's container, before the engine
#                          starts: waits for a password change under way, and
#                          until the discovery interval is set, because the
#                          dispatcher reads both only when it starts
#   patchbay-setup watch   the dispatcher's container, beside upstream:
#                          restarts the container when the password changes
#   patchbay-setup check-db
#                          whether the engine's database takes the password
#                          file (#404); `start` runs it first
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
#     revokes the account's earlier tokens, which nothing reads, unless a
#     token rotation waits for patchbay's acknowledgment: that rotation
#     revokes them then. A token that works is kept, across restarts and upgrades.
#   - the link file, /run/patchbay/link/monitor.json: written whole to a
#     temporary file, then renamed, owned by patchbay's uid and gid 10001 with
#     mode 0400, in a folder that only root and gid 10001 can open. Its format
#     is in docs/deployment.md ("What the engines share with patchbay").
#   - when patchbay asks for it (#353): a new API token, written to the link
#     file, and the revocation of the account's other tokens once patchbay's
#     poller has polled with the new one; the engine's own database password,
#     with SET PASSWORD (rotate-db.php), and the password file in
#     engine-secrets; a state file for each rotation in the link folder,
#     with the link file's owner and mode; and, at a start, the removal of
#     upstream's cached config when it is older than the password file,
#     because it holds the old password.
#   - when patchbay asks for it (#415): the secret of an SNMP credential for
#     the devices that use it, through LibreNMS's own models (rotate-snmp.php),
#     after each device answered over SNMP with the new secret; a state file
#     in the link folder, with the link file's owner and mode; and the
#     removal of the request, the one file that holds a secret, once the
#     state file says how it ended. In the same way (#748), another SNMP
#     credential for one device.
#   - at a start, the owner and mode of the requests folder, when they aren't
#     patchbay's (#671): the folder itself, never anything in it.
#   - at a start, when the engine's database refuses the password file
#     (#404): a state file in the link folder that says so, with the link
#     file's owner and mode, which the next start that signs in removes. The
#     script changes no password for it and keeps no other password: **Ops**
#     shows the command that sets the database's password to the file's.
#
# The token never reaches a log, a process list, or an error message: it
# passes between commands in variables and in files that only root reads and
# that the script removes at once, and the SQL goes in on stdin. An SNMP
# secret goes from the request file straight to rotate-snmp.php's stdin.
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
requests_dir=/run/patchbay/requests    # what patchbay asks (#353); only an SNMP request goes from here
mounts=/proc/self/mountinfo            # which volumes this container has, and how
serve_s=10                             # between looks at the requests folder
db_wait_s=120                          # at a start, for the engine's database
rotate_wait_s=180                      # in the dispatcher, for a password change under way
watch_s=15                             # in the dispatcher, between looks at the password file
halt=/run/s6/basedir/bin/halt          # stops the container; its restart policy starts it again
rotate_php=/usr/local/lib/patchbay/rotate-db.php
snmp_php=/usr/local/lib/patchbay/rotate-snmp.php
snmp_fresh_s=900                       # an SNMP request older than this never applies (#415)
snmp_give_up_s=3600                    # a change that never finishes ends as failed after this
requester=10001                        # patchbay's uid and gid: the owner of the requests folder, and of an SNMP request
db_state=$link_dir/monitor-db-state.json     # the database refuses the password file (#404)
config_cache=/opt/librenms/bootstrap/cache/config.php  # upstream's cached config, with the password

breach_set=0                           # 1 while the breach check is off
breach_prior=                          # its saved value: empty when the engine had none

log() { echo "patchbay-setup: $*"; }

fallback() {
    # podman sets container=podman in every container it runs
    if [ "${container:-}" = podman ]; then
        run="podman exec patchbay-monitor"
    else
        run="docker compose exec monitor"
    fi
    log "to finish by hand, make a token and save it as the LibreNMS source on Settings, address http://monitor:8000:"
    log "  $run sh -c 'lnms user:add -r admin -p \"\$(head -c 24 /dev/urandom | base64)\" patchbay-manual && lnms api:token-create patchbay-manual'"
}

# ensure_link_dir: the link folder is root's, group 10001, mode 0750: only
# root and patchbay's group open it. A new named volume's first mount can
# leave it as another owner (a container that mounts it read-only, under
# Podman, can win that race), so every look at or write to the link sets it
# again and says so when it had to (#438). Fails when it can't.
ensure_link_dir() {
    was=$(stat -c '%u %g %a' "$link_dir" 2>/dev/null || echo unknown)
    [ "$was" != "0 $reader 750" ] || return 0
    if chown "0:$reader" "$link_dir" && chmod 0750 "$link_dir"; then
        log "set the owner and mode of $link_dir to 0:$reader, 0750 (it was: $was)"
    else
        log "couldn't set the owner and mode of $link_dir (it is: $was): run the setup as root"
        return 1
    fi
}

# requests_mount: how the requests volume is mounted here, "rw" or "ro", or
# nothing when it isn't. The image has the folder either way (#671), so the
# folder alone says nothing.
requests_mount() {
    awk -v dir="$requests_dir" '$5 == dir { split($6, o, ","); how = o[1] } END { print how }' "$mounts" 2>/dev/null || true
}

# ensure_requests_dir: the requests folder is patchbay's, uid and gid 10001,
# mode 0700, or patchbay can't ask for anything. Podman 5 can give an empty
# volume to root when an image without the folder mounts it (#671), so each
# start of the engine sets it again, and says so when it had to. patchbay
# writes what is in the folder, so this changes the folder alone, never a name
# in it. patchbay can't put a link in the folder's place: the folder is a
# mount point in this container's own /run/patchbay, which is root's. The
# check for a link is for a hand-made mount. An older stack file mounts the
# volume read-only: then this only says what is wrong. Five digits, because GNU
# chmod keeps a folder's setuid and setgid bits with four.
ensure_requests_dir() {
    how=$(requests_mount)
    [ -n "$how" ] && [ ! -L "$requests_dir" ] && [ -d "$requests_dir" ] || return 0
    was=$(stat -c '%u %g %a' "$requests_dir" 2>/dev/null || echo unknown)
    [ "$was" != "$requester $requester 700" ] || return 0
    if [ "$how" != rw ]; then
        log "$requests_dir isn't patchbay's alone (it is: $was), and this container mounts it read-only: refresh the stack file"
    elif chmod 00700 "$requests_dir" && chown -h "$requester:$requester" "$requests_dir"; then
        log "set the owner and mode of $requests_dir to $requester:$requester, 0700 (it was: $was)"
    else
        log "couldn't set the owner and mode of $requests_dir (it is: $was): patchbay can't ask for a rotation"
    fi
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
    ensure_link_dir || return 1
    tmp=$link_dir/.monitor.json.$$
    (
        umask 077
        printf '{\n  "format": 1,\n  "role": "monitor",\n  "engine": "librenms",\n  "address": "%s",\n  "account": "%s",\n  "token_id": %s,\n  "token": "%s",\n  "created": "%s"\n}\n' \
            "$address" "$account" "${1%%|*}" "$1" "$2" > "$tmp"
    ) && chown "$reader:$reader" "$tmp" && chmod 0400 "$tmp" && mv -f "$tmp" "$link" || {
        rm -f "$tmp"
        log "couldn't write $link"
        return 1
    }
}

# new_token <uid>: make a token, check that the engine takes it, write the
# link file, then revoke the account's other tokens
new_token() {
    make_token "$1" || return 1
    # while a token rotation waits for patchbay's acknowledgment (#353), the
    # rotation revokes the account's other tokens once it has that: they are
    # the ones it still depends on (#406)
    # shellcheck disable=SC2046
    set -- "$1" $(jread state "$link_dir/monitor-token-state.json" monitor-token) - - -
    # only a live request backs a waiting state: with no request, or another
    # nonce, nothing waits for an acknowledgment, and setup revokes as before
    want=$(jread request "$requests_dir/monitor-token.json" monitor-token)
    if [ "$3" = waiting ] && [ -n "$want" ] && [ "$want" = "$2" ]; then
        log "a token rotation waits for patchbay's acknowledgment: the earlier tokens stay until then"
        return 0
    fi
    revoke_others "$1" "${token%%|*}"
}

# make_token <uid>: make a token, check that the engine takes it, and write
# the link file. The account's other tokens stay. Leaves the token in $token.
make_token() {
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
}

# revoke_others <uid> <id>: revoke every token of the account but <id>
revoke_others() {
    for id in $(sql "select id from personal_access_tokens where tokenable_id = $1 and tokenable_type like '%User' and id <> $2" || true); do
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
    if ! ensure_link_dir; then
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
                ensure_link_dir || return 1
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
    trap '[ "$sleeper" = 0 ] || kill "$sleeper" 2>/dev/null || true; exit 0' TERM INT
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

# --- rotation from Ops (#353) ------------------------------------------------
#
# patchbay asks for a rotation with a request file in the requests volume,
# which it writes and this script reads, as root; it removes only an SNMP one. The
# script says how a rotation went in a state file in the link volume, which
# patchbay reads. The formats are in docs/deployment.md ("What the engines
# share with patchbay").
#
# The API token: `serve` looks at the folder every few seconds. It makes a new
# token, checks it, and writes it to the link file; the old one keeps working.
# Once patchbay's poller has polled with the new token, it writes its id to
# the acknowledgment file, and only then does the script revoke the account's
# other tokens. A stop at any step leaves the link file with a token that
# works, and the next start carries on from the state file.
#
# The database password: `rotate-db` runs at the start of the engine's
# container, before upstream's scripts read the password file. It writes the
# new password beside the file as db-password.next, changes the password on
# a connection that stays open until a new connection with the new password
# works (or sets the old one back), and then renames db-password.next over
# db-password. A start after a stop at any step finds which of the two files
# the database takes and keeps that one. `serve` marks a request as waiting
# for a start in its state file; the dispatcher's container waits while a
# change waits or is under way, and `watch` restarts it when the file changes
# under it, so it never keeps a password that no longer works.

# jread <what> <file> [<kind> [<owner>]]: one checked value of a JSON file, or
# nothing. The file is opened once, without following a link and without
# blocking, and every check is on that descriptor: a regular file of at most
# 4 KiB, holding a format-1 object; nothing of its content but a checked value
# leaves this function. <what>:
#   request   the nonce of a request for <kind>
#   ack       the token id that patchbay's poller acknowledged
#   state     "<nonce> <state> <token_id>" of this script's state file for
#             <kind>, with - for a value that isn't there
#   dbstate   "refused" when the state file of a database that refuses the
#             password file (#404) says so; nothing otherwise
#   snmp      a request to change an SNMP credential (#415), at most 256 KiB,
#             which <owner> owns with mode 0600: "ok <nonce> <age in seconds>"
#             and, after the age, "assign" for one that gives one device
#             another credential (#748), else "secret"; and,
#             on a second line, the whole request, every field checked,
#             for rotate-snmp.php, which never opens the file; "bad <nonce>"
#             for one whose fields fail a check; nothing for any other file
jread() {
    python3 -I - "$@" 2>/dev/null <<'PY' || true
import calendar, ipaddress, json, os, re, stat, sys, time

what, path = sys.argv[1], sys.argv[2]
kind = sys.argv[3] if len(sys.argv) > 3 else ""
limit = 262144 if what == "snmp" else 4096
try:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
except OSError:
    sys.exit(0)
with os.fdopen(fd, "rb") as f:
    st = os.fstat(f.fileno())
    if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
        sys.exit(0)
    if what == "snmp" and (len(sys.argv) < 5 or str(st.st_uid) != sys.argv[4]
                           or stat.S_IMODE(st.st_mode) != 0o600):
        sys.exit(0)
    raw = f.read(limit + 1)
    if len(raw) > limit:
        sys.exit(0)

def unique(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("a key repeats")
    return dict(pairs)

try:
    d = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
except ValueError:
    sys.exit(0)

def number(v):
    return type(v) is int and 0 < v < 2 ** 53

if not isinstance(d, dict) or d.get("format") != 1 or type(d.get("format")) is not int:
    sys.exit(0)
nonce = d.get("nonce")
good_nonce = isinstance(nonce, str) and re.fullmatch(r"[0-9a-f]{32}", nonce) is not None
if what == "request":
    when = d.get("requested")
    if d.get("rotate") == kind and good_nonce and isinstance(when, str) \
            and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", when):
        print(nonce)
elif what == "ack":
    if number(d.get("token_id")):
        print(d["token_id"])
elif what == "state":
    states = ("in-progress", "waiting", "done", "failed")
    if d.get("rotate") == kind and good_nonce and d.get("state") in states:
        tid = d.get("token_id")
        print(nonce, d["state"], tid if number(tid) else "-")
elif what == "dbstate":
    if d.get("state") == "refused":
        print("refused")
elif what == "snmp":
    when = d.get("requested")
    if d.get("rotate") != kind or not good_nonce:
        sys.exit(0)

    def bad():
        print("bad", nonce)
        sys.exit(0)

    if not isinstance(when, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", when):
        bad()

    def text(v, most, least=1):
        return isinstance(v, str) and least <= len(v) <= most and v.isprintable()

    # `assign` in place of `snmp` (#748): an engine from before it finds no
    # `snmp`, and refuses the request
    task = "assign" if "assign" in d else "secret"
    names, snmp = d.get("devices"), d.get("assign" if task == "assign" else "snmp")
    if task == "assign":
        if "snmp" in d or not isinstance(names, list) or len(names) != 1:
            bad()
        try:        # the address that the form showed, as patchbay spells it
            if str(ipaddress.ip_address(d["address"])) != d["address"] or "%" in d["address"]:
                bad()
        except (KeyError, TypeError, ValueError):
            bad()
    if not text(d.get("credential"), 64) or not isinstance(names, list) \
            or not 0 < len(names) <= 5000 or not isinstance(snmp, dict):
        bad()
    if not all(text(n, 253) and not any(c.isspace() for c in n) for n in names):
        bad()
    if snmp.get("version") == "v2c":
        if not text(snmp.get("community"), 128):
            bad()
    elif snmp.get("version") == "v3":
        level = snmp.get("level")
        parts = {"noAuthNoPriv": (), "authNoPriv": ("auth",),
                 "authPriv": ("auth", "privacy")}.get(level)
        if parts is None or not text(snmp.get("user"), 128):
            bad()
        for p in parts:
            if not text(snmp.get(p + "_protocol"), 16) \
                    or not text(snmp.get(p + "_password"), 128, 8):
                bad()
    else:
        bad()
    try:
        then = calendar.timegm(time.strptime(when, "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, OverflowError):
        bad()
    print("ok", nonce, int(time.time() - then), task)
    print(json.dumps(d, ensure_ascii=True, separators=(",", ":")))
PY
}

# write_state <kind> <nonce> <state> <reason> [<token_id>]: the state file of
# a rotation, written whole and renamed, like the link file. <reason> is the
# script's own text, never a secret.
write_state() {
    ensure_link_dir || return 1
    tmp=$link_dir/.$1-state.json.$$
    (
        umask 077
        python3 -I -c '
import json, sys, time
kind, nonce, state, reason = sys.argv[1:5]
d = {"format": 1, "rotate": kind, "nonce": nonce, "state": state, "reason": reason,
     "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
if len(sys.argv) > 5 and sys.argv[5].isdigit():
    d["token_id"] = int(sys.argv[5])
print(json.dumps(d, indent=2))' "$@" > "$tmp"
    ) && chown "$reader:$reader" "$tmp" && chmod 0400 "$tmp" && mv -f "$tmp" "$link_dir/$1-state.json" || {
        rm -f "$tmp"
        log "couldn't write $link_dir/$1-state.json"
        return 1
    }
}

# service_uid: the service account's user id, when it is the one local
# account that the stack made; fails otherwise. Makes nothing.
service_uid() {
    rows=$(accounts) || return 1
    [ "$(printf '%s\n' "$rows" | grep -c .)" = 1 ] || return 1
    [ "$(printf '%s\n' "$rows" | cut -f2-)" = "$(printf 'mysql\t%s' "$mark")" ] || return 1
    printf '%s\n' "$rows" | cut -f1
}

# rotate_token: one step of the API token's rotation, when patchbay asked for
# one. Holds the lock on the link folder (descriptor 9) while it works.
rotate_token() {
    kind=monitor-token
    [ -e "$requests_dir/$kind.json" ] || return 0
    nonce=$(jread request "$requests_dir/$kind.json" "$kind")
    [ -n "$nonce" ] || return 0
    # shellcheck disable=SC2046
    set -- $(jread state "$link_dir/$kind-state.json" "$kind") - - -
    if [ "$1" = "$nonce" ] && { [ "$2" = done ] || [ "$2" = failed ]; }; then
        return 0
    fi
    flock -w 60 9 || return 0
    # again, under the lock: a rotate-token run by hand may have moved it on
    # shellcheck disable=SC2046
    set -- $(jread state "$link_dir/$kind-state.json" "$kind") - - -
    if ! { [ "$1" = "$nonce" ] && { [ "$2" = done ] || [ "$2" = failed ]; }; }; then
        rotate_token_locked "$1" "$2"
    fi
    flock -u 9
}

# db_refuses: whether the engine's state file says that its database refuses
# the password file (#404). Nothing that needs the database can work then.
db_refuses() { [ "$(jread dbstate "$db_state")" = refused ]; }

rotate_token_locked() { # <state's nonce> <state's state>
    if db_refuses; then
        # no token can be made, checked, or revoked: a new request ends as
        # failed with the reason, and one that waits stays as it is
        if [ "$1" != "$nonce" ]; then
            log "the engine's database refuses its password: no token rotated"
            write_state "$kind" "$nonce" failed "The engine can't reach its database: run the reset on Ops, then ask again."
        fi
        return 0
    fi
    cur=$(field token_id)
    case "$cur" in ''|*[!0-9]*)
        log "no API token in $link to rotate: the engine's setup didn't finish"
        write_state "$kind" "$nonce" failed "The engine's setup didn't finish, so it has no token to replace. See the log of the monitor container."
        return 0 ;;
    esac
    if ! uid=$(service_uid); then
        log "couldn't find the service account $account: no token rotated"
        write_state "$kind" "$nonce" failed "The engine couldn't find its service account. See the log of the monitor container."
        return 0
    fi
    if [ "$1" != "$nonce" ]; then
        # a new request: the token in the link file now is the one to replace
        log "rotating the API token (id $cur), as patchbay asked"
        if ! make_token "$uid"; then
            write_state "$kind" "$nonce" failed "The engine couldn't make a new API token. See the log of the monitor container."
            return 0
        fi
        cur=${token%%|*}
        write_state "$kind" "$nonce" waiting "" "$cur" || return 0
        log "the old token works until patchbay's poller has polled with the new one (id $cur)"
    fi
    # waiting: for the token in the link file, which a start may have
    # replaced since; a token is revoked only once the poller has polled
    # with the one in the link file
    [ "$(jread ack "$requests_dir/$kind-ack.json")" = "$cur" ] || return 0
    [ "$(status "$(field token)")" = 200 ] || return 0
    revoke_others "$uid" "$cur"
    left=$(sql "select id from personal_access_tokens where tokenable_id = $uid and tokenable_type like '%User' and id <> $cur") || return 0
    if [ -n "$left" ]; then
        log "couldn't revoke every earlier token yet: trying again"
        return 0
    fi
    write_state "$kind" "$nonce" done "" "$cur"
    log "rotated the API token: patchbay polls with the new one (id $cur), and the old one is revoked"
}

# note_db_request: a request for a new database password applies at the
# engine's next start. Saying so in the state file tells patchbay that the
# engine saw it, and tells the dispatcher's container to wait for it.
note_db_request() {
    kind=monitor-db-password
    [ -e "$requests_dir/$kind.json" ] || return 0
    nonce=$(jread request "$requests_dir/$kind.json" "$kind")
    [ -n "$nonce" ] || return 0
    # shellcheck disable=SC2046
    set -- $(jread state "$link_dir/$kind-state.json" "$kind") - - -
    [ "$1" != "$nonce" ] || return 0
    flock -w 60 9 || return 0
    write_state "$kind" "$nonce" waiting "It applies at the engine's next start." || true
    log "patchbay asked for a new database password: it applies at the engine's next start"
    flock -u 9
}

# --- an SNMP credential that devices use (#415) -------------------------------
#
# patchbay asks for a new secret for one of its SNMP credentials with a request
# file: the credential's name, the devices that use it, and the new secret. It
# is the one request that holds a secret. rotate-snmp.php checks each device
# over SNMP with the new secret, and only when every device that the engine has
# answers does it change the secret, for all of them in one transaction,
# through LibreNMS's own models, so each device keeps its graphs and history.
# The state file says how it ended, never the secret; then the request goes.
#
# Only a fresh request starts: one older than snmp_fresh_s, as a copy of an
# old request would be, ends as failed with nothing changed, and a request
# whose nonce the state file already ended is only removed. A change that a
# stop cut off (in progress, the request still there) runs again: a device
# that already has the new secret counts as done, so a stop after the commit
# finishes as done.
#
# A request with `assign` in place of `snmp` (#748) gives one device another
# of patchbay's SNMP credentials, by the same steps: refused when the engine
# polls the device at another address than the request's, checked over SNMP first,
# and with nothing changed for the devices that share its row.

# rotate_snmp: one step of a change of an SNMP credential's secret, when
# patchbay asked for one. Holds the lock on the link folder while it works.
rotate_snmp() {
    kind=monitor-snmp
    req=$requests_dir/$kind.json
    [ -e "$req" ] || [ -L "$req" ] || return 0
    flock -w 60 9 || return 0
    rotate_snmp_locked || true
    flock -u 9
}

# forget_request: the request holds the new secret, so it goes once the state
# file says how the change ended. patchbay removes it too when it records the
# end, for a stack file that mounts the requests volume read-only here.
forget_request() {
    rm -f "$req" 2> /dev/null || log "couldn't remove the SNMP request: patchbay removes it when it records how the change ended"
}

rotate_snmp_locked() {
    [ -e "$req" ] || [ -L "$req" ] || return 0
    # The one read of the request: jread opens it once, without following a
    # link, checks the descriptor (a regular file that patchbay's user owns,
    # mode 0600) and every field, and prints the request; what goes to the
    # script is those bytes, from this variable, never the path again.
    got=$(jread snmp "$req" "$kind" "$requester")
    # shellcheck disable=SC2046
    set -- $(printf '%s\n' "$got" | sed -n 1p) - - - -
    verdict=$1 nonce=$2 age=$3
    what="the secret of an SNMP credential"
    [ "$4" != assign ] || what="the SNMP credential of a device"
    case "$verdict" in
        ok|bad) ;;
        *)
            # a link, another user's file, a folder, a pipe: rm takes away the
            # name only, never what a link points at
            got=
            log "removed a request to change an SNMP credential that the engine couldn't read"
            forget_request
            return 0 ;;
    esac
    # shellcheck disable=SC2046
    set -- $(jread state "$link_dir/$kind-state.json" "$kind") - - -
    if [ "$1" = "$nonce" ] && { [ "$2" = done ] || [ "$2" = failed ]; }; then
        got=
        forget_request          # it ended: a request left behind
        return 0
    fi
    if [ "$verdict" = bad ]; then
        got=
        log "a request to change an SNMP credential didn't pass the engine's checks: nothing changed"
        write_state "$kind" "$nonce" failed "The engine couldn't read patchbay's request. Nothing changed." \
            && forget_request
        return 0
    fi
    if [ "$1" != "$nonce" ] || [ "$2" != in-progress ]; then
        # a new request: only a fresh one starts, and never one from the future
        if [ "$age" -gt "$snmp_fresh_s" ] || [ "$age" -lt "-$snmp_fresh_s" ]; then
            log "a request to change an SNMP credential was $((age / 60)) minutes old: nothing changed"
            got=
            write_state "$kind" "$nonce" failed "The request was more than $((snmp_fresh_s / 60)) minutes old when the engine saw it, so the engine didn't apply it. Nothing changed." \
                && forget_request
            return 0
        fi
        write_state "$kind" "$nonce" in-progress "" || { got=; return 0; }
        log "changing $what, as patchbay asked"
    fi
    # the checked request goes to the script on stdin (printf is the shell's
    # own, so the secret is in no program's arguments); the script runs as the
    # engine's own user, as lnms does
    said=$(printf '%s\n' "$got" | sed -n 2p | gosu librenms:librenms php "$snmp_php" "$nonce" 2> /dev/null || true)
    got=
    result=$(printf '%s\n' "$said" | sed -n 1p)
    reason=$(printf '%s\n' "$said" | sed -n 2p | tr -d '\r' | cut -c 1-1000)
    case "$result" in
        done)
            write_state "$kind" "$nonce" done "$reason" || return 0
            log "changed $what: $reason"
            forget_request ;;
        failed)
            write_state "$kind" "$nonce" failed "$reason" || return 0
            log "didn't change $what: $reason"
            forget_request ;;
        *)
            # the script stopped without a word: the next look runs it again,
            # until the request is snmp_give_up_s old
            if [ "$age" -gt "$snmp_give_up_s" ]; then
                log "the change of an SNMP credential didn't finish in $((snmp_give_up_s / 60)) minutes: it ends as failed"
                write_state "$kind" "$nonce" failed "The engine's change script didn't finish in $((snmp_give_up_s / 60)) minutes. See the log of the monitor container." \
                    && forget_request
            else
                log "the change script for the SNMP credential stopped without an answer: trying again"
            fi ;;
    esac
}

# serve_prepare: what serve and rotate-token need: the link folder open on
# descriptor 9 for the lock, and a work folder
serve_prepare() {
    [ -d "$link_dir" ] || return 1
    if [ -z "$(requests_mount)" ]; then
        log "no requests volume at $requests_dir: rotation from Ops is off"
        return 1
    fi
    exec 9< "$link_dir"
    work=$(mktemp -d)
    sleeper=0
    trap 'rm -rf "$work"' EXIT
    trap '[ "$sleeper" = 0 ] || kill "$sleeper" 2>/dev/null || true; rm -rf "$work"; exit 143' TERM INT HUP
    if flock -w 60 9; then
        rm -f "$link_dir"/.monitor-*-state.json.*    # a write that a stop cut off
        flock -u 9
    fi
}

# serve: the API token's rotation and SNMP credential changes, for as long
# as the engine runs
serve() {
    serve_prepare || return 0
    while :; do
        ensure_link_dir || true
        rotate_token || true
        note_db_request || true
        rotate_snmp || true
        sleep "$serve_s" &
        sleeper=$!
        wait "$sleeper" || true
    done
}

# start: the engine's container, in the background of the startup script.
# Without a database that takes its password, the engine's API never answers:
# the setup would only wait, then log a fallback that can't work either.
start() {
    ensure_requests_dir     # first: the setup below can wait for half an hour
    if check_db; then
        sh "$0" setup || true
    else
        log "nothing set up at this start: the engine can't sign in to its database"
    fi
    serve
}

# sql_pw <password> <statement>: like sql, with the password given
sql_pw() {
    printf '%s\n' "$2" | MYSQL_PWD=$1 mariadb -N -B --connect-timeout=10 -h "${DB_HOST:-monitor-db}" \
        -P "${DB_PORT:-3306}" -u "${DB_USER:-librenms}" "${DB_NAME:-librenms}"
}

# is_refusal <client error>: whether the database answered and refused the
# password (error 1045), which waiting doesn't change. Only the number is
# read: the text names the account and the client's address.
is_refusal() { printf '%s\n' "$1" | grep -q '^ERROR 1045 '; }

# db_takes: which password file the database takes now, "current" or
# "next", trying both until one works; "refused" at once when the database
# refuses each of them (#404); "none" when neither works in time
db_takes() {
    end=$(( $(date +%s) + db_wait_s ))
    n=0
    while :; do
        if said=$(sql_pw "$(cat "$pw_file")" "select 1" 2>&1 > /dev/null); then
            echo current
            return
        fi
        said_next="ERROR 1045 "     # no db-password.next: nothing else to try
        if [ -f "$pw_next" ] && said_next=$(sql_pw "$(cat "$pw_next")" "select 1" 2>&1 > /dev/null); then
            echo next
            return
        fi
        if is_refusal "$said" && is_refusal "$said_next"; then
            echo refused
            return
        fi
        if [ "$(date +%s)" -ge "$end" ]; then
            echo none
            return
        fi
        [ $((n % 12)) -ne 1 ] || log "waiting for the engine's database" >&2
        n=$((n + 1))
        sleep "$wait_s"
    done
}

# keep_next: the password the database takes becomes the file's. The rename
# replaces the file whole, and db-password.next has its owner and mode.
# Upstream's cached config goes first, since it holds the old password (see
# forget_config_cache); upstream writes a new one at this start.
keep_next() {
    rm -f "$config_cache"
    mv -f "$pw_next" "$pw_file" && sync
}

refused_reason="The engine's database refuses its password file, so nothing changed. Ops shows how to set the database to that password; the next start then tries again."

rotate_db() {
    kind=monitor-db-password
    if [ "${1:-}" != --at-start ]; then
        # by hand, upstream has already read the password: a change now would
        # cut the running engine off from its database until its next start
        log "rotate-db runs only from the startup script, before upstream starts: nothing changed"
        return 0
    fi
    pw_file=${DB_PASSWORD_FILE:-}
    [ -d "$link_dir" ] && [ -n "$pw_file" ] && [ -f "$pw_file" ] || return 0
    pw_next=$pw_file.next
    nonce=$(jread request "$requests_dir/$kind.json" "$kind")
    # shellcheck disable=SC2046
    set -- $(jread state "$link_dir/$kind-state.json" "$kind") - - -
    s_nonce=$1 s_state=$2
    pending=
    if [ -n "$nonce" ] && ! { [ "$s_nonce" = "$nonce" ] && { [ "$s_state" = done ] || [ "$s_state" = failed ]; }; }; then
        pending=1
    fi
    [ -n "$pending" ] || [ -e "$pw_next" ] || return 0
    exec 9< "$link_dir"
    flock -w 60 9 || { log "another setup holds the link folder: the database password is unchanged"; return 0; }
    rm -f "$link_dir"/.monitor-*-state.json.* "$pw_next.tmp"

    # a change that a stop cut off: keep the password that the database takes
    if [ -e "$pw_next" ]; then
        case "$(db_takes)" in
            current)
                rm -f "$pw_next"
                log "removed a database password that a stop kept from being applied" ;;
            next)
                keep_next || { log "couldn't replace $pw_file"; return 0; }
                log "finished a database password change that a stop cut off"
                if [ "$s_state" = in-progress ] && [ "$s_nonce" != - ]; then
                    write_state "$kind" "$s_nonce" done ""
                    [ "$s_nonce" != "$nonce" ] || pending=
                fi ;;
            refused)
                log "the engine's database refuses both password files: they stay as they are"
                [ -z "$pending" ] || write_state "$kind" "$nonce" waiting "$refused_reason"
                return 0 ;;
            *)
                log "couldn't reach the engine's database: the password files stay as they are, and the next start checks again"
                [ -z "$pending" ] || write_state "$kind" "$nonce" waiting "The engine couldn't reach its database at its last start. The next start tries again."
                return 0 ;;
        esac
    fi
    [ -n "$pending" ] || return 0

    case "$(db_takes)" in
        current) ;;
        refused)
            log "the engine's database refuses its password file: the password is unchanged"
            write_state "$kind" "$nonce" waiting "$refused_reason"
            return 0 ;;
        *)
            log "couldn't reach the engine's database: the password is unchanged, and the next start tries again"
            write_state "$kind" "$nonce" waiting "The engine couldn't reach its database at its last start. The next start tries again."
            return 0 ;;
    esac
    write_state "$kind" "$nonce" in-progress "" || return 0
    log "changing the engine's database password, as patchbay asked"
    new=$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')
    # the new password goes beside the file first, with its owner and mode,
    # so a stop after the change still finds it
    set -- $(stat -c '%u %g %a' "$pw_file")
    if ! { (umask 077; printf '%s' "$new" > "$pw_next.tmp") && chown "$1:$2" "$pw_next.tmp" \
            && chmod "$3" "$pw_next.tmp" && sync && mv -f "$pw_next.tmp" "$pw_next" && sync; }; then
        rm -f "$pw_next.tmp" "$pw_next"
        log "couldn't write $pw_next: the password is unchanged"
        write_state "$kind" "$nonce" failed "The engine couldn't write the new password beside the old one. Nothing changed."
        return 0
    fi
    said=$(printf '%s\n%s\n' "$(cat "$pw_file")" "$new" | php "$rotate_php" 2>/dev/null | head -n 1 || true)
    case "$said" in
        changed)
            if keep_next; then
                write_state "$kind" "$nonce" done ""
                log "changed the engine's database password"
                return 0
            fi
            log "couldn't replace $pw_file: the next start finishes the change" ;;
        "refused "*)
            rm -f "$pw_next"
            log "the database refused the new password (error ${said#refused }): it keeps the old one"
            write_state "$kind" "$nonce" failed "The database refused the change (error ${said#refused }). It keeps the old password."
            return 0 ;;
        reverted)
            # set back: which password signs in decides, as after a stop
            log "the new database password didn't work on a new connection: the engine set the old one back"
            kept="The new password didn't work on a new connection, so the engine set the old one back." ;;
    esac
    # stopped part way, or couldn't say: keep the password that works
    case "$(db_takes)" in
        current)
            rm -f "$pw_next"
            log "the database kept its old password"
            write_state "$kind" "$nonce" failed "${kept:-The database kept its old password. See the log of the monitor container.}" ;;
        next)
            if keep_next; then
                write_state "$kind" "$nonce" done ""
                log "changed the engine's database password"
            fi ;;
        *)
            log "couldn't tell which password the database takes: both files stay, and the next start checks again"
            write_state "$kind" "$nonce" waiting "The engine couldn't tell which password its database takes. The next start checks again." ;;
    esac
}

# rotating: whether a change of the database password is asked for or under
# way: the new password is beside the file, or the state file says that the
# change waits for a start or is in progress
rotating() {
    [ ! -e "$DB_PASSWORD_FILE.next" ] || return 0
    # shellcheck disable=SC2046
    set -- $(jread state "$link_dir/monitor-db-password-state.json" monitor-db-password) - - -
    [ "$2" = waiting ] || [ "$2" = in-progress ]
}

# forget_config_cache: upstream's start runs its migrations with the config
# that the last start cached, password included, and caches it again only
# after them. A cache older than the password file holds an old password, and
# the start would fail on it for good: remove it, and upstream writes a new
# one from the file.
forget_config_cache() {
    pw_file=${DB_PASSWORD_FILE:-}
    [ -n "$pw_file" ] && [ -f "$pw_file" ] && [ -f "$config_cache" ] || return 0
    [ "$pw_file" -nt "$config_cache" ] || return 0
    rm -f "$config_cache" && log "removed the engine's cached config, which held the old database password"
}

# wait_rotation: the dispatcher's container, before upstream reads the
# password file: waits while the engine's container changes the password, so
# that a restart of both containers starts the dispatcher with the new one
wait_rotation() {
    [ -n "${DB_PASSWORD_FILE:-}" ] && rotating || return 0
    # a database that refuses the password file takes no change until the
    # reset on Ops: the change waits for that, not this container (#424). The
    # file may still be there just after the reset, since the engine removes it
    # at its start; `watch` picks up a change that lands later.
    ! db_refuses || { log "the engine's database refuses its password: not waiting for a change"; return 0; }
    log "waiting for the monitoring engine to finish changing its database password"
    end=$(( $(date +%s) + rotate_wait_s ))
    while rotating; do
        # the engine may say so while this container waits
        if db_refuses; then
            log "the engine's database refuses its password: not waiting for the change"
            return 0
        fi
        if [ "$(date +%s)" -ge "$end" ]; then
            log "the change isn't finished after ${rotate_wait_s}s: starting with the password file as it is"
            return 0
        fi
        sleep "$wait_s"
    done
}

# watch: the dispatcher's container, beside upstream: when the password file
# changes, and the database takes the new password, the container stops, and
# its restart policy starts it again with the new password. This covers a
# start of the engine's container that changed the password without one of
# the dispatcher's.
watch() { # [<cksum of the password file before upstream started>]
    [ -n "${DB_PASSWORD_FILE:-}" ] && [ -f "$DB_PASSWORD_FILE" ] || return 0
    seen=${1:-$(cksum < "$DB_PASSWORD_FILE")}
    while sleep "$watch_s"; do
        [ ! -e "$DB_PASSWORD_FILE.next" ] || continue
        now=$(cksum < "$DB_PASSWORD_FILE" 2>/dev/null) || continue
        [ "$now" != "$seen" ] || continue
        sql "select 1" > /dev/null 2>&1 || continue
        log "the monitoring database's password changed: restarting this container, so its dispatcher uses the new one"
        if [ -x "$halt" ]; then "$halt"; else kill -TERM 1; fi
        return 0
    done
}

# --- a database on another password (#404) -----------------------------------
#
# A dbdata restored without the engine-secrets from the same time, or an
# engine-secrets volume made again (init then writes a new password, or adopts
# MYSQL_PASSWORD from .env), leaves the database on a password that the file
# doesn't have, and nothing in the stack knows the database's own. At each
# start, the script asks the database whether it takes the file's password.
# When the database refuses it, the script says so in a state file, and Ops
# shows the command that sets the database's password to the file's while
# monitor-db is stopped (rotation.RESET in patchbay). The script changes no
# password for it, and no earlier password is kept anywhere to fall back on.

# write_db_state <state>: the state file, written whole and renamed, like the
# link file. It holds no secret.
write_db_state() {
    tmp=$link_dir/.monitor-db-state.json.$$
    (
        umask 077
        python3 -I -c '
import json, sys, time
print(json.dumps({"format": 1, "state": sys.argv[1],
                  "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, indent=2))' "$1" > "$tmp"
    ) && chown "$reader:$reader" "$tmp" && chmod 0400 "$tmp" && mv -f "$tmp" "$db_state" || {
        rm -f "$tmp"
        log "couldn't write $db_state"
        return 1
    }
}

# check_db: whether the database takes the password file. Fails only when the
# database refuses it, after it writes the state file. The state file goes once
# the database takes the password; it stays as it is when the database doesn't
# answer in time.
check_db() {
    pw_file=${DB_PASSWORD_FILE:-}
    [ -d "$link_dir" ] && [ -n "$pw_file" ] && [ -f "$pw_file" ] || return 0
    end=$(( $(date +%s) + db_wait_s ))
    n=0
    while :; do
        if said=$(sql_pw "$(cat "$pw_file")" "select 1" 2>&1 > /dev/null); then
            if [ -e "$db_state" ]; then
                rm -f "$db_state"
                log "the engine's database takes the password in engine-secrets again"
            fi
            return 0
        fi
        # a change that a stop cut off, which the next start finishes: the
        # database may take the new password beside the file
        if [ -f "$pw_file.next" ] && sql_pw "$(cat "$pw_file.next")" "select 1" > /dev/null 2>&1; then
            log "the engine's database takes the new password beside the file: the next start finishes that change"
            return 0
        fi
        if is_refusal "$said"; then
            log "the engine's database refuses the password in engine-secrets: Ops shows the command that sets the database to it"
            write_db_state refused || true
            return 1
        fi
        if [ "$(date +%s)" -ge "$end" ]; then
            log "couldn't reach the engine's database to check its password"
            return 0
        fi
        [ $((n % 12)) -ne 1 ] || log "waiting for the engine's database"
        n=$((n + 1))
        sleep "$wait_s"
    done
}

case "${1:-}" in
    setup) setup ;;
    start) start ;;
    rotate-token) if serve_prepare; then rotate_token; fi ;;
    rotate-snmp) if serve_prepare; then rotate_snmp; fi ;;
    wait) wait_rotation; wait_discovery ;;
    rotate-db) rotate_db "${2:-}" || true; [ "${2:-}" != --at-start ] || forget_config_cache ;;
    watch) watch "${2:-}" ;;
    check-db) check_db || true ;;
    *) echo "usage: $0 setup|start|rotate-token|rotate-snmp|rotate-db|wait|watch|check-db" >&2; exit 2 ;;
esac
