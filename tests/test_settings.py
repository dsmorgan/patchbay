"""The settings the database owns (ADR-0005, build step 1): the first start,
the upgrade and the way back, the settings file, import and export, history,
and the rule that an unreadable database is never an empty one."""

import io
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from patchbay import cli, config, settings_store as store
from patchbay import db as pdb
from patchbay.config import environment, load_settings

ROOT = Path(__file__).resolve().parent.parent

# values that break a careless writer, parser, or splitter
AWKWARD = {
    "poll_interval": 90.5,
    "snapshot_at": "03:30",
    "snapshot_keep": "30,12m,3y,first",
    "alert_snapshot": True,
    "alert_snapshot_cooldown": 0,
    "alert_snapshot_keep": 3,
    "config_keep": 0,
    "librenms_discards": False,
    "aliases": [
        {"name": 'a "quoted" name', "device": "core1", "note": "line one\nline two\ttab"},
        {"name": "x=y", "device": "z", "note": 'back\\slash, "quote", \'single\', = and #'},
        {"name": "one, two", "device": "sw1"},
        {"name": "café-ü-交换机-🔌", "device": "naïve", "note": "ünï code \x7f \x01"}],
    "cables": [
        {"from": "core1:1/0/3", "to": "hyp1:vmnic6", "note": "Moved from 1/0/5"},
        {"from": "sw1:e1/1/24", "to": "basement, left=tv"},
        {"from": "sw1:e1/1/25", "to": "[[cables]]"}],
    "unmanaged_switches": [{"port": "core1:1/0/8"}, {"port": "sw1:p5", "name": "k8s = sw, 2"}],
    "components": [{"component": "bmc1", "part_of": "hyp1"}],
    "vlan_filters": [{"port": "core1:1/0/11", "vlans": [1, "10-20", 73], "note": "guest"}],
    "capacities": [{"port": "core1:1/0/16", "capacity": "2.5G", "note": "ISP says 3"}],
    "patch_panels": [
        {"name": "Basement", "size": 12, "pattern": r"\[(\d{1,2})\]"},
        {"name": "Attic, north", "size": 0, "pattern": r"""a='"(\d+)"',B:1=\\ """},
        {"name": "Attic, north", "size": 0, "pattern": r"same=name,(\d+)"}],
    "internet": [{"provider": "Fiber, Inc.", "port": "core1:1/0/16"},
                 {"provider": "Fiber, Inc.", "port": "core1:1/0/17", "note": "backup"},
                 {"provider": "Cable", "port": "core1:1/0/18"}, {"provider": "LTE"}],
    "routed_order": [{"network": "mgmt"}, {"network": "20"}, {"network": "a,b"}],
}


@pytest.fixture()
def client(clean_env):
    import patchbay.web as web
    return TestClient(web.app)


@pytest.fixture()
def path(clean_env):
    return os.environ["PATCHBAY_DB"]


def put(path, doc, who="test"):
    with pdb.connect(path) as c:
        pdb.init(c)
        store.change(c, environment(), who, lambda _: doc)


def stored(path):
    return config.stored_settings(path)


def old_ops(path, **cfg):
    """A database the previous release used: settings saved on its Ops."""
    with pdb.connect(path) as c:
        pdb.init(c)
        pdb.set_state(c, "last_poll", json.dumps({"ts": time.time(), "lines": []}))
        for var, value in cfg.items():
            pdb.set_state(c, f"cfg:PATCHBAY_{var}", value)


def start(path):
    with pdb.connect(path) as c:
        pdb.init(c)
        store.ensure(c, environment())


def rows(path, sql):
    with sqlite3.connect(path) as c:
        return c.execute(sql).fetchall()


def settings_toml(path, text):
    f = Path(path).parent / "settings.toml"
    f.write_text(text, encoding="utf-8")
    return f


# --- the file format ---------------------------------------------------------

def test_export_then_import_loses_nothing(path):
    doc = store.from_toml(store.to_toml(AWKWARD))
    assert doc == AWKWARD
    assert store.diff(AWKWARD, doc) == []
    put(path, doc)
    assert stored(path).doc == AWKWARD           # and neither does the database
    assert store.to_toml(stored(path).doc) == store.to_toml(AWKWARD)


def test_the_adr_example_reads(path):
    assert store.from_toml('''
[[cables]]
from = "core1:1/0/3"
to = "hyp1:vmnic6"
note = "Moved from 1/0/5 when the old card failed"
''') == {"cables": [{"from": "core1:1/0/3", "to": "hyp1:vmnic6",
                     "note": "Moved from 1/0/5 when the old card failed"}]}


def test_the_documented_file_reads_and_every_setting_is_documented():
    text = (ROOT / "docs/configuration.md").read_text(encoding="utf-8")
    doc = store.from_toml(text.split("```toml\n")[1].split("```")[0])
    assert doc["patch_panels"] == [{"name": "Basement", "size": 12, "pattern": r"\[(\d+)\]"}]
    for var, name in store.VARS.items():
        assert f"`{var}`" in text and (f"`[[{name}]]`" in text or f"`{name}`" in text), var


@pytest.mark.parametrize("text, says", [
    ("", "empty"),
    ("cables = [", "TOML"),
    ('cabels = "x"', "'cabels' is not a setting"),
    ('cables = "a:1=b:2"', "[[cables]]"),
    ('[[cables]]\nfrom = "a:1"\nto = "b:2"\n[[cables]]\nfrom = "a1"\nto = "b"', "entry 2: from"),
    ('[[cables]]\nfrom = "a:1"', "has no 'to'"),
    ('[[cables]]\nfrom = "a:1"\nto = "b"\nnotes = "x"', "unknown field, 'notes'"),
    ('[[aliases]]\nname = "a"\ndevice = "a"', "same device twice"),
    ('[[aliases]]\nname = "a"\ndevice = "b"\n[[aliases]]\nname = "a"\ndevice = "c"', "second entry"),
    ('[[capacities]]\nport = "a:1"\ncapacity = "3"', "capacity"),
    ('[[vlan_filters]]\nport = "a:1"\nvlans = [1, 5000]', "vlans"),
    ('[[patch_panels]]\nname = "p"\nsize = 1\npattern = "("', "regular expression"),
    ("snapshot_at = 03:30:00", "in quotes"),
    ('snapshot_keep = "30,12q"', "tiers"),
    ("poll_interval = 0", "seconds"),
    ("poll_interval = true", "seconds"),
    ("config_keep = -1", "whole number"),
    ('alert_snapshot = "on"', "true or false"),
])
def test_a_malformed_file_is_refused_with_the_reason(text, says):
    with pytest.raises(store.BadSettings) as e:
        store.from_toml(text)
    assert says in str(e.value)


