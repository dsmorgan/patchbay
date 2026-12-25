"""A new secret for an SNMP credential that devices use (#415), on patchbay's
side: the request file (the one file with a secret), the wait for the
engine's answer, the save only after the engine says done for the change that
patchbay waits for, the history without a value, and what Settings shows. The
engine is a fake that answers through its state file, as images/monitor's
script does; tests/test_engine_snmp.py covers that script."""

import contextlib
import html
import json
import logging
import os
import time
from pathlib import Path

import pytest

from patchbay import cli, db, poll, rotation, snmp_rotation, settings_store as store, vault
from patchbay.config import environment, load_settings
from tests.test_devices import (COMMUNITY, DEVICE, SAME, V2C, V3, Engine, FakeLibreNMS,  # noqa: F401
                                assert_no_secret, engine, everything_written, form_credential,
                                signed_in, stored)

NEW = "n3wCOMMUNITYcanary"
OTHER = "fedcba9876543210fedcba9876543210"


@pytest.fixture()
def requests_dir(engine, tmp_path, clean_env):
    d = tmp_path / "requests"
    d.mkdir()
    clean_env.setattr(rotation, "REQUESTS_DIR", str(d))
    clean_env.setattr(rotation, "LINK_DIR", str(engine.link))
    clean_env.setattr(snmp_rotation, "WAIT_S", 0.3)
    return d


class Answers:
    """The engine's script: it reads the request when patchbay writes it,
    and answers through its state file."""

    def __init__(self, link, clean_env):
        self.link, self.state, self.reason, self.seen = link, "done", "Changed it for 1 device.", []
        original = rotation.write_snmp

        def write(doc):
            original(doc)
            f = os.path.join(rotation.REQUESTS_DIR, "monitor-snmp.json")
            self.seen.append((json.loads(open(f).read()), os.stat(f).st_mode & 0o777))
            if self.state:
                self.say(doc["nonce"], self.state, self.reason)
        clean_env.setattr(rotation, "write_snmp", write)

    def say(self, nonce, state, reason=""):
        (self.link / "monitor-snmp-state.json").write_text(json.dumps({
            "format": 1, "rotate": "monitor-snmp", "nonce": nonce, "state": state,
            "reason": reason, "at": "2026-12-13T05:00:00Z"}))


@pytest.fixture()
def answers(engine, requests_dir, clean_env):
    return Answers(engine.link, clean_env)


def with_device(client, raw=V2C, device=DEVICE):
    assert form_credential(client, raw).status_code == 303
    assert client.post("/settings/devices/add", data=device, headers=SAME).status_code == 200


def rotate(client, name="switches", **parts):
    return client.post("/settings/devices/credential/rotate",
                       data={"name": name, "step": "save", **parts}, headers=SAME)


def saved(name="switches"):
    return store.snmp_secret(store.Vault(environment()), stored(), name)


def lines():
    with db.connect(load_settings().db_path) as c:
        return [(r[0], json.loads(r[1])) for r in c.execute(
            "SELECT who, new FROM settings_history WHERE setting = 'snmp_secret' ORDER BY id")]


@contextlib.contextmanager
def conn():
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        yield c


# --- the form and the request ---------------------------------------------------

def test_change_secret_asks_for_the_new_secret_first(engine, signed_in, answers):
    with_device(signed_in)
    page = signed_in.get("/settings/snmp").text
    assert "/settings/devices/credential/rotate" in page and "Change secret" in page
    r = signed_in.post("/settings/devices/credential/rotate", data={"name": "switches"},
                       headers=SAME)
    assert r.status_code == 200
    assert 'name="community" type="password"' in r.text and "sw1.example.net" in r.text
    assert answers.seen == [] and not os.listdir(rotation.REQUESTS_DIR)
    assert_no_secret(r.text)


