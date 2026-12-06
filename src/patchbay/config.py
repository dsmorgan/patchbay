"""What patchbay runs on, as one `Settings`.

Paths, sign-in, HTTPS, and the sources with their credentials come from
environment variables, typically loaded from a site .env file. Its path comes
from PATCHBAY_ENV, defaulting to ./.env. The settings that describe the
network or how patchbay behaves come from the database (settings_store.py,
ADR-0005); their variables count only on the first start, which imports them.
"""

from __future__ import annotations

import os
import sqlite3
from collections import ChainMap
from dataclasses import dataclass
from typing import Any

from dotenv.main import DotEnv

from . import settings_store
from .retention import DEFAULT_SPEC, KeepSpec, parse_keep_spec
from .settings_store import DeclarationReadError

# The settings the database owns, as the fields on /ops: each keeps the name
# and the text syntax it had in the env file.
DECLARATION_VARS = (
    "PATCHBAY_ALIASES", "PATCHBAY_UNMANAGED", "PATCHBAY_LINKS",
    "PATCHBAY_RELATED", "PATCHBAY_VLAN_FILTER", "PATCHBAY_CAPACITY",
    "PATCHBAY_PANELS", "PATCHBAY_WAN_NAME", "PATCHBAY_WAN_PORT",
    "PATCHBAY_SNAPSHOT_AT", "PATCHBAY_SNAPSHOT_KEEP",
    "PATCHBAY_CONFIG_KEEP", "PATCHBAY_ALERT_SNAPSHOT",
    "PATCHBAY_ALERT_SNAPSHOT_COOLDOWN", "PATCHBAY_ALERT_SNAPSHOT_KEEP",
    "PATCHBAY_LIBRENMS_DISCARDS", "PATCHBAY_ROUTED_ORDER",
    "PATCHBAY_POLL_INTERVAL",
)

# Seconds between polls when no interval is set.
POLL_INTERVAL_DEFAULT = 300.0


def environment() -> ChainMap:
    """The process environment over the env file, which is read afresh and
    not loaded: the poller's supervisor must not hand its child polls an old
    copy. `maps` keeps the two apart."""
    process = dict(os.environ)
    if not (process.get("PATCHBAY_POLL_INTERVAL") or "").strip():
        process.pop("PATCHBAY_POLL_INTERVAL", None)   # compose passes unset as empty
    file = DotEnv(process.get("PATCHBAY_ENV", ".env"), encoding="utf-8",
                  override=False).dict()
    return ChainMap(process, {k: v for k, v in file.items() if v is not None})


def read_poll_interval(env: ChainMap) -> float:
    """Seconds between polls, for the poller's loop, which can't use
    load_settings (see `environment`). Raises DeclarationReadError."""
    stored = stored_settings(env.get("PATCHBAY_DB", "patchbay.db"), timeout=1)
    return settings_store.effective(stored, env)[0].get(
        "poll_interval", POLL_INTERVAL_DEFAULT)


# Firewall config revisions kept per device when PATCHBAY_CONFIG_KEEP is unset.
CONFIG_KEEP_DEFAULT = 50

# Snapshot on critical (#66): off unless a site turns it on; at most one per
# cooldown (minutes), and its own newest-n count beside the tiers.
ALERT_SNAPSHOT_COOLDOWN_DEFAULT = 60
ALERT_SNAPSHOT_KEEP_DEFAULT = 10

