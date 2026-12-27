"""The routed view's builder and layout engine (ADR-0002, #17)."""
import itertools
import json
import sqlite3

import pytest

from patchbay import db as pdb
from patchbay.attention import DEVICE_STALE_S
from patchbay.routed import assign_rows, build_routed_graph, drawn_names, order_rails


class _S:  # minimal settings stand-in
    routed_order = ()
    wan_names = ("internet",)


@pytest.fixture()
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    pdb.init(c)
    yield c
    c.close()


def dev(c, name, role=None, **kw):
    return pdb.upsert_device(c, name=name, source="test", role=role,
                             status="up", **kw)


def iface(c, did, name, **kw):
    pdb.upsert_interface(c, device_id=did, name=name, **kw)


def subnet(c, cidr, vlan=None, descr=None):
    pdb.upsert_subnet(c, cidr=cidr, source="test", vlan=vlan, description=descr)


def vlan(c, vid, name):
    c.execute("INSERT OR IGNORE INTO vlans (vid, name, source) VALUES (?, ?, 'test')",
              (vid, name))


def seed_site(c):
    """Two routed nets, one unrouted VLAN, a firewall, one multi-homed host.
    The unrouted iscsi VLAN has a storage leg on nas1 — an unattached rail
    would be filtered out entirely."""
    vlan(c, 1, "mgmt"); vlan(c, 20, "servers"); vlan(c, 103, "iscsi")
    subnet(c, "192.0.2.0/24", vlan=1)
    subnet(c, "198.51.100.0/24", vlan=20)
    subnet(c, "203.0.113.0/24", vlan=103)
    fw = dev(c, "fw1", role="firewall")
    iface(c, fw, "vmx0", ip="192.0.2.1", speed_bps=10_000_000_000)
    iface(c, fw, "vmx1", ip="198.51.100.1", speed_bps=10_000_000_000)
    nas = dev(c, "nas1")
    iface(c, nas, "eth0", ip="192.0.2.40", speed_bps=1_000_000_000)
    iface(c, nas, "eth1", ip="198.51.100.40", speed_bps=10_000_000_000)
    iface(c, nas, "eth2", ip="203.0.113.40", speed_bps=1_000_000_000)
    web = dev(c, "web1")
    iface(c, web, "eth0", ip="198.51.100.50", speed_bps=1_000_000_000)
    dev(c, "sw9", role="switch")     # only a live switch's MAC table counts
    return c


def test_rails_union_vlans_and_subnets_and_routed_flag(conn):
    seed_site(conn)
    g = build_routed_graph(conn, _S())
    by = {r["key"]: r for r in g["rails"]}
    assert set(by) == {"v1", "v20", "v103"}
    assert by["v1"]["routed"] and by["v20"]["routed"]
    assert not by["v103"]["routed"]              # no fan line = isolated badge
    assert by["v1"]["gateway"] == "192.0.2.1"    # hover detail
    assert g["routers"][0]["name"] == "fw1"
    assert sorted(g["routers"][0]["rails"]) == ["v1", "v20"]


def test_dual_stack_vlan_is_one_rail(conn):
    vlan(conn, 20, "servers")
    subnet(conn, "198.51.100.0/24", vlan=20)
    subnet(conn, "2001:db8:20::/64", vlan=20)
    d = dev(conn, "web1")
    iface(conn, d, "eth0", ip="198.51.100.50")
    g = build_routed_graph(conn, _S())
    assert [r["key"] for r in g["rails"]] == ["v20"]
    assert len(g["rails"][0]["subnets"]) == 2


def test_multi_homed_host_drawn_once_single_homed_counted(conn):
    seed_site(conn)
    g = build_routed_graph(conn, _S())
    names = [h["name"] for h in g["hosts"]]
    assert names == ["nas1"]                     # fw1 is routing tier, web1 counted
    by = {r["key"]: r for r in g["rails"]}
    assert by["v20"]["hosts"] == 1               # web1
    assert by["v1"]["hosts"] == 0


def test_home_rail_is_fastest_then_highest_vlan(conn):
    seed_site(conn)
    g = build_routed_graph(conn, _S())
    nas = g["hosts"][0]
    assert nas["home"] == "v20"                  # its 10G leg, not the 1G mgmt leg
    # equal speeds → highest vid wins
    legs = [{"rail": "v1", "iface": "a", "ip": None, "speed": 1000},
            {"rail": "v20", "iface": "b", "ip": None, "speed": 1000}]
    from patchbay.routed import _home_rail
    rails = {"v1": {"vid": 1}, "v20": {"vid": 20}}
    assert _home_rail(legs, rails) == "v20"


def test_endpoints_count_toward_single_homed(conn):
    seed_site(conn)
    pdb.upsert_endpoint(conn, mac="02:00:00:00:09:01", source="test",
                        ip="192.0.2.77", hostname="printer")
    g = build_routed_graph(conn, _S())
    by = {r["key"]: r for r in g["rails"]}
    assert by["v1"]["hosts"] == 1


def test_order_pulls_co_attached_rails_together():
    rails = {f"v{v}": {"key": f"v{v}", "vid": v, "name": ""} for v in (1, 20, 30, 40)}
    hosts = [{"legs": [{"rail": "v1"}, {"rail": "v40"}]}]
    order = order_rails(rails, hosts)
    pos = {k: i for i, k in enumerate(order)}
    assert abs(pos["v1"] - pos["v40"]) == 1      # pulled adjacent
    # deterministic
    assert order == order_rails(rails, hosts)


def test_declared_order_pins_left():
    rails = {f"v{v}": {"key": f"v{v}", "vid": v, "name": n}
             for v, n in ((1, "mgmt"), (20, "servers"), (30, "iot"))}
    order = order_rails(rails, [], declared=("servers", "30"))
    assert order[:2] == ["v20", "v30"]


def test_rows_never_overlap():
    pos = {"a": 0, "b": 1, "c": 2, "d": 3}
    hosts = [{"legs": [{"rail": "a"}, {"rail": "c"}]},   # span 0-2
             {"legs": [{"rail": "b"}, {"rail": "d"}]},   # span 1-3 overlaps
             {"legs": [{"rail": "d"}, {"rail": "d"}]}]   # span 3-3 fits row 0? no (3 !< ...)
    rows = assign_rows(hosts, pos)
    assert rows[0] != rows[1]
    assert len(rows) == 3


def test_unattached_rails_are_filtered(conn):
    # documentation-only networks stay on /vlans: an IPAM VLAN nothing
    # claims, a supernet, and an aggregate all vanish from the rails; the
    # unrouted iscsi VLAN survives on the strength of its nas1 leg
    seed_site(conn)
    vlan(conn, 4001, "dmz-on-paper")
    subnet(conn, "10.0.0.0/8", descr="supernet")
    subnet(conn, "2001:db8::/32", descr="aggregate")
    g = build_routed_graph(conn, _S())
    assert {r["key"] for r in g["rails"]} == {"v1", "v20", "v103"}


def test_default_route_skips_discard_flags(conn):
    seed_site(conn)
    conn.execute("INSERT INTO routes (device, destination, gateway, proto, flags, source) "
                 "VALUES ('fw1', '0.0.0.0/0', '203.0.113.1', 'ipv4', 'UGS', 'test')")
    conn.execute("INSERT INTO routes (device, destination, gateway, proto, flags, source) "
                 "VALUES ('fw1', '::/0', 'fe80::1', 'ipv6', 'UGB', 'test')")
    g = build_routed_graph(conn, _S())
    assert g["default"]["device"] == "fw1"
    assert g["default"]["gateway"] == "203.0.113.1"


def test_wan_rail_from_default_route_exit_vlan(conn):
    # the default route's exit interface is an untagged member of VLAN 299:
    # that rail is the internet uplink, and it draws even with nothing on it
    seed_site(conn)
    vlan(conn, 299, "xternal")
    conn.execute("INSERT INTO routes (device, destination, gateway, interface, "
                 "proto, flags, source) VALUES "
                 "('fw1', '0.0.0.0/0', '203.0.113.1', 'wan0', 'ipv4', 'UGS', 'test')")
    conn.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                 "VALUES ('fw1', 'wan0', 299, 0, 'test')")
    g = build_routed_graph(conn, _S())
    assert g["default"]["rail"] == "v299"
    by = {r["key"]: r for r in g["rails"]}
    assert by["v299"]["wan"] is True
    assert not by["v1"]["wan"]


def _wan_site(c, wan_ip, wan_ip6=None):
    seed_site(c)
    vlan(c, 299, "xternal")
    fw = c.execute("SELECT id FROM devices WHERE name = 'fw1'").fetchone()[0]
    iface(c, fw, "wan0", ip=wan_ip, ip6=wan_ip6, mac="02:00:00:00:29:01")
    c.execute("INSERT INTO routes (device, destination, gateway, interface, "
              "proto, flags, source) VALUES "
              "('fw1', '0.0.0.0/0', '100.64.0.1', 'wan0', 'ipv4', 'UGS', 'test')")
    c.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
              "VALUES ('fw1', 'wan0', 299, 0, 'test')")


def test_wan_rail_takes_its_subnet_from_the_exit_interface(conn):
    """#171: IPAM leaves the carrier's network undocumented, so the WAN
    rail's subnet comes from the address and prefix on the default route's
    exit interface. The firewall doesn't route that network, so it claims
    no leg on it. The carrier's gateway, the default route's next hop, is
    the cloud, not a host, whether ARP or a switch MAC table sees it; a
    second carrier address still counts as a host."""
    _wan_site(conn, "100.64.12.250/20", "2001:db8:ff::1/128")
    pdb.upsert_endpoint(conn, mac="02:00:00:00:29:02", source="test", ip="100.64.0.1")
    pdb.upsert_endpoint(conn, mac="02:00:00:00:29:03", source="test", ip="100.64.0.2")
    sw = dev(conn, "sw1", role="switch")
    iface(conn, sw, "1/0/24")
    conn.executemany(
        "INSERT INTO fdb (device, interface, mac, source, vlan) "
        "VALUES ('sw1', '1/0/24', ?, 'test', 299)",
        [("02:00:00:00:29:02",), ("02:00:00:00:29:03",)])
    g = build_routed_graph(conn, _S())
    by = {r["key"]: r for r in g["rails"]}
    wan = by["v299"]
    assert wan["wan"] and wan["subnets"] == ["100.64.0.0/20"]   # no /128 network
    assert wan["families"] == [4, 6] and "firewall" in wan["evidence"]   # #800
    assert not wan["routed"] and wan["routers"] == [] and wan["gateway"] is None
    assert "v299" not in g["routers"][0]["rails"]
    assert wan["host_names"] == ["100.64.0.2"] and wan["unnamed"] == 0


def test_wan_subnet_needs_a_prefix_and_a_free_network(conn):
    # an address stored without its prefix names no network
    _wan_site(conn, "100.64.12.250")
    by = {r["key"]: r for r in build_routed_graph(conn, _S())["rails"]}
    assert by["v299"]["subnets"] == []


def test_wan_subnet_another_rail_holds_stays_there(conn):
    _wan_site(conn, "100.64.12.250/20")
    subnet(conn, "100.64.0.0/16", descr="carrier, documented")
    g = build_routed_graph(conn, _S())
    rails = [r for r in g["rails"] if "100.64.0.0/20" in r["subnets"]]
    assert rails == []
    assert {r["key"]: r for r in g["rails"]}["v299"]["subnets"] == []


