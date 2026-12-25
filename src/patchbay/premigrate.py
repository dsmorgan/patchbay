"""Back up the database before a release migrates it, and restore the backup
if the migration fails or is cut off (#325, ADR-0006).

Every start that migrates calls `prepare(path, what)` first. It returns None
to go on, or the exit status to stop with:

* A refused move (`release.assess`) writes nothing and stops. That includes a
  database from before `release.FLOOR` (#441), also one with a marker from a
  cut-off migration: this release leaves it for FLOOR's to restore. It also
  includes one that lacks columns, whatever release it records.
* A start that has nothing to migrate (a new database, the same release, a
  supported step back) returns at once and takes no backup.
* An upgrade takes a lock, writes a backup with `db.backup` (the method of
  `patchbay backup`), runs the migration itself (`db.init`), and prunes. If
  the backup can't be written, the migration doesn't run. If the migration
  fails, the backup goes back.
  Either way the start stops with status 1.
* A release record that can't be read takes the same path, because the database
  may be an older release's. But the record locks nobody out (#441): if that
  backup can't be written, the start says so and goes on, as a start of the
  same release would.

`restore` puts a backup back with SQLite's backup API, into the database file
itself: it takes SQLite's locks and journals the copy, so a process of an
older release that still has the file open (`docker compose up -d` replaces
both services at once) waits for it and then reads the restored pages, and a
kill partway rolls it back. Only a database that SQLite can't open is
replaced as a file.

A migration can also be cut off: `docker stop` past its grace period, the
OOM killer, a power loss. So before the migration starts, `prepare` writes a
marker beside the database, `<database>.migrating`, that names the backup,
and syncs it to disk; it removes the marker once the migration has
committed. A start that finds the marker restores the named backup first,
whatever it would do next, so a database that a migration left half done is
never backed up, migrated further, or used. Then it goes on as usual, and an
upgrade reuses that backup. A marker always means that: every release from
`release.FLOOR` on looks for it when it starts (#715). A service of an older
release that still runs doesn't look again, so it can write to the half-migrated
database until the next start, whose restore discards those writes. One case has
nothing to restore: a database that records the marker's release finished its
migration, and the marker just goes. `restore` removes the marker too, so a
backup that `patchbay restore` (#328) puts back is never replaced at the next
start.

The web service and the poller start together. They share one lock, an
`flock` on `.migrate.lock` in the data directory, which works across
containers that share the data bind mount. The one that gets it backs up and
migrates; the other waits (bounded), looks again, sees nothing to migrate,
and goes on. If the wait runs out, it stops with status 1 and changes nothing.
A new database takes the same lock, with no backup, so a peer never sees it
half made.

The wait doesn't end after a fixed time, since a backup and a migration of a
large database on slow storage can take longer than any fixed time (#372):
the holder's heartbeat is a change to the lock file's modification time, and
a waiting start keeps waiting while it sees one. It gives up, with status 1
and no change, after `wait` seconds without one (a holder that is stopped or
hung; a holder that dies drops the lock, so the wait ends then), or after
`LOCK_CEILING` seconds in all (a holder that beats but never finishes). A
holder from 0.35.0 doesn't beat, and so is waited for `wait` seconds, as
before. The waiting start logs a line every `WAIT_LOG` seconds.

`patchbay restore` (#328) refuses while the web service or the poller has the
database open. Both, and `patchbay poll`, hold a shared `flock` on
`.in-use.lock` in the data directory for their lifetime (`hold`), and the
command takes it exclusive without waiting (`run_restore`), so it sees a
service in another container that shares the data bind mount, and a service
that dies releases it with its process. A release from before this lock
isn't seen: stop its services first, as the docs say. The command also takes
the migration lock, so no start migrates the database under it. It never
calls `prepare`: it must run on a database that this release refuses to
start on. A process the lock doesn't see is still safe: the copy goes
through SQLite, and the command never removes a -wal or -shm (SQLite does,
when the last connection closes); it reports that the database is still
open instead. It refuses a backup from before `release.FLOOR`, which no
start of this release could use, and says how to restore it (#441). Run
twice, `--pre-upgrade` changes nothing while the database is as the first run
left it (`.restored`), rather than go back one more upgrade. The command keeps the live database's sign-in state, unless told to
take the backup's (#382): `restore` with `keep_signin`, and `prefer_backup`.

The backups and the marker are a contract between releases, since an earlier
or a later release may run `patchbay restore` (#328) or find the marker, so
the folder, the name, the marker's `backup` key, and the `.restored` note's
keys stay stable:

    <data dir>/backups/pre-upgrade-<from>-to-<to>-<YYYYmmddTHHMMSSZ>.db
    <database>.migrating    {"backup": "<that file name>", "to": "<to>", "at": <epoch>, ...}
                            (no `"beat"`: 0.50.0 and earlier compare such a marker's time)
    <database>.restored     {"backup": "<that file name>", "sha256": "<digest>"}

A `.restored` note with `"signin_kept"` set to anything but false (#382)
describes a database that is not its backup: no release may reuse that backup
for an upgrade, though the run-twice guard reads its digest, under `sha256`
or `signin_kept_sha256` (see `_note_restored`).

`<from>` is the release that last migrated the database, or `unrecorded` when
its record was damaged, or in a backup that an earlier release took of a
database from before the record; `<to>` is the release that took the backup;
the time is UTC. Use `newest(directory, recorded)` to find the one to
restore, and `restore(backup, database)` to put it back. Only files with this
name are ever removed: after a success, the oldest beyond `KEEP`; after a
failure, the oldest beyond `KEEP` of the same `<from>` and `<to>`. The newest
one from before a minor upgrade stays beside those, or a few patch releases
would push out the way back to the minor before (#715). The
`unrecorded` ones count apart, up to `KEEP_UNRECORDED`, so a record that is
damaged again and again never costs an upgrade its backup. A backup that
`patchbay backup` or a schedule wrote never matches.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Iterator, NamedTuple

try:
    import fcntl
except ImportError:     # Windows: a development run, never the image
    fcntl = None        # type: ignore[assignment]
    import msvcrt

from . import access, db, mcp_token, readonly, release, wizard

KEEP = 3                    # and the newest from before a minor upgrade (`prune`)
KEEP_UNRECORDED = 2         # of the backups taken for a damaged release record
LOCK_WAIT = 120.0           # seconds a waiting start tolerates no sign of life from the holder
LOCK_CEILING = 3600.0       # seconds a waiting start waits in all, however alive the holder looks
BEAT = 2.0                  # seconds between the holder's heartbeats (#372)
WAIT_LOG = 30.0             # seconds between a waiting start's log lines
LOCK_NAME = ".migrate.lock"
IN_USE_NAME = ".in-use.lock"    # held shared by a running web service or poller
BACKUP_DIR = "backups"
PREFIX = "pre-upgrade-"
MARKER_SUFFIX = readonly.MARKER_SUFFIX
RESTORED_SUFFIX = ".restored"   # which backup a restore left, and its digest
_NAME = re.compile(r"^pre-upgrade-(?P<frm>[^/\\]+?)-to-(?P<to>[^/\\]+?)-"
                   r"(?P<at>\d{8}T\d{6}Z)\.db$")
_BUSY = {errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES}


class LockTimeout(Exception):
    """The lock wasn't taken: a peer held it too long, or it can't be taken."""


def backup_dir(db_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), BACKUP_DIR)


def marker_path(db_path: str) -> str:
    """The file that says a migration of this database started and hasn't
    committed: it names the backup to restore."""
    return os.path.abspath(db_path) + MARKER_SUFFIX


def _label(text: str | None) -> str:
    """A release as it goes into a backup name: the parsed version, so a
    record read from the database can't put a path into the name."""
    v = release.parse(text or "")
    return ".".join(map(str, v)) if v else "unrecorded"


