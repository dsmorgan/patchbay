# Run patchbay on a Synology NAS

[Install patchbay](install.md) as on any other host, with the differences on this page. You need
Container Manager, and an administrator account that can sign in with SSH.

## Make the folder

On DSM, `docker` needs `sudo`. So does a new folder at the top of a volume, and DSM can then close
the folder to your own account. Make the folder yours before you download anything:

```sh
sudo mkdir -p /volume1/docker/patchbay
sudo chown "$(id -un)" /volume1/docker/patchbay
cd /volume1/docker/patchbay
```

Then go on with the download in [Install with Docker Compose](install.md#install-with-docker-compose),
and put `sudo` in front of each `docker` command.

## Start again after a DSM update

After a DSM update, Docker can treat the containers as if you had stopped them, and leave them down.
To start them again every time, use the optional override file:

1. If you have no `compose.override.yaml` yet, download it into the folder of your `compose.yaml`:

   ```sh
   curl -fsSL -o compose.override.yaml https://raw.githubusercontent.com/dsmorgan/patchbay/main/stack/compose.override.synology.yaml
   ```

   If you have one, this would replace it. Add `restart: always` to each service in yours instead,
   as [the file](../stack/compose.override.synology.yaml) shows.

1. If you run patchbay alone, from `compose.app.yaml`, delete every service except `patchbay` and
   `poller` from the file.

1. Apply it:

   ```sh
   sudo docker compose up -d
   ```

With this file, containers that you stop with `docker compose stop` also start again when the NAS
restarts. To keep patchbay stopped, run `sudo docker compose down`, which keeps all data.

## Limit memory and CPU

To leave room for the NAS's other work, set limits in the same file, as
[Change a service](stack.md#change-a-service) shows. Some NAS kernels refuse `cpus`. Use `cpu_shares`
there, which only matters while the CPU is busy.
