"""find(): one lookup for a MAC, an IP, a hostname, or an alias, against
the demo network (fictional names, RFC 5737 addresses, 02: MACs)."""

import sqlite3

import pytest

from patchbay import db, demo, find, routed
from patchbay.config import load_settings


@pytest.fixture()
def model(clean_env, tmp_path):
    path = tmp_path / "test.db"
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    demo.seed(c)
    # an alias the operator declared for the NAS (PATCHBAY_ALIASES)
    c.execute("INSERT INTO aliases (alias, canonical, kind) "
              "VALUES ('storage-old', 'nas1', 'seed')")
    c.commit()
    yield c, load_settings()
    c.close()


NAS_MAC = "02:d3:00:00:02:c7"


@pytest.mark.parametrize("query", [
    NAS_MAC, NAS_MAC.upper(), NAS_MAC.replace(":", "-"),
    "02d3.0000.02c7", "02d300-0002c7", "02d3-0000-02c7", "02D3000002C7",
    "2:d3:0:0:2:c7", "2-D3-0-0-2-C7",
])
def test_every_mac_spelling_finds_the_same_port(model, query):
    conn, settings = model
    assert find.classify(query) == ("mac", NAS_MAC)
    r = find.find(conn, settings, query)
    assert r["kind"] == "mac" and r["found"]
    assert [(f["device"], f["interface"]) for f in r["mac_table"]] == [("edge1", "e1/0/10")]
    # its own declared cable, so the port is the NAS's, not transit
    assert r["mac_table"][0]["toward"] is None
    assert r["endpoints"][0]["hostname"] == "nas1"
    assert r["maps"] == {"topology": ["nas1"], "routed": ["nas1"]}


def test_classify():
    assert find.classify("192.0.2.21") == ("ip", "192.0.2.21")
    assert find.classify("2001:DB8::1") == ("ip", "2001:db8::1")
    assert find.classify("192.0.2.21/24") == ("ip", "192.0.2.21")
    assert find.classify("NAS1.example.net") == ("name", "nas1")
    assert find.classify("02:d3:00:00:02") == ("name", "02:d3:00:00:02")  # too short
    assert find.classify("") == ("name", "")
    # six short groups are a MAC; IPv6 needs eight groups or a "::"
    assert find.classify("2:d3:0:0:2:c7") == ("mac", "02:d3:00:00:02:c7")
    assert find.classify("2001:db8:0:0:2:c7:0:1") == ("ip", "2001:db8::2:c7:0:1")
    assert find.classify("2001:db8::2:c7") == ("ip", "2001:db8::2:c7")
    assert find.classify("2:d3:0:0:2") == ("name", "2:d3:0:0:2")   # five groups
    assert find.classify("2:d3:0:0:2-c7")[0] == "name"            # mixed separators


def test_a_database_from_before_ipams_names_were_marked(model):
    # the MCP server only reads: it can't add the column (#215)
    conn, settings = model
    conn.execute("ALTER TABLE endpoints DROP COLUMN hostname_lent")
    assert _macs(find.find(conn, settings, "nas1")) == {NAS_MAC}


def test_ip_finds_the_device_and_its_ipam_record(model):
    conn, settings = model
    r = find.find(conn, settings, "192.0.2.21")
    assert r["kind"] == "ip" and r["found"]
    assert r["devices"][0]["name"] == "nas1"
    assert r["devices"][0]["matched"] == "management address"
    assert [i["ip"] for i in r["ipam"]] == ["192.0.2.21"]
    assert {(l["device"], l["peer"]) for l in r["links"]} == {("nas1", "edge1")}


def test_interface_address_names_its_device(model):
    conn, settings = model
    ip = conn.execute("SELECT i.ip FROM interfaces i JOIN devices d "
                      "ON d.id = i.device_id WHERE d.name = 'fw1' "
                      "AND i.ip IS NOT NULL AND i.ip != d.mgmt_ip").fetchone()[0]
    r = find.find(conn, settings, ip.split("/")[0])
    assert any(d["name"] == "fw1" and d["matched"] == "interface address"
               for d in r["devices"])


def test_hostname_fqdn_and_alias(model):
    conn, settings = model
    for q in ("nas1", "NAS1.example.net", "storage-old"):
        r = find.find(conn, settings, q)
        assert r["found"], q
        assert [d["name"] for d in r["devices"]] == ["nas1"], q
        assert r["maps"]["topology"] == ["nas1"], q
    assert find.find(conn, settings, "storage-old")["devices"][0]["matched"] == "alias"


def test_host_behind_an_unmanaged_switch(model):
    conn, settings = model
    r = find.find(conn, settings, "printer")
    assert r["endpoints"][0]["device"].startswith("unmanaged@")
    assert r["mac_table"][0]["toward"].startswith("unmanaged@")
    assert r["maps"]["topology"] == ["printer"]
    assert any("behind that device" in n for n in r["notes"])


@pytest.mark.parametrize("label,queries", [
    ("Rack-Switch", ["Rack-Switch", "rack-switch", " RACK-SWITCH ",
                     "rack-switch.example.net"]),
    ("Den Switch.Left", ["Den Switch.Left", "den switch.left"]),
])
def test_an_unmanaged_switch_is_found_whatever_the_case(model, label, queries):
    # #280: the normalizer keeps the name as the operator wrote it
    from patchbay.device_view import alias_target
    from patchbay.normalize import normalize

    conn, settings = model
    normalize(conn, declared_unmanaged=[(label, "edge1", "e1/0/8")])
    for q in queries:
        r = find.find(conn, settings, q)
        assert [(d["name"], d["matched"]) for d in r["devices"]] == [(label, "name")], q
        assert [(l["device"], l["peer"]) for l in r["links"]] == [(label, "edge1")], q
        assert r["maps"]["topology"] == [label], q
        assert alias_target(conn, q) == label, q        # as the device tool


def _unmanaged(conn, *names):
    for n in names:
        db.upsert_device(conn, name=n, source="declared", role="unmanaged-switch")


def test_a_name_that_differs_in_case_comes_after_every_other_match(model):
    """One device, the one that the device tool answers with."""
    from patchbay.device_view import alias_target

    conn, settings = model
    _unmanaged(conn, "Rack", "Den", "Den.Left", "Nas-Switch", "Twin", "TWIN")
    db.upsert_device(conn, name="rack", source="librenms", role="switch", status="up")
    db.upsert_device(conn, name="Odd", source="librenms", role="switch", status="up")
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES ('nas-switch', 'core1')")
    for q, want in {"rack": ["rack"], "Rack": ["Rack"], "Den.Left": ["Den.Left"],
                    "Den": ["Den"], "den": ["Den"], "Nas-Switch": ["Nas-Switch"],
                    "nas-switch": ["core1"], "Twin": ["Twin"], "twin": []}.items():
        assert [d["name"] for d in find.find(conn, settings, q)["devices"]] == want, q
        assert (q if q in ("rack", *want) else alias_target(conn, q)) == (
            want[0] if want else None), q
    # the full name comes before the one without its "domain"
    assert [d["name"] for d in find.find(conn, settings, "den.left")["devices"]] == ["Den.Left"]
    # only an unmanaged switch keeps its capitals
    assert find.find(conn, settings, "odd")["devices"] == []


def test_an_unmanaged_switch_brings_the_host_that_an_alias_makes_it(model):
    conn, settings = model
    _unmanaged(conn, "Rack-Switch")
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES ('rack-switch', 'Rack-Switch')")
    db.upsert_endpoint(conn, mac="02:00:00:00:0c:03", source="opnsense",
                       ip="192.0.2.78", hostname="rack-switch")
    for q in ("rack-switch", "Rack-Switch"):
        r = find.find(conn, settings, q)
        assert ([d["name"] for d in r["devices"]], [e["ip"] for e in r["endpoints"]]) == (
            ["Rack-Switch"], ["192.0.2.78"]), q


@pytest.mark.parametrize("label", ["rack-switch", "Rack-Switch"])
def test_a_host_with_an_unmanaged_switchs_name_is_not_the_switch(model, label):
    conn, settings = model
    _unmanaged(conn, label)
    db.upsert_endpoint(conn, mac="02:00:00:00:0c:01", source="opnsense",
                       ip="192.0.2.77", hostname="rack-switch")
    notes = find.find(conn, settings, "rack-switch")["notes"]
    assert any("Only the hostname links" in n for n in notes)


def test_a_placement_from_a_gone_switchs_mac_table_cant_be_judged(model):
    conn, settings = model
    mac = "02:00:00:00:0c:02"
    conn.execute("INSERT INTO fdb (device, interface, mac) VALUES ('edge1', 'e1/0/20', ?)",
                 (mac,))
    db.upsert_endpoint(conn, mac=mac, source="fdb", device="edge1", interface="e1/0/20")
    # with an address that another source sees, which carries the placement
    db.save_sightings(conn, source="opnsense", kind="arp", rows=[(mac, "198.51.100.41")])
    placed = lambda q: {(e["device"], e["stale"]) for e in
                        find.find(conn, settings, q)["endpoints"]}
    assert placed(mac) == placed("198.51.100.41") == {("edge1", False)}
    conn.execute("UPDATE devices SET status = 'down' WHERE name = 'edge1'")
    assert placed(mac) == placed("198.51.100.41") == {("edge1", None)}


def test_an_inferred_switch_is_found_whatever_the_case_of_its_port(model):
    conn, settings = model
    name = "unmanaged@edge1:Gi1/0/8"
    conn.execute("UPDATE devices SET name = ? WHERE name = 'unmanaged@edge1:e1/0/8'", (name,))
    for q in (name, name.lower()):
        assert [d["name"] for d in find.find(conn, settings, q)["devices"]] == [name]


def test_guest_says_why_the_topology_leaves_it_out(model):
    conn, settings = model
    r = find.find(conn, settings, "vm-web1")
    assert r["devices"][0]["parent"] == "hyp1"
    assert r["maps"] == {"topology": [], "routed": ["vm-web1"]}
    assert any("guest of hyp1" in n for n in r["notes"])


def test_ipam_only_host_is_never_placed(model):
    conn, settings = model
    conn.execute("INSERT INTO ipam_addresses (ip, hostname, state) "
                 "VALUES ('198.51.100.200', 'paper-only', 'used')")
    r = find.find(conn, settings, "paper-only")
    assert r["found"] and r["ipam"][0]["ip"] == "198.51.100.200"
    assert r["maps"] == {"topology": [], "routed": []}
    assert any("Only IPAM" in n for n in r["notes"])


@pytest.fixture()
def nas_host(model):
    """The NAS as a host that no source reports as a device, with an IPAM
    record for its storage address under its other name (#241)."""
    conn, settings = model
    conn.execute("DELETE FROM devices WHERE name = 'nas1'")
    conn.execute("INSERT INTO ipam_addresses (ip, hostname, state) "
                 "VALUES ('203.0.113.21', 'storage-old.example.net', 'used')")
    return conn, settings


@pytest.mark.parametrize("query", ["nas1", "storage-old", "Storage-Old.example.net"])
def test_an_alias_finds_a_host_that_is_no_device(nas_host, query):
    conn, settings = nas_host
    r = find.find(conn, settings, query)
    assert r["found"] and not r["devices"]
    assert [e["hostname"] for e in r["endpoints"]] == ["nas1"]
    assert [f["interface"] for f in r["mac_table"]] == ["e1/0/10"]
    assert "203.0.113.21" in [i["ip"] for i in r["ipam"]]
    assert r["maps"] == {"topology": ["nas1"], "routed": ["nas1"]}
    assert not any("Only IPAM" in n for n in r["notes"])


