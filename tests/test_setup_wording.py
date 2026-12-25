"""Setup and Settings: forms that kept too little of what you typed, and
wording that was wrong (#700). Every name, address, and secret is invented."""

import dataclasses
import html
import json
import re
import socket
import ssl
import threading

import httpx
import pytest

from patchbay import alert_view, db, source_check, wizard
from patchbay.config import load_settings
from tests.page_forms import forms
from tests.test_devices import DEVICE
from tests.test_neighbors import device, heard
from tests.test_setup_flow import add, added, says_nothing, text, v3_credential
from tests.test_setup_flow import send as send_form
from tests.test_unifi_setup import (CONTROLLER, PASSWORD, USER, answer, connect,  # noqa: F401
                                    engine_api, send, unifi)
from tests.test_wizard import SAME, _wizard, client, stack  # noqa: F401

SWITCH = wizard.path("device")


def test_next_does_not_drop_a_controller_that_was_only_tested(client, stack, unifi):
    page = connect(client, unifi, go="test").text
    assert "data-was='{}'" in page and "Nothing is saved yet." in page
    nav = forms(page, CONTROLLER)[0]
    assert nav.fields["address"] == unifi.url and "password" not in nav.fields
    r = client.post(CONTROLLER, headers=SAME, data=nav.filled(("go", "next")))
    assert r.status_code == 200 and "The controller isn't saved." in text(r.text)
    assert "Next without the controller" in r.text and PASSWORD not in r.text
    # what was typed is still there, and nothing was saved or gone past
    assert forms(r.text, "/settings/source/controller")[0].fields["address"] == unifi.url
    assert not load_settings().unifi_url and "controller" not in _wizard(stack.path)["steps"]
    # the same button, now that it has said so, goes on
    again = forms(r.text, CONTROLLER)[0]
    r = client.post(CONTROLLER, headers=SAME, data=again.filled(("go", "next")))
    assert r.status_code == 303 and r.headers["location"] == wizard.path("finish")


def test_a_saved_controller_goes_on_without_asking(client, stack, unifi):
    connect(client, unifi, go="test")
    send(client, client.get(CONTROLLER).text, address=unifi.url, user=USER, password=PASSWORD)
    nav = forms(client.get(CONTROLLER).text, CONTROLLER)[0]
    assert "unsaved" not in nav.fields


def test_a_change_to_a_saved_controller_is_called_a_change(client, stack, unifi):
    connect(client, unifi)
    r = send(client, client.get(CONTROLLER).text, "test", site="other", user=USER,
             password=PASSWORD)
    assert "Your change isn't saved yet." in text(r.text)
    nav = forms(r.text, CONTROLLER)[0]
    r = client.post(CONTROLLER, headers=SAME, data=nav.filled(("go", "next")))
    said = text(r.text)
    assert "Your change to the controller isn't saved." in said
    assert "Next without the change" in said and "without the controller" not in said
    assert load_settings().unifi_site in (None, "", "default") and PASSWORD not in r.text


def test_a_test_of_an_unchanged_controller_asks_nothing(client, stack, unifi):
    connect(client, unifi)
    r = send(client, client.get(CONTROLLER).text, "test")
    assert "Connected." in r.text and "isn't saved" not in text(r.text)
    assert "unsaved" not in forms(r.text, CONTROLLER)[0].fields


def test_a_save_that_cannot_be_read_says_what_it_saved(client, stack, unifi):
    """The form's script compares with data-was, so what was just saved isn't called a change."""
    secret = "wrongCANARY"
    answer(client, "controller")
    page = client.get(CONTROLLER).text
    tested = send(client, page, "test", address=unifi.url, user=USER, password=secret).text
    assert "data-was='{}'" in tested and "data-saved" not in tested.split("<script")[0]
    r = send(client, page, address=unifi.url, user=USER, password=secret)
    assert "Saved, but patchbay couldn" in r.text and secret not in r.text
    tag = re.search(r"<form [^>]*id=\"controller-form\"[^>]*>", r.text)[0]
    was = json.loads(html.unescape(re.search(r"data-was='([^']*)'", tag)[1]))
    assert was["user"] == USER and was["address"] == unifi.url and "password" not in was
    assert tag.endswith(" data-saved>")


