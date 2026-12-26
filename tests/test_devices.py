"""Devices and SNMP credentials on Settings, added to the managed monitoring
engine through its API (#354, ADR-0007). The engine is a recording fake:
nothing here reaches a network, and every name, address, and secret is
invented. The secrets are canaries: no page, history line, export, or log
may hold them."""

import contextlib
import json
import logging
import os
import re
import sqlite3

import httpx
import pytest
from fastapi.testclient import TestClient

from patchbay import attention, auth, cli, db, devices, login_view, managed, poll, settings_store as store, web
from patchbay.config import environment, load_settings

SAME = {"Origin": "http://testserver"}
TOKEN = "7|FAKEdevicesTOKENcanary0123456789"
LINK = {"format": 1, "role": "monitor", "engine": "librenms", "address": "http://monitor:8000",
        "account": "patchbay", "token_id": 7, "token": TOKEN, "created": "2026-12-13T04:53:12Z"}
COMMUNITY = "c0mmunityCANARY"
AUTH_PW = "authCANARYpass"
PRIV_PW = "privCANARYpass"
SECRETS = (COMMUNITY, AUTH_PW, PRIV_PW)

V2C = {"name": "switches", "version": "v2c", "community": COMMUNITY}
V3 = {"name": "core", "version": "v3", "user": "monitor", "level": "authPriv",
      "auth_protocol": "SHA", "auth_password": AUTH_PW,
      "privacy_protocol": "AES", "privacy_password": PRIV_PW}
DEVICE = {"name": "sw1.example.net", "address": "192.0.2.10", "snmp": "switches"}


class Engine:
    """The monitoring engine's API, as far as the device list goes."""

    def __init__(self):
        self.seen: list[httpx.Request] = []
        self.devices: dict[str, dict] = {}
        self.refuse: tuple[int, str] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        assert request.headers["X-Auth-Token"] == TOKEN
        if self.refuse:
            return httpx.Response(self.refuse[0], json={"status": "error",
                                                        "message": self.refuse[1]})
        if request.method == "POST" and request.url.path == "/api/v0/devices":
            body = json.loads(request.content)
            if body["hostname"] in self.devices:
                return httpx.Response(400, json={"status": "error",
                                                 "message": "Already have device"})
            found = {"device_id": len(self.devices) + 1, "hostname": body["hostname"],
                     "sysName": "sw1", "os": "ios", "hardware": "WS-C2960", "status": 1,
                     "disabled": 0,
                     # an admin token's answers carry the secrets (LibreNMS 26.x)
                     "community": body.get("community"), "authpass": body.get("authpass")}
            self.devices[body["hostname"]] = found
            return httpx.Response(200, json={"status": "ok", "devices": [found]})
        if request.method == "GET" and request.url.path == "/api/v0/devices":
            return httpx.Response(200, json={"status": "ok",
                                             "devices": list(self.devices.values())})
        if request.method == "PATCH":
            wanted = request.url.path.rsplit("/", 1)[1]
            found = next((d for d in self.devices.values() if str(d["device_id"]) == wanted),
                         None)
            if found is None:
                return httpx.Response(404, json={"status": "error", "message": "not found"})
            body = json.loads(request.content)
            found[body["field"]] = body["data"]
            return httpx.Response(200, json={"status": "ok",
                                             "message": f"Device {body['field']} field has "
                                                        "been updated"})
        if request.method == "DELETE":
            wanted = request.url.path.rsplit("/", 1)[1]
            name = next((n for n, d in self.devices.items() if str(d["device_id"]) == wanted),
                        None)
            if name is None:
                return httpx.Response(404, json={"status": "error", "message": "not found"})
            del self.devices[name]
            return httpx.Response(200, json={"status": "ok", "devices": []})
        return httpx.Response(405)

    def posts(self):
        return [json.loads(r.content) for r in self.seen if r.method == "POST"]

    def patches(self):
        return [(r.url.path, json.loads(r.content)) for r in self.seen if r.method == "PATCH"]


@pytest.fixture()
def engine(tmp_path, clean_env):
    """A managed monitoring engine: the link file, and the fake behind it."""
    d = tmp_path / "link"
    d.mkdir()
    (d / managed.MONITOR_FILE).write_text(json.dumps(LINK))
    clean_env.setattr(managed, "LINK_DIR", str(d))
    clean_env.setattr(managed, "CONFIG_BACKUP_DIR", str(tmp_path / "no-config-backup"))
    fake = Engine()
    clean_env.setattr(devices, "_client", lambda settings, poll: httpx.Client(
        transport=httpx.MockTransport(fake)))
    fake.link = d
    return fake


@pytest.fixture()
def signed_in(clean_env):
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password("pw"))
    from patchbay import web
    with TestClient(web.app, follow_redirects=False) as c:
        c.cookies.set(auth.SESSION_COOKIE, auth.session_token(load_settings(), "operator"))
        yield c


def stored():
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        return store.read(c)


def everything_written():
    """Every byte of the database and the export, where no secret may be."""
    path = load_settings().db_path
    with db.connect(path) as c:
        c.commit()
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        history = json.dumps([tuple(r) for r in c.execute("SELECT * FROM settings_history")])
        settings = json.dumps([tuple(r) for r in c.execute("SELECT * FROM settings")])
    return history + settings + store.to_toml(stored().doc)


def assert_no_secret(*texts):
    for text in texts:
        for s in SECRETS + (TOKEN.split("|")[1],):
            assert s not in text


def change(edit, entered=None):
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        return store.change_devices(c, environment(), "test", edit, entered)


def add_credential(doc, raw):
    entry = store.check_entry("snmp_credentials", {
        k: v for k, v in raw.items() if k not in store.SNMP_SECRET_ENV})
    return {**doc, "snmp_credentials": [*doc.get("snmp_credentials", []), entry]}


def secret_of(raw):
    return {raw["name"]: {k: raw[k] for k in store.SNMP_SECRET_ENV if k in raw}}


# --- the settings ---------------------------------------------------------------

