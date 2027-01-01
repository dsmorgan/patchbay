"""The Settings page (ADR-0005, build step 2): adding, changing, deleting, and
reordering entries without typing syntax, what it says about names patchbay
doesn't know, and what it refuses."""

import html
import json
import re
import sqlite3
from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient

from patchbay import db as pdb, settings_nav, settings_store as store, settings_view as view
from patchbay.config import load_settings
from tests.test_settings import (AWKWARD, ROOT, add, add_cable, client, history,  # noqa: F401
                                 path, put, rows, set_value, settings_text, stored)

HOSTILE = "\"><img src=x onerror=alert(1)>'</script>"


def network(path):
    """A switch, a server, a firewall, a VLAN, and a host that isn't a device."""
    with pdb.connect(path) as c:
        pdb.init(c)
        for name, role, ports in (("core1", "switch", ("1/0/1", "1/0/2", "1/0/10", "Vlan20")),
                                  ("hyp1", "hypervisor", ("vmnic0",)), ("fw1", "firewall", ())):
            did = pdb.upsert_device(c, name=name, source="test", role=role, status="up",
                                    mgmt_ip="192.0.2.9")
            for p in ports:
                pdb.upsert_interface(c, device_id=did, name=p, oper_status="up")
        c.execute("INSERT INTO aliases (alias, canonical) VALUES ('ABC123', 'core1')")
        pdb.upsert_endpoint(c, mac="02:00:00:00:00:01", source="test", ip="192.0.2.50",
                            hostname="tv.example.net")
        c.execute("INSERT INTO vlans (vid, name, source) VALUES (20, 'servers', 'test')")
        c.commit()


def shown(client, name):
    """The entries of one setting as the page draws them: id, text, inputs."""
    part = settings_text(client, name).split(f'<section class="set" id="{name}"')[1]
    return [{"id": m[1], "text": html.unescape(m[2]), "inputs": json.loads(m[3]), "row": m[4]}
            for m in re.finditer(r'<tr class="row[^"]*" id="row-[^"]*" data-id="([^"]*)"\s+'
                                 r'data-text="([^"]*)" data-inputs=\'([^\']*)\'>(.*?)</tr>',
                                 part.split("</section>")[0], re.S)]


def save(client, setting, row, /, **inputs):
    """Change an entry as the page does: every input, some of them retyped."""
    return client.post("/settings/entry", json={
        "setting": setting, "id": row["id"],
        "inputs": {**row["inputs"], **{k.replace("__", "."): v for k, v in inputs.items()}}})


def tags(client, name):
    return [re.findall(r'<span class="tag[^>]*>([^<]*)<', r["row"]) for r in shown(client, name)]


# --- the words and inputs cover the settings -------------------------------------

def test_every_setting_has_its_words_and_inputs(client):
    # tests/test_sources.py has the sources' own, tests/test_devices.py the devices'
    assert {*view.TABLES, *view.SINGLES, "sources", "plugins", *view.OWN_SECTIONS} - {
        store.LOGIN_SECRET, store.SNMP_SECRET} == set(store.SETTINGS)
    assert {n for _, _, names in view.GROUPS for n in names} == set(view.SINGLES)
    for name, t in view.TABLES.items():
        assert list(t.fields) and set(t.fields) == set(store.SETTINGS[name].fields), name
        assert bool(t.order) == store.SETTINGS[name].ordered, name
    body = settings_text(client)
    for name in store.SETTINGS:
        assert view.title(name) in html.unescape(body)
        assert f'id="{view.anchor(name)}"' in body
    # nobody has to know a variable or a field's stored form
    main = "".join(page.split("<style>")[0] for page in body.split('<div class="settings">')[1:])
    # ... except to open the sources to everyone, which only the env file can do
    main = main.replace("PATCHBAY_OPEN_SOURCE_EDITING=on", "")
    # ... and to set the MCP token with sign-in off, or to see the env file win
    main = main.replace("PATCHBAY_MCP_TOKEN", "")
    # ... and to name the folder of the share, or to see the env file win
    main = main.replace("PATCHBAY_SHARE", "").replace("PATCHBAY_SNAPSHOT_DELIVER_DIR", "")
    assert "PATCHBAY_" not in main and "device:interface" not in main


@pytest.mark.parametrize("doc", [AWKWARD, {
    "patch_panels": [{"name": "p", "size": 0, "pattern": p} for p in (
        r"\[(\d+)\]", r"r(\d+) ", r"#(\d+)", r"(\d+)#", r"\#(\d+)", r"(\d+)(\d+)", r"\d(\d+)",
        r"a\-(\d+)", r"(\d+)|x", r"^PP-(\d+)$", r"(\d+) é")],
    "snapshot_keep": "0d,first", "snapshot_at": "3:05", "poll_interval": 0.5 + 1,
    "capacities": [{"port": "a:b:c", "capacity": "500M"}],
    "cables": [{"from": "a:1:2", "to": "b: 3"}]}])
