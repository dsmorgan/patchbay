"""Managed engines (#351, ADR-0007): the monitoring and config backup engines
that the stack file runs for patchbay.

An engine is managed when the stack wrote its address (and token) into the
`link` volume, which patchbay mounts read-only. patchbay then polls it with
no source entry. A source entry that you type is external: it takes the
place of the managed engine, so one engine is never polled twice. The one
exception (#357) is an Oxidized entry that points at the stack's own config
backup engine through one of its names: that engine is managed all the
same, and patchbay writes its config, which turns its web listener off, so
the entry would reach nothing. The entry stays on Settings, unused, and an
upgrade note on Ops says so.

The link file `monitor.json` (format 1, written by images/monitor/setup.sh):

    {"format": 1, "role": "monitor", "engine": "librenms",
     "address": "http://monitor:8000", "account": "patchbay",
     "token_id": 1, "token": "1|<secret>", "created": "..."}

Each file's address must reach the stack's own engine (monitor or librenms
on port 8000; config-backup or oxidized on port 8888): a file can't point
patchbay, or the token, at another server. A reader ignores keys it doesn't know. The token is never a setting. It lives
in the fields of `config.Settings` for the length of one load, which is read
again for every poll and every page, so a new token needs no restart. The
text this module hands out for display (`Managed`, the reasons, the review
item) never holds it.

The config backup engine writes `config-backup.json` the same way
(images/config-backup/entrypoint.sh) into a volume of its own,
`link-config-backup`, mounted at /run/patchbay/link-config-backup, so that
the container that connects to devices never sees the monitoring token. The
file has no account and no token, because
Oxidized has no authentication:

    {"format": 1, "role": "config-backup", "engine": "oxidized",
     "address": "http://config-backup:8888", "version": "0.38.1",
     "created": "..."}

It counts as managed only when that file is valid. The checks are the same.

This module only reads.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlsplit

from . import review, sources

LINK_DIR = "/run/patchbay/link"        # where the stack file mounts the link volume
CONFIG_BACKUP_DIR = "/run/patchbay/link-config-backup"   # and the config backup engine's own volume
MONITOR_FILE = "monitor.json"
CONFIG_BACKUP_FILE = "config-backup.json"
FORMAT = 1
LINK_MAX = 16_384

# role -> (source it fills, what Settings calls it)
ROLES = {"monitor": ("librenms", "Monitoring engine"),
         "config-backup": ("oxidized", "Config backup engine")}
# the names and ports through which a saved entry reaches the built-in engines
# (the public stack called the monitoring engine `librenms`)
BUILT_IN = {"librenms": {("monitor", 8000), ("librenms", 8000)},
            "oxidized": {("oxidized", 8888), ("config-backup", 8888)}}
CHOICE = "managed-engine"      # the review items' behavior name prefix
SWITCH, KEEP = "switch", "keep"


class LinkProblem(Exception):
    """Why the link file can't be used, in words that name no secret."""


class NotWritten(LinkProblem):
    """There is no link file yet: the only problem that a new install has while
    its engines start."""


@dataclass(frozen=True)
class Link:
    address: str
    token: str = ""
    token_id: int | None = None

    def __repr__(self) -> str:          # the token never reaches a log through a repr
        return f"Link(address={self.address!r}, token_id={self.token_id!r})"


@dataclass(frozen=True)
class Managed:
    """One managed engine as the pages show it. Holds no secret.
    `state`: polled, waiting (the stack hasn't given patchbay what it needs;
    `why` says what), or shadowed (a source entry that you typed takes its
    place). `typed` says whether that entry points at the built-in engine.
    `starting`: it waits because the install is new, which is no fault (#683)."""
    role: str
    source: str
    title: str
    state: str
    address: str | None = None
    why: str | None = None
    typed: str | None = None            # None, "built-in", or "other"
    starting: bool = False


def is_volume(path: str) -> bool:
    """Whether `path` is a mount. The image has a `link` and a
    `link-config-backup` folder of its own, so a folder isn't enough (#465)."""
    return os.path.ismount(path)


def dir_present(link_dir: str | None = None) -> bool:
    """Whether this install runs the stack file's volume. Without it nothing
    is managed, and an install with its own engines works as before. Only a
    mount counts: the folder that the image bakes in says nothing."""
    return is_volume(link_dir or LINK_DIR)


def _port(parts) -> int | None:
    try:
        return parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    except ValueError:
        return None


