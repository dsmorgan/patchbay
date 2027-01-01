"""What the /device page shows, built without a web framework.

The device page and the MCP `device` tool (ADR-0004) both read a device
through `device_page`, so the two can't disagree about which ports show,
what VLANs a port carries, or which endpoints sit on it. `port_vlan_views`
is also the /ports page's VLAN column. Nothing here writes: callers that
may migrate the database (`db.init`) do so before calling in.

The rows come back as the database returns them, for the template; the
MCP tool picks named fields out of them (ADR-0004 Decision 4).
"""

from __future__ import annotations

import contextlib
import functools
import ipaddress
import json
import sqlite3
from typing import Callable, Iterable

from .normalize import no_vlan_ports
from .ports import port_kind
from .source_kinds import port_group_source, port_group_sources
from .timefmt import local_time

# the roles the topology map draws as nodes
TOPO_ROLES = ("firewall", "router", "switch", "hypervisor", "ap", "unmanaged-switch")


def router_vms(conn: sqlite3.Connection) -> dict[str, tuple[str, str]]:
    """{router or firewall: (its VM, the VM's hypervisor)} for each that reports
    another name than its VM has, as a new VyOS install does (#773). Records merge
    by name, so both are stored, and this says for the maps that they are one box.
    The VM's own adapters must have MACs of that one router and of no other device
    with a role, and no other VM may match it. A router that a VM of its own name
    placed needs no match. VRRP's and CARP's MACs move between routers. A VM that is off
    isn't a router that is up: it can be the one that moved to hardware, MAC and all."""
    from .attention import is_down_status
    from .normalize import real_mac

    devs = {r["name"]: r for r in conn.execute(
        "SELECT name, role, parent, status FROM devices WHERE role IS NOT NULL")}
    hypervisors = {n for n, d in devs.items() if d["role"] == "hypervisor"}
    holders: dict[str, set[str]] = {}
    adapters: dict[str, set[str]] = {}
    for dev, port, raw in conn.execute(
            "SELECT d.name, i.name, i.mac FROM interfaces i JOIN devices d "
            "ON d.id = i.device_id WHERE i.mac IS NOT NULL AND d.role IS NOT NULL"):
        mac = real_mac(raw)
        if mac is None or mac.startswith("00005e"):
            continue
        holders.setdefault(mac, set()).add(dev)
        if devs[dev]["role"] == "vm" and is_vnic(port):
            adapters.setdefault(dev, set()).add(mac)
    shares = {vm: set().union(*(holders[m] for m in macs)) - {vm}
              for vm, macs in adapters.items()}
    out = {}
    for vm, others in shares.items():
        router, host = next(iter(others), None), devs[vm]["parent"]
        if (len(others) == 1 and sum(router in o for o in shares.values()) == 1
                and devs[router]["role"] in ("firewall", "router")
                and not devs[router]["parent"] and host in hypervisors
                and (is_down_status(devs[router]["status"])
                     or not is_down_status(devs[vm]["status"]))):
            out[router] = (vm, host)
    return out


def virtualized_links(conn: sqlite3.Connection,
                      name: str | None = None) -> list[dict]:
    """The map's non-cable edge from a VM it draws (a virtualized firewall,
    a router VM) to its hypervisor: both ends must be map nodes. Shaped
    like a `links` row with source "virtualized". With `name`, only the
    edges at that device, from either end; the topology map and the device
    page share this one rule (#172)."""
    q = ",".join("?" * len(TOPO_ROLES))
    sql = (f"SELECT c.name, c.parent FROM devices c JOIN devices p "
           f"ON p.name = c.parent WHERE c.role IN ({q}) AND p.role IN ({q})")
    args: list = [*TOPO_ROLES, *TOPO_ROLES]
    if name is not None:
        sql += " AND ? IN (c.name, c.parent)"
        args.append(name)
    rows = [(r["name"], r["parent"]) for r in conn.execute(sql, args)]
    rows += [(router, host) for router, (_, host) in router_vms(conn).items()
             if name in (None, router, host)]
    return [{"a_device": guest, "a_interface": "",
             "b_device": host, "b_interface": "",
             "source": "virtualized"}
            for guest, host in sorted(rows)]


