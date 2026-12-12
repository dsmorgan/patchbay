"""Review items: things for the operator to read, decide, or confirm, shown
on Ops until dismissed (#326).

A small generic store. The upgrade notes (`upgrade_notes.py`) put items in
it when an upgrade crosses a release; the upgrade report (#327) adds its
item the same way. Every item has a kind, a title, a body, a creation time,
and a dismissal time.

An item that waits for a choice (`choice` names the behavior, `options` lists
the answers) can't be dismissed: choosing an option records it and closes the
item. The behavior asks `waiting(conn, name)` and stays off while that is
True, and `chosen(conn, name)` says which option the operator picked.

The store reads and writes the database only. It never touches a network
device.
"""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Callable, Iterable

# decide: a behavior waits for a choice. outside: work in another system.
# confirm: something to read and acknowledge. report: the upgrade report (#327).
KINDS = ("decide", "outside", "confirm", "report")

Check = Callable[[sqlite3.Connection, Any], bool]


def add(conn: sqlite3.Connection, key: str, kind: str, title: str, body: str,
        release: str | None = None, applies: str | None = None,
        choice: str | None = None, options: list[dict] | None = None) -> bool:
    """Add an item unless one with this `key` exists (dismissed or not), so an
    item never comes back after you dismiss it. Returns whether it was added.
    Doesn't commit. `applies` names a check, resolved when Ops lists items."""
    if kind not in KINDS:
        raise ValueError(f"unknown review item kind: {kind!r}")
    if (choice is None) != (options is None):
        raise ValueError("an item that waits for a choice needs a choice name and options")
    cur = conn.execute(
        "INSERT OR IGNORE INTO review_items "
        "(key, kind, title, body, release, applies, choice, options, created) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (key, kind, title, body, release, applies, choice,
         None if options is None else json.dumps(options), time.time()))
    return cur.rowcount == 1


def _row(r: sqlite3.Row | tuple) -> dict:
    d = dict(zip(("id", "key", "kind", "title", "body", "release", "applies",
                  "choice", "options", "chosen", "created", "dismissed"), r))
    d["options"] = json.loads(d["options"]) if d["options"] else None
    return d


_COLS = ("id, key, kind, title, body, release, applies, choice, options, "
         "chosen, created, dismissed")


def active(conn: sqlite3.Connection, settings: Any = None,
           checks: dict[str, Check] | None = None) -> list[dict]:
    """The items to show: not dismissed, and whose check (if any) doesn't say
    they don't apply. Oldest first. A check that fails or isn't known leaves
    the item in: showing a note is safer than hiding one."""
    out = []
    for r in conn.execute(f"SELECT {_COLS} FROM review_items "
                          "WHERE dismissed IS NULL ORDER BY created, id"):
        item = _row(r)
        check = (checks or {}).get(item["applies"]) if item["applies"] else None
        if check is not None:
            try:
                if not check(conn, settings):
                    continue
            except Exception:       # a broken check must not hide or break Ops
                pass
        out.append(item)
    return out


def get(conn: sqlite3.Connection, item_id: int) -> dict | None:
    r = conn.execute(f"SELECT {_COLS} FROM review_items WHERE id = ?",
                     (item_id,)).fetchone()
    return _row(r) if r else None


def dismiss(conn: sqlite3.Connection, item_id: int) -> bool:
    """Dismiss an item for good. An item that waits for a choice stays until
    you choose; returns False for it and for an unknown or dismissed item."""
    cur = conn.execute("UPDATE review_items SET dismissed = ? "
                       "WHERE id = ? AND dismissed IS NULL AND choice IS NULL",
                       (time.time(), item_id))
    return cur.rowcount == 1


def choose(conn: sqlite3.Connection, item_id: int, option: str) -> str | None:
    """Record the choice for an item that waits for one, and close the item.
    Returns the name of the behavior that starts, or None when the item
    doesn't wait for a choice, is closed, or doesn't offer that option."""
    item = get(conn, item_id)
    if (not item or item["choice"] is None or item["dismissed"] is not None
            or option not in {o["id"] for o in item["options"] or ()}):
        return None
    cur = conn.execute("UPDATE review_items SET chosen = ?, dismissed = ? "
                       "WHERE id = ? AND dismissed IS NULL", (option, time.time(), item_id))
    return item["choice"] if cur.rowcount == 1 else None


def waiting(conn: sqlite3.Connection, name: str) -> bool:
    """True while an item holds the behavior `name` back for a choice. A new
    install has no item, so the behavior is on from the start."""
    return conn.execute("SELECT 1 FROM review_items WHERE choice = ? "
                        "AND dismissed IS NULL", (name,)).fetchone() is not None


def chosen(conn: sqlite3.Connection, name: str) -> str | None:
    """The option picked for the behavior `name`, or None if none was asked
    or it still waits."""
    r = conn.execute("SELECT chosen FROM review_items WHERE choice = ? "
                     "AND chosen IS NOT NULL ORDER BY id DESC LIMIT 1", (name,)).fetchone()
    return r[0] if r else None


def keys(conn: sqlite3.Connection) -> Iterable[str]:
    return [r[0] for r in conn.execute("SELECT key FROM review_items")]