def test_saving_everything_as_shown_changes_nothing(path, client, doc):
    if "poll_interval" in doc:
        doc = store.from_toml(store.to_toml(doc))
    put(path, doc)
    before = stored(path).doc
    for name in view.TABLES:
        for row in shown(client, name):
            r = save(client, name, row)
            assert r.status_code == 200 and r.json()["id"] == row["id"], (row, r.text)
    for name, single in view.SINGLES.items():
        if name in before:
            r = client.post("/settings/value", json={
                "setting": name, "id": view.value_id(name, before), "inputs": {
                    view.input_name("value", p): t
                    for p, t in single.input.fill(before[name]).items()}})
            assert r.status_code == 200, r.text
    after = stored(path).doc
    # the same time and tiers, however they were written
    assert after.pop("snapshot_at", "").zfill(5) == before.pop("snapshot_at", "").zfill(5)
    keep = view.parse_keep_spec
    assert keep(after.pop("snapshot_keep")) == keep(before.pop("snapshot_keep"))
    assert after == before


# --- adding, changing, deleting ----------------------------------------------------

def test_add_change_and_delete_a_cable(path, client):
    network(path)
    r = add(client, "cables", from__device=" core1 ", from__port="1/0/2", to__device="hyp1",
            to__port="vmnic0", note="Behind the rack")
    assert r.status_code == 200
    assert stored(path).doc == {"cables": [
        {"from": "core1:1/0/2", "to": "hyp1:vmnic0", "note": "Behind the rack"}]}
    row, = shown(client, "cables")
    assert row["id"] == r.json()["id"] and "Behind the rack" in row["row"]
    assert load_settings().links == [("core1", "1/0/2", "hyp1", "vmnic0")]
    # a far end whose port nobody knows, and a note that goes
    assert save(client, "cables", row, to__port="", note=" ").status_code == 200
    assert stored(path).doc == {"cables": [{"from": "core1:1/0/2", "to": "hyp1"}]}
    row, = shown(client, "cables")
    r = client.post("/settings/entry/delete", json={"setting": "cables", "id": row["id"]})
    assert r.status_code == 200 and stored(path).doc == {}
    assert [(h["old"], h["new"]) for h in history(path)] == [
        ("core1:1/0/2 to hyp1", ""),
        ("core1:1/0/2 to hyp1:vmnic0 (note: Behind the rack)", "core1:1/0/2 to hyp1"),
        ("", "core1:1/0/2 to hyp1:vmnic0 (note: Behind the rack)")]


@pytest.mark.parametrize("name, inputs, entry", [
    ("aliases", {"name": "ABC", "device": "core1"}, {"name": "ABC", "device": "core1"}),
    ("unmanaged_switches", {"port.device": "core1", "port.port": "1"}, {"port": "core1:1"}),
    ("components", {"component": "bmc1", "part_of": "hyp1"},
     {"component": "bmc1", "part_of": "hyp1"}),
    ("internet", {"provider": "LTE"}, {"provider": "LTE"}),
    ("capacities", {"port.device": "a", "port.port": "1", "capacity.number": "2.5",
                    "capacity.unit": "G"}, {"port": "a:1", "capacity": "2.5G"}),
    ("vlan_filters", {"port.device": "a", "port.port": "1", "vlans": "1, 10–20 30,"},
     {"port": "a:1", "vlans": [1, "10-20", 30]}),
    ("patch_panels", {"name": "Rack", "pattern.how": "text", "pattern.text": "PP.#"},
     {"name": "Rack", "size": 0, "pattern": r"PP\.(\d+)"}),
    ("patch_panels", {"name": "Rack", "size": "24", "pattern.how": "regex",
                      "pattern.text": r"r(\d+)"},
     {"name": "Rack", "size": 24, "pattern": r"r(\d+)"}),
    ("routed_order", {"network": "20"}, {"network": "20"}),
])
def test_what_each_form_saves(path, client, name, inputs, entry):
    r = client.post("/settings/entry", json={"setting": name, "inputs": inputs})
    assert r.status_code == 200, r.text
    assert stored(path).doc == {name: [entry]}


