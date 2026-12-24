"""Setup for a network that runs on UniFi (#687): the question, the controller
screen, and an install whose engines have no devices. The controller is a fake
on 127.0.0.1, the engine a recording fake, and everything in both is invented."""

import json
import re
import shutil
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from patchbay import attention, db, managed, source_check, source_view, stack_health, wizard
from patchbay.config import load_settings
from tests.page_forms import forms
from tests.test_setup_flow import text
from tests.test_wizard import CREDENTIAL, DEVICE, SAME, _wizard, client, stack  # noqa: F401

FIRST, CONTROLLER = wizard.path("device"), wizard.path("controller")
FORM = "/settings/source/controller"
USER, PASSWORD = "viewer", "controllerCANARY"
DEVICES = [
    {"type": "usw", "mac": "02:00:00:00:02:01", "name": "sw1", "ip": "192.0.2.10", "state": 1,
     "port_table": [{"port_idx": 1, "name": "Port 1", "up": True, "enable": True, "speed": 1000}]},
    {"type": "uap", "mac": "02:00:00:00:03:01", "name": "ap1", "ip": "192.0.2.20", "state": 1,
     "uplink": {"name": "eth0", "up": True, "speed": 1000, "uplink_device_name": "sw1",
                "uplink_remote_port": 1}}]


@pytest.fixture()
def unifi():
    """A self-hosted controller. `sign_ins` counts, and `devices` is what it lists."""
    class Handler(BaseHTTPRequestHandler):
        def answer(self, status, data=()):
            raw = json.dumps({"meta": {}, "data": list(data)}).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            sent = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            server.sign_ins += 1
            self.answer(500 if server.down else
                        200 if sent == {"username": USER, "password": PASSWORD} else 400)

        def do_GET(self):
            self.answer(200, server.devices if self.path.endswith("/device") else ())

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.sign_ins, server.devices, server.down = 0, DEVICES, False
    server.url = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture(autouse=True)
def engine_api(clean_env):
    """The monitoring engine's collector reads an engine without devices."""
    from patchbay.collectors import librenms
    clean_env.setattr(librenms.LibreNmsCollector, "collect",
                      lambda self, settings, conn: "0 devices")


def answer(client, runs):
    return client.post(wizard.path("network"), headers=SAME, data={"runs": runs})


def send(client, page, go="save", **changes):
    return client.post(FORM, headers=SAME, data=forms(page, FORM)[0].filled(("go", go), **changes))


def screens(page):
    """The step list's screens after the password, as someone reads it."""
    lines = page.split('aria-label="Setup screens"')[1].split("</ol>")[0].split("<li")[2:]
    return [text("<li" + line).removesuffix(" done").removesuffix(" skipped") for line in lines]


def sources(path):
    with db.connect(path) as c:
        return {r["name"]: r["source"] for r in c.execute("SELECT name, source FROM devices")}


def connect(client, unifi, **changes):
    answer(client, "controller")
    return send(client, client.get(CONTROLLER).text, **{
        "address": unifi.url, "user": USER, "password": PASSWORD, **changes})


# --- the question ------------------------------------------------------------------------

def test_the_first_screen_asks_and_someone_with_switches_answers_nothing(client, stack):
    page = client.get(client.get(wizard.BASE).headers["location"]).text
    assert "What runs your network?" in page and 'value="switches" aria-current="true"' in page
    assert screens(page) == [wizard.TITLES[s] for s in ("device", "neighbors", "finish")]
    assert client.post("/settings/devices/credential", headers=SAME,
                       data={**CREDENTIAL, "next": FIRST}).status_code == 303
    r = client.post("/settings/devices/add", headers=SAME, data={**DEVICE, "next": FIRST})
    assert r.status_code == 303                 # as many submits as before the question
    assert "runs" not in _wizard(stack.path)


@pytest.mark.parametrize("runs, first, order", [
    ("switches", "device", ("device", "neighbors", "finish")),
    ("controller", "controller", ("controller", "finish")),
    ("both", "device", ("device", "neighbors", "controller", "finish"))])
def test_an_answer_decides_which_screens_there_are(client, stack, runs, first, order):
    r = answer(client, runs)
    assert r.status_code == 303 and r.headers["location"] == wizard.path(first)
    page = client.get(r.headers["location"]).text
    assert screens(page) == [wizard.TITLES[s] for s in order]
    assert f'value="{runs}" aria-current="true"' in page
    for step, after in zip(order, order[1:]):
        r = client.post(wizard.path(step), headers=SAME, data={"go": "next"})
        assert r.headers["location"] == wizard.path(after)
    assert _wizard(stack.path)["runs"] == runs      # going on keeps the answer
    for step in set(wizard.STEPS) - set(order):     # one that it leaves out leads back
        assert client.get(wizard.path(step)).headers["location"] == wizard.BASE


