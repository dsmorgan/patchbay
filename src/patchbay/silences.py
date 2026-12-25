"""Silences (ADR-0003 Decision 6, issue #62): what is known and fine, and
until when.

A silence has a scope, an expiry, a reason, and who set it. The scope is
one of four kinds:

    device     every item about the device: a device-down item, a gateway
               by name, and every item with a port on the device
    port       `device:interface`: every item with that port among its ends
    category   every item in the category (`link`, `source`, ...)
    key        exactly one item, by its key

Items say what they are about in two optional fields: `devices` (names)
and `ports` (`(device, interface)` pairs). An item with neither, such as
a source's stale-source item, matches only a category or key silence.

`apply()` marks items once, at the end of `attention_items()`, so every
surface reads the same answer: the Overview hides a silenced item, the
alert engine stores it as `silenced` and dispatches nothing for it, and
the /alerts page lists it on its own tab rather than not at all. The rail
badge, which reads stored alert rows rather than items, runs the same
`apply()` over each row's key, category, and stored devices and ports, so
a silence moves it between polls too (#153).

Like `attention.py`, this imports no web framework: the poller calls it.
"""
from __future__ import annotations

import ipaddress
import json
import re
import sqlite3
import time

from .timefmt import local_time

KINDS = {"device": "device", "port": "port", "category": "category", "key": "this alert"}

# The choices a silence form offers, in hours. 24 is the default: "I know"
# is a day's quiet with a reason (ADR-0003 Decision 9), not forever.
DURATIONS = [("1", "1 hour"), ("4", "4 hours"), ("24", "24 hours"),
             ("168", "7 days"), ("720", "30 days"), ("permanent", "permanent")]
DEFAULT_HOURS = "24"
# A free-form duration is accepted up to this many hours (five years), so a
# typo cannot overflow a timestamp; longer than that is "permanent".
MAX_HOURS = 5 * 366 * 24
SCOPE_MAX = 300
REASON_MAX = 500


_MAC = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", re.I)


def is_address_name(name: str) -> bool:
    """True for a device named by a MAC (a UniFi device with no name) or an
    IP address: names that hold colons without being `device:interface`."""
    if _MAC.fullmatch(name):
        return True
    try:
        ipaddress.ip_address(name.split("%", 1)[0])
    except ValueError:
        return False
    return True


def all_silences(conn: sqlite3.Connection) -> list[dict]:
    """Every silence, live or expired, newest first."""
    return [dict(r) for r in conn.execute(
        "SELECT * FROM alert_silences ORDER BY created_at DESC, id DESC")]


def live_silences(conn: sqlite3.Connection, now: float) -> list[dict]:
    """The silences in force at `now`, newest first: `is_live` in SQL, so a
    read on every page skips the expired ones the table keeps for history."""
    return [dict(r) for r in conn.execute(
        "SELECT * FROM alert_silences WHERE until IS NULL OR until > ? "
        "ORDER BY created_at DESC, id DESC", (now,))]


def is_live(s: dict, now: float) -> bool:
    return s["until"] is None or s["until"] > now


def item_devices(item: dict) -> set[str]:
    return set(item.get("devices") or ()) | {d for d, _ in item.get("ports") or ()}


def covers(s: dict, item: dict) -> bool:
    kind, scope = s["kind"], s["scope"]
    if kind == "device":
        return scope in item_devices(item)
    if kind == "port":
        return scope in {f"{d}:{i}" for d, i in item.get("ports") or ()}
    if kind == "category":
        return item.get("category") == scope
    if kind == "key":
        return item.get("key") == scope
    return False


def _lasting(s: dict) -> float:
    return float("inf") if s["until"] is None else s["until"]


def apply(conn: sqlite3.Connection, items: list[dict], now: float) -> None:
    """Mark each item `silenced` with the live silence that covers it, or
    None. When several cover one item, the longest-lasting one is shown,
    because that is the one that decides when the item returns."""
    live = live_silences(conn, now)
    for it in items:
        hits = [s for s in live if covers(s, it)]
        it["silenced"] = max(hits, key=_lasting) if hits else None


