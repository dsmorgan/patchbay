"""How each device's config backups stand, in words, on every page (#682)."""

import os
import re
import subprocess
import time

import pytest

from patchbay import backup_state as bs, stack_health
from patchbay.config import load_settings
from tests.test_config_backup import (SECRET, SECRET2, _set, client, conn, engine, env)  # noqa: F401
from tests.test_host_keys import (ED_A, IMAGE, _engine_state, _hold_over, _line, _list, _service,
                                  _written, needs_ruby, requests_dir)  # noqa: F401

AUTH = "Net::SSH::AuthenticationFailed"


@pytest.mark.parametrize("status, error, hint, enable, kind, says", [
    ("no_connection", AUTH, "", None, "login", "refused the login switches"),
    ("no_connection", "Net::SSH::Disconnect", "login", None, "login", "refused the login switches"),
    ("no_connection", "Net::SSH::Disconnect", "", None, "closed", "may have refused the login"),
    ("no_connection", "Errno::ECONNREFUSED", "", None, "unreachable", "refused the connection on port 22"),
    ("no_connection", "Errno::EHOSTUNREACH", "", None, "unreachable", "couldn't reach the device"),
    ("no_connection", "Net::SSH::ConnectionTimeout", "", None, "timeout", "didn't answer in time"),
    ("no_connection", "Timeout::Error", "", True, "enable", "may have refused the enable password"),
    ("no_connection", "Timeout::Error", "", False, "model", "may ask for an enable password"),
    ("no_connection", "Oxidized::PromptUndetect", "", None, "model", "Its model may be wrong"),
    ("no_connection", "Net::SSH::HostKeyMismatch", "", None, "host_key", "SSH host key changed"),
    ("no_connection", "Net::SSH::HostKeyUnknown", "", None, "host_key", "doesn't trust its SSH host key"),
    # Oxidized keeps an older error beside a run that it stopped
    ("timelimit", AUTH, "", None, "timeout", "took too long"),
    ("no_connection", "NoMethodError", "", None, "unknown", "patchbay doesn't know why (NoMethodError)"),
    ("no_connection", "", "", None, "unknown", "didn't say which"),
    ("fail", "", "", None, "unknown", "didn't say why"),
])
def test_each_error_has_its_words(status, error, hint, enable, kind, says):
    why = bs.reason(status, error, hint, "switches", enable)
    assert why.kind == kind and says in f"{why.short}. {why.more}"


def _run(engine, name, status, end, error="", hint=""):
    folder = engine.configs / "status"
    folder.mkdir(exist_ok=True)
    (folder / name).write_text(f"1\t{name}\t{status}\t{int(end)}\tIOS\t{error}\t\t{hint}\n")


def _engine(engine, listed=None, **more):
    _engine_state(engine.configs, {
        n: {"address": a, "state": "recorded", "since": 5, **({"listed": int(listed)} if listed else {})}
        for n, a in (("sw1", "192.0.2.10"), ("sw2", "2001:db8::2"))} | more)
    (engine.configs / "hostkeys" / "known_hosts").write_text(
        _line("192.0.2.10") + _line("2001:db8::2"))


def _pages(client):
    return {p: client.get(p).text for p in ("/configs", "/settings/devices", "/ops/stack-health")}


def test_a_refused_login_shows_on_every_page_with_a_link_to_fix_it(client, conn, env, engine,
                                                                  requests_dir):
    _written(conn, env, engine)
    _engine(engine)
    _run(engine, "sw1", "no_connection", time.time(), AUTH)
    _run(engine, "sw2", "success", time.time())
    for path, page in _pages(client).items():
        assert "The device refused the login switches" in page, path
        assert re.search(r'<a href="/settings/logins#login-1">Fix the login switches</a>', page), path
        assert "no_connection" not in page and SECRET not in page
    devices = client.get("/settings/devices").text
    assert [re.search(rf'id="device-{n}".*?data-l="Config backup".*?class="lbl">([^<]*)<', devices,
                      re.S).group(1) for n in ("sw1", "sw2")] == ["last backup failed", "backed up"]
    ops = client.get("/ops/stack-health").text
    assert 'data-state="warn"' in ops and "1 of 2 devices has no good backup" in ops
    assert 'id="login-1"' in client.get("/settings/logins").text
    assert bs.warnings(bs.read(conn, env, load_settings())) == [
        "sw1: the device refused the login switches. Check its user name and password, "
        "and that the device accepts a password over SSH."]


