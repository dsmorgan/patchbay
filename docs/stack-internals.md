# Inside the stack

How patchbay migrates and restores its database, and how it works with the
engines that the stack runs. This is a reference for contributors and security
reviewers. To install and operate patchbay, see
[Deploying patchbay](deployment.md).

## How a start migrates the database

If patchbay can't write the backup, it doesn't migrate: the service logs
`[fail]` with the reason and exits with status 1. If the migration fails,
patchbay copies the backup back into the database, logs the reason, and exits
with status 1, so the database is as it was before the start. The copy goes
through SQLite, so a service of the earlier release that `docker compose up -d`
hasn't stopped yet can't damage it, but what that service wrote while the
migration ran is lost. A restart then tries the migration again, and reuses
the same backup while nothing has written to the database since. When
something does keep writing, each attempt takes a new backup, and patchbay
keeps the last three of that upgrade, or the last two `unrecorded` ones.

A migration can also be cut off: `docker compose stop` that outlasts its
grace period, the out-of-memory killer, or a power loss. Before it migrates,
patchbay writes `data/patchbay.db.migrating`, which names the backup, and it
removes the file once the migration is done. A start that finds the file puts
that backup back first, logs `[info]` that an earlier start was cut off, and
then goes on: a start of the new release migrates again, with the same backup.
What anything wrote to the half-migrated database in between is lost. To put a
backup of your own back at that point, use `patchbay restore`, which removes the
file, and don't copy one over the database. If the database records the new
release, the migration finished and only the removal of the file was cut off:
patchbay removes it, and restores nothing.

If the named backup is gone, patchbay doesn't start either: it logs `[fail]`
and leaves the database alone, for you to restore a backup of your own or to
remove the `.migrating` file and start on the database as it is.

The web service and the poller share a lock (`data/.migrate.lock`): when they
start together, one takes the backup and migrates, and the other waits, then
sees nothing to migrate and goes on. A large database on slow storage can take
longer than any fixed time, so the one that holds the lock touches it every two
seconds, and the one that waits logs `[wait]` every 30 seconds and keeps
waiting while it sees that. It exits with status 1 and changes nothing, and
Compose restarts it, if the lock goes two minutes without a touch (the holder
is hung or stopped; a holder that dies drops the lock, so that wait ends at
once) or stays held for an hour. The lock
needs a file system that supports `flock`, as a local disk does; on one that
doesn't, a start that needs the lock (an upgrade, a new database, or a
cut-off migration) logs `[fail]` and exits with status 1.

Settings that the first start seeds, and stored webhook URLs it encrypts, come
after the migration and aren't restored.

