# Run patchbay with Podman

Each release attaches `patchbay-quadlet.tar.gz`: the whole stack (patchbay,
its poller, and the monitoring and config backup engines) as Podman
[Quadlet](https://docs.podman.io/en/latest/markdown/podman-systemd.unit.5.html)
units. systemd runs them, so the stack starts at boot and restarts after a
failure. Use this guide on a Linux host that has Podman and no Docker. If you
run Docker, use the [quick start](deployment.md#quick-start) instead.

The commands here are the ones that the `podman-boot` job runs on every
change to the stack, rootless, on Ubuntu 24.04 with Podman 4.9
(`scripts/podman_ci.sh`). Two things the job can't run are marked: the
drop-in override (Podman 5.0 and later) and a rootful install.

## Requirements

- **Podman 4.9 or later**, with the **netavark** network backend. The units
  use the `librenms` and `oxidized` network aliases, which the older CNI
  backend doesn't have. Check both:

  ```sh
  podman --version
  podman info --format '{{.Host.NetworkBackend}}'
  ```

  The second command prints `netavark`. If Podman is older than 4.9, or the
  backend is `cni`, use the [Docker path](deployment.md#quick-start): the
  units use only keys that Podman 4.9 reads, and nothing older reads them.
- **systemd**, and a user with a subordinate user ID range, which a rootless
  install uses to map the container users. `grep "^$USER:" /etc/subuid
  /etc/subgid` shows it. A distribution's own `useradd` normally adds one.
- **Do not change the user namespace.** Keep Podman's default for rootless
  containers, and never set `UserNS=auto` in a unit or a drop-in. patchbay's
  uid 10001 has to mean the same user in every unit, because the units share
  volumes and the link file that the engine writes for patchbay to read.
  `UserNS=auto` gives each container its own range, and the shared files stop
  working.

## Install

1. Start your user's systemd manager at boot, and keep it when you log out.
   Without it, the stack stops at your last logout:

   ```sh
   loginctl enable-linger
   ```

   Do this first. On a host where your user can't change its own linger
   setting, run `sudo loginctl enable-linger "$USER"`.

1. Download the bundle, and extract it where Quadlet looks for a user's
   units:

   ```sh
   mkdir -p ~/.config/containers/systemd
   curl -fsSLO https://github.com/dsmorgan/patchbay/releases/latest/download/patchbay-quadlet.tar.gz
   tar -xz -C ~/.config/containers/systemd -f patchbay-quadlet.tar.gz
   ```

1. Tell systemd about the units, and start patchbay. One unit,
   `patchbay`, starts, stops, and restarts the whole stack: every other unit
   is `PartOf=` it:

   ```sh
   systemctl --user daemon-reload
   systemctl --user start patchbay
   ```

   The first start pulls the images, which can take several minutes. The
   unit allows 15 minutes for it.

1. Read the setup code. Either command shows it:

   ```sh
   podman logs patchbay
   journalctl --user -u patchbay
   ```

   The log ends with the release, the stack revision, and the code:

   ```text
   patchbay 0.36.0, stack revision 1
   This install has no password yet.
   Open http://<this host>:8113/setup and enter the setup code 4F7K-92QM
   (That is the stack file's port. If you changed it, with PATCHBAY_PORT in Compose or PublishPort= in the Podman unit, use yours.)
   ```

1. Open `http://<this host>:8113/setup`, which is the port that the unit
   publishes (the log names it too), enter the code, and
   choose a password. The browser goes on to the setup wizard: your first
   switch, its neighbors, and a last screen with the platform sources, the key
   file, and scheduled backups. See
   [Finish the setup](deployment.md#finish-the-setup). The last screen's
   command for the key file is the Podman one (add `sudo` for a rootful
   install):

   ```sh
   podman cp patchbay:/data/patchbay.key ./patchbay.key
   chmod 600 patchbay.key
   ```

   The key decrypts the stored credentials and webhook URLs. `patchbay backup`
   leaves it out on purpose, so it's the one file that a backup can't replace:
   without it, a restore asks you to enter every credential again. Keep the copy
   off the host and apart from your backups, in a password manager for example,
   and then delete the local `./patchbay.key`. You need it only to restore onto a
   new volume or host ([Restore](deployment.md#restore)). See
   [Back up the key file](deployment.md#back-up-the-key-file).

   If the page opens on the host (`curl -s http://127.0.0.1:8113/healthz`
   prints `ok`) but not from another machine, the host's firewall blocks the
   port. Rootless Podman publishes it on every interface, and a host
   firewall such as firewalld (on by default on Fedora and RHEL) allows only
   a few services. With firewalld, open the port now and keep it open after
   a reboot:

   ```sh
   sudo firewall-cmd --add-port=8113/tcp
   sudo firewall-cmd --runtime-to-permanent
   ```

   With `ufw`, run `sudo ufw allow 8113/tcp`.

Only the `patchbay` unit publishes a port. The monitoring database and cache
are on an internal network that has no route in or out.

To check the stack, run `systemctl --user list-units 'patchbay*'` and
`podman ps`. Quadlet orders the starts and doesn't wait for health, so a unit
can restart a few times while the monitoring database starts. That is
expected, and `Restart=always` covers it.

Unlike Compose, a crash of the `patchbay` container restarts the whole stack,
because every other unit is `PartOf=patchbay.service`. The stack comes back by
itself in about half a minute. systemd stops each of the other units with a
normal shutdown before it starts them again.

### Check health

The image's own `HEALTHCHECK` doesn't apply under Podman, so the units carry
the same check as `HealthCmd=`. To run it once:

```sh
podman healthcheck run patchbay
```

The command prints nothing and exits 0 when patchbay is healthy. After the
first timed check, `podman ps` also shows `healthy` for `patchbay`,
`patchbay-poller`, and `patchbay-monitor-db`. A health check reports; it never
restarts a container.

## Give init the monitoring database's password

Skip this section on a new install. `patchbay-init` writes the monitoring
database's password only while the `patchbay-engine-secrets` volume has none.
When that volume is made again (`podman volume rm patchbay-engine-secrets`)
while the monitoring database keeps its data, the next start writes a new
password that the database doesn't take. If you know the database's
password, put it in `init.env`, which only the `patchbay-init` unit reads,
**before that start**, and the start adopts it:

```sh
mkdir -p ~/.config/patchbay
(umask 077; printf 'MYSQL_PASSWORD=%s\n' 'the-password' > ~/.config/patchbay/init.env)
```

Don't put `MYSQL_PASSWORD` in `.env`: every other unit reads the whole
`.env`, so a value there reaches every container. Once the engine is back,
remove the line from `init.env`, and rotate the password on **Ops**, so that
the password you typed stops being the one the database takes. If nobody
knows the password, use the reset that **Ops** shows instead; see [Rotate the
engine's credentials](deployment.md#rotate-the-engines-credentials).

## Local changes

The units name the release's images, and Quadlet has no `${VAR:-default}`.
So the Compose file's `.env` keys don't work here, with one exception:

- `~/.config/patchbay/.env` is optional, and every unit except
  `patchbay-init` reads **the whole file** as its environment. A key in it
  reaches every container. Put `TZ=Europe/Berlin` there to set the time zone.
  The other keys of the stack file's `.env` (`PATCHBAY_PORT`,
  `PATCHBAY_VERSION`, and the rest) do nothing in the units. Don't put a
  secret in it.
- To change the published port, the image, or a volume, override the unit.
  The next section shows how.

The units create an empty `.env` and an empty `init.env` (mode 600) the first
time they start.

### Override a unit

A release replaces the units, so don't edit the files that you extracted,
except the `Image=` line that [Go back](#go-back) sets.
Podman 4.9 and 5.0 and later take different routes:

- **Podman 4.9: keep a full copy of the unit in a directory that Quadlet reads
  first.** Quadlet uses the first file of a given name that it finds, and it
  reads the user's own directory before the system's directory for users.
  Extract the bundle into the system's directory, and put a copy of each unit
  that you change in the user's:

  ```sh
  uid=$(id -u)
  sudo mkdir -p /etc/containers/systemd/users/$uid
  sudo rm -f /etc/containers/systemd/users/$uid/patchbay*.container /etc/containers/systemd/users/$uid/patchbay*.volume /etc/containers/systemd/users/$uid/patchbay*.network
  sudo tar -xz -C /etc/containers/systemd/users/$uid -f patchbay-quadlet.tar.gz
  mkdir -p ~/.config/containers/systemd
  rm -f ~/.config/containers/systemd/patchbay*.container ~/.config/containers/systemd/patchbay*.volume ~/.config/containers/systemd/patchbay*.network
  cp /etc/containers/systemd/users/$uid/patchbay.container ~/.config/containers/systemd/
  ```

  Edit the copy, for example the `PublishPort=` line, and reload:

  ```sh
  systemctl --user daemon-reload
  systemctl --user restart patchbay
  ```

  The CI job runs this, and checks that an upgrade of the extracted bundle
  leaves the copy in force. An upgrade doesn't change your copy, so after an
  upgrade, compare it with the new unit and carry over what changed:

  ```sh
  diff /etc/containers/systemd/users/$uid/patchbay.container ~/.config/containers/systemd/patchbay.container
  ```

  Put only the units that you change in `~/.config/containers/systemd`. A
  copy of a unit that a later release drops hides nothing and does nothing,
  but remove it when you notice it.

- **Podman 5.0 and later: a drop-in.** Create `patchbay.container.d/local.conf`
  beside the unit, and put only the keys that you change in it. This sets the
  image's tag:

  ```ini
  [Container]
  Image=ghcr.io/dsmorgan/patchbay:0.36.0
  ```

  An upgrade keeps the drop-in. CI runs Podman 4.9, so this route isn't
  tested there. A list key such as `PublishPort=` adds to the unit's list
  instead of replacing it, so change the port with a full copy.

Whichever way you choose, a unit that you override stops following the
release. Check it after each upgrade.

### Keep data, share, or configs in a host folder

The units keep `/data`, `/share`, and the config backup engine's files in the
volumes `patchbay-data`, `patchbay-share`, and `patchbay-configs`, where a
file manager or your own backup job can't reach them. To put one in a folder
on the host, as `PATCHBAY_DATA=./data` does on Docker, override that volume's
unit: it makes the volume a bind mount of your folder. Every container that
mounts the volume follows. This route isn't tested in CI.

The folder's owner is the container's user, as the host sees it. patchbay runs
as uid 10001 and the config backup engine as uid and gid 30000. A rootless
install maps those to subordinate ids, so `podman unshare` is the way to
change or write as them. This example moves `patchbay-data` to `~/patchbay/data`
(rootless, Podman 5.0 and later; on 4.9, put the same `[Volume]` keys in a full
copy of `patchbay-data.volume`, as in [Override a unit](#override-a-unit)):

1. Stop the stack, and copy the volume into the folder. The copy keeps
   every owner and mode, so you change none:

   ```sh
   systemctl --user stop patchbay
   mkdir -p ~/patchbay/data
   podman volume export patchbay-data | podman unshare tar -x -C ~/patchbay/data
   podman unshare chown 10001:10001 ~/patchbay/data
   podman unshare chmod 700 ~/patchbay/data
   ```

1. Remove the old volume. Quadlet makes a volume only when none of that name
   exists, so the old one would keep its old settings:

   ```sh
   podman volume rm patchbay-data
   ```

1. Make the volume a bind mount of the folder, and start:

   ```sh
   mkdir -p ~/.config/containers/systemd/patchbay-data.volume.d
   cat > ~/.config/containers/systemd/patchbay-data.volume.d/local.conf <<EOF
   [Volume]
   Device=$HOME/patchbay/data
   Type=none
   Options=bind
   EOF
   systemctl --user daemon-reload
   systemctl --user stop patchbay-data-volume.service
   systemctl --user start patchbay
   ```

   The `stop` makes systemd run the volume's unit again at the start, which
   creates the volume with your options. Without it, the unit that made the
   old volume stays active, and Podman can make a plain empty volume instead.
   A path with a space needs quotes in `Device=`. On a host with SELinux
   enforcing (Fedora and RHEL), label the folder first, or the containers can't
   open it: `chcon -R -t container_file_t ~/patchbay/data`.

1. Open `/ops`. The install should be signed in and list your sources. If it
   offers a setup code instead, the folder has no database: stop the stack,
   delete the drop-in and the volume, and restore from a backup.

For a new install, make an empty folder and give it to the container's user
before the first start, instead of copying:

```sh
mkdir -p ~/patchbay/data
podman unshare chown 10001:10001 ~/patchbay/data
podman unshare chmod 700 ~/patchbay/data
```

The other two volumes work the same way, with their own unit, folder, and
owner:

| Volume unit | Example folder | Owner for an empty folder |
| --- | --- | --- |
| `patchbay-data.volume` | `~/patchbay/data` | `10001:10001` |
| `patchbay-share.volume` | `~/patchbay/share` | `10001:10001` |
| `patchbay-configs.volume` | `~/patchbay/configs` | `30000:30000` |

The units are `patchbay-share.volume.d/local.conf` and
`patchbay-configs.volume.d/local.conf`, and the services to stop are
`patchbay-share-volume.service` and `patchbay-configs-volume.service`. On
Podman 4.9, put `Device=`, `Type=`, and `Options=` under `[Volume]` in the full
copy, beside `VolumeName=`. A share folder holds files
that anyone can read (mode 644, in folders of mode 755), so a sync client
that runs as you can read them.

A rootful install has the same steps with `sudo`, with no `podman unshare`
(`sudo chown 10001:10001`), and the drop-in under
`/etc/containers/systemd/`. On the Docker side, the matching steps are in
[Move a volume to a folder on the
host](deployment.md#move-a-volume-to-a-folder-on-the-host).

## Upgrade

1. Read the **Upgrade notes** in the [CHANGELOG](../CHANGELOG.md) for every
   release between your version and the new one.

1. Download the new release's bundle. Set `VERSION` to the release:

   ```sh
   VERSION=0.37.0
   curl -fsSLO https://github.com/dsmorgan/patchbay/releases/download/v$VERSION/patchbay-quadlet.tar.gz
   ```

1. Remove the old patchbay units, extract the new ones, and restart. Remove
   the old files first: a later release can drop a unit, and an extract over
   the old files leaves the dropped unit's file in place:

   ```sh
   rm -f ~/.config/containers/systemd/patchbay*.container ~/.config/containers/systemd/patchbay*.volume ~/.config/containers/systemd/patchbay*.network
   tar -xz -C ~/.config/containers/systemd -f patchbay-quadlet.tar.gz
   systemctl --user daemon-reload
   systemctl --user restart patchbay
   ```

   The restart stops and starts every unit, and the new images pull at the
   start. patchbay backs up its database before it migrates it
   ([The automatic backup](deployment.md#the-automatic-backup)).

   If you keep full copies of units for Podman 4.9, the `rm -f` and the `tar`
   use the system's directory for users instead, as in
   [Override a unit](#override-a-unit).

1. Open `/ops`: the header shows the running version. When the bundle is
   behind the stack revision that the running release ships, **Ops** says so
   and shows these steps for the running release.

**Don't use `AutoUpdate=registry`.** The units name each image by release
(`ghcr.io/dsmorgan/patchbay:0.37.0`), not by a moving tag, so the auto-update
timer finds nothing newer. If you changed them to a moving tag, an update
would replace one image without the others, and without the release notes, the
pre-upgrade backup, or a bundle that matches. An upgrade moves the units and
the images together, and you read the notes first.

## Go back

Going back runs the earlier release of patchbay on the newer release's
engines, as on Docker: only the `patchbay`, `patchbay-poller`, and
`patchbay-init` units change their image, and the engines stay on the newer
release, which the release before it supports
([ADR-0006](adr/0006-upgrades.md), stack rule 5). Don't put the earlier bundle
back: its monitoring engine would start on a database that the newer engine
has already migrated, and patchbay's backup doesn't hold that database.

You can go back one minor only, to the release that you upgraded from.
patchbay never migrates its database backwards, so restore the backup that
the upgrade took, with the newer image, before you start the earlier one. The
restore needs the stack stopped.

1. Stop the stack, and find the newer image, which is the one that the
   `patchbay` unit runs now (the command prints, for example,
   `ghcr.io/dsmorgan/patchbay:0.37.0`):

   ```sh
   systemctl --user stop patchbay
   systemctl --user cat patchbay | grep -o 'ghcr.io/dsmorgan/patchbay:[^ ]*' | sort -u
   ```

1. Restore the newest backup that an upgrade took, in a one-off container
   with the same data volume. Use the image that the last command printed:

   ```sh
   podman run --rm -v patchbay-data:/data ghcr.io/dsmorgan/patchbay:0.37.0 patchbay restore --pre-upgrade
   ```

   To restore a backup of your own instead, name its path as the container
   sees it: `patchbay restore /data/backups/patchbay-2026-01-01.db`. The
   command keeps your current password. See [Restore](deployment.md#restore)
   for everything it checks and keeps.

1. Set the image of patchbay's three units to the earlier release, and check
   it. This is the one edit of the extracted units that the guide asks for.
   The pattern matches patchbay's own image only, so the engines' units keep
   theirs. The next upgrade removes the units and extracts the new ones,
   which ends the go back.

   Two kinds of override win over this edit, so deal with them first:

   - If you keep full copies of units for Podman 4.9
     ([Override a unit](#override-a-unit)), the bundle is in the system's
     directory for users. Run the `sed` below on the files there, with
     `sudo` (`/etc/containers/systemd/users/$(id -u)/$unit.container`), and
     also on each copy of these three units that you keep in
     `~/.config/containers/systemd`, because the copy wins.
   - A drop-in that sets `Image=`, such as the example in
     [Override a unit](#override-a-unit), wins too: set the image there
     instead.

   Set `VERSION` to the release that you go back to, set the images, and
   show the image that each unit now runs:

   ```sh
   VERSION=0.36.0
   for unit in patchbay patchbay-poller patchbay-init; do
     sed -i "s#^Image=ghcr.io/dsmorgan/patchbay:.*#Image=ghcr.io/dsmorgan/patchbay:$VERSION#" ~/.config/containers/systemd/$unit.container
   done
   systemctl --user daemon-reload
   for unit in patchbay patchbay-poller patchbay-init; do
     echo "$unit: $(systemctl --user cat $unit | grep -o 'ghcr.io/dsmorgan/patchbay:[^ ]*' | sort -u)"
   done
   ```

   The last loop prints three lines, and each names the release that you
   go back to, such as `patchbay-poller: ghcr.io/dsmorgan/patchbay:0.36.0`.
   If a line names another release, or more than one image, a copy or a
   drop-in still sets that unit's image. Fix it, run `daemon-reload`, and
   check again before you start: a unit that runs the newer image would
   migrate the restored database forward again.

1. Start the stack:

   ```sh
   systemctl --user start patchbay
   ```

1. Open `/ops`: the header shows the earlier release.

The CI job takes a backup, restores it with the commands in step 2, restarts,
and checks that the password still signs in. It also starts the previous
release's bundle, adds a simulated device, upgrades to the new bundle, and
goes back with the commands above, including the check of each unit's
image. After the upgrade and after going back,
it checks what the Compose upgrade test checks: the engines' health, that
their link files and token didn't change and the engine takes the token, and
a poll that reads both engines and the device. After going back, it also
checks that patchbay runs the earlier release and the engines run the newer
one.

## Rootful install

A rootful install runs the units as root, under the system's systemd. The CI
job doesn't test it, and the differences are the paths and the `sudo`:

| Rootless | Rootful |
| --- | --- |
| `~/.config/containers/systemd` | `/etc/containers/systemd` |
| `~/.config/patchbay/.env`, `init.env` | `/etc/patchbay/.env`, `init.env` |
| `systemctl --user ...` | `sudo systemctl ...` |
| `journalctl --user -u patchbay` | `sudo journalctl -u patchbay` |
| `podman logs patchbay` | `sudo podman logs patchbay` |
| `loginctl enable-linger` | not needed |
| a copy in `~/.config/containers/systemd` over `/etc/containers/systemd/users/UID` | a copy in `/etc/containers/systemd` over `/usr/share/containers/systemd` |

Extract with `sudo tar -xz -C /etc/containers/systemd -f patchbay-quadlet.tar.gz`,
and run the restore with `sudo podman run ...` and the go back's `sed` with
`sudo sed`. Rootful containers use root's
user namespace, so the volumes belong to real uid 10001 and the other users on
the host.

## Remove

This stops the stack and deletes the containers, the volumes (the database,
the key file, and the config history), and the networks. Back up first
([Back up](deployment.md#back-up)).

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

Stop the network and volume units before you delete anything. They stay
active after the containers stop, and while they are active, systemd treats
their networks and volumes as made. After a reinstall in the same session, the
new `patchbay.service` then fails because `podman network rm` deleted a network
that systemd doesn't remake. For a rootful install, use `sudo systemctl`, the
paths in [Rootful install](#rootful-install), and `sudo podman`.

## Troubleshoot

- **`patchbay.service` doesn't exist after `daemon-reload`.** Quadlet
  generates it from `patchbay.container`, and `systemctl --user cat
  patchbay.service` shows it. If that fails, read the generator's errors in
  `journalctl --user`: a unit with a key that your Podman doesn't know fails
  there.
- **`Error: unable to find network with name or ID patchbay-default` after
  a remove and a reinstall.** The network unit from before the remove is still
  active, so systemd doesn't make the network again. Restart the two network
  units, and then start patchbay:

  ```sh
  systemctl --user restart patchbay-default-network.service patchbay-engines-network.service
  systemctl --user start patchbay
  ```

  [Remove](#remove) stops those units first, so a remove that follows the guide
  doesn't cause this. A reboot or a new login session also clears it.
- **The stack stops when you log out.** Run `loginctl enable-linger`.
- **A network or alias error at the first start.** The backend isn't
  netavark. See [Requirements](#requirements).
- **The setup code isn't in `podman logs patchbay`.** Read
  `journalctl --user -u patchbay`, which keeps the log after a restart, for
  example when the container has restarted since.

## What the bundle doesn't have

- **patchbay alone.** The Compose path has `compose.app.yaml`, which runs the
  two patchbay services and leaves the engines to you. The bundle has no form
  of it: every start brings up the monitoring and config backup engines. To
  point patchbay at a LibreNMS and an Oxidized that you run yourself on a
  Podman host, use the Docker path, or write your own units, which the project
  doesn't test.
- **The debug proxy.** The stack file's `debug-proxy` service has no unit. To
  look inside the monitoring engine, use its command line, which needs no
  port:

  ```sh
  podman exec -u librenms patchbay-monitor lnms list
  podman exec -it -u librenms patchbay-monitor lnms user:add --role=admin debug-admin
  ```

  To open its web UI, publish the port on the loopback address for as long as
  you need it, and read the warning that follows. Put this in a drop-in
  `~/.config/containers/systemd/patchbay-monitor.container.d/local.conf` (on
  4.9, add the same line to a full copy of `patchbay-monitor.container`):

  ```ini
  [Container]
  PublishPort=127.0.0.1:8000:8000
  ```

  Then run `systemctl --user daemon-reload && systemctl --user restart
  patchbay-monitor`, open `http://127.0.0.1:8000` (from another machine, an SSH
  tunnel to the host's port 8000), and sign in with the account that you made.
  Delete the drop-in and restart the unit when you finish. Nothing stands in
  front of this port, as the proxy's password does on Docker, so keep it on the
  loopback address, and don't leave it open. The config backup engine has no
  web listener while patchbay writes its config.
