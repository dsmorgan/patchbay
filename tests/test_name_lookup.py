"""DNS lookups for **Add a device** and the neighbors list (#673): their limits,
what of an answer is offered, and the add form's two steps. Every name and
address is invented (RFC 5737/3849)."""

import re
import threading
import time

import pytest

from patchbay import name_lookup, neighbors
from tests.test_devices import (  # noqa: F401
    DEVICE, SAME, V2C, V3, engine, form_credential, signed_in, stored)
from tests.test_neighbors import device, heard

DNS = {"sw1.example.net": ["192.0.2.10"], "sw2": ["192.0.2.20"],
       "two.example.net": ["192.0.2.31", "2001:db8::31", "192.0.2.30"],
       "lo.example.net": ["127.0.0.1", "fe80::1%eth0", "0.0.0.0", "224.0.0.1", "::1",
                          "::ffff:127.0.0.1", "169.254.1.1"],
       "lie.example.net": ["192.0.2.99"]}
PTR = {"192.0.2.10": "sw1.example.net.", "192.0.2.50": "lie.example.net",
       "192.0.2.51": "<script>.example.net"}


@pytest.fixture()
def dns(monkeypatch):
    asked = []

    def forward(name):
        asked.append(name)
        return DNS.get(name, [])

    def reverse(ip):
        asked.append(ip)
        return PTR.get(ip, "")
    monkeypatch.setattr(name_lookup, "_resolve", forward)
    monkeypatch.setattr(name_lookup, "_reverse", reverse)
    name_lookup.clear()
    return asked


@pytest.mark.parametrize("text,want", [
    ("sw1.example.net", "sw1.example.net"), ("sw2.", "sw2"), ("192.0.2.1", None),
    ("192.168.1", None), ("10", None), ("0x7f.1", None), ("a b", None), ("x/y", None),
    ("", None), ("fe80::1%eth0", None)])
def test_only_a_hostname_is_looked_up(text, want):
    assert name_lookup.hostname(text) == want


def test_an_answer_leaves_out_what_no_device_has(dns):
    assert name_lookup.addresses("lo.example.net") == name_lookup.Answer((), unusable=True)
    assert name_lookup.addresses("two.example.net").addresses == (
        "192.0.2.30", "192.0.2.31", "2001:db8::31")
    assert name_lookup.addresses("none.example.net") == name_lookup.Answer(())


def test_no_more_addresses_than_the_limit(monkeypatch):
    monkeypatch.setattr(name_lookup, "_resolve",
                        lambda name: [f"192.0.2.{i}" for i in range(1, 40)])
    assert len(name_lookup.addresses("many.example.net").addresses) == name_lookup.MAX_ADDRESSES


def test_a_reverse_name_counts_only_when_it_leads_back(dns):
    assert name_lookup.name_of("192.0.2.10") == "sw1.example.net"
    assert name_lookup.name_of("192.0.2.50") is None     # lie.example.net is another address
    assert name_lookup.name_of("192.0.2.51") is None     # not a hostname
    assert name_lookup.name_of("127.0.0.1") is None


def test_an_answer_is_cached(dns):
    name_lookup.addresses("sw1.example.net")
    name_lookup.addresses("sw1.example.net")
    assert dns == ["sw1.example.net"]


