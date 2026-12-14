"""SSH algorithms by model for the managed config backup engine (#448).

Settings takes, for an Oxidized model, the key exchange, ciphers, MACs, and
host key types that the engine puts first, each only from a fixed list.
patchbay writes them under the managed config's `models:`, as Oxidized's
ssh_kex, ssh_encryption, ssh_hmac, and ssh_host_key, and the engine's host
key scan uses the same ones. Nothing off the list reaches the config: the
setting's check refuses it, and the write checks each name again.
"""

import json
import re
import shutil
import subprocess
import types

import pytest

from patchbay import config_backup as cb, host_keys, login_view, poll, settings_store as st
from patchbay.config import load_settings
from patchbay.settings_view import Refused
from tests.test_config_backup import (DEVICES, IMAGE, SAME, _set, _two,  # noqa: F401
                                      client, conn, engine, env)
from tests.test_host_keys import ED_A, _list, _service, needs_ruby

LEGACY = {"model": "ios", "kex": ["diffie-hellman-group1-sha1"], "encryption": ["aes256-cbc"],
          "host_key": ["ssh-rsa"]}
BLOCK = ('models:\n'
         '  "ios":\n'
         '    vars:\n'
         '      ssh_kex: "diffie-hellman-group1-sha1"\n'
         '      ssh_encryption: "aes256-cbc"\n'
         '      ssh_host_key: "ssh-rsa"\n')


# --- the setting ------------------------------------------------------------------

def test_the_lists_are_the_engines():
    """hostkeys.rb has the same lists, under Oxidized's variables: what one
    takes, the other does."""
    text = (IMAGE / "hostkeys.rb").read_text()
    block = text.split("SSH_ALGORITHMS = {", 1)[1].split("}.freeze", 1)[0]
    ruby = {var: m.split() for var, m in re.findall(r"'(ssh_\w+)' => %w\[([^\]]*)\]", block)}
    assert ruby == {cb.SSH_VARS[k]: list(v) for k, v in st.SSH_ALGORITHMS.items()}
    options = dict(re.findall(r"'(ssh_\w+)' => :(\w+)", text.split("SSH_OPTIONS = {", 1)[1]
                                                            .split("}.freeze", 1)[0]))
    assert options == {v: k for k, v in cb.SSH_VARS.items()}
    # the legacy names that the issue asks for, and never `none`
    for name in ("diffie-hellman-group1-sha1", "diffie-hellman-group14-sha1", "aes256-cbc",
                 "aes128-cbc", "3des-cbc", "hmac-sha1", "ssh-rsa"):
        assert any(name in v for v in st.SSH_ALGORITHMS.values()), name
    assert all("none" not in v for v in st.SSH_ALGORITHMS.values())
    assert all(re.fullmatch(r"[a-z0-9][a-z0-9@.-]{0,63}", n)
               for v in st.SSH_ALGORITHMS.values() for n in v)


def test_an_entry_with_names_from_the_list_is_taken():
    assert st.check_entry("ssh_algorithms", LEGACY) == LEGACY
    assert st.check_entry("ssh_algorithms", {"model": "IOS", "hmac": ["hmac-sha1", "hmac-md5"]}) == {
        "model": "ios", "hmac": ["hmac-sha1", "hmac-md5"]}


@pytest.mark.parametrize("value", [
    ["none"], ["+aes256-cbc"], ["-aes256-cbc"], ["^aes256-cbc"], ["AES256-CBC"], [" aes256-cbc"],
    ["aes256-cbc\n"], ['aes256-cbc"'], ["aes256-cbc,aes128-cbc"], "aes256-cbc", [], [1], [True],
    ["aes256-cbc", "aes256-cbc"], ["aes256-cbc\nssh_port: 2222"], ["blowfish-cbc"], [None],
    ["diffie-hellman-group1-sha1"],         # a key exchange, not a cipher
])
def test_a_name_off_the_list_is_refused(value):
    with pytest.raises(st.BadField, match="encryption must list"):
        st.check_entry("ssh_algorithms", {"model": "ios", "encryption": value})


@pytest.mark.parametrize("model", ["model", "outputs", "i os", 'ios"', "ios:", "io\ns", "",
                                   "a" * 41, "ios/../x"])
