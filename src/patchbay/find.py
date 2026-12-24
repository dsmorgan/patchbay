"""Where is it? One lookup for a MAC, an IP address, a hostname, or an alias.

`find` answers from the model the pages draw: the device a name or address
belongs to, the switch ports that learned a MAC, the port the normalizer
placed it on, the cables at either end, the IPAM record, and whether the
topology and routed maps draw it. The MCP `find` tool (ADR-0004) calls it,
and a search box in the UI can too.

Every result is built from named columns, never whole rows, so a column
added later can't leak into an answer. The function only reads.
"""

from __future__ import annotations

import functools
import ipaddress
import re
import sqlite3
from datetime import datetime, timezone

from . import db
from .device_view import as_shown, device_gone
from .normalize import (ENDPOINT_TTL, Aliases, canon_mac, canonical_name,
                        moved_placements, real_mac, residue_ports)

# Each list in a result stops at this many entries; `truncated` says so.
FIND_LIMIT = 50

# Why a MAC-table entry is no sighting, beside residue_ports' reasons: its
# switch is down or stale, by the rule the routed view follows (#280)
SWITCH_GONE = "switch_gone"

# The MAC spellings people paste: colons or hyphens between six octets
# (02:00:5e:10:00:01, 02-00-5E-10-00-01), with leading zeros dropped as
# macOS `arp -a` prints them (2:0:5e:10:0:1), Cisco dotted (0200.5e10.0001),
# HP hyphenated (02005e-100001, 0200-5e10-0001), or 12 bare hex digits.
# Six colon groups can't be an IPv6 address: that takes eight, or a "::",
# and an empty group never matches here.
_OCTETS_RE = re.compile(r"^[0-9a-f]{1,2}([:-])(?:[0-9a-f]{1,2}\1){4}[0-9a-f]{1,2}$", re.I)
_MAC_RE = re.compile(
    r"^(?:[0-9a-f]{4}\.[0-9a-f]{4}\.[0-9a-f]{4}"
    r"|[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}"
    r"|[0-9a-f]{6}-[0-9a-f]{6}"
    r"|[0-9a-f]{12})$", re.I)


def classify(query: str) -> tuple[str, str]:
    """(kind, normalized query): "mac" with the colon form, "ip" with the
    compressed address, or "name" with the canonical name."""
    q = (query or "").strip()
    if _OCTETS_RE.match(q):
        return "mac", ":".join(o.zfill(2) for o in re.split("[:-]", q.lower()))
    if _MAC_RE.match(q):
        return "mac", _colons(canon_mac(q))
    try:
        return "ip", str(ipaddress.ip_address(q.split("/", 1)[0].split("%", 1)[0]))
    except ValueError:
        return "name", canonical_name(q)


def _same_ip(stored: str | None, want: str) -> bool:
    if not stored:
        return False
    try:
        return str(ipaddress.ip_address(
            stored.split("/", 1)[0].split("%", 1)[0])) == want
    except ValueError:
        return False


def split_mgmt(stored: str | None) -> tuple[str | None, str | None]:
    """A device's stored management address as (mgmt_ip, mgmt_host) for
    the MCP answers (#172). A firewall collector configured by hostname
    stores the API URL's host there, and the pages show it as is; an
    answer's `mgmt_ip` must be an address, so a name moves to `mgmt_host`.
    DNS is never asked: the name is the configured one, not a lookup. An
    address comes back bare, without a `/prefix` or an IPv6 `%zone`."""
    if not stored:
        return None, None
    try:
        return str(ipaddress.ip_address(
            stored.split("/", 1)[0].split("%", 1)[0])), None
    except ValueError:
        return None, stored


def iso_utc(ts: float | None) -> str | None:
    """Epoch seconds as UTC ISO 8601, or None. Also None for a value that can't
    be such a time, such as a plugin's milliseconds (#730)."""
    try:
        if ts is None or ts < 0:
            return None
        return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _colons(m: str) -> str:
    return ":".join(m[i:i + 2] for i in range(0, 12, 2))


# MAC columns compared in canonical hex, whatever spelling a source stored
_HEX = "replace(replace(replace(lower({}), ':', ''), '-', ''), '.', '')"


def _capped(rows: list[dict], out: dict) -> list[dict]:
    if len(rows) > FIND_LIMIT:
        out["truncated"] = True
    return rows[:FIND_LIMIT]


def _age_days(seen_at: str | None) -> int | None:
    """Whole days since a MAC-table entry was last seen, None if unknown."""
    try:
        at = datetime.fromisoformat(seen_at)
    except (TypeError, ValueError):
        return None
    return max(0, (datetime.now(timezone.utc) - at).days)


