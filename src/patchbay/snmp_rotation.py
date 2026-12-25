"""A new secret for an SNMP credential that devices use (#415, ADR-0007), and
another credential for one device (#748).

The monitoring engine's API changes a device's SNMP credential without a check
that the device answers with it, one device at a time, and removing and adding
a device deletes its history. So patchbay asks the engine's own script, as
for the rotations on **Ops** (#353): a signed-in session on **Settings**
enters the new secret, and patchbay writes a request to the requests volume
(rotation.write_snmp) with the credential's name, the devices that use it,
and the secret. The engine (images/monitor/setup.sh and
rotate-snmp.php) checks each device over SNMP with the new secret, changes it
for all of them through LibreNMS's own models only when every one answers,
says how it went in its state file, and removes the request.

patchbay saves the new secret only after the engine says done, for the nonce
of the change that patchbay is waiting for: a state file from an earlier
change, or a request that the engine refused as too old, never saves one. The
change that patchbay waits for keeps the new secret sealed for the
credential, in `app_state`, until then. patchbay records that change before
it writes the request, so the engine never applies a request that patchbay
has no record of. The history records that a change was asked for and how it
ended, never a value. One change at a time: there is one
request file, and while a change waits, Settings adds no device with that
credential and the poll's restore step leaves its devices alone.

Another credential for one device takes the same path (`ask_device`), with
the credential's saved secret in the request. The record names the device
and holds no secret; once the engine says done, patchbay's list gets the
credential, if neither the device nor the credential changed meanwhile.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from typing import Any, Mapping

from . import db, device_rename, rotation, settings_store as store
from .vault import KeyProblem, Vault
from .words import counted

PENDING_KEY = "snmp_rotation"           # app_state: the change that patchbay waits for
LAST_KEY = "snmp_rotation_last"         # app_state: how the last one ended, for Settings
# with no word from the engine, a change ends as failed after this; the engine
# never starts a request older than 15 minutes (setup.sh's snmp_fresh_s)
EXPIRE_S = 1200
# a change that the engine started and never ended (its container gone) ends
# as failed after this; the engine itself gives up after an hour
STUCK_S = 7200
# how long the Settings route waits for the engine: it checks each device
WAIT_S = 100
LAST_SHOWN_S = 7 * 86400
MOST_DEVICES = 5000             # what the engine reads in one request
EXPIRED = ("The monitoring engine didn't take the request within 20 minutes, so it never "
           "applies. Nothing changed. Check that the monitor container is running.")
STUCK = ("The monitoring engine started the change and didn't end it within 2 hours. "
         "patchbay kept the old secret; the engine may have the new one for some devices. "
         "Check the monitor container's log, then change the secret again.")
UNSAVED = (" patchbay didn't save it, because the credential changed or went away on Settings "
           "meanwhile. Enter the new secret on Settings again.")
# the same for a device that gets another credential (#748)
STUCK_DEVICE = ("The monitoring engine started the change and didn't end it within 2 hours. patchbay "
                "kept the device's credential; the engine may have the new one. Check the monitor "
                "container's log, then change the credential again.")
UNSAVED_DEVICE = (" patchbay didn't save it, because the device or the credential changed on Settings "
                  "meanwhile. Change the device's credential again.")
# how an engine from before #748 refuses the request, in setup.sh's words
UNREAD = "The engine couldn't read patchbay's request."
OUTDATED = ("The monitoring engine is from an older release than patchbay, and can't change a device's "
            "SNMP credential. Nothing changed. Update the whole stack, and try again.")


class Refused(Exception):
    """patchbay didn't ask: the text says why, and names no secret."""


def _state(conn: sqlite3.Connection, key: str) -> dict | None:
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    try:
        doc = json.loads(row[0]) if row else None
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def pending(conn: sqlite3.Connection) -> dict | None:
    """The change that patchbay waits for, or None."""
    doc = _state(conn, PENDING_KEY)
    if doc and isinstance(doc.get("nonce"), str) and isinstance(doc.get("credential"), str) \
            and isinstance(doc.get("sealed"), str) != isinstance(doc.get("device"), dict) \
            and isinstance(doc.get("requested"), (int, float)):
        return doc
    return None


def busy(conn: sqlite3.Connection) -> str | None:
    """The SNMP credential whose change patchbay waits for, or None."""
    p = pending(conn)
    return p["credential"] if p and "device" not in p else None


