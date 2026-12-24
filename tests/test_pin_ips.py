"""Pin LibreNMS's monitoring to DNS's addresses (#304, #307, #309): the poll's
pin step in each mode, the Ops panel with Sync and Don't pin, and `patchbay
pin-ips`.

LibreNMS and phpIPAM answer through a recording `httpx.MockTransport`, and DNS
through a fake lookup, so every request either sends is checked.
"""

from __future__ import annotations

import argparse
import copy
import html
import re
import json
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from patchbay import cli, pin_ips, pins, poll
from patchbay import db as pdb
from patchbay import settings_store as store
from patchbay.config import environment, load_settings
from patchbay.dns_fallback import AddressBook
from patchbay.pins import (BY_ADDRESS, DIFFERS, DNS_IPAM, DONT_PIN, NO_DNS, NOT_PINNED,
                           OPERATOR, PATCHBAY, PINNED, PINNED_NOW, REFUSED, Owned)

TOKEN = "librenms-token-1234"

# LibreNMS's devices, as it lists them before patchbay writes anything
DEVICES = [
    # no override, DNS answers: pinned in both modes
    {"device_id": 1, "hostname": "sw1.example.net", "ip": "192.0.2.11", "overwrite_ip": None},
    # an override equal to DNS that patchbay didn't write: adopted
    {"device_id": 2, "hostname": "sw2.example.net", "ip": "192.0.2.12",
     "overwrite_ip": "192.0.2.12"},
    # patchbay's pin, and DNS has moved on: once keeps it, follow follows
    {"device_id": 3, "hostname": "sw3.example.net", "ip": "192.0.2.13",
     "overwrite_ip": "192.0.2.13"},
    # an operator's override that differs from DNS: never changed by itself
    {"device_id": 4, "hostname": "sw4.example.net", "ip": "192.0.2.99",
     "overwrite_ip": "192.0.2.99"},
    # several DNS addresses, LibreNMS's current one among them: that one
    {"device_id": 5, "hostname": "nas1.example.net", "ip": "198.51.100.20",
     "overwrite_ip": None},
    # several, and LibreNMS's isn't among them: the lowest
    {"device_id": 6, "hostname": "nas2.example.net", "ip": "203.0.113.6",
     "overwrite_ip": None},
    # no DNS answer: nothing written
    {"device_id": 7, "hostname": "ap1.example.net", "ip": "192.0.2.31", "overwrite_ip": None},
    # added by address
    {"device_id": 8, "hostname": "192.0.2.50", "ip": "192.0.2.50", "overwrite_ip": None},
    # marked Don't pin
    {"device_id": 9, "hostname": "printer.example.net", "ip": "192.0.2.40",
     "overwrite_ip": None},
]

DNS = {
    "sw1.example.net": {"192.0.2.11"},
    "sw2.example.net": {"192.0.2.12"},
    "sw3.example.net": {"192.0.2.23"},
    "sw4.example.net": {"192.0.2.14"},
    "nas1.example.net": {"192.0.2.20", "198.51.100.20"},
    "nas2.example.net": {"198.51.100.30", "192.0.2.30"},
    "printer.example.net": {"192.0.2.40"},
    "librenms.example.net": {"192.0.2.5"},
}

# phpIPAM's address book, only shown beside DNS
IPAM = {
    "sw1.example.net": ["192.0.2.11"],
    "sw4.example.net": ["198.51.100.4"],           # DNS says otherwise: a Drift item
    "nas1.example.net": ["192.0.2.20"],
    "ap1.example.net": ["192.0.2.31"],
}

# what the first poll writes in once mode, by device_id
ONCE_WRITES = [
    ("PATCH", "/api/v0/devices/5", {"field": "overwrite_ip", "data": "198.51.100.20"}, TOKEN),
    ("PATCH", "/api/v0/devices/6", {"field": "overwrite_ip", "data": "192.0.2.30"}, TOKEN),
    ("PATCH", "/api/v0/devices/1", {"field": "overwrite_ip", "data": "192.0.2.11"}, TOKEN),
]
SW3_FOLLOWS = ("PATCH", "/api/v0/devices/3", {"field": "overwrite_ip", "data": "192.0.2.23"},
               TOKEN)


class Fake:
    """LibreNMS, recording every request and keeping what it was sent."""

    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []
        self.devices = copy.deepcopy(DEVICES)
        self.patch_status = 200
        self.patch_body: dict = {"status": "ok", "message": "updated"}
        self.patch_hangs = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        host, path = request.url.host, request.url.path
        if host == "librenms.example.net":
            if request.method == "GET" and path == "/api/v0/devices":
                return httpx.Response(200, json={"status": "ok", "devices": self.devices})
            if request.method == "PATCH" and path.startswith("/api/v0/devices/"):
                if self.patch_hangs:
                    raise httpx.ReadTimeout("no answer", request=request)
                if self.patch_status == 200:
                    sent = json.loads(request.content)
                    for d in self.devices:
                        if str(d["device_id"]) == path.rsplit("/", 1)[1]:
                            d[sent["field"]] = sent["data"]
                return httpx.Response(self.patch_status, json=self.patch_body)
        return httpx.Response(404, json={})

    def writes(self) -> list[httpx.Request]:
        return [r for r in self.seen if r.method != "GET"]

    def override(self, device_id: int) -> str | None:
        return next(d["overwrite_ip"] for d in self.devices if d["device_id"] == device_id)


@pytest.fixture()
def dns(monkeypatch):
    answers = {k: set(v) for k, v in DNS.items()}
    monkeypatch.setattr(pin_ips, "_lookup", lambda name: frozenset(answers.get(name, ())))
    return answers


@pytest.fixture()
def fake(clean_env, monkeypatch, dns):
    f = Fake()
    real = httpx.Client

    class Recording(real):
        def __init__(self, *a, **k):
            k["transport"] = httpx.MockTransport(f)
            super().__init__(*a, **k)

    monkeypatch.setattr(httpx, "Client", Recording)
    clean_env.setenv("LIBRENMS_URL", "https://librenms.example.net")
    clean_env.setenv("LIBRENMS_TOKEN", TOKEN)
    clean_env.setenv("IPAM_URL", "https://ipam.example.net/api")
    clean_env.setenv("IPAM_APP_ID", "app")
    clean_env.setenv("IPAM_TOKEN", "ipam-token")
    path = environment()["PATCHBAY_DB"]
    with pdb.connect(path) as c:
        pdb.init(c)
        pins.record(c, 3, "sw3.example.net", "192.0.2.13")      # patchbay wrote sw3's
        pins.set_dont_pin(c, 9, "printer.example.net", True)
    return f


