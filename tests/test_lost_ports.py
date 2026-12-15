"""Readers of a stale port (#491), the follow-up to #485.

A port no source has reported for 2 hours keeps its row (and, at an end of
a cable that link-down watches, keeps it for good), with the last status it
had. Nothing should read that status as current:

- link-down counts a stated or known cable's end that its device lost
  while it read up as down, once two polls past the stale window have left
  it out, but never on a device whose whole port list is held;
- the cable's known_cables last_up stops refreshing once an end is stale;
- port_vouches, and so a wired host's LED and an unmanaged switch's
  status, take a stale port's word for nothing;
- the snapshot marks it not seen, and the maps give it no rate."""

import json
import sqlite3

import httpx
import pytest

from patchbay import alerting, attention, device_view, known_cables, silences
from patchbay import db as pdb
from patchbay import normalize
from patchbay.attention import DEVICE_STALE_S
from patchbay.normalize import LOST_HOLD_POLLS
from tests.test_unreported_ports import LONG, SHORT, STEP, T0, _poll, _polls

DEVICES = ((1, "sw1"), (2, "sw2"))
CABLE = ("sw1", SHORT[1], "sw2", "1/0/1")
KEY = f"link-down:sw1:{SHORT[1]}:sw2:1/0/1"
# SHORT[1] was last listed at T0: two polls past the stale window, at this
# poll, it is lost, and not one poll before
LOST_AT = T0 + DEVICE_STALE_S + LOST_HOLD_POLLS * STEP


def _keys(conn) -> list[str]:
    return [i["key"] for i in attention._link_down(conn, None, [])]


def _last_up(conn) -> float | None:
    return conn.execute("SELECT last_up FROM known_cables").fetchone()[0]


def _lose(conn, clean_env, monkeypatch, end, *, sw1=SHORT[:1], devices=DEVICES,
          start=T0 + STEP):
    """sw1 and sw2 report every port up at T0, with a declared cable from
    sw1's second port to sw2; from `start` to `end` sw1 lists `sw1` (its
    first port by default), or answers that way. Returns the last poll's
    time."""
    _poll(conn, clean_env, monkeypatch, T0, {1: SHORT, 2: ["1/0/1"]},
          devices=DEVICES, declared=[CABLE])
    return _polls(conn, clean_env, monkeypatch, start, end, {1: sw1, 2: ["1/0/1"]},
                  devices=devices, declared=[CABLE])


def test_a_port_lost_while_up_raises_link_down_after_the_hold(
        conn, clean_env, monkeypatch):
    """The comment's case: sw1 stops listing a port whose last status was
    up. It reads not seen after 2 hours; link-down raises two polls
    later, and says the port is not seen."""
    _lose(conn, clean_env, monkeypatch, LOST_AT - STEP)
    port = conn.execute("SELECT * FROM interfaces WHERE name = ?", (SHORT[1],)).fetchone()
    assert port["oper_status"] == "up" and device_view.port_stale(port)
    assert _keys(conn) == []
    _poll(conn, clean_env, monkeypatch, LOST_AT, {1: SHORT[:1], 2: ["1/0/1"]},
          devices=DEVICES, declared=[CABLE])
    items = attention._link_down(conn, None, [])
    assert [i["key"] for i in items] == [KEY]
    assert items[0]["text"] == f"sw1 {SHORT[1]} ↔ sw2 1/0/1 is down (sw1 {SHORT[1]} not seen)"
    assert items[0]["ports"] == [("sw1", SHORT[1]), ("sw2", "1/0/1")]
    # the listing comes back: the alert clears
    _poll(conn, clean_env, monkeypatch, LOST_AT + STEP, {1: SHORT, 2: ["1/0/1"]},
          devices=DEVICES, declared=[CABLE])
    assert _keys(conn) == []


def test_a_stale_end_stops_refreshing_last_up(conn, clean_env, monkeypatch):
    """last_up is the last normalize that saw the cable up. A port nobody
    reports isn't seen up, whatever its last status, so last_up stays at
    the last poll before the port went stale, and a listing that brings
    the port back moves it again."""
    last = _lose(conn, clean_env, monkeypatch, T0 + DEVICE_STALE_S + 6 * STEP)
    # the port was seen at T0: the polls up to T0 + 2 h still count it
    assert _last_up(conn) == T0 + DEVICE_STALE_S
    _poll(conn, clean_env, monkeypatch, last + STEP, {1: SHORT, 2: ["1/0/1"]},
          devices=DEVICES, declared=[CABLE])
    assert _last_up(conn) == last + STEP


