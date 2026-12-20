"""Adopting devices from an existing install (#359, ADR-0007): from the
monitoring engine, managed or a LibreNMS that you run yourself. A
hand-written router.db is never adopted from (#470): test_config_backup.py
has the switch to patchbay's files. Every name, address, and secret is
invented; the secrets are canaries that no page, history line, export, or
log may hold.
The engines are recording fakes: nothing here reaches a network."""

import json
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from patchbay import (adopt, auth, db, limits, managed, review,
                      settings_store as store, upgrade_notes)
from patchbay.config import environment, load_settings

SAME = {"Origin": "http://testserver"}
TOKEN = "7|FAKEadoptTOKENcanary0123456789"
LINK = {"format": 1, "role": "monitor", "engine": "librenms", "address": "http://monitor:8000",
        "account": "patchbay", "token_id": 7, "token": TOKEN, "created": "2026-12-13T04:53:12Z"}
COMMUNITY = "c0mmunityADOPTcanary"
OTHER = "0therCOMMUNITYcanary"
AUTH_PW = "authADOPTcanary"
PRIV_PW = "privADOPTcanary"
SECRETS = (COMMUNITY, OTHER, AUTH_PW, PRIV_PW, TOKEN.split("|")[1])


def row(name, address=None, **more):
    """A device as the engine's API lists it to an admin token: with secrets."""
    out = {"device_id": abs(hash(name)) % 10000, "hostname": name, "sysName": name.split(".")[0],
           "os": "ios", "status": 1, "snmpver": "v2c", "community": COMMUNITY,
           "overwrite_ip": address, "ip": address or ""}
    return {**out, **more}


V3 = {"snmpver": "v3", "community": "", "authlevel": "authPriv", "authname": "monitor",
      "authalgo": "SHA", "authpass": AUTH_PW, "cryptoalgo": "AES", "cryptopass": PRIV_PW}


class Engine:
    """The monitoring engine's API: a device list, and nothing else."""

    def __init__(self):
        self.seen: list[httpx.Request] = []
        self.rows: list[dict] = []
        self.hide_secrets = False

    def __call__(self, request):
        self.seen.append(request)
        assert request.headers["X-Auth-Token"] == TOKEN
        if request.method == "GET" and request.url.path == "/api/v0/devices":
            rows = self.rows
            if self.hide_secrets:
                rows = [{k: v for k, v in r.items()
                         if k not in ("community", "authpass", "cryptopass", "authalgo",
                                      "cryptoalgo")} for r in rows]
            return httpx.Response(200, json={"status": "ok", "devices": rows})
        return httpx.Response(405)

    def store(self):
        """What the poll stores: the same list, its secrets stripped."""
        with db.connect(load_settings().db_path) as c:
            db.init(c)
            db.save_raw(c, source="librenms", endpoint="devices", payload=self.rows)
            c.commit()


