"""The SSH host keys of the managed config backup engine's devices (#425,
ADR-0007).

Oxidized has two settings for host keys: check none, or check each one
against `known_hosts` (`secure: true`). Nothing in between, such as trusting
a key on first use, so the engine's image fills `known_hosts` itself
(images/config-backup/hostkeys.rb): it reads the address of each device in
patchbay's `router.db` that has no recorded key, asks it for its host key
with a key exchange of Oxidized's own SSH library, net-ssh, with every
algorithm that library has (it sends no login), records the key, and copies that
device's line into its own list, `hostkeys/router.db`, which the config that
patchbay writes has Oxidized read. A device without a recorded key stays out
of Oxidized's list, so its login goes nowhere. A device whose key changed
stays in, and Oxidized refuses the key before it sends the login: the image's
hook records the error, Net::SSH::HostKeyMismatch, in `status/<name>`
(config_repo.Run), and this module says so. A device whose model Oxidized
hasn't got stays out too, unasked for its key: Oxidized would log its whole
node, logins included. This module says that too, and Settings marks each
model that the engine doesn't have.

patchbay itself contacts no device. It reads these files in the engine's
folder, written by the engine:

- `hostkeys/known_hosts`: OpenSSH's format, one line for each key: the
  device's address, the key's type, and the key. patchbay shows each key's
  SHA-256 fingerprint, as `ssh-keygen -l` writes it.
- `hostkeys/state.json`: `{"format": 1, "requests": <bool>, "devices":
  {<name>: {"address": ..., "state": "recorded" | "waiting" |
  "unknown_model", "since": <epoch>, "tried": <epoch>, "listed": <epoch>, "model": ...,
  "refused": <fingerprint>, "expect": <fingerprint>}}, "forgotten": {<nonce>:
  {"name": ..., "at": <epoch>, "types": [...]}}, "models": [...]}`.
  `refused` (#460): the key that the device presented, which the engine
  declined because a forget request expects another one, `expect`.
  `listed` (#682): when the engine last put the device, or its changed login,
  model, or address, in Oxidized's list, which has Oxidized try it at once.
  `requests` says whether the engine sees its requests volume, and `models`
  lists the models that its Oxidized has (images/config-backup/models.rb,
  and each model/<name>.rb of the engine's folder that Oxidized's loader
  takes). A device's `model_file` says that the engine's folder has a file
  for its model that the loader doesn't take. A reader ignores keys it
  doesn't know.

Both are read from inside `hostkeys/`, opened as a real folder: a link in
its place is refused, as a link at either file is.

patchbay never reads the engine's `hostkeys/router.db`, which holds the
logins.

To forget a key, as after a device was replaced, a signed-in session on
Settings writes a request into the engine's own requests volume,
`requests-config-backup` (through
rotation.put_request, the volume's one writer), one file for each device:
`host-key-forget-<16 hex digits of the name's SHA-256>.json`, `{"format": 1,
"forget": "host-key", "name": ..., "address": ..., "keys": [<fingerprint>,
...], "expect": <fingerprint>, "nonce": <32 hex digits>, "requested": <UTC
time>}`. It holds no secret. The engine removes the keys recorded for that
address whose fingerprints the request names, records the nonce under
`forgotten`, and records the key that the device presents next. Because the
request names its keys, one that the engine reads again, say after
`state.json` is lost, removes nothing that it recorded since. A new request
for the same device replaces the last one. The history records that a key
was forgotten.

`expect` (#460) is optional: the fingerprint that Settings showed with the
warning, such as the key that Oxidized refused, which the operator confirms
by forgetting the key. The engine then records only a key with that
fingerprint, so nothing else is trusted in the window after **Forget key**.
Without it, the engine trusts the next key, as before. The engine counts a
request only while patchbay lists its device at its address, so one left
behind by a device that was removed or moved holds no address back. A
forget while one waits for the engine is refused. A request with
`expect` may name no key to forget (`keys: []`), to confirm a key that the
engine declined. The engine image of 0.39.0 ignores `expect`, a key it
doesn't know, and trusts the next key (the history below then warns), and
it skips a request without keys.

patchbay keeps the fingerprints that it saw the engine record, by device and
address, in its database (`host_key_history`, #460). The poll records them
(`record`), never a page. A recorded key that isn't one of them, or isn't
the one that a forget request expects, is `unexpected`, on Settings and in
the poll, as after the engine lost its `hostkeys/` folder and trusted the
next key again. Forgetting the key clears it, and the engine records the
key again only if the device still presents the one that the warning
showed. That is the one way to clear it, so every new key that patchbay
trusts went through the engine's check.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any

from . import config_backup, config_repo, db, rotation, settings_store, stack
from .timefmt import local_time

STATE_FILE, KNOWN_FILE = "state.json", "known_hosts"     # in hostkeys/
STATE = f"{config_backup.HOSTKEYS}/{STATE_FILE}"
KNOWN = f"{config_backup.HOSTKEYS}/{KNOWN_FILE}"
MODEL = re.compile(r"[a-z0-9_]{1,40}")
MODELS_MAX = 5000
STATE_MAX = 1_000_000
KNOWN_MAX = 4_000_000
KNOWN_LINES = 10_000    # lines of known_hosts, and addresses in them, that patchbay reads
KEYS_MAX = 16           # keys for one address: the engine records one
FORGET = "host-key-forget-{}.json"
NONCE = re.compile(r"[0-9a-f]{32}")
FINGERPRINT = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")
# the errors that Oxidized raises when a key doesn't match the recorded one
CHANGED = ("Net::SSH::HostKeyMismatch",)
TYPES = {"ssh-ed25519": "ED25519", "ecdsa-sha2-nistp256": "ECDSA", "ecdsa-sha2-nistp384": "ECDSA",
         "ecdsa-sha2-nistp521": "ECDSA", "ssh-rsa": "RSA"}


class Unavailable(Exception):
    """Why a key can't be forgotten now, in words for the page."""


