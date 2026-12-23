"""Spare ports (#295): free ports that carry a cabled port's VLANs, on the
Device page, in the snapshot, and from the MCP tool."""

from __future__ import annotations

import json
import re
import sqlite3

import pytest

from patchbay import db, device_view, link_sources, spare_ports
from patchbay.collectors.oxidized import parse_ironware, parse_netgear
from patchbay.spare_ports import Spares, covers

G10, G1, G25 = 10_000_000_000, 1_000_000_000, 2_500_000_000
ALL = (20, 30, 40)


@pytest.fixture()
def net(conn):
    """Two switches, a hypervisor whose vmnic0 is cabled to sw-a 1/0/1 (a
    10G trunk, 1 untagged, 20/30/40 tagged), and an access port."""
    ids = {name: db.upsert_device(conn, name=name, source="test", role=role, status="up")
           for name, role in (("sw-a", "switch"), ("sw-b", "switch"),
                              ("hv1", "hypervisor"))}
    conn.commit()

    def port(dev, name, oper="down", admin="up", speed=None, **kw):
        db.upsert_interface(conn, device_id=ids[dev], name=name, oper_status=oper,
                            admin_status=admin, speed_bps=speed, **kw)

    def vlans(dev, name, untagged=None, tagged=(), source="oxidized"):
        for vid in ([untagged] if untagged else []):
            conn.execute("INSERT INTO port_vlans VALUES (?, ?, ?, 0, ?)",
                         (dev, name, vid, source))
        for vid in tagged:
            conn.execute("INSERT INTO port_vlans VALUES (?, ?, ?, 1, ?)",
                         (dev, name, vid, source))

    port("sw-a", "1/0/1", oper="up", speed=G10)
    vlans("sw-a", "1/0/1", 1, ALL)
    port("sw-a", "1/0/5", oper="up", speed=G1)
    vlans("sw-a", "1/0/5", 30)
    port("hv1", "vmnic0", oper="up", speed=G10)
    db.upsert_link(conn, a_device="sw-a", a_interface="1/0/1",
                   b_device="hv1", b_interface="vmnic0", source="lldp")
    conn.commit()
    return type("Net", (), {"conn": conn, "port": staticmethod(port),
                            "vlans": staticmethod(vlans), "ids": ids})


def _found(conn, dev="sw-a", port="1/0/1"):
    r = spare_ports.spare_ports(conn, dev, port)
    return r, [(c["device"], c["port"]) for c in r["candidates"]]


# --- matching ---------------------------------------------------------------

def _view(mode, untagged, tagged=()):
    return {"mode": mode, "untagged": list(untagged), "tagged": list(tagged)}


@pytest.mark.parametrize("target, cand, want", [
    # a trunk: the same untagged and tagged, more tagged, or not enough
    (_view("trunk", [1], [13, 14]), _view("trunk", [1], [13, 14]), ("exact", [])),
    (_view("trunk", [1], [13, 14]), _view("trunk", [1], [13, 14, 21]), ("superset", [21])),
    (_view("trunk", [1], [13, 14]), _view("trunk", [1], [13]), None),
    # another native VLAN changes what the far end's untagged frames join
    (_view("trunk", [1], [13]), _view("trunk", [5], [13]), None),
    (_view("trunk", [], [13]), _view("trunk", [1], [13]), None),
    (_view("trunk", [1], [13]), _view("access", [1]), None),
    # an access port: the same VLAN, or a trunk with it untagged
    (_view("access", [30]), _view("access", [30]), ("exact", [])),
    (_view("access", [30]), _view("access", [40]), None),
    (_view("access", [30]), _view("trunk", [30], [20]), ("trunk", [20])),
    (_view("access", [30]), _view("trunk", [1], [30]), None),
])
def test_covers(target, cand, want):
    assert covers(target, cand) == want


# --- the pure function on a network -----------------------------------------

def test_exact_ranks_above_a_superset_which_says_what_it_adds(net):
    net.port("sw-b", "1/0/7", rated_speed_bps=G10)
    net.vlans("sw-b", "1/0/7", 1, (*ALL, 50, 60))
    net.port("sw-b", "1/0/9", rated_speed_bps=G10)
    net.vlans("sw-b", "1/0/9", 1, ALL)
    r, found = _found(net.conn)
    assert r["reason"] is None and r["target"] == ("sw-a", "1/0/1")
    assert r["speed_bps"] == G10 and r["speed_from"] == "current"
    assert found == [("sw-b", "1/0/9"), ("sw-b", "1/0/7")]
    exact, sup = r["candidates"]
    assert exact["match"] == "exact" and exact["adds"] == []
    assert sup["match"] == "superset" and sup["adds"] == [50, 60]
    assert "also tags 50, 60" in [n["text"] for n in sup["notes"]]


def test_a_superset_with_fewer_extras_ranks_first(net):
    for name, extra in (("1/0/2", (50, 60)), ("1/0/3", (50,))):
        net.port("sw-b", name, rated_speed_bps=G10)
        net.vlans("sw-b", name, 1, (*ALL, *extra))
    assert _found(net.conn)[1] == [("sw-b", "1/0/3"), ("sw-b", "1/0/2")]


def test_an_access_port_takes_an_access_spare_before_a_trunk(net):
    net.port("sw-b", "1/0/2")
    net.vlans("sw-b", "1/0/2", 30, (20,))
    net.port("sw-b", "1/0/3")
    net.vlans("sw-b", "1/0/3", 30)
    net.port("sw-b", "1/0/4")
    net.vlans("sw-b", "1/0/4", 40)
    r, found = _found(net.conn, "sw-a", "1/0/5")
    assert found == [("sw-b", "1/0/3"), ("sw-b", "1/0/2")]
    trunk = r["candidates"][1]
    assert trunk["match"] == "trunk" and trunk["adds"] == [20]
    assert trunk["notes"][0]["text"] == "a trunk, untagged in this VLAN, also tags 20"


def test_speed_tiers_fast_enough_then_unknown_then_slower(net):
    for name, kw in (("1/0/2", {"rated_speed_bps": G1}),
                     ("1/0/3", {}),
                     ("1/0/4", {"last_speed_bps": G25}),
                     ("1/0/5", {"rated_speed_bps": 25 * G1}),
                     ("1/0/6", {"rated_speed_bps": G10})):
        net.port("sw-b", name, **kw)
        net.vlans("sw-b", name, 1, ALL)
    r, found = _found(net.conn)
    assert found == [("sw-b", "1/0/5"), ("sw-b", "1/0/6"), ("sw-b", "1/0/3"),
                     ("sw-b", "1/0/4"), ("sw-b", "1/0/2")]
    fits = [c["speed_fit"] for c in r["candidates"]]
    assert fits == ["fast_enough", "fast_enough", "unknown", "slower", "slower"]
    slow = r["candidates"][-1]["notes"]
    assert {"text": "1G, slower than 10G", "warn": True} in slow


def test_speed_beats_an_exact_match(net):
    """A slower exact match is a worse place for a 10G cable than a
    superset at the cable's speed: speed ranks first."""
    net.port("sw-b", "1/0/2", rated_speed_bps=G1)
    net.vlans("sw-b", "1/0/2", 1, ALL)
    net.port("sw-b", "1/0/3", rated_speed_bps=G10)
    net.vlans("sw-b", "1/0/3", 1, (*ALL, 50))
    assert _found(net.conn)[1] == [("sw-b", "1/0/3"), ("sw-b", "1/0/2")]


