"""The settings the database owns (ADR-0005): storage, the first start, the
TOML settings file, and history.

A *doc* is every setting as a dict, keyed by its name in the settings file:
a list of entries (`cables`, `aliases`, ...), each a dict of fields with an
optional `note`, or one value (`snapshot_at`, ...). A setting that isn't set
is absent. `config.load_settings` turns a doc into the `Settings` that
collectors and the normalizer read.

Three rules everything here keeps:

- The database is seeded once, from the settings file and the values the
  previous release had in effect, under the write lock (`ensure`). Until
  then readers compute the same values without writing (`effective`).
- A database or a file that can't be read is never an empty one: it raises
  (DeclarationReadError, BadSettings) and nothing is written.
- Every later write goes through `change`, which records what it changed.

The data sources are one more list of entries, with two differences. A
source's credential isn't in its entry: it is encrypted in a table of its own
(vault.py), so nothing that shows, exports, or records a doc can reveal it.
And the env file owns the sources until the database takes them over, the
first time a service runs with sign-in or the override on (`_take_over`). A
doc has a `sources` list, perhaps an empty one, only from then on.

A plugin that declares settings (#644) has its entry in `plugins`, and its
credential in the same table, under the same rules and by the same code
(`source_entries`). The env file never had one, so the database owns them from
the start.
"""

from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import time
import unicodedata
import tomllib
from collections import ChainMap, Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

from . import chosen_roles, db, pins, plugin_settings, sources as src, wizard
from .retention import parse_keep_spec
from .sources import FALSE, SOURCES, TRUE
from .timefmt import local_time
from .vault import CLEANUP, KeyProblem, Scratch, Vault, holds_sealed
from .words import role_label

SEEDED = "settings_seeded"      # the app_state row that says seeding happened
SOURCES_MOVED = "sources_moved"     # ... that the database owns the sources
CREDENTIAL = "source_credential"    # history's name for a credential that changed
SOURCE_SETTINGS = ("sources", "plugins")    # only change_sources may change these
LOGIN_SECRET = "login_password"     # ... and for a config backup login's password (#356)
HOST_KEY = "host_key"               # ... and for a device's SSH host key that was forgotten (#425)
ENV_SOURCES = "sources_in_env:"     # app_state: one row for each of these (#672, note_env_sources)
WEB, POLLER, COMMAND, EARLIER = "web", "poller", "command", "earlier"
HISTORY_KEEP = 1000             # changes kept, newest first
POLL_INTERVAL_MAX = 86400       # a longer one would overflow the poller's timers

# how a warning ends when the first start's settings file can't be used
BLOCKED = "patchbay doesn't import its settings or poll until you fix the file"

# history's `who` when no person is signed in
OPERATOR, COMMAND_LINE, FIRST_START = "operator", "command line", "first start"
ENV_FILE = "env file"           # ... and when the sources moved out of it
PLUGIN_CHANGED = "plugin update"    # ... and when a plugin made one of its settings a secret


class DeclarationReadError(Exception):
    """The DB exists but its settings couldn't be read (locked, corrupt).
    Distinct from 'no settings' so callers that prune on absence can
    refuse to act on a false empty: an undeclared link gets deleted."""


class BadField(ValueError):
    """One field of an entry that was refused. `why` is the rest of a
    sentence that starts with the field's name."""

    def __init__(self, field: str, why: str) -> None:
        super().__init__(f"{field} {why}")
        self.field, self.why = field, why


class BadSettings(ValueError):
    """Settings that were refused whole. `errors` has one line per problem;
    for a file, none of them repeats a value, so they are safe to log."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


class SourcesLocked(Exception):
    """A change to the sources from someone, or at a time, that may not make
    one. The text is a sentence for whoever tried."""


class NeedsCredential(Exception):
    """A change that would send a source's saved credential somewhere new, or
    that needs the parts of one that can't be read (ADR-0005 rule 5)."""

    def __init__(self, source: str) -> None:
        super().__init__(f"enter the credential for {src.title(source)} again")
        self.source = source


class DevicesRefused(Exception):
    """A change to the devices or their SNMP credentials that patchbay won't
    make (#354). The text is a sentence for whoever tried, and names no
    secret."""


# --- what each field may hold ------------------------------------------------
# A checker returns the canonical value or raises ValueError with the rest of
# a sentence that starts with the field's name.

def _text(v: Any) -> str:
    if not isinstance(v, str):
        raise ValueError("must be text in quotes")
    if any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in v.strip()):
        raise ValueError("has a control character in it")
    if not v.strip():
        raise ValueError("is empty")
    return v.strip()


def _note(v: Any) -> str:
    if not isinstance(v, str):
        raise ValueError("must be text in quotes")
    if any(0xD800 <= ord(c) <= 0xDFFF for c in v):
        raise ValueError("has a character that isn't valid text")
    return v.strip()


def _port(v: Any) -> str:
    device, _, iface = _text(v).partition(":")
    if not device.strip() or not iface.strip():
        raise ValueError("must be device:interface")
    return f"{device.strip()}:{iface.strip()}"


def _far_end(v: Any) -> str:
    return _port(v) if ":" in _text(v) else _text(v)


def _network(v: Any) -> str:   # a VLAN id may be written as a number
    return str(v) if isinstance(v, int) and not isinstance(v, bool) else _text(v)


def vlan_range(term: int | str) -> range | None:
    """The VLAN ids of one term, `24` or `"10-20"`. None when it isn't one,
    so a typo can't turn into an empty or partial filter."""
    m = re.fullmatch(r"(\d{1,9})(?:-(\d{1,9}))?", str(term).strip())
    if not m:
        return None
    lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
    return range(lo, hi + 1) if 1 <= lo <= hi <= 4094 else None


def _vlans(v: Any) -> list[int | str]:
    if (not isinstance(v, list) or not v
            or any(isinstance(t, bool) or vlan_range(t) is None for t in v)):
        raise ValueError("must list VLAN ids from 1 to 4094, or ranges such as 10-20")
    terms = [str(t).strip() for t in v]
    return [t if "-" in t else int(t) for t in terms]


def _capacity(v: Any) -> str:
    v = _text(v).upper()
    if not re.fullmatch(r"\d{1,99}(\.\d{1,99})?[GM]", v):
        raise ValueError("must be a number with G or M, such as 3G or 500M")
    return v


def capacity_bps(v: str) -> int:
    return int(float(v[:-1]) * (1e9 if v[-1] == "G" else 1e6))


def _whole(v: Any) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise ValueError("must be a whole number, 0 or more")
    return min(v, 10**9)     # 9999999999 means "all of them", and SQLite has a limit


def _pattern(v: Any) -> str:
    _text(v)
    try:
        re.compile(v)
    except (re.error, OverflowError, RecursionError):
        raise ValueError("is not a valid regular expression") from None
    return v      # not stripped: a space can be part of the pattern


def _interval(v: Any) -> int | float:
    if (isinstance(v, bool) or not isinstance(v, (int, float))
            or not 1 <= v <= POLL_INTERVAL_MAX):
        raise ValueError(f"must be a number of seconds from 1 to {POLL_INTERVAL_MAX}")
    return int(v) if v == int(v) else v


def _clock(v: Any) -> str:
    if not isinstance(v, str) or not re.fullmatch(
            r"(?:[01]?\d|2[0-3]):[0-5]\d", v.strip(), re.ASCII):
        raise ValueError('must be a 24-hour time in quotes, such as "03:30"')
    return v.strip()


def _tiers(v: Any) -> str:
    v = _text(v)
    try:
        parse_keep_spec(v)
    except ValueError:
        raise ValueError('must list tiers in quotes, such as "30,12m,3y,first"') from None
    return v


def _flag(v: Any) -> bool:
    if not isinstance(v, bool):
        raise ValueError("must be true or false, without quotes")
    return v


# --- devices and their SNMP credentials (#354, ADR-0007) --------------------------

# the roles that can be chosen for a device (#697): each is on the map and in
# the device-down rule
DEVICE_ROLES = ("switch", "router", "firewall", "ap", "hypervisor")
SNMP_VERSIONS = ("v2c", "v3")
POLLING = ("paused",)       # a device's `polling` (#552); absent: the engine polls it
SNMP_LEVELS = ("authPriv", "authNoPriv", "noAuthNoPriv")     # the form starts at the first (#695)
SNMP_AUTH = ("MD5", "SHA", "SHA-224", "SHA-256", "SHA-384", "SHA-512")
SNMP_PRIVACY = ("DES", "AES", "AES-192", "AES-256", "AES-192-C", "AES-256-C")
# each secret part of an SNMP credential, and the field that names the
# environment variable an import reads it from
SNMP_SECRET_ENV = {"community": "community_env", "auth_password": "auth_password_env",
                   "privacy_password": "privacy_password_env"}
SNMP_SECRET = "snmp_secret"     # history's name for a secret that was saved or removed


def _choice(options: tuple[str, ...]) -> Callable[[Any], str]:
    def check(v: Any) -> str:
        if not isinstance(v, str) or v not in options:
            raise ValueError(f"must be one of {', '.join(options)}")
        return v
    return check


def _stats_backend(v: Any) -> str:
    from . import stats

    v = _text(v)
    if v not in stats.BACKENDS:
        raise ValueError(f"must be one of {', '.join(sorted(stats.BACKENDS))}")
    return v


def _snmp_name(v: Any) -> str:
    v = _text(v)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}", v, re.ASCII):
        raise ValueError("must be up to 64 letters, digits, spaces, dots, dashes, "
                         "or underscores")
    return v


def _snmp_user(v: Any) -> str:
    v = _text(v)
    if len(v) > 64 or not v.isprintable():
        raise ValueError("must be up to 64 printable characters")
    return v


def _device_name(v: Any) -> str:
    """What the monitoring engine calls the device: a hostname or an address.
    Never all digits, which the engine reads as a device id."""
    v = _text(v).rstrip(".")
    if ipaddress_text(v):
        return ipaddress_text(v)
    if (len(v) > 253 or v.isdigit()
            or not re.fullmatch(r"[A-Za-z0-9_]([A-Za-z0-9_-]{0,62})(\.[A-Za-z0-9_]([A-Za-z0-9_-]{0,62}))*",
                                v, re.ASCII)):
        raise ValueError("must be a hostname, such as core1 or core1.example.net, or an address")
    return v


ENGINE_NAME_MAX = 128       # LibreNMS's devices.hostname, which it cuts a longer name to


def engine_name_problem(name: str) -> str | None:
    """Why the monitoring engine can't have a device called `name`, or None.
    Not part of the entry's check, which also reads the lists saved before.
    LibreNMS gives a longer name's graphs a folder that it doesn't find again
    (#747), and refuses the others."""
    if ipaddress_text(name):
        return None
    if len(name) > ENGINE_NAME_MAX:
        return (f"The name has {len(name)} characters, and the monitoring engine takes "
                f"{ENGINE_NAME_MAX} at most.")
    if any(part[0] in "_-" or part[-1] == "-" for part in name.split(".")):
        return ("The monitoring engine takes no name with a part that starts with an underscore "
                "or ends with a hyphen.")
    return None


def _device_names(v: Any) -> list[str]:
    if not isinstance(v, list):
        raise ValueError("must be a list of names")
    return list(dict.fromkeys(map(_device_name, v)))


def ipaddress_text(v: Any) -> str | None:
    """An address in its usual spelling, or None. No IPv6 scope (fe80::1%eth0):
    it means something only on the host that reads it."""
    try:
        return str(ipaddress.ip_address(v)) if isinstance(v, str) and "%" not in v else None
    except ValueError:
        return None


def _device_address(v: Any) -> str:
    text = ipaddress_text(_text(v))
    if text is None:
        raise ValueError("must be an IPv4 or IPv6 address")
    ip = ipaddress.ip_address(text)
    if ip.is_unspecified or ip.is_multicast:
        raise ValueError("must be a device's own address")
    return text


def snmp_parts(entry: Mapping[str, Any]) -> tuple[str, ...]:
    """The secret parts that an SNMP credential's entry needs."""
    if entry.get("version") == "v2c":
        return ("community",)
    level = entry.get("level")
    return {"authNoPriv": ("auth_password",),
            "authPriv": ("auth_password", "privacy_password")}.get(level, ())


def _check_snmp(out: dict) -> None:
    """The fields of an SNMP credential that go together."""
    v3 = ("user", "level", "auth_protocol", "privacy_protocol")
    if out["version"] == "v2c":
        if extra := [f for f in (*v3, "auth_password_env", "privacy_password_env") if f in out]:
            raise ValueError(f"is SNMP v2c, which has no {extra[0]!r}")
        return
    if "community_env" in out:
        raise ValueError("is SNMP v3, which has no 'community_env'")
    for f in ("user", "level"):
        if f not in out:
            raise ValueError(f"is SNMP v3, so it needs {f!r}")
    auth, privacy = out["level"] != "noAuthNoPriv", out["level"] == "authPriv"
    if auth != ("auth_protocol" in out):
        raise ValueError("needs 'auth_protocol' exactly when its level has authentication")
    if privacy != ("privacy_protocol" in out):
        raise ValueError("needs 'privacy_protocol' exactly when its level is authPriv")
    for part, env in SNMP_SECRET_ENV.items():
        if env in out and part not in snmp_parts(out):
            raise ValueError(f"has {env!r}, which its level doesn't use")


def check_snmp_secret(entry: Mapping[str, Any], given: Mapping[str, Any]) -> dict[str, str]:
    """The secret parts of an SNMP credential, or BadField naming the part.
    Only the parts that its entry needs are kept."""
    out = {}
    for part in snmp_parts(entry):
        v = given.get(part)
        if not isinstance(v, str) or not v:
            raise BadField(part, "is empty")
        if not v.isprintable() or len(v) > 128:
            raise BadField(part, "must be up to 128 printable characters")
        if part != "community" and len(v) < 8:
            raise BadField(part, "needs at least 8 characters, as SNMP v3 does")
        out[part] = v
    return out


def snmp_from_env(env: Mapping[str, str], entries: Iterable[Mapping[str, Any]]
                  ) -> dict[str, dict[str, str]]:
    """The secrets that the environment holds for SNMP credentials, through
    the variables each entry names. Only complete ones: a half-set credential
    is left for someone to finish."""
    out = {}
    for e in entries:
        parts = snmp_parts(e)
        found = {p: env.get(e[SNMP_SECRET_ENV[p]], "") for p in parts if SNMP_SECRET_ENV[p] in e}
        if parts and len(found) == len(parts) and all(found.values()):
            out[e["name"]] = found
    return out


