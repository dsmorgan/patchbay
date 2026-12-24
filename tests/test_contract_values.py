"""What the db helpers take from a plugin (#717): numbers, statuses, a source's
own state, and an address book beside another one."""
from __future__ import annotations

import math
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from patchbay import alerting, attention, collectors, db, poll, release
from patchbay.config import load_settings
from tests import example_plugins as ex
from tests.test_plugin_contract import cycle, fresh, install, plugin  # noqa: F401

SRC = Path(db.__file__).parent
MAC = "02:00:00:00:30:01"
NOT_NUMBERS = ["auto", "", "1G", "1_000", "٣", "nan", "inf", "0x10", True, False,
               math.nan, math.inf, -math.inf, [1], {"a": 1}, b"1"]


def _device(conn, field, value):
    db.upsert_device(conn, name="d", source="acme", **{field: value})


def _port(conn, field, value):
    db.upsert_interface(conn, device_id=1, name="p", source="acme", **{field: value})


def _endpoint(conn, field, value):
    db.upsert_endpoint(conn, mac=MAC, source="acme", **{field: value})


def _subnet(conn, field, value):
    db.upsert_subnet(conn, cidr="192.0.2.0/24", source="acme", **{field: value})


def _vm(conn, field, value):
    db.upsert_vm(conn, name="v", source="acme", host="d", **{field: value})


def _rates(conn, field, value):
    db.record_rates(conn, "d", "p", **{"in_bps": 1, field: value})


def _boot(conn, field, value):
    db.record_boot(conn, "d", "acme", **{field: value})


def _tunnel(conn, field, value):
    db.save_tunnels(conn, device="d", source="acme", type_="vpn", rows=[{"name": "t", field: value}])


NUMBERS = [
    *((_device, "devices", f) for f in ("temperature", "cpus", "mem_bytes")),
    *((_vm, "devices", f) for f in ("temperature", "cpus", "mem_bytes")),
    *((_port, "interfaces", f) for f in (
        "ifindex", "speed_bps", "last_change", "in_bps", "out_bps", "last_speed_bps",
        "rated_speed_bps")),
    (_endpoint, "endpoints", "vlan"), (_subnet, "subnets", "vlan"),
    *((_rates, "rate_history", f) for f in (
        "in_bps", "out_bps", "in_errors", "out_errors", "in_discards", "out_discards",
        "speed_bps", "ts")),
    *((_boot, "device_boots", f) for f in ("uptime_s", "booted_at", "as_of", "ts")),
    (_tunnel, "tunnels", "last_handshake")]
EACH_NUMBER = pytest.mark.parametrize("call, table, field", NUMBERS,
                                      ids=[f"{c.__name__}-{f}" for c, _, f in NUMBERS])


@pytest.fixture()
def box(conn):
    """A device with a port."""
    db.upsert_interface(conn, device_id=db.upsert_device(conn, name="d", source="acme"), name="p",
                        source="acme")
    return conn


# --- numbers --------------------------------------------------------------------------

@EACH_NUMBER
def test_a_field_that_is_a_number_takes_nothing_else(box, call, table, field):
    n = box.total_changes
    for bad in NOT_NUMBERS:
        with pytest.raises(TypeError, match=rf"\b{field} must be a number, or None"):
            call(box, field, bad)
    with pytest.raises(ValueError, match=field):
        call(box, field, 2 ** 70)
    assert box.total_changes == n


@EACH_NUMBER
def test_a_number_as_text_and_none_still_work(box, call, table, field):
    for good in (None, 1, "2", " 30 ", "4.5", 1e3, "1e3"):
        call(box, field, good)
    for c in [r[1] for r in box.execute(f"PRAGMA table_info({table})") if r[1] == field]:
        assert {r[0] for r in box.execute(f"SELECT DISTINCT typeof({c}) FROM {table}")} <= {
            "integer", "real", "null"}


def test_text_that_is_a_number_counts_as_one(box):
    _port(box, "speed_bps", "1000000000")
    assert box.execute("SELECT speed_bps FROM interfaces").fetchone()[0] == 1_000_000_000
    # more than the port can carry, which only a number shows
    db.record_rates(box, "d", "p", in_bps="5000000000", out_bps="7", speed_bps="1000000000")
    assert tuple(box.execute("SELECT in_bps, out_bps FROM rate_history").fetchone()) == (None, 7)


