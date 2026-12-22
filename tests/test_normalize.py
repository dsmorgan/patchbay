"""Normalizer invariants — every case here is a bug that actually happened
(or was caught in review) at least once."""

import itertools
import json
import time

import pytest

from patchbay import db as pdb
from patchbay.normalize import (EVIDENCE_TTL, _expire_stale_evidence,
                                canonical_name, moved_placements, normalize)

NOW = time.time()


def dev(conn, name, source, last_seen=None, **fields):
    rid = pdb.upsert_device(conn, name=name, source=source, **fields)
    if last_seen is not None:
        conn.execute("UPDATE devices SET last_seen=? WHERE id=?", (last_seen, rid))
    return rid


def get_dev(conn, name):
    return conn.execute("SELECT * FROM devices WHERE name=?", (name,)).fetchone()


def links(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT a_device, a_interface, b_device, b_interface, source FROM links "
        "ORDER BY a_device, a_interface, source")]


def test_canonical_name():
    assert canonical_name("SW1.example.lan.") == "sw1"
    assert canonical_name("  host ") == "host"
    assert canonical_name("nas1.lan") == "nas1"


def test_canonical_name_keeps_addresses_and_dotted_names_whole():
    # #98: the first-dot cut named every IP-named host after its first
    # octet and merged version-named VMs into one
    assert canonical_name("192.0.2.21") == "192.0.2.21"
    assert canonical_name("2001:DB8::21") == "2001:db8::21"
    assert canonical_name("fe80::1%vmx0") == "fe80::1%vmx0"
    assert canonical_name("ubuntu-22.04") == "ubuntu-22.04"
    assert canonical_name("Ubuntu-22.10") == "ubuntu-22.10"
    assert canonical_name("unmanaged@ex1:ge-0/0/1.0") == "unmanaged@ex1:ge-0/0/1.0"
    assert canonical_name("unmanaged@192.0.2.5:p1") == "unmanaged@192.0.2.5:p1"
    assert canonical_name("centos-7.9") == "centos-7.9"
    # a hostname inside a dotted domain still loses the whole domain
    assert canonical_name("esx1.lab.example.com") == "esx1"


@pytest.mark.parametrize("name", ["sw1.lab1", "sw1.k8s", "sw1.site2",
                                  "SW1.dc01", "sw1.lab1.example.com"])
def test_internal_domains_with_digits_are_still_domains(name):
    # review of #98: an internal domain with a digit is a domain — LLDP's
    # "sw1.lab1" and UniFi's "sw1" must stay one device
    assert canonical_name(name) == "sw1"


def test_ip_and_version_named_devices_stay_apart(conn):
    for n in ("ubuntu-22.04", "ubuntu-22.10"):
        dev(conn, n, "vsphere", role="vm", parent="192.0.2.21")
    for n in ("192.0.2.21", "192.0.2.22"):
        dev(conn, n, "vsphere", role="hypervisor", mgmt_ip=n)
    normalize(conn)
    names = {r["name"]: dict(r) for r in conn.execute("SELECT * FROM devices")}
    assert set(names) == {"ubuntu-22.04", "ubuntu-22.10",
                          "192.0.2.21", "192.0.2.22"}
    assert names["192.0.2.22"]["mgmt_ip"] == "192.0.2.22"
    assert names["ubuntu-22.04"]["parent"] == "192.0.2.21"
    assert not conn.execute("SELECT * FROM aliases").fetchall()


def test_aliases_written_by_the_first_dot_rule_are_retired(conn):
    # a database from before #98: two hosts merged into "192", their
    # aliases pointing there, and a pin moved onto the merged name
    dev(conn, "192.0.2.21", "vsphere", role="hypervisor")
    dev(conn, "192.0.2.22", "vsphere", role="hypervisor")
    conn.executemany("INSERT INTO aliases (alias, canonical) VALUES (?, ?)",
                     [("192.0.2.21", "192"), ("192.0.2.22", "192"),
                      ("sw1.example.lan", "sw1"), ("old-name.v2", "old-name")])
    conn.execute("INSERT INTO links (a_device, a_interface, b_device, "
                 "b_interface, source, last_seen) VALUES "
                 "('192.0.2.21', 'vmnic0', 'sw1', '1/0/1', 'lldp', ?)", (NOW,))
    normalize(conn, seed_aliases={"old-name.v2": "old-name"})
    aliases = dict(conn.execute("SELECT alias, canonical FROM aliases"))
    # the old rule's aliases go; a real domain alias and an operator's
    # declared one stay
    assert aliases == {"sw1.example.lan": "sw1", "old-name.v2": "old-name"}
    assert links(conn) == [("192.0.2.21", "vmnic0", "sw1", "1/0/1", "lldp")]


def test_merge_freshest_row_wins_ties(conn):
    # same source, FQDN duplicate recreated each poll: the fresh row's facts
    # must win — the stable sort used to hand the oldest row every conflict
    dev(conn, "sw1", "librenms", last_seen=NOW - 900, mgmt_ip="192.0.2.1")
    dev(conn, "sw1.example.lan", "librenms", last_seen=NOW, mgmt_ip="192.0.2.99")
    normalize(conn)
    d = get_dev(conn, "sw1")
    assert d["mgmt_ip"] == "192.0.2.99"
    assert d["last_seen"] >= NOW - 1


def test_merge_junk_and_versioned_os(conn):
    dev(conn, "fw1", "librenms", last_seen=NOW, os="freebsd", vendor="amd64")
    dev(conn, "fw1.example.lan", "opnsense", last_seen=NOW,
        os="opnsense 26.1.2", vendor="OPNsense")
    normalize(conn)
    d = get_dev(conn, "fw1")
    assert d["os"] == "opnsense 26.1.2"
    assert d["vendor"] == "OPNsense"  # arch junk never outranks a real vendor


def test_merge_network_role_beats_vm(conn):
    dev(conn, "fw1", "opnsense", last_seen=NOW, role="firewall")
    dev(conn, "fw1.example.lan", "vsphere", last_seen=NOW, role="vm", parent="hyp1")
    normalize(conn)
    d = get_dev(conn, "fw1")
    assert d["role"] == "firewall"
    assert d["parent"] == "hyp1"  # placement still folds in


def test_merge_freshest_status_wins(conn):
    dev(conn, "hyp1", "librenms", last_seen=NOW - 3000, status="down")
    dev(conn, "hyp1.example.lan", "vsphere", last_seen=NOW, status="up")
    normalize(conn)
    assert get_dev(conn, "hyp1")["status"] == "up"


def test_merge_temperature_survives_from_the_duplicate(conn):
    # #40: the unifi row carries the reading; when it merges into a
    # higher-priority row without one, the fact must not vanish
    dev(conn, "sw1", "librenms", last_seen=NOW - 60, role="switch")
    dev(conn, "sw1.example.lan", "unifi", last_seen=NOW, temperature=52.0)
    normalize(conn)
    assert get_dev(conn, "sw1")["temperature"] == 52.0


def test_merge_stale_duplicate_keeps_identity_facts(conn):
    """A device LibreNMS re-creates under its FQDN every poll merges into
    a fresher primary whose port rows carry no addresses (only the firewall
    collector writes those). Identity facts on the older duplicate — ip,
    mac, description — must fill the primary's gaps whatever their age;
    liveness (oper status, speed) still follows the fresher row."""
    old = dev(conn, "fw1", "librenms", last_seen=NOW - 900, role="firewall")
    pdb.upsert_interface(conn, device_id=old, name="vmx3", ip="192.0.2.1/24",
                         mac="00:00:5e:00:53:03", description="mgmt",
                         oper_status="down", speed_bps=1_000_000_000)
    conn.execute("UPDATE interfaces SET last_seen=? WHERE device_id=?", (NOW - 900, old))
    new = dev(conn, "fw1.example.lan", "librenms", last_seen=NOW, role="firewall")
    pdb.upsert_interface(conn, device_id=new, name="vmx3", oper_status="up")
    normalize(conn)
    row = conn.execute(
        "SELECT i.ip, i.mac, i.description, i.oper_status, i.speed_bps FROM interfaces i "
        "JOIN devices d ON d.id = i.device_id WHERE d.name = 'fw1' AND i.name = 'vmx3'"
    ).fetchone()
    assert row["ip"] == "192.0.2.1/24"                 # identity survives
    assert row["mac"] == "00:00:5e:00:53:03"
    assert row["description"] == "mgmt"
    assert row["oper_status"] == "up"                  # liveness: fresher wins
    assert row["speed_bps"] is None                    # older row has no say
    assert conn.execute("SELECT COUNT(*) FROM interfaces WHERE name='vmx3'").fetchone()[0] == 1


def test_merge_refreshes_a_colliding_ports_last_seen(conn):
    """A hypervisor LibreNMS owns gets its ports from vSphere's duplicate
    row each poll. The port rows already on the primary collide by name,
    so the merge must carry the fresher report's time across; otherwise
    the ports keep the time of the first merge forever."""
    owner = dev(conn, "hv1", "librenms", last_seen=NOW, role="hypervisor")
    pdb.upsert_interface(conn, device_id=owner, name="vmk1", ip="198.51.100.10")
    conn.execute("UPDATE interfaces SET last_seen=? WHERE device_id=?",
                 (NOW - 90 * 86400, owner))
    dup = dev(conn, "hv1.example.net", "vsphere", last_seen=NOW, role="hypervisor")
    pdb.upsert_interface(conn, device_id=dup, name="vmk1", ip="198.51.100.10",
                         oper_status="up")
    conn.execute("UPDATE interfaces SET last_seen=? WHERE device_id=?", (NOW, dup))
    normalize(conn)
    row = conn.execute(
        "SELECT i.last_seen, i.oper_status FROM interfaces i JOIN devices d "
        "ON d.id = i.device_id WHERE d.name = 'hv1' AND i.name = 'vmk1'").fetchone()
    assert row["last_seen"] == NOW
    assert row["oper_status"] == "up"


def test_merge_keeps_a_fresher_primary_ports_last_seen(conn):
    """An older duplicate never sets a port's time back."""
    owner = dev(conn, "hv1", "librenms", last_seen=NOW, role="hypervisor")
    pdb.upsert_interface(conn, device_id=owner, name="vmk1", oper_status="up")
    conn.execute("UPDATE interfaces SET last_seen=? WHERE device_id=?", (NOW, owner))
    dup = dev(conn, "hv1.example.net", "vsphere", last_seen=NOW - 900, role="hypervisor")
    pdb.upsert_interface(conn, device_id=dup, name="vmk1", oper_status="down")
    conn.execute("UPDATE interfaces SET last_seen=? WHERE device_id=?", (NOW - 900, dup))
    normalize(conn)
    row = conn.execute(
        "SELECT i.last_seen, i.oper_status FROM interfaces i JOIN devices d "
        "ON d.id = i.device_id WHERE d.name = 'hv1' AND i.name = 'vmk1'").fetchone()
    assert row["last_seen"] == NOW
    assert row["oper_status"] == "up"


def test_merge_keeps_hypervisor_specs_from_the_duplicate(conn):
    """Cores and RAM (#44) are identity facts only vSphere writes; a
    hypervisor LibreNMS also polls merges into the SNMP-owned primary, and
    the fold list must name the new columns or the specs silently vanish
    on every poll — the exact way ip6 once did."""
    prim = dev(conn, "hyp1", "librenms", last_seen=NOW, role="hypervisor")
    dup = dev(conn, "hyp1.example.lan", "vsphere", last_seen=NOW - 60, role="hypervisor")
    conn.execute("UPDATE devices SET cpus=24, mem_bytes=? WHERE id=?", (192 * 2 ** 30, dup))
    normalize(conn)
    row = conn.execute("SELECT cpus, mem_bytes FROM devices WHERE name='hyp1'").fetchone()
    assert (row["cpus"], row["mem_bytes"]) == (24, 192 * 2 ** 30)
    assert conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0] == 1


def test_rename_rewrites_fdb(conn):
    # fdb rows keyed by a raw sysName used to survive the rename and poison
    # inference (phantom unmanaged switches, alias<->canonical self-links)
    dev(conn, "sw1.example.lan", "librenms", last_seen=NOW, role="switch")
    for i in range(3):
        conn.execute("INSERT INTO fdb (device, interface, mac) VALUES (?, ?, ?)",
                     ("sw1.example.lan", "1/0/24", f"02:00:00:00:00:0{i}"))
    normalize(conn)
    devs = {r[0] for r in conn.execute("SELECT DISTINCT device FROM fdb")}
    assert devs == {"sw1"}
    # and the inference that runs on it names the canonical device
    assert get_dev(conn, "unmanaged@sw1:1/0/24") is not None


def test_alias_chain_resolves_transitively(conn):
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES ('oldest', 'mid')")
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES ('mid', 'sw1')")
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    pdb.upsert_link(conn, a_device="oldest", a_interface="1", b_device="x",
                    b_interface="2", source="lldp")
    normalize(conn)
    assert all(r[0] != "oldest" and r[0] != "mid" for r in links(conn))
    assert ("sw1", "1", "x", "2", "lldp") in links(conn)


def test_question_mark_is_not_a_port_identity(conn):
    # an lldp link with a '?' far end on hyp1 must NOT suppress an fdb-uplink
    # on a *different* switch port that also ends at (hyp1, '?')
    for n, r in (("sw-a", "switch"), ("sw-b", "switch"), ("hyp1", "hypervisor")):
        dev(conn, n, "librenms", last_seen=NOW, role=r)
    pdb.upsert_link(conn, a_device="sw-a", a_interface="p1", b_device="hyp1",
                    b_interface="?", source="lldp")
    pdb.upsert_link(conn, a_device="sw-b", a_interface="p7", b_device="hyp1",
                    b_interface="?", source="fdb-uplink")
    normalize(conn)
    assert ("hyp1", "?", "sw-b", "p7", "fdb-uplink") in links(conn)
    # but a real same-port supersede still fires
    pdb.upsert_link(conn, a_device="sw-a", a_interface="p1", b_device="hyp1",
                    b_interface="?", source="fdb-uplink")
    normalize(conn)
    assert ("hyp1", "?", "sw-a", "p1", "fdb-uplink") not in links(conn)


def test_evidence_expires_but_declared_does_not(conn):
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    stale = NOW - EVIDENCE_TTL - 60
    conn.execute("INSERT INTO links (a_device, a_interface, b_device, b_interface, "
                 "source, last_seen) VALUES ('sw1', 'p1', 'gone', 'e0', 'lldp', ?)",
                 (stale,))
    conn.execute("INSERT INTO links (a_device, a_interface, b_device, b_interface, "
                 "source, last_seen) VALUES ('sw1', 'p2', 'kept', 'e0', 'declared', ?)",
                 (stale,))
    dropped = _expire_stale_evidence(conn)
    assert dropped == 1
    assert [r[4] for r in links(conn)] == ["declared"]


def test_stale_inferred_switch_expires(conn):
    stale = NOW - EVIDENCE_TTL - 60
    rid = dev(conn, "unmanaged@sw1:1/0/9", "inference", last_seen=stale,
              role="unmanaged-switch")
    conn.execute("INSERT INTO links (a_device, a_interface, b_device, b_interface, "
                 "source, last_seen) VALUES ('sw1', '1/0/9', 'unmanaged@sw1:1/0/9', "
                 "'?', 'fdb-inference', ?)", (stale,))
    _expire_stale_evidence(conn)
    assert get_dev(conn, "unmanaged@sw1:1/0/9") is None
    assert links(conn) == []


def test_declared_links_prune_when_undeclared(conn):
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    normalize(conn, declared_links=[("sw1", "p1", "nas", "lan1")])
    assert ("nas", "lan1", "sw1", "p1", "declared") in links(conn)
    normalize(conn, declared_links=[])
    assert links(conn) == []


def test_fuse_halves_into_one_cable(conn):
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    dev(conn, "sw2", "librenms", last_seen=NOW, role="switch")
    pdb.upsert_link(conn, a_device="sw1", a_interface="p1", b_device="sw2",
                    b_interface="?", source="lldp")
    pdb.upsert_link(conn, a_device="sw1", a_interface="?", b_device="sw2",
                    b_interface="p9", source="lldp")
    normalize(conn)
    assert links(conn) == [("sw1", "p1", "sw2", "p9", "lldp")]


def test_flood_guard_drops_nonswitch_extras(conn):
    for n, r in (("sw1", "switch"), ("sw2", "switch"), ("hyp1", "hypervisor")):
        dev(conn, n, "librenms", last_seen=NOW, role=r)
    pdb.upsert_link(conn, a_device="sw1", a_interface="p1", b_device="sw2",
                    b_interface="p2", source="lldp")
    pdb.upsert_link(conn, a_device="sw1", a_interface="p1", b_device="hyp1",
                    b_interface="vmnic2", source="lldp")  # flooded artifact
    normalize(conn)
    ls = links(conn)
    assert ("sw1", "p1", "sw2", "p2", "lldp") in ls
    assert all("hyp1" not in (a, b) for a, _, b, _, _ in ls)


def test_inferred_switch_retired_when_port_gains_real_link(conn):
    # a hypervisor's VM MACs, briefly ownerless, spawn a ghost unmanaged
    # switch on the switch port; once the vsphere-hint uplink appears on that
    # same port the ghost must be retired, not linger until the TTL
    for n, r in (("core1", "switch"), ("vmhost1", "hypervisor")):
        dev(conn, n, "librenms", last_seen=NOW, role=r)
    dev(conn, "unmanaged@core1:1/0/3", "inference", last_seen=NOW,
        role="unmanaged-switch")
    conn.execute("INSERT INTO links (a_device, a_interface, b_device, b_interface, "
                 "source, last_seen) VALUES ('core1', '1/0/3', "
                 "'unmanaged@core1:1/0/3', '?', 'fdb-inference', ?)", (NOW,))
    for i in range(3):
        conn.execute("INSERT INTO endpoints (mac, source, device, interface) "
                     "VALUES (?, 'fdb', 'unmanaged@core1:1/0/3', '?')",
                     (f"00:50:56:00:00:0{i}",))
    # vmhost1's uplink lands on the same port
    pdb.upsert_link(conn, a_device="vmhost1", a_interface="vmnic6",
                    b_device="core1", b_interface="1/0/3", source="vsphere-hint")
    normalize(conn)
    assert get_dev(conn, "unmanaged@core1:1/0/3") is None
    assert not any(a == "unmanaged@core1:1/0/3" or b == "unmanaged@core1:1/0/3"
                   for a, _, b, _, _ in links(conn))
    assert ("core1", "1/0/3", "vmhost1", "vmnic6", "vsphere-hint") in links(conn)


def test_lldp_with_unknown_host_port_keeps_the_hints_pnic(conn):
    # a hypervisor whose LLDP port id is a MAC reaches the switch's row as
    # "?"; the hint for the same switch port names the pnic. LLDP wins the
    # port, but the pnic must survive on the LLDP row, not vanish with the
    # hint (#181)
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    hid = dev(conn, "esx1", "vsphere", last_seen=NOW, role="hypervisor")
    for nic in ("vmnic0", "vmnic1"):     # two pnics: no single-port fill
        pdb.upsert_interface(conn, device_id=hid, name=nic)
    pdb.upsert_link(conn, a_device="sw1", a_interface="1/0/1",
                    b_device="esx1", b_interface="?", source="lldp")
    pdb.upsert_link(conn, a_device="esx1", a_interface="vmnic1",
                    b_device="sw1", b_interface="1/0/1", source="vsphere-hint")
    normalize(conn)
    assert links(conn) == [("esx1", "vmnic1", "sw1", "1/0/1", "lldp")]


def test_hint_port_is_not_copied_onto_another_devices_row(conn):
    # the LLDP row's "?" end is a different device: the hint is still
    # superseded, but its pnic says nothing about that device's port
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    dev(conn, "nas1", "librenms", last_seen=NOW, role="server")
    hid = dev(conn, "esx1", "vsphere", last_seen=NOW, role="hypervisor")
    for nic in ("vmnic0", "vmnic1"):
        pdb.upsert_interface(conn, device_id=hid, name=nic)
    pdb.upsert_link(conn, a_device="sw1", a_interface="1/0/1",
                    b_device="nas1", b_interface="?", source="lldp")
    pdb.upsert_link(conn, a_device="esx1", a_interface="vmnic1",
                    b_device="sw1", b_interface="1/0/1", source="vsphere-hint")
    normalize(conn)
    assert links(conn) == [("nas1", "?", "sw1", "1/0/1", "lldp")]


def _host_with_pnics(conn, *nics):
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    dev(conn, "sw2", "librenms", last_seen=NOW, role="switch")
    hid = dev(conn, "esx1", "vsphere", last_seen=NOW, role="hypervisor")
    for nic in nics:
        pdb.upsert_interface(conn, device_id=hid, name=nic)


def _hint(conn, pnic, switch, port, age=0):
    pdb.upsert_link(conn, a_device="esx1", a_interface=pnic,
                    b_device=switch, b_interface=port, source="vsphere-hint")
    conn.execute("UPDATE links SET last_seen = ? WHERE source = 'vsphere-hint' "
                 "AND a_interface = ? AND b_device = ?", (NOW - age, pnic, switch))


def test_a_moved_pnics_old_hint_doesnt_relabel_the_lldp_cable(conn):
    # vmnic0 moved from sw1:1/0/1 to sw2:5 hours ago; its old hint lives
    # on for the hint TTL. It must not name sw1's cable, and the fresh
    # hint that places vmnic0 on sw2 must survive
    _host_with_pnics(conn, "vmnic0", "vmnic1")
    _hint(conn, "vmnic0", "sw1", "1/0/1", age=4 * 3600)
    pdb.upsert_link(conn, a_device="sw1", a_interface="1/0/1",
                    b_device="esx1", b_interface="?", source="lldp")
    _hint(conn, "vmnic0", "sw2", "5")
    normalize(conn)
    assert links(conn) == [("esx1", "?", "sw1", "1/0/1", "lldp"),
                           ("esx1", "vmnic0", "sw2", "5", "vsphere-hint")]