def test_a_retired_cable_stays_retired_while_an_end_is_stale(
        conn, clean_env, monkeypatch):
    """A cable reported with no end down lifts its retirement. A stale end
    isn't a report of the cable up, so the tombstone stays; a report with
    both ends seen lifts it as before."""
    lldp = [{"local_device_id": 1, "local_port_id": 101, "remote_hostname": "sw2",
             "remote_port": "1/0/1"}]
    _poll(conn, clean_env, monkeypatch, T0, {1: SHORT, 2: ["1/0/1"]}, devices=DEVICES,
          links=lldp)
    ends = known_cables.ends_of(*CABLE)
    assert known_cables.retire(conn, ends, T0)
    at = T0 + DEVICE_STALE_S + STEP
    # the LLDP row is still reported, and the port isn't: it went stale
    conn.execute("UPDATE links SET last_seen = ?", (at,))
    known_cables.record(conn, at)
    assert conn.execute("SELECT retired_at FROM known_cables").fetchone()[0] == T0
    conn.execute("UPDATE interfaces SET last_seen = ?", (at,))
    known_cables.record(conn, at)
    assert tuple(conn.execute("SELECT retired_at, last_up FROM known_cables")
                 .fetchone()) == (None, at)


def test_a_naming_spell_inside_the_hold_raises_nothing(conn, clean_env, monkeypatch):
    """sw1 lists its ports under the long names for two hours and a poll,
    past the stale window but inside the hold: the cable's port reads not
    seen meanwhile, and link-down stays quiet throughout."""
    _poll(conn, clean_env, monkeypatch, T0, {1: SHORT, 2: ["1/0/1"]},
          devices=DEVICES, declared=[CABLE])
    at = T0
    while at < LOST_AT - STEP:
        at += STEP
        _poll(conn, clean_env, monkeypatch, at, {1: LONG, 2: ["1/0/1"]},
              devices=DEVICES, declared=[CABLE])
        assert _keys(conn) == [], at
    assert device_view.port_stale(conn.execute(
        "SELECT * FROM interfaces WHERE name = ?", (SHORT[1],)).fetchone())
    _poll(conn, clean_env, monkeypatch, at + STEP, {1: SHORT, 2: ["1/0/1"]},
          devices=DEVICES, declared=[CABLE])
    assert _keys(conn) == []


@pytest.mark.parametrize("answer", [
    httpx.ReadTimeout("timed out"),
    (500, {"status": "error", "message": "boom"}),
    [],
])
def test_a_held_port_list_raises_nothing(conn, clean_env, monkeypatch, answer):
    """sw1's ports request fails, or lists none, for a day while sw2
    answers: every port of sw1 goes stale, none is lost. Its first good
    listing without the port starts the hold over."""
    last = _lose(conn, clean_env, monkeypatch, T0 + 86400, sw1=answer)
    assert _keys(conn) == []
    assert _last_up(conn) == T0 + DEVICE_STALE_S
    # the first good listing, at last + STEP, is the run's first poll: the
    # port was last listed (as far as the run knows) a poll before it
    again = _polls(conn, clean_env, monkeypatch, last + STEP,
                   last + DEVICE_STALE_S + (LOST_HOLD_POLLS - 1) * STEP,
                   {1: SHORT[:1], 2: ["1/0/1"]}, devices=DEVICES, declared=[CABLE])
    assert _keys(conn) == []
    _poll(conn, clean_env, monkeypatch, again + STEP, {1: SHORT[:1], 2: ["1/0/1"]},
          devices=DEVICES, declared=[CABLE])
    assert _keys(conn) == [KEY]