def test_the_engine_changes_it_and_then_patchbay_saves_it(engine, signed_in, answers, caplog):
    caplog.set_level(logging.DEBUG)
    with_device(signed_in)
    r = rotate(signed_in, community=NEW)
    assert r.status_code == 200, r.text
    assert "Secret changed" in r.text and "Changed it for 1 device." in r.text
    [(doc, mode)] = answers.seen
    assert mode == 0o600
    assert set(doc) == {"format", "rotate", "nonce", "requested", "credential", "devices", "snmp"}
    assert (doc["format"], doc["rotate"], doc["credential"], doc["devices"]) == \
        (1, "monitor-snmp", "switches", ["sw1.example.net"])
    assert doc["snmp"] == {"version": "v2c", "community": NEW}
    assert saved() == {"community": NEW}
    # the request held the secret: it is gone, and no temporary file is left
    assert os.listdir(rotation.REQUESTS_DIR) == []
    # the history says what happened, and who: never a value
    assert lines()[-2:] == [
        ("operator", {"name": "switches", "what": "rotation requested"}),
        ("monitoring engine", {"name": "switches", "what": "rotated"})]
    page = signed_in.get("/settings/snmp").text
    assert "changed the secret of switches" in page
    with conn() as c:
        assert snmp_rotation.pending(c) is None
    for text in (r.text, page, everything_written(), caplog.text):
        assert NEW not in text
    assert_no_secret(r.text, page, caplog.text)
    # the engine's own copy came from the change: no device was added again
    assert len(engine.posts()) == 1


def test_a_v3_request_carries_the_credential_as_an_add_does(engine, signed_in, answers):
    with_device(signed_in, V3, {**DEVICE, "snmp": "core"})
    r = rotate(signed_in, "core", auth_password="newAUTHpass1", privacy_password="newPRIVpass1")
    assert r.status_code == 200, r.text
    [(doc, _)] = answers.seen
    assert doc["snmp"] == {"version": "v3", "user": "monitor", "level": "authPriv",
                           "auth_protocol": "SHA", "auth_password": "newAUTHpass1",
                           "privacy_protocol": "AES", "privacy_password": "newPRIVpass1"}
    assert saved("core") == {"auth_password": "newAUTHpass1", "privacy_password": "newPRIVpass1"}


@pytest.mark.parametrize("used", [True, False])
def test_one_v3_password_can_change_alone(engine, signed_in, answers, used):
    if used:
        with_device(signed_in, V3, {**DEVICE, "snmp": "core"})
    else:
        assert form_credential(signed_in, V3).status_code == 303
    form = signed_in.post("/settings/devices/credential/rotate", data={"name": "core"}, headers=SAME)
    assert "A password that you leave empty stays as saved." in form.text
    assert "required" not in form.text.split('name="step"')[1].split("</form>")[0]
    r = rotate(signed_in, "core", auth_password="", privacy_password="newPRIVpass1")
    assert r.status_code == 200, r.text
    assert saved("core") == {"auth_password": V3["auth_password"], "privacy_password": "newPRIVpass1"}
    if used:
        assert answers.seen[0][0]["snmp"]["auth_password"] == V3["auth_password"]
    # both empty is still no change, and a saved one that can't be read is never guessed
    assert "is empty" in rotate(signed_in, "core", auth_password="", privacy_password="").text
    Path(vault.key_file(environment())).unlink()
    r2 = rotate(signed_in, "core", auth_password="newAUTHpass1", privacy_password="")
    assert r2.status_code == 409 and "so enter each password" in r2.text
    assert_no_secret(form.text, r.text, r2.text)


def test_a_failed_check_keeps_the_old_secret_and_shows_the_engines_reason(
        engine, signed_in, answers):
    with_device(signed_in)
    answers.state, answers.reason = "failed", ("sw1.example.net didn't answer over SNMP with the "
                                               "new secret, so the engine kept the old one for "
                                               "every device.")
    r = rotate(signed_in, community=NEW)
    assert r.status_code == 409
    assert "kept the old secret of switches" in r.text
    assert "sw1.example.net didn&#39;t answer over SNMP" in r.text
    assert saved() == {"community": COMMUNITY}
    assert lines()[-1] == ("monitoring engine", {"name": "switches", "what": "rotation failed"})
    page = signed_in.get("/settings/snmp").text
    assert "kept the old secret of" in page and "didn&#39;t answer over SNMP" in page
    assert os.listdir(rotation.REQUESTS_DIR) == []
    assert NEW not in everything_written() + page


