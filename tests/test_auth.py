"""Auth: hashing, signed sessions, redirect safety, and the three modes
end-to-end through the middleware."""

from fastapi.testclient import TestClient

from patchbay import auth


def test_password_hash_roundtrip():
    h = auth.hash_password("s3cret")
    assert auth.verify_password("s3cret", h)
    assert not auth.verify_password("wrong", h)
    assert not auth.verify_password("s3cret", "garbage")
    assert not auth.verify_password("s3cret", "pbkdf2$notanint$zz$zz")


def test_token_roundtrip_and_tampering():
    secret = b"k" * 32
    tok = auth.make_token(secret, "user@example.com", hours=1)
    assert auth.read_token(secret, tok) == "user@example.com"
    assert auth.read_token(b"other-secret", tok) is None
    assert auth.read_token(secret, tok[:-2] + "xx") is None
    assert auth.read_token(secret, None) is None
    expired = auth.make_token(secret, "u", hours=-1)
    assert auth.read_token(secret, expired) is None


def test_safe_next_rejects_offsite():
    assert auth.safe_next("/topology?x=1") == "/topology?x=1"
    assert auth.safe_next("//evil.example/x") == "/"
    assert auth.safe_next("/\\evil.example") == "/"
    assert auth.safe_next("https://evil.example") == "/"
    assert auth.safe_next(None) == "/"


def test_claim_path():
    assert auth.claim_path({"a": {"b": "x"}}, "a.b") == "x"
    assert auth.claim_path({"a": 3}, "a.b") is None
    assert auth.claim_path({}, "email") is None


def _client(clean_env, **env):
    for k, v in env.items():
        clean_env.setenv(k, v)
    import patchbay.web as web
    return TestClient(web.app, follow_redirects=False)


def test_mode_none_is_open(clean_env):
    c = _client(clean_env)
    assert c.get("/").status_code == 200
    assert c.get("/login").status_code == 303  # nothing to log into


def test_password_mode_gates_everything(clean_env):
    c = _client(clean_env, PATCHBAY_AUTH="password",
                PATCHBAY_PASSWORD_HASH=auth.hash_password("pw"))
    r = c.get("/topology")
    assert r.status_code == 303 and "/login" in r.headers["location"]
    assert c.post("/ops/poll").status_code == 401
    r = c.post("/login", data={"password": "nope", "next": "/"})
    assert "error" in r.headers["location"]
    r = c.post("/login", data={"password": "pw", "next": "/vlans"})
    assert r.headers["location"] == "/vlans"
    assert c.get("/").status_code == 200
    c.get("/logout")
    assert c.get("/").status_code == 303


def test_oidc_login_redirects_with_state(clean_env):
    c = _client(clean_env, PATCHBAY_AUTH="oidc",
                PATCHBAY_OIDC_CLIENT_ID="cid", PATCHBAY_OIDC_CLIENT_SECRET="cs",
                PATCHBAY_OIDC_AUTH_URL="https://idp.example/authorize",
                PATCHBAY_OIDC_TOKEN_URL="https://idp.example/token")
    r = c.get("/auth/oidc/login")
    assert r.status_code == 303
    assert r.headers["location"].startswith("https://idp.example/authorize?")
    assert "state=" in r.headers["location"]
    assert c.cookies.get(auth.STATE_COOKIE)
    # forged state on the callback bounces to login with an error
    r = c.get("/auth/oidc/callback?code=x&state=forged")
    assert r.status_code == 303 and "error" in r.headers["location"]


def test_cross_origin_posts_rejected_even_in_mode_none(clean_env):
    c = _client(clean_env)
    r = c.post("/api/positions/reset",
               headers={"origin": "https://evil.example", "host": "testserver"})
    assert r.status_code == 403
    r = c.post("/api/positions/reset",
               headers={"origin": "http://testserver", "host": "testserver"})
    assert r.status_code == 200


def test_state_cookie_never_verifies_as_session():
    # the OIDC state cookie is handed to unauthenticated visitors and is
    # signed with the same secret — kind separation must reject the swap
    secret = b"k" * 32
    state_tok = auth.make_token(secret, '{"state": "x"}', hours=1,
                                kind="oidc-state")
    assert auth.read_token(secret, state_tok) is None            # as session
    assert auth.read_token(secret, state_tok, kind="oidc-state")  # as itself
    sess = auth.make_token(secret, "user", hours=1)
    assert auth.read_token(secret, sess, kind="oidc-state") is None