@pytest.mark.parametrize("listing", [{"status": 0}, {"disabled": 1}])
def test_a_device_librenms_doesnt_poll_raises_nothing(conn, clean_env, monkeypatch,
                                                      listing):
    """A device LibreNMS reports down or disabled is on the hold list: its
    ports go stale, and device-down, not link-down, speaks for it."""
    _lose(conn, clean_env, monkeypatch, T0 + 86400,
          devices=((1, "sw1", listing), (2, "sw2")))
    assert _keys(conn) == []


def test_a_stale_librenms_raises_nothing(conn, clean_env, monkeypatch):
    """LibreNMS's last collection is over an hour old (it fails, or
    patchbay was stopped): it no longer says what is gone now."""
    _lose(conn, clean_env, monkeypatch, LOST_AT)
    assert _keys(conn) == [KEY]
    monkeypatch.setattr(pdb, "now", lambda: LOST_AT + 3600 + 1)
    assert _keys(conn) == []


def test_an_end_that_last_read_down_still_alerts(conn, clean_env, monkeypatch):
    """A port that was down when its device stopped listing it stays down
    (#485's dead stack member): its alert neither waits for the hold nor
    clears because the port is stale."""
    _poll(conn, clean_env, monkeypatch, T0, {1: [SHORT[0], (SHORT[1], "down")],
                                             2: ["1/0/1"]},
          devices=DEVICES, declared=[CABLE])
    items = attention._link_down(conn, None, [])
    assert [i["key"] for i in items] == [KEY]
    assert items[0]["text"].endswith(f"(sw1 {SHORT[1]} reports down)")
    _polls(conn, clean_env, monkeypatch, T0 + STEP, LOST_AT + STEP,
           {1: SHORT[:1], 2: ["1/0/1"]}, devices=DEVICES, declared=[CABLE])
    items = attention._link_down(conn, None, [])
    assert [i["key"] for i in items] == [KEY]
    # ...and the text says the down is the port's last word
    assert items[0]["text"].endswith(f"(sw1 {SHORT[1]} not seen, last down)")


def test_the_text_names_each_ends_reason(conn, clean_env, monkeypatch):
    """One end reports down now, the other is lost: the text gives both."""
    _lose(conn, clean_env, monkeypatch, LOST_AT - STEP)
    _poll(conn, clean_env, monkeypatch, LOST_AT, {1: SHORT[:1], 2: [("1/0/1", "down")]},
          devices=DEVICES, declared=[CABLE])
    [item] = attention._link_down(conn, None, [])
    assert item["text"] == (f"sw1 {SHORT[1]} ↔ sw2 1/0/1 is down "
                            f"(sw2 1/0/1 reports down; sw1 {SHORT[1]} not seen)")
    assert item["href"] == "/topology?focus=sw2"


def test_a_restart_after_downtime_raises_nothing(conn, clean_env, monkeypatch):
    """patchbay was stopped for a day: every port is stale, and the latest
    collection is a day old. Until a collection runs, nothing is lost."""
    _lose(conn, clean_env, monkeypatch, T0 + 2 * STEP)
    monkeypatch.setattr(pdb, "now", lambda: T0 + 86400)
    assert normalize.lost_ports(conn) == set()
    assert _keys(conn) == []


def test_spare_ports_take_a_lost_uplink_as_down(conn, clean_env, monkeypatch):
    """The spare-port walk agrees with link-down: a lost end's cable is
    down, not up on the port's last word."""
    from patchbay.spare_ports import Spares
    _lose(conn, clean_env, monkeypatch, LOST_AT - STEP)
    assert not Spares(conn)._port_down("sw1", SHORT[1])
    _poll(conn, clean_env, monkeypatch, LOST_AT, {1: SHORT[:1], 2: ["1/0/1"]},
          devices=DEVICES, declared=[CABLE])
    assert Spares(conn)._port_down("sw1", SHORT[1])


def test_an_end_shut_on_purpose_stays_quiet(conn, clean_env, monkeypatch):
    _lose(conn, clean_env, monkeypatch, LOST_AT)
    conn.execute("UPDATE interfaces SET admin_status = 'down' WHERE name = ?", (SHORT[1],))
    assert _keys(conn) == []


