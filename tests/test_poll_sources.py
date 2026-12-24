"""#718: the order of the sources in a poll, a source whose plugin isn't
installed, and a source that never finishes."""

from __future__ import annotations

import contextlib
import itertools
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from patchbay import attention, collectors, config, db as pdb, poll, settings_store, source_kinds
from patchbay.config import load_settings
from patchbay.settings_store import change_sources
from tests.test_plugin_contract import install, plugin  # noqa: F401  (a fixture)

SRC = Path(__file__).parent.parent / "src"


class Source:
    """A source that reports `devices`, or does what `does` says."""

    def __init__(self, name, *devices, kind=None, does=None, **fields):
        self.name, self.devices, self.does, self.fields = name, devices, does, fields
        if kind:
            self.kind = kind
        self.polls = 0

    def configured(self, settings):
        return True

    def collect(self, settings, conn):
        self.polls += 1
        if self.does:
            self.does(conn)
        for d in self.devices:
            pdb.upsert_device(conn, name=d, source=self.name, **self.fields)
        if self.name not in source_kinds.built_in() or self.devices:
            pdb.retire_devices(conn, source=self.name, keep=self.devices or None)
        return f"{len(self.devices)} devices"


@pytest.fixture
def path(clean_env, tmp_path):
    p = str(tmp_path / "test.db")
    with pdb.connect(p) as c:
        pdb.init(c)
    return p


def run(path, *cols, full=True):
    report = poll.Report()
    with pdb.connect(path) as conn:
        cycle = poll.run_cycle(conn, load_settings(), {c.name: c for c in cols}, report,
                               configured=[c.name for c in cols], full=full)
    return cycle, report.lines


def rows(path, sql, *args):
    with pdb.connect(path) as c:
        return [tuple(r) for r in c.execute(sql, args)]


def fail(conn):
    raise RuntimeError("no answer")


# --- order ----------------------------------------------------------------------

@pytest.mark.parametrize("name", ["aruba", "zcontroller"])
def test_a_source_that_knows_the_hardware_wins_whatever_its_name(path, name):
    mon = Source("mon", "ap1", kind="monitoring", model="linux box")
    ctl = Source(name, "ap1", kind="controller", model="AP-515")
    for _ in range(2):
        assert run(path, ctl, mon)[0].ok
        assert rows(path, "SELECT source, model FROM devices") == [(name, "AP-515")]


def test_monitoring_sources_go_first_and_the_rest_by_name():
    cols = {**collectors.built_in_collectors(), "aruba": Source("aruba", kind="controller"),
            "zabbix": Source("zabbix", kind="monitoring"), "plain": Source("plain")}
    assert [n for n, _ in poll._in_order(cols)] == [
        "librenms", "oxidized", "zabbix",
        "aruba", "grafana", "opnsense", "pfsense", "phpipam", "plain", "unifi", "vsphere"]


def test_only_one_pair_of_built_in_sources_changes_places():
    """Oxidized now goes before OPNsense. It writes no device, port, link, or
    endpoint, so no field of one depends on which of the two is later."""
    built_in = collectors.built_in_collectors()
    now = [n for n, _ in poll._in_order(built_in)]
    swapped = [(a, b) for a, b in itertools.combinations(sorted(built_in), 2)
               if now.index(a) > now.index(b)]
    assert swapped == [("grafana", "librenms"), ("grafana", "oxidized"),
                       ("opnsense", "oxidized")]
    text = (SRC / "patchbay/collectors/oxidized.py").read_text()
    for call in ("upsert_device", "upsert_interface", "upsert_link", "upsert_endpoint",
                 "upsert_vm", "retire_devices", "INTO devices", "UPDATE devices",
                 "INTO interfaces", "UPDATE interfaces"):
        assert call not in text


# --- a plugin that isn't installed --------------------------------------------------

