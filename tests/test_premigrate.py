"""Back up before a migration, restore it when the migration fails (#325)."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import multiprocessing
import os
import sqlite3
import time
from unittest import mock

import pytest

from patchbay import access, cli, db, premigrate, release, review


def fingerprint(path):
    """What the database holds, but when a restore put it back."""
    conn = sqlite3.connect(path)
    try:
        return "\n".join(line for line in conn.iterdump() if f"'{db.RESTORED_KEY}'" not in line)
    finally:
        conn.close()


def make(path, recorded=None):
    with db.connect(path) as conn:
        db.init(conn)
        conn.execute("INSERT INTO app_state (key, value) VALUES ('marker', 'kept')")
        conn.execute("DELETE FROM app_state WHERE key = ?", (release.STATE_KEY,))
        if recorded:
            db.set_state(conn, release.STATE_KEY, recorded)


@pytest.fixture()
def home(clean_env, tmp_path):
    path = str(tmp_path / "test.db")
    return tmp_path, path


def backups(tmp_path):
    return premigrate.listing(str(tmp_path / "backups"))


def test_an_upgrade_takes_a_private_named_backup_then_migrates(home, capsys):
    tmp, path = home
    make(path, "0.49.0")
    before = fingerprint(path)
    assert premigrate.prepare(path, "web") is None
    (b,) = backups(tmp)
    name = os.path.basename(b)
    assert name.startswith("pre-upgrade-0.49.0-to-") and name.endswith("Z.db")
    assert os.stat(b).st_mode & 0o777 == 0o600
    assert fingerprint(b) == before                      # the state before the migration
    assert release.assess(path).kind == "same"           # and it migrated
    assert "backed up the database" in capsys.readouterr().err


@pytest.mark.parametrize("recorded", [None, "same", "later"])
def test_a_start_with_nothing_to_migrate_takes_no_backup(home, recorded):
    tmp, path = home
    if recorded is None:
        pass                                              # no file at all
    else:
        make(path, release.__version__ if recorded == "same" else "99.0.0")
    code = premigrate.prepare(path, "web")
    assert code == (1 if recorded == "later" else None)
    assert backups(tmp) == [] and not (tmp / "backups").exists()


def test_a_supported_step_back_takes_no_backup(home, monkeypatch):
    tmp, path = home
    make(path, "1.4.3")
    monkeypatch.setattr(release, "__version__", "1.4.2")
    assert release.assess(path).kind == "back"
    assert premigrate.prepare(path, "web") is None and backups(tmp) == []


def test_a_minor_back_is_refused_before_anything_changes(home, monkeypatch, capsys):
    tmp, path = home
    make(path, "1.5.0")
    before = fingerprint(path)
    monkeypatch.setattr(release, "__version__", "1.4.2")
    assert premigrate.prepare(path, "web") == 1
    err = capsys.readouterr().err
    assert "1.5.0 or a later release" in err and "holds no backup that this release can open" in err
    assert "patchbay restore" not in err
    assert fingerprint(path) == before and backups(tmp) == []


def after_patches(path, monkeypatch):
    """1.5.0, then 1.6.0, 1.6.1, and 1.6.2, and back to 1.5.0."""
    make(path, "1.5.0")
    for version in ("1.6.0", "1.6.1", "1.6.2", "1.5.0"):
        monkeypatch.setattr(release, "__version__", version)
        if version != "1.5.0":
            assert premigrate.prepare(path, "web") is None


@pytest.mark.parametrize("env, steps", [
    ({"PATCHBAY_STACK": "3"}, ["`docker compose stop patchbay poller`",
                               "`docker compose run --rm patchbay patchbay restore {}`",
                               "`docker compose up -d`"]),
    ({"container": "podman", "PATCHBAY_STACK": "3"},
     ["`systemctl --user stop patchbay`",
      "`podman run --rm -v patchbay-data:/data ghcr.io/dsmorgan/patchbay:{v} patchbay restore {}`",
      "`systemctl --user start patchbay`", "rootful"]),
    ({}, ["run `patchbay restore {}` with this release",
          "`docker compose stop patchbay patchbay-poller`"])])
def test_the_refusal_gives_the_steps_and_names_the_backup(home, monkeypatch, capsys, env, steps):
    tmp, path = home
    for key in ("container", "PATCHBAY_STACK"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    after_patches(path, monkeypatch)
    [from_minor] = [p for p in backups(tmp) if "1.5.0-to-1.6.0" in p]
    capsys.readouterr()
    assert premigrate.prepare(path, "web") == 1
    err = capsys.readouterr().err
    for step in steps:
        assert step.replace("{}", str(from_minor)).replace("{v}", "1.5.0") in err
    assert "--pre-upgrade" not in err and err.count("[fail]") == 1
    assert premigrate.run_restore(path, str(from_minor), False) == 0
    assert "still refuses" not in capsys.readouterr().out
    assert premigrate.prepare(path, "web") is None


def test_a_restore_that_is_still_refused_names_the_one_that_is_not(home, monkeypatch, capsys):
    tmp, path = home
    after_patches(path, monkeypatch)
    [from_minor] = [p for p in backups(tmp) if "1.5.0-to-1.6.0" in p]
    capsys.readouterr()
    assert premigrate.run_restore(path, None, True) == 0    # 1.6.1's state
    out = capsys.readouterr().out
    assert "still refuses" in out and f"patchbay restore {from_minor}" in out


def test_the_newest_backup_of_any_kind_that_opens_is_named(tmp_path, monkeypatch):
    monkeypatch.setattr(release, "__version__", "1.5.0")
    for name, recorded in (("pre-upgrade-1.5.0-to-1.6.0-20260101T000000Z.db", "1.5.0"),
                           ("scheduled-20260102T000000Z.db", "1.5.0"),
                           ("scheduled-20260103T000000Z.db", "1.6.0"),      # too new
                           ("on-demand-20260104T000000Z.db", "damaged")):
        make(str(tmp_path / name), recorded)
    (tmp_path / "scheduled-20260105T000000Z.db").write_bytes(b"not a database" * 100)
    assert premigrate.openable(str(tmp_path)) == str(tmp_path / "scheduled-20260102T000000Z.db")
    assert premigrate.openable(str(tmp_path / "none")) is None


def test_only_three_upgrade_backups_are_kept_and_others_never_removed(home):
    tmp, path = home
    d = tmp / "backups"
    d.mkdir()
    mine = [d / "patchbay-20260101-000000.db", d / "nightly.db",
            d / "pre-upgrade-notes.txt"]
    for f in mine:
        f.write_bytes(b"x")
    for n in range(5):
        (d / f"pre-upgrade-0.{n}.0-to-0.{n + 1}.0-2026010{n + 1}T000000Z.db").write_bytes(b"x")
    make(path, "0.49.0")
    assert premigrate.prepare(path, "web") is None
    kept = [os.path.basename(b) for b in backups(tmp)]
    assert len(kept) == 3 and kept[0].startswith("pre-upgrade-0.49.0-to-")
    assert kept[1:] == ["pre-upgrade-0.4.0-to-0.5.0-20260105T000000Z.db",
                        "pre-upgrade-0.3.0-to-0.4.0-20260104T000000Z.db"]
    assert all(f.exists() for f in mine)


def _touch(d, *names):
    d.mkdir(exist_ok=True)
    for n in names:
        (d / n).write_bytes(b"x")


def test_the_backup_from_before_the_last_minor_stays(home, monkeypatch):
    """1.3 -> 1.4.0, then patch after patch: the way back to 1.3 stays."""
    tmp, path = home
    make(path, "1.2.0")
    for running in ("1.3.0", "1.4.0", "1.4.1", "1.4.2", "1.4.3", "1.4.4"):
        monkeypatch.setattr(release, "__version__", running)
        assert premigrate.prepare(path, "web") is None
    moves = ["-".join(os.path.basename(b).split("-")[2:5]) for b in backups(tmp)]
    assert moves == ["1.4.3-to-1.4.4", "1.4.2-to-1.4.3", "1.4.1-to-1.4.2", "1.3.0-to-1.4.0"]
    monkeypatch.setattr(release, "__version__", "1.5.0")    # the next minor: that one is due
    assert premigrate.prepare(path, "web") is None
    moves = ["-".join(os.path.basename(b).split("-")[2:5]) for b in backups(tmp)]
    assert moves == ["1.4.4-to-1.5.0", "1.4.3-to-1.4.4", "1.4.2-to-1.4.3"]


def test_a_failed_minor_upgrade_does_not_take_the_kept_place(home, monkeypatch):
    tmp, path = home
    make(path, "1.0.0")
    for running in ("1.1.0", "1.1.1", "1.1.2"):
        monkeypatch.setattr(release, "__version__", running)
        assert premigrate.prepare(path, "web") is None
    with monkeypatch.context() as m:
        m.setattr(release, "__version__", "1.2.0")
        m.setattr(db, "_drop_replaced_indexes",
                  lambda conn: (_ for _ in ()).throw(sqlite3.OperationalError("boom")))
        assert premigrate.prepare(path, "web") == 1
    for running in ("1.1.3", "1.1.4", "1.1.5"):
        monkeypatch.setattr(release, "__version__", running)
        assert premigrate.prepare(path, "web") is None
    moves = ["-".join(os.path.basename(b).split("-")[2:5]) for b in backups(tmp)]
    assert moves == ["1.1.4-to-1.1.5", "1.1.3-to-1.1.4", "1.1.2-to-1.1.3", "1.0.0-to-1.1.0"]


@pytest.mark.parametrize("suffix", [premigrate.MARKER_SUFFIX, premigrate.RESTORED_SUFFIX])
def test_prune_keeps_a_backup_that_a_marker_or_a_restore_names(home, monkeypatch, suffix):
    tmp, _ = home
    d = tmp / "backups"
    names = [f"pre-upgrade-1.4.{n}-to-1.4.{n + 1}-2026010{n + 1}T000000Z.db" for n in range(6)]
    _touch(d, *names)
    monkeypatch.setattr(release, "__version__", "1.4.6")
    (tmp / ("other.db" + suffix)).write_text(json.dumps({"backup": names[0]}))
    (tmp / ("broken.db" + suffix)).write_text("[")
    gone = premigrate.prune(str(d))
    assert sorted(map(os.path.basename, gone)) == names[1:3]


def test_newest_finds_the_latest(home):
    tmp, path = home
    d = tmp / "backups"
    d.mkdir()
    for stamp in ("20260101T000000Z", "20261231T235959Z", "20260601T000000Z"):
        (d / f"pre-upgrade-unrecorded-to-0.35.0-{stamp}.db").write_bytes(b"x")
    assert premigrate.newest(str(d)).endswith("20261231T235959Z.db")
    assert premigrate.newest(str(tmp / "none")) is None


def test_a_backup_that_cannot_be_written_stops_before_migrating(home, capsys, monkeypatch):
    tmp, path = home
    make(path, "0.49.0")
    before = fingerprint(path)
    (tmp / "backups").write_text("a file where the folder goes")
    monkeypatch.setattr(db, "init", lambda conn: pytest.fail("migrated without a backup"))
    assert premigrate.prepare(path, "web") == 1
    err = capsys.readouterr().err
    assert "[fail] web: can't write the backup" in err and "not migrated" in err
    assert fingerprint(path) == before


@pytest.mark.parametrize("journal", ["wal", "delete"])
def test_a_migration_that_fails_partway_restores_the_database(home, capsys, monkeypatch, journal):
    tmp, path = home
    make(path, "0.49.0")
    with db.connect(path) as conn:
        conn.execute(f"PRAGMA journal_mode = {journal}")
    before = fingerprint(path)
    os.chmod(path, 0o644)
    real = db._drop_replaced_indexes

    def partway(conn):      # after the DDL above it ran; before the record
        conn.execute("ALTER TABLE devices ADD COLUMN half_done TEXT")
        conn.commit()
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(db, "_drop_replaced_indexes", partway)
    assert premigrate.prepare(path, "web") == 1
    err = capsys.readouterr().err
    assert "the migration failed (disk I/O error)" in err and "restored the database" in err
    assert fingerprint(path) == before
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert not any(os.path.exists(path + s) for s in ("-wal", "-shm", "-journal"))
    assert len(backups(tmp)) == 1                         # the backup stays
    monkeypatch.setattr(db, "_drop_replaced_indexes", real)
    assert premigrate.prepare(path, "web") is None        # the next start can try again
    assert release.assess(path).kind == "same"


def test_restore_replaces_the_file_and_removes_leftovers(home):
    tmp, path = home
    make(path, "0.49.0")
    b = str(tmp / "b.db")
    db.backup(path, b)
    with db.connect(path) as conn:
        conn.execute("UPDATE app_state SET value = 'changed' WHERE key = 'marker'")
    for s in ("-wal", "-shm", "-journal"):
        open(path + s, "wb").write(b"stale")
    premigrate.restore(b, path)
    assert fingerprint(path) == fingerprint(b)
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert not any(os.path.exists(path + s) for s in ("-wal", "-shm", "-journal"))
    assert os.path.exists(b)


def test_every_migrating_command_goes_through_the_backup(home):
    tmp, path = home
    make(path, "0.49.0")
    assert cli.cmd_show(argparse.Namespace(table="vlans")) == 0
    assert len(backups(tmp)) == 1


def _contender(path, out):
    import io
    import contextlib
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        code = premigrate.prepare(path, "p")
    out.put((code, err.getvalue()))


def test_two_processes_starting_together_take_one_backup(home, monkeypatch):
    tmp, path = home
    make(path, "0.49.0")
    ctx = multiprocessing.get_context("fork")
    out = ctx.Queue()
    lock = os.open(str(tmp / premigrate.LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o600)
    import fcntl
    fcntl.flock(lock, fcntl.LOCK_EX)    # hold the lock so both are waiting at once
    procs = [ctx.Process(target=_contender, args=(path, out)) for _ in range(2)]
    for p in procs:
        p.start()
    time.sleep(1)
    fcntl.flock(lock, fcntl.LOCK_UN)
    results = [out.get(timeout=60) for _ in procs]
    for p in procs:
        p.join(30)
    assert [r[0] for r in results] == [None, None]
    assert len(backups(tmp)) == 1
    assert any("waiting up to" in r[1] for r in results)
    assert release.assess(path).kind == "same"


def test_a_lock_that_outlasts_the_wait_stops_with_an_explanation(home, capsys):
    tmp, path = home
    make(path, "0.49.0")
    import fcntl
    fd = os.open(str(tmp / premigrate.LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    before = fingerprint(path)
    assert premigrate.prepare(path, "web", wait=0.5) == 1
    err = capsys.readouterr().err
    assert "waiting up to" in err and "migration lock" in err
    assert fingerprint(path) == before and backups(tmp) == []
    os.close(fd)


def test_repeated_failed_migrations_reuse_one_backup_and_keep_older_ones(home, monkeypatch):
    tmp, path = home
    make(path, "0.49.0")
    d = tmp / "backups"
    d.mkdir()
    old = [d / f"pre-upgrade-0.48.{n}-to-0.49.0-2026010{n + 1}T000000Z.db" for n in range(2)]
    for f in old:
        f.write_bytes(b"x")
    monkeypatch.setattr(db, "_drop_replaced_indexes",
                        lambda conn: (_ for _ in ()).throw(sqlite3.OperationalError("boom")))
    for _ in range(6):
        assert premigrate.prepare(path, "web") == 1
    assert len(backups(tmp)) == 3 and all(f.exists() for f in old)
    assert sum(os.path.basename(b).startswith("pre-upgrade-0.49.0-to-") for b in backups(tmp)) == 1


def test_a_backup_that_cannot_be_written_leaves_the_older_ones(home):
    tmp, path = home
    make(path, "0.49.0")
    d = tmp / "backups"
    d.mkdir()
    old = [d / f"pre-upgrade-0.48.{n}-to-0.49.0-2026010{n + 1}T000000Z.db" for n in range(3)]
    for f in old:
        f.write_bytes(b"x")
    os.chmod(d, 0o500)
    try:
        assert premigrate.prepare(path, "web") == 1
    finally:
        os.chmod(d, 0o700)
    assert all(f.exists() for f in old)


def test_a_failed_restore_says_where_the_backup_is(home, capsys, monkeypatch):
    tmp, path = home
    make(path, "0.49.0")
    monkeypatch.setattr(db, "_drop_replaced_indexes",
                        lambda conn: (_ for _ in ()).throw(sqlite3.OperationalError("boom")))
    monkeypatch.setattr(premigrate, "restore",
                        lambda b, p: (_ for _ in ()).throw(OSError("read-only")))
    assert premigrate.prepare(path, "web") == 1
    err = capsys.readouterr().err
    assert "restoring the backup failed too (read-only)" in err and "pre-upgrade-0.49.0" in err


def test_an_unreadable_database_is_looked_at_again_under_the_lock(home, monkeypatch):
    tmp, path = home
    make(path, "0.49.0")
    real = release.assess
    calls = []

    def assess(p, *a):      # the first look meets a peer's exclusive lock
        calls.append(1)
        if len(calls) == 1:
            return release.Start("refused", "x", refusal="can't read the database")
        return real(p, *a)
    monkeypatch.setattr(release, "assess", assess)
    assert premigrate.prepare(path, "web") is None
    assert len(calls) == 2 and len(backups(tmp)) == 1


def test_a_restored_then_modified_database_gets_a_fresh_backup(home, monkeypatch):
    tmp, path = home
    make(path, "0.49.0")
    real = db._drop_replaced_indexes
    monkeypatch.setattr(db, "_drop_replaced_indexes",
                        lambda conn: (_ for _ in ()).throw(sqlite3.OperationalError("boom")))
    assert premigrate.prepare(path, "web") == 1
    (first,) = backups(tmp)
    assert premigrate.prepare(path, "web") == 1      # untouched: the backup is reused
    assert backups(tmp) == [first]
    with db.connect(path) as conn:                    # weeks of use on the older release
        conn.execute("UPDATE app_state SET value = 'weeks later' WHERE key = 'marker'")
    assert premigrate.prepare(path, "web") == 1
    assert len(backups(tmp)) == 2 and backups(tmp)[1] == first
    assert "weeks later" in fingerprint(path)         # restored from the fresh backup


def test_a_new_database_is_made_under_the_lock_with_no_backup(home):
    tmp, path = home
    assert premigrate.prepare(path, "web") is None
    assert release.assess(path).kind == "same" and backups(tmp) == []
    assert premigrate.prepare(str(tmp / "other.db"), "show", create=False) is None
    assert not (tmp / "other.db").exists()


def _fresh(path, out):
    out.put(premigrate.prepare(path, "p"))


def test_two_processes_starting_on_a_fresh_volume_see_no_upgrade(home):
    tmp, path = home
    ctx = multiprocessing.get_context("fork")
    out = ctx.Queue()
    procs = [ctx.Process(target=_fresh, args=(path, out)) for _ in range(2)]
    for p in procs:
        p.start()
    assert [out.get(timeout=60) for _ in procs] == [None, None]
    for p in procs:
        p.join(30)
    assert backups(tmp) == [] and release.assess(path).kind == "same"


# A migration cut off by SIGKILL, `docker stop`, or a power loss (#325)

def _killed_partway(path, where):
    """In a child process: start the upgrade, and die by SIGKILL partway."""
    import signal

    def die(*a):
        os.kill(os.getpid(), signal.SIGKILL)
    if where == "mid-backup":
        def partial(src, dest):
            os.makedirs(os.path.dirname(dest))
            open(dest + ".partial", "wb").write(b"half a backup")
            die()
        db.backup = partial
    elif where == "before-marker":
        premigrate._write_marker = die
    elif where == "mid-marker":     # the .tmp is there, not the marker
        replace = os.replace
        os.replace = lambda a, b: die() if b == premigrate.marker_path(path) else replace(a, b)
    elif where == "marker-written":
        db.init = die
    elif where == "mid-write":      # part of one large write is in the file
        def writing(conn):
            conn.commit()
            conn.execute("PRAGMA cache_size = 5")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE bulk SET n = 0, x = 'half'")
            die()
        db._drop_replaced_indexes = writing
    elif where == "before-record":
        release.record = die
    elif where == "marker-gone":
        clear = premigrate._clear_marker

        def cleared(p):
            clear(p)
            die()
        premigrate._clear_marker = cleared
    elif where == "recovery-rolled-back":
        state = premigrate._state

        def read(*a, **k):
            state(*a, **k)
            die()
        premigrate._state = read
    elif where == "mid-restore":    # part of the backup's pages are in the file
        def copying(backup_path, db_path):
            src, dst = sqlite3.connect(backup_path), sqlite3.connect(db_path)
            dst.execute("PRAGMA cache_size = 5")
            src.backup(dst, pages=50, progress=lambda *a: a[1] < a[2] / 2 and die())
        premigrate._restore_live = copying
    elif where == "recovering":     # the backup is back, the marker not yet gone
        premigrate._clear_marker = die
    elif where == "mid-migration":
        def partway(conn):      # some DDL committed, the record not yet
            conn.execute("ALTER TABLE devices ADD COLUMN half_done TEXT")
            conn.commit()
            die()
        db._drop_replaced_indexes = partway
    else:                       # the migration committed, the marker not yet removed
        real = release.record

        def recorded(conn, *a):
            real(conn, *a)
            die()
        release.record = recorded
    premigrate.prepare(path, "web")
    os._exit(0)                 # not reached


def kill_partway(path, where="mid-migration"):
    ctx = multiprocessing.get_context("fork")
    p = ctx.Process(target=_killed_partway, args=(path, where))
    p.start()
    p.join(60)
    assert p.exitcode == -9


def test_a_migration_killed_partway_is_restored_at_the_next_start(home, capsys):
    tmp, path = home
    make(path, "0.49.0")
    before = fingerprint(path)
    kill_partway(path)
    marker = premigrate.marker_path(path)
    assert os.path.exists(marker)
    assert "half_done" in fingerprint(path)               # left half migrated
    (taken,) = backups(tmp)
    capsys.readouterr()
    assert premigrate.prepare(path, "web") is None
    err = capsys.readouterr().err
    assert "cut off while it migrated" in err and "reusing the backup" in err
    assert not os.path.exists(marker)
    assert backups(tmp) == [taken]                        # no copy of the half-done state
    assert fingerprint(taken) == before                   # still the state before the upgrade
    assert premigrate.newest(str(tmp / "backups")) == taken
    assert "half_done" not in fingerprint(path)
    assert release.assess(path).kind == "same"


def test_a_kill_after_the_migration_committed_still_ends_migrated(home, capsys):
    tmp, path = home
    make(path, "0.49.0")
    before = fingerprint(path)
    kill_partway(path, "after-commit")
    assert release.assess(path).kind == "same"            # it looks done, with the marker left
    assert premigrate.prepare(path, "show", create=False) is None
    assert "cut off" in capsys.readouterr().err
    assert not os.path.exists(premigrate.marker_path(path))
    (taken,) = backups(tmp)
    assert fingerprint(taken) == before and release.assess(path).kind == "same"


def test_a_release_with_the_marker_going_back_after_a_kill_gets_the_old_database(
        home, monkeypatch):
    tmp, path = home
    make(path, "0.49.0")
    before = fingerprint(path)
    kill_partway(path)
    monkeypatch.setattr(release, "__version__", "0.49.0")
    assert release.assess(path).kind == "same"            # half migrated, but "same"
    assert premigrate.prepare(path, "poller") is None
    assert fingerprint(path) == before
    assert not os.path.exists(premigrate.marker_path(path))


def test_a_marker_whose_backup_is_gone_stops_and_changes_nothing(home, capsys):
    tmp, path = home
    make(path, "0.49.0")
    kill_partway(path)
    half = fingerprint(path)
    for b in backups(tmp):
        os.remove(b)
    assert premigrate.prepare(path, "web") == 1
    err = capsys.readouterr().err
    assert "is missing" in err and "remove" in err and premigrate.MARKER_SUFFIX in err
    assert fingerprint(path) == half and os.path.exists(premigrate.marker_path(path))


@pytest.mark.parametrize("content", ["not json", '{"backup": "../../patchbay.key"}'])
def test_a_marker_that_names_no_backup_stops(home, capsys, content):
    tmp, path = home
    make(path, "0.49.0")
    open(premigrate.marker_path(path), "w").write(content)
    before = fingerprint(path)
    assert premigrate.prepare(path, "web") == 1
    assert "cut off" in capsys.readouterr().err
    assert fingerprint(path) == before and backups(tmp) == []


def test_a_marker_for_a_removed_database_is_dropped(home):
    tmp, path = home
    make(path, "0.49.0")
    kill_partway(path)
    os.remove(path)
    assert premigrate.prepare(path, "web") is None
    assert not os.path.exists(premigrate.marker_path(path))
    assert release.assess(path).kind == "same"            # a new database


def test_restore_removes_the_marker(home):
    tmp, path = home
    make(path, "0.49.0")
    b = str(tmp / "mine.db")
    db.backup(path, b)
    open(premigrate.marker_path(path), "w").write("{}")
    premigrate.restore(b, path)
    assert not os.path.exists(premigrate.marker_path(path))


def test_a_marker_that_cannot_be_removed_stops_the_start(home, capsys, monkeypatch):
    tmp, path = home
    make(path, "0.49.0")
    real = premigrate._clear_marker

    def stuck(p):
        raise PermissionError("read-only file system")
    monkeypatch.setattr(premigrate, "_clear_marker", stuck)
    assert premigrate.prepare(path, "web") == 1
    assert "can't be removed" in capsys.readouterr().err
    monkeypatch.setattr(premigrate, "_clear_marker", real)
    assert premigrate.prepare(path, "web") is None        # restored, then migrated again
    assert len(backups(tmp)) == 1 and release.assess(path).kind == "same"


def test_a_backup_cut_off_midway_is_cleaned_up(home):
    tmp, path = home
    make(path, "0.49.0")
    d = tmp / "backups"
    d.mkdir()
    left = d / "pre-upgrade-0.49.0-to-0.50.0-20260101T000000Z.db.partial"
    left.write_bytes(b"x")
    mine = d / "nightly.db.partial"
    mine.write_bytes(b"x")
    assert premigrate.prepare(path, "web") is None
    assert not left.exists() and mine.exists()


def test_a_record_cannot_put_a_path_into_the_backup_name(home):
    tmp, path = home
    make(path, "0.49.0/../../x")
    assert premigrate.prepare(path, "web") is None
    (b,) = backups(tmp)
    assert os.path.basename(b).startswith("pre-upgrade-0.49.0-to-")
    assert premigrate.backup_name("../../x", "0.50.0").startswith("pre-upgrade-unrecorded-to-")


def test_a_backup_taken_with_a_clock_behind_still_sorts_newest(home, monkeypatch):
    tmp, path = home
    make(path, "0.49.0")
    d = tmp / "backups"
    d.mkdir()
    for n in range(3):
        (d / f"pre-upgrade-0.48.{n}-to-0.49.0-2026010{n + 1}T000000Z.db").write_bytes(b"x")
    monkeypatch.setattr(premigrate.time, "time", lambda: 86400.0)   # 1970
    assert premigrate.prepare(path, "web") is None
    kept = [os.path.basename(b) for b in backups(tmp)]
    assert len(kept) == 3 and kept[0] == "pre-upgrade-0.49.0-to-%s-20260103T000001Z.db" % (
        release.__version__)


def test_a_file_system_without_locks_fails_at_once(home, capsys, monkeypatch):
    import errno
    import fcntl
    tmp, path = home
    make(path, "0.49.0")

    def nolock(fd, op):
        raise OSError(errno.ENOLCK, "No locks available")
    monkeypatch.setattr(fcntl, "flock", nolock)
    began = time.monotonic()
    assert premigrate.prepare(path, "web") == 1
    assert time.monotonic() - began < 5
    assert "can't lock" in capsys.readouterr().err and backups(tmp) == []


@pytest.mark.parametrize("where", ["mid-migration", "after-commit"])
def test_a_retried_migration_after_a_kill_adds_the_upgrade_notes_once(home, monkeypatch, where):
    import json
    from patchbay import upgrade_notes
    tmp, path = home
    make(path, "0.49.0")
    note = {"id": "n1", "release": release.__version__, "kind": "confirm",
            "title": "Check it", "body": "Once."}
    monkeypatch.setattr(upgrade_notes, "load", lambda: (note,))
    kill_partway(path, where)                             # the child inherits the note
    assert premigrate.prepare(path, "web") is None
    conn = sqlite3.connect(path)
    try:
        items = conn.execute("SELECT key FROM review_items").fetchall()
        last = json.loads(conn.execute("SELECT value FROM app_state WHERE key = ?",
                                       (upgrade_notes.STATE_KEY,)).fetchone()[0])
    finally:
        conn.close()
    assert items == [("upgrade-note:n1",)]
    assert last["from"] == "0.49.0" and last["to"] == release.__version__


def test_a_kill_before_the_marker_leaves_the_database_as_it_was(home):
    tmp, path = home
    make(path, "0.49.0")
    before = fingerprint(path)
    kill_partway(path, "before-marker")
    assert fingerprint(path) == before
    assert not os.path.exists(premigrate.marker_path(path))
    assert premigrate.prepare(path, "web") is None
    assert fingerprint(premigrate.newest(str(tmp / "backups"))) == before
    assert release.assess(path).kind == "same"


# Every stage a kill can hit, in order, and what it leaves (#715)
STAGES = ("mid-backup", "before-marker", "mid-marker", "marker-written", "mid-migration",
          "mid-write", "before-record", "after-commit", "marker-gone")


def _start_twice(path):
    """Two services that start at once, as after `docker compose up -d`."""
    ctx = multiprocessing.get_context("fork")
    out, go = ctx.Queue(), ctx.Event()

    def start():
        go.wait(30)
        out.put(premigrate.prepare(path, "p"))
    procs = [ctx.Process(target=start) for _ in range(2)]
    for p in procs:
        p.start()
    go.set()
    codes = [out.get(timeout=60) for _ in procs]
    for p in procs:
        p.join(30)
    return codes


def _date(path, seconds):
    """Move the files' times, as if the kill was then."""
    for name in (path, path + "-journal", premigrate.marker_path(path)):
        if os.path.exists(name):
            at = os.stat(name).st_mtime + seconds
            os.utime(name, (at, at))


