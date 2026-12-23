"""Pass-throughs (#642, ADR-0008): gear that works as an invisible cable, such
as a powerline pair or a wireless bridge. A collector reports the two ports
that are its ends (db.save_passthroughs). The switch port cabled to one end
learns the hosts, and normalize places them at the other end.

`passthrough_hosts` records what a pass-through placed, so that the places go
when it does, whichever source owns the endpoint rows by then."""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable

from .link_sources import DECLARED, INFERRED

Port = tuple[str, str]      # (device, interface)


def _rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM passthroughs").fetchall()


def _ends(row: sqlite3.Row) -> tuple[Port, Port]:
    return ((row["a_device"], row["a_interface"]),
            (row["b_device"], row["b_interface"]))


def _pairs(rows: list[sqlite3.Row]) -> list[tuple[Port, Port]]:
    """The pass-throughs, each once, without those that have an end with
    more than one peer."""
    peers: dict[Port, set[Port]] = {}
    for r in rows:
        a, b = _ends(r)
        peers.setdefault(a, set()).add(b)
        peers.setdefault(b, set()).add(a)
    single = {end: next(iter(p)) for end, p in peers.items() if len(p) == 1}
    return sorted((a, b) for a, b in single.items() if a < b and single.get(b) == a)


def far_ends(conn: sqlite3.Connection,
             expired: Callable[[sqlite3.Row], bool],
             link_expired: Callable[[sqlite3.Row], bool]) -> dict[Port, Port]:
    """{switch port: the far end of the pass-through cabled to it}, with each
    switch port named as its MAC table names it. Drops the pass-throughs that
    `expired` says are over, and leaves them out, and the cables that
    `link_expired` says are.

    A Settings cable to an end outranks every other source's cable to that end,
    and another source's cable from the same switch to the other end. A
    pass-through places nothing while both ends are cabled, or more than one
    switch port is left, or that port also has a cable that leads away from the
    pair, or the far end is on no device."""
    rows = _rows(conn)
    if not rows:
        return {}
    live = []
    for r in rows:
        if expired(r):
            conn.execute("DELETE FROM passthroughs WHERE id = ?", (r["id"],))
        else:
            live.append(r)

    # a cable can name a port by its description, a MAC table by its ifName
    names: set[Port] = set()
    described: dict[Port, set[Port]] = {}
    for r in conn.execute("SELECT d.name AS dev, i.name AS iface, i.description AS descr "
                          "FROM interfaces i JOIN devices d ON d.id = i.device_id"):
        names.add((r["dev"], r["iface"]))
        if r["descr"]:
            described.setdefault((r["dev"], r["descr"]), set()).add((r["dev"], r["iface"]))

    devices = {r[0] for r in conn.execute("SELECT name FROM devices")}

    def as_learned(port: Port) -> Port:
        found = described.get(port, set())
        return next(iter(found)) if port not in names and len(found) == 1 else port

    # (end, other port, whether Settings states it), both directions
    cables: list[tuple[Port, Port, bool]] = []
    for r in conn.execute("SELECT * FROM links"):
        if r["source"] in INFERRED or link_expired(r):
            continue
        a, b = _ends(r)
        stated = r["source"] in DECLARED
        cables += [(a, as_learned(b), stated), (b, as_learned(a), stated)]

    out: dict[Port, set[Port]] = {}
    for one, two in _pairs(live):
        inside = {one[0], two[0]}

        def cabled(end: Port) -> set[tuple[Port, bool]]:
            # a cable that names no port ("?") means this end only when the
            # other end is on another device
            found = {(other, stated) for near, other, stated in cables
                     if other[0] not in inside
                     and (near == end or (one[0] != two[0] and near == (end[0], "?")))}
            settings = {other for other, stated in found if stated}
            if not settings:
                return found
            out = set()
            for port in settings:
                # one that names no switch port takes it from the same switch
                named = {other for other, stated in found
                         if not stated and other[0] == port[0] and other[1] != "?"}
                out |= {(p, True) for p in (port[1] == "?" and named) or {port}}
            return out

        found = {(port, far, stated) for end, far in ((one, two), (two, one))
                 for port, stated in cabled(end)}
        settings = {port[0] for port, _, stated in found if stated}
        found = {(port, far) for port, far, stated in found
                 if stated or port[0] not in settings}
        if len(found) != 1:
            continue
        port, far = next(iter(found))
        if port[1] == "?" or far[0] not in devices or any(
                as_learned(near) == port and other[0] not in inside
                for near, other, _ in cables):
            continue
        out.setdefault(port, set()).add(far)
    return {port: next(iter(far)) for port, far in out.items() if len(far) == 1}


