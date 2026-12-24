"""Scheduled backups (#341): the poller's daily step, retention that touches
only its own files, what Settings and Ops say, the choice on an upgraded
install, and the download."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from patchbay import auth, cli, db as pdb, premigrate, release, review
from patchbay import scheduled_backup as sb
from patchbay.attention import human_size
from patchbay import settings_store as store
from patchbay.config import load_settings

real_run = sb.run       # before conftest.py replaces it
SAME = {"Origin": "http://testserver"}


@pytest.fixture
def settings(clean_env, tmp_path):
    with pdb.connect(str(tmp_path / "test.db")) as c:
        pdb.init(c)
    return load_settings()


def folder(settings) -> str:
    return premigrate.backup_dir(settings.db_path)


def at(hh, mm=0, day=(2026, 12, 12)) -> float:
    return time.mktime((*day, hh, mm, 0, 0, 0, -1))


def names(settings) -> list[str]:
    return sorted(n for n in os.listdir(folder(settings)))


def stored(settings) -> dict:
    with pdb.connect(settings.db_path) as c:
        return json.loads(pdb.get_state(c, sb.STATE_KEY))


def set_doc(settings, **values):
    from tests.test_settings import put, stored as saved

    put(settings.db_path, {**saved(settings.db_path).doc, **values})
    return load_settings()


# --- names and retention ----------------------------------------------------------

def test_the_name_is_scheduled_and_the_utc_time():
    assert sb.backup_name(0) == "scheduled-19700101T000000Z.db"


def test_retention_removes_only_scheduled_backups(tmp_path):
    d = tmp_path / "backups"
    d.mkdir()
    scheduled = [f"scheduled-2026120{i}T030000Z.db" for i in range(1, 7)]
    others = ["pre-upgrade-0.34.0-to-0.35.0-20261201T000000Z.db",
              "pre-upgrade-unrecorded-to-0.35.0-20200101T000000Z.db",
              "patchbay-20261201-030000.db", "patchbay-2026-01-01.db", "mine.db",
              "scheduled-20261201T030000Z.db.bak", "scheduled-2026.db", "scheduled-x.db",
              "xscheduled-20261201T030000Z.db"]
    for n in scheduled + others:
        (d / n).write_text("x")
    gone = sb.prune(str(d), 2)
    assert sorted(os.path.basename(p) for p in gone) == scheduled[:4]
    assert sorted(os.listdir(d)) == sorted(scheduled[4:] + others)


def test_zero_keeps_every_backup_and_the_new_one_is_never_removed(tmp_path):
    d = tmp_path / "b"
    d.mkdir()
    for i in range(1, 4):
        (d / f"scheduled-2026120{i}T030000Z.db").write_text("x")
    assert sb.prune(str(d), 0) == []
    new = str(d / "scheduled-20200101T030000Z.db")      # a clock that was wrong
    open(new, "w").write("x")
    assert new not in sb.prune(str(d), 2, spare=new)
    assert os.path.exists(new)


def test_a_crashed_partial_is_removed_when_old_and_kept_when_new(tmp_path):
    d = tmp_path / "b"
    d.mkdir()
    old, new = d / "scheduled-20261201T030000Z.db.partial", d / "scheduled-20261202T030000Z.db.partial"
    other = d / "patchbay-1.db.partial"
    for f in (old, new, other):
        f.write_text("x")
    os.utime(old, (1, 1))
    os.utime(other, (1, 1))
    sb.sweep(str(d))
    assert not old.exists() and new.exists() and other.exists()


# --- taking one ---------------------------------------------------------------------

def test_a_backup_is_a_mode_600_copy_that_passes_its_check(settings):
    result = sb.take(settings, at(3))
    assert result["ok"] and result["error"] is None
    path = os.path.join(folder(settings), result["name"])
    assert (os.stat(path).st_mode & 0o777) == 0o600
    assert os.path.getsize(path) == result["size"]
    assert sqlite3.connect(path).execute("PRAGMA quick_check").fetchone()[0] == "ok"
    assert not [n for n in names(settings) if "partial" in n]


def test_two_backups_in_one_second_both_keep_a_name(settings):
    a, b = sb.take(settings, at(3)), sb.take(settings, at(3))
    assert a["ok"] and b["ok"] and a["name"] != b["name"]


def test_a_backup_inside_the_delivery_directory_is_refused(settings, tmp_path):
    import dataclasses

    inside = dataclasses.replace(settings, snapshot_deliver_dir=str(tmp_path))
    result = sb.take(inside, at(3))
    assert not result["ok"] and "delivery directory" in result["error"]
    assert not os.path.exists(folder(settings))


def test_the_new_backup_prunes_the_old_but_never_an_upgrade_backup(settings):
    d = folder(settings)
    os.makedirs(d)
    keep = ["pre-upgrade-0.34.0-to-0.35.0-20200101T000000Z.db", "patchbay-old.db"]
    for n in keep + ["scheduled-20200101T000000Z.db", "scheduled-20200102T000000Z.db"]:
        open(os.path.join(d, n), "w").write("x")
    s = set_doc(settings, backup_keep=2)
    result = sb.take(s, at(3))
    assert sorted(os.listdir(d)) == sorted(keep + ["scheduled-20200102T000000Z.db", result["name"]])


# --- when one is due --------------------------------------------------------------------

def test_due_after_the_time_once_a_day_and_an_hour_after_a_failure(settings):
    s = settings
    assert not sb.due({}, s, at(2, 59)) and sb.due({}, s, at(3, 0))
    day = time.strftime("%Y-%m-%d", time.localtime(at(3)))
    ok = {"day": day, "at": at(3), "ok": True}
    assert not sb.due(ok, s, at(23))
    assert sb.due(ok, s, at(3, day=(2026, 12, 13)))
    bad = {"day": day, "at": at(3), "ok": False}
    assert not sb.due(bad, s, at(3, 30)) and sb.due(bad, s, at(4, 1))


def test_the_time_comes_from_the_setting_and_a_bad_one_means_three(settings):
    assert sb.clock(set_doc(settings, backup_at="14:05")) == (14, 5)
    for bad in ("25:00", "x", "3:99"):
        assert sb.clock(type("S", (), {"backup_at": bad})) == (3, 0)


# --- the poller's step ---------------------------------------------------------------------

def test_the_step_takes_one_a_day_and_records_it(settings):
    assert real_run(settings, at(2)) == []
    lines = real_run(settings, at(3, 5))
    assert len(lines) == 1 and lines[0].startswith("[ok]   backup: scheduled-")
    assert real_run(settings, at(9)) == [] and len(names(settings)) == 1
    s = stored(settings)
    assert s["ok"] and s["size"] > 0 and s["name"] in names(settings)
    real_run(settings, at(3, 5, day=(2026, 12, 13)))
    assert len(names(settings)) == 2


def test_a_failure_is_stored_and_logged_and_never_raised(settings, monkeypatch):
    def boom(*a, **k):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(pdb, "backup", boom)
    lines = real_run(settings, at(3, 5))
    assert lines == ["[warn] backup failed: OperationalError: disk I/O error"]
    s = stored(settings)
    assert not s["ok"] and "disk I/O" in s["error"]
    assert real_run(settings, at(3, 20)) == []              # an hour's wait
    monkeypatch.undo()
    assert real_run(settings, at(4, 10))[0].startswith("[ok]")


def test_off_and_unreadable_settings_take_nothing(settings):
    import dataclasses

    assert real_run(set_doc(settings, backup_schedule=False), at(5)) == []
    assert real_run(dataclasses.replace(settings, declarations_readable=False), at(5)) == []
    assert not os.path.exists(folder(settings))


def test_a_poll_never_fails_because_of_a_backup(settings, monkeypatch):
    from patchbay import collectors

    class C:
        def collect(self, settings, conn):
            return "1 device"

    monkeypatch.setattr(sb, "run", lambda s: ["[warn] backup failed: no space left"])
    monkeypatch.setattr(cli, "available", lambda s: {"a": C()})
    assert cli.cmd_poll(argparse.Namespace(source=None)) == 0
    with pdb.connect(settings.db_path) as c:
        assert "backup failed: no space left" in json.dumps(pdb.get_state(c, "last_poll"))


def test_a_step_that_raises_inside_is_a_line_not_an_error(settings, monkeypatch):
    monkeypatch.setattr(sb, "take", lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
    assert real_run(settings, at(4)) == ["[warn] backup: RuntimeError"]


# --- new install, upgraded install -----------------------------------------------------------

def test_a_new_install_has_the_schedule_on(settings):
    assert settings.backup_schedule is True and settings.backup_keep == 7
    assert real_run(settings, at(4))[0].startswith("[ok]")


def _upgraded(settings):
    with pdb.connect(settings.db_path) as c:
        review.add(c, "upgrade-note:scheduled-backups", "decide", "Turn on scheduled backups?",
                   "body", choice=sb.CHOICE,
                   options=[{"id": "on", "label": "Turn on"}, {"id": "off", "label": "Leave off"}])
        c.commit()


def _upgrade(settings, record="0.49.0"):
    """The next start of a release after the one that the database records."""
    with pdb.connect(settings.db_path) as c:
        pdb.set_state(c, release.STATE_KEY, record)
        c.commit()
        pdb.init(c)
        c.commit()


def _question(settings):
    with pdb.connect(settings.db_path) as c:
        return dict(c.execute("SELECT * FROM review_items WHERE choice = ?", (sb.CHOICE,)).fetchone())


@pytest.mark.parametrize("record", ["0.49.0", "garbage"])
def test_an_upgrade_turns_the_schedule_on_where_nobody_answered(settings, record):
    _upgraded(settings)
    _upgrade(settings, record)
    item = _question(settings)
    assert item["dismissed"] is not None and item["chosen"] is None
    assert real_run(load_settings(), at(4))[0].startswith("[ok]")


@pytest.mark.parametrize("option, backs_up", [("on", True), ("off", False)])
def test_an_upgrade_keeps_an_answer(settings, option, backs_up):
    import patchbay.web as web

    _upgraded(settings)
    r = TestClient(web.app).post("/ops/review/choose", headers=SAME, json={
        "id": _question(settings)["id"], "option": option})
    assert r.status_code == 200, r.text
    before = _question(settings)
    _upgrade(settings)
    assert _question(settings) == before and before["chosen"] == option
    assert load_settings().backup_schedule is backs_up
    assert bool(real_run(load_settings(), at(4))) is backs_up


def test_an_upgrade_keeps_a_no_from_settings(settings):
    """Turned off on Settings, with the question on Ops never answered."""
    _upgraded(settings)
    set_doc(settings, backup_schedule=False)
    _upgrade(settings)
    assert _question(settings)["dismissed"] is not None
    assert load_settings().backup_schedule is False and real_run(load_settings(), at(4)) == []


def test_a_full_disk_skips_the_backup_and_says_so(settings, monkeypatch):
    import patchbay.web as web

    os.makedirs(folder(settings))
    usage = type("U", (), {"total": 1 << 40, "free": os.path.getsize(settings.db_path) + sb.SPARE - 1})
    monkeypatch.setattr(sb.shutil, "disk_usage", lambda p: usage)
    [line] = real_run(settings, at(4))
    assert line.startswith("[warn] backup failed") and "almost full" in line
    assert names(settings) == []
    client = TestClient(web.app)
    assert "almost full" in client.get("/settings/backups").text
    assert "almost full" in client.get("/ops").text
    usage.free += 1
    assert real_run(settings, at(5, 1))[0].startswith("[ok]")


@pytest.mark.parametrize("usage", ["zero", "error"])
def test_a_file_system_that_does_not_say_its_size_gets_its_backups(settings, monkeypatch, usage):
    def disk_usage(path):
        if usage == "error":
            raise OSError("not supported")
        return type("U", (), {"total": 0, "free": 0})
    monkeypatch.setattr(sb.shutil, "disk_usage", disk_usage)
    assert real_run(settings, at(4))[0].startswith("[ok]")
    assert sb.take_now(settings) in names(settings)


@pytest.mark.parametrize("enough", [True, False])
def test_no_room_prunes_past_the_number_to_keep_before_it_skips(settings, monkeypatch, enough):
    s = set_doc(settings, backup_keep=2)
    os.makedirs(folder(s))
    old = [f"scheduled-2026120{n}T030000Z.db" for n in range(1, 6)]
    for n, name in enumerate(old):
        with open(os.path.join(folder(s), name), "w") as f:
            f.write("x")
        os.utime(os.path.join(folder(s), name), (n + 1, n + 1))
    os.utime(os.path.join(folder(s), old[0]), (99, 99))     # the newest: its clock was wrong
    need = os.path.getsize(s.db_path) + sb.SPARE

    def disk_usage(path):
        room = enough and len(os.listdir(path)) <= 2
        return type("U", (), {"total": 1 << 40, "free": need if room else 0})
    monkeypatch.setattr(sb.shutil, "disk_usage", disk_usage)
    result = sb.take(s, at(4))
    assert result["ok"] is enough
    if enough:      # and then the usual pruning, after the new one
        assert result["name"] in names(s) and len(names(s)) == 2
    else:
        assert names(s) == [old[0], old[4]] and "almost full" in result["error"]


@pytest.mark.parametrize("option, backs_up", [("on", True), ("off", False)])
def test_the_choice_on_ops_sets_the_setting_and_ends_the_wait(settings, option, backs_up):
    import patchbay.web as web

    _upgraded(settings)
    with pdb.connect(settings.db_path) as c:
        item = review.active(c)[0]["id"]
    client = TestClient(web.app)
    r = client.post("/ops/review/choose", json={"id": item, "option": option}, headers=SAME)
    assert r.status_code == 200, r.text
    assert load_settings().backup_schedule is backs_up
    assert bool(real_run(load_settings(), at(4))) is backs_up


# --- Settings and Ops --------------------------------------------------------------------

def test_the_settings_are_saved_and_read(settings):
    import patchbay.web as web
    from tests.test_settings import set_value

    client = TestClient(web.app)
    assert set_value(client, "backup_at", "14:30").status_code == 200
    assert set_value(client, "backup_keep", "3").status_code == 200
    assert set_value(client, "backup_schedule", "").status_code == 200
    s = load_settings()
    assert (s.backup_at, s.backup_keep, s.backup_schedule) == ("14:30", 3, False)
    assert set_value(client, "backup_keep", "-1").status_code == 400
    assert set_value(client, "backup_at", "9pm").status_code == 400
    assert "backup_at" in store.SETTINGS


def test_settings_says_when_the_last_backup_ran_and_how_big_it_was(settings):
    import patchbay.web as web

    real_run(settings, at(4))
    page = TestClient(web.app).get("/settings/backups").text
    assert "Last scheduled backup" in page and stored(settings)["name"] in page
    assert human_size(stored(settings)["size"]) in page and "Backs up every day at" in page
    assert "every day at" in page and "03:00" in page


def test_a_failed_backup_shows_on_settings_and_ops(settings, monkeypatch):
    import patchbay.web as web

    monkeypatch.setattr(pdb, "backup", lambda *a, **k: (_ for _ in ()).throw(OSError("no space left")))
    real_run(settings, at(4))
    client = TestClient(web.app)
    assert "no space left" in client.get("/settings/backups").text
    ops = client.get("/ops").text
    assert "The last scheduled backup failed" in ops and "no space left" in ops


def test_ops_is_quiet_when_the_last_backup_worked(settings):
    import patchbay.web as web

    real_run(settings, at(4))
    assert "backup failed" not in TestClient(web.app).get("/ops").text


# --- the download --------------------------------------------------------------------------

@pytest.fixture
def signed_in(clean_env, tmp_path):
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password("pw"))
    with pdb.connect(str(tmp_path / "test.db")) as c:
        pdb.init(c)
    settings = load_settings()
    from patchbay import web
    with TestClient(web.app, follow_redirects=False) as c:
        c.cookies.set(auth.SESSION_COOKIE, auth.session_token(settings, "operator"))
        yield c, settings


def _files(settings):
    d = folder(settings)
    os.makedirs(d, exist_ok=True)
    for n in ("scheduled-20261201T030000Z.db", "pre-upgrade-0.34.0-to-0.35.0-20261201T000000Z.db",
              "patchbay-20261201-030000.db", "mine.db", "notes.txt"):
        open(os.path.join(d, n), "wb").write(b"SQLite format 3\0" + n.encode())


def test_a_signed_in_session_downloads_each_kind_of_backup(signed_in):
    c, settings = signed_in
    _files(settings)
    for n in ("scheduled-20261201T030000Z.db", "pre-upgrade-0.34.0-to-0.35.0-20261201T000000Z.db",
              "patchbay-20261201-030000.db"):
        r = c.get("/backups/download", params={"name": n})
        assert r.status_code == 200 and r.content.endswith(n.encode()), n
        assert f'filename="{n}"' in r.headers["content-disposition"]
        assert r.headers["content-disposition"].startswith("attachment")
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["content-type"] == "application/octet-stream"


@pytest.mark.parametrize("name", [
    "mine.db", "notes.txt", "", "../test.db", "..%2ftest.db", "../../etc/passwd",
    "/etc/passwd", "scheduled-20261201T030000Z.db/../../test.db", "backups/../test.db",
    "scheduled-20261201T030000Z.db\x00.txt", "scheduled-20261201T030000Z.db.partial",
    "test.db", "missing.db", ".env", "patchbay-..", "patchbay-/../x.db",
    "scheduled-20261201T030000Z.db\n", "pre-upgrade-a/b-to-c-20261201T000000Z.db"])
def test_no_name_outside_the_patterns_or_the_folder_is_served(signed_in, name):
    c, settings = signed_in
    _files(settings)
    open(os.path.join(os.path.dirname(folder(settings)), "secret.db"), "w").write("secret")
    r = c.get("/backups/download", params={"name": name})
    assert r.status_code == 404 and b"secret" not in r.content and b"SQLite" not in r.content


def test_a_link_to_a_file_elsewhere_is_not_followed(signed_in, tmp_path):
    c, settings = signed_in
    _files(settings)
    outside = tmp_path / "outside.db"
    outside.write_text("outside")
    os.symlink(outside, os.path.join(folder(settings), "scheduled-20270101T030000Z.db"))
    assert c.get("/backups/download",
                 params={"name": "scheduled-20270101T030000Z.db"}).status_code == 404
    assert "scheduled-20270101T030000Z.db" not in c.get("/backups").text


def test_the_page_lists_the_three_kinds_and_says_what_the_file_holds(signed_in):
    c, settings = signed_in
    _files(settings)
    page = c.get("/backups").text
    for n in ("scheduled-20261201T030000Z.db", "pre-upgrade-0.34.0-to-0.35.0-20261201T000000Z.db",
              "patchbay-20261201-030000.db"):
        assert n in page
    assert "mine.db" not in page and "notes.txt" not in page
    assert "key file" in page and "patchbay.key" in page and "credentials" in page
    assert "TLS is off" in page         # the test client speaks plain HTTP
    assert c.get("/backups").headers["cache-control"] == "no-store"


def test_the_page_has_no_tls_warning_behind_a_proxy_that_says_https(signed_in):
    c, _ = signed_in
    assert "TLS is off" not in c.get("/backups", headers={"X-Forwarded-Proto": "https"}).text


def test_a_request_from_another_site_is_refused(signed_in):
    c, settings = signed_in
    _files(settings)
    path = "/backups/download?name=patchbay-20261201-030000.db"
    assert c.get(path, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert c.get(path, headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200


def test_without_a_session_the_download_asks_for_sign_in(signed_in):
    c, settings = signed_in
    _files(settings)
    c.cookies.clear()
    r = c.get("/backups/download", params={"name": "scheduled-20261201T030000Z.db"})
    assert r.status_code == 303 and "/login" in r.headers["location"]


def test_with_sign_in_off_the_routes_refuse_and_settings_offers_none(settings):
    import patchbay.web as web

    _files(settings)
    c = TestClient(web.app)
    for path in ("/backups", "/backups/download?name=scheduled-20261201T030000Z.db"):
        r = c.get(path)
        assert r.status_code == 403 and b"SQLite" not in r.content
    page = c.get("/settings/backups").text
    assert "Download a backup" not in page and "offers no download" in page


def test_settings_offers_the_download_when_signed_in(signed_in):
    c, settings = signed_in
    _files(settings)
    page = c.get("/settings/backups").text
    assert 'href="/backups"' in page and "Download a backup" in page


def test_a_backup_is_never_in_the_snapshot_delivery_directory(settings, tmp_path):
    share = tmp_path / "share"
    share.mkdir()
    import dataclasses

    s = dataclasses.replace(settings, snapshot_deliver_dir=str(share))
    sb.take(s, at(3))
    assert os.listdir(share) == []


# --- review findings -------------------------------------------------------------------

def test_two_overlapping_steps_take_one_backup(settings):
    real_run(settings, at(4))
    # a second poller that read the state before the first one wrote it
    with pdb.connect(settings.db_path) as c:
        c.execute("DELETE FROM app_state WHERE key = ?", (sb.STATE_KEY,))
        c.commit()
    first = real_run(settings, at(4))
    second = real_run(settings, at(4))
    assert first and second == []


def test_a_failed_save_of_the_result_doesnt_repeat_the_backup(settings, monkeypatch):
    calls = []
    real_take = sb.take

    def take_then_break(s, now=None):
        calls.append(1)
        monkeypatch.setattr(pdb, "set_state", lambda *a: (_ for _ in ()).throw(
            sqlite3.OperationalError("database is locked")))
        return real_take(s, now)

    monkeypatch.setattr(sb, "take", take_then_break)
    real_run(settings, at(4))
    monkeypatch.undo()
    assert real_run(settings, at(4, 30)) == []      # claimed: an hour's wait
    assert len(calls) == 1


def test_a_nul_in_a_pre_upgrade_name_is_a_404(signed_in):
    c, _ = signed_in
    r = c.get("/backups/download", params={"name": "pre-upgrade-a\x00b-to-c-20261201T000000Z.db"})
    assert r.status_code == 404


def test_the_page_opens_from_another_site_but_the_download_does_not(signed_in):
    c, _ = signed_in
    assert c.get("/backups", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 200


def test_ops_hides_a_failure_while_the_schedule_is_off(settings, monkeypatch):
    import patchbay.web as web

    monkeypatch.setattr(pdb, "backup", lambda *a, **k: (_ for _ in ()).throw(OSError("full")))
    real_run(settings, at(4))
    monkeypatch.undo()
    set_doc(settings, backup_schedule=False)
    assert "backup failed" not in TestClient(web.app).get("/ops").text
