"""Snapshots in one folder per year (#222): writing, delivery, retention
across folders, the one-time move on upgrade, and /snapshots."""

import os
import stat
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from patchbay import db as pdb
from patchbay import retention, snapshot
from patchbay.config import load_settings


def _local(y, mo, d, h=0, mi=0, s=0) -> float:
    """An epoch for a local wall-clock time: file names are written in local
    time, so the year boundary is the local one."""
    return time.mktime((y, mo, d, h, mi, s, 0, 0, -1))


def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


def _tree(d: Path) -> list[str]:
    """Every file under d, as paths relative to it."""
    return sorted(str(p.relative_to(d)) for p in d.rglob("*") if p.is_file())


@pytest.fixture()
def env(clean_env, tmp_path, monkeypatch):
    """A schema'd DB, a local and a delivery directory, and a generator that
    renders nothing: these tests are about where files go."""
    with pdb.connect(str(tmp_path / "test.db")) as c:
        pdb.init(c)
    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    clean_env.setenv("PATCHBAY_SNAPSHOT_DELIVER_DIR", str(tmp_path / "offsite"))
    monkeypatch.setattr(snapshot, "generate", lambda s: "<html>snap</html>")
    return tmp_path


def test_year_comes_from_the_name():
    assert retention.year_of("patchbay-20261231-235959.html") == "2026"
    assert retention.year_of("patchbay-20270101-000000-alert.html") == "2027"
    assert retention.year_of("patchbay-latest.html") is None
    assert retention.year_of("patchbay-20261399-000000.html") is None  # no such date
    assert retention.year_of(".patchbay-20261231-235959.html.x.part") is None
    assert retention.year_of("notes.txt") is None


def test_new_snapshot_lands_in_its_year_folder_in_both_directories(env):
    s = load_settings()
    path = snapshot.write_snapshot(s, stamp=_local(2026, 12, 6, 3, 30))
    for d in (env / "snaps", env / "offsite"):
        assert _tree(d) == ["2026/patchbay-20261206-033000.html", "patchbay-latest.html"]
    assert path == env / "snaps" / "2026" / "patchbay-20261206-033000.html"


def test_year_boundary_splits_folders(env):
    """31 December and 1 January, tiered and alert alike, in local time."""
    s = load_settings()
    snapshot.write_snapshot(s, stamp=_local(2026, 12, 31, 23, 59, 59))
    snapshot.write_snapshot(s, stamp=_local(2027, 1, 1, 0, 0, 0))
    snapshot.write_snapshot(s, alert_keep=0, stamp=_local(2026, 12, 31, 23, 59, 58))
    snapshot.write_snapshot(s, alert_keep=0, stamp=_local(2027, 1, 1, 0, 0, 1))
    for d in (env / "snaps", env / "offsite"):
        assert _tree(d) == [
            "2026/patchbay-20261231-235958-alert.html",
            "2026/patchbay-20261231-235959.html",
            "2027/patchbay-20270101-000000.html",
            "2027/patchbay-20270101-000001-alert.html",
            "patchbay-latest.html",
        ]


def test_year_folder_modes(env):
    """Local year folders are owner-only; delivered ones are readable by a
    sync client running as another user."""
    old = os.umask(0o077)       # as patchbay runs
    try:
        snapshot.write_snapshot(load_settings(), stamp=_local(2026, 6, 1))
    finally:
        os.umask(old)
    assert _mode(env / "snaps" / "2026") == 0o700
    assert _mode(env / "offsite" / "2026") == 0o755
    assert _mode(env / "offsite" / "2026" / "patchbay-20260601-000000.html") == 0o644
    # a umask that would open the local folder up doesn't
    old = os.umask(0o022)
    try:
        snapshot.write_snapshot(load_settings(), stamp=_local(2027, 6, 1))
    finally:
        os.umask(old)
    assert _mode(env / "snaps" / "2027") == 0o700


# -- the move on upgrade -----------------------------------------------------

