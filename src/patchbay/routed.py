"""The routed view's data and layout (ADR-0002, #17).

Networks are vertical rails; everything here is server-side and pure so the
layout unit-tests without a browser. `build_routed_graph()` assembles the
graph JSON; `order_rails()` and `assign_rows()` are the layout engine —
deterministic given the same inventory, so the picture only changes when
attachments actually change. No pins: the escape hatch for a bad ordering
is the PATCHBAY_ROUTED_ORDER declaration, not dragging.
"""

from __future__ import annotations

import ipaddress
import sqlite3
from typing import Any, Iterable, Mapping

from . import db, source_kinds
from .attention import DEVICE_STALE_S, default_routes, is_down_status, wan_networks
from .device_view import device_gone, device_liveness, router_vms, seen_stale, without_page
from .normalize import Aliases, residue_ports

# rails are keyed by VLAN id where one is known ("v20"), else by the subnet
# ("net:192.0.2.0/24") — a dual-stack VLAN is ONE rail, not two


def _net(cidr: str):
    try:
        return ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return None


def _addr(ip: str):
    try:
        return ipaddress.ip_address(ip.split("/")[0])
    except ValueError:
        return None


# who reported a network, ranked: the firewall's own interface config, a
# switch carrying the VLAN (Q-BRIDGE table, running-config), the controller,
# a hypervisor port group, IPAM documentation, a route learned through a
# tunnel. The evidence view paints each lane by the strongest class present.
# "wan-interface" is the WAN subnet read off a router's exit interface.
# A source counts by its kind: a DHCP or DNS server says which addresses a
# network hands out, as IPAM does, not that something routes or carries it.
_EVIDENCE = {source_kinds.FIREWALL: "firewall", source_kinds.MONITORING: "switch",
             source_kinds.CONTROLLER: "controller",
             source_kinds.HYPERVISOR: "hypervisor", source_kinds.IPAM: "ipam",
             source_kinds.DHCP_DNS: "ipam"}
# ... and the two sources that are no collector
_OWN_EVIDENCE = {"wan-interface": "firewall", "route": "route"}
_EVIDENCE_ORDER = ["firewall", "switch", "controller", "hypervisor", "ipam",
                   "route", "other"]

# device states that mean "not on the network right now": a powered-off VM,
# a disabled device. Hypervisors keep drawing in these states (their box
# shows it); hosts and guests in them don't count anywhere.
# (the rail's DOWN_STATES, matched in any case, so a vCenter host that is
# notResponding or disconnected counts as off too, #577)


def _local_admin(mac: str) -> bool:
    """Locally-administered MAC: randomized privacy addresses (phones,
    tablets). Their hostnames are weak identity — four iPads all announce
    "iPad" — so they never take part in hostname fusion."""
    try:
        return bool(int(mac[:2], 16) & 0x02)
    except (ValueError, IndexError):
        return False


class _Rails:
    """Rail assembly: VLANs ∪ subnets, with containment lookup."""

    def __init__(self) -> None:
        self.rails: dict[str, dict] = {}
        self._nets: list[tuple[Any, str]] = []   # (ip_network, rail key)

    def rail_for_vid(self, vid: int, name: str | None = None) -> dict:
        key = f"v{vid}"
        r = self.rails.setdefault(key, {
            "key": key, "vid": vid, "name": name or "", "subnets": [],
            "routed": False, "gateway": None, "gateway6": None,
            "routers": [], "gateways": [], "sources": set()})
        if name and not r["name"]:
            r["name"] = name
        return r

    def add_subnet(self, cidr: str, vid: int | None, name: str | None,
                   source: str) -> None:
        net = _net(cidr)
        if net is None:
            return
        if vid is not None:
            r = self.rail_for_vid(vid, name)
        else:
            key = f"net:{cidr}"
            r = self.rails.setdefault(key, {
                "key": key, "vid": None, "name": name or cidr, "subnets": [],
                "routed": False, "gateway": None, "gateway6": None,
                "routers": [], "gateways": [], "sources": set()})
        if cidr not in r["subnets"]:
            r["subnets"].append(cidr)
            self._nets.append((net, r["key"]))
        r["sources"].add(source)

    def attach_subnet(self, key: str, cidr: str, source: str) -> None:
        """Add `cidr` to the existing rail `key`, whatever keys it."""
        net = _net(cidr)
        r = self.rails.get(key)
        if net is None or r is None:
            return
        if cidr not in r["subnets"]:
            r["subnets"].append(cidr)
            self._nets.append((net, key))
        r["sources"].add(source)

    def rail_of_ip(self, ip: str, nets: list | None = None) -> str | None:
        """The most specific rail holding `ip`, among `nets` if given."""
        a = _addr(ip)
        if a is None:
            return None
        best = None
        for net, key in (self._nets if nets is None else nets):
            if a.version == net.version and a in net:
                if best is None or net.prefixlen > best[0]:
                    best = (net.prefixlen, key)
        return best[1] if best else None


def virt_label(settings) -> str | None:
    """The vSphere server's short label — what the routed view's
    virtualization box and the topology's cluster zone (#47) are named
    after. An FQDN loses its domain; an IP address stays whole; no
    VSPHERE_HOST means None."""
    host = (getattr(settings, "vsphere_host", None) or "").strip()
    host = host.split("//")[-1].split("/")[0].split(":")[0]
    if not host:
        return None
    return host if _addr(host) else host.split(".")[0]


def virtualization(devices: Iterable[Mapping], kinds: source_kinds.Kinds,
                   settings) -> tuple[list[str], str | None]:
    """The platforms that the hypervisors belong to, and the name of the one
    box that stands for them. A platform is a hypervisor source that owns any
    of their rows. A generic poller like LibreNMS may co-own others after a
    merge, so any match counts. vSphere's box has its server's name
    (`virt_label`), and a plugin's has its title. Two platforms share the box,
    so it has neither one's name."""
    owners = {d["source"] for d in devices if d["role"] == "hypervisor"}
    found = [s for s in kinds.of(source_kinds.HYPERVISOR) if s.name in owners]
    name = None
    if len(found) == 1:
        name = virt_label(settings) if found[0].name == "vsphere" else found[0].title
    return [s.name for s in found], name


