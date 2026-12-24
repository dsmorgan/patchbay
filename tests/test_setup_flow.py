"""Setup as one flow (#677, #679, #683): the steps stay in view, a mistake is
corrected where it shows, each thing is asked for once, and a healthy new
install shows no fault. The engine is a recording fake, and every name,
address, and secret is invented."""

import html
import json
import os
import re
import sqlite3

import httpx
import pytest

from patchbay import (attention, collectors, db, devices, login_view, managed, neighbors, source_check,
                      source_view, stack_health, wizard)
from patchbay.config import environment, load_settings
from patchbay.vault import Vault, key_file
from tests.page_forms import forms
from tests.test_devices import AUTH_PW, COMMUNITY, DEVICE, PRIV_PW, V3, engine, form_credential, signed_in  # noqa: F401
from tests.test_name_lookup import dns  # noqa: F401
from tests.test_neighbors import device, heard
from tests.test_wizard import CREDENTIAL, SAME, _state, client, stack  # noqa: F401

SWITCH = wizard.path("device")
NEIGHBORS = wizard.path("neighbors")
LOGIN_PW = "l0ginCANARY"
NO_SNMP = (400, "Could not connect to sw1.example.net using SNMP.")
NO_PING = (400, "Could not connect to sw1.example.net using ICMP.")


def text(page):
    """What a person reads: no tags, one space between words."""
    page = re.sub(r"<(script|style)\b.*?</\1>", " ", page, flags=re.S)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page)).split())


def step(page, n):
    """The heading of step `n`: (its classes, its words)."""
    m = re.search(rf'<h4 class="([^"]*)" id="h-step-{n}">(.*?)</h4>', page, re.S)
    assert m, f"step {n} isn't on the page"
    return m[1].split(), text(m[2])


def steps_done(page):
    return [n for n in (1, 2, 3) if "done" in step(page, n)[0]]


def credential(client, back=SWITCH, **changes):
    return client.post("/settings/devices/credential", headers=SAME,
                       data={**CREDENTIAL, "next": back, **changes})


def add(client, back=SWITCH, **data):
    return client.post("/settings/devices/add", headers=SAME,
                       data={"snmp": "switches", "next": back, **data})


def send(client, page, action, **changes):
    """The page's form with a main field, or its first one, as a browser sends it."""
    found = forms(page, action)
    form = next((f for f in found if "host" in f.fields), found[0])
    return client.post(action, headers=SAME, data=form.filled(None, **changes))


def added(client):
    credential(client)
    assert add(client, **DEVICE).status_code == 303


# --- the steps stay in view (#677) -----------------------------------------------------------

def test_every_step_stays_through_a_lookup_a_question_a_refusal_and_an_error(client, stack, dns):
    page = client.get(SWITCH).text
    assert steps_done(page) == [] and "now" in step(page, 1)[0]
    page = client.get(credential(client).headers["location"]).text
    assert steps_done(page) == [1] and "now" in step(page, 2)[0]
    assert "Saved the SNMP credential." in page
    lookup = add(client, host="sw1.example.net")
    question = add(client, host="sw1.example.net", name="other.example.net", address="192.0.2.77")
    error = add(client, host="not a name!")
    stack.refuse = NO_SNMP
    refusal = add(client, **DEVICE)
    for r, status in ((lookup, 200), (question, 409), (error, 400), (refusal, 502)):
        assert r.status_code == status and r.headers["cache-control"] == "no-store"
        assert steps_done(r.text) == [1], status
        assert "now" in step(r.text, 2)[0] and "done" in step(r.text, 1)[1]
        # what happened is in the step that it is about, not above the steps
        assert r.text.index('id="h-step-2"') < r.text.index('id="add-device"') < r.text.index('id="h-step-3"')
    assert "DNS gives 192.0.2.10" in text(lookup.text)
    assert "Which one is right?" in question.text
    assert 'role="alert"' in error.text and "Nothing was saved." in error.text


def test_a_refused_credential_stays_in_its_step_with_what_was_typed(client, stack):
    r = credential(client, community="", note="lab")
    assert r.status_code == 400 and steps_done(r.text) == []
    form = forms(r.text, "/settings/devices/credential")[0].filled()
    assert (form["name"], form["note"], form.get("community", "")) == ("switches", "lab", "")
    credential(client)
    r = credential(client)          # the same name again: the way to correct it is on the page
    assert r.status_code == 400 and "Change secret" in text(r.text)
    assert "Change the secret of switches" in r.text and COMMUNITY not in r.text


def test_the_screens_say_which_ones_are_done(client, stack):
    added(client)
    page = client.get("/settings").text
    left = re.search(r"The setup wizard has screens left: ([^.]*)\.", text(page))[1]
    assert "first switch" not in left and "neighbors" in left
    for name in ("neighbors",):
        client.post(wizard.path(name), headers=SAME, data={"go": "next"})
    left = re.search(r"The setup wizard has screens left: ([^.]*)\.", text(client.get("/settings").text))[1]
    assert "neighbors" not in left


# --- one login, once, with its model (#677, #683) -------------------------------------------

def test_setup_asks_for_the_backup_login_once_after_the_switch(client, stack):
    credential(client)
    page = client.get(SWITCH).text
    assert 'name="password"' not in page and "Add the switch first." in page
    page = client.get(add(client, **DEVICE).headers["location"]).text
    assert steps_done(page) == [1, 2] and "now" in step(page, 3)[0]
    assert page.count('name="password"') == 1
    form = forms(page, "/settings/logins")[0]
    assert form.filled()["model.sw1.example.net"] == "ios"
    r = send(client, page, "/settings/logins", user="backup", password=LOGIN_PW)
    assert r.status_code == 303 and r.headers["location"] == f"{SWITCH}?saved=login#logins"
    page = client.get(r.headers["location"]).text
    # done takes a backup (#682), which nothing here can tell of
    assert steps_done(page) == [1, 2] and "login saved" in step(page, 3)[1] and LOGIN_PW not in page
    assert "so the login waits for one" in text(page)       # this install has no such engine
    assert "within a minute" not in page
    with db.connect(stack.path) as c:
        doc = login_view.store.read(c).doc
    assert [(e["device"], e["model"]) for e in doc["device_logins"]] == [("sw1.example.net", "ios")]


