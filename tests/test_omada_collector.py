"""The Omada collector against sanitized Open API fixtures."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

from patchbay import db
from patchbay.collectors import omada

FIXTURES = Path(__file__).parent / "fixtures" / "omada"


def _fixture(name: str):
    return json.loads((FIXTURES / name).read_text())


class _FakeClient:
    """A minimal Omada controller answering with the fixtures."""

    calls: list[str] = []
    rename: dict[str, str] = {}
    fail_port_vlans = False
    fail_paths: tuple[str, ...] = ()
    error_codes: dict[str, int] = {}
    auth_fail = False
    empty_devices = False
    clients_override: list | None = None
    port_names: dict[int, str] = {}
    topology: list | None = None
    site_topology: dict | None = None
    device_topology_clients: dict[str, list] = {}
    network_overview: list | None = None
    extra_devices: list = []
    extra_ports: list = []
    poe_power: float | None = None
    port_extra: dict = {}
    general_config_overrides: dict = {}
    lldp: list | None = None
    answers: dict[str, httpx.Response] = {}     # whole answers, by the end of the path

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def post(self, url, **kwargs):
        assert urlsplit(url).path.endswith("/openapi/authorize/token")
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "errorCode": 0, "result": {
                "accessToken": "test-token", "tokenType": "bearer"}})

    def get(self, url, params=None, **kwargs):
        path = urlsplit(url).path
        cls = type(self)
        cls.calls.append(path)
        def envelope(result):
            return httpx.Response(
                200, request=httpx.Request("GET", url),
                json={"errorCode": 0, "msg": "Success.", "result": result})
        def error(code, msg):
            return httpx.Response(
                200, request=httpx.Request("GET", url),
                json={"errorCode": code, "msg": msg})
        if cls.auth_fail and not path.endswith(("/api/info", "/authorize/token")):
            return error(-44112, "The access token has expired.")
        for needle, code in cls.error_codes.items():
            if needle in path:
                return error(code, "error")
        for end, answer in cls.answers.items():
            if path.endswith(end):
                answer.request = httpx.Request("GET", url)
                return answer
        if any(needle in path for needle in cls.fail_paths):
            return error(-500, "failed")
        if path.endswith("/api/info"):
            return envelope({"omadacId": "oma1", "controllerVer": "6.3.0"})
        if path.endswith("/sites"):
            rows = _fixture("sites.json")
            return envelope({"data": rows, "totalRows": len(rows)})
        if path.endswith("/system/setting/controller-status"):
            return envelope(_fixture("controller_status.json"))
        if path.endswith("/devices/all"):
            if cls.empty_devices:
                return envelope([])
            rows = _fixture("devices_all.json") + list(cls.extra_devices)
            for row in rows:
                if row.get("name") in type(self).rename:
                    row["name"] = type(self).rename[row["name"]]
            return envelope(rows)
        if path.endswith("/switches/ports/overview"):
            rows = _fixture("switch_ports.json")
            rows["data"] = rows["data"] + list(cls.extra_ports)
            if cls.poe_power is not None:
                for row in rows["data"]:
                    row["portStatus"]["poePower"] = cls.poe_power
            if cls.port_extra:
                for row in rows["data"]:
                    row.update(cls.port_extra)
            if cls.port_names:
                for row in rows["data"]:
                    if row["port"] in cls.port_names:
                        row["portName"] = cls.port_names[row["port"]]
            return envelope(rows)
        if "/topology/devices/" in path and path.endswith("/clients"):
            mac = path.rsplit("/", 2)[-2]
            return envelope(cls.device_topology_clients.get(mac, []))
        if path.endswith("/topology"):
            if cls.site_topology is not None:
                return envelope(cls.site_topology)
            return envelope({"topologyNodes": [], "topologyEdges": []})
        if path.endswith("/clients"):
            if cls.clients_override is not None:
                return envelope(cls.clients_override)
            return envelope(_fixture("clients.json"))
        if path.endswith("/lan-networks"):
            return envelope(_fixture("lan_networks.json"))
        if "/lan-networks/" in path:
            nid = path.rsplit("/", 1)[1]
            row = next(n for n in _fixture("lan_networks.json")["data"]
                       if n["id"] == nid)
            return envelope(row)
        if path.endswith("/lan-profiles"):
            return envelope(_fixture("lan_profiles.json"))
        if path.endswith("/wireless-network/wlans"):
            return envelope([{"wlanId": "w1", "name": "Default", "primary": True,
                              "clone": False, "site": "site-1", "resource": 4}])
        if path.endswith("/wireless-network/ssids"):
            return envelope(_fixture("ssids.json"))
        if "/wireless-network/ssids/" in path:
            return envelope(_fixture("ssid_detail.json"))
        if path.endswith("/lldp-neighbors"):
            if cls.lldp is not None:
                return envelope(cls.lldp)
            return envelope(_fixture("lldp_neighbors.json"))
        if path.endswith("/network-overview"):
            if cls.network_overview is not None:
                return envelope(cls.network_overview)
            return envelope(_fixture("es_network_overview.json"))
        if path.endswith("/device-link-topology"):
            if cls.topology is not None:
                return envelope(cls.topology)
            return envelope([{"type": "switch", "successors": []}])
        if path.endswith("/wired-uplink"):
            return envelope(_fixture("wired_uplink.json"))
        if "/aps/" in path and path.endswith("/ports"):
            return envelope(_fixture("ap_ports.json"))
        if path.endswith("/port-vlans"):
            if type(self).fail_port_vlans:
                return httpx.Response(
                    404, request=httpx.Request("GET", url),
                    json={"errorCode": -1, "msg": "not found"})
            return envelope(_fixture("ap_port_vlans.json"))
        if path.endswith("/general-config"):
            data = {"name": "device-general-config"}
            data.update(cls.general_config_overrides)
            return envelope(data)
        if path.endswith("/radio-config"):
            return envelope({"radioSetting2g": {"radioEnable": True}})
        if path.endswith("/vlan"):
            return envelope({"mode": 0})
        return envelope({})


def _omada_settings(clean_env):
    from patchbay.config import load_settings
    clean_env.setenv("OMADA_URL", "https://omada.example.net")
    clean_env.setenv("OMADA_CLIENT_ID", "client-id")
    clean_env.setenv("OMADA_CLIENT_SECRET", "client-secret")
    return load_settings()


def _collect(conn, clean_env, monkeypatch) -> str:
    from patchbay.collectors.omada import OmadaCollector
    monkeypatch.setattr(httpx, "Client", _FakeClient)
    return OmadaCollector().collect(_omada_settings(clean_env), conn)


def test_omada_devices_interfaces_links_and_clients(conn, clean_env, monkeypatch):
    _FakeClient.calls = []
    summary = _collect(conn, clean_env, monkeypatch)
    assert "1 switches, 1 APs" in summary
    assert "config revision" in summary

    devices = {r["name"]: r for r in conn.execute("SELECT * FROM devices")}
    assert set(devices) == {"omada-ctrl", "ap-office", "sw-rack"}
    assert "gw-main" not in devices
    assert any("/sites/site-1/devices/all" in c for c in _FakeClient.calls)
    assert not any("/sites/Default/" in c for c in _FakeClient.calls)
    assert devices["omada-ctrl"]["role"] is None
    assert devices["omada-ctrl"]["model"] == "OC200 local"
    assert devices["omada-ctrl"]["mgmt_ip"] == "omada.example.net"
    assert devices["omada-ctrl"]["status"] == "up"
    assert devices["ap-office"]["role"] == "ap"
    assert devices["ap-office"]["os"].startswith("omada 1.2.3")
    assert devices["ap-office"]["serial"] == "AP0001"
    assert devices["ap-office"]["status"] == "up"
    assert devices["sw-rack"]["role"] == "switch"
    assert devices["sw-rack"]["model"] == "ES210GMP v1.0"

    ifaces = {(r["device"], r["name"]): r for r in conn.execute(
        "SELECT d.name AS device, i.* FROM interfaces i "
        "JOIN devices d ON d.id = i.device_id")}
    assert ifaces[("sw-rack", "Port1")]["oper_status"] == "up"
    assert ifaces[("sw-rack", "Port1")]["speed_bps"] == 1_000_000_000
    assert ifaces[("sw-rack", "Port3")]["oper_status"] == "down"
    assert ifaces[("ap-office", "eth0.1")]["mac"] == "02:00:00:00:00:01"
    assert ifaces[("ap-office", "eth0.1")]["description"] == "uplink"
    assert ifaces[("ap-office", "eth0.1")]["oper_status"] == "up"
    # the AP reports 100M while its switch port says 1G: the switch wins
    assert ifaces[("ap-office", "eth0.1")]["speed_bps"] == 1_000_000_000
    assert ("ap-office", "ETH2") not in ifaces
    assert {n for d, n in ifaces if d == "ap-office"} == {
        "eth0.1", "eth0.2", "eth0.3", "eth0.4"}
    assert ifaces[("ap-office", "eth0.2")]["description"] == "wired downlink"
    assert ifaces[("ap-office", "eth0.2")]["admin_status"] == "up"
    assert ifaces[("ap-office", "eth0.2")]["oper_status"] == "up"
    assert ifaces[("ap-office", "eth0.2")]["speed_bps"] == 1_000_000_000
    assert ifaces[("ap-office", "eth0.3")]["oper_status"] == "down"
    assert ifaces[("ap-office", "eth0.3")]["speed_bps"] is None

    links = {(r["a_device"], r["a_interface"], r["b_device"], r["b_interface"],
              r["source"]) for r in conn.execute("SELECT * FROM links")}
    assert ("ap-office", "eth0.1", "sw-rack", "Port1", "omada") in links
    assert not any(r["source"] == "lldp" for r in conn.execute("SELECT * FROM links"))
    assert not any(r["device"] == "gw-main" for r in conn.execute(
        "SELECT d.name AS device FROM interfaces i JOIN devices d ON d.id = i.device_id"))

    endpoints = {r["mac"]: r for r in conn.execute("SELECT * FROM endpoints")}
    wireless = endpoints["02:00:00:00:00:10"]
    assert wireless["device"] == "ap-office"
    assert wireless["interface"] == "wifi"
    assert wireless["vlan"] == 100
    assert wireless["hostname"] == "phone"
    sightings = {r["mac"]: r for r in conn.execute(
        "SELECT * FROM address_sightings WHERE kind = 'client' AND source = 'omada'")}
    assert sightings["02:00:00:00:00:10"]["hostname"] == "phone-dhcp"

    fdb = {(r["device"], r["interface"], r["mac"], r["vlan"])
           for r in conn.execute("SELECT * FROM fdb WHERE source = 'omada'")}
    assert ("sw-rack", "Port2", "02:00:00:00:00:11", 100) in fdb
    assert ("ap-office", "eth0.3", "02:00:00:00:00:12", 1) in fdb

    port_vlans = {(r["device"], r["interface"], r["vid"], r["tagged"])
                  for r in conn.execute(
                      "SELECT * FROM port_vlans WHERE source = 'omada'")}
    assert ("sw-rack", "Port1", 1, 0) in port_vlans
    assert ("sw-rack", "Port1", 100, 1) in port_vlans
    # profile tagNetworkIds names vlan 7, but ES network-overview omits it
    assert ("sw-rack", "Port1", 7, 1) not in port_vlans
    assert ("ap-office", "eth0.3", 1, 0) in port_vlans
    device_vlans = {(r["device"], r["vid"]) for r in conn.execute(
        "SELECT * FROM device_vlans WHERE source = 'omada'")}
    assert ("sw-rack", 100) in device_vlans
    assert ("sw-rack", 7) not in device_vlans
    vlans = {r["vid"]: r["name"] for r in conn.execute("SELECT * FROM vlans")}
    assert vlans[7] == "dsl" and vlans[100] == "guest"


def test_omada_topology_clients_are_authoritative_and_wired_switch_not_placed(
        conn, clean_env, monkeypatch):
    _FakeClient.calls = []
    monkeypatch.setattr(_FakeClient, "device_topology_clients", {
        "02-00-00-00-00-02": [{
            "mac": "02-00-00-00-00-11", "name": "nas", "wireless": False,
            "upSwitchInfo": {"port": {"port": 3}, "linkSpeed": 3},
        }],
        "02-00-00-00-00-01": [{
            "mac": "02-00-00-00-00-10", "name": "phone", "wireless": True,
            "upApInfo": {"ssid": "topo-wifi", "radio": 1},
        }, {
            "mac": "02-00-00-00-00-12", "name": "printer", "wireless": False,
            "upApInfo": {"support5g2": False},
        }],
    })
    _collect(conn, clean_env, monkeypatch)
    assert any(c.endswith("/sites/site-1/topology") for c in _FakeClient.calls)
    assert any(c.endswith(
        "/sites/site-1/topology/devices/02-00-00-00-00-01/clients")
        for c in _FakeClient.calls)

    endpoints = {r["mac"]: r for r in conn.execute("SELECT * FROM endpoints")}
    phone = endpoints["02:00:00:00:00:10"]
    assert phone["device"] == "ap-office"
    assert phone["interface"] == "topo-wifi"
    assert phone["ip"] == "192.0.2.50"
    printer = endpoints["02:00:00:00:00:12"]
    assert printer["device"] == "ap-office"
    # per-device topology omits the wired-AP port label; /clients fills it
    assert printer["interface"] == "eth0.3"
    nas = endpoints["02:00:00:00:00:11"]
    # a wired switch host keeps identity/IP; normalize places it from fdb
    assert nas["device"] is None and nas["interface"] is None
    assert nas["ip"] == "192.0.2.51"
    fdb = {(r["device"], r["interface"], r["mac"], r["vlan"])
           for r in conn.execute("SELECT * FROM fdb WHERE source = 'omada'")}
    assert ("sw-rack", "Port3", "02:00:00:00:00:11", 100) in fdb
    assert ("ap-office", "eth0.3", "02:00:00:00:00:12", 1) in fdb


def test_omada_site_topology_materializes_stp_bridge_and_links(
        conn, clean_env, monkeypatch):
    bridge = "00112233445566778899aabbccddeeff"
    monkeypatch.setattr(_FakeClient, "site_topology", {
        "topologyNodes": [
            {"type": "other", "name": bridge, "mac": bridge},
            {"type": "ap", "name": "ap-office", "mac": "02-00-00-00-00-01"},
            {"type": "other", "name": "fw1", "mac": "02-00-00-00-00-99"},
        ],
        "topologyEdges": [
            {"upLinkMac": bridge, "downLinkMac": "02-00-00-00-00-01"},
            {"upLinkMac": "02-00-00-00-00-01", "downLinkMac": "02-00-00-00-00-99"},
        ],
    })
    _collect(conn, clean_env, monkeypatch)
    _collect(conn, clean_env, monkeypatch)
    dev = conn.execute("SELECT * FROM devices WHERE name = ?", (bridge,)).fetchone()
    assert dev is not None
    assert dev["role"] == "unmanaged-switch"
    assert dev["source"] == "omada"
    assert dev["model"] == "omada STP bridge"
    links = {(r["a_device"], r["a_interface"], r["b_device"], r["b_interface"],
              r["source"]) for r in conn.execute("SELECT * FROM links")}
    assert (bridge, "?", "ap-office", "eth0.1", "omada") in links
    assert not any("02:00:00:00:00:99" in str(link).lower() for link in links)
    assert conn.execute(
        "SELECT COUNT(*) FROM devices WHERE lower(name) LIKE '02%'").fetchone()[0] == 0


def test_omada_config_revisions_redact_and_are_stable(conn, clean_env, monkeypatch):
    _collect(conn, clean_env, monkeypatch)
    revs = {r["device"]: r for r in conn.execute(
        "SELECT * FROM config_revisions ORDER BY device")}
    assert set(revs) == {"omada-ctrl", "ap-office", "sw-rack"}
    assert {r["source"] for r in revs.values()} == {"omada"}
    site = json.loads(revs["omada-ctrl"]["text"])
    assert site["kind"] == "site"
    assert len(site["lan_networks"]) == 3
    assert site["ssids"][0]["ssidId"] == "s1"
    assert "wi-fi-passphrase-secret" not in revs["omada-ctrl"]["text"]
    assert "redacted:" in revs["omada-ctrl"]["text"]

    count = conn.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0]
    assert count == 3
    _collect(conn, clean_env, monkeypatch)
    assert conn.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0] == count


def test_omada_deltas_guard_wrap_gap_and_missing():
    key = "p1"
    seen = {}
    prev = {}
    assert omada._deltas(prev, 100.0, key, [100, 200, 1, 2, 3, 4], seen) == (
        None, None, None, None, None, None)
    prev = dict(seen)
    # 10 s later: +1000 rx bytes (800 bps), +2000 tx bytes (1600 bps), +1 err
    assert omada._deltas(prev, 110.0, key, [1100, 2200, 2, 2, 3, 4], seen) == (
        800, 1600, 0.1, 0.0, 0.0, 0.0)
    # a negative delta (wrap/restart) is omitted
    prev = dict(seen)
    rates = omada._deltas(prev, 120.0, key, [100, 2200, 2, 2, 3, 4], seen)
    assert rates[0] is None and rates[1] == 0
    # a long gap is omitted entirely
    prev = dict(seen)
    seen2 = {}
    assert omada._deltas(prev, 120.0 + 4000, key,
                        [2200, 2400, 2, 2, 3, 4], seen2) == (
        None, None, None, None, None, None)


@pytest.mark.parametrize("text, seconds", [
    ("2day(s) 3h 4m 5s", 2 * 86400 + 3 * 3600 + 4 * 60 + 5),
    ("37day(s) 6h 24m 43s", 37 * 86400 + 6 * 3600 + 24 * 60 + 43),
    ("", None),
])
def test_omada_uptime_parser(text, seconds):
    assert omada._uptime_s(text) == seconds


def test_ap_port_context_model_and_generic_rules():
    # EAP235/EAP615: MT7530-style eth0.1-4 port map; EAP615 eth1 ignored
    for model in ("EAP235-Wall(EU) v1.0", "EAP615-Wall(EU) v1.0"):
        ctx = omada._ap_port_context(
            {"model": model, "mac": "02-00-00-00-00-01"},
            {"eth0": "02:00:00:00:00:01", "eth0.1": "02:00:00:00:00:01",
             "eth0.2": "02:00:00:00:00:01", "eth0.3": "02:00:00:00:00:01",
             "eth0.4": "02:00:00:00:00:01", "eth1": "02:00:00:00:99:01"})
        assert ctx["uplink"] == "eth0.1"
        assert omada._ap_resolve_port(ctx, "ETH0") == "eth0.1"
        assert omada._ap_resolve_port(ctx, "ETH1") == "eth0.2"
        assert omada._ap_resolve_port(ctx, "ETH2") == "eth0.3"
        assert omada._ap_resolve_port(ctx, "ETH3") == "eth0.4"
        assert omada._ap_resolve_port(ctx, "eth0") == "eth0.1"
    ctx615 = omada._ap_port_context({"model": "EAP615-Wall(EU) v1.0"}, {})
    assert omada._ap_resolve_port(ctx615, "eth1") is None

    # EAP225-Outdoor: eth0 is the single physical port
    ctx = omada._ap_port_context(
        {"model": "EAP225-Outdoor(EU) v1.0", "mac": "02-00-00-00-00-02"},
        {"eth0": "02:00:00:00:00:02"})
    assert ctx["uplink"] == "eth0"
    for label in ("ETH0", "ETH1", "ETH2", "ETH3", "eth0"):
        assert omada._ap_resolve_port(ctx, label) == "eth0"

    # unknown model with eth0.x: generic ordinal map
    ctx = omada._ap_port_context(
        {"model": "Unknown-AP"},
        {"eth0.1": None, "eth0.2": None, "eth0.3": None, "eth0.4": None})
    assert ctx["uplink"] == "eth0.1"
    assert omada._ap_resolve_port(ctx, "ETH2") == "eth0.3"

    # unknown model with a controller port list: always eth0.(n+1)
    ctx = omada._ap_port_context(
        {"model": "Unknown-AP"}, {}, ["ETH1", "ETH2", "ETH3"])
    assert ctx["uplink"] == "eth0.1"
    assert omada._ap_resolve_port(ctx, "ETH1") == "eth0.2"
    assert omada._ap_resolve_port(ctx, "ETH4") == "eth0.5"

    # unknown model without eth0.x and no port list: match base MAC to physical eth0, else br0
    ctx = omada._ap_port_context(
        {"model": "Unknown-AP", "mac": "02-00-00-00-00-03"},
        {"eth0": "02:00:00:00:00:03", "br0": "02:00:00:00:00:03"})
    assert ctx["uplink"] == "eth0"
    assert omada._ap_resolve_port(ctx, "ETH2") == "eth0"
    ctx = omada._ap_port_context(
        {"model": "Unknown-AP", "mac": "02-00-00-00-00-04"},
        {"br0": "02:00:00:00:00:04"})
    assert ctx["uplink"] == "br0"


def test_omada_switch_port_names_prefer_existing_snmp_spelling(
        conn, clean_env, monkeypatch):
    """LibreNMS spells the switch ports port1..; Omada's PortN must not
    create a second interface or a link under the other spelling."""
    conn.execute("INSERT INTO devices (name, source, role) VALUES ('sw-rack', 'librenms', 'switch')")
    dev_id = conn.execute("SELECT id FROM devices WHERE name = 'sw-rack'").fetchone()[0]
    conn.execute("INSERT INTO interfaces (device_id, name, last_seen, librenms_seen) "
                 "VALUES (?, 'port1', 0, 1)", (dev_id,))
    _collect(conn, clean_env, monkeypatch)
    names = {r[0] for r in conn.execute(
        "SELECT i.name FROM interfaces i JOIN devices d ON d.id=i.device_id "
        "WHERE d.name='sw-rack'")}
    assert "port1" in names
    assert "Port1" not in names
    links = {tuple(r) for r in conn.execute(
        "SELECT a_device,a_interface,b_device,b_interface,source FROM links")}
    assert ("ap-office", "eth0.1", "sw-rack", "port1", "omada") in links


def test_omada_switch_port_names_match_port_number_and_keep_label(
        conn, clean_env, monkeypatch):
    conn.execute("INSERT INTO devices (name, source, role) VALUES ('sw-rack', 'librenms', 'switch')")
    dev_id = conn.execute("SELECT id FROM devices WHERE name = 'sw-rack'").fetchone()[0]
    conn.executemany(
        "INSERT INTO interfaces (device_id, name, last_seen, librenms_seen) "
        "VALUES (?, ?, 0, 1)",
        [(dev_id, "gigabitEthernet 1/0/1"), (dev_id, "port2")])
    monkeypatch.setattr(_FakeClient, "port_names", {1: "Uplink", 2: "Uplink"})
    _collect(conn, clean_env, monkeypatch)
    rows = {r["name"]: r["description"] for r in conn.execute(
        "SELECT i.name, i.description FROM interfaces i "
        "JOIN devices d ON d.id=i.device_id WHERE d.name='sw-rack'")}
    assert "gigabitEthernet 1/0/1" in rows and rows["gigabitEthernet 1/0/1"] == "Uplink"
    assert "port2" in rows and rows["port2"] == "Uplink"
    assert "Uplink" not in rows
    assert "Port1" not in rows and "Port2" not in rows


def test_omada_mixed_case_name_survives_pruning(conn, clean_env, monkeypatch):
    from patchbay import normalize
    monkeypatch.setattr(_FakeClient, "rename", {"ap-office": "EAP-Office"})
    _collect(conn, clean_env, monkeypatch)
    normalize.normalize(conn)
    assert conn.execute(
        "SELECT COUNT(*) FROM devices WHERE name = 'eap-office'").fetchone()[0] == 1
    _collect(conn, clean_env, monkeypatch)
    normalize.normalize(conn)
    assert conn.execute(
        "SELECT COUNT(*) FROM devices WHERE name = 'eap-office'").fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM links WHERE a_device = 'eap-office' "
        "OR b_device = 'eap-office'").fetchone()[0] > 0


def test_omada_failed_port_vlans_keeps_last_good_rows(conn, clean_env, monkeypatch):
    _collect(conn, clean_env, monkeypatch)
    before = {(r["device"], r["interface"], r["vid"], r["tagged"])
              for r in conn.execute(
                  "SELECT * FROM port_vlans WHERE source = 'omada' AND device = 'ap-office'")}
    assert before
    monkeypatch.setattr(_FakeClient, "fail_port_vlans", True)
    _collect(conn, clean_env, monkeypatch)
    after = {(r["device"], r["interface"], r["vid"], r["tagged"])
             for r in conn.execute(
                 "SELECT * FROM port_vlans WHERE source = 'omada' AND device = 'ap-office'")}
    assert after == before


def test_omada_resolves_site_by_name_and_only_site():
    calls: list[dict] = []

    class FakeApi:
        def __init__(self, rows):
            self.rows = rows

        def grid(self, path, **kwargs):
            calls.append({"path": path, "kwargs": kwargs})
            return self.rows

        def _root(self, version, suffix):
            return f"v{version}/{suffix}"

    rows = [{"siteId": "s1", "name": "Default"},
            {"siteId": "s2", "name": "Branch"}]
    assert omada.resolve_site(FakeApi(rows), "Branch") == ("s2", "Branch")
    assert omada.resolve_site(FakeApi(rows), "s2") == ("s2", "Branch")
    assert omada.resolve_site(FakeApi(rows), None) == ("s1", "Default")
    assert omada.resolve_site(FakeApi(rows[:1]), None) == ("s1", "Default")
    with pytest.raises(omada.OmadaError):
        omada.resolve_site(FakeApi([{"siteId": "s1", "name": "A"},
                                    {"siteId": "s2", "name": "B"}]), None)


def test_omada_controller_role_only_for_embedded_router_hardware():
    assert omada._controller_role({"controllerType": 10}) is None
    assert omada._controller_role({}) is None
    assert omada._controller_role({"controllerType": 12}) == "router"


@pytest.mark.parametrize("needle", [
    "/system/setting/controller-status", "/lan-networks/n1",
    "/wireless-network/wlans", "/wireless-network/ssids",
    "/wireless-network/ssids/s1", "/lldp-neighbors", "/device-link-topology",
    "/network-overview", "/general-config", "/wired-uplink", "/radio-config",
    "/vlan", "/port-vlans", "/aps/02-00-00-00-00-01/ports",
])
def test_omada_failed_optional_read_stores_no_config_revision(
        needle, conn, clean_env, monkeypatch):
    _collect(conn, clean_env, monkeypatch)
    count = conn.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0]
    monkeypatch.setattr(_FakeClient, "fail_paths", (needle,))
    _collect(conn, clean_env, monkeypatch)
    assert conn.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0] == count
    monkeypatch.setattr(_FakeClient, "fail_paths", ())
    _collect(conn, clean_env, monkeypatch)
    assert conn.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0] == count


def test_omada_optional_read_error_classes(conn, clean_env, monkeypatch):
    api = omada._Api.__new__(omada._Api)

    def with_code(code):
        def get(path, params=None):
            raise omada.OmadaError("x", code)
        api.get = get
        return api

    assert with_code(-1600).try_get("/x") is None
    assert with_code(-500).try_get("/x") is omada.FAILED
    with pytest.raises(omada.OmadaError):
        with_code(-44112).try_get("/x")
    with pytest.raises(omada.OmadaError):
        with_code(-1007).try_grid("/x")
    monkeypatch.setattr(_FakeClient, "auth_fail", True)
    with pytest.raises(omada.OmadaError):
        _collect(conn, clean_env, monkeypatch)


def test_omada_grid_raises_on_empty_page_before_total():
    api = omada._Api.__new__(omada._Api)
    pages = {1: {"data": [{"a": 1}], "totalRows": 3},
             2: {"data": [], "totalRows": 3}}
    api.get = lambda path, params=None: pages[params["page"]]
    with pytest.raises(omada.OmadaError):
        api.grid("/x")
    api.get = lambda path, params=None: {"data": [], "totalRows": 0}
    assert api.grid("/x") == []


def test_omada_empty_network_overview_is_authoritative(
        conn, clean_env, monkeypatch):
    _collect(conn, clean_env, monkeypatch)
    monkeypatch.setattr(_FakeClient, "network_overview", [])
    _collect(conn, clean_env, monkeypatch)
    rows = conn.execute(
        "SELECT * FROM port_vlans WHERE source = 'omada' AND device = 'sw-rack'").fetchall()
    assert rows == []


def test_omada_unsupported_network_overview_uses_port_profiles(
        conn, clean_env, monkeypatch):
    monkeypatch.setattr(_FakeClient, "error_codes", {"/network-overview": -1600})
    _collect(conn, clean_env, monkeypatch)
    rows = {(r["device"], r["interface"], r["vid"], r["tagged"])
            for r in conn.execute(
                "SELECT * FROM port_vlans WHERE source = 'omada' AND device = 'sw-rack'")}
    assert ("sw-rack", "Port1", 1, 0) in rows
    assert ("sw-rack", "Port1", 100, 1) in rows


def test_omada_failed_network_overview_keeps_switch_vlans(
        conn, clean_env, monkeypatch):
    _collect(conn, clean_env, monkeypatch)
    before = {(r["device"], r["interface"], r["vid"], r["tagged"])
              for r in conn.execute(
                  "SELECT * FROM port_vlans WHERE source = 'omada' AND device = 'sw-rack'")}
    assert before
    monkeypatch.setattr(_FakeClient, "fail_paths", ("/network-overview",))
    _collect(conn, clean_env, monkeypatch)
    after = {(r["device"], r["interface"], r["vid"], r["tagged"])
             for r in conn.execute(
                 "SELECT * FROM port_vlans WHERE source = 'omada' AND device = 'sw-rack'")}
    assert after == before


def test_omada_failed_controller_status_reuses_stored_name(
        conn, clean_env, monkeypatch):
    _collect(conn, clean_env, monkeypatch)
    monkeypatch.setattr(_FakeClient, "fail_paths",
                        ("/system/setting/controller-status",))
    _collect(conn, clean_env, monkeypatch)
    names = {r[0] for r in conn.execute("SELECT name FROM devices")}
    assert "omada-ctrl" in names
    assert "omada.example.net" not in names


def test_omada_empty_devices_keeps_vlans(conn, clean_env, monkeypatch):
    _collect(conn, clean_env, monkeypatch)
    before = conn.execute(
        "SELECT COUNT(*) FROM port_vlans WHERE source = 'omada'").fetchone()[0]
    monkeypatch.setattr(_FakeClient, "empty_devices", True)
    _collect(conn, clean_env, monkeypatch)
    assert conn.execute(
        "SELECT COUNT(*) FROM port_vlans WHERE source = 'omada'").fetchone()[0] == before


def test_omada_config_snapshot_ignores_live_fields_and_order(
        conn, clean_env, monkeypatch):
    _collect(conn, clean_env, monkeypatch)
    count = conn.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0]
    monkeypatch.setattr(_FakeClient, "poe_power", 99.5)
    monkeypatch.setattr(_FakeClient, "port_extra", {"firmwareLive": 7})
    monkeypatch.setattr(_FakeClient, "general_config_overrides",
                        {"upTime": "99day(s)", "name": "device-general-config"})
    monkeypatch.setattr(_FakeClient, "network_overview",
                        list(reversed(_fixture("es_network_overview.json"))))
    _collect(conn, clean_env, monkeypatch)
    assert conn.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0] == count


def test_omada_config_secrets_redacted_and_stable_in_save_config(conn):
    doc = {"source": "omada", "kind": "ap",
           "pskSetting": {"securityKey": "very-secret", "versionPsk": 2},
           "radio": {"band": 3, "ssid": "wifi"},
           "bindPw": "v1", "authorization": "v2", "voucherCode": "v3",
           "accessCode": "v4", "pinCode": "v5", "author": "keep-me",
           "setting": {"name": "password", "value": "v6"}}
    canonical = omada._canonical_config(doc)
    assert db.save_config(
        conn, source="omada", device="ap-test", document=canonical, keep=None,
        message="m", author="omada", secrets=omada.CONFIG_SECRET_FIELDS)
    text = conn.execute(
        "SELECT text FROM config_revisions WHERE device = 'ap-test'").fetchone()[0]
    for secret in ("very-secret", "v1", "v2", "v3", "v4", "v5", "v6"):
        assert secret not in text
    assert "redacted:" in text
    assert not db.save_config(
        conn, source="omada", device="ap-test", document=canonical, keep=None,
        message="m", author="omada", secrets=omada.CONFIG_SECRET_FIELDS)


def test_omada_site_config_allowlists_drop_live_fields(conn, clean_env, monkeypatch):
    _collect(conn, clean_env, monkeypatch)
    rev = conn.execute(
        "SELECT text FROM config_revisions WHERE device = 'omada-ctrl'").fetchone()
    site = json.loads(rev[0])
    net = site["lan_networks"][0]
    assert net["gatewaySubnet"] == "192.0.2.1/24"
    assert net["dhcp_config"]["ipRangeEnd"] == 254
    for key in ("existMultiVlan", "dhcpServerNum", "resource", "state", "site"):
        assert key not in net
    prof = site["lan_profiles"][0]
    assert prof["stormCtrl"] == {"broadcast": 10, "broadcastEnable": False}
    assert "resource" not in prof
    assert site["wlans"] == [{"wlanId": "w1", "name": "Default",
                              "primary": True, "clone": False}]
    ssid = site["ssids"][0]
    assert ssid["ssidId"] == "s1"
    assert ssid["multiCast"] == {"multiCastEnable": True}
    assert ssid["vlan_config"] == {"mode": 0, "customConfig": {}}


def test_omada_radio_config_drops_volatile_fields():
    out = omada._radio_config({"radioSetting2g": {
        "radioEnable": True, "channel": "6", "freq": 2437, "txPower": 20,
        "channelRange": [1, 6, 11], "channelLimitEnable": False,
        "channelWidth": "2", "txPowerLevel": 3, "wirelessMode": -2,
    }})
    assert out == {"radioSetting2g": {
        "radioEnable": True, "channelWidth": "2", "txPowerLevel": 3,
        "wirelessMode": -2}}


def test_omada_source_check_reports_unknown_site(clean_env):
    from patchbay import source_check
    s = dataclasses.replace(_omada_settings(clean_env), omada_site="Branch")
    ask, _, _ = source_check._asked("omada", s)
    assert ask["omada_site"] == "Branch"
    e = omada.UnknownSite("sites: no site named 'Branch'")
    assert source_check.explain("omada", e, "Omada") == \
        "The controller has no site with that name."
    assert source_check.explain(
        "omada", omada.MultipleSites("x"), "Omada") == \
        "The controller has more than one site. Enter the site name or ID on the Omada source."
    assert source_check.explain(
        "omada", omada.OmadaError("token", -44106), "Omada").startswith(
        "The server answered, and refused the credential.")


def test_omada_lldp_far_switch_port_resolves_to_own_name(
        conn, clean_env, monkeypatch):
    conn.execute("INSERT INTO devices (name, source, role) VALUES ('sw-core', 'librenms', 'switch')")
    dev_id = conn.execute("SELECT id FROM devices WHERE name = 'sw-core'").fetchone()[0]
    conn.execute(
        "INSERT INTO interfaces (device_id, name, last_seen, librenms_seen) "
        "VALUES (?, ?, 0, 1)",
        (dev_id, "gigabitEthernet 1/0/3"))
    monkeypatch.setattr(_FakeClient, "extra_devices", [{
        "mac": "02-00-00-00-00-04", "name": "sw-core", "type": "switch",
        "subtype": "standalone", "model": "TL-SG2008", "status": 1,
        "sn": "SW0002", "firmwareVersion": "1.0"}])
    monkeypatch.setattr(_FakeClient, "extra_ports", [{
        "port": 3, "portName": "CorePort3", "switchMac": "02-00-00-00-00-04",
        "switchName": "sw-core", "connectedStatus": 1, "disable": False}])
    monkeypatch.setattr(_FakeClient, "lldp", {
        "totalRows": 2, "data": [
            {"portId": 1, "deviceId": "02-00-00-00-00-04", "systemName": "sw-core",
             "neighborPortId": "3"},
            {"portId": 2, "deviceId": "02-00-00-00-00-04", "systemName": "sw-core",
             "neighborPortId": "gigabitEthernet 1/0/3"},
        ]})
    _collect(conn, clean_env, monkeypatch)
    links = {tuple(sorted(((r["a_device"], r["a_interface"]),
                           (r["b_device"], r["b_interface"]))))
             for r in conn.execute("SELECT * FROM links WHERE source = 'omada'")}
    far = "gigabitEthernet 1/0/3"
    assert tuple(sorted((("sw-rack", "Port1"), ("sw-core", far)))) in links
    assert tuple(sorted((("sw-rack", "Port2"), ("sw-core", far)))) in links


def test_omada_topology_resolves_far_port_names(conn, clean_env, monkeypatch):
    monkeypatch.setattr(_FakeClient, "extra_devices", [{
        "mac": "02-00-00-00-00-04", "name": "sw-core", "type": "switch",
        "subtype": "standalone", "model": "TL-SG2008", "status": 1,
        "sn": "SW0002", "firmwareVersion": "1.0"}])
    monkeypatch.setattr(_FakeClient, "extra_ports", [{
        "port": 3, "portName": "CorePort3", "switchMac": "02-00-00-00-00-04",
        "switchName": "sw-core", "connectedStatus": 1, "disable": False}])
    monkeypatch.setattr(_FakeClient, "topology", [{
        "type": "switch", "successors": [
            {"type": "switch", "mac": "02-00-00-00-00-04", "name": "sw-core",
             "wiredUpInfo": {"upLinkPort": {"port": 1}, "port": {"port": 3}}},
            {"type": "switch", "mac": "02-00-00-00-00-04", "name": "sw-core",
             "wiredUpInfo": {"upLinkPort": {"port": 2}, "port": {"port": 99}}}]}])
    _collect(conn, clean_env, monkeypatch)
    links = {tuple(sorted(((r["a_device"], r["a_interface"]),
                           (r["b_device"], r["b_interface"]))))
             for r in conn.execute("SELECT * FROM links WHERE source = 'omada'")}
    assert tuple(sorted((("sw-rack", "Port1"), ("sw-core", "CorePort3")))) in links
    assert tuple(sorted((("sw-rack", "Port2"), ("sw-core", "Port99")))) in links


def test_omada_duplicate_port_labels_use_port_numbers(
        conn, clean_env, monkeypatch):
    monkeypatch.setattr(_FakeClient, "port_names", {1: "Camera", 2: "Camera"})
    _collect(conn, clean_env, monkeypatch)
    names = {r[0] for r in conn.execute(
        "SELECT i.name FROM interfaces i JOIN devices d ON d.id = i.device_id "
        "WHERE d.name = 'sw-rack'")}
    assert "Camera" not in names
    assert {"Port1", "Port2", "Port3"} <= names


def test_omada_departed_wireless_client_leaves_ap(
        conn, clean_env, monkeypatch):
    _collect(conn, clean_env, monkeypatch)
    original = _fixture("clients.json")
    remaining = {**original, "data": original["data"][1:],
                 "totalRows": len(original["data"]) - 1}
    monkeypatch.setattr(_FakeClient, "clients_override", remaining)
    _collect(conn, clean_env, monkeypatch)
    row = conn.execute(
        "SELECT device, interface FROM endpoints WHERE mac = '02:00:00:00:00:10'"
    ).fetchone()
    assert row is not None
    assert row["device"] != "ap-office"


def test_omada_kind_title_and_config_source(conn, clean_env, monkeypatch):
    from patchbay import config_view, source_kinds
    assert omada.OmadaCollector.kind == source_kinds.CONTROLLER
    assert omada.OmadaCollector.title == "Omada"
    _collect(conn, clean_env, monkeypatch)
    held = {(h["device"], h["method"], h["model"])
            for h in config_view.held_histories(conn)}
    assert held == {("omada-ctrl", "Omada", "JSON"),
                    ("ap-office", "Omada", "JSON"),
                    ("sw-rack", "Omada", "JSON")}


def _ports(conn, device: str) -> dict[str, str | None]:
    return {r[0]: r[1] for r in conn.execute(
        "SELECT i.name, i.description FROM interfaces i "
        "JOIN devices d ON d.id = i.device_id WHERE d.name = ?", (device,))}


def _cables(conn, device: str) -> set[tuple]:
    """This device's end, and the other one."""
    return {end for r in conn.execute("SELECT * FROM links") for end in (
        (r["a_device"], r["a_interface"], r["b_device"], r["b_interface"]),
        (r["b_device"], r["b_interface"], r["a_device"], r["a_interface"])) if end[0] == device}


