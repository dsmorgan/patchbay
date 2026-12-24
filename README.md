<img src="docs/mark.svg" alt="" width="120">

# patchbay

[![Test](https://github.com/dsmorgan/patchbay/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/dsmorgan/patchbay/actions/workflows/test.yml)
[![Stack test](https://github.com/dsmorgan/patchbay/actions/workflows/stack-test.yml/badge.svg?branch=main)](https://github.com/dsmorgan/patchbay/actions/workflows/stack-test.yml)
[![Release](https://img.shields.io/github/v/release/dsmorgan/patchbay)](https://github.com/dsmorgan/patchbay/releases/latest)
[![License: MIT](https://img.shields.io/github/license/dsmorgan/patchbay)](LICENSE)
[![Container](https://img.shields.io/badge/container-ghcr.io%2Fdsmorgan%2Fpatchbay-blue)](https://github.com/dsmorgan/patchbay/pkgs/container/patchbay)

One console for a small network or homelab: physical topology, live health, an
IPAM overlay, config history, patch panels, and self-contained HTML snapshots
you can open with the network down.

For what's in the current release, see the [changelog](CHANGELOG.md). For
what's planned, see the [roadmap](#roadmap).

## Quick start

Four commands run patchbay and the engines it reads, LibreNMS and Oxidized,
from pre-built images. You need no clone, no env file, no `chown`, and no
`sudo`:

```sh
mkdir patchbay && cd patchbay
curl -fsSLO https://github.com/dsmorgan/patchbay/releases/latest/download/compose.yaml
docker compose up -d
docker compose logs patchbay
```

The log ends with a setup code. Open `http://<this host>:8113/setup`, enter
the code, and choose a password; sign-in is on from then.
[docs/deployment.md](docs/deployment.md) covers the rest: the services and
volumes in the stack file, the optional `.env` and `compose.override.yaml`,
setting up the engines, upgrades, and backups. You need Docker Engine 24.0
and Docker Compose 2.20.1, or later. To run the stack with Podman instead,
follow [docs/podman.md](docs/podman.md): each release attaches the stack as
Podman units.

If you already run LibreNMS and Oxidized, download `compose.app.yaml`
instead, which runs patchbay alone, and save it as `compose.yaml`:

```sh
curl -fsSL -o compose.yaml https://github.com/dsmorgan/patchbay/releases/latest/download/compose.app.yaml
```

To upgrade, run `docker compose pull && docker compose up -d`. To remove
everything, run `docker compose down -v`, which leaves only the directory.
patchbay keeps `patchbay.db` and `patchbay.key`, the key to the credentials in
it, in the `data` volume.
[Back up both](docs/deployment.md#back-up-and-restore), in different places.

### Run from a checkout

A checkout gives you the CLI and an editable install:

```sh
uv sync --locked --extra web
cp .env.example .env                          # fill in the tools you already run
patchbay poll                                 # run every configured collector
patchbay show devices|links|subnets|vlans|endpoints
patchbay web                                  # dashboard on :8080 (the app default)
patchbay backup patchbay-backup.db            # consistent, private copy of the database
patchbay pin-ips                              # plan LibreNMS IP overrides from DNS; --apply writes them
```

Same code either way — the difference is what runs it. The container starts
two services, the web UI and a poller that polls every five minutes and
survives a reboot. A checkout runs only what you launch: `patchbay web`
serves, and `patchbay poll` collects once, so **nothing repolls until you
schedule it** with cron, systemd, or launchd. patchbay checks
during a poll whether the daily snapshot is due, so it follows whatever schedules the
polling; without one you still get snapshots on demand, from the CLI or the
Snapshots page. Use a checkout to evaluate patchbay or write a collector, and the
container for anything you intend to keep running.

One poll runs at a time, across processes. A `patchbay poll` that starts
while another poll runs waits for it to finish, and the ops page's Poll
button answers "a poll is already running" instead of starting a second
one. A lease in the database enforces this. A running poll renews it every
minute, and within seconds if the database was busy, so a poller that dies
holding it, even killed outright, frees it within three minutes. The Poll
button and `patchbay poll` run the same cycle.

### Try it without a network

`patchbay demo` writes a fictional network — two switches, a firewall,
hypervisors and guests, APs, an inferred unmanaged switch, drift findings, a
day of traffic — into `demo.db`. Nothing in it is real and no credentials are
needed:

```sh
patchbay demo                                 # writes ./demo.db
PATCHBAY_DB=demo.db patchbay web              # dashboard on :8080
PATCHBAY_DB=demo.db patchbay snapshot         # one self-contained HTML file
```

With Docker and nothing else installed, one command does the same in a
container and opens it in your browser; Ctrl-C tears it down, and nothing is
written to disk:

```sh
./scripts/demo.py                             # python scripts\demo.py on Windows
```

It pulls the published image, runs `patchbay demo` inside it, waits for the UI
on http://127.0.0.1:8113, and opens it. `--build` runs this checkout's code
instead of the published image; `-d` leaves it running, and `--stop` removes it.

For zero installation at all, **[open the live demo](https://dsmorgan.github.io/patchbay/demo-snapshot.html)** —
it's a break-glass snapshot of the demo network: the interactive topology
map, the routed view, every device and port, VLANs, and endpoints, in one
self-contained HTML file that works entirely offline. A real deployment's nightly snapshot looks
exactly like this, built from your own network.

Nothing in [.env.example](.env.example) is required. patchbay polls only the
data sources you set up, so start with the one or two tools you already
run — LibreNMS alone gets you most of the topology — and add the rest later.
With nothing configured, every page still renders and the dashboard lists what
to set. [docs/configuration.md](docs/configuration.md) documents every variable
and setting.

## What it does

A homelab accumulates managed switches from several vendors, a firewall,
wireless APs, a hypervisor, and a few unmanaged switches, and no single tool
shows how they connect. patchbay aggregates what other tools already collect
and renders one navigable picture:

- **Physical topology** — an interactive map of what is plugged into which
  port, built from LLDP/CDP neighbors, switch MAC tables, and hypervisor
  network hints, plus your declarations for what no protocol can see. Every
  edge carries its evidence: color is who reported it (switch, hypervisor,
  operator), and a dashed line means inferred rather than stated. Unmanaged
  switches are inferred from ports with many MACs and no LLDP neighbor, and
  drawn distinctly. Link thickness encodes speed, a chip on each edge names
  it (and the VLAN, on access links), port names appear on hover, a click
  opens a detail panel beside the map (address, hardware, every link and
  its ports), a zone gathers each hypervisor with its VMs and the cluster
  around them, a load view recolors edges by 24-hour utilization, and a
  service-capacity override renders as "10G (3G)".
  Node layout is interactive: drag a node to pin it (position persists
  across reloads), shift-click to unpin. Shift+drag on the background
  draws a lasso that selects a group; dragging any node in the group moves
  all of them together, spacing kept. Ctrl/Cmd+Z steps back up to 10
  position changes, including group moves.
  Firewall VPN tunnels (WireGuard, OpenVPN, IPsec) draw as type-labeled
  egress nodes hung off their firewall — status and peer, never key material.
- **Routed view** — the L3 answer to the topology's L1: networks as lanes
  reading edge → internet (or turned upright with the internet at the top),
  who routes each one, the hosts that stand in several, and where the
  default route leaves. Single-homed hosts collapse to a count per network;
  wireless clients live in one wireless box and VMs in one virtualization
  box named after the vSphere server, with the firewall inside it when it
  runs as a guest. Hosts are placed by observation — ARP, the switch MAC
  table (per VLAN learned), the controller — and IPAM only lends names and
  fills in networks nothing can observe; powered-off VMs don't count.
  Subnets reachable only through a VPN tunnel hang off the tunnel itself.
  A Protocol mode paints which networks and attachments carry IPv4, IPv6,
  or both, and an Evidence mode colors each lane by who reported it.
- **Health dashboard** — device up/down state, hardware, management IPs, and VM
  placement on cards styled to match the topology nodes, plus an alerts page
  listing everything the checks flag and since when. The nav rail carries
  device and VM totals (up, down, off, stale) onto every page. The lists of
  all AP clients and all guests show one address per row, and a **+N** after
  it lists every IPv4 and IPv6 address that the sources report: a VM's guest
  tools, the wireless controller, and the firewall's ARP, NDP, and DHCP
  tables. Device pages embed
  LibreNMS graphs (traffic and errors per port; CPU, memory, storage, and
  temperature per device; 24-hour to 1-year windows) through a server-side
  proxy, so the API token never reaches the browser. The graphs are recolored
  to the patchbay palette in transit. For each cabled port, a device page
  lists spare ports for when a switch port or module fails: free ports on any
  switch, the same one included, that carry the same VLANs, the ones at the
  cable's speed first and slower ones marked.
- **VLAN overlay** — select a VLAN to highlight it across the fabric: which
  trunks carry it, which access ports sit in it, and its gateway and subnets,
  with deep links into your IPAM. The drift page reports where IPAM records and
  live ARP or lease data disagree.
- **Alerts** — rules for device down, link down, gateway loss, missing VPN
  tunnels, stale sources, IPAM drift, config changes, and port-counter
  canaries that flag a port whose error rate jumps far above its own
  baseline. Send alerts to an Uptime Kuma push monitor or a generic webhook,
  set how often an active alert repeats, silence an alert with an expiry and
  a reason, and let a critical alert take a snapshot of the network as it
  was. You edit rules, transports, and silences on the Alerts page, and turn
  on snapshots for critical alerts on the Settings page; see
  [Notifications](docs/deployment.md#notifications).
- **Config history** — one timeline of config diffs across every device, so you
  can answer "what changed since it last worked". Rendered from Oxidized's git
  repository and from the firewall's stored config revisions.
- **Patch panels** — panels you add on the Settings page, mapped from port
  descriptions, so the wall plate and the switch port agree on record.
- **Settings page** — add the cables, names, and other facts that nothing can
  discover, by picking from the devices and ports patchbay knows. Links on the
  maps and device pages open it with the port or name filled in. Each entry can
  have a note, and the page lists who changed what.
- **Ops page** — buttons to poll a collector or trigger LibreNMS rediscovery after you
  recable something, how the last poll went, and what your env file sets, without secrets.
- **Break-glass snapshots** — `patchbay snapshot`, or the Snapshots page under
  Records (which also lists what is kept and where it is delivered), writes one
  self-contained HTML file: the interactive map, every device
  and port, links, endpoints, traffic graphs, and redacted configs, all
  openable with no connectivity. Ship the snapshot directory to storage that
  survives the network going down.

## Architecture

patchbay does not reimplement polling. Proven tools do the commodity work, and
patchbay does the aggregation, correlation, and visualization they can't:

```
devices ──► LibreNMS  (SNMP metrics, LLDP links, graphs)
        ──► Oxidized  (config backup → git)
        ──► native APIs (UniFi, OPNsense, pfSense, vSphere, phpIPAM — richer than SNMP)
                 │
                 ▼
         patchbay core (FastAPI + Jinja2 + SQLite)
         normalizer → devices / interfaces / links / endpoints / subnets / VLANs
                 │
                 ▼
         topology · routed view · health · VLAN overlay · config diffs · graph proxy · snapshots · alerts
```

The normalizer holds the correlation logic: it merges devices across sources
(the freshest status wins, a versioned OS beats a bare fingerprint, and
placeholder values never overwrite real data), applies link-evidence precedence
(LLDP, then hypervisor hint, then MAC-table inference, one cable per port,
and one cable per switch pair when a controller and LLDP label the same
port differently),
guards against CDP floods, and removes anything a source stops reporting, so a
deleted VM or an undeclared link leaves the map.

### Modularity

Collection is a plugin interface. Each source — LibreNMS, Oxidized, UniFi,
OPNsense, pfSense, vSphere, phpIPAM — is a self-contained collector that maps its source
into the shared model. Supporting new gear means writing one collector, not
changing core.

Any switch, router, firewall, or access point that LibreNMS monitors shows on
the Overview and the maps, and raises an alert when it goes down, whatever its make:
Cisco, HP ProCurve, Aruba, Juniper, MikroTik, UniFi, and the rest. The table
lists what the reference deployment runs, and has been tested on:

| Component | Live data via | Config backup |
|---|---|---|
| Netgear M4300 series | SNMPv3 + LLDP (LibreNMS) | Oxidized (SSH) |
| Brocade/Ruckus ICX (FastIron) | SNMPv3 + LLDP (LibreNMS) | Oxidized (SSH, legacy KEX) |
| OPNsense | SNMP + REST API | `config.xml` over the API, secrets redacted |
| UniFi switches, APs, and gateways | Network app API: self-hosted, or on a UniFi OS console ([not tested on a real console or gateway yet](docs/configuration.md#unifi-controllers)) | controller autobackup |
| VMware vSphere / ESXi 7 | pyVmomi | n/a |
| Unmanaged switches | inferred from MAC tables | n/a |
| phpIPAM | REST API | n/a |

Two things need more than LibreNMS. Per-port VLANs come from the config
backups, which patchbay reads for the two switch families above. A firewall's routes, gateways,
and tunnels come from its own API.

Third-party collectors install as their own packages through the
`patchbay.collectors` entry-point group, with no core edits. To write one, copy
the [starter plugin](examples/starter-plugin/). For more detail,
read [docs/architecture.md](docs/architecture.md) for the spec and roadmap,
[docs/pluggability.md](docs/pluggability.md) for the component architecture and
how other vendors' gear plugs in, [docs/collectors.md](docs/collectors.md) for
the collector authoring guide, and [CONTRIBUTING.md](CONTRIBUTING.md) if you
want to add support for your own hardware.

## Operator declarations

Add the facts no protocol can discover on the **Settings** page. All are optional:

| On **Settings** | What you add |
|---|---|
| Cables | cables to devices that report nothing |
| Same device, different name | other names that sources use for a device, such as its serial number |
| Unmanaged switches | ports that lead to an unmanaged switch |
| Management controllers | a BMC, iDRAC, or CIMC, and its server |
| Internet connections | your providers, and the port where each line arrives |
| Lines slower than their port | the real speed of a service slower than its port |
| Trunks that carry only some VLANs | the VLANs on a trunk that doesn't carry all of them |
| Patch panels | what a panel position looks like in port descriptions |
| Order on the Routed map | the networks that come first there |

When you delete a cable you added, the next poll removes it from the maps. For more
about each one, see
[docs/configuration.md](docs/configuration.md#operator-declarations).

patchbay keeps these settings in its database, so
[back it up](docs/deployment.md#back-up-and-restore). To load them from a file or
keep them in version control, use `patchbay settings import` and
`patchbay settings export`; see
[The settings file](docs/configuration.md#the-settings-file).

patchbay checks your declarations against the network on every poll. When
current discovery contradicts one, the observation wins and the Settings page
reports the stale declaration. A port carries one cable, so patchbay never draws
both. An old report that patchbay keeps only because the host is powered off
gives way to the declaration instead.

One port is an exception, because no protocol can describe it: a mirror or SPAN
destination transmits copies of other ports' traffic, so its MAC table
describes the rest of the fabric instead of what it's cabled to. patchbay finds
these in the device config, excludes them from inference, and labels them on
the map. Only a declaration can say where such a port leads.

## Roadmap

The next goal is 1.0: a one-step install with managed upgrades
([#311](https://github.com/dsmorgan/patchbay/issues/311)). The first four
phases of the
[install and lifecycle plan](docs/plan/install-lifecycle.md) are built and
released: one stack file that you never edit, with engines that patchbay sets
up, upgrade checks inside the image, devices and their credentials on
**Settings** with a setup wizard, and a Podman path through Quadlet units. A
[slide deck](https://dsmorgan.github.io/patchbay/plan/install-lifecycle.html)
draws the architecture today, at the target, and at the north star. Before 1.0
ships, a hand run of a new install on Podman 5 and a rootful install, the
upgrade baseline ([#441](https://github.com/dsmorgan/patchbay/issues/441)),
and the findings of the
[plan review](https://github.com/dsmorgan/patchbay/issues/499) are left. After
1.0, native config backup and native SNMP collection replace the engines.

For the earlier phases and their status, see the
[phased roadmap](docs/architecture.md#phased-roadmap).

## Site configuration is never in this repo

All deployment-specific data — hostnames, IPs, credentials, SNMP communities,
device serials, collected configs, snapshots, and fixtures captured from real
networks — lives outside this repository, in env files, settings files,
databases, and a private site-config repo. The `.gitignore` guards the common paths, but the rule is
absolute: **if it describes a real network, it doesn't get committed here.**

## License

[MIT](LICENSE)

Bundled third-party components — the IBM Plex Sans typeface and D3 — keep
their own licenses; see [NOTICE](NOTICE).