def points_at_built_in(source: str, address: str) -> bool:
    """Whether a typed address reaches the built-in engine of this source
    through one of its names."""
    try:
        parts = urlsplit(address if "//" in address else f"//{address}", scheme="http")
        return ((parts.hostname or "").lower().rstrip("."), _port(parts)) in BUILT_IN.get(source, ())
    except ValueError:
        return False


def _read_doc(link_dir: str | None, name: str, who: str) -> dict:
    """One link file as a JSON object, or LinkProblem. `who` names the engine
    in the messages."""
    path = os.path.join(link_dir or LINK_DIR, name)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        raise NotWritten(f"the {who} hasn't written its link file yet") from None
    except OSError:
        raise LinkProblem("patchbay can't open the link file: check that the link volume is "
                          "mounted, and that the file belongs to patchbay's user") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise LinkProblem("the link file isn't a regular file")
        with os.fdopen(fd, "rb") as f:
            raw = f.read(LINK_MAX + 1)
    except OSError:
        raise LinkProblem("patchbay can't read the link file: check that the file belongs "
                          "to patchbay's user") from None
    if len(raw) > LINK_MAX:
        raise LinkProblem("the link file is too large")
    try:
        doc = json.loads(raw)
    except (ValueError, RecursionError):
        raise LinkProblem("the link file isn't valid JSON") from None
    if not isinstance(doc, dict):
        raise LinkProblem("the link file isn't a JSON object")
    version = doc.get("format")
    if isinstance(version, bool) or not isinstance(version, int):
        raise LinkProblem("the link file has no format number")
    if version != FORMAT:
        raise LinkProblem(f"the link file is format {version}, which this release of patchbay "
                          "doesn't read")
    return doc


def _address(doc: dict, source: str) -> str:
    """The file's address, only when it reaches the built-in engine of this
    source: a link file never points patchbay (and a token) at another server."""
    address = doc.get("address")
    try:
        if not isinstance(address, str):
            raise ValueError
        sources.check_address(address)
        parts = urlsplit(address)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError
    except ValueError:
        raise LinkProblem("the link file has no usable address") from None
    if not points_at_built_in(source, address):
        raise LinkProblem("the link file's address isn't the stack's own engine")
    return address


def read_link(link_dir: str | None = None) -> Link:
    """The monitoring engine's address and token, or LinkProblem."""
    doc = _read_doc(link_dir, MONITOR_FILE, "monitoring engine")
    if doc.get("role") != "monitor" or doc.get("engine") != "librenms":
        raise LinkProblem("the link file isn't for a LibreNMS monitoring engine")
    address, token, token_id = _address(doc, "librenms"), doc.get("token"), doc.get("token_id")
    if not isinstance(token, str) or not re.fullmatch(r"[\x21-\x7e]{1,512}", token):
        raise LinkProblem("the link file has no usable token")
    if isinstance(token_id, bool) or not isinstance(token_id, (int, type(None))):
        token_id = None
    return Link(address, token, token_id)


def read_config_backup_version(link_dir: str | None = None) -> str | None:
    """The config backup engine's version, as its link file records it (the
    image writes the version that it was built with), or None when the file
    doesn't say, isn't readable, or holds anything but a plain version."""
    try:
        doc = _read_doc(link_dir or CONFIG_BACKUP_DIR, CONFIG_BACKUP_FILE, "config backup engine")
    except LinkProblem:
        return None
    version = doc.get("version")
    if isinstance(version, str) and re.fullmatch(r"\d+(?:\.\d+){1,3}(?:[-.][0-9A-Za-z.]{1,20})?", version):
        return version
    return None


def read_config_backup_link(link_dir: str | None = None) -> str:
    """The config backup engine's address, or LinkProblem."""
    doc = _read_doc(link_dir or CONFIG_BACKUP_DIR, CONFIG_BACKUP_FILE, "config backup engine")
    if doc.get("role") != "config-backup" or doc.get("engine") != "oxidized":
        raise LinkProblem("the link file isn't for an Oxidized config backup engine")
    return _address(doc, "oxidized")


