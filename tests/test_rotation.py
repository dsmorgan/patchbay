"""Rotation of the monitoring engine's credentials from Ops (#353), on
patchbay's side: the request file, the poller's acknowledgment, the state on
Ops, and the history, which says only that a rotation happened."""

import hashlib
import html
import json
import os
import shutil
import sqlite3
import subprocess
import types

import pytest
from fastapi.testclient import TestClient

from patchbay import auth, db, poll, rotation, settings_store
from patchbay.config import load_settings

SAME = {"Origin": "http://testserver"}
TOKEN = "7|Linktokensecretlinktokensecret00"


@pytest.fixture()
def volumes(tmp_path, monkeypatch):
    requests, link = tmp_path / "requests", tmp_path / "link"
    requests.mkdir()
    link.mkdir()
    (link / "monitor.json").write_text(json.dumps({
        "format": 1, "role": "monitor", "engine": "librenms", "address": "http://monitor:8000",
        "account": "patchbay", "token_id": 7, "token": TOKEN, "created": "2026-12-13T04:00:00Z"}))
    monkeypatch.setattr(rotation, "REQUESTS_DIR", str(requests))
    monkeypatch.setattr(rotation, "LINK_DIR", str(link))
    return types.SimpleNamespace(requests=requests, link=link)


@pytest.fixture()
def conn(clean_env):
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        c.commit()
        yield c


def engine_says(volumes, kind, nonce, state, reason="", token_id=None):
    doc = {"format": 1, "rotate": kind, "nonce": nonce, "state": state, "reason": reason,
           "at": "2026-12-13T05:00:00Z"}
    if token_id is not None:
        doc["token_id"] = token_id
    (volumes.link / f"{kind}-state.json").write_text(json.dumps(doc))


def history(conn):
    return [(r[0], r[1], r[2]) for r in conn.execute(
        "SELECT who, setting, new FROM settings_history ORDER BY id")]


# --- the request file --------------------------------------------------------

@pytest.mark.parametrize("kind", [rotation.TOKEN, rotation.DB_PASSWORD])
def test_a_request_is_a_format_1_file_written_whole(volumes, conn, kind):
    nonce = rotation.ask(conn, kind, "operator")
    f = volumes.requests / f"{kind}.json"
    doc = json.loads(f.read_text())
    assert set(doc) == {"format", "rotate", "nonce", "requested"}
    assert doc["format"] == 1 and doc["rotate"] == kind and doc["nonce"] == nonce
    assert len(nonce) == 32 and int(nonce, 16) >= 0
    assert f.stat().st_mode & 0o777 == 0o600
    assert sorted(os.listdir(volumes.requests)) == [f"{kind}.json"]    # no temporary file
    assert rotation.status(kind)["state"] == "requested"


def test_a_request_replaces_the_last_one(volumes, conn):
    first = rotation.ask(conn, rotation.TOKEN, "operator")
    second = rotation.ask(conn, rotation.TOKEN, "operator")
    assert first != second
    assert json.loads((volumes.requests / "monitor-token.json").read_text())["nonce"] == second


def test_a_request_is_recorded_without_a_secret(volumes, conn):
    rotation.ask(conn, rotation.TOKEN, "operator")
    rotation.ask(conn, rotation.DB_PASSWORD, "operator")
    assert history(conn) == [
        ("operator", "engine_credential", json.dumps("the monitoring engine's API token: rotation requested")),
        ("operator", "engine_credential",
         json.dumps("the monitoring engine's database password: rotation requested"))]
    text = "\n".join(str(tuple(r)) for r in conn.execute("SELECT * FROM settings_history"))
    assert TOKEN.split("|")[1] not in text
    [line, *_] = settings_store.history(conn, 5)
    assert line["new"] == "the monitoring engine's database password: rotation requested"


def test_no_requests_volume_means_no_request(volumes, conn, monkeypatch):
    monkeypatch.setattr(rotation, "REQUESTS_DIR", str(volumes.requests / "missing"))
    with pytest.raises(rotation.Unavailable):
        rotation.ask(conn, rotation.TOKEN, "operator")
    assert history(conn) == []


def test_no_link_file_means_no_managed_engine(volumes, conn):
    (volumes.link / "monitor.json").unlink()
    assert not rotation.available() and rotation.view(True) is None
    with pytest.raises(rotation.Unavailable):
        rotation.ask(conn, rotation.TOKEN, "operator")


def test_a_failed_write_records_nothing(volumes, conn, monkeypatch):
    def broken(name, doc):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(rotation, "_write", broken)
    with pytest.raises(OSError):
        rotation.ask(conn, rotation.TOKEN, "operator")
    assert history(conn) == []


# --- what Ops shows ----------------------------------------------------------

