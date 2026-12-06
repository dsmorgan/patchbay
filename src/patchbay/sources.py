"""The built-in data sources as settings (ADR-0005 rules 4 and 5): what each
one needs, how the env file spells it, and who may change it.

A source has an *entry*, which anyone who can open Settings may see: its
address and its certificate check. Beside it, encrypted, is its *credential*:
a dict of every part that signs patchbay in, user names included. A login in
an address (`http://user:password@oxidized:8888`) is a credential too, so it
never stays in the entry.

The env file owns the sources until the database takes them over
(settings_store.change), and from then on only the database does. A
third-party collector reads its own environment variables, as before.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import quote, unquote

from .redact import hide_userinfo

TRUE, FALSE = ("1", "true", "on", "yes"), ("0", "false", "off", "no")
OVERRIDE = "PATCHBAY_OPEN_SOURCE_EDITING"

LOGIN = "login"     # the part of a credential that an address can carry


@dataclass(frozen=True)
class Source:
    """One built-in source. `address` is the field of config.Settings that
    holds its address, and `parts` maps each part of its credential to the
    field that holds it. `vars` gives each field's environment variables, the
    current name first."""
    title: str
    address: str
    parts: dict[str, str]
    vars: dict[str, tuple[str, ...]]


SOURCES: dict[str, Source] = {
    "librenms": Source("LibreNMS", "librenms_url", {"token": "librenms_token"},
                       {"librenms_url": ("LIBRENMS_URL",), "librenms_token": ("LIBRENMS_TOKEN",)}),
    "oxidized": Source("Oxidized", "oxidized_url", {}, {"oxidized_url": ("OXIDIZED_URL",)}),
    "phpipam": Source("phpIPAM", "ipam_url", {"token": "ipam_token"},
                      {"ipam_url": ("IPAM_URL",), "ipam_app_id": ("IPAM_APP_ID",),
                       "ipam_token": ("IPAM_TOKEN",)}),
    "unifi": Source("UniFi", "unifi_url", {"user": "unifi_user", "password": "unifi_pass"},
                    {"unifi_url": ("UNIFI_URL",), "unifi_user": ("UNIFI_USER",),
                     "unifi_pass": ("UNIFI_PASS",)}),
    "opnsense": Source("OPNsense", "opnsense_host",
                       {"key": "opnsense_api_key", "secret": "opnsense_api_secret"},
                       {"opnsense_host": ("OPNSENSE_HOST",),
                        "opnsense_api_key": ("OPNSENSE_API_KEY",),
                        "opnsense_api_secret": ("OPNSENSE_API_SECRET",)}),
    "pfsense": Source("pfSense", "pfsense_host", {"key": "pfsense_api_key"},
                      # the older name, from the first round of pfSense support
                      {"pfsense_host": ("PFSENSE_HOST",),
                       "pfsense_api_key": ("PFSENSE_API_KEY", "PFSENSE_API_SECRET")}),
    "vsphere": Source("vSphere", "vsphere_host", {"user": "vsphere_user", "password": "vsphere_pass"},
                      {"vsphere_host": ("VSPHERE_HOST",), "vsphere_user": ("VSPHERE_USER",),
                       "vsphere_pass": ("VSPHERE_PASS",)}),
}
VERIFY_VARS = {"vsphere": "VSPHERE_TLS_VERIFY"}

# every variable that sets a built-in source, and the source it sets
VARS = {var: name for name, s in SOURCES.items() for names in s.vars.values() for var in names}
VARS |= {var: name for name, var in VERIFY_VARS.items()}
# the fields of Settings that sources fill
FIELDS = tuple(field for s in SOURCES.values() for field in s.vars)


# --- who may change a source ----------------------------------------------------

def signed_in(env: Mapping[str, str]) -> bool:
    """Whether the UI asks people to sign in. A mode patchbay doesn't know
    isn't one that does."""
    return (env.get("PATCHBAY_AUTH") or "").strip().lower() in ("password", "oidc")


