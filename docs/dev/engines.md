# The engines in the stack

How the images for LibreNMS and Oxidized differ from the upstream ones, and which files they share
with patchbay. To run the stack, see [The stack file](../stack.md). For the rotation of the engine's
token, its database password, and SNMP secrets, see [Engine credentials](credentials.md).
[ADR-0007](../adr/0007-managed-engines.md) says what patchbay may write to an engine.

## Engine images

Every release publishes two engine images, under patchbay's own tags (`X.Y.Z`, `X.Y`, `latest`, and
from 1.0.0 the major tag), for `linux/amd64` and `linux/arm64`:

| Image | Upstream image | Runs as |
|---|---|---|
| `ghcr.io/dsmorgan/patchbay-monitor` | `librenms/librenms` | `monitor` and `monitor-poller` |
| `ghcr.io/dsmorgan/patchbay-config-backup` | `oxidized/oxidized` | `config-backup` |

Each is the upstream image at the version and digest in `images/*/Dockerfile`, plus patchbay's
startup scripts. Nothing else changes, and the upstream license files stay in it. The names and tags
are stable from 1.0. `PATCHBAY_ENGINES` in `.env` sets the tag of both.

The stack file also pins MariaDB and Redis by digest. It repeats the monitoring image's health check
for its two containers, because Podman ignores the image's.

## The config backup image

### Waiting for a device

Oxidized exits when its device list is empty. So the image starts Oxidized only when `router.db`, in
Oxidized's config directory, exists, is readable, and has at least one line that isn't blank or a
comment. In a list that patchbay wrote, that line must also name a model that Oxidized has.

Until then, the container stays up, checks every 10 seconds, and logs what is wrong about every
minute. Nothing listens at its address. patchbay shows and logs this as waiting (`[wait]`), not as a
failure, except when it can't read a saved password: that's a failed poll.

The wait applies when `config` is missing, or has a `default: csv` line. With another source, such
as `http` or `sql`, the image starts Oxidized at once.

For an hour after the device list changes, **Ops** says that the first backup hasn't run yet. After
that, it warns.

### Picking up changes

A watcher (`images/config-backup/watch.sh`) checks both files every 5 seconds, so no change needs a
restart of the container, whoever wrote it:

| Change | What the watcher does |
|---|---|
| the device list changed | Oxidized reloads it |
| the config changed | Oxidized restarts |
| the list has no usable device | Oxidized stops, and starts again once there is one |

Oxidized keeps each device's last run through a reload, and would try a device that failed only at
its next hourly round. So a device whose login, model, or address changed leaves Oxidized's list for
about 20 seconds, and Oxidized then tries it at once. The config that patchbay writes sets
`retries: 0`, so each try is one login. If a run is in progress during a reload, Oxidized repeats
it.

The container has only the capabilities `CHOWN`, `DAC_OVERRIDE`, `SETUID`, and `SETGID`, and
`no-new-privileges`. Without `KILL`, the watcher signals Oxidized as Oxidized's own user.

### File permissions

At each start, the image gives Oxidized's folder to Oxidized's user, with mode 2770, so that
patchbay, which is in its group (30000), can write the device list. It also adds group read to
`config` and `router.db` if they lack it, so that patchbay can tell whether they are its own. It
changes only a regular file that Oxidized's user and group own, never through a link, and logs each
one. Before that, patchbay's poll names the file and the fix: restart the engine, or run `chmod g+r`
on the file.

### SSH host keys

Oxidized can check host keys, but not record them. So the image's `patchbay-hostkeys` service
(`hostkeys.rb`) records each device's key at first contact, in `hostkeys/` beside `config`:

| File | Holds |
|---|---|
| `known_hosts` | the recorded keys, by address, in OpenSSH's format. Oxidized's SSH library reads it (`/etc/ssh/ssh_config.d/patchbay.conf`), and so does patchbay. Mode 0640 |
| `state.json` | how each device stands, for patchbay: `recorded`, `waiting`, or `unknown_model`. `src/patchbay/host_keys.py` lists its keys. Mode 0640 |
| `router.db` | the devices of patchbay's list whose key is recorded, which Oxidized reads. It holds the logins, so it's mode 0400, and patchbay never reads it |

Each pass of the service reads patchbay's requests as root, then drops to the engine's user with no
capability before it touches the engine's folder. It takes `hostkeys/` only as a real folder that
the engine's user owns, and opens every file with `O_NOFOLLOW`, so a symlink there is refused.

To forget a key, patchbay writes `host-key-forget-<16 hex digits>.json` into the
`requests-config-backup` volume, one for each device, with mode 0600. It holds no secret:

| Key | Value |
|---|---|
| `format` | `1` |
| `forget` | `host-key` |
| `name`, `address` | the device |
| `keys` | the SHA-256 fingerprints to forget. The engine removes only these, so a request that it reads twice can't remove a newer key |
| `expect` | optional: the only fingerprint to accept next |
| `nonce` | 32 hex digits, which the engine lists under `forgotten` in `state.json` once it's done |
| `requested` | UTC time |

Only the config backup engine mounts that volume, apart from patchbay, and read-only. It never sees
the `requests` volume, which can hold an SNMP secret. With a stack file from before the volume,
**Settings** says to download the stack file again, and the engine keeps every key.

## The monitoring image

At every start, once LibreNMS's API answers, `patchbay-setup` (`images/monitor/setup.sh`) sets the
engine up in the background. Its log lines start with `patchbay-setup:`. It writes only the
following:

- **The discovery interval**, `service_discovery_frequency`: 3600 seconds in place of LibreNMS's
  21600, so that a new neighbor shows within the hour. A value that you saved stays. The dispatcher
  reads it only at its start, so `monitor-poller` waits up to 15 minutes for it.
- **A service account**, `patchbay`, with the description `made by the patchbay stack`. It has the
  **admin** role, so that its token can pin devices to their addresses. If another account already
  has that name, the script leaves it alone, makes no token, and logs [the manual
  command](#when-the-setup-fails). It never changes or removes another account or its token.
- **One API token** for that account. It keeps a token that works. If the engine refuses it (HTTP
  401), the script makes a new one, checks it, writes it, and then revokes the account's others. If
  it can't check the token, it keeps it until the next start.
- **The link file**, `monitor.json`.
- **Rotations** that you ask for on **Ops** and **Settings**: see [Engine
  credentials](credentials.md).

`user:add` takes a password only as an argument, so the account's random password shows in the
container's process list for about a second. Nothing stores or uses it. The script then sets it to
NULL, which no sign-in accepts. While the command runs, the script turns `password.uncompromised`
off, so that LibreNMS doesn't check that password against Have I Been Pwned, and then restores the
earlier value, even if the command fails. Passwords that people set keep the check.

### When the setup fails

To run it again without a restart:

```sh
docker compose exec monitor patchbay-setup setup
```

If the script can't work with an engine version, make a token by hand:

```sh
docker compose exec monitor sh -c 'lnms user:add -r admin -p "$(head -c 24 /dev/urandom | base64)" patchbay-manual && lnms api:token-create patchbay-manual'
```

Save the token on **Settings**, as the LibreNMS source at `http://monitor:8000`.

## Link files

Each engine tells patchbay where it is in a link file, in a volume of its own:

| | Monitoring engine | Config backup engine |
|---|---|---|
| File | `/run/patchbay/link/monitor.json` | `/run/patchbay/link-config-backup/config-backup.json` |
| Volume | `link` | `link-config-backup`, so that the engine that connects to devices never sees the monitoring token |
| `format` | `1` | `1` |
| `role` | `monitor` | `config-backup` |
| `engine` | `librenms` | `oxidized` |
| `address` | `http://monitor:8000` | `http://config-backup:8888` |
| `created` | when the engine made the token, in UTC, such as `2026-12-13T04:53:12Z` | when the file was first written |
| Only here | `account` (`patchbay`), `token_id`, and `token` (`<token_id>\|<secret>`, the one secret) | `version`: Oxidized's version. Oxidized has no authentication, so there is no token |

The engine writes the file whole and renames it into place. uid and gid 10001 own it, with mode
0400, in a folder of root and group 10001 with mode 0750. patchbay mounts both volumes read-only.

- patchbay reads the files for every poll and page, so a new token needs no restart. It never logs
  the token.
- An engine is managed only while its file is valid. **Settings** then lists it by role, with
  nothing to enter. If the file is missing, unreadable, or of another `format`, patchbay doesn't
  poll the engine, and **Settings**, **Ops**, and the log say why.
- patchbay refuses an address that isn't the stack's own engine: `monitor` or `librenms` on port
  8000, and `config-backup` or `oxidized` on port 8888. So a link file can't send the token
  elsewhere.
- A LibreNMS or Oxidized source on **Settings** takes the place of the managed engine, except an
  Oxidized source that points at the stack's own engine. No engine is polled twice.

The files' names, locations, and keys are part of the stack's layout
([ADR-0006](../adr/0006-upgrades.md#the-layout)). A minor release only adds keys, and a reader
ignores the ones that it doesn't know. Removing one, or changing its meaning, takes a new `format`
in a major release.