def device_of(p: Mapping[str, Any] | None) -> str | None:
    """The device that gets another credential (#748) in the change `p`, or None."""
    return p["device"]["name"] if p and "device" in p else None


def wait_text(p: Mapping[str, Any]) -> str:
    """Why nothing else can change while patchbay waits for the change `p`."""
    if device := device_of(p):
        return (f"The monitoring engine is still checking {device} with the SNMP credential "
                f"{p['credential']}. Wait until it ends.")
    return (f"The monitoring engine is still changing the secret of the SNMP credential "
            f"{p['credential']}. Wait until it ends.")


def users(doc: Mapping[str, Any], name: str) -> list[str]:
    """The devices on patchbay's list that use the SNMP credential `name`."""
    return [d["name"] for d in doc.get("devices", ()) if d.get("snmp") == name]


def _request_snmp(entry: Mapping[str, Any], secret: Mapping[str, str]) -> dict[str, str]:
    """The request's `snmp`: the credential as an add sends it (devices.payload)."""
    if entry["version"] == "v2c":
        return {"version": "v2c", "community": secret["community"]}
    out = {"version": "v3", "user": entry["user"], "level": entry["level"]}
    for part in ("auth", "privacy"):
        if f"{part}_protocol" in entry:
            out[f"{part}_protocol"] = entry[f"{part}_protocol"]
            out[f"{part}_password"] = secret[f"{part}_password"]
    return out


def ask(conn: sqlite3.Connection, env: Mapping[str, str], who: str, name: str,
        given: Mapping[str, str]) -> str:
    """Ask the managed monitoring engine to change the secret of the SNMP
    credential `name` for the devices that use it. Records the request in
    the history and returns its nonce. Raises Refused, rotation.Unavailable,
    KeyProblem, or OSError when the request can't be written (nothing is then
    recorded but the request and how it ended)."""
    if not rotation.available():
        raise rotation.Unavailable
    finish(conn)        # a change that ended since the last poll doesn't block this one
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        stored = store.read(conn)
        doc = stored.doc
        entry = next((e for e in doc.get("snmp_credentials", ()) if e["name"] == name), None)
        if entry is None:
            raise Refused("That SNMP credential is gone.")
        if not store.snmp_parts(entry):
            raise Refused(f"The SNMP credential {name} has no secret to change.")
        names = users(doc, name)
        if not names:
            raise Refused(f"No device uses the SNMP credential {name}.")
        if len(names) > MOST_DEVICES:
            raise Refused(f"{counted(len(names), 'device')} {'uses' if len(names) == 1 else 'use'} "
                          f"the SNMP credential {name}; the engine "
                          f"changes it for at most {MOST_DEVICES} at once.")
        if (waiting := pending(conn)) is not None:
            raise Refused(wait_text(waiting))
        if why := device_rename.waits(conn, names):
            raise Refused(why)
        vault = Vault(env)
        try:
            secret = store.check_snmp_secret(
                entry, store.fill_snmp_secret(vault, stored, entry, given))
        except store.BadField as e:
            raise Refused(f"The {e.field.replace('_', ' ')} {e.why}.") from None
        except KeyProblem:
            raise Refused(store.ENTER_EACH) from None
        try:
            if store.snmp_secret(vault, stored, name) == secret:
                raise Refused("That is the secret that patchbay has saved for it already.")
        except KeyProblem:
            pass        # the saved one can't be read: the new one replaces it
        store.check_new_key(conn, env, again=name in stored.snmp_secrets)
        vault.create()
        nonce = secrets.token_hex(16)
        store._record(conn, who, [(store.SNMP_SECRET, None,
                                   {"name": name, "what": "rotation requested"})])
        db.set_state(conn, PENDING_KEY, json.dumps({
            "nonce": nonce, "credential": name, "devices": names, "requested": time.time(),
            "shape": store._snmp_shape(entry),
            "sealed": vault.seal(store.snmp_purpose(name), secret)}))
        request = {"format": 1, "rotate": rotation.SNMP, "nonce": nonce,
                   "requested": rotation._now(), "credential": name,
                   "devices": names, "snmp": _request_snmp(entry, secret)}
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    _send(conn, request, who)
    return nonce


def _send(conn: sqlite3.Connection, request: dict, who: str) -> None:
    """Write the request, whose change is recorded. The record comes first: a
    stop before the write leaves a change with no request, which expires; a
    request with no record would never be saved."""
    try:
        rotation.write_snmp(request)
    except BaseException as e:
        _abandon(conn, request["nonce"], who, e)
        raise


