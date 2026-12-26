# Writing a collector

A collector maps one data source into patchbay's shared model. Everything a
collector needs to know is in this file; nothing in core has to change to add
one.

To start a plugin, copy the [starter plugin](../examples/starter-plugin/):
a package, its tests, a made-up server to read, and a Dockerfile.

## The contract

```python
class Collector(Protocol):
    name: str                                              # unique slug
    kind: str                                              # optional: what kind of source it is
    title: str                                             # optional: what the pages call it
    contract_version: int                                  # the contract it was written for
    settings_fields: tuple                                 # the settings it needs, or ()
    def configured(self, settings) -> bool: ...            # optional
    def collect(self, settings, conn) -> str: ...          # one poll cycle
```

- patchbay polls your source once someone has filled in the [settings that you
  declare](#declare-your-settings). If you declare none, with
  `settings_fields = ()`, it polls your source as soon as your plugin is installed. An
  optional `configured` can still say no, for a reason of its own. It must return
  `False` then, and not raise.
- `collect` runs inside a transaction the caller manages: it is committed
  after your return and **rolled back if you raise**. Raise freely on API
  failure — a half-finished collection must never land. Never call
  `conn.commit()` yourself.
- A `collect` that returns counts as your source's successful collection:
  the top bar, `/ops`, the MCP `freshness` tool, and the `stale-source`
  alert measure your source's age from it. One that raises doesn't, so a
  source that keeps failing turns stale and stays stale. Once configured,
  your source is listed even before its first success.
- **Fetch first, then write.** The transaction takes SQLite's write lock at
  your first write and holds it until the caller commits, so make every
  network call before your first write and keep the write phase free of
  I/O. Reads (`SELECT`) don't take the lock and may come at any point.
  While a collector holds the lock, every save in the web UI waits on it
  (polls never overlap: a lease in the database keeps them apart). A
  collector that interleaves requests and writes still works, but it locks
  the UI out for the length of its collection. The built-in collectors each
  fetch into memory, then write.
- **Read only.** patchbay never changes a network device, so a collector
  sends reads and nothing else: GET, or your SDK's equivalent query calls. A
  login that opens a session, like the UniFi collector's, is the one
  exception. If an API offers a read as either GET or POST, as OPNsense's
  `search*` endpoints do, use GET. For a built-in collector,
  `tests/test_read_only.py` lists every path it may request and fails on
  any other method, so a new endpoint goes on that list in the same change.
- Return a one-line human summary (`"5 devices, 209 ports"`); it shows on
  `/ops` and in poll logs.
- **Sources are polled one at a time,** `monitoring` sources first, then the rest
  by name. If you give a device the same name as another source does, the source
  polled last sets its fields.
- **Limit every network call,** in total time and in size. A hung collector
  holds up the whole poll. After 20 minutes, `patchbay poll`, which the poller runs too,
  ends itself: what your `collect` wrote is undone, and the log shows the line where it
  hangs. The next poll fails your source without calling it, and polls the others. After
  an hour, or when someone runs `patchbay poll --source NAME`, patchbay tries it
  again. For HTTP, use `patchbay.limits.poll_client(settings, NAME, timeout=20)`: an `httpx.Client`
  with the limits of the built-in collectors and the operator's certificate
  check. A plain `httpx` timeout covers each step, not the whole answer, so a
  server that keeps sending a little never reaches it. Unlike a plain
  `httpx.Client`, don't share this one between threads.

### What kind of source it is

patchbay ranks, labels, and colors a source by its `kind`, never by its name.
A plugin that sets one gets the treatment of a built-in source of that kind,
with no change in core:

```python
class ProxmoxCollector:
    name = "proxmox"
    kind = "hypervisor"
    title = "Proxmox VE"
    contract_version = 4
    settings_fields = (Address("address", "Address"), Secret("token", "API token"))
```

| `kind` | Built-in sources | What it decides |
|---|---|---|
| `monitoring` | LibreNMS, Oxidized | its device records are the strongest |
| `controller` | UniFi | its links are a [controller's](#link-source-tiers); its hardware models win |
| `firewall` | OPNsense, pfSense | a network that it reports counts as firewall evidence on the routed view |
| `hypervisor` | vSphere | its links are [hints](#link-source-tiers); its hardware models win; its hosts get the cluster box on the maps |
| `ipam` | phpIPAM | a network that it reports counts as documentation on the routed view |
| `dhcp-dns` | none yet | a network that it reports counts as documentation on the routed view, as an `ipam` source's does. An `ipam` source's record of a network or an address wins, and its VLAN names do too; see [DHCP and DNS servers](#dhcp-and-dns-servers) |
| `cable` | none yet | its links are [cables that count as real](#link-source-tiers) |
| `other` | none | the kind of a plugin that sets none |

When records of one device merge, the kinds rank in the table's order: a
field comes from the strongest source that has it. In one kind, a built-in
source is first, then plugins by name. Sources of kind `other` are last, the
freshest record first.

That merge is for records under different names, such as `sw1` and
`sw1.example.net`. **Two sources that use the same name write one record**, and
each field has the value of the source that wrote it last. A poll runs the
`monitoring` sources first, so any other source, which knows its own hardware,
writes after them. Pass `None` for a field that you don't know, and never a guess: a
guess would replace what another source read.

patchbay stores the kind and title with each successful poll, in the
`source_kinds` table. So the pages, snapshots, and a copy of the database
stay the same where the plugin isn't installed. A title is one line of up to
40 characters. The map's **Evidence** view, the device page, **Ops**, and
**Settings > Sources** show it; without one they show the name.

### Names you can't use

`name` is 1 to 40 characters: lowercase ASCII letters, digits, and hyphens,
starting with a letter. patchbay doesn't load a plugin whose name is anything
else, a built-in source's, another plugin's, or a word that patchbay uses
itself, such as `lldp`, `declared`, `fdb-uplink`, `inference`, `config`,
`patchbay`, or `vsphere-hint` (`link_sources.RESERVED` has the list).

A word that patchbay starts to use for itself later has a character that your
name can't have, such as an underscore, so it can't clash with your plugin. A
later release can add a built-in source, though, and a plugin with that
source's name then no longer loads. If the product could get one, choose a name
such as `acme-proxmox`.

A plugin may still *write* links with `source="lldp"`; see
[Link source tiers](#link-source-tiers).

### Contract versions

`contract_version` is the version of this contract that you wrote your plugin
for. Without it, patchbay assumes 1. Your plugin doesn't load, and
**Settings > Sources** says why, in these two cases:

- Your version is higher than patchbay's own (`collectors.CONTRACT_VERSION`). The
  message asks for a newer patchbay.
- Your version is lower than the oldest one that patchbay still takes
  (`collectors.OLDEST_VERSION`, now 4). The message asks for a newer plugin.
  What the plugin stored before stays.

A plugin whose `kind` isn't in the table above doesn't load either. patchbay
doesn't treat it as `other`, because its links and records would then rank
wrong with no sign of it. A new kind always comes with a new contract version,
so a plugin that uses one sets that version, and an older patchbay says that it
needs an upgrade.

| Version | Adds |
|---|---|
| 1 | `name`, `configured`, `collect`, and `poll_mode` |
| 2 | `kind`, `title`, and `contract_version` ([#641](https://github.com/dsmorgan/patchbay/issues/641)), [`db.save_passthroughs`](#pass-throughs) ([#642](https://github.com/dsmorgan/patchbay/issues/642)), and a [helper](#writing-into-the-model) for everything else that a collector stores ([#643](https://github.com/dsmorgan/patchbay/issues/643)) |
| 3 | `settings_fields`, `settings.values_for`, and `test_connection` ([#644](https://github.com/dsmorgan/patchbay/issues/644)) |
| 4 | `db.load_state` and `db.save_state`. Requires `settings_fields`, and checks numbers and statuses ([#717](https://github.com/dsmorgan/patchbay/issues/717)) |
| 5 | [`db.save_links`](#replacing-your-links), for the links under your own name, and [`db.retire_interfaces`](#replacing-the-ports-that-you-report) without a `prefix` ([#766](https://github.com/dsmorgan/patchbay/issues/766)). `device` on `db.save_gateways` ([#767](https://github.com/dsmorgan/patchbay/issues/767)) |

A version 4 plugin needs no change. Set `contract_version = 5` if your plugin uses
something that version 5 adds, so that an older patchbay says that it needs an upgrade.

To move a plugin from version 3 or earlier to 4:

1. Set `contract_version = 4`.
1. Declare every setting in [`settings_fields`](#declare-your-settings), and read
   it with `settings.values_for(self.name)`, and not from environment variables. If
   your plugin has no settings, set `settings_fields = ()`.
1. Map your source's statuses to the ones in [the fields](#the-fields), such as
   `online` to `up`, and `offline` to `down`. Any other word raises.
1. Pass `None` for a number that you don't have. `""` and `"auto"` raise.
1. Pass times in seconds. One in microseconds or nanoseconds raises, and so does a time
   more than a day in the future in `db.record_rates` and `db.record_boot`.
1. Tell your users to install the new version right after they upgrade patchbay.
   patchbay 0.50.0 doesn't load a version 4 plugin, and 0.51.0 doesn't load an earlier one. Until
   both are upgraded, your source isn't polled: after about 2 hours its links
   expire, and alerts for its devices can open.

Until patchbay 1.0, a minor release can change the contract, and the changelog
says how. From 1.0, a minor release only adds to it.

## Four rules that keep the model honest

1. **Own your rows.** Write with `source=<your name>`, and never touch another
   collector's rows. The `db` helpers see to both.
2. **Prune what your source stops reporting**, but never on an empty or failed
   response. An upsert-only store rots: no row lies, rows just never leave.
   Pass what you read to the helpers that [replace your
   rows](#replace-what-you-reported), and `None` for what you couldn't read.
   A truthy answer of another shape, such as a 200 error envelope, is no
   listing. For devices, call `db.retire_devices` before you write this
   poll's links. Link evidence also ages out on its own, after 2 hours, or 24
   for a hint.
3. **Retract what a better source supersedes.** Rule 2 covers your source
   changing its mind. This rule covers a row that was right when you wrote it
   and became wrong once another collector arrived — for example, generic
   hypervisor labels for a firewall VM's NICs, which that firewall's own
   collector later names properly. Operators add integrations over time, so
   write the retraction when you write the row, not after someone reports two
   of everything. [CONTRIBUTING.md](../CONTRIBUTING.md) describes how to test
   for this.
4. **Never resolve conflicts.** If your source names a device differently from
   another source, write your name anyway. The normalizer canonicalizes names,
   merges duplicates by source priority, and supersedes weaker link evidence.
   A collector that tries to be clever about identity fights it.

## Writing into the model

**Write with the `db` helpers, and never with SQL.** The helpers on this page
are the contract: from 1.0, their arguments only grow. The tables behind them
aren't part of it, and any release can change them. Don't read the tables
either.

No helper commits. A call that raises leaves your rows as they were. These raise
`TypeError` or `ValueError`, with a message that names the field:

- a field that the helper doesn't have
- a number that isn't one: see [the fields](#the-fields)
- a status that isn't in the list
- a list or a dict where text belongs

patchbay doesn't check everything. `db.upsert_device`, `db.upsert_interface`, and
`db.upsert_endpoint` store an address, a MAC, or a role as you pass it. One that
patchbay can't read matches nothing.

- `source` is your collector's own name. During a poll, any other name raises.
- A VLAN number is from 1 to 4095.
- `db.save_subnets` and `db.save_ipam_addresses` store addresses in their short
  form, so `2001:DB8:0::1` becomes `2001:db8::1`.

### Add or update

These upsert by natural key, so repeated polls converge:

| Helper | Key | Notes |
|---|---|---|
| `db.upsert_device(conn, name=…, source=…, **fields)` | name | returns device id; `None` fields mean "no opinion" and never overwrite. patchbay sets `last_seen` itself |
| `db.upsert_interface(conn, device_id=…, name=…, **fields)` | (device, name) | speeds in bps; use `""` (not `None`) to clear a text field. An `up` port's `speed_bps`, if it can be a link's rate (`ports.link_rate`), also sets `last_speed_bps`, which a down port keeps. Pass `last_speed_bps` for a down port only when your source reports the speed it ran at: it fills only a gap, and what patchbay saw wins. Pass `rated_speed_bps` when the port's name states its class (`ports.rated_speed`), `0` to clear it |
| `db.upsert_link(conn, a_device=…, a_interface=…, b_device=…, b_interface=…, source=…)` | whole row | stored direction-normalized; `"?"` = unknown port. It only adds: a link that you stop writing ages out. To remove one under your own name at once, use [`db.save_links`](#replacing-your-links) |
| `db.upsert_endpoint(conn, mac=…, source=…, **fields)` | mac | MAC lowercased; `None` fields never overwrite; a `hostname` you pass replaces a name IPAM lent, and IPAM stops refreshing it |
| `db.upsert_vm(conn, name=…, source=…, host=…, status=…, **fields)` | name | a VM on `host`; returns `None` when the VM is another source's device; see [VMs](#vms-their-adapters-and-their-vlans) |
| `db.save_sightings(conn, source=…, kind=…, rows=[(mac, ip, hostname), …])` | (mac, ip, kind, source) | one call per listing; `hostname` is optional; see [Address sightings](#address-sightings) |
| `db.save_addresses(conn, source=…, how=…, rows=[(mac, ip, nic), …], macs=[…])` | (mac, ip, how, source) | addresses that the pages list and nothing judges; see [Further addresses](#further-addresses) |
| `db.upsert_subnet(conn, cidr=…, source=…, **fields)` | cidr | takes the network over from any other source, and never removes it. Use `db.save_subnets` instead |
| `db.save_config(conn, source=…, device=…, document=…, keep=settings.config_keep, secrets=[…])` | adds a revision when the config changed | see [Config history](#config-history) |
| `db.save_raw(conn, source=…, endpoint=…, payload=…)` | — | raw API payload for debugging; kept for an hour, and the newest of each `(source, endpoint)` for up to 7 days |
| `db.record_rates(conn, device, iface, in_bps=…, out_bps=…, in_errors=…, …)` | appends one sample | a port's rates for the load view and the port canaries; see [Reporting port rates](#reporting-port-rates) |

#### The fields

Every field is optional, and `None` means that you don't know it. A number can also
be text that spells one, such as `"1000"`. `True`, `False`, NaN, infinity, an empty
text, and a text with a unit raise `TypeError`.

`db.upsert_device`, and `db.upsert_vm` without `role` and `parent`:

| Field | Value |
|---|---|
| `status` | `up`, `down`, or `unknown`. Only `down` raises the device-down alert |
| `role` | see [Device roles](#device-roles) |
| `parent` | the name of the device that a VM runs on |
| `mgmt_ip` | the management address, without a prefix |
| `vendor`, `model`, `os`, `serial` | text |
| `temperature` | number: degrees Celsius |
| `cpus` | number: cores |
| `mem_bytes` | number: bytes |

`db.upsert_interface`, which also takes `source` and `reports_rates`:

| Field | Value |
|---|---|
| `oper_status` | `up`, `down`, `unknown`, `testing`, `dormant`, `notPresent`, or `lowerLayerDown`. patchbay treats `lowerLayerDown` as down |
| `admin_status` | `up`, `down`, `unknown`, or `testing` |
| `speed_bps`, `last_speed_bps`, `rated_speed_bps` | number: bits per second |
| `in_bps`, `out_bps` | number: the current rate, in bits per second |
| `last_change` | number: epoch seconds. A time that is far out of range, such as one in nanoseconds, raises `ValueError` |
| `ifindex` | number: SNMP's index of the port |
| `mac`, `description` | text |
| `ip`, `ip6` | an address, with or without a prefix. It wins over the one that LibreNMS lists: see [Interface addresses](#interface-addresses) |

If your source reports current rates, pass `reports_rates=True`. A rate of `None` then
clears the stored one. Without it, `None` keeps the last rate.

`db.upsert_endpoint`:

| Field | Value |
|---|---|
| `ip` | an address |
| `hostname` | text |
| `device`, `interface` | where it is: a switch and its port, or an access point and its wireless network |
| `vlan` | number |

#### Port names

patchbay tells what a port is from its name, in any case (`port_kind` in
`src/patchbay/ports.py`). For example, only a physical port can be a spare one:

| A name such as | Is |
|---|---|
| `lag 1`, `po1`, `port-channel1`, `trk1`, `lg1` | a link aggregation |
| `vlan10`, `vl10`, `ve 10`, or any name that ends in a dot and a number, such as `em0.20` | a VLAN interface |
| `vmk0`, `vswif0`, `Network adapter 1` | a hypervisor's own, or a VM's adapter |
| `lo`, `loopback0`, `cpu`, `enc0`, `pflog0`, `pfsync0`, `gif0`, `gre0`, `wg0`, `ovpns1`, `tun0`, `tap0` | virtual |
| anything else | physical |

Use the names that the device itself uses. If one of them reads as another kind, such as a
physical port that ends in `.1`, write it with another separator, and the same way in
every call.

### Replace what you reported

Each of these replaces everything that your source reported before with `rows`,
so pass the full list on every poll, in one call:

| Helper | A row | What it stores |
|---|---|---|
| `db.save_vlans(conn, source=…, rows=…)` | `(number, name)` | the VLANs you know. The name can be `None`. An `ipam` source's name wins, and any other only fills a gap |
| `db.save_device_vlans(conn, source=…, rows=…, unread=…)` | `(device, number)` | the VLANs that a device carries, when you can't tell the ports |
| `db.save_port_vlans(conn, source=…, rows=…, unread=…)` | `(device, interface, number, tagged)` | the VLANs of each port; `tagged` is optional, `False` without it |
| `db.save_port_roles(conn, source=…, rows=…, unread=…)` | `(device, interface, role, detail)` | ports with a special purpose; see [Port roles](#port-roles) |
| `db.save_adapter_vlans(conn, source=…, rows=…)` | `(mac, number, network)` | the VLAN of each VM's or host's virtual adapter; `network`, the port group or bridge, is optional |
| `db.save_mac_table(conn, source=…, rows=…, unread=…)` | dict: `device`, `interface`, `mac`; optional `vlan`, `seen_at`, `aged` | which switch port learned each MAC; see [MAC tables](#mac-tables) |
| `db.save_gateways(conn, source=…, rows=…, device=…)` | dict: `name`; optional `address`, `status`, `loss`, `delay` | a firewall's gateways. `down` and `offline` raise an alert, and `not monitored` doesn't. `device`, optional, is your name for the firewall or router that they're on, which **Overview** shows on each gateway's card. Two sources' gateways with the same name count as one gateway |
| `db.save_routes(conn, source=…, rows=…, unread=…)` | dict: `device`, `destination`; optional `gateway`, `interface`, `proto`, `flags` | a router's routes. A `default` destination needs its `proto`, `ipv4` or `ipv6` |
| `db.save_tunnels(conn, device=…, source=…, type_=…, rows=…)` | dict: `name`; optional `peer`, `interface`, `status`, `last_handshake`, `detail`, `allowed_ips` | the VPN tunnels of one type on one device: `wireguard`, `openvpn`, `ipsec`, or `vpn`. `status` is `up`, `down`, `idle`, or `not monitored` when nothing checks the tunnel, so that an expected one raises no alert for it. Never pass key material |
| `db.save_subnets(conn, source=…, rows=…)` | dict: `cidr`; optional `description`, `vlan` | the networks you know. An `ipam` source owns a shared one, and otherwise the source whose [kind](#what-kind-of-source-it-is) ranks higher. Yours then only fills in what that one leaves out |
| `db.save_ipam_addresses(conn, source=…, rows=…)` | dict: `ip`; optional `hostname`, `mac`, `subnet`, `description`, `state` | an address manager's records, which drift compares with the network. `state` is `offline`, `used`, `reserved`, or `dhcp`. An `ipam` source's record of an address wins over any other source's, and is then the whole record: yours fills in nothing. See [DHCP and DNS servers](#dhcp-and-dns-servers) |
| `db.save_passthroughs(conn, source=…, rows=…)` | `(device, interface, device, interface)` | the two ports of gear that no switch can see; see [Pass-throughs](#pass-throughs) |
| `db.save_links(conn, source=…, rows=…, unread=…)` | `(device, interface, device, interface)` | the links under your own name; see [Replacing your links](#replacing-your-links) |

These remove what your source no longer lists. `keep` is what it lists now:

| Helper | What it removes |
|---|---|
| `db.retire_devices(conn, source=…, keep=[name, …], roles=[…])` | your devices, with their ports, links, and pass-throughs. The clients of an access point that goes, and the wireless clients of another device that goes, such as a router with Wi-Fi, are on no device, and keep their names and addresses. `roles` limits it, for a source that lists its hosts and its VMs apart. Returns the names. Raises `ValueError` when you have devices and `keep` names none of them, because `keep` then probably holds IDs or labels. Another source's device doesn't count |
| `db.retire_interfaces(conn, source=…, device=…, keep=[port, …], prefix=…)` | the device's ports whose names start with `prefix`, such as `Network adapter `. A port that LibreNMS reports stays. After a `prefix` that ends in a digit, a longer number doesn't match: `Network adapter 1` leaves `Network adapter 10` alone. Without a `prefix`, see [Replacing the ports that you report](#replacing-the-ports-that-you-report) |
| `db.retire_clients(conn, source=…, keep=[mac, …])` | nothing: it takes a wireless client that left off its [access point](#wireless-clients). The client keeps its name and address. Returns how many |

#### Replacing the ports that you report

If your port names share no prefix, such as `enp1s0` and `br-lan`, leave `prefix` out
and pass every port that you report for the device:

```python
for port in ports:
    db.upsert_interface(conn, device_id=device_id, name=port, source=NAME)
db.retire_interfaces(conn, source=NAME, device="host1", keep=ports)
```

Write the ports first, then call it once for each device, with all of its ports. A
name in `keep` that isn't a stored port of the device raises `ValueError`. If you don't
catch it, your source's whole poll fails, and its last good data stays. patchbay can't
detect the wrong order for ports that are already stored: a port that you drop then
never goes.

patchbay stores the list. A port goes, with your links on it, only when all of these
are true:

- It was in `keep` at your earlier call for this device, and isn't now. So a port that
  you wrote and never listed stays, as does a port from before your first call.
- No source other than LibreNMS wrote it since that call.
- LibreNMS doesn't report it. If LibreNMS does, the port stays until LibreNMS stops
  listing it too, and then goes as any port does that LibreNMS drops: after about a
  day of polls, unless a cable that patchbay watches ends on it.

patchbay can't tell who else has a port of the same name. A shared port can go if the
other source wasn't polled since your last call. It comes back at that source's next
good poll.

#### Replacing your links

`db.save_links` takes every link that you report under your own name, as `(device,
interface, device, interface)`, the two ends in either order, with `"?"` for an unknown
port. A link that you leave out goes at once, and doesn't wait to age out:

```python
db.save_links(conn, source=NAME, rows=[("adapter-a", "eth0", "sw1", "1/0/5")])
```

It replaces every link under your name, also those that you wrote with
`db.upsert_link`, and no other source's.

It doesn't take `lldp` links, which [several sources share](#link-source-tiers). Write
each with `db.upsert_link(…, source="lldp")`. One that you stop writing ages out after
2 hours, as the built-in collectors' do.

If you ask each device apart, pass `unread`, the devices that didn't answer. A link with
an end on one of them isn't removed by this call. It still ages out after 2 hours if no
later call lists it, unless a device on it is down.

`None` changes nothing, and `[]` says that you have no links. Call it after
`db.retire_devices`.

#### Wireless clients

Write each connected client with `db.upsert_endpoint`, with its access point as
`device` and the wireless network's name as `interface`. Leave `device` out, or
pass `None`, when you don't know the access point. Then call
`db.retire_clients` once, with the MACs of all of them.

A client that isn't in `keep` leaves your access points, and also the place where
you listed it at your last call, such as an access point that another source
owns, or a router with Wi-Fi. It stays where it is in these cases:

- It has moved since, for example to a switch port.
- Another source listed it, with an access point, in its own
  `db.retire_clients` call in the last 2 hours, or in the last two poll
  intervals if those are longer. It leaves at your first call after that source
  drops it too.

**`None` and an empty list differ.** `None` means that you couldn't read it:
nothing changes. An empty list means that the source answered and has none:

| Helper | `None` | An empty list |
|---|---|---|
| each `db.save_…` helper in the first table | rows stay | your rows go |
| `db.retire_interfaces` | ports stay | every port with the prefix goes, or without a prefix, every port that you listed |
| `db.retire_clients` | clients stay | none of your clients is connected |
| `db.retire_devices` | devices stay | **devices stay too**: a source that fails can answer with an empty list, and a device takes its ports, map place, and history with it. So your last device never goes this way |
| `db.save_config` | nothing is stored | nothing is stored: a device always has some config |

If your source can answer with an empty list when it fails, pass `rows or None`.

`unread` names the devices that you couldn't read this time, when you read each
one apart. Their rows stay, and everyone else's are replaced. Pass a list: `None`
raises, because it could mean no device or all of them.

**When two sources report the same thing.** For a network or an address, the
source whose [kind](#what-kind-of-source-it-is) ranks higher has the row, whichever
came first. For an address, `ipam` ranks above every other kind. A network that two
sources of one kind report goes to a built-in source, or else to the first by name.
Otherwise, the first one keeps the row until it drops it, and the next poll of the other one then writes it. A source that
someone removed or renamed no longer holds its rows: the next source that
reports one takes it over. So your poll never deletes or changes another
source's row.

A plugin that fails to load, or whose `configured()` raises, isn't removed: its
rows wait for it. If two `ipam` sources name one VLAN, the first one's name
stays until that source drops the VLAN or is removed.

Call `db.save_vlans` last of the VLAN helpers. A VLAN that you no longer list
goes only when no device, port, or adapter has it.

Link `source` values decide which row wins a port and how the map draws it.
If your collector reports links, see [Link source tiers](#link-source-tiers).

### Keep something for the next poll

To turn a counter into a rate, you need the last poll's value. Each source can
keep one JSON value:

```python
last = db.load_state(conn, source=self.name)        # None the first time
db.save_state(conn, source=self.name, value={"at": now, "received": totals})
```

- Store the time with the counters. Report no rate after a restart or a long
  gap; see [Reporting port rates](#reporting-port-rates).
  `ExampleCounters` in `tests/example_plugins.py` does this.
- The value is part of the poll. If `collect` raises, the earlier one stays.
- A dict's keys must be text. A value of more than 1,000,000 characters of JSON raises
  `ValueError`.
- `None` removes the value. It also goes at the first poll after someone deletes your
  source on **Settings**, or after your `configured` returns `False`, so don't count on it
  to be there. While your source is saved, the value stays, even if your plugin isn't
  installed or doesn't load. If your plugin has no settings, there is no source to delete,
  and the value goes at the first poll after someone removes the plugin.
- Don't keep a password or a token in it: patchbay doesn't encrypt it.

### MAC tables

`vlan` is the VLAN that the MAC was learned in: a MAC on a trunk is one row per
VLAN it talks in. Pass it when your platform reports it, because the routed view
places trunked hosts by it. Without it, the view falls back to the port's access
VLAN. If your platform keeps entries after the switch drops them, pass
`seen_at`, the time it last saw each one (UTC, ISO 8601), and `aged=True` for
one that the switch no longer has. Without `seen_at`, every row counts as seen
now.

**A bridge-wide MAC list is not a MAC table.** Some bridges, such as powerline
adapters, mesh nodes, and media bridges, list the MACs that they bridge without saying
which of their ports learned each one. Don't pass such a list to `save_mac_table`,
not on one of the adapter's ports and not on a port that you make up for the bridge.
patchbay reads each row as "this switch port learned this MAC", so it can infer an
unmanaged switch behind the adapter, and move your access points and switches onto it.

Instead, report what you know about the cabling, and keep the list with your raw
payloads. For example, `plc-a` says that it bridges two MACs, over its powerline peer
`plc-b`. Both adapters are devices that you wrote with `db.upsert_device`:

```python
# {"adapter": "plc-a", "bridged": ["02:00:5e:00:53:01", "02:00:5e:00:53:02"]}
db.save_raw(conn, source=NAME, endpoint="bridge-info", payload=bridge_info)
# the two ports that are the ends of the powerline: switches learn the hosts
db.save_passthroughs(conn, source=NAME, rows=[("plc-a", "eth0", "plc-b", "eth0")])
# only if you know which switch port the adapter is on
db.save_links(conn, source=NAME, rows=[("plc-a", "eth0", "sw1", "1/0/5")])
```

With [the pass-through](#pass-throughs) and that cable, patchbay places the hosts that
`sw1` learns on `1/0/5` behind `plc-b`, from the switch's own MAC table. A raw payload
is for debugging and is kept only for a while: no page reads it.

### Device roles

A device's `role` decides where it shows and what alerts on it. `switch`,
`router`, `firewall`, `ap`, and `hypervisor` get a card on the Overview, a node on the
map, a place in the menu's device count, and the device-down alert. If you read the role
from the device or its controller, pass it to `db.upsert_device`: yours
wins over the one that LibreNMS suggests, whichever polls last.

LibreNMS doesn't state a role. patchbay works one out from the device's type in
LibreNMS:

| Type in LibreNMS | Role |
|---|---|
| `network` | `switch`, or `router` for an operating system that runs only on routers: EdgeOS, VyOS, Vyatta, IOS XR, RouterOS (but not on a CRS or CSS switch), OpenWrt, DD-WRT, Tomato, Asuswrt-Merlin, KeeneticOS |
| `firewall` | `firewall`, except mail and web gateways, sandboxes, and sign-in servers |
| `wireless` | `ap`, a wireless controller or bridge included |
| `server` | none, except FreeBSD, which is `firewall`: OPNsense and pfSense can answer as plain FreeBSD |
| anything else, such as `storage`, `power`, or `printer` | none |

LibreNMS sets the type from the operating system. If you change it on the device's
edit page in LibreNMS, your type stays, and wins over what patchbay knows about the
operating system. For example, set a FreeBSD file server to `storage`. A
router that runs Cisco IOS or Junos is a `switch` to patchbay, because those
systems run on both. A type that you set through LibreNMS's API lasts only until
LibreNMS next discovers the device.

Two sources can know one device under different names, such as a firewall that
OPNsense's settings name by its address and LibreNMS by its host name. patchbay
merges records by name, so it keeps both. If the other source states a role, and
both records have the same management address, the LibreNMS record gets no role, so the device
isn't on the map or in the alerts twice. Once nothing has reported the other
record for two hours, it no longer counts: a new firewall at the address of an old one
gets its role. A firewall source that you set up by host name has no address to
compare.

For such a firewall:

- **Cables:** those that LibreNMS reports belong to its LibreNMS name, so the map
  doesn't draw them. To bring them back, open **Settings > Cables and names**. Under
  **Same device, different name**, add the short LibreNMS name, such as `opnsense` and
  not `opnsense.example.net`, as another name for the address, such as `192.0.2.1`.
- **Alerts:** LibreNMS reporting it down raises no device-down alert, because that
  record has no role. patchbay reports the outage when the firewall's own source
  stops answering: first as a stale source, then as a device that hasn't been
  reported for two hours.

A device without a role is on the Overview under **Other monitored devices**. It
raises no alert when it goes down. If it's on a switch port, the map shows it as a
wired host.

Someone can [choose a device's role](configuration.md#device-roles), and that wins over
every source's. Your collector keeps writing the role that it knows: patchbay lays the
choice over it after each merge.

### Interface addresses

The **Routed** map connects a router or firewall to the networks that it has an
interface address on. OPNsense and pfSense report their own addresses. pfSense also
saves the networks of its inside interfaces, except those that another source such as
IPAM has, so its map needs no other source. For every
other router, such as VyOS, MikroTik, or EdgeOS, patchbay reads the list that
LibreNMS keeps, with one request for each poll:

- Only devices with the role `router` or `firewall` get addresses. A switch, access
  point, or host doesn't, so it isn't drawn as a router, and a container bridge
  such as `docker0` stays off the map.
- If another source reports addresses for a device, patchbay stores none from
  LibreNMS for that device.
- A port holds one IPv4 and one IPv6 address. Of several, patchbay picks one on a
  network that it already knows, and the lowest of those. It doesn't draw the
  other networks of that port.
- Loopback and link-local addresses, `/32`, and `/128` are left out, and so are
  ports named like a container or VM bridge (`docker0`, `br-` and 12 hex digits,
  `podman`, `cni`, `virbr`, `veth`).
- The addresses don't add networks. A router connects only to networks that
  patchbay knows from another source, such as IPAM or a firewall.
- Being on a network doesn't make a router its gateway. On a network that a source's
  own firewall has an address on, that firewall stays the gateway.
- LibreNMS reads addresses when it discovers a device, every 6 hours by default, so
  a change shows up after that.
- If the request fails, LibreNMS lists no address at all, or it lists no ports for
  a device, the last addresses stay.
- A router or firewall with no address on a known network stands apart on the map,
  past the last network.

### Port roles

| `role` | The port |
|---|---|
| `monitor-dst` | gets mirrored traffic, so its MAC table and neighbors aren't its cable's |
| `monitor-src` | is mirrored to another port |
| `routed` | has an address of its own and no VLAN |
| `no-vlan` | is a trunk that allows no VLAN |
| `lag-member` | is part of a link aggregation |
| `stacking` | connects a stack |
| `vlans-hidden` | has VLANs that your source can't list |

`detail` is a few words for the pages, such as `member of lag 1`, and optional.

## Config history

`db.save_config` adds a device's config to the history on **Configs**, if it
changed, and returns whether it did:

```python
db.save_config(conn, source=NAME, device="fw1", document=config,
               keep=settings.config_keep)
```

- `document` is a dict or a list, nested up to 100 levels, or text that holds a
  JSON object or array. Any other text raises `TypeError`: parse XML, YAML, or a
  CLI config into a dict or a list first, because patchbay needs the structure to
  find the secrets. The order of an object's keys isn't a change; the order of a
  list is.
- **patchbay replaces each secret that it recognizes with a keyed stamp** before
  it stores anything, so a changed password still shows as a change. It hides:
  - everything below a key such as `password`, `psk`, or `api_key`
  - everything beside something that names one, as in
    `{"name": "password", "value": "…"}`, `{"path": "/wifi/psk", "new": "…"}`, or
    `{"is_secret": true, "value": "…"}`
  - every later item in a list, as in `["set", "password", "…"]`
  - all of a key or a text that names a secret, as in `password 1234`, because
    patchbay can't tell which part is the secret. Text such as
    `aaa authentication login default` goes too
  - logins and tokens in URLs, and a text that holds a key block, a hash, or a
    token with a form of its own: a JSON Web Token, a GitHub token, an AWS access
    key ID, or `Basic` with a login in base64
  - every text that holds one of your plugin's declared secrets, but only during a
    poll. A call from anywhere else, such as your own script, doesn't know them
- **It hides more than the secrets.** In an object with a key such as `value`,
  `data`, `content`, `default`, or `settings`, one name of a secret at any depth
  hides the whole object. The same goes for a `name`, `type`, or `option` that
  names one, and for a `path`, `tag`, `prompt`, or `columns` whose text does. So
  don't pass a config whose sections are called that at the top: rename them, or
  call `db.save_config` with the sections in a list. A hidden value still shows as
  a change.
- `secrets=["pin", …]` adds field names that are secrets in your source. It never
  turns a rule off.
- **What patchbay recognizes can change in any release**, also after 1.0. The rules here
  aren't part of the contract. If you know of a secret, remove it or name its field
  in `secrets`, even if patchbay hides it today.
- **What nothing names stays readable.** Remove it before the call, or name its
  field in `secrets`. Examples:
  - a password under the key `note`
  - a login without a scheme, such as `admin:…@host`
  - names and values in separate rows or lists, such as
    `[["user", "password"], ["admin", "…"]]` or `[["psk"], "…"]`
  - an item before the name, in a list of three or more
  - a value in one object whose name is in another, such as
    `[{"name": "password"}, {"value": "…"}]`
  - a value beside a command or a description that names it, such as
    `{"cmd": "set password", "arg": "…"}`. If the value's key is `value`, `data`,
    or the like, patchbay hides it
  - what is beside `custom_fields`, NetBox's name for a device's own fields, when
    a field in it holds a secret as text. patchbay hides only that field, as in
    `{"custom_fields": {"snmp_community": "…"}, "serial": "readable"}`
  - what is beside `"type": "pass"`, which is a firewall's rule, and the word
    `authoritative`
  - a name in another language or alphabet, such as `Kennwort`
  - a command's short option, such as `-p`
- Leave out what changes on its own, such as a counter, a lease, or the time of
  the export. Each revision after the first raises the **config-changed** alert.
- `None` means that you couldn't read the config, and stores nothing.
- `keep` is the setting **Config versions to keep**. The call deletes your older
  revisions of that device past it.
- `message` and `author` are optional: what the change was, and who made it. A
  text that names a secret is replaced whole, such as `Change the password`.

A device can have a history from more than one source. Each one is compared only
with its own last revision. When someone removes your plugin, its history stays.

## Link source tiers

Every link `source` belongs to a tier, which `src/patchbay/link_sources.py`
works out from the source's [kind](#what-kind-of-source-it-is). Choose what to
write by where your source learns of a cable:

| Your source | Write | Tier |
|---|---|---|
| asks the device itself for its LLDP or CDP neighbors, whatever your kind | `source="lldp"` | device |
| is a controller that relays what its devices discovered | `source=<your name>`, kind `controller` | controller |
| knows its own cables, as a powerline or media-bridge manager does | `source=<your name>`, kind `cable` | cable |
| passes on a neighbor advertisement that comes and goes, as a hypervisor does for its NICs | `source=<your name>`, kind `hypervisor` | hint |

There is nothing to add in core: the tier covers which row wins a port, cable
memory, declaration checks, discovered neighbors, spare ports, and the map's
label, color, and legend. A link that any other kind writes under its own name
is drawn, in grey and with your title, but it's in no tier: it replaces no other
link, and link-down doesn't watch it.

When two rows claim one port:

1. A declared cable, the operator's word from **Settings**, beats everything
   except live evidence of the same cable, which then stands in for it. A
   cable source never stands in: the declaration stays.
1. `lldp` beats a controller, a controller beats a cable source, a cable source
   beats a hint, and a hint beats `fdb-uplink`.
1. Each of those beats a guess. On a port where one of them reports a cable,
   patchbay doesn't draw the unmanaged switch that it inferred from the MAC
   table.

Two sources of one tier that name different cables on the same port both keep
theirs, and the map draws both: patchbay can't tell which one is right. Declare
the cable on **Settings** to settle it.

Supersede matches on port. The rows of a controller or a cable source are also
matched to `lldp` rows by device pair, because they report the operator's
port label where SNMP reports the ifName. One exception to the order: a
discovery-protocol cable whose switch port is down yields to a fresher hint
that places its host NIC on another port, because the cable moved
(`normalize._find_moves`, #291).

A link that isn't reported again expires after 2 hours, or after 24 hours
for a hint, because an advertisement comes and goes.

vSphere writes its hints as `vsphere-hint`, from before kinds. Don't copy that:
write your name. If your source fits no tier, discuss a new one before you add
it.

## VMs, their adapters, and their VLANs

A hypervisor writes each host as a device with role `hypervisor`, and each VM
as a device with role `vm` and its host as `parent`.

- **A VM can be another source's device.** When the VM is a firewall that its
  own collector reports, `upsert_device` would take its record over. Use
  `db.upsert_vm(conn, name=…, source=…, host=…)` instead. For such a device it
  only sets where the VM runs, and returns `None`. Write no ports for it then,
  and call `db.retire_interfaces` with an empty `keep` for the ones from before
  the firewall's collector came. Your poll can
  come before or after the other one.
- **Name an adapter `Network adapter N`.** patchbay then knows that no cable
  ends on it. A name such as `net0` reads as a physical port.
- **Report each adapter's VLAN** with `db.save_adapter_vlans`. A guest can't
  see its own tag, so the normalizer puts the VLAN on the guest's port with
  that MAC, unless a switch or firewall config already says otherwise. What you
  report with `db.save_port_vlans` is left alone.

## Address sightings

An endpoint row keeps one address per MAC, from whichever source wrote last.
A collector that reads addresses, such as a firewall's ARP table or DHCP
leases or a wireless controller's client list, also records each listing
with `db.save_sightings`, once per listing per poll:

```python
db.save_sightings(conn, source=NAME, kind="lease",
                  rows=[(mac, ip, hostname) for each lease])
```

`kind` says how the source knows the address: `lease` (an active DHCP
lease), `static` (a DHCP static mapping), `arp` (an ARP or neighbor
entry), or `client` (a controller's address for a client, which it snoops).
The drift report chooses each address's holder from the current sightings
in that order, so a Wi-Fi bridge whose MAC ARP shows at every address behind
it doesn't take those addresses from their leases. A MAC may have several
addresses. For each MAC in `rows`, the call deletes your earlier sightings
of that kind at addresses no longer listed; a MAC you don't list keeps its
sightings until they age out with the endpoints, after 7 days. A source that
writes endpoints without sightings still counts, ranked after every kind.
The MCP `find` tool and the **VLANs** page's live counts also read every
sighted address, so a MAC at two addresses shows at both.

`hostname` is the device's DHCP name: the hostname a lease or a wireless
controller's DHCP hostname field reports, or the one a static mapping sets.
Leave it out when the source has no such name. Never pass a controller's
client alias, a reverse-DNS name, or a name IPAM supplied; `save_sightings`
ignores any hostname on an `arp` sighting. Drift compares IPAM's hostname
with the address holder's reported hostname, taken from its current
sightings in the same kind order, and compares no hostname when the holder
reported none. The endpoint row's `hostname` stays the display name, so a
controller's alias can still name the device on pages and in `find`.

## DHCP and DNS servers

A source of kind `dhcp-dns` writes what it has like this. `ExampleDhcp` in
`tests/example_plugins.py` does all of it:

| It has | Write |
|---|---|
| an active lease | `db.upsert_endpoint` with the MAC, address, and client's name; a `lease` [sighting](#address-sightings); and an address row with only `ip` and `"state": "dhcp"` |
| a reservation | a `static` sighting, and an address row with `"state": "reserved"`, the name, and the MAC |
| a DNS record for an address | an address row with `"state": "used"` and the name |
| a DHCP range | its network, with `db.save_subnets` |

The address rows are for `db.save_ipam_addresses`. **Drift** compares them with the
network:

- **Without a row for each lease, every dynamic client shows as missing from IPAM.** Leave
  the name and the MAC out of that row. The client chooses its name, and the
  address goes to another client later, so either would show as a conflict.
- Pass one row for each address: its reservation, or else its DNS record, or else its
  lease. If several names have one address, choose one.
- A DNS record or a reservation that nothing answers at shows as documented but not
  seen, as it does for an address manager. A lease doesn't.
- When someone also runs an address manager, its record of an address wins, and your
  sightings still count as what's live. So drift shows where the two differ.
- Don't write a DNS record as a sighting or an endpoint: it doesn't say that a device is
  there.

## Further addresses

A host can have more addresses than the ones drift judges: a VM's second
IPv4 address, its IPv6 addresses, a phone's temporary IPv6 addresses. A
collector that reads such addresses records them with `db.save_addresses`,
once per listing per poll ([#579](https://github.com/dsmorgan/patchbay/issues/579)):

```python
db.save_addresses(conn, source=NAME, how="ndp",
                  rows=[(mac, ip) for each neighbor])
```

`how` says how the source knows the address: `guest` (a VM's guest tools,
through the hypervisor; pass the adapter's label as a third item, `nic`),
`client` (a wireless controller's client list), `ndp` (a firewall's IPv6
neighbor table), or `lease` (a firewall's DHCP lease listing, its IPv6
leases). The rows go to `nic_addresses`, which only the address lists
read: the **+N** beside an address on **All AP clients**, **All guests**, the
Overview's guest tables, the device page, and snapshots, and the `addresses`
field of the MCP `find` and `device` tools. Drift, placement, the maps, and
every count never read it, so an address there changes no finding. Write an
address that drift should judge as a sighting instead.

For each MAC in `rows`, and each MAC in `macs` (one your source answered for
with no address, such as a client that now has none), the call deletes your
earlier rows of that kind at addresses no longer listed; a MAC you don't
list keeps its rows until they age out with the endpoints, after 7 days.
Leave a MAC out when your source says nothing about it. The call skips
link-local (`fe80::/10`, `169.254.0.0/16`), loopback, multicast, and
unspecified addresses, strips a prefix or an IPv6 zone, and stores the
compressed form.

The lists also take each [sighting](#address-sightings) and endpoint row's
address, by MAC, under the MAC that holds the address as drift judges, so a
Wi-Fi bridge that ARP shows at the addresses behind it doesn't list them.
They name each address's sources as `<source> <kind>` (`vsphere guest`,
`opnsense ndp`, `opnsense lease`) and say when a source last reported it.
The built-in collectors report:

| Source | What it adds |
|---|---|
| vSphere | each VM NIC's addresses from `guest.net` (the guest tools), IPv4 and IPv6, with the adapter's label |
| UniFi | a client's `ipv6_addresses`, where the controller reports them; an older controller that leaves the field out changes nothing |
| OPNsense | the NDP table (`diagnostics/interface/get_ndp`), with the **Diagnostics: NDP Table** privilege, beside **Diagnostics: ARP Table** for the ARP table, and IPv6 leases from Dnsmasq under the `lease` kind. Without NDP, the poll notes the 403 and the lists lack those IPv6 neighbor addresses; see [OPNsense API user privileges](configuration.md#opnsense-api-user-privileges) |
| pfSense | nothing: the pfSense REST API has no NDP table, so pfSense gives only IPv4 addresses, those of its ARP table, active DHCP leases, and static mappings, as sightings |

## Pass-throughs

Some gear works as an invisible cable: a powerline or MoCA pair, a wireless
bridge, a media converter. The switch learns every host behind the far end on
one port. Report the two ports that are the ends of each one, in either order:

```python
db.save_passthroughs(conn, source=NAME, rows=[
    ("adapter-a", "eth", "adapter-b", "eth"),
])
```

patchbay finds the switch port that is cabled to one end, and places the hosts
that the switch learns there at the other end:

```
sw1 1/0/5 ── eth [adapter-a] ~~~ [adapter-b] eth ── hosts
```

Don't place those hosts yourself. Their MAC entries belong to the source that
reads the switch, and an endpoint that you write looks as if it was seen now.

- Pass every pair on each call. The call replaces your source's rows. `[]`
  removes them, and `None` (you couldn't read them) keeps them. Rows expire 2
  hours after your last call, as link rows do. A row with an unknown port
  (`"?"` or empty), or with the same port at both ends, is skipped.
- Write the adapters with `db.upsert_device`. Nothing is placed at an end that
  is on no device. As with link rows, the pass-through of a device that is down
  stays after your last call. If you
  know which switch port an adapter is on, report that cable with
  `db.upsert_link` (see [Link source tiers](#link-source-tiers)). Otherwise the
  user adds it on **Settings**. To draw the path between the two adapters,
  also report a link between two ports that aren't ends of the pass-through,
  such as their radio ports.
- A cable on **Settings** to an end wins over any that a source reports to that
  end.
- Nothing is placed through a pair while both of its ends are cabled, more
  than one switch port is left, the switch port also has a cable to something
  else, or one of its ends has more than one peer.
- A device that patchbay already knows, by the MAC of one of its interfaces,
  isn't placed. The user can add its cable on **Settings**.
- A host that leaves the switch's MAC table keeps its place, with its
  last-seen time. When the pass-through or its cable goes or moves, the hosts
  lose the place and keep their names and addresses.
- A host that another switch places on a port of its own stays there, and a
  wireless client of an access point behind the far end stays on it.
- Known limit: a wired place that another collector reports on a switch behind
  the pair, with no MAC-table row, gives way to the far end, unless a cable to
  that switch is known.

## Reporting port rates

A collector that can read traffic or error rates feeds two features by
writing them to `rate_history`: the topology and routed views' load mode, and
the port canaries, which flag a port whose error rate jumps far above its own
past. Both are optional. A collector that never writes a rate loses neither
its devices nor its links.

```python
db.record_rates(conn, device, iface,
                in_bps=…, out_bps=…,
                in_errors=…, out_errors=…,
                in_discards=…, out_discards=…,   # every figure optional
                speed_bps=…)                     # the port's speed this poll
```

Call it once per port per poll, inside `collect()`'s transaction like any
other write. It returns `False` and writes nothing when every figure is `None`.

- **Units are per second.** `in_bps` and `out_bps` are bits per second, as
  integers: multiply a bytes-per-second figure by 8. The error and discard
  figures are events per second, as floats. `in` is traffic received on the
  port and `out` is traffic sent from it. Counters are not rates: if your
  source reports a running total, divide the difference between two polls by
  the seconds between them, and report nothing for the first poll, for a
  negative difference (a wrap or a restart), and for a gap of several missed
  polls. The UniFi collector's `_error_rates` does this.
- **Omit what you don't know, and everything when the port isn't live.** Pass
  `None` for a figure your source does not report. A source that caches the
  last reading of a powered-off device or a down port must pass `None` for all
  six: a stale rate recorded as current shows a dead link as busy, and a
  repeated error reading counts as a fresh sample. This is the same rule as
  speed and oper-status in [`upsert_interface`](#writing-into-the-model):
  rates are liveness. Zero is a measurement, not an omission.
- **Pass the port's speed, and leave untrusted figures out.** `speed_bps` is
  the port's physical speed as this poll reports it, never a provisioned
  rate. `record_rates` stores `None` for a bit rate more than 10% above it,
  and for an error rate or inbound discard rate above the most frames a
  second that speed can carry, since no port carries them: they come from a
  bad poll. Outbound discards stay, because other ports can offer a port
  more than its line rate. A speed that isn't a real link rate bounds
  nothing. The bound is the speed the port reports, so a virtual NIC that
  reports less than it carries (an emulated 1G adapter moving several
  Gbit/s) loses those samples. If your source can tell that a poll
  returned partial data, pass `None` for that poll's bit rates and for the
  next sample's, whose rates span it. The LibreNMS collector does this for
  every port of a device when a port whose last poll read a real speed
  reads 4294967295. Without LibreNMS's `poll_time` it can't tell a repeat
  of the spanning sample from the next one, so it drops only the first
  read.
- **Name things as you do everywhere else.** `device` and `iface` are the names
  you pass to `upsert_device` and `upsert_interface`. The views and the rules
  join on them, and the normalizer renames a device in `rate_history` when it
  canonicalizes the name.
- **Also set the interface's current rate.** `record_rates` is the history. The
  load view reads a port's current utilization from the `in_bps` and `out_bps`
  fields on `upsert_interface` and its 24-hour peak from `rate_history`. Both
  divide by the port's `speed_bps`, or by the real speed an operator declares on
  `/settings`, so a port with no speed shows no load. The peak ignores a
  stored bit rate more than 10% above `speed_bps`, and neither figure shows
  above 100%.
- **Samples age out after 7 days.** The normalizer prunes `rate_history` on
  every poll, so you never delete from it.

### Boot times and link changes

A collector that can read a device's uptime or boot time calls
`db.record_boot(conn, device, NAME, uptime_s=…)` (seconds, as LibreNMS
reports it) or `booted_at=…` (epoch seconds, as vCenter does), once per
device per poll, and only for a device that is up: a down device's figure is
its last. It keeps one row per device and source, so a source is always
compared with its own last report. It returns the boot time (or `None`) and
records one `rebooted` event in the alert history when the uptime fell
(a 32-bit counter's wrap excepted) or the boot time moved forward. Pass
nothing for a figure the source doesn't report: a missing one changes
nothing. A port's last change is the `last_change` field of
`upsert_interface`, epoch seconds, or `None` to leave the stored one.
LibreNMS's `ifLastChange` is the port's sysUpTime in hundredths of a second
when the link last changed state, so the collector adds it to the boot time.
LibreNMS's `uptime` is the most of sysUpTime, snmpEngineTime, and
hrSystemUptime, and `ifLastChange` counts from sysUpTime only, so a host
whose snmpd started after the host booted shows a last change early by that
gap. Past 497 days, where sysUpTime wraps, the collector gives no last change
and keeps the stored one. A wrap is told from a restart only when a poll
reads the uptime in the two hours before it. `ref` is the source's own id for
the device (LibreNMS `device_id`, vCenter's host moid), and `as_of` the time
the uptime was read (LibreNMS `last_polled`); an uptime that falls to a boot
time before the previous report is a dip, not a restart.

### How the canaries read the samples

The `port-canary` rule judges one counter at a time (`in_errors`,
`out_errors`) on each port whose newest sample with an error reading is under
15 minutes old. A port with no sample that recent says nothing about now. The
discard columns are collected but never judged: a discard reading can't
raise, hold, or clear a canary. A week of live samples showed no signal to
tune against, only single-poll blips that `for` 2 filters at any floor
([#86](https://github.com/dsmorgan/patchbay/issues/86)).

- **Baseline:** the 95th percentile of that counter over the past 7 days,
  leaving out the last hour so a flood never becomes its own baseline. Only
  samples where you reported the counter count, so omitting a counter you
  can't read costs nothing, and writing `0.0` for one you can't read teaches
  the baseline that the port is perfectly quiet.
- **Warm-up:** while the counter's first sample is younger than `warmup_h`
  (default 24 hours), the port has no baseline and is judged against the
  floor alone.
- **Raise:** the rate is at least `multiplier` times the effective baseline
  and at least `floor` per second. The effective baseline is the larger of
  the measured baseline and `floor ÷ multiplier`, so a port whose baseline is
  zero still needs `floor` to raise. At the defaults (`multiplier` 100,
  `floor` 50), that is 50 per second.
- **Hold and clear:** an alert that was already announced, meaning active or
  announced before a silence, holds until the rate falls below `clear` times
  the effective baseline (default 10, so 5 per second on a quiet port). An
  alert that is still pending must meet the raise bar again on every poll.
- **Names on the page:** the **Rules** tab words these parameters in plain
  language: `for` is **polls in a row before alerting**, `floor` is **lowest
  error rate that alerts**, `multiplier` and `clear` are **alert at** and
  **clear below (times the usual rate)**, and `warmup_h` is **hours to learn
  the usual rate**.
- **Two looks:** the alert becomes active after `for` polls (default 2) that
  each judged a newer sample than the last one counted. The same sample read
  again is not a second look. If your source refreshes its figures less often
  than patchbay polls, record a sample only when the figures are new: the
  same reading stored twice, with two timestamps, counts as two looks.

The built-in collectors report error rates for every port: LibreNMS from
its ports listing, UniFi from counter differences. They also record discard
rates ([#83](https://github.com/dsmorgan/patchbay/issues/83)): UniFi from
`rx_dropped` and `tx_dropped` differences in the same payload, and LibreNMS,
when its setting is on, from one statistics call per port on
a stated cable to another switch, AP, firewall, or hypervisor. Record
discards whenever your source has them; no page or alert reads
them ([#86](https://github.com/dsmorgan/patchbay/issues/86)).

## What a poll costs

The poller times each collector's `collect()` and `/ops` shows the last
figure and the median of recent successful polls per source. A collector
that spends extra calls on an optional feature should say how many in its
summary line, as LibreNMS does with its statistics calls, and may define
`poll_mode(settings) -> str` naming the setting's state (LibreNMS returns
`"discards on"` or `"discards off"`). Recent times are then also kept per
mode, and `/ops` shows the median for each, so the feature's cost stays
readable after the setting changes. The method is optional; an error in it
only drops the label.

## Configuration

Of the `settings` that patchbay passes to your methods, three things are part of the
contract:

- `settings.values_for(self.name)`: the values of your settings
- `settings.verify_for(self.name)`: your source's certificate check, for a client that
  `poll_client` doesn't make
- `settings.config_keep`: what to pass to `db.save_config` as `keep`

Everything else in it is patchbay's own, and any release can change it.

### Declare your settings

List what your plugin needs, and patchbay shows the form under **Settings > Data
sources**, stores the values, encrypts the secrets, and gives them to you:

```python
from patchbay.limits import poll_client
from patchbay.plugin_settings import Address, Secret, Switch

class AcmeCollector:
    name = "acme"
    title = "Acme IPAM"
    contract_version = 4
    settings_fields = (
        Address("address", "Address", example="https://acme.example.net"),
        Secret("token", "API token", help="Create a read-only token in Acme."),
        Switch("archived", "Read archived subnets too"),
    )

    def _subnets(self, settings):
        mine = settings.values_for(self.name)
        with poll_client(settings, self.name, timeout=20) as client:
            r = client.get(f"{mine['address']}/subnets", headers={"X-Token": mine["token"]})
            r.raise_for_status()
            return r.json()

    def test_connection(self, settings):        # optional
        self._subnets(settings)

    def collect(self, settings, conn): ...
```

`settings.values_for(self.name)` is a read-only mapping from each field's name to its
value: `True` or `False` for a `Switch`, text for the rest, and `None` for one that isn't
set. It's empty until someone sets your source up, and `collect` runs only when every
required field has a value.

| Field | What it takes |
|---|---|
| `Address` | a URL that starts with `http://` or `https://`, without a login. With `bare=True`, a name or an IP address, with an optional port |
| `Text` | one line of text |
| `Choice` | one of `options`, a dict from each value to what the form calls it |
| `Switch` | on or off |
| `Secret` | a password or a token, or a user name that you don't want shown |

Each takes a `name` (lowercase letters, digits, and underscores) and a `label`, then
by keyword `help`, `required` (`True` unless you say otherwise; not for a `Switch`), and
`default` (not for a `Secret`). `Address` and `Text` also take an `example`. All of it is
plain text. patchbay doesn't load a plugin with a declaration that it can't use, and
**Settings > Sources** says which setting is wrong and why.

- **Every source gets a certificate check** beside your fields, so don't declare one.
  `poll_client` applies it. For another client, pass
  `verify=settings.verify_for(self.name)`.
- **patchbay asks for the secrets again when any other setting changes**, or the
  certificate check does. It can't tell which of your settings decide where a secret goes.
- **`test_connection` runs behind the Test connection button**, in a process of its own
  that has only your source's values. Use `poll_client`, which then has tighter
  limits: 15 seconds in all, and 10 MB. Return when the source answers as it
  should, and raise when it doesn't. patchbay words the message from the exception's class
  and HTTP status, and shows nothing of its text. A `ValueError` means that something
  else answered. Without this method, there is no button.
- **A secret that comes back from the server is masked** in the raw payloads that you save
  and in the lines that a poll prints: as it is, as a URL, Python, and JSON spell it, and in
  a Basic header's base64. A secret of fewer than 3 characters isn't, because that would
  remove ordinary text. The limit is 4 characters in the support bundle, and 5 bytes in
  base64. patchbay doesn't recognize a hash of a secret, or another encoding. In
  `db.save_config`, the whole text that holds the secret becomes a stamp. Don't write a
  secret to any other table, or in your summary.
- **patchbay reads your attributes once**, when it loads the plugin: the name, kind, title,
  and fields. A later change to one does nothing.

The stored values stay as they are when a later version of your plugin declares other
fields:

| Your new version | What happens |
|---|---|
| adds an optional field, or one with a default | nothing: it has its default |
| adds a required field without a default | the poll fails, and says which field to fill in |
| removes a field | the value stays, marked as not in use, and works again if you go back |
| changes a type | the value is used if the new type takes it. If not, someone must fill it in |
| turns a `Text` into a `Secret` | patchbay encrypts the value, and removes it as text from the settings and their history |
| turns a `Secret` into a `Text` | the field is empty. The old secret stays encrypted, and is never shown |

Don't read settings from environment variables. They aren't part of the contract, and
patchbay can't show, encrypt, or mask a value that it doesn't know about.

For an install that is managed from files, the operator names a variable for each secret
under `secret_env` in [the settings file](configuration.md#plugins-in-the-settings-file).
Your plugin doesn't read it.

A built-in collector passes `verify=settings.verify_for("<name>")` to every client
it opens, because each source can have its own certificate check. Don't
follow redirects: they can carry the credential to another server.

## Packaging (out-of-tree)

```toml
# pyproject.toml of patchbay-proxmox
[project.entry-points."patchbay.collectors"]
proxmox = "patchbay_proxmox:collector"       # instance or zero-arg factory
```

The entry point names an instance, a class, or a function without arguments
that returns the instance. Install the package next to patchbay, and it is
discovered at startup: `pip install patchbay-proxmox` in the same Python
environment, or with the container, a wheel in the folder mounted at
`/plugins` or a small image of your own
([Compose](deployment.md#install-a-plugin),
[Podman](podman.md#install-a-plugin)). List what your package needs, but don't
pin a library that patchbay uses to one version, or the two can't be installed
together. Don't list `patchbay` itself: the package of that name on PyPI is
another project's, and pip could install it. A plugin always runs where
patchbay is installed already.

**A plugin is trusted code.** It runs inside patchbay, with everything that
patchbay can read: the database, the key file, and every other source's
address and credential. Say in your README what it connects to.

A plugin that raises when it's imported or created is reported and skipped, so
it can't stop the poll. If someone saved settings for a plugin that isn't installed anymore, or
that doesn't load, its source stays in the poll and fails, until they install the plugin again
or delete the source on **Settings**. One whose `configured()` raises, or calls `sys.exit()`,
isn't polled until the check works again. A `collect()` that calls `sys.exit()`
counts as a failed poll of your source, like any other exception. For an error
while your plugin loads, one in `configured()`, and a `sys.exit()`, the log and
the page name the exception's class and never its message, which can hold a
credential. **The message of an exception that `collect()` raises does show**, in
the log and on **Ops**. patchbay masks the secrets that you declare in
`settings_fields` and logins in URLs there, and nothing else. Keep any other
credential out of it: an HTTP library's own message can have the whole URL, with a
token in its query.

patchbay also doesn't load a plugin that has no `collect` method or no
`settings_fields`, takes a [name it can't
have](#names-you-cant-use), sets a `kind` that isn't in the table, or was written for
[a newer contract, or one that's too old](#contract-versions). **Settings > Sources** lists each
plugin with its entry point, whether it loaded and is polled, and, for one that
didn't load, why. If your module calls `register()` for more collectors than the one that
the entry point names, each has its own settings and **Test connection**.

In-tree collectors live in `src/patchbay/collectors/` and self-register with
`register()` at import.

## TP-Link Omada controller

The Omada collector (`collectors/omada.py`) reads an SDN controller's Open API
with an Open API application's client credentials. It is a `controller`
source, so its links share the controller tier with UniFi's. The optional
`site` setting is resolved through `/sites` by name or id; a sole site, or
one named `Default`, is chosen automatically. Several sites with no `Default`
uses `MultipleSites`, and a missing name uses `UnknownSite`, each with its
own **Test connection** message. An expired or refused token fails the poll
(Omada error codes `-44112`, `-1007`, `-7131`, and `-44106` for a wrong client
secret).

- **Devices:** switches and access points are read; gateways are skipped
  until they have a model of their own. The controller itself is a
  management device (only `controllerType` 12 is a router).
- **Optional reads:** HTTP 200 with error code `-1600` means the path is
  unsupported; any other controller error returns `FAILED`, which keeps the
  last good rows and stores no config revision for that device or site.
  `es` switches use `network-overview` for VLAN membership; the port
  profiles are a fallback only when that path is unsupported, not when it is
  empty or failed.
- **AP port names:** Omada's `ETH0`..`ETH3` labels are hardware labels, not
  interface names. EAP235-Wall and EAP615-Wall map to the MT7530
  `eth0.1`..`eth0.4` subinterfaces; EAP225-Outdoor maps to `eth0`; other
  models match an existing `eth0.x` or base-MAC `ethN`/`br0`. `ETH0` is the
  uplink and `wired-uplink.port` never names an interface. A linked switch
  port's negotiated speed wins over Omada's cached `wired-uplink.linkSpeed`.
- **Switch port names:** an existing SNMP/LibreNMS name that encodes the same
  port number (`port1`, `gigabitEthernet 1/0/1`) wins over Omada's label;
  duplicate labels fall back to `Port{n}`. If the chosen name differs from
  Omada's label, the label is stored in the interface description. LLDP and
  topology far ports such as `3` or `gigabitEthernet 1/0/3` resolve through
  the far switch's own port names before a link is written.
- **Topology:** controller-relayed LLDP and uplinks are written under `omada`.
  A site topology node with an opaque 32-hex STP bridge id is materialized as
  an `unmanaged-switch` device so an operator can alias it.
- **Config history:** `db.save_config` stores allowlisted snapshots with
  `CONFIG_SECRET_FIELDS` (`voucherCode`, `accessCode`, `pinCode`). General,
  radio, VLAN, port, and network-overview allowlists omit live fields such as
  counters, PoE, uptime, and radio `channel`/`freq`/`txPower` (which follow
  the AP's auto-channel/power); site LAN networks, profiles, WLANs, and SSIDs
  are allowlisted the same way, and lists are canonicalized before storage.
  SSIDs are read from the v2 grid when available, with the v1 grouped listing
  as fallback.

## Vendor quirks go in registries, not conditionals

- 32-bit wrapped ifSpeeds: add the tier to `WRAPPED_SPEED`
  (`collectors/librenms.py`).
- A device's role from LibreNMS's type: `TYPE_ROLE` and, for the operating
  systems whose type says too little, `OS_ROLE` (`collectors/librenms.py`). See
  [Device roles](#device-roles).
- Config-parsing dialects for VLAN membership: add a parser to `PARSERS`
  (`collectors/oxidized.py`), keyed by the Oxidized model name. A parser takes
  config text and returns `(vlan_names, port_vlan_rows, port_roles)`. Parse
  defensively: a parser that returns nothing keeps the last good data instead
  of wiping it, and the time of the backup it came from in `config_backups`.
  The collector also stores why it couldn't read each such node (the last
  backup failed, the config wasn't fetched, or it parsed to nothing) as the
  `unread_nodes` raw payload, and the pages and the MCP `device` tool say so
  next to the old VLANs.

## Testing

Capture a **sanitized** API payload (fake hostnames, RFC 5737/3849 addresses,
scrubbed serials — never real site data; see the ground rules in CONTRIBUTING.md) as a
JSON fixture, then drive `collect()` against an in-memory SQLite DB with the
HTTP layer stubbed. Assert on the resulting model rows, not on internals.
`tests/` has one of these per built-in collector to copy from.
`tests/example_plugins.py` has a small plugin of each common kind, which use
only what this file describes and hold no SQL. To check
fetch-then-write, have the stub assert `not conn.in_transaction` on every
request, as `test_collectors_fetch_before_they_write` does.

To make an empty database for a test, let patchbay create its tables:

```python
from patchbay import db

with db.connect(str(tmp_path / "patchbay.db")) as conn:
    db.init(conn)
    collector.collect(settings, conn)
```

Here, `settings` can be any object that has what your plugin uses of `values_for`,
`verify_for`, and `config_keep`. Only a test may read the tables, to check the result, and it
can need a change with any release.

Outside this repository, the [starter plugin's
tests](../examples/starter-plugin/tests/test_starter.py) show a way that uses
only commands: set the plugin up with `patchbay settings import`, run
`patchbay poll`, and read the result with `patchbay show`.
