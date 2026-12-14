# Move an existing install to the stack file

Releases before 0.36.0 shipped two compose files that you copied and edited:
`docker-compose.stack.yml` (patchbay with LibreNMS, Oxidized, MariaDB, and
Redis) and `docker-compose.example.yml` (patchbay alone). From 0.36.0, each
release attaches a stack file that you download and never edit. This guide
moves an install from the earlier files to the stack file, and keeps its data
in place.

The move keeps:

- `patchbay.db`, `patchbay.key`, and `data/.env`, in the folder where they are.
  The first start on the new image takes a backup before it changes anything
  ([the automatic backup](deployment.md#the-automatic-backup)).
- The sign-in mode, including `none`. Setup mode applies only to a new
  database, so an existing one never goes back to it.
- LibreNMS's database and files, in the volumes `dbdata` and `lnms_data`.
- Oxidized's `config`, `router.db`, and `repo/`, in the folder where they are.
  A hand-written `config` keeps working until you switch the engine to
  [patchbay's files](configuration.md#switch-from-your-own-files).
- Saved addresses such as `http://librenms:8000` and `http://oxidized:8888`.
  Network aliases keep both names resolving.

It changes [a few things](#what-changes-for-you), such as which ports the host
publishes and what the services are called. Every step has a way
[back](#go-back).

## Before you start

- **Docker Engine 24.0 and Docker Compose 2.20.1, or later.** Check with
  `docker version` and `docker compose version`.
- **Run every command from the directory that holds your compose file.**
  Compose prefixes the volume names with the project name, which is the
  directory's name unless you set another: in a directory named `patchbay`,
  the volumes are `patchbay_dbdata` and `patchbay_lnms_data`. The stack file
  has no project name of its own, so from the same directory it finds the same
  volumes. From another directory, or when your install ran under another
  name (`docker compose -p`, a `name:` in the file, or a Synology Container
  Manager project), it creates empty volumes, and the install starts without
  its LibreNMS data. Your own data stays where it was, and the steps below
  check the names before anything stops.
- **Run the commands in `bash`.** In zsh, the default shell on macOS, type
  `bash` first: zsh doesn't split `$VOLS` into names, and an interactive zsh
  doesn't read `#` as a comment.
- **On a host where Docker needs `sudo`,** such as a Synology NAS, put `sudo`
  in front of every `docker` command below, including both sides of a `|`,
  and run `sudo -v` on its own before each block, so that a password prompt
  doesn't eat the lines that you paste next. `sudo` drops the variables of your shell, so keep
  settings such as `COMPOSE_PROJECT_NAME` in `.env`, where Compose reads them.
- **Plan for a few minutes of downtime.** Monitoring stops while the services
  are down. Nothing on your network changes: patchbay never writes to a
  device.

## Check your install

Move aside any file that Compose reads on its own and that isn't the one you
check: a `docker-compose.override.yml` beside the old file is merged into the
new stack file too, and a leftover one that names the old services breaks it.
If you start your install with a plain `docker compose up`, run the check's
first command without `-f`, so that it reads the override too. If `.env` sets
`COMPOSE_FILE`, remove that line and use `-f` instead: every plain
`docker compose` below must read the new file.

`patchbay stack check` reads what Compose resolved from your old file, and
prints what the move needs. It writes nothing, opens nothing but its input, and
connects to nothing, so it needs no Docker socket and no network. The image has
no YAML parser, and a compose file isn't plain YAML anyway: anchors, `${VAR}`
substitution, and a `.env` all change what a service gets. So give the command
the JSON that Compose produces from the file:

```sh
docker compose -f docker-compose.stack.yml config --format json \
  | docker run --pull always --rm -i --network none --entrypoint patchbay \
      ghcr.io/dsmorgan/patchbay:latest stack check --dir "$PWD" -
```

Use `-f docker-compose.example.yml` for patchbay alone, or the name of your
own file. Give `docker compose config` the same flags that start your install:
every `-f`, `-p` if you use one, and every `--profile`, so that the check sees
every service and the project name that your install runs as. `--dir "$PWD"` lets the check print `./data` instead
of an absolute path, and tells it which project name the stack file gets in
this directory. The command exits 0 when it finds nothing to stop the move, 1 when it
does, and 2 when it can't read the input. It prints:

- **The layout:** patchbay alone, the public stack, or either of them
  customized, with what differs.
- **The `.env` lines** to add. When your install runs as a project whose
  name isn't the directory's, the first line is `COMPOSE_PROJECT_NAME`. Add
  that line to `.env` at once: the old file's commands below need it too.
- **A `compose.override.yaml`**, when your file sets something that the stack
  file doesn't cover: a limit, a user, an extra mount, an extra port, an
  `env_file`, host networking (patchbay alone), or a setting of LibreNMS's.
- **The volumes** that the move must reuse. Check that `docker volume ls`
  lists each one.
- **What to copy cold** for the public stack: one line that sets `VOLS` and
  `FOLDERS` to LibreNMS's volumes and folders, and `OX_VOLS` and
  `OX_FOLDERS` to Oxidized's, such as `./oxidized`. Layout 2 pastes that
  line. The check stops the move, and prints no such line, when a name has a
  space, a quote, a colon, or another character that the copy commands don't
  take as one word, or when an engine's folder holds the compose file's
  folder, where the copies go.
- **What changes**, **what the check can't map**, and **what must stop you**.

Fix every item under "Stop" before you move. The check never prints a password
or a token. For a setting whose name looks like a secret, the override reads
the value from `.env`, and the check tells you to add it there.

An `env_file:` stays a file. The check never opens it, so it neither prints nor
copies a value from it: the override gives the new service the same path, and
the file keeps its secrets. Some Compose versions put the file's
variables into the resolved settings instead, and then the check treats them like any
other setting. In both cases a variable that the stack file sets for the
service itself wins over the file's.

## Layout 1: patchbay alone

You run `docker-compose.example.yml`, with LibreNMS and Oxidized elsewhere.
The move needs `compose.app.yaml`, which has only `patchbay` and `poller`.

1. Run the [check](#check-your-install) with `-f docker-compose.example.yml`.
   It prints the `.env` lines for your folder, and your port if it isn't 8113.

1. Back up the database. It stays in `./data`, so this backup is for going
   back:

   ```sh
   docker compose -f docker-compose.example.yml exec patchbay patchbay backup /data/backups/
   ```

   [Releases before 0.23](#a-release-before-023) have no `patchbay backup`.

1. Download the file as `compose.yaml`, and add the lines that the check
   printed. The `printf` below has the line for an unmodified file; use yours.
   It starts with a newline, in case `.env` doesn't end with one. Each block
   in this guide that starts with `(` runs with `set -e`: it stops at the
   first command that fails, and the line after it says `STOP`. Paste the
   whole block at once:

   ```sh
   (
     set -e
     [ ! -e compose.yaml ] || { echo "compose.yaml exists: rename it first"; exit 1; }
     curl -fsSL -o compose.yaml https://github.com/dsmorgan/patchbay/releases/latest/download/compose.app.yaml
     printf '\nPATCHBAY_DATA=./data\n' >> .env
   )
   [ $? -eq 0 ] || echo "STOP: fix the error above"
   ```

   If the check printed a `compose.override.yaml`, save it beside
   `compose.yaml`.

1. Look at what Compose now reads, pull the new images, then move. `config`
   fails on a mistake in the override, and `pull` on a tag that doesn't exist,
   before anything stops. The pull matters: without it, Compose starts the
   `latest` image that is already on the host, which is your old release. The
   `ps` line stops the move when the old file can't see your containers, which
   means that it runs under another project name, and its `down` would stop
   nothing:

   ```sh
   (
     set -e
     docker compose config -q
     docker compose pull
     [ -n "$(docker compose -f docker-compose.example.yml ps -q)" ] \
       || { echo "the old file sees no running container: check the project name"; exit 1; }
     docker compose -f docker-compose.example.yml down
     docker compose up -d
   )
   [ $? -eq 0 ] || echo "STOP: fix the error above"
   ```

   `down` removes the containers and networks, and keeps `./data`. If the
   block says `STOP` after `down`, start the old file again while you fix the
   problem: `docker compose -f docker-compose.example.yml up -d`.

1. [Verify the move](#verify-the-move).

## Layout 2: the public stack

You run `docker-compose.stack.yml`. The move needs `compose.yaml`, which runs
the same services under role names, on engine images that the project
publishes.

1. Run the [check](#check-your-install) with `-f docker-compose.stack.yml`.
   For an unmodified file it prints `PATCHBAY_DATA=./data` and
   `PATCHBAY_CONFIGS=./oxidized`, and lists `<project>_dbdata` and
   `<project>_lnms_data`, and the line that starts with `VOLS=`, which names
   what to copy. If your install
   runs as a project whose name isn't this directory's, it also prints
   `COMPOSE_PROJECT_NAME`: add that line to `.env` now, before the checks of
   the next step.

1. Confirm the three things that the move depends on:

   ```sh
   # 1. The monitoring database's password is in .env. init adopts it once.
   grep -q '^MYSQL_PASSWORD=.' .env && echo "password found" || echo "STOP: put MYSQL_PASSWORD in .env"

   # 2. The volumes that the move reuses exist. Paste the line that starts
   #    with VOLS= that the check printed: in a directory named patchbay, this.
   VOLS='patchbay_lnms_data patchbay_dbdata' FOLDERS='' OX_VOLS='' OX_FOLDERS='./oxidized'
   ( [ -n "${OX_FOLDERS+x}" ] || exit 1
     for v in $VOLS $OX_VOLS; do docker volume inspect "$v" > /dev/null || exit 1; done ) \
     && echo "the volumes exist" || echo "STOP: paste the whole VOLS= line, and check the names"

   # 3. LibreNMS isn't newer than the one in patchbay-monitor.
   docker compose -f docker-compose.stack.yml exec -T librenms /opt/librenms/lnms --version
   docker run --pull always --rm --entrypoint /opt/librenms/lnms \
     ghcr.io/dsmorgan/patchbay-monitor:latest --version
   ```

   - **Without `MYSQL_PASSWORD`,** `init` makes a new password that the
     existing database doesn't accept. The database is untouched, and LibreNMS
     can't sign in until you set the right one.
   - **Keep this shell** until the move is done: the copy in step 5 and the
     way back use the four names that the line sets. In a new shell, paste
     the line again.
   - **If `docker volume inspect` fails,** your project had another name, for
     example through `-p` or a Synology Container Manager project, or you
     aren't in the right directory. `docker volume ls` shows the volumes that
     you have. Put `COMPOSE_PROJECT_NAME=<prefix>` in `.env`, where `<prefix>`
     is what comes before `_dbdata`, and run the check and this step again.
     Compose reads that name from `.env` for both files, and then finds the
     same volumes.
   - **If your LibreNMS is newer than the one in `patchbay-monitor`,** stop.
     LibreNMS migrates its database forward and never back, so the older image
     can't open it. Wait for a release that carries your version.
   - **If your LibreNMS is older,** the first start migrates its database
     forward. That's the one change that the old file can't always undo, which
     is why the next steps copy the volumes.

1. Back up. The database and Oxidized's folder stay where they are, but a copy
   makes the way back certain. patchbay's backup is online, and so is the dump.
   The copies hold credentials, so `umask 077` keeps the ones that you write
   private; keep them off shared folders:

   ```sh
   umask 077
   docker compose -f docker-compose.stack.yml exec patchbay patchbay backup /data/backups/
   docker compose -f docker-compose.stack.yml exec -T db sh -c \
     'exec mariadb-dump -u"$MYSQL_USER" -p"$MYSQL_PASSWORD" --single-transaction --no-tablespaces "$MYSQL_DATABASE"' \
     | gzip > librenms-before-move.sql.gz
   [ "$(gunzip -c librenms-before-move.sql.gz | grep -c 'CREATE TABLE')" -gt 0 ] \
     && echo "the dump has the tables" || echo "STOP: the dump is empty"
   ```

   Also copy `data/patchbay.key` somewhere else, as
   [Back up the key file](deployment.md#back-up-the-key-file) describes.
   [Releases before 0.23](#a-release-before-023) have no `patchbay backup`:
   skip that line, and use the alternative.

   The cold copies of step 5 sit in this folder, and nothing starts again until
   they are written, so check the free space first. Each copy is compressed:
   the sizes below, added together, are more than it takes.

   ```sh
   for v in $VOLS $OX_VOLS; do
     echo "$v: $(docker run --rm -v "$v":/v:ro debian:12-slim du -sh /v | cut -f1)"
   done
   for f in $FOLDERS $OX_FOLDERS; do echo "$f: $(sudo du -sh "$f" | cut -f1)"; done
   df -h .
   ```

   If `Avail` is smaller than the sizes together, free the space, or run the
   commands from a folder on a larger disk: the copies go to the directory that
   you run step 5 in, and the way back reads them from there.

1. Download the stack file, and add the lines that the check printed. The
   `printf` below has the lines for an unmodified file; use yours. It starts
   with a newline, in case `.env` doesn't end with one. A customized install
   also saves the override. Each block in this guide that starts with `(` runs
   with `set -e`: it stops at the first command that fails, and the line after
   it says `STOP`. Paste the whole block at once:

   ```sh
   (
     set -e
     [ ! -e compose.yaml ] || { echo "compose.yaml exists: rename it first"; exit 1; }
     curl -fsSLO https://github.com/dsmorgan/patchbay/releases/latest/download/compose.yaml
     printf '\nPATCHBAY_DATA=./data\nPATCHBAY_CONFIGS=./oxidized\n' >> .env
   )
   [ $? -eq 0 ] || echo "STOP: fix the error above"
   ```

   Then check what Compose now reads, and pull the new images while the old
   stack still runs. You can run this block again:

   ```sh
   (
     set -e
     docker compose config -q
     NEW=$(docker compose config --format json | grep -oE '"name": "[^"]+_(dbdata|lnms_data)"' | cut -d'"' -f4)
     [ -n "$NEW" ] || { echo "the new file names no such volume"; exit 1; }
     docker volume inspect $NEW > /dev/null
     echo "the new file reuses $NEW"
     docker compose pull
   )
   [ $? -eq 0 ] || echo "STOP: fix the error above"
   ```

   The `docker volume inspect` command fails when the new file would use
   volumes that don't exist, which Compose would create empty. Don't go on
   until it says that the new file reuses both. Without the pull, Compose
   starts the `latest` patchbay image that is already on the host, which is
   your old release, and that release has no `init`.

1. Stop the old stack and copy the engines' data while nothing writes to it.
   This is the cold copy that the way back uses if the move migrated LibreNMS.
   The block uses the line from step 2, and stops if it isn't set or names a
   volume that doesn't exist, because `docker run` would create an empty one
   and copy that. Each copy is named after its volume or the folder's whole
   path, so two folders named `data` get two copies. The `ps` line stops
   the move when the old file can't see your containers, which means that it
   runs under another project name, and its `down` would stop nothing. `down`
   removes the containers and networks, keeps the volumes and folders, and
   waits up to two minutes for MariaDB to shut down cleanly. Each volume's
   copy is written and read back in a container, as root, with mode 600. The
   `:z` on the folder's mount lets the container write it on a host with
   SELinux (Fedora, RHEL, and their relatives), and does nothing elsewhere. On
   such a host it relabels the whole folder, `data/` included, with the label
   that every container can read and write. The
   folders need `sudo`, because the engines own them. Run `sudo -v` on its own
   first, then paste the block:

   ```sh
   umask 077
   (
     set -e
     [ -n "${OX_FOLDERS+x}" ] || { echo "paste the whole VOLS= line that the check printed"; exit 1; }
     [ -n "$VOLS$FOLDERS" ] || { echo "the line names no data of LibreNMS's"; exit 1; }
     for v in $VOLS $OX_VOLS; do docker volume inspect "$v" > /dev/null; done
     for f in $FOLDERS $OX_FOLDERS; do sudo test -d "$f"; done
     docker pull -q debian:12-slim > /dev/null
     [ -n "$(docker compose -f docker-compose.stack.yml ps -q)" ] \
       || { echo "the old file sees no running container: check the project name"; exit 1; }
     docker compose -f docker-compose.stack.yml down -t 120
     for v in $VOLS $OX_VOLS; do
       docker run --rm -v "$v":/v:ro -v "$PWD":/b:z debian:12-slim sh -c \
         "umask 077 && tar czf /b/volume-$v-before-move.tgz -C /v . && tar tzf /b/volume-$v-before-move.tgz > /dev/null"
       echo "copied $v"
     done
     for f in $FOLDERS $OX_FOLDERS; do
       n="folder-$(printf '%s' "$f" | tr / %)-before-move.tgz"
       sudo tar czf "$n" -C "$(dirname "$f")" "$(basename "$f")"
       sudo tar tzf "$n" > /dev/null
       echo "copied $f"
     done
     echo "every copy is made"
   )
   [ $? -eq 0 ] || echo "STOP: a step failed. Don't start the stack file"
   ```

   Don't go on unless the block says that every copy is made. If it says
   `STOP` after `down`, start the old file again while you fix the problem:
   `docker compose -f docker-compose.stack.yml up -d`.

1. Start the stack file:

   ```sh
   docker compose up -d
   ```

   `init` adopts `MYSQL_PASSWORD`, the monitoring database starts on its old
   volume, and LibreNMS and Oxidized find their files.

1. [Verify the move](#verify-the-move).

## Layout 3: a customized install

You changed a compose file: another path, a port, a pinned tag, limits, extra
mounts, or settings for LibreNMS. Follow
[layout 1](#layout-1-patchbay-alone) or [layout 2](#layout-2-the-public-stack),
whichever your file started from, with these differences:

- Run the check on your file. It prints every `.env` line that your file
  needs, such as these, and says what each came from:

  | Your file | The check prints |
  |---|---|
  | `./data` or another folder mounted at `/data` | `PATCHBAY_DATA=<folder>` |
  | A folder mounted at Oxidized's config directory | `PATCHBAY_CONFIGS=<folder>` |
  | A host port other than 8113 | `PATCHBAY_PORT=<port>` |
  | A host address on the port, such as `127.0.0.1` | `PATCHBAY_BIND=<address>` |
  | A pinned patchbay tag at 0.36.0 or later | `PATCHBAY_VERSION=<tag>` and `PATCHBAY_ENGINES=<tag>` |
  | Another time zone | `TZ=<zone>`. Skip it if `.env` already has it |
  | `network_mode: host` on patchbay alone | `network_mode: host` in the override, and a `command` with your `--host` and `--port` when they aren't `0.0.0.0` and 8080 |

  A pinned tag from before 0.36.0 doesn't carry: the stack file needs
  0.36.0 or later, so the move upgrades patchbay.
- Save the `compose.override.yaml` that the check printed, next to
  `compose.yaml`, before the `docker compose config -q` step. Limits, `user:`,
  extra mounts, extra ports, extra settings of LibreNMS, and a MariaDB image
  older or newer than 10.11 go there. Compose merges the file into
  `compose.yaml`, so it survives a refresh of the stack file. Read what the
  check lists under "can't map": it says what to decide yourself.
- Paste the line that starts with `VOLS=` that the check printed for your
  file in step 2 of layout 2. The new-file check of layout 2, step 4,
  looks for names that end in `_dbdata` and `_lnms_data`. If your volumes
  have other names, run `docker volume inspect <name>` for each one that the
  check lists instead. A volume in the override is `external`, so Compose
  refuses to start without it instead of creating it.
- Host networking works for patchbay alone only, with `network_mode: host` on
  `patchbay` and `poller`. `PATCHBAY_PORT` doesn't apply: patchbay listens on
  the `--port` of your old command. The check carries only `--host` (an IP address) and `--port`
  from that command, after it checks their form, and stops the move on any other word. The
  stack file stops the move for host networking: its engines sit on an
  internal network, and the stack publishes none of their ports.
- If a service has an `env_file:`, the override gives the same path to the new
  service, and the check doesn't open the file. Keep the file where it is.
  Compose 2.20.1 needs it to exist, even when your old file marked it optional.
  A database password that lives in the database's `env_file` is no help to
  the check: put it in `.env` as `MYSQL_PASSWORD`.
- If you keep a snapshot delivery folder, the check keeps its mount on both
  patchbay services. `PATCHBAY_SNAPSHOT_DELIVER_DIR` in `data/.env` then still
  names the same path.
- If you gave an engine a `command:` or `entrypoint:` of its own, the check
  stops the move and doesn't print it, because a command can hold a password
  in any form. Carry that service's command into `compose.override.yaml` by
  hand, under the service's new name, with any secret in it as `${NAME}`
  from `.env`. Then run the check on a copy of your old file without it. The
  database options of the public stack's own file pass.
- If you run another service in the same file, the check lists it. Move it to a
  compose file of its own.
- The check stops the move for a few installs, for example one that uses MySQL
  instead of MariaDB, one whose LibreNMS uses a database outside the file, or
  one with no folder mounted at `/data`. Each message says why and what to do
  first.

## A release before 0.23

`patchbay backup` arrived in 0.23, so the backup command in layouts 1 and 2
fails on an earlier release. Stop patchbay, copy the database and the key file
that sit beside it, and start patchbay again. Use your file's name, and the
names of your two patchbay services (`docker compose -f FILE config --services`
lists them):

```sh
docker compose -f docker-compose.example.yml stop patchbay patchbay-poller
sudo sh -c 'umask 077 && mkdir -p data/before-move && cp -p data/patchbay.db* data/patchbay.key data/before-move/' \
  && echo "copied" || echo "STOP: the copy failed"
docker compose -f docker-compose.example.yml start patchbay patchbay-poller
```

The data folder belongs to uid 10001, so the copy needs `sudo`; the `start`
runs whether the copy worked or not, so that patchbay isn't left stopped. The
commands assume that `./data` is a folder, as in the earlier files.
`data/before-move/` holds the key file, so keep it private. The stack file's
first start takes its own pre-upgrade backup of a database from before the
release record, so [going back](#go-back) works as it does for any release:
this copy is the one that you restore by hand, with the services stopped, if
that backup is missing.

## Verify the move

Wait a minute for the engines, then:

```sh
docker compose ps
docker compose logs init
docker compose logs patchbay | head
```

- Every service is `Up`, and `patchbay`, `poller`, `monitor`, `monitor-db`,
  and `monitor-poller` are `healthy`. `init` has exited, and says that it
  adopted `MYSQL_PASSWORD`.
- The patchbay log does **not** say "This install has no password yet" and
  prints no setup code. If it does, the new file mounted an empty data folder.
  Stop here, run `docker compose down`, and [go back](#go-back). Then check
  the `PATCHBAY_DATA` line.
- When the move upgraded patchbay, `sudo ls data/backups` lists the
  `pre-upgrade-<old>-to-<new>-<time>.db` that the first start wrote. It is
  the way back to the release that you had.
- Open `http://<this host>:<port>/ops`. Your sign-in mode is the one you had, the
  sources report `[ok]` after the first poll, and **Ops** shows the stack file's
  revision. On the first start after an upgrade, **Ops** also lists what to review.
- For the public stack, check that LibreNMS and Oxidized kept their data:

  ```sh
  docker compose exec -T monitor-db sh -c \
    'exec mariadb -ulibrenms -p"$(cat /run/patchbay/engine/db-password)" librenms -e "select count(*) from devices"'
  docker compose exec config-backup ls /home/oxidized/.config/oxidized
  ```

  The count is the number of devices that you had, and the listing shows your
  `config`, `router.db`, and `repo`.

Keep `MYSQL_PASSWORD` in `.env` until you're sure that you won't go back: the
old file needs it. Keep the copies that you made too.

## What changes for you

- **Ports.** Only patchbay publishes a port. LibreNMS on 8000 and Oxidized on
  8888 are no longer published. patchbay reaches both on the Compose network.
  To open the LibreNMS or Oxidized UI from the host while you work, start the
  `debug-proxy` service, which publishes both on `127.0.0.1` behind a
  password, as [Finish the setup](deployment.md#finish-the-setup) describes.
- **Service names.** A script that names a service needs the new name:

  | Service today | Service in the stack file |
  |---|---|
  | `patchbay` | `patchbay` |
  | `patchbay-poller` | `poller` |
  | `librenms` | `monitor` |
  | `dispatcher` | `monitor-poller` |
  | `db` | `monitor-db` |
  | `redis` | `monitor-cache` |
  | `oxidized` | `config-backup` |

  The names `librenms` and `oxidized` still resolve on the network, so a saved
  address such as `http://librenms:8000` keeps working.
- **The files.** `compose.yaml` is a release asset that you never edit. Local
  values go in `.env`, and local changes go in `compose.override.yaml`.
- **Images.** The engines run from `patchbay-monitor` and
  `patchbay-config-backup`, which carry the versions that CI tested with the
  release, and which move together with `docker compose pull`.
- **Restarts.** Every service restarts `unless-stopped`, so a service that you
  stop stays stopped.
- **Old files.** Delete `docker-compose.stack.yml` or
  `docker-compose.example.yml` only after you're sure you won't go back.

## Go back

The move doesn't delete anything, so going back needs no restore, unless the
move changed LibreNMS's database. Run these from the same directory:

```sh
docker compose --profile debug down
mv compose.yaml compose.yaml.off
[ ! -e compose.override.yaml ] || mv compose.override.yaml compose.override.yaml.off
docker compose -f docker-compose.stack.yml up -d
```

For patchbay alone, use `-f docker-compose.example.yml`. `--profile debug`
also removes the debug proxy, if you started it, which holds ports 8000 and
8888. Moving `compose.yaml` aside keeps a plain `docker compose` from reading
it. `down` removes the new containers and keeps the volumes. The old file finds
`./data`, `./oxidized`, `dbdata`, and `lnms_data` where they were. The volumes
that only the stack file uses (`requests`, `link`, `engine-secrets`, and
`share`) stay unused. Remove them with `docker volume rm` when you no longer
need them. Everything that you changed since the move is still there. The old
file's `latest` tag is now the newer release, which the old file can run.

Two cases need more, and each replaces the commands above:

- **patchbay moved to a newer release,** and you want the release that you had.
  The first start of the new release backed up the database, as
  [the automatic backup](deployment.md#the-automatic-backup) describes, in
  `data/backups/pre-upgrade-<old>-to-<new>-<time>.db`. Restoring it discards
  what patchbay wrote since the move. Restore it with the stack file, before
  you set the file aside, so that the restore runs on the newer image and
  keeps your current sign-in state:

  ```sh
  docker compose stop patchbay poller
  (
    set -e
    docker compose run --rm --no-deps patchbay patchbay restore --pre-upgrade
    docker compose --profile debug down
    mv compose.yaml compose.yaml.off
    [ ! -e compose.override.yaml ] || mv compose.override.yaml compose.override.yaml.off
  )
  [ $? -eq 0 ] || echo "STOP: fix the error above"
  ```

  The restore prints the backup that it restored, and the two releases.
  [Restore](deployment.md#restore) has the details. Then set the earlier tag
  on both patchbay images in the old file. `latest` now names the newer
  release, which would migrate the restored database again. For example, to
  go back to 0.35.0 (for `docker-compose.example.yml`, use its name in both
  commands):

  ```sh
  sed -i.bak 's#ghcr.io/dsmorgan/patchbay:latest#ghcr.io/dsmorgan/patchbay:0.35.0#' docker-compose.stack.yml
  docker compose -f docker-compose.stack.yml up -d
  ```

  If the move also migrated LibreNMS, run the next case's block between the
  `sed` and the `up -d`, without the block's own `up -d` line.
- **The move migrated LibreNMS to a newer version,** and the old image can't
  open the database. Put the copies back. This removes everything that
  LibreNMS wrote since the move. The block puts back only LibreNMS's data,
  `VOLS` and `FOLDERS`, and keeps Oxidized's, with the configs that it
  fetched since the move. Each copy is read through before its volume or
  folder is emptied, so a missing or damaged copy leaves it as it is. Paste
  the line from step 2 of layout 2 again if this is a new shell, run
  `sudo -v` on its own, then paste the block:

  ```sh
  docker compose --profile debug down
  [ ! -e compose.yaml ] || mv compose.yaml compose.yaml.off
  [ ! -e compose.override.yaml ] || mv compose.override.yaml compose.override.yaml.off
  (
    set -e
    [ -n "${OX_FOLDERS+x}" ] || { echo "paste the whole VOLS= line that the check printed"; exit 1; }
    for v in $VOLS; do
      docker volume inspect "$v" > /dev/null
      docker run --rm -v "$v":/v -v "$PWD":/b:ro,z debian:12-slim sh -c \
        "tar tzf /b/volume-$v-before-move.tgz > /dev/null && find /v -mindepth 1 -delete && tar xzf /b/volume-$v-before-move.tgz -C /v"
      echo "restored $v"
    done
    for f in $FOLDERS; do
      n="folder-$(printf '%s' "$f" | tr / %)-before-move.tgz"
      sudo tar tzf "$n" > /dev/null
      sudo find "$f" -mindepth 1 -delete
      sudo tar xzf "$n" -C "$(dirname "$f")"
      echo "restored $f"
    done
    docker compose -f docker-compose.stack.yml up -d
  )
  [ $? -eq 0 ] || echo "STOP: fix the error above"
  ```

  `librenms-before-move.sql.gz` is the same data as a dump. Use it to load into
  a database of your own.

Before 1.0, patchbay rolls forward only, and the way back above is the one
that exists. See [Go back](plan/install-lifecycle.md#go-back).

## Optional: move a folder into a named volume

The stack file keeps data in named volumes when `.env` doesn't name a folder.
You don't have to change: a folder keeps working, and it's easy to back up with
the tools that you already have. If you want a volume, the move is a copy. Make
the copy while nothing writes, and keep the folder until you've checked the
result, which is also your way back.

```sh
docker compose stop patchbay poller config-backup
(
  set -e
  DATA=$(sed -n 's/^PATCHBAY_DATA=//p' .env)
  CONFIGS=$(sed -n 's/^PATCHBAY_CONFIGS=//p' .env)
  [ -n "$DATA" ] && [ -n "$CONFIGS" ] || { echo ".env names no folder"; exit 1; }
  DATA=$(cd "$DATA" && pwd -P)
  CONFIGS=$(cd "$CONFIGS" && pwd -P)
  env PATCHBAY_DATA= PATCHBAY_CONFIGS= docker compose up --no-start patchbay config-backup
  env PATCHBAY_DATA= PATCHBAY_CONFIGS= docker compose run --rm --no-deps --entrypoint sh \
    -v "$DATA":/from:ro,z patchbay -c \
    '[ -f /from/patchbay.db ] && [ -z "$(ls -A /data)" ] && cp -a /from/. /data/'
  env PATCHBAY_DATA= PATCHBAY_CONFIGS= docker compose run --rm --no-deps --user root \
    --entrypoint sh -v "$CONFIGS":/from:ro,z config-backup -c \
    '[ -e /from/config ] && cp -a /from/. /home/oxidized/.config/oxidized/'
  cp -p .env .env.before-volumes
  grep -v '^PATCHBAY_DATA=\|^PATCHBAY_CONFIGS=' .env.before-volumes > .env
)
if [ $? -eq 0 ]; then docker compose up -d; else echo "STOP: fix the error above. .env still names the folders"; fi
```

The `z` in `ro,z` relabels each folder for the container on a host
with SELinux, and does nothing elsewhere. The block reads the folders from
`.env`, and copies into the stack file's own volumes: an empty `PATCHBAY_DATA` in the environment makes Compose use
the `data` volume, whatever `.env` says. On a host where Docker needs `sudo`,
put `sudo` in front of `env`, not after it: `sudo` drops the variables that
come before it. It copies patchbay's folder only if it
holds `patchbay.db` and the volume is empty, and it changes `.env` only
after both copies, so a failed copy leaves `.env` naming the folders, and
nothing starts on an empty volume. Keep `.env.before-volumes`: it is the
`.env` that names the folders. To run the block again after a failed copy,
first remove the volumes that it filled, and only those:
`docker volume rm <project>_data <project>_configs`. The first copy runs as
the image's user (uid 10001), which owns the folder in a standard install. If
you set `user:` on the patchbay services, add the same `--user` to it. If you
want only one of the two in a volume, adapt the block to copy only that one,
and remove only its line from `.env`.

Back up from then on with `docker compose cp`, as
[Back up](deployment.md#back-up) describes. To go back to the folders, first
copy the volumes back into them, as the block above copies the other way, or
you lose what patchbay and Oxidized wrote since. Then put
`.env.before-volumes` back as `.env`.

## If something goes wrong

- **The patchbay log shows a setup code.** The new file mounted an empty data
  folder: `PATCHBAY_DATA` is missing or points to the wrong place. Run
  `docker compose down`, fix `.env`, and start again. Your database wasn't
  touched.
- **`monitor` doesn't become healthy, and LibreNMS says that it can't
  connect to the database.** `monitor-db` is healthy. The password in `.env` isn't the one that the database accepts.
  `docker compose logs init` says which password `init` used. Set the right one as
  `MYSQL_PASSWORD` in `.env`, then run `docker compose down`, remove the
  `engine-secrets` volume (`docker volume rm <project>_engine-secrets`), and
  `docker compose up -d`.
- **`docker compose up` creates new empty volumes.** The project name differs
  from the old one. `docker volume ls` shows both. Run `docker compose down`,
  which keeps every volume. `docker compose ls -a` and
  `docker volume ls --filter label=com.docker.compose.project=<new name>` show
  the new project and only its volumes: remove those, never one with the old
  prefix. Then set `COMPOSE_PROJECT_NAME=<old name>` in `.env`, and start
  again.
- **Compose refuses the file.** The stack file needs Compose 2.20.1. Check
  `docker compose version`.
