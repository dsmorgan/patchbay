# Snapshots

A snapshot is one HTML file that shows your network as patchbay last saw it: the
map, devices and ports, VLANs, subnets, endpoints, gateways, traffic graphs for
the last 24 hours, and the latest device configs. It opens in a browser with no
network, so you can use it when patchbay or its host is down.

Config secrets are redacted, but the file still describes your network. Treat it
as sensitive.

## Take a snapshot

Open **Snapshots** and select **Snapshot now**, or run:

```sh
docker compose exec patchbay patchbay snapshot
```

To take one every day, set **Daily snapshot at** on **Settings**, such as
`03:30`. The time zone is `TZ` in the `.env` file beside `compose.yaml`, UTC by
default.

## Copy snapshots off the host

A snapshot that only sits on the patchbay host is lost with it. patchbay can copy
each one to a share that a sync client or another machine reads.

1. In the `.env` file beside `compose.yaml`, set the folder:

   ```
   PATCHBAY_SHARE=/mnt/offsite/patchbay
   ```

   Without this, copies go to a Docker volume on the same host.

2. Create the folder, and make it writable by uid 10001, which patchbay runs as:

   ```sh
   sudo mkdir -p /mnt/offsite/patchbay
   sudo chown 10001:10001 /mnt/offsite/patchbay
   ```

   With rootless Docker, or if delivery fails on a Synology NAS, see
   [Fix a permission error](files.md#fix-a-permission-error).

3. Run `docker compose up -d`.
4. On **Settings**, under **Backups and snapshots**, turn on **Deliver snapshot
   copies to the share**. If **Settings** says "There is no share", your compose
   file doesn't mount `/share`.

For Podman, see
[Send snapshots to a host folder](podman.md#send-snapshots-to-a-host-folder). Backups never go to the share.

If you run your own compose file, mount a folder in both patchbay services and
set `PATCHBAY_SNAPSHOT_DELIVER_DIR` in [patchbay's env file](stack.md#edit-patchbays-env-file) to the
path inside the container. The variable wins over the switch on **Settings**.
Then run
`docker compose up -d`, or `docker compose restart patchbay poller` if you changed
only the env file.

## Check that delivery works

Do this after you set up the share, and again after you change the share or the
sync.

1. Take a snapshot. With the stack file, the output says `delivered to /share`, or
   `-> /share` from the command line. If it says neither, the switch is off or
   `/share` isn't mounted. `delivery failed` names the cause, usually a folder that
   uid 10001 can't write. The local copy still exists.
2. From another machine, look at the share. Expect `patchbay-latest.html` and a
   dated copy in this year's folder.
3. If a sync client copies the share onward, check that the file arrived there.
4. Stop patchbay with `docker compose down`, open the off-host
   `patchbay-latest.html`, and check the map and a device page. Then run
   `docker compose up -d`.
5. If you set a daily time, check the share again the next morning.

A snapshot that fails or isn't delivered raises the `snapshot-failed`
[alert](alerts.md). An Uptime Kuma transport doesn't carry it; a webhook does.

## Where the files are

Snapshots are written to `snapshots/` beside the database, or to
`PATCHBAY_SNAPSHOT_DIR` if you set it. The share has the same layout:

```
snapshots/
  patchbay-latest.html
  2026/
    patchbay-20261206-033000.html
    patchbay-20261206-141502-alert.html
```

`patchbay-latest.html` is the stable name to open or serve. Local files are
readable only by patchbay's user. Copies on the share are readable by everyone,
so point a sync client that runs as another user at the share.

Let patchbay create the year folders. A year folder that uid 10001 can't write,
or that is a symlink, doesn't work.

You can also download and delete snapshots on **Snapshots**. **Delete** removes
the delivered copy too.

## Take a snapshot on a critical alert

On **Settings**, turn on **Take a snapshot on a critical alert**. patchbay then
saves the state of the network when a critical alert raises, or an alert becomes
critical, in a file whose name ends in `-alert.html`. A silenced alert takes none.

| Setting | Default | Meaning |
|---|---|---|
| Wait between alert snapshots | 60 minutes | At most one alert snapshot in this time. `0` means no wait |
| Alert snapshots to keep | 10 | The newest ones. `0` keeps all |

## Retention

After each snapshot, patchbay deletes old ones, both locally and on the share.
**Snapshots to keep** on **Settings** sets how many days, weeks, months, and
years to keep, and whether to keep the first one ever. The default is 30 days, 12
months, 3 years, and the first. **Keep every snapshot instead** turns deletion
off.

- patchbay keeps the first snapshot of each period, so extra snapshots that you
  take don't push out the daily ones. It also keeps the newest one until the next.
- Periods count back from the newest snapshot, including periods with none.
- An empty field keeps nothing for that period. `0` keeps every period.
- Alert snapshots have their own count, above.

The **Snapshots** page shows why each file is kept. If you lower a number, the
files that no longer qualify go after the next snapshot.

In the [settings file](settings-file.md), write the terms as one string, such as
`snapshot_keep = "30,12m,3y,first"`:

| Term | Keeps the first snapshot of |
|---|---|
| `30` or `30d` | Each of the last 30 days |
| `8w` | Each of the last 8 weeks, Monday to Sunday |
| `12m` | Each of the last 12 months |
| `3y` | Each of the last 3 years |
| `first` | All time |

`"0"` keeps every snapshot.

## Space

The default keeps about 46 files. At about 5 MB each, allow at least 250 MB, plus
space for alert snapshots. A sync client's trash or version history can also
count deleted files against your quota.
