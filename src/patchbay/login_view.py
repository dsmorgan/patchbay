"""Config backup logins on the Settings page (#356): what the section shows,
and its two edits, for settings_store.change_logins.

A saved password never reaches the page. Its input starts empty, and an empty
one keeps what is saved, but only for the devices it was saved for
(ADR-0007): giving the login another device, renaming it, or a device that
moved to another address needs the password again.

Entries have no id of their own. `login_id` names a login by its entry, its
devices, and its password's random revision, so a login that changed since
the page opened is no longer found.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, Mapping

from . import config_backup, settings_store as store
from .settings_view import TEXT_MAX, Refused
from .vault import KeyProblem, Vault

# Models that people pick most often; the input takes any Oxidized model
MODELS = ("ios", "iosxe", "nxos", "asa", "eos", "junos", "procurve", "aoscx", "arubainstant",
          "comware", "edgeos", "edgeswitch", "fortios", "routeros", "vyos", "opnsense",
          "pfsense", "powerconnect", "dnos", "os10", "netgear", "tplink", "unifiap")

STATES = {
    "saved": "saved",
    "partly": "saved, but not for every device: enter it again",
    "none": "none: enter one",
    "unreadable": "can't be read: enter it again",
}


def _mine(doc: Mapping[str, Any], name: str) -> list[dict]:
    return [e for e in doc.get("device_logins", ()) if e["login"] == name]


def login_id(doc: Mapping[str, Any], saved: Mapping[str, tuple[str, str]], name: str) -> str:
    entry = next((e for e in doc.get("logins", ()) if e["name"] == name), None)
    if entry is None:
        return ""
    return hashlib.sha256(json.dumps(
        [sorted(entry.items()), [sorted(e.items()) for e in _mine(doc, name)],
         saved.get(name, ("", ""))[1]]).encode()).hexdigest()[:16]


def _fix(errors: Mapping[str, str]) -> Refused:
    return Refused("Nothing was saved: " + " ".join(f"{part}: {why}" for part, why in
                                                    errors.items()), errors)


def save(doc: Mapping[str, Any], saved: Mapping[str, tuple[str, str]],
         form: Mapping[str, list[str]]) -> tuple[dict[str, Any], dict[str, str | None]]:
    """Add or change a login, and the devices that use it. `form` has each
    field's values as the page posts them, unstripped: a space can be part of
    a password."""
    def one(key: str) -> str:
        v = form.get(key, [""])
        return v[0] if v else ""

    if any(len(v) > TEXT_MAX for vals in form.values() for v in vals):
        raise Refused(f"Nothing was saved: an input is longer than {TEXT_MAX} characters.")
    old, rid = one("old").strip(), one("rid")
    if old:
        if login_id(doc, saved, old) != rid:
            raise Refused(f"The login {old} changed or was removed after you opened the page. "
                          "Reload it.", stale=True)
    elif rid:
        raise Refused("Nothing was saved: the request isn't one this page sends.")
    errors: dict[str, str] = {}
    entry: dict[str, Any] = {}
    for part, check, label in (("name", store._login_name, "Name"),
                               ("user", store.check_login_part, "User name")):
        text = one(part).strip()
        try:
            entry[part] = check(text)
        except ValueError as e:
            errors[label] = f"this {e}." if text else "fill this in."
    env_name = one("password_env").strip()
    if env_name:
        try:
            entry["password_env"] = store.check_env_name(env_name)
        except ValueError as e:
            errors["Variable"] = f"this {e}."
    password, remove = one("password"), one("no_password") == "on"
    if password:
        try:
            store.check_login_part(password)
        except ValueError as e:
            errors["Password"] = f"this {e}."
    if password and remove:
        errors["Password"] = "either enter one, or select to remove the saved one."
    devices = {d["name"] for d in doc.get("devices", ())}
    picked: dict[str, str] = {}
    for device in dict.fromkeys(form.get("device", [])):
        if device not in devices:
            errors[device] = "isn't one of the devices on Settings anymore. Reload the page."
            continue
        try:
            picked[device] = store._model(one(f"model.{device}").strip())
        except ValueError:
            errors[device] = "enter its Oxidized model, such as ios or procurve."
    name = entry.get("name")
    if name and name != old and any(e["name"] == name for e in doc.get("logins", ())):
        errors["Name"] = "another login has this name."
    if errors:
        raise _fix(errors)
    logins = list(doc.get("logins", ()))
    at = next((i for i, e in enumerate(logins) if e["name"] == old), len(logins))
    logins[at:at + 1 if old else at] = [entry]
    device_logins = [e for e in doc.get("device_logins", ())
                     if e["login"] != old and e["device"] not in picked]
    device_logins += [{"device": d, "login": name, "model": m} for d, m in sorted(picked.items())]
    new = {**doc, "logins": logins, "device_logins": device_logins}
    if not password and not remove and old in saved:
        added = [t[0] for t in store.login_targets(new, name)
                 if t not in store.login_targets(doc, old)]
        if name != old:
            raise _fix({"Password": "enter it again: a login with a new name needs it."})
        if added:
            raise _fix({"Password": "enter it again: patchbay sends a saved password only to "
                                    f"the devices it was saved for, and {', '.join(added)} "
                                    f"{'is' if len(added) == 1 else 'are'} new."})
    entered: dict[str, str | None] = {}
    if password:
        entered[name] = password
    elif remove:
        entered[name] = None
    return new, entered


def remove(doc: Mapping[str, Any], saved: Mapping[str, tuple[str, str]],
           name: str, rid: str) -> tuple[dict[str, Any], dict]:
    """Remove a login, its password, and its devices' use of it."""
    if not name or login_id(doc, saved, name) != rid:
        raise Refused(f"The login {name} changed or was removed after you opened the page. "
                      "Reload it.", stale=True)
    return {**doc, "logins": [e for e in doc["logins"] if e["name"] != name],
            "device_logins": [e for e in doc.get("device_logins", ()) if e["login"] != name]}, {}


def page(conn: sqlite3.Connection, stored: store.Stored, doc: Mapping[str, Any],
         env: Mapping[str, str], settings: Any, blocked: bool) -> dict[str, Any]:
    """The section's context. Holds no password, and no hash of one."""
    vault, saved = Vault(env), stored.login_secrets
    rows = []
    for e in doc.get("logins", ()):
        name = e["name"]
        targets = store.login_targets(doc, name)
        if name not in saved:
            state = "none"
        else:
            try:
                was_for = store.open_login(vault, name, saved[name][0])[0]
                state = "saved" if all(t in was_for for t in targets) else "partly"
            except KeyProblem:
                state = "unreadable"
        rows.append({"name": name, "user": e["user"], "env": e.get("password_env", ""),
                     "id": login_id(doc, saved, name), "state": state,
                     "state_text": STATES[state], "saved": name in saved,
                     "devices": [{"name": d["device"], "model": d["model"]}
                                 for d in _mine(doc, name)]})
    uses = {e["device"]: e for e in doc.get("device_logins", ())}
    signed_in = settings.auth_mode in ("password", "oidc")
    try:
        engine = config_backup.status(conn, env, settings)
    except (sqlite3.Error, store.DeclarationReadError):
        engine = config_backup.Status("unreachable", "patchbay can't read its settings.")
    return {
        "rows": rows, "editable": signed_in and not blocked, "signed_in": signed_in,
        "devices": [{"name": d["name"], "address": d["address"],
                     "login": uses.get(d["name"], {}).get("login"),
                     "model": uses.get(d["name"], {}).get("model", "")}
                    for d in doc.get("devices", ())],
        "engine": engine, "models": MODELS,
    }