# --- the first start ---------------------------------------------------------

def test_the_file_wins_per_setting_and_env_fills_the_rest(path, clean_env):
    old_ops(path, CAPACITY="a:1=1G", RELATED="bmc1=hyp1", LINKS="old:1=x")
    clean_env.setenv("PATCHBAY_LINKS", "env:1=x")
    clean_env.setenv("PATCHBAY_ALIASES", "n1=core1")
    clean_env.setenv("PATCHBAY_PANELS", r"P:1=(\d)")
    settings_toml(path, 'patch_panels = []\n[[aliases]]\nname = "n2"\ndevice = "core2"\n')
    start(path)
    assert stored(path).doc == {
        "aliases": [{"name": "n2", "device": "core2"}],        # the file, whole
        "cables": [{"from": "env:1", "to": "x"}],              # env over Ops
        "capacities": [{"port": "a:1", "capacity": "1G"}],     # Ops
        "components": [{"component": "bmc1", "part_of": "hyp1"}]}   # an empty list counts


def test_an_empty_env_value_still_overrides_ops(path, clean_env):
    old_ops(path, LINKS="sw1:1=x")
    clean_env.setenv("PATCHBAY_LINKS", "")     # what 0.29 had in effect: none
    start(path)
    assert stored(path).doc == {}


def test_deleting_everything_is_not_a_first_start(path, client, clean_env):
    clean_env.setenv("PATCHBAY_LINKS", "sw1:1=x")
    settings_toml(path, "config_keep = 7\n")
    start(path)
    put(path, {})
    start(path)
    assert stored(path) == store.Stored(seeded=True)
    assert load_settings().links == [] and load_settings().config_keep == 50


@pytest.mark.parametrize("bad", ["config_keep = 5\ncabels = 1\n", "cables = [", ""])
def test_a_malformed_file_seeds_nothing_until_it_is_fixed(path, client, clean_env, source, bad,
                                                          monkeypatch, capsys):
    put_link(path)
    clean_env.setenv("PATCHBAY_LINKS", "sw1:1=x")
    f = settings_toml(path, bad)
    cli._start_settings()
    assert str(f) in capsys.readouterr().err
    assert not stored(path).seeded
    assert rows(path, "SELECT * FROM settings") == rows(path, "SELECT * FROM settings_history") == []
    s = load_settings()     # pages show the env file's settings, and nothing is pruned
    assert s.links == [("sw1", "1", "x", "?")]
    assert (str(s.snapshot_keep), s.config_keep, s.alert_snapshot_keep) == ("0", 0, 0)
    # no poll: it would delete the cables that only the file declares
    assert cli.main(["poll"]) == 1 and client.post("/ops/poll").status_code == 200
    assert not source.seen and declared(path)
    assert "Export unavailable" in client.get("/ops").text      # it would be incomplete
    with monkeypatch.context() as m:        # nor when a lock kept ensure from the file
        m.setattr(store, "ensure", raises(sqlite3.OperationalError("database is locked")))
        assert cli.main(["poll"]) == 1 and not source.seen
    assert any(str(f) in w for w in s.parse_warnings)
    r = client.post("/ops/config", json={"var": "PATCHBAY_CONFIG_KEEP", "value": "9"})
    assert r.status_code == 409 and str(f) in r.json()["detail"]
    assert str(f) in client.get("/ops").text
    f.write_text("config_keep = 5\n")
    start(path)
    assert set(stored(path).doc) == {"cables", "config_keep"}


def test_a_named_file_must_exist(path, clean_env, tmp_path):
    clean_env.setenv("PATCHBAY_SETTINGS_FILE", str(tmp_path / "mounted" / "s.toml"))
    with pytest.raises(store.BadSettings):
        start(path)
    assert not stored(path).seeded
    (tmp_path / "mounted").mkdir()
    (tmp_path / "mounted" / "s.toml").write_text("config_keep = 5\n")
    start(path)
    assert stored(path).doc == {"config_keep": 5}


def test_services_that_start_together_seed_once(path, tmp_path):
    """The web and poller containers start at the same moment, on a database
    that doesn't exist yet. Real processes, released together."""
    go = tmp_path / "go"
    code = ("import os, sys, time\n"
            "from patchbay import cli\n"
            "print('ready', flush=True)\n"
            f"while not os.path.exists({str(go)!r}): time.sleep(0.001)\n"
            "cli._start_settings()\n")
    procs = [subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env={**os.environ, "PATCHBAY_LINKS": f"sw1:{i}=x,sw2:{i}=y",
             "PATCHBAY_CONFIG_KEEP": str(i)}) for i in range(6)]
    for p in procs:
        p.stdout.readline()
    go.touch()
    for p in procs:
        assert p.wait(60) == 0, p.stderr.read()
        p.stdout.close(), p.stderr.close()
    doc = stored(path).doc
    winner = doc["config_keep"]       # one process's settings, whole
    assert [c["from"] for c in doc["cables"]] == [f"sw1:{winner}", f"sw2:{winner}"]
    assert rows(path, "SELECT setting FROM settings_history") == [("*",)]


def test_the_second_service_finds_the_seeding_done(path, clean_env):
    """Deterministic: the second one starts while the first holds the lock."""
    with pdb.connect(path) as c:
        pdb.init(c)
    first = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    reading = threading.Event()

    def edit(doc):      # the first service, inside its transaction
        t.start()
        assert reading.wait(10)
        time.sleep(0.3)     # the second is now past its first look, or at the lock
        return doc

    def second():
        with pdb.connect(path) as c:
            c.set_trace_callback(lambda sql: sql.startswith("BEGIN") and reading.set())
            store.ensure(c, {"PATCHBAY_DB": path, "PATCHBAY_LINKS": "second:1=x"})

    t = threading.Thread(target=second)
    store.change(first, {"PATCHBAY_DB": path, "PATCHBAY_LINKS": "first:1=x"}, "x", edit)
    t.join(20)
    first.close()
    assert stored(path).doc == {"cables": [{"from": "first:1", "to": "x"}]}
    assert rows(path, "SELECT setting FROM settings_history") == [("*",)]


def test_seeding_takes_the_write_lock_before_it_reads(path):
    with pdb.connect(path) as c:
        pdb.init(c)
        ran = []
        c.set_trace_callback(ran.append)
        store.change(c, {"PATCHBAY_DB": path}, "x", lambda doc: doc)
    assert ran[0] == "BEGIN IMMEDIATE"