# Inline help for /ops (issue #20): what each declaration does, its syntax,
# and one realistic example — the single source of truth for in-product help.
# docs/configuration.md stays the deep reference; this is the sentence that
# saves the context switch. Examples use the documentation network's names
# and RFC 5737 addresses only. Keys must match DECLARATION_VARS (tested).
DECLARATION_HELP = {
    "PATCHBAY_ALIASES": {
        "what": "Maps a chassis serial or an FQDN some source reports onto "
                "the canonical device name, so one box stops appearing as two.",
        "syntax": "reported=canonical, comma-separated",
        "example": "ABC123456=core1,core1.example.internal=core1",
    },
    "PATCHBAY_UNMANAGED": {
        "what": "Ports you know feed an unmanaged switch, shown even when "
                "too few MACs are live for patchbay to infer one.",
        "syntax": "device:interface, comma-separated; optional custom "
                  "label as label=device:interface",
        "example": "core1:1/0/8,k8s-switch=sw1:e1/1/5",
    },
    "PATCHBAY_LINKS": {
        "what": "Cabling nothing can discover: a port to a dumb device, a "
                "quiet bond member, or a mirror destination. The far side "
                "may be a bare name when its own port is unknowable. "
                "Removing an entry removes the link.",
        "syntax": "device:interface=device:interface (or =name), "
                  "comma-separated",
        "example": "core1:1/0/3=hyp1:vmnic6,sw1:e1/1/24=basement-tv",
    },
    "PATCHBAY_RELATED": {
        "what": "Out-of-band ties — a BMC/iDRAC/CIMC and the server it "
                "manages.",
        "syntax": "bmc=server, comma-separated",
        "example": "bmc1=hyp1",
    },
    "PATCHBAY_VLAN_FILTER": {
        "what": "Trunks with a restricted VLAN list. Trunks are otherwise "
                "assumed to carry every VLAN, since allowed-lists aren't "
                "readable over SNMP.",
        "syntax": "device:interface=vid+vid+lo-hi, comma-separated",
        "example": "core1:1/0/11=1+24+73",
    },
    "PATCHBAY_CAPACITY": {
        "what": "Real service capacity where it is below the port speed — a "
                "10G port carrying a 3G circuit. Load math divides by this; "
                "the map shows \"10G (3G)\".",
        "syntax": "device:interface=capacity, comma-separated",
        "example": "core1:1/0/16=3G",
    },
    "PATCHBAY_PANELS": {
        "what": "Patch panels. The regex's first capture group is the panel "
                "position a port description claims. Size 0 sizes the panel "
                "by the highest position seen.",
        "syntax": "name:size=regex, comma-separated",
        "example": "Basement:12=\\[(\\d+)\\]",
    },
    "PATCHBAY_WAN_NAME": {
        "what": "Internet providers, paired by position with "
                "PATCHBAY_WAN_PORT. One name with several ports is "
                "redundant circuits to one provider.",
        "syntax": "provider name, comma-separated",
        "example": "Example Fiber",
    },
    "PATCHBAY_WAN_PORT": {
        "what": "Where each internet provider physically lands.",
        "syntax": "device:interface, comma-separated",
        "example": "core1:1/0/16",
    },
    "PATCHBAY_SNAPSHOT_AT": {
        "what": "Local time for the daily break-glass snapshot; the poller "
                "checks it each cycle. Empty means on-demand only, from the "
                "Snapshots page.",
        "syntax": "HH:MM, 24-hour local time",
        "example": "03:30",
    },
    "PATCHBAY_CONFIG_KEEP": {
        "what": "How many firewall config revisions to keep per device; "
                "older ones are trimmed on the poll that stores a new "
                "revision. 0 keeps everything.",
        "syntax": "whole number, default 50",
        "example": "200",
    },
    "PATCHBAY_ALERT_SNAPSHOT": {
        "what": "Take a break-glass snapshot when a critical alert is raised "
                "or escalated, after the poll that notices it. Off by "
                "default. Alert snapshots are named …-alert.html and kept "
                "apart from the tiers.",
        "syntax": "on or off (also true/false, yes/no, 1/0)",
        "example": "on",
    },
    "PATCHBAY_ALERT_SNAPSHOT_COOLDOWN": {
        "what": "At most one alert snapshot per this many minutes, whatever "
                "raised it. 0 means no cooldown.",
        "syntax": "whole number of minutes, default 60",
        "example": "120",
    },
    "PATCHBAY_ALERT_SNAPSHOT_KEEP": {
        "what": "How many alert snapshots to keep, newest first, in the "
                "snapshot and delivery directories. 0 keeps all of them. "
                "The retention tiers never touch these files.",
        "syntax": "whole number, default 10",
        "example": "20",
    },
    "PATCHBAY_LIBRENMS_DISCARDS": {
        "what": "Collect discard rates from LibreNMS for ports on a stated "
                "cable (LLDP, UniFi, or declared) to a switch, AP, "
                "firewall, or hypervisor. Costs one extra API call per such "
                "port per poll; Poll time on this page shows the cost. "
                "Off by default. Samples are only stored in the database: "
                "no page or alert reads them (#86).",
        "syntax": "on or off (also true/false, yes/no, 1/0)",
        "example": "on",
    },
    "PATCHBAY_ROUTED_ORDER": {
        "what": "Pins networks to the left of the Routed map, in this order. "
                "The rest keep the order patchbay works out.",
        "syntax": "VLAN id or network name, comma-separated",
        "example": "mgmt,20,servers",
    },
    "PATCHBAY_POLL_INTERVAL": {
        "what": "How long the poller waits between polls. /healthz reports "
                "the poller stale after three intervals.",
        "syntax": f"seconds, 1 to {settings_store.POLL_INTERVAL_MAX}, default 300",
        "example": "600",
    },
}

