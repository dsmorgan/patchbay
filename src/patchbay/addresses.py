"""Every address a host has, as the pages and MCP list it (#579).

A row on /clients or /guests shows one address: the endpoint's, or the
VM's management address. The sources report more: a VM's guest tools list
each address of each NIC, a wireless controller a client's IPv6 addresses,
the firewall its ARP and NDP tables and DHCP leases. This module puts
them together by MAC, from `nic_addresses` (the addresses that only the
lists use), `address_sightings` (the ones drift judges, #198), and the
endpoint rows, so each address says which sources report it.

It only reads, and nothing here feeds drift, placement, the maps, or a
count: those read endpoints and address_sightings as before. The MCP server
opens the database without migrating it, so a table that an older release
didn't make reads as empty. Loopback, unspecified, multicast, and link-local
addresses are never listed, and a caller's `address_scopes` setting chooses
which of the remaining scopes to show.
"""

from __future__ import annotations

import ipaddress
import sqlite3
from collections.abc import Iterable

from . import db
from .normalize import canon_mac

FAMILY = {4: "IPv4", 6: "IPv6"}


def _has(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                        (table,)).fetchone() is not None


def _holds(held: dict, mac: str | None, ip: str | None) -> bool:
    return held.get(db.shown_address(ip)) == canon_mac(mac or "")


class Book:
    """Every address each source reports, by canonical MAC (`by_mac`), read
    once; `for_mac`, `for_device`, and `listed` shape them for one row.

    A sighted or endpoint address is listed only under the MAC that holds
    it as drift judges (`attention.address_holders`), as `find` lists it: a
    Wi-Fi bridge's MAC that ARP shows at every address behind it doesn't
    list them, and a previous holder's lease doesn't put the address under
    two hosts. A `nic_addresses` row is the MAC's own report (its guest
    tools, the controller's client entry, a neighbor entry), so it
    is listed as it is. Each address keeps the newest `last_seen` of its
    sources, so a list says how old each one is. With `scopes`, only the
    addresses whose `db.address_scope` is in it are kept."""

    def __init__(self, conn: sqlite3.Connection,
                 scopes: Iterable[str] | None = None) -> None:
        from .attention import address_holders

        self.scopes = tuple(scopes) if scopes is not None else db.ADDRESS_SCOPE_IDS
        # canonical MAC -> address -> {"sources": set, "nic", "last_seen"}
        self.by_mac: dict[str, dict[str, dict]] = {}
        for r in conn.execute(
                "SELECT mac, ip, how, source, nic, last_seen FROM nic_addresses"):
            self._add(r["mac"], r["ip"], f"{r['source']} {r['how']}", r["last_seen"],
                      r["nic"])
        # ip -> its holder's canonical MAC
        held = {db.shown_address(ip): canon_mac(h["mac"])
                for ip, h in address_holders(conn).items()}

        for r in conn.execute(
                "SELECT mac, ip, kind, source, last_seen FROM address_sightings"):
            if _holds(held, r["mac"], r["ip"]):
                self._add(r["mac"], r["ip"], f"{r['source']} {r['kind']}", r["last_seen"])
        # the endpoint row's address, which a source can write without a
        # sighting (IPAM); named by its source alone where that source has
        # no sighting of the address already
        for r in conn.execute(
                "SELECT mac, ip, source, last_seen FROM endpoints WHERE ip IS NOT NULL"):
            if not _holds(held, r["mac"], r["ip"]):
                continue
            ip = db.shown_address(r["ip"])
            have = self.by_mac.get(canon_mac(r["mac"]), {}).get(ip or "", {})
            if not any(s.split(" ", 1)[0] == r["source"] for s in have.get("sources", ())):
                self._add(r["mac"], r["ip"], r["source"], r["last_seen"])
        self._ifaces: dict[str, list[tuple[str, str]]] | None = None
        self._conn = conn

    def _add(self, mac: str | None, ip: str | None, label: str,
             last_seen: float | None, nic: str | None = None) -> None:
        m, a = canon_mac(mac or ""), db.shown_address(ip)
        scope = db.address_scope(ip)
        if not m or a is None or scope is None or scope not in self.scopes:
            return
        e = self.by_mac.setdefault(m, {}).setdefault(
            a, {"sources": set(), "nic": None, "last_seen": None})
        e["sources"].add(label)
        e["nic"] = e["nic"] or nic
        if last_seen and (e["last_seen"] is None or last_seen > e["last_seen"]):
            e["last_seen"] = last_seen

    def for_mac(self, mac: str | None, primary: str | None = None,
                primary_source: str | None = None) -> list[dict]:
        """The addresses of one MAC, as `listed` gives them."""
        return listed(self.by_mac.get(canon_mac(mac or ""), {}), primary, primary_source,
                      self.scopes)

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
                m = merged.setdefault(ip, {"sources": set(), "nic": None, "last_seen": None})
                m["sources"] |= e["sources"]
                m["nic"] = m["nic"] or e["nic"] or iface
                m["last_seen"] = max(filter(None, (m["last_seen"], e["last_seen"])),
                                     default=None)
        return listed(merged, primary, primary_source, self.scopes)