@dataclass(frozen=True)
class Key:
    kind: str                   # ED25519, ECDSA, RSA
    fingerprint: str            # SHA256:...


@dataclass(frozen=True)
class Device:
    """One device's host key, for Settings and the poll. `state`: recorded,
    waiting (no key yet), changed (Oxidized refused the key that it
    presented), unexpected (the engine recorded a key that patchbay didn't
    expect, #460; `was` names the ones it did), refused (the engine declined
    the key that the device presented, `presented`, because a forget
    request expects another, `expect`), forgetting (a request waits for the
    engine), unknown_model (the engine's Oxidized has no such model, so the
    device stays out of its list), or unknown (the engine hasn't said yet)."""
    name: str
    address: str
    state: str
    keys: tuple[Key, ...] = ()
    since: int | None = None
    tried: int | None = None
    presented: str = ""
    model: str = ""
    was: tuple[str, ...] = ()
    expect: str = ""
    listed: int | None = None       # when the engine gave Oxidized the line it has now (#682)

    @property
    def confirm(self) -> str:
        """The fingerprint that Settings shows with the warning, which a
        forget request then expects (#460): the key that Oxidized refused,
        the one that the engine declined, or the unexpected one that it
        recorded. Empty otherwise, and the engine then trusts the next key."""
        if self.state in ("changed", "refused"):
            return self.presented
        if self.state == "unexpected" and len(self.keys) == 1:
            return self.keys[0].fingerprint
        return ""

    @property
    def why(self) -> str:
        """In words that name no secret, for the page and the poll."""
        if self.state == "waiting":
            when = f", last tried {_when(self.tried)}" if self.tried else ""
            return (f"the engine hasn't recorded its SSH host key yet: nothing at {self.address} "
                    "answered on port 22 with a key exchange and a key type that Oxidized's SSH "
                    f"library supports{when}. The engine backs the device up once it has its key")
        if self.state == "changed":
            shown = f" ({self.presented})" if self.presented else ""
            return (f"its SSH host key changed: the engine refused the key that {self.address} "
                    f"presented{shown}, and sent no login. If you replaced the device or its "
                    "key, forget the recorded key on Settings"
                    + (": the engine then records only this key" if self.presented else ""))
        if self.state == "unexpected":
            return (f"its SSH host key changed without a forget request: the engine has "
                    f"{', '.join(k.fingerprint for k in self.keys)}, and patchbay expected "
                    f"{', '.join(self.was)}. The engine trusts the next key when it loses its "
                    "hostkeys folder, and Oxidized sends this device the login. Compare the "
                    "fingerprint with the device's own: if it is right, forget the key on "
                    "Settings, and the engine records it again only if the device still "
                    "presents it")
        if self.state == "refused":
            return (f"the engine didn't record the key that {self.address} presented "
                    f"({self.presented}): the forget request expects {self.expect}, so the "
                    "device gets no login. If the device's own fingerprint is the one "
                    "presented, forget the key again on Settings to record that one")
        if self.state == "forgetting":
            return ("the recorded key is being forgotten: the engine records the key that the "
                    "device presents next")
        if self.state == "unknown_model":
            return (f"the engine's Oxidized has no model {self.model or 'by that name'}, so the "
                    "engine leaves the device out of Oxidized's list: it gets no login and no "
                    "backup. Pick one of the engine's models for it under Config backup logins, "
                    "or, for a model file of your own in the engine's folder, make it load and "
                    "give it a model class with the file's name")
        if self.state == "unknown":
            return "the engine hasn't read its SSH host key yet"
        return ""


