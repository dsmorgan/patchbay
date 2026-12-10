"""`patchbay pin-ips` (#304): pin LibreNMS's monitoring to IPAM's addresses.

LibreNMS and phpIPAM answer through a recording `httpx.MockTransport`, and DNS
through a fake lookup, so every request the command sends is checked.
"""

from __future__ import annotations

import io
import json
import threading
import time

import httpx
import pytest

from patchbay import cli, pin_ips
from patchbay.pin_ips import (CONFLICT, DRIFT, NO_IPAM, OK, SET, UNCONFIRMED,
                              AddressBook, plan_row)

READ, WRITE = "read-token-1234", "write-token-5678"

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

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        host, path = request.url.host, request.url.path
        if host == "librenms.example.net":
            if request.method == "GET" and path == "/api/v0/devices":
                return httpx.Response(200, json={"status": "ok", "devices": DEVICES})
            if request.method == "PATCH" and path.startswith("/api/v0/devices/"):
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
    clean_env.setenv("LIBRENMS_TOKEN", READ)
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
    # the read token only, and never on screen
    assert {r.headers.get("X-Auth-Token") for r in fake.seen
            if r.url.host == "librenms.example.net"} == {READ}
    assert READ not in out + err


def test_check_fails_on_drift_conflict_or_an_unpinned_device(fake, capsys):
    code, out, _ = _run(capsys, "--check")
    assert code == 1
    assert fake.writes() == []


def test_check_passes_once_everything_is_pinned(fake, capsys, monkeypatch):
    code, _, _ = _run(capsys, "--check", "--device", "sw3.example.net",
                      "--device", "192.0.2.50")
    assert code == 0


def test_device_filter_takes_a_short_name(fake, capsys):
    code, out, _ = _run(capsys, "--device", "sw1")
    assert code == 0 and _actions(out) == {"sw1.example.net": SET}


def test_an_unknown_device_is_an_error_even_beside_a_known_one(fake, capsys, clean_env):
    clean_env.setenv(pin_ips.WRITE_TOKEN_VAR, WRITE)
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
    assert row.failing == (action != OK and not (action == NO_IPAM and row.pinned))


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

def test_apply_refuses_without_the_write_token_and_sends_nothing(fake, capsys):
    code, out, err = _run(capsys, "--apply")
    assert code == 2
    assert pin_ips.WRITE_TOKEN_VAR in err and "Nothing written" in err
    assert fake.seen == []


def test_apply_never_takes_the_write_token_from_the_env_file(fake, capsys, tmp_path,
                                                             clean_env):
    env = tmp_path / "site.env"
    env.write_text(f"{pin_ips.WRITE_TOKEN_VAR}={WRITE}\n")
    clean_env.setenv("PATCHBAY_ENV", str(env))
    code, _, err = _run(capsys, "--apply")
    assert code == 2 and "ignored" in err
    assert fake.writes() == []


def test_apply_refuses_the_read_token(fake, capsys, clean_env):
    clean_env.setenv(pin_ips.WRITE_TOKEN_VAR, READ)
    code, _, err = _run(capsys, "--apply")
    assert code == 2 and "read-only" in err
    assert fake.writes() == []


# every path pin-ips may request, and the one it may PATCH
READS = r"/api/v0/devices|/api/app/subnets/|/api/app/subnets/\d+/addresses/"


def test_apply_sends_exactly_the_planned_overrides(fake, capsys, clean_env):
    import re

    clean_env.setenv(pin_ips.WRITE_TOKEN_VAR, WRITE)
    code, out, err = _run(capsys, "--apply")
    assert code == 0
    sent = [(r.method, r.url.path, json.loads(r.content), r.headers["X-Auth-Token"])
            for r in fake.writes()]
    # by device_id, which LibreNMS can't mistake for another device
    assert sent == [
        ("PATCH", "/api/v0/devices/1", {"field": "overwrite_ip", "data": "192.0.2.11"}, WRITE),
        ("PATCH", "/api/v0/devices/2", {"field": "overwrite_ip", "data": "192.0.2.12"}, WRITE),
        ("PATCH", "/api/v0/devices/4", {"field": "overwrite_ip", "data": "192.0.2.14"}, WRITE),
    ]
    for r in fake.seen:
        assert r.method == "PATCH" or re.fullmatch(READS, r.url.path), r.url
    # the reads still go with the read token
    assert {r.headers["X-Auth-Token"] for r in fake.seen
            if r.method == "GET" and r.url.host == "librenms.example.net"} == {READ}
    assert "[ok]   sw4.example.net: overwrite_ip set to 192.0.2.14" in out
    assert "3 set, 0 failed, 3 left as they are" in err
    assert WRITE not in out + err


