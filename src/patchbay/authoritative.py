"""Authoritative endpoint re-homing (#760).

An authoritative cable says which device a port really leads to. Endpoints
that a source placed on one end are moved behind that device, and when the
device has no free port they pass through its explicit connections until a
device with a free physical port is reached. A device can opt in to passing
them through even when it has a free port (`device_traversal`).
"""
from __future__ import annotations

import sqlite3
from collections import deque
from collections.abc import Callable, Iterable

import networkx as nx

from .link_sources import INFERRED
from .ports import is_management, natural, port_kind

NOT_SPARE = ("monitor-dst", "monitor-src", "lag-member", "stacking", "vlans-hidden")


def _canon_mac(mac: str | None) -> str:
    return "".join(c for c in (mac or "").lower() if c in "0123456789abcdef")


def _auth_key(row: Iterable) -> tuple[tuple[str, str], tuple[str, str]]:
    a, b, c, d = row
    first, second = (a, b), (c, d)
    return (first, second) if first <= second else (second, first)


def _compatible(actual: str, wanted: str) -> bool:
    return actual == wanted or wanted == "?" or actual == "?"


def _matches_decl(row: tuple[str, str, str, str],
                  auth: tuple[str, str, str, str]) -> bool:
    a, b, c, d = row
    e, f, g, h = auth
    return (_compatible(a, e) and _compatible(b, f)
            and _compatible(c, g) and _compatible(d, h)) or \
           (_compatible(a, g) and _compatible(b, h)
            and _compatible(c, e) and _compatible(d, f))


def _auth_rows(conn: sqlite3.Connection,
               auth_links: Iterable[tuple[str, str, str, str]]) -> list[tuple[str, str, str, str]]:
    wanted = list(auth_links)
    if not wanted:
        return []
    rows = []
    seen = set()
    for r in conn.execute("SELECT a_device, a_interface, b_device, b_interface "
                          "FROM links WHERE source = 'declared'"):
        row = tuple(r)
        if row not in seen and any(_matches_decl(row, a) for a in wanted):
            seen.add(row)
            rows.append(row)
    return rows


def _explicit_graph(conn: sqlite3.Connection) -> nx.MultiGraph:
    g = nx.MultiGraph()
    for r in conn.execute("SELECT a_device, a_interface, b_device, b_interface, source "
                          "FROM links"):
        if r["source"] in INFERRED or r["a_device"] == r["b_device"]:
            continue
        g.add_edge(r["a_device"], r["b_device"],
                   a_device=r["a_device"], a_interface=r["a_interface"],
                   b_device=r["b_device"], b_interface=r["b_interface"],
                   source=r["source"])
    return g


def _busy_ports(conn: sqlite3.Connection, ignore_macs: set[str]) -> dict[str, set[str]]:
    from . import device_view

    busy: dict[str, set[str]] = {}
    for r in conn.execute(
            "SELECT a_device, a_interface, b_device, b_interface FROM links "
            "UNION ALL SELECT a_device, a_interface, b_device, b_interface "
            "FROM known_cables WHERE retired_at IS NULL"):
        for dev, iface in ((r[0], r[1]), (r[2], r[3])):
            if iface and iface != "?":
                busy.setdefault(dev, set()).add(iface)
    for r in conn.execute("SELECT mac, device, interface FROM endpoints "
                          "WHERE device IS NOT NULL AND interface IS NOT NULL"):
        if _canon_mac(r["mac"]) in ignore_macs:
            continue
        busy.setdefault(r["device"], set()).add(r["interface"])
    for dev, iface in device_view.alert_ports(conn):
        if iface and iface != "?":
            busy.setdefault(dev, set()).add(iface)
    return busy


def _free_ports(conn: sqlite3.Connection, device: str,
                busy: dict[str, set[str]]) -> list[str]:
    roles: dict[str, set[str]] = {}
    for r in conn.execute("SELECT interface, role FROM port_roles WHERE device = ?",
                          (device,)):
        roles.setdefault(r["interface"], set()).add(r["role"])
    used = busy.get(device, set())
    out = []
    for r in conn.execute(
            "SELECT i.name, i.oper_status FROM interfaces i JOIN devices d "
            "ON d.id = i.device_id WHERE d.name = ? ORDER BY i.name", (device,)):
        name = r["name"]
        if (port_kind(name) != "physical" or is_management(name)
                or roles.get(name, set()) & set(NOT_SPARE)
                or name in used or name.removeprefix("ethernet") in used):
            continue
        out.append((0 if (r["oper_status"] or "").lower() == "up" else 1,
                    natural(name), name))
    return [name for _, _, name in sorted(out)]


