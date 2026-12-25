"""Managed engines (#351, ADR-0007): the stack's built-in engines are polled
from the link volume with no source entry, shown as managed on Settings, and
their token reaches nothing but the poll. Every address, name, and token is
fake."""

import json
import os
import re

import pytest
from fastapi.testclient import TestClient

from patchbay import collectors, db as pdb, managed, review, sources
from patchbay.collectors import available
from patchbay.config import load_settings
from tests.test_settings import client, path, stored  # noqa: F401
from tests.test_sources import credential, opened, post, shown  # noqa: F401

TOKEN = "7|FAKEmanagedTOKENcanary0123456789"
NEWER = "8|FAKErotatedTOKENcanary9876543210"
LINK = {"format": 1, "role": "monitor", "engine": "librenms", "address": "http://monitor:8000",
        "account": "patchbay", "token_id": 7, "token": TOKEN, "created": "2026-12-13T04:53:12Z"}


CB = {"format": 1, "role": "config-backup", "engine": "oxidized",
      "address": "http://config-backup:8888", "created": "2026-12-13T04:53:12Z"}


@pytest.fixture()
def link(tmp_path, clean_env):
    """The link volume, as the engine writes it."""
    d = tmp_path / "link"
    d.mkdir()
    clean_env.setattr(managed, "LINK_DIR", str(d))
    cb = tmp_path / "link-config-backup"
    cb.mkdir()
    clean_env.setattr(managed, "CONFIG_BACKUP_DIR", str(cb))

    def write(doc=LINK, raw=None):
        f = d / managed.MONITOR_FILE
        f.write_text(raw if raw is not None else json.dumps(doc), encoding="utf-8")
        if not (cb / managed.CONFIG_BACKUP_FILE).exists():
            write.backup()
        return f

    def backup(doc=CB, raw=None):
        f = cb / managed.CONFIG_BACKUP_FILE
        f.write_text(raw if raw is not None else json.dumps(doc), encoding="utf-8")
        return f
    write.dir = d
    write.cb_dir = cb
    write.backup = backup
    return write


def state(settings, role="monitor"):
    return next(m for m in settings.managed if m.role == role)


# --- polled with no source entry ---------------------------------------------------

def test_without_the_link_volume_nothing_is_managed(clean_env, path):
    clean_env.setattr(managed, "LINK_DIR", "/nonexistent/link")
    s = load_settings()
    assert s.managed == () and s.librenms_url is None and s.oxidized_url is None
    assert available(s) == {}.keys() or list(available(s)) == []


def test_the_engines_are_polled_with_no_source_entry(link, path):
    link()
    s = load_settings()
    assert (s.librenms_url, s.librenms_token) == ("http://monitor:8000", TOKEN)
    assert s.oxidized_url == "http://config-backup:8888"
    assert sorted(available(s)) == ["librenms", "oxidized"]
    assert [(m.role, m.state) for m in s.managed] == [("monitor", "polled"),
                                                       ("config-backup", "polled")]
    assert s.parse_warnings == ()


def test_a_new_token_in_the_file_needs_no_restart(link, path):
    link()
    assert load_settings().librenms_token == TOKEN
    link({**LINK, "token": NEWER, "token_id": 8})
    assert load_settings().librenms_token == NEWER


def test_the_token_isnt_in_what_describes_an_engine(link, path):
    link()
    s = load_settings()
    assert TOKEN not in repr(s.managed) and TOKEN not in repr(managed.read_link(str(link.dir)))
    assert TOKEN not in str(managed.warnings(s.managed))


# --- a link file that can't be used -------------------------------------------------

