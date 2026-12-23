"""Collector plugin interface.

A collector maps one data source (LibreNMS, phpIPAM, UniFi, ...) into the
shared model. Each module registers itself via @register; `available()`
returns only collectors whose settings are present, so a deployment simply
configures the sources it has.

Third-party collectors install as their own packages, no core edits: expose
the collector instance (or a zero-arg factory) through the
``patchbay.collectors`` entry-point group and it is discovered at startup —

    [project.entry-points."patchbay.collectors"]
    proxmox = "patchbay_proxmox:collector"

A collector says what kind of source it is (`kind`), what to call it (`title`),
which version of this contract it was written for (`contract_version`), and
which settings it needs (`settings_fields`), which patchbay then asks for,
stores, and passes to it (plugin_settings.py). `kind` and `title` are optional.

See docs/collectors.md for the authoring guide and the contract a collector
must honor (own your rows, prune what your source stops reporting, never
resolve conflicts — that's the normalizer's job).
"""

from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass
from typing import Callable, Protocol

from .. import plugin_settings
from ..config import Settings

log = logging.getLogger(__name__)


class Collector(Protocol):
    name: str
    # a plugin must have these two; a built-in collector has neither:
    #   contract_version: int
    #   settings_fields: tuple[plugin_settings.Field, ...]      can be empty
    # optional, so a type checker doesn't ask for them:
    #   kind: str               one of source_kinds.KINDS; absent means OTHER
    #   title: str              what the pages call the source; absent, its name
    #   def test_connection(self, settings) -> None     with settings_fields

    # optional too for a plugin
    def configured(self, settings: Settings) -> bool: ...
    def collect(self, settings: Settings, conn: sqlite3.Connection) -> str:
        """Run one poll cycle; returns a short human-readable summary."""


# The version of the contract that this patchbay offers a plugin. Raise it when
# a release adds to the contract, and list the change in docs/collectors.md.
#   1: name, configured, collect (and poll_mode), as before versions existed
#   2: kind, title, and contract_version (#641), db.save_passthroughs (#642),
#      and a db helper for everything else that a collector stores (#643)
#   3: settings_fields, settings.values_for, and test_connection (#644)
#   4: settings_fields is required, the helpers check numbers and statuses, and
#      db.load_state and db.save_state (#717)
#   5: db.save_links for a source's own links, and db.retire_interfaces without
#      a prefix (#766), and db.save_gateways' device (#767)
CONTRACT_VERSION = 5
# The oldest version that still loads. Raise it when a release takes something
# away, so that a plugin that counts on it says so in place of failing its polls
OLDEST_VERSION = 4

# A plugin's name. A word that patchbay stores as a source from now on, beside
# those in link_sources.RESERVED, must not match this (use an underscore), so
# that it can't be a plugin's name already
_NAME = re.compile(r"[a-z][a-z0-9-]{0,39}")

# What a plugin's code can raise that must not stop patchbay. SystemExit is no
# Exception, and a plugin that calls sys.exit() must not end the poller.
PLUGIN_ERRORS = (Exception, SystemExit)

_REGISTRY: dict[str, Collector] = {}


@dataclass(frozen=True)
class Declared:
    """What a plugin says about itself, read once, when it loaded. An attribute
    can be a property that raises or answers differently later, so nothing else
    reads one from the plugin, except to call its methods."""
    collector: object
    name: str
    kind: str
    title: str | None
    fields: tuple[plugin_settings.Field, ...]
    checks: bool            # it has a configured() of its own
    tests: bool             # ... and a test_connection()


_DECLARED: dict[str, Declared] = {}
# the entry point whose code registered each plugin. A module can register more
# than the one that its entry point names
_ENTRY_POINTS: dict[str, str] = {}


class Refused(ValueError):
    """patchbay doesn't load a plugin, and why. The words are patchbay's own
    and quote nothing from the plugin but a version number or a name that
    patchbay knows, so a page may show them."""


