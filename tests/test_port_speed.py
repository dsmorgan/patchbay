"""A down port's speeds (#298): the rating its interface name states, the
speed it last ran at, and how the port tables show them."""

import sqlite3

import pytest
from fastapi.testclient import TestClient

from patchbay import db as pdb
from patchbay.collectors.librenms import _last_speed
from patchbay.normalize import normalize
from patchbay.ports import LINK_TIERS, best_speed, link_rate, rated_speed

M, G = 1_000_000, 1_000_000_000


@pytest.mark.parametrize("name, bps", [
    # FastIron's ifDescr, and the forms its ifName and ifAlias take
    ("10GigabitEthernet1/2/2", 10 * G),
    ("GigabitEthernet1/1/1", G),
    ("ethernet1/1/10", None),
    # Netgear M4300's ifDescr: the token, never the unit/slot/port numbers
    ("Unit: 1 Slot: 0 Port: 15 10G - Level", 10 * G),
    ("Unit: 1 Slot: 0 Port: 1 Gigabit - Level", G),
    ("Unit: 1 Slot: 0 Port: 2 2.5G - Level", 2_500 * M),
    # ...whose port number is no rate
    ("Unit: 1 Slot: 0 Port: 10 Gigabit - Level", G),
    ("Unit: 1 Slot: 0 Port: 25 Gigabit - Level", G),
    ("Unit: 2 Slot: 0 Port: 10 10G - Level", 10 * G),
    ("Unit: 1 Slot: 0 Port: 15", None),
    ("Slot:0 Port:10 Gigabit - Level", G),
    # Extreme EXOS and D-Link: a model, then the port. The model's figures
    # are no rating
    ("X440G2-48p-10G4 Port 1", None),
    ("X460G2-24t-10G4 Port 25", None),
    ("X450-G2-48p-10G4 Port 3", None),
    ("D-Link DGS-1210-28 Port 10", None),
    ("CPU Interface for Slot: 5 Port: 1", None),
    ("1/0/15", None),
    # Cisco IOS / IOS XR / NX-OS long names
    ("TenGigabitEthernet1/0/1", 10 * G),
    ("TenGigE0/0/0/1", 10 * G),
    ("TwentyFiveGigE1/0/1", 25 * G),
    ("FortyGigabitEthernet1/1/1", 40 * G),
    ("FiftyGigE1/0/1", 50 * G),
    ("HundredGigE1/0/49", 100 * G),
    ("TwoHundredGigE0/0/0/0", 200 * G),
    ("FourHundredGigE0/0/0/0", 400 * G),
    ("TwoGigabitEthernet1/0/1", 2_500 * M),     # Cisco's 2.5G multigigabit
    ("FiveGigabitEthernet1/0/1", 5 * G),
    ("FastEthernet0/1", 100 * M),
    ("Ethernet1/1", None),
    # HPE Comware and Huawei
    ("Ten-GigabitEthernet1/0/49", 10 * G),
    ("ten-gigabitEthernet 1/0/25 : fiber", 10 * G),
    # the Five of Twenty-Five is no rating of its own
    ("Twenty-FiveGigE1/0/1", 25 * G),
    ("Twenty-FiveGigE1/0/1.100", 25 * G),
    ("Forty-GigE1/0/53", 40 * G),
    ("Hundred-GigE1/0/1", 100 * G),
    ("Two-HundredGigE1/0/1", 200 * G),
    ("Four-HundredGigE1/0/1", 400 * G),
    ("M-GigabitEthernet0/0/0", G),
    ("XGigabitEthernet0/0/1", 10 * G),
    ("25GE1/0/1", 25 * G),
    ("100GE1/0/1", 100 * G),
    # generic tokens and NIC descriptions
    ("10G", 10 * G),
    ("SFP+ 10GbE", 10 * G),
    ("Realtek PCIe 2.5GbE Family Controller", 2_500 * M),
    ("Mellanox ConnectX-4 Lx 25GbE", 25 * G),
    ("Broadcom BCM57416 NetXtreme-E 10GBase-T RDMA Ethernet Controller", 10 * G),
    ("10/100/1000BASE-T", G),
    ("10/100BaseTX", 100 * M),
    ("1000M", G),
    ("40G-QSFP", None),
    ("5G", 5 * G),
    ("25Gbps", 25 * G),
    ("10GBASE-T", 10 * G),
    ("1000BASE-T", G),
    ("100BASE-TX", 100 * M),
    ("100M", 100 * M),
    ("Intel(R) 82599 10 Gigabit Dual Port Network Connection", 10 * G),
    ("Intel(R) Ethernet Controller X710 for 10GbE SFP+", 10 * G),
    ("Intel(R) I210 Gigabit Network Connection", G),
    ("Broadcom NetXtreme Gigabit Ethernet", G),
    # abbreviations at the start of a name
    ("Te1/0/1", 10 * G),
    ("Gi1/0/1", G),
    ("Fa0/1", 100 * M),
    ("Fo1/1/1", 40 * G),
    ("Hu1/0/49", 100 * G),
    ("xe-0/0/0", 10 * G),
    ("ge-0/0/0", G),
    ("fe-0/0/0", 100 * M),
    # NIC descriptions: a count before "port" makes it no position
    ("Broadcom P210P Dual-port 10 Gigabit Ethernet Adapter", 10 * G),
    ("QLogic Dual Port 10 Gigabit Ethernet CNA", 10 * G),
    ("Cisco 2-Port 10 Gigabit Ethernet Modular Port Adapter with XFP", 10 * G),
    ("Chelsio T520 2 port 10 Gigabit Ethernet", 10 * G),
    ("Intel(R) Ethernet Server Adapter X520 Dual Port 10 Gigabit", 10 * G),
    # ...while without one, "Port 10 Gigabit" is port 10 at 1G or a 10G
    # port: doubt states none
    ("Port 10 Gigabit Ethernet", None),
    ("Port 25 Gigabit Ethernet", None),
    ("Slot 1 Port 10 Gigabit", None),
    ("Port1 Gigabit", None),
    ("Port 10 10G - Level", 10 * G),
    # a count's x is not Huawei's X (10G)
    ("4xGigabit", None),
    ("2xGigabitEthernet", None),
    ("Quad 1xGigE", None),
    # a figure starting a label
    ("5G NR modem", None),
    ("10G uplink", None),
    ("10G-to-core", None),
    ("1G-uplink", None),
    ("25G1/0/1", 25 * G),
    ("10 Gbps", 10 * G),
    # names that state nothing
    ("et-0/0/0", None),                         # Juniper: 25G to 400G
    ("Tw1/0/1", None),                          # Cisco: 2.5G, but Twe is 25G
    ("Management", None),
    ("mgmt0", None),
    ("Port-channel1", None),
    ("Vlan100", None),
    ("lag 1", None),
    ("eth0", None),
    ("vmx0", None),
    ("ix0", None),
    ("Port 1", None),
    ("sfp-sfpplus1", None),
    ("Intel(R) PRO/1000 MT Network Connection", None),
    ("gigantic", None),
    ("", None),
    (None, None),
    # labels someone chose: a figure in one is no rating
    ("ether2-10G-uplink", None),
    ("Adaptive Security Appliance 'GigabitEthernet0/0' interface", None),
    ("Adaptive Security Appliance 'inside-10G' interface", None),
    ("Quectel 5G modem", None),
    ("wwan0 5G", None),
    ("LAN 2.5G", None),
    ("eth1 (10Gbps)", None),
    ("AppGigabitEthernet1/0/1", None),         # Cisco's virtual app port
    ("MultiGE0/0/1", None),
    ("QLogic 1/10GbE Server Adapter", None),   # two rates: no rating
    # digits that look like a rate but aren't a link tier
    ("16G FC", None),
    ("8 Gb FC", None),
    ("3G", None),
    ("7 Gigabit", None),
])
def test_rated_speed_reads_the_interface_name(name, bps):
    assert rated_speed(name) == bps