def test_a_device_that_never_ran_waits_for_its_first_backup(client, conn, env, engine, requests_dir):
    _written(conn, env, engine)
    _engine(engine, listed=time.time())
    for path, page in _pages(client).items():
        assert "backing up<" not in page, path
    assert "waiting for its first backup" in client.get("/settings/devices").text
    ops = client.get("/ops/stack-health").text
    assert 'data-state="ok"' in ops and "the first backup hasn&#39;t run yet (2 devices)" in ops
    # over an hour without a try is trouble (#675)
    _engine(engine, listed=time.time() - bs.GRACE_S - 5)
    assert bs.read(conn, env, load_settings())["sw1"].bad
    assert 'data-state="warn"' in client.get("/ops/stack-health").text


def test_a_changed_login_waits_for_its_next_try(client, conn, env, engine, requests_dir):
    """A run from before the change says nothing about the new login."""
    _written(conn, env, engine)
    now = time.time()
    _run(engine, "sw1", "no_connection", now - 60, AUTH)
    _run(engine, "sw2", "success", now - 60)
    _engine(engine, listed=now - 30)
    for path, page in _pages(client).items():
        assert "refused the login" not in page and "connect or sign in" not in page, path
    assert "waiting for its next try" in client.get("/settings/devices").text
    assert 'data-state="ok"' in client.get("/ops/stack-health").text
    # refused again: said at once
    _run(engine, "sw1", "no_connection", now, AUTH)
    assert bs.read(conn, env, load_settings())["sw1"].state == bs.FAILED


def test_the_support_bundle_says_why(conn, env, engine, requests_dir):
    _written(conn, env, engine)
    _engine(engine)
    _run(engine, "sw1", "no_connection", time.time(), AUTH)
    _run(engine, "sw2", "success", time.time())
    settings = load_settings()
    doc = stack_health.bundle(settings, [], env, None, backups=bs.read(conn, env, settings))
    row = next(e for e in doc["engines"] if e["role"] == "config-backup")
    assert row["backups"] == ["sw1: The device refused the login switches. Check its user name and "
                              "password, and that the device accepts a password over SSH."]
    assert SECRET not in str(doc)


def test_an_engine_image_that_doesnt_say_when_shows_the_last_run(conn, env, engine, requests_dir):
    _written(conn, env, engine)
    _engine(engine)         # no `listed`, and a status line without the hint
    (engine.configs / "status").mkdir()
    (engine.configs / "status" / "sw1").write_text(f"1\tsw1\tno_connection\t100\tIOS\t{AUTH}\t\n")
    got = bs.read(conn, env, load_settings())
    assert got["sw1"].state == bs.FAILED and got["sw1"].why.kind == "login"
    assert got["sw2"].state == bs.FIRST


def test_the_engine_holds_back_a_device_and_the_page_says_why(conn, env, engine, requests_dir):
    _written(conn, env, engine)
    _engine(engine, sw1={"address": "192.0.2.10", "state": "unknown_model", "model": "ios"})
    got = bs.read(conn, env, load_settings())["sw1"]
    assert (got.state, got.why.kind, got.fix) == (bs.WAITING, "model", "Change its model")
    assert got.href == "/settings/devices?edit=sw1#device-sw1-edit"


def test_an_unread_engine_is_never_said_to_back_up(client, conn, env, engine):
    """With hand-written files, patchbay can't tell how a device stands."""
    (engine.configs / "config").write_text("---\n")
    _set(conn, env, {"devices": [{"name": "sw1", "address": "192.0.2.10"}],
                     "logins": [{"name": "switches", "user": "backup"}],
                     "device_logins": [{"device": "sw1", "login": "switches", "model": "ios"}]},
         {"switches": SECRET})
    assert bs.read(conn, env, load_settings()) is None
    page = client.get("/settings/devices").text
    assert '<span class="lbl">on</span>' in page and "backing up<" not in page


def test_a_status_file_never_puts_markup_or_a_secret_on_a_page(client, conn, env, engine,
                                                              requests_dir):
    _written(conn, env, engine)
    _engine(engine)
    _run(engine, "sw1", "<b>x</b>", time.time(), f"<script>{SECRET}</script>", f"<i>{SECRET}</i>")
    for path, page in _pages(client).items():
        assert SECRET not in page and "<b>x</b>" not in page and "<script>Sw1" not in page, path