@dataclass(frozen=True)
class View:
    devices: tuple[Device, ...] = ()
    requests: bool = False      # the engine sees its requests volume
    writable: bool = False      # ...and patchbay may write there
    ready: bool = False         # the engine has written its state
    problems: list[str] = field(default_factory=list)
    # the models that the engine's Oxidized has, None when it hasn't said
    models: frozenset[str] | None = None
    # the nonces of the requests that the engine has done
    forgotten: frozenset[str] = frozenset()

    @property
    def can_forget(self) -> bool:
        return self.requests and self.writable

    def lacks(self, model: str) -> bool:
        """Whether the engine said which models it has, and MODEL isn't one."""
        return self.models is not None and model not in self.models


def _when(epoch: int | None) -> str:
    return local_time(epoch) if epoch else ""


def _host(token: str) -> str:
    """An address as Oxidized connects to it: `[addr]:22` is `addr`, and an
    IP address in its short form."""
    m = re.fullmatch(r"\[([^\]]+)\]:22", token)
    token = m.group(1) if m else token
    try:
        return ipaddress.ip_address(token).compressed
    except ValueError:
        return token.lower()


def fingerprint(blob: bytes) -> str:
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


class TooMany(ValueError):
    """known_hosts holds more than the engine ever writes: patchbay reads
    none of it."""


def parse_known(text: str) -> dict[str, list[Key]]:
    """address -> its keys, from known_hosts. Lines with a marker (@revoked,
    @cert-authority), a hashed host, or a key that doesn't decode are
    skipped: the engine writes none. Raises TooMany past KNOWN_LINES lines
    or addresses, or past KEYS_MAX keys for one address, in time linear in
    the text: the engine records one key for each device, and this runs on
    each poll and each load of Settings."""
    if text.count("\n") > KNOWN_LINES:
        raise TooMany(f"more than {KNOWN_LINES:,} lines")
    out: dict[str, list[Key]] = {}
    seen: dict[str, set[Key]] = {}
    names = 0
    for line in text.split("\n"):
        parts = line.split(None, 3)
        if len(parts) < 3 or parts[0].startswith(("#", "@", "|")) or parts[1] not in TYPES:
            continue
        try:
            blob = base64.b64decode(parts[2], validate=True)
        except (binascii.Error, ValueError):
            continue
        key = Key(TYPES[parts[1]], fingerprint(blob))
        hosts = parts[0].split(",", KNOWN_LINES)
        names += len(hosts)
        if names > KNOWN_LINES:
            raise TooMany(f"more than {KNOWN_LINES:,} addresses")
        for host in hosts:
            addr = _host(host)
            have = seen.setdefault(addr, set())
            if key in have:
                continue
            if len(have) >= KEYS_MAX:
                raise TooMany(f"more than {KEYS_MAX} keys for one address")
            have.add(key)
            out.setdefault(addr, []).append(key)
    return out


def _int(v: Any) -> int | None:
    return v if type(v) is int and 0 < v < 2 ** 40 else None


def _read(folder: int | None, name: str, most: int) -> bytes | None:
    if folder is None:
        return None
    try:
        return config_repo._read_file(folder, name, most)
    except OSError:
        return None


def _models(state: dict) -> frozenset[str] | None:
    got = state.get("models")
    if not isinstance(got, list) or len(got) > MODELS_MAX:
        return None
    return frozenset(m for m in got if isinstance(m, str) and MODEL.fullmatch(m))


def _forget_file(name: str) -> str:
    return FORGET.format(hashlib.sha256(name.encode()).hexdigest()[:16])


