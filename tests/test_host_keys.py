"""SSH host keys of the managed config backup engine's devices (#425), and
config backup logins' enable passwords (#426), ADR-0007.

The engine records each device's host key (images/config-backup/hostkeys.rb)
and Oxidized checks it (`secure: true`). patchbay reads what the engine
recorded, says which device can't be backed up and why, and asks the engine
to forget a key through the requests volume, from a signed-in session. It
never contacts a device itself.

An enable password is sealed with the login's password, goes only into the
device list that goes with patchbay's config (whose web listener is off),
and appears nowhere patchbay serves.
"""

import base64
import contextlib
import json
import re
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from patchbay import auth, config_backup as cb, config_repo, host_keys, login_view, poll, rotation
from patchbay import settings_store as st
from patchbay.config import load_settings
from patchbay.settings_view import Refused
from tests.test_config_backup import (DEVICES, SAME, SECRET, _everywhere, _form, _import, _set,  # noqa: F401
                                      _two, client, conn, engine, env)

ROOT = Path(__file__).resolve().parents[1]
IMAGE = ROOT / "images" / "config-backup"
ENABLE = "En4ble secret#1"


def _blob(kind: str, body: bytes) -> bytes:
    return len(kind).to_bytes(4, "big") + kind.encode() + len(body).to_bytes(4, "big") + body


ED_A = _blob("ssh-ed25519", b"A" * 32)
ED_B = _blob("ssh-ed25519", b"B" * 32)


def _line(address: str, blob: bytes = ED_A) -> str:
    return f"{address} ssh-ed25519 {base64.b64encode(blob).decode()}\n"


@pytest.fixture()
def requests_dir(tmp_path, monkeypatch):
    d = tmp_path / "requests"
    d.mkdir()
    monkeypatch.setattr(rotation, "CB_REQUESTS_DIR", str(d))
    return d


def _engine_state(configs: Path, devices: dict, requests=True, forgotten=None) -> None:
    (configs / "hostkeys").mkdir(exist_ok=True)
    (configs / "hostkeys" / "state.json").write_text(json.dumps(
        {"format": 1, "requests": requests, "devices": devices, "forgotten": forgotten or {}}))


def _written(conn, env, engine):
    """sw1 and sw2 on a login, the engine's files written by patchbay."""
    _two(conn, env)
    assert cb.write(conn, env, load_settings()).state == "written"


# --- what patchbay reads -------------------------------------------------------

def test_a_fingerprint_is_what_ssh_keygen_says(tmp_path):
    known = tmp_path / "known_hosts"
    known.write_text(_line("192.0.2.10"))
    keys = host_keys.parse_known(known.read_text())
    assert keys == {"192.0.2.10": [host_keys.Key("ED25519", host_keys.fingerprint(ED_A))]}
    if shutil.which("ssh-keygen"):
        real = subprocess.run(["ssh-keygen", "-lf", str(known)], capture_output=True, text=True)
        if real.returncode == 0:        # an ssh-keygen that takes a made-up key
            assert real.stdout.split()[1] == keys["192.0.2.10"][0].fingerprint


def test_known_hosts_lines_are_read_by_address_in_its_short_form():
    text = (_line("[2001:DB8:0::2]:22") + "@revoked 192.0.2.9 ssh-ed25519 AAAA\n"
            + "|1|hashed ssh-ed25519 AAAA\n" + "192.0.2.11 ssh-ed25519 not*base64\n"
            + "192.0.2.12 ssh-dss AAAA\n")
    assert set(host_keys.parse_known(text)) == {"2001:db8::2"}


def test_a_known_hosts_past_its_limits_is_refused_in_linear_time():
    """A list scan for each line took minutes on ~160k distinct keys for one
    address, which fit under KNOWN_MAX, on each poll and each load of
    Settings."""
    keys = [base64.b64encode(i.to_bytes(3, "big")).decode() for i in range(160_000)]
    many = "".join(f"192.0.2.10 ssh-rsa {k}\n" for k in keys)
    assert len(many) < host_keys.KNOWN_MAX
    cases = [(many, "lines"),
             (many[:host_keys.KNOWN_LINES * 24], "keys for one address"),
             ("192.0.2.10," * 300_000 + " ssh-rsa AAAA\n", "addresses")]
    for text, why in cases:
        began = time.monotonic()
        with pytest.raises(host_keys.TooMany, match=why):
            host_keys.parse_known(text)
        assert time.monotonic() - began < 1, why
    # within the limits, each key is read: 16 for each of 250 addresses
    text = "".join(f"192.0.2.{n % 250} ssh-rsa {k}\n" for n, k in enumerate(keys[:4000]))
    began = time.monotonic()
    got = host_keys.parse_known(text)
    assert time.monotonic() - began < 1
    assert len(got) == 250 and {len(v) for v in got.values()} == {host_keys.KEYS_MAX}


def test_a_known_hosts_past_its_limits_says_so(conn, env, engine, requests_dir):
    _written(conn, env, engine)
    _engine_state(engine.configs, {"sw1": {"address": "192.0.2.10", "state": "recorded"}})
    (engine.configs / "hostkeys" / "known_hosts").write_text("".join(
        _line("192.0.2.10", _blob("ssh-ed25519", bytes([n]) * 32)) for n in range(17)))
    view = host_keys.read(load_settings())
    assert [d.keys for d in view.devices] == [(), ()]
    assert view.problems == ["patchbay reads none of the engine's known_hosts: it has more than "
                             "16 keys for one address, and the engine records one key for each "
                             "device"]
    assert host_keys.warnings(view)[0] == view.problems[0]


def test_each_device_says_how_its_key_stands(conn, env, engine, requests_dir):
    _written(conn, env, engine)
    settings = load_settings()
    assert [d.state for d in host_keys.read(settings).devices] == ["unknown", "unknown"]
    _engine_state(engine.configs, {
        "sw1": {"address": "192.0.2.10", "state": "recorded", "since": 1000, "tried": 1000},
        "sw2": {"address": "2001:db8::2", "state": "waiting", "tried": 1000}})
    (engine.configs / "hostkeys" / "known_hosts").write_text(_line("192.0.2.10"))
    view = host_keys.read(settings)
    sw1, sw2 = view.devices
    assert (sw1.state, sw1.keys[0].fingerprint) == ("recorded", host_keys.fingerprint(ED_A))
    assert sw2.state == "waiting" and "2001:db8::2" in sw2.why and "port 22" in sw2.why
    assert view.can_forget and view.ready
    assert host_keys.warnings(view) == [f"sw2: {sw2.why}"]
    # Oxidized refused another key: its hook recorded the error after the key's time
    presented = "SHA256:" + "x" * 43
    (engine.configs / "status").mkdir(exist_ok=True)
    (engine.configs / "status" / "sw1").write_text(
        f"1\tsw1\tno_connection\t2000\tIOS\tNet::SSH::HostKeyMismatch\t{presented}\n")
    sw1 = host_keys.read(settings).devices[0]
    assert sw1.state == "changed" and presented in sw1.why and "sent no login" in sw1.why
    assert any(w.startswith("sw1: its SSH host key changed") for w in
               host_keys.warnings(host_keys.read(settings)))
    # a refusal from before the key that the engine recorded since is old news
    _engine_state(engine.configs, {"sw1": {"address": "192.0.2.10", "state": "recorded",
                                           "since": 3000}})
    assert host_keys.read(settings).devices[0].state == "recorded"


def test_a_device_that_recovers_after_a_refused_key_is_recorded_again(conn, env, engine,
                                                                      requests_dir):
    """Oxidized keeps a node's last error after a run that succeeds: a run
    that succeeds says the key stands, whatever error it still names."""
    _written(conn, env, engine)
    settings = load_settings()
    _engine_state(engine.configs, {"sw1": {"address": "192.0.2.10", "state": "recorded",
                                           "since": 1000}})
    (engine.configs / "hostkeys" / "known_hosts").write_text(_line("192.0.2.10"))
    status = engine.configs / "status"
    status.mkdir(exist_ok=True)
    presented = "SHA256:" + "x" * 43
    assert host_keys.read(settings).devices[0].state == "recorded"
    (status / "sw1").write_text(
        f"1\tsw1\tno_connection\t2000\tIOS\tNet::SSH::HostKeyMismatch\t{presented}\n")
    assert host_keys.read(settings).devices[0].state == "changed"
    # the device presents the recorded key again, and its backup succeeds:
    # an earlier image's hook still wrote the old error for it
    (status / "sw1").write_text(
        f"1\tsw1\tsuccess\t3000\tIOS\tNet::SSH::HostKeyMismatch\t{presented}\n")
    sw1 = host_keys.read(settings).devices[0]
    assert sw1.state == "recorded" and presented not in sw1.why
    assert not [w for w in host_keys.warnings(host_keys.read(settings)) if w.startswith("sw1")]


def test_a_device_whose_model_the_engine_lacks_is_named_on_settings_and_in_the_poll(
        conn, env, engine, requests_dir, client):
    _written(conn, env, engine)
    _engine_state(engine.configs, {
        "sw1": {"address": "192.0.2.10", "state": "recorded", "since": 1000},
        "sw2": {"address": "2001:db8::2", "state": "unknown_model", "model": "procurve"}})
    (engine.configs / "hostkeys" / "known_hosts").write_text(_line("192.0.2.10"))
    settings = load_settings()
    # the engine's own word for one device
    sw1, sw2 = host_keys.read(settings).devices
    assert (sw1.state, sw2.state) == ("recorded", "unknown_model")
    assert "no model procurve" in sw2.why and "no login and no backup" in sw2.why
    assert host_keys.warnings(host_keys.read(settings)) == [f"sw2: {sw2.why}"]
    # the engine's list of models, which says the same for every device
    doc = json.loads((engine.configs / "hostkeys" / "state.json").read_text())
    doc["devices"] = {"sw1": doc["devices"]["sw1"]}
    doc["models"] = ["cisco", "junos", "bad name!"]
    (engine.configs / "hostkeys" / "state.json").write_text(json.dumps(doc))
    view = host_keys.read(settings)
    assert [d.state for d in view.devices] == ["unknown_model", "unknown_model"]
    assert view.models == frozenset({"cisco", "junos"})
    assert view.lacks("ios") and not view.lacks("cisco")
    report = poll.Report(echo=False)
    poll._config_backup(conn, settings, report)
    said = "\n".join(report.lines)
    assert "[warn] config backup engine: sw2: the engine's Oxidized has no model procurve" in said
    assert SECRET not in said
    # Settings marks the model where the login lists its devices
    page = client.get("/settings/logins").text
    assert "the engine&#39;s Oxidized has no model ios" in page
    assert "the engine&#39;s Oxidized has no model procurve" in page
    assert SECRET not in page
    # an engine that hasn't said which models it has: no mark
    doc.pop("models")
    (engine.configs / "hostkeys" / "state.json").write_text(json.dumps(doc))
    assert host_keys.read(settings).models is None
    assert "has no model" not in client.get("/settings/logins").text


