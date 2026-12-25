<img src="docs/mark.svg" alt="" width="120">

# patchbay

[![Test](https://github.com/dsmorgan/patchbay/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/dsmorgan/patchbay/actions/workflows/test.yml)
[![Stack test](https://github.com/dsmorgan/patchbay/actions/workflows/stack-test.yml/badge.svg?branch=main)](https://github.com/dsmorgan/patchbay/actions/workflows/stack-test.yml)
[![Release](https://img.shields.io/github/v/release/dsmorgan/patchbay)](https://github.com/dsmorgan/patchbay/releases/latest)
[![License: MIT](https://img.shields.io/github/license/dsmorgan/patchbay)](LICENSE)
[![Container](https://img.shields.io/badge/container-ghcr.io%2Fdsmorgan%2Fpatchbay-blue)](https://github.com/dsmorgan/patchbay/pkgs/container/patchbay)

patchbay is one web console for a small network or homelab. It reads what your
monitoring, config backup, firewall, wireless, hypervisor, and IPAM tools
already collect, and shows how everything connects, what's down, and what
changed. It's read-only toward your network.

**[Open the live demo](https://dsmorgan.github.io/patchbay/demo-snapshot.html)**,
a snapshot of a fictional network, to see it without installing anything.
The [changelog](CHANGELOG.md) lists what each release has.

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

You need Docker Engine 24.0 and Docker Compose 2.20.1, or later. The images run
on amd64 and arm64. The first start downloads about 530 MB of images, which take up to about 2.7 GB of disk.
Have ready a switch with read-only SNMP and LLDP on, or a local **View Only**
account on your UniFi controller.

The log ends with a setup code. Open `http://<this host>:8113/setup`, enter
the code, and choose a password; sign-in is on from then. The setup screens add
your first devices.

## Find your task

Each link goes to the steps.

| To do this | Read |
|---|---|
| Install with Docker Compose | [Quick start](docs/deployment.md#quick-start) |
| Install with Podman | [Run patchbay with Podman](docs/podman.md) |
| Use a LibreNMS and Oxidized that you already run | [Set up with your own engines](docs/deployment.md#set-up-with-your-own-engines) |
| Back up and restore (the database and its key file) | [Back up and restore](docs/deployment.md#back-up-and-restore) |
| Upgrade | [Upgrade](docs/deployment.md#upgrade) |
| Stop or remove it | [Tearing down](docs/deployment.md#tearing-down) |
| Add a source, such as a firewall or hypervisor | [Data sources](docs/configuration.md#data-sources) |
| Add devices | [Devices](docs/configuration.md#devices) |
| Add cables and other facts that nothing can discover | [Operator declarations](docs/configuration.md#operator-declarations) |
| Get alerts | [Notifications](docs/deployment.md#notifications) |
| Use HTTPS or a reverse proxy | [Use HTTPS or a reverse proxy](docs/deployment.md#use-https-or-a-reverse-proxy) |
| Reset a forgotten password | [Reset a lost password](docs/deployment.md#reset-a-lost-password) |
| Connect an AI assistant over MCP | [MCP endpoint](docs/configuration.md#mcp-endpoint) |
| Install a plugin | [Install a plugin](docs/deployment.md#install-a-plugin) |
| Write a plugin | [Starter plugin](examples/starter-plugin/) and [Writing a collector](docs/collectors.md) |
| Fix something that's wrong | [Troubleshoot](docs/deployment.md#troubleshoot) |

## What it does

A homelab collects switches from several vendors, a firewall, access points, a
hypervisor, and a few unmanaged switches, and no single tool shows how they
connect. patchbay puts them in one picture:

- **Topology map:** what's plugged into which port, from LLDP and CDP
  neighbors, MAC tables, hypervisor hints, and what you add yourself. Each link
  shows who reported it and whether it's inferred. Views show VLANs and load,
  and you can drag devices into place.
- **Routed map:** which networks exist, who routes each one, which hosts are in
  several, and where the default route and VPN tunnels leave.
- **Health:** what's up or down, device pages with LibreNMS graphs, and spare
  ports to move a cable to when a port fails.
- **Alerts:** device and link down, gateway loss, missing VPN tunnels, stale
  sources, port errors, IPAM drift, and config changes, sent to Uptime Kuma or
  a webhook.
- **Config history:** one timeline of config diffs across your devices.
- **IPAM drift:** where IPAM records and live addresses disagree.
- **Patch panels:** panel positions read from port descriptions.
- **Snapshots:** one self-contained HTML file with the map, devices, ports,
  traffic graphs, and redacted configs, which opens with the network down.
- **Plugins:** another source is a separate package, with no core edits.

### Operator declarations

Some facts no protocol reports, such as a cable to a powered-off server or your
internet provider. You add them on **Settings**, and patchbay checks them
against the network on each poll. See
[Operator declarations](docs/configuration.md#operator-declarations).

## What it reads and what's tested

LibreNMS and Oxidized do the SNMP polling and config backup. patchbay reads
both, and the APIs of UniFi, OPNsense, pfSense, vSphere, and phpIPAM, and
correlates them. [The architecture](docs/architecture.md) describes how.

Any switch, router, firewall, or access point that LibreNMS monitors shows on
the Overview and the maps, and raises an alert when it goes down, whatever its
make: Cisco, HP ProCurve, Aruba, Juniper, MikroTik, UniFi, and the rest.
If LibreNMS doesn't recognize one, [choose its role](docs/configuration.md#device-roles).
The table lists what the reference deployment runs, and has been tested on:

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
backups, which patchbay reads for the two switch families above. A firewall's
gateways, tunnels, and routes come from its own API. pfSense isn't in the
table, because the reference deployment doesn't run it: patchbay doesn't read
its routes, or [its OpenVPN and IPsec tunnels
yet](https://github.com/dsmorgan/patchbay/issues/226).

## What it never does

patchbay never changes a network device: it pushes no config and no commands
that write. Give it and the engines read-only accounts on your devices. It
writes in these places only:

- Its own database, key file, backups, and snapshots, and the alerts it sends.
- The LibreNMS and Oxidized that the stack file runs for it, where it manages
  the devices, their credentials, and their settings.
- A LibreNMS that you run yourself, in two ways: a rediscovery that you request
  on **Ops**, and an IP override that
  [pins each device to its DNS address](docs/deployment.md#keep-monitoring-through-a-dns-outage),
  so that monitoring survives a DNS outage. Pinning is on by default. To turn it
  off, set it to `off` on **Settings**, or give patchbay a read-only token.

[ADR-0007](docs/adr/0007-managed-engines.md) sets these limits.

## Try it without a network

`patchbay demo` writes a fictional network into `demo.db`, with no credentials
and nothing real in it. From a [checkout](#run-from-a-checkout):

```sh
uv run patchbay demo                          # writes ./demo.db
PATCHBAY_DB=demo.db uv run patchbay web       # dashboard on :8080
PATCHBAY_DB=demo.db uv run patchbay snapshot  # one self-contained HTML file
```

With Docker and Python 3.9 or later, one script runs the demo in a container
and opens it in your browser. Press Ctrl-C to remove it:

```sh
./scripts/demo.py                             # python scripts\demo.py on Windows
```

`--build` runs the code in your checkout instead of the published image, `-d`
leaves the demo running, and `--stop` removes it.

## Run from a checkout

Use a checkout to try the CLI or write a collector, and the container for
anything you intend to keep running. You need Git and
[uv](https://docs.astral.sh/uv/):

```sh
git clone https://github.com/dsmorgan/patchbay.git
cd patchbay
uv sync --locked --extra web
cp .env.example .env                          # fill in the tools you already run
uv run patchbay poll                          # run every configured collector
uv run patchbay web                           # dashboard on :8080
```

Every variable in `.env` is optional. A checkout runs only what you start, so
**nothing polls again until you schedule `patchbay poll`** with cron, systemd,
or launchd, or run `patchbay poller`. See the
[configuration reference](docs/configuration.md).

## Roadmap

Each release upgrades from 0.49.0 or later. 0.52.0 is the next one, and it
removes the upgrade code that nothing uses anymore. When patchbay is
feature complete for 1.0, 0.90.0 is the release candidate, which gets fixes
only, and 1.0 follows it. The [1.0
milestone](https://github.com/dsmorgan/patchbay/milestone/1) lists the open
work. After 1.0, the plan is for native config backup and native SNMP collection
to replace the engines.

For the earlier phases and their status, see the
[phased roadmap](docs/architecture.md#phased-roadmap).

## License and credits

patchbay is under the [MIT License](LICENSE). The bundled IBM Plex Sans typeface
and D3, and the engine images, keep their own licenses; see [NOTICE](NOTICE).

To contribute, such as a collector for your own hardware, see
[CONTRIBUTING.md](CONTRIBUTING.md). No real network data goes in this repo.
