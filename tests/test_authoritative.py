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
