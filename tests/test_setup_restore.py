"""Restore from a backup on the setup page (#360).

An earlier install's backup and key file, uploaded with the setup code of a
new install from the stack file. Every name, address, and secret is invented,
and the secrets are canaries: no page or log may hold them, nor the key."""

import html
import json
import logging
import os
import re
import sqlite3
import stat
import threading
import time
import types

import httpx
import pytest
from fastapi.testclient import TestClient

from patchbay import (__version__, access, auth, config_backup as cb, db, devices, managed,
                      poll, premigrate, settings_store as store, setup_restore, vault)
from patchbay.config import environment, load_settings

SAME = {"Origin": "http://testserver"}
OLD_PASSWORD = "0ldPasswordCANARY"
COMMUNITY = "c0mmunityCANARY"
LOGIN_PW = "l0ginCANARYpass"
TOKEN = "7|FAKErestoreTOKENcanary0123456789"
LINK = {"format": 1, "role": "monitor", "engine": "librenms", "address": "http://monitor:8000",
        "account": "patchbay", "token_id": 7, "token": TOKEN, "created": "2026-12-13T04:53:12Z"}
CB_LINK = {"format": 1, "role": "config-backup", "engine": "oxidized",
           "address": "http://config-backup:8888", "created": "2026-12-13T00:00:00Z"}
V2C = {"name": "switches", "version": "v2c"}
DEVICE = {"name": "sw1.example.net", "address": "192.0.2.10", "snmp": "switches"}


def _web():
    from patchbay import web
    return web


def _state(path):
    with sqlite3.connect(path) as c:
        return dict(c.execute("SELECT key, value FROM app_state"))


class Engine:
    """The managed monitoring engine's device list, as far as an add goes."""

    def __init__(self):
        self.devices: dict[str, dict] = {}
        self.posts: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Auth-Token"] == TOKEN
        if request.method == "POST":
            body = json.loads(request.content)
            self.posts.append(body)
            self.devices[body["hostname"]] = {"device_id": len(self.devices) + 1,
                                              "hostname": body["hostname"], "status": 1}
            return httpx.Response(200, json={"status": "ok",
                                             "devices": [self.devices[body["hostname"]]]})
        return httpx.Response(405)


class FakeLibreNMS:
    def __init__(self, engine):
        self.engine = engine

    def collect(self, settings, conn):
        db.save_raw(conn, source="librenms", endpoint="devices",
                    payload=list(self.engine.devices.values()))
        return "ok"


def _old_install(tmp_path, env, *, password=True, secrets=True):
    """An earlier install: a password, a device with its SNMP credential, and
    a config backup login, then `patchbay backup`. Returns the backup's path
    and the key file's bytes."""
    old = tmp_path / "old"
    old.mkdir()
    env.setenv("PATCHBAY_DB", str(old / "patchbay.db"))
    with db.connect(str(old / "patchbay.db")) as c:
        db.init(c)
        if password:
            access.set_password(c, "test", auth.hash_password(OLD_PASSWORD))
        if secrets:
            store.change_devices(c, environment(), "test", lambda d: {
                **d, "snmp_credentials": [store.check_entry("snmp_credentials", V2C)],
                "devices": [DEVICE]}, {"switches": {"community": COMMUNITY}})
            store.change_logins(c, environment(), "test", lambda doc, saved: ({
                **doc, "logins": [{"name": "core", "user": "backup"}],
                "device_logins": [{"device": DEVICE["name"], "login": "core", "model": "ios"}]},
                {"core": LOGIN_PW}))
        c.commit()
    backup = tmp_path / "backup.db"
    db.backup(str(old / "patchbay.db"), str(backup))
    key = (old / "patchbay.key").read_bytes() if (old / "patchbay.key").exists() else None
    return backup, key


@pytest.fixture()
def new(tmp_path, clean_env):
    """A new install from the stack file, in setup mode, with both engines
    managed, and a key file of its own."""
    root = tmp_path / "new"
    root.mkdir()
    link, cb_link, configs = tmp_path / "link", tmp_path / "link-cb", tmp_path / "configs"
    for d in (link, cb_link, configs):
        d.mkdir()
    (link / managed.MONITOR_FILE).write_text(json.dumps(LINK))
    (cb_link / managed.CONFIG_BACKUP_FILE).write_text(json.dumps(CB_LINK))
    clean_env.setattr(managed, "LINK_DIR", str(link))
    clean_env.setattr(managed, "CONFIG_BACKUP_DIR", str(cb_link))
    clean_env.setattr(cb, "CONFIGS_DIR", str(configs))
    engine = Engine()
    clean_env.setattr(devices, "_client", lambda settings, poll: httpx.Client(
        transport=httpx.MockTransport(engine)))
    clean_env.setattr(poll, "_pin", lambda *a, **k: None)
    clean_env.setattr(poll, "_acknowledge", lambda *a, **k: None)
    clean_env.setattr(auth, "LOGIN_DELAY", 0.05)
    clean_env.setattr(auth, "_login_next_slot", 0.0)

    def start():
        clean_env.setenv("PATCHBAY_STACK", "1")
        clean_env.setenv("PATCHBAY_DB", str(root / "patchbay.db"))
        assert premigrate.prepare(str(root / "patchbay.db"), "web") is None
        vault.Vault(environment()).create()
        with db.connect(str(root / "patchbay.db")) as c:
            return access.issue_code(c)
    return types.SimpleNamespace(root=root, db=str(root / "patchbay.db"),
                                 key=root / "patchbay.key", configs=configs, engine=engine,
                                 start=start, env=clean_env)


def _post(client, code, backup: bytes | None, key: bytes | None, headers=SAME):
    files = {}
    if backup is not None:
        files["backup"] = ("patchbay-2026-12-01.db", backup, "application/octet-stream")
    files["key"] = ("patchbay.key", key or b"", "application/octet-stream")
    return client.post("/setup/restore", headers=headers, data={"code": code}, files=files)


