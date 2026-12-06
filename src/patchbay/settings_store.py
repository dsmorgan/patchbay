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
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import tomllib
from collections import ChainMap, Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

from .retention import parse_keep_spec

SEEDED = "settings_seeded"      # the app_state row that says seeding happened
HISTORY_KEEP = 1000             # changes kept, newest first
POLL_INTERVAL_MAX = 86400       # a longer one would overflow the poller's timers
TRUE, FALSE = ("1", "true", "on", "yes"), ("0", "false", "off", "no")

# how a warning ends when the first start's settings file can't be used
BLOCKED = "patchbay doesn't import its settings or poll until you fix the file"

# history's `who` when no person is signed in
OPERATOR, COMMAND_LINE, FIRST_START = "operator", "command line", "first start"


class DeclarationReadError(Exception):
    """The DB exists but its settings couldn't be read (locked, corrupt).
    Distinct from 'no settings' so callers that prune on absence can
    refuse to act on a false empty: an undeclared link gets deleted."""


class BadSettings(ValueError):
    """Settings that were refused whole. `errors` has one line per problem;
    for a file, none of them repeats a value, so they are safe to log."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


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
    m = re.fullmatch(r"(\d+)(?:-(\d+))?", str(term).strip())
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


# --- the settings ------------------------------------------------------------

@dataclass(frozen=True)
class Value:
    """A setting with one value. `read` takes the text typed on Ops (or in
    an old env file), `show` writes it back."""
    var: str
    check: Callable[[Any], Any]
    read: Callable[[str], Any] = str
    show: Callable[[Any], str] = str

    @property
    def vars(self) -> tuple[str, ...]:
        return (self.var,)


@dataclass(frozen=True)
class Rows:
    """A setting with entries. `key` names the fields that identify one, so
    a different value under the same key is a change, not another entry.
    `read` splits one entry's text into fields; `show` writes it back."""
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
    "aliases": Rows(
        ("PATCHBAY_ALIASES",), {"name": _text, "device": _text}, _by("name"),
        lambda e: f"{e['name']}={e['device']}",
        lambda t: _pair(t, "name", "device", "must be reported=canonical"), unique=True),
    "cables": Rows(
        ("PATCHBAY_LINKS",), {"from": _port, "to": _far_end}, _by("from", "to"),
        lambda e: f"{e['from']}={e['to']}",
        lambda t: _pair(t, "from", "to", "must be device:interface=device:interface "
                                         "or device:interface=name")),
    "unmanaged_switches": Rows(
        ("PATCHBAY_UNMANAGED",), {"port": _port, "name": _text}, _by("port"),
        lambda e: f"{e['name']}={e['port']}" if "name" in e else e["port"],
        _read_unmanaged, optional=("name",)),
    "components": Rows(
        ("PATCHBAY_RELATED",), {"component": _text, "part_of": _text},
        _by("component", "part_of"), lambda e: f"{e['component']}={e['part_of']}",
        lambda t: _pair(t, "component", "part_of", "must be bmc=server")),
    "vlan_filters": Rows(
        ("PATCHBAY_VLAN_FILTER",), {"port": _port, "vlans": _vlans}, _by("port"),
        lambda e: f"{e['port']}={'+'.join(map(str, e['vlans']))}", _read_vlans, unique=True),
    "capacities": Rows(
        ("PATCHBAY_CAPACITY",), {"port": _port, "capacity": _capacity}, _by("port"),
        lambda e: f"{e['port']}={e['capacity']}",
        lambda t: _pair(t, "port", "capacity", "must be device:interface=capacity"),
        unique=True),
    "patch_panels": Rows(
        ("PATCHBAY_PANELS",), {"name": _text, "size": _whole, "pattern": _pattern},
        _by("name"), lambda e: f"{e['name']}:{e['size']}={e['pattern']}", _read_panel,
        ordered=True,
        # only a comma that starts a new name:size= entry: the regex itself
        # may hold commas (\d{1,2})
        separator=re.compile(r",(?=[^=,]+:\d+=)")),
    # one entry per circuit; two with one provider are redundant circuits
    "internet": Rows(
        ("PATCHBAY_WAN_NAME", "PATCHBAY_WAN_PORT"), {"provider": _text, "port": _port},
        lambda e: ("port", e["port"]) if "port" in e else ("provider", e["provider"]),
        lambda e: e["provider"] + (f" @ {e['port']}" if "port" in e else ""),
        optional=("port",), ordered=True),
    "routed_order": Rows(
        ("PATCHBAY_ROUTED_ORDER",), {"network": _network}, _by("network"),
        lambda e: e["network"], lambda t: {"network": t}, ordered=True),
}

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
            raise ValueError(f"{f} {e}") from None
    if spec is SETTINGS["aliases"] and out["name"] == out["device"]:
        # an identity alias would hand a device's data to itself and drop it
        raise ValueError("names the same device twice")
    if not out.get("note"):
        out.pop("note", None)
    return out