def _mode(mode: str) -> None:
    with pdb.connect(environment()["PATCHBAY_DB"]) as c:
        store.change(c, environment(), "test", lambda d: {**d, "librenms_pin_ips": mode})


def _sent(fake) -> list[tuple]:
    return [(r.method, r.url.path, json.loads(r.content), r.headers["X-Auth-Token"])
            for r in fake.writes()]


def _db():
    return pdb.connect(environment()["PATCHBAY_DB"])


# --- the plan ---------------------------------------------------------------------

def _row(device, dns=(), *, ipam=None, owned=None, mode="once"):
    book = None
    if ipam is not None:
        book = AddressBook()
        for ip in ipam:
            book.add("h1.example.net", ip)
    device = {"device_id": 1, "hostname": "h1.example.net", "ip": None,
              "overwrite_ip": None, **device}
    return pin_ips.plan_row(device, {"h1.example.net": frozenset(dns)}, book,
                            {1: owned} if owned else {}, mode)


@pytest.mark.parametrize("device, dns, owned, mode, status, write, target, owner", [
    # no override: pinned in both modes, never while off
    ({}, ["192.0.2.1"], None, "once", NOT_PINNED, True, "192.0.2.1", None),
    ({}, ["192.0.2.1"], None, "follow", NOT_PINNED, True, "192.0.2.1", None),
    ({}, ["192.0.2.1"], None, "off", NOT_PINNED, False, "192.0.2.1", None),
    # no DNS answer: nothing, whatever LibreNMS or IPAM has
    ({"ip": "192.0.2.1"}, [], None, "once", NO_DNS, False, None, None),
    ({"overwrite_ip": "192.0.2.1"}, [], Owned("192.0.2.1", False), "follow", NO_DNS, False,
     None, PATCHBAY),
    # several: LibreNMS's current address, then the lowest
    ({"ip": "198.51.100.1"}, ["192.0.2.1", "198.51.100.1"], None, "once", NOT_PINNED, True,
     "198.51.100.1", None),
    ({"ip": "203.0.113.1"}, ["198.51.100.1", "192.0.2.1", "2001:db8::1"], None, "once",
     NOT_PINNED, True, "192.0.2.1", None),
    # an override is the current address, before LibreNMS's resolved one
    ({"ip": "198.51.100.1", "overwrite_ip": "192.0.2.1"}, ["192.0.2.1", "198.51.100.1"],
     None, "once", PINNED, False, "192.0.2.1", PATCHBAY),
    # patchbay's pin, DNS moved: once keeps it, follow follows
    ({"overwrite_ip": "192.0.2.9"}, ["192.0.2.1"], Owned("192.0.2.9", False), "once",
     DIFFERS, False, "192.0.2.1", PATCHBAY),
    ({"overwrite_ip": "192.0.2.9"}, ["192.0.2.1"], Owned("192.0.2.9", False), "follow",
     NOT_PINNED, True, "192.0.2.1", PATCHBAY),
    # an operator's override: never written by itself, in any mode
    ({"overwrite_ip": "192.0.2.9"}, ["192.0.2.1"], None, "follow", DIFFERS, False,
     "192.0.2.1", OPERATOR),
    # patchbay wrote another address than the one there now: the operator's
    ({"overwrite_ip": "192.0.2.9"}, ["192.0.2.1"], Owned("192.0.2.7", False), "follow",
     DIFFERS, False, "192.0.2.1", OPERATOR),
    ({"overwrite_ip": "garbage"}, ["192.0.2.1"], None, "follow", DIFFERS, False,
     "192.0.2.1", OPERATOR),
    # Don't pin: nothing, whatever else
    ({}, ["192.0.2.1"], Owned(None, True), "follow", DONT_PIN, False, "192.0.2.1", None),
])
def test_plan_row(device, dns, owned, mode, status, write, target, owner):
    row = _row(device, dns, owned=owned, mode=mode)
    assert (row.status, row.write, row.target, row.owner) == (status, write, target, owner), row


def test_an_override_equal_to_dns_is_adopted():
    row = _row({"overwrite_ip": "192.0.2.1"}, ["192.0.2.1"])
    assert row.owner == PATCHBAY and row.adopted and row.status == PINNED
    # one patchbay already owns isn't adopted again
    assert not _row({"overwrite_ip": "192.0.2.1"}, ["192.0.2.1"],
                    owned=Owned("192.0.2.1", False)).adopted


def test_ipam_never_changes_the_choice():
    with_ipam = _row({}, ["192.0.2.1"], ipam=["198.51.100.1"])
    assert with_ipam.target == "192.0.2.1" and with_ipam.write
    assert with_ipam.ipam == ["198.51.100.1"]
    assert _row({}, ["192.0.2.1"]).ipam is None             # phpIPAM not set up
    assert _row({}, [], ipam=["198.51.100.1"]).status == NO_DNS


def test_a_device_by_address_needs_no_pin():
    row = pin_ips.plan_row({"device_id": 8, "hostname": "192.0.2.50"}, {}, None, {}, "once")
    assert row.status == BY_ADDRESS and not row.write and not row.syncable


def test_sync_all_and_a_devices_own_sync():
    operator = _row({"overwrite_ip": "192.0.2.9"}, ["192.0.2.1"])
    assert not operator.syncable and operator.resyncable
    mine = _row({"overwrite_ip": "192.0.2.9"}, ["192.0.2.1"], owned=Owned("192.0.2.9", False))
    assert mine.syncable
    assert not _row({}, ["192.0.2.1"], owned=Owned(None, True)).resyncable
    assert not _row({}, []).resyncable
    assert not _row({"overwrite_ip": "192.0.2.1"}, ["192.0.2.1"]).resyncable


