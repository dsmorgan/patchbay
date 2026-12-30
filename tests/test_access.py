"""First-run setup with a setup code, the stored password, and
`patchbay access set-password` (#335)."""

import io
import re
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from patchbay import access, auth, cli, premigrate
from patchbay.config import load_settings
from tests.test_auth import _dropped_post

SAME = {"Origin": "http://testserver"}
CODE_RE = re.compile(r"^[2-9A-HJKMNP-Z]{4}-[2-9A-HJKMNP-Z]{4}$")


def _web():
    from patchbay import web
    return web


def _state(path):
    c = sqlite3.connect(path)
    try:
        return dict(c.execute("SELECT key, value FROM app_state"))
    finally:
        c.close()


@pytest.fixture()
def stack(clean_env, tmp_path):
    """A new install from the stack file: PATCHBAY_STACK set, no database,
    created the way the web service's start creates it."""
    clean_env.setenv("PATCHBAY_STACK", "1")
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    return path


@pytest.fixture()
def client(stack):
    with TestClient(_web().app, follow_redirects=False) as c:
        yield c


def _code(stack):
    from patchbay import db
    with db.connect(stack) as conn:
        return access.issue_code(conn)


def _setup(client, code, password="correct horse", again=None, headers=SAME):
    return client.post("/setup", headers=headers, data={
        "code": code, "password": password, "again": password if again is None else again})


# --- which installs start in setup mode ----------------------------------------------

def test_a_new_stack_install_is_in_setup_mode(stack):
    assert load_settings(read_db=False).setup
    assert access.CODE_KEY in _state(stack)


def test_the_code_has_the_documented_format():
    for _ in range(50):
        assert CODE_RE.match(access.new_code())


def test_a_compose_install_without_a_stack_variable_is_unaffected(clean_env, tmp_path):
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    s = load_settings(read_db=False)
    assert not s.setup and s.auth_mode == "none"
    assert access.CODE_KEY not in _state(path)
    with TestClient(_web().app, follow_redirects=False) as c:
        assert c.get("/").status_code == 200
        assert c.get("/setup").status_code == 303


def test_an_install_that_has_a_database_keeps_its_mode(clean_env, tmp_path):
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None          # a database exists...
    clean_env.setenv("PATCHBAY_STACK", "1")                  # ...then the stack file arrives
    assert premigrate.prepare(path, "web") is None
    s = load_settings(read_db=False)
    assert not s.setup and s.auth_mode == "none"


def test_a_peer_never_sees_a_new_stack_database_half_marked(clean_env, tmp_path, monkeypatch):
    """The web service and the poller start together, and the one that waits
    for the lock reads the sign-in state meanwhile. Python runs a CREATE TABLE
    outside any transaction, so a read between the table and the setup row
    saw an app_state with no setup row: an install with sign-in off."""
    from patchbay import wizard
    clean_env.setenv("PATCHBAY_STACK", "1")
    path = str(tmp_path / "test.db")
    seen = []
    real = wizard.mark_new

    def mark_new(conn):
        real(conn)
        access.forget()
        seen.append(access.stored(path))    # a peer's read, on its own connection
    monkeypatch.setattr(wizard, "mark_new", mark_new)
    assert premigrate.prepare(path, "poller") is None
    assert seen == [None]                   # no table yet: nothing to remember
    assert access.derive({"PATCHBAY_DB": path}, {}) == {
        "PATCHBAY_AUTH": "password", access.SETUP_FLAG: "1"}


def test_the_web_start_shows_a_code_whatever_it_read_before_the_lock(clean_env, tmp_path,
                                                                     monkeypatch, capsys):
    """The poller made the database while the web service waited for the
    lock; what the web service read before then must not decide its start."""
    clean_env.setenv("PATCHBAY_STACK", "1")
    clean_env.setenv("PATCHBAY_TLS", "proxy")       # refuses after the log lines, never serves
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "poller") is None
    monkeypatch.setattr(access, "FRESH", 3600.0)
    access._last[path] = (access.State(), time.monotonic())    # read mid-creation
    assert cli.main(["web", "--host", "127.0.0.1", "--port", "8080"]) == 2
    out = capsys.readouterr().out
    m = re.search(r"enter the setup code (\S+)$", out, re.M)
    assert m and access.code_matches(m[1], _state(path)[access.CODE_KEY])


