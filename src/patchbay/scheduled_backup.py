"""Scheduled backups of the database (#341): the poller writes one a day into
`<data dir>/backups`, keeps the newest few, and **Settings** and **Ops** say
how the last one went. A signed-in session can download a backup
(`/backups`), and make one now, on **Ops** and on the last screen of setup
(#698).

A backup is made with `db.backup`, the method of `patchbay backup`: SQLite's
backup API, mode 600, written under a temporary name and renamed after an
integrity check. It shares the folder with the backups an upgrade takes
(`premigrate`, #325) and with the files that `patchbay backup` writes, so the
name is the contract:

    scheduled-<YYYYmmddTHHMMSSZ>.db        UTC, the poller's
    on-demand-<YYYYmmddTHHMMSSZ>.db        UTC, **Back up now**'s

Each kind has its own retention, so neither pushes the other out: `backup_keep`
for the scheduled ones, the newest `KEEP_ON_DEMAND` for the others. They remove only files
with exactly these name patterns, and leftover `.partial` files of them: never a `pre-upgrade-*` backup, and never a file that
`patchbay backup` wrote. A backup never goes to the delivery directory of
snapshots, which is meant for a sync client: if the delivery directory holds
the backup folder, the backup fails and says why.

When one runs: the poller's step (`run`) takes one once a day, at the first
poll at or after `backup_at` (default 03:00, the poller's local time, which
is the container's `TZ`: patchbay has no time zone setting of its own), and
once more an hour after a failure, until one succeeds. The web process takes
one only when someone selects **Back up now** (`take_now`), with the schedule on or
off; that never counts as the day's scheduled backup. The schedule is on unless
someone turned it off. Before #715, an upgraded install took none until someone
answered a review item on **Ops**; `upgrade_notes.on_migrated` closes one that is
still open.

A backup failure never fails a poll: it is stored, logged as one line, and
shown on **Settings** and **Ops**.

Which backups can be downloaded: those two kinds, the ones an upgrade took,
and the files `patchbay backup` names itself (`patchbay-*.db`), directly in the
backup folder, as regular files. A file of another name isn't offered.
"""
from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
from datetime import datetime, timezone
from typing import Any, Iterator

from . import access, db, mcp_token, premigrate, readonly, settings_store, upgrade_notes

log = logging.getLogger(__name__)

CHOICE = upgrade_notes.BACKUP_CHOICE    # the review item's behavior name
STATE_KEY = "scheduled_backup"      # {"day", "at", "ok", "name", "size", "error"}
PREFIX = "scheduled-"
DEFAULT_AT = "03:00"
DEFAULT_KEEP = 7
RETRY_S = 3600.0                    # a failed backup is tried again this much later
PARTIAL_AGE_S = 3600.0              # a .partial this old is a crashed run's

ON_DEMAND = "on-demand-"
KEEP_ON_DEMAND = 5
SPARE = 64 * 1024 ** 2              # free space that a backup leaves

_NAME = re.compile(r"scheduled-(?P<at>\d{8}T\d{6}Z)\.db\Z")
_ON_DEMAND = re.compile(r"on-demand-(?P<at>\d{8}T\d{6}Z)\.db\Z")
_PARTIAL = re.compile(r"(?:scheduled|on-demand)-\d{8}T\d{6}Z\.db\.partial(?:-journal)?\Z")
_MANUAL = re.compile(r"patchbay-[A-Za-z0-9._-]{1,100}\.db\Z")


