"""OPNsense collector: interfaces, gateway health, ARP, NDP, and DHCP leases.

Auth: API key/secret (HTTP basic). ACLs are the GUI page privileges of the
API user; a 403 here names the missing privilege rather than failing the
whole poll, so partial grants degrade gracefully.
"""

from __future__ import annotations

import ipaddress
import re
import sqlite3
import time
from typing import Any, NamedTuple

from ..config import CONFIG_KEEP_DEFAULT, Settings
from .. import db, limits, source_kinds
from ..redact import redact_xml
from ..sources import SOURCES
from ..words import counted
from . import listing, register, type_listing

# --- firewall config history (#23) ------------------------------------------
# config.xml is pulled over the same API key as everything else (grant the
# key 'Diagnostics: Configuration History'). It carries live private keys, so the raw
# document is redacted BEFORE anything touches the database (redact.py: the
# content of every secret-bearing element is replaced with a short stamp of
# itself, keyed per install — a rotated key still shows as a change, but no
# secret is ever stored). Overzealous by design, same stance as the snapshot
# scrubber.

# the <revision> block updates on every save — its description/username are
# the change's metadata (lifted onto the revision row); its timestamp churn
# must not read as a config change or clutter the diffs
_REVISION_RE = re.compile(r"\s*<revision>.*?</revision>", re.S)


def prepare_config(raw: str, key: bytes | None = None
                   ) -> tuple[str, str | None, str | None]:
    """Redact secrets and strip revision noise from a raw config.xml.
    `key` is the install's stamp key (db.redaction_key); without one,
    secrets become a constant placeholder.
    Returns (stored text, change description, change author)."""
    msg = auth = None
    rev = _REVISION_RE.search(raw)
    if rev:  # only trust description/username found inside the revision block
        msg_m = re.search(r"<description>([^<]*)</description>", rev.group(0))
        auth_m = re.search(r"<username>([^<]*)</username>", rev.group(0))
        msg = (msg_m.group(1).strip() or None) if msg_m else None
        auth = (auth_m.group(1).strip() or None) if auth_m else None
    text, _ = redact_xml(_REVISION_RE.sub("", raw), key)
    return text, msg, auth


def save_config_revision(conn: sqlite3.Connection, device: str, raw: str,
                         keep: int | None = CONFIG_KEEP_DEFAULT) -> bool:
    """Store a new redacted revision if the config actually changed, then
    trim the device to its newest `keep` revisions (0 = unlimited,
    None = trim nothing).
    Returns True when a new revision was written."""
    text, msg, auth = prepare_config(raw, db.redaction_key(conn))
    return db.store_revision(conn, source=NAME, device=device, text=text, keep=keep,
                             message=msg, author=auth)


NAME = "opnsense"

_TUNNEL_PREFIXES = ("tun", "ovpn", "gif", "gre", "ipsec", "wg")

# interfaces/overview/export gives "up" or "down" from the interface flags,
# but passes ifconfig's own status word through whenever it isn't active or
# running: a NIC with no link reads "no carrier", even one that is admin
# down. Matched in any case, as pfSense's are. "associated" is a wireless
# one's. Any other word becomes "unknown" (db.OPER_STATUSES).
_OPER_STATUS = {"no carrier": "down", "active": "up", "running": "up", "associated": "up"}

# WireGuard has no session state: liveness is inferred from the latest
# handshake. Under traffic (or persistent keepalive) a healthy peer
# re-handshakes at least every ~2–3 minutes; older than this the tunnel is
# 'idle' — configured and possibly fine, just not provably alive.
WG_HANDSHAKE_FRESH = 5 * 60


def wg_status(last_handshake: float | None, now: float) -> str:
    if not last_handshake:          # 0 or None: never completed a handshake
        return "down"
    return "up" if now - last_handshake <= WG_HANDSHAKE_FRESH else "idle"


def _parse_line_rate(stats: dict) -> int | None:
    raw = stats.get("line rate", "")  # "1000000000 bit/s"
    try:
        return int(raw.split()[0]) if raw else None
    except (ValueError, IndexError):
        return None


# OPNsense's raw gateway statuses, in the words an English firewall shows
# (gateway_status.php); any other one is "Pending" there
GATEWAY_WORDS = {"none": "Online", "down": "Offline", "force_down": db.GATEWAY_FORCED_DOWN,
                 "delay": "Latency", "loss": "Packetloss", "delay+loss": "Latency, Packetloss"}