def _find_target(graph: nx.MultiGraph, start_device: str, incoming_port: str,
                 free: Callable[[str], list[str]],
                 pass_through: set[str]) -> tuple[str, str] | None:
    ports = free(start_device)
    if ports and start_device not in pass_through:
        return start_device, ports[0]
    if not graph.has_node(start_device):
        return None
    visited = {start_device}
    queue = deque([(start_device, incoming_port)])
    while queue:
        cur, in_port = queue.popleft()
        if not graph.has_node(cur):
            continue
        candidates: list[tuple[list, list, list, str, str]] = []
        for nxt in graph.neighbors(cur):
            if nxt in visited:
                continue
            for attr in (graph.get_edge_data(cur, nxt) or {}).values():
                if cur == attr["a_device"]:
                    cur_port, nxt_port = attr["a_interface"], attr["b_interface"]
                else:
                    cur_port, nxt_port = attr["b_interface"], attr["a_interface"]
                if in_port and cur_port == in_port:
                    continue
                candidates.append((natural(nxt), natural(cur_port),
                                   natural(nxt_port), nxt, nxt_port))
        candidates.sort(key=lambda t: (t[0], t[1], t[2]))
        queued = set()
        for _, _, _, nxt, nxt_port in candidates:
            if nxt in visited or nxt in queued:
                continue
            queued.add(nxt)
            visited.add(nxt)
            ports = free(nxt)
            if ports and nxt not in pass_through:
                return nxt, ports[0]
            queue.append((nxt, nxt_port))
    return None


def _set_place(conn: sqlite3.Connection, mac: str,
               device: str | None, interface: str | None) -> None:
    conn.execute("UPDATE endpoints SET device = ?, interface = ? WHERE mac = ?",
                 (device, interface, mac))


def _track(conn: sqlite3.Connection, mac: str, device: str, interface: str,
           source_device: str, source_interface: str,
           auth: tuple[str, str, str, str]) -> None:
    a, b = _auth_key(auth)
    conn.execute(
        "INSERT OR REPLACE INTO authoritative_hosts "
        "(mac, device, interface, source_device, source_interface, "
        " auth_a_device, auth_a_interface, auth_b_device, auth_b_interface) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (mac, device, interface, source_device, source_interface,
         a[0], a[1], b[0], b[1]))


def _far_for(auth: tuple[str, str, str, str],
             source: tuple[str, str]) -> tuple[str, str] | None:
    a, b = (auth[0], auth[1]), (auth[2], auth[3])
    if source == a:
        return b
    if source == b:
        return a
    return None


def rename(conn: sqlite3.Connection, resolve: Callable[[str], str]) -> None:
    """Rewrite names in authoritative move records after a rename/alias."""
    rows = conn.execute("SELECT * FROM authoritative_hosts").fetchall()
    for r in rows:
        source = (resolve(r["source_device"]), r["source_interface"])
        device = resolve(r["device"])
        a = (resolve(r["auth_a_device"]), r["auth_a_interface"])
        b = (resolve(r["auth_b_device"]), r["auth_b_interface"])
        a, b = sorted((a, b))
        conn.execute(
            "UPDATE authoritative_hosts SET device = ?, source_device = ?, "
            "auth_a_device = ?, auth_a_interface = ?, auth_b_device = ?, "
            "auth_b_interface = ? WHERE mac = ?",
            (device, source[0], a[0], a[1], b[0], b[1], r["mac"]))


