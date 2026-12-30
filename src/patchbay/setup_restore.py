"""Restore from a backup on the setup page (#360).

A new install in setup mode (#335) can take a backup of an earlier install
and its key file instead of a first password. The setup page uploads both
with the setup code; patchbay checks them, copies the backup into the new
database, and puts the key file in its place. The install then has the
backup's sign-in state, its password and MCP token, as
`patchbay restore --with-backup-signin` takes them, and patchbay brings the
engines that the stack runs up to date (ADR-0007): the config backup
engine's device list is written at once (config_backup.write), and the next
poll adds each device on Settings that the monitoring engine lacks
(devices.restore_step), as on any new host. An engine that you run yourself
is left alone.

Nothing is replaced until every check has passed:

- the backup is a SQLite file that passes its integrity check and has
  patchbay's tables (premigrate.not_a_database), from a release that this
  one can open (ADR-0006, release.assess);
- the key file is a patchbay key, and it opens the backup's saved
  credentials (vault.readable). A backup with none needs no key file;
- the database can be copied into (premigrate._opens), and the key file's
  place can take a new file.

The upload goes to a file of mode 600 in the data directory, never the
system's temporary folder, and is removed on every path; a kill leaves one
that the web service's next start removes (`sweep`). The key file stays in
memory until it is written to the install's key file, and no other copy is
kept. Nothing here logs either one.

The page asks for the setup code first, in a small form of its own, so that a
mistyped code is answered before anything is uploaded; the upload's form then
carries the code along. That step changes nothing and saves nothing: the
upload is checked as if it hadn't been there.

The upload holds nothing until its code is right. The code is the form's
first part and is checked as soon as it ends, behind the setup page's brake;
anything else first, a wrong code, or no code within CODE_WAIT is a wrong
code, and the route keeps no more of it and ends the connection. It first
throws away a bounded part of the rest (auth.Refusal): a connection that
closes with bytes unread is reset, which can cut off the answer. Only then does
the page check the data directory's room (whose numbers a caller without the
code never sees) and take the rest, within READ_WAIT and IDLE. BUSY, one
swap at a time, is taken around `run` alone.

The swap. The web service and the poller hold the in-use lock for as long
as they run, so this restore can't take it exclusive as `patchbay restore`
does. Instead:

1. It takes the poll lease (db.claim_poll_lease, as the Poll button does),
   waiting for a running poll to finish, and keeps it fresh
   (db.lease_heartbeat), so no poll runs during the swap.
2. It migrates the upload itself (db.init), so that the database is never at
   an older schema than the processes that have it open, and writes the same
   lease into it, so that the lease holds across the swap.
3. Under the migration lock, so that no start migrates the database
   meanwhile, it checks the setup code again, puts the key file in place, and
   copies the upload into the database with premigrate.restore, which goes
   through SQLite and is safe while the poller has the file open. A failed
   copy puts the earlier key file back.
4. It does what a start does with a database (cli._start_settings), writes
   the config backup engine's list, and gives the lease back.

A backup with no stored password (its install kept the password in the env
file, or ran with sign-in off) keeps setup mode and the same code, so that a
restore never leaves the install open: the page then asks for a password.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Callable

from python_multipart.multipart import MultipartParseError, MultipartParser, parse_options_header

from . import (access, config_backup, db, managed, premigrate, readonly, release, settings_store, sources,
               vault, wizard)

BACKUP_MAX = 4 * 1024 ** 3          # the largest backup the page takes
KEY_MAX = 1000                      # vault reads no more of a key file
CODE_MAX = 64
CODE_FORM_MAX = 4096                # the form that asks for the code alone
HEADER_MAX = 1024                   # a part header's name, and its value
HEADERS_MAX = 16                    # headers in one part
PRE_CODE_MAX = 8 * 1024             # all that is read before the code is right
BODY_MAX = BACKUP_MAX + KEY_MAX + 64 * 1024     # the form around them
SPARE = 64 * 1024 ** 2              # free space to leave beyond the copies
LEASE_WAIT = 120.0                  # seconds to wait for a running poll
# How long the page reads an upload: the code part must arrive within
# CODE_WAIT seconds, before anything else is accepted; after a right code,
# the whole form within READ_WAIT; and never IDLE seconds without a byte. A
# client that stalls holds nothing, and a refusal ends the connection.
CODE_WAIT = 30.0
READ_WAIT = 2 * 3600.0
IDLE = 60.0
# What a refused upload may still send, for its answer to arrive (auth.Refusal),
# without a right code: bytes, seconds in all, seconds without a byte, and how
# many uploads at once. One with a right code keeps the limits above.
DISCARD_MAX = 64 * 1024 ** 2
DISCARD_WAIT = 10.0
DISCARD_IDLE = 2.0
DISCARD_ATONCE = 8
PREFIX = ".setup-restore-"          # the upload's name in the data directory
SUFFIXES = ("", "-journal", "-wal", "-shm")
SQLITE_MAGIC = b"SQLite format 3\x00"

log = logging.getLogger(__name__)

# one swap at a time, and no password set during one (auth's setup routes).
# Taken only after a right code, around `run`: an upload never holds it
BUSY = threading.Lock()
MARK_KEY = "setup_restore"          # in the staged copy only: tells a done copy from none


class Refused(Exception):
    """The restore stopped before it replaced anything. The text is a
    sentence for the page, which names no secret."""


class WrongCode(Refused):
    def __init__(self) -> None:
        super().__init__("That setup code is wrong.")


def data_dir(db_path: str) -> str:
    return os.path.dirname(os.path.abspath(db_path))


def sweep(db_path: str, key_path: str | None = None) -> None:
    """Remove what a kill left behind: uploads, and a key file's temporary
    copy (`vault.replace_key` and `vault.create` write `<key>.<hex>.tmp`).
    The web service calls it at its start, before it serves the page."""
    found = [(data_dir(db_path), lambda n: n.startswith(PREFIX))]
    if key_path:
        base = os.path.basename(key_path)
        tmp = re.compile(re.escape(base) + r"\.[0-9a-f]{16}\.tmp")
        found.append((os.path.dirname(os.path.abspath(key_path)), lambda n: bool(tmp.fullmatch(n))))
    for folder, match in found:
        with contextlib.suppress(OSError):
            for name in os.listdir(folder):
                if match(name):
                    with contextlib.suppress(OSError):
                        os.remove(os.path.join(folder, name))


def code_ok(db_path: str, code: str) -> bool:
    """Whether the database is in setup mode and `code` is its pending code.
    Spends nothing: the restore checks it again just before the swap."""
    try:
        with contextlib.closing(db.open_existing(db_path, 10)) as conn:
            return _code_ok(conn, code)
    except sqlite3.Error:
        return False


def _code_ok(conn: sqlite3.Connection, code: str) -> bool:
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (access.CODE_KEY,)).fetchone()
    return access.read(conn).setup and row is not None and access.code_matches(code, row[0])


# --- the upload ------------------------------------------------------------------

class Upload:
    """The setup page's multipart form, read as it arrives. The setup code is
    the first part, and is checked as soon as it ends: a wrong one, or any
    other part first, raises WrongCode, and only after a right one is the
    data directory's room checked (its numbers are no business of a caller
    without the code) and anything else accepted. Then the backup, written to
    a file of mode 600 in the data directory, and the key file, kept in
    memory. Call `feed` with each chunk, then `finish`, and `discard` on
    every path. `verified` says the code was right."""

    def __init__(self, db_path: str, content_type: str, length: int,
                 check_code: Callable[[str], bool]) -> None:
        try:
            kind, params = parse_options_header(content_type or "")
            boundary = params.get(b"boundary")
            if kind != b"multipart/form-data" or not boundary:
                raise ValueError(kind)
            self._parser = MultipartParser(boundary, {
                "on_part_begin": self._begin,
                "on_header_field": lambda d, s, e: self._grow(self._field, d[s:e]),
                "on_header_value": lambda d, s, e: self._grow(self._value, d[s:e]),
                "on_header_end": self._header,
                "on_headers_finished": self._headers_done,
                "on_part_data": self._data,
                "on_part_end": self._end,
            }, max_size=BODY_MAX, max_header_count=HEADERS_MAX)
        except (ValueError, TypeError):
            raise Refused("The upload isn't the setup page's form.") from None
        self.length = length
        self.received = 0               # bytes of the body that have arrived
        self.verified = False
        self._fed = 0                   # bytes fed, counted until the code is right
        self.db_path = os.path.abspath(db_path)
        self.path = os.path.join(data_dir(db_path), f"{PREFIX}{secrets.token_hex(8)}.db")
        self.code: str | None = None
        self.key: bytes | None = None
        self.size = 0
        self._check = check_code
        self._fd: int | None = None
        self._seen: set[str] = set()
        self._name: str | None = None
        self._field, self._value = bytearray(), bytearray()
        self._headers: dict[str, bytes] = {}
        self._count = 0
        self._text = bytearray()

    def room(self) -> None:
        """Refuse an upload that the data directory has no room for: the upload,
        and the database that it becomes. Only after a right code."""
        length = self.length
        free = shutil.disk_usage(data_dir(self.db_path)).free
        if free < 2 * length + SPARE:
            raise Refused(f"The data directory has {free // 1024 ** 2} MiB free, and a restore "
                          f"of this upload needs about {(2 * length + SPARE) // 1024 ** 2} MiB.")

    def feed(self, chunk: bytes) -> None:
        """Until the code is right, at most PRE_CODE_MAX bytes in all, fed a
        KiB at a time, so the check lands mid-chunk; then the rest at once."""
        try:
            while chunk and not self.verified:
                if self._fed >= PRE_CODE_MAX:
                    raise WrongCode()
                piece = chunk[:min(1024, PRE_CODE_MAX - self._fed)]
                self._fed += len(piece)
                chunk = chunk[len(piece):]
                self._parser.write(piece)
            if chunk:
                self._parser.write(chunk)
        except MultipartParseError:
            raise self._too_much() from None    # before the code: a wrong code
        except OSError as e:
            raise Refused(f"patchbay couldn't write the upload in the data directory: "
                          f"{e.strerror or type(e).__name__}.") from None

    def finish(self) -> None:
        try:
            self._parser.finalize()
        except MultipartParseError:
            raise Refused("The upload isn't the setup page's form.") from None
        except OSError as e:
            raise Refused(f"patchbay couldn't write the upload in the data directory: "
                          f"{e.strerror or type(e).__name__}.") from None
        if not self.verified:
            raise WrongCode()
        if self._name is not None:
            raise Refused("The upload ended early. Try again.")
        if not self.size:
            raise Refused("Choose the backup to restore.")

    def discard(self) -> None:
        self._close()
        for suffix in SUFFIXES:
            with contextlib.suppress(FileNotFoundError):
                os.remove(self.path + suffix)
        self.key = None

    def _close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def _too_much(self) -> Refused:
        return Refused("The upload isn't the setup page's form.") if self.verified \
            else WrongCode()

    # the parser's callbacks
    def _grow(self, buf: bytearray, data: bytes) -> None:
        buf.extend(data)
        if len(buf) > HEADER_MAX:
            raise self._too_much()

    def _begin(self) -> None:
        self._headers, self._name, self._count = {}, None, 0
        self._text = bytearray()

    def _header(self) -> None:
        self._count += 1
        if self._count > HEADERS_MAX:
            raise self._too_much()
        self._headers[bytes(self._field).decode("latin-1").strip().lower()] = bytes(self._value)
        self._field, self._value = bytearray(), bytearray()

    def _headers_done(self) -> None:
        kind, params = parse_options_header(self._headers.get("content-disposition", b""))
        name = params.get(b"name", b"").decode("utf-8", "replace")
        if kind != b"form-data" or name not in ("code", "backup", "key") or name in self._seen:
            raise Refused("The upload isn't the setup page's form.")
        if name != "code" and not self.verified:
            raise WrongCode()       # the code comes first, and must be right
        if name == "backup":
            self._fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                               | getattr(os, "O_NOFOLLOW", 0), 0o600)
            os.fchmod(self._fd, 0o600)      # whatever the umask did
        self._seen.add(name)
        self._name = name

    def _data(self, data: bytes, start: int, end: int) -> None:
        if self._name == "backup":
            self.size += end - start
            if self.size > BACKUP_MAX:
                raise Refused(f"The backup is larger than {BACKUP_MAX // 1024 ** 3} GiB. "
                              "Restore it from the host with `patchbay restore` instead.")
            view = memoryview(data)[start:end]
            while view:
                view = view[os.write(self._fd, view):]
            return
        self._text.extend(data[start:end])
        if len(self._text) > (KEY_MAX if self._name == "key" else CODE_MAX):
            if self._name == "key":
                raise Refused("That isn't a patchbay key file: choose the patchbay.key "
                              "that you copied from the install that made the backup.")
            raise WrongCode()

    def _end(self) -> None:
        if self._name == "code":
            self.code = bytes(self._text).decode("utf-8", "replace")
            if not self._check(self.code):
                raise WrongCode()
            self.verified = True
            self.room()
        elif self._name == "key":
            self.key = bytes(self._text) or None    # no file chosen: an empty part
        elif self._name == "backup":
            os.fsync(self._fd)
            self._close()
        self._text = bytearray()
        self._name = None


# --- the checks ------------------------------------------------------------------

def _check_backup(path: str) -> release.Start:
    """Refuse a file that isn't a patchbay database this release can open."""
    with open(path, "rb") as f:
        if f.read(len(SQLITE_MAGIC)) != SQLITE_MAGIC:
            raise Refused("The backup isn't a SQLite database. Choose a file that "
                          "`patchbay backup`, Back up now, or a scheduled backup wrote.")
    problem = premigrate.not_a_database(path)
    if problem:
        # the hint about a read-only mount is for `patchbay restore`, not an upload
        raise Refused(problem.replace(path, "The backup").split(" If it is on a read-only")[0]
                      .rstrip(".") + ".")
    start = release.assess(path)
    if start.too_old:
        raise Refused(
            f"The backup {release.why_too_old(start.recorded)}. Nothing was changed. If the install "
            f"that made it still runs, upgrade that install to {release.FLOOR_MINOR}, let it poll "
            f"once, and choose a new backup of it here. If not, make a new install of patchbay "
            f"{release.FLOOR_MINOR} with an empty data directory, restore this backup on its setup "
            f"page, let it poll once, and then upgrade it to {release.__version__}.")
    if start.refusal:
        made_by = release.parse(start.recorded or "")
        if made_by and made_by > release.parse(start.running):
            # this install has no pre-upgrade backup to name, as a start would
            later = ".".join(map(str, made_by))
            raise Refused(
                f"patchbay can't open this backup: patchbay {later} made it, and this release "
                f"({start.running}) can't go back to it. Install patchbay {later} or a later "
                "release, or choose a backup made before that upgrade.")
        raise Refused(f"patchbay can't open this backup: {start.refusal}")
    return start


