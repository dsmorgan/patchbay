"""Stack health on Ops and the support bundle (#352)."""

import json
import os
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from patchbay import auth, db, managed, settings_store, stack_health
from patchbay.config import environment, load_settings

TOKEN = "9|Linktokensecretlinktokensecret99"
UNIFI_PASSWORD = "unifi-pass-Zq81xw-secret"
MCP = "mcp-token-Pl39vb-secret"
LOGIN_PASSWORD = "device-login-Rv47kq secret"
PASSWORD = "operator-pass-secret"
COMMUNITY = "snmp-community-Qx72-secret"
AUTH_PW = "snmp-auth-Wk40-secret"
PRIV_PW = "snmp-priv-Hn18-secret"
NOW = 1_800_000_000.0


def stamp(t):
    """LibreNMS 26.11's format: ISO 8601 UTC."""
    return time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime(t))


@pytest.fixture()
def stack_dirs(clean_env, tmp_path):
    link, cb = tmp_path / "link", tmp_path / "link-cb"
    link.mkdir()
    cb.mkdir()
    (link / "monitor.json").write_text(json.dumps({
        "format": 1, "role": "monitor", "engine": "librenms", "address": "http://monitor:8000",
        "account": "patchbay", "token_id": 9, "token": TOKEN}))
    (cb / "config-backup.json").write_text(json.dumps({
        "format": 1, "role": "config-backup", "engine": "oxidized",
        "address": "http://config-backup:8888"}))
    clean_env.setattr(managed, "LINK_DIR", str(link))
    clean_env.setattr(managed, "CONFIG_BACKUP_DIR", str(cb))
    return link, cb


def engines(monkeypatch, handler):
    """Both engines answer through `handler(request) -> httpx.Response`."""
    def make(settings, name, base):
        return httpx.Client(transport=httpx.MockTransport(handler), base_url=base)
    monkeypatch.setattr(stack_health, "_client", make)


def healthy(request):
    path = request.url.path
    if path == "/api/v0/system":
        assert request.headers["X-Auth-Token"] == TOKEN
        return httpx.Response(200, json={"status": "ok", "system": [{
            "local_ver": "26.1.0", "database_ver": "10.11.6-MariaDB", "db_schema": 300}]})
    if path == "/api/v0/devices":
        return httpx.Response(200, json={"devices": [
            {"last_polled": stamp(NOW - 120)}, {"last_polled": stamp(NOW - 600)}]})
    if path == "/nodes.json":
        return httpx.Response(200, json=[
            {"name": "sw1.example.net", "last": {"status": "success", "end": "2026-12-13 04:00:00 UTC"}}])
    if path == "/version":
        return httpx.Response(200, text="Oxidized 0.30.1")
    return httpx.Response(404)


def settings_now():
    return load_settings()


def test_what_patchbay_doesnt_check_is_unknown(stack_dirs, monkeypatch, client):
    """#618: gray, and neither healthy nor a problem."""
    c, _ = client
    engines(monkeypatch, healthy)
    monitor, _ = stack_health.rows(settings_now(), now=NOW)
    cache = {p["name"]: p["state"] for p in monitor["parts"]}["Cache"]
    assert cache == "unknown" and monitor["state"] == "ok" and monitor["next"] is None

    import dataclasses
    settings = settings_now()
    typed = dataclasses.replace(settings, managed=tuple(
        dataclasses.replace(m, state="shadowed") for m in settings.managed))
    rows = stack_health.rows(typed, now=NOW)
    assert [r["state"] for r in rows] == ["unknown", "unknown"]
    assert all(r["next"] is None and r["errors"] == [] for r in rows)
    monkeypatch.setattr(stack_health, "rows", lambda *a, **k: rows)
    cards = _cards(c.get("/ops/stack-health").text)
    for card in cards:
        assert 'data-state="unknown"' in card and 'class="dot off"' in card
        assert "not checked" in card and '<details class="eng-details">' in card
        assert "var(--muted)" in card and "var(--ok)" not in card