def test_setup_says_it_too(engine, requests_dir):
    from patchbay.web import templates
    why = bs.reason("no_connection", AUTH, login="switches")
    page = templates.env.get_template("_backup_states.html").render(logins={
        "editable": True, "by_device": {
            "sw1": {"label": "last backup failed", "login": "switches",
                    "state": bs.State("sw1", bs.FAILED, why)},
            "sw2": {"label": "paused", "login": "switches", "state": None}}})
    assert "refused the login switches" in page and "Edit the login switches" in page
    assert "sw2" not in page and "Reload this page" in page


def test_setups_third_step_follows_the_backup(client, conn, env, engine, requests_dir, tmp_path,
                                              monkeypatch):
    """Not done because a login exists: a refused one is open to correct, and done takes a backup."""
    import json

    from patchbay import db, managed
    from tests.test_install_messages import MONITOR_LINK
    (tmp_path / "link").mkdir()
    (tmp_path / "link" / managed.MONITOR_FILE).write_text(json.dumps(MONITOR_LINK))
    monkeypatch.setattr(managed, "LINK_DIR", str(tmp_path / "link"))

    def third(saved=""):
        page = client.get("/setup/wizard/device" + saved).text
        head = re.search(r'<h4 class="([^"]*)" id="h-step-3">(.*?)</h4>', page, re.S)
        opened = re.search(r'<details class="adder"( open)? data-login="switches"><summary class="go">Edit', page)
        return page, head[1].split(), re.sub("<[^>]+>", "", head[2]), bool(opened[1])
    _written(conn, env, engine)
    db.set_state(conn, "setup_wizard", json.dumps({"steps": {}, "finished": False}))
    conn.commit()
    now = time.time()
    _engine(engine, listed=now - 60)
    _run(engine, "sw1", "success", now)
    _, cls, words, opened = third()
    assert "done" not in cls and "waiting for a backup" in words and not opened
    _run(engine, "sw2", "no_connection", now, AUTH)
    page, cls, words, opened = third()
    assert "done" not in cls and "not backing up" in words and opened
    assert "Correct it below, under <b>Edit the login switches</b>." in page and SECRET not in page
    # right after the correction, the last try is still the refused one
    _run(engine, "sw2", "no_connection", now - 30, AUTH)
    page, cls, words, opened = third("?saved=login")
    assert not opened and "Until then, this step shows the last try." in page
    assert "Correct it below" not in page and "done" not in cls
    # the same page reloaded, after the engine tried the new one and the device refused it too
    _run(engine, "sw2", "no_connection", now + 5, AUTH)
    page, _, words, opened = third("?saved=login")
    assert opened and "not backing up" in words and 'id="login-said"' not in page
    _run(engine, "sw2", "success", now)
    page, cls, words, opened = third()
    assert "done" in cls and not opened and "data-trying>" not in page


@pytest.mark.parametrize("enable", [False, True])
def test_a_wrong_model_is_corrected_in_setup(client, conn, env, engine, requests_dir, tmp_path,
                                             monkeypatch, enable):
    """The step's own form changes the model, takes no password, and comes back."""
    import json

    from patchbay import db, managed, settings_store
    from tests.page_forms import forms
    from tests.test_config_backup import SAME
    from tests.test_install_messages import MONITOR_LINK
    (tmp_path / "link").mkdir()
    (tmp_path / "link" / managed.MONITOR_FILE).write_text(json.dumps(MONITOR_LINK))
    monkeypatch.setattr(managed, "LINK_DIR", str(tmp_path / "link"))
    monkeypatch.setattr(bs, "_enables", lambda *a: {"switches": enable})
    screen = "/setup/wizard/device"
    _written(conn, env, engine)
    db.set_state(conn, "setup_wizard", json.dumps({"steps": {}, "finished": False}))
    conn.commit()
    now = time.time()
    _engine(engine, listed=now - 60)
    _run(engine, "sw1", "no_connection", now + 5, "Timeout::Error")
    _run(engine, "sw2", "success", now + 5)
    page = client.get(screen).text
    assert "Change the model of sw1" in page and "Change the model of sw2" not in page
    assert "enable password" in page and "under <b>Edit the login switches</b>" in page
    form = forms(page, "/settings/devices/login")[0]
    assert form.fields["model"] == "ios" and "password" not in form.fields
    bad = client.post(form.action, headers=SAME, data=form.filled(model="not a model!"))
    assert bad.status_code == 400 and f'action="{screen}"' in bad.text
    assert "Change the model of sw1" in bad.text and 'value="not a model!"' in bad.text
    r = client.post(form.action, headers=SAME, data=form.filled(model="nxos"))
    assert (r.status_code, r.headers["location"]) == (303, screen + "?saved=login#logins")
    logins = {e["device"]: e for e in settings_store.read(conn).doc["device_logins"]}
    assert logins["sw1"]["model"] == "nxos" and logins["sw1"]["login"] == "switches"
    # the try from before the save: the step waits, looks again by itself, and offers no form
    _run(engine, "sw1", "no_connection", now - 5, "Timeout::Error")
    page = client.get(r.headers["location"].split("#")[0]).text
    assert "Until then, this step shows the last try." in page and "data-trying>" in page
    assert "Change the model of" not in page and SECRET not in page


