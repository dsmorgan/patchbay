"""The indexes the hot queries rest on (#208): each test reads SQLite's
plan for one query and checks that it seeks an index instead of scanning
a table that grows with the site."""

from __future__ import annotations

import sqlite3

import pytest

from patchbay import db as pdb


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    pdb.init(c)
    yield c
    c.close()


def _plan(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> str:
    return " | ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params))


def test_per_port_endpoint_retraction_seeks_the_port_index(conn):
    # normalize retracts a port's fdb placements once per port
    plan = _plan(conn, "DELETE FROM endpoints WHERE source = 'fdb' "
                       "AND device = ? AND interface = ?", ("sw1", "1"))
    assert "USING INDEX idx_endpoints_port" in plan


def test_port_peaks_seek_each_port_through_the_covering_index(conn):
    # the 24 h peak once read every retained sample through the old index
    # and a table fetch each; now it seeks each port and reads the index
    seen: list[str] = []
    conn.set_trace_callback(seen.append)
    pdb.port_peaks(conn, 0.0)
    conn.set_trace_callback(None)
    (sql,) = [s for s in seen if "rate_history" in s]
    plan = _plan(conn, sql)
    assert "COVERING INDEX idx_rate_port" in plan
    assert "SCAN r" not in plan


def _port(conn, dev: str, iface: str, speed: int | None) -> None:
    did = pdb.upsert_device(conn, name=dev, source="test", role="switch")
    pdb.upsert_interface(conn, device_id=did, name=iface, speed_bps=speed)


def test_port_peaks_take_the_busier_direction_inside_the_window(conn):
    _port(conn, "sw1", "1", 1_000_000_000)
    _port(conn, "sw1", "2", 1_000_000_000)
    _port(conn, "sw1", "3", None)            # no speed: no denominator
    _port(conn, "sw1", "4", 1_000_000_000)   # counters only
    pdb.record_rates(conn, "sw1", "1", in_bps=10, out_bps=700, ts=150.0)
    pdb.record_rates(conn, "sw1", "1", in_bps=500, out_bps=None, ts=160.0)
    pdb.record_rates(conn, "sw1", "1", in_bps=9_999, out_bps=1, ts=50.0)  # too old
    pdb.record_rates(conn, "sw1", "2", in_bps=None, out_bps=None, in_errors=1.0, ts=150.0)
    pdb.record_rates(conn, "sw1", "2", in_bps=0, out_bps=0, ts=151.0)
    pdb.record_rates(conn, "sw1", "3", in_bps=5, out_bps=5, ts=150.0)
    pdb.record_rates(conn, "sw1", "4", in_errors=2.0, ts=150.0)
    assert pdb.port_peaks(conn, 100.0) == {("sw1", "1"): 700, ("sw1", "2"): 0}


def test_init_drops_the_index_the_covering_one_replaced():
    c = sqlite3.connect(":memory:")
    pdb.init(c)
    c.execute("CREATE INDEX idx_rate_hist ON rate_history (device, interface, ts)")
    c.commit()
    pdb.init(c)
    names = {r[0] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'rate_history'")}
    assert names == {"idx_rate_port", "idx_rate_hist_ts"}
