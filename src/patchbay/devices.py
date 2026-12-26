"""Devices in the managed monitoring engine (#354, ADR-0007).

patchbay owns the device list: each device on Settings has a name, an
address, and a named SNMP credential (settings_store's `devices` and
`snmp_credentials`). This module sends the writes that the list needs
to the monitoring engine that the stack runs, through its API, with the
token from the link volume:

- an add (`POST /api/v0/devices`), with the IP override set to the device's
  address from the start, and its SNMP credential;
- a removal (`DELETE /api/v0/devices/<id>`), after a confirmation on
  Settings that says what the engine deletes with it;
- a pause of its polling (set_polling), and a rename (rename), which both
  keep what the engine has of the device.

Three callers, and only these (tests/test_read_only.py): the Settings routes
for each write, which take a signed-in session, and the poll's
restore step, which adds again each device that the engine lacks, as on a
new host after a restore. Nothing here writes to an engine that you run
yourself, and nothing changes or removes a device on its own.

patchbay never contacts a network device: the engine checks and polls them.
A secret goes only into the request body of an add, and leaves this module
nowhere else: the engine's answers are shown with it hidden.
"""

from __future__ import annotations

import html
import json
import math
import logging
import re
import sqlite3
import time
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import quote

import httpx

from . import (chosen_roles, db, device_rename, host_keys, limits, name_lookup, pins, settings_store as store,
               snmp_rotation, sources)
from .device_rename import gave_nothing
from .dns_fallback import name_key
from .stack_health import BUSY_KEY, FIRST_POLL_GRACE, LIST_LAG_S
from .vault import KeyProblem, Vault
from .words import counted

API = "/api/v0/devices"
# the engine checks ping and SNMP before it answers an add
TIMEOUT_S = 90
# a device that the engine refused isn't sent again for an hour, except by a
# poll that a person started
RETRY_S = 3600
# app_state: the restore step's last refusal of each device, by name
STATE_KEY = "devices_restore"
# app_state: the devices paused on Settings that the restore step added again
# and couldn't pause yet (#552): it tries again at each poll. A device that
# someone turned back on in the engine itself isn't among them, and stays on
PAUSE_KEY = "devices_pause"
# what the confirmation says the engine deletes with a device
DELETES = ("its graphs, its ports and their history, its event log, and its alert history")


# what each part of an SNMP credential's secret is called
PART_LABELS = {"community": "Community", "auth_password": "Authentication password",
               "privacy_password": "Privacy password"}


class Unavailable(Exception):
    """No managed monitoring engine to write to. The text says why."""


class EngineError(Exception):
    """The engine refused a write or didn't answer. The text names no secret."""

    def __init__(self, text: str, status: int | None = None) -> None:
        super().__init__(text)
        self.status = status


def managed(settings: Any) -> bool:
    """Whether the stack runs the monitoring engine and patchbay polls it
    with the link volume's address and token: only then does patchbay write
    devices there. A LibreNMS that you typed as a source is yours."""
    return bool(settings.librenms_url and settings.librenms_token) and any(
        m.role == "monitor" and m.state == "polled" for m in getattr(settings, "managed", ()))


def payload(device: Mapping[str, Any], credential: Mapping[str, Any],
            secret: Mapping[str, str]) -> dict[str, Any]:
    """The engine's add request for a device: its name, its address as the IP
    override, and the SNMP credential."""
    body: dict[str, Any] = {"hostname": device["name"], "overwrite_ip": device["address"]}
    if credential["version"] == "v2c":
        return {**body, "snmpver": "v2c", "community": secret["community"]}
    body |= {"snmpver": "v3", "authlevel": credential["level"], "authname": credential["user"]}
    if "auth_protocol" in credential:
        body |= {"authalgo": credential["auth_protocol"], "authpass": secret["auth_password"]}
    if "privacy_protocol" in credential:
        body |= {"cryptoalgo": credential["privacy_protocol"],
                 "cryptopass": secret["privacy_password"]}
    return body


def hide(text: str, settings: Any, secret: Mapping[str, str] | None = None) -> str:
    """The engine's text without the secret that went with the request, or
    the token. The engine can quote what it was sent."""
    for v in sorted((v for v in (secret or {}).values() if v), key=len, reverse=True):
        for form in {v, quote(v, safe=""), json.dumps(v)[1:-1], html.escape(v),
                     html.escape(v, quote=False)}:
            text = text.replace(form, "•••")
    return sources.hide(text, settings, "librenms")


def _message(r: httpx.Response) -> str:
    """The engine's own text, which can quote a secret: see hide."""
    try:
        body = r.json()
    except ValueError:
        body = None
    message = body.get("message") if isinstance(body, dict) else None
    return " ".join((message if isinstance(message, str) and message.strip() else r.text).split())


def _said(r: httpx.Response, settings: Any, secret: Mapping[str, str] | None) -> str:
    return hide(_message(r), settings, secret)[:300]


def _client(settings: Any, poll: bool) -> httpx.Client:
    if poll:
        return limits.poll_client(settings, "librenms", timeout=TIMEOUT_S)
    return limits.page_client(settings, "librenms", TIMEOUT_S)


def _base(settings: Any) -> str:
    if not managed(settings):
        raise Unavailable("The stack doesn't run the monitoring engine, or patchbay can't "
                          "read its link file, so patchbay adds no devices to it.")
    return settings.librenms_url.rstrip("/")


FOUND = ("hostname", "sysName", "os", "hardware", "version", "device_id", "sysDescr",
         "sysObjectID")


