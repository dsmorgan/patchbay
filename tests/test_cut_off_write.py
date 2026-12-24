"""Every open of the database works after a kill in the middle of a write
(#663). Each journal here is a real one, left by a process that SIGKILL ended."""
from __future__ import annotations

import json
import multiprocessing
import os
import re
import signal
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from patchbay import (access, cli, config, db, dns_fallback, mcp_token, premigrate, readonly,
                      release, settings_store)

EARLIER = "0.49.0"      # a release that this one upgrades from
SRC = Path(readonly.__file__).parent
not_root = pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0,
                              reason="root writes anywhere")

# A write too large for its cache, so it reaches the file before the commit
WRITER = """
import os, signal, sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
conn.execute("PRAGMA cache_size = 5")
conn.execute("BEGIN IMMEDIATE")
conn.execute("UPDATE app_state SET value = 'half' WHERE key = 'kept'")
conn.execute("CREATE TABLE junk (x)")
conn.executemany("INSERT INTO junk VALUES (?)", ((os.urandom(900),) for _ in range(2000)))
if sys.argv[2] == "wait":
    print("writing", flush=True)
    sys.stdin.readline()
    conn.commit()
    sys.exit(0)
if sys.argv[2] == "commit":
    conn.commit()
os.kill(os.getpid(), signal.SIGKILL)
"""


def make(path, recorded=release.__version__):
    with db.connect(path) as conn:
        db.init(conn)
        db.set_state(conn, "kept", "committed")
        db.set_state(conn, release.STATE_KEY, recorded)


def cut_off(path, how="kill"):
    p = subprocess.run([sys.executable, "-c", WRITER, path, how], timeout=60)
    assert p.returncode == -signal.SIGKILL
    if how == "kill":       # hot: a read-only connection can't read past it
        assert os.path.getsize(path + "-journal") > 0
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                conn.execute("SELECT 1 FROM sqlite_master").fetchone()


def dump(path):
    with closing(sqlite3.connect(path)) as conn:
        return "\n".join(conn.iterdump())


@pytest.fixture()
def path(clean_env, tmp_path):
    access.forget()
    p = str(tmp_path / "test.db")
    make(p)
    return p


@pytest.fixture()
def hot(path):
    """The database with a hot journal, and what it held before that write."""
    before = dump(path)
    cut_off(path)
    return path, before


def test_a_start_undoes_the_write(hot):
    path, before = hot
    assert release.assess(path).kind == "same"
    assert not os.path.exists(path + "-journal") and dump(path) == before


def test_a_command_works(hot, capsys):
    path, before = hot
    assert cli.main(["show", "devices"]) == 0
    assert "[fail]" not in capsys.readouterr().err
    with db.connect(path) as conn:
        assert db.get_state(conn, "kept") == "committed"


def _start(path, barrier, results):
    barrier.wait(30)
    results.put(premigrate.prepare(path, "web"))


def test_services_that_start_together_all_work(hot):
    path, before = hot
    ctx = multiprocessing.get_context("fork")
    barrier, results = ctx.Barrier(6), ctx.Queue()
    ps = [ctx.Process(target=_start, args=(path, barrier, results)) for _ in range(6)]
    for p in ps:
        p.start()
    codes = [results.get(timeout=60) for _ in ps]
    for p in ps:
        p.join(30)
    assert codes == [None] * 6 and dump(path) == before