def test_the_answer_can_change_and_a_skipped_switch_screen_comes_back(client, stack):
    client.post(FIRST, headers=SAME, data={"go": "skip"})
    assert answer(client, "controller").headers["location"] == CONTROLLER
    client.post(CONTROLLER, headers=SAME, data={"go": "next"})
    assert answer(client, "both").headers["location"] == FIRST


def test_an_answer_that_isnt_one_a_foreign_post_and_a_finished_setup(client, stack):
    assert answer(client, "omada").status_code == 400
    assert client.post(wizard.path("network"), data={"runs": "controller"}).status_code == 403
    assert "runs" not in _wizard(stack.path)
    client.post(wizard.path("finish"), headers=SAME, data={"go": "finish"})
    assert answer(client, "controller").headers["location"] == "/settings"
    late = {"next": CONTROLLER, "address": "https://192.0.2.1", "user": USER, "password": PASSWORD}
    assert client.post(FORM, headers=SAME, data=late).status_code == 409
    assert not load_settings().unifi_url


def test_a_state_from_before_the_question_and_one_that_isnt_an_answer():
    assert wizard._parse('{"steps": {"device": "done"}, "finished": false}') == wizard.State(
        {"device": "done"})
    for odd in ('"omada"', "7", "null", "[]", "{}"):
        assert wizard._parse(f'{{"steps": {{}}, "runs": {odd}}}').runs == ""


def test_without_the_stacks_engine_there_is_no_question(client, stack, monkeypatch):
    monkeypatch.setattr(managed, "LINK_DIR", str(stack.link / "gone"))
    page = client.get(wizard.path("finish")).text
    assert "What runs your network?" not in page and screens(page) == [wizard.TITLES["finish"]]


def test_a_state_with_a_broken_reason_still_loads():
    for odd in ('"x"', "[1, 2]", '["a"]', "{}"):
        assert wizard._parse(f'{{"steps": {{}}, "unread": {odd}}}').unread is None


# --- the controller ----------------------------------------------------------------------

def test_from_the_answer_to_a_map_in_one_save(client, stack, unifi):
    r = connect(client, unifi)
    assert r.status_code == 303 and r.headers["location"] == CONTROLLER
    page = client.get(CONTROLLER).text
    assert "patchbay read the controller just now: 1 switch, 1 AP, 0 clients." in text(page)
    assert sources(stack.path) == {"sw1": "unifi", "ap1": "unifi"}
    assert "Your UniFi controller done" in text(page) and PASSWORD not in page
    assert unifi.sign_ins == 2          # the check, and the poll
    finish = client.get(wizard.path("finish")).text
    assert "Other systems" in finish and "engines read your switches" not in text(finish)
    assert "your UniFi controller" not in text(client.get("/settings").text).split("Continue")[0]


def test_a_test_saves_nothing_and_never_returns_the_password(client, stack, unifi):
    r = connect(client, unifi, go="test")
    assert r.status_code == 200 and "Connected." in r.text and "Nothing is saved yet." in r.text
    assert PASSWORD not in r.text and "Enter the password again." in r.text
    form = forms(r.text, FORM)[0].fields
    assert (form["address"], form["user"], form["password"]) == (unifi.url, USER, "")
    assert not load_settings().unifi_url
    r = send(client, r.text, "test", password="wrong")
    assert "refused the credential" in r.text and sources(stack.path) == {}


def test_a_wrong_password_is_corrected_alone(client, stack, unifi):
    r = connect(client, unifi, password="wrong")
    assert r.status_code == 200 and "Saved, but patchbay couldn't read the controller." in r.text
    assert "refused the credential" in r.text and unifi.sign_ins == 1      # not asked twice
    r = send(client, r.text, password=PASSWORD)
    assert r.status_code == 303 and "1 switch" in client.get(CONTROLLER).text


def test_a_saved_password_goes_to_no_other_address(client, stack, unifi):
    connect(client, unifi)
    before = unifi.sign_ins
    r = send(client, client.get(CONTROLLER).text, address=f"{unifi.url}/other")
    assert r.status_code == 400 and "Enter this again." in r.text and unifi.sign_ins == before
    assert load_settings().unifi_url == unifi.url