def test_the_freshest_hint_for_a_switch_port_names_its_pnic(conn):
    _host_with_pnics(conn, "vmnic0", "vmnic1", "vmnic2")
    _hint(conn, "vmnic0", "sw1", "1/0/1", age=6 * 3600)
    pdb.upsert_link(conn, a_device="sw1", a_interface="1/0/1",
                    b_device="esx1", b_interface="?", source="lldp")
    _hint(conn, "vmnic1", "sw1", "1/0/1")
    normalize(conn)
    assert links(conn) == [("esx1", "vmnic1", "sw1", "1/0/1", "lldp")]


def test_a_pnic_lldp_already_places_gets_no_second_cable(conn):
    _host_with_pnics(conn, "vmnic0", "vmnic1")
    pdb.upsert_link(conn, a_device="sw1", a_interface="1/0/1",
                    b_device="esx1", b_interface="?", source="lldp")
    pdb.upsert_link(conn, a_device="sw2", a_interface="5",
                    b_device="esx1", b_interface="vmnic0", source="lldp")
    _hint(conn, "vmnic0", "sw1", "1/0/1")
    normalize(conn)
    on_vmnic0 = [l for l in links(conn) if ("esx1", "vmnic0") in (l[:2], l[2:4])]
    assert on_vmnic0 == [("esx1", "vmnic0", "sw2", "5", "lldp")]


def _moved_uplink(conn, *, old_oper, lldp_at, hint_at, host="up", claimed=False):
    """hv1 vmnic3 was cabled to sw-a 1/0/7 (LLDP still reports it, last at
    `lldp_at`); ESXi's hint, last at `hint_at`, places it on sw-b 0/3, where
    the switch's MAC table had only guessed at an uplink from hv1."""
    for name, iface, oper in (("sw-a", "1/0/7", old_oper), ("sw-b", "0/3", "up")):
        sid = dev(conn, name, "librenms", last_seen=NOW, role="switch", status="up")
        pdb.upsert_interface(conn, device_id=sid, name=iface, oper_status=oper)
    hid = dev(conn, "hv1", "vsphere", last_seen=NOW, role="hypervisor", status=host)
    for nic in ("vmnic2", "vmnic3"):
        pdb.upsert_interface(conn, device_id=hid, name=nic, oper_status="up")
    for row, at in ((("sw-a", "1/0/7", "hv1", "vmnic3", "lldp"), lldp_at),
                    (("hv1", "vmnic3", "sw-b", "0/3", "vsphere-hint"), hint_at),
                    (("sw-b", "0/3", "hv1", "?", "fdb-uplink"), NOW)):
        if at is None:
            continue
        pdb.upsert_link(conn, a_device=row[0], a_interface=row[1], b_device=row[2],
                        b_interface=row[3], source=row[4])
        conn.execute("UPDATE links SET last_seen = ? WHERE source = ?", (at, row[4]))
    if claimed:     # LLDP places another device on the hint's port
        dev(conn, "nas1", "librenms", last_seen=NOW, role="server", status="up")
        pdb.upsert_link(conn, a_device="sw-b", a_interface="0/3", b_device="nas1",
                        b_interface="eth0", source="lldp")
    normalize(conn)


def test_a_moved_uplinks_fresher_hint_draws_the_new_cable(conn):
    # #291: the old port is down and LLDP still reports its neighbor; the
    # fresher hint wins, names the NIC, and replaces the fdb-uplink guess
    _moved_uplink(conn, old_oper="down", lldp_at=NOW - 600, hint_at=NOW)
    assert links(conn) == [("hv1", "vmnic3", "sw-b", "0/3", "vsphere-hint")]


def test_without_a_hint_the_moved_uplinks_old_cable_stays(conn):
    _moved_uplink(conn, old_oper="down", lldp_at=NOW, hint_at=None)
    assert links(conn) == [("hv1", "?", "sw-b", "0/3", "fdb-uplink"),
                           ("hv1", "vmnic3", "sw-a", "1/0/7", "lldp")]


def test_lldp_beats_a_conflicting_hint_while_its_port_is_up(conn):
    _moved_uplink(conn, old_oper="up", lldp_at=NOW - 600, hint_at=NOW)
    assert links(conn) == [("hv1", "?", "sw-b", "0/3", "fdb-uplink"),
                           ("hv1", "vmnic3", "sw-a", "1/0/7", "lldp")]


def test_a_hint_older_than_the_lldp_row_moves_nothing(conn):
    _moved_uplink(conn, old_oper="down", lldp_at=NOW, hint_at=NOW - 3600)
    assert links(conn) == [("hv1", "?", "sw-b", "0/3", "fdb-uplink"),
                           ("hv1", "vmnic3", "sw-a", "1/0/7", "lldp")]


def test_a_hint_onto_a_port_another_cable_claims_moves_nothing(conn):
    _moved_uplink(conn, old_oper="down", lldp_at=NOW - 600, hint_at=NOW,
                  claimed=True)
    assert links(conn) == [("hv1", "vmnic3", "sw-a", "1/0/7", "lldp"),
                           ("nas1", "eth0", "sw-b", "0/3", "lldp")]


def test_a_quiet_host_keeps_its_remembered_uplink(conn):
    _moved_uplink(conn, old_oper="down", lldp_at=NOW - 3 * 3600, hint_at=NOW,
                  host="down")
    assert links(conn) == [("hv1", "?", "sw-b", "0/3", "fdb-uplink"),
                           ("hv1", "vmnic3", "sw-a", "1/0/7", "lldp")]


def test_discovered_link_end_resolves_by_canonical_name(conn):
    # LLDP can name a neighbor in a spelling no device row ever had, so no
    # alias exists for it; the end still resolves to the device (#181)
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    dev(conn, "rtr1", "librenms", last_seen=NOW, role="router")
    pdb.upsert_link(conn, a_device="rtr1", a_interface="ge0",
                    b_device="SW1.example.net", b_interface="1/0/1", source="lldp")
    normalize(conn)
    assert links(conn) == [("rtr1", "ge0", "sw1", "1/0/1", "lldp")]


def test_link_ends_by_address_or_version_stay_whole(conn):
    # canonical_name keeps an IP and "ubuntu-22.04" whole, so neither end
    # is folded onto a device named after its first label
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    dev(conn, "192", "librenms", last_seen=NOW, role="server")
    dev(conn, "ubuntu-22", "vsphere", last_seen=NOW, role="vm")
    pdb.upsert_link(conn, a_device="sw1", a_interface="1/0/1",
                    b_device="192.0.2.21", b_interface="eth0", source="lldp")
    pdb.upsert_link(conn, a_device="sw1", a_interface="1/0/2",
                    b_device="ubuntu-22.04", b_interface="eth0", source="lldp")
    normalize(conn)
    ends = {b for _, _, b, _, _ in links(conn)} | {a for a, _, _, _, _ in links(conn)}
    assert {"192.0.2.21", "ubuntu-22.04"} <= ends
    assert not {"192", "ubuntu-22"} & ends


def test_declared_unmanaged_survives_real_link_on_port(conn):
    # an operator-DECLARED unmanaged switch is authoritative — a real link on
    # the port must not retire it
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    normalize(conn, declared_unmanaged=[(None, "sw1", "1/0/5")])
    assert get_dev(conn, "unmanaged@sw1:1/0/5") is not None
    pdb.upsert_link(conn, a_device="sw1", a_interface="1/0/5", b_device="host",
                    b_interface="eth0", source="lldp")
    normalize(conn, declared_unmanaged=[(None, "sw1", "1/0/5")])
    assert get_dev(conn, "unmanaged@sw1:1/0/5") is not None  # declared, kept


def test_kernel_port_macs_identify_the_host_not_a_ghost_switch(conn):
    # ESXi vmkernel MACs land in a switch's FDB. They must resolve to the HOST
    # (one cable, far end unknown — no cable ends on a vSwitch port), never
    # spawn an unmanaged switch, and never appear as a link end themselves.
    dev(conn, "core1", "librenms", last_seen=NOW, role="switch")
    hid = dev(conn, "vmhost1", "vsphere", last_seen=NOW, role="hypervisor")
    for name, mac in (("vmk0", "00:50:56:00:00:01"), ("vmk1", "00:50:56:00:00:02"),
                      ("vmk2", "00:50:56:00:00:03")):
        pdb.upsert_interface(conn, device_id=hid, name=name, mac=mac)
    for mac in ("00:50:56:00:00:01", "00:50:56:00:00:02", "00:50:56:00:00:03"):
        conn.execute("INSERT INTO fdb (device, interface, mac) VALUES ('core1', '1/0/3', ?)",
                     (mac,))
    normalize(conn)
    ls = links(conn)
    assert ls == [("core1", "1/0/3", "vmhost1", "?", "fdb-uplink")], ls
    assert get_dev(conn, "unmanaged@core1:1/0/3") is None


def test_physical_interface_wins_a_shared_mac(conn):
    # ESXi gives vmk0 its backing pnic's MAC; the cable ends on the pnic, and
    # the winner must not depend on row order
    dev(conn, "edge1", "librenms", last_seen=NOW, role="switch")
    hid = dev(conn, "vmhost1", "vsphere", last_seen=NOW, role="hypervisor")
    shared = "00:25:90:00:00:03"
    pdb.upsert_interface(conn, device_id=hid, name="vmk0", mac=shared)
    pdb.upsert_interface(conn, device_id=hid, name="vmnic4", mac=shared)
    conn.execute("INSERT INTO fdb (device, interface, mac) VALUES ('edge1', 'e1/1/26', ?)",
                 (shared,))
    normalize(conn)
    assert ("edge1", "e1/1/26", "vmhost1", "vmnic4", "fdb-uplink") in links(conn)


def test_kernel_link_ends_are_demoted_and_deduped(conn):
    # rows written before this rule (or by a future collector) get healed:
    # both vmk-named ends collapse onto the single '?' cable
    dev(conn, "core1", "librenms", last_seen=NOW, role="switch")
    dev(conn, "vmhost1", "vsphere", last_seen=NOW, role="hypervisor")
    for iface in ("vmk1", "vmk2", "?"):
        conn.execute(
            "INSERT INTO links (a_device, a_interface, b_device, b_interface, "
            "source, last_seen) VALUES ('vmhost1', ?, 'core1', '1/0/3', 'fdb-uplink', ?)",
            (iface, NOW))
    from patchbay.normalize import _demote_kernel_link_ends
    _demote_kernel_link_ends(conn)
    # rows went in through raw SQL, so they keep the side order given here;
    # only upsert_link direction-normalizes
    assert links(conn) == [("vmhost1", "?", "core1", "1/0/3", "fdb-uplink")]


def test_evidence_survives_while_a_device_is_down(conn):
    # a homelab host that is normally powered off (noisy backup server) must
    # keep its place on the map: its silence is explained, so the cable is
    # remembered rather than aged out
    dev(conn, "core1", "librenms", last_seen=NOW, role="switch", status="up")
    dev(conn, "vmhost1", "vsphere", last_seen=NOW, role="hypervisor",
        status="notResponding")
    dev(conn, "sw2", "librenms", last_seen=NOW, role="switch", status="up")
    stale = NOW - EVIDENCE_TTL - 60
    conn.execute("INSERT INTO links (a_device, a_interface, b_device, b_interface, "
                 "source, last_seen) VALUES ('vmhost1', '?', 'core1', '1/0/3', "
                 "'fdb-uplink', ?)", (stale,))
    # ...while stale evidence between two LIVE devices still expires
    conn.execute("INSERT INTO links (a_device, a_interface, b_device, b_interface, "
                 "source, last_seen) VALUES ('core1', 'p9', 'sw2', 'p1', 'lldp', ?)",
                 (stale,))
    dropped = _expire_stale_evidence(conn)
    remaining = [(a, b) for a, _, b, _, _ in links(conn)]
    assert ("vmhost1", "core1") in remaining
    assert ("core1", "sw2") not in remaining
    assert dropped == 1


def test_alias_rewrite_keeps_the_fresh_timestamp(conn):
    # librenms names a host by FQDN, so every poll re-inserts the alias row;
    # renaming it onto the canonical row must carry the fresh sighting over,
    # or the survivor ages out while the link is being reported the whole time
    dev(conn, "edge1", "librenms", last_seen=NOW, role="switch")
    dev(conn, "vmhost2", "vsphere", last_seen=NOW, role="hypervisor", status="up")
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES ('vmhost2.example.lan', 'vmhost2')")
    stale = NOW - 3600
    conn.execute("INSERT INTO links (a_device, a_interface, b_device, b_interface, "
                 "source, last_seen) VALUES ('edge1', 'p1', 'vmhost2', 'vmnic4', 'lldp', ?)",
                 (stale,))
    pdb.upsert_link(conn, a_device="edge1", a_interface="p1",
                    b_device="vmhost2.example.lan", b_interface="vmnic4", source="lldp")
    normalize(conn)
    rows = conn.execute("SELECT last_seen FROM links WHERE b_device='vmhost2'").fetchall()
    assert len(rows) == 1
    assert rows[0]["last_seen"] > stale, "canonical row kept the stale timestamp"


def test_down_port_mac_residue_is_not_evidence(conn):
    # a MAC table on a down port is residue that hasn't aged out; inferring
    # from it invents links (and switches) for cables nothing can see
    sid = dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    pdb.upsert_interface(conn, device_id=sid, name="p1", oper_status="down")
    for i in range(4):
        conn.execute("INSERT INTO fdb (device, interface, mac) VALUES ('sw1', 'p1', ?)",
                     (f"02:00:00:00:00:0{i}",))
    normalize(conn)
    assert get_dev(conn, "unmanaged@sw1:p1") is None
    assert links(conn) == []


def test_intermittent_hint_outlives_the_default_ttl(conn):
    # vsphere-hint is only reported for ~60s after each CDP advertisement
    dev(conn, "core1", "librenms", last_seen=NOW, role="switch", status="up")
    dev(conn, "vmhost2", "vsphere", last_seen=NOW, role="hypervisor", status="up")
    conn.execute("INSERT INTO links (a_device, a_interface, b_device, b_interface, "
                 "source, last_seen) VALUES ('vmhost2', 'vmnic2', 'core1', '1/0/4', "
                 "'vsphere-hint', ?)", (NOW - EVIDENCE_TTL - 600,))
    _expire_stale_evidence(conn)
    assert len(links(conn)) == 1, "an intermittent hint was expired too early"


def test_declared_and_discovered_same_cable_is_one_edge(conn):
    # declaring a cable that LLDP also reports must not double the edge; the
    # live report wins while it lasts, and the declaration returns when it stops
    dev(conn, "edge1", "librenms", last_seen=NOW, role="switch", status="up")
    dev(conn, "vmhost1", "vsphere", last_seen=NOW, role="hypervisor", status="up")
    pdb.upsert_link(conn, a_device="edge1", a_interface="e1/1/26",
                    b_device="vmhost1", b_interface="vmnic4", source="lldp")
    decl = [("edge1", "e1/1/26", "vmhost1", "vmnic4")]
    normalize(conn, declared_links=decl)
    assert links(conn) == [("edge1", "e1/1/26", "vmhost1", "vmnic4", "lldp")]
    # host powers off, LLDP stops being reported and ages out -> declaration
    # carries the cable on its own
    conn.execute("DELETE FROM links WHERE source='lldp'")
    normalize(conn, declared_links=decl)
    assert links(conn) == [("edge1", "e1/1/26", "vmhost1", "vmnic4", "declared")]


def test_discovery_beats_a_stale_declaration_and_reports_it(conn):
    # a port carries one cable: when live discovery contradicts a declaration,
    # the observation wins and the operator is told their .env is out of date
    for n in ("core1", "edge1"):
        dev(conn, n, "librenms", last_seen=NOW, role="switch", status="up")
    dev(conn, "vmhost1", "vsphere", last_seen=NOW, role="hypervisor", status="up")
    dev(conn, "vmhost2", "vsphere", last_seen=NOW, role="hypervisor", status="up")
    pdb.upsert_link(conn, a_device="core1", a_interface="1/0/14",
                    b_device="vmhost2", b_interface="vmnic5", source="lldp")
    normalize(conn, declared_links=[("core1", "1/0/14", "vmhost1", "vmnic3")])
    ls = links(conn)
    assert ("core1", "1/0/14", "vmhost2", "vmnic5", "lldp") in ls
    assert not any(s == "declared" for *_, s in ls), "stale declaration survived"
    notes = json.loads(pdb.get_state(conn, "declaration_conflicts"))
    assert any("vmhost2" in n and "1/0/14" in n for n in notes), notes


# --- #549: a stale row to a removed device vs a declared cable -------------

MOVED = [("sw2", "p1", "host1", "nic0")]


def _moved_cable(conn, *, host="down", age=3 * 86400, other="host1"):
    """sw1 reported `other`:nic0 on p1, the row is `age` old, and the
    operator declared host1:nic0 on sw2:p1 (#549)."""
    for n in ("sw1", "sw2"):
        dev(conn, n, "librenms", last_seen=NOW, role="switch", status="up")
    dev(conn, "host1", "vsphere", last_seen=NOW, role="hypervisor", status=host)
    if other != "host1":
        dev(conn, other, "vsphere", last_seen=NOW, role="hypervisor", status="up")
    pdb.upsert_link(conn, a_device="sw1", a_interface="p1",
                    b_device=other, b_interface="nic0", source="lldp")
    conn.execute("UPDATE links SET last_seen = ?", (pdb.now() - age,))


def _conflicts(conn):
    return json.loads(pdb.get_state(conn, "declaration_conflicts"))


@pytest.mark.parametrize("removed", ["by-collector", "before-the-fix"])
def test_a_stale_row_to_a_removed_switch_leaves_a_declared_cable(conn, clean_env, removed):
    # host1 is off, so its old row from sw1 outlived the TTL. The operator
    # moved the cable to sw2, declared it, and removed sw1: the row can't
    # be drawn, and it must not drop the declaration
    from patchbay.normalize import forget_links
    _moved_cable(conn)
    normalize(conn)
    assert links(conn) == [("host1", "nic0", "sw1", "p1", "lldp")]   # quiet: kept
    conn.execute("DELETE FROM devices WHERE name = 'sw1'")
    if removed == "by-collector":
        forget_links(conn, ["sw1"])
    normalize(conn, declared_links=MOVED)
    assert links(conn) == [("host1", "nic0", "sw2", "p1", "declared")]
    assert _conflicts(conn) == []
    # and the declaration keeps standing on later polls, on the map too
    normalize(conn, declared_links=MOVED)
    assert links(conn) == [("host1", "nic0", "sw2", "p1", "declared")]
    assert _conflicts(conn) == []
    from patchbay.config import load_settings
    from patchbay.web import build_topology_graph
    assert [(e["source"], e["target"], e["evidence"]) for e in
            build_topology_graph(conn, load_settings(), peaks=False)["links"]] \
        in ([("host1", "sw2", "declared")], [("sw2", "host1", "declared")])


def test_a_current_row_to_a_removed_switch_goes_with_it(conn):
    # host1 is up and the row is minutes old, but sw1 is gone: its rows
    # went with it, and the declaration stands
    from patchbay.normalize import forget_links
    _moved_cable(conn, host="up", age=60)
    conn.execute("DELETE FROM devices WHERE name = 'sw1'")
    forget_links(conn, ["sw1"])
    normalize(conn, declared_links=MOVED)
    assert links(conn) == [("host1", "nic0", "sw2", "p1", "declared")]
    assert _conflicts(conn) == []


def test_a_live_switchs_report_of_an_unmonitored_neighbor_still_wins(conn):
    # sw2:p1 hears a neighbor that patchbay has no device for (a chassis
    # MAC here). The report is current, so the declaration is the stale half
    _moved_cable(conn, host="up", age=60)
    pdb.upsert_link(conn, a_device="sw2", a_interface="p1",
                    b_device="02:00:00:00:05:49", b_interface="?", source="lldp")
    normalize(conn, declared_links=MOVED)
    assert not any(s == "declared" for *_, s in links(conn))
    assert any("sw2:p1" in n and "02:00:00:00:05:49" in n for n in _conflicts(conn))


def test_a_dropped_declaration_supersedes_no_quiet_row(conn):
    # sw2:p1 is reported going to host2 now, so the declaration is dropped,
    # and host1's remembered row from sw1 stays: nothing replaced it
    _moved_cable(conn)
    dev(conn, "host2", "vsphere", last_seen=NOW, role="hypervisor", status="up")
    pdb.upsert_link(conn, a_device="sw2", a_interface="p1",
                    b_device="host2", b_interface="nic0", source="lldp")
    # host1's end first, so the row is up for superseding before the
    # observation on sw2:p1 drops the declaration
    normalize(conn, declared_links=[("host1", "nic0", "sw2", "p1")])
    assert links(conn) == [("host1", "nic0", "sw1", "p1", "lldp"),
                           ("host2", "nic0", "sw2", "p1", "lldp")]
    assert any("sw2:p1" in n and "host2" in n for n in _conflicts(conn))


def test_a_declaration_to_no_device_supersedes_no_quiet_row(conn):
    # a typo in the far end must not erase the only memory of the cable
    _moved_cable(conn)
    normalize(conn, declared_links=[("sw1", "p1", "hots1", "?")])
    assert ("host1", "nic0", "sw1", "p1", "lldp") in links(conn)


def test_a_quiet_hosts_old_row_gives_way_to_a_declaration(conn):
    # sw1 still exists. The row is memory from before host1 went off, and
    # the declaration is newer: it stands, and the port draws one cable
    _moved_cable(conn)
    normalize(conn, declared_links=MOVED)
    assert links(conn) == [("host1", "nic0", "sw2", "p1", "declared")]
    assert _conflicts(conn) == []


def test_a_quiet_hosts_old_row_stays_without_a_declaration_against_it(conn):
    # the quiet-end exemption still keeps a row whose ends are both devices
    _moved_cable(conn)
    normalize(conn, declared_links=[("sw2", "p2", "host1", "nic1")])
    assert ("host1", "nic0", "sw1", "p1", "lldp") in links(conn)
    assert ("host1", "nic1", "sw2", "p2", "declared") in links(conn)
    assert _conflicts(conn) == []


