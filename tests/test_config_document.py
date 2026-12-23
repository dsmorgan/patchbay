"""What db.save_config stores: secrets stamped, and nothing twice (#643)."""
from __future__ import annotations

import json

import pytest

from patchbay import attention, config_document, config_view, db, redact
from patchbay.collectors import opnsense
from patchbay.config import load_settings

KEY = b"k" * 32
S = "Sekret-7f3a"


@pytest.mark.parametrize("document", [
    {"admin": {"password": S}},
    {"auth": {"servers": [{"address": S}, [S]]}},
    {"tokens": [S, S + "b"]},
    {"api_keys": {S + "1234567890": {"owner": "bob"}}},
    {"name": "password", "value": S},
    [{"value": [S], "key": "psk"}],
    {"options": [{"option": "wifi_psk", "data": {"v": S}}]},
    {"name": "tsig", "key": S, "content": "x"},
    ["password", S],
    ["--password", S, "--user", "bob"],
    {"args": f"psk={S} mode=ap"},
    {"note": f"-----BEGIN PRIVATE KEY-----\n{S}\n-----END PRIVATE KEY-----"},
    {"url": f"https://bob:{S}@h.example.net/x"},
    {"extra": json.dumps({"password": S})},
    json.dumps({"password": S}),
    f"psk: {S}", f"psk = '{S}' # {S[:0]}note", f"psk: |\n  {S}\n  {S}\nhost: a",
    f"tokens:\n- {S}\n- {S}\nhost: a", f"- name: psk\n  value: {S}\n- name: mtu\n  value: 1500",
    f"value: {S}\nname: psk", f'<option name="psk" value="{S}"/>',
    f"<o><name>psk</name><value>{S}</value></o>", f"<o>\n<name>psk</name>\n<value>{S}</value>\n</o>",
    f'{{"name": "psk", "value": "{S}"}}\n{{"mtu": 1500}}', f"<o><psk>{S}</psk></o>",
    f"username bob password {S}", f"enable secret 5 $1$ab$ {S}", f"psk='a''{S}'",
    f"-----BEGIN RSA PRIVATE KEY-----\n{S}\n-----END RSA PRIVATE KEY-----\nhostname a",
    f"-----BEGIN RSA PRIVATE KEY-----\n{S}",
    # several labels, and digits inside a name
    {"key": "password", "type": "string", "value": S},
    {"name": "x", "key": "wpa2_psk", "type": "text", "content": S},
    {"name": "wpa2_psk", "is": S, "mtu": 1500}, {"id": "snmpv3_auth_password", "value": S},
    {"title": "API key (prod)", "setting": S}, ["wpa2_psk", S], ["set", "password", "5", S],
    f"- name: wpa2_psk\n  value: {S}", f'<option name="wpa2_psk" value="{S}"/>',
    f"<o>\n<name>wpa2_psk</name>\n<value>\n{S}\n</value>\n</o>",
    f"- value: |\n    {S}\n  type: x\n  name: wpa2_psk\n- name: mtu",
    f"wpa2_psk: {S}", f"API key (prod): {S}",
    # a value in more than one line
    f"psk: | # the lab's\n  {S}\nhost: a", f"psk: !!str |\n  {S}\nhost: a",
    f"psk: &x\n  {S}\nhost: a", f"tokens: [a,\n{S},\n{S}\n]\nhost: a",
    f'psk: "a\n{S}\nb"\nhost: a', f'psk = """\n{S}\n"""\nhost = 1',
    f"psk = <<EOF\n{S}\nEOF\nhost = 1", f"psk = a \\\n{S}\nhost = 1",
    f"tls {{\n  a {S}\n}}\nhost a", f"- tokens:\n  - {S}\n  - {S}\n- host: a",
    f"auth:\n\n  user: {S}\n\n  b: {S}\nhost: a", f"name: psk\nvalue: '\n{S}\n'\n",
    # several values in one line
    f'tokens = "a", "{S}"', f"psk = 'a' '{S}'", f"{{mtu: 1, tokens: ['a', '{S}'], x: {S}}}",
], ids=lambda d: repr(d)[:60])
def test_a_secret_is_stamped_and_a_changed_one_shows(document):
    text = config_document.prepare(document, KEY)
    assert "ekret" not in text and "redacted:" in text
    assert config_document.prepare(text, KEY) == text        # safe to apply twice
    as_text = json.dumps(document) if not isinstance(document, str) else document
    changed = as_text.replace(S, "Other-9c")
    changed = changed if isinstance(document, str) else json.loads(changed)
    assert config_document.prepare(changed, KEY) != text


