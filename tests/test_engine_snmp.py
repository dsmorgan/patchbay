"""The change of an SNMP credential's secret for the devices that use it
(#415), as the monitoring engine's script does it (images/monitor/setup.sh's
rotate-snmp), against a fake engine (tests/fake_engine.py): only a fresh
request applies, never a replayed or a stale one; a device that doesn't answer
keeps the old secret everywhere; the request, the one file with a secret, goes
once the state file says how it ended; and no secret reaches a log or a state."""

import json
import os
import time

import pytest

from tests.test_engine_setup import Engine

NONCE = "0123456789abcdef0123456789abcdef"
OTHER = "fedcba9876543210fedcba9876543210"
OLD = {"version": "v2c", "community": "old-community-1"}
NEW = {"version": "v2c", "community": "new-community-2"}
KIND = "monitor-snmp"


@pytest.fixture
def engine(tmp_path):
    e = Engine(tmp_path)
    e.edit(snmp_devices={
        "sw1.example.net": {"secret": OLD, "answers": [OLD, NEW]},
        "sw2.example.net": {"secret": OLD, "answers": [OLD, NEW]},
    })
    return e


def when(ago=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago))


def ask(e, nonce=NONCE, ago=0, snmp=NEW, devices=("sw1.example.net", "sw2.example.net"), **extra):
    doc = {"format": 1, "rotate": KIND, "nonce": nonce, "requested": when(ago),
           "credential": "switches", "devices": list(devices), "snmp": snmp, **extra}
    f = e.requests / f"{KIND}.json"
    f.write_text(json.dumps(doc))
    f.chmod(0o600)
    return f


def state(e):
    f = e.link_dir / f"{KIND}-state.json"
    return json.loads(f.read_text()) if f.exists() else None


def secrets_of(e):
    return {n: d["secret"] for n, d in e.load()["snmp_devices"].items()}


def php_calls(e):
    return [c for c in e.load()["calls"] if c[0] == "php"]


def no_secret(e, out):
    text = out + ((e.link_dir / f"{KIND}-state.json").read_text()
                  if (e.link_dir / f"{KIND}-state.json").exists() else "")
    for s in ("old-community-1", "new-community-2", "wrong-community-3"):
        assert s not in text


def test_no_request_means_nothing_to_do(engine):
    rc, out = engine.run("rotate-snmp")
    assert rc == 0 and php_calls(engine) == [] and state(engine) is None


def test_a_fresh_request_changes_every_device_and_goes(engine):
    req = ask(engine)
    rc, out = engine.run("rotate-snmp")
    assert rc == 0, out
    assert secrets_of(engine) == {"sw1.example.net": NEW, "sw2.example.net": NEW}
    st = state(engine)
    assert (st["format"], st["rotate"], st["nonce"], st["state"]) == (1, KIND, NONCE, "done")
    assert st["reason"] == "Changed it for 2 devices."
    f = engine.link_dir / f"{KIND}-state.json"
    assert f.stat().st_mode & 0o777 == 0o400
    assert engine.load()["owners"][str(f.stat().st_ino)] == "10001 10001"
    # the request held the secret: it goes
    assert not req.exists()
    assert "changed the secret of an SNMP credential" in out
    no_secret(engine, out)
    # a later look has nothing to do
    engine.run("rotate-snmp")
    assert php_calls(engine) == []


def test_a_device_that_doesnt_answer_keeps_the_old_secret_everywhere(engine):
    s = engine.load()
    s["snmp_devices"]["sw2.example.net"]["answers"] = [OLD]
    engine.save(s)
    req = ask(engine)
    rc, out = engine.run("rotate-snmp")
    assert rc == 0, out
    assert secrets_of(engine) == {"sw1.example.net": OLD, "sw2.example.net": OLD}
    st = state(engine)
    assert st["state"] == "failed" and st["nonce"] == NONCE
    assert st["reason"].startswith("sw2.example.net didn't answer over SNMP with the new secret")
    assert not req.exists()
    no_secret(engine, out)


def test_a_device_the_engine_lacks_is_named_and_the_rest_change(engine):
    ask(engine, devices=("sw1.example.net", "gone.example.net"))
    rc, out = engine.run("rotate-snmp")
    assert rc == 0, out
    assert secrets_of(engine)["sw1.example.net"] == NEW
    assert secrets_of(engine)["sw2.example.net"] == OLD       # not in the request
    assert state(engine)["reason"] == ("Changed it for 1 devices. The engine doesn't have "
                                       "gone.example.net.")


