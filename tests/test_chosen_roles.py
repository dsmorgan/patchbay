"""The role that someone chooses for a device (#697): it wins everywhere, no poll
takes it back, automatic is the way back, and a restore keeps it."""
from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest

from patchbay import (alerting, attention, cli, db, known_cables, normalize, poll,
                      settings_view, shortcuts, stack_health)
from patchbay import settings_store as store
from tests.test_collectors import _LnmsFake
from tests.test_device_roles import net  # noqa: F401
from tests.test_mcp import _call, demo_db, mcp_client  # noqa: F401
from tests.test_settings import add, client, path, settings_text  # noqa: F401
from tests.test_settings_page import save, shown


def choose(conn, *entries):
    """Save these as all the choices, as Settings does."""
    store.change(conn, {}, "test", lambda doc: {**doc, "device_roles": [
        {"device": d, "role": r} for d, r in entries]})


def saved(conn, name):
    return tuple(conn.execute("SELECT role, role_guess FROM devices WHERE name = ?",
                              (name,)).fetchone())


# --- the choice wins, and polls leave it -------------------------------------

def test_an_unrecognized_switch_joins_the_map_and_the_alerts(net):
    from patchbay.web import build_topology_graph

    net.add("sw1", "generic", "server")
    net.poll()
    assert net.role("sw1") is None
    choose(net.conn, ("sw1", "switch"))
    assert net.role("sw1") == "switch"              # at once, with no poll
    for _ in range(2):
        net.poll()
        assert net.role("sw1") == "switch"
    assert {n["name"]: n["role"] for n in build_topology_graph(net.conn, net.settings)["nodes"]} \
        == {"sw1": "switch"}
    assert attention.device_totals(net.conn)["total"] == 1
    assert attention.other_devices(net.conn) == []
    net.devices["sw1"]["status"] = 0
    net.poll()
    assert net.alerts() == {"device:sw1"}


def test_the_choice_wins_over_a_guess_and_a_stated_role(net):
    net.add("box1", "ios", "network")
    net.add("fw1.example.net", "somethingnew", "network")

    def own():
        db.upsert_device(net.conn, name="fw1", source="opnsense", role="firewall", status="up")
        normalize.normalize(net.conn)
    own()
    choose(net.conn, ("box1", "router"), ("fw1", "router"))
    for _ in range(2):
        net.poll()
        assert (net.role("box1"), net.role("fw1")) == ("router", "router")
        own()
        assert (net.role("box1"), net.role("fw1")) == ("router", "router")
    choose(net.conn)
    # what patchbay works out, and how sure it is of it
    assert saved(net.conn, "box1") == ("switch", 1) and saved(net.conn, "fw1") == ("firewall", None)
    net.poll()
    own()
    assert saved(net.conn, "box1") == ("switch", 1) and saved(net.conn, "fw1") == ("firewall", None)


def test_automatic_brings_back_what_librenms_says_now(net):
    net.add("box1", "generic", "server")
    net.poll()
    choose(net.conn, ("box1", "ap"))
    net.poll()
    net.devices["box1"]["type"] = "firewall"
    net.poll()
    assert net.role("box1") == "ap"
    choose(net.conn)
    assert net.role("box1") == "firewall"
    choose(net.conn, ("box1", "ap"))
    net.devices["box1"]["type"] = "server"
    net.poll()
    choose(net.conn)
    assert net.role("box1") is None


def test_a_vm_with_a_chosen_role_stays_its_sources_vm(net):
    """vSphere keeps writing it and its ports, and retires it when it goes."""
    def vsphere(*vms):
        ids = [db.upsert_vm(net.conn, name=n, source="vsphere", host="vmhost1", status="up")
               for n in vms]
        db.retire_devices(net.conn, source="vsphere", keep=vms, roles=("vm",))
        normalize.normalize(net.conn)
        return ids
    vsphere("vrouter1", "vm2")
    choose(net.conn, ("vrouter1", "router"))
    assert None not in vsphere("vrouter1", "vm2")   # None: a device of another source
    assert net.role("vrouter1") == "router"
    vsphere("vm2")
    assert net.conn.execute("SELECT 1 FROM devices WHERE name = 'vrouter1'").fetchone() is None


