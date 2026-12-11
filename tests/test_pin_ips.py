"""Pin LibreNMS's monitoring to IPAM's addresses (#304, #307): the poll's pin
step, while its setting is on, and `patchbay pin-ips`.

LibreNMS and phpIPAM answer through a recording `httpx.MockTransport`, and DNS
through a fake lookup, so every request either sends is checked.
"""

from __future__ import annotations

import argparse
import json
import threading
import time

import httpx
import pytest

from patchbay import cli, pin_ips, poll
from patchbay import db as pdb
from patchbay import settings_store as store
from patchbay.config import environment, load_settings
from patchbay.pin_ips import (CONFLICT, DRIFT, NO_IPAM, OK, SET, UNCONFIRMED,
                              AddressBook, plan_row)

TOKEN = "librenms-token-1234"

# phpIPAM's address book: hostname -> addresses
IPAM = {
    "sw1.example.net": ["192.0.2.11"],
    "sw2": ["192.0.2.12"],                         # short in IPAM, full in LibreNMS
    "sw3.example.net": ["192.0.2.13"],
    "sw4.example.net": ["192.0.2.14"],
    "nas1.example.net": ["192.0.2.20", "198.51.100.20"],    # a NIC per network
    "ap1.example.net": ["192.0.2.30"],
    "librenms.example.net": ["192.0.2.5"],
    "ipam.example.net": ["192.0.2.6"],
}

# LibreNMS's devices
DEVICES = [
    # unpinned, DNS agrees with IPAM: set
    {"device_id": 1, "hostname": "sw1.example.net", "ip": "192.0.2.11", "overwrite_ip": None},
    # unpinned, IPAM has the short name, LibreNMS's last address agrees: set
    {"device_id": 2, "hostname": "sw2.example.net", "ip": "192.0.2.12", "overwrite_ip": None},
    # already pinned to IPAM's address: ok
    {"device_id": 3, "hostname": "sw3.example.net", "ip": "192.0.2.13",
     "overwrite_ip": "192.0.2.13"},
    # pinned to an old address; DNS agrees with IPAM's new one: drift
    {"device_id": 4, "hostname": "sw4.example.net", "ip": "192.0.2.99",
     "overwrite_ip": "192.0.2.99"},
    # two in IPAM, LibreNMS and DNS name neither: conflict
    {"device_id": 5, "hostname": "nas1.example.net", "ip": "203.0.113.20",
     "overwrite_ip": None},
    # DNS and LibreNMS both give another address: conflict
    {"device_id": 6, "hostname": "ap1.example.net", "ip": "203.0.113.30",
     "overwrite_ip": None},
    # not in IPAM
    {"device_id": 7, "hostname": "printer.example.net", "ip": "192.0.2.40",
     "overwrite_ip": None},
    # added by address
    {"device_id": 8, "hostname": "192.0.2.50", "ip": "192.0.2.50", "overwrite_ip": None},
]

DNS = {
    "sw1.example.net": {"192.0.2.11"},
    "sw4.example.net": {"192.0.2.14"},
    "ap1.example.net": {"203.0.113.30"},
    "librenms.example.net": {"192.0.2.5"},
}


class Fake:
    """LibreNMS and phpIPAM, recording every request."""

    def __init__(self, patch_status: int = 200, patch_body: dict | None = None) -> None:
        self.seen: list[httpx.Request] = []
        self.patch_status = patch_status
        self.patch_body = patch_body or {"status": "ok", "message": "updated"}
        self.patch_hangs = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        host, path = request.url.host, request.url.path
        if host == "librenms.example.net":
            if request.method == "GET" and path == "/api/v0/devices":
                return httpx.Response(200, json={"status": "ok", "devices": DEVICES})
            if request.method == "PATCH" and path.startswith("/api/v0/devices/"):
                if self.patch_hangs:
                    raise httpx.ReadTimeout("no answer", request=request)
                return httpx.Response(self.patch_status, json=self.patch_body)
        if host == "ipam.example.net":
            if path == "/api/app/subnets/":
                return httpx.Response(200, json={"success": True, "data": [
                    {"id": "1", "subnet": "192.0.2.0", "mask": "24"},
                    {"id": "2", "subnet": "198.51.100.0", "mask": "24"},
                    {"id": "9", "subnet": "", "isFolder": "1"}]})
            if path.startswith("/api/app/subnets/") and path.endswith("/addresses/"):
                net = {"1": "192.0.2.", "2": "198.51.100."}[path.split("/")[4]]
                return httpx.Response(200, json={"success": True, "data": [
                    {"ip": ip, "hostname": name} for name, ips in IPAM.items()
                    for ip in ips if ip.startswith(net)]})
        return httpx.Response(404, json={})

    def writes(self) -> list[httpx.Request]:
        return [r for r in self.seen if r.method != "GET"]