def likely_cause(credential: Mapping[str, Any]) -> str:
    """Why a device with this SNMP credential may tell the engine nothing."""
    name, level = credential["name"], credential.get("level")
    if credential["version"] == "v2c":
        return (f"The likely cause is the community of the SNMP credential {name}, which may read "
                "too little.")
    if level != "authPriv":
        return (f"The likely cause is the level of the SNMP credential {name}, {level}: a device "
                "that requires a higher one, such as authPriv, answers only with an error.")
    return (f"The likely cause is what the user {credential['user']} of the SNMP credential {name} "
            "may read, which can be too little: on the device, check the user's group and its view.")


def _higher(credential: Mapping[str, Any], others: Iterable[Mapping[str, Any]]) -> list[str]:
    """The SNMPv3 credentials with a higher level than this one's."""
    if credential["version"] == "v2c":
        return []
    levels = store.SNMP_LEVELS[:store.SNMP_LEVELS.index(credential["level"])]
    return [e["name"] for e in others if e.get("level") in levels]


def _no_answer(e: httpx.HTTPError) -> str:
    """Why a request to the engine got no answer, in plain words. The
    exception's name goes to the log."""
    logging.getLogger(__name__).warning("monitoring engine: %s", type(e).__name__)
    if isinstance(e, httpx.TimeoutException):
        return ("The monitoring engine didn't answer in time. It may still have done this, so "
                "check its device list before you try again.")
    return "The monitoring engine didn't answer. Check on Ops that it is running, and try again."


# LibreNMS 26.12's words for a check that failed (lang/en/poller.php)
UNREACHABLE = re.compile(r"Could not connect to (\S+) using (ICMP|SNMP)\.")


DUPLICATE = re.compile(r"Already have device \S+ due to duplicate sysName: (.+)")


class SameName(EngineError):
    """The engine has another device with the new one's system name."""


# LibreNMS's text names only the new device
SAME_NAME = ("The device at {address} calls itself {sysname}, and so does {has}, which the "
             "monitoring engine has already. Each device needs a system name of its own. Change the "
             "system name (the hostname setting) on {address}, and add it again. If both are one "
             "device, you have it already.")


def _has_name(client: httpx.Client, base: str, headers: Mapping[str, str], sysname: str) -> str:
    """The engine's device that has this system name (#695), from its list."""
    try:
        listed = client.get(f"{base}{API}", headers=headers).json()["devices"]
        return next(str(d["hostname"]) for d in listed
                    if name_key(d.get("sysName")) == name_key(sysname))
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, StopIteration):
        return "another device"     # the advice is the same without its name


def unanswered(e: EngineError, device: Mapping[str, Any]) -> str:
    """What the device didn't answer: "ICMP", or "SNMP" after a ping that it
    answered, for which a wrong community is the usual reason (#683). Empty for
    another refusal."""
    found = UNREACHABLE.search(str(e)) if e.status is not None else None
    return found[2] if found and name_key(found[1]) == name_key(device["name"]) else ""


def refusal(e: EngineError, device: Mapping[str, Any], credential: Mapping[str, Any]) -> str:
    """What to say when the engine refused an add from Settings (#673): the
    address and the SNMP credential that were tried, and, for a device that it
    couldn't reach, which check failed and what to look at. Any other answer
    is the engine's own text."""
    if e.status is None or isinstance(e, SameName):     # it says all of it itself
        return str(e)
    address, name = device["address"], credential["name"]
    version = "SNMPv2c" if credential["version"] == "v2c" else "SNMPv3"
    tried = f"patchbay tried {address} with the SNMP credential {name} ({version})."
    found = UNREACHABLE.search(str(e))
    if not found or name_key(found[1]) != name_key(device["name"]):
        return f"{e} {tried}"
    if found[2] == "ICMP":
        return (f"{address} didn't answer a ping, so the monitoring engine didn't try SNMP with "
                f"the SNMP credential {name} ({version}). Check that the address is right, that "
                "the device is on, and that no firewall or access list drops ping from the "
                "patchbay host.")
    what = ("community matches" if credential["version"] == "v2c" else
            "user, level, and passwords match")
    return (f"{address} answered a ping, but not SNMP with the SNMP credential {name} ({version}). "
            f"Check that SNMP is on, that the {what} what the device has, and that the "
            "device's SNMP access list allows the patchbay host.")


def add(settings: Any, device: Mapping[str, Any], credential: Mapping[str, Any],
        secret: Mapping[str, str], *, poll: bool = False) -> dict[str, Any]:
    """Add a device to the managed monitoring engine. Returns what the engine
    found (FOUND), or raises EngineError with its answer, the secret hidden."""
    base = _base(settings)
    if why := store.engine_name_problem(device["name"]):
        raise EngineError(why)
    headers = {"X-Auth-Token": settings.librenms_token}
    try:
        with _client(settings, poll) as client:
            r = client.post(f"{base}{API}", json=payload(device, credential, secret),
                            headers=headers)
            twin = DUPLICATE.search(_message(r)) if r.status_code != 200 else None
            if twin:
                has = _has_name(client, base, headers, twin[1])
                raise SameName(SAME_NAME.format(
                    address=device["address"], sysname=hide(twin[1], settings, secret)[:200],
                    has=hide(has, settings, secret)[:200]), r.status_code)
    except httpx.HTTPError as e:
        raise EngineError(_no_answer(e)) from None
    except sources.BadCA as e:
        raise EngineError(str(e)) from None
    try:
        body = r.json()
    except ValueError:
        body = None
    listed = body.get("devices") if isinstance(body, dict) else None
    if r.status_code == 200 and isinstance(body, dict) and body.get("status") == "ok":
        first = listed[0] if isinstance(listed, list) and listed and isinstance(
            listed[0], dict) else {}
        return {k: hide(str(first[k]), settings, secret)[:200] for k in FOUND
                if first.get(k) not in (None, "")}
    raise EngineError(f"The monitoring engine refused it (HTTP {r.status_code}): "
                      f"{_said(r, settings, secret)}", r.status_code)