def test_the_host_keys_folder_is_never_read_through_a_link(conn, env, engine, requests_dir,
                                                          tmp_path):
    _written(conn, env, engine)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "state.json").write_text(json.dumps(
        {"format": 1, "requests": True, "devices": {}, "forgotten": {}}))
    (elsewhere / "known_hosts").write_text(_line("192.0.2.10"))
    (engine.configs / "hostkeys").symlink_to(elsewhere)
    view = host_keys.read(load_settings())
    assert not view.ready and all(not d.keys for d in view.devices)
    # nor is a name with a slash read at all
    folder = os.open(engine.configs, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in ("hostkeys/state.json", "", ".", ".."):
            with pytest.raises(ValueError):
                config_repo._read_file(folder, name, 100)
            with pytest.raises(ValueError):
                cb._read(folder, name)
    finally:
        os.close(folder)


def test_a_state_file_nested_past_pythons_limits_is_no_state(conn, env, engine, requests_dir,
                                                            client):
    _written(conn, env, engine)
    _engine_state(engine.configs, {})
    (engine.configs / "hostkeys" / "state.json").write_text("[" * 200_000 + "]" * 200_000)
    (engine.configs / "hostkeys" / "known_hosts").write_text(_line("192.0.2.10"))
    assert not host_keys.read(load_settings()).ready
    # forgetting says why it can't, and Settings shows: never a server error
    with pytest.raises(host_keys.Unavailable):
        host_keys.forget(conn, load_settings(), "sw1", "operator")
    r = client.post("/settings/logins/host-key/forget", data={"device": "sw1"}, headers=SAME)
    assert r.status_code == 409
    assert client.get("/settings/logins").status_code == 200


def test_nothing_is_read_while_patchbay_doesnt_write_the_config(conn, env, engine):
    _two(conn, env)
    (engine.configs / "config").write_text("hand-written\n")
    assert host_keys.read(load_settings()) is None
    assert host_keys.warnings(None) == []


# --- forgetting a key ------------------------------------------------------------

def test_forgetting_writes_a_request_with_no_secret_and_records_it(conn, env, engine, requests_dir):
    _written(conn, env, engine)
    _engine_state(engine.configs, {})
    (engine.configs / "hostkeys" / "known_hosts").write_text(_line("192.0.2.10"))
    host_keys.forget(conn, load_settings(), "sw1", "operator")
    [req] = list(requests_dir.iterdir())
    assert req.name.startswith("host-key-forget-") and oct(req.stat().st_mode)[-3:] == "600"
    doc = json.loads(req.read_text())
    assert (doc["format"], doc["forget"], doc["name"], doc["address"]) == (
        1, "host-key", "sw1", "192.0.2.10")
    # it names the keys that it forgets
    assert doc["keys"] == [k.fingerprint for k in host_keys.read(load_settings()).devices[0].keys]
    assert SECRET not in req.read_text()
    assert any(h["new"] == "sw1 at 192.0.2.10: forgotten" for h in st.history(conn, 10))
    assert host_keys.read(load_settings()).devices[0].state == "forgetting"
    # once the engine has done it, it isn't pending
    _engine_state(engine.configs, {}, forgotten={doc["nonce"]: {"name": "sw1", "at": 1}})
    assert host_keys.read(load_settings()).devices[0].state == "recorded"


@pytest.mark.parametrize("why,setup", [
    ("doesn't see its requests volume", lambda c: _engine_state(c, {}, requests=False)),
    ("no host key recorded", lambda c: _engine_state(c, {})),
])
def test_forgetting_is_refused_when_it_couldnt_work(conn, env, engine, requests_dir, why, setup):
    _written(conn, env, engine)
    setup(engine.configs)
    if "requests" in why:
        (engine.configs / "hostkeys" / "known_hosts").write_text(_line("192.0.2.10"))
    with pytest.raises(host_keys.Unavailable, match=why):
        host_keys.forget(conn, load_settings(), "sw1", "operator")
    assert not list(requests_dir.iterdir())
    assert not any("forgotten" in str(h["new"]) for h in st.history(conn, 10))


def test_a_signed_in_session_forgets_a_key_from_settings(client, conn, env, engine, requests_dir):
    _written(conn, env, engine)
    _engine_state(engine.configs, {"sw1": {"address": "192.0.2.10", "state": "recorded",
                                           "since": 1}})
    (engine.configs / "hostkeys" / "known_hosts").write_text(_line("192.0.2.10"))
    page = client.get("/settings/logins").text
    assert host_keys.fingerprint(ED_A) in page and 'id="hostkeys"' in page
    assert "Forget key" in page and SECRET not in page
    assert 'data-confirm="Forget the SSH host key of sw1?' in page
    # another site can't
    r = client.post("/settings/logins/host-key/forget", data={"device": "sw1"})
    assert r.status_code == 403 and not list(requests_dir.iterdir())
    r = client.post("/settings/logins/host-key/forget", data={"device": "sw1"}, headers=SAME)
    assert r.status_code == 303 and r.headers["location"].endswith("#hostkeys")
    assert len(list(requests_dir.iterdir())) == 1
    assert "sw1 at 192.0.2.10: forgotten" in client.get("/settings/file").text
    r = client.post("/settings/logins/host-key/forget", data={"device": "nope"}, headers=SAME)
    assert r.status_code == 409


def test_with_sign_in_off_nobody_forgets_a_key(clean_env, engine, requests_dir):
    from patchbay import web
    with TestClient(web.app, follow_redirects=False) as c:
        r = c.post("/settings/logins/host-key/forget", data={"device": "sw1"}, headers=SAME)
    assert r.status_code == 403 and not list(requests_dir.iterdir())


# --- the fingerprints that patchbay saw (#460) -----------------------------------------

FP_A, FP_B = host_keys.fingerprint(ED_A), host_keys.fingerprint(ED_B)
FP_C = host_keys.fingerprint(_blob("ssh-ed25519", b"C" * 32))


def _history(conn):
    return {(r[0], r[1], r[2]): r[3] for r in conn.execute(
        "SELECT name, address, fingerprint, state FROM host_key_history")}


def _poll(conn) -> str:
    report = poll.Report(echo=False)
    poll._config_backup(conn, load_settings(), report)
    return "\n".join(report.lines)


def _recorded(engine, blob=ED_A, devices=None, forgotten=None):
    _engine_state(engine.configs, devices or {"sw1": {"address": "192.0.2.10",
                                                      "state": "recorded", "since": 1000}},
                  forgotten=forgotten)
    (engine.configs / "hostkeys" / "known_hosts").write_text(_line("192.0.2.10", blob))


def _sw1(conn):
    return host_keys.read(load_settings(), conn=conn).devices[0]


def test_the_poll_records_the_first_key_and_warns_when_it_changes_unasked(conn, env, engine,
                                                                         requests_dir, client):
    """The engine lost its hostkeys folder and trusted the next key: patchbay
    remembers the earlier one, and says so until the key is forgotten."""
    _written(conn, env, engine)
    _recorded(engine)
    assert "sw1" not in _poll(conn)
    assert _history(conn) == {("sw1", "192.0.2.10", FP_A): "trusted"}
    # without the database, nothing to compare with
    _recorded(engine, ED_B)
    assert host_keys.read(load_settings()).devices[0].state == "recorded"
    sw1 = _sw1(conn)
    assert (sw1.state, sw1.was, sw1.confirm) == ("unexpected", (FP_A,), FP_B)
    assert "without a forget request" in sw1.why and FP_A in sw1.why and FP_B in sw1.why
    # the poll says so, and doesn't take the new key: the next poll says it again
    for _ in range(2):
        said = _poll(conn)
        assert f"[warn] config backup engine: sw1: {sw1.why}" in said
        assert _history(conn) == {("sw1", "192.0.2.10", FP_A): "trusted"}
    # Settings shows it, and its Forget key confirms the key that it shows
    page = client.get("/settings/logins").text
    assert "without a forget request" in page
    assert f'name="fingerprint" value="{FP_B}"' in page
    assert f"only if its fingerprint is {FP_B}" in page
    # a page writes nothing
    before = _history(conn)
    client.get("/settings/logins")
    assert _history(conn) == before


def test_forgetting_an_unexpected_key_expects_it_and_the_warning_clears(conn, env, engine,
                                                                       requests_dir, client):
    _written(conn, env, engine)
    _recorded(engine)
    _poll(conn)
    _recorded(engine, ED_B)
    # a page that showed another key, or none: refused, nothing written
    for shown in ("", FP_A):
        r = client.post("/settings/logins/host-key/forget",
                        data={"device": "sw1", "fingerprint": shown}, headers=SAME)
        assert r.status_code == 409 and "Reload the page" in r.text
    assert not list(requests_dir.iterdir())
    r = client.post("/settings/logins/host-key/forget",
                    data={"device": "sw1", "fingerprint": FP_B}, headers=SAME)
    assert r.status_code == 303 and "hostkey=expecting" in r.headers["location"]
    [req] = list(requests_dir.iterdir())
    doc = json.loads(req.read_text())
    assert (doc["keys"], doc["expect"]) == ([FP_B], FP_B)
    assert _history(conn) == {("sw1", "192.0.2.10", FP_A): "forgotten",
                              ("sw1", "192.0.2.10", FP_B): "expected"}
    assert f"sw1 at 192.0.2.10: forgotten; the engine records only {FP_B}" in client.get(
        "/settings/file").text
    assert _sw1(conn).state == "forgetting"
    _poll(conn)     # a pending request: nothing recorded
    assert _history(conn)[("sw1", "192.0.2.10", FP_B)] == "expected"
    # the engine did it, and recorded the key again
    _recorded(engine, ED_B, forgotten={doc["nonce"]: {"name": "sw1", "at": 1}})
    assert _sw1(conn).state == "recorded"
    assert "sw1" not in _poll(conn)
    assert _history(conn) == {("sw1", "192.0.2.10", FP_A): "forgotten",
                              ("sw1", "192.0.2.10", FP_B): "trusted"}


def test_an_engine_that_records_another_key_than_the_expected_one_warns(conn, env, engine,
                                                                       requests_dir):
    """Oxidized refused a key, and the operator confirmed it: an engine of an
    earlier release ignores `expect` and records whatever comes next."""
    _written(conn, env, engine)
    _recorded(engine)
    _poll(conn)
    (engine.configs / "status").mkdir(exist_ok=True)
    (engine.configs / "status" / "sw1").write_text(
        f"1\tsw1\tno_connection\t2000\tIOS\tNet::SSH::HostKeyMismatch\t{FP_B}\n")
    sw1 = _sw1(conn)
    assert (sw1.state, sw1.confirm) == ("changed", FP_B)
    assert "the engine then records only this key" in sw1.why
    with pytest.raises(host_keys.Unavailable, match="Reload the page"):
        host_keys.forget(conn, load_settings(), "sw1", "operator")
    host_keys.forget(conn, load_settings(), "sw1", "operator", FP_B)
    doc = json.loads(next(requests_dir.iterdir()).read_text())
    assert (doc["keys"], doc["expect"]) == ([FP_A], FP_B)
    (engine.configs / "status" / "sw1").unlink()
    _recorded(engine, _blob("ssh-ed25519", b"C" * 32),
              forgotten={doc["nonce"]: {"name": "sw1", "at": 1}})
    sw1 = _sw1(conn)
    assert (sw1.state, sw1.was) == ("unexpected", (FP_B,))
    assert "sw1: its SSH host key changed without a forget request" in _poll(conn)
    assert ("sw1", "192.0.2.10", FP_C) not in _history(conn)


def test_a_key_that_the_engine_declined_is_shown_and_can_be_confirmed(conn, env, engine,
                                                                     requests_dir, client):
    _written(conn, env, engine)
    _engine_state(engine.configs, {"sw1": {"address": "192.0.2.10", "state": "waiting",
                                           "tried": 1000, "refused": FP_C, "expect": FP_B}})
    sw1 = _sw1(conn)
    assert (sw1.state, sw1.presented, sw1.expect, sw1.confirm) == ("refused", FP_C, FP_B, FP_C)
    assert FP_C in sw1.why and FP_B in sw1.why and "no login" in sw1.why
    assert f"sw1: {sw1.why}" in host_keys.warnings(host_keys.read(load_settings()))
    page = client.get("/settings/logins").text
    assert "Forget key" in page and f'name="fingerprint" value="{FP_C}"' in page
    r = client.post("/settings/logins/host-key/forget",
                    data={"device": "sw1", "fingerprint": FP_C}, headers=SAME)
    assert r.status_code == 303
    doc = json.loads(next(requests_dir.iterdir()).read_text())
    assert (doc["keys"], doc["expect"]) == ([], FP_C)
    # what the engine says about another address, or a field that isn't a
    # fingerprint, is no refusal
    for info in ({"address": "192.0.2.99", "refused": FP_C, "expect": FP_B},
                 {"address": "192.0.2.10", "refused": "SHA256:short", "expect": FP_B},
                 {"address": "192.0.2.10", "refused": FP_C}):
        _engine_state(engine.configs, {"sw1": {"state": "waiting", "tried": 1000, **info}},
                      forgotten={doc["nonce"]: {"name": "sw1", "at": 1}})
        assert _sw1(conn).state != "refused"


def test_forgetting_a_recorded_key_without_a_fingerprint_trusts_the_next_one(conn, env, engine,
                                                                            requests_dir):
    _written(conn, env, engine)
    _recorded(engine)
    _poll(conn)
    assert _sw1(conn).confirm == ""
    with pytest.raises(host_keys.Unavailable, match="Reload the page"):
        host_keys.forget(conn, load_settings(), "sw1", "operator", FP_A)
    host_keys.forget(conn, load_settings(), "sw1", "operator")
    doc = json.loads(next(requests_dir.iterdir()).read_text())
    assert "expect" not in doc
    _recorded(engine, ED_B, forgotten={doc["nonce"]: {"name": "sw1", "at": 1}})
    assert _sw1(conn).state == "recorded"
    _poll(conn)
    assert _history(conn) == {("sw1", "192.0.2.10", FP_A): "forgotten",
                              ("sw1", "192.0.2.10", FP_B): "trusted"}


def test_a_forget_while_one_waits_for_the_engine_is_refused(conn, env, engine, requests_dir,
                                                            client):
    """A page loaded before the first request would replace it, and drop the
    key that it expects."""
    _written(conn, env, engine)
    _recorded(engine)
    _poll(conn)
    (engine.configs / "status").mkdir(exist_ok=True)
    (engine.configs / "status" / "sw1").write_text(
        f"1\tsw1\tno_connection\t2000\tIOS\tNet::SSH::HostKeyMismatch\t{FP_B}\n")
    host_keys.forget(conn, load_settings(), "sw1", "operator", FP_B)
    [req] = list(requests_dir.iterdir())
    was = req.read_text()
    assert _sw1(conn).state == "forgetting"
    for shown in ("", FP_B):
        r = client.post("/settings/logins/host-key/forget",
                        data={"device": "sw1", "fingerprint": shown}, headers=SAME)
        assert r.status_code == 409 and "already waits for the engine" in r.text
    assert req.read_text() == was and json.loads(was)["expect"] == FP_B


@pytest.mark.parametrize("how", ["running", "open"])
def test_no_forget_during_a_rename_of_the_device(conn, env, engine, requests_dir, how):
    from patchbay import db, device_rename

    _written(conn, env, engine)
    _recorded(engine)
    if how == "running":
        db.claim_poll_lease(conn, db.lease_owner("rename"))
    else:
        device_rename.begin(conn, "test", 40, "sw1", "office")
    with pytest.raises(host_keys.Unavailable, match="being renamed now"):
        host_keys.forget(conn, load_settings(), "sw1", "test")
    assert list(requests_dir.iterdir()) == [] and _history(conn) == {}
    db.release_poll_lease(conn, db.poll_lease_owner(conn) or "")
    device_rename.drop(conn)
    host_keys.forget(conn, load_settings(), "sw1", "test")
    assert host_keys.rename_waits(conn, load_settings(), "sw1", "192.0.2.10")
    assert host_keys.rename_waits(conn, load_settings(), "sw2", "2001:db8::2") is None


def test_no_forget_by_the_name_from_before_a_rename(conn, env, engine, requests_dir):
    """A page from before the rename, while the engine's list still has the old
    name: the engine would never match the request to the renamed device, and
    would take any key in place of the confirmed one."""
    from patchbay import device_rename

    _written(conn, env, engine)
    _recorded(engine)
    _poll(conn)
    _recorded(engine, ED_B)
    shown = _sw1(conn).confirm
    assert shown
    before = _history(conn)
    device_rename.save(conn, env, "test", "sw1", "office", None)
    assert _sw1(conn).name == "sw1"         # the engine's list, not written since
    for name in ("sw1", "office"):
        with pytest.raises(host_keys.Unavailable, match="Reload the page"):
            host_keys.forget(conn, load_settings(), name, "test", _sw1(conn).confirm)
    assert list(requests_dir.iterdir()) == []
    assert _history(conn) == {("office", *k[1:]): v for k, v in before.items()}
    # with the new list there, the warning is back under the new name, and so is Forget key
    assert cb.write(conn, env, load_settings()).state == "written"
    assert (_sw1(conn).name, _sw1(conn).confirm) == ("office", shown)
    host_keys.forget(conn, load_settings(), "office", "test", shown)
    request, = (json.loads(f.read_text()) for f in requests_dir.iterdir())
    assert (request["name"], request["expect"]) == ("office", shown)


def test_the_history_never_commits_a_callers_transaction(conn, env, engine, requests_dir):
    _written(conn, env, engine)
    _recorded(engine)
    view = host_keys.read(load_settings(), conn=conn)
    conn.execute("INSERT INTO app_state (key, value) VALUES ('caller', 'open')")
    assert conn.in_transaction
    host_keys.record(conn, view)        # records nothing, and leaves it open
    assert conn.in_transaction and _history(conn) == {}
    with pytest.raises(RuntimeError):
        host_keys.forget(conn, load_settings(), "sw1", "operator")
    assert conn.in_transaction and not list(requests_dir.iterdir())
    conn.rollback()
    assert conn.execute("SELECT 1 FROM app_state WHERE key = 'caller'").fetchone() is None
    host_keys.record(conn, view)
    assert _history(conn) == {("sw1", "192.0.2.10", FP_A): "trusted"}


def test_a_forget_saved_after_the_poll_read_the_engine_stands(conn, env, engine, requests_dir):
    """The poll reads, a page forgets the key, then the poll records: the
    forget's marks stay, so the engine's next key isn't taken for a change."""
    _written(conn, env, engine)
    _recorded(engine)
    view = host_keys.read(load_settings(), conn=conn)
    host_keys.forget(conn, load_settings(), "sw1", "operator")
    host_keys.record(conn, view)
    assert _history(conn) == {}
    _poll(conn)         # the request still waits for the engine
    assert _history(conn) == {}
    for f in requests_dir.iterdir():
        f.unlink()
    _poll(conn)
    assert _history(conn) == {("sw1", "192.0.2.10", FP_A): "trusted"}
    view = host_keys.read(load_settings(), conn=conn)
    host_keys.forget(conn, load_settings(), "sw1", "operator")
    host_keys.record(conn, view)
    assert _history(conn) == {("sw1", "192.0.2.10", FP_A): "forgotten"}


def test_the_poll_says_which_device_has_no_key_and_why(conn, env, engine, requests_dir):
    _two(conn, env)
    _engine_state(engine.configs, {"sw1": {"address": "192.0.2.10", "state": "waiting",
                                           "tried": 1000}})
    report = poll.Report(echo=False)
    poll._config_backup(conn, load_settings(), report)
    poll._config_backup(conn, load_settings(), report)
    said = "\n".join(report.lines)
    assert "[warn] config backup engine: sw1: the engine hasn't recorded its SSH host key" in said
    assert SECRET not in said


# --- the engine's image: the host key service ----------------------------------------

def _ruby_ok() -> bool:
    if not shutil.which("ruby"):
        return False
    return subprocess.run(["ruby", "-e", "exit(RUBY_VERSION >= '2.6' ? 0 : 1)"]).returncode == 0


needs_ruby = pytest.mark.skipif(not _ruby_ok(), reason="needs ruby")


# the part of Oxidized that models.rb --local uses, its loader, as
# lib/oxidized/manager.rb has it (the same in 0.38.1 and 1.0.0): the tests
# have no Oxidized of their own
OXIDIZED_LOADER = """module Oxidized
  class Model; end
  class Config
    MODEL_DIR = File.join(__dir__, 'gem')
  end
  class Manager
    def self.load(dir, file, namespace)
      require File.join dir, file + '.rb'
      klass = namespace.constants.find { |const| const.to_s.casecmp(file).zero? }
      return false unless klass
      klass = namespace.const_get klass
      i = klass.new
      i.setup if i.respond_to? :setup
      { file => klass }
    rescue LoadError
      false
    end
  end
end
"""


def _service(tmp_path, keys: dict[str, bytes], mounted=True, check_limit=10):
    """hostkeys.rb, pointed at a folder of the test's own, with a stand-in
    for the key exchange that prints ssh-keyscan's lines (and records whom
    it was asked about in `asked`), a list of models of its own, and the
    image's models.rb to ask Oxidized's loader (OXIDIZED_LOADER)."""
    folder, requests = tmp_path / "ox", tmp_path / "requests"
    folder.mkdir(exist_ok=True)
    requests.mkdir(exist_ok=True)
    fake = tmp_path / "keyscan"
    lines = "".join(_line(a, b) for a, b in keys.items())
    fake.write_text(f"#!/bin/sh\necho \"$@\" >> '{tmp_path / 'asked'}'\ncat <<'EOF'\n{lines}EOF\n")
    fake.chmod(0o755)
    mounts = tmp_path / "mountinfo"
    mounts.write_text(f"1 2 0:1 / {requests} ro - tmpfs x ro\n" if mounted else "")
    models, aliases = tmp_path / "models", tmp_path / "aliases"
    if not models.exists():
        models.write_text("cisco\nios\njunos\n")
    aliases.write_text("cisco ios\n")
    rubylib = tmp_path / "rubylib"
    (rubylib / "gem").mkdir(parents=True, exist_ok=True)
    (rubylib / "oxidized.rb").write_text(OXIDIZED_LOADER)
    for name, cls in (("ios", "IOS"), ("junos", "JunOS")):      # the gem's models
        (rubylib / "gem" / f"{name}.rb").write_text(f"class {cls} < Oxidized::Model; end\n")

    def run():
        return subprocess.run(["ruby", str(IMAGE / "hostkeys.rb"), "--once", "--dir", str(folder),
                               "--requests", str(requests), "--keyscan", str(fake),
                               "--mounts", str(mounts), "--models", str(models),
                               "--aliases", str(aliases), "--checker", str(IMAGE / "models.rb"),
                               "--check-limit", str(check_limit)],
                              capture_output=True, text=True, timeout=60,
                              env={**os.environ, "RUBYLIB": str(rubylib)})
    return folder, requests, run


def _list(*rows):
    return cb.LIST_HEAD + "".join("\t".join(r) + "\n" for r in rows)


@needs_ruby
def test_the_service_records_keys_and_lists_only_devices_that_have_one(tmp_path):
    folder, _, run = _service(tmp_path, {"192.0.2.10": ED_A})
    (folder / "router.db").write_text(_list(
        ("sw1", "192.0.2.10", "ios", "backup", SECRET, ENABLE),
        ("sw2", "192.0.2.11", "ios", "backup", SECRET, "nil")))
    done = run()
    assert done.returncode == 0, done.stderr
    assert SECRET not in done.stdout + done.stderr and ENABLE not in done.stdout + done.stderr
    assert "recorded the SSH host key of sw1" in done.stdout
    keyed = folder / "hostkeys" / "router.db"
    assert oct(keyed.stat().st_mode)[-3:] == "400"
    lines = keyed.read_text().splitlines()
    assert lines[0] == cb.MARK and lines[-1] == f"sw1\t192.0.2.10\tios\tbackup\t{SECRET}\t{ENABLE}"
    assert "sw2" not in keyed.read_text()
    assert host_keys.parse_known((folder / "hostkeys" / "known_hosts").read_text()) == {
        "192.0.2.10": [host_keys.Key("ED25519", host_keys.fingerprint(ED_A))]}
    state = json.loads((folder / "hostkeys" / "state.json").read_text())
    assert state["requests"] is True
    assert state["devices"]["sw1"]["state"] == "recorded"
    assert state["devices"]["sw2"]["state"] == "waiting" and state["devices"]["sw2"]["tried"]
    assert SECRET not in json.dumps(state)


@needs_ruby
def test_a_recorded_key_is_kept_and_never_replaced(tmp_path):
    folder, _, run = _service(tmp_path, {"192.0.2.10": ED_A})
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", "p", "nil")))
    run()
    # the device presents another key now: the service keeps the first one,
    # and Oxidized refuses the new one
    _, _, run2 = _service(tmp_path, {"192.0.2.10": ED_B})
    run2()
    keys = host_keys.parse_known((folder / "hostkeys" / "known_hosts").read_text())
    assert keys["192.0.2.10"] == [host_keys.Key("ED25519", host_keys.fingerprint(ED_A))]


@needs_ruby
def test_a_request_forgets_the_key_once(tmp_path):
    folder, requests, run = _service(tmp_path, {"192.0.2.10": ED_A})
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", "p", "nil")))
    run()
    nonce = "a" * 32
    (requests / "host-key-forget-0123456789abcdef.json").write_text(json.dumps(
        {"format": 1, "forget": "host-key", "name": "sw1", "address": "192.0.2.10",
         "keys": [host_keys.fingerprint(ED_A)], "nonce": nonce,
         "requested": "2026-12-13T00:00:00Z"}))
    _, _, run2 = _service(tmp_path, {"192.0.2.10": ED_B})
    done = run2()
    assert "forgot the SSH host key of sw1" in done.stdout
    state = json.loads((folder / "hostkeys" / "state.json").read_text())
    assert nonce in state["forgotten"]
    # the device leaves Oxidized's list until it is asked again, after a minute
    assert "sw1" not in (folder / "hostkeys" / "router.db").read_text()
    assert (folder / "hostkeys" / "known_hosts").read_text() == ""
    # the same request again changes nothing
    done = run2()
    assert "forgot" not in done.stdout


@needs_ruby
@pytest.mark.parametrize("name", ["sw1\nforged line", "sw1 at 192.0.2.99", "", "-sw1", "x" * 254,
                                  "sw1\x1b[2J", "sw1\u2028x"])
def test_a_request_whose_name_isnt_a_devices_is_ignored(tmp_path, name):
    """The name goes into the engine's log and state.json: a request whose
    name patchbay's settings wouldn't take is no request."""
    folder, requests, run = _service(tmp_path, {"192.0.2.10": ED_A})
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", "p", "nil")))
    run()
    (requests / "host-key-forget-0123456789abcdef.json").write_text(json.dumps(
        {"format": 1, "forget": "host-key", "name": name, "address": "192.0.2.10",
         "keys": [host_keys.fingerprint(ED_A)], "nonce": "b" * 32,
         "requested": "2026-12-13T00:00:00Z"}))
    done = run()
    assert "forgot" not in done.stdout and "forged" not in done.stdout
    assert json.loads((folder / "hostkeys" / "state.json").read_text())["forgotten"] == {}
    assert (folder / "hostkeys" / "known_hosts").read_text() == _line("192.0.2.10")


@needs_ruby
def test_a_request_with_bytes_that_arent_utf8_stops_no_pass(tmp_path):
    folder, requests, run = _service(tmp_path, {"192.0.2.10": ED_A, "192.0.2.11": ED_A})
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", "p", "nil")))
    run()
    (requests / "host-key-forget-0123456789abcdef.json").write_bytes(
        b'{"format": 1, "forget": "host-key", "name": "sw1\xff", "address": "192.0.2.10", '
        b'"keys": ["' + host_keys.fingerprint(ED_A).encode() + b'"], "nonce": "' + b"c" * 32 + b'"}')
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", "p", "nil"),
                                            ("sw2", "192.0.2.11", "ios", "u", "p", "nil")))
    done = run()
    assert "failed" not in done.stdout and "forgot" not in done.stdout, done.stdout + done.stderr
    assert "sw2\t192.0.2.11" in (folder / "hostkeys" / "router.db").read_text()