def _librenms(conn, device: str, *ports: str, mac: str | None = None) -> None:
    dev_id = db.upsert_device(conn, name=device, source="librenms")
    for port in ports:
        db.upsert_interface(conn, device_id=dev_id, name=port, source="librenms", mac=mac)


def _cycle(conn, clean_env, monkeypatch, librenms=None) -> None:
    """One poll in patchbay's order: LibreNMS, then Omada, then normalize."""
    from patchbay import normalize
    if librenms:
        librenms()
    _collect(conn, clean_env, monkeypatch)
    normalize.normalize(conn)


def _ok(result) -> httpx.Response:
    return httpx.Response(200, json={"errorCode": 0, "msg": "Success.", "result": result})


def _revisions(conn) -> list[tuple]:
    return [tuple(r) for r in conn.execute("SELECT device, sha FROM config_revisions ORDER BY id")]


def _vlans(conn) -> set[tuple]:
    return {tuple(r) for r in conn.execute(
        "SELECT device, interface, vid, tagged FROM port_vlans WHERE source = 'omada'")}


@pytest.mark.parametrize("path, device", [
    ("/network-overview", "sw-rack"), ("/general-config", "sw-rack"),
    ("/radio-config", "ap-office"), ("/vlan", "ap-office"), ("/port-vlans", "ap-office"),
    ("/lan-networks/n1", "omada-ctrl"), ("/wireless-network/ssids/s1", "omada-ctrl")])