@pytest.mark.parametrize("command", ["web", "poller"])
def test_both_services_seed_before_they_serve_or_poll(path, clean_env, monkeypatch, command):
    import signal

    import uvicorn

    class Started(Exception):
        pass

    def started(*a, **k):
        raise Started

    clean_env.setenv("PATCHBAY_LINKS", "sw1:1=x")
    monkeypatch.setattr(signal, "signal", lambda *a: None)
    monkeypatch.setattr(uvicorn, "run", started)
    monkeypatch.setattr(cli, "_wait_for", started)
    with pytest.raises(Started):
        cli.main([command])
    assert stored(path).doc == {"cables": [{"from": "sw1:1", "to": "x"}]}


def test_a_change_before_the_first_start_seeds_in_the_same_transaction(path, client, clean_env):
    clean_env.setenv("PATCHBAY_LINKS", "sw1:1=x")
    assert client.post("/ops/config", json={"var": "PATCHBAY_CONFIG_KEEP",
                                            "value": "9"}).status_code == 200
    assert stored(path).doc == {"cables": [{"from": "sw1:1", "to": "x"}], "config_keep": 9}
    # a refused change leaves no half of it
    os.remove(path)
    assert client.post("/ops/config", json={"var": "PATCHBAY_CONFIG_KEEP",
                                            "value": "nine"}).status_code == 400
    assert not stored(path).seeded


def test_readers_never_seed(path, client, clean_env, capsys):
    from patchbay import mcp_server

    old_ops(path, LINKS="sw1:1=x")
    clean_env.setenv("PATCHBAY_CAPACITY", "sw1:1=1G")
    before = Path(path).read_bytes()
    assert client.get("/healthz").status_code == 200
    mcp_server.freshness()
    mcp_server.links()
    assert load_settings().links == [("sw1", "1", "x", "?")]     # ...but see the settings
    assert cli.main(["settings", "export"]) == 0
    assert "sw1:1" in capsys.readouterr().out
    f = settings_toml(path, "config_keep = 5\n")
    assert cli.main(["settings", "import", "--dry-run", str(f)]) == 0
    assert Path(path).read_bytes() == before


# --- the upgrade, and the way back -------------------------------------------

UPGRADE_ENV = {
    "PATCHBAY_ALIASES": "ABC123=core1, core1.example.net = core1,x=x,junk,ABC123=core2",
    "PATCHBAY_LINKS": "core1:1/0/3=hyp1:vmnic6,\n sw1:e1/1/24=basement-tv,nope,",
    "PATCHBAY_UNMANAGED": "core1:1/0/8,k8s=sw1:e1/1/5,bad",
    "PATCHBAY_VLAN_FILTER": "core1:1/0/11=1+24+70-73,sw1:p1=0,sw1:p2=9",
    "PATCHBAY_CAPACITY": "core1:1/0/16=2.5g,sw1:p1=500M,sw1:p2=3",
    "PATCHBAY_PANELS": r"Basement:12=\[(\d{1,2})\],Attic room:0=r(\d+),Bad:1=(",
    "PATCHBAY_WAN_NAME": "Fiber,Cable",
    "PATCHBAY_SNAPSHOT_AT": "3:30",
    "PATCHBAY_POLL_INTERVAL": "90",
    "PATCHBAY_ROUTED_ORDER": "mgmt, 20,servers",
    "PATCHBAY_ALERT_SNAPSHOT": "yes",
    "PATCHBAY_ALERT_SNAPSHOT_KEEP": "lots",
}
UPGRADE_OPS = {
    "LINKS": "hidden:1=by-the-env-file", "RELATED": "bmc1=hyp1,bmc2=hyp2",
    "WAN_PORT": "core1:1/0/16,core1:1/0/17,core1:1/0/18", "CONFIG_KEEP": "200",
    "SNAPSHOT_KEEP": "7,6m,first", "ALERT_SNAPSHOT_COOLDOWN": "0", "LIBRENMS_DISCARDS": "on",
}
FIELDS = ("aliases unmanaged links routed_order wan_names wan_ports wan_pairing related "
          "vlan_filters capacities panels snapshot_keep snapshot_at config_keep alert_snapshot "
          "alert_snapshot_cooldown alert_snapshot_keep librenms_discards poll_interval").split()


@pytest.fixture(scope="module")
def v029(tmp_path_factory):
    """The source of v0.29.0, the last release with the old rules. CI fetches
    the tag for this (test.yml)."""
    r = subprocess.run(["git", "archive", "v0.29.0", "src"], cwd=ROOT, capture_output=True)
    if r.returncode:
        pytest.skip("no v0.29.0 tag in this checkout: git fetch origin tag v0.29.0")
    out = tmp_path_factory.mktemp("v029")
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as t:
        t.extractall(out, filter="data")
    return out / "src"


def in_effect(src, setup=""):
    """The settings one release's own code has in effect, as text."""
    code = ("from patchbay import __version__, config, db\n" + setup +
            f"\ns = config.load_settings()\nprint([getattr(s, f) for f in {FIELDS!r}])")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                       env={**os.environ, "PYTHONPATH": str(src)})
    assert r.returncode == 0, r.stderr
    return r.stdout