# Help for PATCHBAY_SNAPSHOT_KEEP, kept as its own constant beside the tier
# parser's default so /ops and docs/configuration.md describe one syntax.
SNAPSHOT_KEEP_HELP = {
    "what": "Which break-glass snapshots to keep, by tier: the first of "
            "each recent day, week, month, and year, plus the first ever "
            "and always the newest. A spec that fails to parse prunes "
            "nothing.",
    "syntax": "comma-separated terms: N or Nd (daily), Nw (weekly), Nm "
              "(monthly), Ny (yearly), first; 0 in a tier = unlimited; a "
              "bare 0 = keep everything",
    "example": DEFAULT_SPEC,
}
DECLARATION_HELP["PATCHBAY_SNAPSHOT_KEEP"] = SNAPSHOT_KEEP_HELP


def stored_settings(db_path: str, timeout: float = 10) -> settings_store.Stored:
    """The database's settings. An absent database has none; one that
    can't be read (locked, corrupt) raises rather than pass for empty."""
    try:
        os.stat(db_path)
    except FileNotFoundError:
        return settings_store.Stored()
    except OSError as e:
        raise DeclarationReadError(str(e)) from e
    try:
        conn = sqlite3.connect(db_path, timeout=timeout)
        try:
            return settings_store.read(conn)
        finally:
            conn.close()
    except sqlite3.Error as e:
        raise DeclarationReadError(str(e)) from e