def _client():
    return TestClient(_web().app, follow_redirects=False)


def _leftovers(root):
    return [n for n in os.listdir(root) if n.startswith(setup_restore.PREFIX)]


def _poll():
    settings = load_settings()
    report = poll.Report()
    with db.connect(settings.db_path) as c:
        poll.run_cycle(c, settings, {"librenms": FakeLibreNMS(_ENGINE[0])}, report,
                       configured=["librenms"], full=True)
    return report.lines


_ENGINE: list = []


# --- the restore -----------------------------------------------------------------------

def test_a_restore_brings_back_the_install_and_its_engines(tmp_path, new, caplog):
    caplog.set_level(logging.DEBUG)
    backup, key = _old_install(tmp_path, new.env)
    code = new.start()
    before = new.key.read_bytes()
    assert before != key
    with _client() as c:
        page = c.get("/setup").text
        assert 'action="/setup/restore/code"' in page and 'type="file"' not in page
        assert "graphs" in page and "config history" in page        # what a backup lacks
        page = c.post("/setup/restore/code", headers=SAME, data={"code": code}).text
        assert 'action="/setup/restore"' in page and 'enctype="multipart/form-data"' in page
        r = _post(c, code, backup.read_bytes(), key)
        assert r.status_code == 200, r.text
        assert "Backup restored" in r.text and r.headers["cache-control"] == "no-store"
        assert "1 device on <b>Settings</b>" in r.text
        assert "device list is written (1 device)" in r.text
        assert "all 2" in r.text                    # the SNMP secret and the login password
        # the backup's sign-in: setup is over, and the backup's password signs in
        s = load_settings(read_db=False)
        assert s.auth_mode == "password" and not s.setup
        assert c.get("/").headers["location"].startswith("/login")
        assert c.post("/login", headers=SAME,
                      data={"password": OLD_PASSWORD}).headers["location"] == "/"
    # the key file is the backup's, owner-only, and the upload is gone
    assert new.key.read_bytes() == key.strip() + b"\n"
    assert stat.S_IMODE(os.stat(new.key).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(new.db).st_mode) == 0o600
    assert _leftovers(new.root) == [] and not list(new.root.glob("*.tmp"))
    state = _state(new.db)
    assert db.POLL_LEASE not in state and access.CODE_KEY not in state
    # the config backup engine's list, and the next poll adds the device
    assert DEVICE["name"] in (new.configs / "router.db").read_text()
    _ENGINE[:] = [new.engine]
    lines = _poll()
    assert any("devices: added 1" in ln for ln in lines), lines
    assert new.engine.posts[0]["community"] == COMMUNITY
    # no secret, and never the key, on the page or in the log
    for text in (r.text, caplog.text):
        for secret in (COMMUNITY, LOGIN_PW, key.strip().decode(), OLD_PASSWORD):
            assert secret not in text


def test_a_restore_keeps_what_the_running_poller_has(tmp_path, new):
    """The poller doesn't start again for a restore. What it noted in the
    replaced database still keeps the web service from moving the sources."""
    backup, key = _old_install(tmp_path, new.env)
    code = new.start()
    with db.connect(new.db) as c:
        store.note_env_sources(c, {"UNIFI_URL": "https://unifi.example.net", "UNIFI_USER": "u",
                                   "UNIFI_PASS": "p"}, store.POLLER)
    for name, value in (("URL", "https://ipam.example.net"), ("APP_ID", "x"), ("TOKEN", "t")):
        new.env.setenv(f"IPAM_{name}", value)
    with _client() as c:
        assert _post(c, code, backup.read_bytes(), key).status_code == 200
    with db.connect(new.db) as c:
        assert store.env_lists(c) == {store.WEB: {"phpipam": True}, store.POLLER: {"unifi": True}}
        assert "sources" not in store.read(c).doc


@pytest.mark.parametrize("password", [True, False])
def test_the_page_names_the_sources_that_a_backup_doesnt_bring(tmp_path, new, password):
    """The backup's last poll used three from its env file and the stack's
    LibreNMS. This install has phpIPAM and its own engines."""
    backup, key = _old_install(tmp_path, new.env, password=password)
    with db.connect(str(backup)) as c:
        db.save_configured_sources(c, ["librenms", "phpipam", "unifi", "pfsense", "acme"])
    code = new.start()
    for name, value in (("URL", "https://ipam.example.net"), ("APP_ID", "x"), ("TOKEN", "t")):
        new.env.setenv(f"IPAM_{name}", value)
    with db.connect(new.db) as c:
        for service in (store.WEB, store.POLLER):
            store.note_env_sources(c, environment(), service)
    with _client() as c:
        page = _post(c, code, backup.read_bytes(), key).text
    assert "patchbay doesn't poll <b>pfSense</b> and <b>UniFi</b>." in page
    assert "phpIPAM" not in page
    with db.connect(new.db) as c:
        assert store.EARLIER not in store.env_lists(c)


def test_the_page_names_no_source_when_the_backup_owns_them(tmp_path, new):
    backup, key = _old_install(tmp_path, new.env)
    with db.connect(str(backup)) as c:
        db.save_configured_sources(c, ["unifi"])
        db.set_state(c, store.SOURCES_MOVED, "1")
    code = new.start()
    with _client() as c:
        page = _post(c, code, backup.read_bytes(), key).text
    assert "Backup restored" in page and "patchbay doesn't poll" not in page


def test_a_backups_earlier_row_goes_once_both_services_noted(tmp_path, new):
    backup, key = _old_install(tmp_path, new.env)
    with db.connect(str(backup)) as c:
        db.save_configured_sources(c, ["unifi"])
        c.commit()
        store.note_env_sources(c, {}, store.WEB)
        assert store.EARLIER in store.env_lists(c)
    code = new.start()
    with db.connect(new.db) as c:
        for service in (store.WEB, store.POLLER):
            store.note_env_sources(c, {}, service)
    with _client() as c:
        assert _post(c, code, backup.read_bytes(), key).status_code == 200
    with db.connect(new.db) as c:
        assert store.env_lists(c) == {store.WEB: {}, store.POLLER: {}}
        assert store.why_not_moved(c, environment()) is None


