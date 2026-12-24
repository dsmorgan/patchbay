"""What a new user stumbled on in an install run (#724). The engines are fakes, and every
name, address, and secret is invented."""

import os
import re
import time

import pytest
from fastapi.testclient import TestClient

from patchbay import (auth, backup_state as bs, chosen_roles, cli, db, devices, normalize,
                      settings_nav, settings_store as store, wizard)
from patchbay.config import environment, load_settings
from tests.test_backup_state import _engine, _run
from tests.test_config_backup import conn, engine, env  # noqa: F401
from tests.test_config_backup import client as backup_client  # noqa: F401
from tests.test_host_keys import _written, requests_dir  # noqa: F401
from tests.test_take_over import install  # noqa: F401
from tests.test_wizard import (CREDENTIAL, DEVICE, SAME, _web, _wizard, client,  # noqa: F401
                               stack)

SWITCH, NEIGHBORS = wizard.path("device"), wizard.path("neighbors")


def words(page):
    return " ".join(page.split())


def add(client, **more):
    client.post("/settings/devices/credential", headers=SAME, data=CREDENTIAL)
    return client.post("/settings/devices/add", headers=SAME, data={**DEVICE, **more})


def go(client, step, how="next", **more):
    r = client.post(wizard.path(step), headers=SAME, data={"go": how, **more})
    assert r.status_code == 303
    return r


# --- "backed up", with the time ------------------------------------------------------------

def test_a_finished_backup_says_so_with_its_time(backup_client, conn, env, engine, requests_dir):
    _written(conn, env, engine)
    _engine(engine, listed=time.time() - 900)
    for name in ("sw1", "sw2"):
        _run(engine, name, "success", time.time() - 300)
    page = words(backup_client.get("/settings/devices").text)
    assert 'class="lbl">backed up</span>' in page and "last backup 5 min ago" in page
    assert "backing up" not in page


def test_setup_says_when_the_backup_was_made():
    from patchbay.web import templates
    state = bs.State("sw1", bs.OK, end=time.time() - 120)
    said = templates.env.get_template("_backup_states.html").render(logins={"by_device": {
        "sw1": {"state": state, "label": state.label, "paused": False}}})
    assert "<b>sw1</b>: backed up 2 min ago." in words(said)


# --- a success from before a change -------------------------------------------------------

def test_a_success_from_before_a_change_doesnt_count(conn, env, engine, requests_dir):
    _written(conn, env, engine)
    now = time.time()
    _engine(engine, listed=now - 30)
    _run(engine, "sw1", "success", now - 60)
    _run(engine, "sw2", "success", now - 10)
    got = bs.read(conn, env, load_settings())
    assert (got["sw1"].state, got["sw1"].bad) == (bs.AGAIN, False)
    assert got["sw1"].label == "waiting for its next try" and got["sw2"].state == bs.OK
    # still no run an hour after the change: that is trouble, and not "backed up"
    _engine(engine, listed=now - bs.GRACE_S - 5)
    _run(engine, "sw1", "success", now - bs.GRACE_S - 60)
    assert bs.read(conn, env, load_settings())["sw1"].state == bs.WAITING


# --- Next on a screen with nothing saved --------------------------------------------------

def test_next_without_a_switch_is_skipped_and_finish_still_works(client, stack):
    go(client, "device")
    go(client, "neighbors")
    assert _wizard(stack.path)["steps"] == {"device": "skipped", "neighbors": "skipped"}
    assert 'href="/setup/wizard"' in client.get("/settings").text
    assert go(client, "finish", "finish").headers["location"] == "/topology"
    assert _wizard(stack.path)["finished"]


def test_next_counts_what_was_saved_on_an_earlier_visit(client, stack):
    add(client)
    client.get(SWITCH)
    go(client, "device")
    assert _wizard(stack.path)["steps"]["device"] == "done"
    go(client, "neighbors")     # the one switch, and nothing done about its neighbors
    assert _wizard(stack.path)["steps"]["neighbors"] == "skipped"
    add(client, name="sw2.example.net", address="192.0.2.11")
    go(client, "neighbors")
    assert _wizard(stack.path)["steps"]["neighbors"] == "done"


