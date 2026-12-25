"""Config backup logins on Settings, and the device list that patchbay writes
for the managed config backup engine (#356, ADR-0007).

A login's password follows ADR-0005: encrypted with the key file, never shown
again, left out of exports, and recorded in the history without the secret.
It goes only to the devices, at the addresses, that it was saved for. The
engine's files are written whole, mode 0440 in the engine's group, only for
an engine that the stack runs, and never over a file that isn't patchbay's.
"""

import errno
import html
import json
import re
import os
import shutil
import sqlite3
import stat
import subprocess
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from patchbay import auth, cli, config_backup as cb, db, login_view, managed, poll, settings_store as st, vault
from patchbay.config import load_settings
from patchbay.settings_view import Refused

SAME = {"Origin": "http://testserver"}
SECRET = "Sw1tch-s3cret pass:word#"          # a space, a colon, a hash: all kept
SECRET2 = "an0ther-Secret-entirely"
ROOT = Path(__file__).resolve().parents[1]
IMAGE = ROOT / "images" / "config-backup"
LINK = {"format": 1, "role": "config-backup", "engine": "oxidized",
        "address": "http://config-backup:8888", "created": "2026-12-13T00:00:00Z"}
DEVICES = [{"name": "sw1", "address": "192.0.2.10"}, {"name": "sw2", "address": "2001:db8::2"},
           {"name": "sw3", "address": "192.0.2.12"}]


@pytest.fixture()
def engine(tmp_path, monkeypatch):
    """A managed config backup engine: its link file, and its folder."""
    link, configs = tmp_path / "link-config-backup", tmp_path / "configs"
    link.mkdir()
    configs.mkdir()
    (link / "config-backup.json").write_text(json.dumps(LINK))
    monkeypatch.setattr(managed, "CONFIG_BACKUP_DIR", str(link))
    monkeypatch.setattr(managed, "LINK_DIR", str(tmp_path / "no-link"))
    monkeypatch.setattr(cb, "CONFIGS_DIR", str(configs))
    return types.SimpleNamespace(link=link, configs=configs)


@pytest.fixture()
def env(clean_env):
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password("pw"))
    return {k: v for k, v in os.environ.items()}


@pytest.fixture()
def conn(env):
    with db.connect(env["PATCHBAY_DB"]) as c:
        db.init(c)
        c.commit()
        yield c


def _set(conn, env, doc_part, entered=None):
    doc_part = dict(doc_part)
    if "devices" in doc_part:
        _devices(conn, env, doc_part.pop("devices"))
    return st.change_logins(conn, env, "operator",
                            lambda doc, saved: ({**doc, **doc_part}, entered or {}))


def _devices(conn, env, devices):
    """The device list, as Settings changes it (#354): a device is removed
    and added again, never edited."""
    def drop(doc):
        return {**doc, "devices": [d for d in doc.get("devices", []) if d in devices]}

    def add(doc):
        have = doc.get("devices", [])
        return {**doc, "devices": have + [d for d in devices if d not in have]}
    st.change_devices(conn, env, "operator", drop)
    st.change_devices(conn, env, "operator", add)


def _two(conn, env, password=SECRET):
    """sw1 and sw2 on login `switches`."""
    return _set(conn, env, {
        "devices": DEVICES, "logins": [{"name": "switches", "user": "backup"}],
        "device_logins": [{"device": "sw1", "login": "switches", "model": "ios"},
                          {"device": "sw2", "login": "switches", "model": "procurve"}]},
        {"switches": password})


def _everywhere(conn, env):
    """Everything patchbay keeps or shows that a password must never be in."""
    rows = [tuple(r) for t in ("settings", "settings_history", "app_state")
            for r in conn.execute(f"SELECT * FROM {t}")]
    return json.dumps([rows, st.to_toml(st.read(conn).doc),
                       st.history(conn, 100)], default=str)


# --- the store ---------------------------------------------------------------

def test_a_login_password_is_encrypted_and_recorded_without_the_secret(conn, env):
    changes = _two(conn, env)
    assert [str(c) for c in changes if c.setting == st.LOGIN_SECRET] == \
        ["~ logins: login switches: password saved"]
    sealed = conn.execute("SELECT sealed FROM login_secrets").fetchone()[0]
    assert sealed.startswith("sealed:") and SECRET not in sealed
    assert SECRET not in _everywhere(conn, env)
    assert any(h["new"] == "login switches: password saved" for h in st.history(conn, 100))
    export = st.to_toml(st.read(conn).doc)
    assert "[[logins]]" in export and "backup" in export and "password" not in export.split(
        "[[logins]]")[1].split("[[")[0].replace("password_env", "")


def test_a_password_goes_only_where_it_was_saved_for(conn, env):
    _two(conn, env)
    vault = st.Vault(env)
    found, left = cb.nodes(st.read(conn).doc, st.read(conn).login_secrets, vault)
    assert [(n.name, n.address, n.password) for n in found] == \
        [("sw1", "192.0.2.10", SECRET), ("sw2", "2001:db8::2", SECRET)]
    # a device that moved to another address: its password isn't sent there
    moved = [dict(d, address="192.0.2.99") if d["name"] == "sw2" else d for d in DEVICES]
    _set(conn, env, {"devices": moved})
    found, left = cb.nodes(st.read(conn).doc, st.read(conn).login_secrets, vault)
    assert [n.name for n in found] == ["sw1"] and "select Edit on the device's row" in left["sw2"]
    # moving it back doesn't bring it back: the narrowing above encrypted it for sw1 alone
    _set(conn, env, {"devices": DEVICES})
    assert [n.name for n in cb.nodes(st.read(conn).doc, st.read(conn).login_secrets,
                                     vault)[0]] == ["sw1"]
    # entering it again covers both
    _set(conn, env, {}, {"switches": SECRET})
    assert len(cb.nodes(st.read(conn).doc, st.read(conn).login_secrets, vault)[0]) == 2


def test_taking_a_device_away_keeps_the_password_for_the_rest(conn, env):
    _two(conn, env)
    _set(conn, env, {"device_logins": [{"device": "sw1", "login": "switches", "model": "ios"}]})
    found, _ = cb.nodes(st.read(conn).doc, st.read(conn).login_secrets, st.Vault(env))
    assert [n.name for n in found] == ["sw1"]


def test_removing_a_login_removes_its_password(conn, env):
    _two(conn, env)
    _set(conn, env, {"logins": [], "device_logins": []})
    assert conn.execute("SELECT COUNT(*) FROM login_secrets").fetchone()[0] == 0


@pytest.mark.parametrize("bad", ["", "a\tb", "line\nbreak", "nil", "true", "false", "x" * 1025])
def test_a_password_the_device_list_cant_carry_is_refused(bad):
    with pytest.raises(ValueError):
        st.check_login_part(bad)


@pytest.mark.parametrize("name", ["PATCHBAY_MCP_TOKEN", "patchbay_x", "LIBRENMS_TOKEN",
                                  "UNIFI_PASS", "MYSQL_PASSWORD", "1BAD", "has space", "a-b",
                                  "PATCHBAY_KEY_PASSWORD", "patchbay_x_SECRET",
                                  "OPNSENSE_API_SECRET", "PFSENSE_API_SECRET"])
def test_an_import_cant_read_patchbays_own_variables(name):
    with pytest.raises(ValueError):
        st.check_env_name(name)


@pytest.mark.parametrize("name", ["AWS_SECRET_ACCESS_KEY", "HOME", "GITHUB_TOKEN",
                                  "SWITCH_PASSWORD_FILE", "SWITCH_password"])
def test_an_import_reads_only_a_variable_named_for_a_secret(name):
    with pytest.raises(ValueError, match="_PASSWORD, _SECRET, or _COMMUNITY"):
        st.check_env_name(name)


@pytest.mark.parametrize("name", ["SWITCH_BACKUP_PASSWORD", "CORE_SECRET", "LAB_COMMUNITY"])
def test_a_variable_named_for_a_secret_is_fine(name):
    assert st.check_env_name(f" {name} ") == name


def test_models_are_oxidized_model_names():
    assert st._model("IOS") == "ios"
    for bad in ("../ios", "model", "outputs", "i os", ""):
        with pytest.raises(ValueError):
            st._model(bad)


# --- the engine's files --------------------------------------------------------

def _mode(p):
    return stat.S_IMODE(p.stat().st_mode)


def test_patchbay_writes_both_files_whole_for_the_engines_group_alone(conn, env, engine):
    _two(conn, env)
    done = cb.write(conn, env, load_settings())
    assert (done.state, done.devices, done.left_out) == ("written", 2, {})
    config, listing = engine.configs / "config", engine.configs / "router.db"
    for p in (config, listing):
        assert _mode(p) == 0o440
        assert p.stat().st_gid == engine.configs.stat().st_gid
        assert p.read_text().splitlines()[0] == cb.MARK
    assert listing.read_text().splitlines()[-2:] == [
        f"sw1\t192.0.2.10\tios\tbackup\t{SECRET}\tnil",
        f"sw2\t2001:db8::2\tprocurve\tbackup\t{SECRET}\tnil"]
    text = config.read_text()
    assert "resolve_dns: false" in text and "default: csv" in text and SECRET not in text
    assert not [p for p in engine.configs.iterdir() if p.name.startswith(".patchbay-")]
    # nothing changed: nothing written, so the engine has nothing to reload
    before = listing.stat().st_mtime_ns, listing.stat().st_ino
    assert cb.write(conn, env, load_settings()).state == "current"
    assert (listing.stat().st_mtime_ns, listing.stat().st_ino) == before


def test_the_config_is_valid_yaml_with_a_tab_delimiter():
    yaml = pytest.importorskip("yaml")
    doc = yaml.safe_load(cb.CONFIG_TEXT)
    assert doc["source"]["csv"]["delimiter"] == "\t"
    assert doc["source"]["csv"]["map"] == {"name": 0, "ip": 1, "model": 2, "username": 3,
                                           "password": 4}
    # the enable password (#426), as the node's `enable` variable, which every
    # model with privileged mode reads (vars(:enable), IronWare's included)
    assert doc["source"]["csv"]["vars_map"] == {"enable": 5}
    # ...and only beside a config whose web listener, which would show vars, is off
    assert doc["extensions"]["oxidized-web"]["load"] is False
    # host keys checked (#425), and the devices read from the engine's copy of the list
    assert doc["input"]["ssh"]["secure"] is True
    assert doc["source"]["csv"]["file"] == f"{cb.ENGINE_DIR}/{cb.KEYED}"


def test_nothing_is_claimed_before_a_device_has_a_login(conn, env, engine):
    assert cb.write(conn, env, load_settings()).state == "idle"
    assert list(engine.configs.iterdir()) == []