def test_a_retire_goes_by_the_sources_own_role(net):
    """Also for a source that retires before it writes."""
    for name, role in (("cam1", "camera"), ("cam2", "camera")):
        db.upsert_device(net.conn, name=name, source="zz-cams", role=role, status="up")
    choose(net.conn, ("cam1", "switch"))
    assert db.retire_devices(net.conn, source="zz-cams", keep=["cam2"], roles=["camera"]) == ["cam1"]


def test_automatic_has_the_role_that_a_source_stated_meanwhile(net):
    def says(role):
        db.upsert_device(net.conn, name="box1", source="zz-other", role=role, status="up")
        normalize.normalize(net.conn)
    says("switch")
    choose(net.conn, ("box1", "ap"))
    says("router")
    assert net.role("box1") == "ap"
    choose(net.conn)
    assert net.role("box1") == "router"


def test_automatic_after_a_merge_gave_the_device_its_short_name(net):
    db.upsert_device(net.conn, name="SW1.example.net", source="librenms", status="up")
    choose(net.conn, ("SW1.example.net", "switch"))
    normalize.normalize(net.conn)
    assert net.role("sw1") == "switch"
    choose(net.conn)
    assert net.role("sw1") is None


def test_an_inferred_switch_takes_no_role(net):
    db.upsert_device(net.conn, name="closet", source="declared", role="unmanaged-switch")
    choose(net.conn, ("closet", "switch"))
    assert net.role("closet") == "unmanaged-switch"


def test_a_poll_whose_normalize_fails_keeps_the_choice(net, monkeypatch):
    net.add("sw1", "generic", "server")
    net.poll()
    choose(net.conn, ("sw1", "switch"))
    net.conn.commit()

    def broken(*a, **k):
        net.conn.execute("DELETE FROM links")
        raise RuntimeError("boom")
    monkeypatch.setattr(normalize, "_fuse_links", broken)

    class Again:
        def collect(self, settings, conn):
            net.collect()
            return "ok"
    monkeypatch.setattr(_LnmsFake, "routes", {}, raising=False)
    poll.run_cycle(net.conn, net.settings, {"librenms": Again()}, poll.Report(),
                   configured=["librenms"], full=False)
    assert net.role("sw1") == "switch"


# --- which device ------------------------------------------------------------

def test_a_device_that_goes_and_comes_back_has_its_role(net):
    net.add("sw1", "generic", "server")
    net.add("srv1", "linux", "server")
    net.poll()
    choose(net.conn, ("sw1", "switch"))
    gone = net.devices.pop("sw1")
    net.poll()
    assert net.role("sw1") is None and net.alerts() == set()
    net.devices["sw1"] = gone
    net.poll()
    assert net.role("sw1") == "switch"


@pytest.mark.parametrize("called", ["sw1", "SW1.example.net", "SERIAL1"])
def test_a_choice_reaches_the_device_by_any_of_its_names(net, called):
    net.add("sw1.example.net", "generic", "server")
    net.devices["sw1.example.net"]["serial"] = "SERIAL1"
    net.poll()
    choose(net.conn, (called, "switch"))
    assert net.role("sw1") == "switch"
    net.poll()
    assert net.role("sw1") == "switch"


def test_a_renamed_device_with_its_old_name_as_another_name(net):
    net.add("old1", "generic", "server")
    net.poll()
    choose(net.conn, ("old1", "switch"))
    net.devices["old1"]["sysName"] = "new1"
    net.collect()
    normalize.normalize(net.conn, {"old1": "new1"})
    assert net.role("new1") == "switch"


def test_the_last_of_two_entries_for_one_device_counts(net):
    net.add("sw1", "generic", "server")
    net.poll()
    choose(net.conn, ("sw1", "switch"), ("sw1.example.net", "router"))
    assert net.role("sw1") == "router"