def build_routed_graph(conn: sqlite3.Connection, settings, *,
                       peaks: bool = True) -> dict:
    """The routed view's model: rails, routers, defaults, hosts, and the
    rest `drawn_names` reads. peaks=False skips the 24 h peak read, as
    web.build_topology_graph does, for a caller that needs only what is
    drawn (`find`, #208): each leg's and default's peak is then None and
    `peak_ready` False."""
    rails = _Rails()
    for r in conn.execute("SELECT vid, name, source FROM vlans"):
        rl = rails.rail_for_vid(r["vid"], r["name"])
        rl["sources"].add(r["source"])
    for r in conn.execute("SELECT cidr, vlan, description, source FROM subnets"):
        rails.add_subnet(r["cidr"], r["vlan"], r["description"], r["source"])

    devices = {r["name"]: dict(r) for r in conn.execute(
        "SELECT name, role, parent, status, source, mgmt_ip FROM devices")}
    router_names = [n for n, d in devices.items()
                    if d["role"] in ("firewall", "router")]
    vm_of = router_vms(conn)
    for name, (_, host) in vm_of.items():
        devices[name]["parent"] = host

    # interface legs: device -> {rail key: leg}. A leg remembers its fastest
    # interface for the home rule; kernel ports never count as a leg of the
    # HOST's routed identity twice (vmk + pnic share a MAC, one leg per rail)
    legs: dict[str, dict[str, dict]] = {}
    mac_owner: dict[str, str] = {}
    router_macs: set[str] = set()
    addressed: set[str] = set()    # MACs with an address on a known network
    for r in conn.execute(
            "SELECT d.name AS dev, i.name AS iface, i.ip, i.ip6, i.speed_bps, "
            "i.mac FROM interfaces i JOIN devices d ON d.id = i.device_id"):
        if r["mac"]:
            mac_owner.setdefault(r["mac"].lower(), r["dev"])
            if r["dev"] in router_names:
                router_macs.add(r["mac"].lower())
        for ip in (r["ip"], r["ip6"]):
            if not ip:
                continue
            key = rails.rail_of_ip(ip)
            if key is None:
                continue
            addressed.add((r["mac"] or "").lower())
            leg = legs.setdefault(r["dev"], {}).get(key)
            speed = r["speed_bps"] or 0
            if leg is None:
                legs[r["dev"]][key] = {
                    "rail": key, "iface": r["iface"], "ip": ip, "speed": speed}
                continue
            # every address the device holds on this network rides the leg
            # (the tooltip lists them; the protocol view reads their
            # families); the fastest interface's stays the primary
            if ip != leg["ip"]:
                ips = leg.setdefault("ips", [leg["ip"]])
                if ip not in ips:
                    ips.append(ip)
            if speed > leg["speed"]:
                leg.update(iface=r["iface"], ip=ip, speed=speed)

    # guests: the hypervisor knows a vNIC's port-group VLAN even when no
    # address is visible — that's an attachment to the VLAN's rail. Not for
    # routers: a router routes a network through an interface address in it
    # (ADR-0002), and a firewall VM's unaddressed vNIC (pfsync, a bridge
    # member, a spare NIC on the isolated storage port group) routes nothing
    for r in conn.execute("SELECT mac, vid FROM vnic_vlans WHERE vid NOT IN (0, 4095)"):
        dev = mac_owner.get((r["mac"] or "").lower())
        if not dev or dev in router_names:
            continue
        key = f"v{r['vid']}"
        if key in rails.rails and key not in legs.get(dev, {}):
            legs.setdefault(dev, {})[key] = {
                "rail": key, "iface": "?", "ip": None, "speed": 0}

    # a device's NIC seen by ARP, or documented in IPAM, with an address is
    # a leg of that device on the address's network: the collector doesn't
    # report which adapter holds which guest address, and an untagged port
    # group (VLAN 0) never reaches vnic_vlans. Routers are excluded: what
    # they route must come from their own interface config, never from a
    # documented address. mgmt_ip comes next, and the switches' MAC tables
    # place the VM adapters that are left.
    iface_by_mac: dict[str, tuple[str, str]] = {}
    for r in conn.execute(
            "SELECT d.name AS dev, i.name AS iface, i.mac FROM interfaces i "
            "JOIN devices d ON d.id = i.device_id WHERE i.mac IS NOT NULL"):
        iface_by_mac.setdefault(r["mac"].lower(), (r["dev"], r["iface"]))
    for r in conn.execute(
            "SELECT mac, ip FROM endpoints WHERE mac IS NOT NULL AND ip IS NOT NULL "
            "UNION ALL SELECT mac, ip FROM ipam_addresses "
            "WHERE mac IS NOT NULL AND ip IS NOT NULL"):
        owner = iface_by_mac.get(r["mac"].lower())
        if not owner or owner[0] in router_names:
            continue
        key = rails.rail_of_ip(r["ip"])
        if key:
            addressed.add(r["mac"].lower())
        if key and key not in legs.get(owner[0], {}):
            legs.setdefault(owner[0], {})[key] = {
                "rail": key, "iface": owner[1], "ip": r["ip"], "speed": 0}
    by_mgmt: set[str] = set()
    for name, d in devices.items():
        if name in router_names or not d.get("mgmt_ip"):
            continue
        key = rails.rail_of_ip(d["mgmt_ip"])
        if key and key not in legs.get(name, {}):
            legs.setdefault(name, {})[key] = {
                "rail": key, "iface": "mgmt", "ip": d["mgmt_ip"], "speed": 0}
            by_mgmt.add(name)

    # a VM adapter that nothing above placed, such as one without a known
    # address on an untagged port group, is in the VLAN that the switches
    # learn its MAC in (#265). Only the hypervisor's own adapters count, and
    # after a merge vCenter's label is all that tells them from the guest's
    # interfaces (docker0, ens192).
    vm_nics: dict[str, dict[str, sqlite3.Row]] = {}    # VM -> {MAC: adapter}
    for r in conn.execute(
            "SELECT d.name AS dev, i.name AS iface, i.mac, "
            "LOWER(COALESCE(i.oper_status, '')) = 'down' AS off, "
            "i.last_seen AS seen "
            "FROM interfaces i JOIN devices d ON d.id = i.device_id "
            "WHERE d.role = 'vm' AND i.name LIKE 'Network adapter %' "
            "AND i.mac IS NOT NULL"):
        vm_nics.setdefault(r["dev"], {}).setdefault(r["mac"].lower(), r)
    learned = _learned_vlans(conn)
    port_group = {r["mac"].lower(): r["vid"] for r in conn.execute(
        "SELECT mac, vid FROM vnic_vlans WHERE vid != 0")}
    for dev, nics in vm_nics.items():
        # a VM that is off sends nothing, so an entry for it is left over;
        # one that shares a MAC with a router is that router by another name
        if (is_down_status(devices[dev]["status"])
                or not router_macs.isdisjoint(nics)):
            continue
        # mgmt_ip names no adapter: it places one only if no other can hold
        # it. A guest that tags its own frames can hold several addresses.
        holders = [m for m in nics if m not in addressed
                   or port_group.get(m) == 4095] if dev in by_mgmt else []
        for mac, nic in nics.items():
            # an adapter no source reports lately has only a last status,
            # which says nothing about now (#491)
            if ((nic["off"] and not seen_stale(nic["seen"])) or mac in addressed or holders == [mac]
                    or port_group.get(mac, 4095) != 4095):    # tagged
                continue
            vids = learned.get(mac, set())
            # only a guest that tags its own frames is in several VLANs; for
            # any other adapter the switches disagree, so nothing is guessed
            if len(vids) > 1 and mac not in port_group:
                continue
            for key in (f"v{vid}" for vid in sorted(vids)):
                if key in rails.rails and key not in legs.get(dev, {}):
                    legs.setdefault(dev, {})[key] = {
                        "rail": key, "iface": nic["iface"], "ip": None, "speed": 0}

    # a VM that is a router under another name is drawn as the router alone
    for vm, _ in vm_of.values():
        legs.pop(vm, None)

    # routers claim rails: an interface IP inside a subnet routes that
    # network; the interface address is its gateway (shown on hover). Every
    # router draws (#50): a rail lists each claimant — an HA pair, a core
    # router behind the edge firewall — and its first claimant's address is
    # THE gateway, per family, for the protocol view. A router whose addresses
    # only LibreNMS reports claims after the others (#758), and on a network
    # that another router has, it is never the gateway.
    routers = []
    monitored = db.address_owners(conn)[1]
    claimed_by_source: set[str] = set()
    for name in sorted(router_names, key=lambda n: (n in monitored, n)):
        claimed = []
        gateways: dict[str, dict] = {}
        for leg in legs.get(name, {}).values():
            rl = rails.rails[leg["rail"]]
            rl["routed"] = True
            ips = leg.get("ips") or [leg["ip"]]
            v4 = next((a for a in ips if a and ":" not in a), None)
            v6 = next((a for a in ips if a and ":" in a), None)
            if name not in monitored:
                claimed_by_source.add(leg["rail"])
            if name not in monitored or leg["rail"] not in claimed_by_source:
                if rl["gateway"] is None:
                    rl["gateway"] = v4 or v6
                if rl["gateway6"] is None:
                    rl["gateway6"] = v6
            rl["routers"].append(name)
            rl["gateways"].append({"router": name, "ip": v4 or v6})
            gateways[leg["rail"]] = {"ip": v4 or v6, "ip6": v6}
            claimed.append(leg["rail"])
        routers.append({"name": name, "rails": sorted(claimed),
                        "gateways": gateways,
                        "role": devices.get(name, {}).get("role"),
                        "parent": devices.get(name, {}).get("parent")})

    routers.sort(key=lambda rt: rt["name"])

    # default routes + WAN health: one default per router that holds one
    # (a multi-egress site has two clouds); `default` stays the first for
    # the single-router reading
    defaults = [{**d, "rail": None} for d in default_routes(conn)]
    default = defaults[0] if defaults else None
    gws = [dict(r) for r in conn.execute(
        "SELECT name, address, status, loss, delay FROM gateways "
        "WHERE last_seen >= ? ORDER BY name", (db.now() - DEVICE_STALE_S,))]

    # each cloud is labeled by the gateway its default route goes through:
    # the gateway row whose address is the route's next hop. Nothing ties
    # the gateways table to a router or a route otherwise, so pairing by
    # position showed whichever row came first (a WireGuard gateway's
    # "down" while the WAN was up). No matching row means no label, on
    # purpose: not every firewall source writes routes, and a positional
    # fallback would bring the mislabel back. A link-local next hop is only
    # unique with its zone ('fe80::1%igb0'): an exact match wins, and the
    # zone is ignored only when one side has none and one gateway fits.
    def _same_hop(a, b) -> bool:
        if a is None or b is None or a.version != b.version:
            return False
        if a.version == 6 and (a.scope_id is None) != (b.scope_id is None):
            return (ipaddress.IPv6Address(str(a).split("%")[0])
                    == ipaddress.IPv6Address(str(b).split("%")[0]))
        return a == b

    for d in defaults:
        hop = _addr(d["gateway"]) if d["gateway"] else None
        addrs = [(g, _addr(g["address"]) if g["address"] else None) for g in gws]
        exact = [g for g, a in addrs if hop is not None and a == hop]
        loose = [g for g, a in addrs if a != hop and _same_hop(hop, a)]
        d["gw"] = exact[0] if exact else (loose[0] if len(loose) == 1 else None)

    # which rail a default route leaves on: the exit interface's VLAN
    # membership (untagged first), else the rail holding the next-hop
    # address. An appliance whose WAN port never touches the switch fabric
    # resolves to neither — the cloud then attaches straight to the router,
    # which is also the truth.
    for d in defaults:
        row = conn.execute(
            "SELECT vid FROM port_vlans WHERE device = ? AND interface = ? "
            "ORDER BY tagged, vid LIMIT 1",
            (d["device"], d["interface"] or "")).fetchone()
        if row is not None and f"v{row['vid']}" in rails.rails:
            d["rail"] = f"v{row['vid']}"
        elif d["gateway"]:
            d["rail"] = rails.rail_of_ip(d["gateway"])
    wan_rail = default["rail"] if default else None
    wan_rails = {d["rail"] for d in defaults if d["rail"]}

    # where a router's box meets its uplink's lane (#227): the box covers
    # that lane too, so the lane, the box, and the line to the cloud
    # connect. Apart from `rails`, the networks the router routes: the
    # carrier's isn't one of them (#171).
    for rt in routers:
        d = next((d for d in defaults
                  if d["device"] == rt["name"] and d["rail"]), None)
        rt["uplink"] = d and {"rail": d["rail"], "iface": d["interface"],
                              "ips": _exit_addresses(conn, d)}

    # load (#50): the router's per-network legs are the only edges on this
    # view with counters — its VLAN interfaces, when the firewall is a
    # polled device. Utilization is the busier direction over capacity (a
    # declared service capacity beats the port speed), now and as the 24h
    # peak of poll samples: the topology's own arithmetic, never above 100%
    # (#302).
    caps = getattr(settings, "capacities", None) or {}
    cap_of: dict[tuple[str, str], int] = {}
    util_of: dict[tuple[str, str], float] = {}
    # a down or stale router's stored rates are history, not load now, and
    # so are a stale port's (#491)
    for r in conn.execute(
            "SELECT d.name AS dev, d.status, d.last_seen, i.name AS iface, "
            "i.speed_bps, i.in_bps, i.out_bps, i.last_seen AS port_seen "
            "FROM interfaces i JOIN devices d ON d.id = i.device_id "
            "WHERE i.speed_bps > 0"):
        key = (r["dev"], r["iface"])
        cap_of[key] = caps.get(key) or r["speed_bps"]
        vals = [v for v in (r["in_bps"], r["out_bps"]) if v is not None]
        if vals and device_liveness(r)["live"] and not seen_stale(r["port_seen"]):
            util_of[key] = min(100.0, round(max(vals) / cap_of[key] * 100, 1))
    peak_of: dict[tuple[str, str], float] = {}
    for key, pk in (db.port_peaks(conn, db.now() - 86400) if peaks else {}).items():
        if key in cap_of:
            peak_of[key] = min(100.0, round(pk / cap_of[key] * 100, 1))
    for rt in routers:
        rt["load"] = {}
        for leg in legs.get(rt["name"], {}).values():
            key = (rt["name"], leg["iface"])
            rt["load"][leg["rail"]] = {"iface": leg["iface"],
                                       "util": util_of.get(key),
                                       "peak": peak_of.get(key)}
    for d in defaults:
        key = (d["device"], d["interface"] or "")
        d["util"] = util_of.get(key)
        d["peak"] = peak_of.get(key)

    # VPN tunnels (#42): egress objects beside the internet cloud. A rail
    # reached *through* a tunnel (a route whose exit interface is the
    # tunnel's) hangs off the tunnel node, not the provider cloud — and it
    # draws even when nothing local has a leg on it, because reachability
    # through the tunnel is its participation. A route only ever matches a
    # tunnel on its own router (#98: two firewalls each have a wg0): by
    # exact interface first, else by interface-prefix type (openvpn/ipsec
    # rows don't always know their interface name). Several candidates —
    # WireGuard peers sharing one wg0 — are told apart by the peer whose
    # allowed-ips hold the destination; with no single such peer nothing
    # is guessed.
    # a tunnel whose firewall is no device (a name since retired) has no
    # router to hang off; the topology skips those too
    tun_rows = [t for t in conn.execute(
        "SELECT * FROM tunnels ORDER BY device, type, name").fetchall()
        if t["device"] in devices]
    tunnels: list[dict] = []
    if tun_rows:
        type_label = {"wireguard": "WireGuard", "openvpn": "OpenVPN",
                      "ipsec": "IPsec", "vpn": "VPN"}
        tunnels = [{"name": t["name"], "type": t["type"],
                    "label": type_label.get(t["type"], "VPN"),
                    "status": t["status"], "device": t["device"],
                    "peer": t["peer"], "detail": t["detail"],
                    "rails": set(), "local_nets": []} for t in tun_rows]
        by_iface: dict[tuple[str, str], list[int]] = {}
        by_type: dict[tuple[str, str], list[int]] = {}
        allowed: dict[int, list] = {}
        for i, t in enumerate(tun_rows):
            if t["interface"]:
                by_iface.setdefault((t["device"], t["interface"]), []).append(i)
            by_type.setdefault((t["device"], t["type"]), []).append(i)
            allowed[i] = [n for n in (_net(c.strip()) for c in
                                      (t["allowed_ips"] or "").split(",") if c.strip())
                          if n is not None]
        pfx_type = (("tun_wg", "wireguard"), ("wg", "wireguard"),
                    ("ovpn", "openvpn"), ("ipsec", "ipsec"), ("enc", "ipsec"))

        def pick(cands: list[int], dest) -> int | None:
            if len(cands) == 1:
                return cands[0]
            fits = [i for i in cands
                    if any(a.version == dest.version and dest.subnet_of(a)
                           for a in allowed[i])]
            return fits[0] if len(fits) == 1 else None

        # Classification must not depend on row order or on what this loop
        # already drew: both rules below read the networks that existed
        # before it (local ones, documented ones), never a rail another
        # tunnel route just made. Otherwise a remote /24 drawn first turned
        # an overlapping /8 on another tunnel into "local source", and a /8
        # drawn first swallowed the /24. Most specific first keeps the
        # rails' order stable too.
        local = list(rails._nets)
        routes = []
        for r in conn.execute(
                "SELECT device, destination, interface, flags FROM routes "
                "WHERE destination NOT IN ('0.0.0.0/0', '::/0')"):
            if any(f in (r["flags"] or "") for f in ("B", "R")):
                continue
            dest = _net(r["destination"])
            if dest is not None:
                routes.append((r, dest))
        routes.sort(key=lambda rd: (rd[1].version, -rd[1].prefixlen,
                                    rd[1].network_address, rd[0]["device"],
                                    rd[0]["destination"], rd[0]["interface"] or ""))
        for r, dest in routes:
            iface = r["interface"] or ""
            cands = by_iface.get((r["device"], iface), []) if iface else []
            if not cands and iface:
                for pfx, typ in pfx_type:
                    if iface.startswith(pfx):
                        cands = by_type.get((r["device"], typ), [])
                        break
            idx = pick(cands, dest)
            if idx is None:
                continue
            # a destination that CONTAINS local networks is the tunnel's
            # source side — WireGuard allowed-ips for the home supernet,
            # say: who may ride the tunnel, not somewhere it leads. Named
            # on hover, never drawn as a network of its own.
            if any(n.version == dest.version and n != dest and n.subnet_of(dest)
                   for n, _ in local):
                tunnels[idx]["local_nets"].append(r["destination"])
                continue
            # an existing rail containing the destination wins (the remote
            # subnet may be documented in IPAM); else the route itself is
            # the rail's reason to exist, shared only by routes to the
            # same destination
            key = rails.rail_of_ip(str(dest.network_address), local)
            if key is None:
                rails.add_subnet(r["destination"], None, None, "route")
                key = f"net:{r['destination']}"
            tunnels[idx]["rails"].add(key)
        for t in tunnels:
            t["rails"] = sorted(t["rails"])

    # the WAN rail's own subnet (#171): IPAM leaves the carrier's network
    # undocumented by design, but the exit interface's address carries its
    # prefix. Added after the router legs, so the router doesn't claim the
    # carrier's network as one it routes, and after the tunnels, so their
    # local/remote split reads only the networks that existed before. A
    # network that overlaps one another rail holds stays off.
    for w in wan_networks(conn):
        net = _net(w["cidr"])
        if any(n.version == net.version and n.overlaps(net)
               for n, _ in rails._nets):
            continue
        for d in defaults:
            if (d["rail"] and d["device"] == w["device"]
                    and (d["interface"] or "") == w["interface"]):
                rails.attach_subnet(d["rail"], w["cidr"], "wan-interface")

    # hosts: multi-homed devices draw once; single-homed collapse to a count.
    # Routers live in the routing tier. Hypervisors and APs get spanning
    # boxes in tiers of their own, and their tenants — guest VMs, wireless
    # clients — live inside those boxes, so every host counts in exactly
    # one place on the page.
    hyp_names = {n for n, d in devices.items() if d["role"] == "hypervisor"}
    # the hypervisors form one logical unit and the lanes layout draws ONE
    # box for the whole virtualization domain — the routed view is logical,
    # so which physical host a VM runs on is tooltip detail there. The box
    # is named after the vSphere server (VSPHERE_HOST's short label) when
    # vSphere is the only platform (virtualization).
    kinds = source_kinds.read(conn)
    platforms, virt_name = virtualization(devices.values(), kinds, settings)
    ap_names = {n for n, d in devices.items() if d["role"] == "ap"}
    hosts, single = [], {k: [] for k in rails.rails}
    hyp_groups: dict[str, dict[str, list[str]]] = {n: {} for n in hyp_names}
    hyp_guests: dict[str, list[dict]] = {n: [] for n in hyp_names}
    hyp_off: dict[str, list[str]] = {n: [] for n in hyp_names}
    for dev, dl in sorted(legs.items()):
        if dev in router_names or dev in hyp_names or dev in ap_names:
            continue
        parent = devices.get(dev, {}).get("parent")
        # a powered-off VM or a down device still has legs on paper (port
        # groups, documented addresses, a cached guest IP) but isn't on the
        # network: it doesn't count. Its hypervisor remembers it for the
        # tooltip. Unknown status is no opinion and counts.
        if is_down_status(devices.get(dev, {}).get("status")):
            if parent in hyp_names:
                hyp_off[parent].append(dev)
            continue
        entry = None
        if len(dl) >= 2:
            ordered = list(dl.values())
            entry = {"name": dev, "role": devices.get(dev, {}).get("role"),
                     "legs": ordered, "home": _home_rail(ordered, rails.rails)}
        if parent in hyp_names:
            if entry:
                hyp_guests[parent].append(entry)
            elif len(dl) == 1:
                k = next(iter(dl))
                hyp_groups[parent].setdefault(k, []).append(dev)
            continue
        if entry:
            hosts.append(entry)
        elif len(dl) == 1:
            single[next(iter(dl))].append(dev)

    # endpoints with an address participate when they aren't already a
    # device. A wireless client counts inside the AP that learned it; a
    # hostname with addresses on two networks is a dual-homed host worth a
    # box of its own (fused by canonical short hostname, the same rule the
    # topology's wired hosts use). A rail's gateway address is the router
    # wearing a per-VLAN hat, never a host.
    seen_devs = {d.lower() for d in devices}
    host_of = Aliases(conn).host
    gw_ips = {r["gateway"].split("/")[0] for r in rails.rails.values()
              if r["gateway"]}
    # a default route's next hop is the cloud the route leaves through,
    # never a host on the WAN rail — by ARP or by the switch MAC table
    next_hops = {str(a) for a in (_addr(d["gateway"].split("%")[0])
                                  for d in defaults if d["gateway"]) if a}
    gw_ips |= next_hops
    ap_clients: dict[str, dict[str, list[str]]] = {n: {} for n in ap_names}
    fused: dict[str, dict[str, dict]] = {}
    seen_mac_rails: set[tuple[str, str]] = set()
    # MACs an address already counted as a single-homed host: a switch
    # MAC table sighting of one on another VLAN is the same host, not a
    # second single-homed one (an unfused MAC has no other leg to add)
    single_macs: set[str] = set()
    # what a MAC is called, from any endpoint row at all — including rows
    # whose address maps to no rail (a WAN-side neighbor, say): the fdb
    # pass below still needs a label for them
    ep_names: dict[str, str] = {}
    mac_ips: dict[str, list[str]] = {}    # every address a MAC carries
    for r in conn.execute("SELECT mac, hostname, ip FROM endpoints "
                          "WHERE mac IS NOT NULL"):
        if r["hostname"]:
            ep_names.setdefault(r["mac"].lower(), r["hostname"])
        if r["ip"]:
            mac_ips.setdefault(r["mac"].lower(), []).append(r["ip"])
    for r in conn.execute(
            "SELECT hostname, ip, mac, device FROM endpoints WHERE ip IS NOT NULL"):
        hn = host_of(r["hostname"])
        # a MAC some device's interface owns IS that device, whatever name
        # ARP attaches to the address (dnsmasq calls every firewall VLAN
        # address "gateway"); its legs were computed from the device itself
        if hn in seen_devs or r["ip"].split("/")[0] in gw_ips \
                or (r["mac"] or "").lower() in mac_owner:
            continue
        key = rails.rail_of_ip(r["ip"])
        if key is None:
            continue
        mac = (r["mac"] or "").lower()
        seen_mac_rails.add((mac, key))
        label = r["hostname"] or r["ip"]
        if r["device"] in ap_names:
            ap_clients[r["device"]].setdefault(key, []).append(label)
        elif hn and not _local_admin(mac):
            _add_leg(fused.setdefault(hn, {}), key, "?", r["ip"])
        else:
            single[key].append(label)
            if mac:
                single_macs.add(mac)

    # the switch MAC table sees hosts ARP can't — an isolated VLAN has no
    # router to ask. A host is in every VLAN that they learn its MAC in (a
    # trunked one is learned once per VLAN), by the rule that VM adapters
    # follow (#272). Device-owned MACs got their legs above.
    # A sighting is a host only when the MAC resolves to an identity — a
    # hostname or an address from an endpoint row or IPAM's MAC column. A
    # bare MAC is not one: it's usually a bond member or a kernel port of
    # a host already on the map, so it's counted for the lane's tooltip
    # and never listed as a host.
    ipam_names: dict[str, str] = {}
    for r in conn.execute("SELECT mac, hostname, ip FROM ipam_addresses "
                          "WHERE mac IS NOT NULL"):
        if r["hostname"]:
            ipam_names.setdefault(r["mac"].lower(), r["hostname"])
        if r["ip"]:
            mac_ips.setdefault(r["mac"].lower(), []).append(r["ip"])
    unnamed: dict[str, int] = {}
    for mac, key in ((m, f"v{vid}") for m, vids in learned.items() for vid in sorted(vids)):
        if mac in mac_owner:
            continue
        if key not in rails.rails or (mac, key) in seen_mac_rails:
            continue
        if any(i.split("/")[0] in next_hops for i in mac_ips.get(mac, ())):
            continue
        seen_mac_rails.add((mac, key))
        raw_hn = ep_names.get(mac) or ipam_names.get(mac) or ""
        hn = host_of(raw_hn)
        if hn in seen_devs:
            continue
        # the address that belongs on THIS network, if the MAC has one here
        ips = mac_ips.get(mac, [])
        ip = next((i for i in ips if rails.rail_of_ip(i) == key), None)
        if hn and not _local_admin(mac):
            _add_leg(fused.setdefault(hn, {}), key, "fdb", ip)
        elif mac in single_macs:
            continue
        elif raw_hn or ips:
            single[key].append(raw_hn or ip or ips[0])
        else:
            unnamed[key] = unnamed.get(key, 0) + 1
    # documentation may enrich a live host's identity: an IPAM address
    # whose (canonicalized) hostname matches a host seen by a real observer
    # adds a leg on a network nothing can report — an isolated storage VLAN
    # has no ARP to learn from. Doc legs carry iface "ipam" and can promote
    # a one-legged sighting to a drawn multi-homed box; liveness still
    # comes only from observation, so IPAM alone never draws a host.
    ipam_legs: dict[str, list[tuple[str, str]]] = {}
    for r in conn.execute("SELECT hostname, ip, mac FROM ipam_addresses "
                          "WHERE hostname IS NOT NULL AND ip IS NOT NULL"):
        hn = host_of(r["hostname"])
        # a documented gateway address, or a device-owned NIC, is never a
        # host's leg — the router wearing a per-VLAN hat, or the device itself
        if r["ip"].split("/")[0] in gw_ips \
                or (r["mac"] or "").lower() in mac_owner:
            continue
        key = rails.rail_of_ip(r["ip"])
        if key:
            ipam_legs.setdefault(hn, []).append((key, r["ip"]))
    for hn, by_rail in sorted(fused.items()):
        for key, ip in ipam_legs.get(hn, []):
            _add_leg(by_rail, key, "ipam", ip)
        if len(by_rail) >= 2:
            ordered = list(by_rail.values())
            hosts.append({"name": hn, "role": None, "legs": ordered,
                          "home": _home_rail(ordered, rails.rails)})
        else:
            single[next(iter(by_rail))].append(hn)
    for h in hosts:
        have = {l["rail"] for l in h["legs"]}
        for key, ip in ipam_legs.get(h["name"].lower(), []):
            if key not in have:
                have.add(key)
                h["legs"].append({"rail": key, "iface": "ipam", "ip": ip,
                                  "speed": 0})
    # a host known only by its addresses has no device page to open
    no_page = without_page(conn, [virt_name or "", *(h["name"] for h in hosts)])
    for h in hosts:
        h["page"] = h["name"] not in no_page

    # spanning boxes: a hypervisor's box covers every rail it or its guests
    # touch; an AP's covers its own addresses plus its clients'. A box with
    # no rail contact at all (nothing learned yet) stays off the map.
    hypervisors = []
    for hy in sorted(hyp_names):
        own = list(legs.get(hy, {}).values())
        span = ({l["rail"] for l in own} | set(hyp_groups[hy])
                | {l["rail"] for h in hyp_guests[hy] for l in h["legs"]})
        if span:
            hypervisors.append({
                "name": hy, "role": "hypervisor", "legs": own,
                "rails": sorted(span),
                "groups": {k: sorted(v) for k, v in hyp_groups[hy].items()},
                "guests": hyp_guests[hy],
                "off": sorted(hyp_off[hy]),
                "status": devices.get(hy, {}).get("status")})
    aps = []
    for ap in sorted(ap_names):
        own = list(legs.get(ap, {}).values())
        span = {l["rail"] for l in own} | set(ap_clients[ap])
        if span:
            aps.append({"name": ap, "role": "ap", "legs": own,
                        "rails": sorted(span),
                        "groups": {k: sorted(v) for k, v in ap_clients[ap].items()},
                        "status": devices.get(ap, {}).get("status")})

    # a rail earns its place by participating: a router routes it, a drawn
    # host has a leg on it, or single-homed hosts count against it. IPAM
    # alone can't put a network on the map — supernets, aggregates, and
    # VLANs nothing claims are /vlans material, where documentation vs
    # reality is the point.
    attached = {l["rail"] for h in hosts for l in h["legs"]}
    for box in hypervisors + aps:
        attached |= set(box["rails"])
    live = {k: r for k, r in rails.rails.items()
            if r["routed"] or single.get(k) or k in attached}
    for k in wan_rails:                     # the way out always draws
        live.setdefault(k, rails.rails[k])
    for t in tunnels:                       # so does the far side of a tunnel
        for k in t["rails"]:
            live.setdefault(k, rails.rails[k])

    # spanning boxes pull their rails together harder than a two-legged
    # host does — a hypervisor covering scattered rails stretches across
    # the whole picture, so its adjacency is worth more
    pullers = hosts + [
        {"legs": [{"rail": k} for k in b["rails"]], "weight": 3}
        for b in hypervisors + aps] + [
        {"legs": [{"rail": k} for k in rt["rails"]], "weight": 2}
        for rt in routers]
    order = order_rails(live, pullers, declared=getattr(
        settings, "routed_order", ()) or ())
    pos = {k: i for i, k in enumerate(order)}

    # the routing tier (#50): routers with a free lane between their spans
    # share a column (a box's name row takes that lane's room); the rest —
    # an HA pair, a core router behind the edge firewall — take successive
    # columns toward the internet, and a router holding a default route
    # stands last, beside its cloud. A span covers what the drawn box does:
    # the lanes the router routes and its uplink's (#227). A lane runs to
    # the furthest router on it, passing the nearer ones.
    default_devs = {d["device"] for d in defaults}
    columns: list[list[tuple[int, int]]] = []
    for rt in sorted(routers, key=lambda rt: (rt["name"] in default_devs, rt["name"])):
        rt["default"] = rt["name"] in default_devs
        drawn = rt["rails"] + ([rt["uplink"]["rail"]] if rt["uplink"] else [])
        ps = [pos[k] for k in drawn if k in pos]
        span = (min(ps), max(ps)) if ps else None
        c = len(columns) - 1 if rt["default"] and columns else 0
        while span and c < len(columns) and any(
                not (span[1] + 1 < a or span[0] - 1 > b) for a, b in columns[c]):
            c += 1
        while len(columns) <= c:
            columns.append([])
        if span:
            columns[c].append(span)
        rt["col"] = c
    for h in hosts:
        h["legs"].sort(key=lambda l: pos.get(l["rail"], 0))
    hosts.sort(key=lambda h: pos.get(h["home"], 0))
    rows = assign_rows(hosts, pos)
    for h, row in zip(hosts, rows):
        h["row"] = row
    for boxes in (hypervisors, aps):
        for b in boxes:
            b["rails"].sort(key=lambda k: pos.get(k, 0))
            b["legs"].sort(key=lambda l: pos.get(l["rail"], 0))
            for h in b.get("guests", ()):
                h["legs"].sort(key=lambda l: pos.get(l["rail"], 0))
        for b in boxes:
            b.setdefault("guests", [])
            b["guests"].sort(key=lambda h: pos.get(h["home"], 0))
        spans = assign_rows(
            [{"legs": [{"rail": k} for k in b["rails"]]} for b in boxes], pos)
        for b, row in zip(boxes, spans):
            b["row"] = row

    via_tunnel: dict[str, list[str]] = {}
    for t in tunnels:
        for k in t["rails"]:
            via_tunnel.setdefault(k, []).append(t["name"])
    pg_vids = {f"v{r['vid']}" for r in conn.execute(
        "SELECT DISTINCT vid FROM vnic_vlans WHERE vid NOT IN (0, 4095)")}
    # a switch carrying the VLAN on a port or in its VLAN table is switch
    # evidence even when the vlans row itself came from IPAM
    sw_vids = {f"v{r['vid']}" for r in conn.execute(
        "SELECT vid FROM port_vlans UNION SELECT vid FROM device_vlans")}
    exits: dict[str, list[str]] = {}
    for d in defaults:
        if d["rail"]:
            exits.setdefault(d["rail"], []).extend(_exit_addresses(conn, d))
    out_rails = []
    for k in order:
        r = live[k]
        names = single.get(k, [])
        classes = {_OWN_EVIDENCE.get(s) or _EVIDENCE.get(kinds.kind(s), "other")
                   for s in r["sources"]}
        if r["routed"]:
            classes.add("firewall")
        if k in sw_vids:
            classes.add("switch")
        if k in pg_vids:
            classes.add("hypervisor")
        # address families the network carries, from its subnets — what
        # the protocol view paints (a VLAN with no subnet has none). A
        # carrier's also come from the addresses on the exit interface: an
        # IPv6 /128 there names no subnet (#800)
        fams = sorted({6 if ":" in c else 4
                       for c in [*r["subnets"], *exits.get(k, ())]})
        out_rails.append({**r, "sources": sorted(r["sources"]),
                          "gateway6": r.get("gateway6"), "families": fams,
                          "evidence": [c for c in _EVIDENCE_ORDER if c in classes],
                          "hosts": len(names), "host_names": sorted(names),
                          "unnamed": unnamed.get(k, 0),
                          "wan": k in wan_rails,
                          "via_tunnel": via_tunnel.get(k, [])})
    return {
        "rails": out_rails,
        "routers": routers,
        "default": default,
        "defaults": defaults,
        "gateways": gws,
        "hosts": hosts,
        "hypervisors": hypervisors,
        "virt_platform": platforms[0] if len(platforms) == 1 else None,
        "virt_name": virt_name,
        "virt_page": bool(virt_name) and virt_name not in no_page,
        "aps": aps,
        "tunnels": tunnels,
        "peak_ready": bool(peak_of),
        "wan_names": list(getattr(settings, "wan_names", ()) or ()),
    }