def test_a_quiet_hosts_row_to_a_removed_switch_expires(conn):
    # with no declaration at all, the row goes once sw1 does
    _moved_cable(conn)
    conn.execute("DELETE FROM devices WHERE name = 'sw1'")
    normalize(conn)
    assert links(conn) == []


@pytest.mark.parametrize("host", ["up", "down"])
def test_a_current_row_from_a_live_switch_still_beats_a_wrong_declaration(conn, host):
    # the cable is still on sw1 and sw1 reports it now: the observation
    # wins, whether or not host1 is up
    _moved_cable(conn, host=host, age=60)
    normalize(conn, declared_links=MOVED)
    assert links(conn) == [("host1", "nic0", "sw1", "p1", "lldp")]
    assert any("host1:nic0" in n and "sw1:p1" in n for n in _conflicts(conn))


def test_a_current_row_to_another_device_on_the_declared_switch_port_wins(conn):
    # sw2:p1 is reported going to host2, so the declaration that puts host1
    # there is the stale half
    _moved_cable(conn, host="up", age=60, other="host2")
    conn.execute("DELETE FROM links")
    pdb.upsert_link(conn, a_device="sw2", a_interface="p1",
                    b_device="host2", b_interface="nic0", source="lldp")
    normalize(conn, declared_links=MOVED)
    assert links(conn) == [("host2", "nic0", "sw2", "p1", "lldp")]
    assert any("sw2:p1" in n and "host2" in n for n in _conflicts(conn))


def test_a_row_past_its_ttl_with_no_quiet_end_decides_nothing(conn):
    # both ends up and the row unreported for longer than the TTL: it
    # expires this pass, so it can't drop the declaration on its way out
    _moved_cable(conn, host="up", age=EVIDENCE_TTL + 600)
    normalize(conn, declared_links=MOVED)
    assert links(conn) == [("host1", "nic0", "sw2", "p1", "declared")]
    assert _conflicts(conn) == []


def test_forget_links_keeps_declared_rows_and_devices_that_exist(conn):
    from patchbay.normalize import forget_links
    _moved_cable(conn, host="up", age=60)
    pdb.upsert_link(conn, a_device="sw2", a_interface="p9",
                    b_device="gone1", b_interface="eth0", source="lldp")
    pdb.upsert_link(conn, a_device="sw2", a_interface="p8",
                    b_device="gone1", b_interface="eth1", source="declared")
    forget_links(conn, ["gone1", "sw1"])     # sw1 still exists
    assert links(conn) == [("gone1", "eth1", "sw2", "p8", "declared"),
                           ("host1", "nic0", "sw1", "p1", "lldp")]


def _cables(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT a_device, a_interface, b_device, b_interface FROM known_cables "
        "ORDER BY a_device, a_interface")]


@pytest.mark.parametrize("name, host", [
    ("nas1-st.example.net", "nas1"), ("NAS1-ST.example.net.", "nas1"),
    ("nas1-st", "nas1"),                 # the alias without its domain
    ("nas1-st.other.example", "nas1-st"),    # another domain, another host
    ("bmc7", "hyp1"), ("bmc7.example.net", "hyp1"),
    ("web", "web"),                      # two aliases with a domain disagree
    ("web.a.example.net", "proxy1"), ("web.b.example.net", "proxy2"),
    ("core1", "core1"),                  # a device's own name
    ("core1.mgmt.example.net", "bmc1"),
    ("proxy1", "proxy1"),                # another alias's target
    ("", ""), (None, ""),
])
def test_one_rule_resolves_an_alias_with_or_without_its_domain(conn, name, host):
    # #257: the maps, find, and the device page read names through this
    from patchbay.normalize import Aliases
    pdb.upsert_device(conn, name="core1", source="test", role="switch")
    conn.executemany("INSERT INTO aliases (alias, canonical) VALUES (?, ?)", [
        ("Nas1-st.example.net", "nas1"), ("BMC7", "hyp1"),
        ("web.a.example.net", "proxy1"), ("web.b.example.net", "proxy2"),
        ("core1.mgmt.example.net", "bmc1"), ("proxy1.example.net", "nas1")])
    assert Aliases(conn).host(name) == host


@pytest.mark.parametrize("records, short_is_the_alias", [
    ([("web.b.example.net", None)], False),                  # taken, whatever the MAC
    ([("web", None)], True),                                 # may be the alias's host
    ([("web", "02:00:00:00:0a:01")], True),
    ([("web", "02:00:00:00:0a:01"), ("web.a.example.net", "02:00:00:00:0a:02")], False),
    ([("web", "02:00:00:00:0a:01"), ("web.a.example.net", None)], True),
    ([("web", "00:00:00:00:00:00"), ("web.a.example.net", "02:00:00:00:0a:02")], True),
])
def test_an_aliases_short_form_takes_no_host_that_ipam_records(conn, records, short_is_the_alias):
    from patchbay.normalize import Aliases
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES ('web.a.example.net', 'nas1')")
    conn.executemany("INSERT INTO ipam_addresses (ip, hostname, mac) VALUES (?, ?, ?)",
                     [(f"203.0.113.{i}", *r) for i, r in enumerate(records)])
    assert Aliases(conn).host("web") == ("nas1" if short_is_the_alias else "web")


def test_aliases_that_differ_only_in_case(conn):
    from patchbay.normalize import Aliases
    conn.executemany("INSERT INTO aliases (alias, canonical) VALUES (?, ?)",
                     [("Lab.example.net", "core1"), ("lab.example.net", "hyp1")])
    a = Aliases(conn)
    assert a.as_written("Lab.example.net") == "core1"
    assert a.as_written("lab.example.net") == "hyp1"
    assert a.as_written("LAB.example.net") is None


CLONE, BMC = "02:00:00:00:0a:01", "02:00:00:00:0a:02"


@pytest.mark.parametrize("reported, short_is_the_alias", [
    ([(BMC, "web.mgmt.example.net")], True),
    ([(CLONE, "web")], True),                                  # may be the alias's host
    ([(BMC, "web.mgmt.example.net"), (BMC, "web")], True),     # two names of one MAC
    ([(BMC, "Web.mgmt.example.net"), (CLONE, "WEB")], False),
    ([(CLONE, "web.lan")], False),                             # the short name is taken
    ([(CLONE, "web.04")], True),                               # no domain: another name
])
@pytest.mark.parametrize("table", ["endpoints", "address_sightings"])
def test_an_aliases_short_form_takes_no_host_known_by_its_mac(
        conn, reported, short_is_the_alias, table):
    from patchbay.normalize import Aliases
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES "
                 "('web.mgmt.example.net', 'web-bmc')")
    for i, (mac, name) in enumerate(reported):
        if table == "endpoints" and i == 0:
            pdb.upsert_endpoint(conn, mac=mac, source="test", hostname=name)
        else:
            pdb.save_sightings(conn, source=f"test{i}", kind="lease",
                               rows=[(mac, "192.0.2.50", name)])
    a = Aliases(conn)
    assert a.host("web") == ("web-bmc" if short_is_the_alias else "web")
    assert a.host("web.mgmt.example.net") == "web-bmc"


def test_declared_link_ends_resolve_through_aliases_and_domains(conn):
    # a declaration naming a device by FQDN, case, or alias draws the cable to
    # that device, and its link-down memory keeps one first sighting (#126)
    dev(conn, "core1", "librenms", last_seen=NOW, role="switch", status="up")
    dev(conn, "core1.lab.example", "unifi", last_seen=NOW, role="switch")
    dev(conn, "nas1", "vsphere", last_seen=NOW, role="hypervisor", status="up")
    dev(conn, "edge1", "librenms", last_seen=NOW, role="switch", status="up")
    decl = [("core1.lab.example", "1/0/5", "NAS1", "eth0"),
            ("old-edge", "1/0/6", "core1", "1/0/1")]
    seen = set()
    for _ in range(3):
        normalize(conn, {"old-edge": "edge1"}, declared_links=decl)
        seen.add(conn.execute("SELECT first_seen FROM known_cables "
                              "WHERE b_device = 'nas1'").fetchone()[0])
    assert links(conn) == [("core1", "1/0/1", "edge1", "1/0/6", "declared"),
                           ("core1", "1/0/5", "nas1", "eth0", "declared")]
    assert _cables(conn) == [("core1", "1/0/1", "edge1", "1/0/6"),
                             ("core1", "1/0/5", "nas1", "eth0")]
    assert len(seen) == 1, "the known-cables record reset"


def test_a_declared_name_resolves_by_the_maps_rule_last(conn):
    # #257: a name that is a device's, or an alias as entered, comes first
    from patchbay.normalize import declared_name_resolver
    for name in ("core1", "hyp1"):
        dev(conn, name, "librenms", last_seen=NOW)
    conn.executemany("INSERT INTO aliases (alias, canonical) VALUES (?, ?)", [
        ("h-st.example.net", "h-old"), ("h-old", "hyp1"), ("BMC7", "hyp1"),
        ("core1.mgmt.example.net", "hyp1")])
    resolve = declared_name_resolver(conn)
    assert {n: resolve(n) for n in ("h-st", "H-ST", "bmc7", "core1", "Core1", "tv",
                                    "h-st.other.example")} == {
        "h-st": "hyp1", "H-ST": "hyp1", "bmc7": "hyp1", "core1": "core1",
        "Core1": "core1", "tv": "tv", "h-st.other.example": "h-st.other.example"}


def test_declared_unmanaged_and_vlan_filter_resolve_device_names(conn):
    dev(conn, "core1", "librenms", last_seen=NOW, role="switch", status="up")
    dev(conn, "edge1", "librenms", last_seen=NOW, role="switch", status="up")
    pdb.upsert_link(conn, a_device="core1", a_interface="1/0/2",
                    b_device="edge1", b_interface="p1", source="lldp")
    conn.executemany("INSERT INTO device_vlans (device, vid, source) VALUES (?, ?, ?)",
                     [("core1", v, "librenms") for v in (10, 20, 30)])
    # two spellings of one port pass the VLANs of both
    normalize(conn, declared_unmanaged=[(None, "Core1.lab.example", "1/0/9")],
              vlan_filters={("edge1.lab.example", "p1"): {10},
                            ("EDGE1", "p1"): {20}})
    assert get_dev(conn, "unmanaged@core1:1/0/9") is not None
    assert get_dev(conn, "unmanaged@Core1.lab.example:1/0/9") is None
    assert {r[0] for r in conn.execute(
        "SELECT vid FROM device_vlans WHERE device = 'edge1'")} == {10, 20}


def test_declared_link_keeps_a_parallel_cable_between_the_pair(conn):
    # only the '?' evidence of the declared cable gives way to it; a second
    # cable between the same two devices, on another port, stays (#126)
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch", status="up")
    dev(conn, "nas1", "phpipam", last_seen=NOW, role="server", status="up")
    pdb.upsert_link(conn, a_device="sw1", a_interface="6",
                    b_device="nas1", b_interface="?", source="lldp")
    pdb.upsert_link(conn, a_device="sw1", a_interface="5",
                    b_device="nas1", b_interface="?", source="fdb-uplink")
    for _ in range(2):
        normalize(conn, declared_links=[("sw1", "5", "nas1", "eth0")])
    assert links(conn) == [("nas1", "?", "sw1", "6", "lldp"),
                           ("nas1", "eth0", "sw1", "5", "declared")]
    assert _cables(conn) == [("nas1", "?", "sw1", "6"), ("nas1", "eth0", "sw1", "5")]


def test_name_only_declaration_is_the_cable_lldp_reports(conn):
    # "edge1:e1/1/24=tv" and LLDP's edge1:e1/1/24 <-> tv:eth0 are one cable:
    # one edge and one known-cables row, and the declaration returns when
    # discovery goes quiet (#126)
    dev(conn, "edge1", "librenms", last_seen=NOW, role="switch", status="up")
    dev(conn, "tv", "phpipam", last_seen=NOW, role="host", status="up")
    decl = [("edge1", "e1/1/24", "tv", "?")]
    normalize(conn, declared_links=decl)
    assert _cables(conn) == [("edge1", "e1/1/24", "tv", "?")]
    pdb.upsert_link(conn, a_device="edge1", a_interface="e1/1/24",
                    b_device="tv", b_interface="eth0", source="lldp")
    normalize(conn, declared_links=decl)
    assert links(conn) == [("edge1", "e1/1/24", "tv", "eth0", "lldp")]
    assert _cables(conn) == [("edge1", "e1/1/24", "tv", "eth0")]
    assert json.loads(pdb.get_state(conn, "declaration_conflicts")) == []
    # the declaration stands in with the port discovery reported, so it
    # stays the same cable
    conn.execute("DELETE FROM links WHERE source = 'lldp'")
    normalize(conn, declared_links=decl)
    assert links(conn) == [("edge1", "e1/1/24", "tv", "eth0", "declared")]
    assert _cables(conn) == [("edge1", "e1/1/24", "tv", "eth0")]


def test_name_only_declaration_lets_go_of_a_moved_cables_port(conn):
    # tv learned as tv:eth0 behind edge1:e1/1/24, then moved to edge2:5 with
    # the declaration left as it was: tv:eth0 is edge2's cable now, so the
    # declaration falls back to tv:? instead of claiming it twice (#126)
    for n in ("edge1", "edge2"):
        dev(conn, n, "librenms", last_seen=NOW, role="switch", status="up")
    dev(conn, "tv", "phpipam", last_seen=NOW, role="host", status="up")
    decl = [("edge1", "e1/1/24", "tv", "?")]
    pdb.upsert_link(conn, a_device="edge1", a_interface="e1/1/24",
                    b_device="tv", b_interface="eth0", source="lldp")
    normalize(conn, declared_links=decl)
    assert _cables(conn) == [("edge1", "e1/1/24", "tv", "eth0")]
    conn.execute("UPDATE links SET last_seen = ? WHERE source = 'lldp'",
                 (NOW - EVIDENCE_TTL - 60,))
    pdb.upsert_link(conn, a_device="edge2", a_interface="5",
                    b_device="tv", b_interface="eth0", source="lldp")
    for _ in range(2):
        normalize(conn, declared_links=decl)
    assert links(conn) == [("edge1", "e1/1/24", "tv", "?", "declared"),
                           ("edge2", "5", "tv", "eth0", "lldp")]
    assert _cables(conn) == [("edge1", "e1/1/24", "tv", "?"),
                             ("edge2", "5", "tv", "eth0")]


def test_removed_seed_alias_is_retired(conn):
    # removing a PATCHBAY_ALIASES entry stops the rewrite; aliases the
    # identity rule wrote are not the operator's to retire (#126)
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch", status="up")
    dev(conn, "sw1.lan", "unifi", last_seen=NOW, role="switch")
    dev(conn, "nas2", "vsphere", last_seen=NOW, role="hypervisor", status="up")
    lldp = dict(a_device="sw1", a_interface="7", b_device="nas1",
                b_interface="eth0", source="lldp")
    normalize(conn, {"nas1": "nas2"})
    assert dict(conn.execute("SELECT alias, kind FROM aliases")) == \
        {"nas1": "seed", "sw1.lan": "merge"}
    # an unreadable declaration set retires nothing
    normalize(conn, {}, prune_declared=False)
    assert conn.execute("SELECT 1 FROM aliases WHERE alias = 'nas1'").fetchone()
    normalize(conn, {})
    assert dict(conn.execute("SELECT alias, canonical FROM aliases")) == \
        {"sw1.lan": "sw1"}
    pdb.upsert_link(conn, **lldp)
    normalize(conn, {})
    assert links(conn) == [("nas1", "eth0", "sw1", "7", "lldp")]


def test_aliases_gain_their_kind_on_upgrade(tmp_path):
    # #562: a database from before the kind column keeps every alias with
    # its meaning: a seeded row is a seed, a row named for a serial a device
    # reports is a serial, and the rest are merges
    import sqlite3
    c = sqlite3.connect(str(tmp_path / "old.db"))
    c.row_factory = sqlite3.Row
    pdb.init(c)
    c.executescript(
        "DROP TABLE aliases;"
        "CREATE TABLE aliases (alias TEXT PRIMARY KEY, canonical TEXT NOT NULL, "
        "seeded INTEGER NOT NULL DEFAULT 0  -- 1 = from PATCHBAY_ALIASES (#126)\n);")
    c.executemany("INSERT INTO aliases VALUES (?, ?, ?)",
                  [("nas1", "nas2", 1), ("sw1.lan", "sw1", 0),
                   ("SN-1", "sw1", 0), ("SN-GONE", "sw9", 0), ("SN-2", "nas2", 1)])
    dev(c, "sw1", "librenms", last_seen=NOW, role="switch", serial="SN-1")
    dev(c, "nas2", "vsphere", last_seen=NOW, role="hypervisor", serial="SN-2")
    c.commit()
    pdb.init(c)
    pdb.init(c)  # idempotent
    assert [r[1] for r in c.execute("PRAGMA table_info(aliases)")] == \
        ["alias", "canonical", "kind"]
    assert [tuple(r) for r in c.execute(
        "SELECT alias, canonical, kind FROM aliases ORDER BY alias")] == \
        [("SN-1", "sw1", "serial"), ("SN-2", "nas2", "seed"),
         ("SN-GONE", "sw9", "merge"), ("nas1", "nas2", "seed"),
         ("sw1.lan", "sw1", "merge")]
    normalize(c, {"nas1": "nas2", "SN-2": "nas2"})
    normalize(c, {})
    assert dict(c.execute("SELECT alias, kind FROM aliases")) == \
        {"sw1.lan": "merge", "SN-1": "serial", "SN-2": "serial",
         "SN-GONE": "merge"}
    c.close()


def test_alias_kind_migration_yields_to_a_process_that_finished_it(monkeypatch):
    # #562: a second process that rebuilt the table while this one waited
    # for the lock leaves it as that process wrote it
    import sqlite3
    c = sqlite3.connect(":memory:")
    pdb.init(c)
    c.execute("INSERT INTO aliases (alias, canonical, kind) VALUES ('a', 'b', 'seed')")
    c.commit()
    real, calls = pdb._alias_columns, []

    def stale_first(conn):
        calls.append(1)
        cols = real(conn)
        return cols - {"kind"} if len(calls) == 1 else cols

    monkeypatch.setattr(pdb, "_alias_columns", stale_first)
    pdb._mark_alias_kinds(c)
    assert len(calls) == 2 and not c.in_transaction
    assert c.execute("SELECT alias, canonical, kind FROM aliases").fetchall() == \
        [("a", "b", "seed")]


def test_alias_kind_migration_rolls_back_whole(tmp_path, monkeypatch):
    # #562: a start that fails partway leaves the old table as it was
    import sqlite3
    c = sqlite3.connect(str(tmp_path / "old.db"))
    pdb.init(c)
    c.executescript(
        "DROP TABLE aliases;"
        "CREATE TABLE aliases (alias TEXT PRIMARY KEY, canonical TEXT NOT NULL, "
        "seeded INTEGER NOT NULL DEFAULT 0);"
        "INSERT INTO aliases VALUES ('nas1', 'nas2', 1);")

    class Boom(sqlite3.Connection):
        def execute(self, sql, *a):
            if sql.startswith("DROP TABLE aliases"):
                raise sqlite3.OperationalError("boom")
            return super().execute(sql, *a)

    c.close()
    b = sqlite3.connect(str(tmp_path / "old.db"), factory=Boom)
    with pytest.raises(sqlite3.OperationalError):
        pdb._mark_alias_kinds(b)
    assert [r[1] for r in b.execute("PRAGMA table_info(aliases)")] == \
        ["alias", "canonical", "seeded"]
    assert b.execute("SELECT * FROM aliases").fetchall() == [("nas1", "nas2", 1)]
    assert not b.execute("SELECT 1 FROM sqlite_master "
                         "WHERE name = 'aliases_migrate'").fetchone()
    b.close()


def test_port_description_disagreement_is_reported_not_enforced(conn):
    # a description can be the stale half, so nothing is dropped — but say so
    sid = dev(conn, "core1", "librenms", last_seen=NOW, role="switch", status="up")
    dev(conn, "vmhost1", "vsphere", last_seen=NOW, role="hypervisor", status="up")
    dev(conn, "vmhost2", "vsphere", last_seen=NOW, role="hypervisor", status="up")
    pdb.upsert_interface(conn, device_id=sid, name="1/0/14",
                         description="vmhost2 vmnic5", oper_status="up")
    normalize(conn, declared_links=[("core1", "1/0/14", "vmhost1", "vmnic3")])
    assert ("core1", "1/0/14", "vmhost1", "vmnic3", "declared") in links(conn)
    notes = json.loads(pdb.get_state(conn, "declaration_conflicts"))
    assert any("port description" in n for n in notes), notes


def test_agreeing_declaration_and_description_are_quiet(conn):
    sid = dev(conn, "core1", "librenms", last_seen=NOW, role="switch", status="up")
    dev(conn, "vmhost1", "vsphere", last_seen=NOW, role="hypervisor", status="up")
    pdb.upsert_interface(conn, device_id=sid, name="1/0/3",
                         description="vmhost1 vmnic6", oper_status="up")
    normalize(conn, declared_links=[("core1", "1/0/3", "vmhost1", "vmnic6")])
    assert json.loads(pdb.get_state(conn, "declaration_conflicts")) == []


def test_mirror_destination_macs_are_not_evidence(conn):
    # a SPAN destination transmits copies of other ports' traffic. Every MAC
    # the switch reports there belongs somewhere else, so inferring from them
    # hangs a phantom switch off the probe port.
    sid = dev(conn, "sw1", "librenms", last_seen=NOW, role="switch", status="up")
    pdb.upsert_interface(conn, device_id=sid, name="1/0/14", oper_status="up")
    conn.execute("INSERT INTO port_roles (device, interface, role, detail, source) "
                 "VALUES ('sw1', '1/0/14', 'monitor-dst', 'session 1 mirrors vlan 1', "
                 "'oxidized')")
    for i in range(6):
        conn.execute("INSERT INTO fdb (device, interface, mac) VALUES "
                     "('sw1', '1/0/14', ?)", (f"02:00:00:00:00:0{i}",))
    normalize(conn)
    assert get_dev(conn, "unmanaged@sw1:1/0/14") is None
    assert links(conn) == []


