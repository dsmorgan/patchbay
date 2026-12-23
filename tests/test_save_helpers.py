"""The db helpers that a collector replaces its rows with (#643)."""
from __future__ import annotations

import sqlite3

import pytest

from patchbay import attention, db, release, source_kinds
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


def test_a_networks_stronger_source_owns_it(conn):
    poll_landed(conn, "ipam-a")
    db.save_configured_sources(conn, ["ipam-a", "opnsense"])
    db.save_subnets(conn, source="opnsense", rows=[{"cidr": "192.0.2.0/24"}])
    db.save_subnets(conn, source="ipam-a", rows=[
        {"cidr": "192.0.2.0/24", "vlan": 10, "description": "lab"}])
    assert tuple(conn.execute("SELECT source, vlan, description FROM subnets").fetchone()) == (
        "opnsense", 10, "lab")
    db.save_subnets(conn, source="ipam-a", rows=[])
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