def test_the_rest_stays_readable():
    doc = {"hostname": "fw1", "mtu": 1500, "up": True, "gone": None, "vlans": [10, 20],
           "options": [{"name": "mode", "value": "trunk"}, {"key": "wan", "value": 1}], "password": "", "ratio": 0.5}
    assert json.loads(config_document.prepare(doc, KEY)) == doc
    text = "name: vm1\nmemory: 2048\nnet0: virtio=02:00:00:00:00:01,bridge=br0,tag=10\n\nboot: scsi0"
    assert config_document.prepare(text, KEY) == text


def test_text_after_a_secret_stays_readable():
    text = config_document.prepare(
        f"psk: |\n  {S}\nhost: a\nusers:\n- name: wpa2_psk\n  value: {S}\n- name: mtu\n"
        f"  value: 1500\nowner: bob's\n", KEY)
    assert text.startswith("psk: redacted:") and "host: a\nusers:\n- name: wpa2_psk\n" in text
    assert text.endswith("- name: mtu\n  value: 1500\nowner: bob's")


def test_every_name_that_the_xml_rules_know_is_a_secret_in_json():
    for word in (*redact.SECRET_TAG_WORDS, *redact.SECRET_TAG_NAMES):
        assert S not in config_document.prepare({f"x_{word}": S}, KEY), word


@pytest.mark.parametrize("document, error", [
    (b"x", TypeError), (5, TypeError), (iter(["x"]), TypeError), ({"a": {1, 2}}, TypeError),
    ({"a": b"x"}, TypeError), ({"a": float("nan")}, ValueError)])
def test_what_no_config_can_hold_is_refused_before_a_write(conn, document, error):
    with pytest.raises(error):
        save(conn, document)
    assert count(conn) == 0


def save(conn, document, source="acme-fw", device="fw1", keep=0, **kw):
    return db.save_config(conn, source=source, device=device, document=document, keep=keep, **kw)


def count(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0]


def test_only_a_change_is_stored(conn):
    assert save(conn, {"b": 1, "a": {"y": 1, "x": 2}})
    assert not save(conn, {"a": {"x": 2, "y": 1}, "b": 1})
    assert not save(conn, '{"a":{"x":2,"y":1},   "b":1}')
    assert save(conn, {"a": {"x": 2, "y": 2}, "b": 1}, message="edit", author="kay")
    assert count(conn) == 2


@pytest.mark.parametrize("nothing", [None, "", " \n", {}, []])
def test_a_failed_read_stores_nothing(conn, nothing):
    save(conn, {"a": 1})
    assert not save(conn, nothing)
    assert not save(conn, {"a": 1})     # and the next good one is no change
    assert count(conn) == 1


def test_retention_is_per_device_and_source(conn):
    for i in range(5):
        save(conn, {"n": i}, keep=2)
        save(conn, {"n": i}, source="acme-nms", keep=3)
        save(conn, {"n": i}, device="fw2")
    assert [tuple(r) for r in conn.execute(
        "SELECT device, source, COUNT(*) FROM config_revisions GROUP BY 1, 2")] == [
        ("fw1", "acme-fw", 2), ("fw1", "acme-nms", 3), ("fw2", "acme-fw", 5)]
    assert not save(conn, {"n": 4}, keep=2)     # the newest one stayed


@pytest.mark.parametrize("keep", ["5", -1, True, 1.5])
def test_a_wrong_keep_is_refused(conn, keep):
    with pytest.raises(TypeError):
        save(conn, {"a": 1}, keep=keep)


