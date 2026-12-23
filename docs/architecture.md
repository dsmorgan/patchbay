# Architecture

What patchbay is made of, how it works out what connects to what, and the boundaries that a change
must keep. The decisions behind it are in [adr/](adr/), and the pages for contributors are in
[dev/](dev/). To write a plugin, start with [Writing a collector](collectors.md).

## What patchbay is for

patchbay shows a whole small network in one place: every switch, port, access point, firewall
interface, and hypervisor uplink, with the detail behind each. It also writes a self-contained HTML
snapshot that you can read when the network is down.

It doesn't poll switches itself. LibreNMS does the SNMP polling, and Oxidized the config backup.
patchbay reads both, and the APIs that say more than SNMP does: UniFi, OPNsense, pfSense, vSphere,
and phpIPAM. It then correlates what they report.

patchbay doesn't monitor workloads, collect logs, or read NetFlow. It never changes a network
device.

## The parts

```mermaid
flowchart LR
  gear[Network devices] --> src[Sources<br/>LibreNMS, Oxidized, and the APIs<br/>of firewalls, controllers, and others]
  src --> coll[Collectors<br/>one for each source]
  coll --> model[(Shared model<br/>SQLite)]
  model --> norm[Normalizer<br/>merge, fuse, infer] --> model
  set[Settings<br/>sources and declarations] --> coll
  set --> model
  model --> out[Pages, snapshots, alerts, MCP]
```

- **Collectors** (`src/patchbay/collectors/`) each read one source and write what it said into the
  shared model. They never resolve a conflict, and never talk to each other, so a source that is
  down doesn't break the others.
- **The normalizer** (`normalize.py`) turns the reports into one record for each real device and
  cable.
- **The web app** (`web.py`) is FastAPI and Jinja2, with plain JavaScript and a vendored d3. It has
  no build step.
- **The poller** runs a cycle at each interval: the collectors, the normalizer, the alert rules,
  then notifications and snapshots. A lease in the database keeps two polls from overlapping.

Two boundaries make the sources replaceable. Differences between switch vendors end at LibreNMS and
Oxidized, so a switch that they support needs no code here. And everything after the collectors
reads only the shared model, so another IPAM needs one collector and no change to a page. The
exceptions read a source while you wait: the traffic graphs, from LibreNMS or, when chosen
under **Settings > Statistics**, from a registered statistics backend such as Grafana with a
Prometheus-compatible datasource, and Oxidized's config text on **Configs**. A statistics
backend is an adapter in `src/patchbay/stats/`; adding one takes no change to a page.

No source is required. Each page shows what the evidence allows: without IPAM there is no drift
report, and without config backup, VLAN membership comes from SNMP and your declarations.

## The shared model

`SCHEMA` in `src/patchbay/db.py` is the whole database, with a comment for each table. These are the
tables that collectors fill, through helpers and never with SQL:

| Tables | What they hold |
|---|---|
| `devices`, `interfaces` | each device, and each port with its status and speed |
| `links`, `passthroughs`, `neighbor_reports` | cables, each with the source that reported it; gear that works as a cable; and what each port heard over LLDP and CDP |
| `fdb`, `endpoints` | which port learned each MAC, in which VLAN; and where each host is |
| `address_sightings`, `nic_addresses` | the addresses that a source saw each MAC at. Drift judges the first. The second is only shown |
| `subnets`, `vlans`, `device_vlans`, `port_vlans`, `vnic_vlans`, `port_roles` | networks, who carries each VLAN, and ports with a special job |
| `ipam_addresses` | the documented addresses, which drift compares with the network |
| `gateways`, `routes`, `tunnels` | a firewall's or router's view |
| `rate_history`, `device_boot` | traffic, error, and discard rates, and boot times |
| `config_revisions`, `config_backups` | stored config history, with secrets replaced by stamps; and the age of the config behind a device's VLANs |
| `source_kinds` | the kind and title of each source, so that a copy of the database reads the same without a plugin |
| `raw_payloads` | recent API answers, for debugging |

Each row says which source it came from. The settings, alert history, and encrypted credentials are
in the same database.

## Source kinds

