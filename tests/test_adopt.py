"""Adopting devices from an existing install (#359, ADR-0007): from the
monitoring engine (managed, or a LibreNMS that you run yourself) and from a
hand-written router.db. Every name, address, and secret is invented; the
secrets are canaries that no page, history line, export, or log may hold.
The engines are recording fakes: nothing here reaches a network."""

import json
import logging
import os
import stat
import types

import httpx
import pytest
from fastapi.testclient import TestClient

from patchbay import (adopt, auth, config_backup as cb, db, limits, managed, review,
                      settings_store as store, upgrade_notes)
from patchbay.config import environment, load_settings

SAME = {"Origin": "http://testserver"}
TOKEN = "7|FAKEadoptTOKENcanary0123456789"
LINK = {"format": 1, "role": "monitor", "engine": "librenms", "address": "http://monitor:8000",
        "account": "patchbay", "token_id": 7, "token": TOKEN, "created": "2026-12-13T04:53:12Z"}
BACKUP_LINK = {"format": 1, "role": "config-backup", "engine": "oxidized",
               "address": "http://config-backup:8888", "created": "2026-12-13T00:00:00Z"}
COMMUNITY = "c0mmunityADOPTcanary"
OTHER = "0therCOMMUNITYcanary"
AUTH_PW = "authADOPTcanary"
PRIV_PW = "privADOPTcanary"
LOGIN_PW = "l0gin ADOPT:canary#"
FILE_PW = "fileADOPTpasswordCANARY"
SECRETS = (COMMUNITY, OTHER, AUTH_PW, PRIV_PW, LOGIN_PW, FILE_PW, TOKEN.split("|")[1])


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


# --- from a hand-written router.db --------------------------------------------------------

# docs/deployment.md's config, as an install from before #356 has it
HAND_CONFIG = f"""---
username: backup-user
password: {FILE_PW}
model: junos                # default; router.db overrides per device
interval: 3600
rest: 0.0.0.0:8888          # patchbay reads config history over this API
input:
  default: ssh
output:
  default: git
  git:
    user: oxidized
    email: oxidized@example.net
    repo: "/home/oxidized/.config/oxidized/repo/configs.git"
source:
  default: csv
  csv:
    file: "/home/oxidized/.config/oxidized/router.db"
    delimiter: !!str ":"
    map:
      name: 0
      ip: 1
      model: 2
"""
HAND_LIST = """# my switches
core-switch:192.0.2.2:powerconnect
edge-switch:192.0.2.3:ios

edge2.example.net:192.0.2.4:procurve
"""


@pytest.fixture()
def backup(tmp_path, clean_env):
    link, configs = tmp_path / "link-config-backup", tmp_path / "configs"
    link.mkdir()
    configs.mkdir()
    (link / "config-backup.json").write_text(json.dumps(BACKUP_LINK))
    clean_env.setattr(managed, "CONFIG_BACKUP_DIR", str(link))
    clean_env.setattr(managed, "LINK_DIR", str(tmp_path / "no-link"))
    clean_env.setattr(cb, "CONFIGS_DIR", str(configs))
    (configs / "config").write_text(HAND_CONFIG)
    (configs / "router.db").write_text(HAND_LIST)
    os.chmod(configs / "router.db", 0o644)
    return types.SimpleNamespace(configs=configs)


def test_the_documented_config_gives_the_format_and_the_user_but_no_password():
    fields = adopt.config_fields(HAND_CONFIG)
    assert fields["source.csv.delimiter"] == ("text", ":")
    assert fields["username"] == ("plain", "backup-user")
    assert fields["model"] == ("plain", "junos")
    assert "password" not in fields and FILE_PW not in json.dumps(fields)
    fmt = adopt.list_format(HAND_CONFIG.encode())
    assert fmt.problem is None and fmt.columns == {"name": 0, "ip": 1, "model": 2}
    assert adopt.list_rows(HAND_LIST.encode(), fmt) == [
        {"line": 2, "name": "core-switch", "ip": "192.0.2.2", "model": "powerconnect",
         "user": "backup-user"},
        {"line": 3, "name": "edge-switch", "ip": "192.0.2.3", "model": "ios",
         "user": "backup-user"},
        {"line": 5, "name": "edge2.example.net", "ip": "192.0.2.4", "model": "procurve",
         "user": "backup-user"}]


def test_a_list_with_its_own_columns_and_groups_gives_each_user():
    config = f"""source:
  default: csv
  csv:
    file: ~/.config/oxidized/router.db
    delimiter: !ruby/regexp /\\|/
    map:
      name: 0
      model: 1
      username: 2
      password: 3
      group: 4
groups:
  lab:
    username: lab-user
    password: {FILE_PW}
"""
    fmt = adopt.list_format(config.encode())
    assert fmt.problem is None
    rows = adopt.list_rows(f"sw1|ios|ops|{FILE_PW}|core\nsw2|ios|||lab\n".encode(), fmt)
    assert [(r["name"], r["user"]) for r in rows] == [("sw1", "ops"), ("sw2", "lab-user")]
    assert FILE_PW not in json.dumps(rows) + repr(fmt)
    plan = adopt.backup_plan({"config": config.encode(), "router.db":
                              f"sw1|ios|ops|{FILE_PW}|core\n".encode()}, {})
    assert plan.skipped == {"line 1 (sw1)": "router.db has no address for it: add it under "
                                            "Devices, then adopt it"}


def test_without_a_config_the_list_has_oxidizeds_default_format():
    fmt = adopt.list_format(None)
    assert adopt.list_rows(b"sw1:ios\n", fmt) == [
        {"line": 1, "name": "sw1", "ip": "", "model": "ios", "user": ""}]


@pytest.mark.parametrize("config, why", [
    ("source:\n  default: http\n", "http source"),
    ("source:\n  default: csv\n  csv:\n    gpg: true\n", "GPG"),
    ("source:\n  default: csv\n  csv:\n    file: /srv/devices.csv\n", "/srv/devices.csv"),
    ("source:\n  csv:\n    delimiter: !ruby/regexp /(a+)+$/\n", "one character"),
    ("source:\n  csv:\n    delimiter: !ruby/regexp /|/\n", "one character"),
    ("source:\n  csv:\n    delimiter: '::'\n", "one character"),
    (f"{cb.MARK}\n---\n", "config is patchbay's")])
def test_a_list_that_patchbay_cant_read_says_why(config, why):
    assert why in adopt.list_format(config.encode()).problem


