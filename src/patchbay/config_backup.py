"""The managed config backup engine's device list and config (#356, ADR-0007).

The stack file mounts the config backup engine's folder (the `configs`
volume) in patchbay at /run/patchbay/configs, and adds patchbay to the
engine's group, which owns it. When the engine is managed (managed.py), and
only then, patchbay writes two files there:

- `config`: Oxidized's config. It names no secret: the logins are in the
  device list. It reads the list with tab-separated fields, connects by
  address (no DNS, so backups go on through a DNS outage), and keeps its
  history in the git repository where docs/own-engines.md has it. Its web
  listener is off (#357): it has no authentication, and patchbay reads the
  repository instead (config_repo.py, chosen by `reads_repo`). A hook that
  the image ships records each device's last run beside it. It checks each
  device's SSH host key (`secure: true`, #425), and reads its devices from
  the engine's copy of the list, `hostkeys/router.db`, which holds only the
  devices whose host key the engine has recorded (host_keys.py).
- `router.db`: one line for each device that has a login and a model, with
  its name, address, model, user, password, and enable password (#426), or
  `nil` for none: Oxidized's CSV reader reads that word as no value.

The enable password reaches Oxidized as the node's `enable` variable. Its
web API would show each node's variables to anyone who reaches its port,
which is why the enable password is written only into the list that goes
with this config, whose web listener is off: patchbay writes both files or
neither, and only while both are its own. So no API serves it; the list's
readers are the engine's user, patchbay's containers (the engine's group),
and whoever can read the `configs` volume on the host.

Each file starts with MARK. patchbay never writes over a file without it, so
a hand-written config or device list stays as it is, and it claims none until
it has a device to write. The one exception is the switch to patchbay's
files (#359, #470): once a signed-in session confirmed it on Settings, after
adding the devices and their logins there (`ask_keep`), `write` keeps a copy
of each hand-written file beside it, `<name>.hand-written-<time>`, and then
writes patchbay's in its place, never deleting a copy. A write that can't do
it leaves the request for the next one, the poll's included. patchbay never
reads what a hand-written file says: it compares the file's first line with
MARK, and copies its bytes. A file is written whole: to a
temporary file of mode 0440 in the engine's group, then renamed, so the
engine's user and patchbay can read it and nobody else. The engine's image
picks up each change (images/config-backup/watch.sh): it has Oxidized reload
the list, restarts it for a new config, and stops it while the list is empty.

The poll writes the files (`write`), and so does the web UI right after a
change to the logins, under one lock on the folder: the second of two
writers reads the settings after the first has written, so the older ones
never win.

Nothing here sends a request. No password reaches a log, a page, or an
error: `Status` and the problems name logins and devices, never values.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import secrets
import sqlite3
import stat
import time
from dataclasses import dataclass, field, replace
from typing import Any, Mapping

from . import settings_store as store, stack
from .vault import KeyProblem, Vault

CONFIGS_DIR = "/run/patchbay/configs"   # where the stack file mounts the engine's folder
CONFIG, LIST = "config", "router.db"
HOSTKEYS = "hostkeys"                   # the engine's own folder for host keys (#425)
KEYED = f"{HOSTKEYS}/router.db"         # its copy of the list: the devices with a recorded key
ENGINE_DIR = "/home/oxidized/.config/oxidized"  # the same folder, inside the engine
ENGINE_REPO = f"{ENGINE_DIR}/repo/configs.git"  # where patchbay's config keeps the history
MARK = "# patchbay: managed file, format 1"
READ_MAX = 4_000_000
TEMP = ".patchbay-"                     # what each temporary file's name starts with

# Oxidized's config, as this release writes it. The image checks MARK; the
# watcher restarts Oxidized when this text changes.
# `retries: 0`: Oxidized's default tries a device that failed three more times
# at once, a refused login too, and a switch that locks an account after a few
# of those would lock this one (#682). One change, and each hourly round, is
# one login.
CONFIG_TEXT = f"""{MARK}
# patchbay writes this file for the config backup engine that the stack runs.
# patchbay replaces it, so a change here wouldn't last.
---
model: junos
interval: 3600
retries: 0
resolve_dns: false
input:
  default: ssh
  ssh:
    secure: true