def test_wan_subnet_skips_a_wide_prefix_holding_internal_networks(conn):
    """Double NAT: a wide private WAN prefix can hold internal networks,
    documented in IPAM or on another router interface. It's no carrier
    network, so neither the routed view nor drift reads it as one."""
    from patchbay.attention import drift_report, wan_networks
    _wan_site(conn, "198.18.0.2/15")
    subnet(conn, "198.19.5.0/24", descr="lab, inside the WAN prefix")
    assert wan_networks(conn) == []
    by = {r["key"]: r for r in build_routed_graph(conn, _S())["rails"]}
    assert by["v299"]["subnets"] == []
    # an undocumented internal host inside the wide prefix stays external
    pdb.upsert_endpoint(conn, mac="02:00:00:00:29:04", source="test", ip="198.18.7.7")
    drift = drift_report(conn, type("S", (), {"ipam_url": None})())
    assert [e["ip"] for e in drift["external"]] == ["198.18.7.7"]
    conn.execute("DELETE FROM subnets WHERE cidr = '198.19.5.0/24'")
    fw = conn.execute("SELECT id FROM devices WHERE name = 'fw1'").fetchone()[0]
    iface(conn, fw, "lab0", ip="198.19.9.1/24")
    assert wan_networks(conn) == []
    # an HA partner's WAN address on the same network doesn't count
    conn.execute("DELETE FROM interfaces WHERE name = 'lab0'")
    fw2 = dev(conn, "fw2", role="firewall")
    iface(conn, fw2, "wan0", ip="198.18.0.3/15")
    assert [w["cidr"] for w in wan_networks(conn)] == ["198.18.0.0/15"]


def test_wan_networks_follow_the_routed_views_one_default(conn):
    """A router with an IPv4 and an IPv6 default leaving on different
    interfaces has one way out in the routed view (the first by protocol),
    and drift's WAN networks are that one's, not both."""
    from patchbay.attention import wan_networks
    _wan_site(conn, "100.64.12.250/20")
    fw = conn.execute("SELECT id FROM devices WHERE name = 'fw1'").fetchone()[0]
    iface(conn, fw, "wan6", ip6="2001:db8:ff00::2/64")
    conn.execute("INSERT INTO routes (device, destination, gateway, interface, "
                 "proto, flags, source) VALUES "
                 "('fw1', '::/0', '2001:db8:ff00::1', 'wan6', 'ipv6', 'UGS', 'test')")
    g = build_routed_graph(conn, _S())
    assert [(d["device"], d["interface"]) for d in g["defaults"]] == [("fw1", "wan0")]
    assert [(w["interface"], w["cidr"]) for w in wan_networks(conn)] == [
        ("wan0", "100.64.0.0/20")]
    by = {r["key"]: r for r in g["rails"]}
    assert by["v299"]["subnets"] == ["100.64.0.0/20"]


def test_wan_rail_falls_back_to_gateway_address(conn):
    # no VLAN membership on the exit interface, but the next hop lives in a
    # known rail's subnet — good enough to name the way out
    seed_site(conn)
    conn.execute("INSERT INTO routes (device, destination, gateway, interface, "
                 "proto, flags, source) VALUES "
                 "('fw1', '0.0.0.0/0', '198.51.100.254', 'wan0', 'ipv4', 'UGS', 'test')")
    g = build_routed_graph(conn, _S())
    assert g["default"]["rail"] == "v20"


def test_tunnel_routed_subnet_hangs_off_the_tunnel(conn):
    """A route whose exit interface is a tunnel's puts its destination on
    the map as that tunnel's rail — participation via reachability, even
    with nothing local attached (#42)."""
    seed_site(conn)
    conn.execute("INSERT INTO tunnels (device, type, name, peer, interface, "
                 "status, source, last_seen) VALUES "
                 "('fw1', 'wireguard', 'site-b', '192.0.2.200:51820', 'wg1', "
                 "'up', 'opnsense', ?)", (pdb.now(),))
    conn.execute("INSERT INTO routes (device, destination, interface, proto, "
                 "flags, source) VALUES "
                 "('fw1', '172.16.44.0/24', 'wg1', 'ipv4', 'UGS', 'test')")
    g = build_routed_graph(conn, _S())
    by = {r["key"]: r for r in g["rails"]}
    assert by["net:172.16.44.0/24"]["via_tunnel"] == ["site-b"]
    (t,) = g["tunnels"]
    assert t["label"] == "WireGuard" and t["rails"] == ["net:172.16.44.0/24"]


def test_tunnel_route_matches_unique_type_by_prefix(conn):
    """openvpn/ipsec rows don't always know their interface name: a route
    out ovpnc1 attaches to the only openvpn tunnel; with two candidates
    nothing is guessed."""
    seed_site(conn)
    conn.execute("INSERT INTO tunnels (device, type, name, status, source, "
                 "last_seen) VALUES ('fw1', 'openvpn', 'roadwarrior', 'up', "
                 "'opnsense', ?)", (pdb.now(),))
    conn.execute("INSERT INTO tunnels (device, type, name, status, source, "
                 "last_seen) VALUES ('fw1', 'ipsec', 'sa-1', 'up', "
                 "'opnsense', ?)", (pdb.now(),))
    conn.execute("INSERT INTO tunnels (device, type, name, status, source, "
                 "last_seen) VALUES ('fw1', 'ipsec', 'sa-2', 'up', "
                 "'opnsense', ?)", (pdb.now(),))
    conn.execute("INSERT INTO routes (device, destination, interface, proto, "
                 "flags, source) VALUES "
                 "('fw1', '172.16.45.0/24', 'ovpnc1', 'ipv4', 'UGS', 'test')")
    conn.execute("INSERT INTO routes (device, destination, interface, proto, "
                 "flags, source) VALUES "
                 "('fw1', '172.16.46.0/24', 'ipsec1', 'ipv4', 'UGS', 'test')")
    g = build_routed_graph(conn, _S())
    by_name = {t["name"]: t for t in g["tunnels"]}
    assert by_name["roadwarrior"]["rails"] == ["net:172.16.45.0/24"]
    assert by_name["sa-1"]["rails"] == [] and by_name["sa-2"]["rails"] == []
    assert not any(r["key"] == "net:172.16.46.0/24" for r in g["rails"])


def _wg_peer(c, device, name, allowed, iface="wg0"):
    c.execute("INSERT INTO tunnels (device, type, name, interface, status, "
              "allowed_ips, source, last_seen) VALUES "
              "(?, 'wireguard', ?, ?, 'up', ?, 'opnsense', ?)",
              (device, name, iface, allowed, pdb.now()))


def _route(c, device, dest, iface="wg0"):
    c.execute("INSERT INTO routes (device, destination, interface, proto, "
              "flags, source) VALUES (?, ?, ?, 'ipv4', 'US', 'test')",
              (device, dest, iface))


def test_peers_sharing_wg0_each_get_their_own_route(conn):
    """#98: one WireGuard instance, two site peers, one tunnel row per peer
    all on wg0. Keyed by interface alone, both routes landed on the last
    peer; the peer whose allowed-ips hold the destination is the one."""
    seed_site(conn)
    _wg_peer(conn, "fw1", "wg0 · site-b", "172.16.44.0/24")
    _wg_peer(conn, "fw1", "wg0 · site-c", "172.16.45.0/24,172.16.46.0/24")
    _route(conn, "fw1", "172.16.44.0/24")
    _route(conn, "fw1", "172.16.45.0/24")
    _route(conn, "fw1", "172.16.47.0/24")     # no peer allows it: no guess
    g = build_routed_graph(conn, _S())
    by_name = {t["name"]: t["rails"] for t in g["tunnels"]}
    assert by_name == {"wg0 · site-b": ["net:172.16.44.0/24"],
                       "wg0 · site-c": ["net:172.16.45.0/24"]}


def test_same_interface_on_two_firewalls_never_crosses(conn):
    """Two firewalls each with their own wg0: a route matches a tunnel on
    its own router only."""
    seed_site(conn)
    fw2 = dev(conn, "fw2", role="firewall")
    iface(conn, fw2, "vmx0", ip="192.0.2.2")
    _wg_peer(conn, "fw1", "wg0 · site-b", None)
    _wg_peer(conn, "fw2", "wg0 · site-c", None)
    _route(conn, "fw1", "172.16.44.0/24")
    _route(conn, "fw2", "172.16.45.0/24")
    g = build_routed_graph(conn, _S())
    by = {(t["device"], t["name"]): t["rails"] for t in g["tunnels"]}
    assert by == {("fw1", "wg0 · site-b"): ["net:172.16.44.0/24"],
                  ("fw2", "wg0 · site-c"): ["net:172.16.45.0/24"]}


def test_type_fallback_stays_on_the_routes_own_router(conn):
    """The only openvpn tunnel at the site, but on another firewall, is
    not where fw1's ovpnc1 route leads."""
    seed_site(conn)
    dev(conn, "fw2", role="firewall")
    conn.execute("INSERT INTO tunnels (device, type, name, status, source, "
                 "last_seen) VALUES ('fw2', 'openvpn', 'roadwarrior', 'up', "
                 "'opnsense', ?)", (pdb.now(),))
    _route(conn, "fw1", "172.16.45.0/24", iface="ovpnc1")
    g = build_routed_graph(conn, _S())
    (t,) = g["tunnels"]
    assert t["rails"] == []


def test_tunnel_of_an_unknown_device_is_not_drawn(conn):
    """Rows left under a name no device holds (a retired first-octet
    firewall name, #98) draw nothing, as on the topology."""
    seed_site(conn)
    _wg_peer(conn, "192", "wg0 · site-b", None)
    _wg_peer(conn, "fw1", "wg0 · site-b", None)
    g = build_routed_graph(conn, _S())
    assert [(t["device"], t["name"]) for t in g["tunnels"]] == [("fw1", "wg0 · site-b")]


def _fresh():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    pdb.init(c)
    return c


def _graph_json(g):
    return json.dumps(g, sort_keys=True, default=sorted)


def test_overlapping_tunnel_routes_classify_the_same_in_any_row_order():
    """A supernet on one tunnel and a subnet of it on another: drawn in the
    loop that classifies them, the /24 first turned the /8 into a "local
    source", and the /8 first swallowed the /24. Each route is judged
    against the networks that existed before the loop, so every row order
    gives the same graph (#129)."""
    rows = [("fw1", "198.18.2.0/24", "wg1"),     # lab's remote subnet
            ("fw1", "198.18.0.0/15", "wg2"),     # dc's remote supernet
            ("fw1", "192.0.0.0/16", "wg2")]      # dc's source side (holds v1)
    graphs = []
    for order in itertools.permutations(rows):
        c = _fresh()
        seed_site(c)
        _wg_peer(c, "fw1", "lab", None, iface="wg1")
        _wg_peer(c, "fw1", "dc", None, iface="wg2")
        for device, dest, wg in order:
            _route(c, device, dest, iface=wg)
        g = build_routed_graph(c, _S())
        by_name = {t["name"]: (t["rails"], t["local_nets"]) for t in g["tunnels"]}
        assert by_name == {"lab": (["net:198.18.2.0/24"], []),
                           "dc": (["net:198.18.0.0/15"], ["192.0.0.0/16"])}
        graphs.append(_graph_json(g))
        c.close()
    assert len(set(graphs)) == 1


@pytest.mark.parametrize("order", list(itertools.permutations(range(2))))
def test_overlapping_ipv6_tunnel_routes_keep_their_own_rails(order):
    """The same row-order independence for an IPv6 supernet on one tunnel
    and a subnet of it on another (#129)."""
    rows = [("fw1", "2001:db8:2::/48", "wg1"), ("fw1", "2001:db8::/32", "wg2")]
    c = _fresh()
    seed_site(c)
    _wg_peer(c, "fw1", "lab", None, iface="wg1")
    _wg_peer(c, "fw1", "dc", None, iface="wg2")
    for i in order:
        _route(c, *rows[i][:2], iface=rows[i][2])
    g = build_routed_graph(c, _S())
    by_name = {t["name"]: (t["rails"], t["local_nets"]) for t in g["tunnels"]}
    assert by_name == {"lab": (["net:2001:db8:2::/48"], []),
                       "dc": (["net:2001:db8::/32"], [])}
    c.close()