def device_liveness(dev) -> dict:
    """{"stale", "live"} for a devices row. `stale`: no source has
    refreshed it for DEVICE_STALE_S, as the overview counts it, whatever
    its status. `live`: up and not stale, so its liveness readings (port
    rates, temperature) are current. Otherwise the stored values are the
    last good ones, from when it was last seen, and read as history."""
    from . import db
    from .attention import DEVICE_STALE_S

    stale = (dev["last_seen"] or 0) < db.now() - DEVICE_STALE_S
    return {"stale": stale, "live": dev["status"] == "up" and not stale}


def port_stale(port) -> bool:
    """Whether no source has reported an interfaces row for DEVICE_STALE_S,
    the window a device goes stale in (#485): a port its device stopped
    reporting, such as one LibreNMS listed under another name for a while,
    which stays until normalize drops it. Its status, speed, and rates are
    the last it had, not current."""
    return seen_stale(port["last_seen"])


def seen_stale(last_seen: float | None) -> bool:
    """port_stale for a port's last_seen alone, for a query that names the
    port's column apart from its device's."""
    from . import db
    from .attention import DEVICE_STALE_S

    return (last_seen or 0) < db.now() - DEVICE_STALE_S


def port_filtered(port, hide_down: bool, hide_unseen: bool) -> bool:
    """Whether the port list's filters (#500) leave `port` out: **Hide down**
    drops a port whose stored status isn't up, **Hide not seen** one no source
    has reported lately (`port_stale`). A port can match both; each toggle
    works alone."""
    if hide_down and port["oper_status"] != "up":
        return True
    return hide_unseen and port_stale(port)


def port_filter_chips(base: str, params: dict[str, str],
                      hide_down: bool, hide_unseen: bool,
                      offer: set[str] | None = None) -> list[dict]:
    """The two toggles as links (`label`, `on`, `href`): each flips its own
    query parameter (`hide_down`, `hide_unseen`) and keeps every other in
    `params` (`state`, `all`), so a link lands on the page it describes. With
    `offer`, a toggle is listed only if its key is in it or it is on, so a
    chip that can't change the list isn't there."""
    from urllib.parse import urlencode

    chips = []
    for key, label, on in (("hide_down", "Hide down", hide_down),
                           ("hide_unseen", "Hide not seen", hide_unseen)):
        if offer is not None and key not in offer and not on:
            continue
        q = dict(params)
        flags = {"hide_down": hide_down, "hide_unseen": hide_unseen}
        flags[key] = not on
        q.update({k: "1" for k, v in flags.items() if v})
        chips.append({"label": label, "on": on,
                      "href": base + ("?" + urlencode(q) if q else "")})
    return chips


def filter_page_ports(page: dict, hide_down: bool, hide_unseen: bool) -> dict:
    """`page` (from `device_page`) with the port filters applied to its
    three tables. `port_totals` keeps the unfiltered counts for the headings'
    "N of M"; everything else, endpoints and links included, stays whole, and
    `ports` as `spare_ports` reads it should be taken before this."""
    if not (hide_down or hide_unseen):
        return {**page, "port_filtered": False}
    out = {**page, "port_filtered": True,
           "port_totals": {k: len(page[k]) for k in ("ports", "vnic_ports", "kernel_ports")}}
    for k in ("ports", "vnic_ports", "kernel_ports"):
        out[k] = [p for p in page[k] if not port_filtered(p, hide_down, hide_unseen)]
    return out


def device_gone(dev) -> bool:
    """Whether a devices row is down or stale, as the rail counts it, so that
    its address or MAC table can be left over. A state between up and down (a
    UniFi switch that is provisioning), or none, doesn't say so."""
    from .attention import DOWN_STATES

    return device_liveness(dev)["stale"] or (dev["status"] or "").lower() in DOWN_STATES


def port_vouches(device_live: bool, oper_status: str | None, *, stale: bool) -> bool:
    """Whether a switch port can vouch now for what hangs off it: its
    switch is live, and the port reports up or nothing. A down switch's MAC
    table rows can keep arriving, and its ports keep their last status.

    A stale port (`port_stale`, #491) vouches for nothing: no source has
    reported it for 2 hours, so its status is its last, whether that was
    up or down. What hangs off it then reads as unknown, never as down:
    the caller can't tell a lost port from one its device renamed."""
    return device_live and not stale and (oper_status or "up").lower() == "up"


