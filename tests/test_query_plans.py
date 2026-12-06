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
