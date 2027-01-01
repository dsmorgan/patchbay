"""Rename a device in the managed monitoring engine and in patchbay (#747).
The engine is the recording fake of test_devices, which also renames as
LibreNMS 26.12 does: it keeps the id, and refuses a name that it has."""

import contextlib
import json
from urllib.parse import unquote

import httpx
import pytest

from patchbay import (attention, cli, config_repo, db, device_rename, devices, expected_tunnels,
                      host_keys, normalize, pin_ips, pins, poll, settings_store as store, silences, snmp_rotation)
from patchbay.collectors.librenms import own_names
from patchbay.config import environment, load_settings
from patchbay.vault import Vault
from tests import test_devices
from tests.test_config_repo import SW1_V1, SW1_V2, T0, build_repo
from tests.page_forms import forms
from tests.test_devices import V2C, V3, SAME, FakeLibreNMS, add_credential, change, secret_of, stored
from tests.test_devices import signed_in  # noqa: F401
from tests.test_snmp_rotation import answers, requests_dir  # noqa: F401

OLD, NEW, ADDRESS = "sw1", "office", "192.0.2.10"
PASSWORD = "l0gin-CANARY-pass"


class Engine(test_devices.Engine):
    """`on_rename`: "timeout" (does it, and never answers), "lost" (doesn't
    do it, and never answers), "down" (can't connect), or a refusal."""
    on_rename = None
    silent_list = False

    def __call__(self, request):
        path = request.url.raw_path.decode()
        if self.silent_list and request.method == "GET":
            raise httpx.ReadTimeout("no list", request=request)
        if request.method != "PATCH" or "/rename/" not in path:
            return super().__call__(request)
        self.seen.append(request)
        found, new = path.removeprefix("/api/v0/devices/").split("/rename/")
        new = unquote(new)
        if self.on_rename == "down":
            raise httpx.ConnectError("refused", request=request)
        if self.on_rename == "lost":
            raise httpx.ReadTimeout("no answer", request=request)
        if isinstance(self.on_rename, tuple):
            return httpx.Response(self.on_rename[0], json={"status": "error",
                                                           "message": self.on_rename[1]})
        self.do(int(found), new)
        if self.on_rename == "timeout":
            raise httpx.ReadTimeout("no answer", request=request)
        return httpx.Response(200, json={"status": "ok", "message": "Device renamed"})

    def do(self, device_id, new):
        old = next(n for n, d in self.devices.items() if d["device_id"] == device_id)
        assert new == old or new not in self.devices
        self.devices[new] = {**self.devices.pop(old), "hostname": new}

    def renames(self):
        return [r.url.path for r in self.seen if "/rename/" in r.url.path]


@pytest.fixture()
def engine(tmp_path, clean_env):
    link = tmp_path / "link"
    link.mkdir()
    from patchbay import managed
    (link / managed.MONITOR_FILE).write_text(json.dumps(test_devices.LINK))
    clean_env.setattr(managed, "LINK_DIR", str(link))
    clean_env.setattr(managed, "CONFIG_BACKUP_DIR", str(tmp_path / "no-config-backup"))
    fake = Engine()
    fake.link = link
    clean_env.setattr(devices, "_client", lambda settings, poll: httpx.Client(
        transport=httpx.MockTransport(fake)))
    clean_env.setattr(devices, "POLL_WAIT_S", 0.0)
    clean_env.setattr(poll, "_pin", lambda *a, **k: None)
    change(lambda d: add_credential(d, V2C), secret_of(V2C))
    return fake


@pytest.fixture()
def conn(engine):
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        yield c


def there(engine, name, address=ADDRESS, sysname="", **more):
    """A device on Settings that the engine has."""
    engine.devices[name] = {"device_id": 40 + len(engine.devices), "hostname": name,
                            "sysName": sysname, "os": "ios", "hardware": "C2960", "status": 1,
                            "disabled": 0, "overwrite_ip": address, **more}
    change(lambda d: {**d, "devices": [*d.get("devices", ()), {
        "name": name, "address": address, "snmp": "switches"}]})


class Collector(FakeLibreNMS):
    """The parts of the LibreNMS collector that follow a device's name."""

    def collect(self, settings, conn):
        rows = own_names(list(self.engine.devices.values()), settings.former_names)
        db.save_raw(conn, source="librenms", endpoint="devices", payload=rows)
        names = [d["sysName"] or d["hostname"] for d in rows]
        for d, name in zip(rows, names):
            db.upsert_device(conn, name=name, source="librenms", mgmt_ip=d["overwrite_ip"],
                             role="switch", status="up" if d["status"] else "down")
        db.retire_devices(conn, source="librenms", keep=names)
        return "ok"


def run_poll(engine):
    report = poll.Report()
    with db.connect(load_settings().db_path) as c:
        db.init(c)
        poll.run_cycle(c, load_settings(), {"librenms": Collector(engine)}, report,
                       configured=["librenms"], full=True)
    return report.lines


def rename(conn, old=OLD, new=NEW):
    return devices.rename(conn, load_settings(), environment(), "test", old, new)


def names(what="devices", field="name"):
    return [e[field] for e in stored().doc.get(what, ())]


def records(conn):
    return {r[0] for r in conn.execute("SELECT name FROM devices")}


# --- the engine --------------------------------------------------------------------

def test_a_rename_keeps_the_engines_device_and_both_lists(engine, conn):
    there(engine, OLD)
    run_poll(engine)
    before = engine.devices[OLD]["device_id"]
    assert rename(conn, new="sw1.example.net") == "sw1.example.net"
    assert engine.renames() == [f"/api/v0/devices/{before}/rename/sw1.example.net"]
    assert engine.devices["sw1.example.net"]["device_id"] == before
    device, = stored().doc["devices"]
    assert device == {"name": "sw1.example.net", "address": ADDRESS, "snmp": "switches",
                      "was": ["sw1"]}
    assert records(conn) == {"sw1"}         # its short name is the same record
    # the page has it before the next poll, and no poll adds it again
    assert list(devices.engine_devices(conn)) == ["sw1.example.net"]
    run_poll(engine)
    run_poll(engine)
    assert engine.posts() == [] and len(engine.devices) == 1
    assert db.poll_lease_owner(conn) is None and device_rename.pending(conn) is None


@pytest.mark.parametrize("answer,why", [
    ((500, "there's an existing RRD folder"), "refused it (HTTP 500): there's an existing RRD"),
    ("down", "didn't answer. Check on Ops")])
