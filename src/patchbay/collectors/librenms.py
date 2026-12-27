"""LibreNMS collector: devices, ports, and LLDP links.

Auth: X-Auth-Token header (create under gear menu -> API -> API Settings).
LibreNMS is the SNMP data plane; this collector never talks SNMP itself.
"""

from __future__ import annotations

import ipaddress
import itertools
import json
import math
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..attention import DOWN_BEFORE_ROLE
from ..config import Settings
from ..device_rename import own_names
from .. import db, limits, passed_on, source_kinds
from ..ports import link_rate, rated_speed
from ..sources import SOURCES
from ..words import counted
from . import register

NAME = "librenms"


def _colon_mac(mac: str | None) -> str | None:
    """LibreNMS emits ifPhysAddress as bare hex ("288088734256"); every
    other MAC in the model is colon-delimited, so format at ingestion.
    Joins don't care (canon_mac strips separators) — readers do."""
    if not mac:
        return None
    raw = mac.strip().lower()
    if len(raw) == 12 and all(c in "0123456789abcdef" for c in raw):
        return ":".join(raw[i:i + 2] for i in range(0, 12, 2))
    return raw


# How long a MAC must be missing from a VLAN, while it's seen in another,
# before its entries there count as old. By default LibreNMS reads MAC tables
# only in discovery, every 6 hours, and a host that's quiet at that moment
# isn't in them: a shorter time makes a VLAN that a host seldom uses come and
# go.
FDB_GRACE = timedelta(days=3)


