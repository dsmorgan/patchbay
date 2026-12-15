"""Ports LibreNMS stops listing (#485): a device whose port names changed,
even for a few polls, kept both sets for good. The rows only LibreNMS has
reported leave once every LibreNMS collection of the device's ports for a
day has left them out; until then the page and MCP mark them as not seen
recently."""

import sqlite3

import httpx
import pytest

from patchbay import db as pdb
from patchbay import normalize
from patchbay.collectors.librenms import UNPOLLED_STATE_KEY
from patchbay.normalize import UNREPORTED_PORT_GRACE as GRACE
from tests.test_collectors import _lnms_collect, _lnms_empty, _lnms_port, _lnms_routes

T0 = 1_800_000_000.0
SHORT = ["ethernet1/1/1", "ethernet1/1/2"]
LONG = ["GigabitEthernet1/1/1", "GigabitEthernet1/1/2"]


def _poll(conn, clean_env, monkeypatch, at, ports, devices=((1, "sw1"),)):
    """One LibreNMS collection and its normalize at `at`. `ports` maps a
    LibreNMS device id to its port names, [] for an answer that lists none,
    or an exception to raise or a (status, body) to answer; a bare list is
    device 1's."""
    if not isinstance(ports, dict):
        ports = {1: ports}
    monkeypatch.setattr(pdb, "now", lambda: at)
    routes = _lnms_routes(list(devices), {})
    for dev_id, names in ports.items():
        if isinstance(names, (Exception, tuple)):
            routes[f"devices/{dev_id}/ports"] = names
        elif names:
            routes[f"devices/{dev_id}/ports"] = (200, {"status": "ok", "ports": [
                _lnms_port(dev_id * 100 + k, n) for k, n in enumerate(names)]})
        else:
            routes[f"devices/{dev_id}/ports"] = _lnms_empty("No ports found")
    summary = _lnms_collect(conn, clean_env, monkeypatch, routes)
    normalize.normalize(conn)
    return summary


def _ports(conn, device="sw1") -> set[str]:
    return {r[0] for r in conn.execute(
        "SELECT i.name FROM interfaces i JOIN devices d ON d.id = i.device_id "
        "WHERE d.name = ?", (device,))}


# the first collection that left the long names out (see _renamed)
UNLISTED = T0 + 7200


def _renamed(conn, clean_env, monkeypatch):
    """sw1 reports its short names, then the long ones for an hour, and the
    short ones again from T0 + 2 h (UNLISTED) on."""
    _poll(conn, clean_env, monkeypatch, T0, SHORT)
    _poll(conn, clean_env, monkeypatch, T0 + 3600, LONG)
    _poll(conn, clean_env, monkeypatch, T0 + 7200, SHORT)


def test_a_renamed_port_set_leaves_after_the_grace(conn, clean_env, monkeypatch):
    _renamed(conn, clean_env, monkeypatch)
    assert _ports(conn) == {*SHORT, *LONG}
    # a day after the first collection without them, less a minute: they stay
    _poll(conn, clean_env, monkeypatch, UNLISTED + GRACE - 60, SHORT)
    assert _ports(conn) == {*SHORT, *LONG}
    # the first collection past it drops them, and only them
    _poll(conn, clean_env, monkeypatch, UNLISTED + GRACE + 60, SHORT)
    assert _ports(conn) == set(SHORT)


def test_the_summary_counts_the_dropped_ports(conn, clean_env, monkeypatch):
    _renamed(conn, clean_env, monkeypatch)
    monkeypatch.setattr(pdb, "now", lambda: UNLISTED + GRACE + 60)
    routes = _lnms_routes([(1, "sw1")], {1: [_lnms_port(100 + k, n)
                                             for k, n in enumerate(SHORT)]})
    _lnms_collect(conn, clean_env, monkeypatch, routes)
    assert "2 unlisted ports dropped" in normalize.normalize(conn)


def test_time_alone_drops_nothing(conn, clean_env, monkeypatch):
    """LibreNMS down for two days: nothing was collected without the
    ports, so nothing is known to be gone. A normalize after another
    source's poll, days later, drops nothing."""
    _renamed(conn, clean_env, monkeypatch)
    monkeypatch.setattr(pdb, "now", lambda: T0 + 3 * GRACE)
    normalize.normalize(conn)
    assert _ports(conn) == {*SHORT, *LONG}