def test_a_built_in_source_reads_a_bad_number_as_unknown(box):
    """What a device answers mustn't start to fail a poll that works today."""
    with db.writing_as("librenms"):
        for bad in (*NOT_NUMBERS, 2 ** 70):
            db.upsert_interface(box, device_id=1, name="p", source="librenms", speed_bps=bad)
            db.record_rates(box, "d", "p", in_errors=bad)
    db.upsert_device(box, name="d", source="unifi", temperature="hot")   # named by the call
    assert box.execute("SELECT speed_bps FROM interfaces").fetchone()[0] is None
    assert box.execute("SELECT COUNT(*) FROM rate_history").fetchone()[0] == 0
    assert box.execute("SELECT temperature FROM devices").fetchone()[0] is None


@pytest.mark.parametrize("call, field", [(_device, "model"), (_port, "description"),
                                         (_endpoint, "hostname"), (_subnet, "description")])
def test_a_field_that_is_text_takes_no_list(box, call, field):
    for bad in (["x"], {"a": 1}, b"x"):
        with pytest.raises(TypeError, match=f"{field} must be text or None"):
            call(box, field, bad)


def _bad_rows(conn):
    """What an earlier release let a plugin store."""
    now = db.now()
    dev = db.upsert_device(conn, name="bad1", source="librenms", role="switch", status="up")
    for name in ("p1", "p2"):
        db.upsert_interface(conn, device_id=dev, name=name, source="librenms", oper_status="up",
                            speed_bps=10 ** 9)
    conn.execute("UPDATE devices SET temperature = 'hot', mem_bytes = '16G', cpus = 'four'")
    conn.execute("UPDATE interfaces SET speed_bps = 'auto', last_change = '2026-12-24T10:00:00Z' "
                 "WHERE name = 'p1'")
    for n in range(30):
        conn.execute("INSERT INTO rate_history (ts, device, interface, in_bps, in_errors, out_errors) "
                     "VALUES (?, 'bad1', 'p1', 'x', ?, 0.5)", (now - n * 7200, "" if n % 2 else math.inf))
    conn.commit()


PAGES = ("/", "/alerts", "/ports", "/device/bad1", "/topology", "/routed", "/ops")


def test_an_upgrade_repairs_what_is_stored(clean_env, tmp_path):
    from patchbay import web

    conn = fresh(tmp_path / "test.db")
    _bad_rows(conn)
    client = TestClient(web.app, raise_server_exceptions=False)
    assert client.get("/ports").status_code == 500      # so the rows are bad enough
    db.set_state(conn, release.STATE_KEY, "0.49.0")
    conn.commit()
    db.init(conn)
    assert {p: client.get(p).status_code for p in PAGES} == dict.fromkeys(PAGES, 200)
    # only what was wrong went
    assert tuple(conn.execute("SELECT speed_bps, last_change FROM interfaces ORDER BY name"
                              ).fetchall()[1]) == (10 ** 9, None)
    assert {tuple(r) for r in conn.execute("SELECT in_bps, in_errors, out_errors FROM rate_history")
            } == {(None, None, 0.5)}
    assert db.repair_numbers(conn) == 0


def test_alerting_survives_a_bad_row_that_is_stored(clean_env, tmp_path):
    """Also without an upgrade: something else can write the database."""
    conn = fresh(tmp_path / "test.db")
    _bad_rows(conn)
    with pytest.raises(TypeError):
        attention.attention_items(conn, load_settings())
    alerting.run(conn, load_settings())
    attention.attention_items(conn, load_settings())


# --- statuses ---------------------------------------------------------------------------

@pytest.mark.parametrize("call, field, words, bad", [
    (_device, "status", ("up", "down", "unknown"),
     ("online", "offline", "Up", "", 1, True, ["up"], "disabled", "notResponding")),
    (_vm, "status", ("up", "down", "unknown"), ("running", "poweredOn")),
    (_port, "oper_status",
     ("up", "down", "unknown", "testing", "dormant", "notPresent", "lowerLayerDown"),
     ("active", "no carrier", "UP", "lowerlayerdown", 1)),
    (_port, "admin_status", ("up", "down", "unknown", "testing"), ("enabled", True))])
def test_a_status_is_one_of_the_words(box, call, field, words, bad):
    for word in (*words, None):
        call(box, field, word)
    n = box.total_changes
    for word in bad:
        with pytest.raises(ValueError, match=f"{field} must be one of {', '.join(words)}, or None"):
            call(box, field, word)
    assert box.total_changes == n