def _setup_open(conn, env, engine, tmp_path, monkeypatch, listed, written=None):
    """A new install on setup's first screen, its two devices in the engine's list."""
    import json

    from patchbay import db, managed
    from tests.test_install_messages import MONITOR_LINK
    (tmp_path / "link").mkdir()
    (tmp_path / "link" / managed.MONITOR_FILE).write_text(json.dumps(MONITOR_LINK))
    monkeypatch.setattr(managed, "LINK_DIR", str(tmp_path / "link"))
    _written(conn, env, engine)
    db.set_state(conn, "setup_wizard", json.dumps({"steps": {}, "finished": False}))
    conn.commit()
    _engine(engine, listed=listed)
    os.utime(engine.configs / "router.db", (written or listed,) * 2)


def test_a_slow_first_backup_is_said_and_the_model_offered(client, conn, env, engine, requests_dir,
                                                          tmp_path, monkeypatch):
    """A run that hasn't ended leaves nothing to read: after a while, setup says
    so and offers the model, without calling it failed (#699)."""
    now = time.time()
    _setup_open(conn, env, engine, tmp_path, monkeypatch, now - bs.SLOW_S + 30)
    page = client.get("/setup/wizard/device").text
    assert "longer than usual" not in page and "Change the model of" not in page
    _engine(engine, listed=now - bs.SLOW_S - 5)
    os.utime(engine.configs / "router.db", (now - bs.SLOW_S - 5,) * 2)
    got = bs.read(conn, env, load_settings())["sw1"]
    assert (got.state, got.bad, got.why.kind) == (bs.FIRST, False, "model")
    assert not bs.warnings({"sw1": got})
    page = client.get("/setup/wizard/device").text
    assert "Change the model of sw1" in page and "data-trying>" in page
    assert "one is taking long" in page and "You can change the model below." in page
    assert "supported systems" in page.split("Change the model of sw1")[1].split("</form>")[0]
    assert "not backing up" not in page and "hasn&#39;t tried it" not in page
    # patchbay just wrote the list again, and the engine may not have read it yet
    os.utime(engine.configs / "router.db", (now,) * 2)
    assert bs.read(conn, env, load_settings())["sw1"].why is None


def test_a_run_from_before_the_change_that_timed_out_isnt_the_new_ones(conn, env, engine,
                                                                      requests_dir):
    """The engine stops a run after five minutes: one that ends just after a
    corrected model began with the old one (#699)."""
    _written(conn, env, engine)
    now = time.time()
    _engine(engine, listed=now - 60)
    _run(engine, "sw1", "timelimit", now - 10)
    got = bs.read(conn, env, load_settings())["sw1"]
    assert (got.state, got.why) == (bs.AGAIN, None)
    # one that began with the line that the engine has now is a failure, and names the model
    _engine(engine, listed=now - bs.RUN_LIMIT_S - 60)
    got = bs.read(conn, env, load_settings())["sw1"]
    assert (got.state, got.fix) == (bs.FAILED, "Change its model")
    assert "may be wrong" in got.text


