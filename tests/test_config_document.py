"""What db.save_config stores: structured data, its secrets stamped, and
nothing twice (#643)."""
from __future__ import annotations

import json
import random
import re

import pytest

from patchbay import attention, config_document, config_view, db, redact
from patchbay.collectors import opnsense
from patchbay.config import load_settings

KEY = b"k" * 32
S = "Sekret-7f3a"           # a made-up secret; W has no digit, and L is long
W = "Huntervwxyz"
L = "Zq8Lm2Vt9Rw4Ks7Np3Xc"
PEM = "-----BEGIN OPENSSH PRIVATE KEY-----\n%s\n-----END OPENSSH PRIVATE KEY-----"


def prepared(document, **kw) -> str:
    return config_document.prepare(document, KEY, **kw)


SECRET = [
    # below a secret's name: every key and every value
    {"admin": {"password": S}}, {"wifi": [{"ssid": "home", "passphrase": S}]},
    {"auth": {"servers": [{"address": S}, [S]]}}, {"tokens": [S, S + "b"]},
    {"api_keys": {S + "1234567890": {"owner": "bob"}}}, {"tokens": {L: {"owner": "bob"}}},
    {"community": {S: {"authorization": "ro"}}}, {"community": {W: {"clients": ["192.0.2.1"]}}},
    {"community": {W: True}}, {"community": {W: None}}, {"wpaPassphrase": S}, {"passcode": S},
    {"secret": {"a": {"b": {"c": [{"d": S}]}}}}, {"psk": {"notes": f"{S}\n{S}"}},
    {"headers": {"Authorization": f"Basic {S}"}}, {"password": "redacted:deadbeef", "psk": S},
    # a key gets a value's rules
    {"cmds": {f"enable password {S}": None}}, {"cmds": {f"snmp-server community {S} ro": None}},
    {"cmds": {"interface Ethernet1": {}, f"username admin secret 0 {S}": None}},
    {f"password={S}": 1}, {"cmds": {f"username a secret sha512 $6$abc$ {S}": None}},
    {f"https://bob:{S}@h.example.net/": 1}, {f"psk: a\n{S}": 1},
    {json.dumps({"name": "psk", "value": S}): 1}, {f"community-{W}": 1},
    # a pair of a name and a value
    {"name": "password", "value": S}, [{"value": [S], "key": "psk"}],
    {"options": [{"option": "wifi_psk", "data": {"v": S}}]},
    {"name": "tsig", "key": S, "content": "x"}, {"name": "tsig", "key": W, "value": "x"},
    {"key": "password", "type": "string", "value": S},
    {"name": "x", "key": "wpa2_psk", "type": "text", "content": S},
    {"name": "wpa2_psk", "is": S, "mtu": 1500}, {"id": "snmpv3_auth_password", "value": S},
    {"title": "API key (prod)", "setting": S}, {"name": "psk", "enabled": True, "value": S},
    {"name": "password", "meta": {"value": S}}, {"name": {"text": "password"}, "value": S},
    {"name": {"i18n": {"en": "password"}}, "value": S}, {"kind": "password", "value": S},
    {"n": "password", "v": S}, {"purpose": "psk", "Value": S}, {"what": "psk", "currentValue": S},
    {"name": "The pre-shared key which the remote site must use for its tunnel to us", "value": S},
    {"labels": [{"name": "psk"}], "value": S}, {"path": ["wifi", "psk"], "value": S},
    {"kind": "psk", "default": None, "current": S}, {"content": S, "setting": "password"},
    {"name": "wan2", "secret": True, "value": S}, {"names": ["password", "mtu"], "values": [S, 1]},
    {"name": "password", "type": "MyPassw0rd" + S, "value": "x"},
    {"name": {"text": "password"}, "value": {"a": {"b": S}}}, {"purpose": "psk", "data": {"a": [{"b": S}]}},
    {"name": "tsig", "key": "MyPassword" + W, "value": "x"},
    {"op": "replace", "path": "/system/password", "value": {"old": S}}, {"@name": "psk", "#text": S},
    {"path": ["wifi", "guest_psk"], "value": {"a": S}}, {"name": "db", "is_secret": True, "value": {"a": S}},
    {"name": "db", "isSecret": True, "value": {"a": S}}, {"tags": [{"what": "psk"}], "value": S},
    {"name": "db", "sensitive": True, "value": S}, {"name": "db", "secret": True, "value": {"a": S}},
    # names that OPNsense's rules don't have
    {"snmp": {"communities": [S]}}, {"communities": {S: "ro"}}, {"bearer": S}, {"wep_key_1": S},
    # a label that is one only with a text, or a list of them (_TEXT_LABELS)
    {"tag": "password", "text": S}, {"tagName": "psk", "text": S}, {"tag": "psk", "children": [S]},
    # ElementTree's own names for an element's parts
    {"tag": "entry", "attrib": {"name": "password"}, "text": S},
    {"element": "psk", "body": S}, {"node": "password", "string": S}, {"node": ["wifi", 5, "psk"], "to": S},
    {"op": "replace", "path": "/wifi/psk", "old": S, "new": S}, {"path": ["wifi", "psk"], "new": W},
    {"xpath": "//wifi/psk", "to": S}, {"prompt": "Password:", "answer": S}, {"question": "psk?", "reply": S},
    {"column": "password", "cell": S}, {"item": "password", "cell": S}, {"definition": "psk", "current": S},
    {"columns": ["user", "password"], "rows": [["bob", S]]}, {"node_path": "a/psk", "to": {"b": [S]}},
    # a label that holds the name one level down
    {"attribute": {"password": "text"}, "current": S}, {"field": {"psk": {"min": 8}}, "current": S},
    {"fields": {"password": True}, "current": S}, {"fields": {"psk": None}, "current": S},
    {"fields": {"password": "text"}, "current": S}, {"settings": {"psk": {"min": 8}}, "current": S},
    {"custom_fields": {"psk": {"min": 8}}, "current": S}, {"custom_fields": {"psk": "password"}, "a": S},
    {"custom_fields": {"psk": "text"}, "value": S}, {"custom_fields": {"psk": True}, "current": S}, {"fields": [{"name": "psk"}], "current": S}, {"fields": {"a": {"text": "psk"}}, "current": S},
    # more names, and tokens that nothing names
    {"cred": S}, {"wifiCreds": {"u": "bob", "v": S}}, {"phrase": S}, {"pmk": S}, {"wpa_pmk2": S},
    {"sae": W}, {"wpa3SaeGroup": W}, {"session_id": S}, {"sessionId": S}, {"csrf": S}, {"XCsrfValue": S},
    {"activation_code": S}, {"activationCode": S}, {"creds": W}, {"x": f"cred {W}"},
    {"wpa": S}, {"wpa2_personal": S}, {"sid": W}, {"ticket": f"PVE:{S}"},
    {"x": f"eyJhbGciOiJub25lIn0.eyJzdWIiOiIxIn0.{S}"}, {"x": f"ghp_{L}"}, {"x": f"github_pat_{L}_{L}"}, {"x": f"a AKIA{'EXAMPLE9' * 2} {S}"},
    {"x": f"Basic {L}"}, {"x": f"basic {L}=="}, {f"Basic {L}": 1},
    # a name in a list
    ["password", S], ["--password", S, "--user", "bob"], ["wpa2_psk", S],
    ["set", "password", "5", S], ["set", "password", {"to": {S: 1}}],
    [["snmp-community", S], ["mtu", 1500]], [[S, "password"]], [["MyPassword" + S, "password"]],
    ["hostname r1", f"enable password {S}"],
    # text in a value
    {"args": f"psk={S} mode=ap"}, {"description": f"the password is {S}"},
    {"header": f"Bearer {S}"}, {"hook": f"https://h.example.net/x?sig={S}"},
    {"url": f"https://bob:{S}@h.example.net/x"}, {"dsn": f"postgres://u:{S}@h.example.net/db"},
    {"x": f"value={S} name=psk"}, {"x": f'<option name="psk" value="{S}"/>'},
    {"x": f"<c><password><value>{S}</value></password></c>"}, {"x": f"<o><psk>{S}</psk></o>"},
    {"x": f"{{'value': '{S}', 'name': 'psk'}}"}, {"x": f"a, tokens: ['b', '{S}'], c: {S}"},
    {"x": f"<license>\n{S}\n</license>"}, {"tacacs server T": {"cmds": {f"key {W}": None}}},
    {"x": f"user bob pass {S}"}, {"x": f"password\t{S}"}, {"x": f"&lt;password&gt;{S}"},
    {"x": f"value: {S}; name: the psk"}, {"x": f"cfg={json.dumps({'value': S, 'name': 'psk'})}"},
    # which part of a string is the secret isn't clear, so all of it goes
    {"x": f"passcode {W}"}, {"x": f"jwt {W}"}, {"x": f"communities {W}"}, {"x": f"pass {W}"},
    {"x": f"wep {W}"}, {"x": f"private {W}"}, {f"credential {W}": 1}, {"x": f"{W} is the password"},
    {"x": f"password_{W}"}, {"x": f"password_admin_{W}"}, {f"{W}_password": 1},
    {"note": f"cert for {W}"}, {"cookie": S}, {"\uff50\uff41\uff53\uff53word": S},
    # only `key` can be a label that also names a secret, and only with a listed name
    {"id": 7, "encryption_key": W, "value": 3}, {"type": "x", "key": W, "v": 1}, {"key": W, "value": 1},
    {"api_key": W, "value": 1}, {"key_name": W, "value": 1}, {"auth_id": W, "value": 1},
    {"type": "pass", "value": W}, {"id": "mtu", "key": W, "value": 1}, ["password", "secret" + W],
    # several lines: whole, wherever the name is
    {"note": PEM % S}, {"note": PEM[:40] + f"\n{S}"}, {"x": f"{S}\nis the password"},
    {"x": f"[secret]\nvalue = {S}\n"}, {"x": f"user,password\nbob,{S}"},
    {"x": f"password\r{S}"}, {"x": f"psk=\u2028{S}"}, {"x": f"a $6$ab$cdefgh\n{S}"},
    # a document in a string
    {"extra": json.dumps({"password": S})}, {"blob": json.dumps([{"name": "psk", "value": S}])},
    {"blob": json.dumps({"a": json.dumps({"psk": S})})},
    {"blob": f'{{"value": "{S}", "value": 1, "name": "psk"}}'},
    json.dumps({"password": S}), "\ufeff" + json.dumps([{"password": S}]),
]