def _landed_first(entries: list[dict]) -> list[dict]:
    """A provider with no port sorts after the circuits, so positions in the
    two text fields on Ops always pair up."""
    return sorted(entries, key=lambda e: "port" not in e)


# --- text: the fields on Ops, and an old env file ----------------------------

def texts(doc: Mapping[str, Any]) -> dict[str, str]:
    """Each variable's text, as Ops shows it. Absent when unset."""
    out = {}
    for name, value in doc.items():
        spec = SETTINGS[name]
        if isinstance(spec, Value):
            out[spec.var] = spec.show(value)
        elif name == "internet":
            names = [e["provider"] for e in value]
            ports = [e["port"] for e in value if "port" in e]
            # ports past the last provider named are that provider's
            while len(ports) == len(value) and len(names) > 1 and names[-1] == names[-2]:
                names.pop()
            out |= {"PATCHBAY_WAN_NAME": ",".join(names)}
            out |= {"PATCHBAY_WAN_PORT": ",".join(ports)} if ports else {}
        else:
            out[spec.vars[0]] = ",".join(map(spec.show, value))
    return out


def _split(text: str, separator: re.Pattern, known: Iterable[str]) -> list[str]:
    """The entries in a text field. The settings file can hold values this
    syntax can't (a name with a comma in it), so `known`, the texts of the
    stored entries, are matched whole first, wherever an entry can start."""
    known = sorted(set(known), key=len, reverse=True)

    def blanks(at: int) -> int:
        while at < len(text) and text[at].isspace():
            at += 1
        return at

    def ends(at: int) -> int | None:
        """Where the next entry starts, if an entry can end at `at`."""
        at = blanks(at)
        if at == len(text):
            return at
        if m := separator.match(text, at):
            return m.end()
        after = blanks(at + 1)
        return after if text[at] == "," and any(
            text.startswith(t, after) for t in known) else None

    out, at = [], 0
    while at < len(text):
        start = blanks(at)
        for t in known:
            if text.startswith(t, start) and (after := ends(start + len(t))) is not None:
                out.append(t)
                at = after
                break
        else:
            end = next((i for i in range(at, len(text))
                        if text[i] == "," and ends(i) is not None), len(text))
            out.append(text[at:end])
            at = ends(end) or len(text)
    return [t for t in out if t.strip()]


@dataclass(frozen=True)
class Problem:
    """One entry the text syntax refuses: which variable, the text, and why."""
    var: str
    text: str
    why: str


