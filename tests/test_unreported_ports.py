"""Ports LibreNMS stops listing (#485): a device whose port names changed,
even for a few polls, kept both sets for good. A row only LibreNMS has
reported leaves once one unlisted run, the collections of its device in a
row that left it out, lasted a day and 288 polls. Time that no collection
saw counts for nothing: a gap, a held device, or a clock that jumped
restarts the run. An end of a cable that link-down watches stays. Until a
row leaves, the page and MCP mark it as not seen recently."""

import sqlite3
from datetime import datetime, timezone

import httpx
import pytest

from patchbay import attention, known_cables
from patchbay import db as pdb
from patchbay import normalize
from patchbay.collectors.librenms import UNPOLLED_STATE_KEY
from patchbay.normalize import UNREPORTED_PORT_GRACE as GRACE
from patchbay.normalize import UNREPORTED_PORT_POLLS as POLLS
from tests.test_collectors import (_lnms_collect, _lnms_dev, _lnms_empty, _lnms_port,
                                   _lnms_routes)

T0 = 1_800_000_000.0
STEP = 300   # the default poll interval
SHORT = ["ethernet1/1/1", "ethernet1/1/2"]
LONG = ["GigabitEthernet1/1/1", "GigabitEthernet1/1/2"]


def _poll(conn, clean_env, monkeypatch, at, ports, devices=((1, "sw1"),), *,
          declared=(), links=(), normalizes=1):
    """One LibreNMS collection and its normalize at `at`. `ports` maps a
    LibreNMS device id to its ports, [] for an answer that lists none, or
    an exception to raise or a (status, body) to answer; a bare list is
    device 1's. A port is a name, up, or (name, oper status). A device is
    (id, name), or (id, name, fields of its listing). `declared` is the
    declared cables normalize gets, `links` LibreNMS's LLDP rows."""
    if not isinstance(ports, dict):
        ports = {1: ports}
    monkeypatch.setattr(pdb, "now", lambda: at)
    routes = _lnms_routes([d[:2] for d in devices], {}, links=links)
    routes["devices"] = (200, {"status": "ok", "devices": [
        {**_lnms_dev(*d[:2]), **(d[2] if len(d) > 2 else {})} for d in devices]})
    for dev_id, names in ports.items():
        if isinstance(names, (Exception, tuple)):
            routes[f"devices/{dev_id}/ports"] = names
        elif names:
            routes[f"devices/{dev_id}/ports"] = (200, {"status": "ok", "ports": [
                _lnms_port(dev_id * 100 + k, *((n,) if isinstance(n, str) else n))
                for k, n in enumerate(names)]})
        else:
            routes[f"devices/{dev_id}/ports"] = _lnms_empty("No ports found")
    summary = _lnms_collect(conn, clean_env, monkeypatch, routes)
    for _ in range(normalizes):
        normalize.normalize(conn, declared_links=list(declared))
    return summary


def _polls(conn, clean_env, monkeypatch, start, end, ports, step=STEP, **kw) -> float:
    """A collection and its normalize every `step` from `start` to `end`,
    both included. Returns the time of the last."""
    at = start
    while at <= end:
        _poll(conn, clean_env, monkeypatch, at, ports, **kw)
        at += step
    return at - step


def _ports(conn, device="sw1") -> set[str]:
    return {r[0] for r in conn.execute(
        "SELECT i.name FROM interfaces i JOIN devices d ON d.id = i.device_id "
        "WHERE d.name = ?", (device,))}


def _run(conn, port, device="sw1") -> tuple:
    """A port's unlisted run: its first and latest collection, and polls."""
    return tuple(conn.execute(
        "SELECT unlisted_since, unlisted_at, unlisted_polls FROM interfaces i "
        "JOIN devices d ON d.id = i.device_id WHERE d.name = ? AND i.name = ?",
        (device, port)).fetchone())


# the first collection that left the long names out (see _renamed)
UNLISTED = T0 + 3600 + STEP


def _renamed(conn, clean_env, monkeypatch):
    """sw1 reports its short names, then the long ones for an hour, and the
    short ones again from UNLISTED on."""
    _poll(conn, clean_env, monkeypatch, T0, SHORT)
    _polls(conn, clean_env, monkeypatch, T0 + STEP, T0 + 3600, LONG)
    _poll(conn, clean_env, monkeypatch, UNLISTED, SHORT)


