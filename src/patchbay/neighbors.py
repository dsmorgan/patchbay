"""Neighbors that nothing monitors yet (#355).

Switches report the devices they hear over LLDP or CDP, and patchbay keeps
those reports in its `links` table. A neighbor that matches no device
patchbay knows is a candidate for the monitoring engine: Settings > Devices
lists it, and a signed-in session can add it with the existing add route, or
dismiss it. The list comes only from data that earlier polls stored: nothing
here scans, and nothing is sent to a neighbor or to a device. Where nothing
stored gives an address, the page may ask DNS for the name's (#673, look_up).

A neighbor is *known* when it matches a device by any of:

- name: case-insensitive, with and without its DNS domain ("SW2.example.net"
  is "sw2");
- address: any IP that patchbay holds for the device (its management address,
  its ports, the engine's list, the Settings list, and the addresses that
  ARP and IPAM tie to its MACs or its name);
- MAC: any MAC of the device's ports. A neighbor that LLDP names by its
  chassis MAC matches this way.

A neighbor whose name resolves, through IPAM or what ARP and DHCP saw, to an
address or a MAC of a known device is known too.

Dismissals are rows in `neighbor_dismissals`, keyed by the neighbor's name,
address, or MAC as `identity` normalizes it. They are plain patchbay state:
they live in the database file, so a backup holds them and a restart keeps
them. Nothing here writes to the monitoring engine.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from . import db, link_sources, name_lookup, passed_on
from .dns_fallback import ip_text, name_key
from .find import classify
from .link_sources import marks
from .normalize import canonical_name, real_mac

# a neighbor that no switch has reported for this long isn't offered
FRESH_S = 7 * 86400
# the most places that a suggestion lists as where it was heard
MAX_SEEN = 3


def identity(remote: Any) -> tuple[str, str] | None:
    """What a neighbor calls itself, as (kind, key): "mac" with the colon
    form, "ip" with the compressed address, or "name" with the name
    lowercased and without its domain. None for text that names nothing."""
    text = remote.strip() if isinstance(remote, str) else ""
    if not text or text == "?":
        return None
    kind, key = classify(text)
    if kind == "mac" and real_mac(key) is None:
        return None
    return (kind, key) if key else None


def short_name(name: Any) -> str:
    """How a neighbor's name compares with others: the identity key, or a
    device's name without its domain."""
    ident = identity(name)
    return ident[1] if ident else canonical_name(name_key(name))


def _mac(value: Any) -> str | None:
    """A MAC in the colon form, or None for a placeholder or anything else."""
    ident = identity(value)
    return ident[1] if ident and ident[0] == "mac" else None


@dataclass
class Known:
    """What patchbay knows about the devices it has: their names, addresses,
    and MACs, and what it can say of the names and addresses of others."""
    names: set[str] = field(default_factory=set)
    ips: set[str] = field(default_factory=set)
    macs: set[str] = field(default_factory=set)
    # MACs that ARP, DHCP, or IPAM tie to a known device's address or name
    tied_macs: set[str] = field(default_factory=set)
    # name -> addresses and MACs that IPAM, ARP, and DHCP tie to the name
    named_ips: dict[str, set[str]] = field(default_factory=dict)
    named_macs: dict[str, set[str]] = field(default_factory=dict)
    # MAC -> the addresses that ARP, DHCP, and IPAM saw it at
    mac_ips: dict[str, set[str]] = field(default_factory=dict)

    def add_name(self, name: Any) -> None:
        key = name_key(name)
        if key:
            self.names |= {key, canonical_name(key)}

    def add_ip(self, value: Any) -> None:
        text = value.split("/", 1)[0] if isinstance(value, str) else value
        if (ip := ip_text(text)) is not None:
            self.ips.add(ip)

    def add_mac(self, value: Any) -> None:
        if (mac := _mac(value)) is not None:
            self.macs.add(mac)

    def tie(self, name: Any, ip: Any = None, mac: Any = None) -> None:
        """Record that `name` has had this address and this MAC."""
        if (a := ip_text(ip)) is not None and (m := _mac(mac)) is not None:
            self.mac_ips.setdefault(m, set()).add(a)
        key = canonical_name(name_key(name))
        if not key:
            return
        if (a := ip_text(ip)) is not None:
            self.named_ips.setdefault(key, set()).add(a)
        if (m := _mac(mac)) is not None:
            self.named_macs.setdefault(key, set()).add(m)

    def matches(self, remote: Any) -> bool:
        """Whether the neighbor `remote` is a device that patchbay knows."""
        ident = identity(remote)
        if ident is None:
            return True     # nothing to suggest: it names no one
        kind, key = ident
        if kind == "mac":
            return key in self.macs or key in self.tied_macs
        if kind == "ip":
            return key in self.ips or key in self.names
        if key in self.names or name_key(remote) in self.names:
            return True
        return bool(self.named_ips.get(key, set()) & self.ips
                    or self.named_macs.get(key, set()) & self.macs)


