"""Page smoke + graceful degradation: every page renders on an empty DB (no
collector has ever run) and on a small synthetic model; missing integrations
shrink features, never 500."""

import re
import sqlite3
import time
from contextlib import closing

import httpx
import pytest
from fastapi.testclient import TestClient

from patchbay import db as pdb

PAGES = ["/", "/alerts", "/ports", "/clients", "/guests", "/topology",
         "/vlans", "/drift", "/patchpanel", "/ops", "/snapshots",
         "/settings"]


@pytest.fixture()
def client(clean_env):
    import patchbay.web as web
    return TestClient(web.app)


def seed(db_path):
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    pdb.init(c)
    sid = pdb.upsert_device(c, name="sw1", source="librenms", role="switch",
                            vendor="ExampleSwitch 24", mgmt_ip="192.0.2.2",
                            status="up")
    pdb.upsert_device(c, name="fw1", source="opnsense", role="firewall",
                      os="opnsense 26.1", mgmt_ip="192.0.2.1", status="up")
    hid = pdb.upsert_device(c, name="hyp1", source="vsphere", role="hypervisor",
                            status="up", cpus=8, mem_bytes=32 * 2 ** 30)
    pdb.upsert_device(c, name="vm-a", source="vsphere", role="vm",
                      parent="hyp1", status="up")
    pdb.upsert_interface(c, device_id=sid, name="1/0/1", oper_status="up",
                         speed_bps=10_000_000_000, description="uplink [3]")
    pdb.upsert_interface(c, device_id=hid, name="vmnic0", oper_status="up",
                         speed_bps=10_000_000_000)
    pdb.upsert_link(c, a_device="sw1", a_interface="1/0/1", b_device="hyp1",
                    b_interface="vmnic0", source="lldp")
    pdb.upsert_subnet(c, cidr="192.0.2.0/24", source="phpipam", vlan=24)
    c.execute("INSERT INTO vlans (vid, name, source) VALUES (24, 'lab', 'phpipam')")
    c.commit(); c.close()


def test_all_pages_render_on_empty_db(client):
    for p in PAGES:
        assert client.get(p).status_code == 200, p
    assert client.get("/device/nothing").status_code == 404


def test_all_pages_render_on_seeded_db(clean_env, tmp_path, client):
    seed(str(tmp_path / "test.db"))
    for p in PAGES + ["/device/sw1", "/device/hyp1", "/device/fw1"]:
        r = client.get(p)
        assert r.status_code == 200, (p, r.status_code)
    assert "sw1" in client.get("/").text
    assert "vm-a" in client.get("/device/hyp1").text  # guests listed


def test_pages_carry_a_header(clean_env, tmp_path, client):
    # every shell page uses the page-header slot: a <header class="page">
    # with an <h1> matching the rail's name for that page (NAV, or the
    # device name for a drill-down) — and none of the old top-bar crumbs
    seed(str(tmp_path / "test.db"))
    expect_h1 = {
        "/": "Overview",
        "/alerts": "Alerts",
        "/ports": "All ports",
        "/clients": "All AP clients",
        "/guests": "All VMs",
        "/topology": "Topology",
        "/vlans": "VLANs",
        "/drift": "Drift",
        "/patchpanel": "Patch panels",
        "/ops": "Ops", "/settings": "Settings",
        "/snapshots": "Snapshots",
        "/device/sw1": "sw1",
    }
    old_crumbs = ["/ vlans", "/ drift", "/ ops", "/ patch panels", "/ configs"]
    for p in PAGES + ["/device/sw1"]:
        body = client.get(p).text
        assert '<header class="page">' in body, p
        assert f"<h1>{expect_h1[p]}</h1>" in body, p
        for crumb in old_crumbs:
            assert crumb not in body, (p, crumb)


def test_configs_page_degrades_without_oxidized(client):
    # OXIDIZED_URL unset: the page must render a "not configured" state
    r = client.get("/configs")
    assert r.status_code == 200
    # says where to add a source, with no container setup on the page
    assert "No config history yet" in r.text and "compose" not in r.text


def test_graph_validates_gtype(client):
    assert client.get("/graph?device=sw1&gtype=../../etc").status_code in (400, 404)


def test_device_alias_redirects(clean_env, tmp_path, client):
    seed(str(tmp_path / "test.db"))
    c = sqlite3.connect(str(tmp_path / "test.db"))
    c.execute("INSERT INTO aliases (alias, canonical) VALUES ('sw1.example.lan', 'sw1')")
    c.commit(); c.close()
    r = client.get("/device/sw1.example.lan", follow_redirects=False)
    assert r.status_code in (302, 307) and "/device/sw1" in r.headers["location"]


def test_positions_api_validation(client):
    assert client.post("/api/positions", json={"name": "x", "x": "abc", "y": 1}
                       ).status_code == 400
    assert client.post("/api/positions", content=b"junk",
                       headers={"content-type": "application/json"}).status_code == 400
    assert client.post("/api/positions", json={"name": "x", "x": 1, "y": 2}
                       ).status_code == 200


def test_positions_api_pin_then_unpin(clean_env, tmp_path, client):
    # shift-click unpin sends (null, null); with #97 it is the only request
    # a click makes, so it must clear exactly the pinned row
    db_path = str(tmp_path / "test.db")

    def rows():
        c = sqlite3.connect(db_path)
        try:
            return c.execute("SELECT name, x, y FROM positions").fetchall()
        finally:
            c.close()

    assert client.post("/api/positions", json={"name": "sw1", "x": 10.5, "y": 20}
                       ).status_code == 200
    assert rows() == [("sw1", 10.5, 20.0)]
    assert client.post("/api/positions", json={"name": "sw1", "x": None, "y": None}
                       ).status_code == 200
    assert rows() == []


def test_topology_click_is_not_a_drag_and_selection_keeps_the_view(client):
    # the map script is browser-verified (#97); these pin the two guards so a
    # refactor can't silently drop them: a drag needs real movement before
    # it pins, and selection repaints without the re-fit in applyFilters, as
    # do the view and its load and VLAN choices (#231)
    t = client.get("/topology").text
    assert "dragPrev.moved" in t and "CLICK_SLOP" in t
    assert 'REPAINT_ONLY = new Set(["sel", "ports", "chips", "view", "load", "vlan"])' in t
    # d3 reports active >= 1 during "drag", so the reheat must key off the
    # value captured at start, and a settle re-fits only when asked
    assert "dragPrev.active0" in t and "fitOnSettle" in t


def test_ops_renders_last_poll(clean_env, tmp_path, client):
    # the last-poll panel only renders when a poll has been recorded, so the
    # bare smoke test never exercised it (a Jinja error hid here once)
    import sqlite3

    c = sqlite3.connect(str(tmp_path / "test.db"))
    c.row_factory = sqlite3.Row
    pdb.init(c)
    pdb.save_last_poll(c, ["[ok]   librenms: 5 devices", "[fail] unifi: timeout"])
    c.commit(); c.close()
    t = client.get("/ops?tab=collect").text
    assert "Last poll:" in t
    assert "some sources failed" in t
    assert "[fail] unifi: timeout" in t


def test_ops_says_warnings_when_no_source_failed(clean_env, tmp_path, client):
    import sqlite3

    c = sqlite3.connect(str(tmp_path / "test.db"))
    c.row_factory = sqlite3.Row
    pdb.init(c)
    pdb.save_last_poll(c, ["[ok]   librenms: 5 devices", "[warn] devices: no SSH host key"])
    c.commit(); c.close()
    t = client.get("/ops?tab=collect").text
    assert "some sources failed" not in t
    assert '<span style="color: var(--warn)">the poll has warnings</span>' in t


def test_ops_snapshot_download_404s_before_first_snapshot(client):
    assert client.get("/ops/snapshot/latest").status_code == 404


def test_actions_refresh_their_live_regions(clean_env, client):
    # issue #19: after an action completes, _actions.html re-fetches the page
    # and swaps every [data-live] region by id. The regions render even when
    # empty, so the first snapshot / first poll has an element to land in.
    for rid, tab in (("lastpoll", "collect"), ("effconfig", "env")):
        assert f'id="{rid}" data-live' in client.get(f"/ops?tab={tab}").text, rid
    assert "patchbayRefreshLive" in client.get("/ops?tab=collect").text
    snaps = client.get("/snapshots").text
    assert "patchbayRefreshLive" in snaps
    for rid in ("snaplatest", "snapkept"):
        assert f'id="{rid}" data-live' in snaps, rid
    # act buttons stay outside every region — a swap would drop listeners
    assert 'data-live' not in snaps.split('<button class="go act"')[1].split(">")[0]


def test_ops_holds_no_settings_to_edit(client):
    body = client.get("/ops").text
    assert 'href="/settings"' in body and "Recent changes" not in body
    assert client.post("/ops/config", json={}).status_code in (404, 405)


def _graph(client, tmp_path):
    import json
    import re
    r = client.get("/topology")
    assert r.status_code == 200
    m = re.search(r"const graph = (\{.*?\});", r.text, re.S)
    assert m, "topology graph JSON not found in the page"
    return json.loads(m.group(1))


def test_redundant_wan_ports_share_one_cloud(clean_env, tmp_path, client):
    # two circuits from one provider: one cloud node, one edge per port
    seed(str(tmp_path / "test.db"))
    c = sqlite3.connect(str(tmp_path / "test.db"))
    for name in ("1/0/16", "1/0/17"):
        c.execute("INSERT INTO interfaces (device_id, name, oper_status) "
                  "SELECT id, ?, 'up' FROM devices WHERE name='sw1'", (name,))
    c.execute("INSERT INTO gateways (name, address, status, source, last_seen) "
              "VALUES ('WAN_GW', '192.0.2.254', 'Online', 'opnsense', ?)",
              (pdb.now(),))
    c.commit(); c.close()
    clean_env.setenv("PATCHBAY_WAN_NAME", "Fiber")
    clean_env.setenv("PATCHBAY_WAN_PORT", "sw1:1/0/16,sw1:1/0/17")
    g = _graph(client, tmp_path)
    assert [n["name"] for n in g["nodes"]].count("Fiber") == 1
    wan = [e for e in g["links"] if e["target"] == "Fiber"]
    assert sorted(e["alab"] for e in wan) == ["1/0/16", "1/0/17"]


def test_two_providers_get_their_own_clouds(clean_env, tmp_path, client):
    seed(str(tmp_path / "test.db"))
    c = sqlite3.connect(str(tmp_path / "test.db"))
    for name in ("1/0/16", "1/0/17"):
        c.execute("INSERT INTO interfaces (device_id, name, oper_status) "
                  "SELECT id, ?, 'up' FROM devices WHERE name='sw1'", (name,))
    c.execute("INSERT INTO gateways (name, address, status, source, last_seen) "
              "VALUES ('WAN_GW', '192.0.2.254', 'Online', 'opnsense', ?)",
              (pdb.now(),))
    c.commit(); c.close()
    clean_env.setenv("PATCHBAY_WAN_NAME", "Fiber,Cable")
    clean_env.setenv("PATCHBAY_WAN_PORT", "sw1:1/0/16,sw1:1/0/17")
    g = _graph(client, tmp_path)
    names = [n["name"] for n in g["nodes"]]
    assert "Fiber" in names and "Cable" in names
    # only one gateway is reported, so the second provider says so plainly
    cable = next(n for n in g["nodes"] if n["name"] == "Cable")
    assert cable["sub"] == "no gateway reported" and cable["status"] == "unknown"


def test_a_second_circuit_keeps_its_own_gateway(clean_env, tmp_path, client):
    # Fiber has two circuits, so Cable is the third, and so is its gateway
    seed(str(tmp_path / "test.db"))
    c = sqlite3.connect(str(tmp_path / "test.db"))
    for i, status in enumerate(("Online", "Offline", "Online"), 1):
        c.execute("INSERT INTO gateways (name, address, status, source, last_seen) "
                  "VALUES (?, ?, ?, 'opnsense', ?)",
                  (f"WAN{i}_GW", f"192.0.2.{250 + i}", status, pdb.now()))
    c.commit(); c.close()
    clean_env.setenv("PATCHBAY_WAN_NAME", "Fiber,Fiber,Cable")
    clean_env.setenv("PATCHBAY_WAN_PORT", "sw1:1/0/16,sw1:1/0/17,sw1:1/0/18")
    g = _graph(client, tmp_path)
    assert {n["name"]: n["sub"] for n in g["nodes"] if n["role"] == "cloud"} == {
        "Fiber": "WAN1_GW Online", "Cable": "WAN3_GW Online"}


def test_no_wan_evidence_draws_no_cloud(clean_env, tmp_path, client):
    # no declared landing port and no WAN gateway: patchbay has no evidence
    # the internet is reachable, so it doesn't draw it
    seed(str(tmp_path / "test.db"))
    g = _graph(client, tmp_path)
    assert not [n for n in g["nodes"] if n["role"] == "cloud"]


def test_mirror_port_is_labelled_not_treated_as_a_path(clean_env, tmp_path, client):
    seed(str(tmp_path / "test.db"))
    c = sqlite3.connect(str(tmp_path / "test.db"))
    c.execute("INSERT INTO interfaces (device_id, name, oper_status) "
              "SELECT id, '1/0/14', 'up' FROM devices WHERE name='sw1'")
    c.execute("INSERT INTO port_roles (device, interface, role, detail, source) "
              "VALUES ('sw1', '1/0/14', 'monitor-dst', 'session 1 mirrors vlan 1', "
              "'oxidized')")
    pdb.upsert_link(c, a_device="sw1", a_interface="1/0/14", b_device="hyp1",
                    b_interface="vmnic5", source="declared")
    c.commit(); c.close()
    g = _graph(client, tmp_path)
    e = next(e for e in g["links"] if e["alab"] == "1/0/14" or e["blab"] == "1/0/14")
    assert "monitor" in e["cls"] and "port mirror" in e["note"]
    assert "port mirror" in client.get("/device/sw1").text


def _no_vlan_port(path, role, port="1/0/1", *more):
    """sw1 carries VLANs 24 and 30, and `port` carries none."""
    seed(str(path))
    c = sqlite3.connect(str(path))
    c.executemany("INSERT INTO device_vlans (device, vid, source) VALUES (?, ?, 'qbridge')",
                  [("sw1", 24), ("sw1", 30), ("hyp1", 30)])
    c.execute("INSERT INTO port_roles (device, interface, role, detail, source) "
              "VALUES ('sw1', ?, ?, 'the reason', 'oxidized')", (port, role))
    for sql in more:
        c.execute(sql)
    c.commit(); c.close()


def _edge(graph, a, b):
    return next(e for e in graph["links"] if {e["source"], e["target"]} == {a, b})


@pytest.mark.parametrize("role, mode", [("routed", "routed"), ("no-vlan", "trunk")])
def test_a_link_with_a_port_that_carries_no_vlan_shows_none(
        clean_env, tmp_path, client, role, mode):
    """#285: an empty list, because the map reads null as any VLAN."""
    _no_vlan_port(tmp_path / "test.db", role)
    e = _edge(_graph(client, tmp_path), "sw1", "hyp1")
    assert e["vlans"] == []
    assert [m for m in (e["amode"], e["bmode"]) if m] == [mode]
    assert "no VLANs" in client.get("/topology").text
    # what you set yourself wins
    clean_env.setenv("PATCHBAY_VLAN_FILTER", "sw1:1/0/1=30")
    assert _edge(_graph(client, tmp_path), "sw1", "hyp1")["vlans"] == [30]
    # and so do a port's VLANs, if another source has them
    clean_env.delenv("PATCHBAY_VLAN_FILTER")
    c = sqlite3.connect(str(tmp_path / "test.db"))
    c.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
              "VALUES ('sw1', '1/0/1', 24, 0, 'test')")
    c.commit(); c.close()
    e = _edge(_graph(client, tmp_path), "sw1", "hyp1")
    assert e["vlans"] == [24] and "access" in (e["amode"], e["bmode"])


@pytest.mark.parametrize("role, far, want", [
    ("routed", [(30, 0)], [30]), ("routed", [(30, 1)], []), ("routed", [(24, 0), (30, 1)], [24]),
    ("no-vlan", [(30, 0)], [])])
def test_a_router_on_an_access_port_is_on_a_link_in_that_vlan(
        clean_env, tmp_path, client, role, far, want):
    _no_vlan_port(tmp_path / "test.db", role, "1/0/1", *[
        "INSERT INTO port_vlans (device, interface, vid, tagged, source) "
        f"VALUES ('hyp1', 'vmnic0', {vid}, {tagged}, 'oxidized')" for vid, tagged in far])
    assert _edge(_graph(client, tmp_path), "sw1", "hyp1")["vlans"] == want
    # or in the VLAN that you set for the access port
    clean_env.setenv("PATCHBAY_VLAN_FILTER", "hyp1:vmnic0=30")
    assert _edge(_graph(client, tmp_path), "sw1", "hyp1")["vlans"] == (
        [30] if role == "routed" else [])


@pytest.mark.parametrize("role", ["routed", "no-vlan"])
def test_what_is_behind_a_port_that_carries_no_vlan_gets_none_from_it(
        clean_env, tmp_path, client, role):
    """The address of a host isn't a reason to show a VLAN on the cable."""
    db_path = tmp_path / "test.db"
    _no_vlan_port(db_path, role, "1/0/7")
    clean_env.setenv("PATCHBAY_UNMANAGED", "Desk=sw1:1/0/8")
    c = sqlite3.connect(str(db_path))
    c.row_factory = sqlite3.Row
    pdb.upsert_link(c, a_device="sw1", a_interface="1/0/7", b_device="nas1",
                    b_interface="lan1", source="declared")
    c.execute("INSERT INTO endpoints (mac, ip, hostname, device, interface, source, last_seen) "
              "VALUES ('02:00:00:00:00:07', '192.0.2.77', 'nas1', 'sw1', '1/0/7', 'librenms', ?)",
              (pdb.now(),))
    pdb.upsert_device(c, name="Desk", source="declared", role="unmanaged-switch", status="up")
    pdb.upsert_link(c, a_device="sw1", a_interface="1/0/8", b_device="Desk",
                    b_interface="", source="declared")
    c.execute("INSERT INTO endpoints (mac, ip, hostname, device, interface, source, last_seen) "
              "VALUES ('02:00:00:00:00:08', '192.0.2.88', 'tv1', 'Desk', '', 'librenms', ?)",
              (pdb.now(),))
    c.commit()
    g = _graph(client, tmp_path)
    desk = lambda g: next(n for n in g["nodes"] if n["name"] == "Desk")["vlans"]
    assert _edge(g, "sw1", "nas1")["vlans"] == []
    assert desk(g) == [24]
    c.execute("UPDATE port_roles SET interface = '1/0/8'")
    c.commit(); c.close()
    g = _graph(client, tmp_path)
    assert _edge(g, "sw1", "nas1")["vlans"] == [24]
    assert desk(g) == [] and _edge(g, "sw1", "Desk")["vlans"] == []


@pytest.mark.parametrize("role, shown", [
    ("routed", '<span class="muted">routed</span>'), ("no-vlan", "trunk</span> no VLANs")])
def test_port_tables_say_that_a_port_carries_no_vlan(clean_env, tmp_path, client, role, shown):
    # its address doesn't make it an access port of the subnet's VLAN
    _no_vlan_port(tmp_path / "test.db", role, "1/0/1",
                  "UPDATE interfaces SET ip = '192.0.2.2' WHERE name = '1/0/1'",
                  "INSERT INTO interfaces (device_id, name, oper_status) "
                  "SELECT id, '1/0/1', 'up' FROM devices WHERE name = 'fw1'")
    for page in ("/device/sw1", "/ports"):
        text = client.get(page).text
        assert shown in text and "running-config: the reason" in text
        assert "port mirror" not in text and "mirrored" not in text
    assert "the reason" not in client.get("/device/fw1").text    # another device's port


@pytest.mark.parametrize("age_h, old", [(2, False), (30, False), (40, True), (None, True)])
def test_port_tables_say_when_the_vlans_were_backed_up(clean_env, tmp_path, client,
                                                       age_h, old):
    """#297: the backup's time on the device page and in each 802.1Q
    cell's tooltip, marked once it's over 36 hours old or unknown; never on
    a port whose VLANs another source reported."""
    seed(str(tmp_path / "test.db"))
    c = sqlite3.connect(tmp_path / "test.db")
    c.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
              "VALUES ('sw1', '1/0/1', 24, 0, 'oxidized')")
    c.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
              "VALUES ('hyp1', 'vmnic0', 24, 0, 'vsphere')")
    c.executemany("INSERT INTO config_backups (device, source, node, backed_up_at) "
                  "VALUES (?, 'oxidized', ?, ?)",
                  [("hyp1", "hyp1", pdb.now() - 5 * 86400)]
                  + ([("sw1", "sw1", pdb.now() - age_h * 3600)] if age_h else []))
    c.commit(); c.close()
    page = client.get("/device/sw1").text
    if age_h is None:       # rows from before the table
        assert "backup time unknown: a port changed since may show its old VLANs" in page
        cell = "running-config; backup time unknown: a port changed since may show"
    else:
        assert "802.1Q as of the config backed up" in page and f"{age_h} h ago" in page
        assert ("over 36 hours old, so a port changed since shows its old VLANs"
                in page) is old
        cell = "running-config; backed up "
    for text in (page, client.get("/ports").text):
        assert cell in text
        assert ('" style="color: var(--warn)"><span class="muted">access' in text) is old
    hyp1 = client.get("/device/hyp1").text
    assert "backed up" not in hyp1 and "802.1Q as of" not in hyp1


def _unread_seed(db_path, why, backed_up="2026-01-02 08:00:00 UTC"):
    """sw1 has VLANs read from a backup 5 days old; its latest backup couldn't be read."""
    import json
    seed(str(db_path))
    c = sqlite3.connect(db_path)
    c.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
              "VALUES ('sw1', '1/0/1', 24, 0, 'oxidized')")
    c.execute("INSERT INTO config_backups (device, source, node, backed_up_at) "
              "VALUES ('sw1', 'oxidized', 'sw1', ?)", (pdb.now() - 5 * 86400,))
    c.execute("INSERT INTO raw_payloads (source, endpoint, fetched_at, payload) "
              "VALUES ('oxidized', 'unread_nodes', ?, ?)", (pdb.now(), json.dumps(
                  [{"node": "sw1", "device": "sw1", "why": why, "at": 1767340800.0}])))
    c.commit(); c.close()


@pytest.mark.parametrize("why, text", [
    ("no_vlans", "patchbay couldn't read VLANs from the latest backup (2026-01-02 08:00 UTC), "
                 "so these VLANs are from an earlier backup."),
    ("not_fetched", "patchbay couldn't fetch the latest backup (2026-01-02 08:00 UTC), "
                    "so these VLANs are from an earlier backup."),
    ("failed", "The last backup failed (2026-01-02 08:00 UTC), "
               "so these VLANs are from an earlier backup.")])
def test_port_tables_say_why_the_latest_backup_wasnt_read(clean_env, tmp_path, client, why, text):
    """#613"""
    _unread_seed(tmp_path / "test.db", why)
    import html
    page = html.unescape(client.get("/device/sw1").text)
    assert page.count(text) == 1          # the cell's tooltip
    reason = text.split(", so these")[0] + "."
    assert f"ago. {reason}" in page       # one line above the ports, not two
    assert "over 36 hours old, so a port changed since shows its old VLANs" not in page
    assert text in html.unescape(client.get("/ports").text)
    # another device's page says nothing of it
    assert "earlier backup" not in client.get("/device/hyp1").text


def test_port_tables_say_nothing_once_the_backup_reads_again(clean_env, tmp_path, client):
    """#613: no unread node, no note."""
    _unread_seed(tmp_path / "test.db", "failed")
    c = sqlite3.connect(tmp_path / "test.db")
    c.execute("DELETE FROM raw_payloads WHERE endpoint = 'unread_nodes'")
    c.commit(); c.close()
    assert "earlier backup" not in client.get("/device/sw1").text


def test_configs_marks_a_node_whose_latest_backup_wasnt_read(clean_env, tmp_path, monkeypatch,
                                                             client):
    """#613"""
    import httpx

    _unread_seed(tmp_path / "test.db", "no_vlans")
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/nodes.json":
            return httpx.Response(200, json=[{"name": "sw1", "full_name": "sw1",
                                              "model": "netgear", "last": {"status": "success"}}])
        return httpx.Response(200, json=[])

    _ox_mock(monkeypatch, handler)
    body = client.get("/configs").text
    assert "latest backup has no VLANs patchbay can read" in body
    assert "patchbay shows VLANs from an earlier backup" in body


def test_dashboard_says_what_it_counted(clean_env, tmp_path, client):
    seed(str(tmp_path / "test.db"))
    body = client.get("/").text
    # the headline numbers carry their own definition, so nobody has to guess
    assert "physical ports on 1 device" in body
    assert "distinct MAC addresses known to any source" in body


def test_overview_port_count_matches_the_ports_page(clean_env, tmp_path, client):
    """#618: the hypervisor's port is on no /ports page, so it isn't counted."""
    seed(str(tmp_path / "test.db"))
    body = client.get("/").text
    assert re.search(r'<div class="n">1</div>\s*<div class="l">ports</div>', body)
    ports = client.get("/ports?state=all").text
    assert "1/0/1" in ports and "vmnic0" not in ports


def test_a_powered_off_vm_reads_off(clean_env, tmp_path, client):
    """#618: the word agrees with the gray dot and the rail's count."""
    path = str(tmp_path / "test.db")
    seed(path)
    _add_devices(path, ("vm-off", "vm", "hyp1", "poweredOff", 0),
                 ("vm-lost", "vm", None, "down", 0))
    for page in ("/", "/guests?state=all", "/device/hyp1"):
        body = client.get(page).text
        assert "<td>off</td>" in body, page
        assert "<td>down</td>" not in body and "<td>poweredOff</td>" not in body, page
    assert 'title="off"></span><a href="/device/vm-lost"' in client.get("/").text


def test_a_stale_device_page_says_how_long_ago(clean_env, tmp_path, client):
    path = str(tmp_path / "test.db")
    seed(path)
    _add_devices(path, ("sw-old", "switch", None, "up", 3 * 3600))
    page = client.get("/device/sw-old").text     # no ports, so none to speak of
    assert "last reported 3 h ago" in page and "the ports show" not in page
    c = sqlite3.connect(path)
    c.execute("UPDATE devices SET last_seen = ? WHERE name = 'sw1'",
              (time.time() - 3 * 3600,))
    c.commit()
    assert "ago: the ports show what it read then" in client.get("/device/sw1").text
    c.execute("UPDATE devices SET last_seen = ? WHERE name = 'sw1'", (time.time(),))
    c.commit(); c.close()
    assert "last reported" not in client.get("/device/sw1").text


def test_internet_and_tunnel_links_show_the_wan_ports_own_vlan(clean_env, tmp_path, client):
    """#618: the far end has no VLANs, so a union showed the firewall's
    inside ones."""
    from patchbay.config import load_settings
    from patchbay.web import build_topology_graph
    path = str(tmp_path / "test.db")
    seed(path)
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    for vid, iface in ((24, "lan0"), (199, "wan0")):
        c.execute("INSERT INTO port_vlans VALUES ('fw1', ?, ?, 0, 'config')", (iface, vid))
    c.execute("INSERT INTO device_vlans (device, vid, source) VALUES ('fw1', 24, 'x')")
    c.execute("INSERT INTO gateways (name, status, source, last_seen) "
              "VALUES ('WAN_GW', 'Online', 'opnsense', ?)", (time.time(),))
    pdb.save_tunnels(c, device="fw1", source="opnsense", type_="wireguard",
                     rows=[{"name": "wg-peer", "interface": "wg0", "status": "up"}])

    def edges():
        c.commit()
        g = build_topology_graph(c, load_settings())
        return ({e["cls"]: e["vlans"] for e in g["links"]},
                {n["name"]: n["vlans"] for n in g["nodes"]})

    links, nodes = edges()      # no default route: nothing names the WAN port
    assert links["wan"] is None and links["tunnel"] is None
    assert nodes["internet"] == []
    c.execute("INSERT INTO routes (device, destination, interface, proto, source, last_seen) "
              "VALUES ('fw1', '0.0.0.0/0', 'wan0', 'ipv4', 'opnsense', ?)", (time.time(),))
    links, nodes = edges()
    assert links["wan"] == [199] and nodes["internet"] == [199]
    assert 199 in nodes["fw1"]   # the VLAN view reaches the cloud through it
    c.close()

