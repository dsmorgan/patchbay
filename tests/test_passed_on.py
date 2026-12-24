"""Neighbors that a switch passes on (#678): where LLDP names a switch on a
port, a neighbor heard there only over CDP is behind it, unless patchbay has
that device. Every name and address is invented."""

import pytest

from patchbay import db, neighbors, passed_on
from patchbay.config import load_settings
from patchbay.normalize import EVIDENCE_TTL, normalize
from tests.test_devices import engine, signed_in  # noqa: F401

UP = "1/3/1"            # sw2's uplink, to core1's 1/0/14
CORE = ("core1", "1/0/14", "lldp")
TWIN = ("5xy1234567890", "0/14", "cdp")
HOST = ("host1.example.net", "vmnic0", "cdp")


@pytest.fixture()
def net(conn):
    device(conn, "sw2", "switch", (UP, "1/1/5"))
    return conn


def device(conn, name, role=None, ports=("p1",), source="librenms"):
    did = db.upsert_device(conn, name=name, source=source, role=role, status="up")
    for p in ports:
        db.upsert_interface(conn, device_id=did, name=p, oper_status="up", admin_status="up")


def hear(conn, port, *heard, on="sw2"):
    """What a LibreNMS poll stores: a cable and a report for each neighbor."""
    for name, far, _ in heard:
        db.upsert_link(conn, a_device=on, a_interface=port, b_device=name, b_interface=far,
                       source="lldp")
    passed_on.save(conn, [(on, port, *h) for h in heard])


def cables(conn, device="sw2", port=UP):
    """The devices that `port` is cabled to."""
    out = set()
    for r in conn.execute("SELECT * FROM links WHERE source = 'lldp'"):
        a, b = (r["a_device"], r["a_interface"]), (r["b_device"], r["b_interface"])
        out |= {far[0] for near, far in ((a, b), (b, a)) if near == (device, port)}
    return out


def listed(conn):
    return {i["name"]: i for i in neighbors.suggestions(conn)["shown"]}


# --- neighbors that patchbay doesn't have ---------------------------------------------

def test_a_passed_on_host_and_a_second_name(net):
    # the host is also plugged into sw2, by its other network card
    hear(net, UP, CORE, TWIN, HOST)
    hear(net, "1/1/5", ("host1.example.net", "vmnic1", "cdp"))
    db.save_raw(net, source="librenms", endpoint="resources/links", payload=[
        {"remote_hostname": n, "protocol": p} for n, _, p in (CORE, TWIN, HOST)])
    for _ in range(2):      # the answer is the same at every pass
        normalize(net)
        assert cables(net) == {"core1", "5xy1234567890"}
        assert cables(net, port="1/1/5") == {"host1.example.net"}
    got = listed(net)
    assert got["core1"]["same"] == ["5xy1234567890"]
    assert got["5xy1234567890"]["same"] == ["core1"]
    assert got["host1.example.net"]["same"] == []
    assert got["host1.example.net"]["seen"] == [
        {"device": "sw2", "port": "1/1/5"}, {"device": "sw2", "port": UP, "behind": "core1"}]


def test_a_host_heard_only_through_a_switch_is_listed_with_no_cable(net):
    hear(net, UP, ("core1", "Port 14", "lldp"), HOST)
    normalize(net)
    host = listed(net)["host1.example.net"]
    assert host["seen"] == [{"device": "sw2", "port": UP, "behind": "core1"}]
    assert host["cables"] == []


@pytest.mark.parametrize("heard", [
    # CDP only: nothing says which one is direct
    [("core1", "1/0/14", "cdp"), HOST],
    # several over LLDP: something passes even that on
    [CORE, ("sw7", "1/0/9", "lldp"), HOST],
    # a phone, with a PC behind it
    [("SEP02005E990008", "Port 1", "cdp"), ("pc1", "eth0", "lldp")],
    [("SEP02005E990008", "Port 1", "lldp"), ("pc1", "eth0", "cdp")],
    # a host whose guest speaks LLDP
    [("guest1", "ens192", "lldp"), HOST],
    # no protocol given
    [("core1", "1/0/14", None), HOST], [CORE, ("host1", "vmnic0", None)]])