def test_omada_an_answer_without_a_result_is_a_failed_read(
        path, device, conn, clean_env, monkeypatch):
    _collect(conn, clean_env, monkeypatch)
    revisions, vlans = _revisions(conn), _vlans(conn)
    monkeypatch.setattr(_FakeClient, "answers", {path: _ok(None)})
    _collect(conn, clean_env, monkeypatch)
    assert _revisions(conn) == revisions and _vlans(conn) == vlans
    monkeypatch.setattr(_FakeClient, "answers", {})
    _collect(conn, clean_env, monkeypatch)
    assert _revisions(conn) == revisions
    # a first poll without it stores no config that lacks it, either
    conn.execute("DELETE FROM config_revisions")
    monkeypatch.setattr(_FakeClient, "answers", {path: _ok(None)})
    _collect(conn, clean_env, monkeypatch)
    assert device not in {d for d, _ in _revisions(conn)}


UNREAD = {
    "500": lambda: httpx.Response(500, text="error"),
    "not JSON": lambda: httpx.Response(200, text="<html>"),
    "unsupported": lambda: httpx.Response(200, json={"errorCode": -1600, "msg": "x"}),
    "null": lambda: _ok(None),
    "no nodes": lambda: _ok({"topologyNodes": None, "topologyEdges": None}),
}
BRIDGE = "0123456789abcdef0123456789abcdef"
BRIDGE_TOPOLOGY = {
    "topologyNodes": [{"type": "other", "name": BRIDGE, "mac": BRIDGE},
                      {"type": "ap", "name": "ap-office", "mac": "02-00-00-00-00-01"}],
    "topologyEdges": [{"upLinkMac": BRIDGE, "downLinkMac": "02-00-00-00-00-01"}]}
