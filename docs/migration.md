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
  A hand-written `config` keeps working.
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
- **On a host where Docker needs `sudo`,** such as a Synology NAS, put `sudo`
  in front of every `docker` command below, including both sides of a `|`.
  `sudo` drops the variables of your shell, so keep settings such as
  `COMPOSE_PROJECT_NAME` in `.env`, where Compose reads them.
- **Plan for a few minutes of downtime.** Monitoring stops while the services
  are down. Nothing on your network changes: patchbay never writes to a
  device.

## Check your install

Move aside any file that Compose reads on its own and that isn't the one you
check: a `docker-compose.override.yml` beside the old file is merged into the
new stack file too, and a leftover one that names the old services breaks it.
If you start your install with a plain `docker compose up`, run the check's
first command without `-f`, so that it reads the override too.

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
every `-f`, and `-p` if you use one, so that the check sees the project name
that your volumes carry. `--dir "$PWD"` lets the check print `./data` instead
of an absolute path, and tells it which project name the stack file gets in
this directory. The command exits 0 when it finds nothing to stop the move, 1 when it
does, and 2 when it can't read the input. It prints:

- **The layout:** patchbay alone, the public stack, or either of them
  customized, with what differs.
- **The `.env` lines** to add. When your volumes carry a project name that
  isn't the directory's, the first line is `COMPOSE_PROJECT_NAME`.
- **A `compose.override.yaml`**, when your file sets something that the stack
  file doesn't cover: a limit, a user, an extra mount, an extra port, or a
  setting of LibreNMS's.
- **The volumes** that the move must reuse. Check that `docker volume ls`
  lists each one.
- **What changes**, **what the check can't map**, and **what must stop you**.

Fix every item under "Stop" before you move. The check never prints a password
or a token. For a setting whose name looks like a secret, the override reads
the value from `.env`, and the check tells you to add it there.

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

1. Download the file as `compose.yaml`, and add the lines that the check
   printed. The `printf` starts with a newline, in case `.env` doesn't end
   with one:

   ```sh
   [ ! -e compose.yaml ] || { echo "compose.yaml exists: rename it first"; false; }
   curl -fsSL -o compose.yaml https://github.com/dsmorgan/patchbay/releases/latest/download/compose.app.yaml
   printf '\nPATCHBAY_DATA=./data\n' >> .env
   ```

   If the check printed a `compose.override.yaml`, save it beside
   `compose.yaml`.

1. Look at what Compose now reads, pull the new images, then move. `config`
   fails on a mistake in the override, and `pull` on a tag that doesn't exist,
   before anything stops. The pull matters: without it, Compose starts the
   `latest` image that is already on the host, which is your old release:

   ```sh
   docker compose config -q
   docker compose pull
   docker compose -f docker-compose.example.yml down    # removes containers and networks, keeps ./data
   docker compose up -d
   ```