def _seen_at(entry: dict) -> datetime | None:
    """When LibreNMS last saw a MAC-table entry, None if it doesn't say.
    Only for comparing entries with each other: a time without a zone
    reads as UTC, which can be off by the server's offset."""
    try:
        at = datetime.fromisoformat(entry.get("updated_at"))
        return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)
                ).astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _fdb_vlan(entry: dict, vlan_num: dict[Any, int]) -> int:
    """The VLAN number a MAC-table entry was learned in, 0 = not reported.
    LibreNMS 26.11.0 and later give it as `vlan`. Older versions give
    `vlan_id`, LibreNMS's own id, which `vlan_num` maps to the number."""
    if "vlan" not in entry:
        return vlan_num.get(entry.get("vlan_id"), 0)
    try:
        vid = int(entry["vlan"] or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    return vid if 0 < vid < 4095 else 0


def _current_fdb(fdb: list[dict], vlan_num: dict[Any, int],
                 port_map: dict) -> list[tuple[dict, int, datetime | None, bool]]:
    """The MAC-table entries, each with its VLAN number, when LibreNMS last
    saw it, and whether it's aged (#429), without those in a
    VLAN that the host has left (#276). LibreNMS keeps an entry for days
    after the switch dropped it, and only updated_at tells.

    An entry is old if the MAC was last seen in its VLAN, on any switch, more
    than FDB_GRACE before it was last seen in another, and LibreNMS has read
    the entry's switch since. Only another VLAN counts. LibreNMS has one
    entry per switch, VLAN, and MAC, so a host that changes ports within a
    VLAN updates it. A newer entry on another switch in the same VLAN is
    often the uplink toward this one: it confirms the entry."""
    rows = [(e, _fdb_vlan(e, vlan_num), _seen_at(e)) for e in fdb]
    read: dict[str, datetime] = {}                   # switch -> last read
    in_vlan: dict[tuple[str, int], datetime] = {}    # (MAC, VLAN) -> last seen
    anywhere: dict[str, datetime] = {}               # MAC -> last seen in a VLAN
    for e, vid, at in rows:
        if at is None:
            continue
        dev, mac = str(e.get("device_id")), str(e.get("mac_address"))
        read[dev] = max(at, read.get(dev, at))
        in_vlan[mac, vid] = max(at, in_vlan.get((mac, vid), at))
        # an entry that patchbay can't store (LibreNMS writes port 0 when it
        # doesn't know the port) must not remove one that it can
        if vid and e.get("port_id") in port_map:
            anywhere[mac] = max(at, anywhere.get(mac, at))

    def old(e: dict, vid: int, at: datetime | None) -> bool:
        if not vid or at is None:
            return False
        last = in_vlan[str(e.get("mac_address")), vid]
        return (anywhere.get(str(e.get("mac_address")), last) - last > FDB_GRACE
                and read[str(e.get("device_id"))] - at > FDB_GRACE)

    return [(e, vid, at, at is not None
             and read[str(e.get("device_id"))] - at > FDB_GRACE)
            for e, vid, at in rows if not old(e, vid, at)]


# LibreNMS's device type -> the role it suggests (#681). LibreNMS takes the
# type from the OS's definition until someone edits it on the device. Any other
# type (server, storage, power, printer, ...) gives no role: those are hosts,
# and stay where the MAC tables place them. `router` and `switch` aren't
# LibreNMS's own types: a site can add them to its `device_types` setting, for
# the device's edit page. Only that page makes a type stay. One set through the
# API lasts until the next discovery.
TYPE_ROLE = {"network": "switch", "firewall": "firewall", "wireless": "ap",
             "router": "router", "switch": "switch"}

# The operating systems whose type says too little: os -> (the type in
# LibreNMS's definition, the role or None). An entry counts only while the
# device has that type, or none yet. Another type is the operator's edit,
# and wins.
#
# `network` covers switches and routers alike. An OS is a router's only if it
# runs on nothing else worth the name. One that runs on both (IOS, IOS-XE,
# Junos, ArubaOS-CX) stays a switch. The map draws the ports, cables, and
# wired hosts of either.
OS_ROLE: dict[str, tuple[str, str | None]] = {
    "ironware": ("network", "switch"),
    "netgear": ("network", "switch"),
    # OPNsense and pfSense answer as plain FreeBSD without their SNMP plugin
    "freebsd": ("server", "firewall"),
    **dict.fromkeys(("asuswrt-merlin", "dd-wrt", "edgeos", "freshtomato", "iosxr",
                     "keeneticos", "openwrt", "routeros", "tomato", "vyatta", "vyos"),
                    ("network", "router")),
    # mail and web gateways, sandboxes, and sign-in servers that LibreNMS files
    # under firewall
    **dict.fromkeys(("barracudaspamfirewall", "barracudawafirewall",
                     "fortiauthenticator", "fortimail", "fortisandbox", "fortivoice",
                     "fortiweb", "mcafeewebgateway", "skyhighwebprotect"),
                    ("firewall", None)),
}

# MikroTik's switches run RouterOS too, and only their model says so
ROUTEROS_SWITCH = re.compile(r"^(RB)?C[RS]S\d", re.I)


def device_role(d: dict) -> str | None:
    """The role that LibreNMS's listing suggests for a device, or None."""
    os_ = str(d.get("os") or "").strip().lower()
    kind = str(d.get("type") or "").strip().lower()
    known = OS_ROLE.get(os_)
    if known is None or kind not in ("", known[0]):
        return TYPE_ROLE.get(kind)
    if os_ == "routeros" and ROUTEROS_SWITCH.match(str(d.get("hardware") or "")):
        return "switch"
    return known[1]

# SNMP sysDescr values that don't match the real product name.  LibreNMS stores
# sysDescr as `hardware`; correct the known wrong values at ingestion.
HARDWARE_ALIASES: dict[str, str] = {
    "UAP-AC-Pro-Gen2": "UAP-AC-Pro",
}

# `hardware` on a host LibreNMS polls as a generic server is its CPU arch or
# a placeholder, not a model: kept, it would outrank a hypervisor's real
# model in a merge (a monitoring source ranks first, source_kinds.KINDS)
HARDWARE_JUNK = {"amd64", "x86_64", "i386", "generic"}


class _Roles:
    """One collection's roles, and the devices that got their first one (#681).
    A device that patchbay already had, and that nothing alerted on for want of
    a role, must not raise what happened before: `settle` keeps the ones that
    were down off device-down until they come up, and forgets the cables that
    were already gone."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        from ..normalize import NETWORK_ROLES, stored_name_resolver

        self.conn = conn
        self.network = NETWORK_ROLES
        self.stored = stored_name_resolver(conn)
        # both before the uncover: a chosen role counts as stated, and a device
        # with one isn't getting its first
        self.stated = db.stated_at(conn)
        self.chosen = db.chosen_devices(conn)
        db.uncover_roles(conn)
        self.had: dict[str, bool] = {}   # stored name -> had a network role
        self.first: set[str] = set()
        self.down: set[str] = set()
        try:
            self.waiting = set(json.loads(db.get_state(conn, DOWN_BEFORE_ROLE) or "[]"))
        except (TypeError, ValueError):
            self.waiting = set()

    def _role(self, name: str) -> sqlite3.Row | None:
        # the stored name's row has the role that counts; before the first
        # merge there is only the collector's own
        for n in (self.stored(name), name):
            row = self.conn.execute("SELECT role FROM devices WHERE name = ?", (n,)).fetchone()
            if row is not None:
                return row
        return None

    def of(self, name: str) -> str | None:
        row = self._role(name)
        return None if row is None else row["role"]

    def before(self, name: str) -> None:
        """Call before the device is written."""
        from ..normalize import canonical_name

        # a switch that someone added under this name (#795): the device isn't
        # one, and LibreNMS may have no role to put in its place
        self.conn.execute("UPDATE devices SET role = NULL WHERE name IN (?, ?) "
                          "AND role = 'unmanaged-switch' AND source = 'declared'",
                          (name, canonical_name(name)))
        row = self._role(name)
        if row is not None:
            stored = self.stored(name)
            self.had.setdefault(stored, row["role"] in self.network or stored in self.chosen)

    def set(self, name: str, role: str | None, status: str, mgmt_ip: str | None) -> None:
        from ..normalize import canonical_name

        stored = self.stored(name)
        names = {name, canonical_name(name), stored}
        if db.shown_elsewhere(self.stated, mgmt_ip, names):
            role = None
        db.guess_role(self.conn, names=names, role=role)
        row = self._role(name)
        if row is None or row["role"] not in self.network:
            return
        if self.had.get(stored) is False:
            self.first.add(stored)
        if status == "down":
            self.down.add(stored)

    def settle(self) -> None:
        """Call after the links are written."""
        from .. import known_cables

        if self.first:
            known_cables.forget_unstated(self.conn, self.first)
        db.set_state(self.conn, DOWN_BEFORE_ROLE,
                     json.dumps(sorted(self.down & (self.waiting | self.first))))


def _withdraw_legacy_vendor(conn: sqlite3.Connection, name: str,
                            hardware: str | None, aliases: dict[str, str]) -> None:
    """`hardware` is the model, but versions before #155 stored it as the
    vendor. Upserts never clear a column, and a merge fills an empty vendor
    from any row, so the old copy would stay. Withdraw it from this device's
    own rows only (its LibreNMS name, and the name it merged under), and
    only where the vendor is this device's own hardware string: another
    source's vendor, even one spelled like some host's hardware, stays."""
    if not hardware:
        return
    from ..normalize import canonical_name

    short = canonical_name(name)
    names = {name, short} | {aliases[k] for k in (name.lower(), short)
                             if k in aliases}
    spellings = {hardware, HARDWARE_ALIASES.get(hardware, hardware)}
    conn.execute(
        f"UPDATE devices SET vendor = NULL WHERE name IN "
        f"({','.join('?' * len(names))}) AND vendor IN "
        f"({','.join('?' * len(spellings))})", (*sorted(names), *sorted(spellings)))


# whose addresses patchbay stores (#758): the routed map draws only these from
# them, and a switch's or a host's addresses would change other pages
ROUTING_ROLES = ("firewall", "router")

# a container or VM bridge's address is inside its host, not on a network
INTERNAL_BRIDGE = re.compile(r"^(docker\d|br-[0-9a-f]{12}|podman|cni|virbr|veth)")


def _address(row: dict) -> tuple[str, str] | None:
    """One row of LibreNMS's address list as ("ip" or "ip6", "address/prefix"),
    or None for one that names no network: loopback, link-local, a host prefix
    (/32, /128), or one that isn't an address."""
    column = "ip6" if row.get("ipv6_address") else "ip"
    v = "ipv6" if column == "ip6" else "ipv4"
    try:
        ifc = ipaddress.ip_interface(
            f"{str(row[v + '_address']).strip()}/{int(row[v + '_prefixlen'])}")
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    ip = ifc.ip
    if (ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast
            or not 0 < ifc.network.prefixlen < ifc.max_prefixlen):
        return None
    return column, ifc.with_prefixlen


def _port_addresses(conn: sqlite3.Connection, rows: list[dict]) -> dict[Any, dict[str, str]]:
    """LibreNMS port_id -> {"ip": ..., "ip6": ...}. A port stores one address
    of each family: of several, one on a network that patchbay knows, and of
    those the lowest, so that it stays the same from poll to poll."""
    nets = []
    for r in conn.execute("SELECT cidr FROM subnets"):
        try:
            nets.append(ipaddress.ip_network(r[0], strict=False))
        except ValueError:
            pass

    def rank(address: str) -> tuple:
        ifc = ipaddress.ip_interface(address)
        known = any(ifc.version == n.version and ifc.ip in n for n in nets)
        return (not known, ifc.version, int(ifc.ip), ifc.network.prefixlen)

    out: dict[Any, dict[str, str]] = {}
    for row in rows:
        found = _address(row)
        if found is None or not isinstance(row.get("port_id"), int):
            continue
        column, address = found
        port = out.setdefault(row["port_id"], {})
        if column not in port or rank(address) < rank(port[column]):
            port[column] = address
    return out


class _Addresses:
    """One collection's interface addresses (#758). Only routers and firewalls
    get them, and none that another source reports addresses for. `rows` is
    None when LibreNMS didn't list them: the last ones then stay."""

    def __init__(self, conn: sqlite3.Connection, rows: list[dict] | None) -> None:
        from .. import chosen_roles

        self.conn = conn
        # an answer with no row of the expected shape says nothing either
        self.read = any(isinstance(r.get("port_id"), int)
                        and ("ipv4_address" in r or "ipv6_address" in r) for r in rows or ())
        if not self.read:
            return
        self.ports = _port_addresses(conn, rows)
        self.was = db.librenms_addresses(conn)
        self.now: dict[str, dict] = {}
        self.theirs = db.address_owners(conn)[0]
        self.names = db._namer(conn)
        resolve = chosen_roles.resolver(conn)
        self.chosen = {resolve(d): role for d, role in chosen_roles._choices(conn)}

    def device(self, name: str, role: str | None) -> bool:
        """Whether this device's addresses are stored."""
        if not self.read:
            return False
        names = self.names(name)
        role = next((self.chosen[n] for n in names if n in self.chosen), role)
        return role in ROUTING_ROLES and not names & self.theirs

    def port(self, name: str, ifname: str, port_id: Any) -> dict[str, str]:
        found = self.ports.get(port_id)
        if not found or INTERNAL_BRIDGE.match(ifname):
            return {}
        # merged, as the port's columns are: a name and port can come twice
        self.now.setdefault(name, {}).setdefault(ifname, {}).update(found)
        return found

    def settle(self, unread: list[str]) -> None:
        """Call after the ports are written: take away each address that
        LibreNMS wrote and doesn't list now. A device whose ports request
        failed, or listed none, keeps its own."""
        if not self.read:
            return
        for name in set(unread) & self.was.keys():
            for ifname, columns in self.was[name].items():
                port = self.now.setdefault(name, {}).setdefault(ifname, {})
                for column, address in columns.items():
                    port.setdefault(column, address)
        from ..normalize import canonical_name

        # by record: a name that differs in case or domain alone is the same
        kept = {(canonical_name(name), ifname, column, address)
                for name, ports in self.now.items()
                for ifname, columns in ports.items()
                for column, address in columns.items()}
        stored = [(r[0], canonical_name(r[1])) for r in self.conn.execute(
            "SELECT id, name FROM devices")]
        for name, ports in self.was.items():
            record = canonical_name(name)
            ids = [i for i, n in stored if n == record]
            for ifname, columns in ports.items():
                for column, address in columns.items():
                    if column not in ("ip", "ip6") or (record, ifname, column, address) in kept:
                        continue
                    for i in ids:
                        self.conn.execute(
                            f"UPDATE interfaces SET {column} = NULL WHERE device_id = ? "
                            f"AND name = ? AND {column} = ?", (i, ifname, address))
        db.set_state(self.conn, db.LIBRENMS_ADDRESSES, json.dumps(self.now))


def hardware_model(hardware: str | None) -> str | None:
    """A device's model from LibreNMS's `hardware` field ("M4300-16X"),
    corrected by HARDWARE_ALIASES, or None for junk. LibreNMS names no
    vendor; another source (UniFi, vSphere) fills that in a merge."""
    hw = HARDWARE_ALIASES.get(hardware or "", hardware)
    if not hw or hw.lower() in HARDWARE_JUNK:
        return None
    return hw

# Netgear M4300 reports a factory string ("Unit: 1 Slot: 0 Port: 5 10G - Level")
# as ifAlias when a port has no comment set — noise, not documentation.
VENDOR_DEFAULT_DESCR = re.compile(r"^Unit: \d+ Slot: \d+ Port: \d+")

# Brocade/Ruckus FastIron echoes the long-form port name ("GigabitEthernet
# 1/1/10") as ifAlias when no comment is set: same port, different spelling
# ("ethernet1/1/10" is the ifName). A description that is just an interface
# word plus this port's own number path documents nothing.
IFNAME_ECHO = re.compile(r"^[A-Za-z0-9.]*[Ee]thernet\s*([\d/]+)$")


# LLDP's port-id TLV may carry a MAC address instead of a port name; as an
# interface name it's noise that blocks same-cable fusion with the far
# side's real name — treat it as unknown
MACISH_PORT = re.compile(r"^[0-9a-f]{2}([ :.\-][0-9a-f]{2}){5}", re.I)

# ifSpeed is a 32-bit gauge that wraps at ~4.29G; agents that compute
# ifHighSpeed from it instead of the real link rate (FreeBSD bsnmpd on
# vmxnet3, notably) report 10G as 10e9 % 2**32 = 1410065408 ("1.41G") —
# or that value rounded to whole Mbps, depending on which column LibreNMS
# kept. None of the wrapped values collide with a real link speed.
WRAPPED_SPEED = {}
for _s in (10_000_000_000, 20_000_000_000, 25_000_000_000,
           40_000_000_000, 100_000_000_000):
    WRAPPED_SPEED[_s % 2**32] = _s
    WRAPPED_SPEED[(_s % 2**32) // 1_000_000 * 1_000_000] = _s


# LibreNMS's per-second counter rates -> rate_history's columns (#64). Only
# the error rates live on the `ports` table; the discard rates are in
# `ports_statistics`, which the ports listing cannot select (it validates
# `columns` against `ports` and refuses the whole request on an unknown
# one). They come from one statistics call per port instead, only when
# PATCHBAY_LIBRENMS_DISCARDS is on (#83).
COUNTER_RATES = {"ifInErrors_rate": "in_errors", "ifOutErrors_rate": "out_errors",
                 "ifInDiscards_rate": "in_discards",
                 "ifOutDiscards_rate": "out_discards"}
PORTS_COLUMNS = ("port_id,ifName,ifIndex,ifAdminStatus,ifOperStatus,ifSpeed,"
                 "ifPhysAddress,ifAlias,ifInOctets_rate,ifOutOctets_rate,"
                 "ifInErrors_rate,ifOutErrors_rate")
# `poll_time` (epoch seconds of the port's last SNMP poll, a `ports` column)
# says which polling window a rate belongs to: a second patchbay poll inside
# the same window reads the same figures, and must not store them again
# (#117). Requested separately so a LibreNMS that refuses it (an unknown
# column fails the whole request) degrades to the old behavior.
POLL_TIME_COLUMN = "poll_time"
# A down port reports ifSpeed 0 or null (#298). `ifSpeed_prev` holds the
# value before ifSpeed last changed: for a port whose ifSpeed fell to 0,
# the speed it ran at before it went down. `ifDescr` often names the
# port's class ("TenGigabitEthernet1/0/1"). Each is requested on top of
# PORTS_COLUMNS like poll_time, for the same reason, and on its own, so a
# LibreNMS that refuses one keeps the other. (`ifHighSpeed` is no column
# there: naming it refuses the listing.)
SPEED_COLUMNS = ("ifSpeed_prev", "ifDescr")
# `ifLastChange` is the port's sysUpTime, in hundredths of a second, when its
# link last changed state (#468); the device's `uptime` turns it into a time.
# An extra for the same reason as the others, named last so that the
# retries for a refused poll_time or speed column stay as they were.
LAST_CHANGE_COLUMN = "ifLastChange"


POLL_TIMES_STATE_KEY = "librenms_port_poll_times"
# the latest collection (#485): `at`, the librenms_seen it gave every port
# it listed; `unpolled`, the device names (as reported, and canonical)
# whose ports it didn't list, because the request failed or the answer
# named none, or whose listing LibreNMS doesn't refresh, because it
# reports the device down or disabled or last polled it longer ago than
# the drop's gap bound; `interval`, the poll interval then; and
# `polled`, each LibreNMS device id's `last_polled` as LibreNMS gave it,
# with the first collection that saw that value.
# normalize._drop_unreported_librenms_ports counts a port's unlisted run,
# and drops a port, only on a device that collection listed, and stops
# the runs of an unpolled one.
UNPOLLED_STATE_KEY = "librenms_ports_unpolled"


def _prev_polled(conn: sqlite3.Connection) -> dict[str, tuple[str, float]]:
    """The `polled` map of the last collection (UNPOLLED_STATE_KEY): device
    id -> (last_polled as given, first seen). Empty when unreadable."""
    try:
        state = json.loads(db.get_state(conn, UNPOLLED_STATE_KEY) or "null")
    except ValueError:
        return {}
    polled = state.get("polled") if isinstance(state, dict) else None
    if not isinstance(polled, dict):
        return {}
    return {k: (v[0], float(v[1])) for k, v in polled.items()
            if isinstance(v, list) and len(v) == 2 and isinstance(v[0], str)
            and isinstance(v[1], (int, float)) and not isinstance(v[1], bool)}


# A switch can answer one poll with only part of its interface data (#302):
# its fast ports' ifSpeed reads the 32-bit gauge's ceiling, and the counters
# don't line up with the last poll. That poll's bit rates are untrusted on
# every port of the device, slower ones included, and so are each port's
# next sample's, whose rates span it: LibreNMS reported 11.4G on a 10G port
# and 2G on an idle 2.5G one the interval after. Their bit rates are stored
# as None; their counters stay, bounded by the port's speed
# (db.plausible_rates). The ceiling marks a bad poll only on a port whose
# last poll read a real speed: an agent with no ifHighSpeed reads it on
# every poll, and its rates are as good as any. The state below persists,
# per port_id, the ports whose next sample spans a bad poll (`suspect`) and
# those whose last poll read a real speed (`real`), like their poll_times.
SPEED_CEILING = 2**32 - 1
SUSPECT_STATE_KEY = "librenms_rate_suspect_ports"

# The discard rates' per-port route (#83). One call per port, so it is
# spent only on ports whose discards matter: a stated cable (the link-down
# rule's sources) to another piece of infrastructure.
STATISTICS_PATH = "ports/{}?with=statistics"
DISCARD_RATES = ("ifInDiscards_rate", "ifOutDiscards_rate")
DISCARD_PEER_ROLES = frozenset({"switch", "ap", "firewall", "hypervisor"})
# what the last poll spent on statistics calls, for /ops and #86
STATISTICS_STATE_KEY = "librenms_statistics_calls"


def _poll_time(raw: Any) -> float | None:
    """A port's poll_time as epoch seconds, or None when it is absent or not
    a usable number. `ports.poll_time` is an unsigned integer column, so the
    API sends an int (or, through some JSON encoders, a numeric string); a
    datetime string is not a form it can return. None stores every poll."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        t = float(raw)
    except (TypeError, ValueError):
        return None
    return t if math.isfinite(t) and t > 0 else None


def _last_polled(raw: Any) -> float | None:
    """When LibreNMS last polled a device, epoch seconds, from the listing's
    `last_polled` (ISO 8601 in UTC, such as 2026-12-14T21:57:12.000000Z); the
    uptime it reports is as of then. None when absent or not that form, and
    when it has no zone (it could be any, so poll time stands)."""
    return db.polled_time(raw)


def _last_change(raw: Any, boot: float | None, uptime: Any) -> float | None:
    """When a port's link last changed (epoch seconds): the device's boot
    time plus the port's ifLastChange ticks. None when either is missing,
    or when the ticks are past
    the uptime they are counted against, which is how a counter that wrapped
    or a reading from another boot looks."""
    up = db.positive_seconds(uptime)
    if boot is None or up is None or raw is None or isinstance(raw, bool):
        return None
    # LibreNMS's uptime is the most of three clocks, and ifLastChange counts
    # from sysUpTime only: past the 497 days where that wraps, it is no
    # telling which one `uptime` is
    if up >= db.UPTIME_WRAP_S:
        return None
    try:
        ticks = float(raw)
    except (TypeError, ValueError):
        return None
    secs = ticks / 100
    if not math.isfinite(secs) or secs < 0 or secs > up + 60:
        return None
    # 0: no change since boot, so the boot is the last change; it also
    # replaces a time stored before a restart
    return boot + secs


def _rate_sample(p: dict) -> tuple | None:
    """One port's rate_history values (in_bps, out_bps, then the counters
    in db.RATE_COUNTERS order), or None when the port reported no rate."""
    bits = [int(p[k] * 8) if p.get(k) is not None else None
            for k in ("ifInOctets_rate", "ifOutOctets_rate")]
    by_col = {col: p.get(k) for k, col in COUNTER_RATES.items()}
    counters = [float(by_col[c]) if by_col[c] is not None else None
                for c in db.RATE_COUNTERS]
    vals = (*bits, *counters)
    return vals if any(v is not None for v in vals) else None


def _discard_rates(body: Any) -> dict[str, float]:
    """The discard rates in a statistics answer, keyed like the ports
    listing's columns so _rate_sample maps them. The port comes back as a
    one-item list (or a bare object) with the statistics row nested under
    its relation name; a rate missing or not a number is left out."""
    port = body.get("port") if isinstance(body, dict) else None
    if isinstance(port, list):
        port = port[0] if port else None
    if not isinstance(port, dict):
        return {}
    stats = port.get("statistics") or port.get("ports_statistics")
    if isinstance(stats, list):
        stats = stats[0] if stats else None
    src = stats if isinstance(stats, dict) else port
    out = {}
    for k in DISCARD_RATES:
        v = src.get(k)
        if isinstance(v, (int, float, str)) and not isinstance(v, bool):
            try:
                f = float(v)
            except ValueError:
                continue
            if math.isfinite(f) and f >= 0:
                out[k] = f
    return out


def _discard_targets(conn: sqlite3.Connection, devices: list, ports: dict,
                     prev_times: dict) -> list[int]:
    """port_ids worth a statistics call: a port that is one end of a stated
    links row whose other end is a switch, AP, firewall, or hypervisor, and
    whose LibreNMS poll_time has moved since the last stored sample (an
    unmoved one stores no sample, so its call would be wasted). Reads only:
    it runs in the fetch phase, before the first write. The stored links
    and devices carry the normalized name, so every name resolves through
    stored_name_resolver before it compares."""
    from ..link_sources import marks, read
    from ..normalize import stored_name_resolver

    resolve = stored_name_resolver(conn)
    role = {resolve(r["name"]): (r["role"] or "").lower()
            for r in conn.execute("SELECT name, role FROM devices")}
    ends: set[tuple[str, str]] = set()
    stated = read(conn).stated
    for r in conn.execute(
            "SELECT a_device, a_interface, b_device, b_interface FROM links "
            f"WHERE source IN ({marks(stated)})",
            stated):
        a, b = resolve(r["a_device"]), resolve(r["b_device"])
        if role.get(b) in DISCARD_PEER_ROLES:
            ends.add((a, r["a_interface"]))
        if role.get(a) in DISCARD_PEER_ROLES:
            ends.add((b, r["b_interface"]))
    out = []
    for d in devices:
        name = resolve(d.get("sysName") or d.get("hostname") or "")
        for p in ports.get(d.get("device_id"), []):
            pid = p.get("port_id")
            if not pid or (name, p.get("ifName")) not in ends:
                continue
            src_ts = _poll_time(p.get("poll_time"))
            if src_ts is not None and src_ts == prev_times.get(str(pid)):
                continue
            out.append(pid)
    return out


def _prev_poll_times(conn: sqlite3.Connection) -> dict:
    try:
        prev = json.loads(db.get_state(conn, POLL_TIMES_STATE_KEY) or "{}")
    except ValueError:
        return {}
    return prev if isinstance(prev, dict) else {}


def _prev_suspects(conn: sqlite3.Connection) -> tuple[set[str], set[str]]:
    """(suspect, real) port_ids from the last poll (#302): those whose next
    sample spans a bad poll, and those whose speed read a real one."""
    try:
        prev = json.loads(db.get_state(conn, SUSPECT_STATE_KEY) or "{}")
    except ValueError:
        return set(), set()
    if not isinstance(prev, dict):
        return set(), set()
    return tuple({p for p in prev.get(k) or [] if isinstance(p, str)}
                 if isinstance(prev.get(k), list) else set()
                 for k in ("suspect", "real"))


def _bad_poll(raw: Any) -> bool:
    """Whether ifSpeed reads the 32-bit ceiling: the mark of a poll that
    returned only part of a switch's interface data (#302)."""
    if raw is None or isinstance(raw, bool):
        return False
    try:
        return int(raw) == SPEED_CEILING
    except (TypeError, ValueError):
        return False


def _empty_envelope(r: httpx.Response) -> bool:
    """Whether a 404 is LibreNMS's own empty answer: its api_error()
    envelope, a JSON object whose "status" is "error". A listing with no
    rows (resources/links, vlans, fdb; a device's ports) answers this way.
    A reverse proxy's or web server's 404 page doesn't carry it."""
    try:
        body = r.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("status") == "error"


class ListingShapeError(ValueError):
    """A listing's answer had no list under its key (#207)."""


# A ports request failing this way means LibreNMS itself is unreachable,
# not one device: the poll fails at once rather than waiting out every
# other device's timeout (#207)
UNREACHABLE = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
# ...and this many ports requests failing in a row, with no success
# between, means LibreNMS stopped answering mid-poll
PORTS_FAILURES_IN_A_ROW = 3


def _error_name(e: Exception) -> str:
    """A failed request, short enough for the poll summary, with no URL."""
    if isinstance(e, httpx.HTTPStatusError):
        return f"HTTP {e.response.status_code}"
    if isinstance(e, ListingShapeError):
        return "malformed answer"
    if isinstance(e, ValueError):
        return "non-JSON answer"
    return type(e).__name__


def _speed(raw: int | None) -> int | None:
    return WRAPPED_SPEED.get(raw, raw) if raw is not None else None


def _last_speed(raw: Any) -> int | None:
    """ifSpeed_prev as a speed the port ran at, or None. 0 or null is a
    port never up; an up port may carry junk such as 4294967295 (the
    32-bit ceiling), and a wrapped tier unwraps as ifSpeed does."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return link_rate(_speed(int(raw)))
    except (TypeError, ValueError):
        return None


def _descr(raw: str | None, ifname: str = "") -> str:
    # "" rather than None: upsert_interface drops None fields ("no opinion"),
    # so only an empty string can clear a stale or vendor-default description
    if not raw or VENDOR_DEFAULT_DESCR.match(raw):
        return ""
    echo = IFNAME_ECHO.match(raw.strip())
    if echo and ifname.endswith(echo.group(1)):
        return ""
    return raw


class LibreNmsCollector:
    name = NAME
    kind = source_kinds.MONITORING
    title = SOURCES[NAME].title

    def configured(self, settings: Settings) -> bool:
        return bool(settings.librenms_url and settings.librenms_token)

    def poll_mode(self, settings: Settings) -> str:
        """The setting that changes what a poll costs (#83): /ops keeps the
        poll time per mode, so #86 reads it with and without discards."""
        return "discards on" if settings.librenms_discards else "discards off"

    def _get(self, client: httpx.Client, settings: Settings, path: str,
             *, empty_404: bool = True) -> Any:
        """One API answer's JSON, or None for LibreNMS's own empty answer: it
        reports an empty listing (no links, no ports on a ping-only device)
        as a 404 carrying its error envelope. A 404 without the envelope (a
        reverse proxy's page, a wrong URL) raises, so it can't read as an
        empty network (#207). `empty_404=False` raises on any 404, for a
        listing LibreNMS never answers that way."""
        url = f"{settings.librenms_url.rstrip('/')}/api/v0/{path.lstrip('/')}"
        r = client.get(url, headers={"X-Auth-Token": settings.librenms_token})
        if r.status_code == 404 and empty_404 and _empty_envelope(r):
            return None
        r.raise_for_status()
        return r.json()

    def _list(self, client: httpx.Client, settings: Settings, path: str,
              key: str, *, empty_404: bool = True) -> list[dict]:
        """The rows under `key` in a listing's answer. An answer with no list
        there (an API shape change, a 200 error envelope) raises ValueError,
        so a replace-all refresh never runs on it (#207); a row that isn't
        an object is dropped."""
        body = self._get(client, settings, path, empty_404=empty_404)
        if body is None:  # LibreNMS's own empty answer
            return []
        rows = body.get(key) if isinstance(body, dict) else None
        if not isinstance(rows, list):
            raise ListingShapeError(f"{path.split('?', 1)[0]}: the answer has "
                                    f"no {key!r} list")
        return [row for row in rows if isinstance(row, dict)]

    def _ports(self, client: httpx.Client, settings: Settings, device_id: int,
               extras: tuple[str, ...]) -> tuple[list, tuple[str, ...]]:
        """One device's ports, and which of the optional columns in `extras`
        (POLL_TIME_COLUMN, SPEED_COLUMNS) the answer carried. A 400 or 422
        on a request that names some means this LibreNMS refuses one of
        them: retry with fewer, down to none, and report the ones it took
        so the caller stops asking for the rest."""
        path = f"devices/{device_id}/ports?columns={PORTS_COLUMNS}"
        # fewest dropped first, and of those the earliest named first, so
        # a refused poll_time costs one retry. Only the first device of a
        # poll pays: the caller asks the rest for what this one took.
        tries = [tuple(c for c in extras if c not in drop)
                 for k in range(len(extras) + 1)
                 for drop in itertools.combinations(extras, k)]
        for cols in tries[:-1]:
            try:
                return self._list(client, settings, path + "".join(
                    f",{c}" for c in cols), "ports"), cols
            except httpx.HTTPStatusError as e:
                if e.response.status_code not in (400, 422):
                    raise
        return self._list(client, settings, path + "".join(
            f",{c}" for c in tries[-1]), "ports"), tries[-1]

    def _statistics(self, client: httpx.Client, settings: Settings,
                    targets: list[int]) -> tuple[dict[int, dict], int, str | None]:
        """Discard rates for each target port (#83): ({port_id: rates},
        calls made, error or None). A failed call stops the rest for this
        poll rather than failing the collection: discards are an extra, and
        a LibreNMS that refuses one port's statistics will refuse them all.
        A 200 whose body is not JSON (a login page, a proxy's error page, a
        PHP notice ahead of the JSON) counts as failed too; JSON of the
        wrong shape just carries no rates (_discard_rates)."""
        rates: dict[int, dict] = {}
        calls = 0
        for pid in targets:
            calls += 1
            try:
                body = self._get(client, settings, STATISTICS_PATH.format(pid))
            except (httpx.HTTPError, ValueError) as e:
                return rates, calls, type(e).__name__
            got = _discard_rates(body)
            if got:
                rates[pid] = got
        return rates, calls, None

    def _fetch(self, settings: Settings,
               conn: sqlite3.Connection | None = None) -> dict[str, Any]:
        """Every API call the collection needs, before anything is written:
        the caller's transaction takes SQLite's write lock at the first
        write, and holding it across one ports request per device locked
        the UI out for the whole collection (#109). `conn` is read, never
        written, to pick the ports worth a statistics call."""
        with limits.poll_client(settings, NAME, timeout=30) as client:
            # LibreNMS answers an empty device listing with 200 and [], so a
            # 404 here is never an empty network: a proxy, or a wrong URL
            devices = self._list(client, settings, "devices", "devices",
                                 empty_404=False)
            ports: dict[Any, list] = {}
            # device_id -> the error its ports request ended in (#207): one
            # device timing out or refused must not fail the collection
            failed: dict[Any, str] = {}
            last_error: Exception | None = None
            in_a_row = 0
            extras = (POLL_TIME_COLUMN, *SPEED_COLUMNS, LAST_CHANGE_COLUMN)
            for d in devices:
                if d.get("sysName") or d.get("hostname"):
                    try:
                        ports[d["device_id"]], extras = self._ports(
                            client, settings, d["device_id"], extras)
                        in_a_row = 0
                    except (httpx.HTTPError, ValueError) as e:
                        in_a_row += 1
                        if (isinstance(e, UNREACHABLE)
                                or in_a_row >= PORTS_FAILURES_IN_A_ROW):
                            raise
                        failed[d["device_id"]] = _error_name(e)
                        last_error = e
            # no device with ports answering is LibreNMS failing, not one
            # device: the poll fails, so the source goes stale. A ping-only
            # device's empty answer doesn't count as one answering.
            if failed and not any(ports.values()) and last_error is not None:
                raise last_error
            discards: dict[int, dict] = {}
            calls, stats_error = 0, None
            if settings.librenms_discards and conn is not None:
                targets = _discard_targets(conn, devices, ports,
                                           _prev_poll_times(conn))
                discards, calls, stats_error = self._statistics(
                    client, settings, targets)
            # one request for every device's addresses (#758). Without it
            # the poll goes on, and the last addresses stay
            addresses, addresses_error = None, None
            try:
                addresses = self._list(client, settings, "resources/ip/addresses",
                                       "ip_addresses")
            except (httpx.HTTPError, ValueError) as e:
                addresses_error = _error_name(e)
            return {
                "addresses": addresses, "addresses_error": addresses_error,
                "devices": devices, "ports": ports,
                "discards": discards, "statistics_calls": calls,
                "statistics_error": stats_error, "failed": failed,
                "links": self._list(client, settings, "resources/links", "links"),
                "vlans": self._list(client, settings, "resources/vlans", "vlans"),
                "fdb": self._list(client, settings, "resources/fdb", "ports_fdb"),
            }

    def collect(self, settings: Settings, conn: sqlite3.Connection) -> str:
        fetched = self._fetch(settings, conn)
        # last poll_time seen per LibreNMS port_id (#117). Keyed by id, not
        # name: names are renamed by canonicalization and aliases. Rebuilt
        # from the ports seen this poll, so it stays bounded.
        prev_times = _prev_poll_times(conn)
        failed = fetched["failed"]
        # a device whose ports request failed reported no poll_times: keep
        # the last ones seen, so its next good poll isn't stored twice. The
        # next poll with no failure prunes them to the ports seen again.
        seen_times: dict[str, float] = (
            {k: v for k, v in prev_times.items() if isinstance(v, (int, float))}
            if failed else {})
        # ...and the same for the bad-poll state (#302)
        prev_suspect, prev_real = _prev_suspects(conn)
        suspect = set(prev_suspect) if failed else set()
        real = set(prev_real) if failed else set()
        failed_names: dict[str, str] = {}  # device name -> its error
        # devices whose ports this poll didn't list, failed or empty, or
        # whose list LibreNMS keeps as it was (down, disabled, or not
        # polled lately): the unreported-port drop stops their ports'
        # runs (#485)
        unpolled: set[str] = set()
        # one time for every port this collection lists, so that a port it
        # left out is exactly one with an older librenms_seen (#485)
        listed_at = db.now()
        # ...and a device that LibreNMS last polled longer ago than the
        # drop's gap bound is held: what it lists is old news. Its
        # last_polled says so when it has a zone; one without (older
        # LibreNMS) does by staying the same for as long
        from ..normalize import unlisted_gap_max
        stalled = unlisted_gap_max(settings.poll_interval)
        prev_polled = _prev_polled(conn)
        polled_seen: dict[str, tuple[str, float]] = {}
        discards = fetched["discards"]
        n_devices = n_ports = n_links = 0
        # the write phase: no network I/O from here on
        devices = own_names(fetched["devices"], settings.former_names)
        db.save_raw(conn, source=NAME, endpoint="devices", payload=devices)
        id_to_name: dict[int, str] = {}
        port_map: dict[int, tuple[str, str]] = {}  # port_id -> (device, ifName)
        aliases = {a.lower(): c for a, c in conn.execute(
            "SELECT alias, canonical FROM aliases")}
        roles = _Roles(conn)
        if fetched["addresses"]:
            db.save_raw(conn, source=NAME, endpoint="resources/ip/addresses",
                        payload=fetched["addresses"])
        addresses = _Addresses(conn, fetched["addresses"])
        no_ports: list[str] = []
        for d in devices:
            name = d.get("sysName") or d.get("hostname")
            if not name:
                continue
            _withdraw_legacy_vendor(conn, name, d.get("hardware"), aliases)
            status = "disabled" if d.get("disabled") else ("up" if d.get("status") else "down")
            roles.before(name)
            mgmt_ip = d.get("ip") or d.get("overwrite_ip")
            dev_id = db.upsert_device(
                conn, name=name, source=NAME,
                mgmt_ip=mgmt_ip,
                model=hardware_model(d.get("hardware")),
                os=d.get("os"),
                serial=(d.get("serial") or None),
                status=status,
            )
            roles.set(name, device_role(d), status, mgmt_ip)
            id_to_name[d["device_id"]] = name
            n_devices += 1
            polled = _last_polled(d.get("last_polled"))
            raw = d.get("last_polled")
            same_since = None
            if isinstance(raw, str) and raw:
                key = str(d["device_id"])
                was = prev_polled.get(key)
                same_since = was[1] if was is not None and was[0] == raw else listed_at
                polled_seen[key] = (raw, same_since)
            if status != "up" or (polled is not None and polled < listed_at - stalled) \
                    or (same_since is not None and same_since < listed_at - stalled):
                # LibreNMS doesn't poll it (down, disabled, or its poller
                # stopped), so its ports are the last it read: a port they
                # leave out isn't seen missing again
                unpolled.add(name)
            # boot time and reboots (#468): the listing already carries
            # `uptime`. A down device's is its last, so it is not read.
            boot = (db.record_boot(conn, name, NAME, ref=d.get("device_id"),
                                   uptime_s=d.get("uptime"), as_of=polled)
                    if status == "up" else None)
            if d["device_id"] in failed:
                # its interfaces, rates and FDB rows stay as the last good
                # poll left them (#207)
                failed_names[name] = failed[d["device_id"]]
                unpolled.add(name)
                continue

            # a port whose speed went from a real one to the ceiling marks
            # this poll of the whole device as bad (#302)
            dev_ports = fetched["ports"][d["device_id"]]
            routes = addresses.device(name, roles.of(name))
            bad = any(_bad_poll(p.get("ifSpeed")) and str(p.get("port_id")) in prev_real
                      for p in dev_ports if p.get("port_id"))
            if not any(p.get("ifName") for p in dev_ports):
                unpolled.add(name)
                no_ports.append(name)
            for p in dev_ports:
                if not p.get("ifName"):
                    continue
                if p.get("port_id"):
                    port_map[p["port_id"]] = (name, p["ifName"])
                db.upsert_interface(
                    conn, device_id=dev_id, name=p["ifName"], source=NAME,
                    reports_rates=True,
                    librenms_seen=listed_at,
                    ifindex=p.get("ifIndex"),
                    admin_status=p.get("ifAdminStatus"),
                    oper_status=p.get("ifOperStatus"),
                    speed_bps=_speed(p.get("ifSpeed")),
                    # ifSpeed_prev is the value before the last change of
                    # ifSpeed, so it is the speed before the port went down
                    # only while ifSpeed reads 0 or null: a port that keeps
                    # a nominal speed while down leaves a stale one there.
                    # It only fills a gap (db.upsert_interface); an up
                    # port's own speed is its last.
                    last_speed_bps=(_last_speed(p.get("ifSpeed_prev"))
                                    if p.get("ifOperStatus") != "up"
                                    and not p.get("ifSpeed") else None),
                    # 0, not None, clears a rating when ifDescr came back
                    # stating none; without ifDescr the last one stands
                    rated_speed_bps=(rated_speed(p.get("ifDescr"), p["ifName"])
                                     or (0 if "ifDescr" in p else None)),
                    mac=_colon_mac(p.get("ifPhysAddress")),
                    description=_descr(p.get("ifAlias"), p["ifName"]),
                    # None keeps the stored time: a poll with no uptime
                    # can't say, and says nothing against it
                    last_change=_last_change(p.get(LAST_CHANGE_COLUMN), boot,
                                             d.get("uptime")),
                    # librenms rates are octets/sec from the 5-min poller
                    in_bps=(int(p["ifInOctets_rate"] * 8)
                            if p.get("ifInOctets_rate") is not None else None),
                    out_bps=(int(p["ifOutOctets_rate"] * 8)
                             if p.get("ifOutOctets_rate") is not None else None),
                    **(addresses.port(name, p["ifName"], p.get("port_id"))
                       if routes else {}),
                )
                n_ports += 1
                # a poll_time equal to the last one seen for this port is the
                # same measurement again (#117); no poll_time (older LibreNMS,
                # or a port never polled) can't be told apart, so it is
                # stored. Unequal, even lower, is a new measurement (a reset
                # LibreNMS must not wedge the port).
                src_ts = _poll_time(p.get("poll_time"))
                pkey = str(p["port_id"]) if p.get("port_id") else None
                last = prev_times.get(pkey) if pkey else None
                if not isinstance(last, (int, float)):
                    last = None
                if pkey and (src_ts or last):
                    seen_times[pkey] = src_ts if src_ts is not None else last
                sample = _rate_sample({**p, **discards.get(p.get("port_id"), {})})
                repeat = src_ts is not None and src_ts == last
                new = sample is not None and not repeat
                # a bad poll's bit rates, and the next sample's, are untrusted
                # (#302). The next sample is the next one LibreNMS took: a
                # repoll of the same window, or a poll with no poll_time and
                # no rate, leaves it still to come. Without poll_time, a
                # repoll of the spanning window can't be told from the next
                # one, so only its first read is dropped.
                spans = bool(pkey) and pkey in prev_suspect
                if pkey:
                    if bad or (spans and not new and (repeat or src_ts is None)):
                        suspect.add(pkey)
                    else:
                        suspect.discard(pkey)
                    if link_rate(_speed(p.get("ifSpeed"))):
                        real.add(pkey)
                    else:
                        real.discard(pkey)
                if not new:
                    continue
                if bad or spans:
                    sample = (None, None, *sample[2:])
                db.record_rates(conn, name, p["ifName"],
                                speed_bps=_speed(p.get("ifSpeed")),
                                **dict(zip(("in_bps", "out_bps", *db.RATE_COUNTERS),
                                           sample)))

        addresses.settle([*failed_names, *no_ports])
        db.set_state(conn, POLL_TIMES_STATE_KEY, json.dumps(seen_times))
        from ..normalize import canonical_name
        db.set_state(conn, UNPOLLED_STATE_KEY, json.dumps({
            "at": listed_at, "interval": settings.poll_interval,
            "unpolled": sorted({m for n in unpolled for m in (n, canonical_name(n))}),
            "polled": {k: list(v) for k, v in sorted(polled_seen.items())}}))
        db.set_state(conn, SUSPECT_STATE_KEY, json.dumps(
            {"suspect": sorted(suspect), "real": sorted(real)}))
        db.set_state(conn, STATISTICS_STATE_KEY, json.dumps({
            "ts": db.now(), "on": settings.librenms_discards,
            "calls": fetched["statistics_calls"],
            "error": fetched["statistics_error"]}))

        # Retire devices removed from LibreNMS — they stayed on every page
        # with frozen status forever (disabled devices still appear in the
        # listing, so this only fires on real deletion). Scoped to rows
        # this collector owns; guarded on a non-empty listing.
        if devices:
            # the links below bring back any that a switch still reports
            db.retire_devices(conn, source=NAME, keep=[
                n for d in devices if (n := d.get("sysName") or d.get("hostname"))])
            db.drop_guessed_roles(conn, keep=list(id_to_name.values()))

        links = fetched["links"]
        db.save_raw(conn, source=NAME, endpoint="resources/links", payload=links)
        heard = []
        for l in links:
            if l.get("local_device_id") in failed:
                # without its ports listing the local port has only its id
                # for a name; the row from the last good poll stands
                continue
            local_dev = id_to_name.get(l.get("local_device_id"))
            remote = l.get("remote_hostname") or l.get("remote_device_id")
            if isinstance(remote, int):
                remote = id_to_name.get(remote, str(remote))
            local_if = (l.get("local_port_name")
                        or (port_map.get(l.get("local_port_id")) or (None, None))[1]
                        or (str(l["local_port_id"]) if l.get("local_port_id") else "?"))
            remote_if = (l.get("remote_port_name") or l.get("remote_port")
                         or l.get("remote_port_descr") or "?")
            if MACISH_PORT.match(remote_if):
                remote_if = "?"
            if not (local_dev and remote):
                continue
            if local_dev == remote and local_if == remote_if:
                continue  # LLDP self-loop artifact (seen on OPNsense vmx ports)
            db.upsert_link(
                conn, a_device=local_dev, a_interface=local_if,
                b_device=str(remote), b_interface=str(remote_if), source="lldp",
            )
            heard.append((local_dev, local_if, str(remote), str(remote_if),
                          l.get("protocol")))
            n_links += 1
        # which protocol heard each: a switch can pass CDP on (#678)
        passed_on.save(conn, heard)
        roles.settle()
        vlans = fetched["vlans"]
        db.save_raw(conn, source=NAME, endpoint="resources/vlans", payload=vlans)
        found = [(dev, vid, v.get("vlan_name")) for v in vlans
                 if (dev := id_to_name.get(v.get("device_id")))
                 and (vid := int(v.get("vlan_vlan") or 0))]
        n_vlans = len(found)
        # refresh-by-replace, but never on an empty response: a transient
        # empty payload must not wipe the table until the next good poll
        db.save_device_vlans(conn, source=NAME,
                             rows=[(dev, vid) for dev, vid, _ in found] if vlans else None)
        # Q-BRIDGE only fills gaps in the names, and proves presence. A VLAN
        # that only a device without a name reports adds no row, but keeps one
        seen = {int(v.get("vlan_vlan") or 0) for v in vlans} - {0}
        named = {vid for _, vid, _ in found}
        kept = [(r[0], None) for r in conn.execute("SELECT vid FROM vlans")
                if r[0] in seen - named]
        db.save_vlans(conn, source=NAME, rows=[
            (vid, name) for _, vid, name in found] + kept if seen else None)

        fdb = fetched["fdb"]
        # each MAC-table entry names the VLAN it was learned in (_fdb_vlan).
        # Not every platform reports it (0 = unknown) — on those the routed
        # view falls back to the port's access VLAN.
        vlan_num = {v.get("vlan_id"): int(v.get("vlan_vlan") or 0)
                    for v in vlans if v.get("vlan_id") is not None}
        entries = []
        for e, vid, at, aged in _current_fdb(fdb, vlan_num, port_map):
            where = port_map.get(e.get("port_id"))
            mac = e.get("mac_address") or ""
            if not where or len(mac) != 12:
                continue
            entries.append({"device": where[0], "interface": where[1],
                            "mac": ":".join(mac[i:i + 2] for i in range(0, 12, 2)),
                            "vlan": vid, "seen_at": at and at.isoformat(), "aged": aged})
        n_fdb = len(entries)
        # the same empty-response guard. A device whose ports request failed
        # keeps its rows: they resolve through port_map, which lacks its ports
        # this poll (#207)
        db.save_mac_table(conn, source=NAME, rows=entries if fdb else None,
                          unread=list(failed_names))
        summary = (f"{counted(n_devices, 'device')}, {counted(n_ports, 'port')}, "
                   f"{counted(n_links, 'lldp link')}, "
                   f"{counted(n_vlans, 'vlan membership')}, {n_fdb} fdb")
        if settings.librenms_discards:
            summary += f", {counted(fetched['statistics_calls'], 'statistics call')}"
            if fetched["statistics_error"]:
                summary += (f" (stopped after {fetched['statistics_error']}; "
                            "discards skipped for the rest)")
        if fetched["addresses_error"]:
            summary += (f"; addresses request failed ({fetched['addresses_error']}), "
                        "kept from the last good poll")
        if failed_names:
            summary += ("; ports request failed on "
                        + ", ".join(f"{n} ({err})" for n, err in failed_names.items())
                        + ", kept from the last good poll")
        return summary


register(LibreNmsCollector())