def test_the_cables_stay(net, heard):
    hear(net, UP, *heard)
    normalize(net)
    assert cables(net) == {h[0] for h in heard}
    assert not passed_on.behind(net)


def test_a_settings_cable_to_the_cdp_neighbor_is_believed(net):
    hear(net, UP, CORE, HOST)
    normalize(net, declared_links=[("sw2", UP, "host1.example.net", "vmnic0")])
    assert cables(net) == {"core1", "host1.example.net"}


def test_a_phone_behind_a_switch_is_not_a_second_name_of_it(net):
    # both say "Port 1", the switch of its uplink
    hear(net, UP, ("core1", "Port 1", "lldp"), ("SEP02005E990008", "Port 1", "cdp"))
    normalize(net)
    assert cables(net) == {"core1"}


def test_the_page_says_behind_which_device(engine, signed_in):
    from tests.test_devices import V2C, form_credential
    form_credential(signed_in, V2C)
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        device(c, "sw2", "switch")
        hear(c, UP, CORE, ("host1", "vmnic0", "cdp"))
        normalize(c)
        c.commit()
    assert signed_in.get("/settings/devices").text.count("(behind core1)") == 1


MID = ("mid1.example.net", "gigabitEthernet 1/0/1", "lldp")
EDGE = ("edge1", "Gi0/1", "cdp")        # plugged into mid1


def test_a_neighbor_stays_listed_once_the_switch_before_it_is_monitored(net):
    # their ports look alike, so edge1 can also be a second name of mid1 (#696)
    hear(net, UP, MID, EDGE)
    normalize(net)
    assert cables(net) == {"mid1.example.net", "edge1"}
    assert "second_of" not in listed(net)["edge1"]
    device(net, "mid1", "switch", ("gigabitEthernet 1/0/1",))
    for _ in range(2):
        hear(net, UP, ("mid1", *MID[1:]), EDGE)
        normalize(net)
        assert cables(net) == {"mid1"}
        assert set(got := listed(net)) == {"edge1"}
        assert got["edge1"]["seen"] == [{"device": "sw2", "port": UP, "behind": "mid1"}]
        assert (got["edge1"]["second_of"], got["edge1"]["cables"]) == ("mid1", [])


def test_a_cable_that_the_flood_guard_keeps_is_not_also_behind(net):
    # mid1 is reported, but its cable is gone
    device(net, "mid1", "switch", ("gigabitEthernet 1/0/1",))
    hear(net, UP, ("mid1", *MID[1:]), EDGE)
    net.execute("DELETE FROM links WHERE 'mid1' IN (a_device, b_device)")
    normalize(net)
    assert cables(net) == {"edge1"}
    assert listed(net)["edge1"]["seen"] == [{"device": "sw2", "port": UP}]


def test_a_neighbor_with_another_port_is_no_second_name(net):
    device(net, "mid1", "switch", ("gigabitEthernet 1/0/1",))
    hear(net, UP, ("mid1", *MID[1:]), ("edge1", "Gi0/7", "cdp"))
    normalize(net)
    assert "second_of" not in listed(net)["edge1"]


@pytest.mark.parametrize("edge_port", ["Gi0/1", "Gi0/7"])
def test_a_neighbor_with_a_settings_cable_stays_listed_too(net, edge_port):
    # the monitored switch on the port wins over the Settings cable
    said = [("sw2", UP, "edge1", edge_port)]
    device(net, "mid1", "switch", ("gigabitEthernet 1/0/1",))
    for _ in range(2):
        hear(net, UP, ("mid1", *MID[1:]), ("edge1", edge_port, "cdp"))
        normalize(net, declared_links=said)
        assert {r[4] for r in links(net)} == {"lldp"} and cables(net) == {"mid1"}
        assert listed(net)["edge1"]["seen"] == [{"device": "sw2", "port": UP, "behind": "mid1"}]