def fed_switches(conn: sqlite3.Connection) -> dict[str, bool]:
    """Each unmanaged switch with a known feeding port, and whether one of
    its feeding ports vouches for it now. A stale feeding port doesn't
    (port_vouches): with no other feed that does, `as_shown` shows the
    switch as unknown, not as up on the last word of a port nobody
    reports."""
    from .normalize import feeding_ports

    def vouches(dev: str, iface: str) -> bool:
        r = conn.execute(
            "SELECT d.status, d.last_seen, i.oper_status, i.id AS port_id, "
            "i.last_seen AS port_seen FROM devices d "
            "LEFT JOIN interfaces i ON i.device_id = d.id AND i.name = ? "
            "WHERE d.name = ?", (iface, dev)).fetchone()
        # no row is a port nobody listed, which says nothing either way
        return r is not None and port_vouches(
            device_liveness(r)["live"], r["oper_status"],
            stale=r["port_id"] is not None and seen_stale(r["port_seen"]))

    return {switch: any(vouches(*p) for p in ports)
            for switch, ports in feeding_ports(conn).items()}


def as_shown(conn: sqlite3.Connection, rows) -> list:
    """`devices` rows (name, role, status, and last_seen at least) as every
    page, tool, and snapshot shows them. Only an unmanaged switch differs
    from its stored row (#256). Nothing reports one: the normalizer writes
    it as up, and a declared one as just seen, on every poll, and a down
    switch's MAC table can refresh an inferred one. So it is unknown, with
    no last_seen, while no port that feeds it vouches for it. With no known
    feed, its row stands.

    Judged on read, not stored: a feeding switch goes stale between polls
    too, and the alert rules and the expiry of old evidence need the row's
    own last_seen. Without one, device-down would raise an alert."""
    fed = fed_switches(conn)
    return [{**dict(r), "status": "unknown", "last_seen": None}
            if r["role"] == "unmanaged-switch" and fed.get(r["name"]) is False else r
            for r in rows]


def without_page(conn: sqlite3.Connection, names: Iterable[str]) -> set[str]:
    """The `names` that /device answers with "not found": such as a far
    end known only from your own cable. Show such a name without a link."""
    devices = {r["name"] for r in conn.execute("SELECT name FROM devices")}
    target_of = _alias_targets(conn)

    def found(name: str | None) -> bool:
        tried: set[str] = set()       # another name can lead to another name
        while name and name not in devices and name not in tried:
            tried.add(name)
            name = target_of(name)
        return name in devices
    return {n for n in set(names) if not found(n)}


def alias_target(conn: sqlite3.Connection, name: str) -> str | None:
    """The device name `name` stands for when it isn't one exactly, the
    redirect the page answers it with; None when it names no device.

    An alias resolves as stored. Then, as `find` reads a name, a query
    that differs only in case, surrounding whitespace, or a DNS domain
    reaches its device: the name itself ("FW1", "fw1 ", "fw1.example.net"),
    or an alias, by the rule of `normalize.Aliases` ("Firewall" for the
    alias "firewall"). An unmanaged switch that got a name still answers to
    the one patchbay gave it, after its port."""
    return _alias_targets(conn)(name)


def _alias_targets(conn: sqlite3.Connection) -> Callable[[str], str | None]:
    """`alias_target` for many names: it reads each table once, and only
    when a name needs it."""
    from .normalize import Aliases, canonical_name, unmanaged_feeds

    @functools.cache
    def feeds() -> dict[str, str]:
        return {f"unmanaged@{dev}:{port}": switch
                for switch, (dev, port) in reversed(unmanaged_feeds(conn).items())}

    @functools.cache
    def known() -> tuple[set[str], Aliases]:
        return ({r["name"] for r in conn.execute("SELECT name FROM devices")},
                Aliases(conn))

    def target(name: str) -> str | None:
        row = conn.execute("SELECT canonical FROM aliases WHERE alias = ?",
                           (name,)).fetchone()
        if row:
            return row["canonical"]
        if name in feeds():
            return feeds()[name]
        q = canonical_name(name)
        if not q:
            return None
        devices, aliases = known()
        stripped = name.strip()
        if stripped in devices:
            return stripped
        for t in (aliases.as_written(name), q, aliases.target(name)):
            if t in devices:
                return t
        # a stored name with capitals (an inferred switch keeps its port's
        # spelling) still answers a lowercase query, when only one matches
        folded = [d for d in devices if d.lower() in (stripped.lower(), q)]
        return folded[0] if len(folded) == 1 else None

    return target