@pytest.mark.parametrize("argv, rc", [(["show", "devices"], 0), (["snapshot"], 0),
                                      (["pin-ips"], 2)])     # no LibreNMS: after the database
def test_a_command_run_before_the_first_start_leaves_setup_mode(clean_env, tmp_path,
                                                                 monkeypatch, capsys, argv, rc):
    """A command that makes the database on a new stack install makes it in
    setup mode: made unmarked, it started the web service with sign-in off."""
    clean_env.setenv("PATCHBAY_STACK", "1")
    if argv[0] == "snapshot":
        from patchbay import snapshot
        out = tmp_path / "snapshot.html"
        out.write_text("")
        monkeypatch.setattr(snapshot, "write_snapshot", lambda *a, **k: out)
    assert cli.main(argv) == rc
    path = str(tmp_path / "test.db")
    assert access.CODE_KEY in set(_state(path))
    assert premigrate.prepare(path, "web") is None
    s = load_settings(read_db=False)
    assert s.setup and s.auth_mode == "password"


def test_an_env_file_that_sets_the_mode_keeps_its_say(clean_env, tmp_path):
    clean_env.setenv("PATCHBAY_STACK", "1")
    clean_env.setenv("PATCHBAY_AUTH", "none")
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    assert access.CODE_KEY not in _state(path)
    assert load_settings(read_db=False).auth_mode == "none"


# --- what setup mode serves --------------------------------------------------------------

def test_setup_mode_serves_only_setup_and_healthz(client):
    for path in ("/", "/topology", "/settings", "/ops", "/login", "/api/positions/reset"):
        r = client.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/setup", path
    assert client.post("/api/positions/reset", headers=SAME).status_code == 403
    assert client.post("/mcp", json={}).status_code == 404
    assert client.get("/healthz").status_code == 200
    page = client.get("/setup")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    assert "setup code" in page.text.lower()
    assert client.get("/static/nothing-here").status_code == 404   # reaches the static route


def test_healthz_is_ok_in_setup_mode_however_long_it_waits(client, monkeypatch):
    monkeypatch.setattr(_web(), "_STARTED", time.time() - 10 * 3600)
    r = client.get("/healthz")
    assert r.status_code == 200 and r.text == "ok"


def test_the_right_code_sets_the_password_once(client, stack):
    code = _code(stack)
    assert _setup(client, "WRONG-CODE").headers["location"] == "/setup?error=code"
    assert access.CODE_KEY in _state(stack)
    r = _setup(client, code.lower().replace("-", ""))      # case and dash don't matter
    # a new install goes on into the setup wizard (#358)
    assert r.status_code == 303 and r.headers["location"] == "/setup/wizard"
    assert r.headers["cache-control"] == "no-store"
    state = _state(stack)
    assert access.CODE_KEY not in state and state[access.HASH_KEY].startswith("pbkdf2$")
    s = load_settings(read_db=False)
    assert s.auth_mode == "password" and not s.setup
    assert client.get("/").status_code == 200           # signed in by the setup itself
    assert client.get("/setup").headers["location"] == "/"
    # the code is spent: it opens nothing, even for a second browser
    with TestClient(_web().app, follow_redirects=False) as other:
        second = _setup(other, code, "another password")        # on to the sign-in (#724)
        assert second.headers["location"] == "/" and not second.cookies
        assert other.get("/").headers["location"].startswith("/login")
        login = other.post("/login", headers=SAME, data={"password": "correct horse"})
        assert login.headers["location"] == "/" and other.get("/").status_code == 200


def test_setup_refuses_a_bad_password_without_spending_the_code(client, stack):
    code = _code(stack)
    for password, again, said in (("pwCANA", "pwCANA", "needs at least"),
                                  ("longCANARY one", "otherCANARY", "The two passwords differ.")):
        r = _setup(client, code, password, again=again)
        assert r.status_code == 400 and said in r.text
        # the code stays in the form, and no password comes back (#700)
        assert f'name="code" value="{code}"' in r.text
        assert password not in r.text and again not in r.text
    assert access.CODE_KEY in _state(stack) and access.HASH_KEY not in _state(stack)
    assert _setup(client, code).headers["location"] == "/setup/wizard"