1. [Verify the move](#verify-the-move).

## Layout 2: the public stack

You run `docker-compose.stack.yml`. The move needs `compose.yaml`, which runs
the same services under role names, on engine images that the project
publishes.

1. Run the [check](#check-your-install) with `-f docker-compose.stack.yml`.
   For an unmodified file it prints `PATCHBAY_DATA=./data` and
   `PATCHBAY_CONFIGS=./oxidized`, and lists `<project>_dbdata` and
   `<project>_lnms_data`. If your volumes carry a project name that isn't this
   directory's, it also prints `COMPOSE_PROJECT_NAME`: add that line to `.env`
   now, before the checks of the next step.

1. Confirm the three things that the move depends on:

   ```sh
   # 1. The monitoring database's password is in .env. init adopts it once.
   grep -q '^MYSQL_PASSWORD=.' .env && echo "password found" || echo "STOP: put MYSQL_PASSWORD in .env"

   # 2. The volumes that the move reuses exist. This fails if either is missing.
   VOLS=$(docker compose -f docker-compose.stack.yml config --format json \
     | grep -oE '"name": "[^"]+_(dbdata|lnms_data)"' | cut -d'"' -f4)
   echo $VOLS
   docker volume inspect $VOLS > /dev/null && echo "both volumes exist"

   # 3. LibreNMS isn't newer than the one in patchbay-monitor.
   docker compose -f docker-compose.stack.yml exec -T librenms /opt/librenms/lnms --version
   docker run --pull always --rm --entrypoint /opt/librenms/lnms \
     ghcr.io/dsmorgan/patchbay-monitor:latest --version
   ```

   - **Without `MYSQL_PASSWORD`,** `init` makes a new password that the
     existing database doesn't accept. The database is untouched, and LibreNMS
     can't sign in until you set the right one.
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
   ```

   Also copy `data/patchbay.key` somewhere else, as
   [Back up the key file](deployment.md#back-up-the-key-file) describes.

1. Download the stack file, and add the lines that the check printed. The
   `printf` starts with a newline, in case `.env` doesn't end with one. A
   customized install adds more lines, and saves the override:

   ```sh
   [ ! -e compose.yaml ] || { echo "compose.yaml exists: rename it first"; false; }
   curl -fsSLO https://github.com/dsmorgan/patchbay/releases/latest/download/compose.yaml
   printf '\nPATCHBAY_DATA=./data\nPATCHBAY_CONFIGS=./oxidized\n' >> .env
   docker compose config -q
   docker volume inspect $(docker compose config --format json \
     | grep -oE '"name": "[^"]+_(dbdata|lnms_data)"' | cut -d'"' -f4) > /dev/null && echo "the new file reuses both volumes"
   docker compose pull
   ```

   The `docker volume inspect` command fails when the new file would use
   volumes that don't exist, which Compose would create empty. Don't go on
   until it says that the new file reuses both. The pull fetches the images
   while the old stack still runs. Without it, Compose starts the `latest`
   patchbay image that is already on the host, which is your old release, and
   that release has no `init`.

1. Stop the old stack and copy the volumes while nothing writes to them. This
   is the cold copy that the way back uses if the move migrated LibreNMS. The
   stop waits up to two minutes for MariaDB to shut down cleanly. Each copy is
   written and read back in a container, as root, with mode 600:

   ```sh
   umask 077
   VOLS=$(docker compose -f docker-compose.stack.yml config --format json \
     | grep -oE '"name": "[^"]+_(dbdata|lnms_data)"' | cut -d'"' -f4)
   docker compose -f docker-compose.stack.yml down -t 120    # removes containers and networks, keeps volumes and folders
   [ -n "$VOLS" ] || echo "STOP: no volumes to copy"
   for v in $VOLS; do
     docker run --rm -v $v:/v:ro -v "$PWD":/b alpine:3 sh -c \
       "umask 077 && tar czf /b/$v-before-move.tgz -C /v . && tar tzf /b/$v-before-move.tgz > /dev/null" \
       && echo "copied $v" || echo "STOP: the copy of $v failed"
   done
   sudo tar czf oxidized-before-move.tgz oxidized      # Oxidized owns the folder, so you need sudo
   ```

   Don't go on unless it says `copied` for both volumes.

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

  A pinned tag from before 0.36.0 doesn't carry: the stack file needs
  0.36.0 or later, so the move upgrades patchbay.
- Save the `compose.override.yaml` that the check printed, next to
  `compose.yaml`, before the `docker compose config -q` step. Limits, `user:`,
  extra mounts, extra ports, extra settings of LibreNMS, and a MariaDB image
  older or newer than 10.11 go there. Compose merges the file into
  `compose.yaml`, so it survives a refresh of the stack file. Read what the
  check lists under "can't map": it says what to decide yourself.
- The volume checks of layout 2 look for names that end in `_dbdata` and
  `_lnms_data`. If the check lists volumes with other names, run
  `docker volume inspect <name>` for each one that it lists, before and after
  you add the `.env` lines and the override. A volume in the override is
  `external`, so Compose refuses to start without it instead of creating it.
- If you keep a snapshot delivery folder, the check keeps its mount on both
  patchbay services. `PATCHBAY_SNAPSHOT_DELIVER_DIR` in `data/.env` then still
  names the same path.
- If you run another service in the same file, the check lists it. Move it to a
  compose file of its own.
- The check stops the move for a few installs, for example one that uses MySQL
  instead of MariaDB, one whose LibreNMS uses a database outside the file, or
  one with no folder mounted at `/data`. Each message says why and what to do
  first.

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
  To open the LibreNMS UI from the host while you work, see
  [Finish the setup](deployment.md#finish-the-setup).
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
docker compose down
mv compose.yaml compose.yaml.off          # so that a plain `docker compose` doesn't read it
docker compose -f docker-compose.stack.yml up -d     # or -f docker-compose.example.yml
```

`down` removes the new containers and keeps the volumes. The old file finds
`./data`, `./oxidized`, `dbdata`, and `lnms_data` where they were. The volumes
that only the stack file uses (`requests`, `link`, `engine-secrets`, and
`share`) stay unused. Remove them with `docker volume rm` when you no longer
need them. Everything that you changed since the move is still there.

Two cases need more, and each replaces the commands above. If both apply,
run the first case's commands up to the comment, then the second case's from
the `VOLS=` line.

- **patchbay moved to a newer release,** and you want the release that you had.
  The first start of the new release backed up the database, as
  [the automatic backup](deployment.md#the-automatic-backup) describes, in
  `data/backups/pre-upgrade-<old>-to-<new>-<time>.db`. Restore it with the
  stack file, before you set it aside, so that the restore runs on the newer
  image and keeps your current sign-in state. Then put the earlier tag on the
  `patchbay` and `patchbay-poller` images in the old file (`latest` now means
  the newer release), and start. For `docker-compose.example.yml`, use its
  name in `-f`:

  ```sh
  docker compose stop patchbay poller
  docker compose run --rm --no-deps patchbay patchbay restore --pre-upgrade \
    && docker compose down \
    && mv compose.yaml compose.yaml.off
  # set the earlier tag on both patchbay images in docker-compose.stack.yml, then:
  docker compose -f docker-compose.stack.yml up -d
  ```

  The restore prints the backup that it restored, and the two releases.
  [Restore](deployment.md#restore) has the details.
- **The move migrated LibreNMS to a newer version,** and the old image can't
  open the database. Put the copies back. This removes everything that
  LibreNMS wrote since the move:

  ```sh
  docker compose down
  mv compose.yaml compose.yaml.off          # so that a plain `docker compose` doesn't read it
  VOLS=$(docker compose -f docker-compose.stack.yml config --format json \
    | grep -oE '"name": "[^"]+_(dbdata|lnms_data)"' | cut -d'"' -f4)
  [ -n "$VOLS" ] || echo "STOP: no volumes found"
  for v in $VOLS; do
    docker run --rm -v $v:/v -v "$PWD":/b:ro alpine:3 sh -c \
      "tar tzf /b/$v-before-move.tgz > /dev/null && find /v -mindepth 1 -delete && tar xzf /b/$v-before-move.tgz -C /v" \
      && echo "restored $v" || echo "STOP: no usable copy of $v"
  done
  docker compose -f docker-compose.stack.yml up -d
  ```

  The container reads each copy through before it empties the volume, so a
  missing or damaged copy leaves the volume as it is.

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
cp -p .env .env.before-volumes && grep -v '^PATCHBAY_DATA=\|^PATCHBAY_CONFIGS=' .env.before-volumes > .env
docker compose up --no-start patchbay config-backup \
  && docker compose run --rm --no-deps --entrypoint sh -v "$PWD/data":/from:ro \
       patchbay -c 'cp -a /from/. /data/' \
  && docker compose run --rm --no-deps --user root --entrypoint sh -v "$PWD/oxidized":/from:ro \
       config-backup -c 'cp -a /from/. /home/oxidized/.config/oxidized/' \
  && docker compose up -d
```

The `&&` matters: if a copy fails, don't start the services, because a start
on an empty volume makes a new database there. Put the folders back in use
first: `mv .env.before-volumes .env`, then `docker compose up -d`. The first copy runs as the
image's user (uid 10001), which owns the folder in a standard install. If you
set `user:` on the patchbay services, add the same `--user` to it. Skip the
lines that you don't need: a folder for only one of them is fine, and then you
remove only its line from `.env`.

Back up from then on with `docker compose cp`, as
[Back up](deployment.md#back-up) describes. To go back to the folders, add the
lines to `.env` again.

## If something goes wrong

- **The patchbay log shows a setup code.** The new file mounted an empty data
  folder: `PATCHBAY_DATA` is missing or points to the wrong place. Run
  `docker compose down`, fix `.env`, and start again. Your database wasn't
  touched.
- **`monitor` or `monitor-db` doesn't become healthy, and LibreNMS says it can't
  connect.** The password in `.env` isn't the one that the database accepts.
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