@needs_ruby
def test_a_request_read_again_removes_no_key_recorded_since(tmp_path):
    """A request names the keys it forgets: with state.json lost, the engine
    reads it again, and keeps the key that it recorded after it."""
    folder, requests, run = _service(tmp_path, {"192.0.2.10": ED_B})
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", "p", "nil")))
    run()
    (requests / "host-key-forget-0123456789abcdef.json").write_text(json.dumps(
        {"format": 1, "forget": "host-key", "name": "sw1", "address": "192.0.2.10",
         "keys": [host_keys.fingerprint(ED_A)], "nonce": "c" * 32,
         "requested": "2026-12-13T00:00:00Z"}))
    (folder / "hostkeys" / "state.json").unlink()
    done = run()
    assert "forgot" not in done.stdout
    assert host_keys.parse_known((folder / "hostkeys" / "known_hosts").read_text()) == {
        "192.0.2.10": [host_keys.Key("ED25519", host_keys.fingerprint(ED_B))]}
    assert "sw1" in (folder / "hostkeys" / "router.db").read_text()
    # a request that names no key is no request
    (requests / "host-key-forget-0123456789abcdef.json").write_text(json.dumps(
        {"format": 1, "forget": "host-key", "name": "sw1", "address": "192.0.2.10",
         "nonce": "d" * 32, "requested": "2026-12-13T00:00:00Z"}))
    run()
    assert "d" * 32 not in json.loads((folder / "hostkeys" / "state.json").read_text())["forgotten"]


