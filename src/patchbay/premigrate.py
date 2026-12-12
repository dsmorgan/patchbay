"""Back up the database before a release migrates it, and restore the backup
if the migration fails or is cut off (#325, ADR-0006).

Every start that migrates calls `prepare(path, what)` first. It returns None
to go on, or the exit status to stop with:

* A refused move (`release.assess`) writes nothing and stops.
* A start that has nothing to migrate (a new database, the same release, a
  supported step back) returns at once and takes no backup.
* An upgrade, or a database from before the release record, takes a lock,
  writes a backup with `db.backup` (the method of `patchbay backup`), runs the
  migration itself (`db.init`), and prunes. If the backup can't be written,
  the migration doesn't run. If the migration fails, the backup replaces the
  database. Either way the start stops with status 1.

A migration can also be cut off: `docker stop` past its grace period, the
OOM killer, a power loss. So before the migration starts, `prepare` writes a
marker beside the database, `<database>.migrating`, that names the backup,
and syncs it to disk; it removes the marker once the migration has
committed. A start that finds the marker restores the named backup first,
whatever it would do next, so a database that a migration left half done is
never backed up, migrated further, or used. Then it goes on as usual, and an
upgrade reuses that backup. `restore` removes the marker too, so a backup that
`patchbay restore` (#328) puts back is never replaced at the next start.

The web service and the poller start together. They share one lock, an
`flock` on `.migrate.lock` in the data directory, which works across
containers that share the data bind mount. The one that gets it backs up and
migrates; the other waits (bounded), looks again, sees nothing to migrate,
and goes on. If the wait runs out, it stops with status 1 and changes nothing.
A new database takes the same lock, with no backup, so a peer never sees it
half made.

The backups are a contract with `patchbay restore` (#328), which an earlier
or a later release may run, so the folder and the name stay stable:

    <data dir>/backups/pre-upgrade-<from>-to-<to>-<YYYYmmddTHHMMSSZ>.db

`<from>` is the release that last migrated the database, or `unrecorded` for
a database from before the record; `<to>` is the release that took the backup;
the time is UTC. Use `newest(directory)` to find the one to restore, and
`restore(backup, database)` to put it back. Only files with this name are ever
removed, and only the oldest ones beyond `KEEP`; a backup that `patchbay
backup` or a schedule wrote never matches.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timezone
from typing import Iterator

try:
    import fcntl
except ImportError:     # Windows: a development run, never the image
    fcntl = None        # type: ignore[assignment]
    import msvcrt

from . import db, release

KEEP = 3
LOCK_WAIT = 120.0           # seconds to wait for a peer that is migrating
LOCK_NAME = ".migrate.lock"
BACKUP_DIR = "backups"
PREFIX = "pre-upgrade-"
MARKER_SUFFIX = ".migrating"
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


def newest(directory: str) -> str | None:
    """The newest pre-upgrade backup in `directory`, or None. For #328."""
    found = listing(directory)
    return found[0] if found else None


def prune(directory: str, keep: int = KEEP, *, spare: str | None = None) -> list[str]:
    """Remove all but the newest `keep` pre-upgrade backups, never `spare`
    (the one just taken, whatever a wrong clock put in its name); returns
    what it removed."""
    found = listing(directory)
    if spare in found:
        found.remove(spare)
        keep -= 1
    gone = []
    for path in found[max(keep, 0):]:
        try:
            os.remove(path)
            gone.append(path)
        except OSError:
            pass
    return gone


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


def restore(backup_path: str, db_path: str) -> None:
    """Replace the database with a copy of the backup: remove the -wal, -shm,
    and -journal leftovers, then swap the file in, mode 600, and remove the
    marker of an unfinished migration, which would otherwise restore its own
    backup over this one at the next start. The backup stays. The caller makes
    sure nothing has the database open. Raises OSError."""
    db_path = os.path.abspath(db_path)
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
        # restored file; remove them before it takes the name
        for suffix in ("-wal", "-shm", "-journal"):
            with contextlib.suppress(FileNotFoundError):
                os.remove(db_path + suffix)
        os.replace(tmp, db_path)
        os.chmod(db_path, 0o600)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.remove(tmp)
        raise
    # the restored file is in place for good before the marker that would
    # restore it again goes
    _sync_dir(os.path.dirname(db_path))
    _clear_marker(db_path)