@pytest.mark.parametrize("raw,why", [
    ({"name": "a", "version": "v1"}, "version must be one of v2c, v3"),
    ({"name": "a", "version": "v2c", "user": "x"}, "is SNMP v2c, which has no 'user'"),
    ({"name": "a", "version": "v3", "level": "authPriv", "auth_protocol": "SHA",
      "privacy_protocol": "AES"}, "needs 'user'"),
    ({"name": "a", "version": "v3", "user": "u", "level": "authNoPriv"}, "auth_protocol"),
    ({"name": "a", "version": "v3", "user": "u", "level": "authNoPriv", "auth_protocol": "SHA",
      "privacy_protocol": "AES"}, "privacy_protocol"),
    ({"name": "a", "version": "v2c", "community_env": "PATCHBAY_DB"}, "must end in"),
    ({"name": "a", "version": "v2c", "community_env": "PATCHBAY_X_PASSWORD"}, "for itself"),
    ({"name": "a", "version": "v2c", "community_env": "OPNSENSE_API_SECRET"}, "for itself"),
    ({"name": "a", "version": "v2c", "community_env": "MYSQL_PASSWORD"}, "for itself"),
    ({"name": "a", "version": "v2c", "community_env": "A B"}, "name of an environment"),
    ({"name": "a", "version": "v2c", "community_env": "HOME"}, "must end in"),
    ({"name": "a", "version": "v2c", "community_env": "SWITCH_TOKEN"}, "must end in"),
    ({"name": "a/b", "version": "v2c"}, "letters"),
])
def test_an_snmp_credential_is_checked_whole(raw, why):
    with pytest.raises(ValueError, match=why.replace("(", r"\(").replace(")", r"\)")):
        store.check_entry("snmp_credentials", raw)


@pytest.mark.parametrize("raw,why", [
    ({"name": "12345", "address": "192.0.2.1"}, "hostname"),     # the engine reads an id
    ({"name": "sw 1", "address": "192.0.2.1"}, "hostname"),
    ({"name": "sw1", "address": "sw1.example.net"}, "IPv4 or IPv6"),
    ({"name": "sw1", "address": "0.0.0.0"}, "own address"),
    ({"name": "sw1", "address": "224.0.0.1"}, "own address"),
    ({"name": "sw1", "address": "fe80::1%eth0"}, "IPv4 or IPv6"),    # a scope is the host's
    ({"name": "fe80::1%eth0", "address": "192.0.2.1"}, "hostname"),
])
def test_a_device_is_checked(raw, why):
    with pytest.raises(ValueError, match=why):
        store.check_entry("devices", raw)


@pytest.mark.parametrize("name", ["SWITCH_COMMUNITY", "CORE_SNMP_PASSWORD", "LAB_SECRET"])
def test_a_variable_that_says_what_it_holds_is_taken(name):
    e = store.check_entry("snmp_credentials", {"name": "a", "version": "v2c",
                                                "community_env": name})
    assert e["community_env"] == name


def test_a_device_names_its_address_and_credential():
    e = store.check_entry("devices", {"name": "sw1.example.net.", "address": "2001:db8::0:1",
                                      "snmp": "switches"})
    assert e == {"name": "sw1.example.net", "address": "2001:db8::1", "snmp": "switches"}
    assert store.device_problems({"devices": [e]}) == [
        "devices, entry 1: there is no SNMP credential called 'switches'"]


def test_a_settings_file_with_a_device_and_no_credential_is_refused():
    with pytest.raises(store.BadSettings, match="no SNMP credential called 'x'"):
        store.from_toml('[[devices]]\nname = "sw1"\naddress = "192.0.2.1"\nsnmp = "x"\n')


def test_a_secret_is_encrypted_and_recorded_without_itself(engine, clean_env, caplog):
    caplog.set_level(logging.DEBUG)
    change(lambda d: add_credential(add_credential(d, V2C), V3), {**secret_of(V2C), **secret_of(V3)})
    s = stored()
    assert set(s.snmp_secrets) == {"switches", "core"}
    vault = store.Vault(environment())
    assert store.snmp_secret(vault, s, "switches") == {"community": COMMUNITY}
    assert store.snmp_secret(vault, s, "core") == {"auth_password": AUTH_PW,
                                                   "privacy_password": PRIV_PW}
    assert_no_secret(everything_written(), caplog.text)
    with db.connect(load_settings().db_path) as c:
        assert "SNMP credential core: secret saved" in [
            h["new"] for h in store.history(c, 10)]
    export = store.to_toml(s.doc)
    assert '[[snmp_credentials]]\nname = "core"\nversion = "v3"\nuser = "monitor"' in export


def test_a_credential_without_a_secret_that_it_needs_is_refused(engine):
    with pytest.raises(store.DevicesRefused, match="community is empty"):
        change(lambda d: add_credential(d, V2C), {"switches": {"community": ""}})
    with pytest.raises(store.DevicesRefused, match="at least 8"):
        change(lambda d: add_credential(d, V3), {"core": {"auth_password": "short",
                                                          "privacy_password": PRIV_PW}})
    assert stored().snmp_secrets == {}


def test_other_edits_cant_change_devices(engine, clean_env):
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        with pytest.raises(store.SourcesLocked, match="signed-in session"):
            store.change(c, environment(), "x", lambda d: add_credential(d, V2C))
    assert "snmp_credentials" not in stored().doc


def test_a_credential_in_use_isnt_changed_and_a_device_isnt_edited(engine):
    change(lambda d: add_credential(d, V2C), secret_of(V2C))
    change(lambda d: {**d, "devices": [DEVICE]})
    with pytest.raises(store.DevicesRefused, match="in use"):
        change(lambda d: d, {"switches": {"community": "another"}})
    with pytest.raises(store.DevicesRefused, match="delete it, and add it again"):
        change(lambda d: {**d, "devices": [{**DEVICE, "address": "192.0.2.11"}]})
    # a note isn't the engine's
    change(lambda d: {**d, "devices": [{**DEVICE, "note": "rack 2"}]})
    assert store.snmp_secret(store.Vault(environment()), stored(), "switches") \
        == {"community": COMMUNITY}


def test_a_credential_in_use_keeps_its_shape_without_a_saved_secret(engine):
    open_ = {"name": "open", "version": "v3", "user": "monitor", "level": "noAuthNoPriv"}
    change(lambda d: add_credential(d, open_))
    change(lambda d: {**d, "devices": [{**DEVICE, "snmp": "open"}]})
    assert "open" not in stored().snmp_secrets
    with pytest.raises(store.DevicesRefused, match="in use"):
        change(lambda d: {**d, "snmp_credentials": [{**open_, "user": "another"}]})