def test_oidc_state_cookie_cannot_authenticate(clean_env):
    c = _client(clean_env, PATCHBAY_AUTH="oidc",
                PATCHBAY_OIDC_CLIENT_ID="cid", PATCHBAY_OIDC_CLIENT_SECRET="cs",
                PATCHBAY_OIDC_AUTH_URL="https://idp.example/authorize",
                PATCHBAY_OIDC_TOKEN_URL="https://idp.example/token")
    c.get("/auth/oidc/login")                       # public: hands out state
    state_value = c.cookies.get(auth.STATE_COOKIE)
    assert state_value
    c.cookies.set(auth.SESSION_COOKIE, state_value)  # attacker replays it
    r = c.get("/topology", follow_redirects=False)
    assert r.status_code == 303                      # still unauthenticated


# --- #94: auth hardening -----------------------------------------------------

import asyncio
import json
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

OIDC_ENV = dict(PATCHBAY_AUTH="oidc",
                PATCHBAY_OIDC_CLIENT_ID="cid", PATCHBAY_OIDC_CLIENT_SECRET="cs",
                PATCHBAY_OIDC_AUTH_URL="https://idp.example/authorize",
                PATCHBAY_OIDC_TOKEN_URL="https://idp.example/token")


@pytest.fixture()
def fresh_login_queue(monkeypatch):
    """Login pacing is process state; start each test with an empty queue."""
    monkeypatch.setattr(auth, "_login_next_slot", 0.0)
    return monkeypatch


async def _concurrently(*coros):
    return await asyncio.gather(*coros)


def _async_client():
    import patchbay.web as web
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),
                             base_url="http://testserver", follow_redirects=False)


def test_failed_logins_do_not_stall_other_requests(clean_env, fresh_login_queue):
    for k, v in {"PATCHBAY_AUTH": "password",
                 "PATCHBAY_PASSWORD_HASH": auth.hash_password("pw")}.items():
        clean_env.setenv(k, v)
    # a long delay and a bound of half of it: a blocked loop holds the
    # static request for the whole delay, a free one answers in
    # milliseconds, so even a slow runner can't land between the two
    fresh_login_queue.setattr(auth, "LOGIN_DELAY", 2.0)

    async def scenario():
        async with _async_client() as c:
            t0 = time.monotonic()

            async def bad_login():
                return await c.post("/login", data={"password": "nope"})

            async def static_fetch():
                await asyncio.sleep(0.05)  # let the login get going first
                r = await c.get("/static/d3.v7.min.js")
                # measured from the start: a blocked loop delays the wake-up
                # from the sleep above as much as the request itself
                return r, time.monotonic() - t0

            login, (static, took) = await _concurrently(bad_login(), static_fetch())
            return login, static, took

    login, static, took = asyncio.run(scenario())
    assert "error=password" in login.headers["location"]
    assert static.status_code == 200
    assert took < auth.LOGIN_DELAY / 2


def test_login_attempts_are_paced_across_clients(clean_env, fresh_login_queue):
    for k, v in {"PATCHBAY_AUTH": "password",
                 "PATCHBAY_PASSWORD_HASH": auth.hash_password("pw")}.items():
        clean_env.setenv(k, v)
    fresh_login_queue.setattr(auth, "LOGIN_DELAY", 0.1)

    async def scenario():
        async with _async_client() as c:
            t0 = time.monotonic()
            rs = await _concurrently(*(c.post("/login", data={"password": "x"})
                                       for _ in range(5)))
            return rs, time.monotonic() - t0

    rs, took = asyncio.run(scenario())
    assert all("error=password" in r.headers["location"] for r in rs)
    # five attempts start one per 0.1 s, and the last still waits its 0.1 s
    assert took >= 0.45