def test_mirror_destination_still_takes_a_declaration(conn):
    # nothing can discover what a probe port is plugged into, so the operator's
    # declaration is the only possible answer and must survive
    sid = dev(conn, "sw1", "librenms", last_seen=NOW, role="switch", status="up")
    dev(conn, "hyp1", "vsphere", last_seen=NOW, role="hypervisor", status="up")
    pdb.upsert_interface(conn, device_id=sid, name="1/0/14", oper_status="up")
    conn.execute("INSERT INTO port_roles (device, interface, role, detail, source) "
                 "VALUES ('sw1', '1/0/14', 'monitor-dst', 'session 1', 'oxidized')")
    normalize(conn, declared_links=[("sw1", "1/0/14", "hyp1", "vmnic5")])
    assert links(conn) == [("hyp1", "vmnic5", "sw1", "1/0/14", "declared")]
    assert json.loads(pdb.get_state(conn, "declaration_conflicts")) == []


def test_portgroup_vlan_reaches_the_guest_interface(conn):
    # a firewall VM can't see its own 802.1Q tags — the vSwitch adds and strips
    # them. The hypervisor knows, and the MAC joins the two views.
    fid = dev(conn, "fw1", "opnsense", last_seen=NOW, role="firewall", status="up")
    pdb.upsert_interface(conn, device_id=fid, name="vmx1", mac="00:50:56:00:00:01")
    pdb.upsert_interface(conn, device_id=fid, name="vmx2", mac="00:50:56:00:00:02")
    conn.execute("INSERT INTO vnic_vlans (mac, vid, portgroup, source) VALUES "
                 "('00:50:56:00:00:01', 299, 'Xternal 299', 'vsphere')")
    conn.execute("INSERT INTO vnic_vlans (mac, vid, portgroup, source) VALUES "
                 "('00:50:56:00:00:02', 4095, 'Trunk', 'vsphere')")
    conn.execute("INSERT INTO vlans (vid, source) VALUES (13, 'x'), (24, 'x')")
    normalize(conn)
    rows = {(r["interface"], r["vid"], r["tagged"]) for r in conn.execute(
        "SELECT interface, vid, tagged FROM port_vlans WHERE device='fw1'")}
    assert ("vmx1", 299, 0) in rows           # VST: the vSwitch tags for it
    assert ("vmx2", 13, 1) in rows and ("vmx2", 24, 1) in rows   # VGT trunk


def test_config_vlans_outrank_the_hypervisor(conn):
    # where a switch's own config describes the port, that wins; the port group
    # only fills silence
    sid = dev(conn, "sw1", "librenms", last_seen=NOW, role="switch", status="up")
    pdb.upsert_interface(conn, device_id=sid, name="1/0/1", mac="00:50:56:00:00:09")
    conn.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                 "VALUES ('sw1', '1/0/1', 73, 0, 'oxidized')")
    conn.execute("INSERT INTO vnic_vlans (mac, vid, portgroup, source) VALUES "
                 "('00:50:56:00:00:09', 299, 'pg', 'vsphere')")
    normalize(conn)
    assert [tuple(r) for r in conn.execute(
        "SELECT vid, source FROM port_vlans WHERE device='sw1'")] == [(73, "oxidized")]


def test_stale_portgroup_vlans_do_not_linger(conn):
    # moving a NIC to another port group must move its VLAN, not add one
    fid = dev(conn, "fw1", "opnsense", last_seen=NOW, role="firewall", status="up")
    pdb.upsert_interface(conn, device_id=fid, name="vmx1", mac="00:50:56:00:00:01")
    conn.execute("INSERT INTO vnic_vlans (mac, vid, portgroup, source) VALUES "
                 "('00:50:56:00:00:01', 299, 'old', 'vsphere')")
    normalize(conn)
    conn.execute("UPDATE vnic_vlans SET vid = 21, portgroup = 'new'")
    normalize(conn)
    assert [tuple(r) for r in conn.execute(
        "SELECT interface, vid FROM port_vlans WHERE device='fw1'")] == [("vmx1", 21)]


@pytest.mark.parametrize("order", list(itertools.permutations(range(3))))
def test_vmkernel_portgroup_vlan_stays_off_the_uplink(conn, order):
    # ESXi gives vmk0 its backing pnic's MAC. The management port group's
    # VLAN describes vmk0; written onto vmnic0 it made the uplink an access
    # port, and the host (and every guest firewall on it) carried only that
    # VLAN. Interface row order must not matter (#129).
    sid = dev(conn, "core1", "librenms", last_seen=NOW, role="switch", status="up")
    hid = dev(conn, "esx1", "vsphere", last_seen=NOW, role="hypervisor", status="up")
    rows = [(hid, "vmnic0", "02:00:00:00:00:01"),
            (hid, "vmk0", "02:00:00:00:00:01"),
            (sid, "1/0/3", None)]
    for i in order:
        pdb.upsert_interface(conn, device_id=rows[i][0], name=rows[i][1],
                             mac=rows[i][2])
    pdb.upsert_link(conn, a_device="core1", a_interface="1/0/3",
                    b_device="esx1", b_interface="vmnic0", source="lldp")
    conn.executemany("INSERT INTO device_vlans (device, vid, source) VALUES (?, ?, ?)",
                     [("core1", v, "librenms") for v in (10, 20, 30)])
    conn.execute("INSERT INTO vnic_vlans (mac, vid, portgroup, source) VALUES "
                 "('02:00:00:00:00:01', 20, 'Management Network', 'vsphere')")
    normalize(conn)
    assert [tuple(r) for r in conn.execute(
        "SELECT device, interface, vid FROM port_vlans")] == [("esx1", "vmk0", 20)]
    assert {r[0] for r in conn.execute(
        "SELECT vid FROM device_vlans WHERE device = 'esx1'")} == {10, 20, 30}


@pytest.mark.parametrize("order", list(itertools.permutations(range(2))))
def test_portgroup_vlan_prefers_the_guests_own_interface_name(conn, order):
    # a firewall VM named differently in vCenter keeps both views of one NIC:
    # vCenter's label and the guest's own name. The guest's name takes the
    # VLAN, whichever row came first.
    fid = dev(conn, "fw1", "opnsense", last_seen=NOW, role="firewall", status="up")
    vid = dev(conn, "fw1-vm", "vsphere", last_seen=NOW, role="vm", status="up")
    rows = [(vid, "Network adapter 2"), (fid, "vmx1")]
    for i in order:
        pdb.upsert_interface(conn, device_id=rows[i][0], name=rows[i][1],
                             mac="02:00:00:00:00:02")
    conn.execute("INSERT INTO vnic_vlans (mac, vid, portgroup, source) VALUES "
                 "('02:00:00:00:00:02', 299, 'pg', 'vsphere')")
    normalize(conn)
    assert [tuple(r) for r in conn.execute(
        "SELECT device, interface, vid FROM port_vlans")] == [("fw1", "vmx1", 299)]


@pytest.mark.parametrize("order", list(itertools.permutations(range(3))))
@pytest.mark.parametrize("subs", [("vlan01", "vlan02"), ("vmx1.20", "vmx1.30")])
def test_trunk_portgroup_vlans_stay_on_the_parent_nic(conn, order, subs):
    # a guest firewall on a trunk port group (VGT) tags its own VLANs on
    # sub-interfaces that share the parent NIC's MAC. The trunk describes
    # the parent: it carries every VLAN, whichever row came first. The
    # sub-interfaces keep their config-derived rows.
    fid = dev(conn, "fw1", "opnsense", last_seen=NOW, role="firewall", status="up")
    for i in order:
        pdb.upsert_interface(conn, device_id=fid, name=("vmx1", *subs)[i],
                             mac="02:00:00:00:00:03")
    conn.executemany("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                     "VALUES ('fw1', ?, ?, 1, 'opnsense')",
                     [(subs[0], 20), (subs[1], 30)])
    conn.execute("INSERT INTO vlans (vid, source) VALUES (20, 'x'), (30, 'x')")
    conn.execute("INSERT INTO vnic_vlans (mac, vid, portgroup, source) VALUES "
                 "('02:00:00:00:00:03', 4095, 'Trunk', 'vsphere')")
    normalize(conn)
    assert sorted(tuple(r) for r in conn.execute(
        "SELECT interface, vid, tagged, source FROM port_vlans")) == sorted(
        [("vmx1", 20, 1, "vsphere"), ("vmx1", 30, 1, "vsphere"),
         (subs[0], 20, 1, "opnsense"), (subs[1], 30, 1, "opnsense")])


def test_first_poll_of_a_fresh_db_matches_the_second(conn):
    # A declaration and an fdb-uplink can describe the same cable. Inference
    # used to be superseded BEFORE declarations were applied, so on a fresh
    # database nothing had been declared yet and both rows survived the first
    # poll -- two cables out of one port until the next cycle tidied up.
    # Anyone migrating an existing DB never saw it.
    sid = dev(conn, "edge1", "librenms", last_seen=NOW, role="switch", status="up")
    hid = dev(conn, "vmhost1", "vsphere", last_seen=NOW, role="hypervisor", status="up")
    pdb.upsert_interface(conn, device_id=sid, name="e1/1/26", oper_status="up")
    pdb.upsert_interface(conn, device_id=hid, name="vmnic4", mac="00:25:90:00:00:01")
    conn.execute("INSERT INTO fdb (device, interface, mac) VALUES "
                 "('edge1', 'e1/1/26', '00:25:90:00:00:01')")
    decl = [("edge1", "e1/1/26", "vmhost1", "vmnic4")]

    normalize(conn, declared_links=decl)
    first = links(conn)
    assert first == [("edge1", "e1/1/26", "vmhost1", "vmnic4", "declared")], first

    normalize(conn, declared_links=decl)
    assert links(conn) == first, "normalize is not idempotent from a clean DB"


def test_a_known_interface_mac_stops_being_an_endpoint(conn):
    # Adding an integration to a working install must retract what it
    # supersedes. Before the owning collector existed this MAC was just an
    # anonymous thing on a switch port; once its device is known, the endpoint
    # row is a duplicate of a device patchbay already draws. Found by adding
    # vSphere to an install that had been running without it.
    sid = dev(conn, "sw1", "librenms", last_seen=NOW, role="switch", status="up")
    pdb.upsert_interface(conn, device_id=sid, name="p1", oper_status="up")
    pdb.upsert_endpoint(conn, mac="00:50:56:00:00:04", source="fdb",
                        device="sw1", interface="p1")
    # ...now the hypervisor collector is configured and claims that MAC
    hid = dev(conn, "hyp1", "vsphere", last_seen=NOW, role="hypervisor", status="up")
    pdb.upsert_interface(conn, device_id=hid, name="vmnic0",
                         mac="00:50:56:00:00:04")
    normalize(conn)
    assert conn.execute(
        "SELECT COUNT(*) FROM endpoints WHERE mac='00:50:56:00:00:04'"
    ).fetchone()[0] == 0

    # an address-book row for the same MAC is NOT withdrawn: it carries a
    # hostname and IP that the drift report needs
    pdb.upsert_endpoint(conn, mac="00:50:56:00:00:04", source="phpipam",
                        hostname="hyp1", ip="192.0.2.9")
    normalize(conn)
    assert conn.execute(
        "SELECT COUNT(*) FROM endpoints WHERE mac='00:50:56:00:00:04'"
    ).fetchone()[0] == 1


def test_a_declared_port_yields_no_anonymous_endpoint(conn):
    # A MAC learned on a port the operator has declared belongs to the device
    # at the far end -- it is not an unknown thing sitting behind the port.
    # Declarations used to be applied after endpoint placement, so the first
    # poll of a fresh DB scattered these and nothing ever withdrew them.
    sid = dev(conn, "edge1", "librenms", last_seen=NOW, role="switch", status="up")
    pdb.upsert_interface(conn, device_id=sid, name="e1/1/30", oper_status="up")
    conn.execute("INSERT INTO fdb (device, interface, mac) VALUES "
                 "('edge1', 'e1/1/30', '00:25:90:00:00:02')")
    normalize(conn, declared_links=[("edge1", "e1/1/30", "nas1", "lan2")])
    assert conn.execute(
        "SELECT COUNT(*) FROM endpoints WHERE device='edge1'").fetchone()[0] == 0


def test_endpoints_on_a_port_are_withdrawn_when_a_link_appears(conn):
    # the retroactive half: the endpoint existed before the cable was known
    sid = dev(conn, "edge1", "librenms", last_seen=NOW, role="switch", status="up")
    pdb.upsert_interface(conn, device_id=sid, name="e1/1/30", oper_status="up")
    pdb.upsert_endpoint(conn, mac="00:25:90:00:00:02", source="fdb",
                        device="edge1", interface="e1/1/30")
    normalize(conn)   # no declaration yet: the endpoint is the best answer
    assert conn.execute("SELECT COUNT(*) FROM endpoints").fetchone()[0] == 1
    normalize(conn, declared_links=[("edge1", "e1/1/30", "nas1", "lan2")])
    assert conn.execute("SELECT COUNT(*) FROM endpoints").fetchone()[0] == 0


def test_retiring_a_device_takes_its_interfaces_with_it(conn):
    """Interfaces are keyed by device id and the schema cascades on delete --
    but only while PRAGMA foreign_keys is ON, which is per-connection. The web
    app's connection did not set it, so every device retired from a /ops poll
    left its ports behind, while the same poll from the CLI cleaned up. Found
    by comparing a long-running database against a fresh install of the same
    network: the interface counts disagreed by one.
    """
    keep = dev(conn, "core1", "librenms", last_seen=NOW, role="switch")
    doomed = dev(conn, "vm-gone", "vsphere", last_seen=NOW, role="vm")
    pdb.upsert_interface(conn, device_id=keep, name="1/0/1")
    pdb.upsert_interface(conn, device_id=doomed, name="vmx0")

    # exactly what the ops-page connection used to do: retire a guest with
    # the constraint unenforced
    conn.commit()   # SQLite ignores the pragma inside a transaction
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("DELETE FROM devices WHERE name = 'vm-gone'")
    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")
    assert conn.execute("SELECT COUNT(*) FROM interfaces").fetchone()[0] == 2

    normalize(conn)
    left = [r[0] for r in conn.execute(
        "SELECT name FROM interfaces WHERE device_id NOT IN (SELECT id FROM devices)")]
    assert left == [], left
    assert [r[0] for r in conn.execute("SELECT name FROM interfaces")] == ["1/0/1"]


def test_fdb_inference_skipped_on_uplink_port_with_alias_mismatch(conn):
    # LLDP stores the local port by its ifAlias description; FDB uses ifName.
    # When these differ, the uplink port must still be excluded from unmanaged
    # inference — the FDB MACs crossing it belong to the far switch, not a
    # phantom switch on this side.
    sw_a = dev(conn, "sw-a", "librenms", last_seen=NOW, role="switch")
    dev(conn, "sw-b", "librenms", last_seen=NOW, role="switch")
    # port 0/11 is the uplink; its ifAlias is what LLDP stores in the link
    pdb.upsert_interface(conn, device_id=sw_a, name="0/11",
                         description="SFP+1 - sw-b - uplink")
    # LLDP link uses the description (as stored by the librenms collector)
    pdb.upsert_link(conn, a_device="sw-a", a_interface="SFP+1 - sw-b - uplink",
                    b_device="sw-b", b_interface="0/1", source="lldp")
    # FDB records remote MACs on the ifName (0/11), not the description
    conn.execute("INSERT INTO fdb (device, interface, mac) VALUES ('sw-a', '0/11', ?)",
                 ("aa:bb:cc:dd:ee:01",))
    conn.execute("INSERT INTO fdb (device, interface, mac) VALUES ('sw-a', '0/11', ?)",
                 ("aa:bb:cc:dd:ee:02",))
    conn.execute("INSERT INTO fdb (device, interface, mac) VALUES ('sw-a', '0/11', ?)",
                 ("aa:bb:cc:dd:ee:03",))
    normalize(conn)
    # no phantom unmanaged switch should appear on the uplink port
    assert get_dev(conn, "unmanaged@sw-a:0/11") is None

# ---------------------------------------------------------------------------
# PATCHBAY_UNMANAGED label format
# ---------------------------------------------------------------------------

def test_declared_unmanaged_label_creates_named_device(conn):
    # "label=dev:iface" format: the node takes the custom label, not "unmanaged@"
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    normalize(conn, declared_unmanaged=[("basement-switch", "sw1", "1/0/5")])
    assert get_dev(conn, "basement-switch") is not None
    assert get_dev(conn, "unmanaged@sw1:1/0/5") is None


def test_declared_unmanaged_legacy_format_still_works(conn):
    # legacy "(None, dev, iface)" tuple: node falls back to "unmanaged@dev:iface"
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    normalize(conn, declared_unmanaged=[(None, "sw1", "1/0/8")])
    assert get_dev(conn, "unmanaged@sw1:1/0/8") is not None


def test_declared_unmanaged_prune_removes_declared_node_on_undeclare(conn):
    # when a port is removed from PATCHBAY_UNMANAGED, its declared node and
    # link must be deleted so the topology doesn't accumulate phantom switches
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    # first poll — port declared, node created
    normalize(conn, declared_unmanaged=[(None, "sw1", "1/0/5")])
    assert get_dev(conn, "unmanaged@sw1:1/0/5") is not None
    # second poll — port removed from declaration
    normalize(conn, declared_unmanaged=[])
    assert get_dev(conn, "unmanaged@sw1:1/0/5") is None
    assert conn.execute(
        "SELECT COUNT(*) FROM links WHERE source='fdb-inference'").fetchone()[0] == 0


def test_declared_unmanaged_prune_evicts_inference_node_when_port_declared(conn):
    # when FDB inference has already created an unmanaged node for a port, and
    # the operator then adds it to PATCHBAY_UNMANAGED, the inferred node must
    # be replaced by the declared one (not coexist)
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    # seed an inference-sourced unmanaged node as FDB inference would write it
    pdb.upsert_device(conn, name="unmanaged@sw1:1/0/5",
                      source="inference", role="unmanaged-switch", status="up")
    pdb.upsert_link(conn, a_device="sw1", a_interface="1/0/5",
                    b_device="unmanaged@sw1:1/0/5", b_interface="?",
                    source="fdb-inference")
    # operator now declares the port
    normalize(conn, declared_unmanaged=[("k8s-switch", "sw1", "1/0/5")])
    assert get_dev(conn, "unmanaged@sw1:1/0/5") is None
    assert get_dev(conn, "k8s-switch") is not None


def test_declared_unmanaged_survives_unreadable_declarations(conn):
    # prune_declared=False means "the declarations could not be read this
    # run" — declared nodes must not be evicted on such a poll, or one bad
    # .env read wipes every declared unmanaged switch
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    normalize(conn, declared_unmanaged=[("closet", "sw1", "1/0/5")])
    assert get_dev(conn, "closet") is not None
    normalize(conn, declared_unmanaged=[], prune_declared=False)
    assert get_dev(conn, "closet") is not None
    # a readable-but-empty declaration DOES evict
    normalize(conn, declared_unmanaged=[])
    assert get_dev(conn, "closet") is None


def test_declared_unmanaged_label_rename_evicts_old_node(conn):
    # declared nodes never age out, so a changed label must evict the node
    # under the old name or both live forever
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    normalize(conn, declared_unmanaged=[("old-name", "sw1", "1/0/5")])
    assert get_dev(conn, "old-name") is not None
    normalize(conn, declared_unmanaged=[("new-name", "sw1", "1/0/5")])
    assert get_dev(conn, "old-name") is None
    assert get_dev(conn, "new-name") is not None


def test_declared_unmanaged_label_collision_falls_back_to_auto_name(conn):
    # a label naming a real device must not hijack it (upsert_device merges
    # by name — "hyp1=sw1:1/0/5" would rewrite the hypervisor's role)
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    dev(conn, "hyp9", "vsphere", last_seen=NOW, role="hypervisor")
    normalize(conn, declared_unmanaged=[("hyp9", "sw1", "1/0/5")])
    hyp = get_dev(conn, "hyp9")
    assert hyp["role"] == "hypervisor" and hyp["source"] == "vsphere"
    assert get_dev(conn, "unmanaged@sw1:1/0/5") is not None


def test_lldp_supersedes_unifi_link_on_same_port(conn):
    # the controller and LibreNMS LLDP report the same cable — one cable per
    # port: the device-level protocol wins, the controller relay is dropped
    dev(conn, "sw-a", "librenms", last_seen=NOW, role="switch")
    dev(conn, "sw-b", "unifi", last_seen=NOW, role="switch")
    pdb.upsert_link(conn, a_device="sw-a", a_interface="0/3",
                    b_device="sw-b", b_interface="Port 1", source="unifi")
    pdb.upsert_link(conn, a_device="sw-a", a_interface="0/3",
                    b_device="sw-b", b_interface="Port 1", source="lldp")
    normalize(conn)
    rows = conn.execute(
        "SELECT source FROM links WHERE a_interface != '?'").fetchall()
    assert [r["source"] for r in rows] == ["lldp"]


def test_unifi_link_supersedes_fdb_uplink(conn):
    # a controller-reported cable outranks MAC-table inference for the port
    dev(conn, "sw-a", "librenms", last_seen=NOW, role="switch")
    dev(conn, "sw-b", "unifi", last_seen=NOW, role="switch")
    pdb.upsert_link(conn, a_device="sw-a", a_interface="0/3",
                    b_device="sw-b", b_interface="?", source="fdb-uplink")
    pdb.upsert_link(conn, a_device="sw-a", a_interface="0/3",
                    b_device="sw-b", b_interface="Port 1", source="unifi")
    normalize(conn)
    srcs = {r["source"] for r in conn.execute("SELECT source FROM links")}
    assert srcs == {"unifi"}