def test_two_names_that_differ_in_case_are_one_device_to_the_engine(engine):
    change(lambda d: add_credential(d, V2C), secret_of(V2C))
    with pytest.raises(store.DevicesRefused, match="same name"):
        change(lambda d: {**d, "devices": [DEVICE, {**DEVICE, "name": "SW1.example.net",
                                                    "address": "192.0.2.11"}]})


def test_an_engine_that_quotes_the_secret_html_escaped_shows_none_of_it():
    secret = {"community": "a<b&c'd"}
    text = devices.hide("got a&lt;b&amp;c&#x27;d and a&lt;b&amp;c'd", load_settings(), secret)
    assert "a&lt;b" not in text and text.count("•••") == 2


def test_removing_a_credential_removes_its_secret(engine):
    change(lambda d: add_credential(d, V2C), secret_of(V2C))
    change(lambda d: {**d, "snmp_credentials": []})
    assert stored().snmp_secrets == {}


# --- the command line and the first start ---------------------------------------------

FILE = '''[[snmp_credentials]]
name = "switches"
version = "v2c"
community_env = "SWITCH_COMMUNITY"

[[devices]]
name = "sw1.example.net"
address = "192.0.2.10"
snmp = "switches"
'''


def test_the_import_command_takes_secrets_from_the_variables_the_file_names(
        engine, clean_env, tmp_path, capsys):
    f = tmp_path / "import.toml"
    f.write_text(FILE)
    clean_env.setenv("SWITCH_COMMUNITY", COMMUNITY)
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        store.ensure(c, environment())
    assert cli.main(["settings", "import", str(f)]) == 0
    out = capsys.readouterr()
    assert "SNMP credential switches: secret saved" in out.out
    assert "the next poll adds these to the monitoring engine" in out.err
    assert_no_secret(out.out, out.err, everything_written())
    assert store.snmp_secret(store.Vault(environment()), stored(), "switches") \
        == {"community": COMMUNITY}
    assert cli.main(["settings", "import", str(f)]) == 0       # a job that repeats it
    assert "already match" in capsys.readouterr().err
    # a new secret for a credential in use is a rotation, which patchbay refuses
    clean_env.setenv("SWITCH_COMMUNITY", "another")
    assert cli.main(["settings", "import", str(f)]) == 1
    assert "in use" in capsys.readouterr().err
    # a file without devices leaves them alone
    f.write_text("config_keep = 3\n")
    assert cli.main(["settings", "import", str(f)]) == 0
    assert [d["name"] for d in stored().doc["devices"]] == ["sw1.example.net"]


def test_the_first_start_takes_the_files_secrets_from_the_environment(engine, clean_env, tmp_path):
    (tmp_path / "settings.toml").write_text(FILE)
    clean_env.setenv("SWITCH_COMMUNITY", COMMUNITY)
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        store.ensure(c, environment())
    s = stored()
    assert [d["name"] for d in s.doc["devices"]] == ["sw1.example.net"]
    assert store.snmp_secret(store.Vault(environment()), s, "switches") == {"community": COMMUNITY}
    assert_no_secret(everything_written())


def test_the_page_doesnt_import_devices_from_the_file(engine, tmp_path, client_page):
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        store.change(c, environment(), "test", lambda d: {**d, "config_keep": 3})
    (tmp_path / "settings.toml").write_text("config_keep = 3\n" + FILE)
    page = client_page.get("/settings/file").text
    assert "only <span class=\"mono\">patchbay settings import</span> takes them" in page
    assert 'value="' not in page.split('id="settingsfile"')[1].split("</div>")[0]


@pytest.fixture()
def client_page(clean_env):
    from patchbay import web
    return TestClient(web.app)


# --- Settings ------------------------------------------------------------------------

def form_credential(client, raw):
    return client.post("/settings/devices/credential", data=raw, headers=SAME)


def test_settings_adds_a_device_to_the_engine_with_its_ip_override(engine, signed_in, caplog):
    caplog.set_level(logging.DEBUG)
    r = form_credential(signed_in, {**V2C, "user": "ignored", "note": "access switches"})
    assert r.status_code == 303 and r.headers["location"] == "/settings/snmp"
    page = signed_in.get("/settings/snmp").text
    assert 'id="snmp-switches"' in page and "saved" in page
    r = signed_in.post("/settings/devices/add", data={**DEVICE, "note": "rack 1"}, headers=SAME)
    assert r.status_code == 200, r.text
    assert "Device added" in r.text and "WS-C2960" in r.text and "ios" in r.text
    assert engine.posts() == [{"hostname": "sw1.example.net", "overwrite_ip": "192.0.2.10",
                               "snmpver": "v2c", "community": COMMUNITY}]
    assert stored().doc["devices"] == [{**DEVICE, "note": "rack 1"}]
    page = signed_in.get("/settings/devices").text
    assert 'id="device-sw1.example.net"' in page
    assert_no_secret(r.text, page, everything_written(), caplog.text)


def test_a_v3_credential_reaches_the_engine_whole(engine, signed_in):
    assert form_credential(signed_in, {**V3, "community": "dropped"}).status_code == 303
    assert "community" not in str(stored().snmp_secrets)
    r = signed_in.post("/settings/devices/add", data={**DEVICE, "snmp": "core"}, headers=SAME)
    assert r.status_code == 200
    assert engine.posts()[0] == {
        "hostname": "sw1.example.net", "overwrite_ip": "192.0.2.10", "snmpver": "v3",
        "authlevel": "authPriv", "authname": "monitor", "authalgo": "SHA", "authpass": AUTH_PW,
        "cryptoalgo": "AES", "cryptopass": PRIV_PW}


def test_the_engines_refusal_is_shown_without_the_secret_and_nothing_is_saved(engine, signed_in):
    form_credential(signed_in, V2C)
    engine.refuse = (400, f"Could not connect to sw1.example.net with community {COMMUNITY}")
    r = signed_in.post("/settings/devices/add", data=DEVICE, headers=SAME)
    assert r.status_code == 502
    assert "Could not connect to sw1.example.net with community •••" in r.text
    assert "Nothing was saved" in r.text
    assert_no_secret(r.text)
    assert "devices" not in stored().doc


