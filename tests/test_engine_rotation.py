"""Rotation of the monitoring engine's credentials from Ops (#353), as the
engine's script does it (images/monitor/setup.sh): the API token, with the
poller's acknowledgment before the old one goes, and the database password,
at a start, against a fake engine (tests/fake_engine.py). Each crash point
leaves a token and a password that work."""

import json
import os
import re
import subprocess
import time

import pytest

from tests.test_engine_setup import Engine

NONCE = "0123456789abcdef0123456789abcdef"
OTHER = "fedcba9876543210fedcba9876543210"


@pytest.fixture
def engine(tmp_path):
    e = Engine(tmp_path)
    rc, out = e.run()           # the first start: account, token, link file
    assert rc == 0, out
    return e


def ask(e, kind, nonce=NONCE, **extra):
    doc = {"format": 1, "rotate": kind, "nonce": nonce, "requested": "2026-12-13T05:00:00Z",
           **extra}
    (e.requests / f"{kind}.json").write_text(json.dumps(doc))


def ack(e, token_id):
    (e.requests / "monitor-token-ack.json").write_text(json.dumps(
        {"format": 1, "token_id": token_id, "acknowledged": "2026-12-13T05:01:00Z"}))


def state(e, kind):
    f = e.link_dir / f"{kind}-state.json"
    return json.loads(f.read_text()) if f.exists() else None


def token_ids(e):
    return sorted(t["id"] for t in e.load()["tokens"])


def no_secret(e, out):
    s = e.load()
    for t in s["tokens"]:
        assert t["secret"] not in out
    for pw in [s["db_password"], "db-pw-0123", *s.get("history", [])]:
        assert pw not in out


# --- the API token -----------------------------------------------------------

def test_no_request_means_nothing_to_do(engine):
    rc, out = engine.run("rotate-token")
    assert rc == 0 and engine.lnms_calls() == []
    assert state(engine, "monitor-token") is None


def test_a_rotation_keeps_the_old_token_until_the_poller_acknowledges(engine):
    old = engine.fields()["token_id"]
    ask(engine, "monitor-token")
    rc, out = engine.run("rotate-token")
    assert rc == 0, out
    new = engine.fields()["token_id"]
    assert new != old and token_ids(engine) == [old, new]       # both work
    st = state(engine, "monitor-token")
    assert (st["nonce"], st["state"], st["token_id"]) == (NONCE, "waiting", new)
    assert st["format"] == 1 and st["rotate"] == "monitor-token"
    f = engine.link_dir / "monitor-token-state.json"
    assert f.stat().st_mode & 0o777 == 0o400
    assert engine.load()["owners"][str(f.stat().st_ino)] == "10001 10001"
    no_secret(engine, out)

    # no acknowledgment, or one for the old token: nothing is revoked
    engine.run("rotate-token")
    ack(engine, old)
    engine.run("rotate-token")
    assert token_ids(engine) == [old, new]
    assert not any(c[0] == "api:token-revoke" for c in engine.lnms_calls())

    ack(engine, new)
    rc, out = engine.run("rotate-token")
    assert rc == 0, out
    assert token_ids(engine) == [new]
    assert ["api:token-revoke", "patchbay", str(old)] in engine.lnms_calls()
    st = state(engine, "monitor-token")
    assert (st["state"], st["token_id"]) == ("done", new)
    assert "rotated the API token" in out
    no_secret(engine, out)

    # done: a later look changes nothing
    engine.run("rotate-token")
    assert engine.lnms_calls() == [] and engine.fields()["token_id"] == new


def test_a_token_made_before_a_stop_is_revoked_with_the_old_one(engine):
    """A stop after api:token-create, before the link file: the engine has a
    token that nothing reads. The next look makes another and writes it."""
    old = engine.fields()["token_id"]
    s = engine.load()
    s["next"] += 1
    s["tokens"].append({"id": s["next"], "uid": s["users"][0]["user_id"], "secret": "Orphan" * 6})
    engine.save(s)
    ask(engine, "monitor-token")
    engine.run("rotate-token")
    new = engine.fields()["token_id"]
    assert len(token_ids(engine)) == 3
    ack(engine, new)
    engine.run("rotate-token")
    assert token_ids(engine) == [new] and old != new


