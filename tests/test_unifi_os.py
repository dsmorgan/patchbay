"""The UniFi source on a UniFi OS console, and UniFi gateways (#686), against a
fake controller of each kind (fake_unifi.py)."""

from __future__ import annotations

import dataclasses
import json
import ssl
import time
from pathlib import Path

import httpx
import pytest
from fake_unifi import (AP1, AP2, CLIENTS, DEVICES, OUTSIDE, PASSWORD, SW1, SW2, SW_OFF, UDM, UGW,
                        USER, Fake, port, wired, wireless)

from patchbay import attention, db as pdb, settings_store, source_check, source_view, sources
from patchbay.collectors import unifi
from patchbay.config import load_settings
from patchbay.normalize import normalize

BEFORE = Path(__file__).with_name("unifi_self_hosted.json")
# all that patchbay read from a self-hosted application before #686
SELF_HOSTED = [{**SW1, "uplink": {**SW1["uplink"], "uplink_device_name": "sw9"}}, SW2, SW_OFF, AP1,
               {"type": "uxx", "mac": "02:00:00:00:09:01", "name": "other"}]
SELF_HOSTED_CLIENTS = [c for c in CLIENTS if UDM["mac"] not in (c.get("sw_mac"), c.get("ap_mac"))] \
    + [wireless(3, AP1["mac"], ipv6_addresses=["2001:db8::3"])]


@pytest.fixture()
def fake():
    made = []

    def make(*a, **k):
        made.append(Fake(*a, **k))
        return made[-1]

    yield make
    for f in made:
        f.close()


def settings(env, server, site=None, password=PASSWORD):
    env.setenv("UNIFI_URL", server.url)
    env.setenv("UNIFI_USER", USER)
    env.setenv("UNIFI_PASS", password)
    return dataclasses.replace(load_settings(), unifi_site=site)


def poll(conn, env, server, **k):
    line = unifi.UnifiCollector().collect(settings(env, server, **k), conn)
    normalize(conn)
    return line


# the rest of the database isn't the poll's, or a poll doesn't write there
TABLES = ("address_sightings", "app_state", "aliases", "devices", "endpoints", "fdb",
          "gateways", "interfaces", "known_cables", "links", "nic_addresses", "port_vlans",
          "raw_payloads", "rate_history", "routes")


def stored(conn):
    """Every row of the tables that a poll writes, but for the row ids."""
    out = {}
    for t in TABLES:
        where = "WHERE key LIKE 'unifi%' OR key LIKE 'wifi%'" if t == "app_state" else ""
        rows = [dict(r) for r in conn.execute(f"SELECT * FROM {t} {where}")]
        out[t] = sorted(({k: v for k, v in r.items() if k != "id"} for r in rows),
                        key=lambda r: json.dumps(r, sort_keys=True))
    return out


def same_rows(now, before):
    """Compared by the columns of then: a later release can add one."""
    assert now.keys() == before.keys()
    for table, rows in before.items():
        cut = [{k: r.get(k) for k in rows[0]} for r in now[table]] if rows else now[table]
        assert cut == rows, table


def two_polls(conn, env, monkeypatch, server):
    at = 1_800_000_000.0
    monkeypatch.setattr(pdb, "now", lambda: at)
    lines = [poll(conn, env, server)]
    at += 300
    for p in server.devices[0]["port_table"]:
        p.update(rx_errors=30, tx_dropped=60)
    return [*lines, poll(conn, env, server)]


def links(conn):
    return {frozenset(((r["a_device"], r["a_interface"]), (r["b_device"], r["b_interface"])))
            for r in conn.execute("SELECT * FROM links")}


def cable(*ends):
    return frozenset(ends)


# --- which kind it is ---------------------------------------------------------------