@pytest.mark.parametrize("reported", ["nas1", "nas1.example.net"])
def test_an_address_only_ipam_records_names_the_host_the_maps_draw(nas_host, reported):
    conn, settings = nas_host
    conn.execute("UPDATE endpoints SET hostname = ? WHERE mac = ?", (reported, NAS_MAC))
    r = find.find(conn, settings, "203.0.113.21")
    assert r["found"] and not (r["devices"] or r["endpoints"] or r["mac_table"])
    # Routed labels a host with a private MAC as its source spells it
    assert r["maps"] == {"topology": ["nas1"], "routed": [reported]}
    (note,) = r["notes"]
    assert note.startswith("Only IPAM records this address: no source has observed it")
    assert "The maps draw nas1, the host" in note


@pytest.mark.parametrize("query", ["nas1", "nas1-st", "NAS1-ST", "nas1-st.example.net"])
@pytest.mark.parametrize("nas_is_a_device", [True, False])
def test_an_alias_entered_with_its_domain_has_a_short_form(model, query, nas_is_a_device):
    # #257: the full name found the host, the short one didn't
    conn, settings = model
    if not nas_is_a_device:
        conn.execute("DELETE FROM devices WHERE name = 'nas1'")
    conn.execute("INSERT INTO aliases (alias, canonical, kind) "
                 "VALUES ('Nas1-st.example.net', 'nas1', 'seed')")
    conn.execute("INSERT INTO ipam_addresses (ip, hostname, state) "
                 "VALUES ('203.0.113.21', 'nas1-st', 'used')")
    r = find.find(conn, settings, query)
    assert [d["name"] for d in r["devices"]] == ["nas1"] * nas_is_a_device
    assert [e["hostname"] for e in r["endpoints"]] == ["nas1"]
    assert "203.0.113.21" in [i["ip"] for i in r["ipam"]]
    assert r["maps"] == {"topology": ["nas1"], "routed": ["nas1"]}


@pytest.mark.parametrize("name", ["nas1-st", "nas1-st.example.net"])
def test_an_address_leads_to_its_host_through_an_alias_with_a_domain(model, name):
    conn, settings = model
    conn.execute("INSERT INTO aliases (alias, canonical, kind) "
                 "VALUES ('nas1-st.example.net', 'nas1', 'seed')")
    conn.execute("INSERT INTO ipam_addresses (ip, hostname, state) "
                 "VALUES ('203.0.113.21', ?, 'used')", (name,))
    r = find.find(conn, settings, "203.0.113.21")
    assert r["maps"] == {"topology": ["nas1"], "routed": ["nas1"]}
    assert "The maps draw nas1, the host" in r["notes"][0]


def test_an_alias_with_a_domain_takes_no_other_host(model):
    # "web" is a host in two domains, and only one of them is the NAS
    from patchbay import db
    conn, settings = model
    conn.execute("INSERT INTO aliases (alias, canonical, kind) "
                 "VALUES ('web.a.example.net', 'nas1', 'seed')")
    other = "02:d3:00:00:0d:07"
    db.upsert_endpoint(conn, mac=other, source="opnsense", ip="192.0.2.170",
                       hostname="web.b.example.net")
    r = find.find(conn, settings, "web.b.example.net")
    assert {e["mac"] for e in r["endpoints"]} == {other} and not r["devices"]
    r = find.find(conn, settings, "web.a.example.net")
    assert {e["mac"] for e in r["endpoints"]} == {NAS_MAC}
    assert [(d["name"], d["matched"]) for d in r["devices"]] == [("nas1", "alias")]
    # an alias without a domain can be a device's name, too: both are found
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES ('edge1', 'nas1')")
    r = find.find(conn, settings, "edge1")
    assert {(d["name"], d["matched"]) for d in r["devices"]} == {
        ("edge1", "name"), ("nas1", "alias")}
    conn.execute("DELETE FROM aliases WHERE alias = 'edge1'")
    # a merge's alias is the device's own name with its domain
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES ('edge1.lan', 'edge1')")
    r = find.find(conn, settings, "edge1.lan")
    assert [(d["name"], d["matched"]) for d in r["devices"]] == [("edge1", "name")]


def test_an_alias_of_a_host_no_source_observed_draws_nothing(model):
    conn, settings = model
    conn.execute("INSERT INTO aliases (alias, canonical, kind) "
                 "VALUES ('paper-b', 'paper-only', 'seed')")
    conn.execute("INSERT INTO ipam_addresses (ip, hostname, state) "
                 "VALUES ('198.51.100.200', 'paper-b', 'used')")
    for q in ("paper-b", "paper-only", "198.51.100.200"):
        r = find.find(conn, settings, q)
        assert [i["ip"] for i in r["ipam"]] == ["198.51.100.200"], q
        assert r["maps"] == {"topology": [], "routed": []}
        assert any("never places one" in n for n in r["notes"])


@pytest.mark.parametrize("query", ["no-such-host", "198.51.100.254",
                                   "02:d3:ff:ff:ff:ff", ""])
def test_not_found(model, query):
    conn, settings = model
    r = find.find(conn, settings, query)
    assert not r["found"]
    assert not (r["devices"] or r["endpoints"] or r["mac_table"] or r["ipam"])


TUNNEL = "site-b · wg-peer"        # the demo's WireGuard tunnel


@pytest.mark.parametrize("query, label, what", [
    ("internet", "internet", "an internet provider"),
    (" Internet ", "internet", "an internet provider"),
    (TUNNEL, TUNNEL, "a VPN tunnel (WireGuard)"),
    # as links names it when another end shares the name
    (f"{TUNNEL} (WireGuard)", TUNNEL, "a VPN tunnel (WireGuard)"),
])
def test_internet_and_tunnel_names_say_what_they_are(model, query, label, what):
    # #246: links returns these names
    conn, settings = model
    r = find.find(conn, settings, query)
    assert r["found"]
    assert r["maps"] == {"topology": [label], "routed": [label]}
    (note,) = r["notes"]
    assert f"{what} named {label}" in note and "links" in note
    assert not (r["devices"] or r["endpoints"] or r["mac_table"] or r["links"]
                or r["ipam"])


def test_a_provider_is_found_by_its_own_name_where_a_map_draws_it(model):
    import dataclasses
    conn, settings = model
    settings = dataclasses.replace(
        settings, wan_names=("Fiber.example.net", "Backup LTE"),
        wan_ports=(("core1", "1/0/1"), ("core1", "1/0/2")), wan_pairing=(0, 1))
    r = find.find(conn, settings, "fiber.example.net")
    assert r["maps"] == {"topology": ["Fiber.example.net"],
                         "routed": ["Fiber.example.net"]}
    # one default route, so Routed draws one cloud
    r = find.find(conn, settings, "Backup LTE")
    assert r["found"] and r["maps"] == {"topology": ["Backup LTE"], "routed": []}
    assert not find.find(conn, settings, "internet")["found"]


def test_a_tunnel_the_maps_leave_out_is_not_found(model):
    # its firewall is no device any more
    conn, settings = model
    conn.execute("UPDATE tunnels SET device = 'fw-retired'")
    assert not find.find(conn, settings, TUNNEL)["found"]


def test_a_tunnel_and_a_host_with_one_name(model):
    conn, settings = model
    conn.execute("UPDATE tunnels SET name = 'paper-only'")
    conn.execute("INSERT INTO ipam_addresses (ip, hostname, state) "
                 "VALUES ('198.51.100.200', 'paper-only', 'used')")
    r = find.find(conn, settings, "paper-only")
    assert r["ipam"] and r["maps"]["topology"] == ["paper-only"]
    ipam, tunnel = r["notes"]
    assert "never places one" in ipam and "a VPN tunnel" in tunnel
    # the address is the host's: the tunnel on the map isn't it
    r = find.find(conn, settings, "198.51.100.200")
    assert r["maps"] == {"topology": [], "routed": []}


def test_a_tunnel_named_by_an_address(model):
    conn, settings = model
    conn.execute("UPDATE tunnels SET name = '203.0.113.77', type = 'ipsec'")
    r = find.find(conn, settings, "203.0.113.77")
    assert r["kind"] == "ip" and r["found"]
    assert "a VPN tunnel (IPsec) named 203.0.113.77" in r["notes"][0]


def test_lists_stop_at_the_limit(model, monkeypatch):
    conn, settings = model
    monkeypatch.setattr(find, "FIND_LIMIT", 1)
    r = find.find(conn, settings, "core1")
    assert r["truncated"] and len(r["links"]) == 1


def test_find_never_reads_the_load_peak(model, monkeypatch):
    # #208: which names each map draws doesn't depend on the 24 h peak,
    # the costliest query behind either map
    conn, settings = model
    from patchbay import db

    def no_peaks(*a, **k):
        raise AssertionError("find read the load peak")
    monkeypatch.setattr(db, "port_peaks", no_peaks)
    r = find.find(conn, settings, NAS_MAC)
    assert r["maps"] == {"topology": ["nas1"], "routed": ["nas1"]}


def _second_address(conn, ip="198.51.100.40"):
    """The NAS answers at a second address as well as its lease's, and
    the endpoints row keeps only one of them (#198, #208)."""
    from patchbay import db
    db.save_sightings(conn, source="opnsense", kind="arp",
                      rows=[(NAS_MAC, "192.0.2.21"), (NAS_MAC, ip)])


def test_a_mac_shows_every_address_it_holds(model):
    conn, settings = model
    _second_address(conn)
    _place_nas(conn, "e1/0/10")
    r = find.find(conn, settings, NAS_MAC)
    # one entry per address, the endpoint row's first, each placed where
    # the MAC is
    assert [(e["ip"], e["hostname"], e["device"], e["interface"], e["source"])
            for e in r["endpoints"]] == [
        ("192.0.2.21", "nas1", "edge1", "e1/0/10", "opnsense"),
        ("198.51.100.40", "nas1", "edge1", "e1/0/10", "opnsense")]


def test_the_second_address_finds_its_host(model):
    # before, find said only IPAM records it: the endpoints row kept the
    # other address
    conn, settings = model
    _second_address(conn)
    r = find.find(conn, settings, "198.51.100.40")
    assert r["found"]
    assert [(e["mac"], e["ip"], e["hostname"]) for e in r["endpoints"]] == [
        (NAS_MAC, "198.51.100.40", "nas1")]
    assert [f["device"] for f in r["mac_table"]] == ["edge1"]
    assert "nas1" in r["maps"]["topology"]
    assert not any("Only IPAM records it" in n for n in r["notes"])


def test_a_name_shows_every_address_its_mac_holds(model):
    conn, settings = model
    _second_address(conn)
    r = find.find(conn, settings, "nas1")
    assert [e["ip"] for e in r["endpoints"]] == ["192.0.2.21", "198.51.100.40"]