BAD = [
    ("missing", None, "hasn't written its link file"),
    ("not json", "{ not json", "isn't valid JSON"),
    ("a list", "[1]", "isn't a JSON object"),
    ("no format", {**LINK, "format": None}, "no format number"),
    ("a newer format", {**LINK, "format": 2}, "format 2"),
    ("format zero", {**LINK, "format": 0}, "format 0"),
    ("another role", {**LINK, "role": "config-backup"}, "isn't for a LibreNMS"),
    ("another engine", {**LINK, "engine": "other"}, "isn't for a LibreNMS"),
    ("no address", {**LINK, "address": None}, "no usable address"),
    ("an address with a login", {**LINK, "address": "http://u:p@monitor:8000"}, "no usable address"),
    ("an address without a scheme", {**LINK, "address": "monitor:8000"}, "no usable address"),
    ("a foreign address", {**LINK, "address": "http://evil.example.net:8000"}, "isn't the stack's own engine"),
    ("the wrong port", {**LINK, "address": "http://monitor:9000"}, "isn't the stack's own engine"),
    ("no token", {k: v for k, v in LINK.items() if k != "token"}, "no usable token"),
    ("a token with a space", {**LINK, "token": "7|a b"}, "no usable token"),
    ("a token with a newline", {**LINK, "token": "7|ab\nX-Evil: 1"}, "no usable token"),
    ("a token of numbers", {**LINK, "token": 7}, "no usable token"),
    ("too large", {**LINK, "pad": "x" * 20000}, "too large"),
]


@pytest.mark.parametrize("name, doc, says", BAD, ids=[b[0] for b in BAD])
def test_a_link_file_that_cant_be_used_says_why_and_polls_nothing(link, path, name, doc, says):
    link.backup()
    if doc is not None:
        link(doc if isinstance(doc, dict) else None, raw=doc if isinstance(doc, str) else None)
    s = load_settings()
    assert s.librenms_url is None and s.librenms_token is None
    assert "librenms" not in available(s)
    m = state(s)
    assert m.state == "waiting" and says in m.why
    assert any(says in w and "doesn't poll LibreNMS" in w for w in s.parse_warnings)
    # the config backup engine has its own file, so this one doesn't hold it back
    assert s.oxidized_url == "http://config-backup:8888"
    assert all(TOKEN not in w for w in s.parse_warnings)


CB_BAD = [
    ("missing", None, "config backup engine hasn't written its link file"),
    ("not json", "{ not json", "isn't valid JSON"),
    ("a newer format", {**CB, "format": 2}, "format 2"),
    ("the monitor's file", LINK, "isn't for an Oxidized"),
    ("another engine", {**CB, "engine": "other"}, "isn't for an Oxidized"),
    ("no address", {**CB, "address": None}, "no usable address"),
    ("a foreign address", {**CB, "address": "http://evil.example.net:8888"}, "isn't the stack's own engine"),
    ("the monitor's address", {**CB, "address": "http://monitor:8000"}, "isn't the stack's own engine"),
    ("an address with a login", {**CB, "address": "http://u:p@config-backup:8888"}, "no usable address"),
]


@pytest.mark.parametrize("name, doc, says", CB_BAD, ids=[b[0] for b in CB_BAD])
def test_a_config_backup_file_that_cant_be_used_leaves_oxidized_unmanaged(link, path, name, doc, says):
    link()
    f = link.cb_dir / managed.CONFIG_BACKUP_FILE
    f.unlink()
    if doc is not None:
        link.backup(doc if isinstance(doc, dict) else None, raw=doc if isinstance(doc, str) else None)
    s = load_settings()
    assert s.oxidized_url is None and "oxidized" not in available(s)
    m = state(s, "config-backup")
    assert m.state == "waiting" and says in m.why
    assert any(says in w and "doesn't poll Oxidized" in w for w in s.parse_warnings)
    # the monitoring engine is unaffected
    assert s.librenms_token == TOKEN


@pytest.mark.parametrize("address, ok", [
    ("http://MONITOR.:8000", True), ("http://librenms:8000", True), ("http://monitor", False),
    ("http://[::1]:8000", False), ("http://evil.example.net\\@monitor:8000", False),
    ("http://u@monitor:8000", False)])
def test_the_address_check_pins_the_shapes(link, path, address, ok):
    link({**LINK, "address": address})
    assert (state(load_settings()).state == "polled") is ok


def test_a_foreign_address_sends_no_token_anywhere(link, path):
    link({**LINK, "address": "http://evil.example.net:8000"})
    s = load_settings()
    assert s.librenms_url is None and s.librenms_token is None