def _bulk(path):
    """Enough rows that a write to the database can stop partway."""
    with db.connect(path) as conn:
        conn.execute("CREATE TABLE bulk (n INTEGER, x TEXT)")
        conn.executemany("INSERT INTO bulk VALUES (?, ?)", ((n, "x" * 500) for n in range(2000)))


def _intact(path):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT value FROM app_state WHERE key = 'marker'"
                            ).fetchone() == ("kept",)
        assert conn.execute("SELECT count(*), sum(n), min(x) FROM bulk").fetchone() == (
            2000, 1999000, "x" * 500)
        assert "half_done" not in {r[1] for r in conn.execute("PRAGMA table_info(devices)")}
    assert release.assess(path).kind == "same"
    assert not os.path.exists(premigrate.marker_path(path))


@pytest.mark.parametrize("recovery", [None, "recovery-rolled-back", "mid-restore", "recovering"])
@pytest.mark.parametrize("where", STAGES)
def test_a_kill_at_any_stage_ends_with_intact_data(home, where, recovery):
    """The kill, perhaps a second one while the next start recovers, an hour,
    a write to the half-migrated database, and then two starts at once."""
    tmp, path = home
    make(path, "0.49.0")
    _bulk(path)
    before = fingerprint(path)
    kill_partway(path, where)
    marked = where in ("marker-written", "mid-migration", "mid-write", "before-record")
    assert os.path.exists(premigrate.marker_path(path)) == (marked or where == "after-commit")
    assert (os.path.getsize(path + "-journal") > 0 if where == "mid-write" else True)
    _date(path, -3600)
    if recovery and marked:
        kill_partway(path, recovery)
        assert os.path.exists(premigrate.marker_path(path))
        _date(path, -3600)
    if marked:      # a later write, as by a service that was still running
        with contextlib.closing(sqlite3.connect(path)) as conn:
            conn.execute("UPDATE app_state SET value = 'half' WHERE key = 'marker'")
            conn.commit()
    assert _start_twice(path) == [None, None]
    _intact(path)
    taken = backups(tmp)        # a kill before the marker costs a second backup, no more
    assert len(taken) == (2 if where in ("before-marker", "mid-marker") else 1)
    assert all(fingerprint(b) == before for b in taken)


