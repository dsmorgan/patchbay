"""The shared check rules: what deserves attention, and since when.

This module is the one place the attention rules live — the Overview's
attention list, the /alerts page, and /drift all render what it computes,
and the alert engine (`alerting.py`, ADR-0003) evaluates the same items
rather than a rule set of its own. It deliberately imports no web
framework, so the poller can run the rules without dragging FastAPI in.

Every item carries a stable `key` (its identity across polls), the `rule`
that raised it (a row in `alerting.RULES`), a `category`, a `severity`,
and — once the poll path has seen it — `first_seen`. First-seen is the
alert's `raised_at`, recorded at poll time, not page-view time: "when did
patchbay first notice" is a fact about the polling, and a page that nobody
looked at for a week must not reset it.
"""
from __future__ import annotations

import ipaddress
import json
import math
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import quote

from . import db, silences, wizard
from .place import place
from .sources import split_login

STALE_MIN = 15  # same rule the top bar uses

# category -> the short label the summary strip and filters show
CATEGORIES = {"device": "devices", "link": "links", "gateway": "gateways",
              "ipam": "IPAM", "source": "sources", "config": "config changes",
              "tunnel": "tunnels", "port": "ports"}

# Rule parameter defaults (ADR-0003 Decision 4). They live here, beside the
# rules that read them; alerting.RULES seeds them into alert_rules, and a
# site's edits there override them.
DEVICE_DOWN_ROLES = ["switch", "ap", "firewall", "router", "hypervisor"]
GATEWAY_LOSS_PCT = 5.0

# Roles whose cables a known-cable record (#79) holds past the evidence
# TTL: the device-down rule's default watch list, fixed here rather than
# following a site's edits to that rule's `roles`, so tuning device-down
# never changes what link-down remembers.
INFRA_ROLES = frozenset(DEVICE_DOWN_ROLES)

# app_state key: the devices that were already down when they first got a role
# (#681), as a JSON list. device-down is about a device that goes down, so it
# leaves each one alone until its source has seen it up
DOWN_BEFORE_ROLE = "down_before_role"

# How long a known cable (#79) that is no longer reported and has not been
# seen up is remembered: a decommissioned switch must not alert forever.
# The link-down rule's `retain_days` parameter.
CABLE_RETAIN_DAYS = 30

# ifOperStatus values that mean the cable carries nothing. `notPresent`
# and `dormant` describe hardware and power states, not a pulled cable.
PORT_DOWN_STATES = {"down", "lowerlayerdown"}

# Explicit "this gateway is gone" states: pfSense's mapped `down` and
# OPNsense's `Offline`. Unknown and pending mean the monitor has
# no data yet, which the loss threshold and stale-source rule cover better
# than a critical alert would.
GATEWAY_DOWN_STATES = {"down", "offline"}

# The matching "healthy" words: OPNsense's collector writes `Online`,
# pfSense's `up`.
GATEWAY_UP_STATES = {"online", "up"}


def gateway_state(status: str | None) -> str:
    """`up`, `down`, `unmonitored`, or `unknown` for a stored gateway status,
    whichever firewall wrote it. The UI draws from this and the alert rule from
    GATEWAY_DOWN_STATES, so the two can't read the same row differently, except
    for a gateway that someone forced down: it is down, and raises no alert."""
    s = (status or "").lower()
    if s in GATEWAY_UP_STATES:
        return "up"
    if s in GATEWAY_DOWN_STATES or s == db.GATEWAY_FORCED_DOWN:
        return "down"
    if s == db.GATEWAY_UNMONITORED:
        return "unmonitored"
    return "unknown"

# How long an event (config changed, snapshot failed) stays on the attention
# list. The alert engine notifies it once; the list keeps it readable for a
# day so the person who missed the notification still sees it.
EVENT_WINDOW_S = 24 * 3600

# consecutive failed dispatch cycles before an alert transport is itself an
# item (ADR-0003 Decision 1): one blip is a retry, three is a dead receiver
TRANSPORT_FAILURES_ALERT = 3


def human_speed(bps) -> str:
    if not bps:
        return "-"
    return f"{bps / 1e9:g}G" if bps >= 1_000_000_000 else f"{bps / 1e6:g}M"


def human_size(size: int) -> str:
    """A file size in words: "512 bytes", "1.1 MB" (decimal units)."""
    if size < 1000:
        return f"{size} bytes"
    for unit in ("kB", "MB", "GB"):
        size /= 1000
        if round(size, 1) < 1000:
            break
    return f"{size:.1f} {unit}"


def human_age(mins) -> str:
    """Data age: minutes while they're readable, then hours, then days —
    "967 min ago" is arithmetic homework, "16 h ago" is a fact. The header,
    the stale-source item, and base.html's client-side ticker all apply the
    same breakpoints. None, a source that has never succeeded, is "never"."""
    if mins is None:
        return "never"
    m = round(mins)
    if m < 60:
        return f"{m} min"
    if m < 2880:
        return f"{m / 60:.0f} h"
    return f"{m / 1440:.0f} d"


@dataclass(frozen=True)
class SourceFreshness:
    """One source's freshness (#183). `finished` is when its last
    successful collection ended and `started` when it began (None when
    only a raw payload vouches for it, as on a database from before #183);
    both None for a source that has never succeeded, which is stale."""
    source: str
    started: float | None
    finished: float | None
    age_minutes: float | None
    stale: bool


def configured_sources(settings) -> list[str]:
    """The collectors `settings` configures, sorted: the sources freshness
    is judged for. A collector whose own check raises (a broken plugin) is
    left out rather than failing every page and the alert rules."""
    from .collectors import all_collectors, check_configured

    out = [name for name, collector in all_collectors().items()
           if check_configured(name, collector, settings)[0]]
    # one whose credential can't be read, or whose settings aren't complete, is
    # failing, not removed
    return sorted({*out, *getattr(settings, "unusable", ()), *getattr(settings, "incomplete", ())})


def source_freshness(conn: sqlite3.Connection, settings=None, *,
                     now: float | None = None) -> dict[str, SourceFreshness]:
    """Each source's last successful collection and whether it is stale,
    by source name, sorted. The one freshness answer: the top bar, /ops,
    the stale-source rule, MCP `freshness`, and find's stale flag all read
    it, so they agree.

    The sources are the collectors `settings` configures, each listed
    whether or not it has ever succeeded: one that never has is stale with
    no age. A removed source drops out at once. When `settings` configures
    none, or is None (`patchbay mcp` run with only PATCHBAY_DB), they are
    the sources the last poll configured (db.saved_configured_sources),
    and before any poll has recorded those, the sources the database has
    records for.

    The last success is the poll's record (db.record_source_success), or
    the newest raw payload when that is newer: a database from before the
    record has only payloads, and they cover a source until its first poll
    on this version records it."""
    from .collectors import all_collectors

    now = db.now() if now is None else now
    recorded = db.source_successes(conn)
    raw = {r["source"]: r["at"] for r in conn.execute(
        "SELECT source, MAX(fetched_at) AS at FROM raw_payloads GROUP BY source")}
    names = configured_sources(settings) if settings is not None else []
    if set(names) <= set(getattr(settings, "incomplete", ())) - set(all_collectors()):
        # none, or only sources whose plugins this process doesn't have (#718)
        names = db.saved_configured_sources(conn) or names or sorted(set(recorded) | set(raw))
    # one that waits for something on Settings and has never had data isn't
    # stale (#672). One that did have data stays, so its age still shows
    waiting = db.waiting_sources(conn)
    started_at = db.get_state(conn, wizard.INSTALLED)
    tried, polled = db.saved_configured_sources(conn), db.last_poll_ts(conn)
    # nor is one that no poll has tried yet (#683), while the next poll is due soon: on a
    # new install, and after you add a source. A poller that stopped ends that
    due = (wizard.starting(wizard.installed_at(started_at), now) if polled is None else
           tried is not None and now - polled <= STALE_MIN * 60)
    faulty = {*getattr(settings, "unusable", ()), *getattr(settings, "incomplete", ())}
    out = {}
    for name in names:
        rec = recorded.get(name, {})
        started, finished = rec.get("started"), rec.get("finished")
        if raw.get(name) is not None and (finished is None or raw[name] > finished):
            started, finished = None, raw[name]
        if finished is None and (name in waiting or due and name not in (tried or ())
                                 and name not in faulty):
            continue
        # a record from ahead of a clock stepped back reads as just now
        age = None if finished is None else round(max(0.0, now - finished) / 60, 1)
        out[name] = SourceFreshness(source=name, started=started, finished=finished,
                                    age_minutes=age,
                                    stale=age is None or age > STALE_MIN)
    return out


def source_ages(conn: sqlite3.Connection, settings=None) -> dict[str, float | None]:
    """{source: minutes since its last successful collection}, None for a
    source that has never succeeded: source_freshness, as the pages'
    header and the snapshot show it."""
    return {s: f.age_minutes for s, f in source_freshness(conn, settings).items()}


def poll_age(ts: float | None, now: float | None = None) -> float | None:
    """Minutes since `ts`, when the last poll finished (db.last_poll_ts),
    None before the first poll. The header shows it beside the data age
    (#290): a poll that keeps running while a source fails is a working
    poller with stale data, not a dead one."""
    if ts is None:
        return None
    now = db.now() if now is None else now
    # a record from ahead of a clock stepped back reads as just now
    return round(max(0.0, now - ts) / 60, 1)


# The stale-source rule's key: `source:stale:<source>`, one item per source
# (#183). Before that, one item keyed `source:stale` named every stale
# source; alerting.evaluate retires an alert still open under it.
STALE_SOURCE_KEY = "source:stale"


def stale_source_key(source: str) -> str:
    return f"{STALE_SOURCE_KEY}:{source}"


def _stale_order(f: SourceFreshness) -> tuple:
    """Never-succeeded sources first, then the oldest."""
    return (f.age_minutes is not None, -(f.age_minutes or 0), f.source)


# a device nobody has reported for this long is stale whatever its last
# status said — the same window that ages out inferred links (normalize
# EVIDENCE_TTL), so "stale" means one thing across the model
DEVICE_STALE_S = 2 * 3600

# states that mean "not on the network right now" — the routed view's
# routed view's inactive set (routed.py uses this set too), so the rail and
# the map count alike
# "disconnected" is a vCenter host that vCenter cannot reach (#577)
DOWN_STATES = {"down", "disabled", "off", "poweredoff", "notresponding", "disconnected"}