@dataclass(frozen=True)
class Settings:
    db_path: str
    # TLS verification for API calls: True, False, or a CA bundle path.
    # PATCHBAY_TLS_VERIFY=1 (default) | 0 | /path/to/ca.pem
    tls_verify: bool | str
    # Site-provided identity aliases, e.g. a chassis serial no source maps:
    # PATCHBAY_ALIASES="ABC123456=core1,oldname=newname"
    aliases: dict[str, str]
    # Declared unmanaged switches (ports the operator knows feed one), shown
    # even when too few MACs are live to infer them:
    # PATCHBAY_UNMANAGED="core1:1/0/12,edge1:ethernet1/1/5"
    # Optional custom label: "k8s-switch=core1:1/0/12"
    unmanaged: list[tuple[str | None, str, str]]
    # Operator-declared cabling facts that no protocol reveals:
    # PATCHBAY_LINKS="edge1:ethernet1/2/2=vmhost2:vmnic3"
    links: list[tuple[str, str, str, str]]
    # Routed-view rail order override (ADR-0002): named networks (VLAN id or
    # name) pin to the left in the declared order; the rest keep the computed
    # order. PATCHBAY_ROUTED_ORDER="mgmt,20,servers"
    routed_order: tuple[str, ...]
    # Internet cloud nodes and where they physically land. Both accept a
    # comma-separated list, paired by position:
    #   one name, several ports  -> redundant links to one provider (one cloud
    #                               node, one edge per port)
    #   several names and ports  -> paired in order; leftover ports join the
    #                               last provider named
    #   more names than ports    -> the extra names have nowhere to attach and
    #                               are dropped with a parse warning
    # A single provider with a single port is the common case and needs no
    # list syntax: PATCHBAY_WAN_NAME="Fiber", PATCHBAY_WAN_PORT="sw1:1/0/16".
    wan_names: tuple[str, ...]
    wan_ports: tuple[tuple[str, str], ...]
    # Which cloud node each port lands on: index into wan_names, per wan_ports
    # entry. Empty when no ports are declared (the cloud hangs off the firewall).
    wan_pairing: tuple[int, ...]
    # Out-of-band / component pairs: "this box is part of that box"
    # (BMC/CIMC/iDRAC and the server it manages):
    # PATCHBAY_RELATED="cimc1=vmhost1"
    related: list[tuple[str, str]]
    # Trunk ports with a restricted VLAN list. Elsewhere every VLAN is assumed
    # to pass (trunks flood by default; we can't read allowed-lists via SNMP):
    # PATCHBAY_VLAN_FILTER="core1:1/0/11=1+24+73,edge1:ethernet1/2/2=1+73"
    vlan_filters: dict[tuple[str, str], set[int]]
    # Real capacity where the service is below the port speed (a 10G port
    # carrying a 3G circuit): PATCHBAY_CAPACITY="core1:1/0/16=3G". Load
    # math divides by the capacity, and the topology label shows both:
    # "10G (3G)". Values take a G or M suffix ("3G", "500M", "2.5G").
    capacities: dict[tuple[str, str], int]
    # Patch panels as name:size=regex; the regex's first capture group is the
    # panel position a port description claims. Distinct prefixes keep panels
    # apart ("attic:16=\[(\d+)\],rack:12=r(\d+)") — collision avoidance is the
    # operator's job. Names may contain spaces; size 0 = size by the highest
    # position seen. Unset = one implicit panel matching [n], unsized.
    panels: list[tuple[str, int, str]]
    # LibreNMS
    librenms_url: str | None
    librenms_token: str | None
    # Oxidized REST API (config history), e.g. http://oxidized:8888
    oxidized_url: str | None
    # phpIPAM
    ipam_url: str | None
    ipam_app_id: str | None
    ipam_token: str | None
    # UniFi (self-hosted Network app: local admin + cookie auth)
    unifi_url: str | None
    unifi_user: str | None
    unifi_pass: str | None
    # OPNsense
    opnsense_host: str | None
    opnsense_api_key: str | None
    opnsense_api_secret: str | None
    # pfSense (pfSense REST API package — pfrest; one key, sent as x-api-key)
    pfsense_host: str | None
    pfsense_api_key: str | None
    # vSphere
    vsphere_host: str | None
    vsphere_user: str | None
    vsphere_pass: str | None
    # Per-source verify override (VSPHERE_TLS_VERIFY): vCenter often serves a
    # VMCA self-signed cert, so it can relax alone without weakening the rest.
    vsphere_tls_verify: bool | str
    # --- serving the UI itself ---
    # PATCHBAY_TLS=off (default) | direct. "direct" serves HTTPS from
    # PATCHBAY_TLS_CERT / PATCHBAY_TLS_KEY (PEM paths) and picks up renewed
    # files without a manual restart — any ACME client that drops files works
    # (Certwarden pull scripts, certbot deploy hooks, ...). "off" is for plain
    # HTTP or a TLS-terminating reverse proxy in front.
    tls_mode: str
    tls_cert: str | None
    tls_key: str | None
    # PATCHBAY_AUTH=none (default) | password | oidc.
    # password: one shared secret — PATCHBAY_PASSWORD_HASH (from
    #   `patchbay hash-password`) or, discouraged, PATCHBAY_PASSWORD plain.
    # oidc: authorization-code flow against any OAuth2/OIDC provider.
    auth_mode: str
    password_hash: str | None
    password_plain: str | None
    # Session cookie signing secret; auto-generated and persisted in the DB
    # when unset. Set it explicitly to share sessions across replicas.
    session_secret: str | None
    session_hours: float
    # Generic OIDC provider description (the glidepath pattern: endpoints +
    # claim path, no vendor-specific code).
    oidc_client_id: str | None
    oidc_client_secret: str | None
    oidc_auth_url: str | None
    oidc_token_url: str | None
    oidc_userinfo_url: str | None      # preferred identity source when set
    oidc_scopes: str                   # default "openid email profile"
    oidc_identity_path: str            # dot-path into userinfo/id_token claims
    # Exact redirect URL registered at the provider; derived from the request
    # (honoring X-Forwarded-Proto) when unset.
    oidc_redirect_url: str | None
    # Comma-separated identities allowed in; empty = any authenticated one.
    oidc_allowed: frozenset[str]
    # Entries the parsers skipped as malformed. Silent drops are dangerous for
    # declarations (an undeclared link gets *deleted*), so poll prints these
    # and /ops shows them.
    parse_warnings: tuple[str, ...]
    # 'db' for each variable in DECLARATION_VARS whose setting is set;
    # absent when patchbay uses the default.
    declaration_sources: dict[str, str]
    # False when the stored settings couldn't be read (locked/corrupt). Every
    # declaration below is then missing, not removed: no poll may run on it,
    # because a false empty would delete real cabling.
    declarations_readable: bool
    # Break-glass snapshots: output directory (default: snapshots/ beside the
    # DB) and the retention tiers (retention.py). None means the stored spec
    # couldn't be read: nothing is pruned until it can, because the default
    # in its place could delete history it keeps.
    snapshot_dir: str
    snapshot_keep: KeepSpec | None
    # Optional second destination the finished snapshot is copied to — a
    # mounted share on the box that syncs off-site. Kept separate from
    # snapshot_dir so a delivery failure never costs you the snapshot.
    snapshot_deliver_dir: str | None
    # "HH:MM" local time for the poller to write one snapshot a day; unset
    # means on-demand only.
    snapshot_at: str | None
    # Config revisions kept per device (0 = unlimited). Where the value came
    # from is declaration_sources["PATCHBAY_CONFIG_KEEP"], absent = default.
    # None = the stored value couldn't be read this cycle: trim nothing.
    config_keep: int | None
    # Snapshot on critical (#66): the flag, the cooldown in minutes (0 =
    # none), and the alert snapshots' own keep count (0 = unlimited).
    alert_snapshot: bool = False
    alert_snapshot_cooldown: int = ALERT_SNAPSHOT_COOLDOWN_DEFAULT
    # None = stored value unreadable this cycle: prune no alert snapshots.
    alert_snapshot_keep: int | None = ALERT_SNAPSHOT_KEEP_DEFAULT
    # Discard rates from LibreNMS's per-port statistics (#83): one extra API
    # call per port on a stated cable to infrastructure, so off by default.
    librenms_discards: bool = False
    # Hostnames the UI answers to (PATCHBAY_ALLOWED_HOSTS, each optionally
    # with :port). None = unset: any Host, the pre-#94 behavior. An empty
    # tuple = set, but no entry was usable: loopback only, never open.
    # localhost and the loopback addresses are always allowed
    # (auth.LOOPBACK_HOSTS).
    allowed_hosts: tuple[str, ...] | None = None
    # Seconds between poller cycles (PATCHBAY_POLL_INTERVAL, #111). The poller
    # sleeps it; /healthz reads it to know how old a poll may be.
    poll_interval: float = POLL_INTERVAL_DEFAULT
    # Bearer token for the MCP endpoint (PATCHBAY_MCP_TOKEN, ADR-0004). None
    # = unset: /mcp answers 404. A secret: never shown, logged, or returned.
    mcp_token: str | None = None
    # Whether the MCP server registers config_diff, the one tool that
    # returns config text (PATCHBAY_MCP_CONFIG_DIFFS, ADR-0004 Decision 4).
    # Env-only: config content leaving the host is the owner's call.
    mcp_config_diffs: bool = False

    @property
    def wan_name(self) -> str:
        """The first provider — the whole answer for a single-WAN site."""
        return self.wan_names[0] if self.wan_names else "internet"

    @property
    def wan_port(self) -> tuple[str, str] | None:
        return self.wan_ports[0] if self.wan_ports else None