def test_when_the_engine_doesnt_rename_nothing_changes(engine, conn, answer, why):
    there(engine, OLD)
    run_poll(engine)
    engine.on_rename = answer
    with pytest.raises(devices.EngineError) as e:
        rename(conn)
    assert why in str(e.value)
    assert names() == [OLD] and records(conn) == {OLD}
    assert device_rename.pending(conn) is None and db.poll_lease_owner(conn) is None
    run_poll(engine)
    assert engine.posts() == []


def test_a_timeout_after_which_the_engine_did_it_is_a_rename(engine, conn):
    there(engine, OLD)
    engine.on_rename = "timeout"
    rename(conn)
    assert names() == [NEW] and device_rename.pending(conn) is None


@pytest.mark.parametrize("did", [True, False])
def test_a_rename_without_an_answer_waits_for_a_poll(engine, conn, clean_env, did):
    """The engine's list doesn't answer either: a later poll knows, by the id."""
    there(engine, OLD)
    run_poll(engine)
    engine.on_rename = "lost"
    with pytest.raises(devices.EngineError, match="finds out at the next poll"):
        rename(conn)
    assert names() == [OLD] and device_rename.pending(conn)["new"] == NEW
    run_poll(engine)            # too early to say that it won't
    assert names() == [OLD] and device_rename.pending(conn) and engine.posts() == []
    if did:
        engine.do(40, NEW)
    else:
        at = db.now() + 3600
        clean_env.setattr(device_rename.db, "now", lambda: at)
    lines = run_poll(engine)
    assert names() == [NEW if did else OLD], lines
    assert device_rename.pending(conn) is None and engine.posts() == []
    assert any(("sw1 is now office" if did else "didn't rename sw1 to office") in ln
               for ln in lines), lines


