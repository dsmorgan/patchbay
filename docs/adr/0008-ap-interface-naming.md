# ADR-0008 — AP interface naming and Omada-to-SNMP port mapping

*Status: accepted (2026-12-21) · Plan: [architecture](../architecture.md), [pluggability](../pluggability.md)*

## Context

patchbay can read access points from two sources at once: LibreNMS over
SNMP, and the Omada controller over its Open API. Both write into the same
interfaces table, which is keyed by `(device, name)`, not by the source or by
a MAC address.

The two sources use different names for the same physical ports:

- LibreNMS/SNMP on the EAP models exposes Linux netdev names. On the
  MediaTek MT7530-based models, `eth0` is the CPU trunk aggregate, each
  physical Ethernet port is the 802.1Q subinterface `eth0.1`–`eth0.4`, and
  `br0` is the bridge joining them and the radios. MAC addresses do not
  distinguish these interfaces: `eth0`, `eth0.1`–`eth0.4`, `br0`, and `ra0`
  share the AP's base MAC.
- Omada uses hardware labels `ETH0`, `ETH1`, `ETH2`, `ETH3` (and prefixes
  such as `ETH0(PoE IN)`), and its `wired-uplink.port` field is unreliable:
  it is often absent, sometimes names a downlink port, and `uplinkMac` is
  the remote device's MAC.
- `eth1` on EAP615-Wall is an unused second GMAC netdev, not a physical
  user-facing port.
- EAP225-Outdoor has no MT7530 per-port VLAN subinterfaces: its single
  physical port is directly `eth0` in `br0`.

Writing the Omada names as separate interfaces created duplicate rows
(`eth0`/`ETH3`, `Port1`/`port1`) and split links and endpoints across two
spellings of one cable.

## Decision

### 1. SNMP/LibreNMS names are the interface identity

Omada hardware labels are metadata, not interface names. The collector maps
an Omada port label to the existing SNMP/LibreNMS interface name before
writing any interface, link, fdb row, or port VLAN. It never creates a
separate `ETHn` interface when a mapped SNMP interface exists, and it does
not overwrite an existing interface's description or MAC formatting.

Known AP models use an explicit table:

| Model | Omada hardware port | patchbay/SNMP interface |
|---|---|---|
| EAP235-Wall | `ETH0` (PoE-in, uplink) | `eth0.1` |
| EAP235-Wall | `ETH1` / `ETH2` / `ETH3` | `eth0.2` / `eth0.3` / `eth0.4` |
| EAP615-Wall | `ETH0` (uplink) | `eth0.1` |
| EAP615-Wall | `ETH1` / `ETH2` / `ETH3` | `eth0.2` / `eth0.3` / `eth0.4` |
| EAP615-Wall | `eth1` | ignored: not a physical user port |
| EAP225-Outdoor | `eth0` / any Omada physical label | `eth0` |

`eth0` remains the trunk aggregate on the MT7530 models; `br0` is the
bridge. Links and wired endpoints attach to the mapped physical port
(`eth0.1`–`eth0.4` on the wall models, `eth0` on the Outdoor), not to
`br0` or a synthetic label.

### 2. Generic rule for unknown models

- Normalize MACs to lowercase colon form and use the AP base MAC as the
  device key. Match it against existing SNMP interfaces on the AP, preferring
  a physical `ethN` name (`eth0` first), then `br0`.
- If the AP already has `eth0.x` interfaces (MT7530-style per-port VLANs),
  map Omada `ETHn` to `eth0.(n+1)`.
- If it has no `eth0.x`, alias every Omada physical label to the matched
  physical `eth0`/`br0` interface rather than inventing `ETHn` rows.
- `wired-uplink.port` is never used for naming; `uplinkMac` is remote and is
  used only to resolve the far end of a link.

### 3. Links and endpoints follow the same map

- Switch LLDP neighbors that point at an AP resolve the AP-side port through
  that AP's map (a MAC or `eth0` port-id maps to the physical uplink;
  `ETHn` maps to `eth0.(n+1)`; an ignored `eth1` becomes `?`).
- AP-to-AP daisy links resolve the remote AP's hardware label through the
  remote AP's map.
- Wired client rows (`portName`/`port`) map through the same rule before
  writing endpoints and fdb rows, with the canonical uplink as fallback.
- Switch ports whose SNMP name differs only by case (`port1` vs `Port1`) use
  the existing SNMP spelling; MAC matching cannot distinguish switch ports
  because they share the chassis MAC.
- AP uplink speed comes from the linked switch port when the AP's Omada
  `wired-uplink.linkSpeed` disagrees with it: Ethernet speed is negotiated at
  both ends, and the switch port's reading is authoritative over the AP's
  controller cache.

## Why

- **One interface per physical port.** The SNMP name is the one patchbay's
  graphs, ifIndex, and port history already use; keeping it avoids duplicate
  rows and split links.
- **MAC matching alone is ambiguous.** Several netdevs share the AP base
  MAC, and Omada exposes no per-port MACs. The model tables encode the
  verified hardware layout; MAC matching is the fallback for unknown models.
- **The controller's labels stay available.** `ETHn` remains in config
  snapshots and can be carried in descriptions however the UI wants, but
  it is not a second interface identity.

## Rejected

- **Create separate `ETHn` interfaces and match later.** Produces persistent
  duplicates because the interfaces table has no source column and the
  normalizer does not merge interfaces by MAC.
- **Match ports by MAC alone.** `eth0`, `eth0.1`–`eth0.4`, `br0`, and `ra0`
  share the same MAC; Omada exposes no per-port MAC for downlink ports.
- **Trust Omada `wired-uplink.port`.** It is inconsistent across polls and
  models, and sometimes names the remote end.
- **Treat EAP615 `eth1` as a physical port.** It is an unused GMAC netdev; it
  is ignored in mapping rather than exposed as a cable end.

## Consequences

- Existing installs that already collected Omada AP interfaces before this
  change can keep old `ETHn` rows until they are pruned or the database is
  rebuilt; the collector no longer creates them.
- New AP models need a table entry when their internal Ethernet layout is
  known; until then the generic `eth0.x`/base-MAC rule keeps them usable
  without duplicate interfaces.
- `eth1` on EAP615 remains visible if LibreNMS reports it as an SNMP
  interface; no link or endpoint attaches to it.
