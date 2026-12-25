"""The db helpers that a collector replaces its rows with (#643)."""
from __future__ import annotations

import contextlib
import json
import sqlite3

import pytest

from patchbay import attention, db, release, settings_store, source_kinds
from patchbay import normalize as nm
from patchbay.config import load_settings

MAC = "02:00:00:00:00:01"
# helper -> (table, two rows, what a third source's own row looks like)
REPLACERS = {
    "save_vlans": ("vlans", [(10, "a"), (20, None)], [(30, "c")]),
    "save_device_vlans": ("device_vlans", [("sw1", 10), ("sw2", 10)], [("sw3", 10)]),
    "save_port_vlans": ("port_vlans", [("sw1", "p1", 10), ("sw2", "p1", 10, True)],
                        [("sw3", "p1", 10)]),
    "save_port_roles": ("port_roles", [("sw1", "p1", "routed"), ("sw2", "p1", "routed", "x")],
                        [("sw3", "p1", "routed")]),
    "save_adapter_vlans": ("vnic_vlans", [(MAC, 10, "pg"), ("02:00:00:00:00:02", 4095)],
                           [("02:00:00:00:00:03", 10)]),
    "save_mac_table": ("fdb", [{"device": "sw1", "interface": "p1", "mac": MAC},
                               {"device": "sw2", "interface": "p1", "mac": MAC, "vlan": 10}],
                       [{"device": "sw3", "interface": "p1", "mac": MAC}]),
    "save_gateways": ("gateways", [{"name": "A", "status": "online"}, {"name": "B"}],
                      [{"name": "C"}]),
    "save_routes": ("routes", [{"device": "sw1", "destination": "192.0.2.0/24"},
                               {"device": "sw2", "destination": "default", "proto": "ipv4"}],
                    [{"device": "sw3", "destination": "192.0.2.0/24"}]),
    "save_subnets": ("subnets", [{"cidr": "192.0.2.0/24", "vlan": 10}, {"cidr": "198.51.100.0/24"}],
                     [{"cidr": "203.0.113.0/24"}]),
    "save_ipam_addresses": ("ipam_addresses", [{"ip": "192.0.2.1", "hostname": "a"},
                                               {"ip": "192.0.2.2", "state": "used"}],
                            [{"ip": "192.0.2.3"}]),
    "save_passthroughs": ("passthroughs", [("a", "e", "b", "e"), ("c", "e", "d", "e")],
                          [("e", "e", "f", "e")]),
}
EACH = pytest.mark.parametrize("helper", REPLACERS)


def rows(conn, table, source=None):
    where, args = (" WHERE source = ?", (source,)) if source else ("", ())
    return sorted(repr([v for v in tuple(r) if not isinstance(v, float)])
                  for r in conn.execute(f"SELECT * FROM {table}{where}", args))


@EACH
def test_the_rows_are_replaced_and_others_stay(conn, helper):
    table, mine, theirs = REPLACERS[helper]
    save = getattr(db, helper)
    save(conn, source="other", rows=theirs)
    other = rows(conn, table, "other")
    assert len(other) == 1
    save(conn, source="mine", rows=mine)
    both = rows(conn, table, "mine")
    assert len(both) == 2
    save(conn, source="mine", rows=None)            # didn't answer
    assert rows(conn, table, "mine") == both
    save(conn, source="mine", rows=(r for r in mine))    # a generator works
    assert rows(conn, table, "mine") == both
    save(conn, source="mine", rows=mine[:1])
    assert len(rows(conn, table, "mine")) == 1
    save(conn, source="mine", rows=[])              # answered: none
    assert rows(conn, table, "mine") == []
    assert rows(conn, table, "other") == other


@EACH
def test_a_bad_row_changes_nothing(conn, helper):
    table, mine, _ = REPLACERS[helper]
    save = getattr(db, helper)
    save(conn, source="mine", rows=mine)
    before = rows(conn, table)

    def broken():
        yield mine[0]
        raise RuntimeError("the read failed halfway")

    bad = [("x",), None, "abc", 5, {"nonsense": 1}]
    for given, error in [("text", TypeError), ({"a": 1}, TypeError), (5, TypeError),
                         (broken(), RuntimeError),
                         *(([*mine, b], (TypeError, ValueError)) for b in bad)]:
        with pytest.raises(error):
            save(conn, source="mine", rows=given)
        assert rows(conn, table) == before
    with pytest.raises(TypeError):
        save(conn, "mine", mine)                    # keyword-only


@pytest.mark.parametrize("helper", ["save_device_vlans", "save_port_vlans", "save_port_roles",
                                    "save_mac_table", "save_routes"])
def test_an_unread_device_keeps_its_rows(conn, helper):
    table, mine, _ = REPLACERS[helper]
    save = getattr(db, helper)
    db.upsert_device(conn, name="sw2.example.net", source="mine", role="switch")
    first = [({**r, "device": r["device"] + ".example.net"} if isinstance(r, dict)
              else (r[0] + ".example.net", *r[1:])) for r in mine]
    for r in first:
        db.upsert_device(conn, name=r["device"] if isinstance(r, dict) else r[0],
                         source="mine", role="switch")
    save(conn, source="mine", rows=first)
    nm.normalize(conn)          # renames the rows to sw1 and sw2
    save(conn, source="mine", rows=[], unread=["sw2.example.net"])
    assert [r[0] for r in conn.execute(f"SELECT device FROM {table}")] == ["sw2"]
    with pytest.raises(TypeError):
        save(conn, source="mine", rows=[], unread="sw2")


@pytest.mark.parametrize("helper", ["save_device_vlans", "save_port_vlans", "save_port_roles",
                                    "save_adapter_vlans", "save_gateways", "save_routes",
                                    "save_ipam_addresses"])
def test_the_first_source_keeps_a_shared_row_until_it_drops_it(conn, helper):
    table, mine, _ = REPLACERS[helper]
    save, shared = getattr(db, helper), mine[:1]
    save(conn, source="first", rows=shared)
    save(conn, source="second", rows=shared)
    assert len(rows(conn, table, "first")) == 1 and not rows(conn, table, "second")
    save(conn, source="second", rows=[])            # nor does it delete it
    assert len(rows(conn, table, "first")) == 1
    save(conn, source="first", rows=[])
    save(conn, source="second", rows=shared)
    assert len(rows(conn, table, "second")) == 1


def poll_landed(conn, *names):
    """These plugins polled, and the last poll had only them."""
    class P:
        kind = source_kinds.IPAM
    for n in names:
        p = P()
        p.name = n
        source_kinds.record(conn, n, p)
    db.save_configured_sources(conn, list(names))


@pytest.mark.parametrize("helper", ["save_port_vlans", "save_gateways", "save_ipam_addresses"])
def test_a_removed_sources_row_goes_to_the_next_one(conn, helper):
    table, mine, _ = REPLACERS[helper]
    save = getattr(db, helper)
    poll_landed(conn, "first", "second")
    save(conn, source="first", rows=mine[:1])
    db.save_configured_sources(conn, ["second"])
    save(conn, source="second", rows=mine[:1])
    assert len(rows(conn, table)) == len(rows(conn, table, "second")) == 1


