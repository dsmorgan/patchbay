"""Edit on Settings > Devices (#748): a device's SNMP credential, its config
backup login and model, and its note, in one form, on patchbay's side. Only
what someone changed is saved, and nothing at all when the device doesn't
answer with the credential. The engine is a fake that answers through its
state file; tests/test_engine_snmp.py covers the engine's script, and
scripts/stack_ci.sh the real one."""

import html
import json
import logging
import os
import time

import pytest

from patchbay import db, poll, rotation, settings_store as store, snmp_rotation, web
from patchbay.config import environment, load_settings
from tests.page_forms import forms
from tests.test_devices import (AUTH_PW, COMMUNITY, DEVICE, PRIV_PW, SAME, V2C, V3,  # noqa: F401
                                FakeLibreNMS, assert_no_secret, engine, everything_written,
                                form_credential, signed_in, stored)
from tests.test_name_lookup import internet  # noqa: F401
from tests.test_snmp_rotation import answers, conn, lines, requests_dir, rotate  # noqa: F401

EDIT, NAME = "/settings/devices/edit", DEVICE["name"]
LOGIN_PW = "loginCANARYpass"
SILENT = f"{NAME} didn't answer over SNMP with the credential core, so the engine kept the present one."


@pytest.fixture()
def client(engine, signed_in, answers, clean_env):
    for raw in (V2C, V3):
        assert form_credential(signed_in, raw).status_code == 303
    assert signed_in.post("/settings/devices/add", data=DEVICE, headers=SAME).status_code == 200
    r = signed_in.post("/settings/logins", headers=SAME, follow_redirects=False,
                       data={"name": "backup", "user": "ro", "password": LOGIN_PW})
    assert r.status_code == 303
    answers.reason = f"{NAME} uses the SNMP credential core now."
    return signed_in


def form(html, name=NAME):
    return next(f for f in forms(html, EDIT) if f.fields["device"] == name)


def edit(client, page=None, name=NAME, **changes):
    """The page's form for the device, with `changes`, as the browser posts it."""
    f = form(page or client.get("/settings/devices").text, name)
    if "login" in changes:
        f.pick_login(changes["login"])
    return client.post(EDIT, data=f.filled(**changes), headers=SAME, follow_redirects=False)


def device(name=NAME):
    return next((d for d in stored().doc.get("devices", ()) if d["name"] == name), None)


def logins():
    return stored().doc.get("device_logins", [])


def pending():
    with conn() as c:
        return snmp_rotation.pending(c)


def expire(seconds):
    with conn() as c:
        p = snmp_rotation.pending(c)
        p["requested"] = time.time() - seconds
        db.set_state(c, snmp_rotation.PENDING_KEY, json.dumps(p))
        c.commit()


def failed_lines(client):
    """History's lines on SNMP secrets that name a device, as Settings shows them."""
    with conn() as c:
        said = [(h["who"], h["new"]) for h in store.history(c, 50) if f" for {NAME}:" in h["new"]]
    page = client.get("/settings/file").text
    assert all(html.escape(text) in page for _, text in said)
    assert_no_secret(page)
    return said


def finish():
    with conn() as c:
        return snmp_rotation.finish(c)


# --- the form -------------------------------------------------------------------

def test_edit_is_there_without_a_login_and_shows_what_the_device_has(client):
    page = client.get("/settings/devices").text
    assert f'aria-label="Edit {NAME}"' in page
    f = form(page)
    assert (f.fields["snmp"], f.fields["login"], f.fields["note"]) == ("switches", "", "")
    assert 'value="core"' in page
    assert_no_secret(page)


def test_a_save_without_a_change_saves_nothing(client, answers):
    before = stored()
    r = edit(client)
    assert r.status_code == 303 and "edit=same" in r.headers["location"]
    assert stored() == before and answers.seen == []