def find(conn: sqlite3.Connection, settings, query: str) -> dict:
    """Look `query` up across the model. Returns a dict with `query`,
    `kind` (mac, ip, or name), `found`, and lists: `devices` (devices the
    query names or whose interface it matches), `endpoints` (where the
    normalizer placed each matching MAC, one entry per address it holds,
    and `stale` when its source has collected since without seeing it
    again or its switch now learns it only elsewhere),
    `mac_table` (every switch port that learned one, with the device at
    the far end when the port carries a cable, which makes it a transit
    port rather than the host's own, and `residue` naming why an entry on
    a down or mirror port, or from a switch that is down or stale, is no
    sighting),
    `links` (cables at a matched device), `ipam` (IPAM records), `maps`
    (the labels each map draws for it), and `notes` (why something isn't
    drawn, where the model says, and what rests on IPAM alone). Each device
    and endpoint carries `addresses`: every address a source reports for
    its MACs (`addresses.Book`, #579), on a MAC's first endpoint entry only.

    A name finds each MAC that has it as its hostname or DHCP hostname, or
    whose address has it in IPAM. A device's name as DHCP hostname counts only
    for the device's own MACs. A name or an address that no source has
    observed leads to the MAC in its IPAM record, if a source sees that MAC
    (#257). A note says so wherever only IPAM makes the link, and IPAM's name
    doesn't join a MAC to a host that a source or IPAM knows by another MAC,
    unless no source names the MAC: the maps then draw it under that name.

    An internet provider or a VPN tunnel on the topology is found by its name
    too, with only `maps` and a note that says what it is."""
    kind, q = classify(query)
    out: dict = {"query": query, "kind": kind, "found": False, "devices": [],
                 "endpoints": [], "mac_table": [], "links": [], "ipam": [],
                 "maps": {"topology": [], "routed": []}, "notes": [],
                 "truncated": False}
    if not q:
        return out
    aliases = Aliases(conn)
    host_of = functools.cache(aliases.host)
    devices = {r["name"]: r for r in as_shown(conn, conn.execute(
        "SELECT name, role, status, mgmt_ip, parent, vendor, model, last_seen "
        "FROM devices"))}

    unmanaged = {n for n, d in devices.items() if d["role"] == "unmanaged-switch"}
    # the names that are a device's, as host_of spells them
    taken = devices.keys() | {n.lower() for n in unmanaged}

    dev_hits: dict[str, dict] = {}

    def hit_device(name: str, matched: str, interface: str | None = None) -> None:
        d = devices.get(name)
        if d is None or name in dev_hits:
            return
        mgmt_ip, mgmt_host = split_mgmt(d["mgmt_ip"])
        dev_hits[name] = {
            "name": name, "role": d["role"], "status": d["status"],
            "mgmt_ip": mgmt_ip, "mgmt_host": mgmt_host, "parent": d["parent"],
            "vendor": d["vendor"], "model": d["model"],
            "last_seen": iso_utc(d["last_seen"]),
            "matched": matched, "interface": interface}

    macs: set[str] = set()          # canonical hex of every MAC in play
    names: set[str] = set()         # canonical names of every host in play
    ips: set[str] = set()

    if kind == "mac":
        macs.add(canon_mac(q))
    elif kind == "ip":
        ips.add(q)
        for name, d in devices.items():
            if _same_ip(d["mgmt_ip"], q):
                hit_device(name, "management address")
    else:
        target = aliases.target(query)
        # an alias entered with its domain is that host alone, not another
        # one with the same short name (#257)
        with_domain = query.strip().rstrip(".").lower() != q
        # an unmanaged switch keeps the capitals of its name, or of its
        # port's (#280). As for the device page, the exact name comes first,
        # and one that differs in case only if nothing else has the name.
        exact = query.strip()
        if exact != q and exact in unmanaged:
            hit_device(exact, "name")
            names.add(exact)
            if not target and q not in devices:
                names.add(q)
            target = None
        elif not with_domain or aliases.as_written(query) in (None, q):
            names.add(q)
            hit_device(q, "name")
            if not target and not dev_hits:
                for want in (exact.lower(), q):
                    same = [n for n in unmanaged if n.lower() == want]
                    if len(same) == 1:
                        hit_device(same[0], "name")
                    if same:
                        break
        if target:
            # a host no source reports as a device has other names too (#241)
            hit_device(target, "alias")
            names.add(target)

    # interfaces: a device's own MAC or address names the device
    interfaces = conn.execute(
        "SELECT d.name AS dev, i.name AS iface, i.mac, i.ip, i.ip6 "
        "FROM interfaces i JOIN devices d ON d.id = i.device_id").fetchall()
    for r in interfaces:
        if kind == "mac" and r["mac"] and canon_mac(r["mac"]) in macs:
            hit_device(r["dev"], "interface MAC", r["iface"])
        elif kind == "ip" and (_same_ip(r["ip"], q) or _same_ip(r["ip6"], q)):
            hit_device(r["dev"], "interface address", r["iface"])
            if r["mac"]:
                macs.add(canon_mac(r["mac"]))

    # endpoints: where the normalizer placed a MAC, once per address it
    # holds (#208)
    every = _address_rows(conn)
    book = conn.execute(
        "SELECT ip, hostname, mac, subnet_cidr, state, description "
        "FROM ipam_addresses ORDER BY ip").fetchall()
    ports = {(r["dev"], canon_mac(r["mac"])) for r in interfaces if r["mac"]}
    # a device's own MACs: its ports', and those that hold its addresses,
    # such as a bond's, which no source lists as a port's. A device that is
    # down or stale keeps its last address, which another host can have now
    holder = {r["at"]: canon_mac(r["mac"]) for r in every if r["at"]}
    own = ports | {(dev, holder[ip]) for dev, ip in (
        *((name, _bare_ip(d["mgmt_ip"])) for name, d in devices.items()),
        *((r["dev"], _bare_ip(ip)) for r in interfaces for ip in (r["ip"], r["ip6"]) if ip),
    ) if ip in holder and dev in devices        # a poll can commit between the reads
        and not device_gone(devices[dev])}
    called: dict[str, set[str]] = {}        # host -> the MACs that sources call so
    shown: dict[str, set[str]] = {}         # host -> the MACs the maps draw as it
    for r in every:
        m, drawn = canon_mac(r["mac"]), host_of(r["drawn"])
        shown.setdefault(drawn, set()).add(m)
        for hn in map(host_of, r["names"]):
            # a cloned VM can have a device's DHCP hostname: that alone
            # doesn't make its MAC the device's
            if hn == drawn or hn not in taken or (hn, m) in own:
                called.setdefault(hn, set()).add(m)
    if kind == "name":
        # a hostname or a DHCP hostname, whichever the pages show
        found = set().union(*(called.get(n, ()) for n in names))
        # a MAC that no source names goes by the name IPAM lent it
        lent = set().union(*(shown.get(n, ()) for n in names)) - found
    else:
        found = {canon_mac(r["mac"]) for r in every if (
            _same_ip(r["ip"], q) if kind == "ip" else canon_mac(r["mac"]) in macs)}
        lent = set()
    # what only IPAM ties to the query: a MAC, with the addresses whose
    # records tie it; and the addresses where IPAM's name is another host's
    linked: dict[str, set[str]] = {m: set() for m in lent}
    disputed: dict[str, str] = {}
    documented: dict[str, set[str]] = {}    # host -> the MACs IPAM records for it
    for r in book:
        if r["hostname"] and (m := real_mac(r["mac"])):
            documented.setdefault(host_of(r["hostname"]), set()).add(m)
    unobserved = not (found or dev_hits)
    if kind == "name" or unobserved:
        seen = lent
        if unobserved:
            seen = {canon_mac(r["mac"]) for r in every} | {m for _, m in ports}
            seen |= {r[0] for r in conn.execute(
                f"SELECT DISTINCT {_HEX.format('mac')} FROM fdb")}
        for r in book:
            hn = host_of(r["hostname"])
            if not (hn in names if kind == "name" else _same_ip(r["ip"], q)):
                continue
            ip = _bare_ip(r["ip"]) or r["ip"]
            # the MAC that holds the address, unless the name is a device's
            # or another MAC's, as a source or IPAM has it: an outdated
            # record must not make two hosts one (#242)
            m = holder.get(ip)
            if m and m not in found:
                if m in lent or not (hn in taken or hn in called
                                     or m not in documented.get(hn, {m})):
                    linked.setdefault(m, set()).add(ip)
                elif unobserved:
                    disputed[ip] = m
            # the MAC in the record: no router resolves an address on an
            # isolated VLAN, but a switch learns the MAC there (#257)
            m = real_mac(r["mac"])
            if m in seen:
                linked.setdefault(m, set()).add(ip)
        if unobserved:
            for r in interfaces:
                if canon_mac(r["mac"]) in linked:
                    hit_device(r["dev"], "interface MAC, from IPAM", r["iface"])
    # a host found by name brings every address its MAC holds, whatever name
    # a source gave the address; an address brings its own row
    macs |= found | linked.keys()
    ep_rows = [r for r in every if canon_mac(r["mac"]) in macs
               and (kind != "ip" or unobserved or _same_ip(r["ip"], q))]
    for r in ep_rows:
        if r["ip"]:
            ips.add(r["ip"].split("/", 1)[0])
        # the name that the maps draw brings its cables and IPAM records. A
        # DHCP hostname or IPAM's name for the address doesn't: another host
        # can have it too (#257)
        if r["drawn"]:
            names.add(host_of(r["drawn"]))
    # a placement may be outdated once its source has collected since
    # without seeing the MAC again: the row stays until ENDPOINT_TTL,
    # whatever the switches learn meanwhile.
    stale_of = stale_judge(conn, settings)
    out["endpoints"] = _capped([
        {"mac": r["mac"], "ip": r["ip"], "hostname": r["hostname"],
         "device": r["device"], "interface": r["interface"], "vlan": r["vlan"],
         "source": r["source"], "last_seen": iso_utc(r["last_seen"]),
         "stale": (None if r["device"] is None
                   else stale_of(r["source"], r["last_seen"]))}
        for r in ep_rows], out)

    # a device found by name brings its own MACs, so the MAC table can say
    # which switch port its NICs are on
    macs |= {m for dev, m in ports if dev in dev_hits}
    names.update(dev_hits)

    # IPAM: by address, MAC, or name
    at = {_bare_ip(i) for i in ips | {q}} - {None}
    ipam_rows = [r for r in book if _bare_ip(r["ip"]) in at
                 or (r["mac"] and canon_mac(r["mac"]) in macs)
                 or (r["hostname"] and host_of(r["hostname"]) in names)]
    out["ipam"] = _capped([
        {"ip": r["ip"], "hostname": r["hostname"], "mac": r["mac"],
         "subnet": r["subnet_cidr"], "state": r["state"],
         "description": r["description"]} for r in ipam_rows], out)

    # cables: every link end at a matched device, seen from that device
    link_rows = conn.execute(
        "SELECT a_device, a_interface, b_device, b_interface, source FROM links "
        "ORDER BY a_device, a_interface").fetchall()
    links = []
    for r in link_rows:
        for dev, iface, peer, piface in (
                (r["a_device"], r["a_interface"], r["b_device"], r["b_interface"]),
                (r["b_device"], r["b_interface"], r["a_device"], r["a_interface"])):
            if dev in names or aliases.target(dev) in names:
                links.append({"device": dev, "interface": iface, "peer": peer,
                              "peer_interface": piface, "source": r["source"]})
    out["links"] = _capped(links, out)

    # the MAC table: every port that learned one of the MACs. A port that
    # carries a cable to another device is transit, and says where it leads.
    toward: dict[tuple[str, str], str] = {}
    for r in link_rows:
        toward.setdefault((r["a_device"], r["a_interface"]), r["b_device"])
        toward.setdefault((r["b_device"], r["b_interface"]), r["a_device"])
    # entries on a down or mirror port, which the normalizer ignores, and
    # those of a switch that is down or stale, which the routed view ignores
    # too: each row says so rather than reading as a live sighting
    residue = residue_ports(conn)
    gone = {name for name, d in devices.items() if device_gone(d)}
    fdb = []
    if macs:
        marks = ",".join("?" * len(macs))
        for r in conn.execute(
                f"SELECT device, interface, mac, vlan, source, seen_at, aged FROM fdb "
                f"WHERE {_HEX.format('mac')} IN ({marks}) "
                "ORDER BY device, interface, vlan", sorted(macs)):
            far = toward.get((r["device"], r["interface"]))
            fdb.append({"device": r["device"], "interface": r["interface"],
                        "mac": r["mac"], "vlan": r["vlan"] or None,
                        "source": r["source"],
                        "last_seen": r["seen_at"],
                        "age_days": _age_days(r["seen_at"]),
                        "aged": bool(r["aged"]),
                        # the subject's own cable is its port, not transit
                        "toward": (None if far in names
                                   or (far, canon_mac(r["mac"])) in own else far),
                        "residue": residue.get(
                            (r["device"], r["interface"]),
                            None if r["device"] in devices.keys() - gone else SWITCH_GONE)})
    # the switch a MAC is placed on now learns it only on other ports: the
    # placement is outdated even when another source (ARP, DHCP) keeps its
    # last_seen fresh. The normalizer withdraws such a placement by the same
    # rule (#164), so this marks only one written since the last pass.
    moved = moved_placements(conn, macs=macs, residue=set(residue))
    # placed by a MAC table that's left over from before, with every address
    # the MAC holds
    leftover = {r["mac"] for r in every if r["source"] == "fdb" and r["device"] in gone}
    for e in out["endpoints"]:
        if (e["mac"], e["device"], e["interface"]) in moved:
            e["stale"] = True
        elif e["stale"] is False and e["mac"] in leftover:
            e["stale"] = None
    out["mac_table"] = _capped(fdb, out)
    out["devices"] = _capped(sorted(dev_hits.values(), key=lambda d: d["name"]), out)
    # every address that a source reports for each MAC (#579): listed, never
    # judged, so nothing above reads them. A MAC's list rides its first
    # endpoint entry only, and each list stops at FIND_LIMIT
    if out["devices"] or out["endpoints"]:
        from .addresses import Book
        book = Book(conn)
        listed: set[str] = set()
        for e in out["endpoints"]:
            m = canon_mac(e["mac"])
            e["addresses"] = [] if m in listed else _shown_addresses(
                book.for_mac(e["mac"], e["ip"], e["source"]), out)
            listed.add(m)
        for d in out["devices"]:
            d["addresses"] = _shown_addresses(book.for_device(d["name"], d["mgmt_ip"]), out)

    from . import routed
    from .web import build_topology_graph

    # names only: neither map's 24 h peak changes what it draws (#208)
    nodes = build_topology_graph(
        conn, settings, peaks=False, neighbors_too=False)["nodes"]
    outside = _outside(nodes, query)
    out["found"] = bool(outside) or any(
        out[k] for k in ("devices", "endpoints", "mac_table", "links", "ipam"))
    if not out["found"]:
        return out
    labels = {n.lower() for n in names | ips}
    labels |= {r["drawn"].lower() for r in ep_rows if r["drawn"]}
    labels |= {r["hostname"].lower() for r in ipam_rows
               if r["hostname"] and host_of(r["hostname"]) in names}
    # the maps may draw a host under IPAM's name for it, or as a source
    # spells that name: one that only IPAM records (#241), and a MAC with no
    # name of its own there. IPAM's name for any other host can be outdated,
    # and so can the MAC's other records when the query is an address.
    unseen = not (dev_hits or ep_rows or fdb)
    named = {m for _, m in ports} | {canon_mac(r["mac"]) for r in every if r["drawn"]}
    documented_as = [r["hostname"] for r in ipam_rows if r["hostname"] and (
        unseen or (real_mac(r["mac"]) in macs - named
                   and (kind != "ip" or _same_ip(r["ip"], q))))]
    hosts = {host_of(n) for n in documented_as}
    ipam_labels = {n.lower() for n in (*hosts, *documented_as)}
    ipam_labels |= {r["drawn"].lower() for r in every
                    if r["drawn"] and host_of(r["drawn"]) in hosts}
    ipam_labels -= labels
    graph = routed.build_routed_graph(conn, settings, peaks=False)
    out["maps"] = _drawn(nodes, routed.drawn_names(graph), labels | ipam_labels)
    out["notes"] = _notes(out)

    # what rests on IPAM alone (#257)
    basis = []
    if linked and kind == "name":
        basis.append(f"The link between this name and {_listed(linked)} comes from IPAM, "
                     "which can be outdated.")
    elif linked:
        basis.append(f"The link between this address and {', '.join(map(_colons, linked))} "
                     "comes from IPAM, which can be outdated. No source has observed the "
                     "address itself: the rest of the answer is about the MAC address.")
        known = names | {host_of(n) for r in ep_rows for n in r["names"]}
        basis += [f"IPAM's name for the address, {r['hostname']}, isn't one that a source "
                  "gives the MAC address, so the record may be outdated."
                  for r in ipam_rows if r["hostname"] and _same_ip(r["ip"], q)
                  and known and host_of(r["hostname"]) not in known]
    namesakes: dict[str, dict[str, set[str]]] = {}      # device -> MACs with its name
    for m, drawn in sorted({(canon_mac(r["mac"]), r["drawn"]) for r in ep_rows if r["drawn"]}):
        hn = host_of(drawn)
        if (hn, m) in own:
            continue
        if m in called.get(hn, ()):
            # a source gives it a device's name: another port of the device,
            # or a clone. An alias is the operator's word instead.
            if hn in taken and canonical_name(drawn) == hn:
                namesakes.setdefault(hn, {})[m] = set()
        # the pages show IPAM's name for it, which can be outdated; or it is
        # a second port of the same host, which looks no different
        elif m not in lent and (hn in taken or (
                called.get(hn, set()) | shown[hn] | documented.get(hn, set())) - {m}):
            basis.append(f"Only IPAM links {_colons(m)} to the name {hn}, and a device or "
                         "another MAC address has that name too. The cables, IPAM records, "
                         f"and map labels of {hn} in this answer can be that other host's.")
    for hn, named_so in sorted(namesakes.items()):
        basis.append(f"Only the hostname links {_listed(named_so)} to the device {hn}: it can "
                     "be another port of the device, or another host with the same name, such "
                     "as a cloned VM. If it's another host, the cables, IPAM records, and map "
                     f"labels of {hn} in this answer aren't its own.")
    if not unseen and (drawn := sorted({
            canonical_name(n) for v in out["maps"].values() for n in v
            if n.lower() in ipam_labels})):
        basis.append(f"The maps draw {', '.join(drawn)}: only IPAM gives the MAC address "
                     "that name, and IPAM can be outdated.")
    out["notes"] = basis + out["notes"] + [
        f"IPAM gives this name to {ip}, but {_colons(m)} holds that address, and IPAM "
        "has another MAC address for the name. The answer leaves "
        f"{_colons(m)} out, because the record may be outdated."
        for ip, m in sorted(d for d in disputed.items() if d[1] not in macs)[:_LISTED]]
    on_routed = _routed_outside(graph)
    for name, what in outside:
        for view, drawn in (("topology", True), ("routed", (name, what) in on_routed)):
            if drawn and name not in out["maps"][view]:
                out["maps"][view].append(name)
        out["notes"].append(
            f"The topology map draws {what} named {name}, which is no device or "
            "host. Call links for its connections and status.")
    return out