def test_a_vlan_that_something_has_stays(conn):
    db.save_vlans(conn, source="mine", rows=[(10, "a"), (20, "b")])
    db.save_port_vlans(conn, source="other", rows=[("sw1", "p1", 10)])
    db.save_vlans(conn, source="mine", rows=[])
    assert [r[0] for r in conn.execute("SELECT vid FROM vlans")] == [10]


def test_whose_vlan_name_wins(conn):
    def name():
        return conn.execute("SELECT name FROM vlans WHERE vid = 10").fetchone()[0]
    poll_landed(conn, "ipam-a", "ipam-b")
    db.save_vlans(conn, source="sw", rows=[(10, None)])
    db.save_vlans(conn, source="fw", rows=[(10, "fills")])
    db.save_vlans(conn, source="sw", rows=[(10, "too late")])
    assert name() == "fills"
    db.save_vlans(conn, source="ipam-a", rows=[(10, "documented")])
    assert name() == "documented"
    db.save_vlans(conn, source="ipam-b", rows=[(10, "another"), (20, "b's own")])
    db.save_vlans(conn, source="ipam-a", rows=[(20, "not a's")])
    assert conn.execute("SELECT name FROM vlans WHERE vid = 20").fetchone()[0] == "b's own"


def test_a_name_from_before_the_holders_were_kept_stays(conn):
    """0.49.0 stored no holder: whoever found the VLAN then has its name."""
    poll_landed(conn, "ipam-a", "ipam-b")
    db.save_vlans(conn, source="ipam-a", rows=[(10, "documented")])
    conn.execute("DELETE FROM app_state WHERE key = ?", (db.VLAN_NAMES,))
    db.save_vlans(conn, source="ipam-b", rows=[(10, "another")])
    assert conn.execute("SELECT name FROM vlans").fetchone()[0] == "documented"


@pytest.mark.parametrize("order", [("ipam-a", "opnsense"), ("opnsense", "ipam-a")])
def test_an_address_manager_owns_a_network_whichever_came_first(conn, order):
    poll_landed(conn, "ipam-a")
    db.save_configured_sources(conn, ["ipam-a", "opnsense"])
    said = {"ipam-a": {"description": "lab"}, "opnsense": {"description": "OPT1", "vlan": 7}}
    for source in (*order, *order):
        db.save_subnets(conn, source=source, rows=[{"cidr": "192.0.2.0/24", **said[source]}])
    assert [tuple(r) for r in conn.execute("SELECT source, vlan, description FROM subnets")] == [
        ("ipam-a", 7, "lab")]


def test_a_networks_stronger_source_owns_it(conn):
    db.save_configured_sources(conn, ["librenms", "opnsense"])
    db.save_subnets(conn, source="librenms", rows=[{"cidr": "192.0.2.0/24"}])
    db.save_subnets(conn, source="opnsense", rows=[
        {"cidr": "192.0.2.0/24", "vlan": 10, "description": "lab"}])
    assert tuple(conn.execute("SELECT source, vlan, description FROM subnets").fetchone()) == (
        "librenms", 10, "lab")
    db.save_subnets(conn, source="opnsense", rows=[])
    assert conn.execute("SELECT COUNT(*) FROM subnets").fetchone()[0] == 1


def test_tunnels_are_replaced_by_type_and_device(conn):
    def save(rows, source="fw", device="fw1", type_="ipsec"):
        db.save_tunnels(conn, device=device, source=source, type_=type_, rows=rows)
    save([{"name": "a"}, {"name": "b"}])
    save([{"name": "a"}], type_="wireguard")
    save(None)
    save([{"name": "a", "status": "up"}], source="other")       # another source's tunnel
    assert conn.execute("SELECT status FROM tunnels WHERE type = 'ipsec' AND name = 'a'"
                        ).fetchone()[0] is None
    with pytest.raises(ValueError):
        save([{"name": "a"}, {"name": "b", "private_key": "x"}])
    save([{"name": "b"}])
    assert sorted(tuple(r) for r in conn.execute("SELECT type, name FROM tunnels")) == [
        ("ipsec", "b"), ("wireguard", "a")]


# --- what a source no longer lists ------------------------------------------------------------

def test_retire_devices(conn):
    for name, source, role in (("sw1.example.net", "mine", "switch"), ("sw2", "mine", "switch"),
                               ("vm1", "mine", "vm"), ("sw3", "other", "switch")):
        db.upsert_device(conn, name=name, source=source, role=role)
    db.upsert_link(conn, a_device="sw2", a_interface="p1", b_device="sw3", b_interface="p1",
                   source="lldp")
    nm.normalize(conn)
    for nothing in (None, []):
        assert db.retire_devices(conn, source="mine", keep=nothing) == []
    with pytest.raises(TypeError):
        db.retire_devices(conn, source="mine", keep="sw1")
    with pytest.raises(TypeError):
        db.retire_devices(conn, source="mine", keep=["sw1", None])
    assert db.retire_devices(conn, source="mine", keep=(n for n in ["sw1.example.net"]),
                             roles=["switch"]) == ["sw2"]
    assert {r[0] for r in conn.execute("SELECT name FROM devices")} == {"sw1", "vm1", "sw3"}
    assert conn.execute("SELECT COUNT(*) FROM links").fetchone()[0] == 0


def test_the_clients_of_a_retired_access_point_leave_it(conn):
    """#656: another source that still sees a client kept it on an access point
    that was gone."""
    for name, source, role in (("ap1", "mine", "ap"), ("ap2.example.net", "mine", "ap"),
                               ("ap3", "other", "ap"), ("sw1", "mine", "switch")):
        db.upsert_device(conn, name=name, source=source, role=role)
    nm.normalize(conn)          # ap2 has its short name now
    for i, dev in enumerate(("ap1", "ap2", "ap3", "sw1"), 1):
        db.upsert_endpoint(conn, mac=f"02:00:00:00:00:0{i}", source="mine", ip=f"192.0.2.{i}",
                           hostname=f"c{i}", device=dev, interface="wifi")

    def places():
        return [tuple(r) for r in conn.execute(
            "SELECT hostname, ip, device, interface FROM endpoints ORDER BY mac")]
    # not one of the roles that the call names: nothing moves
    before = places()
    assert db.retire_devices(conn, source="mine", keep=["ap1", "ap2", "sw1"]) == []
    assert db.retire_devices(conn, source="mine", keep=["sw1"], roles=["switch"]) == []
    assert places() == before
    assert db.retire_devices(conn, source="mine", keep=["ap1", "sw1"]) == ["ap2"]
    assert places() == [("c1", "192.0.2.1", "ap1", "wifi"), ("c2", "192.0.2.2", None, None),
                        ("c3", "192.0.2.3", "ap3", "wifi"), ("c4", "192.0.2.4", "sw1", "wifi")]
    # the firewall still sees it, which places it nowhere
    db.upsert_endpoint(conn, mac="02:00:00:00:00:02", source="fw", ip="192.0.2.2")
    assert places()[1] == ("c2", "192.0.2.2", None, None)


