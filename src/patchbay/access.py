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

The env file wins. `PATCHBAY_AUTH` in the environment or the env file owns
the mode and the password, and `derive` adds nothing. A password there
(`PATCHBAY_PASSWORD_HASH` or `PATCHBAY_PASSWORD`) without the mode turns
sign-in on with that password, whatever the database holds: only
`PATCHBAY_AUTH=none` turns sign-in off. While any of the three is set,
nothing here changes the password.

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
from collections import ChainMap
from typing import Mapping
from urllib.parse import quote

from . import settings_store

HASH_KEY = "password_hash"
SET_KEY = "password_set"
CODE_KEY = "setup_code_hash"
HISTORY_NAME = "password"       # history's name for a set or a change
SETUP_FLAG = "PATCHBAY_SETUP"   # in the derived map only, never read from the environment
UNREADABLE_FLAG = "PATCHBAY_SIGNIN_UNREADABLE"  # likewise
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


# What the last good read said, per database, and when (time.monotonic()).
_last: dict[str, tuple[State, float]] = {}
# Until when a database that was busy isn't asked again, per database.
_quiet: dict[str, float] = {}

# The gate runs for every request and must not wait on SQLite (#109), and
# config.environment() runs several times per request and in every poll: a
# read is good for FRESH seconds (this process's own writes forget it at
# once), a read gives up after PEEK_TIMEOUT, and a busy database isn't asked
# again for PEEK_BACKOFF. A process's first read, with nothing to fall back
# on, waits FIRST_TIMEOUT; `patchbay web` makes that read itself at the start,
# with a longer wait, so its gate always has a read to fall back on.
FRESH = 1.0
PEEK_TIMEOUT = 0.25
PEEK_BACKOFF = 1.0
FIRST_TIMEOUT = 1.0


class _Unknown:
    """A database that this process has never read, and can't read now."""

    def __repr__(self) -> str:
        return "UNKNOWN"


UNKNOWN = _Unknown()


def forget() -> None:
    """Drop what this process remembers, so the next read asks the database."""
    _last.clear()
    _quiet.clear()


def stored(db_path: str, *, timeout: float | None = None) -> State | _Unknown | None:
    """`read` for a request, on its own short, read-only connection. None
    when there is no database (or no table: not a patchbay database).

    A database that can't be read in time answers with the last state this
    process read from it. One that this process has never read answers
    UNKNOWN: patchbay can't tell an install that has a password from one that
    has sign-in off, and guessing either way is wrong. Guessing "off" would
    open an install that has a password, and guessing "on" would lock out an
    install that runs with sign-in off, and make the poller act as if sign-in
    were on (rule 4)."""
    if not db_path or not os.path.exists(db_path):
        return None
    now = time.monotonic()
    held = _last.get(db_path)
    if held and now - held[1] < FRESH:
        return held[0]
    fallback = held[0] if held else UNKNOWN
    if timeout is None:     # a caller that names its wait asks even a busy database
        if now < _quiet.get(db_path, 0.0):
            return fallback
        timeout = PEEK_TIMEOUT if held else FIRST_TIMEOUT
    try:
        conn = sqlite3.connect(f"file:{quote(os.path.abspath(db_path))}?mode=ro", uri=True,
                               timeout=timeout)
        try:
            state = read(conn)
        finally:
            conn.close()
    except sqlite3.Error as e:
        if "no such table" in str(e):
            return None
        _quiet[db_path] = time.monotonic() + PEEK_BACKOFF
        return fallback
    _last[db_path] = (state, time.monotonic())
    return state


def env_lock(env) -> str | None:
    """The variable that stops the database from owning the password: set in
    the process environment or the env file (the two real maps), never the
    derived one. None when the database is free to."""
    for name in LOCKING:
        if any((m.get(name) or "").strip() for m in env.maps[:2]):
            return name
    return None


def env_mode(env) -> bool:
    """Whether the process environment or the env file sets `PATCHBAY_AUTH`."""
    return any((m.get("PATCHBAY_AUTH") or "").strip() for m in env.maps[:2])


def derive(process: Mapping[str, str], file: Mapping[str, str]) -> dict[str, str]:
    """The variables the stored password stands in for, each only where the
    environment and the env file leave it unset.

    `PATCHBAY_AUTH` there owns the mode and the password, so nothing comes
    from the database. A password there (`PATCHBAY_PASSWORD_HASH` or
    `PATCHBAY_PASSWORD`) turns sign-in on with that password, and beats a
    stored one: a password in the env file never leaves an install open, and
    the database isn't read at all.
    UNREADABLE_FLAG says that the database couldn't be read: the web service
    answers 503 until it can."""
    real = ChainMap(process, file)

    def given(name: str) -> bool:
        return bool((real.get(name) or "").strip())

    if given("PATCHBAY_AUTH"):
        return {}
    env_password = given("PATCHBAY_PASSWORD_HASH") or given("PATCHBAY_PASSWORD")
    if env_password:
        return {"PATCHBAY_AUTH": "password"}
    state = stored(real.get("PATCHBAY_DB", "patchbay.db"))     # as load_settings finds it
    if state is None:
        return {}
    if state is UNKNOWN:
        return {UNREADABLE_FLAG: "1"}
    if state.has_password:
        return {"PATCHBAY_AUTH": "password", "PATCHBAY_PASSWORD_HASH": state.password_hash}
    if state.setup:
        return {"PATCHBAY_AUTH": "password", SETUP_FLAG: "1"}
    return {}


# --- writes ----------------------------------------------------------------------

def mark_setup(conn: sqlite3.Connection) -> None:
    """Make a new database start in setup mode: a row with no code yet.
    premigrate calls it before db.init, so the table may not exist yet. Its
    definition is db.SCHEMA's, which then finds it made. The caller opens the
    transaction first: Python runs a CREATE TABLE outside one, and a peer
    that read app_state without this row would see sign-in off."""
    conn.execute("CREATE TABLE IF NOT EXISTS app_state ("
                 "key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO app_state (key, value) VALUES (?, '') "
                 "ON CONFLICT(key) DO NOTHING", (CODE_KEY,))
    conn.commit()
    forget()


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
            forget()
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
    forget()        # the next read in this process sees what was just written
    return True
