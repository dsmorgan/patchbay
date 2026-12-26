# Replace and remove rows

The `db` helpers that take everything that your source knows now, and drop what it no longer lists.
This is part of the [plugin contract](../collectors.md), and the [rules for every
helper](plugin-model.md#rules-for-every-helper) apply.

## Replace what you reported

Each of these replaces everything that your source reported before with `rows`, so pass the full
list on every poll, in one call:

| Helper | A row | What it stores |
|---|---|---|
| `db.save_vlans(conn, source=…, rows=…)` | `(number, name)` | the VLANs you know. The name can be `None`. An `ipam` source's name wins, and any other only fills a gap |
| `db.save_device_vlans(conn, source=…, rows=…, unread=…)` | `(device, number)` | the VLANs that a device carries, when you can't tell the ports |
| `db.save_port_vlans(conn, source=…, rows=…, unread=…)` | `(device, interface, number, tagged)` | the VLANs of each port; `tagged` is optional, `False` without it |
| `db.save_port_roles(conn, source=…, rows=…, unread=…)` | `(device, interface, role, detail)` | see [Port roles](plugin-links.md#port-roles) |
| `db.save_adapter_vlans(conn, source=…, rows=…)` | `(mac, number, network)` | the VLAN of each VM's or host's virtual adapter; `network`, the port group or bridge, is optional. `4095` means that the guest tags its own traffic |
| `db.save_mac_table(conn, source=…, rows=…, unread=…)` | dict: `device`, `interface`, `mac`; optional `vlan`, `seen_at`, `aged` | see [MAC tables](plugin-links.md#mac-tables) |
| `db.save_gateways(conn, source=…, rows=…, device=…)` | dict: `name`; optional `address`, `status`, `loss`, `delay` | see [Gateways](#gateways-routes-and-tunnels) |
| `db.save_routes(conn, source=…, rows=…, unread=…)` | dict: `device`, `destination`; optional `gateway`, `interface`, `proto`, `flags` | see [Routes](#gateways-routes-and-tunnels) |
| `db.save_tunnels(conn, device=…, source=…, type_=…, rows=…)` | dict: `name`; optional `peer`, `interface`, `status`, `last_handshake`, `detail`, `allowed_ips` | see [Tunnels](#gateways-routes-and-tunnels) |
| `db.save_subnets(conn, source=…, rows=…)` | dict: `cidr`; optional `description`, `vlan` | the networks you know |
| `db.save_ipam_addresses(conn, source=…, rows=…)` | dict: `ip`; optional `hostname`, `mac`, `subnet`, `description`, `state` | documented addresses, which drift compares with the network. `state` is `offline`, `used`, `reserved`, or `dhcp`. See [DHCP and DNS servers](plugin-hosts.md#dhcp-and-dns-servers) |
| `db.save_passthroughs(conn, source=…, rows=…)` | `(device, interface, device, interface)` | see [Pass-throughs](plugin-bridges.md#pass-throughs) |
| `db.save_links(conn, source=…, rows=…, unread=…)` | `(device, interface, device, interface)` | see [Replace your links](plugin-links.md#replace-your-links) |

These remove what your source no longer lists. `keep` is what it lists now:

| Helper | What it removes |
|---|---|
| `db.retire_devices(conn, source=…, keep=[name, …], roles=[…])` | your devices, with their ports, links, and pass-throughs. Returns the names. See [below](#retire-devices) |
| `db.retire_interfaces(conn, source=…, device=…, keep=[port, …], prefix=…)` | the device's ports: see [Replace your ports](plugin-links.md#replace-your-ports) |
| `db.retire_clients(conn, source=…, keep=[mac, …])` | nothing: it takes a wireless client that left off its [access point](plugin-hosts.md#wireless-clients). Returns how many |

Call `db.save_vlans` last of the VLAN helpers. A VLAN that you no longer list goes only when no
device, port, or adapter has it.

### `None`, an empty list, and `unread`

`None` means that you couldn't read it: nothing changes. An empty list means that the source
answered, and has none:

| Helper | `None` | An empty list |
|---|---|---|
| each `db.save_…` helper in the first table | rows stay | your rows go |
| `db.retire_interfaces` | ports stay | every port with the prefix goes, or without a prefix, every port that you listed |
| `db.retire_clients` | clients stay | none of your clients is connected |
| `db.retire_devices` | devices stay | **devices stay too** |
| `db.save_config` | nothing is stored | nothing is stored: a device always has some config |

If your source can answer with an empty list when it fails, pass `rows or None`.

`unread` names the devices that you couldn't read this time, when you read each one apart. Their
rows stay, and everyone else's are replaced. Pass a list: `None` raises, because it could mean no
device or all of them.

### Retire devices

- An empty `keep` removes nothing, because a source that fails can answer with an empty list, and a
  device takes its ports, map place, and history with it. So your last device never goes this way.
- It raises `ValueError` when you have devices and `keep` names none of them, because `keep` then
  probably holds IDs or labels. Another source's device doesn't count.
- `roles` limits it, for a source that lists its hosts and its VMs apart.
- The clients of an access point that goes, and the wireless clients of another device that goes,
  such as a router with Wi-Fi, are then on no device. They keep their names and addresses.

### When two sources report the same thing

Your poll never deletes or changes another source's row.

| What both report | Who has the row |
|---|---|
| a network | the source whose [kind](../collectors.md#what-kind-of-source-it-is) ranks higher, but an `ipam` source above all. In one kind, a built-in source, or else the first by name. The other one fills in only what that one leaves out |
| a documented address | an `ipam` source, above every other kind, and otherwise the kind that ranks higher. In one kind, the first one keeps it. The record is all one source's: yours fills in nothing |
| anything else | the first one, until it drops the row. The next poll of the other one then writes it |

If two `ipam` sources name one VLAN, the first one's name stays until that source drops the VLAN or
is removed.

A source that someone removed or renamed no longer holds its rows: the next source that reports one
takes it over. A plugin that fails to load, or whose `configured()` raises, isn't removed, and its
rows wait for it.

## Gateways, routes, and tunnels

- **Gateways:** the status `down` or `offline` raises an alert, and `not monitored` doesn't.
  `device` is optional: your name for the firewall or router that they're on, which **Overview**
  shows on each gateway's card. Two sources' gateways with the same name count as one.
- **Routes:** a `default` destination needs its `proto`, `ipv4` or `ipv6`.
- **Tunnels:** one call for each type on each device: `wireguard`, `openvpn`, `ipsec`, or `vpn`.
  `status` is `up`, `down`, `idle`, or `not monitored` when nothing checks the tunnel, so that an
  expected one raises no alert for it. Never pass key material.
