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
   Open http://<this host>:8080/setup and enter the setup code 4F7K-92QM
   ```

1. Open `http://<this host>:8113/setup`, which is the port that the unit
   publishes (the log names the container's port, 8080), enter the code, and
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

A release replaces the units, so don't edit the files that you extracted.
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

You can go back to a release that has a bundle, which is any release from
0.36.0. patchbay never migrates a database backwards, so restore the backup
that the upgrade took, with the newer image, before you start the earlier one.
The restore needs the stack stopped.

1. Stop the stack, and find the newer image, which is the one the units name
   now (the line shows, for example, `Image=ghcr.io/dsmorgan/patchbay:0.37.0`):

   ```sh
   systemctl --user stop patchbay
   grep '^Image=' ~/.config/containers/systemd/patchbay.container
   ```

1. Restore the newest backup that an upgrade took, in a one-off container
   with the same data volume. Use the image from the `Image=` line:

   ```sh
   podman run --rm -v patchbay-data:/data ghcr.io/dsmorgan/patchbay:0.37.0 patchbay restore --pre-upgrade
   ```

   To restore a backup of your own instead, name its path as the container
   sees it: `patchbay restore /data/backups/patchbay-2026-01-01.db`. The
   command keeps your current password. See [Restore](deployment.md#restore)
   for everything it checks and keeps.

1. Put the earlier release's bundle in place, and start:

   ```sh
   VERSION=0.36.0
   curl -fsSLO https://github.com/dsmorgan/patchbay/releases/download/v$VERSION/patchbay-quadlet.tar.gz
   rm -f ~/.config/containers/systemd/patchbay*.container ~/.config/containers/systemd/patchbay*.volume ~/.config/containers/systemd/patchbay*.network
   tar -xz -C ~/.config/containers/systemd -f patchbay-quadlet.tar.gz
   systemctl --user daemon-reload
   systemctl --user start patchbay
   ```

   Set `VERSION` to the release that you go back to.

The CI job takes a backup, restores it with the commands in step 2, restarts,
and checks that the password still signs in. On a run with an earlier
release's bundle, it also upgrades, goes back with `--pre-upgrade`, and checks
the release and the data.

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
and run the restore with `sudo podman run ...`. Rootful containers use root's
user namespace, so the volumes belong to real uid 10001 and the other users on
the host.

## Remove

This stops the stack and deletes the containers, the volumes (the database,
the key file, and the config history), and the networks. Back up first
([Back up](deployment.md#back-up)).

```sh
systemctl --user stop patchbay
rm -f ~/.config/containers/systemd/patchbay*.container ~/.config/containers/systemd/patchbay*.volume ~/.config/containers/systemd/patchbay*.network
rm -rf ~/.config/containers/systemd/patchbay*.container.d
systemctl --user daemon-reload
podman volume rm $(podman volume ls -q --filter name=patchbay)
podman network rm patchbay-default patchbay-engines
rm -r ~/.config/patchbay
```

## Troubleshoot

- **`patchbay.service` doesn't exist after `daemon-reload`.** Quadlet
  generates it from `patchbay.container`, and `systemctl --user cat
  patchbay.service` shows it. If that fails, read the generator's errors in
  `journalctl --user`: a unit with a key that your Podman doesn't know fails
  there.
- **The stack stops when you log out.** Run `loginctl enable-linger`.
- **A network or alias error at the first start.** The backend isn't
  netavark. See [Requirements](#requirements).
- **The setup code isn't in `podman logs patchbay`.** Read
  `journalctl --user -u patchbay`, which keeps the log after a restart.
