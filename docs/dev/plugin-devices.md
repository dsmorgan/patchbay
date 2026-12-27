# Devices and VMs

How a collector reports a device's role, its interface addresses, and the VMs on a hypervisor. This
is part of the [plugin contract](../collectors.md).

## Device roles

A device's `role` decides where it shows and what alerts on it. `switch`, `router`, `firewall`,
`ap`, and `hypervisor` get a card on **Overview**, a node on the map, a place in the menu's device
count, and the device-down alert. If you read the role from the device or its controller, pass it to
`db.upsert_device`: yours wins over the one that LibreNMS suggests, whichever polls last. Someone
can [choose a device's role](../devices.md), and that wins over every source's. Keep writing the
role that you know.

Use `unmanaged-switch` for a switch that your source only infers, such as from what a controller sees
behind a port. It's a node on the map, but it has no card or device count, and never raises the
device-down alert. Don't use it for a switch that your source polls.

A device without a role is under **Other monitored devices** on **Overview**, and raises no alert
when it goes down. If it's on a switch port, the map shows it as a wired host.

### Roles from LibreNMS

LibreNMS doesn't state a role, so patchbay works one out from the device's type there:

| Type in LibreNMS | Role |
|---|---|
| `network` | `switch`, or `router` for an operating system that runs only on routers: EdgeOS, VyOS, Vyatta, IOS XR, RouterOS (but not on a CRS or CSS switch), OpenWrt, DD-WRT, Tomato, FreshTomato, Asuswrt-Merlin, KeeneticOS |
| `firewall` | `firewall`, except mail and web gateways, sandboxes, and sign-in servers |
| `wireless` | `ap`, a wireless controller or bridge included |
| `server` | none, except FreeBSD, which is `firewall`: OPNsense and pfSense can answer as plain FreeBSD |
| `router` or `switch`, which a site can add to LibreNMS's `device_types` | the same |
| anything else, such as `storage`, `power`, or `printer` | none |

LibreNMS sets the type from the operating system. If you change it on the device's edit page in
LibreNMS, your type stays, and wins over what patchbay knows about the operating system. For
example, set a FreeBSD file server to `storage`. A type that you set through LibreNMS's API lasts
only until LibreNMS next discovers the device. A router that runs Cisco IOS or Junos is a `switch`
to patchbay, because those systems run on both.

### One firewall under two names

A firewall source that is set up by address, and LibreNMS, which uses the host name, give one
firewall two records. patchbay merges by name, so it keeps both. If the other source states a role,
and both records have the same management address, the LibreNMS record gets no role, so that the
firewall isn't on the map or in the alerts twice. A firewall source that is set up by host name has
no address to compare. Once nothing has reported the other record for two hours, it no longer
counts.

For such a firewall:

- **Cables** that LibreNMS reports belong to its LibreNMS name, so the map doesn't draw them. To
  bring them back, open **Settings > Cables and names**. Under **Same device, different name**, add
  the short LibreNMS name, such as `opnsense` and not `opnsense.example.net`, as another name for
  the address, such as `192.0.2.1`.
- **Alerts:** LibreNMS reporting it down raises no device-down alert. patchbay reports the outage
  when the firewall's own source stops answering: first as a stale source, then as a device that
  hasn't been reported for two hours.

## VMs and their adapters

A hypervisor writes each host as a device with role `hypervisor`, and each VM as a device with role
`vm` and its host as `parent`.

- **Use `db.upsert_vm(conn, name=…, source=…, host=…)`** for a VM. When the VM is another source's
  device, such as a firewall that its own collector reports, `upsert_device` would take that record
  over. `upsert_vm` then only sets where the VM runs, and its status if you pass one, and returns
  `None`. Write no ports for it then, and call `db.retire_interfaces` with an empty `keep` for the
  ones from before the other collector came. Your poll can come before or after the other one.
- **Name an adapter `Network adapter N`.** patchbay then knows that no cable ends on it. A name such
  as `net0` reads as a physical port.
- **Report each adapter's VLAN** with `db.save_adapter_vlans`. A guest can't see its own tag, so the
  normalizer puts the VLAN on the guest's port with that MAC, unless a switch or firewall config
  already says otherwise. What you report with `db.save_port_vlans` is left alone.

## Interface addresses

The **Routed** map connects a router or firewall to the networks that it has an interface address
on. Pass yours as `ip` and `ip6` on `db.upsert_interface`. If no source does that for a device,
patchbay reads the list that LibreNMS keeps:

- Only devices with the role `router` or `firewall` get addresses. A switch, access point, or host
  doesn't, so it isn't drawn as a router.
- If another source reports addresses for a device, patchbay stores none from LibreNMS for it.
- A port holds one IPv4 and one IPv6 address. Of several, patchbay picks the lowest on a network
  that it already knows, and doesn't draw the other networks of that port.
- Loopback and link-local addresses, `/32`, and `/128` are left out, and so are ports named like a
  container or VM bridge (`docker0`, `br-` and 12 hex digits, `podman`, `cni`, `virbr`, `veth`).
- The addresses don't add networks. A router connects only to networks that patchbay knows from
  another source, such as IPAM or a firewall. pfSense saves the networks of its inside interfaces,
  except those that another source has.
- Being on a network doesn't make a router its gateway. On a network that a source's own firewall
  has an address on, that firewall stays the gateway.
- LibreNMS reads addresses when it discovers a device, every 6 hours by default, or hourly in the
  stack. If the request fails, LibreNMS lists no address at all, or it lists no ports for a device,
  the last addresses stay.
- A router or firewall with no address on a known network stands apart on the map, past the last
  network.
