"""Config backup logins on the Settings page (#356): what the section shows,
and its two edits, for settings_store.change_logins.

A saved password never reaches the page. Its input starts empty, and an empty
one keeps what is saved, but only for the devices it was saved for
(ADR-0007): giving the login another device, renaming it, or a device that
moved to another address needs the password again.

A login may also have an enable password (#426), for devices whose config
takes privileged mode. It is optional, sealed with the password, for the
same devices, and follows the same rules. A form without its inputs keeps
what is saved.

Entries have no id of their own. `login_id` names a login by its entry, its
devices, and its password's random revision, so a login that changed since
the page opened is no longer found.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, Mapping

from . import config_backup, host_keys, settings_store as store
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


def _saved_enable(vault: Vault | None, saved: Mapping[str, tuple[str, str]], name: str) -> bool:
    if vault is None or name not in saved:
        return False
    try:
        return store.open_login_all(vault, name, saved[name][0])[2] is not None
    except KeyProblem:
        return False


def _unreadable(vault: Vault | None, saved: Mapping[str, tuple[str, str]], name: str) -> bool:
    """The login's saved password is there, but the key file can't open it."""
    if vault is None or name not in saved:
        return False
    try:
        store.open_login_all(vault, name, saved[name][0])
    except KeyProblem:
        return True
    return False


def save(doc: Mapping[str, Any], saved: Mapping[str, tuple[str, str]],
         form: Mapping[str, list[str]], vault: Vault | None = None,
         ) -> tuple[dict[str, Any], dict[str, "str | store.Typed | None"]]:
    """Add or change a login, and the devices that use it. `form` has each
    field's values as the page posts them, unstripped: a space can be part of
    a password. The enable password's inputs (`enable`, `no_enable`,
    `enable_env`) are optional (#426). With `vault`, a password entered for
    new devices also asks for the saved enable password again."""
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
    enable_env = one("enable_env").strip()
    if enable_env:
        try:
            entry["enable_env"] = store.check_env_name(enable_env)
        except ValueError as e:
            errors["Enable variable"] = f"this {e}."
    password, remove = one("password"), one("no_password") == "on"
    if password:
        try:
            store.check_login_part(password)
        except ValueError as e:
            errors["Password"] = f"this {e}."
    if password and remove:
        errors["Password"] = "either enter one, or select to remove the saved one."
    enable, no_enable = one("enable"), one("no_enable") == "on"
    if enable:
        try:
            store.check_login_part(enable)
        except ValueError as e:
            errors["Enable password"] = f"this {e}."
        if remove:
            errors["Enable password"] = "it goes with the password: keep the password to keep one."
        elif not password and (old not in saved or _unreadable(vault, saved, old)):
            errors["Enable password"] = "enter the login's password too."
    if enable and no_enable:
        errors["Enable password"] = "either enter one, or select to remove the saved one."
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
    if (password and not enable and not no_enable and old in saved
            and _saved_enable(vault, saved, old)
            and (name != old or any(t not in store.login_targets(doc, old)
                                    for t in store.login_targets(new, name)))):
        raise _fix({"Enable password": "enter it again too: a login with a new name needs it."
                    if name != old else "enter it again too: patchbay sends a saved enable "
                                        "password only to the devices it was saved for."})
    entered: dict[str, str | store.Typed | None] = {}
    if remove:
        entered[name] = None
    elif enable or no_enable:
        entered[name] = store.Typed(password or None, enable or None, no_enable and not enable)
    elif password:
        entered[name] = password
    return new, entered


def remove(doc: Mapping[str, Any], saved: Mapping[str, tuple[str, str]],
           name: str, rid: str) -> tuple[dict[str, Any], dict]:
    """Remove a login, its password, and its devices' use of it."""
    if not name or login_id(doc, saved, name) != rid:
        raise Refused(f"The login {name} changed or was removed after you opened the page. "
                      "Reload it.", stale=True)
    return {**doc, "logins": [e for e in doc["logins"] if e["name"] != name],
            "device_logins": [e for e in doc.get("device_logins", ()) if e["login"] != name]}, {}


# --- SSH algorithms by model (#448) -------------------------------------------
# Not a secret, and not a login's: Oxidized has them per model, under its
# config's `models:`, and the legacy algorithms that a device needs come
# with its firmware, which the model names. They change through the same
# signed-in routes as the logins, because they reach the engine's config.

def ssh_id(doc: Mapping[str, Any], model: str) -> str:
    entry = next((e for e in doc.get("ssh_algorithms", ()) if e["model"] == model), None)
    if entry is None:
        return ""
    return hashlib.sha256(json.dumps(sorted(entry.items())).encode()).hexdigest()[:16]


def _names(text: str) -> list[str]:
    """The names typed into one input, separated by commas or spaces, in order."""
    return [n for n in text.replace(",", " ").split() if n]


def save_ssh(doc: Mapping[str, Any], form: Mapping[str, list[str]]) -> dict[str, Any]:
    """Add or change one model's SSH algorithms. Each input takes names from
    settings_store.SSH_ALGORITHMS alone, in the order to try them; an empty
    one leaves that kind to Oxidized's own order."""
    def one(key: str) -> str:
        v = form.get(key, [""])
        return v[0] if v else ""

    if any(len(v) > TEXT_MAX for vals in form.values() for v in vals):
        raise Refused(f"Nothing was saved: an input is longer than {TEXT_MAX} characters.")
    old, rid = one("old").strip(), one("rid")
    if old:
        if not rid or ssh_id(doc, old) != rid:
            raise Refused(f"The SSH algorithms of {old} changed or were removed after you "
                          "opened the page. Reload it.", stale=True)
    elif rid:
        raise Refused("Nothing was saved: the request isn't one this page sends.")
    errors: dict[str, str] = {}
    entry: dict[str, Any] = {}
    text = one("model").strip()
    try:
        entry["model"] = store._model(text)
    except ValueError:
        errors["Model"] = ("enter an Oxidized model, such as ios or procurve." if text else
                           "fill this in.")
    for kind, allowed in store.SSH_ALGORITHMS.items():
        names = _names(one(kind))
        if not names:
            continue
        off = [n for n in names if n not in allowed]
        if off:
            # never the typed text: only how many, and what the list takes
            errors[store.SSH_TITLES[kind]] = (
                f"{len(off)} of the names {'isn' if len(off) == 1 else 'aren'}'t on the list "
                f"that patchbay takes: {', '.join(allowed)}.")
        elif len(set(names)) != len(names):
            errors[store.SSH_TITLES[kind]] = "name each one once."
        else:
            entry[kind] = names
    if not errors and not any(k in entry for k in store.SSH_ALGORITHMS):
        errors["Algorithms"] = "fill in at least one."
    model = entry.get("model")
    if model and model != old and any(e["model"] == model
                                      for e in doc.get("ssh_algorithms", ())):
        errors["Model"] = "it has SSH algorithms already: edit those."
    if errors:
        raise _fix(errors)
    store.check_entry("ssh_algorithms", entry)      # the setting's own check, as an import's
    rows = list(doc.get("ssh_algorithms", ()))
    at = next((i for i, e in enumerate(rows) if e["model"] == old), len(rows))
    rows[at:at + 1 if old else at] = [entry]
    return {**doc, "ssh_algorithms": rows}


def remove_ssh(doc: Mapping[str, Any], model: str, rid: str) -> dict[str, Any]:
    if not model or not rid or ssh_id(doc, model) != rid:
        raise Refused(f"The SSH algorithms of {model} changed or were removed after you "
                      "opened the page. Reload it.", stale=True)
    return {**doc, "ssh_algorithms": [e for e in doc["ssh_algorithms"] if e["model"] != model]}


def _ssh_rows(doc: Mapping[str, Any], keys: Any) -> list[dict[str, Any]]:
    used = {e["model"] for e in doc.get("device_logins", ())}
    renamed = getattr(keys, "settings_names", None) or {}
    rows = []
    for e in doc.get("ssh_algorithms", ()):
        m = e["model"]
        # the devices whose settings Oxidized reads under this name
        readers = sorted({x for x in used if renamed.get(x, x) == m})
        rows.append({
            "model": m, "id": ssh_id(doc, m),
            "kinds": [{"kind": k, "title": store.SSH_TITLES[k], "names": e.get(k, [])}
                      for k in store.SSH_ALGORITHMS],
            "values": {k: ", ".join(e.get(k, [])) for k in store.SSH_ALGORITHMS},
            "renamed": renamed.get(m, ""), "readers": readers,
            "odd": keys is not None and keys.lacks(m) and m not in renamed})
    return rows


def page(conn: sqlite3.Connection, stored: store.Stored, doc: Mapping[str, Any],
         env: Mapping[str, str], settings: Any, blocked: bool) -> dict[str, Any]:
    """The section's context. Holds no password, and no hash of one. Each
    device's `odd` says that the engine's Oxidized has no such model (#425):
    the engine names its models in the state file that the host keys come
    from, so this costs no request."""
    vault, saved = Vault(env), stored.login_secrets
    try:
        keys = host_keys.read(settings, conn=conn)
    except Exception:       # the section shows without them, never an error page
        keys = None

    def odd(model: str) -> bool:
        return keys is not None and bool(model) and keys.lacks(model)

    rows = []
    for e in doc.get("logins", ()):
        name = e["name"]
        targets = store.login_targets(doc, name)
        enable = False
        if name not in saved:
            state = "none"
        else:
            try:
                was_for, _, has = store.open_login_all(vault, name, saved[name][0])
                state = "saved" if all(t in was_for for t in targets) else "partly"
                enable = has is not None
            except KeyProblem:
                state = "unreadable"
        rows.append({"name": name, "user": e["user"], "env": e.get("password_env", ""),
                     "enable_env": e.get("enable_env", ""), "enable": enable,
                     "id": login_id(doc, saved, name), "state": state,
                     "state_text": STATES[state], "saved": name in saved,
                     "devices": [{"name": d["device"], "model": d["model"], "odd": odd(d["model"])}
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
                     "model": uses.get(d["name"], {}).get("model", ""),
                     "odd": odd(uses.get(d["name"], {}).get("model", ""))}
                    for d in doc.get("devices", ())],
        "engine": engine, "models": MODELS, "host_keys": keys,
        "ssh": _ssh_rows(doc, keys),
        "ssh_kinds": [{"kind": k, "title": store.SSH_TITLES[k], "allowed": v}
                      for k, v in store.SSH_ALGORITHMS.items()],
    }
