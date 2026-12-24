"""DNS lookups for **Add a device** and the neighbors list (#673): their limits,
what of an answer is offered, and the add form's two steps. Every name and
address is invented (RFC 5737/3849)."""

import re
import threading
import time

import pytest

from patchbay import name_lookup, neighbors
from tests.page_forms import forms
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
    """The form that the page shows, sent again as a browser does it, with
    `changes`: to its fields, and `do` or `use` for the button."""
    button = next(((k, changes.pop(k)) for k in ("do", "use") if k in changes), None)
    return post(client, **add_form(page).filled(button, **changes))


def add_form(page):
    """The add form with a main field, which a page shows once: setup's screens keep the
    neighbors' own forms below it (#677)."""
    found = forms(page, "/settings/devices/add")
    return next((f for f in found if "host" in f.fields), found[-1])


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
    assert field(r.text, "address") == "" and "doesn&#39;t fill in" in r.text and engine.seen == []


@pytest.mark.parametrize("ip,name", [("192.0.2.10", "sw1.example.net"), ("192.0.2.50", "")])
def test_an_ip_offers_its_reverse_name_or_asks_for_one(engine, signed_in, dns, ip, name):
    form_credential(signed_in, V2C)
    r = post(signed_in, host=ip, snmp="switches")
    assert field(r.text, "address") == ip and field(r.text, "name") == name
    assert engine.seen == []
    assert name or "Enter a name" in r.text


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

    def slow(name, timeout=0, fresh=False):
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


def protocols(conn, by_name):
    from patchbay import db
    db.save_raw(conn, source="librenms", endpoint="resources/links", payload=[
        {"remote_hostname": n, "protocol": p} for n, p in by_name.items()])


def test_two_names_on_one_port_may_be_the_same_device(conn):
    device(conn, "core", "192.0.2.1")
    heard(conn, "core", "Gi1", "esx1.example.net", "vmnic0")
    heard(conn, "core", "Gi1", "02:00:5e:99:00:02", "vmnic0")
    heard(conn, "core", "Gi2", "pc1", "eth0")
    heard(conn, "core", "Gi2", "pc2", "eth1")
    protocols(conn, {"esx1.example.net": "cdp", "02:00:5e:99:00:02": "lldp",
                     "pc1": "lldp", "pc2": "cdp"})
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
    assert field(r.text, "address") == "192.0.2.30"
    r = resubmit(signed_in, r.text, do="lookup")
    assert 'value="192.0.2.30" checked' in r.text       # still the one, until you pick another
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


# --- the fields disagree: nothing goes to the engine (review of #674) ----------------------

def asked(page):
    """The answers that the page offers: `use` -> the button's words."""
    got = add_form(page).answers()
    assert bool(got) == ("Which one is right?" in page)
    return got


def tried(engine):
    return [(p["hostname"], p["overwrite_ip"]) for p in engine.posts()]


@pytest.fixture(params=["/setup/wizard/neighbors", None], ids=["wizard", "devices"])
def refused_row(request, engine, signed_in, dns):
    """A neighbor's row, sent as its page draws it, that the engine refused."""
    from patchbay import db, wizard
    from patchbay.config import load_settings
    form_credential(signed_in, V2C)
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        device(c, "core", "192.0.2.1")
        heard(c, "core", "Gi1", "core1")
        wizard.mark_new(c)
        c.commit()
    page = signed_in.get(request.param or "/settings/devices").text
    form = page[page.index('id="neighbor-core1"'):].split("</form>")[0]
    data = {n: v for n, v in re.findall(r'<input[^>]*? name="(\w+)"[^>]*? value="([^"]*)"', form)}
    data |= {"address": "192.0.2.66", "snmp": "switches"}
    assert data.get("next") == request.param and "host" not in data
    engine.refuse = (400, "Could not connect to core1 using ICMP.")
    r = post(signed_in, **data)
    assert r.status_code == 502 and tried(engine) == [("core1", "192.0.2.66")]
    engine.refuse = None
    engine.seen.clear()
    data = {} if request.param is None else {"next": request.param}
    return lambda page, **changes: resubmit(signed_in, page, **{**data, **changes}), r.text


def test_a_refused_row_fills_in_the_main_field(refused_row):
    _, page = refused_row
    assert field(page, "host") == field(page, "address") == "192.0.2.66"
    assert field(page, "name") == "core1" and field(page, "filled_name") == ""