@pytest.fixture
def gone(path, install, monkeypatch):  # noqa: F811
    install()
    monkeypatch.setenv("PATCHBAY_OPEN_SOURCE_EDITING", "on")
    with pdb.connect(path) as conn:
        settings_store.ensure(conn, config.environment(), settings_store.WEB)
        change_sources(conn, config.environment(), "a test", lambda doc, _: ({**doc, "plugins": [
            {"source": "acme", "settings": {"address": "https://acme.example.net"}}]}, {}))
    return path


def test_a_saved_source_without_its_plugin_fails_and_goes_stale(gone):
    settings = load_settings()
    cols = collectors.available(settings)
    assert list(cols) == ["acme"]
    cycle, lines = run(gone, *cols.values())
    assert not cycle.ok
    assert lines[0].startswith("[fail] acme: The plugin isn't installed. ")
    assert "put its wheel in the plugins folder" in lines[0]
    with pdb.connect(gone) as conn:
        assert attention.source_freshness(conn, settings)["acme"].stale
        assert pdb.saved_configured_sources(conn) == ["acme"]


def test_the_poll_command_runs_with_only_a_missing_plugin(gone, capsys):
    from patchbay import cli

    assert cli.main(["poll"]) == 1
    said = capsys.readouterr()
    assert "no data sources" not in said.err and "[fail] acme: The plugin isn't" in said.err


def test_a_plugin_that_fails_to_load_isnt_called_missing_for_sure(gone, install):  # noqa: F811
    def broken():
        raise ImportError("x")
    install(broken)
    assert "or didn't load" in load_settings().incomplete["acme"]


@pytest.mark.parametrize("attrs, why", [
    ({"contract_version": 3}, "Install a newer version of the plugin"),
    ({"contract_version": 99}, "Upgrade patchbay"), ({"kind": "x"}, "its kind isn't one")])
def test_a_plugin_that_is_refused_says_why_in_the_poll(gone, install, attrs, why):  # noqa: F811
    install(plugin(**{"name": "acme", **attrs}))
    cycle, lines = run(gone, *collectors.available(load_settings()).values())
    assert not cycle.ok and why in lines[0]
    assert lines[0].startswith("[fail] acme: The plugin didn't load: ")
    assert "Install it again" not in lines[0]


def test_a_refused_plugin_with_a_name_that_raises_is_only_reported(gone, install):  # noqa: F811
    bad = type(plugin(name=property(lambda self: 1 / 0), contract_version=3))
    assert "written for version 3" in install(bad)[0]["error"]
    assert "or didn't load" in load_settings().incomplete["acme"]


def test_what_a_source_saved_goes_when_its_deleted(gone):
    with pdb.connect(gone) as conn:
        pdb.save_state(conn, source="acme", value=1)

    def poll_all():
        run(gone, *collectors.available(load_settings()).values())
        with pdb.connect(gone) as conn:
            return pdb.load_state(conn, source="acme")
    assert poll_all() == 1      # its plugin isn't installed
    with pdb.connect(gone) as conn:
        change_sources(conn, config.environment(), "a test",
                       lambda doc, _: ({**doc, "plugins": []}, {}))
    assert poll_all() is None


def test_a_deleted_source_doesnt_come_back(gone):
    with pdb.connect(gone) as conn:
        change_sources(conn, config.environment(), "a test",
                       lambda doc, _: ({**doc, "plugins": []}, {}))
    assert collectors.available(load_settings()) == {}
    with pdb.connect(gone) as conn:
        assert attention.source_freshness(conn, load_settings()) == {}


def test_a_reader_without_the_plugins_still_lists_the_poll_s_sources(gone):
    """`patchbay mcp` may run without the poller's env file and plugins."""
    with pdb.connect(gone) as conn:
        pdb.save_configured_sources(conn, ["acme", "librenms"])
        assert set(attention.source_freshness(conn, load_settings())) == {"acme", "librenms"}


# --- the time limit -----------------------------------------------------------------