def _gateway_row(g: dict) -> tuple:
    """(address, status, loss, delay) of one gateway; OPNsense writes `~` for
    no value. The raw status `none` means no problem found: with a reading
    that's a healthy gateway, and without one nobody looked (#243). A
    monitored gateway without a reading is `down`. status_translated is in the
    firewall's language (#254), so it counts only when there's no raw status."""
    address, loss, delay = (None if g.get(k) == "~" else g.get(k)
                            for k in ("address", "loss", "delay"))
    raw = g.get("status")
    if raw == "none" and loss is None and delay is None:
        status = db.GATEWAY_UNMONITORED
    elif raw:
        status = GATEWAY_WORDS.get(raw, "Pending")
    else:
        status = g.get("status_translated")
    return address, status, loss, delay


def _cidr_list(value) -> str | None:
    """A peer's allowed-ips, as the API gives them (a comma- or space-
    separated string, or a list), stored as comma-separated CIDRs."""
    items = value if isinstance(value, list) else str(value or "").replace(",", " ").split()
    cidrs = [str(i).strip() for i in items if str(i).strip()]
    return ",".join(cidrs) or None


def base_and_name(host: str) -> tuple[str, str]:
    """API base and short device name from OPNSENSE_HOST, which is either a
    bare hostname (https assumed) or a scheme-prefixed URL for installations
    that don't terminate TLS on the management interface."""
    base = f"{host.rstrip('/')}/api" if "://" in host else f"https://{host}/api"
    from ..normalize import host_device_name
    return base, host_device_name(host)


class Privilege(NamedTuple):
    name: str                 # exact <name> from OPNsense's ACL.xml
    need: str                 # "Required", "Optional", or "Recommended"
    paths: tuple[str, ...]    # API path prefixes it unlocks (none for a flag)
    reads: str                # what patchbay gets from it, for the docs


# Every privilege the API user needs, in one list: the 403 hints below and
# the table in docs/configuration.md both come from it, and a test fails
# when the docs table and this list disagree (render it with
# privilege_table()). Names are copied exactly from the ACL.xml files of
# OPNsense core 26.1 and 26.7 (Dnsmasq included) and of the ISC DHCP plugin;
# each prefix sits under one of that privilege's URL patterns on those releases, except
# getArp, which is the pattern on 25.1 and earlier. Re-check them against
# upstream after a major OPNsense upgrade: ACL names have moved before.
# Never list an admin-equivalent privilege, such as one 26.7 marks
# <authority>unrestricted</authority>: "System: Firmware", "All pages", or
# "System: Configuration: Backups" ("Diagnostics: Backup / Restore" on 26.1).
PRIVILEGES: tuple[Privilege, ...] = (
    Privilege("Status: Interfaces", "Required",
              ("interfaces/overview/",),
              "Interfaces and VLAN sub-interfaces"),
    Privilege("System: Gateways", "Required",
              ("routes/gateway/status",),
              "Gateway health and status"),
    Privilege("Diagnostics: ARP Table", "Required",
              ("diagnostics/interface/get_arp", "diagnostics/interface/getArp"),
              "ARP table → endpoint MAC/IP mapping"),
    Privilege("Diagnostics: NDP Table", "Optional",
              ("diagnostics/interface/get_ndp", "diagnostics/interface/getNdp"),
              "NDP table → each host's IPv6 addresses, listed on the pages"),
    Privilege("Diagnostics: Routing tables", "Required",
              ("diagnostics/interface/get_routes",),
              "Route table → subnet reachability"),
    Privilege("Services: ISC DHCPv4: Leases", "Optional",
              ("dhcpv4/leases/",),
              "ISC DHCPv4 lease table → hostname/IP mapping"),
    Privilege("Services: Dnsmasq DNS/DHCP: Settings", "Optional",
              ("dnsmasq/leases/",),
              "Dnsmasq lease table → hostname/IP mapping (also allows changes)"),
    Privilege("VPN: WireGuard: Status", "Optional",
              ("wireguard/service/",),
              "WireGuard peers → tunnel objects with handshake-based health"),
    Privilege("Status: OpenVPN", "Optional",
              ("openvpn/service/",),
              "OpenVPN sessions → tunnel objects"),
    Privilege("Status: IPsec", "Optional",
              ("ipsec/sessions/",),
              "IPsec phase-1 SAs → tunnel objects"),
    Privilege("Diagnostics: Configuration History", "Optional",
              ("core/backup/",),
              "Firewall config history on /configs"),
    Privilege("System: Deny config write", "Recommended", (),
              "Nothing: refuses config changes made with this key"),
)