def test_retire_interfaces(conn):
    dev = db.upsert_device(conn, name="vm1", source="other", role="firewall")
    for port in ("Network adapter 1", "Network adapter 2", "em0"):
        db.upsert_interface(conn, device_id=dev, name=port, source="mine")
    db.upsert_interface(conn, device_id=dev, name="Network adapter 3", source="librenms")

    def retire(keep):
        return db.retire_interfaces(conn, source="mine", device="vm1", prefix="Network adapter ",
                                    keep=keep)
    assert retire(None) == []
    assert retire(["Network adapter 1"]) == ["Network adapter 2"]
    assert retire([]) == ["Network adapter 1"]
    assert {r[0] for r in conn.execute("SELECT name FROM interfaces")} == {
        "em0", "Network adapter 3"}
    with pytest.raises(TypeError):
        db.retire_interfaces(conn, source="mine", device="vm1", prefix="", keep=[])


def test_retire_clients(conn):
    for name, source in (("ap1", "mine"), ("ap2", "other")):
        db.upsert_device(conn, name=name, source=source, role="ap")
    for i, ap in ((1, "ap1"), (2, "ap1"), (3, "ap2")):
        db.upsert_endpoint(conn, mac=f"02:00:00:00:00:0{i}", source="x", ip="192.0.2.1",
                           device=ap, interface="wifi")

    def on():
        return [r[0][-1] for r in conn.execute(
            "SELECT mac FROM endpoints WHERE device IS NOT NULL ORDER BY mac")]
    assert db.retire_clients(conn, source="mine", keep=None) == 0 and on() == ["1", "2", "3"]
    assert db.retire_clients(conn, source="mine", keep=["02:00:00:00:00:01"]) == 1
    assert on() == ["1", "3"]
    assert db.retire_clients(conn, source="mine", keep=[]) == 1 and on() == ["3"]
    assert conn.execute("SELECT COUNT(*) FROM endpoints WHERE ip = '192.0.2.1'").fetchone()[0] == 3


def _place(conn, mac="1"):
    return conn.execute("SELECT device FROM endpoints WHERE mac = ?",
                        (f"02:00:00:00:00:0{mac}",)).fetchone()[0]


def _wifi_poll(conn, source, clients, *, ap=None):
    """One poll of a controller: {last digit of the MAC: access point}, as it
    spells the names. `ap` lists the access points that it owns."""
    for name in ap or ():
        db.upsert_device(conn, name=name, source=source, role="ap")
    for i, dev in clients.items():
        db.upsert_endpoint(conn, mac=f"02:00:00:00:00:0{i}", source=source, device=dev,
                           interface="ssid")
    taken = db.retire_clients(conn, source=source,
                              keep=[f"02:00:00:00:00:0{i}" for i in clients])
    nm.normalize(conn)
    return taken


def _arp(conn, mac="1"):
    """A firewall still sees the client, and is the last to write its row."""
    db.upsert_endpoint(conn, mac=f"02:00:00:00:00:0{mac}", source="fw", ip="192.0.2.1")


@pytest.mark.parametrize("name, owner, role, spelled", [
    ("ap1", "librenms", "ap", "AP1"),           # the controller spells it differently
    ("ap1", "librenms", "ap", "ap1"),           # ...or forgets one that another source has
    ("rtr1", "librenms", "router", "rtr1"),     # a router with Wi-Fi
    ("rtr1", "mine", "router", "rtr1")])
def test_a_client_leaves_the_place_that_its_source_gave_it(conn, name, owner, role, spelled):
    db.upsert_device(conn, name=name, source=owner, role=role)
    listed = [spelled] if spelled != name else []       # its own record, which is merged
    for _ in range(2):
        assert _wifi_poll(conn, "mine", {1: spelled, 2: spelled}, ap=listed) == 0
    _arp(conn)
    assert _place(conn) == name
    assert _wifi_poll(conn, "mine", {2: spelled}, ap=listed) == 1
    assert _place(conn) is None and _place(conn, "2") == name


def test_a_client_that_another_source_has_keeps_its_place(conn):
    db.upsert_device(conn, name="ap1", source="mine", role="ap")
    _wifi_poll(conn, "mine", {1: "ap1"})
    _wifi_poll(conn, "other", {1: "ap1"})
    # also on its own access point, and poll after poll
    for _ in range(2):
        assert _wifi_poll(conn, "mine", {}) == 0 and _place(conn) == "ap1"
    # the other source loses it too: the next poll of either takes it off
    _wifi_poll(conn, "other", {})
    _wifi_poll(conn, "mine", {})
    assert _place(conn) is None


def test_a_source_that_stopped_answering_holds_no_client_for_long(conn, monkeypatch):
    db.upsert_device(conn, name="ap1", source="librenms", role="ap")
    _wifi_poll(conn, "mine", {1: "ap1"})
    _wifi_poll(conn, "other", {1: "ap1"})
    assert _wifi_poll(conn, "mine", {}) == 0
    later = db.now() + nm.EVIDENCE_TTL + 1
    monkeypatch.setattr(db, "now", lambda: later)
    assert _wifi_poll(conn, "mine", {}) == 1 and _place(conn) is None


def test_a_source_that_names_no_access_point_holds_no_client_on_anothers(conn):
    db.upsert_device(conn, name="ap1", source="mine", role="ap")
    _wifi_poll(conn, "mine", {1: "ap1"})
    with db.writing_as("other"):
        assert _wifi_poll(conn, "other", {1: None}) == 0 and _place(conn) == "ap1"
    assert _wifi_poll(conn, "mine", {}) == 1 and _place(conn) is None


def test_a_place_is_remembered_while_its_source_names_none(conn):
    db.upsert_device(conn, name="rtr1", source="librenms", role="router")
    _wifi_poll(conn, "mine", {1: "rtr1"})
    for _ in range(2):
        assert _wifi_poll(conn, "mine", {1: None}) == 0 and _place(conn) == "rtr1"
    assert _wifi_poll(conn, "mine", {}) == 1 and _place(conn) is None


@pytest.mark.parametrize("in_a_poll", [True, False])
def test_a_second_write_takes_back_no_access_point(conn, in_a_poll):
    """A source that writes a client again, with its lease, has still said
    which access point it's on."""
    db.upsert_device(conn, name="rtr1", source="librenms", role="router")
    db.upsert_device(conn, name="ap1", source="other", role="ap")

    def poll(clients):
        with db.writing_as("mine") if in_a_poll else contextlib.nullcontext():
            for i, dev in clients.items():
                for fields in ({"device": dev, "interface": "ssid"}, {"ip": f"192.0.2.{i}"}):
                    db.upsert_endpoint(conn, mac=f"02:00:00:00:00:0{i}", source="mine", **fields)
            db.retire_clients(conn, source="mine",
                              keep=[f"02:00:00:00:00:0{i}" for i in clients])
        nm.normalize(conn)
    for _ in range(2):
        poll({1: "rtr1", 2: "ap1"})
        # the access point's own source doesn't have the client, and leaves it there
        _wifi_poll(conn, "other", {})
        assert _place(conn) == "rtr1" and _place(conn, "2") == "ap1"
    poll({})
    assert _place(conn) is None and _place(conn, "2") is None