FLAT = [
    "patchbay-20241231-235959.html",
    "patchbay-20250101-000000.html",
    "patchbay-20250601-000000-alert.html",
    "patchbay-20260101-000000.html",
]
LEFT_ALONE = [
    "patchbay-latest.html",
    ".patchbay-20260101-000000.html.abc123.part",   # another writer, mid-write
    "patchbay-20261399-000000.html",                # no such date
    "notes.txt",
]


def _flat(d: Path) -> None:
    d.mkdir(parents=True, exist_ok=True)
    for n in FLAT + LEFT_ALONE:
        (d / n).write_text(n)


def test_upgrade_moves_flat_snapshots_in_both_directories(env, clean_env):
    clean_env.setenv("PATCHBAY_SNAPSHOT_KEEP", "0")      # keep everything
    for d in (env / "snaps", env / "offsite"):
        _flat(d)
    # an mtime in another year than the name: the name decides
    os.utime(env / "snaps" / FLAT[0], (_local(2025, 3, 1),) * 2)
    path = snapshot.write_snapshot(load_settings(), stamp=_local(2026, 12, 6))
    for d in (env / "snaps", env / "offsite"):
        assert _tree(d) == sorted([
            "2024/patchbay-20241231-235959.html",
            "2025/patchbay-20250101-000000.html",
            "2025/patchbay-20250601-000000-alert.html",
            "2026/patchbay-20260101-000000.html",
            "2026/" + path.name,
            *LEFT_ALONE,
        ])
        # moved, not rewritten
        assert (d / "2025" / FLAT[1]).read_text() == FLAT[1]
    assert (env / "snaps" / "patchbay-latest.html").read_text() == "<html>snap</html>"


def test_upgrade_skips_a_file_whose_target_exists(env, clean_env):
    clean_env.setenv("PATCHBAY_SNAPSHOT_KEEP", "0")
    name = "patchbay-20250101-000000.html"
    for d in (env / "snaps", env / "offsite"):
        (d / "2025").mkdir(parents=True)
        (d / "2025" / name).write_text("already moved")
        (d / name).write_text("top level")
    snapshot.write_snapshot(load_settings(), stamp=_local(2026, 12, 6))
    for d in (env / "snaps", env / "offsite"):
        assert (d / "2025" / name).read_text() == "already moved"
        assert (d / name).read_text() == "top level"


def test_move_is_idempotent_and_tolerates_a_racing_writer(env, monkeypatch):
    d = env / "snaps"
    _flat(d)
    snapshot.move_into_year_folders(d)
    after = _tree(d)
    snapshot.move_into_year_folders(d)
    assert _tree(d) == after

    # the web process and the poller can both run the move: a file the
    # other moved first is gone by the time this one renames it
    (d / "patchbay-20230101-000000.html").write_text("x")
    real = os.rename

    def other_got_there_first(src, dst):
        real(src, dst)
        raise FileNotFoundError(2, "No such file or directory", str(src))

    monkeypatch.setattr(snapshot.os, "rename", other_got_there_first)
    snapshot.move_into_year_folders(d)
    assert (d / "2023" / "patchbay-20230101-000000.html").read_text() == "x"


def test_upgrade_keeps_the_same_files_as_flat_pruning(env, clean_env):
    """The move must not change what pruning keeps: the survivors in the
    year folders are exactly what the flat rule keeps from the same names."""
    spec = "2,2m,1y,first"
    clean_env.setenv("PATCHBAY_SNAPSHOT_KEEP", spec)
    names = [
        "patchbay-20231115-000000.html",    # the first ever
        "patchbay-20240301-000000.html",
        "patchbay-20250105-000000.html",
        "patchbay-20250310-000000.html",
        "patchbay-20261101-000000.html",
        "patchbay-20261120-000000.html",
        "patchbay-20261205-000000.html",
        "patchbay-20261205-120000.html",
    ]
    alerts = [f"patchbay-2025010{i}-000000-alert.html" for i in range(1, 5)]
    for d in (env / "snaps", env / "offsite"):
        d.mkdir()
        for n in names + alerts:
            (d / n).write_text(n)
    new = "patchbay-20261206-000000-alert.html"
    snapshot.write_snapshot(load_settings(), alert_keep=2, stamp=_local(2026, 12, 6))

    kept, _ = retention.classify(names, retention.parse_keep_spec(spec))
    want_alerts = set(alerts + [new]) - set(retention.alert_prunable(alerts + [new], 2))
    want = {f"{n[9:13]}/{n}" for n in set(kept) | want_alerts}
    for d in (env / "snaps", env / "offsite"):
        assert set(_tree(d)) == want | {"patchbay-latest.html"}
        # a year pruning emptied is gone; none is left behind empty
        assert sorted(p.name for p in d.iterdir() if p.is_dir()) == \
            sorted({w[:4] for w in want})