def _try_lock(fd: int) -> bool:
    """Take the lock without waiting: True, or False when a peer holds it.
    Raises OSError when the file system can't lock at all."""
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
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


@contextlib.contextmanager
def _locked(directory: str, what: str, wait: float) -> Iterator[None]:
    lock = os.path.join(directory, LOCK_NAME)
    try:
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:    # an unwritable data directory
        raise LockTimeout(f"can't take the migration lock in {directory}: {e}")
    try:
        deadline = time.monotonic() + wait
        told = False
        while True:
            try:
                if _try_lock(fd):
                    break
            except OSError as e:    # no locks on this file system: never guess
                raise LockTimeout(f"can't lock {lock} ({e.strerror or e}); "
                                  f"keep the data directory on a local file system")
            if time.monotonic() >= deadline:
                raise LockTimeout(
                    f"another patchbay process held the migration lock "
                    f"({lock}) for {wait:.0f}s")
            if not told:
                print(f"[wait]  {what}: another patchbay process is backing up and "
                      f"migrating the database; waiting up to {wait:.0f}s",
                      file=sys.stderr, flush=True)
                told = True
            time.sleep(0.2)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def _fail(what: str, message: str) -> int:
    print(f"[fail] {what}: {message}", file=sys.stderr, flush=True)
    return 1


def _info(what: str, message: str) -> None:
    print(f"[info]  {what}: {message}", file=sys.stderr, flush=True)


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
    # A refusal with no recorded release is "can't read it": a peer may be
    # migrating right now. Look again under the lock, which waits for it.
    unreadable = start.refusal is not None and start.recorded is None
    if start.refusal and not (unreadable or cut_off):
        return _fail(what, start.refusal)
    new = create and start.kind == "new" and os.path.isdir(directory)
    if not (start.is_upgrade or unreadable or new or cut_off):
        return None
    # A new database takes the lock too: a peer that starts mid-creation must
    # not mistake a half-built schema for an old database.
    try:
        with _locked(directory, what, wait):
            reuse = None
            if os.path.exists(marker_path(path)):   # still there under the lock
                code, reuse = _recover(path, what)
                if code is not None:
                    return code
            start = release.assess(path)    # a peer may have migrated meanwhile
            if start.refusal:
                return _fail(what, start.refusal)
            if start.kind == "new" and create:
                with contextlib.suppress(Exception):    # the caller's own init reports it
                    with db.connect(path) as conn:
                        conn.execute("PRAGMA busy_timeout = 30000")
                        db.init(conn)
                return None
            if not start.is_upgrade:
                return None
            return _backup_and_migrate(path, what, start, reuse)
    except LockTimeout as e:
        return _fail(what, f"{e}. Nothing was changed; start again once it finishes.")


