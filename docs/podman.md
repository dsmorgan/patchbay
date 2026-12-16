# Run patchbay with Podman

Each release attaches `patchbay-quadlet.tar.gz`: the whole stack (patchbay,
its poller, and the monitoring and config backup engines) as Podman
[Quadlet](https://docs.podman.io/en/latest/markdown/podman-systemd.unit.5.html)
units. One unit, `patchbay`, starts, stops, and restarts the stack. If you run
Docker, use the [quick start](deployment.md#quick-start) instead.

The `podman-boot` CI job runs these commands rootless on Podman 4.9
(`scripts/podman_ci.sh`), except the drop-ins and the rootful install.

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
   curl -fsSLO https://github.com/dsmorgan/patchbay/releases/latest/download/patchbay-quadlet.tar.gz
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

   After a restart, use `journalctl --user -u patchbay`.

1. The setup wizard ends with the key file. Copy it off the host (add `sudo`
   for a rootful install), store it apart from your backups, and delete the
   local copy:

   ```sh
   podman cp patchbay:/data/patchbay.key ./patchbay.key
   chmod 600 patchbay.key
   ```

   `patchbay backup` leaves the key out, so without it a restore asks for
   every credential again. See
   [Back up the key file](deployment.md#back-up-the-key-file) and
   [Finish the setup](deployment.md#finish-the-setup).

1. If the page doesn't open from another machine, the host firewall blocks the
   port (firewalld is on by default on Fedora and RHEL):

   ```sh
   sudo firewall-cmd --add-port=8113/tcp
   sudo firewall-cmd --runtime-to-permanent
   ```

   With `ufw`, run `sudo ufw allow 8113/tcp`.

Only the `patchbay` unit publishes a port.

Unlike Compose, a crash of the `patchbay` container restarts the whole stack,
because every other unit is `PartOf=patchbay.service`. The stack comes back by
itself in about half a minute. systemd stops each of the other units with a
normal shutdown before it starts them again.

### Check health

```sh
systemctl --user list-units 'patchbay*'
podman ps
podman healthcheck run patchbay    # prints nothing and exits 0 when healthy
```

## Local changes

A release replaces the units, so don't edit the extracted files, except the
`Image=` line that [Go back](#go-back) sets. Override a unit instead:

- **Podman 5.0 and later: a drop-in.** Create `patchbay.container.d/local.conf`
  beside the unit, with only the keys you change:

  ```ini
  [Container]
  Image=ghcr.io/dsmorgan/patchbay:0.43.0
  ```

  An upgrade keeps the drop-in. A list key such as `PublishPort=` adds to the
  unit's list, so change the port with a full copy.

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
reads all of it (for example, `TZ=Europe/Berlin`). Don't put a secret in it.
The Compose file's other keys, such as `PATCHBAY_PORT`, do nothing here.

### Keep a volume in a host folder

The steps are those of
[Move a volume to a folder on the host](deployment.md#move-a-volume-to-a-folder-on-the-host),
with two changes. Make the folder's owner the container's user through
`podman unshare chown 10001:10001` (`30000:30000` for `patchbay-configs`), and
bind the volume in a drop-in `patchbay-data.volume.d/local.conf` in place of
the `.env` key:

```ini
[Volume]
Device=/home/you/patchbay/data
Type=none
Options=bind
```

Remove the old volume (`podman volume rm patchbay-data`), then run
`systemctl --user daemon-reload` and
`systemctl --user stop patchbay-data-volume.service` before you start, so that
systemd makes the volume again. On 4.9, put the keys in a full copy of the
volume unit. With SELinux enforcing, run
`chcon -R -t container_file_t` on the folder. CI doesn't test this.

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
see [Rotate the engine's credentials](deployment.md#rotate-the-engines-credentials).

## Upgrade

**Ops** shows these steps for the running release when the bundle is behind.

1. Read the **Upgrade notes** in the [CHANGELOG](../CHANGELOG.md) for each
   release between yours and the new one. Upgrade from the previous minor only.

1. Download the new bundle, replace the units, and restart. Remove the old
   files first, so that a unit a release dropped doesn't stay:

   ```sh
   VERSION=0.44.0
   curl -fsSLO https://github.com/dsmorgan/patchbay/releases/download/v$VERSION/patchbay-quadlet.tar.gz
   rm -f ~/.config/containers/systemd/patchbay*.container ~/.config/containers/systemd/patchbay*.volume ~/.config/containers/systemd/patchbay*.network
   tar -xz -C ~/.config/containers/systemd -f patchbay-quadlet.tar.gz
   systemctl --user daemon-reload
   systemctl --user restart patchbay
   ```

   patchbay backs up its database before it migrates it
   ([The automatic backup](deployment.md#the-automatic-backup)). With full
   copies for Podman 4.9, run the `rm` and `tar` on the system's directory for
   users instead, as in [Local changes](#local-changes).

1. Open `/ops`: the header shows the running version.

Don't use `AutoUpdate=registry`: it would update one image without the
others, the notes, or the backup.

## Go back

Going back runs the earlier release of patchbay on the newer release's
engines ([ADR-0006](adr/0006-upgrades.md)): only `patchbay`,
`patchbay-poller`, and `patchbay-init` change their image. Don't put the
earlier bundle back. You can go back one minor only, and patchbay never
migrates its database backwards, so restore the upgrade's backup first.

1. Stop the stack, and find the newer image:

   ```sh
   systemctl --user stop patchbay
   systemctl --user cat patchbay | grep -o 'ghcr.io/dsmorgan/patchbay:[^ ]*' | sort -u
   ```

1. Restore the newest backup that an upgrade took, with the image that the
   last command printed. To restore a backup of your own, name its path as the
   container sees it (`patchbay restore /data/backups/NAME.db`). See
   [Restore](deployment.md#restore).

   ```sh
   podman run --rm -v patchbay-data:/data ghcr.io/dsmorgan/patchbay:0.44.0 patchbay restore --pre-upgrade
   ```

1. Set the three units' image to the earlier release, and check it. A drop-in
   that sets `Image=` wins over this edit, so set the image there. With full
   copies for Podman 4.9, edit the system's copies (with `sudo`) and your own.
   The next upgrade ends the go back.

   ```sh
   VERSION=0.43.0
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

1. Start the stack, and open `/ops` to see the earlier release:

   ```sh
   systemctl --user start patchbay
   ```

## Rootful install

A rootful install runs the units as root. CI doesn't test it. Prefix the
guide's `podman`, `sed`, `tar`, and `systemctl` commands with `sudo`, drop
`--user`, and use these paths:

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
rm -rf ~/.config/containers/systemd/patchbay*.container.d
systemctl --user daemon-reload
podman volume rm $(podman volume ls -q --filter name=patchbay)
podman network rm patchbay-default patchbay-engines
rm -r ~/.config/patchbay
```

Stop the network and volume units first: they stay active after the
containers stop, and a reinstall in the same session then fails because
systemd doesn't remake a deleted network.

## Troubleshoot

- **`patchbay.service` doesn't exist after `daemon-reload`.** Read the
  generator's errors in `journalctl --user`: a unit with a key that your
  Podman doesn't know fails there.
- **`unable to find network with name or ID patchbay-default` after a remove
  and a reinstall.** A network unit from before the remove is still active.
  Restart both, then start patchbay (a reboot or a new login also clears it):

  ```sh
  systemctl --user restart patchbay-default-network.service patchbay-engines-network.service
  systemctl --user start patchbay
  ```

- **The stack stops when you log out.** Run `loginctl enable-linger`.
- **A network or alias error at the first start.** The backend isn't
  netavark. See [Requirements](#requirements).
- **You need the monitoring engine's command line.** The stack file's
  `debug-proxy` has no unit. Run, for example,
  `podman exec -u librenms patchbay-monitor lnms list`.