def _listed(client: httpx.Client, base: str, headers: Mapping[str, str]) -> list[dict]:
    """The engine's device list, now. Raises EngineError."""
    r = client.get(f"{base}{API}", headers=headers)
    try:
        listed = r.json().get("devices") if r.status_code == 200 else None
    except (ValueError, AttributeError):
        listed = None
    if not isinstance(listed, list):
        raise EngineError(f"The monitoring engine didn't list its devices (HTTP "
                          f"{r.status_code}).", r.status_code)
    return [d for d in listed if isinstance(d, dict)]


def _named(listed: Iterable[Mapping[str, Any]], name: str) -> Mapping[str, Any] | None:
    """The row of the one device whose hostname is `name`, or None."""
    rows = [d for d in listed if name_key(d.get("hostname")) == name_key(name)]
    if not rows:
        return None
    found = rows[0].get("device_id")
    if len(rows) > 1 or isinstance(found, bool) or not isinstance(found, int):
        raise EngineError("The monitoring engine lists that name more than once, or "
                          "without an id.")
    return rows[0]


def _engine_id(client: httpx.Client, base: str, headers: Mapping[str, str],
               name: str) -> int | None:
    """The engine's id of the one device whose hostname is `name`, from its
    list. None when it has none. The engine's own lookup of a name also
    matches an address or an id, so a write names the device by this id."""
    row = _named(_listed(client, base, headers), name)
    return row["device_id"] if row is not None else None


def remove(settings: Any, name: str) -> bool:
    """Remove a device from the managed monitoring engine. Returns False
    when the engine has no device by that name. Raises EngineError. Removes
    the one device whose hostname is the name, by its id (_engine_id)."""
    base = _base(settings)
    headers = {"X-Auth-Token": settings.librenms_token}
    try:
        with _client(settings, False) as client:
            found = _engine_id(client, base, headers, name)
            if found is None:
                return False
            r = client.delete(f"{base}{API}/{found}", headers=headers)
    except httpx.HTTPError as e:
        raise EngineError(_no_answer(e)) from None
    except sources.BadCA as e:
        raise EngineError(str(e)) from None
    if r.status_code == 404:
        return False
    try:
        ok = r.status_code == 200 and r.json().get("status") == "ok"
    except (ValueError, AttributeError):
        ok = False
    if not ok:
        raise EngineError(f"The monitoring engine refused it (HTTP {r.status_code}): "
                          f"{_said(r, settings, None)}", r.status_code)
    return True


# the one device field that patchbay sets in the engine (#552): its own
# disable flag, which stops polling and alerting and keeps the device, its
# graphs, and its history
PAUSE_FIELD = "disabled"


def set_polling(settings: Any, name: str, paused: bool, *, poll: bool = False) -> bool:
    """Pause or resume the engine's polling of a device, with the engine's
    own disable flag (`PATCH /api/v0/devices/<id>`, PAUSE_FIELD only).
    Returns False when the engine has no device by that name. Raises
    EngineError."""
    base = _base(settings)
    headers = {"X-Auth-Token": settings.librenms_token}
    try:
        with _client(settings, poll) as client:
            found = _engine_id(client, base, headers, name)
            if found is None:
                return False
            r = client.patch(f"{base}{API}/{found}",
                             json={"field": PAUSE_FIELD, "data": 1 if paused else 0},
                             headers=headers)
    except httpx.HTTPError as e:
        raise EngineError(_no_answer(e)) from None
    except sources.BadCA as e:
        raise EngineError(str(e)) from None
    if r.status_code == 404:
        return False
    try:
        ok = r.status_code == 200 and r.json().get("status") == "ok"
    except (ValueError, AttributeError):
        ok = False
    if not ok:
        raise EngineError(f"The monitoring engine refused it (HTTP {r.status_code}): "
                          f"{_said(r, settings, None)}", r.status_code)
    return True


class RenameOpen(EngineError):
    """The engine renamed the device, or may have, and patchbay didn't save it:
    the next poll does, or finds that the engine didn't (settle)."""


# how long a rename waits for a running poll, and how often it looks
POLL_WAIT_S = 30.0
POLL_LOOK_S = 1.0


def rename(conn: sqlite3.Connection, settings: Any, env: Mapping[str, str], who: str,
           old: str, new: str) -> str:
    """Rename a device in the managed monitoring engine, which keeps its id, its
    graphs, and its event log (`PATCH /api/v0/devices/<id>/rename/<name>`),
    and then everywhere in patchbay (device_rename.save, #747). Returns the new
    name as patchbay writes it. Raises DevicesRefused or EngineError, and then
    nothing changed, or the text says what the next poll finds out.

    It holds the poll lease: no poll reads or stores the device's name
    meanwhile. Run it with no transaction open."""
    _base(settings)
    new = store.check_entry("devices", {"name": new, "address": "192.0.2.1"})["name"]
    owner, until = db.lease_owner("rename"), time.monotonic() + POLL_WAIT_S
    while db.claim_poll_lease(conn, owner) != db.LEASE_CLAIMED:
        if time.monotonic() >= until:
            raise store.DevicesRefused("patchbay is polling now. Try again when the poll ends.")
        time.sleep(POLL_LOOK_S)
    try:
        with db.lease_heartbeat(settings.db_path, owner):
            _rename(conn, settings, env, who, old, new)
    finally:
        db.release_poll_lease(conn, owner)
    return new