@pytest.fixture()
def engine(tmp_path, clean_env, monkeypatch):
    d = tmp_path / "link"
    d.mkdir()
    (d / managed.MONITOR_FILE).write_text(json.dumps(LINK))
    clean_env.setattr(managed, "LINK_DIR", str(d))
    clean_env.setattr(managed, "CONFIG_BACKUP_DIR", str(tmp_path / "no-config-backup"))
    fake = Engine()
    monkeypatch.setattr(limits, "page_client", lambda settings, name, timeout, **k: httpx.Client(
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


def everything():
    path = load_settings().db_path
    with db.connect(path) as c:
        c.commit()
        rows = [tuple(r) for t in ("settings", "settings_history", "app_state", "raw_payloads")
                for r in c.execute(f"SELECT * FROM {t}")]
    return json.dumps(rows, default=str) + store.to_toml(stored().doc)


def assert_no_secret(*texts):
    for text in texts:
        for s in SECRETS:
            assert s not in text, s


def change(edit, entered=None):
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        return store.change_devices(c, environment(), "test", edit, entered)


def post(client, path, data):
    return client.post(path, data=data, headers=SAME)


def review_engine(client, picks):
    return post(client, "/settings/devices/adopt/engine", {"pick": picks})


def plan_of(page):
    return page.split('name="plan" value="')[1].split('"')[0]


# --- matching ------------------------------------------------------------------------

@pytest.mark.parametrize("a, b, same", [
    ("sw1", "SW1.example.net", True), ("sw1.example.net.", "sw1.EXAMPLE.net", True),
    ("sw1.a.example.net", "sw1.b.example.net", False), ("sw1", "sw10", False),
    ("192.0.2.1", "192.0.2.1", True), ("192", "192.0.2.1", False), ("", "", False)])
def test_a_name_matches_with_or_without_its_domain(a, b, same):
    assert adopt.same_name(a, b) is same


def test_a_device_patchbay_has_is_matched_by_name_or_address():
    doc = {"devices": [{"name": "sw1", "address": "192.0.2.10"},
                       {"name": "core.example.net", "address": "2001:db8::1"}]}
    rows = [row("SW1.example.net", "192.0.2.99"), row("renamed", "2001:db8::1"),
            row("sw3.example.net", "192.0.2.13")]
    plan = adopt.engine_plan(rows, doc)
    assert [d["name"] for d in plan.devices] == ["sw3.example.net"]
    assert plan.matched == ["renamed", "SW1.example.net"]      # in name order


def test_devices_that_share_a_credential_share_one_group():
    rows = [row("sw1", "192.0.2.1"), row("sw2", "192.0.2.2"),
            row("sw3", "192.0.2.3", community=OTHER), row("core", "192.0.2.4", **V3)]
    plan = adopt.engine_plan(rows, {})
    assert [g.devices for g in plan.groups] == [["core"], ["sw1", "sw2"], ["sw3"]]
    assert plan.groups[0].shape == {"version": "v3", "user": "monitor", "level": "authPriv",
                                    "auth_protocol": "SHA", "privacy_protocol": "AES"}
    assert all(g.needs() == () for g in plan.groups)
    assert_no_secret(repr(plan), plan.id())


def test_what_cant_be_adopted_says_why():
    rows = [row("ping1", "192.0.2.1", snmp_disable=1), row("old1", "192.0.2.2", snmpver="v1"),
            row("nowhere", None), row("twin", "192.0.2.4"), row("twin2", "192.0.2.4"),
            row("bad name!", "192.0.2.5")]
    plan = adopt.engine_plan(rows, {})
    assert [d["name"] for d in plan.devices] == ["twin"]
    assert set(plan.skipped) == {"ping1", "old1", "nowhere", "twin2", "bad name!"}
    assert "ping" in plan.skipped["ping1"] and "v1" in plan.skipped["old1"]
    assert "no address" in plan.skipped["nowhere"] and "twin" in plan.skipped["twin2"]


def test_the_stored_list_has_no_secret_so_each_group_asks_for_one():
    stripped = db._scrub_payload([row("sw1", "192.0.2.1"), row("core", "192.0.2.4", **V3)])
    plan = adopt.engine_plan(stripped, {})
    assert plan.groups[1].needs() == ("community",)
    assert plan.groups[0].needs() == ("auth_protocol", "privacy_protocol", "auth_password",
                                      "privacy_password")


# --- from the managed monitoring engine -------------------------------------------------

def test_settings_lists_what_the_engine_has_and_patchbay_doesnt(engine, signed_in):
    engine.rows = [row("sw1.example.net", "192.0.2.10"), row("sw2.example.net", "192.0.2.11")]
    engine.store()
    change(lambda doc: {**doc, "snmp_credentials": [{"name": "s", "version": "v2c"}],
                        "devices": [{"name": "sw2", "address": "192.0.2.11", "snmp": "s"}]},
           {"s": {"community": OTHER}})
    page = signed_in.get("/settings/devices").text
    assert 'action="/settings/devices/adopt/engine"' in page
    assert 'value="sw1.example.net"' in page and 'value="sw2.example.net"' not in page
    assert " ".join(page.split()).count("1 more is on patchbay's list already") == 1
    assert engine.seen == []        # a page reads the stored poll, and sends nothing
    assert_no_secret(page)


def test_the_review_changes_nothing_and_shows_no_secret(engine, signed_in, caplog):
    caplog.set_level(logging.DEBUG)
    engine.rows = [row("sw1", "192.0.2.10"), row("sw2", "192.0.2.11"),
                   row("core", "192.0.2.4", **V3)]
    before = everything()
    r = review_engine(signed_in, ["sw1", "sw2", "core"])
    assert r.status_code == 200, r.text
    assert 'name="name.0" required' in r.text and 'value="adopted v2c"' in r.text
    assert 'value="adopted monitor"' in r.text
    assert "gave patchbay this credential" in r.text
    assert 'name="community.0"' not in r.text
    assert [x.method for x in engine.seen] == ["GET"]
    assert everything() == before
    assert_no_secret(r.text, caplog.text)


def test_confirming_saves_the_devices_and_the_engines_credentials(engine, signed_in, caplog):
    caplog.set_level(logging.DEBUG)
    engine.rows = [row("sw1", "192.0.2.10"), row("sw2", "192.0.2.11"),
                   row("core", "192.0.2.4", **V3)]
    page = review_engine(signed_in, ["sw1", "sw2", "core"]).text
    r = post(signed_in, "/settings/devices/adopt/engine", {
        "pick": ["sw1", "sw2", "core"], "plan": plan_of(page), "confirmed": "yes",
        "name.0": "core v3", "name.1": "switches"})
    assert r.status_code == 200, r.text
    assert "Added 3 devices" in r.text and "nothing changed there" in r.text
    s = stored()
    assert s.doc["devices"] == [
        {"name": "core", "address": "192.0.2.4", "snmp": "core v3"},
        {"name": "sw1", "address": "192.0.2.10", "snmp": "switches"},
        {"name": "sw2", "address": "192.0.2.11", "snmp": "switches"}]
    from patchbay.vault import Vault
    assert store.snmp_secret(Vault(environment()), s, "switches") == {"community": COMMUNITY}
    assert store.snmp_secret(Vault(environment()), s, "core v3") == {
        "auth_password": AUTH_PW, "privacy_password": PRIV_PW}
    assert {x.method for x in engine.seen} == {"GET"}     # nothing written to the engine
    assert_no_secret(r.text, caplog.text, everything(), signed_in.get("/settings/devices").text)


def test_where_the_engine_gives_no_secret_the_review_asks_once(engine, signed_in):
    engine.hide_secrets = True
    engine.rows = [row("sw1", "192.0.2.10"), row("sw2", "192.0.2.11")]
    page = review_engine(signed_in, ["sw1", "sw2"]).text
    assert page.count('name="community.0"') == 1 and "didn't give patchbay" in page
    data = {"pick": ["sw1", "sw2"], "plan": plan_of(page), "confirmed": "yes",
            "name.0": "switches"}
    r = post(signed_in, "/settings/devices/adopt/engine", data)
    assert r.status_code == 400 and "community is empty" in r.text
    assert "devices" not in stored().doc
    r = post(signed_in, "/settings/devices/adopt/engine", {**data, "community.0": COMMUNITY})
    assert r.status_code == 200, r.text
    assert [d["snmp"] for d in stored().doc["devices"]] == ["switches", "switches"]
    assert_no_secret(r.text)


def test_a_v3_credential_without_protocols_asks_for_them(engine, signed_in):
    engine.hide_secrets = True
    engine.rows = [row("core", "192.0.2.4", **V3)]
    page = review_engine(signed_in, ["core"]).text
    r = post(signed_in, "/settings/devices/adopt/engine", {
        "pick": ["core"], "plan": plan_of(page), "confirmed": "yes", "name.0": "core",
        "auth_protocol.0": "SHA-256", "privacy_protocol.0": "AES-256",
        "auth_password.0": AUTH_PW, "privacy_password.0": PRIV_PW})
    assert r.status_code == 200, r.text
    assert stored().doc["snmp_credentials"] == [
        {"name": "core", "version": "v3", "user": "monitor", "level": "authPriv",
         "auth_protocol": "SHA-256", "privacy_protocol": "AES-256"}]


def test_a_credential_that_patchbay_has_is_used_by_name(engine, signed_in):
    change(lambda doc: {**doc, "snmp_credentials": [{"name": "switches", "version": "v2c"}]},
           {"switches": {"community": COMMUNITY}})
    engine.rows = [row("sw1", "192.0.2.10"), row("sw3", "192.0.2.13", community=OTHER)]
    page = review_engine(signed_in, ["sw1", "sw3"]).text
    assert 'name="name.0" required maxlength="64" spellcheck="false" value="switches"' in page
    # the other community can't go under the name of one that differs
    data = {"pick": ["sw1", "sw3"], "plan": plan_of(page), "confirmed": "yes",
            "name.0": "switches", "name.1": "switches"}
    r = post(signed_in, "/settings/devices/adopt/engine", data)
    assert r.status_code == 400 and "another credential above" in r.text
    r = post(signed_in, "/settings/devices/adopt/engine", {**data, "name.1": "lab"})
    assert r.status_code == 200, r.text
    s = stored()
    assert [e["name"] for e in s.doc["snmp_credentials"]] == ["switches", "lab"]
    assert {d["name"]: d["snmp"] for d in s.doc["devices"]} == {"sw1": "switches", "sw3": "lab"}


def test_a_credential_whose_secret_differs_from_the_engines_is_refused(engine, signed_in):
    change(lambda doc: {**doc, "snmp_credentials": [{"name": "switches", "version": "v2c"}]},
           {"switches": {"community": OTHER}})
    engine.rows = [row("sw1", "192.0.2.10")]
    page = review_engine(signed_in, ["sw1"]).text
    r = post(signed_in, "/settings/devices/adopt/engine", {
        "pick": ["sw1"], "plan": plan_of(page), "confirmed": "yes", "name.0": "switches"})
    assert r.status_code == 400 and "isn&#39;t the one that switches has" in r.text
    assert "devices" not in stored().doc
    assert_no_secret(r.text)


def test_a_review_that_went_stale_saves_nothing(engine, signed_in):
    engine.rows = [row("sw1", "192.0.2.10")]
    page = review_engine(signed_in, ["sw1"]).text
    engine.rows = [row("sw1", "192.0.2.99")]
    r = post(signed_in, "/settings/devices/adopt/engine", {
        "pick": ["sw1"], "plan": plan_of(page), "confirmed": "yes", "name.0": "adopted v2c"})
    assert r.status_code == 409 and "changed since you opened the review" in r.text
    assert "devices" not in stored().doc


def test_adopting_twice_creates_no_duplicate(engine, signed_in):
    engine.rows = [row("sw1", "192.0.2.10")]
    page = review_engine(signed_in, ["sw1"]).text
    data = {"pick": ["sw1"], "plan": plan_of(page), "confirmed": "yes", "name.0": "adopted v2c"}
    assert post(signed_in, "/settings/devices/adopt/engine", data).status_code == 200
    r = post(signed_in, "/settings/devices/adopt/engine", data)
    assert r.status_code == 409
    assert len(stored().doc["devices"]) == 1
    assert "On patchbay's list already, so left as they are: sw1" in \
        review_engine(signed_in, ["sw1"]).text


def test_an_engine_that_doesnt_answer_saves_nothing(engine, signed_in, monkeypatch):
    def down(request):
        raise httpx.ConnectError("refused")
    monkeypatch.setattr(limits, "page_client", lambda *a, **k: httpx.Client(
        transport=httpx.MockTransport(down)))
    r = review_engine(signed_in, ["sw1"])
    assert r.status_code == 502 and "didn&#39;t answer: ConnectError" in r.text


def test_from_a_librenms_you_run_adoption_only_reads(engine, signed_in, clean_env):
    (engine.link / managed.MONITOR_FILE).unlink()
    clean_env.setenv("LIBRENMS_URL", "http://monitor:8000")
    clean_env.setenv("LIBRENMS_TOKEN", TOKEN)
    engine.rows = [row("sw1", "192.0.2.10")]
    engine.store()
    page = signed_in.get("/settings/devices").text
    assert "Your LibreNMS has 1 device" in page and "nothing changes there" in page
    review = review_engine(signed_in, ["sw1"]).text
    assert "only reads your LibreNMS" in review
    r = post(signed_in, "/settings/devices/adopt/engine", {
        "pick": ["sw1"], "plan": plan_of(review), "confirmed": "yes", "name.0": "s"})
    assert r.status_code == 200 and "only read your LibreNMS" in r.text
    assert stored().doc["devices"] == [{"name": "sw1", "address": "192.0.2.10", "snmp": "s"}]
    assert {(x.method, x.url.path) for x in engine.seen} == {("GET", "/api/v0/devices")}


def test_adoption_takes_a_signed_in_session_from_this_site(engine, signed_in, clean_env):
    r = signed_in.post("/settings/devices/adopt/engine", data={"pick": "sw1"},
                       headers={"Origin": "http://elsewhere.example.net"})
    assert r.status_code == 403
    signed_in.cookies.clear()
    r = post(signed_in, "/settings/devices/adopt/engine", {"pick": "sw1"})
    assert r.status_code in (303, 401, 403)
    assert engine.seen == []


def test_with_sign_in_off_nothing_is_adopted(engine, clean_env):
    from patchbay import web
    engine.rows = [row("sw1", "192.0.2.10")]
    engine.store()
    with TestClient(web.app, follow_redirects=False) as c:
        r = c.post("/settings/devices/adopt/engine", data={"pick": "sw1"}, headers=SAME)
        assert r.status_code == 403
        page = c.get("/settings/devices").text
    assert "takes a signed-in session" in page
    assert "Review the adoption" not in page


# --- Ops -----------------------------------------------------------------------------------

def test_the_ops_note_applies_only_where_there_is_something_to_adopt(engine, clean_env):
    note = next(n for n in upgrade_notes.load() if n["id"] == "adopt-devices")
    assert note["release"] == "0.38.0" and note["applies"] == "adoptable"
    check = upgrade_notes.CHECKS["adoptable"]
    settings = load_settings()
    with db.connect(settings.db_path) as c:
        db.init(c)
        assert check(c, settings) is False
    engine.rows = [row("sw1", "192.0.2.10")]
    engine.store()
    with db.connect(settings.db_path) as c:
        db.init(c)
        assert check(c, settings) is True
        review.add(c, "upgrade-note:adopt-devices", "decide", note["title"], note["body"],
                   release="0.38.0", applies="adoptable")
        item = review.active(c, settings, upgrade_notes.CHECKS)[-1]
        assert item["key"] == "upgrade-note:adopt-devices"
        assert review.dismiss(c, item["id"])        # final: never added again
        assert not review.add(c, "upgrade-note:adopt-devices", "decide", "t", "b")
        assert not any(i["key"] == "upgrade-note:adopt-devices"
                       for i in review.active(c, settings, upgrade_notes.CHECKS))
    assert engine.seen == []


@pytest.mark.parametrize("path", ["/settings/devices/adopt/engine", "/settings/logins"])
def test_an_oversized_form_is_refused_before_it_is_read(signed_in, path):
    from patchbay import web
    # by its declared length: the body isn't read at all
    r = signed_in.post(path, content=b"", headers={**SAME, "Content-Length": "2000000",
                                                    "Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 413
    # a chunked body, which declares nothing, stops at the cap

    def chunks():
        for _ in range(100):
            yield b"a=" + b"x" * 100_000 + b"&"

    r = signed_in.post(path, content=chunks(), headers={
        **SAME, "Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 413
    assert web.FORM_MAX == 1_000_000


def test_a_chunked_body_is_not_pulled_past_the_cap():
    import asyncio
    from fastapi import HTTPException
    from patchbay import web
    pulled = []

    class Request:
        headers = {}

        async def stream(self):
            for _ in range(1000):
                pulled.append(1)
                yield b"x" * 100_000

    with pytest.raises(HTTPException) as e:
        asyncio.run(web._bounded_body(Request()))
    assert e.value.status_code == 413 and len(pulled) <= 11


def test_adopt_is_its_own_card_only_while_there_is_something_to_adopt(engine, signed_in):
    engine.rows = [row("sw1.example.net", "192.0.2.10")]
    engine.store()
    page = signed_in.get("/settings/devices").text
    assert '<section class="set adopt" id="adopt"' in page and '<h3 id="h-adopt">Adopt devices</h3>' in page
    # after the Devices card, never inside it
    assert page.index('id="neighbors"') < page.index('id="devices"') < page.index('id="adopt"')
    assert "</section>" in page.split('id="adopt"')[0].rsplit('id="devices"', 1)[1]
    change(lambda doc: {**doc, "snmp_credentials": [{"name": "s", "version": "v2c"}],
                        "devices": [{"name": "sw1.example.net", "address": "192.0.2.10", "snmp": "s"}]},
           {"s": {"community": OTHER}})
    page = signed_in.get("/settings/devices").text
    assert '<section class="set adopt"' not in page and '<h3 id="h-adopt">' not in page


def test_devices_and_credentials_add_from_a_pill(engine, signed_in):
    engine.rows = []
    engine.store()
    snmp = signed_in.get("/settings/snmp").text
    assert '<details class="adder" id="add-snmp"> <summary class="go">Add an SNMP credential</summary>' in " ".join(snmp.split())
    assert 'class="devform snmpform edbox"' in snmp and 'action="/settings/devices/credential"' in snmp
    change(lambda doc: {**doc, "snmp_credentials": [{"name": "s", "version": "v2c"}]},
           {"s": {"community": OTHER}})
    devices = signed_in.get("/settings/devices").text
    assert '<details class="adder" id="add-device"> <summary class="go">Add a device</summary>' in " ".join(devices.split())
    assert 'action="/settings/devices/add"' in devices


def test_a_device_paused_in_the_engine_is_adopted_paused(engine, signed_in):
    """#552: its polling stays off, and nothing is sent to the engine."""
    engine.rows = [row("sw1", "192.0.2.10", disabled=1), row("sw2", "192.0.2.11", disabled=0)]
    page = review_engine(signed_in, ["sw1", "sw2"]).text
    r = post(signed_in, "/settings/devices/adopt/engine", {
        "pick": ["sw1", "sw2"], "plan": plan_of(page), "confirmed": "yes",
        "name.0": "switches"})
    assert r.status_code == 200, r.text
    assert stored().doc["devices"] == [
        {"name": "sw1", "address": "192.0.2.10", "snmp": "switches", "polling": "paused"},
        {"name": "sw2", "address": "192.0.2.11", "snmp": "switches"}]
    assert {x.method for x in engine.seen} == {"GET"}
