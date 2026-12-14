"""The MCP token created on Settings (#340): stored as a hash, shown once,
gating /mcp without a restart, and in no other output."""

import logging
import sqlite3

import pytest
from fastapi.testclient import TestClient

from patchbay import auth, cli, db, mcp_token, snapshot
from patchbay.config import load_settings

INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                   "clientInfo": {"name": "pytest", "version": "0"}}}
ACCEPT = {"Accept": "application/json, text/event-stream",
          "MCP-Protocol-Version": "2025-11-25"}
ENV_TOKEN = "env-token-77c1e0"


def _bearer(token):
    return {**ACCEPT, "Authorization": f"Bearer {token}"}


@pytest.fixture()
def signed_in(clean_env):
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password("pw"))
    from patchbay import web
    with TestClient(web.app, follow_redirects=False) as c:
        c.cookies.set(auth.SESSION_COOKIE, auth.session_token(load_settings(), "operator"))
        yield c


SAME = {"Origin": "http://testserver"}


def _expect(c):
    from patchbay import web
    conn = web._conn()
    try:
        return mcp_token.version(mcp_token.read(conn))
    finally:
        conn.close()


def _create(c):
    r = c.post(f"/settings/mcp-token?expect={_expect(c)}", headers=SAME)
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    start = r.text.index('value="') + len('value="')
    return r.text[start:r.text.index('"', start)]


def _db_text(path, tables=("app_state", "settings", "settings_history")):
    c = sqlite3.connect(path)
    try:
        return "\n".join(str(row) for t in tables
                         for row in c.execute(f"SELECT * FROM {t}"))
    finally:
        c.close()


def test_created_token_opens_mcp_at_once_and_revoking_closes_it(signed_in):
    c = signed_in
    assert c.post("/mcp", headers=_bearer("x"), json=INIT).status_code == 404
    token = _create(c)
    assert len(token) >= 43
    assert c.post("/mcp", headers=_bearer(token), json=INIT).status_code == 200
    assert c.post("/mcp", headers=_bearer(token + "x"), json=INIT).status_code == 401
    r = c.post(f"/settings/mcp-token/revoke?expect={_expect(c)}", headers=SAME)
    assert r.status_code == 303 and r.headers["location"] == "/settings/access#mcp"
    assert c.post("/mcp", headers=_bearer(token), json=INIT).status_code == 404


def test_a_new_token_replaces_the_old_one(signed_in):
    first, second = _create(signed_in), _create(signed_in)
    assert first != second
    assert signed_in.post("/mcp", headers=_bearer(first), json=INIT).status_code == 401
    assert signed_in.post("/mcp", headers=_bearer(second), json=INIT).status_code == 200


def test_only_a_hash_is_stored(signed_in, clean_env):
    token = _create(signed_in)
    path = load_settings(read_db=False).db_path
    assert token not in _db_text(path)
    raw = open(path, "rb").read()
    assert token.encode() not in raw
    conn = sqlite3.connect(path)
    held = mcp_token.read(conn)
    assert held[0] == mcp_token.digest(token) != token
    assert mcp_token.matches(token, held[0]) and not mcp_token.matches("nope", held[0])