def _forget(requests, keys, nonce, file="host-key-forget-0123456789abcdef.json", **extra):
    (requests / file).write_text(json.dumps(
        {"format": 1, "forget": "host-key", "name": "sw1", "address": "192.0.2.10",
         "keys": keys, "nonce": nonce, "requested": "2026-12-13T00:00:00Z", **extra}))


def _ask_again(folder):
    """The minute before the service asks a device again, gone by."""
    path = folder / "hostkeys" / "state.json"
    doc = json.loads(path.read_text())
    for info in doc["devices"].values():
        info["tried"] = 1
    path.write_text(json.dumps(doc))


def _hold_over(folder):
    """The seconds that a device whose line changed stays out, gone by."""
    path = folder / "hostkeys" / "state.json"
    doc = json.loads(path.read_text())
    for info in doc["devices"].values():
        if "listed" in info:
            info["listed"] -= 15
    path.write_text(json.dumps(doc))


@needs_ruby
def test_a_request_that_expects_a_key_records_only_that_one(tmp_path):
    """#460: the key that Oxidized refused, which the operator confirmed, is
    the only one that the engine records after it forgets the old one."""
    folder, requests, run = _service(tmp_path, {"192.0.2.10": ED_A})
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", SECRET, "nil")))
    run()
    _forget(requests, [FP_A], "e" * 32, expect=FP_B)
    # the device presents yet another key: declined, and the device stays out
    _, _, run_c = _service(tmp_path, {"192.0.2.10": _blob("ssh-ed25519", b"C" * 32)})
    done = run_c()
    assert "forgot the SSH host key of sw1" in done.stdout
    state = json.loads((folder / "hostkeys" / "state.json").read_text())
    assert state["forgotten"]["e" * 32]["types"] == ["ssh-ed25519"]
    _ask_again(folder)
    done = run_c()
    said = f"didn't record the SSH host key that sw1 at 192.0.2.10 presented ({FP_C})"
    assert said in done.stdout and FP_B in done.stdout and SECRET not in done.stdout
    assert (folder / "hostkeys" / "known_hosts").read_text() == ""
    assert "sw1" not in (folder / "hostkeys" / "router.db").read_text()
    sw1 = json.loads((folder / "hostkeys" / "state.json").read_text())["devices"]["sw1"]
    assert (sw1["state"], sw1["refused"], sw1["expect"]) == ("waiting", FP_C, FP_B)
    # asked again, it says so once, and keeps saying it in state.json
    _ask_again(folder)
    done = run_c()
    assert said not in done.stdout
    assert json.loads((folder / "hostkeys" / "state.json").read_text())[
        "devices"]["sw1"]["refused"] == FP_C
    # the device presents the expected key: recorded
    _, _, run_b = _service(tmp_path, {"192.0.2.10": ED_B})
    _ask_again(folder)
    run_b()
    assert host_keys.parse_known((folder / "hostkeys" / "known_hosts").read_text()) == {
        "192.0.2.10": [host_keys.Key("ED25519", FP_B)]}
    sw1 = json.loads((folder / "hostkeys" / "state.json").read_text())["devices"]["sw1"]
    assert sw1["state"] == "recorded" and "refused" not in sw1
    assert "sw1\t192.0.2.10" in (folder / "hostkeys" / "router.db").read_text()


@needs_ruby
def test_a_request_that_forgets_no_key_confirms_the_declined_one(tmp_path):
    folder, requests, run = _service(tmp_path, {"192.0.2.10": ED_B})
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", "p", "nil")))
    _forget(requests, [], "e" * 32, expect=FP_A)
    run()
    assert json.loads((folder / "hostkeys" / "state.json").read_text())[
        "devices"]["sw1"]["refused"] == FP_B
    _forget(requests, [], "f" * 32, expect=FP_B)
    # a request that expects another key: the key declined for the last one
    # isn't said again before the device is asked
    run()
    assert "refused" not in json.loads((folder / "hostkeys" / "state.json").read_text())[
        "devices"]["sw1"]
    _ask_again(folder)
    run()
    assert host_keys.parse_known((folder / "hostkeys" / "known_hosts").read_text()) == {
        "192.0.2.10": [host_keys.Key("ED25519", FP_B)]}
    # with the key recorded, a lost known_hosts takes the same key only
    (folder / "hostkeys" / "known_hosts").write_text("")
    _, _, run_a = _service(tmp_path, {"192.0.2.10": ED_A})
    _ask_again(folder)
    run_a()
    assert (folder / "hostkeys" / "known_hosts").read_text() == ""


@needs_ruby
@pytest.mark.parametrize("extra", [{"expect": "SHA256:short"}, {"expect": ["x"]},
                                   {"keys": []}, {"keys": [], "expect": None}])
def test_a_request_with_a_bad_expected_key_or_nothing_to_do_is_ignored(tmp_path, extra):
    folder, requests, run = _service(tmp_path, {"192.0.2.10": ED_A})
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", "p", "nil")))
    run()
    _forget(requests, **{"keys": [FP_A], "nonce": "e" * 32, **extra})
    done = run()
    assert "forgot" not in done.stdout
    assert json.loads((folder / "hostkeys" / "state.json").read_text())["forgotten"] == {}
    assert (folder / "hostkeys" / "known_hosts").read_text() == _line("192.0.2.10")


@needs_ruby
def test_a_request_of_a_device_that_left_the_address_holds_nothing_back(tmp_path):
    """A request stays until patchbay writes another for the device: one of a
    device that patchbay removed, or that moved, never makes the engine
    decline the key of the device at that address now."""
    folder, requests, run = _service(tmp_path, {"192.0.2.10": _blob("ssh-ed25519", b"C" * 32),
                                                "192.0.2.11": _blob("ssh-ed25519", b"C" * 32)})
    # sw1 was at 192.0.2.10, expecting FP_B; now sw2 is there
    _forget(requests, [FP_A], "e" * 32, file="host-key-forget-ffffffffffffffff.json", expect=FP_B)
    (folder / "router.db").write_text(_list(("sw2", "192.0.2.10", "ios", "u", "p", "nil")))
    done = run()
    assert "didn't record" not in done.stdout
    assert host_keys.parse_known((folder / "hostkeys" / "known_hosts").read_text()) == {
        "192.0.2.10": [host_keys.Key("ED25519", FP_C)]}
    # sw2's own request counts, whichever file sorts last
    (folder / "hostkeys" / "known_hosts").write_text("")
    (requests / "host-key-forget-0000000000000000.json").write_text(json.dumps(
        {"format": 1, "forget": "host-key", "name": "sw2", "address": "192.0.2.10",
         "keys": [], "nonce": "f" * 32, "requested": "2026-12-13T00:00:00Z", "expect": FP_C}))
    _ask_again(folder)
    done = run()
    assert "didn't record" not in done.stdout
    assert host_keys.parse_known((folder / "hostkeys" / "known_hosts").read_text()) == {
        "192.0.2.10": [host_keys.Key("ED25519", FP_C)]}
    # sw1 moved to 192.0.2.11: its request for 192.0.2.10 doesn't follow it
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.11", "ios", "u", "p", "nil")))
    _ask_again(folder)
    done = run()
    assert "didn't record" not in done.stdout
    assert FP_C in [k.fingerprint for k in host_keys.parse_known(
        (folder / "hostkeys" / "known_hosts").read_text())["192.0.2.11"]]


# fetch_expected with a stand-in for the key exchange and the clock: each
# exchange takes `cost` seconds, and the device has a key of each type
FETCH_STUB = r"""
require ARGV[0]
class PatchbayHostKeys
  attr_reader :calls
  def monotonic
    @now ||= 0.0
  end

  def fetch(address, prefer = nil, limit = FETCH_MAX)
    (@calls ||= []) << [Array(prefer).first, limit]
    @now = monotonic + [limit, Float(ENV['COST'])].min
    type = host_key_order(prefer).first || 'ssh-ed25519'
    type = 'ssh-rsa' if type.start_with?('rsa-sha2')
    blob = [type.bytesize].pack('N') + type + [4].pack('N') + type[-4..]
    "#{address} #{type} #{Base64.strict_encode64(blob)}"
  end
end
s = PatchbayHostKeys.new(dir: '/nonexistent', requests: '/x', keyscan: nil)
want = { 'fingerprint' => ENV['WANT'], 'types' => ['ecdsa-sha2-nistp256'] }
line = s.fetch_expected('192.0.2.10', want)
puts s.fingerprint(line)
s.calls.each { |c| puts c.join(' ') }
"""


def _stub_fetch(want: str, cost: float) -> list[str]:
    done = subprocess.run(["ruby", "-e", FETCH_STUB, str(IMAGE / "hostkeys.rb")],
                          capture_output=True, text=True, timeout=30,
                          env={**os.environ, "WANT": want, "COST": str(cost)})
    assert done.returncode == 0, done.stderr
    return done.stdout.splitlines()


def _stub_print(kind: str) -> str:
    tail = kind[-4:].encode()
    return host_keys.fingerprint(_blob(kind, tail))


