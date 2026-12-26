# Upgrade

An upgrade keeps your data, and patchbay backs up its database first. These steps are for Docker
Compose. With Podman, follow [its own steps](podman.md#upgrade).

## Upgrade patchbay

1. Read the **Upgrade notes** in the [changelog](../CHANGELOG.md) for each release between yours and the
   new one. If yours is older than 0.49.0, [upgrade to 0.49 first](#upgrade-from-a-release-before-0490).

1. If the `.env` beside `compose.yaml` sets `PATCHBAY_VERSION` or `PATCHBAY_ENGINES`, set both to the
   new release. Otherwise, the next step gets the release that you already run.

1. Where `compose.yaml` is, run:

   ```sh
   docker compose pull && docker compose up -d
   ```

   If you built [your own plugin image](plugins.md#build-an-image-instead), run `docker compose build --pull` between the two.
   A folder of plugin wheels needs nothing.

1. Open **Ops**. The header shows the new release, and each source reports `[ok]` on the **Collect** tab after
   the first poll. **To review** lists what the upgrade needs from you. If the header still shows the old
   release, `.env` still names it.

1. Update the stack file, even if **Ops** doesn't ask for it, because it also sets the versions of
   LibreNMS's database and cache. Set `X.Y.Z` to the release that you now run:

   ```sh
   curl -fsSLO https://github.com/dsmorgan/patchbay/releases/download/vX.Y.Z/compose.yaml
   docker compose up -d
   ```

   If you run `compose.app.yaml`, use this download instead. The other file would add the engines:

   ```sh
   curl -fsSL -o compose.yaml https://github.com/dsmorgan/patchbay/releases/download/vX.Y.Z/compose.app.yaml
   ```

   This replaces `compose.yaml`. Your `.env` and `compose.override.yaml` stay.

## Know when a new release is out

Once a day, patchbay asks GitHub for the latest release, and **Ops** says when there is a newer one and
shows the commands. **Check now** asks at once. The request says nothing about your install. To turn it
off, open **Settings > Polling**, and clear **Check for new releases**.

## The automatic backup

Before a new release changes the database, patchbay writes a backup to `/data/backups`. Its name has both
releases, such as `pre-upgrade-0.52.0-to-0.90.0-20261212T214146Z.db`. patchbay keeps the last three, and
the newest one from before a minor upgrade. To keep one longer, [copy it off the host](backup.md).

If patchbay can't write the backup, it doesn't start, and it doesn't change the database. If the upgrade
fails partway, patchbay puts the backup back. In both cases, the log says why:

```sh
docker compose logs patchbay poller
```

## Which upgrades work

| From | To | Works |
|---|---|---|
| 0.49.0 or later | Any later release before 1.0, or 1.x | Yes, and you can skip releases |
| Before 0.49.0 | Any later release | Only [through 0.49](#upgrade-from-a-release-before-0490) |
| 1.x | A later 1.x | Yes, and you can skip releases |
| The last minor release of a major | The next major | Yes, and only from there |
| A release from 1.0 on | An earlier patch of the same minor, such as 1.2.3 to 1.2.1 | Yes |
| Any release | Any other earlier one | Only [with a backup](#go-back-to-an-earlier-release) |

Each release has the image tags `X.Y.Z` and `X.Y`, and from 1.0 also the major, such as `1`. `latest` can
move to a new major. If a compose file of your own uses `latest`, change it to `1` when 1.0 is out.

## Go back to an earlier release

An earlier release doesn't open a database that a later one has changed. To go back, you restore the backup
from before the upgrade, and **lose what changed since then**.

1. In the `.env` beside `compose.yaml`, set `PATCHBAY_VERSION` to the earlier release. If there's no `.env`,
   create it. Leave `PATCHBAY_ENGINES` as it is: the engines stay on the newer release.

   If you use a plugin, put its version for that release in place. For a plugin image, run
   `docker compose build --pull`.

1. Start the earlier release. It refuses the database, and changes nothing:

   ```sh
   docker compose up -d
   docker compose logs patchbay
   ```

1. Run the three commands that the log shows. They stop patchbay, restore the newest backup that this release
   can open, and start it.

If you go back to 0.49 or 0.50, the log names no backup. In `/data/backups`, find the newest
`pre-upgrade-<from>-to-...` file whose `<from>` is the release that you go back to, and
[restore it](backup.md#restore). Don't use the `--pre-upgrade` option for this: after several upgrades, it can
restore a database that the earlier release also refuses.

## Upgrade from a release before 0.49.0

patchbay refuses a database that 0.49.0 or later has never run on, and changes nothing. Run 0.49 once, and then
upgrade:

1. In the `.env` beside `compose.yaml`, note the value of `PATCHBAY_VERSION` if it's there, and set it to
   `0.49`. If there's no `.env`, create it. Leave `PATCHBAY_ENGINES` as it is.
1. Run `docker compose up -d`.
1. Open **Ops**, and wait until it shows a finished poll.
1. Put `.env` back as it was, and run `docker compose up -d` again.

With a compose file of your own, set the image tag of both patchbay services instead. With Podman, set `Image=`
in three units, as step 4 of [Go back](podman.md#go-back) shows.

**For a backup from before 0.49.0,** set the version to `0.49`, [restore the backup](backup.md#restore), and go
on with step 2. On a new host, install with `PATCHBAY_VERSION=0.49` in `.env`, and restore on its setup page.

## If patchbay doesn't start after an upgrade

Look for a line that starts with `[fail]`:

```sh
docker compose logs patchbay poller
```

It repeats, because Compose starts patchbay again and again. patchbay hasn't changed the database.

- **If it names a release to install,** install that one, or
  [go back](#go-back-to-an-earlier-release).
- **If it says that the database is damaged and lacks columns,** no release fixes that. If a backup works,
  the line names it: [restore it](backup.md#restore).
- **If it says that it can't lock a file,** the data folder is on a file system without `flock`, such as some
  network shares. Move it to a local disk.