def _number(text: str) -> Any:
    """Typed text as the number it spells, or as it is for a checker to refuse."""
    for kind in (int, float):
        try:
            return kind(text)
        except ValueError:
            pass
    return text


def _onoff(text: str) -> bool:
    if text.lower() not in TRUE + FALSE:
        raise ValueError("must be on or off")
    return text.lower() in TRUE


# --- devices and their config backup logins (#354, #356) ---------------------

# What Oxidized's CSV reader turns into another value than the text
OXIDIZED_KEYWORDS = ("nil", "true", "false")
# the stack's .env passes this one to `init` only: the engine database's password
ENGINE_VARS = ("MYSQL_PASSWORD",)
# the ends that a variable named by `password_env` must have
ENV_SUFFIXES = ("_PASSWORD", "_SECRET", "_COMMUNITY")


def check_env_name(v: Any) -> str:
    """The name of the environment variable that `patchbay settings import`
    reads a secret from (ADR-0005: the secret is never in the file). It can't
    be one that patchbay or the stack reads for itself: an import must not
    hand the key, a source's credential, or the sign-in to a device. And its
    name says it holds a secret, so a file can't name any other variable of
    the shell that runs the import, such as a cloud key."""
    if not isinstance(v, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", v.strip()):
        raise ValueError("must be the name of an environment variable, such as "
                         "SWITCH_BACKUP_PASSWORD")
    v = v.strip()
    if not v.endswith(ENV_SUFFIXES):
        raise ValueError(f"must end in {', '.join(ENV_SUFFIXES[:-1])}, or {ENV_SUFFIXES[-1]}, "
                         "such as SWITCH_BACKUP_PASSWORD")
    if v.upper().startswith("PATCHBAY_") or v in src.VARS or v in ENGINE_VARS:
        raise ValueError("can't be one of the variables that patchbay reads for itself")
    return v


def _login_name(v: Any) -> str:
    v = _text(v)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}", v):
        raise ValueError("must start with a letter or digit, and have only letters, digits, "
                         "spaces, dots, dashes, and underscores, up to 64")
    return v


# what may never be in a field of the engine's device list: a control
# character (Cc: a tab, \r, \n, \x1c-\x1e, \x85), a line or paragraph
# separator (Zl, Zp: U+2028, U+2029), or a lone surrogate. Every character
# that str.splitlines() splits on is among them, so no reader of the list
# can split a line in two.
_NOT_IN_A_FIELD = ("Cc", "Zl", "Zp", "Cs")


def fits_a_field(v: str) -> bool:
    """Whether V can be one field of one line of the engine's device list."""
    return not any(unicodedata.category(c) in _NOT_IN_A_FIELD for c in v)


def check_login_part(v: Any) -> str:
    """A login's user name or password, as the engine's device list can carry
    it: one line of tab-separated fields, read by Oxidized's CSV reader."""
    if not isinstance(v, str) or not v:
        raise ValueError("is empty")
    if len(v) > 1024:
        raise ValueError("is longer than 1024 characters")
    if not fits_a_field(v):
        raise ValueError("has a control character or a line break in it, such as a tab")
    if v in OXIDIZED_KEYWORDS:
        # (never the value in the message, even this one)
        raise ValueError("can't be only nil, true, or false, which Oxidized reads as keywords")
    return v


def _model(v: Any) -> str:
    v = _text(v).lower()
    if not re.fullmatch(r"[a-z0-9_]{1,40}", v) or v in ("model", "outputs"):
        raise ValueError("must be the name of an Oxidized model, such as ios or procurve")
    return v


def _show_login(e: Mapping[str, Any]) -> str:
    return (f"{e['name']}: user {e['user']}"
            + (f", password from {e['password_env']} on import" if "password_env" in e else "")
            + (f", enable password from {e['enable_env']} on import" if "enable_env" in e else ""))


# --- a plugin's entry (#644) -----------------------------------------------------
# These check only the shape: what a plugin takes is up to the version of it
# that is installed, and an entry can outlive the plugin.

