"""Only a start creates the database; a running service reports a missing one (#716)."""

import os
import shutil
import sqlite3
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from patchbay import access, cli, config, db, demo, premigrate
from patchbay.auth import hash_password


@pytest.fixture(params=["stack", "no stack"])
def running(request, clean_env, tmp_path, monkeypatch):
    """A started service with a password in the database, and a client."""
    if request.param == "stack":
        clean_env.setenv("PATCHBAY_STACK", "2")
    path = str(tmp_path / "data" / "test.db")
    os.mkdir(tmp_path / "data")
    clean_env.setenv("PATCHBAY_DB", path)
    monkeypatch.setattr(access, "FRESH", 0.0)
    assert cli._prepare_database("web") is None
    with db.connect(path) as conn:
        access.set_password(conn, "test", hash_password("correct horse"))
    from patchbay import web
    with TestClient(web.app, follow_redirects=False) as c:
        assert c.get("/").headers["location"].startswith("/login")
        yield c, path


def _reports_it(c):
    for url in ("/", "/settings", "/login", "/ops"):
        r = c.get(url)
        assert r.status_code == 503 and r.text == db.MISSING_TEXT, url
    r = c.post("/api/positions/reset", json={})
    assert r.status_code == 503 and r.json() == {"detail": db.MISSING_TEXT}
    assert c.get("/healthz").text in ("ok", "stale")


def _signs_in(c):
    assert c.get("/").headers["location"].startswith("/login")


def test_a_missing_file_is_reported_and_not_made_again(running):
    c, path = running
    os.rename(path, path + ".kept")
    _reports_it(c)
    assert not os.path.exists(path)
    os.rename(path + ".kept", path)
    _signs_in(c)                    # no restart


def test_an_empty_file_is_a_missing_database(running):
    c, path = running
    shutil.copy(path, path + ".kept")
    os.truncate(path, 0)
    _reports_it(c)
    assert os.path.getsize(path) == 0
    os.remove(path)
    with sqlite3.connect(path) as conn:     # a database, with no table in it
        conn.execute("PRAGMA user_version = 1")
    conn.close()
    assert os.path.getsize(path) > 0
    _reports_it(c)
    os.replace(path + ".kept", path)
    _signs_in(c)


def test_a_data_folder_that_goes_and_comes_back(running, tmp_path):
    c, path = running
    os.rename(tmp_path / "data", tmp_path / "away")
    _reports_it(c)
    os.mkdir(tmp_path / "data")             # the empty mount point
    _reports_it(c)
    assert os.listdir(tmp_path / "data") == []
    os.rmdir(tmp_path / "data")
    os.rename(tmp_path / "away", tmp_path / "data")
    _signs_in(c)


def test_a_new_database_from_another_start_waits_for_a_restart(running, clean_env):
    c, path = running
    os.remove(path)
    _reports_it(c)
    db.set_started(False)
    assert premigrate.prepare(path, "poller") is None
    db.set_started(True)
    if os.environ.get("PATCHBAY_STACK"):
        assert c.get("/").headers["location"] == "/setup"
    else:
        _reports_it(c)


def test_a_restart_begins_with_a_new_database(running):
    c, path = running
    os.remove(path)
    _reports_it(c)
    assert cli._prepare_database("web") is None
    stack = bool(os.environ.get("PATCHBAY_STACK"))
    r = c.get("/")
    assert r.headers.get("location") == ("/setup" if stack else None)
    assert r.status_code == (303 if stack else 200)


def test_the_loss_is_logged_once(running, caplog):
    c, path = running
    os.rename(path, path + ".kept")
    _reports_it(c)
    assert sum(db.MISSING_TEXT in r.getMessage() for r in caplog.records) == 1


def test_a_page_that_loses_the_database_midway_says_so(running, clean_env):
    c, path = running
    clean_env.setenv("PATCHBAY_AUTH", "none")   # the gate doesn't read it
    assert c.get("/").status_code == 200
    os.remove(path)
    r = c.get("/")
    assert r.status_code == 503 and r.text == db.MISSING_TEXT
    assert not os.path.exists(path)


def test_the_pollers_polls_make_no_database(clean_env, tmp_path, capsys):
    path = str(tmp_path / "test.db")
    clean_env.setenv("PATCHBAY_LIBRENMS_URL", "http://192.0.2.1")
    assert cli.main(["poll", "--service", "poller"]) == 1
    err = capsys.readouterr().err
    assert db.MISSING_TEXT in err and path in err
    assert not os.path.exists(path)
    open(path, "w").close()
    assert cli.main(["poll", "--service", "poller"]) == 1
    assert os.path.getsize(path) == 0


def test_the_pollers_interval_stands_while_the_database_is_gone(clean_env, tmp_path):
    assert config.read_poll_interval(config.environment()) > 0     # before a start: the default
    db.set_started(True)
    with pytest.raises(config.DeclarationReadError):
        config.read_poll_interval(config.environment())


def test_every_opener_leaves_a_missing_file_alone(clean_env, tmp_path):
    path = str(tmp_path / "test.db")
    db.set_started(True)
    from patchbay import setup_restore, transports, web
    for call in (lambda: db.connect(path).__enter__(), web._conn,
                 lambda: transports.WebhookDispatcher(path).send([])):
        with pytest.raises(db.Missing):
            call()
    assert not web._database_locked(path)
    assert not setup_restore.code_ok(path, "AAAA-AAAA")
    with db.lease_heartbeat(path, "me"):
        pass
    assert not os.path.exists(path)


def test_the_demo_still_makes_its_own_file(clean_env, tmp_path):
    out = tmp_path / "demo.db"
    assert cli.main(["demo", "--db", str(out)]) == 0
    with db.connect(str(out)) as conn:
        assert db.get_state(conn, demo.MARKER) == "1"


def test_a_start_that_cannot_make_the_database_says_why(clean_env, tmp_path, monkeypatch, capsys):
    def full(conn):
        raise sqlite3.OperationalError("database or disk is full")
    monkeypatch.setattr(db, "init", full)
    assert cli._prepare_database("web") == 1
    assert "database or disk is full" in capsys.readouterr().err


@pytest.mark.parametrize("command", [["web"], ["poller"], ["poll"], ["show", "devices"]])
def test_a_start_without_the_data_folder_names_it(clean_env, tmp_path, capsys, command):
    folder = tmp_path / "data"
    clean_env.setenv("PATCHBAY_DB", str(folder / "test.db"))
    assert cli.main(command) == 1
    err = capsys.readouterr().err
    assert f"the folder {folder} doesn't exist" in err and db.MISSING_TEXT not in err
    assert not folder.exists()


@pytest.mark.parametrize("stack", [True, False])
def test_the_two_services_start_together_on_an_empty_folder(tmp_path, stack):
    """Each through its own start, in processes of their own."""
    path = str(tmp_path / "test.db")
    env = {k: os.environ[k] for k in ("PATH", "HOME", "PYTHONPATH") if k in os.environ}
    env |= {"PATCHBAY_ENV": "/dev/null", "PATCHBAY_DB": path}
    if stack:
        env["PATCHBAY_STACK"] = "2"
    code = ("import sys; from patchbay import cli, db, access; what = sys.argv[1]\n"
            "assert cli._prepare_database(what) is None\n"
            "cli._start_settings(what)\n"
            "print(access.stored(sys.argv[2]).setup)")
    both = [subprocess.Popen([sys.executable, "-c", code, what, path], env=env, text=True,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            for what in ("web", "poller", "web", "poller")]
    for p in both:
        out, err = p.communicate(timeout=100)
        assert p.returncode == 0 and out.strip() == str(stack), err