def test_a_model_that_isnt_an_oxidized_name_is_refused(model):
    with pytest.raises(ValueError):
        st.check_entry("ssh_algorithms", {"model": model, "kex": ["diffie-hellman-group1-sha1"]})


def test_an_entry_needs_an_algorithm_and_knows_its_fields():
    with pytest.raises(ValueError, match="names no algorithms"):
        st.check_entry("ssh_algorithms", {"model": "ios"})
    with pytest.raises(ValueError, match="unknown field"):
        st.check_entry("ssh_algorithms", {"model": "ios", "kex": ["diffie-hellman-group1-sha1"],
                                          "ssh_port": "2222"})


def test_the_settings_file_round_trip():
    doc = {"ssh_algorithms": [LEGACY]}
    text = st.to_toml(doc)
    assert ('[[ssh_algorithms]]\nmodel = "ios"\nkex = ["diffie-hellman-group1-sha1"]\n'
            'encryption = ["aes256-cbc"]\nhost_key = ["ssh-rsa"]\n') in text
    assert st.from_toml(text)["ssh_algorithms"] == [LEGACY]


# --- the engine's config -------------------------------------------------------------

def test_without_any_the_config_is_as_before():
    """An upgrade changes nothing in the config, so the engine doesn't restart."""
    assert cb.render_config({}) == (cb.CONFIG_TEXT, [])
    assert "models:" not in cb.CONFIG_TEXT


def test_the_config_gets_them_under_models():
    text, skipped = cb.render_config({"ssh_algorithms": [
        LEGACY, {"model": "procurve", "kex": ["diffie-hellman-group14-sha1",
                                              "diffie-hellman-group1-sha1"],
                 "hmac": ["hmac-sha1"]}]})
    assert skipped == []
    assert text == cb.CONFIG_TEXT + BLOCK + (
        '  "procurve":\n'
        '    vars:\n'
        '      ssh_kex: "diffie-hellman-group14-sha1,diffie-hellman-group1-sha1"\n'
        '      ssh_hmac: "hmac-sha1"\n')


@needs_ruby
def test_ruby_reads_the_config_as_oxidized_does():
    """Oxidized reads its config with Ruby's YAML: the models are strings,
    and each variable a string that its SSH input splits on commas."""
    text, _ = cb.render_config({"ssh_algorithms": [
        LEGACY, {"model": "true", "kex": ["curve25519-sha256"]},
        {"model": "123", "hmac": ["hmac-sha1"]}]})
    got = subprocess.run(
        ["ruby", "-ryaml", "-rjson", "-e",
         "puts JSON.dump(YAML.safe_load($stdin.read, permitted_classes: [], aliases: false)['models'])"],
        input=text, capture_output=True, text=True, check=True).stdout
    assert json.loads(got) == {
        "123": {"vars": {"ssh_hmac": "hmac-sha1"}},
        "ios": {"vars": {"ssh_kex": "diffie-hellman-group1-sha1", "ssh_encryption": "aes256-cbc",
                         "ssh_host_key": "ssh-rsa"}},
        "true": {"vars": {"ssh_kex": "curve25519-sha256"}}}


@pytest.mark.parametrize("entry", [
    {"model": "ios", "kex": ['diffie-hellman-group1-sha1"\n  ssh_port: "2222']},
    {"model": "ios", "encryption": ["none"]},
    {"model": "ios", "hmac": ["none"]},
    {"model": "ios", "kex": ["+diffie-hellman-group1-sha1"]},
    {"model": 'ios":\n    vars:\n      ssh_port: "2222"\n  "x', "kex": ["diffie-hellman-group1-sha1"]},
    {"model": "ios", "kex": "diffie-hellman-group1-sha1"},
    {"model": "ios", "kex": ["diffie-hellman-group1-sha1"], "ssh_port": "2222"},
    {"model": "ios"},
    ["ios"],
    "ios",
])
def test_the_write_checks_each_entry_again(entry):
    """Settings and the import refuse these, and reading the settings drops
    them: the write refuses them too, and names only a model that is one."""
    text, skipped = cb.render_config({"ssh_algorithms": [entry, {**LEGACY, "model": "eos"}]})
    assert text == cb.CONFIG_TEXT + BLOCK.replace('"ios"', '"eos"')
    assert "2222" not in text and "none" not in text and "+" not in text.split("models:")[1]
    named = entry.get("model") if isinstance(entry, dict) else None
    assert skipped == ["model ios" if named == "ios" else "an entry"]


