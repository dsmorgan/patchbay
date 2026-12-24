"""`patchbay poller`: the supervisor loop stops on SIGTERM without waiting out
a sleep or killing a poll (#111)."""

import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from patchbay import cli


timers: list = []


@pytest.fixture()
def handlers():
    saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    timers.clear()
    yield
    for t in timers:    # a late SIGTERM must still find the poller's handler, or it ends pytest
        t.join()
    for s, h in saved.items():
        signal.signal(s, h)


class FakePoll:
    """A stand-in for the `patchbay poll` child: runs until released."""

    instances: list = []
    began = threading.Event()

    def __init__(self, *a, **kw):
        self.released = threading.Event()
        self.terminated = False
        self.signals: list = []
        self.at = time.monotonic()
        FakePoll.instances.append(self)
        FakePoll.began.set()

    def wait(self):
        self.released.wait(10)

    def poll(self):
        return 0 if self.released.is_set() else None

    def send_signal(self, sig):
        self.signals.append(sig)   # a leased poll ignores it: keeps running

    def terminate(self):
        self.terminated = True
        self.released.set()


@pytest.fixture()
def fake_polls(monkeypatch, clean_env, handlers):
    FakePoll.instances = []
    FakePoll.began = threading.Event()
    monkeypatch.setattr(cli.subprocess, "Popen", FakePoll)
    clean_env.setenv("PATCHBAY_POLL_INTERVAL", "3600")
    return FakePoll


def after(delay, fn, began=None):
    """fn, `delay` after the first poll began. The poller sets up its settings
    first, and on a busy machine that takes longer than any delay here."""
    began = began or FakePoll.began

    def run():
        if began.wait(60):
            time.sleep(delay)
            fn()
    timers.append(threading.Thread(target=run, daemon=True))
    timers[-1].start()


def term():
    os.kill(os.getpid(), signal.SIGTERM)


def run_poller(args=None):
    """Its exit code, and the time since the first poll began."""
    rc = cli.main(["poller", *(args or [])])
    return rc, time.monotonic() - FakePoll.instances[0].at if FakePoll.instances else None


def test_stop_during_sleep_exits_at_once(fake_polls):
    after(0.2, lambda: fake_polls.instances[0].released.set())  # poll ends
    after(0.5, term)                                            # then stop
    rc, took = run_poller()
    assert rc == 0
    assert took < 3                   # not the 3600 s interval
    assert len(fake_polls.instances) == 1


def test_stop_during_poll_lets_it_finish(fake_polls, capsys):
    after(0.2, term)
    after(0.6, lambda: fake_polls.instances[0].released.set())
    rc, took = run_poller()
    assert rc == 0
    assert 0.5 < took < 3             # waited for the poll, then stopped
    assert not fake_polls.instances[0].terminated
    assert len(fake_polls.instances) == 1   # and began no second one
    assert "stopping after this poll" in capsys.readouterr().out
    # told to give up only if it is still waiting for the lease (#109)
    assert fake_polls.instances[0].signals == [cli.STOP_WAITING]


def test_second_signal_aborts_the_poll(fake_polls, capsys):
    after(0.2, term)
    after(0.4, term)
    rc, took = run_poller()
    assert rc == 1
    assert took < 3
    assert fake_polls.instances[0].terminated
    err = capsys.readouterr().err
    assert "aborting the poll" in err and "cut short" in err


def test_wait_stops_with_the_signal(fake_polls, monkeypatch):
    tried = threading.Event()

    def down(*a, **k):
        tried.set()
        raise OSError("down")
    monkeypatch.setattr(cli, "WAIT_STEP", 30)
    monkeypatch.setattr(cli.socket, "create_connection", down)
    stopped = []
    after(0.3, lambda: (stopped.append(time.monotonic()), term()), tried)
    rc, _ = run_poller(["--wait", "librenms.example:8000"])
    assert rc == 0
    assert time.monotonic() - stopped[0] < 3
    assert fake_polls.instances == []   # stopped before the first poll


def test_wait_gives_up_and_polls_anyway(fake_polls, monkeypatch, capsys):
    monkeypatch.setattr(cli, "WAIT_STEP", 0.01)
    monkeypatch.setattr(cli, "WAIT_TRIES", 3)
    monkeypatch.setattr(cli.socket, "create_connection",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    after(0.3, lambda: fake_polls.instances[0].released.set())
    after(0.5, term)
    rc, _ = run_poller(["--wait", "librenms.example:8000"])
    assert rc == 0
    assert "still down after" in capsys.readouterr().out
    assert len(fake_polls.instances) == 1


def test_real_process_stops_in_a_second(tmp_path):
    """The shape that matters: PID-1-like, nothing configured so each poll
    exits at once, then SIGTERM during the sleep. Every source variable is
    cleared too: one exported in the shell would have the child poll it."""
    env = _clean_env(tmp_path, PATCHBAY_POLL_INTERVAL="3600")
    p = subprocess.Popen([sys.executable, "-m", "patchbay", "poller"], env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    late = threading.Timer(60, p.kill)      # ends the wait below if nothing comes
    late.start()
    try:
        assert any("no data sources" in line for line in p.stderr)      # the first poll
        time.sleep(0.5)        # it has gone; now asleep
        assert p.poll() is None
        p.send_signal(signal.SIGTERM)
        started = time.monotonic()
        out, _ = p.communicate(timeout=10)   # reads both pipes: none can fill
        assert p.returncode == 0
        assert time.monotonic() - started < 2
        assert "stopped" in out
    finally:
        late.cancel()
        if p.poll() is None:
            p.kill()


def _clean_env(tmp_path, **extra):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("PATCHBAY_", "LIBRENMS_", "IPAM_", "UNIFI_",
                                "OPNSENSE_", "PFSENSE_", "VSPHERE_", "OXIDIZED_"))}
    env.update(PATCHBAY_ENV=os.devnull, PATCHBAY_DB=str(tmp_path / "p.db"), **extra)
    return env