def test_the_wan_vlan_stays_off_the_lan_cables(clean_env, tmp_path):
    """#618 review: a cable without port config unions its two nodes' VLANs,
    so the WAN's VLAN must not be on the firewall's node by then."""
    from patchbay.config import load_settings
    from patchbay.web import build_topology_graph
    path = str(tmp_path / "test.db")
    seed(path)
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    c.execute("UPDATE devices SET parent = 'hyp1' WHERE name = 'fw1'")
    pdb.upsert_link(c, a_device="fw1", a_interface="lan0", b_device="sw1",
                    b_interface="1/0/2", source="lldp")
    c.execute("INSERT INTO device_vlans (device, vid, source) VALUES ('fw1', 10, 'x')")
    c.execute("INSERT INTO port_vlans VALUES ('fw1', 'vlan0.199', 199, 0, 'config')")
    c.execute("INSERT INTO gateways (name, status, source, last_seen) "
              "VALUES ('WAN_GW', 'Online', 'opnsense', ?)", (time.time(),))

    def graph():
        c.commit()
        g = build_topology_graph(c, load_settings())
        return ({(e["source"], e["target"]): e["vlans"] for e in g["links"]
                 if e["evidence"] != "wan"},
                {e["source"]: e["vlans"] for e in g["links"] if e["evidence"] == "wan"},
                {n["name"]: n["vlans"] for n in g["nodes"]})

    before, _, _ = graph()
    c.execute("INSERT INTO routes (device, destination, interface, proto, source, last_seen) "
              "VALUES ('fw1', '0.0.0.0/0', 'vlan0.199', 'ipv4', 'opnsense', ?)",
              (time.time(),))
    after, wan, nodes = graph()
    assert after == before and before[("fw1", "sw1")] == [10, 24]
    assert ("fw1", "hyp1") in before       # the VM-to-host edge too
    assert wan == {"fw1": [199]}
    assert 199 in nodes["fw1"] and nodes["internet"] == [199]
    c.close()


def test_a_trunk_wan_port_found_by_route_claims_no_lan_vlans(clean_env, tmp_path):
    """#618 review: without a declared WAN port, only the exit port's one
    untagged VLAN is the WAN's."""
    from patchbay.config import load_settings
    from patchbay.web import build_topology_graph
    path = str(tmp_path / "test.db")
    seed(path)
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    for vid in (10, 20, 30):
        c.execute("INSERT INTO port_vlans VALUES ('fw1', 'igc0', ?, 1, 'config')", (vid,))
    c.execute("INSERT INTO gateways (name, status, source, last_seen) "
              "VALUES ('WAN_GW', 'Online', 'opnsense', ?)", (time.time(),))
    c.execute("INSERT INTO routes (device, destination, interface, proto, source, last_seen) "
              "VALUES ('fw1', '0.0.0.0/0', 'igc0', 'ipv4', 'opnsense', ?)", (time.time(),))

    def cloud():
        c.commit()
        g = build_topology_graph(c, load_settings())
        return (next(e["vlans"] for e in g["links"] if e["evidence"] == "wan"),
                next(n["vlans"] for n in g["nodes"] if n["name"] == "internet"))

    assert cloud() == (None, [])
    c.execute("INSERT INTO port_vlans VALUES ('fw1', 'igc0', 199, 0, 'config')")
    assert cloud() == ([199], [199])       # its own, not the tagged ones
    c.close()


def test_dashboard_counts_only_placed_mac_table_rows_as_live(clean_env, tmp_path, client):
    # a MAC-table row whose placement was withdrawn (#164) keeps its address
    # until ENDPOINT_TTL but sits on no switch port
    seed(str(tmp_path / "test.db"))
    c = sqlite3.connect(tmp_path / "test.db")
    pdb.upsert_endpoint(c, mac="02:00:00:00:16:60", source="fdb",
                        device="sw1", interface="1/0/2")
    pdb.upsert_endpoint(c, mac="02:00:00:00:16:61", source="fdb",
                        ip="192.0.2.61")
    c.commit(); c.close()
    assert "1 live on switch ports" in client.get("/").text


def test_first_run_tells_you_what_to_configure(client):
    # An empty DB with no sources is what every new user sees first. A page of
    # zeros with empty headings reads as broken software, and the one useful
    # message ("no collectors configured") only appears in the poller's log.
    body = client.get("/").text
    assert "Nothing to show yet" in body
    assert ".env.example" in body and "docs/environment.md" in body


def test_onboarding_notice_goes_away_once_there_are_devices(clean_env, tmp_path, client):
    seed(str(tmp_path / "test.db"))
    assert "Nothing to show yet" not in client.get("/").text


def test_configured_but_empty_points_at_ops(clean_env, tmp_path, client):
    # sources configured, nothing collected yet: a different problem, so a
    # different answer — go look at the per-source poll results
    clean_env.setenv("LIBRENMS_URL", "http://librenms.invalid:8000")
    clean_env.setenv("LIBRENMS_TOKEN", "x")
    body = client.get("/").text
    assert "librenms" in body and "/ops" in body
    assert ".env.example" not in body


def test_build_stamp_always_names_the_release(clean_env):
    """The header stamp leads with the version and appends the build. A bare
    commit was all a container ever showed, so the release number the tag
    promises was invisible exactly where it mattered most."""
    import importlib

    from patchbay import __version__
    import patchbay.web as web

    # PATCHBAY_BUILD=dev is the ARG default, not an answer; rendering it put
    # the word "dev" beside the product name on every unstamped build
    clean_env.setenv("PATCHBAY_BUILD", "dev")
    assert importlib.reload(web)._build_version() != "dev"

    # what the Dockerfile bakes in: a bare short SHA
    clean_env.setenv("PATCHBAY_BUILD", "abc1234")
    assert importlib.reload(web)._build_version() == f"{__version__}+abc1234"

    # a stamp that already names the version isn't doubled
    clean_env.setenv("PATCHBAY_BUILD", f"{__version__}+abc1234")
    assert importlib.reload(web)._build_version() == f"{__version__}+abc1234"

    # a release image is stamped with the bare version and shows exactly
    # that — a tagged release needs no sha beside it
    clean_env.setenv("PATCHBAY_BUILD", __version__)
    assert importlib.reload(web)._build_version() == __version__

    # every form starts with the release number
    for stamp in ("dev", "abc1234", __version__, f"{__version__}+abc1234"):
        clean_env.setenv("PATCHBAY_BUILD", stamp)
        assert importlib.reload(web)._build_version().startswith(__version__)


def test_empty_sections_are_hidden(clean_env, tmp_path, client):
    # An empty "Access points" heading is noise for every site without APs,
    # not only on a first run. The Links table is gone outright (the map
    # answers it now), so no heading text for it exists to check.
    body = client.get("/").text
    for heading in ("Devices", "Switches, routers, and firewalls", "Access points"):
        assert f">{heading} <span" not in body
    assert "<h2>Links</h2>" not in body
    seed(str(tmp_path / "test.db"))
    body = client.get("/").text
    assert "<h3>Switches, routers, and firewalls <span" in body
    assert "<h3>Access points" not in body   # the seed has no APs
    assert "<h2>Links</h2>" not in body


def test_routers_belong_to_the_fabric(clean_env, tmp_path, client):
    # issue #27: a dedicated router gets a Fabric card, and a router VM
    # (promoted role + parent, like a virtualized firewall) appears both in
    # Fabric and folded under its hypervisor. On the map, routers sit in the
    # Edge tier beside firewalls, with their own legend entry.
    import patchbay.web as web

    dbp = str(tmp_path / "test.db")
    seed(dbp)
    c = sqlite3.connect(dbp)
    c.row_factory = sqlite3.Row
    pdb.upsert_device(c, name="rtr1", source="librenms", role="router",
                      mgmt_ip="192.0.2.3", status="up")
    pdb.upsert_device(c, name="vyos1", source="vsphere", role="router",
                      parent="hyp1", status="up")
    c.commit(); c.close()

    body = client.get("/").text
    assert '<div class="card router">' in body
    assert "rtr1" in body
    # the router VM is a Fabric card *and* a guest row under hyp1
    assert body.count("vyos1") >= 2

    topo = client.get("/topology").text
    assert "rtr1" in topo and "vyos1" in topo
    assert 'data-role="router"' in topo          # legend entry
    assert web.RANK["router"] == web.RANK["firewall"]   # Edge tier
    assert web.ICONS["router"]                   # has a glyph of its own


def test_overview_says_which_devices_are_vms(clean_env, tmp_path, client):
    """#827: a virtualized firewall or router names its host, with a link when
    the host is on the page; a physical one says nothing."""
    import re

    dbp = str(tmp_path / "test.db")
    seed(dbp)
    c = sqlite3.connect(dbp)
    c.row_factory = sqlite3.Row
    pdb.upsert_device(c, name="rtr1", source="librenms", role="router", status="up")
    pdb.upsert_device(c, name="rtr2", source="vsphere", role="router", parent="hyp1", status="up")
    pdb.upsert_device(c, name="rtr3", source="vsphere", role="router", parent="gone", status="up")
    # its VM has another name, and the same adapter (#773)
    rid = pdb.upsert_device(c, name="rtr4", source="librenms", role="router", status="up")
    vid = pdb.upsert_device(c, name="rtr4 install", source="vsphere", role="vm",
                            parent="hyp1", status="up")
    for dev, port in ((rid, "eth0"), (vid, "Network adapter 1")):
        c.execute("INSERT INTO interfaces (device_id, name, mac) VALUES (?, ?, ?)",
                  (dev, port, "02:00:00:00:27:04"))
    c.commit(); c.close()

    cards = client.get("/").text.split('<div class="card router">')[1:]
    says = {}
    for card in cards:
        name = re.search(r'<a href="/device/([^"]+)">', card).group(1)
        on = re.search(r'<span class="on">(.*?)</span>', card.split('<div class="sub">')[0])
        says[name] = on and on.group(1)
    hyp1 = 'VM on <a href="/device/hyp1">hyp1</a>'
    assert says == {"rtr1": None, "rtr2": hyp1, "rtr3": "VM on gone", "rtr4": hyp1}


def test_every_connection_enforces_foreign_keys(clean_env, tmp_path):
    """The pragma is per-connection, so each place that opens one has to set
    it. /ops polls and normalizes on the web app's connection, so a missing
    pragma there silently stopped device retirement from cascading."""
    import sqlite3

    from patchbay import db as pdb
    import patchbay.web as web

    dbp = str(tmp_path / "fk.db")
    clean_env.setenv("PATCHBAY_DB", dbp)
    with pdb.connect(dbp) as c:
        pdb.init(c)

    c = web._conn()
    assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1, "web._conn"
    c.close()
    with pdb.connect(dbp) as c:
        assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1, "db.connect"

    # and the constraint it guards actually cascades through that connection
    c = web._conn()
    pdb.init(c)
    did = pdb.upsert_device(c, name="gone", source="vsphere", role="vm")
    pdb.upsert_interface(c, device_id=did, name="vmx0")
    c.execute("DELETE FROM devices WHERE name = 'gone'")
    assert c.execute("SELECT COUNT(*) FROM interfaces").fetchone()[0] == 0
    c.close()


# --- configs-timeline ---

def _ox_mock(monkeypatch, handler):
    """Point web._ox_client at an httpx.MockTransport for the life of a test —
    no real Oxidized, no new dependency."""
    import httpx
    import patchbay.web as web

    monkeypatch.setattr(web, "_ox_client", lambda settings: httpx.Client(
        transport=httpx.MockTransport(handler), base_url="http://ox.invalid"))


def test_configs_timeline_lists_newest_first(clean_env, monkeypatch, client):
    import httpx

    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")
    nodes_json = [{"name": "core1"}, {"name": "edge1"}]
    versions = {
        # newest-first per node, like oxidized's own /node/version.json
        "core1": [
            {"oid": "c2", "date": "2026-08-20 10:00:00 +0000",
             "message": "core1 change 2", "author": "alice"},
            {"oid": "c1", "date": "2026-08-18 10:00:00 +0000",
             "message": "core1 change 1", "author": "alice"},
        ],
        "edge1": [
            {"oid": "e2", "date": "2026-08-21 10:00:00 +0000",
             "message": "edge1 change 2", "author": "bob"},
            {"oid": "e1", "date": "2026-08-15 10:00:00 +0000",
             "message": "edge1 change 1", "author": "bob"},
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/nodes.json":
            return httpx.Response(200, json=nodes_json)
        if request.url.path == "/node/version.json":
            return httpx.Response(200, json=versions[request.url.params["node_full"]])
        raise AssertionError(f"unexpected request: {request.url}")

    _ox_mock(monkeypatch, handler)
    r = client.get("/configs")
    assert r.status_code == 200
    body = r.text

    # interleaved across nodes, newest first: edge1(21st), core1(20th),
    # core1(18th), edge1(15th) — each row's diff/view link carries oid+prev
    pos_e2 = body.index("/configs/edge1?v=e2&amp;prev=e1")
    pos_c2 = body.index("/configs/core1?v=c2&amp;prev=c1")
    pos_c1 = body.index("/configs/core1?v=c1")
    pos_e1 = body.index("/configs/edge1?v=e1")
    assert pos_e2 < pos_c2 < pos_c1 < pos_e1
    assert "&amp;prev=" not in body[pos_c1:pos_c1 + 40]   # oldest version: no prev
    assert "&amp;prev=" not in body[pos_e1:pos_e1 + 40]


def test_configs_timeline_survives_one_bad_node(clean_env, monkeypatch, client):
    import httpx

    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")
    nodes_json = [{"name": "core1"}, {"name": "edge1"}]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/nodes.json":
            return httpx.Response(200, json=nodes_json)
        if request.url.path == "/node/version.json":
            node = request.url.params["node_full"]
            if node == "edge1":
                return httpx.Response(500, text="boom")
            return httpx.Response(200, json=[
                {"oid": "c1", "date": "2026-08-20 10:00:00 +0000",
                 "message": "core1 change", "author": "alice"},
            ])
        raise AssertionError(f"unexpected request: {request.url}")

    _ox_mock(monkeypatch, handler)
    r = client.get("/configs")
    assert r.status_code == 200
    body = r.text
    assert "core1 change" in body
    assert "/configs/core1?v=c1" in body
    assert "Couldn't read history for: edge1" in body


def test_configs_timeline_lists_nodes_skipped_for_time(clean_env, monkeypatch, client):
    # #166: a node the timeline never reached before its budget ran out
    # was missing from it with no word on the page
    import types

    import httpx

    from patchbay import config_view

    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")
    clock = [0.0]
    monkeypatch.setattr(config_view, "time",
                        types.SimpleNamespace(monotonic=lambda: clock[0]))
    read = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/nodes.json":
            return httpx.Response(200, json=[{"name": "core1"}, {"name": "edge1"},
                                             {"name": "edge2.example.net"}])
        if request.url.path == "/node/version.json":
            node = request.url.params["node_full"]
            read.append(node)
            if node == "core1":
                clock[0] += config_view.OX_TIMELINE_BUDGET + 1   # a slow answer
            return httpx.Response(200, json=[
                {"oid": f"{node}-1", "date": "2026-08-20 10:00:00 +0000",
                 "message": f"{node} change"}])
        raise AssertionError(f"unexpected request: {request.url}")

    _ox_mock(monkeypatch, handler)
    body = client.get("/configs").text
    assert read == ["core1"]
    assert "core1 change" in body
    assert "read history for" not in body     # nothing failed
    assert ("Not read in time, so their changes aren't listed: "
            "edge1, edge2.example.net.") in body
    assert f"after {config_view.OX_TIMELINE_BUDGET:g} seconds" in body


def test_configs_timeline_unreachable_is_a_state_not_a_crash(clean_env, monkeypatch, client):
    import httpx

    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _ox_mock(monkeypatch, handler)
    r = client.get("/configs")
    assert r.status_code == 200
    assert "unreachable" in r.text.lower()
# --- snapshots-page ---

def test_snapshots_page_lists_newest_first(clean_env, tmp_path, client):
    d = tmp_path / "snaps"
    d.mkdir()
    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(d))
    (d / "patchbay-20250101-000000.html").write_text("old")
    (d / "patchbay-20250201-000000.html").write_text("new")
    (d / "patchbay-latest.html").write_text("latest")
    body = client.get("/snapshots").text
    i_new = body.index("patchbay-20250201-000000.html")
    i_old = body.index("patchbay-20250101-000000.html")
    assert i_new < i_old  # newest first
    assert '/snapshots/patchbay-20250201-000000.html' in body
    assert '/snapshots/patchbay-latest.html' in body  # "download the latest" link


def test_snapshot_download_serves_only_the_pattern(clean_env, tmp_path, client):
    d = tmp_path / "snaps"
    d.mkdir()
    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(d))
    (d / "patchbay-20250101-000000.html").write_text("hello")
    (d / "other.html").write_text("nope")

    r = client.get("/snapshots/patchbay-20250101-000000.html")
    assert r.status_code == 200
    assert r.headers["content-disposition"].startswith("attachment")
    assert r.text == "hello"

    assert client.get("/snapshots/..%2F..%2Fpatchbay.db").status_code == 404
    assert client.get("/snapshots/other.html").status_code == 404
    assert client.get("/snapshots/patchbay-latest.html").status_code == 404  # not written yet


def test_snapshots_page_empty_state(client):
    r = client.get("/snapshots")
    assert r.status_code == 200
    assert "No snapshot yet" in r.text
    assert 'href="/settings/backups#snapshots"' in r.text


def test_ops_no_longer_offers_snapshot_buttons(client):
    body = client.get("/ops").text
    assert "Snapshot now" not in body
    assert "download the latest snapshot" not in body
    assert 'data-url="/ops/snapshot"' not in body
# --- map-url-modes ---


def test_topology_page_renders_mode_control(clean_env, tmp_path, client):
    # ADR-0001 Decision 1: the map's state lives in the URL and `view` is a
    # mode picked from a segmented control, not a checkbox — same route,
    # same graph JSON, the client just paints differently.
    import re

    seed(str(tmp_path / "test.db"))
    body = client.get("/topology").text

    for mode in ("wiring", "load", "vlan", "evidence"):
        assert f'id="view-{mode}" value="{mode}"' in body, mode
        assert f'<label for="view-{mode}">' in body, mode

    # every legend .item is tagged with the modes it applies to, and at
    # least one item claims each of the four modes
    items = re.findall(r'<span class="item"[^>]*>', body)
    assert items, "no legend items found"
    assert all('data-modes="' in item for item in items), "every .item must carry data-modes"
    for mode in ("wiring", "load", "vlan", "evidence"):
        assert any(
            (m := re.search(r'data-modes="([^"]*)"', item)) and mode in m.group(1).split()
            for item in items
        ), f"no legend item claims mode {mode}"

    # the old load-view-checkbox-driven show/hide is gone
    assert "lnksrc" not in body

    # toolbar ids the ADR/brief pin down as stable stay stable
    for control_id in ("hideoff", "coreonly", "hosts", "unmhosts", "loadmode",
                        "vlansel", "legend", "leg-heat", "leg-peak", "leg-vlan", "topo"):
        assert f'id="{control_id}"' in body, control_id


def test_topology_view_load_vlan_and_focus_params_do_not_change_the_graph(clean_env, tmp_path, client):
    # Decision 1's whole point: no route change. The graph JSON is identical
    # no matter what the client will do with `view`/`vlan`/`focus` — those
    # are client-side paint, not server-side filters.
    seed(str(tmp_path / "test.db"))
    base = _graph(client, tmp_path)
    for qs in ("?view=load&load=peak", "?view=vlan&vlan=24", "?view=evidence",
               "?focus=sw1", "?view=bogus", "?vlan=99999"):
        assert _graph_at(client, qs) == base, qs


def _graph_at(client, qs):
    import json
    import re

    r = client.get(f"/topology{qs}")
    assert r.status_code == 200
    m = re.search(r"const graph = (\{.*?\});", r.text, re.S)
    assert m
    return json.loads(m.group(1))


def test_map_shows_a_host_that_left_as_unknown_since_it_was_seen(clean_env, tmp_path, client):
    # #569: two hosts behind one unmanaged switch; sw1's latest read has one of
    # them, and LibreNMS still lists the other, last seen 34 hours ago
    from datetime import datetime, timedelta, timezone
    from patchbay.normalize import normalize

    clean_env.setenv("LIBRENMS_URL", "http://librenms.example.net")
    clean_env.setenv("LIBRENMS_TOKEN", "t")
    path = str(tmp_path / "test.db")
    seed(path)
    c = sqlite3.connect(path); c.row_factory = sqlite3.Row
    sid = c.execute("SELECT id FROM devices WHERE name = 'sw1'").fetchone()[0]
    pdb.upsert_interface(c, device_id=sid, name="1/0/8", oper_status="up")
    now = datetime.now(timezone.utc)
    for mac, name, ip, hours in (("02:00:00:00:08:01", "phone1", "192.0.2.61", 0),
                                 ("02:00:00:00:08:02", "spare-sw", "192.0.2.62", 34)):
        pdb.upsert_endpoint(c, mac=mac, source="opnsense", ip=ip, hostname=name)
        c.execute("INSERT INTO fdb (device, interface, mac, vlan, seen_at) "
                  "VALUES ('sw1', '1/0/8', ?, 1, ?)",
                  (mac, (now - timedelta(hours=hours)).isoformat()))
    pdb.record_source_success(c, "librenms", pdb.now() - 5)
    normalize(c, declared_unmanaged=[("closet", "sw1", "1/0/8")])
    c.commit(); c.close()
    nodes = {n["name"]: n for n in _graph(client, tmp_path)["nodes"]}
    assert (nodes["phone1"]["status"], nodes["phone1"]["seen"]) == ("up", 0)
    assert nodes["spare-sw"]["status"] == "unknown"
    assert abs(nodes["spare-sw"]["seen"] - 34 * 60) <= 1
    assert "1 MACs" in nodes["closet"]["sub"]
    assert "1 live on switch ports" in client.get("/").text


# --- overview-exceptions ---

def test_overview_attention_list_is_flat_and_below_the_counts(clean_env, tmp_path, client):
    # issue #13: a slow link is one line in one list, positioned after the
    # stat grid; device state is NOT repeated here (the cards are that UI)
    dbp = str(tmp_path / "test.db")
    seed(dbp)
    c = sqlite3.connect(dbp)
    c.execute("UPDATE devices SET status = 'down' WHERE name = 'fw1'")
    c.execute("UPDATE interfaces SET speed_bps = 10000000 WHERE name IN ('1/0/1', 'vmnic0')")
    c.commit(); c.close()

    body = client.get("/").text
    assert "hyp1 vmnic0 ↔ sw1 1/0/1 runs at 10M" in body
    assert '<a href="/topology?focus=hyp1">' in body
    assert "All clear" not in body
    assert "not up" not in body                      # no device-down banner
    assert body.index('class="statgrid"') < body.index('class="attention"')


def test_overview_silence_hides_an_item(clean_env, tmp_path, client):
    dbp = str(tmp_path / "test.db")
    seed(dbp)
    c = sqlite3.connect(dbp)
    c.execute("UPDATE interfaces SET speed_bps = 10000000 WHERE name IN ('1/0/1', 'vmnic0')")
    c.commit(); c.close()

    assert "runs at 10M" in client.get("/").text
    c = sqlite3.connect(dbp)
    c.execute("INSERT INTO alert_silences (kind, scope, until, created_by, created_at) "
              "VALUES ('port', 'sw1:1/0/1', NULL, 't', 0)")
    c.commit()
    body = client.get("/").text
    assert "runs at 10M" not in body                 # the silenced port is quiet
    assert "All clear" in body                       # and the list can go clear

    c.execute("DELETE FROM alert_silences")          # a device silences too
    c.execute("INSERT INTO alert_silences (kind, scope, until, created_by, created_at) "
              "VALUES ('device', 'hyp1', NULL, 't', 0)")
    c.commit(); c.close()
    assert "runs at 10M" not in client.get("/").text


def test_overview_says_all_clear_when_nothing_is(clean_env, tmp_path, client):
    seed(str(tmp_path / "test.db"))
    body = client.get("/").text
    assert "All clear — no unexpected slow links" in body


def test_overview_hides_the_strip_when_nothing_could_be_checked(client):
    # first-run empty DB: no links, no IPAM, no polls yet — the list has
    # nothing honest to say, so it says nothing
    body = client.get("/").text
    assert '<section class="attention">' not in body


def _aggregate_db(tmp_path):
    """seed() plus a down port, an AP with one fresh and one stale client,
    and a stopped VM — one of each thing the aggregate filters hide."""
    dbp = str(tmp_path / "test.db")
    seed(dbp)
    c = sqlite3.connect(dbp)
    c.row_factory = sqlite3.Row
    sid = c.execute("SELECT id FROM devices WHERE name = 'sw1'").fetchone()[0]
    pdb.upsert_interface(c, device_id=sid, name="1/0/2", oper_status="down",
                         speed_bps=1_000_000_000, description="spare")
    pdb.upsert_device(c, name="ap1", source="unifi", role="ap", status="up")
    pdb.upsert_endpoint(c, mac="02:00:00:00:00:01", source="unifi",
                        hostname="phone", ip="192.0.2.50", device="ap1",
                        interface="lab-wifi", vlan=24)
    pdb.upsert_endpoint(c, mac="02:00:00:00:00:02", source="unifi",
                        hostname="tablet", ip="192.0.2.51", device="ap1",
                        interface="lab-wifi", vlan=24)
    c.execute("UPDATE endpoints SET last_seen = last_seen - 3600 "
              "WHERE mac = '02:00:00:00:00:02'")
    pdb.upsert_device(c, name="vm-b", source="vsphere", role="vm",
                      parent="hyp1", status="down")
    c.commit(); c.close()
    return dbp


def test_aggregate_ports(clean_env, tmp_path, client):
    # issue #26: every fabric port on one page, Device column linking home,
    # Up by default, ?state=all addressable in the URL
    _aggregate_db(tmp_path)
    body = client.get("/ports").text
    assert 'href="/device/sw1"' in body
    assert "1/0/1" in body and "uplink [3]" in body
    assert "1/0/2" not in body                        # down port hidden
    every = client.get("/ports?state=all").text
    assert "1/0/2" in every and "spare" in every
    # entry link rides the Overview section heading
    assert 'href="/ports">all ports →</a>' in client.get("/").text


def test_aggregate_clients(clean_env, tmp_path, client):
    _aggregate_db(tmp_path)
    body = client.get("/clients").text
    assert "phone" in body and 'href="/device/ap1"' in body
    assert "lab-wifi" in body
    assert "tablet" not in body                       # stale client hidden
    every = client.get("/clients?state=all").text
    assert "tablet" in every
    assert " ago</td>" in every and not _re.search(r"\d[mhd] ago", every)     # "3 h ago" (#620)
    assert 'href="/clients">all AP clients →</a>' in client.get("/").text


def test_aggregate_guests(clean_env, tmp_path, client):
    _aggregate_db(tmp_path)
    body = client.get("/guests").text
    assert "vm-a" in body and 'href="/device/hyp1"' in body
    assert "vm-b" not in body                         # stopped VM hidden
    every = client.get("/guests?state=all").text
    assert "vm-b" in every
    assert 'href="/guests">all VMs →</a>' in client.get("/").text


def test_every_guest_list_links_to_the_guests_page(clean_env, tmp_path, client):
    _aggregate_db(tmp_path)
    with closing(sqlite3.connect(str(tmp_path / "test.db"))) as c:
        c.execute("UPDATE devices SET name = 'web #1/a' WHERE name = 'vm-a'")
        c.commit()
    link = 'href="/device/web%20%231/a">web #1/a</a>'
    for page in ("/guests", "/", "/device/hyp1"):     # (#261)
        assert link in client.get(page).text, page
    assert "<h1>web #1/a</h1>" in client.get("/device/web%20%231/a").text
    with closing(sqlite3.connect(str(tmp_path / "test.db"))) as c:
        c.execute("UPDATE devices SET parent = 'gone' WHERE name = 'web #1/a'")
        c.commit()
    assert link in client.get("/").text.split("VMs without a host on this page")[1]


def _addresses_db(tmp_path):
    """_aggregate_db plus further addresses (#579): vm-a's guest tools report
    a second IPv4 and an IPv6 address on its one NIC, and the phone has an
    IPv6 address from the controller and the firewall's NDP table."""
    dbp = _aggregate_db(tmp_path)
    with closing(sqlite3.connect(dbp)) as c:
        c.row_factory = sqlite3.Row
        c.execute("UPDATE devices SET mgmt_ip = '198.51.100.10' WHERE name = 'vm-a'")
        vid = c.execute("SELECT id FROM devices WHERE name = 'vm-a'").fetchone()[0]
        pdb.upsert_interface(c, device_id=vid, name="Network adapter 1",
                             mac="02:00:00:00:0f:0a")
        pdb.save_addresses(c, source="vsphere", how="guest", rows=[
            ("02:00:00:00:0f:0a", ip, "Network adapter 1")
            for ip in ("198.51.100.10", "198.51.100.11", "2001:db8::a")])
        pdb.save_addresses(c, source="unifi", how="client",
                           rows=[("02:00:00:00:00:01", "2001:db8::50")])
        pdb.save_addresses(c, source="opnsense", how="ndp",
                           rows=[("02:00:00:00:00:01", "2001:db8::50")])
        c.commit()
    return dbp


def _pills(body: str) -> list[str]:
    return _re.findall(r'class="addrs-n"[^>]*>(\+\d+)</button>', body)


def _scopes(popup: str) -> list[str]:
    return _re.findall(r'<tr class="addrs-scope"><th[^>]*>([^<]+)</th></tr>', popup)


