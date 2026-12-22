"""How long a sign-in lasts, and Sign out everywhere (#531)."""

import hashlib
import hmac
import json
import logging
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from patchbay import access, auth, upgrade_notes
from patchbay.config import load_settings

SAME = {"Origin": "http://testserver"}
DAY = 24
OIDC_ENV = {"PATCHBAY_AUTH": "oidc", "PATCHBAY_OIDC_CLIENT_ID": "cid",
            "PATCHBAY_OIDC_CLIENT_SECRET": "cs",
            "PATCHBAY_OIDC_AUTH_URL": "https://idp.example.net/authorize",
            "PATCHBAY_OIDC_TOKEN_URL": "https://idp.example.net/token"}


def _web():
    from patchbay import web
    return web


@pytest.fixture()
def password_env(clean_env):
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password("a fine password"))
    return clean_env


def _client(identity="operator"):
    c = TestClient(_web().app, follow_redirects=False)
    c.cookies.set(auth.SESSION_COOKIE, auth.session_token(load_settings(), identity))
    return c


def _token(*, age_h: float = 0, ttl_h: float = 30 * DAY, iat=True, sub="operator") -> str:
    """A session token as patchbay signs one, issued age_h hours ago, or
    one from before #531 (iat=False), which has no issue time."""
    settings = load_settings()
    secret = auth.session_secret(settings)
    now = time.time() - age_h * 3600
    claims = {"sub": sub, "use": "session", "exp": int(now + ttl_h * 3600),
              "fp": auth.auth_fingerprint(settings, secret)}
    if iat is True:
        claims["iat"] = int(now)
    elif iat is not False:
        claims["iat"] = iat
    payload = auth._b64(json.dumps(claims).encode())
    return f"{payload}.{hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()}"


def _with(token: str) -> TestClient:
    c = TestClient(_web().app, follow_redirects=False)
    c.cookies.set(auth.SESSION_COOKIE, token)
    return c


def _signed_in(c: TestClient) -> bool:
    return c.get("/vlans").status_code == 200


def _choose(c, hours, headers=SAME):
    return c.post("/settings/session-lifetime", headers=headers, data={"hours": str(hours)})


def _max_age(response) -> int:
    cookie = response.headers["set-cookie"]
    return int(cookie.split("Max-Age=")[1].split(";")[0])


def _history(path) -> list[tuple]:
    conn = sqlite3.connect(path)
    try:
        return list(conn.execute("SELECT setting, old, new FROM settings_history"))
    finally:
        conn.close()


# --- the default and the bounds ----------------------------------------------------------

def test_a_sign_in_lasts_30_days_by_default(password_env, monkeypatch):
    monkeypatch.setattr(auth, "_login_next_slot", 0.0)
    c = TestClient(_web().app, follow_redirects=False)
    r = c.post("/login", headers=SAME, data={"password": "a fine password", "next": "/"})
    assert r.status_code == 303 and _max_age(r) == 30 * DAY * 3600
    claims = json.loads(auth._unb64(c.cookies.get(auth.SESSION_COOKIE).rpartition(".")[0]))
    assert claims["exp"] - claims["iat"] == 30 * DAY * 3600
    assert abs(claims["iat"] - time.time()) < 60


@pytest.mark.parametrize("raw, hours, says", [
    ("48", 48, None),
    ("0.5", 1, "less than 1 hour"),
    ("-3", 1, "less than 1 hour"),
    ("100000", 365 * DAY, "more than 1 year"),
    ("inf", 365 * DAY, "more than 1 year"),
    ("nan", 30 * DAY, "not a number"),
    ("twelve", 30 * DAY, "not a number"),
])
def test_the_env_value_is_held_to_the_bounds(clean_env, caplog, raw, hours, says):
    clean_env.setenv("PATCHBAY_SESSION_HOURS", raw)
    with caplog.at_level(logging.WARNING, logger="patchbay.config"):
        s = load_settings()
    assert s.session_hours == hours and s.session_hours_from == "env"
    found = [w for w in s.parse_warnings if w.startswith("PATCHBAY_SESSION_HOURS:")]
    if says is None:
        assert not found
    else:
        assert len(found) == 1 and says in found[0]
        assert any(says in r.getMessage() for r in caplog.records)