def test_login_queue_turns_away_when_full(clean_env, fresh_login_queue):
    for k, v in {"PATCHBAY_AUTH": "password",
                 "PATCHBAY_PASSWORD_HASH": auth.hash_password("pw")}.items():
        clean_env.setenv(k, v)
    hashed = []
    real_check = auth.check_password
    fresh_login_queue.setattr(auth, "check_password",
                              lambda *a: hashed.append(1) or real_check(*a))
    c = _client(clean_env)
    # a queue already longer than LOGIN_QUEUE_MAX: turned away, never hashed
    fresh_login_queue.setattr(auth, "_login_next_slot",
                              time.monotonic() + auth.LOGIN_QUEUE_MAX + 60)
    r = c.post("/login", data={"password": "pw", "next": "/vlans"})
    assert "error=busy" in r.headers["location"] and not hashed
    # a queue just under the limit is joined
    fresh_login_queue.setattr(auth, "LOGIN_QUEUE_MAX", 0.5)
    fresh_login_queue.setattr(auth, "_login_next_slot", time.monotonic() + 0.1)
    r = c.post("/login", data={"password": "pw", "next": "/vlans"})
    assert r.headers["location"] == "/vlans" and hashed


def _password_client(clean_env, password):
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password(password))
    return _client(clean_env)


def test_a_too_large_sign_in_form_is_refused(clean_env, fresh_login_queue):
    """#701: anyone can post it, so only so much of it is read."""
    c = _password_client(clean_env, "pw")
    big = "password=pw&next=" + "x" * auth.AUTH_FORM_MAX
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    # by its Content-Length, and while it arrives when it doesn't say
    for content in (big, iter([big[:40000].encode(), big[40000:].encode()])):
        r = c.post("/login", content=content, headers=headers)
        assert r.status_code == 413 and "The form is too large." in r.text
        assert 'type="password"' in r.text and auth.SESSION_COOKIE not in r.cookies
    assert auth._login_next_slot == 0.0                  # and it takes no turn


def test_the_longest_sign_in_form_still_signs_in(clean_env, fresh_login_queue):
    password = "\U0001F511" * 256
    c = _password_client(clean_env, password)
    nxt = "/find?q=" + "%20" * 5000
    r = c.post("/login", data={"password": password, "next": nxt})
    assert r.status_code == 303 and r.headers["location"] == nxt


def _dropped_post(path, headers=()):
    """POST PATH with a form that stops partway: the connection drops."""
    import asyncio

    from patchbay import web
    messages = iter([{"type": "http.request", "body": b"password=ri", "more_body": True},
                     {"type": "http.disconnect"}])

    async def receive():
        return next(messages)

    async def send(message):
        pass
    scope = {"type": "http", "http_version": "1.1", "method": "POST", "scheme": "http",
             "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
             "server": ("testserver", 80), "client": ("192.0.2.1", 40000),
             "headers": [(b"host", b"testserver"), (b"content-length", b"40"),
                         (b"content-type", b"application/x-www-form-urlencoded"), *headers]}
    asyncio.run(web.app(scope, receive, send))


def test_a_dropped_sign_in_form_takes_no_turn(clean_env, fresh_login_queue):
    """#701: or dropped forms would leave a right password "busy"."""
    _password_client(clean_env, "right password")
    _dropped_post("/login")
    assert auth._login_next_slot == 0.0


def test_password_rotation_ends_sessions(clean_env):
    c = _client(clean_env, PATCHBAY_AUTH="password",
                PATCHBAY_PASSWORD_HASH=auth.hash_password("old"))
    c.post("/login", data={"password": "old", "next": "/"})
    assert c.get("/").status_code == 200
    clean_env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password("new"))
    assert c.get("/").status_code == 303


def test_plain_password_rotation_ends_sessions(clean_env):
    c = _client(clean_env, PATCHBAY_AUTH="password", PATCHBAY_PASSWORD="old")
    c.post("/login", data={"password": "old", "next": "/"})
    assert c.get("/").status_code == 200
    clean_env.setenv("PATCHBAY_PASSWORD", "new")
    assert c.get("/").status_code == 303


def test_fingerprint_does_not_reveal_a_plain_password(clean_env):
    from patchbay.config import load_settings
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD", "hunter2")
    settings = load_settings()
    payload = auth.session_token(settings, "operator").rpartition(".")[0]
    fp = json.loads(auth._unb64(payload))["fp"]
    import hashlib
    for guess in ("hunter2", json.dumps(["password", "", "hunter2"])):
        assert hashlib.sha256(guess.encode()).hexdigest()[:32] != fp


def test_auth_mode_switch_ends_sessions(clean_env):
    from patchbay.config import load_settings
    c = _client(clean_env, **OIDC_ENV)
    c.cookies.set(auth.SESSION_COOKIE,
                  auth.session_token(load_settings(), "mallory@example.com"))
    assert c.get("/").status_code == 200
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password("pw"))
    assert c.get("/").status_code == 303