def test_a_self_hosted_application_stores_the_same_rows_as_before(conn, clean_env, monkeypatch,
                                                                  fake):
    """unifi_self_hosted.json is what the collector of 0.50.0 stored from this
    server, in every table."""
    lines = two_polls(conn, clean_env, monkeypatch,
                      fake("self", SELF_HOSTED, SELF_HOSTED_CLIENTS))
    before = json.loads(BEFORE.read_text())
    assert lines == before["lines"]
    now = stored(conn)
    same_rows(now, before["tables"])
    assert now["devices"] and now["links"] and now["rate_history"] and now["fdb"]


def test_a_console_stores_what_a_self_hosted_application_does(conn, clean_env, monkeypatch, fake):
    two_polls(conn, clean_env, monkeypatch, fake("os", SELF_HOSTED, SELF_HOSTED_CLIENTS))
    same_rows(stored(conn), json.loads(BEFORE.read_text())["tables"])


def test_a_console_gets_one_sign_in_and_only_reads(conn, clean_env, fake):
    server = fake()
    poll(conn, clean_env, server)
    assert server.seen == [
        ("GET", "/api/login"), ("GET", "/"), ("GET", "/api/auth/login"),
        ("POST", "/api/auth/login"), ("GET", "/proxy/network/api/s/default/stat/device"),
        ("GET", "/proxy/network/api/s/default/stat/sta")]
    assert server.passwords == ["/api/auth/login"] and server.tokens == ["csrf", "csrf"]


ENVELOPE = {"meta": {"rc": "error", "msg": "api.err.LoginRequired"}, "data": []}


@pytest.mark.parametrize("odd", [
    {},
    {"GET /api/login": (200, {}, {"meta": {"rc": "ok"}, "data": []})},
    {"GET /api/login": (401, {}, ENVELOPE), "GET /api/auth/login": (401, {}, "")},
    # no word from /api/login, and the 401 that some versions give for the other
    {"GET /api/login": (405, {}, ""), "GET /api/auth/login": (401, {}, "")},
    {"GET /api/login": (404, {}, ""), "GET /api/auth/login": (401, {}, ""),
     "GET /": (200, {}, '<html><head><base href="/manage/"></head></html>')},
    # behind a proxy with a page of its own, or that lets only some paths pass
    {"GET /api/login": (405, {}, ""), "GET /": (200, {}, "<h1>Welcome</h1>")},
    {"GET /api/login": (403, {}, ""), "GET /": (403, {}, ""), "GET /api/auth/login": (403, {}, "")},
    {"GET /api/login": (500, {}, "x"), "GET /": (502, {}, "x"), "GET /api/auth/login": (500, {}, "")},
], ids=range(8))
def test_an_odd_self_hosted_application_still_polls(conn, clean_env, fake, odd):
    server = fake("self", SELF_HOSTED)
    server.answers = odd
    poll(conn, clean_env, server)
    assert server.passwords == ["/api/login"]
    assert conn.execute("SELECT 1 FROM devices WHERE name = 'sw1'").fetchone()


def test_a_server_that_hangs_up_on_the_question_is_signed_in_to_as_before():
    def handler(request):
        if request.method == "GET" and request.url.path == "/api/login":
            raise httpx.RemoteProtocolError("hung up", request=request)
        return httpx.Response(200, json={})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert unifi.on_unifi_os(client, "https://unifi.example.net") is False


@pytest.mark.parametrize("login", [401, 404])
@pytest.mark.parametrize("home", [200, 403])
def test_a_console_is_known_by_its_answers(clean_env, fake, login, home):
    server = fake()
    server.answers = {"GET /api/login": (login, {}, ""), "GET /": (home, {}, "<title>x</title>")}
    with httpx.Client() as client:
        # one sign of a console isn't enough for a password
        assert unifi.on_unifi_os(client, server.url) is (home == 200 or login == 401)


# --- what goes wrong ------------------------------------------------------------------

def why(env, server, **k):
    ok, text = source_check.check("unifi", settings(env, server, **k))
    assert not ok and PASSWORD not in text
    # nothing but reads, and one sign-in at most, whatever went wrong
    assert {m for m, _ in server.seen} <= {"GET", "POST"}
    assert all(p in ("/api/login", "/api/auth/login") for m, p in server.seen if m == "POST")
    return text