def test_a_guess_for_the_same_box_yields_to_the_choice(net):
    """One box under two names: the chosen record is the one on the map."""
    net.add("sw1", "ios", "network", ip="192.0.2.7")
    db.upsert_device(net.conn, name="192.0.2.7", source="zz-other", mgmt_ip="192.0.2.7", status="up")
    net.poll()
    assert net.role("sw1") == "switch"
    choose(net.conn, ("192.0.2.7", "router"))
    assert (net.role("192.0.2.7"), net.role("sw1")) == ("router", None)
    net.poll()
    assert (net.role("192.0.2.7"), net.role("sw1")) == ("router", None)


# --- what the role switches on -----------------------------------------------

def test_a_cable_pulled_before_the_choice_stays_quiet(net):
    net.add("sw1", "ios", "network")
    net.add("sw2", "generic", "server")
    net.poll()
    db.upsert_link(net.conn, a_device="sw1", a_interface="1/0/1", b_device="sw2",
                   b_interface="1/0/1", source="lldp")
    known_cables.record(net.conn, db.now())
    net.conn.execute("DELETE FROM links")
    choose(net.conn, ("sw2", "switch"))
    assert net.conn.execute("SELECT COUNT(*) FROM known_cables").fetchone()[0] == 0


def test_a_first_guess_for_a_chosen_device_silences_nothing(net):
    """It is down and alerts. That LibreNMS now has a role for it too isn't its first."""
    net.add("sw1", "generic", "server")
    net.poll()
    choose(net.conn, ("sw1", "switch"))
    net.devices["sw1"]["status"] = 0
    net.poll()
    assert net.alerts() == {"device:sw1"}
    net.devices["sw1"]["type"] = "network"
    net.poll()
    net.poll()
    assert net.alerts() == {"device:sw1"}


# --- backups and the settings file -------------------------------------------

def test_a_restore_keeps_the_choice_when_the_engine_lost_its_type(path, clean_env, tmp_path):
    clean_env.setenv("PATCHBAY_DB", str(path))
    with db.connect(path) as c:
        db.init(c)
        db.upsert_device(c, name="sw1", source="librenms", status="up")
        choose(c, ("sw1", "switch"))
        c.commit()
    copy = tmp_path / "copy.db"
    assert cli.main(["backup", str(copy)]) in (0, None)
    with db.connect(path) as c:
        choose(c)
        c.commit()
    assert cli.main(["restore", str(copy)]) in (0, None)
    with db.connect(path) as c:
        assert saved(c, "sw1")[0] == "switch"
        # the new engine lists it with no type that says anything
        db.guess_role(c, names=["sw1"], role=None)
        normalize.normalize(c)
        assert saved(c, "sw1")[0] == "switch"
        c.commit()


def test_the_settings_file_has_it(net):
    choose(net.conn, ("sw1", "ap"))
    doc = store.read(net.conn).doc
    assert store.from_toml(store.to_toml(doc))["device_roles"] == [{"device": "sw1", "role": "ap"}]
    with pytest.raises(ValueError):
        store.check_entry("device_roles", {"device": "sw1", "role": "camera"})


# --- the pages ---------------------------------------------------------------

@pytest.fixture
def pages(path, client):  # noqa: F811
    with db.connect(path) as c:
        db.init(c)
        for name, role in (("core1", "switch"), ("mystery1", None), ("nas1", None), ("vm1", "vm")):
            db.upsert_device(c, name=name, source="librenms", role=role, status="up")
        did = db.upsert_device(c, name="core1", source="librenms", role="switch")
        db.upsert_interface(c, device_id=did, name="1/0/1", oper_status="up")
        db.upsert_endpoint(c, mac="02:00:00:00:00:01", source="fdb", device="core1",
                           interface="1/0/1", hostname="nas1", ip="192.0.2.50")
        c.commit()
    return client


