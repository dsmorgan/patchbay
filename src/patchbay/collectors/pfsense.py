"""pfSense collector: interfaces and their networks, gateway health, VPN
tunnels, ARP, DHCP leases and static mappings.

Auth: x-api-key header (the API key from the pfSense REST API package).
A 403 on any endpoint is logged and skipped; partial grants degrade
gracefully rather than failing the whole poll.
"""

from __future__ import annotations

import ipaddress
import json
import sqlite3
from collections import Counter
from typing import Any, Callable, Iterable

import httpx

from ..config import Settings
from .. import db, limits, source_kinds
from ..sources import SOURCES
from ..words import counted
from . import listing, register, type_listing

NAME = "pfsense"

# Interface name prefixes that indicate VPN tunnels — not physical connections
# and not useful for topology. Their gateways count like any other.
_TUNNEL_PREFIXES = ("tun", "ovpn", "gif", "gre", "ipsec")

# Interface types reported by pfSense REST API that are VPN/virtual only
_TUNNEL_TYPES = {"wireguard", "openvpn", "ipsec", "gif", "gre"}


_MEDIA_SPEED: list[tuple[str, int]] = [
    ("100gbase", 100_000_000_000),
    ("40gbase",   40_000_000_000),
    ("25gbase",   25_000_000_000),
    ("10gbase",   10_000_000_000),
    ("10g",       10_000_000_000),
    ("2500base",   2_500_000_000),
    ("2.5gbase",   2_500_000_000),
    ("1000base",   1_000_000_000),
    ("100base",      100_000_000),
    ("10base",        10_000_000),
]


def _parse_media_speed(media: str | None) -> int | None:
    if not media:
        return None
    m = media.lower()
    for prefix, bps in _MEDIA_SPEED:
        if prefix in m:
            return bps
    return None


def _is_tunnel(iface_id: str, iface_type: str | None = None) -> bool:
    name = iface_id.lower()
    return (
        name.startswith(_TUNNEL_PREFIXES)
        or (iface_type or "").lower() in _TUNNEL_TYPES
    )


def _dicts(rows: Any) -> list[dict]:
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _is_ip(text: Any) -> bool:
    try:
        ipaddress.ip_address(str(text or "").split("%")[0])
        return True
    except ValueError:
        return False


def _address(address: Any, prefix: Any) -> str | None:
    """An interface's address with its prefix, as OPNsense's collector stores
    it. pfSense gives the prefix as a length, or as a netmask. Without a usable
    one the address stands alone, and a word such as `dhcp` is no address."""
    address = str(address or "").split("%")[0]
    if not _is_ip(address):
        return None
    try:
        return ipaddress.ip_interface(f"{address}/{prefix}").with_prefixlen
    except ValueError:
        return address


def _bare(address: Any) -> str:
    return str(address or "").split("/")[0].split("%")[0].lower()


def _network(address: str | None) -> str | None:
    """The network that an interface address is in. One that is stored without
    its prefix, a host prefix, and a link-local address name none."""
    if not address or "/" not in address:
        return None
    i = ipaddress.ip_interface(address)
    if i.network.prefixlen == i.max_prefixlen or i.ip.is_link_local:
        return None
    return str(i.network)


# app_state: the name that a firewall set up by its address was given, as
# {"address": ..., "name": ...}
NAME_KEY = "pfsense_name"