def test_rated_speed_takes_the_first_name_that_states_one():
    # ifDescr first, then ifName
    assert rated_speed("TenGigabitEthernet1/0/1", "Gi1/0/1") == 10 * G
    assert rated_speed("Unit: 1 Slot: 0 Port: 15", "xe-0/0/15") == 10 * G
    assert rated_speed(None, "1/0/15") is None
    assert rated_speed() is None


def test_every_rating_is_a_link_tier():
    assert all(rated_speed(n) in LINK_TIERS for n in (
        "10G", "TenGigE0/0/0/1", "FastEthernet0/1", "2.5GbE"))


@pytest.mark.parametrize("raw, bps", [
    (10_000_000_000, 10 * G),
    ("10000000000", 10 * G),                    # a numeric string
    (1_000_000_000, G),
    (100_000_000, 100 * M),
    (20_000_000_000, 20 * G),                   # a LAG of two 10G ports
    (1_410_065_408, 10 * G),                    # 10G, 32-bit wrapped
    (1_410_000_000, 10 * G),
    (4_294_967_295, None),                      # the 32-bit ceiling: junk
    (0, None),                                  # never up
    (None, None),
    (-1, None),
    (1_544_000, None),                          # not whole Mbit/s
    (1_600_000_000_000, None),                  # beyond any port
    ("fast", None),
    (True, None),
    (10.5, None),                               # 10 bit/s
])
def test_last_speed_keeps_only_a_plausible_link_rate(raw, bps):
    assert _last_speed(raw) == bps