def test_a_history_follows_the_devices_stored_name(conn):
    from patchbay.normalize import normalize
    db.upsert_device(conn, name="fw1.example.net", source="acme-fw", role="firewall")
    save(conn, {"a": 1}, device="fw1.example.net")
    normalize(conn)
    assert not save(conn, {"a": 1}, device="fw1.example.net")
    assert [r[0] for r in conn.execute("SELECT device FROM config_revisions")] == ["fw1"]


def test_opnsense_keeps_its_own_text(conn):
    """Its rules must not grow: another hash is a false change on every install."""
    raw = ("<opnsense><system><password>x</password></system>\n"
           "<opt><name>psk</name><value>shown</value></opt></opnsense>")
    assert opnsense.save_config_revision(conn, "fw1", raw)
    text, _ = redact.redact_xml(raw, db.redaction_key(conn))
    row = conn.execute("SELECT text, source FROM config_revisions").fetchone()
    assert tuple(row) == (text, "opnsense")


def test_new_rules_reach_every_kind_of_document(conn, monkeypatch):
    save(conn, {"password": "x"})
    save(conn, "psk: x\nhost: a", device="sw1")
    before = [tuple(r) for r in conn.execute("SELECT text, sha FROM config_revisions")]
    conn.execute("INSERT INTO config_revisions (device, fetched_at, sha, text, source) "
                 "VALUES ('old', 1, 's', '{\"psk\": \"plain\"}', 'acme-fw')")
    db.set_state(conn, db.REDACTION_STATE, str(redact.REDACTION_VERSION - 1))
    conn.commit()
    db.init(conn)
    rows = conn.execute("SELECT text, sha FROM config_revisions ORDER BY id").fetchall()
    assert [tuple(r) for r in rows[:2]] == before
    assert "plain" not in rows[2][0]


def test_two_histories_of_one_device_dont_mix(conn, clean_env):
    save(conn, "<a>1</a>", source="opnsense")
    save(conn, {"a": 1})
    now = db.now()
    settings = load_settings()
    assert attention._config_changed(conn, settings, now + 1) == []     # two baselines
    save(conn, {"a": 2})
    changed = attention._config_changed(conn, settings, now + 1)
    assert [c["text"] for c in changed] == ["fw1 config changed"]
    versions = config_view.held_versions(conn, "fw1")
    assert [(v["source"], v["oid"], v["prev"]) for v in versions] == [
        ("acme-fw", "3", "2"), ("acme-fw", "2", None), ("opnsense", "1", None)]
    assert [(h["source"], h["method"], h["model"]) for h in config_view.held_histories(conn)] == [
        ("acme-fw", "acme-fw", "JSON"), ("opnsense", "OPNsense", "config.xml")]


def test_configs_names_a_plugins_history(conn, clean_env, tmp_path):
    from starlette.testclient import TestClient

    from patchbay import mcp_server, web

    clean_env.setenv("PATCHBAY_DB", str(tmp_path / "t.db"))
    with db.connect(str(tmp_path / "t.db")) as c:
        db.init(c)
        save(c, {"psk": S, "mtu": 1500}, device="plc-a", source="acme-plc")
        save(c, "<a>1</a>", source="opnsense")
        save(c, {"a": 1})
        c.commit()
    client = TestClient(web.app)
    page = client.get("/configs").text
    assert "acme-plc" in page and "JSON" in page
    one = client.get("/configs/plc-a?v=current").text
    assert "1500" in one and S not in one and "<th>source</th>" not in one
    assert "<th>source</th>" in client.get("/configs/fw1").text
    got = mcp_server.config_changes()
    assert {(n.device, n.data_source, n.model, n.changes) for n in got.nodes} == {
        ("plc-a", "acme-plc", "JSON", 1), ("fw1", "opnsense", "config.xml", 1),
        ("fw1", "acme-fw", "JSON", 1)}
    assert {c.data_source for c in got.changes} == {"acme-plc", "opnsense", "acme-fw"}