def test_the_config_backup_volume_is_separate_from_the_link_volume(link, path):
    link()
    assert not (link.dir / managed.CONFIG_BACKUP_FILE).exists()
    assert not (link.cb_dir / managed.MONITOR_FILE).exists()
    # a config-backup.json in the link volume counts for nothing
    (link.cb_dir / managed.CONFIG_BACKUP_FILE).rename(link.dir / managed.CONFIG_BACKUP_FILE)
    assert state(load_settings(), "config-backup").state == "waiting"


def test_the_volume_alone_no_longer_makes_oxidized_managed(link, path):
    s = load_settings()
    assert s.oxidized_url is None
    assert state(s, "config-backup").state == "waiting"


def test_a_token_that_is_wrong_in_one_key_leaks_nowhere(link, path):
    link({**LINK, "token": "bad token " + TOKEN, "address": "ftp://" + TOKEN})
    s = load_settings()
    assert TOKEN not in " ".join(s.parse_warnings) and TOKEN not in repr(s.managed)


def test_a_link_file_that_is_a_directory_or_a_link_isnt_read(link, path, tmp_path):
    f = link.dir / managed.MONITOR_FILE
    f.mkdir()
    assert "regular file" in state(load_settings()).why
    f.rmdir()
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps(LINK))
    f.symlink_to(target)
    assert state(load_settings()).state == "waiting"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_an_unreadable_link_file_names_the_owner_not_the_path(link, path):
    f = link()
    f.chmod(0)
    m = state(load_settings())
    assert m.state == "waiting" and "can't open the link file" in m.why
    assert str(f) not in m.why


def test_unknown_keys_are_ignored(link, path):
    link({**LINK, "added_in_a_minor": {"x": 1}, "token_id": "not a number"})
    s = load_settings()
    assert s.librenms_token == TOKEN and managed.read_link(str(link.dir)).token_id is None


# --- a source entry takes the place of the engine ----------------------------------

def add_source(client, name, **inputs):
    return client.post("/settings/source", json={"source": name, "id": None, "inputs": inputs})


def add_before_the_stack(client, name, **inputs):
    """An entry from before the move to the stack file: the page refuses a new
    one for a managed engine, so it is saved while there is no link volume."""
    here = managed.LINK_DIR, managed.CONFIG_BACKUP_DIR
    managed.LINK_DIR = managed.CONFIG_BACKUP_DIR = "/nonexistent/link"
    try:
        r = add_source(client, name, **inputs)
    finally:
        managed.LINK_DIR, managed.CONFIG_BACKUP_DIR = here
    assert r.status_code == 200, r.text


def test_a_typed_entry_wins_so_nothing_is_polled_twice(link, opened, client):
    link()
    add_before_the_stack(client, "librenms", address="https://librenms.example.net",
                         token="FAKE-typed-token")
    s = load_settings()
    assert (s.librenms_url, s.librenms_token) == ("https://librenms.example.net", "FAKE-typed-token")
    m = state(s)
    assert (m.state, m.typed) == ("shadowed", "other")
    assert TOKEN not in repr(s)
    assert list(available(s)).count("librenms") == 1


def test_a_typed_entry_for_the_oxidized_in_the_stack_wins_too(link, opened, client):
    link()
    add_before_the_stack(client, "oxidized", address="http://oxidized.example.net:8888")
    assert load_settings().oxidized_url == "http://oxidized.example.net:8888"
    assert state(load_settings(), "config-backup").state == "shadowed"


