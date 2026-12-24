"""The schema text itself (#159): every table a fresh database builds from
SCHEMA must survive `ALTER TABLE ... DROP COLUMN` on its last column, so a
later migration that drops or rebuilds a column works on fresh installs as
well as on upgraded ones. And SCHEMA alone must be the whole database that
init leaves, on a new install and on an upgraded one (#441)."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

from patchbay import access, release, wizard
from patchbay import db as pdb


def _built(how: str) -> sqlite3.Connection:
    """A fresh database: SCHEMA alone, or what `init` leaves."""
    c = sqlite3.connect(":memory:")
    if how == "init":
        pdb.init(c)
    else:
        c.executescript(pdb.SCHEMA)
    c.commit()
    return c


FRESH = {how: _built(how) for how in ("schema", "init")}
TABLES = [r[0] for r in FRESH["init"].execute(
    "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
CASES = [(how, t) for how in FRESH for t in TABLES]

# DROP COLUMN refuses these for what the column is, not for how the schema
# text is written
_REFUSED = ("cannot drop PRIMARY KEY column", "cannot drop UNIQUE column")


def _columns(c: sqlite3.Connection, table: str) -> list[tuple]:
    return [tuple(r) for r in c.execute(f'PRAGMA table_info("{table}")')]


def test_every_table_is_checked():
    assert len(TABLES) >= 27 and "alert_rules" in TABLES and "alerts" in TABLES


@pytest.mark.parametrize("how, table", CASES)
def test_dropping_the_last_column_works_on_a_fresh_database(how, table):
    copy = sqlite3.connect(":memory:")
    FRESH[how].backup(copy)
    before = _columns(copy, table)
    last = before[-1][1]
    try:
        copy.execute(f'ALTER TABLE "{table}" DROP COLUMN "{last}"')
    except sqlite3.OperationalError as e:
        if str(e).startswith(_REFUSED):
            return
        raise AssertionError(f"DROP COLUMN {table}.{last}: {e}") from e
    after = _columns(copy, table)
    assert [r[1:] for r in after] == [r[1:] for r in before[:-1]]
    assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    copy.close()


@pytest.mark.parametrize("how, table", CASES)
def test_no_comment_sits_between_the_last_column_and_its_comma(how, table):
    """DROP COLUMN on the last column scans back from the column's name to
    the first comma, comments included. A comma inside a comment in that gap
    stops the scan, and the drop writes the closing parenthesis into the
    comment; SQLite 3.50.4 then fails with "incomplete input". The drop test
    catches only a comment that holds a comma today; this one keeps every
    comment out of the gap, so a later edit to one can't bring it back."""
    sql = FRESH[how].execute("SELECT sql FROM sqlite_master WHERE type = 'table' "
                             "AND name = ?", (table,)).fetchone()[0]
    last = _columns(FRESH[how], table)[-1][1]
    # a migrated column follows the one before it on the same line
    defs = list(re.finditer(rf"(?:^|,)[ \t]*({re.escape(last)})[ \t]+[A-Za-z]",
                            sql, re.M))
    assert defs, f"{table}.{last}: definition not found"
    before = sql[:defs[-1].start(1)]
    comma = before.rfind(",")
    gap = before[before.rfind("\n", 0, comma) + 1:]
    assert "--" not in gap and "/*" not in gap, (
        f"{table}: move the comment on the column before {last} above that "
        f"column (#159):\n{gap}")


# The schema that each release's own code made, one file each. To add one:
#     git worktree add /tmp/old v0.51.0
#     PYTHONPATH=/tmp/old/src python -m patchbay demo --db /tmp/old.db
#     sqlite3 /tmp/old.db .schema > tests/fixtures/schema/0.51.0.sql
RELEASES = {p.stem: p for p in (Path(__file__).parent / "fixtures" / "schema").glob("*.sql")}