@pytest.mark.parametrize("where", ["host", "address"])
def test_a_corrected_address_after_a_refused_row_takes_one_add(engine, refused_row, where):
    again, page = refused_row
    engine.refuse = (400, "no")
    r = again(page, **{where: "192.0.2.67"})        # wrong too: both fields say it now
    assert field(r.text, "host") == field(r.text, "address") == "192.0.2.67"
    engine.refuse = None
    r = again(r.text, **{where: "192.0.2.68"})
    assert "Device added" in r.text or r.headers["location"].endswith("?added=core1#neighbors")
    assert tried(engine) == [("core1", "192.0.2.67"), ("core1", "192.0.2.68")]


def test_look_up_of_a_corrected_address_shows_it(engine, refused_row):
    again, page = refused_row
    r = again(page, host="192.0.2.67", do="lookup")
    assert field(r.text, "address") == "192.0.2.67" and field(r.text, "name") == "core1"
    assert tried(engine) == []
    again(r.text)
    assert tried(engine) == [("core1", "192.0.2.67")]


@pytest.mark.parametrize("do", [{}, {"do": "lookup"}])
@pytest.mark.parametrize("host,address", [("sw1.example.net", "192.0.2.10"), ("sw2", "192.0.2.20")])
def test_another_hostname_after_a_refused_row_is_shown_first(engine, refused_row, host, address, do):
    again, page = refused_row
    r = again(page, host=host, **do)
    assert r.status_code == 200 and tried(engine) == [] and asked(r.text) == {}
    assert field(r.text, "address") == address and field(r.text, "name") == "core1"
    assert "The address was 192.0.2.66 before. The name here is still yours, core1." in r.text
    again(r.text)
    assert tried(engine) == [("core1", address)]


def test_a_post_whose_addresses_differ_is_asked_about(engine, signed_in, dns):
    form_credential(signed_in, V2C)
    r = post(signed_in, host="192.0.2.66", name="core1", address="192.0.2.67", snmp="switches",
             note="rack 1")
    assert r.status_code == 409 and engine.seen == [] and not stored().doc.get("devices")
    assert "says 192.0.2.66, and Address says 192.0.2.67" in r.text
    assert field(r.text, "note") == "rack 1"
    assert asked(r.text) == {a: f"Use {a}" for a in ("192.0.2.66", "192.0.2.67")}
    r = resubmit(signed_in, r.text, use="192.0.2.67")
    assert engine.seen == [] and asked(r.text) == {}
    assert field(r.text, "host") == field(r.text, "address") == "192.0.2.67"
    assert field(r.text, "name") == "core1"


@pytest.mark.parametrize("data", [
    {"host": "192.0.2.66", "address": "192.0.2.67"},
    {"host": "192.0.2.66", "settled": "192.0.2.67 192.0.2.66", "address": "192.0.2.68"},
    {"host": "sw1.example.net", "address": "192.0.2.66"},
    {"host": "sw1.example.net", "name": "sw1.example.net", "address": "192.0.2.66"},
    {"host": "sw1.example.net", "settled": "sw2 192.0.2.20", "address": "192.0.2.66"},
    {"host": "none.example.net", "name": "none.example.net", "address": "192.0.2.66"},
    {"host": "192.0.2.66", "address": "sw1.example.net"},
    {"host": "sw1.example.net", "name": "sw1.example.net", "address": "sw2"},
    {"address": "192.0.2.66", "pick": "192.0.2.67"},
    {"host": "two.example.net", "settled": "two.example.net", "address": "192.0.2.66",
     "pick": "192.0.2.30"},
])
def test_no_post_that_says_two_addresses_is_sent(engine, signed_in, dns, data):
    form_credential(signed_in, V2C)
    r = post(signed_in, **{"name": "core1", "snmp": "switches", **data})
    assert engine.seen == [] and r.status_code == 409 and asked(r.text)
    assert asked(resubmit(signed_in, r.text).text) == asked(r.text)      # no answer: asked again
    for use in asked(r.text):           # an answer never sends either, and it settles it
        got = resubmit(signed_in, r.text, use=use)
        assert engine.seen == [] and asked(got.text) == {}


