"""Upgrade notes as review items on Ops (#326)."""

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from patchbay import db, release, review, upgrade_notes as un
from patchbay.config import load_settings

NOTES = [
    {"id": "old", "release": "0.50.0", "kind": "confirm", "title": "Old", "body": "b0"},
    {"id": "a", "release": "0.51.0", "kind": "outside", "title": "A", "body": "ba"},
    {"id": "b", "release": "0.52.0", "kind": "confirm", "title": "B", "body": "bb",
     "applies": "never"},
    {"id": "c", "release": "0.52.0", "kind": "decide", "title": "C", "body": "bc",
     "choice": "new-behavior", "options": [{"id": "on", "label": "Turn on"},
                                           {"id": "off", "label": "Leave off"}]},
    {"id": "late", "release": "0.53.0", "kind": "confirm", "title": "Late", "body": "bl"},
]
CHECKS = {"never": lambda conn, settings: False}


@pytest.fixture
def notes(monkeypatch):
    monkeypatch.setattr(un, "load", lambda: tuple(NOTES))
    monkeypatch.setitem(un.CHECKS, "never", CHECKS["never"])


def start(path, running, monkeypatch, recorded="keep"):
    """Start the database at `path` as release `running`."""
    monkeypatch.setattr(release, "__version__", running)
    with db.connect(path) as conn:
        if recorded != "keep":
            conn.execute("DELETE FROM app_state WHERE key = ?", (release.STATE_KEY,))
            if recorded:
                db.set_state(conn, release.STATE_KEY, recorded)
        db.init(conn)


def titles(path, settings=None):
    with db.connect(path) as conn:
        return [i["title"] for i in review.active(conn, settings, un.CHECKS)]


def test_the_shipped_notes_are_valid():
    notes = un.load()
    assert notes and all(release.parse(n["release"]) for n in notes)


def test_only_notes_that_an_upgrade_can_cross_ship():
    assert all(release.parse(n["release"]) > release.FLOOR for n in un.load())


def test_what_0_49_0_stored_on_ops_stays_as_it_was(tmp_path, monkeypatch):
    """Its notes don't ship any more (#441), but an item that hid itself stays
    hidden, one that showed stays, and you can dismiss it."""
    path = str(tmp_path / "a.db")
    start(path, "0.49.0", monkeypatch)
    # every check that a note of 0.49.0 or 0.50.0 names
    old = {"update_check_on", "managed_monitor", "managed_config_backup", "adoptable",
           "oxidized_entry_managed", "default_session_lifetime", "opnsense_source"}
    assert old < set(un.CHECKS)
    with db.connect(path) as conn:
        for name in old:
            review.add(conn, f"upgrade-note:{name}", "confirm", name, "b", "0.38.0", name)
        review.add(conn, "upgrade-note:file-modes", "confirm", "Modes", "b", "0.35.0")
    nothing = type("Settings", (), {"update_check": False})()
    before = titles(path, nothing)
    start(path, "0.52.0", monkeypatch)
    crossed = {n["title"] for n in un.load()}       # the upgrade adds its own
    after = titles(path, nothing)
    assert [t for t in after if t not in crossed] == before and "Modes" in before
    assert "update_check_on" not in before and "opnsense_source" not in before
    with db.connect(path) as conn:
        for item in review.active(conn):
            assert review.dismiss(conn, item["id"])
    assert titles(path) == []


def test_bad_notes_are_refused():
    base = {"id": "x", "release": "1.0.0", "kind": "confirm", "title": "t", "body": "b"}
    for bad in ({**base, "kind": "other"}, {**base, "release": "soon"},
                {**base, "body": ""}, {**base, "applies": "nope"},
                {**base, "choice": "x"},
                {**base, "choice": "x", "options": [{"id": "a", "label": "A"}],
                 "applies": "update_check_on"}):
        with pytest.raises(ValueError):
            un.parse({"note": [bad]})
    with pytest.raises(ValueError):
        un.parse({"note": [base, base]})


def test_a_new_install_shows_nothing(tmp_path, notes, monkeypatch):
    path = str(tmp_path / "a.db")
    start(path, "0.53.0", monkeypatch)
    assert titles(path) == []
    with db.connect(path) as conn:
        assert db.get_state(conn, un.STATE_KEY) is None


def test_an_upgrade_lists_every_release_crossed(tmp_path, notes, monkeypatch):
    path = str(tmp_path / "a.db")
    start(path, "0.50.0", monkeypatch)
    start(path, "0.52.0", monkeypatch)
    # (0.50.0, 0.52.0]: not the 0.50.0 note, not the 0.53.0 one; B's check hides it
    assert titles(path) == ["A", "C"]
    with db.connect(path) as conn:
        assert json.loads(db.get_state(conn, un.STATE_KEY))["from"] == "0.50.0"
    start(path, "0.53.0", monkeypatch)
    assert titles(path) == ["A", "C", "Late"]


def test_a_restart_and_a_step_back_add_nothing(tmp_path, notes, monkeypatch):
    path = str(tmp_path / "a.db")
    start(path, "0.50.0", monkeypatch)
    start(path, "0.52.0", monkeypatch)
    with db.connect(path) as conn:
        conn.execute("DELETE FROM review_items")
    start(path, "0.52.0", monkeypatch)
    start(path, "0.51.0", monkeypatch)      # back: the record stays at 0.52.0
    start(path, "0.52.0", monkeypatch)
    assert titles(path) == []