def test_the_state_follows_the_engine_for_this_request_only(volumes, conn):
    assert rotation.status(rotation.TOKEN) is None
    nonce = rotation.ask(conn, rotation.TOKEN, "operator")
    # the engine's state for an earlier request doesn't count
    engine_says(volumes, rotation.TOKEN, "0" * 32, "done", token_id=5)
    assert rotation.status(rotation.TOKEN)["state"] == "requested"
    engine_says(volumes, rotation.TOKEN, nonce, "waiting", token_id=8)
    st = rotation.status(rotation.TOKEN)
    assert (st["state"], st["token_id"]) == ("waiting", 8)
    engine_says(volumes, rotation.TOKEN, nonce, "failed", reason="The engine couldn't.")
    assert rotation.status(rotation.TOKEN)["reason"] == "The engine couldn't."


@pytest.mark.parametrize("raw", [
    "not json", json.dumps({"format": 2, "rotate": "monitor-token", "nonce": "a" * 32,
                            "state": "done"}),
    json.dumps({"format": 1, "rotate": "monitor-token", "nonce": "a" * 32, "state": "hacked"}),
    "x" * 5000])
def test_a_state_file_that_isnt_format_1_is_ignored(volumes, conn, raw):
    rotation.ask(conn, rotation.TOKEN, "operator")
    (volumes.link / "monitor-token-state.json").write_text(raw)
    assert rotation.status(rotation.TOKEN)["state"] == "requested"


def test_a_file_nested_past_pythons_limits_reads_as_none(tmp_path):
    # the SNMP request's limit lets a file nest deeper than json.loads can go
    path = tmp_path / "deep.json"
    path.write_text("[" * 100_000 + "]" * 100_000)
    assert rotation._read(str(path), rotation.SNMP_MAX_BYTES) is None


# --- the poller's acknowledgment ---------------------------------------------

def settings_with(token):
    return types.SimpleNamespace(librenms_token=token)


def test_a_poll_with_the_link_files_token_acknowledges_it(volumes):
    assert rotation.acknowledge(settings_with(TOKEN)) == 7
    f = volumes.requests / "monitor-token-ack.json"
    doc = json.loads(f.read_text())
    assert set(doc) == {"format", "token_id", "acknowledged"}
    assert (doc["format"], doc["token_id"]) == (1, 7)
    assert f.stat().st_mode & 0o777 == 0o600
    assert TOKEN.split("|")[1] not in f.read_text()
    # once per token
    assert rotation.acknowledge(settings_with(TOKEN)) is None


def test_a_poll_with_another_token_acknowledges_nothing(volumes):
    """A source entry on Settings keeps the old token: the engine keeps both."""
    assert rotation.acknowledge(settings_with("6|Oldtokenoldtokenoldtoken")) is None
    assert rotation.acknowledge(settings_with(None)) is None
    assert not (volumes.requests / "monitor-token-ack.json").exists()


def test_no_requests_volume_means_no_acknowledgment(volumes, monkeypatch):
    monkeypatch.setattr(rotation, "REQUESTS_DIR", str(volumes.requests / "missing"))
    assert rotation.acknowledge(settings_with(TOKEN)) is None


def test_the_poll_acknowledges_after_librenms_lands(volumes, conn):
    class Collector:
        def collect(self, settings, conn):
            return "1 devices"
    s = load_settings()
    s = s.__class__(**{**s.__dict__, "librenms_url": "http://monitor:8000",
                       "librenms_token": TOKEN, "librenms_pin_ips": "off"})
    report = poll.Report()
    poll.run_cycle(conn, s, {"librenms": Collector()}, report, configured=["librenms"], full=True)
    assert "[ok]   librenms: acknowledged the engine's API token (id 7)" in report.lines
    assert json.loads((volumes.requests / "monitor-token-ack.json").read_text())["token_id"] == 7


def test_a_failed_librenms_poll_acknowledges_nothing(volumes, conn):
    class Collector:
        def collect(self, settings, conn):
            raise RuntimeError("401")
    s = load_settings()
    s = s.__class__(**{**s.__dict__, "librenms_url": "http://monitor:8000",
                       "librenms_token": TOKEN, "librenms_pin_ips": "off"})
    poll.run_cycle(conn, s, {"librenms": Collector()}, poll.Report(),
                   configured=["librenms"], full=True)
    assert not (volumes.requests / "monitor-token-ack.json").exists()


def test_an_acknowledgment_that_cant_be_written_warns(volumes, conn, monkeypatch):
    def broken(name, doc):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(rotation, "_write", broken)
    report = poll.Report()
    poll._acknowledge(settings_with(TOKEN), report)
    assert report.lines == ["[warn] librenms: couldn't acknowledge the engine's API token: "
                            "Permission denied"]