def test_a_name_slipped_into_the_list_still_cant_break_the_config(monkeypatch):
    """Even a name added to the list by mistake can't add a line or a key:
    each one must look like an algorithm's name."""
    bad = 'aes256-cbc"\n      ssh_port: "2222'
    monkeypatch.setitem(st.SSH_ALGORITHMS, "encryption", (*st.SSH_ALGORITHMS["encryption"], bad,
                                                          "none"))
    for name in (bad, "none"):
        text, skipped = cb.render_config({"ssh_algorithms": [
            {"model": "ios", "encryption": [name]}]})
        assert text == cb.CONFIG_TEXT and skipped == ["model ios"]


def test_a_second_entry_for_a_model_is_left_out():
    text, skipped = cb.render_config({"ssh_algorithms": [LEGACY, {**LEGACY, "kex": ["ecdh-sha2-nistp256"]}]})
    assert text == cb.CONFIG_TEXT + BLOCK and skipped == ["model ios"]


def test_the_write_puts_them_in_the_engines_config(conn, env, engine):
    _two(conn, env)
    _set(conn, env, {"ssh_algorithms": [LEGACY]})
    done = cb.write(conn, env, load_settings())
    assert done.state == "written" and done.ssh_skipped == ()
    assert (engine.configs / "config").read_text() == cb.CONFIG_TEXT + BLOCK
    # the history says what changed, as for any setting
    assert any("model ios: key exchange diffie-hellman-group1-sha1; ciphers aes256-cbc; "
               "host key types ssh-rsa" in json.dumps(h) for h in st.history(conn, 10))
    _set(conn, env, {"ssh_algorithms": []})
    cb.write(conn, env, load_settings())
    assert (engine.configs / "config").read_text() == cb.CONFIG_TEXT


def test_the_poll_names_what_the_config_leaves_out(conn, env, engine, monkeypatch):
    monkeypatch.setattr(cb, "write", lambda *a, **k: cb.Status(
        "current", None, 1, ssh_skipped=("model ios", "an entry")))
    report = poll.Report()
    poll._config_backup(conn, load_settings(), report)
    text = "\n".join(report.lines)
    assert "the SSH algorithms of model ios aren't in its config" in text
    assert "the SSH algorithms of an entry aren't in its config" in text


# --- the page ----------------------------------------------------------------------------

def _ssh_form(**extra):
    return {"old": "", "rid": "", "model": "ios", "kex": "diffie-hellman-group1-sha1",
            "encryption": "aes256-cbc", "hmac": "", "host_key": "ssh-rsa", **extra}


def test_a_signed_in_session_sets_a_models_algorithms(client, conn, env, engine):
    _two(conn, env)
    r = client.post("/settings/logins/ssh", data=_ssh_form(), headers=SAME)
    assert r.status_code == 303
    assert r.headers["location"] == "/settings/logins?ssh=saved#ssh-algorithms"
    assert st.read(conn).doc["ssh_algorithms"] == [LEGACY]
    # the engine gets them at once, as it gets the logins
    assert (engine.configs / "config").read_text() == cb.CONFIG_TEXT + BLOCK
    page = client.get("/settings/logins").text
    assert 'id="ssh-algorithms"' in page and "diffie-hellman-group1-sha1" in page
    assert '<th scope="col">MACs</th>' in page and "Edit ios" in page
    # an edit, in another order, and then the removal
    rid = login_view.ssh_id(st.read(conn).doc, "ios")
    r = client.post("/settings/logins/ssh", data=_ssh_form(
        old="ios", rid=rid, kex="diffie-hellman-group14-sha1, diffie-hellman-group1-sha1",
        encryption="", host_key=""), headers=SAME)
    assert r.status_code == 303
    assert st.read(conn).doc["ssh_algorithms"] == [
        {"model": "ios", "kex": ["diffie-hellman-group14-sha1", "diffie-hellman-group1-sha1"]}]
    rid = login_view.ssh_id(st.read(conn).doc, "ios")
    r = client.post("/settings/logins/ssh/delete", data={"model": "ios", "rid": rid}, headers=SAME)
    assert r.status_code == 303 and not st.read(conn).doc.get("ssh_algorithms")
    assert (engine.configs / "config").read_text() == cb.CONFIG_TEXT