UNIFI = {"UNIFI_URL": "https://unifi.example.net", "UNIFI_USER": "u", "UNIFI_PASS": "p"}
IPAM = {"IPAM_URL": "https://ipam.example.net", "IPAM_APP_ID": "x", "IPAM_TOKEN": "t"}
PFSENSE = {"PFSENSE_HOST": "192.0.2.1", "PFSENSE_API_KEY": "k"}


def _note(path, **has):
    with db.connect(str(path)) as c:
        for service, env in has.items():
            store.note_env_sources(c, env, service)


def test_what_a_command_had_on_the_old_host_holds_nothing_here(tmp_path, new):
    """The page names it. Then the sources can move, and one can be added,
    without anyone going on without what this host never had (#684)."""
    backup, key = _old_install(tmp_path, new.env)
    _note(backup, web=IPAM, poller=IPAM, command=UNIFI)
    code = new.start()
    _note(new.db, web={}, poller={})
    with _client() as c:
        page = _post(c, code, backup.read_bytes(), key).text
    assert "patchbay doesn't poll <b>phpIPAM</b> and <b>UniFi</b>." in page
    with db.connect(new.db) as c:
        assert store.env_lists(c) == {store.WEB: {}, store.POLLER: {}}
        assert store.why_not_moved(c, environment()) is None


HOST = [{}, {"poller": PFSENSE}, {"web": PFSENSE}, {"command": PFSENSE},
        {"web": IPAM, "poller": {**IPAM, **PFSENSE}, "command": {}}]
OLD = [{}, {"web": UNIFI}, {"poller": UNIFI}, {"command": UNIFI},
       {"web": UNIFI, "poller": UNIFI, "command": UNIFI}]


@pytest.mark.parametrize("earlier", [False, True])
@pytest.mark.parametrize("host", HOST, ids=lambda h: " ".join(h) or "nothing")
def test_no_backup_makes_this_host_lose_a_source(tmp_path, new, host, earlier):
    """Whatever the backup says about its host, what this host's services and
    commands noted is in the restored database as it was, and it alone counts
    once both services noted theirs. So a move can't leave any of it out."""
    code = new.start()
    _note(new.db, **{"web": {}, "poller": {}, **host})
    with db.connect(new.db) as c:
        mine = store.env_lists(c)
    for i, old in enumerate(OLD):
        path = tmp_path / f"old{i}.db"
        with db.connect(str(path)) as c:
            db.init(c)
            if earlier:
                db.save_configured_sources(c, ["unifi", "librenms"])
                c.commit()
        _note(path, **old)
        setup_restore._stage(str(path), "owner", code, mine)
        with db.connect(str(path)) as c:
            assert store.env_lists(c) == mine, old
            held = store.why_not_moved(c, {})
            assert set(held.without if held else ()) == {n for v in mine.values() for n in v}


@pytest.mark.parametrize("old, kept", [
    ({"web": UNIFI}, {"earlier"}), ({"web": UNIFI, "poller": UNIFI}, {"poller"}),
    ({"web": {}, "command": UNIFI}, {"earlier"})])
def test_the_old_hosts_services_count_until_this_poller_speaks(tmp_path, clean_env, old, kept):
    """Before this host's poller noted anything, the web service would move
    the sources without knowing what the poller has."""
    path = tmp_path / "old.db"
    with db.connect(str(path)) as c:
        db.init(c)
        db.save_configured_sources(c, ["unifi"])
        c.commit()
    _note(path, **old)
    setup_restore._stage(str(path), "owner", "code", {store.WEB: {}})
    with db.connect(str(path)) as c:
        assert set(store.env_lists(c)) == {store.WEB, *kept}
        assert store.why_not_moved(c, {}).without == ("unifi",)
        store.note_env_sources(c, PFSENSE, store.POLLER)
        assert store.env_lists(c) == {store.WEB: {}, store.POLLER: {"pfsense": True}}


def _no_engines(new, tmp_path):
    """This install runs no engine, as from compose.app.yaml."""
    new.env.setattr(managed, "LINK_DIR", str(tmp_path / "absent"))
    new.env.setattr(managed, "CONFIG_BACKUP_DIR", str(tmp_path / "absent"))


@pytest.mark.parametrize("moved", [False, True])
def test_the_old_stacks_own_engines_get_their_own_reason(tmp_path, new, moved):
    """Its services never noted them, so they were in no environment (#684).
    A database that owns its sources has no entry for them either."""
    backup, key = _old_install(tmp_path, new.env)
    with db.connect(str(backup)) as c:
        db.save_configured_sources(c, ["librenms", "oxidized", *([] if moved else ["unifi"])])
        if moved:
            db.set_state(c, store.SOURCES_MOVED, "1")
        c.commit()
    if not moved:
        _note(backup, web=UNIFI, poller=UNIFI)
    code = new.start()
    _no_engines(new, tmp_path)
    with _client() as c:
        page = " ".join(_post(c, code, backup.read_bytes(), key).text.split())
    assert ("patchbay doesn't poll <b>LibreNMS</b> and <b>Oxidized</b>.</span> The backup's install "
            "ran them as engines of its own stack, and this install's stack doesn't have those "
            "engines.") in page
    assert "stack file with the engines</a>. If you run them yourself, add them on" in page
    assert ("patchbay doesn't poll <b>UniFi</b>.</span> The backup's install had it in its env file"
            in page) is not moved


def test_a_librenms_of_the_env_file_keeps_that_reason(tmp_path, new):
    backup, key = _old_install(tmp_path, new.env)
    with db.connect(str(backup)) as c:
        db.save_configured_sources(c, ["librenms", "oxidized"])
        c.commit()
    _note(backup, web={"LIBRENMS_URL": "http://192.0.2.5", "LIBRENMS_TOKEN": "t"}, poller={})
    code = new.start()
    _no_engines(new, tmp_path)
    with _client() as c:
        page = " ".join(_post(c, code, backup.read_bytes(), key).text.split())
    assert "poll <b>LibreNMS</b>.</span> The backup's install had it in its env file" in page
    assert "poll <b>Oxidized</b>.</span> The backup's install ran it as an engine" in page