@pytest.mark.parametrize("kind, text, sep", [
    ("regexp", ":", ":"), ("regexp", "\\|", "|"), ("regexp", "\\t", "\t"), ("text", "\t", "\t"),
    ("text", ",", ","), ("regexp", "|", None), ("regexp", ".", None), ("regexp", "\\d", None),
    ("regexp", "(a+)+$", None), ("text", "::", None), ("text", "", None),
    # Ruby splits at runs of whitespace for " " and nil
    ("text", " ", None), ("regexp", "\\ ", None), ("regexp", " ", None), ("text", "~", None),
    ("text", "\x0b", None), ("text", "\u00a0", None), ("text", "\u3000", None),
    adopt.NULL + (None,), adopt.REFUSED + (None,)])
def test_a_delimiter_is_one_character_and_never_a_pattern(kind, text, sep):
    assert adopt.delimiter(kind, text) == sep


LIST_HEAD = ("source:\n  default: csv\n  csv:\n    file: /home/oxidized/.config/oxidized/router.db\n")
MAP = "    map:\n      name: 0\n      model: 1\n      username: 2\n      password: 3\n"


@pytest.mark.parametrize("delim", ["' '", '" "', "~", "null", "", "# none", '"~"', '"\\u00a0"',
                                   "!ruby/regexp / /", "!ruby/regexp /\\ /", "!ruby/regexp '/ /x'",
                                   "!ruby/regexp /#/x", "!ruby/regexp /a/i"])
def test_a_delimiter_that_ruby_splits_at_whitespace_is_refused(delim):
    """Ruby's split(" ") and split(nil) (YAML's ~, or no value) split at runs
    of whitespace, tabs included: with ' ', `sw1 ios<tab>admin <password>`
    gave the password as the user name."""
    config = f"{LIST_HEAD}    delimiter: {delim}\n{MAP}".encode()
    assert adopt.list_format(config).problem
    plan = adopt.backup_plan({"config": config, "router.db": f"sw1 ios\tadmin {FILE_PW}\n".encode()},
                             {"devices": [{"name": "sw1", "address": "192.0.2.10"}]})
    assert plan.problem and not plan.rows and not plan.logins and FILE_PW not in repr(plan)


def test_a_setting_with_no_value_is_refused_not_read_as_its_default():
    for line in ("model:", "username: ~", "source:\n  csv:\n    map:\n      name: null"):
        assert "empty or null" in adopt.list_format(f"{line}\n".encode()).problem, line
    # nor a list, under its key or beside it
    for line in ("delimiter:\n      - ':'", "delimiter:\n    - ':'"):
        config = f"{LIST_HEAD}    {line}\n{MAP}".encode()
        assert adopt.list_format(config).problem, line
    assert adopt.list_format(f"{LIST_HEAD}    map:\n      - 0\n".encode()).problem
    # Oxidized fails on a null where a map belongs (groups.has_key? on nil),
    # and so on its source: `{}` is the empty one
    for line in ("groups:", "models:", "source:", "source:\n  csv:", "groups:\n  g1:"):
        assert "empty or null" in adopt.list_format(f"{line}\nusername: u\n".encode()).problem
    assert adopt.list_format(b"groups: {}\nmodels: {}\nusername: u\n").problem is None


@pytest.mark.parametrize("config", [
    # a quoted key with an escape: Psych reads it as name
    LIST_HEAD + "    map:\n      name: 3\n      \"n\\x61me\": 0\n      model: 1\n",
    LIST_HEAD + "    map: {name: 3, \"n\\x61me\": 0, model: 1}\n",
    # a Ruby symbol, which Oxidized reads as name too
    LIST_HEAD + "    map:\n      name: 3\n      :name: 0\n      model: 1\n",
    LIST_HEAD + "    map: {name: 3, :name: 0, model: 1}\n",
    ":username: u\nusername: v\n",
    # a leading zero: Psych reads 010 as octal
    LIST_HEAD + "    map:\n      name: 010\n      model: 1\n",
    # a tag, an anchor, or an alias in a flow map
    LIST_HEAD + "    map: {name: !!int 0, model: 1}\n",
    LIST_HEAD + "    map: {name: &n 0, model: 1}\n",
    "groups:\n  g1: {password: !!str 'pw, username: u'}\n",
    # a quote inside a plain scalar in a flow map
    LIST_HEAD + "    map: {name: 0, model: a'b}\n",
    "x: {a:'b}\npassword: '}pw\nusername: u'\n",
    # a flow collection over more than one line, anywhere
    "x: {a: b\n 'c, d: e}\npassword: '}pw\nusername: u'\n",
    "x:\n  - [a,\n  b]\nusername: u\n",
    "vars: {enable: e,\n  more: f}\nusername: u\n",
    "? [a,\n  b]\n: c\nusername: u\n",
    # a colon with no blank after it, which libyaml reads as part of the
    # key, and an explicit key: the password's column read as the user's
    LIST_HEAD + "    map: {name: 0, password: 2, username:2}\n",
    LIST_HEAD + "    map: {name: 0, password: 2, username :2}\n",
    LIST_HEAD + "    map: {name: 0, password: 2, username:\"2\"}\n",
    LIST_HEAD + "    map: {name: 0, password: 2, username: 2, ? username: 1}\n",
    # a comment after an anchor or a tag: no value, not `#`
    LIST_HEAD + "    delimiter: &a #\n" + MAP,
    LIST_HEAD + "    delimiter: !!str #\n" + MAP,
    # a tag that only looks like Psych's regexp: the text "/:/"
    LIST_HEAD + "    delimiter: !xruby/regexp /:/\n" + MAP,
    # a byte order mark: libyaml skips one at the start of any line
    "\ufeffusername: u\n",
    "groups:\n  g1:\n    username: a\n\ufeff  password: pw\nusername: u\n",
], ids=["escaped-key", "escaped-flow-key", "symbol-key", "symbol-flow-key", "symbol-root",
        "octal", "flow-tag", "flow-anchor", "flow-tagged-password", "flow-plain-quote",
        "flow-colon-quote", "flow-two-lines", "flow-in-list", "flow-secret-two-lines",
        "flow-complex-key", "flow-colon-no-blank", "flow-space-colon", "flow-colon-quote-value",
        "flow-explicit-key", "anchor-comment", "tag-comment", "not-regexp-tag", "bom",
        "bom-midline"])
def test_a_config_that_psych_reads_otherwise_is_refused(config):
    assert adopt.list_format(config.encode()).problem
    plan = adopt.backup_plan({"config": config.encode(), "router.db": f"sw1:ios:{FILE_PW}\n".encode()},
                             {"devices": [{"name": "sw1", "address": "192.0.2.10"}]})
    assert not plan.logins and FILE_PW not in repr(plan)


# every character but \n that str.splitlines() splits on: none ends a line
# of router.db for Oxidized (Ruby's each_line), so none may end one here, or
# a piece of a password cell would read as a device's name
SPLITLINES_ONLY = ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029", "\r"]