def test_a_clamped_value_warns_on_ops(password_env):
    password_env.setenv("PATCHBAY_SESSION_HOURS", "100000")
    page = _client().get("/ops?tab=env").text
    assert "PATCHBAY_SESSION_HOURS: 100000 is more than 1 year" in page
    assert "a sign-in lasts 1 year (PATCHBAY_SESSION_HOURS)" in page


def test_web_startup_prints_the_lifetime_warning(clean_env, monkeypatch, capsys):
    import argparse
    import sys
    import types

    from patchbay import cli
    clean_env.setenv("PATCHBAY_SESSION_HOURS", "0")
    monkeypatch.setitem(sys.modules, "uvicorn", types.SimpleNamespace(run=lambda *a, **k: None))
    assert cli.cmd_web(argparse.Namespace(host="127.0.0.1", port=8080)) == 0
    assert "[warn] PATCHBAY_SESSION_HOURS: 0 is less than 1 hour" in capsys.readouterr().err


# --- choosing it on Settings -------------------------------------------------------------

def test_settings_chooses_the_lifetime(password_env):
    c = _client()
    page = c.get("/settings/access").text
    assert 'action="/settings/session-lifetime"' in page
    for text in ("12 hours", "1 day", "7 days", "30 days", "90 days", "1 year"):
        assert f">{text}</option>" in page
    assert '<option value="720" selected>' in page
    r = _choose(c, DAY)
    assert r.status_code == 303 and r.headers["location"] == "/settings/access?session=saved#session"
    assert "set-cookie" not in r.headers              # nothing renews a sign-in
    s = load_settings()
    assert s.session_hours == DAY and s.session_hours_from == "stored"
    assert _signed_in(c)                              # issued just now, within a day
    assert ("session_lifetime", json.dumps("30 days"), json.dumps("1 day")) in _history(s.db_path)
    assert _choose(c, DAY).headers["location"].endswith("session=unchanged#session")
    assert "Saved. A sign-in older" in c.get("/settings/access?session=saved").text


def test_only_the_offered_choices_are_taken(password_env):
    c = _client()
    for bad in ("48", "0", "100000", "", "1e9", "720.5"):
        assert c.post("/settings/session-lifetime", headers=SAME,
                      data={"hours": bad}).status_code == 400, bad
    assert load_settings().session_hours_from == "default"


def test_a_stored_value_that_settings_never_offers_is_ignored(password_env):
    _client()       # makes the database
    conn = sqlite3.connect(load_settings().db_path)
    conn.execute("INSERT INTO app_state (key, value) VALUES (?, '999999')", (access.LIFETIME_KEY,))
    conn.commit()
    conn.close()
    access.forget()
    s = load_settings()
    assert s.session_hours == 30 * DAY and s.session_hours_from == "default"


def test_the_env_value_wins_and_locks_the_control(password_env):
    c = _client()
    assert _choose(c, 90 * DAY).status_code == 303
    password_env.setenv("PATCHBAY_SESSION_HOURS", "48")
    s = load_settings()
    assert s.session_hours == 48 and s.session_hours_from == "env"
    page = c.get("/settings/access").text
    assert "PATCHBAY_SESSION_HOURS" in page and 'action="/settings/session-lifetime"' not in page
    assert "<strong>2 days</strong>" in page
    assert _choose(c, DAY).status_code == 409
    assert load_settings().session_hours == 48


def test_changing_the_lifetime_needs_a_same_site_session(password_env):
    c = _client()
    assert _choose(c, DAY, headers={}).status_code == 403
    assert _choose(c, DAY, headers={"Origin": "https://evil.example.net"}).status_code == 403
    anon = TestClient(_web().app, follow_redirects=False)
    assert _choose(anon, DAY).status_code == 401
    assert load_settings().session_hours_from == "default"


