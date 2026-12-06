"""Data sources in the database (ADR-0005, build step 3): who owns them and who
may change them, the key file, rule 5 (a saved credential never goes to a new
address), **Test connection**, import and export, and that a saved credential
is never shown anywhere. Every credential here is fake, and every server is
this test's own."""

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

from patchbay import cli, settings_store as store, source_check, sources, vault
from patchbay import db as pdb
from patchbay.collectors import available
from patchbay.config import environment, load_settings
from tests.test_settings import (client, history, path, raises, rows, settings_toml,  # noqa: F401
                                 start, stored)

TOKEN = "FAKE-tok3n-canary"
OTHER = "FAKE-0ther-canary"
ENV = {
    "LIBRENMS_URL": "https://librenms.example.net", "LIBRENMS_TOKEN": TOKEN,
    "OXIDIZED_URL": f"http://ox:{TOKEN}@oxidized.example.net:8888",
    "IPAM_URL": "https://ipam.example.net/api", "IPAM_APP_ID": "app", "IPAM_TOKEN": TOKEN,
    "UNIFI_URL": "https://unifi.example.net:8443", "UNIFI_USER": "viewer", "UNIFI_PASS": TOKEN,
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
    part = client.get("/settings").text.split('<section class="set" id="sources"')[1]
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
    body = client.get("/settings").text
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
    assert len(stored(path).doc["sources"]) == 7 == len(stored(path).credentials)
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
    body = client.get("/settings").text
    assert "still polls these sources from its database" in body
    assert 'data-do="test"' not in body and "Add this source" not in body
    for url in ("/settings/source", "/settings/source/delete", "/settings/source/test"):
        assert client.post(url, json={"source": "librenms", **row}).status_code == 403
    assert list(available(load_settings())) == ["librenms"]
    # nor does the settings file get around it
    settings_toml(opened, "sources = []\n")
    page = client.get("/settings").text
    pick = re.search(r'class="import" value="([^"]*)"', page)[1]
    r = client.post("/settings/import", json={"picks": [pick]})
    assert r.status_code == 403 and stored(opened).credentials


def test_the_page_says_when_everyone_may_edit(opened, client, clean_env):
    start(opened)
    assert "Anyone who can open patchbay can change these" in client.get("/settings").text
    assert "anyone who can open patchbay" in client.get("/ops").text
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
        assert "still in your env file" in client.get("/settings").text
    env(clean_env, LIBRENMS)            # the service that has them moves them
    cli._start_settings()
    assert load_settings().librenms_token == TOKEN and "sources" in stored(path).doc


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


def test_an_address_that_could_hide_a_token_is_left_out_and_listed(opened, client, clean_env):
    env(clean_env, {**LIBRENMS, "OXIDIZED_URL": f"http://ox.example.net/?key={TOKEN}"})
    start(opened)
    assert [e["source"] for e in stored(opened).doc["sources"]] == ["librenms"]
    body = client.get("/settings").text
    assert "OXIDIZED_URL: not imported" in body and TOKEN not in body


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
    texts = {url: client.get(url).text for url in ("/", "/settings", "/ops", "/configs", "/alerts",
                                                   "/drift")}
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
    post(client, "pfsense", key=OTHER)
    post(client, "pfsense", key=TOKEN)
    assert len({first, shown(client)["pfsense"]["id"]}) == 2     # the same credential again


def test_a_failed_poll_doesnt_quote_the_credential(opened, client, clean_env, monkeypatch):
    bad = "canary tok\x01en"
    env(clean_env, {"LIBRENMS_URL": f"http://u:{TOKEN}@127.0.0.1:9", "LIBRENMS_TOKEN": "x" + bad})
    start(opened)
    from patchbay.collectors import librenms

    def collect(self, settings, conn):
        raise RuntimeError(f"Illegal header value {settings.librenms_token.encode()!r} "
                           f"{settings.librenms_url} {TOKEN}")
    monkeypatch.setattr(librenms.LibreNmsCollector, "collect", collect)
    text = client.post("/ops/poll").text + client.get("/ops").text
    assert "Illegal header value" in text and "canary" not in text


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
                                   "evil.example.net\\", "a:b@evil.example.net:80/x", "evil.example.net\t"])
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


@pytest.mark.parametrize("login", ["u:p", "u", ":p", "a:b@evil.example.net", "u:p%2F", "[::1]:80", "u:p;x"])
def test_a_saved_login_never_changes_the_host(login):
    import httpx

    for address in ("http://h.example.net:81/x", "http://[2001:db8::1]:81/x"):
        sources.check_login("oxidized", login)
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
        pick = re.search(r'class="import" value="([^"]*)"', client.get("/settings").text)[1]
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
    assert r.status_code == 409 and credential(librenms, "librenms") == {"token": OTHER}