def _check_plugin(collector: Collector) -> Declared:
    """What a plugin declares. Raise Refused for one that must not load."""
    from ..link_sources import RESERVED
    from ..source_kinds import KINDS, OTHER, clean_title
    from ..sources import SOURCES

    # the version first: a newer contract can change what the rest means
    version = getattr(collector, "contract_version", 1)
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise Refused("its contract_version isn't a whole number from 1")
    if version > CONTRACT_VERSION:
        raise Refused(f"it needs version {version} of the plugin contract, and this patchbay "
                      f"has version {CONTRACT_VERSION}. Upgrade patchbay, or install an "
                      "earlier version of the plugin")
    if version < OLDEST_VERSION:
        raise Refused(f"it was written for version {version} of the plugin contract, and this "
                      f"patchbay needs version {OLDEST_VERSION} or later. Install a newer "
                      "version of the plugin")
    fields = getattr(collector, "settings_fields", None)
    if fields is None:
        raise Refused("it has no settings_fields. A plugin that needs no settings has an "
                      "empty one")
    try:
        fields = plugin_settings.check_declaration(fields)
    except plugin_settings.BadDeclaration as e:
        raise Refused(str(e)) from None
    check = getattr(collector, "configured", None)
    if check is not None and not callable(check):
        raise Refused("its configured isn't a method")
    if not callable(getattr(collector, "collect", None)):
        raise Refused("it has no collect() method")
    name = getattr(collector, "name", None)
    if not isinstance(name, str) or not name:
        raise Refused("it has no name")
    if not _NAME.fullmatch(name):
        raise Refused("its name isn't 1 to 40 lowercase letters, digits, and hyphens "
                      "that start with a letter")
    if name in SOURCES:
        raise Refused(f"its name, {name}, is a built-in source's. The plugin needs "
                      "a name of its own")
    if name in RESERVED or name in {f"{s}-hint" for s in SOURCES}:
        raise Refused(f"its name, {name}, means something else in patchbay's data. The "
                      "plugin needs a name of its own")
    if _REGISTRY.get(name, collector) is not collector:
        raise Refused("another plugin already uses its name")
    kind = getattr(collector, "kind", None)
    if kind is not None and kind not in KINDS:
        raise Refused(f"its kind isn't one that patchbay knows: {', '.join(KINDS)}")
    return Declared(collector, name, kind or OTHER, clean_title(getattr(collector, "title", None)),
                    fields, check is not None,
                    callable(getattr(collector, "test_connection", None)))


def register(collector: Collector) -> Collector:
    """Add a collector. A plugin's is checked first, also when the plugin
    calls this itself: it can't take the place of another source."""
    if type(collector).__module__.startswith(f"{__name__}."):
        _REGISTRY[collector.name] = collector
    else:
        _enter(collector)
    return collector


def _enter(collector: Collector) -> Declared:
    """Register a plugin under what it declares, which is read only once."""
    known = declaration(collector)
    if known is None:
        known = _check_plugin(collector)
        _DECLARED[known.name] = known
        _REGISTRY[known.name] = collector
    return known


def declaration(collector: object) -> Declared | None:
    """What a loaded plugin declared. None for a built-in collector."""
    return next((d for d in _DECLARED.values() if d.collector is collector), None)


_discovered = False
# One record per third-party entry point, for the Settings page: the entry
# point's name, its "module:attr" target, and why it failed to load ("" when
# it loaded).
_PLUGINS: list[dict[str, str]] = []


def _short_error(e: BaseException) -> str:
    """What the page may say about a load error: the class, and for a missing
    module its name. The message can carry a credential, so it stays in the
    server log."""
    name = getattr(e, "name", None) if isinstance(e, ImportError) else None
    if isinstance(name, str) and name.replace(".", "").replace("_", "").isalnum():
        return f"{type(e).__name__}, module {name} (the server log has more)"
    return f"{type(e).__name__} (the server log has more)"


def _safe_module(e: BaseException) -> str:
    name = getattr(e, "name", None) if isinstance(e, ImportError) else None
    ok = isinstance(name, str) and name.replace(".", "").replace("_", "").isalnum()
    return name if ok else ""


def log_plugin_error(message: str, name: str, e: BaseException) -> None:
    """Log where a plugin's exception came from, never what it said: the
    class name and stack frames of the exception and of each chained cause
    or context, plus a missing module's name. Its message can hold a
    credential in any form, so it is not logged."""
    import traceback

    parts, seen, x = [], set(), e
    while x is not None and id(x) not in seen:
        seen.add(id(x))
        mod = _safe_module(x)
        parts.append(f"{type(x).__name__}{f' (module {mod})' if mod else ''}\n"
                     + "".join(traceback.format_tb(x.__traceback__)))
        x = x.__cause__ or x.__context__
    log.warning(
        message + " (the exception's message is not logged)\nTraceback (most recent call last):\n%s",
        name, "\nduring or because of:\n".join(parts))