@pytest.mark.parametrize("ago", [16 * 60, -16 * 60])
def test_a_stale_request_never_applies(engine, ago):
    """A request that waited, or a copy of an old one, ends as failed with
    nothing changed, and goes; so does one dated in the future."""
    req = ask(engine, ago=ago)
    rc, out = engine.run("rotate-snmp")
    assert rc == 0, out
    assert php_calls(engine) == []
    assert secrets_of(engine)["sw1.example.net"] == OLD
    st = state(engine)
    assert st["state"] == "failed" and "more than 15 minutes old" in st["reason"]
    assert not req.exists()


def test_a_request_that_already_ended_is_only_removed(engine):
    """A replay of a request whose nonce the state file ended: the engine
    removes it and runs nothing, even after the devices' secret moved on."""
    req = ask(engine)
    engine.run("rotate-snmp")
    s = engine.load()
    for d in s["snmp_devices"].values():
        d["secret"] = OLD
    engine.save(s)
    req = ask(engine)                       # the same nonce again
    rc, out = engine.run("rotate-snmp")
    assert rc == 0
    assert php_calls(engine) == [] and not req.exists()
    assert secrets_of(engine)["sw1.example.net"] == OLD
    # a new nonce is a new request
    ask(engine, nonce=OTHER)
    engine.run("rotate-snmp")
    assert state(engine)["nonce"] == OTHER and state(engine)["state"] == "done"


def test_a_stop_before_the_change_runs_it_again(engine):
    engine.edit(snmp_php="die-before")
    req = ask(engine)
    rc, out = engine.run("rotate-snmp")
    assert rc == 0, out
    assert state(engine)["state"] == "in-progress" and req.exists()
    assert "stopped without an answer" in out
    engine.edit(snmp_php=None)
    engine.run("rotate-snmp")
    assert state(engine)["state"] == "done" and not req.exists()
    assert secrets_of(engine)["sw2.example.net"] == NEW


def test_a_stop_after_the_change_ends_as_done_even_when_the_request_is_old(engine):
    """In progress, with the request still there: the change runs again
    whatever the request's age, and a device that has the new secret counts
    as done, so the commit that a stop cut off from its state file ends as
    done."""
    engine.edit(snmp_php="die-after")
    req = ask(engine)
    engine.run("rotate-snmp")
    assert state(engine)["state"] == "in-progress" and secrets_of(engine)["sw1.example.net"] == NEW
    # the request grows old meanwhile
    doc = json.loads(req.read_text())
    doc["requested"] = when(30 * 60)
    req.write_text(json.dumps(doc))
    engine.edit(snmp_php=None)
    rc, out = engine.run("rotate-snmp")
    assert rc == 0, out
    assert state(engine)["state"] == "done" and not req.exists()


def test_a_change_that_never_finishes_ends_as_failed(engine):
    engine.edit(snmp_php="die-before")
    req = ask(engine, ago=0)
    engine.run("rotate-snmp")
    assert state(engine)["state"] == "in-progress"
    doc = json.loads(req.read_text())
    doc["requested"] = when(61 * 60)
    req.write_text(json.dumps(doc))
    rc, out = engine.run("rotate-snmp")
    assert rc == 0
    st = state(engine)
    assert st["state"] == "failed" and "didn't finish in 60 minutes" in st["reason"]
    assert not req.exists()


@pytest.mark.parametrize("bad", ["not json", {"rotate": "monitor-token"}, {"nonce": "short"}])
def test_a_request_without_a_nonce_is_removed_and_never_runs(engine, bad):
    f = ask(engine)
    if isinstance(bad, str):
        f.write_text(bad)
    else:
        doc = json.loads(f.read_text())
        doc.update(bad)
        f.write_text(json.dumps(doc))
    rc, out = engine.run("rotate-snmp")
    assert rc == 0
    assert php_calls(engine) == [] and state(engine) is None and not f.exists()
    assert "couldn't read" in out


@pytest.mark.parametrize("bad", [
    {"requested": "yesterday"},
    {"devices": []},
    {"devices": ["two words"]},
    {"devices": "sw1.example.net"},
    {"credential": ""},
    {"snmp": {"version": "v2c"}},
    {"snmp": {"version": "v3", "user": "u", "level": "authPriv", "auth_protocol": "SHA",
              "auth_password": "long-enough-1"}},
    {"snmp": {"version": "v3", "user": "u", "level": "authNoPriv", "auth_protocol": "SHA",
              "auth_password": "short"}},
    {"snmp": {"version": "v1", "community": "x"}},
])
def test_a_request_that_fails_a_check_ends_as_failed_and_never_runs(engine, bad):
    """patchbay waits for the nonce, so a request it can't apply says so
    rather than leaving patchbay to wait out the expiry."""
    f = ask(engine)
    doc = json.loads(f.read_text())
    doc.update(bad)
    f.write_text(json.dumps(doc))
    rc, out = engine.run("rotate-snmp")
    assert rc == 0
    assert php_calls(engine) == [] and not f.exists()
    st = state(engine)
    assert (st["nonce"], st["state"]) == (NONCE, "failed")
    assert "couldn't read patchbay's request" in st["reason"]
    assert secrets_of(engine) == {"sw1.example.net": OLD, "sw2.example.net": OLD}


