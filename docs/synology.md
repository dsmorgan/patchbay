# Run patchbay on a Synology NAS

[Install patchbay](install.md) as on any other host, with the differences on this page. You need
Container Manager, and an administrator account that can sign in with SSH.

## Make the folder

On DSM, `docker` needs `sudo`. So does a new folder at the top of a volume, and DSM can then close
the folder to your own account. Make the folder yours before you download anything. If your volume
isn't `volume1`, use its name:

```sh
sudo mkdir /volume1/patchbay
sudo chown "$(id -un)" /volume1/patchbay
sudo chmod 700 /volume1/patchbay
cd /volume1/patchbay
```

Then follow [Install with Docker Compose](install.md#install-with-docker-compose), with two
differences:

- Skip `mkdir patchbay && cd patchbay`, because you're already in the folder.
- Put `sudo` in front of each `docker` command, there and on the other pages.

A file that you copy out of a container with `sudo docker compose cp` can belong to root. To open or
edit it, make it yours: `sudo chown "$(id -un)" patchbay.env`, with the name of your file.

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

1. Apply it. If Compose says that a service has neither an image nor a build context, your
   `compose.yaml` doesn't have that service: delete it from the override file.

   ```sh
   sudo docker compose up -d
   ```

With this file, containers that you stop with `docker compose stop` also start again when the NAS
restarts. To keep patchbay stopped, run `sudo docker compose down`, which keeps all data.

## Limit memory and CPU

To leave room for the NAS's other work, set limits in the same file, under the service's existing
entry. For example:

```yaml
services:
  poller:
    restart: always
    mem_limit: 768m
    cpu_shares: 256
```

`cpu_shares` only matters while the CPU is busy. The default is 1024, and a lower number gives way to
the other containers. Some NAS kernels refuse a fixed limit with `cpus`.
