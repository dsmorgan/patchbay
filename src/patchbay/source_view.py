"""The data sources on the Settings page: what each one's inputs are called,
what may be typed in them, and the edits (ADR-0005 rules 4 and 5).

A saved credential never reaches the page. Its inputs start empty, and an
empty one keeps what is saved. settings_store decides when that isn't enough
(`merge_credentials`); this module puts the refusal beside the right inputs.

A plugin that declares settings (#644) gets the same form and the same edits.
Its inputs come from its declaration, and their names start with OWN, so that
none can pass for one of patchbay's.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Iterable, Mapping
from urllib.parse import quote

import httpx

from . import (attention, config_backup, db, managed as eng, plugin_install, plugin_settings as declared,
               settings_store as store,
               source_kinds, sources as src, wizard)
from .collectors import all_collectors, check_configured, plugins as found_plugins, tests_itself
from .source_kinds import title_of
from .config import Settings
from .settings_view import FIX, TEXT_MAX, Refused, _hash
from .sources import LOGIN, SOURCES
from .vault import KeyProblem, Vault, holds_sealed, locked_webhooks

# each part of a credential: its label, and whether to hide what is typed
PARTS: dict[str, dict[str, tuple[str, bool]]] = {
    "librenms": {"token": ("API token", True)},
    "oxidized": {"user": ("User name (optional)", False), "password": ("Password (optional)", True)},
    "phpipam": {"token": ("API token, or app code", True)},
    "unifi": {"user": ("User name", False), "password": ("Password", True)},
    "omada": {"client_id": ("Client ID", True),
              "client_secret": ("Client secret", True)},
    "opnsense": {"key": ("API key", True), "secret": ("API secret", True)},
    "pfsense": {"key": ("API key", True)},
    "vsphere": {"user": ("User name", False), "password": ("Password", True)},
}
EXAMPLES = {
    "librenms": "https://librenms.example.net", "oxidized": "http://oxidized.example.net:8888",
    "phpipam": "https://ipam.example.net/api", "unifi": "https://unifi.example.net:8443",
    "omada": "https://omada.example.net",
    "opnsense": "firewall.example.net", "pfsense": "firewall.example.net",
    "vsphere": "vcenter.example.net",
}
HINTS = {
    "librenms": "Use an API token of a LibreNMS user who can edit devices, from API Settings "
                "there. A read-only user's token works with Pin LibreNMS devices to their DNS "
                "addresses set to Off.",
    "oxidized": "Oxidized has no sign-in of its own. If a proxy in front of it asks for one, "
                "enter it here.",
    "phpipam": "The address ends in /api. The app needs only read permission.",
    "unifi": "The Network application, on your own server or on a UniFi OS console or gateway. Use a "
             "local, view-only account without two-step sign-in.",
    "omada": "An Open API application on the controller. Read permission is enough.",
    "opnsense": "Use the key of a user with only the privileges that patchbay reads with.",
    "pfsense": "Needs the pfSense REST API package.",
    "vsphere": "A vCenter or an ESXi host. A read-only account is enough.",
}
# the words of a hint that link to the docs, and where to
HINT_LINKS = {
    "omada": ("Open API application", "https://github.com/dsmorgan/patchbay/blob/main/docs/omada.md#connect-it"),
    "opnsense": ("the privileges that patchbay reads with",
                 "https://github.com/dsmorgan/patchbay/blob/main/docs/opnsense.md#privileges"),
    "pfsense": ("pfSense REST API package",
                "https://github.com/dsmorgan/patchbay/blob/main/docs/pfsense.md#before-you-start"),
}
URLS = ("librenms", "oxidized", "phpipam", "unifi", "omada")  # the rest take a bare name
SETUP_SOURCE = "unifi"     # the source that setup has a screen for (#687)
OWN, DROP = "own.", "drop."      # a plugin's input, and the one that deletes a saved secret
AGAIN = "Enter this again. patchbay doesn't send a saved one to a new address, or without " \
        "the certificate check it was saved with."
AGAIN_PLUGIN = "Enter this again. patchbay sends a saved one only with the settings and the " \
               "certificate check it was saved with."


def known(name: str) -> bool:
    """Whether a request may name this source: a built-in one, or a name that a
    plugin can have. The entry of a plugin that is gone can still be deleted,
    and each edit checks the rest."""
    return name in SOURCES or bool(re.fullmatch(r"[a-z][a-z0-9-]{0,39}", name))


def testable(name: str) -> bool:
    return name in SOURCES or tests_itself(name)


def source_id(entry: Mapping[str, Any] | None,
              saved: Mapping[str, tuple[str, str]]) -> str:
    """Names a source as the page showed it. The credential's part in it is
    the random revision, so the id says nothing about the credential."""
    if entry is None:
        return ""
    return _hash("sources", sorted(entry.items()), saved.get(entry["source"], ("", ""))[1])


def saved_as(stored: store.Stored) -> dict[str, str]:
    """{source: its source_id} for the sources and plugins that the database has."""
    return {e["source"]: source_id(e, stored.credentials)
            for e in (*stored.doc.get("plugins", ()), *stored.doc.get("sources", ()))}


def _find(doc: Mapping[str, Any], name: str) -> dict | None:
    return next((e for e in doc.get(_list(name, doc), ()) if e["source"] == name), None)


def _list(name: str, doc: Mapping[str, Any]) -> str:
    """The setting that a source's entry is in. A plugin's entry keeps its name
    when patchbay builds that source in, until someone deletes it."""
    return "sources" if name in SOURCES and name not in store.held_by_plugins(doc) else "plugins"


def _check_id(doc: Mapping[str, Any], saved: Mapping[str, tuple[str, str]],
              name: str, rid: str) -> dict | None:
    """The source's entry, or Refused if it isn't the one the page showed."""
    entry = _find(doc, name)
    if source_id(entry, saved) == rid:
        return entry
    title = src.title(name)
    if entry is None:
        raise Refused(f"{title} was deleted after you opened the page.", stale=True)
    raise Refused(f"{title} was changed after you opened the page.", stale=True, now={
        "id": source_id(entry, saved), "text": store.describe(_list(name, doc), entry)})


# patchbay has one source of each type. The page's menu and the refusal of a
# second one say it in the same words (#750).
def one_only(name: str) -> str:
    return f"This version of patchbay supports one {src.title(name)}. You can edit the one you have."


def stack_runs(name: str) -> str:
    return f"The stack already runs {src.title(name)}, so there is nothing to add."


# --- what someone typed -------------------------------------------------------------

def _address(name: str, text: str) -> str:
    """A typed address, checked, or ValueError with a sentence."""
    return src.typed_address(text, EXAMPLES[name],
                             True if name in URLS else False if name == "vsphere" else None)


def _secret(name: str, part: str, text: str) -> str:
    """One typed part of a credential, or ValueError with a sentence."""
    if part in ("token", "key"):
        text = text.strip()     # sent in a header, where a pasted space or é can't go
        if not text.isascii():
            raise ValueError("This has a character that can't be part of it.")
    if not text.isprintable():
        raise ValueError("This has a control character in it.")
    return text


def _texts(typed: Any) -> tuple[dict[str, str], dict[str, str]]:
    """The inputs as text, and what is wrong with the ones that are too long."""
    if not isinstance(typed, dict) or not all(isinstance(v, str) for v in typed.values()):
        raise Refused("Nothing was saved: the request isn't one this page sends.")
    return ({k: v if len(v) <= TEXT_MAX else "" for k, v in typed.items()},
            {k: f"This is longer than {TEXT_MAX} characters." for k in typed
             if len(typed[k]) > TEXT_MAX})


def _shared(text: Mapping[str, str], old: Mapping[str, Any] | None, entry: dict[str, Any],
            errors: dict[str, str]) -> None:
    """Add to `entry` what every source has: a certificate check and a note."""
    verify = text.get("verify", "")
    if verify in ("on", "off"):
        entry["verify_certificate"] = verify == "on"
    elif verify == "file":
        path = text.get("ca_file", "").strip()
        if not path.startswith("/") and (old or {}).get("verify_certificate") != path or not path:
            errors.setdefault("ca_file", "Enter the file's full path where patchbay runs, "
                                         "such as /data/ca.pem.")
        entry["verify_certificate"] = path
    if text.get("note", "").strip():
        entry["note"] = text["note"]


def _checked(name: str, entry: dict[str, Any], errors: dict[str, str]) -> dict:
    """The entry as it is stored, or Refused naming each input to fix."""
    if not errors:
        try:
            return store.check_entry("plugins" if "settings" in entry else "sources", entry)
        except store.BadField as e:
            field = "ca_file" if e.field == "verify_certificate" else e.field
            errors = {field: f"This {e.why}."}
    raise Refused(FIX, errors)


def read_plugin(name: str, typed: Any, old: Mapping[str, Any] | None,
                saved: Iterable[str]) -> tuple[dict, dict[str, str | None]]:
    """read_source for a plugin that declares settings. `saved` names the
    secrets that it has. A value of the old entry that this version of the
    plugin doesn't declare stays in it, for the version that does."""
    fields = src.plugin_fields(name)
    if not fields:
        raise Refused("Nothing was saved: that plugin isn't installed, didn't load, or declares no "
                      "settings.")
    text, errors = _texts(typed)
    was = (old or {}).get("settings", {})
    settings = {k: was[k] for k in store.unused_values(old)} if old else {}
    entered: dict[str, str | None] = {}
    for f in fields:
        at, given = OWN + f.name, text.get(OWN + f.name, "")
        try:
            if isinstance(f, declared.Secret):
                drop = text.get(DROP + f.name) == "on" and not f.required
                if given and drop:
                    raise ValueError("Either enter this, or select to delete the saved one.")
                if given:
                    entered[f.name] = declared.check_secret(given)
                elif drop:
                    entered[f.name] = None
                elif f.required and f.name not in saved:
                    raise ValueError("Fill this in.")
                continue
            v = declared.check_value(f, given == "on" if isinstance(f, declared.Switch) else given)
            if declared.missing(f, v):
                raise ValueError("Fill this in.")
        except ValueError as e:
            errors.setdefault(at, str(e))
            continue
        # the default of a field that is new in this version isn't a change,
        # which would ask for the credential again
        if old is None or f.name in was or v != f.default:
            settings[f.name] = v
    entry: dict[str, Any] = {"source": name, "settings": settings}
    if (old or {}).get("secret_env"):
        entry["secret_env"] = old["secret_env"]
    _shared(text, old, entry, errors)
    return _checked(name, entry, errors), entered