extensions:
  oxidized-web:
    load: false
hooks:
  patchbay_status:
    type: exec
    events: [node_success, node_fail]
    cmd: /usr/local/lib/patchbay/status.sh
    timeout: 10
output:
  default: git
  git:
    user: oxidized
    email: oxidized@example.net
    repo: "/home/oxidized/.config/oxidized/repo/configs.git"
source:
  default: csv
  csv:
    file: "/home/oxidized/.config/oxidized/hostkeys/router.db"
    delimiter: !!str "\\t"
    map:
      name: 0
      ip: 1
      model: 2
      username: 3
      password: 4
    vars_map:
      enable: 5
"""

LIST_HEAD = f"""{MARK}
# patchbay writes this list for the config backup engine that the stack runs,
# from the devices with a config backup login on Settings. patchbay replaces
# it, so a change here wouldn't last. Fields, separated by tabs: name,
# address, model, user, password, enable password (nil for none). The engine
# copies the line of each device whose SSH host key it has recorded into
# hostkeys/router.db, which Oxidized reads.
"""
# Oxidized's CSV reader: no value. Safe because check_login_part refuses the
# word "nil" as a password or an enable password, so no real one reads as it.
NO_ENABLE = "nil"


@dataclass(frozen=True)
class Node:
    name: str
    address: str
    model: str
    user: str
    password: str
    enable: str | None = None

    def __repr__(self) -> str:      # the password never reaches a log through a repr
        return f"Node(name={self.name!r}, address={self.address!r}, model={self.model!r})"


@dataclass(frozen=True)
class Status:
    """What patchbay does with the engine's files, for the page and the poll.
    `state`: off (no managed engine), unreachable (patchbay can't reach the
    folder), hand-written (a file there isn't patchbay's), idle (no device to
    write, and nothing written yet), current, pending (`status` only: the
    next write changes the files), or written. `why` says what to
    do, in words that name no secret. `left_out` maps a device to why it isn't
    in the list. `quiet`: nothing is lost, because no login exists yet, so
    the poll doesn't warn and the page says it in passing."""
    state: str
    why: str | None = None
    devices: int = 0
    left_out: dict[str, str] = field(default_factory=dict)
    quiet: bool = False
    paused: tuple[str, ...] = ()    # the devices whose backups are paused on Settings (#552)
    kept: tuple[str, ...] = ()      # the switch: the hand-written files kept aside, by new name
    # hand-written only: the files that aren't patchbay's, and the devices
    # that patchbay's list would have, for the switch's review
    foreign: tuple[str, ...] = ()
    listed: tuple[str, ...] = ()

    def switch_id(self) -> str:
        """What a review of the switch to patchbay's files showed: the
        hand-written files by name, and the devices that patchbay's list
        would have and leave out. A confirmation that doesn't match it is
        stale. Names no secret."""
        parts = [list(self.foreign), list(self.listed), sorted(self.left_out)]
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:16]


def nodes(doc: Mapping[str, Any], saved: Mapping[str, tuple[str, str]],
          vault: Vault) -> tuple[list[Node], dict[str, str]]:
    """The devices for the list, and why each other device with a login is
    left out. A login's password goes only to the devices, at the addresses,
    it was saved for. A device whose backups are paused on Settings (#552)
    is neither: it keeps its login, and `paused` names it."""
    devices = {d["name"]: d for d in doc.get("devices", ())}
    logins = {e["name"]: e for e in doc.get("logins", ())}
    opened: dict[str, tuple[list[list[str]], str, str | None] | str] = {}
    out, left = [], {}
    for e in doc.get("device_logins", ()):
        name, login = e["device"], e["login"]
        if e.get("paused"):
            continue
        if name not in devices:
            left[name] = "it isn't one of the devices on Settings"
            continue
        if login not in logins:
            left[name] = f"its login, {login}, doesn't exist"
            continue
        if login not in opened:
            if login not in saved:
                opened[login] = "its login has no password: enter one on Settings"
            else:
                try:
                    opened[login] = store.open_login_all(vault, login, saved[login][0])
                except KeyProblem as why:
                    opened[login] = f"patchbay can't read its login's password. {why}"
        got = opened[login]
        if isinstance(got, str):
            left[name] = got
            continue
        was_for, password, enable = got
        address = devices[name]["address"]
        if [name, address] not in was_for:
            left[name] = (f"its login's password was saved before {name} had that login, or "
                          "that address: to send it there, select Edit on the device's row "
                          "under Settings > Devices, and save")
            continue
        out.append(Node(name, address, e["model"], logins[login]["user"], password, enable))
    return sorted(out, key=lambda n: n.name), left