def backup_name(recorded: str | None, running: str, now: float | None = None) -> str:
    stamp = datetime.fromtimestamp(time.time() if now is None else now,
                                   timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{PREFIX}{_label(recorded)}-to-{_label(running)}-{stamp}.db"


def listing(directory: str) -> list[str]:
    """Full paths of the pre-upgrade backups in `directory`, newest first
    (by the time in the name, then the name)."""
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    found = [(m["at"], n) for n in names if (m := _NAME.match(n))]
    return [os.path.join(directory, n) for _, n in sorted(found, reverse=True)]


def newest(directory: str, recorded: str | None = None) -> str | None:
    """The pre-upgrade backup to go back to, or None. For #328. With
    `recorded`, the release the database records, the newest backup taken by
    that release comes first: a host clock that was wrong at the upgrade gave
    that backup a time older than the backups of earlier upgrades. An
    `unrecorded` backup may be from after the upgrade, so a real one to the
    same release comes before it (see `_passed_over`)."""
    found = listing(directory)
    if recorded is not None:
        mine = [p for p in found
                if _NAME.match(os.path.basename(p))["to"] == _label(recorded)]
        found = mine or found
    if not found:
        return None
    to = _NAME.match(os.path.basename(found[0]))["to"]
    return next((p for p in found if not _unrecorded(p)
                 and _NAME.match(os.path.basename(p))["to"] == to), found[0])


def _unrecorded(backup: str) -> bool:
    """Whether the name of this pre-upgrade backup gives no release it is from."""
    return _NAME.match(os.path.basename(backup))["frm"] == "unrecorded"


def _passed_over(backup: str) -> str | None:
    """The newest `unrecorded` backup to the same release that `newest`
    passed over for `backup`, or None."""
    if _unrecorded(backup):
        return None
    mine = _NAME.match(os.path.basename(backup))
    for p in listing(os.path.dirname(backup)):
        m = _NAME.match(os.path.basename(p))
        if _unrecorded(p) and m["to"] == mine["to"] and m["at"] > mine["at"]:
            return p
    return None


def _before_minor(backup: str) -> bool:
    """Whether this pre-upgrade backup is from before a minor (or major)
    upgrade that this release has behind it, not one between patch releases. One
    to a later release is from an upgrade that failed or was taken back, so it
    isn't the way back to the minor before. One with no release isn't either."""
    m = _NAME.match(os.path.basename(backup))
    frm, to = release.parse(m["frm"]), release.parse(m["to"])
    running = release.parse(release.__version__)
    return bool(frm and to and running and frm[:2] != to[:2] and to <= running)


def _named(directory: str) -> set[str]:
    """The backups in `directory` that a marker or a `.restored` note names: a
    start or a restore still needs them. Every database in the data directory
    shares the folder, so this reads each one's."""
    data = os.path.dirname(os.path.abspath(directory))
    found = set()
    for note in os.listdir(data):
        if note.endswith((MARKER_SUFFIX, RESTORED_SUFFIX)):
            # one that can't be read names nothing, and _recover says so
            with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
                with open(os.path.join(data, note), encoding="utf-8") as f:
                    found.add(os.path.join(directory, json.load(f)["backup"]))
    return found


def prune(directory: str, *, spare: str | None = None,
          pair: tuple[str, str] | None = None) -> list[str]:
    """Remove all but the newest `KEEP` pre-upgrade backups, and all but the
    newest `KEEP_UNRECORDED` of the `unrecorded` ones; never `spare` (the one
    just taken, whatever a wrong clock put in its name), the newest from before
    a minor upgrade, or one that a marker or a restore's note names; and with
    `pair`, only among those of that (from, to). Returns what it removed."""
    found = listing(directory)
    stay = _named(directory) | {next((p for p in found if _before_minor(p)), None)}
    if pair is not None:
        found = [p for p in found
                 if (m := _NAME.match(os.path.basename(p))) and (m["frm"], m["to"]) == pair]
    gone = []
    for unrecorded, keep in ((False, KEEP), (True, KEEP_UNRECORDED)):
        kind = [p for p in found if _unrecorded(p) == unrecorded]
        if spare in kind:
            kind.remove(spare)
            keep -= 1
        for path in kind[keep:]:
            if path in stay:
                continue
            try:
                os.remove(path)
                gone.append(path)
            except OSError:
                pass
    return gone


def _taken(path: str) -> str:
    """When the backup at `path` was taken, to sort by: the time in its name, as
    patchbay writes it, else the file's."""
    stamp = re.search(r"\d{8}T\d{6}Z", os.path.basename(path))
    if stamp:
        return stamp[0]
    try:
        then = os.path.getmtime(path)
    except OSError:
        then = 0.0
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(then))


def openable(directory: str) -> str | None:
    """The newest backup in `directory`, of any kind, that this release can
    open, or None. One whose release record is damaged isn't: it may be from
    after the upgrade."""
    try:
        names = os.listdir(directory)
    except OSError:
        return None
    found = [os.path.join(directory, n) for n in names if n.endswith(".db")]
    for path in sorted(found, key=_taken, reverse=True):
        start = release.assess(path)
        if (start.supported and start.kind != "new" and not start.damaged
                and not_a_database(path) is None):
            return path
    return None


def _way_back(db_path: str, start: release.Start) -> str | None:
    """For a database that a later release opened, or that lacks columns: the one
    restore that gets it to a state this release opens, as the steps for this
    install. None for any other start."""
    later = release.parse(start.recorded or "")
    if not start.incomplete and (
            start.supported or not later or later <= release.parse(start.running)):
        return None
    directory = backup_dir(db_path)
    backup = openable(directory)
    if backup is None:
        if start.incomplete:
            return None
        return (f"Nothing was changed. {directory} holds no backup that this release can open, "
                f"so install patchbay {'.'.join(map(str, later))} or a later release.")
    from .config import environment
    from .stack import restore_here
    steps = restore_here(environment(), f"patchbay restore {shlex.quote(backup)}",
                         start.running)
    return (("To do that" if start.incomplete else "Nothing was changed. To go back instead")
            + f", and lose what changed since the newest backup that this release can open: {steps}")


def _sync_dir(directory: str) -> None:
    """Make a rename or a removal in `directory` survive a power loss."""
    if fcntl is None:   # Windows has no directory handle to sync
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _clear_marker(db_path: str) -> None:
    """Remove the marker, durably. Raises OSError, except when it is gone."""
    try:
        os.remove(marker_path(db_path))
    except FileNotFoundError:
        return
    _sync_dir(os.path.dirname(os.path.abspath(db_path)))


SIGNIN_KEYS = (access.HASH_KEY, access.SET_KEY, access.CODE_KEY)
CUTOFF_KEYS = (access.GENERATION_KEY, access.NOT_BEFORE_KEY)    # what ended earlier sign-ins
MCP_KEYS = (mcp_token.HASH_KEY, mcp_token.CREATED_KEY)
STAGING_SUFFIX = ".restore-staging"     # the backup with the live sign-in rows (#382)
SETUP_NEXT = ("the next start asks for a new password at /setup, with a new code from the log, "
              "unless the env file sets the sign-in")
