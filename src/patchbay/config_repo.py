"""The managed config backup engine's history, read from its files (#357).

When patchbay writes the engine's config (`config_backup.py`), that config
turns Oxidized's web listener off: the listener has no authentication, so
anything that reached its port could read every config. patchbay reads what
the listener served from the folder that the two share instead:

- the device list: the engine's `router.db`, which patchbay wrote (one that
  doesn't start with config_backup.MARK is never read, #470). Only the
  name, address, and model of each line are kept: the login fields, the
  enable password's included (#426), are dropped as each line is read, and
  never leave this module.
- each device's last run: the engine image's hook
  (images/config-backup/status.sh), which Oxidized runs after each device's
  run, writes one file for each device under `status/`, one line of fields
  separated by tabs: the format (1), the name, the run's status, when it
  ended (epoch seconds), and the model's name in Oxidized. Since #425, two
  more: the error's class, such as Net::SSH::HostKeyMismatch, and the SSH
  host key fingerprint that the error names. Since #682, one more: a word
  for what the error's text says when its class doesn't, `login` for too many
  refused logins. A reader takes the first five of a line with more, as the
  format allows.
- the versions and the config text: Oxidized's git repository,
  `repo/configs.git`, where the config that patchbay writes keeps it.

`RepoReader` answers in the shapes of Oxidized's web API, so the pages, the
collector, the snapshot, and the MCP tools read both through one interface
(`config_view.ApiReader` is the other side of it), and show the same data
with the same redaction (`config_view.shown_text`).

**How patchbay reads the repository: dulwich, a git library in Python.**
It reads the objects and the refs as files and runs no program, so patchbay
spawns no process and the image needs no `git`. It reads no index (the
repository is bare), takes no lock, and never fetches, packs, or collects
garbage; the `git` binary can refresh an index or take a lock even for a
read, and GIT_OPTIONAL_LOCKS=0 covers only part of that. It also has no
ownership check, so a repository that the engine's user owns opens as it is.
tests/test_config_repo.py checks that every read leaves each file of the
repository as it was, on a repository that nobody may write.

dulwich only parses here: the repository is the engine's to write, so every
object, a config, a commit, or a tree, is read by `_object`, with its size
checked before it is inflated, and the history is walked here, along one
line of commits and within one total (see "one object, read with a limit"
and `_walk`).

Config text stays in memory and is never stored (plan, decision 5). The
history index (`_index`) holds commit ids, times, authors, and messages for
each path, never text.

This module only reads.
"""
from __future__ import annotations

import os
import re
import stat
import threading
import zlib
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Mapping, NamedTuple

from dulwich.object_store import DiskObjectStore, tree_lookup_path
from dulwich.objects import Commit, ShaFile, Tree, hex_to_filename
from dulwich.diff_tree import CHANGE_ADD, CHANGE_MODIFY, tree_changes
from dulwich.refs import DiskRefsContainer

from . import config_backup, limits

REPO = os.path.join("repo", "configs.git")      # in the engine's folder (config_backup.CONFIG_TEXT)
STATUS = "status"                                # the hook's files, in the same folder
STATUS_FORMAT = "1"
LIST_MAX = 4_000_000                             # router.db, as config_backup reads it
STATUS_MAX = 4096                                # one status file
STATUS_FILES_MAX = 10_000
BLOB_MAX = limits.POLL_MAX                       # one config, for the poll: far past any switch's
PAGE_BLOB_MAX = limits.PAGE_MAX                  # one config, for a page or an MCP answer
COMMIT_MAX = 1_000_000                           # one commit: a few hundred bytes from Oxidized
TREE_MAX = 4_000_000                             # one tree: about 40 bytes for each device
WALK_MAX = 50_000                                # commits that one walk of the history reads
WALK_OBJECTS = 4 * WALK_MAX                      # objects of any kind that one walk reads
WALK_BYTES = 2_000_000_000                       # bytes that one walk inflates, in all
MESSAGE_MAX = 4096                               # of a commit's message, kept in the index
AUTHOR_MAX = 512                                 # of a commit's author line, read at all
DELTA_DEPTH = 50                                 # a packed object's chain of deltas, as git's default
INFLATE_BUDGET = 2                               # all that one read inflates: this many times the limit
_CHUNK = 65536
_OID = re.compile(r"[0-9a-f]{40}")
_ERROR = re.compile(r"[A-Za-z0-9_:]{1,128}")          # a Ruby class name, as the hook keeps it
HINTS = ("login",)                               # the words that the hook writes (#682)
_FINGERPRINT = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")  # OpenSSH's form of a key's SHA-256


