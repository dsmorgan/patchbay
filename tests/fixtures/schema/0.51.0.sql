CREATE TABLE devices (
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
CREATE TABLE aliases (
    alias TEXT PRIMARY KEY,    -- name some source used (fqdn, serial, ...)
    -- canonical: the devices.name it resolves to
    canonical TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'merge'  -- who wrote it: ALIAS_KINDS (#562)
);
CREATE TABLE interfaces (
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
CREATE TABLE links (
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
CREATE TABLE passthroughs (
    id INTEGER PRIMARY KEY,
    a_device TEXT NOT NULL,
    a_interface TEXT NOT NULL,
    b_device TEXT NOT NULL,
    b_interface TEXT NOT NULL,
    source TEXT NOT NULL,
    last_seen REAL,
    UNIQUE (a_device, a_interface, b_device, b_interface, source)
);
CREATE TABLE passthrough_hosts (
    mac TEXT PRIMARY KEY,
    device TEXT NOT NULL,
    interface TEXT NOT NULL,
    switch TEXT NOT NULL,
    port TEXT NOT NULL
);
CREATE TABLE neighbor_reports (
    device TEXT NOT NULL,
    interface TEXT NOT NULL,
    neighbor TEXT NOT NULL,
    neighbor_interface TEXT NOT NULL,
    protocol TEXT NOT NULL,     -- lldp | cdp (and its relatives) | '' unknown
    via TEXT,
    last_seen REAL NOT NULL,
    UNIQUE (device, interface, neighbor, neighbor_interface, protocol)
);
CREATE TABLE source_kinds (
    source TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT
);
CREATE TABLE known_cables (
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
CREATE TABLE endpoints (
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
CREATE INDEX idx_endpoints_port ON endpoints (device, interface);
CREATE TABLE address_sightings (
    mac TEXT NOT NULL,
    ip TEXT NOT NULL,
    kind TEXT NOT NULL,        -- lease | static | arp | client
    source TEXT NOT NULL,
    last_seen REAL NOT NULL,
    hostname TEXT,
    PRIMARY KEY (mac, ip, kind, source)
);
CREATE TABLE nic_addresses (
    mac TEXT NOT NULL,
    ip TEXT NOT NULL,
    how TEXT NOT NULL,
    source TEXT NOT NULL,
    nic TEXT,
    last_seen REAL NOT NULL,
    PRIMARY KEY (mac, ip, how, source)
);
CREATE TABLE subnets (
    id INTEGER PRIMARY KEY,
    cidr TEXT NOT NULL UNIQUE,
    description TEXT,
    vlan INTEGER,
    source TEXT NOT NULL,
    last_seen REAL
);
CREATE TABLE vlans (
    id INTEGER PRIMARY KEY,
    vid INTEGER NOT NULL UNIQUE,
    name TEXT,
    source TEXT NOT NULL,
    last_seen REAL
);
CREATE TABLE librenms_pins (
    device_id INTEGER PRIMARY KEY,
    hostname TEXT NOT NULL,
    pinned_ip TEXT,            -- the override patchbay wrote or adopted; NULL: none
    pinned_at REAL,
    dont_pin INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE positions (
    name TEXT PRIMARY KEY,     -- topology node pinned by the user
    x REAL NOT NULL,
    y REAL NOT NULL
);
CREATE TABLE fdb (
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
CREATE TABLE device_vlans (
    device TEXT NOT NULL,      -- device carrying the VLAN (Q-BRIDGE evidence)
    vid INTEGER NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (device, vid)
);
CREATE TABLE ipam_addresses (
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
CREATE TABLE port_vlans (
    device TEXT NOT NULL,      -- per-port membership parsed from backed-up
    interface TEXT NOT NULL,   -- configs (oxidized collector); tagged=0 means
    vid INTEGER NOT NULL,      -- access/untagged on this port
    tagged INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL,
    PRIMARY KEY (device, interface, vid)
);
CREATE TABLE config_backups (
    device TEXT NOT NULL,
    source TEXT NOT NULL,
    node TEXT NOT NULL,
    backed_up_at REAL,
    PRIMARY KEY (device, source, node)
);
CREATE TABLE config_revisions (
    id INTEGER PRIMARY KEY,
    device TEXT NOT NULL,
    fetched_at REAL NOT NULL,
    sha TEXT NOT NULL,
    message TEXT,
    author TEXT,
    text TEXT NOT NULL,
    source TEXT
);
CREATE TABLE port_roles (
    device TEXT NOT NULL,
    interface TEXT NOT NULL,
    role TEXT NOT NULL,
    detail TEXT,
    source TEXT NOT NULL,
    PRIMARY KEY (device, interface, role)
);
CREATE TABLE vnic_vlans (
    mac TEXT PRIMARY KEY,
    vid INTEGER NOT NULL,
    portgroup TEXT,
    source TEXT NOT NULL
);
CREATE TABLE device_boot (
    device TEXT NOT NULL,
    source TEXT NOT NULL,
    ref TEXT NOT NULL,         -- the source's own id for the device, so two
    uptime_s INTEGER,          -- devices with one name keep their own rows
    as_of REAL NOT NULL,
    booted_at REAL NOT NULL,
    seen_at REAL NOT NULL,
    PRIMARY KEY (source, ref)
);
CREATE TABLE rate_history (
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
CREATE INDEX idx_rate_port ON rate_history
    (device, interface, ts, in_bps, out_bps);
CREATE INDEX idx_rate_hist_ts ON rate_history (ts);
CREATE TABLE gateways (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    address TEXT,
    status TEXT,
    loss TEXT,
    delay TEXT,
    source TEXT NOT NULL,
    last_seen REAL
);
CREATE TABLE routes (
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
CREATE TABLE tunnels (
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
CREATE TABLE app_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE review_items (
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
CREATE TABLE raw_payloads (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    fetched_at REAL NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX idx_raw_endpoint_time ON raw_payloads
    (source, endpoint, fetched_at);
CREATE TABLE alert_rules (
    name TEXT PRIMARY KEY,     -- catalog rule id (alerting.RULES)
    enabled INTEGER NOT NULL DEFAULT 1,
    severity TEXT,             -- override; NULL = what the rule says per item
    params TEXT NOT NULL DEFAULT '{}',  -- JSON: `for`, `remind`, rule knobs
    -- route: NULL = the site's default route; 'none' = the attention list
    -- only, never dispatched
    route TEXT,
    enabled_at REAL            -- when last switched on; NULL = always on.
);
CREATE TABLE alerts (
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
);
CREATE UNIQUE INDEX idx_alerts_open ON alerts (key)
    WHERE state != 'cleared';
CREATE INDEX idx_alerts_raised ON alerts (raised_at);
CREATE TABLE alert_events (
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
CREATE INDEX idx_alert_events_ts ON alert_events (ts);
CREATE TABLE alert_transports (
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
CREATE TABLE alert_silences (
    id INTEGER PRIMARY KEY,    -- silences.py (#62)
    kind TEXT NOT NULL,        -- key | device | port | category
    scope TEXT NOT NULL,       -- the exact key, device, dev:port, category
    until REAL,                -- NULL = permanent
    reason TEXT,
    created_by TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE settings (
    setting TEXT NOT NULL,     -- its name in the settings file: cables, ...
    position INTEGER NOT NULL, -- the entry's place in its list
    -- entry: JSON, the entry's fields or the value
    entry TEXT NOT NULL,
    note TEXT,
    PRIMARY KEY (setting, position)
);
CREATE TABLE settings_history (
    id INTEGER PRIMARY KEY,    -- newest HISTORY_KEEP rows
    ts REAL NOT NULL,
    who TEXT NOT NULL,         -- OIDC identity, operator, command line, upgrade
    setting TEXT NOT NULL,     -- '*' = everything the first start imported
    -- old, new: JSON; NULL = wasn't set, and removed
    old TEXT,
    new TEXT
);
CREATE TABLE source_credentials (
    source TEXT PRIMARY KEY,
    sealed TEXT NOT NULL,
    revision TEXT NOT NULL
);
CREATE TABLE login_secrets (
    name TEXT PRIMARY KEY,
    sealed TEXT NOT NULL,
    revision TEXT NOT NULL
);
CREATE TABLE neighbor_dismissals (
    key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    dismissed_at REAL NOT NULL,
    dismissed_by TEXT
);
CREATE TABLE snmp_secrets (
    name TEXT PRIMARY KEY,
    sealed TEXT NOT NULL,
    revision TEXT NOT NULL
);
CREATE TABLE host_key_history (
    name TEXT NOT NULL,
    address TEXT NOT NULL,     -- as Oxidized connects to it
    fingerprint TEXT NOT NULL, -- SHA256:..., as ssh-keygen -l writes it
    state TEXT NOT NULL,
    since REAL NOT NULL,
    PRIMARY KEY (name, address, fingerprint)
);
