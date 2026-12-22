"""Data sources in the database (ADR-0005, build step 3): who owns them and who
may change them, the key file, rule 5 (a saved credential never goes to a new
address), **Test connection**, import and export, and that a saved credential
is never shown anywhere. Every credential here is fake, and every server is
this test's own."""

import contextlib
import html
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.conftest import RAW_STOPS
from patchbay import cli, settings_store as store, source_check, sources, vault
from patchbay import db as pdb
from patchbay.collectors import available
from patchbay.config import environment, load_settings
from tests.test_settings import (client, history, path, raises, rows, settings_text,  # noqa: F401
                                 settings_toml, start, stored)

TOKEN = "FAKE-tok3n-canary"
OTHER = "FAKE-0ther-canary"
ENV = {
    "LIBRENMS_URL": "https://librenms.example.net", "LIBRENMS_TOKEN": TOKEN,
    "OXIDIZED_URL": f"http://ox:{TOKEN}@oxidized.example.net:8888",
    "IPAM_URL": "https://ipam.example.net/api", "IPAM_APP_ID": "app", "IPAM_TOKEN": TOKEN,
    "UNIFI_URL": "https://unifi.example.net:8443", "UNIFI_USER": "viewer", "UNIFI_PASS": TOKEN,
    "OMADA_URL": "https://omada.example.net", "OMADA_CLIENT_ID": "client-id",
    "OMADA_CLIENT_SECRET": TOKEN,
    "OPNSENSE_HOST": "fw1.example.net", "OPNSENSE_API_KEY": f"key-{TOKEN}",
    "OPNSENSE_API_SECRET": TOKEN, "PFSENSE_HOST": "fw2.example.net", "PFSENSE_API_KEY": TOKEN,
    "VSPHERE_HOST": "vcenter.example.net", "VSPHERE_USER": "viewer", "VSPHERE_PASS": TOKEN,
}
LIBRENMS = {k: ENV[k] for k in ("LIBRENMS_URL", "LIBRENMS_TOKEN")}


def env(clean_env, values):
    for k, v in values.items():
        clean_env.setenv(k, v)


@pytest.fixture()
def opened(clean_env, path):
    """Anyone may edit sources: the override is on."""
    clean_env.setenv(sources.OVERRIDE, "on")
    return path


def key_path(path):
    return Path(path).parent / "patchbay.key"


def shown(client):
    """The sources as the page draws them, by name."""
    part = client.get("/settings/sources").text.split('<section class="set" id="sources"')[1]
    return {m[1]: {"id": m[2], "inputs": json.loads(m[3]), "row": m[4]} for m in re.finditer(
        r'<tr class="row" id="row-[^"]*" data-kind="([^"]*)" data-id="([^"]*)".*?'
        r"data-inputs='([^']*)'>(.*?)</tr>", part.split("</section>")[0], re.S)}


def post(client, name, url="/settings/source", /, **inputs):
    """Save a source as the page does: every input, some of them retyped."""
    now = shown(client).get(name, {"id": None, "inputs": {"verify": ""}})
    return client.post(url, json={"source": name, "id": now["id"],
                                  "inputs": {**now["inputs"], **inputs}})


def test_connection(client, name, /, **inputs):
    return post(client, name, "/settings/source/test", **inputs)


test_connection.__test__ = False


def credential(path, name):
    s = stored(path)
    entry = next(e for e in s.doc["sources"] if e["source"] == name)
    return vault.Vault(environment()).open(sources.target(entry), s.credentials[name][0])


# --- who owns the sources (rule 4) --------------------------------------------------