@needs_ruby
def test_the_other_key_types_are_asked_within_the_time_left():
    # the forgotten type first, then each other type until the expected key
    out = _stub_fetch(_stub_print("ssh-rsa"), 1)
    assert out[0] == _stub_print("ssh-rsa")
    assert out[1:] == ["ecdsa-sha2-nistp256 20", "ssh-ed25519 20", "ecdsa-sha2-nistp384 19.0",
                       "ecdsa-sha2-nistp521 18.0", "ssh-rsa 17.0"]
    # slow exchanges: each gets only the time left, and the asking stops
    # within EXPECT_MAX seconds of the first one, with the first key
    out = _stub_fetch("SHA256:" + "Q" * 43, 15)
    assert out[0] == _stub_print("ecdsa-sha2-nistp256")
    assert out[1:] == ["ecdsa-sha2-nistp256 20", "ssh-ed25519 20", "ecdsa-sha2-nistp384 5.0"]


@needs_ruby
def test_the_key_exchange_asks_first_for_the_type_of_the_key_forgotten():
    """As net-ssh does for a key on file, so the engine sees the key that
    Oxidized saw: an RSA key signs with the SHA-2 algorithms first."""
    code = ("require ARGV[0]; s = PatchbayHostKeys.new(dir: '/nonexistent', requests: '/x', "
            "keyscan: nil); puts s.host_key_order(%w[ssh-rsa bogus ecdsa-sha2-nistp256]).join(',');"
            " puts s.host_key_order(nil).inspect")
    done = subprocess.run(["ruby", "-e", code, str(IMAGE / "hostkeys.rb")],
                          capture_output=True, text=True, timeout=30)
    assert done.stdout.splitlines() == [
        "rsa-sha2-512,rsa-sha2-256,ssh-rsa,ecdsa-sha2-nistp256", "[]"], done.stderr
    text = (IMAGE / "hostkeys.rb").read_text()
    assert "opts[:host_key] = order unless order.empty?" in text
    assert "fetch_expected(a, expected[host(a)])" in text


@needs_ruby
def test_without_the_requests_volume_the_service_says_so_and_forgets_nothing(tmp_path):
    folder, requests, run = _service(tmp_path, {"192.0.2.10": ED_A}, mounted=False)
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", "p", "nil")))
    (requests / "host-key-forget-0123456789abcdef.json").write_text(json.dumps(
        {"format": 1, "forget": "host-key", "name": "sw1", "address": "192.0.2.10",
         "keys": [host_keys.fingerprint(ED_A)], "nonce": "b" * 32,
         "requested": "2026-12-13T00:00:00Z"}))
    run()
    run()
    assert json.loads((folder / "hostkeys" / "state.json").read_text())["requests"] is False
    assert (folder / "hostkeys" / "known_hosts").read_text().strip()


@needs_ruby
def test_the_service_leaves_a_hand_written_list_alone(tmp_path):
    folder, _, run = _service(tmp_path, {"192.0.2.10": ED_A})
    (folder / "router.db").write_text("sw1:192.0.2.10:ios\n")
    (folder / "hostkeys").mkdir()
    (folder / "hostkeys" / "router.db").write_text("old copy with logins\n")
    done = run()
    assert done.returncode == 0
    # its copy of a list that isn't patchbay's anymore goes
    assert not (folder / "hostkeys" / "router.db").exists()
    assert not (folder / "hostkeys" / "known_hosts").exists()


@needs_ruby
def test_a_device_whose_model_oxidized_hasnt_got_stays_out_of_its_list(tmp_path):
    """Oxidized logs the whole node, logins included, for a model that it
    hasn't got (nodes.rb, `rescue ModelNotFound`): such a device never
    reaches its list, nor is it asked for its key, and state.json names it."""
    folder, _, run = _service(tmp_path, {"192.0.2.10": ED_A, "192.0.2.11": ED_A,
                                         "192.0.2.12": ED_A, "192.0.2.13": ED_A})
    (folder / "model").mkdir()
    (folder / "model" / "mine.rb").write_text("puts 'loaded'\nclass Mine < Oxidized::Model; end\n")
    (folder / "model" / "linked.rb").symlink_to(folder / "model" / "mine.rb")
    # a file that Oxidized's loader doesn't take: its class has another name,
    # so Oxidized would fall back to its own models and log the node
    (folder / "model" / "foo.rb").write_text("class FooModel < Oxidized::Model; end\n")
    (folder / "router.db").write_text(_list(
        ("sw1", "192.0.2.10", "ios", "backup", SECRET, ENABLE),
        ("sw2", "192.0.2.11", "iso", "backup", SECRET, ENABLE),       # a typo
        ("sw3", "192.0.2.12", "cisco", "backup", SECRET, ENABLE),     # one of Oxidized's aliases
        ("sw4", "192.0.2.13", "mine", "backup", SECRET, ENABLE),      # the engine's own model
        ("sw5", "192.0.2.14", "linked", "backup", SECRET, ENABLE),    # ...but never through a link
        ("sw6", "192.0.2.15", "foo", "backup", SECRET, ENABLE)))      # ...nor one it can't load
    done = run()
    assert done.returncode == 0, done.stderr
    out = done.stdout + done.stderr
    assert SECRET not in out and ENABLE not in out and "loaded" not in out
    assert "left sw2 out of Oxidized's list: Oxidized has no model iso" in out
    assert "left sw5 out" in out
    assert ("left sw6 out of Oxidized's list: Oxidized's loader doesn't take model/foo.rb, "
            "which needs to load and define a model class named foo in any case") in out
    keyed = (folder / "hostkeys" / "router.db").read_text()
    assert [ln.split("\t")[0] for ln in keyed.splitlines()[3:]] == ["sw1", "sw3", "sw4"]
    # nobody asked sw2 or sw5 for a key
    asked = (tmp_path / "asked").read_text()
    assert "192.0.2.11" not in asked and "192.0.2.14" not in asked and "192.0.2.10" in asked
    state = json.loads((folder / "hostkeys" / "state.json").read_text())
    assert state["devices"]["sw2"] == {"address": "192.0.2.11", "state": "unknown_model",
                                       "model": "iso"}
    assert state["devices"]["sw5"]["state"] == "unknown_model"
    assert state["devices"]["sw6"] == {"address": "192.0.2.15", "state": "unknown_model",
                                       "model": "foo", "model_file": True}
    assert state["models"] == ["cisco", "ios", "junos", "mine"]
    assert state["local_models"]["models"] == ["mine"]
    assert SECRET not in json.dumps(state) and ENABLE not in json.dumps(state)
    # said once, not at every pass
    assert "left sw2" not in run().stdout
    # a model file appears for sw2's typo, and the loader doesn't take it:
    # said again, with the new reason
    (folder / "model" / "iso.rb").write_text("class IsoModel < Oxidized::Model; end\n")
    assert "left sw2 out of Oxidized's list: Oxidized's loader doesn't take model/iso.rb" in run().stdout
    # the model fixed: the engine lists it as soon as it has its key
    (folder / "router.db").write_text(_list(
        ("sw2", "192.0.2.11", "ios", "backup", SECRET, ENABLE)))
    run()
    assert "sw2\t192.0.2.11\tios" in (folder / "hostkeys" / "router.db").read_text()


@needs_ruby
def test_a_model_is_one_of_oxidizeds_and_a_file_that_fails_to_load_counts_not(tmp_path):
    """The loader takes any top-level constant with the file's name, so
    model/set.rb finds Ruby's Set, and Oxidized fails on each run. A file
    that replaces one of the image's models and fails to load stops
    Oxidized: that model and its aliases no longer count. One that loads
    without the class leaves the model to the gem's file, as the loader
    does, in the same process: the gem's file must still load after it and
    define the model. A file named after an alias is never loaded."""
    folder, _, run = _service(tmp_path, {f"192.0.2.{n}": ED_A for n in range(10, 14)})
    model = folder / "model"
    model.mkdir()
    (model / "set.rb").write_text("require 'set'\n")
    (model / "ios.rb").write_text("class IOS < Oxidized::Model\n  def oops(\nend\n")
    (model / "junos.rb").write_text("# the gem's model, as it is\n")
    (model / "cisco.rb").write_text("raise 'never loaded'\n")
    (folder / "router.db").write_text(_list(
        ("sw1", "192.0.2.10", "set", "u", SECRET, "nil"),
        ("sw2", "192.0.2.11", "ios", "u", SECRET, "nil"),
        ("sw3", "192.0.2.12", "cisco", "u", SECRET, "nil"),
        ("sw4", "192.0.2.13", "junos", "u", SECRET, "nil")))

    def listed():
        keyed = (folder / "hostkeys" / "router.db").read_text().splitlines()[3:]
        return [ln.split("\t")[0] for ln in keyed]
    done = run()
    assert done.returncode == 0, done.stderr
    assert listed() == ["sw4"]
    assert "left sw1 out of Oxidized's list: Oxidized's loader doesn't take model/set.rb" in done.stdout
    assert "left sw2 out of Oxidized's list: Oxidized's loader doesn't take model/ios.rb" in done.stdout
    assert ("left sw3 out of Oxidized's list: Oxidized maps cisco to ios, and its loader doesn't "
            "take model/ios.rb") in done.stdout
    state = json.loads((folder / "hostkeys" / "state.json").read_text())
    assert state["models"] == ["junos"] and state["local_models"]["models"] == ["junos"]
    assert [state["devices"][n]["state"] for n in ("sw1", "sw2", "sw3", "sw4")] == [
        "unknown_model", "unknown_model", "unknown_model", "recorded"]
    # the file fixed: ios, and its alias, count again
    (model / "ios.rb").write_text("class IOS < Oxidized::Model; end\n")
    run()
    assert listed() == ["sw2", "sw3", "sw4"]
    # a file without the class that keeps the gem's file from defining
    # it: the loader falls back to the gem's file, and finds no model
    (model / "junos.rb").write_text(
        "class Oxidized::Model\n  def self.inherited(_)\n    raise 'no'\n  end\nend\n")
    done = run()
    assert listed() == ["sw2", "sw3"]
    assert "left sw4 out of Oxidized's list: Oxidized's loader doesn't take model/junos.rb" in done.stdout
    (model / "junos.rb").write_text("module Kernel\n  def require(_)\n    false\n  end\nend\n")
    run()
    assert listed() == ["sw2", "sw3"]
    # a class of that name that isn't one of Oxidized's models
    (model / "junos.rb").write_text("class JunOS; end\n")
    run()
    assert listed() == ["sw2", "sw3"]
    # a link, which the loader follows, even to a good file; and its aliases
    (tmp_path / "aliases").write_text("cisco ios\n")
    good = tmp_path / "junos.rb"
    good.write_text("class JUNOS < Oxidized::Model; end\n")
    (model / "junos.rb").unlink()
    (model / "junos.rb").symlink_to(good)
    (model / "ios.rb").unlink()
    (model / "ios.rb").symlink_to(good)
    done = run()
    assert listed() == []       # sw4 stays out, said once already
    assert "left sw2 out of Oxidized's list: model/ios.rb isn't a plain file" in done.stdout
    assert "left sw3 out of Oxidized's list: Oxidized maps cisco to ios" in done.stdout


@needs_ruby
def test_a_model_file_whose_name_isnt_utf8_stops_no_pass(tmp_path):
    """A name in the engine's model folder is matched as bytes: one that
    isn't UTF-8 is no model, and every pass still runs."""
    folder, _, run = _service(tmp_path, {"192.0.2.10": ED_A})
    (folder / "model").mkdir()
    try:
        fd = os.open(os.fsencode(folder / "model") + b"/\xff\xfe.rb", os.O_CREAT | os.O_WRONLY,
                     0o644)
    except OSError:
        pytest.skip("this file system takes only UTF-8 names")
    os.close(fd)
    (folder / "model" / "mine.rb").write_text("class Mine < Oxidized::Model; end\n")
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "mine", "u", SECRET, "nil")))
    done = run()
    assert done.returncode == 0, done.stderr
    assert "failed" not in done.stdout and "Error" not in done.stdout
    assert "sw1\t192.0.2.10\tmine" in (folder / "hostkeys" / "router.db").read_text()
    assert json.loads((folder / "hostkeys" / "state.json").read_text())["models"][-1] == "mine"


def test_a_pass_that_fails_logs_the_errors_class_alone():
    text = (IMAGE / "hostkeys.rb").read_text()
    rescue = text[text.index("rescue StandardError => e\n          #"):]
    line = rescue.split("\n")[2]
    assert "e.class.name" in line and "e.message" not in line