def test_a_list_from_ahead_of_the_clock_holds_nothing(conn, monkeypatch):
    db.upsert_device(conn, name="ap1", source="mine", role="ap")
    real = db.now
    _wifi_poll(conn, "mine", {1: "ap1"})
    monkeypatch.setattr(db, "now", lambda: real() + 30 * 86400)
    _wifi_poll(conn, "other", {1: "ap1"})
    monkeypatch.setattr(db, "now", real)
    assert _wifi_poll(conn, "mine", {}) == 1 and _place(conn) is None


def test_a_list_counts_for_two_long_poll_intervals(conn, monkeypatch):
    settings_store.change(conn, {}, "test", lambda doc: {**doc, "poll_interval": 3 * 3600})
    db.upsert_device(conn, name="ap1", source="mine", role="ap")
    real = db.now
    _wifi_poll(conn, "mine", {1: "ap1"})
    _wifi_poll(conn, "other", {1: "ap1"})
    monkeypatch.setattr(db, "now", lambda: real() + 3 * 3600 + 60)
    assert _wifi_poll(conn, "mine", {}) == 0 and _place(conn) == "ap1"
    monkeypatch.setattr(db, "now", lambda: real() + 6 * 3600 + 60)
    assert _wifi_poll(conn, "mine", {}) == 1 and _place(conn) is None


def test_a_client_that_moved_keeps_its_new_place(conn):
    db.upsert_device(conn, name="ap1", source="librenms", role="ap")
    db.upsert_device(conn, name="ap2", source="librenms", role="ap")
    _wifi_poll(conn, "mine", {1: "ap1", 2: "ap1", 3: "ap1"})
    _wifi_poll(conn, "other", {1: "ap2"})           # another controller has it now
    # one is on a wire: the switch's table places it
    db.save_mac_table(conn, source="sw", rows=[{"device": "sw1", "interface": "1/0/1",
                                                "mac": "02:00:00:00:00:02"}])
    db.upsert_endpoint(conn, mac="02:00:00:00:00:02", source="fdb", device="sw1",
                       interface="1/0/1")
    # one is connected, with an access point that the controller doesn't name
    db.upsert_endpoint(conn, mac="02:00:00:00:00:03", source="mine")
    assert db.retire_clients(conn, source="mine", keep=["02:00:00:00:00:03"]) == 0
    assert [_place(conn, m) for m in "123"] == ["ap2", "sw1", "ap1"]


def test_a_port_that_a_source_kept_for_a_client_is_no_wireless_place(conn):
    """The controller lists a client and names no access point, so the row keeps
    the switch port: leaving the controller's list doesn't take it off."""
    db.save_mac_table(conn, source="sw", rows=[{"device": "sw1", "interface": "1/0/1",
                                                "mac": "02:00:00:00:00:01"}])
    db.upsert_endpoint(conn, mac="02:00:00:00:00:01", source="fdb", device="sw1",
                       interface="1/0/1")
    db.upsert_endpoint(conn, mac="02:00:00:00:00:01", source="mine")
    db.retire_clients(conn, source="mine", keep=["02:00:00:00:00:01"])
    assert db.retire_clients(conn, source="mine", keep=[]) == 0 and _place(conn) == "sw1"


def test_the_wireless_clients_of_a_retired_router_leave_it(conn):
    db.upsert_device(conn, name="rtr1", source="mine", role="router")
    db.upsert_device(conn, name="ap1", source="mine", role="ap")
    _wifi_poll(conn, "mine", {1: "rtr1"})
    db.upsert_endpoint(conn, mac="02:00:00:00:00:02", source="fdb", device="rtr1",
                       interface="lan1")
    _arp(conn)
    assert db.retire_devices(conn, source="mine", keep=["ap1"]) == ["rtr1"]
    assert _place(conn) is None and _place(conn, "2") == "rtr1"


def test_a_vm_that_is_another_sources_device(conn):
    db.upsert_device(conn, name="fw1", source="fw", role="firewall", os="exfw")
    assert db.upsert_vm(conn, name="fw1.example.net", source="virt", host="h1", os="linux") is None
    assert db.upsert_vm(conn, name="app1", source="virt", host="h1", status="up") is not None
    assert [tuple(r) for r in conn.execute(
        "SELECT name, source, role, parent, os FROM devices ORDER BY name")] == [
        ("app1", "virt", "vm", "h1", None), ("fw1", "fw", "firewall", "h1", "exfw")]


# --- address managers -------------------------------------------------------------------------

def test_two_address_managers_and_one_that_goes(conn):
    def book():
        return {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT ip, hostname, source FROM ipam_addresses")}
    poll_landed(conn, "ipam-b")
    db.save_configured_sources(conn, ["ipam-b", "phpipam"])
    a = [{"ip": "192.0.2.1", "hostname": "a1"}, {"ip": "192.0.2.2", "hostname": "a2"}]
    b = [{"ip": "192.0.2.2", "hostname": "b2"}, {"ip": "192.0.2.3", "hostname": "b3"}]
    for _ in range(2):          # whatever the order, nothing flaps
        db.save_ipam_addresses(conn, source="phpipam", rows=a)
        db.save_ipam_addresses(conn, source="ipam-b", rows=b)
        assert book() == {"192.0.2.1": ("a1", "phpipam"), "192.0.2.2": ("a2", "phpipam"),
                          "192.0.2.3": ("b3", "ipam-b")}
    db.save_configured_sources(conn, ["ipam-b"])
    db.save_ipam_addresses(conn, source="ipam-b", rows=b)
    assert book() == {"192.0.2.2": ("b2", "ipam-b"), "192.0.2.3": ("b3", "ipam-b")}
    # the last one removed: nothing takes its place, and its book stays
    db.save_configured_sources(conn, [])
    assert len(book()) == 2


def test_an_address_book_lends_names_and_reads_macs(conn):
    db.upsert_endpoint(conn, mac=MAC, source="fw", ip="192.0.2.9")
    db.upsert_endpoint(conn, mac="02:00:00:00:00:02", source="fw", ip="192.0.2.2", hostname="own")
    db.save_ipam_addresses(conn, source="x", rows=[
        {"ip": "192.0.2.1/24", "hostname": "nas", "mac": "0200.0000.0001"},
        {"ip": "192.0.2.2", "hostname": "documented"}])
    assert [r[0] for r in conn.execute("SELECT hostname FROM endpoints ORDER BY mac")] == [
        "nas", "own"]
    assert tuple(conn.execute("SELECT ip, mac FROM ipam_addresses WHERE hostname = 'nas'"
                              ).fetchone()) == ("192.0.2.1", MAC)
    with pytest.raises(ValueError):
        db.save_ipam_addresses(conn, source="x", rows=[{"ip": "192.0.2.1", "state": "free"}])


# --- the source columns -----------------------------------------------------------------------

def as_0_49(path) -> sqlite3.Connection:
    """A database that 0.49.0 wrote: no source columns, and its own release."""
    from patchbay.collectors import opnsense
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    db.init(conn)
    opnsense.save_config_revision(conn, "fw1", CONFIG)
    conn.execute("INSERT INTO ipam_addresses (ip, hostname) VALUES ('192.0.2.1', 'a')")
    for table in db.FIRST_WRITERS:
        conn.execute(f"ALTER TABLE {table} DROP COLUMN source")
    db.set_state(conn, release.STATE_KEY, "0.49.0")
    conn.commit()
    return conn


CONFIG = "<opnsense><system><hostname>fw1</hostname><password>x</password></system></opnsense>"


def sources(conn):
    return {t: [r[0] for r in conn.execute(f"SELECT source FROM {t}")] for t in db.FIRST_WRITERS}


def quiet(conn) -> bool:
    """The next OPNsense poll adds no revision and raises no config alert."""
    from patchbay.collectors import opnsense
    n = conn.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0]
    return (not opnsense.save_config_revision(conn, "fw1", CONFIG)
            and n == conn.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0]
            and attention._config_changed(conn, load_settings(), db.now()) == [])