def test_one_address_seen_several_ways_is_one_entry(model):
    # a lease and an ARP entry for one address: the newest sighting speaks
    from patchbay import db
    conn, settings = model
    _second_address(conn)
    db.save_sightings(conn, source="unifi", kind="client",
                      rows=[(NAS_MAC, "198.51.100.40")])
    conn.execute("UPDATE address_sightings SET last_seen = last_seen - 600 "
                 "WHERE source = 'opnsense'")
    r = find.find(conn, settings, NAS_MAC)
    assert [(e["ip"], e["source"]) for e in r["endpoints"]] == [
        ("192.0.2.21", "opnsense"), ("198.51.100.40", "unifi")]


def test_an_extra_address_is_judged_by_its_own_sighting(model):
    # the switch still learns the MAC, but the firewall's last collection
    # no longer saw it at the second address: that address may be outdated
    from patchbay import db
    conn, settings = model
    _second_address(conn)
    _place_nas(conn, "e1/0/10")
    _poll_started(conn, db.now() - 120)
    db.record_source_success(conn, "opnsense", db.now() - 120)
    conn.execute("UPDATE address_sightings SET last_seen = ? WHERE ip = '198.51.100.40'",
                 (db.now() - 86400,))
    r = find.find(conn, settings, NAS_MAC)
    assert [(e["ip"], e["stale"]) for e in r["endpoints"]] == [
        ("192.0.2.21", False), ("198.51.100.40", True)]


def _two_names(conn, b_kind="lease"):
    """The NAS's MAC holds two addresses, each with its own name: nas1 at
    the endpoint row's, nas1-b at the other, from a lease or from IPAM."""
    from patchbay import db
    db.save_sightings(conn, source="opnsense", kind="arp",
                      rows=[(NAS_MAC, "192.0.2.21"), (NAS_MAC, "192.0.2.222")])
    leases = [(NAS_MAC, "192.0.2.21", "nas1")]
    if b_kind == "lease":
        leases.append((NAS_MAC, "192.0.2.222", "nas1-b"))
    else:
        conn.execute("INSERT INTO ipam_addresses (ip, hostname, state) "
                     "VALUES ('192.0.2.222', 'nas1-b', 'used')")
    db.save_sightings(conn, source="opnsense", kind="lease", rows=leases)
    # the ARP entry, which has no name, is the newest sighting
    conn.execute("UPDATE address_sightings SET last_seen = last_seen - 5 "
                 "WHERE kind = 'lease'")


NAS_NAMES = [("192.0.2.21", "nas1"), ("192.0.2.222", "nas1-b")]


@pytest.mark.parametrize("b_kind", ["lease", "ipam"])
@pytest.mark.parametrize("row_ip", ["192.0.2.21", "192.0.2.222"])
def test_each_address_has_its_own_hostname(model, b_kind, row_ip):
    # #242: whichever address the endpoint row kept, with the row's name
    # left over from the other one
    conn, settings = model
    _two_names(conn, b_kind)
    conn.execute("UPDATE endpoints SET ip = ? WHERE mac = ?", (row_ip, NAS_MAC))
    # either name, the MAC, or an alias still brings every address
    for q in (NAS_MAC, "nas1", "nas1-b", "nas1-b.example.net", "storage-old"):
        r = find.find(conn, settings, q)
        assert sorted((e["ip"], e["hostname"]) for e in r["endpoints"]) == NAS_NAMES, q
    for ip, name in NAS_NAMES:
        r = find.find(conn, settings, ip)
        assert [(e["ip"], e["hostname"]) for e in r["endpoints"]] == [(ip, name)]
        # the maps draw the MAC under its endpoint row's name
        assert r["maps"] == {"topology": ["nas1"], "routed": ["nas1"]}
        assert r["links"], "the cable at nas1"


def test_a_controllers_alias_stays_on_the_endpoint_row(model):
    # the row's name is nobody's DHCP name: it isn't another address's
    conn, settings = model
    _two_names(conn)
    conn.execute("UPDATE endpoints SET hostname = 'Closet NAS' WHERE mac = ?", (NAS_MAC,))
    for q in (NAS_MAC, "closet nas", "nas1-b"):
        r = find.find(conn, settings, q)
        assert [(e["ip"], e["hostname"]) for e in r["endpoints"]] == [
            ("192.0.2.21", "Closet NAS"), ("192.0.2.222", "nas1-b")], q


@pytest.mark.parametrize("row_ip", ["192.0.2.21", "192.0.2.222"])
def test_every_name_of_an_address_finds_its_mac(model, row_ip):
    # the lease's name is shown; IPAM's and another DHCP name still find it
    from patchbay import db
    conn, settings = model
    _two_names(conn)
    conn.execute("INSERT INTO ipam_addresses (ip, hostname, state) "
                 "VALUES ('192.0.2.222', 'nas-paper.example.net', 'used')")
    db.save_sightings(conn, source="unifi", kind="client",
                      rows=[(NAS_MAC, "192.0.2.222", "ds-5e10")])
    conn.execute("UPDATE endpoints SET ip = ? WHERE mac = ?", (row_ip, NAS_MAC))
    for q in ("nas1-b", "nas-paper", "ds-5e10"):
        r = find.find(conn, settings, q)
        assert sorted((e["ip"], e["hostname"]) for e in r["endpoints"]) == NAS_NAMES, q
        assert r["maps"]["topology"] == ["nas1"], q
        assert not any("Only IPAM" in n for n in r["notes"]), q


@pytest.mark.parametrize("nas_is_a_device", [True, False])
def test_an_outdated_ipam_name_joins_no_two_hosts(model, nas_is_a_device):
    # IPAM still calls the laptop's second address nas1
    from patchbay import db
    conn, settings = model
    if not nas_is_a_device:
        conn.execute("DELETE FROM devices WHERE name = 'nas1'")
    laptop = "02:d3:00:00:0d:01"
    db.upsert_endpoint(conn, mac=laptop, source="opnsense", ip="192.0.2.150",
                       hostname="laptop")
    db.save_sightings(conn, source="opnsense", kind="arp",
                      rows=[(laptop, "192.0.2.150"), (laptop, "192.0.2.151")])
    conn.execute("INSERT INTO ipam_addresses (ip, hostname, state) "
                 "VALUES ('192.0.2.151', 'nas1', 'used')")
    r = find.find(conn, settings, "nas1")
    assert {e["mac"] for e in r["endpoints"]} == {NAS_MAC}
    assert r["maps"] == {"topology": ["nas1"], "routed": ["nas1"]}
    r = find.find(conn, settings, "laptop")
    assert {e["mac"] for e in r["endpoints"]} == {laptop}
    assert not r["links"]          # the NAS's cable
    assert "nas1" not in r["maps"]["topology"] + r["maps"]["routed"]


# --- #257: a MAC with one address, and what only IPAM links -------------------

CAM_MAC = "02:d3:00:00:0d:11"


def _ipam(conn, ip, hostname, mac=None):
    conn.execute("INSERT OR REPLACE INTO ipam_addresses (ip, hostname, mac, state) "
                 "VALUES (?, ?, ?, 'used')", (ip, hostname, mac))


def _host(conn, mac, ip, shown=None, dhcp=None):
    """A host at one address: the name patchbay shows, and its DHCP name."""
    from patchbay import db
    db.upsert_endpoint(conn, mac=mac, source="opnsense", ip=ip, hostname=shown)
    db.save_sightings(conn, source="opnsense", kind="lease", rows=[(mac, ip, dhcp)])


def _port(conn, device, mac, name="lan9"):
    """Make the MAC one of the device's own, if the device is there."""
    conn.execute("INSERT INTO interfaces (device_id, name, mac) "
                 "SELECT id, ?, ? FROM devices WHERE name = ?", (name, mac, device))


def _learned(conn, mac, port="e1/0/7"):
    conn.execute("UPDATE interfaces SET oper_status = 'up' WHERE name = ?", (port,))
    conn.execute("INSERT INTO fdb (device, interface, mac, vlan, source) "
                 "VALUES ('edge1', ?, ?, 0, 'librenms')", (port, mac))


def _lend(conn, mac, name):
    conn.execute("UPDATE endpoints SET hostname = ?, hostname_lent = 1 WHERE mac = ?",
                 (name, mac))


def _macs(r):
    return {e["mac"] for e in r["endpoints"]}


def _basis(r):
    return [n for n in r["notes"] if n.startswith("The link between this")]


@pytest.mark.parametrize("query, from_ipam", [
    ("Porch camera", False), ("cam-5e10", False), ("CAM-5e10.example.net", False),
    ("cam1", True), ("cam1.example.net", True)])
def test_a_mac_with_one_address_is_found_by_every_name(model, query, from_ipam):
    conn, settings = model
    _host(conn, CAM_MAC, "192.0.2.160", "Porch camera", "cam-5e10")
    _ipam(conn, "192.0.2.160", "cam1.example.net")
    r = find.find(conn, settings, query)
    assert [(e["mac"], e["ip"], e["hostname"]) for e in r["endpoints"]] == [
        (CAM_MAC, "192.0.2.160", "Porch camera")]
    assert [i["hostname"] for i in r["ipam"]] == ["cam1.example.net"]
    assert r["maps"]["routed"] == ["Porch camera"]
    assert not any("Only IPAM" in n for n in r["notes"])
    # the answer says which names a source doesn't report
    assert len(_basis(r)) == from_ipam
    if from_ipam:
        assert "comes from IPAM" in _basis(r)[0]
        assert f"{CAM_MAC} (192.0.2.160)" in _basis(r)[0]


@pytest.mark.parametrize("nas_is_a_device", [True, False])
@pytest.mark.parametrize("nas_shown", ["nas1", "Closet NAS"])
def test_an_outdated_ipam_name_joins_no_two_hosts_with_one_address(
        model, nas_is_a_device, nas_shown):
    # IPAM still calls the camera's only address nas1
    conn, settings = model
    if not nas_is_a_device:
        conn.execute("DELETE FROM devices WHERE name = 'nas1'")
    _host(conn, NAS_MAC, "192.0.2.21", nas_shown, "nas1")
    _host(conn, CAM_MAC, "192.0.2.160", "Porch camera", "cam-5e10")
    _ipam(conn, "192.0.2.160", "nas1")
    _port(conn, "nas1", NAS_MAC)
    r = find.find(conn, settings, "nas1")
    assert _macs(r) == {NAS_MAC} and not r["notes"]
    for q in ("cam-5e10", "Porch camera", CAM_MAC, "192.0.2.160"):
        r = find.find(conn, settings, q)
        assert _macs(r) == {CAM_MAC}, q
        assert not (r["devices"] or r["links"]), q      # the NAS's cable
        assert r["maps"] == {"topology": [], "routed": ["Porch camera"]}, q
        assert [i["ip"] for i in r["ipam"]] == ["192.0.2.160"], q


@pytest.mark.parametrize("same_record", [True, False])
def test_a_name_that_ipam_gives_to_another_mac_is_not_the_holders(model, same_record):
    # the printer is gone, and the camera took its address
    conn, settings = model
    printer = "02:d3:00:00:0d:12"
    _host(conn, CAM_MAC, "192.0.2.160", "Porch camera")
    _ipam(conn, "192.0.2.160", "label-printer", printer if same_record else None)
    if not same_record:
        _ipam(conn, "198.51.100.160", "label-printer", printer)
    r = find.find(conn, settings, "label-printer")
    assert r["found"] and not (r["endpoints"] or r["mac_table"])
    (only, held) = r["notes"]
    assert only.startswith("Only IPAM records it")
    # what was observed: the address, with another MAC
    assert f"192.0.2.160, but {CAM_MAC} holds that address" in held
    # the printer turns up on a switch: the answer is its MAC, not the camera's
    _learned(conn, printer)
    r = find.find(conn, settings, "label-printer")
    assert {f["mac"] for f in r["mac_table"]} == {printer} and not r["endpoints"]
    assert printer in _basis(r)[0] and CAM_MAC not in _basis(r)[0]


