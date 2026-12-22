"""The Omada collector against sanitized Open API fixtures."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

from patchbay import snapshot
from patchbay.collectors import omada

FIXTURES = Path(__file__).parent / "fixtures" / "omada"


def _fixture(name: str):
    return json.loads((FIXTURES / name).read_text())


class _FakeClient:
    """A minimal Omada controller answering with the fixtures."""

    calls: list[str] = []
    rename: dict[str, str] = {}
    fail_port_vlans = False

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
        type(self).calls.append(path)
        def envelope(result):
            return httpx.Response(
                200, request=httpx.Request("GET", url),
                json={"errorCode": 0, "msg": "Success.", "result": result})
        if path.endswith("/api/info"):
            return envelope({"omadacId": "oma1", "controllerVer": "6.3.0"})
        if path.endswith("/sites"):
            rows = _fixture("sites.json")
            return envelope({"data": rows, "totalRows": len(rows)})
        if path.endswith("/system/setting/controller-status"):
            return envelope(_fixture("controller_status.json"))
        if path.endswith("/devices/all"):
            rows = _fixture("devices_all.json")
            for row in rows:
                if row.get("name") in type(self).rename:
                    row["name"] = type(self).rename[row["name"]]
            return envelope(rows)
        if path.endswith("/switches/ports/overview"):
            return envelope(_fixture("switch_ports.json"))
        if path.endswith("/clients"):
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
            return envelope([{"wlanId": "w1", "name": "Default"}])
        if path.endswith("/wireless-network/ssids"):
            return envelope(_fixture("ssids.json"))
        if "/wireless-network/ssids/" in path:
            return envelope(_fixture("ssid_detail.json"))
        if path.endswith("/lldp-neighbors"):
            return envelope(_fixture("lldp_neighbors.json"))
        if path.endswith("/network-overview"):
            return envelope(_fixture("es_network_overview.json"))
        if path.endswith("/device-link-topology"):
            return envelope([{"type": "switch", "successors": []}])
        if path.endswith("/wired-uplink"):
            return envelope(_fixture("wired_uplink.json"))
        if path.endswith("/wired-downlink"):
            return envelope({})
        if path.endswith("/port-vlans"):
            if type(self).fail_port_vlans:
                return httpx.Response(
                    404, request=httpx.Request("GET", url),
                    json={"errorCode": -1, "msg": "not found"})
            return envelope(_fixture("ap_port_vlans.json"))
        if path.endswith("/general-config"):
            return envelope({"name": "device-general-config"})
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
    assert set(devices) == {"omada-ctrl", "ap-office", "sw-rack", "gw-main"}
    assert devices["gw-main"]["role"] == "router"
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
    assert ("ap-office", "eth0.3") in ifaces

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


def test_omada_config_revisions_redact_and_are_stable(conn, clean_env, monkeypatch):
    _collect(conn, clean_env, monkeypatch)
    revs = {r["device"]: r for r in conn.execute(
        "SELECT * FROM config_revisions ORDER BY device")}
    assert set(revs) == {"omada-ctrl", "ap-office", "sw-rack"}
    site = json.loads(revs["omada-ctrl"]["text"])
    assert site["kind"] == "site"
    assert len(site["lan_networks"]) == 3
    assert site["ssids"][0]["ssidId"] == "s1"
    assert "wi-fi-passphrase-secret" not in revs["omada-ctrl"]["text"]
    assert "redacted:" in revs["omada-ctrl"]["text"]
    # the snapshot scrubber must not break the JSON document
    scrubbed, _ = snapshot.scrub_config(revs["omada-ctrl"]["text"], keep_stamps=True)
    assert json.loads(scrubbed)["kind"] == "site"
    other = json.dumps({"author": "me", "kind": "site"}, indent=2)
    assert snapshot.scrub_config(other) == (other, 0)

    count = conn.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0]
    _collect(conn, clean_env, monkeypatch)
    assert conn.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0] == count


def test_omada_redaction_is_idempotent_and_keyed():
    key = b"test-key"
    doc = {"pskSetting": {"securityKey": "very-secret", "versionPsk": 2},
           "radio": {"band": 3, "ssid": "wifi"}}
    once = omada._redact_json(doc, key)
    twice = omada._redact_json(once, key)
    assert once == twice
    assert once["pskSetting"]["securityKey"].startswith("redacted:")
    assert once["pskSetting"]["securityKey"] != "very-secret"
    assert once["pskSetting"]["versionPsk"].startswith("redacted:")
    assert once["radio"]["band"] == 3
    assert once["radio"]["ssid"] == "wifi"
    camel = {"authKey": "a", "privKey": "b", "wepKey": "c", "apiKey": "d",
             "loginPwd": "e", "author": "keep-me"}
    redacted = omada._redact_json(camel, key)
    for name in ("authKey", "privKey", "wepKey", "apiKey", "loginPwd"):
        assert redacted[name].startswith("redacted:"), name
    assert redacted["author"] == "keep-me"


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

    # unknown model without eth0.x: match base MAC to physical eth0, else br0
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
    conn.execute("INSERT INTO interfaces (device_id, name, last_seen) VALUES (?, 'port1', 0)",
                 (dev_id,))
    _collect(conn, clean_env, monkeypatch)
    names = {r[0] for r in conn.execute(
        "SELECT i.name FROM interfaces i JOIN devices d ON d.id=i.device_id "
        "WHERE d.name='sw-rack'")}
    assert "port1" in names
    assert "Port1" not in names
    links = {tuple(r) for r in conn.execute(
        "SELECT a_device,a_interface,b_device,b_interface,source FROM links")}
    assert ("ap-office", "eth0.1", "sw-rack", "port1", "omada") in links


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