def test_a_backup_whose_services_noted_nothing_gets_both_reasons(tmp_path, new):
    backup, key = _old_install(tmp_path, new.env)
    with db.connect(str(backup)) as c:
        db.save_configured_sources(c, ["librenms"])
    code = new.start()
    _no_engines(new, tmp_path)
    with _client() as c:
        page = " ".join(_post(c, code, backup.read_bytes(), key).text.split())
    assert "ran it as an engine of its own stack, or had it in its env file" in page


def test_an_older_backup_is_migrated_on_the_way_in(tmp_path, new):
    backup, key = _old_install(tmp_path, new.env)
    with sqlite3.connect(backup) as c:
        c.execute("UPDATE app_state SET value = '0.49.0' WHERE key = 'db_release'")
    code = new.start()
    with _client() as c:
        r = _post(c, code, backup.read_bytes(), key)
    assert r.status_code == 200 and "release 0.49.0" in r.text
    assert _state(new.db)["db_release"] == __version__


def test_the_upload_is_private_and_in_the_data_directory(tmp_path, new, monkeypatch):
    backup, key = _old_install(tmp_path, new.env)
    code = new.start()
    seen = {}
    real = setup_restore.run

    def spy(settings, upload, env):
        seen["dir"] = os.path.dirname(upload.path)
        seen["mode"] = stat.S_IMODE(os.stat(upload.path).st_mode)
        return real(settings, upload, env)
    monkeypatch.setattr(setup_restore, "run", spy)
    with _client() as c:
        assert _post(c, code, backup.read_bytes(), key).status_code == 200
    assert seen == {"dir": str(new.root), "mode": 0o600}


def test_a_backup_without_a_password_keeps_setup_mode(tmp_path, new):
    backup, _ = _old_install(tmp_path, new.env, password=False, secrets=False)
    code = new.start()
    key = new.key.read_bytes()
    with _client() as c:
        r = _post(c, code, backup.read_bytes(), None)
        assert r.status_code == 200
        assert "holds no password of its own" in r.text and 'action="/setup"' in r.text
        assert load_settings(read_db=False).setup
        assert new.key.read_bytes() == key          # nothing sealed: no key needed or taken
        # the same code sets the password
        r = c.post("/setup", headers=SAME, data={"code": code, "password": "a new password",
                                                 "again": "a new password"})
        assert r.headers["location"] == "/"


# --- the checks, before anything is replaced ---------------------------------------------

def _unchanged(new, key_before, db_before):
    assert new.key.read_bytes() == key_before
    assert _state(new.db) == db_before
    assert _leftovers(new.root) == []


@pytest.mark.parametrize("make,why", [
    (lambda b: b"not a database at all" * 100, "isn't a SQLite database"),
    (lambda b: b[:100], "is not a SQLite database that can be read"),
    (lambda b: "foreign", "not a patchbay one"),
    (lambda b: "newer", "can't open this backup"),
    (lambda b: "newer", "choose a backup made before that upgrade"),
    (lambda b: "0.48.0", "was last migrated by patchbay 0.48.0"),
    (lambda b: "0.48.0", "make a new install of patchbay 0.49.x"),
    (lambda b: "no record", "has no record of the release"),
    (lambda b: "damaged", "lacks columns that patchbay"),
    (lambda b: "damaged", "Restore a backup from before the damage"),
])
def test_a_backup_this_release_cant_use_changes_nothing(tmp_path, new, make, why):
    backup, key = _old_install(tmp_path, new.env)
    body = make(backup.read_bytes())
    if body == "foreign":
        other = tmp_path / "other.db"
        with sqlite3.connect(other) as c:
            c.execute("CREATE TABLE t (x)")
        body = other.read_bytes()
    elif body == "newer":
        with sqlite3.connect(backup) as c:
            c.execute("UPDATE app_state SET value = '99.0.0' WHERE key = 'db_release'")
        body = backup.read_bytes()
    elif body == "damaged":
        with sqlite3.connect(backup) as c:
            c.execute("ALTER TABLE devices DROP COLUMN serial")
        body = backup.read_bytes()
    elif isinstance(body, str):     # from before the floor (#441)
        with sqlite3.connect(backup) as c:
            c.execute("DELETE FROM app_state WHERE key = 'db_release'")
            if body != "no record":
                c.execute("INSERT INTO app_state VALUES ('db_release', ?)", (body,))
        body = backup.read_bytes()
    code = new.start()
    key_before, db_before = new.key.read_bytes(), _state(new.db)
    with _client() as c:
        r = _post(c, code, body, key)
    assert r.status_code in (400, 409) and why in html.unescape(r.text), r.text
    assert "read-only mount" not in r.text
    assert "Restore from a backup" in r.text            # the form again, with the error
    _unchanged(new, key_before, db_before)


def test_the_key_must_open_the_backups_credentials(tmp_path, new):
    backup, key = _old_install(tmp_path, new.env)
    code = new.start()
    key_before, db_before = new.key.read_bytes(), _state(new.db)
    with _client() as c:
        r = _post(c, code, backup.read_bytes(), key_before)        # the new install's own key
        assert r.status_code == 409
        assert "doesn't open the backup's saved credentials" in html.unescape(r.text)
        r = _post(c, code, backup.read_bytes(), None)
        assert r.status_code == 409 and "choose the key file too" in r.text
        r = _post(c, code, backup.read_bytes(), b"not a key")
        assert r.status_code == 409 and "isn't a patchbay key file" in html.unescape(r.text)
        assert key_before.strip().decode() not in r.text
    _unchanged(new, key_before, db_before)


