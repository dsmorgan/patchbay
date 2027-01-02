"""What patchbay runs on, as one `Settings`.

Paths, sign-in, and HTTPS come from environment variables, typically loaded
from a site .env file. Its path comes from PATCHBAY_ENV, defaulting to ./.env.
The settings that describe the network or how patchbay behaves come from the
database (settings_store.py, ADR-0005); their variables count only on the
first start, which imports them. The data sources come from the env file until
the database takes them over, and from the database after that (sources.py).
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import ssl
from collections import ChainMap
from dataclasses import dataclass, field, make_dataclass
from types import MappingProxyType
from typing import Any, Mapping

from dotenv.main import DotEnv

from . import access, db, managed, plugin_settings, readonly, settings_store, sources, stats, wizard

log = logging.getLogger(__name__)
from .retention import DEFAULT_SPEC, KeepSpec, parse_keep_spec
from .settings_store import DeclarationReadError
from .vault import KeyProblem, Vault

# Seconds between polls when no interval is set.
POLL_INTERVAL_DEFAULT = 300.0


def environment() -> ChainMap:
    """The process environment over the env file, which is read afresh and
    not loaded: the poller's supervisor must not hand its child polls an old
    copy. `maps` keeps them apart: the process, the file, and, below both, what
    the database stands in for (access.derive)."""
    process = dict(os.environ)
    if not (process.get("PATCHBAY_POLL_INTERVAL") or "").strip():
        process.pop("PATCHBAY_POLL_INTERVAL", None)   # compose passes unset as empty
    file = DotEnv(process.get("PATCHBAY_ENV", ".env"), encoding="utf-8",
                  override=False).dict()
    file = {k: v for k, v in file.items() if v is not None}
    # an empty value is how compose passes an unset variable, and it must not
    # hide the stored password from the third map
    for name in access.LOCKING:
        if not (process.get(name) or "").strip():
            process.pop(name, None)
        if not (file.get(name) or "").strip():
            file.pop(name, None)
    # The stored password stands in for PATCHBAY_AUTH and the hash where the
    # env file leaves them unset (#335). Lowest, so the env file wins, and a
    # map of its own, so nothing can set its flags from outside.
    return ChainMap(process, file, access.derive(process, file))


# Variables that change what code a program runs: patchbay's own processes
# inherit what load_settings copies from the env file, and it copies none of
# these (#664). In order: Python, the system's loader and C library, OpenSSL
# (its config can load a module), a shell's start, where programs are found,
# and the home folder, which has Python's user packages. Python's are spelled
# out so that PYTHONANYWHERE_TOKEN isn't one. SSLKEYLOGFILE
# runs nothing, but it writes the keys of every TLS connection to a file.
# Proxies, certificate files, and TZ are the operator's to set, so they are
# copied. git's aren't here: the build label gives git its own environment.
_RUNTIME = re.compile(
    r"PYTHON[A-Z0-9]*|PYTHON_.*|__PYVENV_LAUNCHER__"
    r"|LD_.*|DYLD_.*|GLIBC_TUNABLES|GCONV_PATH"
    r"|OPENSSL_.*|SSLKEYLOGFILE"
    r"|BASH_.*|ENV|SHELLOPTS|BASHOPTS|IFS|PS4|ZDOTDIR"
    r"|PATH|HOME", re.S)


def _skipped(name: str) -> bool:
    """Whether load_settings leaves a name in the env file out of os.environ:
    one of the above, or one that no environment can hold."""
    return bool(_RUNTIME.fullmatch(name)) or "=" in name or "\0" in name


def not_copied(env: ChainMap) -> list[str]:
    """The names in the env file that load_settings doesn't copy into
    os.environ. One that the process has too isn't listed: the process's
    own value counts, as for any other."""
    process, file = env.maps[:2]
    return [name for name in file if name not in process and _skipped(name)]


def read_poll_interval(env: ChainMap) -> float:
    """Seconds between polls, for the poller's loop, which can't use
    load_settings (see `environment`). Raises DeclarationReadError."""
    stored = stored_settings(env.get("PATCHBAY_DB", "patchbay.db"), timeout=1)
    return settings_store.effective(stored, env)[0].get(
        "poll_interval", POLL_INTERVAL_DEFAULT)


# Stored config revisions kept per device when PATCHBAY_CONFIG_KEEP is unset.
CONFIG_KEEP_DEFAULT = 50

# Snapshot on critical (#66): off unless a site turns it on; at most one per
# cooldown (minutes), and its own newest-n count beside the tiers.
ALERT_SNAPSHOT_COOLDOWN_DEFAULT = 60
ALERT_SNAPSHOT_KEEP_DEFAULT = 10


def stored_settings(db_path: str, timeout: float = 10) -> settings_store.Stored:
    """The database's settings. An absent database has none, until this
    process has started (#716); one that can't be read (locked, corrupt)
    raises rather than pass for empty."""
    if db.started() and db.missing(db_path):
        raise DeclarationReadError(db.MISSING_TEXT)
    try:
        os.stat(db_path)
    except FileNotFoundError:
        return settings_store.Stored()
    except OSError as e:
        raise DeclarationReadError(str(e)) from e
    try:
        conn = readonly.connect(db_path, timeout)
        try:
            return settings_store.read(conn)
        finally:
            conn.close()
    except sqlite3.Error as e:
        raise DeclarationReadError(str(e)) from e


@dataclass(frozen=True)
class _SettingsBase:
    db_path: str
    # TLS verification for API calls: True, False, or a CA bundle path.
    # PATCHBAY_TLS_VERIFY=1 (default) | 0 | /path/to/ca.pem
    # The default for a source: use verify_for(source) to connect to one.
    tls_verify: bool | str
    # Site-provided identity aliases, e.g. a chassis serial no source maps:
    # PATCHBAY_ALIASES="ABC123456=core1,oldname=newname"
    aliases: dict[str, str]
    # each renamed device's earlier names, by its name now (#747)
    former_names: dict[str, tuple[str, ...]] = field(default_factory=dict, kw_only=True)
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
    # Internet cloud nodes and where they physically land, from the stored
    # entries, one per circuit. Entries that share a provider are redundant
    # links to it: one cloud node, one edge per port. A provider with no port
    # has nowhere to attach once another has one, so it is left out with a
    # warning.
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
    # The data sources (sources.py). Every field of one that isn't set up, or
    # whose saved credential can't be read (`unusable`), is None, so nothing
    # can connect to it.
    # LibreNMS
    librenms_url: str | None
    librenms_token: str | None
    # Oxidized REST API (config history), e.g. http://oxidized:8888
    oxidized_url: str | None
    # phpIPAM
    ipam_url: str | None
    ipam_app_id: str | None
    ipam_token: str | None
    # UniFi (the Network app, self-hosted or on UniFi OS: local admin + cookie
    # auth). The site has no variable, and None means "default" (#686)
    unifi_url: str | None
    unifi_user: str | None
    unifi_pass: str | None
    unifi_site: str | None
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
    # How long a sign-in lasts, in hours (#531): PATCHBAY_SESSION_HOURS when
    # set, else the value chosen on Settings, else 30 days; always within
    # access.SESSION_HOURS_MIN..MAX.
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
    # and Settings or Ops shows them.
    parse_warnings: tuple[str, ...]
    # the settings_store.SETTINGS names that have a stored value; patchbay
    # uses the default for the rest
    configured: frozenset[str]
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
    # from is "config_keep" in `configured`; absent = default.
    # None = the stored value couldn't be read this cycle: trim nothing.
    config_keep: int | None
    # Snapshot on critical (#66): the flag, the cooldown in minutes (0 =
    # none), and the alert snapshots' own keep count (0 = unlimited).
    # The "deliver to /share" switch (#342) and where the effective
    # snapshot_deliver_dir came from: "env" (PATCHBAY_SNAPSHOT_DELIVER_DIR,
    # which wins), "share" (the switch is on and /share is mounted), or None.
    snapshot_share: bool = False
    snapshot_deliver_from: str | None = None
    alert_snapshot: bool = False
    alert_snapshot_cooldown: int = ALERT_SNAPSHOT_COOLDOWN_DEFAULT
    # None = stored value unreadable this cycle: prune no alert snapshots.
    alert_snapshot_keep: int | None = ALERT_SNAPSHOT_KEEP_DEFAULT
    # Which statistics backend supplies graphs (and, when opted in, rates).
    stats_backend: str = "librenms"
    stats_rate_poll: bool = False
    # Discard rates from LibreNMS's per-port statistics (#83): one extra API
    # call per port on a stated cable to infrastructure, so off by default.
    librenms_discards: bool = False
    # Pin LibreNMS devices to their DNS addresses (#307, #309): once,
    # follow, or off (pins.MODES). The poll sets LibreNMS's overwrite_ip
    # from DNS while it isn't off.
    librenms_pin_ips: str = "once"
    # The poller's daily check for a newer release (#331): one GET of a
    # public URL, which sends nothing about the install. On unless the
    # operator turns it off; unreadable settings leave it off for the cycle.
    update_check: bool = True
    # Which OPNsense DHCP lease backends patchbay asks (#609); both are on by
    # default, so both endpoints are called until one is turned off.
    opnsense_isc_leases: bool = True
    opnsense_dnsmasq_leases: bool = True
    # Scheduled backups (#341): on unless turned off, at "HH:MM" local time
    # (None = 03:00), keeping this many (0 = all; None = the stored value
    # couldn't be read, so prune nothing).
    backup_schedule: bool = True
    backup_at: str | None = None
    backup_keep: int | None = 7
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
    # Setup mode (#335): a new install from the stack file with no password
    # yet. The web service serves only the setup page and /healthz.
    setup: bool = False
    # The database couldn't be read to learn whether it holds a password, and
    # this process has never read it (#335): the web service answers 503
    # until it can, rather than guess the sign-in mode either way.
    signin_unreadable: bool = False
    # Where session_hours came from: "env", "stored" (Settings), or "default".
    session_hours_from: str = "default"
    # The stored session generation (#531), part of every session's
    # fingerprint; "" until Sign out everywhere first runs.
    session_generation: str = ""
    # The earliest issue time a session may have (#531): moved forward when
    # Settings shortens the lifetime; 0 until then.
    session_not_before: float = 0
    # Sign-in is on and this process has never read the database, so the
    # session generation is unknown: no session cookie can be judged, and the
    # gate answers 503 to a request that carries one rather than guess (#531).
    session_unknown: bool = False
    # Each source's own certificate check, where it has one: vCenter often
    # serves a self-signed cert, so it can relax alone without weakening the
    # rest.
    source_verify: Mapping[str, bool | str] = field(default_factory=dict)
    # The sources that are set up but whose saved credential can't be
    # decrypted, each with why. They still count as configured
    # (collectors.available): a poll of one fails, and nothing of it is
    # treated as removed.
    unusable: Mapping[str, str] = field(default_factory=dict)
    # What someone set for each plugin that declares settings (#644), and why
    # not for one whose settings aren't complete: like one in `unusable`, it
    # counts as configured, and its poll fails. So does one that isn't
    # installed anymore. Read one with values_for.
    plugins: Mapping[str, plugin_settings.Values] = field(default_factory=dict)
    incomplete: Mapping[str, str] = field(default_factory=dict)
    # The saved secrets of the plugins that aren't in use: incomplete, or not
    # installed. Nothing connects with them. They are here to be hidden.
    idle_secrets: tuple[str, ...] = field(default=(), repr=False)
    # The built-in engines that the stack manages and how each stands (#351).
    # Never holds the token: that is in `librenms_token`, like a typed one.
    managed: tuple[managed.Managed, ...] = ()

    def check_for(self, source: str) -> bool | str:
        """A source's certificate check, to show: True, False, or a CA file."""
        return self.source_verify.get(source, self.tls_verify)

    def verify_for(self, source: str) -> bool | str | ssl.SSLContext:
        """The same, to connect with: httpx's `verify`. A CA file that someone
        entered for this source is read here (sources.BadCA), not by httpx."""
        own = self.source_verify.get(source)
        return sources.ca_context(own) if isinstance(own, str) else self.check_for(source)

    def values_for(self, source: str) -> Mapping[str, Any]:
        """The values of the settings that a plugin declares, by field name:
        read-only, None for one that isn't set, and empty while the plugin
        isn't set up."""
        mine = (self.plugins or {}).get(source)
        return mine.values if mine else MappingProxyType({})

    @property
    def vsphere_tls_verify(self) -> bool | str:
        """What this was called before every source had its own."""
        return self.check_for("vsphere")

    @property
    def wan_name(self) -> str:
        """The first provider — the whole answer for a single-WAN site."""
        return self.wan_names[0] if self.wan_names else "internet"

    @property
    def wan_port(self) -> tuple[str, str] | None:
        return self.wan_ports[0] if self.wan_ports else None


def _backend_fields() -> list[tuple[str, Any, Any]]:
    """The Settings fields that backends declare: their source's address and
    credential fields, and their own stored settings."""
    names = set(_SettingsBase.__dataclass_fields__)
    out: list[tuple[str, Any, Any]] = []

    def add(name: str, typ: Any, default: Any) -> None:
        if name in names:
            raise ValueError(f"duplicate settings field from a statistics backend: {name}")
        names.add(name)
        if isinstance(default, (dict, list, set)):
            out.append((name, typ, field(default_factory=type(default))))
        else:
            out.append((name, typ, field(default=default)))

    for backend in stats.BACKENDS.values():
        if backend.source is not None:
            source = backend.source
            for name in dict.fromkeys((source.address, *source.parts.values(), *source.vars)):
                add(name, str | None, None)
        for spec in backend.settings:
            add(spec.name, Any, spec.default)
    return out


Settings = make_dataclass("Settings", _backend_fields(), bases=(_SettingsBase,),
                          frozen=True, namespace={"__module__": __name__})
BACKEND_SETTINGS = {spec.name: spec.default
                    for backend in stats.BACKENDS.values() for spec in backend.settings}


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
        former_names={d["name"]: tuple(d["was"]) for d in doc.get("devices", ()) if d.get("was")},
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
        stats_backend=doc.get("stats_backend", "librenms"),
        **{name: doc.get(name, default) for name, default in BACKEND_SETTINGS.items()},
        stats_rate_poll=doc.get("stats_rate_poll", False),
        librenms_discards=doc.get("librenms_discards", False),
        opnsense_isc_leases=doc.get("opnsense_isc_leases", True),
        opnsense_dnsmasq_leases=doc.get("opnsense_dnsmasq_leases", True),
        librenms_pin_ips=doc.get("librenms_pin_ips", "once"),
        update_check=doc.get("update_check", True),
        backup_schedule=doc.get("backup_schedule", True),
        backup_at=doc.get("backup_at"),
        backup_keep=doc.get("backup_keep", 7),
        poll_interval=float(doc.get("poll_interval", POLL_INTERVAL_DEFAULT)),
    )