@pytest.fixture()
def fake(clean_env, monkeypatch):
    f = Fake()
    real = httpx.Client

    class Recording(real):
        def __init__(self, *a, **k):
            k["transport"] = httpx.MockTransport(f)
            super().__init__(*a, **k)

    monkeypatch.setattr(httpx, "Client", Recording)
    monkeypatch.setattr(pin_ips, "_lookup", lambda name: frozenset(DNS.get(name, ())))
    clean_env.setenv("LIBRENMS_URL", "https://librenms.example.net")
    clean_env.setenv("LIBRENMS_TOKEN", TOKEN)
    clean_env.setenv("IPAM_URL", "https://ipam.example.net/api")
    clean_env.setenv("IPAM_APP_ID", "app")
    clean_env.setenv("IPAM_TOKEN", "ipam-token")
    return f


def _run(capsys, *argv: str) -> tuple[int, str, str]:
    code = cli.main(["pin-ips", *argv])
    out, err = capsys.readouterr()
    return code, out, err


def _actions(out: str) -> dict[str, str]:
    actions = {}
    for line in out.splitlines()[1:]:
        if not line.strip():
            break
        name = line.split()[0]
        for a in (NO_IPAM, UNCONFIRMED, CONFLICT, DRIFT, SET, OK):
            if f"  {a}" in line:
                actions[name] = a
                break
    return actions


# --- the plan ---------------------------------------------------------------------

EXPECTED = {"sw1.example.net": SET, "sw2.example.net": SET, "sw3.example.net": OK,
            "sw4.example.net": DRIFT, "nas1.example.net": CONFLICT,
            "ap1.example.net": CONFLICT, "printer.example.net": NO_IPAM,
            "192.0.2.50": OK}


def test_the_plan_shows_each_action_and_writes_nothing(fake, capsys):
    code, out, err = _run(capsys)
    assert code == 0
    assert _actions(out) == EXPECTED
    assert out.splitlines()[0].split() == [
        "DEVICE", "LIBRENMS", "IP", "OVERRIDE", "IPAM", "DNS", "ACTION", "NOTE"]
    assert "8 devices" in err
    assert fake.writes() == []
    # patchbay's LibreNMS token, never on screen
    assert {r.headers.get("X-Auth-Token") for r in fake.seen
            if r.url.host == "librenms.example.net"} == {TOKEN}
    assert TOKEN not in out + err


@pytest.mark.parametrize("flag", ["--check", "--extra-hosts", "--compose=x.yml"])
def test_the_flags_that_the_setting_replaced_are_gone(fake, capsys, flag):
    """#307: the setting and its Drift item replace them."""
    with pytest.raises(SystemExit):
        cli.main(["pin-ips", flag])
    assert fake.seen == []


def test_device_filter_takes_a_short_name(fake, capsys):
    code, out, _ = _run(capsys, "--device", "sw1")
    assert code == 0 and _actions(out) == {"sw1.example.net": SET}


def test_an_unknown_device_is_an_error_even_beside_a_known_one(fake, capsys):
    code, _, err = _run(capsys, "--apply", "--device", "sw1", "--device", "nope")
    assert code == 2 and "no device called nope" in err
    assert fake.writes() == []


