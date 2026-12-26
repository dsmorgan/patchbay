"""A plugin's declared settings (#644, ADR-0008): the form, the encrypted
credential, version changes, the settings file, and that the rules of ADR-0005
hold for a plugin as they do for a built-in source. tests/test_sources.py has
the built-in sources'. Every credential here is fake, and every server is this
test's own."""
from __future__ import annotations

import base64
import dataclasses
import html
import json
import re
import sqlite3
import sys
import time
import uuid
from importlib import metadata
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

from patchbay import (cli, collectors, db as pdb, limits, plugin_install, plugin_settings as ps,
                      settings_store as store, source_check, source_view, sources, vault)
from patchbay.config import environment, load_settings
from patchbay.plugin_settings import Address, Choice, Secret, Switch, Text
from tests.example_settings_plugin import ExampleIpam
from tests.test_plugin_contract import Ep
from tests.test_settings import (client, history, path, raises, settings_text,  # noqa: F401
                                 settings_toml, start, stored)
from tests.test_sources import DRIPS, Stub, opened, post, serve_raw, shown, stub  # noqa: F401
from tests.test_sources import test_connection as check_connection

check_connection.__test__ = False
NAME = "example-ipam"
TOKEN, OTHER = "FAKE-plug1n-canary", "FAKE-0ther-plugin-canary"
URL = "https://ipam.example.net"
SUBNETS = [{"cidr": "192.0.2.0/24", "description": "servers"}]


@pytest.fixture()
def use(monkeypatch, clean_env):
    """use(plugin, ...) makes these the installed plugins; use() removes them."""
    built_in = collectors.built_in_collectors()

    def do(*plugins):
        monkeypatch.setattr(collectors, "_REGISTRY", dict(built_in))
        monkeypatch.setattr(collectors, "_DECLARED", {})
        monkeypatch.setattr(collectors, "_ENTRY_POINTS", {})
        monkeypatch.setattr(collectors, "_PLUGINS", [])
        monkeypatch.setattr(collectors, "_discovered", False)
        monkeypatch.setattr(metadata, "entry_points", lambda group: [Ep(p) for p in plugins])
        return collectors.plugins()
    return do


@pytest.fixture()
def really(monkeypatch, clean_env, tmp_path):
    """really(source) installs a package with this code, or the example's, so
    that another process finds it too."""
    built_in, n = collectors.built_in_collectors(), []

    def do(code=None):
        code = code or Path(sys.modules[ExampleIpam.__module__].__file__).read_text()
        n.append(1)
        module = f"example_ipam_{uuid.uuid4().hex}"     # no test may import another's
        site = tmp_path / f"site{len(n)}"
        info = site / f"{module}-1.0.dist-info"
        info.mkdir(parents=True)
        (site / f"{module}.py").write_text(code)
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {module}\nVersion: 1.0\n")
        (info / "entry_points.txt").write_text(
            f"[patchbay.collectors]\nipam = {module}:ExampleIpam\n")
        monkeypatch.syspath_prepend(str(site))
        monkeypatch.setattr(collectors, "_REGISTRY", dict(built_in))
        monkeypatch.setattr(collectors, "_DECLARED", {})
        monkeypatch.setattr(collectors, "_ENTRY_POINTS", {})
        monkeypatch.setattr(collectors, "_PLUGINS", [])
        monkeypatch.setattr(collectors, "_discovered", False)
        assert [p["error"] for p in collectors.plugins() if p["name"] == "ipam"] == [""]
    return do


def version(*fields, **attrs):
    """Another version of the example, with these fields."""
    return type("Later", (ExampleIpam,), {"settings_fields": fields, **attrs})()


def save(client, url="/settings/source", name=NAME, /, **own):
    """Save with these of the plugin's own inputs, and patchbay's as `_note`."""
    r = post(client, name, url, **{k[1:] if k[0] == "_" else f"own.{k}": v for k, v in own.items()})
    return r


def saved(client, **more):
    r = save(client, **{"address": URL, "token": TOKEN, "family": "all", **more})
    assert r.status_code == 200, r.text


def errors(r):
    assert r.status_code == 400, r.text
    return r.json()["detail"]["errors"]


def entry(path):
    return next(iter(stored(path).doc.get("plugins", ())), None)


def credential(path, name=NAME):
    return vault.Vault(environment()).open(sources.target(entry(path)),
                                           stored(path).credentials[name][0])


def values():
    return dict(load_settings().values_for(NAME))


def poll(path):
    """One poll of what is set up, as the poller does it."""
    from patchbay import poll as p
    s, report = load_settings(), p.Report()
    with pdb.connect(path) as c:
        p.run_cycle(c, s, collectors.available(s), report,
                    configured=list(collectors.available(s)), full=True)
        c.commit()
    return "\n".join(report.lines)


def everything(path, client, tmp_path, capsys):
    """Every text that patchbay makes: pages, files, output, and the database."""
    import patchbay.web as web

    capsys.readouterr()
    urls = ("/", "/ops", "/ops?tab=collect", "/configs", "/alerts", "/drift", "/topology",
            "/routed", "/patchpanel", "/vlans", "/ports", "/clients", "/guests", "/snapshots",
            "/backups", "/api/freshness", f"/settings/search?q={NAME}", "/ops/support-bundle",
            "/settings/export/settings.toml", "/settings/file")
    # these two are for a signed-in session only, whatever the override says
    client.app.dependency_overrides[web._backup_download_gate] = lambda: None
    try:
        answers = {u: client.get(u) for u in urls}
    finally:
        client.app.dependency_overrides.clear()
    assert {u for u, r in answers.items() if r.status_code != 200} == set()
    texts = {u: r.content.decode("latin-1") for u, r in answers.items()}
    texts["settings"] = settings_text(client)
    cli.main(["settings", "export"])
    cli.main(["snapshot", "--out", str(tmp_path / "s.html")])
    texts |= {"output": "".join(capsys.readouterr()), "snapshot": (tmp_path / "s.html").read_text(),
              "history": repr(history(path)), "stored": repr(stored(path)),
              "settings object": repr(load_settings().plugins)}
    with sqlite3.connect(path) as c:
        texts["dump"] = "\n".join(c.iterdump())
    for f in Path(path).parent.iterdir():
        if f.is_file():
            texts[f.name] = f.read_bytes().decode("latin-1")
    return texts


# --- add, test, edit, and remove one, with no variable and no restart -----------------

def test_a_plugin_is_added_tested_edited_and_removed_on_the_page(
        opened, client, really, stub, tmp_path, capsys, caplog):
    really()
    start(opened)
    body = client.get("/settings/sources").text
    assert '<template data-kind="example-ipam"' in body and "select Add a source" in body
    assert collectors.available(load_settings()) == {}
    stub.body = SUBNETS
    typed = {"address": stub.url, "token": TOKEN, "tenant": "red", "family": "v4", "archived": "on"}
    r = save(client, "/settings/source/test", **typed)
    assert r.json() == {"ok": True, "connected": True,
                        "message": "Connected. Example IPAM answered."}
    assert entry(opened) is None and len(stub.seen) == 1
    assert save(client, **typed, _note="mine").status_code == 200
    assert entry(opened) == {"source": NAME, "note": "mine", "settings": {
        "address": stub.url, "tenant": "red", "family": "v4", "archived": True}}
    assert credential(opened) == {"token": TOKEN}
    assert f"{NAME}: 1 subnets" in poll(opened)
    method, url, headers, _ = stub.seen[-1]
    assert (method, url) == ("GET", "/subnets?tenant=red&family=v4&archived=yes")
    assert headers["X-Token"] == TOKEN
    row = shown(client)[NAME]
    assert row["inputs"] == {"own.address": stub.url, "own.tenant": "red", "own.family": "v4",
                             "own.archived": "on", "verify": "", "ca_file": "", "note": "mine"}
    assert "Tenant: red" in row["row"] and "Addresses to read: IPv4 only" in row["row"]
    # the note alone keeps the credential
    assert save(client, _note="new").status_code == 200 and credential(opened) == {"token": TOKEN}
    assert save(client, tenant="", token=OTHER).status_code == 200
    poll(opened)
    assert stub.seen[-1][2]["X-Token"] == OTHER and "tenant=&" in stub.seen[-1][1]
    for where, text in everything(opened, client, tmp_path, capsys).items():
        assert TOKEN not in text and OTHER not in text, where
    assert TOKEN not in caplog.text
    says = [h for h in history(opened) if h["setting"] == store.CREDENTIAL]
    assert "Example IPAM: credential saved" in html.unescape(settings_text(client))
    assert says and TOKEN not in repr(says)
    r = client.post("/settings/source/delete", json={"source": NAME, "id": shown(client)[NAME]["id"]})
    assert r.status_code == 200 and entry(opened) is None and not stored(opened).credentials
    assert collectors.available(load_settings()) == {}
    assert NAME not in shown(client)


def test_each_kind_still_has_one_entry(opened, client, use):
    use(ExampleIpam)
    saved(client)
    r = client.post("/settings/source", json={"source": NAME, "id": None, "inputs": {
        "own.address": "https://two.example.net", "own.token": OTHER, "own.family": "all"}})
    assert r.status_code == 400 and "supports one Example IPAM" in r.text
    assert len(stored(opened).doc["plugins"]) == 1
    with pytest.raises(store.BadSettings):
        store.from_toml(f'[[plugins]]\nsource = "{NAME}"\n' * 2)
    template = client.get("/settings/sources").text
    assert f'<option value="{NAME}">' not in template