def test_an_emptied_list_stays_patchbays(conn, env, engine):
    _two(conn, env)
    cb.write(conn, env, load_settings())
    _set(conn, env, {"logins": [], "device_logins": []})
    assert cb.write(conn, env, load_settings()).state == "written"
    lines = (engine.configs / "router.db").read_text().splitlines()
    assert lines[0] == cb.MARK and all(ln.startswith("#") for ln in lines)


@pytest.mark.parametrize("name", ["config", "router.db"])
def test_a_hand_written_file_is_never_overwritten(conn, env, engine, name):
    (engine.configs / name).write_text("username: mine\n")
    _two(conn, env)
    done = cb.write(conn, env, load_settings())
    assert done.state == "hand-written" and name in done.why and SECRET not in done.why
    assert (engine.configs / name).read_text() == "username: mine\n"
    assert sorted(p.name for p in engine.configs.iterdir()) == [name]


def test_hand_written_files_dont_warn_before_there_is_a_login(conn, env, engine):
    (engine.configs / "router.db").write_text("sw1:192.0.2.10:ios\n")
    _set(conn, env, {"devices": DEVICES})
    report = poll.Report()
    poll._config_backup(conn, load_settings(), report)
    assert report.lines == []
    done = cb.status(conn, env, load_settings())
    assert done.state == "hand-written" and done.quiet
    # once a login exists, patchbay has something to write, so it says why it can't
    _two(conn, env)
    poll._config_backup(conn, load_settings(), report)
    assert "not patchbay's" in "\n".join(report.lines)


def test_a_link_in_the_folder_is_not_followed(conn, env, engine, tmp_path):
    outside = tmp_path / "outside"
    outside.write_text(cb.MARK + "\n")
    (engine.configs / "router.db").symlink_to(outside)
    _two(conn, env)
    assert cb.write(conn, env, load_settings()).state in ("unreachable", "hand-written")
    assert outside.read_text() == cb.MARK + "\n"


HAND_CONFIG = "username: admin\npassword: hand-written-s3cret\n"


def _denied(monkeypatch, name):
    """patchbay isn't the file's owner: the test is, and reads its own 0700
    file, so the read is refused as the engine's file refuses patchbay's."""
    real = cb._read

    def read(folder, n):
        if n == name:
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))
        return real(folder, n)
    monkeypatch.setattr(cb, "_read", read)


@pytest.mark.parametrize("name", ["config", "router.db"])
def test_a_hand_written_file_its_group_cant_read_names_the_file_and_the_fix(
        conn, env, engine, name, monkeypatch):
    """#480: a hand-written file of mode 0700 isn't a stack file problem:
    patchbay is in the group, and the folder is mounted. The warning names the
    file and the fix, never what the file holds."""
    hand = engine.configs / name
    hand.write_text(HAND_CONFIG)
    hand.chmod(0o700)
    _two(conn, env)
    read = cb._read
    _denied(monkeypatch, name)
    done = cb.write(conn, env, load_settings())
    assert done.state == "unreachable"
    assert f"can't read the config backup engine's {name} at {engine.configs}/{name}" in done.why
    assert "(mode 700)" in done.why and f"`chmod g+r {name}`" in done.why
    assert "restart the config backup engine" in done.why
    assert "Download the stack file" not in done.why
    assert "hand-written-s3cret" not in done.why and SECRET not in done.why
    assert hand.read_text() == HAND_CONFIG and stat.S_IMODE(hand.stat().st_mode) == 0o700
    assert sorted(p.name for p in engine.configs.iterdir()) == [name]
    # the poll says the same
    report = poll.Report()
    poll._config_backup(conn, load_settings(), report)
    said = "\n".join(report.lines)
    assert f"`chmod g+r {name}`" in said and "Download the stack file" not in said
    assert "hand-written-s3cret" not in said
    # once the engine gave its group read, it is a hand-written file, as before
    monkeypatch.setattr(cb, "_read", read)
    hand.chmod(0o740)
    assert cb.write(conn, env, load_settings()).state == "hand-written"


def test_an_unreadable_file_outside_the_folders_group_still_says_the_stack_file(
        conn, env, engine, monkeypatch):
    """patchbay outside the engine's group: the stack file adds it."""
    hand = engine.configs / "config"
    hand.write_text(HAND_CONFIG)
    hand.chmod(0o700)
    _two(conn, env)
    _denied(monkeypatch, "config")
    monkeypatch.setattr(cb.os, "getgroups", lambda: [])
    monkeypatch.setattr(cb.os, "getegid", lambda: -1)
    done = cb.write(conn, env, load_settings())
    assert done.state == "unreachable"
    assert "isn't in the group that owns it" in done.why and "Download the stack file" in done.why
    assert "hand-written-s3cret" not in done.why


def test_an_unreadable_file_that_isnt_the_engines_says_whose_it_is(conn, env, engine,
                                                                   monkeypatch):
    """A file of another owner: the engine can't change its mode, so the fix
    is chown and chmod on the host."""
    hand = engine.configs / "config"
    hand.write_text(HAND_CONFIG)
    hand.chmod(0o700)
    _two(conn, env)
    _denied(monkeypatch, "config")
    real = os.fstat

    def fstat(fd):      # the folder is the engine's: uid 4242, group 4343
        got = real(fd)
        if not stat.S_ISDIR(got.st_mode):
            return got
        return types.SimpleNamespace(st_uid=4242, st_gid=4343, st_mode=got.st_mode)
    monkeypatch.setattr(cb.os, "fstat", fstat)
    monkeypatch.setattr(cb.os, "getgroups", lambda: [4343])
    done = cb.write(conn, env, load_settings())
    assert done.state == "unreachable"
    assert f"it belongs to {os.geteuid()}:{hand.stat().st_gid}, not to the engine's user and " \
           "group (4242:4343)" in done.why
    assert "`chown 4242:4343 config` and `chmod g+r config`" in done.why
    assert "Download the stack file" not in done.why and "hand-written-s3cret" not in done.why


def test_an_unreadable_file_with_other_names_says_how_to_fix_it(conn, env, engine,
                                                                 monkeypatch, tmp_path):
    """The engine leaves a file with hard links alone, so a restart can't help."""
    hand = engine.configs / "config"
    hand.write_text(HAND_CONFIG)
    hand.chmod(0o700)
    os.link(hand, engine.configs / "other")
    _two(conn, env)
    _denied(monkeypatch, "config")
    done = cb.write(conn, env, load_settings())
    assert done.state == "unreachable" and "it has 2 names (hard links)" in done.why
    assert "`chmod g+r config`" in done.why and "restart" not in done.why
    assert "Download the stack file" not in done.why and "hand-written-s3cret" not in done.why


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens everything")
def test_a_folder_its_group_cant_open_names_in_says_so(conn, env, engine):
    """A folder that the group can list but not search: a real refusal."""
    (engine.configs / "config").write_text(HAND_CONFIG)
    _two(conn, env)
    engine.configs.chmod(0o600)
    try:
        done = cb.write(conn, env, load_settings())
    finally:
        engine.configs.chmod(0o755)
    assert done.state == "unreachable"
    assert "can't open the names in it (mode 600)" in done.why and "restart it" in done.why
    assert "Download the stack file" not in done.why and "hand-written-s3cret" not in done.why


def test_any_other_read_error_names_the_file_without_the_stack_file(conn, env, engine,
                                                                     monkeypatch):
    (engine.configs / "router.db").write_text("sw1:192.0.2.10:ios\n")
    _two(conn, env)
    real = cb._read

    def read(folder, n):
        if n == "router.db":
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return real(folder, n)
    monkeypatch.setattr(cb, "_read", read)
    done = cb.write(conn, env, load_settings())
    assert done.state == "unreachable"
    assert f"router.db at {engine.configs}/router.db: {os.strerror(errno.EIO)}" in done.why
    assert "Download the stack file" not in done.why


def test_a_link_in_place_of_a_file_says_so_without_the_stack_file(conn, env, engine, tmp_path):
    outside = tmp_path / "outside"
    outside.write_text(HAND_CONFIG)
    (engine.configs / "config").symlink_to(outside)
    _two(conn, env)
    done = cb.write(conn, env, load_settings())
    assert done.state == "unreachable"
    assert "config at" in done.why and "it is a link, which patchbay never reads through" in done.why
    assert "Download the stack file" not in done.why and "hand-written-s3cret" not in done.why
    assert outside.read_text() == HAND_CONFIG


def test_nothing_is_written_for_an_engine_the_stack_doesnt_run(conn, env, engine):
    (engine.link / "config-backup.json").unlink()
    _two(conn, env)
    assert cb.write(conn, env, load_settings()).state == "off"
    assert list(engine.configs.iterdir()) == []


def test_nothing_is_written_while_a_typed_source_takes_the_engines_place(conn, env, engine):
    # an Oxidized of your own is external: read-only
    st.change_sources(conn, env, "operator", lambda doc, saved: (
        {**doc, "sources": [{"source": "oxidized", "address": "http://oxidized.example.net:8888"}]},
        {}))
    _two(conn, env)
    assert cb.write(conn, env, load_settings()).state == "off"


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes anywhere")
def test_a_folder_its_group_cant_write_says_what_makes_it_writable(conn, env, engine,
                                                                  monkeypatch):
    # a volume that patchbay's container made first, mode 0755: the engine of
    # this release makes it 2770 when it starts
    engine.configs.chmod(0o555)
    try:
        _two(conn, env)
        done = cb.write(conn, env, load_settings())
        assert done.state == "unreachable" and "mode 555" in done.why
        assert "makes the folder writable by its group each time it starts" in done.why
        # patchbay outside the folder's group: the stack file is the fix
        monkeypatch.setattr(cb.os, "getgroups", lambda: [])
        monkeypatch.setattr(cb.os, "getegid", lambda: -1)
        done = cb.write(conn, env, load_settings())
        assert "isn't in the group that owns it" in done.why and "Download the stack file" in done.why
        assert list(engine.configs.iterdir()) == []
    finally:
        engine.configs.chmod(0o755)


def test_a_stack_file_without_the_folder_says_so(conn, env, engine):
    shutil.rmtree(engine.configs)
    _two(conn, env)
    done = cb.write(conn, env, load_settings())
    assert done.state == "unreachable" and "Download the stack file" in done.why


def test_the_poll_writes_the_list_and_never_quotes_a_password(conn, env, engine):
    _two(conn, env)
    _set(conn, env, {"devices": [dict(d, address="192.0.2.99") if d["name"] == "sw2" else d
                                 for d in DEVICES]})
    report = poll.Report()
    poll._config_backup(conn, load_settings(), report)
    text = "\n".join(report.lines)
    assert "wrote its device list (1 device)" in text and "sw2 isn't in its device list" in text
    assert SECRET not in text
    assert SECRET not in repr(cb.nodes(st.read(conn).doc, st.read(conn).login_secrets,
                                       st.Vault(env)))


