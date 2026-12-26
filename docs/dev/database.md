# Database migration and restore

How patchbay migrates its database at the start of a new release, and how a restore
replaces it. For the commands, see [Back up and restore](../backup.md) and
[Upgrade](../upgrade.md). [ADR-0006](../adr/0006-upgrades.md) has the rules, and the
code is in `premigrate.py`, `release.py`, and `setup_restore.py`.

## How a start migrates the database

The first start of a new release migrates the database. That's the web service, the
poller, or a command that needs the database: `poll`, `show`, `snapshot`, `pin-ips`, or
`settings import`. The steps are:

1. Take the lock, `data/.migrate.lock`.
1. Write a backup, `data/backups/pre-upgrade-<from>-to-<to>-<time>.db`. If that fails,
   patchbay logs `[fail]`, migrates nothing, and exits with status 1.
1. Write the marker, `patchbay.db.migrating`, which names the backup.
1. Migrate, and record the release in the database.
1. Remove the marker, and the backups that are too old.

There is no backup for a new database, a restart of the same release, a step back to an
earlier patch release, or `settings import --dry-run`. What the first start stores after the
migration, such as settings that it seeds and webhook URLs that it encrypts, isn't restored
if it fails.

patchbay refuses a database that a release before 0.49.0 last migrated
(`release.FLOOR`), and changes nothing in it.

### When a migration fails

patchbay copies the backup back into the database, logs the reason, and exits with
status 1. The copy goes through SQLite, so a service of the earlier release that still
runs can't damage it. What that service wrote during the migration is lost.

A restart tries again. It reuses the backup if nothing has written to the database since,
and otherwise takes a new one.

### When a migration is cut off

A power loss, the out-of-memory killer, or a `docker compose stop` that outlasts its grace
period can end a migration halfway. The marker then remains, and the next start decides:

| The start finds | What it does |
|---|---|
| the marker and its backup | puts the backup back, logs `[info]`, and goes on. What anything wrote to the half-migrated database is lost |
| the marker, in a database that records the new release | removes the marker only: the migration had finished |
| the marker, without its backup | logs `[fail]` and doesn't start. Restore a backup of your own, or remove the marker to start on the database as it is |

So to put back another backup, use `patchbay restore`, which also removes the marker. If you
copy a file over the database by hand, the next start replaces it.

### The lock

When the web service and the poller start together, one migrates and the other waits, then
finds nothing to migrate. The lock's holder touches the file every 2 seconds, and the
waiting one logs `[wait]` every 30 seconds.

The waiting one exits with status 1, and changes nothing, after 2 minutes without a touch or
after an hour in all. Compose then restarts it. On a file system without `flock`, a start
that needs the lock logs `[fail]` and exits with status 1.

### Which backups stay

After an upgrade, patchbay keeps the last three automatic backups, and the newest from before
a minor upgrade. After a failed one, it keeps the last three of that upgrade. It removes only
files whose name has the form above. If the clock is behind the newest backup's time, the
new name takes the second after it, so names sort in the order that the backups were taken.

### A damaged release record

If the record of the last release can't be read, patchbay treats the database as its own
release's. It first takes a backup, with `unrecorded` for `<from>`, and keeps the last two of
those apart from the others. Then it writes the record again, and says so in the log and in
**To review** on **Ops**. If it can't write that backup, it logs `[warn]` and starts anyway. A
backup that you upload on the setup page gets no such copy.

## What a restore does

`patchbay restore` takes the path of a backup, or `--pre-upgrade`. It also runs on a database
that the running release refuses to start on.

1. **Checks.** It opens the file read-only, runs SQLite's integrity check, and looks for
   patchbay's tables. It refuses a backup from before 0.49.0. It also refuses while the web
   service, the poller, or a `patchbay poll` has the database open, in another container too. It
   can't detect `patchbay mcp`.
1. **Staging.** To keep the live [sign-in state](#sign-in-state), it writes that over a copy of the
   backup, `patchbay.db.restore-staging`. So the database never holds the backup's password, not
   even for a moment. If the restore is killed, the next start of a service removes this file.
1. **The copy.** It copies that, or the backup itself, into the database in one step. The database has mode
   600, and no `-wal`, `-shm`, `-journal`, or `.migrating` file is left.
1. **The engines.** It clears what the backup says about them, so **Settings** shows devices as
   not checked until the next poll.

`--pre-upgrade` picks the newest backup that the release in the database's record took. After
patch upgrades, that's the state from before the last patch, which an earlier minor refuses. A
second run changes nothing if nothing has written to the database since, and prints the command
that goes back one more upgrade. An `unrecorded` backup can be from after the upgrade, so the
command prefers another one of the same upgrade, and prints how to restore the one that it
passed over.

### Sign-in state

Sign-in state is the password, the setup mode and its code, what ended earlier sign-ins
(**Sign out everywhere**, or a shorter lifetime), and the MCP token. The command says which
password and token it kept. The env file wins over both.

| The live database | By default | With `--with-backup-signin` |
|---|---|---|
| has a password, or is in setup mode | its state stays, so a restore never brings back a password, a sign-in, or a token that you replaced or ended | the backup's state. If the backup has no password, only its MCP token |
| has no password, and isn't in setup mode | the backup's password and setup state, but not its MCP token | the backup's state. If the backup has no password, sign-in stays as it was, or is in setup mode if the backup is |
| can't be read | nothing changes, and the command asks for `--with-backup-signin` | the backup's state. If the backup has no password, setup mode, unless the env file sets `PATCHBAY_AUTH` |
| doesn't exist | the backup's state. If the backup has no password, the stack starts in setup mode | the same |

With `--with-backup-signin`, sign-ins that you ended after the backup can work again. Use
**Sign out everywhere** after the restore.

## A restore on the setup page

The setup page takes a backup and a key file from anyone who has the setup code, so the
upload is limited until the code is right:

- A wrong code has the same brake as sign-in.
- patchbay checks the code before you choose the files, and again as the first part of the
  upload. Until then it keeps no byte of the backup, and says nothing about the install.
- It waits 30 seconds for the code. An upload stops after a minute without data, or after 2
  hours in all.
- After a wrong code, or for an upload that is too large, it discards at most 64 MiB, for at
  most 10 seconds, so that the browser can show the answer. If more is left, some browsers show
  a connection error instead.

The upload goes to a file of mode 600 in the data directory, never to `/tmp`, and patchbay
removes it whatever the outcome. The key goes only to the install's key file
(`data/patchbay.key`, or `PATCHBAY_KEY_FILE`), with mode 600. patchbay logs neither.

patchbay then takes the poll lease and the migration lock, so that no poll or migration runs. It
migrates the backup to this release, and copies it into the database as `patchbay restore` does.
