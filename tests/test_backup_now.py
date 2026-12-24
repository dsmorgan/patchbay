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

from patchbay import access, db, mcp_token, premigrate, scheduled_backup as sb, settings_store as store, wizard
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
    assert "A backup holds your password, settings" in page and "env file" not in page
    assert "Backup made." in page and "It has your latest settings, devices, and password." in page
    [name] = on_demand(load_settings())
    assert "your password (hashed)" in client.get("/backups").text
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
        assert "from before you set anything up" not in c.get("/backups").text      # only the newest
        # and no longer once you set up more
        add_device(stack.path)
        page = c.get(FINISH).text
        assert NOTHING_YET in page and 'href="/backups"' not in page
        assert "have your latest settings" in card(c.get("/ops").text)


def test_what_the_first_start_imports_isnt_a_change(settings):
    with db.connect(settings.db_path) as c:
        store.ensure(c, environment(), store.WEB)
        name = sb.take_now(settings)
        assert sb.holds(c, folder(settings), name) is None
        store.change(c, environment(), "operator", lambda d: {**d, "backup_keep": 5})
        assert sb.holds(c, folder(settings), name) == "none"


def held(path: str, name: str) -> str | None:
    with db.connect(path) as c:
        return sb.holds(c, premigrate.backup_dir(path), name)


def keep(path: str, n: int) -> None:
    with db.connect(path) as c:
        store.change(c, environment(), "operator", lambda d: {**d, "backup_keep": n})


def test_a_backup_left_behind_by_a_restore_isnt_the_latest(settings):
    """As many new changes as the restore undid: the history's numbers are the same again."""
    path = settings.db_path
    keep(path, 3)
    older = sb.take_now(settings)
    keep(path, 4)
    left = sb.take_now(settings, time.time() + 5)
    assert held(path, left) == "all" and held(path, older) == "some"
    assert premigrate.run_restore(path, os.path.join(folder(settings), older), False) == 0
    assert held(path, older) == "all" and held(path, left) == "some"
    keep(path, 5)
    assert held(path, left) == "some"


def test_a_backup_with_an_earlier_password_isnt_the_latest(settings, caplog, capfd):
    """`patchbay restore` keeps the live password, and no history line says so."""
    path = settings.db_path
    with db.connect(path) as c:
        access.set_password(c, "operator", "pbkdf2$OLDhashCANARY")
    old = sb.take_now(settings)
    assert held(path, old) == "all"
    with db.connect(path) as c:
        access.set_password(c, "operator", "pbkdf2$NEWhashCANARY")
    assert premigrate.run_restore(path, os.path.join(folder(settings), old), False) == 0
    with db.connect(path) as c:
        assert access.read(c).password_hash == "pbkdf2$NEWhashCANARY"
    assert held(path, old) == "some"
    said = caplog.text + "".join(capfd.readouterr())
    assert "CANARY" not in said


def test_a_backup_with_an_earlier_mcp_token_isnt_the_latest(settings, caplog, capfd):
    """`patchbay restore` keeps the live MCP token too."""
    path = settings.db_path
    with db.connect(path) as c:
        mcp_token.create(c, "operator")
    old = sb.take_now(settings)
    assert held(path, old) == "all"
    with db.connect(path) as c:
        mcp_token.create(c, "operator")
        live = mcp_token.read(c)[0]
    assert premigrate.run_restore(path, os.path.join(folder(settings), old), False) == 0
    with db.connect(path) as c:
        assert mcp_token.read(c)[0] == live
    assert held(path, old) == "some"
    assert live not in caplog.text + "".join(capfd.readouterr())


def test_sources_from_the_env_file_count_but_arent_your_setup(settings):
    """A new install whose env file has a source: the move into the database can
    come before anyone sets anything up, and before or after a backup."""
    path, moved = settings.db_path, [("sources", None, {"source": "unifi"})]
    before = sb.take_now(settings)
    with db.connect(path) as c:
        store._record(c, store.FIRST_START, [("*", None, {})])
        c.commit()
    assert held(path, before) is None
    with db.connect(path) as c:
        store._record(c, store.ENV_FILE, moved)
        c.commit()
    assert held(path, before) == "some"
    after = sb.take_now(settings, time.time() + 5)
    assert held(path, after) is None
    keep(path, 5)
    assert held(path, before) == held(path, after) == "none"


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
    assert "your settings, devices, and history" in page and "key file" in page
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