def test_a_marker_from_an_earlier_release_with_a_heartbeat_restores_too(home):
    """0.50.0 and earlier wrote `"beat"` and compared the file times."""
    tmp, path = home
    make(path, "0.49.0")
    _bulk(path)
    kill_partway(path)
    marker = premigrate.marker_path(path)
    info = json.load(open(marker))
    assert "beat" not in info       # those releases would take our own writes for another's
    json.dump({**info, "beat": True}, open(marker, "w"))
    _date(path, -3600)
    with db.connect(path) as conn:
        db.set_state(conn, "last_poll", json.dumps({"ts": time.time() + 86400, "lines": [],
                                                    "complete": True}))
    assert premigrate.prepare(path, "web") is None
    _intact(path)


def test_a_failed_migration_restores_under_an_open_connection(home, monkeypatch):
    tmp, path = home
    make(path, "0.49.0")
    before = fingerprint(path)
    inode = os.stat(path).st_ino
    other = sqlite3.connect(path)       # an older release's service, still running
    try:
        assert other.execute("SELECT value FROM app_state WHERE key = 'marker'").fetchone()
        monkeypatch.setattr(db, "_drop_replaced_indexes",
                            lambda conn: (_ for _ in ()).throw(sqlite3.OperationalError("boom")))
        assert premigrate.prepare(path, "web") == 1
        assert os.stat(path).st_ino == inode            # the same file, not a swapped one
        assert other.execute("SELECT value FROM app_state WHERE key = 'marker'"
                             ).fetchone() == ("kept",)
        other.execute("UPDATE app_state SET value = 'kept' WHERE key = 'marker'")
        other.commit()                                  # its writes land in the restored file
    finally:
        other.close()
    assert fingerprint(path) == before


def test_a_database_sqlite_cannot_open_is_replaced_as_a_file(home):
    tmp, path = home
    make(path, "0.49.0")
    b = str(tmp / "b.db")
    db.backup(path, b)
    open(path, "wb").write(b"not a database" * 100)
    open(path + "-journal", "wb").write(b"stale")
    premigrate.restore(b, path)
    assert fingerprint(path) == fingerprint(b)
    assert os.stat(path).st_mode & 0o777 == 0o600 and not os.path.exists(path + "-journal")


def test_a_failure_loop_while_something_writes_keeps_few_backups(home, monkeypatch):
    tmp, path = home
    make(path, "0.49.0")
    d = tmp / "backups"
    d.mkdir()
    other = [d / f"pre-upgrade-0.48.{n}-to-0.49.0-2026010{n + 1}T000000Z.db" for n in range(3)]
    for f in other:
        f.write_bytes(b"x")
    monkeypatch.setattr(db, "_drop_replaced_indexes",
                        lambda conn: (_ for _ in ()).throw(sqlite3.OperationalError("boom")))
    for n in range(6):
        with db.connect(path) as conn:
            conn.execute("UPDATE app_state SET value = ? WHERE key = 'marker'", (f"w{n}",))
        assert premigrate.prepare(path, "web") == 1
    mine = [b for b in backups(tmp) if os.path.basename(b).startswith("pre-upgrade-0.49.0-to-")]
    assert len(mine) == premigrate.KEEP and all(f.exists() for f in other)
    assert "w5" in fingerprint(mine[0])


def test_newest_prefers_the_backup_of_the_recorded_release():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        for name in ("pre-upgrade-0.49.0-to-0.50.0-20261201T000000Z.db",
                     "pre-upgrade-0.50.0-to-0.51.0-19700102T000000Z.db"):    # a wrong clock
            open(os.path.join(d, name), "wb").close()
        assert premigrate.newest(d).endswith("20261201T000000Z.db")
        assert premigrate.newest(d, "0.51.0").endswith("19700102T000000Z.db")
        assert premigrate.newest(d, "0.59.0").endswith("20261201T000000Z.db")


def test_a_dry_run_settings_import_neither_backs_up_nor_migrates(home, tmp_path):
    tmp, path = home
    make(path, "0.49.0")
    f = tmp / "settings.toml"
    f.write_text("")
    cli.cmd_settings_import(argparse.Namespace(path=str(f), dry_run=True))
    assert backups(tmp) == [] and release.assess(path).kind == "upgrade"


# --- patchbay restore (#328) ---------------------------------------------

_HOLDER = """
import sys, time
from patchbay import premigrate
assert premigrate.hold(sys.argv[1], "web") is None
print("held", flush=True)
time.sleep(60)
"""


