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
| Statistics | Device graphs and optional port-rate polling | This page |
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

## Statistics backend

The **Statistics** tab chooses where device graphs and optional port rates come from.
**LibreNMS** is the default and keeps the current behavior. Choose **Grafana** to query a
Prometheus-compatible datasource (for example VictoriaMetrics) through Grafana.

- Add a **Grafana** data source with its address and a read-only service-account token,
  then set **Grafana datasource UID** to the datasource's UID (such as `mimir`).
- Graphs are rendered by Grafana's `/render/d-solo/<uid>/...` image endpoint (served by the
  standalone `grafana-image-renderer` service that Grafana reaches through
  `[rendering] server_url`). The dashboard named by **Grafana dashboard UID** (default
  `patchbay`) needs four timeseries panels, each with a textbox variable `expr` as its
  target expression and `title` as its title (`{{series}}` as the legend): `panelId=1`
  for bits/s (`Bps`, port traffic), `panelId=2` for packets/s (`pps`, unicast packets,
  errors, and discards), `panelId=3` for percent (CPU, memory, storage), and `panelId=4`
  for Celsius (temperature). Import [grafana-dashboard.json](grafana-dashboard.json) for
  this dashboard; its UID is `patchbay`. Patchbay passes the full PromQL in `var-expr`
  and the device/interface name in `var-title`; TX/Out traffic is negated in the query so
  it draws below the axis. If the backend is unreachable or has no data for a
  device/interface, the graph or section is omitted; snapshots embed rendered images as
  data URIs.
- **Poll port rates from the statistics backend** is off by default. When on, the poll
  writes per-port bit rates, errors, and discards from the `snmp` job into `rate_history`
  and the ports' current rates (only interfaces already in patchbay; container/virtual
  interfaces are ignored). Existing collectors keep writing their rates either way. The
  poll shows as source `grafana` on `/ops`.
- The backend is extensible: adapters register in `src/patchbay/stats/` and can declare
  their own settings, data source, connection test, graphs, and optional rate polling,
  so a direct Prometheus/VictoriaMetrics adapter can be added without core changes.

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