def test_choosing_on_settings_and_back(pages, path):
    assert add(pages, "device_roles", device="mystery1", role="").status_code == 400
    assert add(pages, "device_roles", device="mystery1", role="switch").status_code == 200
    row, = shown(pages, "device_roles")
    assert row["text"] == "mystery1: switch" and ">Switch<" in row["row"]
    assert 'class="card switch"' in pages.get("/device/mystery1").text      # with no poll
    assert save(pages, "device_roles", row, role="ap").status_code == 200
    assert 'class="card ap"' in pages.get("/device/mystery1").text
    row, = shown(pages, "device_roles")
    assert pages.post("/settings/entry/delete", json={
        "setting": "device_roles", "id": row["id"]}).status_code == 200
    assert "unknown role" in pages.get("/device/mystery1").text
    assert "device_roles" in settings_text(pages, "device_roles")


def test_the_device_page_and_the_overview_offer_it(pages):
    new = "/settings/devices?add=device_roles&amp;device=mystery1"
    assert re.search(rf'href="{re.escape(new)}"[^>]*>choose its role<',
                     pages.get("/device/mystery1").text)
    assert re.search(rf'href="{re.escape(new)}"[^>]*>choose<', pages.get("/").text)
    assert "in LibreNMS to network" not in pages.get("/").text
    add(pages, "device_roles", device="mystery1.example.net", role="switch")
    row, = shown(pages, "device_roles")
    assert f'href="/settings/devices?show=device_roles&amp;entry={row["id"]}" class="muted">change its role<' \
        in pages.get("/device/mystery1").text
    assert 'device=mystery1"' not in pages.get("/").text


@pytest.mark.parametrize("name, there", [("core1", True), ("mystery1", False), ("nas1", True),
                                         ("vm1", False)])
def test_show_on_map_only_for_what_the_map_has(pages, name, there):
    assert ("show on map" in pages.get(f"/device/{name}").text) == there
    add(pages, "device_roles", device="mystery1", role="switch")
    assert "show on map" in pages.get("/device/mystery1").text


def test_the_mcp_tools_say_the_chosen_role(mcp_client, demo_db):  # noqa: F811
    with db.connect(demo_db) as c:
        choose(c, ("edge1", "router"))
    assert _call(mcp_client, "device", {"name": "edge1"})["device"]["role"] == "router"


def test_the_tabs_dont_scroll_the_page_away_from_an_opened_editor(pages):
    """On a phone, the row of tabs took the page back up, past what the link opened."""
    tabs = pages.get("/settings/devices").text.split("const showActive")[1].split("showActive();")[0]
    assert "scrollLeft" in tabs and "scrollIntoView" not in tabs


# --- one box under two names -------------------------------------------------

def _firewall(conn, aliases=None):
    """The firewall's own source calls it by its address, and LibreNMS fw1."""
    db.upsert_device(conn, name="192.0.2.1", source="opnsense", role="firewall", status="up",
                     mgmt_ip="192.0.2.1")
    db.upsert_device(conn, name="fw1", source="librenms", status="up", mgmt_ip="192.0.2.1")
    normalize.normalize(conn, aliases or {})


def _role_links(conn):
    links = shortcuts.Shortcuts(conn, store.read(conn).doc)
    return {name: links.role(name) for name, in conn.execute("SELECT name FROM devices")}


def test_the_second_record_of_a_box_links_to_the_first(pages, path):
    with db.connect(path) as c:
        _firewall(c)
        c.commit()
    page = pages.get("/").text
    assert re.search(r'href="/device/192\.0\.2\.1" aria-label="[^"]*">same device as 192\.0\.2\.1<',
                     page)
    assert "device=fw1" not in page
    page = pages.get("/device/fw1").text
    assert '<a href="/device/192.0.2.1" class="muted">same device as 192.0.2.1</a>' in page
    assert "choose its role" not in page
    # the first one can still be corrected
    assert "choose its role" in pages.get("/device/192.0.2.1").text


def test_a_second_record_of_a_guessed_device_links_to_it(net):
    net.add("sw1", "ios", "network", ip="192.0.2.7")
    db.upsert_device(net.conn, name="192.0.2.7", source="zz-other", mgmt_ip="192.0.2.7", status="up")
    net.poll()
    links = _role_links(net.conn)
    assert links["192.0.2.7"] == {"text": "Same device as sw1", "href": "/device/sw1"}
    assert links["sw1"]["text"] == "Choose its role"