# the AP hangs off the bridge, so nothing says that it's on a switch port
NO_NEIGHBORS = {"/wired-uplink": -1600, "/lldp-neighbors": -1600}


@pytest.mark.parametrize("how", UNREAD)
def test_omada_a_topology_that_wasnt_read_keeps_the_unmanaged_switches(
        how, conn, clean_env, monkeypatch):
    monkeypatch.setattr(_FakeClient, "site_topology", BRIDGE_TOPOLOGY)
    monkeypatch.setattr(_FakeClient, "error_codes", NO_NEIGHBORS)
    _cycle(conn, clean_env, monkeypatch)
    was = conn.execute("SELECT id FROM devices WHERE name = ?", (BRIDGE,)).fetchone()[0]
    cable = {(BRIDGE, "?", "ap-office", "eth0.1")}
    assert _cables(conn, BRIDGE) == cable
    monkeypatch.setattr(_FakeClient, "answers", {"/sites/site-1/topology": UNREAD[how]()})
    _cycle(conn, clean_env, monkeypatch)
    assert conn.execute("SELECT id FROM devices WHERE name = ?", (BRIDGE,)).fetchone()[0] == was
    assert _cables(conn, BRIDGE) == cable


def test_omada_a_good_topology_without_the_unmanaged_switch_removes_it(
        conn, clean_env, monkeypatch):
    monkeypatch.setattr(_FakeClient, "site_topology", BRIDGE_TOPOLOGY)
    monkeypatch.setattr(_FakeClient, "error_codes", NO_NEIGHBORS)
    _cycle(conn, clean_env, monkeypatch)
    monkeypatch.setattr(_FakeClient, "site_topology",
                        {"topologyNodes": BRIDGE_TOPOLOGY["topologyNodes"][1:],
                         "topologyEdges": []})
    _cycle(conn, clean_env, monkeypatch)
    assert not conn.execute("SELECT 1 FROM devices WHERE name = ?", (BRIDGE,)).fetchone()
    assert not _cables(conn, BRIDGE)