def backup_name(now: float | None = None, prefix: str = PREFIX) -> str:
    stamp = datetime.fromtimestamp(time.time() if now is None else now,
                                   timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{prefix}{stamp}.db"


def listing(directory: str, kind: re.Pattern[str] = _NAME) -> list[str]:
    """Full paths of the scheduled backups in `directory`, or of those of
    another `kind`, newest first."""
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    return [os.path.join(directory, n) for n in sorted(
        (n for n in names if kind.match(n)), reverse=True)]


def prune(directory: str, keep: int, *, spare: str | None = None,
          kind: re.Pattern[str] = _NAME) -> list[str]:
    """Remove all but the newest `keep` backups of a `kind`, never `spare` (the
    one just taken). 0 keeps every backup. Returns what it removed."""
    gone: list[str] = []
    found = listing(directory, kind)
    if keep > 0:
        if spare in found:
            found.remove(spare)
            keep -= 1
        for path in found[max(keep, 0):]:
            with contextlib.suppress(OSError):
                os.remove(path)
                gone.append(path)
    return gone


def sweep(directory: str, now: float | None = None) -> list[str]:
    """Remove each `.partial` of either kind, and its journal, that a crash left
    more than an hour ago. Returns what it removed. Call it only as the one that
    `_running` lets in: a slow copy can be that old and still run."""
    gone: list[str] = []
    now = time.time() if now is None else now
    with contextlib.suppress(OSError):
        for n in os.listdir(directory):
            p = os.path.join(directory, n)
            if _PARTIAL.match(n) and now - os.lstat(p).st_mtime > PARTIAL_AGE_S:
                with contextlib.suppress(OSError):
                    os.remove(p)
                    gone.append(p)
    return gone


# --- what can be downloaded -------------------------------------------------------

def kind_of(name: str) -> str | None:
    """`scheduled`, `on-demand`, `upgrade`, or `manual` for a name that may be
    downloaded."""
    if "\x00" in name:
        return None
    if _NAME.match(name):
        return "scheduled"
    if _ON_DEMAND.match(name):
        return "on-demand"
    if premigrate._NAME.match(name) and "\n" not in name and len(name) <= 200:
        return "upgrade"
    if _MANUAL.match(name):
        return "manual"
    return None


def downloadable(directory: str) -> list[dict]:
    """The backups to offer, newest first: name, kind, size, and mtime."""
    out = []
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    for n in names:
        kind = kind_of(n)
        if kind is None:
            continue
        try:
            st = os.lstat(os.path.join(directory, n))
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):     # not a link, not a folder
            continue
        out.append({"name": n, "kind": kind, "size": st.st_size, "mtime": st.st_mtime})
    return sorted(out, key=lambda b: (b["mtime"], b["name"]), reverse=True)


def path_for(directory: str, name: Any) -> str | None:
    """The file to send for a requested name, or None. Only a name that
    `kind_of` accepts, found directly in `directory` as a regular file: a
    name with a separator, a dot-dot, or a link never matches."""
    if not isinstance(name, str) or kind_of(name) is None or name != os.path.basename(name):
        return None
    path = os.path.join(directory, name)
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
    except (OSError, ValueError):
        return None
    if os.path.dirname(os.path.realpath(path)) != os.path.realpath(directory):
        return None
    return path


# --- what a backup holds ------------------------------------------------------------

def _changes(conn: sqlite3.Connection) -> tuple[tuple, bool]:
    """What tells two states of an install apart: the newest line of the
    settings' history, which every change to the settings, the devices, a
    credential, or the password writes, and the hashes of the password and the MCP
    token, because `patchbay restore` keeps the live ones. The line's time counts too: after
    a restore, new changes take the numbers of the ones left behind. And whether
    a person made any change: the first start's import and the env file's sources
    aren't that. The hashes are only for comparing: never show or log them."""
    newest = conn.execute("SELECT id, ts FROM settings_history WHERE who != ? "
                          "ORDER BY id DESC LIMIT 1", (settings_store.FIRST_START,)).fetchone()
    kept = conn.execute("SELECT key, value FROM app_state WHERE key IN (?, ?) ORDER BY key",
                        (access.HASH_KEY, mcp_token.HASH_KEY)).fetchall()
    person = conn.execute("SELECT 1 FROM settings_history WHERE who NOT IN (?, ?) LIMIT 1",
                          (settings_store.FIRST_START, settings_store.ENV_FILE)).fetchone()
    # plain tuples: the live connection gives sqlite3.Row, which equals no tuple
    return (tuple(newest or ()), tuple(map(tuple, kept))), bool(kept or person)


def holds(conn: sqlite3.Connection, directory: str, name: str) -> str | None:
    """What a backup has of the settings, devices, credentials, and password as
    they are now: `all`, `some`, or `none`, as the one that a new install's first
    poll makes, before anyone set anything up (#698). None when it can't be told,
    or nobody has changed anything."""
    path = path_for(directory, name)
    if path is None:
        return None
    try:
        now, touched = _changes(conn)
        with contextlib.closing(readonly.connect(path, 1)) as backup:
            then, then_touched = _changes(backup)
    except (OSError, sqlite3.Error):
        return None
    if now == then:
        return "all" if touched else None
    return "none" if touched and not then_touched else "some"


# --- the schedule -----------------------------------------------------------------

def state(conn: sqlite3.Connection) -> dict:
    """The last attempt: `day` (local date), `at` (epoch), `ok`, `name`,
    `size`, `error`. Empty when none ran or the row is unreadable."""
    try:
        raw = json.loads(db.get_state(conn, STATE_KEY) or "null")
    except (ValueError, sqlite3.Error):
        return {}
    if not isinstance(raw, dict):
        return {}
    num = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    text = lambda v: v if isinstance(v, str) else None
    return {"day": text(raw.get("day")), "at": num(raw.get("at")), "ok": raw.get("ok") is True,
            "name": text(raw.get("name")), "size": num(raw.get("size")),
            "error": text(raw.get("error"))}