def open_to_all(env: Mapping[str, str]) -> bool:
    """Whether anyone who can open the UI may edit sources: the override is
    on, and nobody signs in."""
    return not signed_in(env) and (env.get(OVERRIDE) or "").strip().lower() in TRUE


def editable(env: Mapping[str, str]) -> bool:
    """Rule 4: editing a source in the UI takes sign-in, or the override."""
    return signed_in(env) or open_to_all(env)


# --- an entry's fields ------------------------------------------------------------
# As in settings_store: the value to store, or ValueError with the rest of a
# sentence that starts with the field's name. These accept whatever the env
# file had in effect; source_view is stricter with what someone types.

def check_source(v: Any) -> str:
    if not isinstance(v, str) or v not in SOURCES:
        raise ValueError(f"must be one of {', '.join(SOURCES)}")
    return v


def check_address(v: Any) -> str:
    if not isinstance(v, str) or not v.strip():
        raise ValueError("must be text in quotes")
    if "@" in v:
        raise ValueError("can't hold a user name or password")
    if "?" in v or "#" in v:        # could carry a token, and no source takes one there
        raise ValueError("can't have a ? or # in it")
    if "\\" in v or not v.isprintable():      # programs disagree on where a \ ends the host
        raise ValueError("has a character in it that an address can't have")
    return v


def check_login(name: str, login: str | None) -> None:
    """A login goes back in front of the address to connect, so it must end
    where split_login says: the host of `http://a/@b` is a, not b."""
    if login is not None and (name == "vsphere" or not login.isprintable()
                              or re.search(r"[/?#\\\s]", login)):
        raise ValueError("can't have that before the @")


def check_app_id(v: Any) -> str:
    if not isinstance(v, str) or not v.strip() or not v.isprintable():
        raise ValueError("must be text in quotes")
    return v


def check_verify(v: Any) -> bool | str:
    if isinstance(v, bool) or isinstance(v, str) and v.strip() and v.isprintable():
        return v
    raise ValueError("must be true, false, or the path of a CA file in quotes")


# --- the env file -------------------------------------------------------------------

def parse_verify(raw: str) -> bool | str:
    if raw in ("1", "true", "yes"):
        return True
    if raw in ("0", "false", "no"):
        return False
    return raw      # a CA file's path


def env_fields(env: Mapping[str, str]) -> dict[str, str | None]:
    """The fields of Settings as the env file sets them."""
    return {field: next((env[v] for v in names if env.get(v)), None)
            for s in SOURCES.values() for field, names in s.vars.items()}


def env_verify(env: Mapping[str, str], name: str) -> bool | str | None:
    """A source's own certificate check, None for the default."""
    raw = env.get(VERIFY_VARS.get(name, "")) or ""
    return parse_verify(raw) if raw else None


_SCHEME = r"((?:[A-Za-z][A-Za-z0-9+.-]*://)?)"


def split_login(address: str) -> tuple[str, str | None]:
    """An address without its `user:password@`, and that login. It ends at
    the last @, as hide_userinfo reads it, so no part of a password with an
    @ or a slash in it stays behind."""
    m = re.fullmatch(_SCHEME + "(.*)@(.*)", address, re.S)
    return (m[1] + m[3], m[2]) if m else (address, None)


def join_login(address: str, login: str | None) -> str:
    """What split_login took apart."""
    scheme = re.match(_SCHEME, address)[1]
    return address if login is None else f"{scheme}{login}@{address[len(scheme):]}"


def env_credential(env: Mapping[str, str], name: str) -> dict[str, str]:
    """The parts of a source's credential that the environment has."""
    s, fields = SOURCES[name], env_fields(env)
    out = {part: fields[f] for part, f in s.parts.items() if fields[f]}
    login = split_login(fields[s.address] or "")[1]
    return {**out, LOGIN: login} if login is not None else out