def test_apply_with_a_device_filter_writes_that_device_alone(fake, capsys, clean_env):
    clean_env.setenv(pin_ips.WRITE_TOKEN_VAR, WRITE)
    code, _, _ = _run(capsys, "--apply", "--device", "sw2")
    assert code == 0
    assert [r.url.path for r in fake.writes()] == ["/api/v0/devices/2"]


def test_apply_writes_nothing_without_a_device_id(fake, capsys, clean_env, monkeypatch):
    clean_env.setenv(pin_ips.WRITE_TOKEN_VAR, WRITE)
    monkeypatch.setitem(DEVICES[0], "device_id", None)
    code, out, _ = _run(capsys, "--apply", "--device", "sw1")
    assert code == 1
    assert "[fail] sw1.example.net: LibreNMS gave no device_id" in out
    assert fake.writes() == []


def test_a_refused_write_is_reported_without_the_token(fake, capsys, clean_env):
    clean_env.setenv(pin_ips.WRITE_TOKEN_VAR, WRITE)
    fake.patch_status = 403
    fake.patch_body = {"status": "error", "message": f"token {WRITE} may not write"}
    code, out, err = _run(capsys, "--apply", "--device", "sw1")
    assert code == 1
    assert "[fail] sw1.example.net: HTTP 403" in out
    assert WRITE not in out + err


# --- extra_hosts ------------------------------------------------------------------

def test_extra_hosts_prints_a_block_for_patchbay_and_one_for_librenms(fake, capsys):
    code, out, _ = _run(capsys, "--extra-hosts")
    assert code == 0
    assert fake.writes() == []
    lines = [line for line in out.splitlines() if not line.startswith("#")]
    assert lines == [
        "extra_hosts:",
        '  librenms.example.net: "192.0.2.5"',
        '  ipam.example.net: "192.0.2.6"',
        "",
        "extra_hosts:",
        '  ap1.example.net: "192.0.2.30"',
        "  # nas1.example.net: IPAM has 2, and nothing picks one: 192.0.2.20, 198.51.100.20",
        "  # printer.example.net: no IPAM record",
        '  sw1.example.net: "192.0.2.11"',
        '  sw2.example.net: "192.0.2.12"',
        '  sw3.example.net: "192.0.2.13"',
        '  sw4.example.net: "192.0.2.14"',
    ]


def test_extra_hosts_takes_no_device_filter(fake, capsys):
    with pytest.raises(SystemExit):
        cli.main(["pin-ips", "--extra-hosts", "--device", "sw1"])


COMPOSE = """\
services:
  patchbay:
    image: ghcr.io/dsmorgan/patchbay:latest
    extra_hosts:   # pinned
      librenms.example.net: "192.0.2.5"
      ipam.example.net: 192.0.2.6
  "patchbay-poller":
    extra_hosts:
    - "librenms.example.net=192.0.2.5"
    - ipam.example.net:192.0.2.6
    restart: unless-stopped
  librenms:
    extra_hosts:
      - "sw4.example.net:192.0.2.99"
      - "other.example.net=[2001:db8::1]"
volumes:
  data:
"""


def test_compose_blocks_read_list_and_map_forms_by_service():
    services, blocks, problems = pin_ips.compose_blocks(COMPOSE)
    assert problems == []
    assert services == ["patchbay", "patchbay-poller", "librenms"]
    assert [(b.service, b.entries) for b in blocks] == [
        ("patchbay", [("librenms.example.net", "192.0.2.5"), ("ipam.example.net", "192.0.2.6")]),
        ("patchbay-poller", [("librenms.example.net", "192.0.2.5"),
                             ("ipam.example.net", "192.0.2.6")]),
        ("librenms", [("sw4.example.net", "192.0.2.99"), ("other.example.net", "2001:db8::1")]),
    ]


def test_compose_blocks_report_what_they_cannot_read():
    _, blocks, problems = pin_ips.compose_blocks(
        "services:\n  a:\n    extra_hosts: [\"x=192.0.2.1\"]\n"
        "  b:\n    extra_hosts:\n      - *pins\n")
    assert [b.entries for b in blocks] == [[]]
    assert len(problems) == 2