@pytest.mark.parametrize("bps, rate", [
    (10 * G, 10 * G), (G, G), (20 * G, 20 * G), (800 * G, 800 * G),
    (4_294_967_295, None), (1_544_000, None), (0, None), (-G, None),
    (None, None), (True, None), ("1000000000", None), (801 * G, None),
    (1e9, G), (1.5e6, None),
])
def test_link_rate(bps, rate):
    assert link_rate(bps) == rate


def test_best_speed_takes_no_rating_from_a_model_string():
    assert best_speed({"speed_bps": 0, "last_speed_bps": G,
                       "rated_speed_bps": rated_speed("X440G2-48p-10G4 Port 1")}) == G


def test_best_speed_is_the_most_a_port_is_known_to_run():
    assert best_speed({"speed_bps": None, "last_speed_bps": G,
                       "rated_speed_bps": 10 * G}) == 10 * G
    assert best_speed({"speed_bps": G, "last_speed_bps": None,
                       "rated_speed_bps": 0}) == G
    assert best_speed({"speed_bps": 0, "last_speed_bps": 25 * G,
                       "rated_speed_bps": 10 * G}) == 25 * G
    assert best_speed({"speed_bps": None, "last_speed_bps": None,
                       "rated_speed_bps": 0}) is None
    # a row from an older database lacks the columns
    assert best_speed({"speed_bps": G}) == G


def _conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    pdb.init(c)
    return c


def test_init_adds_the_speed_columns_to_an_older_database():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE interfaces (id INTEGER PRIMARY KEY, device_id INTEGER "
              "NOT NULL, name TEXT NOT NULL, ifindex INTEGER, admin_status TEXT, "
              "oper_status TEXT, speed_bps INTEGER, mac TEXT, description TEXT, "
              "last_seen REAL, UNIQUE (device_id, name))")
    c.execute("INSERT INTO interfaces (device_id, name, speed_bps) VALUES (1, '1/0/1', 0)")
    pdb.init(c)
    cols = {r[1] for r in c.execute("PRAGMA table_info(interfaces)")}
    assert {"last_speed_bps", "rated_speed_bps", "last_speed_at"} <= cols
    assert c.execute("SELECT last_speed_bps, rated_speed_bps, last_speed_at "
                     "FROM interfaces").fetchone() == (None, None, None)


def _port(c, name="1/0/1"):
    return c.execute("SELECT * FROM interfaces WHERE name = ?", (name,)).fetchone()