def clock(settings: Any) -> tuple[int, int]:
    """The time of day to back up, from `backup_at`; 03:00 for anything unusable."""
    try:
        hh, mm = (int(x) for x in (settings.backup_at or DEFAULT_AT).split(":", 1))
        if 0 <= hh < 24 and 0 <= mm < 60:
            return hh, mm
    except ValueError:
        pass
    return tuple(int(x) for x in DEFAULT_AT.split(":"))     # type: ignore[return-value]


def mode(settings: Any) -> str:
    """`on` or `off`."""
    return "on" if settings.backup_schedule else "off"


def due(stored: dict, settings: Any, now: float | None = None) -> bool:
    local = time.localtime(time.time() if now is None else now)
    if (local.tm_hour, local.tm_min) < clock(settings):
        return False
    if stored.get("day") != time.strftime("%Y-%m-%d", local):
        return True
    at = stored.get("at")
    return (not stored.get("ok")) and (
        at is None or not 0 <= (time.time() if now is None else now) - at < RETRY_S)


def _inside(path: str, directory: str) -> bool:
    path, directory = os.path.realpath(path), os.path.realpath(directory)
    return os.path.commonpath([path, directory]) == directory


@contextlib.contextmanager
def _running(directory: str) -> Iterator[bool]:
    """Mark a backup as running, for every process that uses the folder: a lock
    on the folder itself, which ends with the process. Yields whether this one
    got it. Where a folder can't be locked, it yields True."""
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd = os.open(directory, os.O_RDONLY)
    except OSError:         # the backup says why
        yield True
        return
    try:
        try:
            got = premigrate._try_lock(fd)
        except OSError:
            got = True
        yield got
    finally:
        os.close(fd)


def _shared(settings: Any, directory: str) -> bool:
    from . import config    # not at the top: config reads the settings
    return any(_inside(directory, d) for d in config.private_from(settings))


def _has_room(settings: Any, directory: str) -> bool:
    """Whether a backup fits: a full disk would stop the poller's writes too. Yes
    where the file system doesn't say (an error, or a size of 0, as some network
    shares report): the backup itself fails if it doesn't fit."""
    try:
        disk = shutil.disk_usage(directory)
    except OSError:
        return True
    return disk.total == 0 or disk.free >= os.path.getsize(settings.db_path) + SPARE


def _make_room(settings: Any, directory: str) -> bool:
    """Remove the scheduled backups past `backup_keep`, which otherwise go only
    after a new one, and say whether one fits now. Never the newest by its file
    time: a wrong clock can give it an old name."""
    if settings.backup_keep is not None:    # None: unreadable, so prune nothing
        prune(directory, settings.backup_keep,
              spare=max(listing(directory), key=os.path.getmtime, default=None))
    return _has_room(settings, directory)


def _write(settings: Any, directory: str, when: float, prefix: str) -> tuple[str, int]:
    """One backup of the database into the folder: its path and size."""
    dest = os.path.join(directory, backup_name(when, prefix))
    while os.path.exists(dest):     # a second backup in the same second
        when += 1
        dest = os.path.join(directory, backup_name(when, prefix))
    return dest, db.backup(settings.db_path, dest)


def take(settings: Any, now: float | None = None) -> dict:
    """Write one backup and prune; returns the state to store. Never raises."""
    when = time.time() if now is None else now
    local_day = time.strftime("%Y-%m-%d", time.localtime(when))
    directory = premigrate.backup_dir(settings.db_path)
    result: dict = {"day": local_day, "at": when, "ok": False, "name": None,
                    "size": None, "error": None}
    try:
        if _shared(settings, directory):
            raise OSError("the backup folder is inside the snapshot delivery directory, "
                          "which a sync client reads")
        with _running(directory) as alone:      # the schedule doesn't wait for Back up now
            if alone:       # first: a leftover that fills the disk would fail every backup
                sweep(directory)
            if not (_has_room(settings, directory) or _make_room(settings, directory)):
                raise OSError("the disk that holds the data folder is full, or almost full, "
                              "so patchbay skipped this backup. Free some space")
            dest, size = _write(settings, directory, when, PREFIX)
        result.update(ok=True, name=os.path.basename(dest), size=size)
    except (OSError, sqlite3.Error) as e:
        result["error"] = f"{type(e).__name__}: {e}"[:300]
        return result
    try:
        if settings.backup_keep is not None:    # None: unreadable, so prune nothing
            prune(directory, settings.backup_keep, spare=dest)
    except Exception:               # the backup is taken; a prune failure waits
        pass
    return result