def from_env(env: Mapping[str, str]) -> tuple[list[dict], dict[str, dict], list[str]]:
    """The sources the env file sets: the entries, the credential of each, and
    what can't become an entry. A source without an address was never in
    use. No line repeats a value."""
    entries, credentials, problems = [], {}, []
    for name, s in SOURCES.items():
        raw = env_fields(env)[s.address]
        if not raw:
            continue
        entry: dict[str, Any] = {"source": name, "address": split_login(raw)[0]}
        app_id, verify = env_fields(env).get("ipam_app_id"), env_verify(env, name)
        if name == "phpipam" and app_id:
            entry["app_id"] = app_id
        if verify is not None:
            entry["verify_certificate"] = verify
        try:
            check_address(entry["address"])
            check_login(name, split_login(raw)[1])
        except ValueError as e:
            problems.append(f"{s.vars[s.address][0]}: not imported, because an address {e}")
            continue
        entries.append(entry)
        credentials[name] = env_credential(env, name)
    return entries, credentials, problems


def credentials_for(env: Mapping[str, str], entries: list[dict]) -> dict[str, dict]:
    """The environment's credentials for a settings file's sources. One that
    comes with another address than the file's belongs to another server, such
    as the old one in a line nobody removed, so it isn't used."""
    out = {}
    for e in entries:
        s = SOURCES[e["source"]]
        theirs = split_login(env_fields(env)[s.address] or "")[0]
        found = env_credential(env, e["source"])
        if found and (not theirs or theirs.rstrip("/") == e["address"].rstrip("/")):
            out[e["source"]] = found
    return out


# --- an entry and its credential ------------------------------------------------------

def target(entry: Mapping[str, Any]) -> list[str | None]:
    """Where a source's credential goes: what it is encrypted for."""
    return [entry["source"], entry["address"], entry.get("app_id")]


def exposes(old: Mapping[str, Any], new: Mapping[str, Any]) -> bool:
    """Rule 5: whether a change could hand the saved credential to another
    server, so it has to be entered again. Any change to the address counts.
    So does any change to the certificate check, except turning it on, or
    changing it when it was off. Only the stored values matter here: what the
    default is can differ between the two services."""
    was, now = old.get("verify_certificate"), new.get("verify_certificate")
    return target(old) != target(new) or (was != now and now is not True and was is not False)


def missing_parts(name: str, credential: Mapping[str, str] | None) -> list[str]:
    return [p for p in SOURCES[name].parts if not (credential or {}).get(p)]


def complete(name: str, fields: Mapping[str, str | None]) -> bool:
    """Whether a source has all it needs to be polled."""
    return all(fields.get(f) for f in SOURCES[name].vars)


def fields(entry: Mapping[str, Any], credential: Mapping[str, str]) -> dict[str, str | None]:
    """A source's fields of Settings."""
    s = SOURCES[entry["source"]]
    out = {s.address: join_login(entry["address"], credential.get(LOGIN)),
           **{f: credential.get(part) for part, f in s.parts.items()}}
    return {**out, "ipam_app_id": entry.get("app_id")} if "ipam_app_id" in s.vars else out


def hide(text: str, settings: Any) -> str:
    """`text` without any source's credential, for an error or a summary: a
    request that fails can quote the header or the address it was sent with.
    `settings` is a config.Settings."""
    have, secrets = vars(settings), set()
    for s in SOURCES.values():
        login = split_login(have.get(s.address) or "")[1] or ""
        secrets |= {login, login.partition(":")[2],
                    *(have.get(f) or "" for part, f in s.parts.items() if part != "user")}
    # as they are, as a URL spells them, and as Python quotes them in an error
    forms = {f for v in secrets for f in (
        v, v.strip(), unquote(v), quote(v, safe=""), repr(v)[1:-1], repr(v.encode())[2:-1])}
    for f in sorted((f for f in forms if len(f) > 2), key=len, reverse=True):
        text = text.replace(f, "•••")
    return hide_userinfo(text) or ""