@pytest.mark.parametrize("document", SECRET, ids=lambda d: repr(d)[:60])
def test_a_secret_is_stamped_and_a_changed_one_shows(document):
    text = prepared(document)
    assert not [s for s in ("ekret", W, L) if s in text] and "redacted:" in text
    assert prepared(text) == text        # safe to apply twice
    changed = document if isinstance(document, str) else json.dumps(document)
    for old, new in ((S, "Other-9c"), (W, "Anothervwxyz"), (L, L[::-1])):
        changed = changed.replace(old, new)
    assert prepared(changed) != text


def test_the_rest_stays_readable():
    doc = {"hostname": "fw1", "mtu": 1500, "up": True, "gone": None, "vlans": [10, 20],
           "options": [{"name": "mode", "value": "trunk"}, {"name": "wan", "value": 1}],
           "password": "", "ratio": 0.5, "cmds": {"interface Ethernet1": {"mtu 9000": None}},
           "pf": "block in on em0 from any", "keys": {}, "note": "access-list 10 permit any",
           "rules": [{"type": "pass", "interface": "wan", "port": 443}, ["permit", "any"]],
           "motd": "Welcome\nto the lab\r\n", "url": "https://h.example.net/a",
           "blob": "{\"a\": 1}", "psk": None, "token": False, "secret": [], "é": "ü"}
    assert json.loads(prepared(doc)) == doc


