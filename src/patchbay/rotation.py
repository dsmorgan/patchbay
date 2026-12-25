"""Rotation of the monitoring engine's credentials from **Ops** (#353,
ADR-0007): its API token and its database password; and the request file for
a change of an SNMP credential's secret that devices use, from **Settings**
(#415, snmp_rotation.py).

patchbay asks, and the engine acts: patchbay never holds the database
password, joins the engines' network, or uses the Docker socket. This module
is the only one that writes to the requests volume, which the stack file
mounts read-write in `patchbay` and `poller`, and in `monitor`, which
removes an SNMP request once it has read it. The engine's script
(images/monitor/setup.sh) reads it as root, and says how each rotation went
in a state file in the link volume, which patchbay reads.

It also writes the config backup engine's own requests volume,
`requests-config-backup` (#425): read-write in `patchbay` and `poller`,
read-only in `config-backup`, and in no other container, so the config
backup engine never sees an SNMP secret. Its requests to forget a device's
SSH host key go through `put_request`, from host_keys.py, which documents
them.

The files, whose names and keys are part of the stack's layout (ADR-0006,
amendment of #334). Each has a `format` number, which only a major changes;
a minor only adds keys, and a reader ignores keys it doesn't know.

In the requests volume, written whole and renamed, mode 600:

- `monitor-token.json`, `monitor-db-password.json`: a request.
  `{"format": 1, "rotate": "<kind>", "nonce": "<32 hex digits>",
  "requested": "<UTC time>"}`. A new request replaces the last one.
- `monitor-token-ack.json`: the poller's acknowledgment, after a poll in
  which the engine answered to the token in the link file.
  `{"format": 1, "token_id": <id>, "acknowledged": "<UTC time>"}`
- `monitor-snmp.json` (#415): a change of an SNMP credential's secret.
  `{"format": 1, "rotate": "monitor-snmp", "nonce": "<32 hex digits>",
  "requested": "<UTC time>", "credential": "<name>", "devices": ["<name>",
  ...], "snmp": {"version": "v2c", "community": "<secret>"}}`, or for v3
  `"snmp": {"version": "v3", "user": ..., "level": ..., "auth_protocol": ...,
  "auth_password": ..., "privacy_protocol": ..., "privacy_password": ...}`
  with the parts that its level uses. At most 256 KiB. It is the one file
  that holds a secret: the engine reads it, says how the change ended in its
  state file, and removes it; patchbay removes it too when it records the end.
  With `"assign": {...}` in place of `"snmp"` (#748), in the same form, the one
  device in `devices` gets that credential in place of its own, only if the
  engine polls it at `address`, the one that the form showed. An engine from
  before it ends such a request as failed, because it has no `snmp`.

In the link volume, written by the engine:

- `monitor-token-state.json`, `monitor-db-password-state.json`,
  `monitor-snmp-state.json`:
  `{"format": 1, "rotate": "<kind>", "nonce": "<the request's>",
  "state": "in-progress" | "waiting" | "done" | "failed", "reason": "<text>",
  "at": "<UTC time>"}`, and for the token, `"token_id": <the new token's id>`.
  An SNMP change is never waiting, and its reason names devices, never a
  secret.

- `monitor-db-state.json` (#404): `{"format": 1, "state": "refused",
  "at": "<UTC time>"}` while the engine's database refuses the password in
  engine-secrets, as after a `dbdata` restored without the engine-secrets of
  the same time, or an engine-secrets volume made again. The next start of
  the engine that signs in removes it.

No file holds a secret but `monitor-snmp.json`, for the seconds between
patchbay's write and the engine's read. The history records that a rotation
was asked for and how it ended, never a value.

Nothing in the stack knows a password that such a database takes, and the
stack keeps no earlier one to fall back on: **Ops** shows `RESET`, which sets
the database's password to the one in engine-secrets while `monitor-db` is
stopped. patchbay never runs it.
"""

from __future__ import annotations

import calendar
import contextlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import stat
import time

from . import db, managed, settings_store

REQUESTS_DIR = "/run/patchbay/requests"
CB_REQUESTS_DIR = "/run/patchbay/requests-config-backup"   # the config backup engine's (#425)
LINK_DIR = "/run/patchbay/link"
LINK_FILE = managed.MONITOR_FILE