def test_test_connection_works_with_both(clean_env, fake):
    for kind in ("os", "self"):
        assert source_check.check("unifi", settings(clean_env, fake(kind))) == (
            True, "Connected. UniFi answered.")


@pytest.mark.parametrize("kind, code", [("os", 401), ("self", 400)])
def test_a_wrong_password(clean_env, fake, kind, code):
    server = fake(kind)
    text = why(clean_env, server, password="wrong")
    assert f"refused the credential (HTTP {code})" in text
    assert ("local account" in text) == (kind == "os")
    assert [m for m, _ in server.seen].count("POST") == 1


@pytest.mark.parametrize("kind, path, answer, says", [
    ("os", "/api/auth/login", (499, {"Set-Cookie": "UBIC_2FA=x"}, {"token": "secret"}), "two-step"),
    ("self", "/api/login", (400, {}, {"meta": {"rc": "error", "msg": "api.err.Ubic2faTokenRequired"}}),
     "two-step"),
    ("os", "/api/auth/login", (403, {}, "secret"), "refused the credential (HTTP 403)"),
    ("os", "/api/auth/login", (429, {}, "secret"), "too many"),
    ("self", "/api/login", (429, {}, "secret"), "too many"),
    ("os", "/api/auth/login", (503, {}, "secret"), "HTTP 503"),
])
def test_a_refused_sign_in_says_what_is_wrong(conn, clean_env, fake, kind, path, answer, says):
    server = fake(kind)
    server.answers = {f"POST {path}": answer}
    text = why(clean_env, server)
    assert says in text and "secret" not in text
    # the poll fails too, reads nothing, and tries the password once
    server.seen.clear(), server.passwords.clear()
    with pytest.raises((unifi.Refused, httpx.HTTPStatusError)):
        poll(conn, clean_env, server)
    assert server.passwords == [path] and not any("/stat/" in p for _, p in server.seen)


@pytest.mark.parametrize("kind", ["os", "self"])
def test_an_account_that_cant_read_the_application(conn, clean_env, fake, kind):
    server = fake(kind)
    api = "/proxy/network/api" if kind == "os" else "/api"
    server.answers = {f"GET {api}/s/default/stat/device": (403, {}, ENVELOPE)}
    text = why(clean_env, server)
    assert "can't read the Network application (HTTP 403)" in text and "view-only" in text


@pytest.mark.parametrize("kind", ["os", "self"])
def test_a_site_that_doesnt_exist(conn, clean_env, fake, kind):
    server = fake(kind, sites=("default", "abc123"))
    poll(conn, clean_env, server, site="abc123")
    assert ("GET", ("/proxy/network" if kind == "os" else "") + "/api/s/abc123/stat/device") \
        in server.seen
    assert "a site with the ID nope" in why(clean_env, server, site="nope")
    # the application's own word for it
    api = "/proxy/network/api" if kind == "os" else "/api"
    server.answers = {f"GET {api}/self/sites": (500, {}, ""), f"GET {api}/s/nope/stat/device": (
        401, {}, {"meta": {"rc": "error", "msg": "api.err.NoSiteContext"}})}
    assert "a site with the ID nope" in why(clean_env, server, site="nope")


@pytest.mark.parametrize("kind", ["os", "self"])
def test_the_only_site_can_have_another_id(conn, clean_env, fake, kind):
    server = fake(kind, sites=("x7k2p9qa",))
    assert poll(conn, clean_env, server).endswith(" fdb, site x7k2p9qa")
    assert conn.execute("SELECT 1 FROM devices WHERE name = 'gw1'").fetchone()
    assert server.seen[-1][1].endswith("/s/x7k2p9qa/stat/sta")
    assert source_check.check("unifi", settings(clean_env, server)) == (
        True, "Connected. UniFi answered for the site x7k2p9qa.")
    # but not in place of the one someone entered, or when there is a choice
    assert "a site with the ID nope" in why(clean_env, server, site="nope")
    for sites in (("x7k2p9qa", "b"), ("../x",)):
        assert "a site with the ID default" in why(clean_env, fake(kind, sites=sites))