def test_a_stop_after_the_link_file_leaves_two_working_tokens(engine):
    """A stop after the link file, before the state file: the next look
    starts again from the link file's token, which works, and the poller's
    acknowledgment of the last one ends it."""
    old = engine.fields()["token_id"]
    ask(engine, "monitor-token")
    engine.run("rotate-token")
    (engine.link_dir / "monitor-token-state.json").unlink()
    engine.run("rotate-token")
    newest = engine.fields()["token_id"]
    assert len(token_ids(engine)) == 3 and old in token_ids(engine)
    ack(engine, newest)
    engine.run("rotate-token")
    assert token_ids(engine) == [newest]


def test_a_new_request_while_waiting_replaces_the_new_token_too(engine):
    old = engine.fields()["token_id"]
    ask(engine, "monitor-token")
    engine.run("rotate-token")
    first = engine.fields()["token_id"]
    ask(engine, "monitor-token", nonce=OTHER)
    engine.run("rotate-token")
    second = engine.fields()["token_id"]
    assert token_ids(engine) == [old, first, second]
    ack(engine, first)              # an acknowledgment of a token that isn't the link file's
    engine.run("rotate-token")
    assert token_ids(engine) == [old, first, second]
    ack(engine, second)
    engine.run("rotate-token")
    assert token_ids(engine) == [second]
    assert state(engine, "monitor-token")["nonce"] == OTHER


def test_a_start_that_replaced_the_token_is_followed(engine):
    """While waiting, a start found the link file's token refused and made a
    new one: the acknowledgment of that one ends the rotation."""
    ask(engine, "monitor-token")
    engine.run("rotate-token")
    new = engine.fields()["token_id"]
    s = engine.load()
    s["tokens"] = [t for t in s["tokens"] if t["id"] != new]    # someone revoked it
    engine.save(s)
    engine.run()                    # the next start replaces it
    newer = engine.fields()["token_id"]
    ack(engine, newer)
    engine.run("rotate-token")
    st = state(engine, "monitor-token")
    assert (st["state"], st["token_id"]) == ("done", newer)
    assert token_ids(engine) == [newer]


def test_nothing_is_revoked_while_the_new_token_doesnt_answer(engine):
    ask(engine, "monitor-token")
    engine.run("rotate-token")
    ack(engine, engine.fields()["token_id"])
    engine.edit(api="error")
    engine.run("rotate-token")
    assert len(token_ids(engine)) == 2
    assert state(engine, "monitor-token")["state"] == "waiting"


def test_without_a_link_file_the_rotation_fails_with_a_reason(engine):
    engine.link.unlink()
    ask(engine, "monitor-token")
    engine.run("rotate-token")
    st = state(engine, "monitor-token")
    assert st["state"] == "failed" and "setup didn't finish" in st["reason"]
    assert not any(c[0] == "api:token-create" for c in engine.lnms_calls())


def test_a_foreign_account_fails_the_rotation(engine):
    s = engine.load()
    s["users"].append({"user_id": 9, "username": "patchbay", "auth_type": "ldap", "descr": ""})
    engine.save(s)
    ask(engine, "monitor-token")
    engine.run("rotate-token")
    assert state(engine, "monitor-token")["state"] == "failed"
    assert not any(c[0] == "api:token-create" for c in engine.lnms_calls())


def test_a_failed_token_command_fails_the_rotation(engine):
    old = engine.fields()["token_id"]
    engine.edit(fail="api:token-create")
    ask(engine, "monitor-token")
    rc, out = engine.run("rotate-token")
    assert state(engine, "monitor-token")["state"] == "failed"
    assert engine.fields()["token_id"] == old
    assert "Leakedsecret" not in out


BAD_REQUESTS = [
    {"format": 2, "rotate": "monitor-token", "nonce": NONCE, "requested": "2026-12-13T05:00:00Z"},
    {"format": True, "rotate": "monitor-token", "nonce": NONCE, "requested": "2026-12-13T05:00:00Z"},
    {"format": 1, "rotate": "monitor-db-password", "nonce": NONCE,
     "requested": "2026-12-13T05:00:00Z"},
    {"format": 1, "rotate": "monitor-token", "nonce": "$(reboot)", "requested": "2026-12-13T05:00:00Z"},
    {"format": 1, "rotate": "monitor-token", "nonce": NONCE.upper(), "requested": "2026-12-13T05:00:00Z"},
    {"format": 1, "rotate": "monitor-token", "nonce": NONCE, "requested": "soon"},
    {"format": 1, "rotate": "monitor-token", "nonce": NONCE},
    ["format", 1],
]