@pytest.mark.parametrize("brk", SPLITLINES_ONLY, ids=[hex(ord(b)) for b in SPLITLINES_ONLY])
def test_router_db_ends_lines_at_newline_alone(brk):
    fmt = adopt.list_format(HAND_CONFIG.encode())
    # a password cell with the break in it, followed by text that would read
    # as another device's line to a reader that split there
    data = f"sw1:192.0.2.2:ios:pw{brk}leak:192.0.2.9:ios\r\nsw2:192.0.2.3:ios\n".encode()
    rows = adopt.list_rows(data, fmt)
    assert [(r["line"], r["name"]) for r in rows] == [(1, "sw1"), (2, "sw2")]
    assert "leak" not in json.dumps(rows)
    # a comment line with the break in it is still one comment line
    assert not adopt.has_device_line(f"# a comment{brk}sw1:192.0.2.2:ios\n".encode())
    assert adopt.has_device_line(b"# a comment\r\nsw1:192.0.2.2:ios")


# libyaml, which reads the config for Oxidized, ends lines at these, and at
# no other character: the config's reader ends them where libyaml does
YAML_BREAKS = ["\r", "\x85", "\u2028", "\u2029"]
# characters that libyaml doesn't end a line at, and refuses in a config
NOT_YAML_BREAKS = ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x00", "\x7f", "\x9f"]


@pytest.mark.parametrize("brk", YAML_BREAKS + NOT_YAML_BREAKS,
                         ids=[hex(ord(b)) for b in YAML_BREAKS + NOT_YAML_BREAKS])
def test_no_piece_of_a_line_beside_a_password_reads_as_a_setting(brk):
    for text in (f"password: {FILE_PW}{brk}username: leak\nmodel: ios\n",
                 f"username: leak{brk}password: {FILE_PW}\nmodel: ios\n",
                 f"source:\n  csv:\n    password: {FILE_PW}{brk}    file: /leak\n"
                 "    delimiter: ':'\nmodel: ios\n",
                 f"enable: {FILE_PW}{brk}source:{brk}  default: leak\nmodel: ios\n"):
        fields = adopt.config_fields(text)
        assert fields.get("model") == ("plain", "ios") or fields[adopt.ROOT] == adopt.REFUSED
        assert "leak" not in json.dumps(fields) and FILE_PW not in json.dumps(fields)
        assert all(v == adopt.REFUSED or not adopt.UNSAFE.search(v[1]) for v in fields.values())
    # a line that ends at \r\n is one line, and so is a line beside it
    fields = adopt.config_fields(f"password: {FILE_PW}\r\nusername: u\r\nmodel: ios\r\n")
    assert fields == {"username": ("plain", "u"), "model": ("plain", "ios")}


@pytest.mark.parametrize("brk", YAML_BREAKS, ids=[hex(ord(b)) for b in YAML_BREAKS])
def test_the_config_ends_lines_where_libyaml_ends_them(brk):
    # no secret on the line: each piece is a line of its own, as for libyaml
    fields = adopt.config_fields(f"source:{brk}  csv:{brk}    file: /x{brk}model: ios\n")
    assert fields == {"source": adopt.MAPPING, "source.csv": adopt.MAPPING,
                      "source.csv.file": ("plain", "/x"), "model": ("plain", "ios")}
    # a value with the break in it, which a reader that ends lines at \n
    # alone would keep whole: a piece of it never reads as the value
    fields = adopt.config_fields(f"username: u1{brk}model: ios\n")
    assert fields == {"username": ("plain", "u1"), "model": ("plain", "ios")}


@pytest.mark.parametrize("text", [
    f'password: "{FILE_PW}\nusername: leak"\n',               # a quoted value goes on
    f"password: '{FILE_PW}\nusername: leak'\n",
    f'password: "{FILE_PW}\\"\nusername: leak"\n',            # an escaped quote
    f"password: '{FILE_PW}''\nusername: leak'\n",
    f"password: |\n  {FILE_PW}\n  username: leak\n",          # a block value
    f"password: >-\n  {FILE_PW}\n  username: leak\n",
    f"password: {FILE_PW}\n  username: leak\n",               # a plain one
    f"password:\n  \"{FILE_PW}\nusername: leak\"\n",          # under its key
    f'vars:\n  enable:\n    ios: "{FILE_PW}\nusername: leak"\n',   # under a secret's key
    f'- password: "{FILE_PW}\nusername: leak"\n',             # in a list
    f'groups:\n  g: {{password: "{FILE_PW}, username: leak"}}\n',  # a quoted comma
    f'groups:\n  g: {{password: [{FILE_PW},\nusername: leak]}}\n',  # a flow value goes on
    f'? password\n: "{FILE_PW}\nusername: leak"\n',           # a complex key
    f'password: !!str &p "{FILE_PW}\nusername: leak"\n',      # with a tag and an anchor
])
def test_a_password_over_more_than_one_line_never_reads_as_a_setting(text):
    fields = adopt.config_fields(text + "model: ios\n")
    # the next line reads, or the config is one that libyaml fails on
    assert fields.get("model") == ("plain", "ios") or fields[adopt.ROOT] == adopt.REFUSED
    assert "username" not in fields and "groups.g.username" not in fields
    assert "leak" not in json.dumps(fields) and FILE_PW not in json.dumps(fields)


@pytest.mark.parametrize("value", [
    '"a\\nb"', '"a\\x0cb"', '"a\\Lb"', '"a\\u2029b"', '"a\\N"',          # escapes
    "'a\n  b'", '"a\n  b"', "a\n  b", "|\n  a", ">\n  a",                  # several lines
    "x" * 1001,                                                           # too long
])
def test_a_setting_that_isnt_one_plain_line_is_refused_and_the_config_with_it(value):
    for path, text in (("username", "username: {}\n"),
                       ("source.csv.file", "source:\n  csv:\n    file: {}\n"),
                       ("output.git.repo", "output:\n  git:\n    repo: {}\n"),
                       ("groups.g.username", "groups:\n  g:\n    username: {}\n")):
        # a value's next lines are deeper than its key
        text = text.format(value.replace("\n", "\n" + "  " * path.count(".")))
        assert adopt.config_fields(text)[path] == adopt.REFUSED
        fmt = adopt.list_format(text.encode())
        assert "is on more than one line" in fmt.problem and fmt.repo is None
    # a setting that list_format doesn't read doesn't stop it
    fmt = adopt.list_format(f"interval: {value}\n".encode())
    assert fmt.problem is None and fmt.columns == adopt.DEFAULT_MAP


def test_a_flow_map_over_more_than_one_line_is_refused():
    text = "source:\n  csv:\n    map: {name: 0,\n      model: 1}\n"
    assert adopt.config_fields(text) == {"source": adopt.MAPPING, "source.csv": adopt.MAPPING,
                                         "source.csv.map": adopt.REFUSED,
                                         adopt.ROOT: adopt.REFUSED}
    assert "is on more than one line" in adopt.list_format(text.encode()).problem