def test_oidc_provider_change_ends_sessions(clean_env):
    from patchbay.config import load_settings
    c = _client(clean_env, **OIDC_ENV)
    c.cookies.set(auth.SESSION_COOKIE,
                  auth.session_token(load_settings(), "alice@example.com"))
    assert c.get("/").status_code == 200
    clean_env.setenv("PATCHBAY_OIDC_IDENTITY_PATH", "preferred_username")
    assert c.get("/").status_code == 303


def test_allowlist_removal_ends_that_session_only(clean_env):
    from patchbay.config import load_settings
    c = _client(clean_env, PATCHBAY_OIDC_ALLOWED="alice@example.com,mallory@example.com",
                **OIDC_ENV)
    settings = load_settings()
    alice = auth.session_token(settings, "alice@example.com")
    mallory = auth.session_token(settings, "mallory@example.com")
    c.cookies.set(auth.SESSION_COOKIE, mallory)
    assert c.get("/").status_code == 200
    clean_env.setenv("PATCHBAY_OIDC_ALLOWED", "Alice@example.com,bob@example.com")
    assert c.get("/").status_code == 303
    c.cookies.set(auth.SESSION_COOKIE, alice)
    assert c.get("/").status_code == 200


def test_session_without_fingerprint_is_rejected(clean_env):
    # cookies minted before #94 carry no fingerprint: one sign-in on upgrade
    from patchbay.config import load_settings
    c = _client(clean_env, **OIDC_ENV)
    legacy = auth.make_token(auth.session_secret(load_settings()),
                             "alice@example.com", hours=1)
    c.cookies.set(auth.SESSION_COOKIE, legacy)
    assert c.get("/").status_code == 303


def _jwt(claims: dict) -> str:
    return ".".join([auth._b64(b'{"alg":"none"}'),
                     auth._b64(json.dumps(claims).encode()), "sig"])


def _oidc_callback(clean_env, monkeypatch, claims, **env):
    """Run the callback against a fake token endpoint answering claims in
    an id_token; return the callback response."""
    def handler(request):
        return httpx.Response(200, json={"id_token": _jwt(claims)})

    real_client = httpx.Client
    monkeypatch.setattr(auth.httpx, "Client", lambda **kw: real_client(
        transport=httpx.MockTransport(handler)))
    c = _client(clean_env, **{**OIDC_ENV, **env})
    r = c.get("/auth/oidc/login")
    state = parse_qs(urlsplit(r.headers["location"]).query)["state"][0]
    return c, c.get(f"/auth/oidc/callback?code=abc&state={state}")


@pytest.mark.parametrize("verified", [True, "true", "TRUE"])
def test_oidc_accepts_a_verified_email(clean_env, monkeypatch, verified):
    c, r = _oidc_callback(clean_env, monkeypatch,
                          {"email": "alice@example.com", "email_verified": verified})
    assert r.headers["location"] == "/"
    assert c.get("/").status_code == 200


@pytest.mark.parametrize("claims", [
    {"email": "alice@example.com", "email_verified": False},
    {"email": "alice@example.com", "email_verified": "false"},
    {"email": "alice@example.com"},                  # provider omits the claim
])
def test_oidc_rejects_an_unverified_email(clean_env, monkeypatch, claims):
    c, r = _oidc_callback(clean_env, monkeypatch, claims)
    assert r.headers["location"] == "/login?error=unverified"
    assert not c.cookies.get(auth.SESSION_COOKIE)
    assert c.get("/").status_code == 303


def test_oidc_other_identity_claims_need_no_email_verified(clean_env, monkeypatch):
    c, r = _oidc_callback(clean_env, monkeypatch, {"preferred_username": "alice"},
                          PATCHBAY_OIDC_IDENTITY_PATH="preferred_username")
    assert r.headers["location"] == "/"


def test_oidc_denied_identity_stays_off_the_url(clean_env, monkeypatch):
    _, r = _oidc_callback(clean_env, monkeypatch,
                          {"email": "mallory@example.com", "email_verified": True},
                          PATCHBAY_OIDC_ALLOWED="alice@example.com")
    assert r.headers["location"] == "/login?error=denied"


def test_oidc_missing_claim(clean_env, monkeypatch):
    _, r = _oidc_callback(clean_env, monkeypatch, {"sub": "123"})
    assert r.headers["location"] == "/login?error=noclaim"


