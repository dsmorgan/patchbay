"""What the /alerts page lists, built without a web framework.

The page, the Overview, and the MCP `alerts` tool (ADR-0004) all read the
attention list through these functions, so the three can't disagree about
what is open, since when, or what holds it. Nothing here writes: callers
that may migrate the database (`db.init`) do so before calling in.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from . import alerting, db, silences
from .attention import CATEGORIES, EVENT_WINDOW_S, attention_items, human_age, stamp_first_seen
from .timefmt import local_time

# History shows the newest events; the table holds up to
# alerting.EVENT_KEEP_MAX, which is an archive, not a page
ALERT_HISTORY_ROWS = 200


def _shown_detail(detail: str | None) -> str | None:
    """A history detail as the page shows it: the boot time that
    db.record_boot stores in UTC reads as local time (#620)."""
    if not (detail and detail.startswith("booted at ")):
        return detail
    try:
        at = datetime.strptime(detail, "booted at %Y-%m-%d %H:%M UTC")
    except ValueError:
        return detail
    return "booted at " + local_time(at.replace(tzinfo=timezone.utc).timestamp())


def since(ts: float | None) -> str:
    """How long an attention item has been firing, from its poll-recorded
    first-seen. None means the poll hasn't recorded it yet — just noticed."""
    if ts is None:
        return "new"
    return human_age(max(0, (db.now() - ts) / 60))


def event_leaves(it: dict) -> str | None:
    """How long until a one-shot event leaves the Active tab (#154), or
    None for an item that is not an event. An event has no condition to
    end, so it stays EVENT_WINDOW_S after it happened and then drops off.
    The remaining time never reads as 0 min while the row is still shown."""
    rule = alerting.RULES.get(it.get("rule"))
    if rule is None or not rule.event or it.get("at") is None:
        return None
    return human_age(max(1, (it["at"] + EVENT_WINDOW_S - db.now()) / 60))


def mark_held(conn: sqlite3.Connection, items: list[dict]) -> None:
    """Tag each item the alert engine holds while its device is down (#118)
    or paused (#575), or its source is stale (#202): "held: sw1 is down",
    "held: sw1 is paused", or "held: librenms is stale". The rail badge
    counts what the engine pages about, so the two numbers differ by
    exactly these, and the tag says why."""
    now = db.now()
    down = alerting.down_devices(conn, now)
    paused = alerting.paused_devices(conn, now)
    for it in items:
        it["held"] = alerting.held_text(it, down, paused)


def split_held(conn: sqlite3.Connection, items: list[dict]
               ) -> tuple[list[dict], list[dict]]:
    """The active `items` as (counted, held): held are those the rail badge
    leaves out because the engine holds them (#817). One that was already
    open when its hold began has a "held" tag too, but the badge counts it."""
    opened = {r["key"] for r in conn.execute(
        "SELECT key FROM alerts WHERE state IN ('pending', 'active')")}
    counted, held = [], []
    for it in items:
        (held if it["held"] and it["key"] not in opened else counted).append(it)
    return counted, held


def alert_lists(conn: sqlite3.Connection, settings
                ) -> tuple[list[dict], list[dict], list[str]]:
    """The Active and Silenced tabs: (active, silenced, checked). Each item
    is an attention item annotated with first-seen, how long it has fired,
    whether the engine holds it, when an event leaves, and the silence
    scopes it offers; a silenced item also says which silence covers it
    and until when. `checked` names the checks that ran."""
    every, checked = attention_items(conn, settings)
    stamp_first_seen(conn, every)
    mark_held(conn, every)
    for it in every:
        it["since"] = since(it["first_seen"])
        it["leaves"] = event_leaves(it)
        it["scopes"] = silences.scopes_for(it)
    active = [it for it in every if not it["silenced"]]
    silenced = [it for it in every if it["silenced"]]
    for it in silenced:
        it["silence_what"] = silences.describe(it["silenced"])   # MCP
        it["silence_label"] = ("this alert" if it["silenced"]["kind"] == "key"
                               else silences.label(it["silenced"], {}, CATEGORIES))
        it["silence_until"] = silences.until_text(it["silenced"])
    return active, silenced, checked


def alert_history(conn: sqlite3.Connection, *, category: str | None = None,
                  severity: str | None = None, since: float | None = None,
                  limit: int = ALERT_HISTORY_ROWS) -> list[dict]:
    """The History tab: the alert engine's event log, newest first, with
    a local `when` for display. `since` (epoch seconds) keeps only events
    at or after it; the tab passes none and reads the newest `limit`."""
    where, args = [], []
    if category:
        where.append("category = ?"); args.append(category)
    if severity:
        where.append("severity = ?"); args.append(severity)
    if since is not None:
        where.append("ts >= ?"); args.append(since)
    return [
        {**dict(r), "when": local_time(r["ts"]), "detail": _shown_detail(r["detail"])}
        for r in conn.execute(
            "SELECT * FROM alert_events"
            + (" WHERE " + " AND ".join(where) if where else "")
            + " ORDER BY ts DESC, id DESC LIMIT ?",
            (*args, limit))]