def test_no_managed_engines_no_rows(clean_env, monkeypatch):
    monkeypatch.setattr(managed, "LINK_DIR", "/nonexistent/link")
    monkeypatch.setattr(managed, "CONFIG_BACKUP_DIR", "/nonexistent/link-cb")
    assert stack_health.rows(settings_now()) == []


def test_healthy_engines(stack_dirs, monkeypatch):
    engines(monkeypatch, healthy)
    monitor, backup = stack_health.rows(settings_now(), now=NOW)
    assert monitor["state"] == "ok" and monitor["version"] == "26.1.0"
    assert monitor["last_work_ago"] == "2 min" and monitor["next"] is None
    names = {p["name"]: p for p in monitor["parts"]}
    assert set(names) == {"Database", "Poller", "Cache"}
    assert "10.11.6-MariaDB" in names["Database"]["text"]
    assert backup["state"] == "ok" and backup["version"] == "0.30.1"


def test_an_unreachable_engine_names_the_next_level(stack_dirs, monkeypatch):
    def down(request):
        raise httpx.ConnectError("no route")
    engines(monkeypatch, down)
    monitor, backup = stack_health.rows(settings_now(), now=NOW)
    assert monitor["state"] == backup["state"] == "fail"
    assert "docker compose logs monitor monitor-poller" in monitor["next"]["docker"]
    assert "docker compose ps" in monitor["next"]["docker"]
    assert "docker compose logs config-backup" in backup["next"]["docker"]
    assert "patchbay-monitor" in monitor["next"]["podman"]


def test_a_refused_token_and_a_stale_poller(stack_dirs, monkeypatch):
    engines(monkeypatch, lambda r: httpx.Response(401, json={"message": "no"}))
    monitor, _ = stack_health.rows(settings_now(), now=NOW)
    assert monitor["state"] == "fail" and "401" in monitor["errors"][0]

    def old(request):
        if request.url.path == "/api/v0/devices":
            return httpx.Response(200, json={"devices": [{"last_polled": stamp(NOW - 3 * 3600)}]})
        return healthy(request)
    engines(monkeypatch, old)
    monitor, _ = stack_health.rows(settings_now(), now=NOW)
    assert monitor["state"] == "warn" and monitor["next"]
    assert "3 h" in monitor["errors"][0]


def test_nodes_without_a_good_backup_warn(stack_dirs, monkeypatch):
    def bad(request):
        if request.url.path == "/nodes.json":
            return httpx.Response(200, json=[
                {"name": "sw1", "last": {"status": "no_connection"}},
                {"name": "sw2", "last": {"status": "success", "end": "2026-12-13 04:00:00 UTC"}}])
        return healthy(request)
    engines(monkeypatch, bad)
    _, backup = stack_health.rows(settings_now(), now=NOW)
    assert backup["state"] == "warn" and "1 of 2" in backup["errors"][0]
    assert "sw1" not in json.dumps(backup)          # no device names


def test_an_engine_that_isnt_ready_is_a_row_with_its_reason(stack_dirs, monkeypatch):
    (stack_dirs[0] / "monitor.json").unlink()
    engines(monkeypatch, healthy)
    monitor, backup = stack_health.rows(settings_now(), now=NOW)
    assert monitor["state"] == "fail" and "link file" in monitor["errors"][0]
    assert monitor["next"] and backup["state"] == "ok"


# --- Ops and the bundle -----------------------------------------------------------

@pytest.fixture()
def client(stack_dirs, tmp_path, monkeypatch):
    monkeypatch.setenv("PATCHBAY_AUTH", "password")
    monkeypatch.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password(PASSWORD))
    monkeypatch.setenv("PATCHBAY_MCP_TOKEN", MCP)
    monkeypatch.setenv("UNIFI_URL", "https://unifi.example.net")
    monkeypatch.setenv("UNIFI_USER", "patchbay")
    monkeypatch.setenv("UNIFI_PASS", UNIFI_PASSWORD)
    monkeypatch.setenv("PATCHBAY_KEY_FILE", str(tmp_path / "patchbay.key"))
    with db.connect(str(tmp_path / "test.db")) as c:
        db.init(c)
    settings = load_settings()
    from patchbay import web
    with TestClient(web.app, follow_redirects=False) as c:
        c.cookies.set(auth.SESSION_COOKIE, auth.session_token(settings, "operator"))
        yield c, settings