def test_all_of_it_in_one_save(client, answers, engine, caplog):
    caplog.set_level(logging.DEBUG)
    r = edit(client, snmp="core", login="backup", model="ios", note="rack 2")
    assert r.status_code == 303, r.text
    [(doc, mode)] = answers.seen
    assert mode == 0o600 and set(doc) == {"format", "rotate", "nonce", "requested", "credential",
                                          "devices", "address", "assign"}
    assert doc["address"] == DEVICE["address"]
    assert (doc["credential"], doc["devices"]) == ("core", [NAME])
    assert doc["assign"] == {"version": "v3", "user": "monitor", "level": "authPriv",
                             "auth_protocol": "SHA", "auth_password": AUTH_PW,
                             "privacy_protocol": "AES", "privacy_password": PRIV_PW}
    assert device() == {**DEVICE, "snmp": "core", "note": "rack 2"}
    assert logins() == [{"device": NAME, "login": "backup", "model": "ios"}]
    # the request held the secret, and is gone; the device was neither removed nor added
    assert os.listdir(rotation.REQUESTS_DIR) == [] and pending() is None
    assert len(engine.posts()) == 1 and len(engine.devices) == 1
    page = client.get(r.headers["location"]).text
    assert "keeps its graphs and history" in page
    history = store.history
    with conn() as c:
        said = " ".join(str(x) for x in history(c, 50, lambda n, v: store.describe(n, v)))
    assert "operator" in said and "core" in said
    assert_no_secret(page, said, caplog.text, everything_written())


def test_only_the_note_or_the_login_asks_the_engine_nothing(client, answers):
    assert edit(client, note="rack 2").status_code == 303
    assert device() == {**DEVICE, "note": "rack 2"} and logins() == []
    assert edit(client, login="backup", model="ios").status_code == 303
    assert device()["note"] == "rack 2" and logins()[0]["login"] == "backup"
    assert edit(client, note="").status_code == 303
    assert "note" not in device() and logins()[0]["login"] == "backup"
    assert answers.seen == []


def test_another_tabs_change_to_the_rest_stays(client, answers):
    old = client.get("/settings/devices").text
    assert edit(client, note="from another tab").status_code == 303
    assert edit(client, login="backup", model="ios").status_code == 303
    assert edit(client, old, snmp="core").status_code == 303
    assert device() == {**DEVICE, "snmp": "core", "note": "from another tab"}
    assert logins()[0]["login"] == "backup"
    # and one that the first tab changed, too, is refused and shows as it is now
    r = edit(client, old, snmp="core", note="mine")
    assert r.status_code == 303 and device()["note"] == "mine"
    answers.reason = "x"
    form_credential(client, {**V2C, "name": "third"})
    fresh = client.get("/settings/devices").text
    assert edit(client, snmp="switches").status_code == 303
    r = edit(client, fresh, snmp="third")
    assert r.status_code == 409 and "changed meanwhile" in r.text
    assert form(r.text).fields["was_snmp"] == "switches" and form(r.text).fields["snmp"] == "third"
    assert device()["snmp"] == "switches"


# --- nothing changes ------------------------------------------------------------

def test_a_device_that_doesnt_answer_changes_nothing_and_the_form_keeps_the_picks(client, answers):
    before = stored()
    answers.state, answers.reason = "failed", SILENT
    f = form(client.get("/settings/devices").text).pick_login("backup")
    r = client.post(EDIT, headers=SAME, data=f.filled(
        snmp="core", login="backup", model="ios", note="rack 2"))
    assert r.status_code == 409 and "Nothing was saved." in r.text
    assert "didn&#39;t answer over SNMP with the credential core" in r.text
    assert stored() == before
    kept = form(r.text).fields
    assert (kept["snmp"], kept["was_snmp"], kept["login"], kept["model"], kept["note"]) == (
        "core", "switches", "backup", "ios", "rack 2")
    assert os.listdir(rotation.REQUESTS_DIR) == [] and pending() is None
    assert failed_lines(client) == [("operator", f"SNMP credential core for {NAME}: change failed")]
    page = client.get("/settings/devices").text
    assert "unchanged</span> The SNMP credential of sw1.example.net" in page
    assert "unchanged</span> The monitoring engine kept the old secret" not in client.get(
        "/settings/snmp").text
    assert_no_secret(r.text, page)
    # that page's form works once the device answers
    answers.state, answers.reason = "done", "ok"
    assert client.post(EDIT, data=form(r.text).filled(), headers=SAME,
                       follow_redirects=False).status_code == 303
    assert device() == {**DEVICE, "snmp": "core", "note": "rack 2"} and len(logins()) == 1


