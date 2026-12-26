# Deploying patchbay

patchbay is an aggregator: it renders what LibreNMS, Oxidized, and your
platform APIs already collect. The stack file runs patchbay and those
engines together, so you can start from nothing. It's a release asset that
you download once and never edit.

## Quick start

You need Docker Engine 24.0 or later with Docker Compose 2.20.1 or later. Check
with `docker version` and `docker compose version`. On a Synology NAS, Container
Manager installs both. With Podman, follow
[Run patchbay with Podman](podman.md) instead.

```sh
mkdir patchbay && cd patchbay
curl -fsSLO https://github.com/dsmorgan/patchbay/releases/latest/download/compose.yaml
docker compose up -d
docker compose logs patchbay
```

You need no env file, no `chown`, and no `sudo`. The log shows an address and a
setup code. Yours differ from this sample:

```text
patchbay  | patchbay X.Y.Z, stack revision N
patchbay  | This install has no password yet.
patchbay  | Open http://<this host>:8113/setup and enter the setup code 4F7K-92QM
```

Open the address, [set the password](#set-the-first-password), and
[finish the setup](#finish-the-setup) in the browser.

**If you already run LibreNMS and Oxidized,** use `compose.app.yaml`, which has
only the two patchbay services. Save it as `compose.yaml`, so that every other
command stays the same. In place of the `curl` command above, run:

```sh
curl -fsSL -o compose.yaml https://github.com/dsmorgan/patchbay/releases/latest/download/compose.app.yaml
```

Later, you can [back up](#back-up-and-restore), [upgrade](#upgrade), or
[remove](#tearing-down) the install.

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
can't open it with a file manager or write to it as yourself. Use these routes
instead, where `compose.yaml` is. They also work with a
[folder on the host](#move-a-volume-to-a-folder-on-the-host)
(`PATCHBAY_DATA=./data`): `/data` in the container is then that folder. Its files
belong to uid 10001, so you need `sudo` to open them on the host.

**Copy a file out.** `docker compose cp` copies from a running or a stopped
service, and the copy belongs to you:

```sh
docker compose cp patchbay:/data/.env ./patchbay.env
```

**Put a file in.** Don't use `docker compose cp` for this: it doesn't give the
file to uid 10001, and patchbay then can't read it. Write the file from a
one-off container that runs as uid 10001, with the file on its standard input.
The file belongs to 10001 and has mode 600, and you need no `sudo`:

```sh
docker compose run --rm --no-deps -T --entrypoint sh patchbay \
  -c 'umask 077; cat > /data/patchbay.key' < patchbay.key
```

For another file, change both names: `/data/.env` for the env file, or
`/data/restore.db` for a backup that you want to [restore](#restore). Never write to
`/data/patchbay.db` this way. The command runs whether or not the services run:
restart them after you put back the key file or the env file.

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
([Writing a collector](collectors.md)). It's a Python package. Build it as a
wheel, put the wheel in a folder mounted read-only at `/plugins`, and the image
installs it offline at startup, so most installs need no image of their own.

> **A plugin is trusted code.** It runs inside patchbay and can read
> everything that patchbay can: the database, the key file, and the address and
> credential of every source. Install only a plugin whose author you trust,
> and keep the wheels from a source you trust.

1. Build a wheel with patchbay's own image, so you need no Python on the host.
   Run this where `compose.yaml` is, with `my-plugin` replaced by the path to
   your plugin's folder or an extracted GitHub archive:

   ```sh
   mkdir -p plugins
   docker run --rm --user "$(id -u):$(id -g)" \
     -v "$PWD/my-plugin:/src:ro" -v "$PWD/plugins:/out" \
     --entrypoint sh ghcr.io/dsmorgan/patchbay:latest \
     -c 'cp -R /src /tmp/src && uv build --no-cache --wheel -o /out /tmp/src'
   ```

   The plugin's wheel is in `plugins`. Put any dependency wheels that patchbay
   doesn't ship in the same folder: the install is offline, with no package
   index, no builds, and no `git`. A plugin may depend on patchbay's own
   libraries, and on `patchbay` itself: those packages are excluded from the
   install and stay at the versions the image shipped with. The folder may
   hold two versions of a wheel or wheels for more than one architecture; uv
   picks the compatible one.

1. Add this to `compose.override.yaml`. Both services need the plugin: the
   poller runs it, and the web service lists it and runs the **Poll** button.

   ```yaml
   services:
     patchbay:
       volumes:
         - ./plugins:/plugins:ro
     poller:
       volumes:
         - ./plugins:/plugins:ro
   ```

1. If the plugin's README lists environment variables, put them in
   [`data/.env`](#patchbays-env-file-dataenv). Most plugins need none: you set them
   up on **Settings**.

1. Start it:

   ```sh
   docker compose up -d
   ```

   On start, before the web UI or poller runs, each service removes the
   previous plugins and installs the wheels again into a folder inside the
   container. To watch that, run `docker compose logs patchbay` and look for
   `patchbay: installing plugins`; it logs each installed version. If a wheel
   fails, or needs another version of a library than a plugin that is already
   installed, it is skipped and the others still install. If none install,
   patchbay logs the error and starts without plugins. When the time limit
   passes, the remaining wheels are skipped. Commands run with `docker
   compose exec` see the installed plugins too. If you run the container with a
   read-only root filesystem, mount a tmpfs at `/tmp` and one at
   `/var/lib/patchbay`, which the install writes to.

1. Open **Settings > Sources**. The plugin's row says whether it loaded, and if
   not, why. A wheel that didn't install has no row: the page lists it with the
   reason. If a row says that you haven't set it up, select **Add a source**.
   With sign-in off, [import its
   settings](configuration.md#plugins-in-the-settings-file) instead.

At an upgrade, pull the new image and recreate the services; no build step is
needed. A changed image's libraries stay at its versions when the plugin is
installed again:

```sh
docker compose pull && docker compose up -d
```

After changing the wheels, restart both services
(`docker compose restart patchbay poller`). To remove a plugin, delete its
wheel (or empty the folder) and restart. What it reported ages out, as with
any source that you remove; its settings stay on **Settings > Sources** until
you delete them there.

#### Build a plugin image instead

If you prefer an immutable image with the plugin baked in, build a small one
on top of patchbay's. Replace the package and version in the last `RUN` line
with your plugin's:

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
/tmp/my-plugin`) and install `/tmp/my-plugin`. Put the Dockerfile in
`plugins/Dockerfile` and use this override instead of the one above:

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
image of that name on Docker Hub, where anyone could publish one. Build and
start with `docker compose build --pull && docker compose up -d`, and repeat
the build at every upgrade with
`docker compose pull && docker compose build --pull && docker compose up -d`.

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

Until you set a password, patchbay serves only its setup page. Enter the setup
code from the log, and a password of at least 8 characters. Sign-in is on from
then, and your browser goes on to the setup wizard. To move an install to this
host instead, [restore its backup](#restore-on-a-new-host-from-the-setup-page) on
the same page.

- The address has the port that the stack file publishes, 8113. If you set
  `PATCHBAY_PORT` in `.env`, use that one.
- Each start makes a new code until someone uses one, so take the last one in
  the log.
- To set the password on the host instead, use the command in
  [Reset a lost password](#reset-a-lost-password).
- The log shows no code if the install already has a database, or if the
  environment or the env file sets a password. See
  [First-run setup and the stored password](configuration.md#first-run-setup-and-the-stored-password).

If you turn sign-in off with `PATCHBAY_AUTH=none` in `/data/.env`, also set
`PATCHBAY_ALLOWED_HOSTS` there to the names that you open patchbay by, for example
`PATCHBAY_ALLOWED_HOSTS=patchbay.example.net`, and restart the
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
takes a few minutes, and the wizard says so until then. You add no data source
for the two engines that the stack runs.

The wizard explains each screen. You can skip any of them: everything on them is
on **Settings** too, which links back to the wizard until you finish. An install
that you upgraded or restored doesn't show the wizard. With `compose.app.yaml`, see
[Set up with your own engines](#set-up-with-your-own-engines).

The first screen asks what runs your network. For switches over SNMP, go on with it.
From 0.51.0, you can select **UniFi (a controller or console)** or **Both**: see
[Set up with a UniFi controller](#set-up-with-a-unifi-controller).

Have this ready:

1. **Your first switch.** You need its hostname or IP address, and a read-only
   SNMP v2c community or v3 user. Turn on LLDP or CDP on your switches: the
   topology map gets its strongest evidence from them.

   To back up the switch's config, also give patchbay a login. The engine
   trusts the first SSH host key that it sees, so do this from a network that you
   trust, with a read-only account that can do nothing else. See
   [Config backup logins](configuration.md#config-backup-logins) and
   [Choose an Oxidized model](configuration.md#choose-an-oxidized-model).
1. **Its neighbors.** patchbay lists the devices that the switch hears and that
   nothing monitors, usually within a few minutes. You don't have to wait.
1. **Platforms, key file, and backups.** Add the firewall, wireless controller,
   hypervisor, and IPAM that you run, each with **Test connection**.
   [Least privilege per source](configuration.md#least-privilege-per-source) says
   which account each one needs.

Before you select **Finish setup**, do two things on the last screen. Together,
they can restore the install:

- [Copy the key file](#back-up-the-key-file) off the host. No backup holds it.
- Select **Back up now**, and then **Download a backup** (from 0.51.0). In an
  earlier release, [back up from the command line](#back-up).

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

**Overview** has a **Gateways** section, above the fabric, with a card for
each gateway that a firewall reports, VPN gateways included: its status,
address, delay, loss, and the firewall that it's on. The worst come first. A
gateway that is up but loses more than the `gateway-degraded` rule allows is
amber, and so is the loss on its card. Two firewalls' gateways with the same
name count as one gateway, and its card names no firewall. Above the device
and VM counts, the menu on every page counts the same gateways, shows the
worst state, and links to the section. A silenced alert doesn't change the
count. A gateway that you delete or disable in OPNsense leaves both at the
next poll. If it was the last one, it stays for up to two hours, as does any
gateway that patchbay stops hearing about.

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

The same goes for a pfSense WireGuard tunnel, whose status is its gateway's. With
monitoring off, or without a **Monitor IP** at the far end, the tunnel and its gateway
show as "not monitored", and `expected-tunnel-missing`
raises no alert, because patchbay can't tell whether the tunnel is up. The rule still
alerts when pfSense stops listing the tunnel.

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
sync. There is one exception, in the monitoring engine that the stack runs: when you
[rename a device](configuration.md#rename-a-device) that has no override, patchbay first
gives it one, its address on **Settings**. That override is yours too.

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

patchbay's database, `/data/patchbay.db`, holds what nothing can regenerate: your
settings, data sources, alert rules, and password, and the config history of your
firewall and plugins. patchbay backs it up every day, onto the same volume. The
rest is yours to do:

- Copy [the key file](#back-up-the-key-file) off the host once.
- Copy [a backup](#back-up) off the host now and then, to another place than the
  key file.
- If you made one, copy [the env file](#move-files-into-and-out-of-a-volume),
  `/data/.env`.
- Copy [the switches' config history](#move-files-into-and-out-of-a-volume), which
  is in the `configs` volume. With `compose.app.yaml`, it's in your own Oxidized.

**A backup contains secrets,** such as the key that signs sessions. Encrypt it
before it leaves your control. If someone else gets a copy, select **Sign out
everywhere** on **Settings**, and change the password.

Run the commands where `compose.yaml` is. With Podman, use `podman exec` and
`podman cp` in place of `docker compose exec` and `docker compose cp`. To put a file
in, run `podman cp ./NAME.db patchbay:/data/restore.db` while patchbay runs. To
restore, follow [Go back](podman.md#go-back) without step 4, which is only for an
earlier release.

### Back up

On **Ops**, under **Backups**, select **Back up now** (from 0.51.0), and then
**Download a backup**. Both need sign-in. From the command line, in any release:

```sh
docker compose exec patchbay patchbay backup /data/backups/
```

The command prints the name of the file. Copy it out:

```sh
docker compose cp patchbay:/data/backups/NAME.db ./
```

Don't copy `patchbay.db` itself: while patchbay writes, the copy can be damaged.
patchbay never deletes a file that this command wrote, so remove old ones, and
don't run it from a cron job.

### Scheduled backups

The poller writes a backup to `/data/backups` at 03:00 in the container's time zone
(`TZ`), and keeps the newest seven. If one fails, **Ops** and **Settings** say so.
If you lose the volume, you lose these backups with the database, so keep a copy on
another machine.

**Settings**, under **Backups**, has the time, the number to keep, and whether the
schedule is on. Before 0.51.0, it can be off on an upgraded install until you turn it on.
See [Scheduled backups](configuration.md#scheduled-backups).

### Back up the key file

The key file decrypts the credentials and webhook URLs in the database. Without it,
a restore brings back everything else, and you enter those again.

```sh
docker compose cp patchbay:/data/patchbay.key ./patchbay.key
chmod 600 patchbay.key
```

Move the copy to a password manager, for example, and delete the local file.
**Keep it apart from the backups:** someone who has both can read every credential.
If a job of yours copies the whole `data` folder, leave the key file out. patchbay
never changes the key file, so one copy is enough, unless you
[replace the key](configuration.md#the-key-file).

### Restore

A restore replaces the database, and you lose what changed since the backup. The key
file, the engines' data, and the switches' config history stay as they are.

1. Find the backup:

   ```sh
   docker compose run --rm patchbay ls /data/backups
   ```

   To restore a file that you kept elsewhere, first
   [put it in](#move-files-into-and-out-of-a-volume) as `/data/restore.db`, and
   use that path in the next step.

1. Stop both services, restore, and start them. If you run `patchbay mcp`, stop it
   too: the command can't detect it.

   ```sh
   docker compose stop patchbay poller
   docker compose run --rm patchbay patchbay restore /data/backups/NAME.db
   docker compose up -d
   ```

1. Open **Ops**, and wait for a poll, which refreshes the device model. If you put in
   `/data/restore.db`, delete it, because it contains secrets:

   ```sh
   docker compose exec patchbay rm -f /data/restore.db
   ```

The command checks the file before it replaces anything, and refuses while a service
has the database open. It needs free space for one more copy of the backup. Always
use it, and never copy a file over the database yourself.

**Your password stays.** The restore keeps the present password and MCP token, not
the backup's. On a new host where you haven't set a password, patchbay asks for one
at `/setup` after the restore. To take the backup's instead, add
`--with-backup-signin` before the path. If the backup holds no password, because the
old install had it in the env file or had sign-in off, the present password or `/setup`
stays. Before 0.52.0, don't add the option for such a backup, and on a new host, start
patchbay once before you restore: the restored install otherwise asks for no password.

**The key file must be the one that the backup was made with.** If it isn't,
[put your copy back](#move-files-into-and-out-of-a-volume) before you start the
services. Otherwise, **Settings** lists what to enter again.

If the command refuses a backup from before 0.49.0, see
[A database from before 0.49.0](#a-database-from-before-0490).
[What a restore does](stack-internals.md#what-a-restore-does) has the details.

### Restore on a new host from the setup page

[Install patchbay](#quick-start) on the new host, open the setup page, and use
**Restore from a backup**. Enter the setup code, and choose the backup and the key
file. patchbay checks both before it replaces anything. The backup can be from this
release or an earlier one, back to 0.49.0.

The install then has the backup's settings, devices, and password, and the page says
what is left to do. If the backup holds no password, the page asks for a new one.

**A backup doesn't hold everything.** Bring these over yourself:

- The switches' config history: [copy the repository](#move-files-into-and-out-of-a-volume).
- The env file, `/data/.env`, and the certificate files in `/data/tls`, if you had them.
  Data sources that were only in the env file are missing until you add them.
- The monitoring engine's graphs, event log, and alert history, and the device types
  that you set in LibreNMS. They are only in the engine's volumes.

**Restore from the command line instead** if the page warns that the connection
isn't encrypted and you don't trust the network, because the upload has the key file
in it, or if the backup is larger than 4 GiB.
[Put both files in](#move-files-into-and-out-of-a-volume), and
[restore](#restore). Then set a password at `/setup`, with the new code from the log.

## Upgrade

1. Read the **Upgrade notes** in the [CHANGELOG](../CHANGELOG.md) for each release
   between yours and the new one. If yours is older than 0.49.0,
   [upgrade to 0.49.x first](#a-database-from-before-0490).
1. If the `.env` beside `compose.yaml` holds the stack at a release, set
   `PATCHBAY_VERSION` and `PATCHBAY_ENGINES` there to the new one. If you don't, the
   next step pulls the release that you already run.
1. Pull the images, and start them, where `compose.yaml` is:

   ```sh
   docker compose pull && docker compose up -d
   ```

   If you built a [plugin image](#build-a-plugin-image-instead), build it too,
   between the two commands: `docker compose build --pull`. A wheel folder
   needs no build step.
1. Open **Ops**. The header shows the new release, each source reports `[ok]` after
   the first poll, and **To review** lists what the upgrade changed and asks of you.

Then [refresh the stack file](#refresh-the-stack-file), even if **Ops** doesn't ask for
it: the file pins MariaDB and Redis, so a pull alone doesn't update them.

### The automatic backup

Before a new release changes the database, patchbay writes a backup to
`/data/backups`, so you don't have to:

```text
pre-upgrade-<from>-to-<to>-20261212T214146Z.db
```

patchbay keeps the last three. From 0.51.0, it also keeps the newest one from before a
minor upgrade, such as 1.3.2 to 1.4.0. To keep one longer, copy it off the host.

If patchbay can't write the backup, it doesn't touch the database, and doesn't start.
If the upgrade fails or is cut off, patchbay puts the backup back. In both cases,
`docker compose logs patchbay poller` says why. The data folder needs a file system that
supports `flock`, such as a local disk. See
[How a start migrates the database](stack-internals.md#how-a-start-migrates-the-database).

### Supported moves

| Move | Supported |
|---|---|
| From 0.49.0 or later to any later release before 1.0, or to 1.x | yes, and you can skip releases |
| From before 0.49.0 | no: [run 0.49.x first](#a-database-from-before-0490) |
| From 1.x to a later 1.x | yes, and you can skip releases |
| From 1.x on, to the next major | yes, from the last minor of the current major only |
| Back to an earlier patch release of the same minor, from 1.0 | yes |
| Back to any other earlier release | no: [restore a backup](#go-back-after-an-upgrade) |

### Go back after an upgrade

An earlier release doesn't open a database that a later one has upgraded, except the
patch releases in the table. To go back, restore a backup from before the upgrade. You
lose what changed since then.

1. In the `.env` beside `compose.yaml` (create the file if there's none), set
   `PATCHBAY_VERSION` to the earlier release.
   Leave `PATCHBAY_ENGINES` as it is: the engines stay on the newer release. If you
   added a plugin, choose its version for that release: in the wheel folder,
   replace its wheel. Only a [plugin image](#build-a-plugin-image-instead) needs
   a rebuild: `docker compose build --pull`.
1. Start the earlier release. It refuses the database, and changes nothing:

   ```sh
   docker compose up -d
   ```

1. Run the three commands that `docker compose logs patchbay` shows. They
   [restore](#restore) the newest backup that this release can open.

A release before 0.51.0 names no backup. In `/data/backups`, take the newest
`pre-upgrade-<from>-to-...` file whose `<from>` is the release that you go back to,
and [restore](#restore) it. Don't use `--pre-upgrade`: after several upgrades, it can
restore a state that the earlier release refuses. With Podman, see
[Go back](podman.md#go-back).

### When patchbay refuses

If a release can't open the database, it changes nothing, and both services stop with
a line that starts with `[fail]`. Compose starts them again, so the line repeats:

```sh
docker compose logs patchbay poller
```

The line says which release to install. Install that one, or, if the database is
from a later release, [go back](#go-back-after-an-upgrade).

If the line says that the database is damaged and lacks columns, no release fixes it:
[restore](#restore) a backup from before the damage. If one works, the line names it.

### A database from before 0.49.0

From 0.51.0, patchbay upgrades only a database that 0.49.0 or later has run on, and
refuses an older one. Nothing is lost: run 0.49.x once, then come back.

1. In the `.env` beside `compose.yaml` (create the file if there's none), note the
   value of `PATCHBAY_VERSION` if it's there, and set it to `0.49`. Leave `PATCHBAY_ENGINES` as it is. Then run
   `docker compose up -d`.
1. Open **Ops**, and wait until it shows a finished poll.
1. Put `.env` back as it was, and run `docker compose up -d` again.

With a compose file of your own, set the image tag of both patchbay services instead.
With Podman, set `Image=` in three units, as in step 4 of [Go back](podman.md#go-back).

For a **backup** from before 0.49.0, set the version to `0.49` as in step 1,
[restore the backup](#restore), and go on with step 2. On a new host, install with
`PATCHBAY_VERSION=0.49`, and restore on its setup page.

### Image tags

Each release has the tags `X.Y.Z` and `X.Y`, and from 1.0.0 also the major tag, such as
`1`. `latest` is the newest release, and can cross a major, which needs the last minor
before it. The stack files use `latest` before 1.0.0, and `1` from then on. If a compose
file of your own uses `latest`, change it to `1` when 1.0.0 is out.

### Engine images

What the two engine images add to LibreNMS and Oxidized, and how they start. See [Engine images](stack-internals.md#engine-images).

### What the engines share with patchbay

The files that patchbay and its engines exchange, and what the setup writes to LibreNMS. See [What the engines share with patchbay](stack-internals.md#what-the-engines-share-with-patchbay).

### Rotate the engine's credentials

**Ops** rotates the monitoring engine's API token and database password. See [Rotate the engine's credentials](stack-internals.md#rotate-the-engines-credentials).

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