def test_an_upgrade_names_the_rows_and_raises_nothing(tmp_path, clean_env, monkeypatch):
    monkeypatch.setattr(release, "__version__", "0.50.0")
    conn = as_0_49(tmp_path / "a.db")
    db.init(conn)
    assert sources(conn) == {"ipam_addresses": ["phpipam"], "config_revisions": ["opnsense"]}
    assert quiet(conn)

    # restored to 0.49.0, which writes without the column, then upgraded again
    db.set_state(conn, release.STATE_KEY, "0.49.0")
    conn.execute("DELETE FROM ipam_addresses")
    conn.execute("INSERT INTO ipam_addresses (ip) VALUES ('192.0.2.2')")
    conn.execute("DELETE FROM config_revisions")
    conn.execute("INSERT INTO config_revisions (device, fetched_at, sha, text) "
                 "SELECT 'fw1', ?, 's', 'x'", (db.now() - 90_000 * 9,))
    from patchbay.collectors import opnsense
    text, _, _ = opnsense.prepare_config(CONFIG, db.redaction_key(conn))
    import hashlib
    conn.execute("INSERT INTO config_revisions (device, fetched_at, sha, text) "
                 "VALUES ('fw1', ?, ?, ?)", (db.now() - 90_000 * 8,
                                             hashlib.sha256(text.encode()).hexdigest(), text))
    conn.commit()
    db.init(conn)
    assert sources(conn) == {"ipam_addresses": ["phpipam"], "config_revisions": ["opnsense"] * 2}
    assert quiet(conn)


def test_a_start_on_the_same_release_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(release, "__version__", "0.50.0")
    conn = as_0_49(tmp_path / "a.db")
    db.init(conn)
    other = sqlite3.connect(tmp_path / "a.db", timeout=0)
    other.execute("BEGIN IMMEDIATE")        # every request runs init: it takes no lock
    seen: list[str] = []
    conn.set_trace_callback(seen.append)
    db.init(conn)
    assert not [s for s in seen if s.startswith(("UPDATE ipam", "UPDATE config", "BEGIN IMM"))]
    other.rollback()


# --- who writes, and what (#643) ----------------------------------------------------------------

ALL = [(h, {}) for h in REPLACERS] + [
    ("save_tunnels", {"device": "fw1", "type_": "ipsec"}), ("save_sightings", {"kind": "arp"}),
    ("save_addresses", {"how": "ndp"}), ("save_links", {})]


def calls(conn, source):
    """Every helper that takes a source, with nothing to store."""
    for helper, more in ALL:
        yield lambda h=helper, m=more: getattr(db, h)(conn, source=source, rows=[], **m)
    yield lambda: db.save_config(conn, source=source, device="fw1", document={"a": 1}, keep=1)
    yield lambda: db.retire_devices(conn, source=source, keep=[])
    yield lambda: db.retire_interfaces(conn, source=source, device="fw1", prefix="p", keep=[])
    yield lambda: db.retire_interfaces(conn, source=source, device="fw1", keep=[])
    yield lambda: db.retire_clients(conn, source=source, keep=[])
    yield lambda: db.upsert_vm(conn, name="vm1", source=source, host="h1")


@pytest.mark.parametrize("source", [None, "", 5, "trunk", "config", "lldp", "vsphere-hint", "My Fw",
                                    "a_b"])
def test_a_source_that_cant_be_one_is_refused(conn, source):
    n = conn.total_changes
    for call in calls(conn, source):
        with pytest.raises((TypeError, ValueError), match="source must be"):
            call()
    assert conn.total_changes == n


@pytest.mark.parametrize("source", ["librenms", "other-plugin", "acme-typo"])
def test_a_plugin_writes_only_as_itself(conn, source):
    dev = db.upsert_device(conn, name="sw1", source="librenms", role="switch")
    upserts = [
        lambda s: db.upsert_device(conn, name="sw1", source=s),
        lambda s: db.upsert_interface(conn, device_id=dev, name="p", source=s),
        lambda s: db.upsert_endpoint(conn, mac=MAC, source=s),
        lambda s: db.upsert_subnet(conn, cidr="192.0.2.0/24", source=s),
        lambda s: db.upsert_link(conn, a_device="a", a_interface="p", b_device="b", b_interface="p",
                                 source=s)]
    with db.writing_as("acme"):
        n = conn.total_changes
        for call in calls(conn, source):
            with pytest.raises(ValueError, match="own name, acme"):
                call()
        for up in upserts:
            with pytest.raises(ValueError, match="own name, acme"):
                up(source)
        assert conn.total_changes == n
        for call in calls(conn, "acme"):
            call()
        for up in upserts:
            up("acme")
        upserts[-1]("lldp")     # what a device says about itself, whoever asked
    with db.writing_as("vsphere"):      # a built-in source has words of its own
        upserts[-1]("vsphere-hint")


@pytest.mark.parametrize("up, known", [
    (lambda c, **f: db.upsert_device(c, name="a", source="x", **f), db.DEVICE_FIELDS),
    (lambda c, **f: db.upsert_interface(c, device_id=1, name="a", source="x", **f),
     db.INTERFACE_FIELDS),
    (lambda c, **f: db.upsert_endpoint(c, mac=MAC, source="x", **f), db.ENDPOINT_FIELDS),
    (lambda c, **f: db.upsert_subnet(c, cidr="192.0.2.0/24", source="x", **f), db.SUBNET_FIELDS)])
def test_an_upsert_takes_the_fields_it_lists(conn, up, known):
    db.upsert_device(conn, name="a", source="x")
    for f in known:
        up(conn, **{f: "up" if f.endswith("status") else 1})
    for f in ("nonsense", "last_seen) VALUES ('x', 'y', 1) --", "id", "hostname_lent", "others_seen"):
        with pytest.raises(TypeError, match="has no field"):
            up(conn, **{f: 1})
    with pytest.raises(TypeError, match="has no field"):
        db.upsert_vm(conn, name="v", source="x", host="h", role="firewall")


@pytest.mark.parametrize("helper", ["save_device_vlans", "save_port_vlans", "save_port_roles",
                                    "save_mac_table", "save_routes"])