def test_tunnel_route_into_documented_rail_reuses_it(conn):
    """A remote subnet already documented (IPAM) keeps its rail — the
    tunnel attaches to it instead of inventing a net: twin."""
    seed_site(conn)
    conn.execute("INSERT INTO tunnels (device, type, name, interface, status, "
                 "source, last_seen) VALUES ('fw1', 'wireguard', 'site-b', "
                 "'wg1', 'up', 'opnsense', ?)", (pdb.now(),))
    conn.execute("INSERT INTO routes (device, destination, interface, proto, "
                 "flags, source) VALUES "
                 "('fw1', '203.0.113.0/24', 'wg1', 'ipv4', 'UGS', 'test')")
    g = build_routed_graph(conn, _S())
    (t,) = g["tunnels"]
    assert t["rails"] == ["v103"]           # the documented rail, not net:
    by = {r["key"]: r for r in g["rails"]}
    assert by["v103"]["via_tunnel"] == ["site-b"]


# --- spanning tiers: hypervisors, APs, endpoint fusion (routed redesign) ----

def test_vms_live_inside_their_hypervisor(conn):
    seed_site(conn)
    hy = dev(conn, "hyp1", role="hypervisor")
    iface(conn, hy, "vmk0", ip="192.0.2.60", speed_bps=10_000_000_000)
    vm = dev(conn, "vm1", role="vm", parent="hyp1")
    iface(conn, vm, "eth0", ip="198.51.100.60")
    g = build_routed_graph(conn, _S())
    assert [h["name"] for h in g["hosts"]] == ["nas1"]     # vm1 not outside
    hyp = g["hypervisors"][0]
    assert hyp["name"] == "hyp1"
    assert hyp["groups"] == {"v20": ["vm1"]}
    assert set(hyp["rails"]) == {"v1", "v20"}
    by = {r["key"]: r for r in g["rails"]}
    assert by["v20"]["hosts"] == 1                          # web1 only


def test_wireless_clients_count_inside_their_ap(conn):
    seed_site(conn)
    ap = dev(conn, "ap1", role="ap")
    iface(conn, ap, "eth0", ip="192.0.2.70")
    pdb.upsert_endpoint(conn, mac="02:00:00:00:09:11", source="unifi",
                        ip="198.51.100.90", hostname="phone",
                        device="ap1", interface="ssid-home")
    g = build_routed_graph(conn, _S())
    a = g["aps"][0]
    assert a["name"] == "ap1"
    assert a["groups"] == {"v20": ["phone"]}
    assert [l["rail"] for l in a["legs"]] == ["v1"]         # dot: AP's own IP
    by = {r["key"]: r for r in g["rails"]}
    assert by["v20"]["hosts"] == 1                          # web1; not phone


def test_dual_homed_endpoint_fuses_to_a_host_box(conn):
    """Two ARP rows sharing a hostname on two networks are one dual-homed
    host, fused by canonical short hostname exactly like the topology's
    wired hosts."""
    seed_site(conn)
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:21", source="test",
                        ip="192.0.2.80", hostname="nas9.lan")
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:22", source="test",
                        ip="198.51.100.80", hostname="NAS9")
    g = build_routed_graph(conn, _S())
    fused = next(h for h in g["hosts"] if h["name"] == "nas9")
    assert {l["rail"] for l in fused["legs"]} == {"v1", "v20"}


def test_dotted_device_name_matches_its_own_endpoint(conn):
    """A device named with a dot that isn't a domain ("app-2.1") is the
    same host as an ARP row carrying that hostname. Cut at the first dot,
    the hostname became "app-2", missed the device, and drew it twice (#98)."""
    seed_site(conn)
    d = dev(conn, "app-2.1")
    iface(conn, d, "eth0", ip="198.51.100.61")
    before = {r["key"]: r["hosts"] for r in build_routed_graph(conn, _S())["rails"]}
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:41", source="test",
                        ip="192.0.2.61", hostname="app-2.1")
    after = {r["key"]: r["hosts"] for r in build_routed_graph(conn, _S())["rails"]}
    assert after == before


def test_gateway_addresses_never_become_hosts(conn):
    """dnsmasq hands the router's per-VLAN addresses one hostname; fusing
    those would invent a phantom multi-homed host spanning every network."""
    seed_site(conn)
    pdb.upsert_endpoint(conn, mac="02:00:00:00:09:31", source="test",
                        ip="192.0.2.1", hostname="gateway")
    pdb.upsert_endpoint(conn, mac="02:00:00:00:09:32", source="test",
                        ip="198.51.100.1", hostname="gateway")
    g = build_routed_graph(conn, _S())
    assert all(h["name"] != "gateway" for h in g["hosts"])
    by = {r["key"]: r for r in g["rails"]}
    assert by["v1"]["hosts"] == 0


def test_randomized_macs_never_fuse(conn):
    """Four iPads all announce the hostname "iPad" from randomized
    (locally-administered) MACs — fusing those invents one impossible
    dual-homed tablet. Privacy MACs count as singles instead."""
    seed_site(conn)
    pdb.upsert_endpoint(conn, mac="be:e2:33:00:00:01", source="test",
                        ip="192.0.2.91", hostname="ipad")
    pdb.upsert_endpoint(conn, mac="c2:ea:3f:00:00:02", source="test",
                        ip="198.51.100.91", hostname="ipad")
    g = build_routed_graph(conn, _S())
    assert all(h["name"] != "ipad" for h in g["hosts"])
    by = {r["key"]: r for r in g["rails"]}
    assert by["v1"]["hosts"] == 1 and by["v20"]["hosts"] == 2  # web1 + ipad
    assert "ipad" in by["v1"]["host_names"]


def test_tunnel_source_supernet_never_becomes_a_network(conn):
    """A tunnel route whose destination CONTAINS local networks (WireGuard
    allowed-ips for the home supernet) is the tunnel's source side, not
    somewhere it leads — named on hover, never drawn as a lane."""
    seed_site(conn)
    conn.execute("INSERT INTO tunnels (device, type, name, interface, status, "
                 "source, last_seen) VALUES ('fw1', 'wireguard', 'egress', "
                 "'wg0', 'up', 'test', strftime('%s','now'))")
    conn.execute("INSERT INTO routes (device, destination, interface, source, "
                 "last_seen) VALUES ('fw1', '192.0.0.0/16', 'wg0', 'test', "
                 "strftime('%s','now'))")
    g = build_routed_graph(conn, _S())
    t = g["tunnels"][0]
    assert t["rails"] == []
    assert t["local_nets"] == ["192.0.0.0/16"]
    assert all(r["key"] != "net:192.0.0.0/16" for r in g["rails"])


def test_ipam_enriches_a_live_hosts_legs(conn):
    """An IPAM address matching a drawn host's hostname adds a leg on a
    network no observer can report (isolated storage VLAN: no ARP there);
    IPAM alone still draws nothing."""
    seed_site(conn)
    vlan(conn, 200, "backup"); subnet(conn, "198.18.0.0/24", vlan=200)
    conn.execute("INSERT INTO ipam_addresses (ip, hostname) VALUES "
                 "('198.18.0.40', 'nas1.lan')")
    conn.execute("INSERT INTO ipam_addresses (ip, hostname) VALUES "
                 "('198.18.0.90', 'ghost.lan')")
    g = build_routed_graph(conn, _S())
    nas = next(h for h in g["hosts"] if h["name"] == "nas1")
    doc = next(l for l in nas["legs"] if l["rail"] == "v200")
    assert doc["iface"] == "ipam" and doc["ip"] == "198.18.0.40"
    assert all(h["name"] != "ghost" for h in g["hosts"])
    by = {r["key"]: r for r in g["rails"]}
    assert by["v200"]["hosts"] == 0                  # doc adds legs, not hosts


def test_ipam_leg_promotes_a_one_legged_sighting(conn):
    """One live observation plus an IPAM address on another network is a
    dual-homed host: documentation supplies identity, the sighting supplies
    liveness."""
    seed_site(conn)
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:60", source="fdb",
                        ip="192.0.2.60", hostname="tape1")
    conn.execute("INSERT INTO ipam_addresses (ip, hostname) VALUES "
                 "('203.0.113.60', 'tape1.lan')")
    g = build_routed_graph(conn, _S())
    tape = next(h for h in g["hosts"] if h["name"] == "tape1")
    assert {l["rail"] for l in tape["legs"]} == {"v1", "v103"}
    assert next(l for l in tape["legs"] if l["rail"] == "v103")["iface"] == "ipam"


def test_fdb_access_port_sighting_counts_on_the_vlan(conn):
    """The switch MAC table sees hosts ARP can't: a MAC on a pure access
    port counts on that port's VLAN. Trunks and device-owned MACs don't,
    and IPAM's MAC column supplies the name for fusion."""
    seed_site(conn)
    conn.executemany(
        "INSERT INTO port_vlans (device, interface, vid, tagged, source) "
        "VALUES (?, ?, ?, ?, 'test')",
        [("sw9", "1/0/4", 103, 0),               # pure access on iscsi
         ("sw9", "1/0/9", 103, 0), ("sw9", "1/0/9", 1, 1)])  # trunk
    conn.executemany(
        "INSERT INTO fdb (device, interface, mac, source) VALUES (?, ?, ?, 'test')",
        [("sw9", "1/0/4", "00:00:5e:00:53:73"),  # unknown host on access
         ("sw9", "1/0/9", "00:00:5e:00:53:74")])  # trunk: ambiguous, ignored
    conn.execute("INSERT INTO ipam_addresses (ip, hostname, mac) VALUES "
                 "('203.0.113.73', 'nas1ten103.lan', '00:00:5e:00:53:73')")
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES "
                 "('nas1ten103', 'nas1')")
    g = build_routed_graph(conn, _S())
    nas = next(h for h in g["hosts"] if h["name"] == "nas1")
    # nas1 already had a v103 leg from its own interface; the fdb sighting
    # must not duplicate it — but the trunk MAC never appears anywhere
    assert sum(1 for l in nas["legs"] if l["rail"] == "v103") == 1
    by = {r["key"]: r for r in g["rails"]}
    assert "00:00:5e:00:53:74" not in by["v103"]["host_names"]


@pytest.mark.parametrize("alias", ["tape1-st", "Tape1-st.example.net"])
@pytest.mark.parametrize("spelled", ["tape1-st", "tape1-st.example.net"])
def test_an_alias_fuses_with_or_without_its_domain(conn, alias, spelled):
    """#257: an ARP name, the IPAM name of a MAC that a switch learned, and
    the name on an IPAM address each reach the host through its alias,
    however either is spelled."""
    seed_site(conn)
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES (?, 'tape1')", (alias,))
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:60", source="test",
                        ip="192.0.2.60", hostname="tape1")
    # IPAM's address alone
    conn.execute("INSERT INTO ipam_addresses (ip, hostname) VALUES "
                 "('203.0.113.60', ?)", (spelled,))
    g = build_routed_graph(conn, _S())
    legs = {h["name"]: {l["rail"]: l["iface"] for l in h["legs"]} for h in g["hosts"]}
    assert legs["tape1"] == {"v1": "?", "v103": "ipam"}
    # a switch learns the MAC that IPAM records
    conn.execute("UPDATE ipam_addresses SET mac = '00:00:5e:00:53:61'")
    conn.execute("INSERT INTO fdb (device, interface, mac, source, vlan) VALUES "
                 "('sw9', '1/0/4', '00:00:5e:00:53:61', 'test', 103)")
    # and ARP names a third address
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:62", source="test",
                        ip="198.51.100.60", hostname=spelled)
    g = build_routed_graph(conn, _S())
    legs = {h["name"]: {l["rail"]: l["iface"] for l in h["legs"]} for h in g["hosts"]}
    assert legs["tape1"] == {"v1": "?", "v20": "?", "v103": "fdb"}
    assert not any("tape1-st" in n for n in drawn_names(g))