def read_source(name: str, typed: Any, old: Mapping[str, Any] | None,
                has_saved: bool) -> tuple[dict, dict[str, str] | None]:
    """The entry and the credential that the typed inputs spell, or Refused
    naming each input to fix. None for the credential deletes a saved one."""
    text, errors = _texts(typed)
    entered: dict[str, str] = {}
    # a login typed in the address is a credential like any other
    address, login = src.split_login(text.get("address", "").strip())
    if not address:
        errors.setdefault("address", "Fill this in.")
    elif old is None or address != old["address"]:
        try:
            address = _address(name, address)
        except ValueError as e:
            errors.setdefault("address", str(e))
    if login is not None:
        try:
            src.clean_login(name, login)
        except ValueError:
            errors.setdefault("address", "An address can't have that before the @.")
    entry: dict[str, Any] = {"source": name, "address": address}
    if name == "phpipam":
        entry["app_id"] = text.get("app_id", "").strip()
        if not re.fullmatch(r"[\w.-]+", entry["app_id"]) and (
                old is None or entry["app_id"] != old.get("app_id")):
            errors.setdefault("app_id", "Enter the app ID, such as patchbay."
                              if entry["app_id"] else "Fill this in.")
    if name == "unifi" and (site := text.get("site", "").strip()):
        entry["site"] = site
        try:
            src.check_site(site)
        except ValueError:
            errors.setdefault("site", "Enter the site's ID, such as default, not its name.")
    _shared(text, old, entry, errors)
    if name == "omada":
        site = text.get("site", "").strip()
        if site:
            entry["site"] = site
            try:
                src.check_site_text(site)
            except ValueError as e:
                errors.setdefault("site", str(e))
    for part in PARTS[name]:
        if text.get(part, ""):
            try:
                value = _secret(name, part, text[part])
                if value:
                    entered[part] = value
            except ValueError as e:
                errors.setdefault(part, str(e))
    if name == "oxidized":
        if "password" in entered and "user" not in entered:
            errors.setdefault("user", "Fill this in.")
        elif entered:
            login = ":".join(quote(entered.get(p, ""), safe="") for p in ("user", "password"))
        entered = {}
    if login is not None:
        entered[LOGIN] = login
    if text.get("no_login") == "on" and name == "oxidized":
        if entered:
            errors.setdefault("user", "Either enter these, or select to delete the saved ones.")
        entered = None
    elif not has_saved:
        errors |= {p: "Fill this in." for p in src.missing_parts(name, entered) if p not in errors}
    return _checked(name, entry, errors), entered


