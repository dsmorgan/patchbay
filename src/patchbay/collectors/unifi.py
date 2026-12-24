"""UniFi collector for the Network application, self-hosted or on a UniFi OS
console or gateway (#686).

Auth: local admin + cookie login. The self-hosted application signs in at
/api/login; UniFi OS signs in at /api/auth/login, and has the application's
API under /proxy/network. `on_unifi_os` finds out which one answers. patchbay
doesn't support API keys.

APs become devices (role=ap), and so do switches and gateways (role=firewall).
Wireless clients become endpoints attached to their AP, or to the gateway that
has the Wi-Fi.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any
from urllib.parse import quote

import httpx

from ..config import Settings
from .. import db, limits, source_kinds
from ..sources import SOURCES, check_site
from ..words import counted
from . import register

NAME = "unifi"
DEVICE_STATES = {0: "down", 1: "up", 4: "upgrading", 5: "provisioning", 6: "heartbeat_missed"}

# UniFi API model codes → human-readable names.  The controller returns short
# codes (e.g. "U7PG2") that don't map cleanly to the product names shown in
# the UI; correct the ones we know about so patchbay displays useful labels.
MODEL_NAMES: dict[str, str] = {
    "U7PG2":   "AC Pro",       # UAP-AC-Pro / UAP-AC-Pro-Gen2 (same code)
    "U7IWP":   "AC In-Wall Pro",  # UAP-AC-IW-Pro
    "U7PIW":   "U7 Pro Wall",  # U7-Pro-Wall
    "UAP6MP":  "U6 Pro",       # U6-Pro
    "U7PROXG": "U7 Pro XG",    # U7-Pro-XG
    "U7PROXGS": "U7 Pro XGS",  # U7-Pro-XGS (alternate code)
    "UAPA6A4": "U7 Pro XGS",   # U7-Pro-XGS (actual API code)
    "USWED77": "USW-Pro-XG-10-PoE",
    "USPM16P": "USW-Pro-Max-16-PoE",
    "US8P150": "US-8-150W",
    "US8P60":  "US-8-60W",
    "UGW3":     "USG",
    "UGW4":     "USG-Pro-4",
    "UGWXG":    "USG-XG-8",
    "UDM":      "Dream Machine",
    "UDMPRO":   "Dream Machine Pro",
    "UDMPROSE": "Dream Machine SE",
}

# a gateway's `type`: ugw is the USG, udm a console with a gateway in it
# (Dream Machines, and Cloud Gateways), and uxg a gateway without a console.
# The other two are names that other projects list for the API (unpoller,
# aiounifi). A console without a gateway, such as a Cloud Key, isn't listed.
GATEWAYS = frozenset({"ugw", "usg", "udm", "ucg", "uxg"})


def _bps(entry: dict, key: str, live: bool) -> int | None:
    """A UniFi `*-r` figure (bytes/s, rolling) as bits/s. Rates are
    liveness like speed and status: from a non-up device the controller's
    cached figure is not an observation, so it is omitted (#53). One that
    can't be read is no rate."""
    try:
        return int(float(entry[key]) * 8) if live else None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


ERR_STATE_KEY = "unifi_port_error_counters"
# the discard counters' own memory (#83), kept apart from the error one so
# a site upgrading mid-week keeps its error baseline
DROP_STATE_KEY = "unifi_port_drop_counters"
# port_table's absolute (rx, tx) counters for each rate_history pair
ERR_FIELDS = ("rx_errors", "tx_errors")
DROP_FIELDS = ("rx_dropped", "tx_dropped")
# 6x the default 300 s poll interval (Settings doesn't know the interval): a
# longer gap means missed polls, and a delta across it is not a rate
ERR_MAX_ELAPSED_S = 1800


def _counter_rates(prev: dict, now_ts: float, key: str, port: dict, live: bool,
                   seen: dict, fields: tuple[str, str] = ERR_FIELDS
                   ) -> tuple[float | None, float | None]:
    """Per-second rx/tx rates by delta against the previous poll's absolute
    counters named by `fields`: errors (#70) or discards (#83). Remembers
    this poll's counters in `seen` and returns (in, out), None for each
    direction with no rate: first sight of a port, a negative delta (counter
    wrap or device restart), non-positive elapsed time, or a non-live device
    (the counters are the controller's cache, and not remembered either, so
    a device coming back starts fresh instead of averaging over its
    outage)."""
    if not live:
        return None, None
    cur = [port.get(f) for f in fields]
    seen[key] = [now_ts, *cur]
    old = prev.get(key)
    if not old or len(old) != 3:
        return None, None
    elapsed = now_ts - old[0]
    if elapsed > ERR_MAX_ELAPSED_S:
        return None, None
    out: list[float | None] = []
    for before, after in zip(old[1:], cur):
        try:
            delta = after - before
        except TypeError:
            out.append(None)
            continue
        out.append(delta / elapsed if elapsed > 0 and delta >= 0 else None)
    return out[0], out[1]


SAMPLED_STATE_KEY = "unifi_rate_sampled"
# A port is sampled at most once per this many seconds (#117). The rates are
# the controller's rolling figures and the error rates come from counter
# deltas, so a manual "Poll now" seconds after a poll re-reads the same
# figures (a duplicate sample for the canary and the p95 baseline) or divides
# a one-error delta by a two-second gap (a spike). Well under the 300 s
# default interval, so a scheduled poll never trips it.
MIN_SAMPLE_GAP_S = 30


def _due(prev: dict, now_ts: float, key: str, seen: dict) -> bool:
    """Whether this port gets a sample on this poll. `seen` is next poll's
    `prev`: it records now_ts for a due port, and keeps the earlier time for
    one polled less than MIN_SAMPLE_GAP_S after it, so a run of quick
    repolls can't push the next sample out."""
    last = prev.get(key)
    if isinstance(last, (int, float)) and 0 <= now_ts - last < MIN_SAMPLE_GAP_S:
        seen[key] = last
        return False
    seen[key] = now_ts
    return True


def _sample(conn: sqlite3.Connection, device: str, iface: str,
            in_bps: int | None, out_bps: int | None,
            in_errors: float | None = None, out_errors: float | None = None,
            in_discards: float | None = None,
            out_discards: float | None = None,
            speed_bps: int | None = None) -> None:
    """One rate_history row when there is a rate to record: it feeds the
    load view's 24-hour peak, and the normalizer ages the table out. Error
    rates feed the port canaries; discard rates are only collected (#83,
    #86). A figure the port can't have carried at `speed_bps` is dropped
    (#302)."""
    db.record_rates(conn, device, iface, in_bps=in_bps, out_bps=out_bps,
                    in_errors=in_errors, out_errors=out_errors,
                    in_discards=in_discards, out_discards=out_discards,
                    speed_bps=speed_bps)


def _temperature(d: dict) -> float | None:
    """Controller-reported thermals (#40): `general_temperature` (°C) on
    devices with sensors — hardware LibreNMS can't see, since UniFi gear
    doesn't speak ENTITY-SENSOR MIB. `has_temperature: false` means the
    field is a meaningless placeholder; a non-up device's reading is
    stale, and stale liveness is omitted, not written."""
    if d.get("has_temperature") is False:
        return None
    try:
        t = d.get("general_temperature")
        return float(t) if t is not None else None
    except (TypeError, ValueError):
        return None


# --- the session ------------------------------------------------------------------

class Refused(RuntimeError):
    """The controller said no. The text is patchbay's own, for the operator,
    and quotes nothing from the answer."""


TWO_STEP = ("The account needs a two-step code, which patchbay can't enter. Make a local, "
            "view-only account for patchbay, without two-step sign-in.")
TOO_OFTEN = ("The server refuses sign-ins for now (HTTP 429), because there were too many. Wait "
             "a few minutes, then try again.")
NO_APP = "patchbay signed in, but the console doesn't answer for the Network application (HTTP 404)."
BAD_LOGIN = ("The console answered, and refused the credential (HTTP {code}). Check it, and use a "
             "local account of the console, not a ui.com one.")
NO_SITE = ("patchbay signed in, but this account can't see a site with the ID {site}. The ID is in "
           "the address of the application's pages, after /network/ or /site/. It isn't the "
           "site's name.")
NO_ACCESS = ("patchbay signed in, but the account can't read the Network application (HTTP {code}). "
             "Give it view-only access to Network.")
NO_LIST = "The Network application answered with an error in place of its list."
_REFUSED = re.compile("|".join(
    re.escape(t).replace(r"\{code\}", r"\d{3}").replace(r"\{site\}", r"[A-Za-z0-9_-]{1,64}")
    for t in (TWO_STEP, TOO_OFTEN, NO_APP, BAD_LOGIN, NO_SITE, NO_ACCESS, NO_LIST)))
HTTP_TWO_STEP = 499         # what UniFi OS answers when an account has two-step sign-in
# the self-hosted application serves its pages, and the one it shows while it
# starts, below /manage
_SELF_HOSTED_PAGE = re.compile(rb"""<base\s+href=["']/manage/""", re.I)


def is_refusal(text: str) -> bool:
    """Whether a poll's error is exactly one of Refused's sentences, which a page
    can show: any other exception's text can quote an answer or an address."""
    return _REFUSED.fullmatch(text) is not None


def _body(r: httpx.Response) -> dict:
    try:
        body = r.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _error(body: Any) -> str:
    """The application's own error code, such as api.err.NoPermission."""
    meta = body.get("meta") if isinstance(body, dict) else None
    return str(meta.get("msg") or "?") if isinstance(meta, dict) and meta.get("rc") == "error" else ""


def on_unifi_os(client: httpx.Client, base: str) -> bool:
    """Whether a UniFi OS console answers there, not a self-hosted application.
    It asks without the credential, and only a console's own answers count:
    whatever else a server says, patchbay signs in as it always has."""
    try:
        login = client.get(f"{base}/api/login")
        # the application answers in its own envelope, or refuses the GET with
        # a 400. A console's web server answers 401 or 404
        body = _body(login)
        if login.status_code == 400 or isinstance(body.get("meta"), dict) \
                or body and login.status_code == 200:
            return False
        home = client.get(f"{base}/")
        if "/manage" in home.headers.get("location", "") or _SELF_HOSTED_PAGE.search(home.content):
            return False
        console = client.get(f"{base}/api/auth/login").status_code
    except (httpx.ConnectError, httpx.ConnectTimeout):
        raise                   # nothing answers, so there is nothing to sign in to
    except httpx.HTTPError:
        return False
    # some versions of the application answer 401 there too, so that alone
    # says nothing
    return console != 404 and (home.status_code == 200
                               or login.status_code == console == 401)


def sign_in(client: httpx.Client, settings: Settings) -> str:
    """Open a session: the one POST a source needs before it answers reads.
    Returns the address of the Network application's API."""
    base = settings.unifi_url.rstrip("/")
    console = on_unifi_os(client, base)
    if console:
        client.cookies.clear()      # the session's own are the only ones to send
    r = client.post(f"{base}/api/auth/login" if console else f"{base}/api/login",
                    json={"username": settings.unifi_user, "password": settings.unifi_pass})
    if r.status_code == HTTP_TWO_STEP or "2fatoken" in _error(_body(r)).lower():
        raise Refused(TWO_STEP)
    if r.status_code == 429:
        raise Refused(TOO_OFTEN)
    if console and r.status_code in (401, 403):
        raise Refused(BAD_LOGIN.format(code=r.status_code))
    r.raise_for_status()
    if not console:
        return f"{base}/api"
    # a read isn't said to need it, but a client that left it out got a 401
    if token := r.headers.get("x-updated-csrf-token") or r.headers.get("x-csrf-token"):
        client.headers["X-CSRF-Token"] = token
    return f"{base}/proxy/network/api"


def _sites(client: httpx.Client, api: str) -> set | None:
    """The IDs of the sites that the account can see, None if the application
    doesn't say."""
    try:
        r = client.get(f"{api}/self/sites")
    except httpx.HTTPError:
        return None
    sites = _body(r).get("data")
    if r.status_code != 200 or not isinstance(sites, list) or not sites:
        return None
    return {s["name"] for s in sites if isinstance(s, dict) and isinstance(s.get("name"), str)}


def read(client: httpx.Client, api: str, site: str, what: str) -> Any:
    """What the application answers for the site, or why it doesn't. An error
    must fail loudly, never read as "0 APs"."""
    r = client.get(f"{api}/s/{quote(site, safe='')}/stat/{what}")
    if r.status_code in (400, 401, 403, 404):
        if _error(_body(r)) == "api.err.NoSiteContext" \
                or (sites := _sites(client, api)) is not None and site not in sites:
            raise Refused(NO_SITE.format(site=site))
        if r.status_code == 404 and "/proxy/network/" in api:
            raise Refused(NO_APP)
        if r.status_code in (401, 403):
            raise Refused(NO_ACCESS.format(code=r.status_code))
    r.raise_for_status()
    body = r.json()
    if _error(body):
        raise Refused(NO_LIST)
    return body


def read_devices(client: httpx.Client, api: str, settings: Settings) -> tuple[Any, str]:
    """The answer for the devices, and the ID of the site it's for. The only
    site can have a random ID in place of `default`, as after a restore or on
    UniFi OS Server. patchbay asks about that only after `default` is refused."""
    site = settings.unifi_site or "default"
    try:
        return read(client, api, site, "device"), site
    except Refused:
        sites = set() if settings.unifi_site else _sites(client, api) or set()
        if len(sites) != 1 or site in sites:
            raise
        only = sites.pop()
        try:
            check_site(only)
        except ValueError:
            only = None
        if only is None:
            raise
    return read(client, api, only, "device"), only


# --- a gateway ----------------------------------------------------------------------

def _number(v: Any) -> int:
    """A count or a speed: some models send one as text."""
    try:
        return int(float(v or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _wans(d: dict) -> list[dict]:
    """A gateway's internet connections: its uplink, and wan1, wan2, ..."""
    return [v for k, v in d.items()
            if (k == "uplink" or re.fullmatch(r"wan\d*", k)) and isinstance(v, dict)]


def _is_wan(port: dict, wan: dict) -> bool:
    """Whether the connection is on the port. An uplink's `name` is the port's
    `ifname`."""
    index, name = port.get("port_idx"), port.get("ifname")
    return (index is not None and index == wan.get("port_idx")
            or bool(name) and name in (wan.get("ifname"), wan.get("name")))


def _wan_ports(d: dict) -> set[int]:
    """Where a gateway's internet ports are in its port_table. Models say it in
    different ways, and nothing that patchbay hears there is a cable of this
    network. A port that is set to a LAN isn't one, though a wan2 from before
    can still name it, unless the uplink is on it."""
    groups = {o.get("ifname"): str(o.get("networkgroup") or "").upper()
              for o in d.get("ethernet_overrides") or []}
    uplink = d.get("uplink") or {}

    def internet(p: dict) -> bool:
        if p.get("is_uplink") or _is_wan(p, uplink):
            return True
        group = groups.get(p.get("ifname") or "", "")
        if group.startswith("LAN"):
            return False
        return (group.startswith("WAN") or any(_is_wan(p, w) for w in _wans(d))
                or bool(re.fullmatch(r"wan ?\d*", str(p.get("name") or ""), re.I)))

    return {i for i, p in enumerate(d.get("port_table") or []) if internet(p)}


def _lan_address(d: dict) -> str | None:
    """The address that a gateway has on the inside. Its `ip` can be the one on
    the internet."""
    outside = {w.get("ip") for w in _wans(d)} | {d.get("last_wan_ip")}
    own = [n.get("ip") for n in d.get("network_table") or []
           if n.get("purpose") == "corporate" and not n.get("vlan_enabled")]
    return next((str(a).split("/")[0] for a in (d.get("lan_ip"), *own, d.get("connect_request_ip"),
                                                 d.get("ip")) if a and a not in outside), None)


class UnifiCollector:
    name = NAME
    kind = source_kinds.CONTROLLER
    title = SOURCES[NAME].title

    def configured(self, settings: Settings) -> bool:
        return bool(settings.unifi_url and settings.unifi_user and settings.unifi_pass)

    def collect(self, settings: Settings, conn: sqlite3.Connection) -> str:
        n_aps = n_clients = 0
        # every request first, then the writes: the caller's transaction
        # holds SQLite's write lock from the first write on (#109)
        with limits.poll_client(settings, NAME, timeout=20) as client:
            api = sign_in(client, settings)
            body, site = read_devices(client, api, settings)
            devices = body.get("data", [])
            clients = read(client, api, site, "sta").get("data", [])

        # the write phase: no network I/O from here on
        db.save_raw(conn, source=NAME, endpoint="stat/device", payload=devices)
        try:
            prev_err = json.loads(db.get_state(conn, ERR_STATE_KEY) or "{}")
        except ValueError:
            prev_err = {}
        seen_err: dict[str, list] = {}
        try:
            prev_drop = json.loads(db.get_state(conn, DROP_STATE_KEY) or "{}")
        except ValueError:
            prev_drop = {}
        seen_drop: dict[str, list] = {}
        try:
            prev_sampled = json.loads(db.get_state(conn, SAMPLED_STATE_KEY) or "{}")
        except ValueError:
            prev_sampled = {}
        seen_sampled: dict[str, float] = {}
        err_ts = db.now()
        ap_by_mac: dict[str, str] = {}             # and each gateway: one can have Wi-Fi
        sw_mac_to_name: dict[str, str] = {}        # switch or gateway chassis MAC → device name
        sw_port_names: dict[str, dict[int, str]] = {}  # device name → {port_idx: port_name}
        # uplinks buffered until every switch's port names are known:
        # (device, local port name, upstream device, remote port index)
        pending_links: list[tuple[str, str, str, int]] = []
        # uplinks that don't name a device and a port: (device, port, uplink).
        # Only one to a gateway is used, because a USG's ports have no numbers
        to_gateway: list[tuple[str, str, dict]] = []
        # (device, port index) of each gateway's internet ports
        wan_idx: set[tuple[str, int]] = set()
        # gateway → its port that a cable without a port number ends on: the
        # only one of its LAN ports that is up, else "?"
        lan_port: dict[str, str] = {}
        n_switches = n_gateways = 0
        for d in devices:
            dev_type = d.get("type")
            dev_name = d.get("name") or d.get("mac")
            status = DEVICE_STATES.get(d.get("state"), "unknown")

            # A non-up device's port_table is the controller's cache, not
            # an observation: port oper/admin/speed are liveness and must
            # be omitted rather than written stale (same gate temperature
            # already had). Port names are identity and still land.
            live = status == "up"

            gateway = dev_type in GATEWAYS
            if gateway and not dev_name:
                continue
            if dev_type == "usw" or gateway:
                sw_id = db.upsert_device(
                    conn, name=dev_name, source=NAME,
                    mgmt_ip=_lan_address(d) if gateway else d.get("ip"), vendor="Ubiquiti",
                    model=MODEL_NAMES.get(d.get("model"), d.get("model")),
                    os=f"unifi {d.get('version', '')}".strip(),
                    role="firewall" if gateway else "switch",
                    status=status,
                    temperature=_temperature(d) if live else None,
                )
                if d.get("mac"):
                    sw_mac_to_name[d["mac"].lower()] = dev_name
                port_idx_map: dict[int, str] = {}
                table = d.get("port_table") or []
                wan = _wan_ports(d) if gateway else set()
                # a MAC that several ports share names none of them
                macs = [str(p.get("mac") or "").lower() for p in table] if gateway else []
                lan_up: list[str] = []
                for at, port in enumerate(table):
                    idx = port.get("port_idx")
                    port_name = port.get("name") or (f"Port {idx}" if idx else None) \
                        or (port.get("ifname") if gateway else None)
                    if not port_name:
                        continue
                    if at in wan:
                        wan_idx.add((dev_name, idx))
                    elif gateway and port.get("up"):
                        lan_up.append(port_name)
                    if idx is not None:
                        port_idx_map[idx] = port_name
                    speed = _number(port.get("speed"))
                    # a gateway can leave out what a switch always says
                    says = live and not gateway
                    rates = port
                    if at in wan and "rx_bytes-r" not in port:
                        # a USG has the rates of its internet ports elsewhere,
                        # and none for its other ports
                        rates = next((w for w in _wans(d) if _is_wan(port, w)
                                      and "rx_bytes-r" in w), port)
                    in_bps = _bps(rates, "rx_bytes-r", live)
                    out_bps = _bps(rates, "tx_bytes-r", live)
                    db.upsert_interface(
                        conn, device_id=sw_id, name=port_name, source=NAME, reports_rates=True,
                        oper_status=("up" if port.get("up") else "down")
                                    if says or live and "up" in port else None,
                        admin_status=("up" if port.get("enable") else "down")
                                     if says or live and "enable" in port else None,
                        speed_bps=(speed * 1_000_000 or None) if live else None,
                        in_bps=in_bps,
                        out_bps=out_bps,
                        mac=macs[at] if gateway and macs.count(macs[at]) == 1 and macs[at]
                            else None,
                    )
                    key = json.dumps([dev_name, port_name])
                    if live and not _due(prev_sampled, err_ts, key, seen_sampled):
                        # a repoll inside the gap: no sample, and the
                        # counters' baselines stay where they were
                        for was, keep in ((prev_err, seen_err),
                                          (prev_drop, seen_drop)):
                            if key in was:
                                keep[key] = was[key]
                        continue
                    in_err, out_err = _counter_rates(
                        prev_err, err_ts, key, port, live, seen_err)
                    in_drop, out_drop = _counter_rates(
                        prev_drop, err_ts, key, port, live, seen_drop,
                        DROP_FIELDS)
                    _sample(conn, dev_name, port_name, in_bps, out_bps,
                            in_err, out_err, in_drop, out_drop,
                            speed_bps=speed * 1_000_000)
                sw_port_names[dev_name] = port_idx_map
                if gateway:
                    # its uplink is the internet, so it is no cable to draw
                    if d.get("mac"):
                        ap_by_mac[d["mac"].lower()] = dev_name
                    lan_port[dev_name] = lan_up[0] if len(lan_up) == 1 else "?"
                    n_gateways += 1
                    continue
                # Switch-to-switch uplink (same LLDP data as APs). The
                # remote port name isn't knowable yet — the upstream
                # switch may come later in the device list — so buffer
                # the link and resolve names after the loop.
                uplink = d.get("uplink") or {}
                upstream = uplink.get("uplink_device_name")
                upstream_port = uplink.get("uplink_remote_port")
                local_idx = uplink.get("port_idx")
                if upstream and upstream_port is not None and local_idx is not None:
                    local_port = port_idx_map.get(local_idx, f"Port {local_idx}")
                    pending_links.append(
                        (dev_name, local_port, upstream, upstream_port))
                elif local_idx is not None:
                    to_gateway.append(
                        (dev_name, port_idx_map.get(local_idx, f"Port {local_idx}"), uplink))
                n_switches += 1
                continue

            if dev_type != "uap":
                continue
            ap_by_mac[d["mac"].lower()] = dev_name
            dev_id = db.upsert_device(
                conn, name=dev_name, source=NAME,
                mgmt_ip=d.get("ip"), vendor="Ubiquiti",
                model=MODEL_NAMES.get(d.get("model"), d.get("model")),
                os=f"unifi {d.get('version', '')}".strip(), role="ap",
                status=status,
                temperature=_temperature(d) if live else None,
            )
            uplink = d.get("uplink") or {}
            iface_name = uplink.get("name") or uplink.get("ifname") or "eth0"
            # the uplink carries the same rolling rates as a switch port;
            # where the switch is polled too, the load view shows the
            # busier of the two readings of that cable
            ap_in = _bps(uplink, "rx_bytes-r", live)
            ap_out = _bps(uplink, "tx_bytes-r", live)
            db.upsert_interface(
                conn, device_id=dev_id, source=NAME, reports_rates=True,
                name=iface_name,
                # the MAC is identity (it's how switch FDB inference finds
                # this AP); status and speed are liveness, gated like the
                # switch ports above
                oper_status=("up" if uplink.get("up") else
                             ("down" if uplink else None)) if live else None,
                speed_bps=(_number(uplink.get("speed")) * 1_000_000 or None)
                          if live else None,
                in_bps=ap_in, out_bps=ap_out,
                mac=d.get("mac"),
                description="uplink",
            )
            if not live or _due(prev_sampled, err_ts,
                                json.dumps([dev_name, iface_name]), seen_sampled):
                _sample(conn, dev_name, iface_name, ap_in, ap_out,
                        speed_bps=_number(uplink.get("speed")) * 1_000_000)
            # Physical link to the upstream switch via LLDP-discovered
            # port. Buffered like the switch uplinks so a renamed port
            # on the upstream switch resolves to its stored name.
            upstream = uplink.get("uplink_device_name")
            upstream_port = uplink.get("uplink_remote_port")
            if upstream and upstream_port is not None:
                pending_links.append(
                    (dev_name, iface_name, upstream, upstream_port))
            elif uplink:
                to_gateway.append((dev_name, iface_name, uplink))
            n_aps += 1

        db.set_state(conn, ERR_STATE_KEY, json.dumps(seen_err))
        db.set_state(conn, DROP_STATE_KEY, json.dumps(seen_drop))
        db.set_state(conn, SAMPLED_STATE_KEY, json.dumps(seen_sampled))

        # Retire APs/switches/gateways forgotten by the controller — a device
        # removed there stayed on every page with frozen status forever.
        # Scoped to rows this collector owns (a merged record whose
        # primary source is librenms is that collector's to retire), and
        # guarded on a non-empty listing like every other prune.
        if devices:
            seen: set[str] = set()
            for d in devices:
                n = d.get("name") or d.get("mac")
                # an entry without a type is still listed
                if n and (not d.get("type") or d["type"] in ("usw", "uap", *GATEWAYS)):
                    seen.add(n)
            # before the uplinks below, which bring back any link that a device
            # still reports
            db.retire_devices(conn, source=NAME, keep=seen, roles=("ap", "switch", "firewall"))

        # uplink_remote_port is a port index; resolve it through the
        # upstream switch's port_table so a renamed port still matches
        # the stored interface. "Port N" is the unmodified-USW fallback.
        for a_dev, a_if, upstream, remote_idx in pending_links:
            # a USG's ports have no numbers, whatever the other end says
            remote_port = sw_port_names.get(upstream, {}).get(
                remote_idx, lan_port.get(upstream, f"Port {remote_idx}"))
            db.upsert_link(conn, a_device=a_dev, a_interface=a_if,
                           b_device=upstream, b_interface=remote_port,
                           source=NAME)
        for a_dev, a_if, uplink in to_gateway:
            gw = uplink.get("uplink_device_name")
            if gw not in lan_port:
                gw = sw_mac_to_name.get(str(uplink.get("uplink_mac") or "").lower())
            # a mesh uplink is no cable
            if gw not in lan_port or uplink.get("type") == "wireless":
                continue
            remote_port = sw_port_names[gw].get(uplink.get("uplink_remote_port"), lan_port[gw])
            db.upsert_link(conn, a_device=a_dev, a_interface=a_if,
                           b_device=gw, b_interface=remote_port, source=NAME)

        db.save_raw(conn, source=NAME, endpoint="stat/sta", payload=clients)
        fdb_rows: list[dict] = []
        sightings: list[tuple[str, str | None, str | None]] = []
        # a client's IPv6 addresses, from a controller that reports them
        # (#579): shown on the pages, never judged
        v6_rows: list[tuple[str, str]] = []
        v6_macs: list[str] = []
        for c in clients:
            mac = (c.get("mac") or "").lower()
            if not mac:
                continue
            ap_name = ap_by_mac.get((c.get("ap_mac") or "").lower())
            db.upsert_endpoint(
                conn, mac=mac, source=NAME,
                ip=c.get("ip") or None,
                hostname=c.get("name") or c.get("hostname") or None,
                device=ap_name,
                interface=c.get("essid") or None,   # SSID as the "port" for wireless
                vlan=c.get("vlan"),
            )
            n_clients += 1
            # `name` is the operator's alias in the controller, a fine
            # display name but not what the device calls itself; drift
            # compares the DHCP `hostname` the controller snooped (#205)
            sightings.append((mac, c.get("ip"), c.get("hostname")))
            # a list, where the controller reports one; an older controller
            # leaves the key out, which says nothing
            v6 = c.get("ipv6_addresses")
            if isinstance(v6, list):
                v6_macs.append(mac)
                v6_rows += [(mac, a) for a in v6 if isinstance(a, str)]
            # wired clients carry sw_mac + sw_port — write into fdb so
            # normalize's fdb-uplink inference can place them on switch ports
            if c.get("is_wired"):
                sw_mac = (c.get("sw_mac") or "").lower()
                sw_port_idx = c.get("sw_port")
                if sw_mac and sw_port_idx is not None:
                    sw_name = sw_mac_to_name.get(sw_mac)
                    port_name = sw_port_names.get(sw_name or "", {}).get(sw_port_idx)
                    if sw_name and port_name and (sw_name, sw_port_idx) not in wan_idx:
                        fdb_rows.append({"device": sw_name, "interface": port_name,
                                         "mac": mac})
        # the controller's address for a client is snooped: drift ranks it
        # below the firewall's lease and ARP rows for the address (#198)
        db.save_sightings(conn, source=NAME, kind="client", rows=sightings)
        db.save_addresses(conn, source=NAME, how="client", rows=v6_rows,
                          macs=v6_macs)
        if clients:  # same empty-response guard as librenms fdb
            db.save_mac_table(conn, source=NAME, rows=fdb_rows)
            # a client absent from the controller's current wireless stations
            # is no longer on any of these APs: clear the stale AP
            # attribution but keep the endpoint — its identity (and any
            # ARP-refreshed liveness) is still real. Without this, a
            # laptop that went wired kept counting as a wireless client
            # until the endpoint TTL fired.
            # one listed as wired is on none of them either
            db.retire_clients(conn, source=NAME, keep=[
                c["mac"] for c in clients if c.get("mac") and not c.get("is_wired")])
        parts = []
        if n_gateways:
            parts.append(counted(n_gateways, "gateway"))
        if n_switches:
            parts.append(counted(n_switches, "switch", "switches"))
        parts.append(f"{counted(n_aps, 'AP')}, {counted(n_clients, 'client')}, {len(fdb_rows)} fdb")
        if site != "default":
            parts.append(f"site {site}")
        return ", ".join(parts)


register(UnifiCollector())