class RepoProblem(Exception):
    """Why the engine's files can't be read, in words that name no secret."""


class NoConfig(LookupError):
    """The engine holds no config for the node (yet)."""


def _what(e: BaseException) -> str:
    return (e.strerror if isinstance(e, OSError) and e.strerror else type(e).__name__)


def _read_file(folder: int, name: str, most: int) -> bytes | None:
    """A regular file in the folder, None when it isn't there. Never follows
    a link: a link, a folder, or anything else raises OSError. NAME is one
    name in the folder, never a path: O_NOFOLLOW guards only a path's last
    part, so a folder on the way could be a link. Open such a folder first,
    with O_DIRECTORY and O_NOFOLLOW, and read from inside it, as `_status`
    does."""
    if "/" in name or name in ("", ".", ".."):
        raise ValueError(f"not a file's name: {name!r}")
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise IsADirectoryError(name)
        data = f.read(most + 1)
    if len(data) > most:
        raise OSError(f"{name} is too large")
    return data


def _list(data: bytes | None) -> list[tuple[str, str, str]]:
    """(name, address, model) for each device line of router.db, as Oxidized's
    CSV source reads the list that patchbay writes: fields separated by tabs,
    blank lines and lines that start with # skipped. The other fields hold the
    login and its enable password, and are dropped here."""
    out = []
    # lines end at \n alone, as Ruby's each_line ends them for Oxidized: never
    # at the other breaks that str.splitlines() knows, such as U+2028
    for raw in (data or b"").split(b"\n"):
        line = raw.removesuffix(b"\r").decode("utf-8", "replace")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) >= 3 and fields[0]:
            out.append((fields[0], fields[1], fields[2]))
    return out


def _when(epoch: int | None) -> str | None:
    """A run's end as Oxidized's web API writes it (Ruby's Time#to_s of a UTC
    time): with a literal "UTC" where the offset goes."""
    if epoch is None:
        return None
    try:
        return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (OverflowError, OSError, ValueError):
        return None


def _commit_time(epoch: int, offset_s: int) -> str:
    """A commit's time as the web API's version list writes it: with its
    offset. "" for a time that no clock can write: one bad commit costs only
    its own time."""
    try:
        return datetime.fromtimestamp(epoch, timezone(timedelta(seconds=offset_s))).strftime(
            "%Y-%m-%d %H:%M:%S %z")
    except (OverflowError, OSError, ValueError):
        return ""


class Run(NamedTuple):
    """A device's last run, as the hook recorded it."""
    status: str
    end: int | None
    model: str
    error: str = ""             # the error's class, "" without one (#425)
    presented: str = ""         # the host key fingerprint that the error names (#425)
    hint: str = ""              # "login": the text says too many refused logins (#682)