def test_the_token_is_in_no_other_output(signed_in, clean_env, tmp_path, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    token = _create(signed_in)
    outputs = []
    for path in ("/settings", "/ops", "/", "/settings/mcp-token/revoke"):
        outputs.append(signed_in.get(path).text if path != "/settings/mcp-token/revoke" else "")
    # a second visit to the page that showed it shows nothing
    assert signed_in.get("/settings/mcp-token").status_code in (404, 405)
    s = load_settings(read_db=False)
    # the hash lives only in app_state; settings and history never hold it
    outputs.append(_db_text(s.db_path, ("settings", "settings_history")))
    assert token not in _db_text(s.db_path)
    outputs.append(caplog.text)
    # settings export
    assert cli.main(["settings", "export"]) == 0
    outputs.append(capsys.readouterr().out)
    # snapshot
    settings = load_settings()
    snap = snapshot.write_snapshot(settings, str(tmp_path / "snap.html"))
    outputs.append(snap.read_text())
    # MCP output
    r = signed_in.post("/mcp", headers=_bearer(token), json=INIT)
    outputs.append(r.text)
    outputs.append(caplog.text)
    for text in outputs:
        assert token not in text
        assert mcp_token.digest(token) not in text


def test_history_records_create_and_revoke_without_the_token(signed_in):
    token = _create(signed_in)
    signed_in.post(f"/settings/mcp-token/revoke?expect={_expect(signed_in)}", headers=SAME)
    html = signed_in.get("/settings/file").text
    assert "MCP token" in html and "created" in html and "revoked" in html
    assert token not in html and mcp_token.digest(token) not in html


def test_settings_says_when_it_was_created(signed_in):
    assert "No token is set" in signed_in.get("/settings/access").text
    _create(signed_in)
    html = signed_in.get("/settings/access").text
    assert "A token exists, created" in html and "Revoke the token" in html


def test_env_token_wins_and_disables_the_controls(signed_in, clean_env):
    token = _create(signed_in)
    clean_env.setenv("PATCHBAY_MCP_TOKEN", ENV_TOKEN)
    assert signed_in.post("/mcp", headers=_bearer(ENV_TOKEN), json=INIT).status_code == 200
    # the stored token doesn't open /mcp while the env one is set
    assert signed_in.post("/mcp", headers=_bearer(token), json=INIT).status_code == 401
    html = signed_in.get("/settings/access").text
    assert "The env file sets the token" in html and "Revoke the token" not in html
    assert signed_in.post("/settings/mcp-token", headers=SAME).status_code == 409
    assert signed_in.post(f"/settings/mcp-token/revoke?expect={_expect(signed_in)}", headers=SAME).status_code == 409
    clean_env.delenv("PATCHBAY_MCP_TOKEN")
    assert signed_in.post("/mcp", headers=_bearer(token), json=INIT).status_code == 200


def test_sign_in_off_has_no_controls(clean_env):
    from patchbay import web
    with TestClient(web.app, follow_redirects=False) as c:
        html = c.get("/settings/access").text
        assert "Sign-in is off, so the token can't be created here" in html
        assert "Create a token" not in html
        assert c.post("/settings/mcp-token", headers=SAME).status_code == 403
        assert c.post(f"/settings/mcp-token/revoke?expect={_expect(c)}", headers=SAME).status_code == 403


def test_create_needs_a_session_and_the_csrf_check(signed_in):
    r = signed_in.post("/settings/mcp-token", headers={"Origin": "https://evil.example.net"})
    assert r.status_code == 403
    assert signed_in.post("/mcp", headers=_bearer("x"), json=INIT).status_code == 404
    signed_in.cookies.clear()
    r = signed_in.post("/settings/mcp-token")
    assert r.status_code in (303, 401, 403)
    assert signed_in.post("/mcp", headers=_bearer("x"), json=INIT).status_code == 404


def test_revoke_without_a_token_is_harmless(signed_in):
    assert signed_in.post(f"/settings/mcp-token/revoke?expect={_expect(signed_in)}", headers=SAME).status_code == 303
    html = signed_in.get("/settings/access").text
    assert "revoked" not in html


def test_a_reload_cannot_replace_the_token_that_was_shown(signed_in):
    token = _create(signed_in)
    # the form that made it said "no token yet": posting it again is refused
    r = signed_in.post("/settings/mcp-token?expect=", headers=SAME)
    assert r.status_code == 409
    assert signed_in.post("/mcp", headers=_bearer(token), json=INIT).status_code == 200


def test_a_post_that_names_no_origin_is_refused(signed_in):
    assert signed_in.post("/settings/mcp-token?expect=").status_code == 403
    r = signed_in.post("/settings/mcp-token?expect=", headers={"Sec-Fetch-Site": "same-origin"})
    assert r.status_code == 200
