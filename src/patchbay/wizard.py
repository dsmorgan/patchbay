"""The setup wizard (#358): what a new install asks after its first password.

A new install from the stack file goes on from the password screen to three
screens: its first switch, that switch's neighbors, and a last screen with
the platform sources, the key file, and scheduled backups. The first screen
also asks what runs the network (#687): with a UniFi controller, its form takes
the place of the switch screens, and with both, it comes after them. No answer
means switches, so someone who has only those answers nothing. Each screen shows
the forms of **Settings** and posts to its routes, so the wizard adds no way
to change anything that Settings lacks. It only remembers how far you got.

Which installs see it: only a database that `premigrate` made in setup mode
(`mark_new`, beside `access.mark_setup`), so the marker exists from the first
start of a new stack install and never in a database that an earlier release
made. An upgraded install has no marker; a moved one brings its database,
which has none or a finished one; a restore takes it away (`clear`), because
a restored database has its devices and settings already.

The state is one row of `app_state`, outside every table that an export, a
snapshot, or the history reads, and it holds no credential:

    {"steps": {"device": "done", "neighbors": "skipped"}, "finished": false}

The answer, once there is one, adds `"runs": "controller"` (a key of ORDERS). An
older release drops it, and shows the screens for switches. A controller that
patchbay couldn't read right after the save adds `"unread": [its source_id, why]`,
so that the screen still says so after a reload, until a poll knows more.

A row of its own, INSTALLED, holds when the first start made the database. For
GRACE_S after that, an engine that hasn't written its link file yet, or a
source that no poll has tried yet, reads as starting and not as a fault
(`starting`, #683). It ends by the clock alone. A restore takes it away too.

**Stop offering setup** (`dismiss`, #457) adds `"dismissed": true`: Settings
stops showing "Continue setup", and the sign-in after a password no longer
leads here, but the screens stay open at `/setup/wizard` (Settings links to
them) and **Finish** still ends the wizard. Nothing takes the flag back.

A screen counts as seen once you go on from it or skip it. You can open any
screen again until you finish, and **Settings** links back here until then.
Finishing takes the confirmation that you saved the key file, when there is
one to save.
"""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping

KEY = "setup_wizard"
INSTALLED = "installed_at"
GRACE_S = 1800      # the engines of a new stack are up within a few minutes
BASE = "/setup/wizard"
STEPS = ("device", "neighbors", "controller", "finish")
TITLES = {"device": "Your first switch", "neighbors": "Its neighbors",
          "controller": "Your UniFi controller", "finish": "Platforms, key file, and backups"}
DEVICE_STEPS = ("device", "neighbors")      # left out when you run the engines yourself
# what runs the network -> the screens for it, in order
ORDERS = {"switches": ("device", "neighbors", "finish"), "controller": ("controller", "finish"),
          "both": STEPS}
DONE, SKIPPED = "done", "skipped"


def path(step: str) -> str:
    return f"{BASE}/{step}"


# the only places a Settings route sends you back to, after a save that the
# wizard asked for: a fixed list, so `next` can never send you elsewhere
RETURNS = frozenset(path(s) for s in STEPS)


@dataclass(frozen=True)
class State:
    steps: dict[str, str] = field(default_factory=dict)
    finished: bool = False
    dismissed: bool = False
    runs: str = ""      # a key of ORDERS, or "" while nobody has answered
    unread: tuple[str, str] | None = None       # the controller's source_id, and why


def mark_new(conn: sqlite3.Connection) -> None:
    """Offer the wizard on a new database. `premigrate` calls it before
    `access.mark_setup`, which commits both; the table may not exist yet, and
    its definition is db.SCHEMA's."""
    conn.execute("CREATE TABLE IF NOT EXISTS app_state ("
                 "key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO app_state (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO NOTHING",
                 (KEY, json.dumps({"steps": {}, "finished": False})))
    conn.execute("INSERT INTO app_state (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO NOTHING", (INSTALLED, json.dumps(time.time())))


def installed_at(raw: str | None) -> float | None:
    """INSTALLED's value, or None for one that isn't there or isn't a time."""
    try:
        at = json.loads(raw or "null")
    except ValueError:
        return None
    return float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else None


def starting(at: float | None, now: float | None = None) -> bool:
    """Whether an install made at `at` is still in its first GRACE_S."""
    return at is not None and 0 <= (time.time() if now is None else now) - at < GRACE_S


def _parse(raw: str | None) -> State | None:
    if raw is None:
        return None
    try:
        doc = json.loads(raw)
    except ValueError:
        return None         # not one this release wrote: no wizard, rather than a broken one
    if not isinstance(doc, dict):
        return None
    unread = doc.get("unread")
    if not (isinstance(unread, list) and len(unread) == 2
            and all(isinstance(v, str) for v in unread)):
        unread = None
    steps = doc.get("steps") if isinstance(doc.get("steps"), dict) else {}
    return State({k: v for k, v in steps.items() if k in STEPS and v in (DONE, SKIPPED)},
                 doc.get("finished") is True, doc.get("dismissed") is True,
                 doc["runs"] if doc.get("runs") in tuple(ORDERS) else "",
                 tuple(unread) if unread else None)