PLUGIN = '''
import itertools, os, socket, time
from patchbay import alerting, cli, db, poll, scheduled_backup, update_check
poll.SOURCE_LIMIT = 1.0      # for the healthy sources too
cli._sleep_interval = lambda stop, interval: stop.wait(600) and interval
update_check.run = lambda settings: None        # a test asks GitHub nothing
scheduled_backup.run = lambda settings: []

class Source:
    contract_version, settings_fields = 4, ()
    def __init__(self, name): self.name = name
    def configured(self, settings): return True
    def collect(self, settings, conn):
        db.upsert_device(conn, name="sw-" + self.name, source=self.name)
        if self.name == "bbb": self.hang(conn)
        return "1 device"
    def hang(self, conn):
        how = os.environ.get("HANG")
        if how == "unwritable marker":      # as one that a poll run as root left
            marker = poll._marker(os.environ["PATCHBAY_DB"])
            os.close(os.open(marker, os.O_CREAT, 0))
            time.sleep(600)
        elif how == "sleep":
            time.sleep(600)
        elif how == "network":
            s = socket.create_server(("127.0.0.1", 0))
            socket.create_connection(s.getsockname()).recv(1)
        elif how == "sqlite":
            conn.execute("PRAGMA cache_size = 5")   # so that it writes to the file early
            for n in itertools.count():
                db.upsert_device(conn, name=f"half{n}", source="bbb")
                conn.execute("SELECT * FROM devices").fetchone()
        elif how == "one statement":
            conn.execute("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) "
                         "SELECT count(*) FROM n").fetchone()

aaa, bbb, ccc = Source("aaa"), Source("bbb"), Source("ccc")
'''
HANGS = ("sleep", "network", "sqlite", "one statement")
TIMES = int(os.environ.get("HANG_TIMES", "2"))      # more, to look for a rare crash


@pytest.fixture
def real(tmp_path):
    """Runs `patchbay` in a process of its own, with three plugins; bbb can hang."""
    lib = tmp_path / "lib"
    info = lib / "hanging-1.0.dist-info"
    info.mkdir(parents=True)
    (lib / "hanging.py").write_text(PLUGIN)
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: hanging\nVersion: 1.0\n")
    (info / "entry_points.txt").write_text("[patchbay.collectors]\n" + "".join(
        f"{n} = hanging:{n}\n" for n in ("aaa", "bbb", "ccc")))
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "PATCHBAY_ENV": os.devnull,
           "PATCHBAY_DB": str(tmp_path / "p.db"),
           "PYTHONPATH": os.pathsep.join((str(SRC), str(lib)))}

    started = []

    def start(*args, hang=""):
        started.append(subprocess.Popen([sys.executable, "-m", "patchbay", *args],
                                        cwd=tmp_path,
                                        env={**env, "HANG": hang}, text=True,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT))
        return started[-1]
    start.path = str(tmp_path / "p.db")
    yield start
    for p in started:
        end_all(p)


def state(path, key):
    return next(iter(rows(path, "SELECT value FROM app_state WHERE key = ?", key)), (None,))[0]


def end_all(poller):
    """Kill a process that still runs, and the poll that a poller started, which
    is in a session of its own and holds the pipe open."""
    if poller.poll() is None:
        found = subprocess.run(["pgrep", "-P", str(poller.pid)], capture_output=True, text=True)
        poller.kill()
        for pid in found.stdout.split():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid), signal.SIGKILL)


def healthy(path):
    assert rows(path, "PRAGMA integrity_check") == [("ok",)]
    assert not rows(path, "PRAGMA foreign_key_check")
    assert state(path, "poll_lease") is None and not os.path.exists(poll._marker(path))
    assert not rows(path, "SELECT 1 FROM devices WHERE name LIKE 'half%'")