def test_the_rest_is_checked_before_the_engine_is_asked(client, answers):
    before = stored()
    r = edit(client, snmp="core", login="backup", model="not a model!")
    assert r.status_code == 400 and 'id="field-why"' in r.text and answers.seen == []
    assert stored() == before and form(r.text).fields["snmp"] == "core"


def test_an_older_engine_refuses_and_the_page_says_to_update(client, answers):
    answers.state, answers.reason = "failed", f"{snmp_rotation.UNREAD} Nothing changed."
    r = edit(client, snmp="core")
    assert r.status_code == 409 and "Update the whole stack" in r.text
    assert device() == DEVICE


def test_an_internet_address_takes_a_yes_for_another_credential(client, answers, internet):
    far = {"name": "far", "address": "203.0.113.7", "snmp": "switches"}
    assert "Device added" in client.post("/settings/devices/add", headers=SAME, data={
        **far, "confirm_public": far["address"]}).text
    r = edit(client, name="far", snmp="core")
    assert r.status_code == 409 and "address on the internet" in r.text and answers.seen == []
    r = client.post(EDIT, headers=SAME, follow_redirects=False,
                    data=form(r.text, "far").filled(confirm_snmp=far["address"]))
    assert r.status_code == 303 and device("far")["snmp"] == "core"


def test_without_the_requests_folder_nothing_changes(client, clean_env, tmp_path):
    clean_env.setattr(rotation, "REQUESTS_DIR", str(tmp_path / "none"))
    r = edit(client, snmp="core", note="rack 2")
    assert r.status_code == 409 and "requests folder" in r.text and device() == DEVICE


def test_a_request_that_cant_be_written_ends_the_change(client, clean_env):
    def full(doc):
        raise OSError(28, "No space left on device")
    clean_env.setattr(rotation, "write_snmp", full)
    r = edit(client, snmp="core", note="rack 2")
    assert r.status_code == 503 and "No space left on device" in r.text
    assert pending() is None and device() == DEVICE
    assert failed_lines(client) == [("operator", f"SNMP credential core for {NAME}: change failed")]


def test_a_credential_without_a_readable_secret_is_refused(client, answers):
    with conn() as c:
        c.execute("DELETE FROM snmp_secrets WHERE name = 'core'")
        c.commit()
    r = client.post(EDIT, headers=SAME, data={"device": NAME, "snmp": "core", "was_snmp": "switches"})
    assert r.status_code == 409 and "no saved secret" in r.text and answers.seen == []
    assert device() == DEVICE


def test_from_another_site_or_signed_out_or_unmanaged_nothing_changes(client, answers, clean_env):
    data = {"device": NAME, "snmp": "core", "was_snmp": "switches"}
    assert client.post(EDIT, data=data, headers={"Origin": "http://evil.example.net"}
                       ).status_code == 403
    clean_env.setattr(web.managed_devices, "managed", lambda s: False)
    assert client.post(EDIT, data=data, headers=SAME).status_code == 409
    client.cookies.clear()
    assert client.post(EDIT, data=data, headers=SAME, follow_redirects=False).status_code in (
        303, 401, 403)
    assert answers.seen == [] and device() == DEVICE


# --- an answer that comes later --------------------------------------------------