# The roles the Overview draws as cards, by section. The rail's device count
# reads the same table, so it always equals the cards on that page (#567).
OVERVIEW_ROLES = {
    "fabric": ("switch", "router", "firewall"),
    "aps": ("ap",),
    "hypervisors": ("hypervisor",),
}
DEVICE_ROLES = frozenset(r for roles in OVERVIEW_ROLES.values() for r in roles)


def is_guest(role: str | None, parent: str | None) -> bool:
    """A VM or other guest: counted apart from the devices (#567)."""
    return role != "unmanaged-switch" and (role == "vm" or bool(parent))


def device_state(status: str | None, last_seen: float | None, cutoff: float,
                 guest: bool = False) -> str:
    """The one state a device is in: up / down / paused / stale / changing,
    with `off` in place of `down` for a guest. The rail's counts, the Overview
    cards, and every status dot read this, so they cannot disagree (#577).
    Stale outranks status: a box whose collector stopped reporting it two hours
    ago is not "up", whatever it said last. A device whose polling is paused
    (the engine's disable flag, #552) is a decision, not a fault, so it is
    paused, never down. Any word that is not up, down, or paused (upgrading,
    provisioning, a missed heartbeat, unknown, or one nobody has seen before)
    is changing: neither healthy nor failed."""
    state = (status or "").lower()
    if (last_seen or 0) < cutoff:
        return "stale"
    if state == "up":
        return "up"
    if state == "disabled":
        return "paused"
    if state in DOWN_STATES:
        return "off" if guest else "down"
    return "changing"


# the dot's CSS class for each device state
DOT_CLASS = {"up": "up", "down": "down", "paused": "disabled", "stale": "stale",
             "changing": "unknown", "off": "off"}


def _dot_state(d) -> str:
    keys = d.keys() if hasattr(d, "keys") else ()
    role = d["role"] if "role" in keys else None
    parent = d["parent"] if "parent" in keys else None
    seen = d["last_seen"] if "last_seen" in keys else None
    if seen is None and "seen" in keys and d["seen"] is not None:
        seen = db.now() - d["seen"] * 60   # a map node carries minutes, not a time
    if role == "unmanaged-switch":
        seen = db.now()    # a guess, not polled: its status is derived, never aged
    return device_state(d["status"], seen, db.now() - DEVICE_STALE_S,
                        role not in DEVICE_ROLES and is_guest(role, parent))


def device_dot(d) -> str:
    """The CSS class for a device's status dot, from the same state the rail
    counts with. `d` is a devices row (or a dict with status, last_seen, role,
    parent)."""
    return DOT_CLASS[_dot_state(d)]


def device_dot_title(d) -> str:
    """The dot's tooltip: the raw status word, and why the color differs from
    it when the state is not that word's own (paused, stale)."""
    word = d["status"] or "unknown"
    state = _dot_state(d)
    if state == "stale":
        return f"{word} · not reported for {DEVICE_STALE_S // 3600} h"
    if state == "paused":
        return "polling paused"
    return device_status_word(d)


def device_status_word(d) -> str:
    """The status word to show: the source's own, except that a guest that
    is off reads "off", as its gray dot and the rail's count say (#618)."""
    return "off" if _dot_state(d) == "off" else d["status"] or "unknown"


def is_down_status(status: str | None) -> bool:
    """Whether a raw status says the device is off the network: the rail's
    down states, in any case (vCenter writes notResponding)."""
    return (status or "").lower() in DOWN_STATES


def device_totals(conn: sqlite3.Connection) -> dict:
    """The rail's totals (#46, #567). The top level counts the devices the
    Overview shows as cards, split into up / down / paused / stale. `vms`
    counts the guests apart, with `off` for `down`: a VM that is off is
    usually off on purpose, and must not raise the number that says a device
    failed. A virtualized firewall is a device, not a VM, so it counts once.
    A state that is none of those (upgrading, provisioning, unknown) counts as
    changing, so the buckets add up to the total. A row that is neither (an inferred
    unmanaged switch, a host with no role) is on no card and in no count: the
    Overview lists the hosts apart (`other_devices`)."""
    cutoff = db.now() - DEVICE_STALE_S
    tot: dict = {"total": 0, "up": 0, "down": 0, "paused": 0, "stale": 0,
                 "changing": 0}
    vms = {"total": 0, "up": 0, "off": 0, "paused": 0, "stale": 0, "changing": 0}
    for r in conn.execute("SELECT role, parent, status, last_seen FROM devices"):
        if r["role"] in DEVICE_ROLES:
            counts, guest = tot, False
        elif is_guest(r["role"], r["parent"]):
            counts, guest = vms, True
        else:
            continue
        counts["total"] += 1
        counts[device_state(r["status"], r["last_seen"], cutoff, guest)] += 1
    return {**tot, "vms": vms}