def test_a_password_in_the_env_file_isnt_called_part_of_the_backup(signed_in):
    c, settings = signed_in
    with db.connect(settings.db_path) as conn:
        store.change(conn, environment(), "operator", lambda d: {**d, "backup_keep": 5})
    c.post("/backups/now", headers=SAME)
    page = card(c.get("/ops").text)
    assert "It has your latest settings and devices." in page
    assert "A backup holds your settings, devices" in page
    assert "The password in your env file isn't in it either." in page
    assert "your password" not in c.get("/backups").text
    with db.connect(settings.db_path) as conn:
        store.change(conn, environment(), "operator", lambda d: {**d, "backup_keep": 6})
    assert "It doesn't have your latest settings or devices." in card(c.get("/ops").text)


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

def test_repeated_clicks_remove_only_older_on_demand_backups(settings):
    s = set_doc(settings, backup_keep=2)
    os.makedirs(folder(s))
    others = ["scheduled-20261201T030000Z.db", "scheduled-20261202T030000Z.db", "patchbay-mine.db",
              "pre-upgrade-0.49.0-to-0.50.0-20261201T000000Z.db"]
    for n in others:
        open(os.path.join(folder(s), n), "w").write("x")
    clicks = [sb.take_now(s, at(10, i)) for i in range(12)]
    assert names(s) == sorted([*others, *clicks[-5:]])


def test_a_crashed_partial_and_its_journal_go_before_the_disk_is_judged(settings, monkeypatch):
    os.makedirs(folder(settings))
    old = "on-demand-20261201T030000Z.db.partial"
    new, other = "on-demand-20261202T030000Z.db.partial", "patchbay-1.db.partial"
    for n in (old, old + "-journal", new, other):
        p = os.path.join(folder(settings), n)
        open(p, "w").write("x")
        if n != new:
            os.utime(p, (1, 1))
    monkeypatch.setattr(sb.shutil, "disk_usage", lambda p: types.SimpleNamespace(
        total=GiB, free=0 if os.path.exists(os.path.join(p, old)) else GiB))
    made = sb.take_now(settings)
    assert names(settings) == sorted([made, new, other])


def test_the_new_one_stays_with_a_clock_that_was_wrong(settings):
    for hour in range(9, 16):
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


def test_a_scheduled_backup_leaves_a_running_ones_files_alone(settings):
    """A copy that takes more than an hour looks like a crashed run's."""
    with sb._running(folder(settings)) as got:
        assert got
        slow = [f"on-demand-20261212T030000Z.db.partial{end}" for end in ("", "-journal")]
        for n in slow:
            open(os.path.join(folder(settings), n), "w").write("x")
            os.utime(os.path.join(folder(settings), n), (1, 1))
        assert sb.take(settings, at(5))["ok"]
        assert set(slow) < set(names(settings))
    assert sb.take(settings, at(6))["ok"]       # it ended, and these are leftovers
    assert not set(slow) & set(names(settings))


def test_a_leftover_that_fills_the_disk_doesnt_fail_the_schedule(settings, monkeypatch):
    os.makedirs(folder(settings))
    old = os.path.join(folder(settings), "scheduled-20261201T030000Z.db.partial")
    open(old, "w").write("x")
    os.utime(old, (1, 1))
    real = db.backup

    def backup(*a, **k):
        if os.path.exists(old):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(*a, **k)
    monkeypatch.setattr(db, "backup", backup)
    result = sb.take(settings, at(5))
    assert result["ok"], result["error"]
    assert names(settings) == [result["name"]]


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
    (_sqlite(sqlite3.SQLITE_BUSY), "failed"), (_sqlite(sqlite3.SQLITE_IOERR), "failed"),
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
                        ({"declarations_readable": False}, "failed")):
        with pytest.raises(sb.Refused) as e:
            sb.take_now(dataclasses.replace(settings, **change))
        assert e.value.why == why
    assert not os.path.exists(folder(settings))