def _rename(conn: sqlite3.Connection, settings: Any, env: Mapping[str, str], who: str,
            old: str, new: str) -> None:
    base, headers = _base(settings), {"X-Auth-Token": settings.librenms_token}
    try:
        with _client(settings, False) as client:
            listed = None
            snmp_rotation.finish(conn)      # a change that ended doesn't block this
            if device_rename.pending(conn):     # an earlier one that got no answer
                listed = _listed(client, base, headers)
                settle(conn, env, listed)
                if waiting := device_rename.pending(conn):
                    raise store.DevicesRefused(device_rename.waits(conn, [waiting["old"]]) or "")
            doc = store.read(conn).doc
            if why := device_rename.problem(conn, doc, old, new):
                raise store.DevicesRefused(why)
            if old == new:
                return
            device = next(d for d in doc["devices"] if d["name"] == old)
            if why := (store.engine_name_problem(new)
                       or host_keys.rename_waits(conn, settings, old, device["address"])):
                raise store.DevicesRefused(why)
            row = None
            if "snmp" in device:
                listed = _listed(client, base, headers) if listed is None else listed
                row = _rename_there(client, conn, base, headers, settings, who, old, new, listed,
                                    device)
    except httpx.HTTPError as e:
        raise EngineError(_no_answer(e)) from None
    except sources.BadCA as e:
        raise EngineError(str(e)) from None
    try:
        device_rename.save(conn, env, who, old, new, row)
    except (store.DevicesRefused, sqlite3.OperationalError) as e:
        if row is None or device_rename.pending(conn) is None:
            raise
        why = str(e) if isinstance(e, store.DevicesRefused) else "Its database was busy."
        raise RenameOpen(f"The monitoring engine renamed {old} to {new}, but patchbay couldn't save "
                         f"that yet. {why} The next poll tries again.") from None


ADDRESS_FIELD = "overwrite_ip"


def _hold_address(client: httpx.Client, base: str, headers: Mapping[str, str], settings: Any,
                  row: Mapping[str, Any], device: Mapping[str, Any]) -> None:
    """Before a rename, give a device without an IP override the one that
    patchbay's add gives: its address on Settings. The engine polls a device
    without one at its hostname, so a new name would send its SNMP credential
    to wherever DNS has that name, and put what answers there in its graphs.

    A device with an override keeps it, whoever set it: a rename doesn't
    change where that one is polled. One that the engine polls elsewhere is
    refused, because the override would move it. As with an add, the override
    isn't recorded as patchbay's pin to a DNS address, so the pin step leaves it
    when the new name has another address in DNS, in each mode.
    A Don't pin mark stays. The override may stay after a rename that fails: it
    is the address that the device had already."""
    name, address = device["name"], device["address"]
    now = store.ipaddress_text(row.get("hostname")) or store.ipaddress_text(row.get("ip"))
    if now not in (None, "0.0.0.0", "::", address):
        raise store.DevicesRefused(
            f"The monitoring engine polls {name} at {now}, and Settings has {address}. Set the "
            "device's IP override first, with Sync on Ops > LibreNMS pins, or delete the device "
            "and add it again at its right address.")
    try:
        r = client.patch(f"{base}{API}/{row['device_id']}",
                         json={"field": ADDRESS_FIELD, "data": address}, headers=headers)
        there = next((d for d in _listed(client, base, headers)
                      if d.get("device_id") == row["device_id"]), {})
    except httpx.HTTPError as e:
        raise EngineError(_no_answer(e)) from None
    if there.get(ADDRESS_FIELD) != address or there.get("hostname") != row["hostname"]:
        raise EngineError(
            f"The monitoring engine didn't take {address} as the IP override of {name}, which "
            "keeps it polled there under a new name, so patchbay didn't rename it (HTTP "
            f"{r.status_code}): {_said(r, settings, None)}", r.status_code)