def test_a_refused_login_stays_in_step_three_and_never_shows_the_password(client, stack):
    added(client)
    r = send(client, client.get(SWITCH).text, "/settings/logins", user="", password=LOGIN_PW)
    assert r.status_code == 400 and steps_done(r.text) == [1, 2]
    assert r.text.index('id="h-step-3"') < r.text.index('role="alert"')
    assert LOGIN_PW not in r.text and "Enter the password again" in r.text


@pytest.mark.parametrize("os_name,model", [("ios", "ios"), ("ironware", "ironware"), ("arista_eos", "eos"),
                                           ("powerconnect", ""), ("", ""), ("made-up", "")])
def test_the_model_comes_from_the_system_that_the_engine_found(engine, signed_in, monkeypatch, os_name, model):
    form_credential(signed_in, CREDENTIAL)
    monkeypatch.setattr(devices, "add", lambda *a: {"os": os_name, "hardware": "X1"})
    assert signed_in.post("/settings/devices/add", headers=SAME, data=DEVICE).status_code == 200
    page = signed_in.get("/settings/devices").text
    form = forms(page, "/settings/devices/edit")[0]
    assert form.filled().get("model", "") == model


def test_every_model_in_the_table_is_one_that_the_page_or_the_engine_knows():
    """The names are Oxidized 1.0.0's, the engine image's: each was looked up there."""
    known = set("aoscx aosw arubainstant asa comware cumulus dnos edgeos eos fabricos fortigate ftos ios "
                "iosxe iosxr ironware junos nos nxos opnsense os10 panos pfsense procurve routeros screenos "
                "slxos sros vrp vyos xos netgear tplink".split())
    assert set(login_view.MODEL_OF.values()) <= known
    assert "ironware" in login_view.MODELS
    # systems whose name covers products with different models are left to you
    assert not {"powerconnect", "edgeswitch", "ciscosb"} & set(login_view.MODEL_OF)


@pytest.mark.parametrize("state,said", [
    ("written", "Saved. The config backup engine tries the login within a minute or so, or later "
                "while other devices wait: it tries one at a time."),
    ("hand-written", "Saved, but patchbay doesn't write the config backup engine's files Because of this."),
    ("unreachable", "Saved, but patchbay doesn't write the config backup engine's files Because of this."),
    ("off", "so the login waits for one.")])
def test_the_saved_login_says_what_the_engine_does_with_it(client, stack, monkeypatch, state, said):
    from patchbay import config_backup
    added(client)
    monkeypatch.setattr(config_backup, "status",
                        lambda *a: config_backup.Status(state, "Because of this."))
    r = send(client, client.get(SWITCH).text, "/settings/logins", user="backup", password=LOGIN_PW)
    page = text(client.get(r.headers["location"]).text)
    assert said in page and ("within a minute or so" in page) == (state == "written")


def test_the_login_asks_for_the_model_before_the_password_is_sent(client, stack, monkeypatch):
    """A refusal costs the password, so the browser asks for a missing model first."""
    monkeypatch.setattr(devices, "add", lambda *a: {"os": "powerconnect", "hardware": "X1"})
    added(client)
    page = client.get(SWITCH).text
    box = re.search(r'<input[^>]*name="model\.sw1\.example\.net"[^>]*>', page)[0]
    assert " required" in box and 'value=""' in box
    form = forms(page, "/settings/logins")[0].filled()
    assert form["name"] == "backup"         # not the word of the SNMP credential


def test_a_model_that_two_kinds_of_sr_os_need_differently_is_left_to_you():
    assert "timos" not in login_view.MODEL_OF


# --- an error stands beside its field (#683) --------------------------------------------------

def wrong(page):
    """The box that has the error, and the error's words. No other alert repeats it."""
    boxes = re.findall(r'<(?:input|select)\b[^>]*aria-invalid="true"[^>]*>', page)
    assert len(boxes) == 1 and 'aria-describedby="field-why"' in boxes[0], boxes
    assert " autofocus" in boxes[0] and len(re.findall(r"<[^>]* autofocus", page)) == 1
    why = re.findall(r'<p [^>]*id="field-why" role="alert">(.*?)</p>', page, re.S)
    assert len(why) == 1 and page.count('role="alert"') == 1
    return re.search(r'name="([^"]+)"', boxes[0])[1], text(why[0])


@pytest.mark.parametrize("back", [SWITCH, ""])
def test_a_wrong_field_is_marked_and_has_the_focus(client, stack, back):
    def cred(**f):
        return wrong(credential(client, back, **f).text)

    def dev(**f):
        return wrong(add(client, back, **{**DEVICE, **f}).text)
    assert cred(name="a/b")[0] == "name"
    assert cred(community="")[0] == "community"
    credential(client)
    assert dev(name="not a name!")[0] == "name"
    assert dev(address="not an address")[0] == "host"       # the form's only field so far
    assert wrong(add(client, back, host="not a name!").text)[0] == "host"
    stack.refuse = NO_PING
    assert dev()[0] == "address"
    stack.refuse = NO_SNMP
    field, why = dev()
    assert field == "new_community" and "Nothing was saved." in why
    stack.refuse = None
    assert add(client, back, **DEVICE).status_code in (200, 303)
    assert dev(address="192.0.2.99")[0] == "name"
    assert dev(name="sw9.example.net")[0] == "address"


@pytest.mark.parametrize("change,field", [({"user": ""}, "user"),
                                          ({"name": ""}, "name"),
                                          ({"model.sw1.example.net": "bad model"}, "model.sw1.example.net")])
def test_a_refused_login_marks_its_field(client, stack, change, field):
    added(client)
    r = send(client, client.get(SWITCH).text, "/settings/logins",
             **{"user": "backup", "password": LOGIN_PW, **change})
    assert r.status_code == 400 and wrong(r.text)[0] == field and LOGIN_PW not in r.text


def test_a_duplicate_credential_opens_one_form(client, stack):
    credential(client)
    page = credential(client).text
    opened = [text(m) for m in re.findall(r"<details[^>]* open[^>]*><summary[^>]*>(.*?)</summary>", page, re.S)]
    assert opened == ["Change the secret of switches"]


# --- the page's script changes only what a lookup changes (#677) ------------------------------