def test_a_wrong_code_keeps_nothing_and_meets_the_brake(tmp_path, new, monkeypatch):
    backup, key = _old_install(tmp_path, new.env)
    new.start()
    key_before, db_before = new.key.read_bytes(), _state(new.db)
    opened = []
    real_open = os.open
    monkeypatch.setattr(setup_restore.os, "open", lambda p, *a, **k: (
        opened.append(p), real_open(p, *a, **k))[1])
    started = time.monotonic()
    with _client() as c:
        for _ in range(2):
            r = _post(c, "AAAA-AAAA", backup.read_bytes(), key)
            assert r.status_code == 403 and "setup code is wrong." in r.text
    assert time.monotonic() - started >= 2 * 0.05
    assert not any(setup_restore.PREFIX in str(p) for p in opened)    # never a byte kept
    _unchanged(new, key_before, db_before)
    monkeypatch.setattr(auth, "LOGIN_QUEUE_MAX", 0.0)
    monkeypatch.setattr(auth, "_login_next_slot", time.monotonic() + 60)
    with _client() as c:
        assert _post(c, "AAAA-AAAA", backup.read_bytes(), key).status_code == 429


def test_the_code_comes_before_the_backup(tmp_path, new):
    backup, key = _old_install(tmp_path, new.env)
    code = new.start()
    with _client() as c:
        r = c.post("/setup/restore", headers=SAME, files=[
            ("backup", ("b.db", backup.read_bytes(), "application/octet-stream")),
            ("code", (None, code)), ("key", ("k", key, "application/octet-stream"))])
    assert r.status_code == 403 and _leftovers(new.root) == []
    assert load_settings(read_db=False).setup


def test_the_upload_has_a_size_limit(tmp_path, new, monkeypatch):
    backup, key = _old_install(tmp_path, new.env)
    code = new.start()
    with _client() as c:
        monkeypatch.setattr(setup_restore, "BACKUP_MAX", 1024)
        r = _post(c, code, backup.read_bytes(), key)
        assert r.status_code == 400 and "larger than" in r.text
        monkeypatch.setattr(setup_restore, "BODY_MAX", 1024)
        r = _post(c, code, backup.read_bytes(), key)
        assert r.status_code == 413 and "patchbay restore" in r.text
    assert _leftovers(new.root) == [] and load_settings(read_db=False).setup


def test_a_running_poll_holds_the_restore_off(tmp_path, new, monkeypatch):
    backup, key = _old_install(tmp_path, new.env)
    code = new.start()
    with sqlite3.connect(new.db) as c:
        assert db.claim_poll_lease(c, "cli:1:poll") == db.LEASE_CLAIMED
    monkeypatch.setattr(setup_restore, "LEASE_WAIT", 0.2)
    key_before, db_before = new.key.read_bytes(), _state(new.db)
    with _client() as c:
        r = _post(c, code, backup.read_bytes(), key)
    assert r.status_code == 409 and "A poll is still running" in r.text
    _unchanged(new, key_before, db_before)


def test_the_poll_lease_is_held_across_the_swap(tmp_path, new, monkeypatch):
    backup, key = _old_install(tmp_path, new.env)
    code = new.start()
    seen = []
    real = premigrate.restore

    def watch(src, dst, **kw):
        with sqlite3.connect(dst) as c:
            seen.append(db.claim_poll_lease(c, "cli:2:poll"))
        out = real(src, dst, **kw)
        with sqlite3.connect(dst) as c:
            seen.append(db.claim_poll_lease(c, "cli:2:poll"))
        return out
    monkeypatch.setattr(premigrate, "restore", watch)
    with _client() as c:
        assert _post(c, code, backup.read_bytes(), key).status_code == 200
    assert seen == [db.LEASE_HELD, db.LEASE_HELD]


def test_a_failed_copy_puts_the_key_back(tmp_path, new, monkeypatch):
    backup, key = _old_install(tmp_path, new.env)
    code = new.start()
    key_before, db_before = new.key.read_bytes(), _state(new.db)

    def fail(*a, **k):
        raise premigrate.Unchanged("the disk is full")
    monkeypatch.setattr(premigrate, "restore", fail)
    with _client() as c:
        r = _post(c, code, backup.read_bytes(), key)
    assert r.status_code == 409 and "the disk is full" in r.text
    _unchanged(new, key_before, db_before)


def test_setup_ending_meanwhile_stops_the_restore(tmp_path, new, monkeypatch):
    backup, key = _old_install(tmp_path, new.env)
    code = new.start()
    real = setup_restore._stage

    def and_then_a_password(*a, **k):
        out = real(*a, **k)
        with db.connect(new.db) as c:
            access.set_password(c, "cli", auth.hash_password("set from the host"))
        return out
    monkeypatch.setattr(setup_restore, "_stage", and_then_a_password)
    key_before = new.key.read_bytes()
    with _client() as c:
        r = _post(c, code, backup.read_bytes(), key)
    assert r.status_code == 409 and "Setup ended" in r.text
    assert new.key.read_bytes() == key_before and _leftovers(new.root) == []


def test_the_restore_is_only_for_setup_mode_and_same_site(tmp_path, new):
    backup, key = _old_install(tmp_path, new.env)
    code = new.start()
    with _client() as c:
        assert _post(c, code, backup.read_bytes(), key, headers={}).status_code == 403
        assert _post(c, code, backup.read_bytes(), key,
                     headers={"Origin": "http://evil.example"}).status_code == 403
        with db.connect(new.db) as conn:
            access.set_password(conn, "cli", auth.hash_password("set from the host"))
        done = _post(c, code, backup.read_bytes(), key)     # setup is done: nothing runs
        assert done.status_code == 303 and done.headers["location"] == "/"


def test_the_page_warns_when_the_key_would_cross_plain_http(new):
    new.start()
    with _client() as c:
        assert "TLS is off" in c.get("/setup").text
        assert "TLS is off" not in c.get("/setup", headers={"X-Forwarded-Proto": "https"}).text