def test_a_renamed_port_set_leaves_after_a_day_of_polls(conn, clean_env, monkeypatch):
    _renamed(conn, clean_env, monkeypatch)
    assert _ports(conn) == {*SHORT, *LONG}
    # the short names' own hour without a listing ended when they came back
    assert _run(conn, SHORT[0]) == (None, None, None)
    # a day after the first collection without them, less a poll: they stay
    last = _polls(conn, clean_env, monkeypatch, UNLISTED + STEP, UNLISTED + GRACE - STEP,
                  SHORT)
    assert _ports(conn) == {*SHORT, *LONG}
    assert _run(conn, LONG[0]) == (UNLISTED, last, POLLS)
    # the next one drops them, and only them
    _poll(conn, clean_env, monkeypatch, UNLISTED + GRACE, SHORT)
    assert _ports(conn) == set(SHORT)


def test_the_summary_counts_the_dropped_ports(conn, clean_env, monkeypatch):
    _renamed(conn, clean_env, monkeypatch)
    _polls(conn, clean_env, monkeypatch, UNLISTED + STEP, UNLISTED + GRACE - STEP, SHORT)
    monkeypatch.setattr(pdb, "now", lambda: UNLISTED + GRACE)
    routes = _lnms_routes([(1, "sw1")], {1: [_lnms_port(100 + k, n)
                                             for k, n in enumerate(SHORT)]})
    _lnms_collect(conn, clean_env, monkeypatch, routes)
    assert "2 unlisted ports dropped" in normalize.normalize(conn)


def test_each_collection_counts_once(conn, clean_env, monkeypatch):
    """normalize runs after every source, and once more at the end of the
    cycle: each reads the same latest collection, which counts once."""
    _poll(conn, clean_env, monkeypatch, T0, SHORT)
    last = _polls(conn, clean_env, monkeypatch, T0 + STEP, T0 + 10 * STEP, SHORT[:1],
                  normalizes=3)
    assert _run(conn, SHORT[1]) == (T0 + STEP, last, 10)


def test_time_alone_drops_nothing(conn, clean_env, monkeypatch):
    """LibreNMS down for three days: nothing was collected without the
    ports, so nothing is known to be gone. A normalize after another
    source's poll, days later, drops nothing."""
    _renamed(conn, clean_env, monkeypatch)
    monkeypatch.setattr(pdb, "now", lambda: T0 + 3 * GRACE)
    normalize.normalize(conn)
    assert _ports(conn) == {*SHORT, *LONG}


def test_a_spell_across_an_outage_drops_nothing(conn, clean_env, monkeypatch):
    """The switch flips to its other names 5 minutes before patchbay stops
    for 25 hours. The first collection after the restart still lists the
    other names: the outage saw nothing, so the run starts over there."""
    _poll(conn, clean_env, monkeypatch, T0, SHORT)
    _poll(conn, clean_env, monkeypatch, T0 + STEP, LONG)   # the spell starts
    back = T0 + STEP + GRACE + 3600
    _poll(conn, clean_env, monkeypatch, back, LONG)
    assert set(SHORT) <= _ports(conn)
    assert _run(conn, SHORT[0]) == (back, back, 1)
    # ...and a day of polls from there, if the spell lasts it
    _polls(conn, clean_env, monkeypatch, back + STEP, back + GRACE - STEP, LONG)
    assert set(SHORT) <= _ports(conn)
    _poll(conn, clean_env, monkeypatch, back + GRACE, LONG)
    assert _ports(conn) == set(LONG)


@pytest.mark.parametrize("gap, restarts", [(3600 + STEP, True), (3600, False)])
def test_a_gap_over_an_hour_restarts_the_run(conn, clean_env, monkeypatch, gap, restarts):
    _poll(conn, clean_env, monkeypatch, T0, SHORT)
    last = _polls(conn, clean_env, monkeypatch, T0 + STEP, T0 + 20 * 3600, SHORT[:1])
    _poll(conn, clean_env, monkeypatch, last + gap, SHORT[:1])
    assert _run(conn, SHORT[1]) == ((last + gap, last + gap, 1) if restarts
                                    else (T0 + STEP, last + gap, 20 * 12 + 1))


