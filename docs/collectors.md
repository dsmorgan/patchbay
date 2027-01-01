# Writing a collector

A collector reads one data source and writes what it says into patchbay's shared model. A plugin is
a collector in a Python package of its own, and needs no change in patchbay.

To start, copy the [starter plugin](../examples/starter-plugin/), which has tests and a made-up
server to read. This page and these are the contract, version 5:

| Page | What's in it |
|---|---|
| [The model](dev/plugin-model.md) | the helpers that add or update rows, and their fields |
| [Replace and remove rows](dev/plugin-replace.md) | the helpers that take a full list |
| [Links and ports](dev/plugin-links.md) | port names, cables, MAC tables, and port roles |
| [Bridges and pass-throughs](dev/plugin-bridges.md) | powerline, MoCA, and other invisible cables |
| [Devices and VMs](dev/plugin-devices.md) | roles, interface addresses, and adapters |
| [Hosts and addresses](dev/plugin-hosts.md) | wireless clients, leases, ARP, and DNS |
| [Rates and boot times](dev/plugin-rates.md) | traffic, port errors, and restarts |
| [Config history](dev/plugin-config-history.md) | a device's config, with its secrets hidden |
| [Settings and packaging](dev/plugin-settings.md) | the settings form, the package, and errors |
| [Test a collector](dev/plugin-testing.md) | fixtures and a database for tests |

## The contract

```python
class Collector(Protocol):
    name: str                                              # unique slug
    kind: str                                              # optional: what kind of source it is
    title: str                                             # optional: what the pages call it
    contract_version: int                                  # the contract it was written for
    settings_fields: tuple                                 # the settings it needs, or ()
    def configured(self, settings) -> bool: ...            # optional
    def test_connection(self, settings) -> None: ...       # optional
    def poll_mode(self, settings) -> str: ...              # optional
    def collect(self, settings, conn) -> str: ...          # one poll cycle
```

