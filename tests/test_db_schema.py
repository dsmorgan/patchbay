"""The schema text itself (#159): every table a fresh database builds from
SCHEMA must survive `ALTER TABLE ... DROP COLUMN` on its last column, so a
later migration that drops or rebuilds a column works on fresh installs as
well as on upgraded ones."""

from __future__ import annotations

import re
import sqlite3

import pytest

from patchbay import db as pdb


def _built(how: str) -> sqlite3.Connection:
    """A fresh database: SCHEMA alone, or what `init` leaves, which adds the
    columns later releases migrated in (ALTER TABLE ADD COLUMN)."""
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
