"""The move of the sources from the env files to the database never loses one
that another service has (#672). The web service and the poller each have an
environment of their own, and neither sees the other's, so each notes its
sources in the database (settings_store.note_env_sources)."""

import contextlib
import itertools
import json
import os
import shutil
import sqlite3
import threading
from dataclasses import dataclass, field

import pytest

from patchbay import cli, db, managed, poll, settings_store as st, sources
from patchbay.collectors import available
from patchbay.config import environment, load_settings

ENV = {
    "librenms": {"LIBRENMS_URL": "http://librenms.example.net", "LIBRENMS_TOKEN": "t"},
    "oxidized": {"OXIDIZED_URL": "http://config-backup:8888"},      # the stack's own, typed
    "unifi": {"UNIFI_URL": "https://unifi.example.net", "UNIFI_USER": "u", "UNIFI_PASS": "p"},
    "phpipam": {"IPAM_URL": "https://ipam.example.net", "IPAM_APP_ID": "patchbay", "IPAM_TOKEN": "t"},
    "pfsense": {"PFSENSE_HOST": "192.0.2.1", "PFSENSE_API_KEY": "k"},
}
OTHER = {st.WEB: st.POLLER, st.POLLER: st.WEB}


@dataclass
class Install:
    """Both services on one database, each with its own environment. `known`
    is what some service's environment is known to have: what a started
    service has, and before that, what the last poll used."""
    env: pytest.MonkeyPatch
    path: str
    has: dict[str, set[str]]
    signed_in: dict[str, bool]
    started: set[str] = field(default_factory=set)
    before: set[str] = field(default_factory=set)
    lost: set[str] | None = None        # by the move, once it happened

    @contextlib.contextmanager
    def as_(self, service):
        """This process as `service`: exactly its environment."""
        for name in sources.VARS:
            self.env.delenv(name, raising=False)
        for name in self.has.get(service, ()):
            for var, value in ENV[name].items():
                self.env.setenv(var, value)
        self.env.setenv("PATCHBAY_AUTH", "password" if self.signed_in.get(service) else "none")
        with db.connect(self.path) as conn:
            yield conn
        self._check()

    def known(self):
        before = set() if len(self.started) == 2 else self.before
        return before.union(*(self.has[s] for s in self.started))

    def moved(self):
        with db.connect(self.path) as conn:
            doc = st.read(conn).doc
        return {e["source"] for e in doc["sources"]} if "sources" in doc else None

    def _check(self):
        if self.lost is None and (moved := self.moved()) is not None:
            self.lost = self.known() - moved

    def start(self, service):
        self.started.add(service)
        with self.as_(service):
            cli._start_settings(service)

    def poll(self, service):
        with self.as_(service) as conn:
            report = poll.Report()
            settings = poll.current_settings(conn, report, service)
            poll.run_cycle(conn, settings, {}, report, service=service,
                           configured=list(available(settings)), full=True)

    def save(self, name="pfsense"):
        """Someone adds a source on the web service's Settings page. False if
        patchbay refuses because the sources are still in the env file."""
        entry = {"source": name, "address": "192.0.2.1"}
        with self.as_(st.WEB) as conn:
            try:
                st.change_sources(conn, environment(), "operator", lambda doc, saved: (
                    {**doc, "sources": [*doc.get("sources", []), entry]}, {name: {"key": "k"}}))
            except st.SourcesLocked:
                return False
        return True

    def held(self, service=st.WEB):
        with self.as_(service) as conn:
            return st.why_not_moved(conn, environment())

    def go_on(self):
        with self.as_(st.WEB) as conn:
            st.start_without(conn, environment(), "operator",
                             st.why_not_moved(conn, environment()).without)


@pytest.fixture()
def install(clean_env, tmp_path):
    """A maker of installs, with both of the stack's engines."""
    for role, name, engine, extra in (
            ("monitor", "LINK_DIR", "librenms", {"account": "patchbay", "token_id": 1,
                                                 "token": "1|linktoken",
                                                 "address": "http://monitor:8000"}),
            ("config-backup", "CONFIG_BACKUP_DIR", "oxidized",
             {"address": "http://config-backup:8888"})):
        folder = tmp_path / f"link-{role}"
        folder.mkdir()
        (folder / f"{role}.json").write_text(json.dumps(
            {"format": 1, "role": role, "engine": engine, **extra}))
        clean_env.setattr(managed, name, str(folder))
    empty = tmp_path / "empty.db"
    with db.connect(str(empty)) as c:
        db.init(c)
    count = itertools.count()

    def make(web=(), poller=(), signed_in=(), before=()):
        path = str(tmp_path / f"{next(count)}.db")
        shutil.copyfile(empty, path)
        os.chmod(path, 0o600)
        clean_env.setenv("PATCHBAY_DB", path)
        if before:
            with db.connect(path) as c:
                db.save_configured_sources(c, before)
        return Install(clean_env, path, {st.WEB: set(web), st.POLLER: set(poller)},
                       {s: s in signed_in for s in OTHER}, before=set(before))
    return make


