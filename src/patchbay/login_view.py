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

import contextlib
import hashlib
import hmac
import json
import sqlite3
from typing import Any, Mapping

from . import backup_state, config_backup, host_keys, name_lookup, settings_store as store
from .dns_fallback import name_key
from .settings_view import TEXT_MAX, Refused
from .vault import KeyProblem, Vault

# Models that people pick most often; the input takes any Oxidized model
MODELS = ("ios", "iosxe", "nxos", "asa", "eos", "junos", "procurve", "aoscx", "arubainstant",
          "comware", "ironware", "edgeos", "edgeswitch", "fortigate", "fortios", "routeros", "vyos", "opnsense",
          "pfsense", "powerconnect", "dnos", "os10", "netgear", "tplink", "unifiap")

# The Oxidized model for an operating system as LibreNMS names it (#677): the form
# starts with it, and you can change it. Only systems with one model to suggest: LibreNMS's
# `powerconnect`, `edgeswitch`, and `ciscosb` each cover products that take different
# models, and `timos` devices take another one with the MD-CLI, so they are left out.
# Oxidized has one model for Netgear and one for TP-Link (#699).
MODEL_OF = {
    "ios": "ios", "iosxe": "iosxe", "iosxr": "iosxr", "nxos": "nxos", "asa": "asa",
    "arista_eos": "eos", "junos": "junos", "screenos": "screenos", "procurve": "procurve",
    "comware": "comware", "arubaos-cx": "aoscx", "arubaos": "aosw",
    "aruba-instant": "arubainstant", "ironware": "ironware", "fabos": "fabricos", "nos": "nos",
    "slxos": "slxos", "xos": "xos", "ftos": "ftos", "dnos": "dnos", "dell-os10": "os10",
    "vrp": "vrp", "cumulus": "cumulus", "routeros": "routeros",
    "edgeos": "edgeos", "vyos": "vyos", "opnsense": "opnsense", "pfsense": "pfsense",
    "fortigate": "fortigate", "panos": "panos",
    "netgear": "netgear", "tplink": "tplink", "jetstream": "tplink",
}

STATES = {
    "saved": "saved",
    "partly": "saved, but not for every device: enter it again",
    "none": "none: enter one",
    "unreadable": "can't be read: put the key file back, or enter it again",
}

# the login select's "New login" on a device's form (#637): no login has this name
NEW = "+new"


def _mine(doc: Mapping[str, Any], name: str) -> list[dict]:
    return [e for e in doc.get("device_logins", ()) if e["login"] == name]


def login_id(doc: Mapping[str, Any], saved: Mapping[str, tuple[str, str]], name: str) -> str:
    entry = next((e for e in doc.get("logins", ()) if e["name"] == name), None)
    if entry is None:
        return ""
    return hashlib.sha256(json.dumps(
        [sorted(entry.items()), [sorted(e.items()) for e in _mine(doc, name)],
         saved.get(name, ("", ""))[1]]).encode()).hexdigest()[:16]


class Mismatch(Refused):
    """A password typed on a device's form that isn't the login's saved one."""


class Internet(Refused):
    """A change that needs a yes first: it sends a login's password to
    addresses on the internet. `fact` says which, and `why` adds what to do."""

    def __init__(self, ask: list[list[str]]) -> None:
        *others, last = [f"{device} at {address}" for device, address in ask]
        self.fact = (f"{', '.join(others)} and {last} are" if others else f"{last} is") + (
            " on the internet, and the login's password goes there.")
        self.why = self.fact + (" If they are your devices, select the box of each" if others else
                                " If it is your device, select its box")
        super().__init__(f"Nothing was saved: {self.why}, and save again.")


def _keeps(form: Mapping[str, list[str]]) -> bool:
    """Whether a saved login's post leaves its devices as they are (#637): it
    says so, or has no device field at all. The form with a checklist posts
    each device's model, also when no device is selected."""
    return form.get("devices", [""])[:1] == ["keep"] or not any(
        k == "device" or k.startswith("model.") for k in form)


def _fix(errors: Mapping[str, str]) -> Refused:
    return Refused("Nothing was saved: " + " ".join(f"{part}: {why}" for part, why in
                                                    errors.items()), errors)