TOKEN = "monitor-token"
DB_PASSWORD = "monitor-db-password"
KINDS = {
    TOKEN: "the monitoring engine's API token",
    DB_PASSWORD: "the monitoring engine's database password",
}
ACK = f"{TOKEN}-ack.json"
STATES = ("in-progress", "waiting", "done", "failed")
# what applies a database password change: upstream's scripts read the
# password file only when a container starts
RESTART = "docker compose restart monitor monitor-poller"
# the same with the Podman unit bundle (#344); a rootful install drops --user
RESTART_UNITS = "systemctl --user restart patchbay-monitor patchbay-monitor-poller"

DB_STATE = "monitor-db-state.json"     # the database refuses the password file (#404)

# The reset that Ops shows when the engine's database refuses the password in
# engine-secrets (#404). It runs in a one-off container of the database's own
# image, as root, on the database's volume while monitor-db is stopped: a
# private server with no network and no grant tables, then FLUSH PRIVILEGES
# and SET PASSWORD on the engine's own account (librenms, as the stack file
# makes it). The password stays in the file: the script hashes it into the
# stored form (mysql_native_password), so no argument, statement, or log holds
# it. It prints neither, and of a database error only its number. It checks
# that the file's password signs in, then stops the server. A running
# monitor-db holds InnoDB's lock, and the private server refuses to start
# beside it.
RESET_SCRIPT = r"""set -eu
file=/run/patchbay/engine/db-password
[ -s "$file" ] || { echo "engine-secrets has no password: nothing changed"; exit 1; }
h=$(printf %s "$(cat "$file")" | sha1sum | cut -c1-40)
h=$(printf "$(printf %s "$h" | sed 's/../\\x&/g')" | sha1sum | cut -c1-40)
sock=/tmp/reset.sock
mariadbd --user=mysql --skip-grant-tables --skip-networking --socket="$sock" > /tmp/reset.log 2>&1 &
pid=$!
trap 'kill "$pid" 2> /dev/null; wait "$pid" || true' EXIT
n=0
until mariadb-admin --socket="$sock" ping > /dev/null 2>&1; do
  kill -0 "$pid" 2> /dev/null || { echo "the database didn't start: stop monitor-db first"; exit 1; }
  n=$((n + 1)); [ "$n" -lt 900 ] || { echo "the database didn't answer in 15 minutes: nothing changed"; exit 1; }
  sleep 1
done
if ! said=$(printf 'FLUSH PRIVILEGES;\nSET PASSWORD FOR librenms@"%%" = "*%s";\n' "${h^^}" | mariadb --socket="$sock" 2>&1); then
  echo "the database refused the change ($(printf %s "$said" | grep -o '^ERROR [0-9]*' | head -n 1)): nothing changed"; exit 1
fi
rc=0
if MYSQL_PWD=$(cat "$file") mariadb --socket="$sock" -u librenms -e "select 1" librenms > /dev/null; then
  echo "the monitoring database takes the password in engine-secrets again"
else
  echo "the database still refuses the password in engine-secrets"; rc=1
fi
exit $rc"""
# the database's image and volumes in the Podman unit bundle (quadlet/); a
# drop-in that changes the unit's Image= needs its own image here
UNITS_DB_IMAGE = ("docker.io/library/mariadb:10.11@sha256:"
                  "c337adf7a93246ddfda55015e45c8c7a0c7cb04674e4fcde7f8c471dd4f1cf71")
# Each command runs only when the one before it worked, so a reset that fails
# leaves the engine and its database stopped, and the whole command fails.
RESET = "\n".join([
    "docker compose stop -t 60 monitor monitor-poller monitor-db &&",
    "docker compose run --rm --no-deps -T --entrypoint bash monitor-db -s <<'EOF' &&",
    RESET_SCRIPT,
    "EOF",
    "docker compose up -d",
])
RESET_UNITS = "\n".join([
    "systemctl --user stop patchbay-monitor patchbay-monitor-poller patchbay-monitor-db &&",
    "podman run --rm -i --network none --entrypoint bash -v patchbay-dbdata:/var/lib/mysql "
    f"-v patchbay-engine-secrets:/run/patchbay/engine:ro {UNITS_DB_IMAGE} -s <<'EOF' &&",
    RESET_SCRIPT,
    "EOF",
    # the whole stack, as the guide restarts it: every unit is PartOf patchbay,
    # and the engines' names resolve again for patchbay's containers
    "systemctl --user restart patchbay",
])

HISTORY_NAME = "engine_credential"     # history's name for a rotation
HISTORY_ENGINE = "monitoring engine"   # history's `who` for how one ended
# the last rotation of each kind whose end the history has
RECORDED_KEY = "rotation_recorded"

MAX_BYTES = 4096