def test_a_slow_engine_is_finished_by_the_poll(engine, signed_in, answers, clean_env):
    with_device(signed_in)
    answers.state = None            # no word yet
    r = rotate(signed_in, community=NEW)
    assert r.status_code == 202 and "still checking" in r.text
    assert saved() == {"community": COMMUNITY}
    page = signed_in.get("/settings/snmp").text
    assert "about to change the secret of" in page
    # meanwhile, Settings adds no device with that credential
    r = signed_in.post("/settings/devices/add",
                       data={"name": "sw2.example.net", "address": "192.0.2.11",
                             "snmp": "switches"}, headers=SAME)
    assert r.status_code == 409 and "is changing the secret" in r.text
    # the engine ends it; the next poll saves the secret
    [(doc, _)] = answers.seen
    answers.say(doc["nonce"], "done", "Changed it for 1 device.")
    ENGINE = [engine]
    clean_env.setattr(poll, "_pin", lambda *a, **k: None)
    settings = load_settings()
    report = poll.Report()
    with db.connect(settings.db_path) as c:
        db.init(c)
        poll.run_cycle(c, settings, {"librenms": FakeLibreNMS(ENGINE[0])}, report,
                       configured=["librenms"], full=True)
    assert any("changed the secret of the SNMP credential switches" in ln
               for ln in report.lines), report.lines
    assert saved() == {"community": NEW}
    # (the poll acknowledged the engine's token beside it, #353)
    assert "monitor-snmp.json" not in os.listdir(rotation.REQUESTS_DIR)


def test_a_state_for_another_change_never_saves(engine, signed_in, answers, clean_env):
    """Only the engine's answer for the nonce that patchbay waits for counts:
    a state file left from an earlier change, or a replayed one, saves
    nothing. With no answer in 20 minutes, the change ends as failed, and the
    request goes: the engine would refuse it as too old anyway."""
    with_device(signed_in)
    answers.state = None
    rotate(signed_in, community=NEW)
    answers.say(OTHER, "done", "Changed it for 1 device.")
    with conn() as c:
        assert snmp_rotation.finish(c) is None
        p = snmp_rotation.pending(c)
        p["requested"] -= snmp_rotation.EXPIRE_S + 1
        db.set_state(c, snmp_rotation.PENDING_KEY, json.dumps(p))
        c.commit()
        last = snmp_rotation.finish(c)
    assert last["state"] == "failed" and "didn't take the request within 20 minutes" in last["reason"]
    assert saved() == {"community": COMMUNITY}
    assert os.listdir(rotation.REQUESTS_DIR) == []


def test_a_change_under_way_outlasts_the_expiry_but_not_two_hours(engine, signed_in, answers):
    """The engine checks each device, which takes time: a change it started
    doesn't expire after 20 minutes. One it never ends (its container gone)
    ends as failed after 2 hours, and Settings can ask again."""
    with_device(signed_in)
    answers.state = None
    rotate(signed_in, community=NEW)
    [(doc, _)] = answers.seen
    answers.say(doc["nonce"], "in-progress")

    def age(seconds):
        with conn() as c:
            p = snmp_rotation.pending(c)
            p["requested"] = time.time() - seconds
            db.set_state(c, snmp_rotation.PENDING_KEY, json.dumps(p))
            c.commit()

    age(snmp_rotation.STUCK_S - 60)
    with conn() as c:
        assert snmp_rotation.finish(c) is None
    assert "checking the devices that use" in signed_in.get("/settings/snmp").text
    age(snmp_rotation.STUCK_S + 1)
    with conn() as c:
        last = snmp_rotation.finish(c)
    assert last["state"] == "failed" and "didn't end it within 2 hours" in last["reason"]
    assert saved() == {"community": COMMUNITY}
    assert "monitor-snmp.json" not in os.listdir(rotation.REQUESTS_DIR)
    assert lines()[-1][1]["what"] == "rotation failed"
    answers.state = "done"
    assert rotate(signed_in, community=NEW).status_code == 200


def test_a_change_that_ended_since_the_last_poll_doesnt_block_the_next(
        engine, signed_in, answers):
    with_device(signed_in)
    answers.state = None
    rotate(signed_in, community=NEW)
    [(doc, _)] = answers.seen
    answers.say(doc["nonce"], "failed", "sw1.example.net didn't answer over SNMP.")
    answers.state = "done"
    r = rotate(signed_in, community="an0therCOMMUNITY")
    assert r.status_code == 200, r.text
    assert saved() == {"community": "an0therCOMMUNITY"}
    assert [w["what"] for _, w in lines()[-4:]] == [
        "rotation requested", "rotation failed", "rotation requested", "rotated"]