# --- another credential for one device (#748) ----------------------------------

V3 = {"version": "v3", "user": "monitor", "level": "authPriv", "auth_protocol": "SHA",
      "auth_password": "wrong-community-3", "privacy_protocol": "AES",
      "privacy_password": "new-community-2"}


def assign(e, to=V3, device="sw1.example.net", **extra):
    f = ask(e, devices=(device,), **extra)
    doc = json.loads(f.read_text())
    doc["assign"] = to
    doc["address"] = "192.0.2.10"
    del doc["snmp"]
    f.write_text(json.dumps(doc))
    return f


def test_one_device_gets_another_credential_and_the_rest_keep_theirs(engine):
    s = engine.load()
    s["snmp_devices"]["sw1.example.net"]["answers"] = [V3]
    engine.save(s)
    req = assign(engine)
    rc, out = engine.run("rotate-snmp")
    assert rc == 0, out
    assert secrets_of(engine) == {"sw1.example.net": V3, "sw2.example.net": OLD}
    assert state(engine)["state"] == "done" and not req.exists()
    assert state(engine)["reason"] == "sw1.example.net uses the SNMP credential switches now."
    assert "changed the SNMP credential of a device" in out
    no_secret(engine, out)


@pytest.mark.parametrize("device", ["sw1.example.net", "gone.example.net"])
def test_a_device_that_doesnt_answer_or_isnt_there_changes_nothing(engine, device):
    req = assign(engine, device=device)
    rc, out = engine.run("rotate-snmp")
    assert rc == 0, out
    assert secrets_of(engine) == {"sw1.example.net": OLD, "sw2.example.net": OLD}
    assert state(engine)["state"] == "failed" and device in state(engine)["reason"]
    assert not req.exists()
    no_secret(engine, out)


def test_a_stop_after_a_device_changed_ends_as_done(engine):
    s = engine.load()
    s["snmp_devices"]["sw1.example.net"]["answers"] = [V3]
    s["snmp_php"] = "die-after"
    engine.save(s)
    req = assign(engine)
    engine.run("rotate-snmp")
    assert state(engine)["state"] == "in-progress" and req.exists()
    engine.edit(snmp_php=None)
    engine.run("rotate-snmp")
    assert state(engine)["state"] == "done" and not req.exists()


def test_a_request_for_one_device_names_its_address(engine):
    """Without it, the engine would send the credential wherever it polls the device."""
    f = assign(engine)
    doc = json.loads(f.read_text())
    del doc["address"]
    f.write_text(json.dumps(doc))
    rc, _ = engine.run("rotate-snmp")
    assert rc == 0 and php_calls(engine) == [] and state(engine)["state"] == "failed"


@pytest.mark.parametrize("address", ["192.0.2.10", "2001:db8::1"])
def test_the_address_reaches_the_change_script(engine, address):
    f = assign(engine)
    f.write_text(json.dumps({**json.loads(f.read_text()), "address": address}))
    engine.edit(snmp_devices={"sw1.example.net": {"secret": OLD, "answers": [V3], "address": address}})
    engine.run("rotate-snmp")
    assert state(engine)["state"] == "done" and secrets_of(engine)["sw1.example.net"] == V3


def test_a_device_that_the_engine_polls_elsewhere_keeps_its_credential(engine):
    engine.edit(snmp_devices={"sw1.example.net": {"secret": OLD, "answers": [OLD, V3],
                                                  "address": "192.0.2.99"}})
    f = assign(engine)
    engine.run("rotate-snmp")
    assert state(engine)["state"] == "failed" and "another address" in state(engine)["reason"]
    assert secrets_of(engine)["sw1.example.net"] == OLD and not f.exists()


@pytest.mark.parametrize("bad", [
    {"snmp": OLD}, {"devices": ["sw1.example.net", "sw2.example.net"]}, {"devices": 1},
    {"assign": None}, {"assign": {**V3, "auth_password": "short"}},
    {"address": None}, {"address": 3221225994}, {"address": ""}, {"address": "sw1.example.net"},
    {"address": "192.0.2.10; x"}, {"address": "2001:DB8:0::1"}, {"address": "fe80::1%eth0"}])
def test_a_wrong_request_for_one_device_never_runs(engine, bad):
    f = assign(engine)
    f.write_text(json.dumps({**json.loads(f.read_text()), **bad}))
    rc, out = engine.run("rotate-snmp")
    assert rc == 0 and php_calls(engine) == [] and not f.exists()
    assert state(engine)["state"] == "failed"


