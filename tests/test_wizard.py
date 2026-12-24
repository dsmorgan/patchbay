"""The setup wizard (#358): a new install goes on from its first password to
its first switch, the switch's neighbors, and a last screen with the
platform sources, the key file, and scheduled backups. Every screen is a part
of Settings, and its forms post to the Settings routes. The engine is a
recording fake, and every name, address, and secret is invented."""

import json
import re
import sqlite3

import pytest
from fastapi.testclient import TestClient

from patchbay import access, auth, db, managed, premigrate, settings_store as store, wizard
from patchbay.config import load_settings
from tests.test_devices import COMMUNITY, Engine, LINK  # noqa: F401
from tests.test_setup_restore import _client as restore_client, _old_install, _post, new  # noqa: F401

SAME = {"Origin": "http://testserver"}
PASSWORD = "correct horse"


def _web():
    from patchbay import web
    return web


def _state(path):
    with sqlite3.connect(path) as c:
        return dict(c.execute("SELECT key, value FROM app_state"))


def _wizard(path):
    raw = _state(path).get(wizard.KEY)
    return None if raw is None else json.loads(raw)


@pytest.fixture()
def stack(clean_env, tmp_path):
    """A new install from the stack file, made the way the web service's
    first start makes it, with the monitoring engine managed."""
    link = tmp_path / "link"
    link.mkdir()
    (link / managed.MONITOR_FILE).write_text(json.dumps(LINK))
    clean_env.setattr(managed, "LINK_DIR", str(link))
    clean_env.setattr(managed, "CONFIG_BACKUP_DIR", str(tmp_path / "no-config-backup"))
    fake = Engine()
    import httpx
    from patchbay import devices
    clean_env.setattr(devices, "_client", lambda settings, poll: httpx.Client(
        transport=httpx.MockTransport(fake)))
    clean_env.setattr(auth, "LOGIN_DELAY", 0.01)
    clean_env.setattr(auth, "_login_next_slot", 0.0)
    clean_env.setenv("PATCHBAY_STACK", "1")
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    fake.path, fake.link = path, link
    return fake


def _set_password(client, path):
    with db.connect(path) as conn:
        code = access.issue_code(conn)
    return client.post("/setup", headers=SAME, data={"code": code, "password": PASSWORD,
                                                     "again": PASSWORD})


@pytest.fixture()
def client(stack):
    """A browser that has just set the first password: signed in."""
    with TestClient(_web().app, follow_redirects=False) as c:
        r = _set_password(c, stack.path)
        assert r.status_code == 303 and r.headers["location"] == wizard.BASE
        yield c


CREDENTIAL = {"name": "switches", "version": "v2c", "community": COMMUNITY}
DEVICE = {"name": "sw1.example.net", "address": "192.0.2.10", "snmp": "switches"}


# --- which installs see it ----------------------------------------------------------------

def test_a_new_stack_install_is_offered_the_wizard(stack):
    assert _wizard(stack.path) == {"steps": {}, "finished": False}


def test_an_install_without_the_stack_file_isnt(clean_env, tmp_path):
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    assert wizard.KEY not in _state(path)


def test_an_upgraded_install_isnt(clean_env, tmp_path):
    """A database that an earlier release made, which the stack file then
    starts: no marker, so no wizard, even in setup mode or with no devices."""
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    clean_env.setenv("PATCHBAY_STACK", "1")
    assert premigrate.prepare(path, "web") is None
    assert wizard.KEY not in _state(path)
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password("pw"))
    with TestClient(_web().app, follow_redirects=False) as c:
        c.cookies.set(auth.SESSION_COOKIE, auth.session_token(load_settings(), "operator"))
        assert c.get(wizard.BASE).headers["location"] == "/settings"
        assert c.get(wizard.path("finish")).headers["location"] == "/settings"
        assert "Continue setup" not in c.get("/settings").text


def test_the_password_screen_goes_on_into_the_wizard(client, stack):
    r = client.get(wizard.BASE)
    assert r.status_code == 303
    assert r.headers["location"] == wizard.path("device")
    page = client.get(wizard.path("device"))
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    assert "Your first switch" in page.text
    # Settings links back until it's finished
    assert 'href="/setup/wizard"' in client.get("/settings").text


