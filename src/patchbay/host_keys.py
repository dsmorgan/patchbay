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
  "unknown_model", "since": <epoch>, "tried": <epoch>, "model": ...}},
  "forgotten": {<nonce>: {"name": ..., "at": <epoch>}}, "models": [...]}`.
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
...], "nonce": <32 hex digits>, "requested": <UTC time>}`. It holds no
secret. The engine removes the keys recorded for that address whose
fingerprints the request names, records the nonce under `forgotten`, and
records the key that the device presents next. Because the request names
its keys, one that the engine reads again, say after `state.json` is lost,
removes nothing that it recorded since. A new request for the
same device replaces the last one. The history records that a key was
forgotten.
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

from . import config_backup, config_repo, rotation, settings_store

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
    presented), forgetting (a request waits for the engine), unknown_model
    (the engine's Oxidized has no such model, so the device stays out of its
    list), or unknown (the engine hasn't said yet)."""
    name: str
    address: str
    state: str
    keys: tuple[Key, ...] = ()
    since: int | None = None
    tried: int | None = None
    presented: str = ""
    model: str = ""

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
                    "key, forget the recorded key on Settings")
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

    @property
    def can_forget(self) -> bool:
        return self.requests and self.writable

    def lacks(self, model: str) -> bool:
        """Whether the engine said which models it has, and MODEL isn't one."""
        return self.models is not None and model not in self.models


def _when(epoch: int | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(epoch)) if epoch else ""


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


def read(settings: Any, configs_dir: str | None = None) -> View | None:
    """The host keys of the devices in patchbay's device list, or None when
    patchbay doesn't write the engine's config, which alone checks them.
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
    out = []
    for name, address, model in listing:
        keys = tuple(known.get(_host(address), ()))
        info = devices.get(name) if isinstance(devices.get(name), dict) else {}
        since, tried = _int(info.get("since")), _int(info.get("tried"))
        if info.get("address") != address:
            since = tried = None        # what the engine said was about another address
        asked = rotation.read_request(_forget_file(name)) if writable else None
        pending = (asked is not None and asked.get("name") == name
                   and isinstance(asked.get("nonce"), str) and NONCE.fullmatch(asked["nonce"])
                   and asked["nonce"] not in forgotten)
        run = runs.get(name)
        odd = ((models is not None and model not in models)
               or (info.get("state") == "unknown_model" and info.get("model") == model
                   and info.get("address") == address))
        if pending:
            st = "forgetting"
        elif odd:
            st = "unknown_model"
        elif (keys and run and run.status != "success" and run.error in CHANGED
              and (since is None or (run.end or 0) >= since)):
            st = "changed"
        elif keys:
            st = "recorded"
        elif info.get("state") == "waiting" and tried:
            st = "waiting"
        else:
            st = "unknown"
        out.append(Device(name, address, st, keys, since, tried,
                          run.presented if run and st == "changed" else "",
                          model if MODEL.fullmatch(model) else ""))
    return View(tuple(out), state.get("requests") is True, writable, bool(state), problems,
                models=models)


def warnings(view: View | None) -> list[str]:
    """The poll's lines: what patchbay couldn't read, a device whose key
    changed, one that the engine tried and couldn't read a key from, and one
    whose model the engine's Oxidized hasn't got."""
    if view is None:
        return []
    return [*view.problems, *(f"{d.name}: {d.why}" for d in view.devices
                              if d.state in ("changed", "waiting", "unknown_model"))]


def forget(conn: sqlite3.Connection, settings: Any, name: str, who: str,
           configs_dir: str | None = None) -> None:
    """Ask the engine to forget the host key recorded for the device NAME, at
    its address in patchbay's list, and record that in the history. Raises
    Unavailable, or OSError when the request can't be written (nothing is
    then recorded)."""
    view = read(settings, configs_dir)
    if view is None:
        raise Unavailable("patchbay doesn't write the config backup engine's config, so the "
                          "engine checks no host key.")
    if not view.writable:
        raise Unavailable("patchbay can't write to the config backup engine's requests volume. "
                          "Download the stack file of this release again, then run "
                          "`docker compose up -d`.")
    if not view.requests:
        raise Unavailable("the config backup engine doesn't see its requests volume. Download "
                          "the stack file of this release again, then run "
                          "`docker compose up -d`.")
    device = next((d for d in view.devices if d.name == name), None)
    if device is None:
        raise Unavailable(f"{name} isn't in the engine's device list. Reload the page.")
    if not device.keys:
        raise Unavailable(f"the engine has no host key recorded for {name}.")
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        settings_store._record(conn, who, [(settings_store.HOST_KEY, None,
                                            f"{name} at {device.address}: forgotten")])
        rotation.put_request(_forget_file(name), {
            "format": 1, "forget": "host-key", "name": name, "address": device.address,
            "keys": [k.fingerprint for k in device.keys], "nonce": secrets.token_hex(16),
            "requested": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
        conn.commit()
    except BaseException:
        conn.rollback()
        raise