def test_an_address_typed_for_one_name_never_goes_with_the_next(engine, signed_in, dns):
    form_credential(signed_in, V2C)
    r = post(signed_in, host="none.example.net", snmp="switches")
    engine.refuse = (400, "no")
    r = resubmit(signed_in, r.text, address="192.0.2.77")
    engine.refuse = None
    engine.seen.clear()
    r = resubmit(signed_in, r.text, host="sw2")
    assert engine.seen == [] and "The address was 192.0.2.77 before." in r.text
    resubmit(signed_in, r.text)
    assert tried(engine) == [("sw2", "192.0.2.20")]


# --- a hostname in Address ------------------------------------------------------------------

@pytest.mark.parametrize("name,shown", [("sw1.example.net", "sw1.example.net"), ("", "sw1.example.net"),
                                        ("core1", "core1")])
def test_a_hostname_in_address_is_looked_up(engine, signed_in, dns, name, shown):
    form_credential(signed_in, V2C)
    r = post(signed_in, name=name, address="sw1.example.net", snmp="switches")
    assert r.status_code == 200 and engine.seen == []
    assert field(r.text, "address") == "192.0.2.10" and field(r.text, "name") == shown
    resubmit(signed_in, r.text)
    assert tried(engine) == [(shown, "192.0.2.10")]


def test_a_hostname_in_address_with_several_or_none(engine, signed_in, dns):
    form_credential(signed_in, V2C)
    r = post(signed_in, name="core1", address="two.example.net", snmp="switches")
    assert 'name="pick"' in r.text and engine.seen == []
    resubmit(signed_in, r.text, pick="192.0.2.30")
    assert tried(engine) == [("core1", "192.0.2.30")]
    r = post(signed_in, name="core2", address="none.example.net", snmp="switches")
    assert field(r.text, "host") == "none.example.net" and field(r.text, "address") == ""
    assert "DNS has no address" in r.text


# --- hints, ids, and addresses ----------------------------------------------------------------

@pytest.mark.parametrize("a,b,same", [
    (("sw3", "Gi1/0/1"), ("fdo2130a0bc", "GigabitEthernet1/0/1"), True),
    (("sw3", "1/0/14"), ("4gx1234567", "0/14"), True),
    (("sw3", "02:00:5e:99:00:07"), ("fdo2130a0bc", "0/14"), True),
    (("sw3", ""), ("fdo2130a0bc", "0/14"), True),
    (("sw3", "Gi1/0/1"), ("fdo2130a0bc", "Te1/0/1"), False),
    (("sw3", "1/0/14"), ("fdo2130a0bc", "0/15"), False),
    (("cam1", "eth0"), ("cam2", "eth0"), False),
    (("cam1", ""), ("cam2", ""), False),
    (("esx1", "vmnic0"), ("02:00:5e:99:00:02", "vmnic0"), True)])
def test_one_device_under_two_names(conn, a, b, same):
    device(conn, "core", "192.0.2.1")
    heard(conn, "core", "Gi1", *a)
    heard(conn, "core", "Gi1", *b)
    for pa, pb in (("lldp", "cdp"), ("lldp", "lldp")):
        conn.execute("DELETE FROM raw_payloads")
        protocols(conn, {a[0]: pa, b[0]: pb})
        got = {i["name"]: i["same"] for i in neighbors.suggestions(conn)["shown"]}
        assert got == ({a[0]: [b[0]], b[0]: [a[0]]} if same and pa != pb else {a[0]: [], b[0]: []})


@pytest.mark.parametrize("phone,other,platform,same", [
    ("SEP02005E990008", "02:00:5e:99:00:09", None, False),      # a PC behind the phone
    ("SEP02005E990008.example.net", "pc1", None, False),
    ("02:00:5e:99:00:08", "pc1", "Cisco IP Phone 8841", False),
    ("SEP02005E990008", "02:00:5e:99:00:08", None, True),       # the phone's own MAC
    ("sw3", "02:00:5e:99:00:09", "cisco C9300", True)])
def test_a_device_behind_a_phone_is_not_the_phone(conn, phone, other, platform, same):
    from patchbay import db
    device(conn, "core", "192.0.2.1")
    heard(conn, "core", "Gi1", phone, "Port 1")
    heard(conn, "core", "Gi1", other, other)
    db.save_raw(conn, source="librenms", endpoint="resources/links", payload=[
        {"remote_hostname": phone, "protocol": "cdp", "remote_platform": platform},
        {"remote_hostname": other, "protocol": "lldp"}])
    assert [bool(i["same"]) for i in neighbors.suggestions(conn)["shown"]] == [same, same]