def test_a_built_in_source_maps_a_word_it_doesnt_know(box):
    def device(word):
        db.upsert_device(box, name="d", source="unifi", status=word)
        return box.execute("SELECT status FROM devices").fetchone()[0]

    def port(word):
        db.upsert_interface(box, device_id=1, name="p", source="opnsense", oper_status=word)
        return box.execute("SELECT oper_status FROM interfaces").fetchone()[0]
    # words that core has rules for stay
    assert [device(w) for w in ("Up", "notResponding", "disabled", "heartbeat_missed", "x", 7)] == [
        "up", "notResponding", "disabled", "heartbeat_missed", "unknown", "unknown"]
    assert [port(w) for w in ("UP", "lowerlayerdown", "wedged")] == ["up", "lowerLayerDown", "unknown"]


def test_every_word_that_a_built_in_source_keeps_has_a_rule(conn):
    """Those that mean down raise device-down; the others are changes."""
    for n, word in enumerate(db._BUILT_IN_STATUSES):
        db.upsert_device(conn, name=f"d{n}", source="vsphere", role="switch", status=word)
    items, _ = attention.attention_items(conn, load_settings())
    down = {i["key"].split(":")[1] for i in items if i["rule"] == "device-down"}
    assert {db._BUILT_IN_STATUSES[int(d[1:])] for d in down} == {"down", "notResponding", "disconnected"}


@pytest.mark.parametrize("status, down", [("down", True), ("unknown", False), ("up", False)])
def test_a_plugins_device_that_is_down_raises_the_alert(conn, status, down):
    def collect(self, settings, conn):
        db.upsert_device(conn, name="sw9", source=self.name, role="switch", status=status)
        return ""
    cycle(conn, plugin(collect=collect))
    items, _ = attention.attention_items(conn, load_settings())
    assert any(i["rule"] == "device-down" and "sw9" in i["key"] for i in items) == down


# --- a source's own state -----------------------------------------------------------------

def test_a_source_keeps_one_value(conn):
    assert db.load_state(conn, source="acme") is None
    value = {"at": 1.5, "ports": {"p1": [1, None, True, "é"]}}
    db.save_state(conn, source="acme", value=value)
    db.save_state(conn, source="other", value=[1])
    assert db.load_state(conn, source="acme") == value
    db.save_state(conn, source="acme", value={})
    assert db.load_state(conn, source="acme") == {}
    db.save_state(conn, source="acme", value=None)
    assert db.load_state(conn, source="acme") is None and db.load_state(conn, source="other") == [1]


def test_a_state_that_isnt_json_is_refused(conn):
    db.save_state(conn, source="acme", value="old")
    loop = []
    loop.append(loop)
    for bad, error, why in ((math.nan, ValueError, "NaN"), ({"a": {1: "x"}}, TypeError, "keys"),
                            ([{(1, 2): 0}], TypeError, "JSON"), ({"a": {1}}, TypeError, "JSON"),
                            (loop, ValueError, "itself"),
                            ("x" * db.STATE_MAX, ValueError, "the limit is 1,000,000")):
        with pytest.raises(error, match=why):
            db.save_state(conn, source="acme", value=bad)
    assert db.load_state(conn, source="acme") == "old"
    conn.execute("UPDATE app_state SET value = '{' WHERE key = 'source_state:acme'")
    assert db.load_state(conn, source="acme") is None


def test_no_core_key_starts_like_a_sources(conn):
    """app_state holds both, and a plugin's name can be the word of a core key."""
    for path in SRC.rglob("*.py"):
        found = re.findall(r"""['"]source_state""", path.read_text())
        assert len(found) == (path.name == "db.py"), path
    db.set_state(conn, "acme", "core")
    db.save_state(conn, source="acme", value=1)
    assert db.get_state(conn, "acme") == "core"


def test_a_plugin_reads_and_writes_only_its_own(conn):
    db.save_state(conn, source="other", value=1)
    with db.writing_as("acme"):
        for call in (lambda: db.load_state(conn, source="other"),
                     lambda: db.save_state(conn, source="other", value=2)):
            with pytest.raises(ValueError, match="own name, acme"):
                call()