def test_an_oxidized_entry_for_the_stack_engine_gives_way_to_it(link, opened, client, path):
    """#357: patchbay's config turns the engine's web listener off, so an
    entry that reaches it through an alias would reach nothing. The engine is
    managed all the same; the entry stays on Settings, unused, and an upgrade
    note says so instead of the offer to switch."""
    from patchbay import upgrade_notes
    link()
    add_before_the_stack(client, "oxidized", address="http://oxidized:8888")
    s = load_settings()
    m = state(s, "config-backup")
    assert (m.state, m.typed, m.address) == ("polled", "built-in", "http://config-backup:8888")
    assert s.oxidized_url == "http://config-backup:8888"
    assert "oxidized" not in s.unusable and "oxidized" not in s.source_verify
    assert list(available(s)).count("oxidized") == 1
    assert upgrade_notes.CHECKS["oxidized_entry_managed"](None, s)
    assert not managed.CHECKS["managed:oxidized"](None, s)
    client.get("/ops")
    assert not any(i["key"] == "managed:oxidized" for i in ops_items(path))
    page = client.get("/settings/sources").text
    section = page.split('id="managed-config-backup"')[1].split("</tr>")[0]
    assert "points at this engine" in section and "use it" in section
    assert "oxidized" in shown(client)                  # the entry stays, to remove


def test_an_oxidized_entry_wins_while_the_link_file_cant_be_used(link, opened, client):
    link()
    link.backup(raw="{ no")
    add_before_the_stack(client, "oxidized", address="http://oxidized:8888")
    s = load_settings()
    assert (state(s, "config-backup").state, state(s, "config-backup").typed) == ("shadowed", "built-in")
    assert s.oxidized_url == "http://oxidized:8888"
    from patchbay import upgrade_notes
    assert not upgrade_notes.CHECKS["oxidized_entry_managed"](None, s)


def test_an_env_file_entry_wins_as_well(link, clean_env, path):
    link()
    clean_env.setenv("LIBRENMS_URL", "http://librenms:8000")
    clean_env.setenv("LIBRENMS_TOKEN", "FAKE-env-token")
    s = load_settings()
    assert (s.librenms_url, s.librenms_token) == ("http://librenms:8000", "FAKE-env-token")
    assert (state(s).state, state(s).typed) == ("shadowed", "built-in")


@pytest.mark.parametrize("address, built_in", [
    ("http://librenms:8000", True), ("http://monitor:8000/", True), ("http://MONITOR:8000", True),
    ("monitor:8000", True), ("http://librenms:8001", False), ("http://librenms", False),
    ("https://librenms.example.net", False), ("http://monitor.example.net:8000", False),
    ("http://198.51.100.7:8000", False)])
def test_which_addresses_reach_the_built_in_engine(address, built_in):
    assert managed.points_at_built_in("librenms", address) is built_in


def test_the_oxidized_names(link):
    assert managed.points_at_built_in("oxidized", "http://oxidized:8888")
    assert not managed.points_at_built_in("oxidized", "http://oxidized:9999")


# --- the review item ------------------------------------------------------------------

def ops_items(path):
    with pdb.connect(path) as c:
        pdb.init(c)
        c.commit()
        return review.active(c, load_settings(), managed.CHECKS)


def saved_alias(client):
    add_before_the_stack(client, "librenms", address="http://librenms:8000",
                         token="FAKE-saved-token")


def test_a_saved_entry_for_the_alias_keeps_working_and_ops_offers_to_switch(link, opened, client, path):
    link()
    saved_alias(client)
    s = load_settings()
    assert (s.librenms_url, s.librenms_token) == ("http://librenms:8000", "FAKE-saved-token")
    page = client.get("/ops").text
    assert "Switch LibreNMS to the managed monitoring engine" in page
    assert 'data-option="switch"' in page and "for the change and turn it off afterward" not in page
    [item] = ops_items(path)
    assert item["key"] == "managed:librenms" and item["kind"] == "decide"
    assert {o["id"] for o in item["options"]} == {"switch", "keep"}
    assert "FAKE-saved-token" not in page and TOKEN not in page


def test_an_entry_for_another_server_gets_no_item(link, opened, client, path):
    link()
    add_before_the_stack(client, "librenms", address="https://librenms.example.net", token="FAKE-t")
    client.get("/ops")
    assert ops_items(path) == []


def test_no_item_without_the_stack(clean_env, opened, client, path):
    clean_env.setattr(managed, "LINK_DIR", "/nonexistent/link")
    saved_alias(client)
    client.get("/ops")
    assert ops_items(path) == []