def test_an_ipam_name_brings_nothing_to_a_host_with_its_own(model):
    # a cable and an address that are the old host's, not the camera's
    conn, settings = model
    _host(conn, CAM_MAC, "192.0.2.160", "Porch camera")
    _ipam(conn, "192.0.2.160", "label-printer")
    _ipam(conn, "198.51.100.160", "label-printer")
    conn.execute("INSERT INTO links (a_device, a_interface, b_device, b_interface, source) "
                 "VALUES ('edge1', 'e1/0/7', 'label-printer', '?', 'declared')")
    r = find.find(conn, settings, "Porch camera")
    assert not r["links"] and [i["ip"] for i in r["ipam"]] == ["192.0.2.160"]
    assert r["maps"] == {"topology": [], "routed": ["Porch camera"]}


@pytest.mark.parametrize("addresses", [1, 2])
@pytest.mark.parametrize("device", ["edge1", "nas1"])
def test_a_cloned_dhcp_name_makes_no_host_a_device(model, addresses, device):
    # the VM was cloned from the device, and the device isn't in ARP
    from patchbay import db
    conn, settings = model
    conn.execute("DELETE FROM endpoints WHERE hostname = 'nas1'")
    conn.execute("DELETE FROM address_sightings WHERE ip = '192.0.2.21'")
    ips = ["192.0.2.160", "192.0.2.161"][:addresses]
    _host(conn, CAM_MAC, ips[0], "Test VM")
    db.save_sightings(conn, source="opnsense", kind="lease",
                      rows=[(CAM_MAC, ip, device) for ip in ips])
    for q in ("Test VM", CAM_MAC, *ips):
        r = find.find(conn, settings, q)
        assert _macs(r) == {CAM_MAC}, q
        assert not (r["devices"] or r["links"] or r["ipam"]), q
        assert r["maps"] == {"topology": [], "routed": ["Test VM"]}, q
    r = find.find(conn, settings, device)
    assert [d["name"] for d in r["devices"]] == [device] and not r["endpoints"]
    # the device's own port is the device
    _port(conn, device, CAM_MAC)
    assert _macs(find.find(conn, settings, device)) == {CAM_MAC}


@pytest.mark.parametrize("addresses", [1, 2])
@pytest.mark.parametrize("by", ["management address", "interface address"])
def test_a_device_is_found_by_a_mac_that_holds_its_address(model, addresses, by):
    # a bond's MAC, which is no port's; UniFi calls the NAS something else
    from patchbay import db
    conn, settings = model
    if by == "interface address":
        conn.execute("UPDATE devices SET mgmt_ip = NULL WHERE name = 'nas1'")
        conn.execute("UPDATE interfaces SET ip = '192.0.2.21/24' WHERE name = 'lan1' AND "
                     "device_id = (SELECT id FROM devices WHERE name = 'nas1')")
    conn.execute("UPDATE endpoints SET hostname = 'Closet NAS' WHERE mac = ?", (NAS_MAC,))
    db.save_sightings(conn, source="opnsense", kind="lease", rows=[
        (NAS_MAC, ip, "nas1") for ip in ("192.0.2.21", "192.0.2.22")[:addresses]])
    r = find.find(conn, settings, "nas1")
    assert [d["name"] for d in r["devices"]] == ["nas1"] and _macs(r) == {NAS_MAC}
    assert [(f["interface"], f["toward"]) for f in r["mac_table"]
            if f["mac"] == NAS_MAC] == [("e1/0/10", None)]
    assert len(r["endpoints"]) == addresses and not r["notes"]
    # its cable is its own, not one that leads to nas1
    r = find.find(conn, settings, "Closet NAS")
    assert [(f["interface"], f["toward"]) for f in r["mac_table"]] == [("e1/0/10", None)]
    assert not any("rather than on a port of its own" in n for n in r["notes"])


@pytest.mark.parametrize("gone", ["status = 'down'", "last_seen = last_seen - 86400"])
@pytest.mark.parametrize("by", ["management address", "interface address"])
def test_a_gone_devices_last_address_makes_no_other_host_the_device(model, gone, by):
    # edge1 is down or stale, and the camera has its address now
    conn, settings = model
    if by == "management address":
        conn.execute("UPDATE devices SET mgmt_ip = '192.0.2.160' WHERE name = 'edge1'")
    else:
        conn.execute("UPDATE interfaces SET ip = '192.0.2.160/24' WHERE id = (SELECT min(i.id) "
                     "FROM interfaces i JOIN devices d ON d.id = i.device_id "
                     "WHERE d.name = 'edge1')")
    conn.execute(f"UPDATE devices SET {gone} WHERE name = 'edge1'")
    # its DHCP hostname alone doesn't make it edge1
    _host(conn, CAM_MAC, "192.0.2.160", "Porch camera", "edge1")
    r = find.find(conn, settings, "edge1")
    assert [d["name"] for d in r["devices"]] == ["edge1"] and CAM_MAC not in _macs(r)
    assert "Porch camera" not in r["maps"]["routed"]
    # shown as edge1, it can be a clone, and the answer says so
    _host(conn, CAM_MAC, "192.0.2.160", "edge1", "edge1")
    r = find.find(conn, settings, CAM_MAC)
    assert any(n.startswith(f"Only the hostname links {CAM_MAC}") for n in r["notes"])


@pytest.mark.parametrize("status", ["provisioning", "unknown", None])
def test_a_device_between_up_and_down_keeps_its_address(model, status):
    # UniFi gives no MAC for a switch: only its address says which is its own
    conn, settings = model
    conn.execute("UPDATE devices SET mgmt_ip = '192.0.2.160', status = ? "
                 "WHERE name = 'edge1'", (status,))
    _host(conn, CAM_MAC, "192.0.2.160", "edge1", "edge1")
    assert not any("hostname links" in n for n in find.find(conn, settings, "edge1")["notes"])


def test_a_device_that_a_poll_adds_during_the_lookup(model, monkeypatch):
    conn, settings = model
    _host(conn, CAM_MAC, "192.0.2.160", "Porch camera")
    conn.execute("UPDATE devices SET mgmt_ip = NULL WHERE name = 'edge1'")
    conn.execute("UPDATE interfaces SET ip = '192.0.2.160/24' WHERE id = (SELECT min(i.id) "
                 "FROM interfaces i JOIN devices d ON d.id = i.device_id "
                 "WHERE d.name = 'edge1')")
    shown = find.as_shown
    monkeypatch.setattr(find, "as_shown", lambda c, rows: [
        r for r in shown(c, rows) if r["name"] != "edge1"])
    assert _macs(find.find(conn, settings, "Porch camera")) == {CAM_MAC}


@pytest.mark.parametrize("query", [CAM_MAC, "192.0.2.160", "edge1"])
def test_a_host_shown_under_a_devices_name_says_what_links_them(model, query):
    # a VM cloned from the switch, as its lease names it; or another port
    conn, settings = model
    _host(conn, CAM_MAC, "192.0.2.160", "edge1", "edge1")
    r = find.find(conn, settings, query)
    assert _macs(r) == {CAM_MAC} and r["links"]
    assert [n for n in r["notes"] if "hostname links" in n] == [
        f"Only the hostname links {CAM_MAC} to the device edge1: it can be another port of "
        "the device, or another host with the same name, such as a cloned VM. If it's "
        "another host, the cables, IPAM records, and map labels of edge1 in this answer "
        "aren't its own."]
    # an alias says that the two are one
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES ('edge1-b', 'edge1')")
    _host(conn, CAM_MAC, "192.0.2.160", "edge1-b", "edge1-b")
    assert not find.find(conn, settings, query)["notes"]
    # and so does the device's port, or its address
    _host(conn, CAM_MAC, "192.0.2.160", "edge1", "edge1")
    conn.execute("UPDATE devices SET mgmt_ip = '192.0.2.160' WHERE name = 'edge1'")
    assert not any("hostname links" in n for n in find.find(conn, settings, query)["notes"])
    conn.execute("UPDATE devices SET mgmt_ip = '192.0.2.3' WHERE name = 'edge1'")
    _port(conn, "edge1", CAM_MAC)
    assert not any("hostname links" in n for n in find.find(conn, settings, query)["notes"])


def test_a_dhcp_name_that_two_hosts_report_joins_neither(model):
    conn, settings = model
    other = "02:d3:00:00:0d:13"
    _host(conn, CAM_MAC, "192.0.2.160", "Kay's phone", "iphone")
    _host(conn, other, "192.0.2.161", "iphone", "iphone")
    _ipam(conn, "192.0.2.161", "iphone")
    assert _macs(find.find(conn, settings, "iphone")) == {CAM_MAC, other}
    r = find.find(conn, settings, "Kay's phone")
    assert _macs(r) == {CAM_MAC} and not r["ipam"]
    assert r["maps"]["routed"] == ["Kay's phone"]


def test_a_bridge_takes_no_name_from_an_address_behind_it(model):
    # its row is at the speaker's address, which the speaker's lease holds
    from patchbay import db
    conn, settings = model
    speaker = "02:d3:00:00:0b:02"
    _host(conn, speaker, "192.0.2.220", "Den speaker", "speaker-1")
    db.upsert_endpoint(conn, mac=CAM_MAC, source="unifi", ip="192.0.2.220",
                       hostname="bridge")
    db.save_sightings(conn, source="unifi", kind="client",
                      rows=[(CAM_MAC, "192.0.2.220", "speaker-1")])
    _ipam(conn, "192.0.2.220", "speaker-paper")
    for q in ("speaker-1", "speaker-paper"):
        assert _macs(find.find(conn, settings, q)) == {speaker}, q


def test_a_name_that_ipam_has_in_another_domain_isnt_the_alias(model):
    conn, settings = model
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES ('web.a.example.net', 'nas1')")
    _ipam(conn, "203.0.113.92", "web")
    assert [d["name"] for d in find.find(conn, settings, "web")["devices"]] == ["nas1"]
    _ipam(conn, "203.0.113.91", "web.b.example.net")
    r = find.find(conn, settings, "web")
    assert not (r["devices"] or r["links"])
    assert {i["ip"] for i in r["ipam"]} == {"203.0.113.91", "203.0.113.92"}


def test_a_name_from_a_source_isnt_called_ipams_through_two_aliases(model):
    # cam-a is cam-b, and cam-b is cam-c: the source and IPAM mean one host
    conn, settings = model
    conn.executemany("INSERT INTO aliases (alias, canonical) VALUES (?, ?)",
                     [("cam-a", "cam-b"), ("cam-b", "cam-c")])
    _host(conn, CAM_MAC, "192.0.2.160", "cam-a")
    _ipam(conn, "192.0.2.160", "cam-b")
    r = find.find(conn, settings, "cam-b")
    assert _macs(r) == {CAM_MAC} and not r["notes"]