def _compose_rows(out: str) -> list[list[str]]:
    return [line.split() for line in out[out.index("SERVICE"):].splitlines()]


def test_check_compose_reports_drift_and_entries_without_a_record(fake, capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(COMPOSE))
    code, out, _ = _run(capsys, "--check", "--compose", "-", "--device", "sw3")
    assert code == 1
    table = _compose_rows(out)
    assert ["librenms", "sw4.example.net", "192.0.2.99", "192.0.2.14", "drift"] in table
    assert ["librenms", "other.example.net", "2001:db8::1", "-", "no", "IPAM", "record"] in table
    assert ["patchbay-poller", "librenms.example.net", "192.0.2.5", "192.0.2.5", "ok"] in table
    assert not any("missing" in row for row in table)


def test_check_compose_passes_with_the_printed_blocks(fake, capsys, tmp_path):
    code, out, _ = _run(capsys, "--extra-hosts")
    ours, theirs = out.split("\n\n")
    indent = lambda text: "".join(f"    {line}\n" for line in text.splitlines())  # noqa: E731
    path = tmp_path / "compose.yml"
    path.write_text(f"services:\n  patchbay:\n{indent(ours)}  patchbay-poller:\n"
                    f"{indent(ours)}  librenms:\n{indent(theirs)}")
    code, out, _ = _run(capsys, "--check", "--compose", str(path), "--device", "sw3")
    assert code == 0, out


def test_check_compose_needs_the_sources_in_each_patchbay_service(fake, capsys, tmp_path):
    """Pinned in the web service is not pinned in the poller, which polls."""
    path = tmp_path / "compose.yml"
    path.write_text('services:\n  patchbay:\n    extra_hosts:\n'
                    '      librenms.example.net: "192.0.2.5"\n'
                    '      ipam.example.net: "192.0.2.6"\n'
                    '  patchbay-poller:\n    image: x\n')
    code, out, _ = _run(capsys, "--check", "--compose", str(path), "--device", "sw3")
    assert code == 1
    table = _compose_rows(out)
    assert ["patchbay-poller", "ipam.example.net", "-", "192.0.2.6", "missing"] in [
        row[:5] for row in table]
    assert not any(row[0] == "patchbay" and "missing" in row for row in table)


def test_check_compose_finds_a_wrong_entry_behind_a_right_one(fake, capsys, tmp_path):
    path = tmp_path / "compose.yml"
    path.write_text('services:\n  patchbay-poller:\n    extra_hosts:\n'
                    '      - "librenms.example.net=203.0.113.9"\n'
                    '      - "librenms.example.net=192.0.2.5"\n'
                    '      - "ipam.example.net=192.0.2.6"\n')
    code, out, _ = _run(capsys, "--check", "--compose", str(path), "--device", "sw3")
    assert code == 1
    assert ["patchbay-poller", "librenms.example.net", "203.0.113.9", "192.0.2.5",
            "drift"] in _compose_rows(out)


def test_check_compose_refuses_a_device_in_a_patchbay_service(fake, capsys, tmp_path):
    """There, the device's name answers pin-ips's own lookup with IPAM's
    address, so --apply would take IPAM as confirmed by itself."""
    path = tmp_path / "compose.yml"
    path.write_text('services:\n  patchbay-poller:\n    extra_hosts:\n'
                    '      librenms.example.net: "192.0.2.5"\n'
                    '      ipam.example.net: "192.0.2.6"\n'
                    '      sw1.example.net: "192.0.2.11"\n')
    code, out, _ = _run(capsys, "--check", "--compose", str(path), "--device", "sw3")
    assert code == 1
    assert ["patchbay-poller", "sw1.example.net", "192.0.2.11", "192.0.2.11",
            "misplaced"] in [row[:5] for row in _compose_rows(out)]


def test_compose_cannot_go_with_apply(fake, capsys):
    with pytest.raises(SystemExit):
        cli.main(["pin-ips", "--apply", "--compose", "x.yml"])


def test_an_all_digit_hostname_is_written_by_its_id():
    book = AddressBook()
    book.add("1234", "192.0.2.77")
    row = plan_row({"device_id": 9, "hostname": "1234", "ip": "192.0.2.77"}, book, {})
    assert row.action == SET and row.device_id == 9
