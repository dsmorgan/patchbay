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
`03:30`. The time follows `TZ`.

## Copy snapshots off the host

A snapshot that only sits on the patchbay host is lost with it. patchbay can copy
each one to a share that a sync client or another machine reads.

1. In the `.env` file beside `compose.yaml`, set the folder:

   ```
   PATCHBAY_SHARE=/mnt/offsite/patchbay
   ```

2. Make the folder writable by uid 10001, which patchbay runs as:

   ```sh
   sudo chown 10001:10001 /mnt/offsite/patchbay
   ```

3. Run `docker compose up -d`.
4. On **Settings**, under **Backups and snapshots**, turn on **Deliver snapshot
   copies to the share**. If **Settings** says "There is no share", your compose
   file doesn't mount `/share`.

For Podman, see [Podman](podman.md). Backups never go to the share.

If you run your own compose file, mount a folder in both patchbay services and
set `PATCHBAY_SNAPSHOT_DELIVER_DIR` in [patchbay's env file](stack.md) to the
path inside the container. The variable wins over the switch on **Settings**.
Restart both services.

## Check that delivery works

Do this after you set up the share, and again after you change the share or the
sync.

1. Take a snapshot. The output ends with `delivered to <folder>`, or `-> <folder>`
   from the command line. `delivery failed` names the cause, usually a missing
   mount or a folder that uid 10001 can't write. The local copy still exists.
2. From another machine, look at the share. Expect `patchbay-latest.html` and a
   dated copy in this year's folder. A leftover `.part` file is an interrupted
   copy.
3. If a sync client copies the share onward, check that the file arrived there.
4. Stop patchbay with `docker compose down`, open the off-host
   `patchbay-latest.html`, and check the map and a device page. Then run
   `docker compose up -d`.
5. If you set a daily time, check the share again the next morning.

A failed daily or alert snapshot raises the `snapshot-failed`
[alert](alerts.md).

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
saves the state of the network when a critical alert raises, or an alert becomes critical, in a file whose name
ends in `-alert.html`. A silenced alert takes none.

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

In the [settings file](settings-file.md), `snapshot_keep` is a list such as
`30,12m,3y,first`:

| Term | Keeps the first snapshot of |
|---|---|
| `30` or `30d` | Each of the last 30 days |
| `8w` | Each of the last 8 weeks, Monday to Sunday |
| `12m` | Each of the last 12 months |
| `3y` | Each of the last 3 years |
| `first` | All time |

A bare `0` keeps every snapshot.

## Space

The default keeps about 46 files. At about 5 MB each, allow at least 250 MB, plus
space for alert snapshots. A sync client's trash or version history can also
count deleted files against your quota.