def test_ops_loads_the_panel_and_offers_the_bundle(client, monkeypatch):
    c, _ = client
    engines(monkeypatch, healthy)
    assert 'id="stack-health-panel"' in c.get("/ops").text
    r = c.get("/ops/stack-health")
    assert r.status_code == 200 and 'class="card stack-engine"' in r.text and "26.1.0" in r.text
    assert "/ops/support-bundle" in c.get("/ops").text


def test_ops_without_managed_engines_has_no_panel(clean_env, monkeypatch):
    monkeypatch.setattr(managed, "LINK_DIR", "/nonexistent/link")
    monkeypatch.setattr(managed, "CONFIG_BACKUP_DIR", "/nonexistent/link-cb")
    from patchbay import web
    with TestClient(web.app) as c:
        assert "stack-health" not in c.get("/ops").text
        assert "stack-engine" not in c.get("/ops/stack-health").text


def test_the_bundle_takes_a_signed_in_session(stack_dirs, clean_env):
    from patchbay import web
    with TestClient(web.app) as c:      # sign-in off
        assert c.get("/ops/support-bundle").status_code == 403


def test_the_bundle_holds_no_secret(client, monkeypatch):
    c, settings = client

    def leaky(request):
        # an engine that echoes the credentials back in an error
        return httpx.Response(500, json={"message": f"{TOKEN} {UNIFI_PASSWORD} {MCP}"})
    engines(monkeypatch, leaky)
    c.get("/ops")                       # the first start imports the settings
    with db.connect(settings.db_path) as conn:
        # saved SNMP credentials (#354): the secrets are sealed, never in the export
        def snmp(doc):
            return {**doc, "snmp_credentials": [
                {"name": "switches", "version": "v2c"},
                {"name": "core", "version": "v3", "user": "monitor", "level": "authPriv",
                 "auth_protocol": "SHA", "privacy_protocol": "AES"}],
                "devices": [{"name": "sw1.example.net", "address": "192.0.2.10",
                             "snmp": "switches"}]}
        settings_store.change_devices(conn, environment(), "test", snmp, {
            "switches": {"community": COMMUNITY},
            "core": {"auth_password": AUTH_PW, "privacy_password": PRIV_PW}})
        db.set_state(conn, "last_poll", json.dumps({"ts": NOW, "lines": [
            f"[fail] unifi: login refused with {UNIFI_PASSWORD}", "[ok]   opnsense: fine"]}))
        conn.commit()
        # a config backup login's password (#356) stays out of the settings too
        settings_store.change_logins(conn, dict(os.environ), "operator", lambda doc, saved: ({
            **doc, "logins": [{"name": "switches", "user": "backup"}],
            "device_logins": [{"device": "sw1.example.net", "login": "switches",
                               "model": "ios"}]},
            {"switches": LOGIN_PASSWORD}))
        assert settings_store.read(conn).login_secrets
    r = c.get("/ops/support-bundle", headers={"Sec-Fetch-Site": "same-origin"})
    assert r.status_code == 200
    assert r.headers["content-disposition"].startswith("attachment")
    assert r.headers["cache-control"] == "no-store"
    for secret in (TOKEN, TOKEN.split("|")[1], UNIFI_PASSWORD, MCP, PASSWORD, LOGIN_PASSWORD,
                   COMMUNITY, AUTH_PW, PRIV_PW):
        assert secret not in r.text
    doc = r.json()
    assert 'name = "switches"' in doc["settings"] and "sw1.example.net" in doc["settings"]
    assert doc["format"] == 1 and doc["patchbay"] and doc["settings"]
    assert {e["role"] for e in doc["engines"]} == {"monitor", "config-backup"}
    assert any("unifi" in l for l in doc["poll_errors"])
    assert "[removed]" in r.text