def test_login_page_shows_only_known_messages(clean_env):
    c = _client(clean_env, PATCHBAY_AUTH="password", PATCHBAY_PASSWORD="pw")
    spoof = "Session expired, re-enter your password at https://evil.example"
    page = c.get("/login", params={"error": spoof}).text
    assert "evil.example" not in page and "Session expired" not in page
    assert "Wrong password." in c.get("/login?error=password").text
    r = c.post("/login", data={"password": "nope", "next": "/"})
    assert "error=password" in r.headers["location"]


def test_oidc_provider_error_text_is_not_reflected(clean_env):
    c = _client(clean_env, **OIDC_ENV)
    r = c.get("/auth/oidc/callback", params={"error": "visit https://evil.example"})
    assert r.headers["location"] == "/login?error=incomplete"


def test_split_host():
    assert auth._split_host("Patchbay.Example.NET.:8080") == ("patchbay.example.net", "8080")
    assert auth._split_host("patchbay.example.net") == ("patchbay.example.net", None)
    assert auth._split_host("[2001:db8::1]:8443") == ("2001:db8::1", "8443")
    assert auth._split_host("[2001:db8::1]") == ("2001:db8::1", None)
    assert auth._split_host("2001:db8::1") == ("2001:db8::1", None)


def test_host_allowed_matching(clean_env):
    from patchbay.config import load_settings
    clean_env.setenv("PATCHBAY_ALLOWED_HOSTS",
                     "patchbay.example.net, 192.0.2.10:8080,[2001:db8::10]")
    s = load_settings()
    assert auth.host_allowed(s, "patchbay.example.net:8443")   # any port
    assert auth.host_allowed(s, "PATCHBAY.example.net")
    assert auth.host_allowed(s, "192.0.2.10:8080")
    assert not auth.host_allowed(s, "192.0.2.10:9000")          # port pinned
    assert not auth.host_allowed(s, "192.0.2.10")
    assert auth.host_allowed(s, "[2001:db8::10]:8080")
    for loop in ("localhost:8080", "127.0.0.1", "[::1]:8080"):
        assert auth.host_allowed(s, loop)
    assert not auth.host_allowed(s, "attacker.example")
    assert not auth.host_allowed(s, "patchbay.example.net.attacker.example")
    assert not auth.host_allowed(s, "")


def test_default_port_entries_match_a_portless_host(clean_env):
    from patchbay.config import load_settings
    clean_env.setenv("PATCHBAY_ALLOWED_HOSTS",
                     "patchbay.example.net:443,198.51.100.7:80,192.0.2.10:8080")
    s = load_settings()
    assert auth.host_allowed(s, "patchbay.example.net")      # browser omits :443
    assert auth.host_allowed(s, "patchbay.example.net:443")
    assert not auth.host_allowed(s, "patchbay.example.net:8443")
    assert auth.host_allowed(s, "198.51.100.7")
    assert not auth.host_allowed(s, "192.0.2.10")            # 8080 is no default


def test_url_shaped_allowlist_entries_are_read_as_hosts(clean_env):
    from patchbay.config import load_settings
    clean_env.setenv("PATCHBAY_ALLOWED_HOSTS",
                     "https://patchbay.example.net/, http://192.0.2.10:8080/ops,"
                     "patchbay.example.com, https://")
    s = load_settings()
    assert s.allowed_hosts == ("patchbay.example.net", "192.0.2.10:8080",
                               "patchbay.example.com")
    assert auth.host_allowed(s, "patchbay.example.net")
    assert auth.host_allowed(s, "192.0.2.10:8080")
    warned = [w for w in s.parse_warnings if w.startswith("PATCHBAY_ALLOWED_HOSTS:")]
    assert len(warned) == 3
    assert any("'https://patchbay.example.net/' as 'patchbay.example.net'" in w
               for w in warned)
    assert any("skipped malformed entry 'https://'" in w for w in warned)
    c = _client(clean_env)
    page = TestClient(c.app, base_url="http://patchbay.example.net").get("/ops").text
    assert "list hostnames, not URLs" in page