def test_a_short_name_that_picks_several_devices_is_an_error():
    devices = [{"hostname": "sw1.a.example.net"}, {"hostname": "sw1.b.example.net"},
               {"hostname": "sw1"}]
    assert pin_ips.select(devices, ["sw1"]) == ([{"hostname": "sw1"}], [])
    picked, problems = pin_ips.select(devices[:2], ["sw1"])
    assert picked == [] and "give the full name" in problems[0]
    assert pin_ips.select(devices, ["SW1.B.example.net."])[0] == [devices[1]]


def _device(**kw):
    return {"hostname": "h1.example.net", "ip": None, "overwrite_ip": None, **kw}


@pytest.mark.parametrize("device, ipam, dns, action", [
    (_device(ip="192.0.2.1"), ["192.0.2.1"], {}, SET),          # LibreNMS confirms
    (_device(), ["192.0.2.1"], {"192.0.2.1"}, SET),             # DNS confirms
    (_device(), ["192.0.2.1"], {}, UNCONFIRMED),                # nothing confirms
    (_device(ip="192.0.2.9"), ["192.0.2.1"], {}, CONFLICT),     # LibreNMS disagrees
    (_device(overwrite_ip="192.0.2.1"), ["192.0.2.1"], {}, OK),
    (_device(overwrite_ip="192.0.2.9", ip="192.0.2.9"), ["192.0.2.1"],
     {"192.0.2.1"}, DRIFT),
    # pinned elsewhere and DNS is down: LibreNMS's address is the old pin
    (_device(overwrite_ip="192.0.2.9", ip="192.0.2.9"), ["192.0.2.1"], {}, CONFLICT),
    # DNS disagrees: LibreNMS agreeing isn't enough, it may echo an old pin
    (_device(ip="192.0.2.1"), ["192.0.2.1"], {"198.51.100.9"}, CONFLICT),
    # DNS gives several, IPAM's among them
    (_device(), ["192.0.2.1"], {"192.0.2.1", "2001:db8::1"}, SET),
    (_device(ip="192.0.2.1"), [], {"192.0.2.1"}, NO_IPAM),
    (_device(overwrite_ip="garbage"), ["192.0.2.1"], {}, CONFLICT),
    # several in IPAM: the one LibreNMS uses
    (_device(ip="198.51.100.1"), ["192.0.2.1", "198.51.100.1"], {}, SET),
    # several, and LibreNMS and DNS each pick a different one
    (_device(ip="198.51.100.1"), ["192.0.2.1", "198.51.100.1"], {"192.0.2.1"}, CONFLICT),
])
def test_plan_row(device, ipam, dns, action):
    book = AddressBook()
    for ip in ipam:
        book.add("h1.example.net", ip)
    row = plan_row(device, book, {"h1.example.net": frozenset(dns)})
    assert row.action == action, row
    assert row.stuck == (action in (CONFLICT, UNCONFIRMED)
                         or action == NO_IPAM and not row.pinned)


def test_a_conflict_with_several_addresses_never_picks_one():
    book = AddressBook()
    book.add("h1", "192.0.2.1")
    book.add("h1", "198.51.100.1")
    row = plan_row(_device(hostname="h1"), book, {})
    assert row.action == CONFLICT and row.ipam is None
    assert "192.0.2.1, 198.51.100.1" in row.note


def test_names_match_across_full_and_short_forms_but_not_domains():
    book = AddressBook()
    book.add("SW1.Example.NET.", "192.0.2.1")
    book.add("sw2", "192.0.2.2")
    book.add("sw3.a.example.net", "192.0.2.3")
    book.add("sw3.b.example.net", "192.0.2.4")
    assert book.lookup("sw1.example.net") == {"192.0.2.1"}
    assert book.lookup("sw1") == {"192.0.2.1"}
    assert book.lookup("sw2.example.net") == {"192.0.2.2"}
    assert book.lookup("sw3.a.example.net") == {"192.0.2.3"}
    assert book.lookup("sw3.c.example.net") == set()
    assert book.lookup("sw3") == {"192.0.2.3", "192.0.2.4"}     # ambiguous: a conflict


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