def test_omada_guest_codes_and_dhcp_option_values_are_not_stored(
        conn, clean_env, monkeypatch):
    clients = _fixture("clients.json")
    clients["data"][0].update(voucherCode="zz-code-1", accessCode="zz-code-2", pinCode="zz-code-3")
    networks = _fixture("lan_networks.json")
    networks["data"][0]["dhcpSettings"]["options"] = [{"code": 43, "value": "zz-code-4"}]
    monkeypatch.setattr(_FakeClient, "answers", {
        "/sites/site-1/clients": _ok(clients), "/lan-networks": _ok(networks),
        "/lan-networks/n1": _ok(networks["data"][0])})
    _collect(conn, clean_env, monkeypatch)
    assert "zz-code" not in "\n".join(conn.iterdump())
    # the history says that an option changed, without its value
    before = len(_revisions(conn))
    networks["data"][0]["dhcpSettings"]["options"][0]["value"] = "zz-code-5"
    _collect(conn, clean_env, monkeypatch)
    monkeypatch.setattr(_FakeClient, "answers", {
        **_FakeClient.answers, "/lan-networks": _ok(networks)})
    _collect(conn, clean_env, monkeypatch)
    assert len(_revisions(conn)) == before + 1


@pytest.mark.parametrize("librenms_first", [True, False])
@pytest.mark.parametrize("names", [
    ("port1", "port2", "port3"),
    ("gigabitEthernet 1/0/1", "gigabitEthernet 1/0/2", "gigabitEthernet 1/0/3")])