def test_a_lookup_never_touches_a_box_that_you_type_in(client, stack, dns):
    """The script takes these parts from the answer and nothing else, so no secret is in one."""
    r = refused_add(client, stack)
    f = re.search(r'<form[^>]*data-auto.*?</form>', r.text, re.S)[0]
    parts = re.findall(r'data-part="?(\w+)', f)
    assert sorted(parts) == sorted(["ask", "look", "said", "picks", "marks", "both", "label", "public"])
    assert f.count('type="password"') == 1
    script = client.get(SWITCH).text.split('id="add-says"')[1]
    assert "input[type=password]" in script and "f.replaceWith" not in script


def test_a_canceled_request_is_no_server_error():
    """The page cancels a lookup when you type on: that isn't a fault to log (#677)."""
    import asyncio

    from fastapi import HTTPException, Request

    from patchbay import web

    async def gone():
        return {"type": "http.disconnect"}
    request = Request({"type": "http", "method": "POST", "headers": [], "path": "/"}, gone)
    with pytest.raises(HTTPException) as e:
        asyncio.run(web._bounded_body(request))
    assert e.value.status_code == 400


# --- two tabs, one credential (#683) ---------------------------------------------------------

def other_tab(client, secret):
    r = client.post("/settings/devices/credential/rotate", headers=SAME, data={
        "name": "switches", "step": "save", "community": secret})
    assert r.status_code == 200, text(r.text)


def in_settings(path):
    with db.connect(path) as c:
        doc = login_view.store.read(c).doc
    return [d["name"] for d in doc.get("devices", ())]


def saved_community(path):
    with db.connect(path) as c:
        stored = login_view.store.read(c)
    return login_view.store.snmp_secret(Vault(environment()), stored, "switches")["community"]


@pytest.mark.parametrize("fixing", [False, True])
def test_a_secret_that_another_tab_saved_during_the_add_isnt_taken_for_this_one(
        client, stack, monkeypatch, fixing):
    r = refused_add(client, stack)
    real = devices.add

    def meanwhile(*a):
        out = real(*a)
        other_tab(client, "0therCANARY")
        return out
    monkeypatch.setattr(devices, "add", meanwhile)
    r = send(client, r.text, "/settings/devices/add", **({"new_community": "m1neCANARY"} if fixing else {}))
    assert r.status_code == 409 and "CANARY" not in r.text
    assert "changed meanwhile, in another tab for example" in text(r.text)
    # the next poll reads the engine's list: before that, there is nothing to adopt
    assert "after the next poll" in text(r.text) and '<a href="/settings/devices">Open Devices</a>' in r.text
    # the engine has the device with the first secret, so patchbay doesn't list it under the second
    assert in_settings(stack.path) == [] and saved_community(stack.path) == "0therCANARY"


def test_a_new_secret_doesnt_replace_one_that_another_tab_just_saved(client, stack, monkeypatch):
    from patchbay import web
    r = refused_add(client, stack)
    real, done = web._unused_secret, []

    def meanwhile(request, name, given, was):
        if not done:
            done.append(1)
            other_tab(client, "0therCANARY")
        return real(request, name, given, was)
    monkeypatch.setattr(web, "_unused_secret", meanwhile)
    tried = len(stack.posts())
    r = send(client, r.text, "/settings/devices/add", new_community="m1neCANARY")
    assert r.status_code == 409 and "changed meanwhile" in text(r.text) and "CANARY" not in r.text
    assert saved_community(stack.path) == "0therCANARY" and len(stack.posts()) == tried


# --- a wrong community, corrected in place (#683) -------------------------------------------

def refused_add(client, stack, **data):
    credential(client)
    stack.refuse = NO_SNMP
    r = add(client, **{**DEVICE, **data})
    assert r.status_code == 502
    stack.refuse = None
    return r


def test_a_wrong_community_is_corrected_beside_the_error(client, stack):
    r = refused_add(client, stack)
    assert "New secret for switches" in r.text and COMMUNITY not in r.text
    r = send(client, r.text, "/settings/devices/add", new_community="r1ghtCANARY")
    assert r.status_code == 303 and "added=sw1.example.net" in r.headers["location"]
    assert [p["community"] for p in stack.posts()] == [COMMUNITY, "r1ghtCANARY"]
    page = client.get(r.headers["location"]).text
    assert "r1ghtCANARY" not in page and COMMUNITY not in page
    # it is the saved one from now on, encrypted
    assert add(client, name="sw2.example.net", address="192.0.2.11").status_code == 303
    assert stack.posts()[-1]["community"] == "r1ghtCANARY"
    with open(stack.path, "rb") as f:
        assert b"r1ghtCANARY" not in f.read()


def test_an_empty_new_secret_keeps_the_saved_one(client, stack):
    r = refused_add(client, stack)
    r = send(client, r.text, "/settings/devices/add")
    assert r.status_code == 303 and stack.posts()[-1]["community"] == COMMUNITY


def test_a_new_secret_that_fails_too_says_that_it_was_saved(client, stack):
    r = refused_add(client, stack)
    stack.refuse = NO_SNMP
    r = send(client, r.text, "/settings/devices/add", new_community="als0wrongCANARY")
    assert r.status_code == 502 and "als0wrongCANARY" not in r.text
    assert "patchbay saved the new secret of switches, and didn't add the device." in text(r.text)
    assert "Nothing was saved." not in text(r.text) and "New secret for switches" in r.text


def test_a_refusal_that_isnt_about_snmp_asks_for_no_secret(client, stack):
    credential(client)
    stack.refuse = NO_PING
    r = add(client, **DEVICE)
    assert r.status_code == 502 and "New secret for" not in r.text


def test_the_boxes_dont_change_a_secret_that_a_device_uses(client, stack):
    added(client)
    stack.refuse = (400, NO_SNMP[1].replace("sw1", "sw2"))
    other = {"name": "sw2.example.net", "address": "192.0.2.11"}
    r = add(client, **other)
    assert "New secret for" not in r.text and "Other devices use this SNMP credential." in r.text
    stack.refuse, before = None, len(stack.seen)
    r = add(client, **other, new_secret="switches", new_community="f0rgedCANARY")
    assert r.status_code == 409 and len(stack.seen) == before
    assert add(client, **other).status_code == 303
    assert stack.posts()[-1]["community"] == COMMUNITY