def test_the_values_are_read_only_and_none_until_set(opened, client, use):
    use(ExampleIpam)
    assert values() == {}
    saved(client)
    assert values() == {"address": URL, "token": TOKEN, "tenant": None, "family": "all",
                        "archived": False}
    with pytest.raises(TypeError):
        load_settings().values_for(NAME)["address"] = "x"
    assert dict(load_settings().values_for("librenms")) == {}
    assert TOKEN not in repr(load_settings().plugins)


def test_a_plugins_own_check_runs_only_with_complete_settings(opened, client, use):
    seen = []

    def configured(self, settings):
        seen.append(settings.values_for(NAME)["address"])
        return False
    use(version(*ExampleIpam.settings_fields, configured=configured))
    client.get("/settings/sources")
    assert seen == []
    saved(client)
    assert NAME not in collectors.available(load_settings()) and set(seen) == {URL}


# --- rule 5: where the credential may go ------------------------------------------------

CHANGES = [{"address": "https://evil.example.net"}, {"tenant": "x"}, {"family": "v4"},
           {"archived": "on"}, {"_verify": "off"}]


@pytest.mark.parametrize("url", ["/settings/source", "/settings/source/test"])
@pytest.mark.parametrize("change", CHANGES)
def test_a_changed_setting_or_check_needs_the_credential_again(
        opened, client, use, monkeypatch, change, url):
    use(ExampleIpam)
    saved(client)
    monkeypatch.setattr(source_check, "run", raises(AssertionError("connected")))
    r = save(client, url, **change)
    assert errors(r) == {"own.token": source_view.AGAIN_PLUGIN}
    assert entry(opened)["settings"]["address"] == URL and credential(opened) == {"token": TOKEN}


@pytest.mark.parametrize("change", CHANGES)
def test_entering_it_again_is_enough(opened, client, use, change):
    use(ExampleIpam)
    saved(client)
    assert save(client, **change, token=OTHER).status_code == 200
    assert credential(opened) == {"token": OTHER} and values()["token"] == OTHER


def test_the_credential_is_encrypted_for_every_setting(opened, client, use):
    """Someone who can write to the database can't point it elsewhere."""
    use(ExampleIpam)
    saved(client)
    with sqlite3.connect(opened) as c:
        c.execute("UPDATE settings SET entry = replace(entry, 'ipam.example', 'evil.example') "
                  "WHERE setting = 'plugins'")
    s = load_settings()
    assert NAME in s.unusable and not s.values_for(NAME)
    assert "can't read its saved credential" in poll(opened)
    assert "enter it again" in shown(client)[NAME]["row"]


def test_a_stricter_check_keeps_the_credential(opened, client, use):
    use(ExampleIpam)
    saved(client, _verify="off")
    assert load_settings().verify_for(NAME) is False
    assert save(client, _verify="on").status_code == 200
    assert load_settings().verify_for(NAME) is True and credential(opened) == {"token": TOKEN}


def test_poll_client_uses_the_sources_own_check(opened, client, use, monkeypatch):
    use(ExampleIpam)
    saved(client, _verify="off")
    seen = []
    monkeypatch.setattr(limits.httpx, "Client", lambda **k: seen.append(k["verify"]))
    limits.poll_client(load_settings(), NAME, timeout=1)
    assert seen == [False]


def test_the_settings_file_on_the_page_cant_move_a_credential(opened, client, use):
    use(ExampleIpam)
    saved(client)
    settings_toml(opened, f'[[plugins]]\nsource = "{NAME}"\n'
                          '[plugins.settings]\naddress = "https://evil.example.net"\nfamily = "all"\n')
    pick = re.search(r'class="import" value="([^"]*)"', client.get("/settings/file").text)[1]
    r = client.post("/settings/import", json={"picks": [html.unescape(pick)]})
    assert r.status_code == 409, r.text
    assert entry(opened)["settings"]["address"] == URL


def test_an_optional_secret_can_be_removed(opened, client, use):
    use(version(Address("address", "Address"), Secret("user", "User"),
                Secret("pin", "PIN", required=False)))
    assert save(client, address=URL, user="u", pin=TOKEN).status_code == 200
    assert credential(opened) == {"user": "u", "pin": TOKEN}
    assert 'data-f="drop.pin"' in client.get("/settings/sources").text
    assert "own.pin" in errors(save(client, pin=OTHER, **{"_drop.pin": "on"}))
    assert save(client, **{"_drop.pin": "on"}).status_code == 200
    assert credential(opened) == {"user": "u"} and values()["pin"] is None
    # a change that needs everything again deletes what was left empty
    assert save(client, pin=TOKEN).status_code == 200
    assert save(client, address="https://b.example.net", user="u2").status_code == 200
    assert credential(opened) == {"user": "u2"}


# --- who may edit ------------------------------------------------------------------------

def test_without_sign_in_nobody_edits_a_plugin_on_the_page(path, client, use):
    use(ExampleIpam)
    start(path)
    body = client.get("/settings/sources").text
    assert '<template data-kind' not in body and "not set up" in body
    for url in ("/settings/source", "/settings/source/delete", "/settings/source/test"):
        r = client.post(url, json={"source": NAME, "id": None, "inputs": {
            "own.address": URL, "own.token": TOKEN}})
        assert r.status_code == 403 and TOKEN not in r.text
    assert entry(path) is None


def test_without_sign_in_an_import_sets_a_plugin_up(path, client, use, clean_env):
    """The env file still owns the built-in sources, and they stay there."""
    use(ExampleIpam)
    clean_env.setenv("LIBRENMS_URL", "https://librenms.example.net")
    clean_env.setenv("LIBRENMS_TOKEN", "t")
    clean_env.setenv("MY_IPAM_PASSWORD", TOKEN)
    start(path)
    f = settings_toml(path, FILE)
    assert cli.main(["settings", "import", str(f)]) in (0, None)
    assert "sources" not in stored(path).doc
    assert set(collectors.available(load_settings())) == {"librenms", NAME}
    assert "data-inputs" not in client.get("/settings/sources").text.split('id="sources"')[1]


def words(markup):
    """What a reader sees of a piece of a page."""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", markup)).split())


# --- a plugin that declares nothing --------------------------------------------------------

def test_a_plugin_that_declares_nothing_needs_no_settings(opened, client, use):
    class Plain:
        name, title = "example-plain", "Example Plain"
        contract_version, settings_fields = 4, ()

        def collect(self, settings, conn):
            return ""
    use(Plain())
    assert "example-plain" in collectors.available(load_settings())
    assert dict(load_settings().values_for("example-plain")) == {}
    body = client.get("/settings/sources").text
    assert "One that isn't in the form needs no settings." in re.sub(r"\s+", " ", body)
    assert '<template data-kind="example-plain"' not in body
    r = client.post("/settings/source", json={"source": "example-plain", "id": None, "inputs": {}})
    assert r.status_code == 400 and "declares no" in r.text


def test_a_plugin_that_stopped_declaring_settings_is_not_called_missing(opened, client, use):
    use(ExampleIpam)
    saved(client, tenant="red")

    class Plain:
        name, title = NAME, "Example IPAM"
        contract_version, settings_fields = 4, ()

        def collect(self, settings, conn):
            return ""
    use(Plain())
    row = re.search(rf'<tr class="row" id="row-{NAME}".*?</tr>',
                    client.get("/settings/sources").text, re.S)[0]
    assert "tenant: red" in row and "settings not in use the plugin declares no settings" in words(row)
    assert "installed" not in row


# --- what a form refuses ----------------------------------------------------------------------

@pytest.mark.parametrize("own, wrong", [
    ({"address": ""}, "address"), ({"address": "ipam.example.net"}, "address"),
    ({"address": "https://u:p@ipam.example.net"}, "address"), ({"address": "https://a b"}, "address"),
    ({"token": ""}, "token"), ({"token": "a\x01b"}, "token"), ({"tenant": "a\nb"}, "tenant"),
    ({"family": "v9"}, "family"), ({"_verify": "file", "_ca_file": "x"}, None)])
@pytest.mark.parametrize("url", ["/settings/source", "/settings/source/test"])
def test_a_refused_form_names_the_input_and_repeats_no_secret(opened, client, use, url, own, wrong):
    use(ExampleIpam)
    r = save(client, url, **{"address": URL, "token": TOKEN, "family": "all", **own})
    assert set(errors(r)) == {f"own.{wrong}" if wrong else "ca_file"}
    assert TOKEN not in r.text and entry(opened) is None
    assert TOKEN not in client.get("/settings/sources").text


def test_the_page_escapes_a_plugins_text(opened, client, use):
    bad = """<script>x</script>"'{{7*7}}"""
    use(version(Address("address", bad, help=bad, example=bad), Text("t", bad, default=bad),
                Choice("c", bad, options={bad: bad}), Secret("s", bad, help=bad, required=False)))
    for _ in range(2):
        body = client.get("/settings/sources").text
        assert "<script>x" not in body and "{{7*7}}" in body
        for m in re.findall(r"data-(?:blank|inputs)='([^']*)'", body):
            json.loads(html.unescape(m))
        assert save(client, address=URL, t=bad, c=bad, s="s").status_code == 200
    assert "<script>x" not in settings_text(client)