def render_list(found: list[Node]) -> str:
    lines = []
    for n in found:
        fields = (n.name, n.address, n.model, n.user, n.password, n.enable or NO_ENABLE)
        # the settings' checks already refuse these, but not always did: a
        # line must never split, for any reader (settings_store.fits_a_field)
        if any(not f or not store.fits_a_field(f) for f in fields):
            continue
        lines.append("\t".join(fields))
    return LIST_HEAD + "".join(f"{ln}\n" for ln in lines)


def engine_managed(settings: Any) -> bool:
    """Whether the stack runs a config backup engine for patchbay, and patchbay
    uses it: its link file is valid, and no source that you typed takes its
    place. patchbay writes for no other engine."""
    return any(m.role == "config-backup" and m.state == "polled"
               for m in getattr(settings, "managed", ()))


def reads_repo(settings: Any, configs_dir: str | None = None) -> bool:
    """Whether patchbay reads the engine's history from its folder
    (config_repo.py) rather than from Oxidized's web API: the engine is
    managed, and its config is patchbay's, which turns the web listener off.
    Until patchbay writes it, the web API is read, as the engine's own
    config may have a listener. A hand-written config keeps its listener, and
    patchbay keeps reading the web API, as it does from an Oxidized that you
    run yourself. A folder that patchbay can't reach can't be read either."""
    if not engine_managed(settings):
        return False
    try:
        folder = _open_folder(configs_dir or CONFIGS_DIR)
    except OSError:
        return False
    try:
        data = _read(folder, CONFIG)
        return data is not None and _ours(data)
    except OSError:
        return False
    finally:
        os.close(folder)


def _read(folder: int, name: str) -> bytes | None:
    """A file in the folder, None when it isn't there. A link, a folder, or
    anything else that isn't a regular file raises OSError: it isn't
    patchbay's, so it stays. NAME is one name in the folder, never a path,
    since O_NOFOLLOW guards only a path's last part."""
    if "/" in name or name in ("", ".", ".."):
        raise ValueError(f"not a file's name: {name!r}")
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise IsADirectoryError(name)
        data = f.read(READ_MAX + 1)
    if len(data) > READ_MAX:
        raise OSError(f"{name} is too large")
    return data


def _ours(data: bytes | None) -> bool:
    return data is None or data.split(b"\n", 1)[0] == MARK.encode()


def _put(folder: int, name: str, text: str, group: int) -> None:
    """Write `name` whole: a temporary file, mode 0440 in the engine's group,
    then a rename over the old one."""
    tmp = f"{TEMP}{name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o440,
                 dir_fd=folder)
    try:
        try:
            os.fchown(fd, -1, group)
            os.fchmod(fd, 0o440)        # whatever the umask took away or added
            with os.fdopen(fd, "wb", closefd=False) as f:
                f.write(text.encode())
                f.flush()
                os.fsync(f.fileno())
        finally:
            os.close(fd)
        os.rename(tmp, name, src_dir_fd=folder, dst_dir_fd=folder)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp, dir_fd=folder)
        raise
    with contextlib.suppress(OSError):
        os.fsync(folder)