def scopes_for(item: dict) -> list[tuple[str, str]]:
    """The scopes a silence button offers for one item, narrowest first:
    the item itself, each port, each device, then its category."""
    out = [("key", item["key"])]
    # an empty interface marks a device-level hold (an expected tunnel's
    # inhibition), not a port anyone can silence
    out += [("port", f"{d}:{i}") for d, i in item.get("ports") or () if i]
    out += [("device", d) for d in sorted(item_devices(item))]
    out.append(("category", item["category"]))
    return list(dict.fromkeys(out))


def until_text(s: dict) -> str:
    if s["until"] is None:
        return "permanent"
    return local_time(s["until"])


def describe(s: dict) -> str:
    """One line for the scope, as the lists show it."""
    if s["kind"] == "key":
        return f"alert {s['scope']}"
    return f"{s['kind']} {s['scope']}"


def label(s: dict, texts: dict[str, str], categories: dict[str, str]) -> str:
    """`describe` as the pages word it: an alert by its text (`texts`, by
    key) and a category as its filter button names it. `describe` itself
    stays for the alert history and the MCP answer."""
    if s["kind"] == "key":
        text = texts.get(s["scope"])
        return f"alert: {text}" if text else f"alert {s['scope']}"
    if s["kind"] == "category":
        return f"category {categories.get(s['scope'], s['scope'])}"
    return describe(s)


def key_texts(conn: sqlite3.Connection, keys: set[str]) -> dict[str, str]:
    """The latest text of the stored alert behind each key."""
    out = {}
    for key in keys:
        row = conn.execute("SELECT text FROM alerts WHERE key = ? AND text IS NOT NULL "
                           "ORDER BY id DESC LIMIT 1", (key,)).fetchone()
        if row:
            out[key] = row[0]
    return out


def shown_detail(detail: str | None, key: str, categories: dict[str, str]) -> str | None:
    """A history line's "silenced by" detail, stored as `describe` words it,
    as the History tab shows it beside that alert."""
    if not detail:
        return detail
    for stored, shown in ((f"alert {key}", "this alert"),
                          *((f"category {c}", f"category {name}")
                            for c, name in categories.items())):
        if detail == stored or detail.startswith(stored + ": "):
            return shown + detail[len(stored):]
    return detail


def parse(form: dict[str, str], *, now: float, created_by: str,
          categories: set[str], labels: dict[str, str] | None = None) -> dict:
    """Validate one silence form into a row. Raises ValueError naming the
    field, before anything is written. An Active row's button posts one
    `target` of `kind:scope` (a select of the item's own scopes) in place
    of the two fields."""
    if form.get("target"):
        kind, _, scope = form["target"].partition(":")
        form = {**form, "kind": kind, "scope": scope}
    labels = labels or {}
    kind = (form.get("kind") or "").strip()
    if kind not in KINDS:
        raise ValueError(f"kind: one of {', '.join(KINDS)}")
    scope = (form.get("scope") or "").strip()
    if not scope:
        raise ValueError("scope: name what to silence")
    if len(scope) > SCOPE_MAX or not scope.isprintable():
        raise ValueError(f"scope: at most {SCOPE_MAX} printable characters")
    if kind == "port":
        dev, sep, iface = scope.partition(":")
        if not (sep and dev.strip() and iface.strip()):
            raise ValueError("scope: a port is device:interface")
        # trim each side, so `sw1 : 1/0/2` matches the port the items name
        scope = f"{dev.strip()}:{iface.strip()}"
    elif kind == "device" and ":" in scope and not is_address_name(scope):
        raise ValueError("scope: a device is a bare name; use the port kind "
                         "for device:interface")
    elif kind == "category" and scope not in categories:
        # the filter buttons' names count too; the key is what is stored
        named = {name.lower(): c for c, name in labels.items()}
        if scope.lower() not in named:
            raise ValueError("scope: a category, one of "
                             + ", ".join(sorted(labels.get(c, c) for c in categories)))
        scope = named[scope.lower()]

    raw = (form.get("hours") or DEFAULT_HOURS).strip().lower()
    if raw == "permanent":
        until = None
    else:
        try:
            hours = float(raw)
        except ValueError:
            raise ValueError("hours: a number of hours, or permanent") from None
        if not 0 < hours <= MAX_HOURS:
            raise ValueError(f"hours: more than 0 and at most {MAX_HOURS}, or permanent")
        until = now + hours * 3600

    reason = (form.get("reason") or "").strip()
    if len(reason) > REASON_MAX or not reason.replace("\t", " ").isprintable():
        raise ValueError(f"reason: at most {REASON_MAX} printable characters")
    return {"kind": kind, "scope": scope, "until": until, "reason": reason or None,
            "created_by": created_by, "created_at": now}