def _popup(body: str) -> str:
    return body.split('class="addrs-pop"', 1)[1].split('<p class="addrs-note"', 1)[0]


def test_clients_list_every_address_behind_a_pill(clean_env, tmp_path, client):
    """#579: the column keeps the endpoint's address, and "+N" after it opens
    every address with its sources, grouped by scope."""
    _addresses_db(tmp_path)
    body = client.get("/clients").text
    assert _pills(body) == ["+1"]
    cell = body.split('<td class="mono">192.0.2.50', 1)[1].split("</td>\n", 1)[0]
    # the pill's name starts with what it shows; the popover is a labeled dialog
    assert 'aria-label="+1, 1 more address">+1</button>' in cell
    assert 'popover="manual" role="dialog" aria-label="Every address"' in cell
    assert 'aria-expanded="false"' in cell
    rows = _re.findall(r"<tr[^>]*><td class=\"mono\">([^<]+)</td>"
                       r"<td>([^<]+)</td><td>([^<]+)</td><td>([^<]+)</td></tr>",
                       _popup(body))
    assert [r[:3] for r in rows] == [("192.0.2.50", "unifi", "-"),
                                     ("2001:db8::50", "opnsense ndp, unifi client", "-")]
    assert _scopes(_popup(body)) == ["IPv4 public (1)", "IPv6 global (1)"]
    # each address says how old it is
    assert all(r[3].endswith(" ago") for r in rows), rows
    assert "Loopback, unspecified, multicast, and link-local addresses aren't listed." in body
    # the script and its styles come with every page, once
    assert body.count('class="addrs-pop"') == 1 and body.count(".addrs-pop {") == 1
    # the AP's own page lists its clients the same way
    assert _pills(client.get("/device/ap1").text) == ["+1"]


def test_the_address_list_groups_by_scope_ipv4_first(clean_env, tmp_path, client):
    """#772: one heading for each scope that the host has, with its count,
    and the addresses in order under it."""
    _addresses_db(tmp_path)
    with closing(sqlite3.connect(str(tmp_path / "test.db"))) as c:
        pdb.save_addresses(c, source="unifi", how="client", rows=[
            ("02:00:00:00:00:01", ip) for ip in (
                "fd00::5", "2001:db8::51", "2001:db8::50", "100.64.0.5", "10.0.0.5",
                "fe80::5")])
        c.commit()
    popup = _popup(client.get("/clients").text)
    assert _scopes(popup) == ["IPv4 private (1)", "IPv4 shared (1)", "IPv4 public (1)",
                              "IPv6 unique local (1)", "IPv6 global (2)"]
    # a row group of its own for each, so a heading covers only its rows
    assert popup.count("<tbody>") == popup.count("</tbody>") == 5
    assert _re.findall(r'<td class="mono">([^<]+)</td>', popup) == [
        "10.0.0.5", "100.64.0.5", "192.0.2.50", "fd00::5",
        "2001:db8::50", "2001:db8::51"]


def test_guest_lists_show_every_address_of_each_nic(clean_env, tmp_path, client):
    """#579: /guests, the Overview's hypervisor card, the host's device page,
    and the Overview's guests without a host all share the pill."""
    _addresses_db(tmp_path)
    for page in ("/guests", "/", "/device/hyp1"):
        body = client.get(page).text
        assert _pills(body) == ["+2"], page
        popup = _popup(body)
        assert '<tr class="addrs-shown"><td class="mono">198.51.100.10</td>' in popup
        assert ('<td class="mono">2001:db8::a</td><td>vsphere guest</td>'
                "<td>Network adapter 1</td>") in popup, page
    with closing(sqlite3.connect(str(tmp_path / "test.db"))) as c:
        c.execute("UPDATE devices SET parent = 'gone' WHERE name = 'vm-a'")
        c.commit()
    orphans = client.get("/").text.split("VMs without a host on this page")[1]
    assert _pills(orphans) == ["+2"]


def test_a_row_with_one_address_has_no_pill(clean_env, tmp_path, client):
    _aggregate_db(tmp_path)
    for page in ("/clients", "/guests", "/", "/device/hyp1", "/device/ap1"):
        assert _pills(client.get(page).text) == [], page


def test_the_rail_ends_with_settings_and_collapses_from_the_top(client):
    rail = client.get("/").text.split('<nav class="rail"')[1].split("</nav>")[0]
    top, foot = rail.split('class="rail-foot"')
    assert _re.findall(r'class="rail-tab[^"]*" href="([^"]+)"', foot) == ["/ops", "/settings"]
    assert "rail-toggle" in top and "<button" not in foot       # (#263)


def test_aggregates_degrade_on_empty_db(client):
    # a category with no data renders a said-out-loud empty state, and the
    # Overview shows no entry links because the headings themselves are gone
    assert "No ports yet" in client.get("/ports").text
    assert "No wireless clients yet" in client.get("/clients").text
    assert "No VMs yet" in client.get("/guests").text
    assert "all ports →" not in client.get("/").text


def _slow_link_db(tmp_path):
    """seed() plus a 10M link speed, so the slow-link check fires."""
    dbp = str(tmp_path / "test.db")
    seed(dbp)
    c = sqlite3.connect(dbp)
    c.execute("UPDATE interfaces SET speed_bps = 10000000 WHERE name IN ('1/0/1', 'vmnic0')")
    c.commit(); c.close()
    return dbp


def test_attention_section_and_alerts_page(clean_env, tmp_path, client):
    # issue #28: the Overview's alerts are a distinct section
    # with a severity-colored category strip, and /alerts is the full page
    _slow_link_db(tmp_path)
    body = client.get("/").text
    assert '<section class="attention">' in body
    assert ">Alerts</a></h2>" in body
    assert 'class="attn-chip crit"' in body          # 10M link = crit
    assert ">1 link</a>" in body
    assert '<ul class="attn">' in body
    assert 'href="/alerts"' in body

    page = client.get("/alerts").text
    assert "runs at 10M" in page
    assert ">links</a>" in page

    # the filtered state is URL-addressable, like the map
    assert "runs at 10M" in client.get("/alerts?category=link").text
    assert "runs at 10M" not in client.get("/alerts?category=ipam").text
    assert "runs at 10M" in client.get("/alerts?severity=crit").text
    assert "runs at 10M" not in client.get("/alerts?severity=warn").text
    assert "Nothing matches this filter" in client.get("/alerts?category=ipam").text


def test_alerts_page_degrades(clean_env, tmp_path, client):
    # empty DB: checks have nothing to look at; seeded clean DB: all clear
    body = client.get("/alerts").text
    assert "No checks have anything to look at yet" in body and 'href="/settings/sources"' in body
    seed(str(tmp_path / "test.db"))
    assert "All clear" in client.get("/alerts").text


def test_first_seen_recorded_at_poll_time(clean_env, tmp_path):
    # issue #28 tie-in with #22: an item's first_seen is its alert's
    # raised_at, written by the poll path, kept while it fires, and gone
    # when it clears — so a condition that clears and returns reads as new
    from patchbay import alerting
    from patchbay.attention import attention_items, stamp_first_seen
    from patchbay.config import load_settings

    dbp = _slow_link_db(tmp_path)
    clean_env.setenv("PATCHBAY_DB", dbp)
    settings = load_settings()
    c = sqlite3.connect(dbp)
    c.row_factory = sqlite3.Row

    items, _ = attention_items(c, settings)
    assert items and items[0]["category"] == "link" and items[0]["key"]
    stamp_first_seen(c, items)
    assert items[0]["first_seen"] is None            # nothing recorded yet

    alerting.run(c, settings)
    stamp_first_seen(c, items)
    first = items[0]["first_seen"]
    assert first is not None
    alerting.run(c, settings)                        # still firing: kept
    stamp_first_seen(c, items)
    assert items[0]["first_seen"] == first

    # the condition clears -> no open alert, so nothing to stamp
    c.execute("UPDATE interfaces SET speed_bps = 10000000000")
    c.commit()
    alerting.run(c, settings)
    stamp_first_seen(c, items)
    assert items[0]["first_seen"] is None
    c.close()


def test_overview_folds_vms_into_hypervisors(clean_env, tmp_path, client):
    seed(str(tmp_path / "test.db"))
    body = client.get("/").text
    assert "<details>" in body
    assert '<summary class="sub">1/1 VM running</summary>' in body
    assert "vm-a" in body
    assert "<th>Host</th>" not in body


def test_overview_drops_the_links_table(clean_env, tmp_path, client):
    seed(str(tmp_path / "test.db"))
    body = client.get("/").text
    assert "<h2>Links</h2>" not in body
    assert "<tr><th>A</th><th>Port</th><th>B</th><th>Port</th><th>Source</th></tr>" not in body
# --- deep-links-and-device-endpoints ---

def test_device_page_folds_endpoints_into_ports(clean_env, tmp_path, client):
    # ADR-0001 Decision 7: endpoints fold into the ports table (exact port
    # name first, then the same "ethernet"-prefix strip port_vlans/port_roles
    # use); AP clients (interface = SSID) and MAC-only rows land in the
    # not-tied-to-a-port section instead.
    import re

    dbp = str(tmp_path / "test.db")
    seed(dbp)
    c = sqlite3.connect(dbp)
    c.row_factory = sqlite3.Row
    pdb.init(c)
    sid = pdb.upsert_device(c, name="sw1", source="librenms")
    pdb.upsert_interface(c, device_id=sid, name="ethernet1/0/5", oper_status="up")
    pdb.upsert_endpoint(c, mac="02:00:00:00:00:01", source="fdb", device="sw1",
                        interface="1/0/1", hostname="laptop1", ip="192.0.2.50", vlan=24)
    pdb.upsert_endpoint(c, mac="02:00:00:00:00:02", source="fdb", device="sw1",
                        interface="1/0/5", hostname="laptop2", ip="192.0.2.51", vlan=24)
    pdb.upsert_endpoint(c, mac="02:00:00:00:00:03", source="unifi", device="sw1",
                        interface="Guest-WiFi", hostname="phone1")
    pdb.upsert_endpoint(c, mac="02:00:00:00:00:04", source="fdb", device="sw1")
    c.commit(); c.close()

    body = client.get("/device/sw1").text
    assert "Endpoints seen here" not in body

    # exact port-name match: the count link shows "1" and its eprow carries
    # the endpoint's hostname
    assert re.search(r'class="ep" data-if="1/0/1"[^>]*>1<', body)
    m = re.search(r'<tr class="eprow" data-if="1/0/1">(.*?)'
                  r'(?=<tr class="eprow"|</template>)', body, re.S)
    assert m and "laptop1" in m.group(1)

    # the "ethernet" prefix fallback: keyed by the port's own name, not the
    # bare interface number the endpoint carries
    m = re.search(r'<tr class="eprow" data-if="ethernet1/0/5">(.*?)'
                  r'(?=<tr class="eprow"|</template>)', body, re.S)
    assert m and "laptop2" in m.group(1)

    # not tied to a port: the AP client (by SSID) and the MAC-only row
    assert "Endpoints not tied to a port (2)" in body
    assert "phone1" in body and "Guest-WiFi" in body


def test_vlans_row_links_to_the_map(clean_env, tmp_path, client):
    # ADR-0001 Decisions 1 & 6: only non-default URL params are serialized
    seed(str(tmp_path / "test.db"))
    body = client.get("/vlans").text
    assert "/topology?view=vlan&vlan=24" in body
    assert "hideoff=" not in body


def test_vlans_counts_every_address_a_mac_holds(clean_env, tmp_path, client):
    # #208: one MAC at two addresses in the subnet; the endpoints row keeps
    # one, the sightings keep both (#198)
    path = str(tmp_path / "test.db")
    seed(path)
    c = sqlite3.connect(path)
    pdb.upsert_endpoint(c, mac="02:00:00:00:0a:01", source="opnsense", ip="192.0.2.50")
    pdb.upsert_endpoint(c, mac="02:00:00:00:0a:02", source="opnsense", ip="192.0.2.60")
    pdb.save_sightings(c, source="opnsense", kind="arp", rows=[
        ("02:00:00:00:0a:01", "192.0.2.50"), ("02:00:00:00:0a:01", "192.0.2.51"),
        ("02:00:00:00:0a:02", "192.0.2.60")])
    c.commit(); c.close()
    import re
    body = client.get("/vlans").text
    row = body[body.index("192.0.2.0/24</td>"):]
    row = row[:row.index("</tr>")]
    # after the subnet: description, routed, live, documented
    cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
    assert cells[2] == "3"


def test_patchpanel_rows_are_anchored(clean_env, tmp_path, client):
    # seed()'s sw1 port carries description "uplink [3]" -> populated
    # position 3; /patchpanel?panel=<name>#p3 must have somewhere to land
    seed(str(tmp_path / "test.db"))
    body = client.get("/patchpanel").text
    assert 'id="p3"' in body


def test_panel_size_sits_on_the_purpose_line(clean_env, tmp_path, client):
    # issue #18: the declared size is data, not a control — in the header's
    # controls slot it sat beside the <h1> and read like part of the name
    clean_env.setenv("PATCHBAY_PANELS", r"Basement:12=\[(\d+)\]")
    seed(str(tmp_path / "test.db"))
    body = client.get("/patchpanel").text
    assert "them · 12 positions</p>" in body
    controls = body.split('<div class="controls">', 1)[1].split("</div>", 1)[0]
    assert "positions" not in controls
# --- map-tiers-fit ---


def test_topology_page_renders_tier_bands(clean_env, tmp_path, client):
    # ADR-0001 Decision 2: labelled lanes drawn behind the nodes, client-side
    # (a lane only renders once it has a visible node), so what ships is the
    # JS that draws them; test_topology_lanes.py runs it.
    seed(str(tmp_path / "test.db"))
    body = client.get("/topology").text

    for name in ("Internet", "Edge", "Switches", "Devices"):
        assert f'"{name}"' in body, name

    # a `fit` control exists in the toolbar, next to nothing else
    assert 'id="fitbtn"' in body

    # layout is a URL mode (issue #11): free is the default (soft rank force,
    # full XY pins), tiers is the opt-in that places every device itself
    assert 'params.get("layout") === "tiers"' in body
    assert 'id="tierbox"' in body
    assert "d3.forceY(d => bandCenter(d.rank))" in body   # free mode's nudge
    # nothing in the lanes moves by hand, so a free layout's pins are safe
    assert ".filter(e => !locked && !TIERS" in body
    assert "if (locked || TIERS) return;" in body

    # the simulation can now shrink further to fit a large map to the frame
    assert "scaleExtent([0.2, 3])" in body


def test_topology_remembers_view_options(clean_env, tmp_path, client):
    # issue #16: a bare /topology restores the remembered state by rewriting
    # the URL before TIERS or readState() look at it; explicit params always
    # win (no merging); focus and foreign params never persist; the snapshot
    # is exempt (SNAPSHOT guards both sides)
    seed(str(tmp_path / "test.db"))
    body = client.get("/topology").text
    assert 'localStorage.getItem("patchbay.topo")' in body
    assert 'localStorage.setItem("patchbay.topo"' in body
    assert '!SNAPSHOT && !location.search && !location.hash.includes("=")' in body
    assert 'keep.delete("focus")' in body


# --- poll-driven refresh (issue #6) ---

def test_freshness_is_null_before_the_first_poll(client):
    r = client.get("/api/freshness")
    assert r.status_code == 200
    assert r.json() == {"last_poll": None}


def test_freshness_reports_the_last_poll_time(client, tmp_path):
    c = sqlite3.connect(str(tmp_path / "test.db"))
    pdb.init(c)
    pdb.save_last_poll(c, ["[ok] test"])
    c.commit()
    c.close()
    ts = client.get("/api/freshness").json()["last_poll"]
    assert isinstance(ts, float) and ts > 0


def test_pages_refresh_by_freshness_not_by_timer(client, tmp_path):
    """The blind 60-second meta refresh is gone everywhere; every shell page
    carries the freshness script instead, and the header age is tickable."""
    seed(str(tmp_path / "test.db"))
    for page in PAGES:
        body = client.get(page).text
        assert "http-equiv" not in body, page
        assert "/api/freshness" in body, page
    # the tickable header age renders once a source has reported
    c = sqlite3.connect(str(tmp_path / "test.db"))
    pdb.init(c)
    pdb.save_raw(c, source="librenms", endpoint="devices", payload=[])
    c.commit()
    c.close()
    assert 'id="agespan"' in client.get("/").text


def test_fragile_pages_hold_the_refresh(client, tmp_path):
    """Pages whose on-screen state a reload would destroy define the hold
    hook; the plain dashboard does not (it reloads freely). The topology
    map no longer holds itself — its first-touch-holds-forever rule parked
    a browser on 16-hour-old data; the header's auto-refresh toggle is the
    explicit hold now."""
    seed(str(tmp_path / "test.db"))
    for page in ("/ops", "/settings", "/snapshots"):
        assert "patchbayHold" in client.get(page).text, page
    assert "_topoTouched" not in client.get("/topology").text
    body = client.get("/").text
    assert "window.patchbayHold = " not in body


def test_auto_refresh_toggle_and_readable_age(clean_env, tmp_path, client):
    # the header carries an explicit auto-refresh toggle (per-browser,
    # default on) beside the age — and the age reads in human units
    import patchbay.web as web

    assert web.human_age(45) == "45 min"
    assert web.human_age(967) == "16 h"
    assert web.human_age(3000) == "2 d"

    c = sqlite3.connect(str(tmp_path / "test.db"))
    pdb.init(c)
    pdb.save_raw(c, source="librenms", endpoint="devices", payload=[])
    pdb.save_last_poll(c, [])
    c.commit(); c.close()
    body = client.get("/").text
    assert 'id="autoref"' in body
    assert 'aria-pressed' in body
    assert '"patchbay.autorefresh"' in body
    assert "polled <span id=\"pollmin\">0 min</span> ago" in body   # humanized server render
    assert "min ago</span>" not in body      # the raw form is gone


# every page that renders the top bar's ages passes the poll time with them (#290)
HEADER_PAGES = ["/", "/alerts", "/routed", "/topology", "/patchpanel", "/vlans",
                "/drift", "/settings", "/ops", "/snapshots"]


@pytest.mark.parametrize("page", HEADER_PAGES)
def test_every_page_with_the_header_shows_the_poll_time(clean_env, tmp_path, client, page):
    seed(str(tmp_path / "test.db"))
    c = sqlite3.connect(str(tmp_path / "test.db"))
    pdb.init(c)
    pdb.record_source_success(c, "librenms", pdb.now() - 65, pdb.now() - 60)
    pdb.save_last_poll(c, [])
    c.commit(); c.close()
    r = client.get(page)
    assert r.status_code == 200, (page, r.text[:300])
    assert 'id="pollspan"' in r.text, page
    assert "polled <span id=\"pollmin\">0 min</span> ago" in r.text, page


def test_port_graphs_carry_readable_captions(client, tmp_path):
    """Issue #5: rrdtool's legend is illegible vector paths, so the graph row
    names each series in HTML with the image's exact colors and spells out
    the unit suffixes (m = milli, not mega)."""
    seed(str(tmp_path / "test.db"))
    body = client.get("/device/sw1").text
    for needle in ("Errors In", "Discards Out", "#805080",
                   "m = milli (thousandths)", "95th pct"):
        assert needle in body, needle


# --- config version view spacing (issue #12) ---

def test_version_text_never_doubles_newlines(clean_env, monkeypatch):
    """oxidized-web's list-shaped view response carries a trailing newline on
    each element; joining with '\n' doubled every blank line. CRLF string
    bodies doubled the same way in <pre>."""
    import httpx
    from patchbay import config_view

    shapes = [
        ["line one\n", "line two\n", "\n", "line three\n"],   # list w/ newlines
        ["line one", "line two", "", "line three"],           # list w/o
        "line one\r\nline two\r\n\r\nline three\r\n",         # CRLF string
        {"output": "line one\nline two\n\nline three\n"},     # dict, clean
    ]
    for shape in shapes:
        def handler(request, s=shape):
            return httpx.Response(200, json=s)
        client = httpx.Client(transport=httpx.MockTransport(handler),
                              base_url="http://ox.invalid")
        text = config_view.ox_version_text(client, "core1", {"oid": "x"}, 0)
        assert "\n\n\n" not in text, shape       # a blank line stays one blank line
        assert "\r" not in text
        assert text.count("line three") == 1
        assert "line one\nline two\n" in text.replace("\n\n", "\n")


def test_topology_layout_defaults_to_free(client, tmp_path):
    """Issue #11: after real-world use the tier bands lost the default; the
    map arranges freely unless layout=tiers is asked for."""
    seed(str(tmp_path / "test.db"))
    body = client.get("/topology").text
    assert 'layout: "free"' in body                      # the default in DEFAULTS
    assert "if (TIERS) { placeLanes();" in body          # no lanes drawn in free
    assert "d.fx = e.x; d.fy = e.y;" in body             # free pins both axes


def test_topology_first_settle_holds_only_what_settled(client, tmp_path):
    """#52 (Sam): a filter toggle restarts the simulation, which re-flowed
    every unpinned node. After the first settle the settled nodes are held
    where they landed — only those: a node hidden at settle time still sits
    at its seed slot, and holding it there would drop it onto a neighbor
    when a toggle reveals it."""
    seed(str(tmp_path / "test.db"))
    body = client.get("/topology").text
    i = body.index("for (let i = 0; i < 300; ++i) sim.tick();")
    block = body[i:i + 900]
    assert "visNodes.forEach(n => {" in block            # the settled set
    assert "graph.nodes.forEach(n => {" not in block     # never every node
    assert "if (n.fx == null) n.fx = n.x;" in block
    assert "if (n.fy == null) n.fy = n.y;" in block


def test_labeled_unmanaged_node_keeps_vlan_chips(clean_env, tmp_path, client):
    # a custom-labeled unmanaged node no longer encodes its feeding port in
    # its name; the VLAN chips must come from the declaration instead
    clean_env.setenv("PATCHBAY_UNMANAGED", "closet-switch=sw1:1/0/9")
    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    c.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
              "VALUES ('sw1', '1/0/9', 24, 1, 'oxidized')")
    from patchbay.config import load_settings
    from patchbay.normalize import normalize
    s = load_settings()
    normalize(c, declared_unmanaged=s.unmanaged)
    c.commit(); c.close()
    g = _graph(client, tmp_path)
    node = next(n for n in g["nodes"] if n["name"] == "closet-switch")
    assert node["label"] == "closet-switch"
    assert 24 in node["vlans"]


def test_unmanaged_and_vlan_filter_declared_by_alias_reach_the_device(
        clean_env, tmp_path, client):
    # declarations naming the switch by an alias resolve to it on the map
    # too, so the node keeps the filter's VLAN chips (#126)
    clean_env.setenv("PATCHBAY_UNMANAGED", "closet-switch=sw1.example.lan:1/0/9")
    clean_env.setenv("PATCHBAY_VLAN_FILTER", "SW1.example.lan:1/0/9=73")
    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    from patchbay.config import load_settings
    from patchbay.normalize import normalize
    s = load_settings()
    normalize(c, declared_unmanaged=s.unmanaged, vlan_filters=s.vlan_filters)
    c.commit(); c.close()
    g = _graph(client, tmp_path)
    node = next(n for n in g["nodes"] if n["name"] == "closet-switch")
    assert 73 in node["vlans"]
    assert any({e["source"], e["target"]} == {"sw1", "closet-switch"}
               for e in g["links"])


@pytest.mark.parametrize("spelled", ["nas1-st", "nas1-st.example.net"])
def test_an_alias_with_a_domain_folds_a_wired_host(clean_env, tmp_path, client, spelled):
    # #257: the source's name for the second port can lack the domain
    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    c.execute("INSERT INTO aliases (alias, canonical) VALUES "
              "('nas1-st.example.net', 'nas1')")
    for mac, port, name in (("02:00:00:00:08:11", "1/0/5", "nas1"),
                            ("02:00:00:00:08:12", "1/0/6", spelled)):
        pdb.upsert_endpoint(c, mac=mac, source="fdb", device="sw1", interface=port,
                            hostname=name)
    c.commit(); c.close()
    names = [n["name"] for n in _graph(client, tmp_path)["nodes"]]
    assert "nas1" in names and not any(n.startswith("nas1-st") for n in names)


@pytest.mark.parametrize("far", ["h-st", "H-ST", "h-st.example.net"])
@pytest.mark.parametrize("polled", [True, False])
def test_a_declared_cable_to_an_alias_stays_on_the_map(clean_env, tmp_path, far, polled):
    # #257: the map reads h-st as hyp1, so the cable has to end there, also
    # before the next poll resolves the end that the last one stored
    from patchbay.config import load_settings
    from patchbay.normalize import normalize
    from patchbay.web import build_topology_graph
    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    c.execute("INSERT INTO aliases (alias, canonical) VALUES ('h-st.example.net', 'hyp1')")
    if polled:
        normalize(c, {"h-st.example.net": "hyp1"},
                  declared_links=[("sw1", "1/0/19", far, "vmnic7")])
    else:
        pdb.upsert_link(c, a_device="sw1", a_interface="1/0/19", b_device=far,
                        b_interface="vmnic7", source="declared")
    g = build_topology_graph(c, load_settings())
    cables = [{e["source"]: e["a_interface"], e["target"]: e["b_interface"]}
              for e in g["links"] if e["evidence"] == "declared"]
    assert cables == [{"sw1": "1/0/19", "hyp1": "vmnic7"}]
    assert not any(n["name"].lower().startswith("h-st") for n in g["nodes"])
    c.close()


def test_only_a_declared_cables_unknown_end_is_read_as_an_alias(clean_env, tmp_path):
    from patchbay.config import load_settings
    from patchbay.web import build_topology_graph
    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    c.executemany("INSERT INTO aliases (alias, canonical) VALUES (?, ?)", [
        ("h-st.example.net", "hyp1"), ("sw1", "fw1")])
    for port, far, source in (("1/0/8", "hyp1", "declared"), ("1/0/9", "h-st", "lldp")):
        pdb.upsert_link(c, a_device="sw1", a_interface=port, b_device=far,
                        b_interface="vmnic8", source=source)
    g = build_topology_graph(c, load_settings())
    assert [{e["source"], e["target"]} for e in g["links"]
            if "vmnic8" in (e["a_interface"], e["b_interface"])] == [{"sw1", "hyp1"}]
    c.close()


def test_declared_cables_and_components_read_an_alias_as_the_hosts_do(clean_env, tmp_path):
    import dataclasses

    from patchbay.config import load_settings
    from patchbay.web import build_topology_graph
    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    c.executemany("INSERT INTO aliases (alias, canonical) VALUES (?, ?)", [
        ("nas9-st.example.net", "nas9"), ("h-st.example.net", "hyp1")])
    # nas9 is no device: its box is the one that its MAC address has
    pdb.upsert_endpoint(c, mac="02:00:00:00:08:11", source="fdb", device="sw1",
                        interface="1/0/5", hostname="nas9")
    pdb.upsert_link(c, a_device="sw1", a_interface="1/0/6", b_device="nas9-st",
                    b_interface="lan2", source="declared")
    for pair in (("nas9-st", "hyp1"), ("nas9", "h-st")):
        g = build_topology_graph(c, dataclasses.replace(load_settings(), related=[pair]))
        assert [n["name"] for n in g["nodes"] if n["name"].startswith("nas9")] == ["nas9"]
        ties = [(e["source"], e["target"]) for e in g["links"] if e["evidence"] == "oob"]
        assert ties == [("nas9", "hyp1")], pair
    c.close()


def test_the_short_form_of_an_alias_merges_no_two_wired_hosts(clean_env, tmp_path, client):
    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    c.execute("INSERT INTO aliases (alias, canonical) VALUES "
              "('web.mgmt.example.net', 'web-bmc')")
    for mac, port, name in (("02:00:00:00:08:11", "1/0/5", "web"),
                            ("02:00:00:00:08:12", "1/0/6", "web.mgmt.example.net")):
        pdb.upsert_endpoint(c, mac=mac, source="fdb", device="sw1", interface=port,
                            hostname=name)
    c.commit(); c.close()
    names = [n["name"] for n in _graph(client, tmp_path)["nodes"]]
    assert {"web", "web-bmc"} <= set(names)


def test_labeled_unmanaged_node_gets_vlans_from_endpoint_ips(clean_env, tmp_path, client):
    # the last-resort VLAN fallback (addresses of endpoints behind the
    # switch) must find labeled nodes too, not only unmanaged@ names
    clean_env.setenv("PATCHBAY_UNMANAGED", "closet-switch=sw1:1/0/9")
    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    from patchbay.config import load_settings
    from patchbay.normalize import normalize
    s = load_settings()
    normalize(c, declared_unmanaged=s.unmanaged)
    # an endpoint behind the labeled switch with an address in VLAN 24's subnet
    pdb.upsert_endpoint(c, mac="02:00:00:00:08:01", source="fdb",
                        device="closet-switch", interface="?", ip="192.0.2.77")
    c.commit(); c.close()
    g = _graph(client, tmp_path)
    node = next(n for n in g["nodes"] if n["name"] == "closet-switch")
    assert 24 in node["vlans"]