def test_an_unfused_mac_is_one_single_homed_host(conn):
    """#203: a randomized MAC holds an address on one network, and the
    switch learns it on an access port of another VLAN. It never fuses
    by hostname, so it has no second leg to add: the sighting is the same
    host, counted once, on the network its address places it."""
    seed_site(conn)
    conn.execute("INSERT INTO port_vlans (device, interface, vid, tagged, "
                 "source) VALUES ('sw9', '1/0/7', 1, 0, 'test')")
    conn.execute("INSERT INTO fdb (device, interface, mac, source) VALUES "
                 "('sw9', '1/0/7', '02:00:00:00:09:77', 'test')")
    pdb.upsert_endpoint(conn, mac="02:00:00:00:09:77", ip="198.51.100.77",
                        hostname="printer", source="test")
    g = build_routed_graph(conn, _S())
    by = {r["key"]: r for r in g["rails"]}
    assert "printer" in by["v20"]["host_names"]
    assert "printer" not in by["v1"]["host_names"]
    assert all(h["name"] != "printer" for h in g["hosts"])
    # a randomized MAC only the MAC table shows still counts there
    conn.execute("INSERT INTO fdb (device, interface, mac, source) VALUES "
                 "('sw9', '1/0/7', '02:00:00:00:09:78', 'test')")
    pdb.upsert_endpoint(conn, mac="02:00:00:00:09:78", hostname="scanner",
                        source="test")
    by = {r["key"]: r for r in build_routed_graph(conn, _S())["rails"]}
    assert "scanner" in by["v1"]["host_names"]


def test_fdb_sighting_without_identity_is_counted_not_drawn(conn):
    """A bare MAC is not a host: with no hostname or address anywhere it
    is usually a bond member or kernel port of a host already on the
    map. It counts for the lane's tooltip and is never listed as one."""
    seed_site(conn)
    conn.execute("INSERT INTO port_vlans (device, interface, vid, tagged, "
                 "source) VALUES ('sw9', '1/0/5', 103, 0, 'test')")
    conn.execute("INSERT INTO fdb (device, interface, mac, source) VALUES "
                 "('sw9', '1/0/5', '00:00:5e:00:53:75', 'test')")
    g = build_routed_graph(conn, _S())
    by = {r["key"]: r for r in g["rails"]}
    assert "00:00:5e:00:53:75" not in by["v103"]["host_names"]
    assert by["v103"]["hosts"] == 0 and by["v103"]["unnamed"] == 1


def test_fdb_sighting_labeled_by_its_address_when_nameless(conn):
    """An endpoint row with an address but no hostname — even one whose
    address maps to no rail, like a WAN-side neighbor — names the fdb
    sighting by that address instead of the MAC."""
    seed_site(conn)
    conn.execute("INSERT INTO port_vlans (device, interface, vid, tagged, "
                 "source) VALUES ('sw9', '1/0/6', 103, 0, 'test')")
    conn.execute("INSERT INTO fdb (device, interface, mac, source) VALUES "
                 "('sw9', '1/0/6', '00:00:5e:00:53:76', 'test')")
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:76", ip="198.18.5.1",
                        source="test")
    g = build_routed_graph(conn, _S())
    by = {r["key"]: r for r in g["rails"]}
    assert by["v103"]["host_names"] == ["198.18.5.1"]
    assert by["v103"]["unnamed"] == 0


def test_fdb_learned_vlan_places_a_trunked_host(conn):
    """When the switch reports which VLAN it learned a MAC in, a trunk
    port is no longer ambiguous: the storage box's 10G NIC learned in
    VLAN 103 on a trunk is a leg on the iscsi rail, and the leg carries
    the address IPAM documents on THAT network, not the NIC's first one."""
    seed_site(conn)
    conn.executemany(
        "INSERT INTO port_vlans (device, interface, vid, tagged, source) "
        "VALUES (?, ?, ?, ?, 'test')",
        [("sw9", "1/0/11", 13, 0), ("sw9", "1/0/11", 20, 1), ("sw9", "1/0/11", 103, 1)])
    conn.executemany(
        "INSERT INTO fdb (device, interface, mac, source, vlan) VALUES (?, ?, ?, 'test', ?)",
        [("sw9", "1/0/11", "00:00:5e:00:53:77", 20),
         ("sw9", "1/0/11", "00:00:5e:00:53:77", 103)])
    conn.executemany(
        "INSERT INTO ipam_addresses (ip, hostname, mac) VALUES (?, ?, ?)",
        [("198.51.100.77", "box7ten.lan", "00:00:5e:00:53:77"),
         ("203.0.113.77", "box7ten103.lan", "00:00:5e:00:53:77")])
    conn.executemany("INSERT INTO aliases (alias, canonical) VALUES (?, ?)",
                     [("box7ten", "box7"), ("box7ten103", "box7")])
    g = build_routed_graph(conn, _S())
    box = next(h for h in g["hosts"] if h["name"] == "box7")
    legs = {l["rail"]: l for l in box["legs"]}
    assert set(legs) == {"v20", "v103"}
    assert legs["v103"]["iface"] == "fdb"
    assert legs["v103"]["ip"] == "203.0.113.77"
    assert legs["v20"]["ip"] == "198.51.100.77"


def test_guest_legs_come_from_arp_by_nic_mac_and_mgmt_ip(conn):
    """A VM's collector reports NIC MACs but no guest addresses, and an
    untagged port group never reaches vnic_vlans — so ARP seeing the NIC's
    MAC with an address is the leg that makes a two-NIC guest multi-homed.
    mgmt_ip is the last resort for a guest nothing else places."""
    seed_site(conn)
    hid = dev(conn, "hyp1", role="hypervisor")
    iface(conn, hid, "vmk0", ip="192.0.2.9")
    vm = dev(conn, "guest1", role="vm", parent="hyp1", mgmt_ip="192.0.2.61")
    iface(conn, vm, "Network adapter 1", mac="00:00:5e:00:53:61")
    iface(conn, vm, "Network adapter 2", mac="00:00:5e:00:53:62")
    conn.execute("INSERT INTO vnic_vlans (mac, vid, portgroup, source) "
                 "VALUES ('00:00:5e:00:53:62', 20, 'servers', 'test')")
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:61", source="opnsense",
                        ip="192.0.2.61", hostname="guest1")
    lone = dev(conn, "lone1", role="vm", parent="hyp1", mgmt_ip="198.51.100.66")
    iface(conn, lone, "Network adapter 1", mac="00:00:5e:00:53:66")
    g = build_routed_graph(conn, _S())
    hyp = g["hypervisors"][0]
    tor = next(v for v in hyp["guests"] if v["name"] == "guest1")
    legs = {l["rail"]: l for l in tor["legs"]}
    assert set(legs) == {"v1", "v20"}
    assert legs["v1"]["iface"] == "Network adapter 1"
    assert legs["v1"]["ip"] == "192.0.2.61"
    assert hyp["groups"] == {"v20": ["lone1"]}            # mgmt_ip placed it


def test_documented_address_never_makes_a_router_route_a_network(conn):
    """Routers claim networks from their own interface config only; an
    IPAM row naming a firewall MAC on some other network must not turn
    that network routed."""
    seed_site(conn)
    fw = conn.execute("SELECT id FROM devices WHERE name = 'fw1'").fetchone()[0]
    conn.execute("UPDATE interfaces SET mac = '00:00:5e:00:53:01' "
                 "WHERE device_id = ? AND name = 'vmx0'", (fw,))
    conn.execute("INSERT INTO ipam_addresses (ip, hostname, mac) VALUES "
                 "('203.0.113.1', 'fw1-iscsi.lan', '00:00:5e:00:53:01')")
    g = build_routed_graph(conn, _S())
    by = {r["key"]: r for r in g["rails"]}
    assert not by["v103"]["routed"]


@pytest.mark.parametrize("first", ["vmx0", "vmx2"])
def test_router_vms_unaddressed_vnic_never_routes_its_port_group(conn, first):
    """A firewall VM's vNIC on the isolated storage port group, with no
    address (pfsync, a bridge member, a spare NIC), made that network show
    as routed. Only an addressed router interface routes a VLAN (#129)."""
    vlan(conn, 1, "mgmt"); vlan(conn, 103, "iscsi")
    subnet(conn, "192.0.2.0/24", vlan=1)
    subnet(conn, "203.0.113.0/24", vlan=103)
    fw = dev(conn, "fw1", role="firewall")
    rows = {"vmx0": {"ip": "192.0.2.1", "mac": "02:00:00:00:01:00"},
            "vmx2": {"mac": "02:00:00:00:01:02"}}
    for name in sorted(rows, key=lambda n: n != first):
        iface(conn, fw, name, **rows[name])
    nas = dev(conn, "nas1")
    iface(conn, nas, "eth2", ip="203.0.113.40")
    conn.execute("INSERT INTO vnic_vlans (mac, vid, portgroup, source) VALUES "
                 "('02:00:00:00:01:02', 103, 'iSCSI', 'vsphere')")
    g = build_routed_graph(conn, _S())
    by = {r["key"]: r for r in g["rails"]}
    assert not by["v103"]["routed"] and by["v103"]["routers"] == []
    assert by["v1"]["routed"]
    assert g["routers"][0]["rails"] == ["v1"]


def test_second_address_on_a_network_rides_the_leg(conn):
    """One leg per network per host — but a bond and a trunk sub-interface
    both on mgmt are two addresses, and the leg lists both."""
    seed_site(conn)
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:81", source="opnsense",
                        ip="192.0.2.81", hostname="box8")
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:82", source="opnsense",
                        ip="192.0.2.82", hostname="box8")
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:83", source="opnsense",
                        ip="198.51.100.83", hostname="box8")
    g = build_routed_graph(conn, _S())
    box = next(h for h in g["hosts"] if h["name"] == "box8")
    v1 = next(l for l in box["legs"] if l["rail"] == "v1")
    assert sorted(v1["ips"]) == ["192.0.2.81", "192.0.2.82"]


def test_device_owned_mac_never_becomes_a_host(conn):
    """dnsmasq names every firewall VLAN address "gateway". Those ARP rows
    carry the firewall's own NIC MACs, so they are the firewall — even
    when the firewall's interface addresses are momentarily missing and
    the gateway-address exclusion can't catch them — and so is an IPAM
    row documenting a device-owned MAC on some other network."""
    seed_site(conn)
    fw = conn.execute("SELECT id FROM devices WHERE name = 'fw1'").fetchone()[0]
    conn.execute("UPDATE interfaces SET mac = '00:00:5e:00:53:10', ip = NULL "
                 "WHERE device_id = ? AND name = 'vmx0'", (fw,))
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:10", source="opnsense",
                        ip="192.0.2.1", hostname="gateway")
    conn.execute("INSERT INTO ipam_addresses (ip, hostname, mac) VALUES "
                 "('203.0.113.1', 'gateway', '00:00:5e:00:53:10')")
    g = build_routed_graph(conn, _S())
    assert not any(h["name"] == "gateway" for h in g["hosts"])
    by = {r["key"]: r for r in g["rails"]}
    assert "gateway" not in by["v1"]["host_names"]


def test_powered_off_guests_and_down_devices_do_not_count(conn):
    """A powered-off VM still has legs on paper — its port group VLAN, a
    documented address, a cached guest IP — but it isn't on the network.
    It counts nowhere; its hypervisor remembers it for the tooltip. A down
    switch on mgmt likewise stops counting. Unknown status still counts."""
    seed_site(conn)
    hid = dev(conn, "hyp1", role="hypervisor")
    iface(conn, hid, "vmk0", ip="192.0.2.9")
    off = pdb.upsert_device(conn, name="sleeper9", source="test", role="vm",
                            parent="hyp1", status="down", mgmt_ip="198.51.100.90")
    iface(conn, off, "Network adapter 1", mac="00:00:5e:00:53:90")
    conn.execute("INSERT INTO vnic_vlans (mac, vid, portgroup, source) "
                 "VALUES ('00:00:5e:00:53:90', 20, 'servers', 'test')")
    conn.execute("INSERT INTO ipam_addresses (ip, hostname, mac) VALUES "
                 "('198.51.100.90', 'sleeper9.lan', '00:00:5e:00:53:90')")
    on = dev(conn, "app9", role="vm", parent="hyp1")           # status up
    iface(conn, on, "Network adapter 1", mac="00:00:5e:00:53:91")
    conn.execute("INSERT INTO vnic_vlans (mac, vid, portgroup, source) "
                 "VALUES ('00:00:5e:00:53:91', 20, 'servers', 'test')")
    shrug = pdb.upsert_device(conn, name="mystery9", source="test", role="vm",
                              parent="hyp1", mgmt_ip="198.51.100.92")  # no status
    downsw = pdb.upsert_device(conn, name="sw-off", source="test", role="switch",
                               status="down")
    iface(conn, downsw, "Vlan1", ip="192.0.2.250")
    g = build_routed_graph(conn, _S())
    hyp = g["hypervisors"][0]
    assert hyp["groups"] == {"v20": ["app9", "mystery9"]}
    assert hyp["off"] == ["sleeper9"]
    by = {r["key"]: r for r in g["rails"]}
    assert "sw-off" not in by["v1"]["host_names"]