def test_what_the_form_doesnt_show_stays(client, stack, unifi):
    connect(client, unifi)
    page = client.get("/settings/sources").text
    rid = page.split('id="row-unifi"')[1].split('data-id="')[1].split('"')[0]
    assert client.post("/settings/source", headers=SAME, json={
        "source": "unifi", "id": rid,
        "inputs": {"address": unifi.url, "note": "in the attic"}}).status_code == 200
    assert send(client, client.get(CONTROLLER).text).status_code == 303
    assert "in the attic" in client.get("/settings/sources").text


def test_errors_are_beside_their_fields(client, stack, unifi):
    r = connect(client, unifi, address="", password="")
    assert r.status_code == 400 and r.text.count('aria-invalid="true" aria-') == 2
    assert 'id="c-address-e"' in r.text and 'id="c-password-e"' in r.text
    assert r.text.count('-e" autofocus') == 1


def test_no_devices_and_a_poll_that_runs_say_so(client, stack, unifi, monkeypatch):
    from fastapi import HTTPException
    from patchbay import web
    unifi.devices = []
    connect(client, unifi)
    assert "the controller listed no devices" in client.get(CONTROLLER).text

    def busy(source=None):
        raise HTTPException(409, "a poll is already running")
    monkeypatch.setattr(web, "_run_poll", busy)
    r = send(client, client.get(CONTROLLER).text, user=USER, password=PASSWORD)
    assert r.headers["location"] == CONTROLLER
    assert "Saved. patchbay reads the controller with the next poll" in client.get(CONTROLLER).text


def test_a_poll_that_started_before_the_save_says_nothing_about_it(client, stack, unifi,
                                                                 monkeypatch):
    from patchbay import web
    from patchbay.collectors import unifi as collector
    connect(client, unifi)
    page = client.get(CONTROLLER).text
    real, run_poll = collector.UnifiCollector.collect, web._run_poll

    def saved_meanwhile(self, settings, conn):
        said = real(self, settings, conn)
        conn.commit()
        with monkeypatch.context() as m:
            m.setattr(web, "_run_poll", lambda: (_ for _ in ()).throw(web.HTTPException(409)))
            assert send(client, page, user=USER, password=PASSWORD).status_code == 303
        return said
    with monkeypatch.context() as m:
        m.setattr(collector.UnifiCollector, "collect", saved_meanwhile)
        run_poll()
    assert "Saved. patchbay reads the controller with the next" in client.get(CONTROLLER).text
    run_poll()
    page = client.get(CONTROLLER).text
    assert "read the controller just now" in page and "with the next poll" not in page


@pytest.mark.parametrize("change", [{"password": "wrong"}, {"address": "http://127.0.0.1:1"}])
def test_a_failed_edit_still_shows_after_a_reload(client, stack, unifi, change):
    connect(client, unifi)
    r = send(client, client.get(CONTROLLER).text, **{"user": USER, "password": PASSWORD, **change})
    assert "Saved, but patchbay couldn't read the controller." in r.text
    for page in (r.text, client.get(CONTROLLER).text):
        assert "Saved, but patchbay couldn't read the controller." in page
        assert "read the controller just now" not in page
        assert "Your UniFi controller done" not in text(page)
    from patchbay import web
    web._run_poll()             # it reads the new settings, so its answer counts
    page = client.get(CONTROLLER).text
    assert "couldn't read the controller at the last poll" in page
    send(client, page, address=unifi.url, user=USER, password=PASSWORD)
    page = client.get(CONTROLLER).text
    assert "read the controller just now" in page and "couldn't read" not in page


@pytest.mark.parametrize("go", ["save", "test"])
@pytest.mark.parametrize("scheme", ["http://", ""])
def test_a_login_in_the_address_never_comes_back(client, stack, unifi, go, scheme):
    host = unifi.url.removeprefix("http://")
    r = connect(client, unifi, go=go, address=f"{scheme}{USER}:{PASSWORD}@{host}", user="",
                password="")
    assert r.status_code == 400 and PASSWORD not in r.text
    assert "in their own fields" in r.text
    assert forms(r.text, FORM)[0].fields["address"] == scheme + host
    assert unifi.sign_ins == 0 and not load_settings().unifi_url


@pytest.fixture()
def console():
    """A UniFi OS console with two sites, and none is called default."""
    from tests.fake_unifi import Fake
    fake = Fake(sites=("abc123", "def456"))
    yield fake
    fake.close()


