"""Every address of a host (#579): `nic_addresses`, the table that only the
address lists read, and `addresses.Book`, which lists it beside every
sighting and endpoint address. The further addresses are shown, never
judged: drift, the endpoint's address, the maps, and every count stay as
the sightings and endpoints make them."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest

from patchbay import addresses, db as pdb, demo
from patchbay.normalize import ENDPOINT_TTL, normalize

SRC = Path(__file__).resolve().parents[1] / "src" / "patchbay"
VM = "02:00:00:00:0f:21"


def _rows(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT mac, ip, how, source, nic FROM nic_addresses ORDER BY mac, ip")]


# --- storage -----------------------------------------------------------------

@pytest.mark.parametrize("raw, shown", [
    ("192.0.2.5", "192.0.2.5"),
    ("192.0.2.5/24", "192.0.2.5"),
    ("2001:DB8:0:0::5", "2001:db8::5"),
    ("2001:db8::5/64", "2001:db8::5"),
    ("fe80::5%eth0", "fe80::5"),        # link-local, listed with its scope
    ("169.254.10.5", "169.254.10.5"),
    ("::1", None), ("127.0.0.1", None), ("::", None), ("ff02::1", None),
    ("", None), (None, None), ("not an address", None),
])
def test_shown_address(raw, shown):
    assert pdb.shown_address(raw) == shown


@pytest.mark.parametrize("raw, scope", [
    ("10.0.0.1", "ipv4-private"),
    ("172.16.5.1", "ipv4-private"),
    ("192.168.5.1", "ipv4-private"),
    ("169.254.10.5", "ipv4-link-local"),
    ("192.0.2.5", "ipv4-public"),
    ("100.64.0.1", "ipv4-public"),       # shared address space, not RFC 1918
    ("fe80::5", "ipv6-link-local"),
    ("fc00::1", "ipv6-ula"),
    ("fd12:3456::1", "ipv6-ula"),
    ("2001:db8::1", "ipv6-global"),
    ("::1", None), ("127.0.0.1", None), ("::", None), ("ff02::1", None),
    ("not an address", None),
])
def test_address_scope(raw, scope):
    assert pdb.address_scope(raw) == scope


def test_save_addresses_normalizes_and_refreshes_per_mac(conn):
    n = pdb.save_addresses(conn, source="vsphere", how="guest", rows=[
        ("02:00:00:00:0F:21", "192.0.2.21", "Network adapter 1"),
        ("2:0:0:0:f:21", "2001:DB8::21/64", "Network adapter 1"),
        (VM, "fe80::21%eth0", "Network adapter 1"),
        ("", "192.0.2.99"),
        ("02:00:00:00:0f:22", "198.51.100.22")])
    assert n == 4
    assert _rows(conn) == [
        (VM, "192.0.2.21", "guest", "vsphere", "Network adapter 1"),
        (VM, "2001:db8::21", "guest", "vsphere", "Network adapter 1"),
        (VM, "fe80::21", "guest", "vsphere", "Network adapter 1"),
        ("02:00:00:00:0f:22", "198.51.100.22", "guest", "vsphere", None)]
    # another source's rows for the MAC are its own
    pdb.save_addresses(conn, source="opnsense", how="ndp", rows=[(VM, "2001:db8::21")])
    # the next listing names one address of the VM: its other one goes; the
    # MAC it doesn't list keeps its row, and so does the other source's
    pdb.save_addresses(conn, source="vsphere", how="guest",
                       rows=[(VM, "192.0.2.21", "Network adapter 1")])
    assert _rows(conn) == [
        (VM, "192.0.2.21", "guest", "vsphere", "Network adapter 1"),
        (VM, "2001:db8::21", "ndp", "opnsense", None),
        ("02:00:00:00:0f:22", "198.51.100.22", "guest", "vsphere", None)]
    # a MAC the source answered for with no address has none now
    pdb.save_addresses(conn, source="vsphere", how="guest", rows=[], macs=[VM])
    assert [r[:4] for r in _rows(conn)] == [
        (VM, "2001:db8::21", "ndp", "opnsense"),
        ("02:00:00:00:0f:22", "198.51.100.22", "guest", "vsphere")]


def test_save_addresses_refuses_an_unknown_kind(conn):
    with pytest.raises(ValueError):
        pdb.save_addresses(conn, source="x", how="arp", rows=[])


def test_addresses_age_out_with_the_sightings(conn, monkeypatch):
    t = 1_700_000_000.0
    monkeypatch.setattr(pdb, "now", lambda: t)
    pdb.save_addresses(conn, source="opnsense", how="ndp", rows=[(VM, "2001:db8::21")])
    t += ENDPOINT_TTL - 60
    pdb.save_addresses(conn, source="opnsense", how="ndp",
                       rows=[("02:00:00:00:0f:22", "2001:db8::22")])
    t += 120
    normalize(conn)
    assert [r[1] for r in _rows(conn)] == ["2001:db8::22"]


def test_a_database_from_the_previous_release_gains_the_table(tmp_path):
    """The table is new in SCHEMA: init adds it to an existing database, and
    a start after that keeps its rows."""
    path = str(tmp_path / "old.db")
    with pdb.connect(path) as c:
        pdb.init(c)
        c.execute("DROP TABLE nic_addresses")
        c.commit()
    with pdb.connect(path) as c:
        pdb.init(c)
        pdb.save_addresses(c, source="opnsense", how="ndp", rows=[(VM, "2001:db8::21")])
        c.commit()
    with pdb.connect(path) as c:
        pdb.init(c)
        assert [r[1] for r in _rows(c)] == ["2001:db8::21"]


# --- the lists ---------------------------------------------------------------

def test_book_lists_every_source_of_each_address(conn):
    vm_id = pdb.upsert_device(conn, name="vm1", source="vsphere", role="vm",
                              parent="hyp1", mgmt_ip="192.0.2.21")
    pdb.upsert_interface(conn, device_id=vm_id, name="Network adapter 1", mac=VM)
    pdb.upsert_interface(conn, device_id=vm_id, name="Network adapter 2",
                         mac="02:00:00:00:0f:22")
    pdb.upsert_endpoint(conn, mac=VM, source="opnsense", ip="192.0.2.21")
    pdb.save_sightings(conn, source="opnsense", kind="lease", rows=[(VM, "192.0.2.21")])
    pdb.save_addresses(conn, source="vsphere", how="guest", rows=[
        (VM, "192.0.2.21", "Network adapter 1"), (VM, "2001:db8::21", "Network adapter 1")])
    pdb.save_addresses(conn, source="opnsense", how="ndp", rows=[
        (VM, "2001:db8::21"), ("02:00:00:00:0f:22", "2001:db8::22")])
    pdb.upsert_endpoint(conn, mac="02:00:00:00:0f:22", source="phpipam", ip="198.51.100.22")
    book = addresses.Book(conn)
    got = book.for_device("vm1", "192.0.2.21", "vsphere")
    # each address says when a source last reported it
    assert all(isinstance(a.pop("last_seen"), float) for a in got)
    assert got == [
        {"ip": "192.0.2.21", "family": "IPv4", "scope": "ipv4-public",
         "scope_label": "IPv4 public", "nic": "Network adapter 1", "shown": True,
         "sources": ["opnsense lease", "vsphere guest"]},
        {"ip": "198.51.100.22", "family": "IPv4", "scope": "ipv4-public",
         "scope_label": "IPv4 public", "nic": "Network adapter 2",
         "shown": False, "sources": ["phpipam"]},
        {"ip": "2001:db8::21", "family": "IPv6", "scope": "ipv6-global",
         "scope_label": "IPv6 global", "nic": "Network adapter 1",
         "shown": False, "sources": ["opnsense ndp", "vsphere guest"]},
        {"ip": "2001:db8::22", "family": "IPv6", "scope": "ipv6-global",
         "scope_label": "IPv6 global", "nic": "Network adapter 2",
         "shown": False, "sources": ["opnsense ndp"]}]
    # by MAC, as the client lists read it, in any spelling
    assert [a["ip"] for a in book.for_mac("0200.0000.0f21", "192.0.2.21")] == [
        "192.0.2.21", "2001:db8::21"]
    # an address that the row shows and no source lists joins it
    assert book.for_mac("02:00:00:00:0f:99", "192.0.2.99", "unifi") == [
        {"ip": "192.0.2.99", "family": "IPv4", "scope": "ipv4-public",
         "scope_label": "IPv4 public", "nic": None, "shown": True,
         "sources": ["unifi"], "last_seen": None}]
    assert book.for_mac(None) == []


def test_book_filters_by_scope_and_link_local_is_listable(conn):
    pdb.save_addresses(conn, source="opnsense", how="ndp", rows=[
        (VM, "fe80::21"), (VM, "2001:db8::21")])
    assert [a["ip"] for a in addresses.Book(conn).for_mac(VM)] == [
        "2001:db8::21", "fe80::21"]
    assert [a["ip"] for a in addresses.Book(conn, ["ipv6-global"]).for_mac(VM)] == [
        "2001:db8::21"]
    assert [a["scope"] for a in addresses.Book(conn).for_mac(VM)] == [
        "ipv6-global", "ipv6-link-local"]


def test_drift_scopes_leave_link_local_out_by_default(conn):
    from patchbay import attention
    pdb.save_sightings(conn, source="opnsense", kind="lease", rows=[
        (VM, "192.0.2.21"), (VM, "fe80::21")])
    assert set(attention.address_holders(conn)) == {"192.0.2.21", "fe80::21"}
    assert set(attention.address_holders(conn, pdb.DEFAULT_DRIFT_SCOPES)) == {"192.0.2.21"}
    default = type("S", (), {"ipam_url": None,
                             "address_drift_scopes": pdb.DEFAULT_DRIFT_SCOPES})()
    report = attention.drift_report(conn, default)
    assert "fe80::21" not in {e["ip"] for e in (*report["undocumented"], *report["external"])}
    forced = type("S", (), {"ipam_url": None,
                            "address_drift_scopes": pdb.ADDRESS_SCOPE_IDS})()
    report = attention.drift_report(conn, forced)
    assert "fe80::21" in {e["ip"] for e in (*report["undocumented"], *report["external"])}


def test_a_sighted_address_is_listed_only_under_its_holder(conn):
    """A Wi-Fi bridge's MAC that ARP shows at the addresses behind it lists
    only its own, and a previous holder's lease doesn't put an address
    under two hosts: the lists agree with `find` and drift."""
    bridge, host, old, new = (
        "02:00:00:00:0b:01", "02:00:00:00:0b:02", "02:00:00:00:0b:03", "02:00:00:00:0b:04")
    pdb.save_sightings(conn, source="opnsense", kind="lease", rows=[
        (bridge, "192.0.2.50"), (host, "192.0.2.51")])
    pdb.save_sightings(conn, source="opnsense", kind="arp", rows=[
        (bridge, "192.0.2.50"), (bridge, "192.0.2.51")])
    # a lease from two days ago, since taken by another MAC
    pdb.save_sightings(conn, source="opnsense", kind="lease", rows=[(old, "192.0.2.60")])
    conn.execute("UPDATE address_sightings SET last_seen = last_seen - 2 * 86400 "
                 "WHERE mac = ?", (old,))
    pdb.save_sightings(conn, source="opnsense", kind="lease", rows=[(new, "192.0.2.60")])
    book = addresses.Book(conn)
    ips = lambda mac: [a["ip"] for a in book.for_mac(mac)]  # noqa: E731
    assert ips(bridge) == ["192.0.2.50"]
    assert ips(host) == ["192.0.2.51"]
    assert ips(old) == []
    assert ips(new) == ["192.0.2.60"]
    # the MAC's own report is listed as it is
    pdb.save_addresses(conn, source="vsphere", how="guest", rows=[(old, "2001:db8::60")])
    assert [a["ip"] for a in addresses.Book(conn).for_mac(old)] == ["2001:db8::60"]


def test_no_rows_reads_nothing(conn, monkeypatch):
    """An empty table builds no Book."""
    monkeypatch.setattr(addresses, "Book", lambda *_: pytest.fail("built a Book"))
    assert addresses.for_guests(conn, []) == {}
    assert addresses.for_endpoints(conn, []) == {}


# --- shown, never judged -----------------------------------------------------

# the modules that may name the table: its schema and writer, the
# normalizer's aging, and the reader that the lists use
READERS = {"db.py", "normalize.py", "addresses.py"}


def test_only_the_address_lists_read_the_table():
    """Drift, placement, the maps, and every count read endpoints and
    address_sightings. A module that names nic_addresses outside this list
    could make a shown address a judged one."""
    found = {p.name for p in SRC.rglob("*.py")
             if "nic_addresses" in p.read_text(encoding="utf-8")}
    assert found == READERS
    normalize_src = (SRC / "normalize.py").read_text(encoding="utf-8")
    assert re.findall(r"[A-Z]+ [^\"]*nic_addresses", normalize_src) == [
        "DELETE FROM nic_addresses"]


def _picture(conn, settings) -> dict:
    """What drift, the endpoints, placement, the maps, and the counts say."""
    from patchbay import attention, routed, web

    report = attention.drift_report(conn, settings)
    return {
        "drift": json.dumps(report, sort_keys=True, default=str),
        "endpoints": [tuple(r) for r in conn.execute(
            "SELECT mac, ip, hostname, device, interface, vlan, source FROM endpoints "
            "ORDER BY mac")],
        "sightings": [tuple(r) for r in conn.execute(
            "SELECT mac, ip, kind, source, hostname FROM address_sightings ORDER BY mac, ip")],
        "holders": json.dumps(attention.address_holders(conn), sort_keys=True, default=str),
        "totals": attention.device_totals(conn),
        "routed": json.dumps(routed.build_routed_graph(conn, settings), sort_keys=True,
                             default=str),
        "topology": json.dumps(web.build_topology_graph(conn, settings, peaks=False),
                               sort_keys=True, default=str),
        "attention": json.dumps(attention.attention_items(conn, settings, now=1_800_000_000.0),
                                sort_keys=True, default=str),
    }


def test_drift_and_counts_ignore_the_further_addresses(tmp_path, clean_env, monkeypatch):
    """The demo network, with and without many further addresses, some at
    addresses IPAM documents for other hosts: drift, the endpoints, the
    maps, the alerts, and the totals are the same either way, through a
    normalize pass too."""
    from patchbay.config import load_settings

    monkeypatch.setattr(pdb, "now", lambda: 1_800_000_000.0)
    c = sqlite3.connect(str(tmp_path / "demo.db"))
    c.row_factory = sqlite3.Row
    demo.seed(c)
    c.execute("DELETE FROM nic_addresses")
    settings = load_settings()
    normalize(c)
    before = _picture(c, settings)
    macs = [r[0] for r in c.execute("SELECT mac FROM endpoints")]
    ipam = [r[0] for r in c.execute("SELECT ip FROM ipam_addresses")]
    rows = [(m, ip) for m in macs for ip in ipam[:6]]
    rows += [(m, f"2001:db8:0:20::{i:x}") for i, m in enumerate(macs, 1)]
    for source, how in (("vsphere", "guest"), ("unifi", "client"), ("opnsense", "ndp")):
        pdb.save_addresses(c, source=source, how=how, rows=rows)
    assert c.execute("SELECT COUNT(*) FROM nic_addresses").fetchone()[0] > 50
    normalize(c)
    assert _picture(c, settings) == before
    c.close()
