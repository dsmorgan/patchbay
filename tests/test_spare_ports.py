"""Spare ports (#295): free ports that carry a cabled port's VLANs, on the
Device page, in the snapshot, and from the MCP tool."""

from __future__ import annotations

import json
import re
import sqlite3

import pytest

from patchbay import db, spare_ports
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
    assert {"text": "VLANs from a backup 3 d old", "warn": True} in r["candidates"][1]["notes"]
    # a backed-up source without a time reads as old too
    c.execute("DELETE FROM config_backups WHERE device = 'sw-b'")
    notes = _found(c)[0]["candidates"][1]["notes"]
    assert {"text": "VLANs from a backup of unknown time", "warn": True} in notes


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
    assert "VLANs from a backup 3 d old" in slow.why
    none = mcp_server.spare_ports("core1", "1/0/9")
    assert none.candidates == [] and "aren't known" in none.reason


def test_mcp_spare_ports_caps_its_list(clean_env, demo_db, monkeypatch):
    from patchbay import mcp_server
    monkeypatch.setattr(mcp_server, "SPARE_LIMIT", 1)
    out = mcp_server.spare_ports("core1", "1/0/1")
    assert out.candidate_count == 2 and len(out.candidates) == 1 and out.truncated
