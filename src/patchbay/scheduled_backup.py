"""Scheduled backups of the database (#341): the poller writes one a day into
`<data dir>/backups`, keeps the newest few, and **Settings** and **Ops** say
how the last one went. A signed-in session can download a backup
(`/backups`).

A backup is made with `db.backup`, the method of `patchbay backup`: SQLite's
backup API, mode 600, written under a temporary name and renamed after an
integrity check. It shares the folder with the backups an upgrade takes
(`premigrate`, #325) and with the files that `patchbay backup` writes, so the
name is the contract:

    scheduled-<YYYYmmddTHHMMSSZ>.db        UTC

Retention removes only files with exactly this name pattern, and leftover
`.partial` files of it: never a `pre-upgrade-*` backup, and never a file that
`patchbay backup` wrote. A backup never goes to the delivery directory of
snapshots, which is meant for a sync client: if the delivery directory holds
the backup folder, the backup fails and says why.

When one runs: the poller's step (`run`) takes one once a day, at the first
poll at or after `backup_at` (default 03:00, the poller's local time, which
is the container's `TZ`: patchbay has no time zone setting of its own), and
once more an hour after a failure, until one succeeds. Nothing in the web
process takes a backup. A new install has the schedule on. An upgraded
install gets a review item on **Ops** ("Turn on scheduled backups?") and
takes none until you choose; the choice sets `backup_schedule`.

A backup failure never fails a poll: it is stored, logged as one line, and
shown on **Settings** and **Ops**.

Which backups can be downloaded: the scheduled ones, the ones an upgrade took,
and the files `patchbay backup` names itself (`patchbay-*.db`), directly in the
backup folder, as regular files. A file of another name isn't offered.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import stat
import time
from datetime import datetime, timezone
from typing import Any

from . import db, premigrate, review

CHOICE = "scheduled_backups"        # the review item's behavior name
STATE_KEY = "scheduled_backup"      # {"day", "at", "ok", "name", "size", "error"}
PREFIX = "scheduled-"
DEFAULT_AT = "03:00"
DEFAULT_KEEP = 7
RETRY_S = 3600.0                    # a failed backup is tried again this much later
PARTIAL_AGE_S = 3600.0              # a .partial this old is a crashed run's

_NAME = re.compile(r"scheduled-(?P<at>\d{8}T\d{6}Z)\.db\Z")
_PARTIAL = re.compile(r"scheduled-\d{8}T\d{6}Z\.db\.partial\Z")
_MANUAL = re.compile(r"patchbay-[A-Za-z0-9._-]{1,100}\.db\Z")


def backup_name(now: float | None = None) -> str:
    stamp = datetime.fromtimestamp(time.time() if now is None else now,
                                   timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{PREFIX}{stamp}.db"


def listing(directory: str) -> list[str]:
    """Full paths of the scheduled backups in `directory`, newest first."""
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    return [os.path.join(directory, n) for n in sorted(
        (n for n in names if _NAME.match(n)), reverse=True)]


def prune(directory: str, keep: int, *, spare: str | None = None,
          now: float | None = None) -> list[str]:
    """Remove all but the newest `keep` scheduled backups, never `spare` (the
    one just taken), and any `.partial` of the pattern that a crash left more
    than an hour ago. 0 keeps every backup. Returns what it removed."""
    gone: list[str] = []
    found = listing(directory)
    if keep > 0:
        if spare in found:
            found.remove(spare)
            keep -= 1
        for path in found[max(keep, 0):]:
            with contextlib.suppress(OSError):
                os.remove(path)
                gone.append(path)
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
    """`scheduled`, `upgrade`, or `manual` for a name that may be downloaded."""
    if "\x00" in name:
        return None
    if _NAME.match(name):
        return "scheduled"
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


def mode(conn: sqlite3.Connection, settings: Any) -> str:
    """`on`, `off`, or `waiting` (an upgraded install that hasn't chosen)."""
    if not settings.backup_schedule:
        return "off"
    return "waiting" if review.waiting(conn, CHOICE) else "on"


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


def take(settings: Any, now: float | None = None) -> dict:
    """Write one backup and prune; returns the state to store. Never raises."""
    when = time.time() if now is None else now
    local_day = time.strftime("%Y-%m-%d", time.localtime(when))
    directory = premigrate.backup_dir(settings.db_path)
    result: dict = {"day": local_day, "at": when, "ok": False, "name": None,
                    "size": None, "error": None}
    try:
        from . import config    # not at the top: config reads the settings
        if any(_inside(directory, d) for d in config.private_from(settings)):
            raise OSError("the backup folder is inside the snapshot delivery directory, "
                          "which a sync client reads")
        dest = os.path.join(directory, backup_name(when))
        while os.path.exists(dest):     # a second backup in the same second
            when += 1
            dest = os.path.join(directory, backup_name(when))
        size = db.backup(settings.db_path, dest)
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


def run(settings: Any, now: float | None = None) -> list[str]:
    """The poller's step: take a backup when one is due. Returns the report
    lines. Never raises, and never fails the poll."""
    try:
        if not settings.declarations_readable:
            return []
        when = time.time() if now is None else now
        with db.connect(settings.db_path) as conn:
            if mode(conn, settings) != "on":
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
    return {"mode": mode(conn, settings), "at": "%02d:%02d" % clock(settings),
            "keep": settings.backup_keep, "tried": at is not None,
            "ok": stored.get("ok", False), "name": stored.get("name"),
            "size": stored.get("size"), "error": stored.get("error"),
            "ago": None if at is None else max(0, round((now - at) / 60))}
