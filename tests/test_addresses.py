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
    ("fe80::5%eth0", None),            # link-local, on every IPv6 interface
    ("169.254.10.5", None),
    ("::1", None), ("127.0.0.1", None), ("::", None), ("ff02::1", None),
    ("", None), (None, None), ("not an address", None),
])
def test_shown_address(raw, shown):
    assert pdb.shown_address(raw) == shown


@pytest.mark.parametrize("raw, scope", [
    ("10.0.0.1", "ipv4-private"), ("172.16.5.1/24", "ipv4-private"),
    ("172.32.0.1", "ipv4-public"), ("192.168.5.1", "ipv4-private"),
    ("100.64.0.1", "ipv4-shared"), ("100.128.0.1", "ipv4-public"),
    ("192.0.2.5", "ipv4-public"),
    ("fc00::1", "ipv6-ula"), ("FD12:3456::1", "ipv6-ula"), ("2001:db8::1", "ipv6-global"),
    ("fe80::5", None), ("169.254.10.5", None),      # never listed, so no scope
    ("::1", None), ("127.0.0.1", None), ("ff02::1", None), (None, None), ("no address", None),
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
    assert n == 3
    assert _rows(conn) == [
        (VM, "192.0.2.21", "guest", "vsphere", "Network adapter 1"),
        (VM, "2001:db8::21", "guest", "vsphere", "Network adapter 1"),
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
         "nic": "Network adapter 1", "shown": True,
         "sources": ["opnsense lease", "vsphere guest"]},
        {"ip": "198.51.100.22", "family": "IPv4", "scope": "ipv4-public",
         "nic": "Network adapter 2",
         "shown": False, "sources": ["phpipam"]},
        {"ip": "2001:db8::21", "family": "IPv6", "scope": "ipv6-global",
         "nic": "Network adapter 1",
         "shown": False, "sources": ["opnsense ndp", "vsphere guest"]},
        {"ip": "2001:db8::22", "family": "IPv6", "scope": "ipv6-global",
         "nic": "Network adapter 2",
         "shown": False, "sources": ["opnsense ndp"]}]
    # by MAC, as the client lists read it, in any spelling
    assert [a["ip"] for a in book.for_mac("0200.0000.0f21", "192.0.2.21")] == [
        "192.0.2.21", "2001:db8::21"]
    # an address that the row shows and no source lists joins it
    assert book.for_mac("02:00:00:00:0f:99", "192.0.2.99", "unifi") == [
        {"ip": "192.0.2.99", "family": "IPv4", "scope": "ipv4-public",
         "nic": None, "shown": True,
         "sources": ["unifi"], "last_seen": None}]
    assert book.for_mac(None) == []


def test_book_filters_by_scope_and_leaves_link_local_out(conn):
    pdb.save_addresses(conn, source="opnsense", how="ndp", rows=[
        (VM, "fe80::21"), (VM, "192.0.2.21"), (VM, "2001:db8::21")])
    assert [a["ip"] for a in addresses.Book(conn).for_mac(VM)] == [
        "192.0.2.21", "2001:db8::21"]
    assert [a["ip"] for a in addresses.Book(conn, ["ipv6-global"]).for_mac(VM)] == [
        "2001:db8::21"]
    assert [a["scope"] for a in addresses.Book(conn).for_mac(VM)] == [
        "ipv4-public", "ipv6-global"]


def test_drift_scopes_filter_both_observed_and_ipam(conn):
    from patchbay import attention
    pdb.save_sightings(conn, source="opnsense", kind="lease", rows=[
        (VM, "192.0.2.21"), (VM, "2001:db8::21")])
    conn.executemany(
        "INSERT INTO ipam_addresses (ip, hostname, mac, state) VALUES (?, ?, ?, 'used')",
        [("192.0.2.21", "vm1", VM), ("2001:db8::21", "vm1", VM)])
    assert set(attention.address_holders(conn)) == {"192.0.2.21", "2001:db8::21"}
    assert set(attention.address_holders(conn, ("ipv6-global",))) == {"2001:db8::21"}
    only_v6 = type("S", (), {"ipam_url": None,
                             "address_drift_scopes": ("ipv6-global",)})()
    report = attention.drift_report(conn, only_v6)
    # the private IPv4 address is left out of both observed and IPAM
    assert report["unseen"] == [] and report["conflicts"] == []
    assert report["in_sync"] == 1 and report["have_ipam"] is True
    all_scopes = type("S", (), {"ipam_url": None,
                                "address_drift_scopes": pdb.DEFAULT_DRIFT_SCOPES})()
    report = attention.drift_report(conn, all_scopes)
    assert report["unseen"] == [] and report["in_sync"] == 2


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


# --- a VM without a main address (#825) -----------------------------------------

def _guest_ip(v, addrs, **kw):
    """The address column of a VM's row: (its text up to the list, the +N)."""
    import patchbay.web as web

    html = str(web.templates.env.get_template("_ui.html").module.guest_ip(v, addrs, **kw))
    more = re.search(r'aria-expanded="false".*?>\+(\d+)</button>', html, re.S)
    text = re.sub(r"<[^>]+>", "", html.split('<div class="addrs">')[0]).strip()
    return text, int(more.group(1)) if more else 0, html


def _addrs(*ips, primary=None):
    return addresses.listed({ip: {"sources": {"opnsense arp"}, "nic": None} for ip in ips},
                            primary, "vsphere")


@pytest.mark.parametrize("main, ips, text, more", [
    (None, ("2001:db8::5", "192.0.2.5", "2001:db8::6"), "192.0.2.5", 2),   # IPv4 first
    (None, ("2001:db8::5",), "2001:db8::5", 0),
    (None, (), "-", 0),
    ("192.0.2.9", ("192.0.2.5", "192.0.2.9"), "192.0.2.9", 1),             # its own wins
    ("fw1.example.net", ("192.0.2.5", "192.0.2.6"), "fw1.example.net", 2),
])
def test_a_vm_shows_an_address_when_it_has_one(main, ips, text, more):
    got = _guest_ip({"mgmt_ip": main}, _addrs(*ips, primary=main))
    assert got[:2] == (text, more)
    if more:        # the list still has every address, with the shown one marked
        assert got[2].count("<tr") == 1 + got[2].count("addrs-scope") + len(ips)
        assert got[2].count("addrs-shown") == (0 if main == "fw1.example.net" else 1)


def test_the_address_a_vm_shows_names_its_source():
    assert "Source: opnsense arp" in _guest_ip({"mgmt_ip": None}, _addrs("192.0.2.5"))[2]
    assert _guest_ip({"mgmt_ip": None}, None, none_text="")[0] == ""


def test_a_vm_shows_a_current_address_before_an_old_one():
    """A lease from days ago stays listed, behind the address in use. Sources of
    one poll differ by seconds, which must not decide."""
    now = 1_800_000_000.0

    def best(**seen):
        rows = {ip: {"sources": {"opnsense arp"}, "nic": None, "last_seen": t}
                for ip, t in seen["rows"]}
        return addresses.best(addresses.listed(rows))["ip"]

    assert best(rows=[("192.0.2.5", now - 5 * 86400), ("192.0.2.50", now)]) == "192.0.2.50"
    assert best(rows=[("192.0.2.5", now - 3), ("192.0.2.50", now)]) == "192.0.2.5"
    assert best(rows=[("192.0.2.5", now - 86400), ("2001:db8::5", now)]) == "192.0.2.5"
    assert addresses.best([]) is addresses.best(None) is None


def test_pages_and_snapshot_show_a_vms_address(tmp_path, clean_env):
    """A VM on a host's table, on the list of all VMs, and in the snapshot; its
    stored address stays empty."""
    from fastapi.testclient import TestClient

    import patchbay.web as web
    from patchbay.config import load_settings
    from patchbay.snapshot import write_snapshot

    c = sqlite3.connect(str(tmp_path / "test.db"))
    c.row_factory = sqlite3.Row
    demo.seed(c)
    vm = c.execute("SELECT d.name, d.parent, i.mac FROM devices d JOIN interfaces i ON "
                   "i.device_id = d.id WHERE d.role = 'vm' AND i.mac IS NOT NULL "
                   "AND d.parent IS NOT NULL ORDER BY d.name").fetchone()
    c.execute("UPDATE devices SET mgmt_ip = NULL WHERE name = ?", (vm["name"],))
    for t in ("nic_addresses", "address_sightings"):
        c.execute(f"DELETE FROM {t} WHERE lower(mac) = lower(?)", (vm["mac"],))
    c.execute("DELETE FROM endpoints WHERE lower(mac) = lower(?)", (vm["mac"],))
    pdb.save_addresses(c, source="opnsense", how="ndp", rows=[(vm["mac"], "2001:db8:77::5")])
    c.commit()
    client = TestClient(web.app)
    row = f'href="/device/{vm["name"]}">{vm["name"]}</a></td>\n    <td class="mono"><span title='
    for path in ("/", "/guests", f"/device/{vm['parent']}"):
        html = client.get(path).text
        assert row in html, path
        assert ">2001:db8:77::5</span>" in html, path
    own = client.get(f"/device/{vm['name']}").text         # the VM's own page
    assert ">2001:db8:77::5</span>" in own.split("<h2")[0]
    out = tmp_path / "s.html"
    write_snapshot(load_settings(), str(out))
    assert ">2001:db8:77::5</span>" in out.read_text(encoding="utf-8")
    assert c.execute("SELECT mgmt_ip FROM devices WHERE name = ?",
                     (vm["name"],)).fetchone()[0] is None
    c.close()
