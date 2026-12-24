"""SQLite persistence for the normalized network model.

Collectors upsert by natural keys (device name, interface name, MAC, CIDR)
so repeated polls converge instead of duplicating. Raw API payloads are kept
in raw_payloads for debugging, for an hour (prune_raw_payloads).
"""

from __future__ import annotations

import functools
import hashlib
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import time
from collections.abc import Mapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from typing import Any, Callable, Iterable, Iterator
from urllib.parse import quote

from . import config_document, readonly, redact, release, upgrade_notes
from .ports import link_rate

log = logging.getLogger(__name__)

# gateways.status for a gateway that the firewall routes through but doesn't
# monitor (#243). Both firewalls call it online, as they do a healthy one.
GATEWAY_UNMONITORED = "not monitored"
# ... and for one that someone marked as down in the firewall: down, but no fault
GATEWAY_FORCED_DOWN = "forced down"

# Keep comments out of the gap between a table's last column and the comma
# before it: put a comment on the column before the last above that column.
# DROP COLUMN on the last column finds that comma by scanning back from the
# column's name, comments and all. A comma inside a comment stops the scan,
# and SQLite 3.50 then writes the closing parenthesis into the comment
# ("incomplete input", #159). tests/test_db_schema.py checks every table.
# A database keeps the schema text it was created with: one created before
# this fix still has the old comment in alert_rules (and, before #158, in
# alerts). So a migration that drops or renames a column must rebuild the
# table (SQLite's 12-step procedure: create the new table, copy the rows,
# drop the old, rename), never `ALTER TABLE ... DROP COLUMN`.
#
# SCHEMA alone is the whole current database (#441): a column that a migration
# adds goes here too, and tests/test_db_schema.py compares the two.
SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    mgmt_ip TEXT,
    vendor TEXT,
    model TEXT,
    os TEXT,
    role TEXT,
    role_guess INTEGER,        -- 1: `role` is only worked out (guess_role);
                               -- null: a source stated it, or there's none
    status TEXT,               -- up | down | disabled | unknown
    parent TEXT,               -- e.g. the ESXi host a VM runs on
    serial TEXT,               -- chassis serial (LLDP alias evidence)
    temperature REAL,          -- °C, device's own telemetry (liveness:
                               -- written only while up, omitted when stale)
    cpus INTEGER,              -- hardware mini-specs (#44): cores and RAM,
    mem_bytes INTEGER,         -- hypervisors only so far (vsphere reports them)
    -- source: the collector that owns this record
    source TEXT NOT NULL,
    last_seen REAL
);
CREATE TABLE IF NOT EXISTS aliases (
    alias TEXT PRIMARY KEY,    -- name some source used (fqdn, serial, ...)
    -- canonical: the devices.name it resolves to
    canonical TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'merge'  -- who wrote it: ALIAS_KINDS (#562)
);
CREATE TABLE IF NOT EXISTS interfaces (
    id INTEGER PRIMARY KEY,
    device_id INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    ifindex INTEGER,
    admin_status TEXT,
    oper_status TEXT,
    speed_bps INTEGER,
    mac TEXT,
    description TEXT,
    -- epoch seconds of the link's last state change (#468) or NULL when
    -- the source does not say: LibreNMS ifLastChange and the boot time
    last_change REAL,
    -- who reports the port (#485): when the LibreNMS collector last did,
    -- and when any other source did. A row no other source has reported
    -- is LibreNMS's alone, the only kind its unreported-port drop removes
    -- (normalize._drop_unreported_librenms_ports). The unlisted run, NULL
    -- while the latest collection lists the port: unlisted_since and
    -- unlisted_at, the first and the latest LibreNMS collection of the
    -- device in a row that left it out, and unlisted_polls, how many
    librenms_seen REAL,
    others_seen REAL,
    unlisted_since REAL,
    unlisted_at REAL,
    unlisted_polls INTEGER,
    last_seen REAL,
    in_bps INTEGER,
    out_bps INTEGER,
    ip TEXT,                   -- a firewall's own addresses (L3 view)
    ip6 TEXT,
    -- a down port reports no speed (#298): the one it last ran at, the one
    -- its name rates it at, and when patchbay saw the first (NULL: a
    -- source's word)
    last_speed_bps INTEGER,
    rated_speed_bps INTEGER,
    last_speed_at REAL,
    UNIQUE (device_id, name)
);
CREATE TABLE IF NOT EXISTS links (
    id INTEGER PRIMARY KEY,
    a_device TEXT NOT NULL,
    a_interface TEXT NOT NULL,
    b_device TEXT NOT NULL,
    b_interface TEXT NOT NULL,
    -- source: lldp | unifi | fdb-inference | vsphere-hint | … (link_sources.py)
    source TEXT NOT NULL,
    last_seen REAL,
    UNIQUE (a_device, a_interface, b_device, b_interface, source)
);
-- gear that works as a cable no switch can see (#642): its two ports, ends
-- sorted like links. passthrough_hosts records what one placed: the MAC, the
-- far end it is at, and the switch port that learns it.
CREATE TABLE IF NOT EXISTS passthroughs (
    id INTEGER PRIMARY KEY,
    a_device TEXT NOT NULL,
    a_interface TEXT NOT NULL,
    b_device TEXT NOT NULL,
    b_interface TEXT NOT NULL,
    source TEXT NOT NULL,
    last_seen REAL,
    UNIQUE (a_device, a_interface, b_device, b_interface, source)
);
CREATE TABLE IF NOT EXISTS passthrough_hosts (
    mac TEXT PRIMARY KEY,
    device TEXT NOT NULL,
    interface TEXT NOT NULL,
    switch TEXT NOT NULL,
    port TEXT NOT NULL
);
-- what each port heard over LLDP or CDP (passed_on.py, #678): links has no
-- protocol. via is normalize's: the switch on this port that a neighbor that
-- nothing monitors is behind, or NULL
CREATE TABLE IF NOT EXISTS neighbor_reports (
    device TEXT NOT NULL,
    interface TEXT NOT NULL,
    neighbor TEXT NOT NULL,
    neighbor_interface TEXT NOT NULL,
    protocol TEXT NOT NULL,     -- lldp | cdp (and its relatives) | '' unknown
    via TEXT,
    last_seen REAL NOT NULL,
    UNIQUE (device, interface, neighbor, neighbor_interface, protocol)
);
-- what each source says it is, stored by each of its polls that lands
-- (#641, source_kinds.py): a page or a snapshot of this database goes by a
-- plugin's kind and title without the plugin. `title` is null when it has
-- none.
CREATE TABLE IF NOT EXISTS source_kinds (
    source TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT
);
CREATE TABLE IF NOT EXISTS known_cables (
    a_device TEXT NOT NULL,    -- stated cables (lldp, unifi, declared) kept
    a_interface TEXT NOT NULL, -- past the evidence TTL for the link-down
    b_device TEXT NOT NULL,    -- rule (#79, known_cables.py); ends sorted
    b_interface TEXT NOT NULL, -- like links. The map never reads this.
    first_seen REAL NOT NULL,
    -- last_up: the last normalize that saw it with no end down
    last_up REAL,
    retired_at REAL,           -- operator said it is gone; NULL = live
    PRIMARY KEY (a_device, a_interface, b_device, b_interface)
);
CREATE TABLE IF NOT EXISTS endpoints (
    id INTEGER PRIMARY KEY,
    mac TEXT NOT NULL UNIQUE,
    ip TEXT,
    hostname TEXT,
    device TEXT,               -- switch it was learned on
    interface TEXT,            -- port it was learned on
    vlan INTEGER,
    source TEXT NOT NULL,
    -- hostname_lent: 1 = hostname is the name IPAM lent to a row no
    -- observer named; the phpIPAM collector refreshes these every poll (#215)
    last_seen REAL,
    hostname_lent INTEGER NOT NULL DEFAULT 0
);
-- a port's endpoints: normalize's per-port retraction, and the counts per
-- device on /topology and /ports (#208)
CREATE INDEX IF NOT EXISTS idx_endpoints_port ON endpoints (device, interface);
-- every address a source saw each MAC at, and how (#198). endpoints keeps
-- one address per MAC, whichever source wrote last; drift needs them all:
-- a Wi-Fi bridge's MAC answers ARP for the devices behind it while holding
-- its own lease. Each writer keeps its own rows (save_sightings).
-- hostname is the device's DHCP name with this sighting (#205): what it
-- reported, or what its static mapping sets; never an alias, a reverse-DNS
-- name, or a name IPAM lent.
CREATE TABLE IF NOT EXISTS address_sightings (
    mac TEXT NOT NULL,
    ip TEXT NOT NULL,
    kind TEXT NOT NULL,        -- lease | static | arp | client
    source TEXT NOT NULL,
    last_seen REAL NOT NULL,
    hostname TEXT,
    PRIMARY KEY (mac, ip, kind, source)
);
-- every further address a source reports for a MAC (#579): each address of
-- a VM's NIC that its guest tools report to vCenter (`guest`, with the NIC's
-- label), a wireless client's IPv6 addresses from the controller (`client`),
-- and the firewall's IPv6 neighbor table (`ndp`). Shown on the pages and in
-- MCP beside the sightings, never judged: drift, the endpoint's address, the
-- maps, and every count read endpoints and address_sightings, never this
-- table. Each writer keeps its own rows (save_addresses); normalize ages
-- them out with the sightings. Link-local addresses are never stored.
-- ip is compressed, with no prefix or zone; how is guest, client, or ndp;
-- nic is the VM's adapter label, from vCenter only.
CREATE TABLE IF NOT EXISTS nic_addresses (
    mac TEXT NOT NULL,
    ip TEXT NOT NULL,
    how TEXT NOT NULL,
    source TEXT NOT NULL,
    nic TEXT,
    last_seen REAL NOT NULL,
    PRIMARY KEY (mac, ip, how, source)
);
CREATE TABLE IF NOT EXISTS subnets (
    id INTEGER PRIMARY KEY,
    cidr TEXT NOT NULL UNIQUE,
    description TEXT,
    vlan INTEGER,
    source TEXT NOT NULL,
    last_seen REAL
);
CREATE TABLE IF NOT EXISTS vlans (
    id INTEGER PRIMARY KEY,
    vid INTEGER NOT NULL UNIQUE,
    name TEXT,
    source TEXT NOT NULL,
    last_seen REAL
);
-- LibreNMS pins (#309): the IP override patchbay wrote or adopted for each
-- LibreNMS device, so an override it didn't write stays the operator's, and
-- the devices the operator marked Don't pin. Keyed by LibreNMS's device_id.
CREATE TABLE IF NOT EXISTS librenms_pins (
    device_id INTEGER PRIMARY KEY,
    hostname TEXT NOT NULL,
    pinned_ip TEXT,            -- the override patchbay wrote or adopted; NULL: none
    pinned_at REAL,
    dont_pin INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS positions (
    name TEXT PRIMARY KEY,     -- topology node pinned by the user
    x REAL NOT NULL,
    y REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS fdb (
    device TEXT NOT NULL,      -- switch that learned the MAC
    interface TEXT NOT NULL,   -- port it was learned on
    mac TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'librenms',
    vlan INTEGER NOT NULL DEFAULT 0,  -- VLAN it was learned in; 0 = not reported
    -- seen_at: when the source last saw the entry (UTC ISO), if it says.
    -- aged = 1: the source kept it after the switch stopped reporting it
    -- (#429), so it places the MAC in no VLAN
    seen_at TEXT,
    aged INTEGER NOT NULL DEFAULT 0,
    -- source is part of the key: two collectors legitimately see the same
    -- MAC on the same port, and each must own (insert, refresh, delete) its
    -- own row — otherwise the first reporter owns the triple forever and
    -- its scoped delete kills a row the other source still reports. vlan is
    -- too: one MAC on a trunk is learned once per VLAN it talks in, and
    -- that per-VLAN fact is what places a trunked host on its networks.
    PRIMARY KEY (device, interface, mac, source, vlan)
);
CREATE TABLE IF NOT EXISTS device_vlans (
    device TEXT NOT NULL,      -- device carrying the VLAN (Q-BRIDGE evidence)
    vid INTEGER NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (device, vid)
);
-- `source` is the address manager that documents the address (#643)
CREATE TABLE IF NOT EXISTS ipam_addresses (
    ip TEXT PRIMARY KEY,       -- full IPAM address book, incl. MAC-less
    hostname TEXT,             -- rows (endpoints only keeps MAC-keyed ones);
    mac TEXT,                  -- basis for the drift report
    subnet_cidr TEXT,
    description TEXT,
    state TEXT,                -- IPAM tag: offline | used | reserved | dhcp
    last_seen REAL,
    -- the IPAM's own object ids, for deep links back into its UI; null
    -- where the IPAM doesn't provide them (link simply absent)
    ipam_id INTEGER,
    ipam_subnet_id INTEGER,
    ipam_section_id INTEGER,
    source TEXT
);
CREATE TABLE IF NOT EXISTS port_vlans (
    device TEXT NOT NULL,      -- per-port membership parsed from backed-up
    interface TEXT NOT NULL,   -- configs (oxidized collector); tagged=0 means
    vid INTEGER NOT NULL,      -- access/untagged on this port
    tagged INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL,
    PRIMARY KEY (device, interface, vid)
);
-- when the config that a device's port_vlans and port_roles rows came
-- from was backed up (#297), per source and per node of that source (the
-- oxidized collector: Oxidized's last successful run of each node). A
-- device's VLANs are as old as its oldest node's; backed_up_at NULL is a
-- node whose rows patchbay keeps without knowing their time, never the
-- time patchbay read them.
CREATE TABLE IF NOT EXISTS config_backups (
    device TEXT NOT NULL,
    source TEXT NOT NULL,
    node TEXT NOT NULL,
    backed_up_at REAL,
    PRIMARY KEY (device, source, node)
);
-- config history that a collector stores: a firewall's, pulled over its API
-- (#23), and a plugin's (#643). `source` is that collector, and a device can
-- have a history from each. `text` is
-- REDACTED before it gets here — secret-bearing elements are replaced with
-- keyed content stamps, so a change stays diffable but no key/password is
-- ever stored. sha covers the noise-stripped text: a save that changed
-- nothing real is no rev.
CREATE TABLE IF NOT EXISTS config_revisions (
    id INTEGER PRIMARY KEY,
    device TEXT NOT NULL,
    fetched_at REAL NOT NULL,
    sha TEXT NOT NULL,
    message TEXT,
    author TEXT,
    text TEXT NOT NULL,
    source TEXT
);
-- special-purpose ports parsed from configs: 'monitor-dst' (SPAN/mirror
-- destination) and 'monitor-src'. A mirror destination carries copied
-- traffic, so neither its MAC table nor its neighbor protocols describe
-- what it's cabled to. 'routed' and 'no-vlan' (a trunk that allows none)
-- are ports that carry no VLAN: a port without port_vlans rows is
-- otherwise one whose VLANs aren't known. 'lag-member', 'stacking', and
-- 'vlans-hidden' (it can learn VLANs its config doesn't show) keep a port
-- from being offered as a spare (#295).
CREATE TABLE IF NOT EXISTS port_roles (
    device TEXT NOT NULL,
    interface TEXT NOT NULL,
    role TEXT NOT NULL,
    detail TEXT,
    source TEXT NOT NULL,
    PRIMARY KEY (device, interface, role)
);
-- VM/vmkernel NIC MAC as the hypervisor reports it; vid is its port
-- group's VLAN (4095 = the guest tags its own frames). Resolved to a
-- (device, interface) by the normalizer.
CREATE TABLE IF NOT EXISTS vnic_vlans (
    mac TEXT PRIMARY KEY,
    vid INTEGER NOT NULL,
    portgroup TEXT,
    source TEXT NOT NULL
);
-- when each device last booted, per reporting source (#468): by the
-- source's own id, so the previous poll's figure is always the same
-- source's, and the normalizer's merging never moves it. `uptime_s` is
-- what the source reported, as of `as_of` (when the source read it, which
-- a frozen figure doesn't move); `booted_at` its boot time, epoch seconds;
-- `seen_at` when patchbay last polled it. Derived data only: init drops and
-- recreates a table of another shape. Read through boot_info.
CREATE TABLE IF NOT EXISTS device_boot (
    device TEXT NOT NULL,
    source TEXT NOT NULL,
    ref TEXT NOT NULL,         -- the source's own id for the device, so two
    uptime_s INTEGER,          -- devices with one name keep their own rows
    as_of REAL NOT NULL,
    booted_at REAL NOT NULL,
    seen_at REAL NOT NULL,
    PRIMARY KEY (source, ref)
);
CREATE TABLE IF NOT EXISTS rate_history (
    device TEXT NOT NULL,      -- one sample per port per poll; feeds the
    interface TEXT NOT NULL,   -- topology load view's peak metric
    ts REAL NOT NULL,
    in_bps INTEGER,
    out_bps INTEGER,
    -- error and discard counters, per second, for the port-canary rule
    -- (ADR-0003 Decision 5); NULL when the source does not report them
    in_errors REAL,
    out_errors REAL,
    in_discards REAL,
    out_discards REAL
);
-- one port's samples in time order, covering the bit rates so a port's
-- 24 h peak (port_peaks) reads only the index (#208). It replaces
-- idx_rate_hist, which had no rate columns; init drops that one.
CREATE INDEX IF NOT EXISTS idx_rate_port ON rate_history
    (device, interface, ts, in_bps, out_bps);
-- the newest samples across every port (the port canary's last 15 minutes,
-- retention) without reading the whole week through idx_rate_port
CREATE INDEX IF NOT EXISTS idx_rate_hist_ts ON rate_history (ts);
CREATE TABLE IF NOT EXISTS gateways (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    address TEXT,
    status TEXT,
    loss TEXT,
    delay TEXT,
    source TEXT NOT NULL,
    last_seen REAL
);
CREATE TABLE IF NOT EXISTS routes (
    device TEXT NOT NULL,      -- router that holds this route
    destination TEXT NOT NULL, -- CIDR ('default' normalized to 0.0.0.0/0, ::/0)
    gateway TEXT,
    interface TEXT,
    proto TEXT,                -- ipv4 | ipv6
    flags TEXT,                -- BSD route flags; B/R mean discard, not reach
    source TEXT NOT NULL,
    last_seen REAL,
    PRIMARY KEY (device, destination, proto)
);
CREATE TABLE IF NOT EXISTS tunnels (
    id INTEGER PRIMARY KEY,    -- firewall VPN tunnels (#42): first-class
    device TEXT NOT NULL,      -- objects, NOT interfaces — tunnel virtual
    type TEXT NOT NULL,        -- interfaces stay out of the port model.
    name TEXT NOT NULL,        -- type: wireguard | openvpn | ipsec | vpn.
    peer TEXT,                 -- remote endpoint (host:port). NO key
    interface TEXT,            -- material, ever — not even public keys.
    status TEXT,               -- up | down | idle (wireguard: stale
    last_handshake REAL,       -- handshake) | raw source phrases
    detail TEXT,               -- short human detail (allowed IPs, SA info)
    allowed_ips TEXT,          -- WireGuard peer allowed-ips, comma-separated
                               -- CIDRs: which peer a shared wg0 route reaches
    source TEXT NOT NULL,
    last_seen REAL,
    UNIQUE (device, type, name)
);
-- internal persisted state (e.g. the generated session-signing secret
-- when none is configured)
CREATE TABLE IF NOT EXISTS app_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- things for the operator to review on Ops: upgrade notes, the upgrade report (#326)
CREATE TABLE IF NOT EXISTS review_items (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    release TEXT,
    applies TEXT,
    choice TEXT,
    options TEXT,
    chosen TEXT,
    created REAL NOT NULL,
    dismissed REAL
);
CREATE TABLE IF NOT EXISTS raw_payloads (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    fetched_at REAL NOT NULL,
    payload TEXT NOT NULL
);
-- each listing's newest payload, which prune_raw_payloads keeps and the
-- LibreNMS graph lookup reads (#208); it replaces idx_raw_source_time
CREATE INDEX IF NOT EXISTS idx_raw_endpoint_time ON raw_payloads
    (source, endpoint, fetched_at);
-- Alerting (ADR-0003). Configuration is database rows edited on /alerts,
-- never env: alert_rules is seeded from alerting.RULES on first run, and
-- alert_transports / alert_silences exist now so later parts add no
-- migration.
CREATE TABLE IF NOT EXISTS alert_rules (
    name TEXT PRIMARY KEY,     -- catalog rule id (alerting.RULES)
    enabled INTEGER NOT NULL DEFAULT 1,
    severity TEXT,             -- override; NULL = what the rule says per item
    params TEXT NOT NULL DEFAULT '{}',  -- JSON: `for`, `remind`, rule knobs
    -- route: NULL = the site's default route; 'none' = the attention list
    -- only, never dispatched
    route TEXT,
    enabled_at REAL            -- when last switched on; NULL = always on.
);                             -- An event older than this is not replayed.
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL,         -- the attention item's key
    rule TEXT NOT NULL,
    category TEXT NOT NULL,
    severity TEXT NOT NULL,
    state TEXT NOT NULL,       -- pending | active | silenced | cleared
    polls INTEGER NOT NULL DEFAULT 1,  -- consecutive polls held, for `for`
    raised_at REAL NOT NULL,
    active_at REAL,
    cleared_at REAL,
    last_notified_at REAL,
    text TEXT,
    href TEXT,
    -- sample_ts: the sample the last counted poll judged, for rules whose
    -- items carry one (port canary)
    sample_ts REAL,
    -- about: JSON {devices, ports}, what the item is about, so the rail
    -- badge can match silences
    about TEXT,
    receivers TEXT             -- JSON transport ids its notes went to; the
);                             -- clear goes to exactly these. NULL = no record
-- one open alert per key; a cleared one is history, and the same condition
-- returning raises a new row
CREATE UNIQUE INDEX IF NOT EXISTS idx_alerts_open ON alerts (key)
    WHERE state != 'cleared';
-- the rail badge's read of recent one-shot events (alerting.open_count)
CREATE INDEX IF NOT EXISTS idx_alerts_raised ON alerts (raised_at);
CREATE TABLE IF NOT EXISTS alert_events (
    id INTEGER PRIMARY KEY,    -- history: raised | active | cleared, and
    alert_id INTEGER,          -- later notified | silenced | delivery_failed.
    ts REAL NOT NULL,          -- key/text/severity are copied, not joined,
    event TEXT NOT NULL,       -- so pruning alerts never orphans a line
    key TEXT NOT NULL,
    rule TEXT NOT NULL,
    category TEXT NOT NULL,
    severity TEXT NOT NULL,
    text TEXT,
    href TEXT,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_alert_events_ts ON alert_events (ts);
CREATE TABLE IF NOT EXISTS alert_transports (
    id INTEGER PRIMARY KEY,    -- transports.py (#61). url is a credential:
    name TEXT NOT NULL UNIQUE, -- encrypted (vault.py), never shown or logged.
    kind TEXT NOT NULL,        -- kind = webhook preset.
    url TEXT NOT NULL,
    extra TEXT NOT NULL DEFAULT '{}',   -- JSON, preset-specific fields
    enabled INTEGER NOT NULL DEFAULT 1,
    last_result TEXT,
    last_sent_at REAL,
    last_error TEXT,
    failures INTEGER NOT NULL DEFAULT 0  -- consecutive, for the 3-strike item
);
CREATE TABLE IF NOT EXISTS alert_silences (
    id INTEGER PRIMARY KEY,    -- silences.py (#62)
    kind TEXT NOT NULL,        -- key | device | port | category
    scope TEXT NOT NULL,       -- the exact key, device, dev:port, category
    until REAL,                -- NULL = permanent
    reason TEXT,
    created_by TEXT,
    created_at REAL NOT NULL
);
-- The settings the database owns (ADR-0005, settings_store.py): one row per
-- alias, cable, and so on, or one for a setting with a single value. Only
-- settings_store writes these two tables.
CREATE TABLE IF NOT EXISTS settings (
    setting TEXT NOT NULL,     -- its name in the settings file: cables, ...
    position INTEGER NOT NULL, -- the entry's place in its list
    -- entry: JSON, the entry's fields or the value
    entry TEXT NOT NULL,
    note TEXT,
    PRIMARY KEY (setting, position)
);
CREATE TABLE IF NOT EXISTS settings_history (
    id INTEGER PRIMARY KEY,    -- newest HISTORY_KEEP rows
    ts REAL NOT NULL,
    who TEXT NOT NULL,         -- OIDC identity, operator, command line, upgrade
    setting TEXT NOT NULL,     -- '*' = everything the first start imported
    -- old, new: JSON; NULL = wasn't set, and removed
    old TEXT,
    new TEXT
);
-- Each data source's credential, encrypted (vault.py). Its address and the
-- rest are an entry in settings. Only settings_store writes this table. The
-- revision is random and new with each credential, so the page can tell that
-- one changed without anything derived from it.
CREATE TABLE IF NOT EXISTS source_credentials (
    source TEXT PRIMARY KEY,
    sealed TEXT NOT NULL,
    revision TEXT NOT NULL
);
-- Each config backup login's password, encrypted for the devices it goes to
-- (#356). Its name and user are an entry in settings. Only settings_store
-- writes this table; the revision works as in source_credentials.
CREATE TABLE IF NOT EXISTS login_secrets (
    name TEXT PRIMARY KEY,
    sealed TEXT NOT NULL,
    revision TEXT NOT NULL
);

-- Neighbors that an operator dismissed from the suggestions on Settings >
-- Devices (#355, neighbors.py), by the neighbor's identity key: its name
-- without a domain, its address, or its MAC. They are plain state, kept in
-- the database file, so a backup holds them and a restart keeps them.
CREATE TABLE IF NOT EXISTS neighbor_dismissals (
    key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    dismissed_at REAL NOT NULL,
    dismissed_by TEXT
);

-- Each SNMP credential's secret parts, encrypted the same way (#354). Its
-- name, version, and the rest are an entry in settings (snmp_credentials).
-- Only settings_store writes this table.
CREATE TABLE IF NOT EXISTS snmp_secrets (
    name TEXT PRIMARY KEY,
    sealed TEXT NOT NULL,
    revision TEXT NOT NULL
);

-- The SSH host keys that patchbay saw the config backup engine record
-- (#460, host_keys.py), by fingerprint only, for each device and address:
-- a key that isn't one of them warns. state: trusted (seen, and expected),
-- expected (a forget request named it as the key to record next), or
-- forgotten. Only host_keys.record (the poll) and host_keys.forget write it.
CREATE TABLE IF NOT EXISTS host_key_history (
    name TEXT NOT NULL,
    address TEXT NOT NULL,     -- as Oxidized connects to it
    fingerprint TEXT NOT NULL, -- SHA256:..., as ssh-keygen -l writes it
    state TEXT NOT NULL,
    since REAL NOT NULL,
    PRIMARY KEY (name, address, fingerprint)
);
"""


# What a page or a tool says when a poll's write lock outlasted the busy
# timeout: a retry, not a crash (#109)
BUSY_TEXT = "the database is busy (a poll is writing) — try again"


def is_busy(exc: sqlite3.OperationalError) -> bool:
    return "locked" in str(exc) or "busy" in str(exc)


# What patchbay says when its database is gone (#716). No path: is_busy looks
# for words in an error's text
MISSING_TEXT = ("patchbay's database is missing, or isn't the one that patchbay started with. "
                "Put it back, or restart patchbay: a start with no database makes a new one")


class Missing(sqlite3.OperationalError):
    """There is no database at `path`, and only a start makes one."""

    def __init__(self, path: str):
        super().__init__(MISSING_TEXT)
        self.path = path


# Only a start creates the database (#716): premigrate.prepare, under its lock.
# cli._prepare_database turns this on once that is done, and from then on this
# process opens only a database that exists.
_started = False


def set_started(on: bool) -> None:
    global _started
    _started = on


def started() -> bool:
    return _started


def missing(path: str) -> bool:
    """Whether there is no database at `path`: no file, or an empty one."""
    try:
        return not os.path.isfile(path) or os.path.getsize(path) == 0
    except OSError:
        return True


def _wait(timeout: float | None) -> dict[str, float]:
    return {} if timeout is None else {"timeout": timeout}


def open_existing(path: str, timeout: float | None = None) -> sqlite3.Connection:
    """A plain connection that never creates the file. Raises Missing.
    Without `timeout`, it waits for a lock as long as sqlite3 does by itself."""
    if missing(path):
        raise Missing(path)
    try:
        return sqlite3.connect(readonly.uri(path, "rw"), uri=True, **_wait(timeout))
    except sqlite3.OperationalError:
        if missing(path):       # it went in between
            raise Missing(path) from None
        raise


def open_plain(path: str, timeout: float | None = None) -> sqlite3.Connection:
    """`open_existing`, once this process has started. Before that, or in one
    that starts nothing (`patchbay demo`), a missing database is created."""
    return open_existing(path, timeout) if _started else sqlite3.connect(path, **_wait(timeout))


@contextmanager
def connect(path: str) -> Iterator[sqlite3.Connection]:
    conn = open_plain(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # a restored backup is the live database: its views and triggers mustn't
    # call functions with side effects
    conn.execute("PRAGMA trusted_schema = OFF")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def backup(src_path: str, dest_path: str, *, force: bool = False) -> int:
    """Copy the live database to dest_path with SQLite's backup API (#112).

    Consistent while the poller writes: `Connection.backup()` with the
    default `pages=-1` copies everything in one step under one read lock, so
    the copy is a single point-in-time snapshot and can't livelock against
    a writer that commits constantly (the writer waits briefly instead).
    Don't switch to a stepped copy (`pages=N`): SQLite restarts a stepped
    backup whenever another connection commits mid-copy. The file holds webhook tokens, the redaction key,
    and config history, so it is created mode 0600 before SQLite writes a
    byte, and it lands under its final name only once it passes an
    integrity check. Returns the size in bytes; raises FileExistsError
    (no force), FileNotFoundError (no source), or sqlite3.Error.
    """
    if not os.path.isfile(src_path):  # connect() would quietly create one
        raise FileNotFoundError(f"no database at {src_path}")
    if os.path.exists(dest_path) and not force:
        raise FileExistsError(dest_path)
    # `backup /data/backups/x.db` works on the first run; a directory made
    # here is private, like the file
    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), mode=0o700, exist_ok=True)
    tmp = f"{dest_path}.partial"
    # O_EXCL: never write through a stale or planted file at the temp name
    try:
        os.close(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        os.remove(tmp)  # a crashed earlier run; our own leftover
        os.close(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    try:
        src = readonly.connect(src_path, 30)
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
            verdict = dst.execute("PRAGMA quick_check").fetchone()[0]
            if verdict != "ok":
                # one row can hold a hundred problems, under a "*** in database" line
                first = next((x for x in verdict.splitlines() if x and x[0] != "*"), verdict)
                raise sqlite3.DatabaseError(f"backup failed its integrity check: {first}")
        finally:
            dst.close()
            src.close()
        os.replace(tmp, dest_path)
    except BaseException:
        for leftover in (tmp, f"{tmp}-journal"):
            if os.path.exists(leftover):
                os.remove(leftover)
        raise
    return os.path.getsize(dest_path)


# rate_history's per-second error and discard counters (#64), in the order
# the port-canary rule reports them
RATE_COUNTERS = ("in_errors", "out_errors", "in_discards", "out_discards")

# A bit rate this far above the port's speed is a bad poll, not traffic
# (#302): a switch that answers one poll with half its counters reports
# 11.4G on a 10G port. A little over is kept, since a rate's interval is the
# poller's clock and a saturated port can read a few percent over its
# speed; the load views show such a sample as 100%.
RATE_SLACK = 1.1
# the fewest bits one Ethernet frame takes on the wire: 64 bytes, its 8-byte
# preamble, and the 12-byte gap. A port can't receive, or send, more frames
# a second than its speed over this, so it can't count more errors either.
MIN_FRAME_BITS = 84 * 8


def plausible_rates(speed_bps: Any, in_bps: int | None, out_bps: int | None,
                    in_errors: float | None = None, out_errors: float | None = None,
                    in_discards: float | None = None,
                    out_discards: float | None = None) -> tuple:
    """The six rate_history figures, with None for each one the port can't
    have carried at `speed_bps`, its physical speed this poll (#302): a bit
    rate above RATE_SLACK times the speed, or an error or inbound discard
    rate above as many frames a second. Outbound discards are frames other
    ports offered this one, which can exceed its own line rate, so they
    stay. A speed that isn't a link's rate (none, 0, or junk such as
    4294967295) bounds nothing."""
    vals = (in_bps, out_bps, in_errors, out_errors, in_discards, out_discards)
    line = link_rate(speed_bps)
    if not line:
        return vals
    bits, frames = line * RATE_SLACK, line * RATE_SLACK / MIN_FRAME_BITS
    limits = (bits, bits, frames, frames, frames, None)
    return tuple(None if v is not None and cap is not None and v > cap else v
                 for v, cap in zip(vals, limits))


def record_rates(conn: sqlite3.Connection, device: str, iface: str, *,
                 in_bps: int | None = None, out_bps: int | None = None,
                 in_errors: float | None = None, out_errors: float | None = None,
                 in_discards: float | None = None, out_discards: float | None = None,
                 speed_bps: int | None = None, ts: float | None = None) -> bool:
    """Append one rate_history sample for a port: the load view's peak and
    the port canaries read it (docs/collectors.md). Rates are per second,
    bits for `*_bps`; pass None for a figure the source did not report, and
    for all of them when the port is not live, so a stale reading is never
    written as current. `speed_bps` is the port's physical speed this poll,
    never a provisioned rate: a figure the port can't have carried at that
    speed is stored as None (plausible_rates). Returns False, writing
    nothing, when every figure is None. `ts` defaults to now. A figure that
    isn't a number raises TypeError. Never
    commits: the caller owns the transaction, like every collector write."""
    lenient, by = _lenient(None), now() + 86400
    in_bps, out_bps, in_errors, out_errors, in_discards, out_discards, speed_bps, ts = (
        _number(f"record_rates: {what}", v, lenient, time=what == "ts",
                by=by if what == "ts" else None) for what, v in (
            ("in_bps", in_bps), ("out_bps", out_bps), ("in_errors", in_errors),
            ("out_errors", out_errors), ("in_discards", in_discards),
            ("out_discards", out_discards), ("speed_bps", speed_bps), ("ts", ts)))
    vals = plausible_rates(speed_bps, in_bps, out_bps, in_errors, out_errors,
                           in_discards, out_discards)
    if all(v is None for v in vals):
        return False
    conn.execute(
        "INSERT INTO rate_history (device, interface, ts, in_bps, out_bps, "
        "in_errors, out_errors, in_discards, out_discards) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (device, iface, now() if ts is None else ts, *vals))
    return True


def port_peaks(conn: sqlite3.Connection, since: float) -> dict[tuple[str, str], int]:
    """Each port's peak bit rate in rate_history after `since`, the busier
    direction of its busiest sample: (device, interface) -> bit/s. Only
    ports with a known speed (the load views' denominator), and only those
    with a sample that has a bit rate: one with counters only is no 0 peak.
    A bit rate above RATE_SLACK times the port's speed is a bad poll stored
    before record_rates dropped them, and counts for nothing (#302); a
    stored speed that is no link's rate (link_rate: 4294967295 from a bad
    poll, say) bounds nothing.
    It seeks each port's run of idx_rate_port, which covers the rates, so
    it reads the window asked for, not the whole retained week (#208)."""
    return {(r[0], r[1]): r[2] for r in conn.execute(
        "SELECT d.name, i.name, ("
        "  SELECT MAX(MAX(CASE WHEN r.in_bps <= lim THEN r.in_bps ELSE 0 END, "
        "                 CASE WHEN r.out_bps <= lim THEN r.out_bps ELSE 0 END)) "
        "  FROM rate_history r WHERE r.device = d.name AND r.interface = i.name "
        "  AND r.ts > ?2 AND (r.in_bps <= lim OR r.out_bps <= lim)) "
        "FROM (SELECT i.*, CASE WHEN i.speed_bps % ?3 = 0 AND i.speed_bps <= ?4 "
        "                       THEN ?1 * i.speed_bps ELSE 9e18 END AS lim "
        "      FROM interfaces i WHERE i.speed_bps > 0) i "
        "JOIN devices d ON d.id = i.device_id",
        (RATE_SLACK, since, 1_000_000, 800_000_000_000)) if r[2] is not None}


# --- boot times and reboots (#468) -------------------------------------------
# sysUpTime counts hundredths of a second in 32 bits: it wraps to zero after
# this many seconds without the device having restarted
UPTIME_WRAP_S = 2 ** 32 // 100
# a wrap is told from a restart by the uptime before it being within this of
# the ceiling and the one after it being this small
WRAP_MARGIN_S = 7200
# A source that reports uptime gives a boot time of "as of minus uptime", which
# moves by up to its own polling interval from one poll to the next: a boot
# time within this of the stored one is the same boot, and keeps the stored one
BOOT_STICKY_S = 900
# a source's own "as of" time (LibreNMS's last_polled) stands only when it is
# no later than patchbay's poll and at most this much before it; past that, a
# clock that runs behind would shift the boot time, so the poll time stands
AS_OF_WINDOW_S = 1800
# a source that reports the boot time itself: it moved forward by more than
# this when the device restarted
BOOT_MOVE_S = 600
# one restart seen by two sources is one event
REBOOT_DEDUPE_S = 1800
DEVICE_BOOT_COLUMNS = frozenset(
    {"device", "source", "ref", "uptime_s", "as_of", "booted_at", "seen_at"})


def polled_time(raw: Any, local: bool = False) -> float | None:
    """When LibreNMS last polled a device, epoch seconds, from its
    `last_polled`: ISO 8601 such as 2026-12-14T21:57:12.000000Z (UTC, with or
    without fractional seconds, Z, or an offset), or the older
    'YYYY-MM-DD HH:MM:SS'. A time with no zone is read as this host's local
    time when `local` is true, and is None otherwise. None for anything else."""
    from datetime import datetime
    raw = raw.strip() if isinstance(raw, str) else ""
    if len(raw) < 19:                  # a date and a time to the second
        return None
    try:
        at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if at.tzinfo is None and not local:
            return None
        return at.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def positive_seconds(raw: Any) -> int | None:
    """A reported uptime as whole seconds; None when it is missing, not a
    number, or not above zero (a down device reports 0)."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    return int(v) if math.isfinite(v) and v >= 1 else None


def record_boot(conn: sqlite3.Connection, device: str, source: str, *,
                ref: Any = None, uptime_s: Any = None,
                booted_at: float | None = None, as_of: float | None = None,
                ts: float | None = None) -> float | None:
    """Store one device's boot time as `source` reports it, and record a
    `rebooted` event in the alert history when it restarted since the
    source's last report (an event, not an alert: nothing opens or notifies).
    `ref` is the source's own id for the device (a LibreNMS device_id, a
    vCenter host's moid): two devices that share a name keep separate rows,
    and so never read as each other's reboot. It defaults to the name.
    Pass the uptime (seconds, as LibreNMS reports it) or the boot time
    itself (epoch seconds, as vCenter reports it). `as_of` is when the
    source read the uptime (LibreNMS's last_polled), `ts` when patchbay
    asked; `as_of` stands only within AS_OF_WINDOW_S before `ts`, else `ts`
    does. The boot time is as_of minus the uptime.

    A restart is an uptime that fell to a boot time after the previous
    reading's as_of (less BOOT_STICKY_S), unless it is a 32-bit counter
    wrapping; or a boot time that moved forward. Both times of that test
    are the same clock's. An uptime that fell to a boot time before the
    previous reading is a dip (LibreNMS reports the most of three clocks,
    and a poll can read a lower one): no event and the stored boot time
    stays, but the reading is kept, so the next poll compares with it and
    a restart misjudged as a dip corrects its boot time then. The same
    uptime as last time is the same reading (the source hasn't polled
    since) and changes nothing but `seen_at`. The first report of a device,
    and one with no usable figure, record no event; a missing figure leaves
    the stored one alone. Returns the boot time to use (epoch seconds),
    None without a figure. What a plugin passes that isn't a number raises
    TypeError. Never commits: the caller owns the transaction."""
    _own(source)
    if not _lenient(source):
        by = now() + 86400
        uptime_s, booted_at, as_of, ts = (
            _number(f"record_boot: {what}", v, time=True,
                    by=None if what == "uptime_s" else by) for what, v in (
                ("uptime_s", uptime_s), ("booted_at", booted_at), ("as_of", as_of), ("ts", ts)))
    ts = now() if ts is None else ts
    ref = str(device if ref is None else ref)
    prev = conn.execute(
        "SELECT uptime_s, as_of, booted_at FROM device_boot "
        "WHERE source = ? AND ref = ?", (source, ref)).fetchone()
    up = positive_seconds(uptime_s)
    if up is not None and up > TIME_MAX:
        up = None
    if booted_at is not None and (isinstance(booted_at, bool)
                                  or not isinstance(booted_at, (int, float))
                                  or not math.isfinite(booted_at)
                                  or booted_at <= 0 or booted_at > ts + 300):
        booted_at = None
    if (isinstance(as_of, bool) or not isinstance(as_of, (int, float))
            or not math.isfinite(as_of) or as_of > ts or as_of < ts - AS_OF_WINDOW_S):
        as_of = ts
    if booted_at is not None:
        boot, as_of = float(booted_at), ts
        up = max(1, int(ts - boot))
        rebooted = prev is not None and boot > prev["booted_at"] + BOOT_MOVE_S
    elif up is not None:
        boot = as_of - up
        rebooted = False
        if prev is not None and prev["uptime_s"] is not None:
            if up == prev["uptime_s"]:
                # the same reading: the source hasn't polled the device since,
                # so its as_of stays that of the reading
                conn.execute("UPDATE device_boot SET device = ?, seen_at = ? "
                             "WHERE source = ? AND ref = ?",
                             (device, ts, source, ref))
                return prev["booted_at"]
            wrapped = (prev["uptime_s"] > UPTIME_WRAP_S - WRAP_MARGIN_S
                       and up < WRAP_MARGIN_S)
            fell = up < prev["uptime_s"] and not wrapped
            rebooted = fell and boot > prev["as_of"] - BOOT_STICKY_S
            if fell and not rebooted:
                # a dip: the boot time stays; the reading is the one the next
                # poll compares with
                conn.execute("UPDATE device_boot SET device = ?, uptime_s = ?, "
                             "as_of = ?, seen_at = ? WHERE source = ? AND ref = ?",
                             (device, up, as_of, ts, source, ref))
                return prev["booted_at"]
            if not rebooted and abs(boot - prev["booted_at"]) < BOOT_STICKY_S:
                boot = prev["booted_at"]
    else:
        return None
    conn.execute(
        "INSERT INTO device_boot (device, source, ref, uptime_s, as_of, booted_at, "
        "seen_at) VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(source, ref) DO UPDATE SET "
        "device = excluded.device, uptime_s = excluded.uptime_s, "
        "as_of = excluded.as_of, booted_at = excluded.booted_at, "
        "seen_at = excluded.seen_at",
        (device, source, ref, up, as_of, boot, ts))
    if rebooted:
        _log_reboot(conn, device, boot, ts)
    return boot


def _log_reboot(conn: sqlite3.Connection, device: str, boot: float, ts: float) -> None:
    row = conn.execute("SELECT canonical FROM aliases WHERE lower(alias) = ?",
                       (device.lower(),)).fetchone()
    name = row[0] if row else device
    key = f"rebooted:{name}"
    if conn.execute("SELECT 1 FROM alert_events WHERE key = ? AND event = 'rebooted' "
                    "AND ts >= ?", (key, ts - REBOOT_DEDUPE_S)).fetchone():
        return
    conn.execute(
        "INSERT INTO alert_events (alert_id, ts, event, key, rule, category, "
        "severity, text, href, detail) VALUES (NULL, ?, 'rebooted', ?, 'rebooted', "
        "'device', 'info', ?, ?, ?)",
        (ts, key, f"{name} rebooted", f"/device/{quote(name, safe='')}",
         "booted at " + time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(boot))))


def boot_info(conn: sqlite3.Connection, name: str) -> dict | None:
    """The freshest boot time any source reported for the device `name`
    (under that name or an alias of it): {"booted_at", "source"}, or None
    when none did, or the database predates the table. The caller says
    whether the device is live: a down device's figure is its last."""
    try:
        r = conn.execute(
            "SELECT booted_at, source FROM device_boot WHERE device = ? "
            "OR device IN (SELECT alias FROM aliases WHERE canonical = ?) "
            "ORDER BY seen_at DESC LIMIT 1", (name, name)).fetchone()
    except sqlite3.OperationalError:
        return None
    return None if r is None else {"booted_at": r["booted_at"], "source": r["source"]}


# a sample's rate covers the time since the sample before it, and no more than
# this: a gap longer than that is a time nothing polled, not a time at the rate
COUNTER_GAP_S = 1800
COUNTER_WINDOWS = {"total_24h": 86400, "total_7d": 7 * 86400}


def port_counters(conn: sqlite3.Connection, device: str, iface: str, *,
                  at: float | None = None) -> dict[str, dict]:
    """One port's error and discard counters from rate_history (#468), for
    each of RATE_COUNTERS the source reported in the last 7 days (the
    retention): {counter: {"rate", "total_24h", "total_7d"}}. A counter the
    source never reported there is not in the answer, and a missing sample
    adds nothing to a total. `rate` is the newest reported per-second
    figure, None when it is older than COUNTER_GAP_S. A total estimates the
    frames in the window: each sample's rate times the time since the sample
    before it (at most COUNTER_GAP_S, and from the window's start for the
    first), so a window with one sample and no earlier one totals 0. A total
    is None when no sample in its window reported the counter."""
    at = now() if at is None else at
    since = at - max(COUNTER_WINDOWS.values())
    cols = ", ".join(RATE_COUNTERS)
    rows = conn.execute(
        f"SELECT ts, {cols} FROM rate_history WHERE device = ? AND interface = ? "
        "AND ts <= ? ORDER BY ts DESC LIMIT 1", (device, iface, since)).fetchall()
    rows += conn.execute(
        f"SELECT ts, {cols} FROM rate_history WHERE device = ? AND interface = ? "
        "AND ts > ? AND ts <= ? ORDER BY ts", (device, iface, since, at)).fetchall()
    out: dict[str, dict] = {}
    for col in RATE_COUNTERS:
        seen = [r for r in rows if r[col] is not None and r["ts"] > since]
        if not seen:
            continue
        entry: dict = {"rate": seen[-1][col] if at - seen[-1]["ts"] <= COUNTER_GAP_S
                       else None}
        for key, span in COUNTER_WINDOWS.items():
            start = at - span
            total, any_in = 0.0, False
            for i, r in enumerate(rows):
                if r[col] is None or r["ts"] <= start:
                    continue
                any_in = True
                if i == 0:    # nothing before it says how long it covers
                    continue
                prev = rows[i - 1]
                total += r[col] * max(0.0, min(r["ts"] - max(prev["ts"], start),
                                               COUNTER_GAP_S))
            entry[key] = total if any_in else None
        out[col] = entry
    return out


# The columns that a database from release.FLOOR on can lack, by table: a
# migration in `init` adds each. A new column in SCHEMA goes here with its
# migration, or the databases of every earlier release are refused.
ADDED_SINCE_FLOOR = frozenset({
    ("devices", "role_guess"), ("ipam_addresses", "source"), ("config_revisions", "source")})


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}


@functools.lru_cache(maxsize=1)
def _schema_columns() -> dict[str, set[str]]:
    """Each table of SCHEMA with its columns."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(SCHEMA)
        return {t: _columns(conn, t) for (t,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    finally:
        conn.close()


def missing_columns(conn: sqlite3.Connection,
                    besides: Iterable[tuple[str, str]] = ()) -> dict[str, list[str]]:
    """The columns of SCHEMA that this database's tables lack, by table, but
    not those in `besides`. A table that isn't there lacks none: SCHEMA makes
    it whole. Only reads."""
    out = {}
    for table, columns in _schema_columns().items():
        have = _columns(conn, table)
        lacks = sorted(c for c in columns - have if (table, c) not in besides)
        if have and lacks:
            out[table] = lacks
    return out


def _refuse_incomplete(lacks: dict[str, list[str]], came_from: str | None) -> None:
    if not lacks:
        return
    v = release.parse(came_from or "")
    was = f"records release {'.'.join(map(str, v))}" if v else "records no release"
    names = ", ".join(f"{t}.{c}" for t, columns in lacks.items() for c in columns)
    raise release.Incomplete(
        f"the database {was}, but it lacks columns that patchbay {release.__version__} needs and "
        f"no upgrade adds: {names}. It's damaged, or something else changed it. Restore a backup "
        f"from before that with `patchbay restore`")


def _drop_unfinished(conn: sqlite3.Connection) -> None:
    """A first start of an earlier release that was cut off left tables without
    the columns that its migrations added next (SCHEMA lacked some until
    0.51.0). Drop those, so that SCHEMA makes them again. The database counts as
    new, so they are empty; one that isn't is never dropped."""
    if not missing_columns(conn, ADDED_SINCE_FLOOR):
        return
    if conn.in_transaction:   # as executescript would: never nest
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        lacks = missing_columns(conn, ADDED_SINCE_FLOOR)    # a peer may have finished it
        _refuse_incomplete({t: c for t, c in lacks.items() if conn.execute(
            f'SELECT 1 FROM "{t}" LIMIT 1').fetchone()}, None)
        for table in lacks:
            conn.execute(f'DROP TABLE "{table}"')
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def init(conn: sqlite3.Connection) -> None:
    # what this start came from, before the migrations and the record change it
    # (#326): None for a new database. One from before the floor raises (#441)
    came_from = release.refuse_too_old(conn)
    # a file that lost its tables is a missing database too (#716)
    if _started and not conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
        raise Missing(conn.execute("PRAGMA database_list").fetchone()[2])
    # Only a complete database gets the record (#441). First what no migration
    # below adds, before anything is written; then, before the record, everything
    records = release.will_record(came_from)
    if came_from is None:
        _drop_unfinished(conn)
    elif records:
        _refuse_incomplete(missing_columns(conn, ADDED_SINCE_FLOOR), came_from)
    # device_boot (#468) holds only derived data and was reshaped before its
    # release: a development database's earlier shape is dropped, and the
    # schema below recreates it
    boot_cols = {r[1] for r in conn.execute("PRAGMA table_info(device_boot)")}
    if boot_cols and boot_cols != DEVICE_BOOT_COLUMNS:
        conn.execute("DROP TABLE device_boot")
    conn.executescript(SCHEMA)
    # lightweight migration: add columns that predate an existing db file
    cols = {r[1] for r in conn.execute("PRAGMA table_info(devices)")}
    if "serial" not in cols:
        conn.execute("ALTER TABLE devices ADD COLUMN serial TEXT")
    if "temperature" not in cols:  # #40: controller-reported thermals
        conn.execute("ALTER TABLE devices ADD COLUMN temperature REAL")
    for col in ("cpus", "mem_bytes"):  # #44: hypervisor mini-specs
        if col not in cols:
            conn.execute(f"ALTER TABLE devices ADD COLUMN {col} INTEGER")
    _mark_guessed_roles(conn)
    icols = {r[1] for r in conn.execute("PRAGMA table_info(interfaces)")}
    for col in ("in_bps", "out_bps"):
        if col not in icols:
            conn.execute(f"ALTER TABLE interfaces ADD COLUMN {col} INTEGER")
    acols = {r[1] for r in conn.execute("PRAGMA table_info(ipam_addresses)")}
    if "state" not in acols:
        conn.execute("ALTER TABLE ipam_addresses ADD COLUMN state TEXT")
    for col in ("ipam_id", "ipam_subnet_id", "ipam_section_id"):
        if col not in acols:
            conn.execute(f"ALTER TABLE ipam_addresses ADD COLUMN {col} INTEGER")
    if "ip" not in icols:  # firewall interfaces know their address (L3 view)
        conn.execute("ALTER TABLE interfaces ADD COLUMN ip TEXT")
    if "ip6" not in icols:  # ...and their IPv6 one (PD subnets are routed too)
        conn.execute("ALTER TABLE interfaces ADD COLUMN ip6 TEXT")
    # #298: a down port reports no speed; keep the one it last ran at, and
    # the one its interface name rates it at
    for col in ("last_speed_bps", "rated_speed_bps"):
        if col not in icols:
            conn.execute(f"ALTER TABLE interfaces ADD COLUMN {col} INTEGER")
    if "last_speed_at" not in icols:  # when patchbay saw it; null = seeded
        conn.execute("ALTER TABLE interfaces ADD COLUMN last_speed_at REAL")
    if "last_change" not in icols:  # #468: when the link last changed state
        conn.execute("ALTER TABLE interfaces ADD COLUMN last_change REAL")
    _mark_port_reporters(conn)
    hcols = {r[1] for r in conn.execute("PRAGMA table_info(rate_history)")}
    for col in RATE_COUNTERS:  # #64: port-counter canaries
        if col not in hcols:
            conn.execute(f"ALTER TABLE rate_history ADD COLUMN {col} REAL")
    alcols = {r[1] for r in conn.execute("PRAGMA table_info(alerts)")}
    if "sample_ts" not in alcols:  # #110: `for` counts distinct samples
        conn.execute("ALTER TABLE alerts ADD COLUMN sample_ts REAL")
    if "about" not in alcols:  # #153: the badge applies silences at read time
        conn.execute("ALTER TABLE alerts ADD COLUMN about TEXT")
    if "receivers" not in alcols:  # #184: a clear reaches who heard the raise
        conn.execute("ALTER TABLE alerts ADD COLUMN receivers TEXT")
    rucols = {r[1] for r in conn.execute("PRAGMA table_info(alert_rules)")}
    if "enabled_at" not in rucols:  # #110: re-enabling replays no events
        conn.execute("ALTER TABLE alert_rules ADD COLUMN enabled_at REAL")
    tcols = {r[1] for r in conn.execute("PRAGMA table_info(tunnels)")}
    if tcols and "allowed_ips" not in tcols:  # #98: route-to-peer matching
        conn.execute("ALTER TABLE tunnels ADD COLUMN allowed_ips TEXT")
    _mark_alias_kinds(conn)
    rcols = {r[1] for r in conn.execute("PRAGMA table_info(routes)")}
    if rcols and "flags" not in rcols:  # discard routes must not read as reach
        conn.execute("ALTER TABLE routes ADD COLUMN flags TEXT")
    scols = {r[1] for r in conn.execute("PRAGMA table_info(address_sightings)")}
    if "hostname" not in scols:  # #205: drift compares the DHCP-reported name
        conn.execute("ALTER TABLE address_sightings ADD COLUMN hostname TEXT")
    _mark_lent_hostnames(conn)
    fdbpk = {r[1]: r[5] for r in conn.execute("PRAGMA table_info(fdb)")}
    if fdbpk and "source" not in fdbpk:
        conn.execute("ALTER TABLE fdb ADD COLUMN source TEXT NOT NULL DEFAULT 'librenms'")
        fdbpk["source"] = 0
    if fdbpk and not fdbpk["source"]:
        # source must be part of the key (see the schema comment); SQLite
        # can't alter a primary key, so rebuild the table in place
        conn.executescript(
            "CREATE TABLE fdb_migrate (device TEXT NOT NULL, "
            "interface TEXT NOT NULL, mac TEXT NOT NULL, "
            "source TEXT NOT NULL DEFAULT 'librenms', "
            "PRIMARY KEY (device, interface, mac, source));"
            "INSERT OR IGNORE INTO fdb_migrate "
            "  SELECT device, interface, mac, source FROM fdb;"
            "DROP TABLE fdb;"
            "ALTER TABLE fdb_migrate RENAME TO fdb;")
        fdbpk = {r[1]: r[5] for r in conn.execute("PRAGMA table_info(fdb)")}
    if fdbpk and "vlan" not in fdbpk:
        # the learned VLAN joins the key (a trunk learns one MAC per VLAN);
        # existing rows carry 0 = not reported until the next poll refreshes
        conn.executescript(
            "CREATE TABLE fdb_migrate (device TEXT NOT NULL, "
            "interface TEXT NOT NULL, mac TEXT NOT NULL, "
            "source TEXT NOT NULL DEFAULT 'librenms', "
            "vlan INTEGER NOT NULL DEFAULT 0, "
            "PRIMARY KEY (device, interface, mac, source, vlan));"
            "INSERT OR IGNORE INTO fdb_migrate (device, interface, mac, source) "
            "  SELECT device, interface, mac, source FROM fdb;"
            "DROP TABLE fdb;"
            "ALTER TABLE fdb_migrate RENAME TO fdb;")
    fdbcols = {r[1] for r in conn.execute("PRAGMA table_info(fdb)")}
    if "seen_at" not in fdbcols:    # #429: the entry's age, additive
        conn.execute("ALTER TABLE fdb ADD COLUMN seen_at TEXT")
    if "aged" not in fdbcols:
        conn.execute("ALTER TABLE fdb ADD COLUMN aged INTEGER NOT NULL DEFAULT 0")
    _drop_removed_expect(conn)
    _drop_replaced_indexes(conn)
    _name_row_sources(conn, came_from)
    _repair_once(conn)
    _reredact_config_revisions(conn)
    if records:
        _refuse_incomplete(missing_columns(conn), came_from)
    upgrade_notes.on_migrated(conn, came_from)
    release.record(conn)   # last: only a database that migrated has a record (#324)


def _mark_guessed_roles(conn: sqlite3.Connection) -> None:
    """Add devices.role_guess to a database from before it (#681), and mark
    the roles that were only worked out: until then, LibreNMS gave these three
    alone. The column and the marks land in one transaction, as in
    _mark_lent_hostnames: without its mark, a worked-out role counts as stated."""
    def missing() -> bool:
        return "role_guess" not in {r[1] for r in conn.execute("PRAGMA table_info(devices)")}

    if not missing():
        return
    if conn.in_transaction:   # as executescript would: never nest
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if missing():   # another process may have finished it first
            conn.execute("ALTER TABLE devices ADD COLUMN role_guess INTEGER")
            conn.execute("UPDATE devices SET role_guess = 1 WHERE "
                         "(os IN ('ironware', 'netgear') AND role = 'switch') "
                         "OR (os = 'freebsd' AND role = 'firewall')")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


# who wrote every row of a table from before it had a source column (#643)
FIRST_WRITERS = {"ipam_addresses": "phpipam", "config_revisions": "opnsense"}


def _name_row_sources(conn: sqlite3.Connection, came_from: str | None) -> None:
    """Add the source columns of #643, and name the only collector that wrote
    these tables before. Not once: 0.49.0 ignores the column, so a database
    that went back to it and up again has rows without a source. Each release
    records itself, so a start that comes from the running one has nothing to
    look for. The columns and the names land in one transaction, as in
    _mark_lent_hostnames."""
    def missing() -> list[str]:
        return [t for t in FIRST_WRITERS if "source" not in
                {r[1] for r in conn.execute(f"PRAGMA table_info({t})")}]

    if not missing():
        if came_from == release.__version__ or not any(conn.execute(
                f"SELECT 1 FROM {t} WHERE source IS NULL LIMIT 1").fetchone()
                for t in FIRST_WRITERS):
            return
    if conn.in_transaction:   # as executescript would: never nest
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        for table in missing():
            conn.execute(f"ALTER TABLE {table} ADD COLUMN source TEXT")
        for table, writer in FIRST_WRITERS.items():
            conn.execute(f"UPDATE {table} SET source = ? WHERE source IS NULL", (writer,))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


# app_state: set once repair_numbers has run on this database
NUMBERS_REPAIRED = "numbers_repaired"


def _repair_once(conn: sqlite3.Connection) -> None:
    """repair_numbers, once for a database: the helpers let nothing in since.
    The marker lands with the repair. If another process holds the lock past the
    timeout, there is none, and the next init tries again."""
    def done() -> bool:
        return conn.execute("SELECT 1 FROM app_state WHERE key = ?",
                            (NUMBERS_REPAIRED,)).fetchone() is not None

    if done():
        return
    if conn.in_transaction:   # as executescript would: never nest
        conn.commit()
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as e:
        log.warning("repair of stored numbers deferred: %s", e)
        return
    try:
        if not done():   # a peer may have finished it first
            repair_numbers(conn)
            set_state(conn, NUMBERS_REPAIRED, "1")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


# the interfaces columns of #485, with their types, and the app_state key
# that says the backfill of who reported each row is done
REPORTER_COLUMNS = {"librenms_seen": "REAL", "others_seen": "REAL",
                    "unlisted_since": "REAL", "unlisted_at": "REAL",
                    "unlisted_polls": "INTEGER"}
REPORTERS_BACKFILLED = "interfaces_reporters_backfilled"


def _mark_port_reporters(conn: sqlite3.Connection) -> None:
    """Add who reports each port (#485) to a database from before it, in
    one transaction: every column of REPORTER_COLUMNS, the backfill, and
    its mark in app_state. A start that stops before the commit leaves
    none of them, and the next one does it all. A database that has the
    columns without the mark (one an earlier build of #485 migrated)
    gets the backfill alone: it marks only the rows that neither column
    marks, so it can run again, and runs whenever a column was missing.

    Nothing recorded who wrote a row before. Only LibreNMS writes ifindex,
    and only the firewall and vSphere collectors write an address: a row
    with an ifindex was LibreNMS's, as of its last_seen, and one without,
    or with an address, another source's too. A row both report and the
    backfill marks as LibreNMS's alone gets others_seen at the other
    source's next poll, long before the drop's day of polls is over."""
    def missing() -> list[str]:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(interfaces)")}
        return [c for c in REPORTER_COLUMNS if c not in cols]

    def marked() -> bool:
        return conn.execute("SELECT 1 FROM app_state WHERE key = ?",
                            (REPORTERS_BACKFILLED,)).fetchone() is not None

    if not missing() and marked():
        return
    if conn.in_transaction:   # as executescript would: never nest
        conn.commit()
    # as _mark_lent_hostnames: code writes the columns, so a lock timeout
    # fails init as an ALTER would
    conn.execute("BEGIN IMMEDIATE")
    try:
        added = missing()   # another process may have added them
        for col in added:
            conn.execute(f"ALTER TABLE interfaces ADD COLUMN {col} "
                         f"{REPORTER_COLUMNS[col]}")
        if added or not marked():
            conn.execute(
                "UPDATE interfaces SET "
                "librenms_seen = CASE WHEN ifindex IS NOT NULL "
                "  THEN COALESCE(last_seen, 0) END, "
                "others_seen = CASE WHEN ifindex IS NULL OR ip IS NOT NULL "
                "  OR ip6 IS NOT NULL THEN COALESCE(last_seen, 0) END "
                "WHERE librenms_seen IS NULL AND others_seen IS NULL")
            set_state(conn, REPORTERS_BACKFILLED, "1")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def endpoints_have_lent_mark(conn: sqlite3.Connection) -> bool:
    return "hostname_lent" in {
        r[1] for r in conn.execute("PRAGMA table_info(endpoints)")}


def _mark_lent_hostnames(conn: sqlite3.Connection) -> None:
    """Add endpoints.hostname_lent to a database from before it (#215).
    Names were lent unmarked, so which ones IPAM lent is lost: mark every
    name on a row IPAM documents with a name, by address or MAC. The next
    phpIPAM poll lends IPAM's current name to each, and an observer that
    reports the row's own name takes it back (upsert_endpoint clears the
    mark). The column and the marks land in one transaction under the
    write lock, so a request that runs init and never commits, or a second
    process starting at once, can't leave the column without its marks."""
    if endpoints_have_lent_mark(conn):
        return
    if conn.in_transaction:   # as executescript would: never nest
        conn.commit()
    # no deferring on a lock timeout, unlike the re-redaction: code writes
    # the column, so init fails as an ALTER above it would
    conn.execute("BEGIN IMMEDIATE")
    try:
        if endpoints_have_lent_mark(conn):
            conn.rollback()   # another process finished it first
            return
        conn.execute("ALTER TABLE endpoints ADD COLUMN "
                     "hostname_lent INTEGER NOT NULL DEFAULT 0")
        conn.execute(
            "UPDATE endpoints SET hostname_lent = 1 "
            "WHERE hostname IS NOT NULL AND EXISTS ("
            "  SELECT 1 FROM ipam_addresses a WHERE a.hostname IS NOT NULL "
            "  AND (a.ip = endpoints.ip OR a.mac = endpoints.mac))")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


# aliases.kind: who wrote the row (#562). Each writer replaces only what
# it owns: a merge (the identity rule's old name -> new name) or a seed (an
# aliases setting) replaces any row, and a serial (a chassis serial exactly
# one device reports) only a serial row. Normalize deletes a serial row
# once no single device reports its serial, and never a merge or seed row
# for that.
ALIAS_MERGE, ALIAS_SEED, ALIAS_SERIAL = "merge", "seed", "serial"
ALIAS_KINDS = (ALIAS_MERGE, ALIAS_SEED, ALIAS_SERIAL)


def _alias_columns(conn: sqlite3.Connection) -> set[str]:
    return {r[1] for r in conn.execute("PRAGMA table_info(aliases)")}


def _mark_alias_kinds(conn: sqlite3.Connection) -> None:
    """Replace aliases.seeded (#126) with aliases.kind (#562) in a database
    from before it, in one transaction: a start that stops before the
    commit leaves the table as it was, and the next one does it all.

    A seeded row becomes a seed. Nothing marked a serial row, but until
    #548 normalize wrote one for every serial any device reported and
    rewrote it on every pass, over any other row with that text: a row
    whose alias is a serial some device reports now is a serial. Every
    other row is a merge, as it was. A serial row whose serial no device
    reports any more can't be told from a merge, and stays one.

    SQLite can't drop a column from a database whose schema text predates
    #159 (see SCHEMA), so the table is rebuilt."""
    if "kind" in _alias_columns(conn):
        return
    if conn.in_transaction:   # as executescript would: never nest
        conn.commit()
    # as _mark_lent_hostnames: code writes the column, so a lock timeout
    # fails init as an ALTER would
    conn.execute("BEGIN IMMEDIATE")
    try:
        cols = _alias_columns(conn)
        if "kind" in cols:   # another process finished it first
            conn.rollback()
            return
        seeded = "seeded = 1" if "seeded" in cols else "0"
        conn.execute("CREATE TABLE aliases_migrate (alias TEXT PRIMARY KEY, "
                     "canonical TEXT NOT NULL, "
                     "kind TEXT NOT NULL DEFAULT 'merge')")
        conn.execute(
            "INSERT INTO aliases_migrate (alias, canonical, kind) "
            f"SELECT alias, canonical, CASE WHEN {seeded} THEN ? "
            "  WHEN alias IN (SELECT serial FROM devices "
            "                 WHERE serial IS NOT NULL) THEN ? "
            "  ELSE ? END FROM aliases",
            (ALIAS_SEED, ALIAS_SERIAL, ALIAS_MERGE))
        conn.execute("DROP TABLE aliases")
        conn.execute("ALTER TABLE aliases_migrate RENAME TO aliases")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


# indexes a later one covers (#208): idx_rate_port leads with the same
# columns as idx_rate_hist, and idx_raw_endpoint_time with the source that
# idx_raw_source_time led with, so the old ones only cost writes and disk
_REPLACED_INDEXES = ("idx_rate_hist", "idx_raw_source_time")


def _drop_replaced_indexes(conn: sqlite3.Connection) -> None:
    """Drop the indexes in _REPLACED_INDEXES from a database created
    before their replacements. Like _drop_removed_expect, it looks first, so
    the usual init takes no write lock, and under a lock it logs and tries
    again at the next init: the replacement already exists, so the old
    index costs only writes until then."""
    marks = ",".join("?" * len(_REPLACED_INDEXES))
    found = [r[0] for r in conn.execute(
        f"SELECT name FROM sqlite_master WHERE type = 'index' AND name IN ({marks})",
        _REPLACED_INDEXES)]
    if not found:
        return
    if conn.in_transaction:   # as executescript would: never nest
        conn.commit()
    try:
        for name in found:
            conn.execute(f'DROP INDEX IF EXISTS "{name}"')
        conn.commit()
    except sqlite3.OperationalError as e:
        conn.rollback()
        log.warning("replaced index not yet dropped: %s", e)


def _drop_removed_expect(conn: sqlite3.Connection) -> None:
    """Delete the value /ops stored for PATCHBAY_EXPECT, which is no longer
    a declaration (#199). Nothing reads it (load_settings takes only current
    declarations), so this is tidying: under a lock it gives up after the
    busy timeout, logs, and tries again at the next init. It looks before
    it deletes, so the usual init takes no write lock.
    Silences imported from PATCHBAY_EXPECT stay: they are ordinary
    silences."""
    key = "cfg:PATCHBAY_EXPECT"
    if not conn.execute("SELECT 1 FROM app_state WHERE key = ?", (key,)).fetchone():
        return
    if conn.in_transaction:   # as executescript would: never nest
        conn.commit()
    try:
        conn.execute("DELETE FROM app_state WHERE key = ?", (key,))
        conn.commit()
    except sqlite3.OperationalError as e:
        conn.rollback()
        log.warning("stored PATCHBAY_EXPECT not yet deleted: %s", e)


# the redact.REDACTION_VERSION the stored config history was last redacted
# under; app_state, so a fresh database records the current one
REDACTION_STATE = "config_redaction_version"
REDACTION_KEY = "redaction_key"


def redaction_key(conn: sqlite3.Connection) -> bytes:
    """The per-install key for config-history stamps (#93), generated on
    first use. It lives beside the history in app_state: it keeps anyone who
    can read the history (on /configs, say) but not the database from
    testing guessed secrets against a stamp."""
    conn.execute("INSERT INTO app_state (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO NOTHING", (REDACTION_KEY, secrets.token_hex(32)))
    return conn.execute("SELECT value FROM app_state WHERE key = ?",
                        (REDACTION_KEY,)).fetchone()[0].encode()


def _stored_redaction_version(conn: sqlite3.Connection) -> int | None:
    """The recorded redaction version: 0 when none was ever recorded (a
    database from before #93), None when the value doesn't parse."""
    # read by index: init also runs on connections without a Row factory
    row = conn.execute("SELECT value FROM app_state WHERE key = ?",
                       (REDACTION_STATE,)).fetchone()
    if not row:
        return 0
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return None


def _reredact_config_revisions(conn: sqlite3.Connection) -> None:
    """Once per redaction-rule version (#93), re-apply the current
    rules to every stored config revision, so secrets the old rules
    missed leave the history, not only new revisions. Redaction is
    idempotent: stamps already in place stay put, so old and new revisions
    still diff cleanly, and the recomputed sha matches what
    save_config_revision derives from the same config next poll (no
    spurious revision).

    Version 2 also keys the stamps: a pre-#93 stamp is sha256(content)[:8],
    and redact.rekey turns it into exactly the keyed stamp a new poll writes
    for the same content, so history stays continuous across the upgrade.
    Rekeying is NOT idempotent (a stamp keyed twice no longer matches the
    next poll), so it runs only when the recorded version reads as below 2,
    and only under the write lock: BEGIN IMMEDIATE, then the version is
    read again, so of two processes starting init at once (every request
    runs it, and so does the poller) only the first rewrites. An unreadable
    version value is not trusted to mean "old": rows are re-redacted, never
    rekeyed. One transaction: the rewrite and the version mark land together
    or not at all. A row that can't be re-redacted is logged and left as
    stored rather than failing every init after it."""
    done = _stored_redaction_version(conn)
    if done is not None and done >= redact.REDACTION_VERSION:
        return
    if conn.in_transaction:   # as executescript would: never nest
        conn.commit()
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as e:   # another writer held the lock past
        log.warning("config history re-redaction deferred: %s", e)  # the timeout
        return
    try:
        done = _stored_redaction_version(conn)
        if done is not None and done >= redact.REDACTION_VERSION:
            conn.rollback()   # another process finished it first
            return
        key = redaction_key(conn)
        for rid, source, text, message, author in conn.execute(
                "SELECT id, source, text, message, author FROM config_revisions").fetchall():
            try:
                new, said, by = text, message, author
                if source in (None, FIRST_WRITERS["config_revisions"]):
                    if done is not None and done < 2:   # unkeyed stamps first
                        new = redact.STAMP_RE.sub(
                            lambda m: "redacted:" + redact.rekey(m.group(1), key), new)
                    new, _ = redact.redact_xml(new, key)
                else:       # a plugin's document has rules of its own (#643)
                    new = config_document.prepare_again(new, key)
                    said, by = (v and config_document.prepare_text(v, key) for v in (said, by))
            except Exception:
                log.exception("config revision %s could not be re-redacted; "
                              "left as stored", rid)
                continue
            if (new, said, by) != (text, message, author):
                conn.execute(
                    "UPDATE config_revisions SET text = ?, sha = ?, message = ?, author = ? "
                    "WHERE id = ?",
                    (new, hashlib.sha256(new.encode()).hexdigest(), said, by, rid))
        set_state(conn, REDACTION_STATE, str(redact.REDACTION_VERSION))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def now() -> float:
    return time.time()


def set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO app_state (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


# app_state: when a backup was last put back. What an engine had before it is
# the backup's install's, not checked on this one (#694)
RESTORED_KEY = "restored_at"
# the restore step's state about the monitoring engine (devices.STATE_KEY and
# devices.BUSY_KEY, which only a poll and the Devices page may import)
ENGINE_STATE = ("devices_restore", "devices_busy")


def note_restored(conn: sqlite3.Connection) -> None:
    """The step after every restore that someone asks for, on the setup page or
    with `patchbay restore` (#715): what the backup says about the engines is
    from before it, so it isn't shown as theirs now. Doesn't commit."""
    conn.execute(f"DELETE FROM app_state WHERE key IN ({','.join('?' * len(ENGINE_STATE))})",
                 ENGINE_STATE)
    set_state(conn, RESTORED_KEY, str(now()))


def before_restore(conn: sqlite3.Connection, fetched_at: float | None) -> bool:
    """Whether a list stored at `fetched_at`, or no list, says nothing since
    the last restore. A restore dated in the future says nothing: the clock
    was ahead then, and it would hide a really empty engine until it passes."""
    row = conn.execute("SELECT value FROM app_state WHERE key = ?",
                       (RESTORED_KEY,)).fetchone()
    try:
        restored = float(row[0]) if row else None
    except ValueError:
        return False
    if restored is None or restored > now():
        return False
    return fetched_at is None or fetched_at < restored


def get_state(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


# What the poll's pin step (pin_ips.poll_step, #307, #309) last found: when,
# in which mode, whether phpIPAM was set up, and each LibreNMS device with
# its DNS and IPAM addresses, override, owner, and status (pins.py). Ops
# lists them; Drift, the librenms-pin rule, and the MCP drift tool read the
# ones to fix while the mode isn't off.
PIN_STATE_KEY = "librenms_pin"


def pin_state(conn: sqlite3.Connection) -> dict | None:
    """The pin step's last state, or None if it never ran or is unreadable."""
    raw = get_state(conn, PIN_STATE_KEY)
    try:
        state = json.loads(raw) if raw else None
    except ValueError:
        return None
    if not isinstance(state, dict) or not isinstance(state.get("devices"), list):
        return None
    state["devices"] = [e for e in state["devices"]
                        if isinstance(e, dict) and isinstance(e.get("hostname"), str)]
    return state


# The poll lease (#109): one poll at a time across processes. The web app's
# Poll button and the scheduled poller are separate processes (separate
# containers, usually), so an in-process lock can't keep them apart, and a
# file lock would lean on how a bind mount implements locking. The database
# both already share holds the lease instead: an app_state row naming its
# holder and when it lapses. A holder renews it every POLL_LEASE_RENEW
# seconds from a heartbeat thread (lease_heartbeat); one that dies, even
# killed outright, leaves a lease that lapses within POLL_LEASE_TTL.
POLL_LEASE = "poll_lease"
POLL_LEASE_TTL = 180.0
POLL_LEASE_RENEW = 60.0


def lease_owner(kind: str) -> str:
    """A name for one poll: who took it (cli, web), its process, and a
    random part, since two containers can each run a pid 1."""
    import os

    return f"{kind}:{os.getpid()}:{secrets.token_hex(4)}"


def _lease_holder(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute("SELECT value FROM app_state WHERE key = ?",
                       (POLL_LEASE,)).fetchone()
    try:
        held = json.loads(row[0]) if row else None
    except ValueError:
        return None          # a damaged row holds nothing
    if (isinstance(held, dict) and isinstance(held.get("owner"), str)
            and isinstance(held.get("until"), (int, float))):
        return held
    return None


def poll_lease_owner(conn: sqlite3.Connection) -> str | None:
    held = _lease_holder(conn)
    return held["owner"] if held else None


# claim_poll_lease's answers: the lease is ours; another poll holds it; or
# the database stayed locked past the busy timeout, so nobody can say
LEASE_CLAIMED, LEASE_HELD, LEASE_BUSY = "claimed", "held", "busy"


def claim_poll_lease(conn: sqlite3.Connection, owner: str, *,
                     ttl: float = POLL_LEASE_TTL) -> str:
    """Take the poll lease for owner, or renew it if owner holds it.
    Returns LEASE_CLAIMED, LEASE_HELD (another poll holds an unexpired
    lease), or LEASE_BUSY (the database stayed locked past the busy
    timeout: a busy database is not a running poll). The read and the
    write share one BEGIN IMMEDIATE, so two processes can't both see the
    lease free. Commits any open transaction first, as executescript
    would."""
    if conn.in_transaction:
        conn.commit()
    # a plain read first: a held lease is answered without waiting for the
    # write lock, which the running poll may be holding
    try:
        held = _lease_holder(conn)
    except sqlite3.OperationalError:
        return LEASE_BUSY
    if held and held["owner"] != owner and held["until"] > now():
        return LEASE_HELD
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError:
        return LEASE_BUSY
    try:
        t = now()
        held = _lease_holder(conn)
        if held and held["owner"] != owner and held["until"] > t:
            conn.rollback()
            return LEASE_HELD
        set_state(conn, POLL_LEASE, json.dumps({"owner": owner, "until": t + ttl}))
        conn.commit()
        return LEASE_CLAIMED
    except BaseException:
        conn.rollback()
        raise


def release_poll_lease(conn: sqlite3.Connection, owner: str) -> None:
    """Give the lease back if owner still holds it. Discards uncommitted
    work, as closing the connection would: commit before releasing. Best
    effort: a lease that can't be released lapses at its expiry."""
    if conn.in_transaction:
        conn.rollback()
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as e:
        log.warning("poll lease not released (it lapses on its own): %s", e)
        return
    try:
        held = _lease_holder(conn)
        if held and held["owner"] == owner:
            conn.execute("DELETE FROM app_state WHERE key = ?", (POLL_LEASE,))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


# How soon a renewal that found the database locked tries again (#206). The
# poll's own connection holds the write lock while a collector writes, so a
# renewal can meet it; waiting a whole POLL_LEASE_RENEW beat after two such
# misses let the lease lapse under a poll that was still running.
POLL_LEASE_RETRY = 5.0


@contextmanager
def lease_heartbeat(path: str, owner: str, *,
                    every: float = POLL_LEASE_RENEW,
                    retry: float = POLL_LEASE_RETRY) -> Iterator[None]:
    """Renew owner's poll lease every `every` seconds while the with body
    runs, on a thread with its own connection: a collector's fetch can
    outlast the TTL, and renewing only between collectors would let the
    lease lapse mid-poll. A renewal that finds the database locked (the
    poll itself writing) tries again after `retry` seconds. One that finds
    another poll holding the lease is logged: this poll's lease lapsed."""
    import threading

    stop = threading.Event()

    def beat() -> None:
        try:
            conn = open_existing(path)
        except sqlite3.Error as e:
            log.warning("poll lease can't be renewed: %s", e)
            return
        renewed, warned = time.monotonic(), False
        try:
            wait = every
            while not stop.wait(wait):
                try:
                    answer = claim_poll_lease(conn, owner)
                except sqlite3.Error as e:
                    if not warned:
                        log.warning("poll lease renewal failed: %s", e)
                        warned = True
                    answer = LEASE_BUSY
                if answer == LEASE_BUSY:
                    # one line per streak, once a whole beat has gone unrenewed
                    if not warned and time.monotonic() - renewed > 2 * every:
                        log.warning("poll lease not renewed for %.0fs: "
                                    "the database is busy",
                                    time.monotonic() - renewed)
                        warned = True
                    wait = min(retry, every)
                    continue
                if answer == LEASE_HELD:
                    log.warning("poll lease lost: another poll holds it now")
                renewed, warned, wait = time.monotonic(), False, every
        finally:
            conn.close()

    thread = threading.Thread(target=beat, name="poll-lease", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=10)


def save_last_poll(conn: sqlite3.Connection, lines: list[str],
                   started: float | None = None) -> None:
    """The most recent poll's per-source results. /ops renders these so a
    headless deployment's overnight failures are visible without a shell.

    `started` is when the poll began, passed only for a complete poll:
    every configured collector ran and succeeded, so every row a live
    source still reports has a last_seen at or after it. Any other poll
    passes None and the previous record's start carries forward (see
    last_poll_started)."""
    # whether `started` is this poll's own start, or one carried forward
    # (last_poll_was_complete)
    record: dict[str, Any] = {"ts": now(), "lines": lines,
                              "complete": started is not None}
    if started is None:
        started = _last_poll_field(conn, "started")
    if started is not None:
        record["started"] = started
    set_state(conn, "last_poll", json.dumps(record))


def _last_poll_field(conn: sqlite3.Connection, key: str) -> float | None:
    raw = get_state(conn, "last_poll")
    if not raw:
        return None
    try:
        value = json.loads(raw).get(key)
    except (ValueError, AttributeError):
        return None
    # NaN or an infinity (json reads both) is as unreadable as a string:
    # an infinite poll age would break every page that shows the header
    return value if isinstance(value, (int, float)) and not isinstance(
        value, bool) and math.isfinite(value) else None


def last_poll_ts(conn: sqlite3.Connection) -> float | None:
    """When the last poll finished (epoch seconds), or None before the
    first poll or for an unreadable record. The top bar's refresh check
    and the MCP freshness tool both read it here."""
    return _last_poll_field(conn, "ts")


def last_poll_started(conn: sqlite3.Connection) -> float | None:
    """The start of the last complete, failure-free poll (epoch seconds):
    a full poll, not one source, in which every configured collector and
    the closing normalize succeeded. None until such a poll has run on a
    version that records it. A row whose last_seen is older than this, no
    source has reported since. A partial or failed poll never moves it: a
    source that didn't run would leave all of its rows looking stale. The
    finish time can't answer this either: a poll takes time, so rows it
    refreshed early are older than its finish."""
    return _last_poll_field(conn, "started")


def last_poll_was_complete(conn: sqlite3.Connection) -> bool:
    """Whether the most recent poll was itself complete, so that
    last_poll_started is its own start. False after a partial or failed
    poll, whose record carries an earlier start forward: that start can
    be days old while one collector keeps failing, and a row seen after it
    may have gone missing in any poll since. False too for a record from a
    version that didn't say."""
    raw = get_state(conn, "last_poll")
    try:
        return bool(raw) and json.loads(raw).get("complete") is True
    except (ValueError, AttributeError):
        return False


# Seconds each collector's collect() took (#83), per source: the last
# poll's figure and whether it succeeded, plus the last few successful
# ones, so /ops shows what each source costs and one slow poll can be told
# from a slow source. A collector whose cost depends on a setting names
# its mode (collectors.poll_mode), and the successful times are also kept
# per mode, so #86 reads the LibreNMS figure with and without its
# statistics calls even after the setting changes. One app_state row,
# bounded by sources x (1 + POLL_MODES_KEEP) x POLL_TIMES_KEEP.
POLL_TIMES = "poll_times"
POLL_TIMES_KEEP = 12
POLL_MODES_KEEP = 4


def poll_times(conn: sqlite3.Connection) -> dict[str, dict]:
    """The POLL_TIMES record, {} when absent or unreadable."""
    try:
        data = json.loads(get_state(conn, POLL_TIMES) or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def record_poll_time(conn: sqlite3.Connection, source: str, seconds: float,
                     ok: bool = True, mode: str | None = None) -> None:
    """Record how long one collector's collect() took. A failed run updates
    the last figure only: its time measures the failure (a timeout, a
    refused login), not what the source costs. Never commits. The record is
    a convenience, so a database error writing it is logged and swallowed:
    it must never cost the collection it rides with (a failed statement
    leaves SQLite's transaction intact)."""
    try:
        _record_poll_time(conn, source, seconds, ok, mode)
    except sqlite3.Error as e:
        log.warning("poll time for %s not recorded: %s", source, e)


def _times(raw: Any) -> list[float]:
    return [x for x in raw if isinstance(x, (int, float)) and not isinstance(x, bool)
            ] if isinstance(raw, list) else []


def _record_poll_time(conn: sqlite3.Connection, source: str, seconds: float,
                      ok: bool, mode: str | None) -> None:
    data = poll_times(conn)
    entry = data.get(source) if isinstance(data.get(source), dict) else {}
    recent = _times(entry.get("recent"))
    raw_modes = entry.get("by_mode")
    by_mode = {m: _times(v) for m, v in raw_modes.items()
               if isinstance(m, str)} if isinstance(raw_modes, dict) else {}
    if ok:
        took = round(seconds, 3)
        recent = (recent + [took])[-POLL_TIMES_KEEP:]
        if mode:
            # the mode just used moves last, so the oldest unused one goes
            times = by_mode.pop(mode, [])
            by_mode[mode] = (times + [took])[-POLL_TIMES_KEEP:]
            while len(by_mode) > POLL_MODES_KEEP:
                by_mode.pop(next(iter(by_mode)))
    data[source] = {"ts": now(), "ok": ok, "last": round(seconds, 3),
                    "recent": recent, "mode": mode, "by_mode": by_mode}
    set_state(conn, POLL_TIMES, json.dumps(data))


# Each source's last successful collection (#183): when it started and when
# it finished. Freshness (attention.source_freshness) reads this, not the
# raw payloads, which housekeeping prunes after 7 days: a source that keeps
# failing must stay stale, not drop out of the list as if it never existed.
# One app_state row with one entry per source that has ever succeeded.
SOURCE_SUCCESS = "source_success"


def source_successes(conn: sqlite3.Connection) -> dict[str, dict[str, float]]:
    """{source: {"started", "finished"}} for each source with a recorded
    successful collection; {} when absent or unreadable. An entry with no
    usable `finished` is dropped; `started` may be missing."""
    try:
        data = json.loads(get_state(conn, SOURCE_SUCCESS) or "{}")
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, dict[str, float]] = {}
    for source, entry in data.items():
        if not isinstance(entry, dict):
            continue
        times = {k: v for k in ("started", "finished")
                 if isinstance(v := entry.get(k), (int, float))
                 and not isinstance(v, bool)}
        if "finished" in times:
            out[source] = times
    return out


# The sources the last poll's settings configured (#183): freshness lists
# them when the reading process configures none, such as `patchbay mcp`
# run with only PATCHBAY_DB, so it agrees with the poller about which
# sources exist, a never-succeeded one included and a removed one not.
CONFIGURED_SOURCES = "configured_sources"


# The plugins that the last poll left out because they don't work now: one that
# fails to load, or whose configured() raises. Nobody removed them (#643).
BROKEN_SOURCES = "broken_sources"


def save_configured_sources(conn: sqlite3.Connection, names: Iterable[str],
                            broken: Iterable[str] = ()) -> None:
    """Record the poll's configured sources, and the broken ones. What any other
    source kept for its next poll (save_state) goes. Never commits."""
    names, broken = sorted(names), sorted(broken)
    set_state(conn, CONFIGURED_SOURCES, json.dumps(names))
    set_state(conn, BROKEN_SOURCES, json.dumps(broken))
    _drop_states(conn, {*names, *broken})


def saved_configured_sources(conn: sqlite3.Connection) -> list[str] | None:
    """The sources the last poll configured, or None when no poll on a
    version that records them has run, or the record is unreadable."""
    try:
        names = json.loads(get_state(conn, CONFIGURED_SOURCES) or "null")
    except ValueError:
        return None
    if not isinstance(names, list):
        return None
    return sorted({n for n in names if isinstance(n, str)})


# the sources the last poll found waiting, and for what (#672): not a failure
WAITING_SOURCES = "waiting_sources"


def waiting_sources(conn: sqlite3.Connection) -> dict[str, str]:
    """{source: what it waits for}, from the last poll that ran it."""
    try:
        found = json.loads(get_state(conn, WAITING_SOURCES) or "{}")
    except (ValueError, sqlite3.Error):
        return {}
    return {str(k): str(v) for k, v in found.items()} if isinstance(found, dict) else {}


# what each source was saved as when the last poll read it (source_view.source_id), so
# that setup doesn't show an older controller's answer for a new one (#687)
POLLED_AS = "polled_as"


def polled_as(conn: sqlite3.Connection) -> dict[str, str]:
    """{source: its source_id}, as the last poll that ran it found it saved."""
    try:
        found = json.loads(get_state(conn, POLLED_AS) or "{}")
    except (ValueError, sqlite3.Error):
        return {}
    return {str(k): str(v) for k, v in found.items()} if isinstance(found, dict) else {}


def record_source_success(conn: sqlite3.Connection, source: str,
                          started: float, finished: float | None = None) -> None:
    """Record one successful collection of `source`, begun at `started`.
    Call it in the collection's own transaction, before its commit, so the
    record and the data it vouches for land together or not at all. Never
    commits. Unlike record_poll_time, a write error propagates: freshness
    that silently stopped advancing would raise a false stale alert."""
    data = source_successes(conn)
    data[source] = {"started": started,
                    "finished": now() if finished is None else finished}
    set_state(conn, SOURCE_SUCCESS, json.dumps(data))


# Snapshot failures, newest last, for the snapshot-failed rule. A snapshot
# runs after the poll commits, so the rule reads this record on the next
# poll. The cap only bounds the list: the rule reads the last day.
SNAPSHOT_FAILURES = "snapshot_failures"
SNAPSHOT_FAILURES_KEEP = 20


def record_snapshot_failure(conn: sqlite3.Connection, error: str, *,
                            kind: str = "failed", trigger: str = "daily") -> None:
    """Note one snapshot that failed (`failed`) or was written but not
    delivered off-host (`undelivered`). `trigger` names the path: daily,
    manual, or alert."""
    entries = snapshot_failures(conn)
    # a sequence number beside the time: two failures can share a
    # millisecond, and each is its own event
    n = (entries[-1].get("n") or 0) + 1 if entries else 1
    entries.append({"ts": now(), "n": n, "kind": kind, "trigger": trigger,
                    "error": str(error)[:500]})
    set_state(conn, SNAPSHOT_FAILURES, json.dumps(entries[-SNAPSHOT_FAILURES_KEEP:]))


def snapshot_failures(conn: sqlite3.Connection) -> list[dict]:
    raw = get_state(conn, SNAPSHOT_FAILURES)
    try:
        entries = json.loads(raw) if raw else []
    except ValueError:
        return []
    return [e for e in entries if isinstance(e, dict)
            and isinstance(e.get("ts"), (int, float))] if isinstance(entries, list) else []


# --- who is writing, and what (#643) -------------------------------------------

_WRITER: ContextVar[str | None] = ContextVar("patchbay_writer", default=None)
# takes the writer's own declared secrets out of a text (sources.masker)
_MASK: ContextVar[Callable[[str], str] | None] = ContextVar("patchbay_mask", default=None)
# the sources that this poll found, which the stored list has only after it
_PRESENT: ContextVar[frozenset[str]] = ContextVar("patchbay_present", default=frozenset())
# the writer's kind, which source_kinds has only once its first poll has landed
_KIND: ContextVar[str | None] = ContextVar("patchbay_kind", default=None)


@contextmanager
def writing_as(name: str, mask: Callable[[str], str] | None = None,
               present: Iterable[str] = (), kind: str | None = None) -> Iterator[None]:
    """The poll runs each collector's collect() in this, so that a helper can
    refuse rows under another source's name, and save_config can find the
    plugin's own secrets, which `mask` takes out of a text. `present` names the
    sources that are configured now (_gone_sources), and `kind` is this one's."""
    kinds = _KIND.set(kind)
    tokens = _WRITER.set(name), _MASK.set(mask), _PRESENT.set(frozenset(present))
    unplaced = _UNPLACED.set({})
    try:
        yield
    finally:
        _KIND.reset(kinds)
        _WRITER.reset(tokens[0])
        _MASK.reset(tokens[1])
        _PRESENT.reset(tokens[2])
        _UNPLACED.reset(unplaced)


def _kinds(conn: sqlite3.Connection) -> Any:
    """What kind each source is, the one that writes now included."""
    from . import source_kinds

    kinds, writer, kind = source_kinds.read(conn), _WRITER.get(), _KIND.get()
    if writer and kind and writer not in source_kinds.built_in():
        kinds.sources[writer] = source_kinds.Source(writer, kind, writer, writer)
    return kinds


def _own(source: Any, *also: str) -> None:
    """Refuse a plugin that writes under a name that isn't its own. The
    built-in collectors and the normalizer have words of their own."""
    from . import source_kinds

    writer = _WRITER.get()
    if writer is not None and source != writer and source not in also \
            and writer not in source_kinds.built_in():
        raise ValueError(f"source must be the plugin's own name, {writer}, not {source!r:.40}")


def _source(source: Any) -> str:
    """The name of the source that a helper writes for."""
    from . import source_kinds
    from .collectors import _NAME
    from .link_sources import RESERVED

    if not isinstance(source, str) or not source:
        raise TypeError(f"source must be the collector's name, not {source!r:.40}")
    hints = {s.link_source for s in source_kinds.built_in().values()} - {*source_kinds.built_in()}
    if source in RESERVED or source in hints or not _NAME.fullmatch(source):
        raise ValueError(f"source must be the collector's name, and {source!r:.40} can't be one")
    writer = _WRITER.get()
    if writer is not None and source != writer:
        raise ValueError(f"source must be the collector's own name, {writer}, not {source!r:.40}")
    return source


# What each upsert helper takes. A field's name goes into the SQL.
DEVICE_FIELDS = ("mgmt_ip", "vendor", "model", "os", "role", "status", "parent", "serial",
                 "temperature", "cpus", "mem_bytes")
INTERFACE_FIELDS = ("ifindex", "admin_status", "oper_status", "speed_bps", "mac", "description",
                    "last_change", "in_bps", "out_bps", "ip", "ip6", "last_speed_bps",
                    "rated_speed_bps")
ENDPOINT_FIELDS = ("ip", "hostname", "device", "interface", "vlan")
SUBNET_FIELDS = ("description", "vlan")


# Their fields that are numbers, and the other tables' columns that are (#717).
# SQLite stores any text in a number's column, and a page or a rule that then
# counts with it fails for every source.
_DEVICE_NUMBERS = ("temperature", "cpus", "mem_bytes")
_INTERFACE_NUMBERS = ("ifindex", "speed_bps", "last_change", "in_bps", "out_bps",
                      "last_speed_bps", "rated_speed_bps")
_NUMBER_COLUMNS = {
    "devices": _DEVICE_NUMBERS, "interfaces": (*_INTERFACE_NUMBERS, "last_speed_at"),
    "endpoints": ("vlan",), "subnets": ("vlan",), "tunnels": ("last_handshake",),
    "rate_history": ("in_bps", "out_bps", *RATE_COUNTERS)}
# the times that say when a row is from, which a plugin can pass (record_rates,
# record_boot)
_ROW_TIMES = {"rate_history": ("ts",), "device_boot": ("as_of", "booted_at", "seen_at"),
              "alert_events": ("ts",)}
_TIMES = {"last_change", "last_speed_at", "last_handshake",
          *(c for columns in _ROW_TIMES.values() for c in columns)}
# the furthest time from 1970, in seconds, that a source can report. Later ones
# can't be shown as a date. One in milliseconds is wrong too, but it passes: it
# always did, and the pages show it
TIME_MAX = 10 ** 13

# What a device's and a port's status can be. A port's are SNMP's words
# (ifOperStatus and ifAdminStatus)
DEVICE_STATUSES = ("up", "down", "unknown")
OPER_STATUSES = ("up", "down", "unknown", "testing", "dormant", "notPresent", "lowerLayerDown")
ADMIN_STATUSES = ("up", "down", "unknown", "testing")
# more words for a device, from the built-in sources alone, because core has
# rules for each: LibreNMS's paused device, vCenter's two for a host that it
# can't reach, and what UniFi says of a device that is neither up nor down
_BUILT_IN_STATUSES = (*DEVICE_STATUSES, "disabled", "notResponding", "disconnected",
                      "upgrading", "provisioning", "heartbeat_missed")

# a number as text, as SQLite's own columns take it
_NUMERIC = re.compile(r"\s*[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?\s*", re.ASCII)


def _lenient(source: str | None) -> bool:
    """Whether a built-in source writes. What a device answers mustn't fail its
    poll: a value that isn't what it should be counts as unknown there."""
    from . import source_kinds

    return (source or _WRITER.get()) in source_kinds.built_in()


def _number(what: str, value: Any, lenient: bool = False, *,
            time: bool = False, by: float | None = None) -> int | float | None:
    """A number, or None for unknown. Text that spells one counts. A bool
    doesn't: as a speed or a rate, it's a mistake. `time` is for seconds,
    and `by` the latest time that a source can mean."""
    n = value
    if isinstance(value, str) and len(value) <= 40 and _NUMERIC.fullmatch(value):
        n = float(value) if re.search("[.eE]", value) else int(value)
    if n is None:
        return None
    if isinstance(n, bool) or not isinstance(n, (int, float)) \
            or isinstance(n, float) and not math.isfinite(n):
        if lenient:
            return None
        raise TypeError(f"{what} must be a number, or None if it's unknown, not {value!r:.40}")
    if time and abs(n) > TIME_MAX:
        if lenient:
            return None
        raise ValueError(f"{what} must be in seconds, and {value!r:.40} is out of range")
    if by is not None and n > by and not lenient:
        raise ValueError(f"{what} must be in seconds, and {value!r:.40} is more than a day "
                         "in the future")
    if isinstance(n, float):
        return int(n) if n.is_integer() and abs(n) < 2 ** 63 else n
    if lenient and not -2 ** 63 <= n < 2 ** 63:
        return None
    return _storable(what, n)


def _status(what: str, value: Any, words: tuple[str, ...], lenient: bool = False) -> str | None:
    """One of `words`, or None for no opinion, which a built-in source's empty
    text is too."""
    if value is None or isinstance(value, str) and value in words:
        return value
    if lenient:
        if not (said := str(value).strip().lower()):
            return None
        return next((w for w in words if w.lower() == said), "unknown")
    raise ValueError(f"{what} must be one of {', '.join(words)}, or None, not {value!r:.40}")


def _values(helper: str, fields: Mapping[str, Any], numbers: tuple[str, ...],
            lenient: bool) -> dict[str, Any]:
    """The fields of an upsert helper, checked, before it writes any."""
    out = {}
    for f, v in fields.items():
        what = f"{helper}: {f}"
        if f in numbers:
            v = _number(what, v, lenient, time=f in _TIMES)
        elif f == "status":
            v = _status(what, v, _BUILT_IN_STATUSES if lenient else DEVICE_STATUSES, lenient)
        elif f == "oper_status":
            v = _status(what, v, OPER_STATUSES, lenient)
        elif f == "admin_status":
            v = _status(what, v, ADMIN_STATUSES, lenient)
        else:
            v = _text(what, v)
        out[f] = v
    return out


def repair_numbers(conn: sqlite3.Connection) -> int:
    """Take out what an earlier release let a plugin store where a number
    belongs (#717): text, infinity, or a time that no page can show. A row whose
    own time is one goes: no prune would ever find it old. Returns the number of
    rows. Never commits."""
    def bad(c: str) -> str:
        # 9e999 is infinity, and SQLite sorts text and blobs after every number
        return f"({c} > {TIME_MAX} OR {c} < -{TIME_MAX})" if c in _TIMES \
            else f"({c} >= 9e999 OR {c} <= -9e999)"

    n = 0
    for table, columns in _ROW_TIMES.items():
        n += conn.execute(f"DELETE FROM {table} WHERE {' OR '.join(map(bad, columns))}").rowcount
    for table, columns in _NUMBER_COLUMNS.items():
        n += conn.execute(
            f"UPDATE {table} SET "
            + ", ".join(f"{c} = CASE WHEN {bad(c)} THEN NULL ELSE {c} END" for c in columns)
            + f" WHERE {' OR '.join(map(bad, columns))}").rowcount
    return n


def _known(helper: str, fields: Mapping[str, Any], known: tuple[str, ...], *also: str) -> None:
    for f in fields:
        if f not in known and f not in also:
            raise TypeError(f"{helper} has no field {f!r:.40}; it has {', '.join(known)}")


def upsert_device(conn: sqlite3.Connection, *, name: str, source: str, **fields: Any) -> int:
    """Insert or update a device, and return its id. `fields` are
    DEVICE_FIELDS; one passed as None leaves the stored value alone. `status`
    is one of DEVICE_STATUSES."""
    _own(source)
    _known("upsert_device", fields, DEVICE_FIELDS)
    fields = _values("upsert_device", fields, _DEVICE_NUMBERS, _lenient(source))
    fields = {k: v for k, v in fields.items() if v is not None}
    if "role" in fields:
        if source not in ("inference", "declared"):     # normalize's own, after its choices
            uncover_roles(conn)
        fields["role_guess"] = None      # stated, whatever was worked out before
    cols = ["name", "source", "last_seen", *fields]
    vals = [name, source, now(), *fields.values()]
    updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c != "name")
    conn.execute(
        f"INSERT INTO devices ({', '.join(cols)}) VALUES ({', '.join('?' * len(vals))}) "
        f"ON CONFLICT(name) DO UPDATE SET {updates}",
        vals,
    )
    return conn.execute("SELECT id FROM devices WHERE name = ?", (name,)).fetchone()[0]


# the collector whose ports upsert_interface tracks apart (#485)
LIBRENMS = "librenms"


def upsert_interface(conn: sqlite3.Connection, *, device_id: int, name: str,
                     source: str | None = None, reports_rates: bool = False,
                     **fields: Any) -> None:
    """Insert or refresh a port by (device, name). `source` is the reporting
    collector: LibreNMS's report stamps librenms_seen (with the collection's
    one time, when it passes `librenms_seen`) and ends the port's unlisted
    run; any other source's (or one that doesn't say) stamps others_seen,
    which keeps the row from LibreNMS's unreported-port drop for good
    (#485).

    `reports_rates` is for a collector that reports current rates (LibreNMS,
    UniFi): an in_bps or out_bps it passes as None means "no rate this
    poll" and is stored as NULL, so the last poll's rate isn't kept as
    current (#561). Other sources leave rates they don't report alone, so
    they never clear what another source wrote. A port such a source
    reports down has no current rate. `fields` are INTERFACE_FIELDS;
    `oper_status` is one of OPER_STATUSES,
    and `admin_status` one of ADMIN_STATUSES."""
    if source is not None:
        _own(source)
    _known("upsert_interface", fields, INTERFACE_FIELDS, "librenms_seen")
    fields = _values("upsert_interface", fields, (*_INTERFACE_NUMBERS, "librenms_seen"),
                     _lenient(source))
    unknown = ({k for k in ("in_bps", "out_bps") if fields.get(k) is None}
               if reports_rates else set())
    if reports_rates and str(fields.get("oper_status") or "").lower() in (
            "down", "lowerlayerdown"):
        unknown |= {"in_bps", "out_bps"}
    fields = {k: v for k, v in fields.items() if v is not None}
    for k in unknown:
        fields[k] = None
    if source == LIBRENMS:
        fields.setdefault("librenms_seen", now())
    else:
        fields.pop("librenms_seen", None)
        fields["others_seen"] = now()
    # a current bit rate the port can't have carried at the speed this call
    # reports is stored as NULL, not left as the last poll's (#547); no
    # speed in the call, or one that is no link's rate, bounds nothing
    if "speed_bps" in fields:
        capped = plausible_rates(fields["speed_bps"], fields.get("in_bps"),
                                 fields.get("out_bps"))
        for key, val in zip(("in_bps", "out_bps"), capped):
            if key in fields and val is None:
                fields[key] = None
    # the speed a port last ran at (#298): what patchbay saw it run at, from
    # whichever collector reported it up. A down port's own speed is 0 or
    # unknown, so a last_speed_bps passed for one (LibreNMS's ifSpeed_prev)
    # only fills a gap: patchbay's own observation wins. last_speed_at
    # says when patchbay saw it, and stays null for a seeded one.
    seen = (link_rate(fields.get("speed_bps"))
            if fields.get("oper_status") == "up" else None)
    if seen:
        fields["last_speed_bps"], fields["last_speed_at"] = seen, now()
    cols = ["device_id", "name", "last_seen", *fields]
    vals = [device_id, name, now(), *fields.values()]
    updates = ", ".join(
        "last_speed_bps=COALESCE(interfaces.last_speed_bps, excluded.last_speed_bps)"
        if c == "last_speed_bps" and not seen else f"{c}=excluded.{c}"
        for c in cols if c not in ("device_id", "name"))
    if source == LIBRENMS:
        updates += ", unlisted_since=NULL, unlisted_at=NULL, unlisted_polls=NULL"
    conn.execute(
        f"INSERT INTO interfaces ({', '.join(cols)}) VALUES ({', '.join('?' * len(vals))}) "
        f"ON CONFLICT(device_id, name) DO UPDATE SET {updates}",
        vals,
    )


def upsert_link(conn: sqlite3.Connection, *, a_device: str, a_interface: str,
                b_device: str, b_interface: str, source: str) -> None:
    _own(source, "lldp")        # what a device itself says, whoever asked it
    # store links direction-normalized so A<>B and B<>A are one row
    a, b = sorted([(a_device, a_interface), (b_device, b_interface)])
    conn.execute(
        "INSERT INTO links (a_device, a_interface, b_device, b_interface, source, last_seen) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(a_device, a_interface, b_device, b_interface, source) "
        "DO UPDATE SET last_seen=excluded.last_seen",
        (*a, *b, source, now()),
    )


def save_passthroughs(conn: sqlite3.Connection, *, source: str,
                      rows: Iterable[tuple] | None) -> int:
    """Replace `source`'s pass-throughs with (device, interface, device,
    interface) rows, the two ends in either order (#642). None means the
    source couldn't read them, which keeps the rows; an empty list removes
    them. A row with an unknown port, or with both ends the same, is skipped."""
    _source(source)
    listed = _tuples("rows", rows, 4)
    if listed is None:
        return 0
    pairs = set()
    for ad, ai, bd, bi in listed:
        if not all((ad, ai, bd, bi)) or "?" in (ai, bi):
            continue
        for v in (ad, ai, bd, bi):
            _name("a device or an interface", v)
        a, b = sorted([(ad, ai), (bd, bi)])
        if a != b:
            pairs.add((*a, *b))
    with _whole(conn):
        conn.execute("DELETE FROM passthroughs WHERE source = ?", (source,))
        conn.executemany(
            "INSERT INTO passthroughs (a_device, a_interface, b_device, b_interface, "
            "source, last_seen) VALUES (?, ?, ?, ?, ?, ?)",
            [(*p, source, now()) for p in sorted(pairs)])
    return len(pairs)


def upsert_subnet(conn: sqlite3.Connection, *, cidr: str, source: str, **fields: Any) -> None:
    """Insert or update a network. `fields` are SUBNET_FIELDS."""
    _own(source)
    _known("upsert_subnet", fields, SUBNET_FIELDS)
    fields = _values("upsert_subnet", fields, ("vlan",), _lenient(source))
    fields = {k: v for k, v in fields.items() if v is not None}
    cols = ["cidr", "source", "last_seen", *fields]
    vals = [cidr, source, now(), *fields.values()]
    updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c != "cidr")
    conn.execute(
        f"INSERT INTO subnets ({', '.join(cols)}) VALUES ({', '.join('?' * len(vals))}) "
        f"ON CONFLICT(cidr) DO UPDATE SET {updates}",
        vals,
    )


def upsert_endpoint(conn: sqlite3.Connection, *, mac: str, source: str, **fields: Any) -> None:
    """Insert or update the endpoint row for `mac` with what `source`
    observed. A field passed as None leaves the stored value alone. A
    hostname passed makes the row's name the observer's: the phpIPAM
    collector stops refreshing a name it lent there (#215). `fields` are
    ENDPOINT_FIELDS."""
    _own(source)
    _known("upsert_endpoint", fields, ENDPOINT_FIELDS)
    fields = _values("upsert_endpoint", fields, ("vlan",), _lenient(source))
    fields = {k: v for k, v in fields.items() if v is not None}
    seen = (source, _padded_mac(mac))
    if "device" in fields:
        _unplaced()[seen] = False
    else:
        # a second write of a client, such as its lease, takes no place back
        _unplaced().setdefault(seen, True)
    if "hostname" in fields:
        fields["hostname_lent"] = 0
    cols = ["mac", "source", "last_seen", *fields]
    vals = [mac.lower(), source, now(), *fields.values()]
    updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c != "mac")
    conn.execute(
        f"INSERT INTO endpoints ({', '.join(cols)}) VALUES ({', '.join('?' * len(vals))}) "
        f"ON CONFLICT(mac) DO UPDATE SET {updates}",
        vals,
    )


# address_sightings kinds, strongest claim first (#198): a DHCP lease is
# the device's own; a static mapping is the DHCP server's reservation; an
# ARP entry can carry a translating bridge's MAC; a wireless controller's
# client address is snooped and can flip between the addresses behind one.
SIGHTING_KINDS = ("lease", "static", "arp", "client")


def save_sightings(conn: sqlite3.Connection, *, source: str, kind: str,
                   rows: Iterable[tuple] | None) -> int:
    """Record this poll's (mac, ip) or (mac, ip, hostname) sightings of
    one kind from one source, alongside the endpoint rows the same listing
    upserts (#198). hostname is the device's DHCP name with this sighting
    (#205): the one a lease or the wireless controller's DHCP hostname
    field reports, or the one a static mapping sets, never the
    controller's alias. An `arp` sighting records none: a name beside an ARP entry is
    a reverse-DNS lookup. Drift compares IPAM's hostname with this one.
    A MAC may appear at several addresses. For each MAC listed, the
    source's earlier sightings of that kind at addresses no longer listed
    are deleted; a MAC not listed keeps its sightings, as it keeps its
    endpoint row, until normalize ages them out with the endpoints. So None
    (the source didn't answer) and an empty list both change nothing. Rows
    without a MAC or an address are skipped. Returns the number recorded.
    Never commits."""
    _source(source)
    if kind not in SIGHTING_KINDS:
        raise ValueError(f"unknown sighting kind {kind!r}")
    listed = _tuples("rows", rows, 2, 3) or []
    by_mac: dict[str, dict[str, str | None]] = {}
    for mac, ip, *rest in listed:
        mac, ip = (mac or "").strip().lower(), (ip or "").strip()
        name = rest[0] if rest and kind != "arp" else None
        name = (str(name).strip() or None) if name else None
        if mac and ip:
            ips = by_mac.setdefault(mac, {})
            ips[ip] = ips.get(ip) or name
    t = now()
    with _whole(conn):
        conn.executemany(
            "INSERT INTO address_sightings (mac, ip, kind, source, last_seen, hostname) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(mac, ip, kind, source) "
            "DO UPDATE SET last_seen = excluded.last_seen, hostname = excluded.hostname",
            [(mac, ip, kind, source, t, name)
             for mac, ips in by_mac.items() for ip, name in ips.items()])
        for mac, ips in by_mac.items():
            conn.execute(
                "DELETE FROM address_sightings WHERE source = ? AND kind = ? "
                f"AND mac = ? AND ip NOT IN ({','.join('?' * len(ips))})",
                (source, kind, mac, *sorted(ips)))
    return sum(len(ips) for ips in by_mac.values())


# nic_addresses kinds (#579): how the source knows the address
ADDRESS_KINDS = ("guest", "client", "ndp")


def shown_address(raw: Any) -> str | None:
    """An address worth listing, in its compressed form without a prefix
    or an IPv6 zone; None for one that doesn't parse, or that names no
    host: link-local (fe80::/10, 169.254.0.0/16), loopback, unspecified,
    or multicast. A link-local address is on every IPv6 interface and
    reaches nothing beyond its link, so the lists leave them out."""
    text = str(raw or "").strip().split("/", 1)[0].split("%", 1)[0]
    try:
        a = ipaddress.ip_address(text)
    except ValueError:
        return None
    if a.is_link_local or a.is_loopback or a.is_unspecified or a.is_multicast:
        return None
    return str(a)


def _padded_mac(raw: Any) -> str:
    """A MAC in lowercase colon form, each octet two digits: FreeBSD's
    `ndp -an`, behind OPNsense's NDP table, can drop an octet's leading
    zero (2:0:5e:10:0:1). Anything else comes back lowercased as given."""
    mac = str(raw or "").strip().lower()
    parts = re.split(r"[:-]", mac)
    if len(parts) == 6 and all(re.fullmatch(r"[0-9a-f]{1,2}", p) for p in parts):
        return ":".join(p.zfill(2) for p in parts)
    return mac


def save_addresses(conn: sqlite3.Connection, *, source: str, how: str,
                   rows: Iterable[tuple] | None, macs: Iterable[str] = ()) -> int:
    """Record this poll's (mac, ip) or (mac, ip, nic) addresses of one kind
    from one source into nic_addresses (#579), the table that the pages
    and MCP list and nothing judges. For each MAC listed, and each MAC in
    `macs` (one the source answered for with no address), the source's
    earlier addresses of that kind that aren't listed now are deleted; a
    MAC not listed keeps its rows until normalize ages them out with the
    endpoints. Addresses that `shown_address` refuses are skipped, and so
    are rows without a MAC. A MAC is stored as `_padded_mac` writes it. With
    `rows` None (the source didn't answer), nothing changes. Returns the
    number recorded. Never commits."""
    _source(source)
    if how not in ADDRESS_KINDS:
        raise ValueError(f"unknown address kind {how!r}")
    listed = _tuples("rows", rows, 2, 3)
    if listed is None:
        return 0
    by_mac: dict[str, dict[str, str | None]] = {
        m: {} for m in map(_padded_mac, _listed("macs", macs) or []) if m}
    for mac, ip, *rest in listed:
        mac, ip = _padded_mac(mac), shown_address(ip)
        nic = (str(rest[0]).strip() or None) if rest and rest[0] else None
        if not mac:
            continue
        ips = by_mac.setdefault(mac, {})
        if ip:
            ips[ip] = ips.get(ip) or nic
    t = now()
    with _whole(conn):
        conn.executemany(
            "INSERT INTO nic_addresses (mac, ip, how, source, nic, last_seen) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(mac, ip, how, source) "
            "DO UPDATE SET last_seen = excluded.last_seen, nic = excluded.nic",
            [(mac, ip, how, source, nic, t)
             for mac, ips in by_mac.items() for ip, nic in ips.items()])
        for mac, ips in by_mac.items():
            conn.execute(
                "DELETE FROM nic_addresses WHERE source = ? AND how = ? AND mac = ? "
                f"AND ip NOT IN ({','.join('?' * len(ips))})",
                (source, how, mac, *sorted(ips)))
    return sum(len(ips) for ips in by_mac.values())


# --- what a collector's helpers share (#643, ADR-0008) ------------------------
# The helpers are the contract, and the tables aren't. Each one that replaces
# rows reads and checks everything it was given before its first write, so a
# bad row or a generator that fails leaves the stored rows alone. None means
# "the source didn't answer" and keeps the rows. docs/collectors.md lists what
# an empty list does in each.

@contextmanager
def _whole(conn: sqlite3.Connection) -> Iterator[None]:
    """All of a helper's writes, or none: a collector that catches the error
    goes on, and commits."""
    if not conn.in_transaction:
        # a savepoint outside a transaction commits when it's released
        conn.execute("BEGIN IMMEDIATE")
    conn.execute("SAVEPOINT helper")
    try:
        yield
    except BaseException:
        # some errors, such as a full disk, end the transaction themselves
        with suppress(sqlite3.Error):
            conn.execute("ROLLBACK TO helper")
            conn.execute("RELEASE helper")
        raise
    conn.execute("RELEASE helper")


def _listed(what: str, rows: Any) -> list | None:
    """`rows` as a list, read to its end; None stays None. A string or a
    mapping iterates too, over its characters or keys, so both are refused."""
    if rows is None:
        return None
    if isinstance(rows, (str, bytes, bytearray, Mapping)) or not isinstance(rows, Iterable):
        raise TypeError(f"{what} must be a list, or None when the source didn't answer, "
                        f"not {type(rows).__name__}")
    return list(rows)


def _tuples(what: str, rows: Any, least: int, most: int | None = None) -> list[tuple] | None:
    """`rows` as a list of tuples of `least` to `most` items."""
    listed = _listed(what, rows)
    if listed is None:
        return None
    most = least if most is None else most
    for r in listed:
        if not isinstance(r, (tuple, list)) or not least <= len(r) <= most:
            size = str(least) if least == most else f"{least} to {most}"
            raise TypeError(f"each of {what} must be a tuple of {size} items")
    return [tuple(r) for r in listed]


def _dicts(what: str, rows: Any, required: tuple[str, ...],
           optional: tuple[str, ...]) -> list[dict] | None:
    """`rows` as a list of dicts with these fields. A field that the helper
    doesn't know is refused: it would otherwise be lost without a word."""
    listed = _listed(what, rows)
    if listed is None:
        return None
    for r in listed:
        if not isinstance(r, Mapping):
            raise TypeError(f"each of {what} must be a dict, not {type(r).__name__}")
        if unknown := sorted(str(k) for k in r if k not in (*required, *optional)):
            raise ValueError(f"{what} has no field {unknown[0]!r}; it has "
                             f"{', '.join((*required, *optional))}")
        for k in required:
            _name(f"{what}: {k}", r.get(k))
    return [dict(r) for r in listed]


def _name(what: str, value: Any) -> str:
    """A name or an address that a row can't be without."""
    if not isinstance(value, str) or not value:
        raise TypeError(f"{what} must be text that isn't empty, not {value!r:.40}")
    return _storable(what, value)


def _storable(what: str, value: Any) -> Any:
    """SQLite takes no half of a surrogate pair, and no number over 64 bits."""
    if isinstance(value, str):
        if not value.isascii() and value.encode("utf-8", "replace").decode() != value:
            raise ValueError(f"{what} isn't valid UTF-8 text")
    elif isinstance(value, int) and not -2 ** 63 <= value < 2 ** 63:
        raise ValueError(f"{what} is too large a number")
    return value


def _names_in(what: str, names: Any) -> set[str] | None:
    listed = _listed(what, names)
    return None if listed is None else {_name(f"each of {what}", n) for n in listed}


def _text(what: str, value: Any) -> Any:
    """Text to show, or None. A number is stored as it is written."""
    if value is None or isinstance(value, (str, int, float)):
        return _storable(what, value)
    raise TypeError(f"{what} must be text or None, not {type(value).__name__}")


def _unread(names: Any) -> set[str]:
    """None could mean "none" or "all", and one of them deletes rows."""
    if names is None:
        raise TypeError("unread must be a list of names, not None. Pass rows=None when the "
                        "source couldn't read any")
    return _names_in("unread", names) or set()


def _vid(what: str, value: Any, source: str, least: int = 1) -> int:
    """A VLAN number: 1 to 4095, or from 0 where that means "unknown". A
    built-in source's own number stays what it always was: phpIPAM can be set
    to allow higher ones."""
    from . import source_kinds

    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{what} must be a whole number, not {value!r:.40}")
    if not least <= value <= 4095 and source not in source_kinds.built_in():
        raise ValueError(f"{what} must be from {least} to 4095, not {value!r:.40}")
    return _storable(what, value)


def _network(what: str, value: Any, source: str) -> str:
    """A network in its compressed form. phpIPAM's stays as it's typed there."""
    from . import source_kinds

    text = _name(what, value)
    if source in source_kinds.built_in():
        return text
    try:
        if "/" in text:
            return str(ipaddress.ip_network(text.strip(), strict=False))
    except ValueError:
        pass
    raise ValueError(f"{what} must be a network such as 192.0.2.0/24, not {value!r:.60}")


def _address(what: str, value: Any, source: str) -> str:
    """An address without a prefix, in its compressed form. phpIPAM's stays as
    it's typed there."""
    from . import source_kinds

    text = _name(what, value)
    if source in source_kinds.built_in():
        return text.split("/", 1)[0].strip()
    try:
        return str(ipaddress.ip_interface(text.strip()).ip)
    except ValueError:
        raise ValueError(f"{what} must be an IP address, not {value!r:.60}") from None


def _namer(conn: sqlite3.Connection) -> Callable[[str], set[str]]:
    """A function that gives every name that a device's rows can be under:
    normalize moves them from the collector's own name to the one it stores
    the device by."""
    from .normalize import canonical_name, stored_name_resolver

    resolve = stored_name_resolver(conn)
    return lambda name: {name, canonical_name(name), resolve(name)}


def _stored_names(conn: sqlite3.Connection, names: Iterable[str]) -> set[str]:
    names = set(names)
    return set().union(*map(_namer(conn), names)) if names else names


def _gone_sources(conn: sqlite3.Connection, source: str) -> tuple[str, ...]:
    """The other sources that patchbay knows and that someone removed, renamed,
    or turned off, as of the last poll. Nobody else would ever release their
    rows. One that this poll is the first to find is there. A plugin that doesn't work now (BROKEN_SOURCES) isn't gone: it finds
    its rows when it works again. Never one of patchbay's own words for a
    source, such as `trunk`, and none before a poll has stored its list. A
    built-in source never takes a row over from another built-in one, as
    before #643."""
    from . import source_kinds

    configured = saved_configured_sources(conn)
    if configured is None:
        return ()
    try:
        broken = json.loads(get_state(conn, BROKEN_SOURCES) or "[]")
    except ValueError:
        return ()
    built_in = source_kinds.built_in()
    return tuple(sorted(set(source_kinds.read(conn).sources) - set(configured) - {source}
                        - _PRESENT.get()
                        - set(broken) - (set(built_in) if source in built_in else set())))


def _take_over(conn: sqlite3.Connection, table: str, key: tuple[str, ...],
               gone: tuple[str, ...], rows: list[dict]) -> None:
    """Delete the gone sources' rows that `rows` replace. The conflict clause
    of an INSERT can't see one whose device has another name now: normalize
    stored it as `fw1`, and the new source says `fw1.example.net`."""
    if not gone or not rows:
        return
    held = conn.execute(f"SELECT rowid, {', '.join(key)} FROM {table} "
                        f"WHERE source IN ({','.join('?' * len(gone))})", gone).fetchall()
    if not held:
        return
    names = functools.cache(_namer(conn))
    rest = [k for k in key if k != "device"]
    new = {(d, *(r[k] for k in rest)) for r in rows for d in names(r["device"])}
    at = [1 + key.index(k) for k in rest]
    conn.executemany(f"DELETE FROM {table} WHERE rowid = ?", [
        (h[0],) for h in held
        if any((d, *(h[i] for i in at)) in new for d in names(h[1 + key.index("device")]))])


def _replace(conn: sqlite3.Connection, table: str, key: tuple[str, ...], source: str,
             rows: Iterable[dict], unread: Iterable[str] = (),
             shared_with: Iterable[str] = ()) -> int:
    """Swap `source`'s rows of `table` for `rows`, except those of the
    `unread` devices. Where `key` doesn't hold the source, two sources can
    claim one row: the first one keeps it until it drops it or is gone
    (_gone_sources), and the next poll of the other then writes it. A row of
    one of `shared_with` takes the new values and keeps its owner."""
    rows = [{**r, "source": source} for r in rows]
    with _whole(conn):
        keep = sorted(_stored_names(conn, unread))
        conn.execute(f"DELETE FROM {table} WHERE source = ?"
                     + (f" AND device NOT IN ({','.join('?' * len(keep))})" if keep else ""),
                     (source, *keep))
        if not rows:
            return 0
        cols = list(rows[0])
        gone = _gone_sources(conn, source)
        if "device" in key and "source" not in key:
            _take_over(conn, table, key, gone, rows)
        shared = tuple(sorted(set(shared_with) - {source}))
        owner = (f"CASE WHEN {table}.source IN ({','.join('?' * len(shared))}) "
                 f"THEN {table}.source ELSE excluded.source END" if shared else "excluded.source")
        sets = ", ".join(f"{c} = " + (owner if c == "source" else f"excluded.{c}")
                         for c in cols if c not in key)
        writable = (source, *shared, *gone)
        conn.executemany(
            f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
            f"ON CONFLICT({', '.join(key)}) DO UPDATE SET {sets or 'source = excluded.source'} "
            f"WHERE {table}.source IN ({','.join('?' * len(writable))})",
            [(*r.values(), *shared, *writable) for r in rows])
    return len(rows)


# --- VLANs --------------------------------------------------------------------

# {VLAN number: the address manager that its name is from}. `vlans.source` is
# whoever found the VLAN first, often a switch (#643)
VLAN_NAMES = "vlan_names"


def save_vlans(conn: sqlite3.Connection, *, source: str,
               rows: Iterable[tuple] | None) -> int:
    """Record the (VLAN number, name) rows that `source` knows. The name may
    be None. An address manager's name wins over any other source's. Of two
    address managers, the first one that names a VLAN keeps the name until it
    drops the VLAN or is gone. Every other source only fills in a missing name.
    A VLAN that `source` was the first to report goes when it isn't in `rows`,
    unless a device, a port, or a VM's adapter still has it, so save those
    first. None changes nothing. Never commits."""
    from . import source_kinds

    _source(source)
    listed = _tuples("rows", rows, 2)
    if listed is None:
        return 0
    found = [(_vid("a VLAN number", vid, source), _text("a VLAN's name", name))
             for vid, name in listed]
    with _whole(conn):
        kinds, gone = _kinds(conn), _gone_sources(conn, source)
        fills = _names_held(conn, source, found, kinds, gone) \
            if kinds.kind(source) == source_kinds.IPAM else {vid for vid, _ in found}
        conn.executemany(
            "INSERT INTO vlans (vid, name, source, last_seen) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(vid) DO UPDATE SET last_seen = excluded.last_seen, "
            "name = CASE WHEN ? THEN COALESCE(vlans.name, excluded.name) "
            "ELSE COALESCE(excluded.name, vlans.name) END, "
            f"source = CASE WHEN vlans.source IN ({','.join('?' * len(gone))}) "
            "THEN excluded.source ELSE vlans.source END",
            [(vid, n, source, now(), vid in fills, *gone) for vid, n in found])
        vids = sorted({vid for vid, _ in found})
        conn.execute(
            f"DELETE FROM vlans WHERE source = ? AND vid NOT IN ({','.join('?' * len(vids))}) "
            "AND vid NOT IN (SELECT vid FROM device_vlans) "
            "AND vid NOT IN (SELECT vid FROM port_vlans) "
            "AND vid NOT IN (SELECT vid FROM vnic_vlans)", (source, *vids))
    return len(found)


def _names_held(conn: sqlite3.Connection, source: str, found: list[tuple], kinds: Any,
                gone: tuple[str, ...]) -> set[int]:
    """The VLANs of `found` whose names are another address manager's, after
    recording which ones are `source`'s."""
    from . import source_kinds

    others = {s.name for s in kinds.of(source_kinds.IPAM)} - {source, *gone}
    try:
        stored = json.loads(get_state(conn, VLAN_NAMES) or "{}")
    except ValueError:
        stored = {}
    held = {int(v): s for v, s in stored.items() if s in others}
    # a VLAN that another one found is its own, also before it named it here
    first = {r[0]: r[1] for r in conn.execute("SELECT vid, source FROM vlans") if r[1] in others}
    taken = {vid for vid, _ in found if vid in held or vid in first}
    mine = {vid: source for vid, name in found if name and vid not in taken}
    new = {str(v): s for v, s in sorted({**held, **mine}.items())}
    if new != stored:
        set_state(conn, VLAN_NAMES, json.dumps(new))
    return taken


def save_device_vlans(conn: sqlite3.Connection, *, source: str,
                      rows: Iterable[tuple] | None, unread: Iterable[str] = ()) -> int:
    """Replace the (device, VLAN number) rows of `source`: which devices carry
    a VLAN, when it can't say on which ports. The rows of the devices in
    `unread`, which it couldn't read this time, stay. None keeps every row,
    and an empty list removes them all. Never commits."""
    _source(source)
    listed, skip = _tuples("rows", rows, 2), _unread(unread)
    if listed is None:
        return 0
    found = dict.fromkeys((_name("a device", d), _vid("a VLAN number", v, source)) for d, v in listed)
    return _replace(conn, "device_vlans", ("device", "vid"), source,
                    [{"device": d, "vid": v} for d, v in found], skip)


def save_port_vlans(conn: sqlite3.Connection, *, source: str,
                    rows: Iterable[tuple] | None, unread: Iterable[str] = ()) -> int:
    """Replace the (device, interface, VLAN number, tagged) rows of `source`:
    the VLANs of each port. `tagged` is optional and False without it.
    `unread`, None, and an empty list are as in save_device_vlans."""
    _source(source)
    listed, skip = _tuples("rows", rows, 3, 4), _unread(unread)
    if listed is None:
        return 0
    found: dict[tuple, bool] = {}
    for device, interface, vid, *rest in listed:
        if rest and not isinstance(rest[0], (bool, int)):
            raise TypeError(f"tagged must be True or False, not {rest[0]!r:.40}")
        found.setdefault((_name("a device", device), _name("an interface", interface),
                          _vid("a VLAN number", vid, source)), bool(rest and rest[0]))
    return _replace(conn, "port_vlans", ("device", "interface", "vid"), source,
                    [{"device": d, "interface": i, "vid": v, "tagged": int(tagged)}
                     for (d, i, v), tagged in found.items()], skip)


# what a port can be beside a member of VLANs; the port_roles comment in the
# schema says what each one means
PORT_ROLES = ("monitor-dst", "monitor-src", "routed", "no-vlan", "lag-member", "stacking",
              "vlans-hidden")


def save_port_roles(conn: sqlite3.Connection, *, source: str,
                    rows: Iterable[tuple] | None, unread: Iterable[str] = ()) -> int:
    """Replace the (device, interface, role, detail) rows of `source`: its
    ports with a special purpose. `role` is one of PORT_ROLES, and `detail`,
    a few words for the pages, is optional. `unread`, None, and an empty list
    are as in save_device_vlans."""
    _source(source)
    listed, skip = _tuples("rows", rows, 3, 4), _unread(unread)
    if listed is None:
        return 0
    found: dict[tuple, Any] = {}
    for device, interface, role, *rest in listed:
        if role not in PORT_ROLES:
            raise ValueError(f"unknown port role {role!r:.40}; it's one of "
                             f"{', '.join(PORT_ROLES)}")
        found[_name("a device", device), _name("an interface", interface), role] = (
            _text("detail", rest[0]) if rest else None)
    return _replace(conn, "port_roles", ("device", "interface", "role"), source,
                    [{"device": d, "interface": i, "role": r, "detail": detail}
                     for (d, i, r), detail in found.items()], skip)


def save_adapter_vlans(conn: sqlite3.Connection, *, source: str,
                       rows: Iterable[tuple] | None) -> int:
    """Replace the (MAC, VLAN number, network) rows of `source`, a hypervisor:
    the VLAN that each VM's or host's virtual adapter is in. `network`, the
    port group's or bridge's name, is optional. 4095 means that the guest tags
    its own traffic. Leave out an adapter without a VLAN. None keeps every row,
    and an empty list removes them all. Never commits."""
    _source(source)
    listed = _tuples("rows", rows, 2, 3)
    if listed is None:
        return 0
    found: dict[str, tuple] = {}
    for mac, vid, *rest in listed:
        mac = _padded_mac(_name("a MAC", mac))
        found.pop(mac, None)
        found[mac] = (_vid("a VLAN number", vid, source),
                      _text("a network's name", rest[0]) if rest else None)
    return _replace(conn, "vnic_vlans", ("mac",), source,
                    [{"mac": m, "vid": v, "portgroup": n} for m, (v, n) in found.items()])


# --- MAC tables ---------------------------------------------------------------

def save_mac_table(conn: sqlite3.Connection, *, source: str,
                   rows: Iterable[dict] | None, unread: Iterable[str] = ()) -> int:
    """Replace the MAC-table entries of `source`: which switch port learned
    each MAC. A row has `device`, `interface`, and `mac`, and optionally `vlan`
    (the VLAN it was learned in, 0 for unknown), `seen_at` (UTC, ISO 8601, when
    the source last saw the entry), and `aged` (True for one that the switch
    no longer has and the source keeps). `unread`, None, and an empty list are
    as in save_device_vlans. Never commits."""
    _source(source)
    listed = _dicts("rows", rows, ("device", "interface", "mac"), ("vlan", "seen_at", "aged"))
    skip = _unread(unread)
    if listed is None:
        return 0
    found: dict[tuple, dict] = {}
    for r in listed:
        row = {"device": r["device"], "interface": r["interface"], "mac": _padded_mac(r["mac"]),
               "vlan": _vid("vlan", r.get("vlan") or 0, source, 0),
               "seen_at": _text("seen_at", r.get("seen_at")), "aged": int(bool(r.get("aged")))}
        found.setdefault((row["device"], row["interface"], row["mac"], row["vlan"]), row)
    return _replace(conn, "fdb", ("device", "interface", "mac", "source", "vlan"), source,
                    found.values(), skip)


# --- gateways, routes, tunnels ------------------------------------------------

def save_gateways(conn: sqlite3.Connection, *, source: str,
                  rows: Iterable[dict] | None) -> int:
    """Replace the gateways of `source`, a firewall or router. A row has
    `name`, and optionally `address`, `status`, `loss`, and `delay`, as text.
    `down` and `offline` raise an alert, as a `loss` over the threshold does;
    GATEWAY_UNMONITORED and GATEWAY_FORCED_DOWN don't. None keeps the rows, and
    an empty list removes them. Never commits."""
    from . import source_kinds

    _source(source)
    fields = ("address", "status", "loss", "delay")
    listed = _dicts("rows", rows, ("name",), fields)
    if listed is None:
        return 0
    found = {r["name"]: {"name": r["name"], **{f: _text(f, r.get(f)) for f in fields},
                         "last_seen": now()} for r in listed}
    # two built-in firewalls with one gateway name: the last one polled gives
    # the values, as before #643
    built_in = source_kinds.built_in()
    return _replace(conn, "gateways", ("name",), source, found.values(),
                    shared_with=built_in if source in built_in else ())


def save_routes(conn: sqlite3.Connection, *, source: str,
                rows: Iterable[dict] | None, unread: Iterable[str] = ()) -> int:
    """Replace the routes of `source`. A row has `device` (the router) and
    `destination` (a network, or `default`), and optionally `gateway`,
    `interface`, `proto` (`ipv4` or `ipv6`, worked out from the destination
    without it, so a `default` needs one), and `flags`, where the letters `B`
    and `R` mark a route that discards its traffic. `unread`, None, and an
    empty list are as in save_device_vlans. Never commits."""
    _source(source)
    listed = _dicts("rows", rows, ("device", "destination"),
                    ("gateway", "interface", "proto", "flags"))
    skip = _unread(unread)
    if listed is None:
        return 0
    found: dict[tuple, dict] = {}
    for r in listed:
        dest, proto = r["destination"], _text("proto", r.get("proto"))
        if not proto:
            if dest == "default":
                raise ValueError("a default route needs its proto, ipv4 or ipv6")
            proto = "ipv6" if ":" in dest else "ipv4"
        if dest == "default":
            # a default route can't say that a subnet is *reachable*, and its
            # readers skip /0, but it names the WAN's exit interface: the
            # routed view's internet rail
            dest = "0.0.0.0/0" if proto == "ipv4" else "::/0"
        key = (r["device"], dest, proto)
        found.pop(key, None)
        found[key] = {"device": r["device"], "destination": dest,
                      "gateway": _text("gateway", r.get("gateway")),
                      "interface": _text("interface", r.get("interface")), "proto": proto,
                      "flags": _text("flags", r.get("flags")), "last_seen": now()}
    return _replace(conn, "routes", ("device", "destination", "proto"), source,
                    found.values(), skip)


def save_tunnels(conn: sqlite3.Connection, *, device: str, source: str,
                 type_: str, rows: Iterable[dict] | None) -> None:
    """Replace the VPN tunnels of one type on `device`: `wireguard`,
    `openvpn`, `ipsec`, or `vpn`. A row has `name`, and optionally `peer`,
    `interface`, `status`, `last_handshake` (epoch seconds), `detail`, and
    `allowed_ips`. None keeps the rows, because each type's endpoint can be
    refused alone, and an empty list says that there are no tunnels of this
    type. Never pass key material. Never commits."""
    from . import source_kinds

    _source(source)
    _name("type_", type_)
    fields = ("peer", "interface", "status", "last_handshake", "detail", "allowed_ips")
    listed = _dicts("rows", rows, ("name",), fields)
    if listed is None:
        return
    lenient = _lenient(source)
    found = {t["name"]: [_number(f, t.get(f), lenient, time=True) if f == "last_handshake"
                         else _text(f, t.get(f)) for f in fields] for t in listed}
    _name("device", device)
    with _whole(conn):
        names = sorted(_stored_names(conn, [device]))
        conn.execute(f"DELETE FROM tunnels WHERE device IN ({','.join('?' * len(names))}) "
                     "AND source = ? AND type = ?", (*names, source, type_))
        gone = _gone_sources(conn, source)
        _take_over(conn, "tunnels", ("device", "type", "name"), gone,
                   [{"device": device, "type": type_, "name": n} for n in found])
        # as in _replace. Between two built-in firewalls the last one polled
        # wins, as before #643
        built_in = source_kinds.built_in()
        mine = (source, *gone, *(built_in if source in built_in else ()))
        conn.executemany(
            f"INSERT INTO tunnels (device, type, name, {', '.join(fields)}, source, last_seen) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(device, type, name) DO UPDATE SET "
            + ", ".join(f"{f} = excluded.{f}" for f in (*fields, "source", "last_seen"))
            + f" WHERE tunnels.source IN ({','.join('?' * len(mine))})",
            [(device, type_, name, *values, source, now(), *mine)
             for name, values in found.items()])


# --- documented networks ------------------------------------------------------

def save_subnets(conn: sqlite3.Connection, *, source: str,
                 rows: Iterable[dict] | None) -> int:
    """Replace the networks of `source`. A row has `cidr`, and optionally
    `description` and `vlan`. A network that two sources know belongs to the
    one whose kind ranks higher, and the other only fills in what that one
    leaves out. None keeps the rows, and an empty list removes them. Never
    commits."""
    _source(source)
    listed = _dicts("rows", rows, ("cidr",), ("description", "vlan"))
    if listed is None:
        return 0
    found = [(_network("cidr", r["cidr"], source), {
        "description": _text("description", r.get("description")),
        "vlan": None if r.get("vlan") is None else _vid("vlan", r["vlan"], source, 0)})
        for r in listed]
    with _whole(conn):
        kinds, gone = _kinds(conn), _gone_sources(conn, source)
        for cidr, fields in found:
            owner = conn.execute("SELECT source FROM subnets WHERE cidr = ?", (cidr,)).fetchone()
            if owner is None or owner[0] in (source, *gone) \
                    or kinds.merge_rank(source) < kinds.merge_rank(owner[0]):
                upsert_subnet(conn, cidr=cidr, source=source, **fields)
            else:
                conn.execute("UPDATE subnets SET description = COALESCE(description, ?), "
                             "vlan = COALESCE(vlan, ?) WHERE cidr = ?", (*fields.values(), cidr))
        cidrs = sorted({cidr for cidr, _ in found})
        conn.execute("DELETE FROM subnets WHERE source = ? "
                     f"AND cidr NOT IN ({','.join('?' * len(cidrs))})", (source, *cidrs))
    return len(listed)


IPAM_STATES = ("offline", "used", "reserved", "dhcp")


def save_ipam_addresses(conn: sqlite3.Connection, *, source: str,
                        rows: Iterable[dict] | None) -> int:
    """Replace the address book of `source`, an address manager: the addresses
    that it documents, which patchbay compares with the ones it sees. A row has
    `ip`, and optionally `hostname`, `mac`, `subnet` (the network's CIDR),
    `description`, and `state`, one of IPAM_STATES. When two sources document
    one address, an address manager's record wins over any other source's, and
    then the kinds' own order decides (source_kinds.KINDS), whichever came
    first. Of two of one kind, the first keeps it until it drops it or is gone.
    Nothing is mixed: the record is one source's, or drift would say that the
    address manager documents a name that a DNS server has.

    A documented name is lent to each client that no other source names. It's
    only a name: this never says that a client is there. None keeps the book,
    and an empty list empties it. Never commits."""
    from . import source_kinds

    # phpIPAM's own ids are for the links into its pages, and not for a plugin
    _source(source)
    ids = ("ipam_id", "ipam_subnet_id", "ipam_section_id")
    text = ("hostname", "description", "state")
    listed = _dicts("rows", rows, ("ip",), (*text, "mac", "subnet", *ids))
    if listed is None:
        return 0
    found: dict[str, dict] = {}
    for r in listed:
        if (state := r.get("state")) is not None and state not in IPAM_STATES:
            raise ValueError(f"unknown state {state!r:.40}; it's one of {', '.join(IPAM_STATES)}")
        mac = _text("mac", r.get("mac")) or None
        ip, subnet = _address("ip", r["ip"], source), _text("subnet", r.get("subnet"))
        found.pop(ip, None)     # its last row counts
        found[ip] = {"ip": ip, **{f: _text(f, r.get(f)) or None for f in text},
                     "mac": _documented_mac(mac) if isinstance(mac, str) else mac,
                     "subnet_cidr": subnet and _network("subnet", subnet, source),
                     "last_seen": now(), **{f: _number(f, r.get(f), _lenient(source)) for f in ids}}
    # with the rows of an address manager that is gone: nobody updates them, and
    # this book takes its place. NULL is a row from before the column
    with _whole(conn):
        others = _gone_sources(conn, source)
        conn.execute("DELETE FROM ipam_addresses WHERE source IS NULL OR "
                     f"source IN ({','.join('?' * (1 + len(others)))})", (source, *others))
        kinds = _kinds(conn)

        def rank(name: str) -> tuple[bool, int]:
            kind = kinds.kind(name)
            return kind != source_kinds.IPAM, source_kinds.KINDS.index(kind)

        weaker = [r[0] for r in conn.execute("SELECT DISTINCT source FROM ipam_addresses")
                  if rank(source) < rank(r[0])]
        conn.executemany("DELETE FROM ipam_addresses WHERE ip = ? AND source = ?",
                         [(ip, other) for other in weaker for ip in found])
        _replace(conn, "ipam_addresses", ("ip",), source, found.values())
        _lend_hostnames(conn)
    return len(found)


def _documented_mac(text: str) -> str | None:
    """A MAC that a person typed, in patchbay's form (#281). Anything that
    isn't one stays as it is, and so does a placeholder (all zeros)."""
    from .normalize import real_mac

    text = text.strip()
    digits = re.sub("[:.-]", "", text)
    if re.fullmatch("[0-9A-Fa-f]{12}", digits) and (m := real_mac(digits)):
        return ":".join(m[i:i + 2] for i in range(0, 12, 2))
    return text or None


def _lend_hostnames(conn: sqlite3.Connection) -> None:
    """Lend each documented name to the endpoints that some real observer
    (ARP, FDB, the controller) already saw. Documentation contributes
    identity, never liveness: writing whole endpoint rows here re-stamped
    last_seen every poll, so documented-but-gone hosts never aged out and
    stale device attribution never cleared. A lent name is marked and lent
    afresh every poll (#215): lent once and kept, it outlived a rename or
    removal in IPAM and an address change, and pages and find showed it for
    good. A name an observer reports clears the mark (upsert_endpoint), so
    IPAM never replaces it."""
    conn.execute("UPDATE endpoints SET hostname = NULL, hostname_lent = 0 "
                 "WHERE hostname_lent = 1")
    # The exact address is the stronger match — one NIC can carry several
    # documented addresses (a trunked storage box with a VLAN interface per
    # network), and matching by MAC alone handed the wrong row's name to
    # whichever address came first — so it goes first; MAC only fills what
    # is left.
    conn.execute(
        "UPDATE endpoints SET hostname_lent = 1, hostname = ("
        "  SELECT a.hostname FROM ipam_addresses a "
        "  WHERE a.ip = endpoints.ip AND a.hostname IS NOT NULL) "
        "WHERE hostname IS NULL AND ip IN "
        "  (SELECT ip FROM ipam_addresses WHERE hostname IS NOT NULL)")
    conn.execute(
        "UPDATE endpoints SET hostname_lent = 1, hostname = ("
        "  SELECT a.hostname FROM ipam_addresses a "
        "  WHERE a.mac = endpoints.mac AND a.hostname IS NOT NULL "
        "  ORDER BY a.ip LIMIT 1) "
        "WHERE hostname IS NULL AND mac IN "
        "  (SELECT mac FROM ipam_addresses "
        "   WHERE mac IS NOT NULL AND hostname IS NOT NULL)")


# --- config history -----------------------------------------------------------

def save_config(conn: sqlite3.Connection, *, source: str, device: str, document: Any,
                keep: int | None, message: str | None = None, author: str | None = None,
                secrets: Iterable[str] = ()) -> bool:
    """Add a device's config to its history if it changed, and return whether
    it did. `document` is structured data: a dict, a list, or text that holds a
    JSON object or array. Any other text raises TypeError: parse it first. Its
    secrets become keyed stamps before anything is stored, so a changed secret
    shows as a change without its value (config_document.py). `secrets` names
    more fields that hold one, such as `pin`. Leave out what changes on its own,
    such as a counter or a time. The order of an object's keys doesn't count.

    `keep` is `settings.config_keep`: how many revisions of this device's
    config from this source stay. `message` and `author` describe the change,
    if the source knows. None, and an empty document, mean that the source
    couldn't read the config: nothing is stored. Never commits."""
    _source(source)
    _name("device", device)
    if keep is not None and (isinstance(keep, bool) or not isinstance(keep, int) or keep < 0):
        raise TypeError(f"keep must be settings.config_keep, not {keep!r:.40}")
    for what, value in (("message", message), ("author", author)):
        if value is not None and not isinstance(value, str):
            raise TypeError(f"{what} must be text or None, not {type(value).__name__}")
    more = sorted(_names_in("secrets", secrets) or ())
    data = config_document.read(document)
    if not data:
        return False
    key, mask = redaction_key(conn), _MASK.get()
    return store_revision(
        conn, source=source, device=device, text=config_document.prepare(data, key, more, mask),
        keep=keep, **{what: config_document.prepare_text(value, key, more, mask) if value else None
                      for what, value in (("message", message), ("author", author))})


def store_revision(conn: sqlite3.Connection, *, source: str, device: str, text: str,
                   keep: int | None, message: str | None, author: str | None) -> bool:
    """Store a text that is redacted already, unless it's the last one that
    `source` stored for the device, and trim to the newest `keep` (0 =
    unlimited, None = trim nothing). No part of the contract: save_config
    redacts first, and OPNsense's collector does by its own rules."""
    sha = hashlib.sha256(text.encode()).hexdigest()
    names = sorted(_stored_names(conn, [device]))
    held = [(r[0], r[1]) for r in conn.execute(
        f"SELECT id, sha FROM config_revisions WHERE device IN ({','.join('?' * len(names))}) "
        "AND COALESCE(source, ?) = ? ORDER BY fetched_at DESC, id DESC",
        (*names, FIRST_WRITERS["config_revisions"], source))]
    if held and held[0][1] == sha:
        return False
    with _whole(conn):
        conn.execute(
            "INSERT INTO config_revisions (device, fetched_at, sha, message, author, text, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)", (device, now(), sha, message, author, text, source))
        if keep:
            conn.executemany("DELETE FROM config_revisions WHERE id = ?",
                             [(rid,) for rid, _ in held[keep - 1:]])
    return True


# --- what a source no longer lists --------------------------------------------

def retire_devices(conn: sqlite3.Connection, *, source: str, keep: Iterable[str] | None,
                   roles: Iterable[str] | None = None) -> list[str]:
    """Delete the devices of `source` that aren't in `keep`, the names that it
    lists now, with their ports, links, and pass-throughs. `roles` limits this
    to devices with one of those roles, for a source that lists its hosts and
    its VMs apart. The clients of an access point that goes keep their names
    and addresses. Call it before you write this poll's links, which bring back
    a link that something still reports. A record that a stronger source owns
    is that source's to retire. Returns the names of the deleted devices.

    Neither None nor an empty `keep` deletes anything: a source that fails can
    answer with an empty list, and a device takes its ports, places, and
    history with it. So the last device of a source stays. A `keep` that matches
    none of the source's own devices is refused: its names are probably wrong, and
    every device would go. Save the devices first. A built-in source can match
    any device, because LibreNMS can own every AP that UniFi lists. Never commits."""
    from . import source_kinds

    _source(source)
    names, only = _names_in("keep", keep), _names_in("roles", roles)
    if not names:
        return []
    known = _stored_names(conn, names)
    stored = [(r[0], r[1]) for r in conn.execute("SELECT name, source FROM devices")]
    counts = {source} if source not in source_kinds.built_in() else {s for _, s in stored}
    if any(s == source for _, s in stored) and not any(
            n in known and s in counts for n, s in stored):
        raise ValueError("no name in keep is one of your stored devices, so all of them would go. "
                         "Call upsert_device first, with the same names")
    return drop_devices(conn, source=source, known=known, roles=only)


def retire_interfaces(conn: sqlite3.Connection, *, source: str, device: str, prefix: str,
                      keep: Iterable[str] | None) -> list[str]:
    """Delete the ports of `device` whose names start with `prefix` and that
    aren't in `keep`, with the links that `source` reported on them. patchbay
    doesn't record who named a port, so `prefix` says which names are yours,
    such as `Network adapter `. One that ends in a digit names a whole number:
    `eth1` is no prefix of `eth10`. A port that LibreNMS reports too stays. None
    deletes nothing, and an empty list deletes every port with the prefix.
    Returns the names of the deleted ports. Never commits."""
    from .normalize import canonical_name

    _source(source)
    names = _names_in("keep", keep)
    _name("prefix", prefix)
    devices = dict.fromkeys((_name("device", device), canonical_name(device)))
    if names is None:
        return []
    mine = re.compile(re.escape(prefix) + (r"(?!\d)" if prefix[-1].isdigit() else ""))
    gone = []
    with _whole(conn):
        for dev in devices:
            for r in conn.execute(
                    "SELECT i.id, i.name FROM interfaces i JOIN devices d ON d.id = i.device_id "
                    "WHERE d.name = ? AND i.librenms_seen IS NULL", (dev,)).fetchall():
                if mine.match(r[1]) and r[1] not in names:
                    conn.execute("DELETE FROM interfaces WHERE id = ?", (r[0],))
                    gone.append(r[1])
        conn.executemany(
            "DELETE FROM links WHERE source = ? AND ((a_device = ? AND a_interface = ?) "
            "OR (b_device = ? AND b_interface = ?))",
            [(source, dev, port, dev, port) for dev in devices for port in gone])
    return sorted(set(gone))


# what each source's controller said at its last retire_clients, in app_state:
# "on" maps each connected MAC to the (device, SSID) it put it on, or None when
# it named no access point; "left" holds places that the source gave and that
# may still need clearing: the client is unlisted while another source lists
# it, or listed with no access point (#657).
# endpoints can't say it: its `source` is whichever wrote the row last
_WIFI = "wifi_clients:"


def _wifi_records(conn: sqlite3.Connection) -> dict[str, dict]:
    out = {}
    for r in conn.execute("SELECT key, value FROM app_state WHERE key LIKE ?", (_WIFI + "%",)):
        try:
            record = json.loads(r[1])
            out[r[0][len(_WIFI):]] = {"at": float(record["at"]), "on": dict(record["on"]),
                                      "left": dict(record["left"])}
        except (ValueError, TypeError, KeyError):
            continue
    return out


# whether a source has written each MAC with no device since its last
# retire_clients: such a row keeps a place that the source didn't give
_UNPLACED: ContextVar[dict[tuple[str, str], bool] | None] = ContextVar(
    "patchbay_unplaced", default=None)


def _unplaced() -> dict[tuple[str, str], bool]:
    found = _UNPLACED.get()
    if found is None:
        found = {}
        _UNPLACED.set(found)
    return found


def _listing_age_limit(conn: sqlite3.Connection) -> float:
    """How long another source's client list counts: EVIDENCE_TTL, or two poll
    intervals when those are longer."""
    from . import settings_store
    from .config import POLL_INTERVAL_DEFAULT
    from .normalize import EVIDENCE_TTL

    try:
        interval = float(settings_store.read(conn).doc.get("poll_interval",
                                                           POLL_INTERVAL_DEFAULT))
    except settings_store.DeclarationReadError:
        interval = POLL_INTERVAL_DEFAULT
    return max(EVIDENCE_TTL, 2 * interval)


def _wired(conn: sqlite3.Connection, mac: str, device: str, interface: str | None) -> bool:
    """Whether this place is a port, not a wireless network."""
    return interface == "?" or conn.execute(
        "SELECT 1 FROM fdb WHERE device = ? AND interface = ? AND lower(mac) = ? UNION ALL "
        "SELECT 1 FROM interfaces i JOIN devices d ON d.id = i.device_id "
        "WHERE d.name = ? AND i.name = ?",
        (device, interface, mac, device, interface)).fetchone() is not None


def wifi_off_aps(conn: sqlite3.Connection) -> dict[str, str]:
    """The wireless clients whose Wi-Fi is in a device that isn't an access
    point, such as a router with Wi-Fi: each MAC as `endpoints` has it, and
    the device. The controllers' latest lists say that they are wireless,
    because the device's role doesn't."""
    listed = {m for r in _wifi_records(conn).values() for m, place in r["on"].items() if place}
    return {r["mac"]: r["device"] for r in conn.execute(
                "SELECT e.mac, e.device, e.interface FROM endpoints e JOIN devices d "
                "ON d.name = e.device WHERE COALESCE(d.role, '') != 'ap'").fetchall()
            if (mac := _padded_mac(r["mac"])) in listed
            and not _wired(conn, mac, r["device"], r["interface"])} if listed else {}


def retire_clients(conn: sqlite3.Connection, *, source: str,
                   keep: Iterable[str] | None) -> int:
    """Take each wireless client that left off its access point. `keep` is the
    MACs of the wireless clients connected to this source now. Call it after you
    write them. A client that isn't in `keep` leaves the access points of
    `source`, and also the place where `source` last listed it, whatever that
    device's name, role, or owner, unless it has moved since: a port of a switch
    is never such a place. A client that another source listed on an access
    point in the last EVIDENCE_TTL, or two poll intervals if longer, stays. It keeps its name and address: it can be on a
    wire now, or asleep. None changes nothing, and an empty list says that no
    client is connected. Returns how many it took off. Never commits."""
    _source(source)
    macs = _names_in("keep", keep)
    if macs is None:
        return 0
    macs = {_padded_mac(m) for m in macs}
    at, row_of = {}, {}
    for r in conn.execute("SELECT mac, device, interface FROM endpoints "
                          "WHERE device IS NOT NULL"):
        mac = _padded_mac(r[0])
        at[mac], row_of[mac] = (r[1], r[2]), r[0]
    records = _wifi_records(conn)
    before = records.pop(source, {"on": {}, "left": {}})
    limit = _listing_age_limit(conn)
    # a time ahead of the clock is no recent one: the clock was set back since
    elsewhere = {m for r in records.values() if 0 <= now() - r["at"] <= limit
                 for m, place in r["on"].items() if place}
    unplaced = _unplaced()
    blank = {m for m in macs if unplaced.get((source, m))}
    for seen in [s for s in unplaced if s[0] == source]:
        del unplaced[seen]
    own = {r[0] for r in conn.execute(
        "SELECT name FROM devices WHERE source = ? AND role = 'ap'", (source,))}
    gone = {m for m, (device, _) in at.items()
            if device in own and m not in macs and m not in elsewhere}
    names = functools.cache(_namer(conn))
    given = {m: p for part in ("left", "on") for m, p in before[part].items() if p}
    # still connected, with no access point named: remember where this source
    # had put it, for when it leaves
    left = {m: given[m] for m in blank if m in given}
    for mac, place in given.items():
        if mac in macs or mac not in at:
            continue
        device, interface = at[mac]
        if interface != place[1] or device not in names(place[0]) \
                or _wired(conn, mac, device, interface):
            continue        # it has been placed somewhere else since
        if mac in elsewhere:
            left[mac] = place
        else:
            gone.add(mac)
    with _whole(conn):
        conn.executemany("UPDATE endpoints SET device = NULL, interface = NULL WHERE mac = ?",
                         [(row_of[m],) for m in sorted(gone)])
        set_state(conn, _WIFI + source, json.dumps(
            {"at": now(), "on": {m: None if m in blank else at.get(m) for m in sorted(macs)},
             "left": left}))
    return len(gone)


# a device with one of these roles that is also a VM has a source of its own
_OWN_ROLES = frozenset({"firewall", "switch", "router", "ap", "hypervisor"})


def upsert_vm(conn: sqlite3.Connection, *, name: str, source: str, host: str | None,
              status: str | None = None, **fields: Any) -> int | None:
    """Insert or update a VM that runs on `host`, and return its device id for
    upsert_interface. A VM can be a device that another source reports, such as
    a firewall. Its record is then left to that source: this sets only where it
    runs, and its status if you pass one, and returns None. Write no ports for
    it, and retire the ones from before that source came (retire_interfaces).
    `fields` are DEVICE_FIELDS but `role` and `parent`. Never commits."""
    from .normalize import canonical_name

    _source(source)
    _known("upsert_vm", fields, tuple(f for f in DEVICE_FIELDS if f not in (
        "role", "parent", "status")))
    checked = _values("upsert_vm", {"status": status, **fields}, _DEVICE_NUMBERS, _lenient(source))
    status = checked["status"]
    uncover_roles(conn)     # a VM with a chosen role is still this source's VM
    for n in dict.fromkeys((name, canonical_name(name))):
        found = conn.execute("SELECT name, role FROM devices WHERE name = ?", (n,)).fetchone()
        if found is None:
            continue
        if found[1] not in _OWN_ROLES:
            break
        conn.execute("UPDATE devices SET parent = ? WHERE name = ?", (host, found[0]))
        if status is not None:
            conn.execute("UPDATE devices SET status = ?, last_seen = ? WHERE name = ?",
                         (status, now(), found[0]))
        return None
    return upsert_device(conn, name=name, source=source, role="vm", parent=host,
                         status=status, **fields)


# --- what a source keeps from one poll to the next (#717) ----------------------

# app_state: a source's own value is under this and its name, which no key of
# patchbay's starts with (tests/test_contract_values.py)
SOURCE_STATE = "source_state:"
STATE_MAX = 1_000_000       # bytes of JSON: about 10,000 ports with six counters


def load_state(conn: sqlite3.Connection, *, source: str) -> Any:
    """What `source` saved with save_state at its last good poll, or None."""
    _source(source)
    try:
        return json.loads(get_state(conn, SOURCE_STATE + source) or "null")
    except (ValueError, RecursionError):
        return None


def save_state(conn: sqlite3.Connection, *, source: str, value: Any) -> None:
    """Keep one JSON value for `source` until its next poll, in place of the
    last one: the counters that a rate needs, for example. A poll that fails
    keeps the earlier value, since it's in the poll's transaction. None removes
    it, and so does the first poll after the source is deleted or turned off.
    A dict's keys must be text, because JSON would turn a number into text and
    the next poll wouldn't find it. A value over STATE_MAX raises ValueError.
    Never commits."""
    _source(source)
    if value is None:
        conn.execute("DELETE FROM app_state WHERE key = ?", (SOURCE_STATE + source,))
        return
    try:
        text = json.dumps(value, allow_nan=False, separators=(",", ":"))
    except TypeError as e:
        raise TypeError(f"value must be JSON: {e}") from None
    except (ValueError, RecursionError):
        raise ValueError("value must be JSON: it holds NaN or infinity, itself, or too many "
                         "levels") from None
    todo = [value]
    while todo:
        v = todo.pop()
        if isinstance(v, dict):
            if bad := [k for k in v if not isinstance(k, str)]:
                raise TypeError(f"value's keys must be text, not {bad[0]!r:.40}")
            todo += v.values()
        elif isinstance(v, (list, tuple)):
            todo += v
    if len(text) > STATE_MAX:
        raise ValueError(f"value is {len(text):,} bytes as JSON, and the limit is {STATE_MAX:,}")
    set_state(conn, SOURCE_STATE + source, text)


def _drop_states(conn: sqlite3.Connection, keep: Iterable[str]) -> None:
    """Remove what sources that aren't in `keep` saved. By the sources that
    this poll found, as _gone_sources has it: a broken plugin isn't gone."""
    keep = {SOURCE_STATE + name for name in keep}
    conn.executemany("DELETE FROM app_state WHERE key = ?", [
        (key,) for (key,) in conn.execute(
            "SELECT key FROM app_state WHERE substr(key, 1, ?) = ?",
            (len(SOURCE_STATE), SOURCE_STATE)).fetchall() if key not in keep])


# --- for the built-in collectors alone ----------------------------------------

# stated roles that a worked-out one replaces: a VM or an inferred switch that
# a monitoring source polls as network gear is that gear
WEAK_ROLES = ("vm", "unmanaged-switch")


# app_state: the devices whose role someone chose (chosen_roles.py, #697), each
# with the role and role_guess that patchbay worked out, and whether
# devices.role has the choice now ("on") or that one
CHOSEN_ROLES = "chosen_roles"


def _chosen(conn: sqlite3.Connection) -> dict[str, Any]:
    return json.loads(get_state(conn, CHOSEN_ROLES) or '{"on": false, "was": {}}')


def chosen_devices(conn: sqlite3.Connection) -> dict[str, list]:
    """The devices whose chosen role was in effect after the last normalize, each
    with the role and role_guess that patchbay worked out."""
    return _chosen(conn)["was"]


def uncover_roles(conn: sqlite3.Connection) -> None:
    """Put back the roles that patchbay worked out, for as long as a source is
    written and its records merged. The normalize in the same transaction lays
    the chosen ones over them again (chosen_roles.apply), so no reader sees it."""
    state = _chosen(conn)
    if not state["on"]:
        return
    conn.executemany("UPDATE devices SET role = ?, role_guess = ? WHERE name = ?",
                     [(*was, name) for name, was in state["was"].items()])
    set_state(conn, CHOSEN_ROLES, json.dumps({**state, "on": False}))


def guess_role(conn: sqlite3.Connection, *, names: Iterable[str], role: str | None) -> None:
    """Set the role that a collector worked out for a device, rather than read
    from it (#681). One that a source stated stays, whichever of the two polls
    last. None takes back an earlier guess, and nothing else. `names` is every
    name that the device's rows can be under, so that the merge finds no old
    guess on the stored row."""
    names = sorted(set(names))
    where = f"name IN ({','.join('?' * len(names))})"
    if role is None:
        conn.execute(f"UPDATE devices SET role = NULL, role_guess = NULL "
                     f"WHERE {where} AND role_guess", names)
        return
    conn.execute(f"UPDATE devices SET role = ?, role_guess = 1 WHERE {where} AND "
                 f"(role IS NULL OR role_guess OR role IN ({','.join('?' * len(WEAK_ROLES))}))",
                 (role, *names, *WEAK_ROLES))


def _own_address(stored: str | None) -> str | None:
    """A management address that can tell one device from another, or None: not
    a host name, which a firewall set up by name has, nor one that many share."""
    try:
        a = ipaddress.ip_address((stored or "").split("/", 1)[0])
    except ValueError:
        return None
    return None if a.is_unspecified or a.is_loopback or a.is_link_local else str(a)


def stated_at(conn: sqlite3.Connection, *, guessed: bool = False) -> dict[str, set[str]]:
    """Each management address with the devices there whose role a source
    stated, or with `guessed` also those that patchbay worked out. A VM's or
    an inferred switch's role doesn't count, nor does a record that nothing
    reports now: a firewall's stays after another make took its place and its
    address. A role that someone chose counts as stated, but not for a record of
    LibreNMS's: only LibreNMS's roles are worked out, and two of its devices at
    one address are two boxes behind a port forward."""
    from .attention import DEVICE_STALE_S

    chosen = set() if guessed else {
        name for name, (role, guess) in chosen_devices(conn).items()
        if role is None or guess or role in WEAK_ROLES}
    out: dict[str, set[str]] = {}
    for r in conn.execute(
            f"SELECT name, mgmt_ip, source FROM devices WHERE role IS NOT NULL "
            f"{'' if guessed else 'AND role_guess IS NULL '}"
            f"AND role NOT IN ({','.join('?' * len(WEAK_ROLES))}) "
            f"AND last_seen >= ?", (*WEAK_ROLES, now() - DEVICE_STALE_S)):
        if r[2] == LIBRENMS and r[0] in chosen:
            continue
        if address := _own_address(r[1]):
            out.setdefault(address, set()).add(r[0])
    return out


def shown_elsewhere(stated: Mapping[str, set[str]], mgmt_ip: str | None,
                    names: Iterable[str]) -> set[str]:
    """The device records other than `names` that have the role for this address:
    one box under two names, such as a firewall that its own source calls by its
    address (#681). Records merge by name alone, so with a guessed role the box
    would be on the map, and alert, twice. `stated` is stated_at's answer."""
    return stated.get(_own_address(mgmt_ip) or "", set()) - set(names)


def drop_doubled_roles(conn: sqlite3.Connection) -> None:
    """Take back each guessed role of a device that is shown_elsewhere. A
    normalize does this, so that it holds whichever source polled last."""
    stated = stated_at(conn)
    conn.executemany(
        "UPDATE devices SET role = NULL, role_guess = NULL WHERE name = ?",
        [(r[0],) for r in conn.execute(
            "SELECT name, mgmt_ip FROM devices WHERE role_guess").fetchall()
         if shown_elsewhere(stated, r[1], {r[0]})])


def drop_guessed_roles(conn: sqlite3.Connection, *, keep: Iterable[str]) -> None:
    """Take back the worked-out role of each device that isn't in `keep`, the
    names listed now. Its record can belong to another source and stay, and
    would alert as a device that nothing reports."""
    known = _stored_names(conn, keep)
    if not known:
        return
    conn.executemany(
        "UPDATE devices SET role = NULL, role_guess = NULL WHERE name = ?",
        [(r[0],) for r in conn.execute("SELECT name FROM devices WHERE role_guess").fetchall()
         if r[0] not in known])


def drop_devices(conn: sqlite3.Connection, *, source: str, known: Iterable[str],
                 roles: Iterable[str] | None) -> list[str]:
    """retire_devices for names that are looked up already. vSphere's collector
    knows which of its hosts' and VMs' aliases still hold. A client of an access
    point that goes is on none (#656), and so is a wireless client of a device
    with another role that goes, such as a router with Wi-Fi (#657). It keeps
    its name and address: the source places it again if it's connected."""
    from .normalize import forget_links

    known = set(known)
    if not known:
        return []
    uncover_roles(conn)
    rows = [(r[0], r[1]) for r in conn.execute(
                "SELECT name, role FROM devices WHERE source = ?", (source,)).fetchall()
            if r[0] not in known and (roles is None or r[1] in roles)]
    gone = [name for name, _ in rows]
    # a wired client keeps its port: only where a source's Wi-Fi had the client
    others = {name for name, role in rows if role != "ap"}
    wireless = []
    if others:
        names = functools.cache(_namer(conn))
        for record in _wifi_records(conn).values():
            # a client can be in both: listed now with no place, and where it was
            for mac, place in (*record["left"].items(), *record["on"].items()):
                if place:
                    wireless += [(mac, d, place[1]) for d in others & names(place[0])]
    with _whole(conn):
        conn.executemany("UPDATE endpoints SET device = NULL, interface = NULL WHERE device = ?",
                         [(name,) for name, role in rows if role == "ap"])
        conn.executemany("UPDATE endpoints SET device = NULL, interface = NULL "
                         "WHERE mac = ? AND device = ? AND interface IS ?", wireless)
        conn.executemany("DELETE FROM devices WHERE name = ? AND source = ?",
                         [(n, source) for n in gone])
        forget_links(conn, gone)
    return gone


def drop_tunnel_ports(conn: sqlite3.Connection, *, source: str, device: str,
                      prefixes: Iterable[str]) -> None:
    """Delete a firewall's VPN interfaces from its ports, whoever reported
    them: patchbay shows tunnels apart (save_tunnels), and LibreNMS lists
    these over SNMP. No part of the contract, since it deletes what another
    source reported."""
    for p in prefixes:
        conn.execute("DELETE FROM interfaces WHERE name LIKE ? AND device_id = "
                     "(SELECT id FROM devices WHERE name = ?)", (f"{p}%", device))
        conn.execute("DELETE FROM port_vlans WHERE interface LIKE ? AND source = ? "
                     "AND device = ?", (f"{p}%", source, device))


# raw_payloads is a debugging aid, but source APIs return credential fields
# in otherwise-useful payloads (LibreNMS device rows carry the SNMPv3
# authpass/cryptopass; UniFi stat/device carries controller keys). Any key
# whose name contains one of these fragments has its VALUE dropped before
# storage — overzealous by design, the payload stays useful without it.
_RAW_SECRET_KEY = re.compile(
    r"pass|secret|token|community|credential|private|psk|(?:^|[-_])key(?:$|[-_])|"
    r"x_.*key|authalgo|cryptoalgo", re.I)


def _scrub_payload(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: ("<stripped>" if _RAW_SECRET_KEY.search(str(k)) and v
                    else _scrub_payload(v))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub_payload(v) for v in obj]
    return obj


def save_raw(conn: sqlite3.Connection, *, source: str, endpoint: str, payload: Any) -> None:
    _own(source)
    conn.execute(
        "INSERT INTO raw_payloads (source, endpoint, fetched_at, payload) VALUES (?, ?, ?, ?)",
        (source, endpoint, now(), json.dumps(_scrub_payload(payload))),
    )


def mask_raw(conn: sqlite3.Connection, source: str, since: float,
             mask: Callable[[str], str]) -> None:
    """Pass every text in the raw payloads that `source` saved since then
    through `mask`, in the poll's transaction. A number goes only when it is
    the secret as a whole, so the payload stays JSON. Never commits."""
    def walk(v: Any) -> Any:
        if isinstance(v, str):
            return mask(v)
        if isinstance(v, dict):
            return {mask(k): walk(x) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, (int, float)) and not isinstance(v, bool) and not re.search(
                r"\d", masked := mask(str(v))):
            return masked
        return v

    for row, text in conn.execute("SELECT id, payload FROM raw_payloads WHERE source = ? "
                                  "AND fetched_at >= ?", (source, since)).fetchall():
        try:
            masked = json.dumps(walk(json.loads(text)))
        except (ValueError, TypeError):     # the plugin wrote the row itself
            masked = mask(str(text))
        if masked != text:
            conn.execute("UPDATE raw_payloads SET payload = ? WHERE id = ?", (masked, row))


# how long raw_payloads keeps a listing's older payloads (#208). It kept a
# week of every payload, nearly all of a database's size, though nothing
# reads past each listing's newest: the LibreNMS device list for graph
# lookups, and the newest per source as freshness for a database from
# before #183. The newest stays up to RAW_NEWEST_KEEP_S, the week every
# payload was kept before, so a removed source's leaves.
RAW_KEEP_S = 3600
RAW_NEWEST_KEEP_S = 7 * 86400


def prune_raw_payloads(conn: sqlite3.Connection, at: float | None = None) -> int:
    """Delete raw payloads older than RAW_KEEP_S, except each (source,
    endpoint)'s newest, which stays up to RAW_NEWEST_KEEP_S: a source
    that stops answering keeps its last word for a week. Returns the number
    deleted. Never commits."""
    t = now() if at is None else at
    return conn.execute(
        "DELETE FROM raw_payloads WHERE fetched_at < ? AND (fetched_at < ? "
        "  OR fetched_at < (SELECT MAX(n.fetched_at) FROM raw_payloads n "
        "    WHERE n.source = raw_payloads.source "
        "    AND n.endpoint = raw_payloads.endpoint))",
        (t - RAW_KEEP_S, t - RAW_NEWEST_KEEP_S)).rowcount