@pytest.mark.parametrize("label", [None, "Uplink"])
def test_omada_a_switch_port_shows_once_in_each_poll_order(
        conn, clean_env, monkeypatch, librenms_first, names, label):
    if label:
        monkeypatch.setattr(_FakeClient, "port_names", {1: label})

    def librenms():
        _librenms(conn, "sw-rack", *names)

    if not librenms_first:
        _cycle(conn, clean_env, monkeypatch)
        assert set(_ports(conn, "sw-rack")) == {label or "Port1", "Port2", "Port3"}
    for _ in range(2):
        _cycle(conn, clean_env, monkeypatch, librenms)
        assert set(_ports(conn, "sw-rack")) == set(names)
        assert _cables(conn, "sw-rack") == {("sw-rack", names[0], "ap-office", "eth0.1")}
    assert _ports(conn, "sw-rack")[names[0]] == (
        label or ("Port1" if names[0] != "port1" else None))


def test_omada_a_new_label_replaces_the_port(conn, clean_env, monkeypatch):
    for label in ("Port1", "Uplink", "AP hall"):
        monkeypatch.setattr(_FakeClient, "port_names", {1: label})
        _cycle(conn, clean_env, monkeypatch)
        assert set(_ports(conn, "sw-rack")) == {label, "Port2", "Port3"}
        assert _cables(conn, "sw-rack") == {("sw-rack", label, "ap-office", "eth0.1")}