def _hold_lease(tmp_path):
    from patchbay import db

    with db.connect(str(tmp_path / "p.db")) as c:
        db.init(c)
        assert db.claim_poll_lease(c, "web:1:other", ttl=600) == db.LEASE_CLAIMED


@pytest.mark.skipif(cli.STOP_WAITING is None, reason="no SIGUSR1 here")
def test_a_stop_while_waiting_on_the_lease_exits_at_once(tmp_path):
    """#109 x #111: the child waits for another poll's lease (up to 15
    minutes). A stop must not sit that out until docker's grace period
    runs out and SIGKILLs the poller: the waiting child holds nothing, so
    it is told to give up, and the poller stops in seconds."""
    _hold_lease(tmp_path)
    # configured, but never reached: the poll waits for the lease first
    env = _clean_env(tmp_path, PATCHBAY_POLL_INTERVAL="3600",
                     OXIDIZED_URL="http://192.0.2.1:9")
    p = subprocess.Popen([sys.executable, "-m", "patchbay", "poller"], env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        time.sleep(4)          # the child is up and waiting on the lease
        assert p.poll() is None
        p.send_signal(signal.SIGTERM)
        started = time.monotonic()
        assert p.wait(timeout=15) == 0
        assert time.monotonic() - started < 5
        out, err = p.communicate(timeout=10)
        assert "another poll is running; waiting" in err
        assert "stopped while waiting" in out and "poller: stopped" in out
    finally:
        if p.poll() is None:
            p.kill()


@pytest.mark.skipif(cli.STOP_WAITING is None, reason="no SIGUSR1 here")
def test_a_leased_poll_ignores_the_give_up_signal(tmp_path):
    """Once a poll holds the lease, the poller's first stop lets it finish."""
    env = _clean_env(tmp_path)
    code = (
        "import os, signal, sys, time\n"
        "from patchbay import cli\n"
        "class Slow:\n"
        "    name = 'slow'\n"
        "    def configured(self, s): return True\n"
        "    def collect(self, s, conn):\n"
        "        os.kill(os.getpid(), cli.STOP_WAITING)\n"
        "        time.sleep(0.2)\n"
        "        return 'survived'\n"
        "cli.available = lambda s: {'slow': Slow()}\n"
        # the update check would ask GitHub: no test may (conftest.py can't
        # reach into this process)
        "from patchbay import update_check\n"
        "def no_network():\n"
        "    raise OSError('no network in tests')\n"
        "update_check.fetch = no_network\n"
        "sys.exit(cli.main(['poll']))\n")
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True,
                       text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert "[ok]   slow: survived" in r.stdout


# the LibreNMS wait comes from the settings (#329)

def _wait_targets(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "_wait_for", lambda targets, stop: seen.append(list(targets)))
    return seen


def run_one_poll(fake_polls):
    after(0.1, lambda: fake_polls.instances[0].released.set())
    after(0.3, term)
    assert run_poller()[0] == 0


@pytest.mark.parametrize("url, target", [
    ("http://librenms.example.net:8000", "librenms.example.net:8000"),
    ("http://librenms.example.net", "librenms.example.net:80"),
    ("https://librenms.example.net/", "librenms.example.net:443"),
    ("https://198.51.100.7:8443/x", "198.51.100.7:8443"),
])
def test_poller_waits_for_the_librenms_source_in_the_settings(
        fake_polls, monkeypatch, url, target):
    seen = _wait_targets(monkeypatch)
    monkeypatch.setenv("LIBRENMS_URL", url)
    monkeypatch.setenv("LIBRENMS_TOKEN", "t")
    run_one_poll(fake_polls)
    assert seen == [[target]]


def test_poller_without_a_librenms_source_does_not_wait(fake_polls, monkeypatch):
    seen = _wait_targets(monkeypatch)
    run_one_poll(fake_polls)
    assert seen == [[]]


def test_wait_flag_still_works_and_is_not_doubled(fake_polls, monkeypatch):
    seen = _wait_targets(monkeypatch)
    monkeypatch.setenv("LIBRENMS_URL", "http://librenms.example.net:8000")
    after(0.1, lambda: fake_polls.instances[0].released.set())
    after(0.3, term)
    cli.main(["poller", "--wait", "librenms.example.net:8000", "--wait", "db.example.net:5432"])
    assert seen == [["librenms.example.net:8000", "db.example.net:5432"]]


def test_the_settings_wait_has_the_wait_flags_bound(fake_polls, monkeypatch, capsys):
    monkeypatch.setattr(cli, "WAIT_STEP", 0.01)
    monkeypatch.setattr(cli, "WAIT_TRIES", 3)
    monkeypatch.setattr(cli.socket, "create_connection",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    monkeypatch.setenv("LIBRENMS_URL", "http://librenms.example.net:8000")
    after(0.1, lambda: fake_polls.instances[0].released.set())
    after(0.3, term)
    assert run_poller()[0] == 0
    assert "still down after" in capsys.readouterr().out
    assert len(fake_polls.instances) == 1      # polled anyway