def test_switching_removes_the_entry_and_polls_the_engine_once(link, opened, client, path):
    link()
    saved_alias(client)
    client.get("/ops")
    [item] = ops_items(path)
    r = client.post("/ops/review/choose", json={"id": item["id"], "option": "switch"})
    assert r.status_code == 200, r.text
    s = load_settings()
    assert (s.librenms_url, s.librenms_token) == ("http://monitor:8000", TOKEN)
    assert state(s).state == "polled"
    assert [e["source"] for e in stored(path).doc["sources"]] == []
    assert "librenms" not in stored(path).credentials
    assert ops_items(path) == []


def test_keeping_the_entry_changes_nothing_and_the_item_stays_closed(link, opened, client, path):
    link()
    saved_alias(client)
    client.get("/ops")
    [item] = ops_items(path)
    assert client.post("/ops/review/choose", json={"id": item["id"], "option": "keep"}).status_code == 200
    assert load_settings().librenms_token == "FAKE-saved-token"
    client.get("/ops")
    assert ops_items(path) == []


def test_switching_takes_sign_in_or_the_override(link, clean_env, path):
    clean_env.setenv(sources.OVERRIDE, "on")
    import patchbay.web as web
    c = TestClient(web.app)
    link()
    saved_alias(c)
    c.get("/ops")
    [item] = ops_items(path)
    clean_env.delenv(sources.OVERRIDE)
    page = c.get("/ops").text
    assert "Switch LibreNMS to the managed monitoring engine" in page    # still open
    assert "PATCHBAY_OPEN_SOURCE_EDITING=on in your env file for the change" in page
    assert 'data-option="keep"' in page and 'data-option="switch"' not in page
    assert "Switch to managed" not in page
    r = c.post("/ops/review/choose", json={"id": item["id"], "option": "switch"})
    assert r.status_code == 403
    assert load_settings().librenms_token == "FAKE-saved-token"
    assert ops_items(path)       # still open


# --- Settings ----------------------------------------------------------------------------

def test_settings_shows_the_engines_by_role_with_nothing_to_edit(link, opened, client):
    link()
    page = client.get("/settings/sources").text
    section = page.split('<section class="set" id="sources"')[1].split("</section>")[0]
    assert 'id="managed-monitor"' in section and "Monitoring engine" in section
    assert 'id="managed-config-backup"' in section and "Config backup engine" in section
    assert "http://monitor:8000" in section and "managed by the stack file" in section
    assert shown(client) == {}                          # no row to edit or remove
    # the menu lists them, and says that there is nothing to add
    for value, engine in (("librenms", "LibreNMS"), ("oxidized", "Oxidized")):
        assert (f'<option value="{value}" data-note="The stack already runs {engine}, so there '
                f'is nothing to add.">{engine} (already set up)</option>') in section
    assert TOKEN not in page


def test_settings_says_why_an_engine_isnt_polled(link, opened, client):
    link(raw="{ no")
    page = client.get("/settings/sources").text
    assert ">not polled<" in page and "isn&#39;t valid JSON" in page


def test_a_managed_source_cant_be_added_by_hand(link, opened, client, path):
    link()
    for name in ("librenms", "oxidized"):
        r = add_source(client, name, address="https://x.example.net", token="FAKE-t")
        assert r.status_code == 400 and "The stack already runs" in r.text
    assert "sources" not in stored(path).doc or stored(path).doc["sources"] == []
    assert load_settings().librenms_token == TOKEN


def test_an_install_with_its_own_engines_works_as_before(clean_env, opened, client, path):
    clean_env.setattr(managed, "LINK_DIR", "/nonexistent/link")
    assert add_source(client, "librenms", address="https://librenms.example.net",
                      token="FAKE-t").status_code == 200
    s = load_settings()
    assert s.librenms_url == "https://librenms.example.net" and s.managed == ()


# --- the token reaches nothing else ----------------------------------------------------

