"""The managed config backup engine's history, read from its files (#357).

When patchbay writes the engine's config (`config_backup.py`), that config
turns Oxidized's web listener off: the listener has no authentication, so
anything that reached its port could read every config. patchbay reads what
the listener served from the folder that the two share instead:

- the device list: the engine's `router.db`, which patchbay wrote. Only the
  name, address, and model of each line are kept: the login fields are
  dropped as each line is read, and never leave this module.
- each device's last run: the engine image's hook
  (images/config-backup/status.sh), which Oxidized runs after each device's
  run, writes one file for each device under `status/`, one line of fields
  separated by tabs: the format (1), the name, the run's status, when it
  ended (epoch seconds), and the model's name in Oxidized.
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
from datetime import datetime, timedelta, timezone

from dulwich.object_store import DiskObjectStore, tree_lookup_path
from dulwich.objects import Blob, Commit
from dulwich.diff_tree import CHANGE_ADD, CHANGE_MODIFY, tree_changes
from dulwich.refs import DiskRefsContainer
from dulwich.walk import Walker

from . import config_backup

REPO = os.path.join("repo", "configs.git")      # in the engine's folder (config_backup.CONFIG_TEXT)
STATUS = "status"                                # the hook's files, in the same folder
STATUS_FORMAT = "1"
LIST_MAX = 4_000_000                             # router.db, as config_backup reads it
STATUS_MAX = 4096                                # one status file
STATUS_FILES_MAX = 10_000
BLOB_MAX = 50_000_000                            # one config, far past any switch's
_OID = re.compile(r"[0-9a-f]{40}")


class RepoProblem(Exception):
    """Why the engine's files can't be read, in words that name no secret."""


class NoConfig(LookupError):
    """The engine holds no config for the node (yet)."""


def _what(e: BaseException) -> str:
    return (e.strerror if isinstance(e, OSError) and e.strerror else type(e).__name__)


def _read_file(folder: int, name: str, most: int) -> bytes | None:
    """A regular file in the folder, None when it isn't there. Never follows
    a link: a link, a folder, or anything else raises OSError."""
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
    login, and are dropped here."""
    out = []
    for line in (data or b"").decode("utf-8", "replace").splitlines():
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
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _commit_time(epoch: int, offset_s: int) -> str:
    """A commit's time as the web API's version list writes it: with its offset."""
    return datetime.fromtimestamp(epoch, timezone(timedelta(seconds=offset_s))).strftime(
        "%Y-%m-%d %H:%M:%S %z")