def test_one_restore_at_a_time(tmp_path, new):
    backup, key = _old_install(tmp_path, new.env)
    code = new.start()
    assert setup_restore.BUSY.acquire(blocking=False)
    try:
        with _client() as c:
            assert _post(c, code, backup.read_bytes(), key).status_code == 409
            r = c.post("/setup", headers=SAME, data={"code": code, "password": "long enough",
                                                     "again": "long enough"})
            assert r.headers["location"] == "/setup?error=busy"
    finally:
        setup_restore.BUSY.release()


def test_the_web_start_removes_what_a_kill_left(tmp_path):
    leftover = tmp_path / f"{setup_restore.PREFIX}0123456789abcdef.db"
    leftover.write_bytes(b"x")
    (tmp_path / "patchbay.db").write_bytes(b"")
    setup_restore.sweep(str(tmp_path / "patchbay.db"))
    assert not leftover.exists() and (tmp_path / "patchbay.db").exists()


def test_the_key_is_checked_and_written_whole(tmp_path):
    from cryptography.fernet import Fernet
    good = Fernet.generate_key()
    with pytest.raises(vault.KeyProblem):
        vault.parse_key(b"nope")
    assert vault.parse_key(b"  " + good + b"\n") == good
    path = tmp_path / "patchbay.key"
    vault.replace_key(str(path), good + b"\n")
    assert path.read_bytes() == good + b"\n" and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["patchbay.key"]
    with pytest.raises(vault.KeyProblem):
        vault.replace_key(str(path), b"junk")
    assert path.read_bytes() == good + b"\n"


def test_the_engine_state_names_match_the_device_module():
    assert db.ENGINE_STATE == (devices.STATE_KEY, devices.BUSY_KEY)


# --- an upload holds nothing until its code is right (security review of #360) ---------------

BOUNDARY = "patchbayTestBoundary"


def _part(name, data: bytes, filename=None) -> bytes:
    disp = f'form-data; name="{name}"' + (f'; filename="{filename}"' if filename else "")
    return f"--{BOUNDARY}\r\nContent-Disposition: {disp}\r\n\r\n".encode() + data + b"\r\n"


def _form(code, backup: bytes, key: bytes) -> bytes:
    return (_part("code", code.encode()) + _part("backup", backup, "b.db")
            + _part("key", key, "patchbay.key") + f"--{BOUNDARY}--\r\n".encode())


def _send(body: bytes, *, pause_after: int | None = None, pause: float = 0.0):
    """POST `body` straight to the app in 1 KiB chunks; return the response
    and how many bytes reached the form's reader: a refusal throws the rest
    away (auth.Refusal). With `pause_after`, the client stalls that many
    bytes in."""
    import asyncio
    pulled = [0]
    real = setup_restore.Upload.feed

    def feed(self, chunk):
        pulled[0] += len(chunk)
        real(self, chunk)

    async def chunks():
        for i in range(0, len(body), 1024):
            if pause_after is not None and i >= pause_after:
                await asyncio.sleep(pause)
            yield body[i:i + 1024]

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_web().app),
                                     base_url="http://testserver") as c:
            return await c.post("/setup/restore", content=chunks(), headers={
                **SAME, "Content-Type": f"multipart/form-data; boundary={BOUNDARY}",
                "Content-Length": str(len(body))})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(setup_restore.Upload, "feed", feed)
        return asyncio.run(go()), pulled[0]


class SpyLock:
    def __init__(self):
        self.taken = 0
        self._lock = threading.Lock()

    def acquire(self, blocking=True):
        self.taken += 1
        return self._lock.acquire(blocking)

    def release(self):
        self._lock.release()


def test_a_wrong_code_takes_no_lock_and_reads_no_further(tmp_path, new, monkeypatch):
    backup, key = _old_install(tmp_path, new.env)
    new.start()
    spy = SpyLock()
    monkeypatch.setattr(setup_restore, "BUSY", spy)
    body = _form("AAAA-AAAA", backup.read_bytes(), key)
    r, pulled = _send(body)
    assert r.status_code == 403 and r.headers["connection"] == "close"
    assert pulled < 4096 < len(body)            # the code part, and no more
    assert spy.taken == 0 and _leftovers(new.root) == []
    # anything else before the code is a wrong code, and as early
    r, pulled = _send(_part("backup", backup.read_bytes(), "b.db") + _part("code", b"x"))
    assert r.status_code == 403 and pulled < 4096 and spy.taken == 0


def test_a_client_that_stalls_before_the_code_holds_nothing(tmp_path, new, monkeypatch):
    backup, key = _old_install(tmp_path, new.env)
    code = new.start()
    spy = SpyLock()
    monkeypatch.setattr(setup_restore, "BUSY", spy)
    monkeypatch.setattr(setup_restore, "CODE_WAIT", 0.3)
    started = time.monotonic()
    r, _ = _send(_form(code, backup.read_bytes(), key), pause_after=0, pause=5)
    assert r.status_code == 403 and time.monotonic() - started < 4
    assert spy.taken == 0 and load_settings(read_db=False).setup


def test_only_a_right_code_learns_about_the_disk(tmp_path, new, monkeypatch):
    backup, key = _old_install(tmp_path, new.env)
    code = new.start()
    monkeypatch.setattr(setup_restore.shutil, "disk_usage",
                        lambda p: types.SimpleNamespace(free=1024))
    with _client() as c:
        r = _post(c, "AAAA-AAAA", backup.read_bytes(), key)
        assert r.status_code == 403 and "MiB" not in r.text
        r = _post(c, code, backup.read_bytes(), key)
        assert r.status_code == 400 and "MiB free" in r.text
    assert _leftovers(new.root) == []