def test_a_process_that_still_writes_is_left_alone(path):
    p = subprocess.Popen([sys.executable, "-c", WRITER, path, "wait"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert p.stdout.readline() == b"writing\n"
        journal = os.stat(path + "-journal")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            readonly.connect(path, 0.2)
        assert readonly._roll_back(path, 0.2) is not None   # nor by the connection that may write
        assert os.stat(path + "-journal").st_ino == journal.st_ino
        p.communicate(b"\n", timeout=60)
    finally:
        p.kill()
        p.wait()
    assert p.returncode == 0
    with db.connect(path) as conn:      # its commit is whole
        assert db.get_state(conn, "kept") == "half"
        assert conn.execute("SELECT count(*) FROM junk").fetchone()[0] == 2000
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_a_refused_database_changes_only_by_the_rollback(clean_env, tmp_path, capsys):
    path = str(tmp_path / "test.db")
    make(path, "99.0.0")
    before = Path(path).read_bytes()
    cut_off(path)
    assert premigrate.prepare(path, "web") == 1
    assert "last migrated by patchbay 99.0.0" in capsys.readouterr().err
    assert Path(path).read_bytes() == before


def test_a_first_start_that_was_cut_off_counts_as_new(clean_env, tmp_path):
    path = str(tmp_path / "test.db")
    script = WRITER.replace("conn.execute(\"UPDATE app_state SET value = 'half' "
                            "WHERE key = 'kept'\")", "")
    subprocess.run([sys.executable, "-c", script, path, "kill"], timeout=60)
    assert os.path.getsize(path) and os.path.exists(path + "-journal")
    assert release.assess(path).kind == "new"
    assert premigrate.prepare(path, "web") is None and release.assess(path).kind == "same"


# --- what can't be undone -------------------------------------------------------

@not_root
@pytest.mark.parametrize("what", ["file", "folder", "both"])
def test_a_write_that_cannot_be_undone_says_what_to_do(hot, tmp_path, capsys, what):
    path, before = hot
    if what != "folder":
        os.chmod(path, 0o400)
    if what != "file":
        os.chmod(tmp_path, 0o500)
    try:
        assert premigrate.prepare(path, "web") == 1
        err = capsys.readouterr().err
        assert "a write to the database was cut off" in err and "Keep the -journal" in err
        assert path in err and os.path.exists(path + "-journal")
        assert "can't be read: a write" in premigrate.not_a_database(path)
        assert access.stored(path) is access.UNKNOWN    # never "sign-in is off"
    finally:
        os.chmod(tmp_path, 0o700)
        os.chmod(path, 0o600)
    assert premigrate.prepare(path, "web") is None and dump(path) == before


@not_root
def test_a_read_only_database_without_a_journal_still_reads(path, tmp_path):
    os.chmod(path, 0o400)
    os.chmod(tmp_path, 0o500)
    try:
        assert release.assess(path).kind == "same"
    finally:
        os.chmod(tmp_path, 0o700)


# --- the other read-only opens ----------------------------------------------------

def test_requests_read_what_was_committed(clean_env, tmp_path):
    path = str(tmp_path / "test.db")
    make(path)
    with db.connect(path) as conn:
        token = mcp_token.create(conn, "test")
        db.set_state(conn, dns_fallback.STATE_KEY, json.dumps(
            {"answers": {"nms.example.net": {"ips": ["192.0.2.7"], "at": 1}}}))
    for read, good in (
            (lambda: mcp_token.stored(path)[0], mcp_token.digest(token)),
            (lambda: dns_fallback._stored(path, "nms.example.net", False)[0]["ips"],
             ["192.0.2.7"]),
            (lambda: (access.forget(), access.stored(path))[1] is access.UNKNOWN, False),
            (lambda: premigrate._recorded(path), release.__version__),
            (lambda: config.stored_settings(path).seeded, False),
            (lambda: db.backup(path, path + ".copy") > 0, True),
            (lambda: premigrate.not_a_database(path), None)):
        cut_off(path)
        assert read() == good


def test_healthz_after_a_poll_was_killed(clean_env, tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from patchbay import web
    path = str(tmp_path / "test.db")
    make(path)
    with db.connect(path) as conn:      # the last poll is long ago
        db.set_state(conn, "last_poll", json.dumps({"ts": 1000.0}))
    clean_env.setenv("PATCHBAY_AUTH", "none")       # so nothing else reads the database first
    cut_off(path)
    # an unreadable database would count as never polled, and so as ok for a while
    assert TestClient(web.app).get("/healthz").text == "stale"


def test_the_mcp_server(hot):
    pytest.importorskip("mcp")
    from types import SimpleNamespace

    from patchbay import mcp_server
    path, _ = hot
    settings = SimpleNamespace(db_path=path, declarations_readable=True)
    with mcp_server._read_only(settings) as conn:
        assert db.get_state(conn, "kept") == "committed"
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM app_state")


@not_root
def test_the_mcp_server_says_why_it_cannot_read(hot):
    pytest.importorskip("mcp")
    from types import SimpleNamespace

    from patchbay import mcp_server
    path, _ = hot
    os.chmod(path, 0o400)
    for readable in (True, False):
        with pytest.raises(mcp_server.ToolError, match="Keep the -journal"):
            with mcp_server._read_only(SimpleNamespace(
                    db_path=path, declarations_readable=readable)):
                pass


def test_a_wal_database_needs_no_rollback(path):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
    cut_off(path, "commit")
    assert os.path.getsize(path + "-wal") > 0
    os.remove(path + "-shm")        # as after a power loss
    assert release.assess(path).kind == "same"
    with closing(readonly.connect(path, 5)) as conn:    # the commit is only in the -wal
        assert conn.execute("SELECT value FROM app_state WHERE key = 'kept'"
                            ).fetchone()[0] == "half"
    assert os.path.getsize(path + "-wal") > 0


def test_every_read_only_open_goes_through_readonly():
    found = {f.name for f in SRC.glob("**/*.py")
             if re.search(r"\?mode=ro\b", f.read_text(encoding="utf-8"))}
    # release.assess tells a missing file from one that it can't read, then
    # uses readonly.readable; a pre-upgrade backup opens as immutable
    assert found == {"release.py", "upgrade_report.py"}


# --- a migration that was cut off -------------------------------------------------

def _migrate_and_die(path):
    def partway(conn):
        conn.commit()
        conn.execute("PRAGMA cache_size = 5")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE app_state SET value = 'half' WHERE key = 'kept'")
        conn.execute("CREATE TABLE junk (x)")
        conn.executemany("INSERT INTO junk VALUES (?)",
                         ((os.urandom(900),) for _ in range(2000)))
        os.kill(os.getpid(), signal.SIGKILL)
    db._drop_replaced_indexes = partway
    premigrate.prepare(path, "web")
    os._exit(0)


@pytest.fixture()
def migrating(clean_env, tmp_path):
    """An upgrade killed an hour ago in the middle of a large write."""
    access.forget()
    path = str(tmp_path / "test.db")
    make(path, EARLIER)
    p = multiprocessing.get_context("fork").Process(target=_migrate_and_die, args=(path,))
    p.start()
    p.join(60)
    assert p.exitcode == -signal.SIGKILL and os.path.getsize(path + "-journal") > 0
    for name in (path, path + "-journal", premigrate.marker_path(path)):
        at = os.stat(name).st_mtime - 3600
        os.utime(name, (at, at))
    return path


def test_a_cut_off_migration_is_still_restored(migrating, capsys):
    path = migrating
    # what a start, a request, and a dry run read before the recovery leaves the
    # journal: a rollback would pass for another process's write
    modified = os.stat(path).st_mtime
    access.stored(path, timeout=1)
    with pytest.raises(settings_store.DeclarationReadError, match="upgrade"):
        config.stored_settings(path)
    with pytest.raises(readonly.CantRollBack, match="upgrade"):
        db.backup(path, path + ".copy")
    assert not os.path.exists(path + ".copy")
    assert premigrate.refusal(path, "settings import") == 1
    assert "an upgrade of the database was cut off" in capsys.readouterr().err
    assert os.stat(path).st_mtime == modified and os.path.exists(path + "-journal")
    capsys.readouterr()
    assert premigrate.prepare(path, "web") is None
    err = capsys.readouterr().err
    assert "restored it from" in err and "[fail]" not in err
    assert "Anything written to the database since that backup is gone" in err
    assert not os.path.exists(premigrate.marker_path(path))
    assert release.assess(path).kind == "same"
    with db.connect(path) as conn:
        assert db.get_state(conn, "kept") == "committed"


def test_a_recovery_killed_after_the_rollback_still_restores(migrating, capsys, monkeypatch):
    path = migrating

    class Killed(BaseException):
        pass

    real = premigrate._state

    def die(*a, **k):
        real(*a, **k)
        raise Killed
    with monkeypatch.context() as m:
        m.setattr(premigrate, "_state", die)
        with pytest.raises(Killed):
            premigrate.prepare(path, "web")
    assert not os.path.exists(path + "-journal")        # rolled back, not restored
    assert premigrate.prepare(path, "web") is None
    assert "restored it from" in capsys.readouterr().err


def test_a_finished_migration_with_a_later_write_cut_off_keeps_its_data(path, capsys):
    """The record is there, so the backup must not go back over what was
    committed since."""
    backup = Path(premigrate.backup_dir(path))
    backup.mkdir()
    name = premigrate.backup_name(EARLIER, release.__version__)
    db.backup(path, str(backup / name))
    with db.connect(path) as conn:
        db.set_state(conn, "kept", "since")
    cut_off(path)
    Path(premigrate.marker_path(path)).write_text(json.dumps(
        {"backup": name, "to": release.__version__, "at": db.now()}))
    assert premigrate.prepare(path, "web") is None
    assert "after it finished" in capsys.readouterr().err
    with db.connect(path) as conn:
        assert db.get_state(conn, "kept") == "since"