def _sources(conn):
    return sorted(r["source"] for r in conn.execute("SELECT source FROM links"))


def test_lldp_supersedes_unifi_link_when_the_port_names_differ(conn):
    # the controller stores the operator's port label, LibreNMS the SNMP
    # ifName: the per-port check can't pair them, the device-pair pass
    # can — one cable, not two (#56)
    dev(conn, "sw-a", "librenms", last_seen=NOW, role="switch")
    dev(conn, "sw-b", "unifi", last_seen=NOW, role="switch")
    pdb.upsert_link(conn, a_device="sw-a", a_interface="SFP1 - sw-b (uplink)",
                    b_device="sw-b", b_interface="Port 1", source="unifi")
    pdb.upsert_link(conn, a_device="sw-a", a_interface="0/9",
                    b_device="sw-b", b_interface="0/1", source="lldp")
    normalize(conn)
    assert _sources(conn) == ["lldp"]


def test_unifi_link_without_an_lldp_twin_is_kept(conn):
    dev(conn, "sw-a", "unifi", last_seen=NOW, role="switch")
    dev(conn, "sw-b", "unifi", last_seen=NOW, role="switch")
    pdb.upsert_link(conn, a_device="sw-a", a_interface="SFP1 - sw-b (uplink)",
                    b_device="sw-b", b_interface="Port 1", source="unifi")
    normalize(conn)
    assert _sources(conn) == ["unifi"]


def test_parallel_cables_seen_by_both_sources_stay_two(conn):
    dev(conn, "sw-a", "librenms", last_seen=NOW, role="switch")
    dev(conn, "sw-b", "unifi", last_seen=NOW, role="switch")
    for i in (1, 2):
        pdb.upsert_link(conn, a_device="sw-a", a_interface=f"SFP{i} - sw-b",
                        b_device="sw-b", b_interface=f"Port {i}", source="unifi")
        pdb.upsert_link(conn, a_device="sw-a", a_interface=f"0/{i}",
                        b_device="sw-b", b_interface=f"0/{i}", source="lldp")
    normalize(conn)
    assert _sources(conn) == ["lldp", "lldp"]


def test_unifi_cables_are_kept_when_lldp_sees_fewer(conn):
    # the count guard: lldp can't vouch for a cable it doesn't report
    dev(conn, "sw-a", "librenms", last_seen=NOW, role="switch")
    dev(conn, "sw-b", "unifi", last_seen=NOW, role="switch")
    for i in (1, 2):
        pdb.upsert_link(conn, a_device="sw-a", a_interface=f"SFP{i} - sw-b",
                        b_device="sw-b", b_interface=f"Port {i}", source="unifi")
    pdb.upsert_link(conn, a_device="sw-a", a_interface="0/1",
                    b_device="sw-b", b_interface="0/1", source="lldp")
    normalize(conn)
    assert _sources(conn) == ["lldp", "unifi", "unifi"]


def test_each_controller_is_paired_with_lldp_on_its_own(conn, monkeypatch):
    # two controllers report the one cable lldp sees: counted together they
    # would outnumber it and both would stay
    monkeypatch.setattr("patchbay.normalize.CONTROLLER", ("unifi", "other-ctl"))
    dev(conn, "sw-a", "librenms", last_seen=NOW, role="switch")
    dev(conn, "sw-b", "unifi", last_seen=NOW, role="switch")
    for source, label in (("unifi", "Port 1"), ("other-ctl", "uplink 1")):
        pdb.upsert_link(conn, a_device="sw-a", a_interface=f"{label} at sw-a",
                        b_device="sw-b", b_interface=label, source=source)
    pdb.upsert_link(conn, a_device="sw-a", a_interface="0/9",
                    b_device="sw-b", b_interface="0/1", source="lldp")
    normalize(conn)
    assert _sources(conn) == ["lldp"]


def test_retired_unifi_link_still_claims_its_port_against_fdb_uplink(conn):
    # the pair pass runs last: the controller's labeled port is still a
    # stated link when MAC-table inference is judged, so an fdb-uplink on
    # that label can't outlive the unifi row it was hiding behind
    dev(conn, "sw-a", "librenms", last_seen=NOW, role="switch")
    dev(conn, "sw-b", "unifi", last_seen=NOW, role="switch")
    pdb.upsert_link(conn, a_device="sw-a", a_interface="SFP1 - sw-b (uplink)",
                    b_device="sw-b", b_interface="?", source="fdb-uplink")
    pdb.upsert_link(conn, a_device="sw-a", a_interface="SFP1 - sw-b (uplink)",
                    b_device="sw-b", b_interface="Port 1", source="unifi")
    pdb.upsert_link(conn, a_device="sw-a", a_interface="0/9",
                    b_device="sw-b", b_interface="0/1", source="lldp")
    normalize(conn)
    assert _sources(conn) == ["lldp"]


def test_retired_unifi_link_still_retires_the_ghost_switch_on_its_port(conn):
    dev(conn, "sw-a", "librenms", last_seen=NOW, role="switch")
    dev(conn, "sw-b", "unifi", last_seen=NOW, role="switch")
    ghost = "unmanaged@sw-a:SFP1 - sw-b (uplink)"
    dev(conn, ghost, "inference", last_seen=NOW, role="unmanaged-switch")
    pdb.upsert_link(conn, a_device="sw-a", a_interface="SFP1 - sw-b (uplink)",
                    b_device=ghost, b_interface="?", source="fdb-inference")
    pdb.upsert_link(conn, a_device="sw-a", a_interface="SFP1 - sw-b (uplink)",
                    b_device="sw-b", b_interface="Port 1", source="unifi")
    pdb.upsert_link(conn, a_device="sw-a", a_interface="0/9",
                    b_device="sw-b", b_interface="0/1", source="lldp")
    normalize(conn)
    assert _sources(conn) == ["lldp"]
    assert conn.execute("SELECT COUNT(*) FROM devices WHERE source = 'inference'"
                        ).fetchone()[0] == 0


def test_orientation_restore_keeps_fresher_timestamp_on_collision(conn):
    # a source that names a device by its alias re-reports the link every
    # poll; the rename flips it out of sorted order and it collides with
    # the canonical twin. The survivor must inherit the fresh last_seen or
    # a live link expires at the TTL (#37)
    dev(conn, "aa1", "librenms", last_seen=NOW, role="ap")
    dev(conn, "bb1", "librenms", last_seen=NOW, role="switch")
    pdb.upsert_link(conn, a_device="aa1", a_interface="p1",
                    b_device="bb1", b_interface="p2", source="lldp")
    old = NOW - 7000  # stale enough that the TTL would expire it
    conn.execute("UPDATE links SET last_seen = ? WHERE a_device='aa1'", (old,))
    # the fresh sighting arrives under the alias (sorts after bb1, so the
    # row lands flipped relative to the canonical twin)
    pdb.upsert_link(conn, a_device="zz1", a_interface="p1",
                    b_device="bb1", b_interface="p2", source="lldp")
    normalize(conn, seed_aliases={"zz1": "aa1"})
    rows = conn.execute(
        "SELECT * FROM links WHERE source='lldp'").fetchall()
    assert len(rows) == 1, [dict(r) for r in rows]
    assert (rows[0]["a_device"], rows[0]["b_device"]) == ("aa1", "bb1")
    assert rows[0]["last_seen"] > old + 6000, rows[0]["last_seen"]


def test_merge_raw_model_code_yields_to_translated_name(conn):
    """A raw UniFi model code stored by a prior poll must not outrank a
    human-readable name written by the same source after MODEL_NAMES was added.
    The merge treats all-caps-alphanumeric codes as junk so the gap-fill
    logic can pick up the translated value from any source."""
    # librenms row carries a stale raw code (as if merged from an old unifi row)
    dev(conn, "ap1", "librenms", last_seen=NOW, vendor="UAP-AC-Pro", model="U7PG2")
    # unifi row now carries the translated name
    dev(conn, "ap1", "unifi", last_seen=NOW, vendor="Ubiquiti", model="AC Pro")
    normalize(conn)
    d = get_dev(conn, "ap1")
    assert d["model"] == "AC Pro", d["model"]


def test_merge_keeps_untranslated_model_strings(conn):
    # only EXACT known raw codes are junk — an untranslated code (or any
    # real all-caps model string) must survive the merge, not be erased
    dev(conn, "ap2", "librenms", last_seen=NOW, model="U7XYZ9")
    dev(conn, "ap2", "unifi", last_seen=NOW, vendor="Ubiquiti")
    normalize(conn)
    assert get_dev(conn, "ap2")["model"] == "U7XYZ9"


def test_rename_rewrites_routes_roles_and_config_history(conn):
    # a rename that misses these silently breaks WAN discovery, mirror
    # labels, and /configs for the device
    dev(conn, "fw1.example.lan", "opnsense", last_seen=NOW, role="firewall")
    dev(conn, "fw1", "librenms", last_seen=NOW, role="firewall")
    conn.execute("INSERT INTO routes (device, destination, gateway, proto, source) "
                 "VALUES ('fw1.example.lan', '0.0.0.0/0', '203.0.113.1', 'ipv4', 'opnsense')")
    conn.execute("INSERT INTO port_roles VALUES "
                 "('fw1.example.lan', 'igc3', 'monitor-dst', 'span', 'config')")
    conn.execute("INSERT INTO config_revisions (device, fetched_at, sha, text) "
                 "VALUES ('fw1.example.lan', 1000, 'a', '<x/>')")
    conn.execute("INSERT INTO tunnels (device, type, name, status, source, last_seen) "
                 "VALUES ('fw1.example.lan', 'wireguard', 'site-b', 'up', 'opnsense', ?)",
                 (NOW,))
    normalize(conn)
    assert conn.execute("SELECT device FROM routes").fetchone()[0] == "fw1"
    assert conn.execute("SELECT device FROM port_roles").fetchone()[0] == "fw1"
    assert conn.execute("SELECT device FROM config_revisions").fetchone()[0] == "fw1"
    assert conn.execute("SELECT device FROM tunnels").fetchone()[0] == "fw1"


def test_expired_unmanaged_switch_takes_its_endpoints_along(conn):
    # ghost endpoints on a TTL-expired inferred switch pointed at a device
    # that no longer exists and inflated every count
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    conn.execute("INSERT INTO devices (name, role, source, last_seen) VALUES "
                 "('unmanaged@sw1:1/0/8', 'unmanaged-switch', 'inference', ?)",
                 (NOW - 3 * 3600,))
    conn.execute("INSERT INTO endpoints (mac, device, interface, source, last_seen) "
                 "VALUES ('02:00:00:00:0e:01', 'unmanaged@sw1:1/0/8', 'port', 'fdb', ?)",
                 (NOW - 3 * 3600,))
    # sw1 is not quiet: give it live fdb so the expiry path runs
    conn.execute("INSERT INTO fdb (device, interface, mac, source) VALUES "
                 "('sw1', '1/0/1', '02:00:00:00:0e:02', 'librenms')")
    normalize(conn)
    assert conn.execute("SELECT COUNT(*) FROM devices WHERE name LIKE 'unmanaged@%'"
                        ).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM endpoints WHERE device LIKE 'unmanaged@%'"
                        ).fetchone()[0] == 0


def test_stale_endpoints_age_out(conn):
    """Observations (ARP, leases, IPAM records) are refreshed every poll by
    whichever source still sees them — a week-stale row is a device that
    left or a record deleted at the source, and /drift must not treat it as
    a live sighting."""
    from patchbay.normalize import ENDPOINT_TTL
    conn.execute("INSERT INTO endpoints (mac, ip, source, last_seen) VALUES "
                 "('02:00:00:00:1a:01', '192.0.2.71', 'opnsense', ?)",
                 (NOW - ENDPOINT_TTL - 3600,))
    conn.execute("INSERT INTO endpoints (mac, ip, source, last_seen) VALUES "
                 "('02:00:00:00:1a:02', '192.0.2.72', 'phpipam', ?)", (NOW,))
    normalize(conn)
    left = {r[0] for r in conn.execute("SELECT mac FROM endpoints")}
    assert left == {"02:00:00:00:1a:02"}


def test_rate_history_ages_out_in_housekeeping(conn):
    """The seven-day rate prune is the cycle's, not the LibreNMS
    collector's (#53): a site whose rates come from UniFi alone must not
    keep every sample forever."""
    dev(conn, "sw1", "unifi", last_seen=NOW, role="switch")
    conn.execute("INSERT INTO rate_history (device, interface, ts, in_bps, out_bps) "
                 "VALUES ('sw1', 'Port 1', ?, 100, 200)", (NOW - 8 * 86400,))
    conn.execute("INSERT INTO rate_history (device, interface, ts, in_bps, out_bps) "
                 "VALUES ('sw1', 'Port 1', ?, 300, 400)", (NOW - 3600,))
    normalize(conn)
    left = [r[0] for r in conn.execute("SELECT in_bps FROM rate_history")]
    assert left == [300]                    # the week-old sample is gone


def test_declared_label_with_capitals_keeps_its_name_and_pin(conn):
    """#98: a declared "Rack-Switch" was lowercased by the merge, then the
    prune saw the wrong name, deleted it and re-created "Rack-Switch" beside
    a stale alias that moved its pin onto the dead lowercase name."""
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    decl = [("Rack-Switch", "sw1", "1/0/12")]
    normalize(conn, declared_unmanaged=decl)
    conn.execute("INSERT INTO positions (name, x, y) VALUES ('Rack-Switch', 10, 20)")
    for _ in range(2):
        normalize(conn, declared_unmanaged=decl)
    assert get_dev(conn, "Rack-Switch") is not None
    assert get_dev(conn, "rack-switch") is None
    assert not conn.execute("SELECT * FROM aliases").fetchall()
    assert [tuple(r) for r in conn.execute("SELECT * FROM positions")] == \
        [("Rack-Switch", 10, 20)]


@pytest.mark.parametrize("port", ["ge-0/0/1.0", "Gi1/0/5"])
def test_inferred_switch_name_is_a_fixed_point(conn, port):
    """A Junos logical unit ("ge-0/0/1.0") or a capitalized port in an
    inferred name used to be cut or lowercased by the next merge, leaving
    two ghost switches and two links on one port."""
    dev(conn, "ex1", "librenms", last_seen=NOW, role="switch")
    for i in range(4):
        conn.execute("INSERT INTO fdb (device, interface, mac) VALUES "
                     "('ex1', ?, ?)", (port, f"02:00:00:00:01:0{i}"))
    for _ in range(3):
        normalize(conn)
    ghosts = [r["name"] for r in conn.execute(
        "SELECT name FROM devices WHERE role = 'unmanaged-switch'")]
    assert ghosts == [f"unmanaged@ex1:{port}"]
    assert links(conn) == [("ex1", port, f"unmanaged@ex1:{port}",
                            "?", "fdb-inference")]


def test_synthesized_name_alias_from_the_old_rule_is_retired(conn):
    """A database from before #98 holds the lowercasing alias and the pin
    it moved onto the lowercase name; both come back to the declared one."""
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    decl = [("Rack-Switch", "sw1", "1/0/12")]
    normalize(conn, declared_unmanaged=decl)
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES ('Rack-Switch', 'rack-switch')")
    conn.execute("INSERT INTO positions (name, x, y) VALUES ('rack-switch', 10, 20)")
    normalize(conn, declared_unmanaged=decl)
    # the lowercase name now resolves to the declared one, never the reverse
    assert [tuple(r) for r in conn.execute("SELECT alias, canonical FROM aliases")] == \
        [("rack-switch", "Rack-Switch")]
    assert [tuple(r) for r in conn.execute("SELECT * FROM positions")] == \
        [("Rack-Switch", 10, 20)]
    assert links(conn) == [("Rack-Switch", "?", "sw1", "1/0/12", "fdb-inference")]


def _fdb(conn, device, port, *macs):
    for m in macs:
        conn.execute("INSERT INTO fdb (device, interface, mac) VALUES (?, ?, ?)",
                     (device, port, m))


def _host(conn, name, mac, role="server"):
    hid = dev(conn, name, "librenms", last_seen=NOW, role=role, status="up")
    pdb.upsert_interface(conn, device_id=hid, name="eth0", mac=mac, oper_status="up")
    return hid


def test_two_known_hosts_on_one_port_are_a_dumb_switch(conn):
    """#98: one fdb-uplink per known MAC owner drew two cables out of one
    port, and the unknown clients next to them vanished."""
    core = dev(conn, "core", "librenms", last_seen=NOW, role="switch")
    pdb.upsert_interface(conn, device_id=core, name="p1", oper_status="up")
    _host(conn, "nas1", "02:00:00:00:00:01")
    _host(conn, "pi1", "02:00:00:00:00:02")
    _fdb(conn, "core", "p1", "02:00:00:00:00:01", "02:00:00:00:00:02",
         "02:00:00:00:0b:01", "02:00:00:00:0b:02", "02:00:00:00:0b:03")
    normalize(conn)
    ghost = "unmanaged@core:p1"
    assert links(conn) == [
        ("core", "p1", ghost, "?", "fdb-inference"),
        ("nas1", "eth0", ghost, "?", "fdb-uplink"),
        ("pi1", "eth0", ghost, "?", "fdb-uplink")]
    eps = {r["mac"] for r in conn.execute(
        "SELECT mac FROM endpoints WHERE device = ?", (ghost,))}
    assert eps == {"02:00:00:00:0b:01", "02:00:00:00:0b:02", "02:00:00:00:0b:03"}


def test_lldp_less_managed_switch_owns_the_hosts_behind_it(conn):
    """A managed switch without LLDP on the uplink: the core port learns
    the switch and every host behind it. The switch learned those hosts on
    its own downlinks, so the port is one cable, to the switch."""
    core = dev(conn, "core", "librenms", last_seen=NOW, role="switch")
    pdb.upsert_interface(conn, device_id=core, name="p5", mac="02:00:00:00:0c:05")
    edge = dev(conn, "edge2", "librenms", last_seen=NOW, role="switch")
    pdb.upsert_interface(conn, device_id=edge, name="e24", mac="02:00:00:00:0e:24")
    _host(conn, "h1", "02:00:00:00:00:11")
    _host(conn, "h2", "02:00:00:00:00:12")
    _fdb(conn, "core", "p5", "02:00:00:00:0e:24", "02:00:00:00:00:11",
         "02:00:00:00:00:12")
    _fdb(conn, "edge2", "e24", "02:00:00:00:0c:05")   # its uplink
    _fdb(conn, "edge2", "e1", "02:00:00:00:00:11")
    _fdb(conn, "edge2", "e2", "02:00:00:00:00:12")
    normalize(conn)
    from_core = [l for l in links(conn) if "core" in (l[0], l[2])]
    assert from_core == [("core", "p5", "edge2", "e24", "fdb-uplink")]
    assert not conn.execute(
        "SELECT 1 FROM devices WHERE role = 'unmanaged-switch'").fetchone()


def test_dumb_switch_survives_one_host_going_quiet(conn):
    """MAC tables age out idle hosts. One poll that sees only one of the
    two hosts must not swap the inferred switch for a direct cable."""
    dev(conn, "core", "librenms", last_seen=NOW, role="switch")
    _host(conn, "nas1", "02:00:00:00:00:01")
    _host(conn, "pi1", "02:00:00:00:00:02")
    _fdb(conn, "core", "p1", "02:00:00:00:00:01", "02:00:00:00:00:02")
    normalize(conn)
    conn.execute("DELETE FROM fdb WHERE mac = '02:00:00:00:00:02'")
    normalize(conn)
    ghost = "unmanaged@core:p1"
    assert get_dev(conn, ghost) is not None
    assert ("core", "p1", ghost, "?", "fdb-inference") in links(conn)
    assert not any(l[4] == "fdb-uplink" and "core" in (l[0], l[2])
                   for l in links(conn))


def test_fanned_out_uplinks_from_before_the_fix_are_withdrawn(conn):
    """A database from before #98 holds one fdb-uplink per owner on the
    port. The next normalize replaces them with the inferred switch, rather
    than letting them claim the port (and retire it) until they expire."""
    dev(conn, "core", "librenms", last_seen=NOW, role="switch")
    _host(conn, "nas1", "02:00:00:00:00:01")
    _host(conn, "pi1", "02:00:00:00:00:02")
    for h in ("nas1", "pi1"):
        pdb.upsert_link(conn, a_device="core", a_interface="p1", b_device=h,
                        b_interface="eth0", source="fdb-uplink")
    _fdb(conn, "core", "p1", "02:00:00:00:00:01", "02:00:00:00:00:02")
    normalize(conn)
    ghost = "unmanaged@core:p1"
    assert links(conn) == [
        ("core", "p1", ghost, "?", "fdb-inference"),
        ("nas1", "eth0", ghost, "?", "fdb-uplink"),
        ("pi1", "eth0", ghost, "?", "fdb-uplink")]


def test_retired_dumb_switch_takes_its_hung_hosts_along(conn):
    dev(conn, "core", "librenms", last_seen=NOW, role="switch")
    _host(conn, "nas1", "02:00:00:00:00:01")
    _host(conn, "pi1", "02:00:00:00:00:02")
    _fdb(conn, "core", "p1", "02:00:00:00:00:01", "02:00:00:00:00:02")
    normalize(conn)
    # LLDP now names the far end: the inferred switch and its links go
    pdb.upsert_link(conn, a_device="core", a_interface="p1", b_device="sw9",
                    b_interface="1", source="lldp")
    normalize(conn)
    assert get_dev(conn, "unmanaged@core:p1") is None
    assert links(conn) == [("core", "p1", "sw9", "1", "lldp")]