def test_a_request_that_cant_be_written_ends_the_change(engine, signed_in, answers, clean_env):
    """patchbay records the change before it writes the request: when the
    write fails, the change ends as failed at once, and nothing waits."""
    with_device(signed_in)

    def full(doc):
        raise OSError(28, "No space left on device")
    clean_env.setattr(rotation, "write_snmp", full)
    r = rotate(signed_in, community=NEW)
    assert r.status_code == 503 and "No space left on device" in r.text
    with conn() as c:
        assert snmp_rotation.pending(c) is None
    assert saved() == {"community": COMMUNITY}
    assert [w["what"] for _, w in lines()[-2:]] == ["rotation requested", "rotation failed"]
    page = signed_in.get("/settings/snmp").text
    assert "couldn&#39;t write the request" in page or "couldn't write the request" in page
    assert NEW not in everything_written() + page


def test_a_request_is_written_only_after_its_change_is_recorded(engine, signed_in, answers,
                                                                clean_env):
    with_device(signed_in)
    answers.state = None
    seen = []
    original = rotation.write_snmp

    def write(doc):
        with conn() as c:
            p = snmp_rotation.pending(c)
        seen.append(p and p["nonce"] == doc["nonce"])
        original(doc)
    clean_env.setattr(rotation, "write_snmp", write)
    assert rotate(signed_in, community=NEW).status_code == 202
    assert seen == [True]


def test_settings_adds_no_device_with_a_credential_whose_change_began_meanwhile(
        engine, signed_in, answers, clean_env):
    """The add checks for a change before it asks the engine, and again under
    the write lock before it saves the device to patchbay's list."""
    from patchbay import web
    with_device(signed_in)
    answers.state = None
    calls = []
    real = web._snmp_busy

    def busy():
        calls.append(1)
        if len(calls) == 1:
            return None             # the first check, before the change began
        return real()
    original_add = web.managed_devices.add

    def add(*a, **k):
        found = original_add(*a, **k)
        assert rotate(signed_in, community=NEW).status_code == 202
        return found
    clean_env.setattr(web, "_snmp_busy", busy)
    clean_env.setattr(web.managed_devices, "add", add)
    r = signed_in.post("/settings/devices/add",
                       data={"name": "sw2.example.net", "address": "192.0.2.11",
                             "snmp": "switches"}, headers=SAME)
    assert r.status_code == 409 and "is changing the secret" in r.text
    assert "sw2.example.net" not in [d["name"] for d in stored().doc["devices"]]


def test_one_change_at_a_time_and_never_to_the_same_secret(engine, signed_in, answers):
    with_device(signed_in)
    r = rotate(signed_in, community=COMMUNITY)
    assert r.status_code == 409 and "saved for it already" in r.text
    answers.state = None
    assert rotate(signed_in, community=NEW).status_code == 202
    r = rotate(signed_in, community="an0therCOMMUNITY")
    assert r.status_code == 409 and "still changing the secret" in r.text
    assert len(answers.seen) == 1


def test_an_empty_secret_is_refused_and_nothing_is_written(engine, signed_in, answers):
    with_device(signed_in)
    r = rotate(signed_in, community="")
    assert r.status_code == 409 and "community is empty" in r.text
    assert answers.seen == [] and os.listdir(rotation.REQUESTS_DIR) == []


def test_a_credential_that_no_device_uses_is_saved_at_once(engine, signed_in, answers):
    assert form_credential(signed_in, V2C).status_code == 303
    r = rotate(signed_in, community=NEW)
    assert r.status_code == 200 and "had nothing to change" in r.text
    assert saved() == {"community": NEW} and answers.seen == []


def test_without_the_requests_folder_nothing_changes(engine, signed_in, clean_env, tmp_path):
    clean_env.setattr(rotation, "REQUESTS_DIR", str(tmp_path / "none"))
    clean_env.setattr(rotation, "LINK_DIR", str(engine.link))
    with_device(signed_in)
    r = rotate(signed_in, community=NEW)
    assert r.status_code == 409 and "requests folder" in r.text
    assert saved() == {"community": COMMUNITY} and lines()[-1][1]["what"] == "saved"


def test_from_another_site_or_signed_out_nothing_changes(engine, signed_in, answers, clean_env):
    with_device(signed_in)
    r = signed_in.post("/settings/devices/credential/rotate",
                       data={"name": "switches", "step": "save", "community": NEW},
                       headers={"Origin": "http://evil.example.net"})
    assert r.status_code == 403 and answers.seen == []