def _recover(path: str, what: str) -> tuple[int | None, str | None]:
    """A migration was cut off: put back the backup that its marker names.
    Returns (exit status or None, the backup restored). Under the lock."""
    marker = marker_path(path)
    if not os.path.exists(path):
        # a restore never leaves the database missing: someone removed it to
        # start again, and a fresh database is what they get
        try:
            _clear_marker(path)
        except OSError as e:
            return _fail(what, f"can't remove {marker}: {e}"), None
        _info(what, f"removed {marker}: the database it was for is gone")
        return None, None
    try:
        with open(marker, encoding="utf-8") as f:
            name = json.load(f)["backup"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        name, problem = None, f"{marker} can't be read ({e})"
    else:
        problem = None
        if not (isinstance(name, str) and _NAME.match(name)):
            name, problem = None, f"{marker} names no upgrade backup"
    backup = os.path.join(backup_dir(path), name) if name else None
    if backup and not os.path.isfile(backup):
        problem = f"the backup it took, {backup}, is missing"
    if problem:
        return _fail(what, (
            f"an earlier start was cut off while it migrated the database, so "
            f"it may be half migrated, and {problem}. Nothing was changed. "
            f"Restore a backup of your own, or remove {marker} to start on "
            f"the database as it is.")), None
    try:
        restore(backup, path)
    except OSError as e:
        return _fail(what, (
            f"an earlier start was cut off while it migrated the database, and "
            f"restoring the backup it took ({backup}) failed: {e}. The next "
            f"start tries again.")), None
    _info(what, f"an earlier start was cut off while it migrated the database; "
                f"restored it from {backup}")
    return None, backup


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
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"backup": os.path.basename(backup),
                   "from": start.recorded, "to": start.running,
                   "started": datetime.now(timezone.utc).isoformat(timespec="seconds")}, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, marker)
    _sync_dir(os.path.dirname(marker))


def _backup_and_migrate(path: str, what: str, start: release.Start,
                        reuse: str | None = None) -> int | None:
    directory = backup_dir(path)
    last = reuse or newest(directory)
    m = _NAME.match(os.path.basename(last)) if last else None
    if (m and (m["frm"], m["to"]) == (_label(start.recorded), _label(start.running))
            and _unchanged_since(last, path)):
        # an earlier start took this backup, and its migration failed or was
        # cut off and restored: the database is still that backup, byte for
        # byte, so a restart loop must not rotate older backups out with
        # copies of it
        dest = last
        _info(what, f"reusing the backup {dest}, taken before an earlier attempt "
                    f"to migrate from the same release")
    else:
        dest = _write_backup(path, what, start, directory)
        if dest is None:
            return 1
    try:
        _write_marker(path, dest, start)
    except OSError as e:
        with contextlib.suppress(OSError):
            _clear_marker(path)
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
        return _fail(what, f"the migration failed ({e}); restored the database "
                           f"from {dest}. Nothing changed.")
    try:
        _clear_marker(path)
    except OSError as e:
        # left in place, the marker would restore the backup over whatever
        # this start writes, at the next one: don't start
        return _fail(what, f"the migration finished, but {marker_path(path)} "
                           f"can't be removed ({e}). Remove it, then start again.")
    for gone in prune(directory, spare=dest):
        _info(what, f"removed the older upgrade backup {gone}")
    return None


def _digest(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _unchanged_since(backup_path: str, db_path: str) -> bool:
    """The database is still the restored backup: a restore is a byte copy,
    so any write since (even one still in a -wal file) shows."""
    try:
        if os.path.getsize(db_path + "-wal") > 0:
            return False
    except FileNotFoundError:
        pass
    except OSError:
        return False
    try:
        return _digest(backup_path) == _digest(db_path)
    except OSError:
        return False


def _write_backup(path: str, what: str, start: release.Start,
                  directory: str) -> str | None:
    """Write the backup under a name no file has; None after logging why not."""
    # what a start cut off mid-backup left; under the lock, no peer writes one
    with contextlib.suppress(OSError):
        for name in os.listdir(directory):
            if (name.endswith((".db.partial", ".db.partial-journal"))
                    and _NAME.match(name.split(".partial")[0])):
                os.remove(os.path.join(directory, name))
    now = time.time()
    while os.path.exists(dest := os.path.join(
            directory, backup_name(start.recorded, start.running, now))):
        now += 1    # a restart in the same second: never overwrite a backup
    try:
        size = db.backup(path, dest)
    except (OSError, sqlite3.Error) as e:
        _fail(what, f"can't write the backup before the upgrade, so the "
                    f"database was not migrated: {e}")
        return None
    _info(what, f"backed up the database before migrating it from "
                f"{start.recorded or 'an unrecorded release'} to {start.running}: "
                f"{dest} ({size:,} bytes)")
    return dest