# --- the page --------------------------------------------------------------------

@pytest.fixture()
def client(env, engine):
    from patchbay import web
    with TestClient(web.app, follow_redirects=False) as c:
        c.cookies.set(auth.SESSION_COOKIE, auth.session_token(load_settings(), "operator"))
        yield c


def _form(**extra):
    base = {"old": "", "rid": "", "name": "switches", "user": "backup", "password": SECRET,
            "device": ["sw1", "sw2"], "model.sw1": "ios", "model.sw2": "procurve"}
    return {**base, **extra}


def test_a_signed_in_session_adds_a_login_and_the_engine_gets_it_at_once(client, conn, env, engine):
    _set(conn, env, {"devices": DEVICES})
    r = client.post("/settings/logins", data=_form(), headers=SAME)
    assert r.status_code == 303 and r.headers["location"] == "/settings/logins?logins=saved"
    assert SECRET in (engine.configs / "router.db").read_text()
    page = client.get("/settings/logins").text
    assert 'id="logins"' in page and "switches" in page and SECRET not in page
    assert "The engine's device list has 2 devices." in page


def test_a_checklist_that_adds_a_device_to_a_saved_login_sends_it_the_password(client, conn, env, engine):
    _set(conn, env, {"devices": DEVICES})
    client.post("/settings/logins", data=_form(), headers=SAME)
    doc = st.read(conn)
    rid = login_view.login_id(doc.doc, doc.login_secrets, "switches")
    form = _form(old="switches", rid=rid, password="", device=["sw1", "sw2", "sw3"],
                 **{"model.sw3": "ios"})
    r = client.post("/settings/logins", data=form, headers=SAME)
    assert r.status_code == 303 and (engine.configs / "router.db").read_text().count(SECRET) == 3


def test_a_stale_page_is_refused(client, conn, env):
    _set(conn, env, {"devices": DEVICES})
    client.post("/settings/logins", data=_form(), headers=SAME)
    r = client.post("/settings/logins", data=_form(old="switches", rid="0" * 16), headers=SAME)
    assert r.status_code == 409


def test_a_refused_save_shows_the_form_as_typed_and_never_a_password(client, conn, env):
    _set(conn, env, {"devices": DEVICES})
    # a device is checked, and its model is empty
    form = _form(password=SECRET, enable=SECRET2, password_env="SW_PASSWORD", **{"model.sw2": ""})
    r = client.post("/settings/logins", data=form, headers=SAME)
    assert r.status_code == 400 and r.headers["content-type"].startswith("text/html")
    assert 'role="alert"' in r.text and "Nothing was saved" in r.text and "sw2" in r.text
    assert not r.text.lstrip().startswith("{")
    # what was typed comes back
    assert 'value="switches"' in r.text and 'value="backup"' in r.text
    assert 'value="SW_PASSWORD"' in r.text and 'value="ios"' in r.text
    assert 'value="sw1" checked' in r.text and 'value="sw2" checked' in r.text
    # the passwords do not
    assert SECRET not in r.text and SECRET2 not in r.text
    assert not st.read(conn).doc.get("logins")
    # the page's own form saves it once the model is there
    r = client.post("/settings/logins", data={**form, "model.sw2": "procurve"}, headers=SAME)
    assert r.status_code == 303


def test_a_refused_change_keeps_the_login_it_edits(client, conn, env):
    _set(conn, env, {"devices": DEVICES})
    client.post("/settings/logins", data=_form(), headers=SAME)
    doc = st.read(conn)
    rid = login_view.login_id(doc.doc, doc.login_secrets, "switches")
    r = client.post("/settings/logins", data=_form(old="switches", rid=rid, password="",
                                                   **{"model.sw2": ""}), headers=SAME)
    assert r.status_code == 400 and 'name="old" value="switches"' in r.text
    assert f'name="rid" value="{rid}"' in r.text and SECRET not in r.text
    assert "A saved password is never shown" in r.text


def test_a_stale_page_and_a_stale_removal_answer_with_a_page(client, conn, env):
    _set(conn, env, {"devices": DEVICES})
    client.post("/settings/logins", data=_form(), headers=SAME)
    r = client.post("/settings/logins/delete", data={"name": "switches", "rid": "0" * 16},
                    headers=SAME)
    assert r.status_code == 409 and r.headers["content-type"].startswith("text/html")
    assert "Reload it" in r.text and 'action="/settings/logins"' not in r.text
    assert "Back to Settings" in r.text


def test_any_refused_settings_form_is_a_page_but_a_script_still_gets_json(client):
    # a form post from another site: the browser sees the message
    r = client.post("/settings/logins/delete", data={"name": "x", "rid": "y"})
    assert r.status_code == 403 and r.headers["content-type"].startswith("text/html")
    assert 'role="alert"' in r.text and "say where it came from" in r.text
    # the Settings page's script posts JSON, and reads JSON
    r = client.post("/settings/value", json={"setting": "nope"}, headers=SAME)
    assert r.status_code == 400 and r.json()["detail"]


def test_another_site_cant_post(client, conn, env):
    _set(conn, env, {"devices": DEVICES})
    assert client.post("/settings/logins", data=_form()).status_code == 403
    assert not st.read(conn).doc.get("logins")


@pytest.mark.parametrize("override", [False, True])
def test_with_sign_in_off_nobody_changes_logins(clean_env, engine, override):
    if override:
        clean_env.setenv("PATCHBAY_OPEN_SOURCE_EDITING", "on")
    from patchbay import web
    with TestClient(web.app, follow_redirects=False) as c:
        assert c.post("/settings/logins", data=_form(), headers=SAME).status_code == 403
        assert c.post("/settings/devices/login", headers=SAME, data={
            "device": "sw1", "login": "switches", "model": "ios"}).status_code == 403
        page = c.get("/settings/logins").text
    assert "Device credentials take sign-in" in page and "Add a login" not in page


def test_with_sign_in_off_the_page_cant_import_logins(clean_env, engine):
    from patchbay import web
    with db.connect(db_path := os.environ["PATCHBAY_DB"]) as c:
        db.init(c)
        c.commit()
        _set(c, dict(os.environ), {"devices": DEVICES})
    Path(st.settings_file(os.environ)).write_text(
        '[[logins]]\nname = "switches"\nuser = "backup"\n'
        '[[device_logins]]\ndevice = "sw1"\nlogin = "switches"\nmodel = "ios"\n')
    with db.connect(db_path) as c:
        doc = st.read(c).doc
    picks = [x.id for x in st.diff(doc, st.with_file(doc, st.site_file(os.environ)))
             if x.setting in ("logins", "device_logins")]
    assert len(picks) == 2
    with TestClient(web.app, follow_redirects=False) as c:
        r = c.post("/settings/import", json={"picks": picks}, headers=SAME)
    assert r.status_code == 403 and "sign-in" in r.text
    with db.connect(db_path) as c:
        assert not st.read(c).doc.get("logins")


def test_removing_a_login_from_the_page(client, conn, env, engine):
    _set(conn, env, {"devices": DEVICES})
    client.post("/settings/logins", data=_form(), headers=SAME)
    doc = st.read(conn)
    rid = login_view.login_id(doc.doc, doc.login_secrets, "switches")
    r = client.post("/settings/logins/delete", data={"name": "switches", "rid": rid}, headers=SAME)
    assert r.status_code == 303
    assert SECRET not in (engine.configs / "router.db").read_text()
    assert not st.read(conn).login_secrets


def test_the_page_edit_refuses_what_the_list_cant_carry():
    doc = {"devices": DEVICES}
    with pytest.raises(Refused, match="Password"):
        login_view.save(doc, {}, {k: v if isinstance(v, list) else [v] for k, v in
                                  _form(password="tab\there").items()})
    with pytest.raises(Refused, match="sw2"):
        login_view.save(doc, {}, {k: v if isinstance(v, list) else [v] for k, v in
                                  _form(**{"model.sw2": ""}).items()})


# --- the switch from hand-written files (#470) -------------------------------------

FILE_PW = "fileSWITCHpasswordCANARY"     # in the hand-written files: never read, never shown
HAND_CONFIG = f"""---
username: backup-user
password: {FILE_PW}
rest: 0.0.0.0:8888
source:
  default: csv
  csv:
    file: "/home/oxidized/.config/oxidized/router.db"
    delimiter: !!str ":"
"""
HAND_LIST = f"sw1:192.0.2.10:ios\n{FILE_PW}:192.0.2.99:ios\n"


@pytest.fixture()
def hand(engine):
    (engine.configs / "config").write_text(HAND_CONFIG)
    (engine.configs / "router.db").write_text(HAND_LIST)
    return engine


def _keep_asked(conn):
    return conn.execute("SELECT 1 FROM app_state WHERE key = ?", (cb.KEEP_KEY,)).fetchone()


def _review(client):
    return client.post("/settings/logins/switch", data={}, headers=SAME)


def _confirm(client, page):
    plan = page.split('name="plan" value="', 1)[1].split('"', 1)[0]
    return client.post("/settings/logins/switch", data={"plan": plan, "confirmed": "yes"},
                       headers=SAME)


def test_settings_offers_the_switch_once_devices_have_logins(client, conn, env, hand):
    _set(conn, env, {"devices": DEVICES})
    page = client.get("/settings/logins").text
    assert 'action="/settings/logins/switch"' not in page       # nothing to write yet
    _two(conn, env)
    page = client.get("/settings/logins").text
    assert 'action="/settings/logins/switch"' in page
    import html
    assert "switch the engine to patchbay's files" in html.unescape(" ".join(page.split()))
    assert FILE_PW not in page and SECRET not in page
    # adoption from router.db is gone (#470)
    assert 'action="/settings/devices/adopt/backup"' not in client.get("/settings/devices").text
    assert client.post("/settings/devices/adopt/backup", data={}, headers=SAME).status_code in (404, 405)


def test_the_switch_review_changes_nothing_and_reads_no_file(client, conn, env, hand, monkeypatch):
    _two(conn, env)
    before = sorted((p.name, p.read_bytes()) for p in hand.configs.iterdir()), _everywhere(conn, env)
    r = _review(client)
    assert r.status_code == 200, r.text
    import html
    text = html.unescape(" ".join(r.text.split()))
    assert "Your hand-written <span class=\"mono\">config</span> and <span class=\"mono\">router.db</span> are kept" in text
    assert '<span class="mono">sw1</span>, <span class="mono">sw2</span>' in text
    assert "stops being backed up" in text and "turns off Oxidized's web listener" in text
    assert cb.ENGINE_REPO in text and cb.ENGINE_REPO in cb.CONFIG_TEXT
    assert FILE_PW not in r.text and SECRET not in r.text
    after = sorted((p.name, p.read_bytes()) for p in hand.configs.iterdir()), _everywhere(conn, env)
    assert after == before and not _keep_asked(conn)