def test_setup_post_needs_to_say_where_it_came_from(client, stack):
    code = _code(stack)
    assert _setup(client, code, headers={}).status_code == 403
    assert _setup(client, code, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert _setup(client, code, headers={"Origin": "http://evil.example"}).status_code == 403
    assert _setup(client, code, headers={"Sec-Fetch-Site": "same-origin"}).status_code == 303


def test_a_too_large_setup_form_is_refused(client, stack):
    """#701: anyone can post it, so only so much of it is read."""
    code = _code(stack)
    r = _setup(client, code, "x" * auth.AUTH_FORM_MAX)
    assert r.status_code == 413 and "The form is too large." in r.text
    assert access.HASH_KEY not in _state(stack)
    longest = "\U0001F511" * access.MAX_LENGTH
    assert _setup(client, code, longest).headers["location"] == "/setup/wizard"


def test_a_dropped_setup_form_takes_no_turn(client, stack, monkeypatch):
    """#701: or dropped forms would leave the right code "busy"."""
    monkeypatch.setattr(auth, "_login_next_slot", 0.0)
    _code(stack)
    _dropped_post("/setup", [(b"origin", b"http://testserver")])
    assert auth._login_next_slot == 0.0


def test_wrong_codes_meet_the_sign_in_brake(client, stack, monkeypatch):
    monkeypatch.setattr(auth, "LOGIN_DELAY", 0.15)
    monkeypatch.setattr(auth, "_login_next_slot", 0.0)
    _code(stack)
    started = time.monotonic()
    for _ in range(3):
        assert _setup(client, "AAAA-AAAA").headers["location"] == "/setup?error=code"
    assert time.monotonic() - started >= 3 * 0.15
    monkeypatch.setattr(auth, "LOGIN_QUEUE_MAX", 0.0)
    monkeypatch.setattr(auth, "_login_next_slot", time.monotonic() + 60)
    assert _setup(client, "AAAA-AAAA").headers["location"] == "/setup?error=busy"


def test_the_database_keeps_only_the_hash_of_the_code(client, stack):
    code = _code(stack)
    text = "\n".join(f"{k}={v}" for k, v in _state(stack).items())
    assert code not in text and access.code_digest(code) in text
    assert not access.code_matches(code, "")


def test_each_start_makes_a_new_code_and_the_old_one_stops_working(stack):
    first, second = _code(stack), _code(stack)
    assert first != second
    state = _state(stack)[access.CODE_KEY]
    assert access.code_matches(second, state) and not access.code_matches(first, state)


# --- the log lines --------------------------------------------------------------------------

def test_the_start_logs_the_address_and_the_code_and_nothing_else_does(stack, capsys, caplog):
    cli._announce_setup(load_settings(), 8080)
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert lines[0].startswith("patchbay ") and lines[0].endswith("stack revision 1")
    assert lines[1] == "This install has no password yet."
    # the stack publishes 8113, not the 8080 the app listens on (#524)
    m = re.search(r"Open http://<this host>:8113/setup and enter the setup code (\S+)$", lines[2])
    assert m and CODE_RE.match(m[1])
    assert "PATCHBAY_PORT" in lines[3] and "PublishPort=" in lines[3]
    assert access.code_matches(m[1], _state(stack)[access.CODE_KEY])
    assert m[1] not in caplog.text
    assert "8080" not in out


def test_outside_the_stack_the_address_names_the_port_web_listens_on(stack, capsys, monkeypatch):
    monkeypatch.delenv("PATCHBAY_STACK")
    cli._announce_setup(load_settings(), 9090)
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "This install has no password yet."
    assert re.search(r":9090/setup and enter the setup code ", lines[1])
    assert len(lines) == 3 and "PublishPort" not in "\n".join(lines)


def test_the_published_port_is_the_stack_files_default():
    from pathlib import Path
    from patchbay import stack as stack_mod
    template = (Path(__file__).parent.parent / "stack" / "compose.template.yaml").read_text()
    assert f'${{PATCHBAY_PORT:-{stack_mod.PUBLISHED_PORT}}}' in template
    quadlet = (Path(__file__).parent.parent / "quadlet" / "patchbay.container").read_text()
    assert f":{stack_mod.PUBLISHED_PORT}:8080" in quadlet


def test_a_finished_setup_logs_no_code(stack, capsys):
    from patchbay import db
    with db.connect(stack) as conn:
        access.set_password(conn, "t", auth.hash_password("correct horse"))
    cli._announce_setup(load_settings(), 8080)
    assert "setup code" not in capsys.readouterr().out


# --- patchbay access set-password -----------------------------------------------------------

def _run(monkeypatch, capsys, password):
    monkeypatch.setattr("sys.stdin", io.StringIO(password + "\n"))
    code = cli.main(["access", "set-password", "--stdin"])
    out = capsys.readouterr()
    return code, out.out + out.err


def test_set_password_ends_setup_mode_and_signs_everyone_out(client, stack, monkeypatch, capsys):
    code, out = _run(monkeypatch, capsys, "first password")
    assert code == 0 and "first password" not in out
    assert access.CODE_KEY not in _state(stack)
    assert client.get("/").headers["location"].startswith("/login")
    assert client.post("/login", headers=SAME, data={"password": "first password"}) \
        .headers["location"] == "/"
    old_cookie = client.cookies.get(auth.SESSION_COOKIE)
    code, _ = _run(monkeypatch, capsys, "second password")
    assert code == 0
    client.cookies.set(auth.SESSION_COOKIE, old_cookie)
    assert client.get("/").headers["location"].startswith("/login")      # the session ended
    assert client.post("/login", headers=SAME, data={"password": "first password"}) \
        .headers["location"].startswith("/login?error")
    assert client.post("/login", headers=SAME, data={"password": "second password"}) \
        .headers["location"] == "/"


def test_set_password_turns_sign_in_on_for_an_existing_install(clean_env, tmp_path, monkeypatch, capsys):
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    assert load_settings(read_db=False).auth_mode == "none"
    assert _run(monkeypatch, capsys, "a fine password")[0] == 0
    s = load_settings(read_db=False)
    assert s.auth_mode == "password" and auth.check_password(s, "a fine password")


def test_set_password_refuses_when_the_env_file_owns_the_password(clean_env, tmp_path, monkeypatch, capsys):
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    clean_env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password("from env"))
    code, out = _run(monkeypatch, capsys, "something else")
    assert code == 1 and "PATCHBAY_PASSWORD_HASH" in out and "env file" in out
    assert access.HASH_KEY not in _state(path)