def test_a_slow_check_is_shown_and_finished_by_the_poll(client, answers, engine, clean_env):
    answers.state = None
    r = edit(client, snmp="core", note="rack 2")
    assert r.status_code == 202 and "still checking" in r.text
    assert "other changes on this form aren&#39;t saved" in r.text
    assert device() == DEVICE
    page = client.get("/settings/devices").text
    assert "The monitoring engine is about to check" in page and "SNMP credential core" in page
    # one change at a time: neither another device's nor a secret's
    again = edit(client, r.text)
    assert again.status_code == 409 and "still checking" in again.text
    assert form(again.text).fields["note"] == "rack 2"
    assert "still checking" in rotate(client, community="another-community").text
    assert "still checking" in client.post("/settings/devices/credential/remove", headers=SAME,
                                           data={"name": "core"}).text
    assert "still checking" in rotate(client, "core", auth_password="newAUTHpass1",
                                      privacy_password="newPRIVpass1").text
    # the engine lost the device meanwhile: the restore step waits, too
    [(doc, _)] = answers.seen
    answers.say(doc["nonce"], "in-progress")
    lost = dict(engine.devices)
    engine.devices.clear()
    clean_env.setattr(poll, "_pin", lambda *a, **k: None)

    def cycle():
        settings, report = load_settings(), poll.Report()
        with db.connect(settings.db_path) as c:
            db.init(c)
            poll.run_cycle(c, settings, {"librenms": FakeLibreNMS(engine)}, report,
                           configured=["librenms"], full=True)
        return report.lines
    cycle()
    assert len(engine.posts()) == 1
    engine.devices.update(lost)
    answers.say(doc["nonce"], "done", "ok")
    assert any(f"the change of {NAME} to the SNMP credential core ended" in ln for ln in cycle())
    assert device() == {**DEVICE, "snmp": "core"} and pending() is None
    # the page of the first save still has the note, and saves it now
    assert client.post(EDIT, data=form(r.text).filled(), headers=SAME,
                       follow_redirects=False).status_code == 303
    assert device() == {**DEVICE, "snmp": "core", "note": "rack 2"} and len(answers.seen) == 1


def test_a_change_during_a_secret_change_is_refused(client, answers):
    answers.state = None
    assert rotate(client, community="another-community").status_code == 202
    r = edit(client, snmp="core", note="rack 2")
    assert r.status_code == 409 and "still changing the secret" in r.text
    assert device() == DEVICE and len(answers.seen) == 1


def test_the_poll_can_record_the_end_first(client, answers, clean_env):
    """The page waits, and the poll in another process ends the change: the
    page still saves the rest."""
    real = snmp_rotation.finish

    def beaten(c):
        real(c)
        return None
    clean_env.setattr(snmp_rotation, "finish", beaten)
    assert edit(client, snmp="core", note="rack 2").status_code == 303
    assert device() == {**DEVICE, "snmp": "core", "note": "rack 2"}


def test_a_stop_before_the_request_or_in_the_engine_ends_as_failed(client, answers):
    answers.state = None
    edit(client, snmp="core")
    os.unlink(os.path.join(rotation.REQUESTS_DIR, "monitor-snmp.json"))
    assert finish() is None
    expire(snmp_rotation.EXPIRE_S + 1)
    assert finish()["state"] == "failed" and device() == DEVICE
    edit(client, snmp="core")
    answers.say(answers.seen[-1][0]["nonce"], "in-progress")
    expire(snmp_rotation.EXPIRE_S + 1)
    assert finish() is None
    expire(snmp_rotation.STUCK_S + 1)
    assert "may have the new one" in finish()["reason"] and device() == DEVICE
    # it can be asked for again
    answers.state = "done"
    assert edit(client, snmp="core").status_code == 303 and device()["snmp"] == "core"


