"""Neighbors that nothing monitors yet (#355): the matcher, the list, the
dismissals, and the Settings section. Every name, address, and MAC is
invented (RFC 5737 addresses, locally administered MACs)."""

import json
import sqlite3

import pytest

from patchbay import db, neighbors
from patchbay.neighbors import Known, identity
from tests.test_devices import (  # noqa: F401
    DEVICE, SAME, V2C, engine, form_credential, signed_in, stored)


def device(conn, name, ip=None, source="librenms", **iface):
    cur = conn.execute("INSERT INTO devices (name, mgmt_ip, source) VALUES (?, ?, ?)",
                       (name, ip, source))
    for i, (port, fields) in enumerate(iface.items()):
        conn.execute("INSERT INTO interfaces (device_id, name, mac, ip) VALUES (?, ?, ?, ?)",
                     (cur.lastrowid, port.replace("_", "/"), fields.get("mac"), fields.get("ip")))


def heard(conn, local, port, remote, remote_port="Gi0/1", source="lldp", age=0):
    db.upsert_link(conn, a_device=local, a_interface=port, b_device=remote,
                   b_interface=remote_port, source=source)
    if age:
        conn.execute("UPDATE links SET last_seen = ?", (db.now() - age,))


def names(conn, devices=()):
    return [i["name"] for i in neighbors.suggestions(conn, devices)["shown"]]


# --- identity ------------------------------------------------------------------------

@pytest.mark.parametrize("text,want", [
    ("SW2.Example.NET", ("name", "sw2")), ("sw2.", ("name", "sw2")),
    ("ubuntu-22.04", ("name", "ubuntu-22.04")),
    ("192.0.2.7", ("ip", "192.0.2.7")), ("2001:DB8:0:0::1", ("ip", "2001:db8::1")),
    ("02:00:5E:10:00:01", ("mac", "02:00:5e:10:00:01")),
    ("0200.5e10.0001", ("mac", "02:00:5e:10:00:01")),
    ("00:00:00:00:00:00", None), ("?", None), ("", None), (None, None)])
def test_a_neighbor_is_named_by_its_name_its_address_or_its_mac(text, want):
    assert identity(text) == want


# --- the matcher ---------------------------------------------------------------------

def known_of(conn):
    return neighbors.known(conn)


def test_a_name_matches_with_and_without_its_domain_in_either_direction(conn):
    device(conn, "sw1")
    device(conn, "sw2.example.net")
    k = known_of(conn)
    assert k.matches("SW1.example.net") and k.matches("sw1") and k.matches("SW1.")
    assert k.matches("sw2") and k.matches("Sw2.Example.Net")
    assert not k.matches("sw3.example.net")


def test_a_version_in_a_name_is_not_a_domain(conn):
    device(conn, "ubuntu-22.04")
    k = known_of(conn)
    assert k.matches("ubuntu-22.04") and not k.matches("ubuntu-22.10")


def test_an_alias_of_a_device_matches(conn):
    device(conn, "sw1")
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES ('core-switch', 'sw1')")
    assert known_of(conn).matches("core-switch")


def test_an_address_of_a_port_or_the_management_address_matches(conn):
    device(conn, "sw1", "192.0.2.1", Gi0_1={"ip": "198.51.100.5/24"})
    k = known_of(conn)
    assert k.matches("192.0.2.1") and k.matches("198.51.100.5") and not k.matches("192.0.2.9")


def test_a_mac_of_a_port_matches_however_it_is_written(conn):
    device(conn, "sw1", Gi0_1={"mac": "02:00:5e:10:00:01"})
    k = known_of(conn)
    assert k.matches("02-00-5E-10-00-01") and k.matches("0200.5e10.0001")
    assert not k.matches("02:00:5e:10:00:02")


def test_an_address_that_arp_ties_to_a_devices_mac_is_the_devices(conn):
    device(conn, "sw1", Gi0_1={"mac": "02:00:5e:10:00:01"})
    conn.execute("INSERT INTO address_sightings (mac, ip, kind, source, last_seen) "
                 "VALUES ('02:00:5e:10:00:01', '192.0.2.50', 'arp', 'opnsense', ?)", (db.now(),))
    assert known_of(conn).matches("192.0.2.50")


def test_an_address_that_ipam_names_for_a_device_is_the_devices(conn):
    device(conn, "sw1")
    conn.execute("INSERT INTO ipam_addresses (ip, hostname) VALUES ('192.0.2.51', 'SW1.example.net')")
    assert known_of(conn).matches("192.0.2.51")


