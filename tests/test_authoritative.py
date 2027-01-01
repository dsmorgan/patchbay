"""Authoritative declarations (#760): an operator's cable beats a conflicting
live report, and an authoritative alias merges the aliased device row."""

from __future__ import annotations

import json
import time

import pytest

from patchbay import device_view, settings_store as store
from patchbay import db as pdb
from patchbay.normalize import normalize

NOW = time.time()


def dev(conn, name, source, **fields):
    rid = pdb.upsert_device(conn, name=name, source=source, **fields)
    conn.execute("UPDATE devices SET last_seen=? WHERE id=?", (NOW, rid))
    return rid


def links(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT a_device, a_interface, b_device, b_interface, source FROM links "
        "ORDER BY a_device, a_interface, source")]


def test_authoritative_field_is_an_optional_boolean():
    cable = store.check_entry("cables", {
        "from": "sw1:p1", "to": "host1:eth0", "authoritative": True})
    assert cable["authoritative"] is True
    plain = store.check_entry("cables", {"from": "sw1:p1", "to": "host1:eth0"})
    assert "authoritative" not in plain
    alias = store.check_entry("aliases", {
        "name": "old", "device": "sw1", "authoritative": False})
    assert "authoritative" not in alias
    with pytest.raises(ValueError):
        store.check_entry("aliases", {
            "name": "old", "device": "sw1", "authoritative": "yes"})
    doc = store.from_toml(
        '[[aliases]]\nname = "old"\ndevice = "sw1"\nauthoritative = true\n\n'
        '[[cables]]\nfrom = "sw1:p1"\nto = "host1:eth0"\nauthoritative = true\n')
    assert doc["aliases"][0]["authoritative"] is True
    assert doc["cables"][0]["authoritative"] is True
    text = store.to_toml(doc)
    assert text.count("authoritative = true") == 2
    assert store.from_toml(text) == doc


def test_authoritative_alias_merges_the_aliased_device(conn):
    hid = dev(conn, "host1", "librenms", role="switch", mgmt_ip="192.0.2.1")
    aid = dev(conn, "stp-bridge", "unifi", role="unmanaged-switch")
    pdb.upsert_interface(conn, device_id=aid, name="Port1", mac="02:00:00:00:01:01")
    pdb.upsert_link(conn, a_device="stp-bridge", a_interface="?",
                    b_device="host1", b_interface="1/0/1", source="lldp")
    pdb.upsert_endpoint(conn, mac="02:00:00:00:01:02", source="test",
                        device="stp-bridge", interface="Port1")
    normalize(conn, seed_aliases={"stp-bridge": "host1"},
              authoritative_aliases={"stp-bridge"})
    assert {r[0] for r in conn.execute("SELECT name FROM devices")} == {"host1"}
    row = conn.execute("SELECT device_id FROM interfaces WHERE name='Port1'").fetchone()
    assert row and row[0] == hid
    assert conn.execute("SELECT device FROM endpoints WHERE mac='02:00:00:00:01:02'"
                        ).fetchone()[0] == "host1"
    alias = conn.execute("SELECT canonical, kind FROM aliases WHERE alias='stp-bridge'"
                         ).fetchone()
    assert (alias["canonical"], alias["kind"]) == ("host1", pdb.ALIAS_SEED)

    # a collector that reports the aliased row again is merged on the next poll
    dev(conn, "stp-bridge", "unifi", role="unmanaged-switch")
    normalize(conn, seed_aliases={"stp-bridge": "host1"},
              authoritative_aliases={"stp-bridge"})
    assert {r[0] for r in conn.execute("SELECT name FROM devices")} == {"host1"}

    # without the flag, the source's row stays once it is reported again
    dev(conn, "stp-bridge", "unifi", role="unmanaged-switch")
    normalize(conn, seed_aliases={"stp-bridge": "host1"})
    assert conn.execute("SELECT 1 FROM devices WHERE name='stp-bridge'").fetchone()


