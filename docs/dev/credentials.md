# Engine credentials

How patchbay rotates the monitoring engine's API token, its database password, and the SNMP secrets
that it holds. To see what else the engines share with patchbay, see [The engines in the
stack](engines.md).

patchbay never holds the database password, joins the engines' network, or uses the Docker socket.
It writes a request file, and the engine's script (`images/monitor/setup.sh`) does the work and says
how it ended in a state file ([ADR-0007](../adr/0007-managed-engines.md)). patchbay's side is
`rotation.py` and `snmp_rotation.py`.

## Rotate the engine's credentials

You start a rotation on **Ops > Status**, in the monitoring engine's card. Its **Details** show
whether it's requested, in progress, waiting, done, or failed, and why, but never a secret. It takes
a signed-in session: with sign-in off, `PATCHBAY_OPEN_SOURCE_EDITING` doesn't allow it. The history
on **Settings** records who asked and how it ended.

### The API token

1. Within about ten seconds, the engine makes a new token, checks it, and writes it to the link
   file. The old one keeps working.
1. After a poll in which the engine answered to the new token, the poller writes the token's id to
   the acknowledgment file.
1. The engine revokes the account's other tokens.

If a LibreNMS source on **Settings** takes the place of the managed engine, the poller acknowledges
nothing. The engine then keeps the old tokens until you remove that source and a poll uses the new
one.

To run one step at once, run `docker compose exec monitor patchbay-setup rotate-token`.

### The database password

The engine's containers read this password only when they start, so the change waits for a restart:

```sh
docker compose restart monitor monitor-poller
```

With the Podman units, without `--user` for a rootful install:

```sh
systemctl --user restart patchbay-monitor patchbay-monitor-poller
```

`monitor` makes the change before LibreNMS starts:

1. It writes the new password to `db-password.next` in the `engine-secrets` volume.
1. It runs `SET PASSWORD` on its own account, and checks the password on a new connection. If that
   fails, it sets the old one back on the first connection, which it kept open.
1. It removes LibreNMS's cached config, which holds the old password.
1. It renames `db-password.next` over `db-password`.

If a stop cuts this off, the next start keeps whichever of the two files the database takes.
`monitor-poller` waits for a change that is under way, and restarts itself within 15 seconds if the
password changes while it runs. `monitor-db` needs no restart.

Back up and restore `engine-secrets` and `dbdata` together, from the same time. Don't remove
`engine-secrets` after a rotation: `init` would write a password that the database doesn't take.

### When the database refuses the password

At its start, `monitor` then logs the problem, skips its setup, and writes `monitor-db-state.json`.
**Ops** shows the commands that set the database's password to the one in `engine-secrets`. They are
the only way back, because the stack keeps no earlier password. The commands do the following:

1. Stop `monitor`, `monitor-poller`, and `monitor-db`.
1. Start a private copy of the database server on `dbdata`, in a one-off container without network
   or grant tables. It refuses to start while `monitor-db` runs.
1. Run `SET PASSWORD` for the `librenms` account. The script hashes the password inside the
   container, so no command line or log holds it.
1. Check that the password signs in, and start the stack again.

Each command runs only if the one before it worked. After a failure, the engine and its database
stay stopped: fix what it says, and run the commands again. Two cases need a change:

- **Podman, with a drop-in that changes `Image=` in `patchbay-monitor-db.container`:** put that
  image in the `podman run` command.
- **`MYSQL_PASSWORD` in `.env` when `engine-secrets` was made again:** the database then takes that
  password. Remove it from `.env`, and rotate the password once the engine is back.

### SNMP secrets

A new secret for an SNMP credential, or another credential for one device, starts on **Settings**.
The engine tries it on each device over SNMP, and changes it only if every one answers. patchbay
saves it only once the engine says `done`. To run one step at once, run
`docker compose exec monitor patchbay-setup rotate-snmp`.

## Request and state files

patchbay writes the requests into the `requests` volume, which `patchbay`, `poller`, and `monitor`
mount read-write. Each file is written whole and renamed into place, with mode 0600. The folder is
patchbay's, uid and gid 10001 with mode 0700, and the engine corrects that at each start. A new
request replaces the last one of its kind.

The engine writes the state files into the `link` volume, with the owner and mode of the [link
file](engines.md#link-files). The names and keys follow the same rules as that file's.

| File | Written by | Keys |
|---|---|---|
| `requests/monitor-token.json`, `requests/monitor-db-password.json` | patchbay, on **Ops** | `format` (1), `rotate` (the file's name without `.json`), `nonce` (32 lowercase hex digits, new each time), `requested` (UTC) |
| `requests/monitor-token-ack.json` | the poller | `format` (1), `token_id` (the token that a poll used), `acknowledged` (UTC) |
| `requests/monitor-snmp.json` | patchbay, on **Settings** | the [SNMP request](#the-snmp-request) |
| `link/monitor-token-state.json`, `link/monitor-db-password-state.json`, `link/monitor-snmp-state.json` | the engine | `format` (1), `rotate`, `nonce` (the request's), `state` (`in-progress`, `waiting`, `done`, or `failed`), `reason` (text, never a secret), `at` (UTC). For the token, also `token_id` |
| `link/monitor-db-state.json` | the engine, at a start | `format` (1), `state` (`refused`), `at` (UTC). The next start that signs in removes it |

The engine ignores a request that isn't a regular format-1 file of at most 4 KiB, or 256 KiB for
`monitor-snmp.json`, with every key in its form.

### The SNMP request

`monitor-snmp.json` has `format` (1), `rotate` (`monitor-snmp`), `nonce`, `requested`, and:

| Key | Value |
|---|---|
| `credential` | the credential's name |
| `devices` | the names of the devices that use it |
| `snmp` | `version` (`v2c` or `v3`). For v2c, `community`. For v3, `user`, `level`, and the `auth_protocol`, `auth_password`, `privacy_protocol`, and `privacy_password` that the level uses |
| `assign` | in place of `snmp`, with the same keys: the credential that the one device in `devices` gets |
| `address` | with `assign`: the IP address that the form showed. The engine refuses the change, before it sends anything, if it polls the device at another one |

It's the one request that holds a secret, so the engine is stricter with it:

- It opens the file once, without following a link, and only if patchbay's user owns it with mode
  0600. The change script gets the bytes that were checked, never the path.
- It removes a link, a pipe, another user's file, or a request that fails a check. If it can read
  the nonce, the request ends as failed.
- It refuses a request that is more than 15 minutes old.
- It removes the file once it has said how the change ended. patchbay removes it too when it records
  that.

An engine from before `assign` refuses such a request, and changes nothing.