def test_settings_warns_about_a_role_for_the_second_record(pages, path):
    with db.connect(path) as c:
        _firewall(c)
        c.commit()
    add(pages, "device_roles", device="192.0.2.1", role="router")
    assert "Same device as" not in shown(pages, "device_roles")[0]["row"]
    add(pages, "device_roles", device="fw1", role="firewall")
    rows = {r["text"]: r["row"] for r in shown(pages, "device_roles")}
    assert "Same device as 192.0.2.1" in rows["fw1: firewall"]
    assert "Same device as" not in rows["192.0.2.1: router"]


@pytest.mark.parametrize("aliases", [{"fw1": "192.0.2.1"}, {"192.0.2.1": "fw1"}])
@pytest.mark.parametrize("pick, other", [("fw1", "192.0.2.1"), ("192.0.2.1", "fw1")])
def test_a_stored_devices_own_name_wins_over_another_name(net, aliases, pick, other):
    """An alias doesn't merge two records that sources report."""
    _firewall(net.conn, aliases)
    was = net.role(other)
    choose(net.conn, (pick, "router"))
    _firewall(net.conn, aliases)
    assert (net.role(pick), net.role(other)) == ("router", was)
    links = _role_links(net.conn)
    assert links[pick]["text"] == "Change its role"
    assert links[other]["text"] == ("Same device as 192.0.2.1" if other == "fw1"
                                    else "Choose its role")


def test_switches_behind_one_address_are_no_second_records(net):
    """LibreNMS polls each through its own forwarded port: a choice for one says
    nothing about the others."""
    net.add("sw1", "ios", "network", ip="192.0.2.7")
    net.add("sw2", "generic", "server", ip="192.0.2.7")
    net.poll()
    assert _role_links(net.conn)["sw2"]["text"] == "Choose its role"
    choose(net.conn, ("sw2", "switch"))
    known = settings_view.Known(net.conn)
    for _ in range(3):
        assert (net.role("sw1"), net.role("sw2")) == ("switch", "switch")
        assert known.doubled("sw2") is None
        net.poll()
    # what a source states still wins over a guess at its address, as with no choice
    db.upsert_device(net.conn, name="192.0.2.7", source="opnsense", role="firewall", status="up",
                     mgmt_ip="192.0.2.7")
    normalize.normalize(net.conn)
    net.poll()
    assert (net.role("sw1"), net.role("192.0.2.7")) == (None, "firewall")


def test_an_entrys_own_device_is_discovered_whatever_its_name_also_means(pages, path):
    with db.connect(path) as c:
        c.execute("INSERT INTO aliases (alias, canonical, kind) VALUES ('mystery1', 'gone1', ?)",
                  (db.ALIAS_MERGE,))
        c.commit()
        assert settings_view.Known(c).own_name("mystery1") is None      # as a cable's end
        assert settings_view.Known(c).own_name("mystery1", role=True) == "mystery1"
        entry = {"device_roles": [{"device": "mystery1", "role": "switch"}]}
        table, = (t for t in settings_view.tables(entry, settings_view.Known(c))
                  if t["name"] == "device_roles")
    assert "tag" not in table["rows"][0]["cells"][0]


# --- a choice that names no device -------------------------------------------

def _lost(conn, settings):
    items, checked = attention.attention_items(conn, settings)
    return [i for i in items if i["rule"] == "chosen-role-missing"], checked


@pytest.fixture
def renamed(net):
    """attic-sw, with a chosen role, got a new name in LibreNMS."""
    net.add("attic-sw", "generic", "server")
    net.add("sw2", "ios", "network")
    _polled(net)
    choose(net.conn, ("attic-sw", "switch"))
    _polled(net)
    assert _lost(net.conn, net.settings)[0] == []
    net.devices.pop("attic-sw")
    net.add("loft-sw", "generic", "server")
    return net


def _polled(net, ok=True):
    """A poll, with the record of it that poll.run keeps."""
    at = db.now()
    if ok:
        net.poll()
        db.record_source_success(net.conn, "librenms", at)
    db.set_state(net.conn, "last_poll", json.dumps({"ts": at, "complete": ok}))
    db.save_configured_sources(net.conn, ["librenms"])


