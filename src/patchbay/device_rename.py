"""Rename a device on Settings > Devices, and keep what it has (#747).

The managed monitoring engine renames the device itself, with its graphs and
its event log (devices.rename). This module does patchbay's side, in one
transaction with the settings (`save`):

- **Settings**: the device and its config backup login get the new name, and
  every cable, role, and other entry that has the device's record name. The
  device's `was` lists its earlier names. No other device can take one: the
  config backup engine keeps each name's history in a file of its own, and
  config_repo reads the files of the earlier names as one history.
- **The login's password** stays sealed for the device: same address, new
  name (settings_store.apply_logins). It goes to no other device with this.
- **The record**: patchbay stores a device under the system name that it
  reports, and under its hostname only when it reports none. Only then does
  the record's name change (`_move_record`). Either way, the new hostname
  becomes another name of the record, as the config backup engine uses it.

The caller holds the poll lease, so no poll sees half of a rename. `begin`
notes the rename before the engine gets it. If patchbay stops in between, or
the engine doesn't answer, the next poll finds the device by its id and ends
the rename (devices.restore_step), and adds neither name until then.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterable, Mapping

from . import chosen_roles, db, host_keys, pins, settings_store as store, silences
from .dns_fallback import name_key

# app_state: the rename that the engine was asked for, until it is saved here
RENAME_KEY = "devices_rename"
# app_state that devices.py keeps by a device's name
BY_NAME = ("devices_restore", "devices_pause", "devices_busy")


# --- what the engine says a device is called ---------------------------------------

def gave_nothing(row: Mapping[str, Any]) -> bool:
    """Whether the engine's row of a device says that it answered over SNMP and
    told it nothing: no system name and no type (#695). LibreNMS takes any
    answer as one, also a refusal such as authorizationError. An add then gives
    the device its hostname as its system name, and `generic` as its system."""
    return _no_facts(row) and name_key(row.get("sysName")) in ("", name_key(row.get("hostname")))


def _no_facts(row: Mapping[str, Any]) -> bool:
    return row.get("os") == "generic" and not any(
        row.get(k) for k in ("hardware", "sysDescr", "sysObjectID"))


def own_names(rows: list, former: Mapping[str, Iterable[str]]) -> list:
    """The engine's device rows, where a device that gave nothing doesn't keep
    its earlier hostname as its system name: the add put it there, and the
    engine's rename leaves it."""
    was = {name_key(new): {name_key(n) for n in olds} for new, olds in former.items() if olds}

    def own(d: Any) -> Any:
        if (isinstance(d, dict) and _no_facts(d)
                and name_key(d.get("sysName")) in was.get(name_key(d.get("hostname")), ())):
            return {**d, "sysName": d["hostname"]}
        return d
    return [own(d) for d in rows] if was else rows


# --- the check ----------------------------------------------------------------------

def _device(doc: Mapping[str, Any], name: str) -> dict | None:
    return next((d for d in doc.get("devices", ()) if d["name"] == name), None)


def taken(doc: Mapping[str, Any], old: str, new: str) -> str | None:
    """Why the device `old` on Settings can't be called `new`: another device
    there has that name, or had it, in any spelling that patchbay takes for the
    same."""
    from .normalize import canonical_name

    device = _device(doc, old)
    if device is None:
        return f"{old} isn't on the list anymore."
    short = canonical_name(new)
    for d in doc.get("devices", ()):
        if d is device:
            continue
        if canonical_name(d["name"]) == short:
            return f"{d['name']} has that name already."
        if any(canonical_name(n) == short for n in d.get("was", ())):
            return (f"{d['name']} had that name before, and its config history has it. Use another "
                    "name.")
        if d["address"] == store.ipaddress_text(new):
            return f"{new} is the address of {d['name']}."
    return None


def problem(conn: sqlite3.Connection, doc: Mapping[str, Any], old: str, new: str) -> str | None:
    """`taken`, or why the map would show the device under another one's record.
    Its own short or full name, and a name that it had before, are fine."""
    from .normalize import canonical_name

    if why := taken(doc, old, new):
        return why
    device, short = _device(doc, old), canonical_name(new)
    if short in {canonical_name(n) for n in (old, *device.get("was", ()))}:
        return None
    resolve = chosen_roles.resolver(conn)
    record = conn.execute("SELECT name, mgmt_ip FROM devices WHERE name = ?",
                          (resolve(new),)).fetchone()
    if record is not None and record["name"] != resolve(old) \
            and record["mgmt_ip"] != device["address"]:
        return f"patchbay shows another device called {record['name']}."
    return None


def split(conn: sqlite3.Connection, old: str, new: str, row: Mapping[str, Any]) -> str | None:
    """Why a rename would put the device on the map twice: it reports no system
    name, so only its hostname ties it to what another source says of it."""
    record, called = _records(conn, old, new, row)
    if record == called:
        return None
    r = conn.execute(
        "SELECT source, (SELECT MAX(others_seen) FROM interfaces i WHERE i.device_id = d.id) "
        "AS others FROM devices d WHERE name = ?", (record,)).fetchone()
    if r is None or r["source"] == "librenms" and (r["others"] or 0) < db.now() - 86400:
        return None
    return (f"Another data source also calls this device {record}, and the device reports no "
            "system name over SNMP, so patchbay would show it twice. Set the device's system "
            "name to the new name first.")


# --- the rename that the engine was asked for ---------------------------------------

def pending(conn: sqlite3.Connection) -> dict | None:
    """{id, old, new, who, at} of the rename that patchbay hasn't saved, or None."""
    try:
        doc = json.loads(db.get_state(conn, RENAME_KEY) or "null")
    except ValueError:
        return None
    if (isinstance(doc, dict) and isinstance(doc.get("id"), int)
            and isinstance(doc.get("at"), (int, float))
            and all(isinstance(doc.get(k), str) for k in ("old", "new", "who"))):
        return doc
    return None


def waits(conn: sqlite3.Connection, names: Iterable[str]) -> str | None:
    """Why nothing else can change for one of `names` now, or None."""
    p = pending(conn)
    if p is None or not {name_key(p["old"]), name_key(p["new"])} & {name_key(n) for n in names}:
        return None
    return (f"patchbay is still finding out whether the monitoring engine renamed {p['old']} to "
            f"{p['new']}. The next poll does that.")


def claimed(conn: sqlite3.Connection, doc: Mapping[str, Any]) -> str | None:
    """Why the settings can't become `doc` while a rename is open: another
    device would have the name that the engine gave, or is giving, to the
    renamed one, and patchbay could never save the rename."""
    p = pending(conn)
    if p is None or _device(doc, p["old"]) is None or not taken(doc, p["old"], p["new"]):
        return None
    return waits(conn, [p["old"]])


def begin(conn: sqlite3.Connection, who: str, device_id: int, old: str, new: str) -> None:
    """Note the rename before the engine gets it, and that the device's IP
    override isn't a pin to its DNS address anymore: `follow` would move it to
    the new name's (pins.disown). A poll takes over one that DNS has for the
    new name too. Raises DevicesRefused while
    the engine works on a change of its SNMP credential, which finds the
    device by its name."""
    from . import snmp_rotation

    conn.execute("BEGIN IMMEDIATE")
    try:
        change = snmp_rotation.pending(conn)
        if change and old in (*change.get("devices", ()), snmp_rotation.device_of(change)):
            raise store.DevicesRefused(snmp_rotation.wait_text(change))
        if why := taken(store.read(conn).doc, old, new):    # since the caller looked
            raise store.DevicesRefused(why)
        pins.disown(conn, device_id)
        db.set_state(conn, RENAME_KEY, json.dumps(
            {"id": device_id, "old": old, "new": new, "who": who, "at": db.now()}))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def drop(conn: sqlite3.Connection) -> None:
    """The engine didn't rename it."""
    conn.execute("DELETE FROM app_state WHERE key = ?", (RENAME_KEY,))
    conn.commit()


# --- patchbay's side ----------------------------------------------------------------

def save(conn: sqlite3.Connection, env: Mapping[str, str], who: str, old: str, new: str,
         row: Mapping[str, Any] | None, settled: bool = False) -> None:
    """Rename the device in the settings and in everything that patchbay stores
    by name, in one transaction. `row` is the engine's row of the device, None
    if it has none. `settled`: a poll found, by its id, that the engine renamed
    it, so a record with the new name is this device's, from a poll in between.
    Raises DevicesRefused, and then nothing changed."""
    def edit(doc: dict[str, Any]) -> dict[str, Any]:
        if why := taken(doc, old, new) if settled else problem(conn, doc, old, new):
            raise store.DevicesRefused(why)
        device = _device(doc, old)
        assert device is not None       # problem() says so
        was = [n for n in dict.fromkeys((*device.get("was", ()), old)) if n != new]
        renamed = {k: v for k, v in device.items() if k != "was"} | {"name": new} | (
            {"was": was} if was else {})
        record, called = _records(conn, old, new, row)
        out = {**doc, "devices": [renamed if d is device else d for d in doc["devices"]]}
        if "device_logins" in doc:
            out["device_logins"] = [{**e, "device": new} if e["device"] == old else e
                                    for e in doc["device_logins"]]
        if record != called:
            _move_record(conn, record, called)
            out = _declared(out, record, called)
        _also_called(conn, new, called)
        _move_state(conn, old, new, device["address"], row)
        return out
    store.change_devices(conn, env, who, edit, renamed=(old, new))


def _records(conn: sqlite3.Connection, old: str, new: str, row: Mapping[str, Any] | None
             ) -> tuple[str, str]:
    """The name of the device's record now, and with the new hostname. A device
    that reports a system name keeps its record, and so does one whose record
    another source writes."""
    from .normalize import canonical_name

    resolve = chosen_roles.resolver(conn)
    sysname = "" if row is None or gave_nothing({**row, "hostname": old}) else row.get("sysName")
    record = resolve(str(sysname or old))
    source = conn.execute("SELECT source FROM devices WHERE name = ?", (record,)).fetchone()
    if sysname or canonical_name(old) != record or (
            row is None and source and source[0] != "librenms"):
        return record, record
    return record, canonical_name(new)


def _move_record(conn: sqlite3.Connection, old: str, new: str) -> None:
    """Give a device's record another name, with everything stored by it. The
    old name stays as another name for it, until another device reports it
    (normalize._retire_stale_aliases)."""
    from . import attention, normalize

    db.uncover_roles(conn)
    ids = {r["name"]: r["id"] for r in conn.execute(
        "SELECT id, name FROM devices WHERE name IN (?, ?)", (old, new))}
    if old in ids and new in ids:       # another source knows it by the new name
        conn.execute("UPDATE OR IGNORE interfaces SET device_id = ? WHERE device_id = ?",
                     (ids[new], ids[old]))
        conn.execute("DELETE FROM interfaces WHERE device_id = ?", (ids[old],))
        conn.execute("DELETE FROM devices WHERE id = ?", (ids[old],))
    elif old in ids:
        conn.execute("UPDATE devices SET name = ? WHERE id = ?", (new, ids[old]))
    conn.execute("DELETE FROM aliases WHERE alias = ?", (new,))
    conn.execute("UPDATE aliases SET canonical = ? WHERE canonical = ?", (new, old))
    # the switches that patchbay guesses behind its ports are named after it
    head = f"unmanaged@{old}:"
    for (name,) in conn.execute("SELECT name FROM positions WHERE substr(name, 1, ?) = ?",
                                (len(head), head)).fetchall():
        conn.execute("UPDATE OR REPLACE positions SET name = ? WHERE name = ?",
                     (f"unmanaged@{new}:{name[len(head):]}", name))
    normalize.retire_name(conn, old, new)
    normalize._rename_refs(conn)
    db.rename_librenms_addresses(conn, old, new)
    conn.execute("UPDATE device_boot SET device = ? WHERE device = ?", (new, old))
    silences.rename(conn, old, new)
    try:
        down = json.loads(db.get_state(conn, attention.DOWN_BEFORE_ROLE) or "[]")
    except ValueError:
        down = []
    if old in down:
        db.set_state(conn, attention.DOWN_BEFORE_ROLE,
                     json.dumps([new if n == old else n for n in down]))
    chosen_roles.apply(conn)


def _also_called(conn: sqlite3.Connection, hostname: str, record: str) -> None:
    """The hostname as another name of the record: the config backup engine
    calls the device by it."""
    from .normalize import canonical_name

    name = canonical_name(hostname)
    if name != record and not conn.execute(
            "SELECT 1 FROM devices WHERE name = ? UNION SELECT 1 FROM aliases WHERE alias = ?",
            (name, name)).fetchone():
        conn.execute("INSERT INTO aliases (alias, canonical, kind) VALUES (?, ?, ?)",
                     (name, record, db.ALIAS_MERGE))


# where Settings names a device: alone, or as device:interface
NAMED = {"cables": ("from", "to"), "unmanaged_switches": ("port",),
         "components": ("component", "part_of"), "vlan_filters": ("port",),
         "capacities": ("port",), "internet": ("port",), "device_roles": ("device",),
         "device_traversal": ("device",), "aliases": ("device",)}


# ... and what an entry is about, where a leftover one for the new name would
# compete with the renamed device's own
ONE_FOR = {"unmanaged_switches": "port", "components": "component", "vlan_filters": "port",
           "capacities": "port", "internet": "port", "device_roles": "device",
           "device_traversal": "device"}


def _declared(doc: dict[str, Any], old: str, new: str) -> dict[str, Any]:
    """The settings with the record's new name, however the old one was typed.
    An entry that already named `new`, left over from a device that is gone,
    gives way to the renamed device's own for the same thing. The device's own
    all stay, also several for one port, such as a breakout cable's."""
    from .normalize import canonical_name

    def renamed(text: str) -> str:
        if canonical_name(text) == old:
            return new
        device, colon, port = text.partition(":")
        return f"{new}:{port}" if colon and canonical_name(device) == old else text

    def thing(text: str) -> str:
        device, colon, port = text.partition(":")
        return f"{canonical_name(device)}:{port}" if colon else canonical_name(text)

    out = dict(doc)
    for setting, fields in NAMED.items():
        if setting not in doc:
            continue
        entries = [({**e, **{f: renamed(e[f]) for f in fields if f in e}}, e) for e in doc[setting]]
        # a port has one cable, and it can be either end
        keys = fields if setting == "cables" else (ONE_FOR[setting],) if setting in ONE_FOR else ()
        own = {thing(e[k]) for e, was in entries for k in keys if k in e and e[k] != was[k]}
        kept, seen, spec = [], set(), store.SETTINGS[setting]
        for e, was in entries:
            if e == was and any(thing(e[k]) in own for k in keys if k in e):
                continue
            # sw1:1 and SW1:1 can't both become zed:1 where a file takes one entry for each: the
            # second keeps the old name, which stays another name of the device
            e = was if spec.unique and spec.key(e) in seen else e
            seen.add(spec.key(e))
            kept.append(e)
        out[setting] = kept
    if "aliases" in out:        # one for the new name says nothing now, or names another device
        out["aliases"] = [e for e in out["aliases"] if canonical_name(e["name"]) != new]
    return out


def _move_state(conn: sqlite3.Connection, old: str, new: str, address: str,
                row: Mapping[str, Any] | None) -> None:
    """What patchbay keeps by the device's hostname, outside the settings."""
    for key in BY_NAME:
        try:
            state = json.loads(db.get_state(conn, key) or "{}")
        except ValueError:
            continue
        if isinstance(state, dict) and old in state:
            state[new] = state.pop(old)
            db.set_state(conn, key, json.dumps(state))
    host_keys.rename(conn, old, new, address)
    # the engine's list, as the last poll stored it: what the pages read until the next one
    stored = conn.execute(
        "SELECT rowid, payload FROM raw_payloads WHERE source = 'librenms' "
        "AND endpoint = 'devices' ORDER BY fetched_at DESC, rowid DESC LIMIT 1").fetchone()
    try:
        listed = json.loads(stored[1]) if stored else None
    except ValueError:
        listed = None
    if row is not None and isinstance(listed, list):
        moved = {"hostname": new} | {k: row[k] for k in ("overwrite_ip",) if k in row}
        conn.execute("UPDATE raw_payloads SET payload = ? WHERE rowid = ?", (json.dumps(own_names(
            [{**d, **moved} if isinstance(d, dict)
             and d.get("device_id") == row.get("device_id") else d for d in listed],
            {new: (old,)})), stored[0]))
    conn.execute("DELETE FROM app_state WHERE key = ?", (RENAME_KEY,))
