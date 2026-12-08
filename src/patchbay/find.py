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

import ipaddress
import re
import sqlite3
from datetime import datetime, timezone

from . import db
from .device_view import as_shown
from .normalize import (ENDPOINT_TTL, Aliases, canon_mac, canonical_name,
                        moved_placements, residue_ports)

# Each list in a result stops at this many entries; `truncated` says so.
FIND_LIMIT = 50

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
        h = canon_mac(q)
        return "mac", ":".join(h[i:i + 2] for i in range(0, 12, 2))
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
    """Epoch seconds as UTC ISO 8601, or None."""
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


# MAC columns compared in canonical hex, whatever spelling a source stored
_HEX = "replace(replace(replace(lower({}), ':', ''), '-', ''), '.', '')"


def _capped(rows: list[dict], out: dict) -> list[dict]:
    if len(rows) > FIND_LIMIT:
        out["truncated"] = True
    return rows[:FIND_LIMIT]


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
    a down or mirror port is no sighting),
    `links` (cables at a matched device), `ipam` (IPAM records), `maps`
    (the labels each map draws for it), and `notes` (why something isn't
    drawn, where the model says). An internet provider or a VPN tunnel on
    the topology is found by its name too, with only `maps` and a note that
    says what it is."""
    kind, q = classify(query)
    out: dict = {"query": query, "kind": kind, "found": False, "devices": [],
                 "endpoints": [], "mac_table": [], "links": [], "ipam": [],
                 "maps": {"topology": [], "routed": []}, "notes": [],
                 "truncated": False}
    if not q:
        return out
    aliases = Aliases(conn)
    host_of = aliases.host
    devices = {r["name"]: r for r in as_shown(conn, conn.execute(
        "SELECT name, role, status, mgmt_ip, parent, vendor, model, last_seen "
        "FROM devices"))}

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
        with_domain = query.strip().rstrip(".").lower() != q
        # an alias entered with its domain is that host alone, not another
        # one with the same short name (#257)
        if target == q or not (with_domain and aliases.as_written(query)):
            names.add(q)
            hit_device(q, "name")
        if target:
            # a host no source reports as a device has other names too (#241)
            hit_device(target, "alias")
            names.add(target)

    # interfaces: a device's own MAC or address names the device
    for r in conn.execute(
            "SELECT d.name AS dev, i.name AS iface, i.mac, i.ip, i.ip6 "
            "FROM interfaces i JOIN devices d ON d.id = i.device_id"):
        if kind == "mac" and r["mac"] and canon_mac(r["mac"]) in macs:
            hit_device(r["dev"], "interface MAC", r["iface"])
        elif kind == "ip" and (_same_ip(r["ip"], q) or _same_ip(r["ip6"], q)):
            hit_device(r["dev"], "interface address", r["iface"])
            if r["mac"]:
                macs.add(canon_mac(r["mac"]))

    # endpoints: where the normalizer placed a MAC, once per address it
    # holds (#208)
    ep_rows = []
    every = _address_rows(conn)
    # IPAM's name for one of a MAC's addresses names the MAC too (#242),
    # unless it is a device's or another MAC's: an outdated record must not
    # make two hosts one
    if any(r["ipam_name"] for r in every):
        owners: dict[str, set[str]] = {}
        for r in every:
            for n in r["names"]:
                owners.setdefault(host_of(n), set()).add(canon_mac(r["mac"]))
        for r in every:
            hn = host_of(r["ipam_name"])
            if hn and hn not in devices and owners.get(hn, set()) <= {canon_mac(r["mac"])}:
                r["names"].append(r["ipam_name"])
    for r in every:
        if ((kind == "mac" and canon_mac(r["mac"]) in macs)
                or (kind == "ip" and _same_ip(r["ip"], q))
                or (kind == "name" and any(host_of(n) in names for n in r["names"]))):
            ep_rows.append(r)
    if kind == "name":
        # a host found by name brings every address its MAC holds, whatever
        # name a source gave the address
        hit = {canon_mac(r["mac"]) for r in ep_rows}
        ep_rows = [r for r in every if canon_mac(r["mac"]) in hit]
    for r in ep_rows:
        macs.add(canon_mac(r["mac"]))
        if r["ip"]:
            ips.add(r["ip"].split("/", 1)[0])
        names.update(host_of(n) for n in r["names"])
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
    for name in list(dev_hits):
        for r in conn.execute(
                "SELECT i.mac FROM interfaces i JOIN devices d ON d.id = i.device_id "
                "WHERE d.name = ? AND i.mac IS NOT NULL", (name,)):
            macs.add(canon_mac(r["mac"]))
    names.update(dev_hits)

    # IPAM: by address, MAC, or name
    ipam_rows = []
    for r in conn.execute(
            "SELECT ip, hostname, mac, subnet_cidr, state, description "
            "FROM ipam_addresses ORDER BY ip"):
        hn = host_of(r["hostname"])
        if ((r["ip"] and any(_same_ip(r["ip"], i) for i in ips | {q}))
                or (r["mac"] and canon_mac(r["mac"]) in macs)
                or (hn and hn in names)):
            ipam_rows.append(r)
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
    # entries on a down or mirror port: the normalizer ignores them, and
    # each row says so rather than reading as a live sighting
    residue = residue_ports(conn)
    fdb = []
    if macs:
        marks = ",".join("?" * len(macs))
        for r in conn.execute(
                f"SELECT device, interface, mac, vlan, source FROM fdb "
                f"WHERE {_HEX.format('mac')} IN ({marks}) "
                "ORDER BY device, interface, vlan", sorted(macs)):
            far = toward.get((r["device"], r["interface"]))
            fdb.append({"device": r["device"], "interface": r["interface"],
                        "mac": r["mac"], "vlan": r["vlan"] or None,
                        "source": r["source"],
                        # the subject's own cable is its port, not transit
                        "toward": (None if far in names else far),
                        "residue": residue.get((r["device"], r["interface"]))})
    # the switch a MAC is placed on now learns it only on other ports: the
    # placement is outdated even when another source (ARP, DHCP) keeps its
    # last_seen fresh. The normalizer withdraws such a placement by the same
    # rule (#164), so this marks only one written since the last pass.
    moved = moved_placements(conn, macs=macs, residue=set(residue))
    for e in out["endpoints"]:
        if (e["mac"], e["device"], e["interface"]) in moved:
            e["stale"] = True
    out["mac_table"] = _capped(fdb, out)
    out["devices"] = _capped(sorted(dev_hits.values(), key=lambda d: d["name"]), out)

    from . import routed
    from .web import build_topology_graph

    # names only: neither map's 24 h peak changes what it draws (#208)
    nodes = build_topology_graph(conn, settings, peaks=False)["nodes"]
    outside = _outside(nodes, query)
    out["found"] = bool(outside) or any(
        out[k] for k in ("devices", "endpoints", "mac_table", "links", "ipam"))
    if not out["found"]:
        return out
    labels = {n.lower() for n in names}
    labels |= {n.lower() for r in ep_rows for n in r["names"]}
    labels |= {r["hostname"].lower() for r in ipam_rows if r["hostname"]}
    labels |= {i.lower() for i in ips}
    if not (dev_hits or ep_rows or fdb):
        # only IPAM records it: the maps may still draw the host IPAM gives
        # it to (#241), under that name or as a source spells it
        hosts = {host_of(r["hostname"]) for r in ipam_rows if r["hostname"]}
        labels |= {h.lower() for h in hosts}
        labels |= {n.lower() for r in every for n in r["names"] if host_of(n) in hosts}
    graph = routed.build_routed_graph(conn, settings, peaks=False)
    out["maps"] = _drawn(nodes, routed.drawn_names(graph), labels)
    out["notes"] = _notes(out)
    on_routed = _routed_outside(graph)
    for name, what in outside:
        for view, drawn in (("topology", True), ("routed", (name, what) in on_routed)):
            if drawn and name not in out["maps"][view]:
                out["maps"][view].append(name)
        out["notes"].append(
            f"The topology map draws {what} named {name}, which is no device or "
            "host. Call links for its connections and status.")
    return out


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
    `names` holds the endpoint row's name, which the maps draw, and, for a
    MAC with several addresses, the DHCP hostnames of the row's address;
    `ipam_name` is IPAM's name for that address, for such a MAC only.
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

    cols = "mac, ip, hostname, device, interface, vlan, source, last_seen"
    rows = [{**dict(r), "names": [r["hostname"]] if r["hostname"] else [],
             "ipam_name": None}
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
    held: dict[str | None, tuple[str, str | None]] = {}    # ip -> (holder, its DHCP name)
    ipam: dict[str | None, str] = {}
    if best:
        held = {bare_ip(ip): (cmac(h["mac"]), h["reported_hostname"])
                for ip, h in address_holders(conn).items()}
        ipam = {bare_ip(r["ip"]): r["hostname"] for r in conn.execute(
            "SELECT ip, hostname FROM ipam_addresses WHERE hostname IS NOT NULL")}

    def recorded(m: str, ip: str | None) -> tuple[str | None, str | None]:
        """The DHCP hostname and IPAM's name for an address the MAC holds."""
        holder, reported = held.get(ip, (None, None)) if ip else (None, None)
        return (reported, ipam.get(ip)) if holder == m else (None, None)

    # .get here and below: a poll can commit between these reads
    best = {k: s for k, s in best.items() if held.get(k[1], (None,))[0] == k[0]}
    keyed = [((cmac(r["mac"]), 0, (0, 0)), r) for r in rows]
    others: dict[str, set[str]] = {}    # MAC -> the names of its further addresses
    for (m, ip), s in best.items():
        e = eps.get(m) or {}
        a = ipaddress.ip_address(ip)
        reported, documented = recorded(m, ip)
        name = reported or documented
        others.setdefault(m, set()).add(canonical_name(name or ""))
        keyed.append(((m, 1, (a.version, int(a))), {
            "mac": e.get("mac") or s["mac"], "ip": s["ip"],
            "hostname": name or e.get("hostname"),
            "names": [n for n in (e.get("hostname"), *sorted(dhcp.get((m, ip), ()))) if n],
            "ipam_name": documented,
            "device": e.get("device"), "interface": e.get("interface"),
            "vlan": e.get("vlan"), "source": s["source"],
            "last_seen": s["last_seen"]}))
    for m, theirs in others.items():
        e = eps.get(m)
        if e is None:
            continue
        ip = bare_ip(e["ip"])
        reported, e["ipam_name"] = recorded(m, ip)
        if reported:
            e["names"] += sorted(dhcp.get((m, ip), ()))
        name = reported or e["ipam_name"]
        if name and e["hostname"] and canonical_name(e["hostname"]) in (
                theirs - {canonical_name(name)}):
            e["hostname"] = name
    return [r for _, r in sorted(keyed, key=lambda kr: kr[0])]