def _sweep(folder: int) -> None:
    """Remove temporary files that a stop cut off."""
    for entry in os.listdir(folder):
        if entry.startswith(TEMP) and entry.endswith(".tmp"):
            with contextlib.suppress(OSError):
                os.unlink(entry, dir_fd=folder)


def _open_folder(configs_dir: str) -> int:
    return os.open(configs_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


UNREACHABLE = "patchbay can't reach the config backup engine's folder at {path}: {what}. {fix}"
# what a newer stack file, or unit bundle, does about it
MOUNTS = " (it mounts the folder in patchbay and adds patchbay to the engine's group)"


NOT_READABLE = ("patchbay can't read the config backup engine's {name} at {where}: the "
                "engine's group, which patchbay is in, can't read it (mode {mode}), so patchbay "
                "can't tell whether it is its own. The config backup engine gives its group read "
                "on {name} each time it starts: restart the config backup engine, or run "
                "`chmod g+r {name}` in the engine's folder on the host.")


NOT_ENGINES = ("patchbay can't read the config backup engine's {name} at {where}: it belongs "
               "to {owner}, not to the engine's user and group ({engine}), so patchbay can't "
               "tell whether it is its own. In the engine's folder on the host, run "
               "`chown {engine} {name}` and `chmod g+r {name}`, then restart the config "
               "backup engine.")


LINKED = ("patchbay can't read the config backup engine's {name} at {where}: the engine's "
          "group, which patchbay is in, can't read it, and the engine leaves it as it is, since "
          "it has {links} names (hard links). In the engine's folder on the host, replace "
          "{name} with a copy of its own, then run `chmod g+r {name}`.")


NOT_SEARCHABLE = ("patchbay can't open the files in the config backup engine's folder at "
                  "{path}: its group, which patchbay is in, can't open the names in it (mode "
                  "{mode}). The config backup engine of this release makes the folder its "
                  "group's each time it starts: pull its image again, and restart it.")


CANT_READ = ("patchbay can't read the config backup engine's {name} at {where}: {what}, so "
             "it can't tell whether the file is its own, and leaves both files as they are.")


NOT_WRITABLE = ("patchbay can't write in the config backup engine's folder at {path}: its "
                "group, which patchbay is in, can't write there (mode {mode}). The config "
                "backup engine of this release makes the folder writable by its group "
                "each time it starts: pull its image again, and restart it.")


def _unreachable(env: Mapping[str, str], configs_dir: str, what: str) -> str:
    return UNREACHABLE.format(path=configs_dir, what=what,
                              fix=stack.update_again(env, MOUNTS))


def _unreadable(env: Mapping[str, str], folder: int, configs_dir: str, name: str,
                e: OSError) -> str:
    """Why patchbay can't read one of the engine's files, and what fixes it
    (#480), from the file's owner and mode, never from what it holds. The
    stack file is the fix only when patchbay isn't in the folder's group."""
    where = os.path.join(configs_dir, name)
    at = os.fstat(folder)
    st: os.stat_result | None
    try:
        st = os.stat(name, dir_fd=folder, follow_symlinks=False)
    except OSError:
        st = None
    if isinstance(e, PermissionError):
        if at.st_gid not in (os.getegid(), *os.getgroups()):
            return _unreachable(env, configs_dir, "patchbay isn't in the group that owns it")
        if st is None:      # the folder's group can't open the names in it
            return NOT_SEARCHABLE.format(path=configs_dir, mode=f"{stat.S_IMODE(at.st_mode):o}")
        if stat.S_ISREG(st.st_mode) and (st.st_uid, st.st_gid) != (at.st_uid, at.st_gid):
            return NOT_ENGINES.format(name=name, where=where,
                                      owner=f"{st.st_uid}:{st.st_gid}",
                                      engine=f"{at.st_uid}:{at.st_gid}")
        if stat.S_ISREG(st.st_mode) and st.st_nlink != 1:   # the engine leaves it alone
            return LINKED.format(name=name, where=where, links=st.st_nlink)
        if stat.S_ISREG(st.st_mode) and not st.st_mode & stat.S_IRGRP:
            return NOT_READABLE.format(name=name, where=where,
                                       mode=f"{stat.S_IMODE(st.st_mode):o}")
    if st is not None and not stat.S_ISREG(st.st_mode):
        what = ("it is a link, which patchbay never reads through" if stat.S_ISLNK(st.st_mode)
                else "it isn't a regular file")
    else:
        what = e.strerror or str(e) or type(e).__name__
    return CANT_READ.format(name=name, where=where, what=what)


KEPT = ".hand-written-"                  # what a kept hand-written file's name has after its own
KEEP_KEY = "config_backup_keep"         # app_state: the switch asked the next write to keep them
KEEP_S = 7 * 86400                      # ...and how long that request lasts


def ask_keep(conn: sqlite3.Connection) -> None:
    """A signed-in session confirmed the switch to patchbay's files (#470):
    the next write keeps the hand-written files beside patchbay's and
    replaces them, and so does each one after it until one has. Commits."""
    conn.execute("INSERT INTO app_state (key, value) VALUES (?, ?) ON CONFLICT(key) "
                 "DO UPDATE SET value = excluded.value", (KEEP_KEY, str(time.time())))
    conn.commit()


def _asked(conn: sqlite3.Connection) -> bool:
    """Whether the switch asked to keep the files, in the last KEEP_S: a
    request that never could be met doesn't wait for a router.db that
    someone writes months later."""
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (KEEP_KEY,)).fetchone()
    try:
        return row is not None and time.time() - float(row[0]) < KEEP_S
    except ValueError:
        return False