@pytest.mark.parametrize("name, inputs, errors", [
    ("cables", {}, {"from.device": "Fill this in", "to.device": "Fill this in"}),
    ("cables", {"from.device": "a", "to.port": "2"},
     {"from.port": "Enter the port", "to.device": "Enter the device"}),
    ("cables", {"from.device": "a:b", "from.port": "1", "to.device": "c"},
     {"from.device": "colon"}),
    ("cables", {"from.device": "a", "from.port": "1", "to.device": "b", "note": "\ud800"},
     {"note": "isn't valid text"}),
    ("cables", {"from.device": "a\x07", "from.port": "1", "to.device": "b" * 10_001},
     {"from.device": "control character", "to.device": "longer than"}),
    ("aliases", {"name": "a", "device": "a"}, {"device": "same device twice"}),
    ("internet", {"provider": "A", "port.device": "core1"}, {"port.port": "Enter the port"}),
    ("capacities", {"port.device": "a", "port.port": "1", "capacity.number": "fast",
                    "capacity.unit": "G"}, {"capacity.number": "Enter a number"}),
    ("capacities", {"port.device": "a", "port.port": "1", "capacity.number": "3",
                    "capacity.unit": "X"}, {"capacity.number": "Enter a number"}),
    ("vlan_filters", {"port.device": "a", "port.port": "1", "vlans": "1, 5000"},
     {"vlans": "1 to 4094"}),
    ("patch_panels", {"name": "p", "size": "-1", "pattern.how": "text", "pattern.text": "x"},
     {"size": "whole number", "pattern.text": "Put one #"}),
    ("patch_panels", {"name": "p", "pattern.how": "regex", "pattern.text": "("},
     {"pattern.text": "regular expression"}),
    ("patch_panels", {"name": "p", "pattern.how": "regex", "pattern.text": r"\d+"},
     {"pattern.text": "in parentheses"}),
])
def test_a_refused_entry_names_each_input_and_saves_nothing(path, client, name, inputs, errors):
    put(path, AWKWARD)
    before = stored(path)
    r = client.post("/settings/entry", content=json.dumps({"setting": name, "inputs": inputs}))
    detail = r.json()["detail"]
    assert r.status_code == 400 and "Nothing was saved" in detail["message"]
    assert set(detail["errors"]) == set(errors)
    for at, says in errors.items():
        assert says in detail["errors"][at]
    # each one has a place on the page, beside its input
    body = settings_text(client, name).split(f'<section class="set" id="{name}"')[1]
    for at in errors:
        assert f'data-err="{at}"' in body.split("</section>")[0]
    assert stored(path) == before


def test_one_entry_for_one_thing(path, client):
    put(path, {"capacities": [{"port": "a:1", "capacity": "1G"}, {"port": "a:2", "capacity": "1G"}],
               "cables": [{"from": "a:1", "to": "b"}]})
    before = stored(path)
    r = add(client, "capacities", port__device="a", port__port="1", capacity__number="2",
            capacity__unit="G")
    assert "already an entry for this: a:1 carries 1G" in r.json()["detail"]["errors"]["port.device"]
    second = shown(client, "capacities")[1]
    assert save(client, "capacities", second, port__port="1").status_code == 400
    assert add_cable(client, "a:1", "b").status_code == 400
    assert stored(path) == before
    # a provider with two lines is two entries
    for port in ("1", "2"):
        assert add(client, "internet", provider="A", port__device="c",
                   port__port=port).status_code == 200
    s = load_settings()
    assert s.wan_names == ("A",) and s.wan_pairing == (0, 0)


def test_a_very_long_number_doesnt_close_the_page(path, client):
    for n in ("9" * 5000, "9" * 5001):
        assert add_cable(client, f"sw{n}:1", "x").status_code == 200
    assert len(shown(client, "cables")) == 2
    r = add(client, "vlan_filters", port__device="a", port__port="1", vlans="9" * 5000)
    assert r.status_code == 400 and "4094" in r.json()["detail"]["errors"]["vlans"]


def test_history_says_what_happened_to_one_entry(path, client):
    garage, attic = ({"port": "a:1", "name": n} for n in ("garage", "attic"))
    put(path, {"unmanaged_switches": [garage, attic]})      # a file can repeat a port
    put(path, {"unmanaged_switches": [attic]})
    put(path, {"unmanaged_switches": [garage, attic]})
    put(path, {"unmanaged_switches": [garage, {**attic, "port": "a:2"}]})
    assert [(h["old"], h["new"]) for h in history(path)][:3] == [
        ("attic on a:1", "attic on a:2"), ("", "garage on a:1"), ("garage on a:1", "")]


def test_a_field_from_a_newer_release_survives_an_edit(path, client):
    put(path, {"cables": [{"from": "a:1", "to": "b"}]})
    with sqlite3.connect(path) as c:
        c.execute("UPDATE settings SET entry = ?",
                  ('{"from": "a:1", "to": "b", "color": "blue"}',))
    row, = shown(client, "cables")
    assert save(client, "cables", row, note="hi").status_code == 200
    assert json.loads(rows(path, "SELECT entry FROM settings")[0][0]) == {
        "from": "a:1", "to": "b", "color": "blue"}


# --- one value -------------------------------------------------------------------