def read(conn: sqlite3.Connection) -> State | None:
    """The wizard's state, or None when this install isn't offered it. The
    table may be missing (a database from before app_state)."""
    try:
        row = conn.execute("SELECT value FROM app_state WHERE key = ?", (KEY,)).fetchone()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e):
            return None
        raise
    return _parse(row[0] if row else None)


def pending(conn: sqlite3.Connection) -> bool:
    """Whether the wizard is offered: there, not finished, not dismissed."""
    state = read(conn)
    return state is not None and not state.finished and not state.dismissed


def _write(conn: sqlite3.Connection, state: State) -> None:
    doc: dict[str, Any] = {"steps": state.steps, "finished": state.finished}
    if state.dismissed:
        doc["dismissed"] = True
    if state.runs:
        doc["runs"] = state.runs
    if state.unread:
        doc["unread"] = state.unread
    conn.execute("UPDATE app_state SET value = ? WHERE key = ?", (json.dumps(doc), KEY))


def _change(conn: sqlite3.Connection, edit: Callable[[State], State]) -> bool:
    """Change the state of a wizard that is open. False when it isn't there, or
    is finished. Commits."""
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        state = read(conn)
        if state is None or state.finished:
            conn.rollback()
            return False
        _write(conn, edit(state))
        conn.commit()
        return True
    except BaseException:
        conn.rollback()
        raise


def record(conn: sqlite3.Connection, step: str, how: str) -> bool:
    """Remember that you went on from `step` (DONE) or skipped it. False when
    the wizard isn't open. Commits."""
    if step not in STEPS or how not in (DONE, SKIPPED):
        raise ValueError(step)
    return _change(conn, lambda s: replace(s, steps={**s.steps, step: how}))


def answer(conn: sqlite3.Connection, runs: str) -> bool:
    """Remember what runs the network (#687). False when the wizard isn't
    open. Commits."""
    if runs not in ORDERS:
        raise ValueError(runs)
    return _change(conn, lambda s: replace(s, runs=runs))


def couldnt_read(conn: sqlite3.Connection, rid: str, why: str) -> bool:
    """Remember why patchbay couldn't read the controller that is saved as
    `rid`. `why` is source_check's sentence, which quotes nothing. Commits."""
    return _change(conn, lambda s: replace(s, unread=(rid, why)))


def dismiss(conn: sqlite3.Connection) -> bool:
    """Stop offering the wizard without finishing it. False when it wasn't
    open (not there, or finished). Doing it twice is fine. Commits."""
    return _change(conn, lambda s: replace(s, dismissed=True))


def finish(conn: sqlite3.Connection) -> bool:
    """End the wizard for good. False when it wasn't open. Commits."""
    return _change(conn, lambda s: replace(s, steps={**s.steps, "finish": DONE}, finished=True))


def clear(conn: sqlite3.Connection) -> None:
    """Take the wizard away from a restored database. Doesn't commit."""
    try:
        conn.execute("DELETE FROM app_state WHERE key IN (?, ?)", (KEY, INSTALLED))
    except sqlite3.OperationalError as e:
        if "no such table" not in str(e):
            raise


def runs_monitor(settings: Any) -> bool:
    """Whether the stack runs the monitoring engine for patchbay, polled or
    still setting itself up. Without it (compose.app.yaml, or a LibreNMS
    source that you typed), the wizard skips the device screens: patchbay
    adds devices only to an engine that the stack runs (managed.py)."""
    return any(m.role == "monitor" and m.state in ("polled", "waiting")
               for m in getattr(settings, "managed", ()))


def steps(settings: Any, runs: str = "") -> tuple[str, ...]:
    """The screens this install gets, in order. `runs`: State.runs."""
    order = ORDERS[runs or "switches"]
    return order if runs_monitor(settings) else tuple(s for s in order if s not in DEVICE_STEPS)


def after(step: str, order: tuple[str, ...]) -> str | None:
    """The screen that comes after `step`, or None after the last."""
    if step not in order:
        return order[0] if order else None
    i = order.index(step)
    return order[i + 1] if i + 1 < len(order) else None


def resume(state: State, order: tuple[str, ...]) -> str:
    """Where to pick up: the first screen not seen yet, else the last."""
    return next((s for s in order if s not in state.steps), order[-1])


def answered(seen: Mapping[str, str], order: tuple[str, ...]) -> str:
    """Where an answer leads: the first of its screens that isn't done, a
    skipped one included, since the answer asks for it."""
    return next((s for s in order if seen.get(s) != DONE), order[0])


def safe_return(raw: str | None) -> str | None:
    """`next` from a Settings form, only when it names a wizard screen."""
    return raw if raw in RETURNS else None