def test_a_dns_failure_is_no_answer(monkeypatch):
    import socket

    def fail(*a, **k):
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", fail)
    assert pin_ips.resolve(["sw1.example.net"]) == {"sw1.example.net": frozenset()}


def test_the_plan_runs_while_dns_is_down(fake, capsys, monkeypatch):
    monkeypatch.setattr(pin_ips, "_lookup", lambda name: frozenset())
    code, out, _ = _run(capsys)
    assert code == 0
    acts = _actions(out)
    assert acts["sw2.example.net"] == SET          # LibreNMS's last address confirms
    assert acts["sw4.example.net"] == CONFLICT     # only the old pin to go by
    assert "no answer" in out


# --- apply ------------------------------------------------------------------------

# every path pin-ips may request, and the one it may PATCH
READS = r"/api/v0/devices|/api/app/subnets/|/api/app/subnets/\d+/addresses/"

# what the plan above writes, by device_id, which LibreNMS can't mistake for
# another device
PLANNED = [
    ("PATCH", "/api/v0/devices/1", {"field": "overwrite_ip", "data": "192.0.2.11"}, TOKEN),
    ("PATCH", "/api/v0/devices/2", {"field": "overwrite_ip", "data": "192.0.2.12"}, TOKEN),
    ("PATCH", "/api/v0/devices/4", {"field": "overwrite_ip", "data": "192.0.2.14"}, TOKEN),
]


def _sent(fake) -> list[tuple]:
    return [(r.method, r.url.path, json.loads(r.content), r.headers["X-Auth-Token"])
            for r in fake.writes()]


def test_apply_sends_exactly_the_planned_overrides(fake, capsys):
    import re

    code, out, err = _run(capsys, "--apply")
    assert code == 0
    assert _sent(fake) == PLANNED
    for r in fake.seen:
        assert r.method == "PATCH" or re.fullmatch(READS, r.url.path), r.url
    assert "[ok]   sw4.example.net: overwrite_ip set to 192.0.2.14" in out
    assert "3 set, 0 failed, 3 left as they are" in err
    assert TOKEN not in out + err


def test_apply_needs_no_other_token(fake, capsys, clean_env):
    """#307: the write goes with the token patchbay polls with, and a
    PATCHBAY_LIBRENMS_WRITE_TOKEN left over from 0.33.0 changes nothing."""
    clean_env.setenv("PATCHBAY_LIBRENMS_WRITE_TOKEN", "left-over-5678")
    code, _, _ = _run(capsys, "--apply", "--device", "sw1")
    assert code == 0
    assert [t for *_, t in _sent(fake)] == [TOKEN]


def test_apply_with_a_device_filter_writes_that_device_alone(fake, capsys):
    code, _, _ = _run(capsys, "--apply", "--device", "sw2")
    assert code == 0
    assert [r.url.path for r in fake.writes()] == ["/api/v0/devices/2"]


def test_apply_writes_nothing_without_a_device_id(fake, capsys, monkeypatch):
    monkeypatch.setitem(DEVICES[0], "device_id", None)
    code, out, _ = _run(capsys, "--apply", "--device", "sw1")
    assert code == 1
    assert "[fail] sw1.example.net: LibreNMS gave no device_id" in out
    assert fake.writes() == []


def test_a_refused_write_stops_the_rest_and_says_why(fake, capsys):
    """A token that may not edit devices is refused for each of them: the
    first refusal is enough."""
    fake.patch_status = 403
    fake.patch_body = {"status": "error", "message": f"token {TOKEN} may not write"}
    code, out, err = _run(capsys, "--apply")
    assert code == 1
    assert len(fake.writes()) == 1
    assert out.count("its API token may not edit devices") == 3
    assert "[fail] sw4.example.net: LibreNMS refused the write (HTTP 403)" in out
    assert TOKEN not in out + err


