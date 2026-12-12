"""The upgrade report (#327)."""

import json
import os
import sqlite3
import types

import pytest

from patchbay import db, premigrate, release, review, upgrade_notes, upgrade_report as ur


def seed(path, *, links=(), vlans=(), alerts=(), lines=(), configured=("a", "b")):
    with db.connect(path) as conn:
        db.init(conn)
        conn.execute("DELETE FROM links")
        for a, ai, b, bi, s in links:
            conn.execute("INSERT INTO links (a_device,a_interface,b_device,b_interface,source) "
                         "VALUES (?,?,?,?,?)", (a, ai, b, bi, s))
        for d, i, v, t in vlans:
            conn.execute("INSERT INTO port_vlans (device,interface,vid,tagged,source) "
                         "VALUES (?,?,?,?,'x')", (d, i, v, t))
        for k, sev in alerts:
            conn.execute("INSERT INTO alerts (key,rule,category,severity,state,raised_at) "
                         "VALUES (?,'r','c',?,'active',1)", (k, sev))
        db.save_configured_sources(conn, list(configured))
        db.save_last_poll(conn, list(lines))


def upgraded(tmp_path, monkeypatch, backup=True, assumed=False):
    path = str(tmp_path / "p.db")
    seed(path, links=[("s1", "1", "s2", "1", "lldp"), ("s1", "2", "s3", "1", "lldp")],
         vlans=[("s1", "1", 10, 0), ("s1", "2", 20, 1)], alerts=[("k1", "warn")],
         lines=["[ok]   a: 3 devices", "[ok]   b: 2 aps", "[ok]   normalize: x"])
    if backup:
        bdir = premigrate.backup_dir(path)
        os.makedirs(bdir)
        name = premigrate.backup_name(None if assumed else "0.34.0", "0.35.0")
        db.backup(path, os.path.join(bdir, name))
    # the model after the upgrade
    with db.connect(path) as conn:
        conn.execute("DELETE FROM links WHERE a_interface = '2'")
        conn.execute("UPDATE links SET source = 'unifi'")
        conn.execute("INSERT INTO links (a_device,a_interface,b_device,b_interface,source) "
                     "VALUES ('s9','1','s8\nfake','1','lldp')")
        conn.execute("DELETE FROM port_vlans WHERE vid = 10")
        conn.execute("UPDATE port_vlans SET tagged = 0")
        conn.execute("UPDATE alerts SET severity = 'crit'")
        conn.execute("INSERT INTO alerts (key,rule,category,severity,state,raised_at) "
                     "VALUES ('k2','r','c','warn','active',1)")
        db.save_last_poll(conn, ["[ok]   a: 3 devices", "[fail] b: <b>boom</b>"])
        db.set_state(conn, upgrade_notes.STATE_KEY, json.dumps(
            {"from": "0.34.0", "to": "0.35.0", "at": 1000.5, "assumed": assumed}))
        conn.commit()
    return path


def items(path):
    with db.connect(path) as conn:
        return review.active(conn)


def test_the_report_lists_what_changed(tmp_path, monkeypatch):
    path = upgraded(tmp_path, monkeypatch)
    with db.connect(path) as conn:
        assert ur.report_once(conn, path) is True
    [it] = items(path)
    assert it["kind"] == "report" and "0.35.0" in it["title"]
    b = it["body"]
    assert "a: ok: 3 devices -> ok: 3 devices" in b
    assert "b: ok: 2 aps -> fail: <b>boom</b>" in b          # stored as text; Jinja escapes it
    assert "normalize" not in b
    assert "Links: 1 added, 1 removed, 1 changed" in b
    assert "+ s9:1 - s8 fake:1 (lldp)" in b                  # a newline can't add a line
    assert "~ s1:1 - s2:1 (lldp -> unifi)" in b
    assert "Port VLANs: 0 added, 1 removed, 1 changed" in b
    assert "- s1:1 VLAN 10 (untagged)" in b
    assert "~ s1:2 VLAN 20 (tagged -> untagged)" in b
    assert "Alerts: 1 added, 0 removed, 1 changed" in b and "k1 (warn, active -> crit, active)" in b


def test_it_appears_once_and_stays_dismissed(tmp_path, monkeypatch):
    path = upgraded(tmp_path, monkeypatch)
    with db.connect(path) as conn:
        assert ur.report_once(conn, path)
        assert not ur.report_once(conn, path)
        review.dismiss(conn, items(path)[0]["id"])
        conn.commit()
        assert not ur.report_once(conn, path)
    assert items(path) == []