def to_console(client, console, **changes):
    from tests import fake_unifi
    return connect(client, console, user=fake_unifi.USER, password=fake_unifi.PASSWORD, **changes)


def test_a_console_with_several_sites_and_none_called_default(client, stack, console):
    r = to_console(client, console)
    assert "can't see a site with the ID default" in text(r.text)
    r = send(client, r.text, "test", site="abc123", password="fake-unifi-password")
    assert "Connected. UniFi answered for the site abc123." in r.text
    assert forms(r.text, FORM)[0].fields["site"] == "abc123"
    r = send(client, r.text, site="abc123", password="fake-unifi-password")
    assert r.status_code == 303 and load_settings().unifi_site == "abc123"
    page = text(client.get(CONTROLLER).text)
    assert "read the controller just now: 1 gateway" in page and "site abc123" in page
    assert sources(stack.path)["gw1"] == "unifi"


def test_a_site_that_cant_be_one_is_said_beside_its_field(client, stack, console):
    r = to_console(client, console, site="Main Office")
    assert r.status_code == 400 and 'id="c-site-e"' in r.text
    assert "not its name" in r.text and not console.seen and not load_settings().unifi_url


def test_a_site_saved_on_settings_survives_setup(client, stack, console):
    to_console(client, console, site="abc123")
    page = client.get("/settings/sources").text
    rid = page.split('id="row-unifi"')[1].split('data-id="')[1].split('"')[0]
    assert client.post("/settings/source", headers=SAME, json={
        "source": "unifi", "id": rid,
        "inputs": {"address": console.url, "site": "def456"}}).status_code == 200
    page = client.get(CONTROLLER).text
    form = forms(page, FORM)[0]
    assert form.fields["site"] == "def456"
    assert send(client, page).status_code == 303 and load_settings().unifi_site == "def456"
    # a page from before the field, still open in a tab
    left = {k: v for k, v in dict(form.filled(("go", "save"))).items() if k != "site"}
    left["rid"] = forms(client.get(CONTROLLER).text, FORM)[0].fields["rid"]
    assert client.post(FORM, headers=SAME, data=left).status_code == 303
    assert load_settings().unifi_site == "def456"
    assert send(client, client.get(CONTROLLER).text, site="").status_code == 200
    assert not load_settings().unifi_site        # emptied on purpose


@pytest.mark.parametrize("status, said", [
    (429, "there were too many"), (499, "needs a two-step code"), (401, "not a ui.com one")])
def test_a_failed_polls_refusal_keeps_its_sentence(client, stack, console, status, said):
    from patchbay import web
    to_console(client, console, site="abc123")
    console.answers["POST /api/auth/login"] = (status, {}, {"error": "answerCANARY"})
    web._run_poll()
    page = client.get(CONTROLLER).text
    assert "couldn't read the controller at the last poll" in page and said in text(page)
    assert "Select Test connection" not in page and "answerCANARY" not in page


def test_only_the_controllers_own_sentences_pass():
    from patchbay.collectors import unifi as collector
    for own in (collector.TWO_STEP, collector.TOO_OFTEN, collector.NO_APP, collector.NO_LIST,
                collector.BAD_LOGIN.format(code=403), collector.NO_ACCESS.format(code=401),
                collector.NO_SITE.format(site="abc123")):
        assert source_view._plain_error("unifi", own) == own
        for more in (own + " secretCANARY", "secretCANARY " + own):
            assert "CANARY" not in source_view._plain_error("unifi", more)
    assert "CANARY" not in source_view._plain_error(
        "unifi", collector.NO_SITE.format(site="https://u:CANARY@h"))
    assert source_view._plain_error("unifi", "[Errno 61] x://u:CANARY@h").startswith("Select Test")


def test_a_certificate_that_the_controller_signed_leads_to_the_usual_choice():
    e = ssl.SSLCertVerificationError("self-signed certificate")
    said = source_check.explain("unifi", e, "UniFi")
    assert said.index("off: accept any certificate") < said.index("on, with a CA file")
    assert "nothing proves which server gets the password" in said