def test_a_device_deleted_meanwhile_and_added_again_keeps_its_own_credential(client, answers):
    answers.state = None
    edit(client, snmp="core")
    nonce = answers.seen[-1][0]["nonce"]
    r = client.post("/settings/devices/remove", headers=SAME, data={"name": NAME, "confirmed": "yes"})
    assert r.status_code == 200 and device() is None
    assert pending() is None and os.listdir(rotation.REQUESTS_DIR) == []
    assert client.post("/settings/devices/add", data=DEVICE, headers=SAME).status_code == 200
    answers.say(nonce, "done", "late")
    assert finish() is None and device() == DEVICE


@pytest.mark.parametrize("what", ["secret", "device"])
def test_a_change_meanwhile_isnt_saved_over(client, answers, what):
    """The engine says done for what patchbay's list no longer says."""
    answers.state = None
    edit(client, snmp="core")
    with conn() as c:
        if what == "secret":
            c.execute("UPDATE snmp_secrets SET revision = 'other' WHERE name = 'core'")
        else:
            c.execute("UPDATE settings SET entry = ? WHERE setting = 'devices'",
                      (json.dumps({**DEVICE, "address": "192.0.2.77"}),))
        c.commit()
    answers.say(answers.seen[-1][0]["nonce"], "done", "ok.")
    last = finish()
    assert last["state"] == "unsaved" and "didn't save it" in last["reason"]
    assert device()["snmp"] == "switches"
    assert "not saved" in client.get("/settings/devices").text
    assert failed_lines(client) == [
        ("operator", f"SNMP credential core for {NAME}: changed in the engine only")]


def test_the_rest_that_cant_be_saved_after_a_yes_is_said(client, answers, clean_env):
    real = rotation.write_snmp

    def write(doc):         # another tab deletes the login while the engine checks
        real(doc)
        with conn() as c:
            store.change_logins(c, environment(), "other", lambda d, s: (
                {**d, "logins": []}, {"backup": None}))
    clean_env.setattr(rotation, "write_snmp", write)
    r = edit(client, snmp="core", login="backup", model="ios", note="rack 2")
    assert r.status_code == 409 and f"{NAME} has the SNMP credential core now." in r.text
    assert device() == {**DEVICE, "snmp": "core"} and logins() == []
    assert form(r.text).fields["was_snmp"] == "core" and form(r.text).fields["note"] == "rack 2"


# --- a form for one address changes nothing at another (#746, #748) ----------------

def moved(client, address="192.0.2.99"):
    """The device goes to another address, by a delete and an add."""
    client.post("/settings/devices/remove", data={"name": NAME, "confirmed": "yes"}, headers=SAME)
    assert device() is None
    r = client.post("/settings/devices/add", data={**DEVICE, "address": address}, headers=SAME)
    assert r.status_code == 200
    return address


@pytest.mark.parametrize("changes", [
    {"snmp": "core"}, {"note": "rack 2"}, {"login": "backup", "model": "ios"},
    {"snmp": "core", "login": "backup", "model": "ios", "note": "rack 2"}])
def test_a_form_from_before_the_address_changed_changes_nothing(client, answers, changes):
    page = client.get("/settings/devices").text
    address = moved(client)
    before = stored()
    r = edit(client, page, **changes)
    assert r.status_code == 409 and address in r.text and "changed after you opened" in r.text
    assert stored() == before and answers.seen == [] and pending() is None
    # the page that comes back is for the new address, with what was picked
    again = form(r.text)
    assert again.fields["seen"] == address
    assert {k: again.fields[k] for k in changes} == changes


def test_a_form_without_its_address_changes_nothing(client, answers):
    before = stored()
    r = client.post(EDIT, headers=SAME, follow_redirects=False,
                    data={"device": NAME, "was_snmp": "switches", "snmp": "core"})
    assert r.status_code == 409 and stored() == before and answers.seen == []


def test_the_address_counts_again_when_the_request_is_written(client, answers):
    with conn() as c, pytest.raises(snmp_rotation.Refused, match="address"):
        snmp_rotation.ask_device(c, environment(), "x", NAME, "core", "switches", "192.0.2.99")
    assert answers.seen == [] and pending() is None