def test_retention_judges_every_year_folder_as_one_set(env, clean_env):
    clean_env.setenv("PATCHBAY_SNAPSHOT_KEEP", "1,first")
    clean_env.delenv("PATCHBAY_SNAPSHOT_DELIVER_DIR")
    d = env / "snaps"
    for rel in ("2024/patchbay-20240101-000000.html",      # first ever: kept
                "2024/patchbay-20240601-000000.html",
                "2025/patchbay-20250101-000000.html",
                "2025/patchbay-20251231-000000-alert.html",  # not the tiers'
                "2026/patchbay-20260101-000000.html"):
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_text(rel)
    path = snapshot.write_snapshot(load_settings(), stamp=_local(2026, 12, 6))
    assert _tree(d) == ["2024/patchbay-20240101-000000.html",
                        "2025/patchbay-20251231-000000-alert.html",
                        "2026/" + path.name, "patchbay-latest.html"]


def test_a_year_folder_pruned_away_mid_write_is_recreated(env, monkeypatch):
    """The other process's prune can remove a year folder it emptied between
    this writer creating it and writing into it."""
    clean_env_dir = env / "snaps"
    real = snapshot.tempfile.mkstemp
    calls = []

    def vanish_once(*a, **kw):
        if not calls and Path(kw["dir"]).name == "2026":
            calls.append(kw["dir"])
            os.rmdir(kw["dir"])
        return real(*a, **kw)

    monkeypatch.setattr(snapshot.tempfile, "mkstemp", vanish_once)
    path = snapshot.write_snapshot(load_settings(), stamp=_local(2026, 12, 6))
    assert calls and path.exists() and path.parent == clean_env_dir / "2026"


# -- /snapshots ---------------------------------------------------------------

@pytest.fixture()
def client(env):
    import patchbay.web as web
    return TestClient(web.app)


def test_snapshots_page_lists_and_serves_year_folders(env, client):
    d = env / "snaps"
    for rel in ("2025/patchbay-20251231-235959.html",
                "2026/patchbay-20260101-000000.html",
                "patchbay-20240101-000000.html"):      # not moved yet
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_text(rel)
    body = client.get("/snapshots").text
    for name in ("patchbay-20260101-000000.html", "patchbay-20251231-235959.html",
                 "patchbay-20240101-000000.html"):
        assert f'/snapshots/{name}"' in body
    assert body.index("patchbay-20260101") < body.index("patchbay-20251231")

    r = client.get("/snapshots/patchbay-20251231-235959.html")
    assert r.status_code == 200 and r.text == "2025/patchbay-20251231-235959.html"
    r = client.get("/snapshots/patchbay-20240101-000000.html")
    assert r.status_code == 200 and r.text == "patchbay-20240101-000000.html"
    # the year comes from the name, never from the URL
    assert client.get("/snapshots/2025%2Fpatchbay-20251231-235959.html").status_code == 404
    assert client.get("/snapshots/..%2F..%2Ftest.db").status_code == 404
    # a file in the wrong year's folder isn't the snapshot its name claims
    (d / "2026" / "patchbay-20250601-000000.html").write_text("misfiled")
    assert client.get("/snapshots/patchbay-20250601-000000.html").status_code == 404


def test_serve_refuses_a_year_folder_that_leads_elsewhere(env, client):
    d = env / "snaps"
    elsewhere = env / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "patchbay-20250101-000000.html").write_text("outside")
    d.mkdir()
    (d / "2025").symlink_to(elsewhere)
    assert client.get("/snapshots/patchbay-20250101-000000.html").status_code == 404