@pytest.mark.parametrize("mid_port,others,platform,marked", [
    ("1/0/1", [("edge1", "?")], "", {"edge1"}),
    ("?", [("edge1", "Gi0/1")], "", {"edge1"}),
    # two can be the switch: nothing says which
    ("1/0/1", [("edge1", "Gi0/1"), ("edge2", "0/1")], "", set()),
    ("1/0/1", [("edge1", "Gi0/1"), ("edge2", "?")], "", set()),
    # the other can't be
    ("1/0/1", [("edge1", "Gi0/1"), ("edge2", "Gi0/7")], "", {"edge1"}),
    ("1/0/1", [("edge1", "Gi0/1"), ("SEP02005E990008", "Port 1")], "", {"edge1"}),
    # neither port says anything
    ("?", [("edge1", "?")], "", set()), ("Port 1", [("edge1", "Port 1")], "", set()),
    ("1/0/1", [("edge1", "?")], "VMware ESXi", set()),
    ("1/0/1", [("edge1", "?")], "Example IP Phone", set())])
def test_which_neighbor_may_be_the_switch_itself(net, mid_port, others, platform, marked):
    device(net, "mid1", "switch", ("1/0/1",))
    hear(net, UP, ("mid1", mid_port, "lldp"), *((*o, "cdp") for o in others))
    db.save_raw(net, source="librenms", endpoint="resources/links", payload=[
        {"remote_hostname": "edge1", "remote_platform": platform, "protocol": "cdp"}])
    normalize(net)
    got = listed(net)
    assert {i["name"] for i in got.values() if i["seen"][0]["behind"] == "mid1"} == {
        neighbors.name_key(o[0]) for o in others}
    assert {n for n, i in got.items() if i.get("second_of")} == marked


def test_a_neighbor_with_its_own_cable_is_not_the_switch_itself(net):
    device(net, "mid1", "switch", ("gigabitEthernet 1/0/1",))
    hear(net, UP, ("mid1", *MID[1:]), EDGE)
    hear(net, "1/1/5", ("edge1", "Gi0/2", "lldp"))
    normalize(net)
    edge = listed(net)["edge1"]
    assert {"device": "sw2", "port": UP, "behind": "mid1"} in edge["seen"]
    assert [c["port"] for c in edge["cables"]] == ["1/1/5"]
    assert not edge.get("second_of")


def test_the_page_says_that_it_may_be_the_switch_itself(engine, signed_in):
    from tests.test_devices import V2C, form_credential
    form_credential(signed_in, V2C)
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        device(c, "sw2", "switch")
        device(c, "mid1", "switch")
        hear(c, UP, ("mid1", *MID[1:]), EDGE)
        normalize(c)
        c.commit()
    page = signed_in.get("/settings/devices").text
    assert "(behind mid1)" in page
    assert "May be mid1 itself under another name: your switch hears both" in page
    assert "None: every neighbor" not in page


# --- devices that patchbay has: the flood guard and the other sources decide ------------------

def links(conn):
    return {(r["a_device"], r["a_interface"], r["b_device"], r["b_interface"], r["source"])
            for r in conn.execute("SELECT * FROM links")}


def known(conn):
    return {tuple(r)[:4] for r in conn.execute("SELECT * FROM known_cables")}


def test_a_monitored_host_loses_the_false_cable_once_the_switch_is_monitored(net):
    device(net, "host1", "hypervisor", ("vmnic0",))
    hear(net, UP, CORE, HOST)
    normalize(net)
    assert cables(net) == {"core1", "host1"}
    device(net, "core1", "switch", ("1/0/14", "1/0/20"))
    hear(net, UP, CORE, HOST)
    normalize(net)
    assert cables(net) == {"core1"}


@pytest.mark.parametrize("edge_port", ["Gi0/1", "Gi0/7"])
def test_an_unmonitored_neighbor_changes_no_cable_between_monitored_devices(net, edge_port):
    # sw3 is behind mid1 too, with a port like mid1's: the flood guard weighs it, as ever
    def poll(*more):
        for name, role, port in (("mid1", "switch", "gigabitEthernet 1/0/1"),
                                 ("sw3", "switch", "Gi0/1"), ("host1", "hypervisor", "vmnic0")):
            device(net, name, role, (port,))
        hear(net, UP, ("mid1", *MID[1:]), ("sw3", "Gi0/1", "cdp"), ("host1", "vmnic0", "cdp"),
             *more)
        normalize(net)
        return links(net), known(net)
    want = {("mid1", "gigabitEthernet 1/0/1", "sw2", UP), ("sw2", UP, "sw3", "Gi0/1")}
    assert poll() == ({(*c, "lldp") for c in want}, want)
    assert poll(("edge1", edge_port, "cdp")) == ({(*c, "lldp") for c in want}, want)


