# Deploying patchbay

patchbay is an aggregator: it renders what LibreNMS, Oxidized, and your
platform APIs already collect. The stack file runs patchbay and those
engines together, so you can start from nothing. It's a release asset that
you download once and never edit.

## Quick start

```sh
mkdir patchbay && cd patchbay
curl -fsSLO https://github.com/dsmorgan/patchbay/releases/latest/download/compose.yaml
docker compose up -d
docker compose logs patchbay
```

You need no env file, no `chown`, and no `sudo`. The first lines that say
what to do are the release, the stack revision, and a setup code. Your release,
revision, and code can differ:

```text
patchbay  | patchbay X.Y.Z, stack revision N
patchbay  | This install has no password yet.
patchbay  | Open http://<this host>:8113/setup and enter the setup code 4F7K-92QM
patchbay  | (That is the stack file's port. If you changed it, with PATCHBAY_PORT in Compose or PublishPort= in the Podman unit, use yours.)
```

Lines from the web server follow, and end with
`patchbay is ready on port 8113, unless you changed it (8080 is only inside the container)`.
patchbay can't see which port the host gives its container.

The browser takes it from there, on `http://<this host>:8113/setup`, the port
that the stack file publishes. A new install takes 8 steps in all: the 4
commands above, and then 4 screens, or 3 if a UniFi controller runs your network.

