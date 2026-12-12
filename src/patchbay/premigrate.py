"""Back up the database before a release migrates it, and restore the backup
if the migration fails (#325, ADR-0006).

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

The web service and the poller start together. They share one lock, an
`flock` on `.migrate.lock` in the data directory, which works across
containers that share the data bind mount. The one that gets it backs up and
migrates; the other waits (bounded), looks again, sees nothing to migrate,
and goes on. If the wait runs out, it stops with status 1 and changes nothing.
A new database takes the same lock, with no backup, so a peer never sees it half made.

The backups are a contract with `patchbay restore` (#328), which an earlier
or a later release may run, so the folder and the name stay stable:

    <data dir>/backups/pre-upgrade-<from>-to-<to>-<YYYYmmddTHHMMSSZ>.db

`<from>` is the release that last migrated the database, or `unrecorded` for
a database from before the record; `<to>` is the release that took the backup;
the time is UTC. Use `newest(directory)` to find the one to restore. Only
files with this name are ever removed, and only the oldest ones beyond `KEEP`;
a backup that `patchbay backup` or a schedule wrote never matches.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import re
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timezone
from typing import Iterator

from . import db, release

KEEP = 3
LOCK_WAIT = 120.0           # seconds to wait for a peer that is migrating
LOCK_NAME = ".migrate.lock"
BACKUP_DIR = "backups"
PREFIX = "pre-upgrade-"
_NAME = re.compile(r"^pre-upgrade-(?P<frm>[^/]+?)-to-(?P<to>[^/]+?)-"
                   r"(?P<at>\d{8}T\d{6}Z)\.db$")


class LockTimeout(Exception):
    """The lock wasn't taken: a peer held it too long, or it can't be opened."""


def backup_dir(db_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), BACKUP_DIR)


def backup_name(recorded: str | None, running: str, now: float | None = None) -> str:
    stamp = datetime.fromtimestamp(time.time() if now is None else now,
                                   timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{PREFIX}{recorded or 'unrecorded'}-to-{running}-{stamp}.db"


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


def prune(directory: str, keep: int = KEEP) -> list[str]:
    """Remove all but the newest `keep` pre-upgrade backups; returns what it removed."""
    gone = []
    for path in listing(directory)[keep:]:
        try:
            os.remove(path)
            gone.append(path)
        except OSError:
            pass
    return gone


def restore(backup_path: str, db_path: str) -> None:
    """Replace the database with a copy of the backup: remove the -wal, -shm,
    and -journal leftovers, then swap the file in, mode 600. The backup stays.
    The caller makes sure nothing has the database open. Raises OSError."""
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


@contextlib.contextmanager
def _locked(directory: str, what: str, wait: float) -> Iterator[None]:
    try:
        fd = os.open(os.path.join(directory, LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:    # an unwritable data directory
        raise LockTimeout(f"can't take the migration lock in {directory}: {e}")
    try:
        deadline = time.monotonic() + wait
        told = False
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise LockTimeout(
                        f"another patchbay process held the migration lock "
                        f"({os.path.join(directory, LOCK_NAME)}) for {wait:.0f}s")
                if not told:
                    print(f"[wait]  {what}: another patchbay process is backing up and "
                          f"migrating the database; waiting up to {wait:.0f}s",
                          file=sys.stderr, flush=True)
                    told = True
                time.sleep(0.2)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _fail(what: str, message: str) -> int:
    print(f"[fail] {what}: {message}", file=sys.stderr, flush=True)
    return 1


def prepare(path: str, what: str, *, create: bool = True,
            wait: float = LOCK_WAIT) -> int | None:
    """See the module doc. Returns None to go on, or the exit status.
    `create`: the caller creates a missing database, so a new one is made
    here, under the lock (commands that only read leave it to their own code)."""
    start = release.assess(path)
    # A refusal with no recorded release is "can't read it": a peer may be
    # migrating right now. Look again under the lock, which waits for it.
    unreadable = start.refusal is not None and start.recorded is None
    if start.refusal and not unreadable:
        return _fail(what, start.refusal)
    path = os.path.abspath(path)
    directory = os.path.dirname(path)
    new = create and start.kind == "new" and os.path.isdir(directory)
    if not (start.is_upgrade or unreadable or new):
        return None
    # A new database takes the lock too: a peer that starts mid-creation must
    # not mistake a half-built schema for an old database.
    try:
        with _locked(directory, what, wait):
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
            return _backup_and_migrate(path, what, start)
    except LockTimeout as e:
        return _fail(what, f"{e}. Nothing was changed; start again once it finishes.")


def _backup_and_migrate(path: str, what: str, start: release.Start) -> int | None:
    directory = backup_dir(path)
    last = newest(directory)
    m = _NAME.match(os.path.basename(last)) if last else None
    if (m and (m["frm"], m["to"]) == (start.recorded or "unrecorded", start.running)
            and _unchanged_since(last, path)):
        # an earlier start took this backup, and its migration failed and was
        # restored: the database is still that backup, byte for byte, so a
        # restart loop must not rotate older backups out with copies of it
        dest, size = last, os.path.getsize(last)
        print(f"[info]  {what}: reusing the backup {dest}, taken before an earlier "
              f"attempt to migrate from the same release", file=sys.stderr, flush=True)
    else:
        dest, size = _write_backup(path, what, start, directory)
        if dest is None:
            return 1
    try:
        with db.connect(path) as conn:
            conn.execute("PRAGMA busy_timeout = 30000")
            db.init(conn)
    except Exception as e:
        try:
            restore(dest, path)
        except OSError as e2:
            return _fail(what, f"the migration failed ({e}) and restoring the "
                               f"backup failed too ({e2}). The backup is {dest}.")
        return _fail(what, f"the migration failed ({e}); restored the database "
                           f"from {dest}. Nothing changed.")
    for gone in prune(directory):
        print(f"[info]  {what}: removed the older upgrade backup {gone}",
              file=sys.stderr, flush=True)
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


def _write_backup(path, what, start, directory):
    """Write the backup under a name no file has; (None, 0) after logging why not."""
    now = time.time()
    while os.path.exists(dest := os.path.join(
            directory, backup_name(start.recorded, start.running, now))):
        now += 1    # a restart in the same second: never overwrite a backup
    try:
        size = db.backup(path, dest)
    except (OSError, sqlite3.Error) as e:
        _fail(what, f"can't write the backup before the upgrade, so the "
                    f"database was not migrated: {e}")
        return None, 0
    print(f"[info]  {what}: backed up the database before migrating it from "
          f"{start.recorded or 'an unrecorded release'} to {start.running}: "
          f"{dest} ({size:,} bytes)", file=sys.stderr, flush=True)
    return dest, size