def _plugin(v: Any) -> str:
    if not isinstance(v, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", v):
        raise ValueError("must be a plugin's name")
    return v        # patchbay may have built it in since: only from_toml refuses that


def _by_field(v: Any, what: str) -> dict[str, Any]:
    if not isinstance(v, dict):
        raise ValueError(f"must be a table: {what}")
    if any(not plugin_settings.FIELD_NAME.fullmatch(k) for k in v):
        raise ValueError("has a name in it that no plugin's setting can have")
    if len(v) > 100:
        raise ValueError("has too many entries")
    return v


def _plugin_settings(v: Any) -> dict[str, str | bool]:
    for value in _by_field(v, "each setting's name and its value").values():
        if not isinstance(value, bool) and not (isinstance(value, str) and (
                value.isprintable() and len(value) <= plugin_settings.VALUE_MAX)):
            raise ValueError("must have only text in quotes, true, and false as values")
    return dict(v)


def _secret_env(v: Any) -> dict[str, str]:
    return {k: check_env_name(var) for k, var in _by_field(
        v, "each secret's name and the environment variable that has it").items()}


# --- the settings ------------------------------------------------------------

@dataclass(frozen=True)
class Value:
    """A setting with one value. `read` takes its text in an old env file;
    `show` is the value as history and differences give it. A setting added
    after 0.30.0 has no variable: `var` is empty."""
    var: str
    check: Callable[[Any], Any]
    read: Callable[[str], Any] = str
    show: Callable[[Any], str] = str

    @property
    def vars(self) -> tuple[str, ...]:
        return (self.var,) if self.var else ()


@dataclass(frozen=True)
class Rows:
    """A setting with entries. `key` names the fields that identify one, so
    a different value under the same key is a change, not another entry.
    `read` splits one entry's text in an old env file into fields; `show` is
    the entry in words, for history and differences."""
    vars: tuple[str, ...]
    fields: dict[str, Callable[[Any], Any]]
    key: Callable[[dict], tuple]
    show: Callable[[dict], str]
    read: Callable[[str], dict] | None = None
    optional: tuple[str, ...] = ()
    unique: bool = False            # one entry per key
    ordered: bool = False           # the order means something
    separator: re.Pattern = re.compile(",")


def _pair(text: str, left: str, right: str, how: str) -> dict:
    a, eq, b = text.partition("=")
    if not eq:
        raise ValueError(how)
    return {left: a, right: b}


def _read_unmanaged(text: str) -> dict:
    name, _, port = text.partition("=")
    if not port:
        return {"port": name}
    return {"port": port, "name": name} if name.strip() else {"port": port}


def _read_vlans(text: str) -> dict:
    e = _pair(text, "port", "vlans", "must be device:interface=vlan+vlan")
    return {**e, "vlans": e["vlans"].split("+")}


def _read_panel(text: str) -> dict:
    head, _, pattern = text.partition("=")
    name, _, size = head.rpartition(":")
    return {"name": name, "size": _number(size), "pattern": pattern}


def _by(*names: str) -> Callable[[dict], tuple]:
    return lambda e: tuple(e[n] for n in names)


def _show_verify(e: Mapping[str, Any]) -> str:
    verify = e.get("verify_certificate")
    return ("" if verify is None else
            ", certificate checked" if verify is True else
            ", certificate not checked" if verify is False else
            f", certificate checked with {verify}")


def _show_source(e: Mapping[str, Any]) -> str:
    return (f"{SOURCES[e['source']].title} at {e['address']}"
            + (f", app ID {e['app_id']}" if "app_id" in e else "")
            + (f", site {e['site']}" if "site" in e else "") + _show_verify(e))


def _show_plugin(e: Mapping[str, Any]) -> str:
    fields = {f.name: f for f in src.plugin_fields(e["source"]) or ()}
    called = {n: f.label for n, f in fields.items()}
    said = [f"{called.get(k, k)}: " + (plugin_settings.show(fields[k], v) if k in fields
                                      else "on" if v is True else "off" if v is False else v)
            for k, v in without_secrets(e)["settings"].items() if v != ""]
    said += [f"{called.get(k, k)} from {var} on import" for k, var in e.get("secret_env", {}).items()]
    title = src.title(e["source"])
    return title + (f", {', '.join(said)}" if said else "") + _show_verify(e)


def without_secrets(e: Mapping[str, Any]) -> dict[str, Any]:
    """A plugin's entry without a text that the plugin now calls a secret. It
    was saved when the plugin still called it text, so the entry has it as it
    was typed, until `_settle` encrypts it."""
    secrets = src.plugin_secrets(e["source"])
    return {**e, "settings": {k: v for k, v in e["settings"].items() if k not in secrets}}


def _show_snmp(e: Mapping[str, Any]) -> str:
    """An SNMP credential in words: never a secret, only how it is made."""
    if e["version"] == "v2c":
        how = "SNMP v2c"
    else:
        how = f"SNMP v3, user {e['user']}, {e['level']}" + "".join(
            f", {e[f]}" for f in ("auth_protocol", "privacy_protocol") if f in e)
    return f"{e['name']}: {how}"


# the settings that only a signed-in session, or the command line, may change
# (#354): they reach the managed monitoring engine
DEVICE_SETTINGS = ("snmp_credentials", "devices")


SETTINGS: dict[str, Value | Rows] = {
    "poll_interval": Value("PATCHBAY_POLL_INTERVAL", _interval, _number),
    "snapshot_at": Value("PATCHBAY_SNAPSHOT_AT", _clock),
    "snapshot_keep": Value("PATCHBAY_SNAPSHOT_KEEP", _tiers),
    "alert_snapshot": Value("PATCHBAY_ALERT_SNAPSHOT", _flag, _onoff,
                            lambda v: "on" if v else "off"),
    "alert_snapshot_cooldown": Value("PATCHBAY_ALERT_SNAPSHOT_COOLDOWN", _whole, _number),
    "alert_snapshot_keep": Value("PATCHBAY_ALERT_SNAPSHOT_KEEP", _whole, _number),
    "config_keep": Value("PATCHBAY_CONFIG_KEEP", _whole, _number),
    "librenms_discards": Value("PATCHBAY_LIBRENMS_DISCARDS", _flag, _onoff,
                               lambda v: "on" if v else "off"),
    # which backend supplies graphs and, when opted in, port rates
    "stats_backend": Value("", _stats_backend, show=lambda v: v),
    "stats_rate_poll": Value("", _flag, show=lambda v: "on" if v else "off"),
    # once, follow, or off (#309); true and false from a build of #307 read
    # as once and off
    "librenms_pin_ips": Value("", pins.mode_of),
    # the daily check for a newer release (#331); on unless turned off
    "update_check": Value("", _flag, show=lambda v: "on" if v else "off"),
    # OPNsense DHCPv4 lease backends (#609); both on unless turned off
    "opnsense_isc_leases": Value("", _flag, show=lambda v: "on" if v else "off"),
    "opnsense_dnsmasq_leases": Value("", _flag, show=lambda v: "on" if v else "off"),
    # scheduled backups (#341): a daily time, and how many to keep
    # deliver snapshot copies to the stack file's /share (#342)
    "snapshot_share": Value("", _flag, show=lambda v: "on" if v else "off"),
    "backup_schedule": Value("", _flag, show=lambda v: "on" if v else "off"),
    "backup_at": Value("", _clock),
    "backup_keep": Value("", _whole, _number),
    "sources": Rows(
        (), {"source": src.check_source, "address": src.check_address,
             "app_id": src.check_app_id, "site": src.check_site,
             "verify_certificate": src.check_verify},
        _by("source"), lambda e: _show_source(e),
        optional=("app_id", "site", "verify_certificate"), unique=True),
    # what someone set for a plugin that declares settings (#644). `secret_env`
    # names the environment variable that an import reads each secret from
    "plugins": Rows(
        (), {"source": _plugin, "verify_certificate": src.check_verify,
             "settings": _plugin_settings, "secret_env": _secret_env},
        _by("source"), lambda e: _show_plugin(e),
        optional=("verify_certificate", "settings", "secret_env"), unique=True),
    # SNMP credentials, named and reusable (#354): the secret parts are
    # encrypted in a table of their own, never in an entry; an entry may name
    # the environment variables that an import reads them from
    "snmp_credentials": Rows(
        (), {"name": _snmp_name, "version": _choice(SNMP_VERSIONS), "user": _snmp_user,
             "level": _choice(SNMP_LEVELS), "auth_protocol": _choice(SNMP_AUTH),
             "privacy_protocol": _choice(SNMP_PRIVACY),
             **{env: check_env_name for env in SNMP_SECRET_ENV.values()}},
        _by("name"), lambda e: _show_snmp(e),
        optional=("user", "level", "auth_protocol", "privacy_protocol",
                  *SNMP_SECRET_ENV.values()), unique=True),
    # the devices patchbay adds to the managed monitoring engine (#354), which
    # the config backup engine's logins name too (#356): `name` is what the
    # engine calls it, `address` its IP override, `snmp` the credential's
    # name. Added and removed, never edited, but for its note and `polling`
    # (#552): "paused" while the engine's own disable flag is set from
    # Settings; absent while it polls. Only device_rename.py changes `name`,
    # after the engine did, and keeps the earlier ones in `was` (#747)
    "devices": Rows(
        (), {"name": _device_name, "address": _device_address, "snmp": _snmp_name,
             "polling": _choice(POLLING), "was": _device_names},
        _by("name"),
        lambda e: f"{e['name']} at {e['address']}"
                  + (f", SNMP credential {e['snmp']}" if "snmp" in e else "")
                  + (", polling paused" if e.get("polling") == "paused" else ""),
        optional=("snmp", "polling", "was"), unique=True),
    # config backup logins (#356), named and reusable. The password is in
    # login_secrets, encrypted, never in the entry, and so is its optional
    # enable password (#426)
    "logins": Rows(
        (), {"name": _login_name, "user": check_login_part, "password_env": check_env_name,
             "enable_env": check_env_name},
        _by("name"), _show_login, optional=("password_env", "enable_env"), unique=True),
    # the login of each device that the config backup engine backs up, and
    # the engine's model for it. `paused` (#552): the device stays out of the
    # engine's list, and keeps its login, so resuming needs no password
    "device_logins": Rows(
        (), {"device": _device_name, "login": _login_name, "model": _model, "paused": _flag},
        _by("device"),
        lambda e: f"{e['device']} uses login {e['login']}, model {e['model']}"
                  + (", backups paused" if e.get("paused") else ""),
        optional=("paused",), unique=True),
    "aliases": Rows(
        ("PATCHBAY_ALIASES",), {"name": _text, "device": _text}, _by("name"),
        lambda e: f"{e['name']} is {e['device']}",
        lambda t: _pair(t, "name", "device", "must be reported=canonical"), unique=True),
    # the role someone chose for a device, over the one patchbay works out
    # (#697, chosen_roles.py). No entry: automatic
    "device_roles": Rows(
        (), {"device": _text, "role": _choice(DEVICE_ROLES)}, _by("device"),
        lambda e: f"{e['device']}: {role_label(e['role'])}", unique=True),
    "cables": Rows(
        ("PATCHBAY_LINKS",), {"from": _port, "to": _far_end}, _by("from", "to"),
        lambda e: f"{e['from']} to {e['to']}",
        lambda t: _pair(t, "from", "to", "must be device:interface=device:interface "
                                         "or device:interface=name")),
    "unmanaged_switches": Rows(
        ("PATCHBAY_UNMANAGED",), {"port": _port, "name": _text}, _by("port"),
        lambda e: f"{e['name']} on {e['port']}" if "name" in e else e["port"],
        _read_unmanaged, optional=("name",)),
    "components": Rows(
        ("PATCHBAY_RELATED",), {"component": _text, "part_of": _text},
        _by("component", "part_of"), lambda e: f"{e['component']} is part of {e['part_of']}",
        lambda t: _pair(t, "component", "part_of", "must be bmc=server")),
    "vlan_filters": Rows(
        ("PATCHBAY_VLAN_FILTER",), {"port": _port, "vlans": _vlans}, _by("port"),
        lambda e: f"{e['port']} carries {', '.join(map(str, e['vlans']))}",
        _read_vlans, unique=True),
    "capacities": Rows(
        ("PATCHBAY_CAPACITY",), {"port": _port, "capacity": _capacity}, _by("port"),
        lambda e: f"{e['port']} carries {e['capacity']}",
        lambda t: _pair(t, "port", "capacity", "must be device:interface=capacity"),
        unique=True),
    "patch_panels": Rows(
        ("PATCHBAY_PANELS",), {"name": _text, "size": _whole, "pattern": _pattern},
        _by("name"),
        lambda e: f"{e['name']}, size {e['size'] or 'automatic'}, matches {e['pattern']}",
        _read_panel, ordered=True,
        # only a comma that starts a new name:size= entry: the regex itself
        # may hold commas (\d{1,2})
        separator=re.compile(r",(?=[^=,]+:\d+=)")),
    # one entry per circuit; two with one provider are redundant circuits
    "internet": Rows(
        ("PATCHBAY_WAN_NAME", "PATCHBAY_WAN_PORT"), {"provider": _text, "port": _port},
        lambda e: ("port", e["port"]) if "port" in e else ("provider", e["provider"]),
        lambda e: e["provider"] + (f" on {e['port']}" if "port" in e else ""),
        optional=("port",), ordered=True),
    "routed_order": Rows(
        ("PATCHBAY_ROUTED_ORDER",), {"network": _network}, _by("network"),
        lambda e: e["network"], lambda t: {"network": t}, ordered=True),
}

def _backend_values() -> dict[str, Value]:
    """Values that each statistics backend declares for itself."""
    from . import stats

    out: dict[str, Value] = {}
    for backend in stats.BACKENDS.values():
        for spec in backend.settings:
            if spec.name in SETTINGS or spec.name in out:
                raise ValueError(f"duplicate settings name from a statistics backend: {spec.name}")
            out[spec.name] = Value("", spec.check)
    return out


SETTINGS.update(_backend_values())

# every environment variable that only the first start reads
VARS = {var: name for name, s in SETTINGS.items() for var in s.vars}


def _check_entry(spec: Rows, raw: Any) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("must be a table of fields")
    for f in raw:
        if f != "note" and f not in spec.fields:
            raise ValueError(f"has an unknown field, {f!r}")
    out = {}
    for f, check in {**spec.fields, "note": _note}.items():
        if f not in raw:
            if f == "note" or f in spec.optional:
                continue
            raise ValueError(f"has no {f!r}")
        try:
            out[f] = check(raw[f])
        except ValueError as e:
            raise BadField(f, str(e)) from None
    if spec is SETTINGS["aliases"] and out["name"] == out["device"]:
        # an identity alias would hand a device's data to itself and drop it
        raise ValueError("names the same device twice")
    if "app_id" in out and out.get("source") != "phpipam":
        raise ValueError("has an app_id, which only phpipam uses")
    if spec is SETTINGS["sources"] and "site" in out and out["source"] != "unifi":
        raise ValueError("has a site, which only unifi uses")
    if spec is SETTINGS["snmp_credentials"]:
        _check_snmp(out)
    if spec is SETTINGS["plugins"]:
        out.setdefault("settings", {})
        if not out.get("secret_env"):
            out.pop("secret_env", None)
    if out.get("paused") is False:      # the same as no flag: one way to say it
        del out["paused"]
    if not out.get("note"):
        out.pop("note", None)
    return out


def check_entry(name: str, raw: Any) -> dict:
    """One entry of a setting with entries, checked as a settings file's is:
    the canonical entry, or ValueError (BadField for one field)."""
    return _check_entry(SETTINGS[name], raw)


# --- text: an old env file, and what 0.29's Ops stored ------------------------

@dataclass(frozen=True)
class Problem:
    """One entry the text syntax refuses: which variable, the text, and why."""
    var: str
    text: str
    why: str


def read_texts(name: str, typed: Mapping[str, str]) -> tuple[Any, list[Problem]]:
    """One setting from the text of its variables, and the entries refused.
    A second entry for one key replaces the first where a key is unique,
    which is what the env file's parser did. Only the first start reads
    these."""
    spec, problems = SETTINGS[name], []
    if isinstance(spec, Value):
        text = typed.get(spec.var, "").strip()
        try:
            return (spec.check(spec.read(text)) if text else None), []
        except ValueError as e:
            return None, [Problem(spec.var, text, str(e))]

    def each(var: str, read: Callable[[str], Any]) -> list:
        out = []
        for piece in spec.separator.split(typed.get(var, "")):
            if piece.strip():
                try:
                    out.append(read(piece))
                except ValueError as e:
                    problems.append(Problem(var, piece.strip(), str(e)))
        return out

    if name == "internet":
        names, ports = (each(var, spec.fields[f])
                        for var, f in zip(spec.vars, ("provider", "port")))
        if ports and not names:
            names = ["internet"]
        # paired by position; ports past the last name are that provider's
        return ([{"provider": names[min(i, len(names) - 1)], "port": p}
                 for i, p in enumerate(ports)]
                + [{"provider": n} for n in names[len(ports):]]), problems
    entries = each(spec.vars[0], lambda piece: _check_entry(spec, spec.read(piece)))
    if spec.unique:
        entries = list({spec.key(e): e for e in entries}.values())
    return entries, problems


# --- the settings file -------------------------------------------------------

def settings_file(env: Mapping[str, str]) -> str:
    return env.get("PATCHBAY_SETTINGS_FILE") or os.path.join(
        os.path.dirname(env.get("PATCHBAY_DB") or "patchbay.db"), "settings.toml")


def _toml(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, list):
        return "[" + ", ".join(map(_toml, v)) + "]"
    if not isinstance(v, str):
        return repr(v)
    if "\\" in v and "'" not in v and v.isprintable():
        return f"'{v}'"       # literal: a regex reads as you would type it
    # a JSON string is a TOML basic string, except that TOML also escapes DEL
    return json.dumps(v, ensure_ascii=False).replace("\x7f", "\\u007f")


def to_toml(doc: Mapping[str, Any]) -> str:
    """The settings file. Only the settings above can reach it: never a
    credential, or any other environment variable."""
    lines = ["# patchbay settings. docs/settings-file.md describes each one."]
    for name, spec in SETTINGS.items():     # values first, as TOML requires
        if name not in doc:
            continue
        if isinstance(spec, Value):
            lines.append(f"{name} = {_toml(doc[name])}")
            continue
        if not doc[name]:       # only `sources`: none is different from unsaid
            lines.append(f"{name} = []")
        for e in doc[name]:
            lines += ["", f"[[{name}]]"]
            fields = [f for f in (*spec.fields, "note") if f in e]
            lines += [f"{f} = {_toml(e[f])}" for f in fields if not isinstance(e[f], dict)]
            for f in fields:        # a table in an entry ends it, so these go last
                if isinstance(e[f], dict) and e[f]:
                    lines += [f"[{name}.{f}]", *(f"{k} = {_toml(v)}" for k, v in e[f].items())]
    return "\n".join(lines) + "\n"


def from_toml(text: str) -> dict[str, Any]:
    """The doc a settings file holds, or BadSettings naming every problem:
    a file is taken whole or not at all. A setting the file gives as an
    empty list is in the doc, so it overrides the env file's."""
    if not text.strip():
        raise BadSettings(["the file is empty"])
    try:
        raw = tomllib.loads(text)
    except (ValueError, RecursionError) as e:   # past Python's own limits, too
        raise BadSettings([f"not valid TOML: {e}"]) from None
    doc, errors = {}, []
    for name, value in raw.items():
        spec = SETTINGS.get(name)
        if spec is None:
            errors.append(f"{name!r} is not a setting")
        elif isinstance(spec, Value):
            try:
                doc[name] = spec.check(value)
            except ValueError as e:
                errors.append(f"{name} {e}")
        elif not isinstance(value, list):
            errors.append(f"{name} must be a list: start each entry with [[{name}]]")
        else:
            doc[name], seen = [], set()
            for n, item in enumerate(value, 1):
                try:
                    entry = _check_entry(spec, item)
                    if name == "plugins" and entry["source"] in SOURCES:
                        raise BadField("source", "is a built-in source, which goes under "
                                                 "[[sources]]")
                    if spec.unique and spec.key(entry) in seen:
                        raise ValueError("is a second entry for the same "
                                         + next(iter(spec.fields)))
                    seen.add(spec.key(entry))
                    doc[name].append(entry)
                except ValueError as e:
                    errors.append(f"{name}, entry {n}: {e}")
    errors += [] if errors else device_problems(doc) + plugin_problems(doc)
    if errors:
        raise BadSettings(errors)
    return doc


def plugin_problems(doc: Mapping[str, Any]) -> list[str]:
    """What an installed plugin doesn't take in its entry of a settings file.
    No line repeats a value: it can be a secret in the wrong place. A setting
    that the plugin doesn't have is no problem (`plugin_notes`): a file from
    another version of it can have one."""
    out = []
    for n, e in enumerate(doc.get("plugins", ()), 1):
        for f in src.plugin_fields(e["source"]) or ():
            if f.name not in e["settings"]:
                continue
            at = f"plugins, entry {n}: {f.name}"
            if isinstance(f, plugin_settings.Secret):
                out.append(f"{at} is a secret, so it can't be in the file. Under secret_env, name "
                           "the environment variable that has it")
                continue
            try:
                plugin_settings.check_value(f, e["settings"][f.name])
            except ValueError as why:
                out.append(f"{at}: {why}")
    return out


def plugin_notes(entries: Iterable[Mapping[str, Any]]) -> list[str]:
    """What of these plugins' entries does nothing with what is installed, a
    line each, without a value."""
    out = []
    for e in entries:
        name, fields = e["source"], src.plugin_fields(e["source"])
        if not fields:
            out.append(f"plugins: {name} isn't installed, didn't load, or declares no settings, so "
                       "its entry isn't in use")
            continue
        secrets = src.plugin_secrets(name)
        out += [f"plugins: {name} has no setting called {k}, so it isn't in use"
                for k in unused_values(e)]
        out += [f"plugins: {name} has no secret called {k}, so its variable isn't read"
                for k in e.get("secret_env", {}) if k not in secrets]
    return out


def unused_values(e: Mapping[str, Any]) -> list[str]:
    """The settings in a plugin's entry that the installed version doesn't
    declare: from another version of it, or misspelled in a file."""
    known = {f.name for f in src.plugin_fields(e["source"]) or ()}
    return [k for k in e["settings"] if k not in known]


def plugin_secrets_from_env(env: Mapping[str, str], entries: Iterable[Mapping[str, Any]],
                            ) -> tuple[dict[str, dict[str, str]], list[str]]:
    """The secrets that the environment has for these plugins, each in the
    variable that its entry names, and a line, without the value, for each
    one that can't be used."""
    found: dict[str, dict[str, str]] = {}
    problems = []
    for e in entries:
        installed = src.plugin_fields(e["source"]) is not None
        for part, var in e.get("secret_env", {}).items():
            if not env.get(var) or installed and part not in src.plugin_secrets(e["source"]):
                continue
            try:
                found.setdefault(e["source"], {})[part] = plugin_settings.check_secret(env[var])
            except ValueError:
                problems.append(f"{var}: not imported for {e['source']}, because it's too long or "
                                "has a control character in it")
    return found, problems


def device_problems(doc: Mapping[str, Any]) -> list[str]:
    """What is wrong between the devices and their SNMP credentials: a device
    that names a credential there is none of, an address that two devices
    share, two names that differ only in case, which the engine reads as one,
    or a device with an earlier name of another (earlier_names). Each line
    names no secret."""
    names = {e["name"] for e in doc.get("snmp_credentials", ())}
    out, seen, called = [], {}, {}
    for n, d in enumerate(doc.get("devices", ()), 1):
        key = d["name"].lower()
        if key in called and called[key] != d["name"]:
            out.append(f"devices, entry {n}: {called[key]} is the same name as {d['name']} "
                       "to the monitoring engine")
        called.setdefault(key, d["name"])
        if "snmp" in d and d["snmp"] not in names:
            out.append(f"devices, entry {n}: there is no SNMP credential called {d['snmp']!r}")
        if d["address"] in seen:
            out.append(f"devices, entry {n}: {seen[d['address']]} has the address "
                       f"{d['address']} already")
        seen.setdefault(d["address"], d["name"])
    return out + earlier_names(doc)


def earlier_names(doc: Mapping[str, Any]) -> list[str]:
    """device_problems for a device that has, or had, an earlier name of
    another one (#747). The config backup engine keeps one history for each
    name, so two devices with one name would share it. Every way to add a
    device comes here: Settings, setup, adoption, an import, and the first
    start. Without this call, a name is free again after a rename."""
    out, had = [], {}
    devices = list(doc.get("devices", ()))
    for n, d in enumerate(devices, 1):
        for name in d.get("was", ()):
            taker = next((o["name"] for o in devices if o is not d
                          and o["name"].lower() == name.lower()),
                         had.setdefault(name.lower(), d["name"]))
            if taker != d["name"]:
                out.append(f"devices, entry {n}: the name {name} belonged to {d['name']}, whose "
                           f"config history has it, so {taker} can't use it. Use another name, or "
                           "free this one: see "
                           "\"Reuse the old name of a renamed device\" in docs/devices.md")
    return out


def first_problem(doc: Mapping[str, Any]) -> str | None:
    """The first of device_problems as a sentence for a page, or None."""
    text = next((p.partition(": ")[2] for p in device_problems(doc)), None)
    return f"{text[0].upper()}{text[1:]}." if text else None


def read_file(path: str, *, optional: bool = False) -> dict[str, Any] | None:
    """The doc in the settings file at `path`. None when an optional file
    isn't there; anything else that stops it being read is BadSettings."""
    try:
        with open(path, "rb") as f:
            text = f.read().decode("utf-8-sig")
    except FileNotFoundError:
        if optional:
            return None
        raise BadSettings(["there is no file at this path"]) from None
    except OSError as e:
        raise BadSettings([f"can't read the file: {e.strerror}"]) from None
    except UnicodeDecodeError:
        raise BadSettings(["the file isn't UTF-8 text"]) from None
    return from_toml(text)


LOGIN_KEPT = ("logins", "device_logins", "devices")


def with_file(doc: Mapping[str, Any], file: Mapping[str, Any]) -> dict[str, Any]:
    """What importing all of `file` makes of `doc`: the file, except for the
    sources. While the env file owns them, the file can't change them. And a
    file that says nothing about sources leaves them alone, because removing
    one also deletes its credential: `sources = []` removes them all. The
    same goes for `plugins`, `logins`, `device_logins`, `devices`, and
    `snmp_credentials`."""
    rest = {k: v for k, v in file.items() if k != "sources"}
    # and the plugins' settings (#644), whose secrets would go with them
    if "plugins" in doc and "plugins" not in file:
        rest["plugins"] = doc["plugins"]
    # likewise the config backup logins (#356): removing a login deletes its
    # password, and removing a device or its login narrows where the password
    # goes, so it must be entered again to go back. And an SNMP credential
    # (#354): removing it deletes its secret, and a removed device leaves
    # patchbay's list but not the engine
    for name in (*LOGIN_KEPT, *DEVICE_SETTINGS):
        if name in doc and name not in file:
            rest[name] = doc[name]
    # a file from before a rename says nothing of the earlier names (#747)
    was = {d["name"]: d["was"] for d in doc.get("devices", ()) if d.get("was")}
    if was and "devices" in file:
        rest["devices"] = [{"was": was[d["name"]], **d} if d["name"] in was else d
                           for d in file["devices"]]
    if "sources" not in doc:
        return rest
    return {**rest, "sources": file.get("sources", doc["sources"])}


def site_file(env: Mapping[str, str]) -> dict[str, Any] | None:
    """The site's settings file, or None when there is none. One that
    PATCHBAY_SETTINGS_FILE names must exist: a missing mount is not a site
    without a file."""
    return read_file(settings_file(env), optional=not env.get("PATCHBAY_SETTINGS_FILE"))


# --- differences -------------------------------------------------------------

# the setting that a Change line of each kind of secret names
_SECRET_SETTING = {LOGIN_SECRET: "logins", SNMP_SECRET: "snmp_credentials"}


@dataclass(frozen=True)
class Change:
    """One difference between two docs. kind is add, change, remove, or
    order; old and new are an entry, a value, or (order) the entries' texts.
    `change` also returns a credential for each one that changed, which says
    only that."""
    setting: str
    kind: str
    key: tuple
    old: Any
    new: Any

    @property
    def id(self) -> str:
        return hashlib.sha256(json.dumps(
            [self.setting, self.kind, self.key, self.old, self.new]).encode()).hexdigest()[:16]

    @property
    def old_text(self) -> str:
        return describe(self.setting, self.old)

    @property
    def new_text(self) -> str:
        return describe(self.setting, self.new)

    def __str__(self) -> str:
        return {"add": f"+ {self.setting}: {self.new_text}",
                "remove": f"- {self.setting}: {self.old_text}",
                "credential": f"~ {_SECRET_SETTING.get(self.setting, 'sources')}: "
                              f"{self.new_text}"}.get(
            self.kind, f"~ {self.setting}: {self.old_text} -> {self.new_text}")


def describe(name: str, value: Any) -> str:
    """One entry or value in a line, for history and differences."""
    spec = SETTINGS.get(name)
    if value is None:
        return ""
    if isinstance(value, list):     # an order
        return "; ".join(value)
    if isinstance(spec, Value):
        return spec.show(value)
    # "created", "set", "changed", or a rotation's step (#353): never the secret
    if name in ("mcp_token", "password", "engine_credential", HOST_KEY,
                "session_lifetime", "sessions"):
        return str(value)
    if name == CREDENTIAL:
        return f"{src.title(value['source'])}: credential {value['what']}"
    if name == LOGIN_SECRET:
        return f"login {value['login']}: {value.get('secret', 'password')} {value['what']}"
    if name == SNMP_SECRET:
        if "device" in value:       # another credential for one device (#748)
            return f"SNMP credential {value['name']} for {value['device']}: {value['what']}"
        return f"SNMP credential {value['name']}: secret {value['what']}"
    if spec is None or not isinstance(value, dict):
        return json.dumps(value)
    return spec.show(value) + (f" (note: {value['note']})" if "note" in value else "")


def _keyed(spec: Rows, entries: Iterable[dict]) -> dict[tuple, dict]:
    """Entries by key; repeats of a key are told apart by their count."""
    seen: Counter = Counter()
    out = {}
    for e in entries:
        k = spec.key(e)
        seen[k] += 1
        out[(*k, seen[k])] = e
    return out


def diff(old: Mapping[str, Any], new: Mapping[str, Any]) -> list[Change]:
    """What turns `old` into `new`, in SETTINGS order."""
    out = []
    for name, spec in SETTINGS.items():
        if isinstance(spec, Value):
            a = {(): old[name]} if name in old else {}
            b = {(): new[name]} if name in new else {}
        else:
            a, b = _keyed(spec, old.get(name, ())), _keyed(spec, new.get(name, ()))
        out += [Change(name, "change" if k in a else "add", k, a.get(k), v)
                for k, v in b.items() if k not in a or a[k] != v]
        out += [Change(name, "remove", k, v, None) for k, v in a.items() if k not in b]
        if isinstance(spec, Rows) and spec.ordered:
            was, now = [k for k in a if k in b], [k for k in b if k in a]
            if was != now:
                out.append(Change(name, "order", (), [spec.show(b[k]) for k in was],
                                  [spec.show(b[k]) for k in now]))
    return out


def merge(old: Mapping[str, Any], new: Mapping[str, Any],
          picked: Iterable[Change]) -> dict[str, Any]:
    """`old` with only the picked differences from `diff(old, new)` applied.
    An added entry lands beside the neighbor it has in `new`."""
    out = dict(old)
    by_setting: dict[str, list[Change]] = {}
    for c in picked:
        by_setting.setdefault(c.setting, []).append(c)
    for name, changes in by_setting.items():
        spec = SETTINGS[name]
        if isinstance(spec, Value):
            out[name] = changes[0].new
            continue
        have, want = _keyed(spec, old.get(name, ())), _keyed(spec, new.get(name, ()))
        have |= {c.key: c.new for c in changes if c.kind == "change"}
        order = [k for k in have if not any(c.kind == "remove" and c.key == k for c in changes)]
        if any(c.kind == "order" for c in changes):
            place = {k: i for i, k in enumerate(want)}
            order.sort(key=lambda k: place.get(k, len(place)))
        added, before = {c.key for c in changes if c.kind == "add"}, None
        for k in want:
            if k in added:
                order.insert(order.index(before) + 1 if before else 0, k)
                have[k] = want[k]
            if k in have and k in order:
                before = k
        out[name] = [have[k] for k in order]
    return out


# --- storage -----------------------------------------------------------------

@dataclass(frozen=True)
class Stored:
    """What the database holds. `cfg` is what 0.29 stored from Ops, in env
    syntax. Only seeding reads it. `credentials` has each source's, encrypted,
    with a random revision that is new whenever the credential is."""
    seeded: bool = False
    doc: dict[str, Any] = field(default_factory=dict)
    cfg: dict[str, str] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)
    credentials: dict[str, tuple[str, str]] = field(default_factory=dict)
    # each config backup login's password, encrypted, with its revision (#356)
    login_secrets: dict[str, tuple[str, str]] = field(default_factory=dict)
    # each SNMP credential's secret parts, encrypted, the same way (#354)
    snmp_secrets: dict[str, tuple[str, str]] = field(default_factory=dict)
    # a plugin's entry still has a text that is a secret now; `doc` hasn't (`_settle`)
    loose: bool = False
    # when the first start of a stack install made the database (wizard.starting, #683)
    installed_at: float | None = None