def test_a_tab_delimiter_and_the_other_forms_of_a_value_still_read():
    text = ('username: &u bob  # the default\nmodel: "ios"\n'
            'source:\n  csv:\n    file: ~/.config/oxidized/router.db\n    delimiter: "\\t"\n'
            '    map:\n      "name": 0\n      model: 1 # a comment\n      password: 2\n')
    assert adopt.config_fields(text) == {
        "username": ("plain", "bob"), "model": ("text", "ios"), "source": adopt.MAPPING,
        "source.csv": adopt.MAPPING,
        "source.csv.file": ("plain", "~/.config/oxidized/router.db"),
        "source.csv.delimiter": ("text", "\t"), "source.csv.map": adopt.MAPPING,
        "source.csv.map.name": ("plain", "0"), "source.csv.map.model": ("plain", "1"),
        "source.csv.map.password": ("plain", "2")}
    fmt = adopt.list_format(text.encode())
    assert fmt.problem is None and fmt.split("a\tb") == ["a", "b"]
    assert fmt.columns == {"name": 0, "model": 1}


@pytest.mark.parametrize("config", [
    # a reader that missed the map would fall back to name in column 0:
    # here, the password's
    "source:\n  csv:\n    delimiter: ':'\n    map: {name: 1, model: 2, password: 0}   # c\n",
    "source:\n  csv: {delimiter: ':', map: {name: 1, model: 2, password: 0}}\n",
    "source: {csv: {delimiter: ':', map: {name: 1, model: 2, password: 0}}}\n",
    "source:\n  csv:\n    delimiter: ':'\n    map: [1, 2, 0]\n",
    "source:\n  csv:\n    delimiter: ':'\n    map: {name: 1, model: 2, password: 0} x\n",
    "source:\n  csv:\n    file: [~/.config/oxidized/router.db]\n",
    "groups: {g1: {username: u}}\n",
    "groups:\n  g1: {username: u, password: p}\n",
    "models:\n  ios: [u]\n",
    "output: {git: {repo: /x}}\n",
    "username: [u]\n",
], ids=["map-comment", "csv-flow", "source-flow", "map-list", "map-more", "file-list",
        "groups-flow", "group-flow", "model-list", "output-flow", "username-list"])
def test_a_flow_collection_where_adoption_reads_is_refused_not_parsed(config):
    """Oxidized writes these settings in block style, and so do its docs:
    a flow map or list (`{...}`, `[...]`) where adoption reads is refused,
    so that no reading of one can put the password's column in the name's."""
    fmt = adopt.list_format(config.encode())
    assert "can't read your config the way the engine does" in fmt.problem
    assert fmt.columns == {} and fmt.users == {}
    plan = adopt.backup_plan({"config": config.encode(),
                              "router.db": f"{FILE_PW}:sw1:ios\n".encode()}, {})
    assert plan.problem and not plan.rows and FILE_PW not in repr(plan)


def test_an_empty_flow_map_is_the_empty_map_that_it_was():
    config = (LIST_HEAD + "    delimiter: ':'\n" + MAP
              + "groups: {}\nmodels: { }  # none\nvars: {}\noutput:\n  git: {}\n")
    fmt = adopt.list_format(config.encode())
    assert fmt.problem is None and fmt.columns == {"name": 0, "model": 1, "username": 2}
    fields = adopt.config_fields(config)
    assert fields["groups"] == fields["models"] == fields["output.git"] == adopt.EMPTY
    # a csv source with nothing in it: the engine writes its defaults, and reads them
    fmt = adopt.list_format(b"source:\n  default: csv\n  csv: {}\n")
    assert fmt.problem is None and fmt.columns == adopt.DEFAULT_MAP


@pytest.mark.parametrize("config", [
    "source: {default: csv, csv: {map: {name: 1, model: 2}}}\n",       # a nested flow map
    '{"source": {"csv": {"map": {"name": 1}}}}\n',                      # a flow map for the root
    "source:\n  csv:\n    map: *m\n",                                   # an alias
    "source:\n  csv:\n    map: [1, 2]\n",                               # a list
    "source:\n  csv:\n    map: {name: 1} x\n",                          # more after the map
    "source:\n  csv:\n    <<: *base\n",                                 # a merge
    "source:\n  csv:\n    map: {<<: *m, name: 1}\n",
    "&a source:\n  default: csv\n",                                     # an anchored key
    "!!str source:\n  default: csv\n",                                  # a tagged key
    "? source\n: {default: csv}\n",                                     # a complex key
    "source:\n  ? csv\n  : x\n",
    f"username: u\rpassword: {FILE_PW}\rsource:\r  csv:\r    map: {{name: 1}}\r",  # \r alone
    f"model: ios  # password\u2028source:\n",                           # a break that hides
    "  source:\n    default: csv\nmodel: ios\n",                        # less indented than the first
    "source:\n  csv:\n    file: /a\nsource:\n  default: csv\n",         # a key set twice
    "username: a\nusername: b\n",
    "--- {source: x}\n",                                                # the document on its line
    "groups:\n  g: 'a\n    b'\n",                                       # a group's value, multi-line
])
def test_a_config_that_libyaml_reads_otherwise_is_refused(config):
    fmt = adopt.list_format(config.encode())
    assert fmt.problem and "can't read your config the way the engine does" in fmt.problem
    assert fmt.columns == {} and fmt.repo is None and FILE_PW not in fmt.problem


def test_names_of_groups_and_models_are_names_not_secret_keys():
    config = ("models:\n  keymile:\n    username: kuser\n    password: x1\n"
              "groups:\n  bypass:\n    username: buser\n"
              "  g2:\n    username: guser\n    password: x2\n")
    fields = adopt.config_fields(config)
    assert fields == {"models": adopt.MAPPING, "models.keymile": adopt.MAPPING,
                      "models.keymile.username": ("plain", "kuser"),
                      "groups": adopt.MAPPING, "groups.bypass": adopt.MAPPING,
                      "groups.bypass.username": ("plain", "buser"),
                      "groups.g2": adopt.MAPPING, "groups.g2.username": ("plain", "guser")}
    # a group's other settings are its own: one on several lines isn't read
    fmt = adopt.list_format(b"models:\n  ios:\n    vars: 'a\n      b'\n")
    assert fmt.problem is None


def test_the_first_document_alone_is_read_and_a_dotted_key_is_no_path():
    a = {"username": ("plain", "a")}
    assert adopt.config_fields("---\nusername: a\n---\nusername: b\n") == a
    assert adopt.config_fields("username: a\n...\nusername: b\n") == a
    assert adopt.config_fields("%YAML 1.1\n---\nusername: a\n") == a
    assert adopt.config_fields("%YAML 1.2 # c\n--- # c\nusername: a\n") == a
    # Oxidized reads no setting from a dotted key
    fmt = adopt.list_format(b"source.csv.map.name: 3\n")
    assert fmt.problem is None and fmt.columns == adopt.DEFAULT_MAP


