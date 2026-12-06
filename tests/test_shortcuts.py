"""Shortcuts to Settings (ADR-0005, build step 4): where each page offers one,
what its link fills in, and what a link can't do."""

import html
import json
import re
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from patchbay import db as pdb, settings_view as view, shortcuts
from patchbay.config import environment, load_settings
from patchbay.normalize import normalize
from tests.test_settings import client, history, path, put, settings_toml, stored  # noqa: F401
from tests.test_settings_page import HOSTILE, shown

G = 10**9


def port(c, device, name, speed=G):
    did = c.execute("SELECT id FROM devices WHERE name = ?", (device,)).fetchone()[0]
    pdb.upsert_interface(c, device_id=did, name=name, oper_status="up", speed_bps=speed)


def link(c, a, ai, b, bi, source="lldp"):
    pdb.upsert_link(c, a_device=a, a_interface=ai, b_device=b, b_interface=bi, source=source)


@pytest.fixture()
def net(path):
    """Two switches, a server, and a firewall VM. core1's ports, from 1: a
    cable to edge1 that LLDP reports, one to a name that is no device, a free
    one, one that leads to an unmanaged switch, and one to the server."""
    with pdb.connect(path) as c:
        pdb.init(c)
        for name, role in (("core1", "switch"), ("edge1", "switch"), ("hyp1", "hypervisor"),
                           ("fw1", "firewall")):
            pdb.upsert_device(c, name=name, source="test", role=role, status="up",
                              parent="hyp1" if name == "fw1" else None)
        for n in range(1, 6):
            port(c, "core1", f"1/0/{n}", None if n == 3 else G)
        port(c, "core1", "Vlan20")
        port(c, "edge1", "e1")
        port(c, "hyp1", "vmnic0")
        port(c, "fw1", "vmx0", 10 * G)
        link(c, "core1", "1/0/1", "edge1", "e1")
        link(c, "core1", "1/0/2", "SN12345", "?")
        pdb.upsert_device(c, name="unmanaged@core1:1/0/4", source="inference",
                          role="unmanaged-switch", status="up")
        link(c, "core1", "1/0/4", "unmanaged@core1:1/0/4", "?", "fdb-inference")
        link(c, "core1", "1/0/5", "hyp1", "vmnic0", "vsphere-hint")
        for vid, name in ((10, "lan"), (20, "servers")):
            c.execute("INSERT INTO vlans (vid, name, source) VALUES (?, ?, 'test')", (vid, name))
            c.execute("INSERT INTO device_vlans (device, vid, source) VALUES ('core1', ?, 'test')",
                      (vid,))
            pdb.upsert_subnet(c, cidr=f"198.18.{vid}.0/24", source="test", vlan=vid,
                              description=name)
        for n, host in ((1, "tv.example.net"), (2, "hyp1.example.net"), (3, None)):
            mac = f"02:00:00:00:00:0{n}"
            pdb.upsert_endpoint(c, mac=mac, source="test", ip=f"198.18.10.{n}", hostname=host,
                                device="core1", interface="1/0/3")
        c.commit()
    return path


def made(path):
    with pdb.connect(path) as c:
        return shortcuts.for_page(c, environment())


def filled(link):
    """The setting that a shortcut opens, and what it fills in."""
    url = urlsplit(link["href"])
    q = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert url.path == "/settings" and not url.netloc
    asked = view.asked(q)
    assert asked, link          # the page understands every link that a page makes
    if "entry" in asked:
        return asked["setting"], asked["entry"]
    assert set(asked["inputs"]) == set(q) - {"add"}, "the page drops part of this link"
    return asked["setting"], asked["inputs"]


def on_device(client, name):
    """What a device page offers for itself, and for each port by its text."""
    body = client.get(f"/device/{name}").text
    ports = {html.unescape(m[1]): {x["text"]: filled(x) for x in json.loads(m[2])}
             for m in re.finditer(r'data-if="([^"]*)" data-shortcuts=\'([^\']*)\'', body)}
    return body, ports