def withdraw(conn: sqlite3.Connection, current: dict[Port, Port]) -> None:
    """Take back the places of pass-throughs that are gone, or whose switch
    port now leads elsewhere. A row keeps its address and name. A bare
    MAC-table row, with neither, goes."""
    for r in conn.execute("SELECT * FROM passthrough_hosts").fetchall():
        place = (r["mac"], r["device"], r["interface"])
        if current.get((r["switch"], r["port"])) == place[1:]:
            continue
        conn.execute("DELETE FROM endpoints WHERE mac = ? AND device = ? AND interface = ? "
                     "AND source = 'fdb' AND ip IS NULL AND hostname IS NULL", place)
        conn.execute("UPDATE endpoints SET device = NULL, interface = NULL "
                     "WHERE mac = ? AND device = ? AND interface = ?", place)
        conn.execute("DELETE FROM passthrough_hosts WHERE mac = ?", (r["mac"],))


def record(conn: sqlite3.Connection, placed: dict[str, tuple[Port, Port]]) -> None:
    """Keep {mac: (switch port, far end)} for the rows that ended up at their
    far end, and forget the records of rows that are elsewhere or gone."""
    for mac, (via, far) in placed.items():
        conn.execute("INSERT OR REPLACE INTO passthrough_hosts "
                     "(mac, device, interface, switch, port) VALUES (?, ?, ?, ?, ?)",
                     (mac, *far, *via))
    conn.execute("DELETE FROM passthrough_hosts WHERE NOT EXISTS ("
                 "SELECT 1 FROM endpoints e WHERE e.mac = passthrough_hosts.mac "
                 "AND e.device = passthrough_hosts.device "
                 "AND e.interface = passthrough_hosts.interface)")


def switch_ports(conn: sqlite3.Connection) -> dict[tuple[str, str, str], Port]:
    """{(mac, device, interface): the switch port whose MAC table speaks for
    that place}, for the rows that a pass-through placed."""
    return {(r["mac"], r["device"], r["interface"]): (r["switch"], r["port"])
            for r in conn.execute("SELECT * FROM passthrough_hosts")}


def rename(conn: sqlite3.Connection, resolve: Callable[[str], str]) -> None:
    """Follow device renames, keeping each row's ends sorted."""
    for r in _rows(conn):
        ends = _ends(r)
        new = sorted((resolve(d), i) for d, i in ends)
        if list(ends) == new:
            continue
        conn.execute("DELETE FROM passthroughs WHERE id = ?", (r["id"],))
        if new[0] != new[1]:
            conn.execute(
                "INSERT INTO passthroughs (a_device, a_interface, b_device, b_interface, "
                "source, last_seen) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(a_device, a_interface, b_device, b_interface, source) "
                "DO UPDATE SET last_seen = MAX(last_seen, excluded.last_seen)",
                (*new[0], *new[1], r["source"], r["last_seen"]))
    for column in ("device", "switch"):
        for r in conn.execute(f"SELECT DISTINCT {column} FROM passthrough_hosts").fetchall():
            if (new := resolve(r[0])) != r[0]:
                conn.execute(f"UPDATE passthrough_hosts SET {column} = ? "
                             f"WHERE {column} = ?", (new, r[0]))


def forget(conn: sqlite3.Connection, names: Iterable[str]) -> None:
    """The pass-throughs of devices that stopped existing."""
    conn.executemany("DELETE FROM passthroughs WHERE ? IN (a_device, b_device)",
                     [(n,) for n in names])
