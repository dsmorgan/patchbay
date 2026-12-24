"""A new secret for an SNMP credential that devices use (#415, ADR-0007).

The monitoring engine's API can't change a device's SNMP credential, and
removing and adding a device deletes its history. So patchbay asks the
engine's own script, as for the rotations on **Ops** (#353): a signed-in
session on **Settings** enters the new secret, and patchbay writes a request
to the requests volume (rotation.write_snmp) with the credential's name, the
devices that use it, and the secret. The engine (images/monitor/setup.sh and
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
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from typing import Any, Mapping

from . import db, rotation, settings_store as store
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
            and isinstance(doc.get("sealed"), str) and isinstance(doc.get("requested"), (int, float)):
        return doc
    return None


def busy(conn: sqlite3.Connection) -> str | None:
    """The SNMP credential whose change patchbay waits for, or None."""
    p = pending(conn)
    return p["credential"] if p else None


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
            raise Refused(f"The monitoring engine is still changing the secret of the SNMP "
                          f"credential {waiting['credential']}. Wait until it ends.")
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
    # the record first: a stop before the write leaves a change with no
    # request, which expires; a request with no record would never be saved
    try:
        rotation.write_snmp(request)
    except BaseException as e:
        _abandon(conn, nonce, who, e)
        raise
    return nonce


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
            store._record(conn, who, [(store.SNMP_SECRET, None, {
                "name": p["credential"], "what": "rotation failed"})])
            text = why.strerror if isinstance(why, OSError) and why.strerror else type(why).__name__
            db.set_state(conn, LAST_KEY, json.dumps({
                "credential": p["credential"], "state": "failed", "at": db.now(),
                "reason": f"patchbay couldn't write the request: {text}. Nothing changed."}))
            conn.execute("DELETE FROM app_state WHERE key = ?", (PENDING_KEY,))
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
        name = p["credential"]
        reason = st.get("reason") if ended else (STUCK if ours else EXPIRED)
        reason = reason[:1000] if isinstance(reason, str) else ""
        outcome = "done" if ended and st["state"] == "done" else "failed"
        if outcome == "done" and not store.save_rotated_snmp(conn, name, p.get("shape") or {},
                                                             p["sealed"]):
            outcome = "unsaved"
            reason += UNSAVED
        store._record(conn, rotation.HISTORY_ENGINE, [(store.SNMP_SECRET, None, {
            "name": name, "what": {"done": "rotated", "unsaved": "rotated in the engine only",
                                   "failed": "rotation failed"}[outcome]})])
        last = {"credential": name, "state": outcome, "reason": reason, "at": db.now()}
        db.set_state(conn, LAST_KEY, json.dumps(last))
        conn.execute("DELETE FROM app_state WHERE key = ?", (PENDING_KEY,))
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
    it. Returns how it ended, or None when it goes on past `timeout`
    (WAIT_S)."""
    end = time.monotonic() + (WAIT_S if timeout is None else timeout)
    while True:
        st = rotation.snmp_state()
        if st is not None and st["nonce"] == nonce and st["state"] in ("done", "failed"):
            return finish(conn)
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
                          "state": "in-progress" if under_way else "requested",
                          "devices": len(p.get("devices") or ())}
    last = _state(conn, LAST_KEY)
    if last and isinstance(last.get("at"), (int, float)) and time.time() - last["at"] < LAST_SHOWN_S:
        out["last"] = {"credential": str(last.get("credential", "")),
                       "state": last.get("state") if last.get("state") in ("done", "unsaved")
                       else "failed",
                       "reason": str(last.get("reason", ""))[:1000], "ago": _ago(last["at"])}
    return out