def test_upgrade_changes_nothing_and_v029_still_works_after_it(path, v029, clean_env, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("".join(f"{k}='{v}'\n" for k, v in UPGRADE_ENV.items()))
    text = env_file.read_text()
    clean_env.setenv("PATCHBAY_ENV", str(env_file))
    save = "".join(f"db.set_state(c, 'cfg:PATCHBAY_{k}', {v!r})\n" for k, v in UPGRADE_OPS.items())
    before = in_effect(v029, "assert __version__ == '0.29.0'\nimport sqlite3\n"
                             "c = sqlite3.connect(config.load_settings().db_path)\n"
                             f"db.init(c)\n{save}c.commit()")
    assert "core1.example.net" in before and "bmc2" in before and "hidden" not in before

    assert in_effect(ROOT / "src") == before          # before the first start
    start(path)
    assert in_effect(ROOT / "src") == before          # and after it
    assert rows(path, "SELECT who, setting FROM settings_history") == [("upgrade", "*")]

    # change a setting, then go back: 0.29.0 starts, polls, and saves on its
    # Ops, with the settings from before the upgrade
    put(path, {"config_keep": 1})
    assert env_file.read_text() == text
    assert in_effect(v029) == before
    back = ("from patchbay import cli\n"
            "class Empty:\n"
            "    def configured(self, s): return True\n"
            "    def collect(self, s, conn): return 'nothing'\n"
            "cli.available = lambda s: {'empty': Empty()}\n"
            "assert cli.main(['poll']) == 0\n"
            "from fastapi.testclient import TestClient\n"
            "from patchbay.web import app\n"
            "client = TestClient(app)\n"
            "assert client.get('/ops').status_code == 200\n"
            "r = client.post('/ops/config', json={'var': 'PATCHBAY_RELATED', 'value': 'a=b'})\n"
            "assert r.status_code == 200, r.text\n"
            "assert config.load_settings().related == [('a', 'b')]\n"
            "assert ('core1', '1/0/3') in {(l[0], l[1]) for l in config.load_settings().links}\n"
            "import sqlite3\n"
            "c = sqlite3.connect(config.load_settings().db_path)\n"
            "assert c.execute(\"SELECT COUNT(*) FROM links WHERE source = 'declared'\")"
            ".fetchone()[0] == 2\n")
    in_effect(v029, back)
    # upgrading again keeps this release's settings
    start(path)
    assert stored(path).doc == {"config_keep": 1}


def test_what_the_upgrade_left_out_is_listed_until_settled(path, client, clean_env):
    clean_env.setenv("PATCHBAY_LINKS", "sw1:1=x,nope")
    clean_env.setenv("PATCHBAY_SNAPSHOT_KEEP", "30,12q")
    start(path)
    assert stored(path).doc["snapshot_keep"] == "0"     # it pruned nothing; nor may this
    body = client.get("/ops").text
    assert "skipped malformed entry &#39;nope&#39;" in body and "30,12q" in body
    client.post("/ops/config", json={"var": "PATCHBAY_LINKS", "value": "sw1:1=x,sw1:2=y"})
    body = client.get("/ops").text
    assert "nope" not in body and "30,12q" in body
    # confirming the imported value settles it too, without a change to record
    n = len(rows(path, "SELECT id FROM settings_history"))
    assert "To dismiss this, save the field" in body
    client.post("/ops/config", json={"var": "PATCHBAY_SNAPSHOT_KEEP", "value": "0"})
    assert "30,12q" not in client.get("/ops").text and not stored(path).skipped
    assert len(rows(path, "SELECT id FROM settings_history")) == n


def test_unused_lines_are_named_once_and_never_their_values(path, client, clean_env, tmp_path,
                                                           capsys):
    env_file = tmp_path / ".env"
    env_file.write_text("PATCHBAY_LINKS=secret-sw:1=x,bad-secret\nLIBRENMS_TOKEN=secret-t\n"
                        "PATCHBAY_CAPACITY=\n")
    clean_env.setenv("PATCHBAY_ENV", str(env_file))
    clean_env.setenv("PATCHBAY_CONFIG_KEEP", "71717")
    clean_env.setenv("PATCHBAY_POLL_INTERVAL", "")      # compose, when it's unset
    cli._start_settings()
    out = "".join(capsys.readouterr())
    for var in ("PATCHBAY_LINKS", "PATCHBAY_CAPACITY", "PATCHBAY_CONFIG_KEEP"):
        assert out.count(var) == 1
    assert "POLL_INTERVAL" not in out and "LIBRENMS" not in out
    assert "secret" not in out and "71717" not in out
    box = client.get("/ops").text.split('id="unusedlines"')[1].split("{% endif %}")[0][:1500]
    assert "PATCHBAY_LINKS, PATCHBAY_CAPACITY" in box and "PATCHBAY_CONFIG_KEEP" in box
    # deleting the lines clears the list, without a restart
    env_file.write_text("")
    clean_env.delenv("PATCHBAY_CONFIG_KEEP")
    assert 'id="unusedlines"' not in client.get("/ops").text
    assert load_settings().links == [("secret-sw", "1", "x", "?")]


# --- both services use a change by the next poll -----------------------------

class Source:
    """A collector that notes the settings it was given."""

    def __init__(self):
        self.seen = []

    def configured(self, settings):
        return True

    def collect(self, settings, conn):
        self.seen.append(settings)
        for name in ("sw1", "nas"):
            pdb.upsert_device(conn, name=name, source="test", status="up")
        return "2 devices"


@pytest.fixture()
def source(monkeypatch):
    src = Source()
    monkeypatch.setattr(cli, "available", lambda s: {"test": src})
    monkeypatch.setattr("patchbay.collectors.available", lambda s: {"test": src})
    return src


def raises(error):
    def fail(*a, **k):
        raise error
    return fail


def put_link(path):
    """A cable on the map from before the upgrade."""
    with pdb.connect(path) as c:
        pdb.init(c)
        pdb.upsert_link(c, a_device="sw1", a_interface="p1", b_device="nas",
                        b_interface="lan1", source="declared")
        c.commit()


def declared(path):
    return {(a, b) for a, b in rows(
        path, "SELECT a_device || ':' || a_interface, b_device || ':' || b_interface "
              "FROM links WHERE source = 'declared'")}


def test_a_change_applies_to_the_next_poll_of_either_service(path, client, source, clean_env):
    clean_env.setenv("PATCHBAY_LINKS", "sw1:p1=nas:lan1")
    assert cli.main(["poll"]) == 0
    assert declared(path) == {("nas:lan1", "sw1:p1")}
    client.post("/ops/config", json={"var": "PATCHBAY_LINKS", "value": "sw1:p2=nas:lan1"})
    assert client.post("/ops/poll").status_code == 200          # the Poll button
    assert declared(path) == {("nas:lan1", "sw1:p2")}
    put(path, {"cables": [{"from": "sw1:p3", "to": "nas:lan1"}], "librenms_discards": True})
    assert cli.main(["poll"]) == 0                               # the poller
    assert declared(path) == {("nas:lan1", "sw1:p3")}
    assert source.seen[-1].librenms_discards is True


def test_a_poll_that_waited_uses_the_settings_saved_meanwhile(path, source, monkeypatch):
    put(path, {"config_keep": 1})
    claim = pdb.claim_poll_lease

    def slow(conn, owner, **kw):
        put(path, {"config_keep": 2})
        return claim(conn, owner, **kw)

    monkeypatch.setattr(pdb, "claim_poll_lease", slow)
    cli.main(["poll"])
    assert source.seen[0].config_keep == 2


def test_the_sleeping_poller_notices_a_shorter_interval(path, monkeypatch):
    put(path, {"poll_interval": 3600})
    monkeypatch.setattr(cli, "INTERVAL_CHECK", 0.05)
    stop = threading.Event()
    result = []
    t = threading.Thread(target=lambda: result.append(cli._sleep_interval(stop, 300)))
    t.start()
    time.sleep(0.2)
    assert t.is_alive()
    put(path, {"poll_interval": 1})
    t.join(10)
    assert result == [1]


def test_the_sleeping_poller_keeps_its_interval_while_the_database_is_unreadable(
        path, monkeypatch):
    def boom(*a, **k):
        raise store.DeclarationReadError("locked")

    monkeypatch.setattr(cli, "read_poll_interval", boom)
    started = time.monotonic()
    assert cli._sleep_interval(threading.Event(), 0.1) == 0.1
    assert time.monotonic() - started < 5


def test_healthz_follows_the_stored_interval(path, client, clean_env):
    put(path, {"poll_interval": 600})
    clean_env.setenv("PATCHBAY_POLL_INTERVAL", "1")      # no longer does anything

    def polled(ago):
        with pdb.connect(path) as c:
            pdb.set_state(c, "last_poll", json.dumps({"ts": time.time() - ago, "lines": []}))
            c.execute("UPDATE settings_history SET ts = 0")

    polled(1700)
    assert client.get("/healthz").status_code == 200
    polled(1900)
    assert client.get("/healthz").status_code == 503
    # shortening it doesn't make the last poll late: the poller, which slept
    # the old interval, gets three new ones to catch up
    polled(500)
    put(path, {"poll_interval": 60})
    assert client.get("/healthz").status_code == 200
    polled(500)
    assert client.get("/healthz").status_code == 503


def test_healthz_and_the_gate_dont_wait_for_the_settings(path, client, clean_env, monkeypatch):
    import patchbay.web as web

    monkeypatch.setattr(web, "_HEALTHZ_SEEN", {})
    monkeypatch.setattr(web, "_HEALTHZ_INTERVAL", {})
    put(path, {"poll_interval": 600})
    with pdb.connect(path) as c:
        pdb.set_state(c, "last_poll", json.dumps({"ts": time.time() - 1700, "lines": []}))
        c.execute("UPDATE settings_history SET ts = 0")
    assert client.get("/healthz").status_code == 200
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        t = time.monotonic()
        assert client.get("/healthz").status_code == 200    # still 600, not the default
        assert time.monotonic() - t < 2.5
        t = time.monotonic()
        assert load_settings(read_db=False).declarations_readable is False   # what the gate reads
        assert time.monotonic() - t < 0.5
    finally:
        holder.close()


# --- an unreadable database is never an empty one ----------------------------

def damage(path, entry="{"):
    with sqlite3.connect(path) as c:
        c.execute("UPDATE settings SET entry = ? WHERE rowid = 1", (entry,))


@pytest.mark.parametrize("entry", ['{"from": 5, "to": "x"}', '{"from": "a:1"}', "[]", "7", "null",
                                   '"text"', '{"from": "a", "to": "x"}'])
def test_a_damaged_entry_makes_the_settings_unreadable(path, client, entry):
    put(path, {"cables": [{"from": "sw1:p1", "to": "nas"}]})
    damage(path, entry)
    with pytest.raises(store.DeclarationReadError):
        stored(path)
    assert "Could not read the settings" in client.get("/ops").text


def test_a_damaged_history_row_doesnt_close_ops(path, client):
    put(path, {"cables": [{"from": "sw1:p1", "to": "nas"}]})
    with sqlite3.connect(path) as c:
        for bad in ("{", "7", '{"from": 1}'):
            c.execute("INSERT INTO settings_history (ts, who, setting, new) "
                      "VALUES (1, 'x', 'cables', ?), (1, 'x', '*', ?)", (bad, bad))
        c.execute("INSERT INTO settings_history (ts, who, setting) "
                  "VALUES ('then', 'x', 'cables'), (1e300, 'x', 'cables')")
    r = client.get("/ops")
    assert r.status_code == 200 and "can&#39;t read this change" in r.text


def test_a_database_behind_a_closed_folder_is_not_a_missing_one(path, monkeypatch):
    def denied(*a, **k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(config.os, "stat", denied)
    with pytest.raises(store.DeclarationReadError):
        config.stored_settings(path)


def test_no_seeding_over_a_database_that_cant_be_read(path, clean_env, capsys):
    put(path, {"cables": [{"from": "sw1:p1", "to": "nas"}]})
    good = Path(path).read_bytes()
    clean_env.setenv("PATCHBAY_LINKS", "env:1=x")

    holder = sqlite3.connect(path, isolation_level=None)      # locked
    holder.execute("BEGIN EXCLUSIVE")
    c = sqlite3.connect(path, timeout=0.1)
    with pytest.raises(sqlite3.OperationalError):
        store.ensure(c, environment())
    holder.close(), c.close()
    assert Path(path).read_bytes() == good

    damage(path)                                              # damaged rows
    bad = Path(path).read_bytes()
    with pytest.raises(store.DeclarationReadError):
        start(path)
    cli._start_settings()                                     # says so, and carries on
    assert "a stored setting is damaged" in capsys.readouterr().err
    assert Path(path).read_bytes() == bad

    Path(path).write_bytes(b"garbage" * 1000)                 # not a database
    cli._start_settings()
    assert Path(path).read_bytes() == b"garbage" * 1000


def test_losing_the_seeded_mark_is_not_a_first_start(path, clean_env):
    put(path, {"cables": [{"from": "sw1:p1", "to": "nas"}]})
    clean_env.setenv("PATCHBAY_LINKS", "env:1=x")
    with sqlite3.connect(path) as c:
        c.execute("DELETE FROM app_state WHERE key = ?", (store.SEEDED,))
    start(path)
    assert stored(path).doc == {"cables": [{"from": "sw1:p1", "to": "nas"}]}


def test_no_poll_runs_without_its_settings(path, client, source, capsys):
    put(path, {"cables": [{"from": "sw1:p1", "to": "nas:lan1"}],
               "aliases": [{"name": "old-nas", "device": "nas"}]})
    assert cli.main(["poll"]) == 0
    before = [rows(path, f"SELECT * FROM {t}") for t in ("links", "aliases", "known_cables")]
    last = rows(path, "SELECT value FROM app_state WHERE key = 'last_poll'")
    assert declared(path) and len(source.seen) == 1
    damage(path)
    assert cli.main(["poll"]) == 1
    assert "could not read the settings" in capsys.readouterr().err
    assert any(line.startswith("[fail] poll:") for line in client.post("/ops/poll").json()["lines"])
    assert len(source.seen) == 1
    assert before == [rows(path, f"SELECT * FROM {t}") for t in ("links", "aliases", "known_cables")]
    # not a poll: /healthz must go stale rather than call this one alive
    assert last == rows(path, "SELECT value FROM app_state WHERE key = 'last_poll'")


def test_no_import_over_a_database_that_cant_be_read(path, client, capsys):
    put(path, {"cables": [{"from": "sw1:p1", "to": "nas"}]})
    f = settings_toml(path, "config_keep = 5\n")
    pick = client.get("/ops").text.split('class="pick" value="')[1].split('"')[0]
    damage(path)
    bad = Path(path).read_bytes()
    for args in (["import", str(f)], ["import", "--dry-run", str(f)], ["export"]):
        assert cli.main(["settings", *args]) == 1
        out, err = capsys.readouterr()
        assert not out and "could not read" in err
    assert client.post("/ops/settings/import", json={"picks": [pick]}).status_code == 409
    assert client.post("/ops/config", json={"var": "PATCHBAY_LINKS", "value": ""}).status_code == 409
    assert Path(path).read_bytes() == bad


# --- the fields on Ops -------------------------------------------------------

def save(client, var, value, **more):
    return client.post("/ops/config", json={"var": f"PATCHBAY_{var}", "value": value, **more})


def test_every_field_saves_whatever_the_env_file_says(path, client, clean_env):
    for var, help_ in config.DECLARATION_HELP.items():
        clean_env.setenv(var, "1")
    start(path)
    for var, help_ in config.DECLARATION_HELP.items():
        r = client.post("/ops/config", json={"var": var, "value": help_["example"]})
        assert r.status_code == 200, (var, r.text)
        assert r.json()["values"][var] == help_["example"]
    assert set(config.DECLARATION_VARS) == set(store.VARS)
    assert set(stored(path).doc) == set(store.SETTINGS)


def test_saving_a_field_keeps_the_notes_of_what_didnt_change(path, client):
    put(path, AWKWARD)
    texts = store.texts(AWKWARD)
    # every field saved as shown changes nothing, even values its syntax can't spell
    for var in config.DECLARATION_VARS:
        r = client.post("/ops/config", json={"var": var, "value": texts[var], "was": texts[var]})
        assert r.status_code == 200, (var, r.text)
        assert stored(path).doc == AWKWARD, var
    commas = [{"network": ",", "note": "odd"}, {"network": "=,"}]
    put(path, {**AWKWARD, "routed_order": commas})
    save(client, "ROUTED_ORDER", ",,=,")
    assert stored(path).doc["routed_order"] == commas
    # add one, drop one, and reorder: the rest stay as they were, note and all
    a = AWKWARD["aliases"]
    shown = store.SETTINGS["aliases"].show
    save(client, "ALIASES", f"new=sw9, {shown(a[3])},{shown(a[1])} ,{shown(a[2])}")
    assert stored(path).doc["aliases"] == [{"name": "new", "device": "sw9"}, a[3], a[1], a[2]]
    # the same port with a new value is the same entry, so its note stays too
    save(client, "CAPACITY", "core1:1/0/16=5G")
    assert stored(path).doc["capacities"] == [
        {"port": "core1:1/0/16", "capacity": "5G", "note": "ISP says 3"}]


def test_editing_one_entry_never_mangles_one_the_field_cant_spell(path, client):
    """A settings file can hold names with the field's own separators."""
    odd = {"name": "Attic, north", "size": 16, "pattern": r"r(\d+)", "note": "up there"}
    plain = {"name": "Basement", "size": 12, "pattern": r"\[(\d{1,2})\]"}
    for name in ("Attic, north", "a=b", "a=b, c"):
        odd = {**odd, "name": name}
        put(path, {"patch_panels": [plain, odd]})
        r = save(client, "PANELS", rf"Basement:24=\[(\d{{1,2}})\],{name}:16=r(\d+)")
        assert r.status_code == 200, r.text
        assert stored(path).doc["patch_panels"] == [{**plain, "size": 24}, odd]
    # an edit of the odd one itself can't be told from new entries: refused
    for setting, var, doc, text in (
            ("patch_panels", "PANELS", [plain, {**odd, "name": "Attic, north"}],
             r"Basement:12=\[(\d{1,2})\],Attic, north:20=r(\d+)"),
            ("aliases", "ALIASES", [{"name": "x=y", "device": "z"}], "x=y=w"),
            ("internet", "WAN_NAME", [{"provider": "Fiber, Inc"}], "Fiber, Inc.")):
        put(path, {setting: doc})
        r = save(client, var, text)
        assert r.status_code == 400 and "settings file" in r.json()["detail"], setting
        assert stored(path).doc[setting] == doc
        # removing it is fine
        assert save(client, var, "").status_code == 200
        assert setting not in stored(path).doc


def test_a_new_panel_never_joins_the_one_before_it(path, client):
    save(client, "PANELS", r"Basement:12=\[(\d+)\] ,Rack:8=r(\d+)")
    doc = stored(path).doc
    assert doc["patch_panels"][0]["pattern"] == r"\[(\d+)\] "      # a space can be meant
    r = save(client, "PANELS", r"Basement:12=\[(\d+)\] ,Rack:8=r(\d+),Attic, north:16=a(\d+)")
    assert r.status_code == 400 and "'Attic'" in r.json()["detail"] and stored(path).doc == doc
    assert save(client, "PANELS", r"Basement:24=\[(\d+)\] ,Rack:8=r(\d+)").status_code == 200
    assert [p["size"] for p in stored(path).doc["patch_panels"]] == [24, 8]


def test_huge_values_keep_everything_and_break_nothing(path, client, clean_env):
    """v0.29.0 took 9999999999 for "keep them all"; the default would prune."""
    clean_env.setenv("PATCHBAY_CONFIG_KEEP", "9999999999")
    clean_env.setenv("PATCHBAY_ALERT_SNAPSHOT_KEEP", "9" * 30)
    clean_env.setenv("PATCHBAY_CAPACITY", "sw1:1=10000000000M,sw1:2=2.5000000000G")
    start(path)
    s = load_settings()
    assert s.config_keep == s.alert_snapshot_keep == 10**9 and len(s.capacities) == 2
    assert not stored(path).skipped
    assert save(client, "CAPACITY", "sw1:1=" + "9" * 400 + "G").status_code == 400
    for text in ("config_keep = " + "9" * 5000, "aliases = " + "[" * 100_000):
        with pytest.raises(store.BadSettings):
            store.from_toml(text)


def test_a_malformed_entry_refuses_the_whole_save(path, client):
    save(client, "LINKS", "sw1:1=a,sw1:2=b")
    before = stored(path)
    for var, value, says in (
            ("LINKS", "sw1:1=a,nope,sw1:2=b", "'nope'"),
            ("CAPACITY", "sw1:1=3G,sw1:2=3", "'sw1:2=3'"),
            ("CAPACITY", "sw1:1=3G,sw1:1=4G", "second entry for sw1:1"),
            ("VLAN_FILTER", "sw1:1=1+5000", "4094"),
            ("PANELS", "P:1=(", "regular expression"),
            ("SNAPSHOT_AT", "noon", "24-hour"), ("SNAPSHOT_KEEP", "30,12q", "tiers"),
            ("POLL_INTERVAL", "0", "seconds"), ("CONFIG_KEEP", "-1", "whole number"),
            ("ALERT_SNAPSHOT", "maybe", "on or off"), ("WAN_PORT", "core1", "device:interface")):
        r = save(client, var, value)
        assert r.status_code == 400 and says in r.json()["detail"], (var, r.text)
        assert stored(path) == before, var


def test_a_stale_page_cant_undo_someone_elses_change(path, client):
    put(path, {"cables": [{"from": "sw1:1", "to": "a"}]})
    put(path, {"cables": [{"from": "sw1:1", "to": "a"}, {"from": "sw1:2", "to": "b"}]})
    r = save(client, "LINKS", "sw1:1=a,sw1:3=c", was="sw1:1=a")
    assert r.status_code == 409 and "Reload" in r.json()["detail"]
    assert len(stored(path).doc["cables"]) == 2


def test_the_two_internet_fields_are_one_setting(path, client):
    assert save(client, "WAN_PORT", "c:1,c:2").json()["values"] == {
        "PATCHBAY_WAN_NAME": "internet", "PATCHBAY_WAN_PORT": "c:1,c:2"}
    save(client, "WAN_NAME", "Fiber,Cable")
    assert stored(path).doc["internet"] == [{"provider": "Fiber", "port": "c:1"},
                                            {"provider": "Cable", "port": "c:2"}]
    r = save(client, "WAN_NAME", "Fiber,Cable,LTE")
    assert "LTE has no" in r.json()["warnings"][0]
    s = load_settings()
    assert (s.wan_names, s.wan_pairing) == (("Fiber", "Cable"), (0, 1))


def test_a_file_can_give_the_first_of_two_providers_two_circuits(path):
    put(path, {"internet": [{"provider": "A", "port": "c:1"}, {"provider": "B", "port": "c:2"},
                            {"provider": "A", "port": "c:3"}]})
    s = load_settings()
    assert (s.wan_names, s.wan_pairing) == (("A", "B"), (0, 1, 0))


# --- import ------------------------------------------------------------------

def test_the_file_changes_nothing_by_itself_after_the_first_start(path, client, source):
    put(path, {"cables": [{"from": "sw1:p1", "to": "nas:lan1"}]})
    settings_toml(path, '[[cables]]\nfrom = "sw1:p9"\nto = "nas:lan9"\n')
    start(path)
    cli.main(["poll"])
    client.get("/ops")
    assert stored(path).doc == {"cables": [{"from": "sw1:p1", "to": "nas:lan1"}]}


def picks(body):
    """{setting and text in the row: (id, selected)} for each offered difference."""
    out = {}
    for row in body.split('class="pick" value="')[1:]:
        out[row.split('aria-label="Import ')[1].split('"')[0]] = (
            row.split('"')[0], "checked" in row.split(">")[0])
    return out


def test_ops_imports_only_what_you_pick_and_removals_start_unselected(path, client):
    put(path, {"cables": [{"from": "sw1:p1", "to": "nas"}, {"from": "sw1:p2", "to": "tv"}],
               "capacities": [{"port": "sw1:p1", "capacity": "1G", "note": "mine"}],
               "config_keep": 7})
    settings_toml(path, '''
[[cables]]
from = "sw1:p1"
to = "nas"
[[cables]]
from = "sw1:p3"
to = "printer"
note = "from the file"
[[capacities]]
port = "sw1:p1"
capacity = "2G"
''')
    offered = picks(client.get("/ops").text)
    assert {k: on for k, (_, on) in offered.items()} == {
        "cables sw1:p3=printer (note: from the file)": True,
        "cables sw1:p2=tv": False, "capacities sw1:p1=2G": True, "config_keep 7": False}
    r = client.post("/ops/settings/import", json={
        "picks": [offered["cables sw1:p3=printer (note: from the file)"][0]]})
    assert r.json()["imported"] == 1
    assert stored(path).doc == {
        "cables": [{"from": "sw1:p1", "to": "nas"},
                   {"from": "sw1:p3", "to": "printer", "note": "from the file"},
                   {"from": "sw1:p2", "to": "tv"}],
        "capacities": [{"port": "sw1:p1", "capacity": "1G", "note": "mine"}], "config_keep": 7}
    # a pick names one exact difference: not again, and not after an edit
    stale = offered["capacities sw1:p1=2G"][0]
    save(client, "CAPACITY", "sw1:p1=9G")
    for pick in (stale, offered["cables sw1:p3=printer (note: from the file)"][0], "x"):
        assert client.post("/ops/settings/import", json={"picks": [pick]}).status_code == 409
    client.post("/ops/settings/import", json={
        "picks": [i for i, _ in picks(client.get("/ops").text).values()]})
    assert "matches these settings" in client.get("/ops").text


def test_picking_everything_gives_the_file_and_nothing_gives_back_the_database():
    other = {"cables": [AWKWARD["cables"][1], {"from": "a:1", "to": "b"}, AWKWARD["cables"][0]],
             "patch_panels": AWKWARD["patch_panels"][::-1],
             "routed_order": [{"network": n} for n in ("a,b", "new", "mgmt")],
             "internet": AWKWARD["internet"][1:3] + AWKWARD["internet"][:1],
             "config_keep": 3}
    for a, b in ((AWKWARD, other), (other, AWKWARD), ({}, AWKWARD), (AWKWARD, {})):
        changes = store.diff(a, b)
        assert store.merge(a, b, []) == a
        merged = store._tidy(store.merge(a, b, changes))
        assert store.diff(merged, b) == []
        for name in ("patch_panels", "routed_order", "internet"):    # where order counts
            assert merged.get(name) == b.get(name)


def test_import_command_applies_the_whole_file(path, capsys):
    put(path, {"cables": [{"from": "sw1:p1", "to": "nas"}, {"from": "sw1:p2", "to": "tv"}],
               "config_keep": 7})
    f = settings_toml(path, 'config_keep = 8\n[[cables]]\nfrom = "sw1:p1"\nto = "nas"\n')
    before = stored(path)
    assert cli.main(["settings", "import", "--dry-run"]) == 0     # the default path
    assert capsys.readouterr().out == "~ config_keep: 7 -> 8\n- cables: sw1:p2=tv\n"
    assert stored(path) == before
    assert cli.main(["settings", "import", str(f)]) == 0
    assert stored(path).doc == {"cables": [{"from": "sw1:p1", "to": "nas"}], "config_keep": 8}
    assert {r[0] for r in rows(path, "SELECT who FROM settings_history WHERE setting != '*'")} \
        == {"test", "command line"}
    capsys.readouterr()
    assert cli.main(["settings", "import"]) == 0
    assert "already match" in capsys.readouterr().err
    f.write_text("config_keep = 9\ncabels = 1\n")
    assert cli.main(["settings", "import"]) == 1
    assert stored(path).doc["config_keep"] == 8
    f.unlink()
    assert cli.main(["settings", "import"]) == 1                  # a missing file isn't empty
    assert stored(path).doc["config_keep"] == 8


def test_importing_the_whole_file_settles_what_the_upgrade_left_out(path, clean_env):
    clean_env.setenv("PATCHBAY_LINKS", "sw1:1=x,nope")
    start(path)
    assert stored(path).skipped
    settings_toml(path, '[[cables]]\nfrom = "sw1:1"\nto = "x"\n')
    assert cli.main(["settings", "import"]) == 0
    assert not stored(path).skipped


def test_import_names_the_file_or_database_at_fault(path, tmp_path, capsys):
    good = tmp_path / "good.toml"
    good.write_text("config_keep = 5\n")
    for args in ([], ["--dry-run"]):
        assert cli.main(["settings", "import", *args, str(good)]) == 1     # a wrong path
        assert f"no database at {path}" in capsys.readouterr().err and not os.path.exists(path)
    with pdb.connect(path) as c:
        pdb.init(c)
    bad = settings_toml(path, "cabels = 1\n")        # what the first start would read
    for args in ([], ["--dry-run"]):
        assert cli.main(["settings", "import", *args, str(good)]) == 1
        err = capsys.readouterr().err
        assert str(bad) in err and str(good) not in err


def test_an_export_seeds_a_new_install_with_the_same_settings(path, clean_env, tmp_path, capsys):
    put(path, AWKWARD)
    out = tmp_path / "new" / "settings.toml"
    out.parent.mkdir()
    assert cli.main(["settings", "export", str(out)]) == 0
    assert out.stat().st_mode & 0o077 == 0
    assert cli.main(["settings", "export", str(out)]) == 1        # no silent overwrite
    capsys.readouterr()
    assert cli.main(["settings", "export"]) == 0
    assert capsys.readouterr().out == out.read_text(encoding="utf-8")
    new = str(tmp_path / "new" / "patchbay.db")
    clean_env.setenv("PATCHBAY_DB", new)
    assert cli.main(["settings", "export"]) == 1                  # no database there yet
    start(new)
    assert stored(new).doc == AWKWARD


def test_an_export_holds_no_credential_or_other_env_value(path, client, clean_env, tmp_path,
                                                         capsys):
    env_file = tmp_path / ".env"
    env_file.write_text("UNIFI_PASS=canary-file\nTHIRD_PARTY_TOKEN=canary-third\n")
    clean_env.setenv("PATCHBAY_ENV", str(env_file))
    for var in ("LIBRENMS_TOKEN", "LIBRENMS_URL", "PATCHBAY_PASSWORD", "PATCHBAY_MCP_TOKEN",
                "PATCHBAY_SESSION_SECRET", "ACME_API_KEY"):
        clean_env.setenv(var, "canary-env")
    clean_env.setenv("PATCHBAY_LINKS", "sw1:1=x")
    for seeded in (False, True):
        if seeded:
            start(path)
            clean_env.setenv("PATCHBAY_LINKS", "canary:1=unused-line")
        else:
            old_ops(path)
        cli.main(["settings", "export"])
        text = capsys.readouterr().out
        assert "sw1:1" in text and "canary" not in text
    with pytest.raises(store.BadSettings):       # nor can a file bring one in
        store.from_toml('LIBRENMS_TOKEN = "x"')


# --- history -----------------------------------------------------------------

def history(path):
    with sqlite3.connect(path) as c:
        return store.history(c, 50)


def test_history_says_who_changed_what(path, client, clean_env):
    put(path, {"capacities": [{"port": "sw1:1", "capacity": "1G"}]}, who="command line")
    save(client, "CAPACITY", "sw1:1=2G,sw1:2=3G")
    save(client, "CAPACITY", "sw1:2=3G")
    save(client, "CAPACITY", "sw1:2=3G")           # no change, no line
    assert [(h["who"], h["setting"], h["old"], h["new"]) for h in history(path)] == [
        ("operator", "capacities", "sw1:1=2G", ""),
        ("operator", "capacities", "", "sw1:2=3G"),
        ("operator", "capacities", "sw1:1=1G", "sw1:1=2G"),
        ("command line", "capacities", "", "sw1:1=1G")]
    body = client.get("/ops").text.split("Recent changes")[1]
    assert "command line" in body and "sw1:1=1G" in body


def test_history_records_the_oidc_identity(path, clean_env):
    import patchbay.web as web
    from patchbay import auth

    for var, value in {"AUTH": "oidc", "OIDC_CLIENT_ID": "c", "OIDC_CLIENT_SECRET": "s",
                       "OIDC_AUTH_URL": "https://id.example.net/a",
                       "OIDC_TOKEN_URL": "https://id.example.net/t"}.items():
        clean_env.setenv(f"PATCHBAY_{var}", value)
    with pdb.connect(path) as c:
        pdb.init(c)
    client = TestClient(web.app)
    client.cookies.set(auth.SESSION_COOKIE,
                       auth.session_token(load_settings(), "alice@example.net"))
    assert save(client, "CONFIG_KEEP", "9").status_code == 200
    settings_toml(path, "config_keep = 10\n")
    (pick, _), = picks(client.get("/ops").text).values()
    client.post("/ops/settings/import", json={"picks": [pick]})
    assert [h["who"] for h in history(path)] == ["alice@example.net"] * 2


def test_history_is_bounded(path, monkeypatch):
    monkeypatch.setattr(store, "HISTORY_KEEP", 5)
    for i in range(9):
        put(path, {"config_keep": i})
    assert [r[0] for r in rows(path, "SELECT new FROM settings_history")] == list("45678")


def test_a_snapshot_holds_no_notes_or_history(path, clean_env, tmp_path):
    from patchbay.snapshot import write_snapshot
    from tests.test_web import seed

    seed(path)
    put(path, {"cables": [{"from": "core1:p1", "to": "nas", "note": "canary-note"}],
               "aliases": [{"name": "canary-alias", "device": "gone"}]}, who="canary-who")
    put(path, {"cables": [{"from": "core1:p1", "to": "nas", "note": "canary-note"}]})
    html = write_snapshot(load_settings(), str(tmp_path / "s.html")).read_text(encoding="utf-8")
    assert "canary" not in html and "settings_history" not in html