def test_an_up_port_records_the_speed_it_runs_at():
    c = _conn()
    sid = pdb.upsert_device(c, name="sw-a", source="librenms", role="switch")
    pdb.upsert_interface(c, device_id=sid, name="1/0/1", oper_status="up",
                         speed_bps=10 * G)
    assert _port(c)["last_speed_bps"] == 10 * G
    # down: its speed goes, the last one stays
    pdb.upsert_interface(c, device_id=sid, name="1/0/1", oper_status="down",
                         speed_bps=0)
    assert (_port(c)["speed_bps"], _port(c)["last_speed_bps"]) == (0, 10 * G)
    # a speed reported for a down port is not a speed it ran at
    pdb.upsert_interface(c, device_id=sid, name="1/0/1", oper_status="down",
                         speed_bps=G)
    assert _port(c)["last_speed_bps"] == 10 * G
    # back up at another speed
    pdb.upsert_interface(c, device_id=sid, name="1/0/1", oper_status="up",
                         speed_bps=G)
    assert _port(c)["last_speed_bps"] == G
    # an up port that reports no speed leaves it alone
    pdb.upsert_interface(c, device_id=sid, name="1/0/1", oper_status="up")
    assert _port(c)["last_speed_bps"] == G
    # ...and so does one whose speed can't be a link's: never "(was 4.3G)"
    pdb.upsert_interface(c, device_id=sid, name="1/0/1", oper_status="up",
                         speed_bps=4_294_967_295)
    assert _port(c)["last_speed_bps"] == G


def test_a_last_speed_passed_for_a_down_port_only_fills_a_gap():
    """A source's word on what a down port ran at (LibreNMS's ifSpeed_prev)
    seeds the last speed; it never replaces one patchbay saw."""
    c = _conn()
    sid = pdb.upsert_device(c, name="sw-a", source="librenms", role="switch")
    pdb.upsert_interface(c, device_id=sid, name="1/0/1", oper_status="down",
                         last_speed_bps=G)
    assert _port(c)["last_speed_bps"] == G
    pdb.upsert_interface(c, device_id=sid, name="1/0/1", oper_status="down",
                         last_speed_bps=10 * G)
    assert _port(c)["last_speed_bps"] == G
    pdb.upsert_interface(c, device_id=sid, name="1/0/2", oper_status="up",
                         speed_bps=10 * G)
    pdb.upsert_interface(c, device_id=sid, name="1/0/2", oper_status="down",
                         speed_bps=0, last_speed_bps=G)
    assert _port(c, "1/0/2")["last_speed_bps"] == 10 * G


def test_merge_keeps_the_speeds_from_the_duplicate():
    """The fold list must name the new columns, or a device LibreNMS
    re-creates by FQDN loses them on every merge."""
    c = _conn()
    prim = pdb.upsert_device(c, name="sw-a", source="librenms", role="switch",
                             status="up")
    dup = pdb.upsert_device(c, name="sw-a.example.net", source="unifi",
                            role="switch", status="up")
    pdb.upsert_interface(c, device_id=prim, name="1/0/1", oper_status="down")
    pdb.upsert_interface(c, device_id=dup, name="1/0/1", oper_status="down",
                         last_speed_bps=10 * G, rated_speed_bps=10 * G)
    c.execute("UPDATE interfaces SET last_seen = last_seen - 600 WHERE device_id = ?",
              (dup,))
    normalize(c)
    row = c.execute("SELECT i.last_speed_bps, i.rated_speed_bps FROM interfaces i "
                    "JOIN devices d ON d.id = i.device_id WHERE d.name = 'sw-a'"
                    ).fetchone()
    assert tuple(row) == (10 * G, 10 * G)


def _merged_last_speed(c):
    normalize(c)
    rows = c.execute("SELECT d.name, i.last_speed_bps FROM interfaces i "
                     "JOIN devices d ON d.id = i.device_id").fetchall()
    assert [r[0] for r in rows] == ["sw-a"]
    return rows[0][1]