def test_a_slow_poll_interval_widens_the_gap(conn, clean_env, monkeypatch):
    """Polled every 2 hours, two polls 2 hours apart saw the port missing
    all along: the bound is two intervals when that is over an hour."""
    clean_env.setenv("PATCHBAY_POLL_INTERVAL", "7200")
    _poll(conn, clean_env, monkeypatch, T0, SHORT)
    _polls(conn, clean_env, monkeypatch, T0 + 7200, T0 + 5 * 7200, SHORT[:1], step=7200)
    assert _run(conn, SHORT[1]) == (T0 + 7200, T0 + 5 * 7200, 5)
    _poll(conn, clean_env, monkeypatch, T0 + 5 * 7200 + 4 * 3600 + 1, SHORT[:1])
    assert _run(conn, SHORT[1])[2] == 1


@pytest.mark.parametrize("jump", [2 * GRACE, -GRACE / 2, -STEP])
def test_a_clock_jump_drops_nothing(conn, clean_env, monkeypatch, jump):
    """A poll short of the drop, the clock jumps two days ahead, or back:
    the run starts over at the next collection."""
    _poll(conn, clean_env, monkeypatch, T0, SHORT)
    last = _polls(conn, clean_env, monkeypatch, T0 + STEP, T0 + GRACE, SHORT[:1])
    assert _run(conn, SHORT[1])[2] == POLLS
    jumped = last + jump
    _polls(conn, clean_env, monkeypatch, jumped, jumped + 3600, SHORT[:1])
    assert SHORT[1] in _ports(conn)
    assert _run(conn, SHORT[1])[0] == jumped


def test_a_clock_that_runs_fast_still_needs_the_polls(conn, clean_env, monkeypatch):
    """Polls 50 minutes apart by the clock, each step under the gap bound:
    the day passes in 30 polls, but the port stays until the 288th."""
    _poll(conn, clean_env, monkeypatch, T0, SHORT)
    step = 50 * 60
    start = T0 + step
    _polls(conn, clean_env, monkeypatch, start, start + 30 * step, SHORT[:1], step=step)
    assert SHORT[1] in _ports(conn)
    _polls(conn, clean_env, monkeypatch, start + 31 * step, start + (POLLS - 2) * step,
           SHORT[:1], step=step)
    assert SHORT[1] in _ports(conn)
    _poll(conn, clean_env, monkeypatch, start + (POLLS - 1) * step, SHORT[:1])
    assert SHORT[1] not in _ports(conn)


@pytest.mark.parametrize("answer", [
    httpx.ReadTimeout("timed out"),
    (500, {"status": "error", "message": "boom"}),
    [],
])
def test_a_held_device_restarts_the_run(conn, clean_env, monkeypatch, answer):
    """sw1 leaves a port out once, then its ports request fails, or lists
    none, for two days while sw2 answers: sw1 keeps every port it had.
    Its first good listing after that, still without the port, starts the
    run over instead of dropping the port."""
    devices = ((1, "sw1"), (2, "sw2"))
    _poll(conn, clean_env, monkeypatch, T0, {1: SHORT, 2: ["1/0/1"]}, devices=devices)
    _poll(conn, clean_env, monkeypatch, T0 + STEP, {1: SHORT[:1], 2: ["1/0/1"]},
          devices=devices)
    assert _run(conn, SHORT[1]) == (T0 + STEP, T0 + STEP, 1)
    last = _polls(conn, clean_env, monkeypatch, T0 + 2 * STEP, T0 + 2 * GRACE,
                  {1: answer, 2: ["1/0/1"]}, devices=devices)
    assert _ports(conn) == set(SHORT)
    assert _run(conn, SHORT[1]) == (None, None, None)
    assert _ports(conn, "sw2") == {"1/0/1"}
    _poll(conn, clean_env, monkeypatch, last + STEP, {1: SHORT[:1], 2: ["1/0/1"]},
          devices=devices)
    assert _ports(conn) == set(SHORT)
    assert _run(conn, SHORT[1]) == (last + STEP, last + STEP, 1)


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000Z")