@pytest.mark.parametrize("plugins", [0, 1])
def test_the_page_lists_the_wheels_that_werent_installed(opened, client, use, monkeypatch,
                                                         tmp_path, plugins):
    use(*[ExampleIpam()][:plugins])     # with no plugin loaded, there is no plugin table
    monkeypatch.setattr(plugin_install, "DEFAULT_TARGET", tmp_path / "installed")
    assert "skippedwheels" not in client.get("/settings/sources").text
    bad = "<script>x</script>.whl"
    plugin_install._write_record(plugin_install.DEFAULT_TARGET,
                                 [plugin_install._entry(bad, "{{7*7}} <b>why</b>")])
    body = client.get("/settings/sources").text
    assert 'id="skippedwheels"' in body and "{{7*7}} &lt;b&gt;why" in body
    assert "&lt;script&gt;x" in body and "<script>x" not in body
    (plugin_install.DEFAULT_TARGET / plugin_install.RECORD).write_text("{bad")
    response = client.get("/settings/sources")
    assert response.status_code == 200 and "skippedwheels" not in response.text


def test_a_plugins_field_cant_pass_for_one_of_patchbays(opened, client, use):
    use(version(Text("verify", "Verify"), Text("note", "Note"), Secret("ca_file", "CA")))
    assert save(client, verify="off", note="n", ca_file=TOKEN).status_code == 200
    assert "verify_certificate" not in entry(opened) and "note" not in entry(opened)


# --- the declaration -----------------------------------------------------------------------------

A = Address("address", "Address")


@pytest.mark.parametrize("fields, why", [
    ("address", "isn't a list"), (({"name": "x"},), "setting 1 that it declares isn't an Address"),
    ((A, A), "setting 2 that it declares has the name of an earlier one"),
    ((Text("Bad-Name", "x"),), "has a name"), ((Text("x", ""),), "needs a label"),
    ((Text("x", "a\nb"),), "needs a label"), ((Text("x", 7),), "needs a label"),
    ((Text("x", "x", help="h" * 301),), "help text"), ((Text("x", "x", required=1),), "required"),
    ((Text("x", "x", default=7),), "isn't text"),
    ((Address("x", "x", default="nope"),), "doesn't take itself"),
    ((Choice("x", "x", options={}),), "needs options"),
    ((Choice("x", "x", options={"a": "A"}, default="b"),), "doesn't take itself"),
    ((Switch("x", "x", default="on"),), "True or False"),
    (tuple(Text(f"x{n}", "x") for n in range(31)), "more than 30"),
])
def test_a_bad_declaration_refuses_the_plugin_with_a_reason(client, use, opened, fields, why):
    use(version(*fields) if isinstance(fields, tuple) else version(settings_fields=fields))
    if not isinstance(fields, tuple):
        use(type("P", (ExampleIpam,), {"settings_fields": fields})())
    (found,) = collectors.plugins()
    assert why in found["error"] and found["collector"] == ""
    assert why in html.unescape(client.get("/settings/sources").text)


def test_a_declaration_needs_a_contract_version_that_loads(use):
    assert "written for version 3 " in use(version(A, contract_version=3))[0]["error"]
    newer = collectors.CONTRACT_VERSION + 1
    assert use(version(A, contract_version=newer))[0]["error"].startswith(
        f"it needs version {newer}")


def test_the_check_of_a_declaration_never_quotes_it():
    with pytest.raises(ps.BadDeclaration) as e:
        ps.check_declaration((Text("x", "x\n" + TOKEN),))
    assert TOKEN not in str(e.value)


# --- another version of the plugin -----------------------------------------------------------------

F = {f.name: f for f in ExampleIpam.settings_fields}


def test_a_new_optional_field_changes_nothing(opened, client, use):
    use(ExampleIpam)
    saved(client)
    use(version(*F.values(), Text("site", "Site", required=False, default="main")))
    assert values() == {"address": URL, "token": TOKEN, "tenant": None, "family": "all",
                        "archived": False, "site": "main"}
    # and a save that leaves it alone doesn't ask for the credential
    assert save(client, _note="n").status_code == 200 and credential(opened) == {"token": TOKEN}


def test_a_new_required_field_or_secret_fails_the_poll_until_its_filled_in(opened, client, use, stub):
    use(ExampleIpam)
    saved(client, address=stub.url)
    use(version(*F.values(), Text("site", "Site name"), Secret("pin", "PIN")))
    assert values() == {}
    text = poll(opened)
    assert "Fill in these on Settings, under Data sources: Site name, PIN." in text and not stub.seen
    row = shown(client)[NAME]["row"]
    assert "incomplete" in row and "Site name, PIN" in html.unescape(row)
    assert set(errors(save(client, _note="n"))) == {"own.site", "own.pin"}
    assert save(client, site="s", pin=OTHER, token=TOKEN).status_code == 200
    assert credential(opened) == {"token": TOKEN, "pin": OTHER} and values()["site"] == "s"


def test_a_removed_field_is_kept_for_the_version_that_has_it(opened, client, use):
    use(ExampleIpam)
    saved(client, tenant="red")
    use(version(F["address"], F["token"], F["family"], F["archived"]))
    assert "tenant" not in values() and values()["token"] == TOKEN
    assert "Not in use by this version of the plugin: tenant" in shown(client)[NAME]["row"]
    assert save(client, _note="n").status_code == 200
    use(ExampleIpam)            # back a version
    assert values()["tenant"] == "red" and values()["token"] == TOKEN


def test_a_removed_secret_goes_nowhere_new(opened, client, use):
    use(ExampleIpam)
    saved(client)
    use(version(F["address"]))
    assert values() == {"address": URL}
    use(ExampleIpam)
    assert values()["token"] == TOKEN           # nothing changed in between
    use(version(F["address"]))
    assert save(client, address="https://b.example.net").status_code == 200
    assert not stored(opened).credentials
    use(ExampleIpam)
    assert values() == {} and "API token" in load_settings().incomplete[NAME]


@pytest.mark.parametrize("now, was", [
    (Switch("tenant", "Tenant"), "red"), (Choice("tenant", "Tenant", options={"a": "A"}), "red"),
    (Address("tenant", "Tenant"), "red"), (Text("archived", "Archived"), None)])
def test_a_changed_type_is_never_guessed(opened, client, use, now, was):
    use(ExampleIpam)
    saved(client, tenant="red", archived="on")
    use(version(*({**F, now.name: now}).values()))
    assert values() == {} and now.label in load_settings().incomplete[NAME]
    assert client.get("/settings/sources").status_code == 200
    assert shown(client)[NAME]["inputs"][f"own.{now.name}"] == ""
    use(ExampleIpam)
    assert values()["tenant"] == "red" and values()["archived"] is True


def test_a_text_that_becomes_a_secret_is_encrypted_and_gone_as_text(
        opened, client, use, tmp_path, capsys):
    use(ExampleIpam)
    saved(client, tenant="FAKE-tenant-canary")
    saved(client, tenant="FAKE-tenant-canary", archived="on", token=OTHER)
    assert "FAKE-tenant-canary" in Path(opened).read_bytes().decode("latin-1")
    use(version(F["address"], F["token"], Secret("tenant", "Tenant"), F["family"], F["archived"]))
    # until it's encrypted, no page shows it, and nothing sends it
    assert "FAKE-tenant-canary" not in settings_text(client) + repr(history(opened))
    assert values() == {}
    cli._start_settings()
    assert credential(opened) == {"token": OTHER, "tenant": "FAKE-tenant-canary"}
    assert values()["tenant"] == "FAKE-tenant-canary"
    for where, text in everything(opened, client, tmp_path, capsys).items():
        assert "FAKE-tenant-canary" not in text, where
    use(ExampleIpam)        # and back: the old text isn't there to show
    assert values()["tenant"] is None and values()["token"] == OTHER
    assert "FAKE-tenant-canary" not in settings_text(client)


def test_a_text_that_becomes_a_secret_waits_for_a_lost_key(opened, client, use):
    use(ExampleIpam)
    saved(client, tenant="FAKE-tenant-canary")
    (Path(opened).parent / "patchbay.key").unlink()
    use(version(*{**F, "tenant": Secret("tenant", "Tenant")}.values()))
    cli._start_settings()
    assert "FAKE-tenant-canary" not in settings_text(client) + repr(history(opened))
    assert NAME in load_settings().unusable


def test_a_secret_that_becomes_text_never_shows_the_old_one(opened, client, use, tmp_path, capsys):
    use(ExampleIpam)
    saved(client)
    use(version(*{**F, "token": Text("token", "API token"), "pin": Secret(
        "pin", "PIN", required=False)}.values()))
    cli._start_settings()
    assert values() == {} and shown(client)[NAME]["inputs"]["own.token"] == ""
    for where, text in everything(opened, client, tmp_path, capsys).items():
        assert TOKEN not in text, where
    use(ExampleIpam)
    assert values()["token"] == TOKEN


# --- a plugin that is gone -----------------------------------------------------------------------------

def test_a_removed_plugin_keeps_its_settings_until_someone_deletes_them(
        opened, client, use, tmp_path, capsys):
    use(ExampleIpam)
    saved(client, tenant="red")
    use()
    assert list(collectors.available(load_settings())) == [NAME]    # it fails, and isn't gone (#718)
    assert f"[fail] {NAME}: The plugin isn't installed" in poll(opened)
    body = client.get("/settings/sources").text
    row = re.search(rf'<tr class="row" id="row-{NAME}".*?</tr>', body, re.S)[0]
    assert "tenant: red" in row and URL in row
    assert "settings not in use the plugin isn't installed" in words(row)
    assert 'data-do="delete"' in row and 'data-do="edit"' not in row
    for where, text in everything(opened, client, tmp_path, capsys).items():
        assert TOKEN not in text, where
    r = save(client, address="https://evil.example.net")
    assert r.status_code in (400, 409) and TOKEN not in r.text
    use(ExampleIpam)
    assert values()["token"] == TOKEN and values()["tenant"] == "red"
    use()
    rid = re.search(r'data-id="([^"]*)"', row)[1]
    assert client.post("/settings/source/delete", json={"source": NAME, "id": rid}).status_code == 200
    assert entry(opened) is None and not stored(opened).credentials
    assert collectors.available(load_settings()) == {}
    assert history(opened)[0]["setting"] == "plugins" and history(opened)[0]["new"] == ""
    assert f"{NAME}, address: {URL}" in settings_text(client)      # the history still reads