def test_a_column_that_isnt_a_plain_number_is_none():
    for v in ("\u00b2", "-1", "1e3", "99999", " 1"):
        assert adopt._int(("text", v)) is None
    fmt = adopt.list_format("source:\n  csv:\n    map:\n      name: \u00b2\n".encode())
    assert "for name isn't a plain number" in fmt.problem


def test_a_quote_inside_a_plain_value_starts_nothing():
    # in a flow map, a quote inside a plain value refuses the map: libyaml
    # may read it otherwise
    assert adopt.config_fields("map: {note: it's, name: 1, model: 2}\n") == {
        "map": adopt.REFUSED}
    # and a quote inside a plain value never opens one that goes on
    fields = adopt.config_fields("note: it's here\nusername: u\n")
    assert fields == {"note": ("plain", "it's here"), "username": ("plain", "u")}


# a readable config whose router.db has the password in column 0: a reader
# that missed its map would read the default, name in column 0
PW_FIRST = (LIST_HEAD + "    delimiter: ':'\n"
            "    map:\n      password: 0\n      name: 1\n      model: 2\n")


def _refused_without_the_password(config):
    fmt = adopt.list_format(config.encode())
    assert fmt.problem and fmt.columns == {}
    plan = adopt.backup_plan({"config": config.encode(),
                              "router.db": f"{FILE_PW}:sw1:ios\n".encode()},
                             {"devices": [{"name": "sw1", "address": "192.0.2.10"}]})
    assert plan.problem and not plan.rows and not plan.logins and FILE_PW not in repr(plan)
    return fmt.problem


def test_the_config_with_the_password_first_reads():
    fmt = adopt.list_format(PW_FIRST.encode())
    assert fmt.problem is None and fmt.columns == {"name": 1, "model": 2}


@pytest.mark.parametrize("head", [
    "%TAG ! tag:yaml.org,2002:\n---\n",           # !str is then !!str's long form
    "%TAG !! tag:example.net,2000:\n---\n",
    "%FOO bar\n---\n",
    "%YAML 1.1\n%YAML 1.1\n---\n",
    "%YAML 1.1\n%TAG ! !x\n---\n",
    "%YAML 1.3\n---\n",
    "%YAML 2.0\n---\n",
    "%YAML 1.1\n",                                 # no --- after it
])
def test_a_directive_other_than_one_yaml_directive_is_refused(head):
    assert "can't read your config" in _refused_without_the_password(head + PW_FIRST)


@pytest.mark.parametrize("value", [
    "!!binary c3cx", "!foo sw", "! sw", "!!int 1", "!!float 1", "!!bool yes", "!!null",
    "!<tag:yaml.org,2002:str> sw", "!ruby/string sw", "!ruby/sym sw", "!!str:x sw",
    "!ruby/regexp /:/i",
])
def test_a_tag_other_than_str_or_regexp_is_refused(value):
    for config in (PW_FIRST + f"username: {value}\n", PW_FIRST + f"model: {value}\n",
                   PW_FIRST.replace("delimiter: ':'", f"delimiter: {value}"),
                   PW_FIRST.replace("name: 1", f"name: {value}"),
                   PW_FIRST + f"groups:\n  g1:\n    username: {value}\n"):
        _refused_without_the_password(config)


def test_the_tags_that_psych_reads_as_text_or_a_regexp_still_read():
    config = (PW_FIRST.replace("delimiter: ':'", "delimiter: !ruby/regexp /:/")
              + "username: !!str 123\nmodel: !str ios\n")
    fmt = adopt.list_format(config.encode())
    assert fmt.problem is None and fmt.users == {"": "123"} and fmt.model == "ios"


@pytest.mark.parametrize("line, why", [
    ("    delimiter: 1", "YAML reads as a number"),           # an Integer: no split on it
    ("    delimiter: 0", "YAML reads as a number"),
    ("      name: '1'", "for name isn't a plain number"),     # a String: no cell for it
    ('      name: "1"', "for name isn't a plain number"),
    ("      name: !!str 1", "for name isn't a plain number"),
    ("      model: '2'", "for model isn't a plain number"),
    ("      password: '0'", "for a field isn't a plain number"),
])
def test_a_setting_that_oxidized_fails_on_is_refused(line, why):
    key = line.split(":")[0]
    config = "".join(line + "\n" if ln.split(":")[0] == key else ln + "\n"
                     for ln in PW_FIRST.splitlines())
    assert why in _refused_without_the_password(config)


@pytest.mark.parametrize("config", [
    "", "\n  \n", "# only a comment\n", "---\n", "--- # c\n# c\n", "---\n...\n",
    f"---\n---\n{PW_FIRST}", f"...\n{PW_FIRST}", f"---\n...\n---\n{PW_FIRST}",
    f"%YAML 1.1\n---\n---\n{PW_FIRST}",
])
def test_an_empty_first_document_is_refused(config):
    """Oxidized reads the first document alone: an empty one is no config,
    and it stops (asetus writes its defaults, and raises NoConfig)."""
    assert "your config is empty" in _refused_without_the_password(config).lower()


def test_a_csv_source_without_its_file_or_delimiter_is_refused():
    for key in ("file", "delimiter"):
        config = "".join(ln + "\n" for ln in PW_FIRST.splitlines()
                         if not ln.strip().startswith(key + ":"))
        assert "doesn't name its file or its delimiter" in _refused_without_the_password(config)


@pytest.mark.parametrize("value, gpg", [
    ("no", False), ("NO", False), ("false", False), ("False", False), ("off", False),
    ("OFF", False),
    # anything else is true to Ruby, even a string that reads false
    ("yes", True), ("y", True), ("n", True), ("0", True), ("1", True), ("'false'", True),
    ('"no"', True), ("!!str false", True), ("true", True), ("on", True), ("x", True),
])
def test_gpg_is_true_unless_ruby_reads_it_as_false(value, gpg):
    config = PW_FIRST + f"    gpg: {value}\n"
    problem = adopt.list_format(config.encode()).problem
    assert ("GPG" in (problem or "")) is gpg and (gpg or problem is None)