def test_a_set_password_without_the_marker_goes_home(clean_env, tmp_path):
    clean_env.setenv("PATCHBAY_STACK", "1")
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    with sqlite3.connect(path) as c:
        c.execute("DELETE FROM app_state WHERE key = ?", (wizard.KEY,))
    with TestClient(_web().app, follow_redirects=False) as c:
        assert _set_password(c, path).headers["location"] == "/"


# --- who may open it ------------------------------------------------------------------------

def test_setup_mode_never_serves_the_wizard(stack):
    with TestClient(_web().app, follow_redirects=False) as c:
        for p in (wizard.BASE, wizard.path("device"), wizard.path("finish")):
            assert c.get(p).headers["location"] == "/setup"
        assert c.post(wizard.path("device"), headers=SAME, data={"go": "next"}).status_code == 403


def test_every_screen_takes_a_signed_in_session(client, stack):
    with TestClient(_web().app, follow_redirects=False) as other:
        for p in (wizard.BASE, wizard.path("device"), wizard.path("neighbors"), wizard.path("finish")):
            assert other.get(p).headers["location"].startswith("/login"), p
        assert other.post(wizard.path("device"), headers=SAME, data={"go": "skip"}).status_code == 401
    assert _wizard(stack.path)["steps"] == {}


def test_with_sign_in_off_the_wizard_refuses(clean_env, tmp_path):
    path = str(tmp_path / "test.db")
    assert premigrate.prepare(path, "web") is None
    with db.connect(path) as c:
        wizard.mark_new(c)
        c.commit()
    with TestClient(_web().app, follow_redirects=False) as c:
        assert c.get(wizard.BASE).status_code == 403
        assert c.get(wizard.path("finish")).status_code == 403
        assert c.post(wizard.path("finish"), headers=SAME, data={"go": "finish"}).status_code == 403
    assert not _wizard(path)["finished"]


def test_a_move_needs_to_say_where_it_came_from(client, stack):
    assert client.post(wizard.path("device"), data={"go": "next"}).status_code == 403
    assert _wizard(stack.path)["steps"] == {}


# --- the screens ---------------------------------------------------------------------------

def test_the_screens_leave_open_the_form_that_is_their_task(client, stack):
    """#542: every add is a pill that opens a framed form. The wizard's first screen leaves the
    first credential's open, the switch's once there is a credential and no switch, and the
    login's while there is none; with them saved, each shuts again."""
    page = " ".join(client.get(wizard.path("device")).text.split())
    assert '<details class="adder" id="add-snmp" open> <summary class="go">Add an SNMP credential' in page
    assert "Add the SNMP credential first" in page
    client.post("/settings/devices/credential", headers=SAME,
                data={**CREDENTIAL, "next": wizard.path("device")})
    page = " ".join(client.get(wizard.path("device")).text.split())
    assert '<details class="adder" id="add-snmp"> <summary' in page      # one is saved: shut
    assert '<div class="adder" id="add-device"> <form' in page      # the screen's own task: no pill
    client.post("/settings/devices/add", headers=SAME, data={**DEVICE, "next": wizard.path("device")})
    page = " ".join(client.get(wizard.path("device")).text.split())
    assert '<details class="adder" id="add-device"> <summary' in page    # a switch is saved: shut