@pytest.mark.parametrize("how", HANGS)
def test_a_poll_whose_source_hangs_ends_and_the_next_one_goes_on_without_it(real, how):
    p = real("poll")
    out = p.communicate(timeout=60)[0]
    assert p.returncode == 0, out
    before = rows(real.path, "SELECT name, source FROM devices ORDER BY name")
    for _ in range(TIMES):
        p = real("poll", hang=how)
        out = p.communicate(timeout=60)[0]
        assert p.returncode == poll.OUT_OF_TIME, out
        assert "[fail] bbb: didn't finish within" in out and "in hang" in out
        started = time.monotonic()
        p = real("poll", hang=how)
        out = p.communicate(timeout=60)[0]
        assert p.returncode == 1 and time.monotonic() - started < 30, out    # not the lease's 180 s
        assert "[fail] bbb: ran out of time, so patchbay doesn't poll it for 60 more minutes" in out
        assert "[ok]   aaa" in out and "[ok]   ccc" in out and "another poll" not in out
        healthy(real.path)
        assert rows(real.path, "SELECT name, source FROM devices ORDER BY name") == before
        assert json.loads(state(real.path, "poll_times"))["bbb"]["ok"] is False
        # someone who polls it alone doesn't wait, and a good poll ends the hold
        p = real("poll", "--source", "bbb")
        out = p.communicate(timeout=60)[0]
        assert p.returncode == 0 and "[ok]   bbb" in out
        assert state(real.path, poll.TIMEOUTS) == "{}"


@pytest.mark.parametrize("how", HANGS)
def test_the_poller_polls_again_at_once_without_the_source_that_hung(real, how):
    for _ in range(TIMES):
        p = real("poller", hang=how)
        lines = []
        stop = threading.Timer(60, end_all, (p,))      # ends the loop below if nothing comes
        stop.start()
        try:
            for line in p.stdout:
                lines.append(line)
                if "normalize:" in line:        # the second poll's end
                    break
            p.terminate()
            out = "".join(lines) + p.communicate(timeout=60)[0]
        finally:
            stop.cancel()
        assert p.returncode == 0, out
        assert out.count("a source ran out of time and ended the poll") == 1
        assert "[fail] bbb: ran out of time" in out and "[ok]   ccc" in out
        healthy(real.path)
        assert json.loads(state(real.path, "last_poll"))["lines"]
        with pdb.connect(real.path) as c:
            pdb.set_state(c, poll.TIMEOUTS, "{}")


def test_a_poll_that_something_else_killed_blames_no_source(real):
    p = real("poll")
    p.communicate(timeout=60)
    with pdb.connect(real.path) as c:       # what a stop, a reboot, or the OOM killer leaves
        pdb.claim_poll_lease(c, "cli:1:dead", ttl=0)
        poll._begin(c, "bbb")
    p = real("poll")
    out = p.communicate(timeout=60)[0]
    assert p.returncode == 0 and "[ok]   bbb" in out


def ran_out(path, name):
    """What a poll that ended itself while it collected `name` leaves."""
    with pdb.connect(path) as c:
        Path(poll._marker(path)).write_text(poll._begin(c, name))


def test_a_source_that_ran_out_of_time_is_left_out_for_an_hour(path, monkeypatch):
    from patchbay import alerting

    at, alerted = [1_800_000_000.0], []
    monkeypatch.setattr(pdb, "now", lambda: at[0])
    monkeypatch.setattr(alerting, "run", lambda c, s: alerted.append(1) or [])
    a, b = Source("a", "sw1"), Source("b", "sw2")
    ran_out(path, "a")
    at[0] += 86400      # cron polls once a day: this poll still comes without it
    for _ in range(2):
        cycle, lines = run(path, a, b)
        assert not cycle.ok and cycle.started is None
        assert lines[0].startswith("[fail] a: ran out of time") and "[ok]   b: 1 devices" in lines
        at[0] += 1799
    assert a.polls == 0 and len(alerted) == 2
    at[0] += 3
    assert run(path, a, b)[0].ok and a.polls == 1


