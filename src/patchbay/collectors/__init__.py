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

See docs/collectors.md for the authoring guide and the contract a collector
must honor (own your rows, prune what your source stops reporting, never
resolve conflicts — that's the normalizer's job).
"""

from __future__ import annotations

import sqlite3
from typing import Callable, Protocol

from ..config import Settings


class Collector(Protocol):
    name: str

    def configured(self, settings: Settings) -> bool: ...
    def collect(self, settings: Settings, conn: sqlite3.Connection) -> str:
        """Run one poll cycle; returns a short human-readable summary."""


_REGISTRY: dict[str, Collector] = {}


def register(collector: Collector) -> Collector:
    _REGISTRY[collector.name] = collector
    return collector


_discovered = False
# One record per third-party entry point, for the Settings page: the entry
# point's name, its "module:attr" target, and why it failed to load ("" when
# it loaded).
_PLUGINS: list[dict[str, str]] = []


def _short_error(e: Exception) -> str:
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


def log_plugin_error(message: str, name: str, e: Exception) -> None:
    """Log where a plugin's exception came from, never what it said: the
    class name and stack frames of the exception and of each chained cause
    or context, plus a missing module's name. Its message can hold a
    credential in any form, so it is not logged."""
    import logging
    import traceback

    parts, seen, x = [], set(), e
    while x is not None and id(x) not in seen:
        seen.add(id(x))
        mod = _safe_module(x)
        parts.append(f"{type(x).__name__}{f' (module {mod})' if mod else ''}\n"
                     + "".join(traceback.format_tb(x.__traceback__)))
        x = x.__cause__ or x.__context__
    logging.getLogger(__name__).warning(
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
            collector = obj() if callable(obj) and not hasattr(obj, "collect") else obj
            register(collector)
            _PLUGINS.append({"name": ep.name, "target": ep.value, "error": "",
                             "collector": collector.name})
        except Exception as e:
            _PLUGINS.append({"name": ep.name, "target": ep.value,
                             "error": _short_error(e), "collector": ""})
            log_plugin_error("collector plugin %r failed to load", ep.name, e)


def all_collectors() -> dict[str, Collector]:
    # import here so registration side effects run exactly once, lazily
    from . import librenms, opnsense, oxidized, pfsense, phpipam, unifi, vsphere  # noqa: F401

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


def available(settings: Settings) -> dict[str, Collector]:
    found = {n: c for n, c in all_collectors().items() if c.configured(settings)}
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
    except Exception:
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
