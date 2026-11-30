"""Environment-driven configuration.

All credentials and site specifics come from environment variables, typically
loaded from a site .env file (see the private site-config repo). The env file
path comes from PATCHBAY_ENV, defaulting to ./.env.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from dotenv import dotenv_values, load_dotenv

from .retention import DEFAULT_SPEC, KeepSpec, parse_keep_spec

# Declarations editable from the /ops page. Stored in the DB (app_state,
# key 'cfg:<VAR>') in the exact .env syntax; per key, an env value wins and
# renders the UI field read-only. Everything else (credentials, serving,
# source URLs) is env-file-only, forever.
DECLARATION_VARS = (
    "PATCHBAY_ALIASES", "PATCHBAY_UNMANAGED", "PATCHBAY_LINKS",
    "PATCHBAY_RELATED", "PATCHBAY_VLAN_FILTER", "PATCHBAY_CAPACITY",
    "PATCHBAY_PANELS", "PATCHBAY_WAN_NAME", "PATCHBAY_WAN_PORT",
    "PATCHBAY_EXPECT", "PATCHBAY_SNAPSHOT_AT", "PATCHBAY_SNAPSHOT_KEEP",
    "PATCHBAY_CONFIG_KEEP", "PATCHBAY_ALERT_SNAPSHOT",
    "PATCHBAY_ALERT_SNAPSHOT_COOLDOWN", "PATCHBAY_ALERT_SNAPSHOT_KEEP",
    "PATCHBAY_LIBRENMS_DISCARDS",
)

# Seconds between polls when PATCHBAY_POLL_INTERVAL is unset.
POLL_INTERVAL_DEFAULT = 300.0
# The longest interval honored: a larger one would overflow the timers that
# sleep it, and no poller meant to run is quieter than a day.
POLL_INTERVAL_MAX = 86400.0


def read_poll_interval() -> tuple[float, str | None]:
    """(seconds, warning or None) from PATCHBAY_POLL_INTERVAL.

    The compose files pass the variable to both services, but it also works in
    the env file, so this looks there too. It reads the file without loading
    it into os.environ: the poller supervisor calls this every cycle, and its
    child polls must still read the env file fresh themselves. An empty value
    counts as unset, because compose passes an unset variable as empty.
    """
    var = "PATCHBAY_POLL_INTERVAL"
    raw = (os.environ.get(var) or "").strip()
    if not raw:
        raw = (dotenv_values(os.environ.get("PATCHBAY_ENV", ".env")).get(var)
               or "").strip()
    if not raw:
        return POLL_INTERVAL_DEFAULT, None
    try:
        seconds = float(raw)
        if not 1 <= seconds < float("inf"):
            raise ValueError(raw)
    except ValueError:
        return POLL_INTERVAL_DEFAULT, (
            f"{var}: {raw!r} is not a number of seconds, 1 or more — using "
            f"{POLL_INTERVAL_DEFAULT:.0f}")
    if seconds > POLL_INTERVAL_MAX:
        return POLL_INTERVAL_MAX, (
            f"{var}: {raw!r} is over a day — using {POLL_INTERVAL_MAX:.0f}")
    return seconds, None


# Firewall config revisions kept per device when PATCHBAY_CONFIG_KEEP is unset.
CONFIG_KEEP_DEFAULT = 50

# Snapshot on critical (#66): off unless a site turns it on; at most one per
# cooldown (minutes), and its own newest-n count beside the tiers.
ALERT_SNAPSHOT_COOLDOWN_DEFAULT = 60
ALERT_SNAPSHOT_KEEP_DEFAULT = 10
_TRUE = ("1", "true", "on", "yes")
_FALSE = ("0", "false", "off", "no")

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
    "PATCHBAY_EXPECT": {
        "what": "Ignored (#69): its entries silence nothing. Click import "
                "as silences to turn each entry into a permanent silence, "
                "then remove this variable. The import stays here only "
                "while the variable is set. Silences have an expiry and a "
                "reason and live on the Silences tab of the Alerts page "
                "(/alerts?tab=silences).",
        "syntax": "device:interface or device, comma-separated",
        "example": "core1:1/0/16,hyp1",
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


class DeclarationReadError(Exception):
    """The DB exists but its declarations couldn't be read (locked, corrupt).
    Distinct from 'no declarations' so callers that prune on absence can
    refuse to act on a false empty — an undeclared link gets deleted."""


def _db_declarations(db_path: str) -> dict[str, str]:
    """UI-stored declaration strings. {} genuinely means none stored; a read
    failure (locked/corrupt DB) raises rather than masquerading as empty."""
    if not os.path.exists(db_path):
        return {}
    import sqlite3

    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            names = {r[1] for r in conn.execute("PRAGMA table_info(app_state)")}
            if "key" not in names:
                return {}  # table not created yet — legitimately empty
            rows = conn.execute(
                "SELECT key, value FROM app_state WHERE key LIKE 'cfg:%'").fetchall()
        finally:
            conn.close()
        return {k[4:]: v for k, v in rows}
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
    # Ignored since #69: it only feeds the import on /ops (silences.py),
    # which turns each entry into a permanent silence. "dev:iface" is a
    # port, a bare "dev" a device.
    # PATCHBAY_EXPECT="core1:1/0/16,hyp1"
    expected: set[str]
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
    # Where each declaration came from: 'env' (read-only in the UI), 'db'
    # (editable on /ops), or absent when unset everywhere.
    declaration_sources: dict[str, str]
    # False when DB-stored declarations couldn't be read (locked/corrupt): the
    # env-only view is still usable for rendering, but the poll must NOT prune
    # undeclared links on it — a false empty would delete real cabling.
    declarations_readable: bool
    # Break-glass snapshots: output directory (default: snapshots/ beside the
    # DB) and the retention tiers (retention.py). None means the spec didn't
    # parse: nothing is pruned until it does, because a typo in a retention
    # setting must not delete history.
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
    def snapshot_keep_unknown(self) -> bool:
        """True when pruning is off because a spec stored on /ops couldn't
        be read, not because the spec is bad: the two need different fixes,
        so the pages that say "pruning off" must tell them apart."""
        return (not self.declarations_readable
                and self.declaration_sources.get("PATCHBAY_SNAPSHOT_KEEP") != "env")

    @property
    def wan_name(self) -> str:
        """The first provider — the whole answer for a single-WAN site."""
        return self.wan_names[0] if self.wan_names else "internet"

    @property
    def wan_port(self) -> tuple[str, str] | None:
        return self.wan_ports[0] if self.wan_ports else None


def _parse_vlan_terms(text: str) -> set[int] | None:
    """VLAN ids from "1+24+73" or ranges like "10-20" (1-4094). None when
    any term is not one, so a typo can't turn into an empty or partial set."""
    vids: set[int] = set()
    for term in text.split("+"):
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", term.strip())
        if not m:
            return None
        lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
        if not 1 <= lo <= hi <= 4094:
            return None
        vids.update(range(lo, hi + 1))
    return vids