@pytest.mark.parametrize("answer", [
    httpx.ReadTimeout("timed out"),
    (500, {"status": "error", "message": "boom"}),
    [],
])
def test_a_failed_or_empty_port_list_drops_nothing(conn, clean_env, monkeypatch,
                                                   answer):
    """sw1's ports request fails, or lists none, for two days while sw2
    answers: sw1 keeps every port it had."""
    devices = ((1, "sw1"), (2, "sw2"))
    _poll(conn, clean_env, monkeypatch, T0, {1: SHORT, 2: ["1/0/1"]}, devices)
    for k in range(1, 5):
        _poll(conn, clean_env, monkeypatch, T0 + k * GRACE / 2,
              {1: answer, 2: ["1/0/1"]}, devices)
    assert _ports(conn) == set(SHORT)
    assert _ports(conn, "sw2") == {"1/0/1"}


def test_a_failed_listing_holds_a_device_another_entry_refreshes(
        conn, clean_env, monkeypatch):
    """Two LibreNMS entries fold into one device. The one whose ports
    request fails keeps its ports, even though the other entry's
    successful collections refresh the device."""
    devices = ((1, "sw1"), (2, "sw1.example.net"))
    _poll(conn, clean_env, monkeypatch, T0, {1: ["1/0/1"], 2: ["1/0/2"]}, devices)
    assert _ports(conn) == {"1/0/1", "1/0/2"}
    _poll(conn, clean_env, monkeypatch, T0 + 2 * GRACE,
          {1: ["1/0/1"], 2: httpx.ReadTimeout("timed out")}, devices)
    assert _ports(conn) == {"1/0/1", "1/0/2"}
    # once it answers without the port, the port's day starts counting
    _poll(conn, clean_env, monkeypatch, T0 + 3 * GRACE, {1: ["1/0/1"], 2: ["1/0/3"]},
          devices)
    assert _ports(conn) == {"1/0/1", "1/0/2", "1/0/3"}
    _poll(conn, clean_env, monkeypatch, T0 + 4 * GRACE + 60,
          {1: ["1/0/1"], 2: ["1/0/3"]}, devices)
    assert _ports(conn) == {"1/0/1", "1/0/3"}


@pytest.mark.parametrize("first", [SHORT[:1], LONG])
def test_the_first_poll_after_an_outage_drops_nothing(conn, clean_env, monkeypatch,
                                                      first):
    """Three days without a collection, then one that lists part of the
    ports, or the switch's other names: the clock starts there, and the
    next collection that lists them again stops it."""
    _poll(conn, clean_env, monkeypatch, T0, SHORT)
    _poll(conn, clean_env, monkeypatch, T0 + 3 * GRACE, first)
    assert _ports(conn) == {*SHORT, *first}
    _poll(conn, clean_env, monkeypatch, T0 + 3 * GRACE + 300, SHORT)
    _poll(conn, clean_env, monkeypatch, T0 + 6 * GRACE, SHORT)
    assert _ports(conn) >= set(SHORT)


def test_a_device_that_renames_every_poll_still_drops_its_old_ports(
        conn, clean_env, monkeypatch):
    """LibreNMS names the switch by its FQDN, which normalize folds into
    the short name each poll: the fresh rows land on a new device row and
    meet the old ones only in the merge."""
    devices = ((1, "SW1.example.net"),)
    _poll(conn, clean_env, monkeypatch, T0, LONG, devices)
    _poll(conn, clean_env, monkeypatch, T0 + 600, SHORT, devices)
    assert _ports(conn) == {*SHORT, *LONG}
    _poll(conn, clean_env, monkeypatch, T0 + GRACE + 3600, SHORT, devices)
    assert _ports(conn) == set(SHORT)


def test_another_sources_ports_stay(conn, clean_env, monkeypatch):
    """A port another collector wrote, alone or beside LibreNMS, is never
    LibreNMS's to drop, however long nobody reports it."""
    _poll(conn, clean_env, monkeypatch, T0, SHORT + ["igc0"])
    dev_id = conn.execute("SELECT id FROM devices WHERE name = 'sw1'").fetchone()[0]
    # a firewall collector reports igc0 too, and vmk0 only it knows
    pdb.upsert_interface(conn, device_id=dev_id, name="igc0", ip="192.0.2.1")
    pdb.upsert_interface(conn, device_id=dev_id, name="vmk0", mac="02:00:00:00:00:01")
    _poll(conn, clean_env, monkeypatch, T0 + 3 * GRACE, SHORT)
    assert _ports(conn) == {*SHORT, "igc0", "vmk0"}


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
    conn.execute("INSERT INTO known_cables (a_device, a_interface, b_device, "
                 "b_interface, first_seen, last_up) VALUES ('sw1', ?, 'sw2', '1/0/1', ?, ?)",
                 (old, T0, T0))
    before = dict(conn.execute(
        "SELECT * FROM interfaces WHERE name = ?", (kept,)).fetchone())
    _poll(conn, clean_env, monkeypatch, UNLISTED + GRACE + 60, SHORT)
    assert old not in _ports(conn)
    for table in ("port_vlans", "port_roles", "rate_history"):
        assert {r[0] for r in conn.execute(
            f"SELECT interface FROM {table} WHERE device = 'sw1'")} == {old, kept}, table
    assert conn.execute("SELECT 1 FROM known_cables WHERE a_interface = ?",
                        (old,)).fetchone()
    after = dict(conn.execute("SELECT * FROM interfaces WHERE name = ?", (kept,)).fetchone())
    assert after["id"] == before["id"]