def test_a_new_secret_goes_only_to_the_credential_that_it_was_typed_for(client, stack):
    refused_add(client, stack)
    credential(client, name="other", community="0therCANARY")
    before = len(stack.seen)
    r = add(client, **{**DEVICE, "snmp": "other"}, new_secret="switches", new_community="r1ghtCANARY")
    assert r.status_code == 409 and len(stack.seen) == before and "r1ghtCANARY" not in r.text
    assert add(client, **{**DEVICE, "snmp": "other"}).status_code == 303
    assert stack.posts()[-1]["community"] == "0therCANARY"


def test_a_new_secret_waits_for_the_yes_to_an_internet_address(client, stack, dns):
    """Correcting a secret doesn't widen where one goes."""
    r = refused_add(client, stack)
    before = len(stack.seen)
    r = send(client, r.text, "/settings/devices/add", address="8.8.8.8", new_community="r1ghtCANARY")
    assert r.status_code == 409 and len(stack.seen) == before
    assert 'name="confirm_public"' in r.text and "r1ghtCANARY" not in r.text
    r = add(client, **DEVICE)       # and it wasn't saved: the old one still goes out
    assert stack.posts()[-1]["community"] == COMMUNITY


def v3_credential(client, **changes):
    r = client.post("/settings/devices/credential", headers=SAME,
                    data={**V3, "next": SWITCH, **changes})
    assert r.status_code == 303


def test_one_new_v3_password_keeps_the_other_as_saved(client, stack):
    """#695: also toward an internet address only after its yes."""
    v3_credential(client)
    stack.refuse = NO_SNMP
    r = add(client, **{**DEVICE, "snmp": "core"})
    assert r.status_code == 502 and "A password that you leave empty stays as saved." in text(r.text)
    stack.refuse, before = None, len(stack.seen)
    r2 = send(client, r.text, "/settings/devices/add", address="8.8.8.8",
              new_privacy_password="n3wprivCANARY")
    assert r2.status_code == 409 and 'name="confirm_public"' in r2.text and len(stack.seen) == before
    r = send(client, r.text, "/settings/devices/add", new_privacy_password="n3wprivCANARY")
    assert r.status_code == 303
    sent = stack.posts()[-1]
    assert (sent["authpass"], sent["cryptopass"]) == (AUTH_PW, "n3wprivCANARY")
    page = client.get(r.headers["location"]).text
    for secret in (AUTH_PW, PRIV_PW, "n3wprivCANARY"):
        assert secret not in r2.text + page


@pytest.mark.parametrize("gone", ["key", "secret"])
def test_one_new_v3_password_without_a_saved_other_is_refused(client, stack, gone):
    v3_credential(client)
    if gone == "key":
        os.unlink(key_file(environment()))
    else:
        with sqlite3.connect(stack.path) as c:
            c.execute("DELETE FROM snmp_secrets")
    r = add(client, **{**DEVICE, "snmp": "core"}, new_secret="core", new_auth_password="n3wauthCANARY")
    assert r.status_code == 409 and stack.seen == [] and "n3wauthCANARY" not in r.text
    assert "so enter each password." in text(r.text)
    assert gone == "secret" or wrong(r.text)[0] == "new_privacy_password"


# --- a device that says nothing about itself, and two with one name (#695) --------------------

def says_nothing(monkeypatch, stack):
    """The engine as LibreNMS 26.12 takes a device that answers only with an
    error: its hostname for a system name, and a generic system."""
    real = type(stack).__call__

    def answer(self, request):
        r = real(self, request)
        if request.method == "POST" and self.nothing:
            row = self.devices[json.loads(request.content)["hostname"]]
            row |= {"sysName": row["hostname"], "os": "generic", "hardware": None,
                    "sysDescr": "", "sysObjectID": ""}
            return httpx.Response(200, json={"status": "ok", "devices": [row]})
        return r
    monkeypatch.setattr(type(stack), "__call__", answer)
    monkeypatch.setattr(stack, "nothing", True, raising=False)


@pytest.mark.parametrize("back", [SWITCH, NEIGHBORS, ""])
def test_a_device_that_gives_no_name_and_no_type_isnt_a_success(client, stack, monkeypatch, back):
    v3_credential(client, level="noAuthNoPriv")
    says_nothing(monkeypatch, stack)
    r = add(client, back=back, **{**DEVICE, "snmp": "core"})
    page = client.get(r.headers["location"]).text if back else r.text
    said = text(page)
    assert "gave no system name and no type" in said and "core, noAuthNoPriv" in said
    assert "checked it over SNMP" not in said and "which monitors it by" not in said
    if back == SWITCH:
        assert steps_done(page) == [1] and "needs a look" in step(page, 2)[1]
        assert "Your first switch done" not in said
    assert "gave no system name and no type" in text(client.get("/settings/devices").text)
    assert "up to about an hour" in said
    # it is corrected from there: the deletion asks first, and the form comes back filled in
    if back:
        r = send(client, page, "/settings/devices/remove")
    else:       # on Settings, Edit picks another credential (#748), and the device stays
        assert re.search(r'<a class="lk" href="/settings/devices\?edit=[^"]+">Edit sw1', page)
        r = client.post("/settings/devices/remove", headers=SAME, data={
            "name": DEVICE["name"], "again": "yes"})
    assert r.status_code == 200 and "Delete sw1.example.net?" in r.text and stack.devices
    stack.nothing = False
    r = send(client, r.text, "/settings/devices/remove")
    assert r.status_code == 200 and not stack.devices and "Deleted sw1.example.net" in text(r.text)
    # it says what it had, also after a lookup, and takes another credential beside it
    for page in (r.text, client.post("/settings/devices/add", headers=SAME, data=next(
            f for f in forms(r.text, "/settings/devices/add")).filled(("do", "lookup"))).text):
        assert "Last time, with core: SNMP v3, user monitor, noAuthNoPriv, the device gave" in text(page)
        assert "The likely cause is the level of the SNMP credential core" in text(page)
        assert re.search(r'<option value="core" selected>core: SNMP v3[^<]*noAuthNoPriv', page)
        assert '<details class="adder" id="add-snmp" open>' in page and '<option value="v3" selected>' in page
    new = {"name": "better", "version": "v3", "user": "monitor", "level": "authPriv",
           "auth_password": AUTH_PW, "privacy_password": "short"}
    r = send(client, r.text, "/settings/devices/credential", **new)
    assert r.status_code == 400 and wrong(r.text)[0] == "privacy_password" and AUTH_PW not in r.text
    r = send(client, r.text, "/settings/devices/credential", **new | {"privacy_password": PRIV_PW})
    assert r.status_code == 200 and "Saved the SNMP credential better." in text(r.text)
    assert PRIV_PW not in r.text and re.search(r'<option value="better" selected>', r.text)
    sent = len(stack.posts())
    r = send(client, r.text, "/settings/devices/add")
    assert len(stack.posts()) == sent + 1 and stack.posts()[-1]["authlevel"] == "authPriv"
    assert (stack.posts()[-1]["hostname"], stack.posts()[-1]["overwrite_ip"]) == (
        DEVICE["name"], DEVICE["address"])
    page = client.get(r.headers["location"]).text if back else r.text
    assert "gave no system name" not in text(page) + text(client.get("/settings/devices").text)