# a config backup older than this reads as old (#297): a port changed
# since then still shows its old VLANs. A day and a half, so a daily
# backup schedule doesn't flicker in and out of it.
BACKUP_OLD_S = 36 * 3600
# sources whose VLANs come from a config backup: without a time, theirs
# is unknown, and reads as old
BACKED_UP_SOURCES = ("oxidized",)
# a backup whose time patchbay doesn't know
UNKNOWN_BACKUP = {"at": None, "when": None, "age_min": None, "old": True,
                  "unknown": True}


def config_backups(conn: sqlite3.Connection, dev_name: str) -> dict[str, dict]:
    """When each source backed up the config that the device's VLAN rows
    came from: source -> {"at" (epoch), "when" (local time), "age_min",
    "old", "unknown"}. A device is as old as its oldest node's backup, and
    a node without a time makes it unknown (`UNKNOWN_BACKUP`)."""
    from . import db

    now = db.now()
    out = {}
    for r in conn.execute(
            "SELECT source, MIN(backed_up_at) AS at, "
            "SUM(backed_up_at IS NULL) AS unknown FROM config_backups "
            "WHERE device = ? GROUP BY source", (dev_name,)):
        if r["unknown"] or r["at"] is None:
            out[r["source"]] = UNKNOWN_BACKUP
            continue
        out[r["source"]] = {"at": r["at"],
                            "when": local_time(r["at"]),
                            "age_min": max(0.0, (now - r["at"]) / 60),
                            "old": now - r["at"] > BACKUP_OLD_S, "unknown": False}
    # a node whose latest backup patchbay couldn't read keeps its earlier
    # VLANs; say why they aren't newer (#613). Matched by node, as the
    # backup rows are, since normalize moves them to the canonical device.
    # Of several, the node whose kept backup is oldest: the time shown is its.
    if "oxidized" in out:
        from . import config_view

        times = {r["node"]: r["backed_up_at"] for r in conn.execute(
            "SELECT node, backed_up_at FROM config_backups "
            "WHERE device = ? AND source = 'oxidized'", (dev_name,))}
        mine = [u for u in config_view.unread_nodes(conn) if u["node"] in times]
        if mine:
            u = min(mine, key=lambda u: (float("-inf") if times[u["node"]] is None
                                         else times[u["node"]], u["node"]))
            out["oxidized"] = {**out["oxidized"], "unread": {
                "why": u["why"], "at": u["at"], "when": u["when"],
                "note": config_view.unread_note(u["why"], u["when"]),
                "reason": config_view.unread_reason(u["why"], u["when"])}}
    return out


def oldest_backup(views) -> dict | None:
    """The oldest config backup behind any of these VLAN views, an unknown
    one first, or None."""
    backups = [v["backup"] for v in views if v and v.get("backup")]
    oldest = min(backups, key=lambda b: float("-inf") if b["unknown"] else b["at"],
                 default=None)
    # the reason a backup couldn't be read shows even when another is older (#613)
    unread = next((b["unread"] for b in backups if b.get("unread")), None)
    if oldest is not None and unread and not oldest.get("unread"):
        oldest = {**oldest, "unread": unread}
    return oldest


def _backup(backups: dict, source: str) -> dict | None:
    return backups.get(source) or (UNKNOWN_BACKUP if source in BACKED_UP_SOURCES else None)


def alert_ports(conn: sqlite3.Connection,
                rule: str | None = None) -> list[tuple[str, str]]:
    """The (device, port) pairs that open alerts are about, from each
    alert's `about` and nothing else (the alert_* tables hold webhook
    URLs). With `rule`, only that rule's alerts."""
    sql = "SELECT about FROM alerts WHERE state != 'cleared' AND about IS NOT NULL"
    out: list[tuple[str, str]] = []
    for (about,) in conn.execute(sql + (" AND rule = ?" if rule else ""),
                                 (rule,) if rule else ()):
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            out += [tuple(p) for p in json.loads(about).get("ports") or ()
                    if isinstance(p, list) and len(p) == 2
                    and all(isinstance(x, str) for x in p)]
    return out