def test_a_lost_end_is_held_while_its_device_is_down(conn, clean_env, monkeypatch):
    """The item names both ends, so the engine's inhibition holds it while
    either end's device is down ("held: sw1 is down"), and a silence on
    the port covers it."""
    _lose(conn, clean_env, monkeypatch, LOST_AT)
    [item] = attention._link_down(conn, None, [])
    conn.execute("UPDATE devices SET status = 'down' WHERE name = 'sw2'")
    down = alerting.down_devices(conn, LOST_AT)
    assert alerting.held_text(item, down) == "held: sw2 is down"
    alerting.evaluate(conn, [item], now=LOST_AT)
    assert not conn.execute("SELECT 1 FROM alerts WHERE key = ?", (KEY,)).fetchone()
    conn.execute("UPDATE devices SET status = 'up' WHERE name = 'sw2'")
    silences.add(conn, {"kind": "port", "scope": f"sw1:{SHORT[1]}", "until": None,
                        "reason": None, "created_by": None, "created_at": LOST_AT})
    items, _ = attention.attention_items(conn, None, now=LOST_AT)
    [it] = [i for i in items if i["key"] == KEY]
    assert it["silenced"]


# --- a port another source reports ----------------------------------------

def _other_ports(conn, at, *, stale=("ge-0/0/2",), fresh=("ge-0/0/1",)):
    """fw1, which only another source reports, with a declared cable from
    ge-0/0/2 to sw9: `stale` ports were last seen at T0, `fresh` ones at
    `at`. Returns the cable's link-down key."""
    pdb.upsert_device(conn, name="fw1", source="opnsense", role="firewall", status="up")
    pdb.upsert_device(conn, name="sw9", source="unifi", role="switch", status="up")
    fw = conn.execute("SELECT id FROM devices WHERE name = 'fw1'").fetchone()[0]
    sw = conn.execute("SELECT id FROM devices WHERE name = 'sw9'").fetchone()[0]
    for names, seen in ((stale, T0), (fresh, at)):
        for name in names:
            pdb.upsert_interface(conn, device_id=fw, name=name, oper_status="up",
                                 admin_status="up", ip="192.0.2.1")
            conn.execute("UPDATE interfaces SET last_seen = ?, others_seen = ? "
                         "WHERE name = ?", (seen, seen, name))
    pdb.upsert_interface(conn, device_id=sw, name="Port 1", oper_status="up",
                         admin_status="up")
    conn.execute("UPDATE devices SET last_seen = ?", (at,))
    conn.execute("UPDATE interfaces SET last_seen = ?, others_seen = ? "
                 "WHERE name = 'Port 1'", (at, at))
    conn.execute("INSERT INTO links (a_device, a_interface, b_device, b_interface, "
                 "source, last_seen) VALUES ('fw1', 'ge-0/0/2', 'sw9', 'Port 1', "
                 "'declared', ?)", (at,))
    for source in ("opnsense", "unifi"):
        pdb.record_source_success(conn, source, at - 10, at)
    return "link-down:fw1:ge-0/0/2:sw9:Port 1"


def test_another_sources_lost_port_raises_after_the_hold(conn, monkeypatch):
    at = T0 + DEVICE_STALE_S + LOST_HOLD_POLLS * STEP
    key = _other_ports(conn, at)
    monkeypatch.setattr(pdb, "now", lambda: at)
    assert _keys(conn) == []          # inside the hold
    monkeypatch.setattr(pdb, "now", lambda: at + 1)
    assert _keys(conn) == [key]


def test_another_sources_port_on_a_device_nothing_reports_raises_nothing(
        conn, monkeypatch):
    """Every port of fw1 is stale: its list is held as a whole (its source
    reports nothing of it), and device-down is the alert for that."""
    at = T0 + 86400
    _other_ports(conn, at, fresh=())
    monkeypatch.setattr(pdb, "now", lambda: at)
    assert _keys(conn) == []


def test_another_sources_port_waits_while_a_source_is_stale(conn, monkeypatch):
    """A source whose collection fails can't say what is gone: while one
    is stale, no other source's port is lost."""
    at = T0 + 86400
    key = _other_ports(conn, at)
    monkeypatch.setattr(pdb, "now", lambda: at)
    assert _keys(conn) == [key]
    pdb.record_source_success(conn, "unifi", T0, T0)
    assert _keys(conn) == []


