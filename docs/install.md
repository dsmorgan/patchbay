# Install patchbay

This page installs patchbay with Docker Compose and sets the first password. With
Podman, follow [Run patchbay with Podman](podman.md) instead.

## Before you start

You need:

- Docker Engine 24.0 or later, and Docker Compose 2.20.1 or later. Check with
  `docker version` and `docker compose version`. On a Synology NAS, Container Manager
  installs both, and [a few steps differ](synology.md).
- On Ubuntu, Docker from Docker's own packages. If `snap list docker` shows a version, you have
  the snap, which needs [one more file](troubleshoot.md#operation-not-permitted-with-docker-from-the-snap-store)
  before you start patchbay.
- An amd64 or arm64 host, with about 3 GB of free disk for the images.
- For the setup: a switch with read-only SNMP, or a UniFi controller.
  [Finish the setup](setup.md) lists what to have ready.

If you can, choose a host that doesn't depend on the network that it monitors. You need
the map most when that network is down.

## Install with Docker Compose

1. Choose a stack file:

   - **`compose.yaml`** runs patchbay with LibreNMS for monitoring and Oxidized for config
     backups. Choose it if you start from nothing.
   - **`compose.app.yaml`** runs patchbay alone, for
     [a LibreNMS and Oxidized that you already run](own-engines.md).

1. Make a folder, and download the file. For `compose.yaml`:

   ```sh
   mkdir patchbay && cd patchbay
   curl -fsSLO https://github.com/dsmorgan/patchbay/releases/latest/download/compose.yaml
   ```

   For `compose.app.yaml`, save it under the name `compose.yaml`, so that every other
   command stays the same:

   ```sh
   mkdir patchbay && cd patchbay
   curl -fsSL -o compose.yaml https://github.com/dsmorgan/patchbay/releases/latest/download/compose.app.yaml
   ```

1. If you want another port or time zone, set it in a `.env` file beside `compose.yaml`
   before you start. The defaults are port 8113 and UTC:

   ```sh
   PATCHBAY_PORT=8113
   TZ=America/New_York
   ```

   [The stack file](stack.md) lists the other keys.

1. Start it, and read the log:

   ```sh
   docker compose up -d
   docker compose logs patchbay
   ```

   The log shows an address and a setup code. Yours differ from this sample:

   ```text
   This install has no password yet.
   Open http://<this host>:8113/setup and enter the setup code 4F7K-92QM
   ```

You don't need `sudo`, `chown`, or an env file. On a Synology NAS, [you need `sudo` and
`chown`](synology.md).

## Set the first password

1. Open the address from the log. Use the name or IP address of the host in place of
   `<this host>`. If you set `PATCHBAY_PORT`, use that port.
1. Enter the setup code, and a password of at least 8 characters.

Sign-in is on from then, and your browser goes on to the setup screens:
[finish the setup](setup.md).

Until you set a password, patchbay serves only this page. To move an install to this host
instead, choose [**Restore from a backup**](backup.md#move-to-a-new-host) there.

## If you can't open the setup page or use the code

- **Use the last code in the log.** Each start makes a new code, and ends the one before it.
- **To set the password without a code,** run this on the host:

  ```sh
  docker compose exec patchbay patchbay access set-password
  ```

- **If the page doesn't open,** run `docker compose ps`, which shows the port and whether patchbay runs. Then
  check the firewall of the host.
- **If the log shows no code,** the install already has a password, or a variable sets how
  you sign in. See [Sign-in and passwords](sign-in.md).

## What to do next

- [Finish the setup](setup.md), and save the key file at the end of it.
- [Use HTTPS](https.md). Until then, anyone who can watch your network traffic can read
  your password.
- Learn how to [back up](backup.md), [upgrade](upgrade.md), and
  [remove](stack.md#stop-or-remove-patchbay) the install.
