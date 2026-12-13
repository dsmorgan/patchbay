"""The sign-in password kept in the database, and first-run setup (#335).

A new install from the stack file has no env file, so it has nowhere to keep
a first password (ADR-0005 amendment). It starts in setup mode instead:
patchbay serves only the setup page until someone enters the setup code from
the container log and chooses a password.

Everything lives in `app_state`, outside every table that a settings export, a
snapshot, or the history reads:

* `password_hash`: the PBKDF2 hash of the password (the hash `auth` makes for
  `PATCHBAY_PASSWORD_HASH`), and `password_set`, when it was set.
* `setup_code_hash`: present while setup is pending. It holds the SHA-256 of
  the setup code, or an empty string between the creation of the database
  and the web service's first start, which makes a code and logs it. The
  code is never stored, so each start makes a new one and the old one stops
  working. Using the code, or `patchbay access set-password`, removes the row.

The env file wins. `PATCHBAY_AUTH`, `PATCHBAY_PASSWORD_HASH`, or
`PATCHBAY_PASSWORD` in the environment or the env file means the database
holds no say: `derive` adds nothing then, and nothing here changes the
password.

`derive` returns the environment variables that the database stands in for.
config.environment() puts them below the real ones, so everything that reads
`PATCHBAY_AUTH` or `PATCHBAY_PASSWORD_HASH` sees the stored password without
a code path of its own.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
import time
from dataclasses import dataclass
from typing import Mapping
from urllib.parse import quote

from . import settings_store

HASH_KEY = "password_hash"
SET_KEY = "password_set"
CODE_KEY = "setup_code_hash"
HISTORY_NAME = "password"       # history's name for a set or a change
SETUP_FLAG = "PATCHBAY_SETUP"   # in the derived map only, never read from the environment
LOCKING = ("PATCHBAY_AUTH", "PATCHBAY_PASSWORD_HASH", "PATCHBAY_PASSWORD")
MIN_LENGTH = 8
MAX_LENGTH = 256

# No 0, O, 1, I, or L: someone reads the code off a log and types it.
ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
CODE_CHARS = 8      # 8 of 31 symbols: 40 bits, behind the same brake as sign-in


@dataclass(frozen=True)
class State:
    password_hash: str | None = None
    set_at: float | None = None
    setup: bool = False         # setup mode: no password yet, and a code is pending

    @property
    def has_password(self) -> bool:
        return bool(self.password_hash)


def new_code() -> str:
    """`4F7K-92QM`."""
    chars = "".join(secrets.choice(ALPHABET) for _ in range(CODE_CHARS))
    return f"{chars[:4]}-{chars[4:]}"


def _normal(code: str) -> str:
    return "".join(c for c in code.upper() if c.isalnum())


def code_digest(code: str) -> str:
    return hashlib.sha256(_normal(code).encode()).hexdigest()


def code_matches(code: str, stored_hash: str) -> bool:
    """Constant-time. An empty stored hash (no code made yet) matches nothing."""
    if not stored_hash:
        return False
    return hmac.compare_digest(code_digest(code).encode(), stored_hash.encode())


def password_problem(password: str) -> str | None:
    """Why a new password is refused, or None."""
    if len(password) < MIN_LENGTH:
        return f"The password needs at least {MIN_LENGTH} characters."
    if len(password) > MAX_LENGTH:
        return f"The password can have at most {MAX_LENGTH} characters."
    return None


def read(conn: sqlite3.Connection) -> State:
    rows = dict(conn.execute("SELECT key, value FROM app_state WHERE key IN (?, ?, ?)",
                             (HASH_KEY, SET_KEY, CODE_KEY)))
    try:
        set_at = float(rows.get(SET_KEY, ""))
    except ValueError:
        set_at = None
    have = bool(rows.get(HASH_KEY))
    return State(rows.get(HASH_KEY) or None, set_at if have else None,
                 setup=CODE_KEY in rows and not have)


# What the last good read said, per database: a lock that outlasts the wait
# must not open the gate or close it on a guess.
_last: dict[str, State] = {}
# Until when a database that was busy isn't asked again, per database.
_quiet: dict[str, float] = {}

# The gate runs for every request and must not wait on SQLite (#109): a read
# gives up after this long, and a busy database isn't asked again for a second.
PEEK_TIMEOUT = 0.25
PEEK_BACKOFF = 1.0
UNREADABLE = State(password_hash="locked$unreadable")


def stored(db_path: str) -> State | None:
    """`read` for a request, on its own short, read-only connection. None
    when there is no database (or no table: not a patchbay database). A
    database that can't be read in time answers with the last state read, and
    when there is none, with a password that nothing matches: closed, never
    open."""
    if not db_path or not os.path.exists(db_path):
        return None
    if time.monotonic() < _quiet.get(db_path, 0.0):
        return _last.get(db_path, UNREADABLE)
    try:
        conn = sqlite3.connect(f"file:{quote(os.path.abspath(db_path))}?mode=ro", uri=True,
                               timeout=PEEK_TIMEOUT)
        try:
            state = read(conn)
        finally:
            conn.close()
    except sqlite3.Error as e:
        if "no such table" in str(e):
            return None
        _quiet[db_path] = time.monotonic() + PEEK_BACKOFF
        return _last.get(db_path, UNREADABLE)
    _last[db_path] = state
    return state


def env_lock(env) -> str | None:
    """The variable that stops the database from owning the password: set in
    the process environment or the env file (the two real maps), never the
    derived one. None when the database is free to."""
    for name in LOCKING:
        if any((m.get(name) or "").strip() for m in env.maps[:2]):
            return name
    return None


def derive(process: Mapping[str, str], file: Mapping[str, str]) -> dict[str, str]:
    """The variables the stored password stands in for. Nothing when the env
    file or the environment sets the sign-in mode or a password."""
    if any((m.get(name) or "").strip() for m in (process, file) for name in LOCKING):
        return {}
    path = process["PATCHBAY_DB"] if "PATCHBAY_DB" in process else file.get("PATCHBAY_DB")
    state = stored(path or "patchbay.db")
    if state is None:
        return {}
    if state.has_password:
        return {"PATCHBAY_AUTH": "password", "PATCHBAY_PASSWORD_HASH": state.password_hash}
    if state.setup:
        return {"PATCHBAY_AUTH": "password", SETUP_FLAG: "1"}
    return {}


# --- writes ----------------------------------------------------------------------

def mark_setup(conn: sqlite3.Connection) -> None:
    """Make a new database start in setup mode: a row with no code yet.
    premigrate calls it before db.init, so the table may not exist yet. Its
    definition is db.SCHEMA's, which then finds it made."""
    conn.execute("CREATE TABLE IF NOT EXISTS app_state ("
                 "key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO app_state (key, value) VALUES (?, '') "
                 "ON CONFLICT(key) DO NOTHING", (CODE_KEY,))
    conn.commit()