def test_with_sign_in_off_there_is_nothing_to_change(clean_env):
    c = TestClient(_web().app, follow_redirects=False)
    assert _choose(c, DAY).status_code == 403
    assert c.post("/settings/sign-out-everywhere", headers=SAME).status_code == 403
    page = c.get("/settings/access").text
    assert "Sign-in is off, so there is no sign-in to last" in page
    assert "/settings/sign-out-everywhere" not in page


# --- a shorter lifetime applies at once ---------------------------------------------------

def test_a_shorter_lifetime_ends_older_sessions_at_once(password_env):
    c = _client()
    older = _with(_token(age_h=2 * DAY))
    recent = _with(_token(age_h=1))
    assert _signed_in(older) and _signed_in(recent)
    assert _choose(c, DAY).status_code == 303
    assert not _signed_in(older)                       # its own expiry is weeks away
    assert _signed_in(recent) and _signed_in(c)


def test_a_shorter_lifetime_stays_in_force_when_raised_again(password_env):
    c = _client()
    older = _with(_token(age_h=3 * DAY))
    legacy = _with(_token(age_h=1, ttl_h=12, iat=False))
    assert _choose(c, DAY).status_code == 303
    assert not _signed_in(older) and not _signed_in(legacy)
    assert _choose(c, 365 * DAY).status_code == 303
    assert not _signed_in(older)                       # ended for good
    assert not _signed_in(legacy)                      # can't show when it was issued
    assert _signed_in(c) and _signed_in(_client())
    assert load_settings().session_not_before > 0


def test_a_shorter_lifetime_ends_this_browser_too_when_it_is_older(password_env):
    c = _with(_token(age_h=2 * DAY))
    r = _choose(c, DAY)
    assert r.status_code == 303 and "set-cookie" not in r.headers
    assert not _signed_in(c)


def test_a_stolen_cookie_gains_no_time(password_env):
    """Neither action renews a sign-in: a copied cookie with an hour left
    still has an hour left."""
    stolen = _token(age_h=11, ttl_h=12)
    c = _with(stolen)
    before = json.loads(auth._unb64(stolen.rpartition(".")[0]))
    r = _choose(c, 365 * DAY)
    assert r.status_code == 303 and "set-cookie" not in r.headers
    assert before["exp"] - time.time() <= 3600
    r = c.post("/settings/sign-out-everywhere", headers=SAME)
    assert r.status_code == 303 and _max_age(r) == 0         # cleared, never re-issued
    assert not _signed_in(_with(stolen))


def test_a_longer_lifetime_lengthens_no_cookie_already_issued(password_env):
    c = _client()
    assert _choose(c, 12).status_code == 303
    short = _with(_token(age_h=11, ttl_h=12))
    assert _signed_in(short)
    assert _choose(c, 365 * DAY).status_code == 303
    gone = _with(_token(age_h=13, ttl_h=12))            # past its own expiry
    assert not _signed_in(gone)


def test_a_shorter_env_value_applies_at_once(password_env):
    older = _with(_token(age_h=3))
    assert _signed_in(older)
    password_env.setenv("PATCHBAY_SESSION_HOURS", "2")
    assert not _signed_in(older)


def test_the_lifetime_applies_to_oidc_sessions(clean_env):
    for k, v in OIDC_ENV.items():
        clean_env.setenv(k, v)
    older = _with(_token(age_h=2 * DAY, sub="alice@example.net"))
    assert _signed_in(older)
    clean_env.setenv("PATCHBAY_SESSION_HOURS", "24")
    assert not _signed_in(older)
    assert _signed_in(_with(_token(age_h=1, sub="alice@example.net")))


def test_a_session_from_before_the_issue_time_lasts_until_its_own_expiry(password_env):
    password_env.setenv("PATCHBAY_SESSION_HOURS", "1")
    legacy = _with(_token(age_h=6, ttl_h=12, iat=False))    # 12 h, issued 6 h ago
    assert _signed_in(legacy)
    expired = _with(_token(age_h=13, ttl_h=12, iat=False))
    assert not _signed_in(expired)


