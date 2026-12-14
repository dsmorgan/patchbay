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
# line break, or half of a surrogate pair. A tab stays: it is a
# tab-separated router.db's delimiter, and no reader ends a line at one
UNSAFE = re.compile("[\x00-\x08\x0a-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")
# a character that libyaml refuses anywhere in a file, a comment or a
# password included: Oxidized doesn't start with a config that has one
NOT_YAML = re.compile("[^\t\n\r\x20-\x7e\x85\xa0-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
# a value that config_fields found and didn't keep: over more than one
# line, longer than LINE_MAX, with a character that UNSAFE matches, or in a
# form that libyaml or Psych reads otherwise, or refuses
REFUSED = ("refused", "")
BROKEN = ("broken", "")     # a value that libyaml or Psych fails on: so does Oxidized
NULL = ("null", "")     # a key with no value, or one that Psych reads as nil
MAPPING = ("mapping", "")   # a key with a block mapping under it
EMPTY = ("empty", "")       # `{}`, an empty map, as Oxidized writes one
# at ROOT: a config whose first document has nothing in it, which Oxidized
# reads as no config at all, and refuses
NO_DOCUMENT = ("no document", "")
# the tags that config_fields reads. Psych reads a scalar with any other as
# something else: !!binary's value decoded, an unknown tag's as a plain
# value (!foo 12 is a number), and %TAG, which config_fields refuses, could
# make even !!str another tag
TAGS = ("!!str", "!str", "!ruby/regexp")
# the one directive that a config may have, before its `---`
YAML_DIRECTIVE = re.compile(r"%YAML[ \t]+1\.[12][ \t]*(?:#.*)?")
# the escapes of a double-quoted YAML scalar that stand for one character:
# libyaml refuses any other
ESCAPES = {"0": "\x00", "a": "\x07", "b": "\x08", "t": "\t", "\t": "\t", "n": "\n",
           "v": "\x0b", "f": "\x0c", "r": "\r", "e": "\x1b", " ": " ", '"': '"', "/": "/",
           "\\": "\\", "N": "\x85", "_": "\xa0", "L": "\u2028", "P": "\u2029"}
HEX_ESCAPES = {"x": 2, "u": 4, "U": 8}


def _props(v: str) -> int:
    """Where a YAML value starts, past its anchor (`&a`) and tag (`!!str`)."""
    return re.match(r"(?:[&!]\S*(?:[ \t]+|$))*", v).end()


def _quoted(v: str) -> str | None:
    """A quoted scalar's text, or None for one that libyaml refuses: an
    unknown escape, a code point that no character has, or more after it on
    its line than a comment. The caller has checked that it ends on its
    line."""
    if v[0] == "'":
        end = re.match(r"'((?:[^']|'')*)'", v)
        if end is None:
            return None
        text, rest = end.group(1).replace("''", "'"), v[end.end():]
    else:
        out, i = [], 1
        while i < len(v) and v[i] != '"':
            if v[i] != "\\":
                out.append(v[i])
                i += 1
                continue
            c = v[i + 1:i + 2]
            if c in HEX_ESCAPES:
                h = v[i + 2:i + 2 + HEX_ESCAPES[c]]
                if len(h) != HEX_ESCAPES[c] or not re.fullmatch(r"[0-9A-Fa-f]+", h):
                    return None
                code = int(h, 16)
                if 0xD800 <= code <= 0xDFFF or code > 0x10FFFF:
                    return None
                out.append(chr(code))
                i += 2 + len(h)
            elif c in ESCAPES:
                out.append(ESCAPES[c])
                i += 2
            else:
                return None
        if i >= len(v):
            return None
        text, rest = "".join(out), v[i + 1:]
    rest = rest.lstrip(" \t")
    return text if not rest or rest.startswith("#") else None


def _scalar(v: str) -> tuple[str, str]:
    """A YAML scalar as (kind, its value), for the forms that an Oxidized
    config uses: "plain", "text" (quoted, or tagged `!!str` or `!str`), and
    "regexp" (`!ruby/regexp /.../`, without a flag). A plain one that Psych
    reads as nil (`~`, `null` in any case, nothing) is NULL. Any other tag,
    and a regexp with a flag, is REFUSED. What libyaml or Psych fails on is
    BROKEN: a second tag or anchor, an unknown escape, a plain value that
    starts with an indicator or has `: ` in it, and a regexp that isn't
    `/.../`."""
    tag = anchor = None
    while (prop := re.match(r"([&!]\S*)[ \t]*", v)) and prop.end():
        p = prop.group(1)
        if p[0] == "!":
            if tag is not None:
                return BROKEN
            if p not in TAGS:
                return REFUSED
            tag = p
        elif anchor is not None or not re.fullmatch(r"&[0-9A-Za-z_-]+", p):
            return BROKEN
        else:
            anchor = p
        v = v[prop.end():]
    kind = "regexp" if tag == "!ruby/regexp" else "text" if tag else "plain"
    if v.startswith("#"):
        v = ""                  # a comment after the anchor or tag: no value
    if v[:1] in ('"', "'"):
        got = _quoted(v)
        if got is None:
            return BROKEN
        v = got
        kind = "text" if kind == "plain" else kind
    else:
        comment = re.search(r"[ \t]#", v)
        v = (v[:comment.start()] if comment else v).strip(" \t")
        if (v[:1] in (",", "%", "@", "`", "]", "}") or re.search(r":(?:[ \t]|$)", v)
                or (v[:1] in ("-", "?", ":") and v[1:2] in ("", " ", "\t"))):
            return BROKEN       # libyaml refuses it
        if not tag and (not v or v == "~" or re.fullmatch("null", v, re.I)):
            return NULL
    if kind == "regexp":
        # what Psych reads as a regexp: /.../, and no flag (x skips spaces
        # and #, i matches either case); it fails on any other value
        body = re.fullmatch("/(.*)/([mixn]*)", v, re.S)
        if body is None or "\n" in v:
            return REFUSED if "\n" in v else BROKEN
        if body.group(2):
            return REFUSED
        v = body.group(1)
    return kind, v


# Psych's ScalarScanner.tokenize, for a plain scalar: what starts one that
# it reads as text, with ASCII letters only (it takes any letter: a value
# that this misses goes on to the checks below, where none matches a letter)
PSYCH_WORD = re.compile(r"[^0-9.:-]?[A-Za-z_ \t\n\x0b\x0c\r!@#$%^&*(){}<>|/\\~;=]", re.A)
# ...and, for one that doesn't start so, what it reads as a time, a date, an
# infinity or NaN, a symbol, a base-60 number, a float, or an integer
PSYCH_OTHER = re.compile(
    r"-?\d{4}-\d{1,2}-\d{1,2}(?:[Tt]|\s+)\d{1,2}:\d\d:\d\d(?:\.\d*)?(?:\s*(?:Z|[-+]\d{1,2}:?(?:\d\d)?))?\Z"
    r"|\d{4}-(?:1[012]|0\d|\d)-(?:[12]\d|3[01]|0\d|\d)\Z|[-+]?\.(?i:inf)\Z|\.(?i:nan)\Z|:."
    r"|[-+]?[0-9][0-9_]*(?::[0-5]?[0-9]){1,2}(?:\.[0-9_]*)?\Z"
    r"|[-+]?(?:[0-9][0-9_,]*)?\.[0-9]*(?:[eE][-+][0-9]+)?\Z"
    r"|[-+]?0b[0-1_,]+\Z|[-+]?0[0-7_,]+\Z|[-+]?(?:0|[1-9](?:[0-9]|,[0-9]|_[0-9])*)\Z|[-+]?0x[0-9a-fA-F_,]+\Z",
    re.A)


def _psych_text(v: str) -> bool:
    """Whether Psych reads the plain scalar v as the text v, not as nil, true
    or false (yes, off, ...), a number, a time or date, or a symbol (`:a`).
    Where it can't tell for sure, such as false with a long s (U+017F),
    which Ruby's case folding reads as false, it says no."""
    if not v:
        return False
    if PSYCH_WORD.match(v):
        if len(v) > 5 or v[0] not in "ytonfYTONF~":
            return True
        return v.isascii() and v.lower() not in ("~", "null", "yes", "true", "on", "no", "false",
                                                  "off")
    return PSYCH_OTHER.match(v) is None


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


BLOCK_HEADER = re.compile(r"[|>]([1-9]?)[+-]?([1-9]?)[ \t]*(?:#.*)?")


def _kind(value: str) -> str:
    """What a value is, for the lines deeper than its own: "block" (`|`,
    `>`), whose text they are; "nested", nothing but an anchor or a tag,
    with a collection under it; "plain", which goes on over them; "closed",
    any other, past whose end libyaml takes no deeper line; and "broken", a
    block scalar's header that libyaml fails on."""
    v = value[_props(value):]
    if not v or v.startswith("#"):
        return "nested"
    if v[0] in "|>":
        m = BLOCK_HEADER.fullmatch(v)
        return "block" if m and not (m.group(1) and m.group(2)) else "broken"
    if v[0] in "\"'[{*" or re.search(r"[ \t]#", v):
        return "closed"         # a comment ends a plain value too
    if re.search(r"(?<!\S)!ruby/regexp(?!\S)", value[:_props(value)]):
        return "closed"         # a regexp over more than one line: refused
    return "plain"


def _item(body: str) -> str | None:
    """What a line, past its indent, starts: a list's item ("seq"), a
    mapping's key ("map"), a value of its own ("scalar"), or None for an
    anchor or a tag alone, whose collection starts on the next line."""
    v = body[_props(body):]
    if re.match(r"-(?:[ \t]|$)", body):
        return "seq"
    if re.match(r"[?:](?:[ \t]|$)", v) or _key_value(v) is not None:
        return "map"
    return None if not v or v.startswith("#") else "scalar"


def _tagged_kind(value: str) -> str | None:
    """The collection that a tag lets a value's lines under it be: Psych
    fails on a mapping tagged !!str or !str, and takes a list."""
    return "seq" if re.search(r"(?<!\S)!!?str(?!\S)", value[:_props(value)]) else None


def _unknown_alias(value: str, anchors: set[str]) -> bool:
    """Whether a value is an alias to no anchor in anchors: Psych fails."""
    m = re.match(r"\*([0-9A-Za-z_-]*)", value[_props(value):])
    return m is not None and m.group(1) not in anchors


def _block_at(value: str, under: int) -> int | None:
    """A block scalar's indent where its header gives one (`|2`), from the
    indent of the mapping or list that it is in; None where its first line
    gives it."""
    m = BLOCK_HEADER.fullmatch(value[_props(value):])
    digit = m.group(1) or m.group(2)
    return under + int(digit) if digit else None


def _flow(value: str) -> bool:
    """Whether a value is a flow collection (`{...}`, `[...]`)."""
    return value[_props(value):][:1] in ("{", "[")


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
# the mappings whose keys are names, not settings: a group's, a model's, a
# field's in the list's column map, whose value is a column's number, and
# a model's or a group's alias, whose value is the name that it maps to
NAMED = ("groups", "models", "source.csv.map", "model_map", "group_map")
# Oxidized's own model_map (0.38.1), which it merges a config's into: the
# CSV source maps a model column's cell through it, and Oxidized then reads
# a model's settings under the name that it maps to (models.ios.username
# for a cell that says cisco)
MODEL_MAP = {"juniper": "junos", "cisco": "ios", "yunshan": "vrp"}


ROOT = ""            # the path of the whole config: REFUSED there refuses all of it


def config_fields(text: str) -> dict[str, tuple[str, str]]:
    """The scalars of an Oxidized config by dotted path, such as
    `source.csv.delimiter`: a reader for its block mappings, enough for the
    device list's format and the user names. A key with a block mapping
    under it is MAPPING, and `{}` is EMPTY. The caller reads only the fields
    it names, never a password.

    It reads lines the way libyaml does for Oxidized: it ends them where
    libyaml ends them, and a quoted, flow, or block value that goes on past
    its line goes on here too, so that no piece of a value reads as a
    setting. It reads the first document only, as Oxidized does. Nothing is
    kept from under a key that looks like a secret's (a group's or a model's
    name is a name, not a key, and so is a field's in the column map), from
    a list, from under a dotted key, or from a line that ends at a break
    other than \\n with a piece that looks like a secret's. What it can't
    read as libyaml would is REFUSED, and the caller refuses a config whose
    fields that it reads are: a value over more than one line, longer than
    LINE_MAX, with a character that UNSAFE matches, a flow collection other
    than `{}`, an alias, a list, a key set twice, a merge (`<<`), a key that
    Psych reads as another (an escape in a quoted key, a Ruby symbol such as
    `:name`), a tag other than TAGS, a list or a value of its own under a
    key, and a name in a NAMED map that has a dot or a control character in
    it or ends in ? or =; and at ROOT, a line that isn't a key of a block
    mapping, one less indented than the first, one indented with a tab, one
    that a hidden break hides, a flow collection that goes on past its line
    anywhere, a directive other than one `%YAML` (with `---` after it), a
    character that libyaml refuses anywhere, a byte order mark anywhere
    (libyaml skips one at the start of any line), and some of what libyaml
    or Psych fails on anywhere in the first document, not all of it: a
    value that is BROKEN (`_scalar`), a quote or a flow that never ends,
    keys or items that don't line up, a key beside a list's items, a line
    under a value that takes none, an alias to no anchor, and a mapping
    tagged !!str. A key with no value, or a plain one that Psych reads as nil, is
    NULL, and a first document with nothing in it is NO_DOCUMENT at ROOT."""
    out: dict[str, tuple[str, str]] = {}
    twice: set[str] = set()     # the paths that a key set twice
    seen: set[str] = set()

    def keep(path: str, value: tuple[str, str]) -> None:
        out[path] = REFUSED if path in twice or UNSAFE.search(value[1]) else value

    stack: list[tuple[int, str, bool]] = []   # indent, key, and whether it is hidden
    # under each one, and at the top: the indent of its keys or its list's
    # items, and which ("map" or "seq")
    kids: list[list] = []
    top = [None, None]
    anchors: set[str] = set()
    under: int | None = None    # a deeper line belongs to the value above it
    under_path: str | None = None               # that value's path, where it is kept
    under_kind = ""             # what that value is: see _kind
    block_at: int | None = None     # a block scalar's indent, once known
    going: tuple[int, str | None] | None = None   # a quoted or flow value that goes on
    root: int | None = None     # the indent of the document's first line
    started = directive = False     # past the document's `---`; past a %YAML
    if "\ufeff" in text or NOT_YAML.search(text):
        out[ROOT] = REFUSED
        return out
    for physical in re.split("\r?\n", text):
        pieces = YAML_BREAK.split(physical)
        hide = len(pieces) > 1 and any(SECRET_KEY.search(p) for p in pieces)
        if hide:
            out[ROOT] = REFUSED     # what the line hides could be a setting
        for line in pieces:
            # every name after an & so far, a superset of the anchors that
            # an alias (*name) can refer to
            anchors.update(re.findall(r"&([0-9A-Za-z_-]+)", line))
            if going is not None:
                if re.match(r"(---|\.\.\.)([ \t]|$)", line):
                    out[ROOT] = REFUSED     # libyaml ends no quote or flow there
                    return out
                depth, quote, end = _scan(line, *going)
                going = None if end >= 0 else (depth, quote)
                rest = line[end:].lstrip(" \t") if end >= 0 else ""
                if rest and not rest.startswith("#"):
                    out[ROOT] = REFUSED     # more after the value's end
                    return out
                continue
            if re.match(" *\t", line):
                out[ROOT] = REFUSED     # libyaml takes no tab for an indent
                return out
            body = line.strip(" \t")
            if not body or body.startswith("#"):
                if body and under is not None and under_kind == "plain":
                    under_kind = "closed"   # a comment ends a plain value
                elif body and under is not None and under_kind == "block":
                    # a block scalar's text, as deep as its first line, or a
                    # comment that ends it
                    col = len(line) - len(line.lstrip(" "))
                    if col > under and block_at is None:
                        block_at = col
                    elif col <= under or col < block_at:
                        under_kind = "closed"
                continue
            if re.match(r"(---|\.\.\.)([ \t]|$)", line):    # a document's start or end
                if root is not None:
                    return out                      # Oxidized reads the first one alone
                if started or line.startswith("..."):
                    out.setdefault(ROOT, NO_DOCUMENT)   # the first one has nothing in it
                    return out
                if line[3:].strip(" \t") and not line[3:].lstrip(" \t").startswith("#"):
                    out[ROOT] = REFUSED             # the document starts on this line
                    return out
                started = True
                continue
            if root is None and not started and line.startswith("%"):
                if directive or not YAML_DIRECTIVE.fullmatch(line):
                    out[ROOT] = REFUSED             # %TAG changes what a tag is
                    return out
                directive = True
                continue
            if directive and not started:
                out[ROOT] = REFUSED                 # a directive needs `---` after it
                return out
            indent = len(line) - len(line.lstrip(" "))
            if under is not None and indent > under:
                # a deeper line goes on with the value above it: a block
                # scalar's text, as deep as its first line, or a plain
                # value's next line, with no key in it. libyaml fails on
                # any other, and on any after a plain value's comment
                if under_kind == "block" and block_at is None:
                    block_at = indent
                elif under_kind == "plain":
                    text = re.sub(r"[ \t]#.*", "", line)
                    if re.search(r":(?:[ \t]|$)", text):
                        out[ROOT] = REFUSED
                        return out
                    if text != line:
                        under_kind = "closed"
                elif under_kind != "block" or indent < block_at:
                    out[ROOT] = REFUSED
                    return out
                if under_path is not None:
                    keep(under_path, REFUSED)       # its value goes on over this line
                continue
            under = under_path = None
            if root is None:
                root = indent
            elif indent < root:
                out[ROOT] = REFUSED
            item = _item(body)
            # a list may line up with the key that it is the value of
            while stack and (stack[-1][0] > indent or (stack[-1][0] == indent
                                                       and (item != "seq" or stack[-1][1] == "-"))):
                stack.pop()
                kids.pop()
            # a mapping's keys, and a list's items, line up, and neither
            # has the other beside it, nor a value of its own: libyaml
            # fails on any of those
            level = kids[-1] if stack else top
            if stack and level[0] is None:
                level[0] = indent
            if item is not None and level[1] is None:
                level[1] = item
            elif item is not None and (level[1] != item or item == "scalar"):
                out[ROOT] = REFUSED
                return out
            if stack and level[0] != indent:
                out[ROOT] = REFUSED
                return out
            if stack and out.get(at := ".".join(k for _, k, _ in stack)) == NULL:
                # a key with a value under it after all: a mapping, read on,
                # or a list or a value on its own line, which no setting that
                # patchbay reads is
                out[at] = MAPPING if item == "map" else REFUSED
            hidden = hide or any(h for _, _, h in stack)
            # a list's item: nothing in one is kept, but its lines are read,
            # so that a value in one ends where libyaml ends it
            dash = None     # the column of the line's last `-`
            if dashes := re.match(r"(?:-(?:[ \t]+|$))+", body):
                # each `-` an item of its own, in the list that the one
                # before it starts
                for m in re.finditer(r"-(?:[ \t]+|$)", dashes.group()):
                    stack.append((indent + m.start(), "-", True))
                    kids.append([indent + m.end(), "seq"])
                dash = stack[-1][0]
                hidden = True
                indent += dashes.end()
                body = body[dashes.end():]
                # what the last one's item starts with, on this line or the next
                if body and not body.startswith("#"):
                    kids[-1] = [indent, _item(body)]
                else:
                    kids[-1] = [None, None]
            if not body or body.startswith("#"):
                continue
            parent = ".".join(k for _, k, _ in stack)
            kv = _key_value(body)
            if kv is None or not kv[0]:
                # a value on a line of its own, a complex key's (`? k`, `: v`),
                # or a key with a tag or an anchor: kept nowhere, and it may
                # go on past its line
                rest = kv[1] if kv else body[re.match(r"(?:[?:](?:[ \t]+|$))*", body).end():]
                under, going, under_kind = indent, _open(rest), _kind(rest)
                if (kids[-1][1] if dash is not None else item) == "scalar":     # _item(body)
                    # a value of its own goes on to any line deeper than the
                    # mapping or the list that it is in
                    under = stack[-1][0] if stack else -1
                    one = going is None and rest[_props(rest):][:1] not in ("|", ">", "*", "[", "{")
                    if one and _scalar(rest) == BROKEN:
                        out[ROOT] = REFUSED     # Oxidized fails on it, wherever it is
                        return out
                if under_kind == "nested":
                    under = None    # a collection, read on below
                    if dash is not None:
                        kids[-1] = [None, _tagged_kind(rest)]
                elif under_kind == "block":
                    block_at = _block_at(rest, under)
                elif under_kind == "broken" or _unknown_alias(rest, anchors):
                    out[ROOT] = REFUSED
                    return out
                if going is not None and _flow(rest):
                    out[ROOT] = REFUSED             # a flow over more than one line
                if not hidden:
                    keep(parent, REFUSED)
                continue
            key, value = kv
            path = f"{parent}.{key}" if parent else key
            # a key that Psych reads as another: one with an escape in quotes
            # ("n\x61me" is name), or a Ruby symbol (:name), which Oxidized
            # reads as the key name too
            odd = (body[:1] in ('"', "'") and "\\" in key) or key.startswith(":")
            if odd and not hidden:
                keep(parent, REFUSED)
            # a group's, a model's, or a column's name that Psych reads as
            # a number, true, or the like: no group or model has it, and
            # Oxidized can't take such a column
            if (parent in NAMED and not hidden and body[:1] not in ('"', "'")
                    and not _psych_text(key)):
                keep(parent, REFUSED)
            # a name that this reader keeps nothing under (a dot, a control
            # character), or that asetus reads as another: Oxidized's
            # groups["core?"] is group core, and groups["core="] is nil
            if (parent in NAMED and not hidden
                    and ("." in key or UNSAFE.search(key) or key[-1:] in ("?", "="))):
                keep(parent, REFUSED)
            secret = (odd or hidden or "." in key or bool(UNSAFE.search(key))
                      or (parent not in NAMED and bool(SECRET_KEY.search(key))))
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
                kids.append([None, None])
                continue
            under, going, under_kind = indent, _open(value), _kind(value)
            if going is not None and _flow(value):
                out[ROOT] = REFUSED         # a flow over more than one line
            one = going is None and value[_props(value):][:1] not in ("|", ">", "*", "[", "{")
            scalar = _scalar(value) if one else REFUSED
            if scalar == BROKEN or under_kind == "broken" or _unknown_alias(value, anchors):
                out[ROOT] = REFUSED         # Oxidized fails on it, wherever it is
                return out
            if under_kind == "block":
                block_at = _block_at(value, indent)
            if under_kind == "nested":
                # a collection under an anchor or a tag: its lines are read
                # on, and nothing in it is kept
                under = None
                stack.append((indent, key, True))
                kids.append([None, _tagged_kind(value)])
                if not secret and key != "<<":
                    keep(path, REFUSED)
                continue
            if secret or key == "<<":
                continue                    # a password stays where it is, unread
            under_path = path
            if (going is None and len(line) <= LINE_MAX
                    and re.fullmatch(r"\{[ \t]*\}[ \t]*(?:#.*)?", value)):
                keep(path, EMPTY)
            elif not one or len(line) > LINE_MAX:
                # over more than one line, too long, a block scalar, an
                # alias, or a flow collection: Oxidized's own config writes
                # each setting that patchbay reads in block style
                keep(path, REFUSED)
            else:
                keep(path, scalar)
    if going is not None:
        out[ROOT] = REFUSED     # a quote or a flow that never ends: libyaml fails
    elif root is None:
        out.setdefault(ROOT, NO_DOCUMENT)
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
    """A column's number: a plain one, which Psych reads as an Integer. Not
    one in quotes or with a tag, a string that Oxidized can't take a cell
    with, nor one with a leading zero: Psych reads 010 as octal, 8."""
    return int(v[1]) if v and v[0] == "plain" and re.fullmatch(r"0|[1-9][0-9]{0,3}", v[1]) else None


def _false(v: tuple[str, str]) -> bool:
    """Whether Ruby takes a value as false: Psych's false, a plain no, false,
    or off in any case. Any other value is true to Ruby, 0 and "false"
    included."""
    return v[0] == "plain" and v[1].isascii() and v[1].lower() in ("no", "false", "off")


# what one character that a regexp matches can't be on its own: it would
# mean something else
REGEXP_SPECIAL = set(".^$*+?()[]{}|\\")
# the fields of a config that list_format reads, besides each map column's
# and each group's and model's user name
READS = ("source.default", "source.csv.gpg", "source.csv.file", "source.csv.delimiter",
         "source.csv.map", "username", "model", "output.git.repo")
COLUMNS = ("name", "ip", "model", "username", "group")     # the columns that a plan shows


def _one_value(path: str) -> bool:
    """Whether list_format reads the field at path as one value, not a map."""
    parts = path.split(".")
    return ((path in READS and path != "source.csv.map")
            or (parts[:3] == ["source", "csv", "map"] and len(parts) == 4)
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


def _shaped(path: str, v: tuple[str, str]) -> bool:
    """Whether a field that list_format reads has the form that Oxidized
    takes there: a map, or one value, and text where it takes text. Only the
    delimiter is a regexp. A column's number and gpg's truth are read
    otherwise (`_int`, `_false`)."""
    if not _one_value(path):
        return v[0] in ("mapping", "empty")
    if path.startswith("source.csv.map.") or path == "source.csv.gpg":
        return v[0] in ("plain", "text")
    if v[0] == "plain":
        return _psych_text(v[1])
    return v[0] == "text" or (v[0] == "regexp" and path == "source.csv.delimiter")


def delimiter(kind: str, text: str) -> str | None:
    """The one character that a config's delimiter splits on, or None. Only
    a literal character, or one escaped character in a regexp (`/:/`,
    `/\\|/`, `/\\t/`), which is what Oxidized configs use: a pattern from a
    file that the engine can write never reaches the regexp engine.

    Not a plain digit, which Psych reads as a number that Oxidized can't
    split on. Not whitespace other than a tab, nor `~`: Ruby's split(" ")
    and split(nil) (YAML's ~, or no value) split at runs of whitespace,
    tabs included, and drop leading whitespace, so a cell would read as
    another column."""
    if kind == "regexp" and len(text) == 2 and text[0] == "\\":
        if text[1] == "t":
            return "\t"
        sep = None if text[1].isalnum() else text[1]
    elif len(text) != 1 or (kind == "regexp" and text in REGEXP_SPECIAL):
        return None
    elif kind == "plain" and "0" <= text <= "9":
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
    if config.decode("utf-8", "replace").split("\n", 1)[0] == config_backup.MARK:
        fail.problem = ("The engine's config is patchbay's, but its router.db is hand-written, so "
                        "the engine doesn't read the list the way it's written. Move router.db "
                        "out of the engine's folder, or put your config back beside it.")
        return fail
    try:
        f = config_fields(config.decode("utf-8"))
    except UnicodeDecodeError:
        f = {ROOT: REFUSED}     # libyaml refuses a file that isn't UTF-8
    if f.get(ROOT) == NO_DOCUMENT:
        fail.problem = ("Your config is empty, or its first document is, and the engine doesn't "
                        "start with it, so there is no device list to adopt from.")
        return fail
    # a field that config_fields refused, and a value that a page shows,
    # such as the source, the file, and the repo: none has a control
    # character or a line break in it
    if any(_reads(p) and (v == REFUSED or UNSAFE.search(v[1])) for p, v in f.items()):
        fail.problem = ("patchbay can't read your config the way the engine does: a setting that "
                        "patchbay reads is on more than one line, in a flow map ({...}) or list, "
                        f"an alias, set twice, over {LINE_MAX:,} characters long, has a tag other "
                        "than !!str, !str, or !ruby/regexp, or has a control character in it; a "
                        "group's or a model's name has a dot in it or ends in ? or =; or YAML "
                        "reads the config otherwise or fails on it, for example at a %TAG "
                        "directive, an escape in a quoted key, a tab or an uneven indent, a quote "
                        "that doesn't end, or a byte order mark. Write those settings in block "
                        "style, one to a line.")
        return fail
    if any(v == NULL and _reads(p) for p, v in f.items()):
        fail.problem = ("A setting that patchbay reads, such as the delimiter, is empty or null (~) "
                        "in your config, and the engine doesn't read that as the default. Give it "
                        "a value, or leave the line out.")
        return fail
    if any(_reads(p) and p != ROOT and not _shaped(p, v) for p, v in f.items()):
        fail.problem = ("A setting that patchbay reads isn't in the form that the engine reads it "
                        "in: a map where one value belongs, one value where a map belongs, such "
                        "as under source or groups, a regexp other than the delimiter, or a value "
                        "that YAML reads as a number, true or false (such as yes or off), a date, "
                        "or a symbol (:name), where the engine needs text. Put such a value in "
                        "quotes.")
        return fail
    source = f.get("source.default", ("text", "csv"))[1]
    if source != "csv":
        fail.problem = (f"Your config has the engine read its devices from its {source[:40]} "
                        "source, not from router.db, so there are none to adopt here.")
        return fail
    if "source.csv.gpg" in f and not _false(f["source.csv.gpg"]):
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
    for path, got in f.items():
        k = path.removeprefix("source.csv.map.")
        if k == path:
            continue
        if (n := _int(got)) is None:
            fail.problem = (f"The column that your config's map gives for "
                            f"{k if k in COLUMNS else 'a field'} isn't a plain number, such as 2, "
                            "so patchbay can't tell which column the engine reads: the engine "
                            "can't use a number in quotes, and reads one with a leading 0 as "
                            "octal.")
            return fail
        if k in COLUMNS:
            columns[k] = n
    # Oxidized writes its own defaults into a config whose source.csv has
    # nothing in it, then reads them. Past that, it takes no default for
    # the file, the delimiter, or the map's name
    if f.get("source.csv", EMPTY) == EMPTY:
        columns = dict(DEFAULT_MAP)
    elif not all(f"source.csv.{k}" in f for k in ("file", "delimiter")):
        fail.problem = ("Your config's csv source doesn't name its file or its delimiter, and "
                        "the engine can't read router.db without both.")
        return fail
    if "name" not in columns:
        fail.problem = "Your config doesn't say which column of router.db has the name."
        return fail
    # where Oxidized finds a device's user name besides its cell, its
    # group's, its model's, and the config's own: under a model in a group,
    # under the name that a group or a model maps to, or in a group's model
    # for a device without one. patchbay reads the last three only as
    # Oxidized's defaults
    for path in f:
        parts = path.split(".")
        if (parts[0] == "groups" and len(parts) == 3 and parts[2] in ("model", "models")
                and (parts[2] == "model" or f[path] != EMPTY)):
            fail.problem = ("Your config sets a model, or a model's settings, inside a group, and "
                            "patchbay doesn't read those, so it can't tell which user name the "
                            "engine uses for each device in that group.")
            return fail
    if f.get("group_map", EMPTY) not in (EMPTY, NULL):
        fail.problem = ("Your config maps group names to others (group_map), and patchbay doesn't "
                        "read that map, so it can't tell which group's user name the engine uses "
                        "for each device.")
        return fail
    aliases = {p.removeprefix("model_map."): v for p, v in f.items() if p.startswith("model_map.")}
    if f.get("model_map", EMPTY) not in (EMPTY, MAPPING) or not all(
            MODEL_MAP.get(k) == v[1] and (v[0] == "text" or v[0] == "plain" and _psych_text(v[1]))
            for k, v in aliases.items()):
        fail.problem = ("Your config's model_map maps models otherwise than the engine's own "
                        "(cisco: ios, juniper: junos, and yunshan: vrp, in block style), and "
                        "patchbay doesn't read that, so it can't tell which model's user name "
                        "the engine uses for each device.")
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
        # Oxidized maps a model's cell through its model_map, and only a cell
        user = (cell("username") or fmt.users.get(f"group:{group}") or
                fmt.users.get(f"model:{MODEL_MAP.get(cell('model'), model)}")
                or fmt.users.get("", ""))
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