def _status(folder: int) -> dict[str, tuple[str, int | None, str]]:
    """name -> (status, end, model) from the hook's files. A file that doesn't
    parse is skipped: it tells nothing."""
    try:
        sub = os.open(STATUS, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
    except FileNotFoundError:
        return {}
    out: dict[str, tuple[str, int | None, str]] = {}
    try:
        for entry in sorted(os.listdir(sub))[:STATUS_FILES_MAX]:
            if entry.startswith("."):
                continue            # the hook's temporary files
            try:
                data = _read_file(sub, entry, STATUS_MAX)
            except OSError:
                continue
            fields = (data or b"").decode("utf-8", "replace").rstrip("\n").split("\t")
            if len(fields) != 5 or fields[0] != STATUS_FORMAT or fields[1] != entry:
                continue
            _, name, status, end, model = fields
            out[name] = (status or "never", int(end) if end.isdigit() else None, model)
    finally:
        os.close(sub)
    return out


def _author(c: Commit) -> dict:
    """The author as Rugged gives it: name, email, and time."""
    text = c.author.decode("utf-8", "replace")
    m = re.fullmatch(r"(.*?)\s*<([^>]*)>\s*", text)
    name, email = (m.group(1), m.group(2)) if m else (text, "")
    return {"name": name, "email": email,
            "time": _commit_time(c.author_time, c.author_timezone)}


# The history of each path, newest first, kept per repository and HEAD, so a
# page that reads every node's versions walks the commits once. It holds no
# config text. A new HEAD walks only the commits since the last one, as
# Oxidized's own cache does.
_index: dict[str, tuple[bytes, dict[str, list[dict]]]] = {}
_index_lock = threading.Lock()


def forget_index() -> None:
    """Drop the cached history, so each test starts from none."""
    with _index_lock:
        _index.clear()


def _walk(store: DiskObjectStore, head: bytes, since: bytes | None
          ) -> tuple[dict[str, list[dict]], bool]:
    """The versions that each path gained in the commits after `since` (all
    of them without it), newest first, and whether `since` is an ancestor of
    those commits. A version is a commit that adds or changes the path,
    against its first parent, as Oxidized's own list counts them."""
    found: dict[str, list[dict]] = {}
    joined = since is None
    for entry in Walker(store, [head], exclude=[since] if since else None):
        c: Commit = entry.commit
        if since is not None and since in c.parents:
            joined = True
        parent = store[c.parents[0]].tree if c.parents else None
        row = None
        for change in tree_changes(store, parent, c.tree):
            if change.type not in (CHANGE_ADD, CHANGE_MODIFY) or change.new is None:
                continue
            if row is None:
                row = {"oid": c.id.decode(),
                       "time": _commit_time(c.commit_time, c.commit_timezone),
                       "author": _author(c),
                       "message": c.message.decode("utf-8", "replace")}
            found.setdefault(change.new.path.decode("utf-8", "replace"), []).append(row)
    return found, joined


class RepoReader:
    """The managed engine's device list, versions, and config text, from its
    folder (`config_backup.CONFIGS_DIR`), in the web API's shapes. Opened
    lazily; use it as a context manager, like an httpx client. Every failure
    is a RepoProblem, except a node without a config (NoConfig)."""

    timeout = None          # callers set one for the web API: files don't wait

    def __init__(self, folder: str | None = None):
        self.folder = folder or config_backup.CONFIGS_DIR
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
            if st is not None and stat.S_ISDIR(st.st_mode):
                self._store = DiskObjectStore(os.path.join(path, "objects"))
                self._refs = DiskRefsContainer(path)
            self._opened = True
        return self._store

    def _head(self) -> bytes | None:
        store = self._open()
        if store is None or self._refs is None:
            return None
        try:
            return self._refs[b"HEAD"]
        except KeyError:
            return None             # no commit yet

    def _history(self) -> dict[str, list[dict]]:
        head = self._head()
        if head is None:
            return {}
        store = self._open()
        key = os.path.realpath(os.path.join(self.folder, REPO))
        with _index_lock:
            cached = _index.get(key)
        if cached is not None and cached[0] == head:
            return cached[1]
        if cached is not None and cached[0] in store:
            new, joined = _walk(store, head, cached[0])
            if joined:
                merged = dict(cached[1])
                for path, rows in new.items():
                    merged[path] = rows + merged.get(path, [])
            else:                   # rewritten, or set back to an older commit
                merged, _ = _walk(store, head, None)
        else:
            merged, _ = _walk(store, head, None)
        with _index_lock:
            _index[key] = (head, merged)
        return merged

    def _blob(self, commit_id: bytes, path: str) -> str | None:
        store = self._open()
        if store is None:
            return None
        commit = store[commit_id]
        if not isinstance(commit, Commit):
            return None
        try:
            _, sha = tree_lookup_path(store.__getitem__, commit.tree, path.encode())
        except KeyError:
            return None
        blob = store[sha]
        if not isinstance(blob, Blob):
            return None
        data = blob.as_raw_string()
        if len(data) > BLOB_MAX:
            raise RepoProblem("a config in the config backup engine's repository is far "
                              "larger than expected")
        return data.decode("utf-8", "replace")

    def _guard(self, fn, *args):
        try:
            return fn(*args)
        except (RepoProblem, NoConfig):
            raise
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
                devices = _list(_read_file(folder, config_backup.LIST, LIST_MAX))
                runs = _status(folder)
            except OSError as e:
                raise RepoProblem("patchbay can't read the config backup engine's device "
                                  f"list ({_what(e)})") from None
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
                status, end, model_name = run
                node["model"] = model_name or model
                node["last"] = {"start": None, "end": _when(end), "status": status, "time": None}
                node["status"], node["time"] = status, node["last"]["end"]
            out.append(node)
        return out

    def versions(self, node: str) -> list[dict]:
        """/node/version.json?node_full=<node>: newest first."""
        return self._guard(lambda: [dict(r) for r in self._history().get(node, [])])

    def version_text(self, node: str, v: dict, num: int) -> str:
        """/node/version/view.json: the config at version `v` (from
        `versions`), as the API reader makes of the web API's list of lines:
        CRLF line ends made LF, and a last line that lacks one ends in LF."""
        oid = str(v.get("oid", ""))
        if not _OID.fullmatch(oid):
            raise RepoProblem("that version isn't a commit of the config backup engine")

        def read() -> str:
            text = self._blob(oid.encode(), node)
            if text is None:
                raise RepoProblem("the config backup engine's repository has no such version")
            text = text.replace("\r\n", "\n")
            return text if not text or text.endswith("\n") else text + "\n"
        return self._guard(read)

    def current_text(self, node: str) -> str | None:
        """/node/fetch/<node>: the newest config, None when there is none."""
        def read() -> str | None:
            head = self._head()
            return None if head is None else self._blob(head, node)
        return self._guard(read)