def test_the_whole_way_through(client, stack):
    # 1. the SNMP credential, with the Settings route, back to the screen
    r = client.post("/settings/devices/credential", headers=SAME,
                    data={**CREDENTIAL, "next": wizard.path("device")})
    assert r.status_code == 303
    assert r.headers["location"] == wizard.path("device") + "?saved=snmp#devices"
    page = client.get(wizard.path("device")).text
    assert COMMUNITY not in page
    assert 'action="/settings/devices/add"' in page and 'value="/setup/wizard/device"' in page
    # 2. the switch: the engine's answer, and the way on
    r = client.post("/settings/devices/add", headers=SAME,
                    data={**DEVICE, "next": wizard.path("device")})
    assert r.status_code == 303
    assert r.headers["location"] == wizard.path("device") + "?added=sw1.example.net#devices"
    page = client.get(r.headers["location"]).text
    assert "Added sw1.example.net at 192.0.2.10." in page and "WS-C2960" in page
    assert COMMUNITY not in page
    assert len(stack.posts()) == 1
    page = client.get(wizard.path("device")).text
    assert "sw1.example.net" in page and 'action="/settings/logins"' in page
    # 3. on, to the neighbors
    r = client.post(wizard.path("device"), headers=SAME, data={"go": "next"})
    assert r.headers["location"] == wizard.path("neighbors")
    page = client.get(wizard.path("neighbors"))
    assert page.status_code == 200 and "Discovered neighbors" in page.text
    r = client.post(wizard.path("neighbors"), headers=SAME, data={"go": "next"})
    assert r.headers["location"] == wizard.path("finish")
    assert _wizard(stack.path)["steps"] == {"device": "done", "neighbors": "skipped"}
    # 4. the last screen
    page = client.get(wizard.path("finish")).text
    key = load_settings().db_path.rsplit("/", 1)[0] + "/patchbay.key"
    assert f"docker compose cp patchbay:{key} ./patchbay.key" in page
    assert f"podman cp patchbay:{key} ./patchbay.key" in page
    assert "Test connection" in page and 'id="sources"' in page
    assert 'data-setting="backup_schedule"' in page and "/backups" in page
    # decision 9: the key file is copied on the host, never downloaded
    keyfile = page.split('id="keyfile"')[1].split("</section>")[0]
    assert "href" not in keyfile and "patchbay.key" in keyfile
    # finishing takes the confirmation, once there is a key file to save
    r = client.post(wizard.path("finish"), headers=SAME, data={"go": "finish"})
    assert r.status_code == 400 and "confirm that you saved it" in r.text
    assert not _wizard(stack.path)["finished"]
    r = client.post(wizard.path("finish"), headers=SAME, data={"go": "finish", "key_saved": "yes"})
    assert r.status_code == 303 and r.headers["location"] == "/topology"
    assert _wizard(stack.path)["finished"]
    assert client.get(wizard.BASE).headers["location"] == "/settings"
    assert client.get(wizard.path("device")).headers["location"] == "/settings"
    assert 'href="/setup/wizard"' not in client.get("/settings").text
    # nothing secret reached the wizard's state
    assert COMMUNITY not in json.dumps(_state(stack.path)[wizard.KEY])


def test_you_can_skip_everything_and_come_back(client, stack):
    for step, following in (("device", "neighbors"), ("neighbors", "finish")):
        r = client.post(wizard.path(step), headers=SAME, data={"go": "next"})
        assert r.headers["location"] == wizard.path(following)
    # skipping the last screen leaves it open
    r = client.post(wizard.path("finish"), headers=SAME, data={"go": "skip"})
    assert r.headers["location"] == "/"
    state = _wizard(stack.path)
    assert not state["finished"] and set(state["steps"]) == {"device", "neighbors", "finish"}
    assert "Continue setup" in client.get("/settings").text
    assert client.get(wizard.BASE).headers["location"] == wizard.path("finish")
    # any screen opens again
    assert client.get(wizard.path("device")).status_code == 200


def test_finishing_without_a_key_file_needs_no_confirmation(client, stack):
    assert not (stack.link.parent / "patchbay.key").exists()
    page = client.get(wizard.path("finish")).text
    assert 'name="key_saved"' not in page and "when you save the first credential" in page
    r = client.post(wizard.path("finish"), headers=SAME, data={"go": "finish"})
    assert r.headers["location"] == "/topology" and _wizard(stack.path)["finished"]


def test_a_move_is_one_of_the_screens(client, stack):
    assert client.post(wizard.path("nowhere"), headers=SAME, data={"go": "next"}).status_code == 404
    assert client.get(wizard.path("nowhere")).status_code == 404
    assert client.post(wizard.path("device"), headers=SAME, data={"go": "jump"}).status_code == 400
    assert client.post(wizard.path("device"), headers=SAME, data={"go": "finish"}).status_code == 400
    assert _wizard(stack.path) == {"steps": {}, "finished": False}


def test_engines_that_you_run_yourself_skip_the_device_screens(client, stack, clean_env, tmp_path):
    clean_env.setattr(managed, "LINK_DIR", str(tmp_path / "no-link"))
    assert client.get(wizard.BASE).headers["location"] == wizard.path("finish")
    assert client.get(wizard.path("device")).headers["location"] == wizard.BASE
    assert client.post(wizard.path("device"), headers=SAME, data={"go": "next"}).status_code == 400
    page = client.get(wizard.path("finish")).text
    assert "Your first switch" not in page