def test_a_failed_poll_is_said_in_plain_words(client, stack, unifi):
    from patchbay import web
    connect(client, unifi)
    unifi.down = True
    web._run_poll()
    page = client.get(CONTROLLER).text
    assert "The server answered with an error (HTTP 500)." in page
    assert "Server error" not in page and "developer.mozilla.org" not in page
    assert "overflow-wrap: anywhere" in page


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node to run the script")
def test_the_script_shows_the_servers_refusal(client, stack, unifi):
    answer(client, "controller")
    page = client.get(CONTROLLER).text
    answer(client, "switches")          # in another tab
    r = send(client, page, address=unifi.url, user=USER, password=PASSWORD)
    said = "Nothing was saved: setup is finished, or you changed what runs your network."
    assert r.status_code == 409
    [alert] = re.findall(r'<p role="alert"[^>]*>(.*?)</p>', r.text, re.S)
    assert said in text(alert) and '<div class="settings">' in r.text
    script = """
    let submit;
    const line = {classList: {add() {}, remove() {}}, textContent: ""};
    globalThis.location = {pathname: "/x"};
    globalThis.document = {addEventListener: (_, f) => submit = f, getElementById: () => line};
    globalThis.FormData = class { *[Symbol.iterator]() {} };
    globalThis.fetch = async () => ({redirected: false, status: 409, text: async () => ""});
    globalThis.DOMParser = class { parseFromString() { return {getElementById: () => null,
      querySelector: q => q === ".settings p[role=alert]" ? {textContent: ALERT} : null}; } };
    """.replace("ALERT", json.dumps(text(alert))) + re.search(
        r"<script>(\n// post the form without.*?)</script>", page, re.S)[1] + """
    submit({target: {id: "controller-form", action: "/x", elements: {password: {value: ""}}},
            preventDefault() {}}).then(() => console.log(line.textContent));
    """
    out = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, timeout=60,
                         check=True).stdout
    assert said in out


def test_the_form_takes_a_signed_in_session_on_this_site(client, stack, unifi):
    answer(client, "controller")
    data = {"next": CONTROLLER, "address": unifi.url, "user": USER, "password": PASSWORD}
    assert client.post(FORM, data=data).status_code == 403
    client.cookies.clear()
    assert client.post(FORM, headers=SAME, data=data).status_code in (303, 401, 403)
    assert unifi.sign_ins == 0 and not load_settings().unifi_url


# --- afterward: an install whose engines have no devices ------------------------------------

def test_the_overview_says_what_is_missing(client, stack, unifi):
    assert "Add your first one in setup" in text(client.get("/").text)
    answer(client, "controller")
    page = text(client.get("/").text)
    assert "Add your UniFi controller in setup" in page and "no switch to read" not in page
    connect(client, unifi, password="wrong")
    page = text(client.get("/").text)
    assert "These sources are configured: UniFi" in page and "no switch to read" not in page


def test_a_skipped_switch_is_still_what_is_missing(client, stack):
    client.post(FIRST, headers=SAME, data={"go": "skip"})
    assert client.post("/settings/source", headers=SAME, json={
        "source": "phpipam", "id": "", "inputs": {
            "address": "http://192.0.2.5/api", "app_id": "patchbay", "token": "t"},
    }).status_code == 200
    page = text(client.get("/").text)
    assert "no switch to read yet. Add your first one" in page
    assert "The last poll returned no devices" not in page


def test_only_a_controller_that_stops_answering_warns(client, stack, unifi):
    connect(client, unifi)
    page = text(client.get("/").text)
    assert "All clear" in page and "Nothing to show yet" not in page
    later = db.now() + 3600
    with db.connect(stack.path) as c:
        # the engine's empty reads go on, and the controller's stop
        db.record_source_success(c, "librenms", later, later)
        c.commit()
        stale = [f.source for f in attention.source_freshness(
            c, load_settings(), now=later).values() if f.stale]
    assert stale == ["unifi"]


def test_an_idle_engine_says_so_and_a_broken_one_shows(client, stack, monkeypatch):
    import httpx
    status = 200
    monkeypatch.setattr(stack_health, "_client", lambda *a: httpx.Client(
        base_url="http://engine", transport=httpx.MockTransport(lambda r: httpx.Response(
            status, json={"system": [{"local_ver": "26.12.0"}], "devices": []}))))
    row, = stack_health.rows(load_settings())
    assert row["state"] == "ok" and row["idle"] and row["next"] is None
    assert "no devices, so nothing to poll" in [p["text"] for p in row["parts"]]
    assert "LibreNMS · no devices" in text(client.get("/ops/stack-health").text)
    status = 500
    row, = stack_health.rows(load_settings())
    assert row["state"] == "fail" and row["errors"] and not row["idle"]


def test_the_settings_pages_dont_ask_for_devices(client, stack, unifi):
    connect(client, unifi)
    page = text(client.get("/settings/devices").text)
    assert "doesn't go here" in page and "turn on LLDP" not in page
