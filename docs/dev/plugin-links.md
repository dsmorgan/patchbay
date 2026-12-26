# Links and ports

How a collector reports ports, cables, MAC tables, and port roles. For gear that works as an
invisible cable, see [Bridges and pass-throughs](plugin-bridges.md). This is part of the [plugin
contract](../collectors.md).

## Port names

patchbay tells what a port is from its name, in any case (`port_kind` in `src/patchbay/ports.py`).
For example, only a physical port can be a spare one:

| A name such as | Is |
|---|---|
| `lag 1`, `po1`, `port-channel1`, `trk1`, `lg1` | a link aggregation |
| `vlan10`, `vl10`, `ve 10`, or any name that ends in a dot and a number, such as `em0.20` | a VLAN interface |
| `vmk0`, `vswif0`, `Network adapter 1` | a hypervisor's own, or a VM's adapter |
| `lo`, `loopback0`, `cpu`, `enc0`, `pflog0`, `pfsync0`, `gif0`, `gre0`, `wg0`, `ovpns1`, `tun0`, `tap0` | virtual |
| anything else | physical |

Use the names that the device itself uses. If one of them reads as another kind, such as a physical
port that ends in `.1`, write it with another separator, and the same way in every call.

## Link source tiers

Every link's `source` belongs to a tier, which follows from the source's
[kind](../collectors.md#what-kind-of-source-it-is). Choose what to write by how your source learns
of a cable:

| Your source | Write | Tier |
|---|---|---|
| asks the device itself for its LLDP or CDP neighbors, whatever your kind | `source="lldp"` | device |
| is a controller that relays what its devices discovered | `source=<your name>`, kind `controller` | controller |
| knows its own cables, as a powerline or media-bridge manager does | `source=<your name>`, kind `cable` | cable |
| passes on a neighbor advertisement that comes and goes, as a hypervisor does for its NICs | `source=<your name>`, kind `hypervisor` | hint |

The tier decides which row wins a port, cable memory, declaration checks, discovered neighbors,
spare ports, and the map's label, color, and legend. A link that any other kind writes under its own
name is drawn, in grey and with your title, but it's in no tier: it replaces no other link, and
link-down doesn't watch it. If your source fits no tier, open an issue to discuss one.

When two rows claim one port:

1. A cable declared on **Settings** beats everything except live evidence of the same cable, which
   then stands in for it. A cable source never stands in: the declaration stays.
1. `lldp` beats a controller, a controller beats a cable source, a cable source beats a hint, and a
   hint beats `fdb-uplink`.
1. Each of those beats a guess. On a port where one of them reports a cable, patchbay doesn't draw
   the unmanaged switch that it inferred from the MAC table.

Two sources of one tier that name different cables on one port both keep theirs, and the map draws
both. Declare the cable on **Settings** to settle it.

Rows match by port. Those of a controller or a cable source also match `lldp` rows by device pair,
because they can use the operator's port label where SNMP has the ifName. There is one exception to
the order: a discovered cable whose switch port is down yields to a fresher hint that places its
host's NIC on another port, because the cable moved.

A link that isn't reported again expires after 2 hours, or after 24 hours for a hint.

## Replace your links

`db.save_links` takes every link that you report under your own name, as
`(device, interface, device, interface)`, the two ends in either order, with `"?"` for an unknown
port:

```python
db.save_links(conn, source=NAME, rows=[("adapter-a", "eth0", "sw1", "1/0/5")])
```

- A link that you leave out goes at once. That includes one that you wrote with `db.upsert_link`,
  and no other source's.
- It doesn't take `lldp` links, which several sources share. Write each with
  `db.upsert_link(…, source="lldp")`. One that you stop writing ages out after 2 hours.
- `unread` is the devices that didn't answer, if you ask each one apart. A link with an end on one
  of them isn't removed by this call. It still ages out after 2 hours if no later call lists it,
  unless a device on it is down.
- `None` changes nothing, and `[]` says that you have no links.
- Call it after `db.retire_devices`.

## Replace your ports

If your port names share a prefix, such as `Network adapter `, pass it to `db.retire_interfaces`.
The device's ports that start with it and aren't in `keep` go, except those that LibreNMS reports.
After a prefix that ends in a digit, a longer number doesn't match: `Network adapter 1` leaves
`Network adapter 10` alone.

If they share none, such as `enp1s0` and `br-lan`, leave `prefix` out and pass every port that you
report for the device:

```python
for port in ports:
    db.upsert_interface(conn, device_id=device_id, name=port, source=NAME)
db.retire_interfaces(conn, source=NAME, device="host1", keep=ports)
```

Write the ports first, then call it once for each device, with all of its ports. A name in `keep`
that isn't a stored port of the device raises `ValueError`. If you don't catch it, your source's
whole poll fails, and its last good data stays. patchbay can't detect the wrong order for ports that
are already stored: a port that you drop then never goes.

patchbay stores the list. A port goes, with your links on it, only when all of these are true:

- It was in `keep` at your earlier call for this device, and isn't now. So a port that you wrote and
  never listed stays, as does a port from before your first call.
- No source other than LibreNMS wrote it since that call.
- LibreNMS doesn't report it. If LibreNMS does, the port stays until LibreNMS stops listing it too,
  and then goes as any port does that LibreNMS drops: after about a day of polls, unless a cable
  that patchbay watches ends on it.

patchbay can't tell who else has a port of the same name. A shared port can go if the other source
wasn't polled since your last call. It comes back at that source's next good poll.

## MAC tables

Each row of `db.save_mac_table` says that this switch port learned this MAC.

- **`vlan`** is the VLAN that the MAC was learned in: a MAC on a trunk is one row for each VLAN that
  it talks in. Pass it when your platform reports it, because the routed view places trunked hosts
  by it. Without it, the port's access VLAN counts.
- **`seen_at`** (UTC, ISO 8601) is when your platform last saw the entry, and **`aged=True`** marks
  one that the switch no longer has. Pass them if your platform keeps old entries. Without
  `seen_at`, every row counts as seen now.

Don't pass the MAC list of a bridge that doesn't say which port learned each one: see [Bridges and
pass-throughs](plugin-bridges.md#a-bridge-wide-mac-list-is-not-a-mac-table).

## Port roles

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