def _device_name(conn: sqlite3.Connection, configured: str, hostname: Any,
                 own: set[str]) -> str:
    """The firewall's name. `configured` is the one from the address in
    Settings, and it stands unless that is an IP address: then a firewall that
    patchbay doesn't know yet gets its own hostname, for good. A later change of
    the hostname, or a poll that can't read it, doesn't make a second device.

    One that is stored by its address keeps that name. Its alerts, silences,
    pins, and history are kept by name, and so are the entries on Settings that
    someone made for it. `own` is the firewall's addresses: another box's name
    isn't taken, which matters because every new pfSense is called `pfSense`."""
    from ..normalize import canonical_name

    if not _is_ip(configured):
        return configured
    try:
        given = json.loads(db.get_state(conn, NAME_KEY) or "{}")
    except ValueError:
        given = {}
    if isinstance(given, dict) and given.get("address") == configured and given.get("name"):
        return str(given["name"])
    name = canonical_name(hostname) if isinstance(hostname, str) else ""
    if not name or name == "localhost" or _is_ip(name):
        return configured
    if conn.execute("SELECT 1 FROM aliases WHERE ? IN (alias, canonical)",
                    (configured,)).fetchone():
        return configured
    for stored, mgmt_ip in conn.execute("SELECT name, mgmt_ip FROM devices"):
        if canonical_name(stored) == configured:
            return configured
        if canonical_name(stored) == name and _is_ip(mgmt_ip) and _bare(mgmt_ip) not in own:
            return configured
    db.set_state(conn, NAME_KEY, json.dumps({"address": configured, "name": name}))
    return name


def _gateway_status(gw: dict, own: bool) -> str | None:
    """A gateway's status in patchbay's words. pfrest answers "online", "down",
    "loss", or "unknown", which means no reading yet (an IPv6 gateway that is
    pending, say). A gateway with monitoring disabled is "online" too, but
    without a reading: pfrest answers null for pfSense's empty loss and delay
    (#243). A monitored one always has both, even if 0. `own` says that it
    monitors an address of the firewall itself, as pfSense does for a tunnel
    without a Monitor IP: that one always answers, so it says nothing."""
    raw = (gw.get("status") or "").lower()
    if raw == "online":
        read = any(gw.get(k) not in (None, "") for k in ("loss", "delay"))
        return "up" if read and not own else db.GATEWAY_UNMONITORED
    if raw == "down" and gw.get("substatus") == "force_down":
        return db.GATEWAY_FORCED_DOWN
    if raw in ("down", "loss"):
        return "down"
    return raw or None  # "unknown", "pending", etc. passed through


def _openvpn_rows(servers: list[dict], clients: list[dict]) -> list[dict]:
    """The OpenVPN tunnels (pfrest's OpenVPNServerStatus and
    OpenVPNClientStatus). A listed server is enabled, and has no status of its
    own. When its daemon doesn't answer, pfSense lists one connection with the
    common name [error]. A server for one site is listed without a connection
    while that site isn't connected. (pfrest leaves out a site's server with a
    shared key, or with a tunnel network of /30 or smaller.)"""
    rows = []
    for i, s in enumerate(servers):
        conns = _dicts(s.get("conns"))
        real = [c for c in conns if c.get("common_name") != "[error]"]
        rows.append({
            "name": s.get("name") or f"openvpn {i}", "id": s.get("mgmt") or f"server {i}",
            "status": ("down" if len(real) < len(conns)
                       or (s.get("mode") == "p2p_tls" and not conns) else "up"),
            "detail": counted(len(real), "client") if real else None})
    for i, c in enumerate(clients):
        # such as "reconnecting; ping-restart"
        raw = str(c.get("status") or "").lower().split(";")[0].strip()
        rows.append({
            "name": c.get("name") or f"openvpn client {i}", "id": c.get("mgmt") or f"client {i}",
            "peer": c.get("remote_host") or None,
            "status": "up" if raw in ("up", "connected") else raw or None})
    # a server and a client can have one description
    count = Counter(r["name"] for r in rows)
    return [{**{k: v for k, v in r.items() if k != "id"},
             "name": f"{r['name']} ({r['id']})" if count[r["name"]] > 1 else r["name"]}
            for r in rows]


def _ipsec_rows(sas: list[dict]) -> list[dict]:
    """The IPsec tunnels (pfrest's IPsecSAStatus). A connection has two SAs
    while it renews its keys, and a mobile one has one for each client, so they
    fold into one tunnel, which is up when one of them is established."""
    out: dict[str, dict] = {}
    for i, sa in enumerate(sas):
        name = str(sa.get("con_id") or f"ipsec {i}")
        state = str(sa.get("state") or "").lower()
        row = {"name": name, "peer": sa.get("remote_host") or None,
               "status": "up" if state == "established" else (state or None),
               "detail": f"IKEv{sa['version']}" if sa.get("version") else None}
        if name not in out or (row["status"] == "up" and out[name]["status"] != "up"):
            out[name] = row
    return list(out.values())