def test_a_normal_poll_doesnt_ask_for_the_sites(conn, clean_env, fake):
    server = fake("self")
    poll(conn, clean_env, server)
    assert [p for _, p in server.seen] == ["/api/login", "/api/login",
                                           "/api/s/default/stat/device", "/api/s/default/stat/sta"]


def test_a_console_without_the_network_application(clean_env, fake):
    server = fake()
    server.answers = {f"GET /proxy/network/api/{p}": (404, {}, "") for p in (
        "s/default/stat/device", "self/sites")}
    assert why(clean_env, server) == unifi.NO_APP


@pytest.mark.parametrize("kind", ["os", "self"])
@pytest.mark.parametrize("what", ["device", "sta"])
def test_an_error_in_place_of_a_list_changes_nothing(conn, clean_env, fake, kind, what):
    server = fake(kind)
    poll(conn, clean_env, server)
    before = stored(conn)
    api = "/proxy/network/api" if kind == "os" else "/api"
    for answer in ((200, {}, ENVELOPE), (500, {}, ""), (200, {}, "<h1>Starting</h1>")):
        server.answers = {f"GET {api}/s/default/stat/{what}": answer}
        with pytest.raises((unifi.Refused, httpx.HTTPStatusError, ValueError)):
            poll(conn, clean_env, server)
        assert stored(conn) == before


@pytest.mark.parametrize("path", ["/", "/api/login", "/api/auth/login",
                                  "/proxy/network/api/s/default/stat/device"])
def test_a_redirect_is_never_followed(conn, clean_env, fake, path):
    """Not one from any path, and the password goes to no other server."""
    server, other = fake(), fake()
    server.answers = {f"{m} {path}": (302, {"Location": other.url + path}, "")
                      for m in ("GET", "POST")}
    source_check.check("unifi", settings(clean_env, server))
    with_password = list(server.passwords)
    assert not other.seen and len(with_password) == 1
    if path != "/" and path != "/api/login":
        assert "doesn't follow" in why(clean_env, server)


def test_a_self_signed_certificate(clean_env, fake, tmp_path):
    from test_sources import certificate

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*certificate(tmp_path))
    server = fake(context=context)
    assert "doesn't trust the controller's certificate" in why(clean_env, server)
    assert not server.seen                                  # and it was sent nothing
    s = dataclasses.replace(settings(clean_env, server), source_verify={"unifi": False})
    assert source_check.check("unifi", s)[0]


# --- the site ---------------------------------------------------------------------------

@pytest.mark.parametrize("site", ["../x", "..", "a/b", "a b", "a?b", "a%2fb", "é", "", "x" * 65, 7])
def test_a_site_is_an_id_that_cant_change_the_path(site):
    with pytest.raises(ValueError):
        sources.check_site(site)
    with pytest.raises(ValueError):
        settings_store.check_entry("sources", {"source": "unifi", "address": "https://h", "site": site})


def test_only_unifi_has_a_site():
    with pytest.raises(ValueError, match="only unifi"):
        settings_store.check_entry("sources", {"source": "librenms", "address": "https://h",
                                               "site": "default"})


def test_a_typed_site_and_the_credential():
    typed = {"address": "https://unifi.example.net", "site": " abc123 "}
    entry, _ = source_view.read_source("unifi", typed, None, True)
    assert entry["site"] == "abc123" and source_view._inputs(entry)["site"] == "abc123"
    assert "site abc123" in settings_store.describe("sources", entry)
    assert sources.fields(entry, {"user": "u", "password": "p"})["unifi_site"] == "abc123"
    plain, _ = source_view.read_source("unifi", {**typed, "site": ""}, None, True)
    assert "site" not in plain
    # the same server, so the saved credential still goes there
    assert not sources.exposes(plain, entry) and sources.target(plain) == sources.target(entry)
    with pytest.raises(source_view.Refused) as e:
        source_view.read_source("unifi", {**typed, "site": "../x"}, None, True)
    assert "site" in e.value.detail["errors"]


