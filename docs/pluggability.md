# patchbay — components & pluggability

*Companion to [architecture.md](architecture.md) (the spec & roadmap). This document
explains what the pieces are, what patchbay connects to, and how a site with different
gear — Cisco or UniFi switches, XCP-ng instead of vSphere, NetBox instead of phpIPAM —
plugs in.*

## The shape in one paragraph

patchbay does not talk to your switches directly. It sits **behind** a small set of
proven open-source tools that already speak to your gear — an SNMP-based NMS for live
state, Oxidized for config history — plus the native APIs of the boxes that expose far
more than SNMP does (firewall, hypervisor, wireless controller, IPAM). One **collector**
per source maps that source's view of the world into a single **shared model** in SQLite.
A **normalizer** then fuses the overlapping views into one truth (merging duplicate
identities, fusing half-links, inferring unmanaged switches, propagating VLANs), and the
web UI renders everything — topology, VLANs, load, drift, config timeline — from the
shared model alone. The UI never knows or cares which vendor produced a row.

```mermaid
flowchart LR
  subgraph gear[Network gear — any vendor]
    sw[switches]
    ap[APs]
    fwl[firewall]
    hyp[hypervisors]
  end

  subgraph src[Data sources — pick per site]
    nms["NMS (LibreNMS)<br/>SNMP: devices, ports,<br/>LLDP, FDB, rates"]
    oxi["config backup (Oxidized)<br/>versioned running-configs"]
    ipam["IPAM (phpIPAM)<br/>subnets, addresses"]
    fw["firewall API (OPNsense)<br/>interfaces, gateways, ARP/ND"]
    hv["hypervisor API (vSphere)<br/>hosts, VMs, vNIC→pNIC"]
    wifi["wireless API (UniFi)<br/>APs, clients, SSIDs"]
  end

  subgraph app[patchbay]
    coll["collectors<br/><i>plugin registry — one module per source</i>"]
    model[("shared model<br/>(SQLite)")]
    norm["normalizer<br/>merge · fuse · infer · propagate"]
    ui["web UI<br/>topology · vlans · configs · drift · patch panel"]
  end

  set["Settings page<br/>data sources · operator declarations"]

  sw & ap --> nms
  sw --> oxi
  gear -.native APIs.-> fw & hv & wifi
  nms & oxi & ipam & fw & hv & wifi --> coll
  coll --> model --> norm --> model
  model --> ui
  set --> coll
  set --> model
```

The two boundaries that make this swappable:

1. **Gear → sources.** Vendor diversity is mostly absorbed *outside* patchbay. Any
   SNMP-capable switch — Cisco, UniFi, Netgear, Brocade/Ruckus, Aruba, MikroTik — appears
   through the NMS with **zero patchbay changes**: its type in
   LibreNMS gives it its [role](collectors.md#device-roles). Oxidized ships models for 130+
   platforms, so config backup is likewise a source-side concern.
2. **Sources → shared model.** Everything downstream (normalizer, every page, snapshots,
   alerting) reads only the shared model. Swapping phpIPAM for NetBox means writing one
   collector; no view changes.

## The shared model

All collectors write to the same SQLite tables, upserting on natural keys (device name,
`device+interface`, MAC, IP) so multiple sources can each contribute their slice of the
same object:

| Table | What it holds | Typical writers |
|---|---|---|
| `devices` | name, role, vendor/model/OS, mgmt IP, status, `parent` (VM→host) | all |
| `interfaces` | per-port oper/admin status, speed, MAC, description, IP | NMS, firewall, hypervisor |
| `links` | A-side ↔ B-side port pairs, each with an evidence `source`: `lldp`, `unifi`, `vsphere-hint`, a plugin's name, `fdb-uplink`, `fdb-inference`, or `declared` | NMS, wireless controller, normalizer, operator |
| `endpoints` | MAC-keyed things *on* the network: IP, hostname, port or SSID, VLAN | wireless, IPAM, firewall |
| `address_sightings` | every address a source saw each MAC at, and how: `lease`, `static`, `arp`, or `client`, with the device's DHCP hostname; drift picks each address's holder, and the hostname it compares with IPAM's, from these | firewall, wireless |
| `fdb` | raw MAC→port learning table, keyed with the VLAN each MAC was learned in (0 when the platform doesn't say) | NMS |
| `subnets`, `vlans`, `device_vlans`, `port_vlans` | L3/L2 definitions and per-device / per-port VLAN membership (tagged/untagged), each row tagged with its evidence source | IPAM, NMS, config parser, normalizer |
| `config_backups` | when the config behind a device's `port_vlans` and `port_roles` rows was backed up, per source and node (null: rows kept without a known time); the device reads as old as its oldest node | config parser |
| `port_roles` | ports whose job changes how their evidence reads — `monitor-dst` / `monitor-src` (mirror ports), `routed` / `no-vlan` (ports that carry no VLAN: a routed port, or a trunk that allows none), and `lag-member` / `stacking` / `vlans-hidden` (ports never offered as spares) | config parser |
| `vnic_vlans` | virtual NIC MAC → its port group VLAN, which the guest OS cannot see | hypervisor |
| `ipam_addresses` | the IPAM address book verbatim (for drift comparison), each row with its source | IPAM |
| `gateways` | WAN/gateway state | firewall |
| `rate_history` | per-port in/out samples (feeds the 24 h-peak load view), plus error rates for the port canaries and discard rates, which are collected but not judged | NMS (error and discard rates), wireless controller (switch ports and AP uplinks; error and discard rates for switch ports only, by delta of `rx_errors`/`tx_errors` and `rx_dropped`/`tx_dropped`) |
| `config_revisions` | the config revisions that a collector stores, such as `config.xml`, with secrets replaced by keyed stamps, each with its source | firewall (OPNsense), plugins |
| `source_kinds` | what each polled source says about itself: its kind and title, so that a copy of the database reads the same without the plugin | the poll |
| `raw_payloads` | cached raw API responses, for debugging collectors | all |

Rows carry their **evidence source**, and the normalizer resolves conflicts by
precedence — see below.

## The collector contract

A collector is one Python module implementing a small protocol and registering
itself ([collectors/\_\_init\_\_.py](../src/patchbay/collectors/__init__.py)):

```python
class Collector(Protocol):
    name: str
    # a plugin also has: contract_version, settings_fields; optional: kind, title
    def configured(self, settings: Settings) -> bool: ...
    def collect(self, settings: Settings, conn: sqlite3.Connection) -> str:
        """Run one poll cycle; returns a short human-readable summary."""
```

`kind` says which of the categories below the source belongs to: `monitoring`,
`controller`, `firewall`, `hypervisor`, `ipam`, `dhcp-dns`, `cable`, or `other`.
Core goes by the kind, never by a source's name, so a plugin ranks in a merge, wins or
yields a port, and looks on the maps as a built-in source of its kind does
([ADR-0008](adr/0008-plugin-contract.md)). `contract_version` keeps a plugin that needs a
newer patchbay, or that is too old for this one, from loading.

`available()` returns only collectors whose source is set up, on the Settings page or in
the env file —
**a deployment configures only the sources it has**. No source is mandatory; each page
degrades to whatever evidence exists (no IPAM → no drift report; no config backup → VLAN
membership falls back to SNMP + operator declarations).

Adding a source is therefore ([docs/collectors.md](collectors.md) is the full
authoring guide):

- **Out-of-tree** (no core changes): ship your own package exposing the
  collector through the `patchbay.collectors` entry-point group; it is
  discovered at startup, and listed, with any load error, on Settings > Sources.
  To add one to the container, see [Install a plugin](deployment.md#install-a-plugin). It is
  trusted code: it can read everything that patchbay can.
  It declares its settings, and patchbay shows the form and encrypts the secrets
  ([Declare your settings](collectors.md#declare-your-settings)).
- **In-tree**: new module in `src/patchbay/collectors/` with `name`, `kind`, `title`,
  `configured()`, `collect()`; add its address,
  credential, and env vars to `SOURCES` in `sources.py`, its inputs to `source_view.py`,
  its read to `source_check.py`, and its env vars to `.env.example`; add the module to the lazy-import list in
  `collectors/__init__.py`.

Either way, mapping the source's API into the shared-model tables *is* the
whole job. Existing collectors run 150–300 lines each; they are the best
templates.

## Source categories

patchbay thinks in **categories**, not products. Each category contributes a specific
kind of evidence; the reference implementation is the one this site runs.

| Category | Reference | Contributes | Known-compatible alternatives | Swap effort |
|---|---|---|---|---|
| **NMS / SNMP poller** | LibreNMS | device+port inventory, LLDP neighbors, FDB tables, traffic rates, VLAN tables | Observium, Zabbix, NetDisco — or a direct-SNMP collector | New collector mapping its API to `devices/interfaces/links/fdb/rate_history` |
| **Config backup** | Oxidized | config timeline + diffs (read via REST, never stored); parsed per-port VLAN truth | RANCID, `git`-based backup | New collector for the fetch side; parsers are reusable |
| **IPAM** | phpIPAM | `subnets`, `ipam_addresses` (the "documented" side of drift); optional UI object ids for deep links from drift findings | **NetBox**, Nautobot, a CSV even | New collector; the UI already says "IPAM", not "phpIPAM"; a collector that stores no object ids gets no deep links |
| **Firewall / router** | OPNsense | interface IPs (routed-VLAN evidence), gateways/WAN, DHCP leases, ARP/ND | pfSense (same API family), VyOS, RouterOS | New collector |
| **Hypervisor** | vSphere (pyVmomi) | hosts, VMs as `devices` with `parent`, guest IPs, vNIC→physical-NIC hints | **XCP-ng/XenServer (XAPI)**, Proxmox VE (REST), libvirt | New collector |
| **Cables** | none | cables that neither LLDP nor a MAC table shows, such as a powerline pair | a plugin of kind `cable` | New collector |
| **Wireless controller** | UniFi | APs, UniFi switches, and gateways with uplinks and port rates, wireless clients as `endpoints` with SSID + VLAN | Omada, Ruckus Unleashed, standalone-AP SNMP | New collector |
| **Statistics / graphs** | LibreNMS | rendered port and health graphs | Grafana + a Prometheus-compatible datasource (VictoriaMetrics), a direct Prometheus adapter later | A registered `stats` backend adapter; optional opt-in rate polling |

### What about the switches themselves?

This is the question most people ask first, and the answer is the architecture's main
trick: **switch vendor support is not a patchbay concern at the live-state layer.** The
NMS abstracts SNMP/LLDP/FDB across vendors, and Oxidized abstracts config retrieval. A
site with Cisco Catalysts or UniFi switches needs no new patchbay code for topology,
load, status, or endpoint placement.

The one place vendor syntax reaches patchbay is **config parsing** — extracting per-port
VLAN membership (tagged/untagged/mode) from the backed-up running-config, which is the
highest-quality VLAN evidence available. Parsers live in
[collectors/oxidized.py](../src/patchbay/collectors/oxidized.py) and are dispatched by
the Oxidized model name:

- `parse_ironware` — Brocade/Ruckus FastIron style (`vlan N … tagged ethe x to y`)
- `parse_netgear` — Netgear M4300, both its dialects (`vlan participation` and
  `switchport mode/access/trunk`)

A new vendor is **one pure function**:

```
text in → ({vid: name}, [(port, vid, tagged)], [(port, role, detail)])
```

The third element is `port_roles` — ports whose job changes how their evidence
reads: mirror sources and destinations (`monitor-src`, `monitor-dst`), and ports
that carry no VLAN (`routed`, or `no-vlan` for a trunk that allows none). The map
lets every VLAN pass on a port with neither VLAN rows nor one of the last two
roles, so return them only where the config makes it certain. Three more keep a
port from being offered as a spare (`spare_ports.py`): `lag-member` (detail: the
LAG; its VLANs are the LAG's), `stacking` (a stack port), and `vlans-hidden`
(detail: why; the port can learn VLANs its config doesn't show, such as through
GVRP or MVRP that's on for the switch). The Netgear parser assumes that MVRP
is on for a port only if the config has `mvrp` both for the switch and in the
port's block; it doesn't assume a default for ports without the line. Mark a
stack port only where stacking is on: a standalone switch can list default stack
ports that work as data ports.
Return an empty
list if the dialect has no such concept. Cisco IOS is an afternoon of work
(`switchport access vlan` and `trunk allowed vlan` are nearly identical to the
M4300's second dialect). A vendor with no parser breaks nothing; its ports fall
back to the next evidence tier.

All parsers normalize into **one port-mode language**: a port carrying any tagged VLAN is
a *trunk*; untagged-only is *access*; a port that routes instead of switching is
*routed*. Vendor terms (general, dual-mode, hybrid) fold into
the first two so every view speaks the same dialect.

## Evidence precedence & operator declarations

No single source sees everything, sources disagree, and some facts are invisible to every
protocol (a patch cable to a powered-off server generates no LLDP, no FDB entry, no
lease). patchbay resolves this with a strict precedence, most-trusted first:

```mermaid
flowchart TD
  a["1 · operator declarations<br/><i>set on Settings — cables, VLAN filters, aliases, unmanaged switches</i>"]
  b["2 · parsed running-config<br/><i>what the switch is configured to do</i>"]
  c["3 · live protocol evidence<br/><i>LLDP links, FDB placement, API state</i>"]
  d["4 · inference<br/><i>many MACs + no LLDP neighbor ⇒ unmanaged switch;<br/>trunks flood all VLANs unless filtered;<br/>IP-subnet ⇒ VLAN derivation</i>"]
  a --"overrides"--> b --"overrides"--> c --"overrides"--> d
```

The declarations are deliberately the top tier — the operator knows things no protocol
can learn. You set them on **Settings**, and the database stores one entry for each cable,
alias, and so on ([ADR-0005](adr/0005-settings.md)):

| On **Settings** | Declares |
|---|---|
| Same device, different name | a chassis serial or per-source name → the device's own name |
| Cables | cabling no protocol reveals; the far port can stay empty for a host whose own port is unknowable |
| Unmanaged switches | ports known to feed a dumb switch, shown even when quiet |
| Trunks that carry only some VLANs | trunk ports restricted to a VLAN list (overrides the flood assumption) |
| Management controllers | component pairs — a BMC/iDRAC/CIMC and the server it lives in |
| Internet connections | what the internet cloud is called and where it lands |
| Patch panels | what a panel position looks like in port descriptions (default: one panel matching `[n]`) |
| Lines slower than their port | real service capacity where it's below the port speed (a 10G port carrying a 3G circuit); load math uses it and the map shows "10G (3G)" |

This tiering is also the graceful-degradation story: a site with only an NMS configured
gets a real topology from tiers 3–4 alone, and every additional source or declaration
sharpens it rather than being required.

## Worked examples

**XCP-ng instead of vSphere.** Write `collectors/xcpng.py` against XAPI (or the `xo-cli`
/ Xen Orchestra REST API): pools → hosts as `devices` (role `hypervisor`), VMs as
`devices` with `parent=<host>`, guest-tools IPs → `mgmt_ip`, PIFs → `interfaces` (their
MACs let LLDP/FDB tie host NICs to switch ports), and each virtual adapter's VLAN →
`vnic_vlans`. Set `kind = "hypervisor"`. Ship it as a plugin, or register it and add
`XCPNG_URL/USER/PASS` to config. The topology, VM containment, and VLAN propagation views work unchanged
because they read `devices.parent`, `interfaces`, and the source's kind.

**NetBox instead of phpIPAM.** Write `collectors/netbox.py`: `/api/ipam/prefixes/` →
`subnets` (with VLAN bindings), `/api/ipam/ip-addresses/` → `ipam_addresses` (map
NetBox's status field to patchbay's `used/dhcp/reserved/offline` states). The drift
report — documented-vs-observed, decommission candidates — is entirely
source-agnostic.

**A Cisco switch appears on site.** Add it to the NMS and to Oxidized (`ios` model) —
topology, load, FDB, and config history all work with no code change. For per-port VLAN
truth, add `parse_ios()` to the oxidized collector and dispatch on `model == "ios"`.

## Deliberate boundaries

- **Read-only.** Collectors only ever read. patchbay never writes to a device
  (managed engines: [ADR-0007](adr/0007-managed-engines.md)), and
  write operations are out of scope for good (#24). Two features ask
  LibreNMS itself to act, and no device changes: the `/ops` rediscovery, and
  pinning LibreNMS devices to their DNS addresses, which sets LibreNMS's
  `overwrite_ip` device setting from DNS (#304, #307, #309). Only a poll (the
  poller's, or the **Ops** Poll button's) while the setting **Pin LibreNMS
  devices to their DNS addresses** isn't `off`, a **Sync** on **Ops**, and
  `patchbay pin-ips --apply` send it; no other page or MCP tool can.
- **Oxidized config text is never persisted.** The oxidized collector parses configs in
  memory and stores only the derived VLAN facts. A config that a collector pulls
  itself is the exception: the opnsense collector stores each `config.xml` revision
  in `config_revisions`, and a plugin can store a device's config with
  `db.save_config`. Secrets are replaced by keyed stamps first. Treat
  `patchbay.db` like the env file, because it also holds your settings and the key
  behind those stamps. Its webhook URLs and source credentials are encrypted.
- **No collector talks to another.** Correlation happens in the normalizer, against the
  shared model — so collectors stay independent, and one source being down never breaks
  the others.
- **The UI reads only the shared model.** Which is why every page keeps working, at
  reduced fidelity, whatever subset of sources a site actually runs.