def test_a_name_that_resolves_to_a_known_address_or_mac_is_known(conn):
    device(conn, "sw1", "192.0.2.1", Gi0_1={"mac": "02:00:5e:10:00:01"})
    conn.execute("INSERT INTO ipam_addresses (ip, hostname) VALUES ('192.0.2.1', 'mgmt-sw1')")
    conn.execute("INSERT INTO endpoints (mac, hostname, source) "
                 "VALUES ('02:00:5e:10:00:01', 'sw1-chassis', 'unifi')")
    k = known_of(conn)
    assert k.matches("mgmt-sw1.example.net") and k.matches("sw1-chassis")
    assert not k.matches("other")


def test_a_name_that_resolves_to_an_unknown_address_is_not_known(conn):
    device(conn, "sw1", "192.0.2.1")
    conn.execute("INSERT INTO ipam_addresses (ip, hostname) VALUES ('192.0.2.77', 'newbox')")
    assert not known_of(conn).matches("newbox")


def test_the_engines_list_and_the_settings_list_count(conn):
    db.save_raw(conn, source="librenms", endpoint="devices", payload=[
        {"hostname": "192.0.2.20", "sysName": "Edge1", "ip": "192.0.2.20"},
        {"hostname": "x.example.net", "overwrite_ip": "192.0.2.21"}])
    k = neighbors.known(conn, [{"name": "sw9.example.net", "address": "192.0.2.30"}])
    assert k.matches("edge1.example.net") and k.matches("192.0.2.21") and k.matches("sw9")
    assert k.matches("192.0.2.30") and not k.matches("edge2")


def test_a_placeholder_device_for_an_unmanaged_switch_is_not_a_match(conn):
    device(conn, "unmanaged-1", "192.0.2.2", source="inference")
    assert not known_of(conn).matches("unmanaged-1")


def test_a_neighbor_that_names_no_one_is_never_suggested(conn):
    assert Known().matches("00:00:00:00:00:00") and Known().matches("?")


# --- the list ------------------------------------------------------------------------

def test_a_neighbor_nothing_knows_is_suggested_with_where_it_was_heard(conn):
    device(conn, "sw1", "192.0.2.1")
    device(conn, "sw2", "192.0.2.2")
    heard(conn, "sw1", "Gi1/0/1", "ap-lobby.example.net", "eth0")
    heard(conn, "sw2", "Gi1/0/9", "AP-Lobby", "eth1")
    heard(conn, "sw1", "Gi1/0/2", "sw2.example.net")           # a device, under its FQDN
    got = neighbors.suggestions(conn)["shown"]
    assert len(got) == 1 and got[0]["key"] == "ap-lobby"
    assert {(s["device"], s["port"]) for s in got[0]["seen"]} == {
        ("sw1", "Gi1/0/1"), ("sw2", "Gi1/0/9")}


def test_a_neighbor_known_under_another_name_is_not_suggested(conn):
    device(conn, "sw1", "192.0.2.1")
    device(conn, "sw2", "192.0.2.2", Gi0_1={"mac": "02:00:5e:10:00:02"})
    heard(conn, "sw1", "Gi1", "02:00:5e:10:00:02")      # by chassis MAC
    heard(conn, "sw1", "Gi2", "192.0.2.2")              # by address
    heard(conn, "sw1", "Gi3", "SW2.EXAMPLE.NET")        # by name
    assert names(conn) == []


def test_a_mac_or_an_address_neighbor_is_suggested_and_fills_the_address(conn):
    device(conn, "sw1")
    heard(conn, "sw1", "Gi1", "02:00:5e:99:00:01")
    heard(conn, "sw1", "Gi2", "192.0.2.99")
    items = neighbors.suggestions(conn)["shown"]
    assert [(i["kind"], i["address"]) for i in items] == [("mac", ""), ("ip", "192.0.2.99")]


def test_a_name_with_one_address_in_ipam_fills_the_address(conn):
    device(conn, "sw1")
    conn.execute("INSERT INTO ipam_addresses (ip, hostname) VALUES ('192.0.2.88', 'nas1')")
    heard(conn, "sw1", "Gi1", "NAS1.example.net")
    assert neighbors.suggestions(conn)["shown"][0]["address"] == "192.0.2.88"


def test_old_reports_a_cable_between_devices_and_other_sources_are_left_out(conn):
    device(conn, "sw1")
    device(conn, "sw2")
    heard(conn, "sw1", "Gi1", "stale", age=neighbors.FRESH_S + 60)
    heard(conn, "sw1", "Gi2", "sw2")
    heard(conn, "sw1", "Gi3", "guess", source="fdb-inference")
    heard(conn, "sw1", "Gi4", "hint", source="vsphere-hint")
    assert names(conn) == []