# --- a gateway --------------------------------------------------------------------------

def test_a_network_that_is_all_unifi(conn, clean_env, fake):
    assert poll(conn, clean_env, fake()).startswith("1 gateway, 2 switches, 2 APs, 6 clients")
    gw = conn.execute("SELECT * FROM devices WHERE name = 'gw1'").fetchone()
    assert (gw["role"], gw["status"], gw["model"], gw["os"], gw["vendor"], gw["mgmt_ip"]) == (
        "firewall", "up", "Dream Machine", "unifi 4.0.21", "Ubiquiti", "192.0.2.1")
    ports = {r["name"]: r for r in conn.execute(
        "SELECT * FROM interfaces WHERE device_id = ?", (gw["id"],))}
    assert set(ports) == {*(f"Port {i}" for i in range(1, 9)), "WAN", "SFP+"}
    assert (ports["Port 8"]["oper_status"], ports["Port 8"]["speed_bps"],
            ports["Port 8"]["in_bps"]) == ("up", 10**9, 10**6)
    assert ports["SFP+"]["oper_status"] == "down" and ports["WAN"]["oper_status"] == "up"
    assert conn.execute("SELECT 1 FROM rate_history WHERE device = 'gw1'").fetchone()
    # its cables, and none on the internet port or to a made-up switch
    assert links(conn) == {
        cable(("gw1", "Port 8"), ("sw1", "Port 8")), cable(("gw1", "Port 2"), ("ap2", "eth0")),
        cable(("sw1", "Port 3"), ("sw2", "Attic")), cable(("sw1", "Port 1"), ("ap1", "eth0"))}
    at = {r["hostname"]: (r["device"], r["interface"])
          for r in conn.execute("SELECT * FROM endpoints")}
    assert at == {"pc1": ("gw1", "Port 3"), "pc2": ("sw1", "Port 2"), "pc3": ("sw2", "Port 2"),
                  "modem": (None, None), "phone1": ("ap1", "example-wifi"),
                  "phone2": ("gw1", "example-wifi")}
    assert "fake-authkey" not in conn.execute("SELECT group_concat(payload) FROM raw_payloads"
                                              ).fetchone()[0]


def test_a_usg_with_ports_that_have_no_numbers(conn, clean_env, fake):
    """On a self-hosted application. Its switch names it by MAC alone."""
    sw = {**SW1, "uplink": {"type": "wire", "port_idx": 8, "uplink_mac": UGW["mac"].upper()}}
    mesh = {**AP2, "uplink": {"type": "wireless", "uplink_mac": UGW["mac"]}}
    poll(conn, clean_env, fake("self", [sw, UGW, AP1, mesh]))
    gw = conn.execute("SELECT * FROM devices WHERE name = 'usg1'").fetchone()
    assert (gw["role"], gw["mgmt_ip"], gw["model"]) == ("firewall", "192.0.2.1", "USG")
    ports = {r["name"]: (r["oper_status"], r["admin_status"], r["speed_bps"], r["mac"])
             for r in conn.execute("SELECT * FROM interfaces WHERE device_id = ?", (gw["id"],))}
    assert ports == {"wan": ("up", "up", 10**9, "02:00:00:00:01:02"),
                     "lan": ("up", "up", 10**9, "02:00:00:00:01:03"),
                     "lan2": ("down", "down", None, "02:00:00:00:01:04")}
    # it gives rates only for the internet port, outside the port's own entry
    assert {r["name"]: (r["in_bps"], r["out_bps"]) for r in conn.execute(
        "SELECT * FROM interfaces WHERE device_id = ?", (gw["id"],))} == {
            "wan": (8000, 16000), "lan": (None, None), "lan2": (None, None)}
    assert links(conn) == {cable(("usg1", "lan"), ("sw1", "Port 8")),
                           cable(("sw1", "Port 1"), ("ap1", "eth0"))}