def needs_again(name: str) -> Refused:
    """Rule 5's refusal, beside each part to enter."""
    if name not in SOURCES:
        return Refused(
            "Enter the credential again. You changed a setting that it was saved with, or how "
            "patchbay checks the server, or patchbay can't read the saved one.",
            {OWN + p: AGAIN_PLUGIN for p in src.plugin_secrets(name)})
    return Refused(
        "Enter the credential again. You changed where patchbay sends it or how it checks the "
        "server, or patchbay can't read the saved one.",
        {p: AGAIN for p in PARTS[name]})


def with_the_rest(doc: Mapping[str, Any], name: str, typed: Mapping[str, str]) -> dict[str, str]:
    """`typed` from a form that shows only some of a source's inputs, setup's
    for one, with the others as they are saved, so that they stay."""
    entry = _find(doc, name)
    return {**(_inputs(entry) if entry else {}), **typed}


# --- the edits ------------------------------------------------------------------------

def _saved_parts(vault: Vault, entry: Mapping[str, Any] | None,
                 saved: Mapping[str, tuple[str, str]]) -> Iterable[str]:
    """The names of the secrets that a plugin has saved. A plugin's new version
    can declare one that isn't."""
    if entry is None or entry["source"] not in saved:
        return ()
    try:
        return vault.open(src.target(entry), saved[entry["source"]][0])
    except KeyProblem:      # merge_credentials asks for every one
        return src.plugin_secrets(entry["source"])