@pytest.mark.parametrize("typed", ["none", "aes256-cbc,none", "<b>x</b>", "aes256-cbc aes256-cbc",
                                   'aes256-cbc"\nssh_port: "2222', "AES256-CBC"])
def test_the_page_refuses_names_off_the_list(client, conn, env, engine, typed):
    _two(conn, env)
    r = client.post("/settings/logins/ssh", data=_ssh_form(encryption=typed), headers=SAME)
    assert r.status_code == 400 and "Ciphers" in r.text
    assert "<b>" not in r.text and "2222" not in r.text
    assert not st.read(conn).doc.get("ssh_algorithms")


def test_the_page_refuses_a_bad_model_or_nothing_at_all(client, conn, env, engine):
    r = client.post("/settings/logins/ssh", data=_ssh_form(model="model"), headers=SAME)
    assert r.status_code == 400 and "Model" in r.text
    r = client.post("/settings/logins/ssh", data=_ssh_form(kex="", encryption="", host_key=""),
                    headers=SAME)
    assert r.status_code == 400 and "at least one" in r.text
    client.post("/settings/logins/ssh", data=_ssh_form(), headers=SAME)
    r = client.post("/settings/logins/ssh", data=_ssh_form(), headers=SAME)
    assert r.status_code == 400 and "already" in r.text
    r = client.post("/settings/logins/ssh", data=_ssh_form(old="ios", rid="0" * 16), headers=SAME)
    assert r.status_code == 409
    r = client.post("/settings/logins/ssh/delete", data={"model": "ios", "rid": "0" * 16},
                    headers=SAME)
    assert r.status_code == 409 and st.read(conn).doc["ssh_algorithms"] == [LEGACY]


def test_only_a_signed_in_session_on_this_site_changes_them(client, conn, env, clean_env, engine):
    assert client.post("/settings/logins/ssh", data=_ssh_form()).status_code == 403   # no Origin
    assert not st.read(conn).doc.get("ssh_algorithms")
    from fastapi.testclient import TestClient

    from patchbay import web
    with TestClient(web.app, follow_redirects=False) as c:     # no session
        assert c.post("/settings/logins/ssh", data=_ssh_form(), headers=SAME).status_code in (401, 403)
    clean_env.setenv("PATCHBAY_AUTH", "none")
    clean_env.setenv("PATCHBAY_OPEN_SOURCE_EDITING", "on")
    with TestClient(web.app, follow_redirects=False) as c:
        assert c.post("/settings/logins/ssh", data=_ssh_form(), headers=SAME).status_code == 403
        assert c.post("/settings/logins/ssh/delete", data={"model": "ios", "rid": ""},
                      headers=SAME).status_code == 403
    assert not st.read(conn).doc.get("ssh_algorithms")


def test_the_settings_file_page_needs_sign_in_for_them(clean_env, engine):
    """The Settings file section imports them only for a signed-in session,
    as it does the logins."""
    import os
    from pathlib import Path

    from fastapi.testclient import TestClient

    from patchbay import db, web
    with db.connect(path := os.environ["PATCHBAY_DB"]) as c:
        db.init(c)
        c.commit()
        _set(c, dict(os.environ), {"devices": DEVICES})
    Path(st.settings_file(os.environ)).write_text(
        '[[ssh_algorithms]]\nmodel = "ios"\nkex = ["diffie-hellman-group1-sha1"]\n')
    with db.connect(path) as c:
        doc = st.read(c).doc
    picks = [x.id for x in st.diff(doc, st.with_file(doc, st.site_file(os.environ)))
             if x.setting == "ssh_algorithms"]
    assert len(picks) == 1
    with TestClient(web.app, follow_redirects=False) as c:
        r = c.post("/settings/import", json={"picks": picks}, headers=SAME)
    assert r.status_code == 403 and "sign-in" in r.text
    with db.connect(path) as c:
        assert not st.read(c).doc.get("ssh_algorithms")