def test_a_renamed_device_leaves_one_line_that_links_to_the_entry(renamed):
    _polled(renamed)
    [item], checked = _lost(renamed.conn, renamed.settings)
    assert item["text"] == "1 chosen role has no device: attic-sw"
    assert "every chosen role has a device" in checked
    rid, = settings_view.row_ids("device_roles", store.read(renamed.conn).doc["device_roles"])
    assert item["href"] == f"/settings/devices?show=device_roles&entry={rid}"
    # nobody is notified
    assert alerting.RULES["chosen-role-missing"].route == "none"
    choose(renamed.conn, ("loft-sw", "switch"))
    assert _lost(renamed.conn, renamed.settings)[0] == []


def test_the_line_waits_while_a_device_may_still_come_back(renamed, monkeypatch):
    _polled(renamed)
    assert _lost(renamed.conn, renamed.settings)[0]
    _polled(renamed, ok=False)                      # the last poll failed
    assert _lost(renamed.conn, renamed.settings)[0] == []
    _polled(renamed)
    db.set_state(renamed.conn, db.SOURCE_SUCCESS, json.dumps(
        {"librenms": {"started": 1, "finished": db.now() - 3600}}))
    renamed.conn.execute("UPDATE raw_payloads SET fetched_at = fetched_at - 3600")
    assert _lost(renamed.conn, renamed.settings)[0] == []       # an old backup, or a dead engine


def test_the_line_waits_for_a_source_that_no_poll_has_tried(renamed, monkeypatch):
    _polled(renamed)
    monkeypatch.setattr(attention, "configured_sources", lambda settings: ["librenms", "unifi"])
    assert list(attention.source_freshness(renamed.conn, renamed.settings)) == ["librenms"]
    assert _lost(renamed.conn, renamed.settings)[0] == []


def test_a_source_that_waits_for_settings_doesnt_hold_the_line(renamed, monkeypatch):
    """Such as the stack's config backup engine, until a device has a login."""
    _polled(renamed)
    monkeypatch.setattr(attention, "configured_sources", lambda settings: ["librenms", "oxidized"])
    db.save_configured_sources(renamed.conn, ["librenms", "oxidized"])
    assert _lost(renamed.conn, renamed.settings)[0] == []
    db.set_state(renamed.conn, db.WAITING_SOURCES, json.dumps({"oxidized": "a login"}))
    assert _lost(renamed.conn, renamed.settings)[0]


def test_the_line_waits_until_a_restored_engine_has_every_device(renamed, monkeypatch):
    _polled(renamed)
    settings = SimpleNamespace(managed=[SimpleNamespace(role="monitor", state="polled")])
    doc = {"devices": [{"name": "sw2", "snmp": "lab"}, {"name": "attic-sw", "snmp": "lab"}]}

    def awaited(*listed, settings=settings):
        renamed.conn.execute("DELETE FROM raw_payloads")
        db.save_raw(renamed.conn, source="librenms", endpoint="devices", payload=[
            {"hostname": name, "last_polled": at} for name, at in listed])
        return stack_health.awaited(renamed.conn, doc, settings)
    polled = ("sw2", "2026-01-02 03:04:05")
    assert awaited(polled)
    assert awaited(polled, ("attic-sw", None))
    assert not awaited(polled, ("attic-sw", "2026-01-02 03:04:05"))
    doc["devices"][1]["polling"] = "paused"         # it never will be polled
    assert not awaited(polled, ("attic-sw", None))
    assert not awaited(settings=renamed.settings)   # a LibreNMS of your own
    assert _lost(renamed.conn, renamed.settings)[0]
    monkeypatch.setattr(stack_health, "awaited", lambda *a: True)
    assert _lost(renamed.conn, renamed.settings)[0] == []


def test_the_devices_card_counts_the_chosen_roles(pages):
    add(pages, "device_roles", device="mystery1", role="switch")
    page = pages.get("/settings").text
    assert "1 chosen role" in page and "0 devices" not in page