def test_the_next_step_is_another_credential_until_one_would_fit(client, stack, monkeypatch):
    v3_credential(client, level="noAuthNoPriv")
    credential(client)          # a v2c one has no level that could fit
    says_nothing(monkeypatch, stack)
    add(client, **{**DEVICE, "snmp": "core"})
    main = r'<a class="go" href="([^"]+)">Add an SNMP credential</a>'
    setup, settings = client.get(SWITCH).text, client.get("/settings/devices").text
    assert '<button type="submit" class="lk">Delete it and add' in setup
    assert "Delete it and add" not in settings and "Then select Edit on the device" in text(settings)
    for page in (setup, settings):
        assert re.search(main, page)
        form = client.get(re.search(main, page)[1].partition("#")[0]).text
        assert '<details class="adder" id="add-snmp" open>' in form
        assert '<option value="v3" selected>' in form
    # from Settings, the save leads back to the device, which says the next step
    r = send(client, form, "/settings/devices/credential", name="better", user="monitor",
             auth_password=AUTH_PW, privacy_password=PRIV_PW)
    assert r.status_code == 303 and r.headers["location"].startswith("/settings/devices")
    page = client.get(r.headers["location"]).text
    assert not re.search(main, page) and "Select Edit on the device, and pick better." in text(page)
    assert '<button type="submit" class="go">Delete it and add' in client.get(SWITCH).text
    r = client.post("/settings/devices/remove", headers=SAME, data={
        "name": DEVICE["name"], "again": "yes", "confirmed": "yes"})
    assert re.search(r'<option value="better" selected>', r.text)


def test_a_deletion_says_what_happens_to_the_backup_login(client, stack):
    added(client)
    assert "config backup login" not in text(client.post(
        "/settings/devices/remove", headers=SAME, data={"name": DEVICE["name"]}).text)
    r = client.post("/settings/devices/login", headers=SAME, data={
        "device": DEVICE["name"], "login": login_view.NEW, "login_name": "backup",
        "login_user": "ro", "password": LOGIN_PW, "model": "ios", "next": SWITCH})
    assert r.status_code == 303, text(r.text)
    ask = {"name": DEVICE["name"], "again": "yes", "next": SWITCH}
    r = client.post("/settings/devices/remove", headers=SAME, data=ask)
    assert "The device also loses its config backup login, backup" in text(r.text)
    assert "The login itself stays saved" in text(r.text)
    r = client.post("/settings/devices/remove", headers=SAME, data={**ask, "confirmed": "yes"})
    assert "The config backup login backup is still saved: give it to the device again." in text(r.text)
    assert LOGIN_PW not in r.text


def test_the_overview_says_that_a_device_gives_no_details(client, stack, monkeypatch):
    with db.connect(stack.path) as c:
        for name in ("sw1", "nas1"):
            db.upsert_device(c, name=name, source="librenms", status="up")
        db.save_raw(c, source="librenms", endpoint="devices", payload=[
            {"hostname": "sw1", "sysName": "sw1", "os": "generic"},
            {"hostname": "nas1", "sysName": "nas1", "os": "dsm"}])
        c.commit()
    page = client.get("/").text
    assert text(page).count("up · gives no details over SNMP") == 1      # also right for "down"
    assert "gives no details" in page.split("/device/sw1")[1].split("</tr>")[0]


def test_a_community_that_reads_too_little_is_corrected_on_the_same_form(client, stack, monkeypatch):
    credential(client)
    says_nothing(monkeypatch, stack)
    page = client.get(add(client, **DEVICE).headers["location"]).text
    assert "the community of the SNMP credential switches" in text(page)
    r = client.post("/settings/devices/remove", headers=SAME, data={
        "name": DEVICE["name"], "again": "yes", "confirmed": "yes", "next": SWITCH})
    r = send(client, r.text, "/settings/devices/add", new_community="r1ghtCANARY")
    assert r.status_code == 303 and stack.posts()[-1]["community"] == "r1ghtCANARY"


def test_a_corrected_device_isnt_judged_by_the_list_from_before(client, stack, monkeypatch):
    credential(client)
    says_nothing(monkeypatch, stack)
    add(client, **DEVICE)
    with db.connect(stack.path) as c:       # a poll lists it, still without a name
        now = db.now()
        monkeypatch.setattr(db, "now", lambda: now + 600)
        db.save_raw(c, source="librenms", endpoint="devices", payload=list(stack.devices.values()))
        c.commit()
    assert "gave no system name" in text(client.get(SWITCH).text)
    client.post("/settings/devices/remove", headers=SAME, data={"name": DEVICE["name"], "confirmed": "yes"})
    stack.nothing = False
    monkeypatch.setattr(db, "now", lambda: now + 660)
    add(client, **DEVICE)
    page = text(client.get(SWITCH).text)
    assert "gave no system name" not in page and "added · ios · WS-C2960" in page