@pytest.mark.parametrize("listing", [
    {"status": 0},   # down
    {"disabled": 1},
    {"last_polled": _iso(T0)},   # LibreNMS's poller stopped
    {"last_polled": "2027-01-01 00:00:00"},   # ...an older one's, with no zone
])
def test_a_device_librenms_isnt_polling_restarts_the_run(conn, clean_env, monkeypatch,
                                                        listing):
    """LibreNMS doesn't poll a device it reports down or disabled, nor any
    once its poller stops, and keeps listing the ports it last read: two
    days of that see nothing new."""
    _poll(conn, clean_env, monkeypatch, T0, SHORT)
    _poll(conn, clean_env, monkeypatch, T0 + STEP, SHORT[:1])
    last = _polls(conn, clean_env, monkeypatch, T0 + 2 * STEP, T0 + 2 * GRACE, SHORT[:1],
                  devices=((1, "sw1", listing),))
    assert _ports(conn) == set(SHORT)
    assert _run(conn, SHORT[1]) == (None, None, None)
    _poll(conn, clean_env, monkeypatch, last + STEP, SHORT[:1],
          devices=((1, "sw1", {"last_polled": _iso(last)}),))
    assert _run(conn, SHORT[1]) == (last + STEP, last + STEP, 1)


def test_a_device_librenms_polled_within_the_bound_counts(conn, clean_env, monkeypatch):
    _poll(conn, clean_env, monkeypatch, T0, SHORT)
    _polls(conn, clean_env, monkeypatch, T0 + STEP, T0 + 3 * STEP, SHORT[:1],
           devices=((1, "sw1", {"last_polled": _iso(T0 - 2000)}),))
    assert _run(conn, SHORT[1]) == (T0 + STEP, T0 + 3 * STEP, 3)


def test_a_last_polled_without_a_zone_holds_once_it_stays_put(conn, clean_env,
                                                               monkeypatch):
    """An older LibreNMS's last_polled has no zone, so its age can't be
    read: one that changes from poll to poll counts, and one that stays
    the same for over an hour holds the device."""
    def polled(at):
        return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    _poll(conn, clean_env, monkeypatch, T0, SHORT)
    at = T0 + STEP
    while at <= T0 + 3600:
        _poll(conn, clean_env, monkeypatch, at, SHORT[:1],
              devices=((1, "sw1", {"last_polled": polled(at - 60)}),))
        at += STEP
    assert _run(conn, SHORT[1]) == (T0 + STEP, T0 + 3600, 12)
    frozen = {"last_polled": polled(T0 + 3600 - 60)}
    _polls(conn, clean_env, monkeypatch, T0 + 3600 + STEP, T0 + 7200, SHORT[:1],
           devices=((1, "sw1", frozen),))
    assert _run(conn, SHORT[1])[2] == 24   # an hour of the same value counts
    _poll(conn, clean_env, monkeypatch, T0 + 7200 + STEP, SHORT[:1],
          devices=((1, "sw1", frozen),))
    assert _run(conn, SHORT[1]) == (None, None, None)


def test_a_failed_listing_holds_a_device_another_entry_refreshes(
        conn, clean_env, monkeypatch):
    """Two LibreNMS entries fold into one device. The one whose ports
    request fails keeps its ports, even though the other entry's
    successful collections refresh the device."""
    devices = ((1, "sw1"), (2, "sw1.example.net"))
    _poll(conn, clean_env, monkeypatch, T0, {1: ["1/0/1"], 2: ["1/0/2"]}, devices=devices)
    assert _ports(conn) == {"1/0/1", "1/0/2"}
    last = _polls(conn, clean_env, monkeypatch, T0 + STEP, T0 + 2 * GRACE,
                  {1: ["1/0/1"], 2: httpx.ReadTimeout("timed out")}, devices=devices)
    assert _ports(conn) == {"1/0/1", "1/0/2"}
    # once it answers without the port, the port's run starts
    start = last + STEP
    _polls(conn, clean_env, monkeypatch, start, start + GRACE - STEP,
           {1: ["1/0/1"], 2: ["1/0/3"]}, devices=devices)
    assert _ports(conn) == {"1/0/1", "1/0/2", "1/0/3"}
    _poll(conn, clean_env, monkeypatch, start + GRACE, {1: ["1/0/1"], 2: ["1/0/3"]},
          devices=devices)
    assert _ports(conn) == {"1/0/1", "1/0/3"}