def test_drift_lists_only_what_to_fix():
    def problems(**d):
        return [p["problem"] for p in pins.to_fix(d)]

    assert problems(hostname="a", status=PINNED, dns=["192.0.2.1"]) == []
    assert problems(hostname="a", status=DIFFERS, dns=["192.0.2.1"]) == [DIFFERS]
    assert problems(hostname="a", status=NO_DNS) == [NO_DNS]
    # a refusal is one entry for every device (pins.refusal_entry), never one each
    assert problems(hostname="a", status=REFUSED, dns=["192.0.2.1"]) == []
    assert problems(hostname="a", status=pin_ips.FAILED, dns=["192.0.2.1"]) == [pin_ips.FAILED]
    assert problems(hostname="a", status=DONT_PIN, dont_pin=True, dns=["192.0.2.1"]) == []
    assert problems(hostname="a", status=PINNED, dns=["192.0.2.1"],
                    ipam=["198.51.100.1"]) == [DNS_IPAM]
    assert problems(hostname="a", status=PINNED, dns=["192.0.2.1"],
                    ipam=["192.0.2.1", "198.51.100.1"]) == []
    assert problems(hostname="a", status=NO_DNS, ipam=["198.51.100.1"]) == [NO_DNS]


def test_a_short_name_that_picks_several_devices_is_an_error():
    devices = [{"hostname": "sw1.a.example.net"}, {"hostname": "sw1.b.example.net"},
               {"hostname": "sw1"}]
    assert pin_ips.select(devices, ["sw1"]) == ([{"hostname": "sw1"}], [])
    picked, problems = pin_ips.select(devices[:2], ["sw1"])
    assert picked == [] and "give the full name" in problems[0]
    assert pin_ips.select(devices, ["SW1.B.example.net."])[0] == [devices[1]]


# --- DNS --------------------------------------------------------------------------

def test_a_hung_resolver_is_no_answer_and_does_not_hold_up_the_command():
    hang = threading.Event()

    def lookup(name):
        if name == "slow.example.net":
            hang.wait(30)
        return frozenset({"192.0.2.1"})

    start = time.monotonic()
    got = pin_ips.resolve(["slow.example.net", "fast.example.net"], timeout=0.3,
                          lookup=lookup)
    assert time.monotonic() - start < 2
    assert got == {"slow.example.net": frozenset(), "fast.example.net": frozenset({"192.0.2.1"})}
    hang.set()


def test_one_missed_lookup_is_tried_again_and_answers():
    calls = []

    def lookup(name):
        calls.append(name)
        return frozenset() if len(calls) == 1 else frozenset({"192.0.2.1"})

    got = pin_ips.resolve(["sw1.example.net"], timeout=1, lookup=lookup)
    assert got == {"sw1.example.net": frozenset({"192.0.2.1"})}
    assert calls == ["sw1.example.net"] * 2


def test_a_slow_first_lookup_does_not_cost_the_answer():
    hang = threading.Event()
    calls = []

    def lookup(name):
        calls.append(name)
        if len(calls) == 1:
            hang.wait(30)                       # a lost packet: past the limit
        return frozenset({"192.0.2.1"})

    got = pin_ips.resolve(["sw1.example.net"], timeout=0.3, lookup=lookup)
    hang.set()
    assert got == {"sw1.example.net": frozenset({"192.0.2.1"})}


def test_two_misses_are_no_answer_and_only_missed_names_are_retried():
    calls = []

    def lookup(name):
        calls.append(name)
        return frozenset({"192.0.2.1"}) if name == "ok.example.net" else frozenset()

    start = time.monotonic()
    got = pin_ips.resolve(["ok.example.net", "gone.example.net"], timeout=1, lookup=lookup)
    assert got == {"ok.example.net": frozenset({"192.0.2.1"}), "gone.example.net": frozenset()}
    assert sorted(calls) == ["gone.example.net"] * 2 + ["ok.example.net"]
    assert time.monotonic() - start < 2


def test_a_resolver_that_always_hangs_costs_two_timeouts_at_most():
    hang = threading.Event()
    start = time.monotonic()
    got = pin_ips.resolve(["sw1.example.net"], timeout=0.3,
                          lookup=lambda name: hang.wait(30) and frozenset())
    elapsed = time.monotonic() - start
    hang.set()
    assert got == {"sw1.example.net": frozenset()}
    assert elapsed < 1.5


def test_a_dns_failure_is_no_answer(monkeypatch):
    import socket

    def fail(*a, **k):
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", fail)
    monkeypatch.setattr(pin_ips, "_lookup", pin_ips.dns_fallback.lookup)
    assert pin_ips.resolve(["sw1.example.net"]) == {"sw1.example.net": frozenset()}


# --- the poll's pin step ------------------------------------------------------------

class _Stub:
    """A collection that lands what the real one would store: LibreNMS's
    device list as the fake has it now, or IPAM's address book."""

    def __init__(self, name, fake):
        self.name, self.fake = name, fake

    def configured(self, settings):
        return True

    def collect(self, settings, conn):
        if self.name == "librenms":
            pdb.save_raw(conn, source="librenms", endpoint="devices",
                         payload=copy.deepcopy(self.fake.devices))
        else:
            conn.execute("DELETE FROM ipam_addresses")
            for name, ips in IPAM.items():
                for ip in ips:
                    conn.execute("INSERT INTO ipam_addresses (ip, hostname, last_seen) "
                                 "VALUES (?, ?, ?)", (ip, name, pdb.now()))
        return "stub"


def _poll(monkeypatch, fake, *names, source=None) -> tuple[int, str]:
    stubs = {n: _Stub(n, fake) for n in names or ("librenms", "phpipam")}
    monkeypatch.setattr(cli, "available", lambda s: stubs)
    lines: list[str] = []
    monkeypatch.setattr(poll, "print_line", lambda line, err: lines.append(line))
    rc = cli.cmd_poll(argparse.Namespace(source=[source] if source else None))
    return rc, "\n".join(lines)


def _drift():
    from patchbay.attention import attention_items, drift_report

    settings = load_settings()
    with _db() as c:
        return drift_report(c, settings), attention_items(c, settings)[0]


def _state() -> dict:
    with _db() as c:
        return {d["hostname"]: d for d in pdb.pin_state(c)["devices"]}