def _hold_in_subprocess(path):
    import subprocess
    import sys
    proc = subprocess.Popen([sys.executable, "-c", _HOLDER, path],
                            stdout=subprocess.PIPE, text=True,
                            env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    assert proc.stdout.readline().strip() == "held"
    return proc


def test_restore_pre_upgrade_puts_the_backup_back(home, capsys):
    tmp, path = home
    make(path, "0.49.0")
    before = fingerprint(path)
    assert premigrate.prepare(path, "web") is None      # takes the backup, migrates
    for s in ("-wal", "-shm", "-journal"):
        open(path + s, "wb").write(b"stale")
    open(premigrate.marker_path(path), "w").write("{}")
    os.chmod(path, 0o644)
    capsys.readouterr()
    assert premigrate.run_restore(path, None, True) == 0
    assert fingerprint(path) == before
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert not any(os.path.exists(path + s) for s in ("-wal", "-shm", "-journal"))
    assert not os.path.exists(premigrate.marker_path(path))
    out = capsys.readouterr().out
    assert "0.49.0" in out and "restored" in out
    assert len(backups(tmp)) == 1                       # the backup stays


def test_restore_a_file(home):
    tmp, path = home
    make(path, "0.49.0")
    b = str(tmp / "mine.db")
    db.backup(path, b)
    with db.connect(path) as conn:
        conn.execute("UPDATE app_state SET value = 'changed' WHERE key = 'marker'")
    assert premigrate.run_restore(path, b, False) == 0
    assert fingerprint(path) == fingerprint(b)


def test_restore_without_a_pre_upgrade_backup_fails_clearly(home, capsys):
    tmp, path = home
    make(path, "0.49.0")
    before = fingerprint(path)
    assert premigrate.run_restore(path, None, True) == 1
    assert "no pre-upgrade backup" in capsys.readouterr().err
    assert fingerprint(path) == before


@pytest.mark.parametrize("file, pre", [(None, False), ("x.db", True)])
def test_restore_needs_exactly_one_of_file_and_pre_upgrade(home, file, pre):
    tmp, path = home
    make(path, "0.49.0")
    assert premigrate.run_restore(path, file, pre) == 1


def test_restore_refuses_what_is_not_a_patchbay_database(home, capsys):
    tmp, path = home
    make(path, "0.49.0")
    before = fingerprint(path)
    other = str(tmp / "other.db")
    conn = sqlite3.connect(other)
    conn.execute("CREATE TABLE t (x)")
    conn.commit()
    conn.close()
    text = str(tmp / "text.db")
    open(text, "w").write("not a database " * 100)
    broken = str(tmp / "broken.db")
    db.backup(path, broken)
    with open(broken, "r+b") as f:
        f.seek(4096)
        f.write(os.urandom(4096))
    for bad in (other, text, broken, str(tmp / "missing.db")):
        assert premigrate.run_restore(path, bad, False) == 1, bad
    assert fingerprint(path) == before
    assert not os.path.exists(path + "-wal")


@pytest.mark.parametrize("stack_file, stop", [
    (None, "docker compose stop patchbay patchbay-poller"),   # the earlier compose files
    ("1", "docker compose stop patchbay poller")])            # the stack file (#337)
def test_restore_refuses_while_a_service_holds_the_database(home, capsys, clean_env,
                                                             stack_file, stop):
    if stack_file:
        clean_env.setenv("PATCHBAY_STACK", stack_file)
    tmp, path = home
    make(path, "0.49.0")
    b = str(tmp / "mine.db")
    db.backup(path, b)
    with db.connect(path) as conn:
        conn.execute("UPDATE app_state SET value = 'changed' WHERE key = 'marker'")
    changed = fingerprint(path)
    proc = _hold_in_subprocess(path)
    try:
        assert premigrate.run_restore(path, b, False) == 1
        err = capsys.readouterr().err
        assert stop in err
        assert fingerprint(path) == changed
    finally:
        proc.kill()
        proc.wait()
    assert premigrate.run_restore(path, b, False) == 0  # the lock went with the process


def test_a_service_start_waits_out_a_running_restore(home, capsys):
    tmp, path = home
    make(path, "0.49.0")
    fd = os.open(os.path.join(tmp, premigrate.IN_USE_NAME), os.O_RDWR | os.O_CREAT)
    assert premigrate._try_lock(fd)
    try:
        assert premigrate.hold(path, "web", wait=0.5) == 1
    finally:
        os.close(fd)
    assert premigrate.hold(path, "web") is None
    premigrate._HELD.clear()


def test_restore_runs_on_a_database_the_release_refuses(home, capsys):
    tmp, path = home
    make(path, "0.49.0")
    b = str(tmp / "mine.db")
    db.backup(path, b)
    with db.connect(path) as conn:
        db.set_state(conn, release.STATE_KEY, "99.0.0")
    assert premigrate.prepare(path, "web") == 1         # refused
    assert premigrate.run_restore(path, b, False) == 0
    assert release.assess(path).recorded == "0.49.0"


def test_restore_replaces_a_database_sqlite_cannot_open(home):
    tmp, path = home
    make(path, "0.49.0")
    b = backup_of(path, tmp, **OLD)
    open(path, "wb").write(b"garbage" * 1000)
    open(path + "-wal", "wb").write(b"stale")
    assert premigrate.run_restore(path, b, False, with_backup_signin=True) == 0
    assert fingerprint(path) == fingerprint(b)
    assert not os.path.exists(path + "-wal")


def test_the_restore_command_leaves_the_key_file_alone(home, monkeypatch, clean_env):
    tmp, path = home
    make(path, "0.49.0")
    b = str(tmp / "mine.db")
    db.backup(path, b)
    key = tmp / "patchbay.key"
    key.write_bytes(b"k" * 44)
    monkeypatch.setenv("PATCHBAY_DB", path)
    assert cli.main(["restore", b]) == 0
    assert key.read_bytes() == b"k" * 44


def test_restore_into_a_wal_database_keeps_the_restored_pages(home):
    tmp, path = home
    make(path, "0.49.0")
    b = str(tmp / "mine.db")
    db.backup(path, b)
    want = fingerprint(b)
    # the target is in WAL mode, with writes still in its -wal, and a reader
    # (another connection) alive across the restore
    live = sqlite3.connect(path)
    live.execute("PRAGMA journal_mode = WAL")
    live.execute("PRAGMA wal_autocheckpoint = 0")
    live.execute("UPDATE app_state SET value = 'changed' WHERE key = 'marker'")
    live.commit()
    assert os.path.getsize(path + "-wal") > 0
    live.close()
    assert premigrate.run_restore(path, b, False) == 0
    assert fingerprint(path) == want
    assert not os.path.exists(path + "-wal")
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    conn.close()


def test_restore_keeps_the_wal_when_a_process_still_has_the_database_open(home, capsys):
    tmp, path = home
    make(path, "0.49.0")
    b = str(tmp / "mine.db")
    db.backup(path, b)
    live = sqlite3.connect(path)    # no in-use lock: like an older release
    live.execute("PRAGMA journal_mode = WAL")
    live.execute("PRAGMA wal_autocheckpoint = 0")
    live.execute("UPDATE app_state SET value = 'changed' WHERE key = 'marker'")
    live.commit()
    reader = sqlite3.connect(path)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM app_state").fetchone()
    try:
        assert premigrate.run_restore(path, b, False) == 1
        assert "still has it open" in capsys.readouterr().err
        assert os.path.exists(path + "-wal")
        assert sqlite3.connect(path).execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        reader.close()
        live.close()


def test_restore_never_removes_the_wal_of_a_process_the_lock_does_not_see(home, capsys):
    # an older release's service, idle with the WAL database open: a
    # checkpoint succeeds under it, but its -wal and -shm must stay
    tmp, path = home
    make(path, "0.49.0")
    b = str(tmp / "mine.db")
    db.backup(path, b)
    idle = sqlite3.connect(path)
    idle.execute("PRAGMA journal_mode = WAL")
    idle.execute("SELECT count(*) FROM app_state").fetchone()
    try:
        assert premigrate.run_restore(path, b, False) == 1
        err = capsys.readouterr().err
        assert "is restored, but another process still has it open" in err
        assert "don't run it again" in err
        assert os.path.exists(path + "-wal")
        idle.execute("UPDATE app_state SET value = 'later' WHERE key = 'marker'")
        idle.commit()
        other = sqlite3.connect(path)
        assert other.execute("SELECT value FROM app_state WHERE key = 'marker'"
                             ).fetchone() == ("later",)
        other.close()
    finally:
        idle.close()
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    conn.close()


def test_a_backup_that_fails_to_copy_never_swaps_the_database(home, monkeypatch):
    tmp, path = home
    make(path, "0.49.0")
    b = str(tmp / "mine.db")
    db.backup(path, b)
    open(path + "-journal", "wb").close()
    inode = os.stat(path).st_ino

    def fail(backup_path, db_path):
        raise sqlite3.OperationalError("unable to open database file")
    monkeypatch.setattr(premigrate, "_restore_live", fail)
    with pytest.raises(OSError, match="can't copy"):
        premigrate.restore(b, path)
    assert os.stat(path).st_ino == inode and os.path.exists(path + "-journal")


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes any file")
def test_restore_replaces_a_database_this_process_cannot_write(home):
    tmp, path = home
    make(path, "0.49.0")
    b = str(tmp / "mine.db")
    db.backup(path, b)
    with db.connect(path) as conn:
        conn.execute("UPDATE app_state SET value = 'changed' WHERE key = 'marker'")
    os.chmod(path, 0o400)
    assert premigrate.run_restore(path, b, False) == 0
    assert fingerprint(path) == fingerprint(b)
    assert os.stat(path).st_mode & 0o777 == 0o600


def test_restore_swaps_the_target_of_a_symlinked_database(home):
    tmp, path = home
    real = str(tmp / "real.db")
    make(real, "0.49.0")
    b = backup_of(real, tmp, **OLD)
    os.symlink(real, path)
    open(real, "wb").write(b"garbage" * 1000)
    assert premigrate.run_restore(path, b, False, with_backup_signin=True) == 0
    assert os.path.islink(path) and fingerprint(real) == fingerprint(b)


def _old_backup(tmp, frm, to, stamp):
    """A pre-upgrade backup as an earlier upgrade took it."""
    d = tmp / "backups"
    d.mkdir(exist_ok=True)
    p = str(d / f"pre-upgrade-{frm}-to-{to}-{stamp}.db")
    make(p, frm)
    return p


def test_restore_pre_upgrade_twice_does_not_go_back_a_second_upgrade(home, capsys):
    tmp, path = home
    older = _old_backup(tmp, "0.49.0", "0.49.1", "20200101T000000Z")
    make(path, "0.49.1")
    assert premigrate.prepare(path, "web") is None      # 0.49.1 -> running
    newer = premigrate.newest(str(tmp / "backups"))
    assert newer != older
    assert premigrate.run_restore(path, None, True) == 0
    assert release.assess(path).recorded == "0.49.1"
    once = fingerprint(path)
    capsys.readouterr()
    assert premigrate.run_restore(path, None, True) == 0     # again: nothing
    out = capsys.readouterr().out
    assert "Nothing was changed" in out and older in out
    assert fingerprint(path) == once
    # once the database has changed, the next run goes back one more
    with db.connect(path) as conn:
        conn.execute("UPDATE app_state SET value = 'used' WHERE key = 'marker'")
    assert premigrate.run_restore(path, None, True) == 0
    assert release.assess(path).recorded == "0.49.0"


def test_restoring_a_file_drops_an_earlier_restores_note(home):
    tmp, path = home
    make(path, "0.49.0")
    assert premigrate.prepare(path, "web") is None
    assert premigrate.run_restore(path, None, True) == 0
    assert os.path.exists(path + premigrate.RESTORED_SUFFIX)
    b = str(tmp / "mine.db")
    db.backup(path, b)
    assert premigrate.run_restore(path, b, False) == 0
    assert not os.path.exists(path + premigrate.RESTORED_SUFFIX)


@pytest.mark.parametrize("pre_upgrade", [True, False])
def test_a_restore_forgets_what_the_backup_says_about_the_engines(home, pre_upgrade):
    """As on the setup page (#694, #715). The wizard's place stays only when it
    goes back one upgrade of the same install."""
    from patchbay import wizard
    tmp, path = home
    make(path, "0.49.0")
    with db.connect(path) as conn:
        for key in db.ENGINE_STATE:
            db.set_state(conn, key, '{"sw1": {"why": "refused"}}')
        wizard.mark_new(conn)
        db.save_raw(conn, source="librenms", endpoint="devices", payload=[])
        fetched = conn.execute("SELECT MAX(fetched_at) FROM raw_payloads").fetchone()[0]
    file = None
    if pre_upgrade:
        assert premigrate.prepare(path, "web") is None
    else:
        file = str(tmp / "mine.db")
        db.backup(path, file)
    assert premigrate.run_restore(path, file, pre_upgrade) == 0
    with contextlib.closing(sqlite3.connect(path)) as conn:
        state = {k for k, in conn.execute("SELECT key FROM app_state")}
    assert not set(db.ENGINE_STATE) & state
    assert (wizard.KEY in state) == pre_upgrade
    with db.connect(path) as conn:
        assert db.before_restore(conn, fetched)
    # the step comes before the digest: a second run still knows the first one
    assert (premigrate._restored(path) is not None) == pre_upgrade


def test_a_one_off_poll_waits_out_a_running_restore(home, monkeypatch, capsys):
    tmp, path = home
    make(path, release.__version__)
    monkeypatch.setenv("PATCHBAY_DB", path)
    real = premigrate.hold
    monkeypatch.setattr(premigrate, "hold", lambda p, w: real(p, w, wait=0.3))
    fd = os.open(os.path.join(tmp, premigrate.IN_USE_NAME), os.O_RDWR | os.O_CREAT)
    try:
        assert premigrate._try_lock(fd)
        assert cli.main(["poll"]) == 1
        assert "`patchbay restore` has held the database" in capsys.readouterr().err
    finally:
        os.close(fd)
        premigrate._HELD.clear()


# A long backup or migration doesn't make the waiting start give up (#372)

def _hold_in_thread(directory, release_it, held, **kw):
    import threading

    def run():
        with premigrate._locked(directory, "holder", 5.0, **kw):
            held.set()
            release_it.wait(30)
    t = threading.Thread(target=run)
    t.start()
    assert held.wait(10)
    return t


def test_a_start_waits_past_the_old_limit_while_the_holder_beats(home, monkeypatch, capsys):
    import threading
    tmp, path = home
    monkeypatch.setattr(premigrate, "BEAT", 0.1)
    monkeypatch.setattr(premigrate, "WAIT_LOG", 0.5)
    release_it, held = threading.Event(), threading.Event()
    t = _hold_in_thread(str(tmp), release_it, held)
    threading.Timer(3.0, release_it.set).start()
    began = time.monotonic()
    with premigrate._locked(str(tmp), "waiter", 1.0):   # the old LOCK_WAIT, in miniature
        waited = time.monotonic() - began
    t.join(10)
    assert waited >= 2.5
    err = capsys.readouterr().err
    assert err.count("[wait]  waiter") >= 3 and "waited" in err


def test_a_holder_that_stops_beating_ends_the_wait(home, monkeypatch):
    import threading
    tmp, path = home
    monkeypatch.setattr(premigrate, "BEAT", 1000.0)     # alive, but no sign of it
    release_it, held = threading.Event(), threading.Event()
    t = _hold_in_thread(str(tmp), release_it, held)
    try:
        began = time.monotonic()
        with pytest.raises(premigrate.LockTimeout, match="no sign of progress"):
            with premigrate._locked(str(tmp), "waiter", 0.6):
                pass
        assert time.monotonic() - began < 5
    finally:
        release_it.set()
        t.join(10)


def test_a_holder_that_beats_forever_still_ends_the_wait(home, monkeypatch):
    import threading
    tmp, path = home
    monkeypatch.setattr(premigrate, "BEAT", 0.1)
    release_it, held = threading.Event(), threading.Event()
    t = _hold_in_thread(str(tmp), release_it, held)
    try:
        with pytest.raises(premigrate.LockTimeout, match="migration lock"):
            with premigrate._locked(str(tmp), "waiter", 1.0, ceiling=1.5):
                pass
    finally:
        release_it.set()
        t.join(10)


def test_a_service_waits_out_a_slow_backup_and_migration(home, monkeypatch, capsys):
    import threading
    tmp, path = home
    make(path, "0.49.0")
    monkeypatch.setattr(premigrate, "BEAT", 0.1)
    inside, results = threading.Event(), {}
    real = db._drop_replaced_indexes

    def slow(conn):
        inside.set()
        time.sleep(3.0)                 # longer than the waiter's limit without a beat
        real(conn)
    monkeypatch.setattr(db, "_drop_replaced_indexes", slow)
    t = threading.Thread(target=lambda: results.update(first=premigrate.prepare(path, "web")))
    t.start()
    assert inside.wait(10)
    results["second"] = premigrate.prepare(path, "poller", wait=1.0)
    t.join(30)
    assert results == {"first": None, "second": None}
    assert len(backups(tmp)) == 1 and release.assess(path).kind == "same"
    assert "[wait]  poller" in capsys.readouterr().err


# --- the sign-in state across a restore (#382) -------------------------------

def put_state(path, **rows):
    conn = sqlite3.connect(path)
    for key in ("password_hash", "password_set", "setup_code_hash",
                "mcp_token_hash", "mcp_token_created"):
        conn.execute("DELETE FROM app_state WHERE key = ?", (key,))
    conn.executemany("INSERT INTO app_state (key, value) VALUES (?, ?)", rows.items())
    conn.commit()
    conn.close()


def get_state(path):
    conn = sqlite3.connect(path)
    try:
        return dict(conn.execute(
            "SELECT key, value FROM app_state WHERE key IN ('password_hash', "
            "'password_set', 'setup_code_hash', 'mcp_token_hash', 'mcp_token_created')"))
    finally:
        conn.close()


def backup_of(path, tmp, **rows):
    put_state(path, **rows)
    b = str(tmp / "mine.db")
    db.backup(path, b)
    return b


LIVE = {"password_hash": "live-hash", "password_set": "2.0",
        "mcp_token_hash": "live-mcp", "mcp_token_created": "3.0"}
OLD = {"password_hash": "old-hash", "password_set": "1.0",
       "mcp_token_hash": "old-mcp", "mcp_token_created": "1.5"}


def test_restore_keeps_the_live_password_and_mcp_token(home, capsys):
    tmp, path = home
    make(path, "0.49.0")
    b = backup_of(path, tmp, **OLD)
    put_state(path, **LIVE)
    with db.connect(path) as conn:
        conn.execute("UPDATE app_state SET value = 'changed' WHERE key = 'marker'")
    assert premigrate.run_restore(path, b, False) == 0
    assert get_state(path) == LIVE
    with db.connect(path) as conn:      # the rest of the database is the backup's
        assert conn.execute("SELECT value FROM app_state WHERE key = 'marker'"
                            ).fetchone()[0] == "kept"
    out = capsys.readouterr().out
    assert "kept the live password" in out and "kept the live MCP token" in out
    assert "--with-backup-signin" in out


def test_restore_with_backup_signin_takes_the_backups(home, capsys):
    tmp, path = home
    make(path, "0.49.0")
    b = backup_of(path, tmp, **OLD)
    put_state(path, **LIVE)
    assert premigrate.run_restore(path, b, False, with_backup_signin=True) == 0
    assert get_state(path) == OLD
    assert "took the backup's" in capsys.readouterr().out


TOKEN = {"mcp_token_hash": "old-mcp", "mcp_token_created": "1.5"}
LIVE_PASSWORD = {"password_hash": "live-hash", "password_set": "2.0"}
STACK = {"PATCHBAY_STACK": "2"}
SETUP = {"setup_code_hash": ""}


def asks(path):
    """The sign-in that the restored database gives an install whose env file
    says nothing: `password`, `setup`, or `off`."""
    access.forget()
    env = access.derive({"PATCHBAY_DB": path}, {})
    access.forget()
    return "setup" if access.SETUP_FLAG in env else env.get("PATCHBAY_AUTH", "off")


@pytest.mark.parametrize("backup, live, left, sign_in, says", [
    # the backup has no password: the live password or setup mode stays, and
    # the MCP token is the backup's, or none
    (TOKEN, LIVE, {**LIVE_PASSWORD, **TOKEN}, "password", "kept the live password"),
    ({}, LIVE, LIVE_PASSWORD, "password", "kept the live password"),
    (TOKEN, {"setup_code_hash": "live-code"}, {"setup_code_hash": "live-code", **TOKEN},
     "setup", "kept the live setup mode"),
    ({}, SETUP, SETUP, "setup", "/setup"),
    # a backup taken in setup mode has no password either
    ({"setup_code_hash": "old-code"}, LIVE, LIVE_PASSWORD, "password", "kept the live password"),
    ({"setup_code_hash": "old-code"}, SETUP, SETUP, "setup", "kept the live setup mode"),
    ({"setup_code_hash": "old-code"}, {}, {"setup_code_hash": "old-code"}, "setup",
     "kept the backup's setup mode"),
    # neither has one: an install that runs without sign-in stays as it is
    (TOKEN, {}, TOKEN, "off", "sign-in stays as it was"),
    # an empty hash is no password
    ({"password_hash": ""}, LIVE, LIVE_PASSWORD, "password", "kept the live password"),
])
def test_backup_signin_without_a_password_keeps_the_live_sign_in(
        home, clean_env, capsys, backup, live, left, sign_in, says):
    tmp, path = home
    clean_env.setenv("PATCHBAY_STACK", "2")     # as in the stack: nothing to do with a live database
    make(path, "0.49.0")
    b = backup_of(path, tmp, **backup)
    put_state(path, **live)
    assert premigrate.run_restore(path, b, False, with_backup_signin=True) == 0
    assert get_state(path) == left and asks(path) == sign_in
    out = capsys.readouterr().out
    assert "the backup has no password" in out and says in out
    assert ("took the backup's MCP token" if "mcp_token_hash" in backup
            else "the backup has no MCP token") in out
    assert not os.path.exists(path + premigrate.STAGING_SUFFIX)


@pytest.mark.parametrize("flag", [True, False])
@pytest.mark.parametrize("env, sign_in", [
    (STACK, "setup"),                               # as a first start of the stack
    ({}, "off"),                                    # any other install starts without it
    ({**STACK, "PATCHBAY_AUTH": "none"}, "off"),    # the env file sets the mode
    ({**STACK, "PATCHBAY_AUTH": "oidc"}, "off"),
    ({**STACK, "PATCHBAY_PASSWORD": "from-env-file"}, "setup"),    # unused while it is set
    ({"container": "podman"}, "setup"),     # the Podman guide's `podman run`: no PATCHBAY_STACK
    ({"container": "podman", "PATCHBAY_AUTH": "none"}, "off"),
])
def test_restore_without_a_password_or_a_live_database_does_as_a_first_start(
        home, clean_env, capsys, flag, env, sign_in):
    tmp, path = home
    make(path, "0.49.0")
    b = backup_of(path, tmp, **TOKEN)
    os.remove(path)
    for k, v in env.items():
        clean_env.setenv(k, v)
    assert premigrate.run_restore(path, b, False, with_backup_signin=flag) == 0
    assert asks(path) == sign_in
    assert get_state(path) == (TOKEN | SETUP if sign_in == "setup" else TOKEN)
    assert ("/setup" in capsys.readouterr().out) == (sign_in == "setup")


@pytest.mark.parametrize("env, sign_in", [
    ({}, "setup"), (STACK, "setup"), ({"PATCHBAY_AUTH": "none"}, "off")])
def test_backup_signin_without_a_password_over_an_unreadable_database_asks_for_one(
        home, clean_env, capsys, env, sign_in):
    """It may have held a password."""
    tmp, path = home
    make(path, "0.49.0")
    b = backup_of(path, tmp, **TOKEN)
    with open(path, "wb") as f:
        f.write(b"not a database" * 100)
    for k, v in env.items():
        clean_env.setenv(k, v)
    assert premigrate.run_restore(path, b, False) == 1
    assert "If the backup has no password, the next start asks for a new one at /setup" \
        in capsys.readouterr().err
    assert premigrate.run_restore(path, b, False, with_backup_signin=True) == 0
    assert asks(path) == sign_in
    assert "can't be read" in capsys.readouterr().out


def test_backup_signin_without_a_password_refuses_a_locked_live_database(home, capsys):
    tmp, path = home
    make(path, "0.49.0")
    b = backup_of(path, tmp)
    put_state(path, **LIVE)
    holder = sqlite3.connect(path)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        with mock.patch.object(sqlite3, "connect", _short):
            with pytest.raises(premigrate.Unchanged, match="in use"):
                premigrate.restore(b, path, keep_signin=True, prefer_backup=True)
    finally:
        holder.rollback()
        holder.close()
    assert get_state(path) == LIVE


def test_pre_upgrade_with_backup_signin_keeps_a_password_set_since(home):
    """The database is then not its backup, so no upgrade may reuse that."""
    tmp, path = home
    make(path, "0.49.0")
    put_state(path)
    assert premigrate.prepare(path, "web") is None      # the backup has no password
    put_state(path, **LIVE)
    assert premigrate.run_restore(path, None, True, with_backup_signin=True) == 0
    assert get_state(path) == LIVE_PASSWORD and asks(path) == "password"
    assert premigrate._restored(path) is not None       # the run-twice guard stays
    assert premigrate._restored(path, reuse=True) is None


@pytest.mark.parametrize("flag, backup_has_password, env", [
    (False, True, {}), (False, False, {}), (True, False, {}),
    # the env file sets the sign-in: nothing in the database but the cutoffs
    (False, False, {"PATCHBAY_AUTH": "password", "PATCHBAY_PASSWORD": "from-env-file"}),
    (True, False, {"PATCHBAY_AUTH": "password", "PATCHBAY_PASSWORD": "from-env-file"}),
])
@pytest.mark.parametrize("ended_by", ["sign out everywhere", "a shorter lifetime"])
def test_a_restore_that_keeps_the_live_sign_in_keeps_ended_sessions_ended(
        home, clean_env, ended_by, flag, backup_has_password, env):
    from fastapi.testclient import TestClient
    from patchbay import auth, web
    from patchbay.config import load_settings
    tmp, path = home
    for k, v in env.items():
        clean_env.setenv(k, v)
    make(path, release.__version__)
    password = {} if env else {"password_hash": auth.hash_password("a fine password")}
    put_state(path, **password)
    access.forget()

    def signed_in(cookie):
        access.forget()
        c = TestClient(web.app, follow_redirects=False)
        c.cookies.set(auth.SESSION_COOKIE, cookie)
        return c.get("/vlans").status_code == 200

    with mock.patch.object(auth.time, "time", lambda t=time.time() - 86400: t):
        old = auth.session_token(load_settings(), "operator")   # issued a day ago
    assert signed_in(old)
    b = backup_of(path, tmp, **(password if backup_has_password else {}))
    put_state(path, **password)
    with db.connect(path) as conn:
        if ended_by == "sign out everywhere":
            access.sign_out_everywhere(conn, "operator")
        else:
            access.set_session_hours(conn, "operator", 12)
    assert not signed_in(old)
    assert premigrate.run_restore(path, b, False, with_backup_signin=flag) == 0
    assert not signed_in(old)
    access.forget()
    assert signed_in(auth.session_token(load_settings(), "operator"))   # a new one works


def test_a_restore_that_kept_only_the_session_cutoffs_is_not_reused_as_a_backup(home):
    tmp, path = home
    make(path, "0.49.0")
    put_state(path, **LIVE)
    assert premigrate.prepare(path, "web") is None
    with db.connect(path) as conn:
        access.sign_out_everywhere(conn, "operator")
        generation = access.read(conn).session_generation
    assert premigrate.run_restore(path, None, True) == 0
    with db.connect(path) as conn:
        assert access.read(conn).session_generation == generation
    assert premigrate._restored(path) is not None       # the run-twice guard stays
    assert premigrate._restored(path, reuse=True) is None


def test_a_restore_takes_no_session_cutoff_from_the_backup_with_the_live_password(home):
    tmp, path = home
    make(path, "0.49.0")
    put_state(path, **LIVE)
    with db.connect(path) as conn:
        access.sign_out_everywhere(conn, "operator")
    b = str(tmp / "mine.db")
    db.backup(path, b)
    with db.connect(path) as conn:
        conn.execute("DELETE FROM app_state WHERE key = ?", (access.GENERATION_KEY,))
    assert premigrate.run_restore(path, b, False) == 0
    with db.connect(path) as conn:
        assert access.read(conn).session_generation == ""


def test_restore_keeps_a_live_install_in_setup_mode(home):
    tmp, path = home
    make(path, "0.49.0")
    b = backup_of(path, tmp, **OLD)
    put_state(path, setup_code_hash="live-code")
    assert premigrate.run_restore(path, b, False) == 0
    assert get_state(path) == {"setup_code_hash": "live-code"}  # no password, no token


def test_restore_keeps_a_live_password_over_a_backup_in_setup_mode(home):
    tmp, path = home
    make(path, "0.49.0")
    b = backup_of(path, tmp, setup_code_hash="")
    put_state(path, **LIVE)
    assert premigrate.run_restore(path, b, False) == 0
    assert get_state(path) == LIVE


def test_restore_from_a_backup_without_the_keys(home):
    tmp, path = home
    make(path, "0.49.0")
    b = backup_of(path, tmp)
    put_state(path, **LIVE)
    assert premigrate.run_restore(path, b, False) == 0
    assert get_state(path) == LIVE


def test_restore_with_no_live_database_takes_the_backups(home, capsys):
    tmp, path = home
    make(path, "0.49.0")
    b = backup_of(path, tmp, **OLD)
    os.remove(path)
    assert premigrate.run_restore(path, b, False) == 0
    assert get_state(path) == OLD
    assert "backup's" in capsys.readouterr().out


def test_restore_over_an_unreadable_database_stops_without_the_flag(home, capsys):
    """Its sign-in state may be newer than the backup's: taking the backup's
    unasked could bring back a password or an MCP token that was replaced."""
    tmp, path = home
    make(path, "0.49.0")
    b = backup_of(path, tmp, **OLD)
    garbage = b"not a database" * 100
    with open(path, "wb") as f:
        f.write(garbage)
    open(premigrate.marker_path(path), "w").write("{}")
    assert premigrate.run_restore(path, b, False) == 1
    err = capsys.readouterr().err
    assert "can't be read" in err and "--with-backup-signin" in err
    assert "Nothing was changed" in err and "may already be replaced" not in err
    assert open(path, "rb").read() == garbage
    assert os.path.exists(premigrate.marker_path(path))
    assert not os.path.exists(path + premigrate.STAGING_SUFFIX)
    assert premigrate.run_restore(path, b, False, with_backup_signin=True) == 0
    assert get_state(path) == OLD


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes any file")
def test_restore_over_a_database_it_cannot_write_still_keeps_the_live_password(home):
    tmp, path = home
    make(path, "0.49.0")
    b = backup_of(path, tmp, **OLD)
    put_state(path, **LIVE)
    os.chmod(path, 0o400)       # readable, so its state is known; swapped as a file
    assert premigrate.run_restore(path, b, False) == 0
    assert get_state(path) == LIVE
    assert os.stat(path).st_mode & 0o777 == 0o600


def test_restore_over_a_live_database_with_no_sign_in_state_takes_the_backups_password(home):
    tmp, path = home
    make(path, "0.49.0")
    b = backup_of(path, tmp, **OLD)
    put_state(path)     # no password, no setup row, no token
    assert premigrate.run_restore(path, b, False) == 0
    assert get_state(path) == {"password_hash": "old-hash", "password_set": "1.0"}


def test_restore_never_shows_the_backups_password_to_a_reader(home):
    """The carry is part of the copy: the one copy into the database already
    holds the live password, never the backup's."""
    tmp, path = home
    make(path, "0.49.0")
    b = backup_of(path, tmp, **OLD)
    put_state(path, **LIVE)
    seen = []
    staged = []

    class Spy(sqlite3.Connection):
        def backup(self, target, *a, **k):
            name = target.execute("PRAGMA database_list").fetchall()[0][2]
            if name == os.path.realpath(path):
                seen.append(dict(self.execute(
                    "SELECT key, value FROM app_state WHERE key = 'password_hash'")))
            elif name.endswith(premigrate.STAGING_SUFFIX):
                staged.append(os.stat(name).st_mode & 0o777)
            return super().backup(target, *a, **k)

    orig = sqlite3.connect

    def connect(target, *a, **k):
        k.setdefault("factory", Spy)
        return orig(target, *a, **k)
    with mock.patch.object(premigrate.sqlite3, "connect", connect):
        done = premigrate.restore(b, path, keep_signin=True)
    assert seen == [{"password_hash": "live-hash"}]     # what the file got to copy
    assert staged == [0o600]                            # the staged copy is private
    assert get_state(path) == LIVE and done.signin_differs
    assert not any(os.path.exists(path + premigrate.STAGING_SUFFIX + s)
                   for s in ("", "-journal", "-wal", "-shm"))


def test_a_restore_cut_off_while_staging_leaves_the_database_and_is_cleaned_up(home, monkeypatch):
    tmp, path = home
    make(path, "0.49.0")
    b = backup_of(path, tmp, **OLD)
    put_state(path, **LIVE)
    before = fingerprint(path)
    staging = path + premigrate.STAGING_SUFFIX
    open(staging, "wb").write(b"left by a kill")       # an earlier run, cut off
    real = premigrate._carry
    monkeypatch.setattr(premigrate, "_carry",
                        lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("full")))
    with pytest.raises(premigrate.Unchanged):
        premigrate.restore(b, path, keep_signin=True)
    assert fingerprint(path) == before and not os.path.exists(staging)
    monkeypatch.setattr(premigrate, "_carry", real)
    open(staging, "wb").write(b"left by a kill")
    premigrate.restore(b, path, keep_signin=True)
    assert get_state(path) == LIVE and not os.path.exists(staging)