# --- every order --------------------------------------------------------------

START_WEB, START_POLLER = ("start", st.WEB), ("start", st.POLLER)
POLL_WEB, POLL_POLLER = ("poll", st.WEB), ("poll", st.POLLER)
ORDERS = [o for o in itertools.permutations([START_WEB, START_POLLER, POLL_WEB, POLL_POLLER])
          if o.index(START_WEB) < o.index(POLL_WEB)
          and o.index(START_POLLER) < o.index(POLL_POLLER)]
# which sources the web service has, and which the poller
ENVS = [((), ()), ((), ("unifi",)), (("unifi",), ()), (("unifi",), ("unifi",)),
        (("phpipam",), ("unifi",)), (("phpipam",), ("phpipam", "unifi")),
        (("phpipam", "unifi"), ("phpipam",)), ((), ("librenms",)), (("librenms",), ("unifi",)),
        ((), ("oxidized",))]
SIGNED_IN = [(), (st.WEB,), (st.POLLER,), (st.WEB, st.POLLER)]
ENGINES = {"librenms", "oxidized"}      # what a poll of the stack's own engines records


@pytest.mark.parametrize("order", ORDERS, ids=lambda o: ", ".join(f"{a} {s}" for a, s in o))
@pytest.mark.parametrize("upgrade", [None, st.WEB, st.POLLER],
                         ids=["new", "upgrade-web-polled", "upgrade-poller-polled"])
def test_no_order_loses_a_source_or_holds_for_good(install, order, upgrade):
    """After each step: a move left out no source that a service is known to
    have. In the end, whoever is asked to decide can, and a new install with
    only the stack's engines was never asked."""
    for (web, poller), signed_in in itertools.product(ENVS, SIGNED_IN):
        case = f"web {web}, poller {poller}, signed in {signed_in}"
        before = ENGINES | set({st.WEB: web, st.POLLER: poller}[upgrade]) if upgrade else ()
        it = install(web, poller, signed_in, before)
        for action, service in order:
            getattr(it, action)(service)
            if not (web or poller or upgrade):
                assert it.held(service) is None, case
        it.signed_in = {st.WEB: True, st.POLLER: True}
        saved = it.save()
        assert not it.lost, (case, it.lost)
        if not saved:                       # held, and it says what to do
            missing = set(poller) - set(web)
            held = it.held()
            assert held and set(held.without) == missing, case
            it.go_on()
            assert it.save(), case
        elif not (web or poller):
            assert it.moved() == {"pfsense"}, case


@pytest.mark.parametrize("first", [st.WEB, st.POLLER])
@pytest.mark.parametrize("name", ["unifi", "librenms"])
@pytest.mark.parametrize("holder", [st.WEB, st.POLLER])
def test_a_variable_that_someone_removed_stops_holding(install, first, name, holder):
    """Once both services started without it, in either order."""
    it = install(**{holder: {name}})
    for service in OTHER:
        it.start(service)
        it.poll(service)
    asked = OTHER[holder]
    assert it.held(asked).without == (name,)
    it.has[holder] = set()
    it.poll(asked)
    assert it.held(asked).without == (name,)     # another service's poll says nothing about it
    for service in (first, OTHER[first]):
        it.start(service)
    assert it.held(st.WEB) is None and it.held(st.POLLER) is None


def test_the_hold_names_the_service_and_what_to_do(install):
    it = install(poller={"unifi"}, before={"phpipam"})
    it.start(st.WEB)
    assert str(it.held()).startswith("patchbay has polled phpIPAM, but this service")
    it.start(st.POLLER)
    said = str(it.held())
    assert said.startswith("The poller has UniFi in its environment, but this service has no "
                           "address or credential for it. Give both services the same environment.")
    assert "If you already removed it there, restart the poller." in said
    assert "go on without it" in said


def test_going_on_forgets_what_was_noted(install):
    it = install(web={"phpipam"}, poller={"unifi"})
    it.start(st.WEB), it.start(st.POLLER)
    it.signed_in[st.WEB] = True
    it.go_on()
    assert it.moved() == {"phpipam"}
    for again in (it.start, it.poll):       # and nothing notes it again
        again(st.POLLER)
        with db.connect(it.path) as conn:
            assert st.env_lists(conn) == {}