If the
record is there but damaged, patchbay treats the database as one of the running
release. It takes [the automatic backup](deployment.md#the-automatic-backup) first, in case
the database is older, then writes the record again, and says so in the log and
in the **To review** panel on **Ops**. If it can't write that backup, it logs
`[warn]` and starts anyway. A backup that you upload on the setup page gets no
such copy, because you have the file.

## What a restore does

Use one of `FILE` and `--pre-upgrade`. The command prints the file it restored,
and for a pre-upgrade backup the release that took it and the one that upgraded
the database. Before it replaces anything, it checks that the file is a patchbay
database: it opens it read-only, runs SQLite's integrity check, and looks for
the tables. It refuses, and changes nothing, while the web service, the poller,
or a `patchbay poll` has the database open, including a container that shares
the `data` folder, and it says to run `docker compose stop patchbay poller`
(`patchbay-poller` with an earlier compose file). Stop `patchbay mcp` too before
you restore: the command can't detect it. The restored database has mode 600,
the leftover `-wal`, `-shm`, and `-journal` files and `patchbay.db.migrating`
are gone, and the key file stays as it is. The command runs on a database that
the running release refuses to start on ([When patchbay
refuses](deployment.md#when-patchbay-refuses)).

What the backup says about the engines, such as why the monitoring engine
refused a device, is from before the restore, so the command clears it.
**Settings** shows those devices as not checked until the next poll. A restore on
the setup page does the same.

The restore keeps the sign-in state of the database that it replaces: the
stored password (so a restore never brings back a password that you have since
changed), the setup mode and its code, if the install is still in setup mode,
and the stored MCP token. The command says which it kept. Those rows hold the
only way in to the install, so the restore copies them in the same step as
the backup's pages, with no moment where the restored database holds the
backup's password. `PATCHBAY_PASSWORD_HASH`, `PATCHBAY_MCP_TOKEN`, and the rest
of the env file still win over both, as always. When there is no live
database, the backup's sign-in state stays. When the live database has no
password and is not in setup mode, the backup's password and setup state stay,
and the MCP token is still the live one: none if it has none. The command says
which. When the live database
can't be read, its sign-in state may be newer than the backup's, so the
command changes nothing and asks for `--with-backup-signin`. The restore
writes a copy of the backup, with the live sign-in state in it, to
`patchbay.db.restore-staging` beside the database and removes it when done
(after a kill, the next start of a service removes it), so the data directory
needs free space for one more copy of the backup. To take
the backup's password, setup state, and MCP token instead, for a backup that
you restore on a new host or over a database that can't be read, add
`--with-backup-signin`:

```sh
docker compose run --rm patchbay patchbay restore --with-backup-signin /data/patchbay-2026-01-01.db
```

The MCP token counts as sign-in state because it is the same kind of secret
in the same place, and restoring a token that you have since revoked would
open `/mcp` again.

`--pre-upgrade` picks the newest backup that the release your database
records took, so it goes back over the upgrade to that release. If you run
it a second time before anything writes to the database, it changes nothing,
and prints the command that goes back one more upgrade. A backup that patchbay
took because the release record was damaged (`unrecorded` in its name) may be
from after the upgrade. So the command prefers the backup that the upgrade to
the same release took, and prints how to restore the newer one that it passed
over. If there is only the `unrecorded` one, the command restores it, says so,
and prints the command for the backup before it, if there is one.

### A restore on the setup page

A wrong setup code has the same brake as sign-in. patchbay checks the code
before you choose the files, and again as the first part of the upload, for
example because a restart made a new code in the meantime. It keeps no byte of
the backup and says nothing about the install until the code is right. After a
wrong one, or for an upload that is too large, it sends the page that says so,
throws away at most the next 64 MiB for at most 10 seconds, so that the page
arrives, and ends the connection. If more than that is left to send, such as a
backup over 4 GiB, the connection ends early, and some browsers may show a
connection error instead of the page. If so, open `/setup` again. It waits at
most 30 seconds for the code, and an upload that sends nothing for a minute
stops. The upload goes to a private file (mode 600) in the data directory, never
to `/tmp`, and patchbay removes it when it is done, whatever the outcome. The
key file isn't written anywhere but the install's key file (`data/patchbay.key`,
or `PATCHBAY_KEY_FILE`), mode 600. patchbay never logs either one.

While it replaces the database, patchbay holds the poll lease, so no poll
runs, and the migration lock. It migrates the backup to this release first,
then copies it into the database as `patchbay restore` does.

## Engine images

The project publishes two more images with every release, under the same
tags as patchbay (`X.Y.Z`, `X.Y`, `latest`, and from 1.0.0 the major tag):

| Image | Engine today | Upstream image it adds its scripts to |
|---|---|---|
| `ghcr.io/dsmorgan/patchbay-monitor` | LibreNMS 26.12.0 | `librenms/librenms` |
| `ghcr.io/dsmorgan/patchbay-config-backup` | Oxidized 1.0.0 | `oxidized/oxidized` |

Each is the upstream image at a pinned version and digest, plus its startup
scripts (`images/` in the repository); nothing else in the upstream image
changes, and the upstream license files stay in it. Both are published for
`linux/amd64` and `linux/arm64`: both upstream images list both platforms (checked
2026-12-12), so there is no gap. The names and tags are stable from 1.0.

The stack file also pins the engines' storage, MariaDB 10.11 and Redis 7, by
digest. A later release moves the pins, and you get them when you refresh the
stack file or the Podman units. The file and the units also name the
monitoring engine's own health check for its two containers, because Podman
ignores the image's.

The config backup image waits for a usable device list before it starts
Oxidized: `router.db` in Oxidized's config directory must exist, be readable,
and have at least one line that isn't blank or a comment. In a list that
patchbay wrote, that line must also name a model that Oxidized has. Until then the
container stays up, checks every 10 seconds, and about every minute logs one
line that names the file and what is wrong with it, instead of exiting and
restarting. The wait applies when Oxidized reads its devices from that file:
the `config` beside it is missing (a new install), or has a `default: csv`
line under `source:`, as in [Write Oxidized's files by
hand](deployment.md#write-oxidizeds-files-by-hand). If your `config` selects
another source, such as `http` or `sql`, the image starts Oxidized at once.

While the engine waits, nothing listens at its address. With the managed engine,
**Ops** and **Settings > Sources** say what it waits for, such as a login that
has no saved password, with a link to **Settings > Logins**, and the poll logs
it as `[wait]` instead of a failure. **Configs**, the snapshot, and the MCP
`config_changes` tool say the same. While a login needs action, the top bar also
says that config backups are waiting. With no device yet, that's the normal
state of a new install. A saved password that patchbay can't read, as after a
restore without the key file, is a warning and a failed poll, not a wait.

A new device has no backup until the engine first runs it. For an hour after the
device list changes, **Ops** says that the first backup hasn't run yet, and
after that it warns. Any other problem with the engine, such as a name that doesn't
resolve or an error answer, still shows as a failure.

At each start, before it waits, the image makes the folder Oxidized's own,
writable by Oxidized's group (mode 2770), so that patchbay, which is in that
group, can write the device list there, whichever container made the volume
first. It also gives Oxidized's group read on `config` and `router.db` when
they lack it, as a hand-written file of mode 0700 does, so that patchbay can
tell whether they are its own. It changes only a regular file that
Oxidized's user owns in Oxidized's group, never through a link, adds group
read and nothing else, and logs one line for each file that it changes or
can't. Until then, patchbay's poll names the file and the fix: restart the
engine, or run `chmod g+r` on the file.

After the start, a watcher in the image (one more runit service) checks both
files every 5 seconds, while Oxidized reads that list: it has Oxidized reload
a changed list, restarts Oxidized for a changed config, and stops Oxidized
while the list has no usable device, then starts it again when the list has
one. So a change to either file needs no restart of the container, whoever
wrote it. Oxidized keeps each device's last run through a reload and would try a
device that failed only at its next hourly round. So the image takes a device
whose login, model, or address changed out of Oxidized's list for about 20
seconds and puts it back, and Oxidized tries that device at once (#682).
Oxidized also repeats a run that was in progress when it reloaded the list. The
config that patchbay writes sets `retries: 0`, so each try is one login.
The container has no `KILL` capability, so the watcher signals
Oxidized as Oxidized's own user.

The stack file runs both: `monitor` and `monitor-poller` from
`patchbay-monitor`, and `config-backup` from `patchbay-config-backup`.
`PATCHBAY_ENGINES` in `.env` sets their tag.

## What the engines share with patchbay

The monitoring engine's image sets the engine up at every start, in the
background, once the engine's API answers (`patchbay-setup` in the image,
`images/monitor/setup.sh` in the repository). Its log lines start with
`patchbay-setup:`. It writes only these, as
[ADR-0007](adr/0007-managed-engines.md) allows:

- **The discovery interval**, `service_discovery_frequency`, set to 3600
  seconds when the engine's database has no value for it, so a new neighbor
  shows within the hour. The engine's default is 21600, 6 hours. A value that
  you saved stays. When the engine's database can't be read, the setting stays
  as it is. `monitor-poller` waits up to 15 minutes for the setting before the
  dispatcher starts, since the dispatcher reads it only then.
- **A service account**, `patchbay`, with the **admin** role, so its token may
  pin devices to their DNS addresses from the first poll. Its description,
  `made by the patchbay stack`, marks it as the stack's. Its password is random,
  kept nowhere, and used for nothing: the account works through its token
  alone. LibreNMS's `user:add` takes the password only as an argument, so it
  shows in the container's process list for the second or so that the command
  runs. Right after, the script sets the account's password to NULL, which no
  sign-in accepts. While `user:add` runs, the script also turns
  `password.uncompromised` off, so LibreNMS doesn't send the random password to
  the public breach check (Have I Been Pwned), then puts the earlier value back,
  or removes the row when there was none, also when the command fails or a stop
  cuts the script off. Passwords that people set keep the check. On an install that moved from the public stack, the account goes
  beside your accounts. The script never changes or removes another account or
  another account's token. If any other account is named `patchbay`, local or
  from a directory, the script leaves it alone, makes no token, and logs the
  fallback below.
- **One API token** for that account. A start keeps the token while the
  engine accepts it, through restarts and upgrades. When the engine refuses
  it (HTTP 401), the script makes a new one, checks that the engine accepts
  it, writes it, and then revokes the account's other tokens, which nothing
  reads. When it can't check the token, it keeps the token and checks again
  at the next start.
- **The link file**, `/run/patchbay/link/monitor.json` in the `link` volume. (The config backup engine's file is described after the key table.)
- **What you ask for on Ops**: a new API token, a new database password,
  and the state of each rotation. See
  [Rotate the engine's credentials](#rotate-the-engines-credentials).

The link file is written whole to a temporary file and renamed into place, so
a reader never sees half of it. It's owned by uid and gid 10001, patchbay's
user, with mode 0400, in a folder owned by root and group 10001 with mode
0750: only patchbay's services and root in the engine's containers can read
it. patchbay mounts the volume read-only. Format 1 has these keys:

| Key | Value |
|---|---|
| `format` | `1` |
| `role` | `monitor` |
| `engine` | `librenms` |
| `address` | `http://monitor:8000`, the engine's address on the Compose network |
| `account` | `patchbay`, the service account |
| `token_id` | The token's id in the engine, for logs, history, and rotation. Not secret |
| `token` | The API token, `<token_id>\|<secret>`. Secret |
| `created` | When the engine made the token, in UTC, such as `2026-12-13T04:53:12Z` |

The file's name, its location, and its keys are part of the stack's layout
([ADR-0006](adr/0006-upgrades.md#the-layout)): a minor release only adds keys,
and a reader ignores keys that it doesn't know. A change that removes a key
or changes its meaning takes a new `format` number, in a major release.

patchbay reads the file for every poll and every page, so it needs no source
entry and no restart when the token changes. **Settings**, under **Data
sources**, lists the monitoring engine and the config backup engine as managed,
by role, with no credential to enter, and offers no way to add, edit, or delete
them. The config backup engine writes its own file, `config-backup.json`,
when it starts, into a volume of its own, `link-config-backup`, so that the
engine that connects to your devices never mounts `link`, which holds the monitoring
token. Format 1 has `format`, `role` (`config-backup`), `engine`
(`oxidized`), `address` (`http://config-backup:8888`), `version` (the Oxidized version that
the image was built with, which Ops > Status shows on the engine's card; an
older image has none), and `created`. It has
no token, because Oxidized has no authentication. The file has the same
owner and mode as `monitor.json`. It runs with `no-new-privileges` and only the
capabilities that Oxidized's start needs (`CHOWN`, `DAC_OVERRIDE`, `SETUID`, `SETGID`). The engine writes it before it waits for a
device list, because the address is valid either way. patchbay counts the config backup engine as
managed only when that file is valid, so **Settings** says "not polled" with
the reason until the engine has started. If the
file is missing, can't be read, isn't valid, or has a `format` that this
release doesn't read, patchbay doesn't poll that engine, and **Settings**, **Ops**,
and the poll's log say why, without the token. Each file's address must be the stack's own engine (`monitor` or `librenms` on
port 8000, `config-backup` or `oxidized` on port 8888); a file that names another server
is refused, so a link file can't send the token elsewhere. A source entry that you type
for LibreNMS or Oxidized takes the place of the managed engine, so an engine
is never polled twice; see [Managed engines](configuration.md#managed-engines).

The token appears in no log. To run the setup again without a restart, for
example after you fix what it logged, run
`docker compose exec monitor patchbay-setup setup`. If the script can't work
with an engine version, finish by hand with one command, and save the token
that it prints as the LibreNMS source on **Settings**, at
`http://monitor:8000` (**Settings** accepts it while the engine has no usable link
file, and once it does, the typed source takes the place of the managed engine):

```sh
docker compose exec monitor sh -c 'lnms user:add -r admin -p "$(head -c 24 /dev/urandom | base64)" patchbay-manual && lnms api:token-create patchbay-manual'
```

The config backup engine shares these files with patchbay, in the `configs`
volume, beside the config, the device list, and the repository (#425):

- `hostkeys/known_hosts`: each device's recorded SSH host key, in OpenSSH's
  format, by address. The engine's user owns it, mode 0640, so patchbay reads
  it as the engine's group. Oxidized's SSH library looks there too
  (`/etc/ssh/ssh_config.d/patchbay.conf` in the image).
- `hostkeys/state.json`: how each device stands, which patchbay reads. Format
  1 has `format`, `requests` (whether the engine sees the `requests-config-backup` volume),
  `devices` (each device's `address`, `state`, which is `recorded` or
  `waiting`, `since`, `tried`, and `listed`, when the engine last put the
  device or its changed line in Oxidized's list, in epoch seconds, `held`
  while a changed device stays out of that list, and for a device whose
  key the engine declined, `refused` and `expect`: the fingerprint that it
  presented and the one that a forget request expects, #460), and
  `forgotten` (the nonce of each request to forget a key that the engine
  has done, with the types of the keys that it forgot).
- `hostkeys/router.db`: the engine's copy of patchbay's device list, with
  only the devices whose key it has recorded, which Oxidized reads. It holds
  the logins, so it's mode 0400, for the engine's user alone. patchbay never
  reads it.

The image's `patchbay-hostkeys` service writes these files. Each of its
passes reads patchbay's requests as root, then drops to the engine's user,
with no capability left, before it touches the engine's folder. It takes
`hostkeys/` only as a real folder that the engine's user owns, and opens
every file with `O_NOFOLLOW`, so a symlink put in the folder is refused and
nothing is read or written through it.

To forget a key, patchbay writes `host-key-forget-<16 hex digits>.json` into
the `requests-config-backup` volume, one file for each device, mode 0600: `format` (1),
`forget` (`host-key`), `name`, `address`, `keys` (the SHA-256 fingerprints
of the keys to forget), `nonce` (32 hex digits), and `requested` (UTC). It
holds no secret. The engine removes only the keys that the request names, so
a request that it reads twice can't remove a key recorded after it. The
engine mounts the volume read-only, and no other container mounts it, so the
config backup engine never sees the `requests` volume, which can hold an SNMP
secret. A stack file from an earlier release doesn't have the volume:
**Settings** then says to download the stack file of this release again, and
the engine keeps every key that it recorded.

## Rotate the engine's credentials

On the **Status** tab, **Ops** rotates the monitoring engine's API
token and its database password. It shows where each rotation stands
(in its card's **Details**: requested, in progress, waiting, done, or failed with the engine's reason),
never a token or a password, and only a signed-in session can start one; with
sign-in off, `PATCHBAY_OPEN_SOURCE_EDITING` doesn't open it. The history on
**Settings** records that a rotation was requested, by whom, and how it
ended. patchbay never holds the database
password, joins the engines' network, or uses the Docker socket: it writes a
request file, and the engine's script does the work
([ADR-0007](adr/0007-managed-engines.md)).

- **The API token.** Within about ten seconds, the engine makes a new token,
  checks that it works, and writes it to the link file. The old token keeps
  working. patchbay's poller reads the link file at each poll, and after a
  poll in which the engine answered to the new token, it writes the token's
  id to an acknowledgment file. Only then does the engine revoke the
  account's other tokens, so no poll uses a revoked token. If you saved a
  LibreNMS entry on **Settings**, that entry wins over the link file and its
  token is the one patchbay polls with: the poller then acknowledges nothing,
  and the engine keeps both tokens until you remove the entry. Each request
  in the meantime adds a token, and the acknowledgment revokes them all but
  the newest.
- **The database password.** The engine and its dispatcher read the password
  only when their containers start, so the change waits for a restart. After
  you ask, run this where the stack file is:

  ```sh
  docker compose restart monitor monitor-poller
  ```

  With the Podman units, run
  `systemctl --user restart patchbay-monitor patchbay-monitor-poller`
  instead, without `--user` for a rootful install.

  At its start, before LibreNMS reads the password, `monitor` writes the new
  password beside the old one in `engine-secrets` (`db-password.next`),
  changes it with `SET PASSWORD` on its own account, checks it on a new
  connection, and then renames the new file over `db-password`. When the
  check fails, it sets the old password back on the connection that it kept
  open. `monitor-poller` waits for the change before its dispatcher reads the
  file. `monitor-db` keeps the password in its own data, so it needs no
  restart. If a stop cuts the change off at any step, the next start of
  `monitor` finds which of the two files the database takes and keeps that
  one. LibreNMS caches its config, password included, and its start runs
  the database migrations with the cached copy before it caches a new one,
  so `monitor` removes the cached config before it puts the new password
  file in place.
  If `monitor` starts alone and changes the password, `monitor-poller`
  restarts itself within 15 seconds, through its restart policy, to read the
  new one.

Back up `engine-secrets` with `dbdata`, and restore them together: after a
rotation, the database takes only the new password, and a `dbdata` backup
from before it needs the password file from the same time. Don't remove the
`engine-secrets` volume after a rotation: `init` would write a new password,
or adopt `MYSQL_PASSWORD` from `.env`, and neither is the one the database
takes.

If it happens anyway, `monitor` finds at its next start that the database
refuses the password in `engine-secrets`. It logs that, skips its setup, and
writes `monitor-db-state.json` in the `link` volume, and **Ops**, in the
monitoring engine's card on the **Status** tab, shows the commands that set the database's password
to the one in `engine-secrets` (#404). They stop `monitor`, `monitor-poller`,
and `monitor-db`, start a private copy of the database server on `dbdata` in
a one-off container of `monitor-db`'s image, with no network and no grant
tables, and run `SET PASSWORD` on the engine's own account (`librenms`).
The script reads the password from the file inside that container and hashes
it there, so the password reaches no command line or log, the one statement
holds only its stored hash, and the script prints neither. It checks that the
password signs in, stops the private server, and the last command starts the
stack again. Each command runs only when the one before it worked: a reset
that fails leaves the engine and its database stopped, and says why; fix that
and run the commands again. The private server refuses to start while
`monitor-db` runs. The Podman commands name the bundle's database image: if a
drop-in changes `Image=` in `patchbay-monitor-db.container`, put that image in
the `podman run` command. The stack keeps no earlier password
to fall back on: the commands are the way back. If `engine-secrets` was made
again while `.env` set `MYSQL_PASSWORD`, the database then takes that
password: remove it from `.env`, and rotate the password once the engine is
back.

The request files are in the `requests` volume, which `patchbay`, `poller`,
and `monitor` mount read-write; patchbay writes them whole and renames them
into place, with mode 0600. The folder is patchbay's: uid and gid 10001, mode
0700. The engine checks that at each start, and corrects the folder's owner
and mode when they differ, without touching what is in it (#671). The engine reads the files strictly: a file that isn't
a regular format-1 file of at most 4 KiB (256 KiB for `monitor-snmp.json`),
with every key below in its form, is ignored. The engine opens
`monitor-snmp.json` once, without following a link, and reads it only when it
is a regular file that patchbay's user (uid 10001) owns with mode 0600; its
change script gets the bytes that the engine checked, never the path. A link,
a pipe, or another user's file in its place is removed, and so is a request
that fails a check, which ends as failed when its nonce can be read. The engine's state files are in the `link` volume
beside `monitor.json`, with its owner and mode. One file holds a secret:
`monitor-snmp.json`, the new secret of an SNMP credential, from patchbay's
write until the engine has said how the change ended; then the engine removes
it, and patchbay does too when it records the end (with a stack file of revision 1,
from before 0.39.0, `monitor` mounts the volume read-only, and only patchbay
removes it). The engine applies an SNMP request only when it is at most 15
minutes old; an older one, as a copy of an old request would be, ends as
failed with nothing changed. Their names and keys are part of the stack's
layout, with the same rules as the link file.

| File | Written by | Keys |
|---|---|---|
| `requests/monitor-token.json`, `requests/monitor-db-password.json` | patchbay, on **Ops** | `format` (1), `rotate` (the file's name without `.json`), `nonce` (32 lowercase hex digits, new for each request), `requested` (UTC time) |
| `requests/monitor-token-ack.json` | patchbay's poller | `format` (1), `token_id` (the token in the link file that a poll used), `acknowledged` (UTC time) |
| `requests/monitor-snmp.json` | patchbay, on **Settings** (#415) | `format` (1), `rotate` (`monitor-snmp`), `nonce`, `requested`, `credential` (the SNMP credential's name), `devices` (the names of the devices that use it), `snmp`: `version` (`v2c` or `v3`), and for v2c `community`; for v3 `user`, `level`, and the `auth_protocol`, `auth_password`, `privacy_protocol`, and `privacy_password` that its level uses |
| `link/monitor-token-state.json`, `link/monitor-db-password-state.json`, `link/monitor-snmp-state.json` | the engine | `format` (1), `rotate`, `nonce` (the request's), `state` (`in-progress`, `waiting`, `done`, or `failed`), `reason` (text, for a failed or waiting one, and for an SNMP change, what it changed; it names devices, never a secret), `at` (UTC time), and for the token, `token_id` (the new token's id) |
| `link/monitor-db-state.json` | the engine, at a start | `format` (1), `state` (`refused`: the database refuses the password in `engine-secrets`), `at` (UTC time). The next start that signs in removes it |

A new request replaces the last one of its kind. To run one step of a token
rotation at once, run `docker compose exec monitor patchbay-setup rotate-token`,
and for an SNMP change, `patchbay-setup rotate-snmp`.