def test_set_password_refuses_a_short_password_and_a_missing_database(clean_env, tmp_path,
                                                                      monkeypatch, capsys):
    assert _run(monkeypatch, capsys, "whatever1")[0] == 1       # no database yet
    assert premigrate.prepare(str(tmp_path / "test.db"), "web") is None
    code, out = _run(monkeypatch, capsys, "short")
    assert code == 1 and "at least 8" in out


# --- env wins --------------------------------------------------------------------------------

def test_the_env_hash_beats_a_stored_password(clean_env, tmp_path):
    from patchbay import db
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    with db.connect(path) as conn:
        access.set_password(conn, "t", auth.hash_password("stored password"))
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password("env password"))
    s = load_settings(read_db=False)
    assert auth.check_password(s, "env password") and not auth.check_password(s, "stored password")


def test_auth_none_in_the_env_file_beats_a_stored_password(clean_env, tmp_path):
    from patchbay import db
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    with db.connect(path) as conn:
        access.set_password(conn, "t", auth.hash_password("stored password"))
    clean_env.setenv("PATCHBAY_AUTH", "none")
    assert load_settings(read_db=False).auth_mode == "none"


# --- changing the password while signed in ---------------------------------------------------

@pytest.fixture()
def signed_in(client, stack):
    assert _setup(client, _code(stack), "old password").status_code == 303
    return client


def _change(c, current="old password", new="new password", again=None, headers=SAME):
    return c.post("/settings/password", headers=headers, data={
        "current": current, "new": new, "again": new if again is None else again})