def test_a_model_the_engine_lacks_is_corrected_at_once(client, conn, env, engine, requests_dir,
                                                       tmp_path, monkeypatch):
    """No run to wait for: the form comes with the message, right after the save (#699)."""
    now = time.time()
    _setup_open(conn, env, engine, tmp_path, monkeypatch, now)
    _engine(engine, sw1={"address": "192.0.2.10", "state": "unknown_model", "model": "ios"})
    page = client.get("/setup/wizard/device?saved=login").text
    assert "The engine has no such model" in page and "Change the model of sw1" in page


def test_one_stuck_device_doesnt_put_the_blame_on_the_others(client, conn, env, engine,
                                                             requests_dir):
    """The engine tries one at a time, so while two wait, nothing says which is stuck."""
    _written(conn, env, engine)
    now = time.time()
    _engine(engine, listed=now - 130)
    os.utime(engine.configs / "router.db", (now - 130,) * 2)
    got = bs.read(conn, env, load_settings())
    assert [got[n].why for n in ("sw1", "sw2")] == [bs.SHARED, bs.SHARED]
    for path in ("/configs", "/settings/devices"):
        page = client.get(path).text
        assert "tries one device at a time" in page and "Its model may be wrong" not in page, path
        # not a failure, so not in the warning color
        said = re.search(r"<span([^>]*)>The engine tries one device", page)
        assert "warn" not in said[1], path
    # the only one that waits
    _run(engine, "sw2", "success", now - 125)
    got = bs.read(conn, env, load_settings())["sw1"]
    assert got.why == bs.SLOW and "earlier try" in got.text


def test_slow_devices_that_finish_one_by_one_arent_doubted(conn, env, engine, requests_dir):
    """Listed long ago, but a run ended just now: the engine was busy until then."""
    _written(conn, env, engine)
    now = time.time()
    _engine(engine, listed=now - 500)
    os.utime(engine.configs / "router.db", (now - 500,) * 2)
    _run(engine, "sw1", "success", now - 60)
    assert bs.read(conn, env, load_settings())["sw2"].why is None


def test_a_corrected_device_is_left_alone_when_the_old_try_ends(conn, env, engine, requests_dir):
    _written(conn, env, engine)
    now = time.time()
    # sw2 hasn't changed since its success
    _engine(engine, listed=now - 150, sw2={"address": "2001:db8::2", "state": "recorded",
                                          "since": 5, "listed": int(now - 500)})
    os.utime(engine.configs / "router.db", (now - 150,) * 2)
    _run(engine, "sw2", "success", now - 400)
    # the old try may still hold the engine: the words allow for it
    assert "earlier try" in bs.read(conn, env, load_settings())["sw1"].text
    _run(engine, "sw1", "timelimit", now - 5)
    got = bs.read(conn, env, load_settings())["sw1"]
    assert (got.state, got.why) == (bs.AGAIN, None)


def test_a_try_stopped_before_the_engine_read_the_save_is_the_old_one(engine, requests_dir):
    from patchbay import web

    engine.configs.mkdir(exist_ok=True)
    (engine.configs / "router.db").write_text("")
    now = time.time()
    why = bs.reason("timelimit")

    def older(saved):
        os.utime(engine.configs / "router.db", (saved,) * 2)
        state = bs.State("sw1", bs.FAILED, why, end=saved + 2)
        return web._older_tries({"logins": {"by_device": {"sw1": {"state": state}}}})
    assert older(now - 5) == ["sw1"]
    assert older(now - 60) == []


@pytest.mark.parametrize("system, said", [("netgear", True), ("tplink", True), ("ios", False)])
def test_netgear_and_tp_link_say_where_the_login_must_land(client, conn, env, engine, monkeypatch,
                                                           system, said):
    from patchbay import devices

    _set(conn, env, {"devices": [{"name": "sw1", "address": "192.0.2.10"}]})
    monkeypatch.setattr(devices, "systems", lambda conn: {"sw1": {"os": system}})
    for path in ("/settings/devices", "/settings/logins"):
        assert ("the login must sign in straight at a prompt" in client.get(path).text) == said, path


# --- the engine's side ---------------------------------------------------------------

def test_a_refused_login_is_one_try_a_round():
    from patchbay import config_backup as cb
    assert "\nretries: 0\n" in cb.CONFIG_TEXT and "\ninterval: 3600\n" in cb.CONFIG_TEXT