@pytest.mark.parametrize("config", [
    # a quote that never ends: what follows it is its text to a reader that
    # goes on, and the map is missed
    "note: 'it\n" + PW_FIRST,
    'note: "it\n' + PW_FIRST,
    "note: [a,\n" + PW_FIRST,
    # a quote with a document's end inside it
    "note: 'a\n---\n'\n" + PW_FIRST,
    # more after a value that ends over more than one line
    "note: 'a\n  b' x\n" + PW_FIRST,
    # a key under a plain value: libyaml fails, and a reader that took it
    # as the value's next line would miss the map under it
    "note: x\n  " + PW_FIRST.replace("\n", "\n  ").rstrip(" "),
    "note: x # c\n  more\n" + PW_FIRST,
    "note:\n  - x\n  y\n" + PW_FIRST,
    # keys or items that don't line up
    "note:\n    a: 1\n  b: 2\n" + PW_FIRST,
    "note:\n    - a\n  - b\n" + PW_FIRST,
    "note:\n  a: 1\n  - b\n" + PW_FIRST,
    "- a\n" + PW_FIRST,
    # a line under a value that takes none
    "note: 'a'\n  b\n" + PW_FIRST,
    "note: {}\n  b\n" + PW_FIRST,
    # a block scalar's text less deep than its first line, or past a comment
    "note: |\n    a\n  b\n" + PW_FIRST,
    "note: |\n  a\n# c\n  b\n" + PW_FIRST,
    "note: |2\n a\n" + PW_FIRST,
    "note: | x\n" + PW_FIRST,
    # values that libyaml or Psych fails on, wherever they are
    "note: @x\n" + PW_FIRST, "note: `x\n" + PW_FIRST, "note: %x\n" + PW_FIRST,
    "note: ,x\n" + PW_FIRST, "note: ]\n" + PW_FIRST, "note: - x\n" + PW_FIRST,
    "note: a: b\n" + PW_FIRST, "note: ? x\n" + PW_FIRST, 'note: "\\q"\n' + PW_FIRST,
    'note: "\\ud800"\n' + PW_FIRST, "note: 'a' b\n" + PW_FIRST,
    "note: !!str !!str x\n" + PW_FIRST, "note: &a &b x\n" + PW_FIRST,
    "note: &a.b x\n" + PW_FIRST, "note: !ruby/regexp x\n" + PW_FIRST,
    "note: !ruby/regexp /a/\n  b\n" + PW_FIRST, "note: *nowhere\n" + PW_FIRST,
    "note: !!str\n  a: 1\n" + PW_FIRST, "note:\n  - @x\n" + PW_FIRST,
    f"password: {FILE_PW}: x\n" + PW_FIRST,
], ids=lambda c: c.split("\nsource")[0][:30])
def test_a_config_that_libyaml_or_psych_fails_on_is_refused(config):
    """Oxidized stops on these, so there is nothing that it reads to match:
    each is refused, and none reads the map's name in the password's column."""
    _refused_without_the_password(config)


@pytest.mark.parametrize("extra", [
    "hooks:\n  push:\n    type: githubrepo\n    events: [post_store]\n",
    "input:\n  ssh:\n    keys:\n    - /home/oxidized/.ssh/id_ed25519\n    - /x\n",
    "x:\n  - name: a\n    value: b\n  - - c\n    - d\n  -\n    e: f\n",
    "note: a long text\n  over two lines\n",
    "note: |\n  text\n    deeper\n  # text, not a comment\nnext: 1\n",
    "note: >-\n\n  folded\n",
    "a:\n  b: 1\n# a comment at the left\n      # and one further in\n  c: 2\n",
    "base: &b\n  k: v\ncopy: *b\ntext: &t x\nagain: *t\n",
    "tagged: !!map\n  k: v\nlist: !!str\n- a\n",
    "prompt: !ruby/regexp /^([\\w.@-]+[#>]\\s?)$/\nrest: 127.0.0.1:8888\n",
    "vars: {}\ngroups: {}\nmodels: {}\n",
    # Oxidized's own model_map and group_map, as it writes them
    "model_map:\n  juniper: junos\n  cisco: ios\n  yunshan: vrp\ngroup_map: {}\n",
    "model_map:\n  'cisco': \"ios\"\ngroup_map:\n",
    "groups:\n  g1:\n    username: u1\n    models: {}\n",
])
def test_the_forms_that_an_oxidized_config_uses_still_read(extra):
    for config in (PW_FIRST + extra, extra + PW_FIRST):
        fmt = adopt.list_format(config.encode())
        assert fmt.problem is None and fmt.columns == {"name": 1, "model": 2}, config


@pytest.mark.parametrize("extra, why", [
    ("groups:\n  g1:\n    models:\n      ios:\n        username: u2\n", "inside a group"),
    ("groups:\n  g1:\n    models:\n", "inside a group"),
    ("groups:\n  g1:\n    models: {ios: {username: u2}}\n", "inside a group"),
    ("groups:\n  g1:\n    model: ios\n", "inside a group"),
    ("group_map:\n  g2: g1\n", "group_map"),
    ("group_map: {g2: g1}\n", "group_map"),
    ("model_map:\n  mine: ios\n", "model_map"),
    ("model_map:\n  cisco: nxos\n", "model_map"),
    ("model_map:\n", "model_map"),                     # Oxidized then maps no alias
    ("model_map: {cisco: ios}\n", "model_map"),
    ("model_map:\n  !ruby/regexp /c/: ios\n", "model_map"),
    ("model_map:\n  my.cisco: ios\n", "model_map"),
    ("model_map:\n  keyswitch: ios\n", "model_map"),   # never hidden as a secret's key
    ("model_map:\n  cisco: ios\n  cisco: ios\n", "model_map"),
    ("model_map:\n  cisco:\n    x: ios\n", "model_map"),
    ("model_map:\n  cisco: !!str ios\n  yunshan: !ruby/regexp /vrp/\n", "model_map"),
])
def test_a_setting_that_changes_a_devices_user_name_and_isnt_read_is_refused(extra, why):
    """Oxidized finds a user name under a model in a group, a group's model,
    and the names that group_map and model_map map to: patchbay reads none
    of those, so a config with them is refused, not read without them."""
    for config in (PW_FIRST + extra, extra + PW_FIRST):
        assert why in _refused_without_the_password(config), config


def test_an_alias_of_oxidizeds_reads_the_user_name_of_its_model():
    config = (LIST_HEAD + "    delimiter: ':'\n    map:\n      name: 0\n      model: 1\n"
              "      group: 2\nmodel: cisco\nusername: u0\n"
              "groups:\n  g1:\n    username: u1\n"
              "models:\n  ios:\n    username: u2\n  junos:\n    username: u3\n"
              "  vrp:\n    username: u4\n  cisco:\n    username: u5\n")
    fmt = adopt.list_format(config.encode())
    assert fmt.problem is None
    rows = adopt.list_rows(b"sw1:cisco:\nsw2:juniper:\nsw3:yunshan:\nsw4:ios:\nsw5:cisco:g1\n"
                           b"sw6\n", fmt)
    assert [(r["model"], r["user"]) for r in rows] == [
        ("cisco", "u2"), ("juniper", "u3"), ("yunshan", "u4"), ("ios", "u2"), ("cisco", "u1"),
        # the config's own model is never mapped: Oxidized maps a cell alone
        ("cisco", "u5")]