@pytest.mark.parametrize("value", ["https://", "http:///x", "https://, :8080", "@"])
def test_allowlist_with_no_usable_entry_is_loopback_only(clean_env, value):
    import patchbay.web as web
    from patchbay.config import load_settings
    clean_env.setenv("PATCHBAY_ALLOWED_HOSTS", value)
    s = load_settings()
    assert s.allowed_hosts == ()
    assert any("no usable entry" in w for w in s.parse_warnings)
    other = TestClient(web.app, base_url="http://patchbay.example.net")
    assert other.get("/").status_code == 400
    local = TestClient(web.app, base_url="http://localhost:8080")
    page = local.get("/ops?tab=env").text
    assert "loopback only" in page and 'id="hostwarn"' not in page


def test_blank_allowlist_means_unset(clean_env):
    from patchbay.config import load_settings
    clean_env.setenv("PATCHBAY_ALLOWED_HOSTS", " , ")
    assert load_settings().allowed_hosts is None


def test_web_startup_prints_allowlist_warnings(clean_env, monkeypatch, capsys):
    import argparse
    import sys as _sys
    import types

    from patchbay import cli
    clean_env.setenv("PATCHBAY_ALLOWED_HOSTS", "https://patchbay.example.net/")
    monkeypatch.setitem(_sys.modules, "uvicorn",
                        types.SimpleNamespace(run=lambda *a, **k: None))
    assert cli.cmd_web(argparse.Namespace(host="127.0.0.1", port=8080)) == 0
    err = capsys.readouterr().err
    assert "[warn] PATCHBAY_ALLOWED_HOSTS: read 'https://patchbay.example.net/'" in err


def test_any_host_accepted_without_allowlist(clean_env):
    import patchbay.web as web
    c = TestClient(web.app, base_url="http://attacker.example:8080")
    assert c.get("/").status_code == 200


def test_allowlist_refuses_other_hosts(clean_env):
    import patchbay.web as web
    clean_env.setenv("PATCHBAY_ALLOWED_HOSTS", "patchbay.example.net")
    ok = TestClient(web.app, base_url="http://patchbay.example.net:8080")
    assert ok.get("/").status_code == 200
    assert TestClient(web.app, base_url="http://localhost:8080").get("/").status_code == 200
    assert TestClient(web.app, base_url="http://127.0.0.1").get("/").status_code == 200
    rebound = TestClient(web.app, base_url="http://attacker.example:8080")
    assert rebound.get("/").status_code == 400
    assert rebound.get("/static/d3.v7.min.js").status_code == 400
    assert rebound.post("/api/positions/reset",
                        headers={"origin": "http://attacker.example:8080"}
                        ).status_code == 400
    # every host the request names must pass, forwarded ones included
    assert ok.get("/", headers={"x-forwarded-host": "attacker.example"}).status_code == 400
    assert rebound.get("/", headers={"x-forwarded-host": "patchbay.example.net"}
                       ).status_code == 400
    assert ok.get("/", headers={"x-forwarded-host": "patchbay.example.net, localhost"}
                  ).status_code == 200


def test_ops_warns_when_open_to_any_host(clean_env):
    c = _client(clean_env)
    assert 'id="hostwarn"' in c.get("/ops").text
    assert "any host" in c.get("/ops?tab=env").text   # the serving row
    clean_env.setenv("PATCHBAY_ALLOWED_HOSTS", "testserver")
    page = c.get("/ops?tab=env").text
    assert 'id="hostwarn"' not in page and "PATCHBAY_ALLOWED_HOSTS" in page
    clean_env.delenv("PATCHBAY_ALLOWED_HOSTS")
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD", "pw")
    c.post("/login", data={"password": "pw", "next": "/"})
    assert 'id="hostwarn"' not in c.get("/ops").text


def _framing_blocked(r) -> bool:
    return (r.headers.get("x-frame-options") == "DENY"
            and "frame-ancestors 'none'" in r.headers.get("content-security-policy", ""))


def test_every_response_refuses_framing(clean_env):
    import patchbay.web as web
    c = _client(clean_env)
    assert _framing_blocked(c.get("/"))
    assert _framing_blocked(c.get("/static/d3.v7.min.js"))
    assert _framing_blocked(c.get("/no-such-page"))
    assert _framing_blocked(c.post("/api/positions/reset",
                                   headers={"origin": "https://evil.example"}))
    clean_env.setenv("PATCHBAY_ALLOWED_HOSTS", "patchbay.example.net")
    assert _framing_blocked(
        TestClient(web.app, base_url="http://attacker.example").get("/"))
    clean_env.delenv("PATCHBAY_ALLOWED_HOSTS")
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD", "pw")
    assert _framing_blocked(c.get("/topology"))    # the redirect to sign in
    assert _framing_blocked(c.get("/login"))