def test_once_is_the_default_and_pins_each_unpinned_device(fake, monkeypatch):
    assert load_settings().librenms_pin_ips == "once"
    rc, out = _poll(monkeypatch, fake)
    assert rc == 0, out
    assert _sent(fake) == ONCE_WRITES
    # no extra API call: the step reads what the collection stored
    assert [r.method for r in fake.seen] == ["PATCH"] * 3
    assert "[ok]   pin: 9 LibreNMS devices, 3 pinned now, 4 to fix (see Ops > LibreNMS pins)" in out
    assert TOKEN not in out
    state = _state()
    assert {h: d["status"] for h, d in state.items()} == {
        "sw1.example.net": PINNED_NOW, "sw2.example.net": PINNED,
        "sw3.example.net": DIFFERS, "sw4.example.net": DIFFERS,
        "nas1.example.net": PINNED_NOW, "nas2.example.net": PINNED_NOW,
        "ap1.example.net": NO_DNS, "192.0.2.50": BY_ADDRESS,
        "printer.example.net": DONT_PIN}
    assert state["sw2.example.net"]["owner"] == PATCHBAY            # adopted
    assert state["sw4.example.net"]["owner"] == OPERATOR
    assert state["sw4.example.net"]["ipam"] == ["198.51.100.4"]
    with _db() as c:
        owned = pins.owned(c)
    assert {i: o.ip for i, o in owned.items() if o.ip} == {
        1: "192.0.2.11", 2: "192.0.2.12", 3: "192.0.2.13", 5: "198.51.100.20",
        6: "192.0.2.30"}


def test_once_never_changes_a_pin_by_itself(fake, monkeypatch, dns):
    _poll(monkeypatch, fake)
    dns["sw1.example.net"] = {"192.0.2.111"}            # sw1 moves
    _poll(monkeypatch, fake)
    assert _sent(fake) == ONCE_WRITES                   # nothing more
    assert _state()["sw1.example.net"]["status"] == DIFFERS


def test_follow_moves_patchbays_pins_with_dns(fake, monkeypatch, dns):
    _mode("follow")
    _poll(monkeypatch, fake)
    assert _sent(fake) == [ONCE_WRITES[0], ONCE_WRITES[1], ONCE_WRITES[2], SW3_FOLLOWS]
    dns["sw1.example.net"] = {"192.0.2.111"}
    _poll(monkeypatch, fake)
    assert _sent(fake)[-1][1:3] == ("/api/v0/devices/1",
                                    {"field": "overwrite_ip", "data": "192.0.2.111"})
    assert len(fake.writes()) == 5                      # sw4, the operator's, never
    assert fake.override(4) == "192.0.2.99"


def test_a_second_poll_writes_nothing_once_librenms_has_the_pins(fake, monkeypatch):
    _poll(monkeypatch, fake)
    _poll(monkeypatch, fake)
    assert len(fake.writes()) == 3
    assert _state()["sw1.example.net"]["status"] == PINNED


def test_an_override_the_operator_changes_becomes_theirs(fake, monkeypatch, dns):
    _mode("follow")
    _poll(monkeypatch, fake)
    fake.devices[0]["overwrite_ip"] = "198.51.100.11"   # someone, in LibreNMS
    dns["sw1.example.net"] = {"192.0.2.111"}
    _poll(monkeypatch, fake)
    assert fake.override(1) == "198.51.100.11"
    sw1 = _state()["sw1.example.net"]
    assert (sw1["owner"], sw1["status"]) == (OPERATOR, DIFFERS)


def test_off_never_writes(fake, monkeypatch):
    _mode("off")
    rc, out = _poll(monkeypatch, fake)
    assert rc == 0 and "pin:" not in out
    assert fake.seen == []
    report, items = _drift()
    assert report["pinning"] is False and report["unpinned"] == []
    assert not [i for i in items if i["rule"] == "librenms-pin"]


def test_turning_it_off_leaves_the_overrides_and_clears_the_items(fake, monkeypatch):
    _poll(monkeypatch, fake)
    _mode("off")
    _poll(monkeypatch, fake)
    assert len(fake.writes()) == 3                      # nothing un-pinned
    report, items = _drift()
    assert report["unpinned"] == [] and not [i for i in items if i["rule"] == "librenms-pin"]
    with _db() as c:
        assert pdb.pin_state(c) is None


def test_phpipam_is_optional(fake, monkeypatch, clean_env):
    for var in ("IPAM_URL", "IPAM_APP_ID", "IPAM_TOKEN"):
        clean_env.delenv(var)
    rc, out = _poll(monkeypatch, fake, "librenms")
    assert rc == 0, out
    assert _sent(fake) == ONCE_WRITES
    with _db() as c:
        state = pdb.pin_state(c)
    assert state["ipam"] is False
    assert all(d["ipam"] is None for d in state["devices"])


def test_an_ipam_poll_that_failed_never_blocks_the_pin(fake, monkeypatch):
    class Broken(_Stub):
        def collect(self, settings, conn):
            raise RuntimeError("phpipam is down")

    stubs = {"librenms": _Stub("librenms", fake), "phpipam": Broken("phpipam", fake)}
    monkeypatch.setattr(cli, "available", lambda s: stubs)
    monkeypatch.setattr(poll, "print_line", lambda line, err: None)
    cli.cmd_poll(argparse.Namespace(source=None))
    assert _sent(fake) == ONCE_WRITES


def test_without_librenms_the_step_says_nothing(clean_env, monkeypatch):
    lines: list[str] = []
    monkeypatch.setattr(cli, "available", lambda s: {})
    monkeypatch.setattr(poll, "print_line", lambda line, err: lines.append(line))
    cli.cmd_poll(argparse.Namespace(source=None))
    assert not [line for line in lines if "pin" in line]


def test_the_step_waits_for_librenms(fake, monkeypatch):
    """Without this poll's LibreNMS device list it would pin from an older one."""
    rc, out = _poll(monkeypatch, fake, source="phpipam")
    assert "[warn] pin" not in out and fake.writes() == []
    _, out = _poll(monkeypatch, fake, "librenms", "phpipam")
    assert len(fake.writes()) == 3
    stubs = {"librenms": _Stub("librenms", fake)}

    class Failing(_Stub):
        def collect(self, settings, conn):
            raise RuntimeError("down")

    stubs = {"librenms": Failing("librenms", fake)}
    monkeypatch.setattr(cli, "available", lambda s: stubs)
    lines: list[str] = []
    monkeypatch.setattr(poll, "print_line", lambda line, err: lines.append(line))
    cli.cmd_poll(argparse.Namespace(source=None))
    assert "[warn] pin: skipped, because this poll has no new data from librenms" in lines


def test_a_device_marked_dont_pin_meanwhile_is_not_written(fake, monkeypatch):
    """The switch is read again just before each write."""
    real = pins.dont_pin

    def marked_now(conn, device_id):
        if device_id == 1:
            pins.set_dont_pin(conn, 1, "sw1.example.net", True)
            conn.commit()
        return real(conn, device_id)

    monkeypatch.setattr(pins, "dont_pin", marked_now)
    _poll(monkeypatch, fake)
    assert "/api/v0/devices/1" not in [p for _, p, *_ in _sent(fake)]
    assert _state()["sw1.example.net"]["status"] == DONT_PIN