def test_the_restore_step_leaves_a_changing_credentials_devices_alone(
        engine, signed_in, answers, clean_env):
    with_device(signed_in)
    answers.state = None
    rotate(signed_in, community=NEW)
    engine.devices.clear()          # the engine lost it meanwhile
    clean_env.setattr(poll, "_pin", lambda *a, **k: None)
    settings = load_settings()
    report = poll.Report()
    with db.connect(settings.db_path) as c:
        db.init(c)
        poll.run_cycle(c, settings, {"librenms": FakeLibreNMS(engine)}, report,
                       configured=["librenms"], full=True)
    assert len(engine.posts()) == 1, report.lines        # only the first add
    # once it ends, the next poll adds it again, with the new secret
    [(doc, _)] = answers.seen
    answers.say(doc["nonce"], "done", "Changed it for 0 devices. The engine doesn't have "
                                      "sw1.example.net.")
    report = poll.Report()
    with db.connect(settings.db_path) as c:
        poll.run_cycle(c, settings, {"librenms": FakeLibreNMS(engine)}, report,
                       configured=["librenms"], full=True)
    assert engine.posts()[-1]["community"] == NEW


def test_a_credential_whose_change_waits_cant_be_removed(engine, signed_in, answers):
    with_device(signed_in)
    answers.state = None
    rotate(signed_in, community=NEW)
    with conn() as c:
        p = snmp_rotation.pending(c)
    assert p["credential"] == "switches"
    # the device goes, then the credential would be free, but its change waits
    r = signed_in.post("/settings/devices/remove", data={"name": "sw1.example.net",
                                                          "confirmed": "yes"}, headers=SAME)
    assert r.status_code == 200
    r = signed_in.post("/settings/devices/credential/remove", data={"name": "switches"},
                       headers=SAME)
    assert r.status_code == 409 and "is still changing the secret" in r.text


def test_a_secret_saved_after_the_credential_changed_isnt_saved(engine, signed_in, answers):
    """The engine says done, but the credential went away on Settings (as an
    import from the command line could do): the history says how it ended,
    and patchbay saves nothing."""
    with_device(signed_in)
    answers.state = None
    rotate(signed_in, community=NEW)
    [(doc, _)] = answers.seen
    with conn() as c:
        c.execute("DELETE FROM snmp_secrets")
        stored_doc = store.read(c).doc
        store._store(c, stored_doc, {**stored_doc, "devices": [], "snmp_credentials": []})
        c.commit()
    answers.say(doc["nonce"], "done", "Changed it for 1 device.")
    with conn() as c:
        last = snmp_rotation.finish(c)
    assert last["state"] == "unsaved" and "didn't save it" in last["reason"]
    assert saved() is None
    assert lines()[-1][1]["what"] == "rotated in the engine only"
    page = signed_in.get("/settings/snmp").text
    assert "patchbay didn&#39;t save it" in page or "patchbay didn't save it" in page


def test_the_import_command_still_refuses_a_new_secret_in_use_and_says_where(engine, signed_in):
    with_device(signed_in)
    with conn() as c, pytest.raises(store.DevicesRefused, match="Change its secret on Settings"):
        store.change_devices(c, environment(), "test", lambda doc: doc,
                             {"switches": {"community": NEW}})


def test_the_request_is_the_only_file_with_a_secret(engine, signed_in, answers):
    """While a change waits, the request holds the secret; the state file
    and every other file in the two folders never do."""
    with_device(signed_in)
    answers.state = None
    rotate(signed_in, community=NEW)
    [(doc, _)] = answers.seen
    answers.say(doc["nonce"], "in-progress")
    holders = [name for folder in (rotation.REQUESTS_DIR, rotation.LINK_DIR)
               for name in os.listdir(folder)
               if NEW in open(os.path.join(folder, name)).read()]
    assert holders == ["monitor-snmp.json"]
    # in the database, the waiting secret is sealed for the credential
    with conn() as c:
        p = snmp_rotation.pending(c)
        assert NEW not in json.dumps(p)
        assert store.Vault(environment()).open(store.snmp_purpose("switches"), p["sealed"]) \
            == {"community": NEW}


def test_wait_returns_once_the_engine_ends_it(engine, requests_dir, signed_in, clean_env):
    with_device(signed_in)
    calls = []

    def state():
        calls.append(1)
        return {"nonce": "a" * 32, "state": "done" if len(calls) > 2 else "in-progress"}
    clean_env.setattr(rotation, "snmp_state", state)
    clean_env.setattr(snmp_rotation, "finish", lambda c: {"state": "done"})
    with conn() as c:
        start = time.monotonic()
        assert snmp_rotation.wait(c, "a" * 32, timeout=5, step=0.01) == {"state": "done"}
        assert time.monotonic() - start < 2
        assert snmp_rotation.wait(c, "b" * 32, timeout=0.05, step=0.01) is None