@pytest.mark.parametrize("row, want", [
    ({"oper_status": "up", "speed_bps": G10, "last_speed_bps": G1}, (G10, "current")),
    ({"oper_status": "down", "speed_bps": None, "last_speed_bps": G1,
      "rated_speed_bps": G10}, (G1, "last")),
    ({"oper_status": "down", "speed_bps": G25, "rated_speed_bps": G10}, (G25, "reported")),
    ({"oper_status": "down", "rated_speed_bps": G10}, (G10, "rated")),
    ({"oper_status": "down"}, (None, None)),
])
def test_target_speed_is_current_then_last_then_rated(conn, row, want):
    dev = db.upsert_device(conn, name="sw-a", source="test", role="switch")
    db.upsert_interface(conn, device_id=dev, name="1/0/1", **row)
    port = conn.execute("SELECT * FROM interfaces").fetchone()
    assert spare_ports.target_speed(port) == want


def test_an_unknown_target_speed_makes_every_spare_unknown(net):
    net.conn.execute("UPDATE interfaces SET speed_bps = NULL, last_speed_bps = NULL "
                     "WHERE name IN ('1/0/1', 'vmnic0')")
    net.port("sw-b", "1/0/2", rated_speed_bps=G10)
    net.vlans("sw-b", "1/0/2", 1, ALL)
    r, _ = _found(net.conn)
    assert r["speed_bps"] is None
    assert r["candidates"][0]["speed_fit"] == "unknown"
    assert r["candidates"][0]["notes"][1]["text"] == "10G; the cable's speed is unknown"


@pytest.mark.parametrize("busy", ["link", "known cable", "retired cable", "endpoint",
                                  "alert", "cleared alert"])
def test_a_port_in_use_is_no_spare(net, busy):
    net.port("sw-b", "1/0/2")
    net.vlans("sw-b", "1/0/2", 1, ALL)
    c = net.conn
    if busy == "link":
        db.upsert_link(c, a_device="sw-b", a_interface="1/0/2",
                       b_device="hv2", b_interface="vmnic1", source="vsphere-hint")
    elif busy in ("known cable", "retired cable"):
        # a pulled cable: its links row expired, link-down still remembers it
        c.execute("INSERT INTO known_cables VALUES ('hv2', 'vmnic1', 'sw-b', '1/0/2', "
                  "0, 0, ?)", (5.0 if busy == "retired cable" else None,))
    elif busy == "endpoint":
        db.upsert_endpoint(c, mac="02:00:00:00:00:09", source="test",
                           device="sw-b", interface="1/0/2")
    else:
        c.execute("INSERT INTO alerts (key, rule, category, severity, state, raised_at, "
                  "about) VALUES ('k', 'port-canary', 'port', 'warn', ?, 0, ?)",
                  ("cleared" if busy == "cleared alert" else "active",
                   json.dumps({"devices": ["sw-b"], "ports": [["sw-b", "1/0/2"]]})))
    expect = [("sw-b", "1/0/2")] if busy in ("retired cable", "cleared alert") else []
    assert _found(c)[1] == expect


def test_a_fastiron_port_is_busy_by_either_name(net):
    net.port("sw-b", "ethernet1/1/2")
    net.vlans("sw-b", "1/1/2", 1, ALL)
    assert _found(net.conn)[1] == [("sw-b", "ethernet1/1/2")]
    db.upsert_link(net.conn, a_device="sw-b", a_interface="1/1/2",
                   b_device="hv2", b_interface="vmnic1", source="lldp")
    assert _found(net.conn)[1] == []


@pytest.mark.parametrize("why, setup", [
    ("up", lambda n: n.port("sw-b", "1/0/2", oper="up")),
    ("admin down", lambda n: n.port("sw-b", "1/0/2", admin="down")),
    ("admin unknown", lambda n: n.conn.execute(
        "UPDATE interfaces SET admin_status = NULL WHERE name = '1/0/2'")),
    ("not present", lambda n: n.port("sw-b", "1/0/2", oper="notPresent")),
    ("mirror destination", lambda n: n.conn.execute(
        "INSERT INTO port_roles VALUES ('sw-b', '1/0/2', 'monitor-dst', 's1', 'oxidized')")),
    ("mirror source", lambda n: n.conn.execute(
        "INSERT INTO port_roles VALUES ('sw-b', '1/0/2', 'monitor-src', 's1', 'oxidized')")),
    ("switch down", lambda n: n.conn.execute(
        "UPDATE devices SET status = 'down' WHERE name = 'sw-b'")),
    ("switch stale", lambda n: n.conn.execute(
        "UPDATE devices SET last_seen = 0 WHERE name = 'sw-b'")),
    ("not a switch", lambda n: n.conn.execute(
        "UPDATE devices SET role = 'host' WHERE name = 'sw-b'")),
])
def test_ports_that_cant_take_the_cable_are_left_out(net, why, setup):
    net.port("sw-b", "1/0/2")
    net.vlans("sw-b", "1/0/2", 1, ALL)
    assert _found(net.conn)[1] == [("sw-b", "1/0/2")]
    setup(net)
    assert _found(net.conn)[1] == [], why


def test_ports_whose_vlans_say_nothing_are_left_out(net):
    c = net.conn
    net.port("sw-b", "1/0/2")                       # no VLANs known
    net.port("sw-b", "1/0/3")                       # routed
    c.execute("INSERT INTO port_roles VALUES ('sw-b', '1/0/3', 'routed', 'ip', 'oxidized')")
    net.port("sw-b", "1/0/4")                       # a trunk that allows none
    c.execute("INSERT INTO port_roles VALUES ('sw-b', '1/0/4', 'no-vlan', 'none', 'oxidized')")
    # an address in a VLAN's subnet is a guess, not the switch's word
    net.port("sw-b", "1/0/6", ip="192.0.2.9")
    db.upsert_subnet(c, cidr="192.0.2.0/24", source="phpipam", vlan=30)
    net.port("sw-b", "1/0/7")
    net.vlans("sw-b", "1/0/7", 30)
    r, found = _found(c, "sw-a", "1/0/5")
    assert found == [("sw-b", "1/0/7")]


def test_an_uplinks_spare_is_never_on_the_switch_at_its_other_end(net):
    """sw-a 1/0/48 is cabled to sw-b: the cable's sw-a end can't move to
    a port on sw-b."""
    _uplink(net)
    net.port("sw-b", "1/0/7")
    net.vlans("sw-b", "1/0/7", 1, ALL)
    net.port("sw-a", "1/0/7")
    net.vlans("sw-a", "1/0/7", 1, ALL)
    assert _found(net.conn, "sw-a", "1/0/48")[1] == [("sw-a", "1/0/7")]
    assert _found(net.conn, "sw-b", "1/0/48")[1] == [("sw-b", "1/0/7")]


def test_a_spare_on_the_same_switch_counts(net):
    net.port("sw-a", "1/0/9", rated_speed_bps=G10)
    net.vlans("sw-a", "1/0/9", 1, ALL)
    net.port("sw-b", "1/0/9", rated_speed_bps=G10)
    net.vlans("sw-b", "1/0/9", 1, ALL)
    r, found = _found(net.conn)
    assert found == [("sw-a", "1/0/9"), ("sw-b", "1/0/9")]
    assert [c["same_device"] for c in r["candidates"]] == [True, False]


def test_the_target_is_never_its_own_spare(net):
    """A dead port whose cable record lapsed is down and idle: still not a
    spare for itself."""
    c = net.conn
    c.execute("DELETE FROM links")
    c.execute("UPDATE interfaces SET oper_status = 'down' WHERE name = '1/0/1'")
    assert _found(c)[1] == []