def test_more_than_two_on_a_port_say_nothing(conn):
    device(conn, "core", "192.0.2.1")
    for n in ("sw3", "sw4", "sw5"):
        heard(conn, "core", "Gi1", n, "1/0/14")
    protocols(conn, {"sw3": "lldp", "sw4": "cdp", "sw5": "cdp"})
    assert not any(i["same"] for i in neighbors.suggestions(conn)["shown"])


def seeded_page(signed_in, *names):
    from patchbay import db
    from patchbay.config import load_settings
    form_credential(signed_in, V2C)
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        device(c, "core", "192.0.2.1")
        for i, n in enumerate(names):
            heard(c, "core", f"Gi{i}", n)
        c.commit()
    return signed_in.get("/settings/devices").text


def test_the_page_marks_a_possible_duplicate(engine, signed_in, dns):
    from patchbay import db
    from patchbay.config import load_settings
    seeded_page(signed_in, "sw3", "sw5")
    with db.connect(load_settings().db_path) as c:
        heard(c, "core", "Gi0", "4gx1234567890")
        protocols(c, {"sw3": "lldp", "4gx1234567890": "cdp"})
        c.commit()
    page = signed_in.get("/settings/devices").text
    assert page.count('<span class="tag warn">possible duplicate</span>') == 2
    assert page.count("May be the same device as ") == 2 and "maybe" not in page
    # discovered neighbors come before the devices
    assert page.index('id="h-neighbors"') < page.index('id="h-devices"')


def test_dismiss_hides_its_own_neighbor(engine, signed_in, dns):
    names = ["sw 1", "sw-1", "sw(1", "\uc2a4\uc704", "\u30d7\u30ea"]
    page = seeded_page(signed_in, *names)
    ids = re.findall(r' id="([^"]+)"', page)
    assert len(ids) == len(set(ids))
    for n in names:
        form = re.search(r'form="(dismiss-[^"]+)" aria-label="Dismiss ' + re.escape(n) + '"', page)[1]
        key = page.split(f'id="{form}">')[1].split("</form>")[0]
        assert f'name="key" value="{n}"' in key


def test_a_row_is_one_line_and_offers_a_lookup_only_for_a_name(engine, signed_in, dns):
    page = seeded_page(signed_in, "none.example.net", "sw 1", "02:00:5e:99:00:01", "monitor")
    assert page.count('<details class="nb"><summary>') == 4
    assert re.findall(r'aria-label="Look up ([^"]+)"', page) == ["none.example.net"]
    assert "monitor" not in dns


@pytest.mark.parametrize("address", ["2002:c000:204::1", "2001:0:c000:204::1", "64:ff9b::c000:204",
                                     "64:ff9b:1::c000:204"])
def test_an_address_that_hides_an_ipv4_one_takes_a_yes(engine, signed_in, monkeypatch, address):
    monkeypatch.setattr(name_lookup, "_resolve", lambda n: [address])
    form_credential(signed_in, V2C)
    r = post(signed_in, host="tunnel.example.net", snmp="switches")
    assert field(r.text, "address") == "" and "doesn&#39;t fill in" in r.text
    r = post(signed_in, name="t1", address=address, snmp="switches")
    assert r.status_code == 409 and engine.seen == [] and 'name="confirm_public"' in r.text
    r = post(signed_in, name="t1", address=address, snmp="switches", confirm_public=address)
    assert "Device added" in r.text


def test_which_addresses_are_usable_and_public():
    assert not name_lookup.usable("0.1.2.3") and not name_lookup.usable("0.0.0.0")
    assert name_lookup.usable("100.64.0.1") and not name_lookup.public("100.64.0.1")
    assert name_lookup.usable("fd00::1") and not name_lookup.public("fd00::1")


@pytest.mark.parametrize("name,own", [
    ("monitor", True), ("Monitor-DB.", True), ("patchbay", True), ("patchbay-monitor-1", True),
    ("patchbay-config-backup", True), ("monitor.patchbay_engines", True),
    ("monitor.patchbay-engines", True), ("librenms.patchbay-default", True),
    ("oxidized.dns.podman", True), ("librenms", True), ("librenms.example.net", False),
    ("host.docker.internal", True), ("monitor.example.net", False), ("monitor-1", False),
    ("sw1", False), ("patchbay-sw1", False)])
