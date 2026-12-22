"""How the UI writes a clock time (#620): the server's local time, with the
zone's abbreviation. The zone comes from TZ, UTC when unset in a container.
Stored times, exports, file names, and MCP answers stay UTC."""

from __future__ import annotations

import time


def local_time(ts: float | None, fmt: str = "%Y-%m-%d %H:%M") -> str:
    """An epoch time as `2026-12-22 14:54 EST`, or "" for None. The
    abbreviation is the one in force at that moment, so it follows DST."""
    return "" if ts is None else time.strftime(f"{fmt} %Z", time.localtime(ts))


def local_zone() -> str:
    """The abbreviation in force now, for a time of day such as `03:00`."""
    return time.strftime("%Z", time.localtime())