def test_the_state_goes_with_the_source(install, clean_env, monkeypatch, conn):  # noqa: F811
    def poll_all():
        settings = load_settings()
        cols = collectors.available(settings)
        poll.run_cycle(conn, settings, cols, poll.Report(), configured=list(cols), full=True)
        return db.load_state(conn, source="example-counters")

    def fail(self, settings, conn):
        db.save_state(conn, source=self.name, value="half")
        raise RuntimeError("gone")
    install(ex.ExampleCounters(), ex.ExampleCable())
    kept = poll_all()
    assert kept["received"] == {"p1": 0}
    broken = type("P", (ex.ExampleCounters,), {"collect": fail})
    install(broken(), ex.ExampleCable())
    assert poll_all() == kept           # rolled back with the rest of the poll
    install(type("P", (ex.ExampleCounters,), {"contract_version": 99})(), ex.ExampleCable())
    assert poll_all() == kept           # it doesn't load, which isn't gone
    install(ex.ExampleCable())
    assert poll_all() is None


def test_the_example_turns_totals_into_rates(conn):
    totals = [(1000.0, 5000), (1060.0, 65000), (1120.0, 100), (1180.0, 7600)]

    class Counters(ex.ExampleCounters):
        def read(self):
            at, n = totals.pop(0)
            return at, {"p1": n}
    got = []
    while totals:
        cycle(conn, Counters())
        got.append(conn.execute("SELECT in_bps FROM interfaces WHERE name = 'p1'").fetchone()[0])
    assert got == [None, 8000, None, 1000]


# --- an address book beside another one ---------------------------------------------------

def _book(name_, kind_, **row):
    def collect(self, settings, conn):
        db.save_ipam_addresses(conn, source=self.name, rows=self.rows)
        return ""
    return plugin(name=name_, kind=kind_, collect=collect, rows=[{"ip": "192.0.2.10", **row}])


def _owner(conn):
    return [tuple(r) for r in conn.execute("SELECT source, hostname, mac, description FROM ipam_addresses")]


@pytest.mark.parametrize("dns_name, ipam_name", [("a-dns", "z-ipam"), ("z-dns", "a-ipam")])
@pytest.mark.parametrize("first", ["dns", "ipam", "both"])
def test_an_address_managers_record_wins_whichever_came_first(conn, first, dns_name, ipam_name):
    dns = _book(dns_name, "dhcp-dns", hostname="nas.lan", mac=MAC, description="record")
    ipam = _book(ipam_name, "ipam", hostname="nas")
    if first != "both":
        cycle(conn, dns if first == "dns" else ipam)
    for _ in range(2):      # a source's kind counts from its second poll
        cycle(conn, *sorted((dns, ipam), key=lambda c: c.name))
    # whole: the MAC and the description aren't the address manager's
    assert _owner(conn) == [(ipam_name, "nas", None, None)]
    # one that the address manager drops goes back to the other
    ipam.rows = []
    cycle(conn, dns, ipam)
    cycle(conn, dns, ipam)
    assert [r[0] for r in _owner(conn)] == [dns_name]


def test_of_two_of_one_kind_the_first_keeps_the_address(conn):
    a, b = _book("a-dns", "dhcp-dns", hostname="a"), _book("b-dns", "dhcp-dns", hostname="b")
    cycle(conn, b)
    for _ in range(2):
        cycle(conn, a, b)
        assert [r[0] for r in _owner(conn)] == ["b-dns"]


def test_a_dhcp_source_leaves_drift_clean(conn):
    dhcp = ex.ExampleDhcp()
    dhcp.leases = tuple((f"02:00:00:00:31:{n:02x}", f"198.51.100.{n}", f"laptop-{n}")
                        for n in range(100, 120))
    cycle(conn, dhcp)
    got = attention.drift_report(conn, load_settings())
    assert (got["undocumented"], got["conflicts"], got["external"]) == ([], [], [])
    # what someone typed and nothing uses is worth a look, as for an IPAM
    assert [e["hostname"] for e in got["unseen"]] == ["nas"]
    # a lease that another client takes over is no conflict
    dhcp.leases = (("02:00:00:00:31:ff", "198.51.100.100", "phone"),)
    cycle(conn, dhcp)
    assert attention.drift_report(conn, load_settings())["conflicts"] == []


def test_a_dhcp_source_beside_an_address_manager(conn):
    """The reservation that the address manager has under another name shows."""
    ipam = ex.ExampleIpam()
    ipam.addresses = ({"ip": "198.51.100.10", "hostname": "scanner", "state": "used"},)
    for _ in range(2):
        cycle(conn, ex.ExampleDhcp(), ipam)
    got = attention.drift_report(conn, load_settings())
    assert got["undocumented"] == []
    assert [(c["ip"], c["ipam"], c["live"]) for c in got["conflicts"]] == [
        ("198.51.100.10", "scanner", "printer")]