def _check_key(path: str, raw: bytes | None) -> tuple[bytes | None, int, int]:
    """The key to install, and how many of the backup's saved values it opens
    out of how many there are. A backup with saved values needs a key that
    opens at least one; one with none needs no key."""
    key = None
    if raw is not None:
        try:
            key = vault.parse_key(raw)
        except vault.KeyProblem:
            raise Refused("That isn't a patchbay key file: choose the patchbay.key "
                          "that you copied from the install that made the backup.") from None
    with contextlib.closing(readonly.connect(path, 10)) as conn:
        opened, total = vault.readable(conn, key)
    if total and key is None:
        raise Refused(f"The backup holds {total} saved credential{'s' if total > 1 else ''} "
                      "that only its key file opens: choose the key file too.")
    if total and not opened:
        raise Refused("This key file doesn't open the backup's saved credentials: it is "
                      "from another install, or from before the key file was replaced.")
    return key, opened, total


def _check_key_place(key_path: str) -> None:
    folder = os.path.dirname(os.path.abspath(key_path))
    if os.path.islink(key_path):
        raise Refused(f"The key file {key_path} is a link, so patchbay doesn't replace "
                      "it. Restore from the host with `patchbay restore` instead.")
    if not os.access(folder, os.W_OK | os.X_OK):
        raise Refused(f"patchbay can't write the key file in {folder}. Restore from the "
                      "host with `patchbay restore` instead.")