def save(doc: Mapping[str, Any], saved: Mapping[str, tuple[str, str]], name: str, rid: str,
         typed: Any, vault: Vault, managed: Iterable[str] = (),
         ) -> tuple[dict[str, Any], dict[str, dict | None]]:
    """For settings_store.change_sources: add or change a source. Without an
    `rid` it adds one, which never replaces the one that is there. A source
    that the stack manages takes no new entry: it is the engine's."""
    if not rid:
        if name in managed:
            raise Refused(f"{stack_runs(name)} Nothing was saved.")
        if _find(doc, name) is not None:
            raise Refused(f"{one_only(name)} Nothing was saved.")
    old = _check_id(doc, saved, name, rid)
    where = _list(name, doc)
    entry, entered = (read_source(name, typed, old, name in saved) if where == "sources" else
                      read_plugin(name, typed, old, _saved_parts(vault, old, saved)))
    entries = [e for e in doc.get(where, ()) if e["source"] != name]
    at = doc[where].index(old) if old else len(entries)
    entries.insert(at, entry)
    # {} is "nothing typed"; a source without a credential to keep needs none
    return {**doc, where: entries}, {} if entered == {} else {name: entered}


def remove(doc: Mapping[str, Any], saved: Mapping[str, tuple[str, str]], name: str,
           rid: str) -> tuple[dict[str, Any], dict]:
    """For settings_store.change_sources: remove a source and its credential."""
    if _check_id(doc, saved, name, rid) is None:
        raise Refused(f"{src.title(name)} is already deleted.", stale=True)
    where = _list(name, doc)
    return {**doc, where: [e for e in doc[where] if e["source"] != name]}, {}


def candidate(stored: store.Stored, env: Mapping[str, str], name: str, rid: str, typed: Any,
              settings: Settings) -> dict[str, Any]:
    """The fields of Settings for a test of what is typed, saved or not. It
    goes through the same checks as a save, so a test can't send a saved
    credential anywhere that a poll doesn't. Writes nothing."""
    if name in SOURCES and "sources" not in stored.doc and src.from_env(env)[0]:
        raise store.SourcesLocked("Data sources are in your env file.")
    old = {"sources": [], **stored.doc}
    vault = Vault(env)
    new, entered = save(old, stored.credentials, name, rid, typed, vault)
    entry = _find(new, name)
    merged, again = store.merge_credentials(vault, stored.credentials, store.source_entries(old),
                                            store.source_entries(new), entered)
    if name in merged or name in again:
        credential = merged.get(name) or again.get(name) or {}
    elif name in stored.credentials:
        try:
            credential = vault.open(src.target(entry), stored.credentials[name][0])
        except KeyProblem:
            raise store.NeedsCredential(name) from None
    else:
        credential = {}
    verify = {k: v for k, v in settings.source_verify.items() if k != name}
    if "verify_certificate" in entry:
        verify[name] = entry["verify_certificate"]
    if name not in SOURCES:
        values, _ = declared.resolve(src.plugin_fields(name), entry["settings"], credential)
        return {"plugins": {name: values}, "source_verify": verify}
    return {**src.fields(entry, credential), "source_verify": verify}


# --- the page ---------------------------------------------------------------------------

POLL_ERROR_MAX = 140        # characters of a failed poll's error on Settings


def failed_polls(conn: sqlite3.Connection, settings: Settings,
                 plugins: Iterable[str] = ()) -> dict[str, str]:
    """The sources that the last poll said failed, each with what it said, in
    a few words and without a credential: the line is hidden when poll.py
    writes it, and hidden again here for the source's own secrets. Empty for
    a record that can't be read, or before the first poll. A plugin named in
    `plugins` is listed with no text: its line can hold anything, and
    only its failed state is shown."""
    try:
        lines = json.loads(db.get_state(conn, "last_poll") or "{}").get("lines") or []
    except (ValueError, AttributeError, sqlite3.Error):
        return {}
    out: dict[str, str] = {}
    for line in lines:
        if not isinstance(line, str) or not line.startswith("[fail] "):
            continue
        name, _, why = line[len("[fail] "):].partition(": ")
        if name in plugins and name not in SOURCES:
            out[name] = ""
        elif name in SOURCES:
            text = " ".join(src.hide(why, settings, name).split())
            out[name] = text if len(text) <= POLL_ERROR_MAX else text[:POLL_ERROR_MAX - 1] + "…"
    return out


