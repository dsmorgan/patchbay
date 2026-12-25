"""Where a config backup login's password goes, and the yes that an address on
the internet takes first (#673). Each path that can save a password is driven
through the forms that its pages draw, and what counts is which devices the
password is encrypted for. Every name and address is invented (RFC 5737)."""

import ast
import pathlib

import pytest

from patchbay import db, devices, login_view, settings_store as store, wizard
from patchbay.config import environment, load_settings
from tests.page_forms import forms
from tests.test_devices import (  # noqa: F401
    SAME, V2C, engine, form_credential, signed_in, stored)
from tests.test_name_lookup import dns, internet, tried  # noqa: F401

ADD, EDIT, LOGINS = "/settings/devices/add", "/settings/devices/edit", "/settings/logins"
SETUP_LOGIN = "/settings/devices/login"
SETUP = "/setup/wizard/device"
E1, E2, IN1 = ["e1", "203.0.113.7"], ["e2", "203.0.113.8"], ["in1", "192.0.2.5"]
NEW = ["sw1.example.net", "192.0.2.10"]     # what DNS gives for the device that is added
PASSWORD = "loginCANARYpass"
# the page, the form's action, the device or login that it is for, and where `bk`'s password goes
PATHS = {
    "edit an internet device": ("/settings/devices", EDIT, "e1", [E1, E2]),
    # Give it a login, without a script
    "edit an inside device": ("/settings/devices?edit=in1&give=login", EDIT, "in1", [E1, E2, IN1]),
    "add on Settings": ("/settings/devices", ADD, NEW[0], [E1, E2, NEW]),
    # setup asks for a login once, after the switch is there (#677)
    "a device in setup": (SETUP, SETUP_LOGIN, "in1", [E1, E2, IN1]),
    "logins on Settings": ("/settings/logins", LOGINS, "bk", [E1, E2]),
    "logins in setup": (SETUP, LOGINS, "bk", [E1, E2]),
}


@pytest.fixture()
def client(engine, signed_in, dns, internet):
    form_credential(signed_in, V2C)
    for name, address in (E1, E2, IN1):
        r = signed_in.post(ADD, headers=SAME, data={
            "name": name, "address": address, "snmp": "switches", "confirm_public": address})
        assert "Device added" in r.text
    with db.connect(load_settings().db_path) as conn:
        wizard.mark_new(conn)
        conn.commit()
    engine.seen.clear()
    send(signed_in, "/settings/logins", LOGINS, "", name="aa", user="ro")     # listed first
    return signed_in


def form_of(html, action, who):
    """The page's form for `who`: a device, a login's name, or "" for a new login."""
    field = {EDIT: "device", SETUP_LOGIN: "device", LOGINS: "old", ADD: "snmp"}[action]
    return next(f for f in reversed(forms(html, action))
                if action == ADD and "host" in f.fields or action != ADD and f.fields.get(field) == who)


def send(client, page, action, who, **changes):
    """`page`, a path or the HTML that came back: the form for `who`, filled in and posted."""
    html = client.get(page).text if page.startswith("/") else page
    return client.post(action, data=form_of(html, action, who).filled(**changes), headers=SAME,
                       follow_redirects=False)


def share(client, *targets, login="bk", **more):
    """A login that these devices use, through the Logins form. Without a password."""
    r = send(client, "/settings/logins", LOGINS, "", name=login, user="ro",
             device=[n for n, _ in targets], **{f"model.{n}": "ios" for n, _ in targets},
             confirm_public=[a for _, a in targets if a.startswith("203.")], **more)
    assert r.status_code == 303, r.text


def imported(edit):
    """A change that no form made, as an import's: it gives a device a login without a yes."""
    with db.connect(load_settings().db_path) as conn:
        store.change_logins(conn, environment(), "import", lambda doc, saved: (edit(doc), {}))


def give(doc, device, login="bk"):
    return {**doc, "device_logins": [*doc.get("device_logins", ()), {
        "device": device, "login": login, "model": "ios"}]}


def sealed():
    """Each saved password: the devices that it was encrypted for."""
    return {name: store.open_login_all(store.Vault(environment()), name, secret[0])[0]
            for name, secret in stored().login_secrets.items()}


def opened(client, path, script, login="bk"):
    """The form of `path`, with the login picked: by the page's script, or without one, as the
    page drew it. What else to fill in, too."""
    page, action, who, _ = PATHS[path]
    html = client.get(page).text
    if action == LOGINS:
        return form_of(html, action, who), {"password": PASSWORD}
    if action == ADD:
        # what DNS gives comes first, and without a script the login's boxes come with it
        html = send(client, html, ADD, who, host=who, **({} if script else {"login": login})).text
    form = form_of(html, action, who)
    more = {"password": PASSWORD, "model": "ios"}
    if script:
        return form.pick_login(login), more
    return form, {**more, "login": login}