def test_a_dns_outage_does_not_stall_the_poll(fake, monkeypatch):
    hang = threading.Event()

    def lookup(name):
        hang.wait(30)
        return frozenset()

    monkeypatch.setattr(pin_ips, "_lookup", lookup)
    monkeypatch.setattr(pin_ips, "DNS_TIMEOUT_S", 0.3)
    start = time.monotonic()
    rc, out = _poll(monkeypatch, fake)
    hang.set()
    assert time.monotonic() - start < 10, out
    assert fake.writes() == []                          # no answer, no write
    assert _state()["sw1.example.net"]["status"] == NO_DNS


def test_an_all_digit_hostname_is_written_by_its_id():
    row = pin_ips.plan_row({"device_id": 9, "hostname": "1234", "ip": "192.0.2.77"},
                           {"1234": frozenset({"192.0.2.77"})}, None, {}, "once")
    assert row.write and row.device_id == 9


# --- Drift and the MCP tool -----------------------------------------------------------

def test_drift_lists_the_pins_to_fix(fake, monkeypatch):
    _poll(monkeypatch, fake)
    report, items = _drift()
    assert report["pinning"] is True
    assert {(u["hostname"], u["problem"]) for u in report["unpinned"]} == {
        ("sw3.example.net", DIFFERS), ("sw4.example.net", DIFFERS),
        ("sw4.example.net", DNS_IPAM), ("ap1.example.net", NO_DNS)}
    [item] = [i for i in items if i["rule"] == "librenms-pin"]
    assert item["href"] == "/drift#unpinned"
    assert item["text"] == ("4 LibreNMS pins to fix (1 DNS and IPAM disagree, "
                            "2 differs from DNS, 1 no DNS answer)")


def test_the_item_names_problems_never_what_librenms_said():
    from patchbay.attention import _pin_item

    item = _pin_item({"unpinned": [{"hostname": "sw1.example.net", "problem": pin_ips.FAILED,
                                    "reason": "LibreNMS answered HTTP 500: secret detail"}]})
    assert item["text"] == "1 LibreNMS pin to fix (sw1.example.net: write failed)"


def test_the_drift_page_and_the_mcp_tool_list_them(fake, monkeypatch):
    from patchbay import mcp_server
    import patchbay.web as web

    _poll(monkeypatch, fake)
    page = html.unescape(TestClient(web.app).get("/drift").text)
    assert "LibreNMS pins to fix" in page
    # the intro is one or two short sentences that point at Ops (#578)
    intro = re.search(r'<h2 id="unpinned">.*?</h2>\s*<p class="muted"[^>]*>(.*?)</p>',
                      page, re.S).group(1)
    intro = re.sub(r"<[^>]+>", "", re.sub(r"\s+", " ", intro)).strip()
    assert "Sync" in intro and "Don't pin" in intro and "/ops?tab=pins" in page
    assert len(intro) < 200, intro
    assert "an override patchbay didn't set" in page and "ap1.example.net" in page
    out = mcp_server.drift()
    assert out.pinning and out.pin_mode == "once" and out.counts.unpinned == 4
    sw4 = [u for u in out.unpinned if u.hostname == "sw4.example.net"]
    assert {u.problem for u in sw4} == {DIFFERS, DNS_IPAM}
    assert sw4[0].owner == OPERATOR and sw4[0].dns == ["192.0.2.14"]
    assert sw4[0].ipam == ["198.51.100.4"] and sw4[0].override == "192.0.2.99"


# --- LibreNMS refusing the writes ------------------------------------------------------

def test_a_refused_write_stops_and_waits_a_day(fake, monkeypatch):
    fake.patch_status = 403
    fake.patch_body = {"status": "error", "message": f"token {TOKEN} may not write"}
    rc, out = _poll(monkeypatch, fake)
    assert rc == 0, out             # the collections and the poll record still landed
    assert len(fake.writes()) == 1  # the first refusal is enough
    assert "[warn] pin: LibreNMS refused the write (HTTP 403)" in out
    assert TOKEN not in out
    refused = {h for h, d in _state().items() if d["status"] == REFUSED}
    assert refused == {"sw1.example.net", "nas1.example.net", "nas2.example.net"}
    with _db() as c:
        assert pins.refusal(c)["status"] == 403

    # the next polls that day send nothing and warn about nothing
    rc, out = _poll(monkeypatch, fake)
    assert len(fake.writes()) == 1
    assert "[warn]" not in out and "next try in 24 hours" in out
    assert {h for h, d in _state().items() if d["status"] == REFUSED} == refused
    # Drift and Alerts: one entry and one item for the refusal, not one a device
    report, items = _drift()
    assert REFUSED not in {u["problem"] for u in report["unpinned"]}
    r = report["pin_refusal"]
    assert r["status"] == 403 and r["waiting"] == sorted(refused)
    assert "edit devices" in r["fix"] and "off" in r["fix"]
    [item] = [i for i in items if i["rule"] == "librenms-pin"]
    assert item["text"].startswith("LibreNMS refuses the pin writes (HTTP 403): "
                                   "3 devices waiting; ")

    # a day later it tries again, and a write LibreNMS takes clears it
    fake.patch_status, fake.patch_body = 200, {"status": "ok"}
    monkeypatch.setattr(pdb, "now", lambda real=pdb.now: real() + pins.RETRY_S + 60)
    _poll(monkeypatch, fake)
    assert len(fake.writes()) == 4
    with _db() as c:
        assert pins.refusal(c) is None
    report, items = _drift()
    assert report["pin_refusal"] is None
    assert "refuses" not in next(i for i in items if i["rule"] == "librenms-pin")["text"]