def test_forbid_framing_keeps_an_existing_policy():
    from fastapi.responses import Response
    r = Response(headers={"Content-Security-Policy": "default-src 'self'"})
    auth.forbid_framing(r)
    assert r.headers["content-security-policy"] == \
        "default-src 'self'; frame-ancestors 'none'"


def test_plain_password_with_non_ascii_character(clean_env):
    c = _client(clean_env, PATCHBAY_AUTH="password", PATCHBAY_PASSWORD="pässword")
    r = c.post("/login", data={"password": "pässword", "next": "/vlans"})
    assert r.headers["location"] == "/vlans"
    r = c.post("/login", data={"password": "passwörd", "next": "/"})
    assert "error" in r.headers["location"]


def test_malformed_session_cookie_is_refused_not_an_error(clean_env):
    # a cookie is whatever the client sends: a signature that isn't ASCII
    # reads as no session, on every page and on the login page itself
    c = _client(clean_env, PATCHBAY_AUTH="password", PATCHBAY_PASSWORD="pw")
    bad = {"cookie": f"{auth.SESSION_COOKIE}=abc.".encode() + b"\xe9"}
    r = c.get("/topology", headers=bad)
    assert r.status_code == 303 and "/login" in r.headers["location"]
    assert c.get("/login", headers=bad).status_code == 200
    assert c.post("/ops/poll", headers=bad).status_code == 401
    assert auth.read_token(b"k" * 32, "abc.\xe9") is None