def test_omada_retires_no_port_of_another_source(conn, clean_env, monkeypatch):
    def others():
        _librenms(conn, "sw-rack", "vlan7")
        dev_id = conn.execute("SELECT id FROM devices WHERE name = 'sw-rack'").fetchone()[0]
        db.upsert_interface(conn, device_id=dev_id, name="Uplink", source="opnsense")

    monkeypatch.setattr(_FakeClient, "port_names", {1: "Uplink"})
    _cycle(conn, clean_env, monkeypatch, others)
    monkeypatch.setattr(_FakeClient, "port_names", {})
    others()
    _cycle(conn, clean_env, monkeypatch, others)
    assert set(_ports(conn, "sw-rack")) == {"vlan7", "Uplink", "Port1", "Port2", "Port3"}


def _generic_ap(monkeypatch) -> None:
    """The AP, as a model that has no table of ports and no port list."""
    rows = _fixture("devices_all.json")
    rows[0].update(model="EAP999", modelName="EAP999")
    monkeypatch.setattr(_FakeClient, "answers", {"/devices/all": _ok(rows)})
    monkeypatch.setattr(_FakeClient, "error_codes", {
        "/aps/02-00-00-00-00-01/ports": -1600})


@pytest.mark.parametrize("librenms_first", [True, False])
def test_omada_an_ap_port_shows_once_in_each_poll_order(
        conn, clean_env, monkeypatch, librenms_first):
    """`br0` until LibreNMS says otherwise would be a guess, so it's `eth0`, and then the
    name that LibreNMS has."""
    _generic_ap(monkeypatch)

    def librenms():
        _librenms(conn, "ap-office", "br0", mac="02:00:00:00:00:01")

    if not librenms_first:
        _cycle(conn, clean_env, monkeypatch)
        assert set(_ports(conn, "ap-office")) == {"eth0"}
    for _ in range(2):
        _cycle(conn, clean_env, monkeypatch, librenms)
        assert set(_ports(conn, "ap-office")) == {"br0"}
        assert _cables(conn, "ap-office") == {("ap-office", "br0", "sw-rack", "Port1")}


def test_omada_an_ap_uplink_that_librenms_names_otherwise_has_one_cable(
        conn, clean_env, monkeypatch):
    """LibreNMS lists `eth0` too, so the port stays, without Omada's cable."""
    _generic_ap(monkeypatch)
    _cycle(conn, clean_env, monkeypatch)
    assert _cables(conn, "ap-office") == {("ap-office", "eth0", "sw-rack", "Port1")}
    for _ in range(2):
        _cycle(conn, clean_env, monkeypatch, lambda: _librenms(
            conn, "ap-office", "eth0", "eth0.1", "eth0.2", "eth0.3", "eth0.4"))
        assert set(_ports(conn, "ap-office")) == {
            "eth0", "eth0.1", "eth0.2", "eth0.3", "eth0.4"}
        assert _cables(conn, "ap-office") == {("ap-office", "eth0.1", "sw-rack", "Port1")}


def test_omada_an_ap_port_stays_when_its_client_leaves(conn, clean_env, monkeypatch):
    monkeypatch.setattr(_FakeClient, "error_codes", {"/port-vlans": -1600})
    _cycle(conn, clean_env, monkeypatch)
    ports = _ports(conn, "ap-office")
    assert set(ports) == {"eth0.1", "eth0.2", "eth0.3", "eth0.4"}
    rows = _fixture("clients.json")["data"][:2]
    monkeypatch.setattr(_FakeClient, "clients_override", {"totalRows": 2, "data": rows})
    _cycle(conn, clean_env, monkeypatch)
    assert _ports(conn, "ap-office") == ports


def test_omada_a_switch_listed_without_ports_keeps_them(conn, clean_env, monkeypatch):
    monkeypatch.setattr(_FakeClient, "port_names", {1: "Uplink"})
    _cycle(conn, clean_env, monkeypatch)
    ports, cables = _ports(conn, "sw-rack"), _cables(conn, "sw-rack")
    monkeypatch.setattr(_FakeClient, "answers", {"/switches/ports/overview": _ok(
        {"totalRows": 0, "data": []})})
    _cycle(conn, clean_env, monkeypatch)
    assert _ports(conn, "sw-rack") == ports
    assert _cables(conn, "sw-rack") == cables


def _offline() -> dict:
    """Both devices offline, and their reads empty."""
    rows = [{**d, "status": 0} for d in _fixture("devices_all.json")]
    return {"/devices/all": _ok(rows), "/general-config": _ok({}), "/vlan": _ok({}),
            "/network-overview": _ok([]), "/radio-config": _ok({})}