def held_by_plugins(doc: Mapping[str, Any]) -> set[str]:
    """The sources whose entry is a plugin's. Such an entry can have the name
    of a built-in source, from before patchbay built it in. Until it goes, the
    name and the saved credential are the entry's."""
    return {e["source"] for e in doc.get("plugins", ())}


def _built_in_wins(doc: dict[str, Any]) -> dict[str, Any]:
    """`doc` without a plugin's entry whose name a built-in source has taken."""
    taken = {e["source"] for e in doc.get("sources", ())} & held_by_plugins(doc)
    return {**doc, "plugins": [e for e in doc["plugins"] if e["source"] not in taken]} \
        if taken else doc


def source_entries(doc: Mapping[str, Any]) -> list[dict]:
    """The entries that can have a credential in source_credentials: the
    built-in sources, and the plugins that declare settings."""
    return [e for name in SOURCE_SETTINGS for e in doc.get(name, ())]


def read(conn: sqlite3.Connection) -> Stored:
    """The stored settings. Raises sqlite3.Error or DeclarationReadError
    rather than leave out what it can't read. Never writes. All of it comes
    from one moment: a save in between could pair a new credential with the
    old certificate check."""
    if conn.in_transaction:
        return _read(conn)
    conn.execute("BEGIN")
    try:
        return _read(conn)
    finally:
        conn.rollback()


def _read(conn: sqlite3.Connection) -> Stored:
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "app_state" not in tables:
        return Stored()             # a database nothing has used yet
    rows = conn.execute("SELECT setting, entry, note FROM settings "
                        "ORDER BY setting, position").fetchall() if "settings" in tables else []
    mark = conn.execute("SELECT value FROM app_state WHERE key = ?", (SEEDED,)).fetchone()
    made = conn.execute("SELECT value FROM app_state WHERE key = ?",
                        (wizard.INSTALLED,)).fetchone()
    installed_at = wizard.installed_at(made[0]) if made else None
    if not rows and not mark:
        return Stored(cfg={k[4:]: v for k, v in conn.execute(
            "SELECT key, value FROM app_state WHERE key LIKE 'cfg:%'")},
            installed_at=installed_at)
    doc: dict[str, Any] = {}
    loose = False
    try:
        for name, entry, note in rows:
            spec, value = SETTINGS.get(name), json.loads(entry)
            if isinstance(spec, Value):
                doc[name] = spec.check(value)
            elif spec:      # a newer release's setting is left where it is
                if name == "plugins":       # never as text what is a secret now
                    loose = loose or without_secrets(value) != value
                    value = without_secrets(value)
                # a field that a newer release added is left there too
                _check_entry(spec, {f: value[f] for f in value if f in spec.fields})
                doc.setdefault(name, []).append({**value, **({"note": note} if note else {})})
        skipped = json.loads(mark[0])["skipped"] if mark else []
    except (ValueError, TypeError, KeyError) as e:
        raise DeclarationReadError(f"a stored setting is damaged: {e}") from e
    credentials = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT source, sealed, revision FROM source_credentials")} \
        if "source_credentials" in tables else {}
    snmp = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT name, sealed, revision FROM snmp_secrets")} if "snmp_secrets" in tables else {}
    if "sources" in doc or (credentials.keys() - held_by_plugins(doc)) & SOURCES.keys() \
            or conn.execute("SELECT 1 FROM app_state WHERE key = ?", (SOURCES_MOVED,)).fetchone():
        doc.setdefault("sources", [])
    return Stored(True, doc, {}, skipped, credentials, _login_secrets(conn, tables), snmp, loose,
                  installed_at)


def _initial(cfg: Mapping[str, str], env: Mapping[str, str],
             file: Mapping[str, Any] | None) -> tuple[dict[str, Any], list[str]]:
    """The settings a database starts with, and what couldn't be carried
    over. The file wins for each setting it contains. The rest is what the
    previous release had in effect: an env value, even an empty one, over
    one stored from Ops, and malformed entries left out."""
    doc, skipped = dict(file or {}), []
    for name, spec in SETTINGS.items():
        if name in doc or name == "sources" or isinstance(spec, Rows) and not spec.vars:
            continue        # the env file never had these
        typed = {v: env[v] if v in env else cfg.get(v, "") for v in spec.vars}
        value, problems = read_texts(name, typed)
        if problems and name == "poll_interval" and (
                isinstance(n := _number(problems[0].text), (int, float))
                and n > POLL_INTERVAL_MAX and n != float("inf")):
            value = POLL_INTERVAL_MAX
            skipped.append(f"{spec.var}: {problems[0].text!r} is over a day — "
                           f"using {POLL_INTERVAL_MAX}")
        elif problems and name == "snapshot_keep":
            # an unreadable spec pruned nothing; the default would start to
            value = "0"
            skipped.append(f"{spec.var}: {problems[0].text!r} {problems[0].why} — "
                           "keeping every snapshot")
        elif problems and isinstance(spec, Value):
            skipped.append(f"{spec.var}: {problems[0].text!r} {problems[0].why} — "
                           "using the default")
        else:
            skipped += [f"{p.var}: skipped malformed entry {p.text!r} ({p.why})"
                        for p in problems]
        doc[name] = value
    return _tidy(doc), skipped


def _tidy(doc: Mapping[str, Any]) -> dict[str, Any]:
    """Without unset settings, and in the order `read` returns."""
    if any("was" in d for d in doc.get("devices") or ()):   # an import's can be [], or its own
        doc = {**doc, "devices": [
            {k: v for k, v in d.items() if k != "was"} | ({"was": was} if (was := [
                n for n in d.get("was", ()) if n != d["name"]]) else {}) for d in doc["devices"]]}
    return {n: doc[n] for n in sorted(doc)
            if doc[n] is not None and (doc[n] != [] or n == "sources")}