def saved(r):
    return r.status_code == 303 or "Device added" in r.text


@pytest.mark.parametrize("script", [True, False], ids=["script", "no-script"])
@pytest.mark.parametrize("path", PATHS)
def test_a_first_password_takes_a_yes_for_every_internet_address_it_goes_to(
        client, engine, path, script):
    _, action, who, goes = PATHS[path]
    share(client, E1, E2)
    form, typed = opened(client, path, script)

    def press(**changes):
        return client.post(action, data=form.filled(**changes), headers=SAME, follow_redirects=False)
    r = press(**typed)
    assert r.status_code in (400, 409) and sealed() == {} and tried(engine) == []
    assert "e1 at 203.0.113.7 and e2 at 203.0.113.8 are on the internet" in r.text
    # the rest is done from that page alone, as often as it takes
    again = {"password": PASSWORD}
    for ticked, missing in (([], None), (["203.0.113.7"], "e2 at 203.0.113.8 is on")):
        assert PASSWORD not in r.text and "assword again" in r.text
        form = form_of(r.text, action, who)
        assert form.boxes["confirm_public"] == ["203.0.113.7", "203.0.113.8"]
        assert form.fields.get("confirm_public", []) == ticked      # a yes stays
        assert missing is None or missing in r.text and "e1 at 203.0.113.7 is" not in r.text
        r = press(**again, confirm_public=[*ticked, "203.0.113.8" if ticked else "203.0.113.7"])
        assert saved(r) == bool(ticked), r.text
    assert sealed() == {"bk": sorted(goes)}
    assert tried(engine) == ([tuple(NEW)] if action == ADD else [])


@pytest.mark.parametrize("path,script", [
    *((path, True) for path in PATHS),
    # without a script, a page has the boxes of the login that it was drawn for
    *((path, False) for path in PATHS if path not in ("edit an inside device", "a device in setup"))])
def test_the_boxes_are_there_before_the_first_try(client, path, script):
    _, action, _, goes = PATHS[path]
    share(client, E1, E2)
    form, typed = opened(client, path, script)
    r = client.post(action, headers=SAME, follow_redirects=False, data=form.filled(
        **typed, confirm_public=["203.0.113.7", "203.0.113.8"]))
    assert saved(r) and sealed() == {"bk": sorted(goes)}


@pytest.mark.parametrize("script", [True, False], ids=["script", "no-script"])
@pytest.mark.parametrize("path", ["edit an inside device", "add on Settings", "a device in setup"])
def test_an_inside_device_that_joins_a_login_for_an_internet_device(client, engine, path, script):
    _, action, who, _ = PATHS[path]
    share(client, E1)
    form, typed = opened(client, path, script)
    r = client.post(action, data=form.filled(**typed), headers=SAME, follow_redirects=False)
    assert r.status_code in (400, 409) and sealed() == {} and tried(engine) == []
    assert "e1 at 203.0.113.7 is on the internet" in r.text
    form = form_of(r.text, action, who)
    assert form.boxes["confirm_public"] == ["203.0.113.7"]
    r = client.post(action, headers=SAME, follow_redirects=False, data=form.filled(
        password=PASSWORD, confirm_public="203.0.113.7"))
    assert saved(r) and sealed() == {"bk": sorted([E1, NEW if action == ADD else IN1])}


@pytest.mark.parametrize("script", [True, False], ids=["script", "no-script"])
@pytest.mark.parametrize("path", PATHS)
def test_a_saved_password_asks_only_where_this_form_sends_it(client, path, script):
    """An import gave `bk` to e1, which waits for the password. A device's form sends the saved
    password to that device alone, with nothing to enter (#746), and a password entered on the
    login's own form goes to all of them."""
    page, action, who, _ = PATHS[path]
    share(client, E2, login="bk", password=PASSWORD)
    imported(lambda doc: give(doc, "e1"))
    form, typed = opened(client, path, script)
    entered = {"password": PASSWORD} if action == LOGINS else {}
    typed = {**{k: v for k, v in typed.items() if k != "password"}, **entered}
    r = client.post(action, data=form.filled(**typed), headers=SAME, follow_redirects=False)
    if who == "in1" or action == ADD:
        assert "confirm_public" not in form.boxes
        assert saved(r) and sealed() == {"bk": sorted([E2, IN1 if who == "in1" else NEW])}
        return
    assert r.status_code == 400 and "e1 at 203.0.113.7 is on the internet" in r.text
    assert sealed() == {"bk": [E2]}
    form = form_of(r.text, action, who)
    assert form.boxes["confirm_public"] == ["203.0.113.7"]
    r = client.post(action, headers=SAME, follow_redirects=False, data=form.filled(
        **entered, confirm_public="203.0.113.7"))
    assert saved(r) and sealed() == {"bk": [E1, E2]}