def test_one_secret_doesnt_hide_the_other_sections():
    """As long as no section is called `settings` or the like: see the docs."""
    doc = {"hostname": "fw1", "authoritative": True, "cmds": ["interface Gi0/1", "hostname r1"],
           "interfaces": [{"name": "wan", "mtu": 1500}],
           "firewall": {"rules": [{"type": "pass", "port": 443}, {"action": "pass", "port": 80}]},
           "users": [{"name": "bob", "password": S}], "wifi": {"wpa2_psk": S, "ssid": "home"}}
    got = json.loads(prepared(doc))
    doc["users"][0]["password"] = doc["wifi"]["wpa2_psk"] = redact.stamp(S, KEY)
    assert got == doc
    assert "fw1" not in prepared({**doc, "settings": {"mtu": 1}})


@pytest.mark.parametrize("document, readable", [
    ({"name": "wpa2_psk", "value": S}, ["wpa2_psk"]), ({"name": "snmp_community", "value": S},
                                                      ["snmp_community"]),
    ({"username": "admin", "encrypted_password": S}, ["admin", "encrypted_password"]),
    ({"users": [{"name": "bob", "passwordHash": S}]}, ["bob", "passwordHash"]),
    ({"cmds": {f"enable password {S}": 1, "hostname r1": 1}}, ["hostname r1"]),
    ([["password", S], ["mtu", 1500]], ["password", "mtu", "1500"]),
    ({"url": f"https://bob:{S}@h.example.net/x"}, ["h.example.net/x"]),
    # what an inventory adds to a device, and a tree of nodes, are no labels
    ({"name": "sw1", "site": "hq", "custom_fields": {"psk": S, "owner": "bob"}}, ["sw1", "hq", "bob"]),
    ({"nodes": {"pve1": {"vm": [{"psk": S}]}}, "storage": "local"}, ["pve1", "local"]),
    ({"node": {"pve1": {"psk": S, "mtu": 1500}}, "storage": "local"}, ["pve1", "1500", "local"]),
    ({"items": [{"psk": S, "mtu": 1500}], "count": 1}, ["1500", "count"]),
    ({"tag": "psk", "text": S}, ["psk"]),
    # words that only begin like a name, or hold one by chance
    ({"psk": S, "ssid": "home", "session-idle-timeout": 1801, "credit": "x7", "x": "Basic configuration"},
     ["home", "1801", "x7", "Basic configuration"]),
])
def test_the_names_around_a_secret_stay_readable(document, readable):
    text = prepared(document)
    assert [r for r in readable if r not in text] == []