def unusable_sources(stored: settings_store.Stored, env: Mapping[str, str]) -> Mapping[str, str]:
    """Settings.unusable, for a caller that mustn't run load_settings: that
    copies the env file into os.environ, where it would hide later edits."""
    return _source_fields(stored, settings_store.effective(stored, env)[0], env).get("unusable", {})


def _source_fields(stored: settings_store.Stored, doc: Mapping[str, Any],
                   env: Mapping[str, str]) -> dict[str, Any]:
    """The fields of Settings that the sources fill: from the database once
    it owns them, or will with the first start, and else from the env file.
    The plugins' settings are only ever in the database."""
    out = _built_in_fields(stored, doc, env)
    found, checks, unusable, incomplete, idle = _plugin_values(stored, doc, env)
    return {**out, "plugins": found, "incomplete": incomplete, "idle_secrets": tuple(idle),
            "source_verify": {**out["source_verify"], **checks},
            "unusable": {**out.get("unusable", {}), **unusable}}


def _plugin_values(stored: settings_store.Stored, doc: Mapping[str, Any],
                   env: Mapping[str, str]) -> tuple[dict, dict, dict, dict, list[str]]:
    """Settings.plugins for each installed plugin that has an entry, each
    one's certificate check, those that can't be polled, with why, and the
    secrets that are saved and not in use."""
    values, checks, unusable, incomplete = {}, {}, {}, {}
    idle: list[str] = []
    entries, vault = doc.get("plugins", ()), Vault(env)
    pending = {} if stored.seeded else settings_store.plugin_secrets_from_env(env, entries)[0]
    for e in entries:
        name, fields = e["source"], sources.plugin_fields(e["source"])
        if fields and "verify_certificate" in e:
            checks[name] = e["verify_certificate"]
        credential = pending.get(name, {})
        if name in stored.credentials:
            try:
                credential = vault.open(sources.target(e), stored.credentials[name][0])
            except KeyProblem as problem:
                if fields and sources.plugin_secrets(name):
                    unusable[name] = str(problem)
                    continue
        # what it has beyond what the plugin declares now stays a secret
        idle += [v for part, v in credential.items()
                 if part not in sources.plugin_secrets(name)]
        if not fields:
            # not in use. One that isn't installed is still set up, so its poll
            # fails (#718)
            if fields is None and name not in sources.SOURCES:
                incomplete[name] = _not_installed(name)
            continue
        got, wrong = plugin_settings.resolve(fields, e["settings"], credential)
        if wrong:
            idle += credential.values()
            incomplete[name] = f"Fill in these on Settings, under Data sources: {', '.join(wrong)}."
        else:
            values[name] = got
    return values, checks, unusable, incomplete, idle