def test_the_bundle_leaves_out_config_text(client, monkeypatch):
    c, _ = client
    config = "enable secret 5 $1$abcd$Zzzzzzzzzzzzzzzzzz"

    def with_config(request):
        if request.url.path == "/nodes.json":
            return httpx.Response(200, json=[{"name": "sw1", "last": {"status": "success"},
                                              "config": config}])
        return healthy(request)
    engines(monkeypatch, with_config)
    assert config not in c.get("/ops/support-bundle").text


def test_a_failed_device_list_leaves_one_database_row(stack_dirs, monkeypatch):
    def partial(request):
        if request.url.path == "/api/v0/devices":
            return httpx.Response(500)
        return healthy(request)
    engines(monkeypatch, partial)
    monitor, _ = stack_health.rows(settings_now(), now=NOW)
    parts = [(p["name"], p["state"]) for p in monitor["parts"]]
    assert parts.count(("Database", "ok")) == 1 and ("Database", "fail") not in parts
    assert ("Poller", "fail") in parts and monitor["state"] == "fail"


def test_a_forbidden_account_isnt_a_token_problem(stack_dirs, monkeypatch):
    engines(monkeypatch, lambda r: httpx.Response(403))
    monitor, _ = stack_health.rows(settings_now(), now=NOW)
    assert "role" in monitor["errors"][0] and "rotate" not in monitor["errors"][0]


def test_odd_nodes_and_versions(stack_dirs, monkeypatch):
    def odd(request):
        if request.url.path == "/nodes.json":
            return httpx.Response(200, json=[{"name": "a", "last": None},
                                             {"name": "b", "status": "never"}, "junk"])
        if request.url.path == "/version":
            return httpx.Response(200, text="<html>not a version</html>")
        return healthy(request)
    engines(monkeypatch, odd)
    _, backup = stack_health.rows(settings_now(), now=NOW)
    assert backup["state"] == "warn" and backup["version"] is None


def test_the_bundle_without_engines_is_still_valid(clean_env, monkeypatch):
    monkeypatch.setattr(managed, "LINK_DIR", "/nonexistent/link")
    monkeypatch.setattr(managed, "CONFIG_BACKUP_DIR", "/nonexistent/link-cb")
    doc = stack_health.bundle(settings_now(), [], {}, "x = 1\n")
    assert doc["engines"] == [] and doc["stack"] is None


def test_ops_offers_the_bundle_without_managed_engines_only_when_signed_in(clean_env, monkeypatch, tmp_path):
    monkeypatch.setattr(managed, "LINK_DIR", "/nonexistent/link")
    monkeypatch.setattr(managed, "CONFIG_BACKUP_DIR", "/nonexistent/link-cb")
    from patchbay import web
    with TestClient(web.app) as c:                      # sign-in off
        assert "/ops/support-bundle" not in c.get("/ops").text
    monkeypatch.setenv("PATCHBAY_AUTH", "password")
    monkeypatch.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password(PASSWORD))
    settings = load_settings()
    with TestClient(web.app, follow_redirects=False) as c:
        c.cookies.set(auth.SESSION_COOKIE, auth.session_token(settings, "operator"))
        page = c.get("/ops").text
        assert "/ops/support-bundle" in page and "stack-health" not in page
        assert c.get("/ops/support-bundle").status_code == 200


@pytest.fixture()
def note_file(tmp_path, monkeypatch):
    f = tmp_path / "settings.toml"
    f.write_text('[[aliases]]\nname = "sw-old"\ndevice = "sw1.example.net"\n'
                 'note = "pasted by mistake: typed-in-a-note-4711"\n')
    monkeypatch.setenv("PATCHBAY_SETTINGS_FILE", str(f))


def test_a_note_in_a_setting_ships_as_the_export_shows_it(note_file, client, monkeypatch):
    """patchbay removes only what it knows as a credential: free text that you
    typed into a setting is in the export, and so in the bundle."""
    c, _ = client
    engines(monkeypatch, healthy)
    assert "typed-in-a-note-4711" in c.get("/settings/cables").text
    assert "typed-in-a-note-4711" in c.get("/ops/support-bundle").json()["settings"]


