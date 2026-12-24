"""Which release last migrated the database, and which moves are supported
(ADR-0006 rule 4).

The database records the highest release that has migrated it, in
`app_state` under `db_release`. On start, before anything writes, patchbay
compares that release with its own and refuses a move outside the table in
the ADR. A refusal writes nothing. Moves go forward; the one way back on the
same database is to an earlier patch of the same minor, from 1.0. The way back
further is the pre-upgrade backup.

`FLOOR` is the oldest release whose database this one upgrades (#441). An
older database is refused, and so is one that holds data and no record: the
releases before 0.35.0 wrote none. A record that can't be parsed says nothing
about its database, so the columns decide (`db.missing_columns`). With every
column that FLOOR's have, it locks nobody out: it counts as this release's,
`premigrate.prepare` takes a backup first in case it was older, and `db.init`
warns and writes it again (`upgrade_notes.on_migrated`). Without them, it is
from before FLOOR, and refused as such: nothing here can add them.

This module is the API for the other upgrade steps (a backup before a
migration, the notes for each release crossed, the model diff after an
upgrade). Call `assess(path)` before the first write; it never writes:

    start = release.assess(path)
    start.recorded      # the release the database came from, or None
    start.running       # this release
    start.is_upgrade    # True when this start migrates it forward
    start.refusal       # None, or the one-line reason to refuse
    start.too_old       # True when that reason is the floor

`db.init` records the running release once the migrations ran, and only when
it is later than the record: going back a patch keeps the newer record.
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
# entry: any release from FLOOR on can upgrade.
LAST_MINOR: dict[int, int] = {}

# The oldest release whose database this one upgrades (#441), and how messages
# name the releases to install first: also an image tag, without the `.x`.
FLOOR: tuple[int, int, int] = (0, 49, 0)
FLOOR_TAG = f"{FLOOR[0]}.{FLOOR[1]}"
FLOOR_MINOR = f"{FLOOR_TAG}.x"

# The last minor whose `db.init` adds the columns from before FLOOR to a database
# that lost them: 0.52.0 removed those migrations (#441). It never changes, and it
# opens no database that a later release has run on.
LAST_ADDING: tuple[int, int] = (0, 51)
LAST_ADDING_TAG = f"{LAST_ADDING[0]}.{LAST_ADDING[1]}"

# What app_state can hold before `record` runs for the first time: what
# db.init writes on the way, and what premigrate marks a new stack install
# with before it (the setup code's row, and the wizard's). A database with
# nothing else in it is a first start that a peer is still making, or that was
# cut off: new, not old. tests/test_release.py compares this with db.init.
# `interfaces_reporters_backfilled` is from a first start of 0.49.0 to 0.51.0.
BEFORE_RECORD = frozenset({
    "redaction_key", "config_redaction_version", "interfaces_reporters_backfilled",
    "numbers_repaired", "setup_code_hash", "setup_wizard", "installed_at"})

Version = tuple[int, int, int]

# new: no database yet, or an empty one. same: the record equals this release,
# or can't be parsed. upgrade: a later release than the record. back: an
# earlier patch of the recorded minor, from 1.0. refused: outside them, or older
# than FLOOR, or without columns that it needs, or unreadable.
Kind = Literal["new", "same", "upgrade", "back", "refused"]


class TooOld(sqlite3.DatabaseError):
    """The database is from before FLOOR: `db.init` changed nothing."""


class Incomplete(sqlite3.DatabaseError):
    """The database lacks columns that no migration here adds, whatever its
    record says: `db.init` doesn't record this release in it. `assess` refuses
    one at each start; a database that changes under a running service is only
    checked again when `db.init` is about to record a release."""


@dataclass(frozen=True)
class Start:
    kind: Kind
    running: str
    recorded: str | None = None     # the release that last migrated the database
    refusal: str | None = None      # the message to log, for a refused start
    too_old: bool = False           # refused because it is from before FLOOR
    incomplete: bool = False        # refused because it lacks columns (`why_incomplete`)

    @property
    def is_upgrade(self) -> bool:
        """This start migrates the database forward, from an earlier release."""
        return self.kind == "upgrade"

    @property
    def damaged(self) -> bool:
        """There is a record, and it can't be parsed."""
        return self.kind == "same" and parse(self.recorded or "") is None

    @property
    def supported(self) -> bool:
        return self.kind != "refused"