def test_an_engine_still_setting_itself_up_keeps_the_device_screens(client, stack):
    (stack.link / managed.MONITOR_FILE).unlink()
    page = client.get(wizard.path("device"))
    assert page.status_code == 200 and "The monitoring engine is still starting" in page.text
    assert 'action="/settings/devices/add"' not in page.text


# --- the Settings routes go back only to a wizard screen ---------------------------------

@pytest.mark.parametrize("bad", ["//evil.example/x", "https://evil.example", "/\\evil.example",
                                 "/settings/devices/remove", "/setup/wizard/device?x=1",
                                 "/setup/wizard/../../logout", ""])
def test_next_is_only_a_wizard_screen(client, stack, bad):
    r = client.post("/settings/devices/credential", headers=SAME,
                    data={**CREDENTIAL, "name": f"c{abs(hash(bad))}", "next": bad})
    assert r.status_code == 303 and r.headers["location"] == "/settings/snmp"
    assert wizard.safe_return(bad) is None


def test_the_other_settings_routes_go_back_too(client, stack):
    r = client.post("/settings/devices/neighbors/dismiss", headers=SAME,
                    data={"key": "ap9", "name": "ap9.example.net",
                          "next": wizard.path("neighbors")})
    assert r.headers["location"] == wizard.path("neighbors")
    r = client.post("/settings/devices/neighbors/restore", headers=SAME,
                    data={"key": "ap9", "next": "https://evil.example"})
    assert r.headers["location"] == "/settings/devices#neighbors"
    r = client.post("/settings/logins", headers=SAME,
                    data={"name": "core", "user": "backup", "password": "l0ginCANARY",
                          "next": wizard.path("device")})
    assert r.status_code == 303
    assert r.headers["location"] == wizard.path("device") + "?saved=login#logins"
    assert "l0ginCANARY" not in client.get(wizard.path("device")).text
    # a failed add stays on the screen
    r = client.post("/settings/devices/add", headers=SAME,
                    data={**DEVICE, "snmp": "", "next": wizard.path("neighbors")})
    assert r.status_code == 400 and 'action="/setup/wizard/neighbors"' in r.text


# --- a restore takes it away -------------------------------------------------------------

def test_a_restore_on_the_setup_page_ends_the_wizard(tmp_path, new):
    backup, key = _old_install(tmp_path, new.env)
    with sqlite3.connect(backup) as c:      # a backup of an install in the middle of its wizard
        wizard.mark_new(c)
        c.commit()
    code = new.start()
    assert wizard.KEY in _state(new.db)
    with restore_client() as c:
        assert _post(c, code, backup.read_bytes(), key).status_code == 200
    assert wizard.KEY not in _state(new.db)


def test_patchbay_restore_of_a_file_ends_the_wizard(clean_env, tmp_path):
    clean_env.setenv("PATCHBAY_STACK", "1")
    live = str(tmp_path / "test.db")
    assert premigrate.prepare(live, "web") is None
    backup = tmp_path / "elsewhere" / "patchbay-old.db"
    backup.parent.mkdir()
    db.backup(live, str(backup))
    assert premigrate.run_restore(live, str(backup), False) == 0
    assert wizard.KEY not in _state(live)


# --- the state -------------------------------------------------------------------------

def test_the_state_reads_what_it_wrote_and_nothing_else(tmp_path):
    with sqlite3.connect(tmp_path / "x.db") as c:
        assert wizard.read(c) is None                       # no table at all
        wizard.mark_new(c)
        assert wizard.pending(c)
        assert wizard.record(c, "device", wizard.SKIPPED)
        with pytest.raises(ValueError):
            wizard.record(c, "elsewhere", wizard.DONE)
        assert wizard.read(c).steps == {"device": "skipped"}
        assert wizard.finish(c) and not wizard.pending(c)
        assert not wizard.record(c, "neighbors", wizard.DONE) and not wizard.finish(c)
        c.execute("UPDATE app_state SET value = 'not json' WHERE key = ?", (wizard.KEY,))
        assert wizard.read(c) is None
        wizard.clear(c)
        assert wizard.read(c) is None