def test_next_on_the_controller_screen_without_one_is_skipped(client, stack):
    client.post(wizard.BASE + "/network", headers=SAME, data={"runs": "both"})
    go(client, "controller")
    assert _wizard(stack.path)["steps"]["controller"] == "skipped"


# --- what was typed and isn't saved -------------------------------------------------------

def test_the_forms_say_what_next_would_drop(client, stack):
    page = words(client.get(SWITCH).text)
    assert "data-what=\"The SNMP credential isn't saved\">" in page
    assert "form.devform" in page
    client.post("/settings/devices/credential", headers=SAME, data=CREDENTIAL)
    page = words(client.get(SWITCH).text)
    assert "data-what=\"The switch isn't added\" data-auto" in page
    assert "data-unsaved data-" not in page and 'name="unsaved"' not in page


def test_without_a_script_next_asks_about_a_switch_that_was_looked_up(client, stack):
    client.post("/settings/devices/credential", headers=SAME, data=CREDENTIAL)
    looked = client.post("/settings/devices/add", headers=SAME, data={
        "host": "192.0.2.30", "snmp": "switches", "next": SWITCH, "do": "lookup"})
    page = words(looked.text)
    assert "data-what=\"The switch isn't added\" data-unsaved" in page
    carried = re.search(r'<noscript><input type="hidden" name="unsaved" value="yes">(.*?)</noscript>',
                        page).group(1)
    data = dict(re.findall(r'name="(\w+)" value="([^"]*)"', carried))
    assert data["address"] == "192.0.2.30"
    asked = client.post(SWITCH, headers=SAME, data={"go": "next", "unsaved": "yes", **data})
    page = words(asked.text)
    assert asked.status_code == 200 and "The switch isn't added. To add it" in page
    assert "Next without the switch</button>" in page and 'value="192.0.2.30"' in page
    assert _wizard(stack.path)["steps"] == {}
    go(client, "device")        # that button: the form carries no mark now
    assert _wizard(stack.path)["steps"] == {"device": "skipped"}


def test_a_refused_credential_counts_as_unsaved(client, stack):
    r = client.post("/settings/devices/credential", headers=SAME, data={
        "name": "a/b", "version": "v2c", "community": "public-canary", "next": SWITCH})
    assert "data-what=\"The SNMP credential isn't saved\" data-unsaved" in words(r.text)
    assert "public-canary" not in r.text


# --- the name ------------------------------------------------------------------------------

def test_the_add_form_says_which_name_patchbay_shows(client, stack):
    client.post("/settings/devices/credential", headers=SAME, data=CREDENTIAL)
    assert "patchbay shows the name that the device reports" in words(client.get(SWITCH).text)


def test_a_device_of_an_unknown_kind_says_where_to_choose_its_role(client, stack):
    said = "choose its role on Settings &gt; Devices, under Device roles"
    assert said in words(add(client).text)      # the fake engine states no type
    stack.kind = "network"
    assert said not in words(add(client, name="sw2.example.net", address="192.0.2.11").text)


# --- the role of a deleted device ----------------------------------------------------------

def choose(role, device):
    with db.connect(load_settings().db_path) as c:
        store.change(c, environment(), "test", lambda doc: {
            **doc, "device_roles": [*doc.get("device_roles", []), {"device": device, "role": role}]})


def roles():
    with db.connect(load_settings().db_path) as c:
        return store.read(c).doc.get("device_roles", [])


def seen(client, stack):
    """sw1.example.net as a poll has it: under the name that the device reports."""
    add(client)
    with db.connect(load_settings().db_path) as c:
        db.save_raw(c, source="librenms", endpoint="devices", payload=list(stack.devices.values()))
        db.upsert_device(c, name="sw1", source="librenms", status="up")


def delete(client, **more):
    return client.post("/settings/devices/remove", headers=SAME,
                       data={"name": DEVICE["name"], **more})