# --- files ------------------------------------------------------------------------------------------------

FILE = f'''[[plugins]]
source = "{NAME}"
verify_certificate = false
note = "from a file"
[plugins.settings]
address = "{URL}"
family = "v4"
archived = true
[plugins.secret_env]
token = "MY_IPAM_PASSWORD"
'''


def test_an_export_has_everything_but_the_secret_and_imports_again(opened, client, use, capsys, clean_env):
    use(ExampleIpam)
    clean_env.setenv("MY_IPAM_PASSWORD", TOKEN)
    start(opened)
    f = settings_toml(opened, FILE)
    assert cli.main(["settings", "import", str(f), "--dry-run"]) in (0, None)
    assert entry(opened) is None
    assert cli.main(["settings", "import", str(f)]) in (0, None)
    assert values() == {"address": URL, "token": TOKEN, "tenant": None, "family": "v4",
                        "archived": True}
    assert load_settings().verify_for(NAME) is False
    out = client.get("/settings/export/settings.toml").text
    assert TOKEN not in out and TOKEN not in "".join(capsys.readouterr())
    assert store.from_toml(out)["plugins"] == store.from_toml(FILE)["plugins"] == [entry(opened)]
    # again, and without the variable: nothing changes
    lines = len(history(opened))
    clean_env.delenv("MY_IPAM_PASSWORD")
    f.write_text(out)
    assert cli.main(["settings", "import", str(f)]) in (0, None)
    assert credential(opened) == {"token": TOKEN} and len(history(opened)) == lines
    # an edit on the page keeps the variable's name
    assert save(client, _note="n").status_code == 200
    assert entry(opened)["secret_env"] == {"token": "MY_IPAM_PASSWORD"}


def test_an_import_obeys_rule_5(opened, client, use, capsys, clean_env):
    use(ExampleIpam)
    saved(client)
    f = settings_toml(opened, FILE.replace(URL, "https://b.example.net"))
    for dry in (["--dry-run"], []):
        assert cli.main(["settings", "import", str(f), *dry]) == 1
        err = capsys.readouterr().err
        assert "secret_env" in err and "Traceback" not in err
    assert entry(opened)["settings"]["address"] == URL
    clean_env.setenv("MY_IPAM_PASSWORD", OTHER)
    assert cli.main(["settings", "import", str(f)]) in (0, None)
    assert values()["token"] == OTHER and values()["address"] == "https://b.example.net"
    assert OTHER not in "".join(capsys.readouterr())


def test_a_file_that_says_nothing_about_plugins_leaves_them(opened, client, use):
    use(ExampleIpam)
    saved(client)
    f = settings_toml(opened, "config_keep = 5\n")
    assert cli.main(["settings", "import", str(f)]) in (0, None)
    assert values()["token"] == TOKEN
    f.write_text("plugins = []\n")
    assert cli.main(["settings", "import", str(f)]) in (0, None)
    assert entry(opened) is None and not stored(opened).credentials


def test_the_first_start_takes_a_plugin_from_the_file(path, use, clean_env):
    """An install that is managed from files, with sign-in off."""
    use(ExampleIpam)
    clean_env.setenv("MY_IPAM_PASSWORD", TOKEN)
    settings_toml(path, FILE)
    before = values()
    cli._start_settings()
    assert values() == before and before["token"] == TOKEN
    assert credential(path) == {"token": TOKEN}
    assert TOKEN not in repr(history(path))


@pytest.mark.parametrize("text, says", [
    (FILE + f'[plugins.settings2]\ntoken = "{TOKEN}"\n', "settings2"),
    (FILE.replace('family = "v4"', f'token = "{TOKEN}"'), "is a secret"),
    (FILE.replace('"v4"', f'"{TOKEN}"'), "isn't one of the choices"),
    (FILE.replace("MY_IPAM_PASSWORD", "MY_IPAM"), "_PASSWORD"),
    (FILE.replace("true", "7"), "true, and false"), (FILE.replace(NAME, "librenms"), "[[sources]]"),
    (FILE.replace(URL, f"https://u:{TOKEN}@h.example.net"), "address"),
])
def test_a_bad_file_is_refused_without_repeating_a_secret(use, text, says):
    use(ExampleIpam)
    with pytest.raises(store.BadSettings) as e:
        store.from_toml(text)
    assert says in str(e.value) and TOKEN not in str(e.value)


def test_an_import_says_what_it_doesnt_use(opened, use, capsys):
    use(ExampleIpam)
    start(opened)
    f = settings_toml(opened, FILE.replace("family", "famly") + 'pin = "MY_PIN_PASSWORD"\n'
                      + '[[plugins]]\nsource = "example-gone"\n')
    assert cli.main(["settings", "import", str(f)]) in (0, None)
    said = "".join(capsys.readouterr())
    for part in ("no setting called famly", "no secret called pin", "example-gone isn't installed"):
        assert part in said


# --- Test connection: its own process ------------------------------------------------------------------------

HEAD = '''
import os, sys
from patchbay.limits import poll_client
from patchbay.plugin_settings import Address, Secret
class ExampleIpam:
    name, title, contract_version = "example-ipam", "Example IPAM", 4
    settings_fields = (Address("address", "Address"), Secret("token", "API token"))
    def collect(self, settings, conn): return ""
    def test_connection(self, settings):
        mine = settings.values_for(self.name)
'''


def run_test(client, url=URL):
    return save(client, "/settings/source/test", address=url, token=TOKEN, family="all")


@pytest.mark.parametrize("code, says", [
    ("raise ValueError('bad ' + mine['token'])", "not the way Example IPAM does"),
    ("raise RuntimeError('bad ' + mine['token'])", "The test failed (RuntimeError)."),
    ("print(mine['token']); sys.stderr.write(mine['token']); sys.exit(mine['token'])",
     "The test failed (SystemExit)."),
    ("from patchbay.source_check import _Wrong; raise _Wrong(mine['token'])", "The test failed"),
    ("os._exit(3)", "couldn't run the test"),
    ("print('[true, \"' + mine['token'] + '\"]'); return mine['token']", "Connected."),
])
def test_what_a_plugins_test_says_is_never_repeated(opened, client, really, caplog, code, says):
    really(HEAD + f"        {code}\n")
    r = run_test(client)
    assert r.status_code == 200 and says in r.json()["message"], r.text
    assert TOKEN not in r.text and TOKEN not in caplog.text


@pytest.mark.parametrize("status, says", [(401, "refused the credential (HTTP 401)"),
                                          (302, "doesn't follow"), (500, "HTTP 500"), (200, "not the way")])
def test_a_plugins_failed_test_explains_itself(opened, client, really, stub, status, says):
    really()
    stub.status, stub.body = status, {"echo": TOKEN}
    stub.headers = {"Location": f"{stub.url}/{TOKEN}"} if status == 302 else {}
    r = run_test(client, stub.url)
    assert says in r.json()["message"] and TOKEN not in r.text and len(stub.seen) == 1


def test_a_plugins_test_gets_only_its_own_values(opened, client, really, clean_env, tmp_path):
    out = tmp_path / "seen"
    really(HEAD + f"        open({str(out)!r}, 'w').write(repr((dict(os.environ), vars(settings), "
                  "dict(mine), sys.argv)))\n")
    clean_env.setenv("LIBRENMS_URL", "https://librenms.example.net")
    clean_env.setenv("LIBRENMS_TOKEN", OTHER)
    clean_env.setenv("SOME_OTHER_PASSWORD", OTHER)
    start(opened)
    clean_env.setenv("SMTP_PASSWORD", OTHER)
    assert run_test(client).json()["connected"]
    seen = out.read_text()
    assert OTHER not in seen and TOKEN in seen


def test_a_plugins_test_ends_in_time_and_size(opened, client, really, stub, monkeypatch):
    monkeypatch.setattr(source_check, "LIMIT_S", 2.0)
    really()
    port = serve_raw(DRIPS["body"])
    began = time.monotonic()
    r = run_test(client, f"http://127.0.0.1:{port}")
    assert "within 2 seconds" in r.json()["message"] and time.monotonic() - began < 6
    monkeypatch.setattr(source_check, "LIMIT_S", 10.0)
    stub.raw = b" " * (source_check.BODY_MAX + 1) + b"[]"
    assert run_test(client, stub.url).json()["message"] == source_check.TOO_MUCH


def test_a_plugin_without_a_test_has_no_button(opened, client, use):
    use(type("P", (ExampleIpam,), {"test_connection": None})())
    form = client.get("/settings/sources").text.split(f'<template data-kind="{NAME}"')[1]
    assert 'data-do="test"' not in form.split("</template>")[0]
    assert run_test(client).status_code == 400


# --- a secret in what a plugin writes ----------------------------------------------------------------------------