@needs_ruby
def test_the_loaders_answer_is_kept_until_a_model_file_changes(tmp_path):
    folder, _, run = _service(tmp_path, {"192.0.2.10": ED_A})
    (folder / "model").mkdir()
    loads = tmp_path / "loads"
    mine = folder / "model" / "mine.rb"
    mine.write_text(f"File.write({str(loads)!r}, 'x', mode: 'a')\n"
                    "class Mine < Oxidized::Model; end\n")
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "mine", "u", SECRET, "nil")))
    run()
    run()
    assert loads.read_text() == "x"
    assert "sw1\t192.0.2.10\tmine" in (folder / "hostkeys" / "router.db").read_text()
    # the file changes: the loader is asked again, and no longer takes it
    mine.write_text(f"File.write({str(loads)!r}, 'x', mode: 'a')\nclass Other; end\n")
    done = run()
    assert loads.read_text() == "xx"
    assert "sw1" not in (folder / "hostkeys" / "router.db").read_text()
    assert "left sw1 out of Oxidized's list: Oxidized's loader doesn't take" in done.stdout


@needs_ruby
def test_a_model_that_never_loads_is_ended_and_asked_again_later(tmp_path):
    folder, _, run = _service(tmp_path, {"192.0.2.10": ED_A, "192.0.2.12": ED_A}, check_limit=2)
    (folder / "model").mkdir()
    (folder / "model" / "slow.rb").write_text("sleep 120\nclass Slow < Oxidized::Model; end\n")
    (folder / "model" / "fine.rb").write_text("class Fine < Oxidized::Model; end\n")
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "slow", "u", SECRET, "nil"),
                                            ("sw2", "192.0.2.11", "ios", "u", SECRET, "nil"),
                                            ("sw3", "192.0.2.12", "fine", "u", SECRET, "nil")))
    began = time.monotonic()
    done = run()
    assert time.monotonic() - began < 20, done.stdout + done.stderr
    assert "Oxidized's loader took over 2 seconds for model/slow.rb" in done.stdout
    keyed = (folder / "hostkeys" / "router.db").read_text()
    assert "sw1" not in keyed and "sw3\t192.0.2.12\tfine" in keyed     # the others still count
    state = json.loads((folder / "hostkeys" / "state.json").read_text())
    assert state["devices"]["sw1"]["state"] == "unknown_model" and "at" in state["local_models"]
    # within RETRY seconds, not asked again, and not said again
    began = time.monotonic()
    done = run()
    assert time.monotonic() - began < 10 and "took over" not in done.stdout
    assert "sw3" in (folder / "hostkeys" / "router.db").read_text()
    # nothing of the loader's is left running
    assert str(folder / "model") not in subprocess.run(["ps", "-A", "-o", "command"],
                                                       capture_output=True, text=True).stdout


@needs_ruby
def test_each_model_file_is_loaded_on_its_own(tmp_path):
    """Oxidized loads only the models that its devices name: a class that
    another file defines, or an exit in another file, makes no model of a
    file that doesn't define its own."""
    folder, _, run = _service(tmp_path, {"192.0.2.10": ED_A, "192.0.2.11": ED_A,
                                         "192.0.2.12": ED_A})
    (folder / "model").mkdir()
    (folder / "model" / "x.rb").write_text("class Y < Oxidized::Model; end\n")
    (folder / "model" / "y.rb").write_text("# no class here\n")
    (folder / "model" / "a.rb").write_text("exit 0\n")
    (folder / "model" / "b.rb").write_text("class B < Oxidized::Model; end\n")
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "y", "u", SECRET, "nil"),
                                            ("sw2", "192.0.2.11", "a", "u", SECRET, "nil"),
                                            ("sw3", "192.0.2.12", "b", "u", SECRET, "nil")))
    done = run()
    assert done.returncode == 0, done.stderr
    keyed = (folder / "hostkeys" / "router.db").read_text()
    assert "sw1" not in keyed and "sw2" not in keyed and "sw3\t192.0.2.12\tb" in keyed
    assert json.loads((folder / "hostkeys" / "state.json").read_text())["local_models"][
        "models"] == ["b"]


@needs_ruby
def test_without_the_list_of_models_no_device_reaches_oxidized(tmp_path):
    folder, _, run = _service(tmp_path, {"192.0.2.10": ED_A})
    (tmp_path / "models").unlink()
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", SECRET, "nil")))
    run()
    assert "sw1" not in (folder / "hostkeys" / "router.db").read_text()
    assert json.loads((folder / "hostkeys" / "state.json").read_text())["devices"]["sw1"][
        "state"] == "unknown_model"


@needs_ruby
def test_a_pass_ends_with_the_service_even_where_it_cant_be_signaled(tmp_path):
    """The service's pass runs as the engine's user, and the container has no
    KILL capability, so the service (root) can't signal it: the pass leaves
    by itself once the service has ended (a pipe closes), so a stop never
    leaves it running. The service sends it no signal at all."""
    folder, requests, _ = _service(tmp_path, {})
    slow = tmp_path / "slow"
    marks = tmp_path / "marks"
    slow.write_text(f"#!/bin/sh\necho \"$PPID $$\" > '{marks}'\nexec sleep 60\n")
    slow.chmod(0o755)
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", SECRET, "nil")))
    service = subprocess.Popen(
        ["ruby", str(IMAGE / "hostkeys.rb"), "--dir", str(folder), "--requests", str(requests),
         "--keyscan", str(slow), "--mounts", str(tmp_path / "mountinfo"),
         "--models", str(tmp_path / "models")],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    sleeper = None
    try:
        for _ in range(200):
            if marks.exists() and marks.read_text().strip():
                break
            time.sleep(0.05)
        child, sleeper = (int(x) for x in marks.read_text().split())
        assert child != service.pid
        service.terminate()
        assert service.wait(timeout=10) == 0

        def gone(pid):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            stat = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True,
                                  text=True).stdout.strip()
            return stat.startswith("Z") or not stat
        for _ in range(100):
            if gone(child):
                break
            time.sleep(0.05)
        assert gone(child)
    finally:
        service.kill()
        if sleeper:
            with contextlib.suppress(ProcessLookupError):
                os.kill(sleeper, 9)
    code = "\n".join(ln for ln in (IMAGE / "hostkeys.rb").read_text().splitlines()
                     if not ln.lstrip().startswith("#"))
    # the only signal: the pass's own, to the loader's process group, which
    # it started as its own user (check_models)
    assert re.findall(r"Process\.kill\([^)]*\)", code) == ["Process.kill('KILL', -pid)",
                                                           "Process.kill('KILL', -@checking)"]
    assert "IO.pipe" in code


# patchbay's group can write in the engine's folder, so it could put a
# symlink where the service looks: each is refused, with nothing read or
# written through it

@needs_ruby
def test_a_symlink_for_the_hostkeys_folder_is_refused(tmp_path):
    folder, _, run = _service(tmp_path, {"192.0.2.10": ED_A})
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", SECRET, "nil")))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (folder / "hostkeys").symlink_to(elsewhere)
    done = run()
    assert "isn't a folder" in done.stdout
    assert list(elsewhere.iterdir()) == [] and oct(elsewhere.stat().st_mode)[-4:] == "0700"
    assert (folder / "hostkeys").is_symlink()


@needs_ruby
def test_a_symlink_for_known_hosts_is_refused_and_not_read(tmp_path):
    folder, _, run = _service(tmp_path, {"192.0.2.10": ED_A})
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", SECRET, "nil"),
                                            ("sw2", "192.0.2.11", "ios", "u", SECRET, "nil")))
    run()
    keyed = (folder / "hostkeys" / "router.db").read_text()
    # a file the service may read, with a key for sw2 that it never recorded
    other = tmp_path / "other"
    other.write_text(_line("192.0.2.11", ED_B))
    known = folder / "hostkeys" / "known_hosts"
    known.unlink()
    known.symlink_to(other)
    done = run()
    assert "is a symlink" in done.stdout
    assert other.read_text() == _line("192.0.2.11", ED_B)
    assert known.is_symlink() and (folder / "hostkeys" / "router.db").read_text() == keyed
    assert "sw2" not in keyed


@needs_ruby
def test_a_symlink_for_the_engines_copy_of_the_list_is_replaced_not_written_through(tmp_path):
    folder, _, run = _service(tmp_path, {"192.0.2.10": ED_A})
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", SECRET, "nil")))
    run()
    target = tmp_path / "target"
    target.write_text("someone else's file\n")
    keyed = folder / "hostkeys" / "router.db"
    keyed.unlink()
    keyed.symlink_to(target)
    run()
    assert target.read_text() == "someone else's file\n"
    assert not keyed.is_symlink() and SECRET in keyed.read_text()
    assert oct(keyed.stat().st_mode)[-3:] == "400"


@needs_ruby
def test_a_symlink_at_a_temporary_name_is_removed_not_followed(tmp_path):
    folder, _, run = _service(tmp_path, {"192.0.2.10": ED_A})
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", SECRET, "nil")))
    run()
    target = tmp_path / "target"
    target.write_text("someone else's file\n")
    for name in ("known_hosts.tmp.1", "router.db.tmp.2", "state.json.tmp.3"):
        (folder / "hostkeys" / name).symlink_to(target)
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u2", SECRET, "nil")))
    run()
    _hold_over(folder)      # a changed line stays out for a moment (#682)
    run()
    assert target.read_text() == "someone else's file\n"
    assert sorted(p.name for p in (folder / "hostkeys").iterdir()) == [
        "known_hosts", "router.db", "state.json"]
    assert "\tu2\t" in (folder / "hostkeys" / "router.db").read_text()


@needs_ruby
def test_a_symlink_for_patchbays_list_or_a_request_is_refused(tmp_path):
    folder, requests, run = _service(tmp_path, {"192.0.2.10": ED_A})
    real = tmp_path / "list"
    real.write_text(_list(("sw1", "192.0.2.10", "ios", "u", SECRET, "nil")))
    (folder / "router.db").symlink_to(real)
    done = run()
    assert "is a symlink" in done.stdout and SECRET not in done.stdout
    assert not (folder / "hostkeys" / "known_hosts").exists()
    # a request that is a symlink is no request
    (folder / "router.db").unlink()
    (folder / "router.db").write_text(real.read_text())
    run()
    elsewhere = tmp_path / "request.json"
    elsewhere.write_text(json.dumps(
        {"format": 1, "forget": "host-key", "name": "sw1", "address": "192.0.2.10",
         "keys": [host_keys.fingerprint(ED_A)], "nonce": "e" * 32,
         "requested": "2026-12-13T00:00:00Z"}))
    (requests / "host-key-forget-0123456789abcdef.json").symlink_to(elsewhere)
    done = run()
    assert "forgot" not in done.stdout
    assert (folder / "hostkeys" / "known_hosts").read_text().strip()


def test_the_service_drops_root_before_it_touches_the_engines_folder():
    text = (IMAGE / "hostkeys.rb").read_text()
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    one = code.split("def one_pass", 1)[1].split("\n  end", 1)[0]
    # the requests as root, then the drop, then the pass
    assert one.index("requests") < one.index("drop") < one.index("pass(")
    drop = code.split("def drop", 1)[1].split("\n  end", 1)[0]
    assert drop.index("Process.groups") < drop.index("setresgid") < drop.index("setresuid")
    # every file opened in the folder goes through O_NOFOLLOW, and no chown or
    # follow-the-link call is left
    assert "File::NOFOLLOW" in code
    for call in ("File.read(", "File.readlines(@list", "File.chown", "File.stat(", "File.file?("):
        assert call not in code, call


def test_the_service_only_reads_the_requests_and_sends_no_login():
    text = (IMAGE / "hostkeys.rb").read_text()
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    # one key exchange of Oxidized's own library, with every algorithm it has,
    # and a session that closes before anything is sent in it
    assert "Net::SSH::Transport::Session.new(" in code and "append_all_supported_algorithms: true" in code
    assert "Net::SSH.start" not in code and "password" not in code.lower()
    assert "session.close" in code
    for word in ("curl", "wget", "TCPSocket", "Net::HTTP", "system(", "`"):
        assert word not in code
    docker = (IMAGE / "Dockerfile").read_text()
    assert "COPY hostkeys.rb /etc/service/patchbay-hostkeys/run" in docker
    assert os.access(IMAGE / "hostkeys.rb", os.X_OK)


