"""Adopt devices from the monitoring engine (#359, ADR-0007).

An install from before phase 4 has its devices in the monitoring engine: the
one that the stack runs, or a LibreNMS that you run yourself. Adoption moves
them into patchbay's device list, so that the list outlives the engine. It
is an offer: an install that declines keeps working as it does.

Settings lists the devices that the last poll stored and patchbay doesn't
have. A review reads the engine's device list again through its API (one
GET, the poll's own read) for the SNMP credentials, which the stored copy
never holds. Devices that share a credential share one named credential.
Where the engine doesn't return a secret, the review asks for it, once for
each credential. Adoption writes nothing to the engine: the devices are
there already. Toward a LibreNMS that you run yourself, patchbay only ever
reads.

A device that patchbay has already, by name (case ignored, with or without
the domain) or by address, is never added again.

patchbay doesn't adopt from a hand-written `router.db` (#470): you add those
devices and their logins on Settings, and then switch the config backup
engine to patchbay's files there (config_backup.ask_keep), which never
reads the hand-written ones.

Nothing here writes a file or sends anything but that one GET; the route in
web.py saves through settings_store.change_devices. No secret reaches a
page, a log, or an error: a review says only whether the engine gave one,
and the plan's id names no secret.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

import httpx

from . import limits, settings_store as store, sources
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
                             "os": os_ if isinstance(os_, str) else "",
                             # its polling is off in the engine: it stays paused (#552)
                             "paused": str(row.get("disabled")) in ("1", "True", "true")})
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
    the SNMP secrets to save with it. Neither shows in a repr."""
    edit: Callable[[dict[str, Any]], dict[str, Any]] = field(repr=False)
    snmp: dict[str, dict[str, str]] = field(default_factory=dict, repr=False)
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
    adding = [{"name": d["name"], "address": d["address"], "snmp": names[d["group"]],
               **({"polling": "paused"} if d.get("paused") else {})} for d in plan.devices]
    reused = {n for i, n in names.items() if n in existing}
    want = plan.id()

    def edit(doc: dict[str, Any]) -> dict[str, Any]:
        have = {e["name"] for e in doc.get("snmp_credentials", ())}
        if (engine_plan(rows, doc, picked).id() != want or not reused <= have
                or any(e["name"] in have for e in new)):
            raise store.DevicesRefused(STALE)
        return {**doc, "snmp_credentials": [*doc.get("snmp_credentials", []), *new],
                "devices": [*doc.get("devices", []), *adding]}

    return Adoption(edit, secrets, len(adding))


# --- Settings and Ops ------------------------------------------------------------------

def waiting(conn: sqlite3.Connection, doc: Mapping[str, Any], settings: Any) -> list[dict]:
    """The devices that the monitoring engine has and patchbay's list doesn't,
    from the stored poll."""
    rows = stored_rows(conn) if settings.librenms_url else None
    return engine_plan(rows, doc).devices if rows is not None else []


def page(conn: sqlite3.Connection, doc: Mapping[str, Any], settings: Any,
         signed_in: bool) -> dict[str, Any]:
    """The adoption part of Settings > Devices: what the monitoring engine has
    that patchbay doesn't, from the stored poll. Sends nothing and holds no
    secret."""
    out: dict[str, Any] = {"signed_in": signed_in, "engine": None}
    rows = stored_rows(conn) if settings.librenms_url else None
    if rows is not None:
        plan = engine_plan(rows, doc)
        if plan.devices or plan.skipped:
            out["engine"] = {
                "managed": monitor_managed(settings), "matched": len(plan.matched),
                "skipped": plan.skipped,
                "candidates": [{**d, "snmp": snmp_text(plan.groups[d["group"]].shape)}
                               for d in plan.devices]}
    return out


def offered(conn: sqlite3.Connection, settings: Any) -> bool:
    """Whether there is anything to adopt: the Ops review item's check."""
    return bool(waiting(conn, store.read(conn).doc, settings))
