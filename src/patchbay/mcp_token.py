"""The MCP token you create on Settings (ADR-0005 amendment, #340).

The database keeps only a SHA-256 hash of the token and when it was made, in
`app_state`, outside every table that a settings export, a snapshot, or the
history reads. The token itself is shown once, by the response that creates
it, and exists nowhere else.

A fast hash is enough here, where a password needs a slow one: the token is
256 random bits from `secrets`, so there is nothing to guess, and a slow hash
would only add cost to each `/mcp` request.

The gate (auth.mcp_gate) reads the hash on each request, so a new or revoked
token applies without a restart. `PATCHBAY_MCP_TOKEN` in the environment wins:
while it is set, only that token opens `/mcp`, and the stored one waits,
unused, until the variable goes.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
import time
from urllib.parse import quote

from . import settings_store

HASH_KEY = "mcp_token_hash"
CREATED_KEY = "mcp_token_created"
HISTORY_NAME = "mcp_token"      # history's name for a create or a revoke
BYTES = 32                      # 256 bits, as 43 URL-safe characters


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def matches(token: str, stored_hash: str) -> bool:
    """Constant-time comparison of a presented token with the stored hash."""
    return hmac.compare_digest(digest(token).encode(), stored_hash.encode())


def read(conn: sqlite3.Connection) -> tuple[str, float] | None:
    """The stored hash and the time it was made, or None without a token."""
    rows = dict(conn.execute("SELECT key, value FROM app_state WHERE key IN (?, ?)",
                             (HASH_KEY, CREATED_KEY)))
    if not rows.get(HASH_KEY):
        return None
    try:
        created = float(rows.get(CREATED_KEY, ""))
    except ValueError:
        created = 0.0
    return rows[HASH_KEY], created


def version(held: tuple[str, float] | None) -> str:
    """A short name for the token that exists, for a form to say which one it
    saw: a create or revoke that saw another one is refused, so a reload or a
    second tab can't replace a token that was just shown."""
    return held[0][:16] if held else ""


def stored(db_path: str) -> tuple[str, float] | None:
    """`read` for a request: its own short, read-only connection. A missing
    or unreadable database holds no token, so `/mcp` stays closed."""
    if not os.path.exists(db_path):
        return None
    try:
        conn = sqlite3.connect(f"file:{quote(os.path.abspath(db_path))}?mode=ro", uri=True, timeout=5)
        try:
            return read(conn)
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def create(conn: sqlite3.Connection, who: str) -> str:
    """Make a token, store its hash in place of any earlier one, record it,
    and return the token. This is the only place the token exists."""
    token = secrets.token_urlsafe(BYTES)
    now = time.time()
    _write(conn, who, "created", {HASH_KEY: digest(token), CREATED_KEY: repr(now)})
    return token


def revoke(conn: sqlite3.Connection, who: str) -> bool:
    """Remove the stored token. False when there was none."""
    return _write(conn, who, "revoked", {})


def _write(conn: sqlite3.Connection, who: str, what: str, values: dict[str, str]) -> bool:
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        had = read(conn) is not None
        if what == "revoked" and not had:
            conn.rollback()
            return False
        conn.execute("DELETE FROM app_state WHERE key IN (?, ?)", (HASH_KEY, CREATED_KEY))
        conn.executemany("INSERT INTO app_state (key, value) VALUES (?, ?)", values.items())
        settings_store._record(conn, who, [(HISTORY_NAME, "set" if had else None, what)])
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return True