def listed(entries: dict[str, dict], primary: str | None = None,
           primary_source: str | None = None,
           scopes: Iterable[str] | None = None) -> list[dict]:
    """One row's addresses, IPv4 first, each as {ip, family, scope, sources,
    nic, last_seen, shown}: `scope` is a `db.ADDRESS_SCOPES` key, `last_seen`
    is the newest of its sources' (epoch seconds), and `shown` marks the one
    the row's address column already shows (`primary`), which joins the list
    with `primary_source` and no time when no source lists it. A row's "+N"
    counts the ones not shown. With `scopes`, addresses of other scopes are
    left out."""
    allowed = None if scopes is None else set(scopes)

    def keep(ip: str) -> bool:
        scope = db.address_scope(ip)
        return scope is not None and (allowed is None or scope in allowed)

    rows = {ip: {"sources": set(e["sources"]), "nic": e["nic"],
                 "last_seen": e.get("last_seen")}
            for ip, e in entries.items() if keep(ip)}
    shown = db.shown_address(primary)
    if shown is not None and keep(shown) and shown not in rows:
        rows[shown] = {"sources": {primary_source} if primary_source else set(),
                       "nic": None, "last_seen": None}
    out = []
    for ip, e in rows.items():
        a = ipaddress.ip_address(ip)
        scope = db.address_scope(ip)
        out.append({"ip": ip, "family": FAMILY[a.version],
                    "scope": scope,
                    "sources": sorted(e["sources"]), "nic": e["nic"],
                    "last_seen": e["last_seen"],
                    "shown": ip == shown, "_key": (a.version, int(a))})
    out.sort(key=lambda r: r.pop("_key"))
    return out


def best(items: list[dict] | None) -> dict | None:
    """The address to show for a VM with no main one (#825), from its
    `listed` addresses: the first, IPv4 before IPv6, that a source has
    reported about as recently as any other of its family. An old lease
    stays listed for days, and must not stand in for the address in use."""
    from .attention import DEVICE_STALE_S

    if not items:
        return None
    family = [a for a in items if a["family"] == items[0]["family"]]
    newest = max(a["last_seen"] or 0 for a in family)
    return next(a for a in family if (a["last_seen"] or 0) >= newest - DEVICE_STALE_S)


def for_guests(conn: sqlite3.Connection, guests: Iterable,
               book: Book | None = None,
               scopes: Iterable[str] | None = None) -> dict[str, list[dict]]:
    """Each guest's addresses by its name, for the guest tables. With no
    guests, reads nothing."""
    guests = list(guests)
    if not guests:
        return {}
    book = book or Book(conn, scopes)
    return {g["name"]: book.for_device(g["name"], g["mgmt_ip"], g["source"])
            for g in guests}


def for_endpoints(conn: sqlite3.Connection, endpoints: Iterable,
                  book: Book | None = None,
                  scopes: Iterable[str] | None = None) -> dict[str, list[dict]]:
    """Each endpoint's addresses by its MAC, as the row stores it. With no
    endpoints, reads nothing."""
    endpoints = list(endpoints)
    if not endpoints:
        return {}
    book = book or Book(conn, scopes)
    return {e["mac"]: book.for_mac(e["mac"], e["ip"], e["source"]) for e in endpoints}