def test_a_librenms_that_stops_answering_stops_the_rest(fake, capsys):
    """Each device would wait out its own timeout, holding up the poll."""
    fake.patch_hangs = True
    code, out, _ = _run(capsys, "--apply")
    assert code == 1
    assert len(fake.writes()) == 1
    assert out.count("LibreNMS didn't answer: ReadTimeout") == 3


def test_another_failure_is_reported_without_the_token(fake, capsys):
    fake.patch_status = 500
    fake.patch_body = {"status": "error", "message": f"token {TOKEN} broke"}
    code, out, err = _run(capsys, "--apply", "--device", "sw1")
    assert code == 1
    assert "[fail] sw1.example.net: LibreNMS answered HTTP 500" in out
    assert TOKEN not in out + err


# --- the poll's pin step (#307) ------------------------------------------------------

class _Stub:
    """A collection that lands what the real one would store: LibreNMS's
    device list, or IPAM's address book."""

    def __init__(self, name):
        self.name = name

    def configured(self, settings):
        return True

    def collect(self, settings, conn):
        if self.name == "librenms":
            pdb.save_raw(conn, source="librenms", endpoint="devices", payload=DEVICES)
        else:
            conn.execute("DELETE FROM ipam_addresses")
            for name, ips in IPAM.items():
                for ip in ips:
                    conn.execute("INSERT INTO ipam_addresses (ip, hostname, last_seen) "
                                 "VALUES (?, ?, ?)", (ip, name, pdb.now()))
        return "stub"


@pytest.fixture()
def pin_on(fake, clean_env):
    """The setting on, in a fresh database."""
    path = environment()["PATCHBAY_DB"]
    with pdb.connect(path) as c:
        pdb.init(c)
        store.change(c, environment(), "test", lambda d: {**d, "librenms_pin_ips": True})
    return path


def _poll(monkeypatch, *names, source=None) -> tuple[int, str]:
    stubs = {n: _Stub(n) for n in names or ("librenms", "phpipam")}
    monkeypatch.setattr(cli, "available", lambda s: stubs)
    lines: list[str] = []
    monkeypatch.setattr(poll, "print_line", lambda line, err: lines.append(line))
    rc = cli.cmd_poll(argparse.Namespace(source=[source] if source else None))
    return rc, "\n".join(lines)


def _drift(path):
    from patchbay.attention import attention_items, drift_report

    settings = load_settings()
    with pdb.connect(path) as c:
        return drift_report(c, settings), attention_items(c, settings)[0]


def test_with_the_setting_off_the_poll_never_writes(fake, clean_env, monkeypatch):
    rc, out = _poll(monkeypatch)
    assert rc == 0 and "pin:" not in out
    assert fake.writes() == [] and fake.seen == []
    report, items = _drift(environment()["PATCHBAY_DB"])
    assert report["pinning"] is False and report["unpinned"] == []
    assert not [i for i in items if i["rule"] == "librenms-pin"]


def test_with_it_on_the_poll_pins_only_the_confirmed_rows_that_differ(
        pin_on, fake, monkeypatch):
    rc, out = _poll(monkeypatch)
    assert rc == 0, out
    assert _sent(fake) == PLANNED
    # no extra API call: the step reads what the collections stored
    assert [r.method for r in fake.seen] == ["PATCH"] * 3
    assert "[ok]   pin: 8 LibreNMS devices, 3 pinned now, 3 left as they are" in out
    assert TOKEN not in out