def test_a_port_number_that_a_usg_doesnt_have(conn, clean_env, fake):
    sw = {**SW1, "uplink": {**SW1["uplink"], "uplink_device_name": "usg1", "uplink_remote_port": 1}}
    poll(conn, clean_env, fake("self", [sw, UGW]))
    assert links(conn) == {cable(("usg1", "lan"), ("sw1", "Port 8"))}


@pytest.mark.parametrize("sent, stored", [("125.5", 1004), ("", None), ("fast", None), ("nan", None),
                                          ("inf", None), (None, None), ([], None)])
def test_a_rate_that_isnt_a_number(conn, clean_env, fake, sent, stored):
    gw = {**UDM, "port_table": [port(1, **{"rx_bytes-r": sent}), *UDM["port_table"][1:]]}
    poll(conn, clean_env, fake(devices=[gw]))
    assert [tuple(r) for r in conn.execute(
        "SELECT in_bps, out_bps FROM interfaces WHERE name = 'Port 1'")] == [(stored, 2 * 10**6)]


def test_what_a_gateway_leaves_out_is_unknown(conn, clean_env, fake):
    poll(conn, clean_env, fake(devices=[{**UDM, "port_table": [{"port_idx": 1}]}]))
    assert [tuple(r) for r in conn.execute(
        "SELECT oper_status, admin_status FROM interfaces")] == [(None, None)]


def test_a_cable_to_a_gateway_that_doesnt_say_which_port(conn, clean_env, fake):
    sw = {**SW1, "uplink": {"type": "wire", "port_idx": 8, "uplink_device_name": "gw1"}}
    poll(conn, clean_env, fake(devices=[UDM, sw]))
    assert links(conn) == {cable(("gw1", "?"), ("sw1", "Port 8"))}


@pytest.mark.parametrize("bare", [
    {"type": "uxg", "mac": "02:00:00:00:01:09", "state": 1},
    {"type": "ucg", "mac": "02:00:00:00:01:09", "state": 1, "port_table": None, "uplink": None,
     "network_table": None, "ethernet_overrides": None, "wan1": None},
])
def test_a_gateway_that_says_little(conn, clean_env, fake, bare):
    poll(conn, clean_env, fake(devices=[bare, SW1]))
    assert conn.execute("SELECT role FROM devices WHERE name = ?", (bare["mac"],)
                        ).fetchone()["role"] == "firewall"


@pytest.mark.parametrize("says", [
    {"port_table": [port(1), port(2, is_uplink=True)]},
    {"port_table": [port(1), port(2, "WAN 2")]},
    {"port_table": [port(1), port(2)], "wan1": {"port_idx": 2}},
    {"port_table": [port(1), port(2)], "uplink": {"port_idx": 2}},
    {"port_table": [port(1), port(2, ifname="eth4")],
     "ethernet_overrides": [{"ifname": "eth4", "networkgroup": "WAN2"}]},
])
def test_the_internet_port_is_known_however_a_model_says_it(says):
    assert unifi._wan_ports(says) == {1}


def test_a_port_set_to_a_lan_isnt_the_internets():
    """A wan2 from before still names it. The uplink's word is stronger."""
    says = {"port_table": [port(1, ifname="eth0"), port(2, "WAN 2", ifname="eth1")],
            "wan1": {"ifname": "eth0"}, "wan2": {"ifname": "eth1", "port_idx": 2},
            "ethernet_overrides": [{"ifname": "eth1", "networkgroup": "LAN"}]}
    assert unifi._wan_ports(says) == {0}
    assert unifi._wan_ports({**says, "uplink": {"name": "eth1"}}) == {0, 1}


def items(conn, env):
    return attention.attention_items(conn, load_settings())[0]