def last_poll(name: str, fresh: Mapping[str, Any], failed: Mapping[str, str],
              waits: config_backup.Waiting | None = None) -> dict[str, Any]:
    """What a source's last poll came to, for its row: `state` is "ok",
    "failed", "never", or for the config backup engine "waiting" (#672).
    `ago` is how long since the last success, which a failed poll keeps, so
    the row says how old the data is."""
    f = fresh.get(name)
    ago = None if f is None or f.age_minutes is None else attention.human_age(f.age_minutes)
    if waits and name == "oxidized" and waits.broken:
        return {"state": "broken", "ago": ago, "error": "", "text": waits.text}
    if name in failed:
        return {"state": "failed", "ago": ago, "error": failed[name]}
    if waits and name == "oxidized":
        return {"state": "waiting", "ago": ago, "error": "", "text": waits.text,
                "login": waits.login}
    return {"state": "never" if ago is None else "ok", "ago": ago, "error": ""}


def check_text(verify: bool | str | None, default: bool | str) -> str:
    what = default if verify is None else verify
    text = "on" if what is True else "off" if what is False else f"with {what}"
    return f"{text} (default)" if verify is None else text


def _plugin_inputs(fields: Iterable[declared.Field],
                   settings: Mapping[str, Any]) -> dict[str, str]:
    """What a plugin's own inputs start with. A value that this version of it
    doesn't take starts empty, and a secret always does."""
    out = {}
    for f in fields:
        if isinstance(f, declared.Secret):
            continue
        try:
            v = declared.current(f, settings)
        except ValueError:
            v = ""
        out[OWN + f.name] = ("on" if v else "") if isinstance(f, declared.Switch) else v
    return out


def _inputs(entry: Mapping[str, Any]) -> dict[str, str]:
    """What an editor starts with. Never any part of a credential."""
    verify = entry.get("verify_certificate")
    own = ({"address": entry["address"], "app_id": entry.get("app_id", ""),
            "site": entry.get("site", "")}
           if "settings" not in entry else
           _plugin_inputs(src.plugin_fields(entry["source"]) or (), entry["settings"]))
    return {**own, "verify": "" if verify is None else "on" if verify is True
            else "off" if verify is False else "file",
            "ca_file": verify if isinstance(verify, str) else "", "note": entry.get("note", "")}


def _as_saved(row: dict[str, Any], polled: Mapping[str, str]) -> None:
    """A row whose settings changed after the last poll that read it: that
    poll's answer says nothing about them (#700)."""
    row["read_as_saved"] = polled.get(row["name"], row["id"]) == row["id"]
    if not row["read_as_saved"] and row["poll"]:
        row["poll"] = {"state": "waiting", "text": "no poll since you changed it"}


def _plugin_rows(conn: sqlite3.Connection, stored: store.Stored, doc: Mapping[str, Any],
                 settings: Settings, failed: Mapping[str, str]) -> list[dict[str, Any]]:
    """The plugins that someone set up, for the same table as the built-in
    sources. One that isn't installed anymore stays, marked as not in use."""
    known, fresh, rows = source_kinds.read(conn), attention.source_freshness(conn, settings), []
    for e in doc.get("plugins", ()):
        name, fields = e["source"], src.plugin_fields(e["source"])
        saved = name in stored.credentials
        used = {f.name: f for f in fields or ()}
        shown = [(used.get(k), k, v) for k, v in e["settings"].items() if v != ""]
        state = ("unused" if not fields else "unreadable" if name in settings.unusable else
                 "missing" if name in settings.incomplete else
                 "saved" if saved and src.plugin_secrets(name) else "none")
        mine = settings.plugins.get(name)
        rows.append({
            "name": name, "plugin": True, "title": src.title(name) if fields else known.title(name),
            "id": source_id(e, stored.credentials), "state": state, "saved": saved,
            "address": ", ".join(v for f, _, v in shown if isinstance(f, declared.Address)),
            # all of them for one that isn't in use, to see what Delete removes
            "others": [f"{f.label if f else k}: {declared.show(f, v)}" for f, k, v in shown
                       if (f or not fields) and not isinstance(f, declared.Address)],
            "unused": [k for f, k, _ in shown if not f] if fields else [],
            # why none of them is in use
            "idle": "" if fields else "none" if fields == () else
                    "built in" if name in SOURCES else "gone",
            "why": settings.incomplete.get(name, ""),
            # the secrets that have a saved value, for the editor to say so
            "parts": [OWN + p for p in src.plugin_secrets(name)
                      if saved and (mine is None or mine.values.get(p))],
            "check": check_text(e.get("verify_certificate"), settings.tls_verify),
            "unchecked": settings.source_verify.get(name, settings.tls_verify) is False,
            "note": e.get("note", ""), "text": store.describe(
                "plugins", {k: v for k, v in e.items() if k != "note"}),
            "editable": bool(fields), "inputs": _inputs(e),
            "poll": last_poll(name, fresh, failed) if fields and state != "unreadable" else None})
    return rows


