"""Rotation of the monitoring engine's credentials from **Ops** (#353,
ADR-0007): its API token and its database password.

patchbay asks, and the engine acts: patchbay never holds the database
password, joins the engines' network, or uses the Docker socket. This module
is the only one that writes to the requests volume, which the stack file
mounts read-write in `patchbay` and `poller` and read-only in `monitor`. The
engine's script (images/monitor/setup.sh) reads it as root, and says how each
rotation went in a state file in the link volume, which patchbay reads.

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

In the link volume, written by the engine:

- `monitor-token-state.json`, `monitor-db-password-state.json`:
  `{"format": 1, "rotate": "<kind>", "nonce": "<the request's>",
  "state": "in-progress" | "waiting" | "done" | "failed", "reason": "<text>",
  "at": "<UTC time>"}`, and for the token, `"token_id": <the new token's id>`.

No file holds a secret. The history records that a rotation was asked for
and how it ended, never a value.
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

from . import db, settings_store

REQUESTS_DIR = "/run/patchbay/requests"
LINK_DIR = "/run/patchbay/link"
LINK_FILE = "monitor.json"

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

HISTORY_NAME = "engine_credential"     # history's name for a rotation
HISTORY_ENGINE = "monitoring engine"   # history's `who` for how one ended
# the last rotation of each kind whose end the history has
RECORDED_KEY = "rotation_recorded"

MAX_BYTES = 4096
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


def _read(path: str) -> dict | None:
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
            raw = f.read(MAX_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_BYTES:
        return None
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(doc, dict) or doc.get("format") != 1 or type(doc["format"]) is not int:
        return None
    return doc


def _write(name: str, doc: dict) -> None:
    """Write DOC to NAME in the requests volume: whole, to a new file beside
    it, then renamed over it. Raises OSError."""
    path = os.path.join(REQUESTS_DIR, name)
    tmp = os.path.join(REQUESTS_DIR, f".{name}.{os.getpid()}.{secrets.token_hex(4)}")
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
        dfd = os.open(REQUESTS_DIR, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)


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
    link = _read(os.path.join(LINK_DIR, LINK_FILE))
    used = settings.librenms_token
    if not link or not isinstance(link.get("token"), str) or not _number(link.get("token_id")) \
            or not isinstance(used, str) or not used:
        return None
    if not hmac.compare_digest(used.encode(), link["token"].encode()):
        return None
    ack = _read(os.path.join(REQUESTS_DIR, ACK))
    if ack and ack.get("token_id") == link["token_id"]:
        return None
    _write(ACK, {"format": 1, "token_id": link["token_id"], "acknowledged": _now()})
    return link["token_id"]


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