@pytest.mark.parametrize("first", [SHORT[:1], LONG])
def test_the_first_poll_after_an_outage_drops_nothing(conn, clean_env, monkeypatch,
                                                      first):
    """Three days without a collection, then one that lists part of the
    ports, or the switch's other names: the run starts there, and the next
    collection that lists them again ends it."""
    _poll(conn, clean_env, monkeypatch, T0, SHORT)
    _poll(conn, clean_env, monkeypatch, T0 + 3 * GRACE, first)
    assert _ports(conn) == {*SHORT, *first}
    _poll(conn, clean_env, monkeypatch, T0 + 3 * GRACE + STEP, SHORT)
    _poll(conn, clean_env, monkeypatch, T0 + 6 * GRACE, SHORT)
    assert _ports(conn) >= set(SHORT)


def test_a_device_that_renames_every_poll_still_drops_its_old_ports(
        conn, clean_env, monkeypatch):
    """LibreNMS names the switch by its FQDN, which normalize folds into
    the short name each poll: the fresh rows land on a new device row and
    meet the old ones only in the merge, which ends the run of a port that
    the fresh row lists."""
    devices = ((1, "SW1.example.net"),)
    _poll(conn, clean_env, monkeypatch, T0, LONG, devices=devices)
    _polls(conn, clean_env, monkeypatch, T0 + STEP, T0 + 12 * STEP, SHORT, devices=devices)
    assert _run(conn, LONG[0]) == (T0 + STEP, T0 + 12 * STEP, 12)
    start = T0 + 13 * STEP
    _poll(conn, clean_env, monkeypatch, start, [*SHORT, LONG[0]], devices=devices)
    assert _run(conn, LONG[0]) == (None, None, None)
    assert _ports(conn) == {*SHORT, *LONG}
    _polls(conn, clean_env, monkeypatch, start + STEP, start + GRACE + STEP, SHORT,
           devices=devices)
    assert _ports(conn) == set(SHORT)


def test_another_sources_ports_stay(conn, clean_env, monkeypatch):
    """A port another collector wrote, alone or beside LibreNMS, is never
    LibreNMS's to drop, however long nobody reports it."""
    _poll(conn, clean_env, monkeypatch, T0, SHORT + ["igc0"])
    dev_id = conn.execute("SELECT id FROM devices WHERE name = 'sw1'").fetchone()[0]
    # a firewall collector reports igc0 too, and vmk0 only it knows
    pdb.upsert_interface(conn, device_id=dev_id, name="igc0", ip="192.0.2.1")
    pdb.upsert_interface(conn, device_id=dev_id, name="vmk0", mac="02:00:00:00:00:01")
    _polls(conn, clean_env, monkeypatch, T0 + STEP, T0 + 2 * GRACE, SHORT)
    assert _ports(conn) == {*SHORT, "igc0", "vmk0"}
    assert _run(conn, "igc0") == (None, None, None)


def test_a_merge_keeps_who_reported_each_port(conn, clean_env, monkeypatch):
    """A port both a duplicate row and the device row hold folds with the
    latest of each sighting: one other source's report keeps it."""
    monkeypatch.setattr(pdb, "now", lambda: T0)
    a = pdb.upsert_device(conn, name="sw1", source="librenms")
    pdb.upsert_interface(conn, device_id=a, name="1/0/1", source="librenms")
    monkeypatch.setattr(pdb, "now", lambda: T0 + 60)
    b = pdb.upsert_device(conn, name="SW1.example.net", source="unifi")
    pdb.upsert_interface(conn, device_id=b, name="1/0/1")
    normalize.normalize(conn)
    row = conn.execute("SELECT librenms_seen, others_seen FROM interfaces").fetchone()
    assert tuple(row) == (T0, T0 + 60)