def test_authoritative_cable_hides_conflicting_live_link_and_warns(conn):
    for name, source, role in (("sw1", "librenms", "switch"),
                               ("host1", "vsphere", "hypervisor"),
                               ("host2", "vsphere", "hypervisor")):
        dev(conn, name, source, role=role)
    pdb.upsert_link(conn, a_device="sw1", a_interface="p1",
                    b_device="host2", b_interface="eth0", source="lldp")
    decl = [("sw1", "p1", "host1", "eth0")]
    normalize(conn, declared_links=decl, authoritative_links=set(decl))
    assert links(conn) == [("host1", "eth0", "sw1", "p1", "declared")]
    notes = json.loads(pdb.get_state(conn, "declaration_conflicts"))
    assert any("authoritatively" in n and "host2" in n for n in notes), notes
    structured = json.loads(pdb.get_state(conn, "authoritative_conflicts"))
    assert structured and structured[0]["near"] == ["sw1", "p1"]
    assert structured[0]["far"] == ["host1", "eth0"]
    assert structured[0]["seen"] == ["host2", "eth0"]
    known = [tuple(r) for r in conn.execute(
        "SELECT a_device, a_interface, b_device, b_interface FROM known_cables")]
    assert known == [("host1", "eth0", "sw1", "p1")]
    page = device_view.device_page(conn, "sw1", {})
    assert page is not None and any("host2" in w for w in page["cable_warnings"])

    # removing the flag lets the live report win again on the next poll
    pdb.upsert_link(conn, a_device="sw1", a_interface="p1",
                    b_device="host2", b_interface="eth0", source="lldp")
    normalize(conn, declared_links=decl)
    assert ("host2", "eth0", "sw1", "p1", "lldp") in links(conn)
    assert not any(source == "declared" for *_, source in links(conn))


def _iface(conn, device_id, name, oper="up", mac=None):
    pdb.upsert_interface(conn, device_id=device_id, name=name, oper_status=oper, mac=mac)


def _endpoint(conn, mac, device=None, interface=None, hostname=None, source="opnsense"):
    pdb.upsert_endpoint(conn, mac=mac, source=source,
                        **{"device": device, "interface": interface, "hostname": hostname})


def _endpoint_places(conn):
    return {r["mac"]: (r["device"], r["interface"])
            for r in conn.execute("SELECT mac, device, interface FROM endpoints")}


def test_authoritative_link_moves_host_endpoints_through_busy_chain(conn):
    ap = dev(conn, "ap1", "unifi", role="ap")
    a = dev(conn, "plc_a", "powerline", role="switch")
    b = dev(conn, "plc_b", "powerline", role="switch")
    _iface(conn, ap, "eth0.2")
    _iface(conn, a, "eth")
    _iface(conn, a, "plc", mac="bc:f2:af:dd:62:43")
    _iface(conn, b, "plc", mac="bc:f2:af:d3:78:0f")
    _iface(conn, b, "eth0")
    _iface(conn, b, "eth1", oper="up")
    _iface(conn, b, "eth2", oper="down")
    pdb.upsert_link(conn, a_device="plc_a", a_interface="plc",
                    b_device="plc_b", b_interface="plc", source="powerline")
    for mac, host in (("02:00:00:00:00:01", "host1"), ("02:00:00:00:00:02", "host2"),
                      ("bc:f2:af:dd:62:43", "plc-wozi"),
                      ("bc:f2:af:d3:78:0f", "plc-eingang")):
        _endpoint(conn, mac, "ap1", "eth0.2", host)
    decl = [("ap1", "eth0.2", "plc_a", "eth")]
    declared = [*decl, ("plc_b", "eth0", "olworkstation", "enp6s0")]
    normalize(conn, declared_links=declared, authoritative_links=set(decl))
    places = _endpoint_places(conn)
    assert places["02:00:00:00:00:01"] == ("plc_b", "eth1")
    assert places["02:00:00:00:00:02"] == ("plc_b", "eth1")
    # known PLC device MACs are retracted rather than placed downstream
    assert places["bc:f2:af:dd:62:43"] == (None, None)
    assert places["bc:f2:af:d3:78:0f"] == (None, None)
    tracked = [tuple(r) for r in conn.execute(
        "SELECT mac, device, interface FROM authoritative_hosts ORDER BY mac")]
    assert ("02:00:00:00:00:01", "plc_b", "eth1") in tracked
    assert ("02:00:00:00:00:02", "plc_b", "eth1") in tracked
    page = device_view.device_page(conn, "plc_b", {})
    assert page is not None and any("2 endpoints placed here" in w for w in page["cable_warnings"])

    # a collector reporting the original port again is re-homed each poll
    _endpoint(conn, "02:00:00:00:00:01", "ap1", "eth0.2", "host1", source="omada")
    normalize(conn, declared_links=declared, authoritative_links=set(decl))
    assert _endpoint_places(conn)["02:00:00:00:00:01"] == ("plc_b", "eth1")

    # removing the authoritative flag restores the original placement
    normalize(conn)
    places = _endpoint_places(conn)
    assert places["02:00:00:00:00:01"] == ("ap1", "eth0.2")
    assert places["02:00:00:00:00:02"] == ("ap1", "eth0.2")
    assert conn.execute("SELECT COUNT(*) FROM authoritative_hosts").fetchone()[0] == 0