def busy_ports(conn: sqlite3.Connection) -> dict[str, set[str]]:
    """The ports in use, by device: a cable (any links row), one the
    link-down rule still remembers past the links' TTL (an unretired
    known cable), an endpoint learned on it, or an open alert about it.
    A snapshot never folds one into a run of idle ports (#296), and none
    is a spare (#295). Match a port with `in_use`."""
    busy: dict[str, set[str]] = {}
    for r in conn.execute(
            "SELECT a_device, a_interface, b_device, b_interface FROM links "
            "UNION ALL SELECT a_device, a_interface, b_device, b_interface "
            "FROM known_cables WHERE retired_at IS NULL"):
        for dev, iface in ((r[0], r[1]), (r[2], r[3])):
            busy.setdefault(dev, set()).add(iface)
    eps = [(r[0], r[1]) for r in conn.execute("SELECT device, interface FROM endpoints")]
    for dev, iface in eps + alert_ports(conn):
        if dev and iface:
            busy.setdefault(dev, set()).add(iface)
    return busy


def in_use(busy: set[str], port_name: str) -> bool:
    """Whether a port is in one device's `busy_ports` set, by either name
    the device template looks a port up by (`for_port`)."""
    return bool({port_name, port_name.removeprefix("ethernet")} & busy)


def port_vlan_views(conn: sqlite3.Connection, dev_name: str,
                    ports: list) -> tuple[dict, dict]:
    """Per-port VLAN membership, and where the answer came from — a switch's
    own config, the hypervisor's port group, or the subnet an address sits
    in. Naming the source is the difference between a number and a number
    you can act on. Shared by the device page and /ports (#26).

    Each VLAN view holds `mode` (access, trunk, or routed), the page's `text`, `why`
    it is known, and the `untagged` and `tagged` VLAN ids behind the text.
    `source` names who said so: a collector, or "subnet" for the inference
    from an address. `backup` is its source's `config_backups` entry, `UNKNOWN_BACKUP` for
    a backed-up source without one, or None: only the source the VLANs
    came from can say how old they are (#297)."""
    WHERE = {
        "oxidized": "from the device's backed-up running-config",
        **dict.fromkeys(port_group_sources(), WHERE_PORT_GROUP),
    }
    backups = config_backups(conn, dev_name)
    pvrows: dict[str, dict] = {}
    for r in conn.execute(
            "SELECT interface, vid, tagged, source FROM port_vlans WHERE device = ?",
            (dev_name,)):
        e = pvrows.setdefault(r["interface"], {"u": [], "t": [], "src": r["source"]})
        (e["t"] if r["tagged"] else e["u"]).append(r["vid"])
    port_vlans = {}
    for iface, e in pvrows.items():
        u = ",".join(map(str, sorted(e["u"])))
        t = ",".join(map(str, sorted(e["t"])))
        where = WHERE.get(e["src"], f"reported by {e['src']}")
        ids = {"untagged": sorted(e["u"]), "tagged": sorted(e["t"]),
               "source": e["src"], "backup": _backup(backups, e["src"])}
        if e["t"]:
            port_vlans[iface] = {"mode": "trunk", "why": where,
                                 "text": (f"{u}u {t}" if u else t), **ids}
        else:
            port_vlans[iface] = {"mode": "access", "text": u, "why": where, **ids}
    for (device, iface), r in no_vlan_ports(conn).items():
        if device == dev_name:
            routed = r["role"] == "routed"
            where = WHERE.get(r["source"], f"reported by {r['source']}")
            port_vlans[iface] = {"mode": "routed" if routed else "trunk",
                                 "text": "" if routed else "no VLANs",
                                 "why": f"{where}: {r['detail']}",
                                 "untagged": [], "tagged": [], "source": r["source"],
                                 "backup": _backup(backups, r["source"])}
    port_roles: dict[str, str] = {
        r["interface"]: (r["role"], r["detail"]) for r in conn.execute(
            "SELECT interface, role, detail FROM port_roles "
            "WHERE device = ? AND role IN ('monitor-dst', 'monitor-src')",
            (dev_name,))}
    # L3 ports with no switching config (firewall NICs, mgmt interfaces):
    # the interface's own address places it in a subnet, and the subnet
    # maps to a VLAN — untagged from this port's point of view, so it
    # reads as access. Parsed config, where present, still wins above.
    subnet_vl = []
    for r in conn.execute("SELECT cidr, vlan FROM subnets WHERE vlan IS NOT NULL"):
        try:
            subnet_vl.append((ipaddress.ip_network(r["cidr"], strict=False), r["vlan"]))
        except ValueError:
            pass
    for p in ports:
        if p["ip"] and p["name"] not in port_vlans:
            try:
                a = ipaddress.ip_address(p["ip"].split("/")[0])
            except ValueError:
                continue
            vids = {v for net, v in subnet_vl if a in net}
            if vids:
                port_vlans[p["name"]] = {
                    "mode": "access", "text": ",".join(map(str, sorted(vids))),
                    "why": "inferred from the subnet this port's address "
                           "sits in, not read from a device",
                    "untagged": sorted(vids), "tagged": [], "source": "subnet",
                    "backup": None}
    return port_vlans, port_roles