def test_unmanaged_node_behind_a_mac_named_switch_reads_its_port(
        clean_env, tmp_path, client):
    # an unnamed controller switch is stored under its MAC, so the inferred
    # switch's name has colons on both sides of the feeding port; the VLAN
    # chips and the LED of a host behind it read the port from the link
    import json
    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    feeder, ghost = "02:00:00:00:00:a1", "unmanaged@02:00:00:00:00:a1:p9"
    fid = pdb.upsert_device(c, name=feeder, source="unifi", role="switch",
                            status="up")
    pdb.upsert_interface(c, device_id=fid, name="p9", oper_status="up")
    pdb.upsert_device(c, name=ghost, source="inference",
                      role="unmanaged-switch", status="up")
    pdb.upsert_link(c, a_device=feeder, a_interface="p9", b_device=ghost,
                    b_interface="?", source="fdb-inference")
    c.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
              "VALUES (?, 'p9', 24, 1, 'unifi')", (feeder,))
    pdb.upsert_endpoint(c, mac="02:00:00:00:08:02", source="fdb", device=ghost,
                        interface="?", hostname="printer1")
    # a complete poll that began before the host was seen vouches for it
    pdb.set_state(c, "last_poll", json.dumps(
        {"ts": pdb.now(), "started": pdb.now() - 60, "complete": True}))
    c.commit(); c.close()
    g = _graph(client, tmp_path)
    node = next(n for n in g["nodes"] if n["name"] == ghost)
    assert 24 in node["vlans"]
    host = next(n for n in g["nodes"] if n["name"] == "printer1")
    assert host["status"] == "up"
    # the feeding port goes down: the host goes by that port, not by the
    # unmanaged switch's own row, which still reads up
    c = sqlite3.connect(db_path)
    c.execute("UPDATE interfaces SET oper_status = 'down' WHERE name = 'p9'")
    c.commit(); c.close()
    nodes = {n["name"]: n for n in _graph(client, tmp_path)["nodes"]}
    assert nodes["printer1"]["status"] == "unknown"
    assert nodes[ghost]["status"] == "unknown"      # as the switch itself does (#244)


def test_an_unmanaged_switch_is_up_while_any_port_that_feeds_it_is(
        clean_env, tmp_path, client):
    # #244: one name on two ports is one switch with two cables; the feeding
    # device may be one the map doesn't draw, for want of a role, but must be
    # known; and with no known feed, the switch's own row stands, even a stale one
    clean_env.setenv("PATCHBAY_UNMANAGED", 
                     "closet=sw1:1/0/8,closet=sw1:1/0/9,shed=box1:p1,lost=ghost9:1")
    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    sw1 = c.execute("SELECT id FROM devices WHERE name = 'sw1'").fetchone()[0]
    box1 = pdb.upsert_device(c, name="box1", source="librenms", status="up")
    for dev, port in ((sw1, "1/0/8"), (sw1, "1/0/9"), (box1, "p1")):
        pdb.upsert_interface(c, device_id=dev, name=port, oper_status="up")
    from patchbay.config import load_settings
    from patchbay.normalize import normalize
    normalize(c, declared_unmanaged=load_settings().unmanaged)
    pdb.upsert_device(c, name="loose", source="inference", role="unmanaged-switch",
                      status="up")
    c.execute("UPDATE devices SET last_seen = ? WHERE name = 'loose'",
              (pdb.now() - 500 * 60,))
    c.commit()

    def status():
        drawn = {n["name"]: n["status"] for n in _graph(client, tmp_path)["nodes"]
                 if n["role"] == "unmanaged-switch"}
        for name, s in drawn.items():       # its own page agrees (#256)
            assert f'<span class="dot {s}" title="{s}"></span>{name}' in client.get(f"/device/{name}").text
        return drawn

    def down(port):
        c.execute("UPDATE interfaces SET oper_status = 'down' WHERE name = ?", (port,))
        c.commit()

    rest = {"lost": "unknown", "loose": "up"}
    assert status() == {"closet": "up", "shed": "up", **rest}
    # a collector's own spelling of up is still up
    c.execute("UPDATE interfaces SET oper_status = 'Up' WHERE name = 'p1'")
    down("1/0/9")
    assert status() == {"closet": "up", "shed": "up", **rest}
    # and a port that reports no status isn't down
    c.execute("UPDATE interfaces SET oper_status = NULL WHERE name = 'p1'")
    c.commit()
    assert status() == {"closet": "up", "shed": "up", **rest}
    down("1/0/8")
    down("p1")
    assert status() == {"closet": "unknown", "shed": "unknown", **rest}
    c.close()


# --- /configs: patchbay-held firewall history (#23) --------------------------

def _seed_fw_history(db_path):
    from patchbay.collectors.opnsense import save_config_revision
    from tests.test_collectors import _CFG_XML
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    pdb.init(c)
    save_config_revision(c, "fw1", _CFG_XML)
    changed = _CFG_XML.replace("allow lan", "allow lan and dmz").replace(
        "/firewall_rules.php made changes", "rule edited")
    save_config_revision(c, "fw1", changed)
    ids = [r[0] for r in c.execute(
        "SELECT id FROM config_revisions ORDER BY fetched_at, id")]
    c.commit(); c.close()
    return ids


def test_configs_lists_firewall_history_without_oxidized(clean_env, tmp_path, client):
    _seed_fw_history(str(tmp_path / "test.db"))
    r = client.get("/configs")
    assert r.status_code == 200
    assert "fw1" in r.text
    assert "rule edited" in r.text          # timeline carries the description


def test_configs_shows_firewall_history_while_oxidized_is_down(clean_env, tmp_path,
                                                               monkeypatch, client):
    import httpx

    _seed_fw_history(str(tmp_path / "test.db"))
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _ox_mock(monkeypatch, handler)
    r = client.get("/configs")
    assert r.status_code == 200
    assert "unreachable" in r.text.lower()
    assert "fw1" in r.text and "rule edited" in r.text


def test_vm_device_page_lists_its_vnic(clean_env, tmp_path, client):
    # a VM's only interface is a kernel-kind vNIC, so the Ports block is empty
    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    did = pdb.upsert_device(c, name="vm-web1", source="vsphere", role="vm",
                            status="up")
    pdb.upsert_interface(c, device_id=did, name="Network adapter 1",
                         oper_status="up", mac="02:d3:00:00:01:00")
    c.commit(); c.close()
    r = client.get("/device/vm-web1")
    assert r.status_code == 200
    assert "Virtual NICs" in r.text and "Kernel interfaces" not in r.text
    assert "vmk" not in r.text
    assert "Network adapter 1" in r.text and "02:d3:00:00:01:00" in r.text


@pytest.mark.parametrize("vid, pg, shown", [
    (20, "pg-servers", "VLAN 20 · port group pg-servers"),
    (4095, "pg-trunk", "all VLANs (trunk) · port group pg-trunk"),
    (0, "pg-plain", "untagged · port group pg-plain"),
])
def test_vm_device_page_shows_the_port_groups_vlan(
        clean_env, tmp_path, client, vid, pg, shown):
    """#430: the adapter's 802.1Q is its port group's, tagged, trunk, or
    untagged, and names the port group."""
    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    did = pdb.upsert_device(c, name="vm-web1", source="vsphere", role="vm",
                            status="up")
    pdb.upsert_interface(c, device_id=did, name="Network adapter 1",
                         oper_status="up", mac="02:d3:00:00:01:00")
    c.execute("INSERT INTO vnic_vlans (mac, vid, portgroup, source) "
              "VALUES ('02:d3:00:00:01:00', ?, ?, 'vsphere')", (vid, pg))
    c.commit(); c.close()
    assert shown in client.get("/device/vm-web1").text


def test_vm_device_page_shows_the_learned_vlan_without_a_port_group(
        clean_env, tmp_path, client):
    """#430: no port group row, so the VLAN the switches learn the MAC in,
    marked learned; an aged entry says nothing (#429)."""
    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    did = pdb.upsert_device(c, name="vm-web1", source="vsphere", role="vm",
                            status="up")
    pdb.upsert_interface(c, device_id=did, name="Network adapter 1",
                         oper_status="up", mac="02:d3:00:00:01:00")
    sw = c.execute("SELECT name FROM devices WHERE role = 'switch' LIMIT 1").fetchone()[0]
    c.execute("INSERT INTO fdb (device, interface, mac, source, vlan, aged) "
              "VALUES (?, 'x1', '02:d3:00:00:01:00', 'librenms', 299, 0)", (sw,))
    c.execute("INSERT INTO interfaces (device_id, name, oper_status) "
              "SELECT id, 'x1', 'up' FROM devices WHERE name = ?", (sw,))
    c.commit()
    assert "VLAN 299 (learned)" in client.get("/device/vm-web1").text
    c.execute("UPDATE fdb SET aged = 1")
    c.commit(); c.close()
    assert "(learned)" not in client.get("/device/vm-web1").text
    c = sqlite3.connect(db_path)
    c.execute("UPDATE fdb SET aged = 0")
    c.execute("INSERT INTO fdb (device, interface, mac, source, vlan, aged) "
              "SELECT device, interface, mac, source, 300, 0 FROM fdb")
    c.commit()
    # the switches disagree: nothing is guessed
    assert "(learned)" not in client.get("/device/vm-web1").text
    c.execute("DELETE FROM fdb WHERE vlan = 300")
    c.execute("UPDATE devices SET status = 'down' WHERE name = 'vm-web1'")
    c.commit(); c.close()
    assert "(learned)" not in client.get("/device/vm-web1").text


def test_confignode_shows_firewall_revision_and_diff(clean_env, tmp_path, client):
    old_id, new_id = _seed_fw_history(str(tmp_path / "test.db"))
    r = client.get(f"/configs/fw1?v={new_id}")
    assert r.status_code == 200
    assert "allow lan and dmz" in r.text
    assert "FAKEKEYB64" not in r.text
    d = client.get(f"/configs/fw1?v={new_id}&prev={old_id}")
    assert d.status_code == 200
    assert "allow lan and dmz" in d.text    # the diff shows the real change


def test_confignode_links_jump_to_the_result(clean_env, tmp_path, client):
    # #146: the result renders below the versions table, off-screen on a
    # full page, so every link that opens one carries the #cfg fragment
    old_id, new_id = _seed_fw_history(str(tmp_path / "test.db"))
    body = client.get("/configs/fw1").text
    assert f'?v={new_id}#cfg">view' in body
    assert f'?v={new_id}&prev={old_id}#cfg">diff vs previous' in body
    assert '?v=current#cfg">view running config' in body
    assert '<tr class="sel"' not in body
    for q in (f"v={new_id}", f"v={new_id}&prev={old_id}"):
        r = client.get(f"/configs/fw1?{q}").text
        assert '<h2 id="cfg">' in r
        assert r.count('<tr class="sel" aria-current="true">') == 1   # the open version's row
    assert "#cfg" in client.get("/configs").text   # the timeline's links too



# --- /configs/{node} with two histories under one name (#166) ---------------

OX_FW_OLD = "".join(f"line {i}\n" for i in range(30))
OX_FW_V = {"c0ffee0000000000000000000000000000000002":
           OX_FW_OLD.replace("line 7\n", "line 7\n ox-only-change\n"),
           "c0ffee0000000000000000000000000000000001": OX_FW_OLD}
OX_FW_NEW, OX_FW_FIRST = list(OX_FW_V)


def _ox_fw_handler(lists_fw1=True, seen=None):
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if seen is not None:
            seen.append(p)
        if p == "/nodes.json":
            names = ["fw1", "core1"] if lists_fw1 else ["core1"]
            return httpx.Response(200, json=[{"name": n} for n in names])
        if p == "/node/version.json":
            if request.url.params["node_full"] != "fw1":
                return httpx.Response(200, json=[])
            return httpx.Response(200, json=[
                {"oid": oid, "date": f"2026-08-2{i} 10:00:00 +0000",
                 "message": f"ox backup {i}"}
                for i, oid in zip((2, 1), OX_FW_V)])
        if p == "/node/version/view.json":
            return httpx.Response(200, json=OX_FW_V[request.url.params["oid"]])
        if p == "/node/fetch/fw1":
            return httpx.Response(200, text="live ox-only-running\n")
        raise AssertionError(f"unexpected request: {request.url}")
    return handler


def test_confignode_links_stored_history_to_oxidized(clean_env, tmp_path,
                                                     monkeypatch, client):
    old_id, new_id = _seed_fw_history(str(tmp_path / "test.db"))
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")
    _ox_mock(monkeypatch, _ox_fw_handler())
    body = client.get("/configs/fw1").text
    # the stored history opens, as before, and points at Oxidized's
    assert f'<td class="mono">{new_id}</td>' in body
    assert '<strong aria-current="page">stored by patchbay</strong>' in body
    assert '<a href="/configs/fw1?src=oxidized">Oxidized backups</a>' in body
    assert "ox backup" not in body

    ox = client.get("/configs/fw1?src=oxidized").text
    assert "ox backup 2" in ox and "ox backup 1" in ox
    assert f'<td class="mono">{new_id}</td>' not in ox
    assert '<a href="/configs/fw1">stored by patchbay</a>' in ox
    assert '<strong aria-current="page">Oxidized backups</strong>' in ox
    assert "delete all stored revisions" not in ox     # nothing here to delete
    # every link on it stays on Oxidized's history
    assert f'?src=oxidized&v={OX_FW_NEW}&prev={OX_FW_FIRST}#cfg">diff' in ox
    assert '?src=oxidized&v=current#cfg">view running config' in ox
    live = client.get("/configs/fw1?src=oxidized&v=current").text
    assert "live ox-only-running" in live


def test_confignode_opens_an_oxidized_revision_by_its_id(clean_env, tmp_path,
                                                         monkeypatch, client):
    # the (device, revision) pair config_diff takes opens the same version
    # here, from whichever history holds it
    import patchbay.web as web
    from patchbay import config_view, mcp_server
    old_id, new_id = _seed_fw_history(str(tmp_path / "test.db"))
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")
    clean_env.setenv("PATCHBAY_MCP_CONFIG_DIFFS", "on")
    _ox_mock(monkeypatch, _ox_fw_handler())
    monkeypatch.setattr(config_view, "ox_client", web._ox_client)   # config_diff's
    r = client.get(f"/configs/fw1?v={OX_FW_NEW}&prev={OX_FW_FIRST}")
    assert r.status_code == 200
    assert '<span class="dl-add">+ ox-only-change</span>' in r.text
    assert r.text.count('<tr class="sel" aria-current="true">') == 1
    assert '<a href="/configs/fw1">stored by patchbay</a>' in r.text
    diff = mcp_server.config_diff("fw1", OX_FW_NEW)
    assert diff.found and diff.source == "oxidized" and diff.previous == OX_FW_FIRST
    # a stored revision id still opens the stored history
    held = client.get(f"/configs/fw1?v={new_id}&prev={old_id}").text
    assert "allow lan and dmz" in held and "ox-only-change" not in held
    assert mcp_server.config_diff("fw1", str(new_id)).source == "patchbay"
    # ?src=patchbay keeps an unknown revision on the stored history
    pinned = client.get(f"/configs/fw1?src=patchbay&v={OX_FW_NEW}").text
    assert "ox-only-change" not in pinned and f'<td class="mono">{new_id}</td>' in pinned


def test_configs_links_oxidized_rows_of_a_stored_name(clean_env, tmp_path,
                                                      monkeypatch, client):
    _seed_fw_history(str(tmp_path / "test.db"))
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")
    _ox_mock(monkeypatch, _ox_fw_handler())
    body = client.get("/configs").text
    # the timeline's stored rows open the stored history, the Oxidized
    # ones Oxidized's; core1, in Oxidized alone, keeps its plain links
    assert '<a href="/configs/fw1">fw1</a>' in body
    assert '<a href="/configs/fw1?src=oxidized">fw1</a>' in body
    assert (f'/configs/fw1?v={OX_FW_NEW}&amp;prev={OX_FW_FIRST}'
            f'&amp;src=oxidized#cfg">diff') in body
    assert '<a href="/configs/core1">core1</a>' in body


def _device_rows(body):
    import re
    table = body.split("Devices and their last backup")[1]
    return re.findall(r'<tr class="row">(.*?)</tr>', table, re.S)


def test_configs_lists_a_device_once_when_two_methods_back_it_up(
        clean_env, tmp_path, monkeypatch, client):
    # #582: patchbay's firewall history ("fw1", config.xml) and the config
    # backup engine ("fw1.example.net", OpnSense) read as two devices
    import httpx

    db_path = str(tmp_path / "test.db")
    _seed_fw_history(db_path)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    pdb.upsert_device(c, name="fw1", source="opnsense", role="firewall",
                      mgmt_ip="192.0.2.1")
    c.commit(); c.close()
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/nodes.json":
            return httpx.Response(200, json=[
                {"name": "fw1.example.net", "model": "OpnSense", "ip": "192.0.2.1",
                 "last": {"status": "no_connection", "end": "2026-08-22 10:00:00 UTC"}},
                {"name": "core1", "model": "ios", "ip": "192.0.2.2",
                 "last": {"status": "success", "end": "2026-08-22 10:00:00 UTC"}}])
        return httpx.Response(200, json=[])

    _ox_mock(monkeypatch, handler)
    rows = _device_rows(client.get("/configs").text)
    fw = [r for r in rows if ">fw1<" in r]
    assert len(fw) == 1 and len(rows) == 2
    row = fw[0]
    assert "firewall API" in row and "config.xml" in row
    assert "config backup engine" in row and "OpnSense" in row
    assert "(success)" in row and "(no_connection)" not in row
    assert "couldn&#39;t connect or sign in" in row       # in words (#682)
    assert row.index("firewall API") < row.index("config backup engine")
    assert 'href="/configs/fw1"' in row
    assert 'href="/configs/fw1.example.net"' in row
    # the row's dot is the worse of the two
    assert row.index('class="dot down"') < row.index("firewall API")
    # a device with one method keeps a single backup line
    core = next(r for r in rows if ">core1<" in r)
    assert core.count('class="backup"') == 1 and "config backup engine" in core


def test_configs_row_tells_the_held_backup_by_a_key_not_an_oxidized_group(
        clean_env, tmp_path, monkeypatch, client):
    # an Oxidized group may be named "api"; only held history is the firewall API
    import httpx

    db_path = str(tmp_path / "test.db")
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    pdb.init(c)
    pdb.upsert_device(c, name="fw1", source="opnsense", role="firewall")
    c.commit(); c.close()
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/nodes.json":
            return httpx.Response(200, json=[
                {"name": "fw1.example.net", "model": "OpnSense", "group": "api",
                 "last": {"status": "success"}}])
        return httpx.Response(200, json=[])

    _ox_mock(monkeypatch, handler)
    rows = _device_rows(client.get("/configs").text)
    assert len(rows) == 1
    assert "firewall API" not in rows[0] and "config backup engine" in rows[0]


def test_configs_row_names_each_node_that_shares_a_canonical_name(
        clean_env, tmp_path, monkeypatch, client):
    import httpx

    db_path = str(tmp_path / "test.db")
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    pdb.init(c)
    pdb.upsert_device(c, name="fw1", source="opnsense", role="firewall")
    c.commit(); c.close()
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/nodes.json":
            return httpx.Response(200, json=[
                {"name": "fw1.a.example.net", "model": "OpnSense"},
                {"name": "fw1.b.example.net", "model": "OpnSense"}])
        return httpx.Response(200, json=[])

    _ox_mock(monkeypatch, handler)
    rows = _device_rows(client.get("/configs").text)
    assert len(rows) == 1
    assert "fw1.a.example.net" in rows[0] and "fw1.b.example.net" in rows[0]


def test_device_rows_dot_is_the_worst_status():
    from patchbay import config_view

    def row(status):
        return config_view.device_rows([
            {"name": "fw1", "label": "fw1", "page": "/a", "held": True,
             "status": "success"},
            {"name": "fw1.example.net", "page": "/b", "status": status}],
            {"fw1"})[0]["dot"]

    assert [row(s) for s in ("fail", "never", "unknown", "success")] == [
        "down", "unknown", "unknown", "up"]
    assert row("no_connection") == "down"


def test_confignode_stored_history_without_oxidized_twin(clean_env, tmp_path,
                                                         monkeypatch, client):
    import httpx

    from patchbay import config_view
    old_id, new_id = _seed_fw_history(str(tmp_path / "test.db"))
    # no OXIDIZED_URL: no switch, and no Oxidized request
    assert "Oxidized" not in client.get("/configs/fw1").text
    assert client.get("/configs/fw1?src=oxidized").status_code == 503
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")
    seen = []
    _ox_mock(monkeypatch, _ox_fw_handler(lists_fw1=False, seen=seen))
    body = client.get("/configs/fw1").text
    assert "Oxidized backups" not in body and "Couldn't check" not in body
    assert seen == ["/nodes.json"]
    client.get("/configs/fw1?page=1")
    assert seen == ["/nodes.json"]          # paging answers from the cached list
    # a name the cached list lacks is asked again: it may be newly enrolled
    assert client.get("/configs/fw1?src=oxidized").status_code == 404
    assert seen == ["/nodes.json", "/nodes.json"]

    def down(request):
        raise httpx.ConnectError("connection refused", request=request)

    config_view.forget_ox_names()
    _ox_mock(monkeypatch, down)
    body = client.get("/configs/fw1").text
    assert f'<td class="mono">{new_id}</td>' in body and "rule edited" in body
    assert "Couldn't check whether Oxidized also backs up fw1" in body
    assert "Revision " not in body


# --- Oxidized text is scrubbed on the Configs pages (#179) ---

# (line, secret) for each kind of secret scrub_config redacts: keyword
# lines, password hashes, Huawei ciphertext, long base64 runs, URL
# credentials and token paths, PEM key blocks, secret-bearing XML
# elements, and the content stamps patchbay's own history carries.
# Every value is fictional.
OX_SECRET_FORMS = [
    ("enable secret 0 FakeEnable1a", "FakeEnable1a"),
    ("username admin privilege 15 password 0 FakeUserPw2b", "FakeUserPw2b"),
    ("snmp-server community FakeComm3c RO", "FakeComm3c"),
    ("snmp-server host 192.0.2.9 version 2c FakeHostComm4d", "FakeHostComm4d"),
    ("snmp-server user mon grp v3 auth sha FakeAuth5e priv aes 128 FakePriv5f",
     "FakeAuth5e"),
    ("tacacs-server key 7 FakeTacKey6a", "FakeTacKey6a"),
    ("crypto isakmp key 0 FakeIsakmp7b address 192.0.2.1", "FakeIsakmp7b"),
    ("  key-string 7 FakeKeyString8c", "FakeKeyString8c"),
    ("standby 1 authentication text FakeHsrp9d", "FakeHsrp9d"),
    ("/ip ipsec identity add peer=p1 preshared-key=FakeIke10e", "FakeIke10e"),
    ("set password ENC FakeFortiEnc11f", "FakeFortiEnc11f"),
    ("api-key FakeApiKey12a", "FakeApiKey12a"),
    ("Authorization: Bearer FakeBearer13b", "FakeBearer13b"),
    ("PrivateKey = FakeWgPriv14c=", "FakeWgPriv14c"),
    ("\toption psk 'FakeUciPsk15d'", "FakeUciPsk15d"),
    ("mgmt-user admin FakeArubaPw16e", "FakeArubaPw16e"),
    ("admin:$6$salt$FakeHash17f:19000:0:99999:7:::", "FakeHash17f"),
    ("local-user ops %^%#FakeCipher18a%^%#", "FakeCipher18a"),
    ("crypto pki import tp pkcs12 data " + "FakeBlob19b" * 8, "FakeBlob19b"),
    ("fetch https://u:FakeUrlPw20c@mirror.example.net/pub", "FakeUrlPw20c"),
    ("webhook https://hooks.example.net/services/T0/B0/FakeTokenPath21d",
     "FakeTokenPath21d"),
    ("url https://api.example.net/x?t=FakeQuery21e", "FakeQuery21e"),
    ("-----BEGIN RSA PRIVATE KEY-----\nFakePemBody22e\n-----END RSA PRIVATE KEY-----",
     "FakePemBody22e"),
    ("BEGIN EC PRIVATE KEY\nFakeBareKey22f\nEND EC PRIVATE KEY", "FakeBareKey22f"),
    ("<prv>FakeXmlPrv23f</prv>", "FakeXmlPrv23f"),
    ("<apikey>FakeXmlApi24a</apikey>", "FakeXmlApi24a"),
    ("<subscription>FakeSub25b</subscription>", "FakeSub25b"),
    ("<password>redacted:0a1b2c3d</password>", "0a1b2c3d"),
]
OX_SECRETS = [secret for _, secret in OX_SECRET_FORMS]
OX_BASE = "".join(f"interface ethernet 1/1/{i}\n" for i in range(30))
OX_PLAIN, OX_SECRETED, OX_ROTATED = ("a1" * 20, "b2" * 20, "c3" * 20)
OX_SCRUB_V = {
    # newest first: the secrets rotated, the secrets added, a plain baseline
    OX_ROTATED: OX_BASE + "".join(f"{line.replace(s, s + 'X')}\n"
                                  for line, s in OX_SECRET_FORMS),
    OX_SECRETED: OX_BASE + "".join(f"{line}\n" for line, _ in OX_SECRET_FORMS),
    OX_PLAIN: OX_BASE,
}


def _ox_scrub_handler(node="sw9", seen=None):
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/nodes.json":
            return httpx.Response(200, json=[{"name": node}])
        if p == "/node/version.json":
            return httpx.Response(200, json=[
                {"oid": oid, "date": f"2026-08-2{i} 10:00:00 +0000",
                 "message": f"backup {i}"}
                for i, oid in zip((3, 2, 1), OX_SCRUB_V)])
        if p == "/node/version/view.json":
            oid = request.url.params["oid"]
            if seen is not None:
                seen.append(oid)
            return httpx.Response(200, json=OX_SCRUB_V[oid].splitlines(True))
        if p == f"/node/fetch/{node}":
            return httpx.Response(200, text=OX_SCRUB_V[OX_ROTATED])
        raise AssertionError(f"unexpected request: {request.url}")
    return handler


def _assert_scrubbed(body: str) -> None:
    for secret in OX_SECRETS:
        assert secret not in body, secret


def test_confignode_scrubs_oxidized_full_text(clean_env, monkeypatch, client):
    from patchbay.snapshot import scrub_config
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")
    _ox_mock(monkeypatch, _ox_scrub_handler())
    # the live fetch answers with the newest version's text
    for q, oid in ((f"v={OX_SECRETED}", OX_SECRETED), ("v=current", OX_ROTATED)):
        body = client.get(f"/configs/sw9?{q}").text
        _assert_scrubbed(body)
        assert "snmp-server community &lt;redacted&gt;" in body
        assert "interface ethernet 1/1/29" in body     # context survives
        n = scrub_config(OX_SCRUB_V[oid])[1]
        assert f"Secrets redacted: {n} redactions." in body
    # a version with nothing to redact says nothing about it
    plain = client.get(f"/configs/sw9?v={OX_PLAIN}").text
    assert "interface ethernet 1/1/29" in plain and "redact" not in plain


def test_confignode_diffs_scrubbed_oxidized_text(clean_env, monkeypatch, client):
    from patchbay.snapshot import scrub_config
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")
    _ox_mock(monkeypatch, _ox_scrub_handler())
    n = scrub_config(OX_SCRUB_V[OX_SECRETED])[1]
    # every secret line is new here, so the diff adds each one, redacted
    added = client.get(f"/configs/sw9?v={OX_SECRETED}&prev={OX_PLAIN}").text
    _assert_scrubbed(added)
    assert '<span class="dl-add">+snmp-server community &lt;redacted&gt;</span>' in added
    assert (f"0 redactions in\n<span class=\"mono\">{OX_PLAIN[:10]}</span>, "
            f"{n} redactions in\n<span class=\"mono\">{OX_SECRETED[:10]}</span>") in added
    # a secret whose value alone changed leaves no diff line: patchbay diffs
    # the scrubbed texts, so neither the old value nor the new one shows
    rotated = client.get(f"/configs/sw9?v={OX_ROTATED}&prev={OX_SECRETED}").text
    _assert_scrubbed(rotated)
    for secret in OX_SECRETS:
        assert secret + "X" not in rotated
    assert "No differences outside redacted values." in rotated


def test_confignode_scrubs_oxidized_text_of_a_stored_name(clean_env, tmp_path,
                                                          monkeypatch, client):
    # a name with both histories: ?src=oxidized, and an Oxidized revision
    # id that opens from the stored history's page
    _seed_fw_history(str(tmp_path / "test.db"))
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")
    _ox_mock(monkeypatch, _ox_scrub_handler(node="fw1"))
    for q in (f"src=oxidized&v={OX_SECRETED}", f"v={OX_SECRETED}",
              f"src=oxidized&v={OX_SECRETED}&prev={OX_PLAIN}",
              f"v={OX_SECRETED}&prev={OX_PLAIN}", "src=oxidized&v=current"):
        body = client.get(f"/configs/fw1?{q}").text
        assert "redactions" in body, q
        _assert_scrubbed(body)