def _shown_addresses(items: list[dict], out: dict) -> list[dict]:
    """An `addresses.listed` list as the answer gives it: each address's
    newest sighting as UTC text, at most FIND_LIMIT of them."""
    return [{**a, "last_seen": iso_utc(a["last_seen"])} for a in _capped(items, out)]


def _bare_ip(stored: str | None) -> str | None:
    """A stored address in its compressed form, without a `/prefix` or an
    IPv6 `%zone`; None when it doesn't parse."""
    try:
        return str(ipaddress.ip_address(
            (stored or "").split("/", 1)[0].split("%", 1)[0]))
    except ValueError:
        return None


def _address_rows(conn: sqlite3.Connection) -> list[dict]:
    """Every endpoint row, and one more row for each further address its
    MAC was sighted at (#208). The endpoints table keeps one address per
    MAC, whichever source wrote last, while address_sightings keeps every
    address each source saw the MAC at (#198): a host with two addresses,
    or a Wi-Fi bridge with its own lease. An extra address is listed only
    where the MAC holds it as drift judges (attention.address_holders): a
    bridge's MAC that ARP shows at the addresses behind it doesn't take
    them from their leases, and a previous holder's sighting doesn't
    outlast the new one. An extra row carries the MAC's placement from its
    endpoint row, and the sighting's own source and last_seen, so `stale`
    judges whether that address was seen again: the newest of its
    sightings, then the stronger kind (db.SIGHTING_KINDS). Its hostname is
    the one recorded for that address (#242): the DHCP hostname drift reads
    (address_holders), then IPAM's, then the endpoint row's. The endpoint
    row keeps its own hostname, unless that is the name recorded for
    another of the MAC's addresses: a source that gives no name moves the
    row to an address and leaves the last one's name on it.
    `drawn` is the endpoint row's name, which the maps draw, and `lent` says
    that IPAM lent it because no source names the MAC (#215). `names` holds
    what sources call the MAC: that name, unless lent, and the DHCP hostnames
    of the row's address. `at` is the address, if the MAC holds it: an
    address's DHCP hostnames count only then, on the endpoint row too (#257).
    A MAC sighted but never written to endpoints gets rows with no
    placement. Rows come in MAC order, each MAC's endpoint row first."""
    from .attention import address_holders

    bare: dict[str | None, str | None] = {}

    def bare_ip(stored: str | None) -> str | None:
        if stored not in bare:
            bare[stored] = _bare_ip(stored)
        return bare[stored]

    macs: dict[str, str] = {}

    def cmac(stored: str) -> str:
        if stored not in macs:
            macs[stored] = canon_mac(stored)
        return macs[stored]

    # the MCP server never migrates: a file from before 0.29.0 has no mark
    lent = "hostname_lent" if db.endpoints_have_lent_mark(conn) else "0"
    cols = ("mac, ip, hostname, device, interface, vlan, source, last_seen, "
            f"{lent} AS lent")
    rows = [{**dict(r), "names": [r["hostname"]] if r["hostname"] and not r["lent"] else [],
             "drawn": r["hostname"], "at": None}
            for r in conn.execute(f"SELECT {cols} FROM endpoints")]
    eps: dict[str, dict] = {}
    for r in rows:
        eps.setdefault(cmac(r["mac"]), r)
    rank = {k: i for i, k in enumerate(db.SIGHTING_KINDS)}
    best: dict[tuple[str, str], sqlite3.Row] = {}
    dhcp: dict[tuple[str, str | None], set[str]] = {}    # every DHCP name of an address
    for s in conn.execute(
            "SELECT mac, ip, kind, source, last_seen, hostname FROM address_sightings"):
        m = cmac(s["mac"])
        e = eps.get(m)
        if s["hostname"]:
            dhcp.setdefault((m, bare_ip(s["ip"])), set()).add(s["hostname"])
        if e is not None and s["ip"] == e["ip"]:
            continue          # most sightings: the endpoint row's own address
        ip = bare_ip(s["ip"])
        if not m or ip is None or (e is not None and bare_ip(e["ip"]) == ip):
            continue
        b = best.get((m, ip))
        if b is None or ((s["last_seen"], -rank.get(s["kind"], len(rank)))
                         > (b["last_seen"], -rank.get(b["kind"], len(rank)))):
            best[(m, ip)] = s
    # ip -> (holder, its DHCP name)
    held = {bare_ip(ip): (cmac(h["mac"]), h["reported_hostname"])
            for ip, h in address_holders(conn).items()}
    ipam = {bare_ip(r["ip"]): r["hostname"] for r in conn.execute(
        "SELECT ip, hostname FROM ipam_addresses WHERE hostname IS NOT NULL")}

    def holds(m: str, ip: str | None) -> bool:
        return ip is not None and held.get(ip, (None,))[0] == m

    # .get here and below: a poll can commit between these reads
    best = {k: s for k, s in best.items() if holds(*k)}
    keyed = [((cmac(r["mac"]), 0, (0, 0)), r) for r in rows]
    others: dict[str, set[str]] = {}    # MAC -> the names of its further addresses
    for (m, ip), s in best.items():
        e = eps.get(m) or {}
        a = ipaddress.ip_address(ip)
        name = held[ip][1] or ipam.get(ip)
        others.setdefault(m, set()).add(canonical_name(name or ""))
        keyed.append(((m, 1, (a.version, int(a))), {
            "mac": e.get("mac") or s["mac"], "ip": s["ip"],
            "hostname": name or e.get("hostname"),
            "names": [n for n in (None if e.get("lent") else e.get("drawn"),
                                  *sorted(dhcp.get((m, ip), ()))) if n],
            "drawn": e.get("drawn"), "lent": e.get("lent"), "at": ip,
            "device": e.get("device"), "interface": e.get("interface"),
            "vlan": e.get("vlan"), "source": s["source"],
            "last_seen": s["last_seen"]}))
    for e in rows:
        m, ip = cmac(e["mac"]), bare_ip(e["ip"])
        if not holds(m, ip):
            continue
        e["names"] += sorted(dhcp.get((m, ip), ()))
        e["at"] = ip
        name = held[ip][1] or ipam.get(ip)
        if name and e["hostname"] and canonical_name(e["hostname"]) in (
                others.get(m, set()) - {canonical_name(name)}):
            e["hostname"] = name
    return [r for _, r in sorted(keyed, key=lambda kr: kr[0])]