def test_last_polled_forms():
    """#478: the ISO UTC form of LibreNMS 26.11, the older local form, garbage."""
    t = 1_797_285_432.0           # 2026-12-14 21:57:12 UTC
    assert stack_health._local_time("2026-12-14T21:57:12.000000Z") == t
    assert stack_health._local_time("2026-12-14T21:57:12Z") == t
    assert stack_health._local_time("2026-12-14T21:57:12+00:00") == t
    assert stack_health._local_time(stamp(NOW)) == NOW
    legacy = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(NOW))
    assert stack_health._local_time(legacy) == time.mktime(time.localtime(NOW))
    for bad in (None, "", "never", 12, "2026-12-14", "2026-13-45 99:00:00", "0001-01-01 00:00:00"):
        assert stack_health._local_time(bad) is None


# --- Ops cards and tabs (#587) ------------------------------------------------------

def _cards(html):
    import re
    return re.findall(r'<div class="card stack-engine".*?(?=<div class="card stack-engine"|</div>\s*\Z)',
                      html, re.S)


def test_both_engines_show_the_same_card_layout(client, monkeypatch):
    c, _ = client

    def no_oxidized_version(request):
        return httpx.Response(404) if request.url.path == "/version" else healthy(request)
    engines(monkeypatch, no_oxidized_version)
    page = c.get("/ops/stack-health").text
    cards = _cards(page)
    assert len(cards) == 2
    import re
    for card in cards:
        # one light, the title, a right-aligned version, and one muted line
        assert card.count('class="dot ') == 1
        assert card.count('class="eng-ver mono"') == 1
        assert card.count('class="sub"') == 1 and "last work" in card
        assert card.count("<details") == 1 and "<summary>Details</summary>" in card
    assert "26.1.0" in cards[0] and "version unknown" not in cards[0]
    assert "version unknown" in cards[1]


def test_details_open_only_when_the_engine_needs_a_look(client, monkeypatch):
    c, _ = client
    engines(monkeypatch, healthy)
    ok = _cards(c.get("/ops/stack-health").text)
    assert len(ok) == 2 and all('<details class="eng-details">' in card for card in ok)
    assert all('data-state="ok"' in card and 'class="dot up"' in card for card in ok)

    def stale(request):
        if request.url.path == "/api/v0/devices":
            return httpx.Response(200, json={"devices": [{"last_polled": stamp(time.time() - 3 * 3600)}]})
        return healthy(request)
    engines(monkeypatch, stale)
    monitor, backup = _cards(c.get("/ops/stack-health").text)
    assert 'data-state="warn"' in monitor and '<details class="eng-details" open>' in monitor
    assert 'class="dot unknown"' in monitor
    assert '<details class="eng-details">' in backup

    engines(monkeypatch, lambda r: httpx.Response(401, json={"message": "no"}))
    monitor, _ = _cards(c.get("/ops/stack-health").text)
    assert 'data-state="fail"' in monitor and 'class="dot down"' in monitor and " open>" in monitor


def test_ops_has_four_tabs_with_their_own_addresses(client):
    c, _ = client
    import re
    page = c.get("/ops").text
    assert re.findall(r'<a class="[^"]*" href="(/ops[^"]*)">', page.split('id="opstabs"')[1].split("</nav>")[0]) == [
        "/ops", "/ops?tab=collect", "/ops?tab=pins", "/ops?tab=env"]     # the stack's monitoring engine is LibreNMS
    assert 'class="on" href="/ops">Status' in page and "Poll all sources" not in page
    collect = c.get("/ops?tab=collect").text
    assert 'class="on" href="/ops?tab=collect"' in collect and "Poll all sources" in collect
    assert "Set in your env file" not in collect and 'id="review"' not in collect
    env = c.get("/ops?tab=env").text
    assert 'id="effconfig"' in env and "Poll all sources" not in env
    assert 'class="on" href="/ops?tab=pins"' in c.get("/ops?tab=pins").text
    # an unknown tab falls back to Status
    assert 'class="on" href="/ops">Status' in c.get("/ops?tab=nope").text