@pytest.mark.parametrize("page,device", [("/settings/devices?edit=e1&give=login", "e1"), (SETUP, "e2")])
def test_a_saved_password_takes_a_yes_for_an_internet_device(client, page, device):
    """The login is picked without a script: the refused save has the box."""
    share(client, IN1, password=PASSWORD)
    address = dict([E1, E2])[device]
    action = SETUP_LOGIN if page == SETUP else EDIT
    form = form_of(client.get(page).text, action, device)
    assert form.fields["login"] == "aa"
    r = client.post(action, data=form.filled(login="bk", model="ios"), headers=SAME)
    assert r.status_code == 400 and f"{device} at {address} is on the internet" in r.text
    assert sealed() == {"bk": [IN1]} and PASSWORD not in r.text
    form = form_of(r.text, action, device)
    assert form.boxes["confirm_public"] == [address] and "password" not in form.fields
    assert saved(client.post(action, data=form.filled(confirm_public=address), headers=SAME,
                             follow_redirects=False))
    assert sealed() == {"bk": sorted([IN1, [device, address]])}
    # with the script, the box is there from the start
    form = form_of(client.get("/settings/devices").text, EDIT, "e1" if device == "e2" else "e2")
    assert form.pick_login("bk").boxes["confirm_public"] and "password" not in form.fields


def test_a_device_that_moves_to_an_internet_address_takes_a_yes(client):
    """An import moved it: it waits, and neither its form nor another change sends the password
    there without the yes for that address."""
    share(client, IN1, password=PASSWORD)
    old = client.get("/settings/devices").text
    with db.connect(load_settings().db_path) as conn:
        store.change_devices(conn, environment(), "import", lambda doc: {
            **doc, "devices": [d for d in doc["devices"] if d["name"] != "in1"]})
        store.change_devices(conn, environment(), "import", lambda doc: {
            **doc, "devices": [*doc["devices"], {"name": "in1", "address": "203.0.113.50"}]})
    imported(lambda doc: give({**doc, "device_logins": [
        e for e in doc.get("device_logins", ()) if e["device"] != "in1"]}, "in1"))
    assert sealed() == {"bk": []}
    r = send(client, old, EDIT, "in1")      # the page showed 192.0.2.5
    assert r.status_code == 409 and sealed() == {"bk": []}
    # a new name for the login sends nothing there, so it asks nothing
    assert saved(send(client, "/settings/logins", LOGINS, "bk", name="bk2"))
    assert sealed() == {"bk2": []}
    r = send(client, "/settings/devices", EDIT, "in1")
    assert r.status_code == 400 and "in1 at 203.0.113.50 is on the internet" in r.text
    assert form_of(r.text, EDIT, "in1").boxes["confirm_public"] == ["203.0.113.50"]
    assert sealed() == {"bk2": []}
    r = send(client, r.text, EDIT, "in1", confirm_public="203.0.113.50")
    assert saved(r) and sealed() == {"bk2": [["in1", "203.0.113.50"]]}


def test_a_new_internet_device_and_its_login_ask_in_one_message(client, engine):
    share(client, E1)
    page = send(client, "/settings/devices", ADD, "", host="203.0.113.9", login="bk").text
    r = send(client, page, ADD, "", name="e9", model="ios", password=PASSWORD)
    assert r.status_code == 409 and tried(engine) == [] and sealed() == {}
    assert "203.0.113.9 is an address on the internet, and the device" in r.text
    assert "e1 at 203.0.113.7 is on the internet, and the login" in r.text
    both = ["203.0.113.9", "203.0.113.7"]
    assert form_of(r.text, ADD, "").boxes["confirm_public"] == both
    r = send(client, r.text, ADD, "", password=PASSWORD, confirm_public=both[0])
    assert "203.0.113.9 is an address" not in r.text and "e1 at 203.0.113.7 is on" in r.text
    assert form_of(r.text, ADD, "").fields["confirm_public"] == both[:1]        # a yes stays
    r = send(client, r.text, ADD, "", password=PASSWORD, confirm_public=both)
    assert saved(r) and sealed() == {"bk": [E1, ["e9", "203.0.113.9"]]}


def test_an_add_checks_again_when_it_saves(client, engine, monkeypatch):
    """The login got an internet device while the engine checked the new one."""
    share(client)
    real = devices.add

    def add(*args):
        imported(lambda doc: give(doc, "e1"))
        return real(*args)
    monkeypatch.setattr(devices, "add", add)
    page = send(client, "/settings/devices", ADD, "", host=NEW[0], login="bk").text
    r = send(client, page, ADD, "", model="ios", password=PASSWORD)
    assert "Device added" in r.text and "config backup login wasn&#39;t saved" in r.text
    assert sealed() == {} and "e1 at 203.0.113.7 is on the internet" in r.text
    # the device was saved, and this page has no box to select
    assert "Nothing was saved" not in r.text and "select its box" not in r.text