def ask_device(conn: sqlite3.Connection, env: Mapping[str, str], who: str, device: str,
               name: str, had: str, address: str) -> str:
    """Ask the managed monitoring engine to give `device` the saved SNMP
    credential `name` in place of `had`, the one that the form showed (#748),
    at `address`, which the form showed too.
    Returns the request's nonce. Raises what `ask` does."""
    if not rotation.available():
        raise rotation.Unavailable
    finish(conn)
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        stored = store.read(conn)
        mine = next((d for d in stored.doc.get("devices", ()) if d["name"] == device), None)
        entry = next((e for e in stored.doc.get("snmp_credentials", ()) if e["name"] == name), None)
        if mine is None:
            raise Refused("That device isn't on the list anymore.")
        if entry is None:
            raise Refused(f"The SNMP credential {name} is gone.")
        if (waiting := pending(conn)) is not None:
            raise Refused(wait_text(waiting))
        if why := device_rename.waits(conn, [device]):
            raise Refused(why)
        if mine["address"] != address:
            raise Refused(f"The address of {device} changed meanwhile.")
        if "snmp" not in mine or mine["snmp"] != had:
            raise Refused(f"The SNMP credential of {device} changed meanwhile, in another tab for "
                          "example.")
        if name == had:
            raise Refused(f"{device} has the SNMP credential {name} already.")
        try:
            secret = store.snmp_secret(Vault(env), stored, name)
        except KeyProblem as e:
            raise Refused(f"patchbay can't read the secret of the SNMP credential {name}. {e}") from None
        if secret is None and store.snmp_parts(entry):
            raise Refused(f"The SNMP credential {name} has no saved secret. Give it one under SNMP "
                          "credentials.")
        nonce = secrets.token_hex(16)
        db.set_state(conn, PENDING_KEY, json.dumps({
            "nonce": nonce, "credential": name, "requested": time.time(), "who": who,
            "device": {k: mine[k] for k in ("name", "address", "snmp")},
            "shape": store._snmp_shape(entry),
            "revision": stored.snmp_secrets.get(name, (None, None))[1]}))
        # `assign`, not `snmp`: an older engine finds no `snmp`, and refuses it
        request = {"format": 1, "rotate": rotation.SNMP, "nonce": nonce,
                   "requested": rotation._now(), "credential": name, "devices": [device],
                   "address": address,
                   "assign": _request_snmp(entry, secret or {})}
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    _send(conn, request, who)
    return nonce


def forget_device(conn: sqlite3.Connection, name: str) -> None:
    """Someone deleted the device `name` from the engine: a change of its
    credential that patchbay waits for ends here (#748), so that it never
    applies to a device that you add again by that name. Commits."""
    if device_of(p := pending(conn)) != name:
        return
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        again = pending(conn)
        if again is not None and again["nonce"] == p["nonce"]:
            _ended(conn, p, "failed", "The device was deleted meanwhile.")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    try:
        rotation.discard_snmp(p["nonce"])
    except OSError:
        pass        # the engine finds no such device, or refuses the request as too old


def _ended(conn: sqlite3.Connection, p: Mapping[str, Any], state: str, reason: str) -> dict:
    """Record how the change `p` ended, for Settings, in the caller's transaction."""
    last = {"credential": p["credential"], "state": state, "reason": reason, "at": db.now(),
            "nonce": p["nonce"], **({"device": device_of(p)} if "device" in p else {})}
    db.set_state(conn, LAST_KEY, json.dumps(last))
    conn.execute("DELETE FROM app_state WHERE key = ?", (PENDING_KEY,))
    return last


def _record_device(conn: sqlite3.Connection, p: Mapping[str, Any], outcome: str) -> None:
    """History's line for a device's change that patchbay didn't save, by who
    asked for it, as for a saved one."""
    store._record(conn, p.get("who") or rotation.HISTORY_ENGINE, [(store.SNMP_SECRET, None, {
        "name": p["credential"], "device": device_of(p),
        "what": "changed in the engine only" if outcome == "unsaved" else "change failed"})])