# --- every surface shows config text through one function (#182) ---

# a firewall config.xml with secrets capture leaves to the scrubber: URL
# credentials and a keyword line under an element with no secret name,
# beside an element capture stamps. Every value is fictional.
def _held_raw(psk: str, rule: str = "") -> str:
    return ("<opnsense>\n"
            f"  <ipsec><Key>{psk}</Key></ipsec>\n"
            "  <system><firmware><mirror>"
            "https://pkgsync:FakeFeedPw-8c1e@mirror.example.net/pub"
            "</mirror></firmware></system>\n"
            "  <snmpd><custom>trapsink 192.0.2.8 FakeTrapComm-5b2d</custom></snmpd>\n"
            + "".join(f"  <rule><descr>rule {i}</descr></rule>\n" for i in range(30))
            + rule + "</opnsense>\n")


HELD_HIDDEN = ("FakeFeedPw-8c1e", "FakeTrapComm-5b2d", "FakePsk-1", "FakePsk-2")


def _seed_held_secrets(db_path) -> tuple[str, str]:
    """Two captured revisions of fw1: the IPsec key rotated and a rule
    added. Returns their ids, oldest first."""
    from patchbay.collectors.opnsense import save_config_revision
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    pdb.init(c)
    pdb.upsert_device(c, name="fw1", source="opnsense", role="firewall")
    save_config_revision(c, "fw1", _held_raw("FakePsk-1"))
    save_config_revision(c, "fw1", _held_raw(
        "FakePsk-2", "  <rule><descr>wan to web</descr></rule>\n"))
    ids = [str(r[0]) for r in c.execute(
        "SELECT id FROM config_revisions ORDER BY fetched_at, id")]
    stored = {str(r[0]): r[1] for r in c.execute("SELECT id, text FROM config_revisions")}
    c.commit(); c.close()
    for text in stored.values():        # capture left these to the scrubber
        assert "FakeFeedPw-8c1e" in text and "FakePsk" not in text
    return ids[0], ids[1]


def _page_text(body: str) -> str:
    import html
    return html.unescape(body.split('<pre class="cfg">', 1)[1].split("</pre>", 1)[0])


def _page_diff(body: str) -> list[str]:
    import html
    import re
    return [html.unescape(m) for m in re.findall(r'<span class="dl-\w+">(.*?)</span>', body)]


def test_confignode_scrubs_stored_history(clean_env, tmp_path, client):
    """The stored history goes through the scrubber the snapshot and the MCP
    tools use, so a secret capture leaves in place doesn't reach the page;
    the stored stamps stay, so a rotated key still reads as a change."""
    from patchbay import config_view
    old, new = _seed_held_secrets(str(tmp_path / "test.db"))
    view = client.get(f"/configs/fw1?v={new}").text
    diff = client.get(f"/configs/fw1?v={new}&prev={old}").text
    for body in (view, diff):
        for secret in HELD_HIDDEN:
            assert secret not in body, secret
    text = _page_text(view)
    assert "https://***@mirror.example.net/pub" in text
    assert "  <snmpd><custom>trapsink 192.0.2.8 <redacted>\n" in text
    assert "<Key>redacted:" in text                       # the stored stamp
    with closing(_ro(tmp_path)) as c:
        n = config_view.held_text(c, new, keep_stamps=True)[1]
    assert n == 2 and "Secrets redacted: 2 redactions." in view
    lines = _page_diff(diff)
    assert any(ln.startswith("-  <ipsec><Key>redacted:") for ln in lines)
    assert any(ln.startswith("+  <ipsec><Key>redacted:") for ln in lines)
    assert "+  <rule><descr>wan to web</descr></rule>" in lines


def _ro(tmp_path):
    c = sqlite3.connect(tmp_path / "test.db")
    c.row_factory = sqlite3.Row
    return c


def test_every_surface_shows_a_stored_revision_the_same(clean_env, tmp_path, client):
    """The page, the snapshot, and the MCP tools show one stored revision
    with the same redaction. Only the stamps differ: the page keeps them,
    and text that leaves the host has the constant placeholder."""
    from patchbay import config_view, mcp_server
    from patchbay.config import load_settings
    from patchbay.redact import strip_stamps
    from patchbay.snapshot import write_snapshot
    old, new = _seed_held_secrets(str(tmp_path / "test.db"))
    clean_env.setenv("PATCHBAY_MCP_CONFIG_DIFFS", "on")
    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    with closing(_ro(tmp_path)) as c:
        stored = {oid: c.execute("SELECT text FROM config_revisions WHERE id = ?",
                                 (oid,)).fetchone()[0] for oid in (old, new)}
    shown = {oid: config_view.shown_text(t)[0] for oid, t in stored.items()}

    page = {oid: _page_text(client.get(f"/configs/fw1?v={oid}").text) for oid in (old, new)}
    assert {oid: strip_stamps(t) for oid, t in page.items()} == shown

    snap = write_snapshot(load_settings()).read_text()
    import html
    body = snap.split("<summary>fw1 — ", 1)[1].split("<pre>", 1)[1].split("</pre>", 1)[0]
    assert html.unescape(body) == shown[new]

    out = mcp_server.config_diff("fw1", new)
    assert out.withheld is None and not out.truncated
    assert out.diff == [ln for _, ln in config_view.diff_lines(
        shown[old], shown[new], f"rev {old}", f"rev {new}")]
    # the page's diff, stamps dropped, holds every line the tool returns
    page_diff = [strip_stamps(ln) for ln in _page_diff(
        client.get(f"/configs/fw1?v={new}&prev={old}").text)]
    assert all(ln in page_diff for ln in out.diff[2:])
    (change,) = [c for c in mcp_server.config_changes().changes
                 if c.device == "fw1" and c.previous]
    assert (change.lines_added, change.lines_removed) == (out.lines_added, out.lines_removed)
    blob = snap + out.model_dump_json() + "".join(page.values())
    for secret in HELD_HIDDEN:
        assert secret not in blob, secret


def test_every_surface_shows_an_oxidized_revision_the_same(clean_env, tmp_path,
                                                          monkeypatch, client):
    import html

    import httpx

    from patchbay import config_view, mcp_server
    from patchbay.config import load_settings
    from patchbay.snapshot import write_snapshot
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")
    clean_env.setenv("PATCHBAY_MCP_CONFIG_DIFFS", "on")
    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    handler = _ox_scrub_handler()

    def with_status(request):            # the snapshot reads successful nodes only
        r = handler(request)
        if request.url.path == "/nodes.json":
            return httpx.Response(200, json=[{"name": "sw9", "status": "success"}])
        return r

    _ox_mock(monkeypatch, with_status)
    monkeypatch.setattr(config_view, "ox_client", lambda settings: httpx.Client(
        transport=httpx.MockTransport(with_status), base_url="http://ox.invalid"))
    shown = {oid: config_view.shown_text(t)[0] for oid, t in OX_SCRUB_V.items()}
    for oid in OX_SCRUB_V:
        config_view.forget_ox_texts()
        assert _page_text(client.get(f"/configs/sw9?v={oid}").text) == shown[oid]
    assert _page_text(client.get("/configs/sw9?v=current").text) == shown[OX_ROTATED]

    snap = write_snapshot(load_settings()).read_text()
    body = snap.split("<summary>sw9 — ", 1)[1].split("<pre>", 1)[1].split("</pre>", 1)[0]
    assert html.unescape(body) == shown[OX_ROTATED]

    out = mcp_server.config_diff("sw9", OX_SECRETED)
    assert out.found and out.previous == OX_PLAIN
    want = [ln for _, ln in config_view.diff_lines(
        shown[OX_PLAIN], shown[OX_SECRETED], OX_PLAIN[:10], OX_SECRETED[:10])]
    # every line is new, so the tool withholds it as a rewrite; its counts
    # describe the same diff
    assert out.withheld == "rewrite" and out.diff_line_count == len(want)
    assert (out.lines_added, out.lines_removed) == (
        sum(ln[0] == "+" for ln in want[2:]), sum(ln[0] == "-" for ln in want[2:]))
    page_diff = _page_diff(client.get(f"/configs/sw9?v={OX_SECRETED}&prev={OX_PLAIN}").text)
    assert page_diff == want
    _assert_scrubbed(snap + out.model_dump_json() + "".join(page_diff))


def test_shown_text_never_serves_stamps_cached_for_the_pages():
    """The cache keys on keep_stamps: text that leaves the host must not
    get the stamped copy a page view cached, nor the reverse."""
    from patchbay import config_view
    text = "<a><Key>redacted:0123abcd</Key></a>"
    for order in ((True, False), (False, True)):
        config_view.forget_shown_texts()
        got = {keep: config_view.shown_text(text, keep)[0] for keep in order}
        assert "0123abcd" in got[True] and "0123abcd" not in got[False], order


def test_only_config_view_calls_the_scrubber():
    """Surfaces show config text through config_view.shown_text, never the
    scrubber, raw Oxidized text, or a stored revision directly, so they
    can't drift apart."""
    import re
    from pathlib import Path

    import patchbay
    src = Path(patchbay.__file__).parent
    code = {p.relative_to(src).as_posix(): p.read_text() for p in src.rglob("*.py")}

    def files(pattern: str) -> set[str]:
        return {name for name, text in code.items() if re.search(pattern, text)}

    assert files(r"\bscrub_config\(|\bstrip_stamps\(") == {
        "config_view.py", "config_document.py", "snapshot.py", "redact.py"}
    # config_document.py redacts what goes into the stored history, and shows
    # nothing; snapshot.py only defines the scrubber; redact.py only strip_stamps
    assert len(re.findall(r"\bscrub_config\(", code["snapshot.py"])) == 1
    assert len(re.findall(r"\bstrip_stamps\(", code["redact.py"])) == 1
    # raw Oxidized text: read by the two readers, config_view's web API one
    # and config_repo's repository one (#357); the live config is asked for
    # in config_view, by the snapshot, which hands it straight to
    # shown_text, and by the collector, which parses it and shows none of it
    assert files(r"\box_version_text\(") == {"config_view.py"}
    assert files(r"node/fetch") <= {"config_view.py", "config_repo.py"}
    assert files(r"\bcurrent_text\(|\box_current\(") == {
        "config_view.py", "config_repo.py", "snapshot.py", "collectors/oxidized.py"}
    # stored revision text (any SELECT of config_revisions that isn't an
    # id, sha, or metadata read) only where it is redacted or shown
    assert files(r"SELECT[^;]{0,200}?\btext\b[^;]{0,200}?FROM config_revisions"
                 r"|SELECT \* FROM config_revisions") <= {
        "config_view.py", "snapshot.py", "db.py"}


def test_confignode_caches_scrubbed_oxidized_text(clean_env, monkeypatch, client):
    from patchbay import config_view
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")
    seen = []
    _ox_mock(monkeypatch, _ox_scrub_handler(seen=seen))
    diff = f"/configs/sw9?v={OX_SECRETED}&prev={OX_PLAIN}"
    first = client.get(diff).text
    assert sorted(seen) == sorted([OX_SECRETED, OX_PLAIN])
    # paging, reloading, and viewing a version the diff read: no refetch
    for q in (diff + "&page=2", diff, f"/configs/sw9?v={OX_SECRETED}"):
        client.get(q)
    assert len(seen) == 2
    assert client.get(diff).text == first
    # the cache holds scrubbed text only
    cached = " ".join(t for _, t, _ in config_view._ox_texts.values())
    assert all(secret not in cached for secret in OX_SECRETS)
    # an entry past its time is fetched again
    monkeypatch.setattr(config_view, "OX_TEXTS_TTL", 0.0)
    client.get(f"/configs/sw9?v={OX_SECRETED}")
    assert seen[2:] == [OX_SECRETED]


def test_scrubbed_oxidized_text_cache_is_bounded(clean_env, monkeypatch):
    import httpx

    from patchbay import config_view
    from patchbay.config import load_settings
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")
    monkeypatch.setattr(config_view, "OX_TEXTS_MAX", 2)
    settings = load_settings()
    seen = []
    client = httpx.Client(transport=httpx.MockTransport(_ox_scrub_handler(seen=seen)),
                          base_url="http://ox.invalid")
    rows = {oid: {"oid": oid, "num": i + 1} for i, oid in enumerate(OX_SCRUB_V)}
    for oid in (OX_ROTATED, OX_SECRETED, OX_PLAIN):
        config_view.ox_scrubbed_text(settings, client, "sw9", rows[oid])
    assert len(config_view._ox_texts) == 2
    # the oldest entry went; the newest two answer from the cache
    config_view.ox_scrubbed_text(settings, client, "sw9", rows[OX_SECRETED])
    config_view.ox_scrubbed_text(settings, client, "sw9", rows[OX_PLAIN])
    assert seen == [OX_ROTATED, OX_SECRETED, OX_PLAIN]
    config_view.ox_scrubbed_text(settings, client, "sw9", rows[OX_ROTATED])
    assert seen[3:] == [OX_ROTATED]
    config_view.forget_ox_texts()
    assert config_view._ox_texts == {}


def test_scrubbed_oxidized_text_cache_keys_on_url_node_and_oid(clean_env):
    import httpx

    from patchbay import config_view
    from patchbay.config import load_settings
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.params["node"]
        seen.append((str(request.url.host), p))
        return httpx.Response(200, json=f"hostname {request.url.host} {p}\n")

    row = {"oid": OX_SECRETED, "num": 1}
    texts = set()
    for url in ("http://ox1.example.net", "http://ox2.example.net"):
        clean_env.setenv("OXIDIZED_URL", url)
        settings = load_settings()
        client = httpx.Client(transport=httpx.MockTransport(handler), base_url=url)
        for node in ("sw8", "sw9"):
            texts.add(config_view.ox_scrubbed_text(settings, client, node, row)[0])
            # the same (URL, node, oid) answers from the cache
            config_view.ox_scrubbed_text(settings, client, node, row)
    # one oid under two nodes and two URLs: four fetches, four texts
    assert seen == [("ox1.example.net", "sw8"), ("ox1.example.net", "sw9"),
                    ("ox2.example.net", "sw8"), ("ox2.example.net", "sw9")]
    assert len(texts) == 4


def test_confignode_stored_page_asks_oxidized_only_for_an_oxidized_id(
        clean_env, tmp_path, monkeypatch, client):
    import httpx

    old_id, new_id = _seed_fw_history(str(tmp_path / "test.db"))
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")
    seen, timeouts = [], []
    inner = _ox_fw_handler(seen=seen)

    def handler(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions.get("timeout"))
        return inner(request)

    _ox_mock(monkeypatch, handler)
    body = client.get(f"/configs/fw1?v={new_id}").text
    assert seen == ["/nodes.json"]          # the switch's one question
    assert '<a href="/configs/fw1?src=oxidized">Oxidized backups</a>' in body
    # an empty v, or a whole number, is never an Oxidized id: no lookup
    for q in ("v=", "v=999999", f"v=999999&prev={old_id}"):
        body = client.get(f"/configs/fw1?{q}").text
        assert '<td class="mono">' in body and "Revision " not in body
    assert seen == ["/nodes.json"]
    # a hex id patchbay can't hold is looked up, once, with the short timeout
    body = client.get("/configs/fw1?v=deadbeef0042").text
    assert seen == ["/nodes.json", "/node/version.json"]
    assert timeouts[-1] == {"connect": 3.0, "read": 5.0, "write": 5.0, "pool": 5.0}
    assert ("Version <span class=\"mono\">deadbeef00</span>: neither the stored "
            "history nor Oxidized has it.") in body
    assert f'<td class="mono">{new_id}</td>' in body
    assert '<tr class="sel"' not in body
    assert '<a href="/configs/fw1?src=oxidized">Oxidized backups</a>' in body


def test_confignode_says_when_oxidized_cant_read_a_revision(clean_env, tmp_path,
                                                            monkeypatch, client):
    import httpx

    old_id, new_id = _seed_fw_history(str(tmp_path / "test.db"))
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")

    def down(request):
        raise httpx.ConnectError("connection refused", request=request)

    _ox_mock(monkeypatch, down)
    body = client.get(f"/configs/fw1?v={OX_FW_NEW}&prev={OX_FW_FIRST}").text
    assert ('Version <span class="mono">c0ffee0000</span>: Oxidized gave no '
            'answer.') in body
    assert "Couldn't check whether Oxidized also backs up fw1" in body
    assert f'<td class="mono">{new_id}</td>' in body       # the stored history
    assert '<tr class="sel"' not in body and '<h2 id="cfg">' not in body


def test_confignode_stored_pager_keeps_src_and_drops_a_foreign_revision(
        clean_env, tmp_path, monkeypatch, client):
    c = sqlite3.connect(str(tmp_path / "test.db"))
    c.row_factory = sqlite3.Row
    pdb.init(c)
    for i in range(30):
        c.execute("INSERT INTO config_revisions (device, fetched_at, text, sha, message)"
                  " VALUES (?,?,?,?,?)", ("fw1", 1000 + i, f"cfg {i}", f"h{i}", f"rev-{i:02d}"))
    newest = c.execute("SELECT MAX(id) FROM config_revisions").fetchone()[0]
    c.commit(); c.close()
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")
    seen = []
    _ox_mock(monkeypatch, _ox_fw_handler(seen=seen))
    body = client.get(f"/configs/fw1?src=patchbay&v={OX_FW_NEW}").text
    assert '<a href="/configs/fw1?src=patchbay&amp;page=2">older</a>' in body
    assert "/node/version.json" not in seen      # src=patchbay asks no lookup
    # a stored revision stays open while paging
    body = client.get(f"/configs/fw1?v={newest}").text
    assert f'<a href="/configs/fw1?v={newest}&amp;page=2">older</a>' in body


def test_diff_lines_classes_headers_by_position():
    # an added "++x" or removed "--x" line looks like a file header by its
    # first characters; only the diff's first two lines are headers
    from patchbay.config_view import diff_lines
    old = "\n".join(["a", "--retired", "b"])
    new = "\n".join(["a", "++fresh", "b"])
    lines = diff_lines(old, new, "rev 1", "rev 2")
    assert lines[:2] == [("ctx", "--- rev 1"), ("ctx", "+++ rev 2")]
    assert ("del", "---retired") in lines and ("add", "+++fresh") in lines
    assert diff_lines("same", "same", "a", "b") == []


def test_confignode_styles_a_plus_plus_line_as_added(clean_env, tmp_path, client):
    _seed_fw_history(str(tmp_path / "test.db"))
    c = sqlite3.connect(tmp_path / "test.db")
    for i, text in enumerate(("<a>\n--old\n</a>\n", "<a>\n++new\n</a>\n")):
        c.execute("INSERT INTO config_revisions (device, fetched_at, sha, message, "
                  "author, text) VALUES ('fw9', ?, ?, 'm', 'a', ?)", (100.0 + i, f"s{i}", text))
    c.commit()
    ids = [r[0] for r in c.execute("SELECT id FROM config_revisions WHERE device = 'fw9' "
                                   "ORDER BY id")]
    c.close()
    body = client.get(f"/configs/fw9?v={ids[1]}&prev={ids[0]}").text
    assert '<span class="dl-add">+++new</span>' in body
    assert '<span class="dl-del">---old</span>' in body


# --- config pages: behaviors the config_view refactor must keep (#155) ---

def test_confignode_current_opens_the_newest_held_revision(clean_env, tmp_path, client):
    old_id, new_id = _seed_fw_history(str(tmp_path / "test.db"))
    body = client.get("/configs/fw1?v=current").text
    assert "allow lan and dmz" in body                  # the newest text
    assert f"Config @ {new_id}" in body
    row = body[body.index('<tr class="sel" aria-current="true">'):]
    assert f'<td class="mono">{new_id}</td>' in row[:row.index("</tr>")]


def test_confignode_refuses_a_node_oxidized_doesnt_list(clean_env, monkeypatch, client):
    import httpx

    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path == "/nodes.json":
            return httpx.Response(200, json=[{"name": "core1"}])
        raise AssertionError(f"unexpected request: {request.url}")

    _ox_mock(monkeypatch, handler)
    r = client.get("/configs/not-a-node")
    assert r.status_code == 404 and "unknown oxidized node" in r.text
    assert seen == ["/nodes.json"]      # the name never reached their API


def test_configs_timeline_caps_each_node(clean_env, tmp_path, monkeypatch, client):
    import httpx

    from patchbay import config_view
    c = sqlite3.connect(tmp_path / "test.db")
    c.row_factory = sqlite3.Row
    pdb.init(c)
    for i in range(25):
        c.execute("INSERT INTO config_revisions (device, fetched_at, sha, message, "
                  "author, text) VALUES ('fw1', ?, ?, ?, NULL, 'x')",
                  (1.0e9 + i, f"s{i}", f"held change {i}"))
    c.commit(); c.close()
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")
    versions = [{"oid": f"{i:040x}", "date": f"2026-01-{i + 1:02d} 10:00:00 +0000",
                 "message": f"ox change {i}"} for i in range(25)]

    def handler(request):
        if request.url.path == "/nodes.json":
            return httpx.Response(200, json=[{"name": "core1"}])
        return httpx.Response(200, json=versions[::-1])

    _ox_mock(monkeypatch, handler)
    body = client.get("/configs").text
    per = config_view.OX_TIMELINE_PER_NODE
    assert body.count("held change ") == per and body.count("ox change ") == per
    assert "held change 24" in body and "held change 4<" not in body


def test_configs_keeps_the_nodes_read_before_oxidized_failed(clean_env, monkeypatch,
                                                             client):
    import httpx

    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")

    def handler(request):
        if request.url.path == "/nodes.json":
            # the second entry is no node: reading it raises
            return httpx.Response(200, json=[{"name": "core1", "model": "ios"}, "junk"])
        raise AssertionError(f"unexpected request: {request.url}")

    _ox_mock(monkeypatch, handler)
    body = client.get("/configs").text
    assert "unreachable" in body.lower()
    assert '<a href="/configs/core1">core1</a>' in body

# --- /routed (#17) -----------------------------------------------------------

def test_routed_page_renders_graph(clean_env, tmp_path, client):
    seed(str(tmp_path / "test.db"))
    r = client.get("/routed")
    assert r.status_code == 200
    assert '"rails"' in r.text and '"hosts"' in r.text
    # the shell's staleness indicator renders once any source has polled
    c = sqlite3.connect(str(tmp_path / "test.db"))
    pdb.save_raw(c, source="opnsense", endpoint="arp", payload=[])
    c.commit(); c.close()
    assert 'id="agespan"' in client.get("/routed").text
    # the seeded VLAN reaches the page's graph as a rail, and the firewall
    # as a router; page text alone can't show it ("lab" is in "labels")
    import json
    i = r.text.index("const rg = ") + len("const rg = ")
    rg, _ = json.JSONDecoder().raw_decode(r.text, i)
    assert [(x["vid"], x["name"], x["subnets"]) for x in rg["rails"]] == [
        (24, "lab", ["192.0.2.0/24"])]
    assert [x["name"] for x in rg["routers"]] == ["fw1"]
    # empty DB stays a page, not a crash; every state param is accepted
    r2 = client.get("/routed?hosts=0&groups=0&focus=v24&view=evidence&axis=v")
    assert r2.status_code == 200
    assert 'id="rview-evidence"' in r2.text     # the segmented control exists
    # protocol mode (#50): the third radio and its family select
    r3 = client.get("/routed?view=protocol&proto=6")
    assert r3.status_code == 200
    assert 'id="rview-protocol"' in r3.text and 'id="rproto"' in r3.text
    assert '"families": [4]' in r3.text
    # load mode (#50): the radio, its now/peak select, and the peak flag
    r4 = client.get("/routed?view=load&load=peak")
    assert r4.status_code == 200
    assert 'id="rview-load"' in r4.text and 'id="rload"' in r4.text
    assert '"peak_ready": false' in r4.text


def test_maps_ship_a_lock_toggle_open_locked(clean_env, tmp_path, client):
    # #538, #583: a lock button beside fit on both live maps; live pages open
    # locked (a saved "0" in localStorage, set by unlocking, still wins)
    seed(str(tmp_path / "test.db"))
    topo = client.get("/topology").text
    routed = client.get("/routed").text
    for body, lock_id, fit_id in ((topo, "lockbtn", "fitbtn"), (routed, "r-lock", "r-fit")):
        assert f'id="{lock_id}"' in body and f'id="{fit_id}"' in body
        assert body.index(f'id="{lock_id}"') < body.index(f'id="{fit_id}"')
        assert "🔒 locked</button>" in body and "🔓 unlocked</button>" not in body
        assert 'aria-pressed="true"' in body.split(f'id="{lock_id}"', 1)[1].split(">", 1)[0]
        # #578: lock and fit share one pill group on both pages
        between = body[body.index(f'id="{lock_id}"'):body.index(f'id="{fit_id}"')]
        assert "</span>" not in between and "<span" not in between
        assert body[:body.index(f'id="{lock_id}"')].rsplit("<span", 1)[1].startswith(' class="grp"')
        assert 'let locked = true;' in body and 'title="click to unlock' in body
        assert 'the map opens locked' in body
        assert 'localStorage.getItem(LOCK_KEY) !== "0"' in body


def test_topology_first_paint_matches_the_defaults(clean_env, tmp_path, client):
    # #583: richest view by default; the markup agrees with DEFAULTS in the JS
    seed(str(tmp_path / "test.db"))
    body = client.get("/topology").text
    assert 'view: "evidence"' in body and 'hideoff: false, coreonly: false, hosts: true, unmhosts: true' in body
    on = {"hosts", "unmhosts", "edgechips", "zonesbox"}
    off = {"hideoff", "coreonly", "tierbox", "portnames"}
    for i in on | off:
        tag = body.split(f'id="{i}"', 1)[1].split(">", 1)[0]
        assert f'aria-pressed="{"true" if i in on else "false"}"' in tag, i


def test_routed_defaults_and_legend_squares(clean_env, tmp_path, client):
    # #583: Routes by default; the Evidence legend draws each source's square
    seed(str(tmp_path / "test.db"))
    body = client.get("/routed").text
    assert 'view: "routes", load: "now", proto: "all", hosts: true, groups: true' in body
    assert 'axis: "lanes"' in body
    assert 'id="rview-routes" value="routes" checked' in body
    assert 'aria-pressed="false"' in body.split('id="r-axis"', 1)[1].split(">", 1)[0]
    legend = body.split('id="rlegend"', 1)[1].split("</div>", 1)[0]
    for src in ("firewall", "switch", "controller", "hypervisor", "ipam", "route"):
        assert f'<rect width="8" height="8" rx="1.5" stroke="var(--card)" stroke-width="0.75" fill="var(--ev-{src})"' in legend
    assert legend.count('class="evsq"') == 6
    assert "squares on a network's tag: every source that reports it, strongest first" in legend
    assert "tag badges" not in legend
    # #598: the lane-colored tag outline never reaches the squares, so the map
    # draws them with the same hairline as the legend
    assert "#routed .vtag rect.evbadge { display: none; stroke: var(--card); stroke-width: 0.75;" in body
    # the badge rule must outrank `#routed .vtag rect { stroke: var(--line) }`
    assert "#routed .vtag rect { fill: var(--vbox, var(--hover)); stroke: var(--line); }" in body
    for src in ("firewall", "switch", "controller", "hypervisor", "ipam", "route"):
        assert f"#routed.evidence .vtag.ev-{src} rect:not(.evbadge) {{" in body


def test_routed_remembers_view_options(clean_env, tmp_path, client):
    # the topology's #16 rule, applied to /routed: a bare visit restores the
    # remembered state by rewriting the URL before rstate reads it; explicit
    # params always win (no merging); focus never persists; the snapshot is
    # exempt (SNAPSHOT guards both sides, and its state never writes)
    seed(str(tmp_path / "test.db"))
    body = client.get("/routed").text
    assert 'localStorage.getItem("patchbay.routed")' in body
    assert 'localStorage.setItem("patchbay.routed"' in body
    assert "if (!SNAPSHOT && !location.search)" in body
    assert 'keep.delete("focus")' in body


# --- /configs canonical display names ---------------------------------------

def test_canonical_label_shortens_known_fqdn_only():
    from patchbay.config_view import canonical_label
    canon = {"core1", "fw1"}
    assert canonical_label("core1.example.internal", canon) == "core1"
    assert canonical_label("core1", canon) == "core1"
    # an FQDN whose first label is not a known device stays whole
    assert canonical_label("mystery.example.internal", canon) == "mystery.example.internal"


def test_routed_graph_json_is_script_safe(clean_env, tmp_path, client):
    # a hostile VLAN name (IPAM free text, LLDP sysnames) must not be able
    # to break out of the routed page's <script> element
    path = str(tmp_path / "test.db")
    seed(path)
    import sqlite3

    c = sqlite3.connect(path)
    c.execute("INSERT OR REPLACE INTO vlans (vid, name, source) "
              "VALUES (66, '</script><script>alert(1)', 'ipam')")
    c.execute("INSERT INTO subnets (cidr, vlan, source) VALUES "
              "('192.0.2.128/29', 66, 'ipam')")
    # an attached host so the rail survives the participation filter
    c.execute("INSERT INTO devices (name, source, role, status) "
              "VALUES ('victim1', 'test', 'host', 'up')")
    c.execute("INSERT INTO interfaces (device_id, name, ip) VALUES "
              "((SELECT id FROM devices WHERE name='victim1'), "
              "'eth0', '192.0.2.130/29')")
    c.commit(); c.close()
    r = client.get("/routed")
    assert r.status_code == 200
    assert "</script><script>alert" not in r.text
    assert "\\u003c/script" in r.text     # the name reached the page, escaped