def _pending(name: str, forgotten: Any, writable: bool) -> bool:
    """Whether a request to forget NAME's key waits for the engine."""
    asked = rotation.read_request(_forget_file(name)) if writable else None
    return (asked is not None and asked.get("name") == name
            and isinstance(asked.get("nonce"), str) and bool(NONCE.fullmatch(asked["nonce"]))
            and asked["nonce"] not in forgotten)


# --- the fingerprints that patchbay saw (#460) -----------------------------------

TRUSTED, EXPECTED, FORGOTTEN = "trusted", "expected", "forgotten"


def _history(conn: sqlite3.Connection) -> dict[tuple[str, str], dict[str, str]]:
    """(name, address as Oxidized connects to it) -> {fingerprint: state}."""
    out: dict[tuple[str, str], dict[str, str]] = {}
    for name, address, fp, state in conn.execute(
            "SELECT name, address, fingerprint, state FROM host_key_history"):
        out.setdefault((name, address), {})[fp] = state
    return out


def _unexpected(keys: tuple[Key, ...], rows: dict[str, str]) -> tuple[str, ...]:
    """The fingerprints that patchbay expected, when the recorded KEYS aren't
    among them; () when they are, or when patchbay expects nothing yet (the
    device's first key, or the first after a forget without a fingerprint,
    which the engine trusts as it comes)."""
    now = {k.fingerprint for k in keys}
    expected = sorted(fp for fp, st in rows.items() if st == EXPECTED)
    trusted = sorted(fp for fp, st in rows.items() if st == TRUSTED)
    if expected:        # a forget request named the key to record next
        return () if now <= {*expected, *trusted} else tuple(expected)
    if not trusted or now <= set(trusted):
        return ()
    return tuple(trusted)