def _upgraded(version: str) -> sqlite3.Connection:
    """A database that `version` made and this code upgraded."""
    c = sqlite3.connect(":memory:")
    c.executescript(RELEASES[version].read_text(encoding="utf-8"))
    pdb.set_state(c, release.STATE_KEY, version)
    pdb.init(c)
    return c


def _set_up() -> sqlite3.Connection:
    """A new stack install's, where premigrate makes app_state before init."""
    c = sqlite3.connect(":memory:")
    wizard.mark_new(c)
    access.mark_setup(c)
    pdb.init(c)
    return c


def _shape(c: sqlite3.Connection) -> set[tuple[str, ...]]:
    """Everything that the stored schema text defines: each column with its type,
    default, and constraints, each table constraint, index, and trigger. Not
    the comments, nor the order of a table's columns, which an upgrade can't
    change: a column that it adds comes last."""
    shape = set()
    for kind, name, sql in c.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"):
        sql = re.sub(r"--[^\n]*|/\*.*?\*/", "", sql, flags=re.S)
        sql = re.sub(r"\s*([(),])\s*", r"\1", " ".join(sql.split()))
        if kind == "table":     # the name may be quoted, after a rename
            body, options = sql.split("(", 1)[1].rsplit(")", 1)
            shape.add((kind, name, options))
            shape |= {(kind, name, part) for part in re.split(r",(?![^(]*\))", body)}
        else:
            shape.add((kind, name, sql))
    return shape


def test_schema_alone_is_the_whole_new_database():
    schema = _shape(FRESH["schema"])
    assert schema == _shape(FRESH["init"]) == _shape(_set_up())
    assert ("table", "interfaces", "ip6 TEXT") in schema
    # a new install has the columns in SCHEMA's order too
    for table in TABLES:
        assert _columns(FRESH["schema"], table) == _columns(FRESH["init"], table)


@pytest.mark.parametrize("version", sorted(RELEASES))
def test_schema_alone_is_the_whole_upgraded_database(version):
    assert _shape(_upgraded(version)) == _shape(FRESH["schema"])


def test_the_oldest_release_that_can_upgrade_has_its_schema_here():
    assert ".".join(map(str, release.FLOOR)) in RELEASES


# --- only a complete database records a release (#441) ------------------------

FLOOR = ".".join(map(str, release.FLOOR))
# what 0.49.0's and 0.50.0's own SCHEMA lacked, and their migrations added next
ADDED_BY_INIT = ("in_bps", "out_bps", "ip", "ip6", "last_speed_bps", "rated_speed_bps",
                 "last_speed_at")


def _made_by(version: str, *without: tuple[str, str], recorded: str | None = FLOOR
             ) -> sqlite3.Connection:
    """The database that `version` made, without some columns."""
    c = sqlite3.connect(":memory:")
    c.executescript(RELEASES[version].read_text(encoding="utf-8"))
    for table, column in without:
        c.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    if recorded is not None:
        pdb.set_state(c, release.STATE_KEY, recorded)
    c.commit()
    return c


def _dump(c: sqlite3.Connection) -> list[str]:
    return list(c.iterdump())


@pytest.mark.parametrize("version", sorted(RELEASES))
def test_a_database_lacks_only_the_columns_that_a_migration_adds(version):
    """ADDED_SINCE_FLOOR is exact: a column missing there would refuse every
    database of the floor, and one too many would let an incomplete one by."""
    lacks = {(t, c) for t, columns in pdb.missing_columns(_made_by(version)).items()
             for c in columns}
    assert lacks == pdb.ADDED_SINCE_FLOOR if version == FLOOR else lacks <= pdb.ADDED_SINCE_FLOOR
    assert pdb.missing_columns(_upgraded(version)) == {}