def test_a_signed_in_poller_waits_for_what_web_has(install):
    it = install(web={"phpipam", "unifi"}, poller={"unifi"}, signed_in=[st.POLLER])
    it.start(st.WEB)
    it.start(st.POLLER)
    it.poll(st.POLLER)
    assert it.moved() is None and it.held(st.POLLER).without == ("phpipam",)


def test_a_source_that_is_half_filled_in(install, clean_env):
    """Nothing polls it, so it holds nothing where it moves as it is. A
    service with no line of it would drop it."""
    clean_env.setitem(ENV, "librenms", {"LIBRENMS_URL": "http://librenms.example.net"})
    it = install(web={"librenms"}, poller={"librenms"})
    it.start(st.WEB), it.start(st.POLLER)
    assert it.held() is None
    it = install(poller={"librenms"})
    it.start(st.WEB), it.start(st.POLLER)
    assert it.held().without == ("librenms",)


# --- commands ---------------------------------------------------------------------

def test_a_command_never_speaks_for_a_service(install):
    it = install(poller={"unifi"})
    it.start(st.WEB), it.start(st.POLLER)
    it.has[st.COMMAND] = set()
    it.poll(st.COMMAND)                     # someone's `patchbay poll`, without UniFi
    assert it.held().without == ("unifi",)
    it.has[st.COMMAND] = {"phpipam"}        # and one from cron, with a source of its own
    it.poll(st.COMMAND)
    it.poll(st.WEB)
    assert it.held().without == ("phpipam", "unifi")
    assert "a patchbay poll that someone or a timer ran has phpIPAM" in str(it.held())
    it.has[st.COMMAND] = set()
    it.poll(st.COMMAND)
    assert it.held().without == ("unifi",)


def test_a_command_after_an_upgrade_doesnt_stand_for_the_poller(install):
    it = install(before={"unifi"})
    it.start(st.WEB)
    it.poll(st.COMMAND)
    it.poll(st.WEB)
    assert it.held().without == ("unifi",)


@pytest.mark.parametrize("args, service", [
    (["poll"], st.COMMAND), (["poll", "--service", "poller"], st.POLLER)])
def test_who_a_poll_notes_for(install, monkeypatch, args, service):
    from patchbay import scheduled_backup, update_check

    monkeypatch.setattr(update_check, "run", lambda *a, **k: None)
    monkeypatch.setattr(scheduled_backup, "run", lambda *a, **k: [])
    it = install()
    it.has[service] = {"unifi"}
    with it.as_(service):
        class Silent:
            def configured(self, settings): return True
            def collect(self, settings, conn): return "nothing"
        monkeypatch.setattr(cli, "available", lambda s: {"unifi": Silent()})
        assert cli.main(args) == 0
    with db.connect(it.path) as conn:
        assert st.env_lists(conn) == {service: {"unifi": True}}


def test_the_poller_names_itself_to_its_polls_and_its_start(monkeypatch, clean_env):
    seen = []

    class Child:
        def __init__(self, argv, **kwargs):
            seen.append(argv[2:])
            raise OSError("not in this test")

    monkeypatch.setattr(cli.subprocess, "Popen", Child)
    monkeypatch.setattr(cli, "_start_settings", seen.append)
    monkeypatch.setattr(cli.signal, "signal", lambda *a: None)
    monkeypatch.setattr(cli, "_sleep_interval", lambda stop, interval: stop.set() or interval)
    assert cli.main(["poller"]) == 0
    assert seen == [st.POLLER, ["patchbay", "poll", "--service", "poller"]]


def _three_lists(it):
    """Every row says the same, so whichever one a call changes shows."""
    with db.connect(it.path) as conn:
        for service in (st.WEB, st.POLLER, st.COMMAND):
            st.note_env_sources(conn, ENV["unifi"], service)


def _lists(it):
    with db.connect(it.path) as conn:
        return st.env_lists(conn)


ONLY_WEB = {st.WEB: {"phpipam": True}, st.POLLER: {"unifi": True}, st.COMMAND: {"unifi": True}}


