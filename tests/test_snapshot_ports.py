"""The snapshot's port tables: the device page's 802.1Q column (#294), runs
of identical idle ports as one row (#296), and the config backup time
behind the VLANs (#297)."""

from __future__ import annotations

import re
import sqlite3

import pytest

from patchbay import db as pdb
from patchbay.snapshot import port_rows
from tests.test_web import client  # noqa: F401


def _port(name, oper="down", speed=None, description=None, mac=None):
    return {"name": name, "oper_status": oper, "admin_status": "up",
            "speed_bps": speed, "description": description, "mac": mac,
            "last_seen": pdb.now()}


def _access(vid):
    return {"mode": "access", "text": str(vid), "why": "from the config",
            "untagged": [vid], "tagged": [], "backup": None}


def _labels(ports, views=None, roles=None, caps=None, busy=()):
    return [r["label"] for r in port_rows(ports, views or {}, roles or {},
                                          caps or {}, set(busy))]


def test_a_run_of_three_or_more_identical_ports_is_one_row():
    ports = [_port(f"1/1/{n}", mac=f"02:00:00:00:00:{n:02x}") for n in range(6, 24)]
    views = {p["name"]: _access(22) for p in ports}
    rows = port_rows(ports, views, {}, {}, set())
    assert [r["label"] for r in rows] == ["1/1/6–1/1/23 (18)"]
    assert rows[0]["run"] == 18
    assert rows[0]["vp"]["text"] == "22" and rows[0]["p"]["oper_status"] == "down"
    assert rows[0]["p"]["mac"] == "varies"      # one per port
    # two alike stay two rows
    assert _labels(ports[:2], views) == ["1/1/6", "1/1/7"]


def test_ports_sort_naturally_before_runs_form():
    ports = [_port(f"1/0/{n}") for n in (10, 1, 2, 11, 3, 9)]
    assert _labels(ports) == ["1/0/1–1/0/3 (3)", "1/0/9–1/0/11 (3)"]


@pytest.mark.parametrize("change, kw", [
    ("description", {"description": "office drop [7]"}),
    ("status", {"oper": "up"}),
    ("speed", {"speed": 10**9}),
])
def test_a_port_that_differs_breaks_the_run(change, kw):
    ports = [_port(f"1/0/{n}", **(kw if n == 4 else {})) for n in range(1, 8)]
    assert _labels(ports) == ["1/0/1–1/0/3 (3)", "1/0/4", "1/0/5–1/0/7 (3)"], change


@pytest.mark.parametrize("field", ["last_speed_bps", "rated_speed_bps"])
def test_a_down_ports_other_speed_breaks_the_run(field):
    """#298: the Speed cell of a down port shows its last and rated speeds,
    so ports that differ in one never share a row."""
    ports = [_port(f"1/0/{n}") for n in range(1, 8)]
    for p in ports:
        p[field] = 10**10 if p["name"] == "1/0/4" else 10**9
    assert _labels(ports) == ["1/0/1–1/0/3 (3)", "1/0/4", "1/0/5–1/0/7 (3)"]


def test_vlans_role_cable_and_endpoints_break_the_run():
    ports = [_port(f"1/0/{n}") for n in range(1, 16)]
    views = {f"1/0/{n}": _access(22) for n in range(1, 16)}
    views["1/0/4"] = _access(30)
    roles = {"1/0/8": ("monitor-dst", "session 1")}
    busy = {"1/0/12"}       # a cable or an endpoint
    assert _labels(ports, views, roles, busy=busy) == [
        "1/0/1–1/0/3 (3)", "1/0/4", "1/0/5–1/0/7 (3)", "1/0/8", "1/0/9–1/0/11 (3)",
        "1/0/12", "1/0/13–1/0/15 (3)"]
    fastiron = [_port(f"ethernet1/1/{n}") for n in range(1, 6)]
    assert _labels(fastiron, busy={"1/1/2"}) == [
        "ethernet1/1/1", "ethernet1/1/2", "ethernet1/1/3–ethernet1/1/5 (3)"]