def test_one_drift_entry_and_one_alert_for_a_refusal(fake, monkeypatch, clean_env):
    """The issue's one status line: the page, the MCP tool, and the alert each
    say it once, and it clears with the mode off."""
    from patchbay import alerting, mcp_server
    import patchbay.web as web

    fake.patch_status = 403
    fake.patch_body = {"status": "error", "message": f"token {TOKEN} may not write"}
    _poll(monkeypatch, fake)
    page = html.unescape(TestClient(web.app).get("/drift").text)
    assert page.count("LibreNMS refuses patchbay's writes") == 1
    assert ">write refused<" not in page and "Sync all" in page
    assert TOKEN not in page
    out = mcp_server.drift()
    assert out.pin_refusal.status == 403 and len(out.pin_refusal.waiting) == 3
    assert REFUSED not in {u.problem for u in out.unpinned}
    with _db() as c:
        alerts = c.execute("SELECT key, text FROM alerts WHERE rule = 'librenms-pin' "
                           "AND state != 'cleared'").fetchall()
    assert len(alerts) == 1 and "refuses the pin writes" in alerts[0][1]
    assert TOKEN not in alerts[0][1]
    _mode("off")
    _poll(monkeypatch, fake)
    assert mcp_server.drift().pin_refusal is None
    with _db() as c:
        assert c.execute("SELECT COUNT(*) FROM alerts WHERE rule = 'librenms-pin' "
                         "AND state != 'cleared'").fetchone()[0] == 0


def test_a_failed_write_is_not_called_refused(fake, monkeypatch):
    fake.patch_status = 500
    _poll(monkeypatch, fake)
    statuses = {d["status"] for d in _state().values()}
    assert pin_ips.FAILED in statuses and REFUSED not in statuses
    with _db() as c:
        assert pins.refusal(c) is None


def test_a_librenms_that_stops_answering_stops_the_rest(fake, monkeypatch):
    fake.patch_hangs = True
    _poll(monkeypatch, fake)
    assert len(fake.writes()) == 1


# --- the Ops panel ---------------------------------------------------------------------

@pytest.fixture()
def web(fake):
    import patchbay.web as web
    return TestClient(web.app)


def _plan(web, device_id=None):
    return web.post("/ops/pins/plan", json={"device_id": device_id})


def _sync(web, changes, device_id=None):
    return web.post("/ops/pins/sync", json={"device_id": device_id, "changes": changes})


def test_ops_lists_every_device_with_its_status(fake, monkeypatch, web):
    _poll(monkeypatch, fake)
    page = html.unescape(web.get("/ops?tab=pins").text)
    assert "LibreNMS pins" in page and "Mode:" in page and ">once<" in page
    for host in ("sw1.example.net", "192.0.2.50", "printer.example.net", "ap1.example.net"):
        assert host in page
    for status in (PINNED_NOW, PINNED, DIFFERS, NO_DNS, DONT_PIN, BY_ADDRESS):
        assert f">{status}<" in page, status
    assert "Sync all (1)" in page                       # sw3, patchbay's
    assert 'data-pin-sync="4"' in page                  # sw4's own Sync
    import re
    assert re.search(r'data-dont-pin="9"\s+data-host="printer.example.net"\s+'
                     r'aria-label="[^"]*"\s+checked>', page)
    assert not re.search(r'data-dont-pin="1"[^>]*checked>', page)
    assert "<th>IPAM</th>" in page
    assert "refused" not in page.lower().replace("write refused", "")


def test_ops_shows_one_line_for_a_refusal(fake, monkeypatch, web):
    fake.patch_status = 403
    _poll(monkeypatch, fake)
    _poll(monkeypatch, fake)
    page = html.unescape(web.get("/ops?tab=pins").text)
    assert page.count("LibreNMS refused patchbay's writes") == 1
    assert "(HTTP 403)" in page and "tries once a day" in page


def test_ops_without_librenms_shows_no_panel(clean_env):
    import patchbay.web as web
    assert "LibreNMS pins" not in TestClient(web.app).get("/ops").text
    # no pins tab, and its address falls back to Status (#587)
    page = TestClient(web.app).get("/ops?tab=pins").text
    assert "LibreNMS pins" not in page and 'class="on" href="/ops">Status' in page
    # a pins anchor can't loop: the script redirects only to a tab with a link
    assert 'href="/ops?tab=pins"' not in page
    assert "document.querySelector(`#opstabs a[href=" in page and "if (link && tab !==" in page


def test_sync_all_shows_the_changes_then_writes_them(fake, monkeypatch, web):
    _poll(monkeypatch, fake)
    plan = _plan(web)
    assert plan.status_code == 200, plan.text
    assert plan.json()["changes"] == [
        {"device_id": 3, "hostname": "sw3.example.net", "from": "192.0.2.13",
         "to": "192.0.2.23", "owner": PATCHBAY}]
    assert len(fake.writes()) == 3                      # the plan writes nothing
    r = _sync(web, plan.json()["changes"])
    assert r.status_code == 200, r.text
    assert r.json()["lines"] == ["[ok]   sw3.example.net: overwrite_ip set to 192.0.2.23"]
    assert _sent(fake)[-1] == SW3_FOLLOWS
    assert fake.override(4) == "192.0.2.99"             # the operator's stays
    assert _state()["sw3.example.net"]["status"] == PINNED


def test_sync_writes_only_what_you_confirmed_and_still_holds(fake, monkeypatch, web, dns):
    _poll(monkeypatch, fake)
    changes = _plan(web).json()["changes"]
    dns["sw3.example.net"] = {"192.0.2.33"}             # DNS moved meanwhile
    r = _sync(web, changes)
    assert len(fake.writes()) == 3
    assert "changed since you confirmed" in r.json()["lines"][-1]
    # nor anything that wasn't confirmed
    r = _sync(web, [{"device_id": 4, "from": "192.0.2.99", "to": "192.0.2.14"}])
    assert len(fake.writes()) == 3


def test_a_devices_own_sync_replaces_an_operators_override(fake, monkeypatch, web):
    _poll(monkeypatch, fake)
    plan = _plan(web, 4).json()["changes"]
    assert plan == [{"device_id": 4, "hostname": "sw4.example.net", "from": "192.0.2.99",
                     "to": "192.0.2.14", "owner": OPERATOR}]
    assert _sync(web, plan, 4).status_code == 200
    assert fake.override(4) == "192.0.2.14"
    sw4 = _state()["sw4.example.net"]
    assert (sw4["owner"], sw4["status"]) == (PATCHBAY, PINNED)
    with _db() as c:
        assert pins.owned(c)[4].ip == "192.0.2.14"


def test_dont_pin_is_never_synced(fake, monkeypatch, web):
    _poll(monkeypatch, fake)
    assert _plan(web, 9).json()["changes"] == []
    r = _sync(web, [{"device_id": 9, "from": None, "to": "192.0.2.40"}], 9)
    assert r.json()["lines"][-1].startswith("[skip]") and len(fake.writes()) == 3


