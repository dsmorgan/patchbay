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
and which version of this contract it was written for (`contract_version`).
All three are optional.

See docs/collectors.md for the authoring guide and the contract a collector
must honor (own your rows, prune what your source stops reporting, never
resolve conflicts — that's the normalizer's job).
"""

from __future__ import annotations

import logging
import re
import sqlite3
from typing import Callable, Protocol

from ..config import Settings

log = logging.getLogger(__name__)


class Collector(Protocol):
    name: str
    # optional, so a type checker doesn't ask for them:
    #   kind: str               one of source_kinds.KINDS; absent means OTHER
    #   title: str              what the pages call the source; absent, its name
    #   contract_version: int   absent means 1

    def configured(self, settings: Settings) -> bool: ...
    def collect(self, settings: Settings, conn: sqlite3.Connection) -> str:
        """Run one poll cycle; returns a short human-readable summary."""


# The version of the contract that this patchbay offers a plugin. Raise it when
# a release adds to the contract, and list the change in docs/collectors.md.
#   1: name, configured, collect (and poll_mode), as before versions existed
#   2: kind, title, and contract_version (#641), db.save_passthroughs (#642)
CONTRACT_VERSION = 2

# A plugin's name. A word that patchbay stores as a source from now on, beside
# those in link_sources.RESERVED, must not match this (use an underscore), so
# that it can't be a plugin's name already
_NAME = re.compile(r"[a-z][a-z0-9-]{0,39}")

# What a plugin's code can raise that must not stop patchbay. SystemExit is no
# Exception, and a plugin that calls sys.exit() must not end the poller.
PLUGIN_ERRORS = (Exception, SystemExit)

_REGISTRY: dict[str, Collector] = {}


class Refused(ValueError):
    """patchbay doesn't load a plugin, and why. The words are patchbay's own
    and quote nothing from the plugin but a version number or a name that
    patchbay knows, so a page may show them."""


def _check_plugin(collector: Collector) -> None:
    """Raise Refused for a plugin that must not load."""
    from ..link_sources import RESERVED
    from ..source_kinds import KINDS
    from ..sources import SOURCES

    # the version first: a newer contract can change what the rest means
    version = getattr(collector, "contract_version", 1)
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise Refused("its contract_version isn't a whole number from 1")
    if version > CONTRACT_VERSION:
        raise Refused(f"it needs version {version} of the plugin contract, and this patchbay "
                      f"has version {CONTRACT_VERSION}. Upgrade patchbay, or install an "
                      "earlier version of the plugin")
    if not callable(getattr(collector, "configured", None)):
        raise Refused("it has no configured() method")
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


def register(collector: Collector) -> Collector:
    """Add a collector. A plugin's is checked first, also when the plugin
    calls this itself: it can't take the place of another source."""
    if not type(collector).__module__.startswith(f"{__name__}."):
        _check_plugin(collector)
    _REGISTRY[collector.name] = collector
    return collector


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


def _discover_entry_points() -> None:
    """Load third-party collectors from the 'patchbay.collectors' entry-point
    group. A broken plugin is reported and skipped — it must not take the
    poll (or the built-in collectors) down with it."""
    from importlib.metadata import entry_points

    for ep in entry_points(group="patchbay.collectors"):
        try:
            obj = ep.load()
            # a class has `collect` too, but it's a factory: called as one, its
            # methods would miss `self` and stop the whole poll
            collector = obj() if isinstance(obj, type) or (
                callable(obj) and not hasattr(obj, "collect")) else obj
            _check_plugin(collector)    # register skips it for a built-in's own class
            register(collector)
            _PLUGINS.append({"name": ep.name, "target": ep.value, "error": "",
                             "collector": collector.name})
        except Refused as e:
            _PLUGINS.append({"name": ep.name, "target": ep.value,
                             "error": str(e), "collector": ""})
            log.warning("collector plugin %r not loaded: %s", ep.name, e)
        except PLUGIN_ERRORS as e:
            _PLUGINS.append({"name": ep.name, "target": ep.value,
                             "error": _short_error(e), "collector": ""})
            log_plugin_error("collector plugin %r failed to load", ep.name, e)


def built_in_collectors() -> dict[str, Collector]:
    """The collectors that ship with patchbay. Loads no plugin."""
    # import here so registration side effects run exactly once, lazily
    from . import librenms, opnsense, oxidized, pfsense, phpipam, unifi, vsphere  # noqa: F401

    return {n: c for n, c in _REGISTRY.items()
            if type(c).__module__.startswith(f"{__name__}.")}


def all_collectors() -> dict[str, Collector]:
    built_in_collectors()

    global _discovered
    if not _discovered:
        _discovered = True
        _discover_entry_points()
    return dict(_REGISTRY)


class Unusable:
    """Stands in for a source whose saved credential can't be read
    (Settings.unusable). It fails its poll, with no request sent, so the
    source goes stale. Leaving it out would say that someone removed it."""

    def __init__(self, name: str, why: str) -> None:
        self.name, self.why = name, why

    def configured(self, settings: Settings) -> bool:
        return True

    def collect(self, settings: Settings, conn: sqlite3.Connection) -> str:
        raise RuntimeError(f"can't read its saved credential. {self.why} Put the right key "
                           "file back, or enter the credential again on Settings.")


# collectors whose configured() failure is in the log already, so that a page
# render doesn't log it again
_CHECK_LOGGED: set[str] = set()


def check_configured(name: str, collector: Collector,
                     settings: Settings) -> tuple[bool, BaseException | None]:
    """Whether a collector is set up, and what its own check raised. A check
    that raises counts as not set up: it must not stop the poll, a page, or
    another collector. The log says so once, until the check works again."""
    try:
        found = bool(collector.configured(settings))
    except PLUGIN_ERRORS as e:
        if name not in _CHECK_LOGGED:
            _CHECK_LOGGED.add(name)
            log_plugin_error("collector %r: configured() failed", name, e)
        return False, e
    _CHECK_LOGGED.discard(name)
    return found, None


def available(settings: Settings) -> dict[str, Collector]:
    found = {n: c for n, c in all_collectors().items() if check_configured(n, c, settings)[0]}
    return found | {n: Unusable(n, why) for n, why in settings.unusable.items()}


def poll_mode(collector: Collector, settings: Settings) -> str | None:
    """The optional `poll_mode(settings)` a collector may define (#83): a
    short label for a setting that changes what a poll costs, such as
    LibreNMS's "discards on". The poll time record keeps recent times per
    label, so the cost with and without the setting stays readable after
    a toggle. None when the collector doesn't say, or its answer is
    unusable: the label is a convenience and never fails a poll."""
    fn = getattr(collector, "poll_mode", None)
    if not callable(fn):
        return None
    try:
        mode = fn(settings)
    except PLUGIN_ERRORS:
        return None
    return mode[:40] if isinstance(mode, str) and mode else None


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