def test_unread_is_never_none(conn, helper):
    table, mine, _ = REPLACERS[helper]
    getattr(db, helper)(conn, source="mine", rows=mine)
    for given in ([], None):
        with pytest.raises(TypeError, match="unread"):
            getattr(db, helper)(conn, source="mine", rows=given, unread=None)
    assert len(rows(conn, table, "mine")) == 2


# each helper's row with a value that nothing can store, or that is no such thing
BAD = "half a pair \ud800"
WRONG = {
    "save_vlans": [(4096, "x"), (-1, "x"), (0, "x"), (2 ** 70, "x"), (True, "x"), (10, BAD)],
    "save_device_vlans": [("sw1", 4096), (BAD, 10)],
    "save_port_vlans": [("sw1", "p1", 4096), ("sw1", BAD, 10)],
    "save_port_roles": [("sw1", BAD, "routed"), ("sw1", "p", "routed", BAD)],
    "save_adapter_vlans": [(MAC, 4096), (MAC, 10, BAD), (BAD, 10)],
    "save_mac_table": [{"device": "sw1", "interface": "p", "mac": MAC, "vlan": 4096},
                       {"device": "sw1", "interface": "p", "mac": MAC, "seen_at": BAD}],
    "save_gateways": [{"name": BAD}, {"name": "A", "loss": 2 ** 70}],
    "save_routes": [{"device": "sw1", "destination": "192.0.2.0/24", "gateway": BAD}],
    "save_subnets": [{"cidr": "foo"}, {"cidr": "192.0.2.1"}, {"cidr": "192.0.2.0/33"},
                     {"cidr": "192.0.2.0/24", "vlan": 4096}, {"cidr": "192.0.2.0/24", "vlan": "10"},
                     {"cidr": "192.0.2.0/24", "description": BAD}],
    "save_ipam_addresses": [{"ip": "foo"}, {"ip": "/24"}, {"ip": "192.0.2.1", "subnet": "lab"},
                            {"ip": "192.0.2.1", "hostname": BAD}],
    "save_passthroughs": [("a", "e", "b", BAD), (5, "e", "b", "e")],
}


@EACH
def test_a_value_that_cant_be_right_changes_nothing(conn, helper):
    """Also when the plugin catches the error, and the poll commits."""
    table, mine, _ = REPLACERS[helper]
    save = getattr(db, helper)
    save(conn, source="mine", rows=mine)
    before = rows(conn, table)
    for wrong in WRONG[helper]:
        with pytest.raises((TypeError, ValueError)):
            save(conn, source="mine", rows=[*mine, wrong])
        conn.commit()
        assert rows(conn, table) == before


@EACH
@pytest.mark.parametrize("open_transaction", [True, False])
def test_a_write_that_fails_halfway_leaves_the_rows(conn, helper, open_transaction):
    table, mine, theirs = REPLACERS[helper]
    save = getattr(db, helper)
    save(conn, source="mine", rows=mine)
    before = rows(conn, table)
    conn.execute(f"CREATE TEMP TRIGGER full BEFORE INSERT ON {table} WHEN NEW.source = 'mine' "
                 "BEGIN SELECT RAISE(ABORT, 'no room'); END")
    if not open_transaction:
        conn.commit()
    with pytest.raises(sqlite3.Error):
        save(conn, source="mine", rows=theirs)
    assert rows(conn, table) == before
    assert conn.in_transaction          # no helper commits
    conn.rollback()


def test_vlan_0_is_unknown_in_a_mac_table_and_in_a_network(conn):
    db.save_mac_table(conn, source="x", rows=[
        {"device": "sw1", "interface": "p", "mac": MAC, "vlan": 0}])
    db.save_subnets(conn, source="x", rows=[{"cidr": "192.0.2.0/24", "vlan": 0}])
    db.save_adapter_vlans(conn, source="x", rows=[(MAC, 4095)])
    # phpIPAM can be set to allow numbers over 4095, and always could
    db.save_vlans(conn, source="phpipam", rows=[(5000, "x")])
    assert conn.execute("SELECT vid FROM vlans").fetchone()[0] == 5000


def test_addresses_and_networks_get_one_form(conn):
    db.save_subnets(conn, source="x", rows=[
        {"cidr": "192.0.2.5/24"}, {"cidr": "2001:DB8:0::/64", "vlan": 5},
        {"cidr": "198.51.100.0/255.255.255.0"}])
    assert {r[0] for r in conn.execute("SELECT cidr FROM subnets")} == {
        "192.0.2.0/24", "2001:db8::/64", "198.51.100.0/24"}
    db.save_ipam_addresses(conn, source="x", rows=[
        {"ip": "2001:DB8:0::1/64", "subnet": "2001:DB8::/64"}, {"ip": "192.0.2.1", "hostname": "a"},
        {"ip": "192.0.2.1/24", "hostname": "b", "subnet": ""}])
    assert sorted(tuple(r) for r in conn.execute(
        "SELECT ip, hostname, subnet_cidr FROM ipam_addresses")) == [
        ("192.0.2.1", "b", ""), ("2001:db8::1", None, "2001:db8::/64")]
    # what phpIPAM has is stored as it's typed there
    db.save_subnets(conn, source="phpipam", rows=[{"cidr": "None/None"}])
    db.save_ipam_addresses(conn, source="phpipam", rows=[{"ip": "2001:DB8::9", "subnet": "/"}])
    assert conn.execute("SELECT 1 FROM ipam_addresses WHERE ip = '2001:DB8::9'").fetchone()


# --- a source that goes, or that breaks ---------------------------------------------------------

DEVICE_KEYED = {
    "save_port_vlans": ("port_vlans", lambda d, v: [(d, "em0", 10, v)], "tagged"),
    "save_routes": ("routes", lambda d, v: [
        {"device": d, "destination": "192.0.2.0/24", "gateway": str(v)}], "gateway"),
    "save_port_roles": ("port_roles", lambda d, v: [(d, "em0", "routed", str(v))], "detail"),
    "save_tunnels": ("tunnels", lambda d, v: [{"name": "t", "peer": str(v)}], "peer"),
}


@pytest.mark.parametrize("helper", DEVICE_KEYED)
@pytest.mark.parametrize("before, after", [
    ("fw1", "fw1.example.net"), ("fw1.example.net", "fw1"), ("fw1.example.net", "FW1.example.net"),
    ("fw1", "edge"), ("edge", "fw1.example.net")])
def test_a_removed_sources_row_goes_whatever_the_device_is_called(conn, helper, before, after):
    """normalize stored the rows as `fw1`, and an alias makes `edge` the same."""
    table, row, value = DEVICE_KEYED[helper]
    poll_landed(conn, "first", "second")

    def save(source, device, v):
        more = {"device": device, "type_": "ipsec"} if helper == "save_tunnels" else {}
        db.upsert_device(conn, name=device, source=source, role="firewall")
        getattr(db, helper)(conn, source=source, rows=row(device, v), **more)
        nm.normalize(conn, {"edge": "fw1"})
    save("first", before, 0)
    save("second", after, 1)
    assert [r[0] for r in conn.execute(f"SELECT source FROM {table}")] == ["first"]
    db.save_configured_sources(conn, ["second"])
    for _ in range(2):
        save("second", after, 1)
        assert [(r[0], str(r[1]), r[2]) for r in conn.execute(
            f"SELECT device, {value}, source FROM {table}")] == [("fw1", "1", "second")]