SNMP = "monitor-snmp"           # a change of an SNMP credential's secret (#415)
SNMP_MAX_BYTES = 262144
NONCE = re.compile(r"[0-9a-f]{32}")
WHEN = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


class Unavailable(Exception):
    """This install has no managed monitoring engine to ask."""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def available() -> bool:
    """Whether a managed monitoring engine is there to ask: the stack file
    mounts the requests volume, and the engine wrote its link file."""
    return (os.path.isdir(REQUESTS_DIR) and os.access(REQUESTS_DIR, os.W_OK | os.X_OK)
            and os.path.isfile(os.path.join(LINK_DIR, LINK_FILE)))


def _read(path: str, limit: int = MAX_BYTES) -> dict | None:
    """A small JSON object from a file, or None: the file is opened without
    following a link or blocking, and must be a regular file."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return None
            raw = f.read(limit + 1)
    except OSError:
        return None
    if len(raw) > limit:
        return None
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):   # past Python's own limits, too
        return None
    if not isinstance(doc, dict) or doc.get("format") != 1 or type(doc["format"]) is not int:
        return None
    return doc


def _write(name: str, doc: dict, folder: str | None = None) -> None:
    """Write DOC to NAME in the requests volume (or FOLDER): whole, to a new
    file beside it, then renamed over it. Raises OSError."""
    folder = folder or REQUESTS_DIR
    path = os.path.join(folder, name)
    tmp = os.path.join(folder, f".{name}.{os.getpid()}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(doc, indent=2) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    with contextlib.suppress(OSError):
        dfd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)


def put_request(name: str, doc: dict) -> None:
    """Write a request into the config backup engine's requests volume
    (#425). NAME is a plain file name. Raises OSError."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,95}\.json", name):
        raise ValueError(name)
    _write(name, doc, CB_REQUESTS_DIR)


def read_request(name: str) -> dict | None:
    """A request in the config backup engine's requests volume, as
    `put_request` wrote it, or None."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,95}\.json", name):
        raise ValueError(name)
    return _read(os.path.join(CB_REQUESTS_DIR, name))


def requests_writable() -> bool:
    """Whether the stack file mounts the config backup engine's requests
    volume, writable, here."""
    return os.path.isdir(CB_REQUESTS_DIR) and os.access(CB_REQUESTS_DIR, os.W_OK | os.X_OK)


def _number(v) -> bool:
    return type(v) is int and 0 < v < 2 ** 53


def _request(kind: str) -> dict | None:
    doc = _read(os.path.join(REQUESTS_DIR, f"{kind}.json"))
    if (doc and doc.get("rotate") == kind and isinstance(doc.get("nonce"), str)
            and NONCE.fullmatch(doc["nonce"]) and isinstance(doc.get("requested"), str)
            and WHEN.fullmatch(doc["requested"])):
        return doc
    return None


def _state(kind: str) -> dict | None:
    doc = _read(os.path.join(LINK_DIR, f"{kind}-state.json"))
    if (doc and doc.get("rotate") == kind and isinstance(doc.get("nonce"), str)
            and NONCE.fullmatch(doc["nonce"]) and doc.get("state") in STATES):
        return doc
    return None


def write_snmp(doc: dict) -> None:
    """Write the request for a change of an SNMP credential's secret (#415):
    whole, mode 600, renamed into place. The caller holds the transaction
    that records it. Raises Unavailable, ValueError for a request that isn't
    one, or OSError."""
    if not available():
        raise Unavailable
    if doc.get("rotate") != SNMP or doc.get("format") != 1 or not NONCE.fullmatch(
            str(doc.get("nonce"))) or len(json.dumps(doc, indent=2)) + 1 > SNMP_MAX_BYTES:
        raise ValueError("not an SNMP request")
    _write(f"{SNMP}.json", doc)


def snmp_state() -> dict | None:
    """The engine's state file for the last SNMP change, checked, or None."""
    return _state(SNMP)


def discard_snmp(nonce: str) -> bool:
    """Remove the SNMP request with this nonce, which the engine has ended or
    can no longer apply: it holds a secret. A request with another nonce
    stays. Returns whether it removed one. Raises OSError."""
    path = os.path.join(REQUESTS_DIR, f"{SNMP}.json")
    doc = _read(path, SNMP_MAX_BYTES)
    if doc is None or doc.get("rotate") != SNMP or doc.get("nonce") != nonce:
        return False
    os.unlink(path)
    return True


def ask(conn: sqlite3.Connection, kind: str, who: str) -> str:
    """Ask the engine to rotate KIND, record that in the history, and return
    the request's nonce. A request replaces the last one of its kind. Raises
    Unavailable, or OSError when the file can't be written (nothing is then
    recorded)."""
    if kind not in KINDS:
        raise ValueError(kind)
    if not available():
        raise Unavailable
    nonce = secrets.token_hex(16)
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        settings_store._record(conn, who, [(HISTORY_NAME, None,
                                            f"{KINDS[kind]}: rotation requested")])
        _write(f"{kind}.json", {"format": 1, "rotate": kind, "nonce": nonce,
                                "requested": _now()})
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return nonce


def _age(when) -> int | None:
    """Whole minutes since a UTC time in the files' form, or None."""
    if not isinstance(when, str) or not WHEN.fullmatch(when):
        return None
    try:
        then = calendar.timegm(time.strptime(when, "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, OverflowError):
        return None
    return max(0, round((time.time() - then) / 60))


def status(kind: str) -> dict | None:
    """Where the last rotation of KIND stands, for Ops, or None when none was
    asked for: `state` is "requested" until the engine says otherwise, then
    the engine's. `reason` is the engine's text for a failed or waiting one;
    `token_id` the new token's id."""
    req = _request(kind)
    st = _state(kind)
    if req is None:
        return None
    if st is None or st["nonce"] != req["nonce"]:
        return {"state": "requested", "ago": _age(req["requested"]), "reason": "",
                "token_id": None}
    reason = st.get("reason")
    return {"state": st["state"], "ago": _age(st.get("at")),
            "reason": reason[:300] if isinstance(reason, str) else "",
            "token_id": st["token_id"] if _number(st.get("token_id")) else None}


def db_refused() -> dict | None:
    """What Ops shows while the engine says that its database refuses the
    password in engine-secrets (#404), or None: how long ago the engine said
    so, and the commands that reset the database's password. Needs only the
    link folder: the engine writes the file before its setup, so a link file
    isn't needed."""
    doc = _read(os.path.join(LINK_DIR, DB_STATE))
    if doc is None or doc.get("state") != "refused":
        return None
    return {"ago": _age(doc.get("at")), "reset": RESET, "reset_units": RESET_UNITS}


def view(signed_in: bool) -> dict | None:
    """The Ops panel, or None without a managed monitoring engine."""
    if not available():
        return None
    return {"signed_in": signed_in, "token": status(TOKEN), "db": status(DB_PASSWORD),
            "restart": RESTART, "restart_units": RESTART_UNITS}


def acknowledge(settings) -> int | None:
    """After a poll in which LibreNMS answered: when the poll used the token
    in the link file, write that token's id to the acknowledgment file, so
    the engine may revoke the token it replaced. Returns the id when it wrote
    one. A poll with a token from a source entry acknowledges nothing, and
    the engine keeps both tokens. Raises OSError."""
    if not os.path.isdir(REQUESTS_DIR):
        return None
    try:
        link = managed.read_link(LINK_DIR)
    except managed.LinkProblem:
        return None
    used = settings.librenms_token
    if not _number(link.token_id) or not isinstance(used, str) or not used:
        return None
    if not hmac.compare_digest(used.encode(), link.token.encode()):
        return None
    ack = _read(os.path.join(REQUESTS_DIR, ACK))
    if ack and ack.get("token_id") == link.token_id:
        return None
    _write(ACK, {"format": 1, "token_id": link.token_id, "acknowledged": _now()})
    return link.token_id


def record_outcomes(conn: sqlite3.Connection) -> None:
    """Add to the history each rotation that ended since the last call, once:
    that it was done, or that it failed. Runs in the poll's own transaction,
    which commits it."""
    try:
        row = conn.execute("SELECT value FROM app_state WHERE key = ?",
                           (RECORDED_KEY,)).fetchone()
        recorded = json.loads(row[0] if row else "{}")
    except ValueError:
        recorded = {}
    if not isinstance(recorded, dict):
        recorded = {}
    changed = False
    for kind, label in KINDS.items():
        st = _state(kind)
        if st is None or st["state"] not in ("done", "failed") \
                or recorded.get(kind) == st["nonce"]:
            continue
        what = "rotated" if st["state"] == "done" else "rotation failed"
        settings_store._record(conn, HISTORY_ENGINE, [(HISTORY_NAME, None, f"{label}: {what}")])
        recorded[kind] = st["nonce"]
        changed = True
    if changed:
        db.set_state(conn, RECORDED_KEY, json.dumps(recorded))