def stale_judge(conn: sqlite3.Connection, settings):
    """`stale(source, last_seen)` for an endpoint row: True when the row's
    source has finished a successful collection (#183) that began after
    `last_seen`, so it looked and did not see the MAC again; False when it
    has not. A placement the normalizer made from the MAC tables (source
    `fdb`) is judged against every collector that feeds them: the normalizer
    stamps it while any switch still reports the MAC, and dates it to the
    last sighting once none does (#569).

    None when that can't be judged: a source it rests on is itself stale
    (failing), so its silence, or its leftover MAC-table rows, say nothing.
    A source with no recorded start (a database from before #183), or MAC
    table rows from no configured source, fall back to the start of the
    last complete poll (db.last_poll_started), None until one has run.
    When a partial or failed poll followed it, that start is carried
    forward and may be days old: a row older than it is still stale, but
    a newer one may have gone missing since, so it is None, not False."""
    from .attention import source_freshness

    fresh = source_freshness(conn, settings)
    poll_started = db.last_poll_started(conn)
    poll_current = db.last_poll_was_complete(conn)
    fdb_feeders = [fresh[r["source"]] for r in conn.execute(
        "SELECT DISTINCT source FROM fdb") if r["source"] in fresh]

    def stale(source: str | None, last_seen: float | None) -> bool | None:
        if source == "fdb":
            judges = fdb_feeders
        else:
            judges = [fresh[source]] if source in fresh else []
        if any(f.stale for f in judges):
            return None
        starts = [f.started for f in judges if f.started is not None]
        # each one has looked since: the oldest of their starts
        if judges and len(starts) == len(judges):
            return (last_seen or 0) < min(starts)
        if poll_started is None:
            return None
        if (last_seen or 0) < poll_started:
            return True
        return False if poll_current else None

    return stale


