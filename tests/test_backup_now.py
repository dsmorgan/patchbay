"""Back up now (#698): on Ops and on the last screen of setup, a backup that
restores what was set up, its own retention, and an answer for each way that
it can fail. Setup never offers the backup that the first poll makes, from
before anyone set anything up. Every name, address, and secret is invented."""

import dataclasses
import errno
import json
import os
import sqlite3
import threading
import time
import types

import pytest

from patchbay import access, db, premigrate, scheduled_backup as sb, settings_store as store, wizard
from patchbay.config import environment, load_settings
from tests.test_scheduled_backup import at, folder, names, real_run, set_doc, settings, signed_in  # noqa: F401
from tests.test_setup_restore import _client as restore_client, _post, new  # noqa: F401
from tests.test_wizard import (CREDENTIAL, DEVICE, PASSWORD, SAME, client, stack)  # noqa: F401

FINISH = wizard.path("finish")
NOTHING_YET = "There is no backup yet that has everything you set up."
GiB = 1024 ** 3


def card(page: str) -> str:
    return page.split('id="backups"')[1].split("</section>")[0]


def add_device(path: str) -> None:
    with db.connect(path) as c:
        store.change_devices(c, environment(), "operator", lambda d: {
            **d, "snmp_credentials": [store.check_entry("snmp_credentials", {
                k: CREDENTIAL[k] for k in ("name", "version")})], "devices": [DEVICE]},
            {"switches": {"community": CREDENTIAL["community"]}})


def on_demand(settings) -> list[str]:
    return [n for n in names(settings) if n.startswith(sb.ON_DEMAND)]


# --- it restores ------------------------------------------------------------------------

def test_the_backup_from_setups_last_screen_restores_the_install(client, stack, tmp_path, clean_env):
    add_device(stack.path)
    with db.connect(stack.path) as c:
        store.change(c, environment(), "operator", lambda d: {**d, "backup_keep": 5})
    r = client.post("/backups/now", headers=SAME, data={"next": FINISH})
    assert r.status_code == 303 and r.headers["location"] == f"{FINISH}?backup=done#backups"
    page = card(client.get(FINISH + "?backup=done").text)
    assert "Backup made." in page and "It has every change that you made" in page
    [name] = on_demand(load_settings())
    download = client.get("/backups/download", params={"name": name})
    assert download.status_code == 200
    key = (tmp_path / "patchbay.key").read_bytes()

    # another install, in setup mode, takes the download and the key file
    path = str(tmp_path / "second" / "patchbay.db")
    os.mkdir(os.path.dirname(path))
    clean_env.setenv("PATCHBAY_DB", path)
    assert premigrate.prepare(path, "web") is None
    with db.connect(path) as c:
        code = access.issue_code(c)
    with restore_client() as c:
        r = _post(c, code, download.content, key)
        assert r.status_code == 200 and "Backup restored" in r.text
        assert c.post("/login", headers=SAME,
                      data={"password": PASSWORD}).headers["location"] == "/"
    with db.connect(path) as c:
        held = store.read(c)
        assert [d["name"] for d in held.doc["devices"]] == [DEVICE["name"]]
        assert "switches" in held.snmp_secrets
    assert load_settings().backup_keep == 5


# --- setup never offers the first poll's backup --------------------------------------------

def first_poll(stack) -> str:
    """The backup that the poller makes before anyone opens the page."""
    result = sb.take(load_settings(), time.time() - 60)
    assert result["ok"]
    with db.connect(stack.path) as c:
        db.set_state(c, sb.STATE_KEY, json.dumps(result))
    return result["name"]


def test_setup_says_that_the_first_polls_backup_isnt_one_of_your_setup(stack):
    from fastapi.testclient import TestClient
    from patchbay import web
    from tests.test_wizard import _set_password

    empty = first_poll(stack)
    with TestClient(web.app, follow_redirects=False) as c:
        _set_password(c, stack.path)
        page = c.get(FINISH).text
        assert NOTHING_YET in page and "Back up now" in page
        assert empty not in page and 'href="/backups"' not in page and "Newest backup" not in page
        # the pages that list it say what it is
        assert "from before you set anything up" in c.get("/backups").text
        assert "from before you set anything up" in card(c.get("/ops").text)
        # with a backup of the setup, the screen offers the download
        c.post("/backups/now", headers=SAME, data={"next": FINISH})
        page = c.get(FINISH).text
        assert NOTHING_YET not in page and 'href="/backups"' in page and empty not in page
        assert c.get("/backups").text.count("from before you set anything up") == 1
        # and no longer once you set up more
        add_device(stack.path)
        page = c.get(FINISH).text
        assert NOTHING_YET in page and 'href="/backups"' not in page
        assert "It lacks your latest changes" in card(c.get("/ops").text)