def test_a_refused_add_keeps_what_was_typed_but_no_password(engine, signed_in):
    form_credential(signed_in, V2C)
    engine.refuse = (400, "Could not connect")
    typed = {**DEVICE, "note": 'rack "1"', "password": "pw-typed-secret",
             "enable": "enable-typed-secret", "community": "community-typed-secret"}
    r = signed_in.post("/settings/devices/add", data=typed, headers=SAME)
    assert r.status_code == 502 and "Device not added" in r.text
    for value in (f'value="{DEVICE["name"]}"', f'value="{DEVICE["address"]}"',
                  'value="rack &#34;1&#34;"', f'<option selected>{DEVICE["snmp"]}</option>'):
        assert value in r.text, value
    assert "typed-secret" not in r.text
    # device_action.html: a reload would post the add again
    assert "const POSTED = true;" in r.text
    assert_no_secret(r.text)


def test_an_engine_that_doesnt_answer_is_said_in_plain_words(engine, signed_in, clean_env):
    form_credential(signed_in, V2C)

    def down(request):
        raise httpx.ConnectError("refused", request=request)

    clean_env.setattr(devices, "_client", lambda settings, poll: httpx.Client(
        transport=httpx.MockTransport(down)))
    r = signed_in.post("/settings/devices/add", data=DEVICE, headers=SAME)
    assert r.status_code == 502 and "didn&#39;t answer. Check on Ops" in r.text
    assert "ConnectError" not in r.text


@pytest.mark.parametrize("data,why", [
    ({**DEVICE, "snmp": "nope"}, "That SNMP credential is gone."),
    ({**DEVICE, "address": "192.0.2.999"}, "IPv4 or IPv6"),
    ({k: v for k, v in DEVICE.items() if k != "snmp"}, "Pick an SNMP credential"),
])
def test_a_device_that_cant_be_added_never_reaches_the_engine(engine, signed_in, data, why):
    form_credential(signed_in, V2C)
    r = signed_in.post("/settings/devices/add", data=data, headers=SAME)
    assert r.status_code in (400, 409) and why in r.text
    assert engine.seen == []


def test_a_second_device_with_one_address_is_refused(engine, signed_in):
    form_credential(signed_in, V2C)
    signed_in.post("/settings/devices/add", data=DEVICE, headers=SAME)
    r = signed_in.post("/settings/devices/add", data={**DEVICE, "name": "sw2"}, headers=SAME)
    assert r.status_code == 409 and "has the address 192.0.2.10 already" in r.text
    assert len(engine.posts()) == 1


def test_removal_asks_first_and_says_what_the_engine_deletes(engine, signed_in):
    form_credential(signed_in, V2C)
    signed_in.post("/settings/devices/add", data=DEVICE, headers=SAME)
    r = signed_in.post("/settings/devices/remove", data={"name": DEVICE["name"]}, headers=SAME)
    assert r.status_code == 200 and "Delete sw1.example.net?" in r.text
    assert devices.DELETES in r.text and 'name="confirmed" value="yes"' in r.text
    assert not [q for q in engine.seen if q.method == "DELETE"]
    r = signed_in.post("/settings/devices/remove",
                       data={"name": DEVICE["name"], "confirmed": "yes"}, headers=SAME)
    assert r.status_code == 200 and "Deleted sw1.example.net from patchbay and from the" in r.text
    assert [q.url.path for q in engine.seen if q.method == "DELETE"] == ["/api/v0/devices/1"]
    assert stored().doc.get("devices", []) == []


def test_removing_a_device_takes_its_config_backup_login_with_it(engine, signed_in):
    form_credential(signed_in, V2C)
    signed_in.post("/settings/devices/add", data=DEVICE, headers=SAME)
    with db.connect(load_settings().db_path) as c:
        store.change_logins(c, environment(), "test", lambda doc, saved: ({
            **doc, "logins": [{"name": "backup", "user": "reader"}],
            "device_logins": [{"device": DEVICE["name"], "login": "backup", "model": "ios"}]},
            {}))
    signed_in.post("/settings/devices/remove", data={"name": DEVICE["name"], "confirmed": "yes"},
                   headers=SAME)
    doc = stored().doc
    assert not doc.get("devices") and not doc.get("device_logins") and doc["logins"]


def test_removing_a_device_the_engine_lacks_takes_it_off_the_list(engine, signed_in):
    form_credential(signed_in, V2C)
    signed_in.post("/settings/devices/add", data=DEVICE, headers=SAME)
    engine.devices.clear()
    r = signed_in.post("/settings/devices/remove",
                       data={"name": DEVICE["name"], "confirmed": "yes"}, headers=SAME)
    assert r.status_code == 200 and "didn&#39;t have it" in r.text
    assert not [q for q in engine.seen if q.method == "DELETE"]
    assert stored().doc.get("devices", []) == []


def test_a_credential_that_devices_use_cant_be_removed(engine, signed_in):
    form_credential(signed_in, V2C)
    signed_in.post("/settings/devices/add", data=DEVICE, headers=SAME)
    r = signed_in.post("/settings/devices/credential/remove", data={"name": "switches"},
                       headers=SAME)
    assert r.status_code == 409 and "Devices use it: sw1.example.net" in r.text
    assert "switches" in stored().snmp_secrets


def test_a_second_credential_with_one_name_is_refused(engine, signed_in):
    form_credential(signed_in, V2C)
    r = form_credential(signed_in, {**V2C, "community": "another"})
    assert r.status_code == 400 and "already" in r.text
    assert store.snmp_secret(store.Vault(environment()), stored(), "switches") \
        == {"community": COMMUNITY}


def test_from_another_site_nothing_changes(engine, signed_in):
    assert signed_in.post("/settings/devices/credential", data=V2C).status_code == 403
    assert "snmp_credentials" not in stored().doc


@pytest.mark.parametrize("override", [False, True])
def test_with_sign_in_off_nobody_changes_devices(engine, clean_env, override):
    if override:
        clean_env.setenv("PATCHBAY_OPEN_SOURCE_EDITING", "on")
    from patchbay import web
    with TestClient(web.app, follow_redirects=False) as c:
        assert c.post("/settings/devices/credential", data=V2C, headers=SAME).status_code == 403
        assert c.post("/settings/devices/add", data=DEVICE, headers=SAME).status_code == 403
        assert c.post("/settings/devices/remove", data={"name": "x", "confirmed": "yes"},
                      headers=SAME).status_code == 403
        page = c.get("/settings/devices").text
    assert "Read-only while sign-in is off" in page.split('id="devices"')[1]
    assert 'action="/settings/devices/add"' not in page
    assert engine.seen == [] and "snmp_credentials" not in stored().doc