def test_a_signed_in_session_changes_the_password(signed_in):
    c = signed_in
    other = TestClient(_web().app, follow_redirects=False)
    other.cookies.set(auth.SESSION_COOKIE, c.cookies.get(auth.SESSION_COOKIE))
    r = _change(c)
    assert r.status_code == 303 and r.headers["location"] == "/settings/access?password=changed"
    assert c.get("/settings/access").status_code == 200                 # this session got a fresh cookie
    assert other.get("/").headers["location"].startswith("/login")   # the others ended
    fresh = TestClient(_web().app, follow_redirects=False)
    assert fresh.post("/login", headers=SAME, data={"password": "new password"}) \
        .headers["location"] == "/"
    page = c.get("/settings/access?password=changed").text
    assert "The password is changed" in page and "old password" not in page


def test_a_wrong_current_password_changes_nothing(signed_in, monkeypatch):
    monkeypatch.setattr(auth, "LOGIN_DELAY", 0.01)
    before = _state(load_settings(read_db=False).db_path)[access.HASH_KEY]
    assert _change(signed_in, current="nope").headers["location"] == "/settings/access?password=wrong"
    assert _change(signed_in, new="short").headers["location"] == "/settings/access?password=short"
    assert _change(signed_in, again="x" * 9).headers["location"] \
        == "/settings/access?password=mismatch"
    assert _state(load_settings(read_db=False).db_path)[access.HASH_KEY] == before


def test_the_change_needs_origin_and_a_session(signed_in, client):
    assert _change(signed_in, headers={}).status_code == 403
    with TestClient(_web().app, follow_redirects=False) as anon:
        assert _change(anon).status_code in (303, 401)           # the gate: sign in first
        assert load_settings(read_db=False).auth_mode == "password"


def test_no_route_turns_sign_in_off(signed_in):
    paths = {getattr(r, "path", "") for r in _web().app.routes}
    assert not any("sign" in p and "off" in p for p in paths)
    assert signed_in.get("/settings/access").text.count("Change the password") == 1


def test_the_env_file_locks_the_control(clean_env, tmp_path):
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password("env password"))
    with TestClient(_web().app, follow_redirects=False) as c:
        c.cookies.set(auth.SESSION_COOKIE, auth.session_token(load_settings(), "operator"))
        page = c.get("/settings/access").text
        assert "owns sign-in" in page and "Change the password" not in page
        assert _change(c, current="env password").status_code == 409


def test_the_password_and_its_hash_reach_no_output(signed_in):
    from patchbay import db
    path = load_settings(read_db=False).db_path
    with db.connect(path) as conn:
        rows = "\n".join(str(tuple(r)) for r in conn.execute("SELECT * FROM settings_history"))
    assert "old password" not in rows and "pbkdf2" not in rows and "password" in rows
    for page in ("/settings", "/ops"):
        text = signed_in.get(page).text
        assert "old password" not in text and "pbkdf2$" not in text


# --- a locked database ----------------------------------------------------------------------

def _with_password(path, password="a fine password"):
    from patchbay import db
    assert premigrate.prepare(path, "web") is None
    with db.connect(path) as conn:
        access.set_password(conn, "t", auth.hash_password(password))


@pytest.fixture()
def held():
    """Hold a database's write lock, as a poll's commit does, until released."""
    holders = []

    def hold(path):
        h = sqlite3.connect(path, isolation_level=None)
        h.execute("BEGIN EXCLUSIVE")
        holders.append(h)
    yield hold
    for h in holders:
        h.rollback()
        h.close()


def test_a_busy_database_answers_from_the_last_read_and_never_waits(clean_env, tmp_path,
                                                                     monkeypatch, held):
    path = str(tmp_path / "test.db")
    _with_password(path)
    assert load_settings(read_db=False).auth_mode == "password"     # this process has read it
    monkeypatch.setattr(access, "FRESH", 0.0)                         # and that read is stale
    held(path)
    started = time.monotonic()
    env = [load_settings(read_db=False) for _ in range(5)]
    assert time.monotonic() - started < 1.0           # one short wait, then the backoff
    assert all(s.auth_mode == "password" and not s.signin_unreadable for s in env)
    assert all(auth.check_password(s, "a fine password") for s in env)