@pytest.mark.parametrize("name", ["g1.east", "g1?", "g1=", "'g1.east'", '"g1?"'])
def test_a_group_or_model_name_that_oxidized_reads_as_another_is_refused(name):
    """asetus reads groups["g1?"] as group g1, and groups["g1="] as nil, and
    nothing under a dotted name is kept here."""
    for parent in ("groups", "models"):
        config = PW_FIRST + f"{parent}:\n  g1:\n    username: u1\n  {name}:\n    username: u2\n"
        assert "ends in ? or =" in _refused_without_the_password(config)


def test_a_line_of_list_dashes_is_read_quickly():
    import time
    started = time.monotonic()
    adopt.config_fields("- " * 400_000 + "\nusername: u\n")
    assert time.monotonic() - started < 2


def test_a_long_line_of_a_config_is_skipped_quickly():
    import time
    started = time.monotonic()
    adopt.config_fields(("a" + " " * 5000 + "b\n") * 800 + "username: u\n")
    assert time.monotonic() - started < 2


def test_settings_offers_router_db_without_parsing_it(backup, signed_in, monkeypatch):
    def never(*a, **k):
        raise AssertionError("parsed on a render")
    monkeypatch.setattr(adopt, "list_rows", never)
    monkeypatch.setattr(adopt, "list_format", never)
    page = signed_in.get("/settings/devices").text
    assert 'action="/settings/devices/adopt/backup"' in page
    assert "config and router.db are\n    hand-written" in page
    assert "core-switch" not in page
    assert_no_secret(page)
    from patchbay import web
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        assert upgrade_notes.CHECKS["adoptable"](c, load_settings()) is True


def test_patchbays_router_db_beside_a_hand_written_config_is_never_parsed(backup, signed_in):
    """A config whose format differs from the list's would put a password
    cell in the name's column: patchbay's own list is never adopted from."""
    (backup.configs / "router.db").write_text(
        f"{cb.MARK}\n# fields\ncore-switch\t192.0.2.2\tios\tbackup-user\t{FILE_PW}\n")
    (backup.configs / "config").write_text(HAND_CONFIG.replace('!!str ":"', '!!str "\\t"')
                                           .replace("name: 0", "name: 4"))
    page = signed_in.get("/settings/devices").text
    assert 'action="/settings/devices/adopt/backup"' not in page
    r = post(signed_in, "/settings/devices/adopt/backup", {})
    assert r.status_code == 409
    have = {"config": (backup.configs / "config").read_bytes(),
            "router.db": (backup.configs / "router.db").read_bytes()}
    plan = adopt.backup_plan(have, {})
    assert plan.problem and not plan.rows and not plan.skipped
    assert_no_secret(page, r.text, repr(plan))


def test_a_misread_column_never_shows_its_cell(backup, signed_in):
    """Whatever a hand-written list puts where the name goes, a line that
    patchbay can't take is named by its number, never by its cells."""
    (backup.configs / "router.db").write_text(f"core-switch:192.0.2.2:ios:x {FILE_PW}\n"
                                              f"{FILE_PW} with spaces:192.0.2.9:ios\n")
    (backup.configs / "config").write_text(HAND_CONFIG.replace("name: 0", "name: 3"))
    r = post(signed_in, "/settings/devices/adopt/backup", {})
    assert "line 1" in r.text and "line 2" in r.text
    assert_no_secret(r.text)


def test_the_router_db_review_asks_for_the_password_and_changes_nothing(backup, signed_in):
    before = (backup.configs / "router.db").read_bytes(), everything()
    r = post(signed_in, "/settings/devices/adopt/backup", {})
    assert r.status_code == 200, r.text
    assert 'name="password.0" required' in r.text
    assert 'name="user.0" required autocomplete="off" spellcheck="false" value="backup-user"' in r.text
    for name, model in (("core-switch", "powerconnect"), ("edge-switch", "ios"),
                        ("edge2.example.net", "procurve")):
        assert f'name="model.{name}" value="{model}"' in r.text
    assert ((backup.configs / "router.db").read_bytes(), everything()) == before
    assert sorted(p.name for p in backup.configs.iterdir()) == ["config", "router.db"]
    # patchbay's config turns Oxidized's web listener off (#357), and the review says so
    assert "turns off Oxidized's web listener" in " ".join(r.text.split())
    assert_no_secret(r.text)


def _confirm_backup(client, **more):
    page = post(client, "/settings/devices/adopt/backup", {}).text
    data = {"plan": plan_of(page), "confirmed": "yes", "login.0": "switches",
            "user.0": "backup-user", "password.0": LOGIN_PW,
            "model.core-switch": "powerconnect", "model.edge-switch": "ios",
            "model.edge2.example.net": "procurve"}
    return post(client, "/settings/devices/adopt/backup", {**data, **more})


def test_adopting_router_db_writes_the_engines_files_and_keeps_yours(backup, signed_in, caplog):
    caplog.set_level(logging.DEBUG)
    assert not cb.reads_repo(load_settings(), str(backup.configs))   # yours: the web API
    r = _confirm_backup(signed_in)
    assert r.status_code == 200, r.text
    s = stored()
    assert s.doc["devices"] == [{"name": "core-switch", "address": "192.0.2.2"},
                                {"name": "edge-switch", "address": "192.0.2.3"},
                                {"name": "edge2.example.net", "address": "192.0.2.4"}]
    assert s.doc["logins"] == [{"name": "switches", "user": "backup-user"}]
    assert [e["model"] for e in s.doc["device_logins"]] == ["powerconnect", "ios", "procurve"]
    names = sorted(p.name for p in backup.configs.iterdir())
    kept = [n for n in names if ".hand-written-" in n]
    assert len(kept) == 2 and {n.split(".hand-written-")[0] for n in kept} == {"config", "router.db"}
    by = {n.split(".hand-written-")[0]: backup.configs / n for n in kept}
    assert by["config"].read_text() == HAND_CONFIG and by["router.db"].read_text() == HAND_LIST
    assert stat.S_IMODE(by["router.db"].stat().st_mode) == 0o440
    written = (backup.configs / "router.db").read_text()
    assert written.startswith(cb.MARK) and f"core-switch\t192.0.2.2\tpowerconnect\tbackup-user\t{LOGIN_PW}" in written
    assert (backup.configs / "config").read_text() == cb.CONFIG_TEXT
    # the hand-written config kept its web listener; patchbay's turns it off
    # (#357), so patchbay now reads the history from the engine's folder
    assert "oxidized-web:\n    load: false" in cb.CONFIG_TEXT
    assert cb.reads_repo(load_settings(), str(backup.configs))
    assert kept[0] in r.text
    with db.connect(load_settings().db_path) as c:
        assert c.execute("SELECT 1 FROM app_state WHERE key = ?", (cb.KEEP_KEY,)).fetchone() is None
    assert_no_secret(r.text, caplog.text, everything(), signed_in.get("/settings/devices").text)