def test_snapshot_delete_removes_file_and_rejects_traversal(clean_env, tmp_path, client):
    seed(str(tmp_path / "test.db"))
    snaps = tmp_path / "snaps"
    snaps.mkdir()
    f = snaps / "patchbay-20260831-010203.html"
    f.write_text("<html></html>")
    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(snaps))
    r = client.post(f"/snapshots/{f.name}/delete", follow_redirects=False)
    assert r.status_code == 303
    assert not f.exists()
    r = client.post("/snapshots/..%2Fsecrets.html/delete", follow_redirects=False)
    assert r.status_code == 404


def test_config_revision_delete_targets_one_or_all(clean_env, tmp_path, client):
    old_id, new_id = _seed_fw_history(str(tmp_path / "test.db"))
    r = client.post("/configs/fw1/delete", data={"v": str(old_id)},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/configs/fw1"
    body = client.get("/configs/fw1").text
    assert "rule edited" in body            # the newer revision remains
    r = client.post("/configs/fw1/delete", data={"v": "all"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/configs"
    assert "fw1" not in client.get("/configs").text
    # a node without stored history is refused
    assert client.post("/configs/nope/delete", data={"v": "all"}).status_code == 404


def test_topology_graph_draws_tunnel_nodes(clean_env, tmp_path, client):
    """A tunnel is a first-class dashed node hung off its firewall (#42):
    type-labeled, never merged into the WAN cloud, and its interface stays
    out of the port model."""
    import json as _json
    import re

    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.execute("INSERT INTO tunnels (device, type, name, peer, interface, "
              "status, source, last_seen) VALUES "
              "('fw1', 'wireguard', 'site-b', '192.0.2.200:51820', 'wg1', "
              "'up', 'opnsense', ?)", (pdb.now(),))
    c.commit(); c.close()
    body = client.get("/topology").text
    m = re.search(r"const graph = (\{.*?\});\n", body, re.S)
    assert m, "graph JSON not found"
    graph = _json.loads(m.group(1))
    node = next(n for n in graph["nodes"] if n["role"] == "tunnel")
    assert node["label"] == "site-b"
    # the oval shows the type alone (same footprint as the WAN cloud);
    # the peer endpoint moves to the hover title
    assert node["sub"] == "WireGuard"
    assert "192.0.2.200:51820" in node["title"]
    assert node["status"] == "up"
    edge = next(l for l in graph["links"] if "tunnel" in l["cls"])
    assert {edge["source"], edge["target"]} == {"fw1", node["name"]}
    assert edge["alab"] == "wg1"


def test_device_page_splits_kernel_interfaces(clean_env, tmp_path, client):
    """Hypervisor vmk* interfaces get their own section: they carry the
    management addresses but ride the vSwitch, so mixing them into Ports
    made the physical NIC list read wrong."""
    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    hid = c.execute("SELECT id FROM devices WHERE name = 'hyp1'").fetchone()[0]
    pdb.upsert_interface(c, device_id=hid, name="vmk0", oper_status="up")
    c.commit(); c.close()
    body = client.get("/device/hyp1").text
    assert "Kernel interfaces — 1" in body
    assert "no cable ends here" in body
    # a device without kernel ports gets no section
    assert "Kernel interfaces" not in client.get("/device/sw1").text


def test_device_page_lists_vpn_tunnels(clean_env, tmp_path, client):
    """The terminating firewall's page gets a VPN tunnels section separate
    from the port table — tunnels are objects, not interfaces (#42)."""
    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.execute("INSERT INTO tunnels (device, type, name, peer, interface, "
              "status, last_handshake, detail, source, last_seen) VALUES "
              "('fw1', 'wireguard', 'site-b', '192.0.2.200:51820', 'wg1', "
              "'up', ?, 'allowed 172.16.44.0/24', 'opnsense', ?)",
              (pdb.now() - 120, pdb.now()))
    c.execute("INSERT INTO tunnels (device, type, name, status, source, last_seen) VALUES "
              "('fw1', 'wireguard', 'WG_GW', 'not monitored', 'pfsense', ?)", (pdb.now(),))
    c.commit(); c.close()
    body = client.get("/device/fw1").text
    assert '<span class="dot unmonitored"></span>not monitored' in body      # #255
    assert "VPN tunnels" in body
    assert "192.0.2.200:51820" in body
    assert "allowed 172.16.44.0/24" in body
    # a device with no tunnels shows no section
    assert "VPN tunnels" not in client.get("/device/core1").text


# --- rail totals (#46, #567) --------------------------------------------------

def _add_devices(path_or_conn, *rows):
    """rows: (name, role, parent, status, age in seconds)"""
    own = isinstance(path_or_conn, str)
    c = sqlite3.connect(path_or_conn) if own else path_or_conn
    for name, role, parent, status, age in rows:
        c.execute("INSERT INTO devices (name, source, role, parent, status, last_seen) "
                  "VALUES (?, 'test', ?, ?, ?, ?)",
                  (name, role, parent, status, pdb.now() - age))
    if own:
        c.commit()
        c.close()


def test_device_totals_buckets(conn):
    from patchbay.attention import device_totals

    _add_devices(
        conn,
        ("sw1", "switch", None, "up", 0), ("rt1", "router", None, "up", 0),
        ("hyp1", "hypervisor", None, "notResponding", 0), ("ap9", "ap", None, "down", 0),
        # its polling paused in the engine (#552): a decision, never "down"
        ("sw8", "switch", None, "disabled", 0),
        ("mystery", "switch", None, None, 0),                 # unknown: changing (#577)
        ("hyp2", "hypervisor", None, "disconnected", 0),      # vCenter can't reach it: down
        ("old1", "switch", None, "up", 3 * 3600),             # stale outranks "up"
        ("fw1", "firewall", "hyp1", "up", 0),                 # virtualized: a device, once
        ("vm1", "vm", "hyp1", "up", 0), ("vm2", "vm", "hyp1", "poweredOff", 0),
        ("vm3", "vm", None, "down", 0),                       # its host isn't known
        ("vm4", None, "hyp1", "disabled", 0), ("vm5", "vm", "hyp1", "up", 3 * 3600),
        ("vm6", "vm", "hyp1", None, 0),
        # on no card, so in no count: a guess, and a host with no role
        ("unmanaged@sw1:1/0/9", "unmanaged-switch", None, "up", 0),
        ("box1", None, None, "up", 0))
    assert device_totals(conn) == {
        "total": 9, "up": 3, "down": 3, "paused": 1, "stale": 1, "changing": 1,
        "vms": {"total": 6, "up": 1, "off": 2, "paused": 1, "stale": 1, "changing": 1}}


def test_device_dots_use_the_state_the_rail_counts(clean_env, tmp_path, client):
    """#577: a dot's color and the rail's count read one state function."""
    path = str(tmp_path / "test.db")
    seed(path)
    _add_devices(
        path,
        ("sw2", "switch", None, "up", 0), ("sw3", "switch", None, "disabled", 0),
        ("sw4", "switch", None, "up", 3 * 3600),
        ("hyp2", "hypervisor", None, "notResponding", 0),
        ("hyp3", "hypervisor", None, "disconnected", 0),
        ("ap1", "ap", None, "upgrading", 0), ("ap2", "ap", None, "heartbeat_missed", 0),
        ("vm-off", "vm", "hyp1", "poweredOff", 0), ("vm-down", "vm", "hyp1", "down", 0))
    body = client.get("/").text

    def dot(name):
        return re.search(r'<span class="dot ([\w ]+)" title="[^"]*"></span>(?:<a[^>]*>)?'
                         + re.escape(name) + r'<', body).group(1)

    assert dot("sw2") == "up"
    assert dot("sw3") == "disabled"             # paused: amber
    assert dot("sw4") == "stale"                # unreported for hours, not green
    assert dot("hyp2") == "down" and dot("hyp3") == "down"
    assert dot("ap1") == "unknown" and dot("ap2") == "unknown"   # in transition: amber
    assert dot("vm-off") == "off" and dot("vm-down") == "off"    # a VM that is off: gray
    # the raw word stays as the tooltip
    assert 'title="notResponding"' in body and 'title="heartbeat_missed"' in body
    # the rail's down count is exact: the not-responding and the disconnected
    # host, plus the seeded ones that are down
    from patchbay.attention import device_totals
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    down = device_totals(c)["down"]
    c.execute("DELETE FROM devices WHERE name = 'hyp3'")
    assert device_totals(c)["down"] == down - 1
    c.close()
    assert f"{down} down" in _rail(body)["/#devices"][0]
    # the device page and the map data agree
    assert 'class="dot down" title="disconnected"' in client.get("/device/hyp3").text
    from patchbay.attention import device_dot
    assert device_dot({"status": "disconnected", "last_seen": pdb.now(), "role": "hypervisor",
                       "parent": None}) == "down"


def test_map_nodes_carry_the_rails_dot(clean_env, tmp_path, client):
    """#577: a device whose status says up but that nobody has reported for
    hours is stale on the map, as in the rail; camelCase statuses are down."""
    path = str(tmp_path / "test.db")
    seed(path)
    _add_devices(path, ("old1", "switch", None, "up", 3 * 3600),
                 ("hyp2", "hypervisor", None, "NotResponding", 0),
                 ("hyp3", "hypervisor", None, "notResponding", 0),
                 ("ap1", "ap", None, "upgrading", 0))
    nodes = {n["name"]: n for n in _graph(client, tmp_path)["nodes"]}
    assert nodes["old1"]["status"] == "up" and nodes["old1"]["dot"] == "stale"
    assert nodes["hyp2"]["dot"] == nodes["hyp3"]["dot"] == "down"
    assert nodes["ap1"]["dot"] == "unknown"
    assert nodes["sw1"]["dot"] == "up"


def test_unmanaged_switch_dot_is_never_aged():
    from patchbay.attention import device_dot
    for seen in (None, pdb.now() - 30 * 86400):
        assert device_dot({"status": "up", "last_seen": seen, "role": "unmanaged-switch",
                           "parent": None}) == "up"
    # a polled device with no last_seen is stale
    assert device_dot({"status": "up", "last_seen": None, "role": "switch",
                       "parent": None}) == "stale"


def test_stale_dot_tooltip_names_both(clean_env, tmp_path, client):
    path = str(tmp_path / "test.db")
    seed(path)
    _add_devices(path, ("old1", "switch", None, "up", 3 * 3600))
    body = client.get("/").text
    assert re.search(r'dot stale" title="up · not reported for 2 h"></span><a[^>]*>old1<', body)


def test_guest_running_count_leaves_out_a_stale_vm(clean_env, tmp_path, client):
    path = str(tmp_path / "test.db")
    seed(path)                                                # vm-a (up) on hyp1
    _add_devices(path, ("vm-old", "vm", "hyp1", "up", 3 * 3600),
                 ("vm-off", "vm", "hyp1", "poweredOff", 0))
    assert "1/3 VMs running" in client.get("/").text


def test_snapshot_dots_match_the_live_page(clean_env, tmp_path, client):
    from patchbay.config import load_settings
    from patchbay.snapshot import generate
    path = str(tmp_path / "test.db")
    seed(path)
    _add_devices(path, ("old1", "switch", None, "up", 3 * 3600),
                 ("hyp2", "hypervisor", None, "notResponding", 0),
                 ("ap1", "ap", None, "upgrading", 0))
    snap = generate(load_settings())
    live = client.get("/").text
    for name in ("sw1", "old1", "hyp2", "ap1"):
        rx = (r'<span class="dot ([\w ]+)" title="[^"]*"></span>(?:<a[^>]*>)?'
              + re.escape(name) + r'<')
        assert re.search(rx, snap).group(1) == re.search(rx, live).group(1), name


def test_disconnected_host_is_down_for_the_alert_rule():
    from patchbay.attention import DOWN_STATES
    assert "disconnected" in DOWN_STATES


def _rail(body):
    """The rail's totals: {href: (its text, its markup)}, spaces collapsed."""
    nav = body[body.index('<nav class="rail"'):body.index("</nav>", body.index('<nav class="rail"'))]
    worst = r'<span class="tot worst">.*?</span>'             # collapsed-only, not a word of the line
    return {href: (" ".join(re.sub(r"<[^>]+>", " ", re.sub(worst, "", inner)).split()), attrs + inner)
            for attrs, href, inner in re.findall(
                r'<a (class="rail-totals[^"]*" href="([^"]+)"[^>]*>)(.*?)</a>', nav, re.S)}


def _worst(body):
    """The collapsed rail's one status for each total: {href: (dot, count)}."""
    out = {}
    for href, (_, markup) in _rail(body).items():
        dot, n = re.search(r'tot worst"><i class="dot (\w+)"></i>(\d+)</span>', markup).groups()
        out[href] = (dot, int(n))
    return out


@pytest.mark.parametrize("counts,want", [
    ({"up": 5, "down": 3, "stale": 1, "off": 2}, ("down", 3)),        # only the worst level
    ({"up": 5, "stale": 1, "paused": 2, "changing": 4, "off": 6}, ("stale", 7)),
    ({"up": 5, "paused": 2, "off": 6}, ("stale", 2)),
    ({"up": 2, "unknown": 1, "unmonitored": 3}, ("stale", 1)),       # a gateway's
    ({"up": 2, "unmonitored": 1}, ("off", 1)),
    ({"up": 8, "off": 6}, ("off", 6)),
    ({"up": 8, "down": 0, "off": 0}, ("up", 8)),
    ({"up": 0, "down": 0}, None)])
def test_worst_count_is_the_worst_level_only(counts, want):
    from patchbay.attention import worst_count
    assert worst_count(counts) == want


def test_worst_count_levels_are_the_dots_colors(clean_env, tmp_path, client):
    # one level is one color, so the collapsed rail's dot matches the dots elsewhere
    from patchbay.attention import DOT_CLASS, worst_count
    seed(str(tmp_path / "test.db"))
    css = client.get("/").text
    def color(cls):
        return re.findall(r"\.%s\b[^{}]*\{[^}]*?background: (var\(--\w+\))" % cls, css)[-1]
    for state, cls in DOT_CLASS.items():
        assert color(worst_count({state: 1})[0]) == color(cls), state


def test_rail_counts_devices_and_vms_apart(clean_env, tmp_path, client):
    # every shell page's rail carries both; the numbers come from one shared
    # query, not the handler
    path = str(tmp_path / "test.db")
    seed(path)                                                # sw1 fw1 hyp1 + vm-a
    _add_devices(path, ("ap9", "ap", None, "down", 0), ("old1", "switch", None, "up", 4 * 3600))
    for p in ("/", "/vlans", "/device/sw1", "/routed"):
        rail = _rail(client.get(p).text)
        assert rail["/#devices"][0] == "5 devices 3 up 1 down 1 stale", p
        assert rail["/guests?state=all"][0] == "1 VM 1 up 0 off", p
    # powering a VM off changes the VM line only, and is never "down"
    c = sqlite3.connect(path)
    c.execute("UPDATE devices SET status = 'poweredOff' WHERE name = 'vm-a'")
    c.commit(); c.close()
    rail = _rail(client.get("/").text)
    assert rail["/#devices"][0] == "5 devices 3 up 1 down 1 stale"
    assert rail["/guests?state=all"][0] == "1 VM 0 up 1 off"
    assert 'class="dot off"' in rail["/guests?state=all"][1]
    assert "dot down" not in rail["/guests?state=all"][1]
    # a paused device is its own count (#552)
    _add_devices(path, ("sw8", "switch", None, "disabled", 0))
    rail = _rail(client.get("/").text)
    assert rail["/#devices"][0] == "6 devices 3 up 1 down 1 paused 1 stale"
    assert 'aria-label="6 devices · 3 up · 1 down · 1 paused (polling paused)' in rail["/#devices"][1]


def test_rail_device_count_equals_the_overview_cards(clean_env, tmp_path, client):
    path = str(tmp_path / "test.db")
    seed(path)
    _add_devices(path, ("rt1", "router", None, "up", 0), ("ap9", "ap", None, "down", 0),
                 ("fw2", "firewall", "hyp1", "up", 0), ("vm-b", "vm", "hyp1", "down", 0),
                 ("box1", None, None, "up", 0),
                 ("unmanaged@sw1:1/0/9", "unmanaged-switch", None, "up", 0))
    body = client.get("/").text
    cards = re.findall(r'<div class="card (?:switch|router|firewall|ap|hypervisor)"', body)
    assert len(cards) == 6
    assert _rail(body)["/#devices"][0].startswith("6 devices ")
    assert _rail(body)["/guests?state=all"][0] == "2 VMs 1 up 1 off"
    # the headings say the rail's words and numbers, and add up to it (#811)
    heads = [" ".join(re.sub(r"<[^>]+>", " ", h).split())
             for h in re.findall(r"<h[23][^>]*>(.*?)</h[23]>", body, re.S)]
    at = heads.index("Devices (6)")
    assert heads[at:at + 4] == [
        "Devices (6)", "Switches, routers, and firewalls (4) all ports →",
        "Access points (1) all AP clients →", "Hypervisors (1) · 2 VMs all VMs →"]


def test_guests_page_accounts_for_the_rails_vm_count(clean_env, tmp_path, client):
    path = str(tmp_path / "test.db")
    seed(path)                                                # vm-a on hyp1
    _add_devices(path, ("fw2", "firewall", "hyp1", "up", 0), ("vm-b", "vm", None, "down", 0))
    body = client.get("/guests?state=all").text
    assert _rail(body)["/guests?state=all"][0] == "2 VMs 1 up 1 off"
    # the list holds both VMs, the one with no known host too, and says why
    # it is one longer than the rail's count
    assert "all (3)" in body
    assert 'href="/device/vm-b"' in body and 'href="/device/None"' not in body
    assert "The rail counts fw2 under devices, not VMs." in body
    assert 'href="/device/vm-b"' in client.get("/").text      # hostless, not hidden
    # nothing to explain without one
    c = sqlite3.connect(path)
    c.execute("DELETE FROM devices WHERE name = 'fw2'")
    c.commit(); c.close()
    assert "The rail counts" not in client.get("/guests?state=all").text


def test_overview_roles_are_the_network_roles():
    # normalize's list decides what is a device and not a VM; a role added
    # there needs a card section on the Overview, or the rail skips it
    from patchbay.attention import DEVICE_ROLES
    from patchbay.normalize import NETWORK_ROLES

    assert DEVICE_ROLES == NETWORK_ROLES


def _rules(body, part, prop):
    """{selector: value} of the style rules that set `prop` for `part`."""
    css = _re.sub(r"/\*.*?\*/", "", " ".join(_re.findall(r"<style>(.*?)</style>", body, _re.S)),
                  flags=_re.S)
    return {s.strip(): v.strip() for sel, rule in _re.findall(r"([^{}]+)\{([^{}]*)\}", css)
            for s in sel.split(",") if part in s
            for k, _, v in (d.partition(":") for d in rule.split(";")) if k.strip() == prop}


def test_the_expanded_rail_hides_the_worst_count(client):
    """Its rule must be more specific than the one that shows each count."""
    rules = _rules(client.get("/").text, ".tot", "display")
    assert rules[".rail-totals .tot"] == "flex"
    assert {s: v for s, v in rules.items() if "worst" in s} == {
        ".rail-totals .tot.worst": "var(--rail-tot-worst)"}


def test_only_the_totals_have_small_rail_icons(client):
    body = client.get("/").text
    for side in ("width", "height"):
        assert _rules(body, ".rail-icon", side) == {
            ".rail-icon": "16px", ".rail-totals .rail-icon": "13px"}


def test_rail_totals_sit_under_overview_and_shrink_when_collapsed(
        clean_env, tmp_path, client):
    path = str(tmp_path / "test.db")
    seed(path)
    body = client.get("/").text
    at = [body.index(x) for x in ('data-name="Overview"', 'class="rail-totals"',
                                  'class="rail-totals vm"', 'data-name="Alerts"')]
    assert at == sorted(at)
    # .more is what the collapsed rail hides: everything but the icon, the
    # total, and .worst, which only it shows (#651)
    assert _rail(body)["/#devices"][1].count('class="tot more"') == 2       # up, and 0 down
    assert body.count("--rail-tot-more: none") == 2                 # collapsed, and 640px
    assert body.count("--rail-tot-worst: none") == 1 and body.count("--rail-tot-worst: flex") == 2
    # the VM line stays collapsed (#596), and reads the same way as the devices'
    vm = _rail(body)["/guests?state=all"][1]
    assert 'class="rail-totals vm"' in vm and "rail-totals more" not in vm
    assert vm.count('class="tot more"') == 2 and 'class="tot"' not in vm
    for line in _rail(body).values():
        assert line[1].index('class="rail-icon"') < line[1].index('class="n"')
        assert line[1].count("tot worst") == 1
    assert _worst(body) == {"/#devices": ("up", 3), "/guests?state=all": ("up", 1)}   # all up: the totals
    _add_devices(path, ("ap9", "ap", None, "down", 0))
    assert _worst(client.get("/").text)["/#devices"] == ("down", 1)
    # a VM that is off counts grey, and one no source reports outranks it
    _add_devices(path, ("vm-b", "vm", "hyp1", "down", 0), ("vm-c", "vm", "hyp1", "down", 0))
    assert _worst(client.get("/").text)["/guests?state=all"] == ("off", 2)
    _add_devices(path, ("vm-d", "vm", "hyp1", "up", 4 * 3600))
    assert _worst(client.get("/").text)["/guests?state=all"] == ("stale", 1)
    # no VMs, no VM line
    c = sqlite3.connect(path)
    c.execute("DELETE FROM devices WHERE role = 'vm'")
    c.commit(); c.close()
    assert set(_rail(client.get("/").text)) == {"/#devices"}


# --- topology: port names on hover (#48) --------------------------------------

def test_topology_port_names_are_a_toggle(clean_env, tmp_path, client):
    # the labels stay in the graph (the client places them per tick) but
    # the default paint hides them until an edge or device is hovered; the
    # `ports` state key shows them all and round-trips like any other
    seed(str(tmp_path / "test.db"))
    body = client.get("/topology").text
    assert 'id="portnames"' in body
    assert "#topo:not(.ports) .portlab:not(.show)" in body   # the gate
    assert 'class="hit"' in body or '"hit"' in body            # wide hover twin
    assert client.get("/topology?ports=1").status_code == 200
    assert _graph_at(client, "?ports=1") == _graph(client, tmp_path)   # paint, not data


# --- topology: node cards (#44) -----------------------------------------------

def test_topology_nodes_carry_hypervisor_specs(clean_env, tmp_path, client):
    # the graph node carries the mini-specs line (hypervisors only, gated on
    # data), and the device and overview cards print the same string
    seed(str(tmp_path / "test.db"))
    g = _graph(client, tmp_path)
    by = {n["name"]: n for n in g["nodes"]}
    assert by["hyp1"]["specs"] == "8c · 32 GB"
    assert by["sw1"]["specs"] == ""
    assert "8c · 32 GB" in client.get("/device/hyp1").text
    assert "8c · 32 GB" in client.get("/").text


# --- topology: node detail panel (#45) ----------------------------------------

def test_topology_panel_reads_from_the_graph(clean_env, tmp_path, client):
    # the panel is plain markup beside the map, filled client-side from
    # node fields the graph now carries (address, hardware, os, parent,
    # age) — no per-click round trip, so the snapshot has it too. `sel`
    # is state like any other: accepted, and never a server-side filter.
    seed(str(tmp_path / "test.db"))
    body = client.get("/topology").text
    assert 'id="npanel"' in body and 'class="mapwrap"' in body
    g = _graph(client, tmp_path)
    by = {n["name"]: n for n in g["nodes"]}
    assert by["sw1"]["mgmt"] == "192.0.2.2"
    assert by["sw1"]["hw"] == "ExampleSwitch 24"
    assert by["fw1"]["os"] == "opnsense 26.1"
    assert by["sw1"]["seen"] is not None and by["sw1"]["seen"] < 5
    assert _graph_at(client, "?sel=sw1") == g


# --- topology: derived zones (#47) --------------------------------------------

def test_topology_zones_derive_from_parents(clean_env, tmp_path, client):
    # a hypervisor whose guest is a node on the map gets a zone; the cluster
    # zone appears once two hypervisors share a vSphere, named after the
    # server like the routed view's box. Computed, never drawn by hand.
    path = str(tmp_path / "test.db")
    seed(path)
    assert _graph(client, tmp_path)["zones"] == []      # fw1 has no parent yet
    c = sqlite3.connect(path)
    c.execute("UPDATE devices SET parent='hyp1' WHERE name='fw1'")
    c.commit(); c.close()
    zones = _graph(client, tmp_path)["zones"]
    assert zones == [{"id": "hyp:hyp1", "kind": "hyp", "label": "hyp1",
                      "members": ["hyp1", "fw1"]}]
    c = sqlite3.connect(path)
    c.execute("INSERT INTO devices (name, source, role, status, last_seen) VALUES "
              "('hyp2', 'vsphere', 'hypervisor', 'up', strftime('%s','now'))")
    c.commit(); c.close()
    clean_env.setenv("VSPHERE_HOST", "vc-demo.example.net")
    zones = _graph(client, tmp_path)["zones"]
    assert [z["id"] for z in zones] == ["hyp:hyp1", "cluster"]
    assert zones[1]["label"] == "vc-demo"
    assert zones[1]["members"] == ["hyp1", "fw1", "hyp2"]
    body = client.get("/topology").text
    assert 'id="zonesbox"' in body
    assert _graph_at(client, "?zones=0") == _graph(client, tmp_path)


def test_load_view_shows_the_busier_end(conn, clean_env):
    """Both ends of a cable read the same wire through different windows
    (#53): when both report, the edge carries the busier reading, for the
    current figure and the peak separately, whichever end sorts first."""
    from patchbay.config import load_settings
    from patchbay.web import build_topology_graph
    ap = pdb.upsert_device(conn, name="ap1", source="unifi", role="ap", status="up")
    sw = pdb.upsert_device(conn, name="sw1", source="librenms", role="switch", status="up")
    # ap1 sorts first, so it is the a-end: its current reading is the lower
    # one and its peak the higher one, so each figure must be picked alone
    pdb.upsert_interface(conn, device_id=ap, name="eth0", oper_status="up",
                         speed_bps=1_000_000_000, in_bps=100_000_000, out_bps=50_000_000)
    pdb.upsert_interface(conn, device_id=sw, name="Port 1", oper_status="up",
                         speed_bps=1_000_000_000, in_bps=50_000_000, out_bps=300_000_000)
    pdb.upsert_link(conn, a_device="ap1", a_interface="eth0",
                    b_device="sw1", b_interface="Port 1", source="unifi")
    for dev, iface, pk in (("ap1", "eth0", 900_000_000), ("sw1", "Port 1", 600_000_000)):
        conn.execute("INSERT INTO rate_history (device, interface, ts, in_bps, out_bps) "
                     "VALUES (?, ?, ?, ?, 0)", (dev, iface, pdb.now(), pk))
    edge = next(e for e in build_topology_graph(conn, load_settings())["links"]
                if {e["source"], e["target"]} == {"ap1", "sw1"})
    assert edge["util"] == 30.0         # the switch's 300M out, not the AP's 100M
    assert edge["putil"] == 90.0        # the AP's peak, not the switch's


@pytest.mark.parametrize("slow_end", ["eth0", "Port 1"])
def test_edge_speed_is_the_slowest_end_whichever_end_reports_it(conn, clean_env, slow_end):
    """The map's edge speed, label, and slow tier come from the slowest known
    end, so the same readings drawn with the ends swapped give the same edge."""
    from patchbay.config import load_settings
    from patchbay.web import build_topology_graph
    ap = pdb.upsert_device(conn, name="ap1", source="unifi", role="ap", status="up")
    sw = pdb.upsert_device(conn, name="sw1", source="librenms", role="switch", status="up")
    for dev, name in ((ap, "eth0"), (sw, "Port 1")):
        pdb.upsert_interface(conn, device_id=dev, name=name, oper_status="up",
                             speed_bps=100_000_000 if name == slow_end else 1_000_000_000)
    pdb.upsert_link(conn, a_device="ap1", a_interface="eth0",
                    b_device="sw1", b_interface="Port 1", source="unifi")
    edge = next(e for e in build_topology_graph(conn, load_settings())["links"]
                if {e["source"], e["target"]} == {"ap1", "sw1"})
    assert edge["speed_bps"] == 100_000_000


@pytest.mark.parametrize("swap", [False, True])
@pytest.mark.parametrize("a_speed, b_speed, caps, label, cls", [
    # both ends declare a capacity: the lower wins, below the 10G port
    (10, 10, (3, 5), "10G (3G)", "ap"),
    # one end's capacity is below the slower port: shown
    (10, 1, (None, 0.5), "1G (500M)", "ap"),
    # a capacity above the slower port is not shown, even on the faster end
    (10, 1, (3, None), "1G", "ap"),
    (1, 1, (3, 5), "1G", "ap"),
    # a slow port keeps its slow tier in the edge class
    (0.1, 1, (None, None), "100M", "ap slow"),
])
def test_edge_capacity_label_needs_a_capacity_below_the_speed(
        conn, clean_env, swap, a_speed, b_speed, caps, label, cls):
    """The label shows a declared capacity only when it is below the edge's
    (slowest-end) speed, and the answer is the same with the ends swapped."""
    import dataclasses
    from patchbay.config import load_settings
    from patchbay.web import build_topology_graph
    G = 1_000_000_000
    ends = [("ap1", "eth0", a_speed, caps[0]), ("sw1", "Port 1", b_speed, caps[1])]
    for name, iface, spd, _ in ends:
        did = pdb.upsert_device(conn, name=name, source="test",
                                role="ap" if name == "ap1" else "switch", status="up")
        pdb.upsert_interface(conn, device_id=did, name=iface, oper_status="up",
                             speed_bps=int(spd * G))
    (a, b) = reversed(ends) if swap else ends
    pdb.upsert_link(conn, a_device=a[0], a_interface=a[1],
                    b_device=b[0], b_interface=b[1], source="unifi")
    settings = dataclasses.replace(load_settings(), capacities={
        (n, i): int(c * G) for n, i, _, c in ends if c})
    edge = next(e for e in build_topology_graph(conn, settings)["links"]
                if {e["source"], e["target"]} == {"ap1", "sw1"})
    assert edge["speed"] == label
    assert edge["cls"].endswith("slow") == cls.endswith("slow")


def test_load_peak_ignores_counter_only_samples(conn, clean_env):
    """#83: a sample carrying only error or discard rates says nothing about
    traffic, so a port whose history holds nothing else has no 24-hour peak
    (not a peak of 0)."""
    from patchbay.config import load_settings
    from patchbay.web import build_topology_graph
    for name in ("sw1", "sw2"):
        dev = pdb.upsert_device(conn, name=name, source="librenms", role="switch",
                                status="up")
        pdb.upsert_interface(conn, device_id=dev, name="1/0/1", oper_status="up",
                             speed_bps=1_000_000_000)
        pdb.record_rates(conn, name, "1/0/1", in_errors=0.0, in_discards=900.0)
    pdb.upsert_link(conn, a_device="sw1", a_interface="1/0/1",
                    b_device="sw2", b_interface="1/0/1", source="lldp")
    edge = next(e for e in build_topology_graph(conn, load_settings())["links"]
                if {e["source"], e["target"]} == {"sw1", "sw2"})
    assert edge.get("putil") is None


def test_topology_undo_restores_the_saved_state_and_redraws(client, tmp_path):
    """Undo (#55) moves the drawn node, not only its fixed position — the
    renderer draws x/y and a cooled simulation never copies fx into them —
    and it restores what was saved rather than what was held: a settled
    node's hold must not become a pin on undo (ADR-0001)."""
    html = client.get("/topology").text
    undo = html[html.index("const entry = undoStack.pop();"):][:1400]
    assert "n.fx = prevFx; n.x = prevFx;" in undo
    assert "savePos(name, prevPx, prevPy);" in undo
    assert 'classed("pinned", prevPx != null)' in undo
    assert "savePos(name, prevFx" not in undo


def test_config_keep_text_shows_value_and_source(clean_env):
    clean_env.setenv("PATCHBAY_CONFIG_KEEP", "200")
    from patchbay.web import _config_keep_text
    from patchbay.config import load_settings
    assert _config_keep_text(load_settings()) == "200 per device"
    clean_env.setenv("PATCHBAY_CONFIG_KEEP", "0")
    assert _config_keep_text(load_settings()) == "unlimited per device"
    clean_env.delenv("PATCHBAY_CONFIG_KEEP")
    assert _config_keep_text(load_settings()) == "50 per device · default"


def test_ops_lists_only_what_the_env_file_sets(clean_env, client):
    # Settings has the sources and every other setting (#262)
    clean_env.setenv("LIBRENMS_URL", "https://librenms.example.net")
    clean_env.setenv("LIBRENMS_TOKEN", "t")
    clean_env.setenv("PATCHBAY_CONFIG_KEEP", "200")
    assert "/ops/poll?source=librenms" in client.get("/ops?tab=collect").text
    body = client.get("/ops?tab=env").text
    listed = body.split('id="effconfig"')[1].split("</div>")[0]
    names = _re.findall(r'<td class="mono muted"[^>]*>([^<]*)</td>', listed)
    assert len(names) == 11 and all(n.startswith("PATCHBAY_") for n in names)
    assert {"PATCHBAY_AUTH", "PATCHBAY_ALLOWED_HOSTS", "PATCHBAY_SNAPSHOT_DIR"} <= set(names)
    assert "librenms.example.net" not in body
    assert "https://librenms.example.net" in client.get("/settings/sources").text


def test_configs_keep_line_shows_when_oxidized_unreachable(clean_env, client):
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid")
    r = client.get("/configs")
    assert r.status_code == 200
    assert "unreachable" in r.text
    assert "The history that patchbay stores keeps 50 per device" in r.text


# --- pagination (#68) --------------------------------------------------------

def test_paginate_helper_clamps():
    from patchbay.web import _paginate
    items = list(range(60))
    assert _paginate(items, None)["items"] == items[:25]
    p3 = _paginate(items, "3")
    assert p3["items"] == items[50:] and p3["older"] is None and p3["newer"] == 2
    assert _paginate(items, "99")["page"] == 3      # out of range -> last
    assert _paginate(items, "0")["page"] == 1
    assert _paginate(items, "-4")["page"] == 1
    assert _paginate(items, "abc")["page"] == 1
    assert _paginate([], "5") == {"items": [], "page": 1, "pages": 1, "total": 0,
                                  "newer": None, "older": None}
    assert len(_paginate(list(range(25)), "1")["items"]) == 25
    assert _paginate(list(range(25)), "1")["pages"] == 1
    assert _paginate(list(range(26)), "1")["pages"] == 2


def _seed_snapshots(clean_env, tmp_path, n):
    d = tmp_path / "snaps"
    d.mkdir()
    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(d))
    (d / "patchbay-latest.html").write_text("latest")
    for i in range(n):
        (d / f"patchbay-2025{1 + i // 28:02d}{1 + i % 28:02d}-000000.html").write_text("x")


def test_snapshots_paginates_newest_first(clean_env, tmp_path, client):
    _seed_snapshots(clean_env, tmp_path, 60)
    p1 = client.get("/snapshots").text
    assert p1.count("download</a>") == 25
    assert "page 1 of 3" in p1 and "/snapshots?page=2" in p1
    assert "page=0" not in p1 and "download the latest" in p1
    p3 = client.get("/snapshots?page=3").text
    assert p3.count("download</a>") == 10
    assert "page 3 of 3" in p3 and "/snapshots?page=2" in p3
    assert "page=4" not in p3
    # latest card and settings block stay on every page
    assert "download the latest" in p3 and "Where they go" in p3
    # newest first across pages: the newest file is on page 1 only
    newest = "patchbay-20250304-000000.html"
    assert "/snapshots/" + newest in p1 and "/snapshots/" + newest not in p3
    assert client.get("/snapshots?page=99").text == p3
    assert client.get("/snapshots?page=junk").text == p1


def test_snapshots_tiers_computed_over_full_list(clean_env, tmp_path, client):
    _seed_snapshots(clean_env, tmp_path, 30)
    clean_env.setenv("PATCHBAY_SNAPSHOT_KEEP", "3")
    p1 = client.get("/snapshots").text
    p2 = client.get("/snapshots?page=2").text
    # page 2 holds the 5 oldest; they are outside the keep-3 set
    assert p2.count("download</a>") == 5
    assert p2.count("pruned next snapshot") == 5
    # newest is Feb 2; the 3-day daily window spans Feb 2, Feb 1, Jan 31 (an
    # empty day still counts), so only 2 are kept and 23 of page 1 are pruned
    assert p1.count("pruned next snapshot") == 23


def test_snapshots_single_page_has_no_pager(clean_env, tmp_path, client):
    _seed_snapshots(clean_env, tmp_path, 25)
    assert "newer" not in client.get("/snapshots").text


def test_confignode_paginates_revisions(clean_env, tmp_path, client):
    c = sqlite3.connect(str(tmp_path / "test.db"))
    c.row_factory = sqlite3.Row
    pdb.init(c)
    for i in range(55):
        c.execute("INSERT INTO config_revisions (device, fetched_at, text, sha, message)"
                  " VALUES (?,?,?,?,?)", ("fw1", 1000 + i, f"cfg {i}", f"h{i}", f"rev-{i:02d}"))
    c.commit(); c.close()
    p1 = client.get("/configs/fw1").text
    assert p1.count(">view</a>") == 25
    assert "rev-54" in p1 and "rev-29" not in p1
    assert "page 1 of 3" in p1 and "/configs/fw1?page=2" in p1
    p3 = client.get("/configs/fw1?page=3").text
    assert p3.count(">view</a>") == 5 and "rev-00" in p3
    assert client.get("/configs/fw1?page=500").text == p3
    assert client.get("/configs/fw1?page=x").text == p1


def test_confignode_row_links_keep_page(clean_env, tmp_path, client):
    c = sqlite3.connect(str(tmp_path / "test.db"))
    c.row_factory = sqlite3.Row
    pdb.init(c)
    for i in range(55):
        c.execute("INSERT INTO config_revisions (device, fetched_at, text, sha, message)"
                  " VALUES (?,?,?,?,?)", ("fw1", 1000 + i, f"cfg {i}", f"h{i}", f"rev-{i:02d}"))
    c.commit(); c.close()
    p3 = client.get("/configs/fw1?page=3").text
    assert "&amp;page=3" in p3 or "&page=3" in p3
    assert 'page=3#cfg">view' in p3
    assert "page=" not in client.get("/configs/fw1").text.split("Versions")[1].split("</table>")[0]


def _corrupt(clean_env):
    import os
    with open(os.environ["PATCHBAY_DB"], "r+b") as f:
        f.write(b"garbage" * 200)


def test_ops_survives_really_corrupt_db(clean_env, client):
    # issue #74: a broken file must not 500 the page an operator needs
    cable = {"setting": "cables", "inputs": {"from.device": "sw1", "from.port": "1/0/16",
                                             "to.device": "nas"}}
    assert client.post("/settings/entry", json=cable).status_code == 200
    _corrupt(clean_env)
    r = client.get("/ops")
    assert r.status_code == 200
    assert "Couldn't read the settings" in r.text
    assert "PATCHBAY_AUTH" in r.text
    r = client.get("/settings")
    assert r.status_code == 200 and "Couldn&#39;t read the settings" in r.text
    assert "Export unavailable" in r.text
    # no form but the search, which reads nothing stored
    assert "<form" not in r.text.split('<div class="settings">')[1] and "None yet" not in r.text
    r = client.post("/settings/entry", json=cable)
    assert r.status_code == 409 and "couldn't read" in r.json()["detail"]


def test_graph_proxy_resolves_librenms_device_by_sysname_or_hostname(
        clean_env, monkeypatch, tmp_path, client):
    """patchbay names devices from sysName (switch-a), while LibreNMS
    identifies them by hostname (FQDN/IP). The graph proxy must send
    LibreNMS's own hostname, not the patchbay name, for switch and AP ports."""
    import json

    import httpx

    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.execute("INSERT INTO devices (name, source, role, status, last_seen) "
              "VALUES ('ap-x', 'librenms', 'ap', 'up', ?)", (pdb.now(),))
    ap_id = c.execute("SELECT id FROM devices WHERE name = 'ap-x'").fetchone()[0]
    pdb.upsert_interface(c, device_id=ap_id, name="eth0", oper_status="up")
    c.execute(
        "INSERT INTO raw_payloads (source, endpoint, fetched_at, payload) "
        "VALUES ('librenms', 'devices', ?, ?)",
        (pdb.now(), json.dumps([
            {"device_id": 12, "hostname": "switch-a.example.test", "sysName": "sw1"},
            {"device_id": 6, "hostname": "192.0.2.50", "sysName": "ap-x"},
        ])))
    c.commit()
    c.close()
    clean_env.setenv("LIBRENMS_URL", "http://librenms.example.test")
    clean_env.setenv("LIBRENMS_TOKEN", "t0ken")
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if "switch-a.example.test" in request.url.path or "/192.0.2.50/" in request.url.path:
            return httpx.Response(200, content=b"<svg></svg>", request=request,
                                  headers={"Content-Type": "image/svg+xml"})
        return httpx.Response(404, json={}, request=request)

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: real(
        *a, **{**k, "transport": httpx.MockTransport(handler)}))
    r = client.get("/graph", params={"device": "sw1", "iface": "1/0/1"})
    assert r.status_code == 200
    r = client.get("/graph", params={"device": "ap-x", "iface": "eth0"})
    assert r.status_code == 200
    assert any("/switch-a.example.test/ports/1/0/1/port_bits" in p for p in seen)
    assert any("/192.0.2.50/ports/eth0/port_bits" in p for p in seen)


def _graph_proxy_probe(clean_env, monkeypatch, tmp_path, client, lnms_devices,
                       device, known=("sw1",)):
    """Ask /graph for `device` with a cached LibreNMS device list; returns
    (status, the LibreNMS paths the proxy fetched)."""
    import json

    import httpx

    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    for n in known:
        if not c.execute("SELECT 1 FROM devices WHERE name = ?", (n,)).fetchone():
            c.execute("INSERT INTO devices (name, source, role, status, last_seen) "
                      "VALUES (?, 'librenms', 'switch', 'up', ?)", (n, pdb.now()))
    c.execute("INSERT INTO raw_payloads (source, endpoint, fetched_at, payload) "
              "VALUES ('librenms', 'devices', ?, ?)",
              (pdb.now(), json.dumps(lnms_devices)))
    c.commit()
    c.close()
    clean_env.setenv("LIBRENMS_URL", "http://librenms.example.test")
    clean_env.setenv("LIBRENMS_TOKEN", "t0ken")
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, content=b"<svg></svg>", request=request,
                              headers={"Content-Type": "image/svg+xml"})

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: real(
        *a, **{**k, "transport": httpx.MockTransport(handler)}))
    r = client.get("/graph", params={"device": device, "iface": "1/0/1"})
    return r.status_code, seen