def other_devices(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """The devices that a source reports and that the Overview has no card for:
    a server, a NAS, a printer, or gear that patchbay can't place (#681). The
    guests and the inferred switches aren't among them."""
    return [r for r in conn.execute("SELECT * FROM devices ORDER BY name")
            if r["role"] not in DEVICE_ROLES and r["role"] != "unmanaged-switch"
            and not is_guest(r["role"], r["parent"])]


def gateway_loss_limit(conn: sqlite3.Connection) -> float:
    """The gateway-degraded rule's `loss` threshold, in percent."""
    try:
        return float(rule_params(conn, "gateway-degraded",
                                 {"loss": GATEWAY_LOSS_PCT})["loss"])
    except (TypeError, ValueError, sqlite3.Error):
        return GATEWAY_LOSS_PCT


def loss_over(gateway, limit: float) -> float | None:
    """A gateway row's loss if it is over `limit`, else None."""
    loss = _loss_pct(gateway["loss"])
    return loss if loss is not None and loss > limit else None


# worst first, as worst_count ranks the colors
_GATEWAY_ORDER = ("down", "unknown", "unmonitored", "up")


def current_gateways(conn: sqlite3.Connection) -> list[dict]:
    """The gateways that the Overview shows and the rail counts (#767): each one
    that a source reported in the last DEVICE_STALE_S, worst state first, then by
    name. `state` is gateway_state's, except that an up one that loses more than
    the alert rule allows is `unknown` (amber). `over` is that threshold, for
    each one that isn't down and loses more."""
    limit = gateway_loss_limit(conn)
    out = []
    for r in conn.execute("SELECT * FROM gateways WHERE last_seen >= ?",
                          (db.now() - DEVICE_STALE_S,)):
        state, over = gateway_state(r["status"]), None
        if state in ("up", "unknown") and loss_over(r, limit) is not None:
            state, over = "unknown", f"{limit:g}"
        out.append({**dict(r), "state": state, "over": over})
    return sorted(out, key=lambda g: (_GATEWAY_ORDER.index(g["state"]), g["name"]))


def gateway_totals(conn: sqlite3.Connection) -> dict:
    """The rail's count of current_gateways, by state. A silenced alert changes
    nothing, as for devices."""
    tot = dict.fromkeys(("total", *_GATEWAY_ORDER), 0)
    for g in current_gateways(conn):
        tot["total"] += 1
        tot[g["state"]] += 1
    return tot


def gateway_devices(conn: sqlite3.Connection, gateways) -> dict[str, str]:
    """{gateway name: the stored name of its firewall}, as its source said to
    save_gateways. A gateway is left out when that source named none or one that
    isn't stored, or when two sources list a gateway by the name, which only one
    row can hold."""
    from .normalize import stored_name_resolver

    listings = db.gateway_listings(conn).values()
    resolve = stored_name_resolver(conn)
    stored = {r[0] for r in conn.execute("SELECT name FROM devices")}
    out = {}
    for g in gateways:
        said = [e["device"] for e in listings if g["name"] in e["names"]]
        if len(said) == 1 and said[0] and (name := resolve(said[0])) in stored:
            out[g["name"]] = name
    return out


def worst_count(counts: dict) -> tuple[str, int] | None:
    """The collapsed rail's one status (#651): the dot class and the count of
    the worst level present in one half of `device_totals`, or in
    `gateway_totals`. The levels are the dots' own colors: red is down, amber is
    stale, paused, changing, or unknown, grey is off or not monitored, and green
    means that everything is up. None when nothing counts."""
    for dot, states in (("down", ("down",)),
                        ("stale", ("stale", "paused", "changing", "unknown")),
                        ("off", ("off", "unmonitored")), ("up", ("up",))):
        n = sum(counts.get(s, 0) for s in states)
        if n:
            return dot, n
    return None


def link_speed_bps(a: int | None, b: int | None) -> int | None:
    """A link's speed from its two ends, or None when neither reports one.
    The slowest known end wins: Ethernet negotiates one rate for the cable,
    so a slow reading is the conservative one, and which end sorts first
    must not change the answer. The map's edge (`edge_speed`), its link
    data, and the slow-link check all use this one rule."""
    known = [v for v in (a, b) if v and v > 0]
    return min(known) if known else None


def speed_tier(bps: int | None) -> str:
    """"" | "slow" (<=100M) | "vslow" (<=10M) — the one shared threshold the
    map's edge styling (`edge_speed`) and the slow-link check both apply, so
    a link that reads "slow" on the map reads the same way here."""
    if not bps:
        return ""
    return "vslow" if bps <= 10_000_000 else "slow" if bps <= 100_000_000 else ""


def rule_params(conn: sqlite3.Connection, name: str, defaults: dict) -> dict:
    """A rule's parameters: the catalog defaults under the site's stored
    edits (alert_rules.params). A missing row or unreadable JSON means the
    defaults, so a rule never stops checking because its row is damaged."""
    row = conn.execute("SELECT params FROM alert_rules WHERE name = ?",
                       (name,)).fetchone()
    try:
        stored = json.loads(row[0]) if row and row[0] else {}
    except ValueError:
        stored = {}
    return {**defaults, **(stored if isinstance(stored, dict) else {})}


def _roles(value) -> set[str]:
    if isinstance(value, str):
        value = value.split(",")
    return {str(r).strip().lower() for r in value or () if str(r).strip()}


def _loss_pct(value) -> float | None:
    """`0.0 %`, `12%`, or a bare number; None when the source said nothing
    parseable, which is no opinion rather than zero loss."""
    m = re.search(r"-?\d+(?:\.\d+)?", str(value or ""))
    return float(m.group()) if m else None


def ip_sort_key(ip: str):
    try:
        a = ipaddress.ip_address(ip)
        return (a.version, int(a))
    except ValueError:
        return (99, 0)


def ipam_link(settings, row) -> str | None:
    """Deep link into the IPAM's own UI, when it gave us its object ids.

    phpIPAM address pages want three internal ids; an IPAM that doesn't
    populate them (or a future NetBox collector) simply gets no link.
    """
    # a link in a page: never with a login that the address can carry
    base = split_login(settings.ipam_url or "")[0].rstrip("/")
    base = base.removesuffix("/api")
    if base and row["ipam_id"] and row["ipam_subnet_id"] and row["ipam_section_id"]:
        return (f"{base}/index.php?page=subnets&section={row['ipam_section_id']}"
                f"&subnetId={row['ipam_subnet_id']}&sPage=address-details"
                f"&ipaddrid={row['ipam_id']}")
    return None


def default_routes(conn: sqlite3.Connection) -> list[dict]:
    """One default route per router that holds one: {device, gateway,
    interface}. A discard or reject default (flag B or R) is no way out.
    With an IPv4 and an IPv6 default, the first by protocol (IPv4) wins.
    The routed view's clouds and `wan_networks` both read this, so they
    agree on which way out a router has."""
    out: list[dict] = []
    for r in conn.execute(
            "SELECT device, gateway, interface, flags FROM routes WHERE "
            "destination IN ('0.0.0.0/0', '::/0') ORDER BY device, proto"):
        if any(f in (r["flags"] or "") for f in ("B", "R")):
            continue
        if any(d["device"] == r["device"] for d in out):
            continue
        out.append({"device": r["device"], "gateway": r["gateway"],
                    "interface": r["interface"]})
    return out


def _iface_networks(ip: str | None, ip6: str | None):
    """The networks an interface's addresses sit in, as (address, network);
    an address stored without its prefix gives none."""
    for addr in (ip, ip6):
        a, _, prefix = (addr or "").partition("/")
        if not a or not prefix:
            continue
        try:
            ifc = ipaddress.ip_interface(f"{a.split('%')[0]}/{prefix}")
        except ValueError:
            continue
        yield ifc.ip, ifc.network


def wan_networks(conn: sqlite3.Connection) -> list[dict]:
    """The networks the default routes leave on (#171), from the address
    and prefix on each exit interface (`default_routes`): {device,
    interface, ip, cidr}. IPAM leaves the carrier's network undocumented
    by design, so the router's own interface config is the only record of
    it. A host prefix (/32, /128) or a link-local address names no
    network, and an address stored without its prefix gives none. A
    network that overlaps a documented subnet, or holds a network on
    another router interface, is no carrier's network: a wide private WAN
    prefix behind double NAT can hold internal networks. (An HA partner's
    WAN interface on the same network doesn't count against it.) The
    routed view draws these subnets on the WAN rail; drift leaves
    addresses in them off its external list."""
    exits = {(d["device"], d["interface"]) for d in default_routes(conn)
             if d["interface"]}
    if not exits:
        return []
    documented = [n for n in (_net_of(r[0]) for r in conn.execute(
        "SELECT cidr FROM subnets")) if n is not None]
    inside = []
    cands = []
    for r in conn.execute(
            "SELECT d.name AS dev, d.role, i.name AS iface, i.ip, i.ip6 "
            "FROM interfaces i JOIN devices d ON d.id = i.device_id "
            "ORDER BY d.name, i.name"):
        is_exit = (r["dev"], r["iface"]) in exits
        if not is_exit and r["role"] not in ("firewall", "router"):
            continue
        for ip, net in _iface_networks(r["ip"], r["ip6"]):
            if net.prefixlen == net.max_prefixlen or ip.is_link_local:
                continue
            if is_exit:
                cands.append({"device": r["dev"], "interface": r["iface"],
                              "ip": str(ip), "cidr": str(net)})
            else:
                inside.append(net)

    def clear(net) -> bool:
        return not any(n.version == net.version and n.overlaps(net)
                       for n in documented) and not any(
            n.version == net.version and n != net and n.overlaps(net)
            for n in inside)

    return [w for w in cands if clear(ipaddress.ip_network(w["cidr"]))]


def _net_of(cidr: str | None):
    try:
        return ipaddress.ip_network(cidr or "", strict=False)
    except ValueError:
        return None


def router_addresses(conn: sqlite3.Connection) -> set[str]:
    """Every address on a firewall's or router's own interfaces, without
    its prefix: the WAN address and each network's gateway address."""
    out = set()
    for r in conn.execute(
            "SELECT i.ip, i.ip6 FROM interfaces i JOIN devices d "
            "ON d.id = i.device_id WHERE d.role IN ('firewall', 'router')"):
        for addr in (r["ip"], r["ip6"]):
            a = _addr_of(addr)
            if a is not None:
                out.add(str(a))
    return out


def device_addresses(conn: sqlite3.Connection) -> set[str]:
    """Every address an up device holds, without its prefix: its
    management address and its interfaces' addresses. A device counts
    while its collector reported it within DEVICE_STALE_S and its status
    isn't a down state, the rail's rule; an interface counts while the
    device's last report still listed it, so a deleted VLAN interface
    holds nothing."""
    cutoff = db.now() - DEVICE_STALE_S
    out = set()
    rows = conn.execute(
        "SELECT d.mgmt_ip AS ip, NULL AS ip6, d.status, d.last_seen FROM devices d "
        "UNION ALL SELECT i.ip, i.ip6, d.status, "
        "MIN(COALESCE(d.last_seen, 0), COALESCE(i.last_seen, 0)) "
        "FROM interfaces i JOIN devices d ON d.id = i.device_id")
    for r in rows:
        if ((r["last_seen"] or 0) < cutoff
                or (r["status"] or "").lower() in DOWN_STATES):
            continue
        for addr in (r["ip"], r["ip6"]):
            a = _addr_of(addr)
            if a is not None:
                out.add(str(a))
    return out


def _addr_of(value: str | None):
    """An address from `192.0.2.1`, `192.0.2.1/24`, or `fe80::1%em0`;
    None when it isn't one."""
    try:
        return ipaddress.ip_address(
            (value or "").split("/")[0].split("%")[0])
    except ValueError:
        return None


# how far apart two sightings of one address can be and still count as the
# same poll's word on it (#198): the stale-source threshold, so a source
# that missed a poll is still current while a previous holder's sighting,
# kept for days, is not
SIGHTING_CURRENT_S = STALE_MIN * 60


def address_holders(conn: sqlite3.Connection,
                    scopes: Iterable[str] | None = None) -> dict[str, dict]:
    """Who holds each observed address, as drift judges it: ip -> {mac,
    hostname, reported_hostname, last_seen, device, interface, source}.

    The candidates for an address are its address_sightings plus every
    endpoint row at it (rows a source wrote without sightings: another
    collector's, or older than the upgrade). Only current candidates
    count, those within SIGHTING_CURRENT_S of the newest (#185: an older
    one is a previous holder, whatever its kind). Among those the kind
    decides (#198), in db.SIGHTING_KINDS order, then a bare endpoint row;
    then the newest, then one whose MAC has a hostname. So a bridge's MAC
    that ARP or the wireless controller places at the addresses behind it
    loses each to that address's lease, and still holds the address of
    its own lease. The hostname and placement are the MAC's endpoint row's,
    as before: a display name, which can be a controller's alias, a
    reverse-DNS name, or a name IPAM lent.

    reported_hostname is the holder's DHCP hostname from its
    current sightings of the address (#205), which drift compares with
    IPAM's: an active lease's, then a static mapping's, then the wireless
    controller's DHCP hostname field (db.save_sightings records no other);
    None when it has none. With `scopes`, only addresses whose
    `db.address_scope` is in it are considered."""
    allowed = None if scopes is None else set(scopes)

    def keep(ip: str | None) -> bool:
        return ip is not None and (allowed is None or db.address_scope(ip) in allowed)

    ranks = {k: i for i, k in enumerate(db.SIGHTING_KINDS)}
    bare = len(ranks)
    eps = {r["mac"]: r for r in conn.execute("SELECT * FROM endpoints")}
    cands: dict[str, list[tuple]] = {}
    for r in conn.execute("SELECT * FROM address_sightings"):
        if keep(r["ip"]):
            cands.setdefault(r["ip"], []).append(
                (ranks.get(r["kind"], bare), r["last_seen"] or 0, r["mac"], r["source"], 0,
                 r["hostname"]))
    for r in eps.values():
        if keep(r["ip"]):
            cands.setdefault(r["ip"], []).append(
                (bare, r["last_seen"] or 0, r["mac"], r["source"], r["id"], None))

    def order(c: tuple) -> tuple:
        rank, seen, mac, _, eid, _ = c
        e = eps.get(mac)
        return (rank, -seen, not (e is not None and e["hostname"]), eid, mac)

    out: dict[str, dict] = {}
    for ip, cs in cands.items():
        newest = max(c[1] for c in cs)
        current = [c for c in cs if c[1] >= newest - SIGHTING_CURRENT_S]
        _, seen, mac, source, _, _ = min(current, key=order)
        named = [c for c in current if c[2] == mac and c[5]]
        e = eps.get(mac)
        out[ip] = {"mac": mac, "last_seen": seen, "source": source,
                   "reported_hostname": (min(named, key=lambda c: (c[0], -c[1]))[5]
                                         if named else None),
                   "hostname": e["hostname"] if e is not None else None,
                   "device": e["device"] if e is not None else None,
                   "interface": e["interface"] if e is not None else None}
    return out


def same_host_judge(conn: sqlite3.Connection):
    """A function (hostname, ipam_mac, live_mac) -> the switch ports where
    the live MAC is another port of the host IPAM names (#313), or None
    when it may be another device.

    A bond in balance-alb mode answers ARP with another NIC's MAC than the
    one IPAM records. Only evidence that the device taking the address
    can't forge ties the live MAC to the host: a name in LLDP or DHCP is
    whatever that device says it is, and the IPAM record under test is
    the claim being checked (IPAM lends its name to whichever MAC holds
    the address; an ARP entry's name is the address's reverse DNS). So the
    live MAC counts as the host's when:

    - IPAM names a host for the address, and its MAC is in some switch
      port's MAC table: another port means the documented one is there
      too. A weak check only: LibreNMS keeps an entry for days after the
      switch drops it, so a NIC replaced on the same cable reads as
      another port until then;
    - the switches learn the live MAC on at least one port that leads to
      the host, and on no port that leads elsewhere. A port leads to the
      host when the operator declared its cable to the host, or when a
      cable (LLDP, the controller, fdb-uplink) joins it to a device that
      a collector polls under the host's name, whose own interfaces hold
      both IPAM's MAC and the live one: the device's name can be
      self-reported, its interface table ties the two MACs together. A port
      whose cable leads to a switch with its own MAC table is transit:
      that switch's table says where the MAC lives. Any other cable (an
      unmanaged switch, an access point, another host, a switch without a
      table) or none leads elsewhere;
    - every port that leads to the host learns only the host's MACs: the
      live one, IPAM's, and the device's own interfaces. A port that also
      carries a VM's or a Wi-Fi client's MAC carries hosts other than
      this one, and any of them could hold the address;
    - nothing says the live MAC is someone else: it isn't another
      device's interface (a VM's vNIC is the VM's), nor a wireless
      client's, and no DHCP hostname it reported names another host.
      These only ever keep a conflict, so a forged name can't hide one.

    Entries on a down or mirror port say nothing (residue_ports). A
    declared cable is the operator's word, kept until they change it."""
    from .normalize import Aliases, canon_mac, real_mac, residue_ports

    aliases = Aliases(conn)
    residue = set(residue_ports(conn))
    learned: dict[str, set[tuple[str, str]]] = {}
    on_port: dict[tuple[str, str], set[str]] = {}
    tables: set[str] = set()
    for r in conn.execute("SELECT DISTINCT device, interface, mac FROM fdb"):
        tables.add(r["device"])
        port, m = (r["device"], r["interface"]), canon_mac(r["mac"])
        if port not in residue:
            learned.setdefault(m, set()).add(port)
            on_port.setdefault(port, set()).add(m)
    # what each end of a cable is, by link source; declared is the
    # operator's word, every other source names a device
    far: dict[tuple[str, str], set[tuple[str, bool]]] = {}
    for r in conn.execute(
            "SELECT a_device, a_interface, b_device, b_interface, source FROM links"):
        stated = r["source"] == "declared"
        far.setdefault((r["a_device"], r["a_interface"]), set()).add((r["b_device"], stated))
        far.setdefault((r["b_device"], r["b_interface"]), set()).add((r["a_device"], stated))
    # LLDP can store a port by its description, the MAC table by its ifName.
    # Only a description that names one port, and no port by name, says which
    by_descr: dict[tuple[str, str], list[str]] = {}
    names: set[tuple[str, str]] = set()
    for r in conn.execute(
            "SELECT d.name AS dev, i.name AS ifname, i.description AS descr "
            "FROM interfaces i JOIN devices d ON d.id = i.device_id"):
        names.add((r["dev"], r["ifname"]))
        if r["descr"]:
            by_descr.setdefault((r["dev"], r["descr"]), []).append(r["ifname"])
    for (dev, descr), ifnames in by_descr.items():
        if (len(ifnames) == 1 and (dev, descr) in far and (dev, descr) not in names):
            far.setdefault((dev, ifnames[0]), set()).update(far[(dev, descr)])
    # each MAC a collector lists as a device's own interface, and the
    # device's host name; inferred and declared switches list none
    owner: dict[str, set[str]] = {}
    own_macs: dict[str, set[str]] = {}
    dev_macs: dict[str, set[str]] = {}
    for r in conn.execute(
            "SELECT d.name AS dev, i.mac FROM interfaces i JOIN devices d "
            "ON d.id = i.device_id WHERE i.mac IS NOT NULL "
            "AND d.source NOT IN ('declared', 'inference')"):
        if m := real_mac(r["mac"]):
            h = aliases.host(r["dev"])
            owner.setdefault(m, set()).add(h)
            own_macs.setdefault(h, set()).add(m)
            dev_macs.setdefault(r["dev"], set()).add(m)
    aps = {r[0] for r in conn.execute("SELECT name FROM devices WHERE role = 'ap'")}
    wireless = {canon_mac(r[0]) for r in conn.execute(
        "SELECT mac FROM address_sightings WHERE kind = 'client'")}
    wireless |= {canon_mac(r["mac"]) for r in conn.execute(
        "SELECT mac, device FROM endpoints WHERE device IS NOT NULL") if r["device"] in aps}
    dhcp_names: dict[str, set[str]] = {}
    for r in conn.execute("SELECT mac, hostname FROM address_sightings "
                          "WHERE hostname IS NOT NULL AND hostname != ''"):
        dhcp_names.setdefault(canon_mac(r["mac"]), set()).add(aliases.host(r["hostname"]))

    def leads_to_host(port: tuple[str, str], host: str, doc: str,
                      live: str) -> bool | None:
        """True: the port's cable leads to the host; None: it's transit;
        False: it leads elsewhere, or nowhere known. A discovered cable's
        far end is the host only when that device's own interfaces hold
        both IPAM's MAC and the live one: a polled device's name can be
        what it says it is (SNMP sysName), its interface table is not."""
        ends = far.get(port, set())
        hosts = {aliases.host(e) for e, _ in ends}
        if hosts == {host}:
            return any(stated or {doc, live} <= dev_macs.get(e, set())
                       for e, stated in ends)
        if ends and {e for e, _ in ends} <= tables:
            return None
        return False

    def judge(hostname: str | None, ipam_mac: str | None,
              live_mac: str | None) -> list[tuple[str, str]] | None:
        host = aliases.host(hostname) if hostname else ""
        doc, live = real_mac(ipam_mac), real_mac(live_mac)
        if not host or not doc or not live or not learned.get(doc):
            return None
        if owner.get(live, {host}) != {host} or live in wireless:
            return None
        # a clipped DHCP name still agrees, as drift's hostname check has it
        if any(not (n.startswith(host) or host.startswith(n))
               for n in dhcp_names.get(live, ())):
            return None
        mine = {live, doc} | own_macs.get(host, set())
        ours = []
        for port in sorted(learned.get(live, ())):
            lead = leads_to_host(port, host, doc, live)
            if lead is False or (lead and not on_port.get(port, set()) <= mine):
                return None
            if lead:
                ours.append(port)
        return ours or None

    return judge


def drift_report(conn: sqlite3.Connection, settings) -> dict:
    """Shared by /drift and the IPAM check, so "is IPAM in sync?" is one
    query. /drift renders this dict unchanged (plus its own `ages`); the
    check uses only `len(conflicts)` and `have_ipam`. `same_host` lists the
    addresses whose live MAC is another port of the host IPAM names
    (#313): they count as in sync, never as conflicts."""
    from .normalize import canon_mac

    nets = []
    for r in conn.execute("SELECT cidr FROM subnets"):
        try:
            nets.append((ipaddress.ip_network(r["cidr"], strict=False), r["cidr"]))
        except ValueError:
            pass

    def subnet_of(ip: str) -> str | None:
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return None
        best = None
        for net, cidr in nets:
            if a in net and (best is None or net.prefixlen > best[0].prefixlen):
                best = (net, cidr)
        return best[1] if best else None

    all_ipam = {r["ip"]: r for r in conn.execute("SELECT * FROM ipam_addresses")}
    drift_scopes = getattr(settings, "address_drift_scopes", None)
    allowed = None if drift_scopes is None else set(drift_scopes)
    ipam = {ip: r for ip, r in all_ipam.items()
            if allowed is None or db.address_scope(ip) in allowed}
    observed = address_holders(conn, drift_scopes)
    # addresses an up device holds itself (#185): its management address
    # and its interfaces'. A firewall never sees its own addresses in ARP,
    # so without these a documented gateway address always reads unseen.
    held = device_addresses(conn)

    def short(h: str | None) -> str:
        from .normalize import canonical_name   # normalize imports us
        return canonical_name(h or "")

    # the carrier's network and the routers' own addresses (#171): IPAM
    # leaves them out by design, so they are neither drift nor external
    wan_nets = [ipaddress.ip_network(w["cidr"]) for w in wan_networks(conn)]
    own = router_addresses(conn)

    def wan_side(ip: str) -> bool:
        a = _addr_of(ip)
        return a is not None and (str(a) in own or any(
            a.version == n.version and a in n for n in wan_nets))

    undocumented, external, conflicts, in_sync = [], [], [], 0
    # addresses answered by another port of the host IPAM names (#313); the
    # judge reads the MAC tables and cables, so only a MAC conflict builds it
    same_host: list[dict] = []
    judge = None

    def held_by_device(ip: str) -> bool:
        a = _addr_of(ip)
        return a is not None and str(a) in held

    stale_before = db.now() - DEVICE_STALE_S
    for ip in sorted(observed, key=ip_sort_key):
        e, doc = observed[ip], ipam.get(ip)
        if (doc is not None and (e["last_seen"] or 0) < stale_before
                and held_by_device(ip)):
            # an up device holds it now; the endpoint row is a previous
            # holder's, or an old sighting of the device itself
            in_sync += 1
            continue
        if doc is None:
            entry = {
                "ip": ip, "hostname": e["hostname"], "mac": e["mac"],
                "seen_at": (place(e["device"], e["interface"])
                            if e["device"] else e["source"]),
                "subnet": subnet_of(ip),
            }
            # outside every documented subnet = WAN-side neighbors (dynamic
            # carrier addresses) — report as info, not as drift
            if entry["subnet"]:
                undocumented.append(entry)
            elif not wan_side(ip):
                external.append(entry)
            continue
        clean = True
        # the device's DHCP hostname, never the endpoint row's
        # display name (#205): that can be the controller's alias, a
        # reverse-DNS name, or a name IPAM itself lent. No DHCP hostname,
        # no comparison.
        ipam_h, live_h = short(doc["hostname"]), short(e["reported_hostname"])
        # prefix match = same name truncated somewhere (DHCP option 12 is
        # commonly clipped), not drift
        hostname_ok = (not ipam_h or not live_h
                       or ipam_h.startswith(live_h) or live_h.startswith(ipam_h))
        if not hostname_ok:
            conflicts.append({"ip": ip, "kind": "hostname", "link": ipam_link(settings, doc),
                              "ipam": doc["hostname"], "live": e["reported_hostname"]})
            clean = False
        if doc["mac"] and e["mac"] and canon_mac(doc["mac"]) != canon_mac(e["mac"]):
            if judge is None:
                judge = same_host_judge(conn)
            ports = judge(doc["hostname"], doc["mac"], e["mac"])
            if ports:
                same_host.append({"ip": ip, "link": ipam_link(settings, doc),
                                  "hostname": doc["hostname"], "ipam": doc["mac"],
                                  "live": e["mac"],
                                  "seen_at": ", ".join(place(d, p) for d, p in ports)})
            else:
                conflicts.append({"ip": ip, "kind": "mac", "link": ipam_link(settings, doc),
                                  "ipam": doc["mac"], "live": e["mac"]})
                clean = False
        in_sync += clean
    # "documented but quiet" only matters for addresses IPAM claims are
    # fixed assets — DHCP-pool rows going quiet is normal, not drift
    unseen, n_dhcp_quiet = [], 0
    for ip in sorted(ipam, key=ip_sort_key):
        if ip in observed:
            continue
        if held_by_device(ip):
            # live: an up device holds it. Its hostname and MAC aren't
            # compared; a gateway address's IPAM name is rarely the device's.
            in_sync += 1
            continue
        if (ipam[ip]["state"] or "") == "dhcp":
            n_dhcp_quiet += 1
        else:
            unseen.append({**dict(ipam[ip]), "link": ipam_link(settings, ipam[ip])})
    have_ipam = bool(all_ipam)
    pinning, unpinned, pin_checked_at, pin_refusal = _unpinned(conn, settings)
    return {
        "undocumented": undocumented, "external": external, "unseen": unseen,
        "n_dhcp_quiet": n_dhcp_quiet, "conflicts": conflicts, "same_host": same_host,
        "in_sync": in_sync, "have_ipam": have_ipam,
        "pinning": pinning, "unpinned": unpinned, "pin_checked_at": pin_checked_at,
        "pin_refusal": pin_refusal,
    }


def _unpinned(conn: sqlite3.Connection, settings
              ) -> tuple[bool, list[dict], float | None, dict | None]:
    """Whether the mode "Pin LibreNMS devices to their DNS addresses" isn't
    off and LibreNMS is set up (#307, #309), each LibreNMS pin to fix from
    the last pin step, with why, when that step ran, and LibreNMS refusing
    patchbay's writes, as one entry (pins.refusal_entry). Ops lists every
    device; this is only what needs a fix. Nothing while it's off."""
    from . import pins

    if getattr(settings, "librenms_pin_ips", pins.OFF) not in pins.WRITING:
        return False, [], None, None
    state = db.pin_state(conn)
    if state is None:
        # a poll without LibreNMS deletes the state: a site without it
        # hears nothing about pins
        librenms = getattr(settings, "librenms_url", None) and getattr(
            settings, "librenms_token", None)
        return (True, [], None, None) if librenms else (False, [], None, None)
    at = state.get("at")
    return (True, pins.fix_list(state["devices"]),
            at if isinstance(at, (int, float)) else None,
            pins.refusal_entry(pins.refusal(conn), state["devices"]))


def _pin_item(report: dict) -> dict | None:
    """librenms-pin: one item while LibreNMS pins need a fix or LibreNMS
    refuses patchbay's writes; /drift lists them with the reasons, and Ops
    lists every device."""
    stuck = report["unpinned"]
    refusal = report.get("pin_refusal")
    if not stuck and refusal is None:
        return None
    parts = []
    if refusal is not None:
        n = len(refusal["waiting"])
        parts.append("LibreNMS refuses the pin writes"
                     + (f" (HTTP {refusal['status']})" if refusal.get("status") else "")
                     + f": {n} device{'' if n == 1 else 's'} waiting")
    # the problems alone, never the reasons: a failed write's reason quotes
    # LibreNMS's answer, which only /drift and the MCP drift tool show, and
    # this text leaves patchbay for the alert receivers
    if stuck:
        n = len(stuck)
        if n == 1:
            why = f"{stuck[0]['hostname']}: {stuck[0].get('problem')}"
        else:
            counts: dict[str, int] = {}
            for e in stuck:
                counts[str(e.get("problem"))] = counts.get(str(e.get("problem")), 0) + 1
            why = ", ".join(f"{v} {k}" for k, v in sorted(counts.items()))
        parts.append(f"{n} LibreNMS pin{'' if n == 1 else 's'} to fix ({why})")
    return {
        "rule": "librenms-pin",
        "key": "ipam:librenms-pin",
        "category": "ipam",
        "severity": "warn",
        "text": "; ".join(parts),
        "href": "/drift#unpinned",
    }


def _engine_empty(conn: sqlite3.Connection, settings,
                  checked: list[str]) -> list[dict]:
    """engine-empty: an engine that the stack runs listed no devices at the
    last poll, though Settings has some for it (#694)."""
    from . import stack_health
    from .config import environment

    seen, lost = stack_health.lost(conn, environment(), settings)
    if seen:
        checked.append("no engine lost its devices")
    title = {"monitor": "monitoring", "config-backup": "config backup"}
    return [{
        "rule": "engine-empty",
        "key": f"source:{source}:empty",
        "category": "source",
        "severity": "warn",
        "text": f"the {title[role]} engine has {stack_health.lost_text(n)}",
        "href": "/ops",
    } for role, source, n in lost]


def attention_items(conn: sqlite3.Connection, settings, *,
                    now: float | None = None) -> tuple[list[dict], list[str]]:
    """One flat, ordered list of items worth a look, each linking to the page
    that owns the answer — not pre-categorized cards (issue #13). Rules only
    speak when they can actually check something, so `checked` names only
    the checks that ran and the all-clear line can only claim what it
    verified. Device state is category `device`; the Overview lists it
    (#118) beside the cards, which show the same state per device.

    Every item is returned, silenced or not: `silenced` holds the silence
    that covers it (silences.py), or None. Each surface decides what a silenced item means for it."""
    items: list[dict] = []
    checked: list[str] = []

    # slow-link: the slowest known end's speed through speed_tier() — a link
    # with no known speed is not slow, same rule the map uses. A port (or a
    # whole device) silenced keeps its legitimately-slow link quiet.
    links = conn.execute("SELECT * FROM links ORDER BY a_device, a_interface").fetchall()
    if links:
        checked.append("no unexpected slow links")
        speed_of: dict[tuple[str, str], int] = {}
        for r in conn.execute(
                "SELECT d.name AS dev, i.name AS iface, i.speed_bps FROM interfaces i "
                "JOIN devices d ON d.id = i.device_id WHERE i.speed_bps > 0"):
            speed_of[(r["dev"], r["iface"])] = r["speed_bps"]
        for l in links:
            bps = link_speed_bps(
                speed_of.get((l["a_device"], l["a_interface"])),
                speed_of.get((l["b_device"], l["b_interface"])))
            tier = speed_tier(bps)
            if not tier:
                continue
            items.append({
                "rule": "slow-link",
                "key": f"link:{l['a_device']}:{l['a_interface']}:"
                       f"{l['b_device']}:{l['b_interface']}",
                "category": "link",
                "severity": "crit" if tier == "vslow" else "warn",
                "text": f"{place(l['a_device'], l['a_interface'])} ↔ "
                        f"{place(l['b_device'], l['b_interface'])} runs at {human_speed(bps)}",
                "href": f"/topology?focus={quote(l['a_device'], safe='')}",
                "ports": [(l["a_device"], l["a_interface"]),
                          (l["b_device"], l["b_interface"])],
            })

    # drift: only when the site has IPAM at all — no IPAM, no claim. One
    # line; /drift owns the detail.
    report = drift_report(conn, settings)
    if report["have_ipam"]:
        checked.append("IPAM in sync")
        n = len(report["conflicts"])
        if n:
            items.append({
                "rule": "ipam-drift",
                "key": "ipam:conflicts",
                "category": "ipam",
                "severity": "warn",
                "text": f"{n} IPAM conflict{'' if n == 1 else 's'} — "
                        f"records and the network disagree",
                "href": "/drift",
            })
    if report["pinning"] and report["pin_checked_at"] is not None:
        if (db.pin_state(conn) or {}).get("devices"):     # no device, no claim (#700)
            checked.append("LibreNMS pins match DNS")
        if (item := _pin_item(report)) is not None:
            items.append(item)

    # stale-source: one item per source (#183) whose last successful
    # collection is older than STALE_MIN, or that has never succeeded: the
    # same judgment the top bar shows. Keyed by source, so one recovering
    # clears only its own item and a second going stale is news.
    fresh = source_freshness(conn, settings, now=now)
    if fresh:
        checked.append("every source fresh")
        for f in sorted(fresh.values(), key=_stale_order):
            if not f.stale:
                continue
            age = ("never succeeded" if f.age_minutes is None
                   else human_age(f.age_minutes))
            items.append({
                "rule": "stale-source",
                "key": stale_source_key(f.source),
                "category": "source",
                "severity": "warn",
                "text": f"stale source: {f.source} ({age})",
                "href": "/ops",
            })

    items += _engine_empty(conn, settings, checked)

    now = db.now() if now is None else now
    items += _device_down(conn, settings, now, checked, fresh)
    items += _link_down(conn, settings, checked)
    items += _gateway_degraded(conn, settings, now, checked)
    items += _config_changed(conn, settings, now)
    items += _snapshot_failed(conn, now)
    items += _expected_tunnel_missing(conn, now, checked)
    items += _port_canary(conn, settings, now, checked)
    items += _chosen_role_missing(conn, settings, checked, fresh)

    # transport-failing: an alert transport whose last three dispatch cycles
    # failed. Silence about a dead receiver is the one failure the receiver
    # cannot report itself, so the attention list carries it. last_error is
    # redacted at the source (transports._redact); the URL never reaches it.
    transports = conn.execute(
        "SELECT id, name, failures, last_error FROM alert_transports "
        "WHERE enabled = 1 ORDER BY id").fetchall()
    if transports:
        checked.append("alert transports delivering")
        for t in transports:
            if t["failures"] >= TRANSPORT_FAILURES_ALERT:
                items.append({
                    "rule": "transport-failing",
                    "key": f"source:transport:{t['id']}",
                    "category": "source",
                    "severity": "warn",
                    "text": f"alert transport {t['name']} failing "
                            f"({t['failures']} polls): {t['last_error'] or 'no response'}",
                    "href": "/alerts?tab=transports",
                })

    items = _apply_rule_settings(conn, items)
    silences.apply(conn, items, now)
    _hold_for_stale_sources(conn, items)
    order = {"crit": 0, "warn": 1}
    items.sort(key=lambda i: order.get(i["severity"], 2))  # crit first, order kept
    return items, checked


def _apply_rule_settings(conn, items: list[dict]) -> list[dict]:
    """The site's Rules-tab edits, applied here so every surface agrees: a
    disabled rule shows nowhere, and a severity override is the severity
    the attention list, /alerts, and the alert channel all see. An event
    (an item with an `at`) that happened before its rule was last switched
    on happened while it was off, so it shows nowhere either: re-enabling
    a rule must not replay a day of past occurrences as news."""
    rules = {r["name"]: r for r in conn.execute(
        "SELECT name, enabled, severity, enabled_at FROM alert_rules")}
    out = []
    for it in items:
        r = rules.get(it.get("rule"))
        if r is not None and not r["enabled"]:
            continue
        if (r is not None and r["enabled_at"] is not None
                and it.get("at") is not None and it["at"] < r["enabled_at"]):
            continue
        if r is not None and r["severity"]:
            it["severity"] = r["severity"]
        out.append(it)
    return out


def _chosen_role_missing(conn, settings, checked: list[str],
                         fresh: dict[str, SourceFreshness]) -> list[dict]:
    """chosen-role-missing (#697): a role that someone chose names no device, so
    it's in no alert and has no role of its own. The device probably has a new name.
    Only when every source has just answered and the monitoring engine has every device
    of patchbay's list: until then, such as after a restore, it may still come."""
    from . import chosen_roles, settings_store as store, stack_health
    from .settings_view import row_ids

    try:
        doc = store.read(conn).doc
    except store.DeclarationReadError:
        return []
    entries = doc.get("device_roles", [])
    # one that waits for something on Settings has no device to bring
    due = {*(configured_sources(settings) if settings is not None else ())} \
        - set(db.waiting_sources(conn))
    if not entries or not fresh or any(f.stale for f in fresh.values()) \
            or due - set(fresh) or not db.last_poll_was_complete(conn) \
            or stack_health.awaited(conn, doc, settings):
        return []
    checked.append("every chosen role has a device")
    names, resolve = {r[0] for r in conn.execute("SELECT name FROM devices")}, \
        chosen_roles.resolver(conn)
    gone = sorted((e["device"], rid) for rid, e in zip(row_ids("device_roles", entries), entries)
                  if resolve(e["device"]) not in names)
    if not gone:
        return []
    listed = ", ".join(name for name, _ in gone)
    return [{
        "rule": "chosen-role-missing",
        "key": f"chosen-role:{listed}",
        "category": "device",
        "severity": "warn",
        "text": f"{len(gone)} chosen {'role has' if len(gone) == 1 else 'roles have'} "
                f"no device: {listed}",
        "href": f"/settings/devices?show=device_roles&entry={quote(gone[0][1], safe='')}",
    }]


def _device_down(conn, settings, now: float, checked: list[str],
                 fresh: dict[str, SourceFreshness] | None = None) -> list[dict]:
    """device-down: a device in a watched role reports a down state or has
    not been reported for DEVICE_STALE_S, the same definition the rail's
    totals and the alert engine's inhibition use. The all-clear claims it
    (#118) once the Overview lists device items, and only when a device in
    a watched role exists to have been checked.

    A device its own source reported in its last successful collection,
    and has not reported since because that source is stale (`fresh`, the
    stale-source rule's answer), names the source in `stale_source` (#202):
    the outage is the source's. _hold_for_stale_sources then keeps the tag
    only where the stale-source item can carry the page, and the alert
    engine holds what keeps it. A device whose last report said it was
    down, or that its source had already stopped reporting before the
    outage, is never tagged: the outage doesn't explain it.

    A device that was down before it first had a role is left out until it has
    been up (DOWN_BEFORE_ROLE, #681)."""
    fresh = fresh or {}
    roles = _roles(rule_params(conn, "device-down",
                               {"roles": DEVICE_DOWN_ROLES})["roles"])
    cutoff = now - DEVICE_STALE_S
    out = []
    watched = 0
    try:
        before_role = set(json.loads(db.get_state(conn, DOWN_BEFORE_ROLE) or "[]"))
    except (TypeError, ValueError):
        before_role = set()
    skipped = False
    for r in conn.execute("SELECT name, role, status, source, last_seen FROM devices "
                          "ORDER BY name"):
        if (r["role"] or "").lower() not in roles:
            continue
        watched += 1
        status = (r["status"] or "").lower()
        # disabled in the NMS on purpose: a decision, not a fault. It stays
        # in DOWN_STATES, so the engine still inhibits its cables.
        if status == "disabled":
            continue
        if r["name"] in before_role and status in DOWN_STATES:
            skipped = True
            continue
        stale_source = None
        if (r["last_seen"] or 0) < cutoff:
            what = (f"has not been reported for "
                    f"{human_age((now - (r['last_seen'] or 0)) / 60)}"
                    if r["last_seen"] else "has never been reported")
            f = fresh.get(r["source"])
            if (f is not None and f.stale and status not in DOWN_STATES
                    and _in_last_success(r["last_seen"], f)):
                stale_source = r["source"]
        elif status in DOWN_STATES:
            what = f"is {status}"
        else:
            continue
        item = {
            "rule": "device-down", "key": f"device:{r['name']}",
            "category": "device", "severity": "crit",
            "text": f"{r['role']} {r['name']} {what}",
            "href": f"/device/{quote(r['name'], safe='')}", "devices": [r["name"]],
        }
        if stale_source:
            item["stale_source"] = stale_source
        out.append(item)
    if watched and not skipped:      # a down one that isn't listed is no all-clear
        checked.append("every watched device reporting")
    return out


def _in_last_success(last_seen: float | None, f: SourceFreshness) -> bool:
    """Whether a device last reported at `last_seen` was in its source's
    last successful collection: reported no earlier than that collection
    began. A record from before #183 has only the payload's time, so a
    report within STALE_MIN of it counts."""
    if last_seen is None or f.finished is None:
        return False
    began = f.started if f.started is not None else f.finished - STALE_MIN * 60
    return last_seen >= began


_SEVERITY_RANK = {"crit": 0, "warn": 1}

# how many held devices a stale-source item names before "and N more"
_HOLDING_NAMED = 3


def _hold_for_stale_sources(conn, items: list[dict]) -> None:
    """Keep a device-down item's `stale_source` tag only where the source's
    stale-source item carries the page (#202), and make that item say so.

    The stale-source item must be listed (its rule enabled), not silenced,
    and routed somewhere, and its severity must be able to rise to the
    held item's: an operator's severity override that pins it lower leaves
    the device to page for itself. Otherwise the tag goes and the device
    alerts as it would without the hold. A held device's item stays tagged
    whether or not it is silenced itself, so the badge holds it when that
    silence ends.

    The stale-source item takes the worst severity it holds, so a firewall
    that is its own only source, and dies, still pages critical, and its
    text names the devices it holds. Runs after the Rules-tab settings and
    silences, so it judges what the engine will see."""
    rule = conn.execute("SELECT severity, route FROM alert_rules "
                        "WHERE name = 'stale-source'").fetchone()
    pinned = (rule["severity"] or None) if rule else None
    routed_nowhere = bool(rule) and rule["route"] == "none"
    carriers = {it["key"]: it for it in items
                if it["rule"] == "stale-source" and not it.get("silenced")}
    held: dict[str, list[dict]] = {}
    for it in items:
        source = it.get("stale_source")
        if source is None:
            continue
        carrier = carriers.get(stale_source_key(source))
        rank = _SEVERITY_RANK.get(it["severity"], 2)
        if (carrier is None or routed_nowhere
                or (pinned and _SEVERITY_RANK.get(pinned, 2) > rank)):
            del it["stale_source"]
            continue
        held.setdefault(carrier["key"], []).append(it)
    for key, devices in held.items():
        carrier = carriers[key]
        worst = min(devices, key=lambda d: _SEVERITY_RANK.get(d["severity"], 2))
        if (_SEVERITY_RANK.get(worst["severity"], 2)
                < _SEVERITY_RANK.get(carrier["severity"], 2)):
            carrier["severity"] = worst["severity"]
        names = sorted(d["devices"][0] for d in devices)
        more = len(names) - _HOLDING_NAMED
        shown = ", ".join(names[:_HOLDING_NAMED]) + (f" and {more} more" if more > 0 else "")
        carrier["text"] += f", holding {shown}"


def _link_down(conn, settings, checked: list[str]) -> list[dict]:
    """link-down: a stated cable with a port reporting oper down, or one
    its device lost (#491). One item
    per cable, naming both ends in `ports`, so the alert engine's fixed
    inhibition holds it while either end's device is down: an unplugged
    switch is one device-down alert, not one per cable. The rule itself
    does not test the device, because the engine holds an open alert under
    inhibition rather than clearing it.

    The cables are the stated links rows plus the known cables (#79): a
    pulled cable's LLDP or UniFi row expires at the evidence TTL, but its
    record holds the alert until the port comes back up, the operator
    retires the cable, or it ages out, when both ends are infrastructure. A retired cable is skipped unless a
    declaration still states it.

    A cable that the last normalize found moved (#291,
    normalize.moved_cables) is skipped too: it moved, it didn't fail.
    Normalize has already dropped its rows and record; reading its result
    covers a row a collector wrote again since, and keeps the alert in step
    with the map.

    A stale end (no source has reported the port for 2 hours,
    device_view.port_stale) doesn't speak by its last status alone (#491):
    - its last report was down: it stays down, as it was when it raised,
      until a report says otherwise, and the text says "not seen, last
      down". A poll that stopped reporting the port doesn't clear the
      alert;
    - its last report was up: it counts as down once normalize.lost_ports
      says its device lost it, LOST_HOLD_POLLS polls past the stale
      window, while a current source shows the rest of the device. Before
      then, and for good while its device's whole port list is held (a
      failed or empty poll, a device that is down or not polled, a stale
      source), it says nothing. Before #491 it read as up for as long as
      the cable was stated or known.
    An end that its last report shut on purpose (admin down) stays quiet
    either way. The item names both ends whichever spoke, so the engine
    still holds it while either end's device is down, and a silence on
    either port or device covers it."""
    from . import device_view, known_cables, normalize

    cables = known_cables.stated(conn)
    retired = set()
    # the long hold is for infrastructure only (owner decision on #79): a
    # record nobody states any more alerts only while BOTH ends are in an
    # infrastructure role, read now, so a role learned or changed later
    # applies on the next evaluation. Unknown roles are not infrastructure;
    # a desktop's cable behaves as before known cables existed
    infra = {r["name"] for r in conn.execute("SELECT name, role FROM devices")
             if (r["role"] or "").lower() in INFRA_ROLES}
    for r in conn.execute("SELECT * FROM known_cables"):
        ends = known_cables.ends_of(r["a_device"], r["a_interface"],
                                    r["b_device"], r["b_interface"])
        if ends not in cables and not (ends[0][0] in infra and ends[1][0] in infra):
            continue
        cables.setdefault(ends, set())
        if r["retired_at"] is not None:
            retired.add(ends)
    if not cables:
        return []
    checked.append("no stated link down")
    moved = normalize.moved_cables(conn)
    port = {(r["dev"], r["iface"]): r for r in conn.execute(
        "SELECT d.name AS dev, i.name AS iface, i.oper_status, i.admin_status, "
        "i.last_seen FROM interfaces i JOIN devices d ON d.id = i.device_id")}
    lost = normalize.lost_ports(conn, settings)
    out = []
    for ends in sorted(cables):
        declared = "declared" in cables[ends]
        if (ends in retired and not declared) or ends in moved:
            continue
        # an admin-down port was shut on purpose; that is a change, not a fault
        live = [e for e in ends if e in port
                and (port[e]["admin_status"] or "").lower() != "down"]
        down = [e for e in live
                if (port[e]["oper_status"] or "").lower() in PORT_DOWN_STATES]
        gone = [e for e in live if e in lost and e not in down]
        if not down and not gone:
            continue
        (ad, ai), (bd, bi) = ends
        # the text says which ends speak now: a stale end's down is its
        # last word, as the map, which marks it no more, says too
        stale = [e for e in down if device_view.port_stale(port[e])]
        why = []
        if reported := [e for e in down if e not in stale]:
            why.append(", ".join(place(d, i) for d, i in reported) + " reports down")
        if stale:
            why.append(", ".join(place(d, i) for d, i in stale) + " not seen, last down")
        if gone:
            why.append(", ".join(place(d, i) for d, i in gone) + " not seen")
        out.append({
            # sorted ends: lldp and declared rows for one cable share one key
            "rule": "link-down", "key": known_cables.link_down_key(ends),
            "category": "link", "severity": "warn",
            "text": f"{place(ad, ai)} ↔ {place(bd, bi)} is down (" + "; ".join(why) + ")",
            "href": f"/topology?focus={quote((down or gone)[0][0], safe='')}",
            "ports": list(ends),
            # a declared cable is retired by deleting it on /settings
            "retirable": not declared,
        })
    return out


def _gateway_degraded(conn, settings, now: float, checked: list[str]) -> list[dict]:
    """gateway-degraded: crit when the firewall says a gateway is down, warn
    when its loss exceeds the threshold. One key per gateway, so a gateway
    that goes from lossy to down is one alert whose severity rises. A row
    the firewall stopped refreshing is the stale-source rule's to report.
    A gateway that the firewall doesn't monitor is neither up nor a fault, so
    the check leaves it out and doesn't vouch for it (#243). It also leaves
    out one that someone forced down: that was on purpose."""
    every = conn.execute("SELECT * FROM gateways WHERE last_seen >= ? ORDER BY name",
                         (now - DEVICE_STALE_S,)).fetchall()
    left_out = {g["status"] for g in every} & {db.GATEWAY_UNMONITORED, db.GATEWAY_FORCED_DOWN}
    gws = [g for g in every if g["status"] not in left_out]
    if not gws:
        return []
    checked.append(("monitored " if db.GATEWAY_UNMONITORED in left_out else "") + "gateways up"
                   + (", except any forced down" if db.GATEWAY_FORCED_DOWN in left_out else ""))
    limit = gateway_loss_limit(conn)
    out = []
    for g in gws:
        status = (g["status"] or "").lower()
        if status in GATEWAY_DOWN_STATES:
            sev, what = "crit", f"is {g['status']}"
        elif (loss := loss_over(g, limit)) is not None:
            sev, what = "warn", f"loses {loss:g} % (threshold {limit:g} %)"
        else:
            continue
        out.append({
            "rule": "gateway-degraded", "key": f"gateway:{g['name']}",
            "category": "gateway", "severity": sev,
            "text": f"gateway {g['name']} {what}", "href": "/#gateways",
            # a gateway is silenced by its name as a device
            "devices": [g["name"]],
        })
    return out


# --- expected-tunnel-missing (#63) -------------------------------------------
# A declared tunnel (expected_tunnels) is missing when its row is absent, its
# status is not "up" (WireGuard "idle" = stale handshake counts as not up),
# or the row was last refreshed over DEVICE_STALE_S ago. A stale row is
# missing: nothing has confirmed the tunnel since, and the firewall's own
# down or stale state is reported by its own rules. A tunnel whose gateway the
# firewall doesn't monitor is neither up nor missing (#255): the firewall has
# it, and nobody looks. It raises nothing, as such a gateway doesn't, because
# the alert could only clear once someone turns monitoring on, and the check
# says that it left one out. Undeclared tunnels never alert.
def _expected_tunnel_missing(conn, now: float, checked: list[str]) -> list[dict]:
    from . import expected_tunnels

    declared = expected_tunnels.load(conn)
    if not declared:
        return []
    idle_is_down = rule_params(conn, "expected-tunnel-missing",
                               {"idle_is_down": True})["idle_is_down"] is not False
    have = {(r["device"], r["type"], r["name"]): r
            for r in conn.execute("SELECT device, type, name, status, last_seen FROM tunnels")}
    out = []
    unmonitored = False
    for e in declared:
        row = have.get((e["device"], e["type"], e["name"]))
        if row is None:
            why = "is not reported"
        elif (row["last_seen"] or 0) < now - DEVICE_STALE_S:
            why = "was last reported over two hours ago"
        elif row["status"] == db.GATEWAY_UNMONITORED:
            unmonitored = True
            continue
        elif (row["status"] or "").lower() != "up" and not (
                not idle_is_down and (row["status"] or "").lower() == "idle"):
            why = f"is {row['status'] or 'not up'}"
        else:
            continue
        out.append({
            "rule": "expected-tunnel-missing",
            "key": f"tunnel:{e['device']}:{e['type']}:{e['name']}",
            "category": "tunnel", "severity": "warn",
            "devices": [e["device"]],   # for device-scope silences (#62)
            "ports": [(e["device"], "")],   # held while the device is down
            "text": f"expected {e['type']} tunnel {e['name']} on {e['device']} {why}",
            "href": "/routed",
        })
    checked.append("expected tunnels up" + (", except any not monitored" if unmonitored else ""))
    return out


def _config_changed(conn, settings, now: float) -> list[dict]:
    """config-changed (event): a stored revision that has a predecessor from
    the same source, so a device's first capture is a baseline, not a change. The key carries
    the revision id and its hash: ids can be reused after a delete, and a
    config reverting to an earlier state repeats an earlier hash."""
    out = []
    for r in conn.execute(
            "SELECT id, device, fetched_at, sha, message, author "
            "FROM config_revisions cr WHERE fetched_at >= ? AND EXISTS ("
            "  SELECT 1 FROM config_revisions p WHERE p.device = cr.device "
            "  AND p.source IS cr.source "
            "  AND (p.fetched_at < cr.fetched_at "
            "       OR (p.fetched_at = cr.fetched_at AND p.id < cr.id))) "
            "ORDER BY fetched_at DESC, id DESC", (now - EVENT_WINDOW_S,)):
        detail = " — ".join(x for x in (r["message"], r["author"]) if x)
        out.append({
            "rule": "config-changed",
            "key": f"config:{r['device']}:{r['id']}:{r['sha'][:12]}",
            "category": "config", "severity": "info",
            "text": f"{r['device']} config changed" + (f": {detail}" if detail else ""),
            "href": f"/configs/{quote(r['device'], safe='')}", "at": r["fetched_at"],
            "devices": [r["device"]],
        })
    return out


def _snapshot_failed(conn, now: float) -> list[dict]:
    """snapshot-failed (event): each failure the snapshot paths recorded
    (db.record_snapshot_failure), keyed by its own timestamp and sequence
    number."""
    out = []
    for f in reversed(db.snapshot_failures(conn)):
        if f["ts"] < now - EVENT_WINDOW_S:
            continue
        what = "not delivered" if f.get("kind") == "undelivered" else "failed"
        out.append({
            "rule": "snapshot-failed", "key": f"snapshot:{f['ts']:.3f}:{f.get('n', 0)}",
            "category": "source", "severity": "warn",
            "text": f"{f.get('trigger') or 'snapshot'} snapshot {what}: "
                    f"{f.get('error') or 'no detail'}",
            "href": "/snapshots", "at": f["ts"],
        })
    return out


# Two rules end their text in an error patchbay recorded, and an error can
# carry a setting's value: a snapshot failure quotes the OSError naming
# PATCHBAY_SNAPSHOT_DIR or PATCHBAY_SNAPSHOT_DELIVER_DIR, and a transport's
# last_error quotes what its receiver answered, which may name the
# receiver. The owner reads the detail on /alerts; text that leaves the
# host (the MCP alerts tool, ADR-0004 Decision 4, and every alert
# transport's payload, #165) stops before it.
_DETAIL_HEADS = {
    "snapshot-failed": re.compile(r"^(\w+ snapshot (?:failed|not delivered)): "),
    "transport-failing": re.compile(r"^(alert transport .*? failing \(\d+ polls\)): "),
}
DETAIL_ELSEWHERE = "(error detail on the /alerts page)"
# Every other catalog rule writes its text from network facts, never from an
# error patchbay recorded. A new rule goes in one set or the other
# (tests/test_transports.py checks the catalog against both).
NO_RECORDED_DETAIL = frozenset({
    "device-down", "link-down", "gateway-degraded", "slow-link",
    "config-changed", "ipam-drift", "expected-tunnel-missing", "stale-source",
    "port-canary", "librenms-pin", "engine-empty", "chosen-role-missing",
})


def text_without_detail(rule: str, text: str | None) -> str | None:
    """An item's or event's text, less the recorded error for the rules
    whose errors can name a setting's value. Text that doesn't read as
    the rule writes it keeps no part of itself, so a reworded rule can't
    leak through here."""
    head = _DETAIL_HEADS.get(rule)
    if head is None or text is None:
        return text
    m = head.match(text)
    return f"{m.group(1) if m else rule} {DETAIL_ELSEWHERE}"


# --- port-counter canaries (#64, ADR-0003 Decision 5) -----------------------
# A port whose error rate jumps orders of magnitude above its own baseline.
# Defaults are the ADR's, provisional until a week of real samples exists to
# tune them against (the counters start collecting with #64).
CANARY_FLOOR = 50          # per second: below this nobody notices
CANARY_MULTIPLIER = 100    # raise at this many times the baseline
CANARY_CLEAR = 10          # hold until the rate falls below this × baseline
CANARY_WARMUP_H = 24       # hours of samples before the baseline is trusted
CANARY_FOR = 2             # polls: one bad sample is not a flood
CANARY_WINDOW_S = 7 * 86400   # baseline window, rate_history's retention
CANARY_RECENT_S = 3600        # excluded from the baseline: the flood itself

# rate_history column -> how the item text names it. Error rates only: the
# discard columns are collected (#83) but never judged, so a discard reading
# can't raise, hold, or clear a canary. A week of live samples showed no
# signal to tune against, only single-poll blips that `for` 2 filters at
# any floor (#86).
CANARY_COUNTERS = {"in_errors": "in errors", "out_errors": "out errors"}
# a sample that carries an error reading: a row holding only rates or
# discards says nothing about errors, so it is never "the newest sample"
_HAS_ERRORS = " OR ".join(f"{c} IS NOT NULL" for c in CANARY_COUNTERS)


def _p95(values: list[float]) -> float:
    """Nearest-rank 95th percentile: a sample that occurred, never an
    interpolation between two."""
    v = sorted(values)
    return v[max(0, math.ceil(0.95 * len(v)) - 1)]


def canary_baseline(conn, device: str, iface: str, counter: str, now: float,
                    warmup_s: float) -> float | None:
    """p95 of the port's own samples of `counter` over the last week,
    excluding the last hour so a flood never becomes its own baseline. None
    while the port is warming up: its first sample is younger than
    `warmup_s`, or no sample predates the excluded hour."""
    assert counter in CANARY_COUNTERS  # interpolated into the SQL below
    first = conn.execute(
        f"SELECT MIN(ts) FROM rate_history WHERE device = ? AND interface = ? "
        f"AND {counter} IS NOT NULL", (device, iface)).fetchone()[0]
    if first is None or now - first < warmup_s:
        return None
    vals = [r[0] for r in conn.execute(
        f"SELECT {counter} FROM rate_history WHERE device = ? AND interface = ? "
        f"AND ts >= ? AND ts < ? AND {counter} IS NOT NULL",
        (device, iface, now - CANARY_WINDOW_S, now - CANARY_RECENT_S))]
    return _p95(vals) if vals else None


def _canary_ports(conn, key: str) -> list[tuple[str, str]]:
    """(device, interface) from `port:canary:{device}:{iface}:{counter}`.
    Both halves may hold colons: a UniFi device with no name is stored as
    its MAC, an IPv6-named one as its address, and some platforms number
    ports with colons. The split is resolved against the data: each
    candidate is checked in rate_history, newest sample first, so a key
    whose port has samples maps to exactly that port."""
    head, _, counter = key.rpartition(":")
    prefix = "port:canary:"
    if counter not in CANARY_COUNTERS or not head.startswith(prefix):
        return []
    rest = head[len(prefix):]
    found = []
    for i, ch in enumerate(rest):
        if ch != ":" or i == 0:
            continue
        dev, iface = rest[:i], rest[i + 1:]
        row = conn.execute(
            "SELECT MAX(ts) FROM rate_history WHERE device = ? AND interface = ?",
            (dev, iface)).fetchone()
        if row[0] is not None:
            found.append((row[0], dev, iface))
    return [(dev, iface) for _, dev, iface in sorted(found, reverse=True)[:1]]


def _rate(x: float) -> str:
    return f"{x:,.0f}" if x >= 100 else f"{x:.3g}"


def _port_canary(conn, settings, now: float, checked: list[str]) -> list[dict]:
    """port-canary: a counter at least `multiplier` × its baseline and at
    least `floor`, held for `for` polls (the engine's job). The floor is
    folded into the baseline — effective = max(baseline, floor/multiplier) —
    so raise is `rate >= multiplier × effective` and hold is `rate >= clear
    × effective`: one formula, with the same hysteresis on a port whose
    baseline is zero, and a warming-up port (no baseline yet) is judged
    against the floor alone.

    Cost scales with offenders, not ports: only counters above the floor
    this poll, or whose alert is open (hysteresis), get a baseline query.
    The open-alert set comes from `alerts` by key, so the hold needs no
    state of its own: the engine already remembers what is raised."""
    p = rule_params(conn, "port-canary", {
        "floor": CANARY_FLOOR, "multiplier": CANARY_MULTIPLIER,
        "clear": CANARY_CLEAR, "warmup_h": CANARY_WARMUP_H})
    try:
        floor = float(p["floor"])
        mult = max(1.0, float(p["multiplier"]))
        clear = min(mult, max(0.0, float(p["clear"])))
        warmup_s = float(p["warmup_h"]) * 3600
    except (TypeError, ValueError):
        floor, mult, clear = CANARY_FLOOR, CANARY_MULTIPLIER, CANARY_CLEAR
        warmup_s = CANARY_WARMUP_H * 3600
    cols = ", ".join(CANARY_COUNTERS)
    # the newest sample per port, if it is current: a port the poller
    # stopped sampling says nothing about now. A range scan of the ts index
    # reads only the last few minutes; the newest per port is picked here.
    newest: dict[tuple[str, str], sqlite3.Row] = {}
    for r in conn.execute(
            f"SELECT device, interface, ts, {cols} FROM rate_history "
            f"WHERE ts >= ? AND ({_HAS_ERRORS})", (now - STALE_MIN * 60,)):
        k = (r["device"], r["interface"])
        if k not in newest or r["ts"] > newest[k]["ts"]:
            newest[k] = r
    latest = [newest[k] for k in sorted(newest)]
    # open = pending, active, or silenced. The hold (the clear bar) is for
    # an alert a receiver heard about: active, or announced before a
    # silence or a pending re-raise, so a silence never turns a flood that
    # is still running into a clear. A pending alert nobody heard of has
    # not met `for` yet, so it must clear the raise bar (multiplier and
    # floor) again each poll, or one spike would ride the clear threshold
    # into a notification.
    open_ = {r["key"]: r for r in conn.execute(
        "SELECT key, state, last_notified_at FROM alerts "
        "WHERE rule = 'port-canary' AND state != 'cleared'")}
    active = {k for k, r in open_.items()
              if r["state"] == "active" or r["last_notified_at"] is not None}
    # an open canary whose port stopped sampling: its device went down (the
    # engine's inhibition holds the item, keyed by `ports`) or its source
    # paused. Re-read the last sample for those, so the alert is held rather
    # than announced as cleared; a port with no sample for longer than a
    # device takes to go stale, on a device that is up, has really gone.
    have = {(r["device"], r["interface"]) for r in latest}
    gone = sorted({p for k in open_ for p in _canary_ports(conn, k)} - have)
    for dev, iface in gone:
        row = conn.execute(
            f"SELECT device, interface, ts, {cols} FROM rate_history "
            f"WHERE device = ? AND interface = ? AND ({_HAS_ERRORS}) "
            "ORDER BY ts DESC LIMIT 1",
            (dev, iface)).fetchone()
        d = conn.execute("SELECT status, last_seen FROM devices WHERE name = ?",
                         (dev,)).fetchone()
        down = d is not None and ((d["last_seen"] or 0) < now - DEVICE_STALE_S
                                  or (d["status"] or "").lower() in DOWN_STATES)
        if row is not None and (down or row["ts"] >= now - DEVICE_STALE_S):
            latest.append(row)
    latest = [r for r in latest if any(r[c] is not None for c in CANARY_COUNTERS)]
    if not latest:
        return []
    checked.append("no port-counter floods")
    out = []
    for r in latest:
        dev, iface = r["device"], r["interface"]
        for counter, label in CANARY_COUNTERS.items():
            rate = r[counter]
            key = f"port:canary:{dev}:{iface}:{counter}"
            if rate is None or (rate < floor and key not in active):
                continue
            base = canary_baseline(conn, dev, iface, counter, now, warmup_s)
            eff = max(base or 0.0, floor / mult)
            limit = (clear if key in active else mult) * eff
            if rate < limit or rate <= 0:
                continue
            said = (f"baseline {_rate(base)}/s" if base is not None
                    else f"no baseline yet, floor {_rate(floor)}/s")
            out.append({
                "rule": "port-canary", "key": key, "category": "port",
                "severity": "warn",
                "text": f"{place(dev, iface)} {label} at {_rate(rate)}/s ({said})",
                "href": f"/device/{quote(dev, safe='')}#port-{quote(iface, safe='/')}",
                "ports": [(dev, iface)],
                # `for` counts distinct samples: a poll that read no new
                # one (a failed or single-source poll) is not a second look
                "sample_ts": r["ts"],
            })
    return out


def stamp_first_seen(conn: sqlite3.Connection, items: list[dict]) -> None:
    """Read-only: annotate items with their open alert's raised_at and state
    (pending or active). An item the poll has not recorded yet reads as
    just-noticed: first_seen None, state None."""
    open_ = {r["key"]: r for r in conn.execute(
        "SELECT key, raised_at, state FROM alerts WHERE state != 'cleared'")}
    for it in items:
        row = open_.get(it["key"])
        # an event clears the cycle it fires, so it has no open row; its
        # own occurrence time is when patchbay noticed it
        it["first_seen"] = row["raised_at"] if row else it.get("at")
        it["alert_state"] = row["state"] if row else None