def test_delete_removes_both_copies_and_the_emptied_year_folder(env, client):
    name = "patchbay-20250101-000000.html"
    keep = "patchbay-20260101-000000.html"
    for d in (env / "snaps", env / "offsite"):
        for n in (name, keep):
            (d / n[9:13]).mkdir(parents=True, exist_ok=True)
            (d / n[9:13] / n).write_text(n)
    r = client.post(f"/snapshots/{name}/delete", follow_redirects=False)
    assert r.status_code == 303
    for d in (env / "snaps", env / "offsite"):
        assert _tree(d) == ["2026/" + keep]
        assert not (d / "2025").exists()
    assert client.post("/snapshots/2026%2F" + keep + "/delete",
                       follow_redirects=False).status_code == 404
    assert (env / "snaps" / "2026" / keep).exists()


def test_alert_sidecar_still_resolves_after_the_move(env, clean_env, client):
    from patchbay.alerting import Notification

    name = "patchbay-20251010-101010-alert.html"
    d = env / "snaps"
    d.mkdir()
    (d / name).write_text("alert")
    note = Notification(kind="raise", key="device:ap1", rule="device-down",
                        severity="crit", text="ap1 is down for the sidecar",
                        href="/device/ap1", raised_at=0.0, route=None)
    with pdb.connect(str(env / "test.db")) as c:
        snapshot._log_alert_snapshot(c, name, _local(2025, 10, 10, 10, 10, 10), [note])
    snapshot.write_snapshot(load_settings(), stamp=_local(2026, 12, 6))
    assert (d / "2025" / name).exists() and not (d / name).exists()
    body = client.get("/snapshots").text
    assert f'/snapshots/{name}"' in body
    assert "ap1 is down for the sidecar" in body
    assert client.get(f"/snapshots/{name}").text == "alert"


def test_ops_snapshot_reports_the_year_folder_file_when_delivery_fails(env, clean_env,
                                                                        client):
    blocked = env / "blocked"
    blocked.write_text("not a directory")
    clean_env.setenv("PATCHBAY_SNAPSHOT_DELIVER_DIR", str(blocked))
    r = client.post("/ops/snapshot")
    assert r.status_code == 200
    lines = r.json()["lines"]
    year = time.strftime("%Y")
    assert f"{env / 'snaps' / year}{os.sep}patchbay-" in lines[0]
    assert any("delivery failed" in x for x in lines)


# -- a year folder patchbay can't use, and the other process mid-move ---------

def _refuse(monkeypatch, func, needle):
    """os.<func> fails with EACCES for a path holding `needle`. Not a chmod:
    root, which CI containers may run as, ignores modes."""
    real = getattr(os, func)

    def guarded(path, *a, **kw):
        if needle in str(path):
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, *a, **kw)

    monkeypatch.setattr(os, func, guarded)


@pytest.mark.parametrize("where", ["snaps", "offsite"])
def test_an_old_file_that_cannot_move_does_not_stop_new_snapshots(
        env, clean_env, monkeypatch, caplog, where):
    clean_env.setenv("PATCHBAY_SNAPSHOT_KEEP", "0")
    stuck, fine = "patchbay-20240101-000000.html", "patchbay-20250101-000000.html"
    (env / where).mkdir()
    for n in (stuck, fine):
        (env / where / n).write_text(n)
    _refuse(monkeypatch, "rename", f"{where}/{stuck}")
    path = snapshot.write_snapshot(load_settings(), stamp=_local(2026, 12, 6))
    for d in (env / "snaps", env / "offsite"):
        assert (d / "2026" / path.name).exists()
        assert (d / "patchbay-latest.html").exists()
    assert (env / where / stuck).read_text() == stuck       # still there
    assert stuck in snapshot.snapshot_files(env / where)    # and still counted
    assert (env / where / "2025" / fine).exists()
    assert not (env / where / "2024").exists()              # no empty leftover
    assert stuck in caplog.text