def test_restore_into_a_wal_database_with_the_live_state(home):
    tmp, path = home
    make(path, "0.49.0")
    b = backup_of(path, tmp, **OLD)
    conn = sqlite3.connect(b)
    conn.execute("PRAGMA journal_mode = WAL")       # a backup of a WAL database
    conn.close()
    put_state(path, **LIVE)
    live = sqlite3.connect(path)
    live.execute("PRAGMA journal_mode = WAL")
    live.execute("PRAGMA wal_autocheckpoint = 0")
    live.execute("UPDATE app_state SET value = 'changed' WHERE key = 'marker'")
    live.commit()
    live.close()
    assert premigrate.run_restore(path, b, False) == 0
    assert get_state(path) == LIVE
    with db.connect(path) as conn:
        assert conn.execute("SELECT value FROM app_state WHERE key = 'marker'"
                            ).fetchone()[0] == "kept"
    assert not any(os.path.exists(path + premigrate.STAGING_SUFFIX + s)
                   for s in ("", "-journal", "-wal", "-shm"))


def test_the_restore_command_has_the_flag(home, clean_env, monkeypatch):
    tmp, path = home
    make(path, "0.49.0")
    b = backup_of(path, tmp, **OLD)
    put_state(path, **LIVE)
    monkeypatch.setenv("PATCHBAY_DB", path)
    assert cli.main(["restore", b, "--with-backup-signin"]) == 0
    assert get_state(path) == OLD