def test_an_old_backup_ranks_after_a_recent_one_and_says_so(net):
    c = net.conn
    net.port("sw-b", "1/0/2", rated_speed_bps=G10)
    net.vlans("sw-b", "1/0/2", 1, ALL)
    net.port("sw-a", "1/0/9", rated_speed_bps=G10)
    net.vlans("sw-a", "1/0/9", 1, ALL)
    now = db.now()
    c.executemany("INSERT INTO config_backups (device, source, node, backed_up_at) "
                  "VALUES (?, 'oxidized', ?, ?)",
                  [("sw-a", "sw-a", now - 3600), ("sw-b", "sw-b", now - 3 * 86400)])
    r, found = _found(c)
    assert found == [("sw-a", "1/0/9"), ("sw-b", "1/0/2")]
    assert r["candidates"][1]["vlans_old"]
    assert {"text": "VLANs come from a backup 3 d old", "warn": True} in r["candidates"][1]["notes"]
    # a backed-up source without a time reads as old too
    c.execute("DELETE FROM config_backups WHERE device = 'sw-b'")
    notes = _found(c)[0]["candidates"][1]["notes"]
    assert {"text": "VLANs come from a backup of unknown time", "warn": True} in notes


# --- the target -------------------------------------------------------------

def test_a_hypervisor_nic_stands_for_the_switch_port_at_its_cable(net):
    net.port("sw-b", "1/0/2", rated_speed_bps=G10)
    net.vlans("sw-b", "1/0/2", 1, ALL)
    r, found = _found(net.conn, "hv1", "vmnic0")
    assert r["via"] == ("hv1", "vmnic0") and r["target"] == ("sw-a", "1/0/1")
    assert r["vlans"]["tagged"] == list(ALL)
    assert found == [("sw-b", "1/0/2")]


def test_a_nic_whose_cable_is_remembered_still_finds_its_switch(net):
    """The module died: the LLDP row expired, and only the known cable
    says where vmnic0 went."""
    c = net.conn
    c.execute("DELETE FROM links")
    c.execute("INSERT INTO known_cables VALUES ('hv1', 'vmnic0', 'sw-a', '1/0/1', 0, 0, NULL)")
    c.execute("UPDATE interfaces SET oper_status = 'down', speed_bps = NULL "
              "WHERE name IN ('1/0/1', 'vmnic0')")
    c.execute("UPDATE interfaces SET last_speed_bps = ? WHERE name = '1/0/1'", (G10,))
    net.port("sw-b", "1/0/2", rated_speed_bps=G1)
    net.vlans("sw-b", "1/0/2", 1, ALL)
    r, found = _found(c, "hv1", "vmnic0")
    assert r["target"] == ("sw-a", "1/0/1") and r["speed_from"] == "last"
    assert found == [("sw-b", "1/0/2")]
    assert r["candidates"][0]["speed_fit"] == "slower"


def test_a_nic_falls_back_to_its_own_speed(net):
    net.conn.execute("UPDATE interfaces SET speed_bps = NULL, last_speed_bps = NULL "
                     "WHERE name = '1/0/1'")
    r, _ = _found(net.conn, "hv1", "vmnic0")
    assert (r["speed_bps"], r["speed_from"]) == (G10, "current")


def test_a_nic_without_a_cable_to_a_switch_has_no_list(net):
    net.port("hv1", "vmnic1")
    r, found = _found(net.conn, "hv1", "vmnic1")
    assert found == [] and r["target"] is None
    assert r["reason"].startswith("no cable from hv1 vmnic1 to a switch is known")


@pytest.mark.parametrize("setup, reason", [
    (lambda c: c.execute("DELETE FROM port_vlans WHERE interface = '1/0/1'"),
     "the VLANs on sw-a 1/0/1 aren't known"),
    (lambda c: c.executescript(
        "DELETE FROM port_vlans WHERE interface = '1/0/1';"
        "INSERT INTO port_roles VALUES ('sw-a', '1/0/1', 'routed', 'ip', 'oxidized')"),
     "sw-a 1/0/1 is routed"),
    (lambda c: c.executescript(
        "DELETE FROM port_vlans WHERE interface = '1/0/1';"
        "INSERT INTO port_roles VALUES ('sw-a', '1/0/1', 'no-vlan', 'none', 'oxidized')"),
     "sw-a 1/0/1 allows no VLANs"),
    (lambda c: c.execute("INSERT INTO port_roles VALUES "
                         "('sw-a', '1/0/1', 'monitor-dst', 's1', 'oxidized')"),
     "sw-a 1/0/1 is a mirror destination"),
])
def test_a_target_without_vlans_has_no_list_and_says_why(net, setup, reason):
    net.port("sw-b", "1/0/2")
    net.vlans("sw-b", "1/0/2", 1, ALL)
    setup(net.conn)
    r, found = _found(net.conn)
    assert found == [] and r["reason"].startswith(reason)


def test_names_and_aliases(net):
    c = net.conn
    c.execute("INSERT INTO aliases (alias, canonical) VALUES ('core', 'sw-a')")
    r = spare_ports.spare_ports(c, "core", "1/0/1")
    assert r["device_found"] and r["alias_of"] == "sw-a" and r["device"] == "sw-a"
    r = spare_ports.spare_ports(c, "SW-A.example.net", "1/0/1")
    assert r["alias_of"] == "sw-a" and r["reason"] is None
    r = spare_ports.spare_ports(c, "nope", "1/0/1")
    assert not r["device_found"] and r["reason"] == "no device named nope"
    r = spare_ports.spare_ports(c, "sw-a", "9/9/9")
    assert not r["port_found"] and r["reason"] == "sw-a has no port named 9/9/9"


def test_cabled_ports_and_the_snapshot_targets(net):
    c = net.conn
    net.port("sw-b", "1/0/3")
    c.execute("INSERT INTO alerts (key, rule, category, severity, state, raised_at, "
              "about) VALUES ('k', 'link-down', 'link', 'warn', 'active', 0, ?)",
              (json.dumps({"ports": [["sw-b", "1/0/3"], ["hv2", "vmnic1"]]}),))
    s = Spares(c)
    assert s.cabled("sw-a", "1/0/1") and s.cabled("hv1", "vmnic0")
    assert s.cabled("sw-b", "1/0/3") and not s.cabled("sw-a", "1/0/5")
    snap = spare_ports.for_snapshot(c)
    # switch ports with a cable, and ports link-down is about; a hypervisor
    # NIC shows only under its switch port
    assert {d: [r["port"] for r in rs] for d, rs in snap.items()} == {
        "sw-a": ["1/0/1"], "sw-b": ["1/0/3"]}


def test_capped_says_how_many_more(net):
    for n in range(10, 19):
        net.port("sw-b", f"1/0/{n}")
        net.vlans("sw-b", f"1/0/{n}", 1, ALL)
    r = spare_ports.capped(spare_ports.spare_ports(net.conn, "sw-a", "1/0/1"), 5)
    assert len(r["candidates"]) == 5 and r["more"] == 4
    # natural port order within a tier
    assert [c["port"] for c in r["candidates"]] == [f"1/0/{n}" for n in range(10, 15)]


# --- review of #301: where a confident wrong answer came out -------------------

def _uplink(net, a="sw-a", b="sw-b", port="1/0/48", tagged=ALL):
    """A trunk between two switches carrying 1u and `tagged`."""
    for dev in (a, b):
        net.port(dev, port, oper="up", speed=G10)
        net.vlans(dev, port, 1, tagged)
    db.upsert_link(net.conn, a_device=a, a_interface=port, b_device=b,
                   b_interface=port, source="lldp")


def test_a_described_port_ranks_after_unlabeled_ones_and_says_check(net):
    """A down port labeled for a powered-off host: no LLDP, its endpoint
    expired. It may still be taken."""
    net.port("sw-b", "1/0/9", rated_speed_bps=G10, description="nas2 eth1 (powered off)")
    net.vlans("sw-b", "1/0/9", 1, ALL)
    net.port("sw-b", "1/0/12", rated_speed_bps=G1)
    net.vlans("sw-b", "1/0/12", 1, ALL)
    r, found = _found(net.conn)
    # even a slower free port comes first
    assert found == [("sw-b", "1/0/12"), ("sw-b", "1/0/9")]
    c = r["candidates"][1]
    assert c["tier"] == 1
    assert {"text": "described as 'nas2 eth1 (powered off)': check it's free",
            "warn": True} in c["notes"]