def test_a_server_that_echoes_the_secret_leaves_it_nowhere(opened, client, use, stub, tmp_path, capsys):
    use(ExampleIpam)
    secret = 'FAKE-ec"ho\\ canary'
    saved(client, address=stub.url, token=secret)
    stub.body = [{"cidr": "192.0.2.0/24", "sent": {"X": secret}, "why": f"got {secret}"}]
    assert "1 subnets" in poll(opened)
    with sqlite3.connect(opened) as c:
        (raw,) = c.execute("SELECT payload FROM raw_payloads WHERE source = ?", (NAME,)).fetchone()
    assert json.loads(raw)[0]["why"] == "got •••"
    for where, text in everything(opened, client, tmp_path, capsys).items():
        assert "FAKE-ec" not in text, where


@pytest.mark.parametrize("secret", ['FAKE-ec"ho\\ canary', "471100815", "gjqxz"])
def test_a_config_never_holds_the_secret(opened, client, use, secret, tmp_path, capsys):
    """Nothing names it here: only the declaration says that it's one (#643)."""
    def collect(self, settings, conn):
        t = settings.values_for(NAME)["token"]
        for n in range(2):
            pdb.save_config(conn, source=NAME, device="fw1", keep=0, message=f"by {t}", author=t, document={
                "n": n, "note": t, "x": [f"got {t} back", {"y": quote(t, safe="")}], t: 1, "mtu": 1500,
                "blob": json.dumps({"z": [t]}), "seen": int(t) if t.isdigit() else 0, "host": "r1",
                "basic": base64.b64encode(f"bob:{t}".encode()).decode()})
        return "saved"
    use(version(*F.values(), collect=collect))
    saved(client, token=secret)
    assert "saved" in poll(opened)
    with sqlite3.connect(opened) as c:
        rows = c.execute("SELECT text, message, author FROM config_revisions").fetchall()
    assert len(rows) == 2 and '"mtu": 1500' in rows[0][0] and '"host": "r1"' in rows[0][0]
    basic = base64.b64encode(f"bob:{secret}".encode()).decode()
    for form in (secret, quote(secret, safe=""), json.dumps(secret)[1:-1], basic):
        assert form not in repr(rows) and form not in "".join(sum(rows, ()))


def test_a_failed_poll_doesnt_quote_the_secret(opened, client, use, caplog):
    def collect(self, settings, conn):
        raise RuntimeError(f"bad header {settings.values_for(NAME)['token']!r}")
    use(version(*F.values(), collect=collect, poll_mode=lambda self, s: s.values_for(NAME)["token"]))
    saved(client)
    text = poll(opened)
    assert "[fail] example-ipam: " in text and "bad header" in text
    assert TOKEN not in text + caplog.text + client.get("/ops?tab=collect").text


def test_mcp_never_has_the_secret(opened, client, use, stub):
    from patchbay import mcp_server
    use(ExampleIpam)
    stub.body = SUBNETS
    saved(client, address=stub.url)
    poll(opened)
    said = repr(mcp_server.freshness())
    assert NAME in said and TOKEN not in said


def test_the_example_uses_only_the_documented_contract():
    docs = "".join(p.read_text() for p in (Path(__file__).parent.parent / "docs" / "dev").glob("plugin-*.md"))
    code = Path(sys.modules[ExampleIpam.__module__].__file__).read_text()
    imports = re.findall(r"^from (patchbay\S*) import (.*)$", code, re.M)
    assert dict(imports) == {"patchbay": "db", "patchbay.limits": "poll_client",
                             "patchbay.plugin_settings": "Address, Choice, Secret, Switch, Text"}
    for word in ("values_for(", "poll_client(", "settings_fields", "test_connection", "db.save_raw(",
                 "`Address`", "`Choice`", "`Secret`", "`Switch`", "`Text`", "secret_env"):
        assert word in docs, word


# --- every other place that hides credentials -------------------------------------------------------------------

PIN = 'FAKE-p"i/n\\ é-canary'       # each way to write it differs


def bundle(client, path, text):
    """The support bundle, with `text` in a source's note and in a poll line."""
    import patchbay.web as web
    with pdb.connect(path) as c:
        store.change(c, environment(), "test", lambda doc: {
            **doc, "capacities": [{"port": "sw1:1", "capacity": "1G", "note": text}]})
        pdb.set_state(c, "last_poll", json.dumps({"ts": time.time(), "lines": [
            f"[fail] librenms: {text}", f"[warn] {text}"]}))
        c.commit()
    client.app.dependency_overrides[web._backup_download_gate] = lambda: None
    try:
        r = client.get("/ops/support-bundle")
    finally:
        client.app.dependency_overrides.clear()
    assert r.status_code == 200
    return r.json()


SPELLED = [PIN, quote(PIN, safe=""), json.dumps(PIN)[1:-1], json.dumps(PIN, ensure_ascii=False)[1:-1],
           repr(PIN)[1:-1]]


@pytest.mark.parametrize("state", ["in use", "incomplete", "removed"])
@pytest.mark.parametrize("text", SPELLED)
def test_the_support_bundle_removes_a_plugins_secret(opened, client, use, text, state):
    """`pin` says nothing about what it is: only the declaration does."""
    fields = Address("address", "Address"), Secret("pin", "PIN")
    use(version(*fields))
    assert save(client, address=URL, pin=PIN).status_code == 200
    if state == "incomplete":
        use(version(*fields, Text("site", "Site")))
        assert NAME in load_settings().incomplete
    elif state == "removed":
        use()
    doc = bundle(client, opened, f"see {text} here")
    said = doc["poll_errors"] + [store.from_toml(doc["settings"])["capacities"][0]["note"]]
    assert len(said) == 3 and all("see [removed] here" in s for s in said), said
    assert "canary" not in json.dumps(doc)


def test_a_backup_has_the_plugins_secret_encrypted_only_and_a_restore_checks_its_key(
        opened, client, use, tmp_path, capsys):
    use(version(Address("address", "Address"), Secret("pin", "PIN")))
    assert save(client, address=URL, pin=PIN).status_code == 200
    out = tmp_path / "copy.db"
    assert cli.main(["backup", str(out)]) in (0, None)
    text = out.read_bytes().decode("latin-1") + "".join(capsys.readouterr())
    assert not [s for s in SPELLED if s in text] and "é-canary" not in text
    key = (Path(opened).parent / "patchbay.key").read_bytes().strip()
    with sqlite3.connect(out) as c:
        assert vault.readable(c, key) == (1, 1)
        assert vault.readable(c, vault.Fernet.generate_key()) == (0, 1)


def test_the_settings_object_never_prints_an_idle_secret(opened, client, use):
    use(ExampleIpam)
    saved(client)
    use()
    s = load_settings()
    assert s.idle_secrets == (TOKEN,) and TOKEN not in repr(s) and not s.plugins


# --- the review of #649 ---------------------------------------------------------------------------------------------

SECRET_TENANT = {**F, "tenant": Secret("tenant", "Tenant", required=False)}


@pytest.mark.parametrize("again", [False, True])
def test_a_text_in_the_history_alone_goes_when_it_becomes_a_secret(
        opened, client, use, tmp_path, capsys, again):
    """The entry is deleted, or replaced by one without the text, before the
    version that calls it a secret."""
    use(ExampleIpam)
    saved(client, tenant="FAKE-tenant-canary")
    client.post("/settings/source/delete", json={"source": NAME, "id": shown(client)[NAME]["id"]})
    if again:
        saved(client)
    use(version(*SECRET_TENANT.values()))
    cli._start_settings()
    for where, text in everything(opened, client, tmp_path, capsys).items():
        assert "FAKE-tenant-canary" not in text, where
    use()
    assert "FAKE-tenant-canary" not in settings_text(client) + repr(history(opened))


def test_a_text_in_the_first_starts_history_goes_too(path, client, use, tmp_path, capsys):
    use(ExampleIpam)
    settings_toml(path, FILE.replace("archived", 'tenant = "FAKE-tenant-canary"\narchived'))
    cli._start_settings()
    (Path(path).parent / "settings.toml").unlink()
    with sqlite3.connect(path) as c:        # only the "*" line is left
        c.execute("DELETE FROM settings WHERE setting = 'plugins'")
    use(version(*SECRET_TENANT.values()))
    cli._start_settings()
    assert "FAKE-tenant-canary" not in Path(path).read_bytes().decode("latin-1")


def test_the_database_file_is_rewritten_after_a_text_became_a_secret(opened, client, use):
    """A page that an earlier edit freed can still have the text."""
    use(ExampleIpam)
    saved(client, tenant="FAKE-tenant-canary")
    use(version(*SECRET_TENANT.values()))
    start(opened)
    with pdb.connect(opened) as c:
        assert pdb.get_state(c, vault.CLEANUP) == "1"
    cli._start_settings()
    with pdb.connect(opened) as c:
        assert pdb.get_state(c, vault.CLEANUP) is None


ODD = "FAKE ec+ho/x~(é)&{b}"