def test_toward_an_engine_you_run_yourself_the_section_is_read_only(engine, signed_in):
    (engine.link / managed.MONITOR_FILE).unlink()
    r = form_credential(signed_in, V2C)
    assert r.status_code == 409 and "stack file runs" in r.text
    page = signed_in.get("/settings/devices").text
    assert "the stack doesn&#39;t run your monitoring engine" in page \
        or "the stack doesn't run your monitoring engine" in page
    assert 'action="/settings/devices/credential"' not in page
    assert engine.seen == []


# --- the poll's restore step ---------------------------------------------------------

class FakeLibreNMS:
    """A LibreNMS collection that stores the engine's device list."""

    def __init__(self, engine):
        self.engine = engine

    def collect(self, settings, conn):
        db.save_raw(conn, source="librenms", endpoint="devices",
                    payload=list(self.engine.devices.values()))
        return "ok"


def run_poll():
    settings = load_settings()
    report = poll.Report()
    with db.connect(settings.db_path) as c:
        db.init(c)
        poll.run_cycle(c, settings, {"librenms": FakeLibreNMS(ENGINE[0])}, report,
                       configured=["librenms"], full=True)
    return report.lines


ENGINE: list = []


def test_the_poll_adds_again_a_device_that_the_engine_lacks(engine, signed_in, clean_env):
    ENGINE[:] = [engine]
    clean_env.setattr(poll, "_pin", lambda *a, **k: None)
    form_credential(signed_in, V2C)
    signed_in.post("/settings/devices/add", data=DEVICE, headers=SAME)
    engine.devices.clear()          # a new host, after a restore
    lines = run_poll()
    assert any("devices: added 1 that the monitoring engine lacked: sw1.example.net" in ln
               for ln in lines), lines
    assert len(engine.posts()) == 2 and "sw1.example.net" in engine.devices
    lines = run_poll()              # the engine has it now
    assert len(engine.posts()) == 2


def test_a_device_that_the_engine_refuses_waits_an_hour(engine, signed_in, clean_env):
    ENGINE[:] = [engine]
    clean_env.setattr(poll, "_pin", lambda *a, **k: None)
    form_credential(signed_in, V2C)
    signed_in.post("/settings/devices/add", data=DEVICE, headers=SAME)
    engine.devices.clear()
    engine.refuse = (400, f"no answer with {COMMUNITY}")
    lines = run_poll()
    assert any("couldn't add sw1.example.net" in ln and "•••" in ln for ln in lines), lines
    assert_no_secret("\n".join(lines))
    page = signed_in.get("/settings/devices").text
    assert ">not there<" in page and "The monitoring engine refused it" in page
    assert_no_secret(page)
    sent = len(engine.seen)
    lines = run_poll()
    assert len(engine.seen) == sent
    assert any("Next try in about 60 minutes, or when you poll from Ops" in ln for ln in lines)
    assert "next try in about 60 minutes, or when you poll from Ops" in page


@pytest.mark.parametrize("how", ["button", "engine button", "command", "poller"])
def test_a_poll_that_a_person_starts_tries_a_refused_device_at_once(
        engine, signed_in, clean_env, monkeypatch, how):
    """#777: only the poller's own polls wait out the hour."""
    ENGINE[:] = [engine]
    clean_env.setattr(poll, "_pin", lambda *a, **k: None)
    form_credential(signed_in, V2C)
    signed_in.post("/settings/devices/add", data=DEVICE, headers=SAME)
    engine.devices.clear()
    engine.refuse = (400, "no answer")
    run_poll()
    engine.refuse = None
    monkeypatch.setattr("patchbay.collectors.available",
                        lambda settings: {"librenms": FakeLibreNMS(ENGINE[0])})
    monkeypatch.setattr(cli, "available",
                        lambda settings: {"librenms": FakeLibreNMS(ENGINE[0])})
    posts = len(engine.posts())
    if how.endswith("button"):
        source = "?source=librenms" if how == "engine button" else ""
        assert signed_in.post("/ops/poll" + source, headers=SAME).status_code == 200
    else:
        cli.main(["poll"] + (["--service", "poller"] if how == "poller" else []))
    assert len(engine.posts()) == posts + (how != "poller")


@pytest.mark.parametrize("at", [None, "soon", 2 ** 40])
def test_a_refusal_without_a_usable_time_is_tried_at_the_next_poll(
        engine, signed_in, clean_env, at):
    ENGINE[:] = [engine]
    clean_env.setattr(poll, "_pin", lambda *a, **k: None)
    form_credential(signed_in, V2C)
    signed_in.post("/settings/devices/add", data=DEVICE, headers=SAME)
    engine.devices.clear()
    with contextlib.closing(web._conn()) as conn:
        db.set_state(conn, devices.STATE_KEY,
                      json.dumps({"sw1.example.net": {"at": at, "why": "no answer"}}))
        db.set_state(conn, devices.BUSY_KEY, "{}")     # the add above is long past
        conn.commit()
    assert "next try at the next poll" in signed_in.get("/settings/devices").text
    run_poll()
    assert "sw1.example.net" in engine.devices


def test_no_restore_toward_an_engine_you_run_yourself(engine, signed_in, clean_env):
    ENGINE[:] = [engine]
    clean_env.setattr(poll, "_pin", lambda *a, **k: None)
    form_credential(signed_in, V2C)
    signed_in.post("/settings/devices/add", data=DEVICE, headers=SAME)
    engine.devices.clear()
    sent = len(engine.seen)
    (engine.link / managed.MONITOR_FILE).unlink()
    clean_env.setenv("LIBRENMS_URL", "http://librenms.example.net")
    clean_env.setenv("LIBRENMS_TOKEN", "x")
    run_poll()
    assert len(engine.seen) == sent


def test_the_poll_adds_again_a_device_on_a_credential_without_secrets(engine, clean_env):
    ENGINE[:] = [engine]
    clean_env.setattr(poll, "_pin", lambda *a, **k: None)
    open_ = {"name": "open", "version": "v3", "user": "monitor", "level": "noAuthNoPriv"}
    change(lambda d: add_credential(d, open_))          # as an import saves it: no secret
    change(lambda d: {**d, "devices": [{**DEVICE, "snmp": "open"}]})
    lines = run_poll()
    assert any("devices: added 1" in ln for ln in lines), lines
    assert engine.posts()[0]["authlevel"] == "noAuthNoPriv"