def test_without_sign_in_the_env_file_keeps_the_sources(path, client, clean_env, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("".join(f"{k}={v}\n" for k, v in LIBRENMS.items()))
    clean_env.setenv("PATCHBAY_ENV", str(env_file))
    cli._start_settings()
    assert "sources" not in stored(path).doc and not stored(path).credentials
    assert load_settings().librenms_token == TOKEN
    # an edit of the file counts from the next poll, in the web process too
    env_file.write_text("LIBRENMS_URL=https://new.example.net\nLIBRENMS_TOKEN=t2\n")
    assert load_settings().librenms_url == "https://new.example.net"
    body = client.get("/settings/sources").text
    assert "https://new.example.net" in body and "Read-only while sign-in is off" in body
    assert "data-inputs" not in body.split('id="sources"')[1].split("</section>")[0]
    for url in ("/settings/source", "/settings/source/delete", "/settings/source/test"):
        for body in ({"source": "librenms", "id": "", "inputs": {"address": "https://x.example.net",
                                                                  "token": "t"}}, {}, []):
            assert client.post(url, json=body).status_code == 403
    assert "sources" not in stored(path).doc


@pytest.mark.parametrize("gate", [{"PATCHBAY_AUTH": "password", "PATCHBAY_PASSWORD": "pw"},
                                  {"PATCHBAY_AUTH": "oidc"}, {sources.OVERRIDE: "on"}])
def test_the_database_takes_the_sources_over_once_and_keeps_them(path, clean_env, capsys, gate):
    env(clean_env, ENV)
    start(path)                         # sign-in is off: nothing moves
    before = load_settings()
    env(clean_env, gate)
    start(path)
    assert load_settings().source_verify == before.source_verify
    assert all(vars(load_settings())[f] == vars(before)[f] for f in sources.FIELDS)
    assert len(stored(path).doc["sources"]) == 8 == len(stored(path).credentials)
    assert {h["who"] for h in history(path)} == {"env file"}
    # from now on the env file's lines do nothing, whatever the gate says
    for later in (gate, {k: "" for k in gate}):
        env(clean_env, {**later, "LIBRENMS_URL": "https://evil.example.net", "UNIFI_URL": ""})
        start(path)
        assert load_settings().librenms_url == ENV["LIBRENMS_URL"]
        assert load_settings().unifi_url == ENV["UNIFI_URL"]
    cli._start_settings()
    err = capsys.readouterr().err
    assert "LIBRENMS_TOKEN" in err and "settings import" in err and TOKEN not in err


def test_turning_the_gate_off_again_makes_the_sources_read_only(opened, client, clean_env):
    env(clean_env, LIBRENMS)
    start(opened)
    row = shown(client)["librenms"]
    clean_env.delenv(sources.OVERRIDE)
    body = client.get("/settings/sources").text
    assert "still polls these sources from its database" in body
    assert 'data-do="test"' not in body and "Add a source" not in body
    for url in ("/settings/source", "/settings/source/delete", "/settings/source/test"):
        assert client.post(url, json={"source": "librenms", **row}).status_code == 403
    assert list(available(load_settings())) == ["librenms"]
    # nor does the settings file get around it
    settings_toml(opened, "config_keep = 5\nsources = []\n")
    page = client.get("/settings/file").text
    picks = re.findall(r'class="import" value="([^"]*)"', page)
    assert "can't import them here while" in page and len(picks) == 1
    assert client.post("/settings/import", json={"picks": picks}).json()["imported"] == 1
    doc = stored(opened).doc
    for c in store.diff(doc, {**doc, "sources": []}):       # picked by hand all the same
        assert client.post("/settings/import", json={"picks": [c.id]}).status_code == 403
    assert stored(opened).credentials


def test_the_page_says_when_everyone_may_edit(opened, client, clean_env):
    start(opened)
    assert "Anyone who can open patchbay can change these" in client.get("/settings/sources").text
    assert "anyone who can open patchbay" in client.get("/ops?tab=env").text
    clean_env.setenv("PATCHBAY_AUTH", "password")
    assert sources.editable(environment()) and not sources.open_to_all(environment())
    for value in ("", "off", "0", "maybe"):
        env(clean_env, {"PATCHBAY_AUTH": "none", sources.OVERRIDE: value})
        assert not sources.editable(environment())
    assert any(sources.OVERRIDE in w for w in load_settings().parse_warnings)
    clean_env.setenv("PATCHBAY_AUTH", "passwrod")       # not a mode that asks anyone
    assert not sources.editable(environment())


def test_a_service_without_the_sources_doesnt_declare_them_gone(path, client, clean_env, capsys):
    """Compose can give each service its own environment: only the poller may
    have the credentials, and only the web UI the sign-in setting."""
    with pdb.connect(path) as c:
        pdb.init(c)
        pdb.save_configured_sources(c, ["librenms", "acme"])
    clean_env.setenv(sources.OVERRIDE, "on")
    for partial in ({}, {"LIBRENMS_URL": ENV["LIBRENMS_URL"]}):
        env(clean_env, partial)
        cli._start_settings()
        assert "LibreNMS" in capsys.readouterr().err
        assert "sources" not in stored(path).doc
        assert "still in your env file" in client.get("/settings/sources").text
        r = client.post("/settings/source", json={"source": "pfsense", "id": None, "inputs": {
            "address": "fw.example.net", "key": "k"}})
        assert r.status_code == 403 and "sources" not in stored(path).doc
    env(clean_env, LIBRENMS)            # the service that has them moves them
    cli._start_settings()
    assert load_settings().librenms_token == TOKEN and "sources" in stored(path).doc


@pytest.mark.parametrize("evidence", ["raw", "success"])
def test_a_database_from_before_027_says_which_sources_it_polled(path, clean_env, evidence):
    with pdb.connect(path) as c:
        pdb.init(c)
        if evidence == "raw":
            c.execute("INSERT INTO raw_payloads (source, endpoint, payload, fetched_at) "
                      "VALUES ('librenms', 'devices', '[]', 1)")
        else:
            pdb.record_source_success(c, "librenms", 1)
    clean_env.setenv(sources.OVERRIDE, "on")
    cli._start_settings()
    assert "sources" not in stored(path).doc
    env(clean_env, LIBRENMS)
    cli._start_settings()
    assert load_settings().librenms_token == TOKEN and "sources" in stored(path).doc


def test_on_a_new_install_an_empty_env_file_decides_nothing(opened, client, clean_env):
    """The web UI may start first, and only the poller have the sources."""
    cli._start_settings()
    client.post("/settings/entry", json={"setting": "cables", "id": None, "inputs": {
        "from.device": "a", "from.port": "1", "to.device": "b", "to.port": "", "note": ""}})
    assert stored(opened).doc["cables"] and "sources" not in stored(opened).doc
    body = client.get("/settings/sources").text
    assert "<select data-kinds" in body and "Anyone who can open patchbay can change these" in body
    env(clean_env, LIBRENMS)
    cli._start_settings()               # the poller
    assert load_settings().librenms_token == TOKEN and "sources" in stored(opened).doc


def test_the_first_source_can_be_added_on_the_page(opened, client, stub):
    stub.body = {"devices": []}
    assert test_connection(client, "librenms", address=stub.url, token=TOKEN).json()["connected"]
    assert "sources" not in stored(opened).doc
    assert post(client, "librenms", address=stub.url, token=TOKEN).status_code == 200
    assert load_settings().librenms_token == TOKEN


def test_an_import_of_something_else_decides_nothing_either(opened, client, clean_env, capsys):
    """A deploy script may run one before the poller has polled."""
    cli._start_settings()
    f = settings_toml(opened, "config_keep = 5\n")
    assert cli.main(["settings", "import", str(f)]) in (0, None)
    settings_toml(opened, "config_keep = 6\n")
    pick = re.search(r'class="import"[^>]*value="([^"]*)"', client.get("/settings/file").text)[1]
    assert client.post("/settings/import", json={"picks": [html.unescape(pick)]}).status_code == 200
    assert stored(opened).doc["config_keep"] == 6 and "sources" not in stored(opened).doc
    env(clean_env, LIBRENMS)
    cli._start_settings()               # the poller
    assert load_settings().librenms_token == TOKEN and "sources" in stored(opened).doc


def test_the_first_source_can_come_from_the_file(opened, client):
    cli._start_settings()
    settings_toml(opened, FILE.format("https://librenms.example.net"))
    body = client.get("/settings/file").text
    assert "still in your" not in body
    pick = re.search(r'class="import"[^>]*value="([^"]*)"', body)[1]
    assert client.post("/settings/import", json={"picks": [html.unescape(pick)]}).status_code == 200
    assert [e["source"] for e in stored(opened).doc["sources"]] == ["librenms"]


def test_a_bad_ca_file_costs_a_snapshot_only_those_configs(opened, client, tmp_path, stub, monkeypatch):
    from patchbay import config_view

    start(opened)
    stub.body = []
    assert post(client, "oxidized", address=stub.url, verify="file",
                ca_file=str(tmp_path / "gone.pem")).status_code == 200
    out = tmp_path / "s.html"
    assert cli.main(["snapshot", "--out", str(out)]) in (0, None)
    assert config_view.ox_problem(sources.BadCA()) in html.unescape(out.read_text())
    assert not stub.seen
    # the same for the default one
    assert post(client, "oxidized", address="https://127.0.0.1:9", verify="").status_code == 200
    monkeypatch.setenv("PATCHBAY_TLS_VERIFY", str(tmp_path / "gone.pem"))
    out.unlink()
    assert cli.main(["snapshot", "--out", str(out)]) in (0, None)
    assert config_view.ox_problem(sources.BadCA()) in html.unescape(out.read_text())


def test_a_graph_is_redrawn_in_linear_time(assert_linear):
    from patchbay.web import _add_zero_line

    area = '<path fill="#58b9c3" fill-opacity="1" d="M 1 2 L 3 4"'
    assert_linear(_add_zero_line, lambda k: area + ' stroke="#2b383c"' * k, 4000)
    frame = '<path stroke="#2b383c" stroke-opacity="1" d="M 1 2 L 3 2"'
    assert 'd="M 1.0 4.0 L 3.0 4.0"/></svg>' in _add_zero_line(area + "/>" + frame + "/></svg>")


def go_on(client, *names):
    return client.post("/settings/source/start", json={"without": names})


def test_going_on_leaves_only_what_the_page_named(opened, client, clean_env):
    """One source can't move, and this service doesn't have another."""
    env(clean_env, {**LIBRENMS, "OXIDIZED_URL": "http://ox.example.net/?a"})
    with pdb.connect(opened) as c:
        pdb.init(c)
        pdb.save_configured_sources(c, ["librenms", "oxidized", "unifi"])
    cli._start_settings()
    body = client.get("/settings/sources").text
    assert "OXIDIZED_URL: not imported" in body and "has polled UniFi" in body
    assert "Go on without Oxidized and UniFi" in body
    for names in (["oxidized"], ["unifi"], ["oxidized", "unifi", "librenms"]):
        assert "Reload" in go_on(client, *names).text
    for bad in ({}, {"without": []}, {"without": [7]}, {"without": ["x"]}):
        assert client.post("/settings/source/start", json=bad).status_code == 400
    assert "sources" not in stored(opened).doc
    assert go_on(client, "unifi", "oxidized").status_code == 200
    assert [e["source"] for e in stored(opened).doc["sources"]] == ["librenms"]
    assert "already moved" in go_on(client, "unifi", "oxidized").text


def test_someone_who_deleted_the_lines_can_start_over(opened, client):
    with pdb.connect(opened) as c:
        pdb.init(c)
        pdb.save_configured_sources(c, ["librenms"])
    assert 'data-do="start"' in client.get("/settings/sources").text
    assert go_on(client, "librenms").status_code == 200
    assert stored(opened).doc["sources"] == []
    assert post(client, "pfsense", address="fw.example.net", key="k").status_code == 200


def test_the_poller_still_sees_edits_of_the_env_file(opened, clean_env, tmp_path):
    """Its polls inherit its environment, so starting must add nothing to it."""
    f = tmp_path / ".env"
    f.write_text("ACME_TOKEN=old\nPATCHBAY_TLS_VERIFY=0\nLIBRENMS_URL=http://x\nLIBRENMS_TOKEN=t\n")
    clean_env.setenv("PATCHBAY_ENV", str(f))
    before = dict(os.environ)
    cli._start_settings()
    assert "sources" in stored(opened).doc and dict(os.environ) == before


def test_a_files_sources_wait_for_the_key(opened, client, clean_env, tmp_path, capsys):
    """The file counts only on the first start, so this isn't it yet."""
    env(clean_env, {"LIBRENMS_TOKEN": TOKEN, "PATCHBAY_KEY_FILE": str(tmp_path / "absent" / "key")})
    settings_toml(opened, "config_keep = 5\n" + FILE.format("https://librenms.example.net"))
    for _ in range(2):
        cli._start_settings()
        assert "can't create the key file" in capsys.readouterr().err
        assert not stored(opened).seeded
        s = load_settings()             # and polls work meanwhile
        assert (s.librenms_token, s.config_keep, s.declarations_readable) == (TOKEN, 5, True)
        r = client.post("/settings/value", json={"setting": "config_keep", "id": "", "inputs": {}})
        assert r.status_code == 409 and "key file" in r.text
        with pdb.connect(opened) as c:      # and a poll doesn't change the reason
            pdb.save_configured_sources(c, ["librenms"])
            c.commit()
        body = client.get("/settings/sources").text
        assert "can&#39;t create the key file" in body and 'data-do="start"' not in body
    (tmp_path / "absent").mkdir()
    cli._start_settings()
    assert credential(opened, "librenms") == {"token": TOKEN} and stored(opened).doc["config_keep"] == 5


def test_a_new_install_with_sign_in_starts_from_the_file(opened, clean_env):
    env(clean_env, {**LIBRENMS, "UNIFI_URL": "https://old.example.net", "UNIFI_USER": "u",
                    "UNIFI_PASS": TOKEN})
    settings_toml(opened, '[[sources]]\nsource = "librenms"\naddress = "https://librenms.example.net"\n'
                          'verify_certificate = false\n[[sources]]\nsource = "unifi"\n'
                          'address = "https://unifi.example.net"\n')
    before = load_settings()
    start(opened)
    for s in (before, load_settings()):
        assert (s.librenms_token, s.verify_for("librenms")) == (TOKEN, False)
        # a credential that came with another address isn't this server's
        assert (s.unifi_url, s.unifi_pass) == ("https://unifi.example.net", None)


@pytest.mark.parametrize("var, bad", [
    ("OXIDIZED_URL", f"http://ox.example.net/?key={TOKEN}"), ("OXIDIZED_URL", f"http://a/{TOKEN}@h"),
    ("IPAM_APP_ID", "\u00a0"), ("VSPHERE_TLS_VERIFY", " "), ("VSPHERE_HOST", f"u:{TOKEN}@h")])
def test_a_source_in_use_that_cant_move_holds_the_rest_until_someone_decides(
        opened, client, clean_env, var, bad):
    env(clean_env, {**ENV, var: bad})
    before = load_settings()
    start(opened)
    assert stored(opened).seeded and "sources" not in stored(opened).doc
    assert load_settings() == before            # still polled as it was
    body = settings_text(client)
    assert f"{var}: not imported" in body and TOKEN not in body
    assert 'data-do="start"' in body and '<select data-kinds' not in body
    assert go_on(client, sources.VARS[var]).status_code == 200
    assert len(stored(opened).doc["sources"]) == 7
    body = settings_text(client)
    assert f"{var}: not imported" in body and TOKEN not in body and "<select data-kinds" in body


def test_without_sign_in_a_source_that_cant_be_listed_is_named(path, client, clean_env):
    """Ops has its poll button, so Settings must say what it is (#262)."""
    env(clean_env, {**LIBRENMS, "LIBRENMS_URL": f"https://nms.example.net/?x={TOKEN}"})
    body = client.get("/settings/sources").text
    section = body.split('id="sourcesunlisted"')[1].split("</div>\n")[1]
    assert "LibreNMS. LIBRENMS_URL: not imported" in section and TOKEN not in body
    assert 'id="row-librenms"' not in body
    settings_toml(path, "not toml")     # before the first start, nothing is polled
    body = client.get("/settings/sources").text
    assert 'id="fileblocked"' in body and 'id="sourcesunlisted"' not in body
    settings_toml(path, "config_keep = 5\n")
    env(clean_env, LIBRENMS)
    body = client.get("/settings/sources").text
    assert 'id="sourcesunlisted"' not in body and 'id="row-librenms"' in body


def test_only_who_may_edit_can_decide_that(path, client, clean_env):
    env(clean_env, LIBRENMS)
    start(path)
    assert go_on(client, "librenms").status_code == 403
    assert "sources" not in stored(path).doc


@pytest.mark.parametrize("login", ["u:pa ss", "u:pa\\ss", "u:p'\"<>s", "u:p@ss", "u:p%20x", "u:p%x", "ü:é"])
def test_an_odd_login_that_worked_still_works(opened, clean_env, login):
    import httpx

    def sent():
        url = httpx.URL(load_settings().oxidized_url)
        return url.username, url.password, url.host, url.port
    clean_env.setenv("OXIDIZED_URL", f"http://{login}@ox.example.net:8888")
    before = sent()
    start(opened)
    assert "sources" in stored(opened).doc and sent() == before


def test_a_ca_path_can_have_any_space_in_it(opened, clean_env):
    env(clean_env, {**ENV, "VSPHERE_TLS_VERIFY": "/data/my\u00a0ca.pem"})
    start(opened)
    assert load_settings().vsphere_tls_verify == "/data/my\u00a0ca.pem" and stored(opened).credentials


def test_services_that_start_together_agree_on_the_key_and_the_sources(opened, clean_env, tmp_path):
    env(clean_env, ENV)
    with pdb.connect(opened) as c:
        pdb.init(c)
        c.execute("INSERT INTO alert_transports (name, kind, url) VALUES "
                  "('k', 'kuma', 'https://kuma.example.net/push/x')")
    go = tmp_path / "go"
    code = ("import os, time\nfrom patchbay import cli\nprint('ready', flush=True)\n"
            f"while not os.path.exists({str(go)!r}): time.sleep(0.001)\ncli._start_settings()\n")
    procs = [subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) for _ in range(6)]
    for p in procs:
        p.stdout.readline()
    go.touch()
    for p in procs:
        assert p.wait(60) == 0, p.stderr.read()
        p.stdout.close(), p.stderr.close()
    assert not load_settings().unusable and load_settings().vsphere_pass == TOKEN
    with pdb.connect(opened) as c:
        assert not vault.locked_webhooks(c, environment())
    assert stat.S_IMODE(key_path(opened).stat().st_mode) == 0o600
    assert [f.name for f in Path(opened).parent.glob("patchbay.key*")] == ["patchbay.key"]