def test_a_name_that_ipam_lent_says_so(model):
    # no source names the camera, so the pages show IPAM's name (#215)
    conn, settings = model
    _host(conn, CAM_MAC, "192.0.2.160", "cam1")
    conn.execute("UPDATE endpoints SET hostname_lent = 1 WHERE mac = ?", (CAM_MAC,))
    _ipam(conn, "192.0.2.160", "cam1")
    r = find.find(conn, settings, "cam1")
    assert _macs(r) == {CAM_MAC} and r["maps"]["routed"] == ["cam1"]
    assert r["notes"] == [f"The link between this name and {CAM_MAC} (192.0.2.160) "
                          "comes from IPAM, which can be outdated."]
    # nothing else has the name
    assert not find.find(conn, settings, CAM_MAC)["notes"]
    # a second address doesn't make it a source's name
    from patchbay import db
    db.save_sightings(conn, source="opnsense", kind="arp",
                      rows=[(CAM_MAC, "192.0.2.160", None), (CAM_MAC, "192.0.2.161", None)])
    r = find.find(conn, settings, "cam1")
    assert len(r["endpoints"]) == 2 and _basis(r)
    # it doesn't keep the name from a host that another record gives it to
    _host(conn, NAS_MAC, "192.0.2.21", "Closet NAS")
    _ipam(conn, "192.0.2.21", "cam1")
    r = find.find(conn, settings, "cam1")
    assert _macs(r) == {CAM_MAC, NAS_MAC} and NAS_MAC in _basis(r)[0]


@pytest.mark.parametrize("other", ["device", "source", "dhcp", "ipam", "record"])
def test_a_lent_name_that_another_host_has_says_so(model, other):
    # IPAM's outdated name for the camera, or the NAS's second port: the
    # two look the same, so the cable stays and a note warns
    conn, settings = model
    if other != "device":
        conn.execute("DELETE FROM devices WHERE name = 'nas1'")
    if other == "dhcp":
        _host(conn, NAS_MAC, "192.0.2.21", "Closet NAS", "nas1")
    if other == "ipam":
        _lend(conn, NAS_MAC, "nas1")
        conn.execute("UPDATE address_sightings SET hostname = NULL WHERE mac = ?", (NAS_MAC,))
    if other in ("device", "record"):
        conn.execute("DELETE FROM endpoints WHERE mac = ?", (NAS_MAC,))
        conn.execute("DELETE FROM address_sightings WHERE mac = ?", (NAS_MAC,))
    _host(conn, CAM_MAC, "192.0.2.160")
    _ipam(conn, "192.0.2.160", "nas1", NAS_MAC if other == "record" else None)
    _lend(conn, CAM_MAC, "nas1")
    warning = f"Only IPAM links {CAM_MAC} to the name nas1, and a device or another"
    for q in (CAM_MAC, "192.0.2.160"):
        r = find.find(conn, settings, q)
        assert r["links"] and _macs(r) == {CAM_MAC}, q
        assert [n.startswith(warning) for n in r["notes"]] == [True], q
    # a search for the name says which MAC is IPAM's word
    r = find.find(conn, settings, "nas1")
    assert CAM_MAC in _macs(r) and f"{CAM_MAC} (192.0.2.160)" in _basis(r)[0]
    assert len(r["notes"]) == 1 and (
        NAS_MAC in r["notes"][0]) == (other in ("ipam", "record"))
    # the device's own port needs no warning
    if other == "device":
        _port(conn, "nas1", CAM_MAC)
        assert not find.find(conn, settings, "192.0.2.160")["notes"]


@pytest.mark.parametrize("device", [True, False])
def test_a_lent_name_that_a_lease_confirms_isnt_only_ipams(model, device):
    conn, settings = model
    if not device:
        conn.execute("DELETE FROM devices WHERE name = 'nas1'")
    _host(conn, CAM_MAC, "192.0.2.160", None, "nas1")
    _ipam(conn, "192.0.2.160", "nas1")
    _lend(conn, CAM_MAC, "nas1")
    for q in (CAM_MAC, "192.0.2.160"):
        notes = find.find(conn, settings, q)["notes"]
        assert not any("IPAM links" in n for n in notes), q
        assert any("Only the hostname links" in n for n in notes) == device, q


def test_a_name_lent_by_mac_is_found_beside_the_host_that_reports_it(model):
    # the NAS's second port, at an address that IPAM doesn't have
    conn, settings = model
    _host(conn, CAM_MAC, "192.0.2.160")
    _ipam(conn, "203.0.113.21", "nas1", CAM_MAC)
    _lend(conn, CAM_MAC, "nas1")
    r = find.find(conn, settings, "nas1")
    assert _macs(r) == {NAS_MAC, CAM_MAC}
    assert f"{CAM_MAC} (203.0.113.21)" in _basis(r)[0] and NAS_MAC not in _basis(r)[0]


def test_a_lent_name_whose_address_another_mac_holds(model):
    # the page shows the camera as cam1, so the name finds it, too
    conn, settings = model
    _host(conn, NAS_MAC, "192.0.2.160", "Closet NAS")
    conn.execute("INSERT INTO endpoints (mac, ip, hostname, hostname_lent, source, last_seen) "
                 "VALUES (?, '192.0.2.160', 'cam1', 1, 'opnsense', 1)", (CAM_MAC,))
    _ipam(conn, "192.0.2.160", "cam1")
    r = find.find(conn, settings, "cam1")
    assert _macs(r) == {CAM_MAC, NAS_MAC}
    assert f"{NAS_MAC} (192.0.2.160), {CAM_MAC} comes from IPAM" in _basis(r)[0]


def test_a_note_names_five_macs_and_counts_the_rest(model):
    conn, settings = model
    for i in range(7):
        _host(conn, f"02:d3:00:00:0e:{i:02x}", f"192.0.2.{170 + i}", f"Shown {i}")
        _ipam(conn, f"192.0.2.{170 + i}", "pool")
    r = find.find(conn, settings, "pool")
    assert len(_macs(r)) == 7 and _basis(r)[0].count("02:d3:") == 5
    assert "02:d3:00:00:0e:04 (192.0.2.174), and 2 more comes" in _basis(r)[0]
    # no more than five notes about MACs that the answer leaves out
    _learned(conn, STORAGE_MAC)
    _ipam(conn, "203.0.113.22", "pool", STORAGE_MAC)
    r = find.find(conn, settings, "pool")
    assert not _macs(r) and sum("out, because" in n for n in r["notes"]) == 5
    # nor more than five addresses for one MAC
    for i in range(7):
        _ipam(conn, f"203.0.113.{31 + i}", "vault", STORAGE_MAC)
    assert _basis(find.find(conn, settings, "vault"))[0].count("203.0.113.") == 5


STORAGE_MAC = "02:d3:00:00:0d:21"      # on an isolated VLAN, which has no ARP


@pytest.fixture()
def storage(model):
    conn, settings = model
    _learned(conn, STORAGE_MAC)
    _ipam(conn, "203.0.113.21", "vault.example.net", STORAGE_MAC.upper().replace(":", "-"))
    return conn, settings


@pytest.mark.parametrize("query", ["203.0.113.21", "vault", "vault.example.net"])
def test_what_only_ipam_records_leads_to_the_mac_in_its_record(storage, query):
    conn, settings = storage
    r = find.find(conn, settings, query)
    assert [(f["device"], f["interface"], f["mac"]) for f in r["mac_table"]] == [
        ("edge1", "e1/0/7", STORAGE_MAC)]
    assert not any("Only IPAM records" in n or "no source gives it" in n for n in r["notes"])
    (basis,) = _basis(r)
    assert "comes from IPAM" in basis and STORAGE_MAC in basis
    assert not any("isn't one that a source gives" in n for n in r["notes"])
    if query == "203.0.113.21":
        assert "No source has observed the address itself" in basis


def test_the_mac_in_an_ipam_record_brings_its_endpoint_or_device(storage):
    conn, settings = storage
    from patchbay import db
    # the MAC is a host that sources know at another address
    db.upsert_endpoint(conn, mac=STORAGE_MAC, source="opnsense", ip="192.0.2.170",
                       hostname="vault")
    r = find.find(conn, settings, "203.0.113.21")
    assert [(e["mac"], e["ip"]) for e in r["endpoints"]] == [(STORAGE_MAC, "192.0.2.170")]
    assert len(_basis(r)) == 1 and not any("isn't one" in n for n in r["notes"])
    # also when no switch reports the MAC
    conn.execute("DELETE FROM fdb WHERE mac = ?", (STORAGE_MAC,))
    assert _macs(find.find(conn, settings, "203.0.113.21")) == {STORAGE_MAC}
    # or a device's own port
    conn.execute("DELETE FROM endpoints WHERE mac = ?", (STORAGE_MAC,))
    _port(conn, "nas1", STORAGE_MAC)
    r = find.find(conn, settings, "203.0.113.21")
    assert [(d["name"], d["interface"], d["matched"]) for d in r["devices"]] == [
        ("nas1", "lan9", "interface MAC, from IPAM")]
    assert len(_basis(r)) == 1 and any("vault.example.net, isn't one" in n for n in r["notes"])
    _ipam(conn, "203.0.113.21", "nas1", STORAGE_MAC)
    r = find.find(conn, settings, "203.0.113.21")
    assert _basis(r) and not any("isn't one" in n for n in r["notes"])


def test_an_unnamed_mac_is_the_host_that_ipam_names(storage):
    # the NAS's storage port: only IPAM says whose it is, as on Routed
    conn, settings = storage
    _ipam(conn, "203.0.113.21", "storage-old", STORAGE_MAC)      # an alias of nas1
    for q in ("203.0.113.21", STORAGE_MAC):
        r = find.find(conn, settings, q)
        assert r["maps"] == {"topology": ["nas1"], "routed": ["nas1"]}, q
        assert any("The maps draw nas1: only IPAM gives the MAC address that name" in n
                   for n in r["notes"]), q
    # an outdated second record isn't about the address
    _host(conn, CAM_MAC, "192.0.2.160", "cam1", "cam1")
    _ipam(conn, "203.0.113.9", "cam1", STORAGE_MAC)
    r = find.find(conn, settings, "203.0.113.21")
    assert r["maps"] == {"topology": ["nas1"], "routed": ["nas1"]}
    assert not any("cam1" in n for n in r["notes"])


def test_a_mac_that_a_device_owns_isnt_called_nameless(model):
    conn, settings = model
    _learned(conn, STORAGE_MAC)
    nameless = "A switch learned the MAC, but no source gives it a hostname"
    r = find.find(conn, settings, STORAGE_MAC)
    assert any(n.startswith(nameless) for n in r["notes"])
    # a guest that neither map draws
    conn.execute("INSERT INTO devices (name, role, parent, source) "
                 "VALUES ('vm7', 'vm', 'hyp1', 'vsphere')")
    _port(conn, "vm7", STORAGE_MAC)
    r = find.find(conn, settings, STORAGE_MAC)
    assert r["devices"] and r["maps"] == {"topology": [], "routed": []}
    assert not any(n.startswith(nameless) for n in r["notes"])