def _declared(doc: dict[str, Any]) -> dict[str, Any]:
    """The fields of Settings that come from the database, in the shapes
    collectors and the normalizer read."""
    def port(text: str) -> tuple[str, str]:
        device, _, iface = text.partition(":")
        return device, iface

    rows = {name: doc.get(name, []) for name in (
        "aliases", "cables", "unmanaged_switches", "components", "vlan_filters",
        "capacities", "patch_panels", "internet", "routed_order")}
    landed = [e for e in rows["internet"] if "port" in e]
    # a provider needs somewhere to land; with no ports declared the cloud
    # hangs off the firewall, and only one of them can
    providers = list(dict.fromkeys(
        e["provider"] for e in landed or rows["internet"][:1])) or ["internet"]
    return dict(
        aliases={e["name"]: e["device"] for e in rows["aliases"]},
        unmanaged=[(e.get("name"), *port(e["port"])) for e in rows["unmanaged_switches"]],
        # the far side may be just a name: a host whose own port is
        # unknowable or uninteresting
        links=[(*port(e["from"]), *(port(e["to"]) if ":" in e["to"] else (e["to"], "?")))
               for e in rows["cables"]],
        related=[(e["component"], e["part_of"]) for e in rows["components"]],
        routed_order=tuple(e["network"] for e in rows["routed_order"]),
        vlan_filters={port(e["port"]): {v for t in e["vlans"]
                                        for v in settings_store.vlan_range(t) or ()}
                      for e in rows["vlan_filters"]},
        capacities={port(e["port"]): settings_store.capacity_bps(e["capacity"])
                    for e in rows["capacities"]},
        panels=[(e["name"], e["size"], e["pattern"]) for e in rows["patch_panels"]],
        wan_names=tuple(providers),
        wan_ports=tuple(port(e["port"]) for e in landed),
        wan_pairing=tuple(providers.index(e["provider"]) for e in landed),
        snapshot_at=doc.get("snapshot_at"),
        snapshot_keep=parse_keep_spec(doc.get("snapshot_keep", DEFAULT_SPEC)),
        config_keep=doc.get("config_keep", CONFIG_KEEP_DEFAULT),
        alert_snapshot=doc.get("alert_snapshot", False),
        alert_snapshot_cooldown=doc.get("alert_snapshot_cooldown",
                                        ALERT_SNAPSHOT_COOLDOWN_DEFAULT),
        alert_snapshot_keep=doc.get("alert_snapshot_keep", ALERT_SNAPSHOT_KEEP_DEFAULT),
        librenms_discards=doc.get("librenms_discards", False),
        poll_interval=float(doc.get("poll_interval", POLL_INTERVAL_DEFAULT)),
    )