def test_a_port_that_ran_lately_may_not_be_free(net):
    net.port("sw-b", "1/0/9", rated_speed_bps=G10)
    net.vlans("sw-b", "1/0/9", 1, ALL)
    net.port("sw-b", "1/0/10", rated_speed_bps=G10)
    net.vlans("sw-b", "1/0/10", 1, ALL)
    now = db.now()
    net.conn.execute("UPDATE interfaces SET last_speed_bps = ?, last_speed_at = ? "
                     "WHERE name = '1/0/9'", (G10, now - 2 * 86400))
    # a week and more ago is history
    net.conn.execute("UPDATE interfaces SET last_speed_bps = ?, last_speed_at = ? "
                     "WHERE name = '1/0/10'", (G10, now - 9 * 86400))
    r, found = _found(net.conn)
    assert found == [("sw-b", "1/0/10"), ("sw-b", "1/0/9")]
    assert {"text": "was up 2 d ago", "warn": True} in r["candidates"][1]["notes"]


def test_a_dead_targets_module_mates_rank_last(net):
    """Module 1/2 died: the target 1/2/1 is down, and so is every port on
    the module. Its idle mate 1/2/2 likely died too."""
    c = net.conn
    net.port("hv1", "vmnic1")
    net.port("sw-a", "1/2/1", last_speed_bps=G10)
    net.vlans("sw-a", "1/2/1", 1, ALL)
    db.upsert_link(c, a_device="sw-a", a_interface="1/2/1", b_device="hv1",
                   b_interface="vmnic1", source="declared")
    for dev, name in (("sw-a", "1/2/2"), ("sw-a", "1/0/20"), ("sw-b", "1/0/20")):
        net.port(dev, name, rated_speed_bps=G10)
        net.vlans(dev, name, 1, ALL)
    _uplink(net)
    r, found = _found(c, "hv1", "vmnic1")
    # another module on the same switch ranks as usual
    assert found == [("sw-a", "1/0/20"), ("sw-b", "1/0/20"), ("sw-a", "1/2/2")]
    last = r["candidates"][-1]
    assert last["tier"] == 2
    assert {"text": "on the same module as 1/2/1, which is down, and no port on it is up",
            "warn": True} in last["notes"]
    # a port up on the module says it works: one dead port is just that
    net.port("sw-a", "1/2/3", oper="up", speed=G10)
    assert _found(c, "hv1", "vmnic1")[1][0] == ("sw-a", "1/0/20")
    assert _found(c, "hv1", "vmnic1")[0]["candidates"][1]["port"] == "1/2/2"


def test_a_vlan_that_doesnt_reach_the_spares_switch_leaves_it_out(net):
    """Storage VLAN 40 is local to sw-a: the trunk to sw-b carries 1, 20,
    and 30, so a sw-b port configured for 40 can't carry it."""
    _uplink(net, tagged=(20, 30))
    net.port("sw-b", "1/0/7", rated_speed_bps=G10)
    net.vlans("sw-b", "1/0/7", 1, ALL)
    net.port("sw-b", "1/0/8", rated_speed_bps=G10)
    net.vlans("sw-b", "1/0/8", 1, ALL)
    r, found = _found(net.conn)
    assert found == []
    assert r["excluded"] == [{"device": "sw-b", "count": 2, "missing": [40],
                              "reason": "VLAN 40 doesn't reach sw-b from sw-a "
                                        "over uplinks that are up"}]
    # the access port in VLAN 30 still finds its spare there
    net.port("sw-b", "1/0/9")
    net.vlans("sw-b", "1/0/9", 30)
    r, found = _found(net.conn, "sw-a", "1/0/5")
    assert found == [("sw-b", "1/0/9")] and r["excluded"] == []
    assert r["candidates"][0]["reach_known"]


def test_vlan_reach_takes_the_narrower_end_of_an_uplink(net):
    _uplink(net)
    net.conn.execute("DELETE FROM port_vlans WHERE device = 'sw-b' AND interface = '1/0/48'")
    net.conn.execute("DELETE FROM port_vlans WHERE device = 'sw-a' AND interface = '1/0/48' "
                     "AND vid = 40")
    net.port("sw-b", "1/0/7")
    net.vlans("sw-b", "1/0/7", 1, ALL)
    r, found = _found(net.conn)
    assert found == [] and r["excluded"][0]["missing"] == [40]
    # neither end known: the uplink passes everything
    net.conn.execute("DELETE FROM port_vlans WHERE interface = '1/0/48'")
    assert _found(net.conn)[1] == [("sw-b", "1/0/7")]


def test_unknown_vlan_reach_is_kept_and_marked(net):
    net.port("sw-b", "1/0/7")
    net.vlans("sw-b", "1/0/7", 1, ALL)
    r, found = _found(net.conn)
    assert found == [("sw-b", "1/0/7")] and not r["candidates"][0]["reach_known"]
    assert {"text": "VLAN reach unknown: no cable from sw-b to another switch is known",
            "warn": True} in r["candidates"][0]["notes"]


@pytest.fixture()
def fabric(net):
    """sw-a <-> sw-b carries 1u 20, 30; sw-b <-> sw-c and sw-b <-> fw1
    carry 40 as well. hv1 vmnic1 is cabled to sw-a 1/0/2, an access port
    in VLAN 40."""
    c = net.conn
    for name, role in (("sw-c", "switch"), ("fw1", "firewall")):
        net.ids[name] = db.upsert_device(c, name=name, source="test", role=role,
                                         status="up")
    _uplink(net, "sw-a", "sw-b", tagged=(20, 30))
    _uplink(net, "sw-b", "sw-c", port="1/0/47")
    net.port("sw-b", "1/0/46", oper="up", speed=G10)
    net.vlans("sw-b", "1/0/46", 1, ALL)
    net.port("fw1", "igb1", oper="up", speed=G10)
    db.upsert_link(c, a_device="sw-b", a_interface="1/0/46", b_device="fw1",
                   b_interface="igb1", source="lldp")
    net.port("hv1", "vmnic1")
    net.port("sw-a", "1/0/2", last_speed_bps=G1)
    net.vlans("sw-a", "1/0/2", 40)
    db.upsert_link(c, a_device="sw-a", a_interface="1/0/2", b_device="hv1",
                   b_interface="vmnic1", source="declared")
    for dev in ("sw-b", "sw-c"):
        net.port(dev, "1/0/9", rated_speed_bps=G1)
        net.vlans(dev, "1/0/9", 40)
    return net


def test_vlan_reach_walks_a_path_from_the_targets_switch(fabric):
    """sw-b has VLAN 40 on its cables to sw-c and the firewall, but not on
    the one to sw-a, where the target is: 40 doesn't get from sw-a to sw-b,
    nor on to sw-c. A union of each switch's cables kept both."""
    r, found = _found(fabric.conn, "hv1", "vmnic1")
    assert found == []
    assert [(e["device"], e["count"], e["missing"], e["reason"]) for e in r["excluded"]] == [
        ("sw-b", 1, [40], "VLAN 40 doesn't reach sw-b from sw-a over uplinks that are up"),
        ("sw-c", 1, [40], "VLAN 40 doesn't reach sw-c from sw-a over uplinks that are up")]
    # with 40 on sw-a <-> sw-b, it reaches sw-c two hops on
    for dev in ("sw-a", "sw-b"):
        fabric.vlans(dev, "1/0/48", tagged=(40,))
    r, found = _found(fabric.conn, "hv1", "vmnic1")
    assert found == [("sw-b", "1/0/9"), ("sw-c", "1/0/9")] and r["excluded"] == []
    assert all(c["reach_known"] for c in r["candidates"])