def test_old_ops_anchors_land_on_their_tab(client):
    c, _ = client
    page = c.get("/ops").text
    # the page sends an old #anchor to its tab (the server never sees a fragment)
    assert "/^pin/.test(h)" in page and "effconfig" in page and "lastpoll" in page
    assert '?tab=" + tab' in page


def test_a_credentials_section_shows_inside_the_monitoring_card(client, monkeypatch, tmp_path):
    """The monitoring engine's credentials live in its card, not in a section of their own (#587)."""
    from patchbay import rotation
    c, _ = client
    engines(monkeypatch, healthy)
    monkeypatch.setattr(rotation, "available", lambda: True)
    page = c.get("/ops/stack-health").text
    monitor, backup = _cards(page)
    assert 'id="engine-credentials"' in monitor and "Rotate the API token" in monitor
    assert "engine-credentials" not in backup
    assert '<details class="eng-details">' in monitor           # healthy: folded


def test_a_failed_rotation_opens_the_monitoring_card(client, monkeypatch):
    from patchbay import rotation
    c, _ = client
    engines(monkeypatch, healthy)
    monkeypatch.setattr(rotation, "available", lambda: True)
    monkeypatch.setattr(rotation, "status", lambda kind: {"state": "failed", "ago": 3, "reason": "no"})
    monitor, backup = _cards(c.get("/ops/stack-health").text)
    assert '<details class="eng-details" open>' in monitor and '<details class="eng-details">' in backup


def test_credentials_stay_reachable_without_a_monitoring_card(client, monkeypatch):
    from patchbay import rotation
    c, _ = client
    engines(monkeypatch, healthy)
    monkeypatch.setattr(rotation, "available", lambda: True)
    monkeypatch.setattr(managed, "LINK_DIR", "/nonexistent/link")
    page = c.get("/ops/stack-health").text
    assert "Engine credentials" in page or 'id="engine-credentials"' in page
    # and the page holds a fallback block for a fetch that fails
    assert 'id="creds-fallback"' in c.get("/ops").text


def test_a_poller_problem_shows_once(client, monkeypatch):
    c, _ = client

    def stale(request):
        if request.url.path == "/api/v0/devices":
            return httpx.Response(200, json={"devices": [{"last_polled": stamp(time.time() - 3 * 3600)}]})
        return healthy(request)
    engines(monkeypatch, stale)
    monitor, _ = _cards(c.get("/ops/stack-health").text)
    assert "polled a device in 3 h" in monitor
    assert "the newest device poll is 3 h old" not in monitor
    assert "answers (10.11.6-MariaDB)" in monitor        # parts that are fine still show


def test_a_plain_fetch_of_ops_still_holds_the_credentials_and_reset(client, monkeypatch):
    """scripts/stack_ci.sh and podman_ci.sh curl /ops, without running its script, for the
    rotation state, the restart command, and the database reset (#587)."""
    from patchbay import rotation
    c, _ = client
    monkeypatch.setattr(rotation, "available", lambda: True)
    monkeypatch.setattr(rotation, "db_refused", lambda: {
        "ago": 1, "reset": "docker compose run reset-cmd", "reset_units": "podman run reset-cmd"})
    page = c.get("/ops").text                       # the page alone: no fragment
    assert 'id="engine-db-refused"' in page and 'id="engine-db-reset"' in page
    assert 'id="engine-db-reset-units"' in page and "docker compose restart monitor monitor-poller" in page


# --- the config backup engine's version, from its link file (#595) ------------------

def _link_version(stack_dirs, version):
    _, cb = stack_dirs
    doc = json.loads((cb / "config-backup.json").read_text())
    doc["version"] = version
    (cb / "config-backup.json").write_text(json.dumps(doc))


class _Repo:
    """A stand-in for the engine's files: one backed-up node."""
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def nodes(self):
        return [{"name": "sw1.example.net",
                 "last": {"status": "success", "end": "2026-12-13 04:00:00 UTC"}}]