UNREADABLE = ("could not read the settings from the database (locked or "
              "corrupt), so none of them apply, and no poll runs until it can")


def load_settings(*, read_db: bool = True) -> Settings:
    """Settings from the environment (the env file fills what is unset) and
    from the database.

    read_db=False skips the database: for callers that use only env-only
    fields, like the auth gate on every request (#109), which must not wait
    on SQLite. Such a Settings has no stored declarations and says they are
    unreadable, so it can never drive a poll."""
    environ = environment()
    for var, value in environ.maps[1].items():
        if var not in settings_store.VARS:   # third-party collectors read os.environ
            os.environ.setdefault(var, value)
    env = environ.get
    # malformed entries are skipped, never fatal — but recorded, because a
    # silently dropped value can matter
    warnings: list[str] = []
    doc: dict[str, Any] = {}
    readable = False
    if read_db:
        try:
            doc, notes = settings_store.effective(
                stored_settings(env("PATCHBAY_DB", "patchbay.db")), environ)
            readable = True
            warnings += notes
        except DeclarationReadError:
            warnings.append(UNREADABLE)
    declared = _declared(doc)
    if not readable:
        # the stored value may keep more than the default does, so prune and
        # trim nothing until it can be read
        declared |= dict(snapshot_keep=None, config_keep=None, alert_snapshot_keep=None)
    unplaced = dict.fromkeys(e["provider"] for e in doc.get("internet", [])
                             if e["provider"] not in declared["wan_names"])
    if unplaced:
        warnings.append(f"PATCHBAY_WAN_NAME: {', '.join(unplaced)} has no "
                        "matching PATCHBAY_WAN_PORT entry and is not shown — name one "
                        "port per provider")

    def parse_verify(raw: str) -> bool | str:
        if raw in ("1", "true", "yes"):
            return True
        if raw in ("0", "false", "no"):
            return False
        return raw  # CA bundle path (e.g. the homelab CA)

    tls_verify = parse_verify(env("PATCHBAY_TLS_VERIFY", "1"))

    raw_diffs = (env("PATCHBAY_MCP_CONFIG_DIFFS") or "").strip().lower()
    mcp_config_diffs = raw_diffs in settings_store.TRUE
    if raw_diffs and raw_diffs not in settings_store.TRUE + settings_store.FALSE:
        warnings.append(f"PATCHBAY_MCP_CONFIG_DIFFS: {raw_diffs!r} is not on "
                        "or off — config_diff stays off")

    # Host allowlist entries are names, but a URL is an easy thing to paste:
    # read "https://name:port/path" as "name:port" and say so, rather than
    # keep an entry no Host header can ever match (that fails closed for
    # everyone but loopback, with nothing on screen to say why)
    raw_hosts = [h for h in (env("PATCHBAY_ALLOWED_HOSTS") or "").split(",")
                 if h.strip()]
    hosts: list[str] = []
    for raw in raw_hosts:
        entry = raw.strip().lower()
        name = entry.split("://", 1)[-1].split("/", 1)[0].rpartition("@")[2]
        if not name.lstrip("[").split(":", 1)[0]:
            warnings.append("PATCHBAY_ALLOWED_HOSTS: skipped malformed entry "
                            f"{raw.strip()!r}")
            continue
        if name != entry:
            warnings.append(f"PATCHBAY_ALLOWED_HOSTS: read {raw.strip()!r} as "
                            f"{name!r} — list hostnames, not URLs")
        hosts.append(name)
    # set but nothing usable stays an allowlist (loopback only): an unusable
    # value must never quietly mean "any host"
    allowed_hosts = tuple(hosts) if raw_hosts else None
    if raw_hosts and not hosts:
        warnings.append("PATCHBAY_ALLOWED_HOSTS: no usable entry — only "
                        "localhost and loopback addresses are allowed")

    return Settings(
        **declared,
        db_path=env("PATCHBAY_DB", "patchbay.db"),
        tls_verify=tls_verify,
        librenms_url=env("LIBRENMS_URL"),
        librenms_token=env("LIBRENMS_TOKEN"),
        oxidized_url=env("OXIDIZED_URL"),
        ipam_url=env("IPAM_URL"),
        ipam_app_id=env("IPAM_APP_ID"),
        ipam_token=env("IPAM_TOKEN"),
        unifi_url=env("UNIFI_URL"),
        unifi_user=env("UNIFI_USER"),
        unifi_pass=env("UNIFI_PASS"),
        opnsense_host=env("OPNSENSE_HOST"),
        opnsense_api_key=env("OPNSENSE_API_KEY"),
        opnsense_api_secret=env("OPNSENSE_API_SECRET"),
        pfsense_host=env("PFSENSE_HOST"),
        # accept the older name from the PR's first round so a working env
        # doesn't break on upgrade; PFSENSE_API_KEY is the documented one
        pfsense_api_key=env("PFSENSE_API_KEY") or env("PFSENSE_API_SECRET"),
        vsphere_host=env("VSPHERE_HOST"),
        vsphere_user=env("VSPHERE_USER"),
        vsphere_pass=env("VSPHERE_PASS"),
        vsphere_tls_verify=(parse_verify(env("VSPHERE_TLS_VERIFY", ""))
                            if env("VSPHERE_TLS_VERIFY") else tls_verify),
        tls_mode=(env("PATCHBAY_TLS", "off") or "off").strip().lower(),
        tls_cert=env("PATCHBAY_TLS_CERT"),
        tls_key=env("PATCHBAY_TLS_KEY"),
        auth_mode=(env("PATCHBAY_AUTH", "none") or "none").strip().lower(),
        password_hash=env("PATCHBAY_PASSWORD_HASH"),
        password_plain=env("PATCHBAY_PASSWORD"),
        session_secret=env("PATCHBAY_SESSION_SECRET"),
        session_hours=float(env("PATCHBAY_SESSION_HOURS", "12") or 12),
        oidc_client_id=env("PATCHBAY_OIDC_CLIENT_ID"),
        oidc_client_secret=env("PATCHBAY_OIDC_CLIENT_SECRET"),
        oidc_auth_url=env("PATCHBAY_OIDC_AUTH_URL"),
        oidc_token_url=env("PATCHBAY_OIDC_TOKEN_URL"),
        oidc_userinfo_url=env("PATCHBAY_OIDC_USERINFO_URL"),
        oidc_scopes=env("PATCHBAY_OIDC_SCOPES", "openid email profile") or "openid email profile",
        oidc_identity_path=env("PATCHBAY_OIDC_IDENTITY_PATH", "email") or "email",
        oidc_redirect_url=env("PATCHBAY_OIDC_REDIRECT_URL"),
        oidc_allowed=frozenset(
            s.strip().lower() for s in (env("PATCHBAY_OIDC_ALLOWED") or "").split(",")
            if s.strip()),
        parse_warnings=tuple(warnings),
        declaration_sources=dict.fromkeys(settings_store.texts(doc), "db"),
        declarations_readable=readable,
        snapshot_dir=(env("PATCHBAY_SNAPSHOT_DIR")
                      or os.path.join(os.path.dirname(env("PATCHBAY_DB", "patchbay.db"))
                                      or ".", "snapshots")),
        snapshot_deliver_dir=env("PATCHBAY_SNAPSHOT_DELIVER_DIR") or None,
        allowed_hosts=allowed_hosts,
        mcp_token=(env("PATCHBAY_MCP_TOKEN") or "").strip() or None,
        mcp_config_diffs=mcp_config_diffs,
    )