def test_no_upgrade_no_report(tmp_path):
    path = str(tmp_path / "n.db")
    seed(path)
    with db.connect(path) as conn:
        assert not ur.report_once(conn, path)
    assert items(path) == []


def test_a_missing_backup_is_said_briefly(tmp_path, monkeypatch):
    path = upgraded(tmp_path, monkeypatch, backup=False)
    with db.connect(path) as conn:
        assert ur.report_once(conn, path)
    [it] = items(path)
    assert "gone" in it["body"] and "Links" not in it["body"]


def test_an_unrecorded_database_finds_its_backup(tmp_path, monkeypatch):
    path = upgraded(tmp_path, monkeypatch, assumed=True)
    with db.connect(path) as conn:
        ur.report_once(conn, path)
    assert "Links:" in items(path)[0]["body"]


def test_the_backup_is_not_written(tmp_path, monkeypatch):
    path = upgraded(tmp_path, monkeypatch)
    bdir = premigrate.backup_dir(path)
    [name] = os.listdir(bdir)
    before = (os.path.getmtime(os.path.join(bdir, name)),
              open(os.path.join(bdir, name), "rb").read())
    with db.connect(path) as conn:
        ur.report_once(conn, path)
    assert os.listdir(bdir) == [name]
    assert before == (os.path.getmtime(os.path.join(bdir, name)),
                      open(os.path.join(bdir, name), "rb").read())


def test_rows_are_capped(tmp_path, monkeypatch):
    path = upgraded(tmp_path, monkeypatch)
    with db.connect(path) as conn:
        for i in range(30):
            conn.execute("INSERT INTO links (a_device,a_interface,b_device,b_interface,source) "
                         "VALUES ('x',?, 'y',?, 'lldp')", (str(i), str(i)))
        conn.commit()
        ur.report_once(conn, path)
    b = items(path)[0]["body"]
    assert "+21 more" in b and b.count("\n  + x:") == ur.CAP - 1  # s9 sorts first


def test_a_bug_never_fails_and_counts_as_reported(tmp_path, monkeypatch):
    path = upgraded(tmp_path, monkeypatch)
    monkeypatch.setattr(ur, "diff", lambda *a: 1 / 0)
    with db.connect(path) as conn:
        ur.report_once(conn, path)
        assert not ur.report_once(conn, path)
    assert "couldn't compare" in items(path)[0]["body"]


def test_run_waits_for_a_full_poll(tmp_path, monkeypatch):
    path = upgraded(tmp_path, monkeypatch)
    st = types.SimpleNamespace(db_path=path, declarations_readable=True)
    ur.run(st, types.SimpleNamespace(ran=True), full=False)
    ur.run(st, types.SimpleNamespace(ran=False), full=True)
    assert items(path) == []
    ur.run(st, types.SimpleNamespace(ran=True), full=True)
    assert len(items(path)) == 1


def test_the_demo_sample_renders():
    title, body = ur.sample()
    assert "Links: 1 added" in body and "unifi: ok: 3 APs -> fail: timed out" in body


def test_ops_shows_the_report_escaped(clean_env, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import patchbay.web as web
    path = upgraded(tmp_path, monkeypatch)
    with db.connect(path) as conn:
        ur.report_once(conn, path)
    clean_env.setenv("PATCHBAY_DB", path)
    page = TestClient(web.app).get("/ops").text
    assert "What the upgrade to 0.35.0 changed" in page
    assert "<b>boom</b>" not in page and "&lt;b&gt;boom&lt;/b&gt;" in page


def test_an_old_schema_backup_loses_only_the_section(tmp_path, monkeypatch):
    path = upgraded(tmp_path, monkeypatch)
    [name] = os.listdir(premigrate.backup_dir(path))
    old = sqlite3.connect(os.path.join(premigrate.backup_dir(path), name))
    old.execute("DROP TABLE alerts")
    old.execute("CREATE TABLE alerts (key TEXT, severity TEXT)")
    old.commit(); old.close()
    with db.connect(path) as conn:
        ur.report_once(conn, path)
    b = items(path)[0]["body"]
    assert "Alerts: not in the backup" in b and "Links: 1 added" in b and "gone" not in b