# --- a credential is never shown (rule 5), and never stored as text (rule 6) -----------

def test_a_saved_credential_shows_up_nowhere(opened, client, clean_env, tmp_path, capsys):
    env(clean_env, {**ENV, "LIBRENMS_URL": f"https://proxy:{TOKEN}@librenms.example.net"})
    cli._start_settings()
    for var in ENV:
        clean_env.delenv(var)
    assert post(client, "librenms", address="https://librenms.example.net", token=OTHER
                ).status_code == 200
    assert credential(opened, "librenms") == {"token": OTHER, "login": f"proxy:{TOKEN}"}
    post(client, "pfsense", address="https://fw9.example.net", key=OTHER)
    post(client, "unifi", password=OTHER)           # the same address keeps the user name
    assert credential(opened, "unifi") == {"user": "viewer", "password": OTHER}
    with pdb.connect(opened) as c:
        pdb.record_source_success(c, "librenms", 0)
    cli.main(["settings", "export"])
    cli.main(["snapshot", "--out", str(tmp_path / "s.html")])
    texts = {url: client.get(url).text for url in ("/", "/ops", "/configs", "/alerts", "/drift",
                                                   "/settings/search?q=librenms")}
    texts["/settings"] = settings_text(client)           # the overview and every section
    texts |= {"output": "".join(capsys.readouterr()), "snapshot": (tmp_path / "s.html").read_text(),
              "history": repr(history(opened)), "doc": repr(stored(opened))}
    for f in Path(opened).parent.iterdir():
        if f.is_file():
            texts[f.name] = f.read_bytes().decode("latin-1")
    for where, text in texts.items():
        for secret in (TOKEN, OTHER):
            assert secret not in text, where
    assert "LibreNMS: credential saved" in texts["/settings"]
    assert "https://librenms.example.net" in texts["output"]        # the export has the rest


def test_an_id_on_the_page_says_nothing_about_the_credential(opened, client):
    start(opened)
    post(client, "pfsense", address="fw2.example.net", key=TOKEN)
    first = shown(client)["pfsense"]["id"]
    lines = len(history(opened))
    post(client, "pfsense", key=TOKEN)      # a right guess looks like a wrong one
    assert first != shown(client)["pfsense"]["id"] and len(history(opened)) == lines + 1


def test_a_failed_poll_doesnt_quote_the_credential(opened, client, clean_env, monkeypatch):
    bad = "canary tok\x01en"
    env(clean_env, {"LIBRENMS_URL": f"http://u:{TOKEN}@127.0.0.1:9", "LIBRENMS_TOKEN": "x" + bad})
    start(opened)
    from patchbay.collectors import librenms

    def collect(self, settings, conn):
        raise RuntimeError(f"Illegal header value {settings.librenms_token.encode()!r} "
                           f"{settings.librenms_url} {TOKEN}")
    monkeypatch.setattr(librenms.LibreNmsCollector, "collect", collect)
    text = client.post("/ops/poll").text + client.get("/ops?tab=collect").text
    assert "Illegal header value" in text and "canary" not in text


def test_a_server_cant_have_patchbay_confirm_a_guess(opened, client, stub):
    """Only the credential of the source that answered is hidden in its
    answer: what is missing from a word list would be someone's password."""
    start(opened)
    post(client, "unifi", address="https://unifi.example.net", user="u", password=TOKEN)
    post(client, "librenms", address="https://librenms.example.net", token=OTHER)
    s = load_settings()
    for name in ("oxidized", "librenms", "acme"):
        assert TOKEN in sources.hide(f"guesses: {TOKEN}", s, name)
    assert OTHER not in sources.hide(f"mine: {OTHER}", s, "librenms")


@pytest.mark.parametrize("login", ["ox:it's-canary", 'ox:"canary"', "ox:<canary>", "ox:can/canary"])
@pytest.mark.parametrize("owned", [False, True])
def test_configs_never_shows_oxidizeds_login(path, client, clean_env, login, owned):
    env(clean_env, {"OXIDIZED_URL": f"http://{login}@127.0.0.1:9"})
    if owned:
        clean_env.setenv(sources.OVERRIDE, "on")
    start(path)
    for text in (client.get("/configs").text, client.get("/configs/x").text,
                 client.post("/ops/poll").text, client.get("/ops?tab=collect").text, client.get("/settings/sources").text):
        assert "canary" not in text


def test_hiding_never_stops_a_poll(clean_env):
    clean_env.setenv("UNIFI_PASS", "p\udce9ss")      # bytes that aren't UTF-8
    assert "p\udce9ss" not in sources.hide("no p\udce9ss", load_settings(), "unifi")


def test_a_graph_cant_run_a_script_on_patchbays_origin(opened, client, stub):
    start(opened)
    with pdb.connect(opened) as c:      # the graph proxy only asks for devices patchbay knows
        pdb.upsert_device(c, name="x", source="librenms", status="up")
    post(client, "librenms", address=stub.url, token=TOKEN)
    stub.headers, stub.body = {"Content-Type": "image/svg+xml; x=1"}, "<svg><script>1</script></svg>"
    r = client.get("/graph?device=x&iface=y")
    assert r.status_code == 200 and r.headers["content-type"] == "image/svg+xml"
    assert r.headers["content-security-policy"].startswith("sandbox; default-src 'none'")
    assert r.headers["x-content-type-options"] == "nosniff"
    stub.headers = {"Content-Type": "image/svg+html"}
    assert client.get("/graph?device=x&iface=y").status_code == 404


def test_the_ipam_link_leaves_out_a_login(clean_env):
    from patchbay.attention import ipam_link

    env(clean_env, {"IPAM_URL": f"https://u:{TOKEN}@ipam.example.net/api"})
    link = ipam_link(load_settings(), {"ipam_id": 1, "ipam_subnet_id": 2, "ipam_section_id": 3})
    assert link.startswith("https://ipam.example.net/index.php")


# --- rule 5: a saved credential goes nowhere new ----------------------------------------

@pytest.fixture()
def librenms(opened, client, clean_env):
    """LibreNMS, saved with its certificate check on."""
    start(opened)
    r = post(client, "librenms", address="https://librenms.example.net:8443/nms", token=TOKEN,
             verify="on")
    assert r.status_code == 200, r.text
    return opened


MOVES = [{"address": a} for a in (
    "https://evil.example.net:8443/nms", "http://librenms.example.net:8443/nms",
    "https://librenms.example.net/nms", "https://librenms.example.net:8443",
    "https://librenms.example.net:8443/nms/", "https://librenms.example.net:8443/nms/../x",
    "https://LibreNMS.example.net:8443/nms", "https://librenms.example.net.:8443/nms")]
MOVES += [{"verify": "off"}, {"verify": ""}, {"verify": "file", "ca_file": "/tmp/mine.pem"}]


@pytest.mark.parametrize("url", ["/settings/source", "/settings/source/test"])
@pytest.mark.parametrize("change", MOVES)
def test_a_new_address_or_check_needs_the_credential_again(librenms, client, monkeypatch, change, url):
    monkeypatch.setattr(source_check, "run", raises(AssertionError("connected")))
    before = stored(librenms)
    r = post(client, "librenms", url, **change)
    assert r.status_code == 400 and "again" in r.json()["detail"]["errors"]["token"]
    assert stored(librenms) == before


@pytest.mark.parametrize("change", MOVES)
def test_entering_it_again_is_enough(librenms, client, change):
    assert post(client, "librenms", token=OTHER, **change).status_code == 200
    assert credential(librenms, "librenms") == {"token": OTHER}


def test_a_login_typed_in_the_address_doesnt_stand_in_for_the_token(librenms, client):
    r = post(client, "librenms", address="https://a:b@evil.example.net")
    assert r.status_code == 400 and r.json()["detail"]["errors"]["token"]
    assert credential(librenms, "librenms") == {"token": TOKEN}


@pytest.mark.parametrize("login", ["evil.example.net/", "evil.example.net?", "evil.example.net#",
                                   "a:b@evil.example.net:80/x", "evil.example.net\t"])
@pytest.mark.parametrize("url", ["/settings/source", "/settings/source/test"])
def test_a_login_cant_turn_into_the_host(librenms, client, monkeypatch, login, url):
    """`https://evil/@librenms` reads as the saved address with a login, and
    connects to evil."""
    monkeypatch.setattr(source_check, "run", raises(AssertionError("connected")))
    r = post(client, "librenms", url, address=f"https://{login}@librenms.example.net:8443/nms")
    assert r.status_code == 400 and r.json()["detail"]["errors"]["address"]
    with pdb.connect(librenms) as c, pytest.raises(store.NeedsCredential):
        store.change_sources(c, environment(), "x", lambda doc, saved: (
            doc, {"librenms": {sources.LOGIN: login}}))
    assert credential(librenms, "librenms") == {"token": TOKEN}


@pytest.mark.parametrize("login", ["u:p", "u", ":p", "a:b@evil.example.net", "u:p%2F", "[::1]:80", "u:p;x",
                                   "evil.example.net\\", "a b", "\u2100", "\uff0f", "u:'\"<>"])
def test_a_saved_login_never_changes_the_host(login):
    import httpx

    for address in ("http://h.example.net:81/x", "http://[2001:db8::1]:81/x"):
        login = sources.clean_login("oxidized", login)
        joined = httpx.URL(sources.join_login(address, login))
        assert (joined.host, joined.port, joined.path) == (httpx.URL(address).host, 81, "/x")
        assert sources.split_login(sources.join_login(address, login)) == (address, login)


def test_what_doesnt_expose_the_credential_keeps_it(librenms, client):
    assert post(client, "librenms", note="behind the proxy").status_code == 200
    post(client, "librenms", verify="off", token=TOKEN)
    for check in ("file", "", "on"):        # it was off, so none of these is weaker
        assert post(client, "librenms", verify="off", token=TOKEN).status_code == 200
        assert post(client, "librenms", verify=check, ca_file="/ca.pem").status_code == 200, check
        assert load_settings().librenms_token == TOKEN


def test_removing_a_source_removes_its_credential(librenms, client):
    r = client.post("/settings/source/delete", json={"source": "librenms",
                                                     "id": shown(client)["librenms"]["id"]})
    assert r.status_code == 200 and not stored(librenms).credentials
    r = post(client, "librenms", address="https://evil.example.net")
    assert r.status_code == 400 and r.json()["detail"]["errors"]["token"] == "Fill this in."
    assert not available(load_settings())


def test_phpipams_app_id_is_part_of_its_address(opened, client):
    start(opened)
    post(client, "phpipam", address="https://ipam.example.net/api", app_id="app", token=TOKEN)
    assert load_settings().ipam_token == TOKEN
    r = post(client, "phpipam", app_id="other")
    assert r.status_code == 400 and r.json()["detail"]["errors"]["token"]
    assert post(client, "phpipam", app_id="../../x", token=TOKEN).status_code == 400