def test_the_dont_pin_switch(fake, monkeypatch, web):
    r = web.post("/ops/pins/dont-pin", json={"device_id": 1, "hostname": "sw1.example.net",
                                              "on": True})
    assert r.status_code == 200
    _poll(monkeypatch, fake)
    assert "/api/v0/devices/1" not in [p for _, p, *_ in _sent(fake)]
    assert _state()["sw1.example.net"]["status"] == DONT_PIN
    web.post("/ops/pins/dont-pin", json={"device_id": 1, "hostname": "sw1.example.net",
                                         "on": False})
    _poll(monkeypatch, fake)
    assert "/api/v0/devices/1" in [p for _, p, *_ in _sent(fake)]
    for bad in ({"device_id": "1", "hostname": "x", "on": True},
                {"device_id": 1, "hostname": "x", "on": "yes"}, [1]):
        assert web.post("/ops/pins/dont-pin", json=bad).status_code == 400
    assert fake.seen == [r for r in fake.seen if r.method == "PATCH"]   # it reads nothing


def test_sync_tries_at_once_while_a_refusal_waits(fake, monkeypatch, web):
    fake.patch_status = 403
    _poll(monkeypatch, fake)
    fake.patch_status = 200
    changes = _plan(web).json()["changes"]
    assert {c["device_id"] for c in changes} == {1, 3, 5, 6}
    r = _sync(web, changes)
    assert r.status_code == 200 and len(fake.writes()) == 5
    with _db() as c:
        assert pins.refusal(c) is None
    assert "LibreNMS refused patchbay's writes" not in web.get("/ops?tab=pins").text


@pytest.mark.parametrize("url", ["/ops/pins/plan", "/ops/pins/sync"])
def test_off_refuses_every_sync(fake, monkeypatch, web, url):
    _poll(monkeypatch, fake)
    _mode("off")
    sent = len(fake.seen)
    r = web.post(url, json={"device_id": None,
                            "changes": [{"device_id": 3, "from": "192.0.2.13",
                                         "to": "192.0.2.23"}]})
    assert r.status_code == 409 and "off" in r.json()["detail"]
    assert len(fake.seen) == sent
    assert "Sync all" not in web.get("/ops?tab=pins").text


def test_sync_waits_for_a_running_poll(fake, monkeypatch, web):
    _poll(monkeypatch, fake)
    with _db() as c:
        assert pdb.claim_poll_lease(c, pdb.lease_owner("poller")) == pdb.LEASE_CLAIMED
    r = _sync(web, _plan(web).json()["changes"])
    assert r.status_code == 409 and len(fake.writes()) == 3


def test_a_sync_without_librenms_is_refused(clean_env):
    import patchbay.web as web
    r = TestClient(web.app).post("/ops/pins/plan", json={"device_id": None})
    assert r.status_code == 404


@pytest.mark.parametrize("body", [[1], {"device_id": "3"}, {"changes": "all"},
                                  {"changes": [1]}])
def test_a_sync_request_ops_doesnt_send_is_refused(fake, web, body):
    assert web.post("/ops/pins/sync", json=body).status_code == 400
    assert fake.seen == []


def test_the_ops_poll_button_pins_too(fake, monkeypatch, web):
    from patchbay import collectors

    stubs = {n: _Stub(n, fake) for n in ("librenms", "phpipam")}
    monkeypatch.setattr(collectors, "available", lambda s: stubs)
    r = web.post("/ops/poll")
    assert r.status_code == 200
    assert any(line.startswith("[ok]   pin: 9 LibreNMS devices, 3 pinned now")
               for line in r.json()["lines"]), r.json()
    assert _sent(fake) == ONCE_WRITES


# --- pin-ips ----------------------------------------------------------------------------

def _run(capsys, *argv: str) -> tuple[int, str, str]:
    code = cli.main(["pin-ips", *argv])
    out, err = capsys.readouterr()
    return code, out, err


def test_the_plan_shows_each_device_and_writes_nothing(fake, capsys):
    code, out, err = _run(capsys)
    assert code == 0
    assert out.splitlines()[0].split() == [
        "DEVICE", "OVERRIDE", "OWNER", "DNS", "IPAM", "STATUS", "APPLY", "NOTE"]
    assert "9 devices" in err
    assert fake.writes() == []
    line = next(x for x in out.splitlines() if x.startswith("sw3.example.net"))
    assert "set 192.0.2.23" in line
    line = next(x for x in out.splitlines() if x.startswith("sw4.example.net"))
    assert "operator" in line and "set " not in line
    with _db() as c:
        assert 2 not in pins.owned(c)                   # the plan adopts nothing either
    assert {r.headers.get("X-Auth-Token") for r in fake.seen} == {TOKEN}
    assert TOKEN not in out + err


@pytest.mark.parametrize("flag", ["--check", "--extra-hosts", "--compose=x.yml"])
def test_the_flags_that_the_setting_replaced_are_gone(fake, capsys, flag):
    with pytest.raises(SystemExit):
        cli.main(["pin-ips", flag])
    assert fake.seen == []


def test_apply_writes_what_sync_all_would(fake, capsys):
    code, out, err = _run(capsys, "--apply")
    assert code == 0, out + err
    assert sorted(_sent(fake), key=lambda s: s[1]) == sorted(
        [*ONCE_WRITES, SW3_FOLLOWS], key=lambda s: s[1])
    assert "[ok]   sw3.example.net: overwrite_ip set to 192.0.2.23" in out
    assert "4 set, 0 failed, 5 left as they are" in err
    with _db() as c:
        owned = pins.owned(c)
    assert owned[2].ip == "192.0.2.12" and owned[3].ip == "192.0.2.23"


def test_apply_with_a_device_filter_never_takes_an_operators_override(fake, capsys):
    code, out, err = _run(capsys, "--apply", "--device", "sw4")
    assert code == 0 and fake.writes() == []
    code, _, _ = _run(capsys, "--apply", "--device", "sw1")
    assert [p for _, p, *_ in _sent(fake)] == ["/api/v0/devices/1"]


def test_apply_writes_nothing_while_off(fake, capsys):
    _mode("off")
    code, out, err = _run(capsys, "--apply")
    assert code == 2 and "is off" in err
    assert fake.writes() == []


def test_apply_stops_at_a_refusal_and_records_it(fake, capsys):
    fake.patch_status = 403
    fake.patch_body = {"status": "error", "message": f"token {TOKEN} may not write"}
    code, out, err = _run(capsys, "--apply")
    assert code == 1 and len(fake.writes()) == 1
    assert out.count("its API token may not edit devices") == 4
    assert TOKEN not in out + err
    with _db() as c:
        assert pins.refusal(c)["status"] == 403