def test_one_value_settings_save_and_go_back_to_the_default(path, client):
    for name, typed, value in (("poll_interval", "90", 90), ("snapshot_at", "03:30", "03:30"),
                               ("alert_snapshot", "on", True), ("config_keep", "0", 0),
                               ("librenms_discards", "", False),
                               ("librenms_pin_ips", "follow", "follow")):
        assert set_value(client, name, typed).status_code == 200
        assert stored(path).doc[name] == value
    assert 'value="90"' in client.get("/settings/polling").text
    assert load_settings().librenms_pin_ips == "follow"
    for name in list(stored(path).doc):
        assert set_value(client, name, None).status_code == 200
    assert stored(path).doc == {}
    assert load_settings().poll_interval == 300
    assert load_settings().librenms_pin_ips == "once"       # the default (#309)


def test_authoritative_declarations_roundtrip_and_render(path, client):
    network(path)
    put(path, {
        "aliases": [{"name": "ABC1234", "device": "core1", "authoritative": True}],
        "cables": [{"from": "core1:1/0/1", "to": "hyp1:vmnic0",
                    "authoritative": True}],
    })
    settings = load_settings()
    assert settings.authoritative_aliases == frozenset({"ABC1234"})
    assert settings.authoritative_links == frozenset({
        ("core1", "1/0/1", "hyp1", "vmnic0")})
    page = client.get("/settings/cables").text
    assert "Authoritative" in page and "I know better" in page
    assert "Same device, different name" in page
    # saving the row through the page keeps the flag
    row = shown(client, "cables")[0]
    assert save(client, "cables", row).status_code == 200
    assert stored(path).doc["cables"][0]["authoritative"] is True
    arow = shown(client, "aliases")[0]
    assert save(client, "aliases", arow).status_code == 200
    assert stored(path).doc["aliases"][0]["authoritative"] is True


def test_device_traversal_setting_roundtrip_and_render(path, client):
    network(path)
    put(path, {"device_traversal": [{"device": "core1", "pass_through": True}]})
    assert load_settings().pass_through == frozenset({"core1"})
    page = client.get("/settings/devices").text
    assert "Pass endpoints through" in page
    row = next(r for r in shown(client, "device_traversal") if "core1" in r["text"])
    assert save(client, "device_traversal", row).status_code == 200
    assert stored(path).doc["device_traversal"][0]["pass_through"] is True
    assert "pass_through" not in store.check_entry(
        "device_traversal", {"device": "core1", "pass_through": False})
    doc = store.from_toml(
        '[[device_traversal]]\ndevice = "core1"\npass_through = true\n')
    assert doc["device_traversal"][0]["pass_through"] is True
    assert store.from_toml(store.to_toml(doc)) == doc


def test_the_pin_mode_is_a_choice_of_three(path, client):
    """#309: once by default, picked from a list; anything else is refused."""
    page = client.get("/settings/polling").text
    assert '<option value="once" selected>Once</option>' in page
    assert '<option value="follow" >Follow DNS</option>' in page
    assert '<option value="off" >Off</option>' in page
    assert "The LibreNMS token, under Data sources," in page      # where it is (#618)
    r = set_value(client, "librenms_pin_ips", "on")
    assert r.status_code == 400 and "Pick one" in r.json()["detail"]["errors"]["value"]
    assert set_value(client, "librenms_pin_ips", "off").status_code == 200
    assert '<option value="off" selected>Off</option>' in client.get("/settings/polling").text


@pytest.mark.parametrize("written, mode", [("true", "once"), ("false", "off"),
                                          ('"follow"', "follow")])
def test_a_settings_file_from_307_reads_as_a_mode(written, mode):
    """A build of #307 wrote true or false: they read as once and off."""
    import tomllib

    doc = tomllib.loads(f"librenms_pin_ips = {written}\n")
    assert store.SETTINGS["librenms_pin_ips"].check(doc["librenms_pin_ips"]) == mode
    with pytest.raises(ValueError, match="once, follow, or off"):
        store.SETTINGS["librenms_pin_ips"].check("sometimes")


def test_snapshots_to_keep_reads_as_numbers(path, client):
    def keep(**t):
        return client.post("/settings/value", json={
            "setting": "snapshot_keep", "id": view.value_id("snapshot_keep", stored(path).doc),
            "inputs": {f"value.{k}": v for k, v in t.items()}})

    put(path, {})
    assert keep(daily="30", monthly="12", first="on").status_code == 200
    assert stored(path).doc["snapshot_keep"] == "30,12m,first"
    assert keep(daily="0", yearly="3").status_code == 200       # every day, not everything
    assert not load_settings().snapshot_keep.everything
    r = keep(daily="lots")
    assert r.status_code == 400 and "whole number" in r.json()["detail"]["errors"]["value.daily"]
    assert keep().status_code == 400        # nothing at all isn't "keep nothing"
    assert keep(all="on", daily="5").status_code == 200
    assert load_settings().snapshot_keep.everything