def test_a_firewall_doesnt_carry_vlans_between_switches(fabric):
    """sw-a reaches sw-b only through the firewall: a VLAN on both of its
    cables is routed there, not carried, so sw-b's reach isn't walked."""
    c = fabric.conn
    c.execute("DELETE FROM links WHERE a_interface = '1/0/48'")
    fabric.port("sw-a", "1/0/45", oper="up", speed=G10)
    fabric.vlans("sw-a", "1/0/45", 1, ALL)
    fabric.port("fw1", "igb2", oper="up", speed=G10)
    db.upsert_link(c, a_device="sw-a", a_interface="1/0/45", b_device="fw1",
                   b_interface="igb2", source="lldp")
    r, found = _found(c, "hv1", "vmnic1")
    # sw-a has no cable to another switch now: unknown, kept, and marked
    assert found == [("sw-b", "1/0/9"), ("sw-c", "1/0/9")]
    assert {"text": "VLAN reach unknown: no cable from sw-a to another switch is known",
            "warn": True} in r["candidates"][0]["notes"]


def test_a_dead_module_with_the_only_uplink_still_offers_the_other_switch(net):
    """Module 1/2 of sw-a died with hv1's trunk uplink and the only cable to
    sw-b. sw-b's free trunk port is what the operator needs: the dead cable
    carried every VLAN there, so it's offered first, with the context."""
    c = net.conn
    net.port("hv1", "vmnic1")
    net.port("sw-a", "1/2/1", last_speed_bps=G10)
    net.vlans("sw-a", "1/2/1", 1, ALL)
    db.upsert_link(c, a_device="sw-a", a_interface="1/2/1", b_device="hv1",
                   b_interface="vmnic1", source="declared")
    for dev, uplink in (("sw-a", "1/2/2"), ("sw-b", "1/0/48")):
        net.port(dev, uplink, last_speed_bps=G10)
        net.vlans(dev, uplink, 1, ALL)
    c.execute("INSERT INTO known_cables VALUES ('sw-a', '1/2/2', 'sw-b', '1/0/48', 0, 0, NULL)")
    net.port("sw-b", "1/0/9", rated_speed_bps=G10)
    net.vlans("sw-b", "1/0/9", 1, ALL)
    r, found = _found(c, "hv1", "vmnic1")
    assert found == [("sw-b", "1/0/9")] and r["excluded"] == []
    b = r["candidates"][0]
    assert b["tier"] == 0 and b["reach_known"] and b["match"] == "exact"
    assert {"text": "sw-a's uplinks are down", "warn": True} in b["notes"]
    # sw-a's own spare on a working module says so too
    net.port("sw-a", "1/0/9", rated_speed_bps=G10)
    net.vlans("sw-a", "1/0/9", 1, ALL)
    r, found = _found(c, "hv1", "vmnic1")
    assert found == [("sw-a", "1/0/9"), ("sw-b", "1/0/9")]
    assert {"text": "sw-a's uplinks are down", "warn": True} in r["candidates"][0]["notes"]
    # a VLAN the dead cable didn't carry has no way to sw-b
    c.execute("DELETE FROM port_vlans WHERE device = 'sw-a' AND interface = '1/2/2' "
              "AND vid = 40")
    r, found = _found(c, "hv1", "vmnic1")
    assert found == [("sw-a", "1/0/9")]
    assert r["excluded"] == [{"device": "sw-b", "count": 1, "missing": [40],
                              "reason": "sw-b's uplinks are down"}]
    # with an uplink that's up, the target's switch walks as usual
    _uplink(net, port="1/0/47")
    r, found = _found(c, "hv1", "vmnic1")
    assert found == [("sw-a", "1/0/9"), ("sw-b", "1/0/9")] and r["excluded"] == []
    assert not any("down" in n["text"] for n in r["candidates"][0]["notes"])


def _sw_c(net):
    net.ids["sw-c"] = db.upsert_device(net.conn, name="sw-c", source="test",
                                       role="switch", status="up")


@pytest.mark.parametrize("gone", ["port", "switch"])
def test_an_uplink_through_a_switch_thats_down_carries_nothing(net, gone):
    """sw-c hangs off sw-b alone: when sw-b's end of their cable is down,
    or sw-b stops reporting, sw-c's uplinks are down."""
    _sw_c(net)
    _uplink(net)
    _uplink(net, "sw-b", "sw-c", port="1/0/47")
    net.port("sw-c", "1/0/7", rated_speed_bps=G10)
    net.vlans("sw-c", "1/0/7", 1, ALL)
    assert _found(net.conn)[1] == [("sw-c", "1/0/7")]
    if gone == "port":
        net.port("sw-b", "1/0/47", oper="down")
    else:
        net.conn.execute("UPDATE devices SET last_seen = last_seen - 3 * 3600 "
                         "WHERE name = 'sw-b'")
    r, found = _found(net.conn)
    assert found == [] and [e["reason"] for e in r["excluded"]] == ["sw-c's uplinks are down"]


def test_a_cut_off_target_switch_walks_from_its_neighbors(net):
    """sw-a, the target's switch, is cut off (or dead). VLANs walk from the
    switches its cables carried them to, over uplinks that are up."""
    _sw_c(net)
    _uplink(net)
    net.port("sw-a", "1/0/48", oper="down")
    _uplink(net, "sw-b", "sw-c", port="1/0/47")
    net.port("sw-c", "1/0/7", rated_speed_bps=G10)
    net.vlans("sw-c", "1/0/7", 1, ALL)
    r, found = _found(net.conn)
    assert found == [("sw-c", "1/0/7")] and r["candidates"][0]["reach_known"]
    # sw-c <-> sw-b lacks VLAN 40, which got to sw-b alone
    net.conn.execute("DELETE FROM port_vlans WHERE device = 'sw-c' AND interface = '1/0/47' "
                     "AND vid = 40")
    r, found = _found(net.conn)
    assert found == [] and r["excluded"][0]["missing"] == [40]


def _dead_core(net, island):
    """sw-a is down. Its cable to sw-b carried 1u 20, 30, 40; sw-b's
    uplink to sw-c, which is up, carries 40 unless it's an `island`."""
    _sw_c(net)
    _uplink(net)
    _uplink(net, "sw-b", "sw-c", port="1/0/47", tagged=(20, 30) if island else ALL)
    net.port("sw-b", "1/0/48", oper="down")
    net.port("sw-b", "1/0/9", rated_speed_bps=G10)
    net.vlans("sw-b", "1/0/9", 1, ALL)
    net.conn.execute("UPDATE devices SET status = 'down' WHERE name = 'sw-a'")


def test_a_dead_target_switchs_neighbor_takes_a_vlan_that_goes_no_further(net):
    """The main outage: the target's whole switch is dead. Its cable carried
    VLAN 40 to sw-b, where 40 ends: the VLAN's other ports may be there, so
    a sw-b spare is kept, with reach known."""
    _dead_core(net, island=True)
    r, found = _found(net.conn, "hv1", "vmnic0")
    assert found == [("sw-b", "1/0/9")] and r["excluded"] == []
    assert r["candidates"][0]["reach_known"] and r["candidates"][0]["tier"] == 0


def test_a_dead_target_switch_keeps_a_spare_its_vlans_reach(net):
    _dead_core(net, island=False)
    r, found = _found(net.conn, "hv1", "vmnic0")
    assert found == [("sw-b", "1/0/9")] and r["candidates"][0]["reach_known"]
    # a VLAN that sw-a's cable never carried to sw-b is no reach either
    net.conn.execute("DELETE FROM port_vlans WHERE device = 'sw-a' AND interface = '1/0/48' "
                     "AND vid = 40")
    r, found = _found(net.conn, "hv1", "vmnic0")
    assert found == []
    assert r["excluded"] == [{
        "device": "sw-b", "count": 1, "missing": [40],
        "reason": "sw-a's uplinks are down, and VLAN 40 doesn't reach sw-b from the "
                  "neighbors of sw-a that carried it"}]