@pytest.mark.parametrize("document", [
    {"note": S}, {"pin": S}, [["psk"], S], {"cmd": "set password", "arg": S},
    {"command": "password", "args": [S]}, {"description": "the psk", "current": S}, {"custom_fields": {"psk": "text"}, "current": S},
    {"custom_fields": {"psk": "x"}, "note": S}, {"nodes": {"a": {"psk": "x"}}, "note": S},
    [["user", "password"], ["bob", S]], [{"name": "password"}, {"value": S}],
    [S, "password", "x"],
    {"proxy": f"bob:{S}@h.example.net"}, {"argv": ["mysql", "-p", S]},
])
def test_what_nothing_names_stays_readable(document):
    """docs/dev/plugin-config-history.md says so. A case that a rule covers now moves to SECRET."""
    assert S in prepared(document)


def test_every_name_that_the_xml_rules_know_is_a_secret_here():
    for word in (*redact.SECRET_TAG_WORDS, *redact.SECRET_TAG_NAMES):
        assert S not in prepared({f"x_{word}": S}), word


def test_a_plugin_can_name_more_secrets():
    doc = {"pin": 4711, "userPin": S, "door": [{"name": "PIN", "value": S}], "shipping": "fast",
           "password": W, "list": ["pin", S], "x": f"pin: {S}"}
    assert "4711" in prepared(doc) and W not in prepared(doc)
    text = prepared(doc, secrets=["pin"])
    assert not [s for s in ("4711", "ekret", W) if s in text] and '"shipping": "fast"' in text
    assert prepared(text, secrets=["pin"]) == prepared(text) == text
    assert S not in prepared({"door code": S}, secrets=("door code",))
    # new rules read it again, and don't know the names
    text = prepared([{"key": "pin", "value": S}, {"name": "pin", "value": S}], secrets=["pin"])
    assert prepared(text) == text and S not in text


@pytest.mark.parametrize("name", ["pin", "passcode", "jwt", "communities", "wep", "credential", "auth"])
def test_a_line_that_names_a_secret_is_stamped_everywhere(conn, name):
    for i, line in enumerate((f"{name} {W}", f"{name}\t{W} x", f"the {name} is now {W}", f"{W}: {name}")):
        save(conn, {line: 1, "x": line, "l": [1, 2, line]}, secrets=["pin"], message=line, author=line)
        row = conn.execute("SELECT text, message, author FROM config_revisions ORDER BY id DESC").fetchone()
        assert W not in "".join(row), line