def test_a_stop_between_the_engine_and_the_save_ends_at_the_next_poll(engine, conn, clean_env):
    there(engine, OLD)
    run_poll(engine)
    conn.execute("INSERT INTO positions (name, x, y) VALUES (?, 1, 2)", (OLD,))
    conn.commit()
    with clean_env.context() as m:
        m.setattr(device_rename, "save", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            rename(conn)
    assert names() == [OLD] and list(engine.devices) == [NEW]
    lines = run_poll(engine)
    assert names() == [NEW] and engine.posts() == [] and len(engine.devices) == 1, lines
    run_poll(engine)
    assert records(conn) == {NEW} and engine.posts() == []
    assert conn.execute("SELECT name FROM positions").fetchall()[0][0] == NEW


def _open(conn, device_id=40, new=NEW):
    """A rename that the engine was asked for, past every check."""
    db.set_state(conn, device_rename.RENAME_KEY, json.dumps(
        {"id": device_id, "old": OLD, "new": new, "who": "test", "at": db.now()}))
    conn.commit()


def test_a_rename_that_cant_be_saved_is_never_an_add(engine, conn, clean_env):
    """The engine has the new name, and so has another device on Settings,
    which nothing there allows (the next test): the poll says so, and doesn't
    add the old name again."""
    there(engine, OLD)
    there(engine, "office.lan", "192.0.2.20")
    _open(conn)
    engine.do(40, NEW)
    lines = run_poll(engine)
    assert any("renamed sw1 to office, and patchbay can't" in ln for ln in lines), lines
    assert engine.posts() == [] and device_rename.pending(conn)
    assert names() == [OLD, "office.lan"]
    # and it doesn't keep Edit, Delete, and Pause from sw1 for good
    clean_env.setattr(device_rename.db, "now", lambda at=db.now() + devices.RETRY_S: at)
    lines = run_poll(engine)
    assert any("gave up on saving that after an hour, so it still has sw1: office.lan has that name"
               in ln for ln in lines), lines
    assert device_rename.waits(conn, [OLD, NEW]) is None


def test_no_device_takes_the_new_name_of_an_open_rename(engine, conn, tmp_path, clean_env, capsys):
    there(engine, OLD)
    device_rename.begin(conn, "test", 40, OLD, NEW)
    before = stored().doc["devices"]
    for name in ("office.lan", "OFFICE"):
        with pytest.raises(store.DevicesRefused, match="still finding out"):
            change(lambda d: {**d, "devices": [*d["devices"], {
                "name": name, "address": "192.0.2.20", "snmp": "switches"}]})
    doc = {k: v for k, v in stored().doc.items() if k == "snmp_credentials"}
    assert _import(tmp_path, {**doc, "devices": [*before, {
        "name": NEW, "address": "192.0.2.20"}]}, clean_env) != 0
    assert "still finding out" in capsys.readouterr().err and stored().doc["devices"] == before
    change(lambda d: {**d, "devices": [*d["devices"], {"name": "sw2", "address": "192.0.2.20"}]})
    # and one that took it since the check stops the rename
    device_rename.drop(conn)
    with pytest.raises(store.DevicesRefused, match="sw2 has that name already"):
        device_rename.begin(conn, "test", 40, OLD, "sw2")
    assert device_rename.pending(conn) is None


def test_a_record_that_a_poll_made_under_the_new_name_is_the_devices(engine, conn, signed_in):  # noqa: F811
    """Its record has no address: no system name, and none in the engine."""
    there(engine, OLD, overwrite_ip=None)
    run_poll(engine)
    _open(conn)
    engine.do(40, NEW)
    db.upsert_device(conn, name=NEW, source="librenms")
    db.upsert_device(conn, name="other", source="vsphere", mgmt_ip="192.0.2.30")
    conn.commit()
    assert "another device called office" in device_rename.problem(conn, stored().doc, OLD, NEW)
    run_poll(engine)
    assert names() == [NEW] and records(conn) == {NEW, "other"}
    assert device_rename.pending(conn) is None and engine.posts() == []
    r = signed_in.post("/settings/devices/polling", data={"name": NEW, "to": "paused"},
                       headers=SAME)
    assert r.status_code == 303


def test_an_open_rename_ends_by_the_devices_id_and_its_new_name_alone(engine, conn, clean_env):
    there(engine, OLD)
    run_poll(engine)
    # another device has the new name, and this one a third: neither is the rename
    _open(conn)
    engine.do(40, "third")
    engine.devices[NEW] = {**engine.devices["third"], "device_id": 77, "hostname": NEW}
    run_poll(engine)
    assert names() == [OLD] and device_rename.pending(conn)
    clean_env.setattr(device_rename.db, "now", lambda at=db.now() + 600: at)
    assert any("didn't rename sw1 to office" in ln for ln in devices.settle(
        conn, environment(), list(engine.devices.values())))
    assert names() == [OLD] and device_rename.pending(conn) is None


# --- where the engine polls it ----------------------------------------------------------

BY_IP = "192.0.2.8"


def _held(engine):
    """The address that each device has as its override, when it is renamed."""
    seen = []
    real = engine.do
    engine.do = lambda i, new: (seen.append(next(
        d["overwrite_ip"] for d in engine.devices.values() if d["device_id"] == i)), real(i, new))
    return seen


@pytest.mark.parametrize("name,resolved,override", [
    (BY_IP, BY_IP, None), (BY_IP, None, ""), (OLD, BY_IP, None), (OLD, None, None),
    (OLD, "0.0.0.0", None)])
def test_a_device_without_an_override_gets_its_address_before_the_rename(engine, conn, name, resolved,
                                                                         override):
    there(engine, name, BY_IP, overwrite_ip=override, ip=resolved)
    # a pin that patchbay had there once isn't one now, and Don't pin stays
    pins.record(conn, 40, name, BY_IP)
    pins.set_dont_pin(conn, 40, name, True)
    conn.commit()
    held = _held(engine)
    rename(conn, name, "box2")
    assert held == [BY_IP] and names() == ["box2"]
    assert engine.patches_sent()[0].content == json.dumps(
        {"field": "overwrite_ip", "data": BY_IP}, separators=(",", ":")).encode()
    assert devices.engine_devices(conn) is None
    assert pins.owned(conn) == {40: pins.Owned(None, True)}


@pytest.mark.parametrize("mode", ["once", "follow"])
def test_the_pin_step_leaves_that_override_where_dns_has_another_address(engine, conn, mode):
    there(engine, BY_IP, BY_IP, overwrite_ip=None)
    pins.record(conn, 40, BY_IP, BY_IP)
    conn.commit()
    rename(conn, BY_IP, "box2")
    row, = pin_ips.plan(list(engine.devices.values()), {"box2": frozenset({"192.0.2.99"})}, None,
                        pins.owned(conn), mode)
    assert not row.write and not row.syncable and row.owner == pins.OPERATOR


@pytest.mark.parametrize("by_hand", [False, True])
def test_follow_doesnt_move_a_renamed_device_until_dns_agrees(engine, conn, by_hand):
    """patchbay owns the pin. `by_hand`: someone renamed it in the engine."""
    there(engine, OLD)
    pins.record(conn, 40, OLD, ADDRESS)
    conn.commit()
    if by_hand:
        engine.do(40, NEW)
    rename(conn)

    def step(address):
        rows = pin_ips.plan(list(engine.devices.values()), {NEW: frozenset({address})}, None,
                            pins.owned(conn), "follow")
        pin_ips.record(conn, rows, [], pins.PINNED_NOW)
        return rows[0]
    row = step("192.0.2.99")
    assert not row.write and row.owner == pins.OPERATOR
    row = step(ADDRESS)         # DNS has it now: the pin is patchbay's again
    assert not row.write and row.owner == pins.PATCHBAY
    assert step("192.0.2.99").write


def test_the_stored_list_has_the_override_before_the_next_poll(engine, conn):
    there(engine, OLD, overwrite_ip=None, ip=ADDRESS)
    run_poll(engine)
    assert devices.engine_devices(conn)[OLD]["overwrite_ip"] is None
    rename(conn)
    assert devices.engine_devices(conn)[NEW]["overwrite_ip"] == ADDRESS


def test_a_lapsed_rename_lease_is_none(conn):
    owner = db.lease_owner("rename")
    assert db.claim_poll_lease(conn, owner) == db.LEASE_CLAIMED and db.leased_for(conn, "rename")
    assert not db.leased_for(conn, "poll")
    db.claim_poll_lease(conn, owner, ttl=-1)
    assert not db.leased_for(conn, "rename")


def test_a_device_with_an_override_keeps_it(engine, conn):
    """Whoever set it, a rename doesn't change where the engine polls it."""
    there(engine, OLD, overwrite_ip="192.0.2.77", ip="192.0.2.77")
    held = _held(engine)
    rename(conn)
    assert held == ["192.0.2.77"] and len(engine.patches_sent()) == 1


def test_a_device_that_the_engine_polls_elsewhere_isnt_renamed(engine, conn):
    there(engine, OLD, overwrite_ip=None, ip="192.0.2.77")
    with pytest.raises(store.DevicesRefused, match="polls sw1 at 192.0.2.77, and Settings has"):
        rename(conn)
    assert engine.patches_sent() == [] and names() == [OLD]


@pytest.mark.parametrize("how", ["refused", "ignored", "silent"])
def test_no_rename_without_the_override(engine, conn, clean_env, how):
    there(engine, OLD, overwrite_ip=None)
    real = test_devices.Engine.__call__

    def answer(self, request):
        if request.method == "PATCH":
            self.seen.append(request)
            if how == "silent":
                raise httpx.ReadTimeout("no answer", request=request)
            return httpx.Response(403 if how == "refused" else 200, json={"status": "ok"})
        return real(self, request)
    clean_env.setattr(test_devices.Engine, "__call__", answer)
    with pytest.raises(devices.EngineError):
        rename(conn)
    assert engine.renames() == [] and names() == [OLD] and device_rename.pending(conn) is None


def test_only_the_device_at_the_same_address_is_taken_over(engine, conn):
    there(engine, OLD)
    engine.do(40, NEW)
    engine.devices[NEW]["overwrite_ip"] = "192.0.2.99"
    with pytest.raises(devices.EngineError, match="has another device called office"):
        rename(conn)
    assert names() == [OLD] and engine.renames() == []


def test_no_rename_while_settings_changes_the_device(engine, conn):
    there(engine, OLD)
    devices.mark(conn, OLD)
    with pytest.raises(store.DevicesRefused, match="Settings is changing sw1 now"):
        rename(conn)
    assert engine.renames() == []


def test_a_rename_renews_its_lease(engine, conn, clean_env):
    there(engine, OLD)
    beating, during = [], []

    @contextlib.contextmanager
    def beat(path, owner, **kw):
        beating.append(owner)
        yield
        beating.clear()
    clean_env.setattr(db, "lease_heartbeat", beat)
    real = engine.do
    engine.do = lambda *a: (during.extend(beating), real(*a))
    rename(conn)
    assert len(during) == 1 and during[0].startswith("rename:")


def test_the_next_rename_ends_the_one_before_it(engine, conn):
    there(engine, OLD)
    engine.on_rename, engine.silent_list = "timeout", False
    with pytest.MonkeyPatch.context() as m:
        m.setattr(device_rename, "save", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            rename(conn)
    engine.on_rename = None
    with pytest.raises(store.DevicesRefused, match="isn't on the list anymore"):
        rename(conn, OLD, "other")          # it is called office now
    assert names() == [NEW]
    rename(conn, NEW, "other")
    assert names() == ["other"] and stored().doc["devices"][0]["was"] == [OLD, NEW]


def test_no_rename_during_a_poll(engine, conn):
    there(engine, OLD)
    assert db.claim_poll_lease(conn, "poll") == db.LEASE_CLAIMED
    with pytest.raises(store.DevicesRefused, match="patchbay is polling now"):
        rename(conn)
    assert engine.renames() == [] and db.poll_lease_owner(conn) == "poll"


def test_no_rename_during_a_change_of_its_snmp_credential(engine, conn):
    there(engine, OLD)
    db.set_state(conn, snmp_rotation.PENDING_KEY, json.dumps(
        {"nonce": "n", "credential": "switches", "devices": [OLD], "sealed": "x",
         "requested": db.now()}))
    conn.commit()
    with pytest.raises(store.DevicesRefused, match="still changing the secret"):
        rename(conn)
    assert engine.renames() == [] and device_rename.pending(conn) is None


def test_nothing_else_changes_a_device_during_its_rename(engine, conn, signed_in):  # noqa: F811
    there(engine, OLD)
    device_rename.begin(conn, "test", 40, OLD, NEW)
    r = signed_in.post("/settings/devices/polling", data={"name": OLD, "to": "paused"},
                       headers=SAME)
    assert r.status_code == 409 and engine.patches_sent() == []


Engine.patches_sent = lambda self: [r for r in self.seen if r.method == "PATCH"]


def test_a_rename_that_someone_made_in_the_engine_is_taken_over(engine, conn):
    there(engine, OLD)
    engine.do(40, NEW)
    rename(conn)
    assert names() == [NEW] and engine.renames() == []


def test_a_device_that_the_engine_lacks_is_renamed_here_and_added_once(engine, conn):
    there(engine, OLD)
    engine.devices.clear()
    there(engine, "sw9", "192.0.2.19")
    rename(conn)
    run_poll(engine)
    assert [p["hostname"] for p in engine.posts()] == [NEW]


def test_an_address_as_a_name_is_one_part_of_the_path(engine, conn):
    there(engine, OLD, "2001:db8::1")
    rename(conn, new="2001:db8::1")
    assert "2001:db8::1" in engine.devices and names() == ["2001:db8::1"]


# --- names -------------------------------------------------------------------------

@pytest.mark.parametrize("new", ["sw2", "SW2", "sw2.example.net", "sw2.", "former", "Former.lan",
                                 "192.0.2.20", "nas"])
def test_a_name_that_another_device_has_or_had_is_refused(engine, conn, new):
    there(engine, OLD)
    there(engine, "former", "192.0.2.20")
    rename(conn, "former", "sw2")
    db.upsert_device(conn, name="nas", source="vsphere", mgmt_ip="192.0.2.30")
    conn.commit()
    before = engine.renames()
    with pytest.raises(store.DevicesRefused):
        rename(conn, new=new)
    assert engine.renames() == before and names() == [OLD, "sw2"]


def test_a_new_device_or_a_file_cant_take_an_earlier_name(engine, conn):
    there(engine, OLD)
    rename(conn)
    with pytest.raises(store.DevicesRefused, match="The name sw1 belonged to office.*Use another"):
        there(engine, "SW1", "192.0.2.20")
    doc = stored().doc
    again = store.from_toml(store.to_toml(doc))
    assert again["devices"] == doc["devices"] and again["devices"][0]["was"] == [OLD]


def test_a_device_goes_back_to_its_name(engine, conn):
    there(engine, OLD)
    run_poll(engine)
    rename(conn)
    run_poll(engine)
    assert records(conn) == {NEW}
    rename(conn, NEW, OLD)
    run_poll(engine)
    assert records(conn) == {OLD} and engine.posts() == []
    assert stored().doc["devices"][0]["was"] == [NEW]
    assert dict(conn.execute("SELECT alias, canonical FROM aliases").fetchall()) == {NEW: OLD}


LONG = ".".join(["a" * 60, "b" * 60, "c" * 6])      # 128 characters


@pytest.mark.parametrize("name,why", [(LONG + "d", "129 characters"), ("_office", "underscore"),
                                      ("office._x.lan", "underscore")])
def test_a_name_that_the_engine_cant_store_never_reaches_it(engine, conn, signed_in, name, why):  # noqa: F811
    """LibreNMS keeps 128 characters: it gives the graphs a folder with the
    whole name, and looks for them under the cut one."""
    there(engine, OLD)
    seen = len(engine.seen)
    with pytest.raises(store.DevicesRefused, match=why):
        rename(conn, new=name)
    r = signed_in.post("/settings/devices/add", headers=SAME, data={
        "name": name, "address": "192.0.2.20", "snmp": "switches"})
    assert r.status_code == 400 and why in r.text
    # one from an import, which only the poll sends
    with pytest.raises(devices.EngineError, match=why):
        devices.add(load_settings(), {"name": name, "address": "192.0.2.20"}, V2C, {})
    assert len(engine.seen) == seen and names() == [OLD]


def test_the_longest_name_that_the_engine_stores(engine, conn):
    assert len(LONG) == 128
    there(engine, OLD)
    rename(conn, new=LONG)
    assert names() == [LONG]


# --- what patchbay stores ----------------------------------------------------------

def test_a_device_with_a_system_name_keeps_its_record(engine, conn):
    there(engine, OLD, sysname="sw1")
    run_poll(engine)
    rename(conn)
    run_poll(engine)
    assert records(conn) == {"sw1"}
    # the config backup engine calls it by its new hostname
    assert normalize.declared_name_resolver(conn)(NEW) == "sw1"


def test_everything_stored_by_a_records_name_goes_with_it(engine, conn):
    there(engine, OLD)
    there(engine, "sw2", "192.0.2.20")
    run_poll(engine)
    change(lambda d: {**d, "cables": [{"from": "sw1.example.net:1/1/1", "to": "sw2:1/1/1"}],
                      "device_roles": [{"device": OLD, "role": "router"}],
                      "aliases": [{"name": "serial9", "device": OLD}]})
    dev = conn.execute("SELECT id FROM devices WHERE name = ?", (OLD,)).fetchone()[0]
    db.upsert_interface(conn, device_id=dev, name="1/1/1", source="librenms")
    conn.execute("INSERT INTO positions (name, x, y) VALUES (?, 1, 2)", (OLD,))
    expected_tunnels.add(conn, OLD, "ipsec", "site")
    for kind, scope in (("device", OLD), ("port", "sw1:1/1/1"), ("key", "device:sw1"),
                        ("key", "link-down:sw1:1/1/1:sw2:1/1/1"), ("device", "sw10")):
        conn.execute("INSERT INTO alert_silences (kind, scope, created_at) VALUES (?, ?, 1)",
                     (kind, scope))
    conn.execute("INSERT INTO alerts (key, rule, category, severity, state, raised_at, about) "
                 "VALUES ('device:sw1', 'device-down', 'device', 'crit', 'active', 1, ?)",
                 (json.dumps({"devices": [OLD], "ports": []}),))
    conn.execute("INSERT INTO host_key_history VALUES (?, ?, 'SHA256:x', 'unexpected', 1)",
                 (OLD, ADDRESS))
    conn.commit()
    rename(conn, new="zed")
    assert records(conn) == {"zed", "sw2"}
    assert conn.execute("SELECT device_id FROM interfaces").fetchone()[0] == dev
    assert conn.execute("SELECT id FROM devices WHERE name = 'zed'").fetchone()[0] == dev
    assert [r[0] for r in conn.execute("SELECT name FROM positions")] == ["zed"]
    assert [t["device"] for t in expected_tunnels.load(conn)] == ["zed"]
    assert {(s["kind"], s["scope"]) for s in silences.all_silences(conn)} == {
        ("device", "zed"), ("port", "zed:1/1/1"), ("key", "device:zed"),
        ("key", "link-down:sw2:1/1/1:zed:1/1/1"), ("device", "sw10")}
    key, about = conn.execute("SELECT key, about FROM alerts").fetchone()
    assert key == "device:zed" and json.loads(about)["devices"] == ["zed"]
    assert tuple(conn.execute("SELECT name, state FROM host_key_history").fetchone()) == (
        "zed", "unexpected")
    doc = stored().doc
    assert doc["cables"] == [{"from": "zed:1/1/1", "to": "sw2:1/1/1"}]
    assert doc["device_roles"][0]["device"] == doc["aliases"][0]["device"] == "zed"
    run_poll(engine)
    assert records(conn) == {"zed", "sw2"}
    assert conn.execute("SELECT role FROM devices WHERE name = 'zed'").fetchone()[0] == "router"
    assert conn.execute("SELECT id FROM devices WHERE name = 'zed'").fetchone()[0] == dev


def test_a_leftover_entry_for_the_new_name_gives_way(engine, conn, tmp_path, clean_env):
    """Else it would win, or leave a settings file that can't be imported."""
    there(engine, OLD)
    there(engine, "sw2", "192.0.2.20")
    run_poll(engine)
    both = (("sw1.example.net", 1), ("zed", 2))
    change(lambda d: {
        **d, "device_roles": [{"device": OLD, "role": "router"}, {"device": "ZED", "role": "ap"},
                              {"device": "gone", "role": "ap"}],
        "device_traversal": [{"device": OLD, "pass_through": True},
                              {"device": "ZED", "pass_through": True},
                              {"device": "gone", "pass_through": True}],
        "vlan_filters": [{"port": f"{n}:1", "vlans": [v]} for n, v in both],
        "capacities": [{"port": f"{n}:1", "capacity": f"{v}G"} for n, v in both]
        + [{"port": "zed:9", "capacity": "5G"}],
        "unmanaged_switches": [{"port": f"{n}:2", "name": f"desk{v}"} for n, v in both],
        "internet": [{"provider": f"isp{v}", "port": f"{n}:3"} for n, v in both],
        "components": [{"component": n, "part_of": f"rack{v}"} for n, v in both],
        "cables": [{"from": "zed:4", "to": "gone:1"}, {"from": "sw2:1", "to": "sw1:4"},
                   {"from": "gone:2", "to": "zed:5"}],
        "aliases": [{"name": "zed", "device": "gone"}, {"name": "serial9", "device": OLD}]})
    rename(conn, new="zed")
    doc = stored().doc
    assert {k: doc[k] for k in device_rename.NAMED} == {
            "device_roles": [{"device": "zed", "role": "router"}, {"device": "gone", "role": "ap"}],
            "device_traversal": [{"device": "zed", "pass_through": True},
                                  {"device": "gone", "pass_through": True}],
        "vlan_filters": [{"port": "zed:1", "vlans": [1]}],
        "capacities": [{"port": "zed:1", "capacity": "1G"}, {"port": "zed:9", "capacity": "5G"}],
        "unmanaged_switches": [{"port": "zed:2", "name": "desk1"}],
        "internet": [{"provider": "isp1", "port": "zed:3"}],
        "components": [{"component": "zed", "part_of": "rack1"}],
        "cables": [{"from": "sw2:1", "to": "zed:4"}, {"from": "gone:2", "to": "zed:5"}],
        "aliases": [{"name": "serial9", "device": "zed"}]}
    assert store.from_toml(store.to_toml(doc)) == doc


@pytest.mark.parametrize("leftover", [False, True])
def test_the_devices_own_entries_all_stay(engine, conn, tmp_path, clean_env, leftover):
    """Several for one port, as a breakout cable has, and in several spellings."""
    there(engine, OLD)
    run_poll(engine)

    def entries(*names):
        """Two entries or more for each device or port, by each of `names`."""
        every = list(enumerate(names))
        return {
            "device_roles": [{"device": n, "role": store.DEVICE_ROLES[i]} for i, n in every],
            "device_traversal": [{"device": n, "pass_through": True} for i, n in every],
            "vlan_filters": [{"port": f"{n}:1", "vlans": [i + 1]} for i, n in every],
            "capacities": [{"port": f"{n}:1", "capacity": f"{i + 1}G"} for i, n in every],
            "unmanaged_switches": [{"port": f"{n}:2", "name": f"desk{i}{x}"}
                                   for i, n in every for x in "ab"],
            "internet": [{"provider": f"isp{i}{x}", "port": f"{n}:3"} for i, n in every for x in "ab"],
            "components": [{"component": n, "part_of": f"rack{i}{x}"} for i, n in every for x in "ab"],
            "cables": [c for i, n in every for c in (
                {"from": f"{n}:49", "to": f"srv{i}a:1"}, {"from": f"srv{i}b:1", "to": f"{n}:49"},
                {"from": f"{n}:49", "to": f"srv{i}c:1"})],
            "aliases": [{"name": f"serial{i}", "device": n} for i, n in every]}
    own = entries(OLD, "SW1", "sw1.example.net")
    old = {k: [e for e in v if "serial" not in str(e)] for k, v in entries("zed").items()}
    doc = {**stored().doc, **own}
    if leftover:
        doc = {**doc, **{k: [*old[k], *own[k]] for k in own}}
    assert store.from_toml(store.to_toml(doc)) == doc       # the file's own check takes them
    change(lambda d: doc)
    rename(conn, new="zed")
    now = stored().doc
    resolve = normalize.declared_name_resolver(conn)
    for setting, fields in device_rename.NAMED.items():
        assert len(now[setting]) == len(own[setting]), setting
        for e, was in zip(now[setting], own[setting]):
            for f in was:
                if f not in fields or not was[f].lower().startswith("sw1"):
                    assert e[f] == was[f]
                    continue
                device, _, port = e[f].partition(":")
                assert resolve(device) == "zed" and port == was[f].partition(":")[2]
    assert store.from_toml(store.to_toml(now)) == now
    assert _import(tmp_path, now, clean_env) == 0 and stored().doc == now


def test_what_patchbay_keeps_by_name_beside_the_settings(engine, conn):
    there(engine, OLD)
    there(engine, "sw10", "192.0.2.20")
    run_poll(engine)
    for key in device_rename.BY_NAME:
        db.set_state(conn, key, json.dumps({OLD: {"at": 1, "why": "x"}, "sw10": {"at": 2}}))
    db.set_state(conn, attention.DOWN_BEFORE_ROLE, json.dumps([OLD, "sw10"]))
    db.record_boot(conn, device=OLD, source="librenms", ref="40", uptime_s=5000)
    conn.executemany("INSERT INTO positions (name, x, y) VALUES (?, ?, 0)", [
        ("unmanaged@sw1:1/1/1", 1), ("unmanaged@sw10:1/1/1", 2), ("unmanaged@office:1/1/1", 3)])
    # another source has a record of it by the new name, at its address
    db.upsert_device(conn, name=NEW, source="vsphere", mgmt_ip=ADDRESS)
    conn.commit()
    rename(conn)
    for key in device_rename.BY_NAME:
        assert json.loads(db.get_state(conn, key)) == {NEW: {"at": 1, "why": "x"},
                                                       "sw10": {"at": 2}}
    assert json.loads(db.get_state(conn, attention.DOWN_BEFORE_ROLE)) == [NEW, "sw10"]
    assert [r[0] for r in conn.execute("SELECT device FROM device_boot")] == [NEW]
    assert dict(conn.execute("SELECT name, x FROM positions").fetchall()) == {
        "unmanaged@office:1/1/1": 1, "unmanaged@sw10:1/1/1": 2}
    assert records(conn) == {NEW, "sw10"}


def test_a_device_that_told_the_engine_nothing_doesnt_keep_its_old_name(engine, conn):
    """LibreNMS put the hostname in as its system name, and leaves it there."""
    there(engine, OLD, sysname=OLD, os="generic", hardware=None)
    run_poll(engine)
    rename(conn)
    assert engine.devices[NEW]["sysName"] == OLD
    assert devices.gave_nothing(devices.engine_devices(conn)[NEW])
    run_poll(engine)
    assert records(conn) == {NEW}
    assert devices.gave_nothing(devices.engine_devices(conn)[NEW])


def test_a_device_that_another_source_names_isnt_split(engine, conn):
    there(engine, OLD)
    run_poll(engine)
    dev = conn.execute("SELECT id FROM devices").fetchone()[0]
    db.upsert_interface(conn, device_id=dev, name="eth0", source="unifi")
    conn.commit()
    with pytest.raises(store.DevicesRefused, match="show it twice"):
        rename(conn)
    assert engine.renames() == []
    rename(conn, new="sw1.example.net")     # the same record


def test_another_device_can_report_the_old_name_later(engine, conn):
    there(engine, OLD)
    run_poll(engine)
    rename(conn)
    db.upsert_device(conn, name=OLD, source="vsphere", mgmt_ip="192.0.2.99")
    conn.execute("INSERT INTO positions (name, x, y) VALUES (?, 5, 5)", (OLD,))
    conn.commit()
    run_poll(engine)
    assert records(conn) == {OLD, NEW}
    assert [r[0] for r in conn.execute("SELECT name FROM positions")] == [OLD]


def test_a_paused_device_stays_paused_since_the_same_time(engine, conn, signed_in):  # noqa: F811
    there(engine, OLD)
    signed_in.post("/settings/devices/polling", data={"name": OLD, "to": "paused"},
                   headers=test_devices.SAME)
    since = store.paused_since(conn)[("devices", OLD)]
    rename(conn)
    assert engine.devices[NEW]["disabled"] == 1
    assert stored().doc["devices"][0]["polling"] == "paused"
    assert store.paused_since(conn) == {("devices", NEW): since}
    assert not any("devices:" in ln for ln in run_poll(engine))


# --- the login's password ----------------------------------------------------------

def _logins(engine):
    """sw1 has the login's password, and sw2 waits for it."""
    there(engine, OLD)
    there(engine, "sw2", "192.0.2.20")

    def entry(name):
        return {"device": name, "login": "backup", "model": "ios"}
    with db.connect(load_settings().db_path) as c:
        store.change_devices_logins(c, environment(), "test", lambda d, saved: (
            {**d, "logins": [{"name": "backup", "user": "ox"}], "device_logins": [entry(OLD)]},
            {"backup": store.Typed(PASSWORD, "en4ble-CANARY")}))
        store.change_logins(c, environment(), "import", lambda d, saved: (
            {**d, "device_logins": [entry(OLD), entry("sw2")]}, {}))


def _sealed(conn):
    row = conn.execute("SELECT sealed FROM login_secrets WHERE name = 'backup'").fetchone()
    return store.open_login_all(Vault(environment()), "backup", row[0])


def test_the_password_follows_the_device_and_goes_nowhere_else(engine, conn):
    _logins(engine)
    assert _sealed(conn) == ([[OLD, ADDRESS]], PASSWORD, "en4ble-CANARY")
    rename(conn, "sw2", "sw3")              # one that waits still does
    assert _sealed(conn)[0] == [[OLD, ADDRESS]]
    rename(conn)
    assert _sealed(conn) == ([[NEW, ADDRESS]], PASSWORD, "en4ble-CANARY")
    assert names("device_logins", "device") == [NEW, "sw3"]
    history = json.dumps([tuple(r) for r in conn.execute("SELECT * FROM settings_history")])
    assert "CANARY" not in history


# --- the SSH host key ----------------------------------------------------------------

def test_no_rename_while_a_confirmed_key_is_expected(engine, conn, clean_env):
    """The engine matches the request by name: it would take any key after a
    rename, and send that device the login (images/config-backup/hostkeys.rb)."""
    there(engine, OLD)
    clean_env.setattr(host_keys.config_backup, "engine_managed", lambda settings: True)
    conn.execute("INSERT INTO host_key_history VALUES (?, ?, 'SHA256:x', 'expected', 1)",
                 (OLD, ADDRESS))
    conn.commit()
    with pytest.raises(store.DevicesRefused, match="SSH host key that you confirmed for sw1"):
        rename(conn)
    assert engine.renames() == [] and names() == [OLD]
    conn.execute("UPDATE host_key_history SET state = 'trusted'")
    conn.commit()
    view = host_keys.View((host_keys.Device(OLD, ADDRESS, "forgetting"),))
    clean_env.setattr(host_keys, "read", lambda *a: view)
    with pytest.raises(store.DevicesRefused, match="about to forget the SSH host key of sw1"):
        rename(conn)
    clean_env.setattr(host_keys, "read", lambda *a: None)
    rename(conn)


# --- config history ----------------------------------------------------------------

def test_the_earlier_names_history_is_the_devices(tmp_path):
    repo = tmp_path / "repo" / "configs.git"
    repo.parent.mkdir()
    ids = build_repo(repo, [("sw1", SW1_V1, T0, 0), ("other", "x\n", T0 + 1, 0),
                            ("sw1", SW1_V2, T0 + 2, 0)])
    config_repo.forget_index()
    reader = config_repo.RepoReader(str(tmp_path), former={"office": ("sw1",)})
    with reader as r:
        found = r.versions("office")
        assert [v["oid"] for v in found] == [ids[2], ids[0]]
        assert r.current_text("office") == r.version_text("office", found[0], 1)
        assert r.version_text("office", found[1], 2).splitlines() == SW1_V1.splitlines()
        assert all("path" not in v and "_at" not in v for v in r.versions("other"))
    ids += build_repo(repo, [("office", "new\n", T0 + 3, 0)])
    with config_repo.RepoReader(str(tmp_path), former={"office": ("sw1",)}) as r:
        found = r.versions("office")
        assert [v["oid"] for v in found] == [ids[3], ids[2], ids[0]]
        assert r.current_text("office") == "new\n"
    # its own name among the earlier ones doesn't list a version twice
    with config_repo.RepoReader(str(tmp_path), former={"sw1": ("sw1", "office", "office")}) as r:
        assert [v["oid"] for v in r.versions("sw1")] == [ids[3], ids[2], ids[0]]
    # and back: the newest is sw1's again only after its next backup
    with config_repo.RepoReader(str(tmp_path), former={"sw1": ("office",)}) as r:
        assert [v["oid"] for v in r.versions("sw1")] == [ids[3], ids[2], ids[0]]
        assert r.current_text("sw1") == "new\n"


# --- a file, and every other way to add a device ------------------------------------

def _import(tmp_path, doc, monkeypatch):
    path = tmp_path / "settings.toml"
    path.write_text(store.to_toml(doc))
    return cli.main(["settings", "import", str(path)])


def test_an_import_cant_take_an_earlier_name_until_a_file_frees_it(engine, conn, tmp_path,
                                                                  clean_env, capsys):
    there(engine, OLD)
    rename(conn)
    device, = stored().doc["devices"]
    old_file = {k: v for k, v in device.items() if k != "was"}      # as exported before #747
    new = {"name": OLD, "address": "192.0.2.20", "snmp": "switches"}
    doc = {k: v for k, v in stored().doc.items() if k == "snmp_credentials"}
    assert _import(tmp_path, {**doc, "devices": [old_file, new]}, clean_env) != 0
    said = capsys.readouterr().err
    assert "The name sw1 belonged to office" in said and "free this one" in said
    assert stored().doc["devices"] == [device]
    assert _import(tmp_path, {**doc, "devices": [old_file]}, clean_env) == 0
    assert stored().doc["devices"] == [device]                      # it keeps them
    assert _import(tmp_path, {**doc, "devices": [
        {**old_file, "was": [NEW, OLD]}]}, clean_env) == 0
    assert stored().doc["devices"] == [device]                      # its own name isn't one
    assert _import(tmp_path, {**doc, "devices": [{**old_file, "was": []}, new]}, clean_env) == 0
    assert stored().doc["devices"] == [old_file, new]


def test_adding_a_device_by_an_earlier_name_never_reaches_the_engine(engine, conn, signed_in):  # noqa: F811
    there(engine, OLD)
    rename(conn)
    r = signed_in.post("/settings/devices/add", headers=SAME, data={
        "name": "SW1", "address": "192.0.2.20", "snmp": "switches"})
    assert r.status_code == 409 and "The name sw1 belonged to office" in r.text
    assert engine.posts() == [] and names() == [NEW]


# --- the form (#748's Edit) ----------------------------------------------------------

EDIT = "/settings/devices/edit"


@pytest.fixture()
def client(engine, signed_in, answers):  # noqa: F811
    change(lambda d: add_credential(d, V3), secret_of(V3))
    there(engine, OLD)
    run_poll(engine)
    return signed_in


def form(client, name=OLD):
    page = client.get("/settings/devices").text
    return next(f for f in forms(page, EDIT) if f.fields["device"] == name)


def edit(client, f=None, **changes):
    f = f or form(client)
    if "login" in changes:
        f.pick_login(changes["login"])
    return client.post(EDIT, data=f.filled(**changes), headers=SAME, follow_redirects=False)


def _login(client):
    r = client.post("/settings/logins", headers=SAME, follow_redirects=False,
                    data={"name": "backup", "user": "ro", "password": PASSWORD})
    assert r.status_code == 303


def test_the_form_renames_and_saves_the_rest_for_the_new_name(engine, client, conn):
    _login(client)
    r = edit(client, name="sw1.example.net", login="backup", model="ios", note="rack 2")
    assert r.status_code == 303 and "renamed=yes" in r.headers["location"], r.text
    device, = stored().doc["devices"]
    assert device == {"name": "sw1.example.net", "address": ADDRESS, "snmp": "switches",
                      "note": "rack 2", "was": [OLD]}
    assert stored().doc["device_logins"] == [
        {"device": "sw1.example.net", "login": "backup", "model": "ios"}]
    assert _sealed(conn)[0] == [["sw1.example.net", ADDRESS]]
    page = client.get(r.headers["location"]).text
    assert "The device has its new name, and keeps its graphs and history." in page
    assert "Earlier name: " in page and PASSWORD not in page
    who = conn.execute("SELECT who FROM settings_history WHERE new LIKE '%\"was\"%'").fetchone()
    assert who[0] == "operator"


def test_a_name_and_a_credential_take_two_saves(engine, client, answers):  # noqa: F811
    r = edit(client, name=NEW, snmp="core", note="rack 2")
    assert r.status_code == 409 and "in two saves" in r.text
    kept = next(f for f in forms(r.text, EDIT))
    assert (kept.fields["name"], kept.fields["snmp"], kept.fields["note"]) == (NEW, "core", "rack 2")
    assert engine.renames() == [] and answers.seen == [] and names() == [OLD]
    # one at a time, from the page that kept what was typed
    assert edit(client, kept, snmp="switches").status_code == 303
    answers.reason = f"{NEW} uses the SNMP credential core now."
    assert edit(client, form(client, NEW), snmp="core").status_code == 303
    assert answers.seen[0][0]["devices"] == [NEW]
    assert stored().doc["devices"][0]["snmp"] == "core"


@pytest.mark.parametrize("name,why", [("sw2", "sw2 has that name already"), ("a b", "must be a hostname"),
                                      ("", "The device&#39;s name")])
def test_a_refused_name_saves_nothing_and_stays_in_the_form(engine, client, name, why):
    there(engine, "sw2", "192.0.2.20")
    r = edit(client, name=name, note="rack 2")
    assert r.status_code in (400, 409) and why in r.text
    kept = next(f for f in forms(r.text, EDIT))
    assert kept.fields["note"] == "rack 2" and kept.fields["name"] == (name or OLD)
    assert "note" not in stored().doc["devices"][0] and engine.renames() == []


def test_an_engine_that_refuses_saves_nothing_of_the_form(engine, client):
    engine.on_rename = (500, "there's an existing RRD folder")
    r = edit(client, name=NEW, note="rack 2")
    assert r.status_code == 502 and "Nothing was saved. The monitoring engine refused it" in r.text
    assert stored().doc["devices"] == [{"name": OLD, "address": ADDRESS, "snmp": "switches"}]


def test_a_rename_without_an_answer_says_what_happens_next(engine, client, conn):
    engine.on_rename = "lost"
    r = edit(client, name=NEW, note="rack 2")
    assert r.status_code == 502 and "Rename under way" in r.text and "aren&#39;t saved" in r.text
    assert "note" not in stored().doc["devices"][0]
    # no credential change starts meanwhile, in either form
    with pytest.raises(snmp_rotation.Refused, match="still finding out"):
        snmp_rotation.ask_device(conn, environment(), "test", OLD, "core", "switches", ADDRESS)
    with pytest.raises(snmp_rotation.Refused, match="still finding out"):
        snmp_rotation.ask(conn, environment(), "test", "switches", {"community": "another"})
    engine.do(40, NEW)
    run_poll(engine)
    assert names() == [NEW]
    page = client.get("/settings/devices").text
    assert next(f for f in forms(page, EDIT)).fields["name"] == NEW


def test_a_busy_database_after_the_engine_renamed_it_leaves_it_to_the_poll(engine, client, clean_env):
    import sqlite3

    def busy(*a):
        raise sqlite3.OperationalError("database is locked")
    with clean_env.context() as m:
        m.setattr(device_rename, "save", busy)
        r = edit(client, name=NEW)
    assert r.status_code == 502 and "couldn&#39;t save that yet" in r.text
    run_poll(engine)
    assert names() == [NEW] and engine.posts() == []


def test_no_rename_while_the_engine_checks_another_credential(engine, client, conn, answers):  # noqa: F811
    answers.state = None        # the engine hasn't answered yet
    snmp_rotation.ask_device(conn, environment(), "test", OLD, "core", "switches", ADDRESS)
    r = edit(client, name=NEW)
    assert r.status_code == 409 and "still checking sw1" in r.text
    assert engine.renames() == [] and names() == [OLD]


def test_forms_from_before_a_rename_are_refused(engine, client, conn):
    _login(client)
    old = form(client)
    logins = next(f for f in forms(client.get("/settings/logins").text, "/settings/logins")
                  if f.fields.get("old") == "backup")
    rename(conn)
    before = stored()
    r = edit(client, old, note="late", login="backup", model="ios")
    assert r.status_code == 409 and "sw1 is called office now" in r.text
    r = client.post("/settings/logins", headers=SAME, follow_redirects=False,
                    data={**logins.fields, "device": OLD, f"model.{OLD}": "ios"})
    assert r.status_code >= 400
    for path, data in (("remove", {"name": OLD, "confirmed": "yes"}),
                       ("polling", {"name": OLD, "to": "paused"}),
                       ("login", {"device": OLD, "login": "backup", "model": "ios"}),
                       ("backup", {"name": OLD, "to": "paused"})):
        r = client.post(f"/settings/devices/{path}", data=data, headers=SAME, follow_redirects=False)
        assert r.status_code >= 400, path
    assert stored() == before and list(engine.devices) == [NEW]