def read(settings: Any, configs_dir: str | None = None,
         conn: sqlite3.Connection | None = None) -> View | None:
    """The host keys of the devices in patchbay's device list, or None when
    patchbay doesn't write the engine's config, which alone checks them.
    With CONN, a key that patchbay didn't expect is `unexpected` (#460).
    Reads only."""
    folder_path = configs_dir or config_backup.CONFIGS_DIR
    if not config_backup.reads_repo(settings, folder_path):
        return None
    try:
        folder = os.open(folder_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    keys_dir = None
    try:
        listing = config_repo._list(_read(folder, config_backup.LIST, config_repo.LIST_MAX))
        # the engine's own folder, never a link in its place, and its files
        # read from inside it, as config_repo._status reads status/
        try:
            keys_dir = os.open(config_backup.HOSTKEYS,
                               os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
        except OSError:
            pass
        raw_state = _read(keys_dir, STATE_FILE, STATE_MAX)
        problems = []
        try:
            known = parse_known((_read(keys_dir, KNOWN_FILE, KNOWN_MAX) or b"").decode(
                "utf-8", "replace"))
        except TooMany as e:
            known = {}
            problems.append(f"patchbay reads none of the engine's known_hosts: it has {e}, and the "
                            "engine records one key for each device")
        try:
            runs = config_repo._status(folder)
        except OSError:
            runs = {}
    finally:
        if keys_dir is not None:
            os.close(keys_dir)
        os.close(folder)
    state: dict = {}
    if raw_state is not None:
        try:
            doc = json.loads(raw_state.decode("utf-8"))
            if isinstance(doc, dict) and doc.get("format") == 1 and type(doc["format"]) is int:
                state = doc
        except (ValueError, UnicodeDecodeError, RecursionError):    # past Python's own limits, too
            pass
    devices = state.get("devices") if isinstance(state.get("devices"), dict) else {}
    forgotten = state.get("forgotten") if isinstance(state.get("forgotten"), dict) else {}
    models = _models(state)
    writable = rotation.requests_writable()
    history = _history(conn) if conn is not None else {}
    out = []
    for name, address, model in listing:
        keys = tuple(known.get(_host(address), ()))
        info = devices.get(name) if isinstance(devices.get(name), dict) else {}
        since, tried = _int(info.get("since")), _int(info.get("tried"))
        listed = _int(info.get("listed"))
        if info.get("address") != address:
            since = tried = listed = None        # what the engine said was about another address
        run = runs.get(name)
        odd = ((models is not None and model not in models)
               or (info.get("state") == "unknown_model" and info.get("model") == model
                   and info.get("address") == address))
        was = _unexpected(keys, history.get((name, _host(address)), {})) if keys else ()
        declined = [info.get(k) if isinstance(info.get(k), str) and FINGERPRINT.fullmatch(info[k])
                    else "" for k in ("refused", "expect")]
        presented = ""
        if _pending(name, forgotten, writable):
            st = "forgetting"
        elif odd:
            st = "unknown_model"
        elif was:
            st = "unexpected"
        elif (keys and run and run.status != "success" and run.error in CHANGED
              and (since is None or (run.end or 0) >= since)):
            st, presented = "changed", run.presented
        elif keys:
            st = "recorded"
        elif (info.get("state") == "waiting" and info.get("address") == address
              and all(declined)):
            st, presented = "refused", declined[0]
        elif info.get("state") == "waiting" and tried:
            st = "waiting"
        else:
            st = "unknown"
        out.append(Device(name, address, st, keys, since, tried, presented,
                          model if MODEL.fullmatch(model) else "", was,
                          declined[1] if st == "refused" else "", listed))
    return View(tuple(out), state.get("requests") is True, writable, bool(state), problems,
                models=models,
                forgotten=frozenset(n for n in forgotten if isinstance(n, str)))


def record(conn: sqlite3.Connection, view: View | None) -> None:
    """Record the fingerprints of the keys that the engine recorded and that
    patchbay expected, or that came first (#460). The poll calls this, in a
    transaction of its own, and commits it; with a caller's transaction
    open, it records nothing, and the next poll does. A device whose key is being
    forgotten, or that patchbay didn't expect, changes nothing: its warning
    stays until the key is forgotten. Each device is judged again inside the
    transaction, against the history and the request as they are then, so
    a forget that a page saved since the poll read the engine stands."""
    if view is None:
        return
    candidates = [d for d in view.devices if d.keys and d.state in ("recorded", "changed")]
    if not candidates or conn.in_transaction:     # never a caller's open transaction
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        history, now = _history(conn), time.time()
        for d in candidates:
            address = _host(d.address)
            rows = history.get((d.name, address), {})
            fps = {k.fingerprint for k in d.keys}
            if (_unexpected(d.keys, rows) or _pending(d.name, view.forgotten, view.writable)
                    or (all(rows.get(fp) == TRUSTED for fp in fps)
                        and EXPECTED not in rows.values())):
                continue
            for fp in sorted(fps):
                conn.execute(
                    "INSERT INTO host_key_history (name, address, fingerprint, state, since) "
                    "VALUES (?, ?, ?, ?, ?) ON CONFLICT (name, address, fingerprint) DO UPDATE "
                    "SET since = CASE WHEN state = ? THEN since ELSE excluded.since END, "
                    "state = excluded.state", (d.name, address, fp, TRUSTED, now, TRUSTED))
            # what a forget request expected is done with
            conn.execute("UPDATE host_key_history SET state = ?, since = ? WHERE name = ? "
                         "AND address = ? AND state = ?",
                         (FORGOTTEN, now, d.name, address, EXPECTED))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def warnings(view: View | None) -> list[str]:
    """The poll's lines: what patchbay couldn't read, a device whose key
    changed, or changed without a forget request, or that the engine
    declined, one that the engine tried and couldn't read a key from, and one
    whose model the engine's Oxidized hasn't got."""
    if view is None:
        return []
    return [*view.problems, *(f"{d.name}: {d.why}" for d in view.devices if d.state in (
        "changed", "unexpected", "refused", "waiting", "unknown_model"))]


def forget(conn: sqlite3.Connection, settings: Any, name: str, who: str,
           fingerprint: str = "", configs_dir: str | None = None) -> None:
    """Ask the engine to forget the host key recorded for the device NAME, at
    its address in patchbay's list, and record that in the history. With
    FINGERPRINT, the one that Settings showed with the device's warning
    (`Device.confirm`), the engine records only a key with that fingerprint
    next (#460); it must be the one that the device shows now, or the
    request is refused, so that what the operator confirmed is what the
    engine expects. Raises Unavailable, or OSError when the request can't be
    written (nothing is then recorded)."""
    from . import device_rename     # it imports this module

    view = read(settings, configs_dir, conn)
    if view is None:
        raise Unavailable("patchbay doesn't write the config backup engine's config, so the "
                          "engine checks no host key.")
    if not view.writable:
        raise Unavailable("patchbay can't write to the config backup engine's requests volume. "
                          + stack.update_again(os.environ))
    if not view.requests:
        raise Unavailable("the config backup engine doesn't see its requests volume. "
                          + stack.update_again(os.environ))
    device = next((d for d in view.devices if d.name == name), None)
    if device is None:
        raise Unavailable(f"{name} isn't in the engine's device list. Reload the page.")
    if device.state == "forgetting":
        # a page loaded before the request: another would replace it, and
        # the key that it expects
        raise Unavailable(f"a request to forget the key of {name} already waits for the engine. "
                          "Reload the page.")
    if not device.keys and device.state != "refused":
        raise Unavailable(f"the engine has no host key recorded for {name}.")
    if fingerprint != device.confirm:
        raise Unavailable(f"the key that the page showed for {name} isn't the one that the "
                          "engine has now. Reload the page.")
    address, now = _host(device.address), time.time()
    request = {"format": 1, "forget": "host-key", "name": name, "address": device.address,
               "keys": [k.fingerprint for k in device.keys], "nonce": secrets.token_hex(16),
               "requested": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    if fingerprint:
        request["expect"] = fingerprint
    if conn.in_transaction:
        raise RuntimeError("host_keys.forget needs a connection without an open transaction")
    conn.execute("BEGIN IMMEDIATE")
    try:
        if db.leased_for(conn, "rename") or device_rename.waits(conn, [name]):
            raise Unavailable("a device is being renamed now. Try again in a moment.")
        # the engine's list, read above, can be from before a change on Settings: the
        # engine matches a request to its device by name and address, so one for a name
        # that the device had would leave the expected key unchecked (#747)
        if not any(d["name"] == name and _host(d["address"]) == address
                   for d in settings_store.read(conn).doc.get("devices", ())):
            raise Unavailable(f"{name} at {device.address} isn't on the list on Settings anymore. "
                              "Reload the page.")
        settings_store._record(conn, who, [(settings_store.HOST_KEY, None, (
            f"{name} at {device.address}: forgotten"
            + (f"; the engine records only {fingerprint}" if fingerprint else "")))])
        # what patchbay expected of the device is done with: the next key
        # that the engine records is the one expected, or the first
        conn.execute("UPDATE host_key_history SET state = ?, since = ? WHERE name = ? "
                     "AND address = ? AND state != ?", (FORGOTTEN, now, name, address, FORGOTTEN))
        if fingerprint:
            conn.execute(
                "INSERT INTO host_key_history (name, address, fingerprint, state, since) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (name, address, fingerprint) DO UPDATE "
                "SET state = excluded.state, since = excluded.since",
                (name, address, fingerprint, EXPECTED, now))
        rotation.put_request(_forget_file(name), request)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def rename_waits(conn: sqlite3.Connection, settings: Any, name: str, address: str) -> str | None:
    """Why the device NAME can't get another name now, or None (#747). The
    engine matches a forget request to its device by name: after a rename it
    would take any key in place of the one that the operator confirmed, and
    send that device the login. `forget` refuses while a rename runs."""
    if not config_backup.engine_managed(settings):
        return None
    if conn.execute("SELECT 1 FROM host_key_history WHERE name = ? AND address = ? AND state = ?",
                    (name, _host(address), EXPECTED)).fetchone():
        return (f"The config backup engine hasn't recorded the SSH host key that you confirmed for "
                f"{name} yet, and it would lose track of that key with a new name. Rename the "
                "device after a poll shows its key as recorded. That needs its config backups "
                "to be on.")
    view = read(settings, None, conn)
    if view and any(d.name == name and d.state == "forgetting" for d in view.devices):
        return (f"The config backup engine is about to forget the SSH host key of {name}. Rename "
                "the device after that, in a minute.")
    return None


def rename(conn: sqlite3.Connection, old: str, new: str, address: str) -> None:
    """Move what patchbay saw of a device's keys to its new name (#747), so a
    warning about an unexpected key doesn't go away with a rename. What the new
    name had at that address, from an earlier rename, gives way. Never commits."""
    address = _host(address)
    if conn.execute("SELECT 1 FROM host_key_history WHERE name = ? AND address = ?",
                    (old, address)).fetchone():
        conn.execute("DELETE FROM host_key_history WHERE name = ? AND address = ?", (new, address))
        conn.execute("UPDATE host_key_history SET name = ? WHERE name = ? AND address = ?",
                     (new, old, address))