# --- the swap --------------------------------------------------------------------

@dataclass(frozen=True)
class Done:
    """What the restore did, for the page. Names no secret."""
    recorded: str | None        # the release that last migrated the backup
    setup_kept: bool            # the backup had no password: still in setup mode
    opened: int                 # saved values that the key opens
    sealed: int                 # saved values in the backup
    monitor: str | None         # managed, waiting (for the stack's link), yours, or None
    devices: int                # devices on Settings with an SNMP credential
    config: config_backup.Status | None
    # what the backup's install polled and this one doesn't, by where it had it:
    missing: tuple[str, ...] = ()   # its env file, or its services' environment
    engines: tuple[str, ...] = ()   # its stack, which ran the engine itself
    unsure: tuple[str, ...] = ()    # one of those two: its services didn't note which


def _claim(db_path: str, owner: str, wait: float) -> None:
    deadline = time.monotonic() + wait
    with contextlib.closing(db.open_existing(db_path, 5)) as conn:
        while db.claim_poll_lease(conn, owner) != db.LEASE_CLAIMED:
            if time.monotonic() >= deadline:
                raise Refused("A poll is still running. Try again in a minute.")
            time.sleep(1.0)


def _release(db_path: str, owner: str) -> None:
    with contextlib.suppress(sqlite3.Error):
        with contextlib.closing(db.open_existing(db_path, 5)) as conn:
            db.release_poll_lease(conn, owner)