def test_a_device_that_cant_be_pinned_is_a_drift_item_with_why(pin_on, fake, monkeypatch):
    _poll(monkeypatch)
    report, items = _drift(pin_on)
    assert report["pinning"] is True
    assert {(u["hostname"], u["action"]) for u in report["unpinned"]} == {
        ("ap1.example.net", CONFLICT), ("nas1.example.net", CONFLICT),
        ("printer.example.net", NO_IPAM)}
    why = {u["hostname"]: u["reason"] for u in report["unpinned"]}
    assert "nothing picks one" in why["nas1.example.net"]
    assert "LibreNMS and DNS give other addresses" in why["ap1.example.net"]
    [item] = [i for i in items if i["rule"] == "librenms-pin"]
    assert item["href"] == "/drift#unpinned" and item["category"] == "ipam"
    assert item["text"] == ("3 LibreNMS devices not pinned to IPAM "
                            "(2 conflict, 1 no IPAM record)")
    # nor is anything about them written
    assert {p for _, p, *_ in _sent(fake)} == {"/api/v0/devices/1", "/api/v0/devices/2",
                                              "/api/v0/devices/4"}


def test_a_refused_write_is_a_drift_item_and_the_poll_goes_on(pin_on, fake, monkeypatch):
    fake.patch_status = 403
    rc, out = _poll(monkeypatch)
    assert rc == 0, out     # the collections and the poll record still landed
    assert len(fake.writes()) == 1
    assert "[warn] pin: LibreNMS refused the write (HTTP 403)" in out
    report, items = _drift(pin_on)
    refused = {u["hostname"] for u in report["unpinned"] if u["action"] == pin_ips.REFUSED}
    assert refused == {"sw1.example.net", "sw2.example.net", "sw4.example.net"}
    [item] = [i for i in items if i["rule"] == "librenms-pin"]
    assert "3 write refused" in item["text"]
    with pdb.connect(pin_on) as c:
        assert json.loads(pdb.get_state(c, "last_poll"))["lines"]


def test_the_item_names_actions_never_what_librenms_said():
    """A refused write's reason quotes LibreNMS's answer: only /drift shows it,
    never an alert's text, which leaves patchbay for the receivers."""
    from patchbay.attention import _pin_item

    item = _pin_item({"unpinned": [{"hostname": "sw1.example.net",
                                    "action": pin_ips.REFUSED,
                                    "reason": "LibreNMS answered HTTP 500: secret detail"}]})
    assert item["text"] == ("1 LibreNMS device not pinned to IPAM "
                            "(sw1.example.net: write refused)")


def test_the_drift_page_and_the_mcp_tool_list_them(pin_on, fake, monkeypatch):
    import html

    from fastapi.testclient import TestClient

    import patchbay.web as web
    from patchbay import mcp_server

    _poll(monkeypatch)
    page = html.unescape(TestClient(web.app).get("/drift").text)
    assert "LibreNMS devices patchbay can't pin" in page
    assert "printer.example.net" in page and "nothing picks one" in page
    out = mcp_server.drift()
    assert out.pinning and out.counts.unpinned == 3
    assert {u.hostname for u in out.unpinned} == {
        "ap1.example.net", "nas1.example.net", "printer.example.net"}


def test_turning_it_off_leaves_the_overrides_and_clears_the_item(pin_on, fake, monkeypatch):
    _poll(monkeypatch)
    with pdb.connect(pin_on) as c:
        store.change(c, environment(), "test", lambda d: {**d, "librenms_pin_ips": False})
    sent = len(fake.writes())
    _poll(monkeypatch)
    assert len(fake.writes()) == sent       # nothing un-pinned, nothing written
    report, items = _drift(pin_on)
    assert report["unpinned"] == [] and not [i for i in items if i["rule"] == "librenms-pin"]
    with pdb.connect(pin_on) as c:
        assert pdb.pin_state(c) is None


def test_a_failed_write_is_not_called_refused(pin_on, fake, monkeypatch):
    fake.patch_status = 500
    _poll(monkeypatch)
    report, _ = _drift(pin_on)
    assert {u["action"] for u in report["unpinned"]} >= {pin_ips.FAILED}
    assert pin_ips.REFUSED not in {u["action"] for u in report["unpinned"]}


