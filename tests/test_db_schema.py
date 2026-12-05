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
    assert "--" not in gap, (
        f"{table}: move the comment on the column before {last} above that "
        f"column (#159):\n{gap}")
