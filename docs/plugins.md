# Install a plugin

A plugin adds a data source that patchbay doesn't have. It comes as a wheel, a `.whl` file.
patchbay installs the wheels in a folder each time it starts, with no network access.

> **A plugin is trusted code.** It runs inside patchbay, and can read the database, the key file,
> and the credentials of all your sources. Install one only if you trust its author.

These steps are for Docker. With Podman, build the wheel and mount the folder as
[Podman](podman.md) says, and follow this page for the rest.

## Install it

1. Make a folder beside `compose.yaml`:

   ```sh
   mkdir -p plugins
   ```

1. Put the plugin's wheel in the folder. If the author doesn't publish one, build it from the
   plugin's source code, with `my-plugin` replaced by its folder:

   ```sh
   docker run --rm --user "$(id -u):$(id -g)" \
     -v "$PWD/my-plugin:/src:ro" -v "$PWD/plugins:/out" \
     --entrypoint sh ghcr.io/dsmorgan/patchbay:latest \
     -c 'cp -R /src /tmp/src && uv build --no-cache --wheel -o /out /tmp/src'
   ```

1. If the plugin needs a library that patchbay doesn't have, put that library's wheel in the folder
   too.

1. Mount the folder in both services. Add this to `compose.override.yaml`:

   ```yaml
   services:
     patchbay:
       volumes:
         - ./plugins:/plugins:ro
     poller:
       volumes:
         - ./plugins:/plugins:ro
   ```

1. Apply the change. `docker compose restart` wouldn't mount the folder:

   ```sh
   docker compose up -d
   ```

1. Check that both services installed the plugin:

   ```sh
   docker compose logs patchbay poller | grep installed
   ```

   Each service has a line with `installed`, the plugin's name, and its version.

## Set it up

Open **Settings** > **Sources**. The plugin has a row that says whether it loaded, and if not, why.

- **loaded (not set up):** select **Add a source**, and choose the plugin. While sign-in is off,
  [import its settings](settings-file.md#plugins) instead.
- **loaded and polled:** there's nothing to do. A plugin that needs no settings starts by itself.
- **loaded (not configured, so not polled):** the plugin takes its settings in its own way, such as
  from [environment variables](environment.md). Its README says how.

If you later change any setting of the plugin, enter its credential again.

## If it isn't there

**Settings** > **Sources** lists the files that patchbay didn't install, with the reason. The other
plugins still work.

If the tab shows no row and no reason, patchbay found no wheel. Check that the wheel is in the folder,
that `compose.override.yaml` mounts the folder in both services, and that you ran
`docker compose up -d`. If the plugin has a row but patchbay never polls it, check the poller's
mount and log.

After you correct a file, run:

```sh
docker compose restart patchbay poller
```

| Reason | What to do |
|---|---|
| The file name isn't a wheel file name | Give the file its original name. A browser may have added ` (1)` |
| It's a source archive | Build a wheel from it, as in [Install it](#install-it) |
| A library is missing | Put the library's wheel in the folder |
| It needs another version of a library than another plugin does | Remove one of the two, or ask the author |
| It isn't for this machine or its Python version | Ignore it if the plugin loaded. Otherwise, get the wheel for your machine |
| patchbay can't read the wheel | Download or build it again |
| The time limit passed | Run the same command. If it happens again, remove wheels that you don't need |

`docker compose logs patchbay poller` has the full message.

If you run the container with a read-only root filesystem, mount a tmpfs at `/tmp` and one at
`/var/lib/patchbay`, which the install writes to.

## Update or remove a plugin

- **Update the plugin:** replace its wheel, and run `docker compose restart patchbay poller`.
- **Update patchbay:** [upgrade](upgrade.md) as usual. patchbay installs the wheels again.
- **Remove the plugin:** delete its wheel, and run the same command. What it reported ages out. Its
  settings and its encrypted credential stay on **Settings** until you select **Delete**.

If a new patchbay has the same source built in, delete the plugin's entry on **Settings**, and add the
source there with its credential.

## Build an image instead

You can also put the plugin in an image of your own, which you then build again at every upgrade. Save
this as `plugins/Dockerfile`, with your plugin and its version in the last `RUN` line:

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

For a plugin that isn't on PyPI, add `COPY my-plugin /tmp/my-plugin` above that line, and install
`/tmp/my-plugin`. Use this `compose.override.yaml`:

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

**Keep `pull_policy: never`.** Without it, Docker looks for an image with that name on Docker Hub, where
anyone could publish one.

Build and start it now, and again at every upgrade:

```sh
docker compose pull && docker compose build --pull && docker compose up -d
```

## Write your own

See [Writing a collector](collectors.md), and copy the
[starter plugin](../examples/starter-plugin/README.md).