def test_an_old_file_that_cannot_be_pruned_does_not_stop_delivery(
        env, clean_env, monkeypatch, caplog):
    clean_env.setenv("PATCHBAY_SNAPSHOT_KEEP", "1")
    stuck, doomed = "patchbay-20240101-000000.html", "patchbay-20240102-000000.html"
    (env / "snaps" / "2024").mkdir(parents=True)
    for n in (stuck, doomed):
        (env / "snaps" / "2024" / n).write_text(n)
    _refuse(monkeypatch, "unlink", f"2024/{stuck}")
    path = snapshot.write_snapshot(load_settings(), stamp=_local(2026, 12, 6))
    assert _tree(env / "snaps") == [f"2024/{stuck}", "2026/" + path.name,
                                    "patchbay-latest.html"]
    assert (env / "offsite" / "2026" / path.name).exists()
    assert stuck in caplog.text


def test_an_unreadable_year_folder_is_skipped(env, client, monkeypatch):
    (env / "snaps" / "2024").mkdir(parents=True)
    real = Path.iterdir

    def iterdir(self):
        if self.name == "2024":
            raise PermissionError(13, "Permission denied", str(self))
        return real(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    path = snapshot.write_snapshot(load_settings(), stamp=_local(2026, 12, 6))
    assert (env / "offsite" / "2026" / path.name).exists()
    r = client.get("/snapshots")
    assert r.status_code == 200 and path.name in r.text


def test_a_symlinked_year_folder_is_never_written_through(env, clean_env):
    """Readers refuse one, so a file written through it would vanish from
    /snapshots and from pruning."""
    clean_env.setenv("PATCHBAY_SNAPSHOT_KEEP", "0")
    d, elsewhere = env / "snaps", env / "elsewhere"
    d.mkdir()
    elsewhere.mkdir()
    old = "patchbay-20240101-000000.html"
    (d / old).write_text(old)
    (d / "2024").symlink_to(elsewhere)
    snapshot.write_snapshot(load_settings(), stamp=_local(2026, 12, 6))
    assert (d / old).exists() and old in snapshot.snapshot_files(d)
    with pytest.raises(OSError, match="symlink"):
        snapshot.write_snapshot(load_settings(), stamp=_local(2024, 12, 6))
    assert list(elsewhere.iterdir()) == []


def test_prune_removes_a_symlink_but_not_what_it_points_at(env, clean_env):
    clean_env.setenv("PATCHBAY_SNAPSHOT_KEEP", "1")
    d, target = env / "snaps", env / "kept.html"
    d.mkdir()
    target.write_text("mine")
    link = d / "patchbay-20240101-000000.html"
    link.symlink_to(target)
    snapshot.write_snapshot(load_settings(), stamp=_local(2026, 12, 6))
    assert not link.is_symlink() and target.read_text() == "mine"


def test_snapshots_page_survives_the_move_between_listing_and_stat(
        env, client, monkeypatch):
    d = env / "snaps"
    d.mkdir()
    names = ["patchbay-20240101-000000.html", "patchbay-20240102-000000-alert.html"]
    for n in names:
        (d / n).write_text(n)
    real = snapshot.snapshot_files

    def then_moved(path):
        files = real(path)
        snapshot.move_into_year_folders(path)
        return files

    monkeypatch.setattr(snapshot, "snapshot_files", then_moved)
    r = client.get("/snapshots")
    assert r.status_code == 200
    assert all(f'/snapshots/{n}"' in r.text for n in names)


def test_serve_survives_the_move_between_lookup_and_read(env, client, monkeypatch):
    d = env / "snaps"
    d.mkdir()
    name = "patchbay-20240101-000000.html"
    (d / name).write_text("old")
    real = snapshot.snapshot_copies

    def then_moved(path, n):
        copies = real(path, n)
        snapshot.move_into_year_folders(path)
        return copies

    monkeypatch.setattr(snapshot, "snapshot_copies", then_moved)
    r = client.get(f"/snapshots/{name}")
    assert r.status_code == 200 and r.text == "old"