def test_the_order_and_where_to_pick_up():
    order = wizard.STEPS
    assert wizard.after("device", order) == "neighbors" and wizard.after("finish", order) is None
    assert wizard.resume(wizard.State({"device": "done"}), order) == "neighbors"
    assert wizard.resume(wizard.State({s: "done" for s in order}), order) == "finish"
    assert wizard.safe_return("/setup/wizard/finish") == "/setup/wizard/finish"


def test_the_wizard_state_stays_out_of_exports(client, stack):
    with db.connect(stack.path) as c:
        db.init(c)
        assert wizard.KEY not in store.to_toml(store.read(c).doc)


# --- Poll now and Stop offering setup (#457) -------------------------------------------------

def test_the_two_new_routes_take_a_session_and_the_same_site_check(client, stack):
    with TestClient(_web().app, follow_redirects=False) as other:
        for p in ("poll", "dismiss"):
            assert other.post(wizard.path(p), headers=SAME).status_code == 401
    for p in ("poll", "dismiss"):
        assert client.post(wizard.path(p)).status_code == 403
    assert _wizard(stack.path) == {"steps": {}, "finished": False}


def test_poll_now_runs_the_ops_poll_and_comes_back(client, stack, monkeypatch):
    calls = []
    monkeypatch.setattr(_web(), "_run_poll", lambda source=None: calls.append(source) or [])
    assert "Poll now" in client.get(wizard.path("neighbors")).text
    r = client.post(wizard.path("poll"), headers=SAME)
    assert r.status_code == 303 and r.headers["location"] == wizard.path("neighbors") + "?poll=done"
    assert calls == [None]
    page = " ".join(client.get(r.headers["location"]).text.split())
    assert "patchbay polled just now." in page
    # no switch yet, so nothing says that patchbay read one (#724)
    assert "You haven't added a switch yet" in page and "has read your" not in page
    client.post("/settings/devices/credential", headers=SAME, data=CREDENTIAL)
    client.post("/settings/devices/add", headers=SAME, data=DEVICE)
    page = " ".join(client.get(r.headers["location"]).text.split())
    assert "has read your device" in page and "fills in once" in page


def test_poll_now_while_a_poll_runs_says_so(client, stack, monkeypatch):
    from fastapi import HTTPException

    def busy(source=None):
        raise HTTPException(409, "a poll is already running")
    monkeypatch.setattr(_web(), "_run_poll", busy)
    r = client.post(wizard.path("poll"), headers=SAME)
    assert r.headers["location"].endswith("?poll=busy")
    assert "already running" in client.get(r.headers["location"]).text


def test_stopping_setup_removes_the_box_and_keeps_the_wizard(client, stack):
    assert "Continue setup" in client.get("/settings").text
    r = client.post(wizard.path("dismiss"), headers=SAME)
    assert r.status_code == 303 and r.headers["location"] == "/settings"
    assert _wizard(stack.path) == {"steps": {}, "finished": False, "dismissed": True}
    page = client.get("/settings").text
    assert "Continue setup" not in page and "Open the setup wizard" in page
    assert client.get(wizard.path("device")).status_code == 200
    # progress and Finish still work, and keep the flag
    client.post(wizard.path("device"), headers=SAME, data={"go": "skip"})
    assert _wizard(stack.path)["dismissed"] is True
    client.post(wizard.path("finish"), headers=SAME, data={"go": "finish"})
    page = client.get("/settings").text
    assert _wizard(stack.path)["finished"] and "Open the setup wizard" not in page


def test_stopping_setup_twice_or_after_finishing_changes_nothing(tmp_path):
    with sqlite3.connect(tmp_path / "x.db") as c:
        wizard.mark_new(c)
        assert wizard.dismiss(c) and wizard.dismiss(c)
        assert not wizard.pending(c) and wizard.read(c).dismissed
        assert wizard.finish(c) and not wizard.dismiss(c)


# --- what a new user reads and does not have to do (#727) ------------------------------------

def test_next_is_the_only_way_on_and_an_old_tab_still_works(client, stack):
    for step in ("device", "neighbors"):
        page = client.get(wizard.path(step)).text
        assert "Skip this screen" not in page and 'value="skip"' not in page
    assert "Skip for now" in client.get(wizard.path("finish")).text
    # a tab from before the button went
    r = client.post(wizard.path("device"), headers=SAME, data={"go": "skip"})
    assert r.status_code == 303 and r.headers["location"] == wizard.path("neighbors")
    assert _wizard(stack.path)["steps"] == {"device": "skipped"}
    r = client.post(wizard.path("neighbors"), headers=SAME, data={"go": "skip", "unsaved": "yes"})
    assert r.status_code == 200 and "Next without the device" in r.text