def test_oxidized_looks_for_the_keys_where_the_service_records_them():
    conf = (IMAGE / "ssh_config").read_text()
    assert f"UserKnownHostsFile {cb.ENGINE_DIR}/{host_keys.KNOWN} " in conf
    assert f'file: "{cb.ENGINE_DIR}/{cb.KEYED}"' in cb.CONFIG_TEXT
    assert f"keyed=$dir/{cb.KEYED}\n" in (IMAGE / "devices.sh").read_text()


# --- the engine's image: the gate and the hook -------------------------------------------

def _shell_lib(tmp_path):
    folder, models = tmp_path / "ox", tmp_path / "models"
    folder.mkdir()
    models.write_text("cisco\nios\n")
    text = (IMAGE / "devices.sh").read_text()
    text = text.replace("dir=/home/oxidized/.config/oxidized", f"dir={folder}")
    text = text.replace("models=/usr/local/lib/patchbay/models", f"models={models}")
    lib = tmp_path / "devices.sh"
    text = text.replace("lib=/usr/local/lib/patchbay/devices.sh", f"lib={lib}")
    lib.write_text(text)
    return lib, folder


def _sh(lib, what):
    return subprocess.run(["sh", "-c", f'. "{lib}"; {what}'], capture_output=True, text=True)


def test_the_gate_never_reads_a_fifo_or_a_link_in_the_engines_folder(tmp_path):
    """A link that patchbay's group put in the engine's folder, to a FIFO or
    to a file elsewhere: the gate and the watcher's checks answer at once,
    without reading through it."""
    lib, folder = _shell_lib(tmp_path)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_text(cb.LIST_HEAD + "sw1\t192.0.2.10\tios\tu\tp\tnil\n")
    for target in (fifo, elsewhere):
        for name in ("config", "router.db"):
            (folder / name).unlink(missing_ok=True)
        (folder / "router.db").symlink_to(target)
        (folder / "config").symlink_to(target)
        for what, code in (("owned " + str(folder / "router.db"), 1), ("owned " + str(folder / "config"), 1),
                           ("usable", 1), ("gated", 1)):
            done = subprocess.run(["sh", "-c", f'. "{lib}"; {what}'], capture_output=True,
                                  text=True, timeout=10)
            assert done.returncode == code, (target, what)
        assert _sh(lib, "list_sum").stdout.strip() == "none"
    # the fifo was never opened for a read: a writer would block forever
    assert fifo.exists()
    assert _sh(lib, f"file_sum {folder / 'config'}").stdout.strip() == "none"
    # as root, every read of the engine's folder runs as the engine's user,
    # under a time limit: each public function goes through as_engine
    text = (IMAGE / "devices.sh").read_text()
    for fn in ("gated", "owned", "reads", "file_sum", "list_sum", "usable", "why"):
        assert re.search(rf"^{fn}\(\) {{ as_engine {fn}_here\b", text, re.M), fn
    assert 'chpst -u oxidized:oxidized timeout -k 2 "$limit" ' in text
    watch = (IMAGE / "watch.sh").read_text()
    assert "cksum" not in watch and watch.count('file_sum "$config"') == 2


@pytest.mark.skipif(not shutil.which("timeout"), reason="needs timeout")
def test_the_time_limit_runs_as_the_engines_user_and_ends_a_blocked_read(tmp_path):
    """As root, as_engine switches to the engine's user first (chpst), then
    runs `timeout`: the container has no KILL capability, so a `timeout`
    running as root couldn't signal the engine user's shell, and a read
    blocked on a FIFO would hang the watcher and the entrypoint for good."""
    text = (IMAGE / "devices.sh").read_text()
    assert ('chpst -u oxidized:oxidized timeout -k 2 "$limit" sh -c '
            '\'. "$0" && "$@"\' "$lib" "$@"') in text
    assert "timeout 10 chpst" not in text and "limit=10\n" in text
    # the root branch, with chpst standing in (the test isn't root): a read
    # of a FIFO with no writer ends within the limit
    lib, folder = _shell_lib(tmp_path)
    lib.write_text(lib.read_text().replace("limit=10\n", "limit=1\n"))
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    script = (f'id() {{ echo 0; }}; chpst() {{ shift 2; "$@"; }}; . "{lib}"; '
              f'as_engine cat "{fifo}"; echo "rc=$?"')
    began = time.monotonic()
    done = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=20)
    assert time.monotonic() - began < 8
    assert done.stdout.strip().endswith(("rc=124", "rc=137")), done.stdout + done.stderr
    # and a check that answers in time answers as before
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", "p", "nil")))
    done = subprocess.run(["sh", "-c", f'id() {{ echo 0; }}; chpst() {{ shift 2; "$@"; }}; '
                                       f'. "{lib}"; usable; echo "rc=$?"'],
                          capture_output=True, text=True, timeout=20)
    assert done.stdout.strip() == "rc=0", done.stdout + done.stderr


def test_with_patchbays_config_the_engine_waits_for_a_device_with_a_key(tmp_path):
    lib, folder = _shell_lib(tmp_path)
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", "p", "nil")))
    # a config of patchbay's that reads the engine's copy
    (folder / "config").write_text(cb.CONFIG_TEXT.replace(cb.ENGINE_DIR, str(folder)))
    assert _sh(lib, "reads").stdout.strip() == str(folder / cb.KEYED)
    assert _sh(lib, "usable").returncode == 1
    assert "SSH host key" in _sh(lib, "why").stdout
    (folder / "hostkeys").mkdir()
    (folder / "hostkeys" / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", "p",
                                                          "nil")))
    assert _sh(lib, "usable").returncode == 0
    # a hand-written config reads router.db, as before
    (folder / "config").write_text("source:\n  default: csv\n")
    assert _sh(lib, "reads").stdout.strip() == str(folder / "router.db")
    assert _sh(lib, "usable").returncode == 0


def test_with_an_earlier_patchbays_config_the_engine_waits_for_patchbay(tmp_path):
    """A config of patchbay's from before #425 has Oxidized read patchbay's
    list itself: no host key check, and a device whose model Oxidized hasn't
    got would have its password logged. The engine waits until patchbay
    writes its config again."""
    lib, folder = _shell_lib(tmp_path)
    (folder / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", "p", "nil"),
                                            ("sw2", "192.0.2.11", "nosuchmodel", "u", "p", "nil")))
    (folder / "hostkeys").mkdir()
    (folder / "hostkeys" / "router.db").write_text(_list(("sw1", "192.0.2.10", "ios", "u", "p",
                                                          "nil")))
    early = (cb.CONFIG_TEXT.replace(cb.KEYED, cb.LIST).replace("secure: true", "secure: false")
             .replace(cb.ENGINE_DIR, str(folder)))
    assert cb.KEYED not in early and early.startswith(cb.MARK)
    (folder / "config").write_text(early)
    assert _sh(lib, "reads").stdout.strip() == str(folder / "router.db")
    assert _sh(lib, "usable").returncode == 1
    assert "earlier patchbay" in _sh(lib, "why").stdout
    # patchbay writes its config again
    (folder / "config").write_text(cb.CONFIG_TEXT.replace(cb.ENGINE_DIR, str(folder)))
    assert _sh(lib, "usable").returncode == 0


def test_the_hook_records_a_refused_key_and_its_fingerprint_only(tmp_path):
    script = (IMAGE / "status.sh").read_text().replace(
        "dir=/home/oxidized/.config/oxidized/status", f"dir={tmp_path}/status")
    path = tmp_path / "status.sh"
    path.write_text(script)
    shown = "SHA256:" + "Ab+/" * 10 + "xyz"
    subprocess.run(["sh", str(path)], timeout=10, env={
        "OX_EVENT": "node_fail", "OX_NODE_NAME": "sw1", "OX_JOB_STATUS": "no_connection",
        "OX_NODE_MODEL": "IOS", "OX_ERR_TYPE": "Net::SSH::HostKeyMismatch",
        "OX_ERR_REASON": f'fingerprint {shown} does not match for "192.0.2.10" secret-ish text'})
    text = (tmp_path / "status" / "sw1").read_text()
    assert "secret-ish" not in text and "192.0.2.10" not in text
    folder = os.open(tmp_path, os.O_RDONLY)
    try:
        run = config_repo._status(folder)["sw1"]
    finally:
        os.close(folder)
    assert (run.status, run.error, run.presented) == (
        "no_connection", "Net::SSH::HostKeyMismatch", shown)
    # a run that succeeds: Oxidized still names the last failure's error,
    # which the hook leaves out
    subprocess.run(["sh", str(path)], timeout=10, env={
        "OX_EVENT": "node_success", "OX_NODE_NAME": "sw1", "OX_JOB_STATUS": "success",
        "OX_NODE_MODEL": "IOS", "OX_ERR_TYPE": "Net::SSH::HostKeyMismatch",
        "OX_ERR_REASON": f'fingerprint {shown} does not match for "192.0.2.10"'})
    folder = os.open(tmp_path, os.O_RDONLY)
    try:
        run = config_repo._status(folder)["sw1"]
    finally:
        os.close(folder)
    assert (run.status, run.error, run.presented) == ("success", "", "")


def test_a_status_line_of_five_fields_still_reads(tmp_path):
    (tmp_path / "status").mkdir()
    (tmp_path / "status" / "sw1").write_text("1\tsw1\tsuccess\t100\tIOS\n")
    (tmp_path / "status" / "sw2").write_text("1\tsw2\tfail\t100\tIOS\tbad class!\tnot-a-print\tmore\n")
    folder = os.open(tmp_path, os.O_RDONLY)
    try:
        runs = config_repo._status(folder)
    finally:
        os.close(folder)
    assert runs["sw1"] == config_repo.Run("success", 100, "IOS", "", "")
    assert (runs["sw2"].error, runs["sw2"].presented) == ("", "")


# --- enable passwords (#426) ---------------------------------------------------------------

def _with_enable(conn, env, enable=ENABLE):
    _two(conn, env)
    return st.change_logins(conn, env, "operator", lambda doc, saved: (
        doc, {"switches": st.Typed(None, enable)}))


def test_an_enable_password_is_sealed_with_the_login_and_recorded_without_it(conn, env, engine):
    changes = _with_enable(conn, env)
    assert [str(c) for c in changes] == ["~ logins: login switches: enable password saved"]
    sealed = conn.execute("SELECT sealed FROM login_secrets").fetchone()[0]
    assert ENABLE not in sealed and ENABLE not in _everywhere(conn, env)
    stored = st.read(conn)
    was_for, password, enable = st.open_login_all(st.Vault(env), "switches",
                                                  stored.login_secrets["switches"][0])
    assert (password, enable) == (SECRET, ENABLE) and len(was_for) == 2
    assert st.open_login(st.Vault(env), "switches", stored.login_secrets["switches"][0])[1] == SECRET


def test_the_enable_password_reaches_only_the_engines_device_list(conn, env, engine, client):
    _with_enable(conn, env)
    cb.write(conn, env, load_settings())
    assert (engine.configs / "router.db").read_text().splitlines()[-2:] == [
        f"sw1\t192.0.2.10\tios\tbackup\t{SECRET}\t{ENABLE}",
        f"sw2\t2001:db8::2\tprocurve\tbackup\t{SECRET}\t{ENABLE}"]
    assert ENABLE not in (engine.configs / "config").read_text()
    page = client.get("/settings/logins").text
    assert ENABLE not in page and "Enable password" in page
    for path in ("/configs", "/api/configs", "/settings/export"):
        r = client.get(path)
        assert ENABLE not in r.text
    # patchbay's own reader of the list drops it, as it drops the login
    folder = os.open(engine.configs, os.O_RDONLY)
    try:
        listed = config_repo._list(config_repo._read_file(folder, "router.db", 10**6))
    finally:
        os.close(folder)
    assert listed == [("sw1", "192.0.2.10", "ios"), ("sw2", "2001:db8::2", "procurve")]
    assert ENABLE not in repr(cb.nodes(st.read(conn).doc, st.read(conn).login_secrets,
                                       st.Vault(env)))


def test_removing_the_enable_password_and_the_password(conn, env, engine):
    _with_enable(conn, env)
    changes = st.change_logins(conn, env, "operator", lambda doc, saved: (
        doc, {"switches": st.Typed(None, None, True)}))
    assert [str(c) for c in changes] == ["~ logins: login switches: enable password deleted"]
    cb.write(conn, env, load_settings())
    assert (engine.configs / "router.db").read_text().splitlines()[-1].endswith("\tnil")
    _with_enable(conn, env)
    changes = st.change_logins(conn, env, "operator", lambda doc, saved: (doc, {"switches": None}))
    assert not st.read(conn).login_secrets