def _not_installed(name: str) -> str:
    from .collectors import plugins         # it imports this

    if why := next((p["error"] for p in plugins() if p.get("refused") == name), None):
        return f"The plugin didn't load: {why}. Fix that, or delete the source on Settings."
    # which other plugin didn't load isn't known: it can't say its name
    what = ("isn't installed, or didn't load: Settings, under Data sources, lists the plugins"
            if any(p["error"] for p in plugins()) else "isn't installed")
    return (f"The plugin {what}. Install it again (in a container, put its wheel in the "
            "plugins folder and restart both services), or delete the source on Settings.")


def _built_in_fields(stored: settings_store.Stored, doc: Mapping[str, Any],
                     env: Mapping[str, str]) -> dict[str, Any]:
    if "sources" not in doc:
        checks = {name: sources.env_verify(env, name) for name in sources.VERIFY_VARS}
        fields = sources.env_fields(env)
        typed = {n: sources.split_login(fields[s.address])[0]
                 for n, s in sources.SOURCES.items() if fields[s.address]}
        found, states = managed.resolve(
            typed, starting=wizard.starting(stored.installed_at))
        return {**fields, **found, "managed": states,
                "source_verify": {n: v for n, v in checks.items() if v is not None}}
    out: dict[str, Any] = dict.fromkeys(sources.FIELDS)
    checks, unusable, vault = {}, {}, Vault(env)
    pending = {} if stored.seeded else sources.credentials_for(env, doc["sources"])
    for e in doc["sources"]:
        name = e["source"]
        if "verify_certificate" in e:
            checks[name] = e["verify_certificate"]
        try:
            credential = (vault.open(sources.target(e), stored.credentials[name][0])
                          if name in stored.credentials else pending.get(name, {}))
        except KeyProblem as problem:
            unusable[name] = str(problem)
        else:
            out |= sources.fields(e, credential)
    found, states = managed.resolve({e["source"]: e["address"] for e in doc["sources"]},
                                    starting=wizard.starting(stored.installed_at))
    for m in states:
        if m.typed and m.state == "polled":
            # the engine took the entry's place (#357): its credential isn't used
            unusable.pop(m.source, None)
            checks.pop(m.source, None)
    return {**out, **found, "managed": states, "source_verify": checks, "unusable": unusable}