def test_a_port_of_a_device_isnt_drawn_under_ipams_name(storage):
    conn, settings = storage
    _port(conn, "edge1", STORAGE_MAC)
    _host(conn, CAM_MAC, "192.0.2.160", "vault")
    r = find.find(conn, settings, STORAGE_MAC)
    assert [d["name"] for d in r["devices"]] == ["edge1"]
    assert r["maps"] == {"topology": ["edge1"], "routed": ["edge1"]}


def test_the_maps_labels_in_a_sources_or_ipams_spelling(storage):
    # Routed labels a host with a private MAC as it is spelled
    conn, settings = storage
    conn.execute("UPDATE fdb SET vlan = 1 WHERE mac = ?", (STORAGE_MAC,))
    conn.execute("UPDATE ipam_addresses SET mac = ? WHERE ip = '203.0.113.21'", (STORAGE_MAC,))
    for q in ("vault", STORAGE_MAC):
        r = find.find(conn, settings, q)
        assert r["maps"]["routed"] == ["vault.example.net"], q
        # a search for the name needs no second note about it
        assert any("The maps draw" in n for n in r["notes"]) == (q != "vault"), q
    _host(conn, CAM_MAC, "192.0.2.160", "Vault.lan")
    for q in ("vault", CAM_MAC):
        r = find.find(conn, settings, q)
        assert _macs(r) == {CAM_MAC}, q
        assert r["maps"]["routed"] == ["Vault.lan", "vault.example.net"], q


@pytest.mark.parametrize("query", ["nas1", "192.0.2.21"])
def test_an_observed_device_ignores_the_mac_in_its_ipam_record(storage, query):
    conn, settings = storage
    conn.execute("DELETE FROM endpoints WHERE mac = ?", (NAS_MAC,))
    conn.execute("DELETE FROM address_sightings WHERE mac = ?", (NAS_MAC,))
    _ipam(conn, "192.0.2.21", "nas1", STORAGE_MAC)
    r = find.find(conn, settings, query)
    assert [d["name"] for d in r["devices"]] == ["nas1"]
    assert not _basis(r) and not r["endpoints"]


def test_ipams_name_for_a_device_isnt_the_holders(model):
    # no MAC of the NAS is known, and the camera took its other address
    conn, settings = model
    conn.execute("DELETE FROM endpoints WHERE mac = ?", (NAS_MAC,))
    conn.execute("DELETE FROM address_sightings WHERE mac = ?", (NAS_MAC,))
    _host(conn, CAM_MAC, "192.0.2.160", "Porch camera")
    _ipam(conn, "192.0.2.160", "nas1")
    r = find.find(conn, settings, "nas1")
    assert [d["name"] for d in r["devices"]] == ["nas1"]
    assert not (r["endpoints"] or r["notes"])


def test_two_macs_that_ipam_records_for_a_name_are_both_found(storage):
    # one holds its address; a switch learns the other on an isolated VLAN
    conn, settings = storage
    _host(conn, CAM_MAC, "192.0.2.160", "Closet box")
    _ipam(conn, "192.0.2.160", "vault", CAM_MAC)
    r = find.find(conn, settings, "vault")
    assert _macs(r) == {CAM_MAC} and {f["mac"] for f in r["mac_table"]} == {STORAGE_MAC}
    assert (f"{CAM_MAC} (192.0.2.160), {STORAGE_MAC} (203.0.113.21) comes from IPAM"
            in _basis(r)[0])


def test_no_note_leaves_out_a_mac_that_the_answer_has(storage):
    # both MACs are ports of one device: the record's, and the holder's
    conn, settings = storage
    _host(conn, CAM_MAC, "203.0.113.21", "Closet box")
    r = find.find(conn, settings, "vault")
    assert any(f"leaves {CAM_MAC} out" in n for n in r["notes"])
    _port(conn, "nas1", STORAGE_MAC)
    _port(conn, "nas1", CAM_MAC, "lan8")
    _learned(conn, CAM_MAC, "e1/0/6")
    r = find.find(conn, settings, "vault")
    assert {f["mac"] for f in r["mac_table"]} == {STORAGE_MAC, CAM_MAC}
    assert not any("out, because" in n for n in r["notes"])


def test_an_ipam_record_with_the_mac_of_one_host_and_the_name_of_another(storage):
    conn, settings = storage
    _host(conn, STORAGE_MAC, "192.0.2.170", "vault")
    _ipam(conn, "203.0.113.21", "nas1", STORAGE_MAC)
    r = find.find(conn, settings, "203.0.113.21")
    assert _macs(r) == {STORAGE_MAC} and not (r["devices"] or r["links"])
    assert r["maps"] == {"topology": [], "routed": ["vault"]}
    doubt = "IPAM's name for the address, nas1, isn't one that a source gives"
    assert any(n.startswith(doubt) for n in r["notes"])
    # the MAC's other records aren't about the address
    _ipam(conn, "203.0.113.9", "cam1", STORAGE_MAC)
    r = find.find(conn, settings, "203.0.113.21")
    assert not any("cam1" in n for n in r["notes"])
    # its DHCP hostname is one
    conn.execute("DELETE FROM devices WHERE name = 'nas1'")
    _host(conn, STORAGE_MAC, "192.0.2.170", "vault", "nas1")
    r = find.find(conn, settings, "203.0.113.21")
    assert _basis(r) and not any(n.startswith(doubt) for n in r["notes"])


def test_an_observed_address_ignores_the_mac_in_its_ipam_record(storage):
    # another host holds the address now: what is observed wins
    conn, settings = storage
    _host(conn, CAM_MAC, "203.0.113.21", "Porch camera")
    r = find.find(conn, settings, "203.0.113.21")
    assert _macs(r) == {CAM_MAC} and not r["mac_table"] and not _basis(r)


def test_a_devices_address_brings_no_other_address_of_the_port(storage):
    # the address is on a port whose MAC is also an endpoint elsewhere
    conn, settings = storage
    _host(conn, STORAGE_MAC, "192.0.2.170", "vault")
    _port(conn, "nas1", STORAGE_MAC)
    conn.execute("UPDATE interfaces SET ip = '203.0.113.21/24' WHERE name = 'lan9'")
    r = find.find(conn, settings, "203.0.113.21")
    assert [d["matched"] for d in r["devices"]] == ["interface address"]
    assert not (r["endpoints"] or _basis(r))


@pytest.mark.parametrize("mac", [None, "", "00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff",
                                 "n/a", "02:d3:00:00:0d:99"])
def test_an_ipam_record_without_a_mac_that_a_source_sees(storage, mac):
    conn, settings = storage
    conn.execute("INSERT INTO fdb (device, interface, mac, source) "
                 "VALUES ('edge1', 'e1/0/7', '00:00:00:00:00:00', 'librenms')")
    _ipam(conn, "203.0.113.22", "paper-only", mac)
    _ipam(conn, "192.0.2.21", "nas1", mac)          # the same MAC, another host
    for q in ("203.0.113.22", "paper-only"):
        r = find.find(conn, settings, q)
        assert not (r["devices"] or r["endpoints"] or r["mac_table"]), q
        assert r["maps"] == {"topology": [], "routed": []}, q
        (note,) = r["notes"]
        assert note.startswith("Only IPAM records it"), q


def test_an_address_without_its_own_name_takes_the_endpoint_rows(model):
    # a name IPAM lent the endpoint row (#215) is a fallback like any other
    conn, settings = model
    _second_address(conn)
    conn.execute("DELETE FROM ipam_addresses WHERE ip = '198.51.100.40'")
    conn.execute("UPDATE endpoints SET hostname_lent = 1 WHERE mac = ?", (NAS_MAC,))
    r = find.find(conn, settings, "198.51.100.40")
    assert [e["hostname"] for e in r["endpoints"]] == ["nas1"]


def test_a_bridge_takes_no_address_behind_it(model):
    # a Wi-Fi bridge's MAC answers ARP for the speaker behind it; the
    # speaker's lease holds that address, as drift judges (#198)
    from patchbay import db
    conn, settings = model
    bridge, speaker = "02:d3:00:00:0b:01", "02:d3:00:00:0b:02"
    db.upsert_endpoint(conn, mac=speaker, source="opnsense", ip="192.0.2.220",
                       hostname="speaker")
    db.upsert_endpoint(conn, mac=bridge, source="opnsense", ip="192.0.2.210",
                       hostname="bridge")
    db.save_sightings(conn, source="opnsense", kind="arp",
                      rows=[(bridge, "192.0.2.210"), (bridge, "192.0.2.220")])
    db.save_sightings(conn, source="opnsense", kind="lease", rows=[
        (bridge, "192.0.2.210", "bridge"), (speaker, "192.0.2.220", "speaker")])
    r = find.find(conn, settings, "192.0.2.220")
    assert [(e["mac"], e["hostname"]) for e in r["endpoints"]] == [(speaker, "speaker")]
    r = find.find(conn, settings, bridge)
    assert [e["ip"] for e in r["endpoints"]] == ["192.0.2.210"]


def test_a_previous_holders_sighting_is_not_listed(model):
    # the address moved to another MAC: the old sighting waits out its
    # TTL, but the address is the new holder's
    from patchbay import db
    conn, settings = model
    old, new = "02:d3:00:00:0c:01", "02:d3:00:00:0c:02"
    db.upsert_endpoint(conn, mac=old, source="opnsense", ip="192.0.2.230")
    db.save_sightings(conn, source="opnsense", kind="arp",
                      rows=[(old, "192.0.2.230"), (old, "192.0.2.231")])
    conn.execute("UPDATE address_sightings SET last_seen = last_seen - 86400")
    db.save_sightings(conn, source="opnsense", kind="arp", rows=[(new, "192.0.2.231")])
    r = find.find(conn, settings, old)
    assert [e["ip"] for e in r["endpoints"]] == ["192.0.2.230"]


def test_a_mac_only_sighted_has_no_placement(model):
    from patchbay import db
    conn, settings = model
    db.save_sightings(conn, source="opnsense", kind="arp",
                      rows=[("02:d3:00:00:0e:01", "192.0.2.240")])
    r = find.find(conn, settings, "192.0.2.240")
    assert [(e["mac"], e["device"], e["stale"]) for e in r["endpoints"]] == [
        ("02:d3:00:00:0e:01", None, None)]


def test_routed_drawn_names_covers_every_box():
    graph = {"routers": [{"name": "fw1"}], "hosts": [{"name": "nas1"}],
             "rails": [{"host_names": ["printer", "192.0.2.99"]}],
             "hypervisors": [{"name": "hyp1", "guests": [{"name": "vm-db1"}],
                              "groups": {"v20": ["vm-web1"]}}],
             "aps": [{"name": "ap-den", "groups": {"v40": ["phone"]}}]}
    assert routed.drawn_names(graph) == {
        "fw1", "nas1", "printer", "192.0.2.99", "hyp1", "vm-db1", "vm-web1",
        "ap-den", "phone"}


def test_mac_table_rows_on_a_down_port_are_residue(model):
    # a powered-off host: its switch port is down, but the switch still
    # lists the MAC there until its own aging timer drops it
    conn, settings = model
    conn.execute("UPDATE interfaces SET oper_status = 'down' WHERE name = 'e1/0/10' "
                 "AND device_id = (SELECT id FROM devices WHERE name = 'edge1')")
    r = find.find(conn, settings, NAS_MAC)
    assert [(f["device"], f["interface"], f["residue"]) for f in r["mac_table"]] == [
        ("edge1", "e1/0/10", "port_down")]
    assert any("residue" in n and "port_down" in n for n in r["notes"])