def test_an_issue_time_ahead_of_the_clock_is_refused(password_env):
    assert _signed_in(_with(_token(iat=int(time.time()) + 60)))
    assert not _signed_in(_with(_token(iat=int(time.time()) + 365 * DAY * 3600)))
    for bad in ("0", None, [1]):       # True can't pass through _token; see below
        assert not _signed_in(_with(_token(iat=bad))), bad


def test_session_current_bounds():
    now = 1_000_000.0
    assert auth.session_current({"iat": now - 3599}, 1, now)
    assert not auth.session_current({"iat": now - 3600}, 1, now)
    assert auth.session_current({"iat": now + auth.CLOCK_SLACK_S}, 1, now)
    assert not auth.session_current({"iat": now + auth.CLOCK_SLACK_S + 1}, 1, now)
    assert auth.session_current({}, 1, now)        # before #531: read_claims checked exp
    assert not auth.session_current({}, 1, now, not_before=now - 10)
    assert not auth.session_current({"iat": now - 20}, 1, now, not_before=now - 10)
    assert auth.session_current({"iat": now - 5}, 1, now, not_before=now - 10)
    assert not auth.session_current({"iat": float("nan")}, 1, now)
    assert not auth.session_current({"iat": float("-inf")}, 1, now)
    assert not auth.session_current({"iat": True}, 1, now)


def test_a_malformed_expiry_is_refused_not_an_error(password_env):
    settings = load_settings()
    secret = auth.session_secret(settings)
    for exp in ("9999999999", None, True, float("inf"), float("nan")):
        claims = {"sub": "operator", "use": "session", "exp": exp, "iat": int(time.time()),
                  "fp": auth.auth_fingerprint(settings, secret)}
        payload = auth._b64(json.dumps(claims).encode())
        token = f"{payload}.{hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()}"
        assert auth.read_claims(secret, token) is None
        assert not _signed_in(_with(token))


# --- Sign out everywhere -------------------------------------------------------------------

def _cleared(r) -> bool:
    """A response that clears the session cookie and sets no new one."""
    cookies = r.headers.get_list("set-cookie")
    return len(cookies) == 1 and cookies[0].startswith(f"{auth.SESSION_COOKIE}=") \
        and _max_age(r) == 0 and "Path=/;" in cookies[0] + ";" and "Domain=" not in cookies[0]


def test_sign_out_everywhere_ends_every_sign_in_this_one_too(password_env):
    mine = auth.session_token(load_settings(), "operator")
    c = _with(mine)
    others = [_with(_token(age_h=1)), _with(_token(age_h=1, iat=False)), _client()]
    assert all(_signed_in(o) for o in others)
    page = c.get("/settings/access").text
    assert 'action="/settings/sign-out-everywhere"' in page and "this one too" in page
    r = c.post("/settings/sign-out-everywhere", headers=SAME)
    assert r.status_code == 303 and r.headers["location"] == "/login?note=everywhere"
    assert _cleared(r)
    assert not any(_signed_in(o) for o in others)
    assert not _signed_in(_with(mine))                    # even if the browser kept it
    s = load_settings()
    assert s.session_generation
    assert ("sessions", None, json.dumps("signed out everywhere")) in _history(s.db_path)
    login = TestClient(_web().app, follow_redirects=False).get("/login?note=everywhere").text
    assert "Every sign-in has ended, this one too. Sign in again." in login
    # a new sign-in works, and a second press ends it too
    fresh = auth.session_token(load_settings(), "operator")
    assert _signed_in(_with(fresh))
    assert _with(fresh).post("/settings/sign-out-everywhere", headers=SAME).status_code == 303
    assert not _signed_in(_with(fresh))


def test_the_login_page_shows_only_known_notes(password_env):
    anon = TestClient(_web().app, follow_redirects=False)
    page = anon.get("/login?note=<script>alert(1)</script>").text
    assert "alert(1)" not in page and 'role="status"' not in page