_DEFAULTS = (("ipv4", "0.0.0.0/0", "defaultgw4", "gateway"),
             ("ipv6", "::/0", "defaultgw6", "gatewayv6"))


def _default_routes(conn: sqlite3.Connection, device: str, default: Any,
                    gateways: list[dict] | None, uplinks: list[dict] | None,
                    port_of: Callable[[dict], str | None]) -> list[dict]:
    """The way out for each IP version, which the maps draw the internet at.
    pfrest has no routing table, so this is the default gateway that pfSense
    names, on the interface it is on. When it names none (`automatic`), or one
    that isn't listed (a gateway group), the only interface with a gateway is
    the way out, and with several nothing is guessed. A tunnel is no way out.

    `gateways` and `uplinks` are None when their request was refused, and
    `default` is then no dict. What was refused counts only if it decides: with
    one interface to choose, that is the way out, and otherwise the stored
    route of that IP version stays."""
    out = []
    for proto, dest, setting, hop in _DEFAULTS:
        name = default.get(setting) if isinstance(default, dict) else None
        known = uplinks is not None and name is not None
        found = [u for u in uplinks or [] if u[hop]]
        if name == "-":     # "None" in pfSense
            found = []
        elif name:
            known = known and gateways is not None
            if gw := next((g for g in gateways or [] if g.get("name") == name), None):
                found = [u for u in found if u["name"] == port_of(gw)]
        if len(found) == 1:
            out.append({"device": device, "destination": "default", "proto": proto,
                        "gateway": found[0][hop], "interface": found[0]["name"]})
        elif not known:
            out += [{"device": device, "destination": "default", "proto": proto,
                     "gateway": r[0], "interface": r[1]} for r in conn.execute(
                         "SELECT gateway, interface FROM routes WHERE source = ? "
                         "AND destination = ? AND proto = ? LIMIT 1", (NAME, dest, proto))]
    return out


def _next_hops(routes: list[dict], default: Any, gateways: list[dict],
               port_of: Callable[[dict], str | None]) -> dict[str, str]:
    """The address of each default gateway, by its name. pfrest gives only the
    address that a gateway monitors, which can be any host on the internet, and
    the Routed map finds a route's gateway by its address."""
    out = {}
    for r in routes:
        setting = next(d[2] for d in _DEFAULTS if d[0] == r["proto"])
        name = default.get(setting) if isinstance(default, dict) else None
        here = [g for g in gateways if g.get("name") and port_of(g) == r["interface"]
                and (":" in str(g.get("srcip"))) == (r["proto"] == "ipv6")]
        here = [g for g in here if g["name"] == name] or here
        if len(here) == 1 and r["gateway"]:
            out[here[0]["name"]] = r["gateway"]
    return out


def _save_clients(conn: sqlite3.Connection, statics: list[tuple], leases: list[tuple],
                  arp: list[tuple]) -> int:
    """Save each MAC as one endpoint, and every address of it as a sighting.
    Each row is (mac, ip, hostname). A client can have a static mapping and
    still use an earlier lease: the address that the ARP table shows is the one
    it has. Its DHCP name goes before reverse DNS's."""
    seen: dict[str, dict[str, str | None]] = {}
    for mac, ip, name in arp:
        seen.setdefault(mac, {})[ip] = name
    claims: dict[str, list[tuple]] = {}
    for mac, ip, name in (*leases, *statics):
        claims.setdefault(mac, []).append((ip, name))
    for mac in {**claims, **seen}:
        here, mine = seen.get(mac, {}), claims.get(mac, [])
        wanted = [ip for ip, _ in mine if ip]
        ip = next((i for i in wanted if i in here), None) or (
            list(here)[-1] if here else next(iter(wanted), None))
        db.upsert_endpoint(conn, mac=mac, source=NAME, ip=ip, hostname=next(
            (n for _, n in mine if n), None) or here.get(ip))
    db.save_sightings(conn, source=NAME, kind="static", rows=statics)
    db.save_sightings(conn, source=NAME, kind="lease", rows=leases)
    db.save_sightings(conn, source=NAME, kind="arp", rows=[r[:2] for r in arp])
    return len({**claims, **seen})