def test_the_section_says_which_name_oxidized_reads_them_under():
    """Oxidized reads a model's settings under its class's name: an alias
    (cisco) and iosxe (IOSXE = IOS) read those of ios. The engine says
    which, and the section says so beside an entry that would do nothing."""
    doc = {"device_logins": [{"device": "a", "login": "l", "model": "iosxe"},
                             {"device": "b", "login": "l", "model": "ios"},
                             {"device": "c", "login": "l", "model": "cisco"}],
           "ssh_algorithms": [LEGACY, {**LEGACY, "model": "cisco"}, {**LEGACY, "model": "nosuch"}]}
    keys = types.SimpleNamespace(settings_names={"cisco": "ios", "iosxe": "ios"},
                                 lacks=lambda m: m not in ("ios", "iosxe", "cisco"))
    rows = {r["model"]: r for r in login_view._ssh_rows(doc, keys)}
    assert rows["ios"]["readers"] == ["cisco", "ios", "iosxe"] and not rows["ios"]["renamed"]
    assert rows["cisco"]["renamed"] == "ios" and not rows["cisco"]["odd"]
    assert rows["nosuch"]["odd"]
    # without the engine's word, nothing is said
    assert not any(r["renamed"] or r["odd"] for r in login_view._ssh_rows(doc, None))


def test_the_reader_takes_only_model_names_from_the_engine():
    got = host_keys._settings_names({"settings_names": {
        "cisco": "ios", "iosxe": "ios", "x": "x", "Bad Name": "ios", "a": 1, "b": "c d",
        "c" * 41: "ios"}})
    assert got == {"cisco": "ios", "iosxe": "ios"}
    assert host_keys._settings_names({"settings_names": ["cisco"]}) == {}


# --- the engine's host key scan -------------------------------------------------------------

def _config(folder, doc):
    text, _ = cb.render_config(doc)
    (folder / "config").write_text(text.replace(cb.ENGINE_DIR, str(folder)))


@needs_ruby
def test_the_scan_uses_the_models_algorithms(tmp_path):
    """Each device is asked with its model's algorithms first, as Oxidized
    connects; one whose model has none, with net-ssh's own order. An alias
    and iosxe get those of ios, which Oxidized reads for them."""
    (tmp_path / "models").write_text("cisco\nios\niosxe\njunos\n")
    folder, _, run = _service(tmp_path, {a: ED_A for a in (
        "192.0.2.10", "192.0.2.11", "192.0.2.12", "192.0.2.13")})
    _config(folder, {"ssh_algorithms": [LEGACY, {"model": "junos", "hmac": ["hmac-sha1"]}]})
    (folder / "router.db").write_text(_list(
        ("sw1", "192.0.2.10", "ios", "u", "p", "nil"),
        ("sw2", "192.0.2.11", "cisco", "u", "p", "nil"),
        ("sw3", "192.0.2.12", "iosxe", "u", "p", "nil"),
        ("fw1", "192.0.2.13", "junos", "u", "p", "nil")))
    done = run()
    assert done.returncode == 0, done.stderr
    asked = sorted((tmp_path / "asked").read_text().splitlines())
    assert asked == sorted([
        "--encryption aes256-cbc --host-key ssh-rsa --kex diffie-hellman-group1-sha1 -- "
        "192.0.2.10 192.0.2.11 192.0.2.12",
        "--hmac hmac-sha1 -- 192.0.2.13"])
    state = json.loads((folder / "hostkeys" / "state.json").read_text())
    assert state["settings_names"] == {"cisco": "ios", "iosxe": "ios"}
    assert {d["state"] for d in state["devices"].values()} == {"recorded"}