def test_a_failure_after_the_copy_keeps_the_backups_key(tmp_path, new, monkeypatch):
    backup, key = _old_install(tmp_path, new.env)
    code = new.start()
    real = premigrate.restore

    def then_fail(*a, **k):
        real(*a, **k)
        raise PermissionError(1, "Operation not permitted")    # chmod, after the copy
    monkeypatch.setattr(premigrate, "restore", then_fail)
    with _client() as c:
        r = _post(c, code, backup.read_bytes(), key)
    assert r.status_code == 200 and "Backup restored" in r.text
    assert new.key.read_bytes() == key.strip() + b"\n"
    assert setup_restore.MARK_KEY not in _state(new.db)


def test_the_web_start_removes_a_key_files_temporary_copy(tmp_path):
    (tmp_path / "patchbay.db").write_bytes(b"")
    key = tmp_path / "patchbay.key"
    key.write_bytes(b"k")
    left = tmp_path / "patchbay.key.0123456789abcdef.tmp"
    left.write_bytes(b"k")
    other = tmp_path / "notes.0123456789abcdef.tmp"
    other.write_bytes(b"x")
    setup_restore.sweep(str(tmp_path / "patchbay.db"), str(key))
    assert not left.exists() and key.exists() and other.exists()


# --- what an upload may send before its code is right ------------------------------------

def _raw_part(headers: list[str], data: bytes) -> bytes:
    return (f"--{BOUNDARY}\r\n" + "".join(h + "\r\n" for h in headers) + "\r\n").encode() \
        + data + b"\r\n"


def test_an_oversized_header_before_the_code_is_a_wrong_code(tmp_path, new, monkeypatch):
    backup, key = _old_install(tmp_path, new.env)
    code = new.start()
    spy = SpyLock()
    monkeypatch.setattr(setup_restore, "BUSY", spy)
    huge = 'form-data; name="code"; x="' + "a" * 5000 + '"'
    body = _raw_part([f"Content-Disposition: {huge}"], code.encode()) \
        + _part("backup", backup.read_bytes(), "b.db")
    r, pulled = _send(body)
    assert r.status_code == 403 and pulled < 8 * 1024 and spy.taken == 0


def test_too_many_headers_before_the_code_is_a_wrong_code(tmp_path, new):
    backup, key = _old_install(tmp_path, new.env)
    code = new.start()
    headers = ['Content-Disposition: form-data; name="code"'] + [f"X-{i}: y" for i in range(20)]
    r, pulled = _send(_raw_part(headers, code.encode()) + _part("backup", backup.read_bytes()))
    assert r.status_code == 403 and pulled < 8 * 1024


def test_a_long_preamble_before_the_code_is_a_wrong_code(tmp_path, new):
    backup, key = _old_install(tmp_path, new.env)
    code = new.start()
    body = b"x" * (64 * 1024) + b"\r\n" + _form(code, backup.read_bytes(), key)
    r, pulled = _send(body)
    assert r.status_code == 403 and pulled <= setup_restore.PRE_CODE_MAX + 1024
    assert load_settings(read_db=False).setup


def test_an_oversized_header_after_the_code_is_refused(tmp_path, new):
    backup, key = _old_install(tmp_path, new.env)
    code = new.start()
    big = 'form-data; name="backup"; filename="' + "b" * 5000 + '"'
    body = _part("code", code.encode()) + _raw_part([f"Content-Disposition: {big}"],
                                                     backup.read_bytes())
    r, _ = _send(body)
    assert r.status_code == 400 and _leftovers(new.root) == []
    assert load_settings(read_db=False).setup


# --- the code first, and an answer that arrives whole (#684) ------------------------------

def _code_step(c, code, **kw):
    return c.post("/setup/restore/code", headers=kw.get("headers", SAME), data={"code": code})


def test_the_code_step_answers_before_anything_is_uploaded(tmp_path, new, monkeypatch):
    backup, _ = _old_install(tmp_path, new.env)
    code = new.start()
    before = _state(new.db)
    with _client() as c:
        started = time.monotonic()
        r = _code_step(c, "AAAA-AAAA")
        assert r.status_code == 403 and "setup code is wrong." in r.text
        assert 'type="file"' not in r.text and time.monotonic() - started >= 0.05
        assert "connection" not in r.headers        # read whole: nothing to end
        r = _code_step(c, code.lower())
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        assert 'type="file"' in r.text and f'name="code" value="{code.lower()}"' in r.text
        assert "<script" not in r.text.split('id="restore"')[1].split("</form>")[0]
        assert _state(new.db) == before             # and the code isn't spent
        # a refusal after a right code keeps the files' form
        r = _post(c, code, b"not a database" * 100, None)
        assert r.status_code == 409 and 'action="/setup/restore"' in r.text
        # the same brake as the upload's
        monkeypatch.setattr(auth, "LOGIN_QUEUE_MAX", 0.0)
        monkeypatch.setattr(auth, "_login_next_slot", time.monotonic() + 60)
        assert _code_step(c, code).status_code == 429


def test_the_code_step_takes_a_small_form_from_this_site_in_setup_mode(new):
    code = new.start()
    with _client() as c:
        r = _code_step(c, code + " " * setup_restore.CODE_FORM_MAX)
        assert r.status_code == 403 and r.headers["connection"] == "close"
        assert _code_step(c, code, headers={}).status_code == 403
        assert _code_step(c, code, headers={"Origin": "http://evil.example"}).status_code == 403
        assert _code_step(c, '"><b>x').status_code == 403
        with db.connect(new.db) as conn:
            access.set_password(conn, "cli", auth.hash_password("set from the host"))
        done = _code_step(c, code)
        assert done.status_code == 303 and done.headers["location"] == "/"


def test_the_restores_addresses_lead_to_the_setup_page(new):
    """#701: both only take a form, and opened as addresses answered 405."""
    new.start()
    with _client() as c:
        for path in ("/setup/restore", "/setup/restore/code"):
            r = c.get(path, follow_redirects=False)
            assert r.status_code == 303 and r.headers["location"] == "/setup"