@pytest.mark.parametrize("name, typed, says", [
    ("poll_interval", "0", "from 1 to 86400"), ("poll_interval", "nan", "from 1 to 86400"),
    ("config_keep", "-1", "whole number"), ("config_keep", "1.5", "whole number"),
    ("snapshot_at", "noon", "Enter a time")])
def test_a_refused_value_says_why_and_saves_nothing(path, client, name, typed, says):
    put(path, {"poll_interval": 60})
    r = set_value(client, name, typed)
    assert r.status_code == 400 and says in r.json()["detail"]["errors"]["value"]
    assert stored(path).doc == {"poll_interval": 60}


# --- order -------------------------------------------------------------------------

def test_moving_an_entry(path, client):
    put(path, {"routed_order": [{"network": n} for n in "abc"]})
    a, b, c = (r["id"] for r in shown(client, "routed_order"))

    def swap(first, second, name="routed_order"):
        return client.post("/settings/entry/swap",
                           json={"setting": name, "first": first, "second": second}).status_code

    assert swap(b, c) == 200
    assert [e["network"] for e in stored(path).doc["routed_order"]] == ["a", "c", "b"]
    assert history(path)[0]["new"] == "a; c; b"
    assert swap(b, c) == swap(a, b) == swap(b, "gone") == 409     # no longer neighbors
    assert swap("x", "y", "cables") == 400                        # no order there
    assert [e["network"] for e in stored(path).doc["routed_order"]] == ["a", "c", "b"]


def test_a_list_without_an_order_is_sorted_by_name(path, client):
    put(path, {"cables": [{"from": f"sw1:1/0/{n}", "to": "x"} for n in (10, 9, 1)]})
    assert [r["inputs"]["from.port"] for r in shown(client, "cables")] == ["1/0/1", "1/0/9", "1/0/10"]
    assert 'data-do="up"' not in client.get("/settings/cables").text


# --- a page that's out of date -------------------------------------------------------

def test_a_stale_edit_is_refused_and_can_then_replace(path, client):
    put(path, {"cables": [{"from": "a:1", "to": "b", "note": "old"}]})
    row, = shown(client, "cables")
    put(path, {"cables": [{"from": "a:1", "to": "b", "note": "theirs"}]})
    r = save(client, "cables", row, note="mine")
    detail = r.json()["detail"]
    assert r.status_code == 409 and detail["stale"]
    assert detail["now"]["text"] == "a:1 to b (note: theirs)"
    assert client.post("/settings/entry/delete",
                       json={"setting": "cables", "id": row["id"]}).status_code == 409
    assert stored(path).doc["cables"][0]["note"] == "theirs"
    assert save(client, "cables", {**row, "id": detail["now"]["id"]}, note="mine").status_code == 200
    assert stored(path).doc["cables"][0]["note"] == "mine"


def test_a_deleted_entry_isnt_brought_back(path, client):
    put(path, {"cables": [{"from": "a:1", "to": "b"}]})
    row, = shown(client, "cables")
    put(path, {})
    r = save(client, "cables", row, note="mine")
    assert r.status_code == 409 and r.json()["detail"]["now"] is None
    assert stored(path).doc == {}


def test_other_peoples_changes_dont_get_in_the_way(path, client):
    put(path, {"cables": [{"from": "a:1", "to": "b"}, {"from": "a:2", "to": "c"}]})
    first, _ = shown(client, "cables")
    put(path, {"cables": [{"from": "a:0", "to": "new"}, {"from": "a:1", "to": "b"}]})
    assert save(client, "cables", first, note="mine").status_code == 200
    assert stored(path).doc["cables"] == [{"from": "a:0", "to": "new"},
                                          {"from": "a:1", "to": "b", "note": "mine"}]


def test_a_stale_value_is_refused(path, client):
    put(path, {"poll_interval": 60})
    was = view.value_id("poll_interval", stored(path).doc)
    put(path, {})
    r = client.post("/settings/value", json={"setting": "poll_interval", "id": was,
                                             "inputs": {"value": "90"}})
    assert r.status_code == 409
    assert r.json()["detail"]["now"]["text"] == "the default, 300 seconds"
    assert stored(path).doc == {}


# --- names -----------------------------------------------------------------------