def test_a_database_never_read_is_neither_open_nor_signed_in(clean_env, tmp_path,
                                                             monkeypatch, held):
    """A process that can't read the database at all can't tell a password
    from sign-in off, so the gate answers 503 to everything but /healthz."""
    from patchbay import db
    path = str(tmp_path / "test.db")
    _with_password(path)
    access.forget()
    monkeypatch.setattr(access, "FIRST_TIMEOUT", 0.1)
    held(path)
    s = load_settings(read_db=False)
    assert s.signin_unreadable and not s.setup
    with TestClient(_web().app, follow_redirects=False) as c:
        for method, page in (("GET", "/"), ("GET", "/settings"), ("GET", "/setup"),
                             ("GET", "/login"), ("POST", "/mcp"), ("POST", "/api/positions/reset")):
            r = c.request(method, page, headers=SAME)
            assert r.status_code == 503 and r.headers["retry-after"], (method, page)
        assert c.get("/healthz").text != db.BUSY_TEXT    # /healthz judges the database itself
        assert c.get("/static/nothing-here").status_code == 404


def test_a_busy_disk_never_locks_out_or_takes_over_an_install_with_sign_in_off(
        clean_env, tmp_path, monkeypatch, held):
    """The common install today: no password anywhere, sources in the env
    file. A database too busy to read must neither show it a sign-in page
    nor let a poll take its sources over as if sign-in were on (rule 4)."""
    from patchbay import sources
    from patchbay.config import environment
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    clean_env.setenv("LIBRENMS_URL", "https://librenms.example.net")
    clean_env.setenv("LIBRENMS_TOKEN", "t")
    access.forget()
    monkeypatch.setattr(access, "FIRST_TIMEOUT", 0.1)
    held(path)
    s = load_settings(read_db=False)
    assert s.auth_mode == "none" and s.password_hash is None
    assert not sources.signed_in(environment()) and not sources.editable(environment())


def test_the_web_start_waits_for_the_database_and_refuses_to_guess(clean_env, tmp_path,
                                                                    monkeypatch, held, capsys):
    import sys
    import types
    path = str(tmp_path / "test.db")
    _with_password(path)
    access.forget()
    real = access.stored
    waits = []

    def stored(db_path, *, timeout=None):
        waits.append(timeout)
        return real(db_path, timeout=0.1 if timeout else timeout)
    monkeypatch.setattr(access, "stored", stored)
    monkeypatch.setattr(access, "FIRST_TIMEOUT", 0.1)

    def serve(*a, **k):
        raise AssertionError("patchbay web started serving")
    monkeypatch.setitem(sys.modules, "uvicorn",
                        types.SimpleNamespace(run=serve, Server=serve, Config=serve))
    # the release check passed a moment before a poll took the lock
    monkeypatch.setattr(cli, "_prepare_database", lambda what: None)
    held(path)
    assert cli.main(["web", "--host", "127.0.0.1", "--port", "8080"]) == 1
    assert 30 in waits
    assert "can't read the database to learn whether sign-in is on" in capsys.readouterr().err


def test_reads_of_the_sign_in_state_are_shared_for_a_moment(clean_env, tmp_path, monkeypatch):
    """config.environment() runs several times per request: it asks SQLite
    at most once per FRESH, and this process's own writes show at once."""
    from patchbay import db
    from patchbay.config import environment
    path = str(tmp_path / "test.db")
    _with_password(path, "first password")
    reads = []
    real = access.read
    monkeypatch.setattr(access, "read", lambda conn: reads.append(1) or real(conn))
    access.forget()
    for _ in range(20):
        environment()
    assert len(reads) == 1
    with db.connect(path) as conn:
        access.set_password(conn, "t", auth.hash_password("second password"))
    assert auth.check_password(load_settings(read_db=False), "second password")