5. **A password.** Enter the setup code, and choose a password. Sign-in is on
   from then. See [Set the first password](#set-the-first-password).
6. **Your first switch.** Enter an SNMP credential, and then the switch's
   hostname or IP address. patchbay looks up the other one and shows you both,
   and **Add this device** adds the switch to the monitoring engine. If you want
   its config backed up, enter a read-only login after that. If a UniFi controller
   or console runs your network, select **UniFi** at the top instead: [its
   screen](#set-up-with-a-unifi-controller) takes the place of this one and the next.
7. **Its neighbors.** patchbay lists the devices that the switch hears over
   LLDP or CDP and that nothing monitors yet, usually within a few minutes. You
   don't have to wait for the list: it's on **Settings** too.
8. **Platforms, key file, and backups.** Add what SNMP can't see, if you run it:
   the firewall, the wireless controller, the hypervisor, and IPAM, each with
   **Test connection**. Copy the key file off the host with the command that the
   screen shows, and check the switch for scheduled backups.

You edit no file, and you can skip any screen after the password. See
[Finish the setup](#finish-the-setup) for each one.

**Requirements:** Docker Engine 24.0 or later, with Docker Compose 2.20.1 or
later (the `docker compose` plugin, not the old `docker-compose`). Check with
`docker version` and `docker compose version`. On a Synology NAS, Container
Manager installs both.

**Podman:** the release also attaches the stack as Podman units
(`patchbay-quadlet.tar.gz`), for Podman 4.9 or later with the netavark
network backend. See [Run patchbay with Podman](podman.md) for the install,
upgrade, going back, and a rootful install.

**Upgrade:** `docker compose pull && docker compose up -d`, run where
`compose.yaml` is. See [Upgrade](#upgrade).

**Remove:** `docker compose down -v` removes the containers, the networks, and
every named volume, and leaves the directory. It deletes the database, so
[back it up](#back-up-and-restore) first if you want to keep anything.

If you already run LibreNMS and Oxidized, use `compose.app.yaml` instead. It
has only the two patchbay services, and you save it as `compose.yaml`, so
every other command stays the same:

```sh
mkdir patchbay && cd patchbay
curl -fsSL -o compose.yaml https://github.com/dsmorgan/patchbay/releases/latest/download/compose.app.yaml
docker compose up -d
docker compose logs patchbay
```

On a host with sign-in off, **Ops** can't switch a LibreNMS source that
reaches the built-in engine by its older name to managed: the offer stays open
without a **Switch to managed** button, because editing a source takes sign-in.
Turn on sign-in, or set `PATCHBAY_OPEN_SOURCE_EDITING=on` in your env file for
the change and turn it off afterward. Leave the item open until then:
**Keep the source** closes it for good. Adopting the engine's devices also needs sign-in: the
override doesn't cover devices. Managed mode only adds devices to the engine,
so leaving them unadopted is safe until you sign in.

## The stack file

`compose.yaml` runs eight services, and has a ninth that stays off until you troubleshoot. Each has a role name, so a later release
can put other software behind the same name:

| Service | What it runs |
|---|---|
| `patchbay` | The web UI. The only service that publishes a port |
| `poller` | patchbay's poller, from the same image |
| `init` | Runs once at each start, and exits: writes the monitoring database's password |
| `monitor` | The monitoring engine, LibreNMS today. Also answers as `librenms` |
| `monitor-poller` | The monitoring engine's poller, the LibreNMS dispatcher |
| `monitor-db` | The monitoring engine's database, MariaDB |
| `monitor-cache` | The monitoring engine's cache, Redis |
| `config-backup` | The config backup engine, Oxidized today. Also answers as `oxidized` |
| `debug-proxy` | Off unless you start it: opens the monitoring engine's UI on `127.0.0.1` of the Docker host. See [Troubleshoot](#troubleshoot) |

`monitor-db` and `monitor-cache` sit on an internal network, with no route
in or out. The monitoring engine's web UI isn't published (unless you start `debug-proxy`): patchbay reaches it at
`http://monitor:8000` on the Compose network. The config backup engine has
no web listener while patchbay writes its config: patchbay reads its git
repository, its device list, and the record of each device's last run from
the `configs` volume, which the two share. See [Config history from the
engine's files](configuration.md#config-history-from-the-engines-files).
The engine images, `ghcr.io/dsmorgan/patchbay-monitor` and
`ghcr.io/dsmorgan/patchbay-config-backup`, share patchbay's tags, so one
`docker compose pull` moves the whole stack to versions that were tested
together. See [Engine images](#engine-images).

The file keeps everything in named volumes, which Compose creates with the
right owners:

| Volume | What it holds | Mounted in |
|---|---|---|
| `data` | `patchbay.db`, `patchbay.key`, backups, and snapshots (`/data`) | `patchbay`, `poller` |
| `share` | Copies that leave the host (`/share`) | `patchbay`, `poller` |
| `configs` | The config backup engine's config, device list, and repository | `config-backup`; `patchbay` and `poller`, through the engine's group (30000), write the config and the device list when they are patchbay's |
| `requests` | What patchbay asks of the monitoring engine | `patchbay` and `poller` write; `monitor` reads, and removes an SNMP request once it has read it |
| `requests-config-backup` | What patchbay asks of the config backup engine: to forget a device's SSH host key (#425) | `patchbay` and `poller` write; `config-backup` reads |
| `link` | The monitoring engine's address and token for patchbay | `monitor` writes; `monitor-poller`, `patchbay`, and `poller` read |
| `link-config-backup` | The config backup engine's address for patchbay (`/run/patchbay/link-config-backup`) | `config-backup` writes; `patchbay` and `poller` read |
| `engine-secrets` | The monitoring database's password | `init` and `monitor` write; `monitor-poller` and `monitor-db` read |
| `dbdata` | The monitoring database | `monitor-db` |
| `lnms_data` | The monitoring engine's files and graphs | `monitor`, `monitor-poller` |

Every patchbay service runs as uid 10001 with `no-new-privileges` and no
Linux capabilities, and passes the file's revision to patchbay as
`PATCHBAY_STACK`.

### Local values: the .env file

Compose reads an optional `.env` beside `compose.yaml`. It has at most these
keys, and each one except `MYSQL_PASSWORD` has a default:

| Key | Default | What it sets |
|---|---|---|
| `PATCHBAY_VERSION` | `latest` (from 1.0, the major tag, such as `1`) | patchbay's image tag. To hold the whole stack at a release, set this key and `PATCHBAY_ENGINES` to it |
| `PATCHBAY_ENGINES` | The same as `PATCHBAY_VERSION`'s default | The engine images' tag |
| `PATCHBAY_PORT` | `8113` | The host port of the web UI |
| `PATCHBAY_BIND` | `0.0.0.0` | The host address the port listens on, such as `127.0.0.1` behind a reverse proxy, or `::` for IPv6 |
| `PATCHBAY_DATA` | The volume `data` | Where `/data` lives |
| `PATCHBAY_CONFIGS` | The volume `configs` | Where the config backup engine's files live |
| `PATCHBAY_SHARE` | The volume `share` | Where `/share` lives |
| `MYSQL_PASSWORD` | None | `compose.yaml` only, to keep an existing monitoring database: `init` adopts it once, while `engine-secrets` has no password. A new install doesn't need it |
| `TZ` | `UTC` | The time zone of every container. The UI shows clock times in it, and the daily snapshot and the scheduled backup follow it. See [Time zone](configuration.md#time-zone) |

A path in `PATCHBAY_DATA`, `PATCHBAY_CONFIGS`, or `PATCHBAY_SHARE` makes that
volume a folder on the host. Start it with `./` or `/`, as in
`PATCHBAY_DATA=./data`: a bare name is a volume. A folder keeps the host's
owner, so it must be writable by uid 10001, as
[Container user and upgrading](#container-user-and-upgrading) describes. An
existing install uses these keys to keep its data where it is.

`PATCHBAY_VERSION` and `PATCHBAY_ENGINES` are separate on purpose: going
back to an earlier release sets `PATCHBAY_VERSION` alone, after you
[restore](#restore) the database, and the engines stay on the newer release.

### patchbay's env file: data/.env

This `.env` configures Compose. patchbay's own env file is another file,
`/data/.env` in the container, and the stack needs none: sign-in, data
sources, and settings live in the database. To set a variable that only the
env file takes, such as `PATCHBAY_AUTH` or an OIDC setting
([configuration.md](configuration.md)), write the file into `/data`, private
to uid 10001. The two files never share keys. With the default `data` volume,
put it in with the one-off container that
[Move files into and out of a volume](#move-files-into-and-out-of-a-volume)
describes, then restart both services:

```sh
curl -fsSLO https://raw.githubusercontent.com/dsmorgan/patchbay/main/.env.example
cp .env.example patchbay.env     # edit patchbay.env: uncomment only what you need
docker compose run --rm --no-deps -T --entrypoint sh patchbay \
  -c 'umask 077; cat > /data/.env' < patchbay.env
docker compose restart patchbay poller
```

With a folder on the host (`PATCHBAY_DATA=./data`), write the file there
instead:

```sh
sudo install -o 10001 -g 10001 -m 600 .env.example data/.env
sudoedit data/.env             # uncomment only what you need
docker compose restart patchbay poller
```

After a later edit, copy the file out, change it, put it back, and restart
both services the same way. The file can hold credentials: delete your
working copy when you finish.

### Move files into and out of a volume

A new install keeps `/data`, `/share`, and the config backup engine's files
in named volumes. Docker keeps a volume under its own directory, and you
can't open it with a file manager or write to it as yourself. Commands in this
guide that name `data/...` assume a folder on the host
(`PATCHBAY_DATA=./data`). With a volume, use these routes instead. Run every
command where `compose.yaml` is.

**Copy a file out.** `docker compose cp` copies from a running or a stopped
service, and the copy belongs to you:

```sh
docker compose cp patchbay:/data/patchbay.key ./patchbay.key
chmod 600 patchbay.key
```

**Put a file in.** Don't use `docker compose cp` for this: it doesn't give the
file to uid 10001, and patchbay then can't read it. Write the file from a
one-off container that runs as uid 10001, with the file on its standard input.
The file belongs to 10001 and has mode 600, and you need no `sudo`:

```sh
docker compose run --rm --no-deps -T --entrypoint sh patchbay \
  -c 'umask 077; cat > /data/patchbay.key' < patchbay.key
```

The same command puts back an env file (`/data/.env`). It runs whether or not
the services run: restart them afterward.

**Restore a backup of your own.** Put the file in with the same route, then
name it as the container sees it. The restore needs the services stopped:

```sh
docker compose stop patchbay poller
docker compose run --rm --no-deps -T --entrypoint sh patchbay \
  -c 'umask 077; mkdir -p /data/backups; cat > /data/backups/restore.db' < patchbay-2026-01-01.db
docker compose run --rm patchbay patchbay restore /data/backups/restore.db
docker compose up -d
```

**Copy the config history out and back.** The history is the git repository
`repo/` in the `configs` volume, and the config backup engine owns it (uid and
gid 30000). Copy it out of the engine's container:

```sh
mkdir -p configs-backup
docker compose cp config-backup:/home/oxidized/.config/oxidized/repo configs-backup/
```

To put it back, for example on a new host after a restore, stop the engine and
move the history that it has now out of the way:

```sh
docker compose stop config-backup
docker compose run --rm --no-deps --user oxidized --entrypoint mv config-backup -T \
  /home/oxidized/.config/oxidized/repo /home/oxidized/.config/oxidized/repo-before
```

If `mv` says that there is no `repo`, there is nothing to move: go on. If it says
that `repo-before` isn't empty, you did this before: use another name, such as
`repo-before-2`.

Then copy your `repo` folder in, and start the engine:

```sh
docker compose cp configs-backup/repo config-backup:/home/oxidized/.config/oxidized/
docker compose start config-backup
```

**The copy replaces the history, and doesn't merge with it.** Commits made since
you took the copy are only in `repo-before`, which patchbay doesn't show. Don't
leave out the move: a copy over an existing `repo` loses those commits.

The engine gives the files back to its own user when it starts Oxidized, and that
start needs a device in the list. Until then patchbay may not be able to read the copy.

The copy holds your device configs, so treat it like a backup of the database.
The engine's other files in `configs` (its config, device list, and
`hostkeys/`) are patchbay's to write, and patchbay writes them again.

#### Move a volume to a folder on the host

Setting `PATCHBAY_DATA=./data` doesn't move anything. The key makes Compose
mount that folder in place of the volume. If the folder is empty and writable,
patchbay starts in setup mode on an empty database, while the old one stays in
the volume. Copy
first, then set the key:

1. Stop what uses the volume:

   ```sh
   docker compose stop patchbay poller
   ```

1. Copy the volume's files into a new folder, and give it to uid 10001. With
   rootless Docker or Podman, replace each `sudo chown` in this section as
   [Rootless Docker and Podman](#container-user-and-upgrading) describes.

   ```sh
   mkdir data
   docker compose cp patchbay:/data/. data
   sudo chown -R 10001:10001 data
   sudo chmod 700 data
   ```

1. Set the key in the `.env` beside `compose.yaml`, and start:

   ```sh
   echo 'PATCHBAY_DATA=./data' >> .env
   docker compose up -d
   ```

1. Open `/ops` and check the database and the key file are the ones you
   had: the install lists your sources and shows no setup code.
   If the page offers a setup code instead, the folder has no database: run
   `docker compose down`, remove the line from `.env`, and start again. The
   volume still has everything.

1. When you have a backup of the folder and everything works, remove the old
   volume. `docker volume ls` shows it as `<directory>_data`, where
   `<directory>` is the name of the folder that holds `compose.yaml`:

   ```sh
   docker volume rm <directory>_data
   ```

The other two volumes move the same way. Stop the services in the third column,
copy, set the key, and start:

| Volume | Key | Stop | Copy | Owner |
|---|---|---|---|---|
| `share` | `PATCHBAY_SHARE` | `patchbay poller` | `docker compose cp patchbay:/share/. share` | `10001:10001` |
| `configs` | `PATCHBAY_CONFIGS` | `config-backup patchbay poller` | `docker compose cp config-backup:/home/oxidized/.config/oxidized/. configs` | `30000:30000` |

Give the new folder to its owner with `sudo chown -R OWNER FOLDER`. The config
backup engine sets its folder's mode itself when it starts. To go from a folder
back to a volume, remove the key and restore a backup, with the key file put
back as above.

### Local changes: compose.override.yaml

Compose merges `compose.override.yaml` into `compose.yaml` when both are in
the directory, so a change there survives a refresh of the stack file. For
example, to cap the poller's memory:

```yaml
services:
  poller:
    mem_limit: 512m
```

### Install a plugin

A plugin adds a data source that patchbay doesn't have
([Writing a collector](collectors.md)). It's a Python package, and the image has
no way to add one while it runs, so you build a small image on top of
patchbay's.

> **A plugin is trusted code.** It runs inside patchbay and can read
> everything that patchbay can: the database, the key file, and the address and
> credential of every source. Install only a plugin whose author you trust,
> and pin its version.

1. Beside `compose.yaml`, create `plugins/Dockerfile`. Replace the package and
   version in the last `RUN` line with your plugin's:

   ```dockerfile
   ARG PATCHBAY_VERSION=latest
   FROM ghcr.io/dsmorgan/patchbay:${PATCHBAY_VERSION}
   USER root
   # keep every library that patchbay uses at the version it was tested with
   RUN uv pip freeze --python /app/.venv/bin/python | grep -v '^patchbay' > /tmp/pins.txt
   RUN uv pip install --python /app/.venv/bin/python --no-cache --constraints /tmp/pins.txt \
       patchbay-example==1.2.3
   USER 10001:10001
   ```

   For a plugin that isn't on PyPI, copy its folder in (`COPY my-plugin
   /tmp/my-plugin`) and install `/tmp/my-plugin`.

1. Add this to `compose.override.yaml`. Both services need the plugin: the
   poller runs it, and the web service lists it and runs the **Poll** button.

   ```yaml
   x-plugins: &plugins
     image: patchbay-plugins:${PATCHBAY_VERSION:-latest}
     pull_policy: never
     build:
       context: plugins
       args:
         PATCHBAY_VERSION: ${PATCHBAY_VERSION:-latest}

   services:
     patchbay: *plugins
     poller: *plugins
   ```

   Keep `pull_policy: never`. Without it, `docker compose pull` looks for an
   image of that name on Docker Hub, where anyone could publish one.

1. Build the image and start it:

   ```sh
   docker compose build --pull && docker compose up -d
   ```

1. Open **Settings > Sources**. The plugin's row says whether it loaded, and if
   not, why. If it says that you haven't set it up, select **Add a source**.
   With sign-in off, [import its
   settings](configuration.md#plugins-in-the-settings-file) instead.

At every upgrade, build the image again. `docker compose pull` updates only the
other images, and patchbay stays on the old release until you build:

```sh
docker compose pull && docker compose build --pull && docker compose up -d
```

To remove the plugin, delete those lines from `compose.override.yaml` and run
`docker compose up -d`. Then delete its source on **Settings > Sources**, if you set
it up there. Until you do, each poll says that the plugin isn't installed, and the source
goes stale. What the plugin reported ages out, as with any source that you remove.

### Refresh the stack file

The file carries a stack revision, which changes only when its layout
changes. A release supports every revision of its major, so an older file
keeps working after an upgrade. **Ops** shows the revision, and when the file
is older than the one that the running release ships, it shows two commands
that download the running release's file and apply it. For release `X.Y.Z`:

```sh
curl -fsSLO https://github.com/dsmorgan/patchbay/releases/download/vX.Y.Z/compose.yaml
docker compose up -d
```

For `compose.app.yaml`, the first command downloads that file as
`compose.yaml`. Ops names the running release's file, not the latest
release's, because the latest one can belong to the next major. From 1.x on, a
move to a new major is supported only from the last minor before it.

## Set the first password

A new install from the stack file starts in setup mode and needs no env file:
patchbay serves only `/setup` until you set a password. The log shows the
address and a setup code:

```sh
docker compose logs patchbay
```

```text
patchbay X.Y.Z, stack revision N
This install has no password yet.
Open http://<this host>:8113/setup and enter the setup code 4F7K-92QM
(That is the stack file's port. If you changed it, with PATCHBAY_PORT in Compose or PublishPort= in the Podman unit, use yours.)
```

Open the address on the port that the stack file publishes (8113 unless
`PATCHBAY_PORT` in `.env` says otherwise), enter the code
and a password of at least 8 characters, and sign-in is on from then: the
browser that set it is signed in, and goes on to the
[setup wizard](#finish-the-setup). The log
shows a new code at every start until someone uses one. To set the password
from the command line instead, use the command in
[Reset a lost password](#reset-a-lost-password). See
[First-run setup and the stored password](configuration.md#first-run-setup-and-the-stored-password).
This applies only to a database that the stack file creates: an install that
already has a database, or a compose file of your own that doesn't set
`PATCHBAY_STACK`, keeps the sign-in mode it has. An env file that sets a
password (`PATCHBAY_PASSWORD_HASH` or `PATCHBAY_PASSWORD`) skips setup: sign-in
is on with that password.

If you turn sign-in off with `PATCHBAY_AUTH=none` in the env file
(`/data/.env` in the container), also set `PATCHBAY_ALLOWED_HOSTS` there to
the names you open patchbay by,
for example `PATCHBAY_ALLOWED_HOSTS=patchbay.example.net`, and restart the
`patchbay` service. Otherwise a malicious web page can reach the UI through
your browser, and `/ops` shows a warning saying so.
[configuration.md](configuration.md#allowed-hosts) covers reverse proxies.

### Reset a lost password

If you set the password on the setup page or on **Settings**, patchbay stores
its hash in the database. To replace it, run this where `compose.yaml` is:

```sh
docker compose exec patchbay patchbay access set-password
```

With Podman:

```sh
podman exec -it patchbay patchbay access set-password
```

For a [rootful install](podman.md#rootful-install), put `sudo` first. The
command asks for the new password twice, and signs everyone out. You don't need
to restart anything.

If the command refuses and names a variable, the password is in your
configuration instead: in [patchbay's env file](#patchbays-env-file-dataenv),
`/data/.env`, or in `compose.override.yaml`. Make a new one:

```sh
docker compose exec patchbay patchbay hash-password
```

Put the `PATCHBAY_PASSWORD_HASH` line that it prints in place of the old
`PATCHBAY_PASSWORD_HASH` or `PATCHBAY_PASSWORD`. In `compose.override.yaml`,
write it as `PATCHBAY_PASSWORD_HASH: <hash>`, with each `$` as `$$`. Then run
`docker compose restart patchbay` for `/data/.env`, or `docker compose up -d` for
the override. Don't only remove the variable: on an older install, that turns
sign-in off. With `PATCHBAY_AUTH=oidc`, reset the password at your sign-in
provider.

## Finish the setup

On its first start, the monitoring engine sets itself up for patchbay: it
makes a service account and its API token, sets its discovery interval to one
hour, and writes its address and the token into the `link` volume. See
[What the engines share with patchbay](#what-the-engines-share-with-patchbay).
patchbay reads that volume by itself and polls both engines, so you add no
data source for them: **Settings** lists them as managed.

After the password, a new install goes on to the setup wizard. Each screen is
a part of **Settings**, and saves through it, so anything that you skip is
there later. Until you finish, **Settings** links back to the wizard, and
**Stop offering setup** on any screen takes the "Continue setup" box away while
leaving the screens open. An
install that you upgraded, moved, or restored has its devices already, and
doesn't show the wizard.

The first screen asks **What runs your network?** If patchbay is to read your
switches over SNMP, go on with the screen as it is. If a UniFi controller or
console runs your network, select **UniFi (a controller or console)**, or **Both** if
UniFi runs only some of it, such as your access points:
see [Set up with a UniFi controller](#set-up-with-a-unifi-controller). You can change
the answer there until you finish.

1. **Your first switch.** The screen has three steps, which stay in view and
   say when they are done:

   1. **SNMP credential:** a v2c community, or a v3 user. For v3, pick the level that
      the switch requires; the form starts at `authPriv`.
   2. **The switch:** enter its hostname or IP address. patchbay looks the other
      one up in DNS and shows you both. The lookup adds nothing: check the name
      and the address, and select **Add this device**. (Without JavaScript, or if
      you are faster than the lookup, the first **Add this device** only looks up,
      and the second one adds.) patchbay asks the monitoring engine to add the
      switch, monitored by that address, and shows the operating system and the
      hardware that the engine found. The engine checks the switch over SNMP
      first, which can take up to a minute. If the switch answers a ping and not
      SNMP, the form also takes the right community or password for the
      credential, until a device uses it. If the switch answers and gives no name
      and no type, the step isn't done: it names the likely cause, such as an SNMPv3
      level that is too low, and lets you delete the switch and add it again.
   3. **Config backup** (optional): a read-only login on the switch. patchbay
      writes the config backup engine's device list, and the engine starts by
      itself ([Config backup logins](configuration.md#config-backup-logins)). It
      fills in the **Oxidized model**, which tells the engine which commands to
      use, when it knows the one for the operating system. Otherwise, pick it
      yourself: see [Choose an Oxidized
      model](configuration.md#choose-an-oxidized-model). The engine checks each
      device's SSH host key against the one it recorded, and trusts the first key
      it sees, so add devices from a network that you trust, and use an account
      that can do nothing else ([SSH host keys](configuration.md#ssh-host-keys)).
      The step is done when a backup succeeded. If the switch refuses the login,
      the step says so by itself, and you correct the login there, or the model
      if that may be wrong. Without JavaScript, reload the page.

   On a new install the monitoring engine can take a few minutes to set itself
   up; until then the screen says that it is starting.
2. **Its neighbors.** patchbay lists the devices that your switches hear over
   LLDP or CDP and that match no device it knows. The list comes from the
   polls, and usually fills within a few minutes of the add. While it is empty,
   the screen polls by itself about every 30 seconds, for about 10 minutes
   after you add a switch. Without JavaScript, or after that, select **Poll
   now**. You can also go on and come back to the list on **Settings**. Add the
   ones that you want, with the same SNMP credential or another, or dismiss
   them. Enable LLDP or CDP on your switches: neighbor discovery is where the
   topology map's strongest evidence comes from.
3. **Platforms, key file, and backups.** The screen offers the other systems
   that patchbay can read by what they are: a firewall (OPNsense or pfSense), a
   wireless controller (UniFi), a hypervisor (vSphere), IP address management
   (phpIPAM), and what your plugins add. Add the ones that you run, and use
   **Test connection**, or skip this and add them later on **Settings**. The
   stack's own engines aren't on this list unless one has a problem. When the
   stack runs no monitoring engine, as with `compose.app.yaml`, your own
   LibreNMS is first on the list: add it first, because the map comes from it.
   Then copy the key file off the host. In the folder of your `compose.yaml`:

   ```sh
   docker compose cp patchbay:/data/patchbay.key ./patchbay.key
   chmod 600 patchbay.key
   ```

   With Podman, `podman cp patchbay:/data/patchbay.key ./patchbay.key`. Keep
   the copy apart from the database backups ([Back up the key
   file](#back-up-the-key-file)). patchbay offers no download of the key
   file, because a download would send it across the network, unencrypted on
   an install without HTTPS.

   The key decrypts the stored credentials and webhook URLs. `patchbay backup`
   leaves it out on purpose, so it's the one file that a backup can't replace:
   without it, a restore asks you to enter every credential again. Keep the copy
   off the host and apart from your backups, in a password manager for example,
   and then delete the local `./patchbay.key`. You need it only to restore onto a
   new volume or host ([Restore](#restore)). See
   [Back up the key file](#back-up-the-key-file).

   The screen asks you to confirm that you saved
   it, and has the switch for [scheduled backups](#scheduled-backups), which
   is on: one backup a day into the `backups` folder of the `data` volume
   (`/data/backups` in the container).

   When you have everything set up, select **Back up now**, and then **Download
   a backup**. The backup has your password, devices, and settings, so with the
   key file it restores the install. If you change something afterward, the
   screen says that no backup has everything yet: make another one. The poller's
   first backup can be from before you set anything up, so the screen doesn't
   offer it. **Finish setup** takes you to the map.

### Set up with a UniFi controller

A UniFi controller already knows its gateways, switches, access points, and clients, so
patchbay reads them from it. They need no SNMP credential and no config backup login. The
controller can be the Network application on your own server, or a UniFi OS console,
such as a Dream Machine or Cloud Gateway. **UniFi OS and UniFi gateways haven't been tested on real
hardware yet**: see [UniFi controllers](configuration.md#unifi-controllers).

With **UniFi (a controller or console)**, setup has these screens after the password:

1. **Your UniFi controller.** Make an account for patchbay on the controller or
   console first: a local one, not a ui.com account, with **View Only** access to the
   Network application and without two-step sign-in. Enter the account's user name and
   password, and the address:

   - A console, such as a Dream Machine or Cloud Gateway: `https://` and its IP address,
     without a port.
   - The application on your own server: its name and port, such as
     `https://unifi.example.net:8443`.

   **Site** is only for a controller with more than one site. Enter the ID of the one to
   read, which is in the address of the application's pages, after `/network/` or `/site/`.

   Most controllers at
   home sign their own certificate: under **Certificate check**, pick **off: accept any
   certificate**. patchbay then can't tell if something else on your network answers in
   the controller's place, and gets the password. To rule that out, use a CA file.

   **Test connection** saves nothing. **Save and read it** saves, reads the controller at
   once, and says what it found, or what is wrong. Correct that in the same form. Without
   JavaScript, you enter the password again after each test.
2. **Platforms, key file, and backups**, as above.

With **Both**, the controller's screen comes after the two for your switches.

The monitoring engine and the config backup engine keep running, and **Ops** says that they
have no devices. That's normal, and nothing warns about it. To add a switch later, select
**Both** on the first screen of setup, or after you finish, add it on **Settings** >
**Devices**.

### Set up with your own engines

With engines that you run yourself (`compose.app.yaml`), patchbay adds no
devices, so the wizard skips the first two screens and the question: add your devices in your
own LibreNMS. On the last screen, or under **Data sources** on **Settings**,
add your LibreNMS, with an API token that you generate at `/api-access` in
LibreNMS (see [Least privilege per
source](configuration.md#least-privilege-per-source)), and your Oxidized, and
use **Test connection**. Give each one an address that the container can
reach: `localhost` is the container itself, and a port published on the
host's own address is often unreachable from a container, which fails as
`Connection refused`. For an Oxidized that you run yourself, write its
`config` and `router.db` as in [Write Oxidized's files by
hand](#write-oxidizeds-files-by-hand).

If LibreNMS doesn't recognize a device, patchbay lists it on **Overview** under
**Other monitored devices**, and it raises no alert when it goes down. Select **choose**
beside it, pick its role, and save. You don't need LibreNMS for that. See [Device
roles](configuration.md#device-roles).

To add devices to the stack's monitoring engine without patchbay, or to use
the LibreNMS UI anyway, run `lnms` in its container:

```sh
docker compose exec -u librenms monitor lnms device:add --v2c -c <community> sw1.example.net
```

patchbay doesn't list a device added that way on **Settings** until you
[adopt it](configuration.md#adopt-devices). To use the LibreNMS UI, make an
account of your own with
`docker compose exec -u librenms monitor lnms user:add -r admin <name>`.
The stack file publishes no engine port, so start the debug proxy, which
publishes LibreNMS on `http://127.0.0.1:8000` of the Docker host, and read the
password it made for this start:

```sh
docker compose --profile debug up -d debug-proxy
docker compose logs debug-proxy
```

Sign in to the proxy as `debug` with that password, then to LibreNMS with your
account. On another machine, use an SSH tunnel, as
[Troubleshoot](#troubleshoot) describes. Close the proxy when you're done:
patchbay doesn't need it.

```sh
docker compose rm -sf debug-proxy
```

To configure the stack's Oxidized by hand instead of with logins, write the
`config` and `router.db` of [Write Oxidized's files by
hand](#write-oxidizeds-files-by-hand) on the host, then
copy them into the `configs` volume. patchbay never writes over files that you
wrote. The engine waits until the device list has a device, and then starts by
itself:

```sh
docker compose cp config config-backup:/home/oxidized/.config/oxidized/config
docker compose cp router.db config-backup:/home/oxidized/.config/oxidized/router.db
```

To move to logins later, add the devices and their logins on **Settings**,
then [switch to patchbay's files](configuration.md#switch-from-your-own-files).
patchbay doesn't read your files to do that.

### Write Oxidized's files by hand

Oxidized needs two files before it can back up configs: a `config` naming
your credentials and device models, and a `router.db` listing devices. A
minimal `config`, with the paths of the stack's config backup engine:

```yaml
username: backup-user
password: backup-pass
model: junos                # default; router.db overrides per device
interval: 3600
rest: 0.0.0.0:8888          # patchbay reads config history over this API
input:
  default: ssh
output:
  default: git
  git:
    user: oxidized
    email: oxidized@example.net
    repo: "/home/oxidized/.config/oxidized/repo/configs.git"
source:
  default: csv
  csv:
    file: "/home/oxidized/.config/oxidized/router.db"
    delimiter: !!str ":"
    map:
      name: 0
      ip: 1
      model: 2
```

And a `router.db` of `name:ip:model` lines listing your real devices:

```
core-switch:192.0.2.2:powerconnect
edge-switch:192.0.2.3:ios
```

Two behaviors to know about:

- **Oxidized exits if no line yields a usable device** (`source returns no
  usable nodes`), and a name that doesn't resolve is skipped, so
  placeholder entries copied verbatim crash-loop the container. List real
  devices; the `ip` column means the name doesn't need DNS. The stack's
  engine waits for a usable device instead of exiting.
- It logs that `rest:` is deprecated in favor of `extensions.oxidized-web`.
  That's harmless: the API that patchbay reads serves the same either way.

Use read-only device accounts. The git repository (`repo/` in the `configs`
volume) is your config history and the one thing in this stack that can't be
regenerated, so back it up.

### Verify

```sh
docker compose logs -f poller
```

Every configured source should report `[ok]`. On a new install, the two engines
are still starting for the first few minutes, and patchbay says so instead of
warning you: a warning that is still there after 30 minutes is a real one. For a
source that you added
yourself, `401` from LibreNMS means the token is wrong, and
`Connection refused` means an address points at the host instead of a name
that the container reaches. **Test connection** on **Settings** checks one
source at a time.

Open `http://<this host>:8113`: the dashboard lists every device, and the
topology map draws what the first poll saw. A device that you add appears once
the monitoring engine has read it, usually within a few minutes. Until then,
**Overview** and **Topology** name it, and say when to look or where its status
is. Port graphs can take about 15 minutes, because LibreNMS fills them in on its
own schedule. Declare what no protocol can
discover (cables to dumb devices, patch panels, internet connections) on the
**Settings** page as you go; [Operator declarations](configuration.md#operator-declarations)
lists what you can add. To load them all from a file instead, see
[The settings file](configuration.md#the-settings-file).

## Use HTTPS or a reverse proxy

patchbay serves plain HTTP at first: anyone who can watch your network traffic
can read your password and what the pages show. To use HTTPS, choose one of the
two ways below. The commands are for Docker Compose, where `compose.yaml` is.
If your `compose.override.yaml` already has a `patchbay` service, such as for a
[plugin](#install-a-plugin), add these keys to it. In place of `patchbay: *plugins`,
write `patchbay:` with `<<: *plugins` under it.

Both ways need a name for patchbay, such as `patchbay.example.net`, that your
router or DNS server points at this host. The host's IP address doesn't work in
the Caddy example.

### patchbay's own TLS

1. Put your certificate chain and private key, in PEM format, in the `data`
   volume. Both commands give the file to uid 10001, with mode 600:

   ```sh
   docker compose run --rm --no-deps -T --entrypoint sh patchbay \
     -c 'umask 077; mkdir -p /data/tls; cat > /data/tls/fullchain.pem' < fullchain.pem
   docker compose run --rm --no-deps -T --entrypoint sh patchbay \
     -c 'umask 077; mkdir -p /data/tls; cat > /data/tls/privkey.pem' < privkey.pem
   ```

1. Add this to `compose.override.yaml`, and run `docker compose up -d`:

   ```yaml
   services:
     patchbay:
       environment:
         PATCHBAY_TLS: direct
         PATCHBAY_TLS_CERT: /data/tls/fullchain.pem
         PATCHBAY_TLS_KEY: /data/tls/privkey.pem
   ```

Open `https://<name>:8113`. To renew, run the two commands again: patchbay loads
the new files within about a minute.

### A reverse proxy

This example runs [Caddy](https://caddyserver.com/) beside patchbay.

1. In the `.env` beside `compose.yaml`, set `PATCHBAY_BIND=127.0.0.1`, so that
   the network can't reach the plain HTTP port.
1. Create `Caddyfile`, with your name for patchbay:

   ```text
   patchbay.example.net {
       tls internal
       reverse_proxy patchbay:8080
   }
   ```

   `tls internal` signs the certificate with Caddy's own authority. Delete the
   line only if the name is public and the internet can reach this host on port
   80 or 443. Don't open a port only for this.
1. Add this to `compose.override.yaml`, and run `docker compose up -d`:

   ```yaml
   services:
     caddy:
       image: caddy:2
       ports: ["80:80", "443:443"]
       volumes:
         - ./Caddyfile:/etc/caddy/Caddyfile:ro
         - caddy_data:/data
       restart: unless-stopped

   volumes:
     caddy_data:
   ```

   If another program on this host uses port 80 or 443, such as a NAS's own UI,
   use that program's reverse proxy, or patchbay's own TLS.
1. With `tls internal`, your browser warns until you add Caddy's authority to
   each device's trusted certificates. Copy it out:

   ```sh
   docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt .
   ```

With another proxy:

- Pass on the browser's `Host` header, and set `X-Forwarded-Proto`. See
  [Behind a reverse proxy](configuration.md#behind-a-reverse-proxy).
- Serve patchbay at the root of a name. A sub-path, such as `/patchbay/`,
  doesn't work.
- For [restore on the setup page](#restore-on-a-new-host-from-the-setup-page),
  allow large uploads. nginx stops at 1 MB unless you raise
  `client_max_body_size`.

MCP clients use `https://<name>/mcp`, with your port if it isn't 443, and must
trust the certificate.

### If a request is refused

- `400`, `host not allowed`: `PATCHBAY_ALLOWED_HOSTS` is set, and the address that
  you used isn't in it. List the name without a port: an entry such as
  `patchbay.example.net:8113` stops matching when a proxy uses another port. See
  [Allowed hosts](configuration.md#allowed-hosts).
- `403`, `cross-origin request rejected`: a form arrived with a host name other
  than the one in your browser. Make the proxy pass on `Host`, with the port.

## Troubleshoot

If you forgot the password, [reset it](#reset-a-lost-password). For `400` or `403` behind HTTPS or a proxy, see [If a request is refused](#if-a-request-is-refused).

Each level needs less of patchbay to work than the one before it. Start at
the first and go down only as far as you need.

1. **In patchbay.** **Ops** shows each source, its last poll (on its
   **Collect** tab), and its errors. On an install from the stack file, the
   engine cards on its **Status** tab show each engine by role: a status
   light, its version (or "version unknown"), and when it last did its work.
   **Details** on a card, open when the engine needs a look, lists the
   engine's parts and its last error. For the monitoring engine it covers
   the database and the poller, as far as the engine's API reports them (the
   API says nothing of the cache). When an engine isn't healthy, the card
   shows the next level's command. A gray light, or gray text in **Details**,
   means that patchbay doesn't check it (you typed a source entry that replaces
   the engine) or that the engine's API doesn't report it: it is neither
   healthy nor a problem. An engine that lists no devices, though **Settings**
   has some for it, shows as a problem here, and as one `engine-empty` item on
   **Overview** and **Alerts** after a poll. It needs no Docker socket: patchbay asks
   each engine's API, and reads the files they share. A signed-in session
   can download a **support bundle** from the **Status** tab: versions, the stack revision, the
   health rows, recent poll errors, and your settings as the export on
   **Settings** shows them, as one JSON file. It holds no credential, token,
   or config text, so you can attach it to an issue after you read it.
2. **Logs.** `docker compose logs monitor` (or `config-backup`, `poller`).
3. **The monitoring engine's own UI on localhost.** The `debug-proxy` service
   publishes LibreNMS on `127.0.0.1:8000` of the Docker host, and nothing
   else. The config backup engine has no web listener to open while patchbay
   writes its config (#357); read its history on **Configs**, or its files with
   `docker compose exec config-backup ls /home/oxidized/.config/oxidized`. It belongs to the `debug` profile,
   so a plain `docker compose up -d` doesn't start it. Open and close it:

   ```sh
   docker compose --profile debug up -d debug-proxy    # open
   docker compose logs debug-proxy                     # the password
   docker compose rm -sf debug-proxy                   # close
   ```

   Neither command restarts another service. The proxy stops by itself
   after two hours, and stays stopped. Close it before you run
   `docker compose down`: a plain `down` can leave a running `debug-proxy`
   and its network behind, because the profile is off. (`down -v` deletes
   the stack's volumes, including the monitoring database; the proxy itself
   keeps no volume.)
4. **An engine's shell.** `docker compose exec monitor sh`.

### The proxy's password

Each start of the proxy makes a new random password and writes it once to
the proxy's own log. After the proxy stopped and started again, the log
holds each start's line: use the last one.

```text
debug-proxy: sign in as user debug with password 3qV0sXbJ1kTn8yH2fWcLzA (a new password at each start)
```

Your browser asks for it the first time that you open the port: enter the
user `debug` and that password. From the command line, use `curl -u debug`,
which asks for the password:

```sh
curl -u debug http://127.0.0.1:8000/login
```

The proxy forwards nothing without the password. It removes the password
from each request before the request reaches an engine, so LibreNMS still
asks for its own login, and closing the proxy ends the password. Anyone who
can run `docker compose logs` on the Docker host can read it, and they can
reach the engines anyway. If your Docker daemon sends container logs to
another system, such as syslog or a log server, the password goes there too:
close the proxy when you finish.

The password keeps out anyone who reaches the port from outside the Docker
host: they don't get LibreNMS's login page. A loopback port isn't
private on every engine: on Docker Engine before 28, a host on the same
network segment as the Docker host can reach a port that Docker publishes
on `127.0.0.1`. **Docker Engine 28 or later is still recommended**, because
it closes that gap; on Engine 24.0 to 27, the password is what keeps that
host out.

### What else the proxy refuses

The proxy is a plain forwarder in the patchbay image. It forwards only to
`librenms:8000`, and runs with `no-new-privileges` and
no Linux capabilities. It doesn't go around patchbay's sign-in, because
patchbay isn't behind it.

A web page that you open in your browser while the proxy is open can try
DNS rebinding: it makes its own host name resolve to `127.0.0.1`, and then
its script reads the engines through the port. Your browser keeps the
proxy's password for `localhost` and `127.0.0.1` only, so such a page
doesn't have it, and the proxy refuses the page before it asks for a
password: it forwards nothing unless the `Host` header is `localhost`,
`127.0.0.1`, or `[::1]` with the port of the connection (the answer is
`421`). It also refuses, with `403`, a request that the browser marks as
cross-site (`Sec-Fetch-Site` or `Origin`), such as a form or script on
another page that posts to the port, and a head that two parsers could read
differently, with `400`. Each connection carries one request, so the proxy
checks every request, not only a connection's first. Open the UIs by typing
`http://localhost:8000` or `http://127.0.0.1:8000`, not through a link on
another page, and don't map the ports to other numbers.

### Reach the proxy from another machine

The port is on the loopback address, so another machine doesn't see it. Use
an SSH tunnel from the machine where you want the browser:

```sh
ssh -L 8000:127.0.0.1:8000 user@docker-host
```

Then open `http://127.0.0.1:8000` there, and sign in with the proxy's
password. Keep the same port numbers on both ends of the tunnel: the proxy
answers a request for another port with `421`. Don't change the proxy's
address to reach it another way.

### Sign in to LibreNMS when you don't have a login

The stack's LibreNMS has no account until you make one. To make a temporary
admin, run this, and enter a password at the prompt:

```sh
docker compose exec -u librenms monitor lnms user:add --role=admin debug-admin
```

Delete the user under **Manage Users** in LibreNMS when you finish.

### Publish an engine UI every day

The proxy is for troubleshooting. If you want an engine's UI on a port all
the time, publish it in `compose.override.yaml`, which survives a refresh of
the stack file, and choose the address yourself. Put it on the loopback
address unless a reverse proxy or a firewall in front of it handles access:

```yaml
services:
  monitor:
    ports:
      - "127.0.0.1:8000:8000"
```

Then run `docker compose up -d`. Remove the lines and run it again to close
the port. A port that you publish this way has no proxy password in front of
it, and on Docker Engine before 28 a host on the same network segment can
reach it even on the loopback address. Don't publish Oxidized's port 8888
this way: its API has no authentication, and while patchbay writes the
engine's config, nothing listens there. Or use your own LibreNMS and Oxidized, which you
reach as you reach any other service, with `compose.app.yaml`.

## Verify snapshot delivery

A snapshot earns its keep only when it sits somewhere the tool host's
failure can't reach. Delivering copies to a share is half of that.
The other half is proving that the copy arrives and that you can open it with
the stack down. Do this once at install and again after any change to the
share or the sync.

1. Both patchbay services mount the share at
   `/share`. In the `.env` beside `compose.yaml`, set `PATCHBAY_SHARE` to a
   folder that your sync client reads, then run `docker compose up -d`:

   ```
   PATCHBAY_SHARE=/mnt/offsite/patchbay
   ```

   The folder must be writable by uid 10001, for example after
   `sudo chown 10001:10001 /mnt/offsite/patchbay`
   ([Container user and upgrading](#container-user-and-upgrading)). Then, on
   the **Backups** tab of **Settings**, turn on **Deliver snapshot copies to the
   share**. The switch is off until you do, and Settings says "There is no
   share" when the install doesn't mount `/share`. For a snapshot every
   night, also set **Daily snapshot at**, for example to 03:30. Backups
   never go to the share.

   **An install from your own compose file** mounts the share into **both**
   patchbay services (the nightly snapshot runs in the poller, the on-demand
   one in the web UI) and names it in `data/.env` by the path the container
   sees:

   ```yaml
   volumes:
     - ./data:/data
     - /mnt/offsite:/offsite       # NAS share, cloud-synced folder, …
   ```

   ```
   PATCHBAY_SNAPSHOT_DELIVER_DIR=/offsite/patchbay
   ```

   Restart `patchbay` so the web UI rereads the file. The variable still
   works and wins: while it is set, copies go to that folder, whatever the
   switch says, and **Settings** says that the env file sets the folder. To
   move to the share, remove the variable, restart, and turn the switch on.
   The share is mounted only where you mount it: mount it in both services,
   or the web UI and the poller disagree about whether there is a share.

2. Trigger a snapshot now instead of waiting for the nightly run: click
   **snapshot now** on `/snapshots`, or run
   `docker compose exec patchbay patchbay snapshot`.
   Success ends with `delivered to <dir>` (the CLI prints `-> <dir>`). A
   `written locally, delivery failed` line names the cause, usually a mount
   that isn't there or a directory the container can't write. The local
   snapshot exists either way.

3. Look at the share from another machine, not from inside the container.
   Expect `patchbay-latest.html` at the top and a timestamped copy in the
   folder for this year, as in [Snapshot layout](#snapshot-layout), and no
   `.part` file: each copy lands under a temporary name and is renamed, so
   a lingering `.part` is an interrupted copy.

4. If a sync client carries the share onward, wait for it to report the
   file and confirm the cloud copy too. Sync is the step this check exists
   for: a share that received the file is not yet a copy that survives the
   site.

5. Prove the done-when. Stop the stack with
   `docker compose down`, open the off-host
   `patchbay-latest.html` in a browser, and check that the map, a device
   page, and a port's detail all render. Then `up -d`.

Repeat step 3 the morning after the first scheduled run. The nightly path
is the poller's, with its own mount and its own `TZ`, so a working
on-demand snapshot doesn't prove it.

### Snapshot layout

The snapshot directory and the delivery directory share one layout. Each
timestamped snapshot, nightly, on-demand, or alert, sits in a folder named
for the year in its file name. `patchbay-latest.html` stays at the top, so
anything that points at it keeps working:

```
snapshots/
  patchbay-latest.html
  2026/
    patchbay-20261206-033000.html
    patchbay-20261206-141502-alert.html
  2027/
    patchbay-20270101-033000.html
```

The year comes from the file name, which is in local time (`TZ`), so the
snapshot from 23:59 on 31 December goes in that year's folder. Pruning
judges every year folder as one set, and removes a folder it leaves empty.
`/snapshots` lists all of them and keeps its links as
`/snapshots/<file name>`.

Let patchbay create the year folders. One that you create, or that a
`patchbay snapshot` run as root creates, must be writable by the uid the
services run as, or that year's snapshots fail. A year folder can't be a
symlink.

### Size the share for retention

Each snapshot prunes both the local directory and the share by **Snapshots to keep**
on **Settings**. The default settles at about
46 files per directory: 30 nightlies, the first of each of the last 12
months and 3 years, and the first snapshot ever taken. At about 5 MB each,
leave the share at least 250 MB. If your sync client keeps deleted files in
a trash or version history, pruned nightlies count against that quota too.
With **Take a snapshot on a critical alert** on, alert snapshots add up to
**Alert snapshots to keep** (10 by default) on top.

Check the tiers on `/snapshots`: each file shows the tier that keeps it, and
the page says how many it keeps. To change that, use **Snapshots to keep** on
**Settings**; see [Snapshot retention](configuration.md#snapshot-retention).

## Notifications

patchbay tells you when something goes wrong through *transports*: webhooks
that you configure on **Alerts → Transports**. No environment variable is
involved. The database stores each transport, and the page is the only place
to edit it. Two presets ship:

| Preset | What patchbay sends | Use it for |
|---|---|---|
| `kuma` | `GET` to an Uptime Kuma push URL every poll: `status=down` while any active alert routed to it meets the route's minimum severity, `status=up` otherwise. A transport's own `transport-failing` alert never holds it down. | Paging. Kuma owns the notification providers (email, chat, phone push), and the monitor also goes down if the poller stops running. |
| `generic` | A JSON `POST` when an alert raises, reminds, or clears, and for each one-shot event | n8n, Home Assistant, or a script of your own |

A *route* is a transport plus a minimum severity. The first transport you
add becomes the default route for warnings and above, so one transport is
enough to start. You can pick another default or route an individual rule
elsewhere under **Routes** on the same tab. `slow-link` routes nowhere by
default: it stays on the attention list without paging anyone.

A route decides who hears an alert when it raises, escalates, or reminds.
The clear goes to every transport that got one of those, whatever the
alert's severity or the rule's route is by then, so a receiver never stays
firing after you change a route.

The `gateway-degraded` rule covers only the gateways that your firewall
monitors. **Overview** shows any other as "not monitored", with a gray dot:
patchbay can't tell whether it's up, so it raises no alert. To turn on
monitoring, edit the gateway in OPNsense (**System → Gateways →
Configuration**) or pfSense (**System → Routing → Gateways**) and clear
**Disable Gateway Monitoring**. OPNsense selects that checkbox by default on a
gateway you add.

If you mark a gateway as down in the firewall, **Overview** shows it as "forced
down", with a red dot. It raises no alert, because someone did that on purpose.
If monitoring is also off, pfSense doesn't report that the gateway is marked as
down, so it shows as "not monitored".

A transport URL is a credential: Kuma's push token is part of the path.
patchbay encrypts the URL in its database with [the key
file](configuration.md#the-key-file), shows only the scheme and host
after you save it, and keeps it out of logs, poll output, alert history,
and snapshots. To change a URL, paste a new one in the transport's edit
form; leaving the field empty keeps the stored URL.

### Repeat a notification while an alert stays active

By default, patchbay notifies when an alert raises, when it escalates to a
higher severity, and when it clears. To hear about an alert that stays active, open **Alerts → Rules** and
set **remind every (minutes, 0 = never)** on the rule. patchbay then sends
the notification again each time that many minutes pass since the last notification for that alert
(a raise, an escalation, or an earlier remind), until the alert clears. The default is 0, which never repeats. Event rules
(`config-changed`, `snapshot-failed`) have no field, because they fire once.

Reminds reach `generic` transports. A Kuma monitor needs none: patchbay
pushes its state on every poll, so it stays down for as long as an alert
holds it. A silenced alert sends no reminds. Reminds go out on a poll, so
an interval shorter than your poll interval sends one per poll.

### Set up an Uptime Kuma push monitor

1. In Uptime Kuma, click **Add New Monitor** and set **Monitor Type** to
   **Push**.
2. Set **Heartbeat Interval** to at least twice the poll cycle. The poller
   pushes once per cycle, and a cycle is the poll itself plus
   **Time between polls** on **Settings** (300 seconds by default), so `600`
   suits the default. A shorter interval reports the poller down between healthy
   pushes.
3. Attach the notification providers that should hear about patchbay's
   alerts, then save, and copy the **Push URL**. It looks like
   `https://kuma.example.com/api/push/<token>?status=up&msg=OK&ping=`.
   Paste it as Kuma shows it; patchbay replaces the `status` and `msg`
   parameters on each push.
4. In patchbay, open **Alerts → Transports → add a transport**. Enter a
   name, choose **Uptime Kuma push monitor**, paste the push URL, and click
   **add**.
5. Click **test**. The transport's last result reads `test: HTTP 200` and
   Kuma records a heartbeat whose message starts with `patchbay test:`. The
   test pushes the monitor's current state, so it never flips a down
   monitor up.

Kuma now shows patchbay's state on every poll. While the monitor is down,
its message names the alert count and the worst alert, with its severity,
rule, text, how long it has fired, and a link. For the link to be absolute,
set **link base** under **Routes** to the address your browser uses for
patchbay.

One Kuma monitor serves one route. To page on critical alerts and only log
warnings, add two push monitors as two transports, and route each rule, or
the default, to the transport that should hear it.

### When delivery fails

Every request times out after 5 seconds, and the transports together get at
most 20 seconds per poll, so a slow receiver delays the poll's exit, never
its data. A generic notification that fails waits for the next poll and is
sent then. Each attempt is recorded in **History** as `notified` or
`delivery_failed`. A disabled transport sends nothing, but it keeps what
is queued for it, along with the clears of alerts it heard about, and sends
them when you enable it again. After three consecutive failed polls, the transport
itself becomes a `sources` item on the attention list, showing its last
error, until a delivery succeeds. That item follows the default route like
any other rule. When the failing transport is the default, the attention
list still shows the item, and a Kuma monitor that stops receiving pushes
goes down on its own.

### Detect a stopped poller

Alerts are raised by the poller, so a stopped poller raises none, and a
Kuma push monitor only notices after its heartbeat interval lapses.
patchbay's web service answers `/healthz` for this case:

| Response | Meaning |
|---|---|
| `200 ok` | The last poll finished within three poll intervals (15 minutes by default). |
| `503 stale` | No poll has finished for longer than that. The poller is stopped, stuck, or can't reach the database. |

The body is only `ok` or `stale`, so the endpoint reveals nothing about your
network and needs no sign-in, whatever `PATCHBAY_AUTH` says. It still obeys
`PATCHBAY_ALLOWED_HOSTS`: a monitor must send a Host header on the
allowlist. The check reads the database and takes no write lock. A poll
that is writing doesn't make it fail: when the database is busy, it answers
from the last poll time it read.

A poll counts when it finishes, whether or not its sources answered, so
`/healthz` reports the poller's liveness and not your network's health. The
alerts cover the network. Before the first poll, the endpoint answers `200`
for three poll intervals after the web service starts, then `503`. An
instance with no sources configured never polls, so it turns `stale` after
that grace period.

To monitor it from Uptime Kuma:

1. Click **Add New Monitor** and set **Monitor Type** to **HTTP(s)**. To
   match the body instead of the status code, choose **HTTP(s) - Keyword**
   and set **Keyword** to `ok`.
2. Set **URL** to `http://<patchbay host>:8113/healthz`, or the address you
   give your browser, behind a reverse proxy.
3. Set **Heartbeat Interval** to 60 seconds, attach your notification
   providers, and save. Kuma treats a `503` as down.

The image carries a health check that runs `patchbay healthcheck` every 60
seconds. The stack files name it again, because Podman ignores the image's
check, so you need no `healthcheck:` block of your own. In the web
container, it requests `/healthz` on the port and with the scheme the web
service uses: plain HTTP, or HTTPS without certificate verification when
`PATCHBAY_TLS=direct`. `docker ps` then shows `(unhealthy)` when polling
stops. The poller container has no listener, so its check passes without a
request. Compose only reports this and never restarts the container for it,
so a stale poller can't cause a restart loop. A `healthcheck:` block of your
own in `compose.override.yaml` replaces it.

To change how often patchbay polls, set **Time between polls** on
**Settings**. Both services use it without a restart.

## Keep monitoring through a DNS outage

LibreNMS resolves each device's hostname for every ping and SNMP check,
unless the device has an IP override (`overwrite_ip`). When your DNS server
sits behind the part of the network that failed, every name stops
resolving, LibreNMS marks every device down, and patchbay reports the whole
site down. patchbay's own sources resolve names the same way.

patchbay pins each LibreNMS device to the address DNS gives for its name
while DNS works, so LibreNMS keeps monitoring by address when it doesn't.
It's on by default once LibreNMS is a data source: you choose how it
behaves with **Pin LibreNMS devices to their DNS addresses** on
**Settings**, under **Polling**, or `librenms_pin_ips` in `settings.toml`.
It needs only LibreNMS and DNS; phpIPAM is optional. Every change takes
effect with the next poll.

| Mode | What each poll does |
|---|---|
| `once` (the default) | Each LibreNMS device without an override gets one, set to its DNS address. patchbay never changes a pin by itself after that. A device you add to LibreNMS later gets its pin on the next poll. |
| `follow` | Also, each pin that patchbay set follows its DNS address when that changes. For management addresses that DHCP assigns. |
| `off` | patchbay never writes to LibreNMS, from a poll, **Ops**, or `pin-ips`. |

patchbay writes with the LibreNMS API token it already polls with. An
admin account's token can edit devices, and so can the token of the stack
file's service account,
`patchbay`. If you gave patchbay a token from a user that may only
read, such as one with the **Global Read** role, LibreNMS refuses the first
write. **Drift** then
has one entry for the refusal, and **Alerts** one `librenms-pin` item, until
you give the token edit rights and press **Sync all**, or set the mode to
`off`.

### How patchbay picks the address

- DNS is the only source. A device whose name DNS doesn't answer gets no
  write, and a pin it already has stays.
- When DNS gives several addresses, patchbay keeps LibreNMS's current one if
  it is among them, and otherwise picks the lowest, IPv4 before IPv6.
- IPAM never changes or blocks a pin. With phpIPAM set up, **Ops** shows its
  address beside DNS's, and **Drift** lists a device where they disagree.
- An answer that can't be a device's address, such as `0.0.0.0` from a
  resolver that blocks the name, or a loopback, link-local, or multicast
  address, doesn't count: a device with no other answer has no DNS answer.
- The DNS lookups stop after 3 seconds in all, so a DNS server that doesn't
  answer can't hold up the poll: a name it doesn't answer in time has no
  answer.

### Whose override it is

patchbay records each override it writes. An override it didn't write is
yours: no poll and no **Sync all** changes it, in any mode. An existing
override that equals the device's DNS address is adopted as patchbay's, so
in `follow` mode it then follows DNS. If you change an override that
patchbay wrote, it's yours from then on.

To keep patchbay away from a device altogether, turn on its **Don't pin**
switch on **Ops**: patchbay then never writes to that device, in any mode or
sync.

### The LibreNMS pins panel on Ops

The **LibreNMS pins** tab on **Ops** (`/ops?tab=pins`), with a badge that
counts the pins to fix, lists each LibreNMS device that the last poll saw, with its DNS
address, its IPAM address (with phpIPAM set up), its current override, who
set the override (patchbay or operator), and its status:

| Status | Meaning |
|---|---|
| `pinned` | The override matches DNS. |
| `pinned this poll` | The last poll set the override. |
| `differs from DNS` | The override doesn't match DNS, and nothing changes it by itself: it's yours, or patchbay's in `once` mode. |
| `no DNS answer` | DNS didn't answer for the name. Nothing was written. |
| `don't pin` | Its **Don't pin** switch is on. |
| `write refused` | LibreNMS refused the write, or writes are paused after a refusal. |
| `write failed` | LibreNMS answered the write with another error, or didn't answer. |
| `monitored by address` | LibreNMS has the device by address, or you added it on **Settings** by address and DNS has never had an answer for its name. It needs no pin. A name that DNS answered before and doesn't now is `no DNS answer`. |

The panel also shows the mode and when the pin step last ran.

- **Sync all** shows the pending changes, then, once you confirm, sets each
  unpinned device and each pin patchbay set that differs from DNS to its DNS
  address. It skips overrides patchbay didn't set and devices marked
  **Don't pin**.
- A device's own **Sync** shows its change, then, once you confirm, sets
  that device's DNS address, even replacing an override patchbay didn't set.
  The pin is patchbay's from then on.

Each Sync reads LibreNMS and DNS again, and writes only the changes you
confirmed that still hold. While a poll runs, a Sync says so and writes
nothing: try again after the poll.

### When LibreNMS refuses the writes

When LibreNMS refuses a write (HTTP 401 or 403), usually because the token
may not edit devices, patchbay stops writing, records it, and sends no
automatic write for a day. Then it tries once a day until LibreNMS takes a
write. **Ops** and **Drift** each show one entry about it, with the HTTP
status, when it happened, when a poll next tries, and the devices waiting,
instead of a failure in each poll or one for each device; the devices on
**Ops** still say `write refused`. A **Sync** from **Ops** tries at once.
Give the token's user the right to edit devices, then press **Sync all**, or
set the mode to `off`. The entry, and its `librenms-pin` alert, clear when a
write succeeds, when no device waits for a pin, or with the mode `off`.

### What it never does

- It never changes a network device. It sets one LibreNMS device setting,
  the way the **/ops** rediscovery request asks LibreNMS to act.
- It never writes a device without a DNS answer, an override it didn't set
  (except through that device's own **Sync**), or a device marked **Don't
  pin**.
- It never pins from old data: a poll without a new device list from
  LibreNMS, such as a poll of another source alone, skips it.
- It never removes an override. Turning the mode to `off` leaves every
  override in place. To remove one, clear the device's IP override in
  LibreNMS; in `once` or `follow` mode, mark the device **Don't pin** first,
  or the next poll pins it again.

### Pins to fix

**Drift** lists only what needs a look: a pin that differs from DNS and
that nothing changes by itself, a device DNS has no answer for, a write
that failed, and a device whose DNS and IPAM addresses disagree, one entry
each, and LibreNMS refusing patchbay's writes as one entry for every device
waiting. A device marked **Don't pin** is left out, except for a DNS and
IPAM disagreement. The same poll raises one `librenms-pin` item on
**Alerts**, and the MCP `drift` tool returns the list as `unpinned` and the
refusal as `pin_refusal`, with `pin_mode` and `pinning`.

### How patchbay reaches its own sources

patchbay remembers the address that each source's hostname resolves to.
When DNS doesn't answer for that hostname, patchbay connects to the address
it last resolved. It keeps the hostname for TLS, so the certificate is still
checked against the name, and for the `Host` header. patchbay keeps these
addresses in its database, so a restart during an outage still has them.

- If patchbay never resolved the name, it uses the one address IPAM records
  under exactly that name, never a short name's or another domain's, and
  only for a source it reaches over HTTPS with the certificate checked, on
  the source's own port. Over plain HTTP, or with the check off, whoever
  can edit IPAM could send the source's credentials to a host of their own,
  so such a source falls back only to an address patchbay resolved itself.
- Only the sources' own connections fall back. Anything else patchbay sends
  to the same host, such as an alert webhook, single sign-on, or **Test
  connection** on **Settings**, uses DNS alone, so it fails while DNS does.
- When DNS answers, patchbay always uses that answer.
- A source given by address, and a source given by a name without a dot,
  such as a Compose service name (`http://librenms:8000`), work as before:
  Docker answers service names itself, whatever your DNS server does. Give a
  source on another host by its full name, such as `librenms.example.net`.
- **Ops** shows which source the last poll reached through a remembered
  address, and the poll's report says so too.

### Oxidized

Oxidized resolves each device's name itself, for each backup, so its backups
fail until DNS answers again. patchbay keeps the VLANs from the last
backup, and **Ops** shows Oxidized's errors as usual. If backups during an
outage matter to you, have Oxidized connect by address: give it each
device's address in its source, or pin the device names on Oxidized's host,
for example with `extra_hosts:` on its service. The device list that patchbay
writes for the managed engine has each device's address, so those backups
don't depend on DNS
([Config backup logins](configuration.md#config-backup-logins)).

### Pin from the command line

`patchbay pin-ips` prints, for each LibreNMS device, its override, who set
it, its DNS and IPAM addresses, its status, and what `--apply` would set,
without changing anything. With `--apply`, it writes what **Sync all**
would, with the same address choice and ownership rules and the same token,
and records what it wrote. It writes nothing while the mode is `off`, or
while a poll runs.
`--device` limits either to one device; it takes a full hostname, or a short
name that only one device has. It reads LibreNMS live. Run it in the poller
container:

```sh
docker compose exec poller patchbay pin-ips                   # the plan; changes nothing
docker compose exec poller patchbay pin-ips --device sw1      # one device
docker compose exec poller patchbay pin-ips --apply           # write the plan
```

Don't add `extra_hosts:` entries for your devices to the patchbay services. They
answer patchbay's DNS lookups in place of your DNS server, so pins would follow
them.

## Container user and upgrading

The image runs as an unprivileged user, uid/gid `10001`, and never changes
file ownership. A fresh named volume works as is. A folder on the host
(`PATCHBAY_DATA=./data`) must be writable by the container's uid:
`sudo chown -R 10001:10001 data && sudo chmod 700 data` does that. Without
it the container refuses to start and prints the fix.

An env file, `data/.env`, can hold credentials, so keep it mode 600 and owned
by 10001 (`sudo chmod 600 data/.env`), and edit it with `sudoedit data/.env`. patchbay only reads that file: the settings
you save on **Settings** go to the database, so the file never needs to be writable
by the container.

**File modes.** patchbay creates everything it writes readable by its own user
alone: the key file and the database are mode 600, as is the `-journal` file
that SQLite writes beside the database, and the snapshot directory and its year
folders are 700, with the snapshots 600. The database holds the session secret,
the key that redacts config history, and, encrypted, the credentials of your
data sources and alert webhook URLs. The key file decrypts them. A snapshot
describes your network. The copies delivered to the share (`/share`, or
`PATCHBAY_SNAPSHOT_DELIVER_DIR`) are 644, in folders patchbay creates at 755,
because a sync client often runs as another user, so point a host-side job that
reads snapshots at that directory. A `./data` from an earlier release keeps the
modes its files already have, so on each start patchbay sets 600 on the
database, the key file, the backups, and the snapshots, and 700 on `data` and
the folders patchbay keeps in it. It changes only what its own user owns, never
an owner, never the delivery folder, and in a snapshot folder only its own
`patchbay-*` files and year folders. If it can't change a mode, it logs one line
and starts anyway.

Keep the delivery directory outside `data`, on its own mount as in
[Verify snapshot delivery](#verify-snapshot-delivery): with `data` at 700, a sync
client that runs as another user can't reach a directory inside it.

**Alternative: run as your own user.** The `user:` settings here work only with
`compose.app.yaml`: with the engines of `compose.yaml`, only uid 10001 can read
the engines' link files. To keep a `./data` folder owned by you, set `user:` on
both patchbay services (`patchbay` and `poller`) to your uid and gid, and give
that user the folder's files:

```yaml
    user: "1000:1000"      # the output of: id -u; id -g
```

With `compose.app.yaml`, `user: "0:0"` runs patchbay as root and drops the
hardening: a code-execution bug in the web UI then runs as root in the
container, and `docker compose exec` creates root-owned files. The stack files
drop every Linux capability (`cap_drop: [ALL]`), so root in the container can
write only files that root owns.

**Rootless Docker and Podman.** Named volumes work as they are: don't set `user:`. With `user: "0:0"`, patchbay can't write its named volumes or read the engines' link files, so it doesn't start, or it doesn't poll the engines.

A folder on the host must belong to the container's uid 10001, which is a subordinate uid on the host, so `sudo chown -R 10001:10001 data` gives it to the wrong user. With the stack stopped, run this instead:

```sh
chmod 700 data
# Docker
docker run --rm --user 0:0 --entrypoint chown -v "$PWD/data:/data" ghcr.io/dsmorgan/patchbay -R 10001:10001 /data
# Podman
podman unshare chown -R 10001:10001 data
```

You then can't open the folder as your own user. Copy files out with `docker compose cp` or `podman cp`. If you set `user: "0:0"` before, remove it and run the same command.

**Synology and other hosts with ACLs.** On a Synology share, `ls -ld`
shows a `+` after the mode: an ACL decides access, and it grants only DSM
users, so uid 10001 can't write even after the `chown`. The startup error
says so when the owner already matches. Remove the ACL, then set plain
modes (run from the folder that holds your data directory, stack stopped):

```sh
sudo find data -exec synoacltool -del {} \;    # other hosts: sudo setfacl -bR data
sudo chown -R 10001:10001 data
sudo find data -type d -exec chmod 700 {} \;
sudo find data -type f -exec chmod 600 {} \;
```

Files the container creates afterward inherit no ACL. A host-side job that
reads the snapshots, such as an off-host push, must then run as root or as
uid 10001.

**Other mounts.** Anything else you mount into the patchbay services must be
writable by the same uid: a custom `PATCHBAY_SNAPSHOT_DIR`, and the off-host
snapshot share of [Verify snapshot delivery](#verify-snapshot-delivery). If delivery fails
with `Permission denied` after an upgrade, `chown` the share to that uid or
loosen its mode. The startup check covers `/data` and the snapshot
directory only. It finds a custom `PATCHBAY_SNAPSHOT_DIR` only when the
container's environment sets it, such as through `environment:` in compose.
A value set only in `data/.env` isn't checked at startup, so make sure the
container's uid can write that directory.

### After a kill or a power loss

If patchbay is killed or loses power in the middle of a write, SQLite leaves
`data/patchbay.db-journal` beside the database. You don't need to do anything:
the next patchbay process that reads the database lets SQLite undo the
unfinished write, logs `undid a write to ... that was cut off`, and goes on
with what was last saved. **Never delete or rename the `-journal` file**, and
if you copy the database file by hand, copy that file with it: without it, the
database can be damaged.

To undo the write, patchbay must be able to write the database, the `-journal`
file, and their folder. If it can't, it logs `[fail]` with the reason and exits
with status 1. Fix the owner or the permissions as this section describes, or
the read-only mount or the full disk, and start it again.

## Back up and restore

`./data/patchbay.db` holds state that nothing can regenerate: your settings,
such as data sources, aliases, and cables, notification webhook URLs, silences,
alert rules, the key that redacts config history, and the config history of your
firewall and plugins. With `compose.yaml`, the switches' config history is in
the `configs` volume instead. With `compose.app.yaml`, it's in your own
Oxidized. The next poll rebuilds the device model, but not these. Back the file
up with `patchbay backup`, not with `cp`: while the poller writes, a plain copy
can capture a half-finished transaction, but `backup` uses SQLite's backup API
and always produces a consistent database.

**The backup file contains secrets,** such as the key that signs sessions. The
credentials of your data sources and the webhook URLs in it are encrypted, and the key
for them is in another file, which you [back up separately](#back-up-the-key-file). Treat
the backup like `data/.env`. `patchbay
backup` creates it with mode 600 and refuses to write inside
the share (`/share`) or `PATCHBAY_SNAPSHOT_DELIVER_DIR`, because the off-host share is meant to be
read by a sync client. Encrypt a backup before it leaves your control. If someone else
gets a copy of a backup, change the password or select **Sign out everywhere** on
**Settings**.

### Back up

With sign-in on, select **Back up now** on **Ops**, under **Backups**, and then
**Download a backup**. **Ops** says when the newest backup was made, and whether
it has your latest changes. [Back up now](configuration.md#back-up-now) has the
details.

To back up from the command line, or with sign-in off, run the command inside the container. It runs as uid 10001, the owner of
`/data`, and the stack keeps running:

```sh
docker compose exec patchbay patchbay backup /data/backups/patchbay-$(date +%F).db
```

The command creates `/data/backups` (mode 700) if needed, prints the path and
size, and exits non-zero on failure. Pass a directory instead of a file to get
a timestamped name, and `--force` to overwrite an existing file.

With the stack file's `data` volume, copy the file out of the container. The
copy keeps mode 600 and belongs to you, so you need no `sudo`:

```sh
docker compose cp patchbay:/data/backups/patchbay-2026-01-01.db /safe/place/
```

With a folder on the host (`PATCHBAY_DATA=./data`), the file appears at `data/backups/` owned by 10001 with mode 600,
so copy it with `sudo`. The `cp` keeps mode 600, which keeps the copy private,
and the `chown` makes it yours to read:

```sh
sudo cp data/backups/patchbay-2026-01-01.db /safe/place/
sudo chown "$USER" /safe/place/patchbay-2026-01-01.db
```

To keep a readable copy of the settings alone, use
[`patchbay settings export`](configuration.md#import-and-export-from-the-command-line).

A backup of `patchbay.db` doesn't cover everything. Also back up
[the key file](#back-up-the-key-file), `data/.env` (sign-in, and your data sources while
sign-in is off), and the config backup engine's repository (`repo/` in the
`configs` volume: device config history), per [Where the state
lives](#where-the-state-lives). On the stack file's volumes, [Move files into
and out of a volume](#move-files-into-and-out-of-a-volume) copies the env file
and the repository. Run the commands in this section from the directory that
holds `compose.yaml`.

### Scheduled backups

patchbay backs up its database every day, so you need no cron job. The poller
writes `scheduled-<UTC time>.db` into `data/backups/` at 03:00 in the container's
`TZ`, keeps the newest seven, and never removes a backup that an upgrade took,
one that **Back up now** made, or one that you wrote with `patchbay backup`. It is on
unless you turn it off. **Settings**, under **Backups**, sets the time and the
number to keep, shows when the last backup ran and how big it was, and, when you
sign in, links to **Download a backup**. A failed backup, or one skipped because the disk is almost full, shows on
**Settings** and **Ops**, and the next try comes an hour later.
[Scheduled backups](configuration.md#scheduled-backups) has the details.

A scheduled backup is a file in the `data` volume, beside the database, so
losing that volume loses both. Keep a copy on another machine: use **Download a
backup** on **Settings**, or copy the file out as above (from `data/backups/`
with a folder on the host, `PATCHBAY_DATA`). Copy the key file separately. If a
cron line of yours runs `patchbay backup /data/backups/`, delete it: patchbay
never prunes those files.

### Back up the key file

`data/patchbay.key` decrypts the credentials and webhook URLs in the database.
`patchbay backup` doesn't copy it. Copy it once, after the first start. With
the stack file's `data` volume:

```sh
docker compose cp patchbay:/data/patchbay.key /another/safe/place/
```

With a folder on the host:

```sh
sudo install -m 600 -o "$USER" data/patchbay.key /another/safe/place/
```

Keep the copy away from the database backups, for example in a password manager: someone
who has both can read every credential. A job that copies the whole `data` folder copies
both, so leave the key file out of it. patchbay never changes the file. If you lose it and
patchbay creates a new one, copy the new one.

Without the key file, a backup still restores everything else, and you enter the
credentials and webhook URLs again.

Backups, disk snapshots, and copies of `data` from before 0.30.0 hold the webhook URLs as
plain text. Delete them when you no longer need them, or replace the URLs.

### Restore

`patchbay restore` replaces the database with a backup. It's the way back after
an upgrade: an older release doesn't run on a database that a newer one has
migrated ([Supported moves](#supported-moves)), and you lose what changed since
the backup. To go back:

1. In the `.env` file beside `compose.yaml`, set `PATCHBAY_VERSION` to the
   release that you go back to, and run `docker compose up -d`. It refuses the
   newer database, and changes nothing.
1. Read the commands in `docker compose logs patchbay`, and run them. They name
   the newest backup that this release can open:

   ```sh
   docker compose stop patchbay poller
   docker compose run --rm patchbay patchbay restore /data/backups/pre-upgrade-<from>-to-<to>-<time>.db
   docker compose up -d
   ```

If the log names no backup, as in 0.50.0 and earlier, list them with
`docker compose run --rm patchbay ls /data/backups`. Take the newest
`pre-upgrade-<from>-to-...` file whose `<from>` is the release that you go back
to, set `PATCHBAY_VERSION` to that `<from>`, and run the same three commands.

The engines stay on the newer release, and their data doesn't go back.

`patchbay restore --pre-upgrade` restores the newest backup that an upgrade
took, in `data/backups/` ([the automatic backup](#the-automatic-backup)). After
patch upgrades, that's the state from before the last patch, which an earlier
minor still refuses, so name the file then. To restore a
backup of your own, give its path as the container sees it, for example a
file in a `./data` folder. On the stack file's volume, [put the file
in](#move-files-into-and-out-of-a-volume) first:

```sh
docker compose run --rm patchbay patchbay restore /data/patchbay-2026-01-01.db
```

Use one of `FILE` and `--pre-upgrade`. The command prints the file it restored,
and for a pre-upgrade backup the release that took it and the one that upgraded
the database. Before it replaces anything, it checks that the file is a patchbay
database: it opens it read-only, runs SQLite's integrity check, and looks for
the tables. It refuses, and changes nothing, while the web service, the poller,
or a `patchbay poll` has the database open, including a container that shares
the `data` folder, and it says to run `docker compose stop patchbay poller`
(`patchbay-poller` with an earlier compose file). Stop `patchbay mcp` too before
you restore: the command can't detect it. The restored database has mode 600,
the leftover `-wal`, `-shm`, and `-journal` files and `patchbay.db.migrating`
are gone, and the key file stays as it is. The command runs on a database that
the running release refuses to start on ([When patchbay
refuses](#when-patchbay-refuses)).

What the backup says about the engines, such as why the monitoring engine
refused a device, is from before the restore, so the command clears it.
**Settings** shows those devices as not checked until the next poll. A restore on
the setup page does the same.

The restore keeps the sign-in state of the database that it replaces: the
stored password (so a restore never brings back a password that you have since
changed), the setup mode and its code, if the install is still in setup mode,
and the stored MCP token. The command says which it kept. Those rows hold the
only way in to the install, so the restore copies them in the same step as
the backup's pages, with no moment where the restored database holds the
backup's password. `PATCHBAY_PASSWORD_HASH`, `PATCHBAY_MCP_TOKEN`, and the rest
of the env file still win over both, as always. When there is no live
database, the backup's sign-in state stays. When the live database has no
password and is not in setup mode, the backup's password and setup state stay,
and the MCP token is still the live one: none if it has none. The command says
which. When the live database
can't be read, its sign-in state may be newer than the backup's, so the
command changes nothing and asks for `--with-backup-signin`. The restore
writes a copy of the backup, with the live sign-in state in it, to
`patchbay.db.restore-staging` beside the database and removes it when done
(after a kill, the next start of a service removes it), so the data directory
needs free space for one more copy of the backup. To take
the backup's password, setup state, and MCP token instead, for a backup that
you restore on a new host or over a database that can't be read, add
`--with-backup-signin`:

```sh
docker compose run --rm patchbay patchbay restore --with-backup-signin /data/patchbay-2026-01-01.db
```

The MCP token counts as sign-in state because it is the same kind of secret
in the same place, and restoring a token that you have since revoked would
open `/mcp` again.

`--pre-upgrade` picks the newest backup that the release your database
records took, so it goes back over the upgrade to that release. If you run
it a second time before anything writes to the database, it changes nothing,
and prints the command that goes back one more upgrade. A backup that patchbay
took because the release record was damaged (`unrecorded` in its name) may be
from after the upgrade. So the command prefers the backup that the upgrade to
the same release took, and prints how to restore the newer one that it passed
over. If there is only the `unrecorded` one, the command restores it, says so,
and prints the command for the backup before it, if there is one.

If `data/patchbay.key` isn't the file that patchbay used when you made the backup, as on a
new host, restore your copy of it before you start the services. With a folder
on the host:

```sh
sudo install -m 600 -o 10001 -g 10001 /another/safe/place/patchbay.key data/patchbay.key
```

With the stack file's `data` volume:

```sh
docker compose run --rm --no-deps -T --entrypoint sh patchbay \
  -c 'umask 077; cat > /data/patchbay.key' < /another/safe/place/patchbay.key
```

After the start, **Settings** lists any credential or webhook URL that patchbay can't
read. See [The key file](configuration.md#the-key-file).

The command refuses a backup that a release before 0.49.0 made, because no
start of this release could use it, and leaves the database as it was. To
restore one, see [A database from before 0.49.0](#a-database-from-before-0490).

Open `/ops`. The next poll refreshes the device model, so the restored
database is only as old as its backup for the state that polling can't
rebuild.

### Restore on a new host from the setup page

A new install from the stack file starts in setup mode, and its setup page
offers **Restore from a backup**: enter the setup code from the log and select
**Continue**, and then choose the backup and the key file. patchbay doesn't need the services
stopped for this. A backup that `patchbay backup` or a scheduled backup wrote
works, from this release or an earlier one back to 0.49.0, up to 4 GiB.

Before it replaces anything, patchbay checks both files:

- The backup is a SQLite database that passes its integrity check, has
  patchbay's tables, and comes from a release that this one can open, as in
  [Supported moves](#supported-moves).
- The key file is a patchbay key file and opens the credentials that the
  backup holds. A backup with no saved credentials needs no key file.

A wrong setup code has the same brake as sign-in. patchbay checks the code
before you choose the files, and again as the first part of the upload, for
example because a restart made a new code in the meantime. It keeps no byte of
the backup and says nothing about the install until the code is right. After a
wrong one, or for an upload that is too large, it sends the page that says so,
throws away at most the next 64 MiB for at most 10 seconds, so that the page
arrives, and ends the connection. If more than that is left to send, such as a
backup over 4 GiB, the connection ends early, and some browsers may show a
connection error instead of the page. If so, open `/setup` again. It waits at
most 30 seconds for the code, and an upload that sends nothing for a minute
stops. The upload goes to a private file (mode 600) in the data directory, never
to `/tmp`, and patchbay removes it when it is done, whatever the outcome. The
key file isn't written anywhere but the install's key file (`data/patchbay.key`,
or `PATCHBAY_KEY_FILE`), mode 600. patchbay never logs either one.

While it replaces the database, patchbay holds the poll lease, so no poll
runs, and the migration lock. It migrates the backup to this release first,
then copies it into the database as `patchbay restore` does.

After the restore, the install has the backup's data, settings, password,
and MCP token, as `patchbay restore --with-backup-signin` takes them. A backup
that holds no password (its install kept the password in the env file, or ran
with sign-in off) leaves the install in setup mode, and the page asks for a
password with the same code. patchbay then brings the engines that the stack
runs up to date: it writes the config backup engine's device list at once,
and the next poll adds each device on **Settings** to the monitoring engine.
**Ops** shows that poll, and its **Poll** button starts one now. An engine
that you run yourself is left as it is.

The page also names each source that the old install polled and this one
doesn't, and says where the old install had it: in its env file or its
services' environment, which you add on **Settings**, or as an engine of its
own stack, which this install's stack doesn't have. What the old host's
services and `patchbay poll` commands noted about [their
environments](configuration.md#who-can-edit-data-sources) isn't kept: this
host's own count.

The roles that you [chose for devices](configuration.md#device-roles) are in the
backup. A device type that you set in LibreNMS isn't: the new engine works out its own.

A backup doesn't hold the engines' own history: the monitoring engine's
graphs, port history, event log, and alert history, and the config history in
the config backup engine's repository (`repo/` in the `configs` volume).
Restore those from backups of the engines' volumes, if you
kept them.

When patchbay serves plain HTTP (TLS off, and no proxy in front that serves
HTTPS), the page warns that the upload sends the key file across the network as
plain text. On a network that you don't trust, restore from the host instead:
put the backup and the key file into the data directory (on a volume, [with
the one-off
container](#move-files-into-and-out-of-a-volume)), stop the services, and run
`patchbay restore --with-backup-signin`, as in [Restore](#restore).
Do the same for a backup larger than 4 GiB.

## Upgrade

1. Optional: keep your own copy of `data/.env` and the key file
   ([Back up the key file](#back-up-the-key-file)). patchbay backs up the
   database itself before it migrates it, as [described below](#the-automatic-backup),
   so you no longer back it up first. A backup of your own, as in
   [Back up](#back-up), is still worth having if you want one off the host.
1. Read the **Upgrade notes** in the [CHANGELOG](../CHANGELOG.md) for every
   release between your version and the new one. Some releases change the
   container user or migrate stored data on first start. From the release
   that adds them, **Ops** also lists the notes of each release an upgrade
   crossed, in a **To review** panel, until you dismiss them. If your version
   is older than 0.49.0, upgrade to 0.49.x first: see
   [A database from before 0.49.0](#a-database-from-before-0490).
1. Pull the new images and recreate the containers, where `compose.yaml` is:

   ```sh
   docker compose pull && docker compose up -d
   ```

   If you added a [plugin](#install-a-plugin), build your image too, between
   the two commands: `docker compose build --pull`.

   If you pin the image tags, set `PATCHBAY_VERSION` and `PATCHBAY_ENGINES`
   in the `.env` beside `compose.yaml` to the new version first; without
   that, the pull fetches the version you already run. **Ops** shows these
   steps, and the Podman ones, in collapsed blocks, with your install's open.

   The pull doesn't update MariaDB or Redis: `compose.yaml` pins them by
   digest. To get their updates, download `compose.yaml` again after the
   upgrade, as in [Refresh the stack file](#refresh-the-stack-file), even if
   **Ops** doesn't ask. **Ops** asks only when the stack revision changes.

1. Open `/ops`: the header shows the running version, and every source
   should report `[ok]` after the first poll. After the first full poll on
   the new release, the **To review** panel also holds a report of what the
   upgrade changed: each source's last result before and after, and the links,
   port VLANs, and alerts that were added, removed, or changed (ten rows of
   each, then a count). patchbay takes the "before" from the backup that the
   upgrade wrote; if it has been pruned or deleted, the report says so.
   Dismiss it when you have read it. A new install, or a restart without an
   upgrade, shows no report.

### The automatic backup

When a start would migrate the database forward, patchbay first writes a
backup with the method of `patchbay backup` (SQLite's backup API, mode 600),
before it changes anything. That is the first start of a release on a database
that an earlier release migrated, by the web service, the poller, or a command that migrates the
database (`poll`, `show`, `snapshot`, `pin-ips`, `settings import`). A new
database, a restart of the same release, a step back to an earlier patch
release, and `settings import --dry-run` take no backup.

The backup lands in `data/backups/` (`/data/backups` in the container), named
for the releases it spans and the UTC time:

```
pre-upgrade-<from>-to-<to>-20261212T214146Z.db
```

A name with `unrecorded` for `<from>` is from a database whose release record was
damaged ([Supported moves](#supported-moves)).

If the clock is behind the newest backup's time, the name takes the second after it, so the
names sort in the order the backups were taken. patchbay keeps the last three
of these after a migration succeeds, and removes older ones. It also keeps the
newest one from before a minor upgrade, such as 1.3.2 to 1.4.0, however many patch
releases you install after it. To go back that far, [restore it by its
name](#restore). It counts the
`unrecorded` ones apart and keeps the last two, so they never push out the
backup of an upgrade. It never removes
a file that `patchbay backup` or the daily schedule wrote: only names that
start with `pre-upgrade-` and match this pattern.

If patchbay can't write the backup, it doesn't migrate: the service logs
`[fail]` with the reason and exits with status 1. If the migration fails,
patchbay copies the backup back into the database, logs the reason, and exits
with status 1, so the database is as it was before the start. The copy goes
through SQLite, so a service of the earlier release that `docker compose up -d`
hasn't stopped yet can't damage it, but what that service wrote while the
migration ran is lost. A restart then tries the migration again, and reuses
the same backup while nothing has written to the database since. When
something does keep writing, each attempt takes a new backup, and patchbay
keeps the last three of that upgrade, or the last two `unrecorded` ones.

A migration can also be cut off: `docker compose stop` that outlasts its
grace period, the out-of-memory killer, or a power loss. Before it migrates,
patchbay writes `data/patchbay.db.migrating`, which names the backup, and it
removes the file once the migration is done. A start that finds the file puts
that backup back first, logs `[info]` that an earlier start was cut off, and
then goes on: a start of the new release migrates again, with the same backup.
What anything wrote to the half-migrated database in between is lost. To put a
backup of your own back at that point, use `patchbay restore`, which removes the
file, and don't copy one over the database. If the database records the new
release, the migration finished and only the removal of the file was cut off:
patchbay removes it, and restores nothing.

If the named backup is gone, patchbay doesn't start either: it logs `[fail]`
and leaves the database alone, for you to restore a backup of your own or to
remove the `.migrating` file and start on the database as it is.

The web service and the poller share a lock (`data/.migrate.lock`): when they
start together, one takes the backup and migrates, and the other waits, then
sees nothing to migrate and goes on. A large database on slow storage can take
longer than any fixed time, so the one that holds the lock touches it every two
seconds, and the one that waits logs `[wait]` every 30 seconds and keeps
waiting while it sees that. It exits with status 1 and changes nothing, and
Compose restarts it, if the lock goes two minutes without a touch (the holder
is hung or stopped; a holder that dies drops the lock, so that wait ends at
once) or stays held for an hour. The lock
needs a file system that supports `flock`, as a local disk does; on one that
doesn't, a start that needs the lock (an upgrade, a new database, or a
cut-off migration) logs `[fail]` and exits with status 1.

Settings that the first start seeds, and stored webhook URLs it encrypts, come
after the migration and aren't restored.

The backup contains secrets, like any other: treat `data/backups/` like `data/.env`.

### Supported moves

The database records the release that last migrated it, and patchbay checks
that record before it changes anything: in the web service, in the poller, in
every command that can migrate the database, and in a backup that you restore.

| Move | Supported |
|---|---|
| 0.49.0 or later to this one, before 1.0 | yes, and you can skip releases |
| 0.49.0 or later, before 1.0, to 1.x | yes, and you can skip releases |
| A release before 0.49.0 to this one | no: [run 0.49.x first](#a-database-from-before-0490) |
| An earlier release to a later one: a patch, or any later minor, from 1.0 | yes |
| Back to an earlier patch release of the same minor, from 1.0 | yes |
| Back to an earlier minor, or across a major | no: restore your backup |
| Back to an earlier release, before 1.0 | no: restore your backup |
| From 1.x on, to the next major | yes, from the last minor of the current major only |

A database from before 0.35.0 has no record, so patchbay refuses it as one
from before 0.49.0. A new, empty database has none either, and starts. If the
record is there but damaged, patchbay treats the database as one of the running
release. It takes [the automatic backup](#the-automatic-backup) first, in case
the database is older, then writes the record again, and says so in the log and
in the **To review** panel on **Ops**. If it can't write that backup, it logs
`[warn]` and starts anyway. A backup that you upload on the setup page gets no
such copy, because you have the file.

Whatever the record says, patchbay refuses a database that is damaged so that it
lacks columns, and a backup of one. [Restore](#restore) a backup from before the
damage.

### When patchbay refuses

A refused move changes nothing in the database. Both services log one line
and exit with status 1, for example:

```
[fail] web: the database was last migrated by patchbay NEWER, and this release (OLDER) can't go back to it. Install patchbay NEWER or a later release, or restore a backup of the database made before that upgrade. Nothing was changed. To go back instead, and lose what changed since the newest backup that this release can open: `docker compose stop patchbay poller`, `docker compose run --rm patchbay patchbay restore /data/backups/pre-upgrade-OLDER-to-NEWER-20261212T214146Z.db`, then `docker compose up -d`.
```

Install the release that the message names, or a later one (set the image tag
to it). Or go back: run the commands that the line gives, which are for how your
install runs, and lose what changed since that backup. The line names the newest
backup in `data/backups/` that the running release can open, so one restore is
enough. If there's none, it says so: install the later release, or
[restore](#restore) a backup of your own. If Compose restarts the service, the
line repeats; `docker compose logs patchbay poller` shows the line.

### A database from before 0.49.0

This release upgrades only a database that 0.49.0 or later has run on (#441).
It refuses an older one before it changes anything, and the log line says what
to do. Nothing is lost: run 0.49.x once, then come back.

1. In the `.env` file beside `compose.yaml`, set `PATCHBAY_VERSION=0.49`. If the
   file already has the key, note its value. Leave `PATCHBAY_ENGINES` as it is.
   Then start that release:

   ```sh
   docker compose up -d
   ```

1. Open `/ops`, and wait until it shows a finished poll.

1. Put the `.env` file back as it was, and run `docker compose up -d` again.

With a compose file of your own, set the image tag of both patchbay services to
`0.49` instead. With the Podman units, set `Image=` in the `patchbay`,
`patchbay-poller`, and `patchbay-init` units, as in step 3 of
[Go back](podman.md#go-back).

A backup from before 0.49.0, including a pre-upgrade backup, goes the same way:
`patchbay restore` refuses it and prints the steps. In short, set the version to
`0.49`, stop the two services, run the same `patchbay restore` command, start
them, wait for a poll, and put the version back.

The setup page refuses such a backup too. If the install that made it still
runs, upgrade that install to 0.49.x, let it poll once, and use a new backup of
it. If not, make a new install with `PATCHBAY_VERSION=0.49` and an empty data
directory, restore the backup on its setup page, let it poll once, and then
upgrade it.

`patchbay backup` and `patchbay settings export` still read an older database,
because they change nothing in it. The MCP tools answer with the refusal.

### Image tags

Each release publishes `X.Y.Z` and `X.Y`; from 1.0.0 it also publishes the
major tag, such as `1`. A prerelease publishes only `X.Y.Z`.

The tag `latest` is the most recent non-prerelease build, and it can cross a
major: pulling it can take you from 1.x to 2.0, which supports upgrades from
the last 1.x minor only. Before 1.0.0, the stack files use `latest`, and
the 1.0.0 release switches them to `1`, so a pull stays within the major. If
you run `latest` in a compose file of your own, change the tag to `1` when
1.0.0 is out.

### Engine images

The project publishes two more images with every release, under the same
tags as patchbay (`X.Y.Z`, `X.Y`, `latest`, and from 1.0.0 the major tag):

| Image | Engine today | Upstream image it adds its scripts to |
|---|---|---|
| `ghcr.io/dsmorgan/patchbay-monitor` | LibreNMS 26.12.0 | `librenms/librenms` |
| `ghcr.io/dsmorgan/patchbay-config-backup` | Oxidized 1.0.0 | `oxidized/oxidized` |

Each is the upstream image at a pinned version and digest, plus its startup
scripts (`images/` in the repository); nothing else in the upstream image
changes, and the upstream license files stay in it. Both are published for
`linux/amd64` and `linux/arm64`: both upstream images list both platforms (checked
2026-12-12), so there is no gap. The names and tags are stable from 1.0.

The stack file also pins the engines' storage, MariaDB 10.11 and Redis 7, by
digest. A later release moves the pins, and you get them when you refresh the
stack file or the Podman units. The file and the units also name the
monitoring engine's own health check for its two containers, because Podman
ignores the image's.

The config backup image waits for a usable device list before it starts
Oxidized: `router.db` in Oxidized's config directory must exist, be readable,
and have at least one line that isn't blank or a comment. In a list that
patchbay wrote, that line must also name a model that Oxidized has. Until then the
container stays up, checks every 10 seconds, and about every minute logs one
line that names the file and what is wrong with it, instead of exiting and
restarting. The wait applies when Oxidized reads its devices from that file:
the `config` beside it is missing (a new install), or has a `default: csv`
line under `source:`, as in [Write Oxidized's files by
hand](#write-oxidizeds-files-by-hand). If your `config` selects
another source, such as `http` or `sql`, the image starts Oxidized at once.

While the engine waits, nothing listens at its address. With the managed engine,
**Ops** and **Settings > Sources** say what it waits for, such as a login that
has no saved password, with a link to **Settings > Logins**, and the poll logs
it as `[wait]` instead of a failure. **Configs**, the snapshot, and the MCP
`config_changes` tool say the same. While a login needs action, the top bar also
says that config backups are waiting. With no device yet, that's the normal
state of a new install. A saved password that patchbay can't read, as after a
restore without the key file, is a warning and a failed poll, not a wait.

A new device has no backup until the engine first runs it. For an hour after the
device list changes, **Ops** says that the first backup hasn't run yet, and
after that it warns. Any other problem with the engine, such as a name that doesn't
resolve or an error answer, still shows as a failure.

At each start, before it waits, the image makes the folder Oxidized's own,
writable by Oxidized's group (mode 2770), so that patchbay, which is in that
group, can write the device list there, whichever container made the volume
first. It also gives Oxidized's group read on `config` and `router.db` when
they lack it, as a hand-written file of mode 0700 does, so that patchbay can
tell whether they are its own. It changes only a regular file that
Oxidized's user owns in Oxidized's group, never through a link, adds group
read and nothing else, and logs one line for each file that it changes or
can't. Until then, patchbay's poll names the file and the fix: restart the
engine, or run `chmod g+r` on the file.

After the start, a watcher in the image (one more runit service) checks both
files every 5 seconds, while Oxidized reads that list: it has Oxidized reload
a changed list, restarts Oxidized for a changed config, and stops Oxidized
while the list has no usable device, then starts it again when the list has
one. So a change to either file needs no restart of the container, whoever
wrote it. Oxidized keeps each device's last run through a reload and would try a
device that failed only at its next hourly round. So the image takes a device
whose login, model, or address changed out of Oxidized's list for about 20
seconds and puts it back, and Oxidized tries that device at once (#682).
Oxidized also repeats a run that was in progress when it reloaded the list. The
config that patchbay writes sets `retries: 0`, so each try is one login.
The container has no `KILL` capability, so the watcher signals
Oxidized as Oxidized's own user.

The stack file runs both: `monitor` and `monitor-poller` from
`patchbay-monitor`, and `config-backup` from `patchbay-config-backup`.
`PATCHBAY_ENGINES` in `.env` sets their tag.

### What the engines share with patchbay

The monitoring engine's image sets the engine up at every start, in the
background, once the engine's API answers (`patchbay-setup` in the image,
`images/monitor/setup.sh` in the repository). Its log lines start with
`patchbay-setup:`. It writes only these, as
[ADR-0007](adr/0007-managed-engines.md) allows:

- **The discovery interval**, `service_discovery_frequency`, set to 3600
  seconds when the engine's database has no value for it, so a new neighbor
  shows within the hour. The engine's default is 21600, 6 hours. A value that
  you saved stays. When the engine's database can't be read, the setting stays
  as it is. `monitor-poller` waits up to 15 minutes for the setting before the
  dispatcher starts, since the dispatcher reads it only then.
- **A service account**, `patchbay`, with the **admin** role, so its token may
  pin devices to their DNS addresses from the first poll. Its description,
  `made by the patchbay stack`, marks it as the stack's. Its password is random,
  kept nowhere, and used for nothing: the account works through its token
  alone. LibreNMS's `user:add` takes the password only as an argument, so it
  shows in the container's process list for the second or so that the command
  runs. Right after, the script sets the account's password to NULL, which no
  sign-in accepts. While `user:add` runs, the script also turns
  `password.uncompromised` off, so LibreNMS doesn't send the random password to
  the public breach check (Have I Been Pwned), then puts the earlier value back,
  or removes the row when there was none, also when the command fails or a stop
  cuts the script off. Passwords that people set keep the check. On an install that moved from the public stack, the account goes
  beside your accounts. The script never changes or removes another account or
  another account's token. If any other account is named `patchbay`, local or
  from a directory, the script leaves it alone, makes no token, and logs the
  fallback below.
- **One API token** for that account. A start keeps the token while the
  engine accepts it, through restarts and upgrades. When the engine refuses
  it (HTTP 401), the script makes a new one, checks that the engine accepts
  it, writes it, and then revokes the account's other tokens, which nothing
  reads. When it can't check the token, it keeps the token and checks again
  at the next start.
- **The link file**, `/run/patchbay/link/monitor.json` in the `link` volume. (The config backup engine's file is described after the key table.)
- **What you ask for on Ops**: a new API token, a new database password,
  and the state of each rotation. See
  [Rotate the engine's credentials](#rotate-the-engines-credentials).

The link file is written whole to a temporary file and renamed into place, so
a reader never sees half of it. It's owned by uid and gid 10001, patchbay's
user, with mode 0400, in a folder owned by root and group 10001 with mode
0750: only patchbay's services and root in the engine's containers can read
it. patchbay mounts the volume read-only. Format 1 has these keys:

| Key | Value |
|---|---|
| `format` | `1` |
| `role` | `monitor` |
| `engine` | `librenms` |
| `address` | `http://monitor:8000`, the engine's address on the Compose network |
| `account` | `patchbay`, the service account |
| `token_id` | The token's id in the engine, for logs, history, and rotation. Not secret |
| `token` | The API token, `<token_id>\|<secret>`. Secret |
| `created` | When the engine made the token, in UTC, such as `2026-12-13T04:53:12Z` |

The file's name, its location, and its keys are part of the stack's layout
([ADR-0006](adr/0006-upgrades.md#the-layout)): a minor release only adds keys,
and a reader ignores keys that it doesn't know. A change that removes a key
or changes its meaning takes a new `format` number, in a major release.

patchbay reads the file for every poll and every page, so it needs no source
entry and no restart when the token changes. **Settings**, under **Data
sources**, lists the monitoring engine and the config backup engine as managed,
by role, with no credential to enter, and offers no way to add, edit, or delete
them. The config backup engine writes its own file, `config-backup.json`,
when it starts, into a volume of its own, `link-config-backup`, so that the
engine that connects to your devices never mounts `link`, which holds the monitoring
token. Format 1 has `format`, `role` (`config-backup`), `engine`
(`oxidized`), `address` (`http://config-backup:8888`), `version` (the Oxidized version that
the image was built with, which Ops > Status shows on the engine's card; an
older image has none), and `created`. It has
no token, because Oxidized has no authentication. The file has the same
owner and mode as `monitor.json`. It runs with `no-new-privileges` and only the
capabilities that Oxidized's start needs (`CHOWN`, `DAC_OVERRIDE`, `SETUID`, `SETGID`). The engine writes it before it waits for a
device list, because the address is valid either way. patchbay counts the config backup engine as
managed only when that file is valid, so **Settings** says "not polled" with
the reason until the engine has started. If the
file is missing, can't be read, isn't valid, or has a `format` that this
release doesn't read, patchbay doesn't poll that engine, and **Settings**, **Ops**,
and the poll's log say why, without the token. Each file's address must be the stack's own engine (`monitor` or `librenms` on
port 8000, `config-backup` or `oxidized` on port 8888); a file that names another server
is refused, so a link file can't send the token elsewhere. A source entry that you type
for LibreNMS or Oxidized takes the place of the managed engine, so an engine
is never polled twice; see [Managed engines](configuration.md#managed-engines).

The token appears in no log. To run the setup again without a restart, for
example after you fix what it logged, run
`docker compose exec monitor patchbay-setup setup`. If the script can't work
with an engine version, finish by hand with one command, and save the token
that it prints as the LibreNMS source on **Settings**, at
`http://monitor:8000` (**Settings** accepts it while the engine has no usable link
file, and once it does, the typed source takes the place of the managed engine):

```sh
docker compose exec monitor sh -c 'lnms user:add -r admin -p "$(head -c 24 /dev/urandom | base64)" patchbay-manual && lnms api:token-create patchbay-manual'
```

The config backup engine shares these files with patchbay, in the `configs`
volume, beside the config, the device list, and the repository (#425):

- `hostkeys/known_hosts`: each device's recorded SSH host key, in OpenSSH's
  format, by address. The engine's user owns it, mode 0640, so patchbay reads
  it as the engine's group. Oxidized's SSH library looks there too
  (`/etc/ssh/ssh_config.d/patchbay.conf` in the image).
- `hostkeys/state.json`: how each device stands, which patchbay reads. Format
  1 has `format`, `requests` (whether the engine sees the `requests-config-backup` volume),
  `devices` (each device's `address`, `state`, which is `recorded` or
  `waiting`, `since`, `tried`, and `listed`, when the engine last put the
  device or its changed line in Oxidized's list, in epoch seconds, `held`
  while a changed device stays out of that list, and for a device whose
  key the engine declined, `refused` and `expect`: the fingerprint that it
  presented and the one that a forget request expects, #460), and
  `forgotten` (the nonce of each request to forget a key that the engine
  has done, with the types of the keys that it forgot).
- `hostkeys/router.db`: the engine's copy of patchbay's device list, with
  only the devices whose key it has recorded, which Oxidized reads. It holds
  the logins, so it's mode 0400, for the engine's user alone. patchbay never
  reads it.

The image's `patchbay-hostkeys` service writes these files. Each of its
passes reads patchbay's requests as root, then drops to the engine's user,
with no capability left, before it touches the engine's folder. It takes
`hostkeys/` only as a real folder that the engine's user owns, and opens
every file with `O_NOFOLLOW`, so a symlink put in the folder is refused and
nothing is read or written through it.

To forget a key, patchbay writes `host-key-forget-<16 hex digits>.json` into
the `requests-config-backup` volume, one file for each device, mode 0600: `format` (1),
`forget` (`host-key`), `name`, `address`, `keys` (the SHA-256 fingerprints
of the keys to forget), `nonce` (32 hex digits), and `requested` (UTC). It
holds no secret. The engine removes only the keys that the request names, so
a request that it reads twice can't remove a key recorded after it. The
engine mounts the volume read-only, and no other container mounts it, so the
config backup engine never sees the `requests` volume, which can hold an SNMP
secret. A stack file from an earlier release doesn't have the volume:
**Settings** then says to download the stack file of this release again, and
the engine keeps every key that it recorded.

### Rotate the engine's credentials

On the **Status** tab, **Ops** rotates the monitoring engine's API
token and its database password. It shows where each rotation stands
(in its card's **Details**: requested, in progress, waiting, done, or failed with the engine's reason),
never a token or a password, and only a signed-in session can start one; with
sign-in off, `PATCHBAY_OPEN_SOURCE_EDITING` doesn't open it. The history on
**Settings** records that a rotation was requested, by whom, and how it
ended. patchbay never holds the database
password, joins the engines' network, or uses the Docker socket: it writes a
request file, and the engine's script does the work
([ADR-0007](adr/0007-managed-engines.md)).

- **The API token.** Within about ten seconds, the engine makes a new token,
  checks that it works, and writes it to the link file. The old token keeps
  working. patchbay's poller reads the link file at each poll, and after a
  poll in which the engine answered to the new token, it writes the token's
  id to an acknowledgment file. Only then does the engine revoke the
  account's other tokens, so no poll uses a revoked token. If you saved a
  LibreNMS entry on **Settings**, that entry wins over the link file and its
  token is the one patchbay polls with: the poller then acknowledges nothing,
  and the engine keeps both tokens until you remove the entry. Each request
  in the meantime adds a token, and the acknowledgment revokes them all but
  the newest.
- **The database password.** The engine and its dispatcher read the password
  only when their containers start, so the change waits for a restart. After
  you ask, run this where the stack file is:

  ```sh
  docker compose restart monitor monitor-poller
  ```

  With the Podman units, run
  `systemctl --user restart patchbay-monitor patchbay-monitor-poller`
  instead, without `--user` for a rootful install.

  At its start, before LibreNMS reads the password, `monitor` writes the new
  password beside the old one in `engine-secrets` (`db-password.next`),
  changes it with `SET PASSWORD` on its own account, checks it on a new
  connection, and then renames the new file over `db-password`. When the
  check fails, it sets the old password back on the connection that it kept
  open. `monitor-poller` waits for the change before its dispatcher reads the
  file. `monitor-db` keeps the password in its own data, so it needs no
  restart. If a stop cuts the change off at any step, the next start of
  `monitor` finds which of the two files the database takes and keeps that
  one. LibreNMS caches its config, password included, and its start runs
  the database migrations with the cached copy before it caches a new one,
  so `monitor` removes the cached config before it puts the new password
  file in place.
  If `monitor` starts alone and changes the password, `monitor-poller`
  restarts itself within 15 seconds, through its restart policy, to read the
  new one.

Back up `engine-secrets` with `dbdata`, and restore them together: after a
rotation, the database takes only the new password, and a `dbdata` backup
from before it needs the password file from the same time. Don't remove the
`engine-secrets` volume after a rotation: `init` would write a new password,
or adopt `MYSQL_PASSWORD` from `.env`, and neither is the one the database
takes.

If it happens anyway, `monitor` finds at its next start that the database
refuses the password in `engine-secrets`. It logs that, skips its setup, and
writes `monitor-db-state.json` in the `link` volume, and **Ops**, in the
monitoring engine's card on the **Status** tab, shows the commands that set the database's password
to the one in `engine-secrets` (#404). They stop `monitor`, `monitor-poller`,
and `monitor-db`, start a private copy of the database server on `dbdata` in
a one-off container of `monitor-db`'s image, with no network and no grant
tables, and run `SET PASSWORD` on the engine's own account (`librenms`).
The script reads the password from the file inside that container and hashes
it there, so the password reaches no command line or log, the one statement
holds only its stored hash, and the script prints neither. It checks that the
password signs in, stops the private server, and the last command starts the
stack again. Each command runs only when the one before it worked: a reset
that fails leaves the engine and its database stopped, and says why; fix that
and run the commands again. The private server refuses to start while
`monitor-db` runs. The Podman commands name the bundle's database image: if a
drop-in changes `Image=` in `patchbay-monitor-db.container`, put that image in
the `podman run` command. The stack keeps no earlier password
to fall back on: the commands are the way back. If `engine-secrets` was made
again while `.env` set `MYSQL_PASSWORD`, the database then takes that
password: remove it from `.env`, and rotate the password once the engine is
back.

The request files are in the `requests` volume, which `patchbay`, `poller`,
and `monitor` mount read-write; patchbay writes them whole and renames them
into place, with mode 0600. The folder is patchbay's: uid and gid 10001, mode
0700. The engine checks that at each start, and corrects the folder's owner
and mode when they differ, without touching what is in it (#671). The engine reads the files strictly: a file that isn't
a regular format-1 file of at most 4 KiB (256 KiB for `monitor-snmp.json`),
with every key below in its form, is ignored. The engine opens
`monitor-snmp.json` once, without following a link, and reads it only when it
is a regular file that patchbay's user (uid 10001) owns with mode 0600; its
change script gets the bytes that the engine checked, never the path. A link,
a pipe, or another user's file in its place is removed, and so is a request
that fails a check, which ends as failed when its nonce can be read. The engine's state files are in the `link` volume
beside `monitor.json`, with its owner and mode. One file holds a secret:
`monitor-snmp.json`, the new secret of an SNMP credential, from patchbay's
write until the engine has said how the change ended; then the engine removes
it, and patchbay does too when it records the end (with a stack file of revision 1,
from before 0.39.0, `monitor` mounts the volume read-only, and only patchbay
removes it). The engine applies an SNMP request only when it is at most 15
minutes old; an older one, as a copy of an old request would be, ends as
failed with nothing changed. Their names and keys are part of the stack's
layout, with the same rules as the link file.

| File | Written by | Keys |
|---|---|---|
| `requests/monitor-token.json`, `requests/monitor-db-password.json` | patchbay, on **Ops** | `format` (1), `rotate` (the file's name without `.json`), `nonce` (32 lowercase hex digits, new for each request), `requested` (UTC time) |
| `requests/monitor-token-ack.json` | patchbay's poller | `format` (1), `token_id` (the token in the link file that a poll used), `acknowledged` (UTC time) |
| `requests/monitor-snmp.json` | patchbay, on **Settings** (#415) | `format` (1), `rotate` (`monitor-snmp`), `nonce`, `requested`, `credential` (the SNMP credential's name), `devices` (the names of the devices that use it), `snmp`: `version` (`v2c` or `v3`), and for v2c `community`; for v3 `user`, `level`, and the `auth_protocol`, `auth_password`, `privacy_protocol`, and `privacy_password` that its level uses |
| `link/monitor-token-state.json`, `link/monitor-db-password-state.json`, `link/monitor-snmp-state.json` | the engine | `format` (1), `rotate`, `nonce` (the request's), `state` (`in-progress`, `waiting`, `done`, or `failed`), `reason` (text, for a failed or waiting one, and for an SNMP change, what it changed; it names devices, never a secret), `at` (UTC time), and for the token, `token_id` (the new token's id) |
| `link/monitor-db-state.json` | the engine, at a start | `format` (1), `state` (`refused`: the database refuses the password in `engine-secrets`), `at` (UTC time). The next start that signs in removes it |

A new request replaces the last one of its kind. To run one step of a token
rotation at once, run `docker compose exec monitor patchbay-setup rotate-token`,
and for an SNMP change, `patchbay-setup rotate-snmp`.

## Where the state lives

Every row below is a named volume unless `.env` names a folder:
`PATCHBAY_DATA` for `data`, `PATCHBAY_CONFIGS` for `configs`. `down -v`
removes the named volumes, never a folder.

| Data | Where | Survives `compose down`? |
|---|---|---|
| LibreNMS database + RRD graphs | volumes `dbdata`, `lnms_data` | yes — destroyed only by `down -v` |
| Device config history (git) | `repo/` in the `configs` volume | yes — destroyed only by `down -v`, and nothing can regenerate it; [back it up](#move-files-into-and-out-of-a-volume) |
| patchbay data sources, settings, model, silences, rules, webhooks + snapshots | the `data` volume (`/data`) | yes — `patchbay.db` can't be regenerated; [back it up](#back-up-and-restore) |
| The key to patchbay's saved credentials | `patchbay.key` in the `data` volume | yes — [back it up](#back-up-the-key-file), apart from the database |
| The monitoring database's password | the `engine-secrets` volume | yes — destroyed only by `down -v`. Back it up with `dbdata`, and restore them together |
| LibreNMS API token | inside `dbdata`, and in the `link` volume | destroyed by `down -v`. The stack's engine makes a new one at its next start |

## Tearing down

Stopping is quick: the poller (`patchbay poller`) handles `SIGTERM`, so a
stop between polls takes about a second. A stop during a poll lets that poll
finish, which keeps its data and notifications together, for up to the
poller's `stop_grace_period` (1 minute in the compose files). To abort the
poll instead, send a second `SIGTERM` while it runs:
`docker compose kill -s SIGTERM poller`. Outside a container,
press the interrupt key again.

`docker compose down` stops everything and keeps all data — `up -d`
resumes with history intact. With the stack file, `docker compose down -v`
removes every named volume too, and leaves only the directory: patchbay's
database and key file, the config history, and the LibreNMS database. Back
them up first. A folder that `.env` names stays.

One deployment principle worth stealing: run this stack on a host *outside*
the failure domain it monitors. A map of the network matters most while the
network is broken, which is exactly when a VM on the affected fabric is
unreachable. Pair that with `patchbay snapshot` shipped somewhere off-host
and you can troubleshoot with everything down.
