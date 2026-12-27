# Devices

Use **Settings** > **Devices** to choose which switches, routers, and other devices
patchbay monitors over SNMP. patchbay keeps the list, and the stack's monitoring engine
(LibreNMS) polls the devices.

You need:

- **The engines from the stack file.** With [your own LibreNMS](own-engines.md), add
  devices there instead.
- **To be signed in.** While sign-in is off, you can't change devices or credentials.

[UniFi devices](unifi.md) come from their controller, so don't add them here.

## Add an SNMP credential

On each device, turn on SNMP, with a **read-only** community or user, and allow the
patchbay host in its access list. Then, on the **SNMP** tab, add the credential and give
it a name. Many devices can share one. [Set up SNMP and SSH on your devices](device-setup.md) has the
steps for common devices.

- **SNMPv2c** needs a community.
- **SNMPv3** needs a user, a level, and the protocols and passwords for that level. Use
  `authPriv`, the most secure level, if the device has it. Each password has at least 8
  characters.

patchbay never shows a saved secret again.

## Add a device

1. On the **Devices** tab, select **Add a device**.
1. Enter its **Hostname or IP address**, and select **Look up**. patchbay asks DNS and
   fills in the name and the address. If DNS has no answer, enter them yourself.
1. Check the address, because your SNMP credential goes there. For an address on the
   internet, you also select a box to confirm it.
1. Pick the SNMP credential. If you want, also pick a
   [config backup login](config-backup.md).
1. Select **Add this device**. The engine checks the device first, which can take a
   minute, and patchbay adds it only if it answers.

The engine polls the device by its address, so monitoring goes on while DNS is down.

A short name, such as `sw2`, works only if the patchbay container has a search domain in
DNS. Otherwise, enter the full name.

### If the device isn't added

| What it says | What to do |
|---|---|
| It didn't answer a ping | Check the address, that the device is on, and that nothing blocks ping from the patchbay host. The engine didn't try SNMP |
| It answered a ping, but not SNMP | Check that SNMP is on, the credential, and the device's access list. If no other device uses the credential, enter a new secret in the same form. Otherwise, use **Change secret** on the **SNMP** tab |
| Another device calls itself the same | Two devices have one system name, as new switches with their factory name do. Change the hostname on the new one, and add it again |
| The monitoring engine is still starting | Wait a few minutes, and reload the page |

### If the device gives no system name and no type

The device answered, but its SNMP user or community can't read enough, or the SNMPv3
level is too low. Correct the access on the device, or select **Edit** and pick another
credential. After you correct the device, the message can stay for up to an hour. A few
devices never give more, and you can leave those.

## Add a discovered neighbor

**Discovered neighbors**, at the top of the tab, lists devices that your switches hear
over LLDP or CDP and that patchbay doesn't know. **Topology** draws them as **not
monitored**. If the list stays empty, turn on LLDP on your switches.

Open a neighbor, check its name and address, and select **Add**, or select **Dismiss** to
hide it. **Dismissed** has **Show again**.

- **from DNS** marks an address that patchbay looked up by the name that the neighbor
  gives itself. Any device can give any name, so check the address.
- **possible duplicate** means that your switch hears two neighbors on one port that may
  be one device. If they are, add only one.
- **behind** another switch means that a switch passed the neighbor's CDP on. The neighbor
  isn't plugged into that port, so the map shows no cable for it. If that's wrong,
  [add the cable](declarations.md).

A neighbor that no switch has heard for 7 days leaves the list.

## Change a device

Select **Edit** on its row to change its name, SNMP credential, config backup login, model,
or note. The device keeps its graphs and history.

- **Another SNMP credential:** the engine first checks that the device answers with it. If
  it doesn't, nothing in the form is saved. The device must answer also while it's paused.
- **A new name** applies in patchbay and the monitoring engine. Your cables, alert silences,
  and config backup login follow it. If the device reports a system name over SNMP, the maps
  go on showing that one. Change the name and the SNMP credential in two separate saves. If you restore a backup from
  before the new name, change the name again.
- **The address can't change.** To move a device to another address, delete it and add it
  again, which deletes its graphs and history.

### Reuse the old name of a renamed device

A new device can't take a name that another one had, because they would share one config
history. To free the name, such as for a replacement switch:

1. [Export your settings](settings-file.md) to a file.
1. In the renamed device's `[[devices]]` entry, set `was = []`.
1. Import the file from the command line.

The config history from before the rename then belongs to the device that takes the name.

## Change an SNMP secret

1. Give the devices the new secret, or let them accept both for a while.
1. On the **SNMP** tab, select **Change secret** and enter it.

The engine checks every device that uses the credential. If one doesn't answer, nothing
changes, and the page says why. The change can take a minute or two.

To change a credential's version, user, level, or protocols, add a new credential and pick
it on each device with **Edit**. You can delete a credential once no device uses it.

## Pause a device

Each row has two switches:

- **Monitoring** stops polling and alerts for the device.
- **Config backup** stops its backups.

Both keep the device's history and its credentials.

## Delete a device

**Delete** asks first, because **the device's history can't come back**. The monitoring
engine deletes its graphs, ports, event log, and alert history. patchbay also takes it off
the list, with the role that you chose and its config backup login. The login itself stays
saved for other devices.

If you only want to stop polling it, pause it instead.

## Choose a device's role

patchbay works out what each device is. If it can't, the device isn't on the map, raises
no alert when it goes down, and is on **Overview** under **Other monitored devices**.
Choose its role there, on the device's page, or under **Device roles** on the **Devices**
tab: switch, router, firewall, access point, or hypervisor.

- Your choice wins over the role that patchbay works out, on every page and in alerts.
- To go back to automatic, delete the entry.
- If **Overview** says that a chosen role has no device, the device got a new name. Change
  the name in the entry.
- **Same device as** means that patchbay has the device twice, under two names. Give only
  one of them a role, or the device is on the map, and alerts, twice.

## If the engine doesn't have a device

patchbay adds missing devices to the engine again at each poll, for example after you
restore a backup on a new host. If the engine refuses one, its row says why. The poller tries
again after an hour. To try at once, poll from **Ops** (all sources or LibreNMS), or run
`patchbay poll`.

If the engine has devices that aren't on patchbay's list, the page offers to
[adopt them](own-engines.md#move-to-the-engines-in-the-stack).