def test_add_it_again_keeps_the_hostname_or_address_that_you_changed(client, stack, monkeypatch):
    v3_credential(client, level="noAuthNoPriv")
    says_nothing(monkeypatch, stack)
    r = add(client, back="", **{**DEVICE, "snmp": "core"})
    r = client.post("/settings/devices/remove", headers=SAME, data={"name": DEVICE["name"], "again": "yes"})
    stack.nothing = False
    r = send_form(client, r.text, "/settings/devices/remove")
    kept = forms(r.text, "/settings/devices/credential")[0].fields
    assert kept["add_host"] == DEVICE["address"]
    # what the page's script puts there after you type another one in the add form
    r = send_form(client, r.text, "/settings/devices/credential", add_host="192.0.2.77",
                  name="better", version="v3", user="monitor", level="authPriv",
                  auth_password="authCANARY1", privacy_password="privCANARY1")
    again = forms(r.text, "/settings/devices/add")[0].fields
    assert (again["host"], again["address"]) == ("192.0.2.77", DEVICE["address"])
    sent = len(stack.posts())
    r = send_form(client, r.text, "/settings/devices/add")      # two addresses: it asks
    assert "Address says" in text(r.text) and len(stack.posts()) == sent


def test_add_it_again_still_asks_before_credentials_go_to_the_internet(client, stack, monkeypatch):
    v3_credential(client, level="noAuthNoPriv")
    says_nothing(monkeypatch, stack)
    r = add(client, back="", **{**DEVICE, "snmp": "core"})
    r = client.post("/settings/devices/remove", headers=SAME, data={"name": DEVICE["name"], "again": "yes"})
    stack.nothing = False
    r = send_form(client, r.text, "/settings/devices/remove")
    r = send_form(client, r.text, "/settings/devices/credential", add_host="8.8.8.8",
                  add_address="", name="better", version="v3", user="monitor", level="authPriv",
                  auth_password="authCANARY1", privacy_password="privCANARY1")
    box = re.search(r'<input type="checkbox" name="confirm_public" value="8\.8\.8\.8"[^>]*>', r.text)
    assert box and "checked" not in box[0] and not stack.devices
    sent = len(stack.posts())
    r = send_form(client, r.text, "/settings/devices/add")
    assert len(stack.posts()) == sent and not stack.devices


def test_last_poll_says_nothing_about_settings_that_it_never_read(client, stack, unifi):
    connect(client, unifi)
    row = lambda: client.get("/settings/sources").text.split('id="row-unifi"')[1].split("</tr>")[0]
    assert ">ok</span>" in row()
    rid = row().split('data-id="')[1].split('"')[0]
    assert client.post("/settings/source", headers=SAME, json={
        "source": "unifi", "id": rid,
        "inputs": {"address": unifi.url, "site": "other", "user": USER, "password": PASSWORD},
    }).status_code == 200
    assert "no poll since you changed it" in row() and ">ok</span>" not in row()


def test_devices_with_only_a_controller_asks_for_no_credential_first(client, stack, unifi):
    connect(client, unifi)
    page = text(client.get("/settings/devices").text)
    assert "To also monitor a device over SNMP, add an SNMP credential" in page


def test_setup_asks_before_a_button_drops_an_unsaved_form(client, stack):
    # the asking is the page's script, which no test here runs: this says which buttons it covers
    page = client.get(wizard.path("finish")).text
    assert """e.target.matches('form[action="/backups/now"]')""" in page
    assert '(go === "next" || go === "finish")' in page
    assert "so the backup won't have it. Back up" in page


def test_a_refused_credential_beside_add_it_again_keeps_the_pick(client, stack, monkeypatch):
    v3_credential(client, level="noAuthNoPriv")
    says_nothing(monkeypatch, stack)
    r = add(client, back="", **{**DEVICE, "snmp": "core"})
    r = client.post("/settings/devices/remove", headers=SAME, data={"name": DEVICE["name"], "again": "yes"})
    stack.nothing = False
    r = send_form(client, r.text, "/settings/devices/remove")
    kept = forms(r.text, "/settings/devices/credential")[0].fields
    assert kept["add_snmp"] == "core" and "add_login_name" in kept
    # the script that carries your edits along; no test here runs it
    assert """device.elements.namedItem(kept.name.slice(4))""" in r.text
    r = send_form(client, r.text, "/settings/devices/credential", name="better", version="v3",
                  user="monitor", level="authPriv", auth_password="authCANARY1",
                  privacy_password="short")
    assert r.status_code == 400 and "authCANARY1" not in r.text
    assert re.search(r'<option value="core" selected>', r.text)


@pytest.mark.parametrize("listed, claimed", [([], False), ([{"hostname": "sw1"}], True)])
def test_pins_match_dns_only_when_there_is_a_device(client, stack, monkeypatch, listed, claimed):
    from patchbay import pins
    monkeypatch.setattr(pins, "fix_list", lambda devices: [])
    with db.connect(stack.path) as c:
        db.set_state(c, db.PIN_STATE_KEY, f'{{"at": {db.now()}, "devices": '
                        f'{str(listed).replace(chr(39), chr(34))}}}')
        c.commit()
        checked = alert_view.alert_lists(c, load_settings())[2]
    assert ("LibreNMS pins match DNS" in checked) is claimed