LAST_BLIND = (0, 35, 0)     # the last release whose reuse ignores "signin_kept"


class Unchanged(OSError):
    """A restore stopped before it wrote anything to the database."""


class Unreadable(Unchanged):
    """The live database can't be read, so its sign-in state isn't known."""


class Restored(NamedTuple):
    """What `restore` did with the sign-in state: lines that say so, and
    whether the database now differs from the backup there."""
    notes: list[str]
    signin_differs: bool = False


def _signin_rows(conn: sqlite3.Connection) -> dict[str, str]:
    keys = SIGNIN_KEYS + CUTOFF_KEYS + MCP_KEYS
    return dict(conn.execute(
        f"SELECT key, value FROM app_state WHERE key IN ({','.join('?' * len(keys))})",
        keys).fetchall())


def _live_signin(db_path: str) -> dict[str, str] | None:
    """The sign-in rows of `app_state` in the database as it is now: the
    stored password, the setup state, what ended earlier sign-ins, and the
    stored MCP token (#382). None
    when there are none to keep: no database, or one without `app_state`.
    Raises Unchanged while the database is in use, and Unreadable when it
    can't be read: neither may pass for "has none", or a restore would bring back the
    backup's password in place of a live one that it couldn't see."""
    if not os.path.exists(db_path):
        return None
    try:
        # not mode=ro: a WAL database with a -wal left over opens only for a
        # connection that may replay it. SQLite opens a file that this
        # process can't write read-only.
        with contextlib.closing(sqlite3.connect(db_path, timeout=30)) as conn:
            return _signin_rows(conn)
    except sqlite3.Error as e:
        if _busy(e):
            raise Unchanged(f"the database is in use ({e})") from e
        if "no such table" in str(e):
            return None
        raise Unreadable(
            f"the database can't be read ({e}), so its password, setup state, and "
            f"MCP token can't be kept. To take the backup's instead, run the "
            f"restore again with --with-backup-signin, then set a new password "
            f"with `patchbay access set-password` and create a new MCP token if "
            f"the backup's may be one that you replaced. If the backup has no "
            f"password, the next start asks for a new one at /setup") from e


def _has_password(backup_path: str) -> bool:
    """Whether the backup holds a password. One whose install kept it in the
    env file, ran with sign-in off, or was in setup mode has none."""
    try:
        with contextlib.closing(readonly.connect(backup_path, 30)) as conn:
            return bool(_signin_rows(conn).get(access.HASH_KEY))
    except sqlite3.Error as e:
        if "no such table" in str(e):
            return False
        raise Unchanged(f"can't read the sign-in state of {backup_path} ({e})") from e


def _carry(conn: sqlite3.Connection, live: dict[str, str],
           prefer_backup: bool = False) -> list[str]:
    """Write the live sign-in rows over the backup's, in `conn`. A live
    database with no password and no setup row (one that predates the stored
    password) has no sign-in state to keep: the backup's stays, or the
    restored database would have neither a password nor setup mode. The MCP
    token is kept even when there is none, which removes the backup's: a
    token that the operator revoked stays revoked. The live session cutoffs
    go with the live password or setup mode, so a sign-in that ended stays
    ended. With neither, the env file may set the sign-in: a live cutoff
    replaces the backup's, and no other goes. With `prefer_backup`, the
    MCP token is the backup's, or none if it has none. Returns the notes."""
    notes: list[str] = []
    groups = [] if prefer_backup else [MCP_KEYS]
    cutoffs = tuple(k for k in CUTOFF_KEYS if k in live)
    if live.get(access.HASH_KEY) or access.CODE_KEY in live:
        groups.append(SIGNIN_KEYS + CUTOFF_KEYS)
        if live.get(access.HASH_KEY):
            notes.append("kept the live password")
        else:
            notes.append(f"kept the live setup mode ({SETUP_NEXT})")
    elif prefer_backup:
        groups.append(cutoffs)
        notes.append("the live database has none either, so " + (
            f"kept the backup's setup mode ({SETUP_NEXT})"
            if access.CODE_KEY in _signin_rows(conn) else
            "sign-in stays as it was: what the env file sets, or off. "
            "`patchbay access set-password` sets a password"))
    else:
        groups.append(cutoffs)
        notes.append("the live database has no password and is not in setup mode, "
                     "so the password and setup state are the backup's")
    for keys in groups:
        conn.execute(f"DELETE FROM app_state WHERE key IN ({','.join('?' * len(keys))})", keys)
        conn.executemany("INSERT INTO app_state (key, value) VALUES (?, ?)",
                         [(k, live[k]) for k in keys if k in live])
    if not prefer_backup:
        notes.append("kept the live MCP token" if live.get(mcp_token.HASH_KEY)
                     else "the live database has no MCP token, so the restored one has none")
    return notes


def _no_live_state(conn: sqlite3.Connection, unreadable: bool) -> list[str]:
    """The sign-in state in `conn`, the backup's copy, when there is no live
    one to go by. A backup with no password must not open an install that
    would have asked for one. With no live database, the next start would
    have made one, so setup mode is on where that start turns it on. The
    Podman guide runs the restore in a container of its own, without the
    units' PATCHBAY_STACK, so any Podman counts as the stack. A database that
    can't be read may have held a password: setup mode, unless the env file
    sets the mode. Returns the notes."""
    from . import stack
    from .config import environment
    env = environment()
    why = ("the live database can't be read" if unreadable
           else "there is no live database, or it has no sign-in table")
    rows = _signin_rows(conn)
    if not rows.get(access.HASH_KEY) and (access.CODE_KEY in rows or (
            not access.env_mode(env) if unreadable or stack.under_podman(env)
            else _first_run_of_a_stack())):
        access.mark_setup(conn)     # leaves a row that is there
        return [f"{why}, and the backup has no password, so patchbay is in setup mode "
                f"({SETUP_NEXT})"]
    return [f"{why}, so the sign-in state is the backup's"]


def _scratch(db_path: str) -> set[str]:
    """The files a restore writes and removes beside the database (the
    staging copy, and `_restore_file`'s), never a backup to restore from."""
    names = {os.path.abspath(db_path) + STAGING_SUFFIX,
             os.path.realpath(db_path) + ".restoring"}
    return {os.path.realpath(n + s) for n in names for s in ("", "-journal", "-wal", "-shm")}


def _drop_staging(staging: str) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        with contextlib.suppress(FileNotFoundError):
            os.remove(staging + suffix)


