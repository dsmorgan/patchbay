# Run patchbay with Podman

Each release has a bundle of systemd units, `patchbay-quadlet.tar.gz`, that runs patchbay, LibreNMS, and
Oxidized with Podman. One unit, `patchbay`, starts and stops all of them. With Docker, follow
[Install patchbay](install.md) instead.

The commands are for a rootless install, which runs as your own user. For one that runs as root, see
[Rootful install](#rootful-install).

## Requirements

- Podman 4.9 or later, with the netavark network backend:

  ```sh
  podman --version
  podman info --format '{{.Host.NetworkBackend}}'   # prints netavark
  ```

- systemd, and a range of subordinate IDs for your user: `grep "^$USER:" /etc/subuid /etc/subgid` prints
  two lines.
- Podman's default user namespace. Never set `UserNS=auto` in a unit, because the units share volumes.

## Install

1. Keep the units running after you log out:

   ```sh
   loginctl enable-linger
   ```

1. Download the bundle, and extract it where Podman reads your units:

   ```sh
   mkdir -p ~/.config/containers/systemd
   rm -f patchbay-quadlet.tar.gz && \
   curl -fsSLO https://github.com/dsmorgan/patchbay/releases/latest/download/patchbay-quadlet.tar.gz && \
   tar -xz -C ~/.config/containers/systemd -f patchbay-quadlet.tar.gz
   ```

1. Start it. The first start downloads the images, which can take several minutes. A unit can restart a few
   times while LibreNMS's database starts.

   ```sh
   systemctl --user daemon-reload
   systemctl --user start patchbay
   ```

1. Read the setup code in the log. Open `http://<this host>:8113/setup`, enter the code, and choose a
   password:

   ```sh
   podman logs patchbay
   ```

   After a restart, use `journalctl --user -u patchbay`.

1. If the page doesn't open from another machine, open the port in the firewall. With `ufw`, run
   `sudo ufw allow 8113/tcp`. With firewalld, the default on Fedora and RHEL:

   ```sh
   sudo firewall-cmd --add-port=8113/tcp
   sudo firewall-cmd --runtime-to-permanent
   ```

1. [Finish the setup](setup.md). At the end, [copy the key file](backup.md#copy-the-key-file) off the host.

### Check health

**Ops** shows the health of each engine. On the host:

```sh
systemctl --user list-units 'patchbay*'
podman healthcheck run patchbay    # prints nothing when healthy
journalctl --user -u patchbay -u patchbay-poller -e
journalctl --user -u patchbay-monitor -u patchbay-monitor-poller -e
journalctl --user -u patchbay-config-backup -e
```

If the `patchbay` container crashes, systemd restarts every unit. They come back in about half a minute.

## Local changes

To set a variable, such as `TZ=America/New_York`, put it in `~/.config/patchbay/.env`, and run
`systemctl --user restart patchbay`. The engines read that file too, so don't put a secret in it. Secrets go in `/data/.env`: see
[Put a file in](files.md#put-a-file-in). Keys that belong to Compose, such as `PATCHBAY_PORT`, do nothing here.

To change a unit, don't edit the extracted file, because an upgrade replaces it. Override it, and compare your
override with the new unit after each upgrade:

- **With Podman 5.0 or later, use a drop-in.** Create `patchbay.container.d/local.conf` beside the unit, with
  only the keys that you change:

  ```ini
  [Service]
  TimeoutStartSec=900
  ```

  A list key, such as `PublishPort=`, adds to the unit's list. So to change the port, use a full copy. If you
  set `Image=`, the unit stays on that release: change or remove it at each upgrade.

- **With Podman 4.9, or to change a list key, use a full copy.** Extract the bundle into the system's folder,
  and copy only the unit that you change into yours, which wins:

  ```sh
  uid=$(id -u)
  sudo mkdir -p /etc/containers/systemd/users/$uid
  sudo rm -f /etc/containers/systemd/users/$uid/patchbay*.container /etc/containers/systemd/users/$uid/patchbay*.volume /etc/containers/systemd/users/$uid/patchbay*.network
  sudo tar -xz -C /etc/containers/systemd/users/$uid -f patchbay-quadlet.tar.gz
  mkdir -p ~/.config/containers/systemd
  rm -f ~/.config/containers/systemd/patchbay*.container ~/.config/containers/systemd/patchbay*.volume ~/.config/containers/systemd/patchbay*.network
  cp /etc/containers/systemd/users/$uid/patchbay.container ~/.config/containers/systemd/
  ```

  Edit the copy.

Then run `systemctl --user daemon-reload` and `systemctl --user restart patchbay`.

## Install a plugin

> **A plugin is trusted code.** It can read everything that patchbay can, including every credential. Install only
> a plugin whose author you trust.

[Install a plugin](plugins.md) has the details. With Podman:

1. Build the plugin's wheel into `~/patchbay-plugins`. Replace `my-plugin` with the path to the plugin's folder:

   ```sh
   mkdir -p ~/patchbay-plugins
   podman run --rm --userns=keep-id:uid=10001,gid=10001 \
     -v "$PWD/my-plugin:/src:ro,z" -v "$HOME/patchbay-plugins:/out:z" \
     --entrypoint sh ghcr.io/dsmorgan/patchbay:latest \
     -c 'cp -R /src /tmp/src && uv build --no-cache --wheel -o /out /tmp/src'
   ```

1. Mount the folder in both patchbay units. With Podman 4.9, add the same `Volume=` line to full copies of the
   units instead:

   ```sh
   for unit in patchbay patchbay-poller; do
     dropin=~/.config/containers/systemd/$unit.container.d
     mkdir -p $dropin
     printf '[Container]\nVolume=%s:/plugins:ro,z\n' \
       "$HOME/patchbay-plugins" > $dropin/plugins.conf
   done
   ```

1. Restart, and open **Settings > Sources** to see whether the plugin loaded, and to set it up:

   ```sh
   systemctl --user daemon-reload
   systemctl --user restart patchbay
   ```

After you add, change, or delete a wheel, run the last command again. An upgrade needs no other step.

If you prefer an image with the plugin in it, make the Dockerfile from [Install a plugin](plugins.md). Replace
`plugins` below with the folder that holds it, and set `VERSION` to the release that you run. Then set `Image=` to
your image in the `patchbay` and `patchbay-poller` units:

```sh
VERSION=X.Y.Z
podman build --pull=always --build-arg PATCHBAY_VERSION=$VERSION \
  -t localhost/patchbay-plugins:$VERSION plugins
```

## Keep a volume in a host folder

This moves patchbay's data from its volume to `~/patchbay/data`, with Podman 5.0 or later. It isn't tested in
CI, so [make a backup](backup.md), and copy it and the key file off the host first.

1. With SELinux enforcing, run `mkdir -p ~/patchbay/data && chcon -R -t container_file_t ~/patchbay/data`.

1. Move the data. If a step fails, the ones after it don't run, so the volume goes only after its copy is in
   the folder:

   ```sh
   systemctl --user stop patchbay && \
   mkdir -p ~/patchbay/data && \
   (umask 077; podman volume export -o ~/patchbay/data.tar patchbay-data) && \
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

1. Open patchbay. If your sources and devices are there, delete `~/patchbay/data.tar`, which holds the key file
   and everything else. If patchbay asks for a setup code, the folder has no database. Don't set a password, and
   keep `data.tar`: [restore your backup and key file](backup.md#move-to-a-new-host) on that page.

To move `patchbay-share` or `patchbay-configs`, replace every `data` in the commands with `share` or `configs`.
For `share`, use `chmod 755`, so that a sync client can read it. For `configs`, the owner is `30000:30000`.

## Upgrade

**Ops** shows these commands when a new release is out.

1. Read the **Upgrade notes** in the [changelog](../CHANGELOG.md) for each release between yours and the new
   one. If yours is older than 0.49.0, [upgrade to 0.49 first](upgrade.md#upgrade-from-a-release-before-0490).

1. Download the new bundle. Set `VERSION` to the release to install, such as `1.2.3`:

   ```sh
   VERSION=X.Y.Z
   rm -f patchbay-quadlet.tar.gz && \
   curl -fsSLO https://github.com/dsmorgan/patchbay/releases/download/v$VERSION/patchbay-quadlet.tar.gz && \
   tar -tzf patchbay-quadlet.tar.gz > /dev/null
   ```

1. If you built a [plugin image](#install-a-plugin), build it for the new release now, and set `Image=` to it.

1. Stop patchbay, replace the units, and start it. If a step fails, the ones after it don't run:

   ```sh
   tar -tzf patchbay-quadlet.tar.gz > /dev/null && \
   systemctl --user stop patchbay && \
   rm -f ~/.config/containers/systemd/patchbay*.container ~/.config/containers/systemd/patchbay*.volume ~/.config/containers/systemd/patchbay*.network && \
   tar -xz -C ~/.config/containers/systemd -f patchbay-quadlet.tar.gz && \
   systemctl --user daemon-reload && \
   systemctl --user start patchbay
   ```

   If you use [full copies](#local-changes), run the `rm` and `tar` on the system's folder instead, with `sudo`.
   Before the `daemon-reload`, set the new release in the `Image=` line of each of your copies, or the services
   run different releases.

1. Open **Ops**. The header shows the new release, and **To review** lists what the upgrade needs from you.

patchbay [backs up its database](upgrade.md#the-automatic-backup) before it changes it. Don't use
`AutoUpdate=registry`, which would update one image without the others.

## Go back

An earlier release doesn't open a database that a later one has changed. To go back, you restore the backup from
before the upgrade, and **lose what changed since then**. Only patchbay's own three units go back. The engines
stay on the newer release, so don't put the earlier bundle back.

1. Stop patchbay, and find the image that it runs now:

   ```sh
   systemctl --user stop patchbay
   systemctl --user cat patchbay | grep -o 'ghcr.io/dsmorgan/patchbay:[^ ]*' | sort -u
   ```

1. List the backups, with that image:

   ```sh
   podman run --rm -v patchbay-data:/data ghcr.io/dsmorgan/patchbay:X.Y.Z ls /data/backups
   ```

1. Restore the newest `pre-upgrade-<from>-to-<to>-<time>.db` whose `<from>` is the release that you go back to.
   Don't use the `--pre-upgrade` option: after several upgrades, it can restore a database that the earlier
   release refuses. `X.Y.Z` is still the newer release:

   ```sh
   podman run --rm -v patchbay-data:/data ghcr.io/dsmorgan/patchbay:X.Y.Z patchbay restore /data/backups/NAME.db
   ```

1. Set the three units to the earlier release, with `VERSION` set to the `<from>` of that backup. If a drop-in sets
   `Image=`, change it there. With [full copies](#local-changes), also run the `sed` with `sudo` on
   `/etc/containers/systemd/users/$(id -u)/$unit.container`:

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

   Each line must name the earlier release, once. **Don't start until it does:** a unit on the newer image upgrades
   the restored database again.

1. Start patchbay, and open **Ops** to see the earlier release:

   ```sh
   systemctl --user start patchbay
   ```

   If it refuses the database, `journalctl --user -u patchbay` says which backup to restore.

The next upgrade puts all units on the same release again, except where a drop-in or a full copy sets `Image=`.

## Rootful install

A rootful install runs the units as root. It isn't tested in CI. Open a root shell with `sudo -i`, and run
the commands there. Leave out `--user`, `sudo`, `loginctl enable-linger`, and the words `podman unshare`, and use
these paths:

| Rootless | Rootful |
|---|---|
| `~/.config/containers/systemd` | `/etc/containers/systemd` |
| `/etc/containers/systemd/users/UID`, for full copies | `/usr/share/containers/systemd` |
| `~/.config/patchbay/.env` | `/etc/patchbay/.env` |

## Remove

> **This deletes the volumes, and nothing brings them back:** the database, the key file, the backups, your switches'
> config history, and LibreNMS's graphs. First, [copy what you want to keep](backup.md) off the host.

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

With full copies, also run `sudo rm -f /etc/containers/systemd/users/$(id -u)/patchbay*`. A
[host folder](#keep-a-volume-in-a-host-folder) stays until you delete it.

## Troubleshoot

- **`patchbay.service` doesn't exist after `daemon-reload`.** Podman doesn't accept a unit. `journalctl --user` says
  why.
- **patchbay stops when you log out.** Run `loginctl enable-linger`.
- **A network or alias error at the first start.** The network backend isn't netavark. See
  [Requirements](#requirements).
- **`unable to find network with name or ID patchbay-default`.** Your units are from 0.50.0 or earlier. Reboot the
  host, and then [upgrade](#upgrade).