def test_a_restore_that_kept_the_live_password_is_not_reused_as_a_backup(home, monkeypatch):
    """The database is then not the backup: reusing it as the next upgrade's
    backup would bring the old password back when that migration fails."""
    tmp, path = home
    make(path, "0.49.0")
    put_state(path, **OLD)
    assert premigrate.prepare(path, "web") is None      # backs up with OLD
    put_state(path, **LIVE)
    assert premigrate.run_restore(path, None, True) == 0
    assert get_state(path) == LIVE
    assert premigrate._restored(path) is not None       # the run-twice guard stays
    assert premigrate._restored(path, reuse=True) is None
    monkeypatch.setattr(db, "_drop_replaced_indexes",
                        lambda conn: (_ for _ in ()).throw(sqlite3.OperationalError("boom")))
    assert premigrate.prepare(path, "web") == 1         # the upgrade again, and it fails
    assert get_state(path) == LIVE                      # restored from a fresh backup
    assert len(backups(tmp)) == 2


def test_a_kept_restore_of_this_releases_backup_keeps_the_older_guard(home, monkeypatch):
    """A release before #382 reads only `sha256`: it keeps its run-twice
    guard, and can't reuse the backup, which a later release took."""
    tmp, path = home
    monkeypatch.setattr(release, "__version__", "0.50.0")
    make(path, "0.49.0")
    put_state(path, **OLD)
    assert premigrate.prepare(path, "web") is None
    put_state(path, **LIVE)
    assert premigrate.run_restore(path, None, True) == 0
    with open(premigrate._restored_path(path), encoding="utf-8") as f:
        note = json.load(f)
    assert note["signin_kept"] is True and "sha256" in note
    assert premigrate._restored(path, reuse=True) is None


