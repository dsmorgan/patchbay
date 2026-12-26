"""pfSense as its REST API package (2.11, on pfSense CE 2.9) answers: networks,
clients, tunnels, and the firewall's name (#765, #226, #255). IPsec, OpenVPN
clients, and VLANs have the shape of the package's own models."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import httpx
import pytest

from patchbay import attention, db, expected_tunnels
from patchbay.collectors.pfsense import NAME_KEY, PfsenseCollector
from patchbay.config import load_settings
from patchbay.normalize import normalize
from patchbay.routed import build_routed_graph

OWN_WAN, OWN_LAN, HOST, ISP = (f"02:00:00:00:00:{n}" for n in ("01", "02", "10", "fe"))
WG = {"id": 2, "name": "WG_GW", "srcip": "198.51.100.1", "monitorip": "198.51.100.1",
      "delay": None, "stddev": None, "loss": None, "status": "online", "substatus": "none"}


def _live(name, hwif, mac, ip=None, mask=None, **more):
    return {"name": name, "descr": name.upper(), "hwif": hwif, "macaddr": mac, "enable": False,
            "status": "up", "ipaddr": ip, "subnet": mask, "linklocal": None, "ipaddrv6": None,
            "subnetv6": None, "media": "autoselect", "gateway": None, "gatewayv6": None, **more}


def _config(name, hwif, ip, length=None, **more):
    return {"id": name, "if": hwif, "enable": True, "descr": name.upper(), "ipaddr": ip,
            "subnet": length, "gateway": None, "ipaddrv6": None, "subnetv6": None,
            "gatewayv6": None, **more}


ANSWERS = {
    "status/interfaces": [
        _live("wan", "vmx0", OWN_WAN, "203.0.113.9", "255.255.255.0", gateway="203.0.113.1",
              linklocal="fe80::1%vmx0", ipaddrv6="2001:db8:f::9", subnetv6="128",
              gatewayv6="fe80::fe%vmx0"),
        _live("lan", "vmx1", OWN_LAN, "192.0.2.1", "255.255.255.0"),
        _live("opt1", "tun_wg0", None, "198.51.100.1", "255.255.255.0"),
    ],
    "interfaces": [
        _config("wan", "vmx0", "dhcp", gateway="", ipaddrv6="dhcp6"),
        _config("lan", "vmx1", "192.0.2.1", 24),
        _config("opt1", "tun_wg0", "198.51.100.1", 24),
    ],
    "status/gateways": [
        {"name": "WAN_DHCP6", "srcip": "fe80::1%vmx0", "monitorip": "fe80::fe%vmx0",
         "delay": 0.4, "stddev": 0.3, "loss": 0, "status": "online", "substatus": "none"},
        {"name": "WAN_DHCP", "srcip": "203.0.113.9", "monitorip": "203.0.113.1",
         "delay": 0.4, "stddev": 0.3, "loss": 0, "status": "online", "substatus": "none"},
        WG],
    "routing/gateway/default": {"defaultgw4": "WAN_DHCP", "defaultgw6": "WAN_DHCP6"},
    "system/version": {"version": "2.9.2-RELEASE", "base": "2.9.2", "patch": "0"},
    "system/hostname": {"hostname": "Edge1", "domain": "example.net"},
    "status/openvpn/servers": [
        {"id": 0, "name": "road UDP4:1194", "mode": "server_tls_user", "port": "1194", "vpnid": 1,
         "mgmt": "server1", "conns": [], "routes": []}],
    "status/openvpn/clients": [],
    "status/ipsec/sas": [],
    "services/dhcp_servers": [{"id": "lan", "interface": "lan", "enable": True, "staticmap": [
        {"parent_id": "lan", "id": 0, "mac": HOST, "ipaddr": "192.0.2.10", "hostname": "host1"},
        {"parent_id": "lan", "id": 1, "mac": "", "cid": "x", "ipaddr": "192.0.2.11"}]}],
    "status/dhcp_server/leases": [
        {"ip": "192.0.2.10", "mac": HOST, "hostname": "host1", "if": "lan", "starts": "",
         "ends": "", "active_status": "static", "online_status": "active/online"},
        {"ip": "192.0.2.100", "mac": HOST, "hostname": None, "if": None,
         "active_status": "expired", "online_status": "idle/offline"}],
    "diagnostics/arp_table": [
        {"hostname": "?", "ip_address": "203.0.113.1", "mac_address": ISP, "interface": "WAN",
         "permanent": False, "dnsresolve": ""},
        {"hostname": "?", "ip_address": "192.0.2.1", "mac_address": OWN_LAN, "interface": "LAN",
         "permanent": True, "dnsresolve": "edge1.example.net"},
        {"hostname": "?", "ip_address": "192.0.2.10", "mac_address": HOST, "interface": "LAN",
         "permanent": False, "dnsresolve": "ptr-name"},
        {"hostname": "?", "ip_address": "192.0.2.99", "mac_address": "", "permanent": False,
         "dnsresolve": ""},
        {"hostname": "?", "ip_address": "192.0.2.98", "mac_address": "(incomplete)",
         "permanent": False, "dnsresolve": ""}],
}
OPTIONAL = sorted(set(ANSWERS) - {
    "status/interfaces", "interfaces", "status/gateways", "services/dhcp_servers"})


class Firewall:
    """What it answers; an int is a refusal, an exception a lost connection."""

    def __init__(self, conn, clean_env, monkeypatch):
        self.answers = copy.deepcopy(ANSWERS)
        self.conn, self.env = conn, clean_env
        self.at("192.0.2.1")
        clean_env.setenv("PFSENSE_API_KEY", "k")
        real = httpx.Client
        monkeypatch.setattr(httpx, "Client", lambda **kw: real(
            **{**kw, "transport": httpx.MockTransport(self.answer)}))

    def at(self, host):
        self.env.setenv("PFSENSE_HOST", f"https://{host}")

    def answer(self, request):
        said = self.answers[request.url.path.removeprefix("/api/v2/")]
        if isinstance(said, Exception):
            raise said
        if isinstance(said, int):
            return httpx.Response(said, json={"code": said, "data": []})
        return httpx.Response(200, json={"code": 200, "data": said})

    def poll(self):
        summary = PfsenseCollector().collect(load_settings(), self.conn)
        normalize(self.conn)
        return summary

    def rows(self, sql):
        return [tuple(r) for r in self.conn.execute(sql)]

    def tunnels(self):
        return {r[0]: r[1:] for r in self.rows(
            "SELECT name, type, peer, interface, status, detail FROM tunnels")}


@pytest.fixture
def fw(conn, clean_env, monkeypatch):
    return Firewall(conn, clean_env, monkeypatch)


def _everything(fw):
    return {t: fw.rows(f"SELECT {c} FROM {t} ORDER BY 1, 2, 3") for t, c in {
        "devices": "name, os, mgmt_ip", "tunnels": "device, name, status",
        "subnets": "cidr, vlan, description", "routes": "device, destination, gateway",
        "gateways": "name, status, address", "endpoints": "mac, ip, hostname",
        "address_sightings": "mac, ip, kind"}.items()}


# --- networks, version, and the way out (#765) ----------------------------------

def test_addresses_have_their_prefix_and_the_version_is_read(fw):
    fw.poll()
    assert fw.rows("SELECT name, ip, ip6 FROM interfaces ORDER BY name") == [
        ("vmx0", "203.0.113.9/24", "2001:db8:f::9/128"), ("vmx1", "192.0.2.1/24", None)]
    assert fw.rows("SELECT os, mgmt_ip FROM devices") == [("pfsense 2.9.2", "192.0.2.1")]


def test_routed_shows_its_networks_and_the_internet_without_another_source(fw):
    fw.poll()
    g = build_routed_graph(fw.conn, load_settings())
    (lan,) = g["rails"]
    assert (lan["name"], lan["subnets"], lan["gateway"]) == ("LAN", ["192.0.2.0/24"], "192.0.2.1/24")
    assert lan["host_names"] == ["host1"]
    (out,) = g["defaults"]
    assert (out["device"], out["interface"], out["gw"]["name"]) == ("edge1", "vmx0", "WAN_DHCP")
    assert [w["cidr"] for w in attention.wan_networks(fw.conn)] == ["203.0.113.0/24"]


def test_a_vlan_and_a_delegated_prefix_are_networks_and_a_disabled_port_is_none(fw):
    fw.answers["interfaces"] += [
        _config("opt2", "vmx1.20", "198.18.20.1", 24, ipaddrv6="track6"),
        _config("opt3", "vmx1.30", "198.18.30.1", 24, enable=False)]
    fw.answers["status/interfaces"].append(_live(
        "opt2", "vmx1.20", OWN_LAN, "198.18.20.1", "255.255.255.0", ipaddrv6="2001:db8:20::1",
        subnetv6="64"))
    fw.poll()
    assert fw.rows("SELECT cidr, vlan, description FROM subnets ORDER BY cidr") == [
        ("192.0.2.0/24", None, "LAN"), ("198.18.20.0/24", 20, "OPT2"),
        ("2001:db8:20::/64", 20, "OPT2")]
    del fw.answers["interfaces"][1]
    fw.poll()
    assert ("192.0.2.0/24",) not in fw.rows("SELECT cidr FROM subnets")


@pytest.mark.parametrize("book", [True, False])      # a network without documented addresses
def test_ipam_keeps_its_own_networks_whichever_source_came_first(fw, book):
    def ipam(vlan):
        db.save_subnets(fw.conn, source="phpipam", rows=[
            {"cidr": "192.0.2.0/24", "description": "Home", "vlan": vlan}])
        db.save_ipam_addresses(fw.conn, source="phpipam", rows=[
            {"ip": "192.0.2.10", "subnet": "192.0.2.0/24"}] if book else [])
    db.save_configured_sources(fw.conn, ["pfsense", "phpipam"])
    for vlan in (10, 20):
        fw.poll()
        assert fw.rows("SELECT cidr FROM subnets") == [("192.0.2.0/24",)]
        ipam(vlan)
        stored = [(vlan, "Home", "phpipam")]
        assert fw.rows("SELECT vlan, description, source FROM subnets") == stored
        fw.poll()
        assert fw.rows("SELECT vlan, description, source FROM subnets") == stored
    db.save_configured_sources(fw.conn, ["pfsense"])       # phpIPAM is gone
    fw.poll()
    assert fw.rows("SELECT source FROM subnets") == [("pfsense",)]


def _second_uplink(fw):
    """WAN2, for both IP versions."""
    fw.answers["interfaces"].append(_config("opt2", "vmx2", "198.18.0.2", 24, gateway="WAN2_GW"))
    fw.answers["status/interfaces"].append(_live(
        "opt2", "vmx2", OWN_LAN, "198.18.0.2", "255.255.255.0", gateway="198.18.0.1",
        ipaddrv6="2001:db8:2::2", subnetv6="64", gatewayv6="2001:db8:2::1"))
    more = {"delay": 1, "stddev": 1, "loss": 0, "status": "online", "substatus": "none"}
    fw.answers["status/gateways"] += [
        {"name": "WAN2_GW", "srcip": "198.18.0.2", "monitorip": "198.18.0.1", **more},
        {"name": "WAN2_GW6", "srcip": "2001:db8:2::2", "monitorip": "2001:db8:2::1", **more}]


def _ways_out(fw):
    return dict(fw.rows("SELECT destination, interface FROM routes"))


BOTH = {"0.0.0.0/0": "vmx2", "::/0": "vmx2"}


@pytest.mark.parametrize("four, six, way_out", [
    ("WAN_DHCP", "-", {"0.0.0.0/0": "vmx0"}),
    ("WAN2_GW", "WAN_DHCP6", {"0.0.0.0/0": "vmx2", "::/0": "vmx0"}),
    ("A_GROUP", "WAN2_GW6", {"::/0": "vmx2"}),      # two could be it
    ("", "WAN2_GW6", {"::/0": "vmx2"}),
    ("-", "-", {}), ("WG_GW", "WAN2_GW6", {"::/0": "vmx2"})])
def test_the_way_out_follows_the_default_gateway_and_is_never_a_guess(fw, four, six, way_out):
    _second_uplink(fw)
    fw.answers["routing/gateway/default"] = {"defaultgw4": "WAN2_GW", "defaultgw6": "WAN2_GW6"}
    fw.poll()
    assert _ways_out(fw) == BOTH
    fw.answers["routing/gateway/default"] = {"defaultgw4": four, "defaultgw6": six}
    fw.poll()
    assert _ways_out(fw) == way_out
    assert ("198.18.0.0/24",) not in fw.rows("SELECT cidr FROM subnets")


@pytest.mark.parametrize("default, way_out", [
    ("A_GROUP", {"0.0.0.0/0": "vmx0"}), ("", {"0.0.0.0/0": "vmx0"}), ("-", {}), ("WG_GW", {})])
def test_with_one_uplink_a_group_is_that_one_and_a_tunnel_is_none(fw, default, way_out):
    fw.poll()
    fw.answers["routing/gateway/default"] = {"defaultgw4": default, "defaultgw6": "-"}
    fw.poll()
    assert _ways_out(fw) == way_out


@pytest.mark.parametrize("refusal", [403, 404, 500, httpx.ReadTimeout("slow")])
@pytest.mark.parametrize("path", [
    "routing/gateway/default", "status/gateways", "status/interfaces", "interfaces"])
def test_a_refusal_with_two_uplinks_keeps_the_way_out_of_both_ip_versions(fw, path, refusal):
    _second_uplink(fw)
    fw.answers["routing/gateway/default"] = {"defaultgw4": "WAN2_GW", "defaultgw6": "WAN2_GW6"}
    fw.poll()
    fw.answers[path] = refusal
    if path in OPTIONAL or refusal in (403, 404):
        fw.poll()
    else:
        with pytest.raises(httpx.HTTPError):
            fw.poll()
    assert _ways_out(fw) == BOTH


def test_a_refusal_keeps_only_the_ip_version_that_it_leaves_open(fw):
    """IPv6 has one uplink, which settles it, and must not take IPv4 along."""
    _second_uplink(fw)
    fw.answers["status/interfaces"][-1]["gatewayv6"] = None
    fw.answers["routing/gateway/default"] = {"defaultgw4": "WAN2_GW", "defaultgw6": "-"}
    fw.poll()
    assert _ways_out(fw) == {"0.0.0.0/0": "vmx2"}
    fw.answers["routing/gateway/default"] = 403
    fw.poll()
    assert _ways_out(fw) == BOTH | {"::/0": "vmx0"}


@pytest.mark.parametrize("default", [{"defaultgw4": "WAN_DHCP", "defaultgw6": "-"},
                                     {"defaultgw4": "", "defaultgw6": "-"}])
def test_the_internet_has_its_gateway_when_that_monitors_another_host(fw, default):
    fw.answers["status/gateways"][1]["monitorip"] = "198.51.100.200"
    fw.answers["routing/gateway/default"] = default
    fw.poll()
    (out,) = build_routed_graph(fw.conn, load_settings())["defaults"]
    assert (out["gw"]["name"], out["gw"]["address"]) == ("WAN_DHCP", "203.0.113.1")


# --- clients ---------------------------------------------------------------------

def test_clients_come_from_mappings_active_leases_and_arp(fw):
    fw.answers["status/dhcp_server/leases"].append(
        {"ip": "192.0.2.101", "mac": "02:00:00:00:00:11", "hostname": "lap", "if": "lan",
         "active_status": "active", "online_status": "active/online"})
    fw.poll()
    assert fw.rows("SELECT mac, ip, hostname FROM endpoints ORDER BY mac") == [
        (HOST, "192.0.2.10", "host1"), ("02:00:00:00:00:11", "192.0.2.101", "lap"),
        (ISP, "203.0.113.1", None)]
    assert fw.rows("SELECT mac, ip, kind FROM address_sightings ORDER BY kind, ip") == [
        (HOST, "192.0.2.10", "arp"), (ISP, "203.0.113.1", "arp"),
        ("02:00:00:00:00:11", "192.0.2.101", "lease"), (HOST, "192.0.2.10", "static")]


def test_a_client_with_a_mapping_has_the_address_that_arp_shows(fw):
    """It got a mapping, and still uses the lease from before."""
    fw.answers["status/dhcp_server/leases"][1]["active_status"] = "active"
    fw.answers["diagnostics/arp_table"][2]["ip_address"] = "192.0.2.100"
    fw.poll()
    assert (HOST, "192.0.2.100", "host1") in fw.rows("SELECT mac, ip, hostname FROM endpoints")


def test_the_leases_name_the_mappings_for_a_key_that_cant_read_the_servers(fw):
    fw.answers["services/dhcp_servers"] = 403
    fw.poll()
    assert fw.rows("SELECT mac, ip FROM address_sightings WHERE kind = 'static'") == [
        (HOST, "192.0.2.10")]


# --- an older package, and a key with fewer rights ----------------------------------

@pytest.mark.parametrize("refusal", [403, 404, 500, httpx.ReadTimeout("slow")])
@pytest.mark.parametrize("path", OPTIONAL)
def test_a_refused_request_keeps_what_it_gave(fw, path, refusal):
    fw.poll()
    before = _everything(fw)
    fw.answers[path] = refusal
    assert path in fw.poll()
    assert _everything(fw) == before


def test_a_key_with_only_the_earlier_rights_still_polls(fw):
    fw.answers.update(dict.fromkeys(OPTIONAL, 403))
    assert "2 interfaces" in fw.poll()
    assert fw.rows("SELECT name, os FROM devices") == [("192.0.2.1", None)]


@pytest.mark.parametrize("path", OPTIONAL)
@pytest.mark.parametrize("shape", ["error", {"a": 1}, [None, "x"], None])
def test_an_answer_of_another_shape_doesnt_fail_the_poll(fw, path, shape):
    fw.answers[path] = shape
    assert "2 interfaces" in fw.poll()


@pytest.mark.parametrize("path", ["interfaces", "status/interfaces"])
def test_a_refused_core_request_fails_or_keeps_as_before(fw, path):
    fw.poll()
    before = fw.rows("SELECT cidr FROM subnets"), fw.rows("SELECT destination FROM routes")
    fw.answers[path] = 403
    fw.poll()
    assert (fw.rows("SELECT cidr FROM subnets"), fw.rows("SELECT destination FROM routes")) == before
    fw.answers[path] = 500
    with pytest.raises(httpx.HTTPStatusError):
        fw.poll()


# --- the firewall's name ----------------------------------------------------------

def _names(fw):
    return [r[0] for r in fw.rows("SELECT name FROM devices ORDER BY name")]


def test_a_new_firewall_has_its_hostname_and_keeps_it(fw):
    fw.poll()
    assert _names(fw) == ["edge1"]
    for said in (403, {"hostname": "other", "domain": "example.net"}):
        fw.answers["system/hostname"] = said
        fw.poll()
        assert _names(fw) == ["edge1"]
    assert json.loads(db.get_state(fw.conn, NAME_KEY)) == {"address": "192.0.2.1", "name": "edge1"}


def test_one_stored_by_its_address_keeps_that_name_and_what_hangs_on_it(fw):
    db.upsert_device(fw.conn, name="192.0.2.1", source="pfsense", role="firewall", status="up")
    fw.conn.execute("INSERT INTO positions (name, x, y) VALUES ('192.0.2.1', 1, 2)")
    expected_tunnels.add(fw.conn, "192.0.2.1", "openvpn", "road UDP4:1194")
    fw.poll()
    fw.poll()
    assert _names(fw) == ["192.0.2.1"]
    assert fw.rows("SELECT name FROM positions") == [("192.0.2.1",)]
    assert attention._expected_tunnel_missing(fw.conn, db.now(), []) == []


def test_one_that_an_alias_ties_to_its_address_keeps_it(fw):
    db.upsert_device(fw.conn, name="fw-lan", source="librenms", role="firewall", status="up")
    fw.conn.execute("INSERT INTO aliases (alias, canonical, kind) VALUES ('fw-lan', '192.0.2.1', ?)",
                    (db.ALIAS_SEED,))
    fw.poll()
    assert "192.0.2.1" in _names(fw) and "edge1" not in _names(fw)


@pytest.mark.parametrize("address, names", [
    ("192.0.2.1", ["edge1"]), ("203.0.113.9", ["edge1"]), (None, ["edge1"]),
    ("198.18.0.77", ["192.0.2.1", "edge1"])])       # another box with that name
def test_the_name_joins_what_another_source_calls_the_same_box(fw, address, names):
    db.upsert_device(fw.conn, name="Edge1.example.net", source="librenms", role="firewall",
                     status="up", mgmt_ip=address)
    fw.poll()
    fw.poll()
    assert _names(fw) == names


@pytest.mark.parametrize("hostname", [None, 7, "", "localhost", "198.51.100.7"])
def test_a_hostname_that_is_no_name_isnt_used(fw, hostname):
    fw.answers["system/hostname"] = {"hostname": hostname}
    fw.poll()
    assert _names(fw) == ["192.0.2.1"]


def test_a_firewall_set_up_by_name_has_that_name(fw):
    fw.at("fw7.example.net")
    fw.poll()
    assert _names(fw) == ["fw7"]


# --- tunnels (#226, #255) -----------------------------------------------------------

def _gateways(fw):
    return {r[0]: r[1:] for r in fw.rows("SELECT name, address, status, loss, delay FROM gateways")}


NOBODY_LOOKS = (None, db.GATEWAY_UNMONITORED, None, None)


def test_an_unmonitored_wireguard_gateway_isnt_up_and_has_no_peer(fw):
    fw.poll()
    assert fw.tunnels()["WG_GW"] == (
        "wireguard", None, "tun_wg0", db.GATEWAY_UNMONITORED, None)
    assert _gateways(fw)["WG_GW"] == NOBODY_LOOKS


@pytest.mark.parametrize("more, stored, gateway", [
    ({"monitorip": "198.51.100.2", "loss": 0, "delay": 9.5}, ("198.51.100.2", "up", None),
     ("198.51.100.2", "up", "0", "9.5")),
    # monitoring is on without a Monitor IP: it pings the firewall itself
    ({"loss": 0, "delay": 0.1}, (None, db.GATEWAY_UNMONITORED, None), NOBODY_LOOKS),
    ({"monitorip": "192.0.2.1", "loss": 0, "delay": 0.1},
     (None, db.GATEWAY_UNMONITORED, None), NOBODY_LOOKS),
    ({"loss": 100, "delay": 0, "status": "down", "substatus": "highloss"},
     (None, "down", "loss 100"), (None, "down", "100", "0")),
    ({"monitorip": "none", "status": "down", "substatus": "force_down"}, (None, "down", None),
     (None, db.GATEWAY_FORCED_DOWN, None, None))])
def test_a_wireguard_gateway_is_a_gateway_and_says_how_its_tunnel_is(fw, more, stored, gateway):
    # by its port: the name doesn't say that this is a tunnel
    fw.answers["status/gateways"][2] = {**WG, "name": "SITE_B", **more}
    fw.poll()
    _, peer, port, status, detail = fw.tunnels()["SITE_B"]
    assert (peer, status, detail) == stored and port == "tun_wg0"
    assert _gateways(fw)["SITE_B"] == gateway


@pytest.mark.parametrize("port", ["gif0", "gre0", "ipsec1", "ovpnc1"])
def test_a_gateway_on_any_other_tunnel_is_a_gateway_with_its_alert(fw, port):
    """A Hurricane Electric tunnel, a routed IPsec, and an OpenVPN client."""
    fw.answers["interfaces"].append(_config("opt3", port, "198.18.9.1", 30))
    more = {"srcip": "198.18.9.1", "delay": 0, "stddev": 0, "substatus": "none"}
    fw.answers["status/gateways"] += [
        {"name": "FAR", "monitorip": "198.18.9.2", "loss": 100, "status": "down", **more},
        {"name": "HOME_VPNV4", "monitorip": "198.18.9.1", "loss": None, "status": "online",
         **more, "delay": None, "stddev": None}]
    fw.poll()
    assert _gateways(fw)["FAR"] == ("198.18.9.2", "down", "100", "0")
    assert _gateways(fw)["HOME_VPNV4"] == NOBODY_LOOKS
    assert not {"FAR", "HOME_VPNV4"} & set(fw.tunnels())
    (item,) = attention._gateway_degraded(fw.conn, load_settings(), db.now(), [])
    assert item["key"] == "gateway:FAR"


def test_a_down_wireguard_gateway_alerts_as_a_gateway_and_as_an_expected_tunnel(fw):
    """As on OPNsense, where the peer is the tunnel."""
    fw.answers["status/gateways"][2] = {**WG, "loss": 100, "delay": 0, "status": "down"}
    fw.poll()

    def rules():
        return [i["rule"] for i in (
            *attention._gateway_degraded(fw.conn, load_settings(), db.now(), []),
            *attention._expected_tunnel_missing(fw.conn, db.now(), []))]
    assert rules() == ["gateway-degraded"]
    expected_tunnels.add(fw.conn, "edge1", "wireguard", "WG_GW")
    assert rules() == ["gateway-degraded", "expected-tunnel-missing"]


def test_a_router_with_the_link_local_address_of_another_port_is_monitored(fw):
    """pfSense gives its LAN fe80::1:1, so one behind another has both."""
    fw.answers["status/interfaces"][1]["linklocal"] = "fe80::1:1%vmx1"
    fw.answers["status/interfaces"][0]["gatewayv6"] = "fe80::1:1%vmx0"
    fw.answers["status/gateways"][0]["monitorip"] = "fe80::1:1%vmx0"
    fw.poll()
    assert _gateways(fw)["WAN_DHCP6"][:2] == ("fe80::1:1%vmx0", "up")
    fw.answers["status/gateways"][0]["monitorip"] = "fe80::1%vmx0"
    fw.poll()
    assert _gateways(fw)["WAN_DHCP6"][1] == db.GATEWAY_UNMONITORED


def test_openvpn_servers_and_clients_are_tunnels(fw):
    conn_ = {"common_name": "a", "remote_host": "198.51.100.9:5000", "virtual_addr": "198.51.100.130"}
    server = fw.answers["status/openvpn/servers"][0]
    fw.answers["status/openvpn/servers"] += [
        {**server, "name": "busy UDP4:1195", "mgmt": "server2", "conns": [conn_, conn_]},
        {**server, "name": "off UDP4:1196", "mgmt": "server3", "conns": [
            {"common_name": "[error]", "remote_host": "Unable to contact daemon"}]},
        {**server, "name": "site UDP4:1197", "mgmt": "server8", "mode": "p2p_tls"},
        {**server, "name": "far UDP4:1198", "mgmt": "server9", "mode": "p2p_tls", "conns": [conn_]},
        {**server, "name": "twin", "mgmt": "server4"}]
    client = {"port": None, "status": "up", "state": "CONNECTED", "remote_host": "198.51.100.8"}
    fw.answers["status/openvpn/clients"] = [
        {**client, "name": "out UDP4", "mgmt": "client5"},
        {**client, "name": "lost UDP4", "mgmt": "client6", "remote_host": None,
         "status": "reconnecting; ping-restart"},
        {**client, "name": "twin", "mgmt": "client7", "status": "down"}]
    fw.poll()
    assert {n: (t[1], t[3], t[4]) for n, t in fw.tunnels().items() if t[0] == "openvpn"} == {
        "road UDP4:1194": (None, "up", None), "busy UDP4:1195": (None, "up", "2 clients"),
        "site UDP4:1197": (None, "down", None), "far UDP4:1198": (None, "up", "1 client"),
        "off UDP4:1196": (None, "down", None), "out UDP4": ("198.51.100.8", "up", None),
        "lost UDP4": (None, "reconnecting", None),
        "twin (server4)": (None, "up", None), "twin (client7)": ("198.51.100.8", "down", None)}


def test_ipsec_sas_of_one_connection_are_one_tunnel(fw):
    sa = {"con_id": "con1", "uniqueid": 1, "version": 2, "state": "CONNECTING",
          "remote_host": "198.51.100.7", "child_sas": []}
    fw.answers["status/ipsec/sas"] = [
        sa, {**sa, "uniqueid": 2, "state": "ESTABLISHED"}, {**sa, "uniqueid": 3},
        {**sa, "con_id": "con2"}]
    fw.poll()
    assert {n: t[1:] for n, t in fw.tunnels().items() if t[0] == "ipsec"} == {
        "con1": ("198.51.100.7", None, "up", "IKEv2"),
        "con2": ("198.51.100.7", None, "connecting", "IKEv2")}
    fw.answers["status/ipsec/sas"] = []
    fw.poll()
    assert "con1" not in fw.tunnels()


def test_an_expected_tunnel_that_nobody_monitors_raises_nothing_and_isnt_vouched_for(fw):
    fw.poll()
    expected_tunnels.add(fw.conn, "edge1", "wireguard", "WG_GW")
    checked = []
    assert attention._expected_tunnel_missing(fw.conn, db.now(), checked) == []
    assert checked == ["expected tunnels up, except any not monitored"]
    later = db.now() + attention.DEVICE_STALE_S + 60
    (item,) = attention._expected_tunnel_missing(fw.conn, later, [])
    assert "over two hours ago" in item["text"]
    fw.answers["status/gateways"][2] = {**WG, "loss": 100, "delay": 0, "status": "down"}
    fw.poll()
    (item,) = attention._expected_tunnel_missing(fw.conn, db.now(), [])
    assert item["text"].endswith("is down")


def test_the_maps_draw_an_unmonitored_tunnel_as_neither_up_nor_down(fw):
    from patchbay.web import build_topology_graph

    fw.poll()
    settings = load_settings()
    node = next(n for n in build_topology_graph(fw.conn, settings)["nodes"]
                if n.get("label") == "WG_GW")
    assert node["status"] == "unmonitored"
    (tun,) = [t for t in build_routed_graph(fw.conn, settings)["tunnels"] if t["name"] == "WG_GW"]
    assert (tun["status"], tun["peer"]) == (db.GATEWAY_UNMONITORED, None)


@pytest.mark.parametrize("name", ["configuration.md", "pfsense.md"])
def test_the_docs_list_the_privilege_of_each_request(name):
    docs = (Path(__file__).resolve().parents[1] / "docs" / name).read_text(encoding="utf-8")
    for path in ANSWERS:
        assert f"| REST API - /api/v2/{path} GET |" in docs