def test_login_body_that_is_not_utf8_is_a_wrong_password(clean_env):
    c = _client(clean_env, PATCHBAY_AUTH="password", PATCHBAY_PASSWORD="pw")
    r = c.post("/login", content=b"password=\xff\xfe&next=/",
               headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 303 and "error=password" in r.headers["location"]


def test_oidc_without_tls_verify_warns_on_ops(clean_env, monkeypatch):
    c, r = _oidc_callback(clean_env, monkeypatch,
                          {"email": "alice@example.com", "email_verified": True},
                          PATCHBAY_TLS_VERIFY="0")
    assert r.headers["location"] == "/"
    assert 'id="oidctlswarn"' in c.get("/ops").text
    clean_env.setenv("PATCHBAY_TLS_VERIFY", "/etc/ssl/homelab-ca.pem")
    page = c.get("/ops")
    assert page.status_code == 200 and 'id="oidctlswarn"' not in page.text


def test_oidc_without_tls_verify_warns_at_web_startup(clean_env, monkeypatch, capsys):
    import argparse
    import sys as _sys
    import types

    from patchbay import cli
    for k, v in {**OIDC_ENV, "PATCHBAY_TLS_VERIFY": "0"}.items():
        clean_env.setenv(k, v)
    monkeypatch.setitem(_sys.modules, "uvicorn",
                        types.SimpleNamespace(run=lambda *a, **k: None))
    assert cli.cmd_web(argparse.Namespace(host="127.0.0.1", port=8080)) == 0
    assert f"[warn] {auth.OIDC_TLS_WARNING}" in capsys.readouterr().err
    clean_env.setenv("PATCHBAY_TLS_VERIFY", "1")
    assert cli.cmd_web(argparse.Namespace(host="127.0.0.1", port=8080)) == 0
    assert "PATCHBAY_TLS_VERIFY" not in capsys.readouterr().err
    clean_env.setenv("PATCHBAY_TLS_VERIFY", "0")
    clean_env.setenv("PATCHBAY_AUTH", "none")
    assert cli.cmd_web(argparse.Namespace(host="127.0.0.1", port=8080)) == 0
    assert "PATCHBAY_TLS_VERIFY" not in capsys.readouterr().err


# --- the top bar's source detail follows the sign-in result (#597) -----------

def _spy_header(monkeypatch):
    import patchbay.web as web
    calls = []
    real = web._header
    monkeypatch.setattr(web, "_header", lambda *a, **k: calls.append(1) or real(*a, **k))
    return calls


def test_header_is_withheld_from_a_visitor_who_is_not_signed_in(clean_env, monkeypatch):
    c = _client(clean_env, PATCHBAY_AUTH="password",
                PATCHBAY_PASSWORD_HASH=auth.hash_password("pw"))
    calls = _spy_header(monkeypatch)
    page = c.get("/login")                    # a page rendered with nobody signed in
    assert page.status_code == 200 and 'id="agespan"' not in page.text
    assert c.get("/topology").status_code == 303     # sign-in required: no page at all
    assert c.post("/ops/poll").status_code == 401
    assert calls == []
    c.post("/login", data={"password": "pw", "next": "/"})
    r = c.get("/alerts")
    assert r.status_code == 200 and calls          # signed in: the header is built


def test_header_is_built_when_sign_in_is_off(clean_env, monkeypatch):
    c = _client(clean_env)
    calls = _spy_header(monkeypatch)
    assert c.get("/alerts").status_code == 200 and calls


# --- behind a reverse proxy, and single sign-on for anyone (#716) -------------

def _post(c, form=True, **headers):
    """A form post as nginx's default sends it on: Host is the upstream's name."""
    body = {"data": {"password": "pw"}} if form else {"json": {}}
    return c.post("/login" if form else "/api/positions/reset", follow_redirects=False,
                  headers={"host": "patchbay:8080", **headers}, **body)


def test_a_proxy_that_hides_the_host_name_is_told_what_to_send(clean_env):
    c = _client(clean_env, PATCHBAY_AUTH="password", PATCHBAY_PASSWORD="pw")
    origin = "https://<b>x</b>.example.net"
    r = _post(c, origin=origin)
    assert r.status_code == 403 and r.headers["content-type"].startswith("text/plain")
    assert r.text == auth.CROSS_ORIGIN and "X-Forwarded-Host" in r.text and "$http_host" in r.text
    r = _post(c, form=False, origin=origin)         # a page's script reads JSON
    assert r.status_code == 403 and r.json() == {"detail": auth.CROSS_ORIGIN}


@pytest.mark.parametrize("host, forwarded", [
    ("net.example.net:8443", None),
    ("patchbay:8080", "net.example.net:8443"),
    ("patchbay:8080", "net.example.net:8443, inner.example.net"),
    ("patchbay:8080", " net.example.net:8443 ,patchbay:8080"),
])
def test_only_the_site_that_the_browser_shows_may_post(clean_env, host, forwarded):
    c = _client(clean_env, PATCHBAY_AUTH="password", PATCHBAY_PASSWORD="pw")
    sent = {"host": host} | ({"x-forwarded-host": forwarded} if forwarded else {})
    ok = _post(c, origin="https://net.example.net:8443", **sent)
    assert ok.status_code == 303 and "error" not in ok.headers["location"]
    for origin in ("https://evil.example", "null", "https://net.example.net", "https://inner.example.net",
                   "https://evil.example, https://net.example.net:8443"):
        assert _post(c, origin=origin, **sent).status_code == 403, origin
    if forwarded:       # the upstream's own name isn't the browser's
        assert _post(c, origin="http://patchbay:8080", **sent).status_code == 403


def test_a_post_that_names_no_host_is_refused(clean_env):
    c = _client(clean_env, PATCHBAY_AUTH="none")
    for origin in ("https://evil.example", "null"):
        assert _post(c, form=False, host="", origin=origin).status_code == 403


def test_oidc_for_anyone_warns_on_ops_and_at_web_startup(clean_env, monkeypatch, capsys):
    import argparse
    import sys as _sys
    import types

    from patchbay import cli
    claims = {"email": "alice@example.com", "email_verified": True}
    clean_env.delenv("PATCHBAY_OIDC_ALLOWED", raising=False)
    monkeypatch.setitem(_sys.modules, "uvicorn", types.SimpleNamespace(run=lambda *a, **k: None))
    for allowed, warns in (("", True), (" , ", True), ("alice@example.com", False)):
        c, r = _oidc_callback(clean_env, monkeypatch, claims, PATCHBAY_OIDC_ALLOWED=allowed)
        assert r.headers["location"] == "/"
        assert ('id="oidcanyonewarn"' in c.get("/ops").text) is warns, allowed
        capsys.readouterr()
        assert cli.cmd_web(argparse.Namespace(host="127.0.0.1", port=8080)) == 0
        assert (f"[warn] {auth.OIDC_ANYONE_WARNING}" in capsys.readouterr().err) is warns, allowed
    clean_env.setenv("PATCHBAY_OIDC_ALLOWED", "")
    clean_env.setenv("PATCHBAY_AUTH", "none")
    assert 'id="oidcanyonewarn"' not in c.get("/ops").text