def _rename_there(client: httpx.Client, conn: sqlite3.Connection, base: str,
                  headers: Mapping[str, str], settings: Any, who: str, old: str, new: str,
                  listed: list[dict], device: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The engine's half. Returns its row of the device, or None when it has
    none: the restore step then adds the device under the new name."""
    row, taken = _named(listed, old), _named(listed, new)
    if taken is not None and (row is None or taken["device_id"] != row["device_id"]):
        # someone renamed it in the engine already, or it is another device
        if row is None and taken.get("overwrite_ip") == device["address"]:
            pins.disown(conn, taken["device_id"])       # as device_rename.begin does
            conn.commit()
            return taken
        raise EngineError(f"The monitoring engine has another device called {new}.")
    if row is None:
        return None
    if why := device_rename.split(conn, old, new, row):
        raise store.DevicesRefused(why)
    if _busy(_refusals(conn, BUSY_KEY).get(old), db.now() + 1, db.now()):
        raise store.DevicesRefused(f"Settings is changing {old} now, in another tab for example. "
                                   "Try again in a moment.")
    found = row["device_id"]
    if not str(row.get("overwrite_ip") or "").strip():
        _hold_address(client, base, headers, settings, row, device)
    device_rename.begin(conn, who, found, old, new)
    why, status, sent = "", None, True
    try:
        r = client.patch(f"{base}{API}/{found}/rename/{quote(new, safe='')}", headers=headers)
        status = r.status_code
        why = f"The monitoring engine refused it (HTTP {status}): {_said(r, settings, None)}"
    except httpx.HTTPError as e:
        why, sent = _no_answer(e), not isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout))
    # its list says what it did, whatever it answered, or didn't
    try:
        now = next((d for d in _listed(client, base, headers) if d.get("device_id") == found), {})
    except (httpx.HTTPError, EngineError):
        now = {}
    if now.get("hostname") == new:
        return now
    if not sent or status is not None and now.get("hostname") == row["hostname"]:
        device_rename.drop(conn)
        raise EngineError(why, status)
    raise RenameOpen(f"The monitoring engine didn't say whether it renamed {old} to {new}. "
                     "patchbay finds out at the next poll, and then shows the name that the engine "
                     "has.", status)


def settle(conn: sqlite3.Connection, env: Mapping[str, str], listed: Iterable[Mapping[str, Any]]
           ) -> list[str]:
    """End a rename that the engine got and patchbay didn't save, from the
    engine's list: save it if the device has the new name, by its id, or drop
    it if the engine had its time and didn't do it. Returns the poll's lines."""
    p = device_rename.pending(conn)
    if p is None:
        return []
    row = next((d for d in listed if d.get("device_id") == p["id"]), {})
    if row.get("hostname") == p["new"]:
        try:
            device_rename.save(conn, env, p["who"], p["old"], p["new"], row, settled=True)
        except store.DevicesRefused as e:
            listed_here = any(d["name"] == p["old"] for d in store.read(conn).doc.get("devices", ()))
            if listed_here and 0 <= db.now() - p["at"] < RETRY_S:
                return [f"[warn] devices: the monitoring engine renamed {p['old']} to {p['new']}, "
                        f"and patchbay can't: {e}"]
            # it was deleted here since. Or its name went to another device, which
            # device_rename.claimed prevents: then this doesn't block Settings for good
            device_rename.drop(conn)
            return [f"[warn] devices: the monitoring engine renamed {p['old']} to {p['new']}, and "
                    f"patchbay gave up on saving that after an hour, so it still has {p['old']}: {e}"
                    ] if listed_here else []
        return [f"[ok]   devices: {p['old']} is now {p['new']}, as the monitoring engine has it"]
    if 0 <= db.now() - p["at"] < 2 * TIMEOUT_S + 60:
        return []
    device_rename.drop(conn)
    return [f"[warn] devices: the monitoring engine didn't rename {p['old']} to {p['new']}"]


def paused_there(engine_row: Mapping[str, Any] | None) -> bool:
    """Whether the engine's stored row says its polling is off."""
    return engine_row is not None and str(engine_row.get("disabled")) in ("1", "True", "true")


# --- what the engine has ----------------------------------------------------------

def engine_devices(conn: sqlite3.Connection) -> dict[str, dict] | None:
    """The engine's devices by name, as the last LibreNMS poll stored them.
    None when no poll has stored a list."""
    row = conn.execute(
        "SELECT payload, fetched_at FROM raw_payloads WHERE source = 'librenms' "
        "AND endpoint = 'devices' ORDER BY fetched_at DESC, rowid DESC LIMIT 1").fetchone()
    if row is None:
        return None
    try:
        listed = json.loads(row[0])
    except ValueError:
        return None
    return {name_key(d.get("hostname")): d for d in listed if isinstance(d, dict)} \
        if isinstance(listed, list) else None


def _refusals(conn: sqlite3.Connection, key: str = STATE_KEY) -> dict[str, dict]:
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    try:
        state = json.loads(row[0]) if row else {}
    except ValueError:
        state = {}
    return {k: v for k, v in state.items() if isinstance(v, dict)} \
        if isinstance(state, dict) else {}


def mark(conn: sqlite3.Connection, name: str, done: bool = False,
         found: Mapping[str, str] | None = None) -> None:
    """Settings or the restore step is adding, or Settings is removing, the
    device `name` in the engine
    (`done`: and has saved patchbay's list since). The restore step leaves
    the device alone meanwhile, and in a poll that started before the save:
    that poll's device list may be from before it. `found`: Settings added
    it, and the engine found this (SYSTEM); `systems` and `page` show it until
    a poll has read the engine's list."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        now = db.now()
        busy = {k: v for k, v in _refusals(conn, BUSY_KEY).items()
                if isinstance(v.get("at"), (int, float)) and now - v["at"] < RETRY_S}
        busy[name] = {"at": now, **busy.get(name, {}), "done": now} if done else {"at": now}
        if done and found is not None:
            busy[name]["found"] = {**{k: found[k] for k in SYSTEM if found.get(k)},
                                   **({NOTHING: "yes"} if gave_nothing(found) else {})}
        db.set_state(conn, BUSY_KEY, json.dumps(busy))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


# what a device runs, of what the engine says about it
SYSTEM = ("os", "hardware")
NOTHING = "nothing"     # beside them in mark's `found`: gave_nothing


def _after(entry: Mapping[str, Any], then: float) -> bool:
    """Whether what the restore step recorded is from `then` or later."""
    at = entry.get("at")
    return isinstance(at, (int, float)) and at >= then


def just_added(conn: sqlite3.Connection) -> dict[str, dict[str, str]]:
    """The devices that Settings added since the last poll read the engine's
    list, with what the engine found (SYSTEM), by name (#683)."""
    newest = conn.execute("SELECT MAX(fetched_at) FROM raw_payloads "
                          "WHERE source = 'librenms' AND endpoint = 'devices'").fetchone()[0]
    now, out, refused = db.now(), {}, _refusals(conn)       # the restore step tried it since
    for name, entry in _refusals(conn, BUSY_KEY).items():
        done, found = entry.get("done"), entry.get("found")
        if (isinstance(found, dict) and isinstance(done, (int, float)) and now - done < RETRY_S
                and (newest is None or newest < done + LIST_LAG_S)
                and not _after(refused.get(name, {}), done)):
            out[name_key(name)] = {k: str(found[k]) for k in (*SYSTEM, NOTHING) if found.get(k)}
    return out


def last_added(conn: sqlite3.Connection) -> float | None:
    """When Settings last added a device to the engine, within RETRY_S."""
    return max((e["done"] for e in _refusals(conn, BUSY_KEY).values()
                if isinstance(e.get("found"), dict) and isinstance(e.get("done"), (int, float))),
               default=None)


def systems(conn: sqlite3.Connection) -> dict[str, dict[str, str]]:
    """What each device runs (SYSTEM), by name, as the engine detected it: from
    the last poll, or from the add when no poll has listed the device since."""
    listed = {name: {k: str(d[k]) for k in SYSTEM if d.get(k)}
              for name, d in (engine_devices(conn) or {}).items()}
    return {**listed, **just_added(conn)}


def _busy(entry: Mapping[str, Any] | None, since: float, now: float) -> bool:
    if not entry:
        return False
    done = entry.get("done")
    if isinstance(done, (int, float)) and done >= entry.get("at", 0):
        return done >= since
    at = entry.get("at")
    return isinstance(at, (int, float)) and now - at < 2 * TIMEOUT_S + 60


def _retry_in(entry: Mapping[str, Any] | None, now: float) -> int | None:
    """In how many minutes the poller sends a refused device again; None when
    its next poll does, as for a record without a time that it can use."""
    at = (entry or {}).get("at")
    if not isinstance(at, (int, float)) or not 0 <= now - at < RETRY_S:
        return None
    return math.ceil((at + RETRY_S - now) / 60)


def restore_step(conn: sqlite3.Connection, settings: Any, env: Mapping[str, str],
                 since: float, asked: bool = False) -> list[str]:
    """Add again each device on Settings that the managed engine lacks, from
    the device list that this poll stored at or after `since`. The poll runs
    it with no transaction open, after LibreNMS's collection landed: it waits
    on the engine. A device that the engine refused waits RETRY_S, unless a
    person started the poll (`asked`). Commits
    what it records, and returns the poll's lines."""
    if not managed(settings):
        return []
    newest = conn.execute("SELECT MAX(fetched_at) FROM raw_payloads "
                          "WHERE source = 'librenms' AND endpoint = 'devices'").fetchone()[0]
    have = engine_devices(conn)
    if newest is None or newest < since or have is None:
        return []
    # before it looks for what the engine lacks: a half-done rename isn't that (#747)
    settled = settle(conn, env, have.values())
    halfway = device_rename.pending(conn) or {}
    stored = store.read(conn)
    credentials = {e["name"]: e for e in stored.doc.get("snmp_credentials", ())}
    missing = [d for d in stored.doc.get("devices", ())
               if "snmp" in d and name_key(d["name"]) not in have]
    refused, now, vault = _refusals(conn), db.now(), Vault(env)
    busy = _refusals(conn, BUSY_KEY)        # read after the list: see mark()
    # while the engine changes a credential's secret (#415), its devices wait:
    # an add now would take the secret that the change replaces
    held = snmp_rotation.busy(conn)
    moving = snmp_rotation.device_of(snmp_rotation.pending(conn))   # to another one (#748)
    missing = [d for d in missing if not _busy(busy.get(d["name"]), since, now)
               and d["snmp"] != held and d["name"] not in (
                   moving, halfway.get("old"), halfway.get("new"))]
    added, waiting, lines = [], [], settled
    paused = {d["name"] for d in stored.doc.get("devices", ()) if d.get("polling") == "paused"}
    unpaused = {k: v for k, v in _refusals(conn, PAUSE_KEY).items() if k in paused}

    def pause(name: str) -> None:
        try:
            if set_polling(settings, name, True, poll=True):
                unpaused.pop(name, None)
                lines.append(f"[ok]   devices: paused the monitoring engine's polling of {name} "
                             "again, as Settings has it")
                return
            why = "the monitoring engine doesn't have it"
        except EngineError as e:
            why = str(e)
        unpaused[name] = {"at": now, "why": why}
        lines.append(f"[warn] devices: couldn't pause the monitoring engine's polling of "
                     f"{name}, which Settings has paused: {why}")

    for name in sorted(unpaused):
        there = have.get(name_key(name))
        if there is None or _busy(busy.get(name), since, now):
            continue        # missing: the add below pauses it
        if paused_there(there):
            unpaused.pop(name)
        else:
            pause(name)
    for d in missing:
        left = None if asked else _retry_in(refused.get(d["name"]), now)
        if left is not None:
            waiting.append(left)
            continue
        try:
            secret = store.snmp_secret(vault, stored, d["snmp"])
            if secret is None and store.snmp_parts(credentials[d["snmp"]]):
                raise EngineError(f"the SNMP credential {d['snmp']} has no saved secret")
            found = add(settings, d, credentials[d["snmp"]], secret or {}, poll=True)
        except (EngineError, KeyProblem, KeyError) as e:
            why = str(e) if not isinstance(e, KeyError) else "its SNMP credential is gone"
            refused[d["name"]] = {"at": now, "why": why}
            lines.append(f"[warn] devices: couldn't add {d['name']} to the monitoring engine "
                         f"again: {why} (next try in about {RETRY_S // 60} minutes, or when "
                         "you poll from Ops)")
            if isinstance(e, EngineError) and e.status is None and "didn't answer" in why:
                break       # the rest would wait out the same timeout
            continue
        refused.pop(d["name"], None)
        added.append(d["name"])
        # this poll's list is from before the add: say "added" until the
        # next one lists it, never "not there yet" (#694)
        mark(conn, d["name"], True, found)
        if d["name"] in paused:     # a device paused on Settings comes back paused
            pause(d["name"])
    left = {name_key(d["name"]) for d in missing}
    refused = {k: v for k, v in refused.items() if name_key(k) in left and k not in added}
    db.set_state(conn, STATE_KEY, json.dumps(refused))
    db.set_state(conn, PAUSE_KEY, json.dumps(unpaused))
    conn.commit()
    if added:
        lines.insert(0, f"[ok]   devices: added {len(added)} that the monitoring engine "
                        f"lacked: {', '.join(added)}")
    if waiting:
        lines.append(f"[ok]   devices: not sent again yet: {len(waiting)} that the monitoring "
                     f"engine refused. Next try in about {counted(min(waiting), 'minute')}, or "
                     "when you poll from Ops (see Settings)")
    return lines


# --- Settings ----------------------------------------------------------------------

def _unreadable(vault: Vault, stored: store.Stored, name: str) -> bool:
    try:
        store.snmp_secret(vault, stored, name)
    except KeyProblem:
        return True
    return False


def known_as(name: str, row: Mapping[str, Any], resolve: Callable[[str], str]) -> str:
    """The record that a device of patchbay's list is: the one with the system name
    that the engine read, which a poll stores it under, else the one with the
    list's name."""
    return resolve(str(row.get("sysName") or name))


def unread(conn: sqlite3.Connection, stored: store.Stored, settings: Any,
           overdue: bool = False) -> dict[str, list[str]]:
    """The devices on Settings that patchbay has yet to read, by name, so that
    the Overview and the map can say why they aren't there (#727): "waiting" for
    a poll, "adding" when a poll has yet to add it to the engine, "failing" when the engine's polls fail or have stopped (`overdue`),
    and "problem" when Settings > Devices says why. A paused device, one for
    config backups only, and an install without a managed engine have none."""
    out: dict[str, list[str]] = {"waiting": [], "adding": [], "failing": [], "problem": []}
    if not managed(settings):
        return out
    have, new = engine_devices(conn) or {}, just_added(conn)
    refused, adds = _refusals(conn), _refusals(conn, BUSY_KEY)
    resolve = chosen_roles.resolver(conn)
    source = next(m.source for m in settings.managed if m.role == "monitor")
    failing = overdue or db.poll_times(conn).get(source, {}).get("ok") is False
    now, grace = db.now(), max(FIRST_POLL_GRACE, 2 * settings.poll_interval)
    for d in stored.doc.get("devices", ()):
        if "snmp" not in d or d.get("polling") == "paused":
            continue
        name = d["name"]
        mine = new.get(name_key(name))
        # an older list can have the device as it was before you added it again
        there = None if mine is not None else have.get(name_key(name))
        # another source can know it by its address before the engine names it
        record = conn.execute(
            "SELECT role FROM devices WHERE source != 'inference' AND (name = ? OR mgmt_ip = ?) "
            "ORDER BY role IS NULL",
            (known_as(name, there or {}, resolve), d.get("address"))).fetchone()
        if record is not None and record[0]:
            continue        # it's on the page
        up = there is not None and there.get("status") in (1, True, "1")
        never = (there is not None and not up and "last_polled" in there
                 and not there["last_polled"])
        # down, after a poll of the engine's, and no record of it from any read
        unseen = record is None and there is not None and not up and not never
        if (mine or {}).get(NOTHING) or unseen or there is not None and gave_nothing(there):
            out["problem"].append(name)
            continue
        if not never and (record is not None or there is not None):
            # read, whether it's up now or not: of a kind that the map doesn't
            # draw, or stored under another name
            continue
        entry = adds.get(name, {})
        done = entry.get("done") if isinstance(entry.get("found"), dict) else None
        if there is None and mine is None and name in refused:
            out["problem"].append(name)
        elif failing:
            out["failing"].append(name)
        elif now - done >= grace if isinstance(done, (int, float)) else never:
            out["problem"].append(name)
        else:
            # one that the engine lacks takes a poll to add and another to read
            out["adding" if there is None and mine is None else "waiting"].append(name)
    return out


def page(conn: sqlite3.Connection, stored: store.Stored, doc: Mapping[str, Any],
         settings: Any, signed_in: bool, env: Mapping[str, str]) -> dict[str, Any]:
    """The Devices section of Settings: no secret, only whether one is saved."""
    have = engine_devices(conn) or {}
    # a restored database's list is the old install's: not checked yet (#694)
    unchecked = db.before_restore(conn, conn.execute(
        "SELECT MAX(fetched_at) FROM raw_payloads "
        "WHERE source = 'librenms' AND endpoint = 'devices'").fetchone()[0])
    if unchecked:
        have = {}
    refused, new = _refusals(conn), just_added(conn)
    used: dict[str, int] = {}
    for d in doc.get("devices", ()):
        if "snmp" in d:
            used[d["snmp"]] = used.get(d["snmp"], 0) + 1
    credentials = [{"name": e["name"], "text": store.describe("snmp_credentials", e),
                    "note": e.get("note", ""), "saved": e["name"] in stored.snmp_secrets,
                    "unreadable": _unreadable(Vault(env), stored, e["name"]),
                    "needs": bool(store.snmp_parts(e)),
                    "parts": [(p, PART_LABELS[p]) for p in store.snmp_parts(e)], "used": used.get(e["name"], 0)}
                   for e in doc.get("snmp_credentials", ())]
    # what to do about a device that gave nothing (#695), by its credential: the likely cause,
    # those with a higher level, and whether the level is the cause and there is none yet
    usable = [c["name"] for c in credentials if c["saved"] or not c["needs"]]
    for c, e in zip(credentials, doc.get("snmp_credentials", ())):
        c["cause"], c["v3"] = likely_cause(e), e["version"] == "v3"
        c["higher"] = _higher(e, (o for o in doc["snmp_credentials"] if o["name"] in usable))
        c["add_first"] = c["v3"] and e["level"] != "authPriv" and not c["higher"]
    by_name = {c["name"]: c for c in credentials}
    rows, resolve = [], chosen_roles.resolver(conn)
    since, now = store.paused_since(conn), db.now()
    done = {name_key(k): e["done"] for k, e in _refusals(conn, BUSY_KEY).items()
            if isinstance(e.get("done"), (int, float))}
    for d in doc.get("devices", ()):
        # an older list can have the device as it was before you deleted it and added it again
        mine = new.get(name_key(d["name"]))
        there, late = None if mine is not None else have.get(name_key(d["name"])), False
        nothing = bool(mine.get(NOTHING)) if mine is not None else bool(
            there and gave_nothing(there))
        paused = d.get("polling") == "paused"
        # a pause that someone undid in the engine itself, or one made there:
        # shown, never put back (#552)
        mismatch = None
        if there is not None and paused != paused_there(there):
            mismatch = ("Paused here, but the monitoring engine polls it: someone turned its "
                        "polling back on there." if paused else
                        "The monitoring engine's polling of it is off: someone paused it there.")
        if there is not None and paused_there(there):
            engine = "paused" + "".join(
                f" · {there[k]}" for k in ("os", "hardware") if there.get(k))
        elif there is not None:
            up = there.get("status") in (1, True, "1")
            # one that the engine hasn't polled yet has no state to show. Settings added it
            # a moment ago, or the engine should have polled it by now
            first = not up and "last_polled" in there and not there["last_polled"]
            late = first and not paused and not (
                0 <= now - (done.get(name_key(d["name"])) or 0) < FIRST_POLL_GRACE)
            engine = ("not polled yet: see Ops" if late else "added" if first else
                      "up" if up else "down") + "".join(
                f" · {there[k]}" for k in ("os", "hardware") if there.get(k))
        elif "snmp" not in d:
            # a device for config backups only, as patchbay settings import can add
            engine = "not monitored: it has no SNMP credential"
        elif mine is not None:
            engine = " · ".join(("added", *(mine[k] for k in SYSTEM if k in mine)))
        elif d["name"] in refused:
            left = _retry_in(refused[d["name"]], now)
            when = "at the next poll" if left is None else f"in about {counted(left, 'minute')}"
            engine = (f"not there: {refused[d['name']].get('why', '')} · next try {when}, "
                      "or when you poll from Ops")
        elif unchecked:
            late = True         # shown with a chip, and not counted as missing
            engine = "not checked yet: patchbay asks the monitoring engine at the next poll"
        else:
            engine = "not there yet: patchbay adds it at the next poll"
        # read by a poll, and nothing says what kind of device it is
        record = None
        if there is not None and not nothing and there.get("last_polled"):
            record = conn.execute("SELECT role FROM devices WHERE name = ?",
                                  (known_as(d["name"], there, resolve),)).fetchone()
        rows.append({**d, "no_role": record is not None and not record[0], "engine": engine, "late": late, "missing": there is None and "snmp" in d
                     and name_key(d["name"]) not in new and not unchecked,
                     "paused": paused, "mismatch": mismatch, "public": name_lookup.public(d["address"]),
                     # it told the engine nothing (#695): its credential's row
                     "nothing": by_name.get(d.get("snmp"), {}) | {"yes": True} if nothing else None,
                     "since": since.get(("devices", d["name"])) if paused else None})
    editable = managed(settings) and signed_in
    # a LibreNMS source that you typed takes the stack's engine's place (#539)
    replaced = any(m.role == "monitor" and m.state == "shadowed"
                   for m in getattr(settings, "managed", ()))
    # the engine of a new install, which hasn't told patchbay how to reach it yet (#683)
    starting = any(m.role == "monitor" and m.starting for m in getattr(settings, "managed", ()))
    return {"managed": managed(settings), "replaced": replaced, "starting": starting, "signed_in": signed_in,
            "editable": editable,
            "credentials": credentials, "devices": rows,
            "usable": usable,
            "versions": store.SNMP_VERSIONS, "levels": store.SNMP_LEVELS,
            "auth": store.SNMP_AUTH, "privacy": store.SNMP_PRIVACY, "deletes": DELETES}