def on_map(client, page):
    found = re.search(r"const SHORTCUTS = (.*);\n", client.get(page).text)[1]
    return json.loads(found)


# --- the Settings page reads a link ---------------------------------------------

def asked(client, query):
    body = client.get("/settings?" + (query if isinstance(query, str) else urlencode(query))).text
    [known] = re.findall(r'<script type="application/json" id="known">(.*?)</script>', body, re.S)
    return json.loads(known)["asked"]


def test_a_link_fills_in_what_you_were_looking_at(client, net):
    assert asked(client, {"add": "cables", "from.device": "core1", "from.port": "1/0/3"}) == {
        "setting": "cables", "inputs": {"from.device": "core1", "from.port": "1/0/3"}}
    assert asked(client, "") is None


def test_the_inputs_a_link_can_fill_exist():
    for name, inputs in view.LINKED.items():
        blank = {view.input_name(f, p) for f, field in view.TABLES[name].fields.items()
                 for p in field.input.parts}
        assert blank.issuperset(inputs), name


@pytest.mark.parametrize("query", [
    {"add": "sources", "address": "https://evil.example.net", "token": "x"},
    {"add": "sources", "source": "librenms"},
    {"show": "sources", "entry": "librenms"},
    {"add": "poll_interval", "value": "86400"}, {"add": "patch_panels", "pattern.text": "(a+)+#"},
    {"add": "components", "component": "a"}, {"add": "nothing"}, {"add": ""}, {"show": ""},
    {"add": "__proto__", "name": "x"}, {"address": "https://evil.example.net"}])
def test_a_link_reaches_no_source_or_other_setting(client, net, query):
    assert asked(client, query) is None
    assert "evil.example.net" not in client.get("/settings?" + urlencode(query)).text


def test_a_hostile_link_only_fills_inputs(client, net):
    """Someone is tricked into opening it."""
    before = stored(net), history(net)
    got = asked(client, {
        "add": "cables", "from.device": HOSTILE, "from.port": "x" * 5000, "to.device": "evil",
        "to.port": "1", "note": "approved", "id": "1", "back": "https://evil.example.net",
        "next": "//evil.example.net", "save": "1", "address": "https://evil.example.net"})
    assert got == {"setting": "cables", "inputs": {
        "from.device": HOSTILE, "from.port": "x" * view.LINKED_MAX}}
    body = client.get("/settings?" + urlencode({"add": "aliases", "name": HOSTILE})).text
    assert "<img src=x" not in body and "evil.example.net" not in body
    assert (stored(net), history(net)) == before        # opening it saved nothing


def test_the_way_back_is_a_page_of_this_site(client, net):
    """Nothing in the link chooses it: the script reads where you came from,
    and accepts only this origin's own pages."""
    script = client.get("/settings").text.split("function cameFrom")[1].split("function wayBack")[0]
    assert "from.origin === location.origin" in script and "URLSearchParams" not in script


def test_no_link_works_while_settings_cant_be_edited(client, path, clean_env, net):
    settings_toml(path, "[[cables]\n")
    assert asked(client, {"add": "cables", "from.device": "core1"}) is None
    assert made(path) is None
    body, ports = on_device(client, "core1")
    assert not ports and "/settings?" not in body
    for page in ("/topology", "/routed"):
        assert on_map(client, page) is None
    assert "/settings?" not in client.get("/alerts").text


def test_no_shortcuts_with_settings_that_cant_be_read(client, net):
    put(net, {"cables": [{"from": "core1:1/0/3", "to": "nas1"}]})
    assert made(net)
    with pdb.connect(net) as c:
        c.execute("UPDATE settings SET entry = '{'")
        c.commit()
    assert made(net) is None
    assert "/settings?" not in client.get("/device/core1").text


# --- a device ---------------------------------------------------------------------

def test_a_free_port_offers_a_cable_and_a_switch(client, net):
    _, ports = on_device(client, "core1")
    at = {"port.device": "core1", "port.port": "1/0/3"}
    assert ports["1/0/3"] == {       # its speed is unknown, so there is none to correct
        "Add a cable": ("cables", {"from.device": "core1", "from.port": "1/0/3"}),
        "Add an unmanaged switch": ("unmanaged_switches", at)}
    assert "Vlan20" not in ports