def effective(stored: Stored, env: Mapping[str, str]) -> tuple[dict[str, Any], list[str]]:
    """The settings in force, with warnings. Before the first start has
    seeded the database, that is what seeding would store, so a reader that
    never writes (/healthz, the MCP server) sees the same settings. With a
    file that can't be used, they are the rest: good enough to show, but no
    poll runs on them (poll.current_settings), and nothing is pruned."""
    if stored.seeded:
        return stored.doc, []
    file, warnings = None, []
    try:
        file = site_file(env)
    except BadSettings as e:
        warnings = [f"{settings_file(env)}: {line}. {BLOCKED}" for line in e.errors]
        file = {"snapshot_keep": "0", "alert_snapshot_keep": 0, "config_keep": 0}
    doc, skipped = _initial(stored.cfg, env, file)
    if not src.editable(env):
        doc.pop("sources", None)        # the env file's count
    return doc, warnings + skipped


def _store(conn: sqlite3.Connection, old: Mapping[str, Any], new: Mapping[str, Any]) -> None:
    for name, spec in SETTINGS.items():
        if old.get(name) == new.get(name):
            continue
        conn.execute("DELETE FROM settings WHERE setting = ?", (name,))
        values = ([new[name]] if name in new else []) if isinstance(spec, Value) \
            else new.get(name, [])
        for i, e in enumerate(values):
            note = e.get("note") if isinstance(e, dict) else None
            if note:
                e = {k: v for k, v in e.items() if k != "note"}
            conn.execute("INSERT INTO settings (setting, position, entry, note) "
                         "VALUES (?, ?, ?, ?)", (name, i, json.dumps(e), note))


def _record(conn: sqlite3.Connection, who: str, rows: Iterable[tuple[str, Any, Any]]) -> None:
    ts = time.time()
    conn.executemany(
        "INSERT INTO settings_history (ts, who, setting, old, new) VALUES (?, ?, ?, ?, ?)",
        [(ts, who, name, *(None if v is None else json.dumps(v) for v in (old, new)))
         for name, old, new in rows])
    conn.execute("DELETE FROM settings_history WHERE id <= "
                 "(SELECT MAX(id) FROM settings_history) - ?", (HISTORY_KEEP,))


def _lines(old: Mapping[str, Any], new: Mapping[str, Any],
           changes: list[Change]) -> list[tuple[str, Any, Any]]:
    """History's lines for a change. `diff` pairs entries by key, which says
    too much when one entry changed its key, as a cable does that moves to
    another port, or when one of two entries with the same key is deleted. So
    if a single entry accounts for the whole difference, that is the line."""
    out = []
    for name in dict.fromkeys(c.setting for c in changes):
        lines = [(name, c.old, c.new) for c in changes if c.setting == name]
        if isinstance(SETTINGS[name], Rows):
            a, b = old.get(name, []), new.get(name, [])
            i = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
            if a[:i] + a[i + 1:] == b:
                lines = [(name, a[i], None)]
            elif b[:i] + b[i + 1:] == a:
                lines = [(name, None, b[i])]
            elif a[i + 1:] == b[i + 1:]:
                lines = [(name, a[i], b[i])]
        out += lines
    return out