def issue_code(conn: sqlite3.Connection) -> str | None:
    """A fresh code for a database in setup mode, stored as a hash, replacing
    any earlier one. None when setup is over."""
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if read(conn).setup:
            code = new_code()
            conn.execute("UPDATE app_state SET value = ? WHERE key = ?",
                         (code_digest(code), CODE_KEY))
            conn.commit()
            return code
        conn.rollback()
        return None
    except BaseException:
        conn.rollback()
        raise


def set_password(conn: sqlite3.Connection, who: str, hashed: str, *,
                 code: str | None = None) -> bool:
    """Store a password hash (made by auth.hash_password), end setup mode, and
    record the change. With `code`, the write is single-use: it happens only
    while that code is the pending one, so two tries with the same code can't
    both succeed. False when the code is wrong or setup is over. Every
    session ends, because the sessions' fingerprint includes the hash."""
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        held = read(conn)
        if code is not None:
            row = conn.execute("SELECT value FROM app_state WHERE key = ?", (CODE_KEY,)).fetchone()
            if not held.setup or row is None or not code_matches(code, row[0]):
                conn.rollback()
                return False
        conn.execute("DELETE FROM app_state WHERE key IN (?, ?, ?)", (HASH_KEY, SET_KEY, CODE_KEY))
        conn.executemany("INSERT INTO app_state (key, value) VALUES (?, ?)",
                         [(HASH_KEY, hashed), (SET_KEY, repr(time.time()))])
        what = "setup" if code is not None else ("changed" if held.has_password else "set")
        settings_store._record(conn, who, [(HISTORY_NAME, "set" if held.has_password else None, what)])
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    _last.clear()       # the next read in this process sees what was just written
    _quiet.clear()
    return True