def test_edit_the_login_in_setup_is_only_about_the_login(client, stack):
    added(client)
    r = send_form(client, client.get(SWITCH).text, "/settings/logins", user="backup",
                  password="l0ginCANARY")
    assert r.status_code == 303, r.text
    # a variable for `settings import`, set on Settings
    edit = forms(client.get("/settings/logins").text, "/settings/logins")[0]
    assert client.post("/settings/logins", headers=SAME, data=edit.filled(
        None, password_env="SW_PASSWORD")).status_code == 303
    page = client.get(SWITCH).text
    form = next(f for f in forms(page, "/settings/logins") if f.fields.get("old") == "backup")
    block = page.split('data-login="backup"')[1].split("</details>")[0]
    assert "settings import" not in block and "Delete the saved" not in block
    assert 'type="hidden" name="password_env" value="SW_PASSWORD"' in block
    assert client.post("/settings/logins", headers=SAME, data=form.filled(
        None, password="an0therCANARY")).status_code == 303
    assert 'value="SW_PASSWORD"' in client.get("/settings/logins").text


def test_an_empty_neighbors_list_is_the_only_one_to_try_again(client, stack):
    added(client)
    url = wizard.path("neighbors") + "?poll=done"
    assert "if it is still empty" in client.get(url).text
    with db.connect(stack.path) as c:
        device(c, "core1", "192.0.2.1")
        heard(c, "core1", "Gi0/1", "sw9.example.net")
        c.commit()
    page = client.get(url).text
    assert "sw9" in page and "patchbay polled just now." in page
    assert "if it is still empty" not in page


def test_step_two_stops_calling_it_a_switch_once_something_is_there(client, stack):
    assert "The switch" in text(client.get(SWITCH).text)
    added(client)
    page = client.get(SWITCH).text
    assert 'id="h-step-2">' in page
    assert "The device" in text(page.split('id="h-step-2">')[1].split("</h4>")[0])


def test_a_tab_holds_its_hidden_words_inside_the_row_that_scrolls(client, stack):
    # a count on a tab has words for a screen reader only, placed absolutely.
    # Unless the link holds them, they widen the page at 390 px (#700)
    assert ".tabs a { padding: 0.3rem 0.1rem; color: var(--muted); position: relative;" \
        in client.get("/settings/logins").text


@pytest.fixture()
def https_port(tmp_path_factory):
    """A port that wants TLS, and hangs up on anything else."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()

    def serve():
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)      # no certificate: it needs none
        while True:
            try:
                peer, _ = listener.accept()
            except OSError:
                return
            try:
                context.wrap_socket(peer, server_side=True)
            except OSError:
                peer.close()

    threading.Thread(target=serve, daemon=True).start()
    yield listener.getsockname()[1]
    listener.close()


def test_http_on_an_https_port_suggests_https_and_sends_nothing_again(https_port):
    settings = dataclasses.replace(load_settings(read_db=False),
                                   unifi_url=f"http://127.0.0.1:{https_port}",
                                   unifi_user="viewer", unifi_pass="p")
    ok, said = source_check.run("unifi", settings)
    assert not ok and "start the address with https://" in said, said


TOMCAT = "Bad Request\nThis combination of host and port requires TLS."


@pytest.mark.parametrize("url, body, suggests", [
    ("http://192.0.2.1", TOMCAT, True),
    ("http://192.0.2.1", '{"meta": {"msg": "api.err.Invalid"}}', False),     # a wrong password
    ("https://192.0.2.1", TOMCAT, False)])
def test_a_400_suggests_https_only_when_it_says_so(url, body, suggests):
    request = httpx.Request("GET", url)
    error = httpx.HTTPStatusError("", request=request,
                                  response=httpx.Response(400, request=request, text=body))
    said = source_check.explain("unifi", error, "UniFi")
    assert ("https://" in said) is suggests
    assert ("refused the credential" in said) is not suggests


def test_your_own_librenms_leads_the_offers_when_the_stack_runs_no_engine():
    from patchbay import source_kinds, source_view

    kinds = [{"name": n, "title": n, "kind": k, "here": False} for n, k in
             (("opnsense", source_kinds.FIREWALL), ("librenms", source_kinds.MONITORING))]
    own = source_view.offers(kinds, stack_monitor=False)
    assert own[0]["kinds"][0]["name"] == "librenms" and own[0]["adds"].endswith("Start here.")
    stack = source_view.offers(kinds)
    assert stack[-1]["kinds"][0]["name"] == "librenms" and "Start here" not in stack[-1]["adds"]
    kinds[1]["here"] = True         # once it is added, nothing says to start with it
    assert all("Start here" not in o["adds"] for o in source_view.offers(kinds, stack_monitor=False))
