# Cables and other facts you add

patchbay draws your network from what your devices report. Some things nothing reports, such as a
cable to a TV. Add those on **Settings**, or in [a settings file](settings-file.md). All of them are
optional, and none changes your network.

## Add a cable

1. On **Settings** > **Cables**, select **Add a cable**. Or click a port's name on a device's page.
1. Pick the device and port at one end.
1. Pick the other end. If you don't know its port, leave the port empty.
1. Save. The maps show the cable with the next poll. If they don't, look at the entry: **not
   discovered** or **port not discovered** means that patchbay knows nothing by that name.

If a device reports a different cable on that port, patchbay normally shows the reported one, and
**Settings** tells you that yours disagrees. Mark the cable **Authoritative** to keep yours instead:
patchbay hides the conflicting live report and shows a warning on **Settings**, the device page, and
in MCP answers. Removing the flag or the entry lets the live report win again on the next poll. To
take a cable off the maps, delete its entry.

A mirror (SPAN) port needs an entry here, because no protocol says where it leads.

When an authoritative cable has endpoints on one of its ports, patchbay moves those host endpoints
across the cable behind the device at the other end. If that device has no free port, it follows its
other explicit connections until it reaches a device with a free port, where the endpoints are placed.
Under **Settings > Devices**, add a device to **Devices that pass endpoints through** (or set
`pass_through = true` in the settings file) to make patchbay continue past a device that does have a
free port. Removing the authoritative flag or entry restores the original placement on the next poll.

## Give a device another name

A source can call a device by a serial number or a second hostname. Under **Same device, different
name**, add that name and pick the device. patchbay then uses the device's own name everywhere,
including on **Routed**, where the name becomes another connection of the same device.

Without **Authoritative**, this doesn't merge two devices that your sources both report. With it,
patchbay merges the aliased device row into the device you picked and retires it; if a source reports
it again, each poll merges it again. Removing the flag or the entry lets the source's row return on
the next poll.

## Add an unmanaged switch

Under **Unmanaged switches**, pick the port that the switch is plugged into, and give it a name if you
like. patchbay draws the switch, with the devices that it sees on that port behind it.

The name can't be one that another device has, even an access point that's offline. If a device turns
up later with the same name, the entry says **not used**, and the maps show the switch as unmanaged
until you change its name. If one switch is plugged into two ports, add both ports with the same name.

## Tie a management controller to its server

Under **Management controllers**, pick the BMC, iDRAC, or CIMC, and the server that it manages.

## Add your internet connections

On the **Internet** tab, add an entry for each line, with your provider and the port where the line
arrives:

| You have | Add |
|---|---|
| One provider, one line | The provider, with its port |
| One provider, two lines | The provider twice, with a different port each time |
| Two providers | Each provider, with its port |

With only one provider, you can leave the port empty, and the map draws the internet at your firewall.
With more, each one needs a port. Otherwise the page says **not on the map**.

The order matters. patchbay matches the lines, in that order, to the gateways that your firewall
reports. If a provider shows the wrong gateway, move it up or down.

## Set the real speed of a line

A 3 Gbit/s internet line on a 10 Gbit/s port looks almost idle when it's full. Under **Lines slower
than their port**, pick the port and enter the real speed. patchbay measures load against it, and the map
shows both: "10G (3G)".

## Limit the VLANs of a trunk

patchbay reads each port's VLANs from the config backups of Ruckus or Brocade FastIron and Netgear
switches, and from the firewall. For a trunk on any other switch, it assumes that the trunk carries every
VLAN.

To correct that, go to the **VLANs** tab. Under **Trunks that carry only some VLANs**, pick the port and
list its VLANs, such as `1, 24, 30-39`. Your entry also wins over what patchbay read from the config, and
the page says whether the two differ.

## Set up patch panels

patchbay finds panel positions in your switches' port descriptions. Without an entry, it looks for a
number in square brackets, such as `nas1 lan1 [12]`.

If you write them another way, or have several panels, add each one on the **Panels** tab:

- **In port descriptions:** the text around the number, with `#` for the number, such as `[#]` or
  `attic-#`. Give each panel its own text, so that patchbay can tell them apart. For more complex cases,
  use a regular expression whose first group is the number.
- **Positions:** how many the panel has. If you leave it empty, the panel ends at the highest position
  in use.

## Order the Routed map

Under **Order on the Routed map**, on the **VLANs** tab, add networks by VLAN number or name. They come
first, in your order. The rest keep the order that patchbay works out.

The Authoritative flag is only on **Settings** and in `[[cables]]` / `[[aliases]]` entries in a
[settings file](settings-file.md); `PATCHBAY_LINKS` and `PATCHBAY_ALIASES` have no such flag.

## Names in entries

If an entry says **patchbay calls it** something else, use that name. Management controllers, internet
connections, line speeds, and other names need the device's own name.