def _unifi_too(conn, clean_env, monkeypatch, *, fresh):
    """sw1, which LibreNMS lists every poll, is a UniFi switch too, under
    UniFi's port names: Port 1 and Port 9, with a declared cable on Port
    9. Both were last seen at T0, but those in `fresh` are seen by UniFi
    at every poll. Returns the last poll's time."""
    _lose(conn, clean_env, monkeypatch, T0 + 3 * STEP, sw1=SHORT)
    sw = conn.execute("SELECT id FROM devices WHERE name = 'sw1'").fetchone()[0]
    for p in ("Port 1", "Port 9"):
        pdb.upsert_interface(conn, device_id=sw, name=p, oper_status="up",
                             admin_status="up")
        conn.execute("UPDATE interfaces SET last_seen = ?, others_seen = ? "
                     "WHERE name = ?", (T0, T0, p))
    conn.execute("INSERT INTO links (a_device, a_interface, b_device, b_interface, "
                 "source, last_seen) VALUES ('sw1', 'Port 9', 'sw2', '1/0/1', "
                 "'declared', ?)", (T0,))
    last = _polls(conn, clean_env, monkeypatch, T0 + 4 * STEP, LOST_AT + STEP,
                  {1: SHORT, 2: ["1/0/1"]}, devices=DEVICES)
    for p in fresh:
        conn.execute("UPDATE interfaces SET last_seen = ?, others_seen = ? "
                     "WHERE name = ?", (last, last, p))
    pdb.record_source_success(conn, "unifi", last - 10, last)
    return last


def test_a_port_two_sources_report_waits_while_the_other_is_stale(
        conn, clean_env, monkeypatch):
    """UniFi still lists sw1's Port 1 but no longer Port 9: Port 9 is lost
    while UniFi is current, and not while UniFi is stale, though LibreNMS
    keeps the device current throughout."""
    last = _unifi_too(conn, clean_env, monkeypatch, fresh=("Port 1",))
    assert normalize.lost_ports(conn) == {("sw1", "Port 9")}
    pdb.record_source_success(conn, "unifi", T0, T0)
    assert normalize.lost_ports(conn) == set()
    assert last


def test_a_switch_the_other_source_stopped_listing_raises_nothing(
        conn, clean_env, monkeypatch):
    """The UniFi controller still answers, but no longer lists sw1 at all
    (forgotten, moved to another site, or the source removed): every
    UniFi-named port of it goes stale together. LibreNMS keeping the
    device current says nothing of UniFi's names, so none is lost."""
    _unifi_too(conn, clean_env, monkeypatch, fresh=())
    assert normalize.lost_ports(conn) == set()
    assert _keys(conn) == []


def test_a_renamed_port_that_keeps_its_ifindex_is_not_lost(conn, clean_env, monkeypatch):
    """A stale row whose interface index a current row of the device
    carries was renamed: the device kept the interface, under another
    name. Without the shared index it is lost."""
    _lose(conn, clean_env, monkeypatch, LOST_AT)
    assert normalize.lost_ports(conn) == {("sw1", SHORT[1])}
    sw = conn.execute("SELECT id FROM devices WHERE name = 'sw1'").fetchone()[0]
    conn.execute("UPDATE interfaces SET ifindex = 7 WHERE name = ?", (SHORT[1],))
    pdb.upsert_interface(conn, device_id=sw, name=LONG[1], source="librenms",
                         librenms_seen=LOST_AT, ifindex=8, oper_status="up")
    assert normalize.lost_ports(conn) == {("sw1", SHORT[1])}
    conn.execute("UPDATE interfaces SET ifindex = 7 WHERE name = ?", (LONG[1],))
    assert normalize.lost_ports(conn) == set()
    assert _keys(conn) == []


# --- port_vouches and its readers ------------------------------------------

@pytest.mark.parametrize("live, oper, stale, vouches", [
    (True, "up", False, True),
    (True, None, False, True),      # a port that reports no status
    (True, "down", False, False),
    (False, "up", False, False),
    (True, "up", True, False),      # #491: a stale port's last "up"
    (True, "down", True, False),
])
def test_port_vouches(live, oper, stale, vouches):
    assert device_view.port_vouches(live, oper, stale=stale) is vouches


