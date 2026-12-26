# Files, volumes, and permissions

patchbay keeps its files in Docker volumes, which need no setup. Use this page to copy a file in
or out, to use a folder on the host in place of a volume, or to fix a permission error.

Run the commands where `compose.yaml` is. For Podman's volumes, see also
[Run patchbay with Podman](podman.md).

## What each volume holds

| Volume | Path in the container | What it holds |
|---|---|---|
| `data` | `/data` | patchbay's database, key file, backups, snapshots, and env file |
| `share` | `/share` | Snapshot copies that leave the host |
| `configs` | `/run/patchbay/configs` | The config backup engine's files, with your switches' config history in `repo/` |
| `dbdata`, `lnms_data` | | LibreNMS's database, files, and graphs |
| `engine-secrets` | | The password of LibreNMS's database. Back it up and restore it together with `dbdata` |

The stack makes the content of the other volumes again when it's gone. `docker compose down`
keeps every volume, and `docker compose down -v` deletes them all.

[Back up and restore](backup.md) says what to copy off the host.

## Copy a file out

This copies the env file, if you made one:

```sh
docker compose cp patchbay:/data/.env ./patchbay.env
```

The copy belongs to you. It works while patchbay runs, and after `docker compose stop`, but not after
`docker compose down`. With Podman, while patchbay runs:

```sh
podman cp patchbay:/data/.env ./patchbay.env
```

If it's stopped, with `X.Y.Z` set to your release:

```sh
podman run --rm -v patchbay-data:/data --entrypoint cat ghcr.io/dsmorgan/patchbay:X.Y.Z \
  /data/.env > patchbay.env
```

## Put a file in

Don't use `docker compose cp` for this: patchbay can't read a file that it puts in. This command
gives the file to patchbay's user, with mode 600:

```sh
docker compose run --rm --no-deps -T --entrypoint sh patchbay \
  -c 'umask 077; cat > /data/restore.db' < restore.db
```

With Podman, set `X.Y.Z` to the release that you run:

```sh
podman run --rm -i -v patchbay-data:/data --entrypoint sh ghcr.io/dsmorgan/patchbay:X.Y.Z \
  -c 'umask 077; cat > /data/restore.db' < restore.db
```

For another file, change both names, such as `/data/patchbay.key` and `patchbay.key`. The command
replaces a file that has the same name.