def _edited(var: str, pieces: Iterable[str], known: Iterable[str],
            plain: Callable[[str], bool]) -> list[Problem]:
    """Refuse an edit to a stored entry that the text syntax can't spell:
    its pieces would pass for other entries. Keeping or removing one is fine,
    so it's a problem only when it is gone and something new is there."""
    pieces, texts = {p.strip() for p in pieces}, {t.strip(): t for t in known}
    new, gone = pieces - texts.keys(), sorted(texts.keys() - pieces)
    if not new:
        return []
    return [Problem(var, t, "has a comma or an equals sign that this field can't tell "
                            "from its own. Change this entry in the settings file, or "
                            "remove it here and save before you add anything else")
            for t in gone if not plain(texts[t])
            ] + [Problem(var, p[len(t):].lstrip(" ,"), "would become part of the entry before "
                         "it. If its name has a comma, add it in the settings file")
                 for t in gone for p in sorted(new) if p[len(t):].lstrip().startswith(",")
                 and p.startswith(t)]


def read_texts(name: str, typed: Mapping[str, str], old: Iterable[dict] = (), *,
               last_wins: bool = False) -> tuple[Any, list[Problem]]:
    """One setting from the text of its variables, and the entries refused.
    An entry of `old` whose text is still there is kept as stored, note and
    all; one whose key is still there passes its note on. A second entry for
    one key is refused, or with `last_wins` replaces the first, which is what
    the env file's parser did."""
    spec, problems = SETTINGS[name], []
    if isinstance(spec, Value):
        text = typed.get(spec.var, "").strip()
        try:
            return (spec.check(spec.read(text)) if text else None), []
        except ValueError as e:
            return None, [Problem(spec.var, text, str(e))]

    old = list(old)
    entries: list[dict] = []
    if name == "internet":
        name_var, port_var = spec.vars
        found: dict[str, list[str]] = {}
        for var, f in ((name_var, "provider"), (port_var, "port")):
            found[var] = []
            known = [e[f] for e in old if f in e]
            pieces = _split(typed.get(var, ""), re.compile(","), known)
            problems += _edited(var, pieces, known, lambda t: "," not in t)
            for piece in pieces:
                try:
                    found[var].append(spec.fields[f](piece))
                except ValueError as e:
                    problems.append(Problem(var, piece.strip(), str(e)))
        names, ports = found[name_var], found[port_var]
        if ports and not names:
            names = ["internet"]
        # paired by position; ports past the last name are that provider's
        entries = [{"provider": names[min(i, len(names) - 1)], "port": p}
                   for i, p in enumerate(ports)]
        entries += [{"provider": n} for n in names[len(ports):]]
    else:
        var = spec.vars[0]
        stored: dict[str, list[dict]] = {}
        for e in old:
            stored.setdefault(spec.show(e), []).append(e)

        def plain(text: str) -> bool:
            e = stored[text][0]
            return (_split(f"{text},{text}", spec.separator, ()) == [text, text]
                    and read_texts(name, {var: text})[0] == [
                        {f: v for f, v in e.items() if f != "note"}])

        pieces = _split(typed.get(var, ""), spec.separator, stored)
        problems += _edited(var, pieces, stored, plain)
        for piece in pieces:
            same = stored.get(piece.lstrip()) or stored.get(piece.strip())
            try:
                entry = same.pop(0) if same else _check_entry(spec, spec.read(piece))
            except ValueError as e:
                problems.append(Problem(var, piece.strip(), str(e)))
                continue
            twin = next((i for i, e in enumerate(entries)
                         if spec.unique and spec.key(e) == spec.key(entry)), None)
            if twin is None:
                entries.append(entry)
            elif last_wins:
                entries[twin] = entry
            else:
                problems.append(Problem(var, piece.strip(), "is a second entry for "
                                        + " ".join(spec.key(entry))))
        old = [e for left in stored.values() for e in left]
    notes = {spec.key(e): e["note"] for e in old if "note" in e}
    entries = [e if "note" in e or spec.key(e) not in notes
               else {**e, "note": notes.pop(spec.key(e))} for e in entries]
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
    source's address or credential, or any other environment variable."""
    lines = ["# patchbay settings. docs/configuration.md describes each one."]
    for name, spec in SETTINGS.items():     # values first, as TOML requires
        if name not in doc:
            continue
        if isinstance(spec, Value):
            lines.append(f"{name} = {_toml(doc[name])}")
            continue
        for e in doc[name]:
            lines += ["", f"[[{name}]]"]
            lines += [f"{f} = {_toml(e[f])}" for f in (*spec.fields, "note") if f in e]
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
                    if spec.unique and spec.key(entry) in seen:
                        raise ValueError("is a second entry for the same "
                                         + next(iter(spec.fields)))
                    seen.add(spec.key(entry))
                    doc[name].append(entry)
                except ValueError as e:
                    errors.append(f"{name}, entry {n}: {e}")
    if errors:
        raise BadSettings(errors)
    if "internet" in doc:
        doc["internet"] = _landed_first(doc["internet"])
    return doc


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