def test_a_second_poll_writes_nothing_once_librenms_has_the_overrides(
        pin_on, fake, monkeypatch):
    _poll(monkeypatch)
    assert len(fake.writes()) == 3
    pinned = {r.url.path.rsplit("/", 1)[1]: json.loads(r.content)["data"]
              for r in fake.writes()}
    for d in DEVICES:           # what LibreNMS reports once it has them
        if str(d["device_id"]) in pinned:
            monkeypatch.setitem(d, "overwrite_ip", pinned[str(d["device_id"])])
    _poll(monkeypatch)
    assert len(fake.writes()) == 3


def test_the_ops_poll_button_pins_too(pin_on, fake, monkeypatch):
    """The web app's Poll button runs the same cycle, pin step included."""
    from fastapi.testclient import TestClient

    import patchbay.web as web
    from patchbay import collectors

    stubs = {n: _Stub(n) for n in ("librenms", "phpipam")}
    monkeypatch.setattr(collectors, "available", lambda s: stubs)
    r = TestClient(web.app).post("/ops/poll")
    assert r.status_code == 200
    assert any(line.startswith("[ok]   pin: 8 LibreNMS devices, 3 pinned now")
               for line in r.json()["lines"]), r.json()
    assert _sent(fake) == PLANNED


def test_an_ipam_poll_that_kept_old_data_pins_nothing(pin_on, fake, monkeypatch):
    """phpIPAM answering with no subnets keeps the last address book and
    counts as a success: the step mustn't pin from that older book."""
    class Kept(_Stub):
        def collect(self, settings, conn):
            if self.name == "phpipam":
                return "phpipam returned no subnets; kept previous data"
            return super().collect(settings, conn)

    _poll(monkeypatch)                      # a first, full address book
    sent = len(fake.writes())
    monkeypatch.setattr(pdb, "now", lambda real=pdb.now: real() + 600)
    stubs = {n: Kept(n) for n in ("librenms", "phpipam")}
    monkeypatch.setattr(cli, "available", lambda s: stubs)
    lines: list[str] = []
    monkeypatch.setattr(poll, "print_line", lambda line, err: lines.append(line))
    cli.cmd_poll(argparse.Namespace(source=None))
    assert any("phpIPAM's address book isn't from this poll" in line for line in lines)
    assert len(fake.writes()) == sent


def test_the_step_waits_for_both_collections(pin_on, fake, monkeypatch):
    """Without this poll's LibreNMS or phpIPAM data, it would pin from an
    older list: it skips and says so."""
    rc, out = _poll(monkeypatch, source="librenms")
    assert "[warn] pin: skipped, because this poll has no new data from phpipam" in out
    assert fake.writes() == []


def test_it_needs_both_sources(pin_on, fake, monkeypatch):
    rc, out = _poll(monkeypatch, "librenms")
    assert "needs LibreNMS and phpIPAM as data sources" in out
    assert fake.writes() == []


def test_a_dns_outage_does_not_stall_the_poll(pin_on, fake, monkeypatch):
    """The confirming lookups share one 3-second deadline: a resolver that
    hangs leaves names unanswered, and LibreNMS's last address still
    confirms where it can."""
    import time

    hang = threading.Event()

    def lookup(name):
        hang.wait(30)
        return frozenset()

    monkeypatch.setattr(pin_ips, "_lookup", lookup)
    monkeypatch.setattr(pin_ips, "DNS_TIMEOUT_S", 0.3)
    start = time.monotonic()
    rc, out = _poll(monkeypatch)
    hang.set()
    assert time.monotonic() - start < 10, out
    # sw1 and sw2: LibreNMS's last address confirms; sw4 has only its old pin
    assert [p for _, p, *_ in _sent(fake)] == ["/api/v0/devices/1", "/api/v0/devices/2"]
    report, _ = _drift(pin_on)
    assert ("sw4.example.net", CONFLICT) in {(u["hostname"], u["action"])
                                             for u in report["unpinned"]}


def test_an_all_digit_hostname_is_written_by_its_id():
    book = AddressBook()
    book.add("1234", "192.0.2.77")
    row = plan_row({"device_id": 9, "hostname": "1234", "ip": "192.0.2.77"}, book, {})
    assert row.action == SET and row.device_id == 9