@pytest.mark.parametrize("reason, hint", [
    ("disconnected: Too many authentication failures for backup from x (2)", "login"),
    (f"connection closed by {SECRET}", ""), ("", "")])
def test_the_hook_keeps_one_word_of_the_errors_text(tmp_path, reason, hint):
    script = tmp_path / "status.sh"
    script.write_text((IMAGE / "status.sh").read_text().replace(
        "dir=/home/oxidized/.config/oxidized/status", f"dir={tmp_path / 'status'}"))
    subprocess.run(["sh", str(script)], check=True, env={
        "OX_EVENT": "node_fail", "OX_NODE_NAME": "sw1", "OX_JOB_STATUS": "no_connection",
        "OX_NODE_MODEL": "IOS", "OX_ERR_TYPE": "Net::SSH::Disconnect", "OX_ERR_REASON": reason})
    text = (tmp_path / "status" / "sw1").read_text()
    assert text.rstrip("\n").split("\t")[5:] == ["Net::SSH::Disconnect", "", hint]
    assert SECRET not in text


def _keyed(folder):
    return [ln.split("\t") for ln in (folder / "hostkeys" / "router.db").read_text().splitlines()
            if not ln.startswith("#")]


@needs_ruby
@pytest.mark.parametrize("field, value", [(2, "junos"), (3, "admin"), (4, SECRET2), (5, "en")])
def test_a_changed_line_leaves_the_list_once_and_comes_back(tmp_path, field, value):
    """Only the changed device leaves, for one moment, and one change makes
    one leave: that is what has Oxidized try it once."""
    folder, _, run = _service(tmp_path, {"192.0.2.10": ED_A, "192.0.2.11": ED_A})
    sw1 = ["sw1", "192.0.2.10", "ios", "backup", SECRET, "nil"]
    sw2 = ["sw2", "192.0.2.11", "ios", "backup", SECRET, "nil"]
    (folder / "router.db").write_text(_list(sw1, sw2))
    run()
    assert _keyed(folder) == [sw1, sw2]
    sw1[field] = value
    (folder / "router.db").write_text(_list(sw1, sw2))
    done = run()
    assert _keyed(folder) == [sw2] and done.stdout.count("sw1 changed") == 1
    assert SECRET not in done.stdout + done.stderr and SECRET2 not in done.stdout + done.stderr
    state = (folder / "hostkeys" / "state.json").read_text()
    assert '"held": true' in state and SECRET not in state and SECRET2 not in state
    run()       # within the moment: still out
    assert _keyed(folder) == [sw2]
    _hold_over(folder)
    for _ in range(3):      # and then it stays, however its run goes
        done = run()
        assert _keyed(folder) == [sw1, sw2] and "changed" not in done.stdout
    assert '"held"' not in (folder / "hostkeys" / "state.json").read_text()


@needs_ruby
def test_a_new_address_is_held_out_even_when_its_key_comes_in_the_same_pass(tmp_path):
    folder, _, run = _service(tmp_path, {"192.0.2.10": ED_A})
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", "p", "nil")))
    run()
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.11", "ios", "u", "p", "nil")))
    _, _, run2 = _service(tmp_path, {"192.0.2.11": ED_A})
    run2()
    assert "192.0.2.11" in (folder / "hostkeys" / "known_hosts").read_text()
    assert _keyed(folder) == []
    _hold_over(folder)
    run2()
    assert _keyed(folder) == [["sw1", "192.0.2.11", "ios", "u", "p", "nil"]]


def test_netgear_and_tp_link_get_a_model_and_the_rest_say_how_to_choose(client, conn, env, engine):
    """#699. Oxidized 1.0.0 has one model for each: netgear and tplink."""
    from patchbay import login_view

    shown = {"devices": [{"name": n} for n in ("sw1", "sw2", "sw3", "sw4")]}
    login_view.suggest(shown, {"sw1": {"os": "netgear"}, "sw2": {"os": "tplink"},
                               "sw3": {"os": "jetstream"}, "sw4": {"os": "powerconnect"}})
    assert shown["suggested"] == {"sw1": "netgear", "sw2": "tplink", "sw3": "tplink", "sw4": ""}
    _set(conn, env, {"devices": [{"name": "sw1", "address": "192.0.2.10"}]})
    assert "Oxidized's supported systems" in client.get("/settings/devices").text.replace("&#39;", "'")