@pytest.mark.parametrize("ask", [
    lambda c, s: c.get(f"{URL}/a", params={"t": s}),
    lambda c, s: c.get(f"{URL}/a/{s}/b"),
    lambda c, s: c.get(f"{URL}/a?t={s}"),
    lambda c, s: c.get(f"{URL}/a/{quote(s)}"),
    lambda c, s: c.get(f"{URL}/a/{quote(s, safe='')}"),
], ids=["params", "path", "query", "quoted", "all quoted"])
@pytest.mark.parametrize("secret", ["FAKE ec+ho/x", ODD, "FAKE?ec#ho", "FAKE/../x y"])
def test_every_way_that_httpx_spells_a_secret_is_masked(opened, client, use, ask, secret):
    def collect(self, settings, conn):
        with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(401))) as c:
            ask(c, settings.values_for(NAME)["token"]).raise_for_status()
    use(version(*F.values(), collect=collect))
    saved(client, token=secret)
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(401))) as c:
        with pytest.raises(httpx.HTTPStatusError) as e:
            ask(c, secret).raise_for_status()
    line = next(x for x in poll(opened).splitlines() if "[fail]" in x)
    assert "401 Unauthorized" in line and "•••" in line
    assert "FAKE" not in line and "ho" not in line.split("url '")[1].split("'")[0], line
    said = json.dumps(bundle(client, opened, str(e.value).splitlines()[0]))
    assert "401 Unauthorized" in said and "[removed]" in said and "FAKE" not in said


QUOTED = "FAKE%41 50%+é\"q\\z'"


@pytest.mark.parametrize("echo", [
    lambda s: repr(json.dumps({"why": s}).encode()),
    lambda s: repr(json.dumps({"why": s}, ensure_ascii=False).encode()),
    lambda s: repr(json.dumps({"why": s})),
    lambda s: json.dumps({"why": json.dumps({"sent": s})}),
    lambda s: repr(json.dumps({"why": s}).replace("/", "\\/").encode()),
    lambda s: repr(repr({"why": s})),
    lambda s: json.dumps(repr(f"it's \"{s}")),
    lambda s: repr(f'say "{s}'.encode()),
    lambda s: repr(f'say "{s}'),
], ids=["bytes of JSON", "bytes of UTF-8 JSON", "str of JSON", "JSON in JSON", "bytes of PHP's JSON",
        "repr of repr", "JSON of repr", "bytes", "str"])
@pytest.mark.parametrize("secret", [QUOTED, "FAKE'o/x", 'FAKE"o\\x', "FAKEéx"])
def test_a_secret_that_is_quoted_twice_is_masked(opened, client, use, echo, secret):
    def collect(self, settings, conn):
        raise ValueError(f"got {echo(settings.values_for(NAME)['token'])}")
    use(version(*F.values(), collect=collect))
    saved(client, token=secret)
    line = next(x for x in poll(opened).splitlines() if "[fail]" in x)
    assert "•••" in line and "FAKE" not in line
    assert not re.search(r"•••[^\"'\\}]", line), line      # nor is a part of it left
    said = json.dumps(bundle(client, opened, f"got {echo(secret)}"))
    assert "[removed]" in said and "FAKE" not in said


@pytest.mark.parametrize("user", ["", "a", "root@pam", "svc:x"])
@pytest.mark.parametrize("secret", ["FAKE-basic-canary", "s3cr~t?>é"])
def test_a_basic_header_is_masked_whatever_the_user_name(opened, client, use, user, secret):
    use(ExampleIpam)
    saved(client, token=secret)
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        header = encode(f"{user}:{secret}".encode()).decode()
        said = sources.hide(f"sent 'Basic {header}' to it", load_settings(), NAME)
        assert said == "sent 'Basic •••' to it"
    header = httpx.BasicAuth(user, secret)._auth_header
    assert header.split()[1] not in json.dumps(bundle(client, opened, header))


def test_covering_a_text_is_linear(assert_linear):
    assert_linear(lambda t: sources.cover(t, ["FAKE-basic-canary"], "•", 3),
                  lambda k: "QUFB" * k, 200_000)
    core = base64.b64encode(b"FAKE-basic-canary!").decode()
    assert_linear(lambda t: sources.cover(t, ["FAKE-basic-canary"], "•", 3),
                  lambda k: core * k, 10_000)


@pytest.mark.parametrize("error", [RuntimeError, SystemExit])
@pytest.mark.parametrize("attr", ["settings_fields", "configured", "title", "kind", "name", "poll_mode",
                                  "test_connection", "contract_version", "collect"])
def test_an_attribute_that_raises_after_the_load_stops_nothing(
        opened, client, use, stub, attr, error):
    armed = []
    has = {"configured": lambda s: True, "poll_mode": lambda s: "fast",
           "collect": lambda s, c: "fine"}
    plain = version(*F.values(), **{k: staticmethod(v) for k, v in has.items()})
    value = getattr(plain, attr)

    def read(self):
        if armed:
            raise error("FAKE-attr-canary")
        return value
    use(type("Moody", (type(plain),), {attr: property(read)})())
    saved(client, address=stub.url)
    armed.append(1)
    text = poll(opened)
    if attr not in ("configured", "collect"):
        assert f"[ok]   {NAME}: fine" in text
    for url in ("/", "/ops?tab=collect", "/settings/sources", "/api/freshness"):
        r = client.get(url)
        assert r.status_code == 200 and (attr == "collect" or "FAKE-attr-canary" not in r.text)
    assert "Example IPAM" in shown(client)[NAME]["row"]
    assert save(client, _note="n").status_code == 200
    assert attr == "collect" or "FAKE-attr-canary" not in text


def test_a_name_that_changes_after_the_check_takes_no_sources_place(use):
    names = iter([NAME, NAME])      # the entry point asks too
    use(type("P", (ExampleIpam,), {"name": property(lambda s: next(names, "librenms"))})())
    assert type(collectors.all_collectors()["librenms"]).__module__.startswith("patchbay.")
    assert NAME in collectors.all_collectors()


SECOND = '''
from patchbay.collectors import register
class Second(ExampleIpam):
    name, title = "example-second", "Example Second"
    def test_connection(self, settings):
        if settings.values_for("example-second")["token"] != "right": raise ValueError
{how}
'''


@pytest.mark.parametrize("how", ["register(Second())", "register(Second())\nraise_later = 1 / 0"])
def test_a_second_collector_of_a_module_can_be_tested(opened, client, really, how, monkeypatch):
    code = HEAD + "        pass\n" + SECOND.format(how=how)
    if "raise_later" in how:
        with pytest.raises(AssertionError):     # its entry point didn't load, the second did
            really(code)
    else:
        really(code)
    start(opened)
    for token, connected in (("right", True), ("wrong", False)):
        r = save(client, "/settings/source/test", "example-second", address=URL, token=token)
        assert r.status_code == 200 and r.json()["connected"] is connected, r.text
        assert "Example Second" in r.json()["message"]


def test_a_second_collectors_failed_poll_shows_on_its_row(opened, client, really):
    really(HEAD + "        pass\n" + SECOND.format(how="register(Second())")
           + "Second.collect = lambda self, settings, conn: 1 / 0\n")
    start(opened)
    assert save(client, "/settings/source", "example-second", address=URL, token="x").status_code == 200
    assert "[fail] example-second" in poll(opened)
    client.post("/ops/poll")
    assert ">failed<" in shown(client)["example-second"]["row"]


def build_in(monkeypatch, like="pfsense"):
    """A later release has a built-in source with the example's name."""
    monkeypatch.setitem(sources.SOURCES, NAME, dataclasses.replace(
        sources.SOURCES[like], title="Example IPAM"))
    for table in (source_view.PARTS, source_view.EXAMPLES, source_view.HINTS):
        monkeypatch.setitem(table, NAME, table[like])


def test_a_plugins_entry_is_readable_once_patchbay_builds_it_in(
        opened, client, use, monkeypatch, clean_env, tmp_path, capsys):
    use(ExampleIpam)
    saved(client, tenant="red")
    saved_entry = entry(opened)
    use()
    build_in(monkeypatch)
    # readable, and the plugin's credential doesn't make the database the owner
    # of the built-in sources
    assert stored(opened).doc == {"plugins": [saved_entry]}
    assert load_settings().declarations_readable
    clean_env.setenv("LIBRENMS_URL", "https://librenms.example.net")
    clean_env.setenv("LIBRENMS_TOKEN", "t")
    clean_env.delenv(sources.OVERRIDE)
    assert list(collectors.available(load_settings())) == ["librenms"]
    clean_env.setenv(sources.OVERRIDE, "on")
    cli._start_settings()
    assert credential(opened) == {"token": TOKEN}
    for where, text in everything(opened, client, tmp_path, capsys).items():
        assert TOKEN not in text, where
    page = client.get("/settings/sources").text
    row = re.search(rf'<tr class="row" id="row-{NAME}".*?</tr>', page, re.S)[0]
    assert "tenant: red" in row
    assert "settings not in use patchbay has this source built in now" in words(row)
    # the type's menu says what to do about it (#750)
    assert (f'<option value="{NAME}" data-note="This version of patchbay supports one Example IPAM. '
            'Delete the settings that are saved for it, and then add it.">') in page
    # the plugin's row goes first, and then the built-in source can be added
    assert save(client, address="fw1.example.net", key="k").status_code in (400, 409)
    rid = re.search(r'data-id="([^"]*)"', row)[1]
    assert client.post("/settings/source/delete", json={"source": NAME, "id": rid}).status_code == 200
    assert NAME not in stored(opened).credentials
    r = post(client, NAME, address="fw1.example.net", key="k")
    assert r.status_code == 200 and "plugins" not in stored(opened).doc