def _enable_for(vault: Vault | None, saved: Mapping[str, tuple[str, str]],
                name: str) -> list[list[str]] | None:
    """The devices that the login's saved enable password was sealed for, or
    None when it has none, or patchbay can't read it."""
    if vault is None or name not in saved:
        return None
    try:
        was_for, _, enable = store.open_login_all(vault, name, saved[name][0])
    except KeyProblem:
        return None
    return None if enable is None else was_for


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
    `enable_env`) are optional (#426). `device` names each device
    of the login, unless the post keeps the ones it has (`_keeps`). With `vault`, a password entered for
    new devices also asks for the saved enable password again."""
    def one(key: str) -> str:
        v = form.get(key, [""])
        return v[0] if v else ""

    if any(len(v) > TEXT_MAX for vals in form.values() for v in vals):
        raise Refused(f"Nothing was saved: an input is longer than {TEXT_MAX} characters.")
    old, rid = one("old").strip(), one("rid")
    if old:
        if login_id(doc, saved, old) != rid:
            raise Refused(f"The login {old} changed or was deleted after you opened the page. "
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
        errors["Password"] = "either enter one, or select to delete the saved one."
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
        errors["Enable password"] = "either enter one, or select to delete the saved one."
    devices = {d["name"] for d in doc.get("devices", ())}
    # the login's own form names no devices, and keeps the ones it has (#637)
    picked = ({e["device"]: e["model"] for e in _mine(doc, old)}
              if old and _keeps(form) else {})
    for device in dict.fromkeys(form.get("device", [])):
        if device not in devices:
            errors[device] = "isn't one of the devices on Settings anymore. Reload the page."
            continue
        try:
            picked[device] = store._model(one(f"model.{device}").strip())
        except ValueError:
            errors[device] = "enter its Oxidized model, such as ios or procurve."
    name = entry.get("name")
    # a new name also differs from the others in more than case (#637)
    if name and name != old and any(e["name"] != old and e["name"].casefold() == name.casefold()
                                    for e in doc.get("logins", ())):
        errors["Name"] = "another login has this name."
    if errors:
        raise _fix(errors)
    logins = list(doc.get("logins", ()))
    at = next((i for i, e in enumerate(logins) if e["name"] == old), len(logins))
    logins[at:at + 1 if old else at] = [entry]
    # a device that keeps this login keeps its paused backups (#552)
    held = {e["device"] for e in doc.get("device_logins", ())
            if old and e["login"] == old and e.get("paused")}
    device_logins = [e for e in doc.get("device_logins", ())
                     if e["login"] != old and e["device"] not in picked]
    device_logins += [{"device": d, "login": name, "model": m, **({"paused": True} if d in held
                                                                  else {})}
                      for d, m in sorted(picked.items())]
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
    # against what it was sealed for, as apply_logins does, not the document's
    # devices: those may hold an address that an import changed since (#629)
    sealed = _enable_for(vault, saved, old)
    if (password and not enable and not no_enable and sealed is not None
            and (name != old or any(t not in sealed for t in store.login_targets(new, name)))):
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


def confirm_public(old: Mapping[str, Any], saved: Mapping[str, tuple[str, str]],
                   new: Mapping[str, Any], entered: Mapping[str, Any], confirmed: set[str],
                   vault: Vault | None) -> None:
    """Refuse a change that sends a login's password to an internet address
    that no saved password goes to yet, unless that address is in
    `confirmed` (#673): the engine signs in wherever the address leads. The
    one rule for every form: a password that is entered counts for each
    device that it is saved for, not only the one on the form, and a device
    that gets a login counts also before the login has a password. A form has
    a box for each address that this can ask about (`_ask_public`, `_asks`)."""
    was_for: dict[str, list[list[str]]] = {}
    for name in saved:
        with contextlib.suppress(KeyProblem):
            if vault:
                was_for[name] = store.open_login_all(vault, name, saved[name][0])[0]
    reached = [t for targets in was_for.values() for t in targets]
    ask = []
    for name in {e["login"] for e in new.get("device_logins", ())}:
        targets, had = store.login_targets(new, name), store.login_targets(old, name)
        ask += [t for t in (store.login_goes(entered[name], targets, was_for.get(name))
                            if name in entered else [t for t in targets if t not in had])
                if name_lookup.public(t[1]) and t[1] not in confirmed and t not in reached]
    if ask:
        raise Internet(sorted(ask))


def remove(doc: Mapping[str, Any], saved: Mapping[str, tuple[str, str]],
           name: str, rid: str) -> tuple[dict[str, Any], dict]:
    """Delete a login, its password, and its devices' use of it."""
    if not name or login_id(doc, saved, name) != rid:
        raise Refused(f"The login {name} changed or was deleted after you opened the page. "
                      "Reload it.", stale=True)
    return {**doc, "logins": [e for e in doc["logins"] if e["name"] != name],
            "device_logins": [e for e in doc.get("device_logins", ()) if e["login"] != name]}, {}


# a login form's boxes, by what `save` calls them in its errors
BOXES = {"Name": "name", "User name": "user", "Variable": "password_env",
         "Enable variable": "enable_env", "Password": "password", "Enable password": "enable"}


def _box(errors: Mapping[str, str], form: Mapping[str, list[str]], shown: Mapping[str, Any]) -> str:
    """The box of the login form that the first error is about, or an empty one."""
    part = next(iter(errors), "")
    if any(d["name"] == part for d in shown["devices"]) and f"model.{part}" in form:
        return f"model.{part}"
    return BOXES.get(part, "")


def retry(form: Mapping[str, list[str]], shown: Mapping[str, Any],
          errors: Mapping[str, str] | None = None, why: str = "") -> dict[str, Any]:
    """The login form as a refused save left it, for the page that says why:
    what was typed, except the passwords, which are never put back. `shown`
    is page()'s context. A saved password stays saved, and the form says so
    as it does when it opens."""
    def one(key: str) -> str:
        v = form.get(key, [""])
        return v[0] if v else ""

    old = one("old").strip()
    was = next((r for r in shown["rows"] if r["name"] == old), None)
    picked = list(dict.fromkeys(form.get("device", [])))
    return {"keep": _keeps(form), "at": _box(errors or {}, form, shown), "why": why,
            "name": one("name"), "user": one("user"), "env": one("password_env"),
            "enable_env": one("enable_env"), "old": old, "id": one("rid"),
            "saved": bool(was and was["saved"]), "enable": bool(was and was["enable"]),
            "state": was["state"] if was else "none",
            "devices": was["devices"] if was else [],
            "picked": picked, "models": {k[6:]: v[0] for k, v in form.items() if k.startswith("model.") and v},
            "confirmed": form.get("confirm_public", [])}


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
    opened: dict[str, tuple[list[list[str]], bool] | None] = {}    # None: can't be read
    addresses = {d["name"]: d["address"] for d in doc.get("devices", ())}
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
                opened[name] = was_for, enable
            except KeyProblem:
                state = "unreadable"
                opened[name] = None
        rows.append({"name": name, "user": e["user"], "env": e.get("password_env", ""),
                     "enable_env": e.get("enable_env", ""), "enable": enable,
                     "id": login_id(doc, saved, name), "state": state,
                     "state_text": STATES[state], "saved": name in saved,
                     "devices": [{"name": d["device"], "model": d["model"], "odd": odd(d["model"]),
                                  "paused": bool(d.get("paused")),
                                  # its address, while it waits for the password (#637)
                                  "waits": addresses.get(d["device"]) if name in saved and
                                  [d["device"], addresses.get(d["device"])] not in
                                  (opened[name] or [[]])[0] else None}
                                 for d in _mine(doc, name)]})
    uses = {e["device"]: e for e in doc.get("device_logins", ())}
    signed_in = settings.auth_mode in ("password", "oidc")
    try:
        engine = config_backup.status(conn, env, settings)
    except (sqlite3.Error, store.DeclarationReadError):
        engine = config_backup.Status("unreachable", "patchbay can't read its settings.")
    editable, out = signed_in and not blocked, _ask_public(addresses, opened)
    states = backup_state.read(conn, env, settings, keys) if keys is not None else None
    return {
        "boxes": _boxes(doc, opened, out) if editable else {},
        "boxes_new": _asks(doc, opened, None, out) if editable else {}, "new": NEW,
        "rows": rows, "editable": editable, "signed_in": signed_in,
        "engine_nodes": engine_nodes(conn) if engine.state == "hand-written" else [],
        "devices": [{"name": d["name"], "address": d["address"],
                     "login": uses.get(d["name"], {}).get("login"),
                     "model": uses.get(d["name"], {}).get("model", ""),
                     "odd": odd(uses.get(d["name"], {}).get("model", ""))}
                    for d in doc.get("devices", ())],
        "engine": engine, "models": MODELS, "host_keys": keys,
        "by_device": devices_column(conn, doc, engine, keys, states),
        "ask_public": out,
    }


def suggest(shown: dict[str, Any], systems: Mapping[str, Mapping[str, str]]) -> None:
    """Give each device of page()'s context its `suggested` model (#677): the
    one for the operating system that the monitoring engine detected
    (devices.systems), or an empty one. A saved model stays as it is."""
    shown["suggested"] = {}
    for d in shown["devices"]:
        system = systems.get(name_key(d["name"]), {}).get("os", "")
        d["suggested"] = shown["suggested"][d["name"]] = MODEL_OF.get(system, "")


def _ask_public(addresses: Mapping[str, str],
                opened: Mapping[str, tuple[list[list[str]], bool] | None]) -> dict[str, str]:
    """The devices whose forms offer to confirm an internet address (#673):
    device -> address, for those that no saved password goes to yet. The same
    test as confirm_public's."""
    reached = [t for got in opened.values() if got for t in got[0]]
    return {device: address for device, address in addresses.items()
            if name_lookup.public(address) and [device, address] not in reached}


def _asks(doc: Mapping[str, Any], opened: Mapping[str, tuple[list[list[str]], bool] | None],
          device: list[str] | None, public: Mapping[str, str]) -> dict[str, dict[str, str]]:
    """What a device's form says and asks for each login (#637), for `device`
    ([name, address]), or None for one that isn't on the list yet. `asks`
    names the boxes that the form shows: `password`, `enable` for an enable
    password that the login has, `optional` for one that it may have, and
    `to:NAME` for the yes of each other device, of those in `public`, that a
    password entered on this form goes to as well (confirm_public). It is
    empty when a save without them keeps a password that goes to this
    device: the device has the login now (`save` asks again for a new one), at
    the address it was saved for (config_backup.nodes). Words only: nothing
    of a password, not its length."""
    out = {}
    for e in doc.get("logins", ()):
        name = e["name"]
        others = [f"{n} ({address})" for n, address in store.login_targets(doc, name)
                  if device is None or n != device[0]]
        also = f" They are also for {', '.join(others)}." if others else ""
        mine = device is not None and any(d["device"] == device[0] for d in _mine(doc, name))
        if name not in opened:
            says, asks = (f"{name} has no saved password. Enter one, and its enable password if it "
                          f"has one.{also}"), "password optional"
        elif (got := opened[name]) is None:
            says, asks = (f"patchbay can't read the saved password of {name}. Enter it again, and "
                          f"its enable password if it has one.{also}"), "password optional"
        else:
            was_for, enable = got
            both = "password and enable password" if enable else "password"
            asks = "password enable" if enable else "password"
            if mine and device in was_for:
                says, asks = (f"The {both} of {name} {'are' if enable else 'is'} saved."
                              + ("" if enable else " It has no enable password.")), ""
            elif mine:      # its address changed, or an import gave it the login
                says = (f"The {both} of {name} {'are' if enable else 'is'} not saved for this "
                        f"device at its address. Enter {'them' if enable else 'it'} again.")
            else:
                says = f"{name} is new to this device. Enter its {both}."
        if asks:
            here, got = device[0] if device else "", opened.get(name)
            goes = store.login_goes(store.Typed("what you enter", only=here),
                                    store.login_targets(doc, name), got[0] if got else None)
            asks = " ".join([asks, *(f"to:{n}" for n, _ in goes if n in public and n != here)])
        out[name] = {"says": says, "asks": asks}
    return out


def _boxes(doc: Mapping[str, Any], opened: Mapping[str, tuple[list[list[str]], bool] | None],
           public: Mapping[str, str]) -> dict[str, dict[str, dict[str, str]]]:
    """`_asks` for each device on the list."""
    return {d["name"]: _asks(doc, opened, [d["name"], d["address"]], public)
            for d in doc.get("devices", ())}


# --- a device's login, from Settings > Devices (#552) ---------------------------------

def assign(doc: Mapping[str, Any], saved: Mapping[str, tuple[str, str]], device: str,
           login: str, model: str, password: str = "", enable: str = "",
           vault: Vault | None = None,
           ) -> tuple[dict[str, Any], dict[str, "str | store.Typed | None"]]:
    """Give `device` the login `login` with the engine's model `model`, or no
    login when `login` is empty. The same save as the login's own form, with
    the device added to its devices, so the same rules hold (ADR-0007): a
    saved password goes only to the devices it was saved for, so a device new
    to the login takes the login's password again, and its enable password
    too when it has one. They must be the saved ones (#637): a device's form
    never changes the password of a login, which other devices may use. Only
    a login with no password that patchbay can read takes what is typed, for
    all its devices. Otherwise it is for `device` alone: another device of the
    login that waits for the password still does.
    Taking the login away needs nothing: it narrows where the password goes. A device whose backups are paused stays paused."""
    if device not in {d["name"] for d in doc.get("devices", ())}:
        raise Refused(f"Nothing was saved: {device} isn't one of the devices on Settings "
                      "anymore. Reload the page.", stale=True)
    was = next((e for e in doc.get("device_logins", ()) if e["device"] == device), None)
    if not login:
        return {**doc, "device_logins": [e for e in doc.get("device_logins", ())
                                         if e["device"] != device]}, {}
    entry = next((e for e in doc.get("logins", ()) if e["name"] == login), None)
    if entry is None:
        raise Refused(f"Nothing was saved: there is no login called {login} anymore. "
                      "Reload the page.", stale=True)
    form: dict[str, list[str]] = {
        "old": [login], "rid": [login_id(doc, saved, login)], "name": [login],
        "user": [entry["user"]], "password_env": [entry.get("password_env", "")],
        "enable_env": [entry.get("enable_env", "")], "password": [password],
        "enable": [enable],
        "device": [*(e["device"] for e in _mine(doc, login) if e["device"] != device), device]}
    for e in _mine(doc, login):
        form[f"model.{e['device']}"] = [e["model"]]
    form[f"model.{device}"] = [model]
    new, entered = save(doc, saved, form, vault)
    _same(vault, saved, login, password, enable)
    if password:        # for this device alone: another that waits for it still waits
        entered[login] = store.Typed(password, enable or None, only=device)
    if was is not None and was.get("paused"):
        new["device_logins"] = [{**e, "paused": True} if e["device"] == device else e
                                for e in new["device_logins"]]
    return new, entered


def _same(vault: Vault | None, saved: Mapping[str, tuple[str, str]], name: str,
          password: str, enable: str) -> None:
    """Refuse a typed password or enable password that isn't the login's saved
    one. Names neither."""
    if vault is None or name not in saved:
        return
    try:
        _, was, was_enable = store.open_login_all(vault, name, saved[name][0])
    except KeyProblem:
        return

    def differs(typed: str, kept: str) -> bool:
        return bool(typed) and not hmac.compare_digest(
            *(v.encode("utf-8", "surrogatepass") for v in (typed, kept)))
    errors = {}
    if differs(password, was):
        errors["Password"] = (f"this isn't the one saved for {name}. Enter the saved one, or "
                              "change it on Config backup logins first.")
    if differs(enable, was_enable or ""):
        errors["Enable password"] = (
            f"this isn't the one saved for {name}. Enter the saved one, or change it on Config "
            "backup logins first." if was_enable else
            f"{name} has none. Leave this blank, or add one on Config backup logins first.")
    if errors:
        raise Mismatch(str(_fix(errors)), errors)


def give(doc: Mapping[str, Any], saved: Mapping[str, tuple[str, str]], device: str,
         f: Mapping[str, str], vault: Vault | None = None,
         ) -> tuple[dict[str, Any], dict[str, "str | store.Typed | None"]]:
    """What a device's form asks for (#637): `assign` with the picked login,
    or with `NEW`, a new login for this device, in one change. `f` has the
    fields `login`, `model`, `password`, and `enable`, and for a new login,
    `login_name` and `login_user`."""
    login, model = f.get("login", ""), f.get("model", "")
    password, enable = f.get("password", ""), f.get("enable", "")
    if login != NEW:
        return assign(doc, saved, device, login, model, password, enable, vault)
    if device not in {d["name"] for d in doc.get("devices", ())}:
        raise Refused(f"Nothing was saved: {device} isn't one of the devices on Settings "
                      "anymore. Reload the page.", stale=True)
    if not password:
        raise _fix({"Password": "enter the new login's password."})
    new, entered = save(doc, saved, {
        "name": [f.get("login_name", "")], "user": [f.get("login_user", "")],
        "password": [password], "enable": [enable], "device": [device],
        f"model.{device}": [model]}, vault)
    # as in assign: a device whose backups are paused stays paused
    if any(e["device"] == device and e.get("paused") for e in doc.get("device_logins", ())):
        new["device_logins"] = [{**e, "paused": True} if e["device"] == device else e
                                for e in new["device_logins"]]
    return new, entered


def login_of(f: Mapping[str, str]) -> str:
    """The name of the login that a device's form gives it, or an empty one."""
    return f.get("login_name", "").strip() if f.get("login") == NEW else f.get("login", "")


def pause(doc: Mapping[str, Any], device: str, paused: bool) -> tuple[dict[str, Any], dict]:
    """Pause or resume the config backups of a device that has a login
    (#552): the device leaves the engine's list, and keeps its login, so
    resuming takes no password."""
    if not any(e["device"] == device for e in doc.get("device_logins", ())):
        raise Refused(f"Nothing was saved: {device} has no config backup login anymore. "
                      "Reload the page.", stale=True)
    return {**doc, "device_logins": [
        ({**e, "paused": True} if paused else {k: v for k, v in e.items() if k != "paused"})
        if e["device"] == device else e for e in doc["device_logins"]]}, {}


# a device's SSH host key, in a word or two for its row on Devices (#552);
# the row's title and Config backup logins say the rest
KEY_SAYS = {"waiting": "waiting for its SSH host key", "changed": "its SSH host key changed",
            "unexpected": "its SSH host key changed", "refused": "its SSH host key was refused",
            "forgetting": "forgetting its SSH host key", "unknown_model": "unknown model"}


def devices_column(conn: sqlite3.Connection, doc: Mapping[str, Any],
                   engine: "config_backup.Status", keys: Any = None,
                   states: Mapping[str, "backup_state.State"] | None = None,
                   ) -> dict[str, dict[str, Any]]:
    """Each device's Config backup cell on Settings > Devices, by name: its
    login and model, whether its backups are paused and since when, its
    last backup as the last poll stored it, why the engine leaves it out,
    what its SSH host key waits for, and how its backups stand (#682):
    `state` is a backup_state.State, or None when patchbay can't tell, and
    `label` never says "backed up" before a backup succeeded. Names no
    password."""
    held = {d.name: d for d in getattr(keys, "devices", ()) if d.state in KEY_SAYS}
    since = store.paused_since(conn)
    last: dict[str, float] = {}
    for device, node, at in conn.execute(
            "SELECT device, node, backed_up_at FROM config_backups WHERE backed_up_at IS NOT NULL"):
        for key in {str(device).lower(), str(node).lower()}:
            last[key] = max(at, last.get(key, at))
    out = {}
    for e in doc.get("device_logins", ()):
        name = e["device"]
        state, why = (states or {}).get(name), engine.left_out.get(name)
        seen = last.get(name.lower())
        if state is not None and state.state == backup_state.OK and state.end is not None:
            seen = max(seen or 0, state.end)    # newer than the last poll, for one
        label = (state.label if state else "not backing up" if why
                 else "backed up" if seen else "on")
        out[name] = {"state": state, "label": "paused" if e.get("paused") else label,
                     "login": e["login"], "model": e["model"], "paused": bool(e.get("paused")),
                     "since": since.get(("device_logins", name)) if e.get("paused") else None,
                     "last": seen, "why": why,
                     "key": None if e.get("paused") or name not in held
                     else KEY_SAYS[held[name].state],
                     "key_why": "" if name not in held else held[name].why}
    return out


def engine_nodes(conn: sqlite3.Connection) -> list[str]:
    """The names of the devices that the config backup engine backs up, as
    the last poll of its web API stored them (#552): only names, never a
    node's variables. Empty before a poll has read them."""
    from .collectors.oxidized import NAME, NODE_NAMES

    row = conn.execute("SELECT payload FROM raw_payloads WHERE source = ? AND endpoint = ? "
                       "ORDER BY fetched_at DESC, rowid DESC LIMIT 1",
                       (NAME, NODE_NAMES)).fetchone()
    try:
        names = json.loads(row[0]) if row else []
    except ValueError:
        return []
    return [n for n in names if isinstance(n, str)] if isinstance(names, list) else []
