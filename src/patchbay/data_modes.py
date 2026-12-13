"""Set the modes of what patchbay keeps in its data directory (#330).

A data directory from an earlier release keeps the modes its files already
have, and the database, its key file, backups, and snapshots hold secrets or
describe the network. A new install gets 600 for files and 700 for
directories, because patchbay runs with umask 077; this brings an old one to
the same modes at every start, so no upgrade step has to.

It changes no ownership, and it only touches entries the running user owns
(`chmod` by anyone else fails anyway). It never follows a symlink, never
crosses into another filesystem, and leaves the off-host snapshot folder
alone, with every directory that holds it, since a sync client reads that
folder as another user. Setting a fixed mode is idempotent, so the web
service and the poller can run it at the same time.
"""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import Iterable

from . import config

FILE_MODE = 0o600
DIR_MODE = 0o700


def _under(path: str, directory: str) -> bool:
    return os.path.commonpath([path, directory]) == directory


class _Tightener:
    def __init__(self, keep_out: str | None) -> None:
        self.uid = os.geteuid() if hasattr(os, "geteuid") else None
        self.keep_out = keep_out        # the off-host folder, resolved
        self.failed: list[tuple[str, str]] = []

    def _off_limits(self, path: str) -> str | None:
        """"inside" for the off-host folder and what is in it, "holds" for a
        directory that holds it: that one keeps its mode, but what else it
        holds is still tightened."""
        if not self.keep_out:
            return None
        real = os.path.realpath(path)
        if _under(real, self.keep_out):
            return "inside"
        return "holds" if _under(self.keep_out, real) else None

    def one(self, path: str, st: os.stat_result | None = None) -> os.stat_result | None:
        """Set the mode of one regular file or directory. Returns its stat
        when it is a directory this process owns and may descend into."""
        try:
            st = st or os.lstat(path)
            kind = stat.S_IFMT(st.st_mode)
            if kind not in (stat.S_IFREG, stat.S_IFDIR) or st.st_uid != self.uid:
                return None     # a symlink, a socket, or someone else's
            where = self._off_limits(path)
            if where == "inside":
                return None
            want = DIR_MODE if kind == stat.S_IFDIR else FILE_MODE
            if where is None and stat.S_IMODE(st.st_mode) != want:
                os.chmod(path, want)
        except FileNotFoundError:
            return None         # removed under us, by the other service
        except OSError as e:
            self.failed.append((path, e.strerror or type(e).__name__))
            if st is None or not stat.S_ISDIR(st.st_mode):
                return None     # a directory still gets its contents done
        return st if stat.S_ISDIR(st.st_mode) else None

    def tree(self, root: str, *, snapshots: bool = False, own_root: bool = True) -> None:
        """`root` and everything under it, on one filesystem. For snapshots,
        only what patchbay names: patchbay-* files and year folders, since
        PATCHBAY_SNAPSHOT_DIR may be a folder others share. Without
        `own_root`, the folder itself keeps its mode."""
        if own_root:
            top = self.one(root)
        else:
            try:
                top = os.lstat(root)
            except OSError:
                return
            if not stat.S_ISDIR(top.st_mode) or top.st_uid != self.uid:
                return
        if top is None:
            return
        stack = [root]
        while stack:
            directory = stack.pop()
            try:
                with os.scandir(directory) as entries:
                    found = list(entries)
            except FileNotFoundError:
                continue
            except OSError as e:
                self.failed.append((directory, e.strerror or type(e).__name__))
                continue
            for entry in found:
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if st.st_dev != top.st_dev:
                    continue    # another mount, such as a share
                if snapshots and not (
                        entry.name.isdigit() and len(entry.name) == 4
                        if stat.S_ISDIR(st.st_mode) else entry.name.startswith("patchbay-")):
                    continue
                if self.one(entry.path, st) is not None:
                    stack.append(entry.path)


def tighten(db_path: str, key_path: str | None, snapshot_dir: str | None,
            deliver_dir: str | None, *, extra_dirs: Iterable[str] = ()) -> list[tuple[str, str]]:
    """Set the modes under the database's directory, and return what could
    not be changed as (path, reason) pairs. A relative `db_path` means a
    development run in a working directory that isn't a data directory:
    nothing happens."""
    if not os.path.isabs(db_path):
        return []
    keep_out = os.path.realpath(deliver_dir) if deliver_dir else None
    t = _Tightener(keep_out)
    data = os.path.dirname(db_path)
    for p in (db_path, f"{db_path}-wal", f"{db_path}-shm"):
        t.one(p)
    if key_path:
        t.one(os.path.abspath(key_path))
    if snapshot_dir:
        snap = os.path.abspath(snapshot_dir)
        t.tree(snap, snapshots=True, own_root=_under(os.path.realpath(snap),
                                                    os.path.realpath(data)))
    for sub in (os.path.join(data, "backups"), *extra_dirs):
        t.tree(os.path.abspath(sub))
    # a shared directory (/tmp is sticky) isn't patchbay's to close
    try:
        shared = os.lstat(data).st_mode & stat.S_ISVTX or data == os.sep
    except OSError:
        shared = True
    if not shared and os.path.exists(db_path):
        t.one(data)
    return t.failed


def tighten_at_start(env) -> None:
    """What both services do at start. Never fatal: it prints one line for
    the entries it could not change."""
    from .vault import key_file
    db_path = env.get("PATCHBAY_DB") or "patchbay.db"
    snapshots = (env.get("PATCHBAY_SNAPSHOT_DIR")
                 or os.path.join(os.path.dirname(db_path) or ".", "snapshots"))
    try:
        failed = tighten(db_path, key_file(env), snapshots,
                         env.get("PATCHBAY_SNAPSHOT_DELIVER_DIR")
                         or (config.SHARE_DIR if config.share_mounted() else None))
    except OSError as e:
        failed = [("the data directory", e.strerror or type(e).__name__)]
    if failed:
        path, why = failed[0]
        more = f" and {len(failed) - 1} more" if len(failed) > 1 else ""
        print(f"[warn] couldn't set owner-only modes on {path}{more}: {why}. "
              "patchbay starts anyway; see \"Container user and upgrading\" in "
              "docs/deployment.md", file=sys.stderr, flush=True)