UNREADABLE = ("could not read the settings from the database (locked or "
              "corrupt), so none of them apply, and no poll runs until it can")


SHARE_DIR = "/share"    # where the stack file mounts the share (#342)


def share_mounted(path: str = SHARE_DIR) -> bool:
    """Whether the stack file's share is mounted. The image has an empty
    /share of its own, so a directory isn't enough: only a mount means that
    something outside the container reads what lands there."""
    return os.path.ismount(path)


def private_from(settings: "Settings") -> list[str]:
    """The folders a backup must never go to: where snapshot copies are
    delivered, and the share whenever it is mounted, even with the switch
    off or the variable pointing elsewhere (a sync client reads it)."""
    return [d for d in (settings.snapshot_deliver_dir,
                        SHARE_DIR if share_mounted() else None) if d]


def delivery(env_dir: str | None, switch: bool) -> tuple[str | None, str | None, bool]:
    """Where snapshot copies go, where that came from, and the switch.
    PATCHBAY_SNAPSHOT_DELIVER_DIR wins (ADR-0005: the env wins where an env
    variable still exists). Without it, the switch on Settings delivers to
    /share, when it is mounted."""
    if env_dir:
        return env_dir, "env", bool(switch)
    if switch and share_mounted():
        return SHARE_DIR, "share", True
    return None, None, bool(switch)