def test_every_listed_name_is_one():
    """A word on the list that names no secret would only show more."""
    rules = config_document._Rules(KEY)
    assert [w for w in config_document._EXACT if not rules.names(w)] == []
    for text in ("password_admin", "community-public", "secretadmin", "password1", "psk 1", "private",
                 "shared", "guest_psk", "passwords: a"):
        assert not rules.readable(text) and text not in prepared({"x": text}), text


# every way that the rules know to say that something is a secret, with one in it
NAMES = ["guest_psk", "wpaPassphrase", "x-api-key", "communities", "jwt", "PIN", "the pre-shared key"] + [
    f"my_{w}" for w in (*redact.SECRET_TAG_WORDS, *redact.SECRET_TAG_NAMES)]
LABELS = [*config_document._LABELS, *config_document._TEXT_LABELS, "n", "k", "optionName", "field_id", "purpose", "path"]
VALUES = [*config_document._VALUES.split("|"), "v", "$", "_", "#text", "currentValue", "values"]
MARKERS = ["is_secret", "isSecret", "secret", "sensitive", "is-sensitive", "encrypted", "password_set"]
SHAPES = [lambda s: s, lambda s: [s], lambda s: {"a": s}, lambda s: {s: 1}, lambda s: [[s], {"q": 1}],
          lambda s: {"a": [{"b": {"c": s}}]}, lambda s: [1, {s: None}], lambda s: f"a\n{s}",
          lambda s: json.dumps({"a": [s]})]
SAID = [lambda n: n, lambda n: ["wifi", n], lambda n: {"en": n}, lambda n: [{"what": n}],
        lambda n: {"a": [{"b": [n]}]}, lambda n: {n: 1}, lambda n: f"the {n} here",
        # a schema: the name's own value is a type, or says more about it
        lambda n: {n: "text"}, lambda n: {n: "string"}, lambda n: {n: "password"}, lambda n: {n: ["text"]},
        lambda n: {n: {"type": "string"}}, lambda n: [{"a": {n: "text"}}]]
# tokens that nothing names, each with a place for the secret
TOKENS = ["eyJhbGciOiJub25lIn0.eyJzdWIiOiIxIn0.{s}", "ghp_1234{s}", "gho_1234{s}", "github_pat_1234{s}_{s}",
          "AKIAEXAMPLE9EXAMPLE9 {s}", "Basic 1234{s}", "basic {s}aB=="]


# a label decides alone, whatever the key beside it is called
BESIDE = ["current", "text", "answer", "rows", "old"]


def generated():
    """(document, its secret). The secret has letters only, so no rule sees that it's one."""
    rnd = random.Random(643)
    for token in TOKENS:
        for shape in SHAPES:
            for line in ("{t}", "a {t}", "x: {t} b", "'{t}'", "a-{t}", "x_{t}", "9{t}", "Z{t}", "{t}_x"):
                secret = "".join(rnd.choices("gjqxz", k=12))
                yield {"x": shape(line.format(t=token.format(s=secret))), "mtu": 1}, secret
    for name in NAMES:
        for shape in SHAPES:
            for make in (lambda n, v: {n: v}, lambda n, v: [n, v], lambda n, v: ["set", n, "5", v],
                         lambda n, v: {"x": {"mtu": 1, n: [v]}}, lambda n, v: {n: v, "value": 1, "name": "x"},
                         lambda n, v: {n: v, "type": "pass"}, lambda n, v: {"id": 7, n: v, "v": 3}):
                secret = "".join(rnd.choices("gjqxz", k=12))
                yield make(name, shape(secret)), secret
        for line in ("{n} {s}", "{s} {n}", "set {n} 7 {s} x", "{n}={s}", "{n}: '{s}'", "<{n}>{s}</{n}>", "{n}_{s}"):
            secret = "".join(rnd.choices("gjqxz", k=12))
            text = line.format(n=name, s=secret)
            yield {"x": text, "l": [text], "d": {text: 1}, "e": {text: {"y": None}}}, secret
    for value in VALUES:
        for shape in SHAPES:
            for label in LABELS:
                for said in SAID:
                    if label != value:
                        secret = "".join(rnd.choices("gjqxz", k=12))
                        yield {label: said(rnd.choice(NAMES)), value: shape(secret), "note": secret, "mtu": 1}, secret
    for beside in BESIDE:
        for shape in SHAPES:
            for label in (*LABELS, *(f"{label}s" for label in config_document._LABELS), "custom_fields",
                          "customFields", "extra_settings"):
                texts = label in ("purpose", *config_document._TEXT_LABELS)
                for said in (*SAID[:2], SAID[6]) if texts else SAID:
                    # an inventory's field with a text of its own: see the docs
                    own = label == "custom_fields" and said in (SAID[7], SAID[8], SAID[12])
                    if label != "purpose" and not own:
                        secret = "".join(rnd.choices("gjqxz", k=12))
                        yield {label: said(rnd.choice(NAMES)), beside: shape(secret), "mtu": 1}, secret
    for value in VALUES:
        for shape in SHAPES:
            for marker in MARKERS:
                for on in (True, 1, "yes", {"by": "x"}):
                    secret = "".join(rnd.choices("gjqxz", k=12))
                    yield {"name": "db", marker: on, value: shape(secret)}, secret
                    yield {"name": "db", "meta": {marker: on}, value: shape(secret)}, secret