def test_the_stacks_own_names(name, own):
    assert name_lookup.own_name(name) is own


def test_the_stacks_own_names_are_all_the_names_in_its_files():
    """Read from the shipped files, so a new service or alias can't be missed."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    names, networks = set(), set()
    for f in ("compose.yaml", "compose.app.yaml"):
        # the generated file's own layout: PyYAML isn't a dependency
        text = (root / f).read_text()
        parts = dict(re.findall(r"^(services|networks):\n((?:(?:[ #].*)?\n)+)", text, re.M))
        services = re.findall(r"^  ([\w-]+):", parts["services"], re.M)
        assert {"patchbay", "poller"} <= set(services)
        names |= {n for s in services for n in (s, f"patchbay-{s}-1")}
        assert "aliases:\n" not in text      # a list over several lines would be missed
        for listed in re.findall(r"aliases: \[([^\]]+)\]", text):
            names |= {a.strip() for a in listed.split(",")}
        names |= set(re.findall(r"^    (?:container_name|hostname): (\S+)", text, re.M))
        networks |= {f"patchbay_{n}" for n in
                     ("default", *re.findall(r"^  ([\w-]+):", parts.get("networks", ""), re.M))}
    for unit in sorted((root / "quadlet").iterdir()):
        text = unit.read_text()
        names |= set(re.findall(r"^(?:ContainerName|HostName|NetworkAlias)=(\S+)", text, re.M))
        names |= {a for line in re.findall(r"^Network=(\S+)", text, re.M)
                  for a in re.findall(r"alias=([^,\s]+)", line)}
        networks |= set(re.findall(r"^NetworkName=(\S+)", text, re.M))
    assert {"librenms", "oxidized", "patchbay-monitor", "debug-proxy"} <= names
    assert {"patchbay_engines", "patchbay-engines"} <= networks
    missed = [n for name in names for n in (name, *(f"{name}.{net}" for net in networks))
              if not name_lookup.own_name(n)]
    assert missed == []


def test_a_container_name_fills_in_nothing(engine, signed_in, dns, monkeypatch):
    form_credential(signed_in, V2C)
    monkeypatch.setitem(DNS, "monitor", ["192.0.2.200"])
    r = post(signed_in, host="monitor", snmp="switches")
    assert field(r.text, "address") == "" and "own containers" in r.text and dns == []


# --- a resolver that hangs, fails, or changes its mind ------------------------------------------

def test_a_hung_resolver_leaves_look_up_a_slot_and_the_page_fast(engine, signed_in, monkeypatch):
    release = threading.Event()
    asked_for = []

    def hang(name):
        asked_for.append(name)
        if name == "sw1.example.net":
            return ["192.0.2.10"]
        release.wait(20)
        return []
    monkeypatch.setattr(name_lookup, "_resolve", hang)
    monkeypatch.setattr(name_lookup, "_slots", threading.BoundedSemaphore(name_lookup.SLOTS))
    monkeypatch.setattr(name_lookup, "_list_slots",
                        threading.BoundedSemaphore(name_lookup.LIST_SLOTS))
    monkeypatch.setattr(name_lookup.many, "__defaults__", (0.2,))
    try:
        seeded_page(signed_in, *(f"nb{i}" for i in range(12)))
        assert len(asked_for) == name_lookup.LIST_SLOTS
        signed_in.get("/settings/devices")
        assert len(asked_for) == name_lookup.LIST_SLOTS     # quiet: the list doesn't ask
        r = post(signed_in, host="sw1.example.net", do="lookup")
        assert field(r.text, "address") == "192.0.2.10"
    finally:
        release.set()


def test_a_list_that_ran_out_of_time_asks_again_only_after_two_minutes(monkeypatch):
    class Clock:
        now, sleep = 1000.0, staticmethod(time.sleep)

        def monotonic(self):
            return self.now
    clock, release, asked_for = Clock(), threading.Event(), []

    def hang(name):
        asked_for.append(name)
        release.wait(20)
        return ["192.0.2.10"]
    monkeypatch.setattr(name_lookup, "_resolve", hang)
    try:
        assert name_lookup.many(["a.example.net"], timeout=0.05) == {}
    finally:
        release.set()
    for _ in range(200):
        if not name_lookup._flying:
            break
        time.sleep(0.01)
    clock.now = time.monotonic()
    monkeypatch.setattr(name_lookup, "time", clock)
    clock.now += name_lookup.QUIET_S - 5
    # what the late answer left in the cache counts, and nothing new is asked
    assert name_lookup.many(["b.example.net", "a.example.net"]).keys() == {"a.example.net"}
    assert asked_for == ["a.example.net"]
    clock.now += 10
    assert "b.example.net" in name_lookup.many(["b.example.net"])
    assert asked_for == ["a.example.net", "b.example.net"] and name_lookup.QUIET_S == 120


def test_look_up_asks_again_whatever_the_cache_holds(engine, signed_in, monkeypatch):
    form_credential(signed_in, V2C)
    answers = {"new.example.net": []}
    monkeypatch.setattr(name_lookup, "_resolve", lambda n: answers[n])
    assert "DNS has no address" in post(signed_in, host="new.example.net", do="lookup").text
    answers["new.example.net"] = ["192.0.2.5"]
    r = post(signed_in, host="new.example.net", do="lookup")
    assert field(r.text, "address") == "192.0.2.5"


def test_no_answer_is_not_no_address(engine, signed_in, monkeypatch):
    import socket

    from patchbay import dns_fallback
    monkeypatch.setattr(name_lookup, "_resolve", dns_fallback.resolve)
    form_credential(signed_in, V2C)
    code = [socket.EAI_AGAIN]

    def fail(*a, **k):
        raise socket.gaierror(code[0], "no")
    monkeypatch.setattr(socket, "getaddrinfo", fail)
    monkeypatch.setattr(dns_fallback, "_original", None)
    r = post(signed_in, host="sw1.example.net", do="lookup")
    assert "DNS didn&#39;t answer" in r.text and "has no address" not in r.text
    assert dns_fallback.lookup("sw1.example.net") == frozenset()    # as its other callers expect
    code[0] = socket.EAI_NONAME
    r = post(signed_in, host="sw1.example.net", do="lookup")
    assert "DNS has no address for sw1.example.net" in r.text


def test_a_thread_that_cant_start_gives_its_slot_back(monkeypatch):
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(name_lookup, "_slots", slots)
    start = threading.Thread.start

    def fail(self):
        raise RuntimeError("can't start new thread")
    monkeypatch.setattr(threading.Thread, "start", fail)
    with pytest.raises(name_lookup.Busy):
        name_lookup.addresses("a.example.net")
    assert not name_lookup._flying
    monkeypatch.setattr(threading.Thread, "start", start)
    assert name_lookup.addresses("a.example.net") == name_lookup.Answer(())


# --- the page -----------------------------------------------------------------------------------

def test_a_lookup_never_echoes_a_password_and_says_to_type_it_again(engine, signed_in, dns):
    from patchbay import login_view
    form_credential(signed_in, V2C)
    data = {"host": "sw1.example.net", "snmp": "switches", "model": "ios",
            "login": login_view.NEW, "login_name": "backup", "login_user": "ro"}
    for secret in ("password", "enable"):
        r = post(signed_in, **data, **{secret: "typedCANARY"})
        assert "typedCANARY" not in r.text and "Enter the config backup password again" in r.text
        assert field(r.text, "login_user") == "ro"
    assert "password again" not in post(signed_in, **data).text


def test_the_first_form_asks_for_one_thing_and_enter_adds(engine, signed_in, dns):
    form_credential(signed_in, V2C)
    form = signed_in.get("/settings/devices").text.split('id="add-device"')[1].split("</form>")[0]
    assert 'name="host"' in form and 'name="name"' not in form and 'name="address"' not in form
    assert "<button" in form and re.search(r"<button[^>]*>", form)[0].count("name=") == 0
    r = post(signed_in, host="sw1.example.net", snmp="switches")
    form = r.text.split('id="add-device"')[1].split("</form>")[0]
    assert ("DNS gives 192.0.2.10 for sw1.example.net. Nothing is added yet. Check it, then select "
            "<b>Add this device</b>.") in form
    assert 'name="address"' in form and "<summary" not in r.text.split('id="add-device"')[0][-200:]
    assert re.search(r"<button[^>]*>", form)[0].count("name=") == 0


def test_a_hostname_in_other_letters_says_how(engine, signed_in, dns):
    form_credential(signed_in, V2C)
    for data in ({"host": "b\u00fccher.example"}, {"name": "b\u00fccher", "address": "192.0.2.5"}):
        r = post(signed_in, snmp="switches", **data)
        assert r.status_code == 400 and "xn--" in r.text and engine.seen == []


@pytest.mark.parametrize("refuse", [False, True])
def test_the_wizards_steps_stay_on_the_page(engine, signed_in, dns, refuse):
    form_credential(signed_in, V2C)
    back = {"next": "/setup/wizard/device", "snmp": "switches"}
    if refuse:
        engine.refuse = (400, "no")
        r = post(signed_in, name="sw1", address="192.0.2.10", **back)
    else:
        r = post(signed_in, host="sw1.example.net", **back)
    assert 'aria-label="Setup screens"' in r.text and 'aria-current="step"' in r.text
    assert 'name="next" value="/setup/wizard/device"' in r.text
    assert 'aria-label="Setup screens"' not in post(signed_in, host="sw2", snmp="switches").text


def test_the_edit_form_asks_for_an_internet_address_only_until_a_password_goes_there(
        engine, signed_in, dns, internet):
    form_credential(signed_in, V2C)
    post(signed_in, **OUTSIDE, confirm_public="203.0.113.7")

    def boxes(path="/settings/devices"):
        return signed_in.get(path).text.count('name="confirm_public"')
    assert boxes() == 1 and boxes("/settings/logins") == 1
    from patchbay import login_view
    r = signed_in.post("/settings/devices/login", headers=SAME, data={
        "device": OUTSIDE["name"], **LOGIN, "login": login_view.NEW, "confirm_public": "203.0.113.7"})
    assert r.status_code == 303
    assert boxes() == 0 and boxes("/settings/logins") == 0
    # another login's password for the same device goes where the first one does: no box, no question
    r = signed_in.post("/settings/devices/login", headers=SAME, data={
        "device": OUTSIDE["name"], **LOGIN, "login": login_view.NEW, "login_name": "other"})
    assert r.status_code == 303
    assert [d["login"] for d in stored().doc["device_logins"]] == ["other"]


def test_setup_adds_by_hostname_and_finishes_the_login_in_place(
        engine, signed_in, dns, internet, monkeypatch):
    """Setup's own forms, one after the other: the add, a login without a password
    (#672), and the yes for an internet address before a password goes there."""
    from patchbay import db, wizard
    from patchbay.config import load_settings
    monkeypatch.setitem(DNS, "edge.example.net", ["203.0.113.7"])
    form_credential(signed_in, V2C)
    with db.connect(load_settings().db_path) as c:
        wizard.mark_new(c)
        c.commit()
    first = "/setup/wizard/device"
    page = resubmit(signed_in, signed_in.get(first).text, host="edge.example.net",
                    snmp="switches").text
    assert engine.seen == [] and 'aria-label="Setup screens"' in page
    r = resubmit(signed_in, page, confirm_public="203.0.113.7")
    assert r.headers["location"] == first + "?added=edge.example.net#devices"
    assert "Added edge.example.net at 203.0.113.7." in signed_in.get(r.headers["location"]).text
    assert tried(engine) == [("edge.example.net", "203.0.113.7")]

    def save(page, old, **changes):
        form = next(f for f in forms(page, "/settings/logins") if f.fields["old"] == old)
        assert form.fields["next"] == first
        return signed_in.post("/settings/logins", headers=SAME, follow_redirects=False,
                              data=form.filled(**changes))
    r = save(signed_in.get(first).text, "", name="backup", user="ro", device="edge.example.net",
             confirm_public="203.0.113.7", **{"model.edge.example.net": "ios"})
    assert (r.status_code, r.headers["location"]) == (303, first + "?saved=login#logins")
    page = signed_in.get(first).text
    assert "no saved password" in page.split("backup (edge.example.net", 1)[1][:80]
    r = save(page, "backup", password="loginCANARYpass")
    assert r.status_code == 400 and f'action="{first}"' in r.text and "CANARY" not in r.text
    r = save(r.text, "backup", password="loginCANARYpass", confirm_public="203.0.113.7")
    assert (r.status_code, r.headers["location"]) == (303, first + "?saved=login#logins")
    assert "backup (edge.example.net)." in signed_in.get(first).text
