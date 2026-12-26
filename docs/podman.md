# Run patchbay with Podman

Each release attaches `patchbay-quadlet.tar.gz`: the whole stack (patchbay,
its poller, and the monitoring and config backup engines) as Podman
[Quadlet](https://docs.podman.io/en/latest/markdown/podman-systemd.unit.5.html)
units. One unit, `patchbay`, starts, stops, and restarts the stack. If you run
Docker, use the [quick start](deployment.md#quick-start) instead.

CI (`podman-boot`) runs these commands rootless on Podman 4.9, except the
drop-ins and the rootful install.

## Requirements

- Podman 4.9 or later, with the netavark network backend (the units use
  network aliases that the CNI backend lacks):

  ```sh
  podman --version
  podman info --format '{{.Host.NetworkBackend}}'   # prints netavark
  ```

- systemd, and (rootless) a subordinate ID range for your user:
  `grep "^$USER:" /etc/subuid /etc/subgid`.
- Keep Podman's default user namespace. Never set `UserNS=auto` in a unit or
  drop-in: the units share volumes, and uid 10001 has to be the same user in
  each.

## Install

1. Keep your user's systemd manager running after you log out:
   `loginctl enable-linger`.

1. Download the bundle, and extract it where Quadlet reads a user's units:

   ```sh
   mkdir -p ~/.config/containers/systemd
   rm -f patchbay-quadlet.tar.gz && \
   curl -fsSLO https://github.com/dsmorgan/patchbay/releases/latest/download/patchbay-quadlet.tar.gz && \
   tar -xz -C ~/.config/containers/systemd -f patchbay-quadlet.tar.gz
   ```

1. Start the stack. The first start pulls the images, which can take several
   minutes. A unit can restart a few times while the monitoring database
   starts; that is expected.

   ```sh
   systemctl --user daemon-reload
   systemctl --user start patchbay
   ```

1. Read the setup code, then open `http://<this host>:8113/setup`, enter it,
   and choose a password:

   ```sh
   podman logs patchbay
   ```

   After a restart, use `journalctl --user -u patchbay`. To set the password
   from the host, or to reset a forgotten one, run:

   ```sh
   podman exec -it patchbay patchbay access set-password
   ```

1. The setup wizard ends with the key file. Copy it off the host (add `sudo`
   for a rootful install), store it apart from your backups, and delete the
   local copy:

   ```sh
   podman cp patchbay:/data/patchbay.key ./patchbay.key
   chmod 600 patchbay.key
   ```

   `patchbay backup` leaves the key out, so without it a restore asks for
   every credential again. See
   [Back up the key file](deployment.md#back-up-the-key-file).

1. If the page doesn't open from another machine, the host firewall blocks the
   port (firewalld is on by default on Fedora and RHEL):

   ```sh
   sudo firewall-cmd --add-port=8113/tcp
   sudo firewall-cmd --runtime-to-permanent
   ```

   With `ufw`, run `sudo ufw allow 8113/tcp`.

Only the `patchbay` unit publishes a port. Unlike Compose, a crash of the
`patchbay` container restarts the whole stack (every other unit is
`PartOf=patchbay.service`). systemd stops each unit normally first, and the
stack comes back by itself in about half a minute.

### Check health

```sh
systemctl --user list-units 'patchbay*'
podman ps
podman healthcheck run patchbay    # prints nothing and exits 0 when healthy
```

**Ops** shows each engine's health. To read an engine's log:

```sh
journalctl --user -u patchbay-monitor -u patchbay-monitor-poller -e
journalctl --user -u patchbay-config-backup -e
```

To rotate the monitoring engine's database password, ask on **Ops**, then
restart the engine with the command that it shows:

```sh
systemctl --user restart patchbay-monitor patchbay-monitor-poller
```

## Local changes

A release replaces the units, so don't edit the extracted files, except the
`Image=` line that [Go back](#go-back) sets. Override a unit instead:

- **Podman 5.0 and later: a drop-in.** Create `patchbay.container.d/local.conf`
  beside the unit, with only the keys you change:

  ```ini
  [Service]
  TimeoutStartSec=900
  ```

  An upgrade keeps the drop-in, so a drop-in that sets `Image=` pins that unit
  to a release: update or remove it at each upgrade. A list key such as
  `PublishPort=` adds to the unit's list, so change the port with a full copy.

- **Podman 4.9: a full copy.** Quadlet uses the first file of a name that it
  finds, and reads the user's directory before the system's directory for
  users. Extract the bundle into the system's directory, and copy only the
  units you change into the user's:

  ```sh
  uid=$(id -u)
  sudo mkdir -p /etc/containers/systemd/users/$uid
  sudo rm -f /etc/containers/systemd/users/$uid/patchbay*.container /etc/containers/systemd/users/$uid/patchbay*.volume /etc/containers/systemd/users/$uid/patchbay*.network
  sudo tar -xz -C /etc/containers/systemd/users/$uid -f patchbay-quadlet.tar.gz
  mkdir -p ~/.config/containers/systemd
  rm -f ~/.config/containers/systemd/patchbay*.container ~/.config/containers/systemd/patchbay*.volume ~/.config/containers/systemd/patchbay*.network
  cp /etc/containers/systemd/users/$uid/patchbay.container ~/.config/containers/systemd/
  ```

  Edit the copy, then `systemctl --user daemon-reload` and
  `systemctl --user restart patchbay`. An upgrade leaves the copy alone, so
  `diff` it against the new unit in the system's directory.

A unit that you override stops following the release: check it after each
upgrade.

`~/.config/patchbay/.env` is optional, and every unit except `patchbay-init`
reads all of it (for example, `TZ=Europe/Berlin`). Set `TZ` here, not in a
drop-in, so that `patchbay` and the poller use the same zone. Don't put a secret in it.
The Compose file's other keys, such as `PATCHBAY_PORT`, do nothing here. The
units create an empty `.env` and `init.env` on first start.

### Install a plugin

A plugin adds a data source that patchbay doesn't have. Read what it can
access first: a plugin is trusted code, which can read everything that patchbay
can, including every source's credential
([Install a plugin](deployment.md#install-a-plugin)). The image installs a
folder of wheels offline at startup, so no image of your own is needed.

1. Build the plugin's wheel with patchbay's image, into `~/patchbay-plugins`.
   Run this with `my-plugin` replaced by the path to your plugin's folder or an
   extracted GitHub archive:

   ```sh
   mkdir -p ~/patchbay-plugins
   podman run --rm --userns=keep-id:uid=10001,gid=10001 \
     -v "$PWD/my-plugin:/src:ro,z" -v "$HOME/patchbay-plugins:/out:z" \
     --entrypoint sh ghcr.io/dsmorgan/patchbay:latest \
     -c 'cp -R /src /tmp/src && uv build --no-cache --wheel -o /out /tmp/src'
   ```

   Put any dependency wheels that patchbay doesn't ship in the same folder:
   the install is offline, with no package index, no builds, and no `git`. A
   plugin may depend on patchbay's own libraries, and on `patchbay` itself:
   those packages are excluded and stay at the versions the image shipped
   with. The folder may hold two versions of a wheel or wheels for more than
   one architecture; uv picks the compatible one.

1. Mount the folder read-only in `patchbay` and `patchbay-poller`; the other
   units keep theirs. With Podman 5.0 and later, use a drop-in for each:

   ```sh
   for unit in patchbay patchbay-poller; do
     dropin=~/.config/containers/systemd/$unit.container.d
     mkdir -p $dropin
     printf '[Container]\nVolume=%s:/plugins:ro,z\n' \
       "$HOME/patchbay-plugins" > $dropin/plugins.conf
   done
   ```

   With Podman 4.9, add the same `Volume=` lines to full copies of both
   units.

1. Restart, and open **Settings > Sources** to see whether the plugin loaded, and
   to set it up:

   ```sh
   systemctl --user daemon-reload
   systemctl --user restart patchbay
   ```

On restart, each service removes the previous plugins and installs the wheels
before starting; `journalctl --user -u patchbay` logs each installed version.
If a wheel fails, it is skipped and the others still install. If none install,
or a file is unreadable, patchbay logs the error and still starts without the
plugins that didn't install. When the time limit passes, the remaining wheels
are skipped. A command run directly in the container, such as `podman exec
patchbay patchbay poll --source starter`, sees the installed plugins too. A
[read-only root filesystem](deployment.md#install-a-plugin) needs a tmpfs at
`/tmp` and one at `/var/lib/patchbay`.

At an [upgrade](#upgrade), no plugin image rebuild is needed: replace the
units, reload, and restart as usual. After changing the wheels, restart both
services. To remove a plugin, delete its wheel or empty the folder and restart.

If you prefer an image with the plugin baked in, follow [Build a plugin image
instead](deployment.md#build-a-plugin-image-instead) for the Dockerfile. Build it
with the `podman build` command under [Upgrade](#upgrade), with `$VERSION` set to
your release, and set `Image=` on the `patchbay` and `patchbay-poller` units to
that image.

### Keep a volume in a host folder

To put a volume in a host folder, make its unit a bind mount. This moves
`patchbay-data` to `~/patchbay/data` (rootless, Podman 5.0 and later; on 4.9,
put the `[Volume]` keys in a full copy of the unit). CI doesn't test it.

```sh
systemctl --user stop patchbay && \
mkdir -p ~/patchbay/data && \
podman volume export -o ~/patchbay/data.tar patchbay-data && \
podman unshare tar -x -C ~/patchbay/data -f ~/patchbay/data.tar && \
podman unshare chown 10001:10001 ~/patchbay/data && \
podman unshare chmod 700 ~/patchbay/data && \
podman volume rm patchbay-data && \
mkdir -p ~/.config/containers/systemd/patchbay-data.volume.d && \
printf '[Volume]\nDevice=%s\nType=none\nOptions=bind\n' "$HOME/patchbay/data" > ~/.config/containers/systemd/patchbay-data.volume.d/local.conf && \
systemctl --user daemon-reload && \
systemctl --user stop patchbay-data-volume.service && \
systemctl --user start patchbay
```

If a step fails, the ones after it don't run, so the volume goes only after its
copy is in the folder. When patchbay works again, delete `~/patchbay/data.tar`.
It holds everything in the volume, including the key file.

`Device=` takes an absolute path. The `stop` of the volume's service makes
systemd create the volume again with your options. With SELinux enforcing,
first run `chcon -R -t container_file_t ~/patchbay/data`. If `/ops` then
offers a setup code, the folder has no database: undo the change and restore
a backup. For a new install, skip the export and the `volume rm`.

| Volume unit | Service to stop | Folder owner |
| --- | --- | --- |
| `patchbay-data.volume` | `patchbay-data-volume.service` | `10001:10001` |
| `patchbay-share.volume` | `patchbay-share-volume.service` | `10001:10001` |
| `patchbay-configs.volume` | `patchbay-configs-volume.service` | `30000:30000` |

A rootful install uses `sudo chown`, no `podman unshare`, and
`/etc/containers/systemd/`. The Docker steps are in
[Move a volume to a folder on the host](deployment.md#move-a-volume-to-a-folder-on-the-host).

## Give init the monitoring database's password

Skip this on a new install. If you remove the `patchbay-engine-secrets`
volume while the monitoring database keeps its data, the next start writes a
password that the database doesn't take. If you know the password, put it in
`init.env` before that start:

```sh
mkdir -p ~/.config/patchbay
(umask 077; printf 'MYSQL_PASSWORD=%s\n' 'the-password' > ~/.config/patchbay/init.env)
```

Don't put it in `.env`. Once the engine is back, remove the line and rotate
the password on **Ops**. If nobody knows it, use the reset that **Ops** shows;
see [Rotate the engine's credentials](stack-internals.md#rotate-the-engines-credentials).

## Upgrade

**Ops** shows these steps for the running release when the bundle is behind.

1. Read the **Upgrade notes** in the [CHANGELOG](../CHANGELOG.md) for each
   release between yours and the new one. If yours is older than 0.49.0,
   [upgrade to 0.49.x first](deployment.md#a-database-from-before-0490).

1. Download the new bundle, and check that it unpacks. Set `VERSION` to the
   release to install, such as `VERSION=1.2.3`:

   ```sh
   VERSION=X.Y.Z
   rm -f patchbay-quadlet.tar.gz && \
   curl -fsSLO https://github.com/dsmorgan/patchbay/releases/download/v$VERSION/patchbay-quadlet.tar.gz && \
   tar -tzf patchbay-quadlet.tar.gz > /dev/null
   ```

1. If you built a [plugin image](deployment.md#build-a-plugin-image-instead),
   build it on the new release now, while the stack still runs. Run this in the
   same shell, which keeps `VERSION`, with `plugins` replaced by the folder that
   holds your Dockerfile:

   ```sh
   podman build --pull=always --build-arg PATCHBAY_VERSION=$VERSION \
     -t localhost/patchbay-plugins:$VERSION plugins
   ```

   Then set `Image=` to that tag where you set it for the `patchbay` and
   `patchbay-poller` units. A wheel folder needs no build step.

1. Stop the stack, replace the units, and start it. Stop it before you remove
   the old files: a unit that the new release dropped would otherwise keep
   running. If a step fails, the ones after it don't run.

   ```sh
   tar -tzf patchbay-quadlet.tar.gz > /dev/null && \
   systemctl --user stop patchbay && \
   rm -f ~/.config/containers/systemd/patchbay*.container ~/.config/containers/systemd/patchbay*.volume ~/.config/containers/systemd/patchbay*.network && \
   tar -xz -C ~/.config/containers/systemd -f patchbay-quadlet.tar.gz && \
   systemctl --user daemon-reload && \
   systemctl --user start patchbay
   ```

   patchbay backs up its database before it migrates it
   ([The automatic backup](deployment.md#the-automatic-backup)). With full
   copies for Podman 4.9, run the `rm` and `tar` on the system's directory for
   users instead, as in [Local changes](#local-changes).

1. Open `/ops`: the header shows the running version.

Don't use `AutoUpdate=registry`: it would update one image without the
others, the notes, or the backup.

## Go back

An earlier release doesn't run on a database that a newer one has migrated,
except an earlier patch release of the same minor from 1.0
([ADR-0006](adr/0006-upgrades.md)). So restore the upgrade's backup first, and
lose what changed since the upgrade. Then run the earlier release of patchbay
with the newer release's engines: only `patchbay`, `patchbay-poller`, and
`patchbay-init` change their image. Don't put the earlier bundle back.

1. Stop the stack, and find the newer image:

   ```sh
   systemctl --user stop patchbay
   systemctl --user cat patchbay | grep -o 'ghcr.io/dsmorgan/patchbay:[^ ]*' | sort -u
   ```

1. List the backups, with the image that the last command printed:

   ```sh
   podman run --rm -v patchbay-data:/data ghcr.io/dsmorgan/patchbay:X.Y.Z ls /data/backups
   ```

1. Restore the backup from before the upgrade: the newest
   `pre-upgrade-<from>-to-<to>-<time>.db` whose `<from>` is the release that you
   go back to. Don't use `--pre-upgrade` here: after patch upgrades, it restores a
   state that the earlier release refuses. To restore a backup of your own, name
   its path the same way. See [Restore](deployment.md#restore). In the command,
   `X.Y.Z` is the newer image's release, and `NAME.db` is the file that you chose.

   ```sh
   podman run --rm -v patchbay-data:/data ghcr.io/dsmorgan/patchbay:X.Y.Z patchbay restore /data/backups/NAME.db
   ```

1. Set the three units' image to the earlier release, and check it. Set
   `VERSION` to the `<from>` of the backup that you restored. A drop-in that sets `Image=` wins over this edit, so set the
   image there. With full copies for Podman 4.9, run the `sed` with `sudo` on
   `/etc/containers/systemd/users/$(id -u)/$unit.container` too, and on your
   own copies. The next upgrade ends the go back.

   ```sh
   VERSION=X.Y.Z
   for unit in patchbay patchbay-poller patchbay-init; do
     sed -i "s#^Image=ghcr.io/dsmorgan/patchbay:.*#Image=ghcr.io/dsmorgan/patchbay:$VERSION#" ~/.config/containers/systemd/$unit.container
   done
   systemctl --user daemon-reload
   for unit in patchbay patchbay-poller patchbay-init; do
     echo "$unit: $(systemctl --user cat $unit | grep -o 'ghcr.io/dsmorgan/patchbay:[^ ]*' | sort -u)"
   done
   ```

   Each line must name the earlier release, once. If not, a copy or a drop-in
   still sets that image. Fix it before you start: a unit on the newer image
   migrates the restored database forward again.

1. Start the stack, and open `/ops` to see the earlier release. If it refuses
   the database, `journalctl --user -u patchbay` gives the commands, with the backup
   to restore:

   ```sh
   systemctl --user start patchbay
   ```

## Rootful install

A rootful install runs the units as root. CI doesn't test it. Prefix every
command that runs `podman` or `systemctl` or writes under `/etc` with `sudo`
(for a redirect, use `sudo sh -c` or `sudo tee`), drop `--user` and
`loginctl enable-linger`, and use these paths:

| Rootless | Rootful |
| --- | --- |
| `~/.config/containers/systemd` | `/etc/containers/systemd` |
| `~/.config/patchbay/.env`, `init.env` | `/etc/patchbay/.env`, `init.env` |
| `systemctl --user ...`, `journalctl --user -u` | `sudo systemctl ...`, `sudo journalctl -u` |
| a 4.9 copy in `~/.config/containers/systemd` over `/etc/containers/systemd/users/UID` | a copy in `/etc/containers/systemd` over `/usr/share/containers/systemd` |

## Remove

This stops the stack and deletes the containers, the volumes (the database,
the key file, and the config history), and the networks. Back up first
([Back up](deployment.md#back-up)). For a rootful install, use `sudo` and the
paths in [Rootful install](#rootful-install).

```sh
systemctl --user stop patchbay
systemctl --user stop 'patchbay-*-network.service' 'patchbay-*-volume.service'
rm -f ~/.config/containers/systemd/patchbay*.container ~/.config/containers/systemd/patchbay*.volume ~/.config/containers/systemd/patchbay*.network
rm -rf ~/.config/containers/systemd/patchbay*.d
systemctl --user daemon-reload
podman volume rm $(podman volume ls -q --filter name=patchbay)
podman network rm patchbay-default patchbay-engines
rm -r ~/.config/patchbay
```

Stop the network and volume units first: they stay active after the
containers stop, so systemd doesn't run them again in the same session. With a
bundle from 0.50.0 or earlier, a reinstall then fails, because nothing creates
the deleted networks again. With full copies for Podman 4.9,
also run `sudo rm -f /etc/containers/systemd/users/$(id -u)/patchbay*`.

## Troubleshoot

- **`patchbay.service` doesn't exist after `daemon-reload`.** Read the
  generator's errors in `journalctl --user`: a unit with a key that your
  Podman doesn't know fails there.
- **`unable to find network with name or ID patchbay-default`.** Your units are
  from 0.50.0 or earlier, and a network unit is still active although its
  network is gone, for example after a remove and a reinstall. Later units
  create a missing network at each start, so [upgrade](#upgrade). To fix it on
  the older units, restart both network units, then start patchbay (a reboot
  also clears it):

  ```sh
  systemctl --user restart patchbay-default-network.service patchbay-engines-network.service
  systemctl --user start patchbay
  ```

- **A network lost the options from your drop-in or copy of its unit.** If a
  network is deleted while its unit is active, the next start of a container
  creates it with the release's options only (`patchbay-engines` stays
  internal). To create it with yours:

  ```sh
  systemctl --user stop patchbay
  podman network rm patchbay-default patchbay-engines
  systemctl --user restart patchbay-default-network.service patchbay-engines-network.service
  systemctl --user start patchbay
  ```

- **The stack stops when you log out.** Run `loginctl enable-linger`.
- **A network or alias error at the first start.** The backend isn't
  netavark. See [Requirements](#requirements).