# --- the history of how a rotation ended -------------------------------------

def test_the_poll_records_each_ended_rotation_once(volumes, conn):
    nonce = rotation.ask(conn, rotation.TOKEN, "operator")
    engine_says(volumes, rotation.TOKEN, nonce, "waiting", token_id=8)
    rotation.record_outcomes(conn)
    assert len(history(conn)) == 1
    engine_says(volumes, rotation.TOKEN, nonce, "done", token_id=8)
    rotation.record_outcomes(conn)
    rotation.record_outcomes(conn)
    db_nonce = rotation.ask(conn, rotation.DB_PASSWORD, "operator")
    engine_says(volumes, rotation.DB_PASSWORD, db_nonce, "failed", reason="refused")
    rotation.record_outcomes(conn)
    conn.commit()
    assert history(conn)[1:] == [
        ("monitoring engine", "engine_credential", json.dumps("the monitoring engine's API token: rotated")),
        ("operator", "engine_credential",
         json.dumps("the monitoring engine's database password: rotation requested")),
        ("monitoring engine", "engine_credential",
         json.dumps("the monitoring engine's database password: rotation failed"))]


# --- the Ops page and its action ---------------------------------------------

@pytest.fixture()
def signed_in(clean_env, volumes):
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password("pw"))
    from patchbay import web
    with TestClient(web.app, follow_redirects=False) as c:
        c.cookies.set(auth.SESSION_COOKIE, auth.session_token(load_settings(), "operator"))
        yield c


def test_ops_rotates_the_token_from_a_signed_in_session(signed_in, volumes):
    page = signed_in.get("/ops").text
    assert 'id="engine-credentials"' in page and "Rotate the API token" in page
    assert "Not rotated from here yet." in page
    r = signed_in.post("/ops/rotate", data={"kind": "monitor-token"}, headers=SAME)
    assert r.status_code == 303
    assert r.headers["location"] == "/ops?rotated=monitor-token#engine-credentials"
    assert (volumes.requests / "monitor-token.json").exists()
    page = signed_in.get("/ops?rotated=monitor-token").text
    assert "Asked the monitoring engine for a new API token." in page
    assert "Requested" in page and TOKEN.split("|")[1] not in page


def test_ops_shows_the_restart_for_the_database_password(signed_in, volumes):
    r = signed_in.post("/ops/rotate", data={"kind": "monitor-db-password"}, headers=SAME)
    assert r.status_code == 303
    page = signed_in.get("/ops").text
    assert "docker compose restart monitor monitor-poller" in page
    assert "It applies at the engine&#39;s next start" in page \
        or "It applies at the engine's next start" in page


@pytest.mark.parametrize("state,text", [
    ("waiting", "waits for patchbay&#39;s poller"),
    ("done", "Rotated"),
    ("failed", "Failed")])
def test_ops_shows_the_engines_state(signed_in, volumes, state, text):
    signed_in.post("/ops/rotate", data={"kind": "monitor-token"}, headers=SAME)
    nonce = json.loads((volumes.requests / "monitor-token.json").read_text())["nonce"]
    engine_says(volumes, rotation.TOKEN, nonce, state, reason="The <b>engine</b> said so.",
                token_id=8)
    page = signed_in.get("/ops").text
    assert text.replace("&#39;", "'") in page.replace("&#39;", "'")
    assert "<b>engine</b>" not in page      # the engine's text is escaped


def test_the_action_is_refused_from_another_site(signed_in, volumes):
    r = signed_in.post("/ops/rotate", data={"kind": "monitor-token"})
    assert r.status_code == 403
    assert not (volumes.requests / "monitor-token.json").exists()


def test_the_action_refuses_an_unknown_kind(signed_in, volumes):
    r = signed_in.post("/ops/rotate", data={"kind": "../../etc/passwd"}, headers=SAME)
    assert r.status_code == 400
    assert os.listdir(volumes.requests) == []


def test_the_action_without_a_managed_engine_is_a_conflict(signed_in, volumes):
    (volumes.link / "monitor.json").unlink()
    r = signed_in.post("/ops/rotate", data={"kind": "monitor-token"}, headers=SAME)
    assert r.status_code == 409
    assert 'id="engine-credentials"' not in signed_in.get("/ops").text


@pytest.mark.parametrize("override", [False, True])
def test_with_sign_in_off_nobody_can_rotate(clean_env, volumes, override):
    if override:
        clean_env.setenv("PATCHBAY_OPEN_SOURCE_EDITING", "1")
    from patchbay import web
    with TestClient(web.app, follow_redirects=False) as c:
        r = c.post("/ops/rotate", data={"kind": "monitor-token"}, headers=SAME)
        assert r.status_code == 403
        page = c.get("/ops").text
    assert not (volumes.requests / "monitor-token.json").exists()
    assert "Rotation takes a signed-in session." in page and "Rotate the API token" not in page