def for_port(views: dict, port_name: str):
    """A port's entry in `port_vlans` or `port_roles`, by the lookup the
    device template makes: config parsers drop an "ethernet" prefix the
    interface table keeps, so that form wins, then the name as stored."""
    return views.get(port_name.removeprefix("ethernet")) or views.get(port_name)


def is_vnic(name: str) -> bool:
    """A VM's virtual NIC, as vCenter labels it: the attachment to a port
    group on the hypervisor. `port_kind` calls it "kernel" so that no
    cable ends on it, but it isn't the hypervisor's own vmk port."""
    return (name or "").startswith("Network adapter ")


def vnic_vlan_views(conn: sqlite3.Connection, vnics: list,
                    port_vlans: dict, *, off: bool = False) -> None:
    """Put each virtual NIC's VLAN into `port_vlans` (#430): its port
    group's, which the hypervisor reports in `vnic_vlans` (a tag, 4095 for
    a guest that tags its own frames, 0 for untagged), else the VLAN that
    the switches' MAC tables learn its MAC in now (`routed._learned_vlans`),
    marked learned, unless the VM is `off` or the adapter is down (what a
    switch holds for it is left over), or the switches disagree. A NIC that
    neither says keeps what it has."""
    from .routed import _learned_vlans

    groups = {(r["mac"] or "").lower(): r for r in conn.execute(
        "SELECT mac, vid, portgroup, source FROM vnic_vlans")}
    learned = None
    for p in vnics:
        mac = (p["mac"] or "").lower()
        old = port_vlans.get(p["name"]) or {}
        g = groups.get(mac)
        if g is not None:
            vid, name = g["vid"], g["portgroup"]
            tag = f" · port group {name}" if name else ""
            if vid == 4095:
                mode, text = "trunk", f"all VLANs (trunk){tag}"
            elif vid == 0:
                mode, text = "access", f"untagged{tag}"
            else:
                mode, text = "access", f"VLAN {vid}{tag}"
            port_vlans[p["name"]] = {
                **{"untagged": [], "tagged": [], "source": port_group_source(g["source"]),
                   "backup": None}, **old, "mode": mode, "text": text,
                "why": WHERE_PORT_GROUP}
            if vid not in (0, 4095):
                port_vlans[p["name"]].update(
                    untagged=[vid], tagged=[], mode="access")
            continue
        # a port no source reports lately has only a last status, which
        # says nothing about the adapter now (#491)
        if (old or not mac or off
                or ((p["oper_status"] or "").lower() == "down"
                    and not port_stale(p))):
            continue
        if learned is None:
            learned = _learned_vlans(conn)
        vids = sorted(learned.get(mac, ()))
        if len(vids) == 1:
            port_vlans[p["name"]] = {
                "mode": "access", "untagged": vids, "tagged": [],
                "text": f"VLAN {vids[0]} (learned)",
                "why": "learned: the VLAN that the switches' MAC tables "
                       "have the adapter's MAC in now; its port group "
                       "doesn't say",
                "source": "fdb", "backup": None}


