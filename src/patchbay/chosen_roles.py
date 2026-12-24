"""The role that someone chose for a device (#697), over the one that patchbay
works out from its sources.

The choices are a setting, `device_roles`, so backups, restores, and the settings
file carry them, and no poll writes them. `apply` lays them over `devices.role`,
which every page, alert, and MCP tool reads, and keeps the role that was there in
`app_state` (`db.uncover_roles`). A collector's write and the merge of duplicate
records work on that one, so a choice changes nothing about who owns a record,
and an entry's removal brings the automatic role back at once.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Callable

from . import db


def _choices(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """(device, role) of each entry, read now: a poll can be older than the last save."""
    return [(e["device"], e["role"]) for e in (json.loads(r[0]) for r in conn.execute(
        "SELECT entry FROM settings WHERE setting = 'device_roles' ORDER BY position"))]


def resolver(conn: sqlite3.Connection) -> Callable[[str], str]:
    """The device that an entry names."""
    from .normalize import declared_name_resolver

    return declared_name_resolver(conn, stored_first=True)


def same_box(conn: sqlite3.Connection) -> Callable[[str], str | None]:
    """A function that gives the other record of a device that already has a role:
    one box under two names, such as a firewall that its own source calls by its
    address. With a role on both, it's on the map, and alerts, twice. Two devices
    that one source lists at one address are two boxes behind a port forward."""
    from .normalize import NETWORK_ROLES

    shown = db.stated_at(conn, guessed=True)
    rows = {r[0]: r for r in conn.execute("SELECT name, role, mgmt_ip, source FROM devices")}

    def other(name: str) -> str | None:
        if name not in rows:
            return None
        _, _, address, source = rows[name]
        return min((n for n in db.shown_elsewhere(shown, address, {name})
                    if rows[n][1] in NETWORK_ROLES and rows[n][3] != source), default=None)
    return other


def doubled(conn: sqlite3.Connection) -> Callable[[str], str | None]:
    """A function that gives the other record of the device that an entry names,
    if the entry is why the device is there twice."""
    from .normalize import NETWORK_ROLES

    resolve, other, chosen = resolver(conn), same_box(conn), db.chosen_devices(conn)

    def find(device: str) -> str | None:
        name = resolve(device)
        own = chosen.get(name)
        return None if own is None or own[0] in NETWORK_ROLES else other(name)
    return find


def apply(conn: sqlite3.Connection) -> None:
    """Give each device its chosen role, by any name that patchbay knows it by.
    Two entries for one device: the last one counts. Call it after the merge and
    rename passes, once the aliases table is final. Never commits."""
    from . import known_cables
    from .normalize import NETWORK_ROLES

    db.uncover_roles(conn)
    before = db.chosen_devices(conn)
    entries = _choices(conn)
    if not entries and not before:
        db.drop_doubled_roles(conn)
        return
    resolve = resolver(conn)
    was, first = {}, set()
    for name, role in {resolve(device): role for device, role in entries}.items():
        row = conn.execute("SELECT role, role_guess FROM devices WHERE name = ?",
                           (name,)).fetchone()
        # an inferred switch is patchbay's own guess, and lives by its role
        if row is None or row["role"] == "unmanaged-switch":
            continue
        was[name] = [row["role"], row["role_guess"]]
        conn.execute("UPDATE devices SET role = ?, role_guess = NULL WHERE name = ?", (role, name))
        if name not in before and row["role"] not in NETWORK_ROLES:
            first.add(name)
    db.set_state(conn, db.CHOSEN_ROLES, json.dumps({"on": True, "was": was}))
    # after the choices: one counts as stated, so the same box under another
    # name gives up a role that was only worked out
    db.drop_doubled_roles(conn)
    if first:       # a cable that was pulled before must not alert now
        known_cables.forget_unstated(conn, first)