def test_a_damaged_record_lists_no_release_and_says_so(tmp_path, notes, monkeypatch, caplog):
    path = str(tmp_path / "a.db")
    start(path, "0.50.0", monkeypatch)
    start(path, "0.51.0", monkeypatch, recorded="gar\nbage")
    assert titles(path) == ["The database's release record was damaged"]
    [line] = [r.getMessage() for r in caplog.records]
    assert "can't be read" in line and "0.51.0" in line and "\n" not in line
    with db.connect(path) as conn:
        assert db.get_state(conn, un.STATE_KEY) is None         # no upgrade, so no report
        assert release.recorded_release(conn) == "0.51.0"       # and it is whole again
    start(path, "0.51.0", monkeypatch)
    assert len(titles(path)) == 1 and len(caplog.records) == 1


def test_dismissing_persists_and_the_note_does_not_return(tmp_path, notes, monkeypatch):
    path = str(tmp_path / "a.db")
    start(path, "0.50.0", monkeypatch)
    start(path, "0.51.0", monkeypatch)
    with db.connect(path) as conn:
        item = review.active(conn)[0]
        assert review.dismiss(conn, item["id"]) and not review.dismiss(conn, item["id"])
        assert not review.add(conn, f"upgrade-note:{NOTES[1]['id']}", "confirm", "A", "b")
    assert titles(path) == []


def test_the_applies_check_is_evaluated_when_listed(tmp_path, notes, monkeypatch):
    path = str(tmp_path / "a.db")
    start(path, "0.50.0", monkeypatch)
    start(path, "0.52.0", monkeypatch)
    monkeypatch.setitem(un.CHECKS, "never", lambda conn, settings: True)
    assert "B" in titles(path)
    monkeypatch.setitem(un.CHECKS, "never", lambda conn, settings: 1 / 0)
    assert "B" in titles(path)      # a broken check never hides a note


def test_a_behavior_waits_for_a_choice(tmp_path, notes, monkeypatch):
    path = str(tmp_path / "a.db")
    start(path, "0.50.0", monkeypatch)
    with db.connect(path) as conn:
        assert not review.waiting(conn, "new-behavior")     # no item: on
    start(path, "0.52.0", monkeypatch)
    with db.connect(path) as conn:
        item = next(i for i in review.active(conn) if i["choice"])
        assert review.waiting(conn, "new-behavior") and review.chosen(conn, "new-behavior") is None
        assert not review.dismiss(conn, item["id"])         # only a choice closes it
        assert review.choose(conn, item["id"], "nope") is None
        assert review.choose(conn, item["id"], "on") == "new-behavior"
        assert review.choose(conn, item["id"], "off") is None
        assert not review.waiting(conn, "new-behavior")
        assert review.chosen(conn, "new-behavior") == "on"


def test_the_store_takes_other_kinds(tmp_path):
    with db.connect(str(tmp_path / "a.db")) as conn:
        db.init(conn)
        assert review.add(conn, "report:1", "report", "Report", "details")
        with pytest.raises(ValueError):
            review.add(conn, "x", "bogus", "t", "b")
        assert [i["kind"] for i in review.active(conn)] == ["report"]


# --- Ops ----------------------------------------------------------------------

@pytest.fixture
def ops(clean_env, tmp_path, notes, monkeypatch):
    import patchbay.web as web
    path = str(tmp_path / "ops.db")
    clean_env.setenv("PATCHBAY_DB", path)
    start(path, "0.50.0", monkeypatch)
    start(path, "0.52.0", monkeypatch)
    return TestClient(web.app), path


def test_ops_lists_the_items_and_dismisses_one(ops):
    client, path = ops
    page = client.get("/ops").text
    assert "To review" in page and "<strong>A</strong>" in page
    assert "<strong>B</strong>" not in page and "Turn on" in page
    with db.connect(path) as conn:
        a = next(i for i in review.active(conn) if i["title"] == "A")
        c = next(i for i in review.active(conn) if i["title"] == "C")
    assert client.post("/ops/review/dismiss", json={"id": c["id"]}).status_code == 409
    assert client.post("/ops/review/dismiss", json={"id": a["id"]}).status_code == 200
    assert client.post("/ops/review/dismiss", json={"id": a["id"]}).status_code == 409
    assert client.post("/ops/review/dismiss", json={"id": "x"}).status_code == 400
    assert "<strong>A</strong>" not in client.get("/ops").text


def test_ops_choose_starts_the_behavior(ops):
    client, path = ops
    with db.connect(path) as conn:
        c = next(i for i in review.active(conn) if i["choice"])
    assert client.post("/ops/review/choose", json={"id": c["id"], "option": "x"}).status_code == 409
    assert client.post("/ops/review/choose", json={"id": c["id"]}).status_code == 400
    assert client.post("/ops/review/choose", json={"id": c["id"], "option": "off"}).status_code == 200
    with db.connect(path) as conn:
        assert not review.waiting(conn, "new-behavior")
        assert review.chosen(conn, "new-behavior") == "off"
    assert "Leave off" not in client.get("/ops").text


def test_the_update_check_note_follows_the_setting(clean_env, tmp_path):
    path = str(tmp_path / "x.db")
    clean_env.setenv("PATCHBAY_DB", path)
    check = un.CHECKS["update_check_on"]
    with db.connect(path) as conn:
        db.init(conn)
        s = load_settings()
        assert check(conn, s) is True
        assert check(conn, type("S", (), {"update_check": False})()) is False


def test_a_first_start_in_progress_is_not_an_upgrade(tmp_path, notes, monkeypatch):
    """Tables but no record and no devices (web and poller starting together,
    or a crash before the record) is still a new install."""
    path = str(tmp_path / "a.db")
    start(path, "0.52.0", monkeypatch)
    with db.connect(path) as conn:
        conn.execute("DELETE FROM app_state WHERE key = ?", (release.STATE_KEY,))
    start(path, "0.52.0", monkeypatch)
    assert titles(path) == []