def test_a_reported_cable_wins_so_the_port_offers_none(client, net):
    _, ports = on_device(client, "core1")
    for name in ("1/0/1", "1/0/2", "1/0/5"):
        assert set(ports[name]) == {"Set the line's real speed"}, name
    _, ports = on_device(client, "fw1")     # a VM's NIC ends on a virtual switch
    assert set(ports["vmx0"]) == {"Set the line's real speed"}


def test_what_a_port_already_has_opens_its_entry(client, net):
    put(net, {"cables": [{"from": "core1.example.net:1/0/3", "to": "nas1:lan1"}],
              "unmanaged_switches": [{"port": "core1:1/0/4", "name": "desk"}],
              "capacities": [{"port": "core1:1/0/1", "capacity": "500M"}]})
    _, ports = on_device(client, "core1")
    ids = {n: shown(client, n)[0]["id"] for n in ("cables", "unmanaged_switches", "capacities")}
    assert ports["1/0/3"] == {"Change the cable": ("cables", ids["cables"])}
    assert ports["1/0/4"] == {
        "Change the unmanaged switch": ("unmanaged_switches", ids["unmanaged_switches"]),
        "Set the line's real speed": ("capacities", {"port.device": "core1", "port.port": "1/0/4"})}
    assert ports["1/0/1"]["Change the line's real speed"] == ("capacities", ids["capacities"])


def test_the_far_end_that_is_no_device(client, net):
    body, _ = on_device(client, "core1")
    assert "/settings?add=aliases&amp;name=SN12345" in body
    assert "/device/SN12345" not in body        # it has no page
    assert "name=edge1" not in body             # an alias doesn't merge two devices
    assert "/settings?add=aliases&amp;device=core1" in body
    with pdb.connect(net) as c:
        normalize(c, seed_aliases={"SN12345": "hyp1"})
        c.commit()
    body, _ = on_device(client, "core1")
    assert "SN12345" not in body


def test_a_name_that_an_entry_has_opens_the_entry(client, net):
    """The maps follow one alias, so a second one on its target does nothing,
    and one on the same name is refused."""
    put(net, {"aliases": [{"name": "TV", "device": "hpy1"}]})       # meant hyp1
    rid = shown(client, "aliases")[0]["id"]
    assert filled(topology(client, net)[0]["tv"]) == ("aliases", rid)      # before the poll
    with pdb.connect(net) as c:
        normalize(c, seed_aliases={"tv": "hpy1"})
        c.commit()
    assert filled(topology(client, net)[0]["hpy1"]) == ("aliases", rid)


def test_a_cable_reported_by_port_description_counts(client, net):
    with pdb.connect(net) as c:
        c.execute("UPDATE interfaces SET description = 'uplink to edge2' WHERE name = '1/0/3'")
        link(c, "core1", "uplink to edge2", "edge2", "e1")
        c.commit()
    assert "1/0/3" not in on_device(client, "core1")[1]


def test_the_cable_with_both_ports_known_wins(net):
    put(net, {"cables": [{"from": "core1:1/0/3", "to": "edge1"}, {"from": "edge1:e5", "to": "core1"},
                         {"from": "core1:1/0/4", "to": "edge1:e6"}]})
    s = made(net)
    ids = view.row_ids("cables", stored(net).doc["cables"])
    for a, b, rid in ((("core1", "?"), ("edge1", "e5"), ids[1]),
                      (("core1", "1/0/3"), ("edge1", "?"), ids[0]),
                      (("core1", "1/0/4"), ("edge1", "e6"), ids[2])):
        assert filled(s.cable(a, b)) == filled(s.cable(b, a)) == ("cables", rid)


def test_a_neighbor_named_like_a_method_keeps_its_link(client, net):
    with pdb.connect(net) as c:
        pdb.upsert_device(c, name="update", source="test", role="switch", status="up")
        link(c, "core1", "1/0/3", "update", "1")
        c.commit()
    assert '<a href="/device/update">update</a>' in on_device(client, "core1")[0]