@pytest.mark.parametrize("prefix", ["a-", "x_", "9", "Z", "a.b-", "-", "a eyJ-"])
@pytest.mark.parametrize("token", TOKENS)
def test_a_token_is_one_behind_any_prefix(token, prefix):
    assert "gjqxz" not in prepared({"x": prefix + token.format(s="gjqxzgjqxzgj")})


def test_no_way_to_name_a_secret_lets_it_through():
    leaks, count = [], 0
    for document, secret in generated():
        text = prepared(document, secrets=["pin"])
        count += 1
        if secret in text or count % 10 == 0 and prepared(text) != text:
            leaks.append(document)
    assert count > 10_000 and leaks[:5] == []


def test_two_keys_that_come_out_equal_both_stay():
    stamp = redact.stamp(S, KEY)
    for a, b in ((1, 2), (2, 1)):
        text = prepared({"community": {S: a, stamp: b}, "mtu": 1})
        assert text.count(stamp) == 2 and f'"{stamp} (2)"' in text
        assert prepared(text) == text


def nested(n, make):
    d = 1
    for _ in range(n):
        d = make(d)
    return d


@pytest.mark.parametrize("make", [lambda d: {"a": d}, lambda d: [d]])
def test_a_document_can_be_100_levels_deep(make):
    prepared(nested(100, make))
    prepared(json.dumps(nested(100, make)))
    for n in (101, 5000):
        with pytest.raises(ValueError, match="100"):
            prepared(nested(n, make))
    for n in (101, 200_000):
        opened, closed = ('{"a":', "}") if isinstance(make(1), dict) else ("[", "]")
        with pytest.raises(ValueError, match="100"):
            prepared(opened * n + "1" + closed * n)


def test_documents_in_strings_cant_go_too_deep_together():
    doc = [{"psk": S}]
    for _ in range(8):
        doc = nested(90, lambda d, inner=json.dumps(doc): [inner if d == 1 else d])
        assert "ekret" not in prepared(doc)


def raised(document) -> BaseException:
    with pytest.raises((TypeError, ValueError)) as e:
        prepared(document)
    return e.value


@pytest.mark.parametrize("document, error", [
    (f"psk: {S}", TypeError), (f"<psk>{S}</psk>", TypeError), ("", TypeError), (" \n", TypeError),
    (f'"{S}"', TypeError), (f'{{"password": "{S}",}}', TypeError), (f"// c\n{{'a': '{S}'}}", TypeError),
    (f'{{"psk": "{S}"}}\n{{"mtu": 1}}', TypeError), (f'{{"{S}": NaN}}', TypeError),
    (S.encode(), TypeError), (5, TypeError), (iter([S]), TypeError), ({S: {1, 2}}, TypeError),
    ({"a": S.encode()}, TypeError), ({S.encode(): 1}, TypeError), ({(S,): 1}, TypeError),
    ({S: float("nan")}, ValueError), ({1: S, "1": "b"}, ValueError), ({S: {True: 1, "True": 2}}, ValueError),
    (f'{{"a": "{S}", "a": 2}}', ValueError), (f'{{"{S}": 1e999}}', ValueError),
])
def test_what_no_config_can_hold_is_refused_before_a_write(conn, document, error):
    with pytest.raises(error):
        save(conn, document)
    assert count(conn) == 0
    e = raised(document)
    assert "ekret" not in str(e) and e.__cause__ is None and e.__context__ is None
    if error is TypeError and isinstance(document, str):
        assert "a dict or a list" in str(e)     # it says what to pass