@pytest.mark.parametrize("devices,device,expect", [
    # hostname match (case-insensitive, with or without the DNS domain)
    ([{"device_id": 1, "hostname": "SW1.Example.Net", "sysName": "other"}],
     "sw1", "/SW1.Example.Net/"),
    ([{"device_id": 1, "hostname": "sw1", "sysName": "other"}], "SW1", "/sw1/"),
    # sysName match, with a different hostname
    ([{"device_id": 2, "hostname": "192.0.2.9", "sysName": "SW1.example.net"}],
     "sw1", "/192.0.2.9/"),
    # exact hostname beats a sysName match on another device
    ([{"device_id": 1, "hostname": "sw1", "sysName": "x"},
      {"device_id": 2, "hostname": "192.0.2.9", "sysName": "sw1"}],
     "sw1", "/sw1/"),
    # a domain-dropped hostname beats an exact sysName on another device
    ([{"device_id": 1, "hostname": "sw1.example.net", "sysName": "x"},
      {"device_id": 2, "hostname": "192.0.2.9", "sysName": "sw1"}],
     "sw1", "/sw1.example.net/"),
    # sysName only counts when no hostname matches
    ([{"device_id": 2, "hostname": "192.0.2.9", "sysName": "SW1"}],
     "sw1", "/192.0.2.9/"),
    # a disabled or ignored duplicate doesn't make the real one ambiguous
    ([{"device_id": 1, "hostname": "192.0.2.1", "sysName": "sw1", "disabled": 1},
      {"device_id": 3, "hostname": "192.0.2.3", "sysName": "sw1", "ignore": 1},
      {"device_id": 2, "hostname": "192.0.2.9", "sysName": "sw1", "disabled": 0}],
     "sw1", "/192.0.2.9/"),
])
def test_graph_proxy_librenms_match_tiers(clean_env, monkeypatch, tmp_path, client,
                                          devices, device, expect):
    status, seen = _graph_proxy_probe(clean_env, monkeypatch, tmp_path, client,
                                      devices, device)
    assert status == 200
    assert seen and all(expect in p for p in seen)


@pytest.mark.parametrize("devices", [
    # two hostnames that are the same name without the domain
    [{"device_id": 1, "hostname": "sw1.a.example.net", "sysName": "x"},
     {"device_id": 2, "hostname": "sw1.b.example.net", "sysName": "y"}],
    # two exact sysNames
    [{"device_id": 1, "hostname": "192.0.2.1", "sysName": "sw1"},
     {"device_id": 2, "hostname": "192.0.2.2", "sysName": "SW1"}],
    # two hostnames that are the name once the domain is dropped
    [{"device_id": 1, "hostname": "sw1.example.net", "sysName": "x"},
     {"device_id": 2, "hostname": "sw1.example.org", "sysName": "y"}],
    # exact and domain-dropped sysName clash in the same step
    [{"device_id": 1, "hostname": "192.0.2.1", "sysName": "sw1"},
     {"device_id": 2, "hostname": "192.0.2.2", "sysName": "sw1.example.net"}],
])
def test_graph_proxy_ambiguous_librenms_match_gets_no_graph(
        clean_env, monkeypatch, tmp_path, client, devices):
    status, seen = _graph_proxy_probe(clean_env, monkeypatch, tmp_path, client,
                                      devices, "sw1")
    assert status == 404
    assert seen == []


def test_graph_proxy_unknown_device_is_not_passed_to_librenms(
        clean_env, monkeypatch, tmp_path, client):
    status, seen = _graph_proxy_probe(
        clean_env, monkeypatch, tmp_path, client,
        [{"device_id": 1, "hostname": "sw1.example.net", "sysName": "sw1"}],
        "../admin")
    assert status == 404
    assert seen == []


@pytest.mark.parametrize("name", ["SW1", "sw1.example.net", "old-sw1", "OLD-SW1"])
def test_graph_proxy_known_name_or_alias_works_with_an_empty_librenms_cache(
        clean_env, monkeypatch, tmp_path, client, name):
    db_path = str(tmp_path / "test.db")
    import httpx
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.execute("INSERT OR IGNORE INTO aliases (alias, canonical) VALUES ('old-sw1', 'sw1')")
    c.execute("DELETE FROM raw_payloads WHERE source = 'librenms' AND endpoint = 'devices'")
    c.commit()
    c.close()
    clean_env.setenv("LIBRENMS_URL", "http://librenms.example.test")
    clean_env.setenv("LIBRENMS_TOKEN", "t0ken")
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, content=b"<svg></svg>", request=request,
                              headers={"Content-Type": "image/svg+xml"})

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: real(
        *a, **{**k, "transport": httpx.MockTransport(handler)}))
    r = client.get("/graph", params={"device": name, "iface": "1/0/1"})
    assert r.status_code == 200
    assert seen and "/devices/sw1/ports/1/0/1/" in seen[0]


def test_graph_proxy_answers_502_when_librenms_is_down(clean_env, monkeypatch, tmp_path, client):
    import httpx
    seed(str(tmp_path / "test.db"))
    clean_env.setenv("LIBRENMS_URL", "http://librenms.example.test")
    clean_env.setenv("LIBRENMS_TOKEN", "t0ken")

    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    # `client` already exists, so only the proxy's own client is rewired
    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: real(
        *a, **{**k, "transport": httpx.MockTransport(handler)}))
    r = client.get("/graph", params={"device": "sw1", "iface": "1/0/1"})
    assert r.status_code == 502


import re as _re

GATEWAY_STATES = [
    # (stored status, source, expected state) — OPNsense's collector
    # writes the words an English firewall shows, pfSense's writes lowercase
    ("Online", "opnsense", "up"), ("Offline", "opnsense", "down"),
    ("up", "pfsense", "up"), ("down", "pfsense", "down"),
    ("unknown", "pfsense", "unknown"), ("Pending", "opnsense", "unknown"),
    (None, "pfsense", "unknown"),
    ("not monitored", "opnsense", "unmonitored"),
    ("forced down", "opnsense", "down"),
]


@pytest.mark.parametrize("status,source,state", GATEWAY_STATES)
def test_gateway_status_reads_the_same_on_cloud_and_overview(
        clean_env, tmp_path, client, status, source, state):
    """The topology cloud and the Overview card classify gateway status
    through one helper, for both firewalls' vocabularies."""
    seed(str(tmp_path / "test.db"))
    c = sqlite3.connect(str(tmp_path / "test.db"))
    c.execute("INSERT INTO interfaces (device_id, name, oper_status) "
              "SELECT id, '1/0/16', 'up' FROM devices WHERE name='sw1'")
    c.execute("INSERT INTO gateways (name, address, status, source, last_seen) "
              "VALUES ('WAN_GW', '192.0.2.254', ?, ?, ?)", (status, source, pdb.now()))
    c.commit(); c.close()
    clean_env.setenv("PATCHBAY_WAN_NAME", "Fiber")
    clean_env.setenv("PATCHBAY_WAN_PORT", "sw1:1/0/16")
    g = _graph(client, tmp_path)
    cloud = next(n for n in g["nodes"] if n["name"] == "Fiber")
    assert cloud["status"] == state
    html = client.get("/").text
    card = _re.search(r'<span class="dot (\w+)" title="[^"]*"></span>WAN_GW</span>', html)
    assert card and card.group(1) == state


def test_overview_says_a_gateway_isnt_monitored(clean_env, tmp_path, client):
    """#243: no reading and no address are left out, not shown as None."""
    seed(str(tmp_path / "test.db"))
    c = sqlite3.connect(str(tmp_path / "test.db"))
    c.executemany("INSERT INTO gateways (name, address, status, source, last_seen) "
                  "VALUES (?, ?, ?, 'opnsense', ?)",
                  [("WAN_GW", "192.0.2.254", "not monitored", pdb.now()),
                   ("WAN2_GW", None, "Offline", pdb.now())])
    c.commit(); c.close()
    cards = _cards(client.get("/").text)
    assert cards == {
        "WAN_GW": ("unmonitored", "192.0.2.254 · not monitored", None),
        "WAN2_GW": ("down", "offline", None)}


def _cards(html):
    """The Gateways section: {name: (dot, the second line, the device)}."""
    out = {}
    for card in html.split('<div class="card gateway">')[1:]:
        card = card.split('<div class="card ')[0].split("<h2")[0]
        dot, name = _re.search(r'<span class="dot (\w+)" title="[^"]*"></span>([^<]+)</span>',
                               card).groups()
        on = _re.search(r'<span class="on">on <a href="/device/[^"]+">([^<]+)</a>', card)
        line = _re.search(r'<div class="sub"[^>]*>(.*?)</div>', card, _re.S).group(1)
        line = _re.sub(r'<span class="sr">.*?</span>', "", line)
        out[name] = (dot, " ".join(_re.sub(r"<[^>]+>", "", line).split()), on and on.group(1))
    return out


def _gateways(path, *rows, source="opnsense", device="fw1"):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    pdb.save_gateways(conn, source=source, device=device, rows=[
        dict(zip(("name", "address", "status", "loss", "delay"), r)) for r in rows])
    conn.commit()
    return conn


THREE = (("WAN_GW", "192.0.2.254", "Online", "0.0 %", "8.1 ms"),
         ("WAN2_GW", "198.51.100.254", "Offline"),
         ("VPN_GW", "203.0.113.254", "not monitored"))


def test_the_gateways_section_and_the_rail_count_the_same(clean_env, tmp_path, client):
    """#767: the section is above the fabric, each card names its firewall, and
    the rail has the same count with the worst state."""
    seed(str(tmp_path / "test.db"))
    _gateways(str(tmp_path / "test.db"), *THREE).close()
    html = client.get("/").text
    assert html.index('<h2 id="gateways">Gateways <span class="muted">(3)</span></h2>') < html.index('<h2 id="devices">')
    assert 'class="stat" title="WAN' not in html
    cards = _cards(html)
    assert cards["WAN_GW"] == ("up", "192.0.2.254 · 8.1 ms · 0.0 % loss", "fw1")
    assert cards["WAN2_GW"] == ("down", "198.51.100.254 · offline", "fw1")
    assert list(cards) == ["WAN2_GW", "VPN_GW", "WAN_GW"]
    assert cards["VPN_GW"] == ("unmonitored", "203.0.113.254 · not monitored", "fw1")
    assert '<span class="sr"> delay</span>' in html
    nav = html[html.index('<nav class="rail"'):]
    at = [nav.index(x) for x in ('href="/#gateways"', 'class="rail-totals" href="/#devices"',
                                 'class="rail-totals vm"')]
    assert at == sorted(at)                 # the gateways come first
    for page in (html, client.get("/vlans").text):       # the rail is on every page
        text, markup = _rail(page)["/#gateways"]
        assert text == "3 gateways 1 up 1 down 1 not monitored"
        assert 'aria-label="3 gateways · 1 up · 1 down · 1 not monitored"' in markup
        assert _worst(page)["/#gateways"] == ("down", 1)


def test_a_gateway_with_bare_numbers_or_another_status(clean_env, tmp_path, client):
    """pfSense can give numbers without a unit, and OPNsense says when a
    gateway loses packets."""
    seed(str(tmp_path / "test.db"))
    _gateways(str(tmp_path / "test.db"), ("A_GW", None, "up", "0.0", "12.3"),
              ("B_GW", None, "Packetloss", "12.0 %", "9.0 ms"), ("C_GW", None, "up")).close()
    html = client.get("/").text
    cards = _cards(html)
    assert cards["A_GW"][1] == "12.3 ms · 0.0 % loss"
    assert cards["B_GW"] == ("unknown", "packetloss · 9.0 ms · 12.0 % loss", "fw1")
    assert cards["C_GW"][1] == "up"
    assert _rail(html)["/#gateways"][0] == "3 gateways 2 up 0 down 1 other"
    assert _worst(html)["/#gateways"] == ("stale", 1)


def test_no_gateways_and_stale_ones_show_nothing(clean_env, tmp_path, client):
    seed(str(tmp_path / "test.db"))
    for stale in (False, True):
        if stale:
            conn = _gateways(str(tmp_path / "test.db"), *THREE)
            conn.execute("UPDATE gateways SET last_seen = ?", (pdb.now() - 3 * 3600,))
            conn.commit()
            conn.close()
        html = client.get("/").text
        assert 'id="gateways"' not in html and "/#gateways" not in html


def test_a_missing_gateways_table_fails_no_page(clean_env, tmp_path, client):
    seed(str(tmp_path / "test.db"))
    conn = sqlite3.connect(str(tmp_path / "test.db"))
    conn.execute("DROP TABLE gateways")
    conn.commit()
    conn.close()
    r = client.get("/vlans")
    assert r.status_code == 200 and "/#gateways" not in r.text
    assert 'class="rail-totals"' in r.text


def test_a_gateway_is_on_the_firewall_that_its_source_names(conn):
    """#767: through a merge, which leaves the record with another source, and
    never a guess."""
    from patchbay.attention import current_gateways, gateway_devices
    from patchbay.normalize import normalize

    def on():
        return gateway_devices(conn, current_gateways(conn))

    pdb.upsert_device(conn, name="fw1.example.net", source="librenms", role="firewall")
    pdb.upsert_device(conn, name="192.0.2.1", source="opnsense", role="firewall")
    pdb.save_gateways(conn, source="opnsense", device="192.0.2.1", rows=[{"name": "WAN_GW"}])
    normalize(conn, seed_aliases={"192.0.2.1": "fw1"})
    assert on() == {"WAN_GW": "fw1"}
    assert conn.execute("SELECT source FROM devices WHERE name = 'fw1'").fetchone()[0] == "librenms"
    # an answer that keeps the rows keeps what was said of them
    pdb.save_gateways(conn, source="opnsense", device="other", rows=None)
    assert on() == {"WAN_GW": "fw1"}

    # another source lists the same name: one row, and either firewall's
    pdb.upsert_device(conn, name="fw2", source="pfsense", role="firewall")
    pdb.save_gateways(conn, source="pfsense", device="fw2",
                      rows=[{"name": "WAN_GW"}, {"name": "B_GW"}])
    assert on() == {"B_GW": "fw2"}
    # each call replaces what the source said
    pdb.save_gateways(conn, source="pfsense", device="fw2", rows=[{"name": "B_GW"}])
    assert on() == {"B_GW": "fw2", "WAN_GW": "fw1"}


@pytest.mark.parametrize("device", [None, "gone"])
def test_a_gateway_names_no_device_that_isnt_given_or_stored(conn, device):
    from patchbay.attention import current_gateways, gateway_devices

    pdb.upsert_device(conn, name="fw1", source="myplugin", role="firewall")
    pdb.save_gateways(conn, source="myplugin", device=device, rows=[{"name": "WAN_GW"}])
    assert gateway_devices(conn, current_gateways(conn)) == {}