@pytest.mark.parametrize("status", ["poweredOff", "NotResponding", "disconnected", "Down"])
def test_inactive_statuses_match_the_rails_in_any_case(conn, status):
    """#577: the routed view reads the rail's down states, in any case, so a
    guest whose status is camelCase (vCenter's) is off here too."""
    seed_site(conn)
    hid = dev(conn, "hyp1", role="hypervisor")
    iface(conn, hid, "vmk0", ip="192.0.2.9")
    off = pdb.upsert_device(conn, name="sleeper9", source="test", role="vm",
                            parent="hyp1")
    # as an earlier release stored it: upsert_device takes only its own words (#717)
    conn.execute("UPDATE devices SET status = ? WHERE id = ?", (status, off))
    iface(conn, off, "Network adapter 1", mac="00:00:5e:00:53:90")
    conn.execute("INSERT INTO vnic_vlans (mac, vid, portgroup, source) "
                 "VALUES ('00:00:5e:00:53:90', 20, 'servers', 'test')")
    on = dev(conn, "app9", role="vm", parent="hyp1")
    iface(conn, on, "Network adapter 1", mac="00:00:5e:00:53:91")
    conn.execute("INSERT INTO vnic_vlans (mac, vid, portgroup, source) "
                 "VALUES ('00:00:5e:00:53:91', 20, 'servers', 'test')")
    hyp = build_routed_graph(conn, _S())["hypervisors"][0]
    assert hyp["groups"] == {"v20": ["app9"]}
    assert hyp["off"] == ["sleeper9"]


# --- a VM adapter that only the switches can place (#265) --------------------

NIC = "02:00:00:00:26:01"
NIC2 = "02:00:00:00:26:02"


def _untagged_vm(c, *, learned=((103, "1/0/1"),), **kw):
    """hyp1 runs app1, whose one adapter has no known address and sits on an
    untagged port group. sw1 learns its MAC as `learned` says: (VLAN, port),
    VLAN 0 where the platform doesn't report one."""
    seed_site(c)
    # nothing but the adapter is on the iscsi VLAN
    c.execute("DELETE FROM interfaces WHERE name = 'eth2'")
    dev(c, "hyp1", role="hypervisor")
    sw = dev(c, "sw1", role="switch")
    vm = dev(c, "app1", role="vm", parent="hyp1", **kw)
    iface(c, vm, "Network adapter 1", mac=NIC, oper_status="up")
    for vid, port in learned:
        iface(c, sw, port, oper_status="up")
        _learn(c, "sw1", port, vid)
    return vm


def _learn(c, switch, port, vid, mac=NIC):
    c.execute("INSERT INTO fdb (device, interface, mac, source, vlan) "
              "VALUES (?, ?, ?, 'test', ?)", (switch, port, mac, vid))


def _member(c, port, vid, tagged=0):
    c.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
              "VALUES ('sw1', ?, ?, ?, 'test')", (port, vid, tagged))


def _places(c, name="app1"):
    """The networks the virtualization box shows a guest on."""
    on = set()
    for hyp in build_routed_graph(c, _S())["hypervisors"]:
        on |= {k for k, names in hyp["groups"].items() if name in names}
        on |= {l["rail"] for h in hyp["guests"] if h["name"] == name
               for l in h["legs"]}
    return on


def test_untagged_vm_adapter_is_placed_by_the_learned_vlan(conn):
    """The physical port decides an untagged port group's VLAN, so only the
    switches know it. A running VM there draws the network, as any host
    does, and the evidence stays the switch's: no port group names it."""
    _untagged_vm(conn)
    conn.execute("INSERT INTO device_vlans (device, vid, source) "
                 "VALUES ('sw1', 103, 'librenms')")
    g = build_routed_graph(conn, _S())
    hyp = g["hypervisors"][0]
    assert hyp["groups"] == {"v103": ["app1"]} and hyp["legs"] == []
    rail = next(r for r in g["rails"] if r["key"] == "v103")
    assert "switch" in rail["evidence"] and "hypervisor" not in rail["evidence"]
    assert not rail["routed"] and rail["unnamed"] == 0


def test_vm_shows_on_its_known_network_and_the_learned_one(conn):
    vm = _untagged_vm(conn)
    iface(conn, vm, "Network adapter 2", mac=NIC2, oper_status="up")
    conn.execute("INSERT INTO vnic_vlans (mac, vid, portgroup, source) "
                 "VALUES (?, 20, 'servers', 'test')", (NIC2,))
    guest = build_routed_graph(conn, _S())["hypervisors"][0]["guests"][0]
    # the tooltip names the adapter, and no address it doesn't have
    assert {l["rail"]: (l["iface"], l["ip"]) for l in guest["legs"]} == {
        "v20": ("?", None), "v103": ("Network adapter 1", None)}


def test_aged_mac_entries_place_no_vm_but_a_quiet_host_keeps_its_place(conn):
    """#429: LibreNMS keeps an entry that the switch stopped reporting, and
    marks it aged. The adapter isn't drawn in VLANs 103 (aged) or 20 (aged);
    one whose entry the switch keeps reporting is."""
    _untagged_vm(conn, learned=[])
    sw = conn.execute("SELECT id FROM devices WHERE name = 'sw1'").fetchone()[0]
    iface(conn, sw, "1/0/1", oper_status="up")
    _learn(conn, "sw1", "1/0/1", 103)
    _learn(conn, "sw1", "1/0/1", 20)
    conn.execute("UPDATE fdb SET aged = 1")
    assert _places(conn) == set()
    conn.execute("UPDATE fdb SET aged = 0 WHERE vlan = 103")
    assert _places(conn) == {"v103"}


def test_vm_adapter_takes_an_access_ports_vlan(conn):
    _untagged_vm(conn, learned=[(0, "1/0/1")])
    _member(conn, "1/0/1", 103)
    assert _places(conn) == {"v103"}


@pytest.mark.parametrize("members", [
    [], [(103, 0), (20, 1)], [(103, 1)], [(103, 0), (20, 0)]])
def test_vm_adapter_on_a_port_without_one_vlan_stays_out(conn, members):
    """The platform reports no VLAN and the port is unknown, a trunk, or
    untagged in two VLANs: the port can't say which one it was."""
    _untagged_vm(conn, learned=[(0, "1/0/1")])
    for vid, tagged in members:
        _member(conn, "1/0/1", vid, tagged)
    assert _places(conn) == set()


@pytest.mark.parametrize("leftover", [
    "UPDATE interfaces SET oper_status = 'down' WHERE name = '1/0/1'",
    "INSERT INTO port_roles (device, interface, role, source) "
    "VALUES ('sw1', '1/0/1', 'monitor-dst', 'test')",
    "UPDATE devices SET status = 'down' WHERE name = 'sw1'",
    "UPDATE devices SET last_seen = last_seen - 86400 WHERE name = 'sw1'",
    "UPDATE interfaces SET oper_status = 'down' WHERE name = 'Network adapter 1'",
    "UPDATE devices SET status = 'down' WHERE name = 'app1'",
], ids=["port down", "mirror port", "switch down", "switch stale",
        "adapter disconnected", "vm off"])
def test_leftover_mac_entry_places_no_vm_and_draws_no_network(conn, leftover):
    _untagged_vm(conn)
    assert _places(conn) == {"v103"}
    conn.execute(leftover)
    g = build_routed_graph(conn, _S())
    assert "v103" not in {r["key"] for r in g["rails"]}
    assert g["hypervisors"] == []


@pytest.mark.parametrize("leftover", [
    "UPDATE interfaces SET oper_status = 'down' WHERE name = '0/7'",
    "INSERT INTO port_roles (device, interface, role, source) "
    "VALUES ('sw9', '0/7', 'monitor-dst', 'test')",
    "UPDATE devices SET status = 'down' WHERE name = 'sw9'",
    "UPDATE devices SET last_seen = last_seen - 86400 WHERE name = 'sw9'",
], ids=["port down", "mirror port", "switch down", "switch stale"])
@pytest.mark.parametrize("vid", [103, 0], ids=["learned vlan", "access port"])
@pytest.mark.parametrize("name", ["tape1", None], ids=["named", "bare MAC"])
def test_leftover_mac_entry_places_no_host(conn, leftover, vid, name):
    """#272: the host moved from the port on sw9 to one on sw1, and only
    the entry on sw9 is left over."""
    seed_site(conn)
    mac = "00:00:5e:00:53:72"
    if name:
        pdb.upsert_endpoint(conn, mac=mac, hostname=name, source="test")
    for sw, port, v in (("sw9", "0/7", 103), ("sw1", "0/8", 20)):
        iface(conn, dev(conn, sw, role="switch"), port, oper_status="up")
        conn.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                     "VALUES (?, ?, ?, 0, 'test')", (sw, port, v))
        conn.execute("INSERT INTO fdb (device, interface, mac, source, vlan) "
                     "VALUES (?, ?, ?, 'test', ?)", (sw, port, mac, v if vid else 0))

    def places():
        g = build_routed_graph(conn, _S())
        return ({r["key"] for r in g["rails"] if r["unnamed"] or name in r["host_names"]}
                | {l["rail"] for h in g["hosts"] if h["name"] == name for l in h["legs"]})
    assert places() == {"v20", "v103"}
    conn.execute(leftover)
    assert places() == {"v20"}


@pytest.mark.parametrize("status", ["provisioning", "unknown", None])
def test_a_switch_between_up_and_down_still_places_its_hosts(conn, status):
    seed_site(conn)
    conn.execute("UPDATE devices SET status = ? WHERE name = 'sw9'", (status,))
    conn.execute("INSERT INTO fdb (device, interface, mac, source, vlan) VALUES "
                 "('sw9', '0/7', '00:00:5e:00:53:72', 'test', 103)")
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:72", hostname="tape1", source="test")
    assert "tape1" in drawn_names(build_routed_graph(conn, _S()))