def _engine_devices(conn: sqlite3.Connection) -> list[dict]:
    """The monitoring engine's devices, as the last LibreNMS poll stored
    them. (Read here, not through devices.py, which holds the engine writes
    and is imported only where tests/test_read_only.py allows.)"""
    row = conn.execute(
        "SELECT payload FROM raw_payloads WHERE source = 'librenms' "
        "AND endpoint = 'devices' ORDER BY fetched_at DESC, rowid DESC LIMIT 1").fetchone()
    try:
        listed = json.loads(row[0]) if row else []
    except ValueError:
        listed = []
    return [d for d in listed if isinstance(d, dict)] if isinstance(listed, list) else []


def known(conn: sqlite3.Connection, settings_devices: Iterable[dict] = ()) -> Known:
    """The devices patchbay has, from its model, the monitoring engine's last
    device list, and the Settings device list. Devices that only stand for an
    unmanaged switch (source `inference`) aren't devices that anything polls,
    so a neighbor doesn't match them."""
    k = Known()
    ids = {}
    for r in conn.execute("SELECT id, name, mgmt_ip FROM devices WHERE source != 'inference'"):
        ids[r[0]] = r[1]
        k.add_name(r[1])
        k.add_ip(r[2])
    for r in conn.execute("SELECT device_id, mac, ip, ip6 FROM interfaces"):
        if r[0] in ids:
            k.add_mac(r[1])
            k.add_ip(r[2])
            k.add_ip(r[3])
    for d in _engine_devices(conn):
        for f in ("hostname", "sysName"):
            k.add_name(d.get(f))
        for f in ("ip", "overwrite_ip"):
            k.add_ip(d.get(f))
    for d in settings_devices:
        k.add_name(d.get("name"))
        k.add_ip(d.get("address"))
    # What ties a name, an address, and a MAC together. IPAM is curated by an
    # admin, so its hostnames count. ARP, DHCP, and UniFi rows carry names that
    # a client chose for itself, so a hostname from them never makes an address
    # or a MAC a device's: they count only by a MAC that the device owns, and
    # for resolving the neighbor's own name.
    cutoff = db.now() - FRESH_S
    trusted = [(r[0], r[1], r[2]) for r in conn.execute(
        "SELECT hostname, ip, mac FROM ipam_addresses")]
    reported = [(r[0], r[1], r[2]) for r in conn.execute(
        "SELECT hostname, ip, mac FROM endpoints WHERE last_seen IS NULL OR last_seen >= ?",
        (cutoff,))]
    reported += [(r[0], r[1], r[2]) for r in conn.execute(
        "SELECT hostname, ip, mac FROM address_sightings WHERE last_seen >= ?", (cutoff,))]
    for host, ip, mac in trusted + reported:
        k.tie(host, ip, mac)

    def named(host: Any) -> bool:
        return bool(host) and (name_key(host) in k.names
                               or canonical_name(name_key(host)) in k.names)
    # the device's own addresses, then what IPAM adds, and the MACs tied to those
    for host, ip, mac in trusted:
        if (a := ip_text(ip)) and (named(host) or _mac(mac) in k.macs):
            k.ips.add(a)
    for host, ip, mac in trusted:
        if (m := _mac(mac)) is not None and (ip_text(ip) in k.ips or named(host)):
            k.tied_macs.add(m)
    # an address that ARP or DHCP saw at a MAC of the device is its address,
    # whatever name the client gave itself
    for host, ip, mac in reported:
        if (a := ip_text(ip)) and _mac(mac) in k.macs:
            k.ips.add(a)
    for r in conn.execute("SELECT alias, canonical FROM aliases"):
        if name_key(r[1]) in k.names or canonical_name(name_key(r[1])) in k.names:
            k.add_name(r[0])
    return k