def test_nothing_on_a_form_shows_what_is_hidden(client):
    """A later rule for .check once drew the hidden internet boxes: the rule
    that hides has to weigh more than any one-class rule after it."""
    page = client.get("/settings/devices").text
    assert ".devform[class] [hidden] { display: none; }" in page
    assert ".devform .check { display: block;" in page


def test_a_device_that_gets_a_login_without_a_password_takes_its_own_yes(client):
    share(client, E1)
    r = send(client, "/settings/devices", EDIT, "e2", login="bk", model="ios")
    assert r.status_code == 400 and "e2 at 203.0.113.8 is on" in r.text and "e1 at" not in r.text.split(
        "are also for")[0]
    assert "assword again" not in r.text        # none was typed
    assert saved(send(client, r.text, EDIT, "e2", confirm_public="203.0.113.8"))
    assert sealed() == {} and len(stored().doc["device_logins"]) == 2


def test_a_new_login_for_an_internet_device(client):
    form = form_of(client.get("/settings/devices").text, EDIT, "e1").pick_login(login_view.NEW)
    assert form.boxes["confirm_public"] == ["203.0.113.7"]
    typed = {"login_name": "own", "login_user": "ro", "model": "ios", "password": PASSWORD}
    r = client.post(EDIT, data=form.filled(**typed), headers=SAME)
    assert r.status_code == 400 and sealed() == {}
    r = send(client, r.text, EDIT, "e1", password=PASSWORD, confirm_public="203.0.113.7")
    assert saved(r) and sealed() == {"own": [E1]}


def test_a_new_login_for_two_internet_devices(client):
    r = send(client, "/settings/logins", LOGINS, "", name="bk", user="ro", password=PASSWORD,
             device=["e1", "e2"], confirm_public="203.0.113.7", **{"model.e1": "ios", "model.e2": "ios"})
    assert r.status_code == 400 and "e2 at 203.0.113.8 is on" in r.text and sealed() == {}
    assert form_of(r.text, LOGINS, "").fields["confirm_public"] == ["203.0.113.7"]
    r = send(client, r.text, LOGINS, "", password=PASSWORD,
             confirm_public=["203.0.113.7", "203.0.113.8"])
    assert saved(r) and sealed() == {"bk": [E1, E2]}


def test_a_page_without_a_script_has_no_box_that_its_login_does_not_need(client):
    share(client, E1, E2)
    form = form_of(client.get("/settings/devices").text, EDIT, "in1")
    assert form.fields["login"] == "" and "confirm_public" not in form.boxes
    form = form_of(client.get("/settings/devices?edit=in1&give=login").text, EDIT, "in1")
    assert form.fields["login"] == "aa" and "confirm_public" not in form.boxes
    assert form.pick_login("bk").boxes["confirm_public"] == ["203.0.113.7", "203.0.113.8"]
    assert "confirm_public" not in form.pick_login("").boxes


def test_a_login_with_a_saved_password_for_the_device_has_no_box(client):
    share(client, E1, password=PASSWORD)
    page = client.get("/settings/devices").text
    for device in ("e1", "in1"):
        assert "confirm_public" not in form_of(page, EDIT, device).pick_login("bk").boxes
    assert "confirm_public" in form_of(page, EDIT, "e2").pick_login("bk").boxes


def test_a_saved_password_is_deleted_while_an_internet_device_waits_for_it(client):
    share(client, IN1, password=PASSWORD)
    imported(lambda doc: give(doc, "e1"))
    r = send(client, "/settings/logins", LOGINS, "bk", no_password="on")
    assert saved(r) and sealed() == {}


def test_every_save_that_takes_a_login_password_is_known():
    """A new one must go through web._confirmed_public, or say here why not."""
    def saves(call):
        name = getattr(call.func, "attr", getattr(call.func, "id", ""))
        return name in ("change_logins", "change_devices_logins") or (
            name == "change_sources" and any(k.arg == "logins" for k in call.keywords))
    found = {(path.stem, f.name)
             for path in pathlib.Path(store.__file__).parent.rglob("*.py")
             for f in ast.walk(ast.parse(path.read_text()))
             if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
             and any(isinstance(c, ast.Call) and saves(c) for c in ast.walk(f))}
    assert found == {
        ("web", "_login_change"), ("web", "_device_login_change"), ("web", "devices_add"),
        ("web", "devices_edit"),
        # `patchbay settings import`: the command line names each address in its file
        ("cli", "cmd_settings_import")}