@pytest.mark.parametrize("dup_seen, dup_run, kept", [
    # the duplicate's listing is newer: its run (none) stands
    (T0 + 60, (None, None, None), (None, None, None)),
    # an older one: the device row's run stands
    (T0 - 60, (T0 - 600, T0 - 60, 2), (T0 - 300, T0, 3)),
    # the same collection wrote both: the shorter run stands
    (T0, (T0, T0, 1), (T0, T0, 1)),
])
def test_a_merge_keeps_the_run_of_the_latest_listing(conn, clean_env, monkeypatch,
                                                     dup_seen, dup_run, kept):
    a = pdb.upsert_device(conn, name="sw1", source="librenms")
    b = pdb.upsert_device(conn, name="SW1.example.net", source="librenms")
    for dev, seen, run in ((a, T0, (T0 - 300, T0, 3)), (b, dup_seen, dup_run)):
        pdb.upsert_interface(conn, device_id=dev, name="1/0/1", source="librenms",
                             librenms_seen=seen)
        conn.execute("UPDATE interfaces SET unlisted_since = ?, unlisted_at = ?, "
                     "unlisted_polls = ? WHERE device_id = ?", (*run, dev))
    normalize.normalize(conn)
    assert _run(conn, "1/0/1") == kept


def _down_cable(conn, clean_env, monkeypatch, declared=(), links=()):
    """sw1's second port is down at T0, then LibreNMS stops listing it (a
    dead stack member) for two days. Returns the last poll's time."""
    down = [SHORT[0], (SHORT[1], "down")]
    _poll(conn, clean_env, monkeypatch, T0, down, devices=((1, "sw1"), (2, "sw2")),
          declared=declared, links=links)
    return _polls(conn, clean_env, monkeypatch, T0 + STEP, T0 + 2 * GRACE,
                  {1: SHORT[:1], 2: ["1/0/1"]}, devices=((1, "sw1"), (2, "sw2")),
                  declared=declared)


def test_a_declared_cable_keeps_its_end_and_its_alert(conn, clean_env, monkeypatch):
    """A declared cable to a port that the device lost is still down: its
    row stays, and link-down with it. Once the declaration goes, so does
    the row."""
    cable = ("sw1", SHORT[1], "srv1", "eth0")
    last = _down_cable(conn, clean_env, monkeypatch, declared=[cable])
    assert SHORT[1] in _ports(conn)
    assert _run(conn, SHORT[1])[2] > POLLS
    assert [i["key"] for i in attention._link_down(conn, None, [])] == [
        "link-down:srv1:eth0:sw1:" + SHORT[1]]
    # the down end keeps the stated cable's last_up where it was
    assert conn.execute("SELECT last_up FROM known_cables").fetchone()[0] is None
    _poll(conn, clean_env, monkeypatch, last + STEP, {1: SHORT[:1], 2: ["1/0/1"]},
          devices=((1, "sw1"), (2, "sw2")))
    assert SHORT[1] not in _ports(conn)


def test_a_known_cable_keeps_its_end_and_its_alert(conn, clean_env, monkeypatch):
    """LLDP saw the cable between two switches. When the port's member
    dies, LibreNMS stops listing the port and the LLDP row: the row
    expires, but the known cable (#79) still alerts, and keeps the port's
    row, whose last status is down, so its last_up stays put."""
    lldp = [{"local_device_id": 1, "local_port_id": 101, "remote_hostname": "sw2",
             "remote_port": "1/0/1"}]
    _down_cable(conn, clean_env, monkeypatch, links=lldp)
    assert not conn.execute("SELECT 1 FROM links WHERE source = 'lldp'").fetchone()
    assert SHORT[1] in _ports(conn)
    assert [i["key"] for i in attention._link_down(conn, None, [])] == [
        f"link-down:sw1:{SHORT[1]}:sw2:1/0/1"]
    assert conn.execute("SELECT last_up FROM known_cables").fetchone()[0] is None


def test_a_retired_known_cable_lets_its_end_go(conn, clean_env, monkeypatch):
    """Once the operator retires the known cable, link-down no longer
    watches it, and the lost port's row goes at the next collection."""
    lldp = [{"local_device_id": 1, "local_port_id": 101, "remote_hostname": "sw2",
             "remote_port": "1/0/1"}]
    last = _down_cable(conn, clean_env, monkeypatch, links=lldp)
    assert SHORT[1] in _ports(conn)
    assert known_cables.retire(conn, known_cables.ends_of("sw1", SHORT[1], "sw2", "1/0/1"),
                               last)
    _poll(conn, clean_env, monkeypatch, last + STEP, {1: SHORT[:1], 2: ["1/0/1"]},
          devices=((1, "sw1"), (2, "sw2")))
    assert SHORT[1] not in _ports(conn)