def load_settings(*, read_db: bool = True) -> Settings:
    """Settings from the environment (the env file fills what is unset) and
    from the database.

    read_db=False skips the database: for callers that use only env-only
    fields, like the auth gate on every request (#109), which must not wait
    on SQLite. Such a Settings has no stored declarations and says they are
    unreadable, so it can never drive a poll."""
    environ = environment()
    for var, value in environ.maps[1].items():
        # for the libraries, such as a proxy. A plugin declares its settings (#717)
        if (var not in settings_store.VARS and var not in sources.VARS
                and not _skipped(var)):
            os.environ.setdefault(var, value)
    env = environ.get
    # malformed entries are skipped, never fatal — but recorded, because a
    # silently dropped value can matter
    warnings: list[str] = []
    doc: dict[str, Any] = {}
    readable = False
    # unknown until the database says who owns the sources
    connections: dict[str, Any] = dict.fromkeys(sources.FIELDS)
    if read_db:
        try:
            stored = stored_settings(env("PATCHBAY_DB", "patchbay.db"))
            doc, notes = settings_store.effective(stored, environ)
            connections = _source_fields(stored, doc, environ)
            readable = True
            warnings += notes + managed.warnings(connections["managed"])
        except DeclarationReadError:
            warnings.append(UNREADABLE)
    declared = _declared(doc)
    if not readable:
        # the stored value may keep more than the default does, so prune and
        # trim nothing until it can be read
        declared |= dict(snapshot_keep=None, config_keep=None, alert_snapshot_keep=None,
                      backup_keep=None)
    unplaced = dict.fromkeys(e["provider"] for e in doc.get("internet", [])
                             if e["provider"] not in declared["wan_names"])
    if unplaced:
        warnings.append(f"internet connections: {', '.join(unplaced)} has no port, so "
                        "the map doesn't show it — add the port on Settings")

    tls_verify = sources.parse_verify(env("PATCHBAY_TLS_VERIFY", "1"))

    raw_open = (env(sources.OVERRIDE) or "").strip().lower()
    if raw_open and raw_open not in settings_store.TRUE + settings_store.FALSE:
        warnings.append(f"{sources.OVERRIDE}: {raw_open!r} is not on or off — it stays off")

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

    auth_mode = (env("PATCHBAY_AUTH", "none") or "none").strip().lower()
    signin_unreadable = environ.maps[2].get(access.UNREADABLE_FLAG) == "1"
    session = _session(environ, env("PATCHBAY_DB", "patchbay.db"), auth_mode)
    session_unknown = session is None   # the database holds the generation, and can't be read yet
    if session is None:
        session = (access.SESSION_HOURS_DEFAULT, "default", "", 0)
    session_hours, session_from, generation, not_before = session
    if session_from == "env":
        raw = env(access.LIFETIME_VAR) or ""
        if (problem := access.bounded_hours(raw)[1]) is not None:
            warnings.append(problem)
            if problem not in _warned:
                _warned.add(problem)
                log.warning("%s", problem)

    deliver_dir, deliver_from, share_on = delivery(env("PATCHBAY_SNAPSHOT_DELIVER_DIR"),
                                                   doc.get("snapshot_share", False))
    settings = Settings(
        **declared,
        db_path=env("PATCHBAY_DB", "patchbay.db"),
        tls_verify=tls_verify,
        **connections,
        tls_mode=(env("PATCHBAY_TLS", "off") or "off").strip().lower(),
        tls_cert=env("PATCHBAY_TLS_CERT"),
        tls_key=env("PATCHBAY_TLS_KEY"),
        auth_mode=auth_mode,
        password_hash=env("PATCHBAY_PASSWORD_HASH"),
        password_plain=env("PATCHBAY_PASSWORD"),
        session_secret=env("PATCHBAY_SESSION_SECRET"),
        session_hours=session_hours,
        session_hours_from=session_from,
        session_generation=generation,
        session_not_before=not_before,
        session_unknown=session_unknown,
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
        configured=frozenset(doc),
        declarations_readable=readable,
        snapshot_dir=(env("PATCHBAY_SNAPSHOT_DIR")
                      or os.path.join(os.path.dirname(env("PATCHBAY_DB", "patchbay.db"))
                                      or ".", "snapshots")),
        snapshot_deliver_dir=deliver_dir,
        snapshot_share=share_on,
        snapshot_deliver_from=deliver_from,
        allowed_hosts=allowed_hosts,
        mcp_token=(env("PATCHBAY_MCP_TOKEN") or "").strip() or None,
        mcp_config_diffs=mcp_config_diffs,
        setup=environ.maps[2].get(access.SETUP_FLAG) == "1",
        signin_unreadable=signin_unreadable,
    )
    return settings