class Refused(Exception):
    """Back up now made no backup. `why`: `running`, `full`, `folder`, `shared`, or
    `failed`, for which the log has more."""

    def __init__(self, why: str):
        super().__init__(why)
        self.why = why


_OS_WHY = {errno.ENOSPC: "full", errno.EDQUOT: "full", errno.EACCES: "folder", errno.EPERM: "folder",
           errno.EROFS: "folder", errno.EEXIST: "folder", errno.ENOTDIR: "folder"}
_SQLITE_WHY = {sqlite3.SQLITE_FULL: "full", sqlite3.SQLITE_CANTOPEN: "folder",
               sqlite3.SQLITE_READONLY: "folder", sqlite3.SQLITE_PERM: "folder"}


def _why(e: Exception) -> str:
    if isinstance(e, sqlite3.Error):
        code = getattr(e, "sqlite_errorcode", None)
        return "failed" if code is None else _SQLITE_WHY.get(code & 0xff, "failed")
    return _OS_WHY.get(getattr(e, "errno", None), "failed")


_now = threading.Lock()     # Back up now, also where a folder can't be locked


def take_now(settings: Any, now: float | None = None) -> str:
    """**Back up now** (#698): make a backup like the daily one, and return its
    name. Raises Refused. It leaves the schedule and its state alone."""
    if not settings.declarations_readable:      # as the schedule: the share is unknown
        log.warning("Back up now failed: patchbay can't read its settings")
        raise Refused("failed")
    directory = premigrate.backup_dir(settings.db_path)
    if not _now.acquire(blocking=False):
        raise Refused("running")
    try:
        if _shared(settings, directory):
            raise Refused("shared")
        with _running(directory) as got:
            if not got:
                raise Refused("running")
            os.makedirs(directory, mode=0o700, exist_ok=True)
            sweep(directory)        # first: a leftover can be as large as the database
            if not _has_room(settings, directory):
                raise Refused("full")
            dest, _ = _write(settings, directory, time.time() if now is None else now, ON_DEMAND)
        name = os.path.basename(dest)
        with contextlib.suppress(Exception):    # the backup is made; pruning waits
            prune(directory, KEEP_ON_DEMAND, spare=dest, kind=_ON_DEMAND)
        return name
    except (OSError, sqlite3.Error) as e:
        log.warning("Back up now failed: %s: %s", type(e).__name__, e)
        raise Refused(_why(e)) from e
    finally:
        _now.release()


def run(settings: Any, now: float | None = None) -> list[str]:
    """The poller's step: take a backup when one is due. Returns the report
    lines. Never raises, and never fails the poll."""
    try:
        if not settings.declarations_readable:
            return []
        when = time.time() if now is None else now
        with db.connect(settings.db_path) as conn:
            if mode(settings) != "on":
                return []
            # claim the day first, under the write lock: an overlapping poller
            # sees the claim and waits, and a failed save of the result leaves
            # a failure to retry in an hour, not a backup on every poll
            conn.execute("BEGIN IMMEDIATE")
            if not due(state(conn), settings, now):
                conn.rollback()
                return []
            db.set_state(conn, STATE_KEY, json.dumps({
                "day": time.strftime("%Y-%m-%d", time.localtime(when)), "at": when,
                "ok": False, "name": None, "size": None,
                "error": "a backup started and didn't finish"}))
            conn.commit()
        result = take(settings, now)
        with db.connect(settings.db_path) as conn:
            db.set_state(conn, STATE_KEY, json.dumps(result))
        if result["ok"]:
            return [f"[ok]   backup: {result['name']} ({result['size']:,} bytes)"]
        return [f"[warn] backup failed: {result['error']}"]
    except Exception as e:      # a busy or unreadable database: the next poll tries
        return [f"[warn] backup: {type(e).__name__}"]


# --- what the pages show ----------------------------------------------------------

def view(conn: sqlite3.Connection, settings: Any, now: float | None = None) -> dict:
    """For Settings and Ops: `mode`, the next `at` time, `keep`, and the last
    attempt (`ok`, `name`, `size`, `ago` in minutes, `error`)."""
    now = time.time() if now is None else now
    stored = state(conn)
    at = stored.get("at")
    return {"mode": mode(settings), "at": "%02d:%02d" % clock(settings),
            "keep": settings.backup_keep, "tried": at is not None,
            "ok": stored.get("ok", False), "name": stored.get("name"),
            "size": stored.get("size"), "error": stored.get("error"),
            "ago": None if at is None else max(0, round((now - at) / 60))}