def test_a_run_needs_consecutive_numbers_on_one_stem():
    ports = [_port(n) for n in ("1/1/47", "1/1/48", "1/2/1", "1/2/2", "1/2/4",
                                "1/2/5", "1/2/6", "lag", "mgmt0")]
    assert _labels(ports) == ["1/1/47", "1/1/48", "1/2/1", "1/2/2",
                              "1/2/4–1/2/6 (3)", "lag", "mgmt0"]


def test_up_ports_never_join_a_run():
    """Only idle ports fold: an up port is in use, whatever else it shows."""
    ports = [_port(f"1/0/{n}", oper="up", speed=10**9) for n in range(1, 6)]
    assert _labels(ports) == [f"1/0/{n}" for n in range(1, 6)]


def test_a_run_keeps_a_shared_mac():
    ports = [_port(f"1/0/{n}", mac="02:00:00:00:00:01") for n in range(1, 4)]
    assert port_rows(ports, {}, {}, {}, set())[0]["p"]["mac"] == "02:00:00:00:00:01"


def _snapshot(clean_env, tmp_path, *statements) -> str:
    from tests.test_web import seed

    db_path = str(tmp_path / "test.db")
    seed(db_path)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    sid = c.execute("SELECT id FROM devices WHERE name = 'sw1'").fetchone()[0]
    for n in range(2, 12):
        pdb.upsert_interface(c, device_id=sid, name=f"1/0/{n}", oper_status="down",
                             mac=f"02:00:00:00:01:{n:02x}")
    for sql, params in statements:
        c.execute(sql, params)
    c.commit(); c.close()
    from patchbay.config import load_settings
    from patchbay.snapshot import write_snapshot

    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    return write_snapshot(load_settings()).read_text()


def _section(t: str, dev: str) -> str:
    i = t.index(f'id="dev-{dev}"')
    return t[i:t.index("</section>", i)]


def _row(section: str, label: str) -> str:
    i = section.index(f">{label}</td>")
    return section[i:section.index("</tr>", i)]


def _backup(device, at, node=None):
    return ("INSERT INTO config_backups (device, source, node, backed_up_at) "
            "VALUES (?, 'oxidized', ?, ?)", (device, node or device, at))


def _vlan_cell(row: str) -> str:
    """The 802.1Q cell: port_cells' fourth <td>, after the port's own."""
    return re.findall(r"<td.*?</td>", row[row.index("</td>") + 5:], re.S)[3]


def test_snapshot_port_tables_show_the_device_pages_8021q_cells(
        clean_env, tmp_path, client):
    vlan = ("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
            "VALUES ('sw1', ?, ?, ?, 'oxidized')")
    t = _snapshot(clean_env, tmp_path,
                  (vlan, ("1/0/1", 1, 0)), (vlan, ("1/0/1", 24, 1)),
                  (vlan, ("1/0/5", 30, 0)),
                  ("INSERT INTO port_roles (device, interface, role, detail, source) "
                   "VALUES ('sw1', '1/0/11', 'monitor-dst', 'session 1', 'oxidized')", ()),
                  _backup("sw1", pdb.now() - 7200))
    sw1 = _section(t, "sw1")
    assert "<th>Speed</th><th>802.1Q</th><th>MAC</th>" in sw1
    trunk = _row(sw1, "1/0/1")
    assert 'title="from the device&#39;s backed-up running-config; backed up ' in trunk
    assert 'var(--accent)">trunk</span> 1u 24' in trunk
    assert '<span class="muted">access</span> 30' in _row(sw1, "1/0/5")
    assert "port mirror" in _row(sw1, "1/0/11")
    # a port nothing says the VLANs of
    assert "no VLAN configuration parsed" in _row(sw1, "1/0/2–1/0/4 (3)")
    # the same cell, character for character, as the Device page's
    page = client.get("/device/sw1").text
    for port in ("1/0/1", "1/0/5", "1/0/11"):
        live = page[page.index(f'<tr id="port-{port}">'):]
        live = live[:live.index("</tr>")]
        assert _vlan_cell(_row(sw1, port)) == _vlan_cell(live), port