def _list_then(engine, act):
    """A poll whose device list was fetched before `act` ran."""
    settings = load_settings()

    class Stale(FakeLibreNMS):
        def collect(self, settings, conn):
            fetched = list(self.engine.devices.values())
            act()
            db.save_raw(conn, source="librenms", endpoint="devices", payload=fetched)
            return "ok"

    report = poll.Report()
    with db.connect(settings.db_path) as c:
        db.init(c)
        poll.run_cycle(c, settings, {"librenms": Stale(engine)}, report,
                       configured=["librenms"], full=True)
    return report.lines


def test_the_poll_leaves_a_device_alone_that_settings_just_added(engine, signed_in, clean_env):
    clean_env.setattr(poll, "_pin", lambda *a, **k: None)
    form_credential(signed_in, V2C)
    lines = _list_then(engine, lambda: signed_in.post("/settings/devices/add", data=DEVICE,
                                                      headers=SAME))
    assert len(engine.posts()) == 1 and not any("devices:" in ln for ln in lines), lines
    with db.connect(load_settings().db_path) as c:
        assert "sw1.example.net" not in devices._refusals(c)


def test_the_poll_leaves_a_device_alone_that_settings_is_removing(engine, signed_in, clean_env):
    ENGINE[:] = [engine]
    clean_env.setattr(poll, "_pin", lambda *a, **k: None)
    form_credential(signed_in, V2C)
    signed_in.post("/settings/devices/add", data=DEVICE, headers=SAME)
    # the engine deleted it, and the list after that came before patchbay's own save
    engine.devices.clear()
    with db.connect(load_settings().db_path) as c:
        devices.mark(c, DEVICE["name"])
    lines = run_poll()
    assert len(engine.posts()) == 1 and not any("devices:" in ln for ln in lines), lines


# --- pausing a device's polling (#552) -----------------------------------------------

def test_polling_is_a_setting_that_only_says_paused():
    assert store.check_entry("devices", {**DEVICE, "polling": "paused"})["polling"] == "paused"
    with pytest.raises(ValueError):
        store.check_entry("devices", {**DEVICE, "polling": "off"})
    text = store.to_toml({"devices": [{**DEVICE, "polling": "paused"}]})
    assert 'polling = "paused"' in text
    assert store.from_toml(store.to_toml({"snmp_credentials": [V2C], "devices": [
        {**DEVICE, "polling": "paused"}]}))["devices"] == [{**DEVICE, "polling": "paused"}]
    # a settings file from before #552 has no polling key: its devices poll (ADR-0006)
    assert "polling" not in store.check_entry("devices", dict(DEVICE))


def test_polling_may_change_but_the_address_still_may_not(engine):
    change(lambda d: add_credential(d, V2C), secret_of(V2C))
    change(lambda d: {**d, "devices": [DEVICE]})
    change(lambda d: {**d, "devices": [{**DEVICE, "polling": "paused"}]})
    assert stored().doc["devices"] == [{**DEVICE, "polling": "paused"}]
    with pytest.raises(store.DevicesRefused):
        change(lambda d: {**d, "devices": [{**DEVICE, "address": "192.0.2.11",
                                            "polling": "paused"}]})


def _added(engine, signed_in):
    form_credential(signed_in, V2C)
    assert signed_in.post("/settings/devices/add", data=DEVICE, headers=SAME).status_code == 200


def test_the_polling_switch_sets_the_engines_disable_flag(engine, signed_in, caplog):
    _added(engine, signed_in)
    r = signed_in.post("/settings/devices/polling", data={"name": DEVICE["name"], "to": "paused"},
                       headers=SAME)
    assert r.status_code == 303
    assert r.headers["location"] == "/settings/devices?polling=paused#device-sw1.example.net"
    assert engine.patches() == [("/api/v0/devices/1", {"field": "disabled", "data": 1})]
    assert stored().doc["devices"] == [{**DEVICE, "polling": "paused"}]
    with db.connect(load_settings().db_path) as c:
        assert any((h["new"] or "").endswith("polling paused") for h in store.history(c, 10))
    r = signed_in.post("/settings/devices/polling", data={"name": DEVICE["name"], "to": "on"},
                       headers=SAME)
    assert r.status_code == 303
    assert engine.patches()[-1] == ("/api/v0/devices/1", {"field": "disabled", "data": 0})
    assert stored().doc["devices"] == [DEVICE]
    assert_no_secret(r.text, everything_written(), caplog.text)


def test_the_page_says_paused_and_since_when(engine, signed_in):
    _added(engine, signed_in)
    signed_in.post("/settings/devices/polling", data={"name": DEVICE["name"], "to": "paused"},
                   headers=SAME)
    with db.connect(load_settings().db_path) as c:      # as the next poll stores it
        db.save_raw(c, source="librenms", endpoint="devices",
                    payload=list(engine.devices.values()))
    page = " ".join(signed_in.get("/settings/devices").text.split())
    assert 'aria-checked="false"' in page and "paused since" in page
    assert "the engine keeps its graphs and history" in page


def test_a_pause_undone_in_the_engine_is_shown_and_left_alone(engine, signed_in, clean_env):
    ENGINE[:] = [engine]
    clean_env.setattr(poll, "_pin", lambda *a, **k: None)
    _added(engine, signed_in)
    signed_in.post("/settings/devices/polling", data={"name": DEVICE["name"], "to": "paused"},
                   headers=SAME)
    engine.devices[DEVICE["name"]]["disabled"] = 0      # someone turned it back on there
    sent = len(engine.patches())
    run_poll()
    run_poll()
    assert len(engine.patches()) == sent
    page = " ".join(signed_in.get("/settings/devices").text.split())
    assert "someone turned its polling back on there" in page


def test_a_restored_device_comes_back_paused(engine, signed_in, clean_env):
    ENGINE[:] = [engine]
    clean_env.setattr(poll, "_pin", lambda *a, **k: None)
    _added(engine, signed_in)
    signed_in.post("/settings/devices/polling", data={"name": DEVICE["name"], "to": "paused"},
                   headers=SAME)
    engine.devices.clear()          # a new host, after a restore
    lines = run_poll()
    assert any("devices: added 1" in ln for ln in lines), lines
    assert engine.devices[DEVICE["name"]]["disabled"] == 1
    assert engine.patches()[-1][1] == {"field": "disabled", "data": 1}


