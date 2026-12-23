"""Check an upgrade from a database that an earlier release wrote (#324,
ADR-0006 rule 6), and the refusal of one from before the floor (#441). CI runs
it after the older releases' `patchbay demo` wrote the databases; run it by
hand the same way:

    git worktree add /tmp/floor v0.49.0
    git worktree add /tmp/older v0.48.0
    PYTHONPATH=/tmp/floor/src python -m patchbay demo --db /tmp/floor.db
    PYTHONPATH=/tmp/older/src python -m patchbay demo --db /tmp/older.db
    PYTHONPATH=src python scripts/check_upgrade.py /tmp/floor.db /tmp/older.db

It works on copies, so the files you pass stay as the earlier releases wrote
them. It checks that this release starts on the first database, records
itself, keeps every row, and leaves the database intact. It checks that every
command that opens a database refuses the second one, the first one without
its release record, and a database that a later release migrated, and that a
restore refuses the second one as a backup, all without changing a byte. And
it checks that a damaged release record locks nobody out.
"""
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

from patchbay import __version__, db, release, review

# every command that migrates a database, or judges it for a migration
COMMANDS = (["web"], ["poller"], ["poll"], ["show", "devices"], ["snapshot"], ["pin-ips"],
            ["settings", "import"], ["settings", "import", "--dry-run"],
            ["access", "set-password", "--stdin"])


def counts(path):
    conn = sqlite3.connect(path)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%'")]
        return {t: conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
                for t in tables}
    finally:
        conn.close()


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def run(command, path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PATCHBAY_")}
    return subprocess.run(
        [sys.executable, "-m", "patchbay", *command], input="a long enough password\n",
        env={**env, "PATCHBAY_DB": str(path), "PATCHBAY_ENV": os.devnull},
        capture_output=True, text=True, timeout=60)


def check_refused(path, *said):
    """Every command exits 1 with each text of `said`, and writes nothing:
    the database keeps its bytes, and no backup or marker appears."""
    path = Path(path)
    before, home = digest(path), path.parent
    for command in COMMANDS:
        r = run(command, path)
        assert r.returncode == 1, (command, r)
        assert "[fail]" in r.stderr and all(s in r.stderr for s in said), (command, r)
        assert digest(path) == before, f"{command} changed the database"
    left = {p.name for p in home.iterdir()} - {path.name, ".in-use.lock"}
    assert not left, f"a refusal left {left}"


def check_restore_refused(older, live):
    """`patchbay restore` refuses the older database as a backup, by name and
    as the pre-upgrade backup, and leaves the live one as it was."""
    before, older_before = digest(live), digest(older)
    pre = Path(live).parent / "backups" / (
        f"pre-upgrade-0.48.0-to-{'.'.join(map(str, release.parse(__version__)))}"
        "-20260101T000000Z.db")
    pre.parent.mkdir()
    shutil.copy(older, pre)
    for command in (["restore", str(older)], ["restore", "--pre-upgrade"]):
        r = run(command, live)
        assert r.returncode == 1 and f"patchbay {release.FLOOR_MINOR}" in r.stderr, r
        assert "patchbay restore" in r.stderr and "Nothing was changed" in r.stderr, r
        assert digest(live) == before, f"{command} changed the database"
    assert digest(older) == older_before == digest(pre)


def main(source, older):
    work = Path(tempfile.mkdtemp())

    def copy(of, name):
        (work / name).mkdir()
        return str(shutil.copy(of, work / name / "patchbay.db"))

    path = copy(source, "upgrade")
    before = counts(path)
    assert before.get("devices"), "the earlier release's database has no devices"

    start = release.assess(path)
    assert start.is_upgrade and start.supported, start
    print(f"earlier release recorded: {start.recorded}; starting {start.running}")

    with db.connect(path) as conn:      # what every start runs first
        db.init(conn)
        recorded = release.recorded_release(conn)
    assert release.parse(recorded) == release.parse(__version__), recorded
    after = counts(path)
    for table, n in before.items():
        assert after.get(table, 0) >= n, f"{table}: {n} rows became {after.get(table)}"
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    conn.close()
    assert release.assess(path).kind == "same"
    print("ok: upgraded, and recorded this release")

    # a database from before the floor, and one with no record
    start = release.assess(older)
    assert start.too_old and start.recorded, (
        f"{older} must come from a release before {release.FLOOR_MINOR}: {start}")
    floor = f"patchbay {release.FLOOR_MINOR} first"
    check_refused(copy(older, "older"), start.recorded, floor)
    unrecorded = copy(source, "unrecorded")
    with db.connect(unrecorded) as conn:
        conn.execute("DELETE FROM app_state WHERE key = ?", (release.STATE_KEY,))
    check_refused(unrecorded, "no record", floor)
    check_restore_refused(copy(older, "backup"), copy(path, "live"))
    print(f"ok: refused {start.recorded} and a database with no record, and changed nothing")

    # a damaged record: back up, start, say so on Ops, and record this release
    damaged = copy(source, "damaged")
    with db.connect(damaged) as conn:
        db.set_state(conn, release.STATE_KEY, "\x00garbage")
    r = run(["show", "devices"], damaged)
    assert r.returncode == 0 and "can't be read" in r.stderr, r
    assert release.parse(release.assess(damaged).recorded) == release.parse(__version__)
    with db.connect(damaged) as conn:
        assert any("record was damaged" in i["title"] for i in review.active(conn))
    [backup] = (Path(damaged).parent / "backups").iterdir()
    assert backup.name.startswith("pre-upgrade-unrecorded-to-"), backup
    assert counts(backup) == counts(source), "the backup isn't the database as it was"
    print("ok: a damaged record locked nobody out")

    # a database that a later release migrated: refuse, change nothing
    later = copy(path, "later")
    with db.connect(later) as conn:
        db.set_state(conn, release.STATE_KEY, "99.0.0")
    check_refused(later, "99.0.0 or a later release")
    print("ok: refused a later database, and changed nothing")


if __name__ == "__main__":
    main(*sys.argv[1:])