def test_the_token_is_in_no_page_export_or_message(link, opened, client, path):
    link()
    client.get("/ops")
    texts = [client.get(u).text for u in ("/settings", "/ops", "/")]
    s = load_settings()
    texts += [sources.hide(f"401 for X-Auth-Token: {TOKEN} at {s.librenms_url}", s, "librenms")]
    texts += list(s.parse_warnings)
    with pdb.connect(path) as c:
        # settings history, the saved settings, and review items
        texts += [json.dumps([tuple(r) for r in c.execute(f"SELECT * FROM {t}")], default=str)
                  for t, in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                  if re.fullmatch(r"[a-z_]+", t)]
    assert not [t for t in texts if TOKEN in t]
    assert "•••" in texts[3] and TOKEN not in texts[3]
    assert not [t for t in texts if "7|FAKE" in t]


def test_a_deeply_nested_link_file_degrades(link, path):
    link(raw="[" * 10000)
    assert state(load_settings()).state == "waiting"


def test_switching_refuses_while_the_link_file_cant_be_read(link, opened, client, path):
    link()
    saved_alias(client)
    client.get("/ops")
    [item] = ops_items(path)
    link(raw="{ no")
    r = client.post("/ops/review/choose", json={"id": item["id"], "option": "switch"})
    assert r.status_code == 409 and "isn't valid JSON" in r.text
    assert load_settings().librenms_token == "FAKE-saved-token"


def test_switching_leaves_an_entry_that_was_changed_since(link, opened, client, path):
    link()
    saved_alias(client)
    client.get("/ops")
    [item] = ops_items(path)
    now = shown(client)["librenms"]
    assert client.post("/settings/source", json={"source": "librenms", "id": now["id"], "inputs": {
        **now["inputs"], "address": "https://nms.example.net", "token": "FAKE-new"}}).status_code == 200
    r = client.post("/ops/review/choose", json={"id": item["id"], "option": "switch"})
    assert r.status_code == 409
    assert load_settings().librenms_url == "https://nms.example.net"


def test_a_trailing_dot_is_the_same_host():
    assert managed.points_at_built_in("librenms", "http://monitor.:8000")


# --- third-party collector plugins (#610) ----------------------------------------------------

# built at run time, so no stack frame's source line holds it
_SECRET = "https://user:" + "hunter2" + "@example.net/api?token=" + "FAKE-in-query"


class _Ep:
    def __init__(self, name, value, obj=None, exc=None):
        self.name, self.value, self._obj, self._exc = name, value, obj, exc

    def load(self):
        if self._exc:
            raise self._exc
        return self._obj


class _Coll:
    contract_version, settings_fields = 4, ()

    def __init__(self, name, on):
        self.name, self._on = name, on

    def configured(self, settings):
        return self._on

    def collect(self, settings, conn):
        return "ok"


@pytest.fixture()
def plugins(monkeypatch):
    from importlib import metadata

    from patchbay import collectors

    def install(*eps):
        monkeypatch.setattr(collectors, "_REGISTRY", dict(collectors._REGISTRY))
        monkeypatch.setattr(collectors, "_DECLARED", {})
        monkeypatch.setattr(collectors, "_PLUGINS", [])
        monkeypatch.setattr(collectors, "_discovered", False)
        monkeypatch.setattr(metadata, "entry_points", lambda group: list(eps))
    return install


def _plugin_section(client):
    page = client.get("/settings/sources").text
    return page.split('<section class="set" id="sources"')[1].split("</section>")[0]


def test_settings_lists_a_loaded_plugin_with_its_entry_point(plugins, opened, client):
    plugins(_Ep("proxmox", "patchbay_proxmox:collector", _Coll("proxmox", True)))
    section = _plugin_section(client)
    assert 'id="plugin-proxmox"' in section and "patchbay_proxmox:collector" in section
    assert "loaded and polled" in section and "never polled" in section


def test_settings_says_a_plugin_that_isnt_configured_isnt_polled(plugins, opened, client):
    plugins(_Ep("proxmox", "patchbay_proxmox:collector", _Coll("proxmox", False)))
    section = _plugin_section(client)
    assert 'id="plugin-proxmox"' in section and "not configured, so not polled" in section


