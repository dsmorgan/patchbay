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
            "speed_bps": speed, "description": description, "mac": mac}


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


def test_snapshot_port_tables_show_the_device_pages_8021q_cells(clean_env, tmp_path):
    vlan = ("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
            "VALUES ('sw1', ?, ?, ?, 'oxidized')")
    t = _snapshot(clean_env, tmp_path,
                  (vlan, ("1/0/1", 1, 0)), (vlan, ("1/0/1", 24, 1)),
                  (vlan, ("1/0/5", 30, 0)),
                  ("INSERT INTO port_roles (device, interface, role, detail, source) "
                   "VALUES ('sw1', '1/0/11', 'monitor-dst', 'session 1', 'oxidized')", ()))
    sw1 = _section(t, "sw1")
    assert "<th>Speed</th><th>802.1Q</th><th>MAC</th>" in sw1
    trunk = _row(sw1, "1/0/1")
    assert 'title="from the device&#39;s backed-up running-config"' in trunk
    assert 'var(--accent)">trunk</span> 1u 24' in trunk
    assert '<span class="muted">access</span> 30' in _row(sw1, "1/0/5")
    assert "port mirror" in _row(sw1, "1/0/11")
    # a port nothing says the VLANs of
    assert "no VLAN configuration parsed" in _row(sw1, "1/0/2–1/0/4 (3)")


def test_snapshot_collapses_idle_runs_and_the_device_page_does_not(
        clean_env, tmp_path, client):
    t = _snapshot(clean_env, tmp_path,
                  ("UPDATE interfaces SET description = 'spare [6]' WHERE name = '1/0/6'", ()),
                  ("INSERT INTO endpoints (mac, ip, device, interface, source, last_seen) "
                   "VALUES ('02:00:00:00:00:09', '192.0.2.9', 'sw1', '1/0/9', 'librenms', 1)",
                   ()))
    sw1 = _section(t, "sw1")
    labels = re.findall(r'<td class="mono"(?: title="[^"]*")?>([^<]+)</td>\s*<td><span class="dot',
                        sw1)
    assert labels == ["1/0/1", "1/0/2–1/0/5 (4)", "1/0/6", "1/0/7", "1/0/8", "1/0/9",
                      "1/0/10", "1/0/11"]
    assert 'title="4 ports alike but for name and MAC"' in sw1
    page = client.get("/device/sw1").text
    assert all(f'<tr id="port-1/0/{n}">' in page for n in range(1, 12))


def test_snapshot_says_when_the_vlans_were_backed_up(clean_env, tmp_path):
    now = pdb.now()
    vlan = ("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
            "VALUES (?, ?, 24, 0, ?)")
    t = _snapshot(clean_env, tmp_path,
                  (vlan, ("sw1", "1/0/1", "oxidized")),
                  (vlan, ("hyp1", "vmnic0", "vsphere")),
                  ("INSERT INTO config_backups VALUES ('sw1', 'oxidized', ?)",
                   (now - 3 * 86400,)),
                  # another source's time is no time for an oxidized row
                  ("INSERT INTO config_backups VALUES ('hyp1', 'oxidized', ?)", (now,)))
    sw1 = _section(t, "sw1")
    assert "802.1Q as of the config backed up" in sw1
    assert "3 d before generation: over a day old" in sw1
    assert "over a day old: a port changed since shows its old setting" in _row(sw1, "1/0/1")
    hyp1 = _section(t, "hyp1")
    assert "backed up" not in hyp1 and "access</span> 24" in hyp1


def test_snapshot_backup_note_is_plain_when_fresh(clean_env, tmp_path):
    t = _snapshot(clean_env, tmp_path,
                  ("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                   "VALUES ('sw1', '1/0/1', 24, 0, 'oxidized')", ()),
                  ("INSERT INTO config_backups VALUES ('sw1', 'oxidized', ?)",
                   (pdb.now() - 7200,)))
    sw1 = _section(t, "sw1")
    assert re.search(r"backed up \d{4}-\d\d-\d\d \d\d:\d\d UTC,\s*<span>2 h before generation</span>",
                     sw1)
    assert "over a day" not in sw1