def _plugin_kinds(here: Iterable[str]) -> list[dict[str, Any]]:
    """What the form needs of each installed plugin that declares settings."""
    return [{"name": n, "title": src.title(n), "plugin": True, "hint": f"The plugin {n}.",
             "kind": source_kinds.kind_of(all_collectors()[n]), "here": n in here, "tests": tests_itself(n),
             "fields": [{"name": f.name, "label": f.label, "help": f.help,
                         "kind": type(f).__name__, "required": getattr(f, "required", True),
                         "example": getattr(f, "example", ""),
                         "options": list(getattr(f, "options", {}).items())} for f in fields],
             "blank": {"verify": "", **_plugin_inputs(fields, {})}}
            for n in sorted(all_collectors()) if (fields := src.plugin_fields(n))]


def controller_saved_as(stored: store.Stored) -> str:
    """The source_id of setup's controller, "" when it isn't saved."""
    return saved_as(stored).get(SETUP_SOURCE, "")


def controller_saved(rows: Iterable[Mapping[str, Any]]) -> bool:
    """Whether setup's controller is saved, read or not, from page()'s `rows`."""
    return any(r["name"] == SETUP_SOURCE for r in rows)


def controller_read(rows: Iterable[Mapping[str, Any]]) -> bool:
    """Whether patchbay has read setup's controller, from page()'s `rows`."""
    return any(r["name"] == SETUP_SOURCE and r["read_as_saved"]
               and (r["poll"] or {}).get("state") == "ok" for r in rows)


def _plain_error(name: str, text: str) -> str:
    """A poll's failure for setup: the controller's refusal, which is patchbay's
    own sentence, or the connection test's for an HTTP error, and otherwise where
    to find out more, not the library's own text."""
    from . import source_check
    from .collectors import unifi
    if unifi.is_refusal(text):
        return text
    code = re.search(r"(?:error|response) '(\d{3})\b", text)
    if not code:
        return "Select Test connection to see why."
    try:
        status = int(code[1])
    except ValueError:
        return "Select Test connection to see why."
    e = httpx.HTTPStatusError("", request=httpx.Request("GET", "http://source"),
                              response=httpx.Response(status))
    return source_check.explain(name, e, SOURCES[name].title)


def controller(view: Mapping[str, Any], lines: Iterable[str],
               unread: tuple[str, str] | None = None) -> dict[str, Any]:
    """The controller for setup's screen (#687), from page()'s `view`: `row`, None
    before the first save, `state` ("ok", "failed", or "never", for the settings
    that are saved now), and `read`, what the last poll got from it. `lines`: the
    last poll's (stack_health.poll_lines). `unread`: wizard.State's."""
    row = next((r for r in view["rows"] if r["name"] == SETUP_SOURCE), None)
    poll = (row or {}).get("poll") or {}
    state, error = poll.get("state", ""), poll.get("error", "")
    if state and not row["read_as_saved"]:
        state = "never"
    if state == "failed":
        # the whole line: `error` is cut for the table on Settings
        error = _plain_error(SETUP_SOURCE, next(
            (" ".join(l.split()[2:]) for l in lines if l.startswith(f"[fail] {SETUP_SOURCE}: ")),
            error))
    elif state == "never" and unread and unread[0] == row["id"]:
        state, error = "unread", unread[1]
    said = next((l.partition(": ")[2] for l in lines
                 if l.startswith("[ok] ") and l.split(None, 1)[1].startswith(f"{SETUP_SOURCE}: ")), "")
    # the MAC table's size says nothing to someone who hasn't seen patchbay yet
    read = [p for p in said.split(", ") if p and not p.endswith(" fdb")]
    counts = [p for p in read if p[0].isdigit()]
    return {"row": row, "title": SOURCES[SETUP_SOURCE].title, "example": EXAMPLES[SETUP_SOURCE],
            "parts": PARTS[SETUP_SOURCE], "state": state, "ago": poll.get("ago"), "error": error, "read": ", ".join(read),
            "nothing": bool(counts) and all(p.startswith("0 ") for p in counts),
            "editable": view["editable"], "held": view["held"]}