@pytest.mark.parametrize("version", sorted(RELEASES))
def test_a_first_start_that_an_earlier_release_did_not_finish_is_made_again(version):
    """Cut off between that release's SCHEMA and its migrations: no record, no
    data, and `interfaces` without seven columns."""
    c = _made_by(version, *(("interfaces", col) for col in ADDED_BY_INIT), recorded=None)
    wizard.mark_new(c)
    access.mark_setup(c)
    marks = dict(c.execute("SELECT key, value FROM app_state"))
    assert release.judge(c).kind == "new"
    pdb.init(c)
    assert _shape(c) == _shape(FRESH["schema"])
    assert release.judge(c).kind == "same"
    now = dict(c.execute("SELECT key, value FROM app_state"))
    assert marks and marks.items() <= now.items()       # still in setup mode


def test_an_unfinished_table_that_holds_rows_is_never_dropped():
    c = _made_by(FLOOR, ("interfaces", "ip6"), recorded=None)
    c.execute("DROP TABLE devices")         # so it counts as new, whatever it holds
    c.execute("INSERT INTO interfaces (device_id, name) VALUES (1, '1/0/1')")
    c.commit()
    before = _dump(c)
    with pytest.raises(release.Incomplete, match="interfaces.ip6"):
        pdb.init(c)
    assert _dump(c) == before and not c.in_transaction


def test_an_upgrade_of_an_incomplete_database_is_refused_before_it_changes_anything():
    c = _made_by(FLOOR, ("devices", "serial"), ("alerts", "receivers"))
    c.execute("INSERT INTO devices (name, source) VALUES ('sw1', 'librenms')")
    c.commit()
    before = _dump(c)
    with pytest.raises(release.Incomplete, match="devices.serial, alerts.receivers"):
        pdb.init(c)
    assert _dump(c) == before


def test_a_migration_that_adds_no_column_leaves_no_record(monkeypatch):
    c = _made_by(FLOOR)
    monkeypatch.setattr(pdb, "_mark_guessed_roles", lambda conn: None)
    with pytest.raises(release.Incomplete, match="devices.role_guess"):
        pdb.init(c)
    assert release.recorded_release(c) == FLOOR
    assert not c.execute("SELECT 1 FROM app_state WHERE key = 'last_upgrade'").fetchone()
    monkeypatch.undo()
    pdb.init(c)                             # the next start does it all
    assert release.judge(c).kind == "same"


def test_a_damaged_record_on_a_database_from_before_the_floor_is_too_old():
    whole, old = (_made_by(FLOOR, *lacks, recorded="garbage")
                  for lacks in ((), (("fdb", "seen_at"),)))
    assert release.judge(whole).damaged and not release.judge(whole).refusal
    start = release.judge(old)
    assert start.too_old and "damaged record" in start.refusal and "0.49.x first" in start.refusal
    before = _dump(old)
    with pytest.raises(release.TooOld):
        pdb.init(old)
    assert _dump(old) == before


@pytest.mark.parametrize("was, now", [
    ("    ip6 TEXT,\n", ""),
    ("ip6 TEXT,", "ip6 BLOB,"),
    ("ip6 TEXT,", "ip6 TEXT NOT NULL,"),
    ("aged INTEGER NOT NULL DEFAULT 0", "aged INTEGER NOT NULL DEFAULT 1"),
    ("PRIMARY KEY (device, interface, mac, source, vlan)",
     "PRIMARY KEY (device, interface, mac, source)"),
    ("REFERENCES devices(id) ON DELETE CASCADE", "REFERENCES devices(id)"),
    ("UNIQUE (device_id, name)", "UNIQUE (name)"),
    ("    WHERE state != 'cleared'", ""),
    ("CREATE INDEX IF NOT EXISTS idx_rate_hist_ts ON rate_history (ts);", ""),
])
def test_the_comparison_sees_each_kind_of_difference(was, now):
    assert was in pdb.SCHEMA
    c = sqlite3.connect(":memory:")
    c.executescript(pdb.SCHEMA.replace(was, now, 1))
    assert _shape(c) != _shape(FRESH["schema"])


