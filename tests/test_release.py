"""The release recorded in the database and the moves patchbay refuses
(#324, ADR-0006 rule 4)."""

import argparse
import io
import hashlib
import sqlite3

import pytest

from patchbay import access, cli, db, release, wizard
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
    # before 1.0: forward from the floor (#441) on, never back
    ("0.49.0", "0.90.0", "upgrade"),
    ("0.49.3", "0.50.0", "upgrade"),
    ("0.90.0", "0.90.1", "upgrade"),
    ("0.90.0", "0.90.0", "same"),
    ("0.91.0", "0.90.0", "refused"),
    ("0.90.1", "0.90.0", "refused"),
    # from before the floor: never, 1.0 and later included
    ("0.48.9", "0.50.0", "refused"),
    ("0.12.0", "0.90.0", "refused"),
    ("0.40.0", "1.0.0", "refused"),
    # from 1.0: patch moves in either direction
    ("1.4.0", "1.4.3", "upgrade"),
    ("1.4.3", "1.4.0", "back"),
    ("1.4.3", "1.4.3", "same"),
    # any later minor, never back one
    ("1.3.0", "1.6.0", "upgrade"),
    ("1.6.2", "1.5.9", "refused"),
    ("1.1.0", "1.0.5", "refused"),
    ("1.6.0", "1.4.0", "refused"),
    ("1.6.0", "1.0.0", "refused"),
    # 0.x to 1.0
    ("0.49.0", "1.0.0", "upgrade"),
    # across a major: next major only, from the last minor only
    ("2.0.0", "1.9.0", "refused"),
    ("1.9.0", "3.0.0", "refused"),
    ("0.90.0", "2.0.0", "refused"),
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
    for back in ((1, 5, 9), (1, 4, 0)):
        kind, why = move((1, 6, 0), back)
        assert kind == "refused" and "1.6.0 or a later release" in why
        assert "restore a backup" in why


def test_a_database_from_before_the_floor_names_the_release_to_run_first():
    for running in ((0, 90, 0), (1, 2, 0), (2, 0, 0)):
        kind, why = move((0, 48, 0), running)
        assert kind == "refused" and "Install patchbay 0.49.x first" in why
        assert "0.48.0" in why and "let it poll once" in why and release._text(running) in why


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


def test_a_database_without_a_record_is_refused(tmp_path):
    path = str(tmp_path / "old.db")
    make(path)
    with db.connect(path) as conn:
        conn.execute("INSERT INTO devices (name, source) VALUES ('sw1.example.net', 'librenms')")
    before = fingerprint(path)
    start = assess(path)
    assert (start.kind, start.recorded, start.too_old) == ("refused", None, True)
    assert "no record" in start.refusal and "Install patchbay 0.49.x first" in start.refusal
    assert fingerprint(path) == before


@pytest.mark.parametrize("sql", [
    "INSERT INTO settings (setting, position, entry) VALUES ('poll_interval', 0, '60')",
    "INSERT INTO app_state VALUES ('session_secret', 'x')",
    "INSERT INTO app_state VALUES ('password_hash', 'x')",
    "INSERT INTO vlans (vid, name, source) VALUES (10, 'a', 'librenms')"])
def test_anything_stored_makes_a_database_without_a_record_an_old_one(tmp_path, sql):
    path = str(tmp_path / "old.db")
    make(path)
    assert assess(path).kind == "new"       # tables alone: a first start in progress
    with db.connect(path) as conn:
        conn.execute(sql)
    assert assess(path).too_old


def test_what_a_first_start_writes_before_its_record(tmp_path, monkeypatch):
    """BEFORE_RECORD is what db.init and premigrate's marks write, and what
    0.49.0 to 0.51.0 wrote too, no more and no less: a key missing there would
    refuse a first start that was cut off."""
    monkeypatch.setattr(release, "record", lambda conn: None)
    with db.connect(str(tmp_path / "a.db")) as conn:
        wizard.mark_new(conn)
        access.mark_setup(conn)
        db.init(conn)
        assert {k for (k,) in conn.execute("SELECT key FROM app_state")} == (
            release.BEFORE_RECORD - {"interfaces_reporters_backfilled"})
        assert release.judge(conn).kind == "new"
        db.init(conn)                       # and a peer's init goes on


def test_a_peer_that_records_between_the_two_reads_is_not_old(tmp_path, monkeypatch):
    path = str(tmp_path / "a.db")
    make(path, release.__version__)
    real, answers = release.recorded_release, [None]
    monkeypatch.setattr(release, "recorded_release",
                        lambda conn: answers.pop() if answers else real(conn))
    monkeypatch.setattr(release, "_holds_data", lambda conn: True)
    assert assess(path).kind == "same"


