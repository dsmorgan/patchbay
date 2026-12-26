# Changelog

This project follows [semantic versioning](https://semver.org/). Before 1.0,
the shared model and the `PATCHBAY_*` declaration syntax may change between
minor versions; the collector contract in
[docs/collectors.md](docs/collectors.md) is the interface most likely to stay
put.

## [Unreleased]

### Added

- Device graphs and optional port-rate polling can come from Grafana and a Prometheus-compatible datasource (such as VictoriaMetrics), chosen under **Settings > Statistics**. **LibreNMS** remains the default. A reference dashboard template is in `docs/grafana-dashboard.json`.
- Statistics backends are pluggable (`src/patchbay/stats/`): each can declare its own settings, data source, connection test, graphs, and optional port-rate polling, so a new backend is a new module with no core edits.

### Changed

- **Settings** puts the statistics choices in their own **Statistics** section.

### Added
- The OPNsense poll reads leases from every enabled lease backend (ISC DHCPv4 and Dnsmasq) and combines the answers, so ISC static mappings no longer hide Dnsmasq leases. Expired Dnsmasq leases are skipped, IPv6 leases are kept in the address lists without overwriting an endpoint's IPv4 address, and its `*` placeholder hostname is treated as no name. Two new settings under **Settings > Data sources**, **Query ISC DHCPv4 leases** and **Query Dnsmasq leases**, choose which backends patchbay asks. Both are on by default, so both lease endpoints are called until you turn one off. For Dnsmasq leases, grant **Services: Dnsmasq DNS/DHCP: Settings**. A firewall with no active ISC leases can get a 403 note on each poll until you grant it or turn **Query Dnsmasq leases** off. A 403 from another lease backend stays out of the poll summary when one supplied active leases, but stays when it supplied only static mappings. (#609)
- A plugin can be installed without building a container image: mount a read-only folder of wheels at `/plugins`, and patchbay installs them offline at each start with uv (no package index, builds, or `git` in the image), fresh into an empty plugin folder. A plugin can depend on patchbay's own libraries and on `patchbay` itself, which stay at the image's versions; the folder may hold wheels for more than one version or architecture. Plugins are added one at a time, so a failed or damaged wheel, a plugin that needs another version of a library than an installed plugin does, or the time limit skips only what it affects and leaves the others working. The log names each installed version and any ignored source archive. A `.pth` file makes the plugins visible to `docker exec` too. The Docker and Podman guides document building a wheel with patchbay's image, with a derived image kept as an alternative. (#660)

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

## [0.48.0] — 2026-12-22

### Upgrade notes
- The config backup engine runs Oxidized 1.0.0. Nothing changes for the models that ship with Oxidized: the config, the device list, the SSH host keys, and the config history carry over. If you keep a model of your own in the engine's folder (`model/<name>.rb`) with non-ASCII characters in a regular expression or a string operation, make those literals binary, such as `"é".b`, or its devices' backups fail. An IOS device with more than one `key` line in a `tacacs server` or `radius server` block gets one stored change on its first backup, when the key it used to show is hidden (#574).

### Changed
- patchbay says why the VLANs of a switch are old when the config backup engine has backed it up but patchbay couldn't read the latest backup. Before, a backup that parsed to no VLANs (a config cut short, or a model's changed output) left the last readable VLANs in place with only the warning color, which looked the same as backups that had stopped. Now the 802.1Q tooltip, the note above the ports on the **Device** page and in snapshots, and the device table on **Configs** name the case: the last backup failed, patchbay couldn't fetch the latest backup, or patchbay couldn't read VLANs from it, with the time of that backup. The Oxidized status line on **Ops > Status** lists the unreadable nodes, and the MCP `device` tool has `config_backup_unread_reason` and `config_backup_unread_at` next to `config_backup_old`. patchbay keeps the last readable VLANs as before, and stores only each node's name, reason and time. (#613)
- The config backup engine's card on **Ops > Status** shows its version, as the monitoring engine's card does, instead of "version unknown". The engine's image reads the version from the installed Oxidized when it is built, so a Dependabot bump of the pinned Oxidized follows by itself, and records it in the engine's link file, `config-backup.json`, which patchbay reads. The card keeps "version unknown" for an engine from an older image, until you upgrade it. (#595)
- The monitoring engine image is LibreNMS 26.12.0 (was 26.11.0). The stack test's legacy SSH device now reads `sshd -T` output in either letter case, because the OpenSSH in the newer Alpine prints option names as `KexAlgorithms`, not `kexalgorithms`. (#573)
- The config backup engine runs Oxidized 1.0.0, up from 0.38.1. Upstream calls it a minor step, and you don't need to do anything: the config that patchbay writes, the device list, the recorded SSH host keys, and the config history in the engine's git repository carry over as they are, and the Configs pages read the old and new history as one. One stored diff can appear: Oxidized's `ios` model now hides every `key` line in a `tacacs server` or `radius server` block, where 0.38.1 hid only the last, so an IOS device with more than one `key` line in such a block gets one change on its first backup under 1.0.0, when the key that it used to show is hidden. Oxidized adds the models `srlinux` (Nokia SR Linux) and `sofinet`, and removes `supermicro`, which already failed to load, so the engine already left a device with that model out (use `edgecos`). Oxidized now handles device output as raw bytes: if you keep a model of your own in the engine's folder (`model/<name>.rb`) that uses non-ASCII characters in a regular expression or a string operation, make those literals binary, such as `"é".b`, or its devices' backups fail. A hand-written config that turns on Oxidized's web API now logs a deprecation warning at start, because the image still ships oxidized-web 0.19.0; the API answers as before. (#574)
- **Settings > VLANs > Trunks that carry only some VLANs** says when you need a row: for a trunk on a switch whose config patchbay can't read, or to correct what it read. A row wins over the config. Each row now says whether it is the same as the switch's config (so you can delete it), or differs from it (and what the config says). patchbay never deletes a row itself. (#614)
- **Settings > Sources** lists the collector plugins that you install as separate packages, so the page agrees with the polling count on **Settings**. Each shows its name, its entry point, whether it loaded and is polled, and, for a plugin that failed to load, the error class (the server log has more). The list is read-only, because a plugin reads its own settings, and it is absent when you have none. ([#610](https://github.com/dsmorgan/patchbay/pull/610), thanks [@Finkregh](https://github.com/Finkregh))

### Fixed
- A link's speed no longer depends on which end of the cable comes first. When both ends report a speed, the map's edge label and width, its slow-link color, and the **slow-link** item on the Overview all use the slower of the two, where they used to take whichever end sorted first and skip the other. A cable with a declared capacity on both ends uses the lower one, and the label shows a capacity only when it is below the link's speed. A **slow-link** warning can now appear for a link whose slower end used to be ignored. A link with only one reading uses it, and one with none is still not slow. ([#607](https://github.com/dsmorgan/patchbay/pull/607), thanks [@Finkregh](https://github.com/Finkregh))
- **Ops > Status > Version** says when it last checked for a newer release in the same units as the rest of the UI ("14 h ago", "3 d ago"), not in raw minutes, and a **Check now** button beside it asks right away and updates the line. The button sends the one request the daily check sends, at most once a minute, and it is gone while **Check for new releases** is off. The same units now show on Ops' **Last poll**, on the engine credential rotation lines, and on the SNMP rotation notice. (#611)
- The collapsed rail keeps the VM count. It shows under the device count, tagged "VM", and its tooltip still says how many VMs are up and off. (#596)
- The top bar's poll time, stale-source count, and **auto-refresh** toggle now show on every page, including Configs. The shell context supplies them, so a page can't leave them out. Pages with forms or open output still hold off a reload while you type or review. (#597)
- On the Routed map in the Evidence mode, the small squares on a network's tag show their source colors at any zoom. The tag's thick outline in the network's color used to cover them, so a zoomed-out map showed purple squares, and one could look solid. The squares now have a thin outline in the card color, as in the legend. (#598)
- The graph proxy finds a device's graphs in LibreNMS when LibreNMS names it by hostname (an FQDN or an IP address) and patchbay names it by sysName, for switches, access points, and the rest. It matches the hostname first (exact, then without the DNS domain), then the sysName, in any letter case, skips disabled and ignored LibreNMS devices, and tries LibreNMS's own hostname, sysName, and device id. If a name matches more than one LibreNMS device in the same step, it shows no graph instead of picking one, and a name that neither patchbay nor LibreNMS knows is never passed on. ([#608](https://github.com/dsmorgan/patchbay/pull/608), thanks [@Finkregh](https://github.com/Finkregh))

## [0.47.0] — 2026-12-21

### Upgrade notes
- The address lists on **All AP clients**, **All guests**, the Overview, and the device pages now take the firewall's IPv6 neighbor (NDP) table. To list those addresses, give patchbay's OPNsense API user the privilege **Diagnostics: NDP Table**, under **System > Access > Users**. Until you do, each poll notes a 403 for `diagnostics/interface/get_ndp`, and nothing else changes. (#579)

### Added
- **All AP clients** and **All guests** list every IPv4 and IPv6 address that the sources report for a client or VM, not only one. The address column keeps the address it showed, and a **+N** pill after it opens a list of every address with its family, the sources that report it, how long ago one last did, and, for a VM, the network adapter that has it. An address that DHCP, ARP, or the controller reports is listed under the host that holds it as drift judges, so a Wi-Fi bridge doesn't list the addresses behind it. The list opens on hover, and on a click, a tap, Enter, or Space until a second press, Escape, a press elsewhere, or focus moving on; it floats above the page, so the table doesn't widen. The Overview's guest tables, the device page's guests and endpoints, and snapshots show the same. The addresses come from each VM NIC's guest tools through vCenter (`guest.net`), a wireless client's IPv6 addresses where the UniFi controller reports them, and the OPNsense NDP table, which needs the optional privilege **Diagnostics: NDP Table**, beside every address that ARP, DHCP, and the controller already report. Link-local addresses aren't listed. pfSense adds no IPv6 addresses: its REST API has no NDP table. The MCP `find` and `device` tools give each device, guest, and endpoint the same list in a new `addresses` field, with each address's `last_seen`; `find` puts a MAC's list on its first endpoint entry only. The new addresses are shown, not judged: they live in their own table, so drift, the endpoint's address, the maps, and every count stay as they were. (#579)

### Changed
- The Topology map opens with the richest view: the **Evidence** mode, with **wired hosts**, **behind unmanaged**, **edge chips**, and **zones** on, and **hide offline & unlinked**, **core only**, **tier lanes**, and **port names** off. Topology and Routed both open **locked**, on the live pages and in snapshots, and Routed opens in **Routes** with **multi-homed hosts** and **single-homed groups** on. Click the lock button to unlock a map; the page remembers that. A choice you made on a live page, or in a link, still wins, but an option you left at an old default now follows the new default. The Routed legend in the Evidence mode draws each source's color as the small square used on a network's tag, next to its line, and says what the squares are: every source that reports the network, strongest first. (#583)
- **Settings** has one row of tabs, in the style of **Alerts**, in place of its second left rail: **Overview**, then **Sources**, **Devices**, **SNMP**, **Logins**, **Cables**, **Internet**, **VLANs**, **Panels**, **Polling**, **Backups**, **Sign-in**, and **File**, with a thin divider between the four groups. The page keeps the section's full name as its heading, and each section keeps its address. **Find a setting** sits at the right end of the row, and the content takes the full width. The row scrolls sideways on a narrow screen. (#586)
- An unmanaged switch that patchbay infers reads "unmanaged switch on sw1 1/0/8", the switch and port it hangs from, with no "?" for its own unknown port. It replaces `unmanaged@sw1:1/0/8 ?` in the **Seen at** column on **Drift**, in the text of link and slow-link alerts, in the **Cabled to** table, on the device page and snapshot, and on the Topology map's tooltips and side panel (#584). The stored name is unchanged, so alert keys, silences, and links keep matching, and the MCP tools keep `name` and add a `label` (`a_label` and `b_label` on `links`) next to it for an inferred unmanaged switch. The **Port** column of a host behind one reads "-" in place of "?".
- The rail counts devices and VMs apart, directly below **Overview**. **Devices** counts what the Overview shows as cards: switches, routers, firewalls, access points, and hypervisors, with a virtualized firewall counted once, as a device. **VMs** has its own line that opens the list of all guests (which names any guest the rail counts as a device, and now lists a VM whose host isn't known), and a powered-off VM counts as **off**, in gray, not as **down**. So the red number is devices that failed, not VMs you turned off. A monitored device with no role, such as a server that patchbay doesn't recognize, has no card on the Overview and is no longer in the total. The collapsed rail shows only the device count and, when it isn't zero, the down count. Snapshots carry the same counts. (#567)
- Layout and wording fixes. A port's "up · 23 h ago" on **Ports**, the **When** date in **Alerts > History**, and the dates in **Alerts > Silences** stay on one line, and a silence's reason has room. **Save** sits in the same place, at the end of a footer row, on every card in **Alerts > Rules**. Topology and Routed group the lock button with **Fit** the same way. The Overview link reads **all AP clients**. The intro under **Drift > LibreNMS pins to fix** is two short sentences. (#578)
- **Ops** has four tabs, in the style of **Alerts**: **Status**, **Collect**, **LibreNMS pins**, and **Env file**, at `/ops`, `/ops?tab=collect`, `/ops?tab=pins`, and `/ops?tab=env`. **Status** has the items to review, each folded to one line with its **Dismiss** or choice inside, then the version, the engines, and the support bundle. **LibreNMS pins** carries a badge with the number of pins to fix. The sign-in warning stays above the tabs, and the section intros are one line each, with the detail in tooltips. Each engine shows as a card, side by side as on the Overview: one status light, its name, its version (or "version unknown"), and when it last did its work. **Details** folds the parts, errors, next steps, and, on the monitoring engine, its credentials, and opens only when the engine needs a look. An old link such as `/ops#pins` still lands on its tab. (#587)

### Fixed
- A device's status dot now uses the same state as the rail and the alerts, so a dot, the count, and the alert agree. Green is up; red is down, which now includes a vCenter host that is disconnected as well as one that isn't responding (before, a not-responding host showed amber and a disconnected one showed no color); amber is paused, stale (no report for 2 hours, which used to keep its last color, often green), or changing (upgrading, provisioning, missed heartbeats, unknown); gray is a VM that is off (it showed red). The Overview cards and guest tables, the device page, the Topology map and its detail panel, and snapshots all follow it, and the status word stays in the dot's tooltip, with the reason added when the dot is amber because the device is stale. **Routed** now treats a not-responding or disconnected host, in any letter case, as off the network too, and a stale VM no longer counts in "VMs running". Two counts change: a disconnected vCenter host now counts as down in the rail and raises the device-down alert (its cable alerts are now held, as for any down device), and the rail adds **changing** next to **stale**, so the numbers add up to the total instead of leaving devices that are upgrading or unknown out. (#577)
- **Configs > Devices and their last backup** lists a device once when more than one thing backs it up. A firewall that patchbay keeps config history for and the config backup engine also backs up was two rows, such as `fw1` with model `config.xml` and `fw1.example.net` with model `OpnSense`. It is one row now, matched by the device's name, with a line for each backup: "firewall API · config.xml" and "config backup engine · OpnSense", each with its own last backup time, status, and link to its history. The dot is the worse of the two statuses. A device with one backup looks as before. The timeline, the snapshot, and the MCP `config_changes` tool, which keep a firewall's two histories apart by source, don't change. (#582)
- A wired host that left the network no longer stays up on the map for as long as LibreNMS keeps its old MAC-table entry, up to 10 days. A host's last-seen time is now when its switch last saw it. If the switch hasn't reported the host for 2 hours, up to its latest read, the host shows as unknown, unless the firewall's ARP table listed it in that time. It leaves the map 7 days after it was last seen, not 7 days after LibreNMS drops the entry. When a read finds the MAC on another port, the old entry gives way at once: on the same switch, on another switch, behind an unmanaged switch, or when the old switch is down. A port of another switch that has a known cable, or leads to the old switch, doesn't count, because the host can be behind it. An unmanaged switch's MAC count and the Overview's "live on switch ports" leave out entries that the switch no longer reports. With LibreNMS's default schedule, which reads MAC tables every 6 hours, a host that is asleep during a read and isn't in the ARP table shows as unknown until the next read. (#569)
- An alert held because a device's polling is paused is tagged "held: sw1 is paused", not "held: sw1 is down", on **Alerts**, the Overview, and the MCP `alerts` tool, matching the rail and the device page. When devices in both states hold one alert, the tag names each, such as "held: sw2 is down and sw1 is paused". The tooltip now says a paused device holds alerts too. Which alerts are held, and the rail's count, don't change. (#575)

## [0.46.0] — 2026-12-20

### Added
- **Settings > Devices** has a **Monitoring** and a **Config backup** column, each with an on/paused switch and the state under it. **Monitoring** pauses the engine's polling of a device with the engine's own disable flag, so the engine keeps the device, its graphs, and its history; a restore adds a paused device again and pauses it. **Config backup** leaves the device out of the engine's device list and keeps its login, so resuming needs no password. If someone turns polling back on in the engine itself, the row says so, and patchbay doesn't pause it again. The settings file gains `polling = "paused"` on a `[[devices]]` entry and `paused = true` on a `[[device_logins]]` entry. (#552)
- A device gets its config backup login where you add it: the add form takes an optional login, Oxidized model, and the login's password, and saves them with the device, so you no longer add a device twice. **Edit** on a device's row gives it a login or takes it away. A device new to a login still takes the login's password again. **Config backup logins** keeps its logins and its device checklist, and its **Devices** column links each device to its row. (#552)
- The Topology map draws each discovered neighbor, a device that a switch hears over LLDP or CDP and that nothing monitors, as a dotted "not monitored" node with the cable that the switch reports. Clicking it opens a panel that links to its row under **Settings > Devices > Discovered neighbors**, where you add it; once added, it is drawn as the device it is. A dismissed neighbor isn't drawn. Snapshots draw the same nodes, and the MCP `links` tool lists their cables with the status `unmonitored` and the note "discovered neighbor, not monitored", so an assistant never reads one as a monitored device. (#551)

### Changed
- **Neighbors not monitored yet** is now **Discovered neighbors** (in the Settings menu, its heading, and its search keywords), and it is the first card on **Settings > Devices**, above **Add a device**, because most devices start there. (#551)
- The rail counts a device whose polling is paused under a third count, **paused**, not under **down**. The device page and the maps say "paused", not "disabled". (#552)
- While the config backup engine runs on its own files, **Config backup logins** lists the devices that it backs up, from the last poll, instead of "None yet", and says that the backup switches take effect after the switch to patchbay's files. (#552)
- **Ops** shows upgrade steps for each way to install, collapsed, with the Podman block open under Podman and the pinned one otherwise: Compose with pinned tags (sets `PATCHBAY_VERSION` and `PATCHBAY_ENGINES` to the new version first), Compose with `latest`, and the Podman bundle. It showed `docker compose pull && docker compose up -d` for every Compose install, which pulls the same version again when the tags are pinned. (#553)

### Fixed
- A declared cable no longer "disagrees with the network" because of an old LLDP report from a device you removed. A device that leaves (removed from Settings > Devices, or no longer listed by LibreNMS, UniFi, or vCenter) takes its discovered link rows along. A powered-off device keeps its old link rows only to other devices that patchbay has, because the maps can't draw the rest. So a switch that is down for more than two hours no longer offers its unmonitored neighbors under Settings > Devices until it's back. Only a current report can override a declaration. An old report that patchbay keeps because a host is powered off gives way to the declaration instead, so the port shows one cable. A switch that reports the cable on the old port now still wins over the declaration, as before. (#549)
- A port no longer keeps its last rate when a poll reports none. A LibreNMS port with no `ifInOctets_rate` or `ifOutOctets_rate`, and a port on a UniFi device the controller reports as not live, now shows no current rate on the map, the port view, and MCP, instead of the rate from an earlier poll. A port LibreNMS or UniFi reports down shows no rate. A source that reports no rates (pfSense, OPNsense, vSphere) still leaves another source's rate alone. (#561)
- A port's current bit rate above its speed (plus 10%) is stored as unknown, not as the impossible figure, for LibreNMS and UniFi. A counter jump, such as after a cable moves, no longer shows a rate like 46 Gbps on a 1G port or draws the link at 100%; the 24-hour peak already ignored such samples. A port with no known speed keeps its rate. (#547)
- A config backup login that patchbay refuses to save, such as a device checked with no model, no longer replaces the page with raw JSON. The page says why, with the focus on the message, and holds the form again as you typed it. It never puts a password back: enter it again. The same holds for a refused removal or a refused **Forget key**, and for any other refusal of a Settings form that the browser posts. The Settings page's own script still gets JSON. (#554)
- Two devices that report the same serial no longer share one serial alias that points at whichever came last. A serial is an alias of a device only while exactly one device holds it; an alias left from an earlier poll is dropped when a second device reports the same serial. (#548)
- A serial alias goes away once no device reports the serial, such as after you remove the device, so the serial no longer resolves to the device it last named. The alias table now records who wrote each alias: a merge of two names for one device, an **Aliases** setting, or a serial. A serial alias never replaces or removes an alias of the other two kinds with the same text. The upgrade marks the existing aliases: a setting's as a setting's, one named for a serial that a device reports as a serial, and the rest as merges. A serial alias whose serial no device reported before the upgrade can't be told apart from a merge and stays. (#562)

## [0.45.0] — 2026-12-18

### Added
- The topology and routed maps have a **lock** button beside **fit**, on the live pages and in snapshots. Locked, the mouse wheel and trackpad scroll the page instead of zooming the map, drag no longer pans or moves a node, and pinch and double-click no longer zoom; **fit** still works. Snapshot maps open locked. Live pages open unlocked and remember your last choice for each map. (#538)
- **Settings > Settings file and history** has **Download settings.toml** and **Copy** for the export. The download is the same text as the preview, with the same redaction (no credential or webhook URL), served only to a signed-in session with `Content-Disposition: attachment` and `Cache-Control: no-store`. The preview shows about 20 lines and scrolls, so **Recent changes** no longer sits 1,500 px down the page. (#541)

### Changed
- **Settings** adds and edits one way everywhere. A pill button opens the framed editor: **Add a device**, **Add an SNMP credential**, **Add a login**, and **Add a source** (which now asks for the kind of source inside the editor, where it had a select and a button). A login's **Edit** is in its row and opens the same editor in place, where it was a disclosure under the table. Without a script, each pill and each **Edit** still works. The setup wizard keeps open the form that is the screen's task (the first credential, then the first switch, then a login while there is none) and shuts it once one is saved. (#542)
- A **Settings** section with one card (Data sources, SNMP credentials, Config backup logins, Patch panels) says its title and first paragraph once, in the page header, not again in the card. Help text and forms keep a 760 px measure, and cards and tables use the full width of the column. **Adopt devices** is its own card after Devices, and only while the monitoring engine has devices to adopt. **Sign out everywhere** is an outlined red button in its own card, and **Download a backup** is the first thing in the Backups card. (#542)
- **Data sources** has a **Last poll** column, for the sources you add and for the engines the stack runs: ok and how long ago, or failed with the start of the error (the whole error on hover, the source's own credential hidden, as on Ops), how old its data is, and a link to Ops, or "never polled". The overview card and the section's badge count the sources that poll well, out of those configured: fresh, and not failed in the last poll. (#542)
- A setting with one value shows the value in use, with a muted **default** tag while nothing is saved: the time between polls reads 300, and a daily backup reads 03:00. A checkbox says what it does (**Collect discard rates**, **Back up every day**), not "On". The longest help texts are two or three lines, with **More in the docs** for the rest. (#542)
- Buttons and actions are in sentence case across the app (**Poll all sources**, **Add a silence**, **Save**, **Retire cable**), where Ops and Alerts used lowercase. **Remove** is for what patchbay hands to an engine (a source, a device, a login) and **Delete** for patchbay's own records (an SNMP credential, a silence, a transport, an expected tunnel, a snapshot, a stored config revision). (#542)
- The badges in the Settings column count only what needs attention, in amber: cables that disagree with the network, devices not in the engine, sources that are stale, failed, or unreadable, logins or SNMP credentials without a secret, internet lines not on the map, a failed or switched-off backup, and the problems of a settings file patchbay can't use. A section with nothing to fix has no badge; the overview's cards still say how every section stands. (#541)
- Below 900 px, the Settings column is one **Sections** menu instead of 13 wrapping pills. It opens and closes without a script, and it is hidden on the overview, whose cards link to every section. (#541)

### Fixed
- **Settings** layout, from an audit at 1440, 1024, 768, and 600 px. The Devices and Data sources tables no longer run past the card or the page: names, addresses, URLs, and paths wrap in their cell, a chip never wraps (its long reason sits beside it), and the tables of entries share widths for name, note, and actions, so their columns line up. Every table cell has a label, so a stacked row on a narrow screen says what each value is, and **Recent changes** keeps When and Who on one line and caps Before and After. The disabled first and last reorder arrows are gone. (#539)
- **Settings** forms: the data source form puts each label over its field, so **Password** no longer overlaps the user name and the CA file no longer sits on the certificate select. The **Sign-in lifetime** select is as wide as its choices. The SNMP credential form shows only the fields of the chosen version and level. The config backup login forms sit in the framed editor box that the other forms use. The placeholders no longer look like existing items, and the Oxidized model has an example. (#539)
- **Settings** navigation: the hidden search button no longer scrolls the column sideways when a link takes focus. The title stays put between the overview and a section, the group in the breadcrumb links to its place on the overview, the page's purpose goes under the title on a narrow screen, and the overview has room above each group. The overview says "1 disagrees", and the quick search marks what matched. (#539)
- **Settings** words: with a LibreNMS source that replaces the stack's monitoring engine, Devices, Neighbors, and SNMP credentials say so, where they said that the stack doesn't run the engine or nothing at all. An empty data sources table says that the sources are still in the env file when they are. The cable conflict box points to the cables "below". **Revoke the token** asks for confirmation, and the password commands are in code blocks. (#539)

## [0.44.0] — 2026-12-16

### Upgrade notes
- A password in the env file now turns sign-in on. An install whose env file (or environment) sets `PATCHBAY_PASSWORD_HASH` or `PATCHBAY_PASSWORD` without `PATCHBAY_AUTH`, and that had no password of its own in the database, ran with sign-in off: the password did nothing. From this release, that password turns sign-in on, so after the upgrade patchbay asks for it. As whenever sign-in turns on, the data sources that the env file sets become editable on **Settings**, and the database takes them over (ADR-0005 rule 4). To keep the install open, set `PATCHBAY_AUTH=none` in the env file and restart patchbay. Only `PATCHBAY_AUTH=none` turns sign-in off. (#530)
- A sign-in now lasts 30 days, not 12 hours, on an install that doesn't set `PATCHBAY_SESSION_HOURS`. To choose another lifetime, from 12 hours to 1 year, go to **Settings**, under **Sign-in and MCP token**. A shorter one ends the older sign-ins at once. **Sign out everywhere**, on the same page, ends every sign-in, yours too. (#531)

### Changed
- A sign-in lasts 30 days by default, and **Settings > Sign-in and MCP token** has a **Sign-in lifetime** control: 12 hours, 1 day, 7 days, 30 days, 90 days, or 1 year. `PATCHBAY_SESSION_HOURS` still wins when set, and then locks the control; a value outside 1 hour to 365 days is held to the bound, with a warning in the log and on **Ops**. Each sign-in now carries its issue time, so a shorter lifetime ends the older sign-ins at once, and a shorter one chosen on **Settings** keeps them ended if a longer one is chosen later. **Sign out everywhere**, on the same page, ends every sign-in, in password and OIDC mode, the browser that pressed it included, which goes to the sign-in page. Neither action renews a sign-in, so a copied cookie can't extend itself. An accepted amendment to ADR-0005 moves the lifetime into the database. When the lifetime is longer than 30 days and the page reached patchbay without HTTPS, Settings warns that the cookie travels in plain text. (#531)
- Podman: the guide says that a crash of the `patchbay` container restarts the whole stack, unlike Compose, and that it recovers by itself. The Podman CI job kills `patchbay` and checks that every unit restarts and comes back healthy. (#514)
- The Podman guide, [docs/podman.md](docs/podman.md), is about half as long: each section leads with its commands, and the sections that restated the Docker guide, described how Quadlet works, or listed what the bundle lacks are gone.

### Fixed
- Security: a password in the env file (`PATCHBAY_PASSWORD_HASH` or `PATCHBAY_PASSWORD`) without `PATCHBAY_AUTH` now turns sign-in on with that password, on new and existing installs. Before, an install with no password in its database ran open in spite of it, and a new stack install with one started neither in setup mode nor with sign-in on. A new stack install with an env password skips setup mode, and its database still waits for a password of its own, so taking the variable out of the env file later leaves it in setup mode, not open. `PATCHBAY_AUTH=password` works as before, and `PATCHBAY_AUTH=none` still turns sign-in off. (#530)
- A new stack install, Compose or Podman, now always starts in setup mode. When the poller made the database while the web service waited for it, the web service could read the sign-in state between the creation of its table and the setup row: it then logged no setup code, so nobody could finish setup until a restart, and could briefly answer as if sign-in were off. And `patchbay show`, `snapshot`, or `pin-ips`, run before the first start, made a database with no setup mode, so the web service started with sign-in off. Now the setup rows go in with the table, in one transaction, every command that makes a missing database makes it in setup mode, and each service reads the sign-in state afresh once the database is ready. (#528)
- **Settings** search shows the help for **Deliver snapshot copies to the share** that fits how patchbay runs: under Podman, the units' drop-in and `systemctl --user restart patchbay`, not the Compose `.env`. (#513)
- Podman: **Remove** in the guide stops the Quadlet network and volume units before it deletes anything. They stay active after the containers stop, so a reinstall in the same login session failed at every start with `unable to find network with name or ID patchbay-default`. The guide's **Troubleshoot** has the error and its workaround, and the Podman CI job now removes the stack with the guide's steps, installs it again without a reboot, and checks that it comes up. (#523)
- In the stack, the first-start log names the port that the stack file publishes, 8113, in the setup line, and says to use your own port if you changed it, in place of the container's port 8080. Outside the stack, the line keeps the port that `patchbay web` listens on. (#524)

## [0.43.0] — 2026-12-16

### Changed
- ADR-0006 now says which stack revision freezes (the one the 1.0.0 stack file ships, with `stack.REVISION` raised in the 1.0.0 commit), lists all ten volumes and the kept `MYSQL_PASSWORD` key, and keeps the name `lnms_data`. AGENTS.md adds the revision step to the 1.0.0 release and says that 0.9x releases aren't pre-releases. (#505, #506)
- The guides cover the stack file's named volumes, which a new install uses: how to copy a file out, put one in with the right owner (the env file, the key file, a backup of your own), copy the config history out and back, and move `data`, `share`, or `configs` to a folder on the host without leaving the database behind, which starts patchbay in setup mode. docs/deployment.md has the Docker steps, and docs/podman.md has the Podman ones, plus the host-folder example, that patchbay alone has no Podman form, and what to use in place of the debug proxy. The setup wizard and the deployment guide said that the config backup engine doesn't check a device's SSH host key. It does: the first key is trusted, and a different one later is refused. The plan, its slide deck, and the README roadmap say what is built. (#509, #511, #512, #513)

### Fixed
- Spare-port suggestions leave out a switch's out-of-band management port (named `management`, `Management1`, `mgmt0`, or `OOB`), as they already do mirror, LAG, and stack ports. (#503)
- Port filters on the device page and **All ports**: the **Spares** column is hidden when no listed port has spares, the heading shows no "0 of 0" for a device that has only idle logical ports, and **show all** and **hide idle logical ports** are relative links again. In **All ports**' default up view, the count is against the ports that view lists and a chip shows only if it could take a port out: with no filter set, that view offers none, and **All** offers both. (#503)
- Readers that took a not-seen port's last status as current now treat it as unknown (#491): the patch panel shows it as **not seen**, the cable port picker in **Settings** marks it **not seen** instead of its old status and speed, the routed view no longer drops a VM adapter as off because of a stale down status, and a VM adapter's learned VLAN on the device page no longer depends on one. (#503)
- The **Configs** page's note on publishing Oxidized's REST port names `compose.override.yaml` instead of docker-compose. (#503)
- Each normalize looks up only the ends of known cables when it checks them for unseen ports, not every port of every device. (#503)
- **Ops > Version** shows the upgrade that fits how patchbay runs. Under Podman it shows the bundle steps of the [Podman guide](docs/podman.md#upgrade), with `VERSION` set to the new release, in place of `docker compose pull`, which the units' pinned `Image=` lines ignore. When the newest release starts a later major version, such as 2.0 for a 1.x install, **Ops** no longer shows an upgrade line: it names the last release of your major to install first (ADR-0006 allows the move from the last minor only). The release lookup and its handling of pre-releases don't change. (#510)
- **Settings > Backups**: under Podman, the help for **Deliver snapshot copies to the share** names the unit's drop-in and `systemctl --user restart patchbay`, not the Compose `.env` and `docker compose up -d`. (#513)
- On Podman, the monitoring engine can now ping devices, so adding a device works, both in the engine and from **Settings > Devices**. Before, LibreNMS refused every new device with "Could not connect to … using ICMP": it pings a device before it adds it, and its pollers ping each device, which needs the `NET_RAW` capability. Docker's default capabilities include `NET_RAW`, and Podman's don't. The `monitor` and `monitor-poller` services now ask for it (`cap_add: [NET_RAW]`, and `AddCapability=NET_RAW` in their units). That changes nothing on Docker, and the stack revision stays 2. The next Podman upgrade's units carry it. (#520)
- Going back on Podman no longer takes the engines back. The guide put the earlier release's whole bundle back, so an earlier monitoring engine started on a database that the newer engine had migrated, which patchbay's backup doesn't hold. Now, as on Docker, only patchbay changes: after the restore of the pre-upgrade backup with the newer image, a `sed` sets the `Image=` line of the `patchbay`, `patchbay-poller`, and `patchbay-init` units to the earlier release, a check shows each unit's image before the start, and the engines stay on the newer one, which the earlier release supports (ADR-0006, stack rule 5). The same commands work on Podman 4.9 and later, and the next upgrade replaces the units, which ends the go back. See [Go back](docs/podman.md#go-back). (#504)
- The Podman upgrade test now checks what the Compose upgrade test checks, before and after the upgrade and after going back: the engines' health, that their link files and token didn't change and the engine takes the token, and a poll that reads both engines and a simulated device. Both tests share the checks in `scripts/upgrade_checks.sh`. After going back, it also checks that patchbay runs the earlier release and the engines the newer one. (#507)
- The upgrade tests (`stack-upgrade`, and the upgrade in `podman-boot`) fail when they find no previous release with the asset that they upgrade from, instead of passing with a notice: every release from 0.36.0 has `compose.yaml` and `patchbay-quadlet.tar.gz`, so a lookup that finds none is broken. (#508)

## [0.42.0] — 2026-12-15

### Upgrade notes
- link-down now raises for a declared, LLDP, or UniFi cable, or a known one, whose port its device stopped reporting while the port's last status was up, such as a port of a dead stack member or a port that the device renamed. Before, such a cable stayed quiet for as long as it was declared or known. After the upgrade, a cable whose port is already gone can raise link-down at the first poll. If the port is gone for good, retire an LLDP, UniFi, or known cable from its alert, and for a declared cable, delete the declaration or change it to the port's new name. (#491)

### Added
- **Hide down** and **Hide not seen** toggles above the port tables on a device page and on **All ports**, so the ports in use stand out on a switch with many idle ones. Each is a link that sets a query parameter (`hide_down=1`, `hide_unseen=1`), so the filtered view works without JavaScript and its URL can be shared or bookmarked. They combine with each other and with the device page's **show all** and **All ports**' up and all. A filtered table's heading says how many ports it lists, for example "Ports — 12 of 48". With no parameter, both pages list what they did before; port counts elsewhere, alerts, and MCP don't change. (#500)

### Removed
- The tooling that moved an install from the earlier compose files to the stack file: `patchbay stack check`, the guide [Move an existing install](https://github.com/dsmorgan/patchbay/blob/v0.41.0/docs/migration.md), `scripts/rehearse_migration.sh` and the `stack-migration` CI job, and `docker-compose.stack.yml` and `docker-compose.example.yml` with the deployment guide's steps for them. The one known install from before the stack file has moved. The deployment guide keeps what the stack file still needs from those steps: a hand-written Oxidized `config` and `router.db` ([Write Oxidized's files by hand](docs/deployment.md#write-oxidizeds-files-by-hand)), [Verify](docs/deployment.md#verify), and the sections on snapshot delivery and notifications, which lose their step numbers (`#verify-snapshot-delivery`, `#notifications`). An install that still runs an earlier compose file keeps working, and v0.41.0's guide still describes the move. The stack's `init` still adopts `MYSQL_PASSWORD` from `.env` when the `engine-secrets` volume has no password, because that's how a monitoring database keeps its password after the volume is made again; the stack files don't change. (#441)

### Fixed
- A port that its device stopped reporting no longer keeps its cable's link-down alert quiet. A port that last read up counts as down once no source has reported it for 2 hours and two polls more, so a switch that answers with other port names for a while doesn't raise the alert, nor does one poll that lists only part of its ports. A device whose ports patchbay doesn't see as a whole raises nothing: a failed poll, a poll that lists no ports, a device that LibreNMS reports down or disabled or isn't polling, a LibreNMS whose last poll is over an hour old, a device none of whose ports any source reports, a port that another source (vCenter, a firewall, or UniFi) reported on a device that no such source lists any more, or such a port while a source other than LibreNMS is stale. A port whose interface index a current port of the same device carries was renamed, and isn't lost. The alert says which port is **not seen**, the engine still holds it while either end's device is down, and a silence on the port or device covers it. A port whose last status was down stays down as before, and the alert now says it is **not seen, last down**. The spare-port suggestions take such a lost port's cable as down too. A stale port no longer refreshes when the cable was last up, nor lifts its retirement. (#491)
- The snapshot's port tables show a port that no source has reported for 2 hours as **not seen**, as the device page does, and keep it out of a run of idle ports. On **Topology**, the routed view, both in the snapshot too, and in MCP `links`, such a port has no utilization, no status, and no down mark; a wired host on it shows as unknown instead of up, and an unmanaged switch that it alone feeds shows as unknown. (#491)
- Buttons and fields look the same on every page. The form that adds or edits a config backup login (**Settings > Config backup logins**, and the setup wizard) and the password form on **Settings > Sign-in and MCP token** use the Settings inputs, and their buttons are the Settings buttons, not grey browser buttons. So do **Rotate** on **Ops**, the MCP token's buttons, the token page, and the file buttons on the setup page. The buttons on **Ops**, **Snapshots**, **Alerts**, and the sign-in and setup pages are now one shared button instead of copies of it, and the forms on **Alerts** use the Settings labels and fields, so a few change size or color slightly. On a narrow screen, the tables of SNMP credentials, config backup logins and their devices, SSH host keys, managed engines, neighbors, the wizard's devices, and the settings file's differences and recent changes keep their columns apart, and the filter chips on **Alerts** wrap instead of running off the page. A long command on **Ops** scrolls in its box instead of running out of it. (#492)
- On a narrow screen, the tables on **Alerts**, **Ops**, **Snapshots**, **Configs**, and **Drift** stack each row into a small card with labeled values, as the Settings tables do, instead of running off the page or squeezing words apart. The port tables on a device page and **All ports** scroll sideways inside their own box, with a shadow at the edge that says there is more. **Topology**'s legend wraps instead of widening the page, the **Alerts** tabs scroll sideways, and the header's refresh button wraps below the name. Wide screens look the same. (#495)

## [0.41.0] — 2026-12-15

### Upgrade notes
- After a day of LibreNMS polls that leave them out, 288 polls at the least, patchbay removes the ports that LibreNMS no longer lists, such as a second set of a switch's ports under other names, which earlier releases kept with their last status. A port that another source reports stays, and so does a port at either end of a declared or known cable. Settings, cables, VLANs, roles, and traffic history for a port are kept by its name, so a port that comes back has them again. (#485)

### Added
- The device page and MCP `device` show when a device last booted: **up since** on the device page, and `booted_at` and `uptime_s` in `device`, only while the device is up and not stale. LibreNMS gives a device's `uptime` in the device listing that patchbay already reads, and vCenter a host's `runtime.bootTime` with the host's state: no new request. When a device's uptime falls to a boot time after the source's previous reading, or a host's boot time moves forward, patchbay records one `rebooted` event in the alert history, which `alerts(history=true)` lists. It is an event, not an alert: it opens nothing, notifies no one, and is not on the Active tab. The first sight of a device, a poll without an uptime, a down device, an uptime that dips for a poll, and the 497-day wrap of a 32-bit uptime counter record none. LibreNMS's `last_polled` dates the uptime only when it is at most 30 minutes before patchbay's poll, so a clock that runs behind doesn't shift boot times. A device that two sources report gets one event. (#468)
- Each port that LibreNMS reports a last change for has it, as **· 3 h ago** beside its oper status wherever ports are listed, with the time as its tooltip, and as `last_change` in MCP `device`. It converts LibreNMS's `ifLastChange` with the device's uptime, and a poll without an uptime leaves the stored time. (#468)
- MCP `device` with `port` has `counters`: the port's error and discard rates now, and estimated totals over the last 24 hours and 7 days from the samples that patchbay keeps (each sample's rate times the time since the one before it, up to 30 minutes). A counter that the source doesn't report is null, not 0. (#468)

### Fixed
- **Settings > Data sources**: the engines table no longer breaks words in the middle ("LibreNM / S", "http://monitor:80 / 00"). The Engine column stays on one line, and an address wraps only at its punctuation (such as after `-`) unless it can't fit. The sources table below it, the Devices table, the SNMP credentials table, and the Config backup logins tables follow the same rule: a device name or address stays whole, and the In the engine and Note columns take the slack. (#484)
- With sign-in off and `PATCHBAY_OPEN_SOURCE_EDITING` off, **Ops** no longer shows a **Switch to managed** button that fails with "Data sources are read-only while sign-in is off." The item stays open, says to turn on sign-in or to set `PATCHBAY_OPEN_SOURCE_EDITING=on` for the change and turn it off afterward, and keeps **Keep the source**, which closes the item for good. The route refuses as before. The guide to the stack file says the same, and that adopting the engine's devices needs sign-in. (#479)
- **Ops > Stack health** reads the `last_polled` that LibreNMS 26.11 gives (ISO 8601 in UTC), so it no longer says that no device has been polled and that the last work isn't known while the engine polls. It still reads the older `YYYY-MM-DD HH:MM:SS` form. (#478)
- A hand-written `config` or `router.db` in the config backup engine's folder that the engine's group can't read, such as one of mode 0700, no longer makes the poll say to download the stack file again. The config backup engine gives its group read on both files at each start, as their owner: only a regular file that the engine's user owns in the engine's group, never through a link, adding group read and nothing else, with one log line for each file that it changes or can't. Until then, the warning names the file and its mode, and says to restart the engine or run `chmod g+r` on the file; for a file of another owner, it names the `chown` too. The stack file's advice stays for a missing folder and for patchbay outside the engine's group. (#480)
- The review pages that **Settings** opens now look like **Settings**: **Adopt devices from the monitoring engine**, the switch to patchbay's files under **Config backup logins**, the new secret for an SNMP credential, and the removal of a device. They showed browser-default boxes, white inputs, and grey buttons on the dark theme. Each credential to adopt is a card with the same inputs as **Add an SNMP credential**, the devices left out are in a note, and the buttons are the Settings buttons. The list of devices to adopt keeps its columns apart on a narrow screen. (#486)
- patchbay removes a port that LibreNMS stopped listing, such as one of a switch's ports that LibreNMS listed under another name for a few polls, once LibreNMS's polls of the device have left it out for a day and 288 polls in a row. Before, patchbay kept every port that LibreNMS ever listed, so a switch whose port names changed showed each port twice, and the old ones kept their last status, speed, and rates. Only time that polls saw counts: a gap of over an hour between two polls (or of two poll intervals, if that is longer), a failed poll, a poll that lists no ports for the device, a device that LibreNMS reports down or disabled or hasn't polled for over an hour, and a clock that jumps forward or back each start the day over, so the first poll after an outage removes nothing. A poll that lists the port again ends it. patchbay never removes a port that another source (vCenter, a firewall, or UniFi) has reported, or a port at either end of a cable that link-down watches (a declared, LLDP, or UniFi cable, or a known one that you haven't retired), so a cable to a dead stack member's port still alerts. Until a port is removed, the device page shows **not seen** instead of its status, and MCP `device` gives it `stale` and no current rates, once no source has reported it for 2 hours; **All ports** marks it too, and doesn't count it as up. (#485)

## [0.40.0] — 2026-12-14

### Added
- patchbay remembers the SSH host key fingerprints that the config backup engine recorded, for each device and address, in its database. When the engine records another key without a forget request, as after it lost its `hostkeys/` folder and trusted the next key again, **Settings** and the poll's log say so, with both fingerprints, until you forget the key. (#460)
- **Forget key** on a device whose warning shows a fingerprint (the key that Oxidized refused, a key that changed without a forget request, or a key that the engine declined) confirms that fingerprint: the forget request names it, and the engine records only a key with that fingerprint, asking the device for the key type that it forgot first, then for each other type. A device that presents another key gets no login, and **Settings** names the key that it presented. Without a warning, **Forget key** trusts the next key, as before. The config backup engine of 0.39.0 ignores the fingerprint and trusts the next key; patchbay then warns if that isn't the confirmed one. (#460)

### Changed
- The stack test backs up a device that offers only legacy SSH algorithms (`diffie-hellman-group1-sha1`, `aes256-cbc`, and an `ssh-rsa` host key) through the managed config backup engine, with no SSH settings. The configuration guide says that the engine reaches such devices as it is, and warns that Oxidized's `linuxgeneric` model runs `su -` with a login's enable password, which times out on a Linux host whose root account is locked. (#448)
- **Ops** says when the stack file mounts the `link` volume but not `link-config-backup`, which is why patchbay doesn't poll the config backup engine, next to the stack file revision note. The monitoring engine's setup script now stops before the rename when writing the temporary link file fails. (#411)
- **Settings > Config backup logins** has **Review the switch to patchbay's files** for a config backup engine with a hand-written `config` or `router.db`, once a device on **Settings** has a login. The review lists the devices that patchbay's list would have and changes nothing. After you select **Switch**, patchbay keeps a copy of each hand-written file beside it, `<name>.hand-written-<time>`, mode 0440 in the engine's group, and then writes its own. It copies the files without reading what they say, and never deletes a copy. A write that fails is retried at each poll for a week, and still keeps the copies first. The switch takes a signed-in session from this site, and a review that went stale changes nothing. (#470)

### Removed
- **Settings** no longer adopts devices from a hand-written `router.db`, and nothing in patchbay reads a `router.db` or Oxidized `config` that it didn't write. That review parsed enough of Oxidized's YAML and CSV formats to read the device list without its passwords, and each review round found another way the two readers could differ. A config backup engine with files that you wrote keeps working as it is. To move it to patchbay's files, add the devices and their logins on **Settings**, then use the switch under **Config backup logins**. Adoption from the monitoring engine is unchanged. **Configs** no longer reads a hand-written `router.db` beside patchbay's config either: it says that the list isn't patchbay's. (#470)

### Fixed
- The LibreNMS pin check looks a name up again, once, when its first lookup gets no answer, and counts "no DNS answer" only when both fail. One lost DNS packet made the system resolver wait about 5 seconds, past the 3-second limit, and raised the `librenms-pin` alert for a poll. A name that never resolves still has no answer in the same poll, and the lookups take 6 seconds at most. (#467)
- patchbay manages an engine only when the stack file's `link` (or `link-config-backup`) volume is mounted. The image has a folder of each name of its own, and the check counted that folder, so "no volume, nothing managed" held only while the folder stayed empty. (#465)
- The config backup engine's model check follows Oxidized's loader when a file in the engine's `model/` folder that overrides one of Oxidized's models loads without that model: it loads Oxidized's own model in the same process, after the file, and counts the model only if that defines it. Before, such a file could leave Oxidized with no model for its devices, and Oxidized then logs each such device's entry, logins included. At each start, the engine reads each name in `hostkeys/` as `./name`, since GNU `stat` reads stdin for a name that is `-` (the engine logged an owner repair at every start), and reads 1,000 names at most. (#461)

## [0.39.0] — 2026-12-14

### Upgrade notes
- **Settings** can change the secret of an SNMP credential that devices use. The stack file moves to revision 2: `monitor` now mounts the `requests` volume read-write, so that it removes the request, which holds the new secret, as soon as it has read it. Pull the new monitoring engine image with patchbay's, then refresh the stack file (or the Podman bundle) with the commands that **Ops** shows under **Your stack file is behind**. Until you do, patchbay removes the request itself when it records how the change ended. Give the devices the new secret before you change it on **Settings**. (#415)
- When patchbay writes the config backup engine's config, the engine now checks each device's SSH host key: it records the key the first time the device answers, and refuses a device that presents another one before it sends the login. A device without a recorded key gets no login and no backup until the engine has its key. Pull the new config backup image with patchbay's: the engine starts Oxidized once patchbay's next poll has written the new config. Compare the fingerprints on **Settings** with your devices' own. To forget a key from **Settings**, download the stack file of this release again and run `docker compose up -d`: it adds the volume `requests-config-backup`, which patchbay writes and only the config backup engine reads, read-only. A device whose model Oxidized hasn't got, or whose `model/<name>.rb` in the engine's folder Oxidized's loader doesn't take, now stays out of Oxidized's list, and **Settings** marks its model: for such a model, earlier releases let Oxidized write the device's whole entry, with its user name, password, and enable password, to its log at each start. If the config backup engine's log has a line with `ModelNotFound`, change that login's password and enable password. (#425)

### Added
- A new install from the stack file goes on from the password screen to a setup wizard: its first switch (an SNMP credential, the switch, and an optional read-only config backup login), the switch's LLDP and CDP neighbors that nothing monitors yet, and a last screen with the platform sources and **Test connection**, the commands that copy the key file off the host for Docker and for Podman, with a confirmation that you saved it (no download, so the key never crosses the network), and the switch for scheduled backups, with where they go. Every screen is a part of **Settings** and saves through its routes, which go back to the wizard only when their `next` names one of its screens. You can skip any screen, and **Settings** links back to the wizard until you finish. Every screen takes a signed-in session. With engines that you run yourself, the wizard skips the device screens. Only a database that the stack file's first start creates is offered the wizard, so an upgraded install never sees it, and a restore, from the setup page or with `patchbay restore FILE`, ends it. Its state is one row in `app_state`, which holds no credential and stays out of exports. The quick start in the deployment guide now takes 7 actions: 4 commands and 3 screens. (#358)
- **Settings > SNMP credentials** has **Change secret**. For a credential that devices use, patchbay writes a request to the `requests` volume with the credential's name, the devices that use it, and the new secret: whole, mode 0600, renamed into place, and the one request file that holds a secret. The monitoring engine's script opens it once, as root, without following a link, reads it only when it is a regular file that patchbay's user owns with mode 0600, checks every field, and hands the checked bytes on stdin to a PHP script that runs as the engine's own user and uses LibreNMS's own models: it checks each device that the engine has over SNMP with the new secret, and only when every one answers does it change the secret, for all of them in one transaction. Each device keeps its id, and with it its graphs, ports, event log, and alert history. A device that shares its secret row with a device outside the request, or with the engine's default credentials, gets a row of its own, so nothing else changes. The engine says how it went in a state file in the `link` volume (in progress, done, or failed, with a reason that names devices and never a secret), and then removes the request. The page waits up to 100 seconds for that answer, and patchbay saves the new secret only once the engine says done for the change that patchbay waits for; otherwise the next poll records it. A failed check leaves the old secret in the engine and in patchbay, and **Settings** shows the engine's reason. Only a fresh request applies: the engine ends a request more than 15 minutes old as failed without changing anything, a request whose change already ended is only removed, and a state file from another change never saves a secret. One change runs at a time; meanwhile **Settings** adds no device with that credential and doesn't remove it, and the poll's restore step leaves its devices alone. A credential that no device uses saves the new secret at once. The history records that a change was asked for and how it ended, never a value. `patchbay settings import` still doesn't change the secret of a credential in use, and its message now points to **Settings**. The whole-stack test changes the simulated device's community, checks that a refused community changes nothing, and that afterward the engine polls the device with the new community, the device refuses the old one, and the device keeps its id and graphs. (#415)
- The managed config backup engine records each device's SSH host key and checks it. For each device in patchbay's list without a recorded key, the engine runs a key exchange with Oxidized's own SSH library and its algorithms, legacy ones included (`diffie-hellman-group1-sha1`, `aes256-cbc`, an `ssh-rsa` host key), which sends no login, and records the key in its own volume. The config that patchbay writes turns on Oxidized's `secure: true` and has it read the engine's copy of the list, which holds only the devices with a recorded key, so a device without one gets no login; the engine asks it again every minute. Oxidized refuses a key that changed before it sends the login, and the engine's run hook records the error. **Settings**, under **Config backup logins**, shows each device's recorded fingerprint and why a device has none or was refused, and the poll's log says the same. A signed-in session can **Forget key** after a device was replaced: patchbay writes a request, with no secret, into the config backup engine's own `requests-config-backup` volume, the engine removes the key and records the next one, and the history records it. A device whose model Oxidized hasn't got stays out of Oxidized's list, unasked for its key, because Oxidized logs the whole node, logins included, for such a model: the image lists Oxidized's models with Oxidized's own loader when it is built, with its aliases (`cisco`, `juniper`, `yunshan`) and any `model/<name>.rb` in the engine's folder, and **Settings** and the poll's log name each device left out, and mark its model. patchbay itself sends nothing to a device. (#425)
- A config backup login can have an optional enable password, for devices whose config takes privileged mode. It follows ADR-0005 like the login's password: encrypted with the key file, never shown again, left out of exports, recorded in the history without the secret, and sent only to the devices that it was saved for. `patchbay settings import` reads it from the variable that the login's `enable_env` names, under the rule of `password_env`. patchbay writes it into the engine's device list, where Oxidized reads it as the node's `enable` variable (IronWare, IOS, and every other model with privileged mode), and only beside its own config, whose web listener is off, so no API serves it; the docs say who can read the list. (#426)
- The setup wizard's neighbors screen has **Poll now**, which runs the poll that **Ops** runs and comes back to the screen, saying that the list fills in once the engine has read the switch and a poll has seen it. Every wizard screen has **Stop offering setup**, which ends the offer without finishing: **Settings** drops the "Continue setup" box and keeps a link to the wizard, whose screens stay open, and **Finish** still ends it. Nothing restarts the offer after you stop it. Both take a signed-in session and the same-site check, and neither writes to an engine. (#457)

### Changed
- **Settings** is no longer one long page. Each section has its own page and address, such as `/settings/sources` or `/settings/backups`, with a second column that groups the sections (Data, Your network, Behavior, Access), shows each one's state in a few words, and has **Find a setting**, which searches every setting's name and description and opens its section with the setting outlined. Without a script, the search is a plain results page. `/settings` is an overview with a card for each section and its state, such as how many sources are fresh, how many neighbors are suggested, or whether the last backup failed, all from what the page already reads: no new poll or engine call. Links from other pages, the setup wizard, and the shortcuts go to the right section, and an old bookmark such as `/settings#backups` still lands there. The forms, the routes they post to, what they save, and their sign-in and same-site checks don't change, and the setup wizard keeps sharing the same partials. At narrow widths, the second column moves above the page. (#447)

### Fixed
- Adoption's review of a hand-written `router.db` ends a line at `\n` alone, as Oxidized does, never at the other breaks that Python's `str.splitlines()` knows (`\x0b`, `\x0c`, `\x1c`–`\x1e`, `\x85`, U+2028, U+2029): before, a password cell with one of them could show a piece of the password as a device's name. The review reads a hand-written config the way libyaml reads it for Oxidized: it ends lines at `\r\n`, `\r`, `\n`, `\x85`, U+2028, and U+2029, follows a quoted, flow, or block value over its next lines, reads only the first document, and refuses a config that it can't read as libyaml does, such as one with a setting on more than one line, with a control character, in a nested flow map or an alias, or set twice. Before, a piece of a password could show as a user name, or a misread column map could show a password as a device's name. Config redaction likewise ends a line only at `\n`, `\r\n`, or `\r`, so a secret with such a character in it is redacted whole. Adoption also refuses a delimiter that Ruby splits at runs of whitespace (a space, `~`, null, or no value), any other whitespace but a tab, and a regexp with a flag; a setting that it reads with no value, instead of reading it as the default; a column with a leading zero, which YAML reads as octal; a key that Psych reads as another (an escape in a quoted key, a Ruby symbol such as `:name`); a tag, an anchor, an alias, a quote inside a plain value, an explicit key, or a key with no blank after its colon in a flow map; a flow collection over more than one line anywhere; and a byte order mark. Before, a config with `delimiter: ' '`, or a column map such as `{name: 0, password: 2, username:2}`, could show a password as a user name. The config backup engine's shell checks now run their 10-second limit as the engine's user, so the limit can end a read blocked on a FIFO even though the container has no KILL capability, and its host key service's pass ends with the service instead of running on. The engine counts a model only as one of Oxidized's model classes (`model/set.rb` found Ruby's `Set`, and Oxidized failed on each run), and a file in its folder that replaces one of Oxidized's models must be a plain file that loads, or that model and its aliases don't count (before, a `model/ios.rb` with a syntax error stopped Oxidized). At each start, the engine gives `hostkeys/` and the files in it back to its user, as Oxidized's own start does for the folder, without following a link: after a restore with other owners, the engine never started. While the host key service can't run, the engine's log says why, not that it waits for devices. patchbay reads at most 10,000 lines of the engine's `known_hosts` and 16 keys for one address, and says so past that: a crafted file under the size limit took minutes on each poll and each load of **Settings**. (#425)
- Hardening of earlier work. A backup that **Restore from a backup** or `patchbay restore` opens is read with `trusted_schema` off, so a crafted file's triggers and views can't call functions with side effects; a backup that uses them is refused. `patchbay access set-password` takes the migration lock, so a setup restore at the same moment can't overwrite the password; it stops with a message after 15 seconds. The MCP `config_diff` tool says when the config backup engine's history was read only in part (`history_cut`, `history_note`): a revision older than the cut may exist, and the oldest listed revision is withheld as `cut`, not shown as a first capture. The adoption and logins forms refuse a body over 1 MB before reading it, by its Content-Length and while streaming a chunked body. **Settings** offers adoption from a hand-written `router.db` only when it has a line that isn't empty or a comment. (#449)
- A second web app lifespan that overlapped the first one (two test clients) could stop forever on exit: the `/mcp` endpoint sent a request to the newest session manager, whatever event loop the request ran on, and a manager's task group belongs to its own loop. Each request now goes to the manager of its loop. Test-only in practice: the web process runs one lifespan. (#450)
- On a new install under Podman 5, the link folders could start out owned by the wrong user or group, so patchbay couldn't open the link file until a restart. Podman gives a new volume the owner of the first mount point it copies, and any of the containers that mount a link volume can be first. Now the patchbay, monitoring engine, and config backup images each create their link mount points as root's, group 10001, mode 0750, which is how the engines leave them, so the first mount gets the right owner in any start order. Each engine also sets the folder again whenever it checks or writes its link file, and logs when it had to. When the monitoring engine's setup can't finish, its by-hand fallback shows the `podman exec` command on a Podman host. The Podman and Docker stack tests check the owner and mode after the first start, with no restart. (#438)
- While the engine's database refuses the password in engine-secrets (#404), a token rotation asked for on **Ops** now ends as failed at once, with "The engine can't reach its database: run the reset on Ops, then ask again", instead of a reason about the token. A rotation that already waits for patchbay's acknowledgment stays as it is. The dispatcher's container no longer waits up to 180 seconds at its start for a database password change while the engine says that its database refuses: the change waits for the reset on Ops, and the container stops waiting if the engine says so while it waits. The whole-stack test now also removes the `engine-secrets` volume, with the database's password in `.env` (init adopts it, nothing refuses) and without (the engine refuses, a token rotation fails with the reset, and the reset from **Ops** brings the engine back), and runs the reset beside a running `monitor-db` to check that it says to stop `monitor-db` first and changes nothing. (#424)

## [0.38.0] — 2026-12-13

### Upgrade notes
- When patchbay writes the config backup engine's config, that config now turns Oxidized's web listener off, and patchbay reads the device list, the versions, and the config text from the engine's files instead. The debug proxy opens only the monitoring engine. Pull the new config backup image with patchbay's: it records each device's last run for patchbay. An engine with a config that you wrote keeps its listener, and patchbay keeps reading its web API. (#357)
- A saved Oxidized source that points at the stack's config backup engine by one of its names, such as `http://oxidized:8888`, no longer takes the managed engine's place: patchbay reads that engine as a managed engine, and **Ops** says so. To tidy up, remove the source on **Settings**. (#357)
- Where your monitoring engine, or the config backup engine's hand-written `router.db`, has devices that patchbay's device list doesn't, **Ops** offers to adopt them, on **Settings** under **Devices**. Nothing changes until you confirm, and dismissing the offer is final: the install keeps working as it does. (#359)

### Added
- **Settings > Devices** lists **Neighbors not monitored yet**: devices that your switches hear over LLDP or CDP (or that UniFi reports) and that match no device patchbay knows, with where each was heard and its platform. A neighbor counts as known by its name (case ignored, with or without its domain), by any address patchbay holds for a device (its ports, the engine's list, the Settings list, and what ARP, DHCP, and IPAM tie to its name or MACs), or by a MAC of one of its ports, which matches a neighbor that LLDP names by its chassis MAC. The list comes only from what polls already stored: patchbay scans nothing and sends nothing to a neighbor. For the managed monitoring engine, a signed-in session adds a neighbor with the existing add route (name, address, and a saved SNMP credential) or dismisses it; a dismissal is kept in the database, so a restart and a backup keep it, and can be undone. Without the managed engine, the list is read-only. The database gains the `neighbor_dismissals` table (additive). (#355)
- The setup page of a new install has **Restore from a backup**: enter the setup code, choose a backup and its key file, and the install takes the backup's data, settings, password, and MCP token, as `patchbay restore --with-backup-signin` does. Before it replaces anything, patchbay checks that the backup is a patchbay database that this release can open (integrity check, tables, and the release that last migrated it, per ADR-0006) and that the key file opens the credentials in it. It migrates the backup first, holds the poll lease and the migration lock while it copies the backup into the database, puts the key file in place, and then writes the config backup engine's device list; the next poll adds the devices on **Settings** to the monitoring engine. Both only for the engines that the stack runs. The upload goes to a private file in the data directory and is removed afterward; the key file goes only to the install's key file, and neither is logged. Uploads are limited to 4 GiB, a wrong code has the same brake as setup, a backup with no password leaves the install in setup mode, and the page warns when TLS is off, because the key file then crosses the network as plain text, and says what a backup doesn't hold: the engines' graphs and history, and the config history in the config backup engine's repository. [Restore on a new host from the setup page](docs/deployment.md#restore-on-a-new-host-from-the-setup-page) gives `patchbay restore` as the command-line alternative. (#360)
- **Settings** offers to adopt the devices that an engine has and patchbay's list doesn't, under **Devices**: from the monitoring engine that the stack runs, from a LibreNMS that you run yourself, and from a hand-written `router.db`. A review, which changes nothing, shows what adoption adds; its form, once you confirm, saves. A device that patchbay has, by name (case ignored, with or without the domain) or by address, is never added again. From a monitoring engine, the review reads the engine's device list once through its API for the SNMP credentials, gives the devices that share one a single named credential (or one that patchbay has, by its name), and asks for a secret once for each credential where the engine doesn't return it; nothing is written to the engine, and a LibreNMS that you run yourself is only read. From `router.db`, only the review reads the file: the list's format (one character to split on) and the user names from the config beside it, never a password, and a line that it can't take is named by its number. The review asks for each login's password once, leaves out a device that the monitoring engine has too until you adopt it from there, and asks you to agree that the lines it leaves out stop being backed up. After you confirm, patchbay writes the engine's `router.db` and `config` and keeps a copy of each of your files beside them as `<name>.hand-written-<time>`, never deleting them; a write that fails then is retried at each poll. Credentials follow ADR-0005 and ADR-0007, as on the rest of **Settings**. A device on the list without an SNMP credential, as adoption from `router.db` adds, shows as not monitored, rather than as one that the next poll adds. (#359)

### Changed
- For the config backup engine that the stack runs, patchbay reads config history from the engine's files when it writes the engine's config, and the config that it writes turns Oxidized's web listener off: that API has no authentication, so anything that reached its port could read every config, and a host on the same network segment could reach it on a Docker engine before 28. patchbay reads the device list from the engine's `router.db` (only each device's name, address, and model), each device's last run from `status/`, where a hook in the config backup image records it after each run, and the versions and the config text from Oxidized's git repository in the `configs` volume. **Configs**, the VLAN parsing, the snapshot, the engine's row on **Ops**, and the MCP config tools read both sides through one interface and show the same data with the same redaction; tests feed one history to both and compare what each surface shows. patchbay reads the repository with dulwich, a git library in Python: no `git` program runs, so nothing reads an index or takes a lock, and patchbay never writes to the repository, which a test checks on a repository that nobody may write. patchbay checks the size of each config in its object's header before it inflates it, and stops one byte past that size, with the web API's limits (10 MB for a page or an MCP answer, 50 MB for the poll). Commits and trees are read the same way (1 MB for a commit, 4 MB for a tree), and one walk of the history follows Oxidized's line of commits and reads at most 50,000 commits, 200,000 objects, and 2 GB, and stops at a merge: **Configs**, each device's page, and the MCP `config_changes` tool's `truncated` say when it stops short. Config text stays in memory. An engine with a hand-written config keeps its listener, and an Oxidized that you run yourself is read through its web API as before. The config backup image makes its repository readable by its group (30000), which patchbay is in, at each start. (#357)
- The debug proxy forwards only the monitoring engine (`127.0.0.1:8000`): the stack file no longer publishes `127.0.0.1:8888` for it. (#357)
- A saved Oxidized source that points at the stack's config backup engine by one of its names becomes the managed engine while the engine's link file is good: the source stays on **Settings**, unused, and an upgrade note on **Ops** says so. **Ops** no longer offers to switch such a source. A LibreNMS source still takes the managed engine's place until you switch it. (#357)

### Documentation
- The Podman guide says how to open the published port in the host's firewall (firewalld, on by default on Fedora and RHEL, and `ufw`) when the setup page opens on the host but not from another machine. (#346)

## [0.37.0] — 2026-12-13

### Upgrade notes
- On an install from the stack file, patchbay can write the config backup engine's `router.db` and `config` from the logins on **Settings**, and never writes over files that you wrote yourself. To move to the list that patchbay writes, add the logins, and then move your `router.db` and `config` out of the engine's `configs` volume. Pull the new config backup image too: it picks up each change to the list without a restart. (#356)

### Added
- A guide to run the stack with Podman, [docs/podman.md](docs/podman.md): install rootless (with `loginctl enable-linger` first), upgrade (remove the old `patchbay*` units, extract the new bundle, reload, restart), go back (restore the pre-upgrade backup with the newer image, then put the earlier bundle back), a rootful install, and the minimum of Podman 4.9 with netavark (older hosts use the Docker path). It covers overrides both ways (a full copy of a unit in the directory Quadlet reads first on 4.9, a drop-in on 5.0 and later), that every unit reads the whole `.env`, that `MYSQL_PASSWORD` goes in `init.env`, never `.env`, that `UserNS=auto` must never be set, and why the units don't use `AutoUpdate=registry`. The `podman-boot` job runs the guide's commands, including a restore, a refresh of the units, and, when a previous release has a bundle, going back. (#348)
- **Ops** says when the Podman units are behind the stack revision that the running release ships, as it does for the stack file, and, when `container=podman` is set inside the container (Podman sets it), shows the Podman refresh steps (download the running release's bundle, remove the old units, extract, `daemon-reload`, restart) instead of the Docker commands. (#348)
- **Ops** has a **Stack health** panel on an install from the stack file: a row for each engine that the stack runs, with its version, when it last did its work, and its last error. The monitoring engine's row covers its database and its poller (the newest device poll) as the engine's API reports them, and says that the API doesn't report the cache; the config backup engine's row shows its nodes and their last good backup. The panel takes everything from the engines' APIs and the shared volumes (no Docker socket, no join to the engines' network), loads after the page so a slow engine doesn't hold it up, and, for an engine that isn't healthy, shows the next level of troubleshooting with its command (`docker compose ps` and `docker compose logs monitor monitor-poller`, or the Podman units' `journalctl`). A signed-in session can download a support bundle (`/ops/support-bundle`): versions, the stack revision, the health rows, recent poll errors, and the settings as the export on Settings shows them, as one JSON file with no credential, token, or config text. An install without the stack file's engines shows no panel, and **Ops** offers the bundle as a plain link to a signed-in session. (#352)
- The `stack-test` workflow has a `stack-upgrade` job (#338): it starts the previous release's `compose.yaml` (the newest release that has that asset, found at run time, so it moves with each release) with no env file, sets it up, adds a simulated device, and gets a good poll, then switches to this commit's `compose.yaml` and images with `docker compose up -d` on Compose 2.20.1 and checks the pre-upgrade backup, the sign-in with the same password, both engines' link files and the monitoring token, the device and its ports in the model, a poll with no source error, and that the config backup engine stays up (`scripts/stack_upgrade_ci.sh`). The `stack-test` check needs it, and the release steps in AGENTS.md name the check.
- **Ops** shows the commands that bring the monitoring engine back when its database refuses the password in `engine-secrets`: after a password rotation, that happens when you restore an older `dbdata` without the `engine-secrets` from the same time, or remove `engine-secrets`. At its start, `monitor` notices the refusal, logs it, skips its setup, and says so in the `link` volume. The commands stop the engine and its database, set the database's password to the one in `engine-secrets` through a private copy of the database server with no network, and start the stack again. The password stays in its file, inside the container: it reaches no command line or log, and the one statement holds only its stored hash. A reset that fails leaves the engine and its database stopped, and says why. The stack keeps no earlier password to fall back on. A rotation that waits meanwhile no longer waits two minutes at each start, and applies after the reset. (#404)
- **Settings** has **Config backup logins**: named, reusable logins (a user name and a password) that the config backup engine signs in to devices with, and the devices that use each one, with their Oxidized model. A password follows ADR-0005: encrypted with the key file, never shown again, left out of exports, and recorded in the history only as saved or removed. It goes only to the devices, at the addresses, that it was saved for, so a new device for the login, a new name, or a device's new address needs it again; until then that device stays out of the engine's list, and **Settings** and the poll say why. Changes take a signed-in session, and `PATCHBAY_OPEN_SOURCE_EDITING` doesn't open them. For the config backup engine that the stack runs, and only for files that patchbay wrote itself (marked on their first line), patchbay writes the engine's `router.db`, with each device's address so backups don't depend on DNS, and its `config`, which names no secret, into the engine's folder: whole, mode 0440 in the engine's group, from each poll and right after a change on **Settings**. A hand-written `config` or `router.db` stays as it is. The settings file carries `[[devices]]`, `[[logins]]`, and `[[device_logins]]`, and `patchbay settings import` reads each login's password from the environment variable that its `password_env` names: a name that ends in `_PASSWORD`, `_SECRET`, or `_COMMUNITY`, never one of patchbay's own. The engine doesn't check a device's SSH host key (Oxidized's default), so anything that answers at a device's address receives its login; **Settings** and docs/configuration.md say so. (#356)
- The config backup image picks up a change to its device list or config without a restart: a watcher, one more runit service, has Oxidized reload a changed list, restarts it for a changed config, and stops it while the list has no usable device instead of letting it restart in a loop, then starts it again. A list that patchbay wrote counts as usable only with a device whose model Oxidized has. The watcher does the same for a `config` or `router.db` that you wrote yourself. At each start, the image makes its folder its own and writable by its group (mode 2770), whichever container made the volume first, so that patchbay can write the list there; under Podman, patchbay's container often makes it first, as its own with mode 0755. (#356)
- `patchbay stack check` carries an `env_file:` by its path: the override gives the new service the same file, and the check never opens it, so no value is read or printed. Some Compose versions put the file's variables into the resolved settings instead, and the check handles those like any other setting, with a secret's value read from `.env`. An optional file is flagged, because Compose 2.20.1 has no optional `env_file`, and a database password that lives in the database's `env_file` is named in the stop that asks for `MYSQL_PASSWORD`. (#407)
- `patchbay stack check` maps `network_mode: host` for patchbay alone: the override sets it on `patchbay` and `poller`, with a `command` that the check builds from the old command's `--host` and `--port` after it checks their form (it never copies the command, and stops the move when the command has any other word, or a `--host` that isn't an IP address). For the public stack it stops the move, because the engines' network can't be reached from the host's. (#407)
- The stack test runs four cases of the move in parallel, one job each: the public stack with the plain way back, a LibreNMS one release older than the engine image's (the move migrates its database, and the way back restores the volume copies), LibreNMS and its database in folders (the check's override, and the folder restore), and patchbay alone (layout 1, plain and by restore). `scripts/rehearse_migration.sh [NEW_TAG [CASE]]` runs one; the old release is the newest tag before the commit's first parent, which on a pull request right after a release is that release. (#407)
- **Settings** has a **Devices** section. With the monitoring engine that the stack runs, you add SNMP credentials (SNMPv2c and SNMPv3, named so that many devices share one) and devices. patchbay adds each device to the engine with its address as the IP override, shows what the engine found or its error, removes it there after a confirmation that says what the engine deletes with it, and at each poll adds again each device that the engine lacks, as after a restore. The secrets are encrypted with the key file, never shown again, left out of exports, and recorded in the history without themselves. Changes need a signed-in session. Toward a LibreNMS that you run yourself, the section is read-only. The settings file carries `[[devices]]` and `[[snmp_credentials]]`, and `patchbay settings import` reads the secrets from the variables that a credential names (#354).

### Fixed
- A MAC-table entry that the switch stopped reporting no longer places a guest in its VLAN. LibreNMS keeps an entry for days after the switch drops it, with its `updated_at` frozen; the collector now stores when LibreNMS last saw each entry, and marks it aged when LibreNMS has read that switch more than three days after. An aged entry places no MAC on the routed view or on a VM's device page. `find` still lists it, with `last_seen`, `age_days`, and `aged`, and a note ("last seen 5 days ago"). A quiet host that the switch keeps reporting keeps its place. The `fdb` table gains `seen_at` and `aged` (additive; rows from before read as not aged until the next poll). (#429)
- A VM's device page lists its adapters under **Virtual NICs** with a note that fits them, not under **Kernel interfaces** (which keeps the hypervisor's vmk ports). The **802.1Q** column shows the port group's VLAN and name (`VLAN N`, `all VLANs (trunk)` for 4095, `untagged` for 0), and, when the port group doesn't say, the VLAN that the switches' MAC tables learn the adapter's MAC in, marked learned. The MCP `device` tool returns the same in each port's `vlans`, with `kind` `vnic`. The demo's VMs sit on a port group. (#430)
- The monitoring engine's setup now exits 143, not 1, when a stop lands between two of its looks at the requests folder: the stop handler's `kill` of a finished sleeper failed under `set -e`. The monitoring entrypoint's and the config backup's stop handlers had the same failing `kill`. Several tests that failed under machine load no longer do (#418): the fake engine's state file is replaced whole, never truncated, and a test that sent many requests at a new database now migrates it first.
- The Podman units now carry the image's health check as `HealthCmd=`, `HealthInterval=`, `HealthTimeout=`, `HealthRetries=`, and `HealthStartPeriod=` for `patchbay` and `patchbay-poller`, so `podman healthcheck run patchbay` works and `podman ps` shows health; Podman ignores the image's `HEALTHCHECK`. The stack file spells out the same check (`patchbay healthcheck`, 60 s interval, 10 s timeout, 3 retries, 30 s start period) so that the generator can read it, which changes nothing under Docker. `scripts/check_bundle_parity.py` fails when a unit's check differs from the Dockerfile's `HEALTHCHECK`. (#348)
- The monitoring engine's setup no longer revokes the API tokens that a waiting token rotation depends on. When setup found the link file's token refused while Ops had a rotation waiting (a request that its state file names) for patchbay's acknowledgment, it made a new token and revoked all the others; now the earlier tokens stay, and the rotation revokes them once patchbay's poller has polled with the new token. (#406)
- The dispatcher's wait for the engine's discovery interval no longer signals its whole process group when a stop arrives before its first sleep. (#405)
- The `podman-boot` CI job no longer fails when aardvark-dns drops a lookup of an engine name for a moment: every check that resolves an engine name from a patchbay container retries within 90 seconds and then fails with a clear message, and a failure prints the aardvark-dns version, both networks, restart counts, `/etc/resolv.conf`, and the journal lines. (#418)
- The `init` message when `MYSQL_PASSWORD` in `.env` differs from the kept password no longer says only to remove `MYSQL_PASSWORD`: when the install started without one, so that `init` made the kept password, it says to remove the `engine-secrets` volume instead. (#407)

### Documentation
- [Move an existing install](docs/migration.md): an SELinux `:z` on the copy mounts, a check of the free disk space before the cold copies, a section for a release before 0.23, which has no `patchbay backup`, and host networking and `env_file` in the customized layout. (#407)
- The README shows status badges: the `Test` and `Stack test` workflows on `main`, the latest release, the license, and the container image.

## [0.36.0] — 2026-12-13

### Upgrade notes
- Each release now ships two stack files: `compose.yaml`, with patchbay and its engines, and `compose.app.yaml`, with patchbay alone. A new install from them needs no env file and no `PATCHBAY_ALLOWED_HOSTS`: it starts in setup mode, and you set the first password with the setup code from `docker compose logs patchbay`. Your install keeps its compose file and works as before. To move to the stack file and keep your data, run `patchbay stack check` on your compose file and follow docs/migration.md. (#337, #343)
- **Ops** rotates the monitoring engine's API token and database password, on an install from the stack file. The old token works until patchbay has polled with the new one. A new database password applies when you run `docker compose restart monitor monitor-poller`. patchbay never shows either credential, and the history records only that a rotation happened. (#353)

### Security
- The stack's monitoring service account, `patchbay`, no longer keeps its random password. Right after `user:add` makes the account, the setup script sets the account's password to NULL, which no sign-in to LibreNMS accepts; the account works through its API token alone. Around that one `user:add` call, the script also turns LibreNMS's `password.uncompromised` off, so the random password isn't sent to the public breach check (Have I Been Pwned), then puts the earlier value back (or removes the row when there was none), also when the call fails or a stop cuts the script off. Passwords that people set keep the check. (#399)
- The stack file mounts the `link` volume read-only in `monitor-poller`, whose dispatcher only reads there; only `monitor` writes there. The Podman unit bundle matches. Stack revision 1 isn't frozen until 1.0, so the revision stays 1. (#400)

### Fixed
- A start that finds a `.migrating` file from a cut-off migration no longer puts the backup back over edits that an older release made in its web service alone. While it migrates, patchbay now touches the file every two seconds, so the file's modification time says when the migration died, and a database or `-wal` modified ten seconds or more later was written by someone else: patchbay logs `[fail]`, exits with status 1, and changes nothing, as it did for a poll, and you choose between restoring the backup and removing the file. A `.migrating` file from 0.35.0 has no such time, so only the poll check applies to it. (#371)
- When the web service and the poller start together on an upgrade, the one that waits for the migration lock no longer exits after two minutes while a long backup or migration runs. The holder touches the lock file every two seconds; the waiter logs `[wait]` every 30 seconds and keeps waiting while it sees that, and exits with status 1, changing nothing, only after two minutes without a touch or an hour in all. A holder that dies drops the lock, which ends the wait at once. (#372)

### Added
- **Ops**, under **Engine credentials**, rotates the monitoring engine's API token and its database password on an install from the stack file (ADR-0007). A signed-in session asks with a button (sign-in off, or `PATCHBAY_OPEN_SOURCE_EDITING`, opens nothing), and patchbay writes a format-1 request file, whole and then renamed, into the `requests` volume, which `monitor` mounts read-only; patchbay never holds the database password, joins the engines' network, or uses the Docker socket. For the token, the engine's script makes a new one, checks it, and writes it to the link file while the old one keeps working; patchbay's poller writes the token's id to `monitor-token-ack.json` after a poll in which the engine answered to the token in the link file, and only then does the engine revoke the account's other tokens, so no poll uses a revoked token and a stop at any step leaves a token that works. For the database password, the change waits for `docker compose restart monitor monitor-poller` (`systemctl --user restart patchbay-monitor patchbay-monitor-poller` with the Podman units), which **Ops** shows: at its start, before LibreNMS reads the password, `monitor` writes the new password beside the old one in `engine-secrets`, applies it with `SET PASSWORD` on its own account, in its stored form so the statement holds no plaintext, on a connection that stays open until a new connection with the new password works (or sets the old one back), and then renames it over `db-password`; the next start after a stop at any step keeps whichever password the database takes, and a start removes LibreNMS's cached config when it is older than the password file, because upstream runs its migrations with that cached copy, password included, before it caches a new one. `monitor-poller` waits for the change before its dispatcher reads the file, and restarts itself if `monitor` changed the password without it. The engine says how each rotation went in a state file in the `link` volume, and **Ops** shows requested, in progress, waiting, done, or failed with the engine's reason, never a secret. The history records that a rotation was requested and how it ended, never a value. The engine parses the request files strictly (a regular file of at most 4 KiB, no link, each key in its form), and the files' names and keys join the stack's layout. The stack test rotates both: the old token works until the acknowledgment and gets 401 after it, and after the password change and the restart, the old password is refused, both containers are healthy, the dispatcher's container polls the device, and patchbay polls the engine. See [docs/deployment.md](docs/deployment.md#rotate-the-engines-credentials). (#353)
- The Podman unit bundle: each release attaches `patchbay-quadlet.tar.gz`, the full stack as Podman Quadlet units, for a Linux host that runs Podman 4.9 or later with the netavark network backend. The bundle is generated from `stack/compose.template.yaml` like the stack file (`scripts/stack_file.py`; `--check` fails when the committed `quadlet/` folder is stale, and `--bundle PATH` writes the asset), so the roles, volumes, networks, aliases, and environment can't differ. It has a `.container` file per service of revision 1 (`patchbay.container`, `patchbay-poller`, `-init`, `-monitor`, `-monitor-poller`, `-monitor-db`, `-monitor-cache`, `-config-backup`), a `.volume` file per volume (`patchbay-data`, `-share`, `-requests`, `-link`, `-configs`, `-engine-secrets`, `-dbdata`, `-lnms_data`), and two `.network` files (`patchbay-default`, and `patchbay-engines`, which is internal), and no `.pod`. Each `Image=` names the release (`0.36.0`, never `latest`), the aliases `librenms` and `oxidized` stay, only `patchbay` publishes a port (8113), and the patchbay units keep `NoNewPrivileges` and `DropCapability=ALL`. `patchbay.container` wants every other unit and they are `PartOf=` it, so one unit starts, stops, and restarts the stack; `patchbay-init` is a one-shot that the monitoring database requires and starts after. The units read an optional `%E/patchbay/.env` (`~/.config/patchbay/.env`, `/etc/patchbay/.env` for a rootful install) through `EnvironmentFile=`, except `patchbay-init`, which reads only `%E/patchbay/init.env` (the file where an existing install's `MYSQL_PASSWORD` goes, so that no other container receives it; the units create both files with mode 600), and Quadlet doesn't substitute variables, so a change to `Image=`, `PublishPort=`, or `Volume=` goes in a drop-in (`patchbay.container.d/local.conf`) on Podman 5.0 and later. Podman 4.9 has no drop-ins: there you keep a full copy of the unit in a directory that Quadlet reads before the install's, because the first file of a name wins (rootless: install into `/etc/containers/systemd/users/UID` and copy to `~/.config/containers/systemd`; rootful: install into `/usr/share/containers/systemd` and copy to `/etc/containers/systemd`). The units create an empty `.env` when none exists, and name images in full (`docker.io/library/mariadb`). A CI step has Podman's own Quadlet read the units. The boot test came with #346, and the guide comes with #348. (#344)
- ADR-0006 has a second amendment, accepted, that adds the Podman unit bundle to the layout a release keeps: the unit, volume, and network names, the keys that an override relies on, the `%E/patchbay/.env` path, and the minimum of Podman 4.9 with netavark, which rises only in a major. The bundle carries the stack file's revision, so the stack rules and rule 3 cover it. See [docs/adr/0006-upgrades.md](docs/adr/0006-upgrades.md). (#347)
- The `podman-boot` job of the `stack-test` workflow installs the unit bundle as an unprivileged user on Ubuntu 24.04 (Podman 4.9, default user namespace), starts it with systemd, and checks the setup code, the sign-in, `/healthz`, the writes of the four container users, the aliases and the internal network, a poll of both engines, and a 4.9 override copy. When a previous release has a bundle, it also upgrades from that bundle and checks the pre-upgrade backup and migration (#346).
- `patchbay stack check` reads an earlier compose file's resolved configuration (`docker compose -f FILE config --format json | docker run --rm -i --network none --entrypoint patchbay IMAGE stack check -`) and prints which layout it is (patchbay alone, the public stack, or either customized), the `.env` lines, a `compose.override.yaml` for limits, a user, extra mounts and ports, and LibreNMS settings, the volumes that the move must reuse, what changes, what it can't map, and what must stop the move (no mount at `/data`, a missing or different database password, MySQL, an external database). When the old install runs as a Compose project whose name isn't the folder's, the first `.env` line is `COMPOSE_PROJECT_NAME`, so the old file's `down` stops it and the stack file finds its volumes instead of creating empty ones; for the public stack it also prints one line, `VOLS='...' FOLDERS='...' OX_VOLS='...' OX_FOLDERS='...'`, with LibreNMS's and Oxidized's volumes and folders to copy cold, and stops the move when one of those names has a character that the copy commands don't take as one word; the database image of another registry stays in the override; a named volume for patchbay's data goes in the override by name, with `external: true`, so Compose refuses to start rather than start on an empty one. It reads only its input, writes nothing, and connects to nothing; the image reads JSON because it has no YAML parser. A secret's value is never printed, whether its name looks like a secret or the value may hold one (an address with a user, a path, or a query, or a `user:password` pair), a build context is never printed, and an engine command or entrypoint other than the stock database command stops the move without printing any of it: the message says to carry that service's command into `compose.override.yaml` by hand. A pin to a patchbay tag below 0.36, including a minor tag such as `0.35`, doesn't carry. Exit status 0, 1 for a blocker, 2 for input it can't read. [Move an existing install to the stack file](docs/migration.md) gives the commands for each of the three layouts, the checks that keep the data (the project name that prefixes the volume names, `MYSQL_PASSWORD`, the LibreNMS version), a pull of the new images before anything stops, a check that the old file sees its containers before its `down`, blocks that stop at the first failing command, copies of the volumes and folders, named after each volume or the folder's whole path, the way back (the pre-upgrade backup restored with the newer image, and only LibreNMS's copies), and the optional move from a folder to a named volume. CI's stack test now moves the previous release's public stack, on its own pinned images, to the stack file and this commit's images with the guide's commands, checks the database, the key file, the sign-in mode, the pre-upgrade backup, LibreNMS's database and files, and Oxidized's folder, and goes back (`scripts/rehearse_migration.sh`, on Compose 2.20.1). (#343)
- The stack file: each release attaches `compose.yaml` (patchbay and its engines) and `compose.app.yaml` (only the `patchbay` and `poller` services) as assets, so the quick start is four commands with no env file, no `chown`, and no `sudo`: `mkdir patchbay && cd patchbay`, `curl -fsSLO https://github.com/dsmorgan/patchbay/releases/latest/download/compose.yaml`, `docker compose up -d`, and `docker compose logs patchbay` for the setup code. Revision 1 has the services `patchbay`, `poller`, `init`, `monitor`, `monitor-poller`, `monitor-db`, `monitor-cache`, and `config-backup`, with the aliases `librenms` and `oxidized`; only `patchbay` publishes a port (`8113`); the monitoring database and cache sit on an internal network; every volume is a named volume, and each of `PATCHBAY_DATA`, `PATCHBAY_CONFIGS`, and `PATCHBAY_SHARE` in an optional `.env` turns one into a host folder. The `.env` has at most 8 keys, each with a default, and local changes go in `compose.override.yaml`. The `init` service (`patchbay stack init`) writes the monitoring database's password once into the `engine-secrets` volume, which only the database and the monitoring engine mount, and adopts `MYSQL_PASSWORD` from the `.env` of an existing install. The files name the engine images under patchbay's own tag (`latest` before 1.0), pass `PATCHBAY_STACK=1` to every patchbay service, keep `no-new-privileges` and `cap_drop: ALL` on them, add the `patchbay` and `poller` services to the config backup engine's group (30000), which owns the `configs` volume, and need Docker Engine 24.0 and Compose 2.20.1 or later. CI generates both files from `stack/compose.template.yaml` (`scripts/stack_file.py`; `--check` fails when the committed files are stale), and a release workflow attaches them. The image owns `/share` and the new mount points, so new named volumes need no `chown`. `docker compose down -v` leaves nothing but the directory. `docker-compose.stack.yml` and `docker-compose.example.yml` stay, unchanged, for existing installs until #343 moves them. See [docs/deployment.md](docs/deployment.md#quick-start). (#337)
- **Ops** names the stack file's revision, and when the file is older than the revision the running release ships, says so with the two commands that refresh it: download the running release's file, then `docker compose up -d`. A release supports every stack revision of its major, so an older file keeps working. `patchbay restore` names the service to stop by the file in use: `poller` with the stack file, `patchbay-poller` before it. (#337)
- ADR-0007, "Managed engines" (accepted), sets what patchbay may write to: never a network device; any device, credential, and setting of the engines that the stack runs for it, including devices added there by hand; nothing but the existing pin and rediscovery toward an engine that you run yourself. It also says where device credentials live and how a managed engine differs from an external one. See [docs/adr/0007-managed-engines.md](docs/adr/0007-managed-engines.md). (#349)
- The poller backs up the database once a day, with the method of `patchbay backup` (mode 600, checked, then renamed into place), into `data/backups/` as `scheduled-<UTC time>.db`, and keeps the newest seven; the cron line in docs/deployment.md is no longer needed. **Settings**, under **Backups**, sets whether it runs (`backup_schedule`, on), the time (`backup_at`, `03:00` in the container's `TZ`, which patchbay uses for its other daily jobs: it has no time zone setting), and how many to keep (`backup_keep`, 7; 0 keeps all), and shows the last backup's time and size and whether it failed. A failed backup shows on **Ops**, is tried again an hour later, and never fails a poll. Pruning removes only `scheduled-*.db`: never a `pre-upgrade-*` backup (#325) or a file that `patchbay backup` wrote. A backup never goes to `PATCHBAY_SNAPSHOT_DELIVER_DIR`: if the delivery directory holds the backup folder, the backup fails and says so. A signed-in session can open **Download a backup** (`/backups`), which lists the scheduled backups, those of an upgrade, and `patchbay-*.db` files, and downloads one by name only, from the backup folder; it says what the file holds, that restoring credentials needs the key file, and when TLS is off. With sign-in off, patchbay offers no download. **Upgrade notes:** a new install has the schedule on. An upgraded install takes no scheduled backup until you choose on **Ops**, on the review item "Turn on scheduled backups?", the first behavior that waits for a choice (#326). See [docs/configuration.md](docs/configuration.md#scheduled-backups). (#341)
- A new install from the stack file starts in setup mode. A stack file passes its revision as `PATCHBAY_STACK` (`docker-compose.stack.yml` doesn't set it yet, so it keeps today's behavior), and a start that finds no database and that variable serves only `/setup` and `/healthz`: every other page redirects to `/setup`, and `/mcp` answers `404`. The log shows `This install has no password yet.` and `Open http://<this host>:<port>/setup and enter the setup code 4F7K-92QM` at every start until the code is used; the code is made with `secrets`, stored only as a hash, compared in constant time, works once, and a restart replaces it. The setup page has sign-in's brake on wrong attempts, a no-store response, and the cross-origin check. The password's hash goes in the database (`app_state`, outside every export and snapshot) and sign-in is on from then, with no env file and no `PATCHBAY_ALLOWED_HOSTS`. `/healthz` answers `200` in setup mode. `patchbay access set-password` sets or replaces the password (asks twice, or reads one line with `--stdin`), works through `docker compose exec`, ends every session, turns sign-in on for an install that had it off, and refuses while the env file sets `PATCHBAY_AUTH`, `PATCHBAY_PASSWORD_HASH`, or `PATCHBAY_PASSWORD`. A signed-in session changes the password on **Settings**, under **Sign-in**, with the current one; no page turns sign-in off. The env file still wins (a `PATCHBAY_PASSWORD_HASH` or `PATCHBAY_PASSWORD` without `PATCHBAY_AUTH` replaces the stored password and leaves sign-in on), `patchbay hash-password` works as before, and OIDC stays in the env file. An install that already has a database, a checkout, the demo, and a compose install without `PATCHBAY_STACK` keep their sign-in mode, including `none`. See [docs/configuration.md](docs/configuration.md#first-run-setup-and-the-stored-password). (#335)
- CI checks the Podman unit bundle against the stack file as Compose reads it (`scripts/check_bundle_parity.py`, run by the `pytest` and `stack` checks and by the release workflow). It takes `docker compose config --format json` for `compose.yaml` and the committed units in `quadlet/`, and compares each service's image, environment, volumes (mount points, read-only flags, bind and tmpfs), published port, networks and aliases, network mode, internal networks, dropped capabilities, no-new-privileges, user and groups, entrypoint and command, stop timeout, health check, restart policy, and start ordering. A difference fails and names the service and the field, unless it is in the script's `ALLOWED` list with its reason: the image tag (the file's default against the release's), the `.env` that every unit but init reads whole, `TZ` arriving through it, and the monitoring engine waiting only for the database's start, because Quadlet 4.9 can't wait for health. An allowed entry covers only its exact values, and one that no longer matches fails. A service without a unit, a unit without a service, and a key that the check doesn't read (`privileged`, `AddDevice=`) fail too, and so does any unit but init that can receive `MYSQL_PASSWORD`. (#345)
- A `stack-test` workflow starts the stack file with the images that the commit builds and checks it from the setup code to a good poll: it reads the setup code from the log, sets a password, signs in, checks that the host publishes one port and that the monitoring database and cache are on the internal network only, adds a simulated SNMP device to the monitoring engine, polls through the `librenms` and `oxidized` aliases, and checks that the model has the device and its ports with no source error, that the config backup engine stays up, and that `docker compose down -v` leaves nothing. It also starts `compose.app.yaml`. It runs under the runner's Compose and under Compose 2.20.1, on every pull request that changes an engine image (so on Dependabot's engine updates), the stack file or its template, or the image, on a release pull request and on each release tag, and every Monday. `scripts/stack_ci.sh` holds the checks. (#338)

- **Settings**, under **Snapshots**, has a switch, **Deliver snapshot copies to the share** (`snapshot_share`, off by default), that copies each snapshot to `/share`, which the stack file mounts in `patchbay` and `poller`, with the layout and modes of delivery to `PATCHBAY_SNAPSHOT_DELIVER_DIR`: files 644 and folders 755 (the share is read by a sync client that runs as another user), and the local snapshots stay 600. `PATCHBAY_SHARE` in the stack file's `.env` names the folder. No new environment variable: `PATCHBAY_SNAPSHOT_DELIVER_DIR` still works and wins, and **Settings** then says that the env file sets the folder and the switch has no effect. A mount decides whether there is a share: with no mount at `/share`, as in a checkout or a compose file without it, **Settings** says "There is no share" and nothing is delivered. A backup never goes to the share, whatever the switch says: `patchbay backup` refuses a path inside a mounted `/share`, and a scheduled backup fails when its folder is inside it. At start, patchbay keeps its mode tightening out of the share. **Upgrade notes:** none: the switch is off, and an install that sets `PATCHBAY_SNAPSHOT_DELIVER_DIR` keeps delivering. See [docs/deployment.md](docs/deployment.md#7-verify-snapshot-delivery). (#342)
- The stack file's monitoring engine sets itself up for patchbay at its first start, so nobody opens the LibreNMS UI to make the admin account or copy a token. The `patchbay-monitor` image's startup script runs `patchbay-setup` in the background once the engine's API answers: it sets the discovery interval (`service_discovery_frequency`) to one hour when the engine's database has no value for it (the engine's default is 6 hours; a saved value stays), makes an admin service account `patchbay`, marked by its description, so its token may pin devices to their DNS addresses from the first poll, and makes one API token for it. It writes the engine's address (`http://monitor:8000`) and the token to `/run/patchbay/link/monitor.json` in the `link` volume, whole and then renamed, owned by uid 10001 with mode 0400, in a folder that only root and group 10001 open. The file has a `format` key (1), and its name and keys join the stack's layout in ADR-0006. A later start changes nothing while the engine accepts the token, so a restart or an upgrade keeps it; when the engine refuses it, the start makes a new one and revokes the account's earlier tokens. On an install that moved from the public stack, the account goes beside the existing ones, and the script changes or removes no other account or token; any other account named `patchbay`, local or from a directory, is left alone, and no token is made. `monitor-poller` waits up to 15 minutes for the discovery interval before its dispatcher starts. The token reaches no log, no process list, and no error message; the account's random password, which nothing uses, shows in the container's process list while `lnms user:add` runs, because that command takes it only as an argument. If the script can't work with an engine version, one documented `docker compose exec` command makes a token by hand. The stack test now polls the engine with the token from the link file, with no step in the engine's UI, checks the file's owners and modes, that the pin writes on the first poll, that a restart keeps the token, and that a revoked token is replaced at the next start, and that no log holds a token. See [docs/deployment.md](docs/deployment.md#what-the-engines-share-with-patchbay). (#350)

- The stack file has a `debug-proxy` service under the `debug` profile, off by default, that opens the engines' own UIs on `127.0.0.1` of the Docker host: LibreNMS on 8000 and Oxidized's REST API (which has no authentication) on 8888. `docker compose --profile debug up -d debug-proxy` opens it and `docker compose rm -sf debug-proxy` closes it; neither restarts another service, and a plain `docker compose up -d` doesn't start it. It runs `patchbay stack proxy` from the patchbay image, a forwarder with two fixed targets (`librenms:8000` and `oxidized:8888`). It forwards nothing without a password: HTTP Basic, user `debug`, with a random password that each start makes and writes once to `docker compose logs debug-proxy`, compared in constant time and removed from the request before it reaches an engine. On Docker Engine before 28 a host on the same network segment can reach a port published on `127.0.0.1`, and the password keeps that host out; Engine 28 or later is still recommended. Before the password, it refuses, with `421`, a request whose `Host` isn't `localhost`, `127.0.0.1`, or `[::1]` with the connection's port (so DNS rebinding can't read the engines), with `403` a request the browser marks cross-site, and with `400` an ambiguous head. Each connection carries one request, so every request is checked. It stops by itself after two hours, ends a body or an answer that stops moving for five minutes, logs refusals at most once every ten seconds, and runs with `no-new-privileges`, `cap_drop: ALL`, no volume, and no new `.env` key. The guide describes the four levels of troubleshooting, the password, an SSH tunnel for another machine, a temporary LibreNMS login, and publishing an engine UI every day through `compose.override.yaml`. The new service is in `compose.yaml` only; `compose.app.yaml` has no engines to open. The stack revision stays 1. See [docs/deployment.md](docs/deployment.md#troubleshoot). (#339)

- patchbay polls the stack file's engines with no source entry. When the `link` volume is mounted, it reads the monitoring engine's address and token from `/run/patchbay/link/monitor.json` (format 1; read-only, regular file only, 16 KiB at most, keys it doesn't know ignored) and polls the config backup engine at `http://oxidized:8888`, which writes no file yet. patchbay reads the file again for every poll and every page, so a new token needs no restart. **Settings**, under **Data sources**, lists each as a managed engine by role, with its address and no credential to enter, and no way to add, edit, or remove it. When the file is missing, can't be read, isn't JSON, has a `format` this release doesn't read (anything but 1), is for another role or engine, or has no usable address or token, patchbay doesn't poll LibreNMS, and **Settings**, **Ops**, and the poll's log say why, in words that hold no part of the file. The token is not a setting: it reaches no page, export, snapshot, log, MCP answer, or review item, and the poll masks it in error text like a typed token. A source entry that you type for LibreNMS or Oxidized is external and takes the place of the managed engine, so an engine is never polled twice, and while the monitoring engine has no usable link file **Settings** still accepts the entry (the manual fallback of #350). An install without the `link` volume, such as `compose.app.yaml`, changes nothing. A saved entry that reaches the built-in engine through its older name (`librenms:8000`, `monitor:8000`, `oxidized:8888`) keeps working, and **Ops** offers to switch it to managed (the review item "Switch LibreNMS to the managed monitoring engine"): **Switch to managed** removes the entry and its saved credential (it needs sign-in or the override, and sources in the database), and **Keep the source** closes the item. "Finish the setup" in docs/deployment.md drops the step that copied the address and token to **Settings**, and the stack test now polls with no source entry and again after the token changes. No new environment variable. **Upgrade notes:** none: no earlier release ran the stack file. See [docs/configuration.md](docs/configuration.md#managed-engines). (#351)

### Changed
- `patchbay restore` keeps the sign-in state of the database that it replaces: the stored password, the setup mode and its code, and the stored MCP token, which `patchbay restore --pre-upgrade` no longer rolls back to the backup's. It copies them in the same step as the backup's pages, through a copy of the backup beside the database (`patchbay.db.restore-staging`, so the data directory needs room for one more copy), so the restored database never holds the backup's password. It says which it kept. With no live database, the backup's state stays; with a live database that has no password and no setup mode, the backup's password and setup state stay, and the MCP token is still the live one. Over a live database that it can't read, it changes nothing and asks for the flag. `--with-backup-signin` takes the backup's instead, for a restore on a new host. A service start removes a staging copy that a killed restore left. A restore that kept a live password other than the backup's is never reused as the next upgrade's backup. Run with 0.35.0, the restore still takes the backup's state, so restore with the newer image. `PATCHBAY_PASSWORD_HASH`, `PATCHBAY_MCP_TOKEN`, and the other env settings still win. See [docs/deployment.md](docs/deployment.md#restore). (#382)
- The config backup engine now writes its own link file. On start, before it waits for a device list, the `config-backup` service writes `config-backup.json` (format 1: `role`, `engine`, `address` `http://config-backup:8888`, `created`; no token) into a volume of its own, `link-config-backup` (so the engine that connects to devices never mounts `link`, which holds the monitoring token), with the same atomic write, owner (10001:10001), and mode (0400) as `monitor.json`. The stack file and the Podman units mount it read-write in `config-backup` and read-only in `patchbay` and `poller`, and `config-backup` now runs with `no-new-privileges` and only the capabilities `CHOWN`, `DAC_OVERRIDE`, `SETUID`, and `SETGID`. patchbay also accepts a link file only when its address is the stack's own engine (`monitor`/`librenms` on port 8000, `config-backup`/`oxidized` on port 8888). patchbay counts Oxidized as managed only when that file is valid, and no longer counts it as managed because the volume is mounted: Settings, Ops, and the poll's log say why patchbay doesn't poll Oxidized until the engine has started. (#408)
- Updated dependencies: FastAPI 0.166.0, Uvicorn 0.56.0, and the uv build image 0.13.15.

## [0.35.0] — 2026-12-12

### Upgrade notes
- An upgrade backs up the database first, into `data/backups/pre-upgrade-<from>-to-<to>-<time>.db`, and keeps the last three, so a backup by hand is optional. To go back, stop both services, run `patchbay restore --pre-upgrade`, pin the earlier tag, and start them again.
- Your Compose file can drop the `healthcheck:` blocks of the patchbay and poller services, and `--wait librenms:8000` from the poller's command: the image carries both. Leaving them in works too.
- The one-time step that tightened the modes of an existing data directory is no longer needed: patchbay sets them on each start.
- Once a day, the poller asks GitHub's public releases address for the latest release. To turn it off, clear **Check for new releases** on **Settings**, under **Updates**.

### Added
- The project publishes two engine images with every release, `ghcr.io/dsmorgan/patchbay-monitor` (LibreNMS 26.11.0) and `ghcr.io/dsmorgan/patchbay-config-backup` (Oxidized 0.38.1), under the same tags as patchbay, for amd64 and arm64. Each is the upstream image, pinned by version and digest, plus one startup script, and keeps its upstream licenses; `NOTICE` names the projects. The config backup image waits for a device in `router.db` before it starts Oxidized, so an install with no devices doesn't restart in a loop; it waits only when the Oxidized `config` is missing or selects the `csv` source. Dependabot proposes engine updates, and a patch release carries a security update. The compose files don't use the images yet. See [docs/deployment.md](docs/deployment.md#engine-images). (#336)
- You create and revoke the MCP token on **Settings**, under **MCP token**, with no env file and no restart. **Create a token** shows the token once; patchbay keeps only a SHA-256 hash of it and when you created it, compares in constant time, and never shows the token again in a page, export, snapshot, log, or MCP answer. **Revoke the token** turns `/mcp` off (`404`) at once. Creating and revoking need a signed-in session and the existing cross-origin check; with sign-in off, **Settings** has no controls and says to set `PATCHBAY_MCP_TOKEN` in the env file. `PATCHBAY_MCP_TOKEN` still works and wins: while it is set, only it opens `/mcp`, **Settings** says that the env file sets the token, and the controls are off. **Recent changes** records each create and revoke with the time, and never the token or its hash. See [docs/configuration.md](docs/configuration.md#mcp-endpoint). (#340)
- `patchbay restore FILE` replaces the database with a backup, and `patchbay restore --pre-upgrade` restores the newest backup that an upgrade took (#325), so going back is `docker compose stop patchbay patchbay-poller`, `docker compose run --rm patchbay patchbay restore --pre-upgrade`, and `docker compose up -d`. It checks that the file is a patchbay database before it replaces anything, refuses while the web service, the poller, or `patchbay poll` has the database open (they hold a shared lock on `.in-use.lock` in the data directory, so it works across containers that share the data bind mount), removes the `-wal`, `-shm`, and `-journal` leftovers and a `.migrating` marker, leaves the database at mode 600, and doesn't touch the key file. It runs on a database that the release refuses to start on. Run a second time before anything writes to the database, `--pre-upgrade` changes nothing instead of going back one more upgrade. See [docs/deployment.md](docs/deployment.md#restore). (#328)
- **Ops** lists a **To review** panel after an upgrade: the upgrade notes of every release between the release that last migrated your database and the one that runs, each with a **Dismiss** button; a dismissed note stays dismissed. The notes ship in the image as data (`upgrade_notes.toml`), and a note can carry a check that hides it when it doesn't apply to your install. A new install shows nothing. A database from before the release record (#324) counts as coming from 0.34.0. A release can also hold a new behavior back on an upgraded install until you choose on **Ops**; no behavior does yet. The notes for the next release: the Compose `healthcheck:` block and `--wait librenms:8000` can go (#329), the update check is on (#331), and the one-time step to tighten file modes is no longer needed (#330). **Upgrade notes:** none beyond those. (#326)
- Before a release migrates the database, patchbay writes a backup into `data/backups/` (`/data/backups`), with the method of `patchbay backup` and mode 600, named `pre-upgrade-<from>-to-<to>-<UTC time>.db` (`<from>` is `unrecorded` for a database from before the release record). It keeps the last three of these and never removes a backup that `patchbay backup` or a schedule wrote. If the backup can't be written, patchbay doesn't migrate and exits with status 1. If the migration fails, patchbay copies the backup back into the database through SQLite, logs the reason, and exits with status 1. If a kill or a power loss cuts the migration off, the next start puts the backup back before it does anything else, as named in `data/patchbay.db.migrating`, which patchbay writes before the migration and removes after it; it stops instead, and changes nothing, if a release from before this one polled with the database since. A new database, a restart of the same release, a supported step back, and `settings import --dry-run` take no backup. The web service and the poller share a lock in the data directory, so when they start together, one migrates and the other waits. The first step of the upgrade guide, a backup by hand, is optional. See [docs/deployment.md](docs/deployment.md#the-automatic-backup). (#325)
- The image build publishes a major tag, such as `1`, for every release from 1.0.0, for amd64 and arm64, beside `X.Y.Z` and `X.Y`. Releases before 1.0 publish no `0` tag. The build still publishes `latest`, which can cross a major; the compose files switch to the major tag with the 1.0.0 release. (#332)
- **Ops** shows the version that runs, and says when a newer release exists, with the line that upgrades (`docker compose pull && docker compose up -d`). Once a day, the poller reads the latest release from `https://api.github.com/repos/dsmorgan/patchbay/releases/latest`, a public address, with no query string, no cookie, and a fixed `User-Agent: patchbay` that carries no version. Nothing in the request names your install. The check is on by default: **Check for new releases** on **Settings**, under **Updates** (`update_check` in `settings.toml`), turns it off, and then patchbay sends no request. A failed check raises no alert and fails no poll, and **Ops** says when the last check ran and that it failed. See [docs/configuration.md](docs/configuration.md#update-check). (#331)
- The database records the release that last migrated it, and patchbay refuses a move between releases that [ADR-0006](docs/adr/0006-upgrades.md) doesn't support. Before 1.0, any earlier release upgrades, and a database that a later release migrated is refused. From 1.0, you can move to any later minor, back one minor, and to the next major from the last minor only. The check runs before anything writes to the database, migrations included, in `patchbay web`, `patchbay poller`, `patchbay poll`, and the commands that migrate the database (`show`, `pin-ips`, `settings import`, `snapshot`). A refusal writes nothing, logs one `[fail]` line that names the release to install, and exits 1. A database from before this change gets its record on the first start. See [docs/deployment.md](docs/deployment.md#upgrade). (#324)
- After an upgrade, the first full poll on the new release adds a report to the **To review** panel on **Ops**: each source's last result before and after, and the links, port VLANs, and alerts that were added, removed, or changed, ten rows of each kind and then a count. The "before" model comes from the backup the upgrade wrote (read-only); when that backup has been pruned or deleted, the report says so. The report appears once for each upgrade and stays dismissed. A new install, or a restart without an upgrade, adds none. The poller computes it after the poll commits, and a failure never fails the poll. `patchbay demo` shows a sample. **Upgrade notes:** none. (#327)

### Changed
- The image carries the health check and the wait for LibreNMS that the compose files used to carry. The image's health check runs `patchbay healthcheck`: in the web container it requests `/healthz` on the port and with the scheme the web service uses, over plain HTTP or, with `PATCHBAY_TLS=direct`, HTTPS without certificate verification; in the poller container, which has no listener, it passes. `patchbay poller` waits for the LibreNMS source in the settings before its first poll, checking every 5 seconds for up to 5 minutes and then polling anyway; with no LibreNMS source it doesn't wait, so a restart with LibreNMS down delays the first poll of every source by up to 5 minutes. The stack file's `--wait librenms:8000` waited whether or not a LibreNMS source was set; the wait now follows the source in the settings. The poller container always passes the check: only the web container's `/healthz` reports a stopped poller. `--wait` and a `healthcheck:` block of your own keep working, and the example compose files drop both. (#329)
- On each start, the web service and the poller set owner-only modes on what patchbay keeps in its data directory: 600 for the database and its `-wal` and `-shm` files, the key file, the backups, and the snapshots, and 700 for the directories, only for entries the container's user owns. Ownership never changes, `PATCHBAY_SNAPSHOT_DELIVER_DIR` is never touched, a snapshot folder keeps any file that isn't patchbay's own, a shared (sticky) data directory keeps its mode, and a mode that can't be changed gets one warning line and doesn't stop the start. The "tighten them once" step with two `sudo find` commands leaves docs/deployment.md. (#330)

## [0.34.0] — 2026-12-12

### Added
- patchbay pins each LibreNMS device to the address DNS gives for its name, so a DNS outage doesn't mark every device down. It's on by default: **Pin LibreNMS devices to their DNS addresses** on **Settings**, under **Polling** (`librenms_pin_ips` in `settings.toml`), is `once`, `follow`, or `off`. In `once` mode, each poll sets LibreNMS's IP override (`overwrite_ip`) on each device that has none, and never changes a pin by itself after that. In `follow` mode, a pin that patchbay set also follows its DNS address when that changes, for management addresses that DHCP assigns. In `off` mode, patchbay never writes to LibreNMS. It needs only LibreNMS and DNS: phpIPAM is optional and never changes or blocks a pin. A device without a DNS answer gets no write, and when DNS gives several addresses, patchbay keeps LibreNMS's current one if it is among them, or else picks the lowest. patchbay records the overrides it writes, and never changes one that it didn't write; one that equals the DNS address is adopted. It writes with the LibreNMS token patchbay polls with, so that token must be allowed to edit devices, and it changes no network device. When LibreNMS refuses a write (401 or 403), patchbay stops, tries again at most once a day, and **Ops** shows one line about it. With a token that may only read, such as one for the **Global Read** role, the first poll after you upgrade gets a refusal: **Drift** shows one entry for it, with the devices waiting for a pin, and one `librenms-pin` alert is raised, until you give the token edit rights and press **Sync all**, or set the mode to `off`. To choose the mode before the first poll, start the web service before the poller. See [docs/deployment.md](docs/deployment.md#keep-monitoring-through-a-dns-outage). (#307, #309)
- A **LibreNMS pins** panel on **Ops** lists each LibreNMS device with its DNS address, its IPAM address (with phpIPAM set up), its override, who set it (patchbay or operator), and its status, with the mode and when the pin step last ran. **Sync all** shows the pending changes and, once you confirm, pins each unpinned device and each pin patchbay set that differs from DNS; a device's own **Sync** also replaces an override patchbay didn't set, which then becomes patchbay's. A **Don't pin** switch keeps patchbay from ever writing to a device. (#309)
- **Drift** lists the LibreNMS pins to fix: a pin that differs from DNS that nothing changes by itself, a device DNS has no answer for, a write that failed, and DNS and IPAM giving different addresses. LibreNMS refusing patchbay's writes is one entry, with the HTTP status, the next try, the devices waiting, and how to fix it, not one for each device. The poll raises one `librenms-pin` item, which clears when a write succeeds and nothing else needs a fix, or with the mode off. The MCP `drift` tool returns the list as `unpinned` and the refusal as `pin_refusal`, with `pin_mode`. (#307, #309)
- patchbay remembers the address each of its sources' hostnames resolves to. When DNS doesn't answer for one, patchbay connects to the address it last resolved, or, only for a source it reaches over HTTPS with the certificate checked, to the one address IPAM records under exactly that name, and keeps the hostname for the certificate check and the `Host` header, so polls keep working through a DNS outage without `extra_hosts:` entries. The addresses survive a restart. When DNS answers, patchbay uses its answer. Only the sources' own connections fall back: an alert webhook, sign-in, or **Test connection** to the same host uses DNS alone. A source given by address or by a Compose service name works as before. **Ops** shows which source the last poll reached through a remembered address. (#307)

### Changed
- The LibreNMS setup guide in docs/deployment.md generates patchbay's one API token from the admin account, instead of a separate **Global Read** user, since pinning needs to edit devices in LibreNMS. patchbay still never writes to a network device. (#309)
- `patchbay pin-ips` pins from DNS with the same rules as **Sync all** on **Ops**: it prints each device's override, who set it, its DNS and IPAM addresses, and its status, and `--apply` writes what **Sync all** would and records it. It writes nothing while the mode is `off`. It writes with the LibreNMS token patchbay polls with: `PATCHBAY_LIBRENMS_WRITE_TOKEN` is gone, and that token must be allowed to edit devices. `--device` still picks devices. When LibreNMS refuses the token or doesn't answer, it stops sending the rest. (#307, #309)
- `patchbay pin-ips` no longer has `--check`, `--extra-hosts`, or `--compose`: the setting and its **Drift** list replace the check, and the remembered addresses replace the `extra_hosts:` blocks for patchbay's services. This also ends #306, where `--check --compose` reported Compose service names as unpinned sources. (#307)

### Fixed
- **Drift** no longer lists a MAC conflict for a host with bonded NICs that answers ARP with another NIC's MAC, such as a Synology NAS in **Adaptive Load Balancing** mode (Linux balance-alb). When the switches learn the live MAC only on ports cabled to the host IPAM names, those ports carry no other host's MAC, and a switch still has the MAC that IPAM records in its table, the address counts as in sync and appears in a quiet **Same host, another port** group, and the `ipam-drift` alert doesn't count it. Only a cable you declared counts, or one to a device a collector polls under the host's name whose own NICs include both IPAM's MAC and the live MAC: a name in LLDP or DHCP is whatever a device says, so it ties nothing, and neither does a name IPAM lent or an ARP entry's reverse-DNS name. A VM's or a Wi-Fi client's MAC, one that reports another host's DHCP hostname, and one learned on a port with no cable, a cable to another device or an unmanaged switch, or an uplink to a switch whose MAC table patchbay doesn't have stay conflicts, and hostname conflicts are unchanged. The MCP `drift` tool returns the group as `same_host`. (#313)

## [0.33.0] — 2026-12-11

### Added
- `patchbay pin-ips` pins LibreNMS's monitoring to IPAM's addresses, so a DNS outage doesn't mark every device down. It prints, for each LibreNMS device, the address IPAM records for its name beside LibreNMS's last address, its IP override, and the DNS answer, and plans what to pin. `--check` exits 1 on drift, a conflict, or an unpinned device, for cron or a push monitor. `--apply` sets LibreNMS's `overwrite_ip` device setting where IPAM and DNS or LibreNMS agree, skips every conflict, and needs a separate write token in `PATCHBAY_LIBRENMS_WRITE_TOKEN`. patchbay still changes no network device, and only the command line runs it. `--extra-hosts` prints Compose `extra_hosts:` blocks for the sources' names and the devices' names, and `--check --compose FILE` compares a compose file's blocks with IPAM. See [docs/deployment.md](docs/deployment.md#keep-monitoring-through-a-dns-outage). (#304)
- The port tables in a snapshot have the **802.1Q** column of the **Device** page: access or trunk with the untagged and tagged VLANs, routed, and the mirror marker. During an outage the snapshot can be the only copy you can read, and it showed which ports were free but not which VLANs they carry. (#294)
- patchbay shows when the config that a port's VLANs come from was backed up: above the ports on the **Device** page and in each port table of a snapshot, in the tooltip of each **802.1Q** cell, and in the MCP `device` tool as `config_backed_up_at` next to `known_from`. A port you change after the backup shows its old setting until the next one. The time is the end of Oxidized's last successful backup of the switch; if Oxidized has the switch under two names, it's the older of the two backups. The time turns the warning color once it's more than 36 hours old, so a daily backup never trips it, and the MCP answer sets `config_backup_old`. If patchbay doesn't know the time, for example for VLANs read before this release from a switch whose backups fail, it says "backup time unknown" in the warning color, and the MCP answer has no time with `config_backup_old` set. VLANs that come from a hypervisor's port group or a subnet show no backup time. (#297)
- For a port with a cable, patchbay suggests spare ports: free ports on any switch, the same one included, that carry the cable's VLANs. When a switch port or module fails, you no longer compare ports by eye to find where its cables can go. A spare is a physical port that is down but not shut down, with no cable, remembered cable, endpoint, or open alert, on a switch that is up and still lists the port, and whose VLANs the switch's config backup names, narrowed by any VLAN filter you set. A mirror port, a member of a LAG, a stack port, and a port that can learn VLANs its config doesn't show (GVRP, MVRP, or Auto-Trunk on Netgear) are never spares. For an access port, a spare is an access port in the same VLAN, or, ranked lower, a trunk with that VLAN untagged. For a trunk, a spare has the same untagged VLAN and the same tagged VLANs, or more, ranked lower and listed with the VLANs it adds. A spare for a cable between two switches is never on the switch at the cable's other end, as LLDP, UniFi, a cable you declared, or a remembered cable shows it. A spare on another switch also needs a path from the cabled port's switch for each of the cable's VLANs, over cables between switches that are up at both ends, where both ports carry the VLAN; a firewall or router passes none. A switch that no such path reaches is left out, and the list says how many of its ports and which VLANs don't reach it. So is a switch whose cables to other switches are all down, and a switch that is up but whose port list has stopped coming. When the cabled port's switch is dead or cut off, so none of its cables to other switches is up, each VLAN starts from the switches that its cables carried the VLAN to, by their config, and a spare on one of those switches takes the VLAN even where it goes no further. If patchbay knows no cable from the cabled port's switch to another switch, a spare's switch still has to send each VLAN out on a cable to another switch that's up, or the spare is left out: the VLAN goes no further than that switch. A spare kept that way, or on a switch with no known cable to another switch, says that its VLAN reach is unknown. When the cabled port's switch has cables to other switches and none is up, each spare says so. Spares at least as fast as the cable ran come first, then spares of unknown speed, then slower ones, marked; a port rated faster than it last ran says so. Spares with a description, or that were up in the last 7 days, come after the others with a warning to check that they're free. When the cabled port is down and no port on its module is up, the other ports on that module come last: they likely failed with it. Spares whose VLANs come from a backup more than 36 hours old come after recent ones, marked, and so does a cabled port's own old backup. A hypervisor NIC's spares are those of the switch port at the far end of its cable. The **Device** page has a **Spares** column with a toggle on each cabled port. A snapshot lists the best five spares for each cabled switch port and each port with a link-down alert, so the list works offline. The MCP `spare_ports(device, port)` tool returns the same list. patchbay only suggests spares and changes nothing on a switch. (#295)
- Oxidized: patchbay reads which ports are members of a LAG on FastIron (`lag ... ports ethe ...`, and an older `trunk ethe ...`) and Netgear (`addport`), FastIron stack ports, and Netgear ports that can learn VLANs their config doesn't show, so none is offered as a spare. A FastIron port is a stack port only if stacking is on (`stack enable`, or a second `stack unit`) and no VLAN names the port: a standalone ICX lists its default stack ports, which work as data ports. Each member of a FastIron LAG carries the VLANs of the LAG's primary port (`primary-port`, or the first member listed), or of another member that a VLAN names, when the config names only some members. A member of a LAG that no VLAN names, directly or through its LAG, is never a spare and has no spares, since the default VLAN that patchbay gives it may not be what it carries. (#295)
- Oxidized: on FastIron 8.0.61 and later, the ports of a LAG that a VLAN names by its id, such as `tagged lag 1`, show that VLAN. They showed only the default VLAN. (#295)
- A down port shows the speed it last ran at, such as `- (was 10G)`, and the speed that its interface name rates it at, such as `10G port` for `TenGigabitEthernet1/0/1`, on device pages, **All ports**, and snapshots, where idle ports collapse into one row only if these speeds match too. A down port showed only `-`, so you couldn't tell a 10G port from a 1G port when you looked for a place to move a cable. patchbay keeps the last speed it saw a port run at, and LibreNMS fills it in for a port that went down before patchbay saw it up. The rated speed comes only from LibreNMS's interface description (`ifDescr`) or the port name, and says nothing of the module or cable in the port. A name that doesn't clearly state a speed, such as a label you chose or a model number, shows none. The MCP `device` tool has both as `last_speed_bps` and `rated_speed_bps`. A LibreNMS that refuses the extra columns works as before. (#298)

### Changed
- A snapshot shows three or more consecutive ports that aren't up, match in every column but name and MAC address, and have no description, cable, endpoint, or open alert, as one row, such as `1/0/6–1/0/23 (18)`, so the port that differs is easy to find. A cable that the link-down alert still remembers keeps its port on a row of its own. Ports are listed in their natural order, 1/0/9 before 1/0/10. The live pages still show a row for each port. (#296)
- Several symbols are easier to read at their real size. A wired host is a plain network jack, an unmanaged switch is a box with ports instead of the arrows of a managed switch, and the dot of an access point is centered. In the navigation rail, **Drift**, **Ops**, **Routed**, and **Settings** have new symbols. **Topology** shows the symbols of wired hosts and unmanaged switches at full strength. (#288)

### Fixed
- Oxidized: on a FastIron switch, a port with `dual-mode N` shows VLAN N untagged, as the switch sends it. It showed VLAN N tagged and VLAN 1 untagged. (#295)
- The top bar shows when patchbay last polled, such as "polled 2 min ago". It said "last polled 1 h ago" when one source had failed for an hour, because that number was the age of the oldest source's data, so a poller that kept working looked dead. When a source is stale, the top bar also says how many sources are stale and how old the oldest data is, such as "1 source stale (oldest 1 h)", and links to **Ops**. The poll time turns the warning color only when the poll itself is overdue: after 15 minutes, or two poll intervals if `PATCHBAY_POLL_INTERVAL` is longer. It keeps following the poller while auto-refresh is off. (#290)
- LibreNMS 26.11.0 and later: patchbay reads the VLAN of each entry in a switch's MAC table again. LibreNMS renamed the field, so **Routed** could leave out a host on a trunk port or show it on the wrong network, and the MCP `find` tool showed no VLAN for the entry. Older versions of LibreNMS still work. (#275)
- A host that you move to another VLAN leaves the old one about three days after LibreNMS first sees it in the new one. LibreNMS keeps old MAC table entries, for 10 days by default, and patchbay read them all as current, so **Routed** could show the host on both networks. If a host uses several VLANs, one where LibreNMS hasn't seen it for more than three days can leave **Routed** until LibreNMS sees it there again. (#276)
- Netgear: a port in general mode with default VLAN settings shows VLAN 1, as on the switch. It showed no VLAN. patchbay shows VLAN 1 only where the config makes it certain. It still shows no VLAN if the config doesn't list the port or any VLAN, on a stacking port, and while Auto-Trunk, GVRP, or MVRP can add VLANs to the port. GVRP counts only if the config turns it on for the switch (`set gvrp adminmode`), and MVRP only if the config has `mvrp` for the switch and for the port. (#278, #295)
- Netgear: a private VLAN port shows its primary and secondary VLANs, and settings for a range of ports, such as `interface 1/0/1-1/0/4`, count for each port in the range. (#278)
- vSphere: a physical network port (`vmnic` or `vusb`) or VMkernel adapter (`vmk`) that you remove from an ESXi host leaves patchbay with the next poll. It stayed on the host's device page, its MAC address still counted as the host's, and the address of a VMkernel adapter could still put the host on a network in **Routed**. All ports stay while the host is disconnected or vCenter can't read its network configuration, and a port that another source has reported too, such as LibreNMS, stays. (#279)
- The MCP `find` tool finds an unmanaged switch whose name has capital letters, whether or not your query has them. It found nothing, however you wrote the name. It also marks the MAC table entries of a switch that's down, or that no source has refreshed for 2 hours, with `switch_gone` in `residue`. They're left over from before, and **Routed** already ignores them, but `find` showed them like current ones. (#280)
- A bad poll no longer gives a port an impossible 24-hour peak. When a switch answers one LibreNMS poll with only part of its interface data, its fast ports' speed reads 4294967295 and the next interval's rates can run past the port's speed, such as 11.4 Gbps on a 10G port, so **Topology**, **Routed**, and the MCP `links` and `routed` tools showed a peak at the same moment on every port of the switch, some above 100% such as 156%, for a day. When a port whose speed was real reads 4294967295, patchbay now stores no traffic rate from that poll for any port of the switch, nor from each port's next LibreNMS sample. A port that reads 4294967295 on every poll keeps its rates. With a LibreNMS too old to send each port's poll time, patchbay can drop only its first read of the next sample. patchbay also stores no traffic rate from LibreNMS or UniFi that is more than 10% above the port's speed, and no error rate or inbound discard rate above the most frames a second the port can carry, so such a reading raises no port canary. The peak ignores rates more than 10% above the port's speed that patchbay stored before this release. Current and peak utilization never show above 100%: a saturated port, or a WAN that you set a provisioned rate for, shows 100%. (#302)
- **Routed** uses the MAC address in a phpIPAM record whatever its format, such as `02-00-00-00-00-01`, `0200.0000.0001`, or `020000000001`. With any format but colons, a host that only a switch's MAC table shows was counted as an unnamed MAC address, or was missing. patchbay now shows these MAC addresses with colons everywhere. (#281)
- Oxidized: if Oxidized knows a switch by an alias (**Same device, different name**), a port that you move to another VLAN shows only the new VLAN, and a mirror port that you remove leaves patchbay with the next poll. The old VLAN stayed next to the new one, and the mirror port stayed. On a FastIron switch, the ports in the default VLAN show it too. If Oxidized has two nodes for one device, patchbay keeps what both report, also while the backup of one of them fails. (#284)
- Oxidized: the port VLANs and mirror ports from a switch's config leave patchbay when you remove the switch from Oxidized, and they leave a device that an incorrect alias gave them to when you correct the alias. They stayed for good. (#284)
- **Topology** lets no VLAN pass on a Netgear port that carries none: a routed port or a member of a routed LAG, if routing is on for the switch, or a trunk that allows no VLAN. patchbay couldn't tell such a port from one whose VLANs it doesn't know, so the link showed VLANs that it doesn't carry, and so did the device at the other end. If the port at the other end of a routed port is untagged in a VLAN, the link shows that VLAN. Any VLANs that you set for either port yourself still count. Device pages, **All ports**, and the MCP `device` and `links` tools show `routed`, or a trunk with no VLANs. VLAN settings left over on a routed port no longer show. In the MCP `links` tool, `vlans` is an empty list on a link with such a port, and null still means unknown. (#285)
- vSphere: if vCenter knows a host by an alias (**Same device, different name**), the cable of a physical network port that you remove from the host leaves the map with the next poll, and so do the host's cables if you remove the host from vCenter. They could stay for up to 24 hours. (#286)
- vSphere: a hypervisor cable that you move to another switch port shows on **Topology**, with the name of the host's port, from the first poll in which ESXi reports the new switch port over CDP or LLDP. The old cable leaves the map, and an alert that it raised clears. Once LibreNMS no longer reports the old neighbor, the old cable raises no link-down alert later either, even if ESXi stops reporting the new port. Before, the map kept the old cable for hours, because LibreNMS reports the old neighbor until its next discovery and patchbay kept it for 2 hours after that. Meanwhile the new switch port showed a cable to an unknown port (`?`) on the host, and the old cable raised a link-down alert. This applies only while the old switch port is down. If something without LLDP comes up in that port while LibreNMS still reports the host there, the old cable comes back until LibreNMS's next discovery. A host that's down keeps its cables, and a cable that goes down while ESXi reports no other switch port still raises an alert. (#291)

## [0.32.0] — 2026-12-08

### Changed
- **Ops** no longer repeats what's on **Settings**. It keeps the poll and rediscovery buttons, the last poll, the poll time of each source, the warnings, and the values that only your env file sets. Your data sources and the settings you can change in patchbay are on **Settings**. With sign-in off, **Settings** also names a source that patchbay polls but can't list, and says why. (#262)
- In the navigation rail, **Settings** comes after **Ops**. The **Collapse** button at the bottom is gone: use the arrow at the top. (#263)

### Fixed
- OPNsense: a gateway that goes down raises an alert whatever language the firewall is set to. patchbay recognized only the English status. (#254)
- **Routed**: the drop-downs in the **Load** and **Protocol** views match the rest of the toolbar, as they do on **Topology**. (#267)
- **Routed** shows a VM adapter that has no known IP address and is on an untagged port group. It shows on the VLAN that your switches learn its MAC address in. Before, the adapter was missing, so a VM with two adapters could show on only one of its networks. An adapter stays out while it's disconnected, or while switches learn its MAC address in different VLANs. (#265)
- **Routed** no longer places a host by a leftover entry in a switch's MAC table: one on a port that's down, or from a switch that's down or that no source has refreshed for 2 hours. A host that you had moved could show on its old network too. If only a switch's MAC table shows a host, the host leaves **Routed** while that switch is down. If the switch doesn't report the VLAN of an entry, and the port is untagged in more than one VLAN, the entry places nothing: patchbay used to pick one of them. (#272)
- vSphere: a network adapter that you remove from a VM leaves patchbay with the next poll. It stayed on the VM's device page, and its MAC address still counted as the VM's. (#273)
- The names of VMs link to their device pages on **Overview**, on **All guests**, and on the hypervisor's page. (#261)
- Netgear: a port shows the VLANs of the mode it's in. The switch keeps a port's access, trunk, and general settings side by side, and patchbay mixed them. For example, an access port that you had moved to another VLAN could still show the old one. An access port on the default VLAN, which showed no VLAN, shows VLAN 1. (#259)
- Netgear: more VLAN settings show as the switch applies them. A trunk that doesn't allow its native VLAN shows no untagged VLAN, because the switch discards untagged frames there. `except`, `remove`, and empty lists of allowed VLANs are read correctly. A port that's excluded from VLAN 1 doesn't show it. A member of a LAG shows the LAG's VLANs instead of its own. (#266)
- An unmanaged switch has the same status everywhere. While the port that feeds it is down, or that port's switch is down or stale, its status is unknown on its device page, in snapshots, in the MCP `device` and `find` tools, and in `patchbay show devices`, as it already was on **Topology** and in the MCP `links` tool. They showed it as up, and the MCP tools as just seen. This raises no alert, and the counts on **Overview** still leave unmanaged switches out. (#256)
- The MCP `device` tool no longer says that the port status of a down device is as old as the device's `last_seen`. It can be older, because a source can still report the device while it's down. (#256)
- The MCP `find` tool finds a host by its DHCP hostname and by IPAM's name for its address, also when the host has only one IP address and patchbay shows another name for it, such as its alias in UniFi. If only IPAM has the name, a note in the answer says so. An outdated name in IPAM doesn't join two hosts: if the name belongs to another device or MAC address, it doesn't count. The same goes for a DHCP hostname that's a device's name, for example on a VM cloned from that device, if patchbay shows the VM under another name. (#257)
- If patchbay shows a host under a device's name, and neither its MAC address nor its IP address is known to be the device's, a note in the MCP `find` tool says that only the hostname links the two. The host can be another port of the device or a cloned VM, and the answer still has the device's cables. (#257)
- If no source names a MAC address, patchbay shows IPAM's name for it. If a device or another MAC address has that name too, the MCP `find` tool still shows the cables under the name, because the MAC address can be a second port of the same host. A note now says that only IPAM links the two, and that the cables can be another host's. (#257)
- For a host with several IP addresses, the MCP `find` tool shows only the cables, IPAM records, and map labels under the name that patchbay shows for the host, or under the name you searched for. It also showed those under the names of the host's other addresses, which can be another host's. (#257)
- For an IP address that only IPAM records, such as one on an isolated VLAN, the MCP `find` tool looks for the MAC address in the IPAM record. It shows the device or the switch port where patchbay sees that MAC address, and a note says that the link between the two comes from IPAM. It used to say that no source had observed the address, and stopped there. The same goes for a hostname that only IPAM records. (#257)
- The MCP `find` tool no longer lists a host on the maps for an address only because IPAM has an outdated name for that address. (#257)
- A name that you enter with its domain under **Same device, different name**, such as `nas1-st.example.net` for `nas1`, also works without the domain. **Routed**, **Topology**, the device page, and the MCP `find` and `device` tools all read it the same way. **Routed** ignored such a name, and `find nas1-st` didn't find the host. The short name also works in the cables, components, unmanaged switches, and VLAN filters that you enter. Only the full name counts if the short name can be another host's: a device has it, a source or IPAM has it in another domain or on another MAC address than the full name, or you entered it in two domains for different devices. (#257)

## [0.31.0] — 2026-12-07

### Changed
- patchbay no longer asks vCenter to compress its answers, so that it can limit their size. If a proxy in front of vCenter compresses them anyway, the poll fails and says so: turn off compression there. (#237)

### Fixed
- A data source that answers very slowly, or with far too much data, no longer holds up the polls of the other sources or sends without a limit. During a poll, each answer must be complete within 60 seconds, each source must finish within 10 minutes, and an answer can have at most 50 MB, uncompressed, or 20 MB from vCenter. All of a source's answers together can have at most 100 MB. A source over a limit fails with a message that says which one, such as `[fail] oxidized: no complete answer within 60 seconds`. It keeps the data from its last good poll, and the poll goes on with the next source. Before, only the wait for the next piece of data had a limit. (#237)
- **Configs**, graphs, snapshots, and the MCP config tools have limits for a whole answer too: 5 to 30 seconds, and 10 MB. While several pages wait for a slow source, `/healthz` and the other pages still answer. (#237)
- UniFi: a U7 Pro Wall shows under its own name, not as an AC In-Wall Pro. A U7 Pro XG and a USW-Pro-XG-10-PoE had wrong names too. (#245)
- A gateway that your firewall doesn't monitor no longer shows as "Online" or "up". **Overview**, the maps, snapshots, and the MCP `routed` tool say "not monitored", with a gray dot on **Overview** and **Topology**. OPNsense and pfSense report such a gateway as online without checking it. It raises no gateway alert, as before, and the checks on **Alerts** no longer count it under "gateways up". To get alerts for it, turn on monitoring in the firewall; see [Notifications](docs/deployment.md#8-notifications). (#243)
- A gateway without a loss, delay, or address no longer shows `~`, "none", or "None" for it. On **Topology**, a pfSense WAN gateway without an address no longer drops out, which gave its provider the next gateway's status. (#243)
- A gateway that you mark as down in OPNsense shows as "forced down", with a red dot. It had an amber dot, and the checks on **Alerts** counted it under "gateways up". It raises no alert, because someone did that on purpose. A gateway that you mark as down in pfSense shows the same way, unless its monitoring is off, and no longer raises a critical alert. (#243)
- **Topology** no longer hides an internet provider whose gateway is down while **hide offline & unlinked** is on, as it is by default. (#243)
- The MCP `links` tool gives the status of the port at each end of a cable. A cable whose port was down looked like one whose speed is unknown. On **Topology**, the cable, its tooltip, and the details of the devices at its ends now say `down`. (#244)
- An unmanaged switch is no longer up, and just seen, on **Topology** and in the MCP `links` tool while the port that feeds it is down, or while that port's switch is down or stale. Its status is now unknown, as for the hosts behind it. (#244)
- When a MAC address holds several IP addresses, the MCP `find` tool gives each one the hostname recorded for it: its DHCP hostname, or else IPAM's name for it. It gave them all the MAC address's hostname, which only an address with no name of its own still gets. A search for one of these hostnames still finds all the addresses, unless the name comes only from IPAM and belongs to another host. (#242)
- The MCP `find` tool finds a host by its other names when the host isn't a device, such as a NAS that patchbay knows only from ARP or DHCP. For an address that only IPAM records, it says which host the address belongs to if the maps draw that host. (#241)
- The MCP `find` tool knows the names of internet providers and VPN tunnels that `links` returns. It says what the name is, and which maps draw it. It used to answer that nothing matched. (#246)

## [0.30.0] — 2026-12-06

### Changed
- **Breaking:** You now change your data sources, the settings that describe your network, and how patchbay behaves on the new **Settings** page. That covers the address, credential, and certificate check of each data source, cables, other names for a device, unmanaged switches, management controllers, internet connections, lines slower than their port, trunks that carry only some VLANs, patch panels, the order of the **Routed** map, snapshot times and retention, config retention, LibreNMS discards, and the poll interval. patchbay's database owns them. Before, a setting in the env file was read-only in the web UI, and the web UI kept the value it started with while the poller read the file again. Now both services use a change from the next poll, with no restart. Paths, sign-in, HTTPS, and the MCP variables stay in the env file. So do your data sources while sign-in is off, because anyone who can open patchbay could change them. (#229)

  **Upgrade notes:**

  - **Back up the database and the env file first.** To go back to 0.29.0, restore both with the 0.29.0 image. 0.29.0 doesn't support a database that 0.30.0 has upgraded.
  - **The first start imports your settings.** patchbay copies the values in effect from the env file and **Ops** into the database once, so your maps don't change. It skips malformed entries, as before. **Settings** lists them until you dismiss them.
  - **If sign-in is off,** your data sources stay in the env file and work as before, and **Settings** shows them read-only. To edit them there, turn on sign-in, or set `PATCHBAY_OPEN_SOURCE_EDITING=on` to let everyone who can open patchbay edit them, and restart both services. That start moves them to the database.
  - **If sign-in is on,** the first start moves your data sources and their credentials to the database, for good, and polling continues. If one of them can't be moved, they all stay in the env file and work as before, and **Settings** says what to do. After the move, the source lines in the env file no longer do anything, except that `patchbay settings import` takes credentials from them. Delete them after the first start, so the credentials don't stay in a text file. To change a source later, use **Settings**. If you turn sign-in off later, patchbay still polls the sources in the database, read-only.
  - **If a script rotates a source's credential in the env file** and sign-in is on, have it run `patchbay settings import` in the container instead, with the new credential in the command's environment. The settings file must list the source. See "Import and export from the command line" in `docs/configuration.md`.
  - **Copy the key file after the first start.** patchbay creates `patchbay.key` beside the database, or at `PATCHBAY_KEY_FILE`, and encrypts credentials and webhook URLs with it. `patchbay backup` doesn't copy it. Keep the copy apart from the database backups. Without it, you'd enter the credentials and webhook URLs again.
  - **Old copies still have your webhook URLs as plain text.** The first start encrypts them in the database and rewrites the file once, so that no deleted text stays in it; that can take a few seconds on a large database, and needs about as much free disk space as the file. patchbay can't change earlier backups, snapshots of the disk, or disk blocks that the file used before. Delete the backups you don't need, or replace the URLs.
  - **Editing the variables of the other settings in the env file no longer does anything,** with sign-in on or off. Change them on **Settings** instead. After the first start has imported them, you can delete the lines. patchbay never edits the env file; **Settings** and the startup log list the lines that no longer do anything.
  - **If a script edits the variables of those settings, change it.** Run `patchbay settings export /data/settings.toml` once in the `patchbay` container to get a settings file, which is `data/settings.toml` on the host. Have your script edit that file, and run `patchbay settings import` in the container after each edit. Outside a container, export to `settings.toml` in the folder that holds the database. The import makes the settings match the whole file, removals included; `--dry-run` shows the differences first. See "The settings file" in `docs/configuration.md`.
  - **If your compose file sets any of those variables under `environment:`,** such as `PATCHBAY_POLL_INTERVAL`, keep them there, the same for both services, for the first start. The example compose files no longer pass `PATCHBAY_POLL_INTERVAL`, so if you switch to the new file before you upgrade, set **Time between polls** on **Settings** afterward.
  - **If you write a settings file before you upgrade,** a mistake in it stops patchbay from importing settings and polling until you fix the file. **Settings** and the log say what's wrong.
  - **Keep backing up the database.** It's now the only copy of these settings unless you export them, and an export has no credentials.
- **Ops** no longer edits settings. It keeps the poll buttons, the poll results, and the configuration patchbay is running on, which lists each setting by its name on **Settings** and links to it there. (#229)
- patchbay no longer copies the built-in sources' variables, such as `LIBRENMS_URL`, from the env file into the process environment. A collector you installed yourself that reads one of them with `os.environ` must read it from `settings` instead. Its own variables work as before. (#229)
- patchbay no longer polls while it can't read its settings from the database. It used to poll without the settings saved on **Ops**. `/healthz` reports the poller stale if this lasts for three poll intervals. (#229)
- On **Topology**, switching the view, or choosing a VLAN or the 24-hour peak, keeps your zoom and pan. It used to re-fit the map. Resizing the window or the side rail keeps them too; a map you haven't zoomed or panned still re-fits. (#231)

### Fixed
- **Topology** and **Routed** now fit the window: the map takes the height that the header, toolbar, and legend leave. The map always took 72% of the window's height, so the end of the legend on **Topology**, or the bottom of the map on **Routed**, could fall below the window's edge. The map keeps its size when you switch views, although each view has its own legend. The legends are also more compact. In a window too short for a usable map, the page scrolls. Pinned devices stay where you put them. (#231)
- An unmanaged switch that you added, with or without a name, now has the devices that patchbay knows behind it on the maps, as one that patchbay infers does. Before, they had no cable to it, or one straight to the port. When you named a switch that patchbay had inferred, it lost its links to known devices for good, and its pinned place on the map. patchbay doesn't assume that VLANs pass through an unmanaged switch, so a hypervisor behind one, or a managed switch that doesn't report its VLANs, no longer shows the assumed ones. (#229)
- When you name, rename, or delete an unmanaged switch, the hosts behind it keep their names and addresses. They lost them until the next poll. (#229)

### Added
- The **Settings** page. You add, edit, and delete each cable, name, and so on as its own entry, with no syntax or variable names to learn. Device and port inputs suggest what patchbay has discovered, and still accept any other name; the page marks one that patchbay hasn't discovered. Each entry can have a note. You can reorder the settings where the order matters. If an entry is malformed, or someone else changed it after you opened the page, patchbay saves nothing, says why, and keeps what you typed. (#229)
- **Data sources** on **Settings**: add, edit, and remove LibreNMS, Oxidized, phpIPAM, UniFi, OPNsense, pfSense, and vSphere, and give each its own certificate check. **Test connection** tries what you typed without saving it, and says what went wrong. patchbay never shows a saved credential again. To change a source's address, or weaken its certificate check, you enter the credential again, so nobody can have patchbay send it to another server. (#229)
- A settings file. Put a `settings.toml` beside the database, or set `PATCHBAY_SETTINGS_FILE`, and a new install starts with the settings in it. Each alias, cable, and so on is its own entry and can have a note. After the first start, **Settings** shows how the file differs from the settings in use, and you select the entries to import. `patchbay settings import` applies the whole file, and `patchbay settings export` and the export on **Settings** write one, always without credentials. (#229)
- **Recent changes** on **Settings** lists each change to a setting: when, who, and the old and new values. (#229)
- Shortcuts from the place where you notice a problem to the setting that fixes it. The link opens **Settings** with the device, port, or network already filled in, and nothing is saved until you press **Save**. Then a link takes you back to the page you came from. An offline snapshot has no shortcuts. (#229)
  - On a device's page, click a port to add a cable or an unmanaged switch, or to set the line's real speed. **Same device as…** beside a neighbor that isn't a device says which device it is, and **add another name** at the top does the same from the device's side.
  - On **Topology**, select an unmanaged switch to name it, a wired host to say which device it is, or the internet to add your provider. In the **VLAN** view, you can limit the VLANs of a trunk that patchbay had to guess, and in the **Load** view, set the real speed of an internet line.
  - On **Routed**, click a network to set its place in the order, or to say which device one of its hosts is.
  - Where a page shows something you added, such as a cable or an unmanaged switch, a link opens its entry. An alert about a cable you added has one too.

### Security
- patchbay encrypts alert webhook URLs in its database, with a key in a separate file. They were stored as plain text. The credentials of data sources that you save on **Settings** are encrypted with it too. (#229)
- **Configs** no longer shows the password in `OXIDIZED_URL` when Oxidized is unreachable and the password has a quotation mark, an apostrophe, or an angle bracket in it. (#229)
- A graph that patchbay fetches from LibreNMS can't run a script when you open its address in a browser tab. An SVG image from a compromised LibreNMS could. (#229)

## [0.29.0] — 2026-12-06

### Changed
- patchbay now stores each timestamped snapshot, nightly, on-demand, or alert, in a folder named for the year in its file name, in both `PATCHBAY_SNAPSHOT_DIR` and `PATCHBAY_SNAPSHOT_DELIVER_DIR`, for example `2026/patchbay-20261206-033000.html`. A sync target that keeps every snapshot no longer piles thousands of files into one folder. `patchbay-latest.html` stays at the top level, so anything that points at it doesn't change. Pruning judges every year folder as one set, so the tiers and the alert count keep the same files as before, and a year folder that pruning empties is removed. `/snapshots` lists, serves, and deletes files in every year folder at the same `/snapshots/<file name>` URLs. Local year folders are owner-only (700); delivered ones are readable by other users (755). [deployment.md](docs/deployment.md#snapshot-layout) describes the layout. **Upgrade notes:** the first snapshot after you upgrade moves the existing timestamped snapshots at the top level of both directories into their year folders. The move is a rename, so it is instant and keeps every file. A file whose year folder already holds that name stays where it is, as do `patchbay-latest.html` and any file that isn't a timestamped snapshot. A file that can't be moved logs a warning and is tried again at the next snapshot. A sync client that mirrors deletions sees the move as each file deleted and added again. A sync target set never to delete, such as a cloud folder that only adds, keeps its old top-level copies until you remove them by hand. (#222)

### Fixed
- On **Routed**, the internet uplink's lane now connects to the router that uses it. The router's box spanned only the networks the router routes, so when the uplink's lane fell outside them, the lane ended in empty space, and the dashed line to the internet cloud started in empty space on the other side. The box now extends across the uplink's lane, with a dot where they meet; hover over the dot for the exit interface. This holds in both layouts, in the snapshot, for a router drawn inside the virtualization box, and for several routers that each hold a default route. The uplink still isn't one of the networks the router routes, so the **N networks** count, the gateways, and the MCP `routed` tool's answer don't change. Routers on adjacent lanes now stand in separate columns, because their boxes overlapped in the horizontal layout. (#227)
- The OPNsense and pfSense collectors no longer delete a type of VPN tunnel when that type's listing answers with something other than a list, such as after an API change or with a 200 error envelope. That covers OPNsense's WireGuard, OpenVPN, and IPsec listings and pfSense's OpenVPN and IPsec ones. They keep that type's last good tunnels, and the poll summary names the listing. Before, the listing deleted that type's tunnels until the next good poll. A listing that answers empty still removes them: OPNsense answers an empty list when that VPN service is off. (#220)
- Pages and the MCP `find` tool now show an address's current IPAM name after you rename it in IPAM. The phpIPAM collector lends IPAM's hostname to an endpoint that no source names, but it lent the name only once and kept it, so a rename or removal in IPAM, or a move to an address IPAM names differently, never reached the endpoint. Now each phpIPAM poll lends every such name afresh. A name a source reports, such as a DHCP hostname or a controller alias, still takes precedence over IPAM's. **Upgrade notes:** patchbay can't tell which existing names IPAM lent, so the first start after you upgrade treats every name on an endpoint that IPAM documents with a name as lent. The first phpIPAM poll replaces each one with IPAM's current name; a source that reports its own name for the endpoint restores it the next time it reports the endpoint. A name lent before you upgrade from an IPAM record that no longer has a name, or to an endpoint that has since moved to an address and MAC IPAM doesn't document, stays until a source names the endpoint or the endpoint ages out. (#215)

## [0.28.0] — 2026-12-06

### Changed
- **Topology** and **Routed** render faster. Their 24-hour peak read every retained sample, a week of them, to answer a question about one day; it now reads each port's last day from an index that holds the rates. On a synthetic site of 40 switches with a week of samples, **Topology** renders in about a quarter of the time it took, and **Routed** in about half. **Upgrade notes:** the first start after you upgrade builds the new index and drops the one it replaces. On a large site, with millions of samples, that takes several seconds, during which pages and the MCP tools may answer that the database is busy. (#208)
- The MCP `find` tool answers about three times faster when it finds something. To say which maps draw the subject, it built both maps in full, including their 24-hour peaks, which don't change what either map draws; it now skips the peaks. (#208)
- **VLANs** renders faster. It parsed every endpoint and IPAM address once per subnet, twice; it now parses each once. (#208)
- patchbay now keeps an hour of raw API payloads instead of a week, plus the newest payload of each source's listing for up to a week. The payloads are a debugging aid that nothing read past the newest, and a week of them made up nearly all of a database's size. **Upgrade notes:** the first poll after you upgrade deletes the older payloads. If you read the `raw_payloads` table to debug a collector, the last hour's payloads and the newest of each listing are what remain. The database file doesn't shrink on its own: SQLite reuses the freed space, so the file stops growing. To return the space to the disk, stop patchbay, run `VACUUM` on the database with the `sqlite3` shell, and start patchbay again. (#208)
- Each poll's normalize pass is faster: an index on the endpoints table's switch and port lets it withdraw a port's placements without reading the whole table. On a synthetic site of 40 switches and 8,000 endpoints, the pass takes about a third of the time it did. The topology map also counts each access point's clients in one query instead of one per access point. (#208)
- The test suite is sturdier. Two concurrency tests that a regression would have hung now fail within seconds, the last linearity test with a fixed time budget now times the call against itself on a quarter of the input, and the real-process `poller` test no longer polls a source whose variables are exported in your shell. New tests cover the `patchbay web` refusals, the guard that keeps `patchbay demo` off a polled database, `patchbay show`, a failed snapshot delivery, and the OPNsense ARP table and lease paging. (#209)
- A new test enforces patchbay's read-only rule. Each built-in collector must send only GET requests to the paths on its list, except UniFi's session login. A request that a fake never reaches is caught too: each new call of a write method, and each new import of a module that opens connections or runs programs, fails the test until it's listed with a reason. The vSphere collector may call only read methods. The rule is now also stated in the collector contract, `docs/collectors.md`, and in `AGENTS.md`. (#209)

### Removed
- `PATCHBAY_EXPECT` and its import on **Ops**. patchbay has ignored the variable since 0.24.0, when silences replaced it (#69), but **Ops** still listed it under **Declarations**, which suggested it still worked. **Ops** no longer shows it, and the **import as silences** action is gone. Silences you imported from it stay as ordinary silences on **Alerts > Silences**. **Upgrade notes:** if you never imported its entries, import them on **Ops** before you upgrade, or add them afterward as silences on **Alerts > Silences**. If you still set the variable, in your env file or the container's environment, `patchbay web` logs one line at startup saying it's no longer supported, and otherwise ignores it; remove it. A value you saved on **Ops** is deleted from the database. (#199)

### Fixed
- A firewall port with no cable, as OPNsense reports it, now reads as down. OPNsense gives such a port the status `no carrier`, which patchbay stored as given, so the port was neither up nor down: the `link-down` alert and the cable memory behind it never saw the cable go. pfSense ports already mapped `no carrier` to down. (#209)
- A data source that stops answering no longer raises a critical `device-down` alert for every device it reports. Two hours into an outage, each of those devices read as not reported, so one LibreNMS, UniFi, or vCenter outage paged once per switch, AP, or host, each alert blaming the device. Now, while a device's own source is stale, the alert engine holds the device's `device-down` alert, and the source's `stale-source` alert pages once for the outage. That alert rises to critical and names the devices it holds, for example "stale source: librenms (2 h), holding sw1, sw2". A firewall that is its own only source, and dies, therefore still pages critical. **Alerts** and the **Overview** still list each held device, tagged "held: <source> is stale". The hold applies only while the `stale-source` alert can page. If you disable that rule, silence it, route it to **none**, or pin its severity below critical, each device alerts on its own as before. A device isn't held if its source last reported it down, or if the source had already stopped reporting it before the outage. An alert that was already open when the source went stale stays open. When the source answers again, a device it still doesn't report raises its alert. (#202)
- **Drift**, the MCP `drift` tool, and the `ipam-drift` alert no longer blame a Wi-Fi bridge for the addresses of the devices behind it. Such a bridge, a speaker mesh for example, translates MACs: the firewall's ARP table shows the bridge's MAC at every address behind it, the DHCP leases carry each device's own MAC, and the wireless controller reports the bridge at whichever of those addresses it snooped last. patchbay kept one address per MAC from whichever source wrote last, so drift reported a MAC conflict at a correctly documented address and listed the bridge's own address as documented but quiet. patchbay now records every address each source sees a MAC at, and drift judges each address by its current holder: a DHCP lease or static mapping outranks an ARP entry, which outranks the wireless controller's client address. A sighting older than the address's newest one by more than 15 minutes still counts as a previous holder. Until the first poll after you upgrade, drift reads the stored endpoints as before. (#198)
- **Drift**, the MCP `drift` tool, and the `ipam-drift` alert now compare IPAM's hostname with the device's DHCP hostname: the one its active lease reports, then the one its static mapping sets, then the wireless controller's DHCP hostname field. Drift compared the hostname on the device's endpoint row, which can be the wireless controller's alias for the device, a reverse-DNS name from the firewall's ARP table, or a name IPAM itself lent to the endpoint earlier. So a device whose MAC matched IPAM's read as a hostname conflict when IPAM held the name the device sends, such as a thermostat that sends its room name, while the controller showed an alias you set; and after you renamed a record in IPAM, drift reported the old name it had lent as the live one. An address whose holder has no DHCP hostname gets no hostname comparison. A hostname conflict's `live` value is now the DHCP hostname. Pages and the MCP `find` tool still show the alias as the device's name. Until the first poll after you upgrade, no address has a reported hostname, so drift shows no hostname conflicts. (#205)
- A malformed session cookie, such as one whose signature isn't ASCII, now reads as no session, so the page sends you to sign in. Before, every page, the sign-in page included, returned a server error until you cleared the cookie. A sign-in form or an alert rule form whose body isn't UTF-8 now reads as a wrong password or a bad value instead of a server error. (#204)
- The **Device** page and the MCP `device` tool now find a device by a name that differs only in case, surrounding spaces, or a DNS domain, and by an alias in another case, as `find` does. Before, `device` answered `found: false` for `FW1`, `fw1 `, or `fw1.example.net`, and the page answered 404. The page now redirects such a name to the device's own page, and the tool sets `alias_of`. (#203)
- The **Topology** map's load view, the **Routed** view, and the MCP `links`, `routed`, and `device` tools no longer present a down or stale device's last port rates as current. A device that is down, or that no source has refreshed for 2 hours, now gives no current utilization or rate, and the **Device** page and the `device` tool show its temperature only while it's up and not stale. A cable whose other end still reports shows that end's reading. The 24-hour peaks are unchanged. The `links` tool also gives each end's status and how many minutes ago it was seen. (#203)
- A wired host on the **Topology** map, in the snapshot, and in the MCP `links` tool now shows as up only while a source still sees it on a port of a switch that is up and reporting, and the port isn't down, or while a cable you declared to it lands on such a port. A host behind an unmanaged switch goes by the port that feeds that switch. Otherwise it shows as unknown. Before, every wired host showed as up, even one whose port had been down for days. The map's detail panel and the `links` tool now also say how long ago a source last saw it. (#203)
- A cable you declare to a wired host in `PATCHBAY_LINKS` now shows as declared: a solid line on the **Topology** map, and `declared` in the MCP `links` tool. Before, it showed as a dashed MAC-table guess, `fdb-host`. The `links` tool also names a VPN tunnel end by the tunnel's name, as the map labels it, instead of an internal id that starts with `vpn:`. (#203)
- The MCP `find` tool's `stale` flag no longer answers false when patchbay can't tell. For a source with no successful collection on record, patchbay judges the flag against the start of the last complete poll, which stops moving while any collector keeps failing, so an endpoint last seen two days ago read `stale: false`. Now, after a partial or failed poll, an endpoint seen since that start reads null; one older than it still reads true. (#203)
- The **Routed** view and the MCP `routed` tool no longer count one host as single-homed on two networks. A host whose MAC never fuses by hostname, such as a randomized MAC, counted on the network its address is on and again on the VLAN of a switch port that learned it. It now counts once, on its address's network. (#203)
- The MCP `config_changes` tool now logs, at debug level, what kind of error stopped it counting Oxidized lines, never the URL it tried. Before, it dropped the error. (#203)
- The **Poll** button on **Ops** now runs the same poll cycle as `patchbay poll`. It normalized the model only after every source had collected, so during a manual poll, pages and MCP tools could read half-normalized data, such as two parallel cables for one link. (#206)
- A poll whose commit outwaits SQLite's busy timeout, behind a long read such as a backup on slow storage, now fails only that source. `patchbay poll` used to stop at that commit and skip the remaining sources, alerting, and the poll record. A poll now waits up to 15 seconds for a lock instead of 5. While a poll's commit waits, pages answer that the database is busy, so the wait stays short. (#206)
- A running poll that can't renew its lease because the database is busy now tries again after 5 seconds instead of at the next minute's renewal. Two missed renewals could let the lease lapse while the poll still ran, so a second poll could start alongside it. A renewal that finds another poll holding the lease now logs a warning. (#206)
- `/healthz` no longer answers `503 stale` while a poll writes. A read that timed out behind a poll's commit counted as never polled, which reads as stale once the web service has run for three poll intervals. When the database is busy, `/healthz` now answers from the last poll time it read. (#206)
- The LibreNMS collector no longer fails the whole collection when one device's ports request fails, such as a timeout on one switch. That failure took every LibreNMS device stale, and after 2 hours their LLDP links expired. Now the collector skips that device, keeps its interfaces, rates, and FDB rows from the last good poll, refreshes the rest, and names the device and the error in the poll summary. The poll still fails when LibreNMS stops answering: when a ports request can't connect, when 3 ports requests fail in a row, or when no device with ports answers. (#207)
- The LibreNMS collector now fails the poll when LibreNMS's API answers 404 without LibreNMS's own error envelope, such as a reverse proxy's 404 page during maintenance. It read every such 404 as an empty answer, so the poll reported 0 devices and the source stayed fresh. LibreNMS's own 404 for an empty listing, such as no LLDP links or a device with no ports, still reads as empty. (#207)
- The LibreNMS collector now fails the poll, with an error that names the listing, when the device listing or the LLDP, VLAN, or FDB listing answers without a list, such as after an API change. It failed on an unrelated error, or read the listing as empty. A device whose ports listing answers that way is skipped like a failed device. (#207)
- The OPNsense and pfSense collectors no longer delete stored routes, port VLANs, gateways, or pfSense's WireGuard tunnels when that listing answers with something other than a list, such as after an API change. They keep the last good rows, and the poll summary names the listing. Before, the listing deleted its rows and added none back. (#207)
- **Ops > rediscover (LibreNMS)** now says why it failed when LibreNMS is unreachable, rejects the token, or answers without a device list. It returned a bare server error, and **Ops** showed a JSON parse error instead. (#207)
- The MCP `find` tool and the **VLANs** page now show every address a MAC holds. patchbay keeps one address per MAC on its endpoint record, so a host at two addresses showed at only one: `find` on the other address said only IPAM records it, and **VLANs** left the address out of its subnet's live count. Since #198, patchbay records every address each source sees a MAC at, and drift reads them; now `find` lists one `endpoints` entry per address the MAC holds, each with the MAC's port and its own source and last-seen time, and **VLANs** counts each address. `find` judges which MAC holds an address as drift does, so a Wi-Fi bridge's MAC that ARP shows at the addresses behind it isn't listed at them. The `find` output keeps its fields. (#208)
- An unmanaged switch behind a switch that patchbay knows only by MAC, such as an unnamed UniFi switch, now shows its feeding port's VLANs on the **Topology** map and in the snapshot, and a wired host behind it now shows as up on the map, in the snapshot, and in the MCP `links` tool while its feeding port is up. When that switch goes down, an unmanaged switch patchbay inferred behind it now stays on the map, as one behind a named switch does. patchbay found the feeding port by splitting the unmanaged switch's name at its first colon, which cut a MAC short; it now reads the port from the switch's link. (#210)

### Security
- patchbay now creates the live database and the snapshots readable by its own user alone. The database and its `-wal` and `-shm` files are mode 600, the snapshot directory is 700, and each snapshot is 600; before, they took the process umask, typically 644 and 755. The database holds the session secret, the redaction key, and alert webhook URLs. `patchbay` and the image's entrypoint now run with umask 077, the image's `/data` is 700, and the quickstarts add `chmod 700 data`. Copies in `PATCHBAY_SNAPSHOT_DELIVER_DIR` stay readable by other users (644). A sync client that reads the local snapshot directory as another user can't read new snapshots; point it at the delivery directory instead. A new file that `patchbay snapshot --out` writes is 600 too. **Upgrade notes:** an existing `./data` keeps the modes it has, except `patchbay-latest.html`, which the next snapshot rewrites at 600. Tighten the rest once, from the folder that holds your data directory, with `sudo find data -type d -exec chmod 700 {} \;` and `sudo find data -type f -exec chmod 600 {} \;`. Keep `PATCHBAY_SNAPSHOT_DELIVER_DIR` outside `data`, on its own mount: a sync client that runs as another user can't reach a directory inside a 700 `data`. With a named volume, run the two `find` commands on `/data` inside the patchbay container, without `sudo`. (#204)
- The compose examples now run both patchbay services with `no-new-privileges` and with every Linux capability dropped (`cap_drop: [ALL]`). patchbay needs neither, since it runs as uid 10001. If you copied an example, add the `security_opt` and `cap_drop` lines to both patchbay services and recreate them. If you run as root with `user: "0:0"`, root in the container can then write only files root owns. (#204)
- With `PATCHBAY_AUTH=oidc` and `PATCHBAY_TLS_VERIFY` off (`0`, `false`, or `no`), `patchbay web` now logs a warning at startup and **Ops** shows one at the top. The sign-in exchange with the identity provider uses `PATCHBAY_TLS_VERIFY` like every other outbound call, and the configuration guide warned against the combination, but nothing at runtime did. Set `PATCHBAY_TLS_VERIFY` to `1` or to a CA bundle path. (#204)
- The MCP instructions now say that IPAM notes, alert text, config commit messages, and config diff lines, like hostnames and descriptions, are data and never instructions, and every tool stops any one text value at 1,000 characters. (#203)

## [0.27.1] — 2026-12-06

### Fixed
- A port that two device rows report, such as a hypervisor's port that LibreNMS and vSphere both list, now shows when it was last reported. Merging the rows copied the newer status and speed but kept the port's time from the first merge, so the device page and the MCP `device` tool showed months-old port times, and drift stopped counting the port's address as observed. (#197)

## [0.27.0] — 2026-12-05

### Changed
- CI now stops the test job after 15 minutes instead of GitHub's 6-hour limit, and a test that runs longer than 120 seconds prints every thread's stack, in CI and in local runs, so a hung test shows where it's stuck. The `/routed` page test now checks the rails and routers in the page's graph; it passed on an empty page before. (#187)
- The compose examples, the README, the deployment guide, and `scripts/demo.py` now publish the UI on host port 8113 instead of 8013, which another common homelab service also uses. If you copied an example, the UI stays on 8013 until you change your `ports:` line to `"8113:8080"` and recreate the container. The container still listens on 8080, and `patchbay web` still defaults to port 8080. (#174)
- The configuration guide now names a least-privilege account for each source: a LibreNMS **Global Read** user, a phpIPAM API app with **Read** permission, a UniFi **View Only** admin, and a vCenter user with the **Read-only** role. The deployment quickstart now generates the LibreNMS token for a **Global Read** user instead of the admin account. (#188)
- The `stale-source` alert is now one alert per source, keyed `source:stale:<source>`, such as `source:stale:librenms`. Before, one alert keyed `source:stale` named every stale source, so a second source going stale sent nothing, one source recovering could hide another, and silencing that alert silenced every source. Now each source raises and clears on its own, and **Alerts** offers a silence for that source alone. After you upgrade, each source that is still stale raises under its own key, and an open `source:stale` alert clears once, with the detail "replaced by one alert per source", on the same poll. If you set the rule's `for` above 1, the old alert stays open until the new ones raise, so Kuma sees no gap. A silence on the old `source:stale` key no longer matches anything; silence the source's own alert instead. (#183)
- Updated dependencies: httpx 0.29.0, pyvmomi 9.1.2, and the uv build image 0.13.10. (#167, #168)
- The docs now match the code: the allowlist and MCP client examples use port 8113, the host port the compose examples publish; `PATCHBAY_ROUTED_ORDER` is documented as env-file only, since `/ops` can't edit it; and the deployment guide says the startup check finds a custom `PATCHBAY_SNAPSHOT_DIR` only when the container's environment sets it, not `data/.env`. (#186)

### Fixed
- **Drift**, the MCP `drift` tool, and the `ipam-drift` alert now judge an address by its newest sighting. An address's previous holder stays on record for up to 7 days after another device takes the address, and drift read the oldest row, so a reassigned address showed no conflict, and once you corrected IPAM, drift reported hostname and MAC conflicts against the departed host until its row aged out. (#185)
- **Drift** and the MCP `drift` tool no longer list an up device's own addresses as documented but quiet. Drift counted only addresses seen in ARP tables, DHCP leases, and wireless clients, so a firewall's interface addresses, such as a documented gateway address, and often a switch's or hypervisor's management address, always appeared there. An address that a device holds as its management or interface address now counts as observed and in sync while the device has reported it within 2 hours and isn't down, even when an endpoint row for the address is older than that. Drift doesn't compare such an address's hostname or MAC with IPAM's. The demo now documents one retired fixed asset, so its **documented, quiet** list still has an entry. (#185)
- A source that keeps failing now stays stale. patchbay judged each source's age from its stored API payloads, which it deletes after 7 days, so on the 7th day a failing source dropped out of the top bar and the MCP `freshness` tool, the Overview said every source was fresh, and its `stale-source` alert cleared as if it had recovered. A configured source that had never succeeded, such as an Oxidized URL that never answered, wasn't listed at all, and a source you removed kept alerting for 7 days. patchbay now records when each source last collected successfully and lists every configured source: one that has never succeeded shows as stale with no age, and the header says how many sources have never collected. A removed source drops out at once. The MCP `freshness` tool also gives each source's `last_success` time; run as `patchbay mcp` with only `PATCHBAY_DB` set, it lists the sources the last poll configured. Until the first poll after you upgrade, a configured Oxidized reads as never collected, because Oxidized stored nothing patchbay could date. The MCP `find` tool now judges an endpoint's `stale` flag against its own source's last successful collection, so another source failing for days no longer makes it read false; it's null while the endpoint's own source is stale. Until a source's first successful poll after you upgrade, its newest stored payload stands in. (#183)
- Config redaction no longer slows down sharply on text with long runs of unclosed XML tags; each run is now scanned once. (#182)
- The MCP `config_changes` tool now gives each Oxidized node's `last_backup` time. Oxidized writes the time a node was last backed up as `2026-12-05 02:12:00 UTC`, and patchbay couldn't parse the `UTC` suffix, so the tool returned null for every Oxidized node. The **Configs** page showed the unparsed text, so it read correctly.
- The MCP `links` tool with `slow_only` now returns every edge the map draws as slow, wired hosts included, such as a TV on a 100M switch port. Before, it returned only edges between infrastructure devices unless you also set `hosts`. `hosts` still controls whether the full list includes wired hosts. The slow-link alert is unchanged: it checks cables only, so a wired host that only a switch MAC table shows can appear in `slow_only` without an alert. (#170)
- **Drift** and the MCP `drift` tool no longer list WAN-side addresses as external. The firewall's own interface addresses, such as its WAN address, and, with OPNsense, the carrier's gateway on the network your default route leaves on appeared there, though IPAM doesn't document them by design. With OPNsense, the **Routed** view and the MCP `routed` tool now show the WAN network's subnet, which patchbay reads from the address and prefix on the firewall's WAN interface; before, the WAN network had no subnet. The carrier's gateway, the default route's next hop, no longer counts as a host on that network. patchbay skips a WAN network that overlaps a documented subnet or another firewall interface's network, such as a wide private prefix behind double NAT. The pfSense collector stores neither routes nor address prefixes, so these WAN-network changes don't apply to it. (#171)
- The MCP `device` tool and the device page now list a virtualized firewall's edge to its hypervisor, the same `virtualized` edge the topology map draws and the `links` tool returns. The hypervisor's answer lists the edge too. Before, the firewall's `links` was empty. (#172)
- The MCP `device` and `find` tools now give `mgmt_ip` only as an IP address. When you configure a firewall collector by hostname, such as `OPNSENSE_HOST=fw1.example.net`, patchbay stores that name as the management address, and the tools returned it in `mgmt_ip`. The name now appears in a new `mgmt_host` field, and `mgmt_ip` is null. Pages still show the name. (#172)
- **Configs** now names the Oxidized devices whose history the **What changed** timeline didn't read in time. The timeline starts no new Oxidized request once 8 seconds have passed, though a request already under way can run past that. The changes of the devices it never reached were missing from it without a word, so the timeline looked complete when it wasn't. The page lists those devices below the timeline as not read in time, apart from the devices whose history couldn't be read; each device's page still has its full history. The MCP `config_changes` tool already lists them in `unread`. (#166)
- When patchbay stores firewall config history for a device and Oxidized also backs it up under the same name, the device's **Configs** page now links the two histories. The page opens the stored history, as before; select **Oxidized backups** to see Oxidized's versions, or add `?src=oxidized` to the URL. Before, Oxidized's versions of such a device couldn't be reached from the page, and the diff links of its Oxidized rows on the **Configs** timeline opened the stored history with nothing selected. A revision ID that the MCP `config_changes` and `config_diff` tools return now opens on the page as `/configs/<device>?v=<revision>` from whichever history holds it; when Oxidized doesn't answer or neither history has the revision, the page says so. Existing links open the same pages as before. (#166)
- The delete buttons on a **Configs** device page and on **Snapshots** now ask their question safely when a device name contains a quote. The question was JavaScript inside the button's form, so a quote in a name could end the string and run the rest of the name as code. The question text is unchanged. (#176)
- A host that moves to a switch port with a cable, one that LLDP reports or that you declare in `PATCHBAY_LINKS`, no longer stays on its old port. Before, while ARP or DHCP still saw the host, the device page listed it on the old port indefinitely, and the topology map could draw an extra cable there. Now, when the switch the host was placed on learns its MAC on another port instead, patchbay withdraws the old placement and keeps the host's address and name. Entries on down and mirror ports don't count. Neither does a switch whose MAC table comes from two sources, such as LibreNMS and UniFi, which can name one port two ways. A switch that no longer lists the MAC at all keeps the old placement for up to 7 days, as before. (#164)
- A database that patchbay creates from now on accepts `ALTER TABLE ... DROP COLUMN` on the last column of every table. With SQLite 3.50, dropping `alert_rules.enabled_at` failed with "incomplete input" on a fresh database, because a comment in the schema text sat between that column and the comma before it. No release drops a column yet, so nothing fails today. Column names, types, and order are unchanged, so your database needs no migration. A database created from 0.23.0 through this release keeps the old schema text, so a future migration that drops or renames a column rebuilds the table instead of using `DROP COLUMN`. (#159)
- The OPNsense collector no longer fails the poll when the firmware version read answers 400 or 404, and a 403 there no longer adds a note. The version comes from `core/firmware/info`, which only **System: Firmware** unlocks, and OPNsense marks that privilege unrestricted: it can install and upgrade packages. A least-privilege key now costs only the firewall's OS version: patchbay clears a version it read earlier rather than let it go stale after an upgrade. (#188)
- The vSphere collector no longer deletes and re-creates a host or VM whose vCenter name differs from its device name, such as a host that vCenter knows by FQDN (`esx1.example.net` for the device `esx1`) or a VM named in different case. Each poll deleted the device and the uplink hints that name its physical NICs, so a hypervisor's uplink port appeared only on polls in which ESXi had just heard CDP or LLDP. A firewall VM that vCenter names in different case also no longer gains `Network adapter N` ports beside the firewall's own interfaces. (#181)
- A cable that LLDP reports with an unknown hypervisor port now keeps the physical NIC that the latest vSphere uplink hint names for the same switch port. Before, the hint was dropped, and the cable's host end showed `?` with no speed or load. A hint for a NIC that has since moved, or that LLDP already places on another port, doesn't name the cable. (#181)
- A link end that names a device in a spelling that no device row ever had, such as an LLDP neighbor `SW1.example.net` for the device `sw1`, now resolves to that device by its canonical name. Addresses and dotted names that aren't domains, such as `ubuntu-22.04`, still stay whole. (#181)
- A failed vCenter connection no longer leaves the process-wide socket timeout at 30 seconds. (#181)
- A generic transport now gets the clear of every alert whose raise it got. patchbay routed a clear by the alert's current severity and route, so a receiver could miss it and show the alert as firing forever: a gateway that went down (critical) and then recovered through packet loss (warning) cleared below a critical-only route, and a route changed while an alert was active sent the clear to the new transport instead. patchbay now records on each alert which transports its raise, escalations, and reminds went to, and sends the clear to exactly those, even when the rule now routes nowhere. For an alert that was already raised when you upgrade, the first poll after the upgrade takes its receivers from the transport its route names, at any severity, and from any notification for it still queued. (#184)
- Disabling a transport no longer discards its queued notifications. A failed notification waiting for the next poll was dropped if the transport was off for that poll. Now a disabled transport keeps its queue, and the clears of alerts it heard about join it; it sends them when you enable it again. A queued raise whose alert has cleared is still dropped, and the queue keeps at most 50 notifications per transport. (#184)
- A transport's own `transport-failing` alert no longer goes to that transport. An Uptime Kuma monitor that came back after three failed pushes was pushed `down` once more, naming its own failure, before it went `up` a poll later. It still goes to its route when the route names a different transport. (#184)

### Security
- The **Configs** pages now show the firewall config history that patchbay stores through the same scrubber as snapshots and the MCP config tools. Capture redacts only secret-bearing XML elements, so a secret that only the scrubber recognizes appeared in plain text on the page to anyone signed in. Every surface now gets config text from one function, for stored and Oxidized history alike, and the pages keep the stored stamps, so a rotated key still reads as a change. The scrubber and the capture rules also recognize more vendor secret forms. Revisions stored before this release are re-redacted under the new capture rules once, the first time patchbay opens the database. (#182)
- The **Configs** pages now scrub Oxidized config text before they show it. A version's text, the running config, and a diff between two versions showed Oxidized text unchanged, so a secret that Oxidized's own filters miss, such as a key format the scrubber knows but the Oxidized model doesn't, appeared in plain text to anyone signed in. The pages now pass that text through the scrubber that snapshots and the MCP `config_diff` tool use, diff the scrubbed texts, and say how many lines or elements they redacted. A diff in which only secret values changed now reads "No differences outside redacted values." Firewall revisions that patchbay stores were already redacted at capture and are unchanged. (#179)
- Alert transports no longer send recorded error detail to receivers. The `snapshot-failed` and `transport-failing` alerts end in the error patchbay recorded, which can name a local snapshot path or quote another receiver's reply, and webhook payloads and Uptime Kuma messages carried that text unchanged. Receivers now get the text the MCP `alerts` tool returns, which ends in "(error detail on the /alerts page)". The **Alerts** page and its history keep the full text. (#165)
- The OPNsense 403 notes and the privilege table in the configuration guide now name the exact privilege that unlocks each endpoint, as OPNsense's own ACL definitions spell it. The config history note named **System: Configuration: Backups** (**Diagnostics: Backup / Restore** on OPNsense 26.1), which can restore a whole config and doesn't unlock the API, instead of **Diagnostics: Configuration History**. The interfaces note named **Interfaces: Assign network ports**, which can reassign firewall ports and doesn't unlock the interfaces overview, instead of **Status: Interfaces**. The DHCP leases, routing table, WireGuard, and IPsec names now match upstream too: **Services: ISC DHCPv4: Leases**, **Diagnostics: Routing tables**, **VPN: WireGuard: Status**, and **Status: IPsec**. If you granted either of the first two, remove them. The guide now recommends **System: Deny config write**, which makes OPNsense refuse config changes made with patchbay's key, and says which actions it doesn't block. It also lists the privileges never to grant. A test checks that the docs table and the 403 notes come from one list. (#188)

## [0.26.0] — 2026-12-02

### Added
- Four more MCP tools let an assistant answer "what state is this device in" and "how is the network wired" directly, instead of piecing it together from alerts. `device` gives a device's status and last-seen time, and each port's oper status, speed, VLANs, the cables at it, and the endpoints on it, plus its tunnels and guest VMs; it accepts an alias. `links` lists the topology map's edges with speed, who reported each, and 24-hour peak, optionally only the slow ones. `drift` lists where IPAM and the network disagree, and `routed` gives each network's routers, gateways, and hosts, the default routes, and VPN tunnels. Each tool reads the same data as its page. (#155)
- Two MCP tools cover config history, from the firewall revisions patchbay stores and from Oxidized. `config_changes` lists which device configs changed, when, and by how many lines, over the last week by default (`since_hours`, up to a year) and optionally for one `device`; it returns metadata only, never config text. `config_diff` returns one change as a unified diff, scrubbed the way snapshots are, and is registered only when you set `PATCHBAY_MCP_CONFIG_DIFFS=on`: off, the tool is absent and `config_changes` names the variable. A diff never carries a whole file. It shows three lines of context, stops at 200 lines of 200 characters, and gives only line counts for a device's first capture, a config under 20 lines, or a change whose diff would reproduce half or more of either revision. `/ops` shows whether diffs are on. See [docs/configuration.md](docs/configuration.md#config-diffs). (#155)

### Changed
- The MCP `alerts` tool's history is now a window: with `history`, it returns the events from the last 24 hours, at most 50, newest first. Set `since_hours` (up to 2,160, the 90 days the history keeps) and `limit` (up to 200) to widen it. `history_truncated` says when the window held more events than the limit. Before, it returned the newest 200 events whatever their age, which could reach back weeks and crowd the assistant's context. The **Alerts** → **History** tab is unchanged. (#155)

- The demo network's firewall config is now about 40 lines, long enough that the MCP `config_diff` tool shows its one change instead of withholding it as a small file. Its fictional admin password hash shows the scrubber at work on **Configs**. (#155)

### Fixed
- The MCP `alerts` tool no longer returns the error a failed snapshot or a failing alert transport recorded. A snapshot that couldn't be delivered recorded the delivery directory's path, the value of `PATCHBAY_SNAPSHOT_DELIVER_DIR`, and a transport's error can quote what its receiver answered, so either could reach the assistant. The tool's text now ends before the error and points to the **Alerts** page, which still shows it. (#155)
- The MCP `find` tool no longer presents a MAC-table entry on a down port as a live sighting. A switch keeps listing a powered-off host's MACs on its port until its own aging timer drops them, and `find` listed those entries like any other. Each `mac_table` row now carries `residue`: `port_down` for an entry on a down port, `mirror_port` for one on a mirror (SPAN) destination, and null for a live entry, with a note that explains the flag. The rule is the one endpoint placement already uses to ignore those entries. (#155)
- The MCP `find` tool now flags an endpoint placement that may be outdated. When a host's MAC moves to a port that carries a declared cable, endpoint placement skips that port and leaves the old placement in place for up to 7 days. Each `endpoints` row now carries `stale`, true when the last poll didn't see it again or when its switch now learns the MAC only on other ports, with a note that points to `mac_table` for where switches learn the MAC now. The second check catches a host that an ARP or DHCP source still reports, which keeps the old placement's last-seen time fresh. Each full poll in which every source succeeds now records when it started, and a one-source or partly failed poll keeps the previous start, so a source that didn't run never makes its rows look stale. Until the first such poll after you upgrade, only the second check applies. (#155)
- The MCP `find` tool answers an empty query, or one that is only whitespace or dots, with an error that asks for a MAC address, IP address, hostname, or alias. It used to return `found: false` and nothing else, which reads as "nothing on the network matches". (#155)
- A device polled through LibreNMS now has its model in `model` instead of `vendor`. LibreNMS reports the model, such as `M4300-16X`, in its `hardware` field, and patchbay stored it as the vendor, so the MCP `find` tool showed the model as the vendor and the model as null. The first poll after you upgrade moves it. When a device's records merge, the model UniFi or vSphere reports wins over LibreNMS's. Pages show vendor and model together and no longer repeat a vendor the model starts with, so a device LibreNMS alone reports reads the same as before. A device that LibreNMS names by its FQDN and UniFi or vSphere by its short name now reads the way it does when both use one name, for example "Ubiquiti UAP AC Pro" instead of "UAP-AC-Pro UAP AC Pro". (#155)

### Security
- Snapshots and MCP config diffs now redact more secret formats: API keys and tokens, WireGuard-style private and pre-shared keys, encrypted values in several more vendors' syntax, long base64 key material outside XML, URL credentials, and webhook tokens in URL paths and queries. A snapshot written before this release may contain such values. If you deliver snapshots off-host, regenerate them and delete the old copies. (#155)

## [0.25.0] — 2026-11-26

### Added
- A read-only MCP endpoint lets an AI assistant ask patchbay about the network. Set `PATCHBAY_MCP_TOKEN` and point the client at `/mcp` with the header `Authorization: Bearer <token>`; unset, `/mcp` answers `404`. Three tools: `freshness` (the last poll and each source's age), `find` (where a MAC, IP address, hostname, or alias is: port, cables, IPAM record, and whether each map draws it), and `alerts` (open and silenced alerts, optionally with recent events). The tools read the database read-only and never return secrets, setting values, or raw payloads. `patchbay mcp` serves the same tools over stdio. See [docs/configuration.md](docs/configuration.md#mcp-endpoint). (#155)

### Changed
- On the **Alerts** → **Active** tab, a one-shot event's row now says it's an event and how long until it leaves the tab, for example "18h · event · leaves in 6h". A config change or a failed snapshot has no condition to clear it, so it stays for 24 hours and then drops off; before, its age read like an alert that was stuck. The **Rules** tab summaries for `config-changed` and `snapshot-failed` mention the 24-hour window. (#154)
- Updated dependencies: FastAPI 0.165.0 and the uv build image 0.13.9. The test workflow's `setup-uv` action is also updated. The image adds the `mcp` SDK, which the MCP endpoint uses. (#155)

### Fixed
- The **Alerts** badge on the rail now changes as soon as you add or delete a silence, or one expires: the same moment the **Active** tab does. It used to wait for the next poll. This covers open alerts and one-shot events such as a config change. An event silenced when it fired also leaves the badge when its 24-hour window on the tab ends. The badge used to time that window from the poll that stored the event, not from the change itself, so it kept the event for as long as the change took to reach a poll. (#153)

## [0.24.2] — 2026-11-15

### Changed
- Discard rates stay out of the port canary. A week of live samples showed no signal to tune against, only single-poll blips that the canary's two-poll rule filters at any threshold. `PATCHBAY_LIBRENMS_DISCARDS` still collects them into the database; no page or alert reads them. (#86)

### Fixed
- On a device's config history page, **view** and **diff vs previous** now jump to the config or diff. It rendered below the versions table, off-screen on a full page, so the links looked like they did nothing. The open version's row is highlighted. (#146)

### Security
- Updated `opentelemetry-api` to 1.45.2, which fixes a moderate denial-of-service advisory in `traceparent` parsing. patchbay doesn't call the library directly. The uv build image (0.13.7) and the release workflow's login action are also updated.

## [0.24.1] — 2026-11-07

### Changed
- Updated dependencies: FastAPI 0.162.0, `opentelemetry-api` 1.45.1 (clears a moderate advisory in a library patchbay doesn't call), and the uv build image 0.13.6. The release workflow actions are also updated.

### Fixed
- A vmkernel port group's VLAN no longer lands on the host's physical uplink. ESXi gives `vmk0` its uplink's MAC, so the management VLAN made `vmnic0` an access port, and the hypervisor and its guest firewalls carried only that VLAN. (#129)
- A firewall VM's unaddressed vNIC no longer makes its port group's network show as routed on the routed view. Routers route only networks they hold an interface address in. (#129)
- Overlapping tunnel routes, such as a supernet on one tunnel and a subnet of it on another, now draw the same way in any database row order. (#129)
- Each internet cloud on the routed view now shows the gateway its default route goes through, instead of whichever gateway row came first. A route with no matching gateway shows no gateway label. (#129)
- Fixed `/ops` answering 500 once a source had per-mode poll times, as LibreNMS does from 0.24.0: the "Poll time per source" table reused a loop variable, so the next source crashed the page. (#142)

## [0.24.0] — 2026-10-27

### Added
- Alerts visibility (#118). The Overview's Attention box lists down devices,
  and the **Alerts** entry in the rail shows the count of open alerts,
  colored by the worst severity and hidden at zero. Items the engine holds
  while their device is down (a down AP's cable) are tagged "held: X is
  down" on Active and Attention and aren't in the count. One-shot events
  follow silences added or removed after they fire. When a critical alert
  raises with `PATCHBAY_ALERT_SNAPSHOT` off, the poll output says so.
- The demo shows phase 6 (#119): alert history, an active port canary, a
  silence, an expected tunnel, and a disabled demo webhook, so every
  `/alerts` tab has content. `docs/architecture.md` (spec v1.2) covers
  alerts, alert snapshots, tiered retention, config history, backup, and
  `/healthz`, and marks S3 delivery and snapshot diffs not planned. New
  `db.record_rates()` is the collector contract's way to write rate samples
  (`docs/collectors.md`). Route labels mark a disabled transport "(off)",
  and a poll warns when the default route points at one.
- UniFi switch ports now record discard rates in `rate_history`, from the `rx_dropped` and `tx_dropped` counters the collector already reads, with the same reset, gap, and repoll rules as error rates. No alert judges them yet. (#83)
- `PATCHBAY_LIBRENMS_DISCARDS` collects LibreNMS discard rates for ports on a stated cable (LLDP, UniFi, or declared) to a switch, AP, firewall, or hypervisor. It is off by default because each such port costs one extra API call per poll, and you can turn it on from `/ops`. A repoll inside LibreNMS's polling window makes no call. (#83)
- `/ops` shows each source's poll time: the last poll and the median of recent successful polls. The LibreNMS row also shows whether discard collection is on, how many statistics calls the last poll made, and the median poll time with discards on and off. (#83)
- The port canary judges error rates only. Discard samples can't raise, hold, or clear a canary until #86 decides whether they should. (#83)

### Changed
- `PATCHBAY_EXPECT` is ignored (#69): its entries no longer silence
  anything. While it's set, polls and `/ops` warn and name the alerts page,
  and `/ops` shows an **import as silences** button that turns each entry
  into a permanent silence ("imported from PATCHBAY_EXPECT"): a bare name,
  MAC, or IP address becomes a device silence, `dev:iface` a port silence.
  Importing again creates no duplicates. Entries no silence can express
  (such as `sw1:`) are listed with the reason.

  **Upgrade notes:** if you set `PATCHBAY_EXPECT`, its entries stop
  silencing as soon as you upgrade. Right after upgrading, click **import as
  silences** on `/ops`, fix or drop anything it lists as not importable,
  then remove the variable (delete the env-file line and restart, or clear
  the field on `/ops` and save). See "Migrate PATCHBAY_EXPECT to silences"
  in `docs/configuration.md`.

### Fixed
- A second poll inside one LibreNMS polling window, such as **Poll now**,
  no longer stores a duplicate rate sample (#117): patchbay stores a sample
  only when the port's LibreNMS `poll_time` has advanced. UniFi ports store
  at most one sample every 30 seconds, and a quick repoll keeps the
  error-counter baseline. Duplicates no longer count toward a canary, skew
  its 7-day baseline, or show in graphs. The first poll after upgrading can
  still store one duplicate per port.
- Fixed links from /alerts, the Overview Attention box, History, and webhook messages that 404ed when a device name contained `#`, `?`, `&`, or a space. (#128)
- Fixed a VM's device page showing no interfaces, MAC, status, or endpoints. (#128)
- Fixed /configs hiding the stored firewall config history while Oxidized is unreachable. (#128)
- Fixed the break-glass snapshot failing when Oxidized answers 200 with something other than JSON. The snapshot now notes that Oxidized configs are unavailable. (#128)
- Fixed OPNsense gateways, vSphere hosts, and Oxidized config VLANs staying in patchbay after you remove them at the source. Each collector now prunes what its source stops reporting, only after a successful fetch. (#127)
- Fixed the topology internet cloud and the Overview gateway tiles showing a gateway that nothing has refreshed for two hours as "Offline". (#127)
- Fixed the pfSense gateway delay column showing jitter (`stddev`) instead of latency. (#127)
- Fixed config guards that silently deleted, blocked, or overloaded: config revisions are no longer trimmed when the stored keep setting can't be read, `PATCHBAY_VLAN_FILTER` accepts ranges like `10-20` and skips entries with bad terms with a parse warning, an identity alias such as `fw1=fw1` is rejected with a parse warning instead of deleting the device's data, a plain `PATCHBAY_PASSWORD` with non-ASCII characters no longer fails every sign-in with a 500, stored identity alias rows no longer delete a device's data, the alert snapshot keep count is not applied when it can't be read, and the patch panel page caps gap-fill so one huge position number can't build an enormous page. (#125)
- Declared links, unmanaged switches, and VLAN filters now resolve device names through aliases and canonical names. A declaration that names a device by FQDN or alias now reaches that device instead of a phantom, and its link-down record no longer resets every poll. Two VLAN filter entries for one port now pass the VLANs of both. (#126)
- A declared link no longer deletes a second, discovered cable between the same two devices. (#126)
- A name-only declared link (`edge1:e1/1/24=tv`) and the LLDP or UniFi report of the same cable are now one edge and one known-cables record. When the cable is pulled, the declaration takes over with the far port that discovery reported, so the link-down alert keeps one key. (#126)
- Removing a `PATCHBAY_ALIASES` entry now removes its alias on the next poll. An entry removed before this release keeps resolving until you add it again, let one poll run, and remove it. (#126)

## [0.23.0] — 2026-10-22

### Added
- `patchbay backup PATH` (#112) writes a consistent copy of the database
  while the poller runs, with mode 600, and refuses to write into the
  off-host delivery share. A directory path gets a timestamped name.
  `docs/deployment.md` has new "Back up and restore" and "Upgrade" sections.
  The backup holds every secret patchbay stores; keep it private.
- Poller health (#111). `/healthz` needs no sign-in and answers `200 ok`
  while the last poll is within three poll intervals (15 minutes by
  default), `503 stale` otherwise; point an Uptime Kuma HTTP or keyword
  (`ok`) monitor at it. The compose files give the web service a healthcheck
  and run the new `patchbay poller` command, which stops within a second
  between polls and lets a running poll finish (up to `stop_grace_period:
  1m`). `PATCHBAY_POLL_INTERVAL` can also go in `data/.env`.

  **Upgrade notes:** if you keep your own compose file, copy the changes:
  replace the poller's `sh -c` loop with `command: ["patchbay", "poller"]`
  (the stack file adds `"--wait", "librenms:8000"`), add
  `stop_grace_period: 1m`, add `PATCHBAY_POLL_INTERVAL=${PATCHBAY_POLL_INTERVAL:-}`
  to both patchbay services, and add the web healthcheck. Set the interval in
  one place only.

### Fixed
- On a host where an ACL blocks the data folder even though its owner is
  right (Synology shares), the startup error says so and gives the command
  that removes it; `docs/deployment.md` has a Synology section. The error
  no longer assumes the folder is `./data`.
- Alert engine fixes (#110):
  - A port canary needs two distinct samples, and a silenced canary keeps
    its hysteresis instead of clearing mid-flood.
  - Notifications go out in the order polls decided them, one dispatch at
    a time; a raise whose alert has already cleared is dropped and shown as
    `dropped` in History.
  - A failed delivery-record write is kept beside the database and written
    in once by the next dispatch.
  - Re-enabling a rule no longer replays past events, and disabling one
    sends a clear (`detail: "rule disabled"`) to generic webhooks that heard
    its alerts.
  - Silences and canaries handle devices named by MAC or IP address, and
    expected-tunnel names are canonicalized.
  - `REQUEST_S` is a wall-clock limit on each webhook request.

  **Upgrade notes:** first start adds two columns and an index on
  `rate_history` (seconds at most). Generic webhook payloads gain a `detail`
  field. A dispatch that can't start within 40 s queues its notifications
  for the next poll. If the database stays locked, delivery records wait in
  `<db>-dispatch-*.json` files beside it, so keep that folder writable by
  the patchbay user.
- The UI no longer freezes during a poll (#109). Pages answer while a poll
  writes, and a save that collides with one answers 503 (retry it) instead
  of hanging and failing. Collectors make all their network calls before
  they write, so the write lock lasts only seconds. Only one poll runs at a
  time across the web and poller containers: **Poll** answers 409 while
  another poll runs, and a scheduled poll waits for it.

  **Upgrade notes:** upgrade the web and poller containers together. A poll
  killed outright leaves its lease for up to 3 minutes, and the next poll
  waits for it. Third-party collectors should make every network call
  before their first write (see `docs/collectors.md`); `collect()` is
  unchanged.

## [0.22.0] — 2026-10-22

### Added
- Reminders (#99). Each non-event rule on the **Rules** tab has a
  **remind every** field, in minutes (0 = never). While an alert stays active
  and unsilenced, patchbay re-sends it to generic webhooks at that interval,
  counted from the last raise, escalation, or reminder. A `remind` value set
  by hand in SQL before this release was read as seconds and is now read as
  minutes. A damaged rule row no longer stops the alert engine.

### Fixed
- A break-glass or alert snapshot taken while LibreNMS is unreachable is
  written without graphs, with a note where they would be, instead of
  failing (#96). Graph fetches give up after 3 s to connect. `/graph`
  answers 502 when LibreNMS is down.
- The OPNsense poll no longer fails on sites without the ISC DHCP plugin
  (Dnsmasq or Kea DHCP) (#96).
- pfSense gateways that are up no longer draw as down on the topology and
  the Overview. A gateway in an unknown or degraded state draws amber, the
  same way alerts treat it (#96).
- Topology map (#97): a click on a node selects it without pinning it; only
  a drag pins. Selecting a node or a panel peer, pressing Escape, dragging,
  and shift-click unpin keep your zoom and pan. The map re-fits on first
  load, a filter change, or the fit button.
- Device identity (#98). A name is shortened only at a real domain suffix,
  so IP-named devices and names such as `ubuntu-22.04` no longer merge into
  one device; firewalls set by IP in `OPNSENSE_HOST`/`PFSENSE_HOST` and
  IP-named Oxidized nodes are named by their full address. A port with
  several known devices behind it draws one cable, to the switch that learned
  the others or to an inferred unmanaged switch, instead of one cable per
  device. Inferred unmanaged switches keep names with dots or capitals, and
  their pins. Tunnel routes attach only to tunnels on their own firewall,
  and peers sharing `wg0` are told apart by allowed IPs.

  **Upgrade notes:** devices the old rule merged split on the first poll.
  Leftover merged rows disappear within about 20 minutes; their pins, links,
  tunnels, and config history move to the matching device, or are dropped
  when no single device matches. Routes over a shared `wg0` attach to their
  peer after the first OPNsense poll.

### Security
- Web sign-in hardening (#94). A failed password sign-in no longer stalls
  the server; under a flood of attempts the sign-in page asks you to try
  again. Sessions are tied to the auth settings they were issued under, and
  removing someone from `PATCHBAY_OIDC_ALLOWED` ends their session at once.
  OIDC sign-in by email requires `email_verified`. The sign-in page shows
  only fixed messages, and no page can be framed by another site. A new
  optional `PATCHBAY_ALLOWED_HOSTS` restricts the host names patchbay answers
  to (localhost and loopback always work).

  **Upgrade notes:**
  - Everyone signs in again once. From now on, changing `PATCHBAY_AUTH`, the
    password, or the OIDC provider or identity path signs everyone out.
  - OIDC with the default identity path (`email`) and a provider that sends
    no `email_verified` (Microsoft Entra ID, GitHub) can't sign in until you
    change `PATCHBAY_OIDC_IDENTITY_PATH` (Entra ID: `preferred_username` or
    `sub`; GitHub: `login`) and list the new values in
    `PATCHBAY_OIDC_ALLOWED`.
  - With `PATCHBAY_AUTH=none`, set `PATCHBAY_ALLOWED_HOSTS` to the names you
    reach patchbay by (behind a reverse proxy, the public name); `/ops` warns
    until you do. Unset keeps today's behavior.
- The image runs as uid/gid 10001 instead of root and never changes file
  ownership (#95). The stack's Oxidized REST port listens on `127.0.0.1`
  only. Workflow actions are pinned to commit SHAs, and the `hatchling`
  build backend to 1.32.4.

  **Upgrade notes (breaking):** an existing `./data` is owned by root, so the
  new containers refuse to start and print the fix until you run this once
  (add your compose file's `-f` flag):

  ```sh
  docker compose down
  sudo chown -R 10001:10001 data
  sudo chmod 600 data/.env
  docker compose pull && docker compose up -d
  ```

  Edit `data/.env` afterward with `sudoedit data/.env`. To run as your own
  user instead, run `sudo chown -R "$(id -u):$(id -g)" data && chmod 600
  data/.env` and set `user: "UID:GID"` on both patchbay services. Rootless
  Docker or Podman: set `user: "0:0"`. The snapshot delivery share and any
  custom snapshot directory must be writable by the same uid. If you reached
  Oxidized's API from another machine, use an SSH tunnel.
- Secret redaction covers more forms (#93). Firewall config history now
  redacts the OPNsense IPsec pre-shared key, the LDAP bind password, PEM
  blocks, and long encoded blobs, whatever the element's case, attributes,
  CDATA, or comments. Snapshots scrub more device-config forms (IOS-style
  `key-string`, ISAKMP, OSPF, tacacs and radius keys, SNMP host communities,
  HSRP and VRRP authentication; MikroTik, OpenWrt, and Aruba secrets) and
  carry a constant placeholder instead of a digest. `/ops`, `/configs`, and
  poll errors mask credentials in `OXIDIZED_URL`.

  **Upgrade notes:** on first start, stored config history is re-redacted
  once with the new rules; no step is needed. Snapshots already written to
  disk or delivered off-host were made with the old rules and may hold those
  secrets: delete or regenerate them, and consider rotating any IPsec
  pre-shared key, LDAP bind password, or device key they could contain.

## [0.21.0] — 2026-10-22

### Added
- Pulled cables keep alerting (#79). A link-down between two infrastructure
  devices (switch, AP, firewall, router, hypervisor) now holds until the port
  comes back, you retire the cable with **retire cable** on its alert, or 30
  days pass (the rule's `retain_days`). Cables to ordinary hosts clear after
  about 2 hours as before, and the topology map is unchanged.
- UniFi switch ports report error rates (#70), so port canaries cover
  UniFi-only sites. Rates come from the change in `rx_errors` and
  `tx_errors` between polls; a counter reset or a gap longer than 30 minutes
  stores no rate. Discards are not collected (see #86).

### Changed
- CI runs the test suite on every pull request and push to main, installed
  from `uv.lock`, so Dependabot bumps are tested, not only built.
- Dependencies: FastAPI 0.148.0 (the `web` extra now requires at least
  that), and uv 0.13.5 in the image build.

### Fixed
- Two overlapping polls no longer lose queued webhook notifications (#80).
- A webhook URL that can't be turned into a request fails that one delivery
  instead of the whole cycle, and redaction catches percent-escapes in either
  letter case (#81).

### Security
- The image's CA bundle (certifi 2026.10.19) drops emSign root certificates
  whose intermediate keys were compromised (GHSA-6q48-6c7w-9gw2).

## [0.20.0] — 2026-10-11

### Added
- Snapshot on critical alert (#66), off by default. Set
  `PATCHBAY_ALERT_SNAPSHOT=on` (env file or /ops) and every new critical alert,
  routed or not, takes a `patchbay-…-alert.html` snapshot, at most one per
  `PATCHBAY_ALERT_SNAPSHOT_COOLDOWN` minutes (default 60). Alert snapshots keep
  their own count (`PATCHBAY_ALERT_SNAPSHOT_KEEP`, default 10), never displace
  the tiered dailies, and `/snapshots` lists the alerts that caused each one.
- Silences (#62). Silence an alert from its row on `/alerts`, or add one on
  the **Silences** tab, by device, port, category, or exact alert, for a
  duration or permanently, with a reason. A silenced alert stays visible on
  the **Silenced** tab, sends nothing, and releases a Kuma monitor; an alert
  already announced still sends its clear. `PATCHBAY_EXPECT` entries show as
  permanent read-only silences and behave as before.
- Port-counter canaries (#64). A port whose error rate jumps to 100 times its
  own 7-day baseline, and at least 50 per second, raises a warning after two
  polls. LibreNMS error rates only: discard rates are not collected (see #86).
  Defaults are provisional and tunable on the Rules tab.
- Expected tunnels (#63). Declare VPN tunnels on the **Tunnels** tab of
  `/alerts` by device, type, and name; one that is missing, stale, or down
  raises a warning. Idle WireGuard counts as down unless the rule's
  `idle_is_down` setting is off. A down firewall holds its tunnel alerts.

## [0.19.0] — 2026-10-07

### Added
- Alert notifications (#61). The **Transports** tab on `/alerts` adds webhook
  receivers with two presets: `kuma` holds an Uptime Kuma push monitor down
  while alerts on its route are active, and `generic` posts JSON on raise,
  escalate, clear, and events. Routes pick a transport and a minimum
  severity. Webhook URLs are masked, redacted from every message, and never
  written to snapshots. See the Notifications section of the deployment guide.
- Alert rules (#60): device down (hypervisors included), link down, gateway
  degraded, config changed, and snapshot failed. A worsening alert sends an
  escalation. The **Rules** tab on `/alerts` enables, re-rates, and tunes
  each rule; a disabled rule is hidden everywhere.
- `/snapshots` and the revision list on `/configs/{node}` page at 25 rows,
  so a large keep count or an unlimited one stays readable (#68).
- Tiered snapshot retention (#65). `PATCHBAY_SNAPSHOT_KEEP` takes a spec such
  as the new default `30,12m,3y,first`: the first snapshot of each of the last
  30 days, 12 months, and 3 years, plus the first ever. The newest snapshot
  always survives, a bare integer keeps its old meaning, and a spec that
  fails to parse prunes nothing. `/snapshots` shows which tier keeps each
  file.
- The alerting engine from ADR-0003 (#59). Each poll diffs the attention
  items against an `alerts` table, so every alert has a lifecycle (pending,
  active, cleared) and a history. `/alerts` gains **Active** and **History**
  tabs. Nothing notifies yet; transports arrive in #61. Alert history keeps
  90 days.
- `PATCHBAY_CONFIG_KEEP` sets how many firewall config revisions each device
  keeps (default 50, 0 for unlimited), replacing a fixed cap. It and
  `PATCHBAY_SNAPSHOT_KEEP` are editable on /ops, and /configs shows the
  effective keep and where it came from (#67).

### Fixed
- `/ops` no longer fails when the database is locked or corrupt. It renders
  with declarations read-only and a banner, and refuses saves instead of
  overwriting values it could not read (#74).

## [0.18.0] — 2026-10-05

### Added
- Dependabot opens one grouped PR a week per ecosystem: Python dependencies
  in `uv.lock`, GitHub Actions, and the container's base images.

### Changed
- The container image installs dependencies from a committed `uv.lock`
  with `uv sync --locked`, so a commit builds the same image every time and
  a library version only changes through a lockfile change. A dependency
  edit in `pyproject.toml` without a refreshed lock fails the build.
- The container build uses uv 0.12 and the current majors of the GitHub
  Actions it runs on (#57, #58, both from Dependabot).

## [0.17.1] — 2026-09-24

### Fixed
- A switch-to-switch cable that both LibreNMS (LLDP) and the UniFi
  controller report drew twice when the controller stored the operator's
  port label where SNMP reported the ifName. The normalizer now also
  matches unifi links to lldp links by device pair, keeping genuine
  parallel cables (#56, Sam). The pair pass runs after the weaker-source
  passes, so a retired unifi row still claims its port against MAC-table
  inference and ghost switches.

## [0.17.0] — 2026-09-24

### Added

- **Topology: undo and group moves** (#55, from Sam / @slmingol). Ctrl+Z
  or Cmd+Z steps back up to ten node moves. Shift+drag on the background
  draws a lasso; dragging any selected node moves the group together,
  spacing kept, and one undo restores the whole group. Escape or a
  shift-click on the background clears the selection. Landed with two
  fixes: undo redraws the node even after the simulation has cooled, and
  it restores the node's saved state instead of turning a settled node's
  hold into a pin.

## [0.16.0] — 2026-09-24

### Added

- **Load view: UniFi switch ports carry throughput** (#53, from Sam /
  @slmingol). The controller reports a rolling byte rate per switch port,
  the same figure its own UI shows, and the collector now stores it as the
  port's in/out rate and as a `rate_history` sample. Switch-to-switch and
  switch-to-AP legs on UniFi-managed switches color in the load view and
  get a 24-hour peak, where before only SNMP-polled ports did. An AP's
  uplink carries the same figures and is stored too. A down device keeps
  its last good reading, as it does for port status and speed.

- **Load view: the busier end of a cable wins.** Where both ends of a
  link report a rate, the edge used to show whichever end sorted first by
  name. The two ends read the same wire through different windows, a
  UniFi rolling rate against a five-minute SNMP average, so the edge now
  shows the higher reading, for the current figure and the 24-hour peak
  separately. A burst one poller caught no longer hides behind the
  other's average.

### Changed

- **Deployment guide: verify snapshot delivery before you need it** (#25).
  A new step walks through mounting the off-host share into both patchbay
  services, triggering one snapshot, checking the share from another
  machine for the renamed copy and no leftover `.part` file, waiting for
  the sync, and opening the off-host copy with the stack down.

### Fixed

- **Rate samples age out whatever the source.** The seven-day
  `rate_history` prune lived in the LibreNMS collector, so a site whose
  rates came from another source would have kept every sample forever.
  The normalizer's housekeeping pass prunes now, every cycle, beside the
  raw-payload expiry.

- **The test suite passes under bare `pytest`** (#54, from Sam / @slmingol).
  Two test modules import helpers from a sibling through the `tests`
  package, which resolves only with the repository root on the path.
  `python -m pytest` puts the working directory there and plain `pytest`
  does not, so the same tree passed on one machine and failed eight tests
  on another. The pytest config adds the root now.

## [0.15.0] — 2026-09-23

### Changed

- **Agent instructions live in `AGENTS.md`**, the convention shared across
  AI coding tools, instead of `CLAUDE.md`. `CLAUDE.md` and
  `CLAUDE.local.md` are gitignored for personal notes (Sam's suggestion
  in #51). Claude Code 2.1.277 or later reads `AGENTS.md` natively.

### Fixed

- **Topology: a filter toggle no longer re-flows the map** (#52, from
  Sam / @slmingol). Every toggle restarts the simulation, and on a map
  without saved positions that moved every node the operator hadn't
  dragged — by a hundred pixels or more for `core only`. Now the first
  settle is the arrangement: the nodes that took part in it are held where
  they landed, and a node a toggle reveals later flows into the gaps
  between them. Drag still pins and saves, shift-click frees, reload
  re-settles. A map whose nodes all carry saved positions is unchanged.

- **pfSense: a 404 note says which kind of absence it is** (#51, from
  Sam / @slmingol). The OpenVPN and IPsec status endpoints also answer 404
  when that feature is not configured on the firewall, pfrest installed
  and current, and the old note sent operators after the package. Those
  two calls are optional now and their note names the feature; a core
  endpoint's 404 still means pfrest is missing or too old, and says so.

## [0.14.0] — 2026-09-17

### Added

- **Routed view: every router draws** (#50, ADR-0002 Decision 4). The
  routing tier holds them all: routers whose lanes don't overlap share a
  column, overlapping ones — an HA pair, a core router behind the edge
  firewall — take successive columns toward the internet, and whoever
  holds a default route stands last beside its cloud (a multi-egress site
  gets a cloud per default route). Router boxes are open frames now, so a
  lane bound for a further router visibly passes the nearer one; a lane
  lists every router that claims it (all gateways in the tooltip); a
  tunnel leaves the router that terminates it. A plain router wears the
  router glyph and color, a firewall the firewall's, as on the Overview.
  Scenario tests cover the HA pair, the inner router, and two egress
  routers — no live site yet exercises them, so they are the contract.

- **Routed view: Load mode** (#50, ADR-0002 Decision 3). The router's
  per-network legs are the only edges on this view with counters — its
  VLAN interfaces, when the firewall is a polled device — so Load
  heat-tints a segment where each lane meets the router, the number
  beside it, and the default route's drop from the WAN interface, on the
  topology's palette with the same `now` / `24h peak` select
  (`load=peak`). Busier direction over capacity; a declared service
  capacity beats the port speed. Lanes and attachments go quiet; grey
  means no measurement. The demo seeds firewall counters so the public
  snapshot shows it.

- **Routed view: Protocol mode** (#50, ADR-0002 Decision 3). The third
  radio paints address families: IPv4 lanes teal, IPv6 lanes amber, a
  dual-stack lane teal with an amber dash riding it, and every attachment
  dot — a host's leg, the router's gateway — colored by the families it
  actually holds there. The select narrows to one family and dims
  whatever lacks it (`proto=4` / `proto=6`; the default is both). A leg
  now lists every address a device holds on a network, and a rail knows
  its IPv4 and IPv6 gateways separately (both in the tooltip).

- **Routed view in the snapshot** (#50). The break-glass file now carries
  the L3 picture under the topology map, from the same builder and
  template as /routed — never a second implementation. Its state lives in
  memory there (the URL belongs to the topology map on the same page),
  the `vertical rails` chip redraws in place instead of reloading, and
  double-click jumps to the device's section or the VLAN's row.

- **Topology: derived zones** (#47). A translucent hull now sits behind
  each hypervisor and the guests that are nodes on the map (a virtualized
  firewall, a router VM), and a fainter one around the whole cluster when
  the hypervisors share a vSphere — named after the vSphere server, like
  the routed view's box. Zones are computed from the parent relationship
  patchbay already holds, never drawn by hand; a grouping force pulls
  members together, the VM-on-host edge hides inside a drawn zone, and
  zones draw under everything and take no clicks. In the tiers layout a
  zone keeps only the members in its hypervisor's band, so a hull never
  wraps the fabric between an Edge-band guest and its host. The `zones`
  chip (`zones=0`) turns them off. The demo's hypervisors gained specs
  so the public snapshot shows the #44 line.

- **Topology: node detail panel** (#45). Clicking a node no longer
  leaves the map: a panel floats over the map's right edge with the
  node's role, status and how long ago it was seen, address, hardware,
  OS, specs, host, VLANs, and every link with the port at each end, the
  speed, utilization, and who reported it. A peer's name in the list
  selects that node; Escape or × closes; the selection rides the URL as
  `sel=`. The device page is the secondary action — double-click, or
  ⌘/Ctrl-click for a new tab — the routed view's contract. The panel
  reads the graph JSON, so the snapshot has it too (its link jumps to
  the device's section). Read-only by design: edits belong on /ops.

- **Topology: node card refresh** (#44). Every card node now shares one
  anatomy: a rounded-square icon chip anchors the left edge, the status
  LED pins the top-right corner, and the name and subtitle read from a
  fixed inset — so a mixed row of switches, hypervisors, APs, and hosts
  scans as one kind of thing. Hypervisors gain a third line of hardware
  mini-specs (`24c · 192 GB`), recorded by the vSphere collector from
  vCenter's hardware summary into two new `devices` columns (`cpus`,
  `mem_bytes`, migrated on start) and printed on the device page and
  Overview card too; the line only appears when the data does. Role color
  stays the stroke and the glyph, status stays the LED — no glow channel.

### Fixed

- **The routed view remembers your view options.** A bare `/routed` — the
  rail's link — restores the last-used mode, family and load choice,
  visibility toggles, and axis from the browser's storage by rewriting the
  URL on arrival, the way `/topology` has since #16. The two maps now
  follow one rule: an explicit URL always wins outright, `focus` is never
  remembered, and the snapshot is exempt.

- **Device merge dropped the new specs columns.** A hypervisor that
  LibreNMS also polls folds its vSphere row into the SNMP-owned primary,
  and the merge's identity field list must name every column or the
  specs vanish on every poll (the way `ip6` once did). Named, with a
  regression test.

- **Topology: speed and VLAN chips on edges** (#43). The bare mid-edge
  speed text is now a pill on the edge, and under it a second pill names
  the link's VLANs when there are three or fewer — an access link says
  `VLAN 20`, a trunk carrying twelve stays quiet (the tooltip lists
  them). Chips carry facts, not provenance: card fill and a line border,
  so edge color stays the reporter's alone; the speed text still warns
  amber at ≤100M and red at ≤10M, and the load view appends the
  utilization. The `edge chips` chip (`chips=0`) hides them.

- **Topology: port names on hover** (#48). Edges no longer print their
  interface names permanently — on a dense map neighboring labels
  overlapped into noise. Hovering an edge (its hit area is now a wide
  invisible twin of the line, which also carries the tooltip) reveals the
  names at both ends; hovering a device reveals the names on every one of
  its links — the "what is plugged into this switch" question. Revealed
  names paint above every node. The `port names` chip (`ports=1`) shows
  them all, for the old always-on picture.

- **Device totals in the nav rail** (#46). Every page's rail carries how
  many devices patchbay knows and how they split: up, down, and stale — a
  device no source has reported for two hours counts as stale whatever
  its last status said, the same window that ages out inferred links.
  Inferred unmanaged switches are a guess, not a device, and don't count.
  Collapsed, the numbers stack under their dots; the block links to the
  Overview. The snapshot header carries the same totals, frozen at
  generation beside the data ages.

## [0.13.0] — 2026-09-08

### Added

- **Routed view: networks-as-lanes layout** (default; the `vertical rails`
  chip turns the same drawing on its side). VLANs are horizontal lanes
  reading edge → internet, left to right: lane labels with subnets in a
  left gutter, loose single-homed chips at the edge, one logical
  **wireless** container holding every AP's clients (per-AP attribution in
  tooltips), hypervisor slabs spanning their lanes with tenants inside,
  the router spanning everything it routes, and the internet cloud plus
  tunnels at the far right. Height is fixed by network count, width grows
  with devices — landscape-native, made to read at a distance.
- **Routed view: one virtualization box.** All hypervisors fold into a
  single box — the wireless container's sibling — named after the vSphere
  server when the guest-aware collector owns a hypervisor row. The routed
  view is logical, so which physical host a VM runs on becomes tooltip
  detail, and a router that runs as a guest draws inside the box.
- **Routed view: one renderer, two axes.** The vertical-rails view is the
  lanes drawing turned upright — same containers, boxes, chips, and
  rules, edge at the bottom and the internet at the top — instead of the
  earlier tiered layout. Lanes sit tighter, multi-homed
  hosts share a column when their spans don't overlap, and VPN tunnels
  sit beside the internet cloud so the transport leaves the router
  straight from its edge. The viewBox hugs the drawing, so **fit** means
  the whole map.
- **Routed view: click focuses, a page is the secondary action.** A plain
  click on a network, host, box, or router now focuses it in place —
  highlight what's attached, dim the rest, `focus=` in the URL — and a
  second click or a click on the background clears it. Double-click opens
  the thing's page; ⌘/Ctrl-click or middle-click opens it in a new tab.
  Navigating away on a plain click felt like falling through the map.
- **Routed view: the shell's last-polled indicator** and auto-refresh, which
  every other page already had.
- **Routed view: Evidence mode**, and with it the segmented view control
  from ADR-0002 Decision 3. Each lane takes the color of its strongest
  reporter — a firewall interface (it routes it), a switch carrying the
  VLAN, the controller, a hypervisor port group, IPAM alone (dashed:
  documented, nothing carries it), a route learned through a tunnel —
  the tag carries a badge per reporter, and everything attached goes
  quiet. `view=evidence` in the URL. Load, Protocol, multi-router sites,
  and snapshot embedding are tracked in #50; ADR-0002 carries an
  amendment recording the lanes-era decisions. The "still settling"
  banner is gone.

### Fixed

- **Powered-off VMs and down devices no longer count on the routed view.**
  A VM that is off still has legs on paper (its port group VLAN, a
  documented address, a cached guest IP) and was counted in the VM chips;
  now only active devices count, unknown status still counts, and the
  virtualization box lists the sleeping guests in its tooltip. The
  builder gained scenario tests for typical sites — ARP-only flat
  networks, IPv6-only sightings, ARP plus learned-VLAN fusion without
  IPAM, mixed-case MACs, addresses outside every network, wireless
  clients across APs, an empty database, and a router with no addresses.
- **Merging a re-duplicated device no longer drops its addresses.** A
  device LibreNMS re-creates under its FQDN every poll merged into the
  fresher row, and colliding port rows on the older duplicate were
  discarded wholesale — so the firewall's interface addresses (which only
  the firewall collector writes) vanished whenever that collector was
  skipped or failed, and with them the routed view's gateway exclusion,
  which let dnsmasq's "gateway" ARP rows draw as a phantom host spanning
  every network. Identity facts (ip, ip6, mac, description, ifindex) now
  fill the primary's gaps whatever their age; liveness (status, speed,
  rates) still follows the fresher row. Separately, an ARP or IPAM row
  carrying a MAC some device's interface owns is that device, never a
  host, whatever name the address wears.

### Changed

- **IPAM is identity, never liveness.** phpIPAM no longer writes endpoint
  rows (it re-stamped `last_seen` every poll, so documented-but-gone
  hosts never aged out and ghost hosts haunted the routed view); it now
  only lends hostnames to endpoints real observers saw, and legacy
  doc-rows are retired on the next poll. On the routed view, IPAM
  addresses matching an observed host add "ipam" legs — including
  networks nothing can observe, like an isolated storage VLAN — but IPAM
  alone never draws a host. UniFi clears stale AP attribution for
  clients gone from the controller's station list, so ex-wireless hosts
  stop counting as clients. A tunnel route whose destination contains
  local networks (WireGuard allowed-ips for the home supernet) is the
  tunnel's source side: named on hover, never drawn as a network.
- **Switch MAC tables discover hosts, but a bare MAC is not a host.** A
  MAC learned on a pure access port counts as a sighting on that port's
  VLAN (trunks and mirror destinations excluded), named by its hostname
  or, failing that, its address from any endpoint or IPAM row — a
  WAN-side neighbor with an address outside every documented subnet
  shows as that address. A MAC with neither is usually a bond member or
  kernel port of a host already drawn, so it is counted in the lane's
  tooltip and never listed as a host.
- **The switch MAC table keeps the VLAN a MAC was learned in.** LibreNMS
  reports it per entry (platforms that don't leave it 0), and `fdb` rows
  are now keyed by it, so a trunked host — a storage box with a VLAN
  interface per network on one 10G port — is placed on every network it
  talks in, from real switch evidence, no alias needed. Legs name the
  address that belongs on *that* network, and a second address on the
  same network (bond plus trunk sub-interface on mgmt) rides the leg in
  the tooltip. Databases from before the change migrate in place.
- **Guests are placed by what ARP saw their NICs do.** A VM's collector
  reports NIC MACs but no guest addresses, and an untagged port group
  never reaches the VLAN tags, so a two-NIC guest drew as single-homed.
  A device's NIC seen by ARP (or documented in IPAM) with an address is
  now a leg on that address's network; `mgmt_ip` is the last resort.
  Routers still claim networks from their own interface config only.
- **phpIPAM lends names by exact address first, MAC second.** One NIC can
  carry several documented addresses; matching by MAC alone handed the
  wrong row's name to whichever came first. Names an earlier MAC-only
  lend got wrong are corrected on the next poll.

## [0.12.0] — 2026-09-03

### Added

- **Firewall VPN tunnels are first-class, type-labeled objects**
  ([#42](https://github.com/dsmorgan/patchbay/issues/42)). WireGuard,
  OpenVPN, and IPsec tunnels from OPNsense (peer/session/SA status
  endpoints) and pfSense (OpenVPN/IPsec status; the WireGuard VPN gateway,
  previously dropped, becomes tunnel health) land in a new `tunnels`
  table — prune-per-type with empty-response guards, and no key material
  stored, not even public keys. On the topology they draw as dashed
  purple egress nodes hung off their firewall, labeled with type and
  peer; on the routed view they sit beside the internet cloud, and a
  subnet reachable *through* a tunnel rails off the tunnel node — drawn
  even when nothing local claims it, because reachability through the
  tunnel is its participation. WireGuard liveness derives from handshake
  age (up / idle / down); tunnel *interfaces* stay out of the port model,
  exactly as before. The demo network gains a site-b WireGuard peer so
  both maps show the feature out of the box. The OPNsense API user needs
  the VPN page privileges — optional, everything else degrades cleanly
  without them. The terminating firewall's device page lists its tunnels
  in their own section, separate from the port table.

- **Routed view redesign**: rails spread to a computed gap (wider for
  more networks, capped for few); hypervisors and APs draw as spanning
  boxes in tiers of their own, with guest VMs grouped inside their
  hypervisor and wireless clients inside their AP — every host counts in
  exactly one place. Dual-homed hosts known only from ARP now fuse by
  canonical hostname into real host boxes (rail gateway addresses are
  excluded, so dnsmasq's per-VLAN "gateway" rows can't invent a phantom
  host). Boxes carry the topology's role icons and colors, and hovering
  a network now dims isolated (gray) rails too.

### Fixed

- OPNsense 403 poll notes now name the exact privilege to grant (and note
  that a Status sub-privilege covers the VPN reads) instead of "the
  matching page privilege".
- Brocade/Ruckus FastIron ports no longer show the long-form port name
  ("GigabitEthernet1/1/10") as their description — that is the vendor
  echoing the ifName when no comment is set, not documentation.
- Snapshot polish: per-source data ages are humanized ("16 h", not
  "967m"), VM cards drop the "· ?" when no hardware string exists, and
  VPN tunnels now appear in the snapshot both on the map and as a table
  under the terminating firewall.
- Hypervisor device pages split vmk* kernel interfaces into their own
  section — they carry the management addresses but no cable ends on
  one, so they no longer pad the physical port list.
- The configs page shows the firewall's management IP on its API-sourced
  row, the patch-panel section header is just the panel's declared name,
  and the topology toolbar controls share one height.

## [0.11.2] — 2026-09-01

### Fixed

- The transient duplicate AP↔switch cable visible right after a poll starts
  is gone ([#38](https://github.com/dsmorgan/patchbay/issues/38)): normalize
  now runs inside the same transaction as each collector, so the web UI
  never reads fresh-but-unnormalized state. A normalize failure rolls back
  to a savepoint and the source's data still lands; per-source atomicity is
  unchanged.
- The liveness and pruning gaps from the post-0.10.0 audit
  ([#41](https://github.com/dsmorgan/patchbay/issues/41)) — the family where
  nothing lies, things just never leave:
  - vSphere no longer writes a VM's cached `powerState` (with a fresh
    timestamp) while the owning host is not responding — a virtualized
    firewall's own status report wins again. Placement still lands.
  - UniFi no longer writes port oper/admin/speed from a down or
    heartbeat-missed device's cached `port_table`; the last good values
    stand, same gate temperature already had.
  - `vnic_vlans` is refreshed by replace: a port group moved to untagged,
    or a deleted VM's MAC, no longer re-emits phantom 802.1Q membership
    forever.
  - Devices removed from LibreNMS or the UniFi controller are retired
    instead of haunting every page with frozen status (each collector's
    own rows only, guarded on a non-empty listing).
  - Endpoint observations (ARP, leases, controller clients, the IPAM
    address book) age out after a week unrefreshed, so /drift stops
    treating months-old rows as live sightings.
  - VLANs that vanish from every switch config and SNMP table get the
    same claim-aware prune phpIPAM's rows got in 0.11.1.
  - The oxidized per-device `port_vlans` rewrite is scoped to its own
    rows, like the `port_roles` delete beside it always was.

## [0.11.1] — 2026-08-31

### Fixed

- phpIPAM prunes VLANs deleted from IPAM: the collector's own rows only,
  guarded on a real listing, and never a VLAN a device still claims —
  that one just loses its IPAM documentation. Previously a deleted VLAN
  sat on /vlans (and everywhere else) forever.

### Changed

- The routed view carries a visible still-settling note with a link to
  the issue tracker.

## [0.11.0] — 2026-08-31

### Added

- **The routed view discovers the internet uplink.** The default route's
  exit interface resolves to its VLAN's rail (untagged membership first,
  else the rail holding the next-hop address): that rail draws green, the
  drop line from the cloud names it ("via VLAN 299"), and hovering either
  lights both. Sites whose WAN lands on a dedicated appliance port keep
  the plain cloud-to-router drawing — no configuration either way. The
  opnsense collector now records default routes (normalized to
  `0.0.0.0/0` / `::/0`); reachability checks skip /0 destinations.
- The break-glass snapshot embeds the latest patchbay-held firewall config
  revision — already redacted at capture, and scrubbed a second time by the
  snapshot's own redactor on the way in.
- `PATCHBAY_SNAPSHOT_AT` is editable on /ops like the other declarations,
  with inline help and an HH:MM parse warning.
- UniFi device temperature ([#40](https://github.com/dsmorgan/patchbay/issues/40)):
  the controller's `general_temperature` (hardware LibreNMS can't see —
  UniFi gear doesn't speak ENTITY-SENSOR MIB) lands as a device fact on
  the detail page. Only where `has_temperature` says the sensor is real,
  and only while the device is up — stale liveness is omitted, not
  written.

- Targeted deletion: /snapshots rows and a patchbay-held device's stored
  config revisions can be deleted from the UI (one revision or all;
  Oxidized history is untouched).

### Security

- `raw_payloads` strips credential-looking fields before storage — the
  LibreNMS device payload carries SNMPv3 secrets, UniFi's carries
  controller keys. Existing rows age out with the 7-day retention.
- Firewall-config redaction matches secret tags as substrings
  (`<rocommunity>`, `<sharedsecret>`, `<varusersfreeradiuspassword>`) and
  redacts OTP seeds; the snapshot scrubber learns otp/totp/seed. Delete
  stored revisions captured before this and let the next poll re-capture.
- The routed view's graph JSON is script-escaped like the topology's — a
  hostile device or VLAN name could break out of the script element.
- pfSense and phpIPAM no longer wipe gateways, port_vlans, or the IPAM
  address book when a poll answers 403 or empty — degraded visibility
  keeps last good data, matching the collector contract.

### Changed

- Routed-view rails must participate: a network appears when a router
  routes it, a drawn host has a leg on it, or single-homed hosts count
  against it. IPAM-only supernets, aggregates, and VLANs no device claims
  stay on /vlans, where documentation-vs-reality is the point.
- /configs shows canonical short device names for Oxidized nodes enrolled
  by FQDN, matching the rest of the UI; URLs keep the full node name.
- Topology toolbar pills share one height, and the selected view mode uses
  the same teal ring as active filter chips.

## [0.10.0] — 2026-08-30

### Added

- **The routed view: the logical network** ([#17](https://github.com/dsmorgan/patchbay/issues/17),
  [ADR-0002](docs/adr/0002-routed-view.md)). `/routed` answers "what can
  reach what": networks as vertical rails (routed teal with an angled fan
  from the router, unrouted grey — the missing fan line *is* the isolated
  badge), VLAN tags linking into /vlans, one dashed "×N hosts" box per
  network for the single-homed crowd, and multi-homed hosts drawn once on
  their home rail (fastest interface, highest-VLAN tiebreak) with rim
  dots where a rail meets the box and thin lines to rails beyond it. Rail
  order is VLAN-number order pulled tighter by a greedy pass that
  shortens attachment lines; `PATCHBAY_ROUTED_ORDER` pins rails when the
  computed order chafes — no dragging, ever. Hover highlights a network's
  world and carries subnets, gateway, and sources; zoom, pan, and fit
  match the topology frame. The demo network gains a three-legged NAS and
  storage-legged hypervisors so the hard cases render out of the box.

- **The firewall joins config history**
  ([#23](https://github.com/dsmorgan/patchbay/issues/23)). Grant the
  OPNsense API key the "Diagnostics: Configuration History" privilege
  (the one covering `api/core/backup/*`) and every poll pulls
  config.xml, redacts secret-bearing elements down to content hashes (a
  rotated key still reads as a change; no secret is ever stored), strips
  the revision-block noise, and keeps a revision only when something real
  changed — with the change's description and author lifted onto the
  timeline. /configs lists the firewall beside the Oxidized nodes with
  the same view and diff pages, and works with or without Oxidized
  configured. Snapshots deliberately embed none of it.

### Changed

- **UniFi devices show product names, not API codes**
  ([#39](https://github.com/dsmorgan/patchbay/pull/39), thanks
  [@slmingol](https://github.com/slmingol)). Known raw model codes
  ("U7PG2") translate to display names ("AC Pro") at ingestion, a
  known-misreported LibreNMS sysDescr is corrected, and stale raw codes
  already stored yield to the translated name in the merge — exact known
  codes only, so an untranslated code stays visible rather than erased.

- **One toggle vocabulary: filter chips**
  ([#36](https://github.com/dsmorgan/patchbay/issues/36)). The topology
  toolbar's display filters (hide offline & unlinked, core only, wired
  hosts, behind unmanaged, tier lanes) are now the same pill chips the
  alerts and aggregate pages use, with a shared documented style —
  focusable, toggling on Enter/Space, state in `aria-pressed`. URL and
  remembered-state behavior are unchanged, and the snapshot's map gets
  the same toolbar. Segmented controls keep the view modes; the header's
  auto-refresh pill stays the action-chip variant.

### Fixed

- **A link reported under an alias no longer expires while alive**
  ([#37](https://github.com/dsmorgan/patchbay/issues/37)). When a rename
  flipped a link out of sorted orientation and it collided with its
  canonical twin, the fresh sighting's timestamp was discarded — the
  surviving row sat frozen until the evidence TTL expired a cable that
  was being reported every poll. The collision now merges timestamps,
  the same rule the per-field rewrite already used.

## [0.9.0] — 2026-08-29

### Added

- **Auto-refresh is a visible switch, not a hidden rule.** The header's
  "last polled" readout gains an **auto-refresh** pill: green-dotted while
  the page will reload on the next poll, hollow when you've parked it —
  per browser, honored on every page. It replaces the topology map's
  first-touch-holds-forever behavior, which could quietly leave a browser
  showing 16-hour-old data after one wheel scroll. Ages now read in human
  units everywhere ("16 h", not "967 min"), in the header, its per-source
  tooltip, and the stale-sources attention item alike.

- **One command to see it running.** `scripts/demo.py` pulls the published
  image, seeds the demo network inside the container, waits for the UI, and
  opens it in your browser; Ctrl-C removes it, and nothing touches the host.
  `--build` does the same for the checkout you're in.

- **UniFi switches join the map**
  ([#32](https://github.com/dsmorgan/patchbay/pull/32), thanks
  [@slmingol](https://github.com/slmingol)). The UniFi collector now
  collects USW switches with their full port tables, writes the
  controller's LLDP-discovered uplinks as links (switch-to-switch and
  AP-to-switch, drawn in the AP color and labeled "controller-reported"
  in the evidence view), and feeds wired clients' learned switch ports
  into the MAC table so they place like any other FDB evidence. The
  `fdb` table gains a `source` column (existing rows migrate to
  `librenms`) so each collector owns and refreshes only its own rows.
  Controller-reported cables slot into the one-cable-per-port order:
  device-level LLDP beats them, and they beat hypervisor hints and
  MAC-table inference.

- **Name your unmanaged switches**
  ([#33](https://github.com/dsmorgan/patchbay/pull/33), thanks
  [@slmingol](https://github.com/slmingol)). `PATCHBAY_UNMANAGED` accepts an
  optional label — `closet-switch=sw1:1/0/8` — and the topology node shows
  that name instead of `unmanaged@sw1:1/0/8`; the legacy form is unchanged.
  Declaring a port that FDB inference already claimed replaces the inferred
  node, and removing or renaming a declaration evicts the old node. A label
  that collides with a real device's name falls back to the auto-generated
  name rather than hijacking the device, and named nodes keep the VLAN
  chips of their feeding port.

- **OPNsense interfaces carry more of the model**
  ([#31](https://github.com/dsmorgan/patchbay/pull/31), thanks
  [@slmingol](https://github.com/slmingol)). The collector now records
  `admin_status` (from `enabled`), link speed (parsed from the statistics
  line rate, so port-load views cover firewall interfaces), and 802.1Q
  membership for VLAN sub-interfaces; tunnel interfaces (`tun`/`ovpn`/
  `gif`/`gre`/`ipsec`/`wg`) are filtered out as virtual endpoints with no
  cable, and rows written before the filter existed are purged.

### Fixed

- **`pip show patchbay` tells the truth.** The package version is now read
  from `patchbay.__init__` at build time; installed metadata had been stuck
  at 0.4.0 since the version moved out of `pyproject.toml`.

- **No more phantom switches on inter-switch uplinks**
  ([#34](https://github.com/dsmorgan/patchbay/issues/34), thanks
  [@slmingol](https://github.com/slmingol)). LLDP links can record a port by
  its ifAlias description while the FDB records it by ifName; the mismatch
  let remote MACs crossing a known uplink grow an inferred unmanaged switch
  that doesn't exist. Normalize now bridges descriptions to ifNames when
  building the linked-port set, and existing phantoms age out on their own.

### Changed

- **A source edit rebuilds the image in seconds.** The Dockerfile installs
  dependencies in their own layer before copying `src/`, so a rebuild after
  a code change no longer re-downloads fastapi, uvicorn, and pyvmomi
  (8 s → 2 s on a fast link; the whole build, on a slow one). The image
  itself is unchanged.

## [0.8.0] — 2026-08-27

### Added

- **Aggregate views: all ports, all AP clients, all guests**
  ([#26](https://github.com/dsmorgan/patchbay/issues/26)). "Show me every
  up port on the fabric" no longer means a device-by-device tour: `/ports`
  lists every physical port across switches, routers, and firewalls
  (up by default), `/clients` every wireless client (active within the
  staleness window by default), and `/guests` every VM (running by
  default) — each with a device column linking home, an `?state=all`
  filter addressable in the URL, and an entry link on its Overview
  section heading. Row cells render through shared macros in `_ui.html`,
  the same ones the per-device tables now use, so the two cannot drift;
  port graphs stay on the device page, one click away.

- **Attention gets a real section, and a page of its own**
  ([#28](https://github.com/dsmorgan/patchbay/issues/28)). The Overview's
  attention list is now a distinct bordered section with a heading, a
  severity-colored per-category summary strip, and a ~4-row scroll cap —
  the Overview stays a summary. A new top-level **Alerts** page (in the
  rail under Network) lists everything, filterable by category and
  severity with the filtered state in the URL. Every item now carries a
  stable identity, a category, and a first-seen time recorded at poll
  time — shown as "for 42m" — so the phase-6 alerting engine
  ([#22](https://github.com/dsmorgan/patchbay/issues/22)) can extend these
  rows with history rather than replace them. The check rules moved to
  `attention.py`, importable without the web stack; `PATCHBAY_EXPECT`
  suppression applies throughout.

## [0.7.0] — 2026-08-27

### Added

- **Routers belong to the fabric**
  ([#27](https://github.com/dsmorgan/patchbay/issues/27)). Devices with role
  `router` now appear in the overview's Fabric section (heading updated to
  say so), on the topology map in the Edge tier beside firewalls, in the
  map's core-only filter and legend, and in normalize's network-role and
  trunk-propagation sets. Routers get their own icon (the switch arrows,
  circled) and card color. A routed VM behaves like a virtualized firewall:
  a Fabric card of its own, still folded in under its hypervisor. No
  collector emits the role yet — this makes the UI ready for one that does.

- **The map remembers your view options**
  ([#16](https://github.com/dsmorgan/patchbay/issues/16)). A bare
  `/topology` — the rail's link — restores the last-used mode, load/VLAN
  choice, visibility toggles, and layout from the browser's storage by
  rewriting the URL on arrival, so reload and share keep working. An
  explicit URL always wins outright: a deep link renders its own params
  plus defaults, never a merge with remembered state. `focus` and foreign
  query params are never remembered, and the snapshot keeps its
  hash-state behavior untouched.

- **The rail gets out of the way**
  ([#21](https://github.com/dsmorgan/patchbay/issues/21)). By default the
  nav rail now collapses back to icons after you pick a page — its job
  ended with the navigation. A pin button (shown while expanded) locks it
  open across pages, restoring the old behavior; collapsing by hand also
  unpins. The collapse slides instead of snapping (~180 ms; skipped
  entirely under `prefers-reduced-motion`). The stored preference migrates:
  a previously chosen "expanded" reads as pinned.

- **Actions reflect their own results**
  ([#19](https://github.com/dsmorgan/patchbay/issues/19)). Taking a
  snapshot now puts the new file in the kept list without a reload, and the
  same mechanism covers every action: on completion, the page re-fetches
  itself and swaps its marked live regions in place — /snapshots' latest
  link and kept list; /ops' last-poll report, declaration conflicts, export
  lines, and effective-config table (including after a declaration save).
  Output on screen and half-typed fields are never disturbed.

- **Declarations explain themselves on /ops**
  ([#20](https://github.com/dsmorgan/patchbay/issues/20)). Every declaration
  field carries a "?" toggle with one sentence on what it does, the syntax,
  and a realistic example — sourced from a single `DECLARATION_HELP`
  structure beside `DECLARATION_VARS` in config.py, not hand-duplicated in
  the template. A malformed entry's warning now renders beside its own
  field (opening the help, so syntax and error meet in one place) instead
  of in a page-top box; the box remains only for warnings that name no
  declaration, like an unreadable database.

### Fixed

- **Patch panel size no longer reads as part of the title**
  ([#18](https://github.com/dsmorgan/patchbay/issues/18)). The declared
  "N positions" moved from the header's controls slot — where the
  pages-and-map milestone had left it sitting beside the page title — to
  the muted purpose line, where data belongs.

## [0.6.1] — 2026-08-27

### Fixed

- **pfSense live status actually joins.** pfrest v2's status endpoint names
  the physical interface `hwif`, not `if`, so 0.6.0's collector never
  matched live status — oper state, speed, and MAC silently stayed empty.
  Found and fixed by [@slmingol](https://github.com/slmingol) running it on
  real hardware ([#15](https://github.com/dsmorgan/patchbay/pull/15)); the
  fixture test now uses the real `hwif` shape so the join is locked in.
  The same PR fills the overview card's management address from the
  configured host on both firewall collectors (a polled IP from LibreNMS
  still wins the merge) and propagates IPv6 addresses on pfSense
  interfaces.

## [0.6.0] — 2026-08-27

### Added

- **pfSense collector.** Interfaces (config merged with live status: MAC,
  oper state, speed parsed from the media string, DHCP/PPPoE addresses
  resolved), gateway health (VPN gateways filtered out), VLAN
  sub-interfaces onto the 802.1Q column, and DHCP static mappings as
  endpoints. Needs the [pfrest](https://github.com/pfrest/pfsense-restapi)
  REST API package; one key in `PFSENSE_API_KEY`, sent as `x-api-key`.
  From [@slmingol](https://github.com/slmingol)
  ([#9](https://github.com/dsmorgan/patchbay/pull/9)).

### Changed

- **The Overview's attention strip is now one quiet list below the counts.**
  Running 0.5.0 on a real network showed the pre-categorized cards crying
  wolf: the device-down count duplicated the cards right below it (which
  are the device-state UI, and stay so), a legitimately-100M link was
  flagged forever, and IPAM drift demanded top billing it didn't deserve.
  Now the page opens with what the network *is*; attention items follow as
  one flat ordered list, each line linking to the page that owns the
  answer, and `PATCHBAY_EXPECT` declares a port or device expected so its
  items stay silent. The honest all-clear line stays — it can only claim
  the checks that actually ran.
- **The map arranges freely by default.** The tier bands didn't survive
  contact with a real network: a pseudo-physical map wants the operator's
  arrangement to win. `layout=free` (the new default) restores the soft
  rank force and full two-axis pinning; `layout=tiers` keeps the banded
  layout as an opt-in, from the URL or the "tier lanes" toolbar checkbox.
  Pins saved before 0.5.0 load exactly again in free mode.

### Fixed

- **Config version views no longer double-space.** oxidized-web's
  list-shaped response carries each line's own newline, and joining with
  another one doubled every blank line; CRLF bodies doubled the same way.
- **Interface MACs read `28:80:88:73:42:54`, not `288088734256`.**
  LibreNMS emits `ifPhysAddress` as bare hex and it was stored verbatim
  since 0.1.0 — visible once the endpoints-per-port view put both formats
  side by side. Formatted at ingestion; existing rows self-heal on the
  next poll.

## [0.5.0] — 2026-08-27

### Added

- **Every page opens with what it answers.** A page header inside the content
  column carries the title and a one-line purpose — the same sentence the
  rail shows on hover, from `NAV` — with the page's controls at the right
  and a breadcrumb on drill-downs. Section headings say what the section
  answers ("Cabled to", "Guests on this host") rather than naming a noun.
- **The Overview leads with exceptions.** Devices not up, links below their
  speed tier, IPAM conflicts, and stale sources come first — or one
  "All clear" line naming what was checked. Guests fold into their
  hypervisor's card; the Links table is gone (the map and each device page
  answer it).
- **The map's state lives in the URL, and `view` is a mode.** Wiring (the new
  default: grey cables, dashed where inferred) · Load · VLAN · Evidence (the
  old reporter colours), plus `vlan=`, `focus=`, `load=now|peak` and the
  visibility toggles — only non-defaults serialised, so a view is a link.
  The map draws its four tiers as labelled bands (Internet / Edge / Fabric /
  Access & compute), owns each node's Y so nodes slide along their lane,
  fits its content to the frame on load and after every change, and centres
  a focused node. Pins are X-only now; previously pinned nodes jump into
  their lane once. All of it works in the offline snapshot.
- **Snapshots page** under Records: what is kept (newest first, per-file
  download), where it is delivered, the schedule, and "snapshot now". The
  `/ops` snapshot buttons are gone; `/ops` is reordered collect-now →
  declarations → what patchbay is running on.
- **Configs opens with "What changed"** — the latest versions across every
  Oxidized node, newest first, each row linking to its diff — above the
  per-device table. Degrades to a reduced page when Oxidized is absent or
  one node's history cannot be read.
- **Deep links.** A VLAN row opens the map in VLAN mode with that VLAN lit; a
  device page has "show on map"; patch-panel rows are anchorable
  (`/patchpanel#p3`). The device page's ports table carries an Endpoints
  column that expands to the MACs learned on that port.
- `scripts/screenshots.py` seeds the demo network, serves it, and photographs
  every page so a UI change is looked at rather than inferred; ADR-0001 under
  `docs/adr/` records this milestone's decisions.

Everything above is [@Moonchopper](https://github.com/Moonchopper)
([#4](https://github.com/dsmorgan/patchbay/pull/4)).

### Fixed

- **Pages refresh when a poll lands, not on a blind timer.** The old
  60-second meta refresh reloaded into identical data whether or not the
  tab was visible, and the pages that opted out to protect on-screen state
  (topology, ops, configs) never refreshed at all — freezing their own
  "last polled" header. One shared script now asks `/api/freshness` while
  the tab is visible, reloads only when a poll actually finished, catches
  a returning tab up immediately, and defers while the page is busy: an
  open graph or endpoint row, action output on screen, a config diff, a
  map the user has touched, or a focused form control. The header age
  ticks client-side between reloads, so it stays honest everywhere.
- **Port-graph series are named in readable HTML.** rrdtool draws its
  legend as tiny vector paths, illegible after scaling — on the errors
  graph, which color is "Discards In" was a guess, and `58.18m` reads as
  mega until you squint (it's milli: fractions of a packet per second).
  Each port graph now carries a caption naming every series with the exact
  colors the image uses — verified against live LibreNMS output — and
  spelling out the unit suffixes.
- **`OPNSENSE_HOST` accepts a scheme.** A full URL (`http://fw1.example.net`)
  reaches an OPNsense that doesn't terminate TLS on its management
  interface; a bare hostname still defaults to HTTPS. Previously the
  collector hardcoded `https://` and a plain-HTTP firewall surfaced as a
  misleading connect timeout. From [@slmingol](https://github.com/slmingol)
  ([#8](https://github.com/dsmorgan/patchbay/pull/8)), along with the
  OPNsense API-privilege table in
  [docs/configuration.md](docs/configuration.md) and a host-networking
  alternative in the example compose file.

## [0.4.0] — 2026-08-26

### Added

- **A from-nothing deployment path.** `docker-compose.stack.yml` runs the
  whole stack — MariaDB, Redis, LibreNMS and its dispatcher, Oxidized, and
  patchbay — and [docs/deployment.md](docs/deployment.md) walks the wiring:
  Oxidized's two config files, LibreNMS setup and the API token, and the
  container-name URLs (with the Connection-refused trap explained). The
  existing quick start remains the path for networks that already run the
  data layer.

### Fixed

- **Images are now multi-arch (amd64 + arm64).** On an Apple Silicon Mac or
  a Raspberry Pi, the quick start previously failed outright with "no
  matching manifest for linux/arm64" — found by running the deployment
  guide verbatim on an arm64 host.
- **First poll no longer races the web app on a fresh database.** `compose
  up` starts both containers at once and both ran the same schema
  migrations; real filesystems serialize that on SQLite's lock, but Docker
  Desktop's shared mounts could surface it as a spurious "disk I/O error"
  on the very first poll. The poller now waits a beat and retries once.

### Changed

- **A tagged release identifies itself by its tag alone.** The header build
  stamp on a release image reads `0.3.1`, not `0.3.1+<sha>` — the tag
  already names one exact commit, so the sha added nothing. Untagged builds
  keep the full stamp (`0.3.1+abc1234`), and a checkout with uncommitted
  changes appends `-dirty`, so the only builds carrying extra marks are the
  ones where the version alone is ambiguous.

## [0.3.0] — 2026-08-25

The first release with outside contributions: the nav rail and typeface are
from [@Moonchopper](https://github.com/Moonchopper)
([#1](https://github.com/dsmorgan/patchbay/pull/1)), the container pipeline
from [@slmingol](https://github.com/slmingol)
([#2](https://github.com/dsmorgan/patchbay/pull/2)).

### Added

- **Pre-built images on GHCR.** Every push to `main` and every `v*` tag
  builds and publishes `ghcr.io/dsmorgan/patchbay`; releases carry
  `latest`, `X.Y.Z`, `X.Y`, and short-SHA tags, and the SHA is stamped
  into the UI header as the build. The example compose file now defaults
  to the pre-built image (`build:` kept as a commented alternative), so
  the quick start needs no clone — fetch two files and `docker compose up`.
  The example maps the UI to host port 8013.

### Changed

- **Navigation is a rail, not a row of links.** Pages sit in a left rail
  grouped by the question they answer — *Network* (Overview, Topology,
  VLANs, Patch panels) and *Records* (Drift, Configs) — with Ops and
  sign-out in the rail's foot. The current page is lit by one accent edge,
  and drill-downs keep their section lit (a device page under Overview, a
  node's history under Configs). The rail collapses to icons from a toggle
  at its top or foot; the choice is remembered per browser, applied before
  first paint, and forced on viewports too narrow for labels. The groups
  are data (`NAV` in `web.py`), so a new page is one line. The sign-in
  page has no rail: nothing behind it is reachable yet.
- **Typeface.** The UI is set in IBM Plex Sans (variable weight, bundled
  under the SIL OFL — see NOTICE), replacing the system font, so hierarchy
  can lean on weight rather than brightness, which a dark ground has little
  of to spend. Snapshots inline the font as a data URI and read the same
  offline.
- Smaller borrowings from the same style guide, none of which touch the
  palette: a fainter rule between table cells than under the header row, a
  rim-light on cards in place of a shadow that never showed on a dark
  ground, form controls inheriting the page face, and a visible focus ring
  on everything focusable.

### Fixed

- Snapshots are written as UTF-8 with LF line endings regardless of the
  host's locale. On Windows the `≤` in the topology legend made
  `patchbay snapshot` fail outright with a `charmap` encode error.

## [0.2.0] — 2026-08-23

The repository is public as of this release, with a
[live demo](https://dsmorgan.github.io/patchbay/) on GitHub Pages.

### Added

- **`patchbay demo`** writes a complete fictional network to `demo.db` — no
  credentials, no real site: RFC 5737/3849 addresses, locally administered
  MACs, invented names. The seed writes the raw evidence collectors would
  and runs the real normalizer over it, so inference, endpoint placement,
  declared links, and guest-VLAN resolution are exercised rather than
  staged. Deterministic, so screenshots reproduce. Refuses to overwrite a
  database it didn't create unless you pass `--force`.
- A snapshot generated from a demo-seeded model carries a "safe to share"
  banner instead of the treat-as-sensitive one, making it a publishable
  zero-install demo. One such snapshot ships in the repo and serves as
  [the live demo](https://dsmorgan.github.io/patchbay/demo-snapshot.html).

## [0.1.1] — 2026-08-23

Three fixes, all found by deploying 0.1.0 fresh against a real network and
comparing the result to a database that had been running for weeks. Each one
is invisible to a fresh install and only shows up over time, so none was
reachable from the test suite as it stood.

### Fixed

- **The ops page polled without foreign keys enforced.** `PRAGMA foreign_keys`
  is per-connection, and the web app's connection never set it. `/ops` runs a
  full poll and normalize on that connection, so a device retired there left
  its interface rows behind, while the identical poll from `patchbay poll`
  cleaned up correctly — two code paths with different integrity guarantees.
- **phpIPAM never retired subnets it stopped reporting.** The address book got
  a full refresh each poll but subnets were upsert-only, so a subnet deleted in
  phpIPAM stayed on the VLAN pages and in the drift report indefinitely. Now
  pruned, scoped to phpIPAM's own rows and guarded on a non-empty listing.
  VLANs are deliberately left alone: three collectors write that table and the
  `source` column can't say who owns a row.
- **Retired devices left orphaned interfaces.** Normalize now sweeps interface
  rows whose device is gone, which repairs databases already carrying them
  rather than only preventing new ones.

A database carrying all three now converges on exactly what a fresh install
produces, across every table.

## [0.1.0] — 2026-08-23

First tagged release. Everything below is read-only: patchbay never writes to
a network device.

### Views

- **Physical topology.** An interactive map built from LLDP/CDP neighbors,
  switch MAC tables, hypervisor network hints, and operator declarations. Edge
  color names the source that reported a link, and a dashed edge means
  inferred rather than stated. Unmanaged switches are inferred from ports
  carrying many MACs with no LLDP neighbor. Thickness encodes speed, a load
  view recolors by 24-hour utilization, and `PATCHBAY_CAPACITY` renders a
  service rate below the port speed as "10G (3G)".
- **Health dashboard.** Device state, hardware, management IPs, and VM
  placement, with each headline count explaining what it counted.
- **VLAN overlay and IPAM drift.** Highlight a VLAN across the fabric with its
  trunks, access ports, gateway, and subnets; the drift page reports where
  IPAM records and live ARP or lease data disagree.
- **Config history.** One cross-device timeline of config diffs, read from
  Oxidized over its REST API. Config text is parsed in memory and never
  stored.
- **Patch panels.** Panels declared in `PATCHBAY_PANELS` and populated from
  port descriptions.
- **Ops page.** Effective configuration with secrets redacted and each value's
  source, editable operator declarations, stale-declaration reports, and
  triggers for a poll, a LibreNMS rediscovery, or a snapshot.

### Sources

Collectors for LibreNMS, Oxidized, phpIPAM, UniFi, OPNsense, and vSphere. Each
one activates only when its variables are set, and no source is required:
every page degrades to the evidence that exists. Third-party collectors
install as their own packages through the `patchbay.collectors` entry-point
group, with no core changes.

### Snapshots

`patchbay snapshot` writes one self-contained HTML file — interactive map,
every device and port, links, endpoints, traffic graphs, and configs with
secrets redacted — that opens with no network at all. Runs on demand, on a
daily schedule (`PATCHBAY_SNAPSHOT_AT`), or from the ops page, with an
optional off-host copy (`PATCHBAY_SNAPSHOT_DELIVER_DIR`) written under a
temporary name and renamed, so a sync client never reads a partial file.

### Serving

Optional TLS (`PATCHBAY_TLS=direct` picks up renewed certificates without a
restart) or a reverse proxy in front. Optional authentication as a shared
password or OIDC against any provider. The LibreNMS graph proxy keeps the API
token server-side and recolors graphs in transit.

### Known limitations

- Firewall config history is not implemented; OPNsense contributes live state
  only.
- No alerting. LibreNMS handles it for now.
- Config parsers cover the FastIron and Netgear M4300 dialects. Other vendors
  work for topology, load, and status, but their per-port VLAN membership
  falls back to SNMP and declarations.

[0.6.1]: https://github.com/dsmorgan/patchbay/releases/tag/v0.6.1
[0.6.0]: https://github.com/dsmorgan/patchbay/releases/tag/v0.6.0
[0.5.0]: https://github.com/dsmorgan/patchbay/releases/tag/v0.5.0
[0.4.0]: https://github.com/dsmorgan/patchbay/releases/tag/v0.4.0
[0.3.0]: https://github.com/dsmorgan/patchbay/releases/tag/v0.3.0
[0.2.0]: https://github.com/dsmorgan/patchbay/releases/tag/v0.2.0
[0.1.1]: https://github.com/dsmorgan/patchbay/releases/tag/v0.1.1
[0.1.0]: https://github.com/dsmorgan/patchbay/releases/tag/v0.1.0
