"""The data sources on the Settings page: what each one's inputs are called,
what may be typed in them, and the edits (ADR-0005 rules 4 and 5).

A saved credential never reaches the page. Its inputs start empty, and an
empty one keeps what is saved. settings_store decides when that isn't enough
(`merge_credentials`); this module puts the refusal beside the right inputs.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Iterable, Mapping
from urllib.parse import quote

import httpx

from . import attention, db, managed as eng, settings_store as store, sources as src
from .collectors import all_collectors, log_plugin_error, plugins as found_plugins
from .source_kinds import title_of
from .config import Settings
from .settings_view import FIX, TEXT_MAX, Refused, _hash
from .sources import LOGIN, SOURCES
from .vault import KeyProblem, Vault, locked_webhooks

# each part of a credential: its label, and whether to hide what is typed
PARTS: dict[str, dict[str, tuple[str, bool]]] = {
    "librenms": {"token": ("API token", True)},
    "oxidized": {"user": ("User name (optional)", False), "password": ("Password (optional)", True)},
    "phpipam": {"token": ("API token, or app code", True)},
    "unifi": {"user": ("User name", False), "password": ("Password", True)},
    "opnsense": {"key": ("API key", True), "secret": ("API secret", True)},
    "pfsense": {"key": ("API key", True)},
    "vsphere": {"user": ("User name", False), "password": ("Password", True)},
}
EXAMPLES = {
    "librenms": "https://librenms.example.net", "oxidized": "http://oxidized.example.net:8888",
    "phpipam": "https://ipam.example.net/api", "unifi": "https://unifi.example.net:8443",
    "opnsense": "firewall.example.net", "pfsense": "firewall.example.net",
    "vsphere": "vcenter.example.net",
}
HINTS = {
    "librenms": "Create a read-only token in LibreNMS, under API settings.",
    "oxidized": "Oxidized has no sign-in of its own. If a proxy in front of it asks for one, "
                "enter it here.",
    "phpipam": "The address ends in /api. The app needs only read permission.",
    "unifi": "A local account on a self-hosted controller. A read-only one is enough.",
    "opnsense": "Use the key of a user with only the privileges that patchbay reads with.",
    "pfsense": "Needs the pfSense REST API package.",
    "vsphere": "A vCenter or an ESXi host. A read-only account is enough.",
}
URLS = ("librenms", "oxidized", "phpipam", "unifi")     # the rest take a bare name
AGAIN = "Enter this again. patchbay doesn't send a saved one to a new address, or without " \
        "the certificate check it was saved with."


def source_id(entry: Mapping[str, Any] | None,
              saved: Mapping[str, tuple[str, str]]) -> str:
    """Names a source as the page showed it. The credential's part in it is
    the random revision, so the id says nothing about the credential."""
    if entry is None:
        return ""
    return _hash("sources", sorted(entry.items()), saved.get(entry["source"], ("", ""))[1])


def _find(doc: Mapping[str, Any], name: str) -> dict | None:
    return next((e for e in doc.get("sources", ()) if e["source"] == name), None)


def _check_id(doc: Mapping[str, Any], saved: Mapping[str, tuple[str, str]],
              name: str, rid: str) -> dict | None:
    """The source's entry, or Refused if it isn't the one the page showed."""
    entry = _find(doc, name)
    if source_id(entry, saved) == rid:
        return entry
    title = SOURCES[name].title
    if entry is None:
        raise Refused(f"{title} was deleted after you opened the page.", stale=True)
    raise Refused(f"{title} was changed after you opened the page.", stale=True, now={
        "id": source_id(entry, saved), "text": store.describe("sources", entry)})


# --- what someone typed -------------------------------------------------------------

def _address(name: str, text: str) -> str:
    """A typed address, checked, or ValueError with a sentence."""
    example = f"such as {EXAMPLES[name]}"
    url = text
    if name in URLS and not re.match("https?://", text):
        raise ValueError(f"Start with http:// or https://, {example}.")
    if "://" not in text:
        url = f"https://{text}"
    elif name == "vsphere":
        raise ValueError(f"Enter only the name, {example}.")
    try:
        parsed = httpx.URL(url)
        src.check_address(text)
    except httpx.InvalidURL:
        raise ValueError(f"Enter an address, {example}.") from None
    except ValueError as e:
        raise ValueError(f"This {e}.") from None
    if parsed.scheme not in ("http", "https") or not parsed.host or re.search(r"[\s\\]", text):
        raise ValueError(f"Enter an address, {example}.")
    if "://" not in text and parsed.path not in ("", "/"):
        raise ValueError(f"Enter only the name, {example}.")
    return text


def _secret(name: str, part: str, text: str) -> str:
    """One typed part of a credential, or ValueError with a sentence."""
    if part in ("token", "key"):
        text = text.strip()     # sent in a header, where a pasted space or é can't go
        if not text.isascii():
            raise ValueError("This has a character that can't be part of it.")
    if not text.isprintable():
        raise ValueError("This has a control character in it.")
    return text


def read_source(name: str, typed: Any, old: Mapping[str, Any] | None,
                has_saved: bool) -> tuple[dict, dict[str, str] | None]:
    """The entry and the credential that the typed inputs spell, or Refused
    naming each input to fix. None for the credential deletes a saved one."""
    if not isinstance(typed, dict) or not all(isinstance(v, str) for v in typed.values()):
        raise Refused("Nothing was saved: the request isn't one this page sends.")
    text = {k: v if len(v) <= TEXT_MAX else "" for k, v in typed.items()}
    errors = {k: f"This is longer than {TEXT_MAX} characters." for k in typed
              if len(typed[k]) > TEXT_MAX}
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
    if not errors:
        try:
            return store._check_entry(store.SETTINGS["sources"], entry), entered
        except store.BadField as e:
            field = "ca_file" if e.field == "verify_certificate" else e.field
            errors = {field: f"This {e.why}."}
    raise Refused(FIX, errors)


def needs_again(name: str) -> Refused:
    """Rule 5's refusal, beside each part to enter."""
    return Refused(
        "Enter the credential again. You changed where patchbay sends it or how it checks the "
        "server, or patchbay can't read the saved one.",
        {p: AGAIN for p in PARTS[name]})