@pytest.mark.parametrize("helper", ["save_port_vlans", "save_gateways", "save_ipam_addresses",
                                    "save_routes"])
def test_a_broken_plugin_keeps_its_rows(conn, helper):
    table, mine, _ = REPLACERS[helper]
    poll_landed(conn, "first", "second")
    getattr(db, helper)(conn, source="first", rows=mine)
    db.save_configured_sources(conn, ["second"], broken=["first"])
    getattr(db, helper)(conn, source="second", rows=mine[:1])
    assert len(rows(conn, table, "first")) == 2 and not rows(conn, table, "second")


def test_a_built_in_source_never_takes_over_from_another(conn):
    """As before #643: OPNsense's rows stay when pfSense takes its place."""
    db.save_configured_sources(conn, ["pfsense"])
    db.save_port_vlans(conn, source="opnsense", rows=[("fw1", "em0", 10)])
    db.save_port_vlans(conn, source="pfsense", rows=[("fw1", "em0", 10)])
    assert [r[0] for r in conn.execute("SELECT source FROM port_vlans")] == ["opnsense"]
    poll_landed(conn, "acme")           # a plugin does take it
    db.save_port_vlans(conn, source="acme", rows=[("fw1", "em0", 10)])
    assert [r[0] for r in conn.execute("SELECT source FROM port_vlans")] == ["acme"]


def test_two_address_managers_name_a_vlan_that_a_switch_has(conn):
    def poll(*sources):
        """The name after each of these sources' next poll."""
        seen = []
        for s in sources:
            db.save_vlans(conn, source=s, rows=[(30, None if s == "librenms" else f"by {s}")])
            seen.append(conn.execute("SELECT name FROM vlans").fetchone()[0])
        return seen
    poll_landed(conn, "ipam-a", "ipam-b")
    db.save_configured_sources(conn, ["ipam-a", "ipam-b", "phpipam", "librenms"])
    db.save_device_vlans(conn, source="librenms", rows=[("sw1", 30)])
    assert poll("librenms", "ipam-b") == [None, "by ipam-b"]
    assert set(poll(*["ipam-a", "ipam-b", "librenms", "phpipam"] * 3)) == {"by ipam-b"}
    db.save_vlans(conn, source="ipam-b", rows=[])       # it drops the VLAN
    assert poll("phpipam", "ipam-a", "ipam-b", "phpipam") == ["by phpipam"] * 4
    db.save_configured_sources(conn, ["ipam-a", "ipam-b", "librenms"])      # phpIPAM goes
    assert poll("ipam-a", "ipam-b", "ipam-a") == ["by ipam-a"] * 3
    assert [r[1] for r in conn.execute("PRAGMA table_info(vlans)")] == [
        "id", "vid", "name", "source", "last_seen"]


# --- what the review's broken copies got past ----------------------------------------------------

def test_a_stronger_source_takes_a_network_over(conn):
    db.save_configured_sources(conn, ["librenms", "opnsense"])
    db.save_subnets(conn, source="opnsense", rows=[{"cidr": "192.0.2.0/24", "description": "lab"}])
    db.save_subnets(conn, source="librenms", rows=[{"cidr": "192.0.2.0/24", "vlan": 7}])
    assert [tuple(r) for r in conn.execute("SELECT source, vlan, description FROM subnets")] == [
        ("librenms", 7, "lab")]


def test_only_an_access_points_clients_retire(conn):
    """A wired place on a switch of the same controller isn't the call's."""
    for name, role in (("ap1", "ap"), ("sw1", "switch")):
        db.upsert_device(conn, name=name, source="mine", role=role)
        db.upsert_endpoint(conn, mac=f"02:00:00:00:00:{name[0].encode().hex()}", source="x",
                           device=name, interface="p")
    assert db.retire_clients(conn, source="mine", keep=[]) == 1
    assert [r[0] for r in conn.execute("SELECT device FROM endpoints WHERE device NOT NULL")] == [
        "sw1"]


def test_a_retired_ports_links_go_with_it(conn):
    dev = db.upsert_device(conn, name="vm1", source="mine", role="vm")
    for n in (1, 10):
        db.upsert_interface(conn, device_id=dev, name=f"Network adapter {n}", source="mine")
        for source in ("mine", "other"):
            db.upsert_link(conn, a_device="vm1", a_interface=f"Network adapter {n}",
                           b_device="sw1", b_interface=str(n), source=source)
    gone = db.retire_interfaces(conn, source="mine", device="vm1", prefix="Network adapter 1", keep=[])
    assert gone == ["Network adapter 1"]        # and not 10
    assert sorted(tuple(r) for r in conn.execute("SELECT a_interface, source FROM links")) == [
        ("1", "other"), ("10", "mine"), ("10", "other")]


def test_a_keep_with_no_known_name_is_refused(conn):
    assert db.retire_devices(conn, source="mine", keep=["sw1"]) == []       # nothing to lose yet
    for n in range(3):
        db.upsert_device(conn, name=f"sw{n}", source="mine", role="switch")
    db.upsert_device(conn, name="fw1", source="other", role="firewall")
    with pytest.raises(ValueError, match="keep"):
        db.retire_devices(conn, source="mine", keep=["typo"])
    assert conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0] == 4
    # another source's device says nothing about this one's names
    with pytest.raises(ValueError, match="keep"):
        db.retire_devices(conn, source="mine", keep=["fw1.example.net"])
    # a VM of this source can be another one's device
    assert db.retire_devices(conn, source="mine", keep=["fw1.example.net", "sw0.example.net"]) == [
        "sw1", "sw2"]


def test_a_built_in_sources_devices_can_all_be_anothers(conn):
    """LibreNMS polls every AP, and UniFi's only own record is a stale one."""
    db.upsert_device(conn, name="ap1", source="librenms", role="ap")
    db.upsert_device(conn, name="ap2", source="unifi", role="ap")
    assert db.retire_devices(conn, source="unifi", keep=["ap1"]) == ["ap2"]


# --- links and ports that a source replaces (#766) ----------------------------

@pytest.fixture()
def clock(monkeypatch):
    """Each call of db.now() is a second later, so no two writes tie."""
    at = [1_000_000.0]

    def tick():
        at[0] += 1
        return at[0]

    monkeypatch.setattr(db, "now", tick)


def links(conn, source=None):
    return sorted((r["a_device"], r["a_interface"], r["b_device"], r["b_interface"], r["source"])
                  for r in conn.execute("SELECT * FROM links")
                  if source in (None, r["source"]))


ONE = ("host1.example.net", "eth0", "sw1", "1")
TWO = ("host1.example.net", "eth1", "sw1", "2")


def stored(row, source):
    return (*row, source)


