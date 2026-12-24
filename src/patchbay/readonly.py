"""Open the database read-only, also after a write to it was cut off (#663).

A kill or a power loss in the middle of a large write leaves a rollback
journal beside the database. SQLite undoes that write the next time a
connection that may write reads the database. A `mode=ro` one can't, and
fails with SQLITE_READONLY_ROLLBACK, however often it tries. So `connect`
answers that one error by reading once through a connection that may write,
and then opens `mode=ro` again. It changes nothing else: SQLite decides under
its own locks whether the journal is a dead process's, waits for a process
that still writes, and restores what was last committed. Never delete or
rename a journal here: without it, a half-written database stays that way.

A leftover -wal needs none of this: a `mode=ro` connection reads through it.

While `<database>.migrating` exists, the journal can be an unfinished
migration's, and only `premigrate._recover` may roll it back: the rollback
changes the file's modification time, which that code compares with the
marker's first to see whether another process wrote the database since.
"""
from __future__ import annotations

import logging
import os
import sqlite3
from urllib.parse import quote

MARKER_SUFFIX = ".migrating"    # premigrate's marker, beside the database

log = logging.getLogger(__name__)


class CantRollBack(sqlite3.OperationalError):
    """A write was cut off, and this process can't or mustn't undo it. The text says what
    to do. It names no path: `db.is_busy` looks for words in it."""


def uri(path: str, mode: str) -> str:
    """Neither mode, `ro` or `rw`, creates a missing file."""
    return f"file:{quote(os.path.abspath(path))}?mode={mode}"


def _probe(conn: sqlite3.Connection) -> None:
    # a crafted file's triggers and views mustn't call functions with side effects
    conn.execute("PRAGMA trusted_schema = OFF")
    conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()


def _needs_rollback(e: sqlite3.Error) -> bool:
    return getattr(e, "sqlite_errorcode", None) == sqlite3.SQLITE_READONLY_ROLLBACK


def _roll_back(path: str, timeout: float) -> sqlite3.Error | None:
    """Let SQLite undo the write that was cut off. Returns what stopped it."""
    try:
        conn = sqlite3.connect(uri(path, "rw"), uri=True, timeout=timeout)
        try:
            _probe(conn)
        finally:
            conn.close()
    except sqlite3.Error as e:
        return e
    return None


def readable(conn: sqlite3.Connection, path: str, timeout: float, *,
             recovering: bool = False) -> sqlite3.Connection:
    """`conn`, a `mode=ro` connection to `path`, once it can read: itself, or
    a new one after a rollback. Raises sqlite3.Error, with `conn` closed, when
    the database can't be read. `recovering`: the caller is the one that may
    roll back an unfinished migration."""
    try:
        _probe(conn)
        return conn
    except sqlite3.Error as e:
        conn.close()
        if not _needs_rollback(e):
            raise
        if not recovering and os.path.exists(os.path.abspath(path) + MARKER_SUFFIX):
            raise CantRollBack(
                "an upgrade of the database was cut off. Start the web service or the "
                "poller: it puts back the backup from before the upgrade") from e
    why = _roll_back(path, timeout)
    conn = sqlite3.connect(uri(path, "ro"), uri=True, timeout=timeout)
    try:
        _probe(conn)
    except sqlite3.Error as e:
        conn.close()
        if why is None or not _needs_rollback(e):
            raise
        if getattr(why, "sqlite_errorcode", 0) & 0xff == sqlite3.SQLITE_BUSY:
            raise why   # another process has it: worth another try later
        raise CantRollBack(
            f"a write to the database was cut off, and patchbay can't undo it ({why}). "
            f"patchbay must be able to write the database file, the -journal file "
            f"beside it, and their folder: fix what stops it (their owner or "
            f"permissions, a read-only mount, a full disk), then try again. Keep the "
            f"-journal file: without it, the database is damaged") from why
    log.warning("undid a write to %s that was cut off", path)
    return conn


def connect(path: str, timeout: float, *, recovering: bool = False) -> sqlite3.Connection:
    """A `mode=ro` connection that can read `path`. Never creates the file.
    Raises sqlite3.Error, also for a database that is still locked after
    `timeout` seconds."""
    return readable(sqlite3.connect(uri(path, "ro"), uri=True, timeout=timeout),
                    path, timeout, recovering=recovering)