_warned: set[str] = set()   # each lifetime warning is logged once per process


def _session(environ: ChainMap, db_path: str,
             auth_mode: str) -> tuple[float, str, str, float] | None:
    """The sign-in lifetime in hours, where it came from, the session
    generation, and the earliest issue time a session may have (#531). PATCHBAY_SESSION_HOURS in the environment or the env
    file wins; else the value chosen on Settings; else the default. With
    sign-in off nothing reads the database. None while sign-in is on and the
    database has never been read: the generation decides which sessions
    count, and guessing it would bring back the ones that Sign out everywhere
    ended. That leaves the sign-in mode alone: an env file that sets it still
    needs no read of the database to decide it (#530)."""
    raw = next((m[access.LIFETIME_VAR] for m in environ.maps[:2]
                if (m.get(access.LIFETIME_VAR) or "").strip()), None)
    state = access.stored(db_path) if auth_mode != "none" else None
    if state is access.UNKNOWN:
        return None
    stored = state if isinstance(state, access.State) else access.State()
    gen, cutoff = stored.session_generation, stored.session_not_before
    if raw is not None:
        return access.bounded_hours(raw)[0], "env", gen, cutoff
    if stored.session_hours is not None:
        return stored.session_hours, "stored", gen, cutoff
    return access.SESSION_HOURS_DEFAULT, "default", gen, cutoff