def test_an_env_password_without_a_mode_keeps_sign_in_on(clean_env, tmp_path):
    """The env file's password beats the stored one, and adding only the
    hash to the env file doesn't turn sign-in off."""
    path = str(tmp_path / "test.db")
    _with_password(path, "stored password")
    clean_env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password("env password"))
    s = load_settings(read_db=False)
    assert s.auth_mode == "password"
    assert auth.check_password(s, "env password") and not auth.check_password(s, "stored password")


def test_a_crash_before_the_first_start_finishes_still_leaves_setup_mode(clean_env, tmp_path,
                                                                         monkeypatch):
    from patchbay import db
    clean_env.setenv("PATCHBAY_STACK", "1")
    path = str(tmp_path / "test.db")
    real = db.init

    def crash(conn):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(db, "init", crash)
    assert premigrate.prepare(path, "web") == 1         # it says why, and the web service stops
    monkeypatch.setattr(db, "init", real)
    clean_env.delenv("PATCHBAY_STACK")                  # whatever the next start has
    assert premigrate.prepare(path, "web") is None
    s = load_settings(read_db=False)
    assert s.setup and s.auth_mode == "password"


def test_an_empty_env_value_does_not_hide_the_stored_password(clean_env, tmp_path):
    from patchbay import db
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    with db.connect(path) as conn:
        access.set_password(conn, "t", auth.hash_password("a fine password"))
    for name in ("PATCHBAY_AUTH", "PATCHBAY_PASSWORD_HASH", "PATCHBAY_PASSWORD"):
        clean_env.setenv(name, "")
    s = load_settings(read_db=False)
    assert s.auth_mode == "password" and auth.check_password(s, "a fine password")
    envfile = tmp_path / "env"
    envfile.write_text("PATCHBAY_AUTH=\n")
    for name in ("PATCHBAY_AUTH", "PATCHBAY_PASSWORD_HASH", "PATCHBAY_PASSWORD"):
        clean_env.delenv(name)
    clean_env.setenv("PATCHBAY_ENV", str(envfile))
    assert load_settings(read_db=False).auth_mode == "password"


def test_set_password_waits_for_the_migration_lock_and_gives_up_clearly(clean_env, tmp_path,
                                                                        monkeypatch, capsys):
    import fcntl
    import os
    from patchbay import premigrate
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    monkeypatch.setattr(premigrate, "_locked", _short_wait(premigrate._locked))
    fd = os.open(str(tmp_path / premigrate.LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)      # a setup restore is swapping
    try:
        code, out = _run(monkeypatch, capsys, "a fine password")
    finally:
        os.close(fd)
    assert code == 1 and "migration lock" in out and "Nothing changed" in out
    assert access.HASH_KEY not in _state(path)
    assert _run(monkeypatch, capsys, "a fine password")[0] == 0     # free again


def _short_wait(real):
    def locked(directory, what, wait, ceiling=None):
        return real(directory, what, 0.5, ceiling=0.5)
    return locked


# --- a password in the env file turns sign-in on (#530) ------------------------------------------

ENV_PASSWORD = "an env password"


def _set_env_password(env, how):
    if how == "hash":
        env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password(ENV_PASSWORD))
    else:
        env.setenv("PATCHBAY_PASSWORD", ENV_PASSWORD)


def _signs_in_with_the_env_password():
    s = load_settings(read_db=False)
    assert s.auth_mode == "password" and not s.setup
    assert auth.check_password(s, ENV_PASSWORD) and not auth.check_password(s, "a guess at it")
    with TestClient(_web().app, follow_redirects=False) as c:
        r = c.get("/")
        assert r.status_code == 303 and r.headers["location"].startswith("/login")
        assert c.get("/setup").status_code == 303
        # a database marked for setup takes no password from the setup page
        for page in ("/setup", "/setup/restore"):
            r = c.post(page, headers=SAME, data={"code": "", "password": "taken over",
                                                 "again": "taken over"})
            assert r.status_code in (303, 401, 403) and "/setup/wizard" not in r.headers.get(
                "location", "")
        assert c.get("/healthz").status_code == 200
    assert access.HASH_KEY not in set(_state(load_settings(read_db=False).db_path))