def test_mac_table_rows_on_a_mirror_port_are_residue(model):
    conn, settings = model
    conn.execute("INSERT INTO port_roles (device, interface, role, detail, source) "
                 "VALUES ('core1', 'span9', 'monitor-dst', 'session 2', 'config')")
    conn.execute("INSERT INTO fdb (device, interface, mac, source) "
                 "VALUES ('core1', 'span9', ?, 'librenms')", (NAS_MAC,))
    r = find.find(conn, settings, NAS_MAC)
    marks = {(f["device"], f["interface"]): f["residue"] for f in r["mac_table"]}
    assert marks == {("edge1", "e1/0/10"): None, ("core1", "span9"): "mirror_port"}
    assert any("mirror_port" in n for n in r["notes"])


def test_live_mac_table_rows_carry_no_residue_or_note(model):
    conn, settings = model
    r = find.find(conn, settings, NAS_MAC)
    assert all(f["residue"] is None for f in r["mac_table"])
    assert not any("residue" in n for n in r["notes"])


@pytest.mark.parametrize("gone", [
    "status = 'down'", "status = 'notResponding'", "last_seen = last_seen - 7300"])
def test_mac_table_rows_of_a_switch_that_is_gone_are_residue(model, gone):
    # #280: the routed view ignores them by the same rule (#272)
    conn, settings = model
    conn.execute(f"UPDATE devices SET {gone} WHERE name = 'edge1'")
    r = find.find(conn, settings, NAS_MAC)
    assert [(f["device"], f["interface"], f["residue"]) for f in r["mac_table"]] == [
        ("edge1", "e1/0/10", "switch_gone")]
    assert any("switch_gone" in n and "2 hours" in n for n in r["notes"])
    assert NAS_MAC not in routed._learned_vlans(conn)
    # the port's own reason stands
    conn.execute("UPDATE interfaces SET oper_status = 'down' WHERE name = 'e1/0/10'")
    r = find.find(conn, settings, NAS_MAC)
    assert [f["residue"] for f in r["mac_table"]] == ["port_down"]


def test_a_switch_between_up_and_down_is_not_gone(model):
    conn, settings = model
    conn.execute("UPDATE devices SET status = 'provisioning' WHERE name = 'edge1'")
    r = find.find(conn, settings, NAS_MAC)
    assert [f["residue"] for f in r["mac_table"]] == [None]


def test_a_switch_that_is_gone_says_nothing_about_where_a_mac_is(model):
    """Neither that the MAC is behind a device, when only leftover entries
    say so, nor that it has no port of its own, when a leftover entry has."""
    conn, settings = model
    behind = lambda q: [n for n in find.find(conn, settings, q)["notes"]
                        if "behind that device" in n]
    assert behind("printer")
    conn.execute("UPDATE devices SET status = 'down' WHERE name = 'edge1'")
    assert not behind("printer")
    # core1 is up and learns the host's MAC on its cable to edge1
    mac = "02:d3:00:00:0e:07"
    uplink = conn.execute(
        "SELECT CASE a_device WHEN 'core1' THEN a_interface ELSE b_interface END FROM links "
        "WHERE 'core1' IN (a_device, b_device) AND 'edge1' IN (a_device, b_device)"
        ).fetchone()[0]
    conn.execute("INSERT INTO fdb (device, interface, mac) VALUES ('core1', ?, ?)",
                 (uplink, mac))
    assert behind(mac) and "(edge1)" in behind(mac)[0]
    # an entry on a down port is no port of its own
    conn.execute("INSERT INTO fdb (device, interface, mac) VALUES ('core1', '1/0/20', ?)",
                 (mac,))
    conn.execute("UPDATE interfaces SET oper_status = 'down' WHERE name = '1/0/20'")
    assert behind(mac)
    conn.execute("INSERT INTO fdb (device, interface, mac) VALUES ('edge1', 'e1/0/20', ?)",
                 (mac,))
    assert not behind(mac)


def test_find_and_the_normalizer_read_one_residue_rule(model, monkeypatch):
    # find asks normalize.residue_ports, the function endpoint placement
    # uses, so a change to the rule reaches both
    from patchbay import normalize
    conn, settings = model
    ports = normalize.residue_ports(conn)
    assert ports[("core1", "1/0/24")] == "mirror_port"
    assert ("edge1", "e1/0/10") not in ports
    monkeypatch.setattr(find, "residue_ports",
                        lambda c: {("edge1", "e1/0/10"): normalize.PORT_DOWN})
    r = find.find(conn, settings, NAS_MAC)
    assert r["mac_table"][0]["residue"] == "port_down"


def _poll_started(conn, ts):
    from patchbay import db
    db.save_last_poll(conn, ["[ok]   test"], started=ts)


CLIENT_MAC = "02:d3:00:00:02:f8"   # laptop-kay, a wireless client of ap-den


def _place_nas(conn, interface):
    """Place the NAS on an edge1 port, as fdb placement would have."""
    conn.execute("UPDATE endpoints SET device = 'edge1', interface = ? "
                 "WHERE mac = ?", (interface, NAS_MAC))


def test_endpoint_no_source_reported_since_the_last_poll_is_stale(model):
    # a client UniFi stopped reporting three days ago: its row waits out
    # ENDPOINT_TTL on the AP it was last seen on
    from patchbay import db
    conn, settings = model
    _poll_started(conn, db.now() - 120)
    conn.execute("UPDATE endpoints SET last_seen = ? WHERE mac = ?",
                 (db.now() - 3 * 86400, CLIENT_MAC))
    r = find.find(conn, settings, CLIENT_MAC)
    assert [(e["device"], e["stale"]) for e in r["endpoints"]] == [("ap-den", True)]
    assert any("stale" in n and "7 days" in n for n in r["notes"])


def test_endpoint_the_last_poll_saw_is_not_stale(model):
    from patchbay import db
    conn, settings = model
    _poll_started(conn, db.now() - 120)
    r = find.find(conn, settings, CLIENT_MAC)
    assert [e["stale"] for e in r["endpoints"]] == [False]
    assert not any("stale" in n for n in r["notes"])
    # a wired placement the switch still confirms on that port
    _place_nas(conn, "e1/0/10")
    r = find.find(conn, settings, NAS_MAC)
    assert [(e["interface"], e["stale"]) for e in r["endpoints"]] == [("e1/0/10", False)]
    assert not any("stale" in n for n in r["notes"])


def test_a_row_with_no_placement_is_never_stale(model):
    # the demo NAS's ARP row names no port (its port carries a declared
    # cable): there is no placement to doubt, however old the row
    from patchbay import db
    conn, settings = model
    _poll_started(conn, db.now() - 120)
    conn.execute("UPDATE endpoints SET last_seen = ? WHERE mac = ?",
                 (db.now() - 3 * 86400, NAS_MAC))
    r = find.find(conn, settings, NAS_MAC)
    assert [(e["device"], e["stale"]) for e in r["endpoints"]] == [(None, None)]
    assert not any("stale" in n for n in r["notes"])


def test_staleness_is_unknown_without_a_recorded_poll_start(model):
    # records from a version that saved neither the poll's start nor each
    # source's last success (#183): say nothing
    import json

    from patchbay import db
    conn, settings = model
    db.set_state(conn, "last_poll", json.dumps({"ts": db.now(), "lines": []}))
    conn.execute("DELETE FROM app_state WHERE key = ?", (db.SOURCE_SUCCESS,))
    assert db.last_poll_started(conn) is None and db.last_poll_ts(conn)
    r = find.find(conn, settings, CLIENT_MAC)
    assert [e["stale"] for e in r["endpoints"]] == [None]


def test_a_carried_forward_poll_start_judges_nothing(model):
    # #203: with no per-source start to judge by, the fallback is the last
    # complete poll's start. While one collector keeps failing, every poll
    # since is partial and that start stays days old: a row seen after it
    # may have gone missing in any poll since, so the flag says nothing
    from patchbay import db
    conn, settings = model
    # a database from before #183: no source's own start on record
    conn.execute("DELETE FROM app_state WHERE key IN (?, ?)",
                 (db.SOURCE_SUCCESS, db.CONFIGURED_SOURCES))
    conn.execute("DELETE FROM raw_payloads")
    _poll_started(conn, db.now() - 3 * 86400)
    conn.execute("UPDATE endpoints SET last_seen = ? WHERE mac = ?",
                 (db.now() - 2 * 86400, CLIENT_MAC))
    assert [e["stale"] for e in find.find(conn, settings, CLIENT_MAC)["endpoints"]] \
        == [False]
    db.save_last_poll(conn, ["[fail] unifi: timed out"])      # a failed poll
    assert db.last_poll_started(conn) == pytest.approx(db.now() - 3 * 86400, abs=5)
    assert not db.last_poll_was_complete(conn)
    assert [e["stale"] for e in find.find(conn, settings, CLIENT_MAC)["endpoints"]] \
        == [None]
    # a row older than that start is stale still: that poll looked
    conn.execute("UPDATE endpoints SET last_seen = ? WHERE mac = ?",
                 (db.now() - 4 * 86400, CLIENT_MAC))
    assert [e["stale"] for e in find.find(conn, settings, CLIENT_MAC)["endpoints"]] \
        == [True]
    conn.execute("UPDATE endpoints SET last_seen = ? WHERE mac = ?",
                 (db.now() - 2 * 86400, CLIENT_MAC))
    # the next complete poll judges again
    _poll_started(conn, db.now() - 60)
    assert [e["stale"] for e in find.find(conn, settings, CLIENT_MAC)["endpoints"]] \
        == [True]


def test_endpoint_judged_against_its_own_sources_last_success(model):
    # #183: a source's own successful collection that began after the row
    # was last written looked and did not see it; another source failing
    # for days (the frozen last complete poll) no longer decides it
    from patchbay import db
    conn, settings = model
    _poll_started(conn, db.now() - 3 * 86400)
    conn.execute("UPDATE endpoints SET last_seen = ? WHERE mac = ?",
                 (db.now() - 2 * 86400, CLIENT_MAC))
    db.record_source_success(conn, "unifi", db.now() - 120)
    r = find.find(conn, settings, CLIENT_MAC)
    assert [e["stale"] for e in r["endpoints"]] == [True]
    # seen by that collection: not stale
    conn.execute("UPDATE endpoints SET last_seen = ? WHERE mac = ?",
                 (db.now() - 60, CLIENT_MAC))
    r = find.find(conn, settings, CLIENT_MAC)
    assert [e["stale"] for e in r["endpoints"]] == [False]


def test_endpoint_of_a_stale_source_is_unknown(model):
    # its source has failed for days: its silence says nothing either way
    from patchbay import db
    conn, settings = model
    _poll_started(conn, db.now() - 3 * 86400)
    db.record_source_success(conn, "unifi", db.now() - 3 * 86400 - 60,
                             db.now() - 3 * 86400)
    conn.execute("DELETE FROM raw_payloads WHERE source = 'unifi'")
    conn.execute("UPDATE endpoints SET last_seen = ? WHERE mac = ?",
                 (db.now() - 2 * 86400, CLIENT_MAC))
    r = find.find(conn, settings, CLIENT_MAC)
    assert [e["stale"] for e in r["endpoints"]] == [None]