def test_a_resolver_that_hangs_holds_no_more_than_its_slots(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(name_lookup, "_resolve", lambda name: release.wait(10) and [])
    monkeypatch.setattr(name_lookup, "_slots", threading.BoundedSemaphore(2))
    try:
        for n in ("a.example.net", "b.example.net"):
            with pytest.raises(name_lookup.TimedOut):
                name_lookup.addresses(n, timeout=0.05)
        with pytest.raises(name_lookup.Busy):
            name_lookup.addresses("c.example.net", timeout=0.05)
        with pytest.raises(name_lookup.TimedOut):     # one already asked: waited on again
            name_lookup.addresses("a.example.net", timeout=0.05)
        start = time.monotonic()
        assert name_lookup.many(["d.example.net", "e.example.net"], timeout=0.2) == {}
        assert time.monotonic() - start < 2
    finally:
        release.set()
    for _ in range(200):
        if not name_lookup._flying:
            break
        time.sleep(0.01)
    assert not name_lookup._flying


# --- Add a device ---------------------------------------------------------------------

def field(page, name):
    return re.search(f'name="{name}"[^>]*?value="([^"]*)"', page).group(1)


def post(client, **data):
    return client.post("/settings/devices/add", data=data, headers=SAME)


def resubmit(client, page, **changes):
    """The form as the page shows it, sent again with `changes`."""
    data = {n: field(page, n) for n in
            ("host", "looked", "filled_name", "filled_address", "name", "address", "note")}
    return post(client, **{**data, "snmp": "switches", **changes})


def test_a_hostname_is_looked_up_and_shown_before_anything_is_added(engine, signed_in, dns):
    form_credential(signed_in, V2C)
    r = post(signed_in, host="sw1.example.net", name="", address="", snmp="switches")
    assert r.status_code == 200 and engine.seen == [] and not stored().doc.get("devices")
    assert field(r.text, "name") == "sw1.example.net" and field(r.text, "address") == "192.0.2.10"
    r = resubmit(signed_in, r.text)
    assert r.status_code == 200 and "Device added" in r.text
    assert engine.posts()[0]["overwrite_ip"] == "192.0.2.10"
    assert stored().doc["devices"] == [
        {"name": "sw1.example.net", "address": "192.0.2.10", "snmp": "switches"}]


def test_look_up_adds_nothing_even_with_a_whole_form(engine, signed_in, dns):
    form_credential(signed_in, V2C)
    r = post(signed_in, **DEVICE, host="sw1.example.net", do="lookup")
    assert r.status_code == 200 and engine.seen == []
    assert field(r.text, "address") == "192.0.2.10"


def test_a_changed_host_drops_what_the_last_lookup_filled_in(engine, signed_in, dns):
    form_credential(signed_in, V2C)
    r = post(signed_in, host="sw1.example.net", snmp="switches")
    r = resubmit(signed_in, r.text, host="sw2")
    assert engine.seen == []
    assert field(r.text, "name") == "sw2" and field(r.text, "address") == "192.0.2.20"


def test_a_corrected_ip_replaces_the_one_that_the_engine_refused(engine, signed_in, dns):
    form_credential(signed_in, V2C)
    engine.refuse = (400, "Could not connect to core1 using ICMP.")
    r = post(signed_in, host="192.0.2.66", name="core1", snmp="switches")
    assert r.status_code == 502 and field(r.text, "address") == "192.0.2.66"
    engine.refuse = None
    r = resubmit(signed_in, r.text, host="192.0.2.67")
    assert "Device added" in r.text
    assert engine.posts()[-1]["overwrite_ip"] == "192.0.2.67"


def test_several_addresses_are_picked_from(engine, signed_in, dns):
    form_credential(signed_in, V2C)
    r = post(signed_in, host="two.example.net", snmp="switches")
    assert re.findall(r'name="pick" value="([^"]+)"', r.text) == [
        "192.0.2.30", "192.0.2.31", "2001:db8::31"]
    assert field(r.text, "address") == "" and engine.seen == []
    r = resubmit(signed_in, r.text)                      # none picked: asked again
    assert engine.seen == [] and 'name="pick"' in r.text
    r = resubmit(signed_in, r.text, pick="192.0.2.31")
    assert engine.posts()[0]["overwrite_ip"] == "192.0.2.31"


def test_a_name_with_no_address_says_so_and_takes_a_typed_one(engine, signed_in, dns):
    form_credential(signed_in, V2C)
    r = post(signed_in, host="none.example.net", snmp="switches")
    assert "DNS has no address for none.example.net" in r.text and engine.seen == []
    r = resubmit(signed_in, r.text, address="192.0.2.77")
    assert engine.posts()[0]["hostname"] == "none.example.net"


def test_loopback_from_dns_is_never_filled_in(engine, signed_in, dns):
    form_credential(signed_in, V2C)
    r = post(signed_in, host="lo.example.net", snmp="switches")
    assert field(r.text, "address") == "" and "can&#39;t have" in r.text and engine.seen == []


@pytest.mark.parametrize("ip,name", [("192.0.2.10", "sw1.example.net"), ("192.0.2.50", "")])
def test_an_ip_offers_its_reverse_name_or_asks_for_one(engine, signed_in, dns, ip, name):
    form_credential(signed_in, V2C)
    r = post(signed_in, host=ip, snmp="switches")
    assert field(r.text, "address") == ip and field(r.text, "name") == name
    assert engine.seen == []
    assert name or "Give the device a name" in r.text


def test_a_name_without_an_address_is_never_sent(engine, signed_in, dns):
    """A neighbor row whose address is empty."""
    form_credential(signed_in, V2C)
    r = post(signed_in, name="sw2", address="", snmp="switches")
    assert engine.seen == [] and field(r.text, "address") == "192.0.2.20"


def test_a_lookup_takes_the_editor_and_this_site(engine, signed_in, dns):
    r = signed_in.post("/settings/devices/add", data={"host": "sw1.example.net", "do": "lookup"},
                       headers={"Origin": "http://evil.example"})
    assert r.status_code == 403 and dns == []
    signed_in.cookies.clear()
    r = post(signed_in, host="sw1.example.net", do="lookup")
    assert r.status_code in (303, 401, 403) and dns == []


def test_a_lookup_that_times_out_says_so(engine, signed_in, monkeypatch):
    form_credential(signed_in, V2C)

    def slow(name, timeout=0):
        raise name_lookup.TimedOut
    monkeypatch.setattr(name_lookup, "addresses", slow)
    r = post(signed_in, host="sw1.example.net", do="lookup")
    assert r.status_code == 200 and "DNS didn&#39;t answer in time" in r.text


def test_no_credential_is_preselected_among_several(engine, signed_in, dns):
    form_credential(signed_in, V2C)
    page = signed_in.get("/settings/devices").text
    assert "Pick one" not in page
    form_credential(signed_in, V3)
    assert '<option value="">Pick one</option>' in signed_in.get("/settings/devices").text


# --- the engine's refusal ----------------------------------------------------------------

@pytest.mark.parametrize("message,want", [
    ("Could not connect to sw1.example.net using ICMP.",
     "192.0.2.10 didn&#39;t answer a ping"),
    ("Could not connect to sw1.example.net using SNMP.",
     "192.0.2.10 answered a ping, but not SNMP with the SNMP credential switches (SNMPv2c)"),
    ("Already have device sw1.example.net",
     "Already have device sw1.example.net patchbay tried 192.0.2.10 with the SNMP credential "
     "switches"),
    ("Could not connect to other.example.net using ICMP.",
     "Could not connect to other.example.net using ICMP. patchbay tried 192.0.2.10"),
])
def test_a_refusal_names_what_was_tried(engine, signed_in, message, want):
    form_credential(signed_in, V2C)
    engine.refuse = (400, message)
    r = post(signed_in, **DEVICE)
    assert r.status_code == 502 and want in r.text
    assert V2C["community"] not in r.text


# --- neighbors -----------------------------------------------------------------------------

def test_the_list_fills_an_address_from_dns_and_marks_it(engine, signed_in, dns):
    from patchbay import db
    from patchbay.config import load_settings
    form_credential(signed_in, V2C)
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        device(c, "core", "192.0.2.1")
        heard(c, "core", "Gi1", "sw2")
        heard(c, "core", "Gi2", "two.example.net")
        heard(c, "core", "Gi3", "lo.example.net")
    page = signed_in.get("/settings/devices").text
    row = page[page.index('aria-label="Address for sw2"') - 300:]
    assert 'value="192.0.2.20"' in row and "from DNS" in row
    assert "DNS has 3 addresses" in page
    assert 'aria-label="Look up two.example.net"' in page
    assert 'aria-label="Look up sw2"' not in page
    dns.clear()
    signed_in.get("/topology")
    signed_in.get("/settings")
    assert dns == []            # only the two pages that list neighbors ask


def test_a_public_address_is_not_filled_in_unasked(conn, dns, monkeypatch):
    monkeypatch.setattr(name_lookup, "public", lambda a: True)
    device(conn, "core", "192.0.2.1")
    heard(conn, "core", "Gi1", "sw2")
    page = neighbors.page(conn, {})
    neighbors.look_up(page)
    assert page["shown"][0]["address"] == "" and page["shown"][0]["dns"] == 1


def test_a_stored_address_needs_no_dns(conn, dns):
    device(conn, "core", "192.0.2.1")
    heard(conn, "core", "Gi1", "sw2")
    heard(conn, "core", "Gi2", "02:00:5e:99:00:01")
    conn.execute("INSERT INTO ipam_addresses (ip, hostname) VALUES ('192.0.2.88', 'sw2')")
    conn.execute("INSERT INTO ipam_addresses (ip, mac) VALUES ('192.0.2.89', '02:00:5e:99:00:01')")
    page = neighbors.page(conn, {})
    neighbors.look_up(page)
    assert {i["address"] for i in page["shown"]} == {"192.0.2.88", "192.0.2.89"}
    assert dns == []


def test_two_names_on_one_port_may_be_the_same_device(conn):
    device(conn, "core", "192.0.2.1")
    heard(conn, "core", "Gi1", "esx1.example.net", "vmnic0")
    heard(conn, "core", "Gi1", "02:00:5e:99:00:02", "vmnic0", source="cdp")
    heard(conn, "core", "Gi2", "pc1", "eth0")
    heard(conn, "core", "Gi2", "pc2", "eth1")
    conn.execute("UPDATE links SET source = 'lldp'")
    got = {i["name"]: i["same"] for i in neighbors.suggestions(conn)["shown"]}
    assert got["esx1.example.net"] == ["02:00:5e:99:00:02"]
    assert got["02:00:5e:99:00:02"] == ["esx1.example.net"]
    assert got["pc1"] == got["pc2"] == []
    assert len(got) == 4        # nothing merged


def test_an_esxi_host_suggests_the_vsphere_source(engine, signed_in, dns):
    from patchbay import db
    from patchbay.config import load_settings
    form_credential(signed_in, V2C)
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        device(c, "core", "192.0.2.1")
        heard(c, "core", "Gi1", "esx1")
        db.save_raw(c, source="librenms", endpoint="resources/links", payload=[
            {"remote_hostname": "esx1", "remote_platform": "VMware ESXi 8.0", "protocol": "cdp"}])
    assert "vSphere data source" in signed_in.get("/settings/devices").text


# --- a picked address, and an internet address --------------------------------------------

def test_another_pick_replaces_the_one_before(engine, signed_in, dns):
    form_credential(signed_in, V2C)
    r = post(signed_in, host="two.example.net", snmp="switches")
    engine.refuse = (400, "no")
    r = resubmit(signed_in, r.text, pick="192.0.2.30")
    assert field(r.text, "address") == field(r.text, "filled_address") == "192.0.2.30"
    r = resubmit(signed_in, r.text, do="lookup")
    engine.refuse = None
    r = resubmit(signed_in, r.text, pick="192.0.2.31")
    assert "Device added" in r.text and engine.posts()[-1]["overwrite_ip"] == "192.0.2.31"


def test_a_picked_address_goes_with_its_host(engine, signed_in, dns):
    form_credential(signed_in, V2C)
    r = post(signed_in, host="two.example.net", snmp="switches")
    engine.refuse = (400, "no")
    r = resubmit(signed_in, r.text, pick="192.0.2.30")
    engine.refuse = None
    r = resubmit(signed_in, r.text, host="sw2")
    assert field(r.text, "address") == "192.0.2.20" and field(r.text, "name") == "sw2"
    assert len(engine.posts()) == 1


@pytest.fixture()
def internet(monkeypatch):
    """203.0.113.0/24 stands in for the internet: no real address is written here."""
    monkeypatch.setattr(name_lookup, "public", lambda a: str(a).startswith("203.0.113."))


OUTSIDE = {"name": "edge.example.net", "address": "203.0.113.7", "snmp": "switches"}


def test_an_internet_address_takes_a_yes_for_that_address(engine, signed_in, dns, internet):
    form_credential(signed_in, V2C)
    for extra in ({}, {"confirm_public": "203.0.113.8"}):
        r = post(signed_in, **OUTSIDE, **extra)
        assert r.status_code == 409 and engine.seen == [] and not stored().doc.get("devices")
        assert 'name="confirm_public" value="203.0.113.7"' in r.text
    r = post(signed_in, **OUTSIDE, confirm_public="203.0.113.7")
    assert "Device added" in r.text and engine.posts()[0]["overwrite_ip"] == "203.0.113.7"


LOGIN = {"login": "\x00new", "model": "ios", "login_name": "backup", "login_user": "ro",
         "password": "loginCANARYpass"}


def test_a_login_password_takes_the_same_yes(engine, signed_in, dns, internet, monkeypatch):
    from patchbay import login_view
    form_credential(signed_in, V2C)
    post(signed_in, **OUTSIDE, confirm_public="203.0.113.7")
    give = {"device": OUTSIDE["name"], **LOGIN, "login": login_view.NEW}
    r = signed_in.post("/settings/devices/login", data=give, headers=SAME)
    assert r.status_code == 400 and "on the internet" in r.text
    assert not stored().doc.get("device_logins") and LOGIN["password"] not in r.text
    assert 'name="confirm_public" value="203.0.113.7"' in r.text
    form = {"name": "backup", "user": "ro", "password": LOGIN["password"],
            "device": OUTSIDE["name"], f"model.{OUTSIDE['name']}": "ios"}
    r = signed_in.post("/settings/logins", data=form, headers=SAME)
    assert r.status_code == 400 and not stored().doc.get("logins")
    assert 'name="confirm_public" value="203.0.113.7"' in r.text
    r = signed_in.post("/settings/devices/login",
                       data={**give, "confirm_public": "203.0.113.7"}, headers=SAME)
    assert r.status_code == 303 and stored().doc["device_logins"]
    # a password that goes there already needs no second yes
    r = signed_in.post("/settings/devices/login", headers=SAME, data={
        "device": OUTSIDE["name"], "login": "backup", "model": "iosxe"})
    assert r.status_code == 303


def test_a_stored_internet_address_is_shown_and_not_filled_in(conn, dns, internet):
    device(conn, "core", "192.0.2.1")
    heard(conn, "core", "Gi1", "203.0.113.9")
    heard(conn, "core", "Gi2", "sw2")
    conn.execute("INSERT INTO ipam_addresses (ip, hostname) VALUES ('203.0.113.10', 'sw2')")
    page = neighbors.page(conn, {})
    neighbors.look_up(page)
    assert sorted((i["address"], i["public"]) for i in page["shown"]) == [
        ("", "203.0.113.10"), ("", "203.0.113.9")]
    assert dns == []
