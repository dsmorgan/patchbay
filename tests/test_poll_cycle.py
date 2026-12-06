"""#206: `patchbay poll` and the web app's Poll button run one shared cycle
(patchbay.poll). Each test runs through both callers."""

from __future__ import annotations

import argparse
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from patchbay import db as pdb
from patchbay import poll


class _Collector:
    def __init__(self, name, seen, before=None):
        self.name, self.seen, self.before = name, seen, before

    def configured(self, settings):
        return True

    def collect(self, settings, conn):
        self.seen.append(f"collect {self.name}")
        if self.before:
            self.before()
        pdb.upsert_device(conn, name=f"sw-{self.name}", source=self.name)
        return "1 device"


def _run_cli(monkeypatch, cols, source=None):
    from patchbay import cli

    monkeypatch.setattr(cli, "available", lambda s: cols)
    rc = cli.cmd_poll(argparse.Namespace(source=[source] if source else None))
    return rc == 0


def _run_web(monkeypatch, cols, source=None):
    import patchbay.web as web
    from patchbay import collectors

    monkeypatch.setattr(collectors, "available", lambda s: cols)
    r = TestClient(web.app).post("/ops/poll", params={"source": source} if source else None)
    assert r.status_code == 200
    return not any(line.startswith("[fail]") for line in r.json()["lines"])


@pytest.fixture(params=["cli", "web"])
def run(request):
    return {"cli": _run_cli, "web": _run_web}[request.param]


@pytest.fixture
def path(clean_env, tmp_path):
    p = str(tmp_path / "test.db")
    with pdb.connect(p) as c:
        pdb.init(c)
    return p


@pytest.fixture
def seen(monkeypatch):
    """Records each collect and normalize call, in order."""
    import patchbay.normalize as nm

    calls: list[str] = []
    real = nm.normalize

    def spy(*a, **k):
        calls.append("normalize")
        return real(*a, **k)

    monkeypatch.setattr(nm, "normalize", spy)
    return calls


def _last_poll(path):
    with pdb.connect(path) as c:
        return json.loads(pdb.get_state(c, "last_poll"))


def test_each_source_is_normalized_in_its_own_transaction(path, seen, run, monkeypatch):
    """The Poll button used to normalize only once, at the end, so pages
    read raw, half-normalized rows mid-poll (#38)."""
    cols = {"a": _Collector("a", seen), "b": _Collector("b", seen)}
    assert run(monkeypatch, cols)
    assert seen == ["collect a", "normalize", "collect b", "normalize", "normalize"]
    record = _last_poll(path)
    assert [line.split(":")[0] for line in record["lines"]] == [
        "[ok]   a", "[ok]   b", "[ok]   normalize"]
    assert isinstance(record["started"], float)     # a complete poll


def test_one_source_poll_keeps_the_previous_start(path, seen, run, monkeypatch):
    cols = {"a": _Collector("a", seen), "b": _Collector("b", seen)}
    assert run(monkeypatch, cols, source="a")
    assert seen == ["collect a", "normalize", "normalize"]
    assert _last_poll(path).get("started") is None


def test_a_commit_that_outwaits_the_busy_timeout_fails_only_its_source(
        path, seen, run, monkeypatch):
    """A reader that holds the database past the busy timeout (a backup on
    slow storage) used to raise out of the CLI's cycle: no later source, no
    alerting, no poll record (#206)."""
    monkeypatch.setattr(poll, "POLL_BUSY_TIMEOUT", 0.2)
    reader: list[sqlite3.Connection] = []

    def hold():          # a long read starts while source a is collecting
        r = sqlite3.connect(path)
        r.execute("BEGIN")
        r.execute("SELECT COUNT(*) FROM devices").fetchone()
        reader.append(r)

    def let_go():        # ...and ends before source b commits
        reader.pop().close()

    cols = {"a": _Collector("a", seen, before=hold),
            "b": _Collector("b", seen, before=let_go)}
    assert not run(monkeypatch, cols)
    with pdb.connect(path) as c:
        names = [r[0] for r in c.execute("SELECT name FROM devices ORDER BY name")]
    assert names == ["sw-b"]                       # a rolled back, b landed
    record = _last_poll(path)
    assert any(line.startswith("[fail] a: commit: ") for line in record["lines"])
    assert "[ok]   b: 1 device" in record["lines"]
    assert record.get("started") is None           # a failed poll


def test_a_failed_closing_commit_sends_no_notifications(path, monkeypatch):
    """Alerting's state rolls back with a failed commit, so its notes must
    not leave: the next cycle would raise and send them again."""
    from patchbay import alerting
    from patchbay.config import load_settings

    monkeypatch.setattr(poll, "POLL_BUSY_TIMEOUT", 0.2)
    reader: list[sqlite3.Connection] = []

    def run_alerting(conn, settings):
        pdb.set_state(conn, "alerted", "1")
        r = sqlite3.connect(path)
        r.execute("BEGIN")
        r.execute("SELECT COUNT(*) FROM devices").fetchone()
        reader.append(r)
        return ["a note"]

    monkeypatch.setattr(alerting, "run", run_alerting)
    report = poll.Report()
    with pdb.connect(path) as conn:
        try:
            cycle = poll.run_cycle(conn, load_settings(), {}, report,
                                   configured=[], full=True)
        finally:
            reader.pop().close()
    assert cycle.notes == [] and not cycle.ok and cycle.started is None
    assert report.lines[-1].startswith("[fail] poll record: commit: ")
    with pdb.connect(path) as c:
        assert pdb.get_state(c, "alerted") is None


def test_the_cycle_restores_the_connections_busy_timeout(path):
    from patchbay.config import load_settings

    with pdb.connect(path) as conn:
        conn.execute("PRAGMA busy_timeout = 1234")
        poll.run_cycle(conn, load_settings(), {}, poll.Report(),
                       configured=[], full=True)
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 1234
