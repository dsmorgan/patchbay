"""The release recorded in the database and the moves patchbay refuses
(#324, ADR-0006 rule 4)."""

import argparse
import hashlib
import sqlite3

import pytest

from patchbay import cli, db, release
from patchbay.release import assess, move, parse


def fingerprint(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def make(path, recorded=None):
    """A migrated database that records `recorded` (None: a pre-record one)."""
    with db.connect(path) as conn:
        db.init(conn)
        conn.execute("DELETE FROM app_state WHERE key = ?", (release.STATE_KEY,))
        if recorded:
            db.set_state(conn, release.STATE_KEY, recorded)


# --- the move table ----------------------------------------------------------

@pytest.mark.parametrize("recorded, running, kind", [
    # before 1.0: forward from anywhere, never back
    ("0.12.0", "0.35.0", "upgrade"),
    ("0.34.0", "0.34.1", "upgrade"),
    ("0.34.0", "0.34.0", "same"),
    ("0.35.0", "0.34.0", "refused"),
    ("0.34.1", "0.34.0", "refused"),
    # from 1.0: patch moves in either direction
    ("1.4.0", "1.4.3", "upgrade"),
    ("1.4.3", "1.4.0", "back"),
    ("1.4.3", "1.4.3", "same"),
    # any later minor, back one minor
    ("1.3.0", "1.6.0", "upgrade"),
    ("1.6.2", "1.5.9", "back"),
    ("1.6.0", "1.4.0", "refused"),
    ("1.6.0", "1.0.0", "refused"),
    # 0.x to 1.0
    ("0.40.0", "1.0.0", "upgrade"),
    # across a major: next major only, from the last minor only
    ("2.0.0", "1.9.0", "refused"),
    ("1.9.0", "3.0.0", "refused"),
    ("0.40.0", "2.0.0", "refused"),
])
def test_the_move_table(recorded, running, kind):
    assert move(parse(recorded), parse(running))[0] == kind


def test_the_next_major_starts_only_from_the_last_minor(monkeypatch):
    # the 2.0 release lists the last 1.x minor; a major without an entry has no way on
    assert move((1, 9, 0), (2, 0, 0))[0] == "refused"
    monkeypatch.setitem(release.LAST_MINOR, 1, 9)
    assert move((1, 9, 4), (2, 0, 0))[0] == "upgrade"
    kind, why = move((1, 8, 0), (2, 0, 0))
    assert kind == "refused" and "1.9" in why
    assert move((2, 1, 0), (1, 9, 0))[0] == "refused"


def test_a_refusal_names_the_release_to_install():
    kind, why = move((0, 36, 0), (0, 34, 0))
    assert kind == "refused" and "0.36.0 or a later release" in why
    kind, why = move((1, 6, 0), (1, 4, 0))
    assert "1.6.0 or a later release" in why and "restore a backup" in why


def test_versions_parse_with_a_prefix_and_a_build_suffix():
    assert parse("v1.2.3") == parse("1.2.3+abc1234") == (1, 2, 3)
    assert parse("1.4") == (1, 4, 0)
    assert parse("nonsense") is None


# --- recording ---------------------------------------------------------------

def test_a_new_database_records_this_release(tmp_path):
    path = str(tmp_path / "new.db")
    start = assess(path)
    assert (start.kind, start.recorded, start.is_upgrade) == ("new", None, False)
    assert not (tmp_path / "new.db").exists()       # assessing creates nothing
    with db.connect(path) as conn:
        db.init(conn)
        assert release.recorded_release(conn) == ".".join(map(str, parse(release.__version__)))
    assert assess(path).kind == "same"


def test_a_database_without_a_record_is_an_upgrade_and_gets_one(tmp_path):
    path = str(tmp_path / "old.db")
    make(path)
    before = fingerprint(path)
    start = assess(path)
    assert (start.kind, start.recorded, start.is_upgrade) == ("unrecorded", None, True)
    assert fingerprint(path) == before              # assess writes nothing
    with db.connect(path) as conn:
        db.init(conn)
        assert release.recorded_release(conn) is not None
    assert assess(path).kind == "same"


def test_the_record_comes_from_an_earlier_release(tmp_path):
    path = str(tmp_path / "up.db")
    make(path, "0.30.0")
    start = assess(path, "0.34.0")
    assert (start.kind, start.recorded, start.running, start.is_upgrade) == (
        "upgrade", "0.30.0", "0.34.0", True)
    with db.connect(path) as conn:
        release.record(conn, "0.34.0")
        assert release.recorded_release(conn) == "0.34.0"


def test_going_back_keeps_the_later_record(tmp_path):
    path = str(tmp_path / "back.db")
    make(path, "1.6.0")
    with db.connect(path) as conn:
        release.record(conn, "1.5.2")
        assert release.recorded_release(conn) == "1.6.0"
    assert assess(path, "1.5.2").kind == "back"
    assert assess(path, "1.4.0").kind == "refused"  # two back is still refused


def test_a_record_equal_to_this_release_is_not_rewritten(tmp_path):
    path = str(tmp_path / "same.db")
    make(path, release.__version__)
    before = fingerprint(path)
    with db.connect(path) as conn:
        db.init(conn)
    assert fingerprint(path) == before


# --- refusing ----------------------------------------------------------------

@pytest.fixture()
def later(clean_env, tmp_path):
    path = str(tmp_path / "test.db")
    make(path, "99.0.0")
    return path


def test_web_refuses_a_later_database_and_writes_nothing(later, capsys):
    before = fingerprint(later)
    assert cli.cmd_web(argparse.Namespace(host="127.0.0.1", port=8080)) == 1
    err = capsys.readouterr().err
    assert err.count("[fail]") == 1 and "99.0.0 or a later release" in err
    assert fingerprint(later) == before


def test_the_poller_refuses_before_it_starts_anything(later, capsys, monkeypatch):
    monkeypatch.setattr(cli.subprocess, "Popen",
                        lambda *a, **k: pytest.fail("the poller started a poll"))
    before = fingerprint(later)
    assert cli.cmd_poller(argparse.Namespace(wait=[])) == 1
    assert "99.0.0 or a later release" in capsys.readouterr().err
    assert fingerprint(later) == before


def test_a_poll_refuses_too(later, capsys):
    before = fingerprint(later)
    assert cli.cmd_poll(argparse.Namespace(source=[])) == 1
    assert "99.0.0" in capsys.readouterr().err
    assert fingerprint(later) == before


def test_the_database_is_still_there_after_a_refusal(later):
    assert sqlite3.connect(later).execute(
        "SELECT value FROM app_state WHERE key = 'db_release'").fetchone() == ("99.0.0",)


def test_a_file_that_is_not_a_database_is_refused_not_migrated(tmp_path):
    path = tmp_path / "junk.db"
    path.write_bytes(b"not a database" * 100)
    start = assess(str(path))
    assert start.kind == "refused" and "can't read" in start.refusal


def test_a_lock_that_outlasts_the_wait_is_refused(tmp_path, monkeypatch):
    path = str(tmp_path / "locked.db")
    make(path, "0.30.0")
    real = sqlite3.connect
    monkeypatch.setattr(release.sqlite3, "connect",
                        lambda *a, **k: real(*a, **{**k, "timeout": 0.1}))
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        assert assess(path).kind == "refused"
    finally:
        holder.close()


def test_other_commands_that_migrate_refuse_too(later, capsys):
    before = fingerprint(later)
    assert cli.cmd_show(argparse.Namespace()) == 1
    assert "99.0.0" in capsys.readouterr().err
    assert fingerprint(later) == before


def test_an_unparseable_record_is_unrecorded_and_the_next_init_replaces_it(tmp_path):
    path = str(tmp_path / "odd.db")
    make(path, "not-a-release")
    start = assess(path)
    assert (start.kind, start.recorded, start.supported) == ("unrecorded", "not-a-release", True)
    with db.connect(path) as conn:
        db.init(conn)
        assert release.recorded_release(conn) == ".".join(map(str, parse(release.__version__)))