def test_what_the_first_start_imports_isnt_a_change(settings):
    with db.connect(settings.db_path) as c:
        store.ensure(c, environment(), store.WEB)
        assert sb.last_change(c) is None
        name = sb.take_now(settings)
        assert sb.holds(c, folder(settings), name) is None
        store.change(c, environment(), "operator", lambda d: {**d, "backup_keep": 5})
        assert sb.holds(c, folder(settings), name) == "none"


def test_a_file_that_isnt_a_database_says_nothing(settings):
    os.makedirs(folder(settings))
    open(os.path.join(folder(settings), "patchbay-x.db"), "w").write("x" * 4096)
    with db.connect(settings.db_path) as c:
        assert sb.holds(c, folder(settings), "patchbay-x.db") is None


# --- Ops --------------------------------------------------------------------------------

def test_ops_makes_one_and_says_when_and_what(signed_in):
    c, settings = signed_in
    page = card(c.get("/ops").text)
    assert "There is no backup yet." in page
    assert '<form method="post" action="/backups/now">' in page     # works without a script
    r = c.post("/backups/now", headers=SAME)
    assert r.headers["location"] == "/ops?backup=done#backups"
    page = card(c.get("/ops?backup=done").text)
    assert "Backup made." in page and "Newest backup: made" in page and 'href="/backups"' in page
    assert "your password, settings, devices, and history" in page and "key file" in page
    [name] = on_demand(settings)
    path = os.path.join(folder(settings), name)
    assert (os.stat(path).st_mode & 0o777) == 0o600
    assert name in c.get("/backups").text


def test_next_leads_only_to_setups_last_screen(signed_in):
    c, _ = signed_in
    for bad in ("https://evil.example.net", "//evil.example.net", "/settings", FINISH + "x"):
        r = c.post("/backups/now", headers=SAME, data={"next": bad})
        assert r.headers["location"].startswith("/ops?")


def test_a_made_up_answer_puts_no_words_on_the_page(signed_in):
    c, _ = signed_in
    page = card(c.get("/ops?backup=<b>pwned</b>").text)
    assert "pwned" not in page
    assert "Backup made." not in card(c.get("/ops?backup=done").text)


# --- who may ------------------------------------------------------------------------------

def test_it_takes_a_session_and_a_form_of_this_site(signed_in):
    c, settings = signed_in
    assert c.post("/backups/now").status_code == 403                # says nothing of where it's from
    assert c.post("/backups/now", headers={"Origin": "https://evil.example.net"}).status_code == 403
    assert c.get("/backups/now").status_code in (404, 405)
    c.cookies.clear()
    r = c.post("/backups/now", headers=SAME)
    assert r.status_code in (303, 401) and "backup=" not in r.headers.get("location", "")
    assert not os.path.exists(folder(settings))


def test_with_sign_in_off_nothing_is_made(settings):
    from fastapi.testclient import TestClient
    from patchbay import web

    c = TestClient(web.app)
    assert c.post("/backups/now", headers=SAME).status_code == 403
    page = card(c.get("/ops").text)
    assert "<form" not in page and "Sign-in is off" in page and "patchbay backup" in page
    assert not os.path.exists(folder(settings))


# --- the schedule ----------------------------------------------------------------------------

def test_it_works_with_the_schedule_off_and_says_so(signed_in):
    c, settings = signed_in
    set_doc(settings, backup_schedule=False)
    assert c.post("/backups/now", headers=SAME).headers["location"].startswith("/ops?backup=done")
    assert "Scheduled backups are off" in card(c.get("/ops").text)
    assert len(on_demand(settings)) == 1


def test_it_isnt_the_days_scheduled_backup(settings):
    sb.take_now(settings, at(2))
    assert real_run(settings, at(3, 5))[0].startswith("[ok]")


# --- retention --------------------------------------------------------------------------------

def test_repeated_clicks_push_out_nothing_useful(settings):
    s = set_doc(settings, backup_keep=2)
    os.makedirs(folder(s))
    others = ["scheduled-20261201T030000Z.db", "scheduled-20261202T030000Z.db", "patchbay-mine.db",
              "pre-upgrade-0.49.0-to-0.50.0-20261201T000000Z.db"]
    for n in others:
        open(os.path.join(folder(s), n), "w").write("x")
    yesterday = sb.take_now(s, at(12, day=(2026, 12, 11)))
    first = sb.take_now(s, at(9))
    clicks = [sb.take_now(s, at(10, i)) for i in range(20)]
    assert names(s) == sorted([*others, yesterday, first, *clicks[-3:]])


