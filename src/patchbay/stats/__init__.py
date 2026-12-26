"""Pluggable statistics backends (graphs and, later, numeric rate samples).

Core code (the `/graph` proxy, the device page, snapshots, and a future rate
step) talks only to this registry. A backend is an adapter in this package:
importing its module registers it with `register()`, so adding a backend (for
example a direct VictoriaMetrics adapter) is a new module here, with no change
to web.py, templates, or snapshot.py. Built-in modules are discovered
automatically below.
"""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

DEFAULT_BACKEND = "librenms"

GRAPH_IMAGES = {"image/svg+xml", "image/png", "image/gif", "image/jpeg", "image/webp"}
GRAPH_TYPES = {"port_bits", "port_upkts", "port_errors"}
DEVICE_GRAPH_TYPES = {"device_processor", "device_mempool",
                      "device_storage", "device_temperature"}


class GraphSourceError(Exception):
    """The configured statistics backend could not be reached or answered
    unusably (connection error, timeout, undecodable body, redirect loop).
    Distinct from "no such graph" (None), so a caller can stop asking and say
    why."""


@dataclass(frozen=True)
class SettingSpec:
    """One setting owned by a backend: stored, validated, and shown on
    Settings under the statistics section. `kind` is `text` or `flag`."""
    name: str
    default: Any
    check: Callable[[Any], Any]
    kind: str = "text"
    title: str = ""
    help: str = ""
    docs: str = "configuration.md#statistics-backend"
    label: str = ""


@dataclass(frozen=True)
class SourceSpec:
    """The backend's optional built-in data source (address, credential,
    UI words). Its name is the backend's name."""
    title: str
    address: str
    parts: dict[str, str]
    vars: dict[str, tuple[str, ...]]
    part_labels: dict[str, tuple[str, bool]] = field(default_factory=dict)
    example: str = ""
    hint: str = ""
    search: str = ""
    url: bool | None = None


@dataclass(frozen=True)
class StatsBackend:
    """One statistics backend. `capabilities` names what the adapter can do
    (`graphs`, `rates`, `health`). Methods receive the `Settings` object and
    return backend-neutral results; errors that mean "unreachable" may raise
    `httpx.RequestError`/`sources.BadCA` and the dispatcher wraps them in
    `GraphSourceError`. A backend may also declare its own settings, data
    source, and Test connection probe, so its module is self-contained."""
    name: str
    title: str
    capabilities: frozenset[str]
    configured: Callable[[Any], bool]
    fetch_graph: Callable[..., tuple[bytes | str, str] | None] | None = None
    collect_rates: Callable[..., Any] | None = None
    rrd_captions: bool = False
    settings: tuple[SettingSpec, ...] = ()
    source: SourceSpec | None = None
    probe: Callable[[Any, Any], None] | None = None


BACKENDS: dict[str, StatsBackend] = {}


def register(backend: StatsBackend) -> StatsBackend:
    if not backend.name or backend.name in BACKENDS:
        raise ValueError(f"invalid or duplicate statistics backend: {backend.name!r}")
    BACKENDS[backend.name] = backend
    return backend


def backend_for(settings: Any) -> StatsBackend:
    """The configured backend. An unknown name falls back to the default; the
    settings checker refuses unknown names, so this is only a safety net."""
    name = getattr(settings, "stats_backend", None) or DEFAULT_BACKEND
    return BACKENDS.get(name) or BACKENDS[DEFAULT_BACKEND]


def fetch_graph_image(settings: Any, device: str, iface: str | None, gtype: str,
                      hours: int = 24, w: int = 700,
                      timeout: float | httpx.Timeout = 20,
                      ) -> tuple[bytes | str, str] | None:
    """(body, content-type) for a graph from the configured backend, or None
    when it is unconfigured or has no such graph. GraphSourceError when it is
    configured but unreachable. Shared by the /graph proxy and snapshot."""
    backend = backend_for(settings)
    if backend.fetch_graph is None:
        return None
    from .. import sources

    try:
        return backend.fetch_graph(settings, device, iface, gtype, hours, w, timeout)
    except (httpx.RequestError, sources.BadCA) as e:
        raise GraphSourceError(type(e).__name__) from e


def _load_builtins() -> None:
    for mod in sorted(pkgutil.iter_modules(__path__), key=lambda m: m.name):
        if mod.name.startswith("_"):
            continue
        importlib.import_module(f"{__name__}.{mod.name}")


_load_builtins()