@pytest.mark.parametrize("answers", [
    lambda: {"/switches/ports/overview": _ok({"totalRows": 0, "data": []})},
    _offline], ids=["no ports", "offline"])
def test_omada_a_device_without_ports_or_offline_stores_no_config(
        answers, conn, clean_env, monkeypatch):
    _collect(conn, clean_env, monkeypatch)
    revisions, vlans = _revisions(conn), _vlans(conn)
    monkeypatch.setattr(_FakeClient, "answers", answers())
    for _ in range(2):
        assert "kept the last config of" in _collect(conn, clean_env, monkeypatch)
        assert _revisions(conn) == revisions and _vlans(conn) == vlans
    monkeypatch.setattr(_FakeClient, "answers", {})
    _collect(conn, clean_env, monkeypatch)
    assert _revisions(conn) == revisions and _vlans(conn) == vlans


def test_omada_an_online_ap_without_port_vlans_clears_them_and_keeps_its_history(
        conn, clean_env, monkeypatch):
    _collect(conn, clean_env, monkeypatch)
    ap = {v for v in _vlans(conn) if "ap" in str(v[0])}
    revisions = _revisions(conn)
    assert ap
    monkeypatch.setattr(_FakeClient, "answers",
                        {"/port-vlans": _ok({"totalRows": 0, "data": []})})
    for _ in range(2):
        _collect(conn, clean_env, monkeypatch)
        assert not ap & _vlans(conn)
        assert len(_revisions(conn)) == len(revisions) + 1


def test_omada_a_label_that_names_another_port_doesnt_move_the_port():
    ports = [{"port": 1, "portName": "port2"}, {"port": 2, "portName": "X"}]
    assert omada._switch_port_names(ports, {"port1": None, "port2": None}) == {
        1: "port1", 2: "port2"}


def test_omada_a_cable_that_only_the_site_topology_has_stays_fresh(
        conn, clean_env, monkeypatch):
    monkeypatch.setattr(_FakeClient, "site_topology", {
        "topologyNodes": [], "topologyEdges": [{
            "upLinkMac": "02-00-00-00-00-02", "downLinkMac": "02-00-00-00-00-01",
            "upLinkPort": 1}]})
    monkeypatch.setattr(_FakeClient, "error_codes", NO_NEIGHBORS)
    _collect(conn, clean_env, monkeypatch)
    conn.execute("UPDATE links SET last_seen = 1")
    _collect(conn, clean_env, monkeypatch)
    rows = conn.execute("SELECT * FROM links").fetchall()
    assert [(r["a_interface"], r["b_interface"]) for r in rows] == [("eth0.1", "Port1")]
    assert rows[0]["last_seen"] > 1


def test_omada_known_wall_ap_gets_four_ports_from_port_list(
        conn, clean_env, monkeypatch):
    rows = _fixture("devices_all.json")
    rows[0].update(model="EAP615-Wall(EU) v1.0", modelName="EAP615-Wall")
    monkeypatch.setattr(_FakeClient, "answers", {"/devices/all": _ok(rows)})
    _collect(conn, clean_env, monkeypatch)
    assert set(_ports(conn, "ap-office")) == {
        "eth0.1", "eth0.2", "eth0.3", "eth0.4"}


def test_omada_single_port_ap_with_an_empty_port_list_has_one_port(
        conn, clean_env, monkeypatch):
    rows = _fixture("devices_all.json")
    rows[0].update(model="EAP225-Outdoor(EU) v1.0", modelName="EAP225-Outdoor")
    monkeypatch.setattr(_FakeClient, "answers", {
        "/devices/all": _ok(rows),
        "/aps/02-00-00-00-00-01/ports": _ok([]),
    })
    _collect(conn, clean_env, monkeypatch)
    assert set(_ports(conn, "ap-office")) == {"eth0"}


def test_omada_unknown_ap_port_list_maps_to_eth0_subinterfaces(
        conn, clean_env, monkeypatch):
    rows = _fixture("devices_all.json")
    rows[0].update(model="EAP999", modelName="EAP999")
    monkeypatch.setattr(_FakeClient, "answers", {"/devices/all": _ok(rows)})
    _cycle(conn, clean_env, monkeypatch)
    assert set(_ports(conn, "ap-office")) == {
        "eth0.1", "eth0.2", "eth0.3", "eth0.4"}


def test_omada_unsupported_port_list_seeds_known_model_ports_identity_only(
        conn, clean_env, monkeypatch):
    monkeypatch.setattr(_FakeClient, "error_codes", {
        "/aps/02-00-00-00-00-01/ports": -1600,
        "/port-vlans": -1600,
    })
    monkeypatch.setattr(_FakeClient, "clients_override", {"totalRows": 0, "data": []})
    _cycle(conn, clean_env, monkeypatch)
    rows = {r["name"]: r for r in conn.execute(
        "SELECT i.* FROM interfaces i JOIN devices d ON d.id = i.device_id "
        "WHERE d.name = 'ap-office'")}
    assert set(rows) == {"eth0.1", "eth0.2", "eth0.3", "eth0.4"}
    assert rows["eth0.1"]["oper_status"] == "up"
    for name in ("eth0.2", "eth0.3", "eth0.4"):
        assert rows[name]["oper_status"] is None
        assert rows[name]["admin_status"] is None
        assert rows[name]["speed_bps"] is None


def test_omada_failed_port_list_keeps_ports_and_attributes(
        conn, clean_env, monkeypatch):
    _collect(conn, clean_env, monkeypatch)
    before = {r["name"]: (r["admin_status"], r["oper_status"], r["speed_bps"])
              for r in conn.execute(
                  "SELECT i.* FROM interfaces i JOIN devices d ON d.id = i.device_id "
                  "WHERE d.name = 'ap-office'")}
    revisions = _revisions(conn)
    monkeypatch.setattr(_FakeClient, "fail_paths", ("/aps/02-00-00-00-00-01/ports",))
    _collect(conn, clean_env, monkeypatch)
    after = {r["name"]: (r["admin_status"], r["oper_status"], r["speed_bps"])
             for r in conn.execute(
                 "SELECT i.* FROM interfaces i JOIN devices d ON d.id = i.device_id "
                 "WHERE d.name = 'ap-office'")}
    assert after == before
    assert _revisions(conn) == revisions


def test_omada_port_list_retires_downlinks_it_no_longer_lists(
        conn, clean_env, monkeypatch):
    _cycle(conn, clean_env, monkeypatch)
    assert set(_ports(conn, "ap-office")) == {
        "eth0.1", "eth0.2", "eth0.3", "eth0.4"}
    remaining = [p for p in _fixture("ap_ports.json") if p["lanPort"] != "ETH2"]
    monkeypatch.setattr(_FakeClient, "answers", {
        "/aps/02-00-00-00-00-01/ports": _ok(remaining)})
    _cycle(conn, clean_env, monkeypatch)
    assert set(_ports(conn, "ap-office")) == {
        "eth0.1", "eth0.2", "eth0.4"}


def test_omada_empty_port_list_retires_all_downlinks(
        conn, clean_env, monkeypatch):
    _cycle(conn, clean_env, monkeypatch)
    assert set(_ports(conn, "ap-office")) == {
        "eth0.1", "eth0.2", "eth0.3", "eth0.4"}
    monkeypatch.setattr(_FakeClient, "answers", {
        "/aps/02-00-00-00-00-01/ports": _ok([]),
        "/port-vlans": _ok({"totalRows": 0, "data": []}),
    })
    monkeypatch.setattr(_FakeClient, "clients_override", {"totalRows": 0, "data": []})
    _cycle(conn, clean_env, monkeypatch)
    assert set(_ports(conn, "ap-office")) == {"eth0.1"}
