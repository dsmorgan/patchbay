# Settings

Use **Settings**, the gear at the bottom of the side rail, to set up what patchbay
reads, add what it can't discover, and choose how it behaves.

## Find a setting

A row of tabs opens each section. **Find a setting**, at the right end of the row,
searches all of them.

| Tab | What you set there | More |
|---|---|---|
| Sources | The systems that patchbay reads | [Data sources](sources.md) |
| Devices | Monitored devices, discovered neighbors, and device roles | [Devices](devices.md) |
| SNMP | The SNMP credentials that devices share | [Devices](devices.md) |
| Logins | Config backup logins and SSH host keys | [Config backup](config-backup.md) |
| Cables | Cables, other names, unmanaged switches, and management controllers | [Cables and other facts](declarations.md) |
| Internet | Internet lines, and lines slower than their port | [Cables and other facts](declarations.md) |
| VLANs | Trunks that carry only some VLANs, and the order on **Routed** | [Cables and other facts](declarations.md) |
| Panels | Patch panels | [Cables and other facts](declarations.md) |
| Polling | The time between polls, LibreNMS options, and the release check | This page |
| Backups | Database backups, snapshots, and config versions to keep | [Back up and restore](backup.md), [Snapshots](snapshots.md) |
| Sign-in | The password, the sign-in lifetime, and the MCP token | [Sign-in](sign-in.md), [MCP](mcp.md) |
| File | Import, export, and recent changes | [The settings file](settings-file.md) |

## Change a setting

Add, edit, or delete an entry, and select **Save**. patchbay uses the change from the
next poll, with no restart. If something is wrong, patchbay saves nothing and says what
to fix.

- **Names:** the inputs suggest what patchbay has discovered, and accept any other name.
  An entry marked **not discovered** is fine for something that patchbay can't see.
  Otherwise, check the spelling.
- **Shortcuts:** a device's page, **Topology**, and **Routed** have links that open
  **Settings** with the port, device, or network filled in, such as **Add a cable**.
  Nothing is saved until you select **Save**.
- **"A link filled this in"** means that you didn't come straight from a patchbay page.
  Someone may have sent you the link, so check the values before you save.
- **History:** **Recent changes** on the **File** tab shows who changed what, and the
  values before and after. patchbay keeps the last 1,000 changes.

Data sources, devices, and logins also need you to be signed in: see
[Who can edit sources](sources.md#who-can-edit-sources).

## Where settings are kept

- **The database** has everything on **Settings**. It's the only copy unless you export
  your settings, so [back it up](backup.md).
- **The env file** has what patchbay needs to start, such as HTTPS, and sign-in if you
  set it there. See [Environment variables](environment.md).

## Choose how often patchbay polls

**Time between polls**, on the **Polling** tab, is how long the poller waits after one
poll before it starts the next. The default is 300 seconds. You can choose from 1 second
to a day (86400).

To poll now, select **Poll all sources** on **Ops**, or run:

```sh
docker compose exec patchbay patchbay poll
```

One poll runs at a time. If another one is running, the button says so, and the command
waits for it. If **Last poll** on **Ops** is much older than your time between polls, the
poller isn't running: see [Troubleshoot](troubleshoot.md).

If you run patchbay from a checkout, start `patchbay poller`, or schedule `patchbay poll`
with cron, systemd, or launchd. Without one of them, nothing polls. `patchbay poll` also
takes the daily backup and snapshot when they're due.

## Other polling options

| Setting | Default | What it does |
|---|---|---|
| Collect discard rates from LibreNMS | Off | Stores discard rates, at the cost of one more request in each poll for each port on a known cable. No page or alert uses them yet |
| Pin LibreNMS devices to their DNS addresses | Once | Keeps monitoring working while DNS is down. See [DNS outages](dns-outage.md) |
| Check for new releases | On | Asks GitHub once a day. See [Upgrade](upgrade.md) |

## Set the time zone

Pages and snapshots show the server's local time, and the daily backup and snapshot run
by it. The default is UTC. To change it:

1. Put a time zone name in the `.env` file beside the stack file:

   ```sh
   TZ=America/New_York
   ```

1. Run `docker compose up -d`. A `restart` doesn't apply the change.
1. On the **Backups** tab, check the zone after "Backs up every day at", and check that new times
   on patchbay's pages match your clock. With a mistyped name, patchbay shows UTC time under a
   wrong label, with no error.

With Podman, put `TZ` in `~/.config/patchbay/.env`: see [Podman](podman.md).

Exports, backup file names, and MCP answers always use UTC.

## Address scopes

Every address in the address lists has a scope:

| Scope id | Shown as | Range and reference |
|---|---|---|
| `ipv4-private` | IPv4 private | RFC 1918: 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 ([RFC 1918](https://www.rfc-editor.org/rfc/rfc1918)) |
| `ipv4-shared` | IPv4 shared | 100.64.0.0/10, carrier-grade NAT and some overlay networks ([RFC 6598](https://www.rfc-editor.org/rfc/rfc6598)) |
| `ipv4-public` | IPv4 public | other listed IPv4 unicast; special-purpose ranges per the [IANA IPv4 Special-Purpose Address Registry](https://www.iana.org/assignments/iana-ipv4-special-registry/iana-ipv4-special-registry.xhtml) |
| `ipv6-ula` | IPv6 unique local | fc00::/7 ([RFC 4193](https://www.rfc-editor.org/rfc/rfc4193)) |
| `ipv6-global` | IPv6 global | other listed IPv6 unicast; special-purpose ranges per the [IANA IPv6 Special-Purpose Address Registry](https://www.iana.org/assignments/iana-ipv6-special-registry/iana-ipv6-special-registry.xhtml) |

Loopback, unspecified, multicast, and link-local addresses are not listed.

Two global settings on the **Addresses** tab choose the filters for every source
and surface:

- **Show address scopes** (`address_scopes`): which scopes appear on device,
  client, and guest pages, search, snapshots, and MCP. All are on by default.
- **Judge these address scopes in drift** (`address_drift_scopes`): which scopes
  count in drift and address holders. All are judged by default.

The address popover groups addresses by scope and shows a count for each group;
the show filter applies before counting.
