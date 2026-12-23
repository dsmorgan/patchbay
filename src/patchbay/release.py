"""Which release last migrated the database, and which moves are supported
(ADR-0006 rule 4).

The database records the highest release that has migrated it, in
`app_state` under `db_release`. On start, before anything writes, patchbay
compares that release with its own and refuses a move outside the table in
the ADR. A refusal writes nothing.

This module is the API for the other upgrade steps (a backup before a
migration, the notes for each release crossed, the model diff after an
upgrade). Call `assess(path)` before the first write; it never writes:

    start = release.assess(path)
    start.recorded      # the release the database came from, or None
    start.running       # this release
    start.is_upgrade    # True when this start migrates it forward
    start.refusal       # None, or the one-line reason to refuse

`db.init` records the running release once the migrations ran, and only when
it is later than the record: going back one minor keeps the newer record, so
a second step back is still refused.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote

from . import __version__, readonly

STATE_KEY = "db_release"

# The last minor of each major that has a next one, which the next major
# accepts as its only starting point (ADR-0006: "to the next major, from the
# last minor only"). The release that starts major N+1 adds an entry for N.
# A major missing here has no supported way to the next one. Major 0 needs no
# entry: before 1.0, any earlier release can upgrade.
LAST_MINOR: dict[int, int] = {}

Version = tuple[int, int, int]

# new: no database yet, or an empty one. unrecorded: a database from a
# release before the record existed. same: the record equals this release.
# upgrade: a later release than the record. back: an earlier release, inside
# the supported moves. refused: outside them.
Kind = Literal["new", "unrecorded", "same", "upgrade", "back", "refused"]


@dataclass(frozen=True)
class Start:
    kind: Kind
    running: str
    recorded: str | None = None     # the release that last migrated the database
    refusal: str | None = None      # the message to log, for a refused start

    @property
    def is_upgrade(self) -> bool:
        """This start migrates the database forward: from a later-recorded
        or an unrecorded (older) release to this one."""
        return self.kind in ("upgrade", "unrecorded")

    @property
    def supported(self) -> bool:
        return self.kind != "refused"


def parse(text: str) -> Version | None:
    """`1.4.3`, `v1.4.3`, `1.4.3+abc`, or `1.4` as a tuple; None if unreadable."""
    m = re.match(r"v?(\d+)\.(\d+)(?:\.(\d+))?", (text or "").strip())
    if not m:
        return None
    return int(m[1]), int(m[2]), int(m[3] or 0)


def _text(v: Version) -> str:
    return ".".join(map(str, v))


def move(recorded: Version, running: Version) -> tuple[Kind, str | None]:
    """The supported-moves table. Returns the kind of move and, for a
    refusal, what to tell the operator. Pure: tests drive it directly."""
    r_major, r_minor = recorded[:2]
    o_major, o_minor = running[:2]
    if r_major == o_major == 0:     # before 1.0: forward only, by full version
        if running == recorded:
            return "same", None
        if running > recorded:
            return "upgrade", None
        return "refused", _newer(recorded)
    if running == recorded:
        return "same", None
    if (o_major, o_minor) == (r_major, r_minor):    # patch moves, either way
        return ("upgrade" if running > recorded else "back"), None
    if o_major == r_major:
        if o_minor > r_minor:
            return "upgrade", None
        if o_minor == r_minor - 1:
            return "back", None
        return "refused", _newer(recorded)
    if o_major < r_major:
        return "refused", _newer(recorded)
    # a later major
    if o_major == r_major + 1:
        if r_major == 0:
            return "upgrade", None
        last = LAST_MINOR.get(r_major)
        if last is not None and r_minor == last:
            return "upgrade", None
        hint = f"{r_major}.{last}" if last is not None else f"the last {r_major}.x"
        return "refused", (f"the database was last migrated by patchbay "
                           f"{_text(recorded)}, and {_text(running)} starts only "
                           f"from the last {r_major}.x release. Install "
                           f"patchbay {hint} first, start it once, then move to "
                           f"{_text(running)}.")
    return "refused", (f"the database was last migrated by patchbay "
                       f"{_text(recorded)}, and {_text(running)} is more than one "
                       f"major version later. Install patchbay "
                       f"{recorded[0] + 1}.x first, then move on one major at a time.")


def _newer(recorded: Version) -> str:
    return (f"the database was last migrated by patchbay {_text(recorded)}, "
            f"and this release ({__version__}) can't go back to it. Install "
            f"patchbay {_text(recorded)} or a later release, or restore a backup "
            "of the database made before that upgrade.")


def recorded_release(conn: sqlite3.Connection) -> str | None:
    """The release recorded in this database, or None if there is no record."""
    try:
        row = conn.execute("SELECT value FROM app_state WHERE key = ?",
                           (STATE_KEY,)).fetchone()
    except sqlite3.OperationalError:    # no app_state table: not a patchbay db
        return None
    return row[0] if row else None


def record(conn: sqlite3.Connection, running: str | None = None) -> None:
    """Record the running release unless the database already records a later
    or equal one. Called by `db.init`, after the migrations."""
    running = running or __version__
    new = parse(running)
    if new is None:
        return
    old = parse(recorded_release(conn) or "")
    if old is None or new > old:
        conn.execute("INSERT INTO app_state (key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (STATE_KEY, _text(new)))
        conn.commit()   # as db.init's executescript does: leave no transaction open


def assess(path: str, running: str | None = None) -> Start:
    """Judge starting `running` (default: this release) on the database at
    `path`, without creating the file or writing anything: at most, SQLite
    undoes a write that a kill or a power loss cut off (readonly.py)."""
    running = running or __version__
    own = parse(running)
    try:
        conn = sqlite3.connect(f"file:{quote(path)}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error:       # no file yet (a read-only open creates none)
        return Start("new", running)
    try:
        conn = readonly.readable(conn, path, 10)
        # a crafted file's triggers and views mustn't call functions with side effects
        conn.execute("PRAGMA trusted_schema = OFF")
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'devices'").fetchone():
            return Start("new", running)
        text = recorded_release(conn)
    except sqlite3.Error as e:  # locked past the timeout, or not a database:
        # never guess "new" and migrate on a database that can't be judged
        if isinstance(e, readonly.CantRollBack):
            return Start("refused", running, refusal=f"{path}: {e}.")
        return Start("refused", running, refusal=f"can't read the database "
                     f"to check which release migrated it ({e}); nothing was changed.")
    finally:
        conn.close()
    if text is None:
        return Start("unrecorded", running)
    rec = parse(text)
    if rec is None or own is None:  # an unreadable record can't be judged; don't lock out
        return Start("unrecorded", running, text)
    kind, why = move(rec, own)
    return Start(kind, running, text, why)