# the firmware read feeds only the version string, and the one privilege
# that unlocks it ("System: Firmware") is unrestricted, so a 403 there is
# expected on a least-privilege key and costs only the version
FIRMWARE_PATH = "core/firmware/info"

# path prefix → hint, so a 403 note names the exact thing to tick under
# System → Access instead of "the matching page privilege"
PRIV_HINT = {path: f"grant '{p.name}'" for p in PRIVILEGES for path in p.paths}


def privilege_table() -> str:
    """The privilege table for docs/configuration.md, as Markdown."""
    rows = ["| Privilege | Need | What patchbay reads |", "|---|---|---|"]
    rows += [f"| {p.name} | {p.need} | {p.reads} |" for p in PRIVILEGES]
    return "\n".join(rows)


def _forbidden_note(path: str) -> str:
    hint = next((v for k, v in PRIV_HINT.items() if path.startswith(k)),
                "grant the matching page privilege")
    return f"{path}: 403 ({hint})"


ISC_LEASE_ENDPOINT = "dhcpv4/leases/searchLease"   # ISC DHCPv4 plugin
DNSMASQ_LEASE_ENDPOINT = "dnsmasq/leases/search"  # Dnsmasq, in OPNsense core
LEASE_ENDPOINTS = (ISC_LEASE_ENDPOINT, DNSMASQ_LEASE_ENDPOINT)
# tolerate a few minutes of clock skew before calling a Dnsmasq lease expired
LEASE_EXPIRY_MARGIN_S = 300


def _lease_pages(get, endpoint: str) -> list[dict] | None:
    """Every row of one lease listing, or None when the endpoint is absent."""
    page, all_rows = 1, []
    while True:
        leases = get(f"{endpoint}?current={page}&rowCount=500", optional=True)
        if leases is None:
            return None if page == 1 else all_rows
        if not isinstance(leases, dict) or not isinstance(leases.get("rows"), list):
            # an endpoint that doesn't have this shape is no opinion, same as a 404
            return None if page == 1 else all_rows
        rows = leases["rows"]
        all_rows += rows
        total = leases.get("total")
        try:
            total_n = int(total) if total is not None else None
        except (TypeError, ValueError):
            total_n = None
        if (not rows or (total_n is not None and len(all_rows) >= total_n)
                or (total_n is None and len(rows) < 500)):
            return all_rows
        page += 1


def _lease_row(row: dict, endpoint: str) -> dict | None:
    """Map one backend's row to the ISC lease shape the write phase uses:
    mac, address, hostname, type (static/dynamic), state (active). ISC rows
    already have it. Dnsmasq uses hwaddr/address/lease_type/is_reserved, and
    reports an unnamed lease's hostname as `*`. A Dnsmasq row whose `expire`
    is in the past (with a small margin; 0 never expires) is skipped."""
    if endpoint.startswith("dhcpv4/"):
        mapped = dict(row)
    else:
        expire = row.get("expire")
        if expire not in (None, "", 0, "0"):
            try:
                expires_at = float(expire)
            except (TypeError, ValueError):
                expires_at = None
            if (expires_at is not None and expires_at > 0
                    and expires_at < time.time() - LEASE_EXPIRY_MARGIN_S):
                return None
        mac = row.get("hwaddr") or row.get("mac") or ""
        kind = str(row.get("lease_type") or row.get("type") or "").lower()
        reserved = row.get("is_reserved")
        # OPNsense 25.7 sends is_reserved as "0"/"1"
        static = (kind == "static"
                  or (reserved not in (None, False, [], "", 0, "0")))
        mapped = {
            "mac": str(mac).strip().lower() if mac else "",
            "address": row.get("address"),
            "hostname": row.get("hostname"),
            "type": "static" if static else "dynamic",
            "state": "active",
        }
    hostname = mapped.get("hostname")
    if isinstance(hostname, str):
        hostname = hostname.strip()
        mapped["hostname"] = None if hostname in ("", "*") else hostname
    return mapped


def _is_ipv6(address: Any) -> bool:
    try:
        return ipaddress.ip_address(str(address).strip()).version == 6
    except ValueError:
        return False