def test_deleting_a_device_deletes_the_role_that_you_chose(client, stack):
    seen(client, stack)
    choose("router", "sw1")
    choose("firewall", "other-box")
    assert "also deletes the role that you chose for it: <b>router</b>, for <b>sw1</b>" \
        in words(delete(client).text)
    assert delete(client, confirmed="yes").status_code == 200
    assert roles() == [{"device": "other-box", "role": "firewall"}]
    with db.connect(load_settings().db_path) as c:
        assert c.execute("SELECT role FROM devices WHERE name = 'sw1'").fetchone()[0] != "router"


def test_the_delete_page_says_nothing_without_a_chosen_role(client, stack):
    seen(client, stack)
    choose("firewall", "other-box")
    assert "role that you chose" not in delete(client).text
    delete(client, confirmed="yes")
    assert [e["device"] for e in roles()] == ["other-box"]


def test_a_device_that_a_source_stops_listing_keeps_its_role(client, stack):
    seen(client, stack)
    choose("router", "sw1")
    with db.connect(load_settings().db_path) as c:
        db.save_raw(c, source="librenms", endpoint="devices", payload=[])
        c.execute("DELETE FROM devices WHERE name = 'sw1'")
        chosen_roles.apply(c)
    assert roles() == [{"device": "sw1", "role": "router"}]


# --- the password step in a second tab -----------------------------------------------------

@pytest.mark.parametrize("path", ["/setup", "/setup/restore/code", "/setup/restore"])
def test_a_second_tab_at_the_password_step_goes_home(client, stack, path):
    data = {"code": "ABCD-EFGH-JKLM", "password": "another one here", "again": "another one here"}
    r = client.post(path, headers=SAME, data=data)
    assert r.status_code == 303 and r.headers["location"] == "/"
    with TestClient(_web().app, follow_redirects=False) as other:      # not signed in
        r = other.post(path, headers=SAME, data=data)
        assert r.status_code == 303 and r.headers["location"] == "/"
        assert not r.cookies and other.get("/").headers["location"].startswith("/login")


# --- the env file warning -------------------------------------------------------------------

def upgraded(it):
    """As right after an upgrade: the last poll used the stack's own engines, and no service
    noted its environment."""
    with db.connect(it.path) as c:
        db.save_configured_sources(c, ["librenms", "oxidized"])


def test_the_stacks_own_engines_were_never_in_an_env_file(install, capsys):
    it = install(signed_in=("web",))
    upgraded(it)
    it.start("web")
    assert "env file" not in capsys.readouterr().err


def test_a_source_that_is_in_the_env_file_is_still_warned_about(install, capsys):
    it = install(web=("phpipam",), signed_in=("web",))
    upgraded(it)
    it.start("web")
    assert "Your built-in sources are still in your env file" in capsys.readouterr().err


def test_services_with_different_environments_are_still_warned_about(install, capsys):
    it = install(poller=("librenms",), signed_in=("web", "poller"))
    upgraded(it)
    it.start("poller")
    capsys.readouterr()
    it.start("web")
    err = capsys.readouterr().err
    assert "The poller has LibreNMS in its environment, but this service" in err


# --- words ----------------------------------------------------------------------------------

def test_settings_counts_back_up_now_as_the_last_backup():
    card = settings_nav._backups
    old = {"mode": "on", "tried": True, "ok": True, "ago_text": "4 min", "newest_ago": "0 min"}
    assert card({"backups": old})["text"] == "last backup 0 min ago"
    assert card({"backups": {**old, "tried": False, "ago_text": None}})["text"] \
        == "last backup 0 min ago"
    assert card({"backups": {**old, "ok": False}})["text"] == "last backup failed"


def test_the_backup_card_takes_the_newest_backup_of_any_kind(backup_client, conn):
    folder = os.path.join(os.path.dirname(load_settings().db_path), "backups")
    assert backup_client.post("/backups/now", headers=SAME).status_code == 303
    assert os.listdir(folder)
    assert "last backup 0 min ago" in backup_client.get("/settings").text


def test_the_restore_form_names_back_up_now(tmp_path):
    from patchbay import setup_restore
    (tmp_path / "not-a-database").write_text("hello")
    with pytest.raises(setup_restore.Refused, match="Back up now"):
        setup_restore._check_backup(str(tmp_path / "not-a-database"))