def test_omadas_site_lives_on_the_source_without_exposing_its_credential(opened, client):
    start(opened)
    r = post(client, "omada", address="https://omada.example.net",
             client_id="cid", client_secret=TOKEN, site="Branch")
    assert r.status_code == 200, r.text
    assert load_settings().omada_site == "Branch"
    assert shown(client)["omada"]["inputs"]["site"] == "Branch"
    # a site is not where the credential goes: changing it keeps the saved secret
    assert post(client, "omada", site="Default").status_code == 200
    assert load_settings().omada_site == "Default"
    assert load_settings().omada_client_secret == TOKEN


def test_oxidized_keeps_its_login_out_of_the_address(opened, client):
    start(opened)
    r = post(client, "oxidized", address=f"http://ox:{TOKEN}@ox.example.net:8888")
    assert r.status_code == 200
    assert shown(client)["oxidized"]["inputs"]["address"] == "http://ox.example.net:8888"
    assert load_settings().oxidized_url == f"http://ox:{TOKEN}@ox.example.net:8888"
    r = post(client, "oxidized", address="http://evil.example.net")
    assert r.status_code == 400 and set(r.json()["detail"]["errors"]) == {"user", "password"}
    assert post(client, "oxidized", user="a@b", password="p:/?#@").status_code == 200
    assert load_settings().oxidized_url == "http://a%40b:p%3A%2F%3F%23%40@ox.example.net:8888"
    # a server that needs none: nothing is sent to it
    assert post(client, "oxidized", address="http://new.example.net", no_login="on").status_code == 200
    assert load_settings().oxidized_url == "http://new.example.net" and not stored(opened).credentials
    assert post(client, "oxidized", address="http://third.example.net").status_code == 200


def test_the_settings_file_cant_move_a_credential_on_the_page(librenms, client):
    for text in ('address = "https://evil.example.net"\nverify_certificate = true',
                 'address = "https://librenms.example.net:8443/nms"\nverify_certificate = false'):
        settings_toml(librenms, f'[[sources]]\nsource = "librenms"\n{text}\n')
        pick = re.search(r'class="import" value="([^"]*)"', client.get("/settings/file").text)[1]
        r = client.post("/settings/import", json={"picks": [pick]})
        assert r.status_code == 409 and "LibreNMS" in r.json()["detail"]
    assert credential(librenms, "librenms") == {"token": TOKEN}
    assert store.from_toml(store.to_toml(stored(librenms).doc)) == stored(librenms).doc


def test_a_credential_is_encrypted_for_its_address(librenms):
    """Whoever can write to the database, but not read the key, can't point a
    credential somewhere else."""
    with sqlite3.connect(librenms) as c:
        c.execute("UPDATE settings SET entry = replace(entry, 'librenms.', 'evil.') "
                  "WHERE setting = 'sources'")
    s = load_settings()
    assert s.librenms_url is None and s.librenms_token is None and "librenms" in s.unusable


def test_a_credential_is_encrypted_for_its_certificate_check(librenms, client):
    with sqlite3.connect(librenms) as c:
        c.execute("UPDATE settings SET entry = replace(entry, 'true', 'false') "
                  "WHERE setting = 'sources'")
    assert load_settings().librenms_token is None and "librenms" in load_settings().unusable


def test_turning_the_check_on_needs_the_key_but_not_the_credential(opened, client):
    start(opened)
    post(client, "librenms", address="https://librenms.example.net", token=TOKEN, verify="off")
    lines = len(history(opened))
    key = key_path(opened).read_bytes()
    key_path(opened).unlink()
    assert post(client, "librenms", verify="on").status_code == 400     # it can't encrypt it again
    key_path(opened).write_bytes(key)
    assert load_settings().librenms_token == TOKEN
    assert post(client, "librenms", verify="on").status_code == 200
    assert credential(opened, "librenms") == {"token": TOKEN} and len(history(opened)) == lines + 1


def test_settings_are_read_as_of_one_moment(librenms, client):
    """A save between two SELECTs must not pair a new credential with the old
    check, or sources with no credential."""
    real, saved = sqlite3.connect(librenms), []

    class Conn:
        in_transaction = property(lambda self: real.in_transaction)
        rollback = real.rollback

        def execute(self, sql, *args):
            if "source_credentials" in sql and not saved:
                saved.append(1)
                with sqlite3.connect(librenms, timeout=0) as other:
                    try:
                        other.execute("DELETE FROM source_credentials")
                    except sqlite3.OperationalError:    # kept out: just as good
                        saved.append(2)
            return real.execute(sql, *args)
    try:
        assert store.read(Conn()).credentials and saved
    except sqlite3.OperationalError:
        pass
    finally:
        real.close()


def test_no_other_edit_can_touch_a_source(librenms, client):
    with pdb.connect(librenms) as c:
        for edit in (lambda d: {}, lambda d: {**d, "sources": []},
                     lambda d: {**d, "sources": [{**d["sources"][0], "address": "https://x"}]}):
            with pytest.raises((store.SourcesLocked, store.NeedsCredential)):
                store.change(c, environment(), "x", edit)
    r = client.post("/settings/entry", json={"setting": "sources", "inputs": {}})
    assert r.status_code == 400 and stored(librenms).credentials


def test_a_source_that_changed_meanwhile_isnt_overwritten(librenms, client):
    row = shown(client)["librenms"]
    assert post(client, "librenms", token=OTHER).status_code == 200     # someone else
    for url in ("/settings/source", "/settings/source/delete", "/settings/source/test"):
        r = client.post(url, json={"source": "librenms", "id": row["id"], "inputs": {
            **row["inputs"], "token": "mine"}})
        assert r.status_code == 409 and r.json()["detail"]["stale"]
        assert OTHER not in r.text
    r = client.post("/settings/source", json={"source": "librenms", "id": None, "inputs": {
        **row["inputs"], "token": "mine"}})         # or who thought they were adding it
    assert r.status_code == 400 and "supports one LibreNMS" in r.text
    assert credential(librenms, "librenms") == {"token": OTHER}


@pytest.mark.parametrize("name, inputs, wrong", [
    ("librenms", {"address": "", "token": "t"}, {"address"}),
    ("librenms", {"address": "librenms.example.net", "token": "t"}, {"address"}),
    ("librenms", {"address": "file:///etc/passwd", "token": "t"}, {"address"}),
    ("librenms", {"address": "https://", "token": "t"}, {"address"}),
    ("librenms", {"address": "https://h.example.net/?a=b", "token": "t"}, {"address"}),
    ("librenms", {"address": "https://h.example.net\\x", "token": "t"}, {"address"}),
    ("librenms", {"address": "https://h.example.net", "token": "t\u00fc"}, {"token"}),
    ("librenms", {"address": "https://h.example.net", "token": "x" * 10_001}, {"token"}),
    ("librenms", {"address": "https://h.example.net"}, {"token"}),
    ("librenms", {"address": "https://h.example.net", "token": "t", "verify": "file",
                  "ca_file": "ca.pem"}, {"ca_file"}),
    ("librenms", {"address": "https://h.example.net", "token": "t", "verify": "file",
                  "ca_file": "/ca\x01.pem"}, {"ca_file"}),
    ("vsphere", {"address": "u:p@h.example.net", "user": "u", "password": "p"}, {"address"}),
    ("unifi", {"address": "https://h.example.net", "user": "u"}, {"password"}),
    ("vsphere", {"address": "https://h.example.net", "user": "u", "password": "p"}, {"address"}),
    ("opnsense", {"address": "h.example.net/x", "key": "k", "secret": "s"}, {"address"}),
    ("phpipam", {"address": "https://h.example.net/api", "token": "t"}, {"app_id"}),
    ("oxidized", {"address": "http://h.example.net", "password": "p"}, {"user"}),
])
def test_what_the_page_refuses(opened, client, name, inputs, wrong):
    start(opened)
    r = post(client, name, **inputs)
    assert r.status_code == 400 and set(r.json()["detail"]["errors"]) == wrong
    assert not stored(opened).doc.get("sources")


@pytest.mark.parametrize("url", ["/settings/source", "/settings/source/delete",
                                 "/settings/source/test"])
@pytest.mark.parametrize("body", ["", "{", "[]", "null", "{}", '{"source": "acme"}', '{"source": []}',
                                  '{"source": "librenms", "inputs": []}',
                                  '{"source": "librenms", "inputs": {"address": 5}}'])
def test_a_request_the_page_doesnt_send_changes_nothing(librenms, client, url, body):
    before = stored(librenms)
    r = client.post(url, content=body)
    assert r.status_code in (400, 409) and r.json()["detail"]
    assert stored(librenms) == before


def test_every_source_can_be_set_up_on_the_page(opened, client):
    """With what each one needs, and it comes out as the env file had it."""
    start(opened)
    for name, inputs in {
        "librenms": {"address": ENV["LIBRENMS_URL"], "token": TOKEN},
        "oxidized": {"address": "http://oxidized.example.net:8888", "user": "ox", "password": TOKEN},
        "phpipam": {"address": ENV["IPAM_URL"], "app_id": "app", "token": TOKEN},
        "unifi": {"address": ENV["UNIFI_URL"], "user": "viewer", "password": TOKEN},
        "omada": {"address": ENV["OMADA_URL"], "client_id": "client-id",
                  "client_secret": TOKEN},
        "opnsense": {"address": ENV["OPNSENSE_HOST"], "key": f"key-{TOKEN}", "secret": TOKEN},
        "pfsense": {"address": ENV["PFSENSE_HOST"], "key": TOKEN},
        "vsphere": {"address": ENV["VSPHERE_HOST"], "user": "viewer", "password": TOKEN},
    }.items():
        assert post(client, name, **inputs).status_code == 200, name
    have = vars(load_settings())
    assert {f: have[f] for f in sources.FIELDS} == sources.env_fields(ENV)
    assert sorted(available(load_settings())) == sorted(sources.SOURCES)
    body = client.get("/settings/sources").text
    # the button stays, and its menu says which types are taken: all of them
    assert 'data-do="add">Add a source<' in body and TOKEN not in body
    assert "Every source that patchbay knows" not in body
    assert {n: note for n, note, _ in menu(body)} == {
        n: f"This version of patchbay supports one {s.title}. You can edit the one you have."
        for n, s in sources.SOURCES.items()}


def menu(page):
    """What the Type of source menu lists: each type, why it has no form, and its text."""
    part = page.split("<select data-kinds")[1].split("</select>")[0]
    return [(m[1], html.unescape(m[2] or ""), m[3]) for m in re.finditer(
        r'<option value="([^"]*)"(?: data-note="([^"]*)")?>([^<]*)</option>', part)]


def test_the_menu_lists_every_type_and_marks_the_ones_set_up(librenms, client):
    page = client.get("/settings/sources").text
    assert [n for n, _, _ in menu(page)] == list(sources.SOURCES)
    assert menu(page)[0] == ("librenms", "This version of patchbay supports one LibreNMS. "
                             "You can edit the one you have.", "LibreNMS (already set up)")
    assert all(not note and "already" not in text for _, note, text in menu(page)[1:])
    # a form for each, the one that is set up too: its row's Edit opens it
    assert all(f'<template data-kind="{n}"' in page for n in sources.SOURCES)