def test_snapshot_collapses_idle_runs_and_the_device_page_does_not(
        clean_env, tmp_path, client):
    t = _snapshot(clean_env, tmp_path,
                  ("UPDATE interfaces SET description = 'spare [6]' WHERE name = '1/0/6'", ()),
                  ("INSERT INTO endpoints (mac, ip, device, interface, source, last_seen) "
                   "VALUES ('02:00:00:00:00:09', '192.0.2.9', 'sw1', '1/0/9', 'librenms', 1)",
                   ()))
    sw1 = _section(t, "sw1")
    assert _labels_in(sw1) == ["1/0/1", "1/0/2–1/0/5 (4)", "1/0/6", "1/0/7", "1/0/8",
                               "1/0/9", "1/0/10", "1/0/11"]
    assert 'title="4 ports alike but for name and MAC"' in sw1
    page = client.get("/device/sw1").text
    assert all(f'<tr id="port-1/0/{n}">' in page for n in range(1, 12))


def _labels_in(section: str) -> list[str]:
    return re.findall(r'<td class="mono"(?: title="[^"]*")?>([^<]+)</td>\s*<td[^>]*><span class="dot',
                      section)


def test_snapshot_keeps_remembered_cables_and_alerted_ports_apart(clean_env, tmp_path):
    """A pulled cable that link-down still remembers after the links row
    expired, and a port an open alert names, each keep their own row."""
    t = _snapshot(
        clean_env, tmp_path,
        ("INSERT INTO known_cables (a_device, a_interface, b_device, b_interface, "
         "first_seen, last_up) VALUES ('sw1', '1/0/4', 'sw2', '1/0/1', 1, 1)", ()),
        # a retired one is gone for good
        ("INSERT INTO known_cables (a_device, a_interface, b_device, b_interface, "
         "first_seen, last_up, retired_at) VALUES ('sw1', '1/0/9', 'sw2', '1/0/2', 1, 1, 2)",
         ()),
        ("INSERT INTO alerts (key, rule, category, severity, state, raised_at, about) "
         "VALUES ('port-errors:sw1:1/0/7', 'port-errors', 'port', 'warn', 'active', 1, ?)",
         ('{"devices": ["sw1"], "ports": [["sw1", "1/0/7"]]}',)),
        ("INSERT INTO alerts (key, rule, category, severity, state, raised_at, about) "
         "VALUES ('old', 'port-errors', 'port', 'warn', 'cleared', 1, ?)",
         ('{"devices": ["sw1"], "ports": [["sw1", "1/0/10"]]}',)),
        ("INSERT INTO alerts (key, rule, category, severity, state, raised_at, about) "
         "VALUES ('odd', 'x', 'x', 'warn', 'active', 1, '{\"ports\": [[1, [2]], \"x\"]}')", ()))
    assert _labels_in(_section(t, "sw1")) == [
        "1/0/1", "1/0/2", "1/0/3", "1/0/4", "1/0/5", "1/0/6", "1/0/7",
        "1/0/8–1/0/11 (4)"]


def test_a_port_name_with_a_huge_number_doesnt_cost_the_snapshot():
    """int() refuses more than 4,300 digits; a device names its own ports."""
    huge = "9" * 5000
    ports = [_port(f"1/0/{n}") for n in range(1, 4)] + [_port(huge), _port(huge + "0")]
    assert _labels(ports) == ["1/0/1–1/0/3 (3)", huge, huge + "0"]
    ports = [_port(f"{huge}{n}") for n in range(1, 4)]
    assert _labels(ports) == [f"{huge}1–{huge}3 (3)"]