def _learned_vlans(conn: sqlite3.Connection) -> dict[str, set[int]]:
    """The VLANs that switches learn each MAC in now: the VLAN the entry
    names, if the platform reports it, else the port's only VLAN if it's
    untagged there (a trunk is ambiguous). Entries on a down or mirror port,
    or from a switch that is down or stale, say nothing about now, nor does
    an entry that the switch stopped reporting (aged, #429)."""
    here = {r["name"] for r in conn.execute(
        "SELECT name, status, last_seen FROM devices") if not device_gone(r)}
    residue = residue_ports(conn)
    access = {(r["device"], r["interface"]): r["vid"] for r in conn.execute(
        "SELECT device, interface, MIN(vid) AS vid FROM port_vlans "
        "GROUP BY device, interface HAVING COUNT(*) = 1 AND MAX(tagged) = 0")}
    out: dict[str, set[int]] = {}
    for r in conn.execute("SELECT device, interface, mac, vlan FROM fdb "
            "WHERE NOT aged"):
        port = (r["device"], r["interface"])
        vid = r["vlan"] or access.get(port)
        if vid and r["device"] in here and port not in residue:
            out.setdefault(r["mac"].lower(), set()).add(vid)
    return out


def _exit_addresses(conn: sqlite3.Connection, default: dict) -> list[str]:
    """The addresses on a default route's exit interface, for the protocol
    view. A link-local one says nothing about the uplink's network. With
    none recorded, the next hop shows which family the uplink carries."""
    row = conn.execute(
        "SELECT i.ip, i.ip6 FROM interfaces i JOIN devices d ON d.id = i.device_id "
        "WHERE d.name = ? AND i.name = ?",
        (default["device"], default["interface"] or "")).fetchone()
    ips = [ip for ip in (row or ())
           if ip and (a := _addr(ip)) is not None and not a.is_link_local]
    return ips or ([default["gateway"]] if default["gateway"] else [])