def _stale_port(db_path, device, port, *, status="up"):
    c = sqlite3.connect(db_path)
    c.execute("UPDATE interfaces SET last_seen = ?, oper_status = ? WHERE name = ? AND "
              "device_id = (SELECT id FROM devices WHERE name = ?)",
              (pdb.now() - DEVICE_STALE_S - 60, status, port, device))
    c.commit()
    c.close()


def _graph(db_path):
    from patchbay import web
    from patchbay.config import load_settings
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    try:
        return web.build_topology_graph(c, load_settings())
    finally:
        c.close()


@pytest.fixture
def demo(tmp_path, clean_env):
    from patchbay import demo as demo_mod
    path = str(tmp_path / "demo.db")
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    demo_mod.seed(c)
    c.commit()
    c.close()
    clean_env.setenv("PATCHBAY_DB", path)
    return path


def _feeding(db_path) -> tuple[str, tuple[str, str]]:
    """An unmanaged switch of the demo with one known feeding port."""
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    try:
        feeds = normalize.feeding_ports(c)
        shown = {d["name"]: d["status"] for d in device_view.as_shown(
            c, c.execute("SELECT * FROM devices"))}
    finally:
        c.close()
    switch, ports = next((s, p) for s, p in sorted(feeds.items()) if len(p) == 1)
    assert shown[switch] == "up"
    return switch, next(iter(ports))


def test_a_stale_feeding_port_leaves_its_unmanaged_switch_unknown(demo):
    """as_shown: an unmanaged switch whose only feeding port is stale reads
    unknown, as one whose feed is down does, not up on the port's last
    word."""
    switch, (dev, port) = _feeding(demo)
    _stale_port(demo, dev, port)
    c = sqlite3.connect(demo)
    c.row_factory = sqlite3.Row
    shown = {d["name"]: d for d in device_view.as_shown(
        c, c.execute("SELECT * FROM devices WHERE name = ?", (switch,)))}
    c.close()
    assert shown[switch]["status"] == "unknown" and shown[switch]["last_seen"] is None


def _host_edge(graph):
    """A wired host of the map, lit, on one managed switch port, and its
    edge."""
    hosts = {n["name"]: n for n in graph["nodes"] if n.get("role") == "host"
             and n["status"] == "up"}
    edges: dict[str, list] = {}
    for e in graph["links"]:
        if e["target"] in hosts:
            edges.setdefault(e["target"], []).append(e)
    for name, es in sorted(edges.items()):
        if len(es) == 1 and es[0]["a_interface"] not in ("", "?"):
            return hosts[name], es[0]
    raise AssertionError("the demo has no lit wired host on one switch port")


def test_a_host_on_a_stale_port_is_unknown_and_the_map_has_no_rate(demo):
    """The topology (live and in the snapshot): a wired host whose switch
    port is stale isn't lit, and the port's edge end has no status, no
    down chip, and no utilization."""
    host, edge = _host_edge(_graph(demo))
    _stale_port(demo, edge["source"], edge["a_interface"])
    graph = _graph(demo)
    after = {n["name"]: n for n in graph["nodes"]}[host["name"]]
    assert after["status"] == "unknown"
    [e] = [x for x in graph["links"] if x["source"] == edge["source"]
           and x["a_interface"] == edge["a_interface"] and x["target"] == host["name"]]
    assert e["a_port_status"] is None and not e["down"]


def test_a_stale_cable_port_has_no_rate_or_down_chip_on_the_map(demo):
    graph = _graph(demo)
    e = next(e for e in graph["links"] if e["util"] and e["evidence"] in ("lldp", "unifi")
             and e["a_interface"] not in ("", "?"))
    a, b = (e["source"], e["a_interface"]), (e["target"], e["b_interface"])
    for dev, port in (a, b):
        _stale_port(demo, dev, port, status="down")
    after = next(x for x in _graph(demo)["links"] if (x["source"], x["a_interface"]) == a
                 and (x["target"], x["b_interface"]) == b)
    assert after["util"] is None
    assert not after["down"]
    assert after["a_port_status"] is None and after["b_port_status"] is None


# --- the snapshot ----------------------------------------------------------