def plugins() -> list[dict[str, str]]:
    """The third-party collectors found at startup, loaded or not."""
    all_collectors()
    return [dict(p) for p in _PLUGINS]


def declared(name: str) -> tuple[plugin_settings.Field, ...] | None:
    """The settings that an installed plugin declares, () when it declares
    none, None when no such plugin loaded."""
    known = declaration(all_collectors().get(name))
    return known.fields if known else None


def tests_itself(name: str) -> bool:
    """Whether a plugin offers a connection test."""
    known = declaration(all_collectors().get(name))
    return bool(known and known.fields and known.tests and name in _ENTRY_POINTS)


def entry_point_of(name: str) -> str:
    """The entry point that brings a plugin, for load_one."""
    return _ENTRY_POINTS[name]


def _load(ep) -> Collector:
    obj = ep.load()
    # a class has `collect` too, but it's a factory: called as one, its
    # methods would miss `self` and stop the whole poll
    return obj() if isinstance(obj, type) or (
        callable(obj) and not hasattr(obj, "collect")) else obj


def load_one(entry_point: str, name: str) -> Collector:
    """One plugin, by its entry point and its own name, for a process that
    needs no other (source_check.py). Raises what the plugin raises, unless
    this one was registered before that, as in _discover_entry_points."""
    from importlib.metadata import entry_points

    raised: BaseException = LookupError(name)
    for ep in entry_points(group="patchbay.collectors"):
        if ep.name != entry_point:
            continue
        try:
            _enter(_load(ep))
        except PLUGIN_ERRORS as e:
            raised = e
        if name in _DECLARED:
            return _REGISTRY[name]
    raise raised


def _refused_name(collector: object) -> str:
    """The name of a plugin that patchbay refused, to say why its saved source
    isn't polled. "" when it has none that a source can have."""
    try:
        name = getattr(collector, "name", None)
    except PLUGIN_ERRORS:
        return ""
    return name if isinstance(name, str) and _NAME.fullmatch(name) else ""


def _discover_entry_points() -> None:
    """Load third-party collectors from the 'patchbay.collectors' entry-point
    group. A broken plugin is reported and skipped — it must not take the
    poll (or the built-in collectors) down with it."""
    from importlib.metadata import entry_points

    for ep in entry_points(group="patchbay.collectors"):
        had, collector = set(_REGISTRY), None
        try:
            collector = _load(ep)
            # not register(): it takes an instance of a built-in's class as built in
            known = _enter(collector)
            _PLUGINS.append({"name": ep.name, "target": ep.value, "error": "",
                             "collector": known.name})
        except Refused as e:
            _PLUGINS.append({"name": ep.name, "target": ep.value,
                             "error": str(e), "collector": "",
                             "refused": _refused_name(collector)})
            log.warning("collector plugin %r not loaded: %s", ep.name, e)
        except PLUGIN_ERRORS as e:
            _PLUGINS.append({"name": ep.name, "target": ep.value,
                             "error": _short_error(e), "collector": ""})
            log_plugin_error("collector plugin %r failed to load", ep.name, e)
        _ENTRY_POINTS.update(dict.fromkeys(set(_REGISTRY) - had, ep.name))


def built_in_collectors() -> dict[str, Collector]:
    """The collectors that ship with patchbay. Loads no plugin."""
    # import here so registration side effects run exactly once, lazily
    from . import grafana, librenms, opnsense, oxidized, pfsense, phpipam, unifi, vsphere  # noqa: F401

    return {n: c for n, c in _REGISTRY.items()
            if type(c).__module__.startswith(f"{__name__}.")}


def all_collectors() -> dict[str, Collector]:
    built_in_collectors()

    global _discovered
    if not _discovered:
        _discovered = True
        _discover_entry_points()
    return dict(_REGISTRY)


UNREADABLE = ("can't read its saved credential. {why} Put the right key file back, or enter the "
              "credential again on Settings.")
INCOMPLETE = "{why} Until then, patchbay doesn't connect to it."