def test_host_on_a_port_untagged_in_two_vlans_stays_out(conn):
    """The platform reports no VLAN, so the port can't say which one it was."""
    seed_site(conn)
    dev(conn, "sw9", role="switch")
    conn.executemany("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                     "VALUES ('sw9', '0/7', ?, 0, 'test')", [(20,), (103,)])
    conn.execute("INSERT INTO fdb (device, interface, mac, source) VALUES "
                 "('sw9', '0/7', '00:00:5e:00:53:72', 'test')")
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:72", hostname="tape1", source="test")
    assert "tape1" not in drawn_names(build_routed_graph(conn, _S()))


def test_leftover_mac_entry_never_lists_a_vm_as_off(conn):
    """The box's list of powered-off VMs doesn't change while the switch
    still holds an entry for one."""
    _untagged_vm(conn)
    conn.execute("UPDATE devices SET status = 'down' WHERE name = 'app1'")
    hyp = conn.execute("SELECT id FROM devices WHERE name = 'hyp1'").fetchone()[0]
    iface(conn, hyp, "vmk0", ip="192.0.2.60")
    before = build_routed_graph(conn, _S())["hypervisors"]
    conn.execute("DELETE FROM fdb")
    assert build_routed_graph(conn, _S())["hypervisors"] == before


def test_switches_along_a_trunk_path_agree_on_one_place(conn):
    """A second switch that learned the MAC in another VLAN contradicts the
    first: an untagged adapter is in one VLAN, so neither is guessed. A
    leftover entry contradicts nothing."""
    _untagged_vm(conn)
    sw2 = dev(conn, "sw2", role="switch")
    iface(conn, sw2, "0/48", oper_status="up")
    _learn(conn, "sw2", "0/48", 103)
    assert _places(conn) == {"v103"}
    iface(conn, sw2, "0/9", oper_status="up")
    _learn(conn, "sw2", "0/9", 20)
    assert _places(conn) == set()
    iface(conn, sw2, "0/9", oper_status="down")
    assert _places(conn) == {"v103"}


def test_guest_that_tags_its_own_frames_is_on_each_learned_vlan(conn):
    _untagged_vm(conn, learned=[(20, "1/0/1"), (103, "1/0/1")])
    assert _places(conn) == set()
    conn.execute("INSERT INTO vnic_vlans (mac, vid, portgroup, source) "
                 "VALUES (?, 4095, 'trunk', 'test')", (NIC,))
    assert _places(conn) == {"v20", "v103"}


@pytest.mark.parametrize("known", ["interface", "arp", "ipam", "mgmt", "tag"])
def test_mac_table_never_moves_a_vm_adapter_that_has_a_place(conn, known):
    vm = _untagged_vm(conn, mgmt_ip="198.51.100.71" if known == "mgmt" else None)
    if known == "interface":
        iface(conn, vm, "Network adapter 1", ip="198.51.100.71")
    elif known == "arp":
        pdb.upsert_endpoint(conn, mac=NIC, ip="198.51.100.71", source="test")
    elif known == "ipam":
        conn.execute("INSERT INTO ipam_addresses (ip, hostname, mac) "
                     "VALUES ('198.51.100.71', 'app1', ?)", (NIC,))
    elif known == "tag":
        conn.execute("INSERT INTO vnic_vlans (mac, vid, portgroup, source) "
                     "VALUES (?, 20, 'servers', 'test')", (NIC,))
    assert _places(conn) == {"v20"}


def test_vms_own_address_leaves_its_other_adapters_to_the_mac_table(conn):
    """vCenter's guest address names no adapter. With two adapters left, the
    one learned on the address's network holds it, and the other is placed
    by its own VLAN."""
    vm = _untagged_vm(conn, mgmt_ip="198.51.100.71")
    iface(conn, vm, "Network adapter 2", mac=NIC2, oper_status="up")
    _learn(conn, "sw1", "1/0/1", 20, NIC2)
    guest = build_routed_graph(conn, _S())["hypervisors"][0]["guests"][0]
    assert {l["rail"]: l["ip"] for l in guest["legs"]} == {
        "v20": "198.51.100.71", "v103": None}


def test_mac_table_gives_routers_and_hypervisors_no_network(conn):
    """A router routes what its own addresses say, also when vCenter knows
    its VM by another name; a hypervisor's ports keep the places they had,
    also a nested one's adapters."""
    _untagged_vm(conn)
    fw = conn.execute("SELECT id FROM devices WHERE name = 'fw1'").fetchone()[0]
    iface(conn, fw, "vmx2", mac=NIC)            # fw1 is the VM app1
    hyp = conn.execute("SELECT id FROM devices WHERE name = 'hyp1'").fetchone()[0]
    for n, name in enumerate(("vmk1", "vmnic0", "Network adapter 1")):
        mac = f"02:00:00:00:27:0{n}"
        iface(conn, hyp, name, mac=mac, oper_status="up")
        _learn(conn, "sw1", "1/0/1", 103, mac)
    g = build_routed_graph(conn, _S())
    assert "v103" not in {r["key"] for r in g["rails"]}
    assert g["routers"][0]["rails"] == ["v1", "v20"]
    assert g["hypervisors"] == []


def _port_group(c, mac, vid):
    c.execute("INSERT INTO vnic_vlans (mac, vid, portgroup, source) "
              "VALUES (?, ?, 'pg', 'test')", (mac, vid))


@pytest.mark.parametrize("other", ["arp", "tagged", "disconnected", "guest-tagged"])
def test_vms_address_never_settles_an_adapter_if_another_can_hold_it(conn, other):
    """vCenter's guest address names no adapter. While adapter 1 holds it, or
    could, it says nothing about adapter 2, which the MAC table places."""
    vm = _untagged_vm(conn, learned=[], mgmt_ip="198.51.100.71")
    iface(conn, vm, "Network adapter 2", mac=NIC2, oper_status="up")
    _learn(conn, "sw1", "1/0/1", 103, NIC2)
    places = {"v20", "v103"}
    if other == "arp":
        pdb.upsert_endpoint(conn, mac=NIC, ip="198.51.100.71", source="test")
    elif other == "tagged":         # and the address's subnet has no VLAN id
        conn.execute("UPDATE subnets SET vlan = NULL WHERE vlan = 20")
        _port_group(conn, NIC, 20)
        places = {"net:198.51.100.0/24", "v20", "v103"}
    elif other == "disconnected":
        iface(conn, vm, "Network adapter 1", oper_status="down")
    else:                           # an address on each of two VLANs
        _port_group(conn, NIC, 4095)
        pdb.upsert_endpoint(conn, mac=NIC, ip="192.0.2.71", source="test")
        places = {"v1", "v20", "v103"}
    assert _places(conn) == places


def test_vms_address_goes_to_the_only_adapter_without_one(conn):
    """Adapter 1 has an address of its own on mgmt, so the VM's address on
    servers is adapter 2's, whatever VLAN a switch learns it in."""
    vm = _untagged_vm(conn, learned=[], mgmt_ip="198.51.100.71")
    iface(conn, vm, "Network adapter 2", mac=NIC2, oper_status="up")
    pdb.upsert_endpoint(conn, mac=NIC, ip="192.0.2.71", source="test")
    _learn(conn, "sw1", "1/0/1", 103, NIC2)
    assert _places(conn) == {"v1", "v20"}


def test_guests_own_interfaces_are_no_adapters(conn):
    """A VM that LibreNMS polls too has the guest's interfaces beside
    vCenter's adapters. They don't count when the VM's address looks for its
    adapter, and the MAC table gives them no place."""
    vm = _untagged_vm(conn, mgmt_ip="198.51.100.71")
    iface(conn, vm, "ens192", mac=NIC, oper_status="up")
    iface(conn, vm, "docker0", mac=NIC2, oper_status="up")
    assert _places(conn) == {"v20"}
    _learn(conn, "sw1", "1/0/1", 1, NIC2)
    assert _places(conn) == {"v20"}


def test_vm_adapter_in_a_vlan_patchbay_doesnt_know_stays_out(conn):
    _untagged_vm(conn, learned=[(999, "1/0/1")])
    g = build_routed_graph(conn, _S())
    assert g["hypervisors"] == []
    assert "v999" not in {r["key"] for r in g["rails"]}


def test_learned_vlan_beats_the_ports_access_vlan(conn):
    _untagged_vm(conn)
    _member(conn, "1/0/1", 20)
    assert _places(conn) == {"v103"}


@pytest.mark.parametrize("known", ["interface", "arp"])
def test_address_on_no_known_network_is_no_place(conn, known):
    vm = _untagged_vm(conn)
    if known == "interface":
        iface(conn, vm, "Network adapter 1", ip="198.18.5.1")
    else:
        pdb.upsert_endpoint(conn, mac=NIC, ip="198.18.5.1", source="test")
    assert _places(conn) == {"v103"}


@pytest.mark.parametrize("table", ["interfaces", "fdb", "vnic_vlans"])
def test_vm_adapter_macs_join_in_any_case(conn, table):
    nic = "02:00:00:00:26:ab"
    _untagged_vm(conn, learned=[(20, "1/0/1"), (103, "1/0/1")])
    conn.execute("UPDATE interfaces SET mac = ? WHERE mac = ?", (nic, NIC))
    conn.execute("UPDATE fdb SET mac = ?", (nic,))
    _port_group(conn, nic, 4095)
    conn.execute(f"UPDATE {table} SET mac = UPPER(mac)")
    assert _places(conn) == {"v20", "v103"}


def test_vm_adapter_without_a_status_is_placed(conn):
    _untagged_vm(conn)
    conn.execute("UPDATE interfaces SET oper_status = NULL "
                 "WHERE name = 'Network adapter 1'")
    assert _places(conn) == {"v103"}


def test_no_adapter_of_a_router_under_another_name_is_placed(conn):
    """vCenter lists fw1's VM as app1. fw1 reports adapter 1, not adapter 2,
    but both are the firewall's."""
    vm = _untagged_vm(conn, learned=[])
    iface(conn, vm, "Network adapter 2", mac=NIC2, oper_status="up")
    _learn(conn, "sw1", "1/0/1", 103, NIC2)
    assert _places(conn) == {"v103"}
    fw = conn.execute("SELECT id FROM devices WHERE name = 'fw1'").fetchone()[0]
    iface(conn, fw, "vmx2", mac=NIC)
    assert _places(conn) == set()


# --- typical sites: the builder must stay standing whatever shape a network
# takes and whichever sources happen to be configured ------------------------

def test_empty_database_builds_an_empty_graph(conn):
    g = build_routed_graph(conn, _S())
    assert g["rails"] == [] and g["hosts"] == [] and g["routers"] == []
    assert g["hypervisors"] == [] and g["aps"] == [] and g["tunnels"] == []


def test_flat_home_network_arp_only(conn):
    """One router, one subnet, no IPAM, no switches: every ARP sighting is
    a single-homed host on the one rail, named by hostname else address."""
    subnet(conn, "192.0.2.0/24")
    fw = dev(conn, "fw1", role="firewall")
    iface(conn, fw, "lan0", ip="192.0.2.1")
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:a1", source="opnsense",
                        ip="192.0.2.10", hostname="laptop")
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:a2", source="opnsense",
                        ip="192.0.2.11")
    pdb.upsert_endpoint(conn, mac="02:00:00:00:00:a3", source="opnsense",
                        ip="192.0.2.12", hostname="iPhone")     # privacy MAC
    g = build_routed_graph(conn, _S())
    assert len(g["rails"]) == 1
    r = g["rails"][0]
    assert r["key"] == "net:192.0.2.0/24" and r["routed"]
    assert sorted(r["host_names"]) == ["192.0.2.11", "iPhone", "laptop"]
    assert g["hosts"] == []


def test_router_without_addresses_draws_no_phantoms(conn):
    """The incident shape: a merge dropped the firewall's interface
    addresses. No network is routed, ARP rows carrying the firewall's own
    MACs stay the firewall, and IPAM 'gateway' rows never become a host."""
    seed_site(conn)
    fw = conn.execute("SELECT id FROM devices WHERE name = 'fw1'").fetchone()[0]
    conn.execute("UPDATE interfaces SET ip = NULL, mac = '00:00:5e:00:53:f0' "
                 "WHERE device_id = ? AND name = 'vmx0'", (fw,))
    conn.execute("UPDATE interfaces SET ip = NULL, mac = '00:00:5e:00:53:f1' "
                 "WHERE device_id = ? AND name = 'vmx1'", (fw,))
    for mac, ip in (("00:00:5e:00:53:f0", "192.0.2.1"), ("00:00:5e:00:53:f1", "198.51.100.1")):
        pdb.upsert_endpoint(conn, mac=mac, source="opnsense", ip=ip, hostname="gateway")
        conn.execute("INSERT INTO ipam_addresses (ip, hostname, mac) VALUES (?, 'gateway', ?)",
                     (ip, mac))
    g = build_routed_graph(conn, _S())
    assert g["routers"][0]["rails"] == []
    assert not any(h["name"] == "gateway" for h in g["hosts"])
    assert all("gateway" not in r["host_names"] for r in g["rails"])
    assert not any(r["routed"] for r in g["rails"])


def test_ipv6_only_sighting_counts_on_its_dual_stack_rail(conn):
    vlan(conn, 20, "servers")
    subnet(conn, "198.51.100.0/24", vlan=20)
    subnet(conn, "2001:db8:20::/64", vlan=20)
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:66", source="opnsense",
                        ip="2001:db8:20::66", hostname="v6only")
    g = build_routed_graph(conn, _S())
    by = {r["key"]: r for r in g["rails"]}
    assert by["v20"]["host_names"] == ["v6only"]