# what each kind of source adds, for someone who hasn't seen patchbay's pages yet (#679)
ROLES = (
    (source_kinds.FIREWALL, "Firewall",
     "Adds its interfaces, gateways, and DHCP leases, so that devices get names and the map "
     "shows your internet connection."),
    (source_kinds.CONTROLLER, "Wireless controller",
     "Adds your access points and the clients on them."),
    (source_kinds.HYPERVISOR, "Hypervisor",
     "Adds your hosts, their virtual machines, and the switch ports that they use."),
    (source_kinds.IPAM, "IP address management",
     "Adds your documented subnets and addresses, and shows where the network differs."),
    (source_kinds.DHCP_DNS, "DHCP or DNS server", "Adds names and addresses."),
    (source_kinds.CABLE, "Gear that works as a cable",
     "Adds what your switches can't see between two ports, such as powerline adapters."),
    (source_kinds.MONITORING, "Monitoring or config backup", "Adds what it already collects."),
    (source_kinds.OTHER, "Other", "From the plugins that you installed."),
)


def offers(kinds: Iterable[Mapping[str, Any]], stack_monitor: bool = True) -> list[dict[str, Any]]:
    """What setup offers to add, by what it is: each role with the products
    that patchbay supports and that aren't set up yet (#679). When the stack
    runs no monitoring engine, the map comes from your LibreNMS, so its role
    leads (#727)."""
    left = [k for k in kinds if not k["here"]]
    found = [{"title": title, "adds": adds, "kinds": mine} for kind, title, adds in ROLES
             if (mine := [k for k in left if k["kind"] == kind])]
    if not stack_monitor:
        for offer in found:
            if any(k["name"] == "librenms" for k in offer["kinds"]):
                offer["adds"] = "Your LibreNMS gives patchbay your switches, ports, and links. Start here."
                found.remove(offer)
                found.insert(0, offer)
                break
    return found


def _go_on(without: tuple[str, ...], run: set[str], env: Mapping[str, str]) -> str:
    """The button that takes the sources over without `without`. An engine
    that patchbay runs isn't one that you go on without (#657)."""
    stuck = src.from_env(env)[2]
    dropped = [n for n in without if n not in run or n in stuck]
    if dropped:
        return f"Go on without {src.titles(dropped)}"
    return f"Go on with the managed {'engine' if len(without) == 1 else 'engines'}"