def test_ap_owns_its_monitored_wireless_client(conn):
    """A monitored host on Wi-Fi shows up on the AP's switch port next to
    the AP. The controller lists it as the AP's client, so the port is one
    cable to the AP — not a dumb switch, and not two cables."""
    dev(conn, "core", "librenms", last_seen=NOW, role="switch")
    _host(conn, "ap1", "02:00:00:00:0a:01", role="ap")
    _host(conn, "laptop1", "02:00:00:00:00:21")
    pdb.upsert_endpoint(conn, mac="02:00:00:00:00:21", source="unifi",
                        device="ap1", interface="?")
    _fdb(conn, "core", "p3", "02:00:00:00:0a:01", "02:00:00:00:00:21")
    normalize(conn)
    assert links(conn) == [("ap1", "eth0", "core", "p3", "fdb-uplink")]


# ---------------------------------------------------------------------------
# What is behind a declared unmanaged switch (#229)
# ---------------------------------------------------------------------------

GHOST = "unmanaged@sw1:p8"
KNOWN = {"nas1": "02:00:00:00:01:01", "srv1": "02:00:00:00:01:02"}
PLAIN = {"tv": ("02:00:00:00:01:03", "192.0.2.3"),
         "plug": ("02:00:00:00:01:04", "192.0.2.4"),
         "pi": ("02:00:00:00:01:05", "192.0.2.5")}
BARE = "02:00:00:00:01:06"   # no source names it or gives it an address


def _closet_poll(conn, declared=(), known=KNOWN, plain=PLAIN, bare=(BARE,), **kw):
    """One poll: the collectors' writes, then normalize. `known`, `plain`, and
    `bare` are what sw1's port p8 has in its MAC table. The devices exist and
    ARP lists the plain hosts either way."""
    dev(conn, "sw1", "librenms", role="switch", status="up")
    for name, mac in KNOWN.items():
        _host(conn, name, mac)
    for name, (mac, ip) in PLAIN.items():
        pdb.upsert_endpoint(conn, mac=mac, source="opnsense", ip=ip, hostname=name)
    conn.execute("DELETE FROM fdb")
    _fdb(conn, "sw1", "p8", *(KNOWN[n] for n in known),
         *(PLAIN[n][0] for n in plain), *bare)
    normalize(conn, declared_unmanaged=list(declared), **kw)


def _hung(conn):
    """Every MAC-table link, as a set of its two ends."""
    return sorted(sorted([(r["a_device"], r["a_interface"]),
                          (r["b_device"], r["b_interface"])])
                  for r in conn.execute("SELECT * FROM links WHERE source = 'fdb-uplink'"))


def _behind(node, *names):
    return sorted(sorted([(node, "?"), (n, "eth0")]) for n in names)


def _placed(conn):
    return {r["mac"]: (r["hostname"], r["ip"], r["device"], r["interface"])
            for r in conn.execute("SELECT * FROM endpoints")}


def _all_on(device):
    rows = {mac: (name, ip, device, "?") for name, (mac, ip) in PLAIN.items()}
    return {**rows, BARE: (None, None, device, "?")}


def _unmanaged(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT name, source FROM devices WHERE role = 'unmanaged-switch'")]


def _as_drawn(conn):
    return sorted(links(conn)), _placed(conn), _unmanaged(conn)


CLOSET = [("closet", "sw1", "p8")]
ATTIC = [("attic", "sw1", "p8")]
NO_NAME = [(None, "sw1", "p8")]


def _layout(conn, name):
    """What sw1 p8 learns in some common layouts where patchbay infers an
    unmanaged switch there, and what the devices' own tables say."""
    plain = [mac for mac, _ in PLAIN.values()]
    p8 = {"plain": [*plain, BARE], "known": [*KNOWN.values()],
          "both": [*KNOWN.values(), *plain, BARE]}.get(name)
    if name == "hypervisors":
        for n in "12":
            hid = dev(conn, f"hyp{n}", "vsphere", role="hypervisor", status="up")
            pdb.upsert_interface(conn, device_id=hid, name="vmk0", mac=f"02:00:00:00:02:0{n}")
            vid = dev(conn, f"vm{n}", "vsphere", role="vm", status="up", parent=f"hyp{n}")
            pdb.upsert_interface(conn, device_id=vid, name="Network adapter 1",
                                 mac=f"02:00:00:00:03:0{n}")
        # vm2 alone would put hyp2 there, but hyp1 has a MAC of its own
        p8 = ["02:00:00:00:02:01", "02:00:00:00:03:01", "02:00:00:00:03:02",
              KNOWN["nas1"], *plain]
    elif name == "managed switch":   # with srv1 on it, beside nas1
        edge = dev(conn, "edge2", "librenms", role="switch", status="up")
        pdb.upsert_interface(conn, device_id=edge, name="e24", mac="02:00:00:00:0e:24")
        _fdb(conn, "edge2", "e24", "02:00:00:00:0c:08", KNOWN["nas1"], *plain)
        _fdb(conn, "edge2", "e1", KNOWN["srv1"])
        p8 = ["02:00:00:00:0e:24", *KNOWN.values(), *plain]
    _fdb(conn, "sw1", "p8", *p8)


@pytest.mark.parametrize("layout", ["plain", "known", "both", "hypervisors",
                                    "managed switch"])
def test_naming_a_switch_changes_its_name_and_nothing_else(conn, layout):
    """Naming an inferred switch dropped its links to known devices for good,
    and any change of the entry left its hosts without name and address until
    the next poll: the collectors had already run."""
    def poll(entries, name):
        """One poll's links, hosts, and devices, with this switch as GHOST."""
        sw1 = dev(conn, "sw1", "librenms", role="switch", status="up")
        pdb.upsert_interface(conn, device_id=sw1, name="p8", mac="02:00:00:00:0c:08")
        for host, mac in KNOWN.items():
            _host(conn, host, mac)
        for host, (mac, ip) in PLAIN.items():
            pdb.upsert_endpoint(conn, mac=mac, source="opnsense", ip=ip, hostname=host)
        conn.execute("DELETE FROM fdb")
        _layout(conn, layout)
        normalize(conn, declared_unmanaged=entries)
        assert _unmanaged(conn) == [(name, "declared" if entries else "inference")]

        def ghost(d):
            return GHOST if d == name else d
        return (sorted((*sorted([(ghost(a), ai), (ghost(b), bi)]), source)
                       for a, ai, b, bi, source in links(conn)),
                {mac: (host, ip, ghost(d), port)
                 for mac, (host, ip, d, port) in _placed(conn).items()},
                sorted(ghost(r[0]) for r in conn.execute("SELECT name FROM devices")))

    inferred = poll([], GHOST)
    # an entry also drops the false second cable of a device on a managed switch
    false = (("srv1", "eth0"), (GHOST, "?"), "fdb-uplink")
    named = ([x for x in inferred[0] if layout != "managed switch" or x != false],
             *inferred[1:])
    assert (named != inferred) == (layout == "managed switch")
    # named, again, renamed, its name removed, named, deleted, added without one
    for entries, name in ((CLOSET, "closet"), (CLOSET, "closet"), (ATTIC, "attic"),
                          (NO_NAME, GHOST), (CLOSET, "closet"), ([], GHOST),
                          (NO_NAME, GHOST), ([], GHOST)):
        assert poll(entries, name) == (named if entries else inferred)


def test_a_single_known_device_hangs_behind_a_declared_switch(conn):
    """patchbay alone would draw one known device as a cable from the port.
    The entry says that a switch is there, so the device moves behind it, and
    the port keeps one cable."""
    few = {"known": ["nas1"], "plain": ["tv"], "bare": ()}
    _closet_poll(conn, **few)
    assert links(conn) == [("nas1", "eth0", "sw1", "p8", "fdb-uplink")]
    for _ in range(2):
        _closet_poll(conn, CLOSET, **few)
        assert sorted(links(conn)) == [
            ("closet", "?", "nas1", "eth0", "fdb-uplink"),
            ("closet", "?", "sw1", "p8", "fdb-inference")]
        assert _placed(conn)[PLAIN["tv"][0]] == ("tv", "192.0.2.3", "closet", "?")
    # with the entry deleted, it's the port's cable again
    _closet_poll(conn, **few)
    assert links(conn) == [("nas1", "eth0", "sw1", "p8", "fdb-uplink")]
    assert _placed(conn)[PLAIN["tv"][0]] == ("tv", "192.0.2.3", None, None)


def test_hosts_out_of_the_mac_table_stay_only_on_a_switch_that_exists(conn):
    _closet_poll(conn)
    tv = PLAIN["tv"][0]
    quiet = {"plain": ["plug", "pi"], "bare": ()}
    # named and renamed, it's the same switch: they stay behind it
    for entries, name in ((CLOSET, "closet"), (ATTIC, "attic")):
        _closet_poll(conn, entries, **quiet)
        assert _placed(conn) == _all_on(name)
    # deleted, the switch is gone: they keep only what they're called
    _closet_poll(conn, **quiet)
    placed = _placed(conn)
    assert placed[tv] == ("tv", "192.0.2.3", None, None)
    assert BARE not in placed
    assert placed[PLAIN["pi"][0]] == ("pi", "192.0.2.5", GHOST, "?")


def test_a_guest_behind_a_declared_switch_means_its_host(conn):
    hyp = dev(conn, "hyp1", "vsphere", role="hypervisor", status="up")
    pdb.upsert_interface(conn, device_id=hyp, name="vmk0", mac="02:00:00:00:02:01")
    old = dev(conn, "hyp2", "vsphere", role="hypervisor", status="up")
    pdb.upsert_interface(conn, device_id=old, name="vmk0", mac="02:00:00:00:02:02")
    for vm, host, mac in (("vm1", "hyp1", "02:00:00:00:03:01"),
                          ("vm2", "hyp2", "02:00:00:00:03:02")):
        vid = dev(conn, vm, "vsphere", role="vm", status="up", parent=host)
        pdb.upsert_interface(conn, device_id=vid, name="Network adapter 1", mac=mac)
    few = {"known": [], "plain": []}
    _closet_poll(conn, **few, bare=["02:00:00:00:03:01"])
    assert _hung(conn) == [[("hyp1", "?"), ("sw1", "p8")]]
    _closet_poll(conn, CLOSET, **few, bare=["02:00:00:00:03:01"])
    assert _hung(conn) == [[("closet", "?"), ("hyp1", "?")]]
    # hyp1's own MAC outranks vm2's, which would put hyp2 there too
    _closet_poll(conn, CLOSET, **few, bare=[
        "02:00:00:00:02:01", "02:00:00:00:03:01", "02:00:00:00:03:02"])
    assert _hung(conn) == [[("closet", "?"), ("hyp1", "?")]]


@pytest.mark.parametrize("edge", ["edge2", "sw2"])   # before and after sw1 in order
def test_a_managed_switch_behind_a_declared_one_has_its_own_hosts(conn, edge):
    """sw1 p8 feeds closet, closet feeds edge, and nas1 and srv1 are on edge.
    Until edge's MAC table arrives, they seem to be on closet."""
    _closet_poll(conn, CLOSET)
    assert _hung(conn) == _behind("closet", "nas1", "srv1")
    sw1 = get_dev(conn, "sw1")["id"]
    pdb.upsert_interface(conn, device_id=sw1, name="p8", mac="02:00:00:00:0c:08")
    eid = dev(conn, edge, "librenms", role="switch", status="up")
    pdb.upsert_interface(conn, device_id=eid, name="e24", mac="02:00:00:00:0e:24")
    conn.execute("DELETE FROM fdb")
    _fdb(conn, "sw1", "p8", "02:00:00:00:0e:24", *KNOWN.values())
    _fdb(conn, edge, "e24", "02:00:00:00:0c:08")
    _fdb(conn, edge, "e1", KNOWN["nas1"])
    _fdb(conn, edge, "e2", KNOWN["srv1"])
    for _ in range(2):
        normalize(conn, declared_unmanaged=CLOSET)
        # edge learned p8's own MAC, which must not draw a cable to p8
        assert _hung(conn) == sorted([
            [("closet", "?"), (edge, "e24")],
            sorted([(edge, "e1"), ("nas1", "eth0")]),
            sorted([(edge, "e2"), ("srv1", "eth0")])])


def test_hosts_go_to_the_inferred_switch_behind_a_declared_one(conn):
    """The other way around: sw1 p8 feeds closet, closet feeds edge2 e24, and
    edge2 e1 has an unmanaged switch with the plain hosts."""
    plain = [mac for mac, _ in PLAIN.values()]
    for name, port, mac in (("sw1", "p8", "02:00:00:00:0c:08"),
                            ("edge2", "e24", "02:00:00:00:0e:24")):
        sid = dev(conn, name, "librenms", role="switch", status="up")
        pdb.upsert_interface(conn, device_id=sid, name=port, mac=mac)
    _fdb(conn, "sw1", "p8", "02:00:00:00:0e:24", *plain)
    _fdb(conn, "edge2", "e24", "02:00:00:00:0c:08")
    _fdb(conn, "edge2", "e1", *plain)
    for _ in range(2):
        normalize(conn, declared_unmanaged=CLOSET)
        assert {p[2] for p in _placed(conn).values()} == {"unmanaged@edge2:e1"}


def test_a_switch_behind_a_declared_one_keeps_its_own_unmanaged_switch(conn):
    """edge2 has one MAC for all its ports, so only its own table says that
    e24 faces sw1. A link that named e1 would claim that port, and take the
    unmanaged switch inferred there off the map with its hosts."""
    plain = [mac for mac, _ in PLAIN.values()]
    for name, ports, mac in (("sw1", ["p8"], "02:00:00:00:0c:08"),
                             ("edge2", ["e1", "e24"], "02:00:00:00:0e:00")):
        sid = dev(conn, name, "librenms", role="switch", status="up")
        for port in ports:
            pdb.upsert_interface(conn, device_id=sid, name=port, mac=mac)
    _fdb(conn, "sw1", "p8", "02:00:00:00:0e:00", *plain)
    _fdb(conn, "edge2", "e24", "02:00:00:00:0c:08")
    _fdb(conn, "edge2", "e1", *plain)
    for _ in range(3):
        for host, (mac, ip) in PLAIN.items():
            pdb.upsert_endpoint(conn, mac=mac, source="opnsense", ip=ip, hostname=host)
        normalize(conn, declared_unmanaged=CLOSET)
        assert _placed(conn) == {mac: (host, ip, "unmanaged@edge2:e1", "?")
                                 for host, (mac, ip) in PLAIN.items()}
        assert _hung(conn) == [[("closet", "?"), ("edge2", "e24")]]


def test_a_declared_switch_is_not_inferred_again_from_its_other_side(conn):
    """aaa e24 faces closet, so it learns closet's hosts, and sw1's from
    beyond it. That isn't a second unmanaged switch, which took them all."""
    plain = [mac for mac, _ in PLAIN.values()]
    for name, port, mac in (("sw1", "p8", "02:00:00:00:0c:08"),
                            ("aaa", "e24", "02:00:00:00:0e:24")):
        sid = dev(conn, name, "librenms", role="switch", status="up")
        pdb.upsert_interface(conn, device_id=sid, name=port, mac=mac)
    _fdb(conn, "sw1", "p8", "02:00:00:00:0e:24", *plain)
    _fdb(conn, "sw1", "p1", BARE)
    _fdb(conn, "aaa", "e24", "02:00:00:00:0c:08", *plain, BARE)
    for _ in range(2):
        normalize(conn, declared_unmanaged=CLOSET)
        assert _unmanaged(conn) == [("closet", "declared")]
        assert {mac: p[2:] for mac, p in _placed(conn).items()} == {
            **{mac: ("closet", "?") for mac in plain}, BARE: ("sw1", "p1")}


def test_hosts_stay_on_a_second_unmanaged_switch_beside_a_known_device(conn):
    """closet has nas1 and edge2 e24, and edge2 e1 has an unmanaged switch with
    the plain hosts. sw1 p8 learns them all, and comes after edge2 in order."""
    plain = [mac for mac, _ in PLAIN.values()]
    for name, port, mac in (("sw1", "p8", "02:00:00:00:0c:08"),
                            ("edge2", "e24", "02:00:00:00:0e:24")):
        sid = dev(conn, name, "librenms", role="switch", status="up")
        pdb.upsert_interface(conn, device_id=sid, name=port, mac=mac)
    _host(conn, "nas1", KNOWN["nas1"])
    _fdb(conn, "sw1", "p8", "02:00:00:00:0e:24", KNOWN["nas1"], *plain)
    _fdb(conn, "edge2", "e24", "02:00:00:00:0c:08", KNOWN["nas1"])
    _fdb(conn, "edge2", "e1", *plain)
    for _ in range(2):
        normalize(conn, declared_unmanaged=CLOSET)
        assert {p[2] for p in _placed(conn).values()} == {"unmanaged@edge2:e1"}
        assert _hung(conn) == [[("closet", "?"), ("edge2", "e24")],
                               [("closet", "?"), ("nas1", "eth0")]]


@pytest.mark.parametrize("other", ["closet", "attic"])
def test_entries_at_both_ends_of_one_switch_draw_one_cable_each(conn, other):
    for name, port, mac in (("sw1", "p8", "02:00:00:00:0c:08"),
                            ("edge2", "e24", "02:00:00:00:0e:24")):
        sid = dev(conn, name, "librenms", role="switch", status="up")
        pdb.upsert_interface(conn, device_id=sid, name=port, mac=mac)
    _fdb(conn, "sw1", "p8", "02:00:00:00:0e:24", BARE)
    _fdb(conn, "edge2", "e24", "02:00:00:00:0c:08", BARE)
    for _ in range(2):
        normalize(conn, declared_unmanaged=[*CLOSET, (other, "edge2", "e24")])
        assert sorted(links(conn)) == sorted([
            ("closet", "?", "sw1", "p8", "fdb-inference"),
            (other, "?", "edge2", "e24", "fdb-inference")])


def test_a_cable_entry_to_a_declared_switch_is_drawn_once(conn):
    hyp = dev(conn, "hyp1", "vsphere", role="hypervisor", status="up")
    for nic, mac in (("vmk0", "02:00:00:00:02:01"), ("vmnic0", "02:00:00:00:02:02"),
                     ("vmnic1", "02:00:00:00:02:03")):
        pdb.upsert_interface(conn, device_id=hyp, name=nic, mac=mac)
    for _ in range(2):
        _closet_poll(conn, CLOSET, known=[], plain=[], bare=["02:00:00:00:02:01"],
                     declared_links=[("closet", "?", "hyp1", "vmnic0")])
        assert sorted(links(conn)) == [("closet", "?", "hyp1", "vmnic0", "declared"),
                                       ("closet", "?", "sw1", "p8", "fdb-inference")]


@pytest.mark.parametrize("rename", [False, True])
def test_a_device_that_leaves_a_declared_switch_expires(conn, rename):
    """As behind an inferred one: after the TTL, unless it's powered off. A
    new name must not make old evidence fresh."""
    _closet_poll(conn, CLOSET)
    conn.execute("UPDATE links SET last_seen = last_seen - ? WHERE source = 'fdb-uplink'",
                 (EVIDENCE_TTL - 600,))
    entries, name = (ATTIC, "attic") if rename else (CLOSET, "closet")
    _closet_poll(conn, entries, known=["srv1"])
    assert _hung(conn) == _behind(name, "nas1", "srv1")
    conn.execute("UPDATE links SET last_seen = last_seen - 1200 WHERE source = 'fdb-uplink'")
    _closet_poll(conn, entries, known=["srv1"])
    assert _hung(conn) == _behind(name, "srv1")


@pytest.mark.parametrize("few", [{"known": ["nas1"], "plain": ["tv"], "bare": ()}, {}])
def test_unreadable_settings_remove_nothing_behind_a_declared_switch(conn, few):
    """With enough on the port, that poll infers a second switch there, and
    the next one has to fold it back into closet."""
    _closet_poll(conn, CLOSET, **few)
    before = _as_drawn(conn)
    _closet_poll(conn, [], **few, prune_declared=False)
    assert ("closet", "declared") in _unmanaged(conn)
    assert set(before[0]) < set(links(conn))
    assert _placed(conn)[PLAIN["tv"][0]][:2] == ("tv", "192.0.2.3")
    # readable again: what that poll added on the port is gone
    _closet_poll(conn, CLOSET, **few)
    assert _as_drawn(conn) == before


def test_a_switch_keeps_its_place_on_the_map_under_a_new_name(conn):
    _closet_poll(conn)
    conn.execute("INSERT INTO positions (name, x, y) VALUES (?, 5, 6)", (GHOST,))
    for entries, name in ((CLOSET, "closet"), (ATTIC, "attic")):
        _closet_poll(conn, entries)
        assert [tuple(r) for r in conn.execute("SELECT name, x, y FROM positions")] == \
            [(name, 5, 6)]


def test_a_powered_off_device_keeps_its_link_through_an_entry(conn):
    """nas1 is off, and only its old link to the port says where it is."""
    _closet_poll(conn, known=["nas1"], plain=[], bare=())
    conn.execute("UPDATE devices SET status = 'down' WHERE name = 'nas1'")
    conn.execute("DELETE FROM fdb")
    for entries in (CLOSET, []):
        conn.execute("UPDATE links SET last_seen = last_seen - ?", (2 * EVIDENCE_TTL,))
        normalize(conn, declared_unmanaged=entries)
        assert _hung(conn) == [[("nas1", "eth0"), ("sw1", "p8")]]


def test_an_old_link_leaves_the_port_when_a_switch_is_there(conn):
    """nas1 was alone on the port and is off. Two others are there now, so
    patchbay infers a switch and drops nas1's cable, with or without a name."""
    _closet_poll(conn, known=["nas1"], plain=[], bare=())
    conn.execute("UPDATE links SET last_seen = last_seen - 300")
    _host(conn, "pi1", "02:00:00:00:01:08")
    _closet_poll(conn, CLOSET, known=["srv1"], plain=[], bare=["02:00:00:00:01:08"])
    assert _hung(conn) == _behind("closet", "pi1", "srv1")


@pytest.mark.parametrize("known", [["nas1"], ["nas1", "srv1"]])
def test_an_upstream_link_to_a_declared_port_stays(conn, known):
    """core p2 is cabled to edge2 p5, and edge2 has one MAC for all ports, so
    the link seems to end on p1, which has the entry. core isn't behind that
    switch, and the cable is the only one that the two have."""
    edge = dev(conn, "edge2", "librenms", role="switch", status="up")
    for port in ("p1", "p5"):
        pdb.upsert_interface(conn, device_id=edge, name=port, mac="02:00:00:00:0e:24")
    dev(conn, "core", "librenms", role="switch", status="up")
    for name in known:
        _host(conn, name, KNOWN[name])
    _fdb(conn, "core", "p2", "02:00:00:00:0e:24")
    _fdb(conn, "edge2", "p1", *(KNOWN[n] for n in known))
    for _ in range(2):
        normalize(conn, declared_unmanaged=[("closet", "edge2", "p1")])
        assert _hung(conn) == [*_behind("closet", *known),
                               [("core", "p2"), ("edge2", "p1")]]


def test_switches_that_swap_names_dont_swap_hosts(conn):
    """tv and nas1 went quiet, so only the switch's node said where tv is."""
    _closet_poll(conn, [("closet", "sw1", "p8"), ("attic", "sw1", "p9")])
    _closet_poll(conn, [("attic", "sw1", "p8"), ("closet", "sw1", "p9")],
                 known=["srv1"], plain=["plug", "pi"])
    assert _hung(conn) == _behind("attic", "srv1")
    assert _placed(conn) == {**_all_on("attic"),
                             PLAIN["tv"][0]: ("tv", "192.0.2.3", None, None)}


def _keyed_rows(conn, name):
    """Rows of every name-keyed kind under one device name."""
    conn.execute("INSERT INTO positions (name, x, y) VALUES (?, 5, 6)", (name,))
    conn.execute("INSERT INTO tunnels (device, type, name, interface, source, "
                 "last_seen) VALUES (?, 'wireguard', 'site-b', 'wg0', 'opnsense', ?)",
                 (name, NOW))
    conn.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                 "VALUES (?, 'vmnic0', 20, 1, 'oxidized')", (name,))
    conn.execute("INSERT INTO config_revisions (device, fetched_at, sha, text) "
                 "VALUES (?, ?, 'abc', 'cfg')", (name, NOW))
    from patchbay.known_cables import ends_of
    a, b = ends_of(name, "vmnic0", "sw1", "1/0/1")
    conn.execute("INSERT INTO known_cables (a_device, a_interface, b_device, "
                 "b_interface, first_seen) VALUES (?, ?, ?, ?, ?)", (*a, *b, NOW))
    pdb.upsert_link(conn, a_device=name, a_interface="vmnic0", b_device="sw1",
                    b_interface="1/0/1", source="lldp")
    from patchbay import expected_tunnels
    expected_tunnels.add(conn, name, "wireguard", "site-b")