def stale_judge(conn: sqlite3.Connection, settings):
    """`stale(source, last_seen)` for an endpoint row: True when the row's
    source has finished a successful collection (#183) that began after
    `last_seen`, so it looked and did not see the MAC again; False when it
    has not. A placement the normalizer made from the MAC tables (source
    `fdb`) is judged against every collector that feeds them, since the
    normalizer stamps it whenever any of their rows still lists the MAC.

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


def _notes(out: dict) -> list[str]:
    """Why the maps leave something out, where the model says. Each note
    restates a placement rule; none guesses."""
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
                     "its last_seen. mac_table lists where switches learn the MAC now.")
    if len(live) < len(out["mac_table"]):
        notes.append("MAC-table rows with residue set are no sighting, and the "
                     "normalizer ignores them. port_down: the port is down, so "
                     "the entry is left over from before and ages out on the "
                     "switch. mirror_port: the port is a mirror (SPAN) "
                     "destination, which carries copies of other ports' traffic.")
    if not drawn and live and not any(
            e["hostname"] or e["ip"] for e in out["endpoints"]) and not out["devices"]:
        notes.append("A switch learned the MAC, but no source gives it a "
                     "hostname or address, so the maps count it without "
                     "drawing it (often a bond member or kernel port of a "
                     "host already on the map).")
    if live and all(f["toward"] for f in live):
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