def test_the_search_finds_change_secret_and_the_overview_shows_a_change(
        engine, signed_in, answers):
    from patchbay import settings_nav
    hits = settings_nav.search("change secret")
    assert any("".join(part for part, _ in h["title"]) == "Change an SNMP credential's secret"
               and h["href"] == "/settings/snmp#snmp_credentials" for h in hits)
    with_device(signed_in)
    answers.state = None
    rotate(signed_in, community=NEW)
    overview = signed_in.get("/settings").text
    assert "changing the secret of switches" in overview


def test_a_missing_key_is_replaced_only_by_changing_the_unreadable_secret(
        engine, signed_in, answers):
    with_device(signed_in)
    key = Path(vault.key_file(environment()))
    was = key.read_bytes()
    key.unlink()
    assert "put the key file back" in html.unescape(signed_in.get("/settings/snmp").text)
    r = form_credential(signed_in, V3)
    assert r.status_code == 409 and "Put it back" in html.unescape(r.text) and not key.exists()
    r = rotate(signed_in, community=NEW)
    assert r.status_code == 200 and saved() == {"community": NEW}
    assert key.exists() and key.read_bytes() != was


def test_a_secret_that_was_never_saved_doesnt_replace_a_missing_key(
        engine, signed_in, answers):
    with_device(signed_in)
    assert form_credential(signed_in, V3).status_code == 303
    with db.connect(environment()["PATCHBAY_DB"]) as c:
        c.execute("DELETE FROM snmp_secrets WHERE name = 'switches'")
        c.commit()
    key = Path(vault.key_file(environment()))
    key.unlink()
    r = rotate(signed_in, community=NEW)
    assert r.status_code == 409 and "Put it back" in html.unescape(r.text) and not key.exists()
    assert not answers.seen


@pytest.mark.parametrize("gone", [False, True])
def test_a_lost_key_with_a_credential_in_use_and_a_source_in_the_env_file(
        engine, signed_in, answers, clean_env, tmp_path, capsys, gone):
    """The credential can't be deleted while a device uses it, and deleting
    the device loses its history, so the way out is a new key."""
    with_device(signed_in)
    for var, v in (("URL", "https://unifi.example.net"), ("USER", "u"), ("PASS", "FAKE-uni")):
        clean_env.setenv(f"UNIFI_{var}", v)
    with db.connect(environment()["PATCHBAY_DB"]) as c:
        db.save_configured_sources(c, ["unifi", "pfsense"] if gone else ["unifi"])
        c.commit()
    key = Path(vault.key_file(environment()))
    key.unlink()
    before, devices = stored().doc, json.dumps(engine.devices, default=str)
    says = [html.unescape(r.text) for r in (
        rotate(signed_in, community=NEW), signed_in.get("/settings/sources"))]
    r = signed_in.post("/settings/source/start", json={"without": ["pfsense"]}, headers=SAME)
    if gone:
        assert r.status_code == 409
        says.append(r.json()["detail"])
    for text in says:
        assert "settings import --new-key" in text
        assert text.index("settings import --new-key") < text.index("delete what it encrypted")
    f = str(tmp_path / "now.toml")
    assert cli.main(["settings", "export", f]) == 0
    capsys.readouterr()
    assert cli.main(["settings", "import", "--dry-run", "--new-key", f]) == 0
    assert "would make a new key file" in capsys.readouterr().err and not key.exists()
    assert cli.main(["settings", "import", "--new-key", f]) == 0
    assert f"made a new key file, {key}" in capsys.readouterr().err and key.exists()
    if gone:
        assert "sources" not in stored().doc
        r = signed_in.post("/settings/source/start", json={"without": ["pfsense"]}, headers=SAME)
        assert r.status_code == 200, r.text
    with db.connect(environment()["PATCHBAY_DB"]) as c:
        store.ensure(c, environment())
    assert [e["source"] for e in stored().doc["sources"]] == ["unifi"]
    assert load_settings().unifi_pass == "FAKE-uni"
    assert rotate(signed_in, community=NEW).status_code == 200
    assert saved() == {"community": NEW}
    assert {k: v for k, v in stored().doc.items() if k != "sources"} == before
    assert json.dumps(engine.devices, default=str) == devices