def test_a_lossy_gateway_is_amber_everywhere(clean_env, tmp_path, client):
    """#767: over the alert rule's loss threshold, the rail can't be green while
    Attention warns. The worst come first, and the alert links to the section."""
    from patchbay.attention import attention_items
    from patchbay.config import load_settings

    path = str(tmp_path / "test.db")
    seed(path)
    conn = _gateways(path, ("A_GW", None, "Online", "0.0 %", "8 ms"),
                     ("B_GW", None, "Online", "12.0 %", "9 ms"),
                     ("C_GW", None, "not monitored"), ("D_GW", None, "Offline"))
    html = client.get("/").text
    assert list(_cards(html)) == ["D_GW", "B_GW", "C_GW", "A_GW"]
    assert _cards(html)["B_GW"] == ("unknown", "9 ms · 12.0 % loss", "fw1")
    assert ('<span class="reading over" title="loss over the 5 % threshold">12.0 % loss'
            '<span class="sr">, over the 5 % threshold</span>') in html
    assert _rail(html)["/#gateways"][0] == "4 gateways 1 up 1 down 1 not monitored 1 other"
    items = attention_items(conn, load_settings())[0]
    assert {i["href"] for i in items if i["category"] == "gateway"} == {"/#gateways"}

    conn.execute("UPDATE gateways SET status = 'Online', loss = '12.0 %' WHERE name != 'A_GW'")
    conn.commit()
    assert _worst(client.get("/").text)["/#gateways"] == ("stale", 3)
    conn.execute("INSERT INTO alert_rules (name, params) VALUES ('gateway-degraded', "
                 "'{\"loss\": 20}') ON CONFLICT (name) DO UPDATE SET params = excluded.params")
    conn.commit()
    assert _worst(client.get("/").text)["/#gateways"] == ("up", 4)
    conn.close()


def test_a_gateway_without_an_address_keeps_its_place_on_the_map(clean_env, tmp_path, client):
    """#243: "no address" is stored as NULL, which `NOT LIKE` would drop, and
    Fiber would show Cable's gateway."""
    seed(str(tmp_path / "test.db"))
    c = sqlite3.connect(str(tmp_path / "test.db"))
    c.executemany("INSERT INTO gateways (name, address, status, source, last_seen) "
                  "VALUES (?, ?, ?, 'opnsense', ?)",
                  [("WAN1_GW", None, "Offline", pdb.now()),
                   ("WAN2_GW", "192.0.2.254", "Online", pdb.now())])
    c.commit(); c.close()
    clean_env.setenv("PATCHBAY_WAN_NAME", "Fiber,Cable")
    clean_env.setenv("PATCHBAY_WAN_PORT", "sw1:1/0/16,sw1:1/0/17")
    g = _graph(client, tmp_path)
    assert {n["name"]: n["sub"] for n in g["nodes"] if n["role"] == "cloud"} == {
        "Fiber": "WAN1_GW Offline", "Cable": "WAN2_GW Online"}


def test_gateway_state_agrees_with_the_down_alert_rule():
    from patchbay.attention import GATEWAY_DOWN_STATES, gateway_state
    assert all(gateway_state(s) == "down" for s in GATEWAY_DOWN_STATES)
    assert gateway_state("ONLINE") == "up" and gateway_state("Up") == "up"


# --- OXIDIZED_URL userinfo (#93) ---
# a reverse proxy's basic auth rides in OXIDIZED_URL; httpx error messages
# echo the full URL, so both the URL and the error text are masked

_OX_CRED_URL = "http://admin:FAKEoxpw@ox.invalid:8888"


def _ox_401(monkeypatch):
    import httpx
    import patchbay.web as web

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, request=request)

    monkeypatch.setattr(web, "_ox_client", lambda settings: httpx.Client(
        transport=httpx.MockTransport(handler), base_url=_OX_CRED_URL))


def test_pages_mask_oxidized_userinfo(clean_env, client):
    clean_env.setenv("OXIDIZED_URL", _OX_CRED_URL)
    assert "FAKEoxpw" not in client.get("/ops").text
    row = _source_row(client, "oxidized")
    assert ">http://ox.invalid:8888<" in row and "in your env file" in row
    assert "FAKEoxpw" not in row


def test_settings_shows_oxidized_without_userinfo_as_no_credential(clean_env, client):
    clean_env.setenv("OXIDIZED_URL", "http://ox.invalid:8888")
    row = _source_row(client, "oxidized")
    assert ">http://ox.invalid:8888<" in row and ">none<" in row


def _source_row(client, name):
    return client.get("/settings/sources").text.split(f'id="row-{name}"')[1].split("</tr>")[0]


def test_configs_masks_oxidized_userinfo_in_url_and_error(clean_env, monkeypatch, client):
    clean_env.setenv("OXIDIZED_URL", _OX_CRED_URL)
    _ox_401(monkeypatch)
    t = client.get("/configs").text
    assert "401" in t and "unreachable" in t.lower()
    assert "FAKEoxpw" not in t and "***@ox.invalid:8888" in t


def test_confignode_masks_oxidized_userinfo_in_error(clean_env, monkeypatch, client):
    clean_env.setenv("OXIDIZED_URL", _OX_CRED_URL)
    _ox_401(monkeypatch)
    t = client.get("/configs/sw1").text
    assert "401" in t and "FAKEoxpw" not in t


def _failing_source():
    import httpx

    class Failing:
        def collect(self, settings, conn):
            req = httpx.Request("GET", _OX_CRED_URL + "/nodes.json")
            httpx.Response(401, request=req).raise_for_status()

    return {"oxidized": Failing()}


def test_ops_poll_masks_userinfo_in_failure_lines(clean_env, monkeypatch, client):
    import patchbay.collectors as collectors

    monkeypatch.setattr(collectors, "available", lambda s: _failing_source())
    lines = client.post("/ops/poll").json()["lines"]
    fail = [l for l in lines if l.startswith("[fail] oxidized")]
    assert fail and "401" in fail[0] and "***@ox.invalid" in fail[0]
    assert "FAKEoxpw" not in client.get("/ops?tab=collect").text


def test_cli_poll_masks_userinfo_in_failure_lines(clean_env, monkeypatch, capsys):
    import argparse
    from patchbay import cli

    monkeypatch.setattr(cli, "available", lambda s: _failing_source())
    assert cli.cmd_poll(argparse.Namespace(source=None)) == 1
    out = capsys.readouterr()
    assert "[fail] oxidized" in out.err and "FAKEoxpw" not in out.err + out.out


# --- per-source poll time (#83) ------------------------------------------------

def test_record_poll_time_keeps_recent_successes(conn, monkeypatch):
    monkeypatch.setattr(pdb, "now", lambda: 1000.0)
    for i in range(pdb.POLL_TIMES_KEEP + 3):
        pdb.record_poll_time(conn, "librenms", float(i))
    e = pdb.poll_times(conn)["librenms"]
    assert e["recent"] == [float(i) for i in range(3, pdb.POLL_TIMES_KEEP + 3)]
    assert (e["last"], e["ok"], e["ts"]) == (14.0, True, 1000.0)
    # a failure is the last figure, not a cost sample
    pdb.record_poll_time(conn, "librenms", 30.0, ok=False)
    e = pdb.poll_times(conn)["librenms"]
    assert (e["last"], e["ok"]) == (30.0, False) and 30.0 not in e["recent"]
    pdb.set_state(conn, pdb.POLL_TIMES, "not json")
    assert pdb.poll_times(conn) == {}
    pdb.record_poll_time(conn, "unifi", 0.5)
    assert set(pdb.poll_times(conn)) == {"unifi"}


def test_record_poll_time_never_raises_into_the_collection(conn, caplog):
    conn.execute("DROP TABLE app_state")
    pdb.record_poll_time(conn, "librenms", 1.0)      # logged, not raised
    assert "poll time for librenms not recorded" in caplog.text


class _TimedSource:
    def __init__(self, name, fail=False, check=None):
        self.name, self.fail, self.check = name, fail, check

    def configured(self, settings):
        return True

    def collect(self, settings, conn):
        if self.check:
            self.check(conn)
        pdb.save_raw(conn, source=self.name, endpoint="x", payload=[])
        if self.fail:
            raise RuntimeError("source down")
        return "ok"


def _timed_sources(seen: list):
    # sorted order: the failing source runs first, and the next one checks
    # that its record did not leave a write transaction open (#109)
    return {"a-down": _TimedSource("a-down", fail=True),
            "b-up": _TimedSource("b-up", check=lambda c: seen.append(c.in_transaction))}


def test_cli_poll_records_each_sources_time(clean_env, monkeypatch, tmp_path):
    import argparse
    from patchbay import cli

    seen: list = []
    monkeypatch.setattr(cli, "available", lambda s: _timed_sources(seen))
    assert cli.cmd_poll(argparse.Namespace(source=None)) == 1
    assert seen == [False]
    with pdb.connect(str(tmp_path / "test.db")) as c:
        times = pdb.poll_times(c)
    assert times["a-down"]["ok"] is False and times["a-down"]["recent"] == []
    assert times["b-up"]["ok"] is True and len(times["b-up"]["recent"]) == 1


def test_ops_poll_records_times_and_ops_shows_them(clean_env, monkeypatch, client,
                                                   tmp_path):
    import json
    import patchbay.collectors as collectors
    from patchbay.collectors.librenms import STATISTICS_STATE_KEY

    seen: list = []
    monkeypatch.setattr(collectors, "available", lambda s: _timed_sources(seen))
    client.post("/ops/poll")
    assert seen == [False]
    body = client.get("/ops?tab=collect").text
    assert "Poll time per source" in body
    assert "a-down" in body and "· failed</span>" in body and "b-up" in body
    # LibreNMS's row says what its statistics calls cost
    with pdb.connect(str(tmp_path / "test.db")) as c:
        for secs in (2.0, 4.0, 9.0):
            pdb.record_poll_time(c, "librenms", secs)
        pdb.set_state(c, STATISTICS_STATE_KEY, json.dumps(
            {"ts": 1.0, "on": True, "calls": 38, "error": None}))
    monkeypatch.setattr(collectors, "available",
                        lambda s: {"librenms": _TimedSource("librenms")})
    body = client.get("/ops?tab=collect").text
    assert "9.0 s" in body and "4.0 s" in body and "(3 polls)" in body
    assert "discards on · 38 statistics calls" in body
    with pdb.connect(str(tmp_path / "test.db")) as c:
        pdb.set_state(c, STATISTICS_STATE_KEY, json.dumps(
            {"ts": 1.0, "on": False, "calls": 0, "error": None}))
    assert "discards off" in client.get("/ops?tab=collect").text


def test_record_poll_time_keeps_recent_times_per_mode(conn):
    """#83: the cost with and without a setting stays readable after a
    toggle, so #86 can compare the two medians directly."""
    for secs in (3.0, 3.2, 3.4):
        pdb.record_poll_time(conn, "librenms", secs, mode="discards off")
    for secs in (9.0, 9.4):
        pdb.record_poll_time(conn, "librenms", secs, mode="discards on")
    pdb.record_poll_time(conn, "librenms", 30.0, ok=False, mode="discards on")
    e = pdb.poll_times(conn)["librenms"]
    assert e["by_mode"] == {"discards off": [3.0, 3.2, 3.4],
                            "discards on": [9.0, 9.4]}
    assert e["recent"] == [3.0, 3.2, 3.4, 9.0, 9.4] and e["mode"] == "discards on"
    # bounded: per mode, and in the number of modes (oldest unused goes)
    for i in range(pdb.POLL_TIMES_KEEP + 2):
        pdb.record_poll_time(conn, "librenms", 1.0, mode="discards on")
    for m in ("a", "b", "c"):
        pdb.record_poll_time(conn, "librenms", 1.0, mode=m)
    by_mode = pdb.poll_times(conn)["librenms"]["by_mode"]
    assert len(by_mode) == pdb.POLL_MODES_KEEP and "discards off" not in by_mode
    assert len(by_mode["discards on"]) == pdb.POLL_TIMES_KEEP


def test_poll_mode_is_optional_and_never_fails_a_poll(clean_env):
    from patchbay.collectors import poll_mode
    from patchbay.collectors.librenms import LibreNmsCollector
    from patchbay.config import load_settings

    s = load_settings()
    assert poll_mode(LibreNmsCollector(), s) == "discards off"
    clean_env.setenv("PATCHBAY_LIBRENMS_DISCARDS", "on")
    assert poll_mode(LibreNmsCollector(), load_settings()) == "discards on"

    class Broken:
        def poll_mode(self, settings):
            raise RuntimeError("no")
    assert poll_mode(_TimedSource("x"), s) is None
    assert poll_mode(Broken(), s) is None


def test_cli_poll_records_the_collectors_mode(clean_env, monkeypatch, tmp_path):
    import argparse
    from patchbay import cli

    class Moded(_TimedSource):
        def poll_mode(self, settings):
            return "discards on"
    monkeypatch.setattr(cli, "available", lambda s: {"librenms": Moded("librenms")})
    assert cli.cmd_poll(argparse.Namespace(source=None)) == 0
    with pdb.connect(str(tmp_path / "test.db")) as c:
        e = pdb.poll_times(c)["librenms"]
    assert list(e["by_mode"]) == ["discards on"] and len(e["by_mode"]["discards on"]) == 1


def test_ops_shows_the_median_with_and_without_discards(clean_env, monkeypatch,
                                                        client, tmp_path):
    import patchbay.collectors as collectors

    with pdb.connect(str(tmp_path / "test.db")) as c:
        pdb.init(c)
        for secs in (3.0, 3.4, 3.8):
            pdb.record_poll_time(c, "librenms", secs, mode="discards off")
        for secs in (9.0, 9.8):
            pdb.record_poll_time(c, "librenms", secs, mode="discards on")
    monkeypatch.setattr(collectors, "available",
                        lambda s: {"librenms": _TimedSource("librenms")})
    body = client.get("/ops?tab=collect").text
    assert ("median by mode · discards off: 3.4 s (3 polls), "
            "discards on: 9.4 s (2 polls)") in body


def test_ops_hides_poll_time_until_a_source_has_polled(clean_env, client):
    assert "Poll time per source" not in client.get("/ops?tab=collect").text


# --- /healthz (#111) -----------------------------------------------------------

def _set_last_poll(db_path, age_seconds):
    import json
    import time

    c = sqlite3.connect(db_path)
    pdb.init(c)
    pdb.set_state(c, "last_poll", json.dumps(
        {"ts": time.time() - age_seconds, "lines": ["[ok]   librenms: 3 devices"]}))
    c.commit()
    c.close()


def test_healthz_fresh_poll_is_ok(client, tmp_path):
    _set_last_poll(str(tmp_path / "test.db"), 60)
    r = client.get("/healthz")
    assert (r.status_code, r.text) == (200, "ok")
    assert r.headers["cache-control"] == "no-store"
    assert client.head("/healthz").status_code == 200


def test_healthz_stale_after_three_intervals(client, tmp_path, clean_env):
    db_path = str(tmp_path / "test.db")
    _set_last_poll(db_path, 800)               # under 3 x 300 s
    assert client.get("/healthz").status_code == 200
    _set_last_poll(db_path, 910)               # over it
    r = client.get("/healthz")
    assert (r.status_code, r.text) == (503, "stale")
    clean_env.setenv("PATCHBAY_POLL_INTERVAL", "600")   # the limit follows it
    assert client.get("/healthz").status_code == 200


def test_healthz_never_polled_has_a_startup_grace(client, monkeypatch):
    import time

    import patchbay.web as web

    monkeypatch.setattr(web, "_STARTED", time.time() - 60)
    assert client.get("/healthz").status_code == 200   # no database file yet
    monkeypatch.setattr(web, "_STARTED", time.time() - 901)
    assert client.get("/healthz").status_code == 503   # grace is over


def test_healthz_survives_an_unreadable_record(client, tmp_path, monkeypatch):
    import time

    import patchbay.web as web

    c = sqlite3.connect(str(tmp_path / "test.db"))
    pdb.init(c)
    pdb.set_state(c, "last_poll", "not json")
    c.commit()
    c.close()
    monkeypatch.setattr(web, "_STARTED", time.time() - 60)
    assert client.get("/healthz").status_code == 200   # counts as never polled


def test_healthz_answers_a_busy_database_from_its_last_read(client, tmp_path,
                                                           monkeypatch):
    """A poll committing holds the database past /healthz's 1 s read. That
    used to count as never polled: 503 once the app had run three intervals
    (#206). A held write lock means a writer is alive."""
    import time

    import patchbay.web as web

    monkeypatch.setattr(web, "_STARTED", time.time() - 3600)  # up an hour
    monkeypatch.setattr(web, "_HEALTHZ_SEEN", {})
    db_path = str(tmp_path / "test.db")
    _set_last_poll(db_path, 60)
    holder = sqlite3.connect(db_path, isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")         # never read yet: a writer is alive
    try:
        assert client.get("/healthz").status_code == 200
        # ...from now on: a lock that never clears still turns stale
        web._HEALTHZ_SEEN[db_path] -= 1000
        assert client.get("/healthz").status_code == 503
    finally:
        holder.rollback()
    assert client.get("/healthz").status_code == 200         # remembers 60 s ago
    _set_last_poll(db_path, 910)
    assert client.get("/healthz").status_code == 503         # remembers stale
    holder.execute("BEGIN EXCLUSIVE")
    try:
        assert client.get("/healthz").status_code == 503     # and answers it busy
    finally:
        holder.rollback()
        holder.close()


def test_healthz_does_not_create_or_write_the_database(client, tmp_path):
    client.get("/healthz")
    assert not (tmp_path / "test.db").exists()


def test_healthz_reveals_nothing_else(client, tmp_path):
    _set_last_poll(str(tmp_path / "test.db"), 10)
    assert client.get("/healthz").text == "ok"


def test_healthz_is_exempt_from_auth(client, clean_env):
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD", "correct horse")
    assert client.get("/healthz").status_code in (200, 503)
    page = client.get("/", follow_redirects=False)
    assert page.status_code == 303                      # the gate is on


def test_healthz_still_obeys_the_host_allowlist(client, clean_env):
    clean_env.setenv("PATCHBAY_ALLOWED_HOSTS", "patchbay.example.net")
    assert client.get("/healthz", headers={"host": "attacker.example"}
                      ).status_code == 400
    assert client.get("/healthz", headers={"host": "patchbay.example.net"}
                      ).status_code in (200, 503)
    assert client.get("/healthz", headers={"host": "127.0.0.1:8080"}
                      ).status_code in (200, 503)      # the container's own probe


def test_confignode_links_encode_the_node_name(clean_env, tmp_path, client):
    c = sqlite3.connect(str(tmp_path / "test.db"))
    c.row_factory = sqlite3.Row
    pdb.init(c)
    for i in range(2):
        c.execute("INSERT INTO config_revisions (device, fetched_at, text, sha, message)"
                  " VALUES (?,?,?,?,?)", ("fw #2", 1000 + i, f"cfg {i}", f"h{i}", f"rev-{i}"))
    c.commit(); c.close()
    body = client.get("/configs/fw%20%232").text
    assert 'href="/configs/fw%20%232?v=current#cfg"' in body
    assert "/configs/fw%20%232?v=" in body and "/configs/fw #2" not in body

def test_delete_confirms_keep_a_quoted_name_out_of_javascript(clean_env, tmp_path,
                                                               client):
    # the question rides in data-confirm, read as text by base.html's
    # script: an inline onsubmit="confirm('…')" decodes &#39; back to a
    # quote before the JavaScript runs, so a name could end the string
    c = sqlite3.connect(str(tmp_path / "test.db"))
    c.row_factory = sqlite3.Row
    pdb.init(c)
    name = """fw'); alert(1); ("x"""
    for i in range(2):
        c.execute("INSERT INTO config_revisions (device, fetched_at, text, sha, message)"
                  " VALUES (?,?,?,?,?)", (name, 1000 + i, f"cfg {i}", f"h{i}", f"rev-{i}"))
    c.commit(); c.close()
    from urllib.parse import quote
    body = client.get(f"/configs/{quote(name, safe='')}").text
    assert ('data-confirm="Delete all stored versions for fw&#39;); alert(1); '
            '(&#34;x? The next poll starts history fresh."') in body
    assert 'data-confirm="Delete version ' in body
    _seed_snapshots(clean_env, tmp_path, 1)
    snaps = client.get("/snapshots").text
    assert 'data-confirm="Delete patchbay-' in snaps
    for page in (body, snaps):
        assert "onsubmit" not in page and "confirm('" not in page
        assert "dataset.confirm" in page                 # the script that asks


def test_stale_gateway_rows_stay_off_the_cloud_and_overview(clean_env, tmp_path, client):
    """A gateway nothing has refreshed for DEVICE_STALE_S is gone, not
    'Offline': it drives neither the internet cloud nor an Overview tile."""
    seed(str(tmp_path / "test.db"))
    c = sqlite3.connect(str(tmp_path / "test.db"))
    c.execute("INSERT INTO interfaces (device_id, name, oper_status) "
              "SELECT id, '1/0/16', 'up' FROM devices WHERE name='sw1'")
    c.executemany(
        "INSERT INTO gateways (name, address, status, source, last_seen) "
        "VALUES (?, ?, ?, 'opnsense', ?)",
        [("WAN_AAA_OLD", "192.0.2.253", "Offline", pdb.now() - 30 * 86400),
         ("WAN_GW", "192.0.2.254", "Online", pdb.now())])
    c.commit(); c.close()
    clean_env.setenv("PATCHBAY_WAN_NAME", "Fiber")
    clean_env.setenv("PATCHBAY_WAN_PORT", "sw1:1/0/16")
    cloud = next(n for n in _graph(client, tmp_path)["nodes"] if n["name"] == "Fiber")
    assert cloud["status"] == "up"
    html = client.get("/").text
    assert "WAN_GW" in html and "WAN_AAA_OLD" not in html



def test_patchpanel_caps_gap_fill(clean_env, tmp_path, client):
    # one description with a huge position must not build a huge page; the
    # port itself still shows, unfilled
    import sqlite3

    from patchbay.web import PANEL_FILL_MAX
    dbp = str(tmp_path / "test.db")
    seed(dbp)
    c = sqlite3.connect(dbp)
    c.execute("UPDATE interfaces SET description = 'uplink [100000]' "
              "WHERE description = 'uplink [3]'")
    c.commit()
    c.close()
    body = client.get("/patchpanel").text
    assert 'id="p100000"' in body
    assert body.count("<tr") < PANEL_FILL_MAX + 20


def test_ops_renders_every_source_after_one_with_per_mode_times(
        client, tmp_path, monkeypatch):
    """The per-mode loop once reused the name of the whole record, so the
    source after one with per-mode times crashed /ops with a 500."""
    import patchbay.collectors as collectors

    client.get("/ops")                       # creates the schema
    with pdb.connect(str(tmp_path / "test.db")) as c:
        for secs in (2.0, 4.0):
            pdb.record_poll_time(c, "librenms", secs, mode="discards off")
        pdb.record_poll_time(c, "unifi", 1.5)
    monkeypatch.setattr(collectors, "available", lambda s: {
        "librenms": _TimedSource("librenms"), "unifi": _TimedSource("unifi")})
    r = client.get("/ops?tab=collect")
    assert r.status_code == 200
    assert "discards off: 3.0 s (2 polls)" in r.text
    assert "unifi" in r.text and "1.5 s" in r.text


# --- /ops/rediscover: a LibreNMS failure is a clear 502, not a bare 500 (#207)

def _rediscover(clean_env, monkeypatch, handler):
    import patchbay.web as web
    clean_env.setenv("LIBRENMS_URL", "http://librenms.example.net")
    clean_env.setenv("LIBRENMS_TOKEN", "testtoken")
    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(
        transport=httpx.MockTransport(handler), **kw))
    return TestClient(web.app, raise_server_exceptions=False).post("/ops/rediscover")


@pytest.mark.parametrize("handler, says", [
    (lambda req: (_ for _ in ()).throw(httpx.ConnectError("refused", request=req)),
     "ConnectError"),
    (lambda req: httpx.Response(401, json={"message": "Unauthenticated."}), "401"),
    (lambda req: httpx.Response(200, text="<html>login</html>"), "non-JSON"),
    (lambda req: httpx.Response(200, json=["sw1"]), "devices"),
    (lambda req: httpx.Response(200, json={"status": "ok", "devices": "none"}),
     "devices"),
], ids=["down", "token", "html", "list", "shape"])
def test_ops_rediscover_reports_a_librenms_failure(clean_env, monkeypatch,
                                                   handler, says):
    r = _rediscover(clean_env, monkeypatch, handler)
    assert r.status_code == 502
    assert says in r.json()["detail"]
    assert "testtoken" not in r.text


def test_ops_rediscover_queues_every_device(clean_env, monkeypatch):
    def handler(req):
        if req.url.path.endswith("/devices"):
            return httpx.Response(200, json={"status": "ok", "devices": [
                {"hostname": "sw1.example.net"}, {"hostname": "sw2.example.net"},
                "junk", {"hostname": None}]})
        if "sw2" in req.url.path:
            raise httpx.ReadTimeout("timed out", request=req)
        return httpx.Response(200, json={"status": "ok"})
    r = _rediscover(clean_env, monkeypatch, handler)
    assert r.status_code == 200
    assert r.json()["lines"][0] == "[ok] sw1.example.net: rediscovery queued"
    assert r.json()["lines"][1] == "[fail] sw2.example.net: ReadTimeout"


def test_patchpanel_marks_a_port_no_source_reports(clean_env, tmp_path, client):
    """A port nobody has reported for 2 hours keeps its last status (#491),
    which the panel doesn't present as current."""
    seed(str(tmp_path / "test.db"))
    assert 'class="dot stale"' not in client.get("/patchpanel").text
    c = sqlite3.connect(str(tmp_path / "test.db"))
    c.execute("UPDATE interfaces SET last_seen = 0 WHERE description LIKE '%[3]%'")
    c.commit(); c.close()
    body = client.get("/patchpanel").text
    row = body.split('id="p3"')[1].split("</tr>")[0]
    assert "not seen" in row and "dot stale" in row


def test_pfsense_vpn_and_unmonitored_gateways_show_and_count(clean_env, tmp_path, client,
                                                             monkeypatch):
    """#767, #768: pfSense saves every gateway, a tunnel's too. One that it
    doesn't monitor and has no address for reads "not monitored" alone."""
    from patchbay.collectors.pfsense import PfsenseCollector
    from tests.test_collectors import PfClient, PfResponse, _pf_settings

    def gw(name, status, reading, monitorip):
        return {"name": name, "srcip": "203.0.113.9", "monitorip": monitorip, "status": status,
                "loss": reading, "delay": reading, "stddev": reading, "substatus": "none"}

    class Gateways(PfClient):
        def get(self, url, **kw):
            if url.endswith("status/gateways"):
                return PfResponse([gw("WAN_DHCP", "online", 0.0, "203.0.113.1"),
                                   gw("WG_HOME_VPNV4", "down", 100.0, "192.0.2.77"),
                                   gw("OVPN_SITE_VPNV4", "online", None, "none")])
            return super().get(url, **kw)

    path = str(tmp_path / "test.db")
    seed(path)
    monkeypatch.setattr(httpx, "Client", Gateways)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    PfsenseCollector().collect(_pf_settings(clean_env), conn)
    conn.commit()
    device, = conn.execute("SELECT name FROM devices WHERE source = 'pfsense'").fetchone()
    conn.close()

    html = client.get("/").text
    cards = _cards(html)
    assert list(cards) == ["WG_HOME_VPNV4", "OVPN_SITE_VPNV4", "WAN_DHCP"]
    assert cards["WG_HOME_VPNV4"][:2] == ("down", "192.0.2.77 · down")
    assert cards["OVPN_SITE_VPNV4"] == ("unmonitored", "not monitored", device)
    assert _rail(html)["/#gateways"][0] == "3 gateways 1 up 1 down 1 not monitored"


def test_overview_breakdown_tooltips_end_without_a_stray_dash():
    """#819: with nothing to list, the Ports and Endpoints tooltips stop."""
    from patchbay.web import _with_breakdown
    assert _with_breakdown("physical ports", {}) == "physical ports"
    assert _with_breakdown("physical ports", {"sw2": 4, "sw1": 24}) == "physical ports — sw1 24, sw2 4"


def test_topology_editing_keys_are_a_disclosure_on_the_live_page_only(clean_env, tmp_path, client):
    """#819: the keys that edit the free layout are under the tips line, hidden
    in tier lanes. A snapshot, which saves no positions, has none."""
    from patchbay.config import load_settings
    from patchbay.snapshot import write_snapshot
    seed(str(tmp_path / "test.db"))
    live = client.get("/topology").text
    assert '<details class="maphint mapkeys" id="hintkeys">' in live
    assert "if (keysHint) keysHint.hidden = TIERS;" in live
    snap = write_snapshot(load_settings(), str(tmp_path / "s.html")).read_text()
    assert 'id="hintkeys"' not in snap and 'id="hintmove"' in snap
