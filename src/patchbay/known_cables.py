"""Known cables (#79): stated cables remembered past the evidence TTL.

A pulled cable goes quiet: LLDP and UniFi stop reporting it, and its
`links` row expires at `normalize.EVIDENCE_TTL`. That is right for the map,
which should not draw a cable nobody reports, and wrong for the link-down
rule, which would clear while the cable is still out. This table keeps the
alerting half of the memory, so the map's lifecycle stays as it is.

Lifecycle, maintained by `record()` on every normalize:

    record    a stated link row (LinkSources.stated) upserts its cable;
              `last_up` refreshes while no end reports oper down and no
              end is stale (#491): a port no source has reported for the
              stale window isn't seen up, whatever its last status
    hold      the row outlives its link row; link-down keeps evaluating it
              while both ends are infrastructure (attention.INFRA_ROLES).
              Every stated cable is recorded, so a role learned later
              applies at once; a cable to a host stops alerting when its
              link row expires, as before this table existed
    supersede another stated cable claims one of its ports: a port has
              one cable, so the old record goes
    moved     a hint newer than last_up places the hypervisor NIC on
              another port while the old switch port is down (#291):
              normalize drops the cable's rows and forgets the record in
              the same pass, and keeps the move in app_state, which stands
              in for last_up while the source still reports the old
              neighbor. Nothing is left to raise link-down once the hint
              lapses
    retire    the operator says the cable is gone (`retire()`): the row is
              kept as a tombstone, so a link row the source still reports
              cannot bring the alert back; the cable is live again (and the
              tombstone lifted) once it is reported with no end down
    age out   not up for `retain_days` (link-down's parameter, default 30)
              and no longer reported: a decommissioned switch does not
              alert forever

Like `attention.py`, this imports no web framework: the poller calls it.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterable

from . import link_sources
from .attention import (CABLE_RETAIN_DAYS, DEVICE_STALE_S, PORT_DOWN_STATES,
                        rule_params)
from .link_sources import marks

Ends = tuple[tuple[str, str], tuple[str, str]]


def ends_of(a_device: str, a_interface: str, b_device: str, b_interface: str) -> Ends:
    """One orientation per cable, the one upsert_link stores and the
    link-down key reads."""
    a, b = sorted([(a_device, a_interface), (b_device, b_interface)])
    return a, b


def retain_days(conn: sqlite3.Connection) -> float:
    try:
        days = float(rule_params(conn, "link-down",
                                 {"retain_days": CABLE_RETAIN_DAYS})["retain_days"])
    except (TypeError, ValueError):
        return CABLE_RETAIN_DAYS
    return days if days > 0 else CABLE_RETAIN_DAYS


def stated(conn: sqlite3.Connection) -> dict[Ends, set[str]]:
    """Every cable a current links row states, with the sources stating it."""
    out: dict[Ends, set[str]] = {}
    sources = link_sources.read(conn).stated
    for r in conn.execute(
            f"SELECT * FROM links WHERE source IN ({marks(sources)})", sources):
        ends = ends_of(r["a_device"], r["a_interface"], r["b_device"], r["b_interface"])
        out.setdefault(ends, set()).add(r["source"])
    return out


def down_ports(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    """Ports reporting oper down, as link-down reads them."""
    return {(r["dev"], r["iface"]) for r in conn.execute(
        "SELECT d.name AS dev, i.name AS iface, i.oper_status FROM interfaces i "
        "JOIN devices d ON d.id = i.device_id")
        if (r["oper_status"] or "").lower() in PORT_DOWN_STATES}


def unseen_ports(conn: sqlite3.Connection, now: float,
                 ends: Iterable[tuple[str, str]]) -> set[tuple[str, str]]:
    """Those of `ends` (device, interface) that no source has reported for
    DEVICE_STALE_S at `now` (device_view.port_stale, #491): their status is
    their last. Only cable ends are looked up, by the unique (device, name)
    key, so a normalize doesn't scan every port."""
    cutoff = now - DEVICE_STALE_S
    return {e for e in ends if conn.execute(
        "SELECT 1 FROM interfaces i JOIN devices d ON d.id = i.device_id "
        "WHERE d.name = ? AND i.name = ? AND COALESCE(i.last_seen, 0) < ?",
        (*e, cutoff)).fetchone()}


def record(conn: sqlite3.Connection, now: float) -> None:
    """The normalize pass: record what is stated now, retire what another
    cable superseded, and age out what has been gone for retain_days. A
    stale end (unseen_ports) keeps last_up, and a retirement, where they
    were: nobody saw the cable up (#491)."""
    current = stated(conn)
    down = down_ports(conn) | unseen_ports(
        conn, now, {e for ends in current for e in ends})
    for (a, b) in current:
        up = None if a in down or b in down else now
        # a cable reported with no end down is live: last_up refreshes and
        # a retirement is lifted, because the cable is plainly back
        conn.execute(
            "INSERT INTO known_cables (a_device, a_interface, b_device, b_interface, "
            "first_seen, last_up) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (a_device, a_interface, b_device, b_interface) DO UPDATE SET "
            "last_up = COALESCE(excluded.last_up, last_up), "
            "retired_at = CASE WHEN excluded.last_up IS NULL THEN retired_at END",
            (*a, *b, now, up))
    # one cable per port: a record whose port a current cable claims (the
    # cable moved, or a '?' end was since resolved) describes nothing
    claimed = {e for ends in current for e in ends if e[1] != "?"}
    cutoff = now - retain_days(conn) * 86400
    for r in conn.execute("SELECT * FROM known_cables").fetchall():
        ends = ends_of(r["a_device"], r["a_interface"], r["b_device"], r["b_interface"])
        if ends in current:
            continue
        if any(e in claimed for e in ends if e[1] != "?") \
                or (r["last_up"] or r["first_seen"]) < cutoff:
            _delete(conn, ends)


def forget(conn: sqlite3.Connection, ends: Ends) -> None:
    """Drop a cable's record outright: its declaration was removed, which
    is the operator retiring it (normalize._apply_declared_links)."""
    _delete(conn, ends)


def forget_unstated(conn: sqlite3.Connection, devices: set[str]) -> None:
    """Drop the records of `devices` that nothing states now (#681). They just
    got an infrastructure role, which holds a record past its link row: without
    this, each cable pulled in the last `retain_days`, silent until now, would
    alert at once."""
    from .normalize import stored_name_resolver

    name = stored_name_resolver(conn)
    current = {ends_of(name(a[0]), a[1], name(b[0]), b[1]) for a, b in stated(conn)}
    for r in conn.execute("SELECT * FROM known_cables").fetchall():
        ends = ends_of(r["a_device"], r["a_interface"], r["b_device"], r["b_interface"])
        if ends not in current and (ends[0][0] in devices or ends[1][0] in devices):
            _delete(conn, ends)


def _delete(conn: sqlite3.Connection, ends: Ends) -> None:
    conn.execute("DELETE FROM known_cables WHERE a_device = ? AND a_interface = ? "
                 "AND b_device = ? AND b_interface = ?", (*ends[0], *ends[1]))


def rename(conn: sqlite3.Connection, resolve) -> None:
    """Follow device renames (normalize._rename_refs): rewrite each end
    through `resolve`, restore the sorted orientation, and fold a record
    into a twin that already holds the new name. The fold keeps the oldest
    first sighting, the newest up time, and a retirement only if both
    halves were retired."""
    for r in conn.execute("SELECT * FROM known_cables").fetchall():
        old = ends_of(r["a_device"], r["a_interface"], r["b_device"], r["b_interface"])
        new = ends_of(resolve(r["a_device"]), r["a_interface"],
                      resolve(r["b_device"]), r["b_interface"])
        if new == old:
            continue
        _delete(conn, old)
        twin = conn.execute(
            "SELECT * FROM known_cables WHERE a_device = ? AND a_interface = ? "
            "AND b_device = ? AND b_interface = ?", (*new[0], *new[1])).fetchone()
        first, up, retired = r["first_seen"], r["last_up"], r["retired_at"]
        if twin is not None:
            first = min(first, twin["first_seen"])
            up = max((x for x in (up, twin["last_up"]) if x is not None), default=None)
            retired = (max(retired, twin["retired_at"])
                       if retired is not None and twin["retired_at"] is not None else None)
            _delete(conn, new)
        conn.execute(
            "INSERT INTO known_cables (a_device, a_interface, b_device, b_interface, "
            "first_seen, last_up, retired_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (*new[0], *new[1], first, up, retired))


def retire(conn: sqlite3.Connection, ends: Ends, now: float) -> bool:
    """Mark a cable as removed on purpose. False when nothing states or
    remembers it. A declared cable is the declaration's to retire, so the
    caller refuses it before calling this."""
    known = conn.execute(
        "SELECT 1 FROM known_cables WHERE a_device = ? AND a_interface = ? "
        "AND b_device = ? AND b_interface = ?", (*ends[0], *ends[1])).fetchone()
    if known is None and ends not in stated(conn):
        return False
    conn.execute(
        "INSERT INTO known_cables (a_device, a_interface, b_device, b_interface, "
        "first_seen, retired_at) VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (a_device, a_interface, b_device, b_interface) DO UPDATE SET "
        "retired_at = excluded.retired_at", (*ends[0], *ends[1], now, now))
    return True


def link_down_key(ends: Ends) -> str:
    return "link-down:" + ":".join(f"{d}:{i}" for d, i in ends)