@needs_ruby
def test_the_scan_takes_only_what_patchbay_writes(tmp_path):
    """A config that isn't patchbay's, or a variable with a name off the
    list, gives the scan nothing of it: never an option that net-ssh would
    take, such as none or -aes256-ctr."""
    folder, _, run = _service(tmp_path, {"192.0.2.10": ED_A, "192.0.2.11": ED_A})
    text, _ = cb.render_config({"ssh_algorithms": [LEGACY]})
    text = text.replace('ssh_encryption: "aes256-cbc"', 'ssh_encryption: "aes256-cbc,none"')
    text = text.replace('ssh_kex: "diffie-hellman-group1-sha1"', 'ssh_kex: "-curve25519-sha256"')
    (folder / "config").write_text(text)
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", "p", "nil")))
    done = run()
    assert (tmp_path / "asked").read_text().splitlines() == ["--host-key ssh-rsa -- 192.0.2.10"]
    assert "left ssh_encryption of model ios out of the host key scan" in done.stdout
    assert "left ssh_kex of model ios out of the host key scan" in done.stdout
    # a config without patchbay's mark: none of it
    (folder / "config").write_text(text.replace(cb.MARK, "# mine"))
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", "p", "nil"),
                                            ("sw2", "192.0.2.11", "ios", "u", "p", "nil")))
    run()
    assert (tmp_path / "asked").read_text().splitlines()[-1] == "-- 192.0.2.11"


@needs_ruby
def test_the_scan_reads_no_yaml_object_or_alias(tmp_path):
    folder, _, run = _service(tmp_path, {"192.0.2.10": ED_A})
    text, _ = cb.render_config({"ssh_algorithms": [LEGACY]})
    for extra in ("x: !ruby/object:Object {}\n", "a: &a [1]\nb: *a\n"):
        (folder / "config").write_text(text + extra)
        (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", "p", "nil")))
        shutil.rmtree(folder / "hostkeys", ignore_errors=True)
        done = run()
        assert done.returncode == 0, done.stderr
        assert (tmp_path / "asked").read_text().splitlines()[-1] == "-- 192.0.2.10"


@needs_ruby
def test_one_address_is_asked_once(tmp_path):
    """Two devices at one address are one device to SSH: it is asked once,
    with the algorithms of the first, so the engine records one key."""
    folder, _, run = _service(tmp_path, {"192.0.2.10": ED_A})
    _config(folder, {"ssh_algorithms": [LEGACY]})
    (folder / "router.db").write_text(_list(("a", "192.0.2.10", "ios", "u", "p", "nil"),
                                            ("b", "192.0.2.10", "junos", "u", "p", "nil")))
    assert run().returncode == 0
    assert (tmp_path / "asked").read_text().splitlines() == [
        "--encryption aes256-cbc --host-key ssh-rsa --kex diffie-hellman-group1-sha1 -- 192.0.2.10"]


@needs_ruby
def test_a_model_file_of_the_engines_own_reads_its_own_settings(tmp_path):
    """model/iosxe.rb with its own class, which the loader takes, makes
    Oxidized read iosxe's settings under iosxe, not ios."""
    (tmp_path / "models").write_text("cisco\nios\niosxe\njunos\n")
    folder, _, run = _service(tmp_path, {"192.0.2.12": ED_A})
    (folder / "model").mkdir()
    (folder / "model" / "iosxe.rb").write_text("class IOSXE < Oxidized::Model; end\n")
    _config(folder, {"ssh_algorithms": [LEGACY, {"model": "iosxe", "hmac": ["hmac-sha1"]}]})
    (folder / "router.db").write_text(_list(("sw3", "192.0.2.12", "iosxe", "u", "p", "nil")))
    done = run()
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "asked").read_text().splitlines() == ["--hmac hmac-sha1 -- 192.0.2.12"]
    state = json.loads((folder / "hostkeys" / "state.json").read_text())
    assert "iosxe" not in state["settings_names"]


def test_a_file_without_them_keeps_them():
    """As for the logins: an import of a file that doesn't list them leaves
    them, or a device that needs them would lose its backups."""
    doc = {"ssh_algorithms": [LEGACY], "poll_interval": 300}
    assert st.with_file(doc, {"poll_interval": 60})["ssh_algorithms"] == [LEGACY]
    assert st.with_file(doc, {"ssh_algorithms": []})["ssh_algorithms"] == []


def test_an_edit_needs_the_entrys_id():
    doc = {"ssh_algorithms": [LEGACY]}
    form = {k: [v] for k, v in _ssh_form(old="nosuch").items()}
    with pytest.raises(Refused, match="changed or were removed"):
        login_view.save_ssh(doc, form)
    with pytest.raises(Refused, match="changed or were removed"):
        login_view.remove_ssh(doc, "nosuch", "")
    text, skipped = cb.render_config({"ssh_algorithms": 3})
    assert text == cb.CONFIG_TEXT and skipped == ["an entry"]