def test_another_failure_is_reported_without_the_token(fake, capsys):
    fake.patch_status = 500
    fake.patch_body = {"status": "error", "message": f"token {TOKEN} broke"}
    code, out, err = _run(capsys, "--apply", "--device", "sw1")
    assert code == 1
    assert "[fail] sw1.example.net: LibreNMS answered HTTP 500" in out
    assert TOKEN not in out + err


def test_an_unknown_device_is_an_error_even_beside_a_known_one(fake, capsys):
    code, _, err = _run(capsys, "--apply", "--device", "sw1", "--device", "nope")
    assert code == 2 and "no device called nope" in err
    assert fake.writes() == []


def test_a_site_without_librenms_hears_nothing_about_pins(clean_env):
    """Pinning is on by default (#309): Drift, Alerts, and the MCP tool stay
    quiet about it until LibreNMS is set up."""
    from patchbay import mcp_server
    import patchbay.web as web

    with _db() as c:
        pdb.init(c)
    report, items = _drift()
    assert report["pinning"] is False
    assert not [i for i in items if i["rule"] == "librenms-pin"]
    assert "LibreNMS pins" not in TestClient(web.app).get("/drift").text
    assert mcp_server.drift().pinning is False


def test_a_device_marked_dont_pin_adopts_nothing():
    """Unmarked later, an override the operator set stays theirs."""
    row = _row({"overwrite_ip": "192.0.2.1"}, ["192.0.2.1"], owned=Owned(None, True),
               mode="follow")
    assert row.status == DONT_PIN and row.owner == OPERATOR and not row.adopted


@pytest.mark.parametrize("answer", ["127.0.0.1", "0.0.0.0", "169.254.1.1", "::1",
                                    "fe80::1", "224.0.0.1"])
def test_an_answer_that_cant_be_a_device_is_no_answer(answer):
    row = _row({}, [answer])
    assert row.status == NO_DNS and row.target is None and not row.write
    assert answer in row.note
    assert _row({}, [answer, "192.0.2.9"]).target == "192.0.2.9"


def test_ops_shows_dont_pin_as_the_database_has_it(fake, monkeypatch, web):
    """A poll running when the switch changed saved its list from before."""
    _poll(monkeypatch, fake)
    with _db() as c:
        pins.set_dont_pin(c, 2, "sw2.example.net", True)
        state = pdb.pin_state(c)
        for d in state["devices"]:
            if d["device_id"] == 2:
                d["dont_pin"], d["status"] = False, PINNED      # the poll's older list
        pdb.set_state(c, pdb.PIN_STATE_KEY, json.dumps(state))
    page = html.unescape(web.get("/ops?tab=pins").text)
    import re
    assert re.search(r'data-dont-pin="2"[^>]*checked>', page)


def test_apply_waits_for_a_running_poll(fake, capsys):
    with _db() as c:
        assert pdb.claim_poll_lease(c, pdb.lease_owner("poller")) == pdb.LEASE_CLAIMED
    code, _, err = _run(capsys, "--apply")
    assert code == 2 and "A poll is running" in err
    assert fake.writes() == []


def test_the_pins_tab_shows_how_many_pins_need_a_fix(fake, monkeypatch, web):
    """The tab's badge counts the pins to fix (#587), and the other tabs carry it too."""
    import re
    _poll(monkeypatch, fake)
    for path in ("/ops", "/ops?tab=pins", "/ops?tab=env"):
        tabs = web.get(path).text.split('id="opstabs"')[1].split("</nav>")[0]
        assert 'href="/ops?tab=pins"' in tabs
        m = re.search(r'class="tabn" id="pintabn" title="(\d+) to fix">(\d+)<', tabs)
        assert m and m.group(1) == m.group(2) and int(m.group(1)) >= 1, path
    # the other tabs hold none of the pins table
    assert "data-dont-pin" not in web.get("/ops").text


# --- a device added by address, with no DNS name (#694) -----------------------------

def _add_listed(*devices):
    with _db() as c:
        store.change_devices(c, environment(), "test", lambda d: {**d, "devices": [
            {"name": n, "address": a} for n, a in devices]})


def test_a_device_added_by_address_without_a_dns_name_needs_no_pin_fix(fake, monkeypatch, dns):
    fake.devices.append({"device_id": 10, "hostname": "core", "ip": "192.0.2.60",
                         "overwrite_ip": "192.0.2.60"})
    _add_listed(("core", "192.0.2.60"))
    _poll(monkeypatch, fake)
    _poll(monkeypatch, fake)
    assert _state()["core"]["status"] == BY_ADDRESS
    report, _ = _drift()
    assert "core" not in {u["hostname"] for u in report["unpinned"]}
    # a Sync reads the plan the same way, and writes nothing to it
    assert not [s for s in _sent(fake) if s[1].endswith("/10")]


def test_a_listed_name_that_stops_resolving_still_shows(fake, monkeypatch, dns):
    fake.devices.append({"device_id": 10, "hostname": "core.example.net", "ip": "192.0.2.60",
                         "overwrite_ip": "192.0.2.60"})
    _add_listed(("core.example.net", "192.0.2.60"))
    dns["core.example.net"] = {"192.0.2.60"}
    _poll(monkeypatch, fake)
    del dns["core.example.net"]
    _poll(monkeypatch, fake)
    _poll(monkeypatch, fake)
    assert _state()["core.example.net"]["status"] == NO_DNS
    report, _ = _drift()
    assert ("core.example.net", NO_DNS) in {(u["hostname"], u["problem"])
                                           for u in report["unpinned"]}


def test_a_name_that_dns_answered_but_patchbay_never_pinned_still_shows(fake, monkeypatch, dns):
    fake.devices.append({"device_id": 10, "hostname": "core.example.net", "ip": "192.0.2.60",
                         "overwrite_ip": "192.0.2.60"})
    _add_listed(("core.example.net", "192.0.2.60"))
    dns["core.example.net"] = {"192.0.2.61"}            # it differs from the address
    _poll(monkeypatch, fake)
    assert _state()["core.example.net"]["status"] == DIFFERS
    del dns["core.example.net"]
    _poll(monkeypatch, fake)
    _poll(monkeypatch, fake)
    assert _state()["core.example.net"]["status"] == NO_DNS