def _post(**fields):
    return {k: v if isinstance(v, list) else [v] for k, v in _form(**fields).items()}


def test_the_page_takes_an_optional_enable_password(client, conn, env, engine):
    _set(conn, env, {"devices": DEVICES})
    r = client.post("/settings/logins", data=_form(enable=ENABLE), headers=SAME)
    assert r.status_code == 303
    assert ENABLE in (engine.configs / "router.db").read_text()
    page = client.get("/settings/logins").text
    assert ENABLE not in page and "Delete the saved enable password" in page
    # a form without the enable inputs (as another form that reuses it) keeps it
    doc = st.read(conn)
    rid = login_view.login_id(doc.doc, doc.login_secrets, "switches")
    r = client.post("/settings/logins", data=_form(old="switches", rid=rid, password=""),
                    headers=SAME)
    assert r.status_code == 303 and ENABLE in (engine.configs / "router.db").read_text()
    doc = st.read(conn)
    rid = login_view.login_id(doc.doc, doc.login_secrets, "switches")
    r = client.post("/settings/logins", data=_form(old="switches", rid=rid, password="",
                                                   no_enable="on"), headers=SAME)
    assert r.status_code == 303 and ENABLE not in (engine.configs / "router.db").read_text()


def test_the_page_refuses_an_enable_password_that_cant_go_anywhere():
    doc = {"devices": DEVICES}
    with pytest.raises(Refused, match="Enable password: enter the login's password too"):
        login_view.save(doc, {}, _post(password="", enable=ENABLE))
    with pytest.raises(Refused, match="Enable password"):
        login_view.save(doc, {}, _post(enable="tab\there"))
    with pytest.raises(Refused, match="Enable password"):
        login_view.save(doc, {}, _post(enable="nil"))       # Oxidized's word for none
    with pytest.raises(Refused, match="Enable variable"):
        login_view.save(doc, {}, _post(enable_env="PATCHBAY_SECRET"))


def test_new_devices_and_a_new_name_keep_the_enable_password(conn, env, engine):
    _with_enable(conn, env)
    stored = st.read(conn)
    rid = login_view.login_id(stored.doc, stored.login_secrets, "switches")
    form = _post(old="switches", rid=rid, name="renamed", password="", device=["sw1", "sw2", "sw3"],
                 **{"model.sw3": "ios"})
    changes = st.change_logins(conn, env, "operator", lambda doc, saved: login_view.save(
        doc, saved, form, st.Vault(env)))
    assert [str(c) for c in changes if c.setting == st.LOGIN_SECRET] == [
        "~ logins: login renamed: password and enable password kept from the login switches",
        "~ logins: login renamed: password and enable password given to sw3 at 192.0.2.12"]
    was_for, *secret = st.open_login_all(st.Vault(env), "renamed",
                                         st.read(conn).login_secrets["renamed"][0])
    assert [t[0] for t in was_for] == ["sw1", "sw2", "sw3"] and secret == [SECRET, ENABLE]


def test_an_enable_password_alone_needs_a_readable_saved_password(conn, env, engine, monkeypatch):
    _two(conn, env)
    stored = st.read(conn)
    rid = login_view.login_id(stored.doc, stored.login_secrets, "switches")
    form = _post(old="switches", rid=rid, password="", enable=ENABLE)
    login_view.save(stored.doc, stored.login_secrets, form, st.Vault(env))     # readable: fine

    def unreadable(*_):
        raise st.KeyProblem("the key file changed")
    monkeypatch.setattr(st, "open_login_all", unreadable)
    with pytest.raises(Refused, match="Enable password: enter the login's password too"):
        login_view.save(stored.doc, stored.login_secrets, form, st.Vault(env))
    # and the command line's import leaves it out, and says so
    notes: list[str] = []
    assert st.new_login_secrets(st.Vault(env), stored.login_secrets, stored.doc,
                                {"switches": st.Typed(None, ENABLE)}, notes) == {}
    assert notes == ["login switches: its enable password isn't imported, because patchbay "
                     "can't read its saved password. Set its password_env too."]


def test_the_store_never_sends_a_kept_enable_password_further(conn, env, engine):
    """The command line's import may enter only a new password for a login
    that gets a device: the enable password stays, for the devices that had
    it, and the new device gets neither."""
    _with_enable(conn, env)
    devices = [*DEVICES]

    def edit(doc, saved):
        return ({**doc, "device_logins": [*doc["device_logins"],
                                          {"device": "sw3", "login": "switches", "model": "ios"}]},
                {"switches": "FAKE-newer"})
    _set(conn, env, {"devices": devices})
    changes = st.change_logins(conn, env, "operator", edit)
    assert [str(c) for c in changes if c.setting == st.LOGIN_SECRET] == [
        "~ logins: login switches: password saved"]
    was_for, *secret = st.open_login_all(st.Vault(env), "switches",
                                         st.read(conn).login_secrets["switches"][0])
    assert [t[0] for t in was_for] == ["sw1", "sw2"] and secret == ["FAKE-newer", ENABLE]


FILE = """
[[devices]]
name = "sw1"
address = "192.0.2.10"

[[logins]]
name = "switches"
user = "backup"
password_env = "SWITCH_BACKUP_PASSWORD"
enable_env = "SWITCH_ENABLE_SECRET"

[[device_logins]]
device = "sw1"
login = "switches"
model = "ios"
"""


def test_the_import_takes_the_enable_password_from_the_variable_it_names(tmp_path, conn, env,
                                                                         clean_env, capsys):
    clean_env.setenv("SWITCH_BACKUP_PASSWORD", SECRET)
    clean_env.setenv("SWITCH_ENABLE_SECRET", ENABLE)
    assert _import(tmp_path, env, FILE, "--dry-run") == 0
    assert "login switches: enable password saved" in capsys.readouterr().out
    assert _import(tmp_path, env, FILE) == 0
    out = capsys.readouterr()
    assert "login switches: password saved" in out.out
    assert "login switches: enable password saved" in out.out
    assert SECRET not in out.out + out.err and ENABLE not in out.out + out.err
    stored = st.read(conn)
    assert [n.enable for n in cb.nodes(stored.doc, stored.login_secrets, st.Vault(os.environ))[0]] \
        == [ENABLE]
    # repeated, it changes nothing
    assert _import(tmp_path, env, FILE) == 0
    assert "already match" in capsys.readouterr().err
    exported = st.to_toml(st.read(conn).doc)
    assert 'enable_env = "SWITCH_ENABLE_SECRET"' in exported and ENABLE not in exported


def _saved_login(conn):
    was_for, *secret = st.open_login_all(st.Vault(os.environ), "switches",
                                         st.read(conn).login_secrets["switches"][0])
    return [tuple(t) for t in was_for], secret


MORE = FILE.replace("[[logins]]", """[[devices]]
name = "sw2"
address = "192.0.2.11"

[[logins]]""") + """
[[device_logins]]
device = "sw2"
login = "switches"
model = "ios"
"""


@pytest.mark.parametrize("named", [True, False])
def test_an_import_without_the_enable_password_keeps_the_saved_one(
        tmp_path, conn, env, clean_env, capsys, named):
    """The saved enable password stays and goes to no other device. The import
    says which device waits, and one with both variables gives it both."""
    had = [("sw1", "192.0.2.10")]
    clean_env.setenv("SWITCH_BACKUP_PASSWORD", SECRET)
    clean_env.setenv("SWITCH_ENABLE_SECRET", ENABLE)
    assert _import(tmp_path, env, FILE) == 0
    clean_env.delenv("SWITCH_ENABLE_SECRET")
    alone = MORE if named else MORE.replace('enable_env = "SWITCH_ENABLE_SECRET"\n', "")
    says = "login switches: its password isn't given to sw2 at 192.0.2.11, because"
    capsys.readouterr()
    assert _import(tmp_path, env, alone, "--dry-run") == 0
    assert says in capsys.readouterr().err
    assert _import(tmp_path, env, alone) == 0
    out = capsys.readouterr()
    assert says in out.err and "enable password deleted" not in out.out
    assert _saved_login(conn) == (had, [SECRET, ENABLE])
    # repeated, it changes nothing, and still says what waits
    assert _import(tmp_path, env, alone) == 0
    err = capsys.readouterr().err
    assert "already match" in err and says in err
    # a new password reaches the devices that had the login, and no other
    clean_env.setenv("SWITCH_BACKUP_PASSWORD", "FAKE-newer")
    assert _import(tmp_path, env, alone) == 0
    assert _saved_login(conn) == (had, ["FAKE-newer", ENABLE])
    # both variables: the device that waits gets both
    clean_env.setenv("SWITCH_ENABLE_SECRET", ENABLE)
    capsys.readouterr()
    assert _import(tmp_path, env, MORE) == 0
    assert "isn't given" not in capsys.readouterr().err
    assert _saved_login(conn) == ([*had, ("sw2", "192.0.2.11")], ["FAKE-newer", ENABLE])


def test_an_enable_variable_alone_for_a_login_without_a_password_is_left_out(
        tmp_path, conn, env, clean_env, capsys):
    clean_env.setenv("SWITCH_ENABLE_SECRET", ENABLE)
    assert _import(tmp_path, env, FILE, "--dry-run") == 0
    out = capsys.readouterr()
    assert "enable password saved" not in out.out
    assert "login switches: its enable password isn't imported" in out.out + out.err
    assert _import(tmp_path, env, FILE) == 0
    assert "login switches: its enable password isn't imported" in "".join(capsys.readouterr())
    assert not st.read(conn).login_secrets


def test_an_enable_variable_follows_the_password_variables_rule(tmp_path, conn, env, capsys):
    assert _import(tmp_path, env, FILE.replace("SWITCH_ENABLE_SECRET", "SWITCH_ENABLE")) == 1
    assert "enable_env" in capsys.readouterr().err


def test_find_a_setting_finds_host_keys_and_the_enable_password(client):
    from patchbay import settings_nav
    for words, href in (("host key", "/settings/logins#hostkeys"),
                        ("forget key", "/settings/logins#hostkeys"),
                        ("enable password", "/settings/logins#logins")):
        assert href in [r["href"] for r in settings_nav.search(words)], words
    assert 'id="hostkeys"' in client.get("/settings/logins").text


# --- a field that would split a line of the device list ---------------------------

BREAKS = ["\x85", "\u2028", "\u2029", "\x1c", "\x1d", "\x1e", "\x0b", "\x0c", "\r", "\n", "\t"]


@pytest.mark.parametrize("brk", BREAKS, ids=[hex(ord(b)) for b in BREAKS])
def test_a_login_part_with_a_line_break_is_refused(brk):
    for value in (f"admin{brk}x", f"pass{brk}word"):
        with pytest.raises(ValueError, match="control character or a line break"):
            st.check_login_part(value)
    # every character that str.splitlines() splits on is refused
    assert len(f"a{brk}b".splitlines()) == 1 or not st.fits_a_field(brk)


def test_every_line_break_of_splitlines_is_refused():
    breaks = [chr(i) for i in range(0x110000) if 0xD800 > i or i > 0xDFFF
              if len(f"a{chr(i)}b".splitlines()) > 1]
    assert breaks and not [b for b in breaks if st.fits_a_field(b)]


def test_a_saved_user_name_with_a_separator_never_reaches_the_list_or_the_page(engine):
    """The reproduction: a user name `admin<U+2028>x`, saved before the check
    refused it, with the 6th field, would give a reader that splits on
    U+2028 a node ('x', password, enable)."""
    node = cb.Node("sw1", "192.0.2.10", "ios", "admin\u2028x", SECRET, ENABLE)
    good = cb.Node("sw2", "192.0.2.11", "ios", "backup", SECRET, ENABLE)
    text = cb.render_list([node, good])
    assert "sw1" not in text and "\u2028" not in text and "sw2" in text
    # patchbay's reader splits on \n alone, as Oxidized does
    line = f"sw1\t192.0.2.10\tios\tadmin\u2028x\t{SECRET}\t{ENABLE}\n".encode()
    assert config_repo._list(line) == [("sw1", "192.0.2.10", "ios")]
    data = "sw1\t192.0.2.10\tios\r\nsw2\t192.0.2.11\tios\x85x\t\u2029\n".encode()
    assert config_repo._list(data) == [("sw1", "192.0.2.10", "ios"), ("sw2", "192.0.2.11", "ios\x85x")]