@pytest.mark.parametrize("doc", BAD_REQUESTS)
def test_a_request_that_isnt_format_1_is_ignored(engine, doc):
    (engine.requests / "monitor-token.json").write_text(json.dumps(doc))
    rc, out = engine.run("rotate-token")
    assert rc == 0 and engine.lnms_calls() == []
    assert state(engine, "monitor-token") is None


@pytest.mark.parametrize("raw", [
    # a repeated key, and a file past 4 KiB
    '{"format": 1, "rotate": "monitor-token", "nonce": "%s", "nonce": "%s", '
    '"requested": "2026-12-13T05:00:00Z"}' % (NONCE, OTHER),
    '{"format": 1, "rotate": "monitor-token", "nonce": "%s", "requested": '
    '"2026-12-13T05:00:00Z", "pad": "%s"}' % (NONCE, "x" * 5000),
    "not json", ""])
def test_a_malformed_request_is_ignored(engine, raw):
    (engine.requests / "monitor-token.json").write_text(raw)
    engine.run("rotate-token")
    assert engine.lnms_calls() == [] and state(engine, "monitor-token") is None


def test_a_link_or_a_fifo_in_place_of_a_request_is_ignored(engine, tmp_path):
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps({"format": 1, "rotate": "monitor-token", "nonce": NONCE,
                                  "requested": "2026-12-13T05:00:00Z"}))
    (engine.requests / "monitor-token.json").symlink_to(target)
    engine.run("rotate-token")
    assert engine.lnms_calls() == []
    (engine.requests / "monitor-token.json").unlink()
    os.mkfifo(engine.requests / "monitor-token.json")
    rc, _ = engine.run("rotate-token", timeout=10)      # never blocks on the fifo
    assert rc == 0 and engine.lnms_calls() == []


def test_unknown_keys_in_a_request_are_ignored(engine):
    """A minor release may add keys: the request still counts."""
    ask(engine, "monitor-token", later="a key from a later minor")
    engine.run("rotate-token")
    assert state(engine, "monitor-token")["state"] == "waiting"


def test_an_acknowledgment_that_isnt_format_1_revokes_nothing(engine):
    ask(engine, "monitor-token")
    engine.run("rotate-token")
    new = engine.fields()["token_id"]
    for doc in [{"format": 1, "token_id": str(new)}, {"format": 2, "token_id": new},
                {"format": 1, "token_id": True}]:
        (engine.requests / "monitor-token-ack.json").write_text(json.dumps(doc))
        engine.run("rotate-token")
        assert len(token_ids(engine)) == 2