WHERE_PORT_GROUP = ("from the hypervisor port group carrying this NIC — "
                    "the vSwitch adds the tag, so the guest OS can't see it")


def authoritative_cable_warnings(conn: sqlite3.Connection, name: str) -> list[str]:
    """The warnings of authoritative cables that override a live report at
    `name` (#760), from the last normalize pass."""
    from . import db

    try:
        rows = json.loads(db.get_state(conn, "authoritative_conflicts") or "[]")
    except (TypeError, ValueError):
        return []
    out = []
    for r in rows if isinstance(rows, list) else ():
        if not isinstance(r, dict):
            continue
        names = set()
        for key in ("near", "far", "seen"):
            part = r.get(key)
            if isinstance(part, list) and part:
                names.add(part[0])
        if name in names and isinstance(r.get("text"), str):
            out.append(r["text"])
    for r in conn.execute(
            "SELECT source_device, source_interface, auth_a_device, auth_a_interface, "
            "auth_b_device, auth_b_interface, COUNT(*) AS n FROM authoritative_hosts "
            "WHERE device = ? GROUP BY source_device, source_interface, auth_a_device, "
            "auth_a_interface, auth_b_device, auth_b_interface ORDER BY auth_a_device, "
            "auth_a_interface, auth_b_device, auth_b_interface", (name,)):
        out.append(
            f"{r['n']} endpoint{'s' if r['n'] != 1 else ''} placed here by authoritative "
            f"cable {r['auth_a_device']}:{r['auth_a_interface']} ↔ "
            f"{r['auth_b_device']}:{r['auth_b_interface']} "
            f"(seen on {r['source_device']}:{r['source_interface']})")
    return out