def test_a_declared_cable_links_to_its_entry(client, net):
    put(net, {"cables": [{"from": "core1:1/0/3", "to": "nas1"}]})
    with pdb.connect(net) as c:
        normalize(c, declared_links=load_settings().links)
        c.commit()
    body, _ = on_device(client, "core1")
    rid = shown(client, "cables")[0]["id"]
    assert f'/settings?show=cables&amp;entry={rid}' in body
    assert "name=nas1" not in body              # a name that you chose


def test_naming_a_switch_keeps_the_way_back(client, net):
    body, _ = on_device(client, "unmanaged@core1:1/0/4")
    assert "name this switch" in body and "add=aliases" not in body
    with pdb.connect(net) as c:
        c.execute("UPDATE devices SET name = 'desk' WHERE role = 'unmanaged-switch'")
        c.execute("UPDATE links SET b_device = 'desk' WHERE source = 'fdb-inference'")
        c.commit()
    r = client.get("/device/unmanaged@core1:1/0/4", follow_redirects=False)
    assert r.is_redirect and r.headers["location"] == "/device/desk"


def test_names_from_the_network_stay_text(client, net):
    with pdb.connect(net) as c:
        port(c, "core1", HOSTILE)
        link(c, "core1", "1/0/3", HOSTILE, "?")
        pdb.upsert_endpoint(c, mac="02:00:00:00:00:09", source="test", ip="198.18.10.9",
                            hostname=HOSTILE, device="core1", interface="1/0/3")
        c.commit()
    body, _ = on_device(client, "core1")
    for text in (body, client.get("/topology").text, client.get("/routed").text):
        assert "<img src=x" not in text and "'</script>" not in text
    s = made(net)
    assert filled(s.same_device("a&add=sources#x=1 +%")) == (
        "aliases", {"name": "a&add=sources#x=1 +%"})


def test_a_device_whose_name_has_a_colon_has_no_port_shortcuts(client, net):
    """A port is stored as device:interface, so an entry can't name this one."""
    with pdb.connect(net) as c:
        pdb.upsert_device(c, name="02:00:00:00:00:aa", source="test", role="switch", status="up")
        port(c, "02:00:00:00:00:aa", "1")
        c.commit()
    assert on_device(client, "02:00:00:00:00:aa")[1] == {}


# --- the maps ------------------------------------------------------------------------

def topology(client, path):
    """Each link's shortcuts by its ends, and each node's."""
    import patchbay.web as web
    with pdb.connect(path) as c:
        graph = web.build_topology_graph(c, load_settings())
    offered = on_map(client, "/topology")
    assert len(offered["links"]) == len(graph["links"])
    return offered["nodes"], {
        frozenset((e["source"], e["target"])): {k: v for k, v in (s or {}).items() if v}
        for e, s in zip(graph["links"], offered["links"])}


def test_topology_offers_what_its_view_shows(client, net):
    nodes, links = topology(client, net)
    assert filled(nodes["tv"]) == ("aliases", {"name": "tv"})
    assert filled(nodes["unmanaged@core1:1/0/4"]) == (
        "unmanaged_switches", {"port.device": "core1", "port.port": "1/0/4"})
    assert not {"core1", "edge1", "hyp1"} & set(nodes)
    trunk = links[frozenset(("core1", "hyp1"))]
    at = {"port.device": "core1", "port.port": "1/0/5"}
    assert filled(trunk["vlan"]) == ("vlan_filters", at)
    assert "load" not in trunk      # the port's own page has it
    assert links[frozenset(("fw1", "hyp1"))] == {}          # a VM on its host is no cable
    put(net, {"vlan_filters": [{"port": "core1:1/0/5", "vlans": [10]}]})
    _, links = topology(client, net)
    assert filled(links[frozenset(("core1", "hyp1"))]["vlan"]) == (
        "vlan_filters", shown(client, "vlan_filters")[0]["id"])