def test_a_built_in_source_from_a_file_takes_the_plugins_place(
        opened, client, use, monkeypatch, clean_env, capsys):
    use(ExampleIpam)
    saved(client)
    start(opened)
    post(client, "pfsense", address="fw2.example.net", key="k")
    use()
    build_in(monkeypatch)
    f = settings_toml(opened, f'[[sources]]\nsource = "{NAME}"\naddress = "fw1.example.net"\n')
    assert cli.main(["settings", "import", str(f)]) == 1    # the plugin's secret isn't its credential
    assert entry(opened)
    clean_env.setenv("PFSENSE_HOST", "fw1.example.net")
    clean_env.setenv("PFSENSE_API_KEY", "new")
    assert cli.main(["settings", "import", str(f)]) in (0, None), capsys.readouterr().err
    s = stored(opened)
    assert "plugins" not in s.doc and [e["source"] for e in s.doc["sources"]] == [NAME]


def test_the_env_files_source_takes_the_plugins_place(opened, client, use, monkeypatch, clean_env):
    use(ExampleIpam)
    saved(client)
    use()
    build_in(monkeypatch)
    clean_env.setenv("PFSENSE_HOST", "fw1.example.net")
    clean_env.setenv("PFSENSE_API_KEY", "new")
    start(opened)
    s = stored(opened)
    assert "plugins" not in s.doc and NAME in [e["source"] for e in s.doc["sources"]]
    e = next(e for e in s.doc["sources"] if e["source"] == NAME)
    assert vault.Vault(environment()).open(sources.target(e), s.credentials[NAME][0]) == {
        "key": "new"}
    with sqlite3.connect(opened) as c:
        assert "ipam.example.net" in str([h for h in store.history(c, 50) if h["setting"] == "plugins"])


def test_a_source_without_a_login_doesnt_inherit_the_plugins_credential(
        opened, client, use, monkeypatch, clean_env):
    use(ExampleIpam)
    saved(client)
    assert NAME in stored(opened).credentials
    use()
    build_in(monkeypatch, "oxidized")
    clean_env.setenv("OXIDIZED_URL", "http://ox.example.net")
    start(opened)
    s = stored(opened)
    assert NAME in [e["source"] for e in s.doc["sources"]] and NAME not in s.credentials


def test_a_short_secret_leaves_a_raw_payload_as_json(opened, client, use, stub):
    use(ExampleIpam)
    saved(client, address=stub.url, token="1234")
    stub.body = [{"cidr": "192.0.2.0/24", "id": 91234, "pin": 1234, "rate": 0.51234,
                  "on": True, "none": None, "text": "pin 1234.", "1234": "x"}]
    poll(opened)
    with sqlite3.connect(opened) as c:
        (raw,) = c.execute("SELECT payload FROM raw_payloads WHERE source = ?", (NAME,)).fetchone()
    assert json.loads(raw) == [{"cidr": "192.0.2.0/24", "id": 91234, "pin": "•••", "rate": 0.51234,
                                "on": True, "none": None, "text": "pin •••.", "•••": "x"}]


def test_a_poll_modes_label_never_has_the_secret(opened, client, use):
    def say(self, settings):
        return f"with {settings.values_for(NAME)['token']}"
    use(version(*F.values(), poll_mode=say, collect=lambda self, s, c: "fine"))
    saved(client)
    assert collectors.poll_mode(collectors.all_collectors()[NAME], load_settings()) == "with •••"
    poll(opened)
    with sqlite3.connect(opened) as c:
        assert "with \\u2022" in "\n".join(c.iterdump()) or "with •" in "\n".join(c.iterdump())
    assert TOKEN not in Path(opened).read_bytes().decode("latin-1")


def test_only_change_sources_may_change_a_plugin(opened, client, use):
    use(ExampleIpam)
    saved(client, tenant="red")
    was = entry(opened)
    for new in ([], [{**was, "note": "x"}], [{**was, "settings": {}}]):
        with pdb.connect(opened) as c, pytest.raises((store.SourcesLocked, store.NeedsCredential)):
            store.change(c, environment(), "x", lambda doc: {**doc, "plugins": new})
        assert entry(opened) == was
    # nor do the routes for a table's entries
    for url in ("/settings/entry", "/settings/entry/delete", "/settings/value"):
        r = client.post(url, json={"setting": "plugins", "id": "", "inputs": {"source": NAME}})
        assert r.status_code >= 400 and entry(opened) == was


def test_the_settings_file_view_offers_no_plugin_while_sources_are_locked(path, client, use, clean_env):
    use(ExampleIpam)
    start(path)
    settings_toml(path, "config_keep = 5\n" + FILE)
    clean_env.setenv(sources.OVERRIDE, "on")
    open_page = client.get("/settings/file").text
    picks = re.findall(r'class="import" value="([^"]*)"', open_page)
    assert len(picks) == 2 and URL in open_page
    clean_env.delenv(sources.OVERRIDE)
    page = client.get("/settings/file").text
    assert len(re.findall(r'class="import" value="([^"]*)"', page)) == 1 and URL not in page
    assert "can't import them here while" in page
    r = client.post("/settings/import", json={"picks": [html.unescape(p) for p in picks]})
    assert r.status_code >= 400 and entry(path) is None


# --- while the built-in sources are held in the env file -----------------------------------

@pytest.fixture()
def held(opened, clean_env):
    """This service lacks a source that patchbay polled, so none can move."""
    clean_env.setenv("LIBRENMS_URL", "https://librenms.example.net")
    clean_env.setenv("LIBRENMS_TOKEN", "FAKE-librenms")
    with pdb.connect(opened) as c:
        pdb.init(c)
        pdb.save_configured_sources(c, ["librenms", "unifi"])
    start(opened)
    assert "sources" not in stored(opened).doc
    return opened


def forms(page):
    return re.findall(r'<template data-kind="([^"]+)"', page)


def test_a_plugin_can_be_set_up_while_the_sources_are_held(held, client, use, stub):
    use(ExampleIpam)
    before = load_settings()

    def same():
        now, doc = load_settings(), stored(held)
        assert (now.librenms_url, now.librenms_token, now.unifi_url) == (
            before.librenms_url, before.librenms_token, before.unifi_url)
        assert "sources" not in doc.doc and set(doc.credentials) <= {NAME}
        with pdb.connect(held) as c:
            assert pdb.get_state(c, store.SOURCES_MOVED) is None
            assert not [h for h in store.history(c, 50) if h["setting"] == "sources"]
        page = client.get("/settings/sources").text
        assert "still in your env file" in page and "Go on without UniFi" in page
        row = page.split('id="row-librenms"')[1].split("</tr>")[0]
        assert "data-inputs" not in row and "<button" not in row
        assert forms(page) == [NAME] and "You can still set up a plugin" in page
        return page

    page = same()
    assert 'data-do="add"' in page and re.findall(r'<option value="([a-z-]+)">[^<]*</option>',
        page.split("data-kinds")[1].split("</select>")[0]) == [NAME]
    r = save(client, "/settings/source/test", address=stub.url, token=TOKEN, family="all")
    assert r.status_code == 200, r.text
    same()
    saved(client, address=stub.url)
    page = same()
    row = page.split(f'id="row-{NAME}"')[1].split("</tr>")[0]
    assert "data-inputs" in row and 'data-do="edit"' in row and 'data-do="delete"' in row
    assert 'data-do="add"' in page and f"{ExampleIpam.title} (already set up)</option>" in page
    saved(client, address=stub.url, tenant="red")
    assert same() and values()["tenant"] == "red"
    # the built-in ones stay refused, whatever the page shows
    for name, secret in (("librenms", "token"), ("pfsense", "key")):
        r = client.post("/settings/source", json={"source": name, "id": None, "inputs": {
            "address": "https://fw1.example.net", secret: "k"}})
        assert r.status_code == 403, r.text
        same()
    r = client.post("/settings/source/delete", json={
        "source": NAME, "id": shown(client)[NAME]["id"]})
    assert r.status_code == 200 and same() and entry(held) is None
    assert not stored(held).credentials


def test_a_plugin_that_is_gone_can_be_deleted_while_the_sources_are_held(held, client, use):
    use(ExampleIpam)
    saved(client)
    use()
    page = client.get("/settings/sources").text
    row = page.split(f'id="row-{NAME}"')[1].split("</tr>")[0]
    assert 'data-do="delete"' in row and 'data-do="edit"' not in row and not forms(page)
    r = client.post("/settings/source/delete", json={
        "source": NAME, "id": re.search(r'data-id="([^"]*)"', row)[1]})
    assert r.status_code == 200 and entry(held) is None and "sources" not in stored(held).doc


def test_held_sources_without_a_plugin_show_no_form(held, client, use, clean_env):
    use()
    page = client.get("/settings/sources").text
    assert "still in your env file" in page and not forms(page)
    assert 'data-do="add"' not in page and "set up a plugin" not in page
    # and without sign-in or the override, a plugin has none either
    use(ExampleIpam)
    clean_env.delenv(sources.OVERRIDE)
    page = client.get("/settings/sources").text
    assert not forms(page) and 'data-do="add"' not in page


def test_everyone_may_edit_a_plugin_so_the_page_says_so(held, client, use):
    use(ExampleIpam)
    assert "Anyone who can open patchbay can change these" in client.get("/settings/sources").text


# --- a key file that is missing: no save may replace it unasked --------------------------

def lose_key(path):
    """The key file goes. Returns what puts it back."""
    f = Path(path).parent / "patchbay.key"
    was = f.read_bytes()
    f.unlink()
    return lambda: f.write_bytes(was)


def has_key(path):
    return (Path(path).parent / "patchbay.key").exists()


def add_webhook(client, name="kuma", to=""):
    return client.post(f"/alerts/transports{to}", follow_redirects=False, data={
        "name": name, "kind": "kuma", "url": "https://kuma.example.net/push/canary"})