def _stage(path: str, owner: str, live_code: str,
           env_lists: dict[str, dict[str, bool]] | None = None) -> tuple[bool, dict[str, str]]:
    """Make the upload the database to copy in: migrated to this release, with
    this restore's poll lease, none of the old engine's restore state, and a
    pending setup code when it has no password. `env_lists` is what this
    install's services have in their environments: the poller keeps running, so
    it doesn't start again to say so (#672). Returns whether setup stays, and
    `_had`: a backup has no env file and no engine, so those aren't in it."""
    with contextlib.closing(sqlite3.connect(path, timeout=10)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA trusted_schema = OFF")     # before db.init reads or migrates it
        db.init(conn)
        conn.execute("BEGIN IMMEDIATE")
        db.note_restored(conn)      # a refusal by the old engine says nothing about this one
        db.set_state(conn, db.POLL_LEASE, json.dumps(
            {"owner": owner, "until": db.now() + db.POLL_LEASE_TTL}))
        db.set_state(conn, MARK_KEY, owner)
        had = _had(conn)
        _own_env_lists(conn, env_lists or {})
        has_password = bool((conn.execute("SELECT value FROM app_state WHERE key = ?",
                                          (access.HASH_KEY,)).fetchone() or [""])[0])
        if has_password:
            conn.execute("DELETE FROM app_state WHERE key = ?", (access.CODE_KEY,))
        else:
            conn.execute("DELETE FROM app_state WHERE key IN (?, ?, ?)",
                         (access.HASH_KEY, access.SET_KEY, access.CODE_KEY))
            db.set_state(conn, access.CODE_KEY, live_code)
        conn.commit()
    return not has_password, had


ENV, ENGINE, UNSURE = "env", "engine", "unsure"


def _had(conn: sqlite3.Connection) -> dict[str, str]:
    """The sources that the backup's install polled and that its database
    doesn't hold, each with where that install had them. A service never notes
    an engine that the stack runs (settings_store.note_env_sources), so one
    that was polled and that neither service noted was the stack's own. While
    a service hasn't noted anything, that can't be told."""
    lists = settings_store.env_lists(conn)
    noted = {n for who, names in lists.items() if who != settings_store.EARLIER for n in names}
    engines = {source for source, _ in managed.ROLES.values()}
    try:
        engines -= {e["source"] for e in settings_store.read(conn).doc.get("sources", ())}
    except settings_store.DeclarationReadError:
        engines = set()     # can't tell; Settings says what is wrong
    owned = db.get_state(conn, settings_store.SOURCES_MOVED)
    known = owned or {settings_store.WEB, settings_store.POLLER} <= set(lists)
    out = {n: ENV for n in settings_store.sources_in_use(conn)}
    for n in engines & (set(out) | set(db.saved_configured_sources(conn) or ())):
        if n not in noted:
            out[n] = ENGINE if known else UNSURE
    return out


def _own_env_lists(conn: sqlite3.Connection, lists: dict[str, dict[str, bool]]) -> None:
    """Replace what the backup says about its host's environments with `lists`,
    this host's own. What a `patchbay poll` had there says nothing about this
    host, and would hold the sources back until someone goes on without them.

    While this host's poller hasn't noted anything, what the backup says about
    the services stays, or the web service could move the sources before the
    poller says which ones it has. The poller's first note replaces it."""
    keep = () if settings_store.POLLER in lists else (settings_store.POLLER,
                                                       settings_store.EARLIER)
    for who in settings_store.env_lists(conn):
        if who not in keep:
            conn.execute("DELETE FROM app_state WHERE key = ?",
                         (settings_store.ENV_SOURCES + who,))
    for who, names in lists.items():
        db.set_state(conn, settings_store.ENV_SOURCES + who, json.dumps(names))


def _put_key(key_path: str, key: bytes) -> bytes | None:
    """Put `key` in the install's key file; return what was there, to put
    back if the copy fails (in memory only)."""
    old = None
    with contextlib.suppress(FileNotFoundError):
        with open(key_path, "rb") as f:
            old = f.read(KEY_MAX + 1)
    try:
        vault.replace_key(key_path, key)
    except OSError as e:
        raise Refused(f"patchbay can't write the key file {key_path}: "
                      f"{e.strerror or type(e).__name__}. Nothing was changed.") from None
    return old


def _take_back_key(key_path: str, old: bytes | None) -> None:
    with contextlib.suppress(OSError):
        if old is None:
            os.remove(key_path)
        else:
            vault.replace_key(key_path, old, check=False)


def run(settings, upload: Upload, env) -> Done:
    """Check the upload, then swap it in (see the module doc). Raises Refused
    when nothing was replaced."""
    db_path = os.path.abspath(settings.db_path)
    key_path = vault.key_file(env)
    start = _check_backup(upload.path)
    key, opened, total = _check_key(upload.path, upload.key)
    if key is not None:
        _check_key_place(key_path)
    if not premigrate._opens(db_path):
        raise Refused("patchbay can't open its own database to copy the backup into. "
                      "Restore from the host with `patchbay restore` instead.")
    owner = db.lease_owner("setup-restore")
    _claim(db_path, owner, LEASE_WAIT)
    try:
        with db.lease_heartbeat(db_path, owner):
            with contextlib.closing(db.open_existing(db_path, 10)) as conn:
                row = conn.execute("SELECT value FROM app_state WHERE key = ?",
                                   (access.CODE_KEY,)).fetchone()
                lists = settings_store.env_lists(conn)
            if row is None or not row[0]:
                raise Refused("Setup is over: sign in instead.")
            try:
                setup_kept, had = _stage(upload.path, owner, row[0], lists)
            except sqlite3.Error as e:
                raise Refused(f"patchbay can't prepare the backup ({e}). Nothing was "
                              "changed.") from None
            try:
                with premigrate._locked(data_dir(db_path), "setup restore", 30.0, ceiling=30.0):
                    _swap(db_path, key_path, key, upload, owner)
            except premigrate.LockTimeout as e:
                raise Refused(f"{e}. Nothing was changed; try again.") from None
            # replaced: from here on, nothing may raise Refused
            monitor, devices, config = _after(db_path, env)
            missing = _missing(had, lists)
    finally:
        _release(db_path, owner)
    return Done(start.recorded, setup_kept, opened, total, monitor, devices, config,
                *(tuple(n for n in missing if had[n] == where) for where in (ENV, ENGINE, UNSURE)))


def _copied(db_path: str, owner: str) -> bool:
    """Whether the database is the staged copy now: only that has the mark."""
    try:
        with contextlib.closing(db.open_existing(db_path, 30)) as conn:
            row = conn.execute("SELECT value FROM app_state WHERE key = ?",
                               (MARK_KEY,)).fetchone()
    except sqlite3.Error:
        return True     # can't tell: never take the key back from a copied database
    return row is not None and row[0] == owner


def _swap(db_path: str, key_path: str, key: bytes | None, upload: Upload, owner: str) -> None:
    """Under the migration lock: the code again, the key, then the copy."""
    with contextlib.closing(db.open_existing(db_path, 10)) as conn:
        if not _code_ok(conn, upload.code or ""):
            raise Refused("Setup ended while the backup uploaded: sign in instead.")
    # the lease that the copy carries starts its time now, not at staging
    with contextlib.closing(sqlite3.connect(upload.path, timeout=10)) as staged:
        staged.execute("PRAGMA trusted_schema = OFF")
        db.set_state(staged, db.POLL_LEASE, json.dumps(
            {"owner": owner, "until": db.now() + db.POLL_LEASE_TTL}))
        staged.commit()
    old = _put_key(key_path, key) if key is not None else None
    try:
        premigrate.restore(upload.path, db_path)
    except (OSError, sqlite3.Error) as e:
        if not _copied(db_path, owner):
            if key is not None:
                _take_back_key(key_path, old)
            raise Refused(f"patchbay couldn't copy the backup into its database ({e}). "
                          "Nothing was changed.") from None
        # the copy is in: what failed after it (the file's mode, an old
        # migration marker) mustn't part the database from its key
        log.warning("setup restore: the backup is in place, but %s", e)
    with contextlib.suppress(sqlite3.Error):
        with contextlib.closing(db.open_existing(db_path, 10)) as conn:
            conn.execute("PRAGMA trusted_schema = OFF")     # it holds the backup's schema now
            db.claim_poll_lease(conn, owner)        # renewed at once after a long copy
            conn.execute("DELETE FROM app_state WHERE key = ?", (MARK_KEY,))
            # the backup has its devices and settings: no setup wizard (#358)
            wizard.clear(conn)
            conn.commit()
    # again on its own, in case the step above couldn't write
    try:
        with contextlib.closing(db.open_existing(db_path, 10)) as conn:
            wizard.clear(conn)
            conn.commit()
    except sqlite3.Error as e:
        log.warning("setup restore: couldn't end the setup wizard (%s)", e)
    # an earlier restore's note doesn't describe this one (premigrate.run_restore)
    with contextlib.suppress(OSError):
        os.remove(premigrate._restored_path(db_path))


def _missing(had: dict[str, str], lists: dict[str, dict[str, bool]]) -> tuple[str, ...]:
    """Which of `had` no service of this install has, nor the stack's engines."""
    from .config import load_settings
    settings = load_settings()
    if not settings.declarations_readable:
        return ()       # can't tell
    here = {n for names in lists.values() for n in names} | {m.source for m in settings.managed}
    return tuple(sorted(n for n in had.keys() - here if not sources.complete(n, vars(settings))))


def _after(db_path: str, env) -> tuple[str | None, int, config_backup.Status | None]:
    """What the services do with a database at their start (modes, the
    settings' seeding, old webhook URLs encrypted), then the config backup
    engine's list. Never raises: the backup is in place. Returns the
    monitoring engine (managed, waiting, yours, or None), the devices that the next
    poll adds to it, and what happened to the config backup engine's list."""
    from .cli import _start_settings
    from .config import load_settings
    access.forget()
    _start_settings(settings_store.WEB)
    monitor, devices, config = None, 0, None
    try:
        settings = load_settings()
        for m in settings.managed:
            if m.role == "monitor":
                monitor = {"polled": "managed", "waiting": "waiting"}.get(m.state)
        if monitor is None and settings.librenms_url:
            monitor = "yours"
        with contextlib.closing(db.open_existing(db_path, 30)) as conn:
            conn.row_factory = sqlite3.Row
            devices = sum(1 for d in settings_store.read(conn).doc.get("devices", ())
                          if "snmp" in d)
            if config_backup.engine_managed(settings):
                config = config_backup.write(conn, env, settings)
    except (sqlite3.Error, settings_store.DeclarationReadError) as e:
        config = config_backup.Status("unreachable", f"patchbay couldn't read its settings "
                                      f"({e}); the next poll tries again.")
    return monitor, devices, config