def test_the_platform_and_protocol_come_from_the_engines_link_list(conn):
    device(conn, "sw1")
    heard(conn, "sw1", "Gi1", "phone-7")
    db.save_raw(conn, source="librenms", endpoint="resources/links", payload=[
        {"remote_hostname": "PHONE-7", "remote_platform": "Example Phone", "protocol": "cdp"}])
    item = neighbors.suggestions(conn)["shown"][0]
    assert (item["platform"], item["protocol"]) == ("Example Phone", "cdp")


# --- dismissals ----------------------------------------------------------------------

def test_a_dismissed_neighbor_is_hidden_and_can_be_shown_again(conn):
    device(conn, "sw1")
    heard(conn, "sw1", "Gi1", "printer.example.net")
    assert neighbors.dismiss(conn, "printer", "printer.example.net", "operator")
    s = neighbors.suggestions(conn)
    assert s["shown"] == [] and [d["key"] for d in s["dismissed"]] == ["printer"]
    neighbors.restore(conn, "printer")
    assert names(conn) == ["printer.example.net"]


def test_a_dismissal_for_a_neighbor_not_heard_now_stays_listed_to_undo(conn):
    assert neighbors.dismiss(conn, "gone", "gone", "operator")
    s = neighbors.suggestions(conn)
    assert s["shown"] == [] and s["dismissed"] == [] and [g["key"] for g in s["forgotten"]] == ["gone"]


@pytest.mark.parametrize("key", ["", "?", "PRINTER", "printer.example.net", "0200.5e10.0001"])
def test_only_an_identity_key_can_be_dismissed(conn, key):
    assert not neighbors.dismiss(conn, key, "x", "operator")
    assert conn.execute("SELECT COUNT(*) FROM neighbor_dismissals").fetchone()[0] == 0


def test_dismissals_survive_a_restart_and_a_backup(tmp_path):
    path = str(tmp_path / "a.db")
    with db.connect(path) as c:
        db.init(c)
        neighbors.dismiss(c, "printer", "printer", "operator")
    with db.connect(path) as c:
        db.init(c)          # a restart: the migrations run again
        db.init(c)
        assert [r[0] for r in c.execute("SELECT key FROM neighbor_dismissals")] == ["printer"]
    copy = str(tmp_path / "b.db")
    db.backup(path, copy)
    with db.connect(copy) as c:
        assert [r[0] for r in c.execute("SELECT key FROM neighbor_dismissals")] == ["printer"]


def test_an_older_database_gets_the_table_without_losing_anything(tmp_path):
    path = tmp_path / "old.db"
    raw = sqlite3.connect(path)
    raw.executescript(db.SCHEMA)
    raw.execute("DROP TABLE neighbor_dismissals")
    raw.commit()
    raw.close()
    with db.connect(str(path)) as c:
        db.init(c)
        c.execute("SELECT * FROM neighbor_dismissals").fetchall()


# --- Settings ------------------------------------------------------------------------

def seed_neighbor():
    from patchbay.config import load_settings
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        device(c, "sw1", "192.0.2.1")
        heard(c, "sw1", "Gi1/0/5", "ap-lobby.example.net")
        c.commit()


def test_settings_lists_a_neighbor_and_the_add_form_posts_to_the_devices_route(engine, signed_in):
    form_credential(signed_in, V2C)
    seed_neighbor()
    page = signed_in.get("/settings/devices").text
    assert 'id="neighbors"' in page and "ap-lobby.example.net" in page
    assert 'action="/settings/devices/add"' in page
    assert "/settings/devices/neighbors/dismiss" in page
    assert engine.seen == []        # looking sends nothing to the engine


def test_a_dismissal_from_settings_hides_the_neighbor_and_sends_nothing(engine, signed_in):
    form_credential(signed_in, V2C)
    seed_neighbor()
    r = signed_in.post("/settings/devices/neighbors/dismiss",
                       data={"key": "ap-lobby", "name": "ap-lobby.example.net"}, headers=SAME)
    assert r.status_code == 303 and r.headers["location"] == "/settings/devices#neighbors"
    page = signed_in.get("/settings/devices").text
    assert "Dismissed (1)" in page and 'aria-label="Dismiss ap-lobby' not in page
    signed_in.post("/settings/devices/neighbors/restore", data={"key": "ap-lobby"}, headers=SAME)
    assert 'aria-label="Dismiss ap-lobby' in signed_in.get("/settings/devices").text
    assert engine.seen == []