# alert_rules as databases created from 0.23.0 until #159 still store it
OLD_ALERT_RULES = """CREATE TABLE alert_rules (
    name TEXT PRIMARY KEY,     -- catalog rule id (alerting.RULES)
    enabled INTEGER NOT NULL DEFAULT 1,
    severity TEXT,             -- override; NULL = what the rule says per item
    params TEXT NOT NULL DEFAULT '{}',  -- JSON: `for`, `remind`, rule knobs
    route TEXT,                -- NULL = the site's default route; 'none' =
                               -- attention list only, never dispatched
    enabled_at REAL            -- when last switched on; NULL = always on.
);"""


def test_old_schema_text_needs_a_table_rebuild_to_drop_a_column():
    """An existing database keeps the schema text it was created with, so a
    migration that drops a column must rebuild the table (db.py, above
    SCHEMA). DROP COLUMN on the old alert_rules text fails with SQLite
    3.50.4 and works with older releases; the rebuild works with both."""
    scratch = sqlite3.connect(":memory:")
    scratch.execute(OLD_ALERT_RULES)
    try:
        scratch.execute("ALTER TABLE alert_rules DROP COLUMN enabled_at")
    except sqlite3.OperationalError as e:
        assert "incomplete input" in str(e)
    scratch.close()

    c = sqlite3.connect(":memory:")
    c.execute(OLD_ALERT_RULES)
    c.execute("INSERT INTO alert_rules (name, route, enabled_at) "
              "VALUES ('link-down', 'none', 1.0)")
    c.commit()
    c.executescript("""
        BEGIN;
        CREATE TABLE alert_rules_new (name TEXT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 1, severity TEXT,
            params TEXT NOT NULL DEFAULT '{}', route TEXT);
        INSERT INTO alert_rules_new SELECT name, enabled, severity, params, route
            FROM alert_rules;
        DROP TABLE alert_rules;
        ALTER TABLE alert_rules_new RENAME TO alert_rules;
        COMMIT;
    """)
    assert [r[1] for r in c.execute("PRAGMA table_info(alert_rules)")] == [
        "name", "enabled", "severity", "params", "route"]
    assert c.execute("SELECT name, route FROM alert_rules").fetchall() == [
        ("link-down", "none")]


def test_an_alerts_table_from_before_receivers_gains_the_column():
    """#184: a database created before `alerts.receivers` migrates, and its
    open rows read as having no record (NULL), which the engine fills."""
    c = sqlite3.connect(":memory:")
    pdb.init(c)
    c.execute("ALTER TABLE alerts DROP COLUMN receivers")
    c.execute("INSERT INTO alerts (key, rule, category, severity, state, raised_at, "
              "last_notified_at) VALUES ('k', 'device-down', 'device', 'crit', "
              "'active', 1, 1)")
    pdb.init(c)
    assert "receivers" in {r[1] for r in c.execute("PRAGMA table_info(alerts)")}
    assert c.execute("SELECT receivers FROM alerts").fetchone()[0] is None


def test_an_fdb_table_from_before_entry_ages_gains_the_columns():
    """#429: rows from before the poller stored an entry's age read as not
    aged, with no time, until the next poll."""
    c = sqlite3.connect(":memory:")
    pdb.init(c)
    c.execute("ALTER TABLE fdb DROP COLUMN seen_at")
    c.execute("ALTER TABLE fdb DROP COLUMN aged")
    c.execute("INSERT INTO fdb (device, interface, mac, source, vlan) "
              "VALUES ('sw1', '1/0/1', '02:00:00:00:00:01', 'librenms', 20)")
    pdb.init(c)
    assert {"seen_at", "aged"} <= {r[1] for r in c.execute("PRAGMA table_info(fdb)")}
    assert c.execute("SELECT seen_at, aged FROM fdb").fetchone() == (None, 0)