def test_unknown_names_save_and_are_marked(path, client):
    network(path)
    for at, to in (("core1:1/0/1", "hyp1"), ("core1:99", "basement-tv"), ("ghost:1", "ABC123"),
                   ("core1:1/0/2", "tv.example.net")):
        assert add_cable(client, at, to).status_code == 200
    assert dict(zip((r["text"] for r in shown(client, "cables")), tags(client, "cables"))) == {
        "core1:1/0/1 to hyp1": [],
        "core1:99 to basement-tv": ["port not discovered", "not discovered"],
        "ghost:1 to ABC123": ["not discovered"],
        "core1:1/0/2 to tv.example.net": ["patchbay calls it tv"]}
    # a setting that needs the device's own name says so
    add(client, "capacities", port__device="ABC123", port__port="1/0/1", capacity__number="3",
        capacity__unit="G")
    assert tags(client, "capacities") == [["patchbay calls it core1"]]
    for n in ("20", "Servers", "attic"):
        add(client, "routed_order", network=n)
    assert tags(client, "routed_order") == [[], [], ["not discovered"]]
    add(client, "components", component="CORE1", part_of="hyp1")
    assert tags(client, "components") == [["patchbay calls it core1"]]
    # an alias is for a name nothing else explains, so it's no surprise there
    add(client, "aliases", name="serial-1", device="core1")
    add(client, "aliases", name="serial-2", device="core1.example.net")
    assert tags(client, "aliases") == [[], ["patchbay calls it core1"]]


def test_an_unmanaged_switch_cannot_take_a_devices_name(path, client):
    # #795: the maps don't use such a name, and nothing said why
    network(path)
    with pdb.connect(path) as c:
        pdb.upsert_device(c, name="office", source="test", role="ap", status="down")
        pdb.upsert_device(c, name="box1", source="test")       # no role
        pdb.upsert_device(c, name="desk", source="declared", role="unmanaged-switch")
        c.commit()

    def refused(r):
        assert r.status_code == 400
        return r.json()["detail"]["errors"]

    def switch(port, name):
        return add(client, "unmanaged_switches", port__device="core1", port__port=port, name=name)

    assert refused(switch("1/0/1", "office")) == {
        "name": "This is the name of another device (access point). Enter a different one."}
    assert refused(switch("1/0/1", "box1")) == {
        "name": "This is the name of another device. Enter a different one."}
    assert stored(path).doc.get("unmanaged_switches", []) == []
    # another unmanaged switch's name is fine: one switch, plugged in twice
    for port, name in (("1/0/1", "desk"), ("1/0/2", "desk"), ("1/0/10", "")):
        assert switch(port, name).status_code == 200
    row = shown(client, "unmanaged_switches")[0]
    assert refused(save(client, "unmanaged_switches", row, name="office")).keys() == {"name"}
    assert tags(client, "unmanaged_switches") == [[], [], []]


def test_an_unmanaged_switch_whose_name_is_taken_later_says_so(path, client):
    network(path)
    put(path, {"unmanaged_switches": [{"port": "core1:1/0/1", "name": "hyp1"},
                                      {"port": "core1:1/0/2", "name": "desk"}]})
    assert tags(client, "unmanaged_switches") == [["not used"], []]
    row = shown(client, "unmanaged_switches")[0]
    assert "another device (hypervisor) has this name" in row["row"]
    # its other fields can still change, and a free name clears the warning
    assert save(client, "unmanaged_switches", row, note="in the attic").status_code == 200
    row = shown(client, "unmanaged_switches")[0]
    assert save(client, "unmanaged_switches", row, name="attic").status_code == 200
    assert tags(client, "unmanaged_switches") == [[], []]


def test_a_name_without_the_domain_of_its_alias_is_known(path, client):
    network(path)
    with pdb.connect(path) as c:
        c.executemany("INSERT INTO aliases (alias, canonical) VALUES (?, ?)",
                      [("h-st.example.net", "hyp1"), ("tv.example.net", "telly")])
        c.commit()
    add_cable(client, "core1:1/0/1", "h-st")
    add_cable(client, "core1:1/0/2", "tv")      # telly is no host of its own
    assert tags(client, "cables") == [[], []]


def test_a_provider_that_isnt_on_the_map_says_so(path, client):
    put(path, {"internet": [{"provider": "A"}]})
    assert tags(client, "internet") == [[]]         # the map attaches it to the firewall
    put(path, {"internet": [{"provider": "A", "port": "x:1"}, {"provider": "B"}]})
    assert tags(client, "internet")[1] == ["not on the map"]


def test_the_pickers_offer_what_patchbay_knows(path, client):
    network(path)
    known = json.loads(client.get("/settings/cables").text.split('id="known">')[1].split("</script>")[0])
    assert [d["v"] for d in known["devices"]] == ["core1", "fw1", "hyp1", "tv"]
    assert known["networks"] == [{"v": "20", "d": "servers", "vlan": True}]
    d = client.get("/settings/device", params={"name": "ABC123"}).json()
    assert d["name"] == "core1" and [p["v"] for p in d["ports"]] == ["1/0/1", "1/0/2", "1/0/10"]
    assert "Vlan20" in d["all_ports"]           # known, though no cable ends there
    for name in ("", "ghost"):
        assert client.get("/settings/device", params={"name": name}).json() == {
            "name": None, "host": False, "ports": [], "all_ports": []}