def test_a_restored_device_that_couldnt_be_paused_is_paused_at_the_next_poll(
        engine, signed_in, clean_env):
    ENGINE[:] = [engine]
    clean_env.setattr(poll, "_pin", lambda *a, **k: None)
    _added(engine, signed_in)
    signed_in.post("/settings/devices/polling", data={"name": DEVICE["name"], "to": "paused"},
                   headers=SAME)
    engine.devices.clear()
    real = engine.__call__

    def no_patch(request):
        if request.method == "PATCH":
            engine.seen.append(request)
            return httpx.Response(500, json={"status": "error", "message": "busy"})
        return real(request)
    clean_env.setattr(devices, "_client", lambda settings, poll: httpx.Client(
        transport=httpx.MockTransport(no_patch)))
    lines = run_poll()
    assert any("couldn't pause" in ln for ln in lines), lines
    assert engine.devices[DEVICE["name"]]["disabled"] == 0
    clean_env.setattr(devices, "_client", lambda settings, poll: httpx.Client(
        transport=httpx.MockTransport(engine)))
    lines = run_poll()
    assert any("paused the monitoring engine's polling of" in ln for ln in lines), lines
    assert engine.devices[DEVICE["name"]]["disabled"] == 1
    sent = len(engine.patches())
    run_poll()
    assert len(engine.patches()) == sent


def test_the_engines_refusal_of_a_pause_saves_nothing(engine, signed_in):
    _added(engine, signed_in)
    engine.refuse = (500, "Device disabled field failed to be updated")
    r = signed_in.post("/settings/devices/polling", data={"name": DEVICE["name"], "to": "paused"},
                       headers=SAME)
    assert r.status_code == 502 and "Nothing changed" in r.text
    assert stored().doc["devices"] == [DEVICE]


def test_a_device_the_engine_lacks_is_paused_on_the_list(engine, signed_in):
    _added(engine, signed_in)
    engine.devices.clear()
    r = signed_in.post("/settings/devices/polling", data={"name": DEVICE["name"], "to": "paused"},
                       headers=SAME)
    assert r.status_code == 303 and engine.patches() == []
    assert r.headers["location"].startswith("/settings/devices?polling=paused-later#")
    assert stored().doc["devices"] == [{**DEVICE, "polling": "paused"}]
    page = " ".join(signed_in.get(r.headers["location"]).text.split())
    assert "doesn't have the device yet: patchbay adds it at the next poll, paused" in page


@pytest.mark.parametrize("data", [{"name": DEVICE["name"], "to": "off"},
                                  {"name": "nope.example.net", "to": "paused"}])
def test_a_polling_request_this_page_doesnt_send_changes_nothing(engine, signed_in, data):
    _added(engine, signed_in)
    r = signed_in.post("/settings/devices/polling", data=data, headers=SAME)
    assert r.status_code in (400, 409) and engine.patches() == []


def test_the_polling_switch_takes_a_signed_in_session_from_this_site(engine, signed_in, clean_env):
    _added(engine, signed_in)
    data = {"name": DEVICE["name"], "to": "paused"}
    assert signed_in.post("/settings/devices/polling", data=data).status_code == 403
    signed_in.cookies.clear()
    r = signed_in.post("/settings/devices/polling", data=data, headers=SAME)
    assert r.status_code in (303, 401, 403) and "/settings/devices?" not in r.headers.get(
        "location", "")
    assert engine.patches() == [] and stored().doc["devices"] == [DEVICE]


# --- adding a device with its config backup login (#552) --------------------------------

LOGIN_PW = "l0ginCANARY pass"        # a space: kept


def _a_login(signed_in):
    with db.connect(load_settings().db_path) as c:
        store.change_logins(c, environment(), "test", lambda doc, saved: (
            {**doc, "logins": [{"name": "backup", "user": "reader"}]}, {"backup": LOGIN_PW}))


def test_a_device_is_added_with_its_login_in_one_change(engine, signed_in, caplog):
    form_credential(signed_in, V2C)
    _a_login(signed_in)
    data = {**DEVICE, "login": "backup", "model": "ios"}
    r = signed_in.post("/settings/devices/add", data=data, headers=SAME)
    assert r.status_code == 200 and "signs in to it with the login backup next" in r.text
    doc = stored()
    assert doc.doc["devices"] == [DEVICE]
    assert doc.doc["device_logins"] == [{"device": DEVICE["name"], "login": "backup",
                                         "model": "ios"}]
    opened = store.open_login_all(store.Vault(environment()), "backup",
                                  doc.login_secrets["backup"][0])
    assert opened[0] == [[DEVICE["name"], DEVICE["address"]]] and opened[1] == LOGIN_PW
    with db.connect(load_settings().db_path) as c:
        lines = [h for h in store.history(c, 10) if h["who"] == "operator"]
    assert any("sw1.example.net uses login backup" in (h["new"] or "") for h in lines)
    assert any(h["new"] == f"login backup: password given to {DEVICE['name']} at {DEVICE['address']}"
               for h in lines)
    for text in (r.text, everything_written(), caplog.text,
                 signed_in.get("/settings/devices").text):
        assert_no_secret(text)
        assert LOGIN_PW not in text


def test_a_device_that_an_import_gave_a_login_before_it_was_added_gets_the_password(
        engine, signed_in):
    form_credential(signed_in, V2C)
    _a_login(signed_in)
    uses = {"device": DEVICE["name"], "login": "backup", "model": "ios"}
    with db.connect(load_settings().db_path) as c:
        store.change_logins(c, environment(), "import", lambda doc, saved: (
            {**doc, "device_logins": [uses]}, {}))
    r = signed_in.post("/settings/devices/add", data={**DEVICE, "login": "backup", "model": "ios"},
                       headers=SAME)
    assert "signs in to it with the login backup next" in r.text
    doc = stored()
    assert doc.doc["device_logins"] == [uses]
    assert store.open_login(store.Vault(environment()), "backup", doc.login_secrets["backup"][0]
                            ) == ([[DEVICE["name"], DEVICE["address"]]], LOGIN_PW)