def _status(folder: int) -> dict[str, Run]:
    """name -> its last Run, from the hook's files. A file that doesn't
    parse is skipped: it tells nothing."""
    try:
        sub = os.open(STATUS, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
    except FileNotFoundError:
        return {}
    out: dict[str, Run] = {}
    try:
        for entry in sorted(os.listdir(sub))[:STATUS_FILES_MAX]:
            if entry.startswith("."):
                continue            # the hook's temporary files
            try:
                data = _read_file(sub, entry, STATUS_MAX)
            except OSError:
                continue
            fields = (data or b"").decode("utf-8", "replace").rstrip("\n").split("\t")
            if len(fields) < 5 or fields[0] != STATUS_FORMAT or fields[1] != entry:
                continue
            _, name, status, end, model = fields[:5]
            error, presented, hint = (fields[5:8] + ["", "", ""])[:3]
            ok = end.isascii() and end.isdigit() and len(end) <= 11
            out[name] = Run(status or "never", int(end) if ok else None, model,
                            error if _ERROR.fullmatch(error) else "",
                            presented if _FINGERPRINT.fullmatch(presented) else "",
                            hint if hint in HINTS else "")
    finally:
        os.close(sub)
    return out


def _author(c: Commit) -> dict:
    """The author as Rugged gives it: name, email, and time."""
    # cut first: the line is the engine's to write, and the pattern isn't linear
    text = c.author[:AUTHOR_MAX].decode("utf-8", "replace")
    m = re.fullmatch(r"(.*?)\s*<([^>]*)>\s*", text)
    name, email = (m.group(1), m.group(2)) if m else (text, "")
    return {"name": name, "email": email,
            "time": _commit_time(c.author_time, c.author_timezone)}


# --- one object, read with a limit --------------------------------------------
#
# dulwich inflates a whole object before anyone can look at its size, and the
# repository is the engine's to write. A config is read here instead: the
# size in the object's header is checked against the limit before anything
# is inflated, and the inflating itself stops one byte past what the header
# says, so a header that understates the size can't get past the limit
# either. Loose objects (what Oxidized writes) and packed ones (after a
# `git gc`), with their deltas, are read this way. A packed object's deltas
# are held while their bases are read, so one budget covers everything that
# one read inflates: the deltas and the base, at most INFLATE_BUDGET times
# the limit, and the chain is at most DELTA_DEPTH long. What a read holds at
# once stays under a few times the limit.

class _TooLarge(Exception):
    pass


class _Damaged(Exception):
    pass


class _Spent(Exception):
    """A walk read all that it may: it stops there, and says so."""


class _Total:
    """What a whole read may still inflate, in bytes and in objects: one
    walk of the history (`_Spent` when it runs out), or one config with the
    commit and the trees down to it (`_TooLarge`)."""

    def __init__(self, size: int, objects: int, error: type[Exception] = _Spent):
        self.left, self.objects, self.error = size, objects, error

    def count(self) -> None:
        if self.objects <= 0:
            raise self.error
        self.objects -= 1

    def take(self, size: int) -> None:
        if size > self.left:
            raise self.error
        self.left -= size


class _Budget:
    """What one object may still inflate, in bytes, with its deltas: the
    deltas are held while their bases are read. It also takes from the
    whole read's total, when there is one."""

    def __init__(self, most: int, total: _Total | None = None):
        self.left = INFLATE_BUDGET * most
        self.total = total

    def take(self, size: int) -> None:
        if size > self.left:
            raise _TooLarge
        self.left -= size
        if self.total is not None:
            self.total.take(size)


_TYPES = {b"commit": 1, b"tree": 2, b"blob": 3, b"tag": 4}
_OFS_DELTA, _REF_DELTA = 6, 7


def _inflate(d, feed: bytes, read, out: bytearray, size: int) -> bytes:
    """The rest of one zlib stream, which must inflate to exactly `size`
    bytes in all: never more than one byte past that is inflated."""
    while True:
        if len(out) > size:
            raise _Damaged("an object is longer than its header says")
        if d.eof:
            break
        if not feed:
            feed = read(_CHUNK)
        if not feed:
            got = d.decompress(b"", size + 1 - len(out))
            if not got and not d.eof:
                raise _Damaged("an object ends early")
            out += got
            continue
        out += d.decompress(feed, size + 1 - len(out))
        feed = d.unconsumed_tail
    if len(out) != size:
        raise _Damaged("an object is shorter than its header says")
    return bytes(out)


def _open_object_file(path: str):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    f = os.fdopen(fd, "rb")
    if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
        f.close()
        raise _Damaged("an object isn't a file")
    return f


def _loose(path: str, most: int, budget: _Budget) -> tuple[int, bytes]:
    with _open_object_file(path) as f:
        d = zlib.decompressobj()
        out, feed = bytearray(), b""
        while b"\0" not in out:
            if len(out) >= 32 or d.eof:
                raise _Damaged("an object has no header")
            if not feed:
                feed = f.read(_CHUNK)
                if not feed:
                    raise _Damaged("an object has no header")
            out += d.decompress(feed, 32 - len(out))
            feed = d.unconsumed_tail
        head, _, body = bytes(out).partition(b"\0")
        kind, _, n = head.partition(b" ")
        if kind not in _TYPES or not n.isdigit():
            raise _Damaged("an object has a header that doesn't parse")
        size = int(n)
        if size > most:
            raise _TooLarge
        budget.take(size)
        return _TYPES[kind], _inflate(d, feed, f.read, bytearray(body), size)


def _varint(data: bytes, i: int) -> tuple[int, int]:
    """A delta's size: seven bits a byte, the lowest first."""
    n = shift = 0
    while True:
        if i >= len(data) or shift > 63:
            raise _Damaged("a delta doesn't parse")
        b = data[i]
        i += 1
        n |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            return n, i


def _apply_delta(base: bytes, delta: bytes, most: int) -> bytes:
    """git's delta format, applied with the result's size checked first and
    every instruction checked against it, so nothing grows past `most`."""
    src, i = _varint(delta, 0)
    dst, i = _varint(delta, i)
    if src != len(base):
        raise _Damaged("a delta doesn't fit its base")
    if dst > most:
        raise _TooLarge
    out = bytearray()
    while i < len(delta):
        op = delta[i]
        i += 1
        if op & 0x80:                       # copy from the base
            vals = []
            for bits, count in ((0x01, 4), (0x10, 3)):
                v = 0
                for k in range(count):
                    if op & (bits << k):
                        if i >= len(delta):
                            raise _Damaged("a delta doesn't parse")
                        v |= delta[i] << (8 * k)
                        i += 1
                vals.append(v)
            off, n = vals[0], vals[1] or 0x10000
            if off + n > len(base) or len(out) + n > dst:
                raise _Damaged("a delta doesn't fit its base")
            out += base[off:off + n]
        elif op:                            # insert what follows
            if i + op > len(delta) or len(out) + op > dst:
                raise _Damaged("a delta doesn't parse")
            out += delta[i:i + op]
            i += op
        else:
            raise _Damaged("a delta doesn't parse")
    if len(out) != dst:
        raise _Damaged("a delta is shorter than it says")
    return bytes(out)


def _packed(store: DiskObjectStore, path: str, offset: int, most: int,
            depth: int, budget: _Budget) -> tuple[int, bytes]:
    if depth > DELTA_DEPTH:
        raise _Damaged("a packed object's deltas go too deep")
    with _open_object_file(path) as f:
        f.seek(offset)
        buf = f.read(64)
        if not buf:
            raise _Damaged("a packed object is past the pack's end")
        b, i = buf[0], 1
        kind, size, shift = (b >> 4) & 7, b & 0x0F, 4
        while b & 0x80:
            if i >= len(buf) or shift > 63:
                raise _Damaged("a packed object has a header that doesn't parse")
            b = buf[i]
            i += 1
            size |= (b & 0x7F) << shift
            shift += 7
        base_at = base_id = None
        if kind == _OFS_DELTA:
            if i >= len(buf):
                raise _Damaged("a packed object has a header that doesn't parse")
            b = buf[i]
            i += 1
            back = b & 0x7F
            while b & 0x80:
                if i >= len(buf):
                    raise _Damaged("a packed object has a header that doesn't parse")
                b = buf[i]
                i += 1
                back = ((back + 1) << 7) | (b & 0x7F)
            if not 0 < back <= offset:
                raise _Damaged("a packed object's base is out of place")
            base_at = offset - back
        elif kind == _REF_DELTA:
            base_id = buf[i:i + 20].hex().encode()
            i += 20
            if len(base_id) != 40:
                raise _Damaged("a packed object has a header that doesn't parse")
        elif kind not in _TYPES.values():
            raise _Damaged("a packed object has an unknown type")
        # a delta is a little longer than what it makes, at most: an insert
        # costs one byte for each 127
        if size > (most + most // 64 + 64 if base_at is not None or base_id else most):
            raise _TooLarge
        budget.take(size)
        data = _inflate(zlib.decompressobj(), buf[i:], f.read, bytearray(), size)
    if base_at is not None:
        kind, base = _packed(store, path, base_at, most, depth + 1, budget)
    elif base_id is not None:
        kind, base = _object(store, base_id, most, depth + 1, budget)
    else:
        return kind, data
    return kind, _apply_delta(base, data, most)


def _object(store: DiskObjectStore, oid: bytes, most: int, depth: int = 0,
            budget: _Budget | None = None) -> tuple[int, bytes]:
    """(type, content) of one object, loose or packed, never more than
    `most` bytes of content, and never more than INFLATE_BUDGET times that
    inflated in all. KeyError when the repository hasn't it."""
    budget = budget or _Budget(most)
    path = hex_to_filename(store.path, oid.decode("ascii"))
    try:
        return _loose(path, most, budget)
    except FileNotFoundError:
        pass
    for pack in store.packs:
        try:
            offset = pack.index.object_offset(oid)
        except KeyError:
            continue
        return _packed(store, pack._data_path, offset, most, depth, budget)
    raise KeyError(oid)


class _Bounded:
    """Commits and trees, each read through `_object` with its own limit, and
    all from one total (`_Total`): dulwich parses what was read, and never
    reads an object itself. Its tree functions (`tree_changes`, which reads
    only trees, and `tree_lookup_path`) read through this, never the store."""

    def __init__(self, store: DiskObjectStore, total: _Total):
        self.store, self.total = store, total
        # the last few trees: a walk's next commit has its parent's tree,
        # and tree_lookup_path asks for the root twice
        self._trees: OrderedDict[bytes, Tree] = OrderedDict()

    def _read(self, oid: bytes, cls: type[ShaFile], most: int,
              missing_ok: bool = False) -> ShaFile | None:
        """The object, or None when it is another type (or, with
        `missing_ok`, isn't there). Otherwise one that the repository hasn't
        got is damage: the ids here came from it."""
        self.total.count()
        try:
            kind, data = _object(self.store, oid, most, budget=_Budget(most, self.total))
        except KeyError:
            if missing_ok:
                return None
            raise _Damaged("an object is missing") from None
        if kind != cls.type_num:
            return None
        return cls.from_raw_string(kind, data, sha=oid)

    def commit(self, oid: bytes, missing_ok: bool = False) -> Commit | None:
        return self._read(oid, Commit, COMMIT_MAX, missing_ok)

    def tree(self, oid: bytes) -> Tree:
        tree = self._trees.get(oid)
        if tree is None:
            tree = self._read(oid, Tree, TREE_MAX)
            if tree is None:
                raise _Damaged("a tree is another kind of object")
            self._trees[oid] = tree
            if len(self._trees) > 4:
                self._trees.popitem(last=False)
        return tree

    __getitem__ = tree      # what tree_changes asks for


# The history of each path, newest first, kept per repository and HEAD, so a
# page that reads every node's versions walks the commits once. It holds no
# config text. A new HEAD walks only the commits since the last one, as
# Oxidized's own cache does.
_index: dict[str, tuple[bytes, dict[str, list[dict]], str | None]] = {}
_index_lock = threading.Lock()
_walking: dict[str, threading.Lock] = {}     # one walk at a time for each repository


def forget_index() -> None:
    """Drop the cached history, so each test starts from none."""
    with _index_lock:
        _index.clear()
        _walking.clear()


CUT_CAP, CUT_MERGE = "cap", "merge"


def _walk(store: DiskObjectStore, head: bytes, since: bytes | None
          ) -> tuple[dict[str, list[dict]], bool, str | None]:
    """The versions that each path gained in the commits after `since` (all
    of them without it), newest first; whether the walk reached `since`, so
    they extend what was found before; and why the walk stopped before the
    history's start, if it did (CUT_CAP or CUT_MERGE). A version is a commit
    that adds or changes the path, against its parent, as Oxidized's own
    list counts them.

    Oxidized's history is a line, and the walk follows it from HEAD, one
    commit and its parent at a time, so it holds only the rows it found. It
    stops at a merge, which Oxidized never makes (CUT_MERGE), and once it
    has read WALK_MAX commits, WALK_OBJECTS objects, or WALK_BYTES bytes
    (CUT_CAP). A walk that doesn't reach `since` is a whole walk from HEAD,
    so the caller uses it as it is."""
    found: dict[str, list[dict]] = {}
    joined, cut = False, None
    b = _Bounded(store, _Total(WALK_BYTES, WALK_OBJECTS))
    commits = 0
    try:
        c = b.commit(head)
        if c is None:
            raise _Damaged("HEAD isn't a commit")
        commits += 1
        while True:
            merge = len(c.parents) > 1
            parent = None
            if c.parents:
                parent = b.commit(c.parents[0])
                if parent is None:
                    raise _Damaged("a commit's parent isn't a commit")
                commits += 1
            changes = [ch.new.path for ch in tree_changes(b, parent.tree if parent else None,
                                                          c.tree)
                       if ch.type in (CHANGE_ADD, CHANGE_MODIFY) and ch.new is not None]
            if changes:
                row = {"oid": c.id.decode(), "_at": c.commit_time,
                       "time": _commit_time(c.commit_time, c.commit_timezone),
                       "author": _author(c),
                       "message": c.message[:MESSAGE_MAX].decode("utf-8", "replace")}
                for path in changes:
                    found.setdefault(path.decode("utf-8", "replace"), []).append(row)
            if parent is None:
                break               # the history's start
            if merge:
                cut = CUT_MERGE
                break
            if since is not None and parent.id == since:
                joined = True
                break
            if commits >= WALK_MAX:
                cut = CUT_CAP
                break
            c = parent
    except _Spent:
        cut = CUT_CAP
    return found, joined, cut


class RepoReader:
    """The managed engine's device list, versions, and config text, from its
    folder (`config_backup.CONFIGS_DIR`), in the web API's shapes. Opened
    lazily; use it as a context manager, like an httpx client. Every failure
    is a RepoProblem, except a node without a config (NoConfig)."""

    timeout = None          # callers set one for the web API: files don't wait
    history_cut = None      # why the last history read stopped short: CUT_CAP, CUT_MERGE

    def __init__(self, folder: str | None = None, most: int = PAGE_BLOB_MAX,
                 former: Mapping[str, tuple[str, ...]] | None = None):
        self.folder = folder or config_backup.CONFIGS_DIR
        # the earlier names of renamed devices (#747): the engine keeps a file
        # for each name, and a device's versions are those of all of its files
        # its own name among them would list each version twice
        self.former = {n: tuple(o for o in dict.fromkeys(olds) if o != n)
                       for n, olds in (former or {}).items()}
        self.most = most            # bytes of one config, at most
        self._store: DiskObjectStore | None = None
        self._refs: DiskRefsContainer | None = None
        self._opened = False

    def __enter__(self) -> "RepoReader":
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False

    def close(self) -> None:
        if self._store is not None:
            self._store.close()
        self._store = self._refs = None
        self._opened = False

    # -- the repository ------------------------------------------------------

    def _open(self) -> DiskObjectStore | None:
        """The object store, or None while the engine has no repository yet."""
        if not self._opened:
            path = os.path.join(self.folder, REPO)
            try:
                os.stat(self.folder)
                st = os.stat(os.path.join(path, "objects"))
            except FileNotFoundError:
                if not os.path.isdir(self.folder):
                    raise RepoProblem("patchbay can't reach the config backup engine's folder: "
                                      "it isn't there") from None
                st = None
            except OSError as e:
                raise RepoProblem("patchbay can't read the config backup engine's repository "
                                  f"({_what(e)})") from None
            if st is not None and not stat.S_ISDIR(st.st_mode):
                raise RepoProblem("the config backup engine's repository is damaged "
                                  "(its objects aren't a folder)")
            if st is not None:
                self._store = DiskObjectStore(os.path.join(path, "objects"))
                self._refs = DiskRefsContainer(path)
            self._opened = True
        return self._store

    def _backed_up(self) -> bool:
        """Whether the hook recorded a device's successful run: then the
        engine has a commit, and a repository without one is a problem, not
        an engine that hasn't backed anything up yet."""
        try:
            folder = os.open(self.folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return False
        try:
            return any(run[0] == "success" for run in _status(folder).values())
        except OSError:
            return False
        finally:
            os.close(folder)

    def _head(self) -> bytes | None:
        store = self._open()
        head = None
        if store is not None and self._refs is not None:
            try:
                head = self._refs[b"HEAD"]
            except KeyError:
                pass                # no commit yet
        if head is None and self._backed_up():
            raise RepoProblem("the config backup engine's repository is missing or has no "
                              "commit, though its devices have backed up")
        return head

    def _history(self) -> dict[str, list[dict]]:
        head = self._head()
        if head is None:
            return {}
        store = self._open()
        key = os.path.realpath(os.path.join(self.folder, REPO))
        with _index_lock:
            cached = _index.get(key)
            walking = _walking.setdefault(key, threading.Lock())
        if cached is not None and cached[0] == head:
            self.history_cut = cached[2]
            return cached[1]
        # a page, the poll, and the MCP tools can ask at once: one walks, and
        # the others take what it found
        with walking:
            with _index_lock:
                cached = _index.get(key)
            if cached is not None and cached[0] == head:
                self.history_cut = cached[2]
                return cached[1]
            return self._walk_and_keep(store, key, head, cached)

    def _walk_and_keep(self, store, key, head, cached) -> dict[str, list[dict]]:
        since = cached[0] if cached is not None and cached[0] in store else None
        merged, joined, cut = _walk(store, head, since)
        if joined and cached is not None:   # the new commits on top of what was found
            old = cached[1]
            merged = {**old, **{p: rows + old.get(p, []) for p, rows in merged.items()}}
            cut = cached[2]
        # else the first walk, or rewritten, or set back: a whole walk already
        with _index_lock:
            _index[key] = (head, merged, cut)
        self.history_cut = cut
        return merged

    def _blob(self, commit_id: bytes, path: str) -> str | None:
        store = self._open()
        if store is None:
            return None
        # one total for the commit, the trees down to the file, and the file
        total = _Total(INFLATE_BUDGET * (COMMIT_MAX + TREE_MAX + self.most), 1000, _TooLarge)
        b = _Bounded(store, total)
        # a commit or tree too large: _guard says so; an id that the
        # repository hasn't got (a stale link) is no such version
        commit = b.commit(commit_id, missing_ok=True)
        if commit is None:
            return None
        try:
            _, sha = tree_lookup_path(b.tree, commit.tree, path.encode())
        except KeyError:
            return None             # the commit has no file for the node
        try:
            kind, data = _object(store, sha, self.most, budget=_Budget(self.most, total))
        except KeyError:
            raise _Damaged("an object is missing") from None
        except _TooLarge:
            raise RepoProblem("a config in the config backup engine's repository is larger "
                              f"than patchbay reads ({self.most:,} bytes)") from None
        if kind != _TYPES[b"blob"]:
            return None
        return data.decode("utf-8", "replace")

    def _guard(self, fn, *args):
        try:
            return fn(*args)
        except (RepoProblem, NoConfig):
            raise
        except _TooLarge:
            raise RepoProblem("an object in the config backup engine's repository is larger "
                              "than patchbay reads") from None
        except _Damaged as e:
            raise RepoProblem(f"the config backup engine's repository is damaged ({e})") from None
        except Exception as e:      # a damaged repository is a state, never a crash
            raise RepoProblem("patchbay can't read the config backup engine's repository "
                              f"({_what(e)})") from None

    # -- the web API's answers -----------------------------------------------

    def nodes(self) -> list[dict]:
        """/nodes.json: one entry for each device line of router.db, with its
        last run from the hook's files. A device without a run on file is
        one that Oxidized hasn't run since it started, as the web API says
        of it: no last run, and status and time "never". Its model is the
        one in the list, where the web API names Oxidized's class for it
        (ios, not IOS) until the first run."""
        return self._guard(self._nodes)

    def _nodes(self) -> list[dict]:
        try:
            folder = os.open(self.folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            raise RepoProblem("patchbay can't reach the config backup engine's folder: "
                              "it isn't there") from None
        except OSError as e:
            raise RepoProblem("patchbay can't reach the config backup engine's folder "
                              f"({_what(e)})") from None
        try:
            try:
                listed = _read_file(folder, config_backup.LIST, LIST_MAX)
                runs = _status(folder)
            except OSError as e:
                raise RepoProblem("patchbay can't read the config backup engine's device "
                                  f"list ({_what(e)})") from None
            # a list that someone wrote by hand beside patchbay's config is
            # never read (#470): its fields could hold anything
            if not config_backup._ours(listed):
                raise RepoProblem("The config backup engine's router.db isn't patchbay's, so "
                                  "patchbay doesn't read it. If you switched the engine to "
                                  "patchbay's files, the next poll finishes the switch; "
                                  "otherwise, switch it on Settings, under Config backup "
                                  "logins.")
            devices = _list(listed)
        finally:
            os.close(folder)
        out = []
        for name, address, model in devices:
            run = runs.get(name)
            # oxidized-web's node list entry: status and time from the last
            # run, else "never", and the group "default" for a node without one
            node = {"name": name, "full_name": name, "ip": address, "group": "default",
                    "model": model, "last": None, "vars": {}, "mtime": "unknown",
                    "status": "never", "time": "never"}
            if run is not None:
                status, end, model_name = run[:3]
                node["model"] = model_name or model
                node["last"] = {"start": None, "end": _when(end), "status": status, "time": None}
                node["status"], node["time"] = status, node["last"]["end"]
            out.append(node)
        return out

    def versions(self, node: str) -> list[dict]:
        """/node/version.json?node_full=<node>: newest first. A version from
        before a rename has its file's name in `path`."""
        def read() -> list[dict]:
            history, rows = self._history(), []
            for path in (node, *self.former.get(node, ())):
                rows += [{**r, **({"path": path} if path != node else {})}
                         for r in history.get(path, [])]
            if node in self.former:     # stable: each file's own order stays
                rows.sort(key=lambda r: r["_at"], reverse=True)
            return [{k: v for k, v in r.items() if k != "_at"} for r in rows]
        return self._guard(read)

    def version_text(self, node: str, v: dict, num: int) -> str:
        """/node/version/view.json: the config at version `v` (from
        `versions`), as the API reader makes of the web API's list of lines:
        CRLF line ends made LF, and a last line that lacks one ends in LF."""
        oid = str(v.get("oid", ""))
        if not _OID.fullmatch(oid):
            raise RepoProblem("that version isn't a commit of the config backup engine")

        def read() -> str:
            text = self._blob(oid.encode(), v.get("path") or node)
            if text is None:
                raise RepoProblem("the config backup engine's repository has no such version")
            text = text.replace("\r\n", "\n")
            return text if not text or text.endswith("\n") else text + "\n"
        return self._guard(read)

    def current_text(self, node: str) -> str | None:
        """/node/fetch/<node>: the newest config, None when there is none. Until
        a renamed device's first backup, that is the one under its earlier name."""
        def read() -> str | None:
            head = self._head()
            if head is None:
                return None
            newest = self.versions(node)[:1] if node in self.former else []
            return self._blob(head, newest[0].get("path", node) if newest else node)
        return self._guard(read)