@pytest.mark.parametrize("busy", [False, True], ids=["at its start", "with its record"])
def test_a_poll_from_the_web_service_notes_for_web(install, monkeypatch, busy):
    """Both of its call sites: the note at its start, and, where that one
    failed, the one that goes with the poll's record."""
    from patchbay import web

    class Silent:
        def configured(self, settings): return True
        def collect(self, settings, conn): return "nothing"

    it = install(web={"phpipam"})
    _three_lists(it)
    seen = []
    if busy:
        monkeypatch.setattr(st, "ensure", lambda *a: None)
    else:
        real = poll.run_cycle
        monkeypatch.setattr(poll, "run_cycle", lambda *a, **k: seen.append(_lists(it)) or real(*a, **k))
    monkeypatch.setattr("patchbay.collectors.available", lambda s: {"phpipam": Silent()})
    monkeypatch.setattr(poll, "deliver", lambda *a: None)
    with it.as_(st.WEB):
        web._run_poll()
    assert _lists(it) == ONLY_WEB
    assert busy or seen == [ONLY_WEB]


def test_the_web_services_start_notes_for_web(install, monkeypatch):
    import uvicorn

    served = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: served.append(a))
    monkeypatch.setattr(cli, "_hold_database", lambda what: None)
    monkeypatch.setattr(cli.dns_fallback, "install", lambda: None)
    it = install(web={"phpipam"})
    _three_lists(it)
    with it.as_(st.WEB):
        assert cli.main(["web"]) == 0
    assert served and _lists(it) == ONLY_WEB


@pytest.mark.parametrize("args, returns", [(["poll"], 1), (["poll", "--source", "unifi"], 1)])
def test_a_command_without_its_only_source_stops_holding(install, args, returns):
    """What the docs say to do: run it again. It has nothing to poll now."""
    it = install(web={"phpipam"})
    it.start(st.WEB), it.start(st.POLLER)
    for name in ("LINK_DIR", "CONFIG_BACKUP_DIR"):      # no engine of the stack's either
        it.env.setattr(managed, name, "/nonexistent")
    it.has[st.COMMAND] = {"unifi"}
    it.poll(st.COMMAND)
    assert it.held().without == ("unifi",)
    it.has[st.COMMAND] = set()
    with it.as_(st.COMMAND):
        assert cli.main(args) == returns
    assert _lists(it)[st.COMMAND] == {} and it.held() is None


def test_without_a_poller_going_on_is_the_way_out(install):
    """Web and cron, after an upgrade: nothing says that no poller is coming."""
    it = install(web={"phpipam"}, before={"phpipam", "unifi"}, signed_in=[st.WEB])
    it.has[st.COMMAND] = {"phpipam"}
    for _ in range(2):
        it.start(st.WEB), it.poll(st.COMMAND)
    assert it.held().without == ("unifi",)
    it.go_on()
    assert it.moved() == {"phpipam"}


def test_the_hold_says_which_variable_is_missing(install):
    it = install()
    half = {k: v for k, v in ENV["unifi"].items() if k != "UNIFI_PASS"}
    with db.connect(it.path) as conn:
        st.note_env_sources(conn, half, st.WEB)
        st.note_env_sources(conn, ENV["unifi"], st.POLLER)
        said = str(st.why_not_moved(conn, half))
        assert said.startswith("The poller has UniFi in its environment, but this service "
                               "doesn't have UNIFI_PASS. Give both services")
        assert "web service" not in said
        # nobody has all of it, and this one has nothing
        st.note_env_sources(conn, half, st.POLLER)
        assert str(st.why_not_moved(conn, {})).startswith(
            "The web service has part of UniFi in its environment, and the poller has part of "
            "UniFi in its environment, but this service has no address or credential for it.")


# --- the limit --------------------------------------------------------------------

def test_a_source_that_no_started_service_has_is_lost_but_named(install, capsys):
    """What docs/configuration.md says: the poller's log names the variables."""
    it = install(web={"phpipam"}, poller={"unifi"}, signed_in=[st.WEB, st.POLLER])
    it.start(st.WEB)
    assert it.moved() == {"phpipam"}
    capsys.readouterr()
    it.start(st.POLLER)
    err = capsys.readouterr().err
    assert "keeps its data sources in the database now" in err and "UNIFI_URL" in err


# --- two connections --------------------------------------------------------------------

def _both_note(it, monkeypatch, first, second):
    """`second` starts to note after `first` looked and before it writes."""
    real, met = st._note_is_due, []

    def due(conn, env, service):
        out = real(conn, env, service)
        if service == first and not met:
            met.append(1)
            with it.as_(second) as other:
                st.note_env_sources(other, dict(environment()), second)
        return out
    monkeypatch.setattr(st, "_note_is_due", due)
    with it.as_(first) as conn:
        st.note_env_sources(conn, dict(environment()), first)