def test_the_web_app_never_tries_a_source_that_ran_out_of_time(path):
    """Nothing would end it there, and it would keep the lease."""
    ran_out(path, "a")
    a, b = Source("a", "sw1"), Source("b", "sw2")
    run(path, a, b)
    held = state(path, poll.TIMEOUTS)
    cycle, lines = run(path, a, full=False)
    assert not cycle.ok and a.polls == 0 and state(path, poll.TIMEOUTS) == held != "{}"
    assert "run `patchbay poll --source a`" in lines[0]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
def test_a_marker_that_cant_be_read_goes(path):
    marker = Path(poll._marker(path))
    marker.write_text("another user's")
    marker.chmod(0)
    assert run(path, Source("a"))[0].ok
    assert not marker.exists()


def test_a_marker_that_cant_be_written_is_replaced(real):
    p = real("poll", hang="unwritable marker")
    out = p.communicate(timeout=60)[0]
    assert p.returncode == poll.OUT_OF_TIME, out
    out = real("poll").communicate(timeout=60)[0]
    assert "[fail] bbb: ran out of time" in out and "[ok]   ccc" in out
    healthy(real.path)


def test_an_old_marker_blames_no_source(path):
    ran_out(path, "a")
    with pdb.connect(path) as c:
        poll._begin(c, "b")
    assert run(path, Source("a"), Source("b"))[0].ok
    assert not os.path.exists(poll._marker(path))


def test_the_web_apps_poll_never_ends_the_process(path, monkeypatch):
    from fastapi.testclient import TestClient

    import patchbay.web as web

    seen = []
    real_limit = poll._time_limit
    monkeypatch.setattr(poll, "_time_limit", lambda limit, *a: seen.append(limit) or real_limit(limit, *a))
    monkeypatch.setattr(collectors, "available", lambda s: {"a": Source("a", "sw1")})
    assert TestClient(web.app).post("/ops/poll").status_code == 200
    assert seen == [None]


def test_the_limit_leaves_room_beyond_what_the_requests_may_take():
    from patchbay import limits

    assert poll.SOURCE_LIMIT >= 2 * limits.POLL_S


# --- what one source leaves behind ----------------------------------------------------

def test_the_row_factory_is_put_back_after_each_source(path):
    def change_it(conn):
        conn.row_factory = None
    assert run(path, Source("a", "sw1", does=change_it), Source("b", "sw2"))[0].ok


class Hostile(Exception):
    def __str__(self):
        raise ValueError("no text")


def test_an_error_that_cant_be_printed_fails_only_its_source(path):
    def bad(conn):
        raise Hostile
    _, lines = run(path, Source("a", does=bad), Source("b", "sw2"))
    assert lines[0] == "[fail] a: Hostile" and "[ok]   b: 1 devices" in lines


def test_a_failure_to_record_a_failed_source_doesnt_end_the_poll(path, monkeypatch):
    def broken(*a, **k):
        if k.get("ok") is False:
            raise TypeError("bug")
    monkeypatch.setattr(pdb, "record_poll_time", broken)
    _, lines = run(path, Source("a", does=fail), Source("b", "sw2"))
    assert "[fail] a: no answer" in lines and "[ok]   b: 1 devices" in lines


def test_a_failure_to_save_the_poll_record_keeps_what_the_sources_collected(path, monkeypatch):
    def broken(*a, **k):
        raise TypeError("bug")
    monkeypatch.setattr(pdb, "save_last_poll", broken)
    cycle, lines = run(path, Source("a", "sw1"))
    assert not cycle.ok and cycle.notes == [] and lines[-1] == "[fail] poll record: TypeError"
    assert rows(path, "SELECT name FROM devices") == [("sw1",)]


def test_a_line_that_the_terminal_cant_show_is_printed_escaped(monkeypatch):
    import io

    out = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    monkeypatch.setattr(sys, "stdout", out)
    poll.print_line("[ok]   a: caf\u00e9 \ud800", False)
    assert out.buffer.getvalue() == b"[ok]   a: caf\\xe9 \\ud800\n"