def load_settings(*, read_db: bool = True) -> Settings:
    """Settings from the environment (the env file fills what is unset)
    plus the declarations stored on /ops.

    read_db=False skips the database: for callers that use only env-only
    fields, like the auth gate on every request (#109), which must not wait
    on SQLite. Such a Settings has no stored declarations and says they are
    unreadable, so it can never drive a pruning poll."""
    load_dotenv(os.environ.get("PATCHBAY_ENV", ".env"))
    _env = os.environ.get
    declarations_readable = True
    stored: dict[str, str] = {}
    if read_db:
        try:
            stored = _db_declarations(_env("PATCHBAY_DB", "patchbay.db"))
        except DeclarationReadError:
            declarations_readable = False
    else:
        declarations_readable = False
    declaration_sources: dict[str, str] = {}

    def env(var: str, default: str | None = None) -> str | None:
        v = _env(var)
        if var in DECLARATION_VARS:
            if v is not None:
                declaration_sources[var] = "env"
            elif var in stored:
                declaration_sources[var] = "db"
                v = stored[var]
        return v if v is not None else default

    def parse_verify(raw: str) -> bool | str:
        if raw in ("1", "true", "yes"):
            return True
        if raw in ("0", "false", "no"):
            return False
        return raw  # CA bundle path (e.g. the homelab CA)

    tls_verify = parse_verify(env("PATCHBAY_TLS_VERIFY", "1"))
    # malformed entries are skipped, never fatal — but recorded, because a
    # silently dropped declaration can *delete* data (an undeclared link is
    # pruned on the next poll)
    warnings: list[str] = []

    def warn(var: str, spec: str) -> None:
        warnings.append(f"{var}: skipped malformed entry {spec.strip()!r}")

    if not declarations_readable and read_db:
        warnings.append("could not read stored declarations from the database "
                        "(locked or corrupt) — using env-file declarations only; "
                        "the poll will not prune links this cycle")

    aliases = {}
    for pair in (env("PATCHBAY_ALIASES") or "").split(","):
        if "=" in pair:
            alias, canonical = pair.split("=", 1)
            alias, canonical = alias.strip(), canonical.strip()
            if not alias or not canonical or alias == canonical:
                # an identity alias would hand a device's data to itself and
                # drop it on the next normalize
                warn("PATCHBAY_ALIASES", pair)
                continue
            aliases[alias] = canonical
        elif pair.strip():
            warn("PATCHBAY_ALIASES", pair)
    expected = set()
    for spec in (env("PATCHBAY_EXPECT") or "").split(","):
        s = spec.strip()
        if s:
            expected.add(":".join(part.strip() for part in s.split(":", 1)))
    if expected:
        warnings.append(
            "PATCHBAY_EXPECT: ignored, so its entries silence nothing on "
            "their own. Import any that are not yet silences with the "
            "import action on /ops, then remove the variable. Silences are "
            "on the alerts page (/alerts?tab=silences)")
    unmanaged = []
    for spec in (env("PATCHBAY_UNMANAGED") or "").split(","):
        spec = spec.strip()
        if not spec:
            continue
        label, _, port = spec.partition("=")
        if port:
            # "k8s-switch=core1:1/0/12" form
            if ":" in port:
                dev, iface = port.split(":", 1)
                unmanaged.append((label.strip(), dev.strip(), iface.strip()))
            else:
                warn("PATCHBAY_UNMANAGED", spec)
        elif ":" in label:
            # legacy "dev:iface" form
            dev, iface = label.split(":", 1)
            unmanaged.append((None, dev.strip(), iface.strip()))
        else:
            warn("PATCHBAY_UNMANAGED", spec)
    links = []
    for spec in (env("PATCHBAY_LINKS") or "").split(","):
        a, _, b = spec.partition("=")
        if b and ":" in a:
            ad, ai = a.strip().split(":", 1)
            # far side may be just a name — a host whose own port is
            # unknowable or uninteresting ("edge1:e1/1/24=basement-tv")
            bd, bi = (b.strip().split(":", 1) if ":" in b else (b.strip(), "?"))
            links.append((ad, ai, bd, bi))
        elif spec.strip():
            warn("PATCHBAY_LINKS", spec)
    related = []
    for spec in (env("PATCHBAY_RELATED") or "").split(","):
        if "=" in spec:
            comp, owner = spec.split("=", 1)
            related.append((comp.strip(), owner.strip()))
        elif spec.strip():
            warn("PATCHBAY_RELATED", spec)
    routed_order = tuple(
        x.strip() for x in (env("PATCHBAY_ROUTED_ORDER") or "").split(",")
        if x.strip())
    vlan_filters = {}
    for spec in (env("PATCHBAY_VLAN_FILTER") or "").split(","):
        port, _, vids = spec.partition("=")
        if vids and ":" in port:  # the colon must be in the port half
            dev, iface = port.strip().split(":", 1)
            vids_set = _parse_vlan_terms(vids)
            if vids_set is None:  # a bad term would block VLANs it didn't mean to
                warn("PATCHBAY_VLAN_FILTER", spec)
                continue
            vlan_filters[(dev.strip(), iface.strip())] = vids_set
        elif spec.strip():
            warn("PATCHBAY_VLAN_FILTER", spec)
    capacities = {}
    for spec in (env("PATCHBAY_CAPACITY") or "").split(","):
        port, _, cap = spec.partition("=")
        m = re.fullmatch(r"(\d+(?:\.\d+)?)([GgMm])", cap.strip())
        if m and ":" in port:
            dev, iface = port.strip().split(":", 1)
            capacities[(dev, iface)] = int(
                float(m.group(1)) * (1e9 if m.group(2) in "Gg" else 1e6))
        elif spec.strip():
            warn("PATCHBAY_CAPACITY", spec)
    wan_names = tuple(
        n.strip() for n in (env("PATCHBAY_WAN_NAME", "internet") or "").split(",")
        if n.strip()) or ("internet",)
    wan_ports: list[tuple[str, str]] = []
    for spec in (env("PATCHBAY_WAN_PORT") or "").split(","):
        if ":" in spec:
            dev, iface = spec.split(":", 1)
            wan_ports.append((dev.strip(), iface.strip()))
        elif spec.strip():
            warn("PATCHBAY_WAN_PORT", spec)
    # a provider needs somewhere to land; with no ports declared the cloud
    # hangs off the firewall, and only one of them can
    usable = wan_names[:max(len(wan_ports), 1)]
    if len(wan_names) > len(usable):
        warnings.append(
            f"PATCHBAY_WAN_NAME: {', '.join(wan_names[len(usable):])} has no "
            f"matching PATCHBAY_WAN_PORT entry and is not shown — name one "
            f"port per provider")
    # extra ports past the last named provider are redundant links to it
    wan_pairing = tuple(min(i, len(usable) - 1) for i in range(len(wan_ports)))

    panels = []
    # split only at commas that start a new name:size= entry — the regex
    # itself may contain commas (e.g. \d{1,2}); names may contain spaces
    for spec in re.split(r",(?=[^=,]+:\d+=)", env("PATCHBAY_PANELS") or ""):
        head, _, pattern = spec.partition("=")
        if pattern and ":" in head:
            pname, size = head.rsplit(":", 1)
            try:
                re.compile(pattern)
                panels.append((pname.strip(), int(size), pattern))
                continue
            except (re.error, ValueError):
                pass
        if spec.strip():
            warn("PATCHBAY_PANELS", spec)

    snapshot_at = (env("PATCHBAY_SNAPSHOT_AT") or "").strip() or None
    if snapshot_at and not re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d", snapshot_at):
        warnings.append(f"PATCHBAY_SNAPSHOT_AT: {snapshot_at!r} is not HH:MM — "
                        "the daily snapshot is off until it is")
        snapshot_at = None
    raw_spec = (env("PATCHBAY_SNAPSHOT_KEEP") or "").strip() or DEFAULT_SPEC
    snapshot_keep: KeepSpec | None
    try:
        snapshot_keep = parse_keep_spec(raw_spec)
    except ValueError as e:
        warnings.append(f"PATCHBAY_SNAPSHOT_KEEP: {raw_spec!r} is not a tier "
                        f"spec ({e}) — no snapshot is pruned until it is")
        snapshot_keep = None
    if not declarations_readable and _env("PATCHBAY_SNAPSHOT_KEEP") is None:
        # a spec stored on /ops may be unreadable right now; the default in
        # its place could prune what the stored one keeps. Skipping one
        # prune costs nothing, and the unreadable-declarations warning
        # already says why.
        snapshot_keep = None
    config_keep = CONFIG_KEEP_DEFAULT
    raw_keep = (env("PATCHBAY_CONFIG_KEEP") or "").strip()
    if raw_keep:
        try:
            config_keep = int(raw_keep)
            if config_keep < 0:
                raise ValueError(raw_keep)
        except ValueError:
            config_keep = CONFIG_KEEP_DEFAULT
            warnings.append(f"PATCHBAY_CONFIG_KEEP: {raw_keep!r} is not a "
                            "whole number of 0 or more — using "
                            f"{CONFIG_KEEP_DEFAULT}")
    if not declarations_readable and _env("PATCHBAY_CONFIG_KEEP") is None:
        # same reasoning as snapshot_keep: the stored value may keep more
        # than the default, so trim nothing until it can be read
        config_keep = None
    raw_flag = (env("PATCHBAY_ALERT_SNAPSHOT") or "").strip().lower()
    alert_snapshot = raw_flag in _TRUE
    if raw_flag and raw_flag not in _TRUE + _FALSE:
        warnings.append(f"PATCHBAY_ALERT_SNAPSHOT: {raw_flag!r} is not on or off "
                        "— alert snapshots are off")

    raw_discards = (env("PATCHBAY_LIBRENMS_DISCARDS") or "").strip().lower()
    librenms_discards = raw_discards in _TRUE
    if raw_discards and raw_discards not in _TRUE + _FALSE:
        warnings.append(f"PATCHBAY_LIBRENMS_DISCARDS: {raw_discards!r} is not on "
                        "or off — discard collection is off")

    raw_diffs = (env("PATCHBAY_MCP_CONFIG_DIFFS") or "").strip().lower()
    mcp_config_diffs = raw_diffs in _TRUE
    if raw_diffs and raw_diffs not in _TRUE + _FALSE:
        warnings.append(f"PATCHBAY_MCP_CONFIG_DIFFS: {raw_diffs!r} is not on "
                        "or off — config_diff stays off")

    def whole(var: str, default: int) -> int:
        raw = (env(var) or "").strip()
        if not raw:
            return default
        try:
            n = int(raw)
            if n < 0:
                raise ValueError(raw)
            return n
        except ValueError:
            warnings.append(f"{var}: {raw!r} is not a whole number of 0 or "
                            f"more — using {default}")
            return default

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
            warn("PATCHBAY_ALLOWED_HOSTS", raw)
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

    poll_interval, interval_warning = read_poll_interval()
    if interval_warning:
        warnings.append(interval_warning)

    alert_snapshot_cooldown = whole("PATCHBAY_ALERT_SNAPSHOT_COOLDOWN",
                                    ALERT_SNAPSHOT_COOLDOWN_DEFAULT)
    alert_snapshot_keep = whole("PATCHBAY_ALERT_SNAPSHOT_KEEP",
                                ALERT_SNAPSHOT_KEEP_DEFAULT)
    if not declarations_readable and _env("PATCHBAY_ALERT_SNAPSHOT_KEEP") is None:
        # as for config_keep: the stored count may keep more than the default
        alert_snapshot_keep = None
    return Settings(
        db_path=env("PATCHBAY_DB", "patchbay.db"),
        tls_verify=tls_verify,
        aliases=aliases,
        expected=expected,
        unmanaged=unmanaged,
        links=links,
        wan_names=usable,
        wan_ports=tuple(wan_ports),
        wan_pairing=wan_pairing,
        related=related,
        vlan_filters=vlan_filters,
        routed_order=routed_order,
        capacities=capacities,
        panels=panels,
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
        declaration_sources=declaration_sources,
        declarations_readable=declarations_readable,
        snapshot_dir=(env("PATCHBAY_SNAPSHOT_DIR")
                      or os.path.join(os.path.dirname(env("PATCHBAY_DB", "patchbay.db"))
                                      or ".", "snapshots")),
        snapshot_keep=snapshot_keep,
        snapshot_deliver_dir=env("PATCHBAY_SNAPSHOT_DELIVER_DIR") or None,
        snapshot_at=snapshot_at,
        config_keep=config_keep,
        alert_snapshot=alert_snapshot,
        alert_snapshot_cooldown=alert_snapshot_cooldown,
        alert_snapshot_keep=alert_snapshot_keep,
        librenms_discards=librenms_discards,
        allowed_hosts=allowed_hosts,
        poll_interval=poll_interval,
        mcp_token=(env("PATCHBAY_MCP_TOKEN") or "").strip() or None,
        mcp_config_diffs=mcp_config_diffs,
    )