class Unusable:
    """Stands in for a source whose saved credential can't be read
    (Settings.unusable), or a plugin that isn't installed or whose saved settings
    aren't enough for this version of it (Settings.incomplete). It fails its poll, with no
    request sent, so the source goes stale. Leaving it out would say that
    someone removed it."""

    def __init__(self, name: str, why: str) -> None:
        self.name, self.why = name, why

    def configured(self, settings: Settings) -> bool:
        return True

    def collect(self, settings: Settings, conn: sqlite3.Connection) -> str:
        raise RuntimeError(self.why)


# collectors whose configured() failure is in the log already, so that a page
# render doesn't log it again
_CHECK_LOGGED: set[str] = set()


def check_configured(name: str, collector: Collector,
                     settings: Settings) -> tuple[bool, BaseException | None]:
    """Whether a collector is set up, and what its own check raised. A check
    that raises counts as not set up: it must not stop the poll, a page, or
    another collector. The log says so once, until the check works again.
    A plugin is set up once the settings that it declares are complete, or as
    soon as it's installed when it declares none. Its own check, which it may
    leave out, runs only then."""
    known = declaration(collector)
    if known:
        there = not known.fields or name in (getattr(settings, "plugins", None) or {})
        if not there or not known.checks:
            _CHECK_LOGGED.discard(name)     # no check runs, so none fails
            return there, None
    try:
        found = bool(collector.configured(settings))
    except PLUGIN_ERRORS as e:
        if name not in _CHECK_LOGGED:
            _CHECK_LOGGED.add(name)
            log_plugin_error("collector %r: configured() failed", name, e)
        return False, e
    _CHECK_LOGGED.discard(name)
    return found, None


def failed_checks() -> frozenset[str]:
    """The collectors whose last check raised: broken, and not turned off."""
    return frozenset(_CHECK_LOGGED)


def available(settings: Settings) -> dict[str, Collector]:
    collectors = all_collectors()
    found = {n: c for n, c in collectors.items() if check_configured(n, c, settings)[0]}
    blocked = {n: Unusable(n, UNREADABLE.format(why=why))
               for n, why in settings.unusable.items()
               if n in collectors
               and getattr(collectors[n], "unusable_matters", lambda s: True)(settings)}
    incomplete = {n: Unusable(n, INCOMPLETE.format(why=why))
                  for n, why in settings.incomplete.items()}
    return found | blocked | incomplete


def poll_mode(collector: Collector, settings: Settings) -> str | None:
    """The optional `poll_mode(settings)` a collector may define (#83): a
    short label for a setting that changes what a poll costs, such as
    LibreNMS's "discards on". The poll time record keeps recent times per
    label, so the cost with and without the setting stays readable after
    a toggle. None when the collector doesn't say, or its answer is
    unusable: the label is a convenience and never fails a poll."""
    from ..sources import hide

    known = declaration(collector)
    try:
        fn = getattr(collector, "poll_mode", None)
        if not callable(fn):
            return None
        mode = fn(settings)
        mode = hide(mode, settings, known.name if known else collector.name) \
            if isinstance(mode, str) else None
    except PLUGIN_ERRORS:
        return None
    return mode[:40] if mode else None


def listing(body: object, what: str, notes: list[str]) -> list:
    """`body` when it is a list, else []: the guard a replace-all refresh
    needs before it deletes this source's rows (#207). A truthy answer of
    another shape (an API shape change, a 200 error envelope) would pass a
    plain truthiness check, delete, then add nothing back. It adds a note
    to `notes` instead, so the summary says the rows were kept. None and
    other empty answers return [] with no note: the caller has reported a
    refused or empty answer already."""
    if isinstance(body, list):
        return body
    if body:
        _kept_note(what, notes)
    return []


def type_listing(body: object, what: str, notes: list[str],
                 key: str | None = None) -> list | None:
    """The rows that replace one type's rows, such as one VPN tunnel type,
    or None to keep that type's last good rows (#220). Unlike listing()'s
    whole-table refresh, an empty list here is an answer, "no tunnels of
    this type", and prunes. None, a refused endpoint the caller has
    reported already or an optional one that is absent, keeps the rows
    quietly. Any other answer, empty
    or not, keeps them with listing()'s note. With `key`, the list is
    `body[key]`, and a body that isn't a dict holding a list there keeps
    the rows the same way."""
    if body is None:
        return None
    if key is not None:
        body = body.get(key) if isinstance(body, dict) else None
    if isinstance(body, list):
        return body
    _kept_note(what, notes)
    return None


def _kept_note(what: str, notes: list[str]) -> None:
    notes.append(f"{what}: not a list, kept the last good rows")