@pytest.mark.parametrize("row,nothing", [
    ({}, True), ({"sysName": None}, True), ({"sysName": "SW1.example.net."}, True),
    ({"sysName": "switch"}, False), ({"os": "ios"}, False), ({"hardware": "X1"}, False),
    ({"sysDescr": "Some Switch 1.0"}, False), ({"sysObjectID": ".1.3.6.1.4.1.8072"}, False),
    ({"os": None}, False),      # an answer without a system says nothing either way
])
def test_a_device_that_gives_little_isnt_one_that_gives_nothing(row, nothing):
    assert devices.gave_nothing({"hostname": "sw1.example.net", "sysName": "sw1.example.net",
                                 "os": "generic", **row}) is nothing


def test_a_second_device_with_one_system_name_says_which_has_it(client, stack, monkeypatch):
    added(client)
    real = type(stack).__call__

    def answer(self, request):
        if request.method == "POST":
            self.seen.append(request)
            return httpx.Response(400, json={"status": "error", "message": (
                "Already have device sw2.example.net due to duplicate sysName: SW1")})
        return real(self, request)
    monkeypatch.setattr(type(stack), "__call__", answer)
    r = add(client, name="sw2.example.net", address="192.0.2.11")
    said = text(r.text)
    assert r.status_code == 502 and "duplicate sysName" not in said
    assert "The device at 192.0.2.11 calls itself SW1, and so does sw1.example.net," in said
    assert "Change the system name (the hostname setting) on 192.0.2.11" in said
    assert 'value="192.0.2.11"' in r.text       # it is added again from the same form
    # a list that doesn't come changes only the name, and a secret in the engine's text is hidden
    def no_list(self, request):
        if request.method == "GET":
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(400, json={"status": "error", "message": (
            f"Already have device sw2.example.net due to duplicate sysName: {COMMUNITY}")})
    monkeypatch.setattr(type(stack), "__call__", no_list)
    r = add(client, name="sw2.example.net", address="192.0.2.11")
    assert "calls itself •••, and so does another device," in text(r.text) and COMMUNITY not in r.text


def test_the_v3_form_starts_at_the_most_secure_level(client, stack):
    form = next(f for f in re.findall(r"<form.*?</form>", client.get(SWITCH).text, re.S)
                if 'name="level"' in f)
    level = re.search(r'<select name="level">(.*?)</select>', form, re.S)[1]
    assert re.findall(r'value="(\w+)"', level) == ["authPriv", "authNoPriv", "noAuthNoPriv"]
    assert "selected" not in level          # so a browser takes the first
    v3_credential(client, level="noAuthNoPriv")
    assert "noAuthNoPriv" in text(client.get(SWITCH).text.split('id="add-snmp"')[0])     # and stays


def test_change_secret_in_setup_answers_on_the_screen(client, stack):
    credential(client)
    r = client.post("/settings/devices/credential/rotate", headers=SAME, data={
        "name": "switches", "step": "save", "community": "r1ghtCANARY", "next": SWITCH})
    assert r.status_code == 200 and steps_done(r.text) == [1]
    assert "Saved the new secret of switches." in text(r.text) and "r1ghtCANARY" not in r.text


# --- what happened after an add (#683) --------------------------------------------------------

def listed(conn, *names, at):
    conn.execute("INSERT INTO raw_payloads (source, endpoint, fetched_at, payload) VALUES (?, ?, ?, ?)",
                 ("librenms", "devices", at, json.dumps([
                     {"hostname": n, "os": "ios", "status": 1, "device_id": i}
                     for i, n in enumerate(names, 1)])))
    conn.commit()


def test_a_device_just_added_isnt_missing_until_a_later_list_lacks_it(client, stack):
    with db.connect(stack.path) as c:
        listed(c, "old.example.net", at=db.now() - 60)      # a list from before the add
    added(client)
    for where in (SWITCH, "/settings/devices"):
        page = text(client.get(where).text)
        assert "added · ios · WS-C2960" in page and "not there yet" not in page
    with db.connect(stack.path) as c:
        listed(c, "old.example.net", at=db.now() + devices.LIST_LAG_S + 5)
    assert "not there yet" in text(client.get("/settings/devices").text)


def test_a_device_that_the_engine_never_polls_stops_saying_added(client, stack, monkeypatch):
    added(client)
    with db.connect(stack.path) as c:
        c.execute("INSERT INTO raw_payloads (source, endpoint, fetched_at, payload) VALUES (?, ?, ?, ?)",
                  ("librenms", "devices", db.now() + devices.LIST_LAG_S + 5, json.dumps([
                      {"hostname": "sw1.example.net", "os": "ios", "status": 0, "device_id": 1,
                       "last_polled": None}])))
        c.commit()
    page = text(client.get("/settings/devices").text)
    assert "added · ios" in page and "not polled yet" not in page
    now = db.now() + stack_health.FIRST_POLL_GRACE + 1
    monkeypatch.setattr(db, "now", lambda: now)
    for where in ("/settings/devices", SWITCH):
        page = text(client.get(where).text)
        assert "not polled yet see Ops · ios" in page and "added · ios" not in page


def test_the_added_line_names_only_a_device_on_the_list(client, stack):
    added(client)
    page = client.get(f"{SWITCH}?added=call+this+number").text
    assert "call this number" not in page and "The monitoring engine checked it" not in page


def test_a_key_file_that_fails_during_the_add_doesnt_say_that_nothing_was_saved(engine, signed_in, monkeypatch):
    form_credential(signed_in, CREDENTIAL)
    real = devices.add

    def then_break(*a):
        found = real(*a)
        with open(key_file(environment()), "w") as f:
            f.write("not a key")
        return found
    monkeypatch.setattr(devices, "add", then_break)
    r = signed_in.post("/settings/devices/add", headers=SAME, data={
        **DEVICE, "login": login_view.NEW, "login_name": "core", "login_user": "backup",
        "password": LOGIN_PW, "model": "ios"})
    page = text(r.text)
    assert "Added sw1.example.net" in page and "Its config backup login wasn't saved" in page
    assert "Nothing was saved" not in page and LOGIN_PW not in r.text


# --- the neighbors (#683) ---------------------------------------------------------------------