def _drawn(nodes: list[dict], boxes: set[str], labels: set[str]) -> dict:
    """The labels each map draws for the subject: its topology node names
    and its routed-view boxes, chips, guests, or clients. An internet
    provider or a tunnel that shares a host's name isn't the host."""
    topo = {n["name"] for n in nodes if n["role"] not in ("cloud", "tunnel")}
    return {"topology": sorted(n for n in topo if n.lower() in labels),
            "routed": sorted(n for n in boxes if n.lower() in labels)}


_PROVIDER = "an internet provider"
_TUNNEL = "a VPN tunnel ({})"


def _outside(nodes: list[dict], query: str) -> list[tuple[str, str]]:
    """The topology's internet providers and VPN tunnels that the query
    names (#246), each as (the map's label, what it is). `links` returns
    these names, a tunnel's followed by its type in parentheses when two
    ends share it, so both forms match."""
    asked = query.strip().lower()
    hits: dict[tuple[str, str], None] = {}
    for n in nodes:
        if n["role"] == "cloud":
            hit, forms = (n["name"], _PROVIDER), [n["name"]]
        elif n["role"] == "tunnel":
            hit = (n["label"], _TUNNEL.format(n["sub"]))
            forms = [n["label"], f"{n['label']} ({n['sub']})"]
        else:
            continue
        if asked in (f.strip().lower() for f in forms):
            hits[hit] = None
    return list(hits)