# --- the edits ------------------------------------------------------------------------

def save(doc: Mapping[str, Any], saved: Mapping[str, tuple[str, str]], name: str, rid: str,
         typed: Any, managed: Iterable[str] = ()) -> tuple[dict[str, Any], dict[str, dict | None]]:
    """For settings_store.change_sources: add or change a source. A source
    that the stack manages takes no new entry: it is the engine's."""
    old = _check_id(doc, saved, name, rid)
    if old is None and name in managed:
        raise Refused(f"{SOURCES[name].title} is managed by the stack file, so patchbay reads "
                      "its address and credential from the stack. Nothing was saved.")
    entry, entered = read_source(name, typed, old, name in saved)
    entries = [e for e in doc.get("sources", ()) if e["source"] != name]
    at = doc["sources"].index(old) if old else len(entries)
    entries.insert(at, entry)
    # {} is "nothing typed"; a source without a credential to keep needs none
    return {**doc, "sources": entries}, {} if entered == {} else {name: entered}


def remove(doc: Mapping[str, Any], saved: Mapping[str, tuple[str, str]], name: str,
           rid: str) -> tuple[dict[str, Any], dict]:
    """For settings_store.change_sources: remove a source and its credential."""
    if _check_id(doc, saved, name, rid) is None:
        raise Refused(f"{SOURCES[name].title} is already deleted.", stale=True)
    return {**doc, "sources": [e for e in doc["sources"] if e["source"] != name]}, {}


def candidate(stored: store.Stored, env: Mapping[str, str], name: str, rid: str, typed: Any,
              settings: Settings) -> dict[str, Any]:
    """The fields of Settings for a test of what is typed, saved or not. It
    goes through the same checks as a save, so a test can't send a saved
    credential anywhere that a poll doesn't. Writes nothing."""
    if "sources" not in stored.doc and src.from_env(env)[0]:
        raise store.SourcesLocked("Data sources are in your env file.")
    old = {"sources": [], **stored.doc}
    new, entered = save(old, stored.credentials, name, rid, typed)
    vault, entry = Vault(env), _find(new, name)
    merged, again = store.merge_credentials(vault, stored.credentials, old["sources"],
                                            new["sources"], entered)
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
    return {**src.fields(entry, credential), "source_verify": verify}


# --- the page ---------------------------------------------------------------------------

POLL_ERROR_MAX = 140        # characters of a failed poll's error on Settings


# plugins whose configured() failure is already in the log, so a page render
# doesn't log it again
_CHECK_LOGGED: set[str] = set()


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


def last_poll(name: str, fresh: Mapping[str, Any], failed: Mapping[str, str]) -> dict[str, Any]:
    """What a source's last poll came to, for its row: `state` is "ok",
    "failed", or "never". `ago` is how long since the last success, which a
    failed poll keeps, so the row says how old the data is."""
    f = fresh.get(name)
    ago = None if f is None or f.age_minutes is None else attention.human_age(f.age_minutes)
    if name in failed:
        return {"state": "failed", "ago": ago, "error": failed[name]}
    return {"state": "never" if ago is None else "ok", "ago": ago, "error": ""}


