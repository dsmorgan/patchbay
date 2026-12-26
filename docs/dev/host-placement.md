# Host placement on the routed view

The rules that decide which hosts the **Routed** map draws on which networks. The code is
`build_routed_graph` in `src/patchbay/routed.py`, and each rule has a scenario in
`tests/test_routed.py`: add one when you change how hosts, addresses, VLANs, or MACs are captured.
[ADR-0002](../adr/0002-routed-view.md) has the design.

Four principles come first:

- **Observation places a host.** An address, a VLAN, or a switch port that a source saw.
- **IPAM names, and never shows life.** It lends a name. It adds a network only to a host that
  something else saw. A documented gateway address is the router, and not a host.
- **What is off doesn't count.** A powered-off VM or a device that is down has no place, whatever is
  on record. The virtualization box lists them in its tooltip.
- **Each host counts once.**

## Devices and routers

An interface address puts a device on that address's network. For a router or firewall, it also
means that the device routes the network. Only a router's own interface addresses do that, so a
firewall VM's adapter without an address routes nothing. [Interface
addresses](plugin-devices.md#interface-addresses) says which addresses a router gets from LibreNMS.

A router that also has another VM name, and a hypervisor, get no network from a MAC table.

## VM adapters

The VLAN of an adapter's tagged port group places it, and so does an address that ARP, another
source, or IPAM has for its MAC. If those are on two networks, the VM shows on both. Only an adapter
with neither takes the VLAN that the switches learn its MAC in, or the VLAN of the access port that
learned it. On an untagged port group, the physical port decides.

A VM with adapters on several networks shows on each. The switches' MAC tables place nothing in these cases:

- The entry is on a port that is down or a mirror destination, or its switch is down or stale.
- The adapter is disconnected.
- Switches learn the MAC in different VLANs, unless the port group lets the guest tag its own
  frames.

The address that vCenter gives for a VM names no adapter. It counts as an adapter's own only if each
of the VM's other adapters has another address. Only adapters that vCenter labels
`Network adapter N` count, and not the guest's own interfaces.

### A guest can't see its own VLAN

The virtual switch adds and removes the tag, so a firewall VM reports no VLAN. The hypervisor knows
it. The MAC joins the two: vCenter's `Network adapter 1` and the firewall's `vmx1` are one adapter.
The normalizer puts the port group's VLAN (`vnic_vlans`) on the guest's port, unless a switch's or
firewall's config already says otherwise.

- ESXi gives `vmk0` its uplink's MAC. The management VLAN goes to `vmk0`, not to `vmnic0`.
- A guest's VLAN interfaces share their parent's MAC. The parent keeps the port group's VLANs.

## Other hosts

- **ARP and the controller:** hosts with the same short name on two networks are one host.
  Randomized MACs never join, because four iPads aren't one host. A wireless client counts inside
  its access point.
- **MAC tables:** these show hosts that ARP can't, such as those on an isolated VLAN. A MAC counts
  in the VLAN that the switch learned it in. If the platform doesn't report that, the port's access
  VLAN counts, and a trunk stays unknown. The exclusions for ports and switches above apply here
  too.
- **A MAC without a name or address** is usually a bond member or a kernel port of something that is
  already drawn. patchbay counts it, and doesn't list it.
- **A MAC that can't join** (a randomized one, or one without a hostname) and that already has a
  place by its address counts only there, even if a switch learns it in another VLAN.
