# Omada

patchbay reads your TP-Link Omada switches, access points, and clients from the Omada SDN
controller, through its Open API. The devices need no SNMP credential and no config backup login.

> **Tested on one controller so far,** version 6.3.2, by the person who contributed this source.
> If something looks wrong on yours,
> [open an issue](https://github.com/dsmorgan/patchbay/issues).

## Connect it

1. On the controller, add an Open API application for patchbay:
   - Choose client credentials as its mode.
   - Give it read permission only.
   - Copy the client ID and the client secret.

1. In patchbay, go to **Settings** > **Sources**, select **Add a source**, and choose **Omada**.
1. Enter the controller's address, such as `https://omada.example.net`, with its port if it has one.
   Then enter the client ID and the client secret.
1. If the controller signs its own certificate, set the
   [certificate check](sources.md#certificate-checks).
1. Select **Test connection**, and then save.

## Choose a site

Leave **Site** empty if the controller has only one site, or if you want the one named `Default`.
Otherwise, enter the site's name or ID.

patchbay reads one site. If you change it, the devices that only Omada reports for the old site
leave patchbay with the next poll.

## If the test fails

| What it says | What to do |
|---|---|
| The server answered, and refused the credential | Check the client ID and secret, and the application's permission |
| The controller has no site with that name | Check **Site**, and that the application can read that site |
| The controller has more than one site | Enter the name or ID in **Site** |
| A server answered, but not the way Omada does | Check that the address is the controller's |

## What patchbay reads

- **Switches and access points:** model, firmware, status, ports, speeds, and traffic.
- **Access point Ethernet ports:** the controller's port list gives every port of an
  access point, so a wall plate's three downlink ports show even when nothing is plugged in.
  On the wall models the uplink is `eth0.1` and the downlinks `eth0.2`–`eth0.4`; a single-port
  model such as EAP225-Outdoor shows just `eth0`. Rates and PoE stay with SNMP/LibreNMS.
- **Cables,** from LLDP and the controller's own topology.
- **Clients:** name, address, and the port or Wi-Fi network that each one is on.
- **VLANs** of the ports.
- **Config history** of each device and of the site, on **Configs**. Secrets are hidden.

patchbay doesn't read gateways yet.

## What to expect on the maps

- If LibreNMS also reads a switch, each port keeps LibreNMS's name, and its Omada label becomes the
  description. Without LibreNMS, the label is the port's name.
- Give a switch the same name in LibreNMS and in Omada. Otherwise it shows as two devices.
- An unmanaged switch that the controller detects shows under a 32-character ID, because the
  controller gives no name for it.
- While a device is offline, patchbay keeps its last config and VLANs.
