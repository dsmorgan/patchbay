"""Upgrade notes as data, shown as review items on Ops (#326).

`upgrade_notes.toml` ships in the image. Each `[[note]]` has:

    id        unique and stable; it is the item's key, so a dismissed note never returns
    release   the release that introduced the note
    kind      decide, outside (outside patchbay), or confirm
    title     one line
    body      what to do and why
    applies   optional: the name of a check in `CHECKS`, called with the
              database and the settings when Ops lists items; False hides the note
    choice    optional: the behavior that waits for a choice on an upgraded install
    options   with `choice`: the answers, each `{id, label}`

On an upgrade, `on_migrated` adds a review item for every note of a release in
(from, to]. Which release you came from comes from the database's own record
(`release.py`), read before the migration overwrites it. A new install adds
nothing. A record that can't be read adds no note either, only an item that says
so (#441).

Keep the notes and the changelog's **Upgrade notes** saying the same thing
(AGENTS.md, "Releasing").
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
import tomllib
from functools import lru_cache
from pathlib import Path
from typing import Any

from . import release, review

NOTES_FILE = Path(__file__).with_name("upgrade_notes.toml")

log = logging.getLogger(__name__)

STATE_KEY = "last_upgrade"      # {"from", "to", "at"}: for the upgrade report (#327)

BACKUP_CHOICE = "scheduled_backups"      # the review item about the schedule (#341)

NOTE_KINDS = ("decide", "outside", "confirm")


def _update_check_on(conn: sqlite3.Connection, settings: Any) -> bool:
    return bool(getattr(settings, "update_check", True))


def _has_plugins(conn: sqlite3.Connection, settings: Any) -> bool:
    from . import collectors
    return bool(collectors.plugins())


def _managed_monitor(conn: sqlite3.Connection, settings: Any) -> bool:
    from . import rotation
    return rotation.available()


def _managed_config_backup(conn: sqlite3.Connection, settings: Any) -> bool:
    from . import config_backup
    return config_backup.engine_managed(settings)


def _oxidized_entry_managed(conn: sqlite3.Connection, settings: Any) -> bool:
    from . import managed
    return managed.entry_taken_over(settings)


def _adoptable(conn: sqlite3.Connection, settings: Any) -> bool:
    from . import adopt
    return adopt.offered(conn, settings)


def _default_session_lifetime(conn: sqlite3.Connection, settings: Any) -> bool:
    return getattr(settings, "auth_mode", "none") != "none" \
        and getattr(settings, "session_hours_from", "") == "default"


def _opnsense_source(conn: sqlite3.Connection, settings: Any) -> bool:
    return bool(getattr(settings, "opnsense_host", None))


# Named checks that notes can use. A check answers: does this note apply here?
# All but has_plugins belong to notes up to 0.49.0, which no longer ship. They
# stay for the items that those releases stored: without its check, an item that
# doesn't apply would show up on Ops (#441).
CHECKS: dict[str, review.Check] = {
    "update_check_on": _update_check_on,
    "managed_monitor": _managed_monitor,
    "managed_config_backup": _managed_config_backup,
    "oxidized_entry_managed": _oxidized_entry_managed,
    "adoptable": _adoptable,
    "default_session_lifetime": _default_session_lifetime,
    "opnsense_source": _opnsense_source,
    "has_plugins": _has_plugins,
}


@lru_cache(maxsize=1)
def load() -> tuple[dict, ...]:
    """The shipped notes, validated. A malformed file fails loudly: a test
    reads it, and a bad note must not reach an operator half-formed."""
    return tuple(parse(tomllib.loads(NOTES_FILE.read_text(encoding="utf-8"))))


def parse(doc: dict, checks: dict | None = None) -> list[dict]:
    checks = CHECKS if checks is None else checks
    seen, notes = set(), []
    for n in doc.get("note", []):
        for field in ("id", "release", "kind", "title", "body"):
            if not isinstance(n.get(field), str) or not n[field].strip():
                raise ValueError(f"upgrade note {n.get('id')!r}: {field} is missing")
        if n["id"] in seen:
            raise ValueError(f"upgrade note id {n['id']!r} is used twice")
        seen.add(n["id"])
        if release.parse(n["release"]) is None:
            raise ValueError(f"upgrade note {n['id']!r}: release {n['release']!r} isn't a version")
        if n["kind"] not in NOTE_KINDS:
            raise ValueError(f"upgrade note {n['id']!r}: kind must be one of {NOTE_KINDS}")
        if n.get("applies") is not None and n["applies"] not in checks:
            raise ValueError(f"upgrade note {n['id']!r}: no check named {n['applies']!r}")
        if n.get("choice") is not None and n.get("applies") is not None:
            raise ValueError(f"upgrade note {n['id']!r}: a note that waits for a choice "
                             "can't have an applies check")
        if (n.get("choice") is None) != (n.get("options") is None):
            raise ValueError(f"upgrade note {n['id']!r}: choice and options go together")
        if n.get("options") is not None and not all(
                isinstance(o, dict) and o.get("id") and o.get("label") for o in n["options"]):
            raise ValueError(f"upgrade note {n['id']!r}: each option needs an id and a label")
        notes.append(n)
    return notes


def crossed(notes, came_from: str, to: str) -> list[dict]:
    """The notes of every release in (came_from, to], oldest release first."""
    lo, hi = release.parse(came_from), release.parse(to)
    if lo is None or hi is None:
        return []
    picked = [n for n in notes if lo < release.parse(n["release"]) <= hi]
    return sorted(picked, key=lambda n: release.parse(n["release"]))


def _end_backup_question(conn: sqlite3.Connection) -> None:
    """Close "Turn on scheduled backups?" (0.36.0) where nobody answered it: the
    schedule follows its setting alone now (#715). `chosen` stays empty, since
    nobody chose. An answer, and a setting that someone turned off, stay."""
    conn.execute("UPDATE review_items SET dismissed = ? WHERE choice = ? AND dismissed IS NULL",
                 (time.time(), BACKUP_CHOICE))


def _damaged_record(conn: sqlite3.Connection, before: str, to: str) -> None:
    """The release record can't be read, and `release.record` is about to
    write it again: say so in the log and on Ops, since nothing shows it later."""
    log.warning("the database's record of the release that last migrated it can't be read "
                "(%.40r). Treating the database as one of %s, and writing the record again.",
                before, to)
    review.add(conn, f"damaged-release-record:{time.strftime('%Y%m%d', time.gmtime())}",
               "confirm", "The database's release record was damaged",
               "The database records which release last migrated it, and that record couldn't be "
               f"read. patchbay treated the database as one of {to} and wrote the record again. A "
               "service or a command that starts on such a database backs it up first, in the "
               f"backups folder beside it, in a file named pre-upgrade-unrecorded-to-{to}-"
               "<time>.db. If it couldn't, the log says so. A backup that you upload on the "
               "setup page gets no such copy: the file that you uploaded has the data as it was. "
               "If you had just upgraded, the upgrade notes aren't listed here: read them in the "
               "changelog. Damage in one place can mean damage in others, so if something looks "
               "wrong, restore a backup.", release=to)


def on_migrated(conn: sqlite3.Connection, came_from: str | None, notes=None) -> None:
    """Called by `db.init` after the migrations and before the release record
    moves. `came_from`: the record the database held, None for a new one. Adds
    the review items for an upgrade and remembers what the upgrade crossed.
    Doesn't commit; the caller does."""
    if came_from is None:
        return                              # a new install: nothing to review
    to = release.__version__
    lo, hi = release.parse(came_from), release.parse(to)
    if lo is None:
        _end_backup_question(conn)
        return _damaged_record(conn, came_from, to)
    if hi is None or not lo < hi:
        return                              # same release, or a step back
    _end_backup_question(conn)
    for n in crossed(load() if notes is None else notes, came_from, to):
        review.add(conn, f"upgrade-note:{n['id']}", n["kind"], n["title"], n["body"],
                   release=n["release"], applies=n.get("applies"),
                   choice=n.get("choice"), options=n.get("options"))
    conn.execute("INSERT INTO app_state (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (STATE_KEY, json.dumps({"from": came_from, "to": to,
                                         "at": time.time()})))