def test_access_points_on_a_switch_that_only_unifi_reports_keep_their_cables(net):
    # core1 passes their CDP on to sw2, and LibreNMS doesn't have core1
    ports = [f"Port {n}" for n in range(1, 6)]
    for _ in range(3):
        device(net, "core1", "switch", ("Port 14", *ports), source="unifi")
        for n, port in enumerate(ports):
            device(net, f"ap{n}", "ap", ("eth0",), source="unifi")
            db.upsert_link(net, a_device=f"ap{n}", a_interface="eth0", b_device="core1",
                           b_interface=port, source="unifi")
        hear(net, UP, ("core1", "Port 14", "lldp"),
             *((f"ap{n}", "eth0", "cdp") for n in range(5)))
        normalize(net)
    real = {(f"ap{n}", "eth0", "core1", port) for n, port in enumerate(ports)}
    assert links(net) == {(*c, "unifi") for c in real} | {
        ("core1", "Port 14", "sw2", UP, "lldp")}
    assert known(net) == real | {("core1", "Port 14", "sw2", UP)}


def test_behind_an_unmanaged_switch_that_passes_lldp_on_only_the_switch_is_cabled(net):
    # sw2, core1, and the others are all plugged into it
    others = [("host1", "vmnic0", "lldp"), ("ap1", "eth0", "lldp"), ("fw1", "ix0", "cdp")]
    for _ in range(3):
        device(net, "core1", "switch", ("1/0/14",))
        for (name, port, _), role in zip(others, ("hypervisor", "ap", "firewall")):
            device(net, name, role, (port,))
        hear(net, UP, CORE, *others)
        hear(net, "1/0/14", ("sw2", UP, "lldp"), *others, on="core1")
        normalize(net)
    assert links(net) == {("core1", "1/0/14", "sw2", UP, "lldp")}
    assert known(net) == {("core1", "1/0/14", "sw2", UP)}


# --- reading and storing ---------------------------------------------------------------------

@pytest.fixture()
def clock(monkeypatch):
    class Clock:
        t = 1_800_000_000.0
    monkeypatch.setattr(db, "now", lambda: Clock.t)
    return Clock


def test_a_neighbor_isnt_direct_again_after_one_missed_lldp_report(net, clock):
    hear(net, UP, CORE, HOST)
    normalize(net)
    clock.t += 300
    hear(net, UP, HOST)
    normalize(net)
    assert cables(net) == {"core1"}
    # the switch really left: the port has only CDP now
    clock.t += EVIDENCE_TTL
    hear(net, UP, HOST)
    normalize(net)
    assert cables(net) == {"host1.example.net"}


def test_a_renamed_device_is_followed(net):
    device(net, "core1", "switch", ("1/0/14",))
    for _ in range(2):
        hear(net, UP, ("Core1.example.net", "1/0/14", "lldp"), ("5XY123", "0/14", "cdp"), HOST)
        normalize(net, seed_aliases={"5XY123": "core1"})
        assert {(r["neighbor"], r["via"]) for r in net.execute("SELECT * FROM neighbor_reports")
                } == {("core1", None), ("host1.example.net", "core1")}
        assert cables(net) == {"core1"}


@pytest.mark.parametrize("text,want", [
    ("LLDP", "lldp"), ("cdp", "cdp"), ("fdp", "cdp"), ("isdp", "cdp"), ("", ""), (None, "")])
def test_protocols(text, want):
    assert passed_on.protocol(text) == want


def test_a_retired_device_takes_its_reports_with_it(net):
    hear(net, UP, CORE, HOST)
    passed_on.forget(net, "core1")
    assert [r["neighbor"] for r in net.execute("SELECT * FROM neighbor_reports")] == [HOST[0]]
