"""Neighbors that a switch passes on (#678).

Some switches pass CDP on instead of stopping it, so the switch at the other
end of a cable also hears the devices plugged into the first one. Switches
don't pass LLDP on. So where LLDP names a switch on a port, a device heard
there only over CDP is behind that switch.

`neighbor_reports` holds what each port heard, and over which protocol: the
LibreNMS collector saves it, and `apply`, which normalize runs before anything
reads the cables, sets `via` to the switch that a neighbor is behind, and
removes the neighbor's cable on that port.

Only for neighbors that patchbay doesn't have. Other sources place the devices
that it has, and `normalize._drop_flooded_neighbors` weighs those.
"""
from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterable, Sequence
from typing import Any

from . import db
from .link_sources import DEVICE, marks

# a switch's port with one number: UniFi's "Port 14", MikroTik's "ether3"
_SWITCH_PORT = re.compile(r"(port|swp|ether|sfp\S*)[ -]?\d+", re.IGNORECASE)


def protocol(value: Any) -> str:
    """"lldp", "cdp", or "" for none. A monitoring engine also gives CDP's
    relatives (FDP, ISDP), and switches pass those on too."""
    text = value.strip().lower() if isinstance(value, str) else ""
    return text if text in ("", "lldp") else "cdp"


def save(conn: sqlite3.Connection, rows: Iterable[Sequence[Any]]) -> None:
    """Store what ports heard, as (device, interface, neighbor, the neighbor's
    interface, protocol). A report that stops coming ages out with its cable
    (`apply`)."""
    conn.executemany(
        "INSERT OR REPLACE INTO neighbor_reports (device, interface, neighbor, "
        "neighbor_interface, protocol, last_seen) VALUES (?, ?, ?, ?, ?, ?)",
        [(d, i, n, ni, protocol(p), db.now()) for d, i, n, ni, p in rows if i != "?"])


def rename(conn: sqlite3.Connection, resolve: Callable[[str], str]) -> None:
    """Follow device renames, as links do. A row that the last poll wrote under
    another name replaces the one under the device's own."""
    for col in ("device", "neighbor"):
        for (old,) in conn.execute(f"SELECT DISTINCT {col} FROM neighbor_reports").fetchall():
            if (new := resolve(old)) != old:
                conn.execute(f"UPDATE OR REPLACE neighbor_reports SET {col} = ? "
                             f"WHERE {col} = ?", (new, old))


def forget(conn: sqlite3.Connection, name: str) -> None:
    """The reports of and about a device that stopped existing."""
    conn.execute("DELETE FROM neighbor_reports WHERE ? IN (device, neighbor)", (name,))


def _switch(x: sqlite3.Row, device: sqlite3.Row | None) -> bool:
    """Whether the LLDP neighbor can have others behind it: a switch that
    patchbay has, or one that names its port as a switch does. A guest of a host
    that does so too, such as RouterOS with its "ether1", can't be told from a
    switch: an ESXi host that patchbay doesn't have is listed as behind it."""
    from .neighbors import SEP, far_port
    if device is not None:
        return device["role"] == "switch"
    port = far_port(x["neighbor_interface"])
    return port is not None and not SEP.fullmatch(x["neighbor"]) and (
        len(port[1]) > 1 or bool(_SWITCH_PORT.fullmatch(x["neighbor_interface"])))


def _second_name(x: sqlite3.Row, r: sqlite3.Row) -> bool:
    """Whether the CDP neighbor can be the LLDP one under another name, by the
    port that each gives. The page marks it, because it can as well be another
    device whose port has a similar name."""
    from .neighbors import SEP, far_port, one_port
    a, b = far_port(x["neighbor_interface"]), far_port(r["neighbor_interface"])
    return not SEP.fullmatch(r["neighbor"]) and (not a or not b or one_port(a, b))


def apply(conn: sqlite3.Connection, ttl: float,
          declared: Iterable[tuple[str, str, str, str]] = ()) -> None:
    """Set `via` on the report of every neighbor that is behind another, and
    remove its cable, unless it can be a second name of a switch that patchbay
    has. `declared` is the Settings cables: one to the CDP
    neighbor says that it's direct."""
    from .neighbors import identity, short_name
    conn.execute("DELETE FROM neighbor_reports WHERE last_seen < ?", (db.now() - ttl,))
    conn.execute("UPDATE neighbor_reports SET via = NULL WHERE via IS NOT NULL")
    ports: dict[tuple[str, str], list[sqlite3.Row]] = {}
    for r in conn.execute("SELECT * FROM neighbor_reports").fetchall():
        if identity(r["neighbor"]) and short_name(r["neighbor"]) != short_name(r["device"]):
            ports.setdefault((r["device"], r["interface"]), []).append(r)
    devices = {short_name(r["name"]): r for r in conn.execute(
        "SELECT name, role FROM devices WHERE source != 'inference'")}
    said = {(near, short_name(far[0])) for a, ai, b, bi in declared
            for near, far in (((a, ai), (b, bi)), ((b, bi), (a, ai)))}
    for port, heard in ports.items():
        lldp = {short_name(r["neighbor"]): r for r in heard if r["protocol"] == "lldp"}
        # several over LLDP: something passes even that on, and which one is
        # direct isn't known
        if len(lldp) != 1:
            continue
        [(key, x)] = lldp.items()
        if not _switch(x, devices.get(key)):
            continue
        for r in heard:
            name = short_name(r["neighbor"])
            if r["protocol"] != "cdp" or name == key or name in devices or (port, name) in said:
                continue
            # it stays beside a switch that patchbay doesn't have either, and
            # neighbors._hints marks the two
            second = _second_name(x, r)
            if second and key not in devices:
                continue
            conn.execute("UPDATE neighbor_reports SET via = ? WHERE device = ? AND interface = ? "
                         "AND neighbor = ?", (x["neighbor"], *port, r["neighbor"]))
            # beside one that it has, the flood guard decides about the cable, as
            # it always has: `via` only keeps the neighbor in the list (#696)
            if second:
                continue
            conn.execute(
                f"DELETE FROM links WHERE source IN ({marks(DEVICE)}) AND "
                "((a_device = ? AND a_interface = ? AND b_device = ?) OR "
                "(b_device = ? AND b_interface = ? AND a_device = ?))",
                (*DEVICE, *port, r["neighbor"], *port, r["neighbor"]))


def behind(conn: sqlite3.Connection) -> list[tuple[sqlite3.Row, bool]]:
    """The reports of the neighbors that `apply` found behind another, each
    with whether it can be that other device under a second name."""
    return [(r, any(_second_name(x, r) for x in conn.execute(
                "SELECT * FROM neighbor_reports WHERE device = ? AND interface = ? "
                "AND neighbor = ? AND protocol = 'lldp'", (r["device"], r["interface"], r["via"]))))
            for r in conn.execute("SELECT * FROM neighbor_reports WHERE via IS NOT NULL "
                                  "ORDER BY device, interface, neighbor").fetchall()]