def test_serve_rotates_in_the_background(engine):
    """`start` is what the engine's container runs: setup, then a look at
    the requests folder every few seconds."""
    p = subprocess.Popen(["sh", str(engine.script), "start"], env=engine.env, text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        old = engine.fields()["token_id"]
        ask(engine, "monitor-token")
        end = time.time() + 60         # generous: other suites share the CPU
        while (state(engine, "monitor-token") or {}).get("state") != "waiting":
            assert time.time() < end and p.poll() is None
            time.sleep(0.1)
        ack(engine, engine.fields()["token_id"])
        while state(engine, "monitor-token")["state"] != "done":
            assert time.time() < end and p.poll() is None
            time.sleep(0.1)
        assert old not in token_ids(engine)
    finally:
        p.terminate()
        out, _ = p.communicate(timeout=10)
    assert p.returncode == 143, out
    no_secret(engine, out)


def test_a_stop_between_two_sleeps_still_exits_143(engine):
    """The stop trap killed the last sleeper, a process that had finished by
    then whenever the stop landed during a step; under `set -e` the failed
    kill ended the script with status 1 instead of 143."""
    p = subprocess.Popen(["sh", str(engine.script), "start"], env=engine.env, text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        end = time.time() + 60
        ask(engine, "monitor-token")
        while (state(engine, "monitor-token") or {}).get("state") != "waiting":
            assert time.time() < end and p.poll() is None
            time.sleep(0.05)                       # a first step: from the second, the last sleeper is a finished one
        # the next step takes 2 seconds; a file, since the state is being saved by
        # the loop's commands, and an edit of it would race their saves
        (engine.tmp / "slow-command").write_text("api:token-create")
        ask(engine, "monitor-token", nonce="b" * 32)
        while not any(c[:2] == ["lnms", "api:token-create"] for c in engine.load()["calls"][-3:]):
            assert time.time() < end and p.poll() is None
            time.sleep(0.02)
    finally:
        p.terminate()
        out, _ = p.communicate(timeout=20)
    assert p.returncode == 143, out


def test_no_requests_volume_turns_rotation_off(engine):
    engine.mount_requests(None)       # the image has the folder either way (#671)
    rc, out = engine.run("rotate-token")
    assert rc == 0 and "rotation from Ops is off" in out


# --- the database password ---------------------------------------------------

def db(e):
    return e.load()["db_password"]


def test_a_start_without_a_request_changes_nothing(engine):
    rc, out = engine.run("rotate-db")
    assert rc == 0 and out == ""
    assert engine.load()["calls"] == []


def test_a_start_changes_the_password_when_patchbay_asked(engine):
    ask(engine, "monitor-db-password")
    rc, out = engine.run("rotate-db")
    assert rc == 0, out
    new = engine.pw.read_text()
    assert re.fullmatch(r"[0-9a-f]{32}", new) and new == db(engine) != "db-pw-0123"
    assert not (engine.tmp / "pw.next").exists()
    assert engine.pw.stat().st_mode & 0o777 == 0o600
    st = state(engine, "monitor-db-password")
    assert (st["nonce"], st["state"]) == (NONCE, "done")
    assert "changed the engine's database password" in out
    no_secret(engine, out)
    # done: the next start changes nothing
    engine.run("rotate-db")
    assert engine.pw.read_text() == new
    assert not any(c[0] == "php" for c in engine.load()["calls"])


def test_the_new_password_file_keeps_the_owner(engine):
    ask(engine, "monitor-db-password")
    s = engine.load()
    s["owners"][str(engine.pw.stat().st_ino)] = "10001 10001"
    engine.save(s)
    engine.run("rotate-db")
    assert ["chown", "10001:10001", "pw.next.tmp"] in engine.load()["calls"]


@pytest.mark.parametrize("mode,reason", [
    ("refuse", "refused the change (error 1044)"),
    ("revert", "set the old one back")])
def test_a_refused_or_unchecked_change_keeps_the_old_password(engine, mode, reason):
    engine.edit(php=mode)
    ask(engine, "monitor-db-password")
    rc, out = engine.run("rotate-db")
    assert rc == 0
    assert engine.pw.read_text() == "db-pw-0123" == db(engine)
    assert not (engine.tmp / "pw.next").exists()
    st = state(engine, "monitor-db-password")
    assert st["state"] == "failed" and reason in st["reason"]
    no_secret(engine, out)


def test_a_stop_before_the_change_keeps_the_old_password(engine):
    """The new password is beside the file, and the database never got it:
    the file's password works, so the script removes the new one."""
    engine.edit(php="die-before")
    ask(engine, "monitor-db-password")
    engine.run("rotate-db")
    # the same run finds the database on the old password
    assert engine.pw.read_text() == "db-pw-0123" == db(engine)
    assert not (engine.tmp / "pw.next").exists()
    assert state(engine, "monitor-db-password")["state"] == "failed"


def test_a_stop_right_after_the_change_keeps_the_new_password(engine):
    engine.edit(php="die-after")
    ask(engine, "monitor-db-password")
    rc, out = engine.run("rotate-db")
    assert rc == 0, out
    assert engine.pw.read_text() == db(engine) != "db-pw-0123"
    assert state(engine, "monitor-db-password")["state"] == "done"


def test_a_start_after_a_stop_between_the_change_and_the_rename_keeps_the_new_one(engine):
    """The container stopped after SET PASSWORD and before the rename: the
    database takes db-password.next, and the next start renames it."""
    new = "a" * 32
    (engine.tmp / "pw.next").write_text(new)
    engine.edit(db_password=new)
    (engine.link_dir / "monitor-db-password-state.json").write_text(json.dumps(
        {"format": 1, "rotate": "monitor-db-password", "nonce": NONCE, "state": "in-progress",
         "reason": "", "at": "2026-12-13T05:00:00Z"}))
    ask(engine, "monitor-db-password")
    rc, out = engine.run("rotate-db")
    assert rc == 0, out
    assert engine.pw.read_text() == new and not (engine.tmp / "pw.next").exists()
    assert state(engine, "monitor-db-password")["state"] == "done"
    assert not any(c[0] == "php" for c in engine.load()["calls"])   # not changed twice
    assert "finished a database password change that a stop cut off" in out
    no_secret(engine, out)


def test_a_start_after_a_stop_before_the_change_removes_the_next_file(engine):
    (engine.tmp / "pw.next").write_text("b" * 32)
    rc, out = engine.run("rotate-db")
    assert rc == 0
    assert engine.pw.read_text() == "db-pw-0123" == db(engine)
    assert not (engine.tmp / "pw.next").exists()


def test_a_database_that_doesnt_answer_changes_nothing(engine):
    ask(engine, "monitor-db-password")
    engine.edit(db="down")
    rc, out = engine.run("rotate-db")
    assert rc == 0
    assert engine.pw.read_text() == "db-pw-0123"
    assert not (engine.tmp / "pw.next").exists()
    st = state(engine, "monitor-db-password")
    assert st["state"] == "waiting" and "next start tries again" in st["reason"]
    # the next start, with the database up, applies it
    engine.edit(db="up")
    engine.run("rotate-db")
    assert state(engine, "monitor-db-password")["state"] == "done"
    assert engine.pw.read_text() == db(engine) != "db-pw-0123"


def test_with_both_files_and_no_database_both_stay(engine):
    (engine.tmp / "pw.next").write_text("c" * 32)
    engine.edit(db="down")
    engine.run("rotate-db")
    assert (engine.tmp / "pw.next").read_text() == "c" * 32
    assert engine.pw.read_text() == "db-pw-0123"


def test_a_new_request_after_a_done_one_changes_it_again(engine):
    ask(engine, "monitor-db-password")
    engine.run("rotate-db")
    first = engine.pw.read_text()
    ask(engine, "monitor-db-password", nonce=OTHER)
    engine.run("rotate-db")
    assert engine.pw.read_text() not in (first, "db-pw-0123")
    assert state(engine, "monitor-db-password")["nonce"] == OTHER


def test_setup_reads_the_new_password_after_a_change(engine):
    ask(engine, "monitor-db-password")
    engine.run("rotate-db")
    rc, out = engine.run()
    assert rc == 0 and "the API token works" in out


# --- the dispatcher's container ----------------------------------------------

def test_the_dispatcher_waits_for_a_change_under_way(engine):
    engine.edit(config={"service_discovery_frequency": "3600"})
    nxt = engine.tmp / "pw.next"
    nxt.write_text("d" * 32)
    p = subprocess.Popen(["sh", str(engine.script), "wait"], env=engine.env, text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    time.sleep(0.5)
    assert p.poll() is None, "the dispatcher must wait"
    nxt.unlink()
    out, _ = p.communicate(timeout=10)
    assert p.returncode == 0 and "finish changing its database password" in out


def test_the_dispatcher_starts_anyway_after_its_wait_for_a_change(engine):
    engine.edit(config={"service_discovery_frequency": "3600"})
    (engine.tmp / "pw.next").write_text("d" * 32)
    rc, out = engine.run("wait")
    assert rc == 0 and "starting with the password file as it is" in out


def test_the_watch_restarts_the_dispatcher_when_the_password_changes(engine):
    p = subprocess.Popen(["sh", str(engine.script), "watch"], env=engine.env, text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        time.sleep(0.5)
        assert not engine.halted.exists()
        # a change under way: no restart yet
        new = "e" * 32
        (engine.tmp / "pw.next").write_text(new)
        engine.edit(db_password=new)
        os.replace(engine.tmp / "pw.next", engine.pw)
        out, _ = p.communicate(timeout=10)
    finally:
        if p.poll() is None:
            p.kill()
    assert engine.halted.read_text() == "halt\n"
    assert "restarting this container" in out


def test_the_watch_waits_while_the_new_password_doesnt_work(engine):
    p = subprocess.Popen(["sh", str(engine.script), "watch"], env=engine.env, text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        time.sleep(0.3)
        engine.pw.write_text("f" * 32)          # the database doesn't take it
        time.sleep(0.6)
        assert not engine.halted.exists() and p.poll() is None
    finally:
        p.kill()
        p.communicate(timeout=10)


def test_serve_marks_a_database_request_as_waiting_for_a_start(engine):
    ask(engine, "monitor-db-password")
    p = subprocess.Popen(["sh", str(engine.script), "start"], env=engine.env, text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        end = time.time() + 15
        while (state(engine, "monitor-db-password") or {}).get("state") != "waiting":
            assert time.time() < end and p.poll() is None
            time.sleep(0.1)
        assert engine.pw.read_text() == "db-pw-0123"     # nothing changes before a start
    finally:
        p.terminate()
        p.communicate(timeout=10)
    # the next start applies it
    engine.run("rotate-db")
    assert state(engine, "monitor-db-password")["state"] == "done"


def test_the_dispatcher_waits_while_a_request_waits_for_the_engines_start(engine):
    # a wait that a slow machine can't outlast
    engine.script.write_text(engine.script.read_text().replace("rotate_wait_s=8 ", "rotate_wait_s=120 "))
    engine.edit(config={"service_discovery_frequency": "3600"})
    (engine.link_dir / "monitor-db-password-state.json").write_text(json.dumps(
        {"format": 1, "rotate": "monitor-db-password", "nonce": NONCE, "state": "waiting",
         "reason": "", "at": "2026-12-13T05:00:00Z"}))
    ask(engine, "monitor-db-password")
    p = subprocess.Popen(["sh", str(engine.script), "wait"], env=engine.env, text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    time.sleep(0.5)
    assert p.poll() is None, "the dispatcher must wait for the engine's start"
    rc, out = engine.run("rotate-db", timeout=120)     # the engine's container starts
    assert rc == 0, out
    out, _ = p.communicate(timeout=60)
    assert p.returncode == 0 and "starting with the password file as it is" not in out


def test_a_change_removes_the_engines_cached_config(engine):
    """Upstream migrates with the config that the last start cached, password
    included: a cache from before the change would fail every start."""
    cache = engine.tmp / "config.php"
    cache.write_text("<?php return ['password' => 'db-pw-0123'];")
    old = time.time() - 60
    os.utime(cache, (old, old))
    os.utime(engine.pw, (old - 60, old - 60))
    rc, out = engine.run("rotate-db")          # no change: the cache stays
    assert rc == 0 and cache.exists()
    ask(engine, "monitor-db-password")
    rc, out = engine.run("rotate-db")
    assert rc == 0, out
    assert not cache.exists()


def test_a_cached_config_older_than_the_password_file_is_removed(engine):
    """The check at every start, for a password file that changed without
    this start's rotation."""
    cache = engine.tmp / "config.php"
    cache.write_text("<?php")
    old = time.time() - 60
    os.utime(cache, (old, old))
    rc, out = engine.run("rotate-db")
    assert rc == 0 and not cache.exists() and "removed the engine's cached config" in out


def test_a_start_after_a_cut_off_change_removes_the_cached_config(engine):
    cache = engine.tmp / "config.php"
    cache.write_text("<?php")
    old = time.time() - 60
    os.utime(cache, (old, old))
    new = "a" * 32
    (engine.tmp / "pw.next").write_text(new)
    engine.edit(db_password=new)
    rc, out = engine.run("rotate-db")
    assert rc == 0, out
    assert engine.pw.read_text() == new and not cache.exists()


def test_rotate_db_by_hand_on_a_running_engine_changes_nothing(engine):
    """Upstream read the password at the start: a change now would cut the
    running engine off from its database."""
    ask(engine, "monitor-db-password")
    p = subprocess.run(["sh", str(engine.script), "rotate-db"], env=engine.env, text=True,
                       capture_output=True, timeout=30)
    rc, out = p.returncode, p.stdout + p.stderr
    assert rc == 0 and "runs only from the startup script" in out
    cache = engine.tmp / "config.php"
    cache.write_text("<?php")
    os.utime(cache, (time.time() - 60, time.time() - 60))
    subprocess.run(["sh", str(engine.script), "rotate-db"], env=engine.env, timeout=30)
    assert cache.exists()          # upstream runs with it: left alone
    assert engine.pw.read_text() == "db-pw-0123" == db(engine)
    assert not any(c[0] == "php" for c in engine.load()["calls"])


def test_the_watch_compares_with_the_file_as_upstream_read_it(engine):
    """The startup script hashes the file before upstream starts: a change
    that landed before the watch began still restarts the dispatcher."""
    before = subprocess.run(["cksum"], stdin=engine.pw.open(), capture_output=True,
                            text=True).stdout.strip()
    new = "e" * 32
    engine.edit(db_password=new)
    engine.pw.write_text(new)
    p = subprocess.Popen(["sh", str(engine.script), "watch", before], env=engine.env, text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    out, _ = p.communicate(timeout=20)
    assert engine.halted.read_text() == "halt\n" and "restarting this container" in out


def _refused_during_a_rotation(engine, request):
    """A rotation waits; the link file's token is refused; setup runs.
    `request` changes the request file first: None removes it."""
    old = engine.fields()["token_id"]
    ask(engine, "monitor-token")
    engine.run("rotate-token")
    new = engine.fields()["token_id"]
    if request is None:
        (engine.requests / "monitor-token.json").unlink()
    elif request != NONCE:
        ask(engine, "monitor-token", nonce=request)
    s = engine.load()
    s["tokens"] = [t for t in s["tokens"] if t["id"] != new]
    engine.save(s)
    rc, out = engine.run()
    assert rc == 0, out
    no_secret(engine, out)
    return old, engine.fields()["token_id"], out


@pytest.mark.parametrize("request_nonce", [None, OTHER])
def test_a_refused_token_with_no_live_request_revokes_the_others(engine, request_nonce):
    """A waiting state without a matching request waits for nothing (#406)."""
    old, newer, out = _refused_during_a_rotation(engine, request_nonce)
    assert token_ids(engine) == [newer]
    assert "earlier tokens stay" not in out


def test_a_refused_token_while_a_rotation_waits_keeps_the_others(engine):
    """Setup's 401 path (#406): the rotation revokes the earlier tokens, once
    patchbay has acknowledged the token in the link file."""
    old, newer, out = _refused_during_a_rotation(engine, NONCE)
    assert token_ids(engine) == sorted([old, newer])
    assert "earlier tokens stay" in out
    assert state(engine, "monitor-token")["state"] == "waiting"
    ack(engine, newer)
    engine.run("rotate-token")
    assert token_ids(engine) == [newer]
    assert state(engine, "monitor-token")["state"] == "done"

# --- a database on another password (#404) -----------------------------------

def db_state(e):
    f = e.link_dir / "monitor-db-state.json"
    return json.loads(f.read_text()) if f.exists() else None


def restore_old_dbdata(e, password="restored-old-pw"):
    """A dbdata from another time: the database takes another password than
    the file's."""
    e.edit(db_password=password)


def test_a_database_that_takes_the_password_writes_nothing(engine):
    rc, out = engine.run("check-db")
    assert rc == 0 and out == ""
    assert db_state(engine) is None
    assert [c for c in engine.load()["calls"] if c[0] != "sql"] == []


def test_a_database_that_refuses_the_password_says_so_for_ops(engine):
    restore_old_dbdata(engine)
    rc, out = engine.run("check-db")
    assert rc == 0, out
    st = db_state(engine)
    assert st["format"] == 1 and st["state"] == "refused" and re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", st["at"])
    assert sorted(st) == ["at", "format", "state"]
    f = engine.link_dir / "monitor-db-state.json"
    assert f.stat().st_mode & 0o777 == 0o400
    assert engine.load()["owners"][str(f.stat().st_ino)] == "10001 10001"
    assert "refuses the password in engine-secrets: Ops shows" in out
    # nothing changes a password, and nothing else is kept
    assert engine.pw.read_text() == "db-pw-0123" and db(engine) == "restored-old-pw"
    assert not any(c[0] == "php" for c in engine.load()["calls"])
    assert sorted(p.name for p in engine.tmp.glob("pw*")) == ["pw"]
    no_secret(engine, out)
    assert "restored-old-pw" not in out

    # the reset from Ops: the database takes the file's password again
    engine.edit(db_password="db-pw-0123")
    rc, out = engine.run("check-db")
    assert rc == 0 and db_state(engine) is None
    assert "takes the password in engine-secrets again" in out


def test_a_database_that_doesnt_answer_leaves_the_state_as_it_is(engine):
    restore_old_dbdata(engine)
    engine.run("check-db")
    engine.edit(db="down", db_password="db-pw-0123")
    rc, out = engine.run("check-db")
    assert rc == 0 and "couldn't reach the engine's database" in out
    assert db_state(engine)["state"] == "refused"


def test_a_start_skips_the_setup_while_the_database_refuses(tmp_path):
    from tests.test_engine_setup import Engine
    e = Engine(tmp_path)
    restore_old_dbdata(e)
    p = subprocess.Popen(["sh", str(e.script), "start"], env=e.env, text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        end = time.time() + 30
        while db_state(e) is None:
            assert time.time() < end and p.poll() is None
            time.sleep(0.1)
        time.sleep(0.5)
    finally:
        p.terminate()
        out, _ = p.communicate(timeout=10)
    assert "nothing set up at this start" in out
    assert e.lnms_calls() == [] and not e.link.exists()
    assert "to finish by hand" not in out      # the fallback can't help here


def test_a_rotation_waits_while_the_database_refuses(engine):
    restore_old_dbdata(engine)
    ask(engine, "monitor-db-password")
    started = time.time()
    rc, out = engine.run("rotate-db")
    assert rc == 0, out
    assert time.time() - started < 5            # a refusal isn't waited out
    st = state(engine, "monitor-db-password")
    assert st["state"] == "waiting" and "Ops shows how to set the database" in st["reason"]
    assert engine.pw.read_text() == "db-pw-0123" and not (engine.tmp / "pw.next").exists()
    assert not any(c[0] == "php" for c in engine.load()["calls"])
    # after the reset, the next start applies the request
    engine.edit(db_password="db-pw-0123")
    engine.run("rotate-db")
    assert state(engine, "monitor-db-password")["state"] == "done"


def test_both_files_stay_while_the_database_refuses_both(engine):
    restore_old_dbdata(engine)
    (engine.tmp / "pw.next").write_text("c" * 32)
    rc, out = engine.run("rotate-db")
    assert rc == 0 and "refuses both password files" in out
    assert (engine.tmp / "pw.next").read_text() == "c" * 32
    assert engine.pw.read_text() == "db-pw-0123"


def test_a_cut_off_change_isnt_a_refusal(engine):
    """A stop after SET PASSWORD, before the rename, and a database that the
    start's rotate-db couldn't reach: the database takes db-password.next,
    which the next start keeps. Ops mustn't offer a reset that undoes it."""
    new = "a" * 32
    (engine.tmp / "pw.next").write_text(new)
    engine.edit(db_password=new)
    rc, out = engine.run("check-db")
    assert rc == 0 and db_state(engine) is None
    assert "the next start finishes that change" in out
    no_secret(engine, out)


# --- the database refuses while a rotation is asked for (#424) ---------------

def say_refused(e):
    e.edit(db_password="restored-old-pw")
    e.run("check-db")
    assert db_state(e)["state"] == "refused"


def test_a_token_rotation_fails_with_the_reset_while_the_database_refuses(engine):
    old = engine.fields()["token_id"]
    say_refused(engine)
    ask(engine, "monitor-token")
    rc, out = engine.run("rotate-token")
    assert rc == 0, out
    st = state(engine, "monitor-token")
    assert (st["nonce"], st["state"]) == (NONCE, "failed")
    assert "run the reset on Ops" in st["reason"] and "token" not in st["reason"].lower()
    assert token_ids(engine) == [old] and engine.fields()["token_id"] == old
    assert not any(c[0].startswith("api:token") for c in engine.lnms_calls())
    no_secret(engine, out)
    # a failed request isn't tried again; after the reset, a new one works
    engine.edit(db_password="db-pw-0123")
    engine.run("check-db")
    assert db_state(engine) is None
    ask(engine, "monitor-token", nonce=OTHER)
    engine.run("rotate-token")
    assert state(engine, "monitor-token")["state"] == "waiting"


def test_a_waiting_token_rotation_stays_while_the_database_refuses(engine):
    ask(engine, "monitor-token")
    engine.run("rotate-token")
    before = state(engine, "monitor-token")
    say_refused(engine)
    ack(engine, before["token_id"])
    rc, out = engine.run("rotate-token")
    assert rc == 0 and state(engine, "monitor-token") == before
    assert not any(c[0] == "api:token-revoke" for c in engine.lnms_calls())


def test_the_dispatcher_doesnt_wait_while_the_database_refuses(engine):
    engine.edit(config={"service_discovery_frequency": "3600"})
    (engine.tmp / "pw.next").write_text("d" * 32)
    say_refused(engine)
    started = time.time()
    rc, out = engine.run("wait")
    assert rc == 0 and time.time() - started < 5
    assert "not waiting for a change" in out and "finish changing" not in out


def test_the_dispatcher_stops_waiting_when_the_engine_says_it_refuses(engine):
    engine.edit(config={"service_discovery_frequency": "3600"})
    (engine.tmp / "pw.next").write_text("d" * 32)
    p = subprocess.Popen(["sh", str(engine.script), "wait"], env=engine.env, text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    time.sleep(0.5)
    assert p.poll() is None
    say_refused(engine)
    out, _ = p.communicate(timeout=10)
    assert p.returncode == 0 and "not waiting for the change" in out