def site_file(env: Mapping[str, str]) -> dict[str, Any] | None:
    """The site's settings file, or None when there is none. One that
    PATCHBAY_SETTINGS_FILE names must exist: a missing mount is not a site
    without a file."""
    return read_file(settings_file(env), optional=not env.get("PATCHBAY_SETTINGS_FILE"))


# --- differences -------------------------------------------------------------

@dataclass(frozen=True)
class Change:
    """One difference between two docs. kind is add, change, remove, or
    order; old and new are an entry, a value, or (order) the entries' texts."""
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
                "remove": f"- {self.setting}: {self.old_text}"}.get(
            self.kind, f"~ {self.setting}: {self.old_text} -> {self.new_text}")


def describe(name: str, value: Any) -> str:
    """One entry or value in a line, for history and differences."""
    spec = SETTINGS.get(name)
    if value is None:
        return ""
    if isinstance(value, list):     # an order
        return ", ".join(value)
    if isinstance(spec, Value):
        return spec.show(value)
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
    """What the database holds. `cfg` is what the previous release stored
    from Ops, in env syntax: seeding reads it, and nothing changes it, so
    going back to that release brings its settings back."""
    seeded: bool = False
    doc: dict[str, Any] = field(default_factory=dict)
    cfg: dict[str, str] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)