def test_names_from_the_network_are_text(path, client):
    with pdb.connect(path) as c:
        pdb.init(c)
        did = pdb.upsert_device(c, name=HOSTILE, source="test", role="switch", model=HOSTILE)
        pdb.upsert_interface(c, device_id=did, name=HOSTILE, description=HOSTILE)
        c.execute("INSERT INTO vlans (vid, name, source) VALUES (20, ?, 'test')", (HOSTILE,))
        pdb.set_state(c, "declaration_conflicts", json.dumps([HOSTILE]))
        c.commit()
    put(path, {"cables": [{"from": f"{HOSTILE}:{HOSTILE}", "to": HOSTILE, "note": HOSTILE}],
               "aliases": [{"name": HOSTILE, "device": "x"}],
               "patch_panels": [{"name": HOSTILE, "size": 1, "pattern": "(a)" + re.escape(HOSTILE)}],
               "routed_order": [{"network": HOSTILE}, {"network": "20"}]}, who=HOSTILE)
    body = settings_text(client)
    assert "<img" not in body.split("</nav>", 1)[1] and body.count("onerror") >= 5
    row, = shown(client, "cables")
    assert row["inputs"]["note"] == HOSTILE
    known = json.loads(body.split('id="known">')[1].split("</script>")[0])
    assert known["devices"][0]["v"] == HOSTILE
    # the page's script builds its lists from text, never from markup
    for name in ("settings.html", "_settings_script.html", "_settings_nav_script.html",
                 "_settings_frame.html", "settings_section.html", "settings_search.html"):
        source = (ROOT / "src/patchbay/templates" / name).read_text(encoding="utf-8")
        for markup in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write",
                       "| safe"):
            assert markup not in source, name


# --- protections -----------------------------------------------------------------

POSTS = ("/settings/entry", "/settings/entry/delete", "/settings/entry/swap", "/settings/value",
         "/settings/dismiss", "/settings/import")
SOURCE_POSTS = ("/settings/source", "/settings/source/delete", "/settings/source/test")


@pytest.mark.parametrize("url", POSTS)
@pytest.mark.parametrize("body", [
    "", "{", "[]", "null", "7", '"x"', "{}", "[" * 100_000, '{"setting": "LIBRENMS_TOKEN"}',
    '{"setting": ["cables"]}', '{"setting": "cables"}', '{"setting": "cables", "inputs": []}',
    '{"setting": "cables", "inputs": {"from.device": 5}}', '{"setting": "cables", "id": {}}',
    '{"setting": "poll_interval", "inputs": {"value": {}}}', '{"line": 5}', '{"picks": [5]}'])
def test_a_request_the_page_doesnt_send_changes_nothing(path, client, url, body):
    put(path, {"cables": [{"from": "a:1", "to": "b"}]})
    before = stored(path)
    r = client.post(url, content=body)
    assert r.status_code in (400, 409) and r.json()["detail"]
    assert stored(path) == before


def test_every_route_keeps_the_gates(path, clean_env):
    import patchbay.web as web

    put(path, {"cables": [{"from": "a:1", "to": "b"}]})
    cable = {"setting": "cables", "inputs": {"from.device": "a", "from.port": "2",
                                             "to.device": "c"}}
    clean_env.setenv("PATCHBAY_ALLOWED_HOSTS", "patchbay.example.net")
    at = TestClient(web.app, base_url="http://patchbay.example.net", follow_redirects=False)
    for url in POSTS + SOURCE_POSTS:
        assert at.post(url, json=cable,
                       headers={"Origin": "https://evil.example.com"}).status_code == 403
        assert TestClient(web.app, base_url="http://rebound.example.com").post(
            url, json=cable).status_code == 400
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD", "test-password")
    for url in POSTS + SOURCE_POSTS:
        assert at.post(url, json=cable).status_code == 401
    for url in ("/settings", "/settings/device?name=a", "/settings/search?q=a", "/settings/export/settings.toml",
                *(f"/settings/{s.slug}" for s in settings_nav.SECTIONS)):
        assert at.get(url).status_code in (302, 303, 307)
    assert len(stored(path).doc["cables"]) == 1


def test_opening_the_page_writes_nothing(path, client, clean_env):
    with pdb.connect(path) as c:
        pdb.init(c)
    clean_env.setenv("PATCHBAY_LINKS", "a:1=b,nope")
    body = settings_text(client)
    assert "a:1 to b" in body and "nope" in body       # what the first start will import
    assert not stored(path).seeded


