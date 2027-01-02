"""Opt-in port-rate collectors for statistics backends that offer rates.

Each registered backend with `collect_rates` gets a collector under its own
name, so a third backend adds rate polling by registering itself, with no
core edit. A collector runs only when it is the configured backend and
`stats_rate_poll` is on, so LibreNMS/Omada/UniFi keep their existing rate
collection by default. The backend adapter does the fetch-then-write work;
this wrapper gives the poll a collector name, a source row, and poll timing.
"""

from __future__ import annotations

import sqlite3

from .. import source_kinds, stats
from ..config import Settings
from . import register


class BackendRates:
    kind = source_kinds.OTHER

    def __init__(self, backend: stats.StatsBackend) -> None:
        self.backend = backend
        self.name = backend.name
        self.title = backend.title

    def configured(self, settings: Settings) -> bool:
        active = stats.backend_for(settings)
        return bool(getattr(settings, "stats_rate_poll", False)
                    and active is self.backend
                    and self.backend.collect_rates is not None
                    and self.backend.configured(settings))

    def unusable_matters(self, settings: Settings) -> bool:
        return bool(getattr(settings, "stats_rate_poll", False)
                    and stats.backend_for(settings) is self.backend)

    def collect(self, settings: Settings, conn: sqlite3.Connection) -> str:
        if self.backend.collect_rates is None:
            raise RuntimeError(f"{self.backend.title} has no rate collection")
        return self.backend.collect_rates(settings, conn)


_RATES = {b.name: register(BackendRates(b))
          for b in stats.BACKENDS.values() if b.collect_rates is not None}
globals().update(_RATES)