def drawn_names(graph: dict) -> set[str]:
    """Every label the routed view draws for a device or host, from
    `build_routed_graph`'s result: routers, host boxes, the ×N chips on
    each rail, the hypervisor and AP boxes, and their guests and clients.
    A chip or client label is what the page prints (a hostname, else an
    address), so callers match against names and addresses alike."""
    names: set[str] = set()
    names.update(r["name"] for r in graph.get("routers", ()))
    names.update(h["name"] for h in graph.get("hosts", ()))
    for rail in graph.get("rails", ()):
        names.update(rail.get("host_names", ()))
    for box in [*graph.get("hypervisors", ()), *graph.get("aps", ())]:
        names.add(box["name"])
        names.update(h["name"] for h in box.get("guests", ()))
        for group in box.get("groups", {}).values():
            names.update(group)
    return names


def _add_leg(by_rail: dict[str, dict], key: str, iface: str,
             ip: str | None) -> None:
    """Record a sighting on a rail. One leg per network per host, but a
    second address on the same network (a bond and a trunk sub-interface
    both on mgmt, say) rides the leg as an extra address for the tooltip."""
    leg = by_rail.get(key)
    if leg is None:
        by_rail[key] = {"rail": key, "iface": iface, "ip": ip, "speed": 0}
    elif ip and ip != leg.get("ip"):
        if leg.get("ip") is None:
            leg["ip"] = ip
        else:
            leg.setdefault("ips", [leg["ip"]])
            if ip not in leg["ips"]:
                leg["ips"].append(ip)