def _keyed_names(conn):
    from patchbay import expected_tunnels
    return {
        "positions": {r[0] for r in conn.execute("SELECT name FROM positions")},
        "tunnels": {r[0] for r in conn.execute("SELECT device FROM tunnels")},
        "port_vlans": {r[0] for r in conn.execute("SELECT device FROM port_vlans")},
        "config": {r[0] for r in conn.execute("SELECT device FROM config_revisions")},
        "known_cables": {n for r in conn.execute(
            "SELECT a_device, b_device FROM known_cables") for n in r} - {"sw1"},
        "links": {n for r in conn.execute(
            "SELECT a_device, b_device FROM links") for n in r} - {"sw1"},
        "expected": {e["device"] for e in expected_tunnels.load(conn)},
    }


def _old_merge(conn, survivor_seen, survivor_ip="192.0.2.22"):
    """A database from before #98: two hosts added by address merged into
    one hypervisor "192", now reported again under their own names."""
    dev(conn, "192", "vsphere", last_seen=survivor_seen, role="hypervisor",
        mgmt_ip=survivor_ip)
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    conn.executemany("INSERT INTO aliases (alias, canonical) VALUES (?, ?)",
                     [("192.0.2.21", "192"), ("192.0.2.22", "192")])
    _keyed_rows(conn, "192")
    for ip in ("192.0.2.21", "192.0.2.22"):
        dev(conn, ip, "vsphere", last_seen=NOW, role="hypervisor", mgmt_ip=ip)


def test_merge_survivor_from_the_old_rule_is_removed(conn):
    """Review of #98: everything keyed by the survivor's name — not just
    its pin — goes to the host that carried its address."""
    _old_merge(conn, survivor_seen=NOW - 3600)
    normalize(conn)
    names = {r["name"] for r in conn.execute("SELECT name FROM devices")}
    assert names == {"192.0.2.21", "192.0.2.22", "sw1"}
    assert dict(conn.execute("SELECT alias, canonical FROM aliases")) == \
        {"192": "192.0.2.22"}
    assert all(v == {"192.0.2.22"} for v in _keyed_names(conn).values()), \
        _keyed_names(conn)


def test_merge_survivor_without_an_heir_takes_its_rows_along(conn):
    """No member carries the survivor's address: nothing says which host it
    was, so what was keyed by it is dropped (the config history stays as a
    record), and the routed view draws no tunnel for a vanished firewall."""
    _old_merge(conn, survivor_seen=NOW - 3600, survivor_ip="192.0.2.99")
    normalize(conn)
    assert get_dev(conn, "192") is None
    assert not conn.execute("SELECT * FROM aliases").fetchall()
    kept = {k: v for k, v in _keyed_names(conn).items() if v}
    assert kept == {"config": {"192"}, "expected": {"192"}}


def test_merge_survivor_waits_out_the_grace(conn):
    # just merged on the last poll: its source may not have run since
    _old_merge(conn, survivor_seen=NOW - 120)
    normalize(conn)
    assert get_dev(conn, "192") is not None


def test_a_real_device_sharing_the_first_label_stays(conn):
    """A device a source reports under that very name is no survivor,
    however stale another source's dotted name makes it look."""
    dev(conn, "ubuntu-22", "vsphere", last_seen=NOW, role="vm")
    dev(conn, "ubuntu-22.04", "vsphere", last_seen=NOW, role="vm")
    dev(conn, "web", "librenms", last_seen=NOW - 3600, role="server")
    dev(conn, "web.2", "vsphere", last_seen=NOW, role="vm")
    normalize(conn)
    names = {r["name"] for r in conn.execute("SELECT name FROM devices")}
    assert names == {"ubuntu-22", "ubuntu-22.04", "web", "web.2"}


def _vmotion_site(conn):
    dev(conn, "core", "librenms", last_seen=NOW, role="switch")
    for h, mac in (("hyp1", "02:00:00:00:01:01"), ("hyp2", "02:00:00:00:02:01")):
        hid = dev(conn, h, "vsphere", last_seen=NOW, role="hypervisor")
        pdb.upsert_interface(conn, device_id=hid, name="vmnic0", mac=mac)
    for vm, host, mac in (("vm1", "hyp1", "02:00:00:00:01:11"),
                          ("vm9", "hyp2", "02:00:00:00:02:19")):
        vid = dev(conn, vm, "vsphere", last_seen=NOW, role="vm", parent=host)
        pdb.upsert_interface(conn, device_id=vid, name="Network adapter 1", mac=mac)


def test_vmotion_race_keeps_the_host_cable(conn):
    """vm9 just moved from hyp1 to hyp2: the switch still has its MAC on
    hyp1's port while vCenter already says hyp2. hyp1's own MAC is on the
    port, so the guest's word doesn't add a second device — the port stays
    one cable to hyp1, not an inferred switch held for the evidence TTL."""
    _vmotion_site(conn)
    _fdb(conn, "core", "p1", "02:00:00:00:01:01", "02:00:00:00:01:11",
         "02:00:00:00:02:19")
    normalize(conn)
    # vm1 adds a ('hyp1', '?') row beside vmnic0, as on main; never hyp2
    assert {(l[2], l[4]) for l in links(conn)} == {("hyp1", "fdb-uplink")}
    assert get_dev(conn, "unmanaged@core:p1") is None


def test_guest_only_port_never_infers_a_switch(conn):
    """A VM-network uplink carries guest MACs only (the host's own NICs
    talk elsewhere), so a vMotion race shows two hosts' guests on it.
    Guest evidence alone links the hosts it names; it never invents a
    dumb switch."""
    _vmotion_site(conn)
    _fdb(conn, "core", "p2", "02:00:00:00:01:11", "02:00:00:00:02:19")
    normalize(conn)
    assert get_dev(conn, "unmanaged@core:p2") is None
    assert {l[0] for l in links(conn) if l[2] == "core" or l[0] == "core"} \
        <= {"core", "hyp1", "hyp2"}



def test_orphaned_merge_name_goes_to_its_only_member(conn):
    """The alias path: a merged name no device holds any more, with one
    name merged into it, hands everything to that name."""
    dev(conn, "ubuntu-22.04", "vsphere", last_seen=NOW, role="vm")
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES ('ubuntu-22.04', 'ubuntu-22')")
    _keyed_rows(conn, "ubuntu-22")
    normalize(conn)
    assert dict(conn.execute("SELECT alias, canonical FROM aliases")) == \
        {"ubuntu-22": "ubuntu-22.04"}
    assert all(v == {"ubuntu-22.04"} for v in _keyed_names(conn).values()), \
        _keyed_names(conn)


def test_orphaned_merge_name_of_two_members_is_dropped(conn):
    """Two names merged into it and no device left to compare addresses:
    no heir (and never the alias processed last), so its rows go."""
    for ip in ("192.0.2.21", "192.0.2.22"):
        dev(conn, ip, "vsphere", last_seen=NOW, role="hypervisor", mgmt_ip=ip)
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch")
    conn.executemany("INSERT INTO aliases (alias, canonical) VALUES (?, ?)",
                     [("192.0.2.21", "192"), ("192.0.2.22", "192")])
    _keyed_rows(conn, "192")
    normalize(conn)
    assert not conn.execute("SELECT * FROM aliases").fetchall()
    kept = {k: v for k, v in _keyed_names(conn).items() if v}
    assert kept == {"config": {"192"}, "expected": {"192"}}


def test_an_alias_never_captures_a_live_device(conn):
    """An heir alias ("ubuntu-22" -> "ubuntu-22.04") must not hijack a VM
    later created under the old name itself."""
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES ('ubuntu-22', 'ubuntu-22.04')")
    dev(conn, "ubuntu-22.04", "vsphere", last_seen=NOW, role="vm")
    dev(conn, "ubuntu-22", "vsphere", last_seen=NOW, role="vm")
    pdb.upsert_link(conn, a_device="ubuntu-22", a_interface="eth0",
                    b_device="sw1", b_interface="1/0/2", source="lldp")
    normalize(conn)
    assert not conn.execute("SELECT * FROM aliases").fetchall()
    assert links(conn) == [("sw1", "1/0/2", "ubuntu-22", "eth0", "lldp")]


def test_identity_seed_alias_deletes_nothing(conn):
    dev(conn, "fw1", "librenms", last_seen=NOW, role="firewall")
    conn.execute("INSERT INTO positions (name, x, y) VALUES ('fw1', 10, 20)")
    normalize(conn, {"fw1": "fw1"})
    assert [tuple(r) for r in conn.execute("SELECT name, x, y FROM positions")] == [("fw1", 10, 20)]
    assert conn.execute("SELECT COUNT(*) FROM aliases WHERE alias = 'fw1'").fetchone()[0] == 0


def test_stored_identity_alias_row_heals(conn):
    # a ('fw1','fw1') row from an earlier version must not delete fw1's rows
    dev(conn, "fw1", "librenms", last_seen=NOW, role="firewall")
    conn.execute("INSERT INTO positions (name, x, y) VALUES ('fw1', 10, 20)")
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES ('fw1', 'fw1')")
    normalize(conn)
    assert [tuple(r) for r in conn.execute("SELECT name, x, y FROM positions")] == [("fw1", 10, 20)]
    assert conn.execute("SELECT COUNT(*) FROM aliases WHERE alias = 'fw1'").fetchone()[0] == 0


@pytest.mark.parametrize("lnms_model, other, page", [
    # a UniFi AP LibreNMS also polls, under its FQDN
    ("UAP-AC-Pro", ("unifi", "Ubiquiti", "UAP AC Pro", "ap"), "Ubiquiti UAP AC Pro"),
    # a UniFi switch
    ("USW-24-PoE", ("unifi", "Ubiquiti", "USW 24 PoE", "switch"), "Ubiquiti USW 24 PoE"),
    # a hypervisor vSphere describes, whose LibreNMS hardware repeats the vendor
    ("ACME Rack1", ("vsphere", "ACME", "Rack1", "hypervisor"), "ACME Rack1"),
])
def test_merge_takes_the_model_from_the_source_that_describes_the_hardware(
        conn, lnms_model, other, page):
    # LibreNMS leads the merge, but its model is its SNMP `hardware` string:
    # UniFi's and vSphere's own model wins, and the merged device reads as
    # it does when both sources share one name (#155)
    from patchbay.web import hardware
    src, vendor, model, role = other
    dev(conn, "box1.example.net", "librenms", last_seen=NOW, model=lnms_model)
    dev(conn, "box1", src, last_seen=NOW, vendor=vendor, model=model, role=role)
    normalize(conn)
    d = get_dev(conn, "box1")
    assert (d["vendor"], d["model"]) == (vendor, model)
    assert hardware(d) == page


def test_merge_keeps_the_librenms_model_as_the_fallback(conn):
    dev(conn, "sw4.example.net", "librenms", last_seen=NOW, model="M4300-16X")
    dev(conn, "sw4", "phpipam", last_seen=NOW)
    normalize(conn)
    assert get_dev(conn, "sw4")["model"] == "M4300-16X"


def test_hardware_names_a_vendor_once():
    from patchbay.web import hardware
    assert hardware({"vendor": "ACME", "model": "ACME Rack1"}) == "ACME Rack1"
    assert hardware({"vendor": "ACME", "model": "acme"}) == "acme"
    assert hardware({"vendor": "ACME", "model": "ACMEX 9"}) == "ACME ACMEX 9"
    assert hardware({"vendor": "x86_64", "model": "Rack1"}) == "Rack1"
    assert hardware({"vendor": None, "model": "M4300-16X"}) == "M4300-16X"
    assert hardware({"vendor": "Ubiquiti", "model": None}) == "Ubiquiti"


# --- a host that moves away from its placed port (#164) ------------------------

MOVER_MAC = "02:00:00:00:16:40"


def _mover_switch(conn, name, *ports):
    sid = dev(conn, name, "librenms", last_seen=NOW, role="switch", status="up")
    for p in ports:
        pdb.upsert_interface(conn, device_id=sid, name=p, oper_status="up")


def _learn(conn, device, interface, mac=MOVER_MAC):
    conn.execute("INSERT INTO fdb (device, interface, mac) VALUES (?, ?, ?)",
                 (device, interface, mac))


def _arp(conn, last_seen=None):
    """The firewall's ARP table sees the host: refreshes last_seen and
    takes over the row's source, but names no port."""
    pdb.upsert_endpoint(conn, mac=MOVER_MAC, source="opnsense",
                        ip="192.0.2.40", hostname="desk1")
    if last_seen is not None:
        conn.execute("UPDATE endpoints SET last_seen = ? WHERE mac = ?",
                     (last_seen, MOVER_MAC))


def _moved_host(conn):
    return conn.execute("SELECT device, interface, ip, hostname, source "
                        "FROM endpoints WHERE mac = ?", (MOVER_MAC,)).fetchone()


def _placed_on_p3(conn):
    """sw1 learns the host on access port p3, and normalize places it."""
    _learn(conn, "sw1", "p3")
    normalize(conn)
    assert tuple(_moved_host(conn))[:2] == ("sw1", "p3")


@pytest.mark.parametrize("seen", ["arp", "fdb-named", "fdb-bare"])
def test_a_host_moved_onto_a_declared_cable_port_leaves_its_old_port(conn, seen):
    # The host moves from p3 to p5, where a declared cable runs to a
    # hypervisor. Placement skips the cabled port, so nothing rewrote the
    # row, and ARP kept it fresh: the device page listed the host on p3
    # for good, and the map drew a cable there.
    #   arp:       ARP sees the host this poll too (the row's source is ARP's)
    #   fdb-named: ARP saw it once, so the MAC-table row carries its address
    #   fdb-bare:  only a MAC table ever saw it
    _mover_switch(conn, "sw1", "p3", "p5")
    dev(conn, "hyp1", "vsphere", last_seen=NOW, role="hypervisor", status="up")
    decl = [("sw1", "p5", "hyp1", "vmnic0")]
    _placed_on_p3(conn)
    if seen != "fdb-bare":
        _arp(conn)
        normalize(conn)
    conn.execute("DELETE FROM fdb")
    _learn(conn, "sw1", "p5")
    if seen == "arp":
        _arp(conn)
    normalize(conn, declared_links=decl)
    host = _moved_host(conn)
    if seen == "fdb-bare":
        # nothing but the placement to keep: the row goes
        assert host is None
        return
    # the address book's facts stay: only the placement goes
    assert tuple(host) == (None, None, "192.0.2.40", "desk1",
                           "opnsense" if seen == "arp" else "fdb")
    # and it stays withdrawn: the next pass finds nothing to place
    normalize(conn, declared_links=decl)
    assert tuple(_moved_host(conn))[:2] == (None, None)


def test_a_host_moved_behind_an_uplink_lands_on_the_far_access_port(conn):
    # sw1 learns the host on its LLDP uplink now, and sw2 at the far end
    # learns it on an access port: the host is on sw2 p7, not nowhere
    _mover_switch(conn, "sw1", "p3", "p1")
    _mover_switch(conn, "sw2", "p2", "p7")
    pdb.upsert_link(conn, a_device="sw1", a_interface="p1",
                    b_device="sw2", b_interface="p2", source="lldp")
    _placed_on_p3(conn)
    _arp(conn)
    conn.execute("DELETE FROM fdb")
    _learn(conn, "sw1", "p1")
    _learn(conn, "sw2", "p7")
    normalize(conn)
    assert tuple(_moved_host(conn))[:2] == ("sw2", "p7")


def test_a_powered_off_host_keeps_its_place(conn):
    # The host is off: every switch has aged its MAC out, and ARP last saw
    # it two days ago. A table that no longer lists a MAC contradicts
    # nothing, and ENDPOINT_TTL keeps the host on the map for a week.
    _mover_switch(conn, "sw1", "p3", "p5")
    _placed_on_p3(conn)
    _arp(conn, last_seen=NOW - 2 * 86400)
    conn.execute("DELETE FROM fdb")
    normalize(conn)
    assert tuple(_moved_host(conn))[:2] == ("sw1", "p3")


@pytest.mark.parametrize("where", ["own-port-down", "other-port-down", "mirror"])
def test_a_host_seen_only_on_residue_ports_keeps_its_place(conn, where):
    # Entries on a down or mirror port are no sighting (residue_ports), so
    # they can't say the host left p3: its own port went down with it, a
    # port it was briefly plugged into is down now, or a SPAN destination
    # copies its traffic.
    _mover_switch(conn, "sw1", "p3", "p4", "p14")
    _placed_on_p3(conn)
    _arp(conn)
    conn.execute("DELETE FROM fdb")
    if where == "own-port-down":
        conn.execute("UPDATE interfaces SET oper_status = 'down' WHERE name = 'p3'")
        _learn(conn, "sw1", "p3")
    elif where == "other-port-down":
        conn.execute("UPDATE interfaces SET oper_status = 'down' WHERE name = 'p4'")
        _learn(conn, "sw1", "p4")
    else:
        conn.execute("INSERT INTO port_roles (device, interface, role, detail, source) "
                     "VALUES ('sw1', 'p14', 'monitor-dst', 'session 1', 'oxidized')")
        _learn(conn, "sw1", "p14")
    normalize(conn)
    assert tuple(_moved_host(conn))[:2] == ("sw1", "p3")


def test_a_port_two_sources_name_differently_is_not_a_move(conn):
    # sw1 is a controller-managed switch that LibreNMS also reads: one
    # physical port is "Desk" to the controller and "0/5" to SNMP. The
    # controller's entry for the host aged out, LibreNMS still lists it on
    # "0/5", and sw2 sees it on an uplink no cable claims, so placement
    # can't re-place it. "0/5" is no other port, and the host stays.
    _mover_switch(conn, "sw1", "Desk", "0/5", "Lamp", "0/6")
    _mover_switch(conn, "sw2", "p1")
    other = "02:00:00:00:16:41"
    for iface, mac, src in [("Desk", MOVER_MAC, "unifi"), ("Lamp", other, "unifi"),
                            ("0/5", MOVER_MAC, "librenms"), ("0/6", other, "librenms")]:
        conn.execute("INSERT INTO fdb (device, interface, mac, source) "
                     "VALUES ('sw1', ?, ?, ?)", (iface, mac, src))
    pdb.upsert_endpoint(conn, mac=MOVER_MAC, source="fdb", device="sw1",
                        interface="Desk")
    _arp(conn)
    conn.execute("DELETE FROM fdb WHERE source = 'unifi' AND mac = ?", (MOVER_MAC,))
    _learn(conn, "sw2", "p1")
    normalize(conn)
    assert tuple(_moved_host(conn))[:2] == ("sw1", "Desk")