def test_the_firewall_forms_link_to_what_they_need(librenms, client):
    page = client.get("/settings/sources").text
    for anchor in ("opnsense-api-user-privileges", "pfsense-rest-api-package"):
        assert f'docs/configuration.md#{anchor}">' in page


@pytest.mark.parametrize("url", ["/settings/source", "/settings/source/test"])
def test_a_second_source_of_a_type_is_refused_and_replaces_nothing(librenms, client, url):
    before = stored(librenms)
    for rid in (None, ""):
        r = client.post(url, json={"source": "librenms", "id": rid, "inputs": {
            "address": "https://other.example.net", "token": OTHER, "verify": ""}})
        assert r.status_code == 400, r.text
        detail = r.json()["detail"]
        assert detail["message"] == ("This version of patchbay supports one LibreNMS. "
                                     "You can edit the one you have. Nothing was saved.")
        assert not detail["stale"] and not detail["now"]    # so the page offers no Replace it
    assert stored(librenms) == before and credential(librenms, "librenms")["token"] == TOKEN


# --- the key file ---------------------------------------------------------------------

def break_key(path, how):
    key = key_path(path)
    if how == "missing":
        key.unlink()
    elif how == "another":
        key.write_bytes(vault.Fernet.generate_key())
    elif how == "damaged":
        key.write_text("")


@pytest.mark.parametrize("how", ["missing", "another", "damaged"])
def test_without_its_key_a_source_fails_and_nothing_is_lost(librenms, client, capsys, monkeypatch, how):
    with pdb.connect(librenms) as c:
        pdb.upsert_device(c, name="sw1", source="librenms", status="up")
        pdb.save_configured_sources(c, ["librenms"])
        c.execute("INSERT INTO alert_transports (name, kind, url) VALUES "
                  "('kuma', 'kuma', 'https://kuma.example.net/push/canary')")
    cli._start_settings()
    good, sealed = key_path(librenms).read_bytes(), stored(librenms).credentials
    webhooks = rows(librenms, "SELECT url FROM alert_transports")
    monkeypatch.setattr("httpx.Client.send", raises(AssertionError("connected")))
    break_key(librenms, how)
    capsys.readouterr()
    for _ in range(2):
        cli._start_settings()
        err = capsys.readouterr().err
        assert "LibreNMS" in err and "the webhook kuma" in err and str(key_path(librenms)) in err
        assert cli.main(["poll"]) == 1
        assert "[fail] librenms: can't read its saved credential" in capsys.readouterr().err
    assert key_path(librenms).exists() == (how != "missing")       # and not replaced
    assert rows(librenms, "SELECT name, status FROM devices") == [("sw1", "up")]
    with pdb.connect(librenms) as c:
        assert pdb.saved_configured_sources(c) == ["librenms"]
    for url, says in (("/settings/sources", "enter it again"), ("/ops?tab=collect", "read its saved credential"),
                      ("/alerts?tab=transports", "enter the URL again"), ("/", "sw1")):
        r = client.get(url)
        assert r.status_code == 200 and says in r.text or url == "/", url
    assert client.get("/graph?device=sw1&gtype=device_processor").status_code == 404
    assert client.post("/ops/rediscover").status_code == 409
    assert test_connection(client, "librenms").status_code == 400
    assert post(client, "librenms", note="x").status_code == 200       # it isn't emptied
    assert stored(librenms).credentials == sealed
    assert rows(librenms, "SELECT url FROM alert_transports") == webhooks
    key_path(librenms).write_bytes(good)                # and the right key brings it all back
    assert load_settings().librenms_token == TOKEN


def test_entering_credentials_again_after_losing_the_key(librenms, client):
    post(client, "pfsense", address="fw2.example.net", key=TOKEN)
    break_key(librenms, "missing")
    assert post(client, "librenms", token=OTHER).status_code == 200
    assert stat.S_IMODE(key_path(librenms).stat().st_mode) == 0o600
    assert load_settings().librenms_token == OTHER
    assert set(load_settings().unusable) == {"pfsense"}     # still there, still locked
    assert client.post("/alerts/transports", data={"name": "k", "kind": "kuma",
                                                   "url": "https://kuma.example.net/push/canary"},
                       follow_redirects=False).status_code == 303
    break_key(librenms, "damaged")      # someone has to look at this one
    r = post(client, "librenms", token=TOKEN)
    assert r.status_code == 409 and str(key_path(librenms)) in r.text and TOKEN not in r.text
    r = client.post("/alerts/transports", data={"name": "k2", "kind": "kuma",
                                                "url": "https://kuma.example.net/push/canary"})
    assert r.status_code == 409 and "canary" not in r.text
    assert key_path(librenms).read_text() == ""


def test_a_partly_typed_credential_cant_complete_an_unreadable_one(opened, client):
    start(opened)
    post(client, "unifi", address="https://unifi.example.net", user="viewer", password=TOKEN)
    break_key(opened, "another")
    r = post(client, "unifi", password=OTHER)
    assert r.status_code == 400 and set(r.json()["detail"]["errors"]) == {"user", "password"}


def test_a_key_that_cant_be_made_leaves_everything_as_it_was(path, clean_env, client, capsys, tmp_path):
    env(clean_env, {**LIBRENMS, sources.OVERRIDE: "on",
                    "PATCHBAY_KEY_FILE": str(tmp_path / "absent" / "key")})
    with pdb.connect(path) as c:
        pdb.init(c)
        c.execute("INSERT INTO alert_transports (name, kind, url) VALUES "
                  "('k', 'kuma', 'https://kuma.example.net/push/x')")
    cli._start_settings()
    err = capsys.readouterr().err
    assert "Your built-in sources are still in your env file" in err and "stay unencrypted" in err
    assert stored(path).seeded and "sources" not in stored(path).doc
    assert load_settings().librenms_token == TOKEN          # still polled from there
    assert rows(path, "SELECT url FROM alert_transports") == [("https://kuma.example.net/push/x",)]
    assert "can&#39;t create the key file" in client.get("/settings/sources").text
    (tmp_path / "absent").mkdir()
    cli._start_settings()
    assert stored(path).credentials and (tmp_path / "absent" / "key").exists()


def test_a_filesystem_without_hard_links(opened, clean_env, monkeypatch):
    monkeypatch.setattr(os, "link", raises(OSError(95, "Operation not supported")))
    env(clean_env, LIBRENMS)
    start(opened)
    assert load_settings().librenms_token == TOKEN
    assert stat.S_IMODE(key_path(opened).stat().st_mode) == 0o600


def test_old_webhook_urls_are_encrypted_and_leave_no_copy(path, client):
    """The URL in use, and one that an edit on 0.29 replaced: SQLite keeps what
    it frees until something overwrites it."""
    with pdb.connect(path) as c:
        pdb.init(c)
        for i in range(60):
            c.execute("INSERT INTO alert_transports (name, kind, url) VALUES (?, 'kuma', ?)",
                      (f"k{i}", f"https://kuma.example.net/push/kn0ck-{i}-" + "x" * 900))
        c.commit()
        c.execute("DELETE FROM alert_transports WHERE id > 3")
    assert Path(path).read_bytes().count(b"kn0ck") > 3
    cli._start_settings()
    assert b"kn0ck" not in Path(path).read_bytes()
    with pdb.connect(path) as c:
        url = c.execute("SELECT url FROM alert_transports WHERE id = 2").fetchone()[0]
        assert vault.webhook_url(environment(), url).startswith("https://kuma.example.net/push/kn0ck-1-")
        assert pdb.get_state(c, vault.CLEANUP) is None
    assert "https://kuma.example.net/…" in client.get("/alerts?tab=transports").text


def test_a_cleanup_that_couldnt_run_is_tried_again(path, monkeypatch, capsys):
    with pdb.connect(path) as c:
        pdb.init(c)
        c.execute("INSERT INTO alert_transports (name, kind, url) VALUES ('k', 'kuma', 'http://x/y')")
    with monkeypatch.context() as m:
        m.setattr(cli, "clean_up", raises(sqlite3.OperationalError("database is locked")))
        cli._start_settings()
    assert "next start tries again" in capsys.readouterr().err
    with pdb.connect(path) as c:
        assert pdb.get_state(c, vault.CLEANUP)
    cli._start_settings()
    with pdb.connect(path) as c:
        assert pdb.get_state(c, vault.CLEANUP) is None


def test_a_backup_has_neither_the_key_nor_a_readable_credential(librenms, tmp_path, capsys):
    assert cli.main(["backup", str(tmp_path / "b" / "copy.db")]) == 0
    assert str(key_path(librenms)) in capsys.readouterr().err
    assert [f.name for f in (tmp_path / "b").iterdir()] == ["copy.db"]
    assert TOKEN.encode() not in (tmp_path / "b" / "copy.db").read_bytes()


# --- import and export -------------------------------------------------------------------

FILE = '[[sources]]\nsource = "librenms"\naddress = "{}"\nverify_certificate = true\n'


def test_import_takes_credentials_from_the_environment(librenms, clean_env, capsys):
    address = "https://librenms.example.net:8443/nms"
    f = settings_toml(librenms, FILE.format(address))
    # a rotation job: the same file, a new token
    env(clean_env, {"LIBRENMS_TOKEN": OTHER})
    assert cli.main(["settings", "import", "--dry-run"]) == 0
    assert "LibreNMS: credential saved" in capsys.readouterr().out
    assert credential(librenms, "librenms") == {"token": TOKEN}
    assert cli.main(["settings", "import"]) == 0
    assert credential(librenms, "librenms") == {"token": OTHER}
    assert cli.main(["settings", "import"]) == 0
    out = capsys.readouterr()
    assert "already match" in out.err and OTHER not in out.out + out.err
    # a new address needs the credential for it
    f.write_text(FILE.format("https://new.example.net"))
    clean_env.delenv("LIBRENMS_TOKEN")
    for dry in (["--dry-run"], []):
        assert cli.main(["settings", "import", *dry]) == 1
        assert "LIBRENMS_TOKEN" in capsys.readouterr().err
    env(clean_env, {"LIBRENMS_TOKEN": TOKEN, "LIBRENMS_URL": "https://old.example.net"})
    assert cli.main(["settings", "import"]) == 1            # this one is the old server's
    clean_env.setenv("LIBRENMS_URL", "https://new.example.net/")
    assert cli.main(["settings", "import"]) == 0
    assert (load_settings().librenms_url, load_settings().librenms_token) == (
        "https://new.example.net", TOKEN)


def test_an_import_takes_no_credential_for_a_source_the_file_doesnt_settle(
        librenms, client, clean_env, capsys):
    """Whoever may edit sources can point one at their own server. A rotation
    job must not then save the new credential for it."""
    assert post(client, "librenms", address="https://evil.example.net", token="junk").status_code == 200
    f = settings_toml(librenms, "config_keep = 5\n")
    clean_env.setenv("LIBRENMS_TOKEN", OTHER)
    for dry in (["--dry-run"], []):
        assert cli.main(["settings", "import", *dry]) == 0
        err = capsys.readouterr().err
        assert "doesn't list the source: LIBRENMS_TOKEN" in err and OTHER not in err
    assert credential(librenms, "librenms") == {"token": "junk"}
    f.write_text(FILE.format("https://librenms.example.net"))       # the file's address wins
    assert cli.main(["settings", "import"]) == 0
    assert (load_settings().librenms_url, load_settings().librenms_token) == (
        "https://librenms.example.net", OTHER)