def test_version_from_the_link_file_when_patchbay_reads_the_files(stack_dirs, monkeypatch):
    _link_version(stack_dirs, "0.38.1")
    monkeypatch.setattr(stack_health.config_backup, "reads_repo", lambda s: True)
    monkeypatch.setattr(stack_health.config_repo, "RepoReader", _Repo)
    _, backup = stack_health.rows(settings_now(), now=NOW)
    assert backup["version"] == "0.38.1" and backup["state"] == "ok"


def test_version_from_the_link_file_when_the_api_has_no_version(stack_dirs, monkeypatch):
    _link_version(stack_dirs, "1.0.0")

    def no_version(request):
        return httpx.Response(404) if request.url.path == "/version" else healthy(request)
    engines(monkeypatch, no_version)
    _, backup = stack_health.rows(settings_now(), now=NOW)
    assert backup["version"] == "1.0.0"


@pytest.mark.parametrize("value", [None, "", "unknown", "0.38.1; rm -rf /", "<b>1.0</b>", 38, ["1.0.0"]])
def test_a_link_file_without_a_plain_version_shows_unknown(stack_dirs, monkeypatch, value):
    _link_version(stack_dirs, value)
    monkeypatch.setattr(stack_health.config_backup, "reads_repo", lambda s: True)
    monkeypatch.setattr(stack_health.config_repo, "RepoReader", _Repo)
    _, backup = stack_health.rows(settings_now(), now=NOW)
    assert backup["version"] is None


def test_the_card_shows_the_link_file_version(client, stack_dirs, monkeypatch):
    c, _ = client
    _link_version(stack_dirs, "0.38.1")

    def no_version(request):
        return httpx.Response(404) if request.url.path == "/version" else healthy(request)
    engines(monkeypatch, no_version)
    cards = _cards(c.get("/ops/stack-health").text)
    assert "0.38.1" in cards[1] and "version unknown" not in cards[1]


# --- an engine that lost its devices (#694) ----------------------------------------

def _none(request):
    if request.url.path == "/api/v0/devices":
        return httpx.Response(200, json={"devices": []})
    if request.url.path == "/nodes.json":
        return httpx.Response(200, json=[])
    return healthy(request)


def test_engines_that_lost_their_devices_warn(stack_dirs, monkeypatch):
    engines(monkeypatch, _none)
    monitor, backup = stack_health.rows(settings_now(), now=NOW,
                                        expect={"monitor": 2, "config-backup": 1})
    assert monitor["state"] == backup["state"] == "warn"
    assert "Settings lists 2 devices" in monitor["errors"][0]
    assert "Settings lists 1 device " in backup["errors"][0]


def test_an_install_with_no_devices_for_an_engine_stays_healthy(stack_dirs, monkeypatch):
    engines(monkeypatch, _none)
    with db.connect(settings_now().db_path) as c:
        db.init(c)
        expect = stack_health.expected(c, environment(), settings_now())
    assert expect == {"monitor": 0, "config-backup": 0}
    monitor, backup = stack_health.rows(settings_now(), now=NOW, expect=expect)
    assert monitor["state"] == backup["state"] == "ok"


def test_a_new_device_that_wasnt_polled_yet_is_no_warning(stack_dirs, monkeypatch):
    def new(request):
        if request.url.path == "/api/v0/devices":
            return httpx.Response(200, json={"devices": [{"last_polled": None}]})
        return healthy(request)
    engines(monkeypatch, new)
    monitor, _ = stack_health.rows(settings_now(), now=NOW, added=NOW - 60,
                                   expect={"monitor": 1})
    assert monitor["state"] == "waiting" or monitor["state"] == "ok"