@pytest.mark.parametrize("fresher_device", ["sw-a", "sw-a.example.net"])
def test_merge_keeps_patchbays_own_last_speed_over_a_seeded_one(fresher_device):
    """One copy saw the port run at 10G; a fresher copy of the down port
    carries LibreNMS's ifSpeed_prev of 1G. The sighting wins, whichever
    device row the merge keeps."""
    c = _conn()
    seen = pdb.upsert_device(c, name="sw-a", source="librenms", role="switch",
                             status="up")
    pdb.upsert_interface(c, device_id=seen, name="1/0/1", oper_status="up",
                         speed_bps=10 * G)
    c.execute("UPDATE interfaces SET last_seen = last_seen - 600, "
              "last_speed_at = last_speed_at - 600")
    seeded = pdb.upsert_device(c, name="sw-a.example.net", source="librenms",
                               role="switch", status="up")
    pdb.upsert_interface(c, device_id=seeded, name="1/0/1", oper_status="down",
                         speed_bps=0, last_speed_bps=G)
    c.execute("UPDATE devices SET last_seen = last_seen - 900 WHERE name != ?",
              (fresher_device,))
    assert _merged_last_speed(c) == 10 * G


def test_merge_takes_the_later_of_two_sightings():
    c = _conn()
    old = pdb.upsert_device(c, name="sw-a", source="librenms", role="switch",
                            status="up")
    pdb.upsert_interface(c, device_id=old, name="1/0/1", oper_status="up",
                         speed_bps=G)
    c.execute("UPDATE interfaces SET last_seen = last_seen - 600, "
              "last_speed_at = last_speed_at - 600")
    c.execute("UPDATE devices SET last_seen = last_seen + 60")   # the primary
    new = pdb.upsert_device(c, name="sw-a.example.net", source="librenms",
                            role="switch", status="up")
    pdb.upsert_interface(c, device_id=new, name="1/0/1", oper_status="up",
                         speed_bps=10 * G)
    pdb.upsert_interface(c, device_id=new, name="1/0/1", oper_status="down",
                         speed_bps=0)
    assert _merged_last_speed(c) == 10 * G


@pytest.fixture()
def pages(clean_env, tmp_path):
    import patchbay.web as web
    c = sqlite3.connect(tmp_path / "test.db")
    c.row_factory = sqlite3.Row
    pdb.init(c)
    sid = pdb.upsert_device(c, name="sw-a", source="librenms", role="switch",
                            mgmt_ip="192.0.2.2", status="up")
    for name, fields in (
            # up: unchanged, whatever it is rated
            ("1/0/1", dict(oper_status="up", speed_bps=G, rated_speed_bps=10 * G)),
            # down after running at 10G in a 10G port: one fact, said once
            ("1/0/2", dict(oper_status="down", last_speed_bps=10 * G,
                           rated_speed_bps=10 * G)),
            # down after running at 1G in a 10G port
            ("1/0/3", dict(oper_status="down", last_speed_bps=G,
                           rated_speed_bps=10 * G)),
            # never up, but its name rates it
            ("1/0/4", dict(oper_status="down", rated_speed_bps=10 * G)),
            # nothing known
            ("1/0/5", dict(oper_status="down", rated_speed_bps=0))):
        pdb.upsert_interface(c, device_id=sid, name=name, **fields)
    c.commit()
    c.close()
    return TestClient(web.app)


def _speed_cell(text, port):
    row = text.split(f">{port}<", 1)[1].split("</tr>", 1)[0]
    return [td for td in row.split("<td") if 'class="mono">' in td][0]


@pytest.mark.parametrize("page", ["/device/sw-a", "/ports?state=all"])
def test_port_tables_show_a_down_ports_speeds(pages, page):
    text = pages.get(page).text
    up = _speed_cell(text, "1/0/1")
    assert "1G" in up and "was" not in up and "port</span>" not in up
    same = _speed_cell(text, "1/0/2")
    assert "(was 10G)" in same and "10G port" not in same
    slower = _speed_cell(text, "1/0/3")
    assert "(was 1G)" in slower and "10G port" in slower
    assert "read from the interface name" in slower
    never = _speed_cell(text, "1/0/4")
    assert "was" not in never and "10G port" in never
    unknown = _speed_cell(text, "1/0/5")
    assert "was" not in unknown and "port</span>" not in unknown