def test_per_port_data_survives_the_drop(conn, clean_env, monkeypatch):
    """Everything else about a port is keyed by (device, name), not by the
    interfaces row: the drop leaves it to its own clock."""
    _renamed(conn, clean_env, monkeypatch)
    old, kept = LONG[0], SHORT[0]
    for iface in (old, kept):
        conn.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                     "VALUES ('sw1', ?, 20, 0, 'oxidized')", (iface,))
        conn.execute("INSERT INTO port_roles (device, interface, role, source) "
                     "VALUES ('sw1', ?, 'monitor-dst', 'oxidized')", (iface,))
        pdb.record_rates(conn, "sw1", iface, in_bps=1000, out_bps=2000)
    before = dict(conn.execute(
        "SELECT * FROM interfaces WHERE name = ?", (kept,)).fetchone())
    _polls(conn, clean_env, monkeypatch, UNLISTED + STEP, UNLISTED + GRACE, SHORT)
    assert old not in _ports(conn)
    for table in ("port_vlans", "port_roles", "rate_history"):
        assert {r[0] for r in conn.execute(
            f"SELECT interface FROM {table} WHERE device = 'sw1'")} == {old, kept}, table
    after = dict(conn.execute("SELECT * FROM interfaces WHERE name = ?", (kept,)).fetchone())
    assert after["id"] == before["id"]


def test_an_unreadable_hold_list_drops_nothing(conn, clean_env, monkeypatch):
    """Without knowing which devices the last collection missed, the drop
    can't tell a held device from the rest: it drops nothing."""
    _renamed(conn, clean_env, monkeypatch)
    _polls(conn, clean_env, monkeypatch, UNLISTED + STEP, UNLISTED + GRACE - STEP, SHORT)
    monkeypatch.setattr(pdb, "now", lambda: UNLISTED + GRACE)
    _lnms_collect(conn, clean_env, monkeypatch, _lnms_routes(
        [(1, "sw1")], {1: [_lnms_port(100 + k, n) for k, n in enumerate(SHORT)]}))
    held = pdb.get_state(conn, UNPOLLED_STATE_KEY)
    pdb.set_state(conn, UNPOLLED_STATE_KEY, "not json")
    normalize.normalize(conn)
    assert _ports(conn) == {*SHORT, *LONG}
    pdb.set_state(conn, UNPOLLED_STATE_KEY, held)
    normalize.normalize(conn)
    assert _ports(conn) == set(SHORT)


def _old_database(path):
    """A database from before #485: none of its columns, no backfill mark."""
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    pdb.init(c)
    for col in pdb.REPORTER_COLUMNS:
        c.execute(f"ALTER TABLE interfaces DROP COLUMN {col}")
    c.execute("DELETE FROM app_state WHERE key = ?", (pdb.REPORTERS_BACKFILLED,))
    c.commit()
    return c


def _who(c) -> dict:
    return {r["name"]: (r["librenms_seen"], r["others_seen"]) for r in c.execute(
        "SELECT name, librenms_seen, others_seen FROM interfaces")}


def test_upgrade_marks_existing_rows_by_who_wrote_them(tmp_path):
    """A database from before #485 has no record of who wrote a port: one
    with an ifindex was LibreNMS's, one without, or with an address,
    another source's too."""
    c = _old_database(tmp_path / "old.db")
    dev = pdb.upsert_device(c, name="sw1", source="librenms")
    for name, ifindex, ip in (("1/0/1", 1, None), ("vmnic0", None, None),
                              ("igc0", 3, "192.0.2.1")):
        c.execute("INSERT INTO interfaces (device_id, name, ifindex, ip, last_seen) "
                  "VALUES (?, ?, ?, ?, ?)", (dev, name, ifindex, ip, T0))
    c.commit()
    pdb.init(c)
    assert _who(c) == {"1/0/1": (T0, None), "vmnic0": (None, T0), "igc0": (T0, T0)}
    assert pdb.get_state(c, pdb.REPORTERS_BACKFILLED)
    c.close()


