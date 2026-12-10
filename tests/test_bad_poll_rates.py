"""Impossible rates from a bad poll (#302): a switch that answers one
LibreNMS poll with part of its interface data reads ifSpeed 4294967295 on
every port, and the next interval's rates span that poll (11.4G on a 10G
port). Neither may reach the 24-hour peak, and no peak shows above 100%.
Every sample here is synthetic."""

from __future__ import annotations

import dataclasses
import json

import httpx
import pytest

from patchbay import attention
from patchbay import db as pdb
from patchbay.config import load_settings

from tests.test_collectors import _lnms_collect, _lnms_routes

G = 1_000_000_000
T0 = 1_800_000_000


def _port(conn, dev, iface, speed):
    did = pdb.upsert_device(conn, name=dev, source="test", role="switch",
                            status="up")
    pdb.upsert_interface(conn, device_id=did, name=iface, oper_status="up",
                         speed_bps=speed)


# --- write time --------------------------------------------------------------

def test_a_bit_rate_above_the_port_speed_is_dropped(conn):
    _port(conn, "sw1", "1/0/1", 10 * G)
    pdb.record_rates(conn, "sw1", "1/0/1", in_bps=11_400_000_000,
                     out_bps=3 * G, in_errors=2.0, speed_bps=10 * G)
    row = conn.execute("SELECT * FROM rate_history").fetchone()
    assert (row["in_bps"], row["out_bps"], row["in_errors"]) == (None, 3 * G, 2.0)


def test_a_saturated_port_reading_a_little_over_its_speed_is_kept(conn):
    pdb.record_rates(conn, "sw1", "1/0/1", in_bps=10_300_000_000,
                     out_bps=10 * G, speed_bps=10 * G)
    row = conn.execute("SELECT in_bps, out_bps FROM rate_history").fetchone()
    assert tuple(row) == (10_300_000_000, 10 * G)


def test_counters_above_the_line_frame_rate_are_dropped(conn):
    """1G carries at most ~1.49M frames a second; outbound discards are
    frames other ports offered this one, so they may exceed that."""
    pdb.record_rates(conn, "sw1", "1/0/1", in_bps=1000, out_bps=1000,
                     in_errors=5e9, out_errors=3.0, in_discards=2e6,
                     out_discards=4e6, speed_bps=G)
    row = conn.execute("SELECT * FROM rate_history").fetchone()
    assert (row["in_errors"], row["out_errors"], row["in_discards"],
            row["out_discards"]) == (None, 3.0, None, 4e6)


@pytest.mark.parametrize("speed", [None, 0, 4_294_967_295, "10G"])
def test_a_speed_that_is_no_link_rate_bounds_nothing(conn, speed):
    pdb.record_rates(conn, "sw1", "1/0/1", in_bps=11_400_000_000,
                     in_errors=5e9, speed_bps=speed)
    row = conn.execute("SELECT in_bps, in_errors FROM rate_history").fetchone()
    assert tuple(row) == (11_400_000_000, 5e9)


def test_a_sample_with_nothing_plausible_writes_no_row(conn):
    assert pdb.record_rates(conn, "sw1", "1/0/1", in_bps=20 * G,
                            speed_bps=10 * G) is False
    assert conn.execute("SELECT count(*) FROM rate_history").fetchone()[0] == 0


# --- the peak's backstop and the 100% cap -------------------------------------

def test_a_stored_sample_above_the_port_speed_is_no_peak(conn):
    """Rows stored before the fix: the 11.4G sample counts for nothing,
    the normal samples before and after it still do."""
    _port(conn, "sw1", "1/0/1", 10 * G)
    _port(conn, "sw1", "1/0/2", 10 * G)
    for ts, rate in ((150.0, 4 * G), (160.0, 11_400_000_000), (170.0, 6 * G)):
        conn.execute("INSERT INTO rate_history (device, interface, ts, in_bps, "
                     "out_bps) VALUES ('sw1', '1/0/1', ?, ?, 0)", (ts, rate))
    # a port whose only sample is impossible has no peak, not a peak of 0
    conn.execute("INSERT INTO rate_history (device, interface, ts, in_bps, "
                 "out_bps) VALUES ('sw1', '1/0/2', 150.0, ?, NULL)", (12 * G,))
    assert pdb.port_peaks(conn, 100.0) == {("sw1", "1/0/1"): 6 * G}