def test_an_ap_client_and_an_unmanaged_switch_placement_are_left_alone(conn):
    # an AP client's row names its SSID where a port would be, and a host
    # behind an inferred dumb switch sits on its "?" port: neither is a port
    # of the device's own, whatever its MAC table says
    ap = dev(conn, "ap1", "unifi", last_seen=NOW, role="ap", status="up")
    pdb.upsert_interface(conn, device_id=ap, name="eth0", oper_status="up")
    _mover_switch(conn, "sw1", "p9", "p1", "p8")
    pdb.upsert_link(conn, a_device="sw1", a_interface="p8",
                    b_device="ap1", b_interface="eth0", source="lldp")
    # the AP's bridge table learns its wireless client on its uplink
    _learn(conn, "ap1", "eth0")
    pdb.upsert_endpoint(conn, mac=MOVER_MAC, source="unifi", device="ap1",
                        interface="HouseNet", ip="192.0.2.40")
    behind = [f"02:00:00:00:16:5{i}" for i in range(3)]
    for mac in behind:
        _learn(conn, "sw1", "p9", mac)
    normalize(conn)
    assert {r["device"] for r in conn.execute(
        "SELECT device FROM endpoints WHERE mac IN (?, ?, ?)", behind)} == {
        "unmanaged@sw1:p9"}
    # an inferred switch has no MAC table; were one to name a port, "?"
    # still isn't a port of its own to contradict
    _learn(conn, "unmanaged@sw1:p9", "p2", behind[0])
    assert moved_placements(conn) == set()
    normalize(conn)
    assert tuple(_moved_host(conn))[:2] == ("ap1", "HouseNet")
    assert conn.execute(
        "SELECT device, interface FROM endpoints WHERE mac = ?",
        (behind[0],)).fetchone()[:] == ("unmanaged@sw1:p9", "?")


def test_a_mac_on_its_access_port_and_an_uplink_in_another_vlan_stays(conn):
    # the host talks in VLAN 10 on its access port; the switch also learns
    # it in VLAN 20 on its uplink (routed traffic hairpinned back, say).
    # The placed port is still among the ports it learns it on.
    _mover_switch(conn, "sw1", "p3", "p1")
    _mover_switch(conn, "sw2", "p2")
    pdb.upsert_link(conn, a_device="sw1", a_interface="p1",
                    b_device="sw2", b_interface="p2", source="lldp")
    _placed_on_p3(conn)
    _arp(conn)
    conn.execute("DELETE FROM fdb")
    conn.execute("INSERT INTO fdb (device, interface, mac, vlan) "
                 "VALUES ('sw1', 'p3', ?, 10), ('sw1', 'p1', ?, 20)",
                 (MOVER_MAC, MOVER_MAC))
    normalize(conn)
    assert tuple(_moved_host(conn))[:2] == ("sw1", "p3")


# --- a MAC-table entry has an age (#569) --------------------------------------
# LibreNMS keeps an entry for days after the switch dropped it; `seen_at` says
# when a read last found it. Each switch below also learns a MAC of its own in
# the latest read, which is what makes the host's older entry old.

HOUR = 3600


def _read(conn, device, interface, hours_ago, mac=MOVER_MAC, vlan=1):
    from datetime import datetime, timezone
    at = datetime.fromtimestamp(pdb.now() - hours_ago * HOUR, timezone.utc).isoformat()
    conn.execute("INSERT OR REPLACE INTO fdb (device, interface, mac, source, vlan, seen_at) "
                 "VALUES (?, ?, ?, 'librenms', ?, ?)", (device, interface, mac, vlan, at))


def _aging_switch(conn, name, n, *ports, read=0):
    """A switch with `ports`, read `read` hours ago; p99 holds what it still sees."""
    _mover_switch(conn, name, *ports, "p99")
    _read(conn, name, "p99", read, mac=f"02:00:00:00:99:{n:02x}")


def _spot(conn):
    """(device, interface, hours since it was seen) of the moving host."""
    r = conn.execute("SELECT device, interface, last_seen FROM endpoints WHERE mac = ?",
                     (MOVER_MAC,)).fetchone()
    return r and (r["device"], r["interface"], round((pdb.now() - r["last_seen"]) / HOUR, 1))


def test_a_quiet_hosts_placement_is_dated_to_its_last_sighting(conn):
    _aging_switch(conn, "sw1", 1, "p3")
    _read(conn, "sw1", "p3", 0)
    normalize(conn)
    assert _spot(conn) == ("sw1", "p3", 0)
    # one missed read an hour later says nothing yet
    _read(conn, "sw1", "p3", 1)
    normalize(conn)
    assert _spot(conn) == ("sw1", "p3", 0)
    # a day of them: it stays where it was, a day old, however often we poll
    _read(conn, "sw1", "p3", 24)
    normalize(conn)
    normalize(conn)
    assert _spot(conn) == ("sw1", "p3", 24)
    # and it's back as soon as a read finds it
    _read(conn, "sw1", "p3", 0)
    normalize(conn)
    assert _spot(conn) == ("sw1", "p3", 0)


def test_a_dhcp_reservation_doesnt_make_a_quiet_host_current_but_arp_does(conn):
    _aging_switch(conn, "sw1", 1, "p3")
    _read(conn, "sw1", "p3", 24)
    _arp(conn)                                # a reservation: refreshed every poll
    normalize(conn)
    assert _spot(conn) == ("sw1", "p3", 24)
    pdb.save_sightings(conn, source="opnsense", kind="static",
                       rows=[(MOVER_MAC, "192.0.2.40")])
    normalize(conn)
    assert _spot(conn) == ("sw1", "p3", 24)
    # quiet to its switch at read time, but the firewall talks to it
    pdb.save_sightings(conn, source="opnsense", kind="arp",
                       rows=[(MOVER_MAC, "192.0.2.40")])
    # normalize runs after each source: LibreNMS's comes before this poll's
    # ARP, and the last poll's holds until then, or the host would flicker
    for minutes in (0, 5):
        conn.execute("UPDATE address_sightings SET last_seen = ? WHERE kind = 'arp'",
                     (pdb.now() - minutes * 60,))
        normalize(conn)
        assert _spot(conn) == ("sw1", "p3", 0)
    # ARP lost it too, three hours ago
    conn.execute("UPDATE address_sightings SET last_seen = ? WHERE kind = 'arp'",
                 (pdb.now() - 3 * HOUR,))
    normalize(conn)
    assert _spot(conn) == ("sw1", "p3", 3)


@pytest.mark.parametrize("reserved", [True, False])
@pytest.mark.parametrize("behind", [True, False])
def test_a_host_gone_for_a_week_loses_its_place(conn, reserved, behind):
    # LibreNMS keeps the entry for ten days; the week counts from the sighting
    _aging_switch(conn, "sw1", 1, "p3")
    decl = [("closet", "sw1", "p3")] if behind else []
    place = ("closet", "?") if behind else ("sw1", "p3")
    _read(conn, "sw1", "p3", 6.9 * 24)
    normalize(conn, declared_unmanaged=decl)
    assert _spot(conn)[:2] == place
    _read(conn, "sw1", "p3", 7.1 * 24)
    if reserved:                              # it keeps its address and name
        _arp(conn)
    normalize(conn, declared_unmanaged=decl)
    assert _spot(conn) == ((None, None, 0) if reserved else None)


def test_a_switch_nobody_reads_ages_nothing(conn):
    # sw1's last read is two days old and had the host: no later read lacks it
    _aging_switch(conn, "sw1", 1, "p3", read=48)
    _read(conn, "sw1", "p3", 48)
    normalize(conn)
    assert _spot(conn) == ("sw1", "p3", 0)


@pytest.mark.parametrize("cabled", [True, False])
@pytest.mark.parametrize("behind", [True, False])
def test_a_host_seen_on_another_port_of_its_switch_leaves_the_old_one(conn, behind, cabled):
    # it moved to another VLAN too, so its old entry stays in the table
    _aging_switch(conn, "sw1", 1, "p3", "p5")
    decl = [("closet", "sw1", "p3")] if behind else []
    _read(conn, "sw1", "p3", 0)
    _arp(conn)
    normalize(conn, declared_unmanaged=decl)
    assert _spot(conn)[:2] == (("closet", "?") if behind else ("sw1", "p3"))
    if cabled:
        dev(conn, "hyp1", "vsphere", last_seen=NOW, role="hypervisor", status="up")
    links = [("sw1", "p5", "hyp1", "vmnic0")] if cabled else []
    _read(conn, "sw1", "p3", 1)
    _read(conn, "sw1", "p5", 0, vlan=22)
    normalize(conn, declared_unmanaged=decl, declared_links=links)
    # a cabled port says which way it went, not where: no place, but no old one
    assert _spot(conn)[:2] == ((None, None) if cabled else ("sw1", "p5"))


def test_a_host_seen_on_another_switch_leaves_the_old_one(conn):
    _aging_switch(conn, "sw1", 1, "p3")
    _aging_switch(conn, "sw2", 2, "p7")
    _read(conn, "sw1", "p3", 0)
    normalize(conn)
    assert _spot(conn)[:2] == ("sw1", "p3")
    _read(conn, "sw1", "p3", 1)
    _read(conn, "sw2", "p7", 0)
    normalize(conn)
    assert _spot(conn) == ("sw2", "p7", 0)


def test_a_host_moved_off_a_switch_that_is_down_takes_its_new_place(conn):
    # sw1 died with the host in its last read, so its entry never misses one
    _aging_switch(conn, "sw1", 1, "p3", read=5)
    _aging_switch(conn, "sw2", 2, "p7")
    _read(conn, "sw1", "p3", 5)
    conn.execute("UPDATE devices SET status = 'disabled' WHERE name = 'sw1'")
    normalize(conn)
    assert _spot(conn)[:2] == ("sw1", "p3")
    _read(conn, "sw2", "p7", 0)
    normalize(conn)
    assert _spot(conn) == ("sw2", "p7", 0)


@pytest.mark.parametrize("link", ["lldp", "learned"])
def test_an_uplink_that_sees_a_quiet_host_doesnt_move_it(conn, link):
    # sw2, read after the host woke, learns it on its port toward sw1: that
    # confirms sw1's older entry. Without LLDP, sw1's own MAC there says so.
    _aging_switch(conn, "sw1", 1, "p3", "p1")
    _aging_switch(conn, "sw2", 2, "p2")
    if link == "lldp":
        pdb.upsert_link(conn, a_device="sw1", a_interface="p1",
                        b_device="sw2", b_interface="p2", source="lldp")
    else:
        conn.execute("UPDATE interfaces SET mac = '02:00:00:00:51:01' WHERE name = 'p1'")
        _read(conn, "sw2", "p2", 0, mac="02:00:00:00:51:01")
    _read(conn, "sw1", "p3", 0)
    normalize(conn)
    assert _spot(conn) == ("sw1", "p3", 0)
    _read(conn, "sw1", "p3", 5)
    _read(conn, "sw2", "p2", 0)
    normalize(conn)
    assert _spot(conn)[:2] == ("sw1", "p3")
    if link == "lldp":                      # placed by the old entry, at its age
        assert _spot(conn)[2] == 5


def test_a_chain_without_lldp_doesnt_pull_a_quiet_host_off_its_port(conn):
    # sw1 - sw2 - sw3, no LLDP and no switch MACs known; the host is on sw3
    # p5 and wasn't in sw3's latest read, but was in sw2's and sw1's, on their
    # ports toward sw3. Those ports also learn sw3's other host, on p6 there.
    _aging_switch(conn, "sw1", 1, "p1")
    _aging_switch(conn, "sw2", 2, "p1", "p2")
    _aging_switch(conn, "sw3", 3, "p1", "p5", "p6")
    h1, h2, other = (f"02:00:00:00:99:{n:02x}" for n in (1, 2, 0x66))
    for port, macs in {("sw1", "p1"): (h2, other), ("sw2", "p1"): (h1,),
                       ("sw2", "p2"): (other,), ("sw3", "p1"): (h1, h2),
                       ("sw3", "p6"): (other,)}.items():
        for mac in macs:
            _read(conn, *port, 0, mac=mac)
    _read(conn, "sw3", "p5", 0)
    normalize(conn)
    assert _spot(conn)[:2] == ("sw3", "p5")
    _read(conn, "sw3", "p5", 1)
    _read(conn, "sw2", "p2", 0)
    _read(conn, "sw1", "p1", 0)
    normalize(conn)
    assert _spot(conn)[:2] == ("sw3", "p5")
    # it really moves, to sw1 p7: the other switches learn it the other way
    pdb.upsert_interface(conn, device_id=conn.execute(
        "SELECT id FROM devices WHERE name = 'sw1'").fetchone()[0],
        name="p7", oper_status="up")
    conn.execute("DELETE FROM fdb WHERE mac = ? AND device != 'sw3'", (MOVER_MAC,))
    _read(conn, "sw1", "p7", 0)
    normalize(conn)
    assert _spot(conn) == ("sw1", "p7", 0)


@pytest.mark.parametrize("residue", ["down", "mirror"])
def test_a_down_or_mirror_port_doesnt_move_a_quiet_host(conn, residue):
    _aging_switch(conn, "sw1", 1, "p3", "p5")
    _read(conn, "sw1", "p3", 5)
    _read(conn, "sw1", "p5", 0, vlan=22)
    if residue == "down":
        conn.execute("UPDATE interfaces SET oper_status = 'down' WHERE name = 'p5'")
    else:
        conn.execute("INSERT INTO port_roles (device, interface, role, detail, source) "
                     "VALUES ('sw1', 'p5', 'monitor-dst', 'session 1', 'oxidized')")
    normalize(conn)
    assert _spot(conn) == ("sw1", "p3", 5)


def test_an_old_wired_entry_doesnt_take_a_client_off_its_access_point(conn):
    dev(conn, "ap1", "unifi", last_seen=NOW, role="ap", status="up")
    _aging_switch(conn, "sw1", 1, "p3")
    _read(conn, "sw1", "p3", 5)
    pdb.upsert_endpoint(conn, mac=MOVER_MAC, source="unifi", device="ap1",
                        interface="HouseNet", ip="192.0.2.40")
    normalize(conn)
    assert _spot(conn) == ("ap1", "HouseNet", 0)
    # back on the wire: the switch reports it now
    _read(conn, "sw1", "p3", 0)
    normalize(conn)
    assert _spot(conn) == ("sw1", "p3", 0)


@pytest.mark.parametrize("declared", [True, False])
def test_an_unmanaged_switch_counts_only_the_macs_still_reported(conn, declared):
    # the two hosts that went quiet still say something hangs off the port
    _aging_switch(conn, "sw1", 1, "p3")
    for i, hours in enumerate((0, 30, 30)):
        _read(conn, "sw1", "p3", hours, mac=f"02:00:00:00:77:{i:02x}")
    normalize(conn, declared_unmanaged=[("closet", "sw1", "p3")] if declared else [])
    name = "closet" if declared else "unmanaged@sw1:p3"
    model = conn.execute("SELECT model FROM devices WHERE name = ?", (name,)).fetchone()[0]
    assert "1 MACs" in model
    assert conn.execute("SELECT COUNT(*) FROM endpoints WHERE device = ?",
                        (name,)).fetchone()[0] == 3


def test_entries_without_a_time_are_current(conn):
    # a controller lists only what it sees now, and gives no time
    _aging_switch(conn, "sw1", 1, "p3")
    _aging_switch(conn, "sw2", 2, "p7")
    _read(conn, "sw1", "p3", 5)
    conn.execute("INSERT INTO fdb (device, interface, mac, source) "
                 "VALUES ('sw2', 'p7', ?, 'unifi')", (MOVER_MAC,))
    normalize(conn)
    assert _spot(conn) == ("sw2", "p7", 0)


def test_inferred_switch_behind_a_quiet_mac_named_feeder_is_kept(conn):
    # an unnamed controller switch is stored under its MAC, so the inferred
    # switch's own name carries colons on both sides of the feeding port:
    # the feeder comes from its fdb-inference link, not from the name
    feeder, ghost = "02:00:00:00:00:a1", "unmanaged@02:00:00:00:00:a1:p9"
    dev(conn, feeder, "unifi", last_seen=NOW, role="switch", status="down")
    stale = NOW - EVIDENCE_TTL - 60
    dev(conn, ghost, "inference", last_seen=stale, role="unmanaged-switch")
    conn.execute("INSERT INTO links (a_device, a_interface, b_device, b_interface, "
                 "source, last_seen) VALUES (?, 'p9', ?, '?', 'fdb-inference', ?)",
                 (feeder, ghost, stale))
    _expire_stale_evidence(conn)
    assert get_dev(conn, ghost) is not None
    assert len(links(conn)) == 1


@pytest.mark.parametrize("role", ["routed", "no-vlan"])
@pytest.mark.parametrize("end", ["sw1", "sw2"])
def test_no_vlan_passes_a_port_that_carries_none(conn, role, end):
    """#285: the port has no port_vlans rows, like one whose VLANs aren't
    known, which passes them all."""
    for sw in ("sw1", "sw2"):
        pdb.upsert_device(conn, name=sw, source="librenms", role="switch", status="up")
    pdb.upsert_link(conn, a_device="sw1", a_interface="1/0/1", b_device="sw2",
                   b_interface="1/0/1", source="lldp")
    conn.execute("INSERT INTO device_vlans (device, vid, source) VALUES ('sw1', 24, 'qbridge')")
    vids = lambda: [r[0] for r in conn.execute(
        "SELECT vid FROM device_vlans WHERE device = 'sw2'")]
    normalize(conn)
    assert vids() == [24]
    conn.execute("INSERT INTO port_roles (device, interface, role, detail, source) "
                 "VALUES (?, '1/0/1', ?, 'why', 'oxidized')", (end, role))
    normalize(conn)
    assert vids() == []
    # what you set yourself wins
    normalize(conn, vlan_filters={(end, "1/0/1"): {24}})
    assert vids() == [24]
    # and so do a port's VLANs, if another source has them
    conn.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                 "VALUES (?, '1/0/1', 24, 0, 'test')", (end,))
    normalize(conn)
    assert vids() == [24]


def _serial_link(conn, endpoint):
    pdb.upsert_link(conn, a_device=endpoint, a_interface="p1",
                    b_device="far1", b_interface="p2", source="lldp")


def test_serial_held_by_two_devices_is_not_an_alias(conn):
    # #548: the alias kept whichever row came last
    dev(conn, "sw-a", "snmp", serial="SN-SHARED")
    dev(conn, "sw-b", "unifi", serial="SN-SHARED")
    dev(conn, "far1", "snmp")
    _serial_link(conn, "SN-SHARED")
    normalize(conn)
    assert get_dev(conn, "sw-a") and get_dev(conn, "sw-b")
    assert not conn.execute("SELECT 1 FROM aliases WHERE alias='SN-SHARED'").fetchone()
    assert "SN-SHARED" in {x for r in links(conn) for x in (r[0], r[2])}


def test_serial_held_by_one_device_still_aliases(conn):
    dev(conn, "sw-a", "snmp", serial="SN-ONE")
    dev(conn, "far1", "snmp")
    _serial_link(conn, "SN-ONE")
    normalize(conn)
    assert conn.execute("SELECT canonical FROM aliases WHERE alias='SN-ONE'"
                        ).fetchone()[0] == "sw-a"
    assert {"sw-a", "far1"} == {x for r in links(conn) for x in (r[0], r[2])}


def test_serial_alias_from_an_earlier_poll_is_dropped_when_shared(conn):
    dev(conn, "sw-a", "snmp", serial="SN-LATE")
    normalize(conn)
    assert conn.execute("SELECT 1 FROM aliases WHERE alias='SN-LATE'").fetchone()
    dev(conn, "sw-b", "unifi", serial="SN-LATE")
    normalize(conn)
    assert not conn.execute("SELECT 1 FROM aliases WHERE alias='SN-LATE'").fetchone()


def _alias(conn, alias):
    r = conn.execute("SELECT canonical, kind FROM aliases WHERE alias = ?",
                     (alias,)).fetchone()
    return r and tuple(r)


def test_serial_alias_goes_when_its_device_does(conn):
    # #562: a removed device's serial no longer names it
    dev(conn, "sw-a", "snmp", serial="SN-GONE")
    normalize(conn)
    assert dict(conn.execute("SELECT alias, kind FROM aliases")) == {"SN-GONE": "serial"}
    conn.execute("DELETE FROM devices WHERE name = 'sw-a'")
    normalize(conn)
    assert not conn.execute("SELECT 1 FROM aliases WHERE alias = 'SN-GONE'").fetchone()


def test_serial_alias_follows_the_serial_to_a_new_device(conn):
    dev(conn, "sw-a", "snmp", serial="SN-MOVE")
    normalize(conn)
    conn.execute("UPDATE devices SET serial = NULL WHERE name = 'sw-a'")
    dev(conn, "sw-b", "snmp", serial="SN-MOVE")
    normalize(conn)
    assert _alias(conn, "SN-MOVE") == ("sw-b", "serial")


def test_merge_alias_with_a_serials_text_is_kept(conn):
    # #562: cleanup and serial writes touch serial rows only
    dev(conn, "sw-a", "snmp")
    conn.execute("INSERT INTO aliases (alias, canonical, kind) "
                 "VALUES ('SN-NAME', 'sw-a', 'merge')")
    normalize(conn)
    assert _alias(conn, "SN-NAME") == ("sw-a", "merge")
    dev(conn, "sw-b", "snmp", serial="SN-NAME")    # one device holds it
    normalize(conn)
    assert _alias(conn, "SN-NAME") == ("sw-a", "merge")
    dev(conn, "sw-c", "unifi", serial="SN-NAME")   # now two do
    normalize(conn)
    assert _alias(conn, "SN-NAME") == ("sw-a", "merge")


def test_merge_writes_a_merge_alias(conn):
    dev(conn, "sw1", "librenms", last_seen=NOW, role="switch", status="up")
    dev(conn, "sw1.lan", "unifi", last_seen=NOW, role="switch")
    normalize(conn)
    assert dict(conn.execute("SELECT alias, kind FROM aliases")) == {"sw1.lan": "merge"}


def test_seed_alias_with_a_serials_text_is_kept(conn):
    # #562: an aliases setting outranks a serial, held by one device or none
    dev(conn, "sw-a", "snmp")
    dev(conn, "sw-b", "snmp", serial="SN-SEED")
    normalize(conn, {"SN-SEED": "sw-a"})
    assert _alias(conn, "SN-SEED") == ("sw-a", "seed")
    conn.execute("DELETE FROM devices WHERE name = 'sw-b'")
    normalize(conn, {"SN-SEED": "sw-a"})
    assert _alias(conn, "SN-SEED") == ("sw-a", "seed")