def _all_leases(get, endpoints: tuple[str, ...] = LEASE_ENDPOINTS,
                dnsmasq_macs: list[str] | None = None) -> list[dict]:
    """Every lease from each enabled backend, combined. ISC can still hold
    static mappings after a firewall moved to Dnsmasq, so asking both when
    both are enabled keeps the Dnsmasq leases visible. Dnsmasq also returns
    IPv6 rows, which are mapped too; the write phase keeps them off IPv4
    endpoint addresses. A missing endpoint is "no opinion", not a failed poll
    (endpoints are upsert-only here, so there is nothing to prune either way).
    The MAC of each Dnsmasq row, expired ones too, is added to
    `dnsmasq_macs`: the MACs whose IPv6 lease addresses this answer replaces."""
    leases: list[dict] = []
    for endpoint in endpoints:
        rows = _lease_pages(get, endpoint)
        if rows:
            for row in rows:
                if isinstance(row, dict):
                    if dnsmasq_macs is not None and endpoint == DNSMASQ_LEASE_ENDPOINT:
                        dnsmasq_macs.append(str(row.get("hwaddr") or row.get("mac") or ""))
                    mapped = _lease_row(row, endpoint)
                    if mapped is not None:
                        leases.append(mapped)
    return leases


def _ndp(get, refused: dict[str, list[str]]) -> list | dict | None:
    """The IPv6 neighbor (NDP) table, the IPv6 side of the ARP table (#579).
    Optional: a key without "Diagnostics: NDP Table" gets a 403, which
    leaves a note and no opinion; a firewall without the endpoint, no
    opinion. 25.1 and earlier name it in camel case."""
    rows = get("diagnostics/interface/get_ndp", optional=True)
    if rows is None and not refused.get("ndp"):
        rows = get("diagnostics/interface/getNdp", optional=True)
    return rows