def _done_keeping(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:     # never a caller's open transaction
        conn.execute("DELETE FROM app_state WHERE key = ?", (KEEP_KEY,))
        conn.commit()


def _keep(folder: int, name: str, data: bytes, group: int) -> str:
    """Keep a copy of a hand-written file beside it, under a name that no
    file has, mode 0440 in the engine's group: it can hold passwords
    (ADR-0007). The file itself stays until `_put` replaces it, so the
    engine never finds it missing. Returns the copy's name. Never deletes
    anything."""
    for entry in sorted(os.listdir(folder)):     # a retry: the copy is there already
        if entry.startswith(name + KEPT):
            with contextlib.suppress(OSError):
                if _read(folder, entry) == data:
                    return entry
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    for n in range(1, 100):
        kept = f"{name}{KEPT}{stamp}" + (f"-{n}" if n > 1 else "")
        try:
            fd = os.open(kept, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o440,
                         dir_fd=folder)
            break
        except FileExistsError:
            continue
    else:
        raise FileExistsError(name)
    try:
        try:
            os.fchown(fd, -1, group)
            os.fchmod(fd, 0o440)
            with os.fdopen(fd, "wb", closefd=False) as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
        finally:
            os.close(fd)
    except BaseException:
        with contextlib.suppress(OSError):      # only the partial copy this call made
            os.unlink(kept, dir_fd=folder)
        raise
    return kept


def _sync(conn: sqlite3.Connection, env: Mapping[str, str], settings: Any,
          configs_dir: str, apply: bool) -> Status:
    if not engine_managed(settings):
        return Status("off")
    try:
        folder = _open_folder(configs_dir)
    except OSError as e:
        what = "it isn't there" if isinstance(e, FileNotFoundError) else (
            e.strerror or type(e).__name__)
        return Status("unreachable", _unreachable(env, configs_dir, what),
                      quiet=not store.read(conn).doc.get("logins"))
    try:
        if apply:
            # a filesystem without locks (some network shares) still gets the
            # files; two writers at one moment could then leave the older
            # settings there until the next poll
            with contextlib.suppress(OSError):
                fcntl.flock(folder, fcntl.LOCK_EX)
        stored = store.read(conn)       # under the lock: the newest settings win
        found, left = nodes(stored.doc, stored.login_secrets, Vault(env))
        text = render_list(found)
        have: dict[str, bytes | None] = {}
        for n in (CONFIG, LIST):
            try:
                have[n] = _read(folder, n)
            except OSError as e:
                return Status("unreachable", _unreadable(env, folder, configs_dir, n, e),
                              len(found), left)
        foreign = [n for n in (CONFIG, LIST) if not _ours(have[n])]
        # the switch, once confirmed: patchbay's files take the place of the
        # hand-written ones, which stay beside them. Only with a device to
        # write, or the engine would be left with no list at all
        if not foreign and apply and _asked(conn):
            _done_keeping(conn)
        keep = apply and bool(foreign) and bool(found) and _asked(conn)
        if foreign and not keep:
            return Status("hand-written", (
                f"The config backup engine's {' and '.join(foreign)} "
                f"{'are' if len(foreign) > 1 else 'is'} not patchbay's, so patchbay leaves "
                "both files as they are. To have patchbay write them, add the devices and "
                "their logins on Settings, then switch the engine to patchbay's files under "
                "Config backup logins, or move both files out of the engine's folder."),
                len(found), left,
                quiet=not stored.doc.get("logins"), foreign=tuple(foreign),
                listed=tuple(n.name for n in found))
        if have[LIST] is None and not found:
            return Status("idle", None, 0, left)
        want = {CONFIG: CONFIG_TEXT.encode(), LIST: text.encode()}
        if all(have[n] == want[n] for n in want):
            return Status("current", None, len(found), left)
        if not apply:
            return Status("pending", None, len(found), left)
        st = os.fstat(folder)
        group = st.st_gid
        kept: list[str] = []
        try:
            _sweep(folder)
            if keep:
                for n in foreign:
                    kept.append(_keep(folder, n, have[n] or b"", group))
            # the config first: the engine starts once the list has a device,
            # and without its config it would write a default one and exit
            for n in (CONFIG, LIST):
                if have[n] != want[n]:
                    _put(folder, n, want[n].decode(), group)
        except PermissionError:
            if group not in (os.getegid(), *os.getgroups()):
                return Status("unreachable", _unreachable(
                    env, configs_dir, "patchbay isn't in the group that owns it"),
                    len(found), left, kept=tuple(kept))
            return Status("unreachable", NOT_WRITABLE.format(
                path=configs_dir, mode=f"{stat.S_IMODE(st.st_mode):o}"), len(found), left,
                kept=tuple(kept))
        except OSError as e:
            what = e.strerror or type(e).__name__
            return Status("unreachable", _unreachable(
                env, configs_dir, f"it can't write there ({what})"), len(found), left,
                kept=tuple(kept))
        if keep:
            _done_keeping(conn)
        return Status("written", None, len(found), left, kept=tuple(kept))
    finally:
        os.close(folder)


@dataclass(frozen=True)
class Waiting:
    """What a managed engine with nothing to back up waits for. `login`:
    devices exist, and none has a login that works, so someone has to act on
    Settings > Logins. Without it, there is no device yet, which is normal.
    `paused`: the user paused every backup. `broken`: a saved password can't
    be read, which is a fault and not a wait."""
    text: str
    login: bool
    paused: bool = False
    broken: bool = False


def _names(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _logins(names: list[str]) -> str:
    return f"the login{'' if len(names) == 1 else 's'} {_names(names)}"


def _unreadable_logins(env: Mapping[str, str], saved: Mapping[str, tuple[str, str]],
                       names: Iterable[str]) -> list[str]:
    """The logins whose saved password can't be opened, such as after a
    restore without the key file."""
    vault, out = Vault(env), []
    for name in sorted(set(names) & set(saved)):
        try:
            store.open_login_all(vault, name, saved[name][0])
        except KeyProblem:
            out.append(name)
    return out


def waiting(conn: sqlite3.Connection, env: Mapping[str, str], settings: Any,
            configs_dir: str | None = None) -> Waiting | None:
    """Why the managed engine can't have started yet: no device has a usable
    login, and patchbay has written it nothing, so it waits with no listener
    (images/config-backup/entrypoint.sh). None when it has something to run
    on, or when patchbay can't tell, such as a folder it can't reach: a real
    failure is never taken for waiting. Only what patchbay itself knows: a
    caller still has to see the connection refused (`refused`)."""
    try:
        now = status(conn, env, settings, configs_dir)
        if now.state != "idle":
            return None
        stored = store.read(conn)
    except (sqlite3.Error, store.DeclarationReadError):
        return None
    if not stored.doc.get("devices"):
        return Waiting("No devices to back up", login=False)
    used = [e for e in stored.doc.get("device_logins", ()) if not e.get("paused")]
    if not used:
        if stored.doc.get("device_logins"):
            return Waiting("Backups are paused for every device", login=True, paused=True)
        return Waiting("Waiting for a login: no device has a config backup login yet",
                       login=True)
    known = {e["name"] for e in stored.doc.get("logins", ())}
    broken = _unreadable_logins(env, stored.login_secrets,
                                (e["login"] for e in used if e["login"] in known))
    if broken:
        return Waiting(f"patchbay can't read the saved password of {_logins(broken)}. Put the "
                       "key file back, or enter the password again.", login=True, broken=True)
    unsaved = sorted({e["login"] for e in used
                      if e["login"] in known and e["login"] not in stored.login_secrets})
    if unsaved:
        why = f"{_logins(unsaved)} {'has' if len(unsaved) == 1 else 'have'} no saved password"
    elif now.left_out:
        device, reason = sorted(now.left_out.items())[0]
        more = len(now.left_out) - 1
        why = f"{device}: {reason}" + (f" (and {more} more)" if more else "")
    else:
        why = "no device has a login that works"
    return Waiting(f"Waiting for a login: {why}", login=True)


def waiting_for(conn: sqlite3.Connection, env: Mapping[str, str], settings: Any,
                error: BaseException) -> Waiting | None:
    """`waiting`, when `error` is the refused connection that waiting
    explains, from the managed engine."""
    if not engine_managed(settings) or not refused(error):
        return None
    return waiting(conn, env, settings)


def list_written(configs_dir: str | None = None) -> float | None:
    """When patchbay last changed the engine's device list, or None."""
    try:
        return os.stat(os.path.join(configs_dir or CONFIGS_DIR, LIST)).st_mtime
    except OSError:
        return None


def refused(error: BaseException | None) -> bool:
    """Whether a request failed because nothing listens at the address. A name
    that doesn't resolve, a timeout, or an answer that is an error isn't it."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        if isinstance(error, ConnectionRefusedError) \
                or getattr(error, "errno", None) == errno.ECONNREFUSED:
            return True
        seen.add(id(error))
        error = error.__cause__ or error.__context__
    return False


def status(conn: sqlite3.Connection, env: Mapping[str, str], settings: Any,
           configs_dir: str | None = None) -> Status:
    """What `write` would find, without writing: for the Settings page."""
    return _with_paused(conn, _sync(conn, env, settings, configs_dir or CONFIGS_DIR, False))


def write(conn: sqlite3.Connection, env: Mapping[str, str], settings: Any,
          configs_dir: str | None = None) -> Status:
    """Write the engine's config and device list from the settings, when the
    engine is managed and the files are patchbay's. Writes only what changed.
    After the switch (`ask_keep`), hand-written files are kept beside
    patchbay's and replaced, when there is a device to write: `Status.kept`
    names the copies. Raises sqlite3.Error and DeclarationReadError; any
    trouble with the folder is in the Status."""
    return _with_paused(conn, _sync(conn, env, settings, configs_dir or CONFIGS_DIR, True))


def paused(doc: Mapping[str, Any]) -> tuple[str, ...]:
    """The devices whose backups are paused on Settings (#552)."""
    return tuple(sorted(e["device"] for e in doc.get("device_logins", ()) if e.get("paused")))


def _with_paused(conn: sqlite3.Connection, st: Status) -> Status:
    if st.state == "off":
        return st
    return replace(st, paused=paused(store.read(conn).doc))