def _stage(backup_path: str, staging: str, db_path: str,
           prefer_backup: bool = False) -> Restored:
    """Copy the backup to `staging`, a new file of mode 600 beside the
    database, and write the live sign-in rows (`_live_signin`) over the
    backup's there, so the copy into the database carries both in one
    transaction. A file, not memory: a database can be larger than the
    memory a container has. The copy comes first: it is the step that needs
    disk space, and reading the live database may roll back a hot journal. Raises
    Unchanged; the database's pages are untouched either way."""
    _drop_staging(staging)      # what a restore cut off here left
    try:
        os.close(os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        src = sqlite3.connect(backup_path, timeout=30)
        try:
            src.execute("PRAGMA trusted_schema = OFF")
            src.execute("PRAGMA query_only = ON")
            staged = sqlite3.connect(staging)
            try:
                staged.execute("PRAGMA trusted_schema = OFF")
                staged.execute("PRAGMA synchronous = OFF")  # scratch: a crash loses only it
                src.backup(staged)
                staged.execute("CREATE TABLE IF NOT EXISTS app_state ("
                               "key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                staged.commit()
            finally:
                staged.close()     # the last connection: SQLite folds in its -wal
        finally:
            src.close()
    except (OSError, sqlite3.Error) as e:
        raise Unchanged(f"can't copy {backup_path} to {staging} to keep the live "
                        f"sign-in state ({e})") from e
    live, unreadable = None, False
    try:
        live = _live_signin(db_path)    # raises Unchanged
    except Unreadable:
        if not prefer_backup:
            raise
        unreadable = True
    try:
        with contextlib.closing(sqlite3.connect(staging)) as staged:
            staged.execute("PRAGMA trusted_schema = OFF")
            before = _signin_rows(staged)
            notes = (_no_live_state(staged, unreadable) if live is None
                     else _carry(staged, live, prefer_backup))
            staged.commit()
            if prefer_backup:
                if live is not None:
                    notes.insert(0, "the backup has no password")
                notes.append("took the backup's MCP token" if before.get(mcp_token.HASH_KEY)
                             else "the backup has no MCP token, so the restored one has none")
            return Restored(notes, _signin_rows(staged) != before)
    except sqlite3.Error as e:
        raise Unchanged(f"can't write the sign-in state into {staging} ({e})") from e


def _restore_live(backup_path: str, db_path: str) -> None:
    """Copy the backup into the database with SQLite's backup API. Raises
    sqlite3.Error when the database can't be opened or written."""
    # not mode=ro: a backup of a WAL database is a WAL database, and only a
    # connection that may write cleans up the -wal and -shm it opens with
    src = sqlite3.connect(backup_path, timeout=30)
    try:
        src.execute("PRAGMA trusted_schema = OFF")
        src.execute("PRAGMA query_only = ON")
        dst = sqlite3.connect(db_path, timeout=30)
        try:
            dst.execute("PRAGMA synchronous = FULL")
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def _restore_file(backup_path: str, db_path: str) -> None:
    """Replace the database file with a copy of the backup, for a database
    that SQLite can't open: remove its -wal, -shm, and -journal leftovers,
    then swap the copy in. Raises OSError."""
    # a symlinked database: swap the file it points to, not the link, where
    # SQLite keeps the -wal, -shm, and -journal too
    db_path = os.path.realpath(db_path)
    tmp = f"{db_path}.restoring"
    with contextlib.suppress(FileNotFoundError):
        os.remove(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as out, open(backup_path, "rb") as src:
            shutil.copyfileobj(src, out)
            out.flush()
            os.fsync(out.fileno())
        # leftovers of the database being replaced must not replay onto the
        # restored file; remove them before it takes the name. Not after: a
        # -wal names no database, so a crash between the swap and the
        # removal would replay the old one's frames onto the backup. A crash
        # here costs only the replaced database's -wal, and the backup stays.
        for suffix in ("-wal", "-shm", "-journal"):
            with contextlib.suppress(FileNotFoundError):
                os.remove(db_path + suffix)
        os.replace(tmp, db_path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.remove(tmp)
        raise
    _sync_dir(os.path.dirname(db_path))


def _busy(e: sqlite3.Error) -> bool:
    return "locked" in str(e) or "busy" in str(e)


def _opens(db_path: str) -> bool:
    """Whether SQLite can open, read, and write the database, so a restore
    copies into it. A database in use opens: it is never swapped."""
    if not os.path.exists(db_path):
        return True     # SQLite makes it
    if not os.access(db_path, os.W_OK):
        return False
    try:
        with contextlib.closing(sqlite3.connect(db_path, timeout=30)) as conn:
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.Error as e:
        return _busy(e)
    return True


def restore(backup_path: str, db_path: str, *, keep_signin: bool = False,
            prefer_backup: bool = False) -> Restored:
    """Put the backup back into the database, mode 600, and remove the
    marker of an unfinished migration, which would otherwise restore its own
    backup over this one at the next start. The backup stays.

    The copy goes through SQLite (see the module doc), so a process that has
    the database open is safe, and SQLite itself replays or removes the
    -wal, -shm, and -journal it finds. Only a database that SQLite can't
    open, or that this process can't write, is replaced as a file, and then
    nothing may have it open. Raises OSError, and Unchanged when it stopped
    before writing.

    With `keep_signin` (`patchbay restore` does, #382), the database keeps its
    own password, setup state, session cutoffs, and MCP token instead of the backup's: they go
    over the backup's in a staged copy (`_stage`), which then goes in as the
    backup would, so the database never holds the backup's password. With no
    database, or none with `app_state`, there is nothing to keep and the
    backup's stays, or setup mode if it has no password (`_no_live_state`). A
    database that can't be read stops the restore (it raises Unchanged): its
    sign-in state may be newer than the backup's.

    With `prefer_backup` as well (`--with-backup-signin`), a backup that holds
    a password goes in as it is. One that holds none can't sign anyone in, so
    the live password or setup mode stays; the MCP token is the backup's."""
    db_path = os.path.abspath(db_path)
    if not os.path.isfile(backup_path):
        raise FileNotFoundError(f"no backup at {backup_path}")
    done = Restored([])
    source, staging = backup_path, None
    try:
        if keep_signin and (prefer_backup or not os.path.exists(db_path)) \
                and _has_password(backup_path):
            done = Restored(["took the backup's (--with-backup-signin): its password, setup "
                             "state, and MCP token, which may be older than the live ones"
                             if prefer_backup else
                             "there is no live database, so the sign-in state is the backup's"])
        elif keep_signin:
            staging = db_path + STAGING_SUFFIX
            done = _stage(backup_path, staging, db_path, prefer_backup)
            source = staging
        # decided by the database alone, before the copy: an error that comes
        # from the backup (a read-only folder, say) must never swap the file,
        # and its -wal and -shm, out from under a process that has it open
        if _opens(db_path):
            try:
                _restore_live(source, db_path)
            except sqlite3.Error as e:
                if _busy(e):
                    raise OSError(f"the database is in use ({e})") from e
                raise OSError(f"can't copy {backup_path} into the database ({e})") from e
        else:
            _restore_file(source, db_path)
    finally:
        if staging:
            with contextlib.suppress(OSError):
                _drop_staging(staging)
    os.chmod(db_path, 0o600)
    # the restored pages are on disk (synchronous=FULL, or the synced swap)
    # before the marker that would restore them again goes
    _clear_marker(db_path)
    return done


def _try_lock(fd: int, shared: bool = False) -> bool:
    """Take the lock without waiting: True, or False when a peer holds it.
    Raises OSError when the file system can't lock at all."""
    try:
        if fcntl is not None:
            fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        else:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        return True
    except OSError as e:
        if e.errno in _BUSY:
            return False
        raise


def _unlock(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
    else:
        with contextlib.suppress(OSError):
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


class _Beat:
    """The holder's heartbeat (#372): touches the lock file every `BEAT`
    seconds, from a thread, for the starts that wait. SQLite
    releases the GIL while it works, so the beat goes on through a long
    backup or a long statement, and stops with the process."""

    def __init__(self, lock: str):
        self.lock = lock
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="premigrate-beat",
                                        daemon=True)

    def touch(self) -> None:
        with contextlib.suppress(OSError):
            os.utime(self.lock)

    def _run(self) -> None:
        while not self._stop.wait(BEAT):
            self.touch()

    def start(self) -> None:
        self.touch()
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(5)


@contextlib.contextmanager
def _locked(directory: str, what: str, wait: float,
            ceiling: float | None = None) -> Iterator[_Beat]:
    """Hold the migration lock. Waits while the holder shows signs of life:
    `wait` seconds without a heartbeat, or `ceiling` (default `LOCK_CEILING`)
    seconds in all, end it with LockTimeout. Yields the heartbeat."""
    ceiling = max(LOCK_CEILING if ceiling is None else ceiling, wait)
    lock = os.path.join(directory, LOCK_NAME)
    try:
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:    # an unwritable data directory
        raise LockTimeout(f"can't take the migration lock in {directory}: {e}")
    try:
        began = time.monotonic()
        seen = None             # the lock file's last modification time
        alive = began           # when it last changed, or we began to wait
        logged = None
        while True:
            try:
                if _try_lock(fd):
                    break
            except OSError as e:    # no locks on this file system: never guess
                raise LockTimeout(f"can't lock {lock} ({e.strerror or e}); "
                                  f"keep the data directory on a local file system")
            now = time.monotonic()
            try:
                stamp = os.fstat(fd).st_mtime_ns
            except OSError:
                stamp = seen
            if stamp != seen:
                seen, alive = stamp, now
            if now - alive >= wait:
                raise LockTimeout(
                    f"another patchbay process held the migration lock "
                    f"({lock}) for {now - began:.0f}s and gave no sign of "
                    f"progress for {wait:.0f}s")
            if now - began >= ceiling:
                raise LockTimeout(
                    f"another patchbay process held the migration lock "
                    f"({lock}) for {ceiling:.0f}s")
            if logged is None or now - logged >= WAIT_LOG:
                print(f"[wait]  {what}: another patchbay process is backing up and "
                      f"migrating the database; waited {now - began:.0f}s so far, "
                      f"waiting up to {wait:.0f}s without a sign of progress "
                      f"from it ({ceiling:.0f}s in all)",
                      file=sys.stderr, flush=True)
                logged = now
            time.sleep(0.2)
        beat = _Beat(lock)
        beat.start()
        try:
            yield beat
        finally:
            beat.stop()
            _unlock(fd)
    finally:
        os.close(fd)


def _fail(what: str, message: str) -> int:
    print(f"[fail] {what}: {message}", file=sys.stderr, flush=True)
    return 1


def _info(what: str, message: str) -> None:
    print(f"[info]  {what}: {message}", file=sys.stderr, flush=True)


def _refused(what: str, start: release.Start, db_path: str) -> int:
    """Log a refused start. For a database from before the floor or without columns
    (#441), or from a later release (#714), with the steps for how this process
    was started."""
    if not start.too_old:
        back = _way_back(db_path, start)
        return _fail(what, f"{start.refusal} {back}" if back else start.refusal)
    from .config import environment
    from .stack import run_earlier
    return _fail(what, f"{start.refusal} {run_earlier(environment(), release.FLOOR_TAG)}")


def refusal(path: str, what: str) -> int | None:
    """Only the check of ADR-0006 rule 4, for a command that reads: refuse a
    move between releases it doesn't support. Writes nothing."""
    start = release.assess(path)
    return _refused(what, start, path) if start.refusal else None


def _first_run_of_a_stack() -> bool:
    """A new database that the stack file started (#335): the stack file passes
    PATCHBAY_STACK, and an env file that sets the sign-in mode keeps its say.
    A password there without the mode still marks the database: sign-in uses
    that password, and if it goes from the env file, the install is in setup
    mode, never open. A checkout, the demo, and any compose install without
    the variable never get setup mode."""
    from .config import environment
    env = environment()
    return (bool((env.get("PATCHBAY_STACK") or "").strip())
            and not access.env_mode(env))


def prepare(path: str, what: str, *, create: bool = True,
            wait: float = LOCK_WAIT) -> int | None:
    """See the module doc. Returns None to go on, or the exit status.
    `create`: the caller creates a missing database, so a new one is made
    here, under the lock (commands that only read leave it to their own code)."""
    path = os.path.abspath(path)
    directory = os.path.dirname(path)
    # an unfinished migration comes first, whatever the release would do
    # with the database: half migrated, it may even look like the same release
    cut_off = os.path.exists(marker_path(path))
    start = release.assess(path)
    # Before the marker: it names a backup from before the floor too, and
    # putting that back would change a database that is refused anyway.
    if start.too_old:
        return _refused(what, start, path)
    # Any other refusal with no recorded release is "can't read it": a peer may
    # be migrating right now. Look again under the lock, which waits for it.
    unreadable = start.refusal is not None and start.recorded is None
    if start.refusal and not (unreadable or cut_off):
        return _refused(what, start, path)
    # A database that exists and counts as new may be one that a peer is making
    # right now, so a command that makes none waits for the lock too.
    if start.kind == "new" and create and not os.path.isdir(directory):
        return _fail(what, f"can't create the database: the folder {directory} doesn't "
                           "exist. Create it, or mount it, and start again.")
    new = (start.kind == "new" and os.path.isdir(directory)
           and (create or os.path.exists(path)))
    if not (start.is_upgrade or start.damaged or unreadable or new or cut_off):
        return None
    # A new database takes the lock too: a peer that starts mid-creation must
    # not mistake a half-built schema for an old database.
    try:
        with _locked(directory, what, wait):
            if os.path.exists(marker_path(path)):   # still there under the lock
                code = _recover(path, what)
                if code is not None:
                    return code
            start = release.assess(path)    # a peer may have migrated meanwhile
            if start.refusal:
                return _refused(what, start, path)
            if start.kind == "new" and create:
                if _first_run_of_a_stack():
                    # Marked before db.init, which records the release: until
                    # then the database still counts as new, so a crash in
                    # between leaves no database that starts open. Not
                    # suppressed, for the same reason.
                    try:
                        with db.connect(path) as conn:
                            conn.execute("PRAGMA busy_timeout = 30000")
                            # One transaction, the table included: Python runs
                            # a CREATE TABLE outside any transaction, so a
                            # peer's read in between saw app_state with no
                            # setup row, an install with sign-in off.
                            conn.execute("BEGIN IMMEDIATE")
                            # the setup wizard (#358) is for this install
                            # alone: mark_setup commits the two together
                            wizard.mark_new(conn)
                            access.mark_setup(conn)
                    except sqlite3.Error as e:
                        return _fail(what, f"can't mark the new database for setup ({e}); "
                                           "remove it and start again.")
                try:
                    with db.connect(path) as conn:
                        conn.execute("PRAGMA busy_timeout = 30000")
                        db.init(conn)
                except Exception as e:      # after this, no one else makes it (#716)
                    return _fail(what, f"can't create the database at {path}: {e}")
                return None
            if not (start.is_upgrade or start.damaged):
                return None
            return _backup_and_migrate(path, what, start)
    except LockTimeout as e:
        if unreadable:      # that is the problem, not the lock to look again
            return _fail(what, f"{start.refusal} patchbay couldn't look again: {e}.")
        return _fail(what, f"{e}. Nothing was changed; start again once it finishes.")


def _read_marker(path: str) -> tuple[dict | None, str | None]:
    """The marker and the backup it names, or (None, what is wrong)."""
    marker = marker_path(path)
    try:
        with open(marker, encoding="utf-8") as f:
            info = json.load(f)
        name = info["backup"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        return None, f"{marker} can't be read ({e})"
    if not (isinstance(name, str) and _NAME.match(name)):
        return None, f"{marker} names no upgrade backup"
    if not os.path.isfile(os.path.join(backup_dir(path), name)):
        return None, f"the backup it took, {os.path.join(backup_dir(path), name)}, is missing"
    return info, None


def _state(path: str, *, recovering: bool = False) -> str | None:
    """The release the database records."""
    with contextlib.closing(readonly.connect(path, 30, recovering=recovering)) as conn:
        return release.recorded_release(conn)


def _recover(path: str, what: str) -> int | None:
    """A migration was cut off: put back the backup that its marker names.
    Returns None to go on, or the exit status. Under the lock."""
    marker = marker_path(path)
    cut = "an earlier start was cut off while it migrated the database"
    if not os.path.exists(path):
        # a restore never leaves the database missing: someone removed it to
        # start again, and a fresh database is what they get
        try:
            _clear_marker(path)
        except OSError as e:
            return _fail(what, f"can't remove {marker}: {e}")
        _info(what, f"removed {marker}: the database it was for is gone")
        return None
    info, problem = _read_marker(path)
    if problem:
        return _fail(what, (
            f"{cut}, so it may be half migrated, and {problem}. Nothing was "
            f"changed. Restore a backup of your own, or remove {marker} to start "
            f"on the database as it is."))
    backup = os.path.join(backup_dir(path), info["backup"])
    try:
        recorded = _state(path, recovering=True)
    except sqlite3.Error as e:
        recorded = None     # restore: that is what it's for
        _info(what, f"can't read the database ({e})")
    finished = release.parse(recorded or "")
    goal = release.parse(str(info.get("to") or ""))
    if finished and goal and finished >= goal:
        # the record is the migration's last write: it committed, and only
        # the marker's removal was cut off. A peer may already run on it.
        try:
            _clear_marker(path)
        except OSError as e:
            return _fail(what, f"can't remove {marker}: {e}")
        _info(what, f"{cut} after it finished; removed {marker}")
        return None
    taken = release.assess(backup)      # the database itself couldn't be judged
    if taken.too_old:
        from .config import environment
        from .stack import run_earlier
        return _fail(what, (
            f"{cut}, and the backup it took ({backup}) "
            f"{release.why_too_old(taken.recorded)}. Nothing was changed. Install patchbay "
            f"{release.FLOOR_MINOR}: its start puts that backup back and upgrades it. Let it "
            f"poll once, then install {release.__version__} again. "
            f"{run_earlier(environment(), release.FLOOR_TAG)}"))
    if taken.incomplete:
        return _fail(what, f"{cut}, and the backup it took can't replace it. {backup}: "
                           f"{taken.refusal}")
    try:
        restore(backup, path)
    except OSError as e:
        return _fail(what, (
            f"{cut}, and restoring the backup it took ({backup}) failed: {e}. "
            f"The next start tries again."))
    _note_restored(path, backup)
    _info(what, f"{cut}; restored it from {backup}. Anything written to the database "
                f"since that backup is gone")
    return None


def _write_marker(path: str, backup: str, start: release.Start) -> None:
    """Write the marker and sync it, with the backup it names, to disk.
    Raises OSError."""
    fd = os.open(backup, os.O_RDWR)     # db.backup leaves its rename unsynced
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    _sync_dir(os.path.dirname(backup))
    marker = marker_path(path)
    tmp = marker + ".tmp"
    with contextlib.suppress(FileNotFoundError):
        os.remove(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    now = time.time()
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"backup": os.path.basename(backup),
                   "from": None if start.damaged else start.recorded,
                   "to": start.running, "at": now,
                   "started": datetime.fromtimestamp(now, timezone.utc)
                   .isoformat(timespec="seconds")}, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, marker)
    _sync_dir(os.path.dirname(marker))


def _restored_path(db_path: str) -> str:
    return os.path.abspath(db_path) + RESTORED_SUFFIX


def _db_digest(db_path: str) -> str | None:
    """The digest of the database file, or None while a -wal holds writes."""
    try:
        if os.path.getsize(db_path + "-wal") > 0:
            return None
    except FileNotFoundError:
        pass
    except OSError:
        return None
    try:
        return _digest(db_path)
    except OSError:
        return None


def _note_restored(db_path: str, backup: str, signin_differs: bool = False) -> None:
    """Remember which backup a restore left the database as, and the digest
    of the file then, so a restart that finds it unchanged reuses the backup
    instead of writing a copy. Best effort: without it, a restart takes a
    fresh backup.

    A restore that kept live sign-in rows other than the backup's (#382)
    left a database that is not the backup: restoring the backup for a
    failed migration would bring back an old password or a revoked MCP
    token. Its note says `"signin_kept": true`, which no reuse in this
    release or a later one accepts. A release from before #382 ignores the
    key, but reuses only a backup that it took itself (`to` is its own
    release), so the note keeps `sha256`, which `--pre-upgrade`'s run-twice
    guard reads in every release, when the backup's `to` is this release or
    later. For an older `to`, the digest goes under `signin_kept_sha256`,
    which only the guard of this release and later reads."""
    digest = _db_digest(db_path)
    with contextlib.suppress(OSError):
        if digest is None:  # an older note must not stand for this restore
            os.remove(_restored_path(db_path))
            return
        note: dict[str, object] = {"backup": os.path.basename(backup)}
        if not signin_differs:
            note["sha256"] = digest
        else:
            m = _NAME.match(os.path.basename(backup))
            to = release.parse(m["to"]) if m else None
            mine = release.parse(release.__version__)
            note["signin_kept"] = True
            # past LAST_BLIND as well: a build of this code that still
            # reports that release (before the release commit) is not one
            safe = bool(to and mine and to >= mine and to > LAST_BLIND)
            note["sha256" if safe else "signin_kept_sha256"] = digest
        with open(_restored_path(db_path), "w", encoding="utf-8") as f:
            json.dump(note, f)


def _restored(db_path: str, *, reuse: bool = False) -> str | None:
    """The pre-upgrade backup that a restore left this database as, if
    nothing has written to it since, or None. With `reuse`, only if the
    database is that backup, sign-in state included."""
    try:
        with open(_restored_path(db_path), encoding="utf-8") as f:
            info = json.load(f)
        name = info["backup"]
        if reuse and info.get("signin_kept", False) is not False:
            return None     # anything there but false: not the backup (#382)
        digest = info.get("sha256") if reuse else (
            info.get("sha256") or info.get("signin_kept_sha256"))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if not (isinstance(name, str) and _NAME.match(name) and isinstance(digest, str)):
        return None
    backup = os.path.join(backup_dir(db_path), name)
    if not os.path.isfile(backup) or _db_digest(db_path) != digest:
        return None
    return backup


def _reusable(db_path: str, start: release.Start) -> str | None:
    """The backup that a restore left this database as, if nothing has
    written to it since and it is for this same move."""
    backup = _restored(db_path, reuse=True)
    m = _NAME.match(os.path.basename(backup)) if backup else None
    if not m or (m["frm"], m["to"]) != (_label(start.recorded), _label(start.running)):
        return None
    return backup


def _start_without_backup(path: str, what: str, why: str) -> None:
    """Go on without the backup that only a damaged release record asked for:
    a start of the same release takes none (#441). Under the lock."""
    print(f"[warn] {what}: the database's release record is damaged, so patchbay wanted a "
          f"backup before it goes on, but {why}. Starting without that backup, as if the "
          f"database were from this release.", file=sys.stderr, flush=True)
    with contextlib.suppress(Exception):    # the caller's own init reports it
        with db.connect(path) as conn:
            conn.execute("PRAGMA busy_timeout = 30000")
            db.init(conn)


def _backup_and_migrate(path: str, what: str, start: release.Start) -> int | None:
    directory = backup_dir(path)
    pair = (_label(start.recorded), _label(start.running))
    dest = _reusable(path, start)
    if dest:
        # an earlier start took this backup, and its migration failed or was
        # cut off and restored: nothing has written since, so a restart loop
        # must not rotate older backups out with copies of it
        _info(what, f"reusing the backup {dest}, taken before an earlier attempt "
                    f"to migrate from the same release")
    else:
        try:
            dest = _write_backup(path, what, start, directory)
        except (OSError, sqlite3.Error) as e:
            if start.damaged:
                return _start_without_backup(path, what, f"it can't write one: {e}")
            return _fail(what, f"can't write the backup before the upgrade, so the "
                               f"database was not migrated: {e}")
    try:
        _write_marker(path, dest, start)
    except OSError as e:
        with contextlib.suppress(OSError):
            _clear_marker(path)
        if start.damaged:
            return _start_without_backup(
                path, what, f"it can't write {marker_path(path)}, which names it: {e}")
        return _fail(what, f"can't write {marker_path(path)} before the upgrade, "
                           f"so the database was not migrated: {e}")
    try:
        with db.connect(path) as conn:
            conn.execute("PRAGMA busy_timeout = 30000")
            db.init(conn)
    except Exception as e:
        try:
            restore(dest, path)
        except OSError as e2:
            return _fail(what, f"the migration failed ({e}) and restoring the "
                               f"backup failed too ({e2}). The backup is {dest}; "
                               f"the next start tries the restore again.")
        _note_restored(path, dest)
        # a restart loop while something keeps writing takes a backup each
        # time: keep the newest few of this move, and every other move's
        for gone in prune(directory, spare=dest, pair=pair):
            _info(what, f"removed the older backup {gone} of the same upgrade")
        return _fail(what, f"the migration failed ({e}); restored the database "
                           f"from {dest}. Nothing changed.")
    try:
        _clear_marker(path)
    except OSError as e:
        # left in place, the marker would restore the backup over whatever
        # this start writes, at the next one: don't start
        return _fail(what, f"the migration finished, but {marker_path(path)} "
                           f"can't be removed ({e}). Remove it, then start again.")
    with contextlib.suppress(OSError):
        os.remove(_restored_path(path))
    for gone in prune(directory, spare=dest):
        _info(what, f"removed the older upgrade backup {gone}")
    return None


def _digest(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_backup(path: str, what: str, start: release.Start,
                  directory: str) -> str:
    """Write the backup under a name no file has. Raises OSError or sqlite3.Error."""
    # what a start cut off mid-backup left; under the lock, no peer writes one
    with contextlib.suppress(OSError):
        for name in os.listdir(directory):
            if (name.endswith((".db.partial", ".db.partial-journal"))
                    and _NAME.match(name.split(".partial")[0])):
                os.remove(os.path.join(directory, name))
    # names sort in the order the backups were taken, even when the clock
    # stepped back or a same-second restart already took the next second
    now = time.time()
    if taken := listing(directory):
        stamp = _NAME.match(os.path.basename(taken[0]))["at"]
        now = max(now, datetime.strptime(stamp, "%Y%m%dT%H%M%SZ")
                  .replace(tzinfo=timezone.utc).timestamp() + 1)
    while os.path.exists(dest := os.path.join(
            directory, backup_name(start.recorded, start.running, now))):
        now += 1    # a restart in the same second: never overwrite a backup
    size = db.backup(path, dest)
    _info(what, f"backed up the database before migrating it from "
                f"{'an unknown release' if start.damaged else start.recorded} "
                f"to {start.running}: "
                f"{dest} ({size:,} bytes)")
    return dest


# --- `patchbay restore` (#328) ------------------------------------------

_HELD: dict[str, int] = {}      # in-use locks this process holds, by data directory
_TABLES = ("devices", "interfaces", "links")    # in every release's schema


def hold(db_path: str, what: str, wait: float = LOCK_WAIT) -> int | None:
    """Mark the database in use for the life of this process, for the web
    service, the poller, and `patchbay poll`: a shared lock that `patchbay
    restore` can't take exclusive. Call it before `prepare`. Returns None to
    go on, or the exit status (a restore is running; wait for it). A lock
    that can't be taken doesn't stop the start: an unwritable data directory
    stops it at `prepare`, and a file system without locks at the migration
    lock."""
    if fcntl is None:
        return None
    directory = os.path.dirname(os.path.abspath(db_path))
    if directory in _HELD:
        return None
    lock = os.path.join(directory, IN_USE_NAME)
    try:
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:
        if os.path.isdir(directory):    # else the database can't be made either
            print(f"[warn] {what}: can't open {lock} ({e.strerror or e}), so "
                  f"`patchbay restore` can't see that this process has the "
                  f"database open", file=sys.stderr, flush=True)
        return None
    deadline = time.monotonic() + wait
    try:
        while not _try_lock(fd, shared=True):
            if time.monotonic() >= deadline:
                os.close(fd)
                return _fail(what, f"`patchbay restore` has held the database for "
                                   f"{wait:.0f}s. Start again once it finishes.")
            time.sleep(0.2)
    except OSError:     # no locks on this file system: the migration lock says so
        os.close(fd)
        return None
    _HELD[directory] = fd   # never closed: the lock ends with the process
    # no restore runs while this lock is held: a staging copy is a leftover
    # of one that was cut off, a whole database with the password hash in it
    with contextlib.suppress(OSError):
        _drop_staging(os.path.abspath(db_path) + STAGING_SUFFIX)
    return None


def not_a_database(path: str) -> str | None:
    """Why `path` isn't a patchbay database, or None when it is. Reads only."""
    if not os.path.isfile(path):
        return f"{path} is not a file"
    try:
        # trusted_schema is off there: a crafted file's views and triggers
        with contextlib.closing(readonly.connect(path, 30)) as conn:
            verdict = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if verdict != "ok":
                return f"{path} failed its integrity check: {verdict}"
            have = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
    except readonly.CantRollBack as e:
        return (f"{path} can't be read: {e}. If it is on a read-only mount, copy it "
                f"and its -journal file into the data directory first")
    except sqlite3.Error as e:
        return (f"{path} is not a SQLite database that can be read ({e}). If it "
                f"is on a read-only mount, copy it into the data directory first")
    missing = [t for t in _TABLES if t not in have]
    if missing:
        return f"{path} is a SQLite database, but not a patchbay one (no {', '.join(missing)} table)"
    return None


def _recorded(db_path: str) -> str | None:
    """The release the database records; None when it can't be read."""
    try:
        return _state(db_path)
    except sqlite3.Error:
        return None


def _left_open(db_path: str) -> bool:
    """After a restore: whether another process still has the database open.
    Writes what a -wal holds into the file first. Never removes a file: SQLite
    removes the -wal and -shm itself when the last connection closes, and
    only it can tell that it is the last. A process that doesn't hold the
    in-use lock (a release from before it, `patchbay mcp`) may have them
    open, idle, and removed under it they lose its writes and corrupt the
    database."""
    if not os.path.exists(db_path + "-wal"):
        return False    # not a WAL database, or no one else has it open
    with contextlib.suppress(sqlite3.Error):
        with contextlib.closing(sqlite3.connect(db_path, timeout=3)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    return os.path.exists(db_path + "-wal")


def _say_signin(notes: list[str], with_backup_signin: bool) -> None:
    print("sign-in state: " + "; ".join(notes)
          + ("" if with_backup_signin else ". `--with-backup-signin` takes the backup's instead"))


def _settle(db_path: str, *, end_wizard: bool) -> None:
    """What a restored database needs before a service uses it: `db.note_restored`,
    as after a restore on the setup page, and with `end_wizard`, no setup wizard
    (#358). Best effort: without it, Settings shows old statuses until the next
    poll, and a wizard left over offers screens and changes nothing."""
    try:
        with contextlib.closing(sqlite3.connect(db_path, timeout=30)) as conn:
            conn.execute("PRAGMA trusted_schema = OFF")     # it holds the backup's schema now
            db.note_restored(conn)
            if end_wizard:
                wizard.clear(conn)
            conn.commit()
    except sqlite3.Error as e:
        print(f"note: couldn't clear what the backup says about the engines ({e}). Settings can "
              f"show device statuses from before the restore until the next poll"
              + (", and a setup wizard, which you can skip" if end_wizard else ""))


def run_restore(db_path: str, file: str | None, pre_upgrade: bool,
                with_backup_signin: bool = False) -> int:
    """`patchbay restore`: put `file`, or the newest pre-upgrade backup, back
    as the database. Returns the exit status. By default the database keeps
    its own sign-in state (#382); `with_backup_signin` takes the backup's,
    except that a backup without a password leaves the live one.
    See the module doc."""
    what = "restore"
    done = Restored([])
    db_path = os.path.abspath(db_path)
    directory = os.path.dirname(db_path)
    if bool(file) == pre_upgrade:
        return _fail(what, "give a backup FILE, or --pre-upgrade, not both and not neither")
    if pre_upgrade:
        backup = newest(backup_dir(db_path),
                        _recorded(db_path) if os.path.exists(db_path) else None)
        if backup is None:
            return _fail(what, f"no pre-upgrade backup in {backup_dir(db_path)}. "
                               f"Restore a backup of your own with `patchbay restore FILE`.")
        # Run twice, the newest backup of the release that the database now
        # records would take it back one more upgrade. Not while the
        # database is still as the last restore left it.
        last = _restored(db_path)
        if last is not None and last != backup:
            print(f"{db_path} is still as {last} left it: a restore put that "
                  f"backup back, and nothing has written to the database since. "
                  f"Nothing was changed. To go back one more upgrade, run "
                  f"`patchbay restore {backup}`.")
            return 0
        if passed := _passed_over(backup):
            print(f"passed over the newer {passed}: its release record is damaged or missing, "
                  f"so it may be from after the upgrade. To restore that one instead, run "
                  f"`patchbay restore {shlex.quote(passed)}`")
    else:
        backup = os.path.abspath(file)
    problem = not_a_database(backup)
    if problem:
        return _fail(what, f"{problem}. Nothing was changed.")
    if os.path.exists(db_path) and os.path.samefile(backup, db_path):
        return _fail(what, f"{backup} is the database itself")
    if os.path.realpath(backup) in _scratch(db_path):
        return _fail(what, f"{backup} is a working copy that a restore left behind, and "
                           f"the next restore replaces it. Copy it to another name "
                           f"first if you want to restore it. Nothing was changed.")
    from .config import environment
    from .stack import run_earlier, stop_command
    start = release.assess(backup)
    if start.too_old:   # no start of this release could use it (#441)
        flag = " --with-backup-signin" if with_backup_signin else ""
        steps = run_earlier(environment(), release.FLOOR_TAG,
                            f"patchbay restore{flag} {shlex.quote(backup)}")
        return _fail(what, (
            f"{backup} {release.why_too_old(start.recorded)}. Nothing was changed. Restore it "
            f"with patchbay {release.FLOOR_MINOR}, start that, and let it poll once. Then install "
            f"{release.__version__} again. {steps}"))
    if start.incomplete:
        return _fail(what, f"{backup}: {start.refusal}")
    stop = ("Stop the web service and the poller, then run it again: "
            f"`{stop_command(environment())}`.")
    try:
        fd = os.open(os.path.join(directory, IN_USE_NAME), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:
        return _fail(what, f"can't open the lock in {directory}: {e}. Nothing was changed.")
    try:
        try:
            free = _try_lock(fd)
        except OSError as e:
            return _fail(what, f"can't lock {IN_USE_NAME} ({e.strerror or e}); keep "
                               f"the data directory on a local file system")
        if not free:
            return _fail(what, f"the web service or the poller has the database "
                               f"open. {stop} Nothing was changed.")
        try:
            with _locked(directory, what, 30.0, ceiling=30.0):
                try:
                    done = restore(backup, db_path, keep_signin=True,
                                   prefer_backup=with_backup_signin)
                except Unchanged as e:
                    return _fail(what, f"{e}. Nothing was changed.")
                except (OSError, sqlite3.Error) as e:
                    left = (f" The database may already be replaced, and {marker_path(db_path)} "
                            f"would restore an older backup over it: remove that file "
                            f"before you start the services."
                            if os.path.exists(marker_path(db_path)) else "")
                    return _fail(what, f"restoring {backup} failed: {e}.{left}")
                # A backup of another install, or of this one, put back: its
                # devices and settings are there, so no setup wizard. Going
                # back one upgrade (a pre-upgrade backup) is the same install,
                # and keeps where its wizard stood. What it says about the
                # engines is old either way: they went on without it.
                taken_here = (os.path.dirname(backup) == backup_dir(db_path)
                              and bool(_NAME.match(os.path.basename(backup))))
                _settle(db_path, end_wizard=not taken_here)     # before the digest is noted
                still_open = _left_open(db_path)
                if taken_here:
                    _note_restored(db_path, backup, done.signin_differs)
                else:   # an earlier restore's note doesn't describe this one
                    with contextlib.suppress(OSError):
                        os.remove(_restored_path(db_path))
                if still_open:
                    _say_signin(done.notes, with_backup_signin)
                    return _fail(what, (
                        f"{db_path} is restored, but another process still has it "
                        f"open: a patchbay service of a release from before "
                        f"`patchbay restore`, or `patchbay mcp`. Stop it before you "
                        f"start the services. The restore is done: don't run it "
                        f"again."))
        except LockTimeout as e:
            return _fail(what, f"{e}. Nothing was changed.")
        finally:
            _unlock(fd)
    finally:
        os.close(fd)
    print(f"restored {db_path} from {backup}")
    m = _NAME.match(os.path.basename(backup))
    if m and _label(_recorded(db_path)) == "unrecorded":
        # taken for a damaged record, at the start of any release: not
        # necessarily before an upgrade, so say how to go back further
        print(f"that is the database as {m['to']} found it, with a damaged release record: "
              f"perhaps already migrated by {m['to']}, or still from an earlier release. The next "
              f"start treats it as its own release's")
        older = [p for p in listing(os.path.dirname(backup))
                 if _NAME.match(os.path.basename(p))["at"] < m["at"]]
        if older:
            print(f"to go back to the backup before it, run `patchbay restore "
                  f"{shlex.quote(older[0])}`")
    elif m:
        print(f"that is the database as release {m['frm']} left it, before "
              f"{m['to']} migrated it")
    _say_signin(done.notes, with_backup_signin)
    print("the key file was not touched. After the start, Settings lists any "
          "credential that the key can't read.")
    after = release.assess(db_path)
    if back := _way_back(db_path, after):   # still from a later release (#714)
        print(f"this release still refuses the restored database: {after.refusal} {back}")
    return 0
