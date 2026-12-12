"""Check an upgrade from a database that an earlier release wrote (#324,
ADR-0006 rule 6). CI runs it after the previous release's `patchbay demo`
wrote the database; run it by hand the same way:

    git worktree add /tmp/previous v0.34.0
    PYTHONPATH=/tmp/previous/src python -m patchbay demo --db /tmp/up.db
    PYTHONPATH=src python scripts/check_upgrade.py /tmp/up.db

It upgrades a copy, so the file you pass stays as the earlier release wrote
it. It checks that this release starts on the database, records itself,
keeps every row, and leaves the database intact; and that it refuses a
database that a later release migrated, writing nothing.
"""
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

from patchbay import __version__, db, release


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


def main(source):
    work = Path(tempfile.mkdtemp())
    path = str(work / "up.db")
    shutil.copy(source, path)
    before = counts(path)
    assert before.get("devices"), "the earlier release's database has no devices"

    start = release.assess(path)
    assert start.is_upgrade and start.supported, start
    print(f"earlier release recorded: {start.recorded or 'nothing'}; "
          f"starting {start.running}")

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

    # a database that a later release migrated: refuse, change nothing
    with db.connect(path) as conn:
        db.set_state(conn, release.STATE_KEY, "99.0.0")
    digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    for service in ("web", "poller"):
        r = subprocess.run([sys.executable, "-m", "patchbay", service],
                           env={**os.environ, "PATCHBAY_DB": path,
                                "PATCHBAY_ENV": os.devnull},
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 1 and "99.0.0 or a later release" in r.stderr, r
    assert hashlib.sha256(Path(path).read_bytes()).hexdigest() == digest
    print("ok: upgraded, recorded, and refused a later database")


if __name__ == "__main__":
    main(sys.argv[1])