def test_an_engine_from_before_refuses_a_request_for_one_device(engine):
    """An older setup.sh knows no `assign`: without `snmp`, the request fails its
    checks, and the words that it ends with tell patchbay that the engine is old."""
    from patchbay import snmp_rotation
    text = engine.script.read_text()
    new = text[text.index("    # `assign` in place of"):text.index('    if not text(d.get("credential")')]
    old = text.replace(new, '    names, snmp = d.get("devices"), d.get("snmp")\n').replace(
        "time.time() - then), task)", "time.time() - then))")
    engine.script.write_text(old)
    f = assign(engine)
    rc, out = engine.run("rotate-snmp")
    assert rc == 0, out
    assert php_calls(engine) == [] and not f.exists()
    assert secrets_of(engine)["sw1.example.net"] == OLD
    assert state(engine)["nonce"] == NONCE and state(engine)["state"] == "failed"
    assert state(engine)["reason"].startswith(snmp_rotation.UNREAD)


def test_a_link_in_place_of_the_request_is_removed_and_never_followed(engine, tmp_path):
    """patchbay's user owns the requests folder: a link there to a file that
    only root reads must never bring that file to the script."""
    target = tmp_path / "engine-secrets"
    good = ask(engine)
    target.write_text(good.read_text())   # a valid request, so only the link stops it
    target.chmod(0o600)
    good.unlink()
    good.symlink_to(target)
    rc, out = engine.run("rotate-snmp")
    assert rc == 0
    assert php_calls(engine) == [] and state(engine) is None
    assert not good.is_symlink() and not good.exists()
    assert target.exists() and json.loads(target.read_text())["nonce"] == NONCE
    assert "couldn't read" in out


def test_a_dangling_link_is_removed(engine, tmp_path):
    f = engine.requests / f"{KIND}.json"
    f.symlink_to(tmp_path / "nothing-here")
    rc, out = engine.run("rotate-snmp")
    assert rc == 0 and not f.is_symlink() and php_calls(engine) == []


def test_a_request_that_others_can_read_never_runs(engine):
    f = ask(engine)
    f.chmod(0o644)
    rc, out = engine.run("rotate-snmp")
    assert rc == 0
    assert php_calls(engine) == [] and state(engine) is None and not f.exists()


def test_a_request_of_another_user_never_runs(engine):
    text = engine.script.read_text()
    me = f"requester={os.getuid()} "
    assert me in text
    engine.script.write_text(text.replace(me, f"requester={os.getuid() + 1} "))
    f = ask(engine)
    rc, out = engine.run("rotate-snmp")
    assert rc == 0
    assert php_calls(engine) == [] and state(engine) is None and not f.exists()


def test_a_pipe_in_place_of_the_request_never_blocks_or_runs(engine):
    f = engine.requests / f"{KIND}.json"
    os.mkfifo(f, 0o600)
    rc, out = engine.run("rotate-snmp", timeout=20)
    assert rc == 0
    assert php_calls(engine) == [] and state(engine) is None and not f.exists()


def test_the_script_gets_the_checked_bytes_never_the_path(engine):
    text = engine.script.read_text()
    body = text[text.index("rotate_snmp_locked() {"):text.index("# serve_prepare")]
    assert '< "$req"' not in body and 'php "$snmp_php" "$nonce"' in body
    assert body.count('jread snmp "$req"') == 1


def test_a_large_request_is_read(engine):
    s = engine.load()
    names = [f"sw{i:04d}.example.net" for i in range(2000)]
    s["snmp_devices"] = {n: {"secret": OLD, "answers": [NEW]} for n in names}
    engine.save(s)
    ask(engine, devices=names)
    rc, out = engine.run("rotate-snmp", timeout=60)
    assert rc == 0, out
    assert state(engine)["state"] == "done"


@pytest.mark.skipif(os.geteuid() == 0, reason="root removes files from a read-only folder")
def test_with_a_read_only_requests_folder_the_request_stays_for_patchbay(engine):
    """An older stack file mounts the requests volume read-only in the engine:
    the change still ends, and patchbay removes the request."""
    req = ask(engine)
    engine.requests.chmod(0o500)
    try:
        rc, out = engine.run("rotate-snmp")
        assert rc == 0, out
        assert state(engine)["state"] == "done" and req.exists()
        assert "patchbay removes it" in out
        engine.run("rotate-snmp")
        assert php_calls(engine) == []
    finally:
        engine.requests.chmod(0o700)


def test_the_serve_loop_looks_for_it(engine):
    text = engine.script.read_text()
    loop = text[text.index("serve() {"):text.index("# start: the engine")]
    assert "rotate_snmp || true" in loop