def _routed_outside(graph: dict) -> set[tuple[str, str]]:
    """What the routed view draws beyond its routers, in `_outside`'s form:
    the tunnels, and a cloud per router with a default route, which the page
    names after the provider in the same place, or the first."""
    routers = {rt["name"] for rt in graph["routers"]}
    if not routers:
        return set()
    wan = graph["wan_names"]
    return ({(t["name"], _TUNNEL.format(t["label"])) for t in graph["tunnels"]}
            | {(n, _PROVIDER) for i, d in enumerate(graph["defaults"])
               if d["device"] in routers for n in wan[i:i + 1] or wan[:1]})


_LISTED = 5      # MAC addresses that a note names before it counts the rest


def _listed(macs: dict[str, set[str]]) -> str:
    """MACs for a note, each with the addresses that tie it to the query."""
    each = [_colons(m) + (f" ({', '.join(sorted(ips)[:_LISTED])})" if ips else "")
            for m, ips in sorted(macs.items())]
    more = len(each) - _LISTED
    return ", ".join(each[:_LISTED]) + (f", and {more} more" if more > 0 else "")


def _notes(out: dict) -> list[str]:
    """Why the maps leave something out, where the model says. Each note
    restates a placement rule; none guesses."""
    from .attention import DEVICE_STALE_S

    notes = []
    drawn = out["maps"]["topology"] or out["maps"]["routed"]
    live = [f for f in out["mac_table"] if not f["residue"]]
    if out["ipam"] and not (out["devices"] or out["endpoints"] or out["mac_table"]):
        if drawn:
            what = {"ip": "address", "mac": "MAC address", "name": "name"}[out["kind"]]
            hosts = sorted({canonical_name(n) for n in (*out["maps"]["topology"],
                                                        *out["maps"]["routed"])})
            notes.append(f"Only IPAM records this {what}: no source has observed it "
                         f"on the network. The maps draw {', '.join(hosts)}, the "
                         "host that IPAM names for it.")
        else:
            notes.append("Only IPAM records it. IPAM names and fills in hosts but "
                         "never places one: no source has observed it on the network.")
    if any(e["stale"] for e in out["endpoints"]):
        notes.append("Endpoints with stale set may be placed where the MAC "
                     "no longer is: the last poll didn't see them again, or the "
                     "switch now learns the MAC only on other ports. patchbay "
                     f"keeps a placement up to {ENDPOINT_TTL // 86400} days after "
                     "its last_seen. The mac_table rows without residue show "
                     "where switches learn the MAC now.")
    aged = [f for f in out["mac_table"] if f["aged"]]
    if aged:
        notes.append("MAC-table rows with aged set are entries that the source "
                     "kept after the switch stopped reporting them: "
                     + ", ".join(sorted({
                         f"{f['device']} {f['interface']}"
                         + (f" (last seen {f['age_days']} days ago)"
                            if f["age_days"] is not None else "")
                         for f in aged}))
                     + ". They don't place the MAC in a VLAN on the routed view.")
    if len(live) < len(out["mac_table"]):
        notes.append("MAC-table rows with residue set are no sighting. "
                     "port_down: the port is down, so "
                     "the entry is left over from before and ages out on the "
                     "switch. mirror_port: the port is a mirror (SPAN) "
                     "destination, which carries copies of other ports' traffic. "
                     "switch_gone: the switch is down, or no source has refreshed "
                     f"it for {DEVICE_STALE_S // 3600} hours, so the entry is left "
                     "over from before.")
    if not drawn and live and not any(
            e["hostname"] or e["ip"] for e in out["endpoints"]) and not (
            out["devices"] or out["ipam"]):
        notes.append("A switch learned the MAC, but no source gives it a "
                     "hostname or address, so the maps count it without "
                     "drawing it (often a bond member or kernel port of a "
                     "host already on the map).")
    # a switch that is gone may still have the MAC on a port of its own
    if live and all(f["toward"] for f in out["mac_table"]
                    if f["residue"] in (None, SWITCH_GONE)):
        behind = sorted({f["toward"] for f in live})
        notes.append("Every switch port that learned the MAC carries a cable "
                     f"to another device ({', '.join(behind)}), so it sits "
                     "behind that device rather than on a port of its own.")
    for d in out["devices"]:
        if d["parent"] and d["name"] not in out["maps"]["topology"]:
            notes.append(f"{d['name']} is a guest of {d['parent']}: the "
                         "topology counts guests on their hypervisor's node "
                         "instead of drawing them.")
    return notes