def test_with_no_cable_from_the_target_switch_a_vlan_must_leave_the_spares(net):
    """Nothing says how sw-a connects: a spare's switch still has to send
    each VLAN out on an uplink that's up, or the VLAN stays there."""
    _sw_c(net)
    _uplink(net, "sw-b", "sw-c", tagged=(20, 30))
    net.port("sw-b", "1/0/9", rated_speed_bps=G10)
    net.vlans("sw-b", "1/0/9", 1, ALL)
    r, found = _found(net.conn)
    assert found == []
    assert r["excluded"][0]["reason"] == ("VLAN 40 goes no further than sw-b on "
                                          "uplinks that are up")
    net.vlans("sw-b", "1/0/48", tagged=(40,))
    net.vlans("sw-c", "1/0/48", tagged=(40,))
    r, found = _found(net.conn)
    assert found == [("sw-b", "1/0/9")] and not r["candidates"][0]["reach_known"]
    assert {"text": "VLAN reach unknown: no cable from sw-a to another switch is known",
            "warn": True} in r["candidates"][0]["notes"]


def test_a_vlan_filter_on_an_uplink_narrows_the_walk(net, clean_env):
    _uplink(net)
    net.port("sw-b", "1/0/7", rated_speed_bps=G10)
    net.vlans("sw-b", "1/0/7", 1, ALL)
    settings = type("S", (), {"vlan_filters": {("sw-b", "1/0/48"): {1, 20, 30}}})()
    r = spare_ports.spare_ports(net.conn, "sw-a", "1/0/1", settings)
    assert r["candidates"] == [] and r["excluded"][0]["missing"] == [40]


def test_a_mac_table_guess_doesnt_say_where_the_cable_ends(net):
    """Far-end exclusion takes stated cables only: an fdb-inference row
    from sw-a's uplink to sw-c, a switch behind sw-b, leaves sw-c's spares."""
    _sw_c(net)
    _uplink(net)
    net.port("sw-a", "1/0/48", oper="down", last_speed_bps=G10)
    _uplink(net, "sw-b", "sw-c", port="1/0/47")
    db.upsert_link(net.conn, a_device="sw-a", a_interface="1/0/48", b_device="sw-c",
                   b_interface="1/0/1", source="fdb-inference")
    for dev in ("sw-a", "sw-b", "sw-c"):
        net.port(dev, "1/0/9", rated_speed_bps=G10)
        net.vlans(dev, "1/0/9", 1, ALL)
    found = _found(net.conn, "sw-a", "1/0/48")[1]
    # sw-b is the stated far end; sw-c is a guess, and kept
    assert ("sw-b", "1/0/9") not in found and ("sw-a", "1/0/9") in found
    assert ("sw-c", "1/0/9") in found


def test_a_switch_whose_port_list_is_stale_is_counted_not_dropped(net):
    """sw-b is up, but its port list stopped coming: its ports are left
    out, and the list says so."""
    _uplink(net)
    net.port("sw-b", "1/0/7", rated_speed_bps=G10)
    net.vlans("sw-b", "1/0/7", 1, ALL)
    net.conn.execute("UPDATE interfaces SET last_seen = last_seen - 3 * 3600 "
                     "WHERE device_id = ?", (net.ids["sw-b"],))
    r, found = _found(net.conn)
    assert found == []
    assert r["excluded"] == [{"device": "sw-b", "count": 1, "missing": [],
                              "reason": "sw-b's port list is stale"}]


def test_a_described_module_mate_may_still_be_in_use(net, clean_env, monkeypatch):
    """A module mate ranks last, and its description still says it may be
    taken: the MCP tool reports both."""
    import contextlib
    from patchbay import mcp_server
    c = net.conn
    net.port("hv1", "vmnic1")
    net.port("sw-a", "1/2/1", last_speed_bps=G10)
    net.vlans("sw-a", "1/2/1", 1, ALL)
    db.upsert_link(c, a_device="sw-a", a_interface="1/2/1", b_device="hv1",
                   b_interface="vmnic1", source="declared")
    net.port("sw-a", "1/2/2", rated_speed_bps=G10, description="nas2 eth1")
    net.vlans("sw-a", "1/2/2", 1, ALL)
    c.commit()
    r, _ = _found(c, "hv1", "vmnic1")
    cand = r["candidates"][0]
    assert cand["tier"] == 2 and cand["may_be_in_use"]
    monkeypatch.setattr(mcp_server, "_read_only", lambda _: contextlib.nullcontext(c))
    out = mcp_server.spare_ports("hv1", "vmnic1")
    assert out.candidates[0].may_be_in_use and out.candidates[0].same_module_as_target


def test_a_lag_member_is_no_spare(net):
    net.port("sw-b", "1/0/23", rated_speed_bps=G10)
    net.vlans("sw-b", "1/0/23", 1, ALL)       # the LAG's VLANs, on its member
    net.conn.execute("INSERT INTO port_roles VALUES ('sw-b', '1/0/23', 'lag-member', "
                     "'member of lag 1', 'oxidized')")
    assert _found(net.conn)[1] == []


@pytest.mark.parametrize("role, detail, reason", [
    ("vlans-hidden", "GVRP", "sw-a 1/0/1 can carry VLANs that its config doesn't show (GVRP)"),
    ("stacking", "a stack port", "sw-a 1/0/1 is a stack port"),
])
def test_a_target_whose_vlans_say_too_little_has_no_list(net, role, detail, reason):
    net.port("sw-b", "1/0/7")
    net.vlans("sw-b", "1/0/7", 1, ALL)
    net.conn.execute("INSERT INTO port_roles VALUES ('sw-a', '1/0/1', ?, ?, 'oxidized')",
                     (role, detail))
    r, found = _found(net.conn)
    assert found == [] and r["reason"].startswith(reason)


@pytest.mark.parametrize("role, detail, note", [
    ("monitor-src", "session 1 mirrored to 1/0/24",
     "1/0/1 is mirrored (session 1 mirrored to 1/0/24); a spare won't be"),
    ("lag-member", "member of lag 2",
     "1/0/1 is a member of lag 2; a spare carries its VLANs but isn't in the LAG"),
])
def test_target_notes(net, role, detail, note):
    net.conn.execute("INSERT INTO port_roles VALUES ('sw-a', '1/0/1', ?, ?, 'oxidized')",
                     (role, detail))
    assert {"text": note, "warn": True} in _found(net.conn)[0]["notes"]


def test_a_port_the_switch_no_longer_lists_is_no_spare(net):
    net.port("sw-b", "1/0/5", rated_speed_bps=G10)
    net.vlans("sw-b", "1/0/5", 1, ALL)
    assert _found(net.conn)[1] == [("sw-b", "1/0/5")]
    net.conn.execute("UPDATE interfaces SET last_seen = last_seen - 86400 "
                     "WHERE name = '1/0/5'")
    assert _found(net.conn)[1] == []


def test_a_remembered_stated_cable_outranks_a_mac_table_guess(net):
    """The LLDP row expired; link-down remembers the cable. A MAC-table
    uplink row elsewhere is a weaker answer."""
    c = net.conn
    net.port("hv1", "vmnic1")
    net.port("sw-a", "1/0/2", last_speed_bps=G10)
    net.vlans("sw-a", "1/0/2", 1, (20, 30))
    net.port("sw-b", "1/0/9", oper="up", speed=G10)
    net.vlans("sw-b", "1/0/9", 1, (20,))
    c.execute("INSERT INTO known_cables VALUES ('hv1', 'vmnic1', 'sw-a', '1/0/2', 0, 0, NULL)")
    db.upsert_link(c, a_device="sw-b", a_interface="1/0/9", b_device="hv1",
                   b_interface="vmnic1", source="fdb-uplink")
    assert _found(c, "hv1", "vmnic1")[0]["target"] == ("sw-a", "1/0/2")
    assert link_sources.read(c).by_trust.index(link_sources.KNOWN_CABLE) == 3


