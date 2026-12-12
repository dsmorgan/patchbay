"""The upgrade report: what an upgrade changed in the model (#327).

`upgrade_notes.on_migrated` records an upgrade as `last_upgrade` (#326), and
`premigrate` takes a backup of the database before the migration (#325). The
first complete poll on the new release, here in the poller's process after
the poll has committed, compares the model in that backup with the model now
and adds one review item of kind `report` to Ops.

A poll is complete for this purpose when it is a full poll (not `--source`)
that ran: every configured source was asked, and each one answered or failed.
A source that failed shows as failed in the report. Until such a poll runs,
nothing is computed.

The report holds the results of each source, and the links, port VLANs, and
alerts added, removed, or changed. It names devices, ports, VLAN ids, and
alert keys, never config text, and a source's line is the one the poll saved
for Ops (truncated). Each section is capped (`CAP` rows per kind of
change), so a large model makes a bounded item.

The backup is opened read-only and never written. The report never fails a
poll: any error is logged and the upgrade counts as reported.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from typing import Any

from . import db, premigrate, release, review, upgrade_notes

REPORTED_KEY = "upgrade_reported"       # the `at` of the last_upgrade that has a report
CAP = 10                                # rows per kind of change, per section
SOURCE_CAP = 20
TEXT_CAP = 100

_LINE = re.compile(r"^\[(ok|fail)\]\s+([A-Za-z0-9_.-]+): (.*)$")
_NOT_SOURCES = {"normalize", "poll", "pin", "settings", "snapshot", "alerting", "alert"}


def _clean(text: Any, cap: int = TEXT_CAP) -> str:
    """One line of plain text: network-supplied names can't add lines."""
    s = re.sub(r"\s+", " ", str(text)).strip()
    return s if len(s) <= cap else s[:cap - 1] + "…"


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (name,)).fetchone() is not None


def model(conn: sqlite3.Connection) -> dict:
    """The parts of the model the report compares. A section the database
    doesn't have (an old schema) is None."""
    out: dict[str, Any] = {"sources": None, "links": None, "vlans": None, "alerts": None}
    raw = db.get_state(conn, "last_poll") if _table_exists(conn, "app_state") else None
    if raw:
        try:
            lines = json.loads(raw).get("lines") or []
        except (ValueError, AttributeError):
            lines = []
        names = db.saved_configured_sources(conn)
        sources = {}
        for line in lines:
            m = _LINE.match(str(line))
            if m and (m[2] in names if names is not None else m[2] not in _NOT_SOURCES):
                sources[m[2]] = (m[1], _clean(m[3]))     # the poll hid credentials as it said it
        out["sources"] = sources
    for name, read in (("links", _links), ("vlans", _vlans), ("alerts", _alerts)):
        try:
            out[name] = read(conn)
        except sqlite3.Error:       # an older schema lacks a column: section unknown
            out[name] = None
    return out


def _links(conn: sqlite3.Connection) -> dict | None:
    if _table_exists(conn, "links"):
        links: dict[tuple, set] = {}
        for a, ai, b, bi, src in conn.execute(
                "SELECT a_device, a_interface, b_device, b_interface, source FROM links"):
            links.setdefault((a, ai, b, bi), set()).add(src)
        return {k: ",".join(sorted(v)) for k, v in links.items()}
    return None


def _vlans(conn: sqlite3.Connection) -> dict | None:
    if _table_exists(conn, "port_vlans"):
        return {(d, i, v): ("tagged" if t else "untagged") for d, i, v, t in
                conn.execute("SELECT device, interface, vid, tagged FROM port_vlans")}
    return None


def _alerts(conn: sqlite3.Connection) -> dict | None:
    if _table_exists(conn, "alerts"):
        return {k: f"{s}, {st}" for k, s, st in conn.execute(
            "SELECT key, severity, state FROM alerts WHERE state != 'cleared'")}
    return None


def diff(before: dict | None, after: dict) -> dict:
    """Per section: added, removed, changed (each a sorted list), or None
    when the before model lacks the section."""
    out = {}
    for sec in ("links", "vlans", "alerts"):
        b, a = (before or {}).get(sec), after.get(sec)
        if b is None or a is None:
            out[sec] = None
            continue
        out[sec] = {"added": sorted((k, a[k]) for k in a.keys() - b.keys()),
                    "removed": sorted((k, b[k]) for k in b.keys() - a.keys()),
                    "changed": sorted((k, b[k], a[k]) for k in a.keys() & b.keys()
                                      if a[k] != b[k])}
    out["sources"] = {"before": (before or {}).get("sources"), "after": after.get("sources")}
    return out


def _link(k: tuple) -> str:
    return f"{_clean(k[0])}:{_clean(k[1])} - {_clean(k[2])}:{_clean(k[3])}"


def _vlan(k: tuple) -> str:
    return f"{_clean(k[0])}:{_clean(k[1])} VLAN {k[2]}"


def _alert(k: str) -> str:
    return _clean(k)


def _rows(lines: list[str], sign: str, rows: list, fmt, extra=None) -> None:
    for r in rows[:CAP]:
        k, rest = r[0], r[1:]
        lines.append(f"  {sign} {fmt(k)}" + (f" ({extra(*rest)})" if extra and rest else ""))
    if len(rows) > CAP:
        lines.append(f"  +{len(rows) - CAP} more")


def _section(title: str, d: dict | None, fmt, extra_add=None, extra_change=None) -> list[str]:
    if d is None:
        return [f"{title}: not in the backup"]
    n = (len(d["added"]), len(d["removed"]), len(d["changed"]))
    lines = [f"{title}: {n[0]} added, {n[1]} removed, {n[2]} changed"]
    _rows(lines, "+", d["added"], fmt, extra_add)
    _rows(lines, "-", d["removed"], fmt, extra_add)
    _rows(lines, "~", d["changed"], fmt, extra_change)
    return lines