- **Never write `/data/patchbay.db` this way.** That can damage the database. To put a backup
  back, [restore it](backup.md#restore).
- After you put in the env file or the key file, run `docker compose restart patchbay poller`,
  or `systemctl --user restart patchbay` with Podman.

## Copy the config history

Your switches' config history is a git repository, `repo` in the `configs` volume. To copy it out:

```sh
mkdir -p configs-backup
docker compose cp config-backup:/home/oxidized/.config/oxidized/repo configs-backup/
```

With Podman, the second command is
`podman cp patchbay-config-backup:/home/oxidized/.config/oxidized/repo configs-backup/`.

The copy holds your device configs, so keep it as safe as a backup.

To put it back, for example on a new host, with Docker Compose:

1. Stop the engine, and move the history that's there now out of the way:

   ```sh
   docker compose stop config-backup
   docker compose run --rm --no-deps --user oxidized --entrypoint mv config-backup -T \
     /home/oxidized/.config/oxidized/repo /home/oxidized/.config/oxidized/repo-before
   ```

   If `mv` says that there is no `repo`, go on. If it says that `repo-before` isn't empty, use
   another name, such as `repo-before-2`.

   **Don't skip the move.** A copy over an existing `repo` loses the versions in it.

1. Copy yours in, and start the engine:

   ```sh
   docker compose cp configs-backup/repo config-backup:/home/oxidized/.config/oxidized/
   docker compose start config-backup
   ```

1. If the log says that patchbay can't read the config history, run `docker compose restart config-backup`.

The copy replaces the history, and doesn't merge with it. Versions from after the copy are only in
`repo-before`, which patchbay doesn't show. patchbay can read the copy once at least one device has
a config backup login.

## Move a volume to a folder

A folder on the host is easier to reach with your own tools. Copy the files before you set the key:
the key alone starts patchbay on an empty folder.

1. Stop both services, and copy the files. Don't start patchbay between the steps:

   ```sh
   docker compose stop patchbay poller
   mkdir data && docker compose cp patchbay:/data/. data
   ```

1. Give the folder to patchbay's user, uid 10001. With rootless Docker, use the
   [other command](#rootless-docker-and-podman):

   ```sh
   sudo chown -R 10001:10001 data
   sudo chmod 700 data
   ```

1. Set the folder in the `.env` beside `compose.yaml`, and start. The value needs the `./` or a
   full path:

   ```sh
   echo 'PATCHBAY_DATA=./data' >> .env
   docker compose up -d
   ```

1. Open patchbay, and check that your sources and devices are there. If it asks for a setup code,
   the folder has no database: run `docker compose down`, remove the line from `.env`, and start
   again. The volume still has everything.

1. Once you have a backup and everything works, you can delete the old volume. Its name starts with
   the name of the folder that holds `compose.yaml`. Find it, and delete only the one that ends in
   `_data`, because this can't be undone:

   ```sh
   docker volume ls
   docker volume rm <folder>_data
   ```

   If Docker says that the volume is in use, patchbay still runs on it. Don't delete it. Check that
   `PATCHBAY_DATA=./data` is on a line of its own in `.env`, and run `docker compose up -d` again.

The other two volumes move the same way. Make the folder, and give it to the owner in the last column:

| Volume | Key | Stop | Copy | Owner |
|---|---|---|---|---|
| `share` | `PATCHBAY_SHARE` | `patchbay poller` | `docker compose cp patchbay:/share/. share` | `10001:10001` |
| `configs` | `PATCHBAY_CONFIGS` | `config-backup patchbay poller` | `docker compose cp config-backup:/home/oxidized/.config/oxidized/. configs` | `30000:30000` |

To go back to the `data` volume, first copy [a backup](backup.md#make-a-backup) and
[the key file](backup.md#copy-the-key-file) out. Then remove the key from `.env`, run
`docker compose up -d`, and [restore both](backup.md#restore). The volume can still hold an old
database, so don't skip the restore.

## Fix a permission error

patchbay runs as uid and gid 10001, and never changes the owner of a file. Volumes work as they
are. A folder on the host must belong to uid 10001, or patchbay doesn't start, and its log says
`running as uid 10001, which cannot use`. With patchbay stopped, run:

```sh
sudo chown -R 10001:10001 data
sudo chmod 700 data
```

Anything else that you mount for patchbay to write, such as a folder for
[snapshots](snapshots.md), needs the same owner. Don't put that folder inside `data`: other users
can't open `data`, so a sync job couldn't read it.

If the log says that patchbay can't undo a write that was cut off, the cause is often the same:
see [After a power loss](troubleshoot.md#after-a-power-loss).

### Synology and other hosts with ACLs

If `ls -ld data` shows a `+` after the mode, an ACL blocks patchbay even with the right owner. Stop
patchbay, remove the ACL, and set the owner and modes:

```sh
sudo find data -exec synoacltool -del {} \;    # on other hosts: sudo setfacl -bR data
sudo chown -R 10001:10001 data
sudo find data -type d -exec chmod 700 {} \;
sudo find data -type f -exec chmod 600 {} \;
```

A job on the host that reads files in `data` then has to run as root or as uid 10001.

### Rootless Docker and Podman

In a rootless install, uid 10001 in the container is another uid on the host, so `sudo chown` gives
the folder to the wrong user. With patchbay stopped, run this instead:

```sh
chmod 700 data
# Docker
docker run --rm --user 0:0 --entrypoint chown -v "$PWD/data:/data" ghcr.io/dsmorgan/patchbay -R 10001:10001 /data
# Podman
podman unshare chown -R 10001:10001 data
```

You can't open the folder as yourself after that. [Copy files out](#copy-a-file-out) instead.

### Run as your own user

With `compose.app.yaml` only, patchbay can run as you, so that you own the files in `data`. The
engines in `compose.yaml` need uid 10001. In `compose.override.yaml`, set the output of `id -u` and
`id -g` for both services:

```yaml
services:
  patchbay:
    user: "1000:1000"
  poller:
    user: "1000:1000"
```

This needs folders on the host in place of both volumes:
[move `data` and `share`](#move-a-volume-to-a-folder) first. With patchbay stopped, run
`sudo chown -R "$(id -u):$(id -g)" data share`. Don't use `0:0`: patchbay would run as root.
