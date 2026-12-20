"""A port reported with no current rate shows none (#561): the last poll's
rate is not kept as current. A source that reports no rates at all leaves
another source's rate alone. Every sample here is synthetic."""

from __future__ import annotations

import copy

import httpx

from patchbay import db as pdb

from tests import test_collectors as tc
from tests.test_collectors import _lnms_collect, _lnms_routes

G = 1_000_000_000


def _rates(conn, dev, iface):
    r = conn.execute(
        "SELECT i.in_bps, i.out_bps FROM interfaces i JOIN devices d "
        "ON d.id=i.device_id WHERE d.name=? AND i.name=?", (dev, iface)).fetchone()
    return tuple(r)


def _seed(conn, **fields):
    did = pdb.upsert_device(conn, name="sw1", source="test", role="switch",
                            status="up")
    pdb.upsert_interface(conn, device_id=did, name="1/0/1", oper_status="up",
                         speed_bps=G, in_bps=100, out_bps=200, **fields)
    return did


def test_a_reporting_source_with_no_rate_stores_none(conn):
    did = _seed(conn)
    pdb.upsert_interface(conn, device_id=did, name="1/0/1", reports_rates=True,
                         oper_status="up", in_bps=None, out_bps=None)
    assert _rates(conn, "sw1", "1/0/1") == (None, None)


def test_a_source_that_reports_no_rates_leaves_them_alone(conn):
    did = _seed(conn)
    pdb.upsert_interface(conn, device_id=did, name="1/0/1", source="pfsense",
                         oper_status="up", speed_bps=G)
    assert _rates(conn, "sw1", "1/0/1") == (100, 200)


def test_a_down_port_has_no_current_rate(conn):
    did = _seed(conn)
    for state in ("down", "lowerLayerDown"):
        pdb.upsert_interface(conn, device_id=did, name="1/0/1", in_bps=5,
                             out_bps=6, reports_rates=True, oper_status=state)
        assert _rates(conn, "sw1", "1/0/1") == (None, None)
        pdb.upsert_interface(conn, device_id=did, name="1/0/1", in_bps=5,
                             out_bps=6, reports_rates=True, oper_status="up")


def test_a_down_report_from_a_source_without_rates_keeps_them(conn):
    did = _seed(conn)
    pdb.upsert_interface(conn, device_id=did, name="1/0/1", source="pfsense",
                         oper_status="down")
    assert _rates(conn, "sw1", "1/0/1") == (100, 200)


def test_librenms_null_rate_clears_the_stored_one(conn, clean_env, monkeypatch):
    port = {**tc._lnms_port(11, "1/0/1"), "ifInOctets_rate": 100,
            "ifOutOctets_rate": 200, "ifOperStatus": "up"}
    routes = lambda p: _lnms_routes([(1, "sw1")], {1: [p]})  # noqa: E731
    _lnms_collect(conn, clean_env, monkeypatch, routes(port))
    assert _rates(conn, "sw1", "1/0/1") == (800, 1600)
    silent = {**port, "ifInOctets_rate": None, "ifOutOctets_rate": None}
    _lnms_collect(conn, clean_env, monkeypatch, routes(silent))
    assert _rates(conn, "sw1", "1/0/1") == (None, None)


def test_librenms_down_port_shows_no_rate(conn, clean_env, monkeypatch):
    port = {**tc._lnms_port(11, "1/0/1"), "ifInOctets_rate": 100,
            "ifOutOctets_rate": 200, "ifOperStatus": "up"}
    routes = lambda p: _lnms_routes([(1, "sw1")], {1: [p]})  # noqa: E731
    _lnms_collect(conn, clean_env, monkeypatch, routes(port))
    _lnms_collect(conn, clean_env, monkeypatch,
                  routes({**port, "ifOperStatus": "down"}))
    assert _rates(conn, "sw1", "1/0/1") == (None, None)


def test_unifi_device_not_live_clears_its_rates(conn, clean_env, monkeypatch):
    from patchbay.collectors.unifi import UnifiCollector
    monkeypatch.setattr(httpx, "Client", tc._UnifiClient)
    UnifiCollector().collect(tc._unifi_settings(clean_env), conn)
    assert _rates(conn, "sw-access-01", "Port 1") == (125000 * 8, 62500 * 8)
    assert _rates(conn, "ap-floor1", "eth0") == (50000 * 8, 25000 * 8)
    for name in ("_USW", "_UAP"):
        gone = {**copy.deepcopy(getattr(tc, name)), "state": 0}
        monkeypatch.setattr(tc, name, gone)
    UnifiCollector().collect(tc._unifi_settings(clean_env), conn)
    assert _rates(conn, "sw-access-01", "Port 1") == (None, None)
    assert _rates(conn, "ap-floor1", "eth0") == (None, None)