def test_the_vlan_filter_narrows_a_spare(net, clean_env):
    """You say sw-b 1/0/7 passes only 1 and 20 (PATCHBAY_VLAN_FILTER); its
    config says more."""
    from types import SimpleNamespace
    net.port("sw-b", "1/0/7", rated_speed_bps=G10)
    net.vlans("sw-b", "1/0/7", 1, ALL)
    assert _found(net.conn)[1] == [("sw-b", "1/0/7")]
    settings = SimpleNamespace(vlan_filters={("sw-b", "1/0/7"): {1, 20}})
    assert spare_ports.spare_ports(net.conn, "sw-a", "1/0/1", settings)["candidates"] == []
    # and the target's own: then 1/0/7 covers it
    settings.vlan_filters[("sw-a", "1/0/1")] = {1, 20}
    r = spare_ports.spare_ports(net.conn, "sw-a", "1/0/1", settings)
    assert r["vlans"]["tagged"] == [20] and r["vlans"]["text"] == "1u 20"
    assert [(c["port"], c["match"]) for c in r["candidates"]] == [("1/0/7", "exact")]


def test_speed_wording_says_when_a_port_last_ran_slower_than_its_rating(net):
    net.port("sw-b", "1/0/7", rated_speed_bps=G10, last_speed_bps=G1)
    net.vlans("sw-b", "1/0/7", 1, ALL)
    c = _found(net.conn)[0]["candidates"][0]
    assert c["speed_fit"] == "fast_enough"
    assert {"text": "10G port, last ran at 1G", "warn": True} in c["notes"]


# --- from real config text ----------------------------------------------------

NETGEAR_CFG = """\
mvrp
vlan database
vlan 20,30,40,103
exit
interface 1/0/1
switchport mode trunk
switchport trunk allowed vlan 1,20,30,40
exit
interface 1/0/2
switchport mode trunk
switchport trunk allowed vlan 1,20,30,40,103
exit
interface 1/0/3
switchport mode trunk
switchport trunk allowed vlan 1,20,30,40
exit
interface lag 1
switchport mode trunk
switchport trunk allowed vlan 1,20,30,40
exit
interface 1/0/23
addport lag 1
exit
interface 1/0/24
switchport mode trunk
switchport trunk allowed vlan 1,20,30,40
mvrp
exit
interface 1/0/48
switchport mode trunk
switchport trunk allowed vlan 1,20,30,40,103
exit
"""

IRONWARE_CFG = """\
stack unit 1
  module 1 icx7250-48-port-management-module
  module 2 icx7250-sfp-plus-8port-80g-module
  stack-port 1/2/8
  stack enable
!
vlan 1 name DEFAULT-VLAN by port
!
vlan 20 name srv by port
 tagged ethe 1/2/1 to 1/2/7
!
vlan 30 name iot by port
 tagged ethe 1/2/1 to 1/2/7
!
vlan 40 name wifi by port
 tagged ethe 1/2/1 to 1/2/7
!
vlan 103 name stor by port
 tagged ethe 1/2/4
!
lag "hv9" dynamic id 1
 ports ethe 1/2/6 to 1/2/7
 deploy
!
interface ethernet 1/2/1
 dual-mode 20
!
interface ethernet 1/2/2
 dual-mode 20
!
interface ethernet 1/2/3
 dual-mode 30
!
"""


def _seed_from_config(conn, dev, ports, parser, text):
    """Ports as LibreNMS lists them, and VLANs and roles as the Oxidized
    collector stores what the parser read."""
    names, rows, roles = parser(text)
    if parser is parse_ironware:   # the collector's default-VLAN fill
        untagged = {i for i, v, t in rows if not t and v != 1}
        rows += [(p, 1, False) for p, *_ in ports if p not in untagged]
    for i, v, t in rows:
        conn.execute("INSERT OR REPLACE INTO port_vlans VALUES (?, ?, ?, ?, 'oxidized')",
                     (dev, i, v, int(t)))
    for i, role, detail in roles:
        conn.execute("INSERT OR REPLACE INTO port_roles VALUES (?, ?, ?, ?, 'oxidized')",
                     (dev, i, role, detail))
    did = db.upsert_device(conn, name=dev, source="test", role="switch", status="up")
    for name, oper in ports:
        db.upsert_interface(conn, device_id=did, name=name, oper_status=oper,
                            admin_status="up", speed_bps=G10 if oper == "up" else None,
                            rated_speed_bps=G10)


def test_spares_from_real_netgear_and_fastiron_configs(conn):
    """The parsers' rows, not hand-seeded ones: an M4300 whose hypervisor
    port 1/0/1 died, a FastIron whose dual-mode trunks carry VLAN 20
    native, joined by 1/0/48 <-> 1/2/5. Neither config's LAG member,
    MVRP port, or stack port is offered."""
    _seed_from_config(conn, "sw-ng", [("1/0/1", "down"), ("1/0/2", "down"),
                                      ("1/0/3", "down"), ("1/0/23", "down"),
                                      ("1/0/24", "down"), ("1/0/48", "up")],
                      parse_netgear, NETGEAR_CFG)
    _seed_from_config(conn, "sw-fi", [(f"ethernet1/2/{n}", "up" if n == 5 else "down")
                                      for n in range(1, 9)],
                      parse_ironware, IRONWARE_CFG)
    hv = db.upsert_device(conn, name="hv1", source="test", role="hypervisor", status="up")
    db.upsert_interface(conn, device_id=hv, name="vmnic0", oper_status="down")
    db.upsert_link(conn, a_device="sw-ng", a_interface="1/0/1", b_device="hv1",
                   b_interface="vmnic0", source="declared")
    db.upsert_link(conn, a_device="sw-ng", a_interface="1/0/48", b_device="sw-fi",
                   b_interface="ethernet1/2/5", source="lldp")
    conn.execute("UPDATE interfaces SET last_speed_bps = ? WHERE name = '1/0/1'", (G10,))
    r = spare_ports.spare_ports(conn, "hv1", "vmnic0")
    assert r["target"] == ("sw-ng", "1/0/1")
    assert (r["vlans"]["untagged"], r["vlans"]["tagged"]) == ([1], [20, 30, 40])
    # sw-fi's dual-mode trunks are native 20, not 1: only 1/2/4 is native 1
    assert [(c["device"], c["port"], c["match"], c["adds"]) for c in r["candidates"]] == [
        ("sw-ng", "1/0/3", "exact", []), ("sw-fi", "ethernet1/2/4", "superset", [103]),
        ("sw-ng", "1/0/2", "superset", [103])]
    assert r["excluded"] == []
    # VLAN 103 is in 1/2/4's config, but the uplink to sw-fi doesn't carry it
    r = spare_ports.spare_ports(conn, "sw-ng", "1/0/2")
    assert r["candidates"] == []
    assert [(e["device"], e["count"], e["missing"]) for e in r["excluded"]] == [
        ("sw-fi", 1, [103])]
    fi = spare_ports.spare_ports(conn, "sw-fi", "ethernet1/2/1")
    assert (fi["vlans"]["untagged"], fi["vlans"]["tagged"]) == ([20], [30, 40])
    # 1/2/2 is its twin; 1/2/4 is native 1; 1/2/6-7 are the LAG; 1/2/8 stacks
    assert [(c["port"], c["match"]) for c in fi["candidates"]] == [("ethernet1/2/2", "exact")]