def test_confirming_the_switch_keeps_copies_and_writes_patchbays(client, conn, env, hand, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    _two(conn, env)
    assert not cb.reads_repo(load_settings(), str(hand.configs))     # yours: the web API
    r = _confirm(client, _review(client).text)
    assert r.status_code == 200, r.text
    names = sorted(p.name for p in hand.configs.iterdir())
    kept = [n for n in names if ".hand-written-" in n]
    assert len(kept) == 2 and {n.split(".hand-written-")[0] for n in kept} == {"config", "router.db"}
    by = {n.split(".hand-written-")[0]: hand.configs / n for n in kept}
    assert by["config"].read_text() == HAND_CONFIG and by["router.db"].read_text() == HAND_LIST
    assert {stat.S_IMODE(p.stat().st_mode) for p in by.values()} == {0o440}
    written = (hand.configs / "router.db").read_text()
    assert written.startswith(cb.MARK) and SECRET in written and FILE_PW not in written
    assert (hand.configs / "config").read_text() == cb.CONFIG_TEXT
    assert cb.reads_repo(load_settings(), str(hand.configs))
    assert all(n in r.text for n in kept) and "2 devices" in r.text
    assert not _keep_asked(conn)
    assert FILE_PW not in r.text + caplog.text and SECRET not in r.text + caplog.text
    # done: the files are patchbay's, so there is nothing more to switch
    assert _review(client).status_code == 409
    assert 'action="/settings/logins/switch"' not in client.get("/settings/logins").text


@pytest.mark.parametrize("mine", ["config", "router.db"])
def test_the_switch_keeps_only_the_file_that_is_hand_written(client, conn, env, engine, mine):
    """One file is patchbay's and one isn't, as after a switch that stopped
    between the two writes: only the hand-written one is kept, and patchbay's
    files then replace both."""
    _two(conn, env)
    ours = {"config": cb.CONFIG_TEXT, "router.db": cb.LIST_HEAD}
    (engine.configs / "config").write_text(HAND_CONFIG if mine == "config" else ours["config"])
    (engine.configs / "router.db").write_text(HAND_LIST if mine == "router.db" else ours["router.db"])
    page = _review(client).text
    assert f'<span class="mono">{mine}</span>' in page and FILE_PW not in page
    r = _confirm(client, page)
    assert r.status_code == 200, r.text
    kept = [p.name for p in engine.configs.iterdir() if ".hand-written-" in p.name]
    assert len(kept) == 1 and kept[0].startswith(mine + ".hand-written-")
    assert (engine.configs / kept[0]).read_text() == (HAND_CONFIG if mine == "config" else HAND_LIST)
    assert (engine.configs / "config").read_text() == cb.CONFIG_TEXT
    assert (engine.configs / "router.db").read_text().startswith(cb.MARK)
    assert not _keep_asked(conn)


def test_the_switch_with_no_device_to_write_changes_nothing(client, conn, env, hand):
    _set(conn, env, {"devices": DEVICES})
    r = client.post("/settings/logins/switch", data={"confirmed": "yes", "plan": "x"}, headers=SAME)
    assert r.status_code == 409 and "Add the devices and their logins" in r.text
    assert sorted(p.name for p in hand.configs.iterdir()) == ["config", "router.db"]
    assert not _keep_asked(conn)


def test_a_switch_whose_review_went_stale_changes_nothing(client, conn, env, hand):
    _two(conn, env)
    page = _review(client).text
    _set(conn, env, {"device_logins": [{"device": "sw1", "login": "switches", "model": "ios"}]})
    r = _confirm(client, page)
    assert r.status_code == 409 and "changed since you opened the review" in r.text
    assert sorted(p.name for p in hand.configs.iterdir()) == ["config", "router.db"]
    assert (hand.configs / "router.db").read_text() == HAND_LIST and not _keep_asked(conn)


def test_the_switch_takes_a_signed_in_session_from_this_site(client, conn, env, hand, clean_env):
    _two(conn, env)
    page = _review(client).text
    plan = page.split('name="plan" value="', 1)[1].split('"', 1)[0]
    data = {"plan": plan, "confirmed": "yes"}
    assert client.post("/settings/logins/switch", data=data,
                       headers={"Origin": "http://elsewhere.example.net"}).status_code == 403
    client.cookies.clear()
    assert client.post("/settings/logins/switch", data=data, headers=SAME).status_code in (
        303, 401, 403)
    clean_env.setenv("PATCHBAY_AUTH", "none")
    from patchbay import web
    with TestClient(web.app, follow_redirects=False) as c:
        assert c.post("/settings/logins/switch", data=data, headers=SAME).status_code == 403
    assert sorted(p.name for p in hand.configs.iterdir()) == ["config", "router.db"]
    assert not _keep_asked(conn)


def test_a_failed_switch_is_finished_by_the_poll(client, conn, env, hand, monkeypatch):
    _two(conn, env)
    real = cb._put

    def refused(*a, **k):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(cb, "_put", refused)
    r = _confirm(client, _review(client).text)
    assert r.status_code == 200 and "tries again at each poll" in r.text
    assert (hand.configs / "router.db").read_text() == HAND_LIST     # never missing
    assert _keep_asked(conn)
    monkeypatch.setattr(cb, "_put", real)
    report = poll.Report()
    poll._config_backup(conn, load_settings(), report)
    assert (hand.configs / "router.db").read_text().startswith(cb.MARK)
    kept = sorted(p.name for p in hand.configs.iterdir() if ".hand-written-" in p.name)
    assert len(kept) == 2       # the failed try's copies are reused, never piled up
    assert not _keep_asked(conn)


def test_a_copy_that_cant_be_kept_leaves_the_file_as_it_is(conn, env, hand, monkeypatch):
    _two(conn, env)
    cb.ask_keep(conn)

    def no_copy(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(cb, "_keep", no_copy)
    assert cb.write(conn, env, load_settings()).state == "unreachable"
    assert (hand.configs / "config").read_text() == HAND_CONFIG
    assert (hand.configs / "router.db").read_text() == HAND_LIST
    assert _keep_asked(conn)


def test_the_files_stay_unless_the_switch_asked(conn, env, hand):
    _set(conn, env, {"devices": DEVICES})
    status = cb.write(conn, env, load_settings())
    assert status.state == "hand-written" and status.kept == ()
    cb.ask_keep(conn)          # asked, but no device to write: the engine keeps its list
    status = cb.write(conn, env, load_settings())
    assert status.state == "hand-written" and status.kept == ()
    assert sorted(p.name for p in hand.configs.iterdir()) == ["config", "router.db"]


def test_a_request_to_keep_the_files_lasts_a_week(conn, monkeypatch):
    cb.ask_keep(conn)
    assert cb._asked(conn)
    monkeypatch.setattr(cb.time, "time", lambda: 1e12)
    assert not cb._asked(conn)


# --- the settings file ---------------------------------------------------------------

def _import(tmp_path, env_vars, text, *dry):
    path = tmp_path / "import.toml"
    path.write_text(text)
    return cli.main(["settings", "import", str(path), *dry])


FILE = """
[[devices]]
name = "sw1"
address = "192.0.2.10"

[[logins]]
name = "switches"
user = "backup"
password_env = "SWITCH_BACKUP_PASSWORD"

[[device_logins]]
device = "sw1"
login = "switches"
model = "ios"
"""


def test_the_import_takes_the_password_from_the_variable_it_names(tmp_path, conn, env, clean_env,
                                                                  capsys):
    clean_env.setenv("SWITCH_BACKUP_PASSWORD", SECRET)
    assert _import(tmp_path, env, FILE) == 0
    out = capsys.readouterr()
    assert "login switches: password saved" in out.out and SECRET not in out.out + out.err
    # a device without an SNMP credential isn't one for the monitoring engine (#354)
    assert "monitoring engine" not in out.err
    stored = st.read(conn)
    assert len(cb.nodes(stored.doc, stored.login_secrets, st.Vault(os.environ))[0]) == 1
    # a job that repeats the import changes nothing, and a dry run says so too
    assert _import(tmp_path, env, FILE, "--dry-run") == 0
    assert "password saved" not in capsys.readouterr().out
    assert _import(tmp_path, env, FILE) == 0
    assert "already match" in capsys.readouterr().err
    # and the export names the variable, never the value
    exported = st.to_toml(st.read(conn).doc)
    assert 'password_env = "SWITCH_BACKUP_PASSWORD"' in exported and SECRET not in exported


@pytest.mark.parametrize("how", ["command", "page"])
def test_an_import_never_sends_a_saved_password_to_another_device(
        tmp_path, conn, env, clean_env, client, engine, how):
    """The file can come from elsewhere: a device that it gives a login waits,
    and a login that it renames has no password. Only the forms do more (#746)."""
    clean_env.setenv("SWITCH_BACKUP_PASSWORD", SECRET)
    # the page imports no device, so that one is there already
    file = FILE + '[[devices]]\nname = "sw9"\naddress = "192.0.2.19"\n'
    assert _import(tmp_path, env, file) == 0
    clean_env.delenv("SWITCH_BACKUP_PASSWORD")
    was = _opened(conn, env)
    more = file + """
[[device_logins]]
device = "sw9"
login = "switches"
model = "ios"
"""

    def bring(text):
        if how == "command":
            assert _import(tmp_path, env, text) == 0
            return
        Path(st.settings_file(os.environ)).write_text(text)
        doc = st.read(conn).doc
        picks = [x.id for x in st.diff(doc, st.with_file(doc, st.site_file(os.environ)))]
        r = client.post("/settings/import", json={"picks": picks}, headers=SAME)
        assert r.status_code == 200, r.text
    bring(more)
    got = st.read(conn)
    assert len(got.doc["device_logins"]) == 2 and _opened(conn, env) == was
    assert "sw9" in cb.nodes(got.doc, got.login_secrets, st.Vault(env))[1]
    bring(more.replace('"switches"', '"renamed"'))
    assert st.read(conn).login_secrets == {}


def test_an_import_without_logins_keeps_them(tmp_path, conn, env, clean_env):
    clean_env.setenv("SWITCH_BACKUP_PASSWORD", SECRET)
    _import(tmp_path, env, FILE)
    _import(tmp_path, env, 'poll_interval = 300\n')
    assert st.read(conn).doc["logins"] == [
        {"name": "switches", "user": "backup", "password_env": "SWITCH_BACKUP_PASSWORD"}]
    assert st.read(conn).login_secrets


def test_an_import_without_devices_keeps_where_the_password_goes(tmp_path, conn, env, clean_env):
    clean_env.setenv("SWITCH_BACKUP_PASSWORD", SECRET)
    _import(tmp_path, env, FILE)
    _import(tmp_path, env, 'poll_interval = 300\n')
    stored = st.read(conn)
    assert [e["device"] for e in stored.doc["device_logins"]] == ["sw1"]
    assert len(cb.nodes(stored.doc, stored.login_secrets, st.Vault(os.environ))[0]) == 1


def test_a_file_cant_name_patchbays_own_variable(tmp_path, conn, env, capsys):
    assert _import(tmp_path, env, FILE.replace("SWITCH_BACKUP_PASSWORD",
                                               "PATCHBAY_PASSWORD_HASH")) == 1
    assert "password_env" in capsys.readouterr().err


# --- the engine's image -----------------------------------------------------------------

def _shell_lib(tmp_path):
    """devices.sh, pointed at a folder and a list of models of the test's own
    (the image's list, which models.rb makes, #425)."""
    folder, models = tmp_path / "ox", tmp_path / "models"
    folder.mkdir()
    models.write_text("cisco\nios\njunos\n")
    text = (IMAGE / "devices.sh").read_text()
    text = text.replace("dir=/home/oxidized/.config/oxidized", f"dir={folder}")
    text = text.replace("models=/usr/local/lib/patchbay/models", f"models={models}")
    assert f"models={models}" in text
    lib = tmp_path / "devices.sh"
    lib.write_text(text)
    return lib, folder


def _usable(lib):
    return subprocess.run(["sh", "-c", f'. "{lib}"; usable'], capture_output=True).returncode == 0


@pytest.mark.skipif(not shutil.which("sh") or not shutil.which("awk"), reason="needs sh and awk")
def test_the_image_counts_only_devices_with_a_model_it_has(tmp_path):
    lib, folder = _shell_lib(tmp_path)
    listing = folder / "router.db"
    assert not _usable(lib)
    listing.write_text(cb.LIST_HEAD)
    assert not _usable(lib)
    listing.write_text(cb.LIST_HEAD + "sw9\t192.0.2.9\tnosuchmodel\tu\tp\n")
    assert not _usable(lib)                 # Oxidized would skip it and exit
    listing.write_text(cb.LIST_HEAD + "sw9\t192.0.2.9\tnosuchmodel\tu\tp\n"
                       "sw1\t192.0.2.10\tios\tu\tp\n")
    assert _usable(lib)
    # one of Oxidized's aliases, which the image's list names (#425)
    listing.write_text(cb.LIST_HEAD + "sw2\t192.0.2.11\tcisco\tu\tp\n")
    assert _usable(lib)
    # a model of the engine's own folder: a file there isn't enough, since
    # Oxidized's loader may not take it; the host key service's list of the
    # models that it takes, in state.json, is (never through a link)
    listing.write_text(cb.LIST_HEAD + "sw3\t192.0.2.12\tmine\tu\tp\n")
    (folder / "model").mkdir()
    (folder / "model" / "mine.rb").write_text("class Mine < Oxidized::Model; end\n")
    assert not _usable(lib)
    (folder / "hostkeys").mkdir()
    state = folder / "hostkeys" / "state.json"
    doc = {"format": 1, "models": ["ios", "mine"],
           "local_models": {"sig": "x", "models": ["other"]}}
    elsewhere = tmp_path / "state.json"
    elsewhere.write_text(json.dumps(doc, indent=2) + "\n")
    state.symlink_to(elsewhere)
    assert not _usable(lib)
    state.unlink()
    state.write_text(json.dumps({**doc, "models": ["ios"]}, indent=2) + "\n")
    assert not _usable(lib)
    listing.write_text(cb.LIST_HEAD + "sw3\t192.0.2.12\tother\tu\tp\n")
    assert not _usable(lib)             # the loader's cache isn't the list
    listing.write_text(cb.LIST_HEAD + "sw3\t192.0.2.12\tmine\tu\tp\n")
    state.write_text(json.dumps(doc, indent=2) + "\n")
    assert _usable(lib)
    listing.write_text("sw1:192.0.2.10:anything\n")     # hand-written: any device line
    assert _usable(lib)


def test_the_watcher_only_signals_oxidized_and_writes_no_file():
    text = (IMAGE / "watch.sh").read_text()
    code = "\n".join(ln.split(" #")[0] for ln in text.splitlines()
                     if not ln.lstrip().startswith("#"))
    assert "$list" not in "".join(ln for ln in code.splitlines() if ">" in ln and "$list" in ln
                                  and "/dev/null" not in ln)
    assert ">" not in code.replace(">/dev/null", "").replace("2>/dev/null", "")
    assert "chpst -u oxidized:oxidized kill" in code
    for word in ("curl", "wget", "nc ", "rm ", "mv ", "cp "):
        assert word not in code
    docker = (IMAGE / "Dockerfile").read_text()
    assert "COPY watch.sh /etc/service/patchbay-watch/run" in docker
    assert "COPY devices.sh /usr/local/lib/patchbay/devices.sh" in docker
    modes = subprocess.run(["git", "ls-files", "-s", "images/config-backup"], cwd=ROOT,
                           capture_output=True, text=True).stdout
    if modes:       # an export without git has no modes to check
        assert any(ln.startswith("100755") and ln.endswith("watch.sh") for ln in modes.splitlines())


def test_the_watcher_is_quiet_about_a_file_that_isnt_there(tmp_path):
    # the watcher's checksum comes from devices.sh (file_sum, #425)
    lib = IMAGE / "devices.sh"
    run = subprocess.run(["sh", "-c", f'. "{lib}"; file_sum "$1"', "sh",
                          str(tmp_path / "missing")], capture_output=True, text=True)
    assert (run.stdout, run.stderr) == ("none\n", "")


def test_patchbay_and_the_image_agree_on_the_mark():
    assert f"MARK='{cb.MARK}'" in (IMAGE / "devices.sh").read_text()


def test_a_login_adds_from_a_pill_and_edits_from_its_row(client, conn, env, engine):
    _set(conn, env, {"devices": DEVICES})
    client.post("/settings/logins", data=_form(), headers=SAME)
    page = client.get("/settings/logins").text
    assert '<details class="adder" id="add-login"><summary class="go">Add a login</summary>' in " ".join(page.split())
    row = re.search(r'<a class="lk" href="\?edit=([^"#]+)#login-1-edit" data-edit="login-1-edit"', page)
    assert row
    assert '<tr class="edrow" id="login-1-edit" hidden>' in page      # shut until Edit
    shown = client.get(f"/settings/logins?edit={row.group(1)}").text
    assert '<tr class="edrow" id="login-1-edit">' in shown           # open without a script
    assert '<tr class="row editing" id="login-1">' in shown
    assert 'data-cancel="login-1-edit"' in shown and "<summary>Edit" not in shown
    # an id that names no login opens nothing
    assert "hidden" in client.get("/settings/logins?edit=nope").text


# --- what a device's form says is saved, and asks for (#629, #637) --------------------

ENABLE_PW = "en4ble-CANARY-secret"
BOTH_SAVED = "The password and enable password of switches are saved."
SAVED = "The password of switches is saved. It has no enable password."


def _edit_form(page, device):
    return page.split(f'id="device-{device}-edit"')[1].split("</form>")[0]


def _asks(form, login="switches"):
    """What a device's form says and asks for `login`, and the boxes that it
    would post as it stands: the ones that aren't disabled."""
    option = re.search(rf'<option value="{re.escape(login)}"([^>]*)>', form).group(1)
    says = re.search(r'data-says="([^"]*)"', option)
    boxes = [m for m in re.findall(r"<input ([^>]*)>", form)
             if re.search(r'name="(password|enable|login_name|login_user)"', m)]
    assert len(boxes) == 4 and all('value=""' in b or "value=" not in b for b in boxes)
    return (html.unescape(says.group(1)) if says else "",
            re.search(r'data-asks="([^"]*)"', option).group(1),
            [re.search(r'name="(\w+)"', b).group(1) for b in boxes if "disabled" not in b])


def _devices_page(client, query=""):
    page = client.get(f"/settings/devices{query}").text
    assert SECRET not in html.unescape(page) and ENABLE_PW not in page
    return page


def _enabled(conn, env, devices=("sw1",)):
    _set(conn, env, {"devices": DEVICES, "logins": [{"name": "switches", "user": "backup"}],
                     "device_logins": [{"device": d, "login": "switches", "model": "ios"}
                                       for d in devices]},
         entered={"switches": st.Typed(SECRET, ENABLE_PW)})


def _opened(conn, env, name="switches"):
    return st.open_login_all(st.Vault(env), name, st.read(conn).login_secrets[name][0])


def test_a_devices_form_has_no_password_box_when_the_saved_one_goes_there(client, conn, env, engine):
    _enabled(conn, env)
    form = _edit_form(_devices_page(client), "sw1")
    assert _asks(form) == (BOTH_SAVED, "", [])
    assert re.search(r'<a data-change href="/settings/logins\?edit=\w+#login-1-edit">Change it on '
                     "Logins</a>", form)
    # the save agrees: it needs nothing
    r = client.post("/settings/devices/login", headers=SAME,
                    data={"device": "sw1", "login": "switches", "model": "nxos"})
    assert r.status_code == 303 and _opened(conn, env)[1:] == (SECRET, ENABLE_PW)


def test_a_picked_login_goes_to_the_device_without_its_password(client, conn, env, engine):
    """#746: patchbay opens the saved password, and the enable password, and
    encrypts them again for the device too."""
    _enabled(conn, env)
    before = _opened(conn, env)
    assert _asks(_edit_form(_devices_page(client), "sw3")) == (
        "patchbay uses the saved password and enable password of switches. There is nothing to "
        "enter.", "", [])
    r = client.post("/settings/devices/login", headers=SAME,
                    data={"device": "sw3", "login": "switches", "model": "ios", "seen": "192.0.2.12"})
    assert r.status_code == 303 and r.headers["location"].endswith("?login=saved#device-sw3")
    assert _opened(conn, env) == (sorted([*before[0], ["sw3", "192.0.2.12"]]), SECRET, ENABLE_PW)
    assert (engine.configs / "router.db").read_text().splitlines()[-2:] == [
        f"{name}\t{address}\tios\tbackup\t{SECRET}\t{ENABLE_PW}"
        for name, address in (("sw1", "192.0.2.10"), ("sw3", "192.0.2.12"))]
    said = [h["new"] for h in st.history(conn, 100)]
    assert ("login switches: password and enable password given to sw3 at 192.0.2.12") in said
    kept = _everywhere(conn, env)
    assert SECRET not in kept and ENABLE_PW not in kept and _devices_page(client)


def test_a_device_at_a_new_address_waits_until_its_own_form_is_saved(client, conn, env, engine):
    _two(conn, env)
    _set(conn, env, {"devices": [{"name": "sw1", "address": "192.0.2.99"}, *DEVICES[1:]]})
    page = _devices_page(client)
    assert _asks(_edit_form(page, "sw1")) == (
        "This device waits for the saved password of switches, because its address changed or an "
        "import gave it the login. Save to send it to 192.0.2.99.", "", [])
    assert _asks(_edit_form(page, "sw2")) == (SAVED, "", [])
    got = st.read(conn)
    assert "sw1" in cb.nodes(got.doc, got.login_secrets, st.Vault(env))[1]     # left out, as said
    assert "saved, but a device waits for it" in client.get("/settings/logins").text
    # a new model from setup, whose form shows no address, sends nothing
    form = {"device": "sw1", "login": "switches", "model": "nxos"}
    r = client.post("/settings/devices/login", data=form, headers=SAME)
    assert r.status_code == 303 and [t[0] for t in _opened(conn, env)[0]] == ["sw2"]
    assert {e["device"]: e["model"] for e in st.read(conn).doc["device_logins"]}["sw1"] == "nxos"
    # nor does a page from before the change
    r = client.post("/settings/devices/login", data={**form, "seen": "192.0.2.10"}, headers=SAME)
    assert r.status_code == 409 and "address of sw1 changed after you opened" in r.text
    assert [t[0] for t in _opened(conn, env)[0]] == ["sw2"]
    # its own form, with nothing else to change, does
    r = client.post("/settings/devices/login", data={**form, "seen": "192.0.2.99"}, headers=SAME)
    assert r.status_code == 303 and "sw1\t192.0.2.99" in (engine.configs / "router.db").read_text()
    assert st.history(conn, 1)[0]["new"] == "login switches: password given to sw1 at 192.0.2.99"
    # saved once more, it changes nothing
    before = st.read(conn).login_secrets
    client.post("/settings/devices/login", data={**form, "seen": "192.0.2.99"}, headers=SAME)
    assert st.read(conn).login_secrets == before


def test_a_devices_form_asks_when_nothing_is_saved_or_it_cant_be_read(client, conn, env, engine):
    _set(conn, env, {"devices": DEVICES, "logins": [{"name": "switches", "user": "backup"}]})
    says, asks, posts = _asks(_edit_form(_devices_page(client, "?edit=sw1&give=login"), "sw1"))
    assert says.startswith("switches has no saved password.") and "also for" not in says
    assert asks == "password" and posts == ["password", "enable"]
    _two(conn, env)
    os.unlink(st.Vault(env).path)
    says, asks, posts = _asks(_edit_form(_devices_page(client, "?edit=sw1&give=login"), "sw1"))
    assert says == ("patchbay can't read the saved password of switches. Enter it again, and its "
                    "enable password if it has one. They are also for sw2 (2001:db8::2).")
    assert asks == "password" and posts == ["password", "enable"]
    logins = client.get("/settings/logins").text
    assert re.search(r'data-l="Enable password">can(&#39;|\')t tell<', logins)
    # another device, or a new name, needs it, and the one that can't be read stays
    before = st.read(conn)
    rid = login_view.login_id(before.doc, before.login_secrets, "switches")
    for url, data in (
            ("/settings/devices/login", {"device": "sw3", "login": "switches", "model": "ios"}),
            ("/settings/logins", {"old": "switches", "rid": rid, "devices": "keep",
                                  "name": "access", "user": "backup"})):
        r = client.post(url, data=data, headers=SAME)
        assert r.status_code == 400 and "Password: enter it again: patchbay can&#39;t read" in r.text
        assert re.search(r'name="password"[^>]*aria-invalid="true"', r.text)
        assert st.read(conn).login_secrets == before.login_secrets
    # what is typed replaces what can't be read, for each device of the login
    r = client.post("/settings/devices/login", headers=SAME, data={
        "device": "sw1", "login": "switches", "model": "ios", "password": SECRET2})
    assert r.status_code == 303
    assert (engine.configs / "router.db").read_text().count(SECRET2) == 2


def test_a_device_that_an_import_gave_a_login_waits(client, conn, env, engine):
    _enabled(conn, env)
    _set(conn, env, {"device_logins": [{"device": d, "login": "switches", "model": "ios"}
                                       for d in ("sw1", "sw3")]})
    says, asks, _ = _asks(_edit_form(_devices_page(client), "sw3"))
    assert says.startswith("This device waits for the saved password and enable password of")
    assert says.endswith("Save to send them to 192.0.2.12.") and asks == ""
    assert [t[0] for t in _opened(conn, env)[0]] == ["sw1"]


def test_a_devices_form_never_changes_the_password_of_a_login(client, conn, env, engine):
    """The form has no box for one: a page from before the login had a
    password can still post it."""
    _two(conn, env)
    before = st.read(conn)
    for device, typed in (("sw3", {"password": SECRET2}), ("sw1", {"password": SECRET2}),
                          ("sw3", {"password": SECRET}), ("sw1", {"enable": ENABLE_PW})):
        r = client.post("/settings/devices/login", headers=SAME, data={
            "device": device, "login": "switches", "model": "ios", **typed})
        assert r.status_code == 400 and "switches has a saved password now" in r.text
        for pw in (SECRET, SECRET2, ENABLE_PW):
            assert pw not in r.text
        assert _asks(r.text)[1:] == ("", []) and "Enter the password again" not in r.text
        now = st.read(conn)
        assert (now.doc, now.login_secrets) == (before.doc, before.login_secrets)


@pytest.mark.parametrize("enable", [None, ENABLE_PW])
def test_a_change_of_something_else_leaves_a_device_waiting(client, conn, env, engine, enable):
    _set(conn, env, {"devices": DEVICES, "logins": [{"name": "switches", "user": "backup"}],
                     "device_logins": [{"device": d, "login": "switches", "model": "ios"}
                                       for d in ("sw1", "sw2")]},
         entered={"switches": st.Typed(SECRET, enable)})
    _set(conn, env, {"devices": [dict(d, address="192.0.2.99") if d["name"] == "sw2" else d
                                 for d in DEVICES]})
    asks = _asks(_edit_form(_devices_page(client), "sw2"))
    assert "This device waits for" in asks[0]
    router, name = engine.configs / "router.db", "switches"

    def login(**changes):
        got = st.read(conn)
        return "/settings/logins", {
            "old": name, "rid": login_view.login_id(got.doc, got.login_secrets, name),
            "devices": "keep", "name": name, "user": "backup", **changes}

    def device(device, seen):
        return "/settings/devices/login", {"device": device, "login": name, "model": "ios", "seen": seen}
    for post, after in ((lambda: device("sw3", "192.0.2.12"), "switches"),
                        (lambda: device("sw1", "192.0.2.10"), "switches"),
                        (lambda: login(user="reader"), "switches"),
                        (lambda: login(name="access"), "access"),
                        (lambda: ("/settings/devices/backup", {"name": "sw2", "to": "paused"}), "access"),
                        (lambda: ("/settings/devices/backup", {"name": "sw2", "to": "on"}), "access")):
        url, data = post()
        assert client.post(url, data=data, headers=SAME).status_code == 303
        name = after
        assert [t[0] for t in _opened(conn, env, name)[0]] == ["sw1", "sw3"]
        assert _opened(conn, env, name)[1:] == (SECRET, enable)
        assert "192.0.2.99" not in router.read_text() and router.read_text().count(SECRET) == 2
    got = st.read(conn)
    assert "sw2" in cb.nodes(got.doc, got.login_secrets, st.Vault(env))[1]
    # the Logins form says where a password goes, the waiting address included
    form = client.get("/settings/logins").text.split('id="login-1-edit"')[1].split("</form>")[0]
    assert "goes to: sw1, sw2 (waiting for it, at 192.0.2.99), sw3." in " ".join(form.split())
    assert ("The saved enable password goes with it" in form) == bool(enable)
    # its own form ends the wait
    url, data = device("sw2", "192.0.2.99")
    assert client.post(url, data=data, headers=SAME).status_code == 303
    assert "192.0.2.99" in router.read_text() and _opened(conn, env, name)[1:] == (SECRET, enable)


def test_a_new_login_name_differs_in_more_than_case(client, conn, env, engine):
    _two(conn, env)
    for url, data in (("/settings/devices/login", {**NEW_LOGIN, "login_name": "Switches"}),
                      ("/settings/logins", {"name": "SWITCHES", "user": "u", "password": SECRET2})):
        r = client.post(url, data=data, headers=SAME)
        assert r.status_code == 400 and "another login has this name" in r.text
    # existing ones that differ only by case, as an import can make, still save
    _set(conn, env, {"logins": [{"name": "Switches", "user": "a"},
                                {"name": "switches", "user": "backup"}]})
    for name, new in (("switches", "switches"), ("Switches", "Other")):
        got = st.read(conn)
        r = client.post("/settings/logins", headers=SAME, data={
            "old": name, "rid": login_view.login_id(got.doc, got.login_secrets, name),
            "devices": "keep", "name": new, "user": "reader"})
        assert r.status_code == 303
    # and a login can change the case of its own name
    got = st.read(conn)
    r = client.post("/settings/logins", headers=SAME, data={
        "old": "Other", "rid": login_view.login_id(got.doc, got.login_secrets, "Other"),
        "devices": "keep", "name": "other", "user": "reader"})
    assert r.status_code == 303


def test_a_post_without_device_fields_keeps_a_logins_devices(client, conn, env, engine):
    _two(conn, env)
    before = st.read(conn).doc["device_logins"]

    def post(**extra):
        got = st.read(conn)
        return client.post("/settings/logins", headers=SAME, data={
            "old": "switches", "rid": login_view.login_id(got.doc, got.login_secrets, "switches"),
            "name": "switches", "user": "reader", **extra})
    assert post().status_code == 303
    assert st.read(conn).doc["device_logins"] == before
    assert (engine.configs / "router.db").read_text().count(SECRET) == 2
    # a form with a checklist and nothing selected still takes them all away
    assert post(**{"model.sw1": "ios", "model.sw2": "procurve"}).status_code == 303
    assert not st.read(conn).doc.get("device_logins")


def test_keep_on_a_new_login_keeps_nothing_and_takes_the_devices_it_names(client, conn, env, engine):
    _two(conn, env)
    before = st.read(conn).doc["device_logins"]
    new = {"devices": "keep", "name": "core", "user": "u", "password": SECRET2}
    assert client.post("/settings/logins", data=new, headers=SAME).status_code == 303
    assert st.read(conn).doc["device_logins"] == before and _opened(conn, env, "core")[0] == []
    r = client.post("/settings/logins", headers=SAME,
                    data={**new, "name": "edge", "device": "sw3", "model.sw3": "ios"})
    assert r.status_code == 303 and [t[0] for t in _opened(conn, env, "edge")[0]] == ["sw3"]


def test_a_refused_device_login_shows_the_boxes_it_needs_without_a_script(client, conn, env, engine):
    _enabled(conn, env)
    # sw1's form has no box, so picking a new login there without a script posts none
    r = client.post("/settings/devices/login", headers=SAME,
                    data={"device": "sw1", "login": login_view.NEW, "model": "junos"})
    assert r.status_code == 400
    assert _asks(r.text, login_view.NEW)[2] == ["login_name", "login_user", "password", "enable"]
    assert 'value="junos"' in r.text and 'name="device" value="sw1"' in r.text
    # a stale one doesn't: there is nothing to fix
    r = client.post("/settings/devices/login", headers=SAME,
                    data={"device": "sw1", "login": "gone", "model": "ios"})
    assert r.status_code == 409 and "data-pick" not in r.text


def test_a_device_moves_from_one_saved_login_to_another(client, conn, env, engine):
    _two(conn, env)
    _set(conn, env, {"logins": [{"name": "routers", "user": "reader"},
                                {"name": "switches", "user": "backup"}]}, {"routers": SECRET2})
    r = client.post("/settings/devices/login", headers=SAME, data={
        "device": "sw1", "login": "routers", "model": "junos", "seen": "192.0.2.10"})
    assert r.status_code == 303
    assert _opened(conn, env, "routers")[:2] == ([["sw1", "192.0.2.10"]], SECRET2)
    assert [t[0] for t in _opened(conn, env)[0]] == ["sw2"]     # and the other one narrows


NEW_LOGIN = {"device": "sw3", "login": login_view.NEW, "model": "ios", "login_name": "core",
             "login_user": "reader", "password": SECRET2, "enable": ENABLE_PW}


def test_a_device_gets_a_new_login_in_one_save(client, conn, env, engine):
    _two(conn, env)
    r = client.post("/settings/devices/login", data=NEW_LOGIN, headers=SAME)
    assert r.status_code == 303 and r.headers["location"].endswith("?login=saved#device-sw3")
    doc = st.read(conn).doc
    assert {"name": "core", "user": "reader"} in doc["logins"]
    assert {"device": "sw3", "login": "core", "model": "ios"} in doc["device_logins"]
    targets, *secret = _opened(conn, env, "core")
    assert [t[0] for t in targets] == ["sw3"] and secret == [SECRET2, ENABLE_PW]
    assert SECRET2 in (engine.configs / "router.db").read_text()
    assert SECRET2 not in _devices_page(client) and SECRET2 not in _everywhere(conn, env)
    # a paused device that takes a new login stays paused
    client.post("/settings/devices/backup", data={"name": "sw2", "to": "paused"}, headers=SAME)
    r = client.post("/settings/devices/login", headers=SAME,
                    data={**NEW_LOGIN, "device": "sw2", "login_name": "edge"})
    assert r.status_code == 303
    assert {"device": "sw2", "login": "edge", "model": "ios", "paused": True} in \
        st.read(conn).doc["device_logins"]


@pytest.mark.parametrize("wrong, why", [
    ({"login_name": "switches"}, "another login has this name"), ({"login_name": ""}, "Name"),
    ({"login_user": ""}, "User name"), ({"password": ""}, "Password"),
    ({"model": ""}, "Oxidized model"), ({"enable": "tab\there"}, "Enable password"),
    ({"device": "nope"}, "nope isn&#39;t one of the devices")])
def test_a_refused_new_login_saves_nothing(client, conn, env, engine, wrong, why):
    _two(conn, env)
    before = st.read(conn)
    r = client.post("/settings/devices/login", data={**NEW_LOGIN, **wrong}, headers=SAME)
    assert r.status_code in (400, 409) and why in r.text
    assert SECRET2 not in r.text and ENABLE_PW not in r.text
    now = st.read(conn)
    assert (now.doc, now.login_secrets) == (before.doc, before.login_secrets)


def test_a_first_device_gets_its_login_without_a_trip_to_logins(client, conn, env, engine):
    _set(conn, env, {"devices": DEVICES})
    page = _devices_page(client, "?edit=sw1&give=login")
    assert "Give it a login" in page
    assert _asks(_edit_form(page, "sw1"), login_view.NEW)[2] == [
        "login_name", "login_user", "password", "enable"]


# --- the Logins page changes a login, not its devices (#637) --------------------------

def test_a_saved_logins_form_keeps_its_devices(client, conn, env, engine):
    _two(conn, env)
    client.post("/settings/devices/backup", data={"name": "sw2", "to": "paused"}, headers=SAME)
    page = client.get("/settings/logins").text
    form = page.split('id="login-1-edit"')[1].split("</form>")[0]
    assert 'name="device"' not in form and 'name="devices" value="keep"' in form
    assert 'href="/settings/devices"' in form
    before = st.read(conn).doc["device_logins"]
    got = st.read(conn)
    rid = login_view.login_id(got.doc, got.login_secrets, "switches")
    r = client.post("/settings/logins", headers=SAME, data={
        "old": "switches", "rid": rid, "devices": "keep", "name": "access", "user": "reader",
        "password": SECRET2})
    assert r.status_code == 303
    got = st.read(conn).doc
    assert got["logins"] == [{"name": "access", "user": "reader"}]
    assert got["device_logins"] == [{**e, "login": "access"} for e in before]
    assert len(_opened(conn, env, "access")[0]) == 2 and _opened(conn, env, "access")[1] == SECRET2


def test_a_renamed_login_keeps_its_passwords(client, conn, env, engine):
    """#746: nothing to enter. A second form that was open is refused."""
    _enabled(conn, env, ("sw1", "sw2"))
    got = st.read(conn)
    rid = login_view.login_id(got.doc, got.login_secrets, "switches")
    form = {"old": "switches", "rid": rid, "devices": "keep", "user": "backup", "password": "",
            "enable": ""}
    was = _opened(conn, env)
    r = client.post("/settings/logins", headers=SAME, data={**form, "name": "access"})
    assert r.status_code == 303 and _opened(conn, env, "access") == was
    assert list(st.read(conn).login_secrets) == ["access"]
    assert (engine.configs / "router.db").read_text().count(f"\t{SECRET}\t{ENABLE_PW}\n") == 2
    assert "login access: password and enable password kept from the login switches" in [
        h["new"] for h in st.history(conn, 100)]
    assert SECRET not in _everywhere(conn, env)
    r = client.post("/settings/logins", headers=SAME, data={**form, "name": "other"})
    assert r.status_code == 409 and list(st.read(conn).login_secrets) == ["access"]
    # with a new password in the same save, the enable password goes on too
    got = st.read(conn)
    rid = login_view.login_id(got.doc, got.login_secrets, "access")
    r = client.post("/settings/logins", headers=SAME, data={
        **form, "old": "access", "rid": rid, "name": "core", "password": SECRET2})
    assert r.status_code == 303 and _opened(conn, env, "core") == (was[0], SECRET2, ENABLE_PW)


def test_a_refused_change_of_a_login_still_keeps_its_devices(client, conn, env, engine):
    _two(conn, env)
    got = st.read(conn)
    rid = login_view.login_id(got.doc, got.login_secrets, "switches")
    r = client.post("/settings/logins", headers=SAME, data={
        "old": "switches", "rid": rid, "devices": "keep", "name": "access", "user": "",
        "password": ""})
    assert r.status_code == 400 and 'name="devices" value="keep"' in r.text
    assert 'name="device"' not in r.text


def test_a_login_without_a_password_is_given_and_renamed(client, conn, env, engine):
    """One that names a variable for an import, for example: the forms save it
    without a password, and it still has none."""
    entry = {"name": "switches", "user": "backup", "password_env": "SWITCH_BACKUP_PASSWORD"}
    _set(conn, env, {"devices": DEVICES, "logins": [entry]})
    page = _devices_page(client, "?edit=sw1&give=login")
    assert _asks(_edit_form(page, "sw1"))[1:] == ("password", ["password", "enable"])
    r = client.post("/settings/devices/login", headers=SAME, data={
        "device": "sw1", "login": "switches", "model": "ios", "seen": "192.0.2.10"})
    assert r.status_code == 303
    got = st.read(conn)
    rid = login_view.login_id(got.doc, got.login_secrets, "switches")
    r = client.post("/settings/logins", headers=SAME, data={
        "old": "switches", "rid": rid, "devices": "keep", "name": "access", "user": "backup",
        "password_env": "SWITCH_BACKUP_PASSWORD"})
    assert r.status_code == 303
    got = st.read(conn)
    assert got.doc["logins"] == [{**entry, "name": "access"}] and got.login_secrets == {}
    assert "has no password" in cb.nodes(got.doc, got.login_secrets, st.Vault(env))[1]["sw1"]
    assert not any("password given" in (h["new"] or "") or "kept" in (h["new"] or "")
                   for h in st.history(conn, 100))


def test_a_new_login_can_go_to_several_devices_at_once(client, conn, env, engine):
    _set(conn, env, {"devices": DEVICES})
    page = client.get("/settings/logins").text
    add = page.split('id="add-login"')[1].split("</form>")[0]
    assert "Give it to devices now (optional)" in add and 'name="devices"' not in add
    assert add.count('name="device"') == 3


def test_a_new_password_never_drops_a_moved_logins_enable_password(client, conn, env, engine):
    _enabled(conn, env, ("sw1", "sw2"))
    _set(conn, env, {"devices": [{"name": "sw1", "address": "192.0.2.99"}, *DEVICES[1:]]})
    rid = login_view.login_id(st.read(conn).doc, st.read(conn).login_secrets, "switches")
    r = client.post("/settings/logins", headers=SAME, data={
        "old": "switches", "rid": rid, "devices": "keep", "name": "switches", "user": "backup",
        "password": SECRET2})
    assert r.status_code == 303
    assert _opened(conn, env) == ([["sw1", "192.0.2.99"], ["sw2", "2001:db8::2"]], SECRET2, ENABLE_PW)


@pytest.mark.parametrize("enable", [None, ENABLE_PW])
def test_a_login_form_is_stale_once_a_waiting_devices_address_changes(client, conn, env, engine, enable):
    """The form says where a password goes, so it counts only for those addresses."""
    _two(conn, env)
    _set(conn, env, {}, {"switches": st.Typed(SECRET, enable)})

    def move(address):
        _set(conn, env, {"devices": [dict(d, address=address) if d["name"] == "sw2" else d
                                     for d in DEVICES]})
    move("192.0.2.98")
    page = client.get("/settings/logins").text
    assert "sw2 (waiting for it, at 192.0.2.98)" in page
    rid = re.search(r'name="rid" value="(\w+)"', page).group(1)
    move("192.0.2.99")
    before = st.read(conn)
    r = client.post("/settings/logins", headers=SAME, data={
        "old": "switches", "rid": rid, "devices": "keep", "name": "switches", "user": "backup",
        "password": SECRET2})
    now = st.read(conn)
    assert r.status_code == 409 and SECRET2 not in r.text
    assert (now.doc, now.login_secrets) == (before.doc, before.login_secrets)
    assert _opened(conn, env) == ([["sw1", "192.0.2.10"]], SECRET, enable)


def test_one_waiting_devices_form_leaves_the_other_waiting(client, conn, env, engine):
    _two(conn, env)
    _set(conn, env, {"devices": [dict(d, address=f"192.0.2.9{i}") for i, d in enumerate(DEVICES)]})
    assert _opened(conn, env)[0] == []
    r = client.post("/settings/devices/login", headers=SAME, data={
        "device": "sw1", "login": "switches", "model": "ios", "seen": "192.0.2.90"})
    assert r.status_code == 303 and _opened(conn, env)[0] == [["sw1", "192.0.2.90"]]
    assert "This device waits for" in _asks(_edit_form(_devices_page(client), "sw2"))[0]


def test_a_key_file_that_goes_during_a_save_loses_no_password(conn, env, engine):
    """The form said that it keeps the saved password: the save fails whole."""
    _two(conn, env)
    before = st.read(conn)

    def edit(doc, saved):
        os.unlink(st.Vault(env).path)
        return ({**doc, "logins": [{"name": "access", "user": "backup"}], "device_logins": []},
                {"access": st.Typed(saved_as="switches")})
    with pytest.raises(st.KeyProblem):
        st.change_logins(conn, env, "operator", edit)
    now = st.read(conn)
    assert (now.doc, now.login_secrets) == (before.doc, before.login_secrets)


def test_what_is_saved_shows_only_where_it_can_be_edited(client, conn, env, engine):
    _two(conn, env)
    client.cookies.clear()
    page = client.get("/settings/devices", follow_redirects=True).text
    assert "data-asks" not in page and "is saved" not in page
    got = st.read(conn)
    assert login_view.page(conn, got, got.doc, env, load_settings(), True)["boxes"] == {}


def test_only_the_asked_for_device_row_is_open(client, conn, env, engine):
    _two(conn, env)
    rows = re.findall(r'<tr class="edrow" id="device-(\w+)-edit"( hidden)?>',
                      _devices_page(client, "?edit=sw2"))
    assert [name for name, hidden in rows if not hidden] == ["sw2"] and len(rows) == 3


# --- a device's backups and login, from Settings > Devices (#552) --------------------

def test_a_paused_device_leaves_the_list_and_keeps_its_login(conn, env, engine):
    _two(conn, env)
    st.change_logins(conn, env, "operator", lambda doc, saved: login_view.pause(doc, "sw2", True))
    doc = st.read(conn)
    assert doc.doc["device_logins"][1] == {"device": "sw2", "login": "switches",
                                           "model": "procurve", "paused": True}
    found, left = cb.nodes(doc.doc, doc.login_secrets, st.Vault(env))
    assert [n.name for n in found] == ["sw1"] and left == {}
    written = cb.write(conn, env, load_settings())
    assert written.devices == 1 and written.paused == ("sw2",)
    assert "sw2" not in (engine.configs / "router.db").read_text()
    # resuming takes no password: the login was sealed for it all along
    st.change_logins(conn, env, "operator", lambda doc, saved: login_view.pause(doc, "sw2", False))
    assert "paused" not in st.read(conn).doc["device_logins"][1]
    cb.write(conn, env, load_settings())
    assert (engine.configs / "router.db").read_text().count(SECRET) == 2
    assert SECRET not in _everywhere(conn, env)


def test_paused_reads_and_writes_back_as_a_flag():
    entry = st.check_entry("device_logins", {"device": "sw1", "login": "a", "model": "ios",
                                             "paused": True})
    assert entry["paused"] is True
    assert "paused" not in st.check_entry("device_logins", {"device": "sw1", "login": "a",
                                                            "model": "ios", "paused": False})
    with pytest.raises(ValueError):
        st.check_entry("device_logins", {"device": "sw1", "login": "a", "model": "ios",
                                         "paused": "yes"})
    text = st.to_toml({"device_logins": [entry]})
    assert "paused = true" in text and st.from_toml(text)["device_logins"] == [entry]


def test_editing_a_login_keeps_its_devices_paused(client, conn, env):
    _two(conn, env)
    st.change_logins(conn, env, "operator", lambda doc, saved: login_view.pause(doc, "sw2", True))
    doc = st.read(conn)
    rid = login_view.login_id(doc.doc, doc.login_secrets, "switches")
    r = client.post("/settings/logins", data=_form(old="switches", rid=rid, password="",
                                                   user="reader"), headers=SAME)
    assert r.status_code == 303
    assert st.read(conn).doc["device_logins"][1].get("paused") is True


def test_the_backup_switch_pauses_and_resumes(client, conn, env, engine):
    _two(conn, env)
    r = client.post("/settings/devices/backup", data={"name": "sw2", "to": "paused"},
                    headers=SAME)
    assert r.status_code == 303
    assert r.headers["location"] == "/settings/devices?backup=paused#device-sw2"
    assert "sw2" not in (engine.configs / "router.db").read_text()
    page = client.get("/settings/devices").text
    assert SECRET not in page
    r = client.post("/settings/devices/backup", data={"name": "sw2", "to": "on"}, headers=SAME)
    assert r.status_code == 303 and "sw2\t" in (engine.configs / "router.db").read_text()
    r = client.post("/settings/devices/backup", data={"name": "sw3", "to": "paused"},
                    headers=SAME)
    assert r.status_code == 409 and "has no config backup login" in r.text


def test_the_backup_switch_takes_a_signed_in_session_from_this_site(client, conn, env, clean_env):
    _two(conn, env)
    before = st.read(conn).doc
    assert client.post("/settings/devices/backup",
                       data={"name": "sw2", "to": "paused"}).status_code == 403
    from patchbay import web
    with TestClient(web.app, follow_redirects=False) as anonymous:
        for path, data in (("/settings/devices/backup", {"name": "sw2", "to": "paused"}),
                           ("/settings/devices/login", {"device": "sw3", "login": ""})):
            assert anonymous.post(path, data=data, headers=SAME).status_code in (303, 401, 403)
    assert st.read(conn).doc == before


def test_a_devices_login_is_picked_changed_and_taken_away_without_a_password(client, conn, env, engine):
    _two(conn, env)
    for model in ("ios", "nxos"):
        r = client.post("/settings/devices/login", headers=SAME,
                        data={"device": "sw3", "login": "switches", "model": model})
        assert r.status_code == 303 and r.headers["location"].endswith("#device-sw3")
        assert (engine.configs / "router.db").read_text().count(SECRET) == 3
        assert {e["device"]: e["model"]
                for e in st.read(conn).doc["device_logins"]}["sw3"] == model
    # taking a login away narrows where the password goes
    r = client.post("/settings/devices/login", data={"device": "sw3", "login": ""},
                    headers=SAME)
    assert r.status_code == 303
    assert [e["device"] for e in st.read(conn).doc["device_logins"]] == ["sw1", "sw2"]
    assert [t[0] for t in _opened(conn, env)[0]] == ["sw1", "sw2"]
    assert SECRET not in _everywhere(conn, env)


def test_a_paused_device_stays_paused_on_another_login(client, conn, env):
    _two(conn, env)
    _set(conn, env, {"logins": [{"name": "switches", "user": "backup"},
                                {"name": "other", "user": "reader"}]}, {"other": SECRET2})
    st.change_logins(conn, env, "operator", lambda doc, saved: login_view.pause(doc, "sw2", True))
    r = client.post("/settings/devices/login", data={"device": "sw2", "login": "other",
                                                     "model": "ios"},
                    headers=SAME)
    assert r.status_code == 303
    assert {"device": "sw2", "login": "other", "model": "ios", "paused": True} in \
        st.read(conn).doc["device_logins"]


def test_the_logins_page_links_each_device_to_devices(client, conn, env):
    _two(conn, env)
    st.change_logins(conn, env, "operator", lambda doc, saved: login_view.pause(doc, "sw2", True))
    page = client.get("/settings/logins").text
    assert 'href="/settings/devices#device-sw1"' in page
    assert "sw2</a> <span class=\"muted\">(procurve, paused)" in page
    assert "1 more is paused: sw2" in " ".join(page.split())


def test_a_hand_written_engine_lists_its_devices_instead_of_none(client, conn, env, hand):
    page = client.get("/settings/logins").text
    assert "None yet." not in page
    db.save_raw(conn, source="oxidized", endpoint="node_names", payload=["core1", "fw1"])
    conn.commit()
    page = " ".join(client.get("/settings/logins").text.split())
    assert "None yet." not in page
    assert "It backs up 2 devices from its own files: core1, fw1." in page
    assert FILE_PW not in page
    # the Devices page says a backup switch counts after the switch
    _two(conn, env)
    page = " ".join(client.get("/settings/devices").text.split())
    assert "after the switch to patchbay&#39;s files" in page or \
        "after the switch to patchbay's files" in page


def test_the_poll_stores_only_the_names_of_the_engines_nodes(conn, env, monkeypatch):
    """Oxidized's nodes carry their variables, an enable password among them:
    only the names are kept (#552)."""
    from patchbay.collectors import oxidized

    class Reader:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def nodes(self):
            return [{"name": "sw1", "full_name": "sw1", "model": "unknownmodel",
                     "vars": {"enable": SECRET}},
                    {"name": "fw1", "model": "unknownmodel"}]

    monkeypatch.setattr(oxidized, "poll_reader", lambda settings: Reader())
    oxidized.OxidizedCollector().collect(load_settings(), conn)
    assert login_view.engine_nodes(conn) == ["fw1", "sw1"]
    assert SECRET not in json.dumps([tuple(r) for r in conn.execute(
        "SELECT * FROM raw_payloads")])


def test_a_missing_key_is_replaced_only_by_entering_a_password_again(conn, env):
    _two(conn, env)
    key = Path(vault.key_file(env))
    was = key.read_bytes()
    key.unlink()
    with pytest.raises(vault.KeyProblem, match="Put it back"):
        _set(conn, env, {"logins": [{"name": "switches", "user": "backup"},
                                    {"name": "other", "user": "o"}]}, {"other": SECRET2})
    assert not key.exists()
    _set(conn, env, {}, {"switches": SECRET2})          # Settings says "enter it again"
    assert key.exists() and key.read_bytes() != was