def resolve(typed: Mapping[str, str | None], link_dir: str | None = None,
            config_backup_dir: str | None = None, *,
            starting: bool = False) -> tuple[dict[str, str | None], tuple[Managed, ...]]:
    """The fields of Settings that managed engines fill, and how each engine
    stands. `typed` maps each source that has an entry to its address (None
    when unknown): that entry wins, so an engine never has two. Nothing is
    managed without its link volume: `link` for the monitoring engine,
    `link-config-backup` for the config backup engine. `starting`: the install
    is new, so an engine without a link file is still starting."""
    def waits(role: str, source: str, title: str, e: LinkProblem) -> Managed:
        new = starting and isinstance(e, NotWritten)
        return Managed(role, source, title, "waiting", starting=new, why=(
            f"the {title.lower()} is still starting, which takes a few minutes on a new install"
            if new else str(e)))

    dirs = {"monitor": link_dir or LINK_DIR, "config-backup": config_backup_dir or CONFIG_BACKUP_DIR}
    fields: dict[str, str | None] = {}
    out = []
    for role, (source, title) in ROLES.items():
        if not dir_present(dirs[role]):
            continue
        if source in typed:
            there = typed[source]
            kind = "built-in" if there and points_at_built_in(source, there) else "other"
            if role == "config-backup" and kind == "built-in":
                # the stack's own engine through its alias: managed all the
                # same, while its link file is good (#357)
                try:
                    address = read_config_backup_link(dirs[role])
                except LinkProblem:
                    pass
                else:
                    fields["oxidized_url"] = address
                    out.append(Managed(role, source, title, "polled", address=address,
                                       typed=kind))
                    continue
            out.append(Managed(role, source, title, "shadowed", typed=kind))
        elif role == "monitor":
            try:
                link = read_link(link_dir)
            except LinkProblem as e:
                out.append(waits(role, source, title, e))
            else:
                fields |= {"librenms_url": link.address, "librenms_token": link.token}
                out.append(Managed(role, source, title, "polled", address=link.address))
        else:
            try:
                address = read_config_backup_link(dirs[role])
            except LinkProblem as e:
                out.append(waits(role, source, title, e))
            else:
                fields["oxidized_url"] = address
                out.append(Managed(role, source, title, "polled", address=address))
    return fields, tuple(out)


def warnings(states: tuple[Managed, ...]) -> list[str]:
    """What Ops and the poll say about an engine that patchbay can't read."""
    return [f"{m.title.lower()}: {m.why}, so patchbay doesn't poll {sources.SOURCES[m.source].title}"
            for m in states if m.why and not m.starting]


# --- an entry that points at the built-in engine -----------------------------------

def _typed_built_in(source: str):
    """The entry still takes the engine's place: an Oxidized entry that the
    engine took over (#357) has nothing left to switch."""
    def check(conn: sqlite3.Connection, settings: Any) -> bool:
        return any(m.source == source and m.typed == "built-in" and m.state == "shadowed"
                   for m in getattr(settings, "managed", ()))
    return check


def entry_taken_over(settings: Any) -> bool:
    """Whether an Oxidized entry that points at the stack's own config backup
    engine is unused, because that engine is managed (#357)."""
    return any(m.role == "config-backup" and m.typed == "built-in" and m.state == "polled"
               for m in getattr(settings, "managed", ()))


CHECKS: dict[str, review.Check] = {f"managed:{s}": _typed_built_in(s) for s in BUILT_IN}


def offer(conn: sqlite3.Connection, settings: Any) -> bool:
    """Add the review item for each saved entry that reaches a built-in
    engine through its name. Once an item exists (open or dismissed) it isn't
    added again. Doesn't commit. Returns whether it added one."""
    added = False
    for m in getattr(settings, "managed", ()):
        if m.typed != "built-in" or m.state != "shadowed":
            continue
        title = sources.SOURCES[m.source].title
        added |= review.add(
            conn, f"managed:{m.source}", "decide",
            f"Switch {title} to the managed {m.title.lower()}",
            f"Settings has a {title} source that points at the {m.title.lower()} of the "
            "stack file by its older name. It works, and patchbay polls the engine once. "
            "Switching deletes that source, with the credential saved for it, and "
            "patchbay reads the engine's address and token from the stack's link volume "
            "instead. Keep the source to leave things as they are. A source that your env file "
            "sets can't be switched here: remove its variables there.",
            applies=f"managed:{m.source}", choice=f"{CHOICE}:{m.source}",
            options=[{"id": SWITCH, "label": "Switch to managed"},
                     {"id": KEEP, "label": "Keep the source"}])
    return added


def choice_source(choice: str | None) -> str | None:
    """The source that a review item's behavior name is about."""
    if choice and choice.startswith(f"{CHOICE}:") and choice[len(CHOICE) + 1:] in BUILT_IN:
        return choice[len(CHOICE) + 1:]
    return None