def rehome(conn: sqlite3.Connection,
           auth_links: Iterable[tuple[str, str, str, str]],
           pass_through: set[str] | None = None) -> None:
    """Move host endpoints across authoritative links and their device chain,
    and restore tracked endpoints when the declaration is gone."""
    pass_through = set(pass_through or ())
    auth_rows = _auth_rows(conn, auth_links)
    auth_by_key = {_auth_key(r): r for r in auth_rows}
    tracked = {r["mac"]: r for r in conn.execute(
        "SELECT * FROM authoritative_hosts").fetchall()}
    endpoints = {r["mac"]: r for r in conn.execute("SELECT * FROM endpoints")}

    # self-MAC endpoints on an authoritative port are withdrawn, not moved
    auth_ports = {(r[0], r[1]) for r in auth_rows} | {(r[2], r[3]) for r in auth_rows}
    self_macs = {_canon_mac(r[0]) for r in conn.execute(
        "SELECT mac FROM interfaces WHERE mac IS NOT NULL")}
    clear: set[str] = set()
    candidates: list[tuple[str, tuple[str, str], tuple[str, str],
                          tuple[str, str, str, str]]] = []
    for mac, e in endpoints.items():
        port = (e["device"], e["interface"])
        if port not in auth_ports:
            continue
        if _canon_mac(mac) in self_macs:
            clear.add(mac)
            continue
        for auth in auth_rows:
            if port in ((auth[0], auth[1]), (auth[2], auth[3])):
                far = _far_for(auth, port)
                if far:
                    candidates.append((mac, port, far, auth))
                    break

    ignore_macs = {_canon_mac(m) for m in (set(tracked) | {m for m, *_ in candidates} | clear)}
    busy = _busy_ports(conn, ignore_macs)
    free_cache: dict[str, list[str]] = {}

    def free(device: str) -> list[str]:
        if device not in free_cache:
            free_cache[device] = _free_ports(conn, device, busy)
        return free_cache[device]

    # first, restore/forget tracked moves whose authoritative declaration is gone
    for mac, r in list(tracked.items()):
        key = ((r["auth_a_device"], r["auth_a_interface"]),
               (r["auth_b_device"], r["auth_b_interface"]))
        auth_key = tuple(sorted(key))
        if auth_key in auth_by_key:
            continue
        e = conn.execute("SELECT device, interface FROM endpoints WHERE mac = ?",
                         (mac,)).fetchone()
        if e is not None and (e["device"], e["interface"]) == (r["device"], r["interface"]):
            _set_place(conn, mac, r["source_device"], r["source_interface"])
        conn.execute("DELETE FROM authoritative_hosts WHERE mac = ?", (mac,))
        tracked.pop(mac, None)

    for mac in clear:
        _set_place(conn, mac, None, None)
        conn.execute("DELETE FROM authoritative_hosts WHERE mac = ?", (mac,))
        tracked.pop(mac, None)

    graph = _explicit_graph(conn)
    handled: set[str] = set()

    def move_candidate(mac: str, source: tuple[str, str],
                       far: tuple[str, str],
                       auth: tuple[str, str, str, str]) -> None:
        target = _find_target(graph, far[0], far[1], free, pass_through)
        if target is None:
            conn.execute("DELETE FROM authoritative_hosts WHERE mac = ?", (mac,))
            tracked.pop(mac, None)
            return
        _set_place(conn, mac, *target)
        _track(conn, mac, *target, *source, auth)
        handled.add(mac)

    for mac, source, far, auth in candidates:
        move_candidate(mac, source, far, auth)

    # tracked rows not re-reported on the source port may have had their chain change
    for mac, r in list(tracked.items()):
        if mac in handled:
            continue
        e = conn.execute("SELECT device, interface FROM endpoints WHERE mac = ?",
                         (mac,)).fetchone()
        if e is None:
            conn.execute("DELETE FROM authoritative_hosts WHERE mac = ?", (mac,))
            continue
        first = (r["auth_a_device"], r["auth_a_interface"])
        second = (r["auth_b_device"], r["auth_b_interface"])
        key = (first, second) if first <= second else (second, first)
        auth = auth_by_key.get(key)
        if auth is None:
            continue
        source = (r["source_device"], r["source_interface"])
        far = _far_for(auth, source)
        if far is None:
            continue
        if (e["device"], e["interface"]) == (r["device"], r["interface"]):
            target = _find_target(graph, far[0], far[1], free, pass_through)
            if target is None:
                _set_place(conn, mac, *source)
                conn.execute("DELETE FROM authoritative_hosts WHERE mac = ?", (mac,))
            elif target != (r["device"], r["interface"]):
                _set_place(conn, mac, *target)
                _track(conn, mac, *target, *source, auth)
        elif (e["device"], e["interface"]) != source:
            # the source moved it somewhere else; stop overriding its placement
            conn.execute("DELETE FROM authoritative_hosts WHERE mac = ?", (mac,))