def test_sign_out_everywhere_needs_a_same_site_session(password_env):
    c = _client()
    other = _client()
    assert c.post("/settings/sign-out-everywhere").status_code == 403
    assert c.post("/settings/sign-out-everywhere",
                  headers={"Origin": "https://evil.example.net"}).status_code == 403
    anon = TestClient(_web().app, follow_redirects=False)
    assert anon.post("/settings/sign-out-everywhere", headers=SAME).status_code == 401
    assert _signed_in(other) and load_settings().session_generation == ""


def test_sign_out_everywhere_in_oidc_mode(clean_env):
    for k, v in OIDC_ENV.items():
        clean_env.setenv(k, v)
    mine = auth.session_token(load_settings(), "alice@example.net")
    c = _with(mine)
    other = _client("bob@example.net")
    r = c.post("/settings/sign-out-everywhere", headers=SAME)
    assert r.status_code == 303 and _cleared(r)
    assert not _signed_in(other) and not _signed_in(_with(mine))
    s = load_settings()
    assert ("sessions", None, json.dumps("signed out everywhere")) in [
        h for h in _history(s.db_path)]
    conn = sqlite3.connect(s.db_path)
    try:
        who = conn.execute("SELECT who FROM settings_history WHERE setting = 'sessions'").fetchone()
    finally:
        conn.close()
    assert who == ("alice@example.net",)


def test_sessions_keep_their_fingerprint_until_sign_out_everywhere_runs(password_env):
    """An upgrade signs no one out: the fingerprint changes only once a
    generation exists."""
    settings = load_settings()
    secret = auth.session_secret(settings)
    import dataclasses
    assert auth.auth_fingerprint(settings, secret) == auth.auth_fingerprint(
        dataclasses.replace(settings, session_generation=""), secret)
    assert auth.auth_fingerprint(settings, secret) != auth.auth_fingerprint(
        dataclasses.replace(settings, session_generation="x"), secret)


def test_an_unread_generation_is_never_guessed(password_env, monkeypatch):
    """With sign-in on and a database this process has never read, the
    generation is unknown: a request with a session cookie gets 503 rather
    than a judgment that could bring back the sessions that Sign out
    everywhere ended. The sign-in mode, which the env file sets, stands."""
    c = _client()
    ended = _with(_token(age_h=1))
    assert c.post("/settings/sign-out-everywhere", headers=SAME).status_code == 303
    access.forget()
    monkeypatch.setattr(access, "stored", lambda *a, **k: access.UNKNOWN)
    s = load_settings(read_db=False)
    assert s.session_unknown and not s.signin_unreadable and s.auth_mode == "password"
    assert ended.get("/vlans").status_code == 503
    assert ended.get("/login").status_code == 200           # not taken as signed in
    anon = TestClient(_web().app, follow_redirects=False)
    assert anon.get("/vlans").headers["location"].startswith("/login")


# --- the HTTPS warning ----------------------------------------------------------------------

@pytest.mark.parametrize("hours, headers, warned", [
    (365 * DAY, {}, True),
    (90 * DAY, {}, True),
    (30 * DAY, {}, False),
    (365 * DAY, {"X-Forwarded-Proto": "https"}, False),
])
def test_a_long_lifetime_without_https_warns(password_env, hours, headers, warned):
    c = _client()
    assert _choose(c, hours).status_code == 303
    page = c.get("/settings/access", headers=headers).text
    assert ("travels in plain text" in page) is warned


def test_the_warning_counts_direct_tls(password_env):
    password_env.setenv("PATCHBAY_SESSION_HOURS", str(365 * DAY))
    password_env.setenv("PATCHBAY_TLS", "direct")
    assert "travels in plain text" not in _client().get("/settings/access").text


# --- the upgrade note ---------------------------------------------------------------------

def test_the_upgrade_note_applies_where_the_default_changed(clean_env):
    check = upgrade_notes.CHECKS["default_session_lifetime"]
    assert not check(None, load_settings())                    # sign-in off
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password("a fine password"))
    assert check(None, load_settings())
    clean_env.setenv("PATCHBAY_SESSION_HOURS", "12")
    assert not check(None, load_settings())
    notes = {n["id"]: n for n in upgrade_notes.load()}
    assert notes["session-lifetime"]["release"] == "0.44.0"