def test_no_peak_shows_above_100_percent(conn, clean_env):
    """A WAN provisioned below its port's speed, and a saturated port read a
    little over its speed, both show a full link, not 107% or 103%."""
    from patchbay.web import build_topology_graph
    _port(conn, "sw1", "1/0/1", 10 * G)
    _port(conn, "fw1", "vmx0", 10 * G)
    _port(conn, "sw2", "1/0/1", 10 * G)
    _port(conn, "sw3", "1/0/1", 10 * G)
    pdb.upsert_link(conn, a_device="fw1", a_interface="vmx0",
                    b_device="sw1", b_interface="1/0/1", source="lldp")
    pdb.upsert_link(conn, a_device="sw2", a_interface="1/0/1",
                    b_device="sw3", b_interface="1/0/1", source="lldp")
    pdb.record_rates(conn, "fw1", "vmx0", in_bps=3_200_000_000, out_bps=0)
    pdb.record_rates(conn, "sw2", "1/0/1", in_bps=10_300_000_000, out_bps=0)
    settings = dataclasses.replace(load_settings(),
                                   capacities={("fw1", "vmx0"): 3 * G})
    edges = {frozenset((e["source"], e["target"])): e
             for e in build_topology_graph(conn, settings)["links"]}
    assert edges[frozenset(("fw1", "sw1"))]["putil"] == 100.0
    assert edges[frozenset(("sw2", "sw3"))]["putil"] == 100.0


def test_routed_peak_shows_no_more_than_100_percent(conn):
    from patchbay.routed import build_routed_graph
    from tests.test_routed import _S, iface, seed_site
    seed_site(conn)
    fw = conn.execute("SELECT id FROM devices WHERE name='fw1'").fetchone()[0]
    iface(conn, fw, "vmx0", in_bps=0, out_bps=0)
    pdb.record_rates(conn, "fw1", "vmx0", in_bps=3_200_000_000, out_bps=0)
    s = _S()
    s.capacities = {("fw1", "vmx0"): 3 * G}
    assert build_routed_graph(conn, s)["routers"][0]["load"]["v1"]["peak"] == 100.0


# --- LibreNMS: the bad poll and the sample that spans it ----------------------

def _poll(conn, clean_env, monkeypatch, n, *, speed=10 * G, rate_bps, errors=0.0,
          poll_time=None):
    """One LibreNMS poll of sw1's port 1/0/1 at T0 + n * 300."""
    port = {"port_id": 7, "ifName": "1/0/1", "ifIndex": 1, "ifOperStatus": "up",
            "ifAdminStatus": "up", "ifSpeed": speed,
            "ifInOctets_rate": rate_bps / 8, "ifOutOctets_rate": 1000,
            "ifInErrors_rate": errors, "ifOutErrors_rate": 0,
            "poll_time": T0 + n * 300 if poll_time is None else poll_time}
    monkeypatch.setattr(pdb, "now", lambda: float(T0 + n * 300 + 10))
    _lnms_collect(conn, clean_env, monkeypatch,
                  _lnms_routes([(1, "sw1")], {1: [port]}))


def _history(conn):
    return [(r["in_bps"], r["in_errors"]) for r in conn.execute(
        "SELECT in_bps, in_errors FROM rate_history WHERE interface = '1/0/1' "
        "ORDER BY ts")]


def test_librenms_drops_the_bad_poll_and_the_sample_spanning_it(
        conn, clean_env, monkeypatch):
    """The issue's sequence: a normal poll, the bad one (ifSpeed at the
    32-bit ceiling), the next one whose rate spans it (9G here, under the
    speed, so only the bad-poll rule can catch it), then normal again. The
    counters of the untrusted samples stay; the peak is the normal ones'."""
    _poll(conn, clean_env, monkeypatch, 0, rate_bps=4 * G)
    _poll(conn, clean_env, monkeypatch, 1, rate_bps=8 * G, errors=1.0,
          speed=4_294_967_295)
    _poll(conn, clean_env, monkeypatch, 2, rate_bps=9 * G, errors=2.0)
    _poll(conn, clean_env, monkeypatch, 3, rate_bps=5 * G)
    assert _history(conn) == [(4 * G, 0.0), (None, 1.0), (None, 2.0), (5 * G, 0.0)]
    assert pdb.port_peaks(conn, 0.0)[("sw1", "1/0/1")] == 5 * G
    from patchbay.collectors.librenms import SUSPECT_STATE_KEY
    assert json.loads(pdb.get_state(conn, SUSPECT_STATE_KEY)) == []


def test_librenms_drops_an_impossible_rate_outside_a_bad_poll(
        conn, clean_env, monkeypatch):
    _poll(conn, clean_env, monkeypatch, 0, rate_bps=11_400_000_000)
    _poll(conn, clean_env, monkeypatch, 1, rate_bps=2 * G)
    assert _history(conn) == [(None, 0.0), (2 * G, 0.0)]


