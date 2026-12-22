"""Every address a host has, as the pages and MCP list it (#579).

A row on /clients or /guests shows one address: the endpoint's, or the
VM's management address. The sources report more: a VM's guest tools list
each address of each NIC, a wireless controller a client's IPv6 addresses,
and the firewall its ARP and NDP tables and DHCP leases. This module puts
them together by MAC, from `nic_addresses` (the addresses that only the
lists use), `address_sightings` (the ones drift judges, #198), and the
endpoint rows, so each address says which sources report it.

It only reads, and nothing here feeds drift, placement, the maps, or a
count: those read endpoints and address_sightings as before. The MCP server
opens the database without migrating it, so a table that an older release
didn't make reads as empty. Link-local addresses are never listed
(`db.shown_address`).
"""

from __future__ import annotations

import ipaddress
import sqlite3
from typing import Iterable

from . import db
from .normalize import canon_mac

FAMILY = {4: "IPv4", 6: "IPv6"}


def _has(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                        (table,)).fetchone() is not None


class Book:
    """Every address each source reports, by canonical MAC (`by_mac`), read
    once; `for_mac`, `for_device`, and `listed` shape them for one row."""

    def __init__(self, conn: sqlite3.Connection):
        # canonical MAC -> address -> {"sources": set, "nic": str | None}
        self.by_mac: dict[str, dict[str, dict]] = {}
        if _has(conn, "nic_addresses"):
            for r in conn.execute("SELECT mac, ip, how, source, nic FROM nic_addresses"):
                self._add(r["mac"], r["ip"], f"{r['source']} {r['how']}", r["nic"])
        if _has(conn, "address_sightings"):
            for r in conn.execute("SELECT mac, ip, kind, source FROM address_sightings"):
                self._add(r["mac"], r["ip"], f"{r['source']} {r['kind']}")
        # the endpoint row's address, which a source can write without a
        # sighting (IPAM); named by its source alone where that source has
        # no sighting of the address already
        for r in conn.execute("SELECT mac, ip, source FROM endpoints WHERE ip IS NOT NULL"):
            ip = db.shown_address(r["ip"])
            have = self.by_mac.get(canon_mac(r["mac"]), {}).get(ip or "", {})
            if not any(s.split(" ", 1)[0] == r["source"] for s in have.get("sources", ())):
                self._add(r["mac"], r["ip"], r["source"])
        self._ifaces: dict[str, list[tuple[str, str]]] | None = None
        self._conn = conn

    def _add(self, mac: str | None, ip: str | None, label: str,
             nic: str | None = None) -> None:
        m, a = canon_mac(mac or ""), db.shown_address(ip)
        if not m or a is None:
            return
        e = self.by_mac.setdefault(m, {}).setdefault(a, {"sources": set(), "nic": None})
        e["sources"].add(label)
        e["nic"] = e["nic"] or nic

    def for_mac(self, mac: str | None, primary: str | None = None,
                primary_source: str | None = None) -> list[dict]:
        """The addresses of one MAC, as `listed` gives them."""
        return listed(self.by_mac.get(canon_mac(mac or ""), {}), primary, primary_source)

    def for_device(self, name: str, primary: str | None = None,
                   primary_source: str | None = None) -> list[dict]:
        """The addresses of every MAC of the device's interfaces, each with
        the NIC that has it: the label the guest tools report, else the
        interface's own name."""
        if self._ifaces is None:
            self._ifaces = {}
            for r in self._conn.execute(
                    "SELECT d.name AS dev, i.name AS iface, i.mac FROM interfaces i "
                    "JOIN devices d ON d.id = i.device_id WHERE i.mac IS NOT NULL "
                    "ORDER BY i.name"):
                self._ifaces.setdefault(r["dev"], []).append((r["mac"], r["iface"]))
        merged: dict[str, dict] = {}
        for mac, iface in self._ifaces.get(name, []):
            for ip, e in self.by_mac.get(canon_mac(mac), {}).items():
                m = merged.setdefault(ip, {"sources": set(), "nic": None})
                m["sources"] |= e["sources"]
                m["nic"] = m["nic"] or e["nic"] or iface
        return listed(merged, primary, primary_source)


def listed(entries: dict[str, dict], primary: str | None = None,
           primary_source: str | None = None) -> list[dict]:
    """One row's addresses, IPv4 first, each as {ip, family, sources, nic,
    shown}: `shown` marks the one the row's address column already shows
    (`primary`), which joins the list with `primary_source` when no source
    lists it. A row's "+N" counts the ones not shown."""
    rows = {ip: {"sources": set(e["sources"]), "nic": e["nic"]}
            for ip, e in entries.items()}
    shown = db.shown_address(primary)
    if shown is not None and shown not in rows:
        rows[shown] = {"sources": {primary_source} if primary_source else set(),
                       "nic": None}
    out = []
    for ip, e in rows.items():
        a = ipaddress.ip_address(ip)
        out.append({"ip": ip, "family": FAMILY[a.version],
                    "sources": sorted(e["sources"]), "nic": e["nic"],
                    "shown": ip == shown, "_key": (a.version, int(a))})
    out.sort(key=lambda r: r.pop("_key"))
    return out


def for_guests(conn: sqlite3.Connection, guests: Iterable,
               book: Book | None = None) -> dict[str, list[dict]]:
    """Each guest's addresses by its name, for the guest tables."""
    book = book or Book(conn)
    return {g["name"]: book.for_device(g["name"], g["mgmt_ip"], g["source"])
            for g in guests}


def for_endpoints(conn: sqlite3.Connection, endpoints: Iterable,
                  book: Book | None = None) -> dict[str, list[dict]]:
    """Each endpoint's addresses by its MAC, as the row stores it."""
    book = book or Book(conn)
    return {e["mac"]: book.for_mac(e["mac"], e["ip"], e["source"]) for e in endpoints}