def test_settings_shows_a_short_error_for_a_plugin_that_wont_load(plugins, opened, client):
    boom = ModuleNotFoundError("No module named 'patchbay_gone' at https://user:hunter2@example.net",
                               name="patchbay_gone")
    plugins(_Ep("gone", "patchbay_gone:collector", exc=boom),
            _Ep("ok", "patchbay_ok:collector", _Coll("ok", True)))
    section = _plugin_section(client)
    assert 'id="plugin-gone"' in section and 'id="plugin-ok"' in section
    assert "not loaded" in section and "ModuleNotFoundError, module patchbay_gone" in section
    assert "hunter2" not in section


def test_a_plugin_error_with_a_secret_shows_only_its_class(plugins, opened, client, caplog):
    plugins(_Ep("leaky", "patchbay_leaky:collector",
                exc=RuntimeError("cannot reach " + _SECRET)))
    page = client.get("/settings/sources").text
    assert "RuntimeError (the server log has more)" in page
    assert "hunter2" not in page and "FAKE-in-query" not in page
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "leaky" in logged and "Traceback" in logged
    assert "RuntimeError" in logged and "File " in logged
    assert "hunter2" not in logged and "FAKE-in-query" not in logged and "example.net" not in logged


def test_settings_shows_no_plugin_table_without_plugins(plugins, opened, client):
    plugins()
    section = _plugin_section(client)
    assert "Collector plugins" not in section and 'id="plugin-' not in section


def test_a_plugin_whose_check_raises_doesnt_break_settings(plugins, opened, client, caplog,
                                                             monkeypatch):
    monkeypatch.setattr(collectors, "_CHECK_LOGGED", set())
    class Bad(_Coll):
        def configured(self, settings):
            raise RuntimeError("bad " + _SECRET)
    plugins(_Ep("bad", "patchbay_bad:collector", Bad("bad", True)))
    r = client.get("/settings/sources")
    assert r.status_code == 200 and client.get("/settings").status_code == 200
    section = r.text.split('<section class="set" id="sources"')[1].split("</section>")[0]
    assert "not configured" in section and "RuntimeError (the server log has more)" in section
    assert "hunter2" not in r.text
    logged = [r.getMessage() for r in caplog.records if "configured() failed" in r.getMessage()]
    assert len(logged) == 1 and "Traceback" in logged[0] and "RuntimeError" in logged[0]
    assert "File " in logged[0] and "hunter2" not in logged[0] and "example.net" not in logged[0]
    client.get("/settings/sources")                      # a second render
    assert len([r for r in caplog.records if "configured() failed" in r.getMessage()]) == 1


def _poll_record(opened, lines):
    with pdb.connect(opened) as conn:
        pdb.init(conn)
        pdb.set_state(conn, "last_poll", json.dumps({"lines": lines}))


def test_a_plugins_last_poll_shows_failed_without_its_message(plugins, opened, client):
    plugins(_Ep("proxmox", "patchbay_proxmox:collector", _Coll("proxmox", True)))
    _poll_record(opened, ["[fail] proxmox: boom https://user:hunter2@example.net"])
    page = client.get("/settings/sources").text
    row = page.split('id="plugin-proxmox"')[1].split("</tr>")[0]
    assert 'tag warn">failed' in row and "hunter2" not in page and "boom" not in row


def test_a_plugins_last_poll_shows_ok_after_a_success(plugins, opened, client):
    plugins(_Ep("proxmox", "patchbay_proxmox:collector", _Coll("proxmox", True)))
    with pdb.connect(opened) as conn:
        pdb.init(conn)
        pdb.record_source_success(conn, "proxmox", pdb.now() - 120, pdb.now() - 60)
    row = client.get("/settings/sources").text.split('id="plugin-proxmox"')[1].split("</tr>")[0]
    assert 'tag ok">ok' in row


def test_a_plugins_entry_point_is_escaped(plugins, opened, client):
    plugins(_Ep("x", "<script>alert(1)</script>:c", _Coll("x", True)))
    page = client.get("/settings/sources").text
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;alert(1)" in page