def test_the_add_form_asks_only_for_what_the_picked_login_needs(engine, signed_in):
    form_credential(signed_in, V2C)
    with db.connect(load_settings().db_path) as c:
        store.change_logins(c, environment(), "test", lambda doc, saved: (
            {**doc, "logins": [{"name": "empty", "user": "reader"}]}, {}))
    form = signed_in.get("/settings/devices").text.split('id="add-device"')[1].split("</form>")[0]
    # no login is picked at first, so no box is there to post
    assert form.count("disabled></label>") == 4
    data = {**DEVICE, "login": "empty", "model": "not a model", "password": "typedCANARY"}
    r = signed_in.post("/settings/devices/add", headers=SAME, data=data)
    assert r.status_code == 409 and engine.seen == [] and "typedCANARY" not in r.text
    assert "empty has no saved password. Enter one" in r.text
    assert re.search(r'name="password"[^>]*spellcheck="false"></label>', r.text)
    # the login got a password after the page opened: the form asks for none
    _a_login(signed_in)
    r = signed_in.post("/settings/devices/add", headers=SAME,
                       data={**data, "login": "backup", "model": "ios"})
    assert r.status_code == 409 and "backup has a saved password now" in r.text
    assert "patchbay uses the saved password of backup. There is nothing to enter." in r.text
    assert "config backup password again" not in r.text
    assert engine.seen == [] and "typedCANARY" not in r.text and LOGIN_PW not in r.text


def test_a_device_is_added_with_a_new_login_in_one_change(engine, signed_in, caplog):
    form_credential(signed_in, V2C)
    data = {**DEVICE, "login": login_view.NEW, "model": "ios", "login_name": "core",
            "login_user": "reader"}
    r = signed_in.post("/settings/devices/add", data=data, headers=SAME)
    assert r.status_code == 409 and "enter the new login" in r.text and engine.seen == []
    assert 'value="core"' in r.text and 'value="reader"' in r.text
    assert "devices" not in stored().doc and not stored().doc.get("logins")
    # a new login without a name is refused, never skipped
    r = signed_in.post("/settings/devices/add", headers=SAME,
                       data={**data, "login_name": "", "password": LOGIN_PW})
    assert r.status_code == 409 and engine.seen == [] and LOGIN_PW not in r.text
    # the engine refuses the device: no login either
    engine.refuse = (400, "Could not connect")
    r = signed_in.post("/settings/devices/add", data={**data, "password": LOGIN_PW}, headers=SAME)
    assert r.status_code == 502 and not stored().doc.get("logins") and not stored().login_secrets
    engine.refuse = None
    r = signed_in.post("/settings/devices/add", data={**data, "password": LOGIN_PW}, headers=SAME)
    assert r.status_code == 200 and "signs in to it with the login core next" in r.text
    doc = stored()
    assert doc.doc["logins"] == [{"name": "core", "user": "reader"}]
    assert doc.doc["device_logins"] == [{"device": DEVICE["name"], "login": "core",
                                         "model": "ios"}]
    assert store.open_login_all(store.Vault(environment()), "core", doc.login_secrets["core"][0]
                                )[:2] == ([[DEVICE["name"], DEVICE["address"]]], LOGIN_PW)
    for text in (r.text, caplog.text, signed_in.get("/settings/devices").text):
        assert LOGIN_PW not in text


def test_a_device_with_a_model_that_isnt_one_never_reaches_the_engine(engine, signed_in):
    form_credential(signed_in, V2C)
    _a_login(signed_in)
    r = signed_in.post("/settings/devices/add", data={**DEVICE, "login": "backup",
                                                      "model": "not a model",
                                                      "password": LOGIN_PW}, headers=SAME)
    assert r.status_code == 409 and "Oxidized model" in r.text and engine.seen == []
    assert LOGIN_PW not in r.text


def test_a_signed_out_add_with_a_login_writes_nothing(engine, signed_in, caplog):
    form_credential(signed_in, V2C)
    _a_login(signed_in)
    before = stored().doc
    signed_in.cookies.clear()
    r = signed_in.post("/settings/devices/add", data={**DEVICE, "login": "backup",
                                                      "model": "ios", "password": LOGIN_PW},
                       headers=SAME)
    assert r.status_code in (303, 401, 403) and engine.seen == []
    assert stored().doc == before
    assert LOGIN_PW not in r.text and LOGIN_PW not in caplog.text


def test_a_busy_database_after_the_engine_took_the_device_says_so(engine, signed_in, clean_env,
                                                                  caplog):
    form_credential(signed_in, V2C)
    _a_login(signed_in)

    def busy(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    clean_env.setattr(store, "change_devices_logins", busy)
    r = signed_in.post("/settings/devices/add", data={**DEVICE, "login": "backup",
                                                      "model": "ios"},
                       headers=SAME)
    assert r.status_code == 409 and DEVICE["name"] in engine.devices
    page = " ".join(r.text.split())
    assert "Device added to the engine only" in page and "after the next poll" in page
    assert '<a href="/settings/devices">Open Devices</a>' in page
    assert "devices" not in stored().doc
    assert LOGIN_PW not in r.text and LOGIN_PW not in caplog.text


def test_a_restored_device_reads_added_not_missing_until_a_poll_lists_it(
        engine, signed_in, clean_env):
    """#694: the restore step's add comes after the poll read the engine's
    list."""
    ENGINE[:] = [engine]
    clean_env.setattr(poll, "_pin", lambda *a, **k: None)
    _added(engine, signed_in)
    engine.devices.clear()
    with db.connect(load_settings().db_path) as c:
        c.execute("DELETE FROM app_state WHERE key = ?", (devices.BUSY_KEY,))
    run_poll()
    page = signed_in.get("/settings/devices").text
    assert "not there" not in page and "added" in page
    # nor does the Overview call the engine empty
    with db.connect(load_settings().db_path) as c:
        items, _ = attention.attention_items(c, load_settings())
    assert not [i for i in items if i["rule"] == "engine-empty"]


def test_an_engine_that_lost_its_devices_is_an_item_until_it_lists_them(
        engine, signed_in, clean_env):
    ENGINE[:] = [engine]
    clean_env.setattr(poll, "_pin", lambda *a, **k: None)
    _added(engine, signed_in)
    engine.devices.clear()
    engine.refuse = (400, "no")             # so it can't be added again
    with db.connect(load_settings().db_path) as c:
        c.execute("DELETE FROM app_state WHERE key = ?", (devices.BUSY_KEY,))
    run_poll()
    with db.connect(load_settings().db_path) as c:
        items, checked = attention.attention_items(c, load_settings())
    [item] = [i for i in items if i["rule"] == "engine-empty"]
    assert item["text"] == ("the monitoring engine has no devices, but Settings lists "
                            "1 device for it")
    assert "no engine lost its devices" in checked