def device_page(conn: sqlite3.Connection, name: str, capacities: dict,
                *, show_all: bool = False) -> dict | None:
    """Everything the device page shows for the device named exactly
    `name`, or None when no device has that name (see `alias_target`).

    Ports follow the page's rule: physical and hypervisor kernel ports
    always, other logical ports only while up unless `show_all`; `hidden`
    counts the rest by kind. Kernel ports (vmk*) come apart in
    `kernel_ports`, and a VM's virtual NICs in `vnic_ports`. Endpoints fold
    onto the port they were learned on (`endpoints_by_port`); AP clients (interface = SSID) and MAC-only rows
    land in `endpoints_other`. `links_by_port` does the same for the
    cables at the device. `vlan_backup` is the oldest config backup
    behind a listed port's VLANs (`oldest_backup`). `d` is the row
    `as_shown`. `stale` and `live` are `device_liveness`, but an unmanaged
    switch that is unknown isn't stale: its feeding port may have gone down
    a minute ago. `stale_ports` names the listed ports no source has
    reported recently (`port_stale`). `guest_addrs` (by name) and
    `endpoint_addrs` (by MAC) list every address of each guest and endpoint
    (`addresses.listed`, #579).
    `capacities` is `settings.capacities`."""
    dev = conn.execute("SELECT * FROM devices WHERE name = ?", (name,)).fetchone()
    if dev is None:
        return None
    stored, (dev,) = dev, as_shown(conn, [dev])
    liveness = device_liveness(dev) if dev is stored else {"stale": False, "live": False}
    all_ports = conn.execute(
        "SELECT * FROM interfaces WHERE device_id = ? ORDER BY ifindex, name",
        (dev["id"],),
    ).fetchall()
    ports = []
    hidden: dict[str, int] = {}
    for p in all_ports:
        kind = port_kind(p["name"])
        # physical and hypervisor kernel ports always shown (the latter
        # carry the management addresses); other logical ports only while up
        if show_all or kind in ("physical", "kernel") or p["oper_status"] == "up":
            ports.append(p)
        else:
            hidden[kind] = hidden.get(kind, 0) + 1
    # hypervisor kernel ports (vmk*) carry the management addresses but
    # ride the vSwitch — no cable ends on one. Their own section keeps
    # the Ports table reading as the physical NICs it is.
    # A VM's virtual NICs come apart from them (#430): each attaches to a
    # port group, and has a VLAN to show.
    kernel_ports = [p for p in ports if port_kind(p["name"]) == "kernel"
                    and not is_vnic(p["name"])]
    vnic_ports = [p for p in ports if is_vnic(p["name"])]
    if kernel_ports or vnic_ports:
        ports = [p for p in ports if port_kind(p["name"]) != "kernel"]
    port_vlans, port_roles = port_vlan_views(
        conn, dev["name"], ports + vnic_ports + kernel_ports)
    from .attention import is_down_status
    vnic_vlan_views(conn, vnic_ports, port_vlans,
                    off=is_down_status(dev["status"]))
    vlan_backup = oldest_backup(for_port(port_vlans, p["name"])
                                for p in ports + vnic_ports + kernel_ports)
    endpoints = conn.execute(
        "SELECT * FROM endpoints WHERE device = ? ORDER BY interface, hostname",
        (name,),
    ).fetchall()
    # fold endpoints onto the port they were learned on: exact port name
    # first, then the same "ethernet"-prefix strip used above for
    # port_vlans/port_roles, so all three line up on one port identity.
    # AP clients (interface = SSID) and MAC-only rows land in "other".
    port_by_ifname: dict[str, str] = {}
    for p in ports + vnic_ports + kernel_ports:
        port_by_ifname.setdefault(p["name"], p["name"])
    for p in ports + vnic_ports + kernel_ports:
        port_by_ifname.setdefault(p["name"].removeprefix("ethernet"), p["name"])
    endpoints_by_port: dict[str, list] = {}
    endpoints_other: list = []
    for e in endpoints:
        port_name = port_by_ifname.get(e["interface"]) if e["interface"] else None
        if port_name:
            endpoints_by_port.setdefault(port_name, []).append(e)
        else:
            endpoints_other.append(e)
    links = conn.execute(
        "SELECT * FROM links WHERE a_device = ? OR b_device = ? "
        "ORDER BY a_device, a_interface", (name, name),
    ).fetchall()
    # a VM the map draws hangs off its hypervisor there; list that edge too
    links = [*links, *virtualized_links(conn, name)]
    links_by_port: dict[str, list] = {}
    for link in links:
        for d, i in ((link["a_device"], link["a_interface"]),
                     (link["b_device"], link["b_interface"])):
            port_name = port_by_ifname.get(i) if d == name else None
            if port_name:
                links_by_port.setdefault(port_name, []).append(link)
    children = conn.execute(
        "SELECT * FROM devices WHERE parent = ? ORDER BY status != 'up', name", (name,),
    ).fetchall()
    caps = {i: c for (d, i), c in capacities.items() if d == name}
    tunnels = conn.execute(
        "SELECT * FROM tunnels WHERE device = ? ORDER BY type, name", (name,),
    ).fetchall()
    # when it booted (#468): only while live, like its other readings; a
    # down device's stored figure is the last one, and "up since" would lie
    from . import db
    boot = db.boot_info(conn, name) if liveness["live"] else None
    # every address of each guest and endpoint, behind its "+N" (#579)
    from . import addresses
    guest = dev["role"] == "vm" or (dev["parent"] and dev["role"] != "unmanaged-switch")
    book = addresses.Book(conn) if children or endpoints or guest else None
    return {
        "guest_addrs": addresses.for_guests(conn, children, book) if book else {},
        # the page's own, for a VM (#825)
        "addrs": book.for_device(name, dev["mgmt_ip"], dev["source"]) if guest else None,
        "endpoint_addrs": addresses.for_endpoints(conn, endpoints, book) if book else {},
        "booted_at": boot["booted_at"] if boot else None,
        "d": dev, "ports": ports, "kernel_ports": kernel_ports,
        "vnic_ports": vnic_ports,
        "hidden": hidden, "show_all": show_all,
        "port_vlans": port_vlans, "caps": caps, "port_roles": port_roles,
        "vlan_backup": vlan_backup,
        "endpoints_by_port": endpoints_by_port, "endpoints_other": endpoints_other,
        "links": links, "links_by_port": links_by_port, "children": children,
        "tunnels": tunnels, "cable_warnings": authoritative_cable_warnings(conn, name),
        **liveness,
        "stale_ports": {p["name"] for p in ports + vnic_ports + kernel_ports
                        if port_stale(p)},
    }