def test_a_failed_write_after_the_save_is_retried_by_the_poll(backup, signed_in, monkeypatch):
    real = cb._put

    def refused(*a, **k):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(cb, "_put", refused)
    r = _confirm_backup(signed_in)
    assert r.status_code == 200 and "tries again at each poll" in r.text
    assert (backup.configs / "router.db").read_text() == HAND_LIST     # never missing
    monkeypatch.setattr(cb, "_put", real)
    settings = load_settings()
    with db.connect(settings.db_path) as c:
        db.init(c)
        status = cb.write(c, environment(), settings)       # as the poll calls it
    assert status.state == "written" and len(status.kept) == 2
    assert (backup.configs / "router.db").read_text().startswith(cb.MARK)
    kept = sorted(p.name for p in backup.configs.iterdir() if ".hand-written-" in p.name)
    assert len(kept) == 2       # the failed try's copies are reused, never piled up


def test_a_request_to_keep_the_files_lasts_a_week(backup, monkeypatch):
    settings = load_settings()
    with db.connect(settings.db_path) as c:
        db.init(c)
        cb.ask_keep(c)
        assert cb._asked(c)
        monkeypatch.setattr(cb.time, "time", lambda: 1e12)
        assert not cb._asked(c)


def test_lines_left_out_take_their_own_yes(backup, signed_in):
    (backup.configs / "router.db").write_text(HAND_LIST + "noaddress:ios\n")
    r = _confirm_backup(signed_in)
    assert r.status_code == 400 and "stop being backed up" in r.text
    assert "devices" not in stored().doc
    assert "line 6 (noaddress)" in r.text
    r = _confirm_backup(signed_in, drop="yes")
    assert r.status_code == 200, r.text
    assert len(stored().doc["devices"]) == 3


def test_a_device_that_patchbay_has_gets_the_login_and_is_not_added_again(backup, signed_in):
    change(lambda doc: {**doc, "devices": [{"name": "core-switch.example.net",
                                            "address": "192.0.2.2"}]})
    r = _confirm_backup(signed_in, **{"model.core-switch.example.net": "powerconnect"})
    assert r.status_code == 200, r.text
    s = stored()
    assert s.doc["devices"][0] == {"name": "core-switch.example.net", "address": "192.0.2.2"}
    assert len(s.doc["devices"]) == 3
    assert s.doc["device_logins"][0] == {"device": "core-switch.example.net", "login": "switches",
                                         "model": "powerconnect"}


def test_a_device_with_a_login_already_is_left_out(backup, signed_in):
    change(lambda doc: {**doc, "devices": [{"name": "core-switch", "address": "192.0.2.2"}]})
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        store.change_logins(c, environment(), "t", lambda doc, saved: ({
            **doc, "logins": [{"name": "ops", "user": "x"}],
            "device_logins": [{"device": "core-switch", "login": "ops", "model": "ios"}]}, {}))
    page = post(signed_in, "/settings/devices/adopt/backup", {}).text
    assert "has the login ops already" in page
    assert 'name="model.core-switch"' not in page


def test_a_router_db_adoption_needs_each_password_and_a_new_login_name(backup, signed_in):
    r = _confirm_backup(signed_in, **{"password.0": ""})
    assert r.status_code == 400 and "enter the password" in r.text
    assert "devices" not in stored().doc
    assert sorted(p.name for p in backup.configs.iterdir()) == ["config", "router.db"]
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        store.change_logins(c, environment(), "t",
                            lambda doc, saved: ({**doc, "logins": [{"name": "switches",
                                                                    "user": "x"}]}, {}))
    r = _confirm_backup(signed_in)
    assert r.status_code == 400 and "another login has this name" in r.text


def test_the_files_stay_unless_an_adoption_asked(backup):
    settings = load_settings()
    with db.connect(settings.db_path) as c:
        db.init(c)
        status = cb.write(c, environment(), settings)
        assert status.state == "hand-written" and status.kept == ()
        cb.ask_keep(c)          # asked, but no device to write: the engine keeps its list
        status = cb.write(c, environment(), settings)
    assert status.state == "hand-written" and status.kept == ()
    assert sorted(p.name for p in backup.configs.iterdir()) == ["config", "router.db"]


def test_a_config_that_reads_another_source_offers_nothing(backup, signed_in):
    (backup.configs / "config").write_text("source:\n  default: sql\n")
    r = post(signed_in, "/settings/devices/adopt/backup", {})
    assert r.status_code == 409 and "sql source" in r.text


def test_a_different_history_folder_is_named_in_the_review(backup, signed_in):
    (backup.configs / "config").write_text(HAND_CONFIG.replace("repo/configs.git", "configs.git"))
    page = post(signed_in, "/settings/devices/adopt/backup", {}).text
    text = " ".join(page.split())
    assert "keeps the config history in <span class=\"mono\">/home/oxidized/.config/oxidized/configs.git" in text
    assert "starts a new history there" in text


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


def test_router_db_waits_for_the_engines_adoption(engine, backup, signed_in, clean_env):
    clean_env.setattr(managed, "LINK_DIR", str(engine.link))       # both engines managed
    engine.rows = [row("core-switch.example.net", "192.0.2.2")]
    engine.store()
    page = " ".join(signed_in.get("/settings/devices").text.split())
    assert "Adopt from the monitoring engine first:</b>" in page
    review = post(signed_in, "/settings/devices/adopt/backup", {}).text
    assert "<b>line 2 (core-switch)</b>: the monitoring engine has it too" in review
    assert 'name="model.core-switch"' not in review


@pytest.mark.parametrize("text", ["", "\n\n  \n", "# only a comment\n   # and another\n"])
def test_a_router_db_with_no_device_line_is_not_offered(backup, signed_in, text):
    (backup.configs / "router.db").write_text(text)
    assert 'action="/settings/devices/adopt/backup"' not in signed_in.get("/settings/devices").text
    assert post(signed_in, "/settings/devices/adopt/backup", {}).status_code == 409
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        assert upgrade_notes.CHECKS["adoptable"](c, load_settings()) is False
    (backup.configs / "router.db").write_text(text + "core-switch:192.0.2.2:ios\n")
    assert 'action="/settings/devices/adopt/backup"' in signed_in.get("/settings/devices").text


@pytest.mark.parametrize("path", ["/settings/devices/adopt/backup", "/settings/logins"])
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