def test_an_unwritable_request_folder_changes_nothing(signed_in, volumes, monkeypatch):
    def broken(name, doc):
        raise OSError(30, "Read-only file system")
    monkeypatch.setattr(rotation, "_write", broken)
    r = signed_in.post("/ops/rotate", data={"kind": "monitor-token"}, headers=SAME)
    assert r.status_code == 503 and "Read-only file system" in r.text
    with sqlite3.connect(load_settings().db_path) as c:
        assert c.execute("SELECT count(*) FROM settings_history WHERE setting = ?",
                         ("engine_credential",)).fetchone()[0] == 0


# --- a database on another password (#404) -----------------------------------

def db_refused(volumes, at="2026-12-13T05:00:00Z", **extra):
    (volumes.link / rotation.DB_STATE).write_text(json.dumps(
        {"format": 1, "state": "refused", "at": at, **extra}))


def test_no_state_file_means_no_reset(volumes):
    assert rotation.db_refused() is None


def test_a_refused_database_brings_the_reset(volumes):
    db_refused(volumes)
    got = rotation.db_refused()
    assert got["reset"] == rotation.RESET and got["reset_units"] == rotation.RESET_UNITS
    assert isinstance(got["ago"], int)


@pytest.mark.parametrize("raw", [
    '{"format": 2, "state": "refused"}', '{"format": 1, "state": "fine"}', "[]", "x" * 5000,
    '{"format": true, "state": "refused"}'])
def test_a_state_file_that_isnt_a_refusal_is_ignored(volumes, raw):
    (volumes.link / rotation.DB_STATE).write_text(raw)
    assert rotation.db_refused() is None


def test_ops_shows_the_reset_while_the_database_refuses(signed_in, volumes):
    assert 'id="engine-db-refused"' not in signed_in.get("/ops").text
    db_refused(volumes)
    page = signed_in.get("/ops").text
    assert 'id="engine-db-refused"' in page
    assert "can&#39;t sign in to its" in page or "can't sign in to its" in page
    shown = html.unescape(page)
    assert rotation.RESET in shown and rotation.RESET_UNITS in shown


def test_ops_shows_the_reset_without_a_link_file(signed_in, volumes):
    """A restored stack can lack the link file: the engine writes the state
    before its setup, and Ops shows the reset anyway."""
    (volumes.link / "monitor.json").unlink()
    db_refused(volumes)
    page = signed_in.get("/ops").text
    assert 'id="engine-credentials"' in page and 'id="engine-db-refused"' in page
    assert "Rotate the API token" not in page


def test_ops_shows_the_reset_with_sign_in_off(clean_env, volumes):
    """The reset holds no secret, and running it takes the host's shell."""
    db_refused(volumes)
    from patchbay import web
    with TestClient(web.app, follow_redirects=False) as c:
        assert 'id="engine-db-refused"' in c.get("/ops").text


@pytest.mark.skipif(not shutil.which("bash") or not shutil.which("sha1sum"),
                    reason="needs bash and sha1sum, as the database's image has")
# hex passwords as init and rotations make them, one with every character a
# shell or printf treats specially, and generated ones: the first hash's bytes
# that printf could mistake (\x00, %, \\) turn up among them
@pytest.mark.parametrize("password", ["0123456789abcdef0123456789abcdef",
                                      "it's \\a \"quoted\" pass%word $HOME `x`",
                                      *(f"pw-{n:03d}" for n in range(300))])
def test_the_reset_hashes_the_password_as_the_database_stores_it(tmp_path, password):
    """The script's hash lines, run in bash: the stored form that
    mysql_native_password compares, '*' and SHA1(SHA1(password)) in hex."""
    major = subprocess.run(["bash", "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True,
                           text=True).stdout.strip()
    if not major.isdigit() or int(major) < 4:
        pytest.skip("needs bash 4 or later, as the database's image has")
    lines = [ln for ln in rotation.RESET_SCRIPT.splitlines() if ln.startswith("h=")]
    assert len(lines) == 2
    f = tmp_path / "db-password"
    f.write_text(password)
    out = subprocess.run(["bash", "-c", 'set -eu\nfile="$1"\n' + "\n".join(lines)
                          + '\nprintf "*%s" "${h^^}"', "reset", str(f)],
                         capture_output=True, text=True, check=True).stdout
    want = "*" + hashlib.sha1(hashlib.sha1(password.encode()).digest()).hexdigest().upper()
    assert out == want
