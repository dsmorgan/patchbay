# patchbay documentation

New here? [Install patchbay](install.md), and then [finish the setup](setup.md).

## Install

- [Install patchbay](install.md) with Docker Compose, and set the first password.
- [Finish the setup](setup.md): your first devices, with switches or a UniFi controller.
- [Use your own LibreNMS and Oxidized](own-engines.md), or move from them to the stack's.
- [Run patchbay with Podman](podman.md): install, change, upgrade, and remove it.
- [Run patchbay on a Synology NAS](synology.md): the folder, and restarts after a DSM update.
- [The stack file](stack.md): the services, `.env`, the env file, your own changes, and removal.
- [Files, volumes, and permissions](files.md): copy files in and out, and use a folder on the host.

## Operate

- [Use HTTPS or a reverse proxy](https.md), and limit the names that patchbay answers to.
- [Sign-in and passwords](sign-in.md): change or reset the password, or use a sign-in provider.
- [Back up and restore](backup.md): backups, the key file, and a move to a new host.
- [Upgrade](upgrade.md), or go back to an earlier release.
- [Troubleshoot](troubleshoot.md): where to look when something doesn't work.

## Configure

- [Settings](settings.md): what each tab is for, how often patchbay polls, and the time zone.
- [Devices](devices.md): add, change, pause, and delete monitored devices, and choose their roles.
- [Set up SNMP and SSH on your devices](device-setup.md): ICX, Netgear, Cisco, VyOS, and others.
- [Config backup](config-backup.md): logins, models, SSH host keys, and failed backups.
- [Data sources](sources.md): add a system that patchbay reads, and the account that it needs.
- [OPNsense](opnsense.md), [pfSense](pfsense.md), and [UniFi](unifi.md): how to connect each one.
- [Cables and other facts you add](declarations.md): what nothing on your network reports.
- [Install a plugin](plugins.md) for a source that patchbay doesn't have.
- [The settings file](settings-file.md): import, export, and the name of every setting.
- [Environment variables](environment.md): every variable that patchbay reads.

## Use

- [Alerts and notifications](alerts.md): the rules, Uptime Kuma, webhooks, and silences.
- [Snapshots](snapshots.md): a copy of your network that opens without patchbay.
- [Keep monitoring through a DNS outage](dns-outage.md): pin LibreNMS devices to addresses.
- [Connect an AI assistant (MCP)](mcp.md): let it answer questions about your network.

## Contribute

- [Contributing](../CONTRIBUTING.md): what to know before you send a change.
- [Architecture](architecture.md): the parts, and how patchbay works out the network.
- [Writing a collector](collectors.md): the plugin contract. Its details are in `dev/plugin-*.md`.
- [Add support in patchbay's own code](dev/in-tree.md): a vendor quirk, a parser, or a source.
- [Where hosts are placed](dev/host-placement.md) on the maps.
- Inside the stack: the [database](dev/database.md), the [engines](dev/engines.md), and their
  [credentials](dev/credentials.md).
- [Releasing](dev/releasing.md): the steps of a release.
- [Decisions](adr/), one file for each.
- The [changelog](../CHANGELOG.md), and [older releases](changelog-archive.md).
