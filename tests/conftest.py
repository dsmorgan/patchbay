"""Shared fixtures. Every test runs against throwaway in-memory/tmp SQLite —
no network, no site data. Fixture payloads are fully synthetic (RFC 5737
addresses, fake names); see CONTRIBUTING.md.
"""

from __future__ import annotations

import os
import sqlite3
import time

import pytest

from patchbay import db as pdb


@pytest.fixture()
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    pdb.init(c)
    yield c
    c.close()


@pytest.fixture()
def assert_linear():
    """check(fn, make, k): fail when fn(make(4 * k)) takes much more than 4
    times fn(make(k)). A budget relative to the same call on a quarter of
    the input holds on a loaded machine, where an absolute one doesn't: a
    linear scan grows about 4 times, a quadratic one 16. The best of three
    runs filters scheduling noise, and the small floor covers calls too
    fast to time. Size k so the small input of a quadratic scan takes a
    few hundredths of a second at least, or the floor hides it."""
    def best(fn, text, runs: int = 3, under: float | None = None) -> float:
        times = []
        for _ in range(runs):
            t = time.perf_counter()
            fn(text)
            times.append(time.perf_counter() - t)
            if under is not None and times[-1] < under:
                break               # within budget: no need to run again
        return min(times)

    def check(fn, make, k: int) -> None:
        small = best(fn, make(k))
        budget = 8 * small + 0.05
        big = best(fn, make(4 * k), under=budget)
        assert big < budget, (
            f"{big:.3f}s at 4x the input against {small:.3f}s: not linear")
    return check


@pytest.fixture(autouse=True)
def _forget_oxidized_caches():
    """Oxidized's node names and scrubbed revision texts are cached per URL
    for a minute, and tests share one fake URL: no test may answer from
    another's node list or text. Scrubbed texts are cached by content, so
    a test that changes the scrubber's rules must not see another's."""
    from patchbay import config_view
    config_view.forget_ox_names()
    config_view.forget_ox_texts()
    config_view.forget_shown_texts()
    yield
    config_view.forget_ox_names()
    config_view.forget_ox_texts()
    config_view.forget_shown_texts()


@pytest.fixture()
def clean_env(tmp_path, monkeypatch):
    """A hermetic environment: no site .env, throwaway DB, and every
    PATCHBAY_*/source variable cleared so ambient shell state can't leak in."""
    for var in list(os.environ):
        if var.startswith(("PATCHBAY_", "LIBRENMS_", "IPAM_", "UNIFI_",
                           "OPNSENSE_", "PFSENSE_", "VSPHERE_", "OXIDIZED_")):
            monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("PATCHBAY_ENV", os.devnull)
    monkeypatch.setenv("PATCHBAY_DB", str(tmp_path / "test.db"))
    return monkeypatch