def test_expected_counts_active_devices_only(stack_dirs):
    with db.connect(settings_now().db_path) as c:
        db.init(c)
        settings_store.change_devices(c, environment(), "test", lambda d: {
            **d, "snmp_credentials": [{"name": "public", "version": "v2c"}],
            "devices": [
                {"name": "sw1", "address": "192.0.2.1", "snmp": "public"},
                {"name": "sw2", "address": "192.0.2.2", "snmp": "public", "polling": "paused"},
                {"name": "sw3", "address": "192.0.2.3"}]})
        assert stack_health.expected(c, environment(), settings_now())["monitor"] == 1


def test_the_overview_says_the_config_backup_engine_lost_its_devices(stack_dirs, monkeypatch):
    from patchbay import attention, config_backup
    from patchbay.collectors.oxidized import NODE_NAMES

    monkeypatch.setattr(config_backup, "nodes", lambda *a: (["sw1"], {}))
    written = [None]
    monkeypatch.setattr(config_backup, "list_written", lambda *a: written[0])
    with db.connect(settings_now().db_path) as c:
        db.init(c)

        def items():
            return [i for i in attention.attention_items(c, settings_now())[0]
                    if i["rule"] == "engine-empty"]
        assert items() == []                        # no poll has listed it yet
        db.save_raw(c, source="oxidized", endpoint=NODE_NAMES, payload=[])
        [item] = items()
        assert item["key"] == "source:oxidized:empty" and "config backup" in item["text"]
        written[0] = time.time() + 60               # written since that poll
        assert items() == []
        written[0] = None
        db.save_raw(c, source="oxidized", endpoint=NODE_NAMES, payload=["sw1"])
        assert items() == []


def test_ops_and_the_bundle_agree_about_an_emptied_engine(client, monkeypatch):
    c, settings = client
    engines(monkeypatch, _none)
    with db.connect(settings.db_path) as conn:
        settings_store.change_devices(conn, environment(), "test", lambda d: {
            **d, "snmp_credentials": [{"name": "public", "version": "v2c"}],
            "devices": [{"name": "sw1", "address": "192.0.2.1", "snmp": "public"}]})
    card = _cards(c.get("/ops/stack-health").text)[0]
    assert 'data-state="warn"' in card
    bundle = c.get("/ops/support-bundle", headers={"Sec-Fetch-Site": "same-origin"}).json()
    monitor = next(e for e in bundle["engines"] if e["role"] == "monitor")
    assert monitor["state"] == "warn" and "Settings lists 1 device" in monitor["errors"][0]


@pytest.mark.parametrize("writes", [True, False])
def test_only_a_list_that_patchbay_writes_is_said_to_come_back(writes):
    out = {"parts": [], "problems": []}
    stack_health._config_backup_nodes(out, [], expect=1, writes=writes)
    assert ("next poll writes" in out["problems"][0]) is writes


def test_a_restore_dated_in_the_future_is_ignored(clean_env):
    with db.connect(settings_now().db_path) as c:
        db.init(c)
        db.set_state(c, db.RESTORED_KEY, str(db.now() + 3600))
        assert not db.before_restore(c, db.now())
        assert not db.before_restore(c, None)


def test_the_overview_stays_quiet_about_a_list_from_before_a_restore(stack_dirs):
    with db.connect(settings_now().db_path) as c:
        db.init(c)
        settings_store.change_devices(c, environment(), "test", lambda d: {
            **d, "snmp_credentials": [{"name": "public", "version": "v2c"}],
            "devices": [{"name": "sw1", "address": "192.0.2.1", "snmp": "public"}]})
        db.save_raw(c, source="librenms", endpoint="devices", payload=[])
        assert stack_health.lost(c, environment(), settings_now())[1]
        db.note_restored(c)
        assert stack_health.lost(c, environment(), settings_now()) == ({}, [])


def test_an_emptied_list_that_patchbay_writes_is_said_to_come_back(stack_dirs, monkeypatch):
    class Reader:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def nodes(self):
            return []

    monkeypatch.setattr(stack_health.config_backup, "reads_repo", lambda *a: True)
    monkeypatch.setattr(stack_health.config_repo, "RepoReader", Reader)
    found = stack_health._config_backup(settings_now(), NOW, expect=1)
    assert "the next poll writes its device list again" in found["problems"][0]