def test_a_refused_neighbor_can_be_dismissed_on_the_spot(client, stack):
    credential(client)
    with db.connect(stack.path) as c:
        device(c, "core1", "192.0.2.1")
        heard(c, "core1", "Gi0/1", "sw9.example.net")
        c.commit()
    stack.refuse = (400, NO_SNMP[1].replace("sw1", "sw9"))
    r = add(client, NEIGHBORS, name="sw9.example.net", address="192.0.2.9", neighbor="sw9",
            neighbor_name="sw9.example.net")
    assert r.status_code == 502 and 'id="h-adding"' in r.text
    assert "New secret for switches" in r.text
    dismiss = next(f for f in forms(r.text, "/settings/devices/neighbors/dismiss")
                   if "key" in f.fields)
    assert 'form="dismiss-typed"' in r.text
    r = client.post("/settings/devices/neighbors/dismiss", headers=SAME, data=dismiss.fields)
    assert r.status_code == 303 and r.headers["location"].startswith(NEIGHBORS)
    with db.connect(stack.path) as c:
        assert neighbors.suggestions(c, ())["shown"] == []


def test_an_empty_list_says_why(tmp_path):
    with db.connect(str(tmp_path / "t.db")) as c:
        db.init(c)
        assert neighbors.page(c, {})["empty"] == "unread"
        device(c, "core1", "192.0.2.1", Gi0_1={})
        assert neighbors.page(c, {})["empty"] == "silent"
        device(c, "sw2", "192.0.2.2")
        heard(c, "core1", "Gi0/1", "sw2")
        assert neighbors.page(c, {})["empty"] == "known"


def test_the_neighbors_screen_before_any_switch_was_read(client, stack):
    page = text(client.get(NEIGHBORS).text)
    assert "None yet: patchbay hasn't read a switch." in page and "knows every" not in page


def test_while_the_engine_starts_the_neighbors_screen_says_so(client, stack):
    (stack.link / managed.MONITOR_FILE).unlink()
    page = text(client.get(NEIGHBORS).text)
    assert "The monitoring engine is still starting" in page
    assert "the stack doesn't run your monitoring engine" not in page
    assert "This page shows it by itself." in page


def test_only_the_starting_screens_look_again_by_themselves(client, stack):
    again = "the engine is still starting: show the page again"
    assert not [p for p in (SWITCH, NEIGHBORS) if again in client.get(p).text]
    (stack.link / managed.MONITOR_FILE).unlink()
    assert all(again in client.get(p).text for p in (SWITCH, NEIGHBORS))


# --- a healthy new install, and a real fault (#683) --------------------------------------------

def installed(path, ago):
    with sqlite3.connect(path) as c:
        c.execute("UPDATE app_state SET value = ? WHERE key = ?",
                  (json.dumps(db.now() - ago), wizard.INSTALLED))


@pytest.mark.parametrize("ago,fault", [(60, False), (wizard.GRACE_S - 30, False), (wizard.GRACE_S + 5, True)])
def test_an_engine_without_a_link_file_is_a_fault_after_the_grace(client, stack, ago, fault):
    (stack.link / managed.MONITOR_FILE).unlink()
    installed(stack.path, ago)
    found = next(m for m in load_settings().managed if m.role == "monitor")
    assert found.state == "waiting" and found.starting is not fault
    assert bool([w for w in managed.warnings(load_settings().managed)]) is fault
    row = next(r for r in stack_health.rows(load_settings(), None, probe=False) if r["role"] == "monitor")
    assert ("hasn't written its link file" in json.dumps(row)) is fault
    for where in ("/", "/ops", SWITCH, wizard.path("finish"), "/settings/sources"):
        assert ("hasn't written its link file" in text(client.get(where).text)) <= fault, where
    assert ("hasn't written its link file" in text(client.get(wizard.path("finish")).text)) is fault


def test_a_link_file_that_cant_be_read_is_a_fault_at_once(client, stack):
    (stack.link / managed.MONITOR_FILE).write_text("not JSON")
    found = next(m for m in load_settings().managed if m.role == "monitor")
    assert found.state == "waiting" and not found.starting


def test_an_upgraded_install_has_no_grace(client, stack):
    with sqlite3.connect(stack.path) as c:
        c.execute("DELETE FROM app_state WHERE key = ?", (wizard.INSTALLED,))
    (stack.link / managed.MONITOR_FILE).unlink()
    assert not any(m.starting for m in load_settings().managed)


def test_a_restore_ends_the_grace(client, stack):
    assert wizard.INSTALLED in _state(stack.path)
    with db.connect(stack.path) as c:
        wizard.clear(c)
        c.commit()
    assert wizard.INSTALLED not in _state(stack.path)


@pytest.mark.parametrize("raw", ["", "null", "true", '"x"', "{", "[]", "NaN"])
def test_a_time_that_isnt_one_gives_no_grace(raw):
    assert not wizard.starting(wizard.installed_at(raw))


def test_a_clock_that_went_back_gives_no_grace():
    assert not wizard.starting(1000.0, 900.0)
    assert wizard.starting(1000.0, 1000.0) and not wizard.starting(1000.0, 1000.0 + wizard.GRACE_S)


class _Two:
    unusable, incomplete = {}, {}


@pytest.fixture()
def two(monkeypatch, tmp_path):
    """A database, and settings that configure the sources `a` and `b`."""
    monkeypatch.setattr(attention, "configured_sources", lambda s: ["a", "b"])
    with db.connect(str(tmp_path / "t.db")) as c:
        db.init(c)
        yield c


def never(conn, settings=None):
    return sorted(n for n, f in attention.source_freshness(conn, settings or _Two()).items()
                  if f.age_minutes is None)


def polled(conn, ago, tried):
    db.set_state(conn, "last_poll", json.dumps({"ts": db.now() - ago, "lines": [], "complete": True}))
    if tried is not None:
        db.save_configured_sources(conn, tried)


def test_a_source_that_no_poll_tried_isnt_never_collected_yet(two):
    polled(two, 60, ["a"])
    assert never(two) == ["a"]          # a was tried and has nothing: a fault. b waits
    polled(two, 60, ["a", "b"])
    assert never(two) == ["a", "b"]
    polled(two, attention.STALE_MIN * 60 + 60, ["a"])
    assert never(two) == ["a", "b"]     # the poller stopped, so b's turn never comes
    polled(two, 60, ["a"])
    broken = _Two()
    broken.unusable = {"b": "its credential can't be read"}
    assert never(two, broken) == ["a", "b"]