# --- refresh ---------------------------------------------------------------------

def test_the_open_editor_is_outside_what_a_refresh_replaces(client):
    """The page swaps its [data-live] regions by id after a save, and holds
    the timed reload while an edit is open."""
    body = settings_text(client)
    slots, open_divs = [], []

    class Page(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag == "div":
                open_divs.append(dict(attrs))
                if dict(attrs).get("class") == "slot":
                    slots.append(any("data-live" in d for d in open_divs))

        def handle_endtag(self, tag):
            if tag == "div":
                open_divs.pop()

    Page().feed(body)
    assert slots == [False] * len(view.TABLES) and not open_divs
    assert "window.patchbayHold = " in body


def test_the_port_picker_marks_a_port_not_seen(path, client):
    network(path)
    with pdb.connect(path) as c:
        c.execute("UPDATE interfaces SET last_seen = 0 WHERE name = '1/0/2'")
        c.commit()
    ports = {p["v"]: p["d"] for p in client.get(
        "/settings/device", params={"name": "core1"}).json()["ports"]}
    assert ports["1/0/2"].split(" · ")[0] == "not seen"
    assert "not seen" not in ports["1/0/1"]


# --- VLAN filters against the config (#614) ----------------------------------------

def vlan_marks(client):
    return {(r["inputs"]["port.device"], r["inputs"]["port.port"]): (
        (m[1], html.unescape(m[2])) if (m := re.search(
            r'<span class="mark (\w+)">([^<]*)<', r["row"])) else None)
        for r in shown(client, "vlan_filters")}


def test_vlan_filter_rows_say_how_they_compare_to_the_config(path, client):
    network(path)
    with pdb.connect(path) as c:
        for dev, port, vid, tagged, src in (
                ("core1", "1/0/1", 1, 0, "oxidized"), ("core1", "1/0/1", 24, 1, "oxidized"),
                ("core1", "1/0/1", 30, 1, "oxidized"), ("core1", "1/0/1", 31, 1, "oxidized"),
                ("core1", "1/0/1", 32, 1, "oxidized"), ("core1", "1/0/1", 73, 1, "oxidized"),
                ("core1", "1/0/2", 1, 0, "oxidized"), ("core1", "1/0/2", 24, 1, "oxidized"),
                ("core1", "1/0/10", 9, 0, "vsphere"),
                ("fw1", "igb1", 20, 0, "opnsense"),
                # in the config, but not among the device's interfaces
                ("core1", "ethernet1/1/1", 5, 1, "oxidized"),
                ("core1", "ethernet1/1/2", 5, 1, "oxidized")):
            c.execute("INSERT INTO port_vlans VALUES (?, ?, ?, ?, ?)",
                      (dev, port, vid, tagged, src))
        c.commit()
    for at, vlans in (("core1:1/0/1", "1, 24, 30-32, 73"),    # same, tagged or not
                      ("core1:1/0/2", "1, 25"),               # differs
                      ("ABC123:1/0/1", "1, 24, 30, 31, 32, 73"),  # alias
                      ("CORE1:1/0/2", "1, 24"),               # other case, same
                      ("core1:1/0/10", "5"),                  # vsphere only
                      ("fw1:igb1", "20"),                     # firewall
                      ("core1:ethernet1/1/1", "5"),           # not in interfaces
                      ("core1:ethernet1/1/2", "6"),
                      ("core1:99", "5"),                      # unknown port: tag only
                      ("ghost:1", "5")):                      # unknown device
        device, port = at.split(":", 1)
        assert add(client, "vlan_filters", port__device=device, port__port=port,
                   vlans=vlans).status_code == 200
    same = ("same", "Same as the switch's config: you can delete this row")
    assert vlan_marks(client) == {
        ("core1", "1/0/1"): same, ("ABC123", "1/0/1"): same, ("CORE1", "1/0/2"): same,
        ("core1", "1/0/2"): ("differs", "Differs from the switch's config (config: 1, 24)"),
        ("core1", "1/0/10"): None, ("fw1", "igb1"): same,
        ("core1", "ethernet1/1/1"): same,
        ("core1", "ethernet1/1/2"): ("differs", "Differs from the switch's config (config: 5)"),
        ("core1", "99"): None, ("ghost", "1"): None}
    assert tags(client, "vlan_filters").count(["not discovered"]) == 1


def test_vlan_text_joins_runs():
    assert view.vlan_text({73, 1, 24, 30, 31, 32, 40, 41}) == "1, 24, 30-32, 40, 41, 73"
    assert view.vlan_text(set()) == ""


def test_vlan_filter_help_says_when_to_add_a_row():
    t = view.TABLES["vlan_filters"].help
    assert "no backup" in t and "wins over the config" in t
    assert "can't read which VLANs a trunk allows" not in t