def _mark(conn: sqlite3.Connection, skipped: list[str]) -> None:
    conn.execute("INSERT INTO app_state (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (SEEDED, json.dumps({"skipped": skipped})))


# --- sources ------------------------------------------------------------------

@dataclass(frozen=True)
class Held:
    """Why the sources are still in the env file, and the ones in use that
    can't move. Someone can decide to go on without those (`start_without`)."""
    why: str
    without: tuple[str, ...] = ()
    # every source that holds them is one of a managed engine that only the last
    # poll before an upgrade used: no service has it in its environment
    managed_only: bool = False

    def __str__(self) -> str:
        return self.why


def _polled(conn: sqlite3.Connection) -> Iterable[str]:
    """The sources the last poll used, or from before 0.27, which didn't
    record them, the ones with data."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "app_state" not in tables:
        return []
    names = db.saved_configured_sources(conn)
    if names is not None:
        return names
    raw = {r[0] for r in conn.execute("SELECT DISTINCT source FROM raw_payloads")} \
        if "raw_payloads" in tables else set()
    return sorted(raw | set(db.source_successes(conn)))


def env_lists(conn: sqlite3.Connection) -> dict[str, dict[str, bool]]:
    """{service: {source: whether its environment gives all of it}}, as each
    one last noted (note_env_sources). A row that can't be read names nothing."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    out: dict[str, dict[str, bool]] = {}
    for key, value in conn.execute(
            "SELECT key, value FROM app_state WHERE substr(key, 1, ?) = ?",
            (len(ENV_SOURCES), ENV_SOURCES)) if "app_state" in tables else ():
        try:
            names = json.loads(value)
        except ValueError:
            names = None
        out[key[len(ENV_SOURCES):]] = {
            n: bool(full) for n, full in names.items() if n in SOURCES
        } if isinstance(names, dict) else {}
    return out


def _known(conn: sqlite3.Connection) -> dict[str, dict[str, bool]]:
    """The sources that must not get lost in a move, by who has them. Before
    any service noted its own, as right after an upgrade, that is what the
    last poll used."""
    return env_lists(conn) or {EARLIER: {n: True for n in _polled(conn) if n in SOURCES}}


def sources_in_use(conn: sqlite3.Connection) -> set[str]:
    """The built-in sources that the services have or that the last poll used,
    while the env file owns them: a copy of the database doesn't have them."""
    if _has_moved(conn):
        return set()
    return {n for names in env_lists(conn).values() for n in names} | (set(_polled(conn)) & set(SOURCES))


def note_env_sources(conn: sqlite3.Connection, env: Mapping[str, str],
                     service: str = COMMAND) -> None:
    """Note which built-in sources this service's environment gives an
    address, until the database owns the sources: the other service can't see
    this environment, and must not move the sources without them (#672).

    Each service has a row of its own and replaces only that one, at each start
    and poll. So no service erases what another one has, a variable that
    someone removed goes with that service's next start, and what the stack's
    own engines give is never in a row. A command run by hand or by cron has
    a row too, never a service's.

    The first note after an upgrade also keeps what the last poll used, whose
    environment nobody noted, until both services have noted theirs. Without a
    poller it stays until someone goes on without: a command can't stand for
    a poller that may not have started yet. Commits any open transaction first, then its own write, under the write lock."""
    if conn.in_transaction:
        conn.commit()
    if not _note_is_due(conn, env, service):
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        write_env_sources(conn, env, service)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _has_moved(conn: sqlite3.Connection) -> bool:
    return bool(conn.execute("SELECT 1 FROM app_state WHERE key = ?", (SOURCES_MOVED,)).fetchone())


def _in_env(env: Mapping[str, str]) -> dict[str, bool]:
    fields = src.env_fields(env)
    return {n: src.complete(n, fields) for n, s in SOURCES.items() if fields[s.address]}


def _note_is_due(conn: sqlite3.Connection, env: Mapping[str, str], service: str) -> bool:
    """Also while an `earlier` row is left beside both services' own, as in a
    restored backup: nothing else would delete it."""
    lists = env_lists(conn)
    return not _has_moved(conn) and (lists.get(service) != _in_env(env)
                                     or {WEB, POLLER, EARLIER} <= set(lists))


def write_env_sources(conn: sqlite3.Connection, env: Mapping[str, str], service: str) -> None:
    """note_env_sources for a caller that holds the write lock. Never commits."""
    if not _note_is_due(conn, env, service):
        return
    lists = env_lists(conn)
    if not lists and (before := _known(conn)[EARLIER]):
        db.set_state(conn, ENV_SOURCES + EARLIER, json.dumps(before))
    db.set_state(conn, ENV_SOURCES + service, json.dumps(_in_env(env)))
    if {WEB, POLLER} <= {*lists, service}:
        conn.execute("DELETE FROM app_state WHERE key = ?", (ENV_SOURCES + EARLIER,))


HOLDERS = {WEB: "the web service", POLLER: "the poller",
           COMMAND: "a patchbay poll that someone or a timer ran"}


def _who_has(known: Mapping[str, Mapping[str, bool]], gone: list[str],
             env: Mapping[str, str]) -> str:
    """The sentences of why_not_moved about the sources in `gone`. Only a
    service that has all of a source is named for it, unless none does."""
    fields = src.env_fields(env)
    whole = {n for names in known.values() for n, full in names.items() if full}
    having = {who: [n for n in gone if n in known.get(who, ()) and (known[who][n] or n not in whole)]
              for who in HOLDERS}
    having = {who: names for who, names in having.items() if names}
    polled = [n for n in gone if not any(n in names for names in having.values())]
    has = [f"patchbay has polled {src.titles(polled)}"] if polled else []
    for who, names in having.items():
        for some, what in ((False, "{}"), (True, "part of {}")):
            if these := [n for n in names if (n not in whole) is some]:
                has.append(f"{HOLDERS[who]} has {what.format(src.titles(these))} in its environment")
    text = ", and ".join(has)
    it = "it" if len(gone) == 1 else "them"
    absent = [n for n in gone if not fields[SOURCES[n].address]]
    lacks = [f"has no address or credential for {it if absent == gone else src.titles(absent)}"] \
        if absent else []
    # half filled in here: the variables, not the values
    lacks += [f"doesn't have {' or '.join(v[0] for f, v in SOURCES[n].vars.items() if not fields[f])}"
              for n in gone if n not in absent]
    text = (f"{text[:1] if polled else text[:1].upper()}{text[1:]}, but this service "
            f"{' and '.join(lacks)}. Give both services the same environment.")
    restart = [HOLDERS[who] for who in having if who != COMMAND]
    if restart:
        text += (f" If you already removed {it} there, restart {' and '.join(restart)}.")
    return text


def why_not_moved(conn: sqlite3.Connection, env: Mapping[str, str],
                  run: Iterable[str] = ()) -> Held | None:
    """Why the sources must stay in the env file for now, although someone
    may edit them. Both services read the env file, but each has its own
    environment too, and one that lacks a source that another one noted
    (note_env_sources) must not declare it gone. Nor does one in use go because
    it can't be moved. Every move asks this under the write lock (_change).

    `run` names the sources whose engine patchbay runs and polls now. It
    changes only the words, which then don't offer to go on without such a
    source (#657): what holds, and what `without` lists, stay the same."""
    fields, problems = src.env_fields(env), src.from_env(env)[2]
    stuck = {n: why for n, why in problems.items() if src.complete(n, fields)}
    known = _known(conn)
    # one that is complete elsewhere must be complete here, too. One that isn't
    # was never polled, but it moves as far as it is filled in
    gone = sorted({n for names in known.values() for n, full in names.items()
                   if not (src.complete(n, fields) if full else fields[SOURCES[n].address])})
    if (stuck or gone) and not _file_decides(conn, env):
        why = []
        if stuck:
            why.append(f"{'. '.join(stuck.values())}. Fix that in your env file.")
        if gone:
            why.append(_who_has(known, gone, env))
        without = tuple(sorted({*stuck, *gone}))
        kept = [n for n in without if n in run and n not in stuck]
        dropped = [n for n in without if n not in kept]
        if dropped:
            why.append(f"If you don't need {src.titles(dropped)} anymore, go on without "
                       f"{'it' if len(dropped) == 1 else 'them'}.")
        if kept:
            one = len(kept) == 1
            why.append(f"patchbay runs the {'engine' if one else 'engines'} for "
                       f"{src.titles(kept)} and keeps polling {'it' if one else 'them'}. If you "
                       "don't use one of your own, go on with the managed "
                       f"{'engine' if one else 'engines'}.")
        noted = {n for who, names in env_lists(conn).items() if who != EARLIER for n in names}
        return Held(" ".join(why), without,
                    not stuck and set(gone) <= set(run) and not noted & set(gone))
    try:
        Vault(env).check(creatable=not holds_sealed(conn))
    except KeyProblem as e:
        return Held(str(e))
    return None


def yet_to_move(conn: sqlite3.Connection, env: Mapping[str, str]) -> bool:
    """Whether patchbay would move sources out of the env file, now or once
    nothing holds them there. Only for settings without `sources`."""
    if not src.editable(env):
        return False
    held = why_not_moved(conn, env)
    return bool(src.from_env(env)[0] or held and held.without)


def check_new_key(conn: sqlite3.Connection, env: Mapping[str, str], again: bool,
                  told: bool | None = None) -> None:
    """Raise KeyProblem where saving a secret would make a new key file while
    something in the database still needs the one that is missing. A new key
    is right only if the old one is gone for good, and patchbay can't tell. So
    someone has to say so: by entering `again` what the page says it can't
    read, or on the command line (`told`, None for a page). While the sources
    are on their way out of the env file, that isn't enough: they would be
    encrypted with the new key, and the old file, once back, couldn't read
    them, nor would the env file count."""
    vault = Vault(env)
    if vault.exists() or not holds_sealed(conn) or told:
        return
    lost = LOST.format(path=vault.path)
    if told is False:
        raise KeyProblem(lost + "add --new-key, and enter everything else that it encrypted again.")
    if "sources" not in read(conn).doc and yet_to_move(conn, env):
        raise KeyProblem(lost + DELETE_SEALED)
    if not again:
        raise KeyProblem(lost + "first enter something again that patchbay can't read "
                         "anymore, or delete all of that.")


LOST = "The key file {path} is missing. Put it back. If it's gone for good, "
# the command first: a device's SNMP credential goes only with the device
DELETE_SEALED = ("run patchbay settings export FILE and then patchbay settings import --new-key "
                 "FILE. That makes a new key file and changes no setting, and you then enter "
                 "again what patchbay can't read. Or delete what it encrypted: plugins, webhooks, "
                 "config backup logins, and SNMP credentials. Your data sources in the env file "
                 "wait for one of these.")


def _file_decides(conn: sqlite3.Connection, env: Mapping[str, str]) -> bool:
    """Whether the first start is still to come, and takes the sources from the
    settings file. Then the env file's don't matter, only the key does."""
    try:
        return not read(conn).seeded and "sources" in (site_file(env) or {})
    except BadSettings:
        return False


def file_with_sources(conn: sqlite3.Connection, env: Mapping[str, str]) -> str | None:
    """The settings file that the first start, still to come, takes the
    sources from, or None."""
    return str(settings_file(env)) if _file_decides(conn, env) else None


def starts_empty(conn: sqlite3.Connection, env: Mapping[str, str]) -> bool:
    """Whether nobody has the sources yet, and someone may add the first. Until
    they do, the database doesn't own them: on a new install, the other service
    may be the one whose environment has them."""
    return src.editable(env) and not src.from_env(env)[0] and not why_not_moved(conn, env)


def _take_over(conn: sqlite3.Connection, env: Mapping[str, str],
               file: list[dict] | None) -> tuple[list[dict], list[str]]:
    """Move the sources from the env file into the database, for good: from
    here on, their lines there do nothing (ADR-0005 rule 4). On the first
    start, a settings file that lists sources wins. Returns the entries, and
    what couldn't be moved. Raises KeyProblem, having written nothing."""
    vault = Vault(env)
    if not holds_sealed(conn):
        vault.create()
    elif not vault.exists():
        raise KeyProblem(LOST.format(path=vault.path) + DELETE_SEALED)
    vault.check()
    entries, credentials, problems = src.from_env(env)
    if file is not None:
        entries, credentials, problems = file, src.credentials_for(env, file), {}
    for e in entries:       # no built-in source has one yet: a plugin with its name can
        conn.execute("DELETE FROM source_credentials WHERE source = ?", (e["source"],))
        if credentials.get(e["source"]):
            _save_credential(conn, vault, e, credentials[e["source"]])
    db.set_state(conn, SOURCES_MOVED, "1")
    conn.execute("DELETE FROM app_state WHERE substr(key, 1, ?) = ?",
                 (len(ENV_SOURCES), ENV_SOURCES))
    return entries, list(problems.values())


def preview(conn: sqlite3.Connection, env: Mapping[str, str],
            ) -> tuple[dict[str, Any], Mapping[str, tuple[str, str]], Vault]:
    """What an edit would start from right now: the settings, Stored.credentials,
    and the vault that opens them. If the edit would first take the sources over,
    they are in it, under a key that is never saved. Writes nothing."""
    stored = read(conn)
    doc = effective(stored, env)[0]
    if "sources" in stored.doc or not src.editable(env):
        return doc, stored.credentials, Vault(env)
    if "sources" in doc:            # the first start's settings file
        Vault(env).check(creatable=not holds_sealed(conn))
        credentials = src.credentials_for(env, doc["sources"])
    elif why_not_moved(conn, env):
        return doc, stored.credentials, Vault(env)
    else:
        entries, credentials, _ = src.from_env(env)
        doc = {**doc, "sources": entries}
    vault, real = Scratch(), Vault(env)
    sealed = {e["source"]: (vault.seal(src.target(e), credentials[e["source"]]), "")
              for e in doc["sources"] if credentials.get(e["source"])}
    # the plugins' are in the database already
    for e in doc.get("plugins", ()):
        if e["source"] in stored.credentials:
            sealed[e["source"]] = stored.credentials[e["source"]]
            with contextlib.suppress(KeyProblem):
                sealed[e["source"]] = (vault.seal(src.target(e), real.open(
                    src.target(e), sealed[e["source"]][0])), "")
    return doc, sealed, vault


def _save_credential(conn: sqlite3.Connection, vault: Vault, entry: Mapping[str, Any],
                     credential: Mapping[str, str]) -> None:
    conn.execute("INSERT OR REPLACE INTO source_credentials (source, sealed, revision) "
                 "VALUES (?, ?, ?)", (entry["source"], vault.seal(src.target(entry), credential),
                                      secrets.token_hex(8)))


def merge_credentials(vault: Vault, saved: Mapping[str, tuple[str, str]],
                      old: Iterable[dict], new: Iterable[dict],
                      entered: Mapping[str, Mapping[str, str] | None],
                      ) -> tuple[dict[str, dict[str, str] | None], dict[str, dict[str, str]]]:
    """The credentials that going from `old` to `new` sources changes, None
    for one to delete, and those that only need encrypting again, because the
    certificate check became stricter. `entered` has the parts someone entered
    with the change, None in place of a part to delete it, and None to delete
    all of a saved one. Parts left out keep their saved
    value, but only where the saved credential already goes: ADR-0005 rule 5
    is enforced here, for every way to change a source, or NeedsCredential.
    What someone enters always counts as a change, even if it was the same:
    otherwise the page would tell them that they guessed right."""
    was, now = ({e["source"]: e for e in entries} for entries in (old, new))
    out: dict[str, dict[str, str] | None] = {n: None for n in saved if n in was and n not in now}
    again: dict[str, dict[str, str]] = {}
    for name, entry in now.items():
        given = entered.get(name, {})
        if given is None:
            out |= {name: None} if name in saved else {}
            continue
        if src.LOGIN in given and name in SOURCES:
            try:
                given = {**given, src.LOGIN: src.clean_login(name, given[src.LOGIN])}
            except ValueError:
                raise NeedsCredential(name) from None
        if name not in saved:
            if any(given.values()):
                out[name] = {k: v for k, v in given.items() if v is not None}
            continue
        # a credential whose source is gone can't be checked against it
        whole = name not in was or src.exposes(was[name], entry)
        if not given and not whole and src.target(was[name]) == src.target(entry):
            continue
        have: dict[str, str] = {}
        if not whole:
            try:
                have = vault.open(src.target(was[name]), saved[name][0])
            except KeyProblem:
                whole = True
        if whole and not given and src.plugin_fields(name) and not src.plugin_secrets(name):
            # this version of the plugin takes no secret: nobody could enter
            # one, and what an earlier version saved must not follow
            out[name] = None
            continue
        if whole and (not given or src.missing_parts(name, given)):
            raise NeedsCredential(name)
        if given:       # None: someone removed that part, which only a plugin's form offers
            out[name] = {k: v for k, v in {**have, **given}.items() if v is not None} or None
        else:
            again[name] = have
    return out, again


def new_credentials(vault: Vault, saved: Mapping[str, tuple[str, str]], old: Iterable[dict],
                    new: Iterable[dict], found: Mapping[str, Mapping[str, str]],
                    ) -> dict[str, Mapping[str, str]]:
    """The ones in `found` that aren't saved already, for the command line:
    an import that a job repeats changes nothing the second time."""
    was, now = ({e["source"]: e for e in entries} for entries in (old, new))
    out = dict(found)
    for name in found:
        if name in saved and name in was and not src.exposes(was[name], now[name]):
            with contextlib.suppress(KeyProblem):
                have = vault.open(src.target(was[name]), saved[name][0])
                if {**have, **found[name]} == have:
                    del out[name]
    return out


# --- the SNMP credentials' secrets (#354) -----------------------------------------

def snmp_purpose(name: str) -> list[str]:
    """What an SNMP credential's secret is encrypted for: that credential."""
    return ["snmp", name]


ROTATION = ("The SNMP credential {name} is in use, and the monitoring engine keeps its own copy for "
            "each device. Change its secret on Settings, under SNMP credentials: the engine checks "
            "each device with the new secret and changes it there first. To change its "
            "version, user, level, or protocols, add a new credential.")


def _snmp_shape(e: Mapping[str, Any]) -> dict[str, Any]:
    """An SNMP credential's entry without what changes nothing in the engine."""
    return {k: v for k, v in e.items() if k != "note" and k not in SNMP_SECRET_ENV.values()}


def _device_edits(old: Mapping[str, Any], new: Mapping[str, Any],
                  renamed: tuple[str, str] | None = None) -> None:
    """Refuse an edit of a device, and a new device with problems: the engine
    would keep the old address and credential. Its note and its `polling`
    (#552) may change. Its credential changes only after the engine changed it
    (save_device_snmp, #748), and its name only with `renamed` (#747)."""
    was = {d["name"]: d for d in old.get("devices", ())}
    if renamed:         # in the engine too (#747)
        was[renamed[1]] = {**was.pop(renamed[0]), "name": renamed[1]}
    loose = {"note": None, "polling": None, "was": None}
    for d in new.get("devices", ()):
        if d["name"] in was and {**was[d["name"]], **loose} != {**d, **loose}:
            raise DevicesRefused(f"The device {d['name']} would change its address or its SNMP "
                                 "credential. To change its credential, select Edit on Settings > "
                                 "Devices. To change its address, delete it, and add it again.")
    if problem := first_problem(new):
        raise DevicesRefused(problem)


def _sync_snmp(conn: sqlite3.Connection, vault: Vault, saved: Mapping[str, tuple[str, str]],
               old: Mapping[str, Any], new: Mapping[str, Any],
               entered: Mapping[str, Mapping[str, str]],
               may_create: Callable[[bool], None]) -> list[Change]:
    """Save the secrets entered for SNMP credentials, and delete those of the
    credentials that are gone or need theirs again. A credential that devices
    used before and still use keeps its shape, and its secret once one is
    saved (ROTATION): the engine keeps its own copy.
    Returns history's lines, which say only what happened."""
    was = {e["name"]: e for e in old.get("snmp_credentials", ())}
    now = {e["name"]: e for e in new.get("snmp_credentials", ())}
    used = ({d["snmp"] for d in old.get("devices", ()) if "snmp" in d}
            & {d["snmp"] for d in new.get("devices", ()) if "snmp" in d})
    drop, out = [n for n in saved if n not in now], []
    for name, e in now.items():
        given = entered.get(name)
        reshaped = name in was and _snmp_shape(was[name]) != _snmp_shape(e)
        if name in used and (reshaped or (given is not None and name in saved)):
            raise DevicesRefused(ROTATION.format(name=name))
        if given is not None:
            try:
                secret = check_snmp_secret(e, given)
            except BadField as problem:
                raise DevicesRefused(f"SNMP credential {name}: {problem.field.replace('_', ' ')} "
                                     f"{problem.why}.") from None
            may_create(name in saved)
            vault.create()      # someone is entering a secret: they need a key
            conn.execute("INSERT OR REPLACE INTO snmp_secrets (name, sealed, revision) "
                         "VALUES (?, ?, ?)", (name, vault.seal(snmp_purpose(name), secret),
                                              secrets.token_hex(8)))
            out.append(Change(SNMP_SECRET, "credential", (name,), None,
                              {"name": name, "what": "saved"}))
        elif reshaped and name in saved:
            drop.append(name)
            out.append(Change(SNMP_SECRET, "credential", (name,), None,
                              {"name": name, "what": "deleted"}))
    conn.executemany("DELETE FROM snmp_secrets WHERE name = ?", [(n,) for n in drop])
    return out


def save_rotated_snmp(conn: sqlite3.Connection, name: str, shape: Mapping[str, Any],
                      sealed: str) -> bool:
    """Save the secret that the monitoring engine changed for the devices
    that use the SNMP credential `name` (#415, snmp_rotation.py), sealed for
    it, in the caller's transaction. Only while the credential is there with
    the shape it had when the change was asked for. Returns whether it saved
    it. The caller records the history's line."""
    entry = next((e for e in read(conn).doc.get("snmp_credentials", ()) if e["name"] == name),
                 None)
    if entry is None or _snmp_shape(entry) != dict(shape):
        return False
    conn.execute("INSERT OR REPLACE INTO snmp_secrets (name, sealed, revision) VALUES (?, ?, ?)",
                 (name, sealed, secrets.token_hex(8)))
    return True


def save_device_snmp(conn: sqlite3.Connection, who: str, was: Mapping[str, Any], name: str,
                     shape: Mapping[str, Any], revision: str | None) -> bool:
    """Save the SNMP credential `name` that the monitoring engine gave a device
    (#748, snmp_rotation.py), and history's line, in the caller's transaction.
    Only while the device still has the name, address, and credential in `was`,
    and the credential the shape and secret that the engine got. Returns
    whether it saved it."""
    stored = read(conn)
    doc = stored.doc
    entry = next((e for e in doc.get("snmp_credentials", ()) if e["name"] == name), None)
    if (entry is None or _snmp_shape(entry) != dict(shape)
            or stored.snmp_secrets.get(name, (None, None))[1] != revision):
        return False
    new = {**doc, "devices": [
        {**d, "snmp": name} if all(d.get(k) == was[k] for k in ("name", "address", "snmp")) else d
        for d in doc.get("devices", ())]}
    if new["devices"] == doc.get("devices"):
        return False
    _store(conn, doc, new)
    _record(conn, who, _lines(doc, new, diff(doc, new)))
    return True


def snmp_secret(vault: Vault, stored: Stored, name: str) -> dict[str, str] | None:
    """An SNMP credential's secret parts, None when none is saved. Raises
    KeyProblem when it can't be decrypted."""
    if name not in stored.snmp_secrets:
        return None
    return vault.open(snmp_purpose(name), stored.snmp_secrets[name][0])


# a new secret with a part left empty, and a saved one that can't be read
ENTER_EACH = "patchbay can't read the saved secret, so enter each password."


def fill_snmp_secret(vault: Vault, stored: Stored, entry: Mapping[str, Any],
                     given: Mapping[str, str]) -> dict[str, str]:
    """A new secret for a saved SNMP credential, with each part that was left
    empty as it is saved (#695). With every part empty, or none, nothing is
    read. A part that isn't saved either stays empty, for check_snmp_secret to
    refuse. Raises KeyProblem when it needs the saved secret and can't read it."""
    out = {p: given.get(p) or "" for p in snmp_parts(entry)}
    if any(out.values()) and not all(out.values()):
        saved = snmp_secret(vault, stored, entry["name"]) or {}
        out = {p: v or saved.get(p, "") for p, v in out.items()}
    return out


def new_snmp_secrets(vault: Vault, stored: Stored, found: Mapping[str, Mapping[str, str]]
                     ) -> dict[str, Mapping[str, str]]:
    """The ones in `found` that differ from what is saved, for the command
    line: an import that a job repeats changes nothing the second time."""
    out = dict(found)
    for name in found:
        with contextlib.suppress(KeyProblem):
            if snmp_secret(vault, stored, name) == dict(found[name]):
                del out[name]
    return out


def credential_changes(merged: Mapping[str, dict | None],
                       new: Iterable[dict]) -> list[Change]:
    """merge_credentials' answer as changes to show and record. A credential
    deleted with its source needs no line of its own."""
    still = {e["source"] for e in new}
    return [Change(CREDENTIAL, "credential", (name,), None,
                   {"source": name, "what": "deleted" if c is None else "saved"})
            for name, c in merged.items() if name in still]


def change(conn: sqlite3.Connection, env: Mapping[str, str], who: str,
           edit: Callable[[dict[str, Any]], Mapping[str, Any]],
           settles: Iterable[str] = ()) -> list[Change]:
    """Replace the settings with edit(settings), and record who changed
    what. The read, the edit, and the write share one transaction under the
    write lock, so two writers can't lose each other's changes. The first
    call on a database seeds it in that same transaction (`ensure`).
    What the first start left out of a setting stays listed until someone
    deals with it: by giving a one-value setting its value, or through
    `settles`, which names whole settings, or single lines of that list.
    Adding one cable doesn't deal with another one that was left out.
    An edit that touches a data source is SourcesLocked (`change_sources`).
    Commits any open transaction first; on an error, nothing is written.
    The caller has run db.init."""
    return _change(conn, env, who, lambda doc, saved: (edit(doc), {}), settles, False)


def change_sources(conn: sqlite3.Connection, env: Mapping[str, str], who: str,
                   edit: Callable[[dict[str, Any], Mapping[str, tuple[str, str]]],
                                  tuple[Mapping[str, Any], Mapping[str, Mapping | None]]],
                   settles: Iterable[str] = (),
                   logins: Mapping[str, str | None] | None = None, *, devices: bool = False,
                   snmp: Callable[[dict, dict, Stored], Mapping[str, Mapping[str, str]]]
                   | None = None, new_key: bool | None = None) -> list[Change]:
    """`change` for a caller that may also change the data sources: it has
    checked src.editable, or it is the command line. `edit` gets the settings
    and Stored.credentials, and returns the new settings and the credentials
    entered with them (`merge_credentials`). Raises SourcesLocked while the
    env file still owns the sources, and NeedsCredential. `logins` has the
    login passwords to save with the change (`apply_logins`); the edit may
    fill it, since it runs first. With `devices`, the command line may change
    the devices too, and `snmp(old, new, stored)` gives the SNMP secrets to
    save (`change_devices`). `new_key` is `check_new_key`'s `told`."""
    return _change(conn, env, who, edit, settles, True, logins=logins, devices=devices,
                   snmp=snmp, new_key=new_key)


def change_logins(conn: sqlite3.Connection, env: Mapping[str, str], who: str,
                  edit: Callable[[dict[str, Any], Mapping[str, tuple[str, str]]],
                                 tuple[Mapping[str, Any], Mapping[str, str | None]]],
                  ) -> list[Change]:
    """`change` for an edit of the config backup logins (#356): `edit` gets
    the settings and Stored.login_secrets, and returns the new settings and
    the passwords entered with them, by login, None to remove one. Like a
    source's credential, a login's password is never in the settings."""
    entered: dict[str, str | None] = {}

    def wrapped(doc: dict[str, Any], _: Mapping) -> tuple[Mapping[str, Any], dict]:
        new, typed = edit(doc, _login_secrets(conn))
        entered.update(typed)
        return new, {}
    return _change(conn, env, who, wrapped, (), False, logins=entered)


def change_devices(conn: sqlite3.Connection, env: Mapping[str, str], who: str,
                   edit: Callable[[dict[str, Any]], Mapping[str, Any]],
                   entered: Mapping[str, Mapping[str, str]] | None = None,
                   renamed: tuple[str, str] | None = None) -> list[Change]:
    """`change` for a caller that may change the devices and their SNMP
    credentials (#354): a signed-in session on Settings, after it checked that
    the stack runs the monitoring engine, or adoption (#359), which only adds
    to patchbay's list. `entered` has the secrets typed for SNMP credentials,
    by name. `renamed`: the edit renames that device (#747, device_rename.py).
    Raises DevicesRefused, and SourcesLocked for an edit of a data source."""
    return _change(conn, env, who, lambda doc, saved: (edit(doc), {}), (), False,
                   devices=True, snmp=lambda old, new, stored: entered or {}, renamed=renamed)


def change_devices_logins(conn: sqlite3.Connection, env: Mapping[str, str], who: str,
                          edit: Callable[[dict[str, Any], Mapping[str, tuple[str, str]]],
                                         tuple[Mapping[str, Any],
                                               Mapping[str, "str | Typed | None"]]],
                          ) -> list[Change]:
    """`change_devices` and `change_logins` in one change (#552): a device
    added on Settings with its config backup login, or a device's switch.
    `edit` gets what change_logins's does and returns the same."""
    entered: dict[str, str | Typed | None] = {}

    def wrapped(doc: dict[str, Any], _: Mapping) -> tuple[Mapping[str, Any], dict]:
        new, typed = edit(doc, _login_secrets(conn))
        entered.update(typed)
        return new, {}
    return _change(conn, env, who, wrapped, (), False, logins=entered, devices=True)


def start_without(conn: sqlite3.Connection, env: Mapping[str, str], who: str,
                  names: Iterable[str]) -> None:
    """Take the sources over without `names`, because someone who may edit
    sources said so. Raises SourcesLocked if those aren't, or are no longer,
    the ones that can't move (Held.without), and KeyProblem."""
    _change(conn, env, who, lambda doc, saved: (doc, {}), (), False, tuple(sorted(names)))


def _change(conn, env, who, edit, settles, may_change_sources: bool,
            without: tuple[str, ...] = (), logins: Mapping[str, str | None] | None = None,
            devices: bool = False,
            snmp: Callable[[dict, dict, Stored], Mapping[str, Mapping[str, str]]] | None = None,
            new_key: bool | None = None, renamed: tuple[str, str] | None = None) -> list[Change]:
    def may_create(again: bool) -> None:
        check_new_key(conn, env, again, new_key)

    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        stored = read(conn)
        if (stored.loose or history_is_loose(conn)) and _settle(conn, env):
            stored = read(conn)
        doc, skipped, file, from_env = stored.doc, stored.skipped, None, {}
        if not stored.seeded:
            doc, skipped = _initial(stored.cfg, env, site_file(env))
            file = doc.pop("sources", None)
            # the first start's settings file: its logins' passwords come from
            # the environment, as its sources' credentials do
            from_env, left = login_secrets_from_env(env, doc.get("logins", ()))
            skipped = skipped + left + drop_enable_alone(from_env)
        moved, empty = None, False
        if "sources" not in doc and src.editable(env):
            held = None if file is not None else why_not_moved(conn, env)
            if without and (file is not None or not held or held.without != without):
                raise SourcesLocked("What can't move changed since you opened this page. "
                                    "Reload it, and then decide again.")
            empty = file is None and may_change_sources and starts_empty(conn, env)
            move = file is not None or without or not held and src.from_env(env)[0]
        elif without:
            raise SourcesLocked("The sources have already moved. Reload this page.")
        else:
            move = False
        if move:
            try:
                moved, left = _take_over(conn, env, file)
                doc, skipped = _tidy(_built_in_wins({**doc, "sources": moved})), skipped + left
            except KeyProblem:
                # why_not_moved says so. But the file counts only on the first
                # start, so with its sources waiting, this isn't it yet
                if file is not None or without:
                    raise
        if not stored.seeded:
            _store(conn, {}, doc)
            _mark(conn, skipped)    # so an emptied database isn't seeded again
            if any(v != [] for v in doc.values()):
                used = stored.cfg or conn.execute(
                    "SELECT 1 FROM app_state WHERE key = 'last_poll'").fetchone()
                _record(conn, "upgrade" if used else FIRST_START, [("*", None, doc)])
            # ... and so do its plugins (#644)
            found, left = plugin_secrets_from_env(env, doc.get("plugins", ()))
            for e in doc.get("plugins", ()):
                if e["source"] in found:
                    may_create(False)
                    Vault(env).create()
                    _save_credential(conn, Vault(env), e, found[e["source"]])
            if found:
                _record(conn, FIRST_START, [(c.setting, None, c.new) for c in
                                            credential_changes(found, doc["plugins"])])
            if left:
                skipped = skipped + left
                _mark(conn, skipped)
            # the settings file's SNMP credentials take their secrets from the
            # environment, as its sources do
            found = snmp_from_env(env, doc.get("snmp_credentials", ()))
            if found:
                _record(conn, FIRST_START, [(c.setting, None, c.new) for c in _sync_snmp(
                    conn, Vault(env), {}, {}, doc, found, may_create)])
        elif moved is not None:
            _store(conn, stored.doc, doc)
            _mark(conn, skipped)
            _record(conn, ENV_FILE, [("sources", None, e) for e in moved])
        fresh = read(conn)
        saved, vault = fresh.credentials, Vault(env)
        if empty:
            doc = {**doc, "sources": []}
        new, entered = edit(doc, saved)
        new = _tidy(_built_in_wins(new))
        if empty and new.get("sources"):
            skipped = skipped + _take_over(conn, env, None)[1]
            _mark(conn, skipped)
        elif empty:             # nobody added one, so nobody owns them yet
            doc, new = ({n: v for n, v in d.items() if n != "sources"} for d in (doc, new))
        changes = diff(doc, new)
        if any(c.setting in DEVICE_SETTINGS for c in changes):
            if not devices:
                raise SourcesLocked("Devices and SNMP credentials change only from a signed-in "
                                    "session, on Settings, or with patchbay settings import.")
            _device_edits(doc, new, renamed)
            if not renamed:
                from . import device_rename     # it imports this module

                if why := device_rename.claimed(conn, new):
                    raise DevicesRefused(why)
        merged, again = merge_credentials(vault, saved, source_entries(doc),
                                          source_entries(new), entered)
        plugins = held_by_plugins(doc) - {e["source"] for e in new.get("sources", ())}
        built_in = (("sources" in new) != ("sources" in doc)
                    or any(n in SOURCES and n not in plugins for n in (*entered, *merged))
                    or any(c.setting == "sources" for c in changes))
        if entered or merged or built_in or any(c.setting in SOURCE_SETTINGS for c in changes):
            if not may_change_sources:
                raise SourcesLocked("Data sources can't be changed here.")
            if built_in and ("sources" not in doc or "sources" not in new):
                raise SourcesLocked("Data sources are in your env file.")
        _store(conn, doc, new)
        if any(c.setting == "device_roles" for c in changes):
            chosen_roles.apply(conn)
        if any(merged.values()):
            may_create(any(c and n in saved for n, c in merged.items()))
        for entry in source_entries(new):
            if merged.get(entry["source"]):
                vault.create()      # someone is entering a credential: they need one
                _save_credential(conn, vault, entry, merged[entry["source"]])
            elif entry["source"] in again:
                _save_credential(conn, vault, entry, again[entry["source"]])
        conn.executemany("DELETE FROM source_credentials WHERE source = ?",
                         [(n,) for n, c in merged.items() if c is None])
        secret = credential_changes(merged, source_entries(new))
        secret += apply_logins(conn, vault, doc, new, {**from_env, **(logins or {})},
                                may_create, renamed)
        secret += _sync_snmp(conn, vault, fresh.snmp_secrets, doc, new,
                             snmp(doc, new, fresh) if snmp else {}, may_create)
        if changes or secret:
            _record(conn, who, _lines(doc, new, changes)
                    + [(c.setting, None, c.new) for c in secret])
        settles = {*settles, *(c.setting for c in changes
                               if isinstance(SETTINGS[c.setting], Value))}
        left = [s for s in skipped if not settles & {s, left_out_of(s)}]
        if left != skipped:
            _mark(conn, left)
        conn.commit()
        return changes + secret
    except BaseException:
        conn.rollback()
        raise


def _settle(conn: sqlite3.Connection, env: Mapping[str, str]) -> bool:
    """Encrypt each text that an installed plugin now calls a secret (#644),
    and take it out of the entry and the history, in the caller's transaction.
    The plugin keeps working, and what was saved goes nowhere new. Returns
    whether every one could be: with a key or a credential that can't be read,
    the text stays where it is, and nothing shows or uses it (`_read`)."""
    done, changed, vault = True, False, Vault(env)
    conn.execute("PRAGMA secure_delete = ON")
    credentials = read(conn).credentials
    for position, text in conn.execute(
            "SELECT position, entry FROM settings WHERE setting = 'plugins'").fetchall():
        was = json.loads(text)
        now = without_secrets(was)
        if now == was:
            continue
        name = was["source"]
        text = {k: v for k, v in was["settings"].items()
                if k not in now["settings"] and isinstance(v, str) and v}
        try:
            have = {}
            if name in credentials:
                have = vault.open(src.target(was), credentials[name][0])
            if text or have:
                if not holds_sealed(conn):
                    vault.create()
                _save_credential(conn, vault, now, {**have, **text})
        except KeyProblem:
            done = False
            continue
        conn.execute("UPDATE settings SET entry = ? WHERE setting = 'plugins' AND position = ?",
                     (json.dumps(now), position))
        _record(conn, PLUGIN_CHANGED, [(CREDENTIAL, None, {"source": name, "what": "saved"})])
        changed = True
    for row, name, *sides in conn.execute(
            "SELECT id, setting, old, new FROM settings_history "
            "WHERE setting IN ('plugins', '*')").fetchall():
        with contextlib.suppress(ValueError, TypeError, KeyError, AttributeError):
            old, new = (_history_without_secrets(name, v) for v in sides)
            if [old, new] != sides:
                conn.execute("UPDATE settings_history SET old = ?, new = ? WHERE id = ?",
                             (old, new, row))
                changed = True
    if changed:     # vault.clean_up rewrites the database: an old page can still have it
        db.set_state(conn, CLEANUP, "1")
    return done


def history_is_loose(conn: sqlite3.Connection) -> bool:
    """Whether the history has a text that is a secret now. The entry that it
    was in can be gone, so `Stored.loose` doesn't say. Not in `read`, which
    every page calls: `history` shows none of it meanwhile."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    for name, *sides in conn.execute(
            "SELECT setting, old, new FROM settings_history WHERE setting IN ('plugins', '*')") \
            if "settings_history" in tables else ():
        with contextlib.suppress(ValueError, TypeError, KeyError, AttributeError):
            if [_history_without_secrets(name, v) for v in sides] != sides:
                return True
    return False


def _history_without_secrets(name: str, text: str | None) -> str | None:
    """One side of a history line, without a text that is a secret now."""
    if text is None:
        return None
    value = json.loads(text)
    now = without_secrets(value) if name == "plugins" else {
        **value, **({"plugins": [without_secrets(e) for e in value["plugins"]]}
                    if value.get("plugins") else {})}
    return text if now == value else json.dumps(now)


_NAME_IN = {"devices": "name", "device_logins": "device"}


def _renamed(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """Whether a history line only renamed a device (#747)."""
    def rest(e: Mapping[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in e.items() if k not in ("name", "device", "was", "note")}
    return rest(a) == rest(b) and a != b


def paused_since(conn: sqlite3.Connection) -> dict[tuple[str, str], float]:
    """When each device's polling or backups were last paused, from the
    settings history: by (setting, device). A pause older than the history
    that Settings keeps has no time."""
    out: dict[tuple[str, str], float] = {}
    for ts, setting, old, new in conn.execute(
            "SELECT ts, setting, old, new FROM settings_history "
            "WHERE setting IN ('devices', 'device_logins') ORDER BY id"):
        try:
            a, b = (json.loads(v) if v else None for v in (old, new))
        except ValueError:
            continue
        if not isinstance(b, dict):
            continue
        key = b.get("name") if setting == "devices" else b.get("device")
        now = b.get("polling") == "paused" if setting == "devices" else bool(b.get("paused"))
        before = isinstance(a, dict) and (a.get("polling") == "paused" if setting == "devices"
                                          else bool(a.get("paused")))
        if isinstance(key, str) and now and not before:
            out[(setting, key)] = ts
        elif now and _renamed(a, b) and (setting, a[_NAME_IN[setting]]) in out:
            out[(setting, key)] = out.pop((setting, a[_NAME_IN[setting]]))
    return out


# --- config backup logins (#356) -----------------------------------------------
# A login's password is encrypted for the devices it goes to: each one's name
# and address (ADR-0007: a saved password goes only where someone signed in sends it).
# On the forms, giving the login another device opens the saved password and
# encrypts it again for that one too (#746). An import never does: the device
# waits until its own form is saved, or the password comes from the environment.
# Taking a device away encrypts it again for the rest.

def login_targets(doc: Mapping[str, Any], name: str) -> list[list[str]]:
    """The devices that the login `name` goes to, each [name, address]. A
    device without an address goes nowhere."""
    addresses = {d["name"]: d["address"] for d in doc.get("devices", ())}
    return sorted([e["device"], addresses[e["device"]]] for e in doc.get("device_logins", ())
                  if e["login"] == name and e["device"] in addresses)


def login_purpose(name: str, targets: list[list[str]]) -> list[Any]:
    return ["login", name, targets]


ENABLE = "enable password"      # a history line's word for a login's enable password (#426)


@dataclass(frozen=True)
class Typed:
    """What someone entered for a login, when it is more than a password
    (#426): the password (None keeps the saved one), and the enable password:
    a new one, `drop_enable` to remove the saved one, or neither to keep it.
    An `entered` mapping may also hold a plain password, or None to remove
    the login's secrets.

    Only the forms set the other two (#746): `saved_as` is the login's name
    before the change, whose saved secrets go on under the name that it has
    now, and `gives` names the devices that get the saved password with this
    change. Another device that waits for it still does."""
    password: str | None = None
    enable: str | None = None
    drop_enable: bool = False
    gives: tuple[str, ...] = ()
    saved_as: str | None = None

    def __repr__(self) -> str:      # never a secret through a repr
        return (f"Typed(password={'...' if self.password else None}, "
                f"enable={'...' if self.enable else None}, drop_enable={self.drop_enable}, "
                f"gives={self.gives}, saved_as={self.saved_as})")


def _typed(value: "str | Typed") -> Typed:
    return value if isinstance(value, Typed) else Typed(password=value)


def _enable_stays(t: Typed, enable: str | None) -> bool:
    """Whether a new password comes from an import that says nothing about
    the login's saved enable password. That one then stays, and goes to no
    other device (ADR-0007), so neither does the password: the two are
    sealed for the same devices."""
    return (t.saved_as is None and t.password is not None and t.enable is None
            and not t.drop_enable and enable is not None)


def login_goes(entered: "str | Typed | None", targets: list[list[str]],
               was_for: list[list[str]] | None, enable: str | None = None) -> list[list[str]]:
    """The devices, of a login's `targets`, that its password goes to once
    `entered` is saved: apply_logins encrypts it for these, and Settings asks
    about the ones on the internet first (login_view.confirm_public, #673).
    `was_for` is what the saved password went to, or None without one that
    patchbay can read, and `enable` the saved enable password."""
    if entered is None:
        return []
    t = _typed(entered)
    if t.password is not None and not _enable_stays(t, enable):
        return targets
    return [x for x in targets if x in (was_for or ()) or x[0] in t.gives]


def open_login(vault: Vault, name: str, sealed: str) -> tuple[list[list[str]], str]:
    """A login's password and the devices it was saved for, or KeyProblem."""
    return open_login_all(vault, name, sealed)[:2]


def open_login_all(vault: Vault, name: str, sealed: str
                   ) -> tuple[list[list[str]], str, str | None]:
    """A login's password, its enable password or None (#426), and the
    devices both were saved for, or KeyProblem."""
    was_for, value = vault.reveal(sealed)
    if (not isinstance(was_for, list) or len(was_for) != 3 or was_for[:2] != ["login", name]
            or not isinstance(value, dict) or not isinstance(value.get("password"), str)
            or not isinstance(value.get("enable", ""), str)):
        raise KeyProblem("The saved password is for another login.")
    return [list(t) for t in was_for[2]], value["password"], value.get("enable") or None


def _login_secrets(conn: sqlite3.Connection,
                   tables: set[str] | None = None) -> dict[str, tuple[str, str]]:
    if tables is None:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    return {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT name, sealed, revision FROM login_secrets")} if "login_secrets" in tables else {}


def _seal_login(conn: sqlite3.Connection, vault: Vault, name: str,
                targets: list[list[str]], password: str, enable: str | None = None) -> None:
    value = {"password": password, **({"enable": enable} if enable else {})}
    conn.execute("INSERT OR REPLACE INTO login_secrets (name, sealed, revision) VALUES (?, ?, ?)",
                 (name, vault.seal(login_purpose(name, targets), value),
                  secrets.token_hex(8)))


def _secret_line(name: str, what: str, secret: str = "password") -> Change:
    return Change(LOGIN_SECRET, "credential", (name,), None,
                  {"login": name, "what": what, **({"secret": secret} if secret != "password"
                                                   else {})})


def typed_lines(name: str, value: "str | Typed") -> list[Change]:
    """The history's lines for what was entered for a login: never a value."""
    t = _typed(value)
    return ([_secret_line(name, "saved")] if t.password is not None else []) + (
        [_secret_line(name, "saved", ENABLE)] if t.enable is not None else
        [_secret_line(name, "deleted", ENABLE)] if t.drop_enable else [])


def apply_logins(conn: sqlite3.Connection, vault: Vault, old: Mapping[str, Any],
                 new: Mapping[str, Any], entered: Mapping[str, "str | Typed | None"],
                 may_create: Callable[[bool], None],
                 renamed: tuple[str, str] | None = None) -> list[Change]:
    """Save, remove, and narrow the login passwords that going from `old` to
    `new` calls for, and return a line for each one entered or removed. A
    password whose login is gone goes with it. One that can't be decrypted
    stays as it is. Never writes a password anywhere else.

    A login's enable password (#426) is sealed with its password, for the
    same devices. An import never sends a saved one further (ADR-0007). So
    when one enters only the password of a login that has both, a device that
    the saved ones weren't for waits for them (`_enable_stays`). On a form,
    the enable password goes with the password.

    `renamed`: a device's old and new name (#747). A password that was sealed
    for it at its address is sealed for it there under the new name, and one
    that it waits for still isn't."""
    saved, out = _login_secrets(conn), []
    names = [e["name"] for e in new.get("logins", ())]
    conn.executemany("DELETE FROM login_secrets WHERE name = ?",
                     [(n,) for n in saved if n not in names])
    for name in names:
        targets = login_targets(new, name)
        if name in entered:
            if entered[name] is None:
                if name in saved:
                    conn.execute("DELETE FROM login_secrets WHERE name = ?", (name,))
                    out.append(_secret_line(name, "deleted"))
                continue
            t = _typed(entered[name])
            was_for, old_password, old_enable = None, None, None
            was = t.saved_as or name
            if was in saved:
                try:
                    was_for, old_password, old_enable = open_login_all(vault, was, saved[was][0])
                except KeyProblem:
                    # never drop one that the form said it keeps
                    if t.saved_as and t.password is None:
                        raise
            if t.password is None and old_password is None:
                continue        # an enable password alone goes nowhere
            password = check_login_part(t.password) if t.password is not None else old_password
            going = login_goes(t, targets, was_for, old_enable)
            enable = (check_login_part(t.enable) if t.enable is not None
                      else None if t.drop_enable else old_enable)
            lines = typed_lines(name, Typed(t.password, t.enable))
            if old_enable is not None and enable is None:
                lines.append(_secret_line(name, "deleted", ENABLE))
            if t.password is None:      # where the saved one goes on to
                kept = f"password and {ENABLE}" if enable and t.enable is None else "password"
                if was != name:
                    lines.append(_secret_line(name, f"kept from the login {was}", kept))
                if to := [f"{n} at {a}" for n, a in going if [n, a] not in was_for]:
                    lines.append(_secret_line(name, f"given to {', '.join(to)}", kept))
            may_create(was in saved)
            vault.create()      # someone is entering a password: they need one
            _seal_login(conn, vault, name, going, password, enable)
            out += lines
        elif name in saved:
            try:
                was_for, password, enable = open_login_all(vault, name, saved[name][0])
            except KeyProblem:
                continue
            if renamed:
                was_for = [[renamed[1], a] if n == renamed[0] else [n, a] for n, a in was_for]
            kept = [t for t in was_for if t in targets]
            if kept != was_for or renamed:
                _seal_login(conn, vault, name, kept, password, enable)
    return out


def login_secrets_from_env(env: Mapping[str, str], logins: Iterable[Mapping[str, Any]],
                           ) -> tuple[dict[str, "str | Typed"], list[str]]:
    """The passwords that the environment holds for these logins, each in
    the variable its entry names (`password_env`), with the enable password
    from `enable_env` (#426), and a line for each one that can't be used.
    Never a line with the value."""
    found: dict[str, str | Typed] = {}
    problems = []
    for e in logins:
        got: dict[str, str] = {}
        for key, what in (("password_env", "password"), ("enable_env", "enable password")):
            var = e.get(key)
            if not var or not env.get(var):
                continue
            try:
                got[key] = check_login_part(env[var])
            except ValueError as why:
                problems.append(f"{var}: not imported as the {what} of login {e['name']}, "
                                f"because it {why}")
        if "enable_env" in got:
            found[e["name"]] = Typed(got.get("password_env"), got["enable_env"])
        elif "password_env" in got:
            found[e["name"]] = got["password_env"]
    return found, problems


def _enable_alone(name: str, why: str) -> str:
    return (f"login {name}: its enable password isn't imported, because {why}. "
            "Set its password_env too.")


def drop_enable_alone(found: dict[str, "str | Typed"], usable: Iterable[str] = ()) -> list[str]:
    """Take out of `found` each enable password that comes without a password
    for a login with no usable saved password (`usable` names those with
    one): it would go nowhere. A line for each, without the value."""
    usable, out = set(usable), []
    for name in list(found):
        if _typed(found[name]).password is None and name not in usable:
            del found[name]
            out.append(_enable_alone(name, "the login has no saved password"))
    return out


def new_login_secrets(vault: Vault, saved: Mapping[str, tuple[str, str]],
                      new: Mapping[str, Any], found: Mapping[str, "str | Typed"],
                      notes: list[str] | None = None) -> dict[str, "str | Typed"]:
    """The ones in `found` that would change something, for the command line:
    an import that a job repeats changes nothing the second time. An enable
    password without a password, for a login whose saved password is missing
    or can't be read, is left out, with a line in `notes`. So is a line for
    the devices that a password doesn't go to, because the login's enable
    password stays as it is (`_enable_stays`)."""
    out = dict(found)
    for name in found:
        if name not in saved:
            continue
        try:
            was_for, password, enable = open_login_all(vault, name, saved[name][0])
        except KeyProblem:
            if _typed(found[name]).password is None:
                del out[name]
                if notes is not None:
                    notes.append(_enable_alone(name, "patchbay can't read its saved password"))
            continue
        t, targets = _typed(found[name]), login_targets(new, name)
        goes = targets
        if _enable_stays(t, enable):
            goes = login_goes(t, targets, was_for, enable)
            if notes is not None and (wait := [f"{n} at {a}" for n, a in targets
                                               if [n, a] not in goes]):
                notes.append(
                    f"login {name}: its password isn't given to {', '.join(wait)}, because the "
                    "login also has an enable password. Set its enable_env too, or save the "
                    "device's form on Settings.")
        if ((t.password is None or t.password == password)
                and (t.enable is None or t.enable == enable) and was_for == goes):
            del out[name]
    left = drop_enable_alone(out, saved)
    if notes is not None:
        notes += left
    return out


def left_out_of(line: str) -> str | None:
    """The setting that a line of `Stored.skipped` is about."""
    var = line.partition(":")[0]
    return "sources" if var in src.VARS else VARS.get(var)


def ensure(conn: sqlite3.Connection, env: Mapping[str, str], service: str = COMMAND) -> None:
    """Seed the database on the first start, once, and take the sources over
    once someone may edit them. The web UI and the poller start together: the
    second to get the write lock finds it done. Raises BadSettings on a
    malformed settings file and seeds nothing, so the file still counts once
    it is fixed. The same goes for a file with sources while the key file
    can't be used, but that raises nothing: until then, every reader works out
    the same settings. Never call it from a read-only caller.

    Unless the stored settings can't be read, it first notes which sources
    this `service`'s environment gives, so that the other one never moves the
    sources without them (#672). Where the database is too busy for that,
    this raises and moves nothing."""
    stored = read(conn)
    note_env_sources(conn, env, service)
    if not stored.seeded or stored.loose or history_is_loose(conn) or (
            "sources" not in stored.doc and src.editable(env)
            and src.from_env(env)[0] and not why_not_moved(conn, env)):
        with contextlib.suppress(KeyProblem):
            change(conn, env, FIRST_START, lambda doc: doc)


def history(conn: sqlite3.Connection, limit: int,
            describe: Callable[[str, Any], str] = describe) -> list[dict[str, Any]]:
    """The newest changes, described."""
    out = []
    for ts, who, name, old, new in conn.execute(
            "SELECT ts, who, setting, old, new FROM settings_history "
            "ORDER BY id DESC LIMIT ?", (limit,)):
        when = ""
        try:
            when = local_time(ts)
            if name == "plugins":
                old, new = (_history_without_secrets(name, v) for v in (old, new))
            old, new = (None if v is None else json.loads(v) for v in (old, new))
            if name == "*":
                n = sum(len(v) if isinstance(v, list) else 1 for v in new.values())
                name, new = "every setting", f"imported {n} {'entry' if n == 1 else 'entries'}"
            else:
                old, new = describe(name, old), describe(name, new)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError):
            old, new = "", "can't read this change"     # Settings must still open
        out.append({"when": when, "who": who, "setting": name, "old": old or "", "new": new})
    return out


def unused_lines(env: ChainMap, names: Iterable[str] = VARS) -> list[tuple[str, str]]:
    """The variables still set that only the first start read, each with
    where it is set. Names only, never values. An empty one in the process
    environment is how compose passes an unset variable. With src.VARS, the
    same for the sources, once the database owns them."""
    process, file = env.maps[:2]
    return ([(v, "env file") for v in names if v in file]
            + [(v, "environment") for v in names if process.get(v)])