def _result(r: tuple | None) -> str:
    return "not run" if r is None else (f"{r[0]}: {r[1]}" if r[1] else r[0])


def render(d: dict, came_from: str, to: str, backup: str | None) -> tuple[str, str]:
    """(title, body) for the review item."""
    title = f"What the upgrade to {to} changed"
    head = f"Upgraded from {came_from} to {to}."
    if not backup:
        return title, (head + " The backup of the model from before the upgrade is gone "
                       "(patchbay keeps the newest few), so there is nothing to compare.")
    out = [head, f"Compared the model in {_clean(os.path.basename(backup))} with the "
           "first complete poll after the upgrade. Changes in the network between the two "
           "show up here too.", ""]
    src = d["sources"]
    if src["before"] is None or src["after"] is None:
        out.append("Sources: no poll results to compare")
    else:
        names = sorted(set(src["before"]) | set(src["after"]))
        out.append(f"Sources, before -> after:")
        for n in names[:SOURCE_CAP]:
            out.append(f"  {_clean(n)}: {_result(src['before'].get(n))} -> "
                       f"{_result(src['after'].get(n))}")
        if len(names) > SOURCE_CAP:
            out.append(f"  +{len(names) - SOURCE_CAP} more")
    out.append("")
    out += _section("Links", d["links"], _link,
                    lambda s: s, lambda was, now: f"{was} -> {now}")
    out.append("")
    out += _section("Port VLANs", d["vlans"], _vlan,
                    lambda s: s, lambda was, now: f"{was} -> {now}")
    out.append("")
    out += _section("Alerts", d["alerts"], _alert,
                    lambda s: s, lambda was, now: f"{was} -> {now}")
    return title, "\n".join(out)


def find_backup(db_path: str, info: dict) -> str | None:
    """The backup taken for this upgrade, or None when pruned or deleted."""
    frm = "unrecorded" if info.get("assumed") else premigrate._label(info.get("from"))
    want = (frm, premigrate._label(info.get("to")))
    for path in premigrate.listing(premigrate.backup_dir(db_path)):
        m = premigrate._NAME.match(os.path.basename(path))
        if m and (m["frm"], m["to"]) == want:
            return path
    return None


def _open_readonly(path: str) -> sqlite3.Connection:
    uri = "file:" + path.replace("%", "%25").replace("?", "%3f").replace("#", "%23")
    conn = sqlite3.connect(uri + "?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def build(conn: sqlite3.Connection, db_path: str, info: dict) -> tuple[str, str]:
    backup = find_backup(db_path, info)
    before = None
    if backup:
        try:
            old = _open_readonly(backup)
            try:
                before = model(old)
            finally:
                old.close()
        except sqlite3.Error:
            backup = None       # unreadable counts as gone
    return render(diff(before, model(conn)), info.get("from") or "?", info.get("to") or "?",
                  backup)


def report_once(conn: sqlite3.Connection, db_path: str) -> bool:
    """Add the report for the last upgrade if it has none yet. Commits.
    Returns whether an item was added."""
    raw = db.get_state(conn, upgrade_notes.STATE_KEY)
    if not raw:
        return False
    info = json.loads(raw)
    at = info.get("at")
    if not isinstance(at, (int, float)) or db.get_state(conn, REPORTED_KEY) == repr(at):
        return False
    try:
        title, body = build(conn, db_path, info)
    except Exception as e:          # never fail a poll, and don't retry forever
        if isinstance(e, sqlite3.OperationalError) and db.is_busy(e):
            print("[warn] upgrade report: database busy", file=sys.stderr, flush=True)
            return False            # try again on the next poll
        print(f"[warn] upgrade report: {type(e).__name__}", file=sys.stderr, flush=True)
        title, body = (f"What the upgrade to {_clean(info.get('to'))} changed",
                       "patchbay couldn't compare the model before and after this upgrade.")
    added = review.add(conn, f"upgrade-report:{info.get('from')}->{info.get('to')}:{at!r}",
                       "report", title, body, release=info.get("to"))
    db.set_state(conn, REPORTED_KEY, repr(at))
    conn.commit()
    return added


def run(settings: Any, cycle: Any, full: bool) -> None:
    """The poller's step, after the poll committed. Only the first complete
    poll after an upgrade does anything. Never raises."""
    if not (full and getattr(cycle, "ran", False)) or not settings.declarations_readable:
        return
    try:
        with db.connect(settings.db_path) as conn:
            report_once(conn, settings.db_path)
    except Exception as e:
        print(f"[warn] upgrade report: {type(e).__name__}", file=sys.stderr, flush=True)


def sample() -> tuple[str, str]:
    """A made-up report, for `patchbay demo`."""
    d = {"sources": {"before": {"librenms": ("ok", "12 devices"), "unifi": ("ok", "3 APs")},
                     "after": {"librenms": ("ok", "12 devices"), "unifi": ("fail", "timed out")}},
         "links": {"added": [(("sw1", "Gi1/0/3", "ap1", "eth0"), "lldp")],
                   "removed": [], "changed": [(("sw1", "Gi1/0/5", "sw2", "Gi1/0/5"),
                                               "lldp", "lldp,unifi")]},
         "vlans": {"added": [], "removed": [(("sw1", "Gi1/0/7", 20), "untagged")],
                   "changed": []},
         "alerts": {"added": [("source-failed:unifi", "warn")], "removed": [], "changed": []}}
    return render(d, "0.34.0", release.__version__, "pre-upgrade-0.34.0-to-sample.db")