def _home_rail(legs: list[dict], rails: dict[str, dict]) -> str:
    """The home rail: fastest interface's network, ties broken by highest
    VLAN id, then first-seen. Chosen over 'the mgmt interface' because mgmt
    legs share one VLAN and would stack every box on the same rail."""
    def score(i_leg):
        i, leg = i_leg
        vid = rails[leg["rail"]].get("vid") or -1
        return (-(leg["speed"] or 0), -vid, i)
    return min(enumerate(legs), key=score)[1]["rail"]


def rail_names(rails: dict[str, dict]) -> dict[str, str]:
    """What an entry of the declared order can call each rail: its VLAN id or
    its name, lowercase."""
    by_name = {}
    for k, r in rails.items():
        by_name[str(r.get("vid"))] = k
        if r.get("name"):
            by_name[r["name"].lower()] = k
    return by_name


def order_rails(rails: dict[str, dict], hosts: list[dict],
                declared: tuple[str, ...] = ()) -> list[str]:
    """Left-to-right rail order: VLAN-number order by default, then a greedy
    adjacent-swap pass pulls a multi-homed host's networks together to
    shorten its attachment lines. Deterministic. A PATCHBAY_ROUTED_ORDER
    declaration pins named rails to the front, in the declared order."""
    def base_key(k: str):
        vid = rails[k].get("vid")
        return (0, vid) if vid is not None else (1, rails[k]["name"])
    order = sorted(rails, key=base_key)

    def cost(o: list[str]) -> int:
        pos = {k: i for i, k in enumerate(o)}
        total = 0
        for h in hosts:
            ps = [pos[l["rail"]] for l in h["legs"] if l["rail"] in pos]
            if len(ps) > 1:
                total += h.get("weight", 1) * (max(ps) - min(ps))
        return total

    improved = True
    guard = 0
    while improved and guard < 50:
        improved, guard = False, guard + 1
        for i in range(len(order) - 1):
            cand = order[:i] + [order[i + 1], order[i]] + order[i + 2:]
            if cost(cand) < cost(order):
                order = cand
                improved = True

    if declared:
        by_name = rail_names(rails)
        pinned = [by_name[d.strip().lower()] for d in declared
                  if d.strip().lower() in by_name]
        rest = [k for k in order if k not in pinned]
        order = pinned + rest
    return order


def assign_rows(hosts: list[dict], pos: dict[str, int]) -> list[int]:
    """Give each host box a row so that no two hosts whose attachment spans
    overlap share one — greedy interval coloring, stable for stable input."""
    spans = []
    for h in hosts:
        ps = [pos.get(l["rail"], 0) for l in h["legs"]]
        spans.append((min(ps), max(ps)))
    rows: list[int] = []
    row_end: list[int] = []          # rightmost occupied position per row
    for lo, hi in spans:
        for i, end in enumerate(row_end):
            if end < lo:
                row_end[i] = hi
                rows.append(i)
                break
        else:
            row_end.append(hi)
            rows.append(len(row_end) - 1)
    return rows