def read(conn: sqlite3.Connection) -> Stored:
    """The stored settings. Raises sqlite3.Error or DeclarationReadError
    rather than leave out what it can't read. Never writes."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "app_state" not in tables:
        return Stored()             # a database nothing has used yet
    rows = conn.execute("SELECT setting, entry, note FROM settings "
                        "ORDER BY setting, position").fetchall() if "settings" in tables else []
    mark = conn.execute("SELECT value FROM app_state WHERE key = ?", (SEEDED,)).fetchone()
    if not rows and not mark:
        return Stored(cfg={k[4:]: v for k, v in conn.execute(
            "SELECT key, value FROM app_state WHERE key LIKE 'cfg:%'")})
    doc: dict[str, Any] = {}
    try:
        for name, entry, note in rows:
            spec, value = SETTINGS.get(name), json.loads(entry)
            if isinstance(spec, Value):
                doc[name] = spec.check(value)
            elif spec:      # a newer release's setting is left where it is
                # a field that a newer release added is left there too
                _check_entry(spec, {f: value[f] for f in value if f in spec.fields})
                doc.setdefault(name, []).append({**value, **({"note": note} if note else {})})
        skipped = json.loads(mark[0])["skipped"] if mark else []
    except (ValueError, TypeError, KeyError) as e:
        raise DeclarationReadError(f"a stored setting is damaged: {e}") from e
    return Stored(True, doc, {}, skipped)


def _initial(cfg: Mapping[str, str], env: Mapping[str, str],
             file: Mapping[str, Any] | None) -> tuple[dict[str, Any], list[str]]:
    """The settings a database starts with, and what couldn't be carried
    over. The file wins for each setting it contains. The rest is what the
    previous release had in effect: an env value, even an empty one, over
    one stored from Ops, and malformed entries left out."""
    doc, skipped = dict(file or {}), []
    for name, spec in SETTINGS.items():
        if name in doc:
            continue
        typed = {v: env[v] if v in env else cfg.get(v, "") for v in spec.vars}
        value, problems = read_texts(name, typed, last_wins=True)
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
    doc = {n: doc[n] for n in sorted(doc) if doc[n] is not None and doc[n] != []}
    if "internet" in doc:
        doc["internet"] = _landed_first(doc["internet"])
    return doc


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


def _mark(conn: sqlite3.Connection, skipped: list[str]) -> None:
    conn.execute("INSERT INTO app_state (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (SEEDED, json.dumps({"skipped": skipped})))


def change(conn: sqlite3.Connection, env: Mapping[str, str], who: str,
           edit: Callable[[dict[str, Any]], Mapping[str, Any]],
           settles: Iterable[str] = ()) -> list[Change]:
    """Replace the settings with edit(settings), and record who changed
    what. The read, the edit, and the write share one transaction under the
    write lock, so two writers can't lose each other's changes. The first
    call on a database seeds it in that same transaction (`ensure`).
    `settles` names settings whose value someone confirmed, changed or not:
    what the first start left out of them needs no more mention.
    Commits any open transaction first; on an error, nothing is written.
    The caller has run db.init."""
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        stored = read(conn)
        doc, skipped = stored.doc, stored.skipped
        if not stored.seeded:
            doc, skipped = _initial(stored.cfg, env, site_file(env))
            _store(conn, {}, doc)
            _mark(conn, skipped)    # so an emptied database isn't seeded again
            if doc:
                used = stored.cfg or conn.execute(
                    "SELECT 1 FROM app_state WHERE key = 'last_poll'").fetchone()
                _record(conn, "upgrade" if used else FIRST_START, [("*", None, doc)])
        new = _tidy(edit(doc))
        changes = diff(doc, new)
        _store(conn, doc, new)
        if changes:
            _record(conn, who, [(c.setting, c.old, c.new) for c in changes])
        settled = tuple(f"{v}:" for name in {*settles, *(c.setting for c in changes)}
                        for v in SETTINGS[name].vars)
        if any(s.startswith(settled) for s in skipped):
            _mark(conn, [s for s in skipped if not s.startswith(settled)])
        conn.commit()
        return changes
    except BaseException:
        conn.rollback()
        raise


def ensure(conn: sqlite3.Connection, env: Mapping[str, str]) -> None:
    """Seed the database on the first start, once. The web UI and the poller
    start together: the second to get the write lock finds it done. Raises
    BadSettings on a malformed settings file and seeds nothing, so the file
    still counts once it is fixed. Never call it from a read-only caller."""
    if not read(conn).seeded:
        change(conn, env, FIRST_START, lambda doc: doc)


def history(conn: sqlite3.Connection, limit: int) -> list[dict[str, Any]]:
    """The newest changes, described."""
    out = []
    for ts, who, name, old, new in conn.execute(
            "SELECT ts, who, setting, old, new FROM settings_history "
            "ORDER BY id DESC LIMIT ?", (limit,)):
        when = ""
        try:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
            old, new = (None if v is None else json.loads(v) for v in (old, new))
            if name == "*":
                n = sum(len(v) if isinstance(v, list) else 1 for v in new.values())
                name, new = "every setting", f"imported {n} {'entry' if n == 1 else 'entries'}"
            else:
                old, new = describe(name, old), describe(name, new)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError):
            old, new = "", "can't read this change"     # Ops must still open
        out.append({"when": when, "who": who, "setting": name, "old": old or "", "new": new})
    return out


def unused_lines(env: ChainMap) -> list[tuple[str, str]]:
    """The variables still set that only the first start read, each with
    where it is set. Names only, never values. An empty one in the process
    environment is how compose passes an unset variable."""
    process, file = env.maps
    return ([(v, "env file") for v in VARS if v in file]
            + [(v, "environment") for v in VARS if process.get(v)])