def parse(text: str) -> Version | None:
    """`1.4.3`, `v1.4.3`, `1.4.3+abc`, or `1.4` as a tuple; None if unreadable.
    No release has a number of ten digits, and int() refuses thousands."""
    m = re.match(r"v?(\d+)\.(\d+)(?:\.(\d+))?", (text or "").strip())
    if not m or any(len(n or "") > 9 for n in m.groups()):
        return None
    return int(m[1]), int(m[2]), int(m[3] or 0)


def _text(v: Version) -> str:
    return ".".join(map(str, v))


def move(recorded: Version, running: Version) -> tuple[Kind, str | None]:
    """The supported-moves table. Returns the kind of move and, for a
    refusal, what to tell the operator. Pure: tests drive it directly."""
    r_major, r_minor = recorded[:2]
    o_major, o_minor = running[:2]
    if recorded < FLOOR and recorded <= running:
        return "refused", _start_first(_text(recorded), _text(running))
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


def why_too_old(recorded: str | None, running: str | None = None) -> str:
    """Why FLOOR refuses a database that records `recorded`, as what follows
    its name. The caller adds what to do."""
    v = parse(recorded or "")       # never the stored text itself
    was = (f"was last migrated by patchbay {_text(v)}" if v else
           "has no record of the release that last migrated it, as before 0.35.0"
           if recorded is None else
           "has a damaged record of the release that last migrated it and lacks columns that "
           f"every database from {_text(FLOOR)} on has")
    return (f"{was}, and patchbay {running or __version__} upgrades only a database "
            f"that {_text(FLOOR)} or later has run on")


def _start_first(recorded: str | None, running: str) -> str:
    return (f"the database {why_too_old(recorded, running)}. Nothing was changed. "
            f"Install patchbay {FLOOR_MINOR} first, start it, and let it poll once. "
            f"Then install {running} again.")


def can_add_columns(recorded: str | None) -> bool:
    """Whether LAST_ADDING opens a database that records `recorded`."""
    v = parse(recorded or "")
    return v is None or v[:2] <= LAST_ADDING


def why_incomplete(lacks: dict[str, list[str]], recorded: str | None,
                   running: str | None = None) -> str:
    """The refusal of a database that lacks columns (`db.missing_columns`), with
    the ways on: the one that keeps the data first."""
    running = running or __version__
    names = ", ".join(f"{t}.{c}" for t, columns in lacks.items() for c in columns)
    why = (f"the database lacks columns that patchbay {running} needs and can't add: {names}. "
           "Something damaged or changed it. Nothing was changed.")
    backup = "restore a backup from before the damage with `patchbay restore`."
    if not can_add_columns(recorded):
        return f"{why} To go on, {backup}"
    return (f"{why} patchbay {LAST_ADDING_TAG}.x can add them and keep your data: install it, start "
            f"it, and let it poll once. Then install {running} again. If this message comes back, "
            f"{backup}")


def _newer(recorded: Version) -> str:
    return (f"the database was last migrated by patchbay {_text(recorded)}, "
            f"and this release ({__version__}) can't go back to it. Install "
            f"patchbay {_text(recorded)} or a later release, or restore a backup "
            "of the database made before that upgrade.")


def recorded_release(conn: sqlite3.Connection) -> str | None:
    """The release recorded in this database, or None if there is no record.
    A database that can't be read raises: no record means an old database. A
    damaged record is still a record, whatever bytes it holds."""
    try:
        row = conn.execute("SELECT CAST(value AS BLOB) FROM app_state WHERE key = ?",
                           (STATE_KEY,)).fetchone()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e):   # no app_state: not a patchbay db, or a new one
            return None
        raise
    return (row[0] or b"").decode("utf-8", "replace") if row else None


