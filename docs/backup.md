# Back up and restore

patchbay backs up its database every day, but onto the same volume as the database. If you lose the
volume, you lose both. So copy these to another place:

| What | How often | How |
|---|---|---|
| [The key file](#copy-the-key-file) | Once | On the command line |
| [A backup](#make-a-backup) | Now and then | On **Ops** |
| [The config history](files.md#copy-the-config-history) of your switches | Now and then | On the command line |
| Your files beside `compose.yaml`: `.env`, `compose.override.yaml`, and what it mounts, such as `plugins` | When you change them | Copy them |
| Files that you put in `/data`: the env file, and certificates in `/data/tls` | When you change them | [Copy a file out](files.md#copy-a-file-out) |

> **Keep the key file apart from the backups.** A backup holds your saved credentials, encrypted, and
> the key file decrypts them. Someone who has both can read every one.

A backup holds your settings, devices, alert rules, password, and history. It doesn't hold LibreNMS's
graphs and event log, or the config history in Oxidized.

Run the commands where `compose.yaml` is. Podman's commands follow where they differ.

## Make a backup

On **Ops**, under **Backups**, select **Back up now**, and then **Download a backup**. patchbay keeps
the newest five that you make this way.

On the command line, or if sign-in is off, make one and copy it out. The first command prints the name
of the file:

```sh
docker compose exec patchbay patchbay backup /data/backups/
docker compose cp patchbay:/data/backups/NAME.db ./
```

With Podman:

```sh
podman exec patchbay patchbay backup /data/backups/
podman cp patchbay:/data/backups/NAME.db ./
```

- **Don't copy `patchbay.db` itself.** While patchbay writes, the copy can be damaged.
- **Encrypt a backup before you give it to a service that you don't control.** Besides the encrypted
  credentials, it holds secrets such as the key that signs sessions. If someone else gets a copy, select
  **Sign out everywhere** on **Settings > Sign-in**, and change the password.
- patchbay never deletes a backup that the command made. Delete old ones, or they fill the disk.

## Change the daily backup

patchbay backs up to `/data/backups` every day at 03:00, in the time zone that `TZ` sets, and keeps the
newest seven. To change the time or the number, or to turn it off, open **Settings > Backups**.

If a backup fails, **Ops** says so and says why, and patchbay tries again an hour later. The usual cause
is a full disk: patchbay skips a backup that would leave less than 64 MiB free.

An upgrade makes a backup of its own: see [Upgrade](upgrade.md#the-automatic-backup).

## Copy the key file

The key file, `/data/patchbay.key`, decrypts the credentials and webhook URLs that you saved. Without it,
a restore brings back everything else, and you enter those again.

```sh
docker compose cp patchbay:/data/patchbay.key ./patchbay.key
chmod 600 patchbay.key
```

With Podman, the first command is `podman cp patchbay:/data/patchbay.key ./patchbay.key`.

Move the copy to a password manager, for example, and delete the local file. One copy is enough, because
patchbay never changes the key file. If a job copies your whole `data` folder, leave the key file out of
it.

## Restore

A restore replaces the database, so you lose what changed since the backup. It doesn't change the key file,
LibreNMS's data, or the config history. The backup can be from this release or an earlier one, back to
0.49.0. For an older one, see
[A backup from before 0.49.0](upgrade.md#upgrade-from-a-release-before-0490).

On a new install without a password yet, use [the setup page](#move-to-a-new-host) instead.

1. If patchbay still runs, [make a backup](#make-a-backup) first, and [copy the key file](#copy-the-key-file).
   The restore keeps no copy of the database that it replaces.

1. Find the backup:

   ```sh
   docker compose run --rm patchbay ls /data/backups
   ```

   If yours is somewhere else, [put it in](files.md#put-a-file-in) as `/data/restore.db`, and use that path
   in the next step.

1. Stop both services, and restore. If you run `patchbay mcp`, stop it too:

   ```sh
   docker compose stop patchbay poller
   docker compose run --rm patchbay patchbay restore /data/backups/NAME.db
   ```

1. If the backup is from an install with another key file,
   [put that key file in](files.md#put-a-file-in) as `/data/patchbay.key` now, before you start.
   This replaces the key file that's there, so copy that one out first, under another name.

1. Start patchbay:

   ```sh
   docker compose up -d
   ```

1. Open **Ops**, wait for a poll, and check that **Settings > Sources** lists no credential that patchbay
   can't read. If you made `/data/restore.db`, delete it, because it holds secrets:

   ```sh
   docker compose exec patchbay rm -f /data/restore.db
   ```

With Podman, set `X.Y.Z` to the release that you run:

```sh
podman run --rm -v patchbay-data:/data ghcr.io/dsmorgan/patchbay:X.Y.Z ls /data/backups
systemctl --user stop patchbay
podman run --rm -v patchbay-data:/data ghcr.io/dsmorgan/patchbay:X.Y.Z patchbay restore /data/backups/NAME.db
systemctl --user start patchbay
```

The command checks the backup before it replaces anything, and refuses while patchbay runs. It needs free
space for one more copy of the backup. Never copy a file over the database yourself.

### Which password works after a restore

**You keep the password that you have now,** and the MCP token, not the ones in the backup. If you don't
know it, [reset it](sign-in.md#reset-a-lost-password).

If the database is missing, you get the backup's password instead. If it's damaged, the command refuses, and you
add `--with-backup-signin`. In both cases, if you don't know the backup's password, reset it after the start. If
the backup holds none, patchbay asks for a new one at `/setup`.

To take the backup's password and token instead, add `--with-backup-signin` after `patchbay restore`. A
sign-in that you ended after the backup can then work again, so select **Sign out everywhere** on
**Settings > Sign-in** afterward. If the backup holds no password, you keep the present one.

## Move to a new host

1. Stop patchbay on the old host after you make the last backup, or both poll and send alerts.
1. Copy your own files from beside `compose.yaml` to the new folder: `.env`, `compose.override.yaml`, and
   what it mounts, such as your `plugins` folder.
1. [Install patchbay](install.md#install-with-docker-compose) in that folder on the new host, and open the
   setup page. Don't set a password.
1. Under **Restore from a backup**, enter the setup code, and select **Continue**.
1. Choose the backup and the key file, and select **Restore**. patchbay checks both before it replaces
   anything.
1. Read the list on the page before you go on, because it isn't shown again. It says what is left to do.
1. Sign in with the backup's password. If the backup holds none, the page asks you for a new one. The next poll
   adds your devices to the monitoring engine.
1. Bring over what a backup doesn't hold:

   - The [config history](files.md#copy-the-config-history) of your switches.
   - The [env file](stack.md#edit-patchbays-env-file), and certificates in `/data/tls`. Data sources
     that were only in the env file are missing until you add them.

   LibreNMS starts again without its graphs, event log, and any device types that you set in it.

**Restore on the command line instead** in these cases:

- The page warns that the connection isn't encrypted, and you don't trust the network. The upload has the
  key file in it.
- The backup is larger than 4 GiB.
- You lost the key file. The page needs it if the backup has saved credentials, and the command doesn't.

To do that, [put both files in](files.md#put-a-file-in), and [restore](#restore). patchbay then asks for a
new password at `/setup`, with a new code from the log.

## If the key file is missing or wrong

**Settings > Sources** lists the sources and webhooks whose credentials patchbay can't read. patchbay
doesn't connect to those, and keeps the data that it has. Everything else works. Do one of these, not both:

- **If you have a copy of the key file,** [put it back](files.md#put-a-file-in) as `/data/patchbay.key`,
  and run `docker compose restart patchbay poller`. This replaces the key file that's there, so copy that one
  out first, under another name. The list then goes away. If it doesn't, the copy is from
  another install, or from before the key file was replaced.
- **If the key file is gone for good,** enter each credential again on **Settings**, and each webhook URL
  on **Alerts**. patchbay makes a new key file when you save the first one. If it
  refuses, see [If the key file is lost](settings-file.md#if-the-key-file-is-lost). Then [copy the new key file](#copy-the-key-file) off the host.

  If the file is there but damaged, rename it first, because patchbay never replaces a key file:

  ```sh
  docker compose exec patchbay mv /data/patchbay.key /data/patchbay.key.damaged
  ```