def test_a_fastiron_lag_named_by_id_carries_its_vlans(conn):
    """FastIron 8.0.61 and later: `tagged lag 1` puts VLAN 20 on the LAG's
    members. A member of a LAG that no VLAN names gets only the default
    VLAN from the fill, which isn't what it carries: no list for it."""
    _seed_from_config(conn, "sw-fi", [(f"ethernet1/2/{n}", "down") for n in range(1, 6)],
                      parse_ironware, """\
vlan 1 name DEFAULT-VLAN by port
!
vlan 20 name srv by port
 tagged ethe 1/2/5 lag 1
!
lag up1 dynamic id 1
 ports ethe 1/2/1 to 1/2/2
 deploy
!
lag up2 dynamic id 2
 ports ethe 1/2/3
 deploy
!
""")
    r = spare_ports.spare_ports(conn, "sw-fi", "ethernet1/2/1")
    assert (r["vlans"]["untagged"], r["vlans"]["tagged"]) == ([1], [20])
    assert [(c["port"], c["match"]) for c in r["candidates"]] == [("ethernet1/2/5", "exact")]
    r = spare_ports.spare_ports(conn, "sw-fi", "ethernet1/2/3")
    assert r["reason"] == ("sw-fi ethernet1/2/3 can carry VLANs that its config doesn't "
                           "show (a member of a LAG that no VLAN line names), so what a spare "
                           "must carry isn't known")


# --- the demo network: Device page, snapshot, MCP -------------------------------

@pytest.fixture()
def demo_db(clean_env, tmp_path):
    from patchbay import demo
    path = tmp_path / "test.db"
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    demo.seed(c)
    c.commit()
    c.close()
    return path


def test_the_demo_shows_spares_for_its_hypervisor_uplinks(demo_db):
    c = sqlite3.connect(demo_db)
    c.row_factory = sqlite3.Row
    r = spare_ports.spare_ports(c, "hyp2", "vmnic1")
    assert r["target"] == ("core1", "1/0/4")
    assert [(x["port"], x["match"], x["speed_fit"]) for x in r["candidates"]] == [
        ("1/0/22", "exact", "fast_enough"), ("1/0/21", "superset", "fast_enough"),
        ("e1/0/11", "superset", "slower")]
    r = spare_ports.spare_ports(c, "core1", "1/0/1")
    assert [x["port"] for x in r["candidates"]] == ["1/0/21", "e1/0/11"]


def test_device_page_toggles_the_spares_of_a_cabled_port(clean_env, demo_db):
    from fastapi.testclient import TestClient

    from patchbay import web
    with TestClient(web.app) as client:
        page = client.get("/device/core1").text
        hyp = client.get("/device/hyp2").text
        bare = client.get("/device/nas1").text
    assert "<th title=\"free ports elsewhere that carry a cabled port's VLANs\">Spares</th>" in page
    # a toggle on each cabled port, with its count; none on an idle one
    assert re.search(r'class="sp" data-if="1/0/1"[^>]*>2</a>', page)
    assert 'class="sp" data-if="1/0/21"' not in page
    tpl = page.split('<template id="sptemplates">')[1].split("</template>")[0]
    assert '<tr class="sprow" data-if="1/0/1">' in tpl
    assert 'href="/device/core1#port-1/0/21"' in tpl
    assert "2.5G, slower than 10G" in tpl
    # a hypervisor NIC's spares are its switch port's, and say so
    htpl = hyp.split('<template id="sptemplates">')[1].split("</template>")[0]
    assert "vmnic1 is cabled to core1 1/0/4, which" in htpl
    assert "/device/core1#port-1/0/22" in htpl
    # the poll refresh waits while a spares row is open
    assert ".graphrow, .eprow, .sprow" in page
    assert "Spares</th>" in bare   # nas1 lan1 has a declared cable


def test_snapshot_lists_spares_offline_and_caps_them(clean_env, demo_db, monkeypatch):
    from patchbay import snapshot
    from patchbay.config import load_settings
    monkeypatch.setattr(spare_ports, "SNAPSHOT_LIMIT", 1)
    html = snapshot.generate(load_settings())
    core1 = html.split('<section class="dev" id="dev-core1">')[1].split("</section>")[0]
    assert "Spare ports for" in core1 and "free ports that carry the same VLANs" in core1
    # a spare links to its device's section, never to a live page
    assert '<a href="#dev-core1">core1</a> 1/0/21' in core1
    assert "/device/" not in core1
    assert "and 1 more, ranked lower" in core1
    hyp2 = html.split('<section class="dev" id="dev-hyp2">')[1].split("</section>")[0]
    assert "Spare ports" not in hyp2   # its NICs' spares are under core1


def test_mcp_spare_ports_tool(clean_env, demo_db):
    from patchbay import mcp_server
    out = mcp_server.spare_ports("HYP2", "vmnic1")
    assert out.device_found and out.alias_of == "hyp2" and out.port_found
    assert (out.target_device, out.target_port, out.via_cable) == ("core1", "1/0/4", True)
    assert out.target_vlans.untagged == [1] and out.target_vlans.tagged == [20, 103]
    assert out.target_speed_bps == G10 and out.target_speed_from == "rated"
    assert out.reason is None and out.candidate_count == 3 and not out.truncated
    first, sup, slow = out.candidates
    assert (first.device, first.port, first.match, first.speed_fit) == (
        "core1", "1/0/22", "exact", "fast_enough")
    assert sup.adds_tagged == [30, 40, 199] and sup.same_device
    assert slow.speed_fit == "slower" and slow.vlans.config_backup_old
    assert "VLANs come from a backup 3 d old" in slow.why
    assert out.target_notes == [] and out.excluded == []
    none = mcp_server.spare_ports("core1", "1/0/9")
    assert none.candidates == [] and "aren't known" in none.reason


def test_mcp_spare_ports_caps_its_list(clean_env, demo_db, monkeypatch):
    from patchbay import mcp_server
    monkeypatch.setattr(mcp_server, "SPARE_LIMIT", 1)
    out = mcp_server.spare_ports("core1", "1/0/1")
    assert out.candidate_count == 2 and len(out.candidates) == 1 and out.truncated


@pytest.mark.parametrize("name", ["management", "Management1", "mgmt0", "OOB", "Mgmt 0/0"])
def test_a_management_port_is_no_spare(net, name):
    net.port("sw-b", name)
    net.vlans("sw-b", name, 1, ALL)
    net.port("sw-b", "1/0/7")
    net.vlans("sw-b", "1/0/7", 1, ALL)
    assert _found(net.conn)[1] == [("sw-b", "1/0/7")]


@pytest.mark.parametrize("descr", ["esx1-mgmt", "ilo-oob", "mgmt", "Management 1"])
def test_a_data_port_described_as_management_is_still_a_spare(net, descr):
    # a description names what the port cables to, not what the port is
    net.port("sw-b", "1/0/7", description=descr)
    net.vlans("sw-b", "1/0/7", 1, ALL)
    assert _found(net.conn)[1] == [("sw-b", "1/0/7")]
    from patchbay.ports import is_management
    assert not is_management("1/0/7") and not is_management("Ethernet1")


def test_device_page_drops_the_spares_column_when_no_listed_port_has_spares(clean_env, demo_db):
    from fastapi.testclient import TestClient

    from patchbay import web
    with TestClient(web.app) as client:
        full = client.get("/device/core1").text
        listed = set(re.findall(r'class="sp" data-if="([^"]+)"', full))
        assert listed
        marks = ",".join("?" * len(listed))
        conn = sqlite3.connect(demo_db)
        conn.execute(f"UPDATE interfaces SET last_seen = 0 WHERE name IN ({marks})",
                     tuple(listed))
        conn.commit()
        conn.close()
        gone = client.get("/device/core1?hide_unseen=1").text
        conn = sqlite3.connect(demo_db)
        conn.row_factory = sqlite3.Row
        page = device_view.device_page(conn, "core1", {})
        # the device still has spares: the filter alone took them off the list
        assert any(spare_ports.for_device(conn, page).values())
        conn.close()
    assert "Spares</th>" not in gone and 'class="sp"' not in gone
