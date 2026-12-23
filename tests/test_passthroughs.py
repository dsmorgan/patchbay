"""Pass-throughs (#642): hosts that a switch learns through gear it can't see
are placed at the far end of it."""

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from patchbay import db as pdb
from patchbay.normalize import (ENDPOINT_TTL, EVIDENCE_TTL, forget_links,
                                moved_placements, normalize)

SRC = "plc-demo"
PAIR = ("adapter-a", "eth", "adapter-b", "eth")
CABLE = ("sw1", "1/0/5", "adapter-a", "eth")
H1, H2, H3 = "02:00:00:00:00:01", "02:00:00:00:00:02", "02:00:00:00:00:03"
FAR_A, FAR_B = ("adapter-a", "eth"), ("adapter-b", "eth")


@pytest.fixture
def net(conn):
    for name, role in (("sw1", "switch"), ("sw2", "switch"),
                       ("adapter-a", "other"), ("adapter-b", "other")):
        pdb.upsert_device(conn, name=name, source="librenms", role=role, status="up")
    return conn


def fdb(conn, mac, port="1/0/5", switch="sw1", age=None):
    seen = None if age is None else (
        datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat()
    conn.execute("INSERT OR REPLACE INTO fdb (device, interface, mac, seen_at) "
                 "VALUES (?, ?, ?, ?)", (switch, port, mac, seen))


def cable(conn, row=CABLE, source=SRC):
    a, ai, b, bi = row
    pdb.upsert_link(conn, a_device=a, a_interface=ai, b_device=b, b_interface=bi,
                    source=source)


def pair(conn, *rows, source=SRC):
    pdb.save_passthroughs(conn, source=source, rows=list(rows or [PAIR]))


def at(conn, mac):
    r = conn.execute("SELECT device, interface FROM endpoints WHERE mac = ?",
                     (mac,)).fetchone()
    return None if r is None else (r["device"], r["interface"])


def row(conn, mac):
    return conn.execute("SELECT * FROM endpoints WHERE mac = ?", (mac,)).fetchone()


def guessed(conn):
    return [r[0] for r in conn.execute(
        "SELECT name FROM devices WHERE source = 'inference'")]


def setup(conn, *macs):
    cable(conn)
    pair(conn)
    for m in macs or (H1, H2, H3):
        fdb(conn, m)


def test_hosts_go_to_the_far_end_and_stay_there(net):
    setup(net)
    normalize(net)
    first = [at(net, m) for m in (H1, H2, H3)]
    normalize(net)
    assert first == [at(net, m) for m in (H1, H2, H3)] == [FAR_B] * 3
    assert not guessed(net)
    assert not net.execute("SELECT 1 FROM links WHERE source IN "
                           "('fdb-uplink', 'fdb-inference')").fetchall()


def test_a_cable_between_the_two_adapters_changes_nothing(net):
    setup(net, H1)
    cable(net, ("adapter-a", "radio", "adapter-b", "radio"))
    normalize(net)
    assert at(net, H1) == FAR_B


def test_rows_are_stored_sorted_replaced_and_checked(net):
    n = pdb.save_passthroughs(net, source=SRC, rows=[
        ("adapter-b", "eth", "adapter-a", "eth"), PAIR,
        ("adapter-a", "?", "adapter-b", "eth"), ("adapter-a", "eth", "adapter-b", ""),
        ("adapter-a", "eth", "adapter-a", "eth")])
    assert n == 1
    assert [tuple(r)[1:5] for r in net.execute("SELECT * FROM passthroughs")] == [PAIR]
    pdb.save_passthroughs(net, source=SRC, rows=None)
    assert net.execute("SELECT COUNT(*) FROM passthroughs").fetchone()[0] == 1
    pdb.save_passthroughs(net, source=SRC, rows=[])
    assert net.execute("SELECT COUNT(*) FROM passthroughs").fetchone()[0] == 0


def test_a_settings_cable_wins_over_the_plugins(net):
    pair(net)
    cable(net, ("sw1", "1/0/7", "adapter-a", "eth"))
    fdb(net, H1, "1/0/5")
    fdb(net, H2, "1/0/7")
    normalize(net, declared_links=[CABLE])
    assert at(net, H1) == FAR_B
    assert at(net, H2) != FAR_B


def test_a_settings_cable_wins_over_one_to_the_other_end(net):
    pair(net)
    cable(net, ("sw1", "1/0/7", "adapter-b", "eth"))
    fdb(net, H1)
    normalize(net, declared_links=[CABLE])
    assert at(net, H1) == FAR_B


def test_two_possible_ports_place_nothing(net):
    setup(net, H1)
    cable(net, ("sw1", "1/0/7", "adapter-a", "eth"))
    normalize(net)
    assert at(net, H1) is None


def test_both_ends_cabled_to_switches_place_nothing(net):
    setup(net, H1)
    cable(net, ("sw2", "3", "adapter-b", "eth"))
    normalize(net)
    assert at(net, H1) is None


def test_a_port_that_also_leads_elsewhere_places_nothing(net):
    setup(net, H1)
    cable(net, ("sw1", "1/0/5", "sw2", "1"), source="lldp")
    normalize(net)
    assert at(net, H1) is None


@pytest.mark.parametrize("other", [("adapter-a", "eth", "adapter-c", "eth"),
                                   ("adapter-c", "eth", "adapter-b", "eth")])
def test_an_end_with_two_peers_places_nothing(net, other):
    setup(net, H1)
    pair(net, PAIR, other)
    normalize(net)
    assert at(net, H1) is None


def test_two_sources_may_report_one_pair(net):
    setup(net, H1)
    pair(net, source="bridge-demo")
    normalize(net)
    assert at(net, H1) == FAR_B


def test_a_host_that_left_the_table_keeps_its_place_and_time(net):
    setup(net, H1)
    normalize(net)
    old = time.time() - 3 * EVIDENCE_TTL
    net.execute("UPDATE endpoints SET last_seen = ?", (old,))
    net.execute("DELETE FROM fdb")
    normalize(net)
    assert at(net, H1) == FAR_B
    assert row(net, H1)["last_seen"] == pytest.approx(old)
    net.execute("UPDATE endpoints SET last_seen = ?", (time.time() - ENDPOINT_TTL - 1,))
    normalize(net)
    assert row(net, H1) is None
    normalize(net)          # the record goes with the row on the next run
    assert not net.execute("SELECT * FROM passthrough_hosts").fetchall()


def test_an_old_mac_entry_does_not_look_fresh(net):
    setup(net, H1)
    fdb(net, H1, age=5 * EVIDENCE_TTL)
    fdb(net, H2, "9", age=0)
    normalize(net)
    assert at(net, H1) == FAR_B
    assert row(net, H1)["last_seen"] == pytest.approx(
        time.time() - 5 * EVIDENCE_TTL, abs=60)


def _gone(net, how):
    if how == "removed":
        pdb.save_passthroughs(net, source=SRC, rows=[])
    elif how == "expired":
        net.execute("UPDATE passthroughs SET last_seen = ?",
                    (time.time() - EVIDENCE_TTL - 1,))
    else:       # the cable is gone
        net.execute("DELETE FROM links WHERE source = ?", (SRC,))


@pytest.mark.parametrize("how", ["removed", "expired", "uncabled"])
@pytest.mark.parametrize("owner", ["fdb", "arp-demo"])
def test_hosts_lose_the_place_and_keep_name_and_address(net, how, owner):
    setup(net, H1, H2)
    normalize(net)
    pdb.upsert_endpoint(net, mac=H1, source=owner, ip="192.0.2.10", hostname="host1")
    net.execute("DELETE FROM fdb")
    _gone(net, how)
    normalize(net)
    kept = row(net, H1)
    assert (kept["device"], kept["ip"], kept["hostname"]) == (None, "192.0.2.10", "host1")
    assert row(net, H2) is None     # nothing but the MAC to say
    assert not net.execute("SELECT * FROM passthrough_hosts").fetchall()


def test_a_source_that_stops_answering_keeps_the_pair_for_two_hours(net):
    setup(net, H1)
    net.execute("UPDATE passthroughs SET last_seen = ?",
                (time.time() - EVIDENCE_TTL + 60,))
    normalize(net)
    assert at(net, H1) == FAR_B


def test_a_cable_that_moves_to_the_other_end(net):
    setup(net, H1)
    pdb.upsert_endpoint(net, mac=H2, source="arp-demo", device="adapter-b",
                        interface="eth", ip="192.0.2.11")    # not ours
    normalize(net)
    net.execute("DELETE FROM links")
    cable(net, ("sw1", "1/0/5", "adapter-b", "eth"))
    normalize(net)
    assert at(net, H1) == FAR_A
    assert at(net, H2) == FAR_B


def test_a_known_device_behind_the_far_end_is_left_alone(net):
    did = net.execute("SELECT id FROM devices WHERE name = 'sw2'").fetchone()[0]
    pdb.upsert_interface(net, device_id=did, name="eth0", mac=H3)
    setup(net, H1, H3)
    normalize(net)
    assert at(net, H1) == FAR_B
    assert at(net, H3) is None
    assert not net.execute("SELECT 1 FROM links WHERE source = 'fdb-uplink'").fetchall()


def test_hosts_leave_the_guessed_switch_on_the_port(net):
    for m in (H1, H2, H3):
        fdb(net, m)
    normalize(net)
    assert at(net, H1) == ("unmanaged@sw1:1/0/5", "?")
    # H3 has left the table: it moves too, with the time it was last seen
    net.execute("DELETE FROM fdb WHERE mac = ?", (H3,))
    old = row(net, H3)["last_seen"]
    cable(net)
    pair(net)
    normalize(net)
    assert [at(net, m) for m in (H1, H2, H3)] == [FAR_B] * 3
    assert row(net, H3)["last_seen"] == old
    pdb.save_passthroughs(net, source=SRC, rows=[])
    normalize(net)
    assert at(net, H3) is None


def test_another_switchs_own_port_wins(net):
    setup(net, H1, H2)
    fdb(net, H1, "4", switch="sw2")
    normalize(net)
    normalize(net)
    assert at(net, H1) == ("sw2", "4")
    assert at(net, H2) == FAR_B
    pdb.save_passthroughs(net, source=SRC, rows=[])
    normalize(net)
    assert at(net, H1) == ("sw2", "4")      # that port's evidence made it


def test_a_host_that_moves_to_a_cabled_port_of_the_switch_loses_the_place(net):
    setup(net, H1)
    cable(net, ("sw1", "1/0/1", "sw2", "1"), source="lldp")
    normalize(net)
    pdb.upsert_endpoint(net, mac=H1, source="arp-demo", ip="192.0.2.12")
    assert moved_placements(net) == set()
    net.execute("DELETE FROM fdb")
    fdb(net, H1, "1/0/1")
    normalize(net)
    assert at(net, H1) == (None, None)


def test_a_wireless_client_stays_on_its_access_point(net):
    pdb.upsert_device(net, name="ap1", source="unifi", role="ap", status="up")
    pdb.upsert_endpoint(net, mac=H1, source="unifi", device="ap1", interface="ssid1")
    setup(net, H1)
    fdb(net, H1, age=5 * EVIDENCE_TTL)
    fdb(net, H2, "9", age=0)
    normalize(net)
    assert at(net, H1) == ("ap1", "ssid1")
    pdb.save_passthroughs(net, source=SRC, rows=[])
    normalize(net)
    assert at(net, H1) == ("ap1", "ssid1")


def test_aliases_and_merged_names(net):
    cable(net, ("SW1.example.net", "1/0/5", "plc-old", "eth"))
    pair(net, ("plc-old", "eth", "Adapter-B.example.net", "eth"))
    fdb(net, H1)
    for _ in range(2):
        normalize(net, seed_aliases={"plc-old": "adapter-a"})
        assert at(net, H1) == FAR_B
    assert [tuple(r)[1:5] for r in net.execute("SELECT * FROM passthroughs")] == [PAIR]
    # an alias entered later renames the record with the rows it covers
    normalize(net, seed_aliases={"plc-old": "adapter-a", "adapter-b": "far1"})
    assert at(net, H1) == ("far1", "eth")
    assert [r["device"] for r in net.execute("SELECT * FROM passthrough_hosts")] == ["far1"]


def test_a_switch_port_named_by_its_description(net):
    did = net.execute("SELECT id FROM devices WHERE name = 'sw1'").fetchone()[0]
    pdb.upsert_interface(net, device_id=did, name="1/0/5", description="office")
    cable(net, ("sw1", "office", "adapter-a", "eth"))
    pair(net)
    fdb(net, H1)
    normalize(net)
    assert at(net, H1) == FAR_B


def test_a_name_only_cable(net):
    pair(net)
    fdb(net, H1)
    normalize(net, declared_links=[("sw1", "1/0/5", "adapter-a", "?")])
    assert at(net, H1) == FAR_B


def test_a_declared_unmanaged_switch_keeps_its_port(net):
    setup(net, H1)
    normalize(net, declared_unmanaged=[("desk", "sw1", "1/0/5")])
    assert at(net, H1) != FAR_B


def test_a_removed_device_takes_its_pass_through_with_it(net):
    setup(net, H1)
    net.execute("DELETE FROM devices WHERE name = 'adapter-b'")
    forget_links(net, ["adapter-b"])
    assert not net.execute("SELECT * FROM passthroughs").fetchall()


def test_without_a_pass_through_a_cabled_port_places_nothing(net):
    cable(net)
    for m in (H1, H2, H3):
        fdb(net, m)
    normalize(net)
    assert not net.execute("SELECT * FROM endpoints").fetchall()


def test_core_names_no_plugin():
    root = Path(__file__).resolve().parents[1] / "src" / "patchbay"
    for name in ("passthroughs.py", "normalize.py", "db.py"):
        text = (root / name).read_text().lower()
        assert not [w for w in ("powerline", "moca", "plc", SRC)
                    if w in text.replace("powerline pair", "")], name