Code outside the collectors goes by a source's kind, and never by its name, so a plugin gets the
treatment of a built-in source ([ADR-0008](adr/0008-plugin-contract.md)). For what each kind
decides, see [What kind of source it is](collectors.md#what-kind-of-source-it-is).

| Kind | Built in | Reports |
|---|---|---|
| `monitoring` | LibreNMS, Oxidized | devices, ports, LLDP and CDP neighbors, MAC tables, rates, and the VLANs in switch configs |
| `controller` | UniFi | access points, switches, uplinks, rates, and wireless clients |
| `firewall` | OPNsense, pfSense | interface addresses, gateways, leases, ARP, routes, and tunnels |
| `hypervisor` | vSphere | hosts, VMs, their adapters and VLANs, and hints about the switch ports behind a NIC |
| `ipam` | phpIPAM | documented networks and addresses |
| `dhcp-dns` | none | leases, reservations, and DNS records |
| `cable` | none | cables that switches can't see, such as a powerline pair |

## How patchbay works out the topology

No source sees the whole network. patchbay combines these:

1. **LLDP and CDP**, through LibreNMS: links between switches, access points, and hypervisors. A
   neighbor heard only over CDP, on a port where LLDP names a switch, is behind that switch.
1. **MAC tables:** each host's port. A port with many MACs and no neighbor leads to an unmanaged
   switch, which patchbay infers. A quiet host keeps its port for 7 days, unless its MAC turns up
   elsewhere.
1. **Hypervisor hints:** the switch port behind each physical NIC, and so behind each VM.
1. **IPAM and DHCP:** names and networks for the MACs.

A mirror (SPAN) destination sends copies of other ports' traffic, so its MAC table and neighbors
describe other ports. patchbay finds these ports in the switch's config, leaves them out, and marks
them on the map. Only a declaration can say what's cabled to one.

### Which evidence wins

For a cable, the strongest claim on a port wins:

1. A cable that you declare on **Settings**. Live LLDP, controller, or hypervisor evidence of the
   same cable stands in for it.
1. LLDP or CDP.
1. A controller.
1. A cable source.
1. A hypervisor's hint.
1. A guess from the MAC table.

`link_sources.py` has the tiers, and [Links and ports](dev/plugin-links.md#link-source-tiers) says
how a collector chooses one. For the VLANs that a trunk passes, what you declare wins over what the
switch's config says, and without either patchbay assumes all of them.

A link that isn't reported again expires after 2 hours, or after 24 for a hint. A link on a device
that is down stays. Rows of a source that no longer lists them go.

### Merging devices

Records of one device merge by name, after domain suffixes and the names that you declare as the
same device. A field comes from the strongest kind that has it. The freshest status wins, a real
value beats a placeholder such as `generic`, and an operating system with a version beats one
without.

A router that runs as a VM can report another name than its VM has. Both records stay, and the maps
match them by the MACs of the VM's adapters (`device_view.router_vms`).

### Host placement on the routed view

The routed view shows which hosts are on which networks. Observation places a host, IPAM only names
it, and what is powered off doesn't count. [Host placement](dev/host-placement.md) has the rules in
order.

## Drift

Drift compares IPAM with the network. Each address has one holder: a DHCP lease outranks a static
mapping, then an ARP entry, then a wireless controller's client address. Drift compares IPAM's
hostname with the holder's DHCP hostname, and never with a controller's alias, a reverse-DNS name,
or a name that IPAM lent. The addresses in `nic_addresses`, such as a VM's further ones, change no
finding.

## Boundaries

- **Read-only toward the network, permanently.** patchbay never writes to a network device. It may
  write to the engines that the stack runs for it ([ADR-0007](adr/0007-managed-engines.md)). It asks
  two things of a LibreNMS that you run yourself: a rediscovery, from **Ops**, and pinning, which
  sets `overwrite_ip` so that a DNS outage doesn't stop monitoring. `tests/test_read_only.py` lists
  every request that may be sent.
- **Off the infrastructure that it monitors.** Run the stack outside the hypervisors that it
  watches, and deliver snapshots to another device.
- **Secrets.** Source credentials and webhook URLs are in the database, encrypted with a key in a
  separate file, and never in a page, a snapshot, or a log. A saved credential goes only to the
  address that it was saved for, and patchbay follows no redirect
  ([ADR-0005](adr/0005-settings.md)).
- **Config text.** patchbay never stores what Oxidized backs up: it keeps the VLANs that it parsed.
  A config that a collector stores itself, such as OPNsense's `config.xml`, has its secrets replaced
  by keyed stamps first. Every surface shows config text through `config_view.shown_text`.
- **Snapshots can leak.** One ends up on cloud storage, so it holds only redacted configs, and no
  transport URL. It draws the maps with the same templates as the pages.
- **The database can't be rebuilt.** Polling restores the network's state, but not settings,
  silences, history, or map positions, so [backups](backup.md) matter. The key file isn't in them.