def test_device_pass_through_flag_continues_past_free_ports(conn):
    ap = dev(conn, "ap1", "unifi", role="ap")
    d1 = dev(conn, "dev1", "librenms", role="switch")
    d2 = dev(conn, "dev2", "librenms", role="switch")
    _iface(conn, ap, "eth0")
    _iface(conn, d1, "eth0")
    _iface(conn, d1, "eth1")
    _iface(conn, d1, "eth2")
    _iface(conn, d2, "eth0")
    _iface(conn, d2, "eth1")
    pdb.upsert_link(conn, a_device="dev1", a_interface="eth1",
                    b_device="dev2", b_interface="eth0", source="lldp")
    _endpoint(conn, "02:00:00:00:00:11", "ap1", "eth0", "host1")
    decl = [("ap1", "eth0", "dev1", "eth0")]
    normalize(conn, declared_links=decl, authoritative_links=set(decl))
    # dev1 has free eth2, so with the flag off endpoints stop there
    assert _endpoint_places(conn)["02:00:00:00:00:11"] == ("dev1", "eth2")
    # enabling pass-through on dev1 sends them on to dev2
    normalize(conn, declared_links=decl, authoritative_links=set(decl),
              pass_through={"dev1"})
    assert _endpoint_places(conn)["02:00:00:00:00:11"] == ("dev2", "eth1")


def test_authoritative_chain_ignores_inferred_links(conn):
    ap = dev(conn, "ap1", "unifi", role="ap")
    d1 = dev(conn, "dev1", "librenms", role="switch")
    ghost = dev(conn, "ghost", "inference", role="switch")
    _iface(conn, ap, "eth0")
    _iface(conn, d1, "eth0")
    _iface(conn, d1, "eth1")
    _iface(conn, ghost, "eth0")
    pdb.upsert_link(conn, a_device="dev1", a_interface="eth1",
                    b_device="ghost", b_interface="eth0", source="fdb-uplink")
    _endpoint(conn, "02:00:00:00:00:21", "ap1", "eth0", "host1")
    decl = [("ap1", "eth0", "dev1", "eth0")]
    normalize(conn, declared_links=decl, authoritative_links=set(decl))
    # no explicit continuation and no free port on dev1: the endpoint stays put
    assert _endpoint_places(conn)["02:00:00:00:00:21"] == ("ap1", "eth0")
    assert conn.execute("SELECT COUNT(*) FROM authoritative_hosts").fetchone()[0] == 0
