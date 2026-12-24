"""Shared fixtures. Every test runs against throwaway in-memory/tmp SQLite —
no network, no site data. Fixture payloads are fully synthetic (RFC 5737
addresses, fake names); see CONTRIBUTING.md.
"""

from __future__ import annotations

import faulthandler
import os
import sqlite3
import sys
import threading
import time

import pytest

from patchbay import db as pdb

# pages write clock times in the server's zone (#620): pin it, so the suite
# reads the same on every machine
os.environ["TZ"] = "UTC"
time.tzset()


@pytest.fixture()
def server_zone(monkeypatch):
    """set(name) runs the rest of the test in that zone, then restores it."""
    def set_zone(name: str) -> None:
        monkeypatch.setenv("TZ", name)
        time.tzset()

    yield set_zone
    monkeypatch.undo()
    time.tzset()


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
    runs filters scheduling noise, the small floor covers calls too fast
    to time, and a failed pair is measured once more before the test
    fails, since a burst of load can land on one size alone. A run far
    over budget ends its sample early, so a real regression fails in
    seconds, not minutes. Size k so the small input of a quadratic scan
    takes a few hundredths of a second at least, or the floor hides it."""
    def best(fn, text, budget: float | None = None) -> float:
        times = []
        for _ in range(3):
            t = time.perf_counter()
            fn(text)
            times.append(time.perf_counter() - t)
            if budget is not None and (times[-1] < budget or times[-1] > 3 * budget):
                break       # within budget, or too far over for a rerun to help
        return min(times)

    def check(fn, make, k: int) -> None:
        small_text, big_text = make(k), make(4 * k)
        for _ in range(2):
            small = best(fn, small_text)
            budget = 8 * small + 0.05
            big = best(fn, big_text, budget)
            if big < budget:
                return
        raise AssertionError(
            f"{big:.3f}s at 4x the input against {small:.3f}s: not linear")
    return check


@pytest.fixture(autouse=True)
def _forget_oxidized_caches():
    """Oxidized's node names and scrubbed revision texts are cached per URL
    for a minute, and tests share one fake URL: no test may answer from
    another's node list or text. Scrubbed texts are cached by content, so
    a test that changes the scrubber's rules must not see another's."""
    from patchbay import config_repo, config_view
    config_view.forget_ox_names()
    config_view.forget_ox_texts()
    config_view.forget_shown_texts()
    config_repo.forget_index()
    yield
    config_view.forget_ox_names()
    config_view.forget_ox_texts()
    config_view.forget_shown_texts()
    config_repo.forget_index()


@pytest.fixture(autouse=True)
def _not_started():
    """A command that ran in one test must not keep the next from creating
    its database (db.set_started, #716)."""
    pdb.set_started(False)
    yield
    pdb.set_started(False)


@pytest.fixture(autouse=True)
def _no_dns_fallback():
    """`patchbay poll`, `web`, and `pin-ips` wrap socket.getaddrinfo for the
    process (dns_fallback, #307): no test may leave it wrapped for the next."""
    from patchbay import dns_fallback
    dns_fallback.uninstall()
    yield
    dns_fallback.uninstall()


@pytest.fixture(autouse=True)
def _no_pin_dns(monkeypatch):
    """The pin step runs in every poll with LibreNMS (#309) and looks up each
    device's name: no test may ask the real resolver. Tests that need answers
    set pin_ips._lookup themselves."""
    from patchbay import pin_ips
    monkeypatch.setattr(pin_ips, "_lookup", lambda name: frozenset())


@pytest.fixture(autouse=True)
def _link_dirs_are_volumes(monkeypatch):
    """managed.dir_present counts only a mount (#465), and a tmp_path folder
    isn't one: in tests, an existing folder stands for the stack file's volume.
    A test of the mount check sets managed.is_volume back to the real one."""
    from patchbay import managed
    monkeypatch.setattr(managed, "is_volume", os.path.isdir)


@pytest.fixture(autouse=True)
def update_requests(monkeypatch):
    """The poller's daily check for a newer release (#331) asks GitHub: no
    test may. Every poll in the suite runs with the check on, so `fetch` is
    replaced for all of them by a stub that records the attempt and fails like
    a machine with no network (the check then stores a failure and goes on).
    A test of the check hands it a fake answer, or its own transport, and a
    test of the setting reads this list."""
    import httpx
    from patchbay import update_check

    asked: list[str] = []

    def no_network():
        asked.append(update_check.URL)
        raise httpx.ConnectError("no network in tests")

    monkeypatch.setattr(update_check, "fetch", no_network)
    return asked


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


@pytest.fixture(autouse=True)
def _no_scheduled_backup(monkeypatch):
    """The poller takes a scheduled backup once a day (#341), by the clock of
    the machine that runs the suite: no other test may depend on it. A test
    of the backup keeps the real step: `real_run = scheduled_backup.run` at import."""
    from patchbay import scheduled_backup

    monkeypatch.setattr(scheduled_backup, "run", lambda settings, now=None: [])


# A test that runs this long is hung (the slowest takes about 6 s): print what
# it was and where every thread is, then stop the run, so a hang ends the job
# in minutes with the stacks in the log, and not at the job's stop.
# faulthandler_timeout only reports.
TEST_LIMIT_S = 240


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem):
    def hung():
        try:
            # the test's output capture would swallow all of this
            if capture := item.config.pluginmanager.getplugin("capturemanager"):
                capture.suspend_global_capture(in_=True)
            out = sys.__stderr__
            out.write(f"\n{item.nodeid} ran for more than {TEST_LIMIT_S} s: stopping the run\n")
            out.flush()
            faulthandler.dump_traceback(file=out, all_threads=True)
        finally:
            os._exit(1)
    done = threading.Event()        # not a Timer: tests count those

    def watch():
        if not done.wait(TEST_LIMIT_S):
            hung()
    threading.Thread(target=watch, daemon=True).start()
    try:
        return (yield)
    finally:
        done.set()


RAW_STOPS = []      # what tests.test_sources.serve_raw adds: ends a listener


@pytest.fixture(autouse=True)
def _end_raw_servers():
    """The listeners that serve_raw opened, ended with the test: the accepting
    threads would otherwise stay for the whole run."""
    yield
    while RAW_STOPS:
        RAW_STOPS.pop()()


@pytest.fixture(autouse=True)
def _no_dns_lookups(monkeypatch):
    """A page that looks a name up (#673) gets no answer: no test asks a real
    resolver. A test that needs one patches these again."""
    from patchbay import name_lookup
    monkeypatch.setattr(name_lookup, "_resolve", lambda name: [])
    monkeypatch.setattr(name_lookup, "_reverse", lambda ip: "")
    name_lookup.clear()