def test_arp_and_learned_vlan_fuse_without_ipam(conn):
    """No IPAM at all: ARP names a host on one network, the switch learned
    the same MAC in another VLAN — that is a dual-homed host, drawn."""
    seed_site(conn)
    conn.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                 "VALUES ('sw9', '1/0/7', 20, 1, 'test')")
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:55", source="opnsense",
                        ip="192.0.2.55", hostname="dual5")
    conn.execute("INSERT INTO fdb (device, interface, mac, source, vlan) VALUES "
                 "('sw9', '1/0/7', '00:00:5e:00:53:55', 'test', 103)")
    g = build_routed_graph(conn, _S())
    d = next(h for h in g["hosts"] if h["name"] == "dual5")
    assert {l["rail"]: l["iface"] for l in d["legs"]} == {"v1": "?", "v103": "fdb"}


def test_mixed_case_macs_join_across_sources(conn):
    """Sources disagree on MAC case; every join lowercases."""
    seed_site(conn)
    conn.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                 "VALUES ('sw9', '1/0/8', 103, 0, 'test')")
    conn.execute("INSERT INTO fdb (device, interface, mac, source) VALUES "
                 "('sw9', '1/0/8', '00:00:5E:00:53:AA', 'test')")
    conn.execute("INSERT INTO ipam_addresses (ip, hostname, mac) VALUES "
                 "('203.0.113.170', 'cam-aa.lan', '00:00:5E:00:53:aa')")
    g = build_routed_graph(conn, _S())
    by = {r["key"]: r for r in g["rails"]}
    assert by["v103"]["host_names"] == ["cam-aa"] or "cam-aa.lan" in by["v103"]["host_names"]
    assert by["v103"]["unnamed"] == 0


def test_sightings_outside_every_network_are_ignored(conn):
    """An address no rail contains (a stray static, a WAN neighbor) is not
    an error and not a rail: it just doesn't participate."""
    seed_site(conn)
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:99", source="opnsense",
                        ip="198.18.0.9", hostname="stray")
    g = build_routed_graph(conn, _S())
    assert {r["key"] for r in g["rails"]} == {"v1", "v20", "v103"}
    assert all("stray" not in r["host_names"] for r in g["rails"])


def test_wireless_clients_across_aps_stay_inside_wireless(conn):
    """Clients learned by any AP count inside that AP's box (folded into
    one wireless container by the page), never as loose hosts — even a
    dual-homed-looking pair of privacy MACs that share a hostname."""
    seed_site(conn)
    for ap in ("ap-a", "ap-b"):
        a = dev(conn, ap, role="ap")
        iface(conn, a, "eth0", ip=f"192.0.2.{20 if ap == 'ap-a' else 21}")
    pdb.upsert_endpoint(conn, mac="02:00:00:00:00:b1", source="unifi",
                        ip="192.0.2.31", hostname="iPad", device="ap-a", interface="home")
    pdb.upsert_endpoint(conn, mac="02:00:00:00:00:b2", source="unifi",
                        ip="198.51.100.31", hostname="iPad", device="ap-b", interface="home")
    g = build_routed_graph(conn, _S())
    groups = {a["name"]: a["groups"] for a in g["aps"]}
    assert groups == {"ap-a": {"v1": ["iPad"]}, "ap-b": {"v20": ["iPad"]}}
    assert not any(h["name"] == "ipad" for h in g["hosts"])
    by = {r["key"]: r for r in g["rails"]}
    assert "iPad" not in by["v1"]["host_names"]


def test_rail_evidence_ranks_who_reported_it(conn):
    """The evidence view paints a lane by its strongest reporter: a firewall
    interface (it routes it) beats a switch carrying the VLAN beats a
    hypervisor port group beats IPAM documentation alone."""
    seed_site(conn)                      # vlans/subnets: source 'test' -> other
    conn.execute("UPDATE vlans SET source = 'librenms' WHERE vid = 20")
    conn.execute("UPDATE subnets SET source = 'phpipam'")
    conn.execute("INSERT INTO vnic_vlans (mac, vid, portgroup, source) "
                 "VALUES ('00:00:5e:00:53:20', 103, 'iscsi', 'vsphere')")
    g = build_routed_graph(conn, _S())
    by = {r["key"]: r["evidence"] for r in g["rails"]}
    assert by["v20"] == ["firewall", "switch", "ipam"]
    assert by["v103"] == ["hypervisor", "ipam", "other"]   # nas1's leg, no router
    assert by["v1"][0] == "firewall"


def test_router_carries_its_parent(conn):
    seed_site(conn)
    conn.execute("UPDATE devices SET parent = 'hyp1' WHERE name = 'fw1'")
    g = build_routed_graph(conn, _S())
    assert g["routers"][0]["parent"] == "hyp1"


def test_virt_domain_named_after_the_vsphere_server(conn):
    """The lanes layout folds all hypervisors into one logical box named
    after the vSphere server — but only when the guest-aware collector
    (vsphere) owns at least one hypervisor row; a generic poller alone
    can't name the domain."""
    seed_site(conn)
    hid = dev(conn, "hyp1", role="hypervisor")
    iface(conn, hid, "vmk0", ip="192.0.2.9")
    s = _S()
    s.vsphere_host = "vcsa.example.net"
    g = build_routed_graph(conn, s)
    assert g["virt_platform"] is None            # source "test" names nothing
    assert g["virt_name"] is None
    pdb.upsert_device(conn, name="hyp2", source="vsphere", role="hypervisor",
                      status="up")
    g = build_routed_graph(conn, s)
    assert g["virt_platform"] == "vsphere"
    assert g["virt_name"] == "vcsa"              # FQDN shortens to its label
    s.vsphere_host = "192.0.2.200"
    assert build_routed_graph(conn, s)["virt_name"] == "192.0.2.200"


def test_rails_and_legs_carry_address_families(conn):
    """The protocol view (#50) paints by address family: a rail's families
    come from its subnets, a leg lists every address it holds on the
    network, and a rail knows its v4 and v6 gateways separately."""
    seed_site(conn)
    subnet(conn, "2001:db8:20::/64", vlan=20)
    fw = conn.execute("SELECT id FROM devices WHERE name='fw1'").fetchone()[0]
    nas = conn.execute("SELECT id FROM devices WHERE name='nas1'").fetchone()[0]
    iface(conn, fw, "vmx1", ip6="2001:db8:20::1")
    iface(conn, nas, "eth1", ip6="2001:db8:20::40")
    g = build_routed_graph(conn, _S())
    by = {r["key"]: r for r in g["rails"]}
    assert by["v20"]["families"] == [4, 6]
    assert by["v1"]["families"] == [4] and by["v103"]["families"] == [4]
    assert by["v20"]["gateway"] == "198.51.100.1"        # v4 stays THE gateway
    assert by["v20"]["gateway6"] == "2001:db8:20::1"
    assert by["v1"]["gateway6"] is None
    nas_leg = next(l for h in g["hosts"] if h["name"] == "nas1"
                   for l in h["legs"] if l["rail"] == "v20")
    assert nas_leg["ip"] == "198.51.100.40"
    assert nas_leg["ips"] == ["198.51.100.40", "2001:db8:20::40"]


def test_router_legs_carry_load(conn):
    """The load view (#50) heat-tints the router's per-network legs from
    its interface counters — busier direction over capacity, now and the
    24h peak — and the default route's drop from the WAN interface. A
    declared service capacity beats the port speed, as on the topology."""
    seed_site(conn)
    fw = conn.execute("SELECT id FROM devices WHERE name='fw1'").fetchone()[0]
    iface(conn, fw, "vmx0", in_bps=500_000_000, out_bps=100_000_000)   # 5% of 10G
    conn.execute("INSERT INTO rate_history (device, interface, ts, in_bps, out_bps) "
                 "VALUES ('fw1', 'vmx1', ?, 2000000000, 0)", (pdb.now() - 600,))
    # a counters-only sample (#83: discards) is not a bit rate, so no peak of 0
    pdb.record_rates(conn, "fw1", "vmx0", in_discards=40.0, ts=pdb.now() - 300)
    conn.execute("INSERT INTO routes (device, destination, gateway, interface, "
                 "proto, flags, source, last_seen) VALUES ('fw1', '0.0.0.0/0', "
                 "'192.0.2.254', 'vmx0', 'static', 'UGS', 'test', ?)", (pdb.now(),))
    g = build_routed_graph(conn, _S())
    load = g["routers"][0]["load"]
    assert load["v1"] == {"iface": "vmx0", "util": 5.0, "peak": None}
    assert load["v20"] == {"iface": "vmx1", "util": None, "peak": 20.0}
    assert g["peak_ready"] is True
    assert g["default"]["util"] == 5.0 and g["default"]["peak"] is None
    s = _S()
    s.capacities = {("fw1", "vmx0"): 1_000_000_000}      # a 1G circuit on a 10G port
    assert build_routed_graph(conn, s)["routers"][0]["load"]["v1"]["util"] == 50.0


# --- the routing tier: more than one router (#50) ----------------------------

def _default_route(c, dev, iface, gw):
    c.execute("INSERT INTO routes (device, destination, gateway, interface, proto, "
              "flags, source, last_seen) VALUES (?, '0.0.0.0/0', ?, ?, 'static', "
              "'UGS', 'test', ?)", (dev, gw, iface, pdb.now()))


def test_ha_pair_takes_two_columns_and_both_claim_each_lane(conn):
    """Two firewalls with addresses on the same networks (a CARP pair) both
    route them: the lane lists both claimants, the first's address is THE
    gateway, and the pair stands in successive columns — the default-route
    holder last, beside the cloud."""
    seed_site(conn)
    fw2 = dev(conn, "fw2", role="firewall")
    iface(conn, fw2, "vmx0", ip="192.0.2.2", speed_bps=10_000_000_000)
    iface(conn, fw2, "vmx1", ip="198.51.100.2", speed_bps=10_000_000_000)
    _default_route(conn, "fw2", "vmx0", "192.0.2.254")
    g = build_routed_graph(conn, _S())
    by = {r["key"]: r for r in g["rails"]}
    assert by["v1"]["routers"] == ["fw1", "fw2"]
    assert by["v1"]["gateway"] == "192.0.2.1"
    assert by["v1"]["gateways"] == [{"router": "fw1", "ip": "192.0.2.1"},
                                    {"router": "fw2", "ip": "192.0.2.2"}]
    rt = {r["name"]: r for r in g["routers"]}
    assert (rt["fw1"]["col"], rt["fw2"]["col"]) == (0, 1)
    assert rt["fw2"]["default"] and not rt["fw1"]["default"]
    assert rt["fw2"]["gateways"]["v20"] == {"ip": "198.51.100.2", "ip6": None}
    assert [d["device"] for d in g["defaults"]] == ["fw2"]


def test_inner_router_stands_before_the_edge_firewall(conn):
    """A core router routing its own VLANs, with a transit address on a
    network the edge firewall also routes, overlaps the firewall on that
    lane: it takes the first column and the firewall (the default route)
    the last, so the transit lane runs past the router to the firewall."""
    seed_site(conn)
    vlan(conn, 30, "core-lan"); subnet(conn, "198.18.30.0/24", vlan=30)
    rtr = dev(conn, "rtr1", role="router")
    iface(conn, rtr, "ge0", ip="198.51.100.5", speed_bps=1_000_000_000)   # transit on v20
    iface(conn, rtr, "ge1", ip="198.18.30.1", speed_bps=1_000_000_000)
    _default_route(conn, "fw1", "vmx0", "192.0.2.254")
    g = build_routed_graph(conn, _S())
    rt = {r["name"]: r for r in g["routers"]}
    assert rt["rtr1"]["rails"] == ["v20", "v30"] and rt["rtr1"]["col"] == 0
    assert rt["rtr1"]["role"] == "router" and rt["fw1"]["role"] == "firewall"   # drawn apart
    assert rt["fw1"]["col"] == 1 and rt["fw1"]["default"]
    by = {r["key"]: r for r in g["rails"]}
    assert by["v20"]["routers"] == ["fw1", "rtr1"]
    assert by["v30"]["routers"] == ["rtr1"] and by["v30"]["gateway"] == "198.18.30.1"