def test_a_bad_key_is_refused(engine, signed_in):
    form_credential(signed_in, V2C)
    r = signed_in.post("/settings/devices/neighbors/dismiss", data={"key": "A.B"}, headers=SAME)
    assert r.status_code == 400


def test_an_added_neighbor_leaves_the_list(engine, signed_in):
    form_credential(signed_in, V2C)
    seed_neighbor()
    r = signed_in.post("/settings/devices/add", data={
        "name": "ap-lobby.example.net", "address": "192.0.2.40", "snmp": "switches"}, headers=SAME)
    assert r.status_code == 200
    page = signed_in.get("/settings/devices").text
    assert 'id="neighbor-1"' not in page


def test_without_sign_in_or_a_managed_engine_the_routes_refuse(clean_env):
    from fastapi.testclient import TestClient
    from patchbay import web
    c = TestClient(web.app)
    for path in ("dismiss", "restore"):
        r = c.post(f"/settings/devices/neighbors/{path}", data={"key": "x"}, headers=SAME)
        assert r.status_code == 403


def test_the_list_shows_read_only_without_a_managed_engine(clean_env, tmp_path):
    from fastapi.testclient import TestClient
    from patchbay import web
    seed_neighbor()
    page = TestClient(web.app).get("/settings/devices").text
    assert 'id="neighbors"' in page and "ap-lobby.example.net" in page
    assert "neighborslocked" in page
    assert 'action="/settings/devices/add"' not in page
    assert "/settings/devices/neighbors/dismiss" not in page


def test_a_chassis_mac_that_arp_ties_to_a_devices_address_or_name_is_known(conn):
    device(conn, "sw1", "192.0.2.1")
    conn.execute("INSERT INTO ipam_addresses (ip, hostname, mac) "
                 "VALUES ('192.0.2.1', NULL, '02:00:5e:10:00:09')")
    conn.execute("INSERT INTO ipam_addresses (ip, hostname, mac) "
                 "VALUES ('192.0.2.60', 'sw1.example.net', '02:00:5e:10:00:0a')")
    k = known_of(conn)
    assert k.matches("02:00:5e:10:00:09") and k.matches("02:00:5e:10:00:0a")
    assert not k.matches("02:00:5e:10:00:0b")


def test_a_stale_lease_doesnt_hide_a_new_neighbor(conn):
    device(conn, "sw1", Gi0_1={"mac": "02:00:5e:10:00:01"})
    conn.execute("INSERT INTO address_sightings (mac, ip, kind, source, last_seen) "
                 "VALUES ('02:00:5e:10:00:01', '192.0.2.70', 'lease', 'opnsense', 1)")
    assert not known_of(conn).matches("192.0.2.70")


def test_a_link_end_spelled_by_alias_or_domain_still_counts_as_the_device(conn):
    device(conn, "sw1")
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES ('core-sw', 'sw1')")
    heard(conn, "SW1.example.net", "Gi1", "ap9")
    heard(conn, "core-sw", "Gi2", "ap8")
    assert sorted(names(conn)) == ["ap8", "ap9"]


def test_a_hostname_a_client_chose_never_makes_its_address_or_mac_a_devices(conn):
    device(conn, "sw1", "192.0.2.1")
    now = db.now()
    conn.execute("INSERT INTO address_sightings (mac, ip, kind, source, last_seen, hostname) "
                 "VALUES ('02:00:5e:77:00:01', '192.0.2.77', 'lease', 'opnsense', ?, 'SW1')", (now,))
    conn.execute("INSERT INTO endpoints (mac, ip, hostname, source, last_seen) "
                 "VALUES ('02:00:5e:77:00:02', '192.0.2.78', 'sw1.example.net', 'unifi', ?)", (now,))
    k = known_of(conn)
    for rogue in ("192.0.2.77", "192.0.2.78", "02:00:5e:77:00:01", "02:00:5e:77:00:02"):
        assert not k.matches(rogue)


def test_an_ipam_tie_still_hides_the_neighbor(conn):
    device(conn, "sw1", "192.0.2.1")
    conn.execute("INSERT INTO ipam_addresses (ip, hostname, mac) "
                 "VALUES ('192.0.2.61', 'sw1', '02:00:5e:10:00:0c')")
    k = known_of(conn)
    assert k.matches("192.0.2.61") and k.matches("02:00:5e:10:00:0c")