def _heard(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Each neighbor that a switch reported lately and no device row names,
    by identity key, with where it was heard. Sorted for the page by name."""
    devices = {canonical_name(name_key(r[0])) for r in conn.execute(
        "SELECT name FROM devices WHERE source != 'inference'")}
    devices |= {canonical_name(name_key(r[0])) for r in conn.execute(
        "SELECT alias FROM aliases WHERE canonical IN "
        "(SELECT name FROM devices WHERE source != 'inference')")}
    cutoff = db.now() - FRESH_S
    discovery = link_sources.read(conn).discovery
    extra = _platforms(conn)
    heard: dict[str, dict[str, Any]] = {}
    for r in conn.execute(
            f"SELECT a_device, a_interface, b_device, b_interface, source, last_seen FROM links "
            f"WHERE source IN ({marks(discovery)}) AND last_seen >= ?", (*discovery, cutoff)):
        a_known = canonical_name(name_key(r[0])) in devices
        b_known = canonical_name(name_key(r[2])) in devices
        if a_known == b_known:
            continue    # a cable between two devices, or between two unknown ends
        local, port, remote, remote_port = (r[0], r[1], r[2], r[3]) if a_known else (
            r[2], r[3], r[0], r[1])
        ident = identity(remote)
        if ident is None:
            continue
        item = heard.setdefault(ident[1], {
            "key": ident[1], "kind": ident[0], "name": name_key(remote), "seen": [],
            "last_seen": 0.0, "sources": set()})
        item["seen"].append({"device": local, "port": port})
        # the cable as the map draws it: this end's name as the link stores it
        item.setdefault("cables", []).append(
            {"device": local, "port": port,
             "remote_port": remote_port if remote_port != "?" else "", "source": r[4]})
        item["last_seen"] = max(item["last_seen"], r[5] or 0.0)
        item["sources"].add(r[4])
        item.setdefault("remote_port", remote_port if remote_port != "?" else "")
    # those behind another device on the port (#678), which have no cable there
    behind = passed_on.behind(conn)
    for r in behind:
        kind, key = identity(r["neighbor"])
        item = heard.setdefault(key, {
            "key": key, "kind": kind, "name": name_key(r["neighbor"]), "seen": [],
            "last_seen": 0.0, "sources": set(), "cables": [],
            "remote_port": r["neighbor_interface"]})
        if {"device": r["device"], "port": r["interface"]} in item["seen"]:
            continue    # the flood guard kept its cable
        item["seen"].append({"device": r["device"], "port": r["interface"],
                             "behind": name_key(r["via"])})
        item["last_seen"] = max(item["last_seen"], r["last_seen"])
        item["sources"].add(link_sources.DEVICE[0])
    for key, item in heard.items():
        item.update(extra.get(key, {}))
    _second_names(heard, behind)
    return heard


def _platforms(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """What the monitoring engine's last link list says of each neighbor:
    its platform and the protocol it was heard by (LLDP or CDP), by the
    neighbor's identity key."""
    row = conn.execute(
        "SELECT payload FROM raw_payloads WHERE source = 'librenms' "
        "AND endpoint = 'resources/links' ORDER BY fetched_at DESC, rowid DESC LIMIT 1"
    ).fetchone()
    try:
        links = json.loads(row[0]) if row else []
    except ValueError:
        links = []
    out: dict[str, dict[str, Any]] = {}
    for l in links if isinstance(links, list) else ():
        ident = identity(l.get("remote_hostname")) if isinstance(l, dict) else None
        if ident is None:
            continue
        got = out.setdefault(ident[1], {"protocols": set()})
        if isinstance(l.get("protocol"), str):
            got["protocols"].add(passed_on.protocol(l["protocol"]))
        for src, dst in (("remote_platform", "platform"), ("protocol", "protocol")):
            if isinstance(l.get(src), str) and l[src].strip():
                got.setdefault(dst, l[src].strip()[:80])
    return out


# --- dismissals ---------------------------------------------------------------------

def dismissed(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    return {r[0]: {"key": r[0], "name": r[1], "at": r[2], "by": r[3]} for r in conn.execute(
        "SELECT key, name, dismissed_at, dismissed_by FROM neighbor_dismissals "
        "ORDER BY name, key")}


def dismiss(conn: sqlite3.Connection, key: str, name: str, who: str) -> bool:
    """Hide a neighbor from the list. Returns False for a key that isn't an
    identity key (it would hide nothing)."""
    ident = identity(key)
    if ident is None or ident[1] != key:
        return False
    conn.execute(
        "INSERT INTO neighbor_dismissals (key, name, dismissed_at, dismissed_by) "
        "VALUES (?, ?, ?, ?) ON CONFLICT(key) DO NOTHING",
        (key, (name or key)[:200], db.now(), (who or "")[:200]))
    conn.commit()
    return True


def restore(conn: sqlite3.Connection, key: str) -> bool:
    conn.execute("DELETE FROM neighbor_dismissals WHERE key = ?", (key,))
    conn.commit()
    return True


# --- the list ---------------------------------------------------------------------

def suggestions(conn: sqlite3.Connection, settings_devices: Iterable[dict] = ()) -> dict[str, Any]:
    """The neighbors to offer: heard lately, matching no known device, and
    not dismissed. `hidden` is the dismissed ones that would otherwise show."""
    have = known(conn, settings_devices)
    gone = dismissed(conn)
    shown, hidden = [], []
    for key, item in _heard(conn).items():
        if have.matches(item["name"]):
            continue
        item["seen"] = _distinct(item["seen"])
        # one cable heard by both LLDP and CDP is still one cable
        item["cables"] = list({(c["device"], c["port"]): c for c in item["cables"]}.values())
        # a name that DNS can be asked for: not "sw 1", and not one of the stack's
        # own containers, which would answer with an address inside the stack
        name = name_lookup.hostname(item["name"]) if item["kind"] == "name" else None
        item["lookup"] = name if name and not name_lookup.own_name(name) else ""
        item["address"] = _address(have, item)
        # anyone on the network can give an address of theirs: one on the
        # internet is shown, never filled in (#673)
        if item["address"] and name_lookup.public(item["address"]):
            item["public"], item["address"] = item["address"], ""
        item["esxi"] = bool(ESXI.search(item.get("platform", "")))
        (hidden if key in gone else shown).append(item)
    _hints(shown)
    order = lambda i: (i["kind"] != "name", i["name"])
    return {"shown": sorted(shown, key=order),
            "dismissed": [{**gone[i["key"]], "name": i["name"]} for i in sorted(hidden, key=order)],
            # a dismissal whose neighbor isn't heard now stays, and can be undone
            "forgotten": [g for k, g in gone.items() if k not in {i["key"] for i in hidden}]}


def _distinct(seen: list[dict[str, str]]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for s in seen:
        if s not in out:
            out.append(s)
    return out


def _address(have: Known, item: dict[str, Any]) -> str:
    """The address to prefill from what patchbay stored: the neighbor's own,
    when it names itself by one, or the one address that IPAM, ARP, or DHCP
    ties to its name or its MAC. A loopback or link-local one is left out."""
    if item["kind"] == "ip":
        ips = {item["key"]}
    elif item["kind"] == "mac":
        ips = have.mac_ips.get(item["key"], set())
    else:
        ips = have.named_ips.get(item["key"], set())
    ips = {a for a in ips if name_lookup.usable(a)}
    return next(iter(ips)) if len(ips) == 1 else ""


# --- hints ------------------------------------------------------------------------

# what an ESXi host says of itself over CDP or LLDP
ESXI = re.compile(r"\besxi\b|vmware\s+esx", re.IGNORECASE)
# a Cisco phone names itself SEP and its MAC; others say what they are
SEP = re.compile(r"sep([0-9a-f]{4,12})(\..*)?", re.IGNORECASE)
PHONE = re.compile(r"phone\b|\bcp-\d{4}|\b(yealink|polycom|snom)\b", re.IGNORECASE)


def far_port(text: str) -> tuple[str, tuple[str, ...]] | None:
    """A far-end port as (type, numbers), so that "Gi1/0/1" is
    "GigabitEthernet1/0/1". None for one that names no port: nothing, or the
    MAC or address that some devices give as their port's ID."""
    text = text.strip().lower()
    ident = identity(text)
    if ident is None or ident[0] != "name":
        return None
    m = re.fullmatch(r"([a-z-]*)\s*(\d+(?:[/:]\d+)*)", text)
    return (m[1][:2], tuple(re.split("[/:]", m[2]))) if m else (text, ())


def one_port(a: tuple[str, tuple[str, ...]], b: tuple[str, tuple[str, ...]]) -> bool:
    """Whether two far-end ports can be one: the type may be left out, and so
    may the stack unit (1/0/14 is 0/14)."""
    if a[0] and b[0] and a[0] != b[0]:
        return False
    short, long = sorted((a[1], b[1]), key=len)
    return short == long or (len(short) > 1 and long[-len(short):] == short)


def _phone(item: Mapping[str, Any]) -> bool:
    return bool(SEP.fullmatch(item["name"]) or PHONE.search(item.get("platform", "")))


def _behind(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """Whether one of the two is a phone and the other the device that is
    plugged into it. A phone's own MAC, which its name has, is no other device."""
    if _phone(a) == _phone(b):
        return False
    phone, other = (a, b) if _phone(a) else (b, a)
    m = SEP.fullmatch(phone["name"])
    return not (m and other["key"].replace(":", "") == m[1].lower())


def _look_alike(a: Mapping[str, Any], b: Mapping[str, Any], port: tuple[str, str]) -> bool:
    """Whether the only two neighbors on `port` look like one device under two
    names. A device that speaks both protocols can give a different name in
    each, so: one address, or one heard by LLDP and the other by CDP, with
    far-end ports that don't differ. "eth0" on both says nothing when both
    have a name of their own: that is also two cameras behind a switch that
    patchbay can't see. Neither does a phone with a PC behind it."""
    if a["address"] and a["address"] == b["address"]:
        return True
    if _behind(a, b):
        return False
    if {frozenset(i.get("protocols", ())) for i in (a, b)} != {
            frozenset({"lldp"}), frozenset({"cdp"})}:
        return False
    ports = [far_port(c["remote_port"]) for i in (a, b) for c in i["cables"]
             if (c["device"], c["port"]) == port]
    return _ports_agree(ports, a["kind"] == b["kind"] == "name")


def _ports_agree(ports: list[tuple[str, tuple[str, ...]] | None], named: bool) -> bool:
    """Whether the far-end ports of two neighbors let them be one device. With
    a name of their own on both (`named`), a port has to say more than "eth0"."""
    given = [p for p in ports if p]
    if len(given) == 2 and not one_port(*given):
        return False
    return not named or any(len(numbers) > 1 for _, numbers in given)


def _second_names(heard: dict[str, dict[str, Any]], behind: Iterable[sqlite3.Row]) -> None:
    """Mark a neighbor that may be the switch it is behind, under another name
    (`second_of`, that switch's name; #696): the only one on the port whose
    far-end port agrees with the switch's, with no cable of its own, and neither a
    phone nor an ESXi host."""
    ports: dict[tuple[str, str], dict[str, str]] = {}
    for r in behind:
        key, via = identity(r["neighbor"]), identity(r["via"])
        item = heard[key[1]]
        if (not _phone(item) and not ESXI.search(item.get("platform", ""))
                and _ports_agree([far_port(r["neighbor_interface"]),
                                  far_port(r["via_interface"] or "")],
                                 key[0] == via[0] == "name")):
            ports.setdefault((r["device"], r["interface"]), {})[key[1]] = name_key(r["via"])
    for (device, port), there in ports.items():
        for key, via in there.items():
            # not where the flood guard kept its cable
            # or that has a cable of its own somewhere else (#730)
            if (len(there) == 1 and not heard[key]["cables"]
                    and {"device": device, "port": port,
                         "behind": via} in heard[key]["seen"]):
                heard[key]["second_of"] = via


def _hints(items: list[dict[str, Any]]) -> None:
    """Mark two entries heard on one port that may be the same device (`same`,
    the other's name): a hint only, nothing is merged."""
    ports: dict[tuple[str, str], list[dict]] = {}
    for item in items:
        item["same"] = []
        for c in item["cables"]:
            ports.setdefault((c["device"], c["port"]), []).append(item)
    for port, there in ports.items():
        if len(there) == 2 and _look_alike(*there, port):
            for one, other in (there, there[::-1]):
                if other["name"] not in one["same"]:
                    one["same"].append(other["name"])


def look_up(page: Mapping[str, Any]) -> None:
    """Ask DNS for the addresses that patchbay stored none for (#673), within
    one time limit for the whole list (name_lookup.many). An address is filled
    in only when DNS gives exactly one, and it isn't on the internet: any
    device can give itself any name, and the SNMP credential goes to the
    address you add. For the others, the row's **Look up** shows the answer."""
    wanted = {i["key"]: i["lookup"] for i in page["shown"]
              if i["lookup"] and not i["address"] and "public" not in i}
    found = name_lookup.many(wanted.values())
    for item in page["shown"]:
        answer = found.get(wanted.get(item["key"], ""))
        if answer is None:
            continue
        if len(answer.addresses) == 1 and not name_lookup.public(answer.addresses[0]):
            item["address"], item["address_from"] = answer.addresses[0], "dns"
        else:
            item["dns"] = len(answer.addresses)
    _hints(page["shown"])


def drawn(conn: sqlite3.Connection, settings_devices: Iterable[dict] = ()) -> list[dict[str, Any]]:
    """The neighbors that the Topology map draws as "not monitored" nodes
    (#551): the ones the list offers, with the `cables` that switches
    report to each. One that is only behind another device has none, and the
    map leaves it out. A dismissed neighbor isn't drawn, and neither is one
    that is a known device under another name. Read-only, like the list."""
    return suggestions(conn, settings_devices)["shown"]


def page(conn: sqlite3.Connection, doc: dict[str, Any],
         esxi_covered: bool = False) -> dict[str, Any]:
    """`esxi_covered`: the vSphere data source is set up, so no ESXi host
    suggests it."""
    out = suggestions(conn, doc.get("devices", ()))
    out["max_seen"] = MAX_SEEN
    out["esxi_covered"] = esxi_covered
    # why the list is empty (#683): no switch was read yet, none reports a neighbor, or each
    # one is known
    out["empty"] = ("unread" if not conn.execute("SELECT 1 FROM interfaces LIMIT 1").fetchone()
                    else "silent" if not conn.execute(
                        f"SELECT 1 FROM links WHERE source IN ({marks(link_sources.DEVICE)}) "
                        "LIMIT 1", link_sources.DEVICE).fetchone() else "known")
    return out