def test_text_that_cant_be_stored_is_still_stamped():
    text = prepared({"psk": S + "\ud800", "a\udc00": "b\ud800"})
    assert "ekret" not in text and text.encode()
    assert prepared(json.dumps({"psk": S + "\ud800"}))
    assert isinstance(raised({"a\ud800": 1, "a\udc00": 2}), ValueError)


def random_document(rnd, secrets, depth=0):
    """Any structure, with a secret in each place that a rule covers."""
    def secret():
        secrets.append(f"Zx{rnd.randrange(10 ** 9)}q")
        return secrets[-1]
    plain = rnd.choice(["trunk", "a b", 5, True, None, "", 0.5, "x\ny"])
    if depth > 4:
        return plain
    kind = rnd.randrange(9)
    if kind == 0:
        return [random_document(rnd, secrets, depth + 1) for _ in range(rnd.randrange(4))]
    if kind == 1:
        return {rnd.choice(["psk", "userPassword", "api_key", "tls-auth"]): rnd.choice([
            secret(), {secret(): 1}, [[secret()], {"a": {secret(): secret()}}], int("9" + secret()[2:-1])])}
    if kind == 2:
        d = [(rnd.choice(["name", "id", "purpose", "field"]), rnd.choice(["wifi_psk", "the password"])),
             (rnd.choice(["value", "data", "content"]), rnd.choice([secret(), [secret()], {secret(): 1}])),
             ("note", secret())]
        rnd.shuffle(d)
        return dict(d)
    if kind == 3:
        return rnd.choice([[["password", secret()]], [[secret(), "password"]], ["psk", "a", secret()]])
    if kind == 4:
        return {f"enable secret {secret()}": plain, f"psk={secret()}": plain}
    if kind == 5:
        return {"text": rnd.choice([f"{secret()}\nmy password", f"password: {secret()}", PEM % secret(),
                                    f"https://u:{secret()}@h.example.net/"])}
    if kind == 6:
        return {"doc": json.dumps(random_document(rnd, secrets, depth + 1))}
    return {f"k{i}": random_document(rnd, secrets, depth + 1) for i in range(rnd.randrange(4))}


def test_random_documents():
    for seed in range(1500):
        rnd, secrets = random.Random(seed), []
        doc = [random_document(rnd, secrets), 0, 0]
        text = prepared(doc)
        assert not [s for s in secrets if s in text or s[2:-1] in text], (seed, doc)
        assert prepared(text) == text, (seed, doc)