def add(conn: sqlite3.Connection, row: dict) -> int:
    cur = conn.execute(
        "INSERT INTO alert_silences (kind, scope, until, reason, created_by, created_at) "
        "VALUES (:kind, :scope, :until, :reason, :created_by, :created_at)", row)
    return cur.lastrowid


def delete(conn: sqlite3.Connection, sid: int) -> bool:
    return conn.execute("DELETE FROM alert_silences WHERE id = ?", (sid,)).rowcount > 0


def page_context(conn: sqlite3.Connection, *, now: float | None = None,
                 categories: dict[str, str] | None = None,
                 items: list[dict] = ()) -> dict:
    """What the Silences tab renders: every silence, live first, expired
    after and marked so the template can mute them."""
    now = time.time() if now is None else now

    every = all_silences(conn)
    texts = {**key_texts(conn, {s["scope"] for s in every if s["kind"] == "key"}),
             **{i["key"]: i["text"] for i in items}}
    rows = []
    for s in every:
        rows.append({**s, "live": is_live(s, now), "what": label(s, texts, categories or {}),
                     "until_text": until_text(s),
                     "created_text": local_time(s["created_at"])
                                     if s["created_at"] else None})
    rows.sort(key=lambda s: not s["live"])     # stable: newest first within each
    return {"silences": rows, "silence_kinds": KINDS, "durations": DURATIONS,
            "default_hours": DEFAULT_HOURS}


def renamed_key(key: str, old: str, new: str) -> str:
    """An alert's key after the device `old` became `new` (#747). A key names
    a device after the alert's kind, and a cable's key both of its ends."""
    head = "port:canary" if key.startswith("port:canary:") else key.partition(":")[0]
    rest = key[len(head) + 1:]
    if head in ("link", "link-down"):
        parts = rest.split(":")
        if len(parts) == 4:         # sorted, as known_cables.ends_of has them
            ends = sorted((new if d == old else d, i) for d, i in (parts[:2], parts[2:]))
            return ":".join((head, *(p for end in ends for p in end)))
    elif head in ("device", "tunnel", "config", "port:canary") \
            and (rest == old or rest.startswith(f"{old}:")):
        return f"{head}:{new}{rest[len(old):]}"
    return key


def rename(conn: sqlite3.Connection, old: str, new: str) -> None:
    """Move the silences and the open alerts of the device `old` to its new
    name (#747), so a silenced alert stays quiet, and an open one neither
    clears nor starts again."""
    for r in conn.execute("SELECT id, kind, scope FROM alert_silences").fetchall():
        kind, scope = r["kind"], r["scope"]
        if kind == "device" and scope == old:
            scope = new
        elif kind == "port" and scope.startswith(f"{old}:"):
            scope = new + scope[len(old):]
        elif kind == "key":
            scope = renamed_key(scope, old, new)
        if scope != r["scope"]:
            conn.execute("UPDATE alert_silences SET scope = ? WHERE id = ?", (scope, r["id"]))
    for r in conn.execute("SELECT id, key, about FROM alerts WHERE state != 'cleared'").fetchall():
        try:
            about = json.loads(r["about"] or "null")
        except ValueError:
            about = None
        if isinstance(about, dict):
            about["devices"] = sorted({new if d == old else d for d in about.get("devices") or ()})
            about["ports"] = [[new if d == old else d, i] for d, i in about.get("ports") or ()]
        # the text and the link are the next poll's to write
        conn.execute("UPDATE OR IGNORE alerts SET key = ?, about = ? WHERE id = ?",
                     (renamed_key(r["key"], old, new),
                      json.dumps(about) if isinstance(about, dict) else r["about"], r["id"]))