class OpnsenseCollector:
    name = NAME
    kind = source_kinds.FIREWALL
    title = SOURCES[NAME].title

    def configured(self, settings: Settings) -> bool:
        return bool(settings.opnsense_host and settings.opnsense_api_key
                    and settings.opnsense_api_secret)

    def collect(self, settings: Settings, conn: sqlite3.Connection) -> str:
        host = settings.opnsense_host or ""
        base, short_name = base_and_name(host)
        auth = (settings.opnsense_api_key, settings.opnsense_api_secret)
        notes: list[str] = []
        # a refused endpoint's note, held until the write phase reaches that
        # endpoint's data, so the summary reads in the same order as before
        refused: dict[str, list[str]] = {}
        key = ""

        def get(path: str, optional: bool = False,
                quiet_403: bool = False) -> Any | None:
            r = client.get(f"{base}/{path}", auth=auth)
            if r.status_code == 403:
                if not quiet_403:
                    refused.setdefault(key, []).append(_forbidden_note(path))
                return None
            if optional and r.status_code in (400, 404):
                # an endpoint this OPNsense doesn't have (older release,
                # plugin not installed) — degrade to "no opinion", never
                # fail the whole poll over it
                return None
            r.raise_for_status()
            return r.json()

        def get_text(path: str) -> str | None:
            r = client.get(f"{base}/{path}", auth=auth)
            if r.status_code == 403:
                refused.setdefault(key, []).append(_forbidden_note(path))
                return None
            r.raise_for_status()
            return r.text

        # Every request before the first write: the caller's transaction
        # holds SQLite's write lock from then until it commits, and a
        # dozen API round trips inside it locked the UI out (#109).
        got: dict[str, Any] = {}
        dnsmasq_macs: list[str] = []
        lease_endpoints = tuple(
            endpoint for endpoint, enabled in (
                (ISC_LEASE_ENDPOINT, settings.opnsense_isc_leases),
                (DNSMASQ_LEASE_ENDPOINT, settings.opnsense_dnsmasq_leases),
            ) if enabled)
        with limits.poll_client(settings, NAME, timeout=20) as client:
            for key, fetch in (
                ("fw", lambda: get(FIRMWARE_PATH, optional=True,
                                   quiet_403=True)),
                ("ifaces", lambda: get("interfaces/overview/export")),
                ("gws", lambda: get("routes/gateway/status")),
                ("wg", lambda: get("wireguard/service/show", optional=True)),
                ("ovpn", lambda: get("openvpn/service/searchSessions", optional=True)),
                ("ipsec", lambda: get("ipsec/sessions/searchPhase1", optional=True)),
                ("arp", lambda: get("diagnostics/interface/get_arp")
                 or get("diagnostics/interface/getArp")),
                ("ndp", lambda: _ndp(get, refused)),
                ("routes", lambda: get("diagnostics/interface/get_routes")),
                ("leases", lambda: _all_leases(get, lease_endpoints, dnsmasq_macs)),
                ("cfg", lambda: get_text("core/backup/download/this")),
            ):
                got[key] = fetch()

        def take(k: str) -> Any:
            notes.extend(refused.get(k, ()))
            return got[k]

        # the write phase: no network I/O from here on.
        # Before #98 an address-configured firewall was named by its first
        # octet; hand that name's tunnels, routes and history to the new one
        from ..normalize import first_label_of_host, retire_source_names
        retire_source_names(conn, NAME, {
            first_label_of_host(host): {short_name}})
        # the firewall knows what it is — SNMP only sees "FreeBSD/amd64"
        fw = take("fw") or {}
        version = fw.get("product_version")
        from urllib.parse import urlsplit
        mgmt_hostname = urlsplit(base).hostname or host
        dev_id = db.upsert_device(conn, name=short_name,
                                  source=NAME, role="firewall", status="up",
                                  vendor="OPNsense",
                                  os=(f"opnsense {version}" if version else None),
                                  mgmt_ip=mgmt_hostname)
        if not version:
            # an unread version (no "System: Firmware", by design) must not
            # leave the last one read standing, stale after an upgrade;
            # only clear what this collector wrote
            conn.execute("UPDATE devices SET os = NULL WHERE id = ? "
                         "AND os LIKE 'opnsense %'", (dev_id,))

        ifaces = take("ifaces")
        if ifaces:  # any shape: the payload is what diagnoses a change
            db.save_raw(conn, source=NAME, endpoint="interfaces/overview/export", payload=ifaces)
        ifaces = listing(ifaces, "interfaces/overview/export", notes)
        vlan_rows: list[tuple] = []
        n_ifaces = 0
        # a non-empty list, not `is not None`: a 200 with an empty body,
        # or one that isn't a list, must not run the delete-then-insert or
        # the tunnel purge below — same empty-response stance as the
        # librenms/unifi fdb paths
        if ifaces:
            for i in ifaces:
                name = i.get("device") or i.get("identifier")
                if not name:
                    continue
                if name.lower().startswith(_TUNNEL_PREFIXES):
                    continue
                enabled = i.get("enabled")
                admin_status = ("up" if enabled else "down") if enabled is not None else None
                vlan_tag = i.get("vlan_tag")
                if vlan_tag is not None:
                    try:
                        if int(vlan_tag) > 0:
                            vlan_rows.append((short_name, name, int(vlan_tag)))
                    except (ValueError, TypeError):
                        pass
                db.upsert_interface(
                    conn, device_id=dev_id, name=name, source=NAME,
                    oper_status=_OPER_STATUS.get(str(i.get("status")).lower(),
                                                 i.get("status")),
                    admin_status=admin_status,
                    mac=(i.get("macaddr") or None),
                    description=i.get("description"),
                    ip=(i.get("addr4") or None),
                    ip6=(i.get("addr6") or None),
                    speed_bps=_parse_line_rate(i.get("statistics") or {}),
                )
                n_ifaces += 1
            # A VLAN sub-interface removed from OPNsense leaves the model
            # too. Only when the export succeeded: a 403 above must not wipe
            # rows that are still true.
            db.save_port_vlans(conn, source=NAME, rows=vlan_rows)
            db.drop_tunnel_ports(conn, source=NAME, device=short_name,
                                 prefixes=_TUNNEL_PREFIXES)

        gws = take("gws")
        if gws is not None:
            db.save_raw(conn, source=NAME, endpoint="routes/gateway/status", payload=gws)
            # an empty listing is no evidence that the last gateway went, so it
            # keeps the rows; the views' staleness bound covers that
            db.save_gateways(conn, source=NAME, device=short_name, rows=[
                dict(zip(("name", "address", "status", "loss", "delay"),
                         (g["name"], *_gateway_row(g))))
                for g in gws["items"] if g.get("name")]
                if gws.get("items") else None)

        # VPN tunnels (#42): first-class objects, never interfaces (the
        # export above keeps skipping tun/ovpn/wg/ipsec). Each type's
        # endpoint is guarded independently — a 403 on one must not
        # wipe another's rows, and an answered-but-empty listing is the
        # truth ("no tunnels of this type"): each listing answers
        # {"rows": []} while its service is off. An answer without a list
        # of rows keeps that type's rows (#220). No key material is
        # stored, not even public keys.
        n_tunnels = 0
        rows = type_listing(take("wg"), "wireguard/service/show", notes,
                            key="rows")
        if rows is not None:
            peers = []
            iface_name: dict[str, str] = {}   # wg device -> instance name
            for r in rows:
                if r.get("type") == "interface":
                    dev_if = r.get("if") or r.get("device")
                    if dev_if and r.get("name"):
                        iface_name[dev_if] = r["name"]
            for r in rows:
                if r.get("type") != "peer":
                    continue
                dev_if = r.get("if") or r.get("device")
                try:
                    hs = float(r.get("latest-handshake") or 0) or None
                except (TypeError, ValueError):
                    hs = None
                pname = r.get("name") or r.get("public-key", "")[:8] or "peer"
                inst = iface_name.get(dev_if)
                peers.append({
                    "name": f"{inst} · {pname}" if inst else pname,
                    "peer": r.get("endpoint") or None,
                    "interface": dev_if,
                    "status": wg_status(hs, db.now()),
                    "last_handshake": hs,
                    "detail": (f"allowed {r['allowed-ips']}"
                               if r.get("allowed-ips") else None),
                    "allowed_ips": _cidr_list(r.get("allowed-ips")),
                })
            db.save_tunnels(conn, device=short_name, source=NAME,
                         type_="wireguard", rows=peers)
            n_tunnels += len(peers)

        rows = type_listing(take("ovpn"), "openvpn/service/searchSessions",
                            notes, key="rows")
        if rows is not None:
            # a server instance lists one row per connected client; fold
            # to one tunnel per instance with a client count
            by_name: dict[str, dict] = {}
            for r in rows:
                nm = r.get("description") or f"instance {r.get('id', '?')}"
                st = str(r.get("status") or "").lower()
                up = st in ("connected", "ok", "up", "online")
                t = by_name.setdefault(nm, {
                    "name": nm, "peer": None, "interface": None,
                    "status": "down", "sessions": 0})
                t["sessions"] += 1 if up else 0
                if up:
                    t["status"] = "up"
                    t["peer"] = t["peer"] or r.get("real_address") or None
            for t in by_name.values():
                n_sess = t.pop("sessions")
                t["detail"] = f"{n_sess} sessions" if n_sess > 1 else None
            db.save_tunnels(conn, device=short_name, source=NAME,
                         type_="openvpn", rows=list(by_name.values()))
            n_tunnels += len(by_name)

        rows = type_listing(take("ipsec"), "ipsec/sessions/searchPhase1",
                            notes, key="rows")
        if rows is not None:
            sas = []
            for r in rows:
                nm = r.get("phase1desc") or r.get("name") \
                    or f"ikeid {r.get('ikeid', '?')}"
                connected = r.get("connected")
                up = connected is True or str(connected).lower() in ("1", "true", "connected")
                remote = r.get("remote-addrs") or r.get("remote_addrs")
                sas.append({"name": nm, "peer": remote or None,
                            "interface": None,
                            "status": "up" if up else "down",
                            "detail": (f"IKEv{r['version']}"
                                       if r.get("version") else None)})
            db.save_tunnels(conn, device=short_name, source=NAME,
                         type_="ipsec", rows=sas)
            n_tunnels += len(sas)
        if n_tunnels:
            notes.append(f"{n_tunnels} vpn tunnels")

        arp = take("arp")
        if arp is not None:
            db.save_raw(conn, source=NAME, endpoint="get_arp", payload=arp)
            rows = arp if isinstance(arp, list) else arp.get("rows", [])
            seen = []
            for e in rows:
                mac = (e.get("mac") or "").lower()
                if mac and mac != "(incomplete)":
                    db.upsert_endpoint(conn, mac=mac, source=NAME,
                                       ip=e.get("ip"), hostname=(e.get("hostname") or None))
                    seen.append((mac, e.get("ip")))
            # every address per MAC, not only the endpoint row's one (#198)
            db.save_sightings(conn, source=NAME, kind="arp", rows=seen)

        # the IPv6 neighbors (#579): listed beside each host's addresses,
        # never an endpoint or a sighting, so drift, placement, and every
        # count stay as the ARP table and the leases make them
        ndp = take("ndp")
        if ndp is not None:
            db.save_raw(conn, source=NAME, endpoint="get_ndp", payload=ndp)
            rows = ndp if isinstance(ndp, list) else (
                ndp.get("rows") if isinstance(ndp, dict) else None)
            if isinstance(rows, list):
                db.save_addresses(conn, source=NAME, how="ndp", rows=[
                    (str(e.get("mac") or ""), e.get("ip")) for e in rows
                    if isinstance(e, dict)
                    and str(e.get("mac") or "").lower() != "(incomplete)"])

        # the routing table proves reachability that addresses can't: a
        # delegated IPv6 prefix (or any downstream network) is routed via
        # a next-hop the firewall doesn't have an address in, so without
        # this it looks isolated. Needs "Diagnostics: Routing tables".
        routes = take("routes")
        if routes:
            db.save_raw(conn, source=NAME, endpoint="routes", payload=routes)
        routes = listing(routes, "diagnostics/interface/get_routes", notes)
        if routes:
            found = [
                {"device": short_name, "destination": rt["destination"],
                 "gateway": rt.get("gateway"), "interface": rt.get("netif"),
                 "proto": rt["proto"], "flags": rt.get("flags")}
                for rt in routes if rt.get("destination") and rt.get("proto")]
            db.save_routes(conn, source=NAME, rows=found)
            notes.append(f"{len(found)} routes")

        all_rows = got.get("leases") or []
        if all_rows and any(
                l.get("type") != "static"
                and (l.get("state") or "active") == "active"
                for l in all_rows):
            # a 403 from another lease backend is not worth a note when one
            # supplied active leases; static mappings alone don't cover them
            refused.pop("leases", None)
        all_rows = take("leases")
        v6_lease_rows = []
        if all_rows:
            db.save_raw(conn, source=NAME, endpoint="dhcpv4/leases",
                        payload={"rows": all_rows})
            for l in all_rows:
                mac = (l.get("mac") or "").lower()
                if not mac:
                    continue
                if _is_ipv6(l.get("address")):
                    # keep IPv6 off the endpoint's single IPv4 `ip`
                    if (l.get("type") == "static"
                            or (l.get("state") or "active") == "active"):
                        v6_lease_rows.append((mac, l.get("address")))
                    continue
                db.upsert_endpoint(conn, mac=mac, source=NAME,
                                   ip=l.get("address"), hostname=(l.get("hostname") or None))
            # the listing mixes static mappings (a reservation, held or
            # not) with dynamic leases; only an active lease is a claim.
            # Each carries the DHCP hostname drift compares (#205); the
            # ARP table's names are reverse DNS, so its sightings don't.
            # IPv6 leases stay out of sightings: the MAC comes from the
            # client's DUID, which can belong to another NIC of the host.
            db.save_sightings(conn, source=NAME, kind="static", rows=[
                (l.get("mac"), l.get("address"), l.get("hostname"))
                for l in all_rows if l.get("type") == "static"
                and not _is_ipv6(l.get("address"))])
            db.save_sightings(conn, source=NAME, kind="lease", rows=[
                (l.get("mac"), l.get("address"), l.get("hostname"))
                for l in all_rows if l.get("type") != "static"
                and (l.get("state") or "active") == "active"
                and not _is_ipv6(l.get("address"))])
        # only Dnsmasq reports IPv6 leases, so only the MACs in its answer
        # lose the ones it no longer lists: when it refuses or is absent, a
        # MAC that ISC still lists keeps them until they age out
        db.save_addresses(conn, source=NAME, how="lease", rows=v6_lease_rows,
                          macs=dnsmasq_macs)

        # firewall config history (#23): the raw XML is redacted and
        # noise-stripped by save_config_revision before storage; the raw
        # document itself is discarded here and never saved to raw_payloads
        cfg = take("cfg")
        new_rev = False
        if cfg and cfg.lstrip().startswith("<"):
            new_rev = save_config_revision(conn, short_name, cfg,
                                           settings.config_keep)

        summary = f"{n_ifaces} interfaces/gateways/arp/leases polled"
        if new_rev:
            summary += ", new config revision"
        if notes:
            summary += f" ({'; '.join(notes)})"
        return summary


register(OpnsenseCollector())
