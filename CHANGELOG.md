# Changelog

This project follows [semantic versioning](https://semver.org/). In 1.x:

- **Upgrades** go from any release since 0.49.0 to any later 1.x, and you can skip
  releases. To go back to an earlier minor release, you restore a backup. See
  [Which upgrades work](docs/upgrade.md#which-upgrades-work).
- **The plugin contract** only grows. See [Writing a collector](docs/collectors.md), also for
  what it says about Python and libraries.
- **The stack file and the Podman units** keep their services, volumes, and `.env` keys.
  A minor release can add some. See [The stack file](docs/stack.md).

The database's tables, the pages, and the text of messages can change in any minor
release.

## [Unreleased]

## [1.0.0] — 2027-01-02

patchbay 1.0 is the first stable release. It has the features of 0.90.1, a few fixes, a guide for a Synology NAS, and steps for Docker from Ubuntu's snap store. It upgrades from 0.49.0 or later. From now on, the plugin contract, the stack file's layout, and the upgrade rules stay stable, as the top of this changelog says.

### Upgrade notes
- Update your stack file after the upgrade, also if you set no version in `.env`. The new file's default image tag is `1`, where the old one's was `latest`, so that a pull never moves you to 2.0 by itself. **Ops** says that your file is behind, and shows the commands. With Podman, install this release's unit bundle, as [the Podman guide](https://github.com/dsmorgan/patchbay/blob/main/docs/podman.md#upgrade) says. In a compose file or a plugin `Dockerfile` of your own, change `latest` to `1`. From a release before 0.53.0, also read the upgrade notes of each release in between. (#823)

### Added
- A guide for [a Synology NAS](https://github.com/dsmorgan/patchbay/blob/main/docs/synology.md), with an optional override file that starts patchbay again after a DSM update. (#830)
- Steps and an optional override file for [Docker from Ubuntu's snap store](https://github.com/dsmorgan/patchbay/blob/main/docs/troubleshoot.md#operation-not-permitted-with-docker-from-the-snap-store), which blocks patchbay's containers from starting with `operation not permitted`. (#832)
- On **Overview**, the card of a virtual switch, router, or firewall names its host, such as **VM on hyp1**. (#827)
- The repository has a [security policy](https://github.com/dsmorgan/patchbay/blob/main/SECURITY.md): how to report a vulnerability privately, and which releases get fixes. (#823)

### Changed
- The stack file and the Podman units are revision 3. Only the default image tag changed, from `latest` to `1`. (#823)
- The new-release box on **Ops** has steps for "image tags pinned" and "image tags not pinned", and no longer calls pinned tags the default. (#823)

### Fixed
- A VM that reports no main address, such as one without VMware Tools, now shows an address that another source has for it, such as the firewall's ARP table. It showed "-", with the addresses only in the "+N" list. (#825)

## [0.90.1] — 2026-12-30

Fixes and clearer pages, from testing the release candidate. There's nothing to do before or after the upgrade.

### Changed
- **tier lanes** on **Topology** is readable: it draws columns from left to right, from the internet to the hosts behind an unmanaged switch. patchbay places every device from its cables, so devices no longer cover each other, and each cable has its own row with its speed, load, and VLAN. Your own arrangement stays as it is when you turn the lanes off. (#815)
- The Overview's Attention box is now **Alerts**, as in the menu. It shows the menu's number, the top three alerts, and a link to the rest. Held alerts are counted separately and listed last. (#817)
- The headings on **Overview** use the same words and counts as the menu: **Gateways**, and **Devices** with its three groups under it. "Guests" is now "VMs" there, on the list of all VMs, and on a hypervisor's page. (#811)
- On **Routed**, the **Protocol** view shows IPv4 in blue and IPv6 in amber. A network with both shows two lines that touch, and each network's label says **v4** and **v6**. (#812)
- Clearer wording: the sign-in and setup messages, the tooltip on held alerts, the introduction on the Rules tab, and the `link-down` rule's description. The tips under the Topology map are shorter, with the keys for arranging it under "editing keys". (#819)

### Fixed
- On **Routed**, in the **Load** view, a router's load numbers no longer overlap the router beside it. (#810)
- Under **Cabled to** on a device page, and on **Routed**, a host or vSphere server without a device page no longer links to "Page not found". (#808)

## [0.90.0] — 2026-12-28

This is the release candidate for 1.0. From here to 1.0, patchbay gets fixes only. It upgrades from 0.49.0 or later. From 0.53.0, there's nothing to do before or after the upgrade. From an earlier release, read the upgrade notes of each release in between.

### Added
- The docs have [setup steps for SNMP and config backup](https://github.com/dsmorgan/patchbay/blob/main/docs/device-setup.md) on ICX, Netgear M4300, Cisco IOS, VyOS, and pfSense, and for SNMP on OPNsense. (#797)
- The plugin docs say which [Python version and libraries](https://github.com/dsmorgan/patchbay/blob/main/docs/dev/plugin-settings.md#python-and-libraries) a plugin can count on from 1.0. (#802)

### Changed
- **Topology** shows its legend above the map, as **Routed** does, and both show the tips on using the map under it. Snapshots do the same. (#792)
- The [Podman guide](https://github.com/dsmorgan/patchbay/blob/main/docs/podman.md#send-snapshots-to-a-host-folder) explains how to send snapshots to a folder on the host, in place of the steps to move any volume. (#799)
- The monitoring engine image is LibreNMS 26.12.2 (was 26.12.0), which fixes stacked traffic graphs and graph popups. (#806)
- The patchbay image has fastapi 0.168.5 and mcp 2.4.1. (#805)

### Fixed
- When you name an unmanaged switch after a device that patchbay already knows, **Settings** now says that the name is taken. Before, it saved the name, and the maps kept showing **unmanaged** without saying why. An entry whose name a device takes later is marked **not used**, and that device no longer gets the switch's cable on the maps. (#795)
- On **Routed**, the **Protocol** view shows that the internet provider's network carries IPv6 when the firewall has an IPv6 address there, even a single one (`/128`). It showed IPv4 only. (#800)
- When a plugin needs another version of a library than patchbay has, the log warns about it even if the plugin folder holds that version. patchbay always uses its own. (#803)
- With Podman, the help for **Deliver snapshot copies to the share** points to the steps in the Podman guide. The drop-in that it described before doesn't replace the share. (#799)

## [0.53.0] — 2026-12-26

### Upgrade notes
- If patchbay reads OPNsense, it now asks both DHCP servers, ISC and Dnsmasq, for leases at each poll. If **Ops** then names the privilege **Services: Dnsmasq DNS/DHCP: Settings**, grant it, or turn off **Query Dnsmasq leases** on **Settings > Sources** if Dnsmasq doesn't give out addresses. (#609)

### Added
- The OPNsense poll reads the leases of ISC DHCPv4 and of Dnsmasq, and combines them, so ISC static mappings no longer hide Dnsmasq leases. It skips expired Dnsmasq leases, and lists a host's IPv6 leases beside its IPv4 address. Two new settings under **Settings > Sources**, **Query ISC DHCPv4 leases** and **Query Dnsmasq leases**, choose which ones patchbay asks. Both are on by default. (#609)
- You can install a plugin without building a container image: put its wheel in a folder, and mount the folder read-only at `/plugins`. patchbay installs the wheels at each start, with no network access. One that fails doesn't stop the others, and the log names each version that it installed. The steps are in [Install a plugin](https://github.com/dsmorgan/patchbay/blob/main/docs/plugins.md). (#660)
- **Settings > Sources** lists the plugin files in `/plugins` that weren't installed, and why. (#777)

### Changed
- The documentation is now short pages, one for each topic, with an index in [docs/README.md](https://github.com/dsmorgan/patchbay/blob/main/docs/README.md). The configuration and deployment guides are lists of links to them. (#776)
- The **+N** list beside an address groups the host's addresses by scope: IPv4 private, shared (`100.64.0.0/10`), or public, and IPv6 unique local or global. The MCP `find` and `device` tools give each address its `scope`. Thanks to Finkregh for the idea and the first version. (#772)
- The edit form of a device says that the maps go on showing the system name that a device reports. (#777)
- **Settings > Devices** says when patchbay next tries a device that the monitoring engine refused, and a poll that you start tries it at once. (#777)
- **Ops** says that a poll has warnings, instead of "some sources failed", when no source failed. (#777)
- The OPNsense and pfSense source forms link to the privileges and the package that they need, the restore page's hint names **Back up now**, and a poll no longer says "no parseable configs" about devices without VLANs. (#777)
- The LibreNMS source form asks for an API token of a user who can edit devices, and says that a read-only user's token works with pinning set to **Off**. (#777)
- **Adopt devices** no longer says that patchbay never writes to your LibreNMS: pinning devices to their addresses does, and is on by default. (#777)

### Fixed
- The maps show a router or firewall VM that reports another name than its VM has, such as a new VyOS install, on its hypervisor. patchbay matches the two by the MAC addresses of the VM's adapters. **Routed** draws the router once, inside the virtualization box, and **Topology** draws its line to the hypervisor. If the match isn't clear, nothing changes. (#773)
- A settings file import that adds a device to a config backup login, and sets the login's password without its enable password, no longer deletes the saved enable password. The new device waits for both, and the command says so. (#791)

## [0.52.0] — 2026-12-25

### Upgrade notes
- If patchbay reads pfSense, give the API key's user the new optional privileges: `status/dhcp_server/leases`, `diagnostics/arp_table`, `routing/gateway/default`, `system/hostname`, `system/version`, `status/openvpn/servers`, `status/openvpn/clients`, and `status/ipsec/sas`. The [configuration guide](docs/configuration.md) lists each one and what it is for. Without them, patchbay reads what it read before, and the poll names what it couldn't read. patchbay now also counts pfSense's VPN gateways, so one that is already down raises an alert after the upgrade. (#765, #255)

### Added
- **Edit** on **Settings > Devices** can rename a device. The managed monitoring engine renames it too and keeps its graphs, event log, and alert history, and **Configs** shows the backups from before and after the rename as one history. A new device can't take a name that another device had before. (#747)
- **Edit** also changes a device's SNMP credential, in one form with its name, config backup login, model, and note. The monitoring engine first checks that the device answers with the new credential. If it doesn't, nothing changes. The device keeps its graphs and history. This needs the monitoring engine's image from the same release. (#748)
- **Overview** has a **Gateways** section: a card for each firewall gateway, VPN gateways included, with its status, address, delay, loss, and device. The menu counts the gateways above devices and VMs, shows the worst state, and links to the section. A gateway that loses packets over the alert threshold shows as amber. Snapshots count them in the header. (#767)
- The **Routed** map connects a router or firewall that patchbay knows only through LibreNMS, such as VyOS, MikroTik, or EdgeOS, to the networks that it has an address on. (#758)
- pfSense: the **Routed** map shows the firewall's networks and its internet side without another source, and patchbay reads the ARP table, active DHCP leases, and the pfSense version. A pfSense that you newly set up by its IP address gets its hostname as its name. One that patchbay already shows by its address keeps that name. (#765)
- The deployment guide explains how to set up HTTPS or a reverse proxy, and how to reset a lost password. (#728)

### Changed
- When you pick a saved config backup login for another device, or rename a login, you no longer enter its password and enable password again: patchbay uses the saved ones. An internet address still needs your confirmation, and a settings file import still never sends a saved password to another device or address. (#746)
- **Add a source** on **Settings > Data sources** always asks for the type of source, lists every type, and marks the ones that are set up. A second source of a type is refused and never replaces the one that you have. (#750)
- A device that gave no system name and no type now leads to **Edit** on **Settings**, where you pick another SNMP credential, instead of deleting the device and adding it again. (#748)
- When a device has no IP override in the monitoring engine, **Edit** says that the engine polls it at the address that its name has in DNS. (#754)
- The settings history records a failed change of a device's SNMP credential. (#754)
- When a firewall and an address manager both report a network, the address manager's name and VLAN win, whichever source polled first. (#765)
- With pfSense and IPAM, **Drift** lists a live address in a pfSense network that IPAM lacks as "live, undocumented", and no longer as an external address. (#765)
- The pfSense setup steps say to turn on **Key** authentication and **Read Only**, list each privilege, and use the current menu names. (#765)
- `patchbay restore --with-backup-signin` keeps the present password, or setup mode, when the backup has no password. A restore of such a backup into an empty data folder starts the stack in setup mode, with or without the option. (#744)
- patchbay no longer carries the code that converted databases from before 0.49.0, which it already refused. (#441)
- patchbay refuses a damaged database that lacks columns, and a backup of one, before it changes anything. The message says which columns are missing, and how to restore the newest backup that works. (#441)
- The raw source replies that patchbay keeps for debugging leave out more credential-like fields, such as `apiKey`. (#745)
- The README and the deployment guide's install, backup, restore, and upgrade sections are much shorter, and going back to an earlier release has a section of its own. What the stack does inside is in `docs/stack-internals.md`. (#728)

### Fixed
- **Change secret** on an SNMP credential refuses a new secret that a device answers only with an error, such as `authorizationError`. It names each such device, and each one that didn't answer, and nothing changes. (#754)
- While the stack's monitoring or config backup engine is still starting, patchbay no longer lets you add a source that would take its place. (#755)
- **Test connection** under **Data sources** also refreshes the list of sources. (#755)
- Setup says that saving the UniFi controller again replaces it, and its last screen no longer offers **Add a source** when every type is set up. (#755)
- A restore keeps people signed out after **Sign out everywhere** or a shorter sign-in lifetime. (#744)
- The **Routed** map no longer draws a router with no known network on top of another router. (#758)
- pfSense: OpenVPN and IPsec tunnels are collected. patchbay asked for them at paths that the REST API package doesn't have. (#226)
- pfSense: gateways on GIF, GRE, OpenVPN, IPsec, and WireGuard interfaces count as gateways, with their status on **Overview** and their alerts. Before, patchbay left them out. (#255)
- pfSense: a WireGuard tunnel whose gateway isn't monitored shows as "not monitored" instead of up, without the firewall's own address as its peer. An expected tunnel in that state raises no alert, and **Overview** no longer counts it as up. (#255)
- pfSense: a gateway that monitors one of the firewall's own addresses, which is what pfSense does for a tunnel gateway without a **Monitor IP**, shows as "not monitored" instead of up. (#255)
- pfSense: a WireGuard gateway with a name of your own, such as `SITE_B`, now shows its tunnel. Before, the name had to contain `WG`. (#255)

### For plugin authors
- The plugin contract is now version 5, and version 4 plugins still load without a change. (#766)
- `db.save_links` replaces the links under your own name, and `db.retire_interfaces` works without a port name prefix, so these go without SQL once your source no longer reports them. Shared LLDP links still age out. (#766)
- `device=` on `db.save_gateways` names the firewall that the gateways are on. (#767)
- `db.save_subnets` lets an address manager win over a firewall, whichever saved first. (#765)
- [Writing a collector](docs/collectors.md) says not to write a bridge-wide MAC list, such as a powerline adapter's, as a MAC table, and shows what to write instead. (#763)

## [0.51.0] — 2026-12-24

### Upgrade notes
- patchbay refuses a database, or a restore of a backup, from before 0.49.0, starting with this release. It changes nothing and says how to run 0.49.x first. The minimum stays 0.49.0 for 0.90.0 and 1.x, as the 0.49.0 notes announced, so from 0.49.0 or 0.50.0 there's no extra step. (#441)
- From 1.0, patchbay moves forward only between minor releases. To go back, you install the earlier release and restore the backup from before the upgrade. (#714)
- **Breaking for plugins:** a collector plugin written for an earlier release doesn't load on this one, and **Settings > Sources** says so. Its data stays, but nothing refreshes it: after about 2 hours its links expire, and alerts for its devices can open. Install each plugin's new version right after you upgrade patchbay, and not before, because it doesn't load on 0.50.0. If the plugin read its settings from the env file, set it up on **Settings**, under **Data sources**. (#717)
- If you run patchbay with the Podman units, install this release's unit bundle, as under **Upgrade** in the Podman guide, also if you changed only `Image=`. **Ops** doesn't say that your units are old, because the stack file's revision didn't change. The new units create a missing network at start and report the monitoring engine's health. If you keep full copies of units, update those too. (#668, #515)
- Switches, routers, firewalls, and access points that LibreNMS monitors, and that patchbay left out before, now show on the maps and can raise alerts. After the upgrade, look at **Overview**. If patchbay shows a device as the wrong thing, choose its role on the device's page or in **Settings > Devices**. If it isn't network gear, such as a server that shows as a switch, change its type in LibreNMS. If you set up OPNsense or pfSense by its address and LibreNMS knows it by another name, add the short LibreNMS name as another name for that address, under **Same device, different name** on **Settings > Cables and names**, to keep the cables that LibreNMS reports for it. (#681, #697)

### Added
- Setup asks what runs your network. For a UniFi controller, it goes to the controller's form, takes the site to read, reads the controller when you save, says why if it can't, and skips the switch screens. (#687)
- The UniFi source reads UniFi OS consoles and gateways, such as a Dream Machine, a Cloud Gateway, or UniFi OS Server, as well as a self-hosted Network application. Gateways appear as firewalls, with their ports, rates, cables, and clients. This isn't tested on a real console or gateway yet. (#686)
- A UniFi source can name the site to read, in **Site** under **Settings > Data sources**. If you leave it empty and there's no site `default`, patchbay reads the only site that the account can see. (#686)
- **Back up now**, on **Ops** and on the last screen of setup, makes a database backup at once. The pages say when the newest backup was made and whether it has your latest settings, devices, and password. A password that you set in the env file isn't in a backup. patchbay keeps the newest five of these, and they never remove a scheduled backup. Setup no longer offers the backup from before you set anything up. (#698)
- **Add a device** takes a hostname or an IP address, and shows the name and the address from DNS before anything is added. If the form says two different addresses, patchbay sends nothing until you say which one is right. (#673)
- The new `engine-empty` alert, also on **Overview** and **Ops**, says when the monitoring engine or the config backup engine lists none of the devices that Settings has for it. (#694)
- You can choose a device's role (switch, router, firewall, access point, or hypervisor) on the device's page, on **Overview** under **Other monitored devices**, or in **Settings > Devices**. Your choice wins on the maps, in alerts, and in the MCP tools, no poll changes it, and backups keep it. Delete the entry to go back to automatic. Deleting a device on **Settings** deletes its chosen role too, unless you add it again. **Overview** and **Alerts** say when a chosen role names no device, such as after a rename, and **Settings > Devices** says when patchbay can't tell what a device is. (#697, #724)
- With single sign-on and no `PATCHBAY_OIDC_ALLOWED`, every account at the identity provider can sign in. `patchbay web` now logs a warning about it at startup, and **Ops** shows one. (#716)

### Changed
- patchbay upgrades only a database that 0.49.0 or later has run on. `patchbay restore` and the setup page refuse an older backup in the same way. If the database's record of its release is damaged, patchbay backs up the database if it can, starts anyway, and says so in the log and on **Ops**. (#441)
- Every switch, router, firewall, and access point that LibreNMS monitors now gets its role from its type, whatever its make. It shows on **Overview** and **Topology**, counts in the menu, and raises an alert when it goes down. Before, LibreNMS alone gave a role only to Netgear, Brocade/Ruckus, and FreeBSD devices. A device that is already down raises no alert until it has been up. (#681)
- **Overview** lists the servers, storage, and other devices that LibreNMS monitors under **Other monitored devices**. (#681)
- An OPNsense or pfSense that you set up by its address, and that LibreNMS knows by another name, is one firewall on the map, and patchbay reports it down when its own source stops answering. (#681)
- **Topology** draws wired hosts, and the cables that you declared to them, on the ports of any router or firewall, not only on switch ports. Your map can gain boxes. (#686)
- Before a form sends an SNMP credential or a config backup password to an internet address for the first time, you confirm that address. When a password goes to several devices, you confirm each one that is on the internet. (#673)
- **Add a device** refuses loopback, link-local, multicast, and reserved addresses. (#673)
- Each discovered neighbor is one line that opens to its add form. patchbay fills in its address from what it stored or from DNS, says when two entries may be one device, and suggests the vSphere source for an ESXi host. With several SNMP credentials, none is preselected. (#673)
- When the monitoring engine can't reach a device that you add, patchbay names the address and SNMP credential that it tried, and says whether ping or SNMP failed. (#673)
- Setup keeps its steps on the page while you add your first switch and shows which ones are done. It asks for the config backup login once, after the switch is added, and you can correct a refused login or a wrong SNMP community or password there. (#677, #683)
- patchbay fills in the Oxidized model from the operating system that the monitoring engine found, when it knows the match. `ironware` is on the list of models. (#677)
- Setup offers data sources by what they are, with the products that patchbay reads, and leaves out the stack's own engines unless one has a problem. (#679)
- The SNMPv3 level on a new SNMP credential starts at `authPriv`, and levels are listed from the most secure to the least. Saved credentials keep theirs. When you correct an SNMPv3 credential, a password that you leave empty stays as saved. (#695)
- A new install says that its engines are still starting instead of warning about them for the first 30 minutes. An engine with no devices, or a config backup engine with no usable login, says what it waits for instead of `Connection refused`. (#672, #683, #687)
- When a config backup fails, **Configs**, **Settings > Devices**, **Ops**, and setup say why, such as a refused login or a wrong model, and link to where you fix it. A device says **backed up** only after a backup has succeeded, and a success from before you changed its login, model, or address doesn't count. (#682, #724)
- When patchbay writes the config backup engine's settings, the engine now tries a device once each round instead of four times, so that a wrong password is less likely to lock an account on a switch. A backup that fails for a moment also waits for the next round. (#682)
- After you correct a config backup login, model, or address, the config backup engine tries the affected devices again within about a minute, instead of at its next hourly round. (#682)
- patchbay moves your data sources from the env file to the database only if the service that moves them has every source that the web service and the poller had in their environments when they last started or polled. Otherwise **Settings** names the service that has the source, and you can go on without it. (#672)
- patchbay no longer copies variables from `data/.env` that change how programs run, such as `PYTHONPATH`, `LD_PRELOAD`, `PATH`, and `HOME`. Both services name the ones they skip when they start. If you need one, set it in the environment that patchbay starts in. Proxies and certificate files work as before. (#664)
- Under Podman, patchbay shows Podman and `systemctl` commands instead of Compose ones. In the stack, the log names port 8113, not the port inside the container. (#672)
- **Test connection** names the certificate choices when patchbay doesn't trust the server, suggests checking the address after a timeout, and, for UniFi, says when an account needs a two-step code, can't read the Network application, or can't see the site, and when the server refuses sign-ins for now. (#683, #686)
- Scheduled backups are on for every install that didn't turn them off. If you never answered "Turn on scheduled backups?" on **Ops**, the upgrade turns them on and closes the question. Each backup is as large as the database, and patchbay keeps seven: change that, or turn them off, on **Settings**, under **Backups**. An answer that you gave stays. (#715)
- After patch upgrades, patchbay also keeps the newest backup from before a minor upgrade, beside the last three. (#715)
- From 1.0, patchbay moves forward only between minor releases: it refuses a database that a later minor has opened, before it changes anything. To go back, install the earlier release and restore the backup from before the upgrade, which loses what changed since. The log of a refused start gives the commands and names the backup, and `patchbay mcp` refuses such a database too. Patch releases of one minor still move both ways. (#714)
- Data sources of the kind `monitoring` are now polled first, and the others by name after them, so a source that knows the hardware wins for a device that both name alike. (#718)
- A running service never creates the database: only its start does, or a command that you run. It reports a missing one with `503` on every page behind sign-in and in the log, and goes on when the file is back. To begin with a new database, restart patchbay. (#716)
- The setup and sign-in forms are limited to 64 KiB. (#701)
- The MCP `config_changes` tool can answer `oxidized: "waiting"`, with the reason in `oxidized_problem`, and `config_backup_unread_reason` can be `not_run`. (#672, #694)
- While an added device waits for its first poll, **Overview** and **Topology** name it and say when it appears, or where to see why it can't be read. A neighbor that you add keeps its box on the map until then. (#727)
- The error about a data folder that patchbay can't write says that running as your own user works only with `compose.app.yaml`. (#728)
- The setup screen for your switch's neighbors polls by itself while its list is empty, for about 10 minutes after you add a switch, and shows the neighbors when they arrive. When you run your own LibreNMS, setup lists it first. Setup no longer has **Skip this screen**: **Next** does the same. (#727)

### Fixed
- patchbay starts again by itself after a kill or a power loss in the middle of a write to its database. Before, every start failed, although the data was intact. (#663)
- On Podman 5, patchbay can write its requests to the monitoring engine again, so the engine no longer stays yellow on **Ops** and credential rotation works. With this release's units, the new monitoring engine image repairs an existing install at its first start. (#671)
- Under Podman, starting patchbay creates its two networks again if someone deleted them. You need the units of this release. (#668)
- **Topology** and the cable list no longer show a cable to a device that nothing monitors when another switch passed its CDP on. **Discovered neighbors** says which switch it is behind, also after you add that switch, and marks two names of one switch as a possible duplicate. (#678, #696)
- On **Topology**, lines stop at the box of a discovered neighbor instead of running through its name. (#680)
- A Wi-Fi client that disconnects no longer stays on an access point that another source spells differently, that the controller forgot, or that patchbay removed, or on a router with Wi-Fi. One controller no longer takes a client off while another lists it. (#657, #686)
- A device that answers over SNMP and gives no system name and no type no longer looks like a success: patchbay names the likely cause and leads you to a credential that fits. When a new device has the same system name as one that you have, it says so. The confirmation to delete a device says that its config backup login stays saved. (#695)
- A device that you just added no longer shows as missing, or as having no good backup, before the engines have had time to reach it. After a refused SNMP credential, what you typed stays in the form, except secrets. An empty neighbors list says why it's empty. (#672, #683)
- A device that you added by address, and that has no DNS name, no longer shows as a LibreNMS pin to fix. After a restore, by command or on the setup page, devices and backups aren't reported as missing or failed before patchbay has checked. (#694, #715)
- The setup page's **Restore** asks for the setup code before you choose the files, and a refused upload gets its whole answer instead of a blank page. Opening `/setup/restore` as an address leads to the setup page. (#684, #701)
- After a restore on the setup page, patchbay names the data sources that the backup doesn't bring, says when the old install's stack ran LibreNMS or Oxidized and this one doesn't, and no longer keeps sources in the env file for a `patchbay poll` on the old host. (#672, #684)
- A new install with all its engines from the stack file no longer says that built-in sources are still in your env file. **Ops** warns when patchbay can't read a saved login password. (#672)
- `patchbay settings import` says when it moved the data sources out of the env file, **Settings** no longer offers to go on without an engine that patchbay runs, `patchbay snapshot` without the web extra names the extra, and the starter plugin no longer removes VLANs when only some clients come with one. (#657)
- The deployment guide's steps to put the config repository back now keep the history that was there. (#698)
- The daily backup is skipped when it would leave the disk almost full, as **Back up now** is, and **Settings** and **Ops** say so. (#715)
- After an upgrade that was cut off, the next start always puts back the backup from before it. It no longer stops to ask you to remove the `.migrating` file because something wrote to the database since. (#715)
- A text where a number belongs, stored by a plugin, no longer breaks **Ports**, a device's page, the Overview, or alerting. The upgrade clears the ones that are stored. When a DHCP or DNS source and an address manager have the same address, the address manager's record wins, whichever source came first. A firewall port that reports `active`, `running`, or `associated` shows as up. (#717)
- A source that you set up on **Settings** and whose plugin isn't installed anymore now fails its poll and goes stale, instead of dropping out of the poll without a word. Install the plugin again, or delete the source on **Settings**. (#718)
- A plugin that never finishes no longer stops the poller for good. After 20 minutes, the poll ends, and the next one starts at once and leaves that source out for an hour. A plugin's bad error text, or a poll record that can't be saved, no longer ends the whole poll. (#718)
- When a reverse proxy doesn't pass on the browser's host name, the refusal of a form now says which header the proxy must send, and the configuration guide has the lines for nginx. When `X-Forwarded-Host` holds several names, patchbay takes the first. (#716)
- Under Podman, the upgrade steps stop the stack before they remove the old units, so that a unit a release dropped doesn't keep running, and the monitoring engine's two containers report their health. Sample logs and commands in the guides use placeholders instead of old version numbers. (#515)
- **show on map** on a device's page appears only when the map draws the device, and on a phone, a link to an entry on **Settings** opens at that entry. (#697)
- Setup offers to change an unknown config backup model at once, and says after two minutes without an ended run that a backup is slow and its model may be wrong. Netgear and TP-Link devices get a suggested model. (#699)
- Setup asks before **Next** or **Finish setup** drops something that you typed and didn't save, and shows a screen as skipped, not done, when nothing for it is saved. (#700, #724)
- Setup and Settings keep the setup code when new passwords are refused, suggest `https://` for an `http://` address on an HTTPS port, keep what you changed when you add an SNMP credential on the same page, and no longer widen **Settings > Logins** on a narrow screen. **Edit the login** shows only the login's fields, **last backup** counts **Back up now**, **Last poll** no longer shows the result for a source's old settings, a setup form that another tab left open leads to the home page, and several messages are corrected. (#700, #724)
- The **Settings** card for backups says that the last scheduled backup failed, not that the last backup failed, which read as wrong after a good **Back up now**. The row of a plugin whose settings aren't in use says why, and what to do. (#730)
- A neighbor that has a cable of its own elsewhere is no longer marked as possibly the switch it is behind under another name. (#730)
- The MCP `device` tool no longer fails for a device with a time that isn't a date, such as one that a plugin gave in milliseconds. That time is null in the answer. (#730)
- The deployment guide no longer recommends `user: "0:0"` for rootless Docker and Podman, which breaks the full stack. (#728)
- Setup no longer says that built-in engines read your switches on an install that has none, shows its advice for browsers without JavaScript only to them, and says the daily backup schedule once. (#727)

### For plugin authors
- The plugin contract is now version 4, and patchbay no longer loads a plugin written for an earlier one. Set `contract_version = 4`, declare your settings in `settings_fields` (`()` if you have none), and read them with `settings.values_for(self.name)`. (#717)
- A device's `status` must be `up`, `down`, `unknown`, or `None`, and `oper_status` and `admin_status` must be one of the words that the docs list. Map your source's own words, such as `online` to `up`. Any other word raises `ValueError`. (#717)
- A numeric field takes a number, text that spells one, or `None`. An empty text, `"auto"`, `True`, `False`, NaN, or infinity raises `TypeError` with the field's name. Times are in seconds, and one in microseconds or nanoseconds raises `ValueError`. So does a time more than a day in the future in `db.record_rates` or `db.record_boot`. (#717)
- `db.load_state` and `db.save_state` keep one JSON value for your source between polls, such as the counters that a rate needs. (#717)
- [Writing a collector](docs/collectors.md) lists every field and its values, the port names that patchbay recognizes, what a DHCP or DNS source writes, and how to make a test database. (#717)

## [0.50.0] — 2026-12-23

### Added
- A starter plugin in `examples/starter-plugin` is a complete collector plugin to copy, with a made-up server, tests, and a Dockerfile. CI runs its install steps with Docker and Podman, and the docs say how to install a plugin next to the container image with either one. (#641, #653)
- A plugin can declare its settings. You then set it up under **Settings > Data sources** like any other source, with an encrypted credential, a certificate check, and **Test connection**. The settings file has `[[plugins]]` for them, and `secret_env` names the environment variable that an import reads each secret from. A plugin that declares nothing keeps reading its own environment variables. (#644)
- A plugin can say what kind of source it is, such as a controller, a hypervisor, or a firewall. It then ranks, wins ports, and looks on the maps as a built-in source of that kind does. It can also set a title and the version of the plugin contract that it needs, which is 3 in this release. (#641)
- A plugin of the new kind `cable` reports cables that LLDP and MAC tables can't show, such as a powerline pair. They replace a guessed unmanaged switch on the same port, and a declared cable wins over them. (#641)
- A plugin can report a pass-through, such as a powerline pair or a wireless bridge, and patchbay places the hosts behind it at its far end. (#642)
- A plugin can store everything that a built-in source can through documented helpers, without SQL. patchbay's tables aren't part of the plugin contract, and a release can change them. (#643)
- A plugin can store a device's config as structured data. Its history shows on **Configs** with the plugin's name, and patchbay replaces the secrets that it recognizes before it stores anything. (#643)

### Changed
- The collapsed side rail shows devices and VMs the same way: an icon, the total, and the count of the worst status, which is red for down, amber for stale, paused, or changing, grey for off, and green when everything is up. (#651)
- If the key file is missing, patchbay no longer makes a new one when you save a credential or a webhook, or import a settings file, because patchbay couldn't read the credentials it already holds with a new key. Put the file back, enter again what **Settings** says it can't read, or add `--new-key` to `patchbay settings import`. (#644)
- **What changed** on **Configs** names the source of each change when a device has more than one history, and the setting **Firewall config versions to keep** is now called **Config versions to keep**. (#643)
- A plugin that takes a built-in source's name, or that needs a newer version of the plugin contract, no longer loads, and **Settings > Sources** says why. Before, a plugin with a built-in source's name replaced that source. (#641)
- `db.upsert_device` takes a fixed list of fields and no longer accepts `last_seen`, which patchbay sets itself. A plugin that passes it gets a `TypeError`. (#643)
- After you save a plugin's credential, going back to 0.49.0 can stop the sources that are still in the env file, because 0.49.0 takes any saved credential to mean that the database owns the sources. Before you go back, delete the plugin's entry on **Settings**. (#644)

### Fixed
- **Find** no longer keeps showing a Wi-Fi client on an access point that was removed from its controller, or that the client left for a wired connection. (#642, #656)
- pfSense now ranks as a firewall when patchbay merges records of one device, as OPNsense does. Before, it ranked last, so for a firewall that vSphere or phpIPAM also reports, the name of the source, the vendor, or the management address can change to pfSense's. If you set `PFSENSE_HOST` to a host name, that name can replace an IP address. (#641)
- A plugin no longer stops the poll, the web process, or a page when it fails to load, when its check for its settings fails, or when it exits during a poll. It counts as a failed source. A plugin whose entry point names its class now loads. (#641)
- A plugin's error can't show its credential in the log, in polls, or in the support bundle. (#641, #644)
- The messages of `patchbay mcp` and `patchbay snapshot` about the missing web extra now install patchbay from its repository, because the package of that name on PyPI is another project's. (#653)

## [0.49.0] — 2026-12-22

### Upgrade notes
- Release 0.90.0 will upgrade only a database that 0.49.0 or later has run on, because it removes the code that converts older ones. Before you upgrade to 0.90.0, run 0.49.x and let it poll once. If you upgrade to each release as it comes out, there is nothing more to do. (#441)
- Clock times in the UI and in snapshots are in the server's time zone, which is UTC until you set `TZ`. To see your local time, set `TZ` for the containers, for example `TZ=Europe/Berlin` in the `.env` file next to `compose.yaml`, and recreate them. The daily snapshot and the scheduled backup follow the same zone. (#620)
- The stack files and the Podman units now name exact MariaDB and Redis images. After you refresh those files, `docker compose pull` no longer updates MariaDB or Redis by itself: to get their updates, download `compose.yaml` (or the Podman unit bundle) again when you upgrade, even if **Ops** doesn't ask you to. (#515)

### Changed
- Clock times in the UI and the snapshot show the server's local time with its zone, such as `14:54 EST`. Set `TZ` to choose the zone. (#620)
- Durations read the same everywhere (`5 min`, `2 h`, `3 d`), backup sizes read as `1.1 MB`, and the Settings overview says `every 5 minutes`. (#620)
- The MCP `drift` tool gives the pin refusal times `since` and `next_try` in ISO 8601 UTC, not as Unix numbers. (#620)
- **Settings > Devices** picks each device's config backup login, and asks for a password only when patchbay needs it for that device. **New login...** there makes a login and gives it to the device in one save. **Settings > Config backup logins** is the one place to change a saved password: a different password typed on a device's form is refused. A password typed on a device's form goes to that device and to those that already had it, not to others that wait for theirs. (#637)
- **Settings > Devices** says whether a password and an enable password are saved for the login you pick, and whether the device can use them. Settings tables edit one row at a time: opening another drops what you typed. (#629)
- Pages use plain names for link sources, alert rule settings, silences, device roles, and data sources, say "Delete" for every deletion and "version" for config history, and no longer write "1 ports". (#622)
- The stack files and the Podman units pin MariaDB 10.11 and Redis 7 by digest. You get the pins when you next refresh those files. (#515)
- The Backups page says that scheduled backups share the data volume with the database. (#515)
- The MCP library is 2.4.0. Answers from the MCP tools are more compact, and an error message for bad input no longer repeats what was sent. An install from source needs `mcp` 2.4.0 or later. (#635)
- The link source tiers are defined in one place, so a new collector that reports links changes one list. (#624)

### Fixed
- Saving only a new password for a login no longer deletes its enable password after a device's address changed. (#629)
- Pages no longer show a few things that weren't true. Internet and VPN links show the WAN or tunnel port's own VLANs instead of the firewall's inside ones. On **Ops > Status**, an engine that patchbay doesn't check, and a part the engine doesn't report, are gray instead of green. A powered-off VM reads "off". The **Overview** port count matches the **Ports** page. The snapshot's device heading matches its header. A stale device's page says when it was last reported. The pin setting says where the LibreNMS token is. The link from a VM to its host names no port called "vm". (#618)
- The maps match their legends, explain an empty map, keep labels and addresses readable, and use plain words in tooltips. The demo network now has VLAN members and real source names. (#621)
- A page that can't be shown, such as an unknown device, says why in a normal patchbay page instead of raw text. (#619)
- A device that fails to add keeps what you typed, except passwords, and gives a plain reason. (#619)
- **Alerts** fits narrow screens, port speeds take less height, and **Ops** shows the whole stack file commands with a **Copy** button. (#619)
- Page titles match on every page, and **Settings** explains patch panels and logins again. (#619)
- Under Podman, **Ops** says "Podman unit bundle" instead of "stack file", and several out-of-date lines in the guides are corrected. (#515)

## Earlier releases

For 0.48.0 and earlier, see the [changelog archive](docs/changelog-archive.md).
