# The model: what a collector writes

The `db` helpers that add or update a row, the fields that they take, and the rules for every
helper. [Replace and remove rows](plugin-replace.md) has the other helpers. This is part of the
[plugin contract](../collectors.md).

## Rules for every helper

- **`source` is your collector's own name.** During a poll, any other name raises. The one exception
  is an [`lldp` link](plugin-links.md#link-source-tiers).
- **No helper commits.** A call that raises leaves your rows as they were.
- **Wrong values raise** `TypeError` or `ValueError`, with a message that names the field: a field
  that the helper doesn't have, a number that isn't one, a status that isn't in the list, or a list
  or dict where text belongs.
- **Not everything is checked.** `db.upsert_device`, `db.upsert_interface`, and `db.upsert_endpoint`
  store an address, a MAC, or a role as you pass it. One that patchbay can't read matches nothing.
- A VLAN number is from 1 to 4095.
- `db.save_subnets` and `db.save_ipam_addresses` store addresses in their short form, so
  `2001:DB8:0::1` becomes `2001:db8::1`.

## Add or update

These add a row or update the one with the same key, so repeated polls converge:

| Helper | Key | Notes |
|---|---|---|
| `db.upsert_device(conn, name=…, source=…, **fields)` | name | returns the device's id. A `None` field never overwrites. patchbay sets `last_seen` itself |
| `db.upsert_interface(conn, device_id=…, name=…, **fields)` | (device, name) | see [the fields](#the-fields) |
| `db.upsert_link(conn, a_device=…, a_interface=…, b_device=…, b_interface=…, source=…)` | whole row | the two ends in either order; `"?"` is an unknown port. It only adds: a link that you stop writing ages out. See [Replace your links](plugin-links.md#replace-your-links) |
| `db.upsert_endpoint(conn, mac=…, source=…, **fields)` | mac | a host. The MAC is lowercased. A `None` field never overwrites. A `hostname` replaces a name that IPAM lent, and IPAM stops refreshing it |
| `db.upsert_vm(conn, name=…, source=…, host=…, status=…, **fields)` | name | a VM on `host`. Returns `None` when the VM is another source's device: see [VMs](plugin-devices.md#vms-and-their-adapters) |
| `db.save_sightings(conn, source=…, kind=…, rows=[(mac, ip, hostname), …])` | (mac, ip, kind, source) | see [Address sightings](plugin-hosts.md#address-sightings) |
| `db.save_addresses(conn, source=…, how=…, rows=[(mac, ip, nic), …], macs=[…])` | (mac, ip, how, source) | see [Further addresses](plugin-hosts.md#further-addresses) |
| `db.upsert_subnet(conn, cidr=…, source=…, **fields)` | cidr | takes the network over from any other source, and never removes it. Use `db.save_subnets` instead |
| `db.save_config(conn, source=…, device=…, document=…, keep=settings.config_keep, secrets=[…])` | adds a revision if the config changed | see [Config history](plugin-config-history.md) |
| `db.save_raw(conn, source=…, endpoint=…, payload=…)` | — | an API answer, for debugging. Kept for an hour, and the newest of each `(source, endpoint)` for up to 7 days |
| `db.record_rates(conn, device, iface, in_bps=…, …)` | adds one sample | see [Rates and boot times](plugin-rates.md) |
| `db.record_boot(conn, device, source, uptime_s=…, …)` | (source, `ref`) | see [Report boot times](plugin-rates.md#report-boot-times) |

### The fields

Every field is optional, and `None` means that you don't know it. A number can also be text that
spells one, such as `"1000"`. `True`, `False`, NaN, infinity, an empty text, and a text with a unit
raise `TypeError`.

`db.upsert_device`, and `db.upsert_vm` without `role` and `parent`:

| Field | Value |
|---|---|
| `status` | `up`, `down`, or `unknown`. Only `down` raises the device-down alert |
| `role` | see [Device roles](plugin-devices.md#device-roles) |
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
| `speed_bps` | number: bits per second. For a port that is `up`, a real link rate (`ports.link_rate`) also sets `last_speed_bps`, which a down port keeps |
| `last_speed_bps` | number: bits per second. Pass it for a down port, and only if your source reports the speed it ran at. It fills a gap only: what patchbay saw wins |
| `rated_speed_bps` | number: bits per second. Pass it when the port's name states its class (`ports.rated_speed`), and `0` to clear it |
| `in_bps`, `out_bps` | number: the current rate, in bits per second |
| `last_change` | number: epoch seconds. A time far out of range, such as one in nanoseconds, raises `ValueError` |
| `ifindex` | number: SNMP's index of the port |
| `mac`, `description` | text. `""` clears a text field, and `None` doesn't |
| `ip`, `ip6` | an address, with or without a prefix. It wins over the one that LibreNMS lists: see [Interface addresses](plugin-devices.md#interface-addresses) |

If your source reports current rates, pass `reports_rates=True`. A rate of `None` then clears the
stored one. Without it, `None` keeps the last rate.

**Never write a stale status, speed, or rate as current.** If your source knows that a device or a
port is down, pass `down`: `None` keeps the last status, so nothing would alert. If it only has the
last reading of a device that is off, pass `None` for its ports' status and speed, and for every
rate. A name, a MAC, and an address are still worth writing.

`db.upsert_endpoint`:

| Field | Value |
|---|---|
| `ip` | an address |
| `hostname` | text |
| `device`, `interface` | where it is: a switch and its port, or an access point and its wireless network |
| `vlan` | number |

## Keep something for the next poll

To turn a counter into a rate, you need the last poll's value. Each source can keep one JSON value:

```python
last = db.load_state(conn, source=self.name)        # None the first time
db.save_state(conn, source=self.name, value={"at": now, "received": totals})
```

- Store the time with the counters, and report no rate after a restart or a long gap: see [Rates and
  boot times](plugin-rates.md). `ExampleCounters` in `tests/example_plugins.py` does this.
- The value is part of the poll. If `collect` raises, the earlier one stays.
- A dict's keys must be text. A value of more than 1,000,000 characters of JSON raises `ValueError`.
- `None` removes the value. It also goes at the first poll after someone deletes your source on
  **Settings**, or after your `configured` returns `False`, so don't count on it. While your source
  is saved, the value stays, even if the plugin isn't installed or doesn't load. If the plugin has
  no settings, there is no source to delete, and the value goes at the first poll after someone
  removes the plugin.
- Don't keep a password or a token in it: patchbay doesn't encrypt it.