def test_the_work_grows_with_the_document(assert_linear):
    for make in (lambda n: {"x": "a:" * n}, lambda n: {"x": "name=psk," * n}, lambda n: {"x": "'" * n},
                 lambda n: {"x": "<a " * n}, lambda n: {"x": "a-" * n + ":"}, lambda n: {"a_" * n: 1},
                 lambda n: {"x": "a" * n}, lambda n: {"x": "a-eyJ" * n}, lambda n: {"x": "ghp_" * n},
                 lambda n: {"x": "AKIA" * n}, lambda n: {"x": "a." * n}, lambda n: {"x": "basic" + " " * n},
                 lambda n: {"x": "eyJ-" * n}, lambda n: {"x": "eyJa.eyJ-" * n}, lambda n: {"x": "Basic a" * n},
                 lambda n: {"x": "basic " + "a" * n}, lambda n: {"x": "session-" * n},
                 lambda n: [{"fields": {"a": 1}}] * (n // 10),
                 lambda n: [{"name": "psk", "value": "x"}] * (n // 10)):
        assert_linear(prepared, make, 20_000)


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


@pytest.mark.parametrize("nothing", [None, {}, [], "{}", " [] "])
def test_a_failed_read_stores_nothing(conn, nothing):
    save(conn, {"a": 1})
    assert not save(conn, nothing)
    assert not save(conn, {"a": 1})     # and the next good one is no change
    assert count(conn) == 1


def test_message_author_and_secrets(conn):
    save(conn, {"pin": S}, secrets=["pin"], message=f"set password {S} for bob",
         author=f"https://bob:{S}@h.example.net")
    row = conn.execute("SELECT text, message, author FROM config_revisions").fetchone()
    assert "ekret" not in "".join(row)
    assert row[1].startswith("redacted:") and row[2].endswith("@h.example.net")
    save(conn, {"a": 1}, message=f"rotate\n{S} is the new psk", author="kay")
    row = conn.execute("SELECT message, author FROM config_revisions ORDER BY id DESC").fetchone()
    assert row[0].startswith("redacted:") and row[1] == "kay"
    for wrong in ("pin", [""], [5], {"pin": 1}):
        with pytest.raises(TypeError):
            save(conn, {"a": 2}, secrets=wrong)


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


def test_new_rules_reach_a_row_by_its_source(conn):
    """OPNsense's rows keep redact_xml's rules, also one from before the
    source column. A plugin's never get them, whatever its text looks like."""
    save(conn, {"password": "x"}, message=f"psk {S}", author="kay")
    before = [tuple(r) for r in conn.execute("SELECT text, sha, message FROM config_revisions")]
    xml = f"<o>\n<name>psk</name>\n<value>{S}</value>\n<psk>{S}</psk>\n</o>"
    for i, (source, text) in enumerate([
            ("acme-fw", json.dumps({"community": {S: 1}})), ("acme-fw", xml),
            ("acme-fw", f"name: psk\nvalue: {S}"), ("opnsense", xml), (None, xml)]):
        conn.execute("INSERT INTO config_revisions (device, fetched_at, sha, text, source, message, "
                     "author) VALUES (?, 1, 's', ?, ?, ?, 'x')", (f"d{i}", text, source, f"psk {S}"))
    db.set_state(conn, db.REDACTION_STATE, str(redact.REDACTION_VERSION - 1))
    conn.commit()
    for _ in range(2):
        db._reredact_config_revisions(conn)
        rows = conn.execute("SELECT text, sha, message FROM config_revisions ORDER BY id").fetchall()
        assert [tuple(r) for r in rows[:1]] == before
        assert not [1 for r in rows[1:4] if "ekret" in r[0] + r[2]]
        want = redact.redact_xml(xml, db.redaction_key(conn))[0]
        assert [tuple(r)[::2] for r in rows[4:]] == [(want, f"psk {S}")] * 2
        db.set_state(conn, db.REDACTION_STATE, str(redact.REDACTION_VERSION - 1))
        conn.commit()


def test_two_histories_of_one_device_dont_mix(conn, clean_env):
    opnsense.save_config_revision(conn, "fw1", "<a>1</a>")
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
        opnsense.save_config_revision(c, "fw1", "<a>1</a>")
        save(c, {"a": 1})
        c.commit()
    client = TestClient(web.app)
    page = client.get("/configs").text
    assert "acme-plc" in page and "JSON" in page
    changed = page.split("What changed")[1].split("Devices and their last")[0]
    rows = [re.sub(r"\s+", " ", re.sub("<[^>]+>", " ", r)) for r in changed.split("<tr")[1:]]
    assert "source" in rows[0] and len(rows) == 4
    # only fw1 has two histories to tell apart
    assert [("acme-fw" in r, "OPNsense" in r) for r in rows if "fw1" in r] == [(True, False), (False, True)]
    assert "acme-plc" not in next(r for r in rows if "plc-a" in r)
    with db.connect(str(tmp_path / "t.db")) as c:
        c.execute("DELETE FROM config_revisions WHERE source = 'opnsense'")
        c.commit()
    assert "<th>source</th>" not in client.get("/configs").text
    with db.connect(str(tmp_path / "t.db")) as c:
        opnsense.save_config_revision(c, "fw1", "<a>1</a>")
        c.commit()
    one = client.get("/configs/plc-a?v=current").text
    assert "1500" in one and S not in one and "<th>source</th>" not in one
    assert "<th>source</th>" in client.get("/configs/fw1").text
    got = mcp_server.config_changes()
    assert {(n.device, n.data_source, n.model, n.changes) for n in got.nodes} == {
        ("plc-a", "acme-plc", "JSON", 1), ("fw1", "opnsense", "config.xml", 1),
        ("fw1", "acme-fw", "JSON", 1)}
    assert {c.data_source for c in got.changes} == {"acme-plc", "opnsense", "acme-fw"}