def test_a_gateway_that_is_down_raises_one_alert(conn, clean_env, fake):
    server = fake()
    poll(conn, clean_env, server)
    assert not items(conn, clean_env)       # not for WAN 2, and not for a missing backup
    server.devices[0]["state"] = 0
    for p in server.devices[0]["port_table"]:
        p["up"] = False                     # the controller's cache
    poll(conn, clean_env, server)
    assert [i["text"] for i in items(conn, clean_env)] == ["firewall gw1 is down"]
    assert conn.execute("SELECT oper_status FROM interfaces i JOIN devices d ON d.id = i.device_id "
                        "WHERE d.name = 'gw1' AND i.name = 'WAN'").fetchone()[0] == "up"


def test_a_gateway_that_left_the_controller_goes(conn, clean_env, fake):
    server = fake()
    pdb.upsert_device(conn, name="fw1", source="opnsense", role="firewall", status="up")
    poll(conn, clean_env, server)
    # an entry without a type is listed, and an empty list says nothing
    for devices in ([{k: v for k, v in UDM.items() if k == "name"}, SW1], []):
        server.devices = devices
        poll(conn, clean_env, server)
        assert conn.execute("SELECT 1 FROM devices WHERE name = 'gw1'").fetchone()
    server.devices = [SW1, SW2, AP1, AP2]
    poll(conn, clean_env, server)
    assert {r[0] for r in conn.execute("SELECT name FROM devices")} == {
        "fw1", "sw1", "sw2", "ap1", "ap2"}
    # the phone on its Wi-Fi keeps its name, and is on nothing
    assert conn.execute("SELECT device FROM endpoints WHERE hostname = 'phone2'").fetchone()[0] is None


@pytest.mark.parametrize("other", ["opnsense", "librenms"])
def test_a_gateway_that_another_source_knows_is_one_device(conn, clean_env, fake, other):
    server = fake()

    def theirs():
        did = pdb.upsert_device(conn, name="GW1.example.net", source=other, role="firewall",
                                status="up", mgmt_ip="192.0.2.1")
        pdb.upsert_interface(conn, device_id=did, name="eth8", source=other, oper_status="up")

    for _ in range(2):
        theirs()
        poll(conn, clean_env, server)
        rows = conn.execute("SELECT * FROM devices WHERE role = 'firewall'").fetchall()
        assert [(r["name"], r["model"]) for r in rows] == [("gw1", "Dream Machine")]
    if other != "librenms":
        return
    # a record that LibreNMS owns isn't UniFi's to remove
    assert rows[0]["source"] == other
    theirs()
    server.devices = [SW1]
    poll(conn, clean_env, server)
    assert conn.execute("SELECT 1 FROM devices WHERE name = 'gw1'").fetchone()


@pytest.mark.parametrize("theirs_first", [True, False])
def test_librenms_knows_the_gateway_by_another_name(conn, clean_env, fake, theirs_first):
    """At the address that it has on the inside, so it's one firewall (#681)."""
    server = fake()

    def theirs():
        pdb.upsert_device(conn, name="ubnt", source="librenms", status="up", mgmt_ip="192.0.2.1")
        if not pdb.shown_elsewhere(pdb.stated_at(conn), "192.0.2.1", {"ubnt"}):
            pdb.guess_role(conn, names={"ubnt"}, role="firewall")

    for step in range(4):
        theirs() if (step % 2 == 0) == theirs_first else poll(conn, clean_env, server)
    normalize(conn)
    assert [r[0] for r in conn.execute("SELECT name FROM devices WHERE role = 'firewall'")] == ["gw1"]


# --- the pages ---------------------------------------------------------------------------

@pytest.fixture()
def pages(clean_env, tmp_path, fake):
    from fastapi.testclient import TestClient

    from patchbay import web

    clean_env.setenv("PATCHBAY_AUTH", "none")
    with pdb.connect(tmp_path / "test.db") as conn:
        pdb.init(conn)
        poll(conn, clean_env, fake())
        conn.commit()
        yield conn, TestClient(web.app)


