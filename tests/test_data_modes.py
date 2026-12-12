"""#330: at start, patchbay sets owner-only modes on what it keeps in its
data directory, and leaves the off-host snapshot folder alone."""

from __future__ import annotations

import os
import stat

import pytest

from patchbay import cli, data_modes


def mode(p) -> int:
    return stat.S_IMODE(os.lstat(p).st_mode)


@pytest.fixture()
def data(tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    (d / "snapshots" / "2026").mkdir(parents=True)
    (d / "backups").mkdir()
    files = [d / "test.db", d / "test.db-wal", d / "test.db-shm", d / "test.key",
             d / "snapshots" / "2026" / "patchbay-a.html", d / "snapshots" / "patchbay-latest.html",
             d / "backups" / "b.db"]
    for f in files:
        f.write_text("x")
        f.chmod(0o644)
    for sub in (d / "snapshots" / "2026", d / "snapshots", d / "backups", d):
        sub.chmod(0o755)
    return d, files


def tighten(d, **kw):
    return data_modes.tighten(str(d / "test.db"), str(d / "test.key"),
                              str(d / "snapshots"), kw.get("deliver"))


def test_old_modes_become_owner_only(data):
    d, files = data
    assert tighten(d) == []
    assert {mode(f) for f in files} == {0o600}
    assert {mode(p) for p in (d, d / "snapshots", d / "snapshots" / "2026", d / "backups")} == {0o700}


def test_running_twice_changes_nothing_more(data):
    d, files = data
    tighten(d)
    assert tighten(d) == []
    assert {mode(f) for f in files} == {0o600}


def test_other_files_in_the_data_directory_are_left_alone(data):
    d, _ = data
    (d / ".env").write_text("x")
    (d / ".env").chmod(0o644)
    tighten(d)
    assert mode(d / ".env") == 0o644


def test_the_off_host_folder_and_its_files_keep_their_modes(tmp_path, data):
    d, files = data
    deliver = d / "snapshots" / "share"
    deliver.mkdir()
    (deliver / "s.html").write_text("x")
    (deliver / "s.html").chmod(0o644)
    deliver.chmod(0o755)
    tighten(d, deliver=str(deliver))
    assert mode(deliver) == 0o755 and mode(deliver / "s.html") == 0o644
    assert mode(files[4]) == 0o600       # the rest of the snapshots still tighten


def test_a_folder_that_holds_the_off_host_one_keeps_its_mode(data):
    d, files = data
    deliver = d / "out"
    deliver.mkdir()
    deliver.chmod(0o755)
    tighten(d, deliver=str(deliver))
    assert mode(d) == 0o755 and mode(deliver) == 0o755
    assert mode(files[0]) == 0o600


def test_symlinks_are_not_followed(tmp_path, data):
    d, _ = data
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f").write_text("x")
    (outside / "f").chmod(0o644)
    outside.chmod(0o755)
    (d / "snapshots" / "link").symlink_to(outside)
    (d / "snapshots" / "flink").symlink_to(outside / "f")
    (d / "backups" / "b2.db").symlink_to(outside / "f")
    tighten(d)
    assert mode(outside) == 0o755 and mode(outside / "f") == 0o644


def test_a_mode_that_cannot_change_is_reported_not_raised(data, monkeypatch):
    d, files = data

    def refuse(path, m, **k):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(os, "chmod", refuse)
    failed = tighten(d)
    assert len(failed) == len(files) + 4 and failed[0][1] == "Operation not permitted"


def test_entries_of_another_owner_are_skipped(data, monkeypatch):
    d, files = data
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    assert tighten(d) == []
    assert {mode(f) for f in files} == {0o644}


def test_a_relative_database_path_touches_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "patchbay.db").write_text("x")
    (tmp_path / "patchbay.db").chmod(0o644)
    assert data_modes.tighten("patchbay.db", None, None, None) == []
    assert mode(tmp_path / "patchbay.db") == 0o644


def test_start_tightens_and_prints_one_line_for_failures(clean_env, data, capsys, monkeypatch):
    d, files = data
    clean_env.setenv("PATCHBAY_DB", str(d / "test.db"))
    cli._start_settings()
    assert mode(files[0]) == 0o600 and mode(d / "backups") == 0o700
    assert "couldn't set owner-only" not in capsys.readouterr().err
    for f in files:
        if f.exists():
            f.chmod(0o644)
    d.chmod(0o755)
    monkeypatch.setattr(os, "chmod", lambda *a, **k: (_ for _ in ()).throw(
        PermissionError(1, "Operation not permitted")))
    cli._start_settings()
    lines = [x for x in capsys.readouterr().err.splitlines() if "owner-only" in x]
    assert len(lines) == 1 and "more" in lines[0]


def test_a_sticky_shared_directory_keeps_its_mode(tmp_path):
    d = tmp_path / "shared"
    d.mkdir()
    (d / "test.db").write_text("x")
    (d / "test.db").chmod(0o644)
    d.chmod(0o1777)
    data_modes.tighten(str(d / "test.db"), None, None, None)
    assert mode(d) == 0o1777 and mode(d / "test.db") == 0o600


def test_a_snapshot_folder_outside_data_keeps_what_isnt_patchbays(tmp_path, data):
    d, _ = data
    share = tmp_path / "share"
    (share / "2026").mkdir(parents=True)
    (share / "mine.txt").write_text("x")
    (share / "patchbay-latest.html").write_text("x")
    (share / "2026" / "patchbay-1.html").write_text("x")
    for p in (share, share / "2026", share / "mine.txt", share / "patchbay-latest.html",
              share / "2026" / "patchbay-1.html"):
        p.chmod(0o755 if p.is_dir() else 0o644)
    data_modes.tighten(str(d / "test.db"), None, str(share), None)
    assert mode(share) == 0o755 and mode(share / "mine.txt") == 0o644
    assert mode(share / "patchbay-latest.html") == 0o600
    assert mode(share / "2026") == 0o700 and mode(share / "2026" / "patchbay-1.html") == 0o600