@pytest.mark.parametrize("first", [st.WEB, st.POLLER])
def test_two_services_that_note_at_once_both_count(install, monkeypatch, first):
    it = install(web={"phpipam"}, poller={"unifi"}, before={"librenms"})
    _both_note(it, monkeypatch, first, OTHER[first])
    with db.connect(it.path) as conn:
        assert st.env_lists(conn) == {st.WEB: {"phpipam": True}, st.POLLER: {"unifi": True}}


def test_a_note_never_comes_back_after_the_move(install, monkeypatch):
    """The web service moves the sources while the poller is about to note."""
    it = install(web={"phpipam"}, poller={"phpipam"})
    real, met = st._note_is_due, []

    def due(conn, env, service):
        out = real(conn, env, service)
        if service == st.POLLER and not met:
            met.append(1)
            it.signed_in[st.WEB] = True
            it.start(st.WEB)
        return out
    monkeypatch.setattr(st, "_note_is_due", due)
    with it.as_(st.POLLER) as conn:
        st.note_env_sources(conn, dict(environment()), st.POLLER)
        assert met and st.env_lists(conn) == {}
    assert it.moved() == {"phpipam"}


def test_the_move_and_a_note_at_once_lose_nothing(install):
    """Real threads and no forced order: either the move waited for the
    poller's note, or it came first."""
    for _ in range(15):
        it = install()
        envs = {st.WEB: {**ENV["phpipam"], "PATCHBAY_AUTH": "password"}, st.POLLER: ENV["unifi"]}
        barrier, noted = threading.Barrier(2), {}

        def run(service):
            with db.connect(it.path) as conn:
                env = {**envs[service], "PATCHBAY_DB": it.path,
                       "PATCHBAY_KEY_FILE": it.path + ".key"}
                barrier.wait()
                st.ensure(conn, env, service)
                noted[service] = st.env_lists(conn)
        threads = [threading.Thread(target=run, args=(s,)) for s in envs]
        [t.start() for t in threads], [t.join() for t in threads]
        assert set(noted) == set(envs)
        with db.connect(it.path) as conn:
            lists = st.env_lists(conn)
        if it.moved() is None:
            assert lists == {st.WEB: {"phpipam": True}, st.POLLER: {"unifi": True}}
        else:           # the poller's note came after the move, so it wrote none
            assert lists == {} and noted[st.POLLER] == {}


# --- a busy database ------------------------------------------------------------------

@contextlib.contextmanager
def _busy(path):
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        yield
    finally:
        holder.close()


def test_a_busy_database_moves_nothing(install):
    it = install(web={"unifi"}, signed_in=[st.WEB])
    with it.as_(st.WEB) as conn:
        conn.execute("PRAGMA busy_timeout = 0")
        with _busy(it.path), pytest.raises(sqlite3.OperationalError):
            st.ensure(conn, environment(), st.WEB)
    assert it.moved() is None


@pytest.mark.parametrize("poller, before, holds", [
    ((), (), ()),                                   # a new install: nothing to hold, ever
    (("unifi",), (), ("unifi",)),
    ((), ("phpipam",), ("phpipam",))])              # an upgrade: the last poll's stay
def test_a_poll_that_was_too_busy_to_note_does_it_with_its_record(
        install, poller, before, holds):
    it = install(poller=poller, before=before)
    with it.as_(st.POLLER) as conn:
        conn.execute("PRAGMA busy_timeout = 0")
        report = poll.Report()
        with _busy(it.path):
            settings = poll.current_settings(conn, report, st.POLLER)
        assert any("locked" in line for line in report.lines)
        poll.run_cycle(conn, settings, {}, report, service=st.POLLER,
                       configured=list(available(settings)), full=True)
        assert st.env_lists(conn)[st.POLLER] == {n: True for n in poller}
    for _ in range(2):
        it.poll(st.WEB)
    # both services noted theirs by now, so what an old poll used is settled
    held = it.held()
    assert (held.without if held else ()) == (holds if poller else ())


def test_the_last_polls_sources_outlive_a_busy_start(install):
    """An upgrade whose first note fails: the poll's own record must not
    replace what the last release's poll used before anyone kept it."""
    it = install(poller=(), before={"phpipam"})
    with it.as_(st.POLLER) as conn:
        settings = load_settings()
        poll.run_cycle(conn, settings, {}, poll.Report(), service=st.POLLER,
                       configured=list(available(settings)), full=True)
        assert st.env_lists(conn)[st.EARLIER] == {"phpipam": True}
    assert it.held().without == ("phpipam",)