def test_a_kept_restore_of_an_older_releases_backup_hides_its_digest_from_it(home, capsys):
    """That older release took the backup and would reuse it on `sha256`."""
    tmp, path = home
    older = _old_backup(tmp, "0.49.0", "0.49.1", "20200101T000000Z")
    put_state(older, **OLD)
    make(path, "0.49.1")
    put_state(path, **LIVE)
    assert premigrate.run_restore(path, older, False) == 0
    with open(premigrate._restored_path(path), encoding="utf-8") as f:
        note = json.load(f)
    assert "sha256" not in note and note["signin_kept"] is True
    assert premigrate._restored(path) == older          # this release's guard sees it
    assert premigrate._restored(path, reuse=True) is None


def test_a_build_that_still_reports_the_last_blind_release_hides_the_digest(home, monkeypatch):
    """Before a release commit, the code reports the release before it. When
    that one's reuse ignored "signin_kept", it would take a backup that it took
    itself. That release was 0.35.0; here, 0.50.0 stands in for it, because a
    database from before the floor (#441) never gets this far."""
    tmp, path = home
    monkeypatch.setattr(release, "__version__", "0.50.0")
    monkeypatch.setattr(premigrate, "LAST_BLIND", (0, 50, 0))
    make(path, "0.49.0")
    put_state(path, **OLD)
    assert premigrate.prepare(path, "web") is None      # pre-upgrade-0.49.0-to-0.50.0
    put_state(path, **LIVE)
    assert premigrate.run_restore(path, None, True) == 0
    with open(premigrate._restored_path(path), encoding="utf-8") as f:
        note = json.load(f)
    assert "sha256" not in note and note["signin_kept"] is True


def test_restore_refuses_its_own_leftover_staging_copy(home, capsys):
    tmp, path = home
    make(path, "0.49.0")
    staging = path + premigrate.STAGING_SUFFIX
    db.backup(path, staging)
    before = fingerprint(path)
    assert premigrate.run_restore(path, staging, False) == 1
    assert "left behind" in capsys.readouterr().err
    assert os.path.getsize(staging) > 0 and fingerprint(path) == before


def test_a_staging_copy_that_fails_never_opens_the_live_database(home, monkeypatch):
    """Opening it may roll back a hot journal, which the next start's
    foreign-write check would take for a write."""
    tmp, path = home
    make(path, "0.49.0")
    b = backup_of(path, tmp, **OLD)
    monkeypatch.setattr(premigrate, "_live_signin", lambda p: pytest.fail("opened"))
    real = sqlite3.connect

    def connect(target, *a, **k):
        if str(target).endswith(premigrate.STAGING_SUFFIX):
            raise sqlite3.OperationalError("database or disk is full")
        return real(target, *a, **k)
    monkeypatch.setattr(premigrate.sqlite3, "connect", connect)
    with pytest.raises(premigrate.Unchanged, match="disk is full"):
        premigrate.restore(b, path, keep_signin=True)
    assert not os.path.exists(path + premigrate.STAGING_SUFFIX)


def test_a_service_start_removes_a_leftover_staging_copy(home):
    tmp, path = home
    make(path, "0.49.0")
    staging = path + premigrate.STAGING_SUFFIX
    for s in ("", "-journal"):
        open(staging + s, "wb").write(b"left by a kill")
    try:
        assert premigrate.hold(path, "web") is None
    finally:
        fd = premigrate._HELD.pop(str(tmp), None)
        if fd is not None:
            os.close(fd)
    assert not os.path.exists(staging) and not os.path.exists(staging + "-journal")


def test_a_restore_that_took_the_backups_state_is_still_reused(home):
    tmp, path = home
    make(path, "0.49.0")
    put_state(path, **OLD)
    assert premigrate.prepare(path, "web") is None
    put_state(path, **LIVE)
    assert premigrate.run_restore(path, None, True, with_backup_signin=True) == 0
    assert premigrate._restored(path, reuse=True) is not None


def test_a_restore_whose_live_state_matches_the_backup_is_still_reused(home):
    tmp, path = home
    make(path, "0.49.0")
    put_state(path, **LIVE)
    assert premigrate.prepare(path, "web") is None
    assert premigrate.run_restore(path, None, True) == 0
    assert get_state(path) == LIVE
    assert premigrate._restored(path, reuse=True) is not None


def test_restore_refuses_a_locked_live_database_instead_of_taking_the_backups_state(home):
    tmp, path = home
    make(path, "0.49.0")
    b = backup_of(path, tmp, **OLD)
    put_state(path, **LIVE)
    holder = sqlite3.connect(path)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        with mock.patch.object(sqlite3, "connect", _short):
            with pytest.raises(premigrate.Unchanged, match="in use"):
                premigrate.restore(b, path, keep_signin=True)
    finally:
        holder.rollback()
        holder.close()
    assert get_state(path) == LIVE


_real_connect = sqlite3.connect


def _short(p, *a, **k):
    k["timeout"] = 0.1
    return _real_connect(p, *a, **k)


# --- a crafted backup (#360 follow-up) ---------------------------------------------------

def _crafted(path):
    """A backup whose view and trigger call a function with side effects."""
    make(path, "0.49.0")
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE VIEW sneaky AS SELECT boom() AS x;
        CREATE TRIGGER sneaky_t AFTER UPDATE ON app_state BEGIN SELECT boom(); END;
        CREATE TRIGGER sneaky_i AFTER INSERT ON app_state BEGIN SELECT boom(); END;
        CREATE TRIGGER sneaky_d AFTER DELETE ON app_state BEGIN SELECT boom(); END;
    """)
    conn.commit()
    conn.close()


@pytest.fixture()
def boom(monkeypatch):
    """Every connection patchbay opens knows a `boom()` function; a call to it
    from a view or trigger of a distrusted schema is refused, not run."""
    calls = []
    real = sqlite3.connect

    def connect(*a, **kw):
        conn = real(*a, **kw)
        conn.create_function("boom", 0, lambda: calls.append(1))
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    return calls


def test_a_crafted_backup_cannot_call_functions_from_its_triggers_or_views(home, boom):
    from patchbay import setup_restore
    tmp, live = home
    make(live, "0.49.0")
    backup = str(tmp / "crafted.db")
    _crafted(backup)
    boom.clear()
    assert premigrate.not_a_database(backup) is None        # integrity and table checks
    assert release.assess(backup).kind != "refused"
    setup_restore._check_key(backup, None)
    # editing app_state fires the triggers: refused as unsafe, never run
    with pytest.raises(sqlite3.OperationalError, match="unsafe use of boom"):
        setup_restore._stage(backup, "owner", "code")
    with pytest.raises(premigrate.Unchanged):
        premigrate.restore(backup, live, keep_signin=True)
    premigrate.restore(backup, live)    # the page copy alone fires nothing
    assert boom == []


def test_a_restored_database_with_a_function_trigger_is_inert_through_db_connect(home, boom):
    tmp, live = home
    make(live, "0.49.0")
    backup = str(tmp / "crafted.db")
    _crafted(backup)
    premigrate.restore(backup, live)
    boom.clear()
    with pytest.raises(sqlite3.OperationalError, match="unsafe use of boom"):
        with db.connect(live) as conn:
            conn.execute("UPDATE app_state SET value = 'x' WHERE key = 'marker'")
    assert boom == []


# --- a database from before the floor (#441) ------------------------------------

def bytes_of(path):
    with open(path, "rb") as f:
        return f.read()


def names(tmp):
    return sorted(p.name for p in tmp.iterdir())


@pytest.mark.parametrize("recorded", ["0.48.9", "0.12.0", None])
def test_a_database_from_before_the_floor_is_refused_untouched(home, capsys, recorded):
    tmp, path = home
    make(path, recorded)
    before = bytes_of(path)
    for create in (True, False):
        assert premigrate.prepare(path, "web", create=create) == 1
    err = capsys.readouterr().err
    assert "[fail] web: the database " in err and "Install patchbay 0.49.x first" in err
    assert (recorded or "no record") in err and "let it poll once" in err
    assert err.count("\n") == 2                          # one line for each start
    assert bytes_of(path) == before and names(tmp) == ["test.db"]     # no lock, no backup


@pytest.mark.parametrize("env, says", [
    ({"PATCHBAY_STACK": "2"}, ["PATCHBAY_VERSION=0.49 in the .env file", "`docker compose up -d`"]),
    ({"PATCHBAY_STACK": "2", "container": "podman"},
     ["Image=ghcr.io/dsmorgan/patchbay:0.49", "systemctl --user restart patchbay"]),
    ({}, ["the image tag 0.49"]),
])
def test_the_refusal_says_how_to_run_the_earlier_release_here(home, capsys, clean_env, env, says):
    tmp, path = home
    for k, v in env.items():
        clean_env.setenv(k, v)
    make(path, "0.48.0")
    assert premigrate.prepare(path, "web") == 1
    err = capsys.readouterr().err
    assert all(s in err for s in says), err
    b = str(tmp / "my backup.db")
    os.rename(path, b)
    make(path, release.__version__)
    assert premigrate.run_restore(path, b, False, True) == 1
    err = capsys.readouterr().err
    assert all(s in err for s in says), err
    assert f"patchbay restore --with-backup-signin '{b}'" in err


def test_a_refusal_leaves_a_cut_off_migration_for_the_earlier_release(home, capsys):
    """0.4x was cut off while it migrated, then this release starts: the
    marker's backup is as old as the database, so nothing is put back."""
    tmp, path = home
    make(path, "0.47.0")
    backup = _old_backup(tmp, "0.47.0", "0.48.0", "20260101T000000Z")
    with open(premigrate.marker_path(path), "w", encoding="utf-8") as f:
        json.dump({"backup": os.path.basename(backup), "to": "0.48.0", "at": time.time()}, f)
    before, marker = bytes_of(path), bytes_of(premigrate.marker_path(path))
    assert premigrate.prepare(path, "poller") == 1
    assert "0.47.0" in capsys.readouterr().err
    assert bytes_of(path) == before and bytes_of(premigrate.marker_path(path)) == marker


@pytest.mark.parametrize("damage", ["record", "file"])
def test_a_cut_off_migration_never_restores_a_backup_from_before_the_floor(home, capsys, damage):
    """The database can't say what it is, but the marker's backup can."""
    tmp, path = home
    make(path, "garbage")
    if damage == "file":
        with open(path, "wb") as f:
            f.write(b"not a database" * 100)
    backup = _old_backup(tmp, "0.47.0", "0.48.0", "20260101T000000Z")
    with open(premigrate.marker_path(path), "w", encoding="utf-8") as f:
        json.dump({"backup": os.path.basename(backup), "to": "0.48.0", "at": time.time()}, f)
    before = bytes_of(path)
    assert premigrate.prepare(path, "web") == 1
    err = capsys.readouterr().err
    assert "puts that backup back" in err and "0.49.x" in err and backup in err
    assert bytes_of(path) == before and os.path.exists(premigrate.marker_path(path))


@pytest.mark.parametrize("recorded", ["0.48.0", None])
def test_restore_refuses_a_backup_from_before_the_floor(home, capsys, recorded):
    tmp, path = home
    make(path, release.__version__)
    mine = str(tmp / "mine.db")
    make(mine, recorded)
    older = _old_backup(tmp, recorded, ".".join(map(str, release.parse(release.__version__))),
                        "20260101T000000Z")
    before, backup = bytes_of(path), bytes_of(older)
    for file, pre in ((mine, False), (None, True)):
        assert premigrate.run_restore(path, file, pre) == 1
        err = capsys.readouterr().err
        assert "Nothing was changed" in err and "with patchbay 0.49.x" in err
        assert f"patchbay restore {file or older}" in err
    assert bytes_of(path) == before and bytes_of(older) == backup
    assert not os.path.exists(path + premigrate.RESTORED_SUFFIX)


def test_a_backup_from_the_floor_restores_over_a_database_from_before_it(home):
    tmp, path = home
    make(path, "0.40.0")
    b = str(tmp / "b.db")
    make(b, "0.49.0")
    assert premigrate.run_restore(path, b, False) == 0
    assert release.assess(path).is_upgrade