def test_the_pages_show_the_gateway(pages, clean_env):
    conn, client = pages
    assert "Dream Machine" in client.get("/").text
    page = client.get("/device/gw1").text
    assert "pc1" in page and "phone2" in page and "example-wifi" in page
    clients = client.get("/clients").text
    assert "phone1" in clients and "phone2" in clients and "pc1" not in clients


def test_the_map_has_its_wired_hosts_and_no_internet_cable(pages, clean_env):
    from patchbay.web import build_topology_graph

    conn, _ = pages
    graph = json.dumps(build_topology_graph(conn, load_settings()), default=str)
    assert "pc1" in graph and "phone2" not in graph and "modem" not in graph
    assert '"cloud"' not in graph and "unmanaged" not in graph


def test_a_declared_cable_to_a_host_on_a_gateways_port_is_drawn(pages, clean_env):
    from patchbay.web import build_topology_graph

    conn, _ = pages
    pdb.upsert_link(conn, a_device="gw1", a_interface="Port 4", b_device="nas1",
                    b_interface="lan1", source="declared")
    graph = build_topology_graph(conn, load_settings())
    assert [n["status"] for n in graph["nodes"] if n["name"] == "nas1"] == ["up"]
    assert [e["evidence"] for e in graph["links"]
            if {e["source"], e["target"]} == {"gw1", "nas1"}] == ["declared"]


def test_the_hosts_of_a_router_that_librenms_monitors_are_drawn(pages, clean_env):
    from patchbay.web import build_topology_graph

    conn, _ = pages
    did = pdb.upsert_device(conn, name="rt1", source="librenms", status="up")
    pdb.guess_role(conn, names={"rt1"}, role="router")
    pdb.upsert_interface(conn, device_id=did, name="ether2", source="librenms", oper_status="up")
    pdb.upsert_endpoint(conn, mac="02:00:00:00:07:05", source="opnsense", hostname="nas5")
    pdb.save_mac_table(conn, source="librenms", rows=[
        {"device": "rt1", "interface": "ether2", "mac": "02:00:00:00:07:05"}])
    normalize(conn)
    graph = build_topology_graph(conn, load_settings())
    assert [1 for e in graph["links"] if {e["source"], e["target"]} == {"rt1", "nas5"}] == [1]


def test_an_old_mac_table_entry_leaves_a_client_on_the_gateways_wifi(pages, clean_env):
    conn, _ = pages
    assert pdb.wifi_off_aps(conn) == {"02:00:00:00:05:02": "gw1"}
    did = pdb.upsert_device(conn, name="old1", source="librenms", role="switch", status="up")
    pdb.upsert_interface(conn, device_id=did, name="1/0/1", source="librenms", oper_status="up")
    old = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(pdb.now() - 86400))
    pdb.save_mac_table(conn, source="librenms", rows=[
        {"device": "old1", "interface": "1/0/1", "mac": "02:00:00:00:05:02", "seen_at": old},
        {"device": "old1", "interface": "1/0/1", "mac": "02:00:00:00:05:77",
         "seen_at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())}])
    normalize(conn)
    assert conn.execute("SELECT device FROM endpoints WHERE hostname = 'phone2'"
                        ).fetchone()[0] == "gw1"


@pytest.mark.parametrize("speed, stored", [(1000, 10**9), ("1000", 10**9), ("auto", None), (None, None)])
def test_an_access_points_uplink_speed_can_be_text(conn, clean_env, fake, speed, stored):
    """Text times a million is a very long text, and not a speed (#717)."""
    poll(conn, clean_env, fake("self", [SW1, {**AP1, "uplink": {**AP1["uplink"], "speed": speed}}]))
    assert conn.execute("SELECT i.speed_bps FROM interfaces i JOIN devices d ON d.id = i.device_id "
                        "WHERE d.name = 'ap1'").fetchone()[0] == stored