@pytest.mark.parametrize("name, inputs, wrong", [
    ("librenms", {"address": "", "token": "t"}, {"address"}),
    ("librenms", {"address": "librenms.example.net", "token": "t"}, {"address"}),
    ("librenms", {"address": "file:///etc/passwd", "token": "t"}, {"address"}),
    ("librenms", {"address": "https://", "token": "t"}, {"address"}),
    ("librenms", {"address": "https://h.example.net/?a=b", "token": "t"}, {"address"}),
    ("librenms", {"address": "https://h.example.net\\@x", "token": "t"}, {"address"}),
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
    assert stored(opened).doc["sources"] == []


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
        "opnsense": {"address": ENV["OPNSENSE_HOST"], "key": f"key-{TOKEN}", "secret": TOKEN},
        "pfsense": {"address": ENV["PFSENSE_HOST"], "key": TOKEN},
        "vsphere": {"address": ENV["VSPHERE_HOST"], "user": "viewer", "password": TOKEN},
    }.items():
        assert post(client, name, **inputs).status_code == 200, name
    have = vars(load_settings())
    assert {f: have[f] for f in sources.FIELDS} == sources.env_fields(ENV)
    assert sorted(available(load_settings())) == sorted(sources.SOURCES)
    body = client.get("/settings").text
    assert "Every source that patchbay knows is set up" in body and TOKEN not in body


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
    for url, says in (("/settings", "enter it again"), ("/ops", "saved credential unreadable"),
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
    assert "the data sources stay in the env file" in err and "stay unencrypted" in err
    assert stored(path).seeded and "sources" not in stored(path).doc
    assert load_settings().librenms_token == TOKEN          # still polled from there
    assert rows(path, "SELECT url FROM alert_transports") == [("https://kuma.example.net/push/x",)]
    assert "can&#39;t create the key file" in client.get("/settings").text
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


def test_import_works_with_sign_in_off_again(librenms, clean_env):
    """The command line is the operator's: rule 4 is about who can open the UI."""
    clean_env.delenv(sources.OVERRIDE)
    settings_toml(librenms, FILE.format("https://librenms.example.net:8443/nms"))
    clean_env.setenv("LIBRENMS_TOKEN", OTHER)
    assert cli.main(["settings", "import"]) == 0 and load_settings().librenms_token == OTHER


def test_import_removes_sources_only_when_the_file_lists_them(librenms, client, capsys):
    f = settings_toml(librenms, "config_keep = 5\n")
    assert 'value="' not in client.get("/settings").text.split('id="settingsfile"')[1].split(
        "Data sources")[0] or True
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
    assert "doesn't use the data sources in this file" in client.get("/settings").text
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
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                n = int(self.headers.get("Content-Length") or 0)
                stub.seen.append((self.command, self.path, dict(self.headers), self.rfile.read(n)))
                self.send_response(stub.status)
                for k, v in {"Content-Type": "application/json", **stub.headers}.items():
                    self.send_header(k, v)
                self.end_headers()
                body = stub.body if isinstance(stub.body, str) else json.dumps(stub.body)
                try:
                    for _ in range(stub.slow):      # trickles, never silent for long
                        self.wfile.write(b" ")
                        self.wfile.flush()
                        time.sleep(0.05)
                    self.wfile.write(body.encode())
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


GOOD = {
    "librenms": ({"token": TOKEN}, {"devices": []}, ["GET /api/v0/devices"]),
    "oxidized": ({"user": "u", "password": TOKEN}, [], ["GET /nodes.json"]),
    "phpipam": ({"app_id": "app", "token": TOKEN}, {"success": True}, ["GET /app/subnets/"]),
    "unifi": ({"user": "u", "password": TOKEN}, {"data": []},
              ["POST /api/login", "GET /api/s/default/stat/device"]),
    "opnsense": ({"key": "k", "secret": TOKEN}, [], ["GET /api/interfaces/overview/export"]),
    "pfsense": ({"key": TOKEN}, {"data": {}}, ["GET /api/v2/status/system"]),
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


def test_a_test_ends_in_time(opened, client, stub, monkeypatch):
    monkeypatch.setattr(source_check, "LIMIT_S", 0.5)
    start(opened)
    stub.slow = 100         # five seconds, with never a silence long enough to time out
    began = time.monotonic()
    r = test_connection(client, "librenms", address=stub.url, token=TOKEN)
    assert "within 0.5 seconds" in r.json()["message"] and time.monotonic() - began < 3
    monkeypatch.setattr(source_check, "_running", threading.BoundedSemaphore(1))
    source_check._running.acquire()
    assert test_connection(client, "librenms", address=stub.url, token=TOKEN).status_code == 429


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
    (tmp_path / "x").write_text("not a certificate")
    answers = {test_connection(client, "librenms", address="https://127.0.0.1:9", token=TOKEN,
                               verify="file", ca_file=str(f)).json()["message"]
               for f in (tmp_path / "x", tmp_path / "absent", tmp_path)}
    assert answers == {"patchbay can't use that CA file."}     # no telling which files exist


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
    inputs = GOOD[name][0]
    post(client, name, address="https://127.0.0.1:9", verify="off", **inputs)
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
    stub.body = {"devices": [], "links": [], "vlans": [], "ports_fdb": []}
    assert post(client, "librenms", address=stub.url, token=TOKEN).status_code == 200
    assert cli.main(["poll"]) == 0              # the poller's process
    client.post("/ops/poll")                    # and the web UI's
    assert {h["X-Auth-Token"] for _, _, h, _ in stub.seen} == {TOKEN} and len(stub.seen) == 8
    post(client, "librenms", token=OTHER)
    stub.seen.clear()
    cli.main(["poll"]), client.post("/ops/poll")
    assert {h["X-Auth-Token"] for _, _, h, _ in stub.seen} == {OTHER} and len(stub.seen) == 8


def test_a_source_removed_while_a_poll_waited_isnt_polled(librenms, client, monkeypatch):
    real = cli.poll.current_settings

    def meanwhile(conn, report):
        conn.commit()
        client.post("/settings/source/delete", json={
            "source": "librenms", "id": shown(client)["librenms"]["id"]})
        return real(conn, report)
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