def test_an_unreadable_hold_list_drops_nothing(conn, clean_env, monkeypatch):
    """Without knowing which devices the last collection missed, the drop
    can't tell a held device from the rest: it drops nothing."""
    _renamed(conn, clean_env, monkeypatch)
    monkeypatch.setattr(pdb, "now", lambda: T0 + 3 * GRACE)
    _lnms_collect(conn, clean_env, monkeypatch, _lnms_routes(
        [(1, "sw1")], {1: [_lnms_port(100 + k, n) for k, n in enumerate(SHORT)]}))
    held = pdb.get_state(conn, UNPOLLED_STATE_KEY)
    pdb.set_state(conn, UNPOLLED_STATE_KEY, "not json")
    normalize.normalize(conn)
    assert _ports(conn) == {*SHORT, *LONG}
    pdb.set_state(conn, UNPOLLED_STATE_KEY, held)
    normalize.normalize(conn)
    assert _ports(conn) == set(SHORT)


def test_upgrade_marks_existing_rows_by_who_wrote_them(tmp_path):
    """A database from before #485 has no record of who wrote a port: one
    with an ifindex was LibreNMS's, one without, or with an address,
    another source's too."""
    path = tmp_path / "old.db"
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    pdb.init(c)
    for col in ("librenms_seen", "others_seen", "unlisted_since"):
        c.execute(f"ALTER TABLE interfaces DROP COLUMN {col}")
    dev = pdb.upsert_device(c, name="sw1", source="librenms")
    for name, ifindex, ip in (("1/0/1", 1, None), ("vmnic0", None, None),
                              ("igc0", 3, "192.0.2.1")):
        c.execute("INSERT INTO interfaces (device_id, name, ifindex, ip, last_seen) "
                  "VALUES (?, ?, ?, ?, ?)", (dev, name, ifindex, ip, T0))
    c.commit()
    pdb.init(c)
    rows = {r["name"]: (r["librenms_seen"], r["others_seen"]) for r in c.execute(
        "SELECT name, librenms_seen, others_seen FROM interfaces")}
    assert rows == {"1/0/1": (T0, None), "vmnic0": (None, T0), "igc0": (T0, T0)}
    c.close()


def test_upgrade_drops_the_ports_already_doubled(tmp_path, clean_env, monkeypatch):
    """The ports a device stopped reporting before the upgrade go a day
    after the first LibreNMS collection after it, not with it."""
    path = tmp_path / "old.db"
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    pdb.init(c)
    for col in ("librenms_seen", "others_seen", "unlisted_since"):
        c.execute(f"ALTER TABLE interfaces DROP COLUMN {col}")
    dev = pdb.upsert_device(c, name="sw1", source="librenms")
    for k, name in enumerate(LONG):
        c.execute("INSERT INTO interfaces (device_id, name, ifindex, last_seen) "
                  "VALUES (?, ?, ?, ?)", (dev, name, k + 1, T0))
    for k, name in enumerate(SHORT):
        c.execute("INSERT INTO interfaces (device_id, name, ifindex, last_seen) "
                  "VALUES (?, ?, ?, ?)", (dev, name, k + 1, T0 + 2 * GRACE))
    c.commit()
    pdb.init(c)
    after = T0 + 2 * GRACE + 300
    _poll(c, clean_env, monkeypatch, after, SHORT)
    assert _ports(c) == {*SHORT, *LONG}
    _poll(c, clean_env, monkeypatch, after + GRACE + 300, SHORT)
    assert _ports(c) == set(SHORT)
    c.close()


def test_only_a_collection_starts_the_clock_after_an_upgrade(
        tmp_path, clean_env, monkeypatch):
    """The backfill dates each row by its own last_seen, a little apart
    within one poll: a normalize before the first LibreNMS collection
    after the upgrade must not read that as ports left out. Three days
    later, a first collection that lists one port drops none."""
    path = tmp_path / "old.db"
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    pdb.init(c)
    for col in ("librenms_seen", "others_seen", "unlisted_since"):
        c.execute(f"ALTER TABLE interfaces DROP COLUMN {col}")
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
    c.close()
