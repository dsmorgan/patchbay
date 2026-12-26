# Finish the setup

After the first password, setup screens add your first devices, your other sources, and a
backup. You can skip any screen: everything on them is also on **Settings**, which links
back to the setup screens until you finish.

An install that you restored doesn't show these screens. With engines of your own, patchbay
skips to the last screen: see [Use your own LibreNMS and Oxidized](own-engines.md).

On a new install, the monitoring engine takes a few minutes to start. The screens say so
until it's ready.

## What to have ready

- **For switches:** the name or IP address of one switch, and its read-only SNMP v2c
  community or SNMPv3 user. You set these up on the switch itself, usually under SNMP on
  its web page. Turn on LLDP or CDP on your switches: the topology map gets
  its best information from them.
- **For config backups (optional):** a read-only login on that switch.
- **For UniFi:** the address of your controller or console, and an
  [account for patchbay](#set-up-with-a-unifi-controller) on it.
- **For other systems:** the address of your firewall, hypervisor, or IPAM, and an account
  or API key. [Data sources](sources.md) says what each one needs.

The first screen asks **What runs your network?** For switches over SNMP, go on with the
form. If UniFi runs it, select **UniFi (a controller or console)**, or **Both** if UniFi
runs only some of it, such as your access points.

## Set up with switches

1. **Your first switch.**

   1. Add the SNMP credential.
   1. Add the switch by its name or address. patchbay looks it up first. If the form
      says that nothing is added yet, check it, and select **Add this device** again. The
      monitoring engine checks the switch over SNMP before patchbay saves it.
   1. If you want config backups, add the login, and check the model that patchbay suggests.
      patchbay trusts the first SSH host key that it sees from a device, so do this from a
      network that you trust. See [Config backup](config-backup.md).

1. **Its neighbors.** patchbay lists the devices that your switch hears and that nothing
   monitors. Add or dismiss each one. The list usually fills in within a few minutes. You
   don't have to wait: it's also on **Settings > Devices**.

1. [Platforms, key file, and backups](#save-the-key-file-and-a-backup).

## Set up with a UniFi controller

patchbay reads your gateways, switches, access points, and clients from the controller, and
changes nothing in it. They need no SNMP credential and no config backup login. The
controller can be the Network application on your own server, or a UniFi OS console, such as a
Dream Machine. UniFi OS consoles haven't been tested on real hardware yet: see
[UniFi](unifi.md).

1. On the controller, make an account for patchbay: a local one, not a ui.com account, with
   **View Only** access to the Network application and without two-step sign-in.

1. On **Your UniFi controller**, enter the address:

   - For a console, `https://` and its IP address, without a port.
   - For the application on your own server, its name and port, such as
     `https://unifi.example.net:8443`.

1. Leave **Site** empty, unless the controller has more than one. If it does, enter the site's
   ID, which is in the address of the controller's pages, after `/network/` or `/site/`.

1. Enter the account's user name and password.

1. Choose the **Certificate check**. Most controllers at home sign their own certificate, so
   pick **off: accept any certificate**. patchbay then can't tell if something else on your
   network answers in the controller's place, and gets the password. To rule that out, use a CA
   file.

1. Select **Save and read it**. patchbay says what it found, or what is wrong. **Test
   connection** tries the form without saving it.

1. Go on to [Platforms, key file, and backups](#save-the-key-file-and-a-backup).

If UniFi runs your whole network, **Ops** shows that the two engines have no devices. That's
normal. To add a switch later, use **Settings > Devices**.

## Save the key file and a backup

The last screen, **Platforms, key file, and backups**, has three parts:

1. **Other systems.** Add the firewall, hypervisor, or IPAM that you run, and use **Test
   connection** for each. You can also add them later on **Settings > Sources**.

1. **The key file.** Copy it off the host with the command on the screen, and keep it in a
   password manager, for example. It decrypts the credentials that patchbay saves, and no
   backup holds it. See [Copy the key file](backup.md#copy-the-key-file).

1. **A backup.** Select **Back up now**, and then **Download a backup**. On the page that opens, select
   **Download**, and go back in your browser. Keep the file apart from the key file.

Confirm that you saved the key file, and select **Finish setup**.

## Check that it works

Open **Ops > Collect**, and expand **Last poll**. Each source reports `[ok]`. In the first 30
minutes, patchbay says that the engines are still starting. A warning that is still there
later is a real one: see [Troubleshoot](troubleshoot.md).

What to expect on a new install:

- A device appears on **Overview** and **Topology** once the monitoring engine has read it,
  usually within a few minutes.
- Port graphs take about 15 minutes, because LibreNMS fills them in on its own schedule.
- patchbay can't see a cable to a device that reports nothing, or your internet connection.
  [Add those yourself](declarations.md).

Next, [set up alerts](alerts.md) and [use HTTPS](https.md).