def test_before_the_first_poll_the_grace_decides(two):
    assert never(two) == ["a", "b"]                 # not a new install: said at once
    for ago, want in ((60, []), (wizard.GRACE_S + 5, ["a", "b"])):
        db.set_state(two, wizard.INSTALLED, json.dumps(db.now() - ago))
        assert never(two) == want


@pytest.mark.parametrize("since,level", [
    (30, "waiting"), (stack_health.FIRST_POLL_GRACE - 1, "waiting"),
    (stack_health.FIRST_POLL_GRACE + 1, "warn"), (None, "warn")])
def test_the_engines_first_poll_of_a_device_has_a_grace(client, stack, monkeypatch, since, level):
    import httpx

    def api(request):
        if request.url.path.endswith("/system"):
            return httpx.Response(200, json={"system": [{"local_ver": "26.11.0"}]})
        return httpx.Response(200, json={"devices": [{"hostname": "sw1", "last_polled": None}]})
    monkeypatch.setattr(stack_health, "_client", lambda settings, *a, **k: httpx.Client(
        transport=httpx.MockTransport(api), base_url="http://monitor:8000"))
    now = 1_000_000.0
    out = stack_health._monitor(load_settings(), now, None if since is None else now - since)
    part = next(p for p in out["parts"] if p["name"] == "Poller")
    assert part["state"] == level


def test_the_overview_of_a_new_install_says_what_to_do_next(client, stack):
    page = text(client.get("/").text)
    assert "has no switch to read yet" in page and "Configuration that needs a fix" not in page
    added(client)
    assert "is reading your switch for the first time" in text(client.get("/").text)
    # polled, and LibreNMS doesn't class it as network gear (#681): it is listed, and nothing waits
    with db.connect(stack.path) as c:
        c.execute("INSERT INTO devices (name, source, status, last_seen) "
                  "VALUES ('sw1.example.net', 'librenms', 'up', ?)", (db.now(),))
        c.commit()
    body = client.get("/").text
    assert '<details class="others" id="other" open>' in body and 'href="/device/sw1.example.net"' in body
    assert "Nothing to show yet" not in body and "for the first time" not in body


# --- sources (#679) ------------------------------------------------------------------------------

def test_setup_offers_sources_by_what_they_are(client, stack):
    page = client.get(wizard.path("finish")).text
    offers = {text(t): re.findall(r'aria-label="Add ([^"]+)"', body) for t, body in re.findall(
        r'<div class="offer"><h4[^>]*>(.*?)</h4>(.*?)</div>', page, re.S)}
    assert {"Firewall", "Wireless controller", "Hypervisor", "IP address management"} <= set(offers)
    assert "OPNsense" in " ".join(offers["Firewall"]) and "UniFi" in " ".join(offers["Wireless controller"])
    assert "You can skip this, and add them later" in text(page)
    # each built-in kind that isn't set up is offered once, and none has no role
    kinds = [{"name": n, "title": s.title, "here": False,
              "kind": source_view.source_kinds.kind_of(collectors.all_collectors()[n])}
             for n, s in source_view.SOURCES.items()]
    offered = [k["name"] for o in source_view.offers(kinds) for k in o["kinds"]]
    assert sorted(offered) == sorted(source_view.SOURCES)
    by_title = {o["title"]: [k["name"] for k in o["kinds"]] for o in source_view.offers(kinds)}
    assert by_title.get("Other") in (None, ["grafana"])


def test_buttons_that_need_a_script_are_hidden_without_one(client, stack):
    page = client.get(wizard.path("finish")).text
    assert re.search(r"<noscript><style>[^<]*\.offer button[^<]*display: none", page)


def test_setup_leaves_out_healthy_engines_and_settings_keeps_them(client, stack):
    def named(where):       # the table of the stack's engines
        return "Monitoring engine" in client.get(where).text
    assert not named(wizard.path("finish"))
    assert named("/settings/sources")
    assert 'aria-label="Add LibreNMS"' not in client.get(wizard.path("finish")).text
    (stack.link / managed.MONITOR_FILE).unlink()        # still starting: no problem yet
    assert not named(wizard.path("finish"))
    assert 'aria-label="Add LibreNMS"' not in client.get(wizard.path("finish")).text
    installed(stack.path, wizard.GRACE_S + 5)
    assert "hasn't written its link file" in text(client.get(wizard.path("finish")).text)


def test_a_plugin_is_offered_under_its_role_or_as_other():
    kinds = [{"name": "p1", "title": "Plug One", "kind": "firewall", "here": False},
             {"name": "p2", "title": "Plug Two", "kind": "other", "here": False},
             {"name": "p3", "title": "Plug Three", "kind": "ipam", "here": True}]
    assert [(o["title"], [k["title"] for k in o["kinds"]]) for o in source_view.offers(kinds)] == [
        ("Firewall", ["Plug One"]), ("Other", ["Plug Two"])]


def test_a_certificate_refusal_names_the_choices_with_the_ca_file_first():
    import ssl

    import httpx
    e = httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] self-signed certificate")
    e.__cause__ = ssl.SSLCertVerificationError("self-signed certificate")
    said = source_check.explain("opnsense", e, "OPNsense")
    assert said.index("on, with a CA file") < said.index("off: accept any certificate")
    assert "Check the address and the port" in source_check._late()


@pytest.mark.parametrize("link,held", [(None, True), ("not JSON", False)])
def test_a_starting_engine_takes_no_source_of_yours(client, stack, link, held):
    """#755: one that is still starting is the stack's too. One whose link file
    can't be read may be one that you are replacing."""
    (stack.link / managed.MONITOR_FILE).unlink()
    if link:
        (stack.link / managed.MONITOR_FILE).write_text(link)
    page = client.get("/settings/sources").text
    assert ('<option value="librenms" data-note="The stack already runs LibreNMS, so there is '
            'nothing to add.">' in page) is held
    r = client.post("/settings/source", headers=SAME, json={"source": "librenms", "id": None, "inputs": {
        "address": "https://librenms.example.net", "token": "FAKE-t", "verify": ""}})
    assert (r.status_code, "The stack already runs LibreNMS" in r.text) == ((400, True) if held else (200, False))