def refused_for_the_key(path, r):
    assert r.status_code == 409 and "Put it back" in html.unescape(r.text), r.text
    assert "patchbay.key is missing" in r.text and not has_key(path)


@pytest.mark.parametrize("sealed", ["plugin", "webhook"])
def test_a_held_source_and_a_missing_key(held, client, use, stub, sealed):
    """The new key would take the built-in sources with it at the next poll,
    and then the old key file, back in its place, could read none of them."""
    use(ExampleIpam)
    if sealed == "plugin":
        saved(client, address=stub.url)
    else:
        assert add_webhook(client).status_code == 303
    before = stored(held)
    back = lose_key(held)
    page = client.get("/settings/sources").text
    assert "Go on without UniFi" in page and "You can still set up a plugin" not in page
    assert "patchbay.key is missing" in page and "Fix that first" in page
    assert not forms(page) and "data-inputs" not in page and 'data-do="edit"' not in page
    assert 'data-do="add"' not in page
    # someone whose key is gone for good can still delete what it encrypted
    assert ('data-do="delete"' in page) == (sealed == "plugin")
    rid = re.search(rf'id="row-{NAME}".*?data-id="([^"]*)"', page, re.S)
    for more in ({}, {"note": "n"}):        # the page offers neither, so ask the server directly
        refused_for_the_key(held, client.post("/settings/source", json={
            "source": NAME, "id": rid and rid[1], "inputs": {
                "own.address": stub.url, "own.token": "FAKE-new", "own.family": "all",
                "own.archived": "off", "verify": "", **more}}))
    assert stored(held).credentials == before.credentials and stored(held).doc == before.doc
    start(held)
    assert "sources" not in stored(held).doc and not has_key(held)
    back()
    assert load_settings().librenms_token == "FAKE-librenms" and not load_settings().unusable
    assert forms(client.get("/settings/sources").text) == [NAME]
    saved(client, address=stub.url)


def test_deleting_what_a_lost_key_encrypted_ends_the_wait(held, client, use, clean_env):
    use(ExampleIpam)
    saved(client)
    lose_key(held)
    clean_env.setenv("UNIFI_URL", "https://unifi.example.net")
    clean_env.setenv("UNIFI_USER", "u")
    clean_env.setenv("UNIFI_PASS", "p")
    row = client.get("/settings/sources").text.split(f'id="row-{NAME}"')[1].split("</tr>")[0]
    r = client.post("/settings/source/delete", json={
        "source": NAME, "id": re.search(r'data-id="([^"]*)"', row)[1]})
    assert r.status_code == 200 and entry(held) is None
    start(held)
    assert {e["source"] for e in stored(held).doc["sources"]} == {"librenms", "unifi"}
    assert load_settings().librenms_token == "FAKE-librenms" and has_key(held)


def test_a_new_install_has_no_key_to_miss(held, client, use):
    """Nothing is encrypted, so the first credential makes the key."""
    use(ExampleIpam)
    if has_key(held):
        lose_key(held)
    assert forms(client.get("/settings/sources").text) == [NAME]
    saved(client)
    assert has_key(held) and credential(held)["token"] == TOKEN
    assert "sources" not in stored(held).doc


def test_a_new_secret_doesnt_replace_a_missing_key(opened, client, use):
    """Once the database has the sources: only entering again what the page
    says can't be read replaces the key."""
    use(ExampleIpam)
    assert post(client, "pfsense", address="fw1.example.net", key="k").status_code == 200
    saved(client)
    back = lose_key(opened)
    refused_for_the_key(opened, post(client, "unifi", address="https://unifi.example.net",
                                     user="u", password="p"))
    refused_for_the_key(opened, add_webhook(client))
    assert [e["source"] for e in stored(opened).doc["sources"]] == ["pfsense"]
    back()
    assert values()["token"] == TOKEN
    assert add_webhook(client).status_code == 303
    lose_key(opened)
    assert "enter the URL again" in client.get("/alerts?tab=transports").text
    with sqlite3.connect(opened) as c:
        (tid,) = c.execute("SELECT id FROM alert_transports").fetchone()
    assert add_webhook(client, to=f"/{tid}").status_code == 303 and has_key(opened)
    lose_key(opened)
    assert "enter it again" in client.get("/settings/sources").text
    saved(client)
    assert has_key(opened) and values()["token"] == TOKEN


def test_a_webhook_entered_again_doesnt_take_the_held_sources_along(held, client, use):
    use()
    assert add_webhook(client).status_code == 303
    with sqlite3.connect(held) as c:
        (tid,) = c.execute("SELECT id FROM alert_transports").fetchone()
    lose_key(held)
    refused_for_the_key(held, add_webhook(client, to=f"/{tid}"))


def test_an_import_replaces_a_missing_key_only_when_told(opened, client, use, clean_env, capsys):
    """A job can repeat it while the key file isn't mounted."""
    use(ExampleIpam)
    settings_toml(opened, FILE)
    clean_env.setenv("MY_IPAM_PASSWORD", TOKEN)
    start(opened)
    assert cli.main(["settings", "import"]) == 0
    was = stored(opened).credentials
    assert was
    back = lose_key(opened)
    for more in ([], ["--dry-run"]):
        capsys.readouterr()
        assert cli.main(["settings", "import", *more]) == 1
        err = capsys.readouterr().err
        assert "patchbay.key is missing" in err and "--new-key" in err and TOKEN not in err
        assert not has_key(opened) and stored(opened).credentials == was
    back()
    assert cli.main(["settings", "import"]) == 0 and stored(opened).credentials == was
    lose_key(opened)
    assert cli.main(["settings", "import", "--dry-run", "--new-key"]) == 0 and not has_key(opened)
    assert cli.main(["settings", "import", "--new-key"]) == 0
    assert has_key(opened) and values()["token"] == TOKEN


def test_the_plugin_form_waits_while_the_sources_are_about_to_move(held, client, use, clean_env):
    """Any save would move them."""
    use(ExampleIpam)
    saved(client)
    for var, v in (("URL", "https://unifi.example.net"), ("USER", "u"), ("PASS", "p")):
        clean_env.setenv(f"UNIFI_{var}", v)
    page = client.get("/settings/sources").text
    assert "They move with the next poll" in page and "sources" not in stored(held).doc
    assert not forms(page) and 'data-do="add"' not in page and "data-inputs" not in page
    assert 'data-do="edit"' not in page and 'data-do="delete"' not in page
    assert "You can still set up a plugin" not in page


def test_a_plugin_alone_can_be_entered_again_after_the_key_is_lost(opened, client, use):
    """No built-in source is waiting to move, so nothing goes with a new key."""
    use(ExampleIpam)
    saved(client)
    lose_key(opened)
    assert forms(client.get("/settings/sources").text) == [NAME]
    refused_for_the_key(opened, add_webhook(client))
    saved(client)
    assert has_key(opened) and values()["token"] == TOKEN


@pytest.mark.parametrize("how", ["damaged", "another", "good"])
def test_new_key_never_touches_a_key_file_that_exists(opened, client, use, capsys, tmp_path, how):
    use(ExampleIpam)
    saved(client)
    key = Path(opened).parent / "patchbay.key"
    if how != "good":
        key.write_bytes(b"" if how == "damaged" else vault.Fernet.generate_key())
    was, f = key.read_bytes(), str(tmp_path / "now.toml")
    assert cli.main(["settings", "export", f]) == 0
    for more in ([], ["--dry-run"]):
        capsys.readouterr()
        assert cli.main(["settings", "import", "--new-key", *more, f]) == 0
        err = capsys.readouterr().err
        assert "exists, so --new-key does nothing" in err and "made a new key" not in err
        assert key.read_bytes() == was


def test_new_key_works_when_the_import_saves_no_secret(held, client, use, tmp_path, capsys):
    """Only a webhook needs the lost key."""
    use()
    assert add_webhook(client).status_code == 303
    lose_key(held)
    f = tmp_path / "now.toml"
    f.write_text("config_keep = 4\n")
    assert cli.main(["settings", "import", "--new-key", str(f)]) == 0
    assert has_key(held) and stored(held).doc["config_keep"] == 4
    assert "made a new key file" in capsys.readouterr().err


def test_a_file_with_a_mistake_makes_no_new_key(opened, client, use, tmp_path):
    use(ExampleIpam)
    saved(client)
    lose_key(opened)
    f = tmp_path / "now.toml"
    f.write_text("config_keep = 'many'\n")
    assert cli.main(["settings", "import", "--new-key", str(f)]) == 1 and not has_key(opened)


def test_the_first_start_doesnt_replace_a_missing_key(path, client, use, clean_env):
    """A webhook from before the settings file came still needs it."""
    use(ExampleIpam)
    with pdb.connect(path) as c:
        pdb.init(c)
    assert add_webhook(client).status_code == 303
    with sqlite3.connect(path) as c:        # as in a database that has no settings yet
        c.execute("DELETE FROM app_state WHERE key LIKE 'settings%'")
    settings_toml(path, FILE)
    clean_env.setenv("MY_IPAM_PASSWORD", TOKEN)
    assert not stored(path).seeded
    back = lose_key(path)
    start(path)
    assert not has_key(path) and not stored(path).seeded and not stored(path).credentials
    assert values()["token"] == TOKEN       # polled meanwhile, straight from the environment
    back()
    start(path)
    assert stored(path).seeded and credential(path)["token"] == TOKEN