- **When patchbay polls it:** once someone has filled in the [settings that you
  declare](dev/plugin-settings.md#declare-your-settings), or as soon as the plugin is installed if
  you declare none (`settings_fields = ()`). An optional `configured` can still say no, for a reason
  of its own. It then returns `False`, and doesn't raise.
- **One transaction.** The caller commits after `collect` returns, and **rolls back if you raise**.
  Raise on any API failure, because a half-finished collection must never land. Never call
  `conn.commit()`.
- **Success.** A `collect` that returns counts as a successful collection. The top bar, **Ops**, the
  MCP `freshness` tool, and the `stale-source` alert measure your source's age from it, so one that
  keeps raising turns stale. Once configured, your source is listed even before its first success.
- **Fetch first, then write.** Your first write takes SQLite's write lock until the commit, and
  every save in the web UI waits for it. So make every network call before the first write. A
  `SELECT` takes no lock. A collector that mixes the two still works, but blocks the UI while it
  runs.
- **Read only.** patchbay never changes a network device. Send GET, or your SDK's query calls. The
  one exception is a login that opens a session. If an API offers both GET and POST for a read, use
  GET.
- **The summary.** Return one line, such as `"5 devices, 209 ports"`. **Ops** and the poll log show
  it. If an optional feature costs extra calls, say how many.
- **The order.** Sources are polled one at a time, the `monitoring` ones first, then the rest by
  name.
- **`poll_mode`** names the state of a setting that changes what a poll costs, such as
  `"discards on"`. **Ops** then shows the median poll time for each mode. An error in it only drops
  the label.

### Limit every network call

A collector that hangs holds up the whole poll, so limit each call in total time and in size. For
HTTP, use `patchbay.limits.poll_client(settings, NAME, timeout=20)`: an `httpx.Client` with the
limits of the built-in collectors and the user's certificate check. A plain `httpx` timeout covers
each step and not the whole answer, so a server that keeps sending a little never reaches it. Don't
share this client between threads.

After 20 minutes, `patchbay poll`, which the poller runs too, ends itself. What your `collect` wrote
is undone, and the log shows the line where it hangs. The next poll fails your source without
calling it, and polls the others. After an hour, or when someone runs `patchbay poll --source NAME`,
patchbay tries it again.

## Four rules that keep the model honest

1. **Own your rows.** Write with `source=<your name>`, and never touch another collector's rows. The
   helpers see to both.
1. **Remove what your source stops reporting**, but never because of an empty or failed answer. Pass
   what you read to the helpers that [replace your
   rows](dev/plugin-replace.md#replace-what-you-reported), and `None` for what you couldn't read. A
   truthy answer of another shape, such as an error envelope with status 200, is no listing. Call
   `db.retire_devices` before you write this poll's links. Links also expire on their own, after 2
   hours, or 24 for a hint.
1. **Retract what a better source supersedes.** A row can turn wrong once someone adds another
   source. For example, a hypervisor's generic labels for a firewall VM's adapters are wrong once
   the firewall's own collector names them. Write the retraction with the row.
   [CONTRIBUTING.md](../CONTRIBUTING.md) says how to test it.
1. **Never resolve conflicts.** If another source names a device differently, write your name
   anyway. The normalizer matches names, merges duplicates, and picks the strongest link evidence.

## What kind of source it is

patchbay ranks, labels, and colors a source by its `kind`, never by its name. A plugin that sets one
gets the treatment of a built-in source of that kind:

```python
class ProxmoxCollector:
    name = "proxmox"
    kind = "hypervisor"
    title = "Proxmox VE"
    contract_version = 5
    settings_fields = (Address("address", "Address"), Secret("token", "API token"))
```

| `kind` | Built-in sources | What it decides |
|---|---|---|
| `monitoring` | LibreNMS, Oxidized | its device records are the strongest |
| `controller` | UniFi, Omada | its links are a [controller's](dev/plugin-links.md#link-source-tiers); its hardware models win |
| `firewall` | OPNsense, pfSense | a network that it reports counts as firewall evidence on the routed view |
| `hypervisor` | vSphere | its links are [hints](dev/plugin-links.md#link-source-tiers); its hardware models win; its hosts get the cluster box on the maps |
| `ipam` | phpIPAM | a network that it reports counts as documentation on the routed view |
| `dhcp-dns` | none yet | as `ipam`, but an `ipam` source's record of a network or an address wins, and so do its VLAN names. See [DHCP and DNS servers](dev/plugin-hosts.md#dhcp-and-dns-servers) |
| `cable` | none yet | its links are [cables that count as real](dev/plugin-links.md#link-source-tiers) |
| `other` | none | the kind of a plugin that sets none |

When records of one device under different names merge, such as `sw1` and `sw1.example.net`, the
kinds rank in the table's order, and each field comes from the strongest source that has it. In one
kind, a built-in source is first, then plugins by name. Kind `other` is last, the freshest record
first.

**Two sources that use the same name write one record**, and each field has the value of the source
that wrote it last. A poll runs the `monitoring` sources first, so any other source, which knows its
own hardware, writes after them. Pass `None` for a field that you don't know, and never a guess,
which would replace what another source read.

`title` is one line of up to 40 characters. The map's **Evidence** view, the device page, **Ops**,
and **Settings > Sources** show it, or the name if there is none. patchbay stores the kind and title
with each successful poll, so pages, snapshots, and a copy of the database stay the same where the
plugin isn't installed.

## Names you can't use

`name` is 1 to 40 characters: lowercase ASCII letters, digits, and hyphens, starting with a letter.
patchbay doesn't load a plugin whose name is anything else, a built-in source's, another plugin's,
or a word that patchbay uses itself, such as `lldp`, `declared`, `fdb-uplink`, `inference`,
`config`, `patchbay`, or `vsphere-hint` (`link_sources.RESERVED` has the list).

A word that patchbay starts to use for itself later has a character that your name can't have, such
as an underscore, so it can't clash with your plugin. A later release can add a built-in source,
though, and a plugin with that name then no longer loads. If the product could get one, choose a
name such as `acme-proxmox`.

You may still *write* links with `source="lldp"`: see [Link source
tiers](dev/plugin-links.md#link-source-tiers).

## Contract versions

`contract_version` is the version of this contract that you wrote the plugin for. Without it,
patchbay assumes 1. The plugin doesn't load, and **Settings > Sources** says why, in these cases:

- **The version is higher than patchbay's** (`collectors.CONTRACT_VERSION`). The message asks for a
  newer patchbay.
- **It's lower than the oldest that patchbay takes** (`collectors.OLDEST_VERSION`, now 4). The
  message asks for a newer plugin. What the plugin stored before stays.
- **The `kind` isn't in the table above.** A new kind always comes with a new contract version. Set
  that version if you use one, so that an older patchbay says that it needs an upgrade.

| Version | Adds |
|---|---|
| 1 | `name`, `configured`, `collect`, and `poll_mode` |
| 2 | `kind`, `title`, `contract_version`, `db.save_passthroughs`, and a helper for everything else that a collector stores |
| 3 | `settings_fields`, `settings.values_for`, and `test_connection` |
| 4 | `db.load_state` and `db.save_state`. Requires `settings_fields`, and checks numbers and statuses |
| 5 | `db.save_links`, `db.retire_interfaces` without a `prefix`, and `device` on `db.save_gateways` |

A version 4 plugin needs no change. Set `contract_version = 5` if your plugin uses something that
version 5 adds. For an earlier one, see
[Move from version 3 or earlier to 4](dev/plugin-settings.md#move-from-version-3-or-earlier-to-4).

Until patchbay 1.0, a minor release can change the contract, as the changelog says. From 1.0, it only
adds to it. See also [Python and libraries](dev/plugin-settings.md#python-and-libraries).

## Writing into the model

**Write with the `db` helpers, and never with SQL.** The helpers on these pages are the contract:
from 1.0, their arguments only grow. The tables behind them aren't part of it, and any release can
change them. Don't read the tables either. [The model](dev/plugin-model.md) and [Replace and remove
rows](dev/plugin-replace.md) list them all.

## Declare your settings

List what your plugin needs in `settings_fields`. patchbay shows the form, stores the values,
encrypts the secrets, and gives them to you with `settings.values_for(self.name)`. See [Declare your
settings](dev/plugin-settings.md#declare-your-settings) for the fields and an example.

Of the `settings` that patchbay passes to your methods, three things are part of the contract.
Everything else in it is patchbay's own, and any release can change it:

- `settings.values_for(self.name)`: the values of your settings
- `settings.verify_for(self.name)`: your source's certificate check, for a client that `poll_client`
  doesn't make
- `settings.config_keep`: what to pass to `db.save_config` as `keep`