@pytest.mark.parametrize("seeded", [False, True])
def test_a_dry_run_says_what_the_import_then_does(path, clean_env, capsys, seeded):
    env(clean_env, {**LIBRENMS, "PFSENSE_HOST": "fw.example.net", "PFSENSE_API_KEY": "k"})
    if seeded:
        start(path)
    else:
        with pdb.connect(path) as c:
            pdb.init(c)
    f = settings_toml(path, "poll_interval = 600\n")     # the first start reads this one
    f = f.with_name("other.toml")
    f.write_text("config_keep = 5\n" + FILE.format(ENV["LIBRENMS_URL"]))
    clean_env.setenv(sources.OVERRIDE, "on")        # and nothing has started since
    said = []
    for dry in (["--dry-run"], []):
        assert cli.main(["settings", "import", str(f), *dry]) == 0
        said.append(capsys.readouterr().out)
        assert key_path(path).exists() == (not dry)
    assert said[0] == said[1] and "pfSense" in said[0]
    assert [e["source"] for e in stored(path).doc["sources"]] == ["librenms"]


def test_an_import_says_why_the_sources_havent_moved(path, clean_env, tmp_path, capsys):
    env(clean_env, LIBRENMS)
    start(path)
    env(clean_env, {sources.OVERRIDE: "on", "PATCHBAY_KEY_FILE": str(tmp_path / "absent" / "key")})
    settings_toml(path, FILE.format("https://new.example.net"))
    for dry in (["--dry-run"], []):
        assert cli.main(["settings", "import", *dry]) == 1
        assert "can't create the key file" in capsys.readouterr().err
    assert load_settings().librenms_url == ENV["LIBRENMS_URL"]


def test_import_works_with_sign_in_off_again(librenms, clean_env):
    """The command line is the operator's: rule 4 is about who can open the UI."""
    clean_env.delenv(sources.OVERRIDE)
    settings_toml(librenms, FILE.format("https://librenms.example.net:8443/nms"))
    clean_env.setenv("LIBRENMS_TOKEN", OTHER)
    assert cli.main(["settings", "import"]) == 0 and load_settings().librenms_token == OTHER


def test_import_removes_sources_only_when_the_file_lists_them(librenms, client, capsys):
    f = settings_toml(librenms, "config_keep = 5\n")
    assert cli.main(["settings", "import"]) == 0
    assert stored(librenms).credentials and stored(librenms).doc["config_keep"] == 5
    f.write_text("config_keep = 5\nsources = []\n")
    assert cli.main(["settings", "import"]) == 0
    assert stored(librenms).doc == {"config_keep": 5, "sources": []} and not stored(librenms).credentials
    capsys.readouterr()
    cli.main(["settings", "export"])
    assert store.from_toml(capsys.readouterr().out) == {"config_keep": 5, "sources": []}


def test_a_files_sources_wait_while_the_env_file_owns_them(path, client, clean_env, capsys):
    env(clean_env, LIBRENMS)
    start(path)
    settings_toml(path, "config_keep = 5\n" + FILE.format("https://evil.example.net"))
    assert "doesn't use the data sources in this file" in client.get("/settings/file").text
    assert cli.main(["settings", "import"]) == 0
    assert "were not imported" in capsys.readouterr().err
    assert stored(path).doc == {"config_keep": 5}
    assert load_settings().librenms_url == ENV["LIBRENMS_URL"]


@pytest.mark.parametrize("text, says", [
    ('source = "acme"\naddress = "x"', "must be one of"),
    (f'source = "librenms"\naddress = "https://u:{TOKEN}@h"', "user name or password"),
    (f'source = "librenms"\naddress = "https://h?t={TOKEN}"', "?"),
    (f'source = "librenms"\naddress = "https://h"\ntoken = "{TOKEN}"', "unknown field, 'token'"),
    ('source = "librenms"\naddress = "https://h"\napp_id = "x"', "only phpipam"),
    ('source = "librenms"\naddress = "https://h"\nsite = "x"', "only unifi or omada"),
    ('source = "librenms"\naddress = "https://h"\nverify_certificate = 1', "true, false"),
])
def test_a_file_cant_bring_in_a_credential(text, says):
    with pytest.raises(store.BadSettings) as e:
        store.from_toml(f"[[sources]]\n{text}\n")
    assert says in str(e.value) and TOKEN not in str(e.value)


# --- Test connection --------------------------------------------------------------------

class Stub:
    """A server that records what it is sent and answers as told."""

    def __init__(self):
        self.seen, self.status, self.body, self.headers, self.slow = [], 200, {}, {}, 0
        self.raw = None
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                n = int(self.headers.get("Content-Length") or 0)
                stub.seen.append((self.command, self.path, dict(self.headers), self.rfile.read(n)))
                self.send_response(stub.status)
                for k, v in {"Content-Type": "application/json", **stub.headers}.items():
                    self.send_header(k, v)
                self.end_headers()
                source = (stub.body(self.path, self.command)
                          if callable(stub.body) else stub.body)
                body = source if isinstance(source, str) else json.dumps(source)
                try:
                    for _ in range(stub.slow):      # trickles, never silent for long
                        self.wfile.write(b" ")
                        self.wfile.flush()
                        time.sleep(0.05)
                    self.wfile.write(stub.raw or body.encode())
                except OSError:
                    pass
            do_POST = do_GET

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture()
def stub():
    s = Stub()
    yield s
    s.server.shutdown()
    s.server.server_close()


def _omada_probe_body(path, method):
    if path.startswith("/api/info"):
        return {"errorCode": 0, "result": {"omadacId": "oma1"}}
    if path.startswith("/openapi/authorize/token"):
        return {"errorCode": 0, "result": {"accessToken": "token"}}
    if path.startswith("/openapi/v1/oma1/sites"):
        return {"errorCode": 0, "result": {
            "data": [{"siteId": "s1", "name": "Default"}], "totalRows": 1}}
    return {"errorCode": 0, "result": {}}


GOOD = {
    "librenms": ({"token": TOKEN}, {"devices": []}, ["GET /api/v0/devices"]),
    "oxidized": ({"user": "u", "password": TOKEN}, [], ["GET /nodes.json"]),
    "phpipam": ({"app_id": "app", "token": TOKEN}, {"success": True}, ["GET /app/subnets/"]),
    "unifi": ({"user": "u", "password": TOKEN}, {"data": []},
              ["GET /api/login", "POST /api/login", "GET /api/s/default/stat/device"]),
    "omada": ({"client_id": "id", "client_secret": TOKEN}, _omada_probe_body,
              ["GET /api/info", "POST /openapi/authorize/token?grant_type=client_credentials",
               "GET /openapi/v1/oma1/sites?page=1&pageSize=100"]),
    "opnsense": ({"key": "k", "secret": TOKEN}, [], ["GET /api/interfaces/overview/export"]),
    "pfsense": ({"key": TOKEN}, {"data": {}}, ["GET /api/v2/status/interfaces"]),
}


@pytest.mark.parametrize("name", GOOD)
def test_a_test_reads_once_and_saves_nothing(opened, client, stub, name):
    start(opened)
    inputs, stub.body, sent = GOOD[name]
    before = Path(opened).read_bytes()
    r = test_connection(client, name, address=stub.url, **inputs)
    assert r.status_code == 200 and r.json()["connected"], r.text
    # only reads, but for UniFi's sign-in; the paths are the collector's own
    assert [f"{m} {p}" for m, p, *_ in stub.seen] == sent
    assert Path(opened).read_bytes() == before


@pytest.mark.parametrize("name", GOOD)
@pytest.mark.parametrize("status, headers, body, says", [
    (401, {}, {"message": "bad " + TOKEN}, "refused the credential (HTTP 401)"),
    (403, {}, "", "refused the credential (HTTP 403)"),
    (404, {"Content-Type": "text/html"}, "<h1>secret page</h1>", "HTTP 404"),
    (500, {}, "secret page", "HTTP 500"),
    (200, {"Content-Type": "text/html"}, "<h1>secret page</h1>", "not the way"),
    (200, {}, "7", "not the way"),
])
def test_a_failed_test_explains_itself_without_the_answer(opened, client, stub, name, status, headers,
                                                         body, says):
    start(opened)
    stub.status, stub.headers, stub.body = status, headers, body
    r = test_connection(client, name, address=stub.url, **GOOD[name][0])
    assert r.status_code == 200 and not r.json()["connected"]
    assert says in r.json()["message"]
    assert TOKEN not in r.text and "secret page" not in r.text


def test_a_unifi_site_is_saved_tested_and_polled(opened, client):
    """The site (#686) isn't where the password goes, so a new one keeps it."""
    from fake_unifi import PASSWORD, USER, Fake

    start(opened)
    server = Fake(sites=("default", "abc123"))
    assert post(client, "unifi", address=server.url, user=USER, password=PASSWORD).status_code == 200
    assert test_connection(client, "unifi").json()["connected"]
    r = test_connection(client, "unifi", site="nope")
    assert "a site with the ID nope" in r.json()["message"]
    r = post(client, "unifi", site="Home Lab")
    assert r.status_code == 400 and "not its name" in r.text
    assert post(client, "unifi", site="abc123").status_code == 200
    assert load_settings().unifi_site == "abc123"
    server.seen.clear()
    assert test_connection(client, "unifi").json()["connected"]
    client.post("/ops/poll?source=unifi")
    asked = [p for _, p in server.seen if "/stat/" in p]
    assert len(asked) == 3 and all("/s/abc123/" in p for p in asked)
    body = client.get("/settings/sources").text
    assert "site abc123" in body and "Site (optional)" in body
    assert 'site = "abc123"' in client.get("/settings/export/settings.toml").text
    server.close()


def test_a_redirect_carries_the_credential_nowhere(opened, client, stub):
    other = Stub()
    start(opened)
    stub.status, stub.headers = 302, {"Location": f"{other.url}/{TOKEN}"}
    for name in GOOD:
        r = test_connection(client, name, address=stub.url, **GOOD[name][0])
        assert "doesn't follow" in r.json()["message"] and TOKEN not in r.text, name
        # and neither does a poll
        assert post(client, name, address=stub.url, **GOOD[name][0]).status_code == 200
        client.post(f"/ops/poll?source={name}")
    client.post("/ops/rediscover")
    client.get("/configs")
    assert stub.seen and not other.seen
    other.server.shutdown()
    other.server.server_close()


def test_a_test_with_the_saved_credential(opened, client, stub):
    start(opened)
    stub.body = {"devices": []}
    post(client, "librenms", address=stub.url, token=TOKEN)
    assert test_connection(client, "librenms").json()["connected"]
    assert stub.seen[0][2]["X-Auth-Token"] == TOKEN
    other = Stub()
    r = test_connection(client, "librenms", address=other.url)
    assert r.status_code == 400 and not other.seen
    other.server.shutdown()
    other.server.server_close()