def test_an_empty_neighbors_list_polls_by_itself_only_once_there_is_a_switch(client, stack, monkeypatch):
    calls = []
    monkeypatch.setattr(_web(), "_run_poll", lambda source=None: calls.append(source) or [])
    page = client.get(wizard.path("neighbors")).text
    assert 'id="looking"' not in page and "a few minutes" not in page
    client.post("/settings/devices/credential", headers=SAME, data=CREDENTIAL)
    client.post("/settings/devices/add", headers=SAME, data=DEVICE)
    page = " ".join(client.get(wizard.path("neighbors")).text.split())
    assert 'id="looking"' in page and "within a few minutes of the add" in page
    assert calls == []          # a GET never polls
    with db.connect(stack.path) as c:
        c.execute("INSERT INTO devices (name, source) VALUES ('core1', 'librenms')")
        c.execute("INSERT INTO links (a_device, a_interface, b_device, b_interface, source, "
                  "last_seen) VALUES ('core1', 'Gi0/1', 'sw9.example.net', '?', 'lldp', ?)",
                  (db.now(),))
        c.commit()
    page = client.get(wizard.path("neighbors")).text
    assert "sw9" in page and 'id="looking"' not in page and "a few minutes of the add" not in page


def test_reload_advice_is_only_for_a_browser_without_javascript():
    from pathlib import Path

    for name in ("wizard.html", "_backup_states.html", "_neighbor_suggestions.html"):
        text = (Path(_web().__file__).parent / "templates" / name).read_text()
        assert text.count("Without JavaScript, reload") == text.count("<noscript> Without JavaScript, reload") == 1


def test_the_neighbors_screen_stops_looking_a_while_after_the_newest_add(client, stack, monkeypatch):
    client.post("/settings/devices/credential", headers=SAME, data=CREDENTIAL)
    client.post("/settings/devices/add", headers=SAME, data=DEVICE)

    def looks():
        page = client.get(wizard.path("neighbors")).text
        left = re.search(r"end = Date.now\(\) \+ (\d+) \* 1000", page)
        wait = re.search(r"setTimeout\(look, (\d+) \* 1000\)", page)
        assert (left is None) == (wait is None) == ('id="looking"' not in page)
        return (int(left[1]), int(wait[1])) if left else None

    left, wait = looks()
    assert 590 <= left <= 600 and wait == 0             # no poll yet
    with db.connect(stack.path) as c:
        db.save_last_poll(c, [], db.now())
        c.commit()
    assert 29 <= looks()[1] <= 30                       # timed from the poll, not from the load
    later = db.now() + 601
    monkeypatch.setattr(db, "now", lambda: later)
    assert looks() is None                              # a reload doesn't start it again
    client.post("/settings/devices/add", headers=SAME,
                data={**DEVICE, "name": "sw2.example.net", "address": "192.0.2.11"})
    assert looks()[0] >= 590                            # another switch, another while


def test_the_neighbors_screen_says_that_the_last_poll_failed(client, stack):
    client.post("/settings/devices/credential", headers=SAME, data=CREDENTIAL)
    client.post("/settings/devices/add", headers=SAME, data=DEVICE)
    assert "couldn't read the monitoring engine" not in client.get(wizard.path("neighbors")).text
    with db.connect(stack.path) as c:
        db.save_last_poll(c, ["[fail] librenms: ConnectError"])
        c.commit()
    page = client.get(wizard.path("neighbors")).text
    assert "the last poll couldn't read the monitoring engine" in page
    assert "turn on LLDP or CDP" not in page


def test_after_a_manual_poll_a_page_that_looks_by_itself_says_no_next_step(client, stack):
    client.post("/settings/devices/credential", headers=SAME, data=CREDENTIAL)
    client.post("/settings/devices/add", headers=SAME, data=DEVICE)
    for how, step in (("done", "try <b>Poll now</b>"), ("busy", "reload this page")):
        page = client.get(wizard.path("neighbors") + f"?poll={how}").text
        assert step not in re.sub(r"<noscript>.*?</noscript>", "", page, flags=re.S) and step in page