def test_snapshot_marks_a_stale_port_not_seen(clean_env, tmp_path):
    """The snapshot's port table: a stale port reads not seen, as on the
    device page, and doesn't join a run of idle ports."""
    from tests.test_snapshot_ports import _labels_in, _row, _section, _snapshot
    t = _snapshot(clean_env, tmp_path,
                  ("UPDATE interfaces SET last_seen = ? WHERE name = '1/0/3'",
                   (pdb.now() - DEVICE_STALE_S - 60,)))
    sw1 = _section(t, "sw1")
    assert _labels_in(sw1)[:4] == ["1/0/1", "1/0/2", "1/0/3", "1/0/4–1/0/11 (8)"]
    row = _row(sw1, "1/0/3")
    assert '<span class="dot stale"></span>' in row and "not seen" in row
    assert sw1.count('<span class="dot stale"></span>') == 1


def test_snapshot_port_rows_mark_stale_ports():
    from patchbay.snapshot import port_rows
    now = pdb.now()
    ports = [{"name": f"1/0/{n}", "oper_status": "down", "admin_status": "up",
              "speed_bps": None, "description": None, "mac": None,
              "last_seen": now - (DEVICE_STALE_S + 60 if n == 2 else 0)}
             for n in range(1, 6)]
    rows = port_rows(ports, {}, {}, {}, set())
    assert [(r["label"], r["stale"]) for r in rows] == [
        ("1/0/1", False), ("1/0/2", True), ("1/0/3–1/0/5 (3)", False)]


def test_the_hold_list_state_is_what_lost_ports_reads(conn, clean_env, monkeypatch):
    """lost_ports reads #485's record of the latest collection: without
    one, as before the first collection on this version, nothing of
    LibreNMS's is lost."""
    _lose(conn, clean_env, monkeypatch, LOST_AT)
    assert normalize.lost_ports(conn) == {("sw1", SHORT[1])}
    from patchbay.collectors.librenms import UNPOLLED_STATE_KEY
    pdb.set_state(conn, UNPOLLED_STATE_KEY, json.dumps("garbage"))
    assert normalize.lost_ports(conn) == set()


def test_unseen_ports_looks_up_only_the_ends_it_is_given(conn):
    now = 1_800_000_000.0
    for name, seen in (("old", now - DEVICE_STALE_S - 1), ("fresh", now)):
        did = pdb.upsert_device(conn, name="sw1", source="t", role="switch",
                                status="up")
        pdb.upsert_interface(conn, device_id=did, name=name)
        conn.execute("UPDATE interfaces SET last_seen = ? WHERE name = ?", (seen, name))
    conn.commit()
    ends = {("sw1", "old"), ("sw1", "fresh"), ("sw1", "none"), ("sw9", "old")}
    assert known_cables.unseen_ports(conn, now, ends) == {("sw1", "old")}
    # a stale port that is no cable end isn't scanned for
    assert known_cables.unseen_ports(conn, now, {("sw1", "fresh")}) == set()


def test_learned_vlan_of_a_vm_adapter_counts_when_its_down_status_is_stale(conn):
    """A stale adapter's last 'down' is no reason to skip its learned VLAN (#491)."""
    did = pdb.upsert_device(conn, name="vm1", source="t", role="vm", status="up")
    pdb.upsert_interface(conn, device_id=did, name="Network adapter 1",
                         mac="02:00:00:00:00:77", oper_status="down")
    sw = pdb.upsert_device(conn, name="sw1", source="t", role="switch", status="up")
    conn.execute("INSERT INTO fdb (device, interface, mac, source, vlan) "
                 "VALUES ('sw1', '1/0/1', '02:00:00:00:00:77', 't', 20)")
    conn.commit()

    def view():
        vnics = conn.execute("SELECT * FROM interfaces WHERE name LIKE 'Network adapter%'").fetchall()
        pv: dict = {}
        device_view.vnic_vlan_views(conn, vnics, pv)
        return pv

    assert view() == {}                       # reads down now: nothing learned
    conn.execute("UPDATE interfaces SET last_seen = last_seen - ?", (DEVICE_STALE_S + 60,))
    assert view()["Network adapter 1"]["untagged"] == [20]