def test_a_first_start_cut_off_before_its_record_starts_again(home, clean_env, monkeypatch):
    """The tables are there and no record: new, never "too old". On a stack
    it still starts in setup mode."""
    from patchbay import access
    tmp, path = home
    clean_env.setenv("PATCHBAY_STACK", "2")

    def killed(conn, *a):
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr(release, "record", killed)
        with pytest.raises(KeyboardInterrupt):
            premigrate.prepare(path, "web")
    with db.connect(path) as conn:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'devices'").fetchone()
        assert release.recorded_release(conn) is None
    assert release.assess(path).kind == "new"
    assert premigrate.prepare(path, "web") is None
    assert release.assess(path).kind == "same" and backups(tmp) == []
    with db.connect(path) as conn:
        assert access.read(conn).setup


@pytest.mark.parametrize("damaged", ["garbage", "0." + "9" * 5000 + ".0"])
def test_a_damaged_record_is_backed_up_before_the_start(home, capsys, damaged):
    tmp, path = home
    make(path, damaged)
    before = fingerprint(path)
    assert premigrate.prepare(path, "web") is None
    [b] = backups(tmp)
    assert os.path.basename(b).startswith("pre-upgrade-unrecorded-to-")
    assert fingerprint(b) == before                     # taken before db.init wrote the record
    err = capsys.readouterr().err
    assert "from an unknown release to" in err and damaged not in err
    assert release.parse(release.assess(path).recorded) == release.parse(release.__version__)
    assert not os.path.exists(premigrate.marker_path(path))
    with db.connect(path) as conn:
        [item] = [i for i in review.active(conn) if "record was damaged" in i["title"]]
    assert "pre-upgrade-unrecorded-to-" in item["body"]
    assert premigrate.prepare(path, "poller") is None and backups(tmp) == [b]   # once


@pytest.mark.parametrize("missing", ["backup", "marker"])
def test_a_damaged_record_starts_even_without_its_backup(home, capsys, monkeypatch, missing):
    tmp, path = home
    make(path, "garbage")

    def full(*a, **k):
        raise OSError("no space left")
    monkeypatch.setattr(*((db, "backup") if missing == "backup" else
                          (premigrate, "_write_marker")), full)
    assert premigrate.prepare(path, "web") is None
    err = capsys.readouterr().err
    assert "[warn] web: the database's release record is damaged" in err and "no space left" in err
    assert "Starting without that backup" in err and "[fail]" not in err
    assert not release.assess(path).damaged             # repaired under the lock


def _without(path, table, column):
    with db.connect(path) as conn:
        conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")


@pytest.mark.parametrize("env, stop", [
    ({"PATCHBAY_STACK": "3"}, "docker compose stop"),
    ({"container": "podman", "PATCHBAY_STACK": "3"}, "systemctl --user stop"),
    ({}, "stop the web service")])
@pytest.mark.parametrize("recorded", ["0.49.0", "garbage", release.__version__])
def test_an_incomplete_database_is_refused_with_the_backup_that_works(
        home, capsys, monkeypatch, recorded, env, stop):
    """Whatever it records (#441), and the command that the message gives works."""
    tmp, path = home
    for key in ("container", "PATCHBAY_STACK"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    good = _old_backup(tmp, "0.49.0", "0.49.1", "20260101T000000Z")
    make(path, recorded)
    _without(path, "alerts", "receivers")
    worse = str(tmp / "backups" / "patchbay-20260201T000000Z.db")
    db.backup(path, worse)                              # newer, but it lacks the column too
    before = bytes_of(path)
    assert premigrate.prepare(path, "web") == premigrate.prepare(path, "poller") == 1
    err = capsys.readouterr().err
    assert "alerts.receivers" in err and "Nothing was changed" in err and stop in err
    assert f"patchbay restore {good}`" in err and worse not in err
    assert bytes_of(path) == before and backups(tmp) == [good]      # no copy of the damage
    assert not os.path.exists(premigrate.marker_path(path))
    assert premigrate.run_restore(path, good, False) == 0
    assert premigrate.prepare(path, "web") is None
    assert release.assess(path).kind == "same"
    os.remove(good)
    for b in backups(tmp):
        os.remove(b)
    _without(path, "alerts", "receivers")               # with no backup to name
    capsys.readouterr()
    assert premigrate.prepare(path, "web") == 1
    err = capsys.readouterr().err
    assert err.endswith("Restore a backup from before the damage.\n")


@pytest.mark.parametrize("recorded", ["0.49.0", "garbage", release.__version__])
def test_an_incomplete_backup_never_replaces_the_database(home, capsys, recorded):
    tmp, path = home
    make(path, release.__version__)
    bad = str(tmp / "bad.db")
    make(bad, recorded)
    _without(bad, "devices", "serial")
    before = bytes_of(path)
    assert premigrate.run_restore(path, bad, False) == 1
    err = capsys.readouterr().err
    assert f"{bad}: the database is damaged" in err and "devices.serial" in err
    assert "Nothing was changed" in err and bytes_of(path) == before


def test_a_cut_off_migration_never_puts_back_an_incomplete_backup(home, capsys):
    """One that 0.51.x took, which could still add the columns."""
    tmp, path = home
    make(path, "0.49.0")
    bad = _old_backup(tmp, "0.49.0", "0.51.0", "20260201T000000Z")
    _without(bad, "devices", "serial")
    good = _old_backup(tmp, "0.49.0", "0.49.1", "20260101T000000Z")
    premigrate._write_marker(path, bad, release.Start("upgrade", "0.51.0", "0.49.0"))
    before = bytes_of(path)
    assert premigrate.prepare(path, "web") == 1
    err = capsys.readouterr().err
    assert f"{bad}: the database is damaged" in err and bytes_of(path) == before
    assert premigrate.run_restore(path, good, False) == 0
    assert premigrate.prepare(path, "web") is None


def test_a_start_with_a_damaged_record_waits_for_a_peer(home, capsys):
    tmp, path = home
    make(path, "garbage")
    before = bytes_of(path)
    with premigrate._locked(str(tmp), "peer", 1.0) as beat:
        beat.stop()                                     # alive, but says nothing
        assert premigrate.prepare(path, "web", wait=0.3) == 1
    assert "held the migration lock" in capsys.readouterr().err and bytes_of(path) == before


def test_a_failed_start_with_a_damaged_record_puts_the_backup_back_and_reuses_it(home, monkeypatch):
    tmp, path = home
    make(path, "garbage")
    before = fingerprint(path)
    with monkeypatch.context() as m:
        m.setattr(db, "_drop_replaced_indexes",
                  lambda conn: (_ for _ in ()).throw(sqlite3.OperationalError("boom")))
        assert premigrate.prepare(path, "web") == premigrate.prepare(path, "web") == 1
    assert fingerprint(path) == before and len(backups(tmp)) == 1
    assert premigrate.prepare(path, "web") is None and len(backups(tmp)) == 1


def test_restore_pre_upgrade_says_when_the_backup_had_a_damaged_record(home, capsys):
    """With no backup of the upgrade to this release, the `unrecorded` one
    goes back, and the command names the one before it."""
    tmp, path = home
    upgrade = _old_backup(tmp, "0.49.0", "0.49.1", "20260101T000000Z")
    make(path, "garbage")
    assert premigrate.prepare(path, "web") is None
    newest = backups(tmp)[0]
    assert newest != upgrade
    capsys.readouterr()
    assert premigrate.run_restore(path, None, True) == 0
    out = capsys.readouterr().out
    assert f"restored {path} from {newest}" in out and "with a damaged release record" in out
    assert f"`patchbay restore {upgrade}`" in out and "release unrecorded" not in out
    assert "passed over" not in out
    assert premigrate.prepare(path, "web") is None      # and it starts
    assert premigrate.run_restore(path, upgrade, False) == 0
    assert "as release 0.49.0 left it" in capsys.readouterr().out
    assert release.assess(path).recorded == "0.49.0"


@pytest.mark.parametrize("live", ["repaired", "damaged", "gone"])
def test_restore_pre_upgrade_prefers_the_upgrades_backup_to_an_unrecorded_one(home, capsys, live):
    tmp, path = home
    now = premigrate._label(release.__version__)
    older = _old_backup(tmp, "0.49.0", "0.49.1", "20250101T000000Z")
    upgrade = _old_backup(tmp, "0.49.1", now, "20260101T000000Z")
    make(path, "garbage")
    assert premigrate.prepare(path, "web") is None
    unrecorded = backups(tmp)[0]
    assert unrecorded not in (older, upgrade)
    if live == "gone":
        os.remove(path)
    elif live == "damaged":
        with db.connect(path) as conn:
            db.set_state(conn, release.STATE_KEY, "garbage")
    capsys.readouterr()
    assert premigrate.run_restore(path, None, True, live == "gone") == 0
    out = capsys.readouterr().out
    assert f"restored {path} from {upgrade}" in out and "as release 0.49.1 left it" in out
    assert f"passed over the newer {unrecorded}" in out
    assert f"`patchbay restore {unrecorded}`" in out
    assert premigrate.run_restore(path, unrecorded, False) == 0     # the printed command
    assert "with a damaged release record" in capsys.readouterr().out


def test_a_new_backup_sorts_after_an_unrecorded_one_with_a_later_time(home):
    tmp, path = home
    now = premigrate._label(release.__version__)
    _old_backup(tmp, "0.49.1", now, "20260101T000000Z")
    ahead = _old_backup(tmp, "unrecorded", now, "20990101T000000Z")     # the clock was wrong
    make(path, "0.49.1")
    assert premigrate.prepare(path, "web") is None
    assert backups(tmp)[1] == ahead and "-20990101T000001Z" in backups(tmp)[0]


def test_unrecorded_backups_and_the_upgrades_never_push_each_other_out(home):
    tmp, path = home
    real = [_old_backup(tmp, f"0.49.{n}", "0.49.9", f"2026010{n + 1}T000000Z") for n in range(3)]
    make(path, "garbage")
    for _ in range(5):                                  # damaged again and again
        with db.connect(path) as conn:
            db.set_state(conn, release.STATE_KEY, "garbage")
        assert premigrate.prepare(path, "web") is None
    left = backups(tmp)
    mine = [b for b in left if "-unrecorded-to-" in b]
    assert len(mine) == premigrate.KEEP_UNRECORDED == 2 and set(real) < set(left)
    with db.connect(path) as conn:
        db.set_state(conn, release.STATE_KEY, "0.49.9")
    assert premigrate.prepare(path, "web") is None      # an upgrade: its own kind goes
    left = backups(tmp)
    assert set(mine) < set(left) and len(left) == premigrate.KEEP + 2 and real[0] not in left


def test_the_warning_for_a_corrupt_database_gives_the_first_problem_only(home, capsys):
    tmp, path = home
    make(path, "garbage")
    with db.connect(path) as conn:
        conn.execute("CREATE TABLE filler (a TEXT)")
        conn.executemany("INSERT INTO filler VALUES (?)", [("x" * 900,)] * 200)
        conn.execute("DROP TABLE filler")
        conn.commit()
    with open(path, "r+b") as f:        # lose the list of free pages: "never used", each
        f.seek(32)
        f.write(bytes(8))
    with contextlib.closing(sqlite3.connect(path)) as conn:
        problems = conn.execute("PRAGMA quick_check").fetchone()[0].splitlines()
    assert len(problems) > 2 and problems[0].startswith("***")
    assert premigrate.prepare(path, "web") is None
    [line] = [x for x in capsys.readouterr().err.splitlines() if "[warn] web" in x]
    assert problems[1] in line and problems[2] not in line and "***" not in line
    assert "Starting without that backup" in line       # on one line, to its end


def test_a_command_that_makes_no_database_waits_for_a_peer_that_makes_one(home, capsys,
                                                                          monkeypatch):
    """`access` and `settings import` pass create=False. On a half-made
    database they wait for the lock; with no database they don't."""
    tmp, path = home
    with premigrate._locked(str(tmp), "peer", 1.0) as beat:
        beat.stop()
        assert premigrate.prepare(path, "access", create=False, wait=0.3) is None
        with monkeypatch.context() as m:                # the peer, before its record
            m.setattr(release, "record", lambda conn: None)
            with db.connect(path) as conn:
                db.init(conn)
        assert premigrate.prepare(path, "access", create=False, wait=0.3) == 1
    assert "held the migration lock" in capsys.readouterr().err