class PfsenseCollector:
    name = NAME
    kind = source_kinds.FIREWALL
    title = SOURCES[NAME].title

    def configured(self, settings: Settings) -> bool:
        return bool(settings.pfsense_host and settings.pfsense_api_key)

    def collect(self, settings: Settings, conn: sqlite3.Connection) -> str:
        host = settings.pfsense_host
        base = host.rstrip("/") if "://" in host else f"https://{host}"
        headers = {
            "x-api-key": settings.pfsense_api_key,
            "Content-Type": "application/json",
        }
        notes: list[str] = []
        lost = False

        def get(path: str, optional: bool = False) -> Any | None:
            """An optional request never fails the poll: an older package or a
            key with fewer rights gives less, and the last good rows stay."""
            nonlocal lost
            if optional and lost:
                return None
            try:
                r = client.get(f"{base}/{path}", headers=headers)
            except httpx.RequestError as e:
                if not optional:
                    raise
                lost = True     # don't wait again for each of the others
                notes.append(f"{path}: {type(e).__name__}, skipped the requests after it")
                return None
            if r.status_code == 403:
                notes.append(f"{path}: 403 (grant 'REST API - /{path} GET')")
                return None
            if r.status_code == 404:
                # a core endpoint that 404s means the pfrest package is
                # missing or too old — say so instead of a healthy-looking
                # zero. The others came with later versions of the package,
                # and answer an empty list for a feature that is off.
                why = ("pfrest too old?" if optional
                       else "pfrest package missing or outdated?")
                notes.append(f"{path}: 404 ({why})")
                return None
            if optional and r.status_code >= 400 and r.status_code != 401:
                notes.append(f"{path}: {r.status_code}")
                return None
            r.raise_for_status()
            try:
                data = r.json()
            except ValueError:
                if not optional:
                    raise
                notes.append(f"{path}: not JSON")
                return None
            # pfSense REST API v2 wraps responses in {"data": ..., "code": 200}
            if isinstance(data, dict) and "data" in data:
                return data["data"]
            return data

        # every request before the first write, in the order the notes
        # read: the caller's transaction holds SQLite's write lock from the
        # first write until it commits (#109). ARP is last: pfSense looks up
        # each address in DNS for it, which can take long
        with limits.poll_client(settings, NAME, timeout=20) as client:
            iface_status_raw = get("api/v2/status/interfaces") or []
            iface_cfg = get("api/v2/interfaces") or []
            gw_status = get("api/v2/status/gateways")
            dhcp_servers = get("api/v2/services/dhcp_servers") or []
            version = get("api/v2/system/version", optional=True)
            hostname = get("api/v2/system/hostname", optional=True)
            default_gw = get("api/v2/routing/gateway/default", optional=True)
            ovpn_servers = get("api/v2/status/openvpn/servers", optional=True)
            ovpn_clients = get("api/v2/status/openvpn/clients", optional=True)
            ipsec = get("api/v2/status/ipsec/sas", optional=True)
            leases = get("api/v2/status/dhcp_server/leases", optional=True)
            arp = get("api/v2/diagnostics/arp_table", optional=True)
        # the two listings a replace-all refresh below trusts: a truthy
        # answer that isn't a list must not reach those deletes (#207)
        iface_cfg = listing(iface_cfg, "api/v2/interfaces", notes)
        gw_raw = gw_status   # any shape: the payload diagnoses a change
        gw_known = isinstance(gw_status, list)
        gw_status = listing(gw_status, "api/v2/status/gateways", notes)

        iface_cfg, gw_status = _dicts(iface_cfg), _dicts(gw_status)

        # Build live-status index keyed by BSD interface name.
        # Status endpoint uses "hwif" for BSD name (igc4), "name" for logical
        # name (wan). Index by both so config-side lookup by BSD name hits.
        iface_status: dict[str, dict] = {}
        for i in _dicts(iface_status_raw):
            for key_field in ("hwif", "if", "name"):
                key = i.get(key_field)
                if key and key not in iface_status:
                    iface_status[key] = i
        # the firewall's own addresses, and the interface each one is on
        own: dict[str, str] = {}
        own_ports: set[tuple[str, str]] = set()
        for iface in iface_cfg:
            iface_id = iface.get("if") or iface.get("id")
            live = iface_status.get(iface_id) or iface_status.get(iface.get("id")) or {}
            for row in (live, iface):
                for field in ("ipaddr", "ipaddrv6", "linklocal"):
                    if iface_id and _is_ip(row.get(field)):
                        own.setdefault(_bare(row[field]), iface_id)
                        own_ports.add((_bare(row[field]), iface_id))

        def port_of(address: Any) -> str | None:
            """The interface that has this address of the firewall. Several can
            have one link-local address, which then names its own (%igc0)."""
            zone = str(address or "").partition("%")[2]
            return zone if zone in own.values() else own.get(_bare(address))

        def gateway_port(gw: dict) -> str | None:
            """pfrest names no interface here, but srcip is that one's address."""
            return gw.get("interface") or gw.get("friendlyiface") or port_of(gw.get("srcip"))

        def is_own(address: Any, gw: dict) -> bool:
            """Whether this is the firewall's own address. A router next to it
            can have the link-local address that it has on another interface."""
            zone, bare = str(address or "").partition("%")[2], _bare(address)
            if not bare:
                return False
            return bare == _bare(gw.get("srcip")) or (
                (bare, zone) in own_ports if zone else
                bare in own and not ipaddress.ip_address(bare).is_link_local)

        # the write phase: no network I/O from here on
        from ..normalize import host_device_name
        from urllib.parse import urlsplit
        _hostname = urlsplit(base).hostname or base
        dev_name = _device_name(
            conn, host_device_name(base),
            hostname.get("hostname") if isinstance(hostname, dict) else None,
            {*own, _bare(_hostname)})
        # the first-octet name an address-configured pfSense had before #98
        from ..normalize import first_label_of_host, retire_source_names
        retire_source_names(conn, NAME, {first_label_of_host(base): {dev_name}})

        release = version.get("version") if isinstance(version, dict) else None
        dev_id = db.upsert_device(
            conn, name=dev_name, source=NAME, role="firewall", status="up",
            vendor="pfSense",
            os=(f"pfsense {str(release).removesuffix('-RELEASE')}" if release else None),
            mgmt_ip=_hostname,
        )

        if iface_status_raw:
            db.save_raw(conn, source=NAME, endpoint="status/interfaces",
                        payload=iface_status_raw)

        vlan_rows: list[tuple] = []
        networks: list[dict] = []
        uplinks: list[dict] = []
        wg_ports: set[str] = set()

        n_ifaces = 0
        for iface in iface_cfg:
            iface_id = iface.get("if") or iface.get("id")
            if not iface_id:
                continue
            if _is_tunnel(iface_id, iface.get("type")):
                if str(iface.get("type")).lower() == "wireguard":
                    wg_ports.add(iface_id)
                continue
            live = iface_status.get(iface_id) or iface_status.get(iface.get("id")) or {}

            # MAC: status endpoint may use "macaddr" or "mac"
            mac = (live.get("macaddr") or live.get("mac")
                   or iface.get("mac") or "").lower() or None

            # Oper status: "up" / "no carrier" / "down" → up/down/None
            raw_oper = (live.get("status") or "").lower()
            if raw_oper in ("up", "active", "running", "associated"):
                oper_status = "up"
            elif raw_oper in ("no carrier", "down"):
                oper_status = "down"
            else:
                oper_status = raw_oper or None

            # Admin status from config enable flag
            enabled = iface.get("enable")
            admin_status = ("up" if enabled else "down") if enabled is not None else None

            # Speed from media string ("1000baseT <full-duplex>")
            speed_bps = _parse_media_speed(live.get("media"))

            # IP — the config has a word such as dhcp or track6 where the
            # address isn't static, and the live status has the address
            ip = (_address(iface.get("ipaddr"), iface.get("subnet"))
                  or _address(live.get("ipaddr"), live.get("subnet")))
            ip6 = (_address(live.get("ipaddrv6"), live.get("subnetv6"))
                   or _address(iface.get("ipaddrv6"), iface.get("subnetv6")))

            db.upsert_interface(
                conn, device_id=dev_id, name=iface_id, source=NAME,
                oper_status=oper_status,
                admin_status=admin_status,
                mac=mac,
                description=iface.get("descr") or None,
                ip=ip,
                ip6=ip6,
                speed_bps=speed_bps,
            )

            vid = None
            # VLAN sub-interfaces: write port_vlans so 802.1Q column populates.
            # igc0.20 → vid=20 untagged (the firewall strips the tag outbound).
            if "." in iface_id:
                try:
                    if (tag := int(iface_id.rsplit(".", 1)[-1])) > 0:
                        vid = tag
                        vlan_rows.append((dev_name, iface_id, vid))
                except ValueError:
                    pass
            n_ifaces += 1

            # an interface with a gateway, or whose address someone else gives
            # it, is the internet side: its network is the carrier's (#171)
            hops = {k: live.get(k) or None for k in ("gateway", "gatewayv6")}
            if any(hops.values()):
                uplinks.append({"name": iface_id, **hops})
            outside = (any(hops.values()) or iface.get("gateway") or iface.get("gatewayv6")
                       or (iface.get("ipaddr") and not _is_ip(iface["ipaddr"])))
            if not outside and enabled is not False:
                networks += [{"cidr": net, "vlan": vid, "description": iface.get("descr")}
                             for net in (_network(ip), _network(ip6)) if net]

        # A VLAN sub-interface removed from pfSense leaves the model too.
        # Guarded on a non-empty interfaces listing: a 403 or empty body must
        # keep last good data, never wipe it.
        db.save_port_vlans(conn, source=NAME, rows=vlan_rows if iface_cfg else None)
        # its networks, so that the Routed map has them without IPAM. Only the
        # live status has every address, so without it the last ones stay
        db.save_subnets(conn, source=NAME,
                        rows=networks if iface_cfg and iface_status else None)
        routes = _default_routes(conn, dev_name, default_gw, gw_status if gw_known else None,
                                 uplinks if iface_cfg and iface_status else None, gateway_port)
        db.save_routes(conn, source=NAME, rows=routes)
        db.drop_tunnel_ports(conn, source=NAME, device=dev_name, prefixes=_TUNNEL_PREFIXES)

        # Gateway health — fetched first, pruned only on a real listing:
        # deleting before the GET meant a 403 or empty body emptied the
        # gateways table for a full poll cycle.
        if gw_raw:
            db.save_raw(conn, source=NAME, endpoint="status/gateways", payload=gw_raw)
        # Every gateway counts, a tunnel's too, as on OPNsense. pfrest's
        # status of a WireGuard tunnel only says that its interface is on, so
        # that one's gateway is also the tunnel's health (#42). OpenVPN and
        # IPsec have real status endpoints below.
        hops = _next_hops(routes, default_gw, gw_status, gateway_port)
        wg_rows: list[dict] = []
        gateways: list[dict] = []
        for gw in gw_status:
            gw_name = gw.get("name")
            if not gw_name:
                continue
            watched = gw.get("monitorip")
            own_watched = _is_ip(watched) and is_own(watched, gw)
            # without a far end to monitor, pfSense gives its own address,
            # and "none" when it has none: neither is the gateway's
            far = watched if _is_ip(watched) and not own_watched else None
            status = _gateway_status(gw, own_watched)
            read = {} if status == db.GATEWAY_UNMONITORED else gw
            gateways.append({
                "name": gw_name, "address": hops.get(gw_name) or far, "status": status,
                "loss": read.get("loss"),
                # delay is latency; stddev is jitter, only a fallback
                "delay": (read.get("delay") if read.get("delay") is not None
                          else read.get("stddev"))})
            port = gateway_port(gw)
            if (port in wg_ports or port.lower().startswith(("wg", "tun_wg"))) if port else (
                    "WG" in gw_name.upper()
                    and gw_name.upper().endswith(("_VPNV4", "_VPNV6", "_VPN", "_GW"))):
                wg_rows.append({
                    "name": gw_name, "peer": far, "interface": port,
                    "status": "down" if status == db.GATEWAY_FORCED_DOWN else status,
                    "detail": (f"loss {read['loss']}"
                               if read.get("loss") not in (None, "", 0, "0.0%", "0%")
                               else None)})
        db.save_gateways(conn, source=NAME, device=dev_name,
                         rows=gateways if gw_status else None)

        # VPN tunnels (#42): each type's rows land only when its own
        # signal actually answered — a 403/404 (get() returns None), or
        # an answer that isn't a list (#220), keeps last good data.
        # Tunnel *interfaces* stay excluded above.
        if gw_status:
            db.save_tunnels(conn, device=dev_name, source=NAME,
                            type_="wireguard", rows=wg_rows)

        # OpenVPN has two listings for one type, so it needs both
        servers = type_listing(ovpn_servers, "api/v2/status/openvpn/servers", notes)
        clients = type_listing(ovpn_clients, "api/v2/status/openvpn/clients", notes)
        if servers is not None and clients is not None:
            db.save_tunnels(conn, device=dev_name, source=NAME, type_="openvpn",
                            rows=_openvpn_rows(_dicts(servers), _dicts(clients)))
        sas = type_listing(ipsec, "api/v2/status/ipsec/sas", notes)
        if sas is not None:
            db.save_tunnels(conn, device=dev_name, source=NAME, type_="ipsec",
                            rows=_ipsec_rows(_dicts(sas)))

        # the clients: static mappings, active leases, and the ARP table. A
        # refused listing only leaves out what it knows: these rows age out
        # by themselves
        def row(mac: Any, ip: Any, name: Any) -> Iterable[tuple]:
            mac = str(mac or "").strip().lower()
            if len(mac) == 17 and mac.count(":") == 5:      # not "(incomplete)"
                name = str(name or "").strip()
                yield mac, str(ip or "").strip() or None, (
                    None if name in ("", "?") or name.startswith("Z_") else name)

        if leases:
            db.save_raw(conn, source=NAME, endpoint="status/dhcp_server/leases", payload=leases)
        if arp:
            db.save_raw(conn, source=NAME, endpoint="diagnostics/arp_table", payload=arp)
        leases = _dicts(listing(leases, "api/v2/status/dhcp_server/leases", notes))
        arp = _dicts(listing(arp, "api/v2/diagnostics/arp_table", notes))
        mapped = [c for srv in _dicts(dhcp_servers) for sm in _dicts(srv.get("staticmap"))
                  for c in row(sm.get("mac"), sm.get("ipaddr"), sm.get("hostname"))]
        # the leases list each mapping again, for a key that can't read the servers
        known = {m[:2] for m in mapped}
        mapped += [c for l in leases if l.get("active_status") == "static"
                   for c in row(l.get("mac"), l.get("ip"), l.get("hostname"))
                   if c[:2] not in known]
        active = [c for l in leases if l.get("active_status") == "active"
                  for c in row(l.get("mac"), l.get("ip"), l.get("hostname"))]
        # a permanent entry is the firewall's own address, or a static one
        # that someone set: neither says that the host is there
        heard = [c for e in arp if not e.get("permanent")
                 for c in row(e.get("mac_address"), e.get("ip_address"),
                                 e.get("dnsresolve") or e.get("hostname")) if c[1]]
        n_endpoints = _save_clients(conn, mapped, active, heard)

        parts = [counted(n_ifaces, "interface"), "gateways"]
        if n_endpoints:
            parts.append(counted(n_endpoints, "client"))
        summary = "/".join(parts) + " polled"
        if notes:
            summary += f" ({'; '.join(notes)})"
        return summary


register(PfsenseCollector())