def test_topology_trusts_vlans_that_a_config_states(client, net):
    with pdb.connect(net) as c:
        for vid in (10, 20):
            c.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                      "VALUES ('core1', '1/0/5', ?, 1, 'test')", (vid,))
        c.commit()
    _, links = topology(client, net)
    assert "vlan" not in links[frozenset(("core1", "hyp1"))]


def test_topology_links_your_own_entries(client, net):
    put(net, {"cables": [{"from": "core1:1/0/3", "to": "nas1"}],
              "components": [{"component": "edge1", "part_of": "hyp1"}],
              "internet": [{"provider": "ISP", "port": "core1:1/0/2"}]})
    with pdb.connect(net) as c:
        normalize(c, declared_links=load_settings().links)
        c.commit()
    nodes, links = topology(client, net)
    ids = {n: shown(client, n)[0]["id"] for n in ("cables", "components", "internet")}
    for ends, setting in ((("core1", "nas1"), "cables"), (("edge1", "hyp1"), "components"),
                          (("core1", "ISP"), "internet")):
        assert filled(links[frozenset(ends)]["from"]) == (setting, ids[setting])
    assert filled(nodes["ISP"]) == ("internet", ids["internet"])
    line = {"port.device": "core1", "port.port": "1/0/2"}
    assert filled(links[frozenset(("core1", "ISP"))]["load"]) == ("capacities", line)
    put(net, {"capacities": [{"port": "core1:1/0/5", "capacity": "500M"}]})
    _, links = topology(client, net)
    assert filled(links[frozenset(("core1", "hyp1"))]["load"]) == (
        "capacities", shown(client, "capacities")[0]["id"])


def test_routed_offers_a_networks_place_and_its_unknown_hosts(client, net):
    assert not on_map(client, "/routed")["networks"]        # one network has no order
    with pdb.connect(net) as c:
        pdb.upsert_endpoint(c, mac="02:00:00:00:00:20", source="test", ip="198.18.20.2",
                            device="core1", interface="1/0/3")
        c.commit()
    s = on_map(client, "/routed")
    assert filled(s["networks"]["v10"]) == ("routed_order", {"network": "10"})
    assert set(s["hosts"]) == {"tv.example.net"}        # not a device, nor a bare address
    assert filled(s["hosts"]["tv.example.net"]) == ("aliases", {"name": "tv"})
    put(net, {"routed_order": [{"network": "LAN"}]})
    assert filled(on_map(client, "/routed")["networks"]["v10"]) == (
        "routed_order", shown(client, "routed_order")[0]["id"])


# --- elsewhere ------------------------------------------------------------------------

def test_a_down_cable_of_yours_links_to_its_entry(client, net):
    put(net, {"cables": [{"from": "core1:1/0/3", "to": "hyp1:vmnic9"}]})
    with pdb.connect(net) as c:
        normalize(c, declared_links=load_settings().links)
        c.execute("UPDATE interfaces SET oper_status = 'down' WHERE name = '1/0/3'")
        c.commit()
    body = client.get("/alerts").text
    assert f'/settings?show=cables&amp;entry={shown(client, "cables")[0]["id"]}' in body


def test_a_snapshot_has_no_shortcuts(client, net, tmp_path):
    from patchbay.snapshot import write_snapshot
    put(net, {"cables": [{"from": "core1:1/0/3", "to": "nas1"}]})
    page = write_snapshot(load_settings(), str(tmp_path / "s.html")).read_text()
    assert "const SHORTCUTS = null;" in page
    assert "/settings" not in page and 'id="rshort"' not in page


def test_text_about_settings_links_to_the_section():
    from patchbay.web import settings_link
    assert settings_link(f"{HOSTILE} on Settings.", "sources") == (
        html.escape(HOSTILE).replace("&quot;", "&#34;").replace("&#x27;", "&#39;")
        + ' on <a href="/settings#sources">Settings</a>.')


def test_ops_links_each_setting_to_its_section(client, net):
    body = client.get("/ops").text
    page = client.get("/settings").text
    links = set(re.findall(r'href="/settings#([^"]+)"', body))
    assert {"cables", "routed_order", "snapshots"} <= links
    assert all(f'id="{a}"' in page for a in links)
