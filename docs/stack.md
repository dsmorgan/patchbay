# The stack file

`compose.yaml` runs patchbay and its engines. Don't edit it, because an upgrade can replace it.
Put your own values in `.env`, and your own changes in `compose.override.yaml`. Both survive.

This page is for Docker Compose. For Podman, see [Local changes](podman.md#local-changes).

## Services

| Service | What it runs |
|---|---|
| `patchbay` | The web UI, and the only service that publishes a port |
| `poller` | patchbay's poller, which reads every source |
| `init` | Runs once at each start, and exits |
| `monitor` | The monitoring engine, LibreNMS |
| `monitor-poller` | LibreNMS's poller |
| `monitor-db`, `monitor-cache` | LibreNMS's database and cache |
| `config-backup` | The config backup engine, Oxidized |
| `debug-proxy` | Off. Opens the LibreNMS UI while you [troubleshoot](troubleshoot.md#open-the-librenms-ui) |

`compose.app.yaml` has only `patchbay` and `poller`.

In 1.x, the services, volumes, and `.env` keys keep their names and meaning. A minor release can add
some. The same goes for the Podman units.

patchbay finds the two engines by itself, so you add no data source for them. If you add a
LibreNMS of your own on **Settings > Sources**, patchbay reads that one in place of the stack's.
The same goes for Oxidized. See [Use your own LibreNMS and Oxidized](own-engines.md).

**Ops** can give LibreNMS a new API token and database password: open **Details** on the monitoring engine's card,
and follow the steps there.

For what each volume holds, see [Files, volumes, and permissions](files.md).

## Set values in .env

Create `.env` beside `compose.yaml`, with only the keys that you change. Then run
`docker compose up -d`: a restart alone doesn't apply a change to this file or to a compose file.

| Key | Default | What it sets |
|---|---|---|
| `PATCHBAY_VERSION` | `1` | patchbay's release, such as `1.0.0`. `1` is the newest 1.x |
| `PATCHBAY_ENGINES` | `1` | The engines' release. Set it to the same release as `PATCHBAY_VERSION` |
| `PATCHBAY_PORT` | `8113` | The host port of the web UI |
| `PATCHBAY_BIND` | `0.0.0.0` | The host address that the port listens on: `127.0.0.1` behind a reverse proxy on this host, or `::` for IPv6 |
| `TZ` | `UTC` | The time zone of every container, such as `America/New_York` |
| `PATCHBAY_DATA` | A volume | A folder on the host for patchbay's data |
| `PATCHBAY_CONFIGS` | A volume | A folder for the config backup engine's files |
| `PATCHBAY_SHARE` | A volume | A folder for the snapshot copies that leave the host |

The last three need more than the key. If you only set `PATCHBAY_DATA` on an install that has
data, patchbay starts empty: [copy the volume first](files.md#move-a-volume-to-a-folder).

To keep an existing LibreNMS database, set `MYSQL_PASSWORD` to its password before the first
start. A new install doesn't need it.

## Edit patchbay's env file

Most settings are on the **Settings** page. A few, such as `PATCHBAY_ALLOWED_HOSTS`, are only
[environment variables](environment.md). They go in patchbay's own env file, `/data/.env` in the
container. It isn't the `.env` beside `compose.yaml`, and the two never share keys.

1. If you have an env file already, copy it out:

   ```sh
   docker compose cp patchbay:/data/.env ./patchbay.env
   ```

   If not, create an empty `patchbay.env`. The
   [example file](https://github.com/dsmorgan/patchbay/blob/main/.env.example) shows what can go
   in it.

1. Edit `patchbay.env`, with one `NAME=value` on each line.

1. Put it in, and restart both services:

   ```sh
   docker compose run --rm --no-deps -T --entrypoint sh patchbay \
     -c 'umask 077; cat > /data/.env' < patchbay.env
   docker compose restart patchbay poller
   ```

1. Open **Ops > Env file**, and check that it shows your value. It doesn't show secrets or the sign-in
   provider's variables. If your value isn't there, look for a typo in the name, because patchbay says nothing
   about a name that it doesn't know. A variable that `compose.override.yaml` sets also wins over
   this file.

1. Delete your `patchbay.env`, because it can hold credentials.

This also works when `PATCHBAY_DATA` names a folder. With Podman, copy the file out and in as
[Files, volumes, and permissions](files.md#copy-a-file-out) shows, and run `systemctl --user restart patchbay`.

## Change a service

Compose merges `compose.override.yaml` into `compose.yaml` when both are in the same folder. For
example, to limit the poller's memory:

```yaml
services:
  poller:
    mem_limit: 512m
```

Then run `docker compose up -d`. For a Synology NAS, there's
[a ready-made file](synology.md#start-again-after-a-dsm-update), and
[another](troubleshoot.md#operation-not-permitted-with-docker-from-the-snap-store)
for Docker from Ubuntu's snap store.

Name each service only once in the file. If the example that you follow has a service that's
already there, add its keys to the existing entry. If that entry is one line, such as
`patchbay: *plugins`, write it like this first:

```yaml
services:
  patchbay:
    <<: *plugins
    environment:
      PATCHBAY_TLS: direct
```

## Stop or remove patchbay

- **To stop everything and keep all data,** run `docker compose down`. `docker compose up -d`
  starts it again.

  A stop can take up to a minute while a poll finishes. If you opened the
  [LibreNMS UI](troubleshoot.md#open-the-librenms-ui), close it first.

- **To delete everything,** run `docker compose down -v`.

  > **This deletes the volumes, and nothing brings them back:** patchbay's database and its key
  > file, the backups in that volume, your switches' config history, and LibreNMS's graphs.
  > First, [copy what you want to keep](backup.md) off the host.

  A folder that `.env` names, such as `PATCHBAY_DATA=./data`, stays until you delete it.