def test_save_links_replaces_a_sources_own_links(conn, clock):
    db.upsert_link(conn, a_device="sw1", a_interface="9", b_device="sw2", b_interface="9",
                   source="other")
    db.upsert_link(conn, a_device="sw1", a_interface="8", b_device="sw2", b_interface="8",
                   source="lldp")
    theirs = links(conn)
    assert db.save_links(conn, source="mine", rows=[ONE, TWO]) == 2
    turned = (*ONE[2:], *ONE[:2])
    assert db.save_links(conn, source="mine", rows=(r for r in [turned, ONE])) == 1
    assert links(conn, "mine") == [stored(ONE, "mine")]
    assert db.save_links(conn, source="mine", rows=None) == 0       # didn't answer
    assert links(conn, "mine") == [stored(ONE, "mine")]
    db.save_links(conn, source="mine", rows=[])                     # answered: none
    assert links(conn) == theirs


def test_the_links_of_an_unread_device_stay(conn, clock):
    far = ("host2", "eth0", "sw1", "3")
    db.save_links(conn, source="mine", rows=[ONE, far])
    db.save_links(conn, source="mine", rows=[], unread=["HOST1"])
    assert links(conn) == [stored(ONE, "mine")]
    db.save_links(conn, source="mine", rows=[])
    assert links(conn) == []


@pytest.mark.parametrize("rows", [[ONE, ("a", "", "b", "1")], [ONE, ("a", "1", "b")],
                                  [ONE, ("a", None, "b", "1")]])
def test_a_bad_link_changes_nothing(conn, clock, rows):
    db.save_links(conn, source="mine", rows=[TWO])
    with pytest.raises(TypeError):
        db.save_links(conn, source="mine", rows=rows)
    assert links(conn) == [stored(TWO, "mine")]
    with pytest.raises(TypeError, match="unread"):
        db.save_links(conn, source="mine", rows=[], unread=None)


def report(conn, source, device, names):
    """One poll of a source that replaces the ports it reports on a device."""
    dev = db.upsert_device(conn, name=device, source=source)
    for name in names:
        db.upsert_interface(conn, device_id=dev, name=name, source=source)
    return db.retire_interfaces(conn, source=source, device=device, keep=names)


def port_names(conn):
    return sorted(r[0] for r in conn.execute("SELECT name FROM interfaces"))


def test_retire_interfaces_without_a_prefix_takes_what_was_listed(conn, clock):
    dev = db.upsert_device(conn, name="host1", source="mine")
    db.upsert_interface(conn, device_id=dev, name="theirs0", source="other")
    db.upsert_interface(conn, device_id=dev, name="snmp0", source="librenms")
    # nothing listed before, so nothing goes
    assert report(conn, "mine", "host1", ["br-lan", "enp1s0", "snmp0"]) == []
    for source in ("mine", "other"):
        db.upsert_link(conn, a_device="host1", a_interface="enp1s0", b_device="sw1",
                       b_interface="1", source=source)
    assert db.retire_interfaces(conn, source="mine", device="host1", keep=None) == []
    assert report(conn, "mine", "host1", ["br-lan"]) == ["enp1s0"]     # not snmp0
    assert links(conn) == [("host1", "enp1s0", "sw1", "1", "other")]
    assert report(conn, "mine", "HOST1", []) == ["br-lan"]
    assert port_names(conn) == ["snmp0", "theirs0"]


def test_a_port_that_another_source_wrote_since_stays(conn, clock):
    report(conn, "mine", "host1", ["eth0", "eth1"])
    report(conn, "other", "host1", ["eth0"])
    assert report(conn, "mine", "host1", []) == ["eth1"]
    assert port_names(conn) == ["eth0"]
    assert report(conn, "other", "host1", []) == ["eth0"]


def test_two_sources_port_lists_are_apart(conn, clock):
    report(conn, "mine", "host1", ["a"])
    report(conn, "other", "host1", ["b"])
    report(conn, "mine", "host2", ["c"])
    assert report(conn, "mine", "host1", []) == ["a"]
    assert port_names(conn) == ["b", "c"]


def test_ports_that_arent_written_yet_are_refused(conn, clock):
    report(conn, "mine", "host1", ["eth0"])
    with pytest.raises(ValueError, match="Write the ports"):
        db.retire_interfaces(conn, source="mine", device="host1", keep=["eth0", "eth1"])
    with pytest.raises(ValueError, match="Write the ports"):
        db.retire_interfaces(conn, source="mine", device="nowhere", keep=["eth0"])
    assert port_names(conn) == ["eth0"]
    assert db.retire_interfaces(conn, source="mine", device="host1", keep=[]) == ["eth0"]


def test_ports_and_links_across_normalize(conn, clock):
    """normalize folds a source's FQDN record into the short one between polls."""
    name = "host1.example.net"

    def poll(ports):
        report(conn, "other", "host1", ["mgmt0"])
        report(conn, "mine", name, ports)
        db.save_links(conn, source="mine", rows=[(name, p, "sw1", "1") for p in ports[:1]])
        nm.normalize(conn)

    poll(["eth0", "eth1"])
    assert [r[0] for r in conn.execute("SELECT name FROM devices")] == ["host1"]
    assert links(conn) == [("host1", "eth0", "sw1", "1", "mine")]
    # a call before the next writes finds the ports on the record that was kept
    assert db.retire_interfaces(conn, source="mine", device="HOST1.Example.net",
                                keep=["eth0", "eth1"]) == []
    poll(["eth1"])
    assert port_names(conn) == ["eth1", "mgmt0"]
    assert links(conn) == [("host1", "eth1", "sw1", "1", "mine")]
    poll([])
    assert port_names(conn) == ["mgmt0"]
    assert links(conn) == []


def test_a_name_that_an_alias_resolves_is_the_same_device(conn, clock):
    report(conn, "mine", "old-name", ["eth0", "eth1"])
    nm.normalize(conn, seed_aliases={"old-name": "host1"})
    assert db.retire_interfaces(conn, source="mine", device="old-name", keep=["eth0"]) == ["eth1"]


def test_an_alias_that_is_a_device_of_its_own_keeps_its_ports(conn, clock):
    for name in ("a", "b"):
        report(conn, "mine", name, ["eth0", "eth1"])
    nm.normalize(conn, seed_aliases={"a": "b"})
    assert conn.execute("SELECT COUNT(*) FROM devices WHERE name IN ('a', 'b')").fetchone()[0] == 2
    assert db.retire_interfaces(conn, source="mine", device="a", keep=None) == []
    assert db.retire_interfaces(conn, source="mine", device="b", keep=["eth0"]) == ["eth1"]
    assert [r[0] for r in conn.execute(
        "SELECT i.name FROM interfaces i JOIN devices d ON d.id = i.device_id "
        "WHERE d.name = 'a' ORDER BY i.name")] == ["eth0", "eth1"]


def test_a_sources_port_lists_go_with_it(conn, clock):
    report(conn, "mine", "host1", ["eth0"])
    report(conn, "mine", "host2", ["eth0"])
    report(conn, "gone", "host1", ["eth9"])
    conn.execute("DELETE FROM devices WHERE name = 'host2'")
    db.save_configured_sources(conn, ["mine"], [])
    assert db.get_state(conn, "source_ports:gone") is None
    assert list(json.loads(db.get_state(conn, "source_ports:mine"))) == ["host1"]