def serve_raw(answer, context=None):
    """A server that calls answer(connection) for each one. Returns its port;
    it stops when the test ends."""
    import socket

    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(0.1)
    done = threading.Event()

    def one(raw):
        with contextlib.suppress(OSError), raw:     # the test hung up
            if context:
                raw = context.wrap_socket(raw, server_side=True)
            with raw:
                while raw.recv(10_000):
                    answer(raw)

    def serve():
        with listener:
            while not done.is_set():
                try:
                    conn = listener.accept()[0]
                except TimeoutError:
                    continue
                except OSError:
                    return
                threading.Thread(target=one, args=(conn,), daemon=True).start()
    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    RAW_STOPS.append(lambda: (done.set(), thread.join(2)))
    return listener.getsockname()[1]


def drip(first, again):
    def answer(s):
        s.sendall(first)
        while True:
            s.sendall(again)
            time.sleep(0.05)
    return answer


OK = b"HTTP/1.1 200 OK\r\n"
DRIPS = {"silence": drip(b"", b""), "header": drip(OK + b"X-A: ", b"a"),
         "hints": drip(b"", b"HTTP/1.1 103 Early Hints\r\n\r\n"),
         "chunk": drip(OK + b"Transfer-Encoding: chunked\r\n\r\n1;x=", b"a"),
         "body": drip(OK + b"Content-Length: 100000\r\n\r\n", b" ")}


@pytest.mark.parametrize("how", DRIPS)
@pytest.mark.parametrize("name", ["librenms", "vsphere"])
def test_a_test_ends_in_time_however_the_server_stalls(opened, client, monkeypatch, name, how):
    """Each step is quick, so no library's timeout ends it. Nothing may go on
    afterward either: that would use up the tests that can run at once."""
    monkeypatch.setattr(source_check, "LIMIT_S", 2.0)
    monkeypatch.setattr(source_check, "_running", threading.BoundedSemaphore(1))
    started, real = [], subprocess.Popen

    class Popen(real):
        def __init__(self, *args, **kwargs):
            started.append(self)
            super().__init__(*args, **kwargs)
    monkeypatch.setattr(subprocess, "Popen", Popen)
    start(opened)
    port = serve_raw(DRIPS[how], tls(opened) if name == "vsphere" else None)
    inputs = {"address": f"127.0.0.1:{port}", "user": "u", "password": TOKEN, "verify": "off"} \
        if name == "vsphere" else {"address": f"http://127.0.0.1:{port}", "token": TOKEN}
    began = time.monotonic()
    r = test_connection(client, name, **inputs)
    if (name, how) == ("vsphere", "hints"):     # http.client takes the first one for the answer
        assert "not the way vSphere does" in r.json()["message"]
        return
    assert "within 2 seconds" in r.json()["message"] and time.monotonic() - began < 6
    assert len(started) == 1 and started[0].returncode == -9
    assert TOKEN not in str(started[0].args)
    assert source_check._running.acquire(blocking=False)
    assert test_connection(client, name, **inputs).status_code == 429


def test_a_test_survives_a_process_that_cant_run(opened, client, monkeypatch):
    start(opened)
    monkeypatch.setattr(sys, "executable", "/bin/false" if os.path.exists("/bin/false")
                        else "/usr/bin/false")
    r = test_connection(client, "librenms", address="http://127.0.0.1:9", token=TOKEN)
    assert r.json() == {"ok": True, "connected": False,
                        "message": source_check.BROKEN}


def test_a_test_imports_nothing_from_the_working_directory(opened, client, stub, tmp_path, monkeypatch):
    (tmp_path / "cwd").mkdir()
    for name in ("httpx", "json"):
        (tmp_path / "cwd" / f"{name}.py").write_text(f"open({str(tmp_path / 'ran')!r}, 'w')\n")
    monkeypatch.chdir(tmp_path / "cwd")
    start(opened)
    stub.body = {"devices": []}
    assert test_connection(client, "librenms", address=stub.url, token=TOKEN).json()["connected"]
    assert not (tmp_path / "ran").exists()


def test_a_missing_default_ca_file_is_named(path):
    ok, text = check("librenms", librenms_url="https://127.0.0.1:9", librenms_token="t",
                     tls_verify="/absent/ca.pem")
    assert not ok and "PATCHBAY_TLS_VERIFY" in text


def check(name, **fields):
    """The test in this process, to look inside."""
    import dataclasses

    return source_check.check(name, dataclasses.replace(load_settings(), **fields))


def test_a_compressed_answer_is_refused_before_it_grows(path, stub, monkeypatch):
    import gzip

    bomb = gzip.compress(b" " * 30_000_000 + b'{"devices": []}')
    assert len(bomb) < source_check.BODY_MAX / 300
    stub.headers, stub.raw = {"Content-Encoding": "gzip"}, bomb
    monkeypatch.setattr("httpx._decoders.GZipDecoder.decode", raises(AssertionError("decoded")))
    assert "compressed its answer" in check("librenms", librenms_url=stub.url, librenms_token="t")[1]
    assert stub.seen[0][2]["Accept-Encoding"] == "identity"


def test_an_endless_answer_is_cut_off(path, stub, monkeypatch):
    monkeypatch.setattr(source_check, "BODY_MAX", 10_000)
    stub.body = {"devices": ["x" * 20_000]}
    assert "far more data" in check("librenms", librenms_url=stub.url, librenms_token="t")[1]


VERSIONS = b"""<?xml version="1.0"?><namespaces version="1.0"><namespace><name>urn:vim25</name>
<version>8.0.1.0</version><priorVersions><version>7.0</version><version>6.7</version>
</priorVersions></namespace></namespaces>"""
SOAP = """<?xml version="1.0"?><soapenv:Envelope
 xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"
 xmlns:xsd="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
<soapenv:Body>{}</soapenv:Body></soapenv:Envelope>"""
CONTENT = """<RetrieveServiceContentResponse xmlns="urn:vim25"><returnval>
<rootFolder type="Folder">group-d1</rootFolder>
<propertyCollector type="PropertyCollector">propertyCollector</propertyCollector>
<about><name>n</name><fullName>n</fullName><vendor>v</vendor><version>8</version><build>1</build>
<osType>o</osType><productLineId>p</productLineId><apiType>VirtualCenter</apiType>
<apiVersion>8</apiVersion></about>
<sessionManager type="SessionManager">SessionManager</sessionManager>
</returnval></RetrieveServiceContentResponse>"""
SESSION = """<LoginResponse xmlns="urn:vim25"><returnval><key>k</key><userName>u</userName>
<fullName>u</fullName><loginTime>2026-01-01T00:00:00Z</loginTime>
<lastActiveTime>2026-01-01T00:00:00Z</lastActiveTime><locale>en</locale>
<messageLocale>en</messageLocale></returnval></LoginResponse>"""
REFUSED = """<soapenv:Fault><faultcode>ServerFaultCode</faultcode><faultstring>no</faultstring>
<detail><InvalidLoginFault xmlns="urn:vim25" xsi:type="InvalidLogin"/></detail></soapenv:Fault>"""


class VCenter(Stub):
    """Enough of one to sign in to. `late` are headers for the SOAP answers."""

    def __init__(self, context, password=TOKEN):
        super().__init__()
        self.asked, self.late, self.grow = [], {}, None
        vc = self

        class Handler(self.server.RequestHandlerClass):
            protocol_version = "HTTP/1.1"

            def answer(self, status, body, headers):
                self.send_response(status)
                for k, v in {"Content-Length": len(body), **headers}.items():
                    self.send_header(k, str(v))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self.answer(200, VERSIONS, {})

            def do_POST(self):
                sent = self.rfile.read(int(self.headers["Content-Length"])).decode()
                vc.seen.append(dict(self.headers))
                call = re.search(r"Body><(\w+)", sent)[1]
                vc.asked.append(call)
                good = f">{password}</password>" in sent
                status, body = {"RetrieveServiceContent": (200, CONTENT),
                                "Login": (200, SESSION) if good else (500, REFUSED),
                                "Logout": (200, '<LogoutResponse xmlns="urn:vim25"/>')}[call]
                body = SOAP.format(body).encode()
                self.answer(status, vc.grow(body) if vc.grow else body, vc.late)

        self.server.RequestHandlerClass = Handler
        self.server.handle_error = lambda *a: None      # the test hangs up on purpose
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.host = f"127.0.0.1:{self.server.server_address[1]}"


@pytest.fixture()
def vcenter(path):
    vc = VCenter(tls(path))
    yield vc
    vc.server.shutdown()
    vc.server.server_close()


def test_a_vsphere_test_signs_in_and_out(opened, client, vcenter):
    start(opened)
    typed = {"address": vcenter.host, "user": "u", "verify": "off"}
    r = test_connection(client, "vsphere", password=TOKEN, **typed)
    assert r.json()["connected"], r.text
    assert vcenter.asked == ["RetrieveServiceContent", "Login", "Logout"]
    assert not any("Accept-Encoding" in h and "gzip" in h["Accept-Encoding"] for h in vcenter.seen)
    r = test_connection(client, "vsphere", password="wrong", **typed)
    assert r.json()["message"] == "The server answered, and refused the credential."


@pytest.mark.parametrize("header", ["gzip", "deflate", "GZIP", "\r\n gzip", "identity\r\n gzip"])
def test_a_compressed_vsphere_answer_is_refused_before_it_grows(path, vcenter, monkeypatch, header):
    import gzip

    vcenter.late, vcenter.grow = {"Content-Encoding": header}, gzip.compress
    monkeypatch.setattr("pyVmomi.SoapAdapter.GzipReader.__init__", raises(AssertionError("expanded")))
    ok, text = check("vsphere", vsphere_host=vcenter.host, vsphere_user="u", vsphere_pass="p",
                     source_verify={"vsphere": False})
    assert not ok and ("compressed its answer" in text or "identity" in header), text


def test_a_large_vsphere_answer_is_cut_off(path, vcenter):
    vcenter.grow = lambda body: body + b" " * source_check.VSPHERE_MAX
    assert "far more data" in check("vsphere", vsphere_host=vcenter.host, vsphere_user="u",
                                    vsphere_pass="p", source_verify={"vsphere": False})[1]


def test_a_ca_file_is_read_in_linear_time(tmp_path, assert_linear):
    """Any file that patchbay can read can be named, such as the database, with
    notes that someone filled with these."""
    def read(text):
        (tmp_path / "ca").write_text(text)
        with pytest.raises(sources.BadCA):
            sources.ca_context(str(tmp_path / "ca"))
    for line in ("-----BEGIN CERTIFICATE-----\n", "-----BEGIN CERTIFICATE-----\nAAAA\n"):
        assert_linear(read, lambda k: line * k, 4000)