def test_librenms_spanning_flag_waits_for_a_new_sample(conn, clean_env, monkeypatch):
    """A repoll inside the bad poll's window stores nothing new, so the
    flag stays until the sample that really spans the bad poll."""
    from patchbay.collectors.librenms import SUSPECT_STATE_KEY
    _poll(conn, clean_env, monkeypatch, 0, rate_bps=4 * G, speed=4_294_967_295)
    # the same window again, now reading a real speed
    _poll(conn, clean_env, monkeypatch, 0, rate_bps=4 * G)
    assert json.loads(pdb.get_state(conn, SUSPECT_STATE_KEY)) == ["7"]
    _poll(conn, clean_env, monkeypatch, 1, rate_bps=9 * G)
    _poll(conn, clean_env, monkeypatch, 2, rate_bps=3 * G)
    assert [r[0] for r in _history(conn)] == [None, None, 3 * G]


def test_librenms_spanning_flag_survives_a_failed_device(conn, clean_env, monkeypatch):
    """A device whose ports request fails mid-sequence keeps its flags, as
    it keeps its poll_times, so its next good sample is still untrusted."""
    from patchbay.collectors.librenms import SUSPECT_STATE_KEY
    pdb.set_state(conn, SUSPECT_STATE_KEY, json.dumps(["7", "99"]))
    other = {"port_id": 21, "ifName": "1/0/9", "ifOperStatus": "up",
             "ifSpeed": G, "ifInOctets_rate": 100, "ifOutOctets_rate": 100}
    routes = _lnms_routes([(1, "sw1"), (2, "sw2")], {2: [other]})
    routes["devices/1/ports"] = httpx.ReadTimeout("timed out")
    _lnms_collect(conn, clean_env, monkeypatch, routes)
    assert set(json.loads(pdb.get_state(conn, SUSPECT_STATE_KEY))) == {"7", "99"}
    _poll(conn, clean_env, monkeypatch, 1, rate_bps=9 * G)
    assert _history(conn) == [(None, 0.0)]
    assert json.loads(pdb.get_state(conn, SUSPECT_STATE_KEY)) == []


def test_librenms_canary_does_not_see_impossible_error_rates(
        conn, clean_env, monkeypatch):
    """An error rate above what the port's line can carry is dropped at
    write time, so two such polls in a row raise no port canary."""
    _poll(conn, clean_env, monkeypatch, 0, rate_bps=G, errors=5e9)
    _poll(conn, clean_env, monkeypatch, 1, rate_bps=G, errors=6e9)
    assert _history(conn) == [(G, None), (G, None)]
    items = attention.attention_items(conn, load_settings())[0]
    assert not [i for i in items if i["rule"] == "port-canary"]


def test_librenms_canary_still_sees_a_real_flood(conn, clean_env, monkeypatch):
    _poll(conn, clean_env, monkeypatch, 0, rate_bps=G, errors=900.0)
    items = attention.attention_items(conn, load_settings())[0]
    assert [i["key"] for i in items if i["rule"] == "port-canary"] == [
        "port:canary:sw1:1/0/1:in_errors"]


# --- UniFi ---------------------------------------------------------------------

def test_unifi_drops_a_rate_above_the_port_speed(conn, clean_env, monkeypatch):
    """A switch port and an AP uplink, each at 1G: a reading above that is
    dropped, the other direction and the other ports keep theirs."""
    from patchbay.collectors.unifi import UnifiCollector
    from tests.test_collectors import _UAP, _USW, _UnifiClient, _unifi_settings
    usw = {**_USW, "port_table": [{**_USW["port_table"][0],
                                   "rx_bytes-r": 1_500_000_000 / 8},
                                  *_USW["port_table"][1:]]}
    uap = {**_UAP, "uplink": {**_UAP["uplink"], "tx_bytes-r": 2 * G / 8}}

    class Client(_UnifiClient):
        def get(self, url, **kw):
            r = super().get(url, **kw)
            if "stat/device" in url:
                r.json = lambda: {"data": [usw, uap]}
            return r

    monkeypatch.setattr(httpx, "Client", Client)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    rows = {(r["device"], r["interface"]): (r["in_bps"], r["out_bps"])
            for r in conn.execute("SELECT * FROM rate_history")}
    assert rows[("sw-access-01", "Port 1")] == (None, 62500 * 8)
    assert rows[("sw-access-01", "SFP")] == (250000 * 8, 250000 * 8)
    assert rows[("ap-floor1", "eth0")] == (50000 * 8, None)
