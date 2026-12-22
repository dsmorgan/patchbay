"""A refusal is a page for a browser and JSON for a script (#619)."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from patchbay import auth, db
from patchbay.config import load_settings

# what a browser sends for a page, and what fetch() and curl send
BROWSER = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
SCRIPT = {"Accept": "*/*"}
RAIL = 'class="rail"'


@pytest.fixture()
def open_client(clean_env):
    from patchbay import web
    with TestClient(web.app, follow_redirects=False) as c:
        yield c


@pytest.fixture()
def locked_client(clean_env):
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password("pw"))
    from patchbay import web
    with TestClient(web.app, follow_redirects=False) as c:
        yield c


def sign_in(client):
    client.cookies.set(auth.SESSION_COOKIE, auth.session_token(load_settings(), "operator"))


@pytest.mark.parametrize("path,status,says", [
    ("/device/nope", 404, "Unknown device: nope"),
    ("/configs/nope", 503, "Oxidized isn&#39;t set up as a data source"),
    ("/backups", 403, "Sign-in is off"),
    ("/setup/wizard", 403, "The setup wizard takes a signed-in session."),
    ("/settings/nope", 404, "Settings has no such section."),
    ("/nowhere", 404, "There is no page at this address."),
])
def test_a_browser_gets_a_page_in_the_shell_and_a_script_gets_json(open_client, path, status,
                                                                  says):
    page = open_client.get(path, headers=BROWSER)
    assert page.status_code == status
    assert page.headers["content-type"].startswith("text/html")
    assert RAIL in page.text and says in page.text
    for headers in (SCRIPT, {"Accept": "application/json"},
                    {"Accept": "application/json, text/html"}):
        r = open_client.get(path, headers=headers)
        assert r.status_code == status and "detail" in r.json()


def test_addresses_for_programs_stay_json(open_client):
    for path in ("/api/nope", "/metrics", "/healthz/nope"):
        r = open_client.get(path, headers=BROWSER)
        assert r.status_code == 404 and r.json() == {"detail": "Not Found"}, path


def test_the_message_is_escaped(open_client):
    r = open_client.get("/device/%3Cscript%3Ex", headers=BROWSER)
    assert r.status_code == 404
    assert "<script>x" not in r.text and "&lt;script&gt;x" in r.text


def test_headers_are_kept(open_client, monkeypatch):
    from fastapi import HTTPException

    from patchbay import web

    def busy(*a, **k):
        raise HTTPException(503, "busy", headers={"Retry-After": "5",
                                                 "WWW-Authenticate": "Bearer"})

    monkeypatch.setattr(web.device_view, "device_page", busy)
    r = open_client.get("/device/x", headers=BROWSER)
    assert r.status_code == 503 and "<!doctype html>" in r.text
    assert r.headers["retry-after"] == "5" and r.headers["www-authenticate"] == "Bearer"
    assert r.headers["x-frame-options"] == "DENY"


def test_the_sign_in_gate_is_as_it_was(locked_client):
    with db.connect(load_settings().db_path) as c:
        db.init(c)
    for path in ("/device/nope", "/nowhere", "/backups"):
        r = locked_client.get(path, headers=BROWSER)
        assert r.status_code == 303 and r.headers["location"].startswith("/login"), path
    r = locked_client.post("/ops/poll", headers=BROWSER)
    assert r.status_code == 401 and r.text == "authentication required"


def test_a_visitor_who_isnt_signed_in_sees_no_rail_and_no_message(locked_client):
    # /static/ is open to anyone, so its 404 reaches the error page
    r = locked_client.get("/static/secret-device", headers=BROWSER)
    assert r.status_code == 404 and "Page not found" in r.text
    for hidden in (RAIL, 'class="rail-totals', "Go to Overview", "secret-device", "no page at"):
        assert hidden not in r.text


def test_signed_in_the_page_has_the_rail(locked_client):
    sign_in(locked_client)
    r = locked_client.get("/device/nope", headers=BROWSER)
    assert r.status_code == 404 and RAIL in r.text and "Unknown device: nope" in r.text


def test_an_unreadable_sign_in_shows_no_rail_and_no_ages(locked_client, monkeypatch):
    # the sign-in mode reads "none" then, which says nothing about the visitor
    from patchbay import access
    monkeypatch.setattr(access, "stored", lambda *a, **k: access.UNKNOWN)
    monkeypatch.delenv("PATCHBAY_AUTH")
    monkeypatch.delenv("PATCHBAY_PASSWORD_HASH")
    assert load_settings().signin_unreadable
    r = locked_client.get("/static/nope", headers=BROWSER)
    assert r.status_code == 404
    for hidden in (RAIL, 'class="rail-totals', 'id="agespan"', "Go to Overview"):
        assert hidden not in r.text


def test_a_locked_database_gives_the_bare_page_at_once(open_client, monkeypatch):
    import sqlite3
    import time

    # sign-in said by the environment: otherwise the gate answers 503
    monkeypatch.setenv("PATCHBAY_AUTH", "none")
    assert RAIL in open_client.get("/nowhere", headers=BROWSER).text
    lock = sqlite3.connect(load_settings().db_path)
    try:
        lock.execute("PRAGMA locking_mode = EXCLUSIVE")
        lock.execute("BEGIN EXCLUSIVE")
        lock.execute("CREATE TABLE IF NOT EXISTS held (x)")
        start = time.monotonic()
        r = open_client.get("/nowhere", headers=BROWSER)
        assert time.monotonic() - start < 10
    finally:
        lock.close()
    assert r.status_code == 404 and RAIL not in r.text and "Page not found" in r.text


@pytest.mark.parametrize("accept,page", [
    ("TEXT/HTML", True),
    ("text/html;q=0", False),
    ("text/html; q=0.0, */*", False),
    ("Application/JSON, text/html", False),
    ("text/html, application/json;q=0", True),
])
def test_accept_is_read_without_case_and_with_q(open_client, accept, page):
    r = open_client.get("/nowhere", headers={"Accept": accept})
    assert r.headers["content-type"].startswith("text/html") is page


def test_a_page_that_answers_a_post_never_reloads_itself(open_client):
    assert "const POSTED = false;" in open_client.get("/", headers=BROWSER).text
    # error.html, and login_refused.html for a Settings form
    for path, data in (("/alerts/silences", {"kind": "nope"}),
                       ("/settings/devices/add", {"name": "x"})):
        r = open_client.post(path, data=data, headers=BROWSER)
        assert r.status_code >= 400 and "const POSTED = true;" in r.text, path