def test_a_stopped_upgrade_finishes_at_the_next_start(tmp_path, monkeypatch):
    """The columns, the backfill, and its mark land together: a start that
    stops before the commit leaves none of them, and the next one does it
    all. A database with the columns and no mark gets the backfill, which
    marks only the rows that neither column marks."""
    c = _old_database(tmp_path / "old.db")
    dev = pdb.upsert_device(c, name="sw1", source="librenms")
    c.execute("INSERT INTO interfaces (device_id, name, ifindex, last_seen) "
              "VALUES (?, '1/0/1', 1, ?)", (dev, T0))
    c.commit()

    def stop(*a, **k):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(pdb, "set_state", stop)
        with pytest.raises(KeyboardInterrupt):
            pdb.init(c)
    c.close()
    c = sqlite3.connect(tmp_path / "old.db")
    c.row_factory = sqlite3.Row
    cols = {r[1] for r in c.execute("PRAGMA table_info(interfaces)")}
    assert not cols & set(pdb.REPORTER_COLUMNS)
    pdb.init(c)
    assert _who(c) == {"1/0/1": (T0, None)}
    # the columns without the mark: the backfill runs, and leaves a row
    # that a source already marked as it is
    c.execute("DELETE FROM app_state WHERE key = ?", (pdb.REPORTERS_BACKFILLED,))
    c.execute("INSERT INTO interfaces (device_id, name, last_seen) "
              "VALUES (?, 'vmnic0', ?)", (dev, T0 + 60))
    c.execute("UPDATE interfaces SET librenms_seen = ? WHERE name = '1/0/1'", (T0 + 5,))
    c.commit()
    pdb.init(c)
    assert _who(c) == {"1/0/1": (T0 + 5, None), "vmnic0": (None, T0 + 60)}
    assert pdb.get_state(c, pdb.REPORTERS_BACKFILLED)
    c.close()


def test_upgrade_drops_the_ports_already_doubled(tmp_path, clean_env, monkeypatch):
    """The ports a device stopped reporting before the upgrade go a day of
    polls after the first LibreNMS collection after it, not with it."""
    c = _old_database(tmp_path / "old.db")
    dev = pdb.upsert_device(c, name="sw1", source="librenms")
    for k, name in enumerate(LONG):
        c.execute("INSERT INTO interfaces (device_id, name, ifindex, last_seen) "
                  "VALUES (?, ?, ?, ?)", (dev, name, k + 1, T0))
    for k, name in enumerate(SHORT):
        c.execute("INSERT INTO interfaces (device_id, name, ifindex, last_seen) "
                  "VALUES (?, ?, ?, ?)", (dev, name, k + 1, T0 + 2 * GRACE))
    c.commit()
    pdb.init(c)
    after = T0 + 2 * GRACE + STEP
    _poll(c, clean_env, monkeypatch, after, SHORT)
    assert _ports(c) == {*SHORT, *LONG}
    _polls(c, clean_env, monkeypatch, after + STEP, after + GRACE - STEP, SHORT)
    assert _ports(c) == {*SHORT, *LONG}
    _poll(c, clean_env, monkeypatch, after + GRACE, SHORT)
    assert _ports(c) == set(SHORT)
    c.close()


def test_only_a_collection_starts_the_run_after_an_upgrade(
        tmp_path, clean_env, monkeypatch):
    """The backfill dates each row by its own last_seen, a little apart
    within one poll: a normalize before the first LibreNMS collection
    after the upgrade must not read that as ports left out. Three days
    later, a first collection that lists one port drops none."""
    c = _old_database(tmp_path / "old.db")
    dev = pdb.upsert_device(c, name="sw1", source="librenms")
    names = ["ethernet1/1/1", "ethernet1/1/2", "ethernet1/1/3"]
    for k, name in enumerate(names):
        c.execute("INSERT INTO interfaces (device_id, name, ifindex, last_seen) "
                  "VALUES (?, ?, ?, ?)", (dev, name, k + 1, T0 + k))
    c.commit()
    pdb.init(c)
    monkeypatch.setattr(pdb, "now", lambda: T0 + 600)
    normalize.normalize(c)   # another source's poll
    _poll(c, clean_env, monkeypatch, T0 + 3 * GRACE, names[2:])
    assert _ports(c) == set(names)
    assert _run(c, names[0]) == (T0 + 3 * GRACE, T0 + 3 * GRACE, 1)
    c.close()