def _abandon(conn: sqlite3.Connection, nonce: str, who: str, why: BaseException) -> None:
    """The request for `nonce` wasn't written: the change ends as failed."""
    try:
        rotation.discard_snmp(nonce)
    except OSError:
        pass
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        p = pending(conn)
        if p is not None and p["nonce"] == nonce:
            if "device" in p:
                _record_device(conn, p, "failed")
            else:
                store._record(conn, who, [(store.SNMP_SECRET, None, {
                    "name": p["credential"], "what": "rotation failed"})])
            text = why.strerror if isinstance(why, OSError) and why.strerror else type(why).__name__
            _ended(conn, p, "failed", f"patchbay couldn't write the request: {text}. Nothing changed.")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def finish(conn: sqlite3.Connection) -> dict | None:
    """When the engine has ended the change that patchbay waits for, or never
    took it, or never ended it: save the new secret (done), record how it
    ended, and remove the request. Returns how it ended (`state` done,
    unsaved: the engine changed it and patchbay couldn't save it, or failed),
    or None while it goes on. Commits."""
    p = pending(conn)
    if p is None:
        return None
    st = rotation.snmp_state()
    ours = st is not None and st["nonce"] == p["nonce"]
    ended = ours and st["state"] in ("done", "failed")
    age = time.time() - p["requested"]
    if not ended and age < (STUCK_S if ours else EXPIRE_S):
        return None
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        again = pending(conn)
        if again is None or again["nonce"] != p["nonce"]:
            conn.commit()       # another process recorded it
            return None
        name, device = p["credential"], p.get("device")
        reason = st.get("reason") if ended else (
            (STUCK_DEVICE if device else STUCK) if ours else EXPIRED)
        reason = reason[:1000] if isinstance(reason, str) else ""
        outcome = "done" if ended and st["state"] == "done" else "failed"
        if device:
            if outcome == "failed" and reason.startswith(UNREAD):
                reason = OUTDATED
            if outcome == "done" and not store.save_device_snmp(
                    conn, p.get("who") or rotation.HISTORY_ENGINE, device, name,
                    p.get("shape") or {}, p.get("revision")):
                outcome = "unsaved"
                reason += UNSAVED_DEVICE
            if outcome != "done":       # save_device_snmp recorded a saved one
                _record_device(conn, p, outcome)
        else:
            if outcome == "done" and not store.save_rotated_snmp(conn, name, p.get("shape") or {},
                                                                 p["sealed"]):
                outcome = "unsaved"
                reason += UNSAVED
            store._record(conn, rotation.HISTORY_ENGINE, [(store.SNMP_SECRET, None, {
                "name": name, "what": {"done": "rotated", "unsaved": "rotated in the engine only",
                                       "failed": "rotation failed"}[outcome]})])
        last = _ended(conn, p, outcome, reason)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    try:
        rotation.discard_snmp(p["nonce"])
    except OSError:
        pass            # the engine removes it too; a stale one never applies
    return last


def wait(conn: sqlite3.Connection, nonce: str, timeout: float | None = None,
         step: float = 1.0) -> dict | None:
    """Wait until the engine ends the change with this nonce, then finish
    it. Returns how it ended, also when another process recorded it first, or
    None when it goes on past `timeout` (WAIT_S)."""
    end = time.monotonic() + (WAIT_S if timeout is None else timeout)
    while True:
        st = rotation.snmp_state()
        if st is not None and st["nonce"] == nonce and st["state"] in ("done", "failed"):
            if (last := finish(conn)) is not None:
                return last
        last = _state(conn, LAST_KEY)
        if last and last.get("nonce") == nonce:
            return last
        if time.monotonic() >= end:
            return None
        time.sleep(step)


def _ago(at: Any) -> int | None:
    return max(0, round((time.time() - at) / 60)) if isinstance(at, (int, float)) else None


def view(conn: sqlite3.Connection) -> dict:
    """What Settings shows: the change under way, and how the last one ended,
    with the engine's reason. No secret."""
    p = pending(conn)
    out: dict[str, Any] = {"pending": None, "last": None}
    if p is not None:
        st = rotation.snmp_state()
        under_way = st is not None and st["nonce"] == p["nonce"] and st["state"] == "in-progress"
        out["pending"] = {"credential": p["credential"], "ago": _ago(p["requested"]),
                          "device": device_of(p),
                          "state": "in-progress" if under_way else "requested",
                          "devices": len(p.get("devices") or ())}
    last = _state(conn, LAST_KEY)
    if last and isinstance(last.get("at"), (int, float)) and time.time() - last["at"] < LAST_SHOWN_S:
        out["last"] = {"credential": str(last.get("credential", "")),
                       "device": last.get("device"),
                       "state": last.get("state") if last.get("state") in ("done", "unsaved")
                       else "failed",
                       "reason": str(last.get("reason", ""))[:1000], "ago": _ago(last["at"])}
    return out