def test_a_refusal_after_the_whole_upload_ends_at_once(tmp_path, new, monkeypatch):
    """#701: nothing is left to read, so the answer isn't held open for the
    seconds that a stalled upload gets."""
    code = new.start()
    monkeypatch.setattr(setup_restore, "IDLE", 20.0)
    with _client() as c:
        started = time.monotonic()
        r = _post(c, code, b"", None)
        assert r.status_code == 400 and "Choose the backup" in r.text
        assert "connection" not in r.headers and time.monotonic() - started < 10


@pytest.fixture()
def server(new):
    """The app on a real socket, as `patchbay web` runs it."""
    import uvicorn

    new.code = new.start()
    s = uvicorn.Server(uvicorn.Config(_web().app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=s.run, daemon=True)
    thread.start()
    until = time.monotonic() + 30
    while not s.started and time.monotonic() < until:
        time.sleep(0.02)
    new.port = s.servers[0].sockets[0].getsockname()[1]
    yield new
    s.should_exit = True
    thread.join(30)


def _raw_post(port, body, *, length=None, origin=None, sent=None):
    """POST as a browser does: send everything, and only then read. The small
    receive buffer stands for a real network: the answer can't leave the
    server at once, and Linux drops what is left when a connection closes with
    bytes unread (macOS doesn't). Returns the headers, the body, and whether
    it is whole."""
    import socket

    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        s.settimeout(30)
        s.connect(("127.0.0.1", port))
        head = (f"POST /setup/restore HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                f"Origin: {origin or f'http://127.0.0.1:{port}'}\r\n"
                f"Content-Type: multipart/form-data; boundary={BOUNDARY}\r\n"
                f"Content-Length: {length or len(body)}\r\n\r\n").encode()
        try:
            s.sendall(head + body)
        except OSError:
            pass                # the server ended the connection: read what came
        time.sleep(0.5)
        got = b""
        try:
            while chunk := s.recv(65536):
                got += chunk
                headers, _, page = got.partition(b"\r\n\r\n")
                size = [int(h.split(b":")[1]) for h in headers.lower().split(b"\r\n")
                        if h.startswith(b"content-length:")]
                if size and len(page) >= size[0]:
                    return headers, page, True
        except OSError:
            pass
        headers, _, page = got.partition(b"\r\n\r\n")
        return headers, page, False


def test_a_refused_upload_gets_its_whole_answer(server, monkeypatch):
    junk = b"\0" * 3_000_000
    wrong = _form("AAAA-AAAA", junk, b"k")
    headers, page, whole = _raw_post(server.port, wrong)
    assert whole and b" 403 " in headers and b"setup code is wrong" in page
    headers, page, whole = _raw_post(server.port, wrong, origin="http://evil.example")
    assert whole and page.startswith(b"cross-origin request rejected")
    headers, page, whole = _raw_post(server.port, wrong, length=setup_restore.BODY_MAX + 1)
    assert whole and b" 413 " in headers and b"larger than" in page
    monkeypatch.setattr(setup_restore.shutil, "disk_usage",
                        lambda p: types.SimpleNamespace(free=1024))
    headers, page, whole = _raw_post(server.port, _form(server.code, junk, b"k"))
    assert whole and b" 400 " in headers and b"MiB free" in page
    assert _leftovers(server.root) == []


def _refusal(chunks, verified=False, stall=None):
    """Run a Refusal on its own: what it sent, and the bytes that it read."""
    import asyncio

    sent, read = [], [0]

    async def go():
        left = iter(chunks)

        async def receive():
            if stall is not None:
                await asyncio.sleep(stall)
            assert sent[1]["body"] == b"no", "the page goes out before anything is read"
            chunk = next(left, None)
            if chunk is None:
                await asyncio.sleep(60)
            read[0] += len(chunk)
            return {"type": "http.request", "body": chunk, "more_body": True}

        async def send(message):
            sent.append(message)
        await auth.Refusal(auth.Response("no", 403), verified)({"type": "http"}, receive, send)
    asyncio.run(go())
    assert [m.get("more_body") for m in sent] == [None, True, False]
    return read[0]


def test_what_a_refusal_reads_has_limits(monkeypatch):
    kib = [b"x" * 1024] * 100
    monkeypatch.setattr(setup_restore, "DISCARD_MAX", 10 * 1024)
    assert _refusal(kib) == 10 * 1024
    monkeypatch.setattr(setup_restore, "IDLE", 0.1)
    assert _refusal(kib, verified=True) == 100 * 1024   # a right code: the upload's own limits
    monkeypatch.setattr(setup_restore, "DISCARD_MAX", 1024 ** 2)
    monkeypatch.setattr(setup_restore, "DISCARD_IDLE", 0.1)
    started = time.monotonic()
    assert _refusal(kib[:3]) == 3 * 1024                # stalled
    monkeypatch.setattr(setup_restore, "DISCARD_WAIT", 0.3)
    assert _refusal(kib, stall=0.05) < 10 * 1024        # a byte now and then
    assert time.monotonic() - started < 5
    assert auth.Refusal.reading == 0
    monkeypatch.setattr(auth.Refusal, "reading", setup_restore.DISCARD_ATONCE)
    assert _refusal(kib) == 0                           # only so many at once


def test_a_restored_device_list_isnt_checked_until_a_poll(tmp_path, new):
    """#694: the backup's stored list is the old install's engine."""
    backup, key = _old_install(tmp_path, new.env)
    with db.connect(str(backup)) as c:
        db.save_raw(c, source="librenms", endpoint="devices",
                    payload=[{"hostname": DEVICE["name"], "status": 1}])
    code = new.start()
    with _client() as c:
        assert _post(c, code, backup.read_bytes(), key).status_code == 200
        c.post("/login", headers=SAME, data={"password": OLD_PASSWORD})
        def table():
            page = c.get("/settings/devices").text
            assert "not in the engine" not in page
            return page.split('id="h-devices"', 1)[1].split("</table>", 1)[0]
        rows = table()
        assert "not checked yet" in rows and "not there" not in rows
        assert not re.search(r">\s*up\b", rows)
        _ENGINE[:] = [new.engine]
        _poll()
        assert "not checked yet" not in table()