def test_mac_table_placement_judged_against_the_collectors_feeding_it(model):
    # a placement the normalizer made from the MAC tables (source fdb) is
    # judged against the collectors that fill them, not the frozen start
    # of the last complete poll
    from patchbay import db
    conn, settings = model
    _poll_started(conn, db.now() - 3 * 86400)
    conn.execute("UPDATE fdb SET source = 'librenms'")
    conn.execute("UPDATE endpoints SET source = 'fdb', last_seen = ? WHERE mac = ?",
                 (db.now() - 2 * 86400, NAS_MAC))
    _place_nas(conn, "e1/0/10")
    db.record_source_success(conn, "librenms", db.now() - 120)
    r = find.find(conn, settings, NAS_MAC)
    assert [e["stale"] for e in r["endpoints"]] == [True]
    # LibreNMS failing for days: its leftover MAC table proves nothing
    db.record_source_success(conn, "librenms", db.now() - 2 * 86400 - 60,
                             db.now() - 2 * 86400)
    conn.execute("DELETE FROM raw_payloads WHERE source = 'librenms'")
    r = find.find(conn, settings, NAS_MAC)
    assert [e["stale"] for e in r["endpoints"]] == [None]


def test_endpoint_its_switch_learns_elsewhere_is_stale(model):
    # an ARP source keeps the row's last_seen fresh, but edge1 now learns
    # the MAC only on another port: the placement is outdated all the same
    from patchbay import db
    conn, settings = model
    _poll_started(conn, db.now() - 120)
    _place_nas(conn, "e1/0/8")
    r = find.find(conn, settings, NAS_MAC)
    assert [(e["interface"], e["stale"]) for e in r["endpoints"]] == [("e1/0/8", True)]
    assert [f["interface"] for f in r["mac_table"]] == ["e1/0/10"]
    assert any("only on other ports" in n for n in r["notes"])


def test_a_placement_the_normalizer_withdrew_is_not_stale(model):
    # the normalizer reads the same rule and withdraws the placement
    # (#164): afterwards there is no placement to doubt
    from patchbay import db
    from patchbay.normalize import normalize
    conn, settings = model
    _poll_started(conn, db.now() - 120)
    _place_nas(conn, "e1/0/8")
    assert [e["stale"] for e in find.find(conn, settings, NAS_MAC)["endpoints"]] == [True]
    normalize(conn, declared_links=demo.DECLARED_LINKS)
    r = find.find(conn, settings, NAS_MAC)
    assert [(e["device"], e["stale"]) for e in r["endpoints"]] == [(None, None)]
    assert not any("stale" in n for n in r["notes"])


def test_the_elsewhere_rule_needs_a_real_port_of_the_device(model):
    # an AP client's row names its SSID where a port would be; the AP's own
    # bridge table learning the client on its uplink says nothing about it
    from patchbay import db
    conn, settings = model
    _poll_started(conn, db.now() - 120)
    conn.execute("INSERT INTO fdb (device, interface, mac, source) "
                 "VALUES ('ap-den', 'eth0', ?, 'librenms')", (CLIENT_MAC,))
    r = find.find(conn, settings, CLIENT_MAC)
    assert [(e["interface"], e["stale"]) for e in r["endpoints"]] == [("HouseNet", False)]
    # likewise a port name the switch doesn't have
    _place_nas(conn, "e1/0/99")
    r = find.find(conn, settings, NAS_MAC)
    assert [e["stale"] for e in r["endpoints"]] == [False]


def test_a_placement_its_switch_confirms_is_not_stale(model):
    # edge1 still learns the MAC on the placed port; a second entry on a
    # mirror port is no sighting and changes nothing
    from patchbay import db
    conn, settings = model
    _poll_started(conn, db.now() - 120)
    conn.execute("INSERT INTO port_roles (device, interface, role, detail, source) "
                 "VALUES ('edge1', 'e1/0/8', 'monitor-dst', 'session 2', 'config')")
    conn.execute("INSERT INTO fdb (device, interface, mac, source) "
                 "VALUES ('edge1', 'e1/0/8', ?, 'librenms')", (NAS_MAC,))
    _place_nas(conn, "e1/0/10")
    r = find.find(conn, settings, NAS_MAC)
    assert [e["stale"] for e in r["endpoints"]] == [False]
    # with only the mirror entry left, edge1 confirms nothing either way
    conn.execute("DELETE FROM fdb WHERE mac = ? AND interface = 'e1/0/10'", (NAS_MAC,))
    r = find.find(conn, settings, NAS_MAC)
    assert [e["stale"] for e in r["endpoints"]] == [False]


# --- the poll start, end to end ------------------------------------------------
# find's stale rule holds only if every row a poll refreshes has a last_seen
# at or after the start the poll records, and if a poll that didn't run
# every source records none

FRESH_MAC, OLD_MAC = "02:5e:00:00:0f:01", "02:5e:00:00:0f:02"


class _Writes:
    """A collector that reports one endpoint on sw1 port p1, for a source that
    has no poll of its own, so only a complete poll can judge its rows."""
    def collect(self, settings, conn):
        from patchbay import db
        with db.writing_as("stub"):
            db.upsert_device(conn, name="sw1", source="stub", role="switch")
            db.upsert_endpoint(conn, mac=FRESH_MAC, source="stub",
                               device="sw1", interface="p1")
        return "1 endpoint"


class _Fails:
    def collect(self, settings, conn):
        raise RuntimeError("source unreachable")


@pytest.fixture()
def polled_db(clean_env, tmp_path):
    """A schema'd database holding one endpoint no source reports any more."""
    from patchbay import db
    with db.connect(str(tmp_path / "test.db")) as c:
        db.init(c)
        db.upsert_endpoint(c, mac=OLD_MAC, source="stub", device="sw1", interface="p2")
        c.execute("UPDATE endpoints SET last_seen = ? WHERE mac = ?",
                  (db.now() - 86400, OLD_MAC))
    return tmp_path / "test.db"


def _stale(path):
    from patchbay import db
    with db.connect(str(path)) as c:
        return {m: find.find(c, load_settings(), m)["endpoints"][0]["stale"]
                for m in (FRESH_MAC, OLD_MAC)}


def _started(path):
    from patchbay import db
    with db.connect(str(path)) as c:
        return db.last_poll_started(c)


def _cli_poll(monkeypatch, collectors, source=None):
    import argparse

    from patchbay import cli
    monkeypatch.setattr(cli, "available", lambda s: collectors)
    return cli.cmd_poll(argparse.Namespace(source=source))


def _ops_poll(monkeypatch, collectors, source=None):
    from fastapi.testclient import TestClient

    import patchbay.web as web
    from patchbay import collectors as mod
    monkeypatch.setattr(mod, "available", lambda s: collectors)
    r = TestClient(web.app).post("/ops/poll" + (f"?source={source}" if source else ""))
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("poll", [_cli_poll, _ops_poll])
def test_a_full_poll_vouches_for_what_it_refreshed(polled_db, monkeypatch, poll):
    poll(monkeypatch, {"fresh": _Writes()})
    assert _stale(polled_db) == {FRESH_MAC: False, OLD_MAC: True}


@pytest.mark.parametrize("poll", [_cli_poll, _ops_poll])
def test_a_one_source_poll_keeps_the_previous_start(polled_db, monkeypatch, poll):
    poll(monkeypatch, {"fresh": _Writes()})
    first = _started(polled_db)
    # the other source never ran, so its rows must not turn stale
    poll(monkeypatch, {"fresh": _Writes(), "other": _Writes()},
         source=["fresh"] if poll is _cli_poll else "fresh")
    assert _started(polled_db) == first


@pytest.mark.parametrize("poll", [_cli_poll, _ops_poll])
def test_a_poll_with_a_failed_source_keeps_the_previous_start(polled_db, monkeypatch,
                                                               poll):
    poll(monkeypatch, {"fresh": _Writes()})
    first = _started(polled_db)
    poll(monkeypatch, {"fresh": _Writes(), "broken": _Fails()})
    assert _started(polled_db) == first
    # #203: older than that start is still stale; newer, nobody can say
    # from a poll that didn't look everywhere
    assert _stale(polled_db) == {FRESH_MAC: None, OLD_MAC: True}


def test_no_complete_poll_means_staleness_is_unknown(polled_db, monkeypatch):
    _cli_poll(monkeypatch, {"fresh": _Writes(), "broken": _Fails()})
    assert _started(polled_db) is None
    assert _stale(polled_db) == {FRESH_MAC: None, OLD_MAC: None}


@pytest.mark.parametrize("stored, want", [
    (None, (None, None)),
    ("192.0.2.1", ("192.0.2.1", None)),
    ("192.0.2.1/24", ("192.0.2.1", None)),          # no prefix
    ("2001:db8::1/64", ("2001:db8::1", None)),
    ("fe80::1%em0", ("fe80::1", None)),              # no zone
    ("fw1.example.net", (None, "fw1.example.net")),  # a name, never resolved
])
def test_split_mgmt_gives_a_bare_address_or_a_hostname(stored, want):
    """#172: mgmt_ip in an answer is always a bare IP address."""
    assert find.split_mgmt(stored) == want


@pytest.mark.parametrize("gone", [True, False])
def test_find_survives_a_poll_that_commits_between_its_reads(model, monkeypatch, gone):
    """find doesn't read in one transaction, so the holders can lack an address
    that the sightings had, or have a name that they didn't."""
    from patchbay import attention, db
    conn, settings = model
    conn.execute("INSERT INTO address_sightings (mac, ip, kind, source, last_seen) "
                 "VALUES (?, '192.0.2.222', ?, 'opnsense', ?)",
                 (NAS_MAC, db.SIGHTING_KINDS[0], db.now()))
    conn.execute("UPDATE address_sightings SET hostname = NULL")
    real = attention.address_holders

    def later(c):
        if gone:
            return {}
        return {ip: {**h, "reported_hostname": "renamed.example.net"}
                for ip, h in real(c).items()}
    monkeypatch.setattr(attention, "address_holders", later)
    assert find.find(conn, settings, NAS_MAC)["endpoints"][0]["ip"] == "192.0.2.21"


def test_find_lists_an_aged_mac_table_entry_with_its_age(model):
    """#429: an entry that the switch stopped reporting stays in the answer,
    with when it was last seen, and a note says it places no VLAN."""
    from datetime import datetime, timedelta, timezone
    conn, settings = model
    seen = (datetime.now(timezone.utc) - timedelta(days=5, hours=1)).isoformat()
    conn.execute("UPDATE fdb SET seen_at = ?, aged = 1 WHERE mac = ?",
                 (seen, NAS_MAC))
    r = find.find(conn, settings, NAS_MAC)
    row = r["mac_table"][0]
    assert (row["aged"], row["age_days"], row["last_seen"]) == (True, 5, seen)
    assert any("edge1 e1/0/10 (last seen 5 days ago)" in n for n in r["notes"])
    # an entry that carries no time still lists, without an age
    conn.execute("UPDATE fdb SET seen_at = NULL, aged = 0 WHERE mac = ?", (NAS_MAC,))
    row = find.find(conn, settings, NAS_MAC)["mac_table"][0]
    assert (row["aged"], row["age_days"], row["last_seen"]) == (False, None, None)