def test_two_egress_routers_each_hold_a_default(conn):
    """Multi-egress: two routers with a default route each and a free lane
    between them share a column and each get a cloud — `defaults` lists
    both, the first stays `default` for the single-router reading."""
    seed_site(conn)
    vlan(conn, 50, "lab"); subnet(conn, "198.18.50.0/24", vlan=50)
    pdb.upsert_endpoint(conn, mac="02:00:00:00:50:01", source="test", ip="198.18.50.9")
    settings = _S()
    settings.routed_order = ("1", "20", "50", "103")
    fw2 = dev(conn, "fw2", role="firewall")
    iface(conn, fw2, "vmx0", ip="203.0.113.2", speed_bps=10_000_000_000)   # v103 only
    _default_route(conn, "fw1", "vmx0", "192.0.2.254")
    _default_route(conn, "fw2", "vmx0", "203.0.113.254")
    g = build_routed_graph(conn, settings)
    assert [d["device"] for d in g["defaults"]] == ["fw1", "fw2"]
    assert g["default"]["device"] == "fw1"
    rt = {r["name"]: r for r in g["routers"]}
    assert rt["fw1"]["col"] == rt["fw2"]["col"] == 0      # a free lane between: they share
    assert rt["fw1"]["default"] and rt["fw2"]["default"]
    by = {r["key"]: r for r in g["rails"]}
    assert by["v1"]["wan"] and by["v103"]["wan"]             # both ways out draw
    # side by side with no lane between, one box's name row would cover the
    # other's end: a column each
    conn.execute("DELETE FROM endpoints")
    rt = {r["name"]: r for r in build_routed_graph(conn, settings)["routers"]}
    assert (rt["fw1"]["col"], rt["fw2"]["col"]) == (0, 1)


def test_uplink_counts_in_a_routers_span_but_not_its_networks(conn):
    """#227: a router's box covers its uplink's lane, so that lane counts
    when routers take columns; what the router routes doesn't change."""
    _wan_site(conn, "100.64.12.250/20", "2001:db8:ff::1/64")
    vlan(conn, 200, "lab"); subnet(conn, "198.18.200.0/24", vlan=200)
    rtr = dev(conn, "rtr1", role="router")
    iface(conn, rtr, "ge0", ip="198.18.200.1")
    g = build_routed_graph(conn, _S())
    assert [r["key"] for r in g["rails"]] == ["v1", "v20", "v103", "v200", "v299"]
    rt = {r["name"]: r for r in g["routers"]}
    assert rt["fw1"]["uplink"] == {"rail": "v299", "iface": "wan0",
                                   "ips": ["100.64.12.250/20", "2001:db8:ff::1/64"]}
    assert rt["fw1"]["rails"] == ["v1", "v20"] and "v299" not in rt["fw1"]["gateways"]
    assert "v299" not in rt["fw1"]["load"]
    # fw1's box passes v200 on its way to v299, so rtr1 can't share its column
    assert (rt["rtr1"]["col"], rt["fw1"]["col"]) == (0, 1)
    assert rt["rtr1"]["uplink"] is None


@pytest.mark.parametrize("ip, ip6, ips", [
    (None, None, ["100.64.0.1"]),                       # the next hop's family
    (None, "fe80::2/64", ["100.64.0.1"]),               # link-local says nothing
    ("100.64.12.250", "fe80::2%wan0/64", ["100.64.12.250"])])
def test_uplink_addresses_fall_back_to_the_next_hop(conn, ip, ip6, ips):
    _wan_site(conn, ip, ip6)
    assert build_routed_graph(conn, _S())["routers"][0]["uplink"]["ips"] == ips


@pytest.mark.parametrize("ip, ip6, families", [
    ("100.64.12.250/20", "2001:db8:ff::1/128", [4, 6]),
    ("100.64.12.250/20", "fe80::2/64", [4]),            # link-local says nothing
    ("100.64.12.250/20", None, [4]),
    (None, "2001:db8:ff::1/128", [6])])
def test_carrier_network_has_the_families_of_the_exit_addresses(conn, ip, ip6, families):
    """#800: a carrier often gives the firewall one IPv6 address, a /128,
    which names no subnet. The lane still carries IPv6, as its dot shows,
    and no other network changes."""
    _wan_site(conn, ip, ip6)
    by = {r["key"]: r for r in build_routed_graph(conn, _S())["rails"]}
    assert by["v299"]["families"] == families
    assert not any(":" in c for c in by["v299"]["subnets"])
    assert by["v1"]["families"] == by["v20"]["families"] == [4]


def test_default_route_without_a_lane_gives_no_uplink(conn):
    seed_site(conn)
    _default_route(conn, "fw1", "wan0", "100.64.0.1")
    assert build_routed_graph(conn, _S())["routers"][0]["uplink"] is None


def test_stale_gateway_rows_are_not_in_the_routed_graph(conn):
    seed_site(conn)
    now = pdb.now()
    conn.executemany(
        "INSERT INTO gateways (name, address, status, source, last_seen) "
        "VALUES (?, '192.0.2.254', 'Offline', 'opnsense', ?)",
        [("WAN_STALE", now - 30 * 86400)])
    conn.execute("INSERT INTO gateways (name, address, status, source, last_seen) "
                 "VALUES ('WAN_LIVE', '192.0.2.253', 'Online', 'opnsense', ?)", (now,))
    names = [g["name"] for g in build_routed_graph(conn, _S())["gateways"]]
    assert names == ["WAN_LIVE"]


def test_cloud_takes_the_default_routes_own_gateway_in_any_row_order():
    """The cloud label paired default route #i with gateway row #i, so a
    WireGuard gateway's "down" could label the internet while the WAN was
    up. Each default now carries the gateway whose address is its next
    hop, whatever order the rows arrive in; none matching means no label
    (#129)."""
    now = pdb.now()
    gw_rows = [("WG_GW", "198.18.99.1", "down"),
               ("WAN_DHCP", "192.0.2.254", "Online"),
               ("WAN2_DHCP", "fe80::1", "Online")]
    graphs = []
    for order in itertools.permutations(gw_rows):
        c = _fresh()
        seed_site(c)
        fw2 = dev(c, "fw2", role="firewall")
        iface(c, fw2, "vmx0", ip="203.0.113.2")
        fw3 = dev(c, "fw3", role="firewall")
        iface(c, fw3, "vmx0", ip="198.51.100.3")
        for name, addr, status in order:
            c.execute("INSERT INTO gateways (name, address, status, source, "
                      "last_seen) VALUES (?, ?, ?, 'opnsense', ?)",
                      (name, addr, status, now))
        _default_route(c, "fw1", "vmx0", "192.0.2.254")
        _default_route(c, "fw2", "vmx0", "203.0.113.254")      # no such gateway
        c.execute("INSERT INTO routes (device, destination, gateway, interface, "
                  "proto, flags, source, last_seen) VALUES ('fw3', '::/0', "
                  "'fe80::1%vmx0', 'vmx0', 'static', 'UGS', 'test', ?)", (now,))
        g = build_routed_graph(c, _S())
        by = {d["device"]: (d["gw"] or {}).get("name") for d in g["defaults"]}
        assert by == {"fw1": "WAN_DHCP", "fw2": None, "fw3": "WAN2_DHCP"}
        graphs.append(_graph_json(g))
        c.close()
    assert len(set(graphs)) == 1


def test_link_local_gateways_are_told_apart_by_zone():
    """Two WANs whose gateways are both fe80::1, on different interfaces:
    the zone picks the right one. A zone-less next hop matches a zoned
    gateway only when exactly one fits (#129)."""
    now = pdb.now()
    rows = [("WAN_A", "fe80::1%vmx0", "down"), ("WAN_B", "fe80::1%vmx1", "Online")]
    for hop, want in (("fe80::1%vmx1", "WAN_B"), ("fe80::1%vmx0", "WAN_A"),
                      ("fe80::1", None)):
        for order in itertools.permutations(rows):
            c = _fresh()
            seed_site(c)
            for name, addr, status in order:
                c.execute("INSERT INTO gateways (name, address, status, source, "
                          "last_seen) VALUES (?, ?, ?, 'opnsense', ?)",
                          (name, addr, status, now))
            c.execute("INSERT INTO routes (device, destination, gateway, interface, "
                      "proto, flags, source, last_seen) VALUES ('fw1', '::/0', ?, "
                      "'vmx1', 'static', 'UGS', 'test', ?)", (hop, now))
            (d,) = build_routed_graph(c, _S())["defaults"]
            assert (d["gw"] or {}).get("name") == want, (hop, order)
            c.close()


@pytest.mark.parametrize("seen_ago, status, leg", [
    (0, "down", False),                   # reported down now: the adapter is off
    (DEVICE_STALE_S + 60, "down", True),  # not seen: its last status is no word
    (DEVICE_STALE_S + 60, "up", True),
    (0, "up", True),
])
def test_a_vm_adapter_is_off_only_on_a_current_report(conn, seen_ago, status, leg):
    """An adapter no source has reported lately (#491) isn't read as off by
    the status it last had."""
    seed_site(conn)
    hid = dev(conn, "hyp1", role="hypervisor")
    iface(conn, hid, "vmk0", ip="192.0.2.9")
    vm = dev(conn, "guest8", role="vm", parent="hyp1")
    iface(conn, vm, "Network adapter 1", mac="00:00:5e:00:53:88", oper_status=status)
    conn.execute("UPDATE interfaces SET last_seen = ? WHERE mac = '00:00:5e:00:53:88'",
                 (pdb.now() - seen_ago,))
    conn.execute("INSERT INTO fdb (device, interface, mac, source, vlan) "
                 "VALUES ('sw9', '1/0/11', '00:00:5e:00:53:88', 'test', 20)")
    g = build_routed_graph(conn, _S())
    placed = [k for hy in g["hypervisors"] for k, names in hy["groups"].items()
              if "guest8" in names]
    assert (placed == ["v20"]) is leg


def _monitored(c, name, ports, role="router"):
    """A router whose addresses only LibreNMS reports (#758)."""
    did = dev(c, name, role=role)
    for port, columns in ports.items():
        pdb.upsert_interface(c, device_id=did, name=port, source="librenms", **columns)
    pdb.set_state(c, pdb.LIBRENMS_ADDRESSES, json.dumps({name: ports}))


@pytest.mark.parametrize("name", ["a-router", "z-router"])
@pytest.mark.parametrize("role", ["router", "firewall"])
def test_a_firewall_stays_the_gateway_beside_a_monitored_router(conn, name, role):
    subnet(conn, "192.0.2.0/24")                # transit
    subnet(conn, "2001:db8:1::/64")
    subnet(conn, "198.51.100.0/24")             # behind the router
    fw = dev(conn, "m-fw", role="firewall")
    pdb.upsert_interface(conn, device_id=fw, name="vmx0", source="opnsense", ip="192.0.2.1/24")
    pdb.upsert_interface(conn, device_id=fw, name="vmx1", source="opnsense",
                         ip="2001:db8:1::1/64")
    before = build_routed_graph(conn, _S)
    _monitored(conn, name, {"eth0": {"ip": "192.0.2.2/24", "ip6": "2001:db8:1::2/64"},
                            "eth1": {"ip": "198.51.100.1/24"}}, role=role)
    g = build_routed_graph(conn, _S)
    rails = {r["key"]: r for r in g["rails"]}
    transit = rails["net:192.0.2.0/24"]
    assert transit["gateway"] == "192.0.2.1/24" and transit["gateway6"] is None
    assert transit["routers"] == ["m-fw", name]
    assert rails["net:2001:db8:1::/64"]["gateway"] == "2001:db8:1::1/64"
    assert rails["net:198.51.100.0/24"]["gateway"] == "198.51.100.1/24"
    assert [r["name"] for r in g["routers"]] == sorted(["m-fw", name])
    # nothing about the firewall changed
    fw_after = next(r for r in g["routers"] if r["name"] == "m-fw")
    assert fw_after["gateways"] == before["routers"][0]["gateways"]
