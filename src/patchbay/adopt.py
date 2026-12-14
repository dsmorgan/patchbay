"""Adopt devices from an existing install (#359, ADR-0007).

An install from before phase 4 has its devices in the engines: in the
monitoring engine (the one that the stack runs, or a LibreNMS that you run
yourself), and in a `router.db` that you wrote for the config backup engine.
Adoption moves them into patchbay's device list, so that the list outlives
the engines. It is an offer: an install that declines keeps working as it
does.

- **From the monitoring engine**, Settings lists the devices that the last
  poll stored and patchbay doesn't have. A review reads the engine's device
  list again through its API (one GET, the poll's own read) for the SNMP
  credentials, which the stored copy never holds. Devices that share a
  credential share one named credential. Where the engine doesn't return a
  secret, the review asks for it, once for each credential. Adoption writes
  nothing to the engine: the devices are there already. Toward a LibreNMS
  that you run yourself, patchbay only ever reads.
- **From a hand-written `router.db`**, Settings lists its devices and their
  models. patchbay reads the device list and the non-secret fields of the
  config beside it (the list's format, the user names), never a password:
  the review asks for each login's password, once for each user name. Once
  you confirm, patchbay saves the devices and logins, and config_backup
  keeps a copy of each hand-written file beside it and writes the engine's
  own in its place. Only that review parses router.db, from a signed-in
  session; a line it can't take is named by its number, never its cells.

A device that patchbay has already, by name (case ignored, with or without
the domain) or by address, is never added again.

Nothing here writes a file or sends anything but that one GET; the routes in
web.py save through settings_store.change_devices, and config_backup writes
the engine's folder. No secret reaches a page, a log, or an error: a review
says only whether the engine gave one, and the plan's id names no secret.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

import httpx

from . import config_backup, limits, settings_store as store, sources
from .dns_fallback import name_key
from .settings_view import TEXT_MAX, Refused
from .vault import KeyProblem, Vault

API = "/api/v0/devices"
TIMEOUT_S = 60
STALE = ("What there is to adopt changed since you opened the review. Nothing was saved. "
         "Go back to Settings, and review it again.")


class Unreadable(Exception):
    """The engine's device list couldn't be read. The text names no secret."""


# --- matching ---------------------------------------------------------------------

def same_name(a: Any, b: Any) -> bool:
    """Whether two hostnames name one device: the same, case and a trailing
    dot ignored, or one is the other without its domain. Two names with
    different domains are different devices, and an address matches only
    itself."""
    a, b = name_key(a), name_key(b)
    if not a or not b:
        return False
    if a == b:
        return True
    if store.ipaddress_text(a) or store.ipaddress_text(b):
        return False
    return ("." not in a and a == b.split(".", 1)[0]) or ("." not in b and b == a.split(".", 1)[0])


def match(name: str, address: str | None, devices: Iterable[Mapping[str, Any]]
          ) -> Mapping[str, Any] | None:
    """The device in `devices` that `name` or `address` names, or None."""
    for d in devices:
        if same_name(d["name"], name) or (address and d.get("address") == address):
            return d
    return None


def _proposed(base: str, taken: set[str]) -> str:
    """A new name from `base`, with a number after it if one is taken: a
    credential's or a login's name, up to 64 letters, digits, spaces, dots,
    dashes, and underscores."""
    base = re.sub(r"[^A-Za-z0-9 ._-]", "", base).strip()[:56] or "adopted"
    name, n = base, 1
    while name.lower() in taken:
        n += 1
        name = f"{base} {n}"
    taken.add(name.lower())
    return name


def _one(form: Mapping[str, list[str]], key: str) -> str:
    v = form.get(key, [""])
    return v[0] if v else ""


def _plan_id(parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:16]


# --- the monitoring engine ---------------------------------------------------------

def monitor_managed(settings: Any) -> bool:
    """Whether the LibreNMS that patchbay polls is the engine that the stack
    runs (devices.managed; this module doesn't import devices.py, which only
    its writers may)."""
    return bool(settings.librenms_url and settings.librenms_token) and any(
        m.role == "monitor" and m.state == "polled" for m in getattr(settings, "managed", ()))


def stored_rows(conn: sqlite3.Connection) -> list[dict] | None:
    """The engine's devices as the last LibreNMS poll stored them, with every
    secret stripped (db.save_raw). None when no poll has stored a list."""
    row = conn.execute(
        "SELECT payload FROM raw_payloads WHERE source = 'librenms' AND endpoint = 'devices' "
        "ORDER BY fetched_at DESC, rowid DESC LIMIT 1").fetchone()
    if row is None:
        return None
    try:
        listed = json.loads(row[0])
    except ValueError:
        return None
    return [d for d in listed if isinstance(d, dict)] if isinstance(listed, list) else None


def read_engine(settings: Any) -> list[dict]:
    """The engine's device list, read now through its API, with the SNMP
    credentials that it returns to patchbay's token. Raises Unreadable. The
    answer stays in memory: never logged, stored, or shown."""
    base, token = (settings.librenms_url or "").rstrip("/"), settings.librenms_token
    if not base or not token:
        raise Unreadable("patchbay doesn't poll a monitoring engine, so there's nothing to "
                         "adopt from it.")
    try:
        with limits.page_client(settings, "librenms", TIMEOUT_S) as client:
            r = client.get(f"{base}{API}", headers={"X-Auth-Token": token})
    except httpx.HTTPError as e:
        raise Unreadable(f"The monitoring engine didn't answer: {type(e).__name__}.") from None
    except sources.BadCA as e:
        raise Unreadable(str(e)) from None
    try:
        body = r.json()
    except ValueError:
        body = None
    listed = body.get("devices") if r.status_code == 200 and isinstance(body, dict) else None
    if not isinstance(listed, list):
        raise Unreadable(f"The monitoring engine didn't list its devices (HTTP "
                         f"{r.status_code}).")
    return [d for d in listed if isinstance(d, dict)]


def _given(v: Any) -> bool:
    return isinstance(v, str) and bool(v) and v != "<stripped>"


def _address(row: Mapping[str, Any]) -> str | None:
    """The device's address: its IP override, else its hostname when that is
    an address, else the address that the engine resolved."""
    for k in ("overwrite_ip", "hostname", "ip"):
        v = row.get(k)
        if isinstance(v, str) and store.ipaddress_text(v.strip()):
            try:
                return store.check_entry("devices", {"name": "x", "address": v.strip()})["address"]
            except ValueError:
                continue
    return None


def credential(row: Mapping[str, Any]) -> tuple[dict | None, dict | None, str | None]:
    """A device's SNMP credential from the engine's row: its shape (an
    entry's fields without the name), its secret parts or None when the row
    lacks them or a protocol, and why it can't be adopted, or None."""
    if row.get("snmp_disable") in (1, True, "1"):
        return None, None, "the engine checks it by ping only, without SNMP"
    version = row.get("snmpver")
    if version == "v2c":
        community = row.get("community")
        return {"version": "v2c"}, ({"community": community} if _given(community) else None), None
    if version != "v3":
        return None, None, (f"it uses SNMP {version}, which patchbay doesn't add" if
                            isinstance(version, str) and version else
                            "the engine doesn't say which SNMP version it uses")
    level, user = row.get("authlevel"), row.get("authname")
    try:
        shape = {"version": "v3", "user": store._snmp_user(user), "level": level}
    except ValueError:
        return None, None, "the engine has no usable SNMP v3 user for it"
    if level not in store.SNMP_LEVELS:
        return None, None, "the engine has no SNMP v3 level for it"
    if level != "noAuthNoPriv" and row.get("authalgo") in store.SNMP_AUTH:
        shape["auth_protocol"] = row["authalgo"]
    if level == "authPriv" and row.get("cryptoalgo") in store.SNMP_PRIVACY:
        shape["privacy_protocol"] = row["cryptoalgo"]
    given = {"auth_password": row.get("authpass"), "privacy_password": row.get("cryptopass")}
    parts = store.snmp_parts(shape)
    complete = all(_given(given[p]) for p in parts) and not missing_protocols(shape)
    return shape, ({p: given[p] for p in parts} if complete else None), None


def missing_protocols(shape: Mapping[str, Any]) -> tuple[str, ...]:
    """The protocols that a v3 credential's level needs and the shape lacks."""
    if shape.get("version") != "v3":
        return ()
    want = {"authNoPriv": ("auth_protocol",),
            "authPriv": ("auth_protocol", "privacy_protocol")}.get(shape.get("level"), ())
    return tuple(p for p in want if p not in shape)


def snmp_text(shape: Mapping[str, Any]) -> str:
    """A credential's shape in words: never a secret."""
    return store.describe("snmp_credentials", {"name": "", **shape}).removeprefix(": ")


@dataclass
class Group:
    """The devices that share one SNMP credential in the engine. `secret` is
    None when the engine didn't return it; it never reaches a page."""
    shape: dict
    secret: dict | None = field(repr=False)
    devices: list[str] = field(default_factory=list)
    name: str = ""          # the name that the review proposes

    def needs(self) -> tuple[str, ...]:
        """The inputs that the review asks for: the protocols the engine
        didn't say, and the secret parts it didn't return."""
        if self.secret is not None:
            return ()
        full = {**self.shape, **{p: "x" for p in missing_protocols(self.shape)}}
        return missing_protocols(self.shape) + store.snmp_parts(full)


@dataclass
class EnginePlan:
    devices: list[dict] = field(default_factory=list)   # name, address, os, group
    groups: list[Group] = field(default_factory=list)
    matched: list[str] = field(default_factory=list)    # on patchbay's list already
    skipped: dict[str, str] = field(default_factory=dict)

    def id(self) -> str:
        return _plan_id([[[d["name"], d["address"], d["group"]] for d in self.devices],
                         [[g.shape, g.secret is not None, g.devices] for g in self.groups]])


def engine_plan(rows: Iterable[Mapping[str, Any]], doc: Mapping[str, Any],
                picked: Iterable[str] | None = None) -> EnginePlan:
    """What adopting the engine's devices (only those `picked`, by name)
    would add to patchbay's list. Devices that share a credential share a
    group; a device that patchbay has is matched, never added."""
    picked = None if picked is None else set(picked)
    plan, keys = EnginePlan(), {}
    have = list(doc.get("devices", ()))
    # in name order: the engine may list them in another order at the
    # confirmation, and the form names each group by its place
    for row in sorted(rows, key=lambda r: name_key(r.get("hostname"))):
        raw = row.get("hostname")
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            name = store.check_entry("devices", {"name": raw, "address": "192.0.2.1"})["name"]
        except ValueError:
            if picked is None or raw in picked:
                plan.skipped[raw[:200]] = "its name isn't a hostname or an address that patchbay takes"
            continue
        if picked is not None and name not in picked:
            continue
        address = _address(row)
        there = match(name, address, have)
        if there is not None:
            plan.matched.append(name)
            continue
        if address is None:
            plan.skipped[name] = "the engine has no address for it: add it under Devices"
            continue
        twin = match(name, address, plan.devices)
        if twin is not None:
            plan.skipped[name] = f"it has the name or the address of {twin['name']}, above"
            continue
        shape, secret, why = credential(row)
        if why:
            plan.skipped[name] = why
            continue
        key = json.dumps([shape, secret], sort_keys=True)
        if key not in keys:
            keys[key] = len(plan.groups)
            plan.groups.append(Group(shape, secret))
        plan.groups[keys[key]].devices.append(name)
        os_ = row.get("os")
        plan.devices.append({"name": name, "address": address, "group": keys[key],
                             "os": os_ if isinstance(os_, str) else ""})
    return plan


def propose(plan: EnginePlan, stored: store.Stored, vault: Vault) -> None:
    """Name each group: a credential that patchbay has, when it has the same
    shape and the same saved secret as the engine's, else a new name."""
    entries = stored.doc.get("snmp_credentials", ())
    taken = {e["name"].lower() for e in entries}
    for g in plan.groups:
        g.name = ""
        if g.secret is not None:
            for e in entries:
                if store._snmp_shape({**e, "name": ""}) == {"name": "", **g.shape}:
                    try:
                        if store.snmp_secret(vault, stored, e["name"]) == g.secret:
                            g.name = e["name"]
                            break
                    except KeyProblem:
                        continue
        if not g.name:
            base = "v2c" if g.shape["version"] == "v2c" else g.shape["user"]
            g.name = _proposed(f"adopted {base}", taken)


def _fits(shape: Mapping[str, Any], entry: Mapping[str, Any]) -> bool:
    return all(entry.get(k) == v for k, v in shape.items())


@dataclass
class Adoption:
    """A confirmed adoption: the edit for settings_store.change_devices, and
    the secrets to save with it. Neither shows in a repr."""
    edit: Callable[[dict[str, Any]], dict[str, Any]] = field(repr=False)
    snmp: dict[str, dict[str, str]] = field(default_factory=dict, repr=False)
    logins: dict[str, str] = field(default_factory=dict, repr=False)
    count: int = 0


def engine_apply(plan: EnginePlan, rows: list[dict], picked: list[str], stored: store.Stored,
                 vault: Vault, form: Mapping[str, list[str]]) -> Adoption:
    """The adoption that the review's form confirms, or Refused with what to
    fix. A group named like a credential that patchbay has uses it; one with
    a new name becomes a credential, with the engine's secret or the one
    typed."""
    if any(len(v) > TEXT_MAX for vals in form.values() for v in vals):
        raise Refused(f"Nothing was saved: an input is longer than {TEXT_MAX} characters.")
    doc = stored.doc
    existing = {e["name"]: e for e in doc.get("snmp_credentials", ())}
    errors: dict[str, str] = {}
    names: dict[int, str] = {}
    new: list[dict] = []
    secrets: dict[str, dict[str, str]] = {}
    for i, g in enumerate(plan.groups):
        label = f"Credential {i + 1}"
        try:
            name = store._snmp_name(_one(form, f"name.{i}").strip())
        except ValueError as e:
            errors[label] = f"the name {e}."
            continue
        if name in names.values():
            errors[label] = "another credential above has this name: the engine's differ."
            continue
        if name in existing:
            e = existing[name]
            if not _fits(g.shape, e):
                errors[label] = (f"{name} is {snmp_text(e)}, which isn't what the engine has for "
                                 "these devices. Pick a new name.")
                continue
            if store.snmp_parts(e) and name not in stored.snmp_secrets:
                errors[label] = f"{name} has no saved secret. Pick a new name."
                continue
            if g.secret is not None:
                try:
                    same = store.snmp_secret(vault, stored, name) == g.secret
                except KeyProblem:
                    same = False
                if not same:
                    errors[label] = (f"the engine's secret for these devices isn't the one that "
                                     f"{name} has. Pick a new name to save the engine's.")
                    continue
            names[i] = name
            continue
        entry = {"name": name, **g.shape}
        for p in missing_protocols(g.shape):
            entry[p] = _one(form, f"{p}.{i}").strip()
        try:
            entry = store.check_entry("snmp_credentials", entry)
        except ValueError as e:
            errors[label] = f"this credential {e}."
            continue
        given = g.secret if g.secret is not None else {
            p: _one(form, f"{p}.{i}") for p in store.snmp_parts(entry)}
        try:
            secret = store.check_snmp_secret(entry, given)
        except store.BadField as e:
            whose = "the engine's " if g.secret is not None else ""
            errors[label] = f"{whose}{e.field.replace('_', ' ')} {e.why}."
            continue
        names[i] = name
        new.append(entry)
        secrets[name] = secret
    if errors:
        raise Refused("Nothing was saved. " + " ".join(f"{k}: {v}" for k, v in errors.items()),
                      errors)
    adding = [{"name": d["name"], "address": d["address"], "snmp": names[d["group"]]}
              for d in plan.devices]
    reused = {n for i, n in names.items() if n in existing}
    want = plan.id()

    def edit(doc: dict[str, Any]) -> dict[str, Any]:
        have = {e["name"] for e in doc.get("snmp_credentials", ())}
        if (engine_plan(rows, doc, picked).id() != want or not reused <= have
                or any(e["name"] in have for e in new)):
            raise store.DevicesRefused(STALE)
        return {**doc, "snmp_credentials": [*doc.get("snmp_credentials", []), *new],
                "devices": [*doc.get("devices", []), *adding]}

    return Adoption(edit, secrets, {}, len(adding))


# --- a hand-written router.db ---------------------------------------------------------

# where the engine's image has its folder, which patchbay mounts elsewhere
ENGINE_DIR = "/home/oxidized/.config/oxidized/"
ENGINE_REPO = ENGINE_DIR + "repo/configs.git"     # what patchbay's config keeps history in
# Oxidized's own defaults, for a list without a config beside it
DEFAULT_MAP = {"name": 0, "model": 1}
DEFAULT_MODEL = "junos"


# where libyaml, which reads the config for Oxidized, ends a line. Ruby's
# each_line ends lines at \n alone, and str.splitlines() at more breaks
# than libyaml: a reader that ends a line where libyaml doesn't, or doesn't
# end one where libyaml does, reads a piece of a line as a setting that
# Oxidized doesn't have, and the piece can be a password's
YAML_BREAK = re.compile("\r\n|[\r\n\x85\u2028\u2029]")
# what no value that config_fields keeps has in it: a control character, a
# line break, or half of a surrogate pair (from an escape). A tab stays: it
# is a tab-separated router.db's delimiter, and no reader ends a line at one
UNSAFE = re.compile("[\x00-\x08\x0a-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")
# a value that config_fields found and didn't keep: over more than one
# line, longer than LINE_MAX, or with a character that UNSAFE matches
REFUSED = ("refused", "")
NULL = ("null", "")     # a key with no value, or one that Psych reads as nil
# the escapes of a double-quoted YAML scalar that stand for one character
ESCAPES = {"0": "\x00", "a": "\x07", "b": "\x08", "t": "\t", "\t": "\t", "n": "\n",
           "v": "\x0b", "f": "\x0c", "r": "\r", "e": "\x1b", " ": " ", '"': '"', "/": "/",
           "\\": "\\", "N": "\x85", "_": "\xa0", "L": "\u2028", "P": "\u2029"}
HEX_ESCAPES = {"x": 2, "u": 4, "U": 8}


def _props(v: str) -> int:
    """Where a YAML value starts, past its anchor (`&a`) and tag (`!!str`)."""
    return re.match(r"(?:[&!]\S*(?:[ \t]+|$))*", v).end()


def _scalar(v: str) -> tuple[str, str]:
    """A YAML scalar as ("text" or "regexp", its value), for the few forms an
    Oxidized config uses: plain, quoted, `!!str`, and `!ruby/regexp`. A
    plain one that Psych reads as nil (`~`, `null`, nothing) is NULL."""
    kind, tagged, props = "text", False, False
    while (prop := re.match(r"([&!]\S*)[ \t]*", v)) and prop.end():
        if prop.group(1).startswith("!"):
            kind = "regexp" if prop.group(1) == "!ruby/regexp" else "text"
            tagged = True
        v, props = v[prop.end():], True
    if props and v.startswith("#"):
        v = ""                  # a comment after the anchor or tag: no value
    if v.startswith('"'):
        out, i = [], 1
        while i < len(v) and v[i] != '"':
            if v[i] == "\\" and i + 1 < len(v):
                c = v[i + 1]
                n, h = HEX_ESCAPES.get(c, 0), v[i + 2:i + 2 + HEX_ESCAPES.get(c, 0)]
                if n and len(h) == n and re.fullmatch(r"[0-9A-Fa-f]+", h):
                    out.append(chr(min(int(h, 16), 0x10FFFF)))
                    i += 2 + n
                    continue
                out.append(ESCAPES.get(c, "\\" + c))
                i += 2
                continue
            out.append(v[i])
            i += 1
        v = "".join(out)
    elif v.startswith("'"):
        end = re.match(r"'((?:[^']|'')*)'", v)
        v = end.group(1).replace("''", "'") if end else v[1:]
    else:
        comment = re.search(r"[ \t]#", v)
        v = (v[:comment.start()] if comment else v).strip(" \t")
        if not tagged and v in ("", "~", "null", "Null", "NULL"):
            return NULL
    if kind == "regexp" and len(v) >= 2 and v.startswith("/") and v.rfind("/") > 0:
        if v[v.rfind("/") + 1:]:
            return REFUSED      # a flag: x skips spaces and #, i matches either case
        v = v[1:v.rfind("/")]
    return kind, v


def _scan(s: str, depth: int, quote: str | None) -> tuple[int, str | None, int]:
    """Read s from inside a quoted or flow (`{...}`, `[...]`) value the way
    libyaml reads it, from the state the line before left: the nesting depth
    and the open quote after s, and where in s the value ends (-1 where it
    goes on past s)."""
    prev, i = "", 0
    while i < len(s):
        c = s[i]
        if quote:
            if quote == '"' and c == "\\":
                i += 2
                continue
            if c == quote:
                if quote == "'" and s[i + 1:i + 2] == "'":
                    i += 2
                    continue
                quote = None
                if depth <= 0:
                    return depth, None, i + 1
        elif c in "\"'" and prev in "{[,:":     # where a scalar starts ("" too)
            quote = c
        elif c in "{[":
            depth += 1
        elif c in "}]":
            depth -= 1
            if depth <= 0:
                return depth, None, i + 1
        elif c == "#" and (i == 0 or s[i - 1] in " \t"):
            break                               # a comment, to the end of the line
        if c not in " \t":
            prev = c
        i += 1
    return depth, quote, -1


def _open(value: str) -> tuple[int, str | None] | None:
    """The state that a quoted or flow value leaves open past its line, or
    None for one that ends on it and for any other value."""
    v = value[_props(value):]
    if v[:1] not in ('"', "'", "{", "["):
        return None
    depth, quote, end = _scan(v, 0, None)
    return None if end >= 0 else (depth, quote)


def _flow(value: str) -> bool:
    """Whether a value is a flow collection (`{...}`, `[...]`)."""
    return value[_props(value):][:1] in ("{", "[")


def _odd_in_flow(parts: list[str]) -> bool:
    """Whether a flow map's pair, as _split_flow splits it, has what libyaml
    may read otherwise: a tag, an anchor, or an alias; a quote inside a plain
    scalar; an escape in a quoted key; or a key that Psych reads as a Ruby
    symbol (`:name`, which _split_flow splits at its colon), or no key."""
    for n, token in enumerate(t.strip(" \t") for t in parts):
        quoted = token[:1] in ('"', "'")
        if token[:1] in ("!", "&", "*") or (not quoted and ('"' in token or "'" in token)):
            return True
        if n == 0 and ((not token and len(parts) > 1) or token.lstrip("\"'").startswith(":")
                       or (quoted and "\\" in token)):
            return True
    return False


def _odd_pair(raw: str) -> bool:
    """Whether a flow map's pair, unsplit, is one that _split_flow would
    split otherwise than libyaml: an explicit key (`? k`), or a plain key
    whose first colon has no blank after it, which libyaml reads as part of
    the key (`username:2` is the key "username:2", with no value)."""
    t = raw.strip(" \t")
    if t[:1] == "?":
        return True
    if t[:1] in ('"', "'"):
        return False
    c = t.find(":")
    return c >= 0 and t[c + 1:c + 2] not in ("", " ", "\t")


def _split_flow(s: str, sep: str, once: bool = False) -> list[str]:
    """s split at each `sep` outside quotes and nested `{}` and `[]`."""
    parts, depth, quote, start, prev, i = [], 0, None, 0, "", 0
    while i < len(s):
        c = s[i]
        if quote:
            if quote == '"' and c == "\\":
                i += 2
                continue
            if c == quote:
                if quote == "'" and s[i + 1:i + 2] == "'":
                    i += 2
                    continue
                quote = None
        elif c in "\"'" and prev in "{[,:":
            quote = c
        elif c in "{[":
            depth += 1
        elif c in "}]":
            depth -= 1
        elif c == sep and depth == 0 and not (once and len(parts)):
            parts.append(s[start:i])
            start = i + 1
        if c not in " \t":
            prev = c
        i += 1
    return [*parts, s[start:]]


def _key_value(body: str) -> tuple[str, str] | None:
    """A block mapping line's key and value, split where libyaml splits
    them: at the first `: ` (or `:` at the end) past the key's quotes. None
    for a line that isn't one, such as a scalar or a complex key."""
    if body[:1] in ('"', "'"):
        end = _scan(body, 0, None)[2]
        if end < 0:
            return None
        key, rest = body[1:end - 1], body[end:].lstrip(" \t")
        if not rest.startswith(":") or rest[1:2] not in ("", " ", "\t"):
            return None
        return key, rest[1:].strip(" \t")
    if body[:1] in "{[]},&*!|>%@`?#":
        return None
    m = re.search(r":(?=[ \t]|$)|[ \t]#", body)
    if m is None or m.group().endswith("#"):
        return None
    return body[:m.start()].rstrip(" \t"), body[m.end():].strip(" \t")


# the keys whose values config_fields never keeps: a password, an enable
# secret, a key, wherever they are in the config
SECRET_KEY = re.compile(r"pass|secret|enable|key|token|community|credential", re.I)
LINE_MAX = 1000         # a longer line of a config is no setting that adoption reads


ROOT = ""            # the path of the whole config: REFUSED there refuses all of it


def config_fields(text: str) -> dict[str, tuple[str, str]]:
    """The scalars of an Oxidized config by dotted path, such as
    `source.csv.delimiter`: a reader for its block mappings and one-line
    `{a: 1, b: 2}` maps, enough for the device list's format and the user
    names. The caller reads only the fields it names, never a password.

    It reads lines the way libyaml does for Oxidized: it ends them where
    libyaml ends them, and a quoted, flow, or block value that goes on past
    its line goes on here too, so that no piece of a value reads as a
    setting. It reads the first document only, as Oxidized does. Nothing is
    kept from under a key that looks like a secret's (a group's or a
    model's name is a name, not a key), from a list, from under a dotted
    key, or from a line that ends at a break other than \\n with a piece
    that looks like a secret's. What it can't read as libyaml would is
    REFUSED, and the caller refuses a config whose fields that it reads are:
    a value over more than one line, longer than LINE_MAX, with a character
    that UNSAFE matches, an alias, a list, a flow map with more after it, a
    key set twice, a merge (`<<`), a key that Psych reads as another (an
    escape in a quoted key, a Ruby symbol such as `:name`), a tag, an
    anchor, an alias, or a quote inside a plain scalar in a flow map, and at
    ROOT, a line that isn't a key of a block mapping, one less indented than
    the first, one that a hidden break hides, a flow collection that goes on
    past its line anywhere, and a byte order mark anywhere (libyaml skips one
    at the start of any line). A key with no value, or a plain one that
    Psych reads as nil, is NULL."""
    out: dict[str, tuple[str, str]] = {}
    twice: set[str] = set()     # the paths that a key set twice
    seen: set[str] = set()

    def keep(path: str, value: tuple[str, str]) -> None:
        out[path] = REFUSED if path in twice or UNSAFE.search(value[1]) else value

    stack: list[tuple[int, str, bool]] = []   # indent, key, and whether it is hidden
    under: int | None = None    # a deeper line belongs to the value above it
    under_path: str | None = None               # that value's path, where it is kept
    going: tuple[int, str | None] | None = None   # a quoted or flow value that goes on
    root: int | None = None     # the indent of the document's first line
    if "\ufeff" in text:
        out[ROOT] = REFUSED
        return out
    for physical in re.split("\r?\n", text):
        pieces = YAML_BREAK.split(physical)
        hide = len(pieces) > 1 and any(SECRET_KEY.search(p) for p in pieces)
        if hide:
            out[ROOT] = REFUSED     # what the line hides could be a setting
        for line in pieces:
            if going is not None:
                depth, quote, end = _scan(line, *going)
                going = None if end >= 0 else (depth, quote)
                continue
            body = line.strip(" \t")
            if not body or body.startswith("#"):
                continue
            if re.match(r"(---|\.\.\.)([ \t]|$)", line):    # a document's start or end
                if root is not None or line.startswith("..."):
                    return out                      # Oxidized reads the first one alone
                if line[3:].strip(" \t") and not line[3:].lstrip(" \t").startswith("#"):
                    out[ROOT] = REFUSED             # the document starts on this line
                    return out
                continue
            if root is None and body.startswith("%"):
                continue                            # a directive, before the document
            indent = len(line) - len(line.lstrip(" "))
            if under is not None and indent > under:
                if under_path is not None:
                    keep(under_path, REFUSED)       # its value goes on over this line
                continue
            under = under_path = None
            if root is None:
                root = indent
            elif indent < root:
                out[ROOT] = REFUSED
            while stack and stack[-1][0] >= indent:
                stack.pop()
            if stack and out.get(top := ".".join(k for _, k, _ in stack)) == NULL:
                # a key with a value under it after all: a mapping, read on,
                # or a list, which no setting that patchbay reads is
                if re.match(r"-(?:[ \t]|$)", body):
                    out[top] = REFUSED
                else:
                    del out[top]
            hidden = hide or any(h for _, _, h in stack)
            # a list's item: nothing in one is kept, but its lines are read,
            # so that a value in one ends where libyaml ends it
            dashes = re.match(r"(?:-(?:[ \t]+|$))+", body)
            if dashes:
                stack.append((indent, "-", True))
                hidden = True
                indent += dashes.end()
                body = body[dashes.end():]
            if not body:
                continue
            parent = ".".join(k for _, k, _ in stack)
            kv = _key_value(body)
            if kv is None or not kv[0]:
                # a value on a line of its own, a complex key's (`? k`, `: v`),
                # or a key with a tag or an anchor: kept nowhere, and it may
                # go on past its line
                rest = kv[1] if kv else body[re.match(r"(?:[?:](?:[ \t]+|$))*", body).end():]
                under, going = indent, _open(rest)
                if going is not None and _flow(rest):
                    out[ROOT] = REFUSED             # a flow over more than one line
                if not hidden:
                    keep(parent, REFUSED)
                continue
            key, value = kv
            path = f"{parent}.{key}" if parent else key
            named = parent in ("groups", "models")     # its keys are names
            # a key that Psych reads as another: one with an escape in quotes
            # ("n\x61me" is name), or a Ruby symbol (:name), which Oxidized
            # reads as the key name too
            odd = (body[:1] in ('"', "'") and "\\" in key) or key.startswith(":")
            if odd and not hidden:
                keep(parent, REFUSED)
            secret = (odd or hidden or "." in key or bool(UNSAFE.search(key))
                      or (not named and bool(SECRET_KEY.search(key))))
            if key == "<<" and not hidden:
                keep(parent, REFUSED)       # a merge: the mapping takes another's keys
            elif not secret:
                if path in seen:
                    twice.add(path)
                    keep(path, REFUSED)     # libyaml keeps the last value, whole
                seen.add(path)
            if not value or value.startswith("#"):
                if not secret and key != "<<":
                    keep(path, NULL)        # until a line under it gives it keys
                stack.append((indent, key, secret))
                continue
            under, going = indent, _open(value)
            if going is not None and _flow(value):
                out[ROOT] = REFUSED         # a flow over more than one line
            if secret or key == "<<":
                continue                    # a password stays where it is, unread
            under_path = path
            v = value[_props(value):]
            if going is not None or len(line) > LINE_MAX or v[:1] in ("|", ">", "*", "["):
                keep(path, REFUSED)
            elif v[:1] == "{":
                end = _scan(v, 0, None)[2]
                after = v[end:].strip(" \t")
                if after and not after.startswith("#"):
                    keep(path, REFUSED)
                    continue
                flow_named = path in ("groups", "models")
                raw = _split_flow(v[1:end - 1], ",")
                pairs = [_split_flow(pair, ":", once=True) for pair in raw]
                if any(map(_odd_pair, raw)) or any(_odd_in_flow(pair) for pair in pairs):
                    keep(path, REFUSED)
                    continue
                for k, *rest in pairs:
                    k, v2 = k.strip(" \t").strip("\"'"), "".join(rest).strip(" \t")
                    if (not k or "." in k or UNSAFE.search(k)
                            or (not flow_named and SECRET_KEY.search(k))):
                        continue
                    if not rest:
                        keep(f"{path}.{k}", NULL)   # a key with no value
                        continue
                    if k == "<<" or v2[_props(v2):][:1] in ("{", "[", "*", "|", ">"):
                        keep(path if k == "<<" else f"{path}.{k}", REFUSED)
                        continue
                    keep(f"{path}.{k}", _scalar(v2))
            else:
                keep(path, _scalar(value))
    return out


@dataclass
class ListFormat:
    """How the engine reads its router.db: the delimiter, the column of each
    field, the default model, and the user names (never a password)."""
    split: Callable[[str], list[str]]
    columns: dict[str, int]
    model: str
    users: dict[str, str]           # "" for the default, "group:<g>", "model:<m>"
    repo: str | None = None
    problem: str | None = None


def _int(v: tuple[str, str] | None) -> int | None:
    """A column's number. Not one with a leading zero: Psych reads 010 as
    octal, 8."""
    return int(v[1]) if v and re.fullmatch(r"0|[1-9][0-9]{0,3}", v[1]) else None


# what a one-character regexp can't be on its own: it would mean something else
REGEXP_SPECIAL = set(".^$*+?()[]{}|\\")
# the fields of a config that list_format reads, besides each group's and
# model's user name
READS = ("source.default", "source.csv.gpg", "source.csv.file", "source.csv.delimiter",
         "source.csv.map", "username", "model", "output.git.repo")


def _leaf(path: str) -> bool:
    """Whether list_format reads the field at path as a value of its own,
    so that one with no value can't stand for its default."""
    parts = path.split(".")
    return (path in READS or (parts[:3] == ["source", "csv", "map"] and len(parts) == 4)
            or (len(parts) == 3 and parts[0] in ("groups", "models") and parts[2] == "username"))


def _reads(path: str) -> bool:
    """Whether list_format reads the field at path, or one under it."""
    if path == ROOT:
        return True
    parts = path.split(".")
    if parts[0] in ("groups", "models"):
        return len(parts) < 3 or (len(parts) == 3 and parts[2] == "username")
    return path.startswith("source.csv.map.") or any(r == path or r.startswith(path + ".")
                                                      for r in READS)


def delimiter(kind: str, text: str) -> str | None:
    """The one character that a config's delimiter splits on, or None. Only
    a literal character, or one escaped character in a regexp (`/:/`,
    `/\\|/`, `/\\t/`), which is what Oxidized configs use: a pattern from a
    file that the engine can write never reaches the regexp engine.

    Not whitespace other than a tab, nor `~`: Ruby's split(" ") and split(nil)
    (YAML's ~, or no value) split at runs of whitespace, tabs included, and
    drop leading whitespace, so a cell would read as another column."""
    if kind == "regexp" and len(text) == 2 and text[0] == "\\":
        if text[1] == "t":
            return "\t"
        sep = None if text[1].isalnum() else text[1]
    elif len(text) != 1 or (kind == "regexp" and text in REGEXP_SPECIAL):
        return None
    else:
        sep = text
    if sep is None or sep == "~" or (sep.isspace() and sep != "\t"):
        return None
    return sep


def list_format(config: bytes | None) -> ListFormat:
    """The format of a hand-written router.db from the config beside it:
    Oxidized's defaults where there is none, or what a hand-written one says.
    Beside patchbay's own config, a hand-written list isn't read: the two
    disagree, and a password could land in the name's column."""
    if config is None:
        return ListFormat(lambda s: s.split(":"), dict(DEFAULT_MAP), DEFAULT_MODEL, {})
    fail = ListFormat(lambda s: [], {}, DEFAULT_MODEL, {})
    text = config.decode("utf-8", "replace")
    if text.split("\n", 1)[0] == config_backup.MARK:
        fail.problem = ("The engine's config is patchbay's, but its router.db is hand-written, so "
                        "the engine doesn't read the list the way it's written. Move router.db "
                        "out of the engine's folder, or put your config back beside it.")
        return fail
    f = config_fields(text)
    # a field that config_fields refused, and a value that a page shows,
    # such as the source, the file, and the repo: none has a control
    # character or a line break in it
    if any(_reads(p) and (v == REFUSED or UNSAFE.search(v[1])) for p, v in f.items()):
        fail.problem = ("patchbay can't read your config the way the engine does: a setting that "
                        "patchbay reads is on more than one line, in a flow map, list, or alias, "
                        f"set twice, over {LINE_MAX:,} characters long, or has a control "
                        "character in it, or the config has a form that YAML may read otherwise, "
                        "such as a flow map over more than one line, an escape in a quoted key, "
                        "or a byte order mark. Write those settings in block style, one to a "
                        "line.")
        return fail
    if any(v == NULL and _leaf(p) for p, v in f.items()):
        fail.problem = ("A setting that patchbay reads, such as the delimiter, is empty or null (~) "
                        "in your config, and the engine doesn't read that as the default. Give it "
                        "a value, or leave the line out.")
        return fail
    source = f.get("source.default", ("text", "csv"))[1]
    if source != "csv":
        fail.problem = (f"Your config has the engine read its devices from its {source[:40]} "
                        "source, not from router.db, so there are none to adopt here.")
        return fail
    if f.get("source.csv.gpg", ("text", "false"))[1].lower() in ("true", "yes", "on"):
        fail.problem = "Your router.db is encrypted with GPG, so patchbay can't read it."
        return fail
    file = f.get("source.csv.file", ("text", ENGINE_DIR + config_backup.LIST))[1]
    if file.replace("~/", "/home/oxidized/", 1) != ENGINE_DIR + config_backup.LIST:
        fail.problem = (f"Your config reads the devices from {file[:200]}, and patchbay adopts "
                        f"only from the router.db in the engine's folder.")
        return fail
    sep = delimiter(*f.get("source.csv.delimiter", ("regexp", ":")))
    if sep is None:
        fail.problem = ("patchbay reads a router.db whose delimiter is one character, such as : "
                        "or a tab, and your config's isn't.")
        return fail
    columns = {}
    for k in ("name", "ip", "model", "username", "group"):
        if (got := f.get(f"source.csv.map.{k}")) is None:
            continue
        if (n := _int(got)) is None:
            fail.problem = (f"The column that your config's map gives for {k} isn't a plain number, "
                            "such as 2, so patchbay can't tell which column the engine reads (it "
                            "reads a number with a leading 0 as octal).")
            return fail
        columns[k] = n
    if not any(p.startswith("source.csv.map.") for p in f):
        columns = dict(DEFAULT_MAP)
    if "name" not in columns:
        fail.problem = "Your config doesn't say which column of router.db has the name."
        return fail
    users = {"": f["username"][1]} if "username" in f else {}
    for path, (_, v) in f.items():
        parts = path.split(".")
        if len(parts) == 3 and parts[0] in ("groups", "models") and parts[2] == "username":
            users[f"{parts[0][:-1]}:{parts[1]}"] = v
    model = f.get("model", ("text", DEFAULT_MODEL))[1]
    repo = f.get("output.git.repo", (None, None))[1]
    return ListFormat(lambda s, d=sep: s.split(d), columns, model, users, repo)


def list_rows(data: bytes, fmt: ListFormat) -> list[dict]:
    """The device lines of router.db: line number, name, address, model, and
    user name, as the cells are. A password column is never read. Every cell
    is unchecked, so it may be anything, a password included: the plan
    shows only what passes its checks."""
    out = []
    # lines end at \n alone, as Ruby's each_line ends them for Oxidized
    # (config_repo._list): never at the other breaks that str.splitlines()
    # knows, such as \x0b, \x1c, or U+2028, or a piece of a password cell
    # would read as a device's name
    for n, raw in enumerate(data.decode("utf-8", "replace").split("\n"), 1):
        line = raw.removesuffix("\r")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        cells = fmt.split(line)

        def cell(k: str) -> str:
            i = fmt.columns.get(k)
            return cells[i].strip() if i is not None and i < len(cells) else ""
        model, group = cell("model") or fmt.model, cell("group")
        user = (cell("username") or fmt.users.get(f"group:{group}") or
                fmt.users.get(f"model:{model}") or fmt.users.get("", ""))
        out.append({"line": n, "name": cell("name"), "ip": cell("ip"), "model": model,
                    "user": user})
    return out


@dataclass
class BackupPlan:
    rows: list[dict] = field(default_factory=list)      # key, device, address, new, model, user, login
    logins: list[dict] = field(default_factory=list)    # user, devices, name
    # each line of router.db that adoption leaves out, and why: after it, the
    # engine no longer backs these up. Keyed by line number, never by a cell
    # that didn't pass a check
    skipped: dict[str, str] = field(default_factory=dict)
    files: list[str] = field(default_factory=list)      # the hand-written ones
    problem: str | None = None
    repo: str | None = None

    def id(self) -> str:
        return _plan_id([[[r[k] for k in ("key", "device", "address", "new", "model", "user")]
                          for r in self.rows], sorted(self.skipped), self.files])


def backup_plan(have: Mapping[str, bytes | None], doc: Mapping[str, Any],
                waiting: Iterable[Mapping[str, Any]] = ()) -> BackupPlan:
    """What adopting the devices of a hand-written router.db would add:
    devices that patchbay lacks, and a login for each user name. A device
    that the monitoring engine has and patchbay's list doesn't (`waiting`)
    waits for its adoption from the engine: from router.db it would get no
    SNMP credential, and a device is never edited."""
    plan = BackupPlan(files=[n for n, v in have.items()
                             if v is not None and v.split(b"\n", 1)[0] != config_backup.MARK.encode()])
    if config_backup.LIST not in plan.files:
        plan.problem = "The engine's router.db is patchbay's, so there is nothing to adopt."
        return plan
    fmt = list_format(have.get(config_backup.CONFIG))
    plan.repo = fmt.repo
    if fmt.problem:
        plan.problem = fmt.problem
        return plan
    have_devices, waiting = list(doc.get("devices", ())), list(waiting)
    uses = {e["device"]: e["login"] for e in doc.get("device_logins", ())}
    by_user: dict[str, int] = {}
    for r in list_rows(have[config_backup.LIST] or b"", fmt):
        line = f"line {r['line']}"
        try:
            name = store.check_entry("devices", {"name": r["name"], "address": "192.0.2.1"})["name"]
        except ValueError:
            plan.skipped[line] = "its name isn't a hostname or an address that patchbay takes"
            continue
        line = f"line {r['line']} ({name})"
        address = store.ipaddress_text(r["ip"]) or store.ipaddress_text(name)
        there = match(name, address, have_devices)
        if there is not None and there["name"] in uses:
            plan.skipped[line] = f"{there['name']} has the login {uses[there['name']]} already"
            continue
        if there is None:
            if match(name, address, waiting) is not None:
                plan.skipped[line] = ("the monitoring engine has it too: adopt it from there "
                                      "first, so that it keeps its SNMP credential")
                continue
            if address is None:
                plan.skipped[line] = ("router.db has no address for it: add it under Devices, "
                                      "then adopt it")
                continue
            try:
                address = store.check_entry("devices", {"name": name, "address": address})["address"]
            except ValueError:
                plan.skipped[line] = "its address isn't one that a device can have"
                continue
        device = there["name"] if there is not None else name
        where = there["address"] if there is not None else address
        if any(x["device"] == device or match(device, where, [{"name": x["device"],
                                                               "address": x["address"]}])
               for x in plan.rows):
            plan.skipped[line] = "it is the same device as a line above"
            continue
        try:
            model = store._model(r["model"])
        except ValueError:
            model = ""
        try:
            user = store.check_login_part(r["user"]) if len(r["user"]) <= 64 else ""
        except ValueError:
            user = ""
        if user not in by_user:
            by_user[user] = len(plan.logins)
            plan.logins.append({"user": user, "devices": [], "name": ""})
        plan.logins[by_user[user]]["devices"].append(device)
        plan.rows.append({"key": device, "device": device, "address": where,
                          "new": there is None, "model": model, "user": user,
                          "login": by_user[user]})
    taken = {e["name"].lower() for e in doc.get("logins", ())}
    for g in plan.logins:
        g["name"] = _proposed(f"adopted {g['user']}" if g["user"] else "adopted", taken)
    return plan


def backup_apply(plan: BackupPlan, have: Mapping[str, bytes | None],
                 waiting: list[Mapping[str, Any]], doc: Mapping[str, Any],
                 form: Mapping[str, list[str]]) -> Adoption:
    """The adoption that the review's form confirms, or Refused: the new
    devices, a new login for each group with the password typed, and each
    device's login and model. Lines that adoption leaves out stop being
    backed up, so that takes its own yes."""
    if any(len(v) > TEXT_MAX for vals in form.values() for v in vals):
        raise Refused(f"Nothing was saved: an input is longer than {TEXT_MAX} characters.")
    errors: dict[str, str] = {}
    if plan.skipped and _one(form, "drop") != "yes":
        errors["Left out"] = ("select that the lines left out stop being backed up, or fix them "
                              "first.")
    models: dict[str, str] = {}
    for r in plan.rows:
        try:
            models[r["key"]] = store._model(_one(form, f"model.{r['key']}").strip())
        except ValueError:
            errors[r["key"]] = "enter its Oxidized model, such as ios or procurve."
    taken = {e["name"] for e in doc.get("logins", ())}
    logins: list[dict] = []
    passwords: dict[str, str] = {}
    for i in range(len(plan.logins)):
        label = f"Login {i + 1}"
        entry = {}
        for part, check, what in (("login", store._login_name, "name"),
                                  ("user", store.check_login_part, "user name")):
            text = _one(form, f"{part}.{i}").strip()
            try:
                entry[part] = check(text)
            except ValueError as e:
                errors[label] = f"the {what} {e}." if text else f"fill in the {what}."
        password = _one(form, f"password.{i}")
        try:
            store.check_login_part(password)
        except ValueError as e:
            errors.setdefault(label, f"the password {e}." if password else "enter the password.")
        if label in errors:
            continue
        if entry["login"] in taken or entry["login"] in passwords:
            errors[label] = "another login has this name. Pick a new one."
            continue
        logins.append({"name": entry["login"], "user": entry["user"]})
        passwords[entry["login"]] = password
    if errors:
        raise Refused("Nothing was saved. " + " ".join(f"{k}: {v}" for k, v in errors.items()),
                      errors)
    adding = [{"name": r["device"], "address": r["address"]} for r in plan.rows if r["new"]]
    uses = [{"device": r["device"], "login": logins[r["login"]]["name"],
             "model": models[r["key"]]} for r in plan.rows]
    want = plan.id()

    def edit(doc: dict[str, Any]) -> dict[str, Any]:
        if (backup_plan(have, doc, waiting).id() != want
                or any(e["name"] in passwords for e in doc.get("logins", ()))):
            raise store.DevicesRefused(STALE)
        return {**doc, "devices": [*doc.get("devices", []), *adding],
                "logins": [*doc.get("logins", []), *logins],
                "device_logins": [*doc.get("device_logins", []), *uses]}

    return Adoption(edit, {}, passwords, len(plan.rows))


# --- Settings and Ops ------------------------------------------------------------------

def waiting(conn: sqlite3.Connection, doc: Mapping[str, Any], settings: Any) -> list[dict]:
    """The devices that the monitoring engine has and patchbay's list doesn't,
    from the stored poll."""
    rows = stored_rows(conn) if settings.librenms_url else None
    return engine_plan(rows, doc).devices if rows is not None else []


def has_device_line(router_db: bytes) -> bool:
    """Whether router.db has a line that isn't empty or a comment. Counts
    lines; parses nothing, so no credential is read."""
    # lines end at \n alone, as Oxidized reads the file (list_rows)
    return any(ln.strip() and not ln.lstrip().startswith(b"#")
               for ln in router_db.split(b"\n"))


def hand_written(settings: Any) -> dict[str, bytes | None] | None:
    """`config_backup.hand_written`, offered for adoption only when the
    router.db has a device line: an empty one, or one of comments, has
    nothing to adopt."""
    have = config_backup.hand_written(settings)
    if have is None or not has_device_line(have[config_backup.LIST] or b""):
        return None
    return have


def page(conn: sqlite3.Connection, doc: Mapping[str, Any], settings: Any,
         signed_in: bool) -> dict[str, Any]:
    """The adoption part of Settings > Devices: what the monitoring engine has
    that patchbay doesn't, and whether the config backup engine's router.db is
    hand-written. Reads the stored poll and checks the engine's folder; it
    doesn't parse router.db, which only a signed-in review does. Sends
    nothing and holds no secret."""
    out: dict[str, Any] = {"signed_in": signed_in, "engine": None, "backup": None}
    rows = stored_rows(conn) if settings.librenms_url else None
    if rows is not None:
        plan = engine_plan(rows, doc)
        if plan.devices or plan.skipped:
            out["engine"] = {
                "managed": monitor_managed(settings), "matched": len(plan.matched),
                "skipped": plan.skipped,
                "candidates": [{**d, "snmp": snmp_text(plan.groups[d["group"]].shape)}
                               for d in plan.devices]}
    have = hand_written(settings)
    if have is not None:
        out["backup"] = {"files": [n for n, v in have.items() if v is not None and
                                   v.split(b"\n", 1)[0] != config_backup.MARK.encode()],
                         "engine_first": bool(out["engine"] and out["engine"]["candidates"])}
    return out


def offered(conn: sqlite3.Connection, settings: Any) -> bool:
    """Whether there is anything to adopt: the Ops review item's check. A
    hand-written router.db counts without being parsed."""
    doc = store.read(conn).doc
    if waiting(conn, doc, settings):
        return True
    return hand_written(settings) is not None