def page(conn: sqlite3.Connection, stored: store.Stored, doc: Mapping[str, Any],
         env: Mapping[str, str], settings: Settings, blocked: bool) -> dict[str, Any]:
    """The Data sources section. `held` says why the built-in sources are
    still in the env file although someone may edit them. With none there to
    move, adding the first one here makes them the database's. A plugin's
    settings are always in the database, so `plugins_editable` doesn't wait
    for what keeps the others there."""
    owned = "sources" in stored.doc
    entries = stored.doc["sources"] if owned else doc.get("sources", src.from_env(env)[0])
    in_env = {} if owned else src.credentials_for(env, entries)
    rows = []
    for e in entries:
        name = e["source"]
        ready = src.complete(name, vars(settings))
        state = ("unreadable" if name in settings.unusable else
                 "missing" if not ready else
                 "saved" if name in stored.credentials or in_env.get(name) else "none")
        rows.append({"name": name, "title": SOURCES[name].title, "id": source_id(
            e, stored.credentials), "address": e["address"], "app_id": e.get("app_id"),
            "site": e.get("site"),
            "state": state, "check": check_text(e.get("verify_certificate"), settings.tls_verify),
            "unchecked": settings.check_for(name) is False,
            "note": e.get("note", ""), "text": store.describe(
                "sources", {k: v for k, v in e.items() if k != "note"}),
            "saved": name in stored.credentials, "inputs": _inputs(e)})
    allowed = src.editable(env) and not blocked
    run = {m.source for m in settings.managed if m.state == "polled"}
    stuck = None if owned or not allowed else store.why_not_moved(conn, env, run)
    held = stuck or (store.Held("They move with the next poll.")
                     if entries and allowed and not owned else None)
    editable = allowed and not held
    # saving anything moves sources that can move, so a plugin waits for those
    # ... and for a key file that is missing: a new one would move them too
    lost_key, gone = None, False
    if stuck and store.yet_to_move(conn, env):
        sealed, vault = holds_sealed(conn), Vault(env)
        try:
            vault.check(creatable=not sealed)
        except KeyProblem as e:
            lost_key, gone = str(e), sealed and not vault.exists()
    plugins_editable = editable or bool(stuck and not lost_key)
    # polled from the env file, but not an entry that `rows` can show. `held`
    # gives the reason to someone who may edit them.
    unlisted = {} if owned or held or blocked or "sources" in doc else {
        SOURCES[n].title: why for n, why in src.from_env(env)[2].items()
        if src.complete(n, vars(settings))}
    # a managed engine holds its source's place, also while it starts (#755), so the page
    # offers no second one
    stacks = run | {m.source for m in settings.managed if m.starting}
    here = {r["name"] for r in rows} | stacks
    found = found_plugins()
    fresh = attention.source_freshness(conn, settings)
    failed = failed_polls(conn, settings, set(all_collectors()) - set(SOURCES))
    # the last poll found the engine waiting, and it still is (#672)
    polled = db.polled_as(conn)
    waits = (config_backup.waiting(conn, env, settings)
             if "oxidized" in db.waiting_sources(conn) or "oxidized" in failed else None)
    if waits and not waits.broken and "oxidized" in failed:
        waits = None            # a failure that waiting doesn't explain
    for r in rows:
        r["editable"] = r["deletable"] = editable
        r["poll"] = last_poll(r["name"], fresh, failed, waits) if r["state"] in ("saved", "none") else None
        _as_saved(r, polled)
    plugin_rows = _plugin_rows(conn, stored, doc, settings, failed)
    for r in plugin_rows:
        r["editable"] = plugins_editable and r["editable"]
        r["deletable"] = editable or bool(stuck)
        _as_saved(r, polled)
    rows += plugin_rows
    rows.sort(key=lambda r: r["title"].lower())
    here |= {r["name"] for r in rows}
    # every plugin that is installed, whether or not it can be set up here. Their
    # own checks and messages are not trusted: a check that raises shows its
    # class only, and a load error does too.
    unusable = {**settings.unusable, **settings.incomplete}
    plugs = []
    for p in sorted(found, key=lambda p: p["name"]):
        n, error, configured = p["collector"], p["error"], False
        if n:
            configured, e = check_configured(n, all_collectors()[n], settings)
            configured = configured or n in unusable
            if e is not None:
                error = f"not configured: {type(e).__name__} (the server log has more)"
        plugs.append({"name": p["name"], "target": p["target"], "error": error,
                      "title": title_of(all_collectors()[n]) if n else None,
                      "failed_check": bool(error) and bool(n),
                      "configured": configured, "declares": bool(n and src.plugin_fields(n)),
                      "here": n in here,
                      "poll": last_poll(n, fresh, failed) if configured else None})
    kinds = ([{"name": n, "title": s.title, "parts": PARTS[n], "example": EXAMPLES[n],
               "hint": HINTS[n], "link": HINT_LINKS.get(n), "kind": source_kinds.kind_of(all_collectors().get(n)), "here": n in here,
               "blank": {"verify": ""}, "tests": True}
              for n, s in SOURCES.items()] if editable else []) + (
        _plugin_kinds(here) if plugins_editable else [])
    # what the form says instead of its fields, for a type that is set up
    by_name = {r["name"]: r for r in rows}
    for k in kinds:
        if not k["here"]:
            continue
        name, row = k["name"], by_name.get(k["name"])
        if name in stacks:
            k["note"] = stack_runs(name)
        elif row and row["editable"]:
            k["note"] = one_only(name)
        else:       # a plugin's settings for a source that is now built in
            k["note"] = (f"This version of patchbay supports one {k['title']}. Delete the "
                         "settings that are saved for it, and then add it.")
    polls = {m.source: last_poll(m.source, fresh, failed, waits) for m in settings.managed
             if m.state == "polled"}
    return {
        "plugins": plugs,
        "skipped": plugin_install.skipped(),
        # not what the stack's own engines do, also while one of them is still starting
        "offers": offers((k for k in kinds if k["name"] not in {m.source for m in settings.managed}),
                         wizard.runs_monitor(settings)),
        "managed": [{"role": m.role, "title": m.title, "engine": SOURCES[m.source].title,
                     "address": m.address, "state": m.state, "why": m.why,
                     "typed": m.typed, "starting": m.starting, "poll": polls.get(m.source),
                     # what setup shows an engine for, which it otherwise leaves out (#679)
                     "trouble": not m.starting if m.state != "polled" else
                     polls[m.source]["state"] in ("failed", "broken")}
                    for m in settings.managed],
        "failed": sorted(failed),
        "rows": rows, "unlisted": unlisted, "owned": owned, "editable": editable,
        "open": src.open_to_all(env), "built_in": len(rows) > len(plugin_rows),
        "lost_key": lost_key, "delete_sealed": store.DELETE_SEALED if gone else "",
        "changeable": bool(kinds) or any(r["deletable"] for r in rows),
        "allowed": src.editable(env), "override": src.OVERRIDE,
        "held": held, "any_host": settings.allowed_hosts is None,
        "without": _go_on(held.without, run, env) if held and held.without else "",
        "kinds": kinds,
        "default_check": check_text(settings.tls_verify, True),
        "locked": {src.title(n): why for n, why in settings.unusable.items()},
        "locked_webhooks": locked_webhooks(conn, env),
    }