def test_snapshot_says_why_the_latest_backup_wasnt_read(clean_env, tmp_path):
    """#613: one line, the reason in place of the generic old clause."""
    import json
    now = pdb.now()
    t = _snapshot(clean_env, tmp_path,
                  ("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                   "VALUES ('sw1', '1/0/1', 24, 0, 'oxidized')", ()),
                  _backup("sw1", now - 3 * 86400),
                  ("INSERT INTO raw_payloads (source, endpoint, fetched_at, payload) "
                   "VALUES ('oxidized', 'unread_nodes', ?, ?)", (now, json.dumps(
                       [{"node": "sw1", "device": "sw1", "why": "no_vlans",
                         "at": 1767340800.0}]))))
    sw1 = _section(t, "sw1").replace("&#39;", "'")
    assert ("3 d before generation. patchbay couldn't read VLANs from the latest backup "
            "(2026-01-02 08:00 UTC).") in sw1
    assert "over 36 hours old, so a port" not in sw1
    assert sw1.count("802.1Q as of the config backed up") == 1


def test_snapshot_says_when_the_vlans_were_backed_up(clean_env, tmp_path):
    now = pdb.now()
    vlan = ("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
            "VALUES (?, ?, 24, 0, ?)")
    t = _snapshot(clean_env, tmp_path,
                  (vlan, ("sw1", "1/0/1", "oxidized")),
                  (vlan, ("hyp1", "vmnic0", "vsphere")),
                  _backup("sw1", now - 3 * 86400),
                  # another source's time is no time for an oxidized row
                  _backup("hyp1", now))
    sw1 = _section(t, "sw1")
    assert "802.1Q as of the config backed up" in sw1
    assert "3 d before generation: over 36 hours old" in sw1
    assert "over 36 hours old: a port changed since shows its old setting" in _row(sw1, "1/0/1")
    hyp1 = _section(t, "hyp1")
    assert "backed up" not in hyp1 and "access</span> 24" in hyp1


@pytest.mark.parametrize("age_h, old", [(2, False), (30, False), (40, True)])
def test_snapshot_backup_note_turns_old_after_36_hours(clean_env, tmp_path, age_h, old):
    t = _snapshot(clean_env, tmp_path,
                  ("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                   "VALUES ('sw1', '1/0/1', 24, 0, 'oxidized')", ()),
                  _backup("sw1", pdb.now() - age_h * 3600))
    sw1 = _section(t, "sw1")
    style = ' style="color: var(--warn)"' if old else ""
    assert re.search(r"backed up \d{4}-\d\d-\d\d \d\d:\d\d UTC,\s*"
                     rf"<span{re.escape(style)}>{age_h} h before generation", sw1)
    assert ("over 36 hours" in sw1) is old


@pytest.mark.parametrize("backups", [
    [],                                           # rows from before the table
    [_backup("sw1", None)],                       # a node kept without a time
    [_backup("sw1", 1e9, "sw1"), _backup("sw1", None, "switch-b")],
], ids=["no-row", "null", "one-null"])
def test_snapshot_says_when_the_backup_time_is_unknown(clean_env, tmp_path, backups):
    t = _snapshot(clean_env, tmp_path,
                  ("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                   "VALUES ('sw1', '1/0/1', 24, 0, 'oxidized')", ()), *backups)
    sw1 = _section(t, "sw1")
    assert ('<span style="color: var(--warn)">backup time unknown: a port changed '
            "since may show its old VLANs</span>") in sw1
    cell = _vlan_cell(_row(sw1, "1/0/1"))
    assert "; backup time unknown" in cell and 'style="color: var(--warn)"' in cell
    assert "backed up 20" not in sw1


def _speed_cell(row: str) -> str:
    """The Speed cell: port_cells' third <td>, after the port's own."""
    return re.findall(r"<td.*?</td>", row[row.index("</td>") + 5:], re.S)[2]


def test_snapshot_speed_cells_show_a_down_ports_speeds(clean_env, tmp_path, client):
    """#298: the snapshot's Speed cell is the Device page's, last and rated
    speeds included, on a port row and on a collapsed run."""
    t = _snapshot(clean_env, tmp_path,
                  ("UPDATE interfaces SET last_speed_bps = 1000000000, "
                   "rated_speed_bps = 10000000000 WHERE name = '1/0/2'", ()),
                  ("UPDATE interfaces SET rated_speed_bps = 10000000000 "
                   "WHERE name IN ('1/0/3', '1/0/4', '1/0/5')", ()))
    sw1 = _section(t, "sw1")
    assert _labels_in(sw1)[:3] == ["1/0/1", "1/0/2", "1/0/3–1/0/5 (3)"]
    one = _speed_cell(_row(sw1, "1/0/2"))
    assert "(was 1G)</span>" in one and "10G port</span>" in one
    run = _speed_cell(_row(sw1, "1/0/3–1/0/5 (3)"))
    assert "10G port</span>" in run and "was" not in run
    page = client.get("/device/sw1").text
    live = page[page.index('<tr id="port-1/0/2">'):]
    assert _speed_cell(_row(sw1, "1/0/2")) == _speed_cell(live[:live.index("</tr>")])