@pytest.mark.parametrize("recorded", ["0.48.0", None])
def test_no_caller_of_init_gets_past_the_floor(tmp_path, recorded):
    path = str(tmp_path / "old.db")
    make(path, recorded)
    with db.connect(path) as conn:
        db.set_state(conn, "session_secret", "x")
    before = fingerprint(path)
    with db.connect(path) as conn, pytest.raises(release.TooOld, match="0.49.x first"):
        db.init(conn)
    assert fingerprint(path) == before


def test_the_record_comes_from_an_earlier_release(tmp_path):
    path = str(tmp_path / "up.db")
    make(path, "0.49.0")
    start = assess(path, "0.50.0")
    assert (start.kind, start.recorded, start.running, start.is_upgrade) == (
        "upgrade", "0.49.0", "0.50.0", True)
    with db.connect(path) as conn:
        release.record(conn, "0.50.0")
        assert release.recorded_release(conn) == "0.50.0"


def test_going_back_a_patch_keeps_the_later_record(tmp_path):
    path = str(tmp_path / "back.db")
    make(path, "1.6.2")
    with db.connect(path) as conn:
        release.record(conn, "1.6.0")
        assert release.recorded_release(conn) == "1.6.2"
    assert assess(path, "1.6.0").kind == "back"
    before = fingerprint(path)
    assert assess(path, "1.5.2").kind == "refused"  # one minor back
    assert fingerprint(path) == before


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
    make(path, "0.49.0")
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


@pytest.mark.parametrize("recorded", ["0.48.0", None])
@pytest.mark.parametrize("command", [
    ["web"], ["poller"], ["poll"], ["show", "devices"], ["snapshot"], ["pin-ips"],
    ["settings", "import"], ["settings", "import", "--dry-run"],
    ["access", "set-password", "--stdin"]])
def test_every_command_refuses_a_database_from_before_the_floor(clean_env, tmp_path, capsys,
                                                                monkeypatch, recorded, command):
    path = str(tmp_path / "test.db")
    make(path, recorded)
    with db.connect(path) as conn:
        db.set_state(conn, "session_secret", "x")
    before = fingerprint(path)
    monkeypatch.setattr("sys.stdin", io.StringIO("a long enough password\n"))
    assert cli.main(command) == 1
    err = capsys.readouterr().err
    assert err.count("[fail]") == 1 and "Install patchbay 0.49.x first" in err
    assert fingerprint(path) == before
    assert {p.name for p in tmp_path.iterdir()} <= {"test.db", ".in-use.lock"}


def test_a_backup_and_an_export_still_read_a_database_from_before_the_floor(clean_env, tmp_path):
    """Neither migrates: they are how you take your data with you."""
    path = str(tmp_path / "test.db")
    make(path, "0.48.0")
    before = fingerprint(path)
    assert cli.main(["backup", str(tmp_path / "copy.db")]) == 0
    assert cli.main(["settings", "export", str(tmp_path / "s.toml")]) == 0
    assert fingerprint(path) == before


@pytest.mark.parametrize("damaged", ["not-a-release", "", b"\xff\xfe\x00", 7,
                                     "0." + "9" * 5000 + ".0", "9" * 5000 + ".0.0", "0.9999999999"])
def test_a_damaged_record_counts_as_this_release_and_the_next_init_replaces_it(tmp_path, damaged):
    path = str(tmp_path / "odd.db")
    make(path)
    with db.connect(path) as conn:
        value = "CAST(? AS TEXT)" if isinstance(damaged, bytes) else "?"    # not valid UTF-8
        conn.execute(f"INSERT INTO app_state VALUES (?, {value})", (release.STATE_KEY, damaged))
    start = assess(path)
    assert (start.kind, start.supported, start.is_upgrade) == ("same", True, False)
    assert start.recorded is not None and start.damaged
    with db.connect(path) as conn:
        db.init(conn)
        assert release.recorded_release(conn) == ".".join(map(str, parse(release.__version__)))


def test_a_record_that_cannot_be_read_is_not_a_missing_one(tmp_path):
    conn = sqlite3.connect(":memory:")
    assert release.recorded_release(conn) is None       # no table: no record
    conn.execute("CREATE TABLE app_state (other TEXT)")
    with pytest.raises(sqlite3.OperationalError):
        release.recorded_release(conn)