def check_text(verify: bool | str | None, default: bool | str) -> str:
    what = default if verify is None else verify
    text = "on" if what is True else "off" if what is False else f"with {what}"
    return f"{text} (default)" if verify is None else text


def _inputs(entry: Mapping[str, Any]) -> dict[str, str]:
    """What an editor starts with. Never any part of a credential."""
    verify = entry.get("verify_certificate")
    return {"address": entry["address"], "app_id": entry.get("app_id", ""),
            "verify": "" if verify is None else "on" if verify is True
            else "off" if verify is False else "file",
            "ca_file": verify if isinstance(verify, str) else "", "note": entry.get("note", "")}


def page(conn: sqlite3.Connection, stored: store.Stored, doc: Mapping[str, Any],
         env: Mapping[str, str], settings: Settings, blocked: bool) -> dict[str, Any]:
    """The Data sources section. `held` says why the sources are still in the
    env file although someone may edit them. With none there to move, adding
    the first one here makes them the database's."""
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
            "state": state, "check": check_text(e.get("verify_certificate"), settings.tls_verify),
            "unchecked": settings.check_for(name) is False,
            "note": e.get("note", ""), "text": store.describe(
                "sources", {k: v for k, v in e.items() if k != "note"}),
            "saved": name in stored.credentials, "inputs": _inputs(e)})
    rows.sort(key=lambda r: r["title"].lower())
    allowed = src.editable(env) and not blocked
    held = None if owned or not allowed else store.why_not_moved(conn, env) or (
        store.Held("They move with the next poll.") if entries else None)
    editable = allowed and not held
    # polled from the env file, but not an entry that `rows` can show. `held`
    # gives the reason to someone who may edit them.
    unlisted = {} if owned or held or blocked or "sources" in doc else {
        SOURCES[n].title: why for n, why in src.from_env(env)[2].items()
        if src.complete(n, vars(settings))}
    # a managed engine holds its source's place, so the page offers no second one
    here = {r["name"] for r in rows} | {m.source for m in settings.managed
                                           if m.state == "polled"}
    found = found_plugins()
    fresh = attention.source_freshness(conn, settings)
    failed = failed_polls(conn, settings, [p["collector"] for p in found if p["collector"]])
    for r in rows:
        r["poll"] = last_poll(r["name"], fresh, failed) if r["state"] in ("saved", "none") else None
    # third-party collectors configure themselves and have no SOURCES entry;
    # list them read-only. Their own checks and messages are not trusted:
    # a check that raises shows its class only, and a load error does too.
    unusable = getattr(settings, "unusable", {})
    plugs = []
    for p in sorted(found, key=lambda p: p["name"]):
        n, error, configured = p["collector"], p["error"], False
        if n:
            try:
                configured = bool(all_collectors()[n].configured(settings)) or n in unusable
            except Exception as e:
                error = f"not configured: {type(e).__name__} (the server log has more)"
                if p["name"] not in _CHECK_LOGGED:
                    _CHECK_LOGGED.add(p["name"])
                    log_plugin_error("collector plugin %r: configured() failed", p["name"], e)
        plugs.append({"name": p["name"], "target": p["target"], "error": error,
                      "title": title_of(all_collectors()[n]) if n else None,
                      "failed_check": bool(error) and bool(n),
                      "configured": configured,
                      "poll": last_poll(n, fresh, failed) if configured else None})
    return {
        "plugins": plugs,
        "managed": [{"role": m.role, "title": m.title, "engine": SOURCES[m.source].title,
                     "address": m.address, "state": m.state, "why": m.why,
                     "typed": m.typed,
                     "poll": last_poll(m.source, fresh, failed) if m.state == "polled" else None}
                    for m in settings.managed],
        "failed": sorted(failed),
        "rows": rows, "unlisted": unlisted, "owned": owned, "editable": editable, "open": src.open_to_all(env),
        "allowed": src.editable(env), "override": src.OVERRIDE,
        "held": held, "any_host": settings.allowed_hosts is None,
        "without": src.titles(held.without) if held and held.without else "",
        "kinds": [{"name": n, "title": s.title, "parts": PARTS[n], "example": EXAMPLES[n],
                   "hint": HINTS[n], "here": n in here} for n, s in SOURCES.items()],
        "default_check": check_text(settings.tls_verify, True),
        "locked": {SOURCES[n].title: why for n, why in settings.unusable.items()},
        "locked_webhooks": locked_webhooks(conn, env),
    }