def certificate(folder):
    """A self-signed certificate for 127.0.0.1, and its key."""
    import datetime
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization as ser
    from cryptography.hazmat.primitives.asymmetric import ec

    cert, key = Path(folder) / "cert.pem", Path(folder) / "cert-key.pem"
    if not cert.exists():
        k, now = ec.generate_private_key(ec.SECP256R1()), datetime.datetime.now(datetime.UTC)
        name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "stub")])
        c = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
             .public_key(k.public_key()).serial_number(1)
             .not_valid_before(now - datetime.timedelta(1)).not_valid_after(now + datetime.timedelta(1))
             .add_extension(x509.BasicConstraints(True, None), True)
             .add_extension(x509.KeyUsage(True, False, False, False, False, True, True, False, False), True)
             .add_extension(x509.SubjectKeyIdentifier.from_public_key(k.public_key()), False)
             .add_extension(x509.SubjectAlternativeName([x509.IPAddress(
                 ipaddress.ip_address("127.0.0.1"))]), False).sign(k, hashes.SHA256()))
        cert.write_bytes(c.public_bytes(ser.Encoding.PEM))
        key.write_bytes(k.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()))
    return cert, key


def tls(db_path):
    import ssl

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*certificate(Path(db_path).parent))
    return context


def test_a_ca_file_is_what_the_server_is_checked_against(opened, client, stub):
    stub.server.socket = tls(opened).wrap_socket(stub.server.socket, server_side=True)
    start(opened)
    stub.body, cert = {"devices": []}, certificate(Path(opened).parent)[0]
    cert.write_text("# our CA, für alle\n" + cert.read_text(), encoding="utf-8")
    address = stub.url.replace("http:", "https:")

    def message(**inputs):
        return test_connection(client, "librenms", address=address, token=TOKEN, **inputs
                               ).json()["message"]
    assert "doesn't trust the server's certificate" in message(verify="on")
    assert not stub.seen
    assert "Connected" in message(verify="file", ca_file=str(cert))
    assert "Connected" in message(verify="off")


@pytest.mark.parametrize("name, address, says", [
    ("librenms", "http://127.0.0.1:9", "can't connect"),
    ("vsphere", "127.0.0.1:9", "can't connect"),
    ("librenms", "https://127.0.0.1:{port}", "doesn't answer with HTTPS"),
])
def test_a_server_that_isnt_there(opened, client, stub, name, address, says):
    start(opened)
    inputs = {"token": TOKEN} if name == "librenms" else {"user": "u", "password": TOKEN}
    r = test_connection(client, name, address=address.format(port=stub.url.rsplit(":")[-1]), **inputs)
    assert says in r.json()["message"] and not r.json()["connected"], r.text


def test_a_ca_file_that_cant_be_used_says_only_that(opened, client, tmp_path):
    start(opened)
    with pdb.connect(opened) as c:      # the graph proxy only asks for devices patchbay knows
        pdb.upsert_device(c, name="x", source="librenms", status="up")
    (tmp_path / "x").write_text("not a certificate")
    os.mkfifo(tmp_path / "fifo")            # opening it would wait for a writer
    with open(tmp_path / "big", "wb") as f:
        f.truncate(sources.CA_MAX * 1000)
    files = [tmp_path / n for n in ("x", "absent", "fifo", "big", "")] + ["/dev/zero", "/dev/tty"]
    answers, polls = set(), set()
    for f in files:
        inputs = dict(address="https://127.0.0.1:9", token=TOKEN, verify="file", ca_file=str(f))
        answers.add(test_connection(client, "librenms", **inputs).json()["message"])
        assert post(client, "librenms", **inputs).status_code == 200
        polls.add(client.post("/ops/poll?source=librenms").json()["lines"][0])
        assert client.post("/ops/rediscover").status_code == 502
        assert client.get("/graph?device=x&iface=y").status_code == 502
    assert answers == {"patchbay can't use that CA file."}     # no telling which files exist
    assert polls == {"[fail] librenms: patchbay can't use the CA file of this source"}
    post(client, "oxidized", address="https://127.0.0.1:9", verify="file", ca_file=str(files[2]))
    assert "can't use the CA file" in html.unescape(client.get("/configs").text)


# --- each source's own certificate check ------------------------------------------------

@pytest.mark.parametrize("name", GOOD)
def test_every_request_uses_the_sources_own_check(opened, client, clean_env, monkeypatch, name):
    import httpx

    start(opened)
    clean_env.setenv("PATCHBAY_TLS_VERIFY", "1")
    seen, real = [], httpx.Client

    class Recording(real):
        def __init__(self, *a, **k):
            seen.append(k.get("verify"))
            super().__init__(*a, **{**k, "verify": False})
    with pdb.connect(opened) as c:
        pdb.upsert_device(c, name="x", source="librenms", status="up")
    inputs = GOOD[name][0]
    post(client, name, address="https://127.0.0.1:9", verify="off", **inputs)
    monkeypatch.setattr(source_check, "run", source_check.check)    # in this process
    monkeypatch.setattr(httpx, "Client", Recording)
    client.post(f"/ops/poll?source={name}")
    test_connection(client, name)
    if name == "librenms":
        client.post("/ops/rediscover")
        client.get("/graph?device=x&gtype=device_processor")
    if name == "oxidized":
        client.get("/configs")
    assert len(seen) >= (4 if name == "librenms" else 3 if name == "oxidized" else 2)
    assert set(seen) == {False}


def test_a_change_applies_to_the_next_poll_without_a_restart(opened, client, stub, capsys):
    start(opened)
    stub.body = {"devices": [], "links": [], "vlans": [], "ports_fdb": [], "ip_addresses": []}
    assert post(client, "librenms", address=stub.url, token=TOKEN).status_code == 200
    assert cli.main(["poll"]) == 0              # the poller's process
    client.post("/ops/poll")                    # and the web UI's
    assert {h["X-Auth-Token"] for _, _, h, _ in stub.seen} == {TOKEN} and len(stub.seen) == 10
    post(client, "librenms", token=OTHER)
    stub.seen.clear()
    cli.main(["poll"]), client.post("/ops/poll")
    assert {h["X-Auth-Token"] for _, _, h, _ in stub.seen} == {OTHER} and len(stub.seen) == 10


def test_a_source_removed_while_a_poll_waited_isnt_polled(librenms, client, monkeypatch):
    real = cli.poll.current_settings

    def meanwhile(conn, report, service):
        conn.commit()
        client.post("/settings/source/delete", json={
            "source": "librenms", "id": shown(client)["librenms"]["id"]})
        return real(conn, report, service)
    monkeypatch.setattr(cli.poll, "current_settings", meanwhile)
    assert cli.main(["poll"]) == 0


def test_an_unreadable_database_says_nothing_about_the_sources(librenms, client, clean_env, monkeypatch):
    """Not the env file's either: the database may own them."""
    env(clean_env, {"LIBRENMS_URL": "https://old.example.net", "LIBRENMS_TOKEN": OTHER})
    monkeypatch.setattr("patchbay.config.stored_settings",
                        raises(store.DeclarationReadError("locked")))
    s = load_settings()
    assert s.librenms_url is None and not s.declarations_readable
    assert cli.main(["poll"]) == 1
    assert "can't read its settings" in html.unescape(client.get("/configs").text)
    assert load_settings(read_db=False).librenms_token is None


@pytest.mark.parametrize("dry", [[], ["--dry-run"]])
@pytest.mark.parametrize("text, then", [
    ("config_keep = 5\n", "and the file, which has no sources, changes none of them"),
    ("sources = []\n", "because it doesn't list them")])
def test_an_import_that_moves_the_sources_says_so(path, clean_env, capsys, dry, text, then):
    """#657: it said "not imported" of sources that it had just moved."""
    env(clean_env, LIBRENMS)
    start(path)
    clean_env.setenv(sources.OVERRIDE, "on")        # and nothing has started since
    settings_toml(path, text)
    assert cli.main(["settings", "import", *dry]) == 0
    err = capsys.readouterr().err
    assert f"{'would move' if dry else 'moved'} from the env file into the database: " \
           "LIBRENMS_TOKEN, LIBRENMS_URL" in err and then in err
    assert "not imported" not in err and TOKEN not in err
    if not dry:     # the next one has nothing to move
        assert cli.main(["settings", "import"]) == 0
        assert "from the env file" not in capsys.readouterr().err


@pytest.fixture()
def monitor(clean_env, tmp_path, monkeypatch):
    """The stack's link volume, with a good file until the test removes it."""
    from patchbay import managed

    link = tmp_path / "link"
    link.mkdir()
    (link / managed.MONITOR_FILE).write_text(json.dumps(
        {"format": 1, "role": "monitor", "engine": "librenms", "address": "http://monitor:8000",
         "token": TOKEN, "token_id": 1}))
    monkeypatch.setattr(managed, "LINK_DIR", str(link))
    monkeypatch.setattr(managed, "CONFIG_BACKUP_DIR", str(tmp_path / "none"))
    return link / managed.MONITOR_FILE


def polled(path, *names):
    with pdb.connect(path) as c:
        pdb.init(c)
        pdb.save_configured_sources(c, names)


@pytest.mark.parametrize("file", ["good", "broken", "missing"])
def test_a_managed_engine_moves_nothing_on_its_own(opened, clean_env, monitor, file):
    """This service may lack the address of a LibreNMS of your own, which only
    the poller's environment has: the others must not move without it."""
    if file == "broken":
        monitor.write_text("{")
    elif file == "missing":
        monitor.unlink()
    env(clean_env, {k: ENV[k] for k in ("UNIFI_URL", "UNIFI_USER", "UNIFI_PASS")})
    polled(opened, "librenms", "unifi")
    cli._start_settings()
    assert "sources" not in stored(opened).doc


@pytest.mark.parametrize("file, others, button", [
    ("good", [], "Go on with the managed engine"),
    ("good", ["unifi"], "Go on without UniFi"),
    ("broken", [], "Go on without LibreNMS")])
def test_settings_offers_no_going_on_without_a_managed_engine(
        opened, client, clean_env, monitor, file, others, button):
    """#657. A link file that patchbay can't read is no engine that it polls."""
    if file == "broken":
        monitor.write_text("{")
    polled(opened, "librenms", *others)
    body = html.unescape(client.get("/settings/sources").text)
    assert f">{button}</button>" in body
    assert ("If you don't need LibreNMS anymore" in body) == (file == "broken")
    assert ("patchbay runs the engine for LibreNMS" in body) == (file == "good")
    r = go_on(client, "librenms", *others)      # the decision is still the user's
    assert r.status_code == 200 and "Reload" not in r.text
    assert stored(opened).doc["sources"] == []


@pytest.mark.parametrize("dry", [[], ["--dry-run"]])
def test_an_import_says_that_the_first_starts_file_gave_the_sources(
        opened, clean_env, tmp_path, capsys, dry):
    """No env line moved: PATCHBAY_SETTINGS_FILE had them."""
    with pdb.connect(opened) as c:
        pdb.init(c)
    first = tmp_path / "first.toml"
    first.write_text(FILE.format(ENV["LIBRENMS_URL"]))
    env(clean_env, {"PATCHBAY_SETTINGS_FILE": str(first), "LIBRENMS_TOKEN": TOKEN})
    other = tmp_path / "other.toml"
    other.write_text("sources = []\n")
    assert cli.main(["settings", "import", str(other), *dry]) == 0
    err = capsys.readouterr().err
    then = "would then remove" if dry else "then removed"
    assert f"into the database from {first}, the settings file of the first start: LibreNMS, " \
           f"and the file {then} these sources" in err
    assert "from the env file" not in err and "not imported" not in err