def test_the_on_demand_backups_are_bounded(settings):
    for day in range(1, 13):
        for hour in (9, 10, 11, 12):
            last = sb.take_now(settings, at(hour, day=(2026, 12, day)))
    assert len(on_demand(settings)) == sb.KEEP_LATEST + 7 and last in names(settings)


def test_the_new_one_stays_with_a_clock_that_was_wrong(settings):
    for hour in range(9, 14):
        sb.take_now(settings, at(hour))
    for minute in (0, 1):
        old = sb.take_now(settings, at(3, minute, day=(2020, 1, 1)))
        assert old in names(settings)


# --- when it can't -----------------------------------------------------------------------------

def refused(c, why: str, words: str) -> None:
    r = c.post("/backups/now", headers=SAME)
    assert r.status_code == 303 and r.headers["location"] == f"/ops?backup={why}#backups"
    page = card(c.get(r.headers["location"]).text)
    assert words in page and "Backup made." not in page


def test_a_backup_that_runs_answers_a_second_click_and_blocks_no_page(signed_in, monkeypatch):
    c, settings = signed_in
    started, go = threading.Event(), threading.Event()
    real = db.backup

    def slow(*a, **k):
        started.set()
        assert go.wait(30)
        return real(*a, **k)
    monkeypatch.setattr(db, "backup", slow)
    answers: list = []
    t = threading.Thread(target=lambda: answers.append(c.post("/backups/now", headers=SAME)))
    t.start()
    try:
        assert started.wait(30)
        refused(c, "running", "already running")        # and Ops answered while it runs
        assert c.get("/healthz").status_code in (200, 503)
    finally:
        go.set()
        t.join(30)
    assert answers[0].headers["location"] == "/ops?backup=done#backups"
    assert len(on_demand(settings)) == 1


def test_the_pollers_backup_counts_as_running(signed_in):
    c, settings = signed_in
    with sb._running(folder(settings)) as got:      # another process holds the folder the same way
        assert got
        refused(c, "running", "already running")
        # the schedule never misses its day because of one
        assert sb.take(settings, at(3))["ok"]
    assert c.post("/backups/now", headers=SAME).headers["location"].startswith("/ops?backup=done")


def test_a_full_disk_is_refused_before_it_fills(signed_in, monkeypatch):
    c, settings = signed_in
    monkeypatch.setattr(sb.shutil, "disk_usage",
                        lambda p: types.SimpleNamespace(total=GiB, used=GiB, free=sb.SPARE))
    refused(c, "full", "is full, or almost full")
    assert names(settings) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes anywhere")
def test_a_folder_that_isnt_writable(signed_in):
    c, settings = signed_in
    os.makedirs(folder(settings))
    os.chmod(folder(settings), 0o500)
    try:
        refused(c, "folder", "write to the backups folder")
    finally:
        os.chmod(folder(settings), 0o700)


def _sqlite(code: int) -> sqlite3.Error:
    e = sqlite3.OperationalError("x")
    e.sqlite_errorcode = code
    return e


@pytest.mark.parametrize("error, why", [
    (OSError(errno.ENOSPC, "x"), "full"), (_sqlite(sqlite3.SQLITE_FULL), "full"),
    (OSError(errno.EROFS, "x"), "folder"), (_sqlite(sqlite3.SQLITE_CANTOPEN), "folder"),
    (_sqlite(sqlite3.SQLITE_BUSY), "busy"), (_sqlite(sqlite3.SQLITE_IOERR), "failed"),
    (sqlite3.DatabaseError("backup failed its integrity check"), "failed")])
def test_each_failure_has_its_answer(signed_in, monkeypatch, error, why):
    from patchbay import web

    c, settings = signed_in
    monkeypatch.setattr(db, "backup", lambda *a, **k: (_ for _ in ()).throw(error))
    refused(c, why, "patchbay made no backup")
    monkeypatch.undo()
    assert why in web.BACKUP_NOTES


def test_never_inside_the_delivery_folder_or_with_unreadable_settings(settings, tmp_path):
    for change, why in (({"snapshot_deliver_dir": str(tmp_path)}, "shared"),
                        ({"declarations_readable": False}, "settings")):
        with pytest.raises(sb.Refused) as e:
            sb.take_now(dataclasses.replace(settings, **change))
        assert e.value.why == why
    assert not os.path.exists(folder(settings))