@pytest.mark.parametrize("how", ["plain", "hash"])
def test_a_new_stack_install_with_an_env_password_signs_in_with_it(clean_env, tmp_path,
                                                                   capsys, how):
    """No setup mode and no setup code: the env file has the password."""
    clean_env.setenv("PATCHBAY_STACK", "1")
    _set_env_password(clean_env, how)
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    cli._announce_setup(load_settings(), 8080)
    assert "setup code" not in capsys.readouterr().out
    _signs_in_with_the_env_password()


def test_a_new_stack_install_whose_env_password_goes_is_in_setup_mode(clean_env, tmp_path):
    """Its database is marked for setup all the same, so taking the password
    out of the env file leaves it waiting for one, never open."""
    clean_env.setenv("PATCHBAY_STACK", "1")
    _set_env_password(clean_env, "plain")
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    clean_env.delenv("PATCHBAY_PASSWORD")
    access.forget()
    s = load_settings(read_db=False)
    assert s.setup and s.auth_mode == "password"


@pytest.mark.parametrize("how", ["plain", "hash"])
def test_an_existing_install_with_an_env_password_signs_in_with_it(clean_env, tmp_path, how):
    """An install with no stored password and no setup mode ran open with a
    password in its env file; now that password turns sign-in on."""
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None      # no stack: sign-in off
    assert load_settings(read_db=False).auth_mode == "none"
    _set_env_password(clean_env, how)
    _signs_in_with_the_env_password()


def test_an_env_password_needs_no_read_of_the_database(clean_env, tmp_path, monkeypatch, held):
    """The env file decides, so a busy database neither opens the install
    nor answers 503."""
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    _set_env_password(clean_env, "plain")
    access.forget()
    monkeypatch.setattr(access, "FIRST_TIMEOUT", 0.1)
    held(path)
    s = load_settings(read_db=False)
    assert s.auth_mode == "password" and not s.signin_unreadable


@pytest.mark.parametrize("how", ["plain", "hash"])
def test_auth_none_with_an_env_password_stays_open(clean_env, tmp_path, how):
    path = str(tmp_path / "test.db")
    _with_password(path, "stored password")
    clean_env.setenv("PATCHBAY_AUTH", "none")
    _set_env_password(clean_env, how)
    s = load_settings(read_db=False)
    assert s.auth_mode == "none"
    with TestClient(_web().app, follow_redirects=False) as c:
        assert c.get("/").status_code == 200


@pytest.mark.parametrize("how", ["plain", "hash"])
def test_auth_password_with_an_env_password_is_unchanged(clean_env, tmp_path, how):
    clean_env.setenv("PATCHBAY_STACK", "1")
    clean_env.setenv("PATCHBAY_AUTH", "password")
    _set_env_password(clean_env, how)
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    assert access.CODE_KEY not in set(_state(path))     # the env file owns the mode
    _signs_in_with_the_env_password()


@pytest.mark.parametrize("mode, open_", [("None", True), (" none ", True), ("PASSWORD", False)])
def test_the_mode_in_any_case_or_spacing_decides(clean_env, tmp_path, mode, open_):
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    clean_env.setenv("PATCHBAY_AUTH", mode)
    _set_env_password(clean_env, "plain")
    with TestClient(_web().app, follow_redirects=False) as c:
        assert (c.get("/").status_code == 200) == open_


def test_an_empty_mode_in_the_environment_hides_no_env_file_password(clean_env, tmp_path):
    """Compose passes an unset variable as an empty one."""
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    env_file = tmp_path / ".env"
    env_file.write_text(f"PATCHBAY_PASSWORD={ENV_PASSWORD}\n")
    clean_env.setenv("PATCHBAY_ENV", str(env_file))
    clean_env.setenv("PATCHBAY_AUTH", "")
    _signs_in_with_the_env_password()


def test_setup_mode_pages_carry_no_source_detail(client, monkeypatch):
    """The top bar's poll time and source ages (#597) are for signed-in
    visitors: the setup page doesn't build them."""
    import patchbay.web as web
    calls = []
    monkeypatch.setattr(web, "_header", lambda *a, **k: calls.append(1) or {})
    page = client.get("/setup")
    assert page.status_code == 200 and 'id="agespan"' not in page.text
    assert client.get("/topology").status_code == 303
    assert calls == []