def _holds_data(conn: sqlite3.Connection) -> bool:
    """Whether the database holds anything that a first start doesn't write
    before it records the release (BEFORE_RECORD)."""
    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' "
                                 "AND name NOT LIKE 'sqlite!_%' ESCAPE '!'").fetchall():
        if table == "app_state":
            if {k for (k,) in conn.execute("SELECT key FROM app_state")} - BEFORE_RECORD:
                return True
        else:
            name = table.replace('"', '""')
            if conn.execute(f'SELECT 1 FROM "{name}" LIMIT 1').fetchone():
                return True
    return False


def judge(conn: sqlite3.Connection, running: str | None = None) -> Start:
    """`assess` for a database that is open. Only reads."""
    running = running or __version__
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'devices'").fetchone():
        return Start("new", running)
    text = recorded_release(conn)
    if text is None:
        if not _holds_data(conn):
            return Start("new", running)
        # a peer's first start may have recorded itself, then stored
        # something, between the two reads: the record comes first
        text = recorded_release(conn)
        if text is None:
            return Start("refused", running, None, _start_first(None, running), too_old=True)
    rec, own = parse(text), parse(running)
    if rec is None or own is None:  # a damaged record can't be judged; don't lock out
        from . import db            # it imports this module
        if rec is None and db.missing_columns(conn, db.ADDED_SINCE_FLOOR):
            return Start("refused", running, text, _start_first(text, running), too_old=True)
        return Start("same", running, text)
    kind, why = move(rec, own)
    return Start(kind, running, text, why, too_old=rec < FLOOR and rec <= own)


def refuse_too_old(conn: sqlite3.Connection) -> str | None:
    """Raise TooOld when this release doesn't upgrade the open database; else
    return the release it records. `db.init` calls it before it writes, so that
    no way in skips the floor: a start and the commands judge the database
    first (premigrate.prepare), but its file can be replaced under a running
    service."""
    start = judge(conn)
    if start.too_old:
        raise TooOld(start.refusal)
    return start.recorded


def will_record(recorded: str | None, running: str | None = None) -> bool:
    """Whether `record` writes the running release over `recorded`: not over a
    later or equal one."""
    new, old = parse(running or __version__), parse(recorded or "")
    return new is not None and (old is None or new > old)


def record(conn: sqlite3.Connection, running: str | None = None) -> None:
    """Record the running release unless the database already records a later
    or equal one. Called by `db.init`, after the migrations and the check that
    every column is there (`db.missing_columns`)."""
    running = running or __version__
    if will_record(recorded_release(conn), running):
        conn.execute("INSERT INTO app_state (key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (STATE_KEY, _text(parse(running))))
        conn.commit()   # as db.init's executescript does: leave no transaction open


def assess(path: str, running: str | None = None) -> Start:
    """Judge starting `running` (default: this release) on the database at
    `path`, without creating the file or writing anything: at most, SQLite
    undoes a write that a kill or a power loss cut off (readonly.py)."""
    running = running or __version__
    try:
        conn = sqlite3.connect(f"file:{quote(path)}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error:       # no file yet (a read-only open creates none)
        return Start("new", running)
    try:
        conn = readonly.readable(conn, path, 10)
        # a crafted file's triggers and views mustn't call functions with side effects
        conn.execute("PRAGMA trusted_schema = OFF")
        start = judge(conn, running)
        if start.kind in ("new", "refused"):    # db.init makes a new one's tables whole
            return start
        # not in `judge`: each request calls that, and a start is often enough
        from . import db
        lacks = db.missing_columns(conn, db.ADDED_SINCE_FLOOR)
        return start if not lacks else Start(
            "refused", running, start.recorded, incomplete=True,
            refusal=why_incomplete(lacks, start.recorded, running))
    except sqlite3.Error as e:  # locked past the timeout, or not a database:
        # never guess "new" and migrate on a database that can't be judged
        if isinstance(e, readonly.CantRollBack):
            return Start("refused", running, refusal=f"{path}: {e}.")
        return Start("refused", running, refusal=f"can't read the database "
                     f"to check which release migrated it ({e}); nothing was changed.")
    finally:
        conn.close()
