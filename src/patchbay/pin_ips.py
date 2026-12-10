"""`patchbay pin-ips`: pin LibreNMS's monitoring to IPAM's addresses (#304).

LibreNMS resolves each device's hostname for every ping and SNMP check unless
the device has an IP override (`overwrite_ip`). When the site's DNS server sits
behind the failure, every name stops resolving, and LibreNMS marks every device
down. This command compares, for each LibreNMS device, the address IPAM records
for its name with the address LibreNMS last resolved, its override, and what
DNS answers now, and plans what to pin.

patchbay never changes a network device, and this command doesn't either.
`--apply` sets one LibreNMS device setting, `overwrite_ip`, through LibreNMS's
API, the way `/ops/rediscover` asks LibreNMS to act. Only the CLI runs it: the
poller, the web UI, and the MCP server never import this module
(tests/test_read_only.py). It sends the change with a token of its own, which
it reads from the command's environment alone, never from the env file or the
database, and it never falls back to the read token patchbay polls with.
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urlsplit

import httpx

from . import limits, sources
from .collectors import phpipam

# the only setting that holds the write token: the command's environment
WRITE_TOKEN_VAR = "PATCHBAY_LIBRENMS_WRITE_TOKEN"
# the only LibreNMS field this command writes
FIELD = "overwrite_ip"
# all name lookups together: the command must work while DNS is down, which
# is when it is most useful
DNS_TIMEOUT_S = 3.0
DNS_WORKERS = 16

# actions: what --apply writes, and what --check fails on
SET, OK, DRIFT, CONFLICT, UNCONFIRMED, NO_IPAM = (
    "set", "ok", "drift", "conflict", "unconfirmed", "no IPAM record")
WRITES = (SET, DRIFT)


class Unavailable(Exception):
    """A source the command needs isn't set up or didn't answer."""


# --- addresses and names ------------------------------------------------------

def _ip(value: Any) -> str | None:
    """`value` as an address in its usual spelling, or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return str(ipaddress.ip_address(value.strip().strip("[]")))
    except ValueError:
        return None


def _name(value: Any) -> str:
    return value.strip().rstrip(".").lower() if isinstance(value, str) else ""


@dataclass
class AddressBook:
    """IPAM's addresses by hostname, case and a trailing dot ignored."""
    by_name: dict[str, set[str]] = field(default_factory=dict)

    def add(self, hostname: Any, ip: Any) -> None:
        name, addr = _name(hostname), _ip(ip)
        if name and addr:
            self.by_name.setdefault(name, set()).add(addr)

    def lookup(self, hostname: str) -> set[str]:
        """The addresses IPAM records for `hostname`. A full name matches
        itself, or failing that a bare short name in IPAM; a short name
        matches itself, or failing that every full name that starts with it.
        A full name never matches another domain's: sw1.a.example.net and
        sw1.b.example.net are different hosts."""
        name = _name(hostname)
        if not name:
            return set()
        if name in self.by_name:
            return set(self.by_name[name])
        short, dot, _ = name.partition(".")
        if dot:
            return set(self.by_name.get(short, ()))
        return {a for n, addrs in self.by_name.items()
                if n.partition(".")[0] == name for a in addrs}


def choose(candidates: set[str], confirming: set[str]) -> tuple[str | None, str]:
    """The one IPAM address for a name, and a note. With several (a host
    with a NIC on each of several networks), the one LibreNMS or DNS also
    gives; if none or more than one is, None: a conflict, never a guess."""
    if len(candidates) == 1:
        return next(iter(candidates)), ""
    if not candidates:
        return None, ""
    agreed = candidates & confirming
    listed = ", ".join(sorted(candidates, key=_sort_key))
    if len(agreed) == 1:
        return next(iter(agreed)), f"IPAM has {len(candidates)}: {listed}"
    return None, f"IPAM has {len(candidates)}, and nothing picks one: {listed}"


def _sort_key(ip: str) -> tuple[int, int]:
    a = ipaddress.ip_address(ip)
    return a.version, int(a)


# --- DNS ------------------------------------------------------------------------

def _lookup(name: str) -> frozenset[str]:
    try:
        infos = socket.getaddrinfo(name, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):     # gaierror is an OSError: no answer
        return frozenset()
    return frozenset(a for info in infos if (a := _ip(str(info[4][0]).split("%")[0])))


def resolve(names: Iterable[str], timeout: float = DNS_TIMEOUT_S,
            lookup: Callable[[str], frozenset[str]] | None = None
            ) -> dict[str, frozenset[str]]:
    """What the host's resolver answers for each name, /etc/hosts included,
    within `timeout` seconds for all of them. A name that fails or takes
    longer has no answer: an empty set, never an error. A resolver can't be
    interrupted, so a lookup still waiting is left to a daemon thread, which
    doesn't hold up the command's exit."""
    lookup = lookup or _lookup
    names = list(dict.fromkeys(n for n in names if n))
    found: dict[str, frozenset[str]] = {}
    lock = threading.Lock()
    todo = iter(names)

    def work() -> None:
        while True:
            with lock:
                n = next(todo, None)
            if n is None:
                return
            got = lookup(n)
            with lock:
                found[n] = got

    workers = [threading.Thread(target=work, daemon=True, name="pin-ips-dns")
               for _ in range(min(DNS_WORKERS, len(names)))]
    for t in workers:
        t.start()
    end = time.monotonic() + timeout
    for t in workers:
        t.join(max(0.0, end - time.monotonic()))
    with lock:
        return {n: found.get(n, frozenset()) for n in names}


# --- the plan ---------------------------------------------------------------------

@dataclass
class Row:
    hostname: str
    librenms_ip: str | None
    override: str | None
    ipam: str | None
    dns: frozenset[str]
    action: str
    note: str = ""
    device_id: int | None = None

    @property
    def pinned(self) -> bool:
        return self.override is not None

    @property
    def failing(self) -> bool:
        """What --check reports: drift, a conflict, or a device left unpinned."""
        return self.action in (SET, DRIFT, CONFLICT, UNCONFIRMED) or (
            self.action == NO_IPAM and not self.pinned)


def plan_row(device: Mapping[str, Any], book: AddressBook,
             dns: Mapping[str, frozenset[str]]) -> Row:
    hostname = str(device.get("hostname") or "")
    librenms_ip, override = _ip(device.get("ip")), _ip(device.get("overwrite_ip"))
    answers = dns.get(hostname, frozenset())

    raw_id = device.get("device_id")
    device_id = int(raw_id) if isinstance(raw_id, int) and not isinstance(raw_id, bool) \
        or isinstance(raw_id, str) and raw_id.isdigit() else None

    def row(action: str, ipam: str | None = None, note: str = "") -> Row:
        return Row(hostname, librenms_ip, override, ipam, answers, action, note, device_id)

    if _ip(hostname):
        return row(OK, note="monitored by address: nothing to pin")
    if device.get("overwrite_ip") and override is None:
        return row(CONFLICT, note="the override isn't an address")
    confirming = set(answers) | ({librenms_ip} if librenms_ip else set())
    ipam, note = choose(book.lookup(hostname), confirming)
    if ipam is None:
        return row(CONFLICT, note=note) if note else row(NO_IPAM)
    if override == ipam:
        return row(OK, ipam, note)
    if ipam in confirming:
        return row(DRIFT if override else SET, ipam, note)
    why = "LibreNMS and DNS give other addresses" if answers and librenms_ip else (
        "DNS gives another address" if answers else
        "LibreNMS gives another address, and DNS has no answer" if librenms_ip else "")
    if why:
        return row(CONFLICT, ipam, "; ".join(filter(None, (note, why))))
    return row(UNCONFIRMED, ipam, "; ".join(filter(None, (
        note, "neither DNS nor LibreNMS confirms IPAM"))))


def select(devices: list[dict], only: Iterable[str]) -> tuple[list[dict], list[str]]:
    """The devices that --device names, and what's wrong with each name that
    picks none or more than one. A name is the full hostname, or the short
    name of exactly one device."""
    names = [_name(d.get("hostname")) for d in devices]
    picked: set[str] = set()
    problems = []
    for raw in only:
        n = _name(raw)
        hits = [h for h in names if h == n] or [
            h for h in names if "." not in n and h.partition(".")[0] == n]
        hits = list(dict.fromkeys(hits))
        if not hits:
            problems.append(f"LibreNMS has no device called {raw}")
        elif len(hits) > 1:
            problems.append(f"{raw} could be {', '.join(sorted(hits))}: give the full name")
        else:
            picked.add(hits[0])
    return [d for d, h in zip(devices, names) if h in picked], problems


def plan(devices: list[dict], book: AddressBook,
         dns: Mapping[str, frozenset[str]]) -> list[Row]:
    rows = [plan_row(d, book, dns) for d in devices if _name(d.get("hostname"))]
    return sorted(rows, key=lambda r: _name(r.hostname))


def table(rows: list[Row]) -> str:
    head = ("DEVICE", "LIBRENMS IP", "OVERRIDE", "IPAM", "DNS", "ACTION", "NOTE")
    cells = [head] + [(r.hostname, r.librenms_ip or "-", r.override or "-", r.ipam or "-",
                       ", ".join(sorted(r.dns, key=_sort_key)) or "no answer",
                       r.action, r.note) for r in rows]
    widths = [max(len(c[i]) for c in cells) for i in range(len(head))]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(line, widths)).rstrip()
                     for line in cells)


def summary(rows: list[Row]) -> str:
    counts: dict[str, int] = {}
    for r in rows:
        counts[r.action] = counts.get(r.action, 0) + 1
    n = len(rows)
    return f"{n} {'device' if n == 1 else 'devices'}" + (
        ": " + ", ".join(f"{v} {k}" for k, v in sorted(counts.items())) if counts else "")


# --- the sources ------------------------------------------------------------------

def _check_librenms(settings: Any) -> None:
    if "librenms" in settings.unusable:
        raise Unavailable("patchbay can't read the saved credential for LibreNMS: "
                          "enter it again on Settings")
    if not (settings.librenms_url and settings.librenms_token):
        raise Unavailable("LibreNMS isn't set up")


def _check_ipam(settings: Any) -> None:
    if "phpipam" in settings.unusable:
        raise Unavailable("patchbay can't read the saved credential for phpIPAM: "
                          "enter it again on Settings")
    if not (settings.ipam_url and settings.ipam_app_id and settings.ipam_token):
        raise Unavailable("phpIPAM isn't set up: it is the source of truth for the addresses")


def _failed(name: str, e: Exception, settings: Any) -> Unavailable:
    if isinstance(e, httpx.HTTPStatusError):
        why = f"answered HTTP {e.response.status_code}"
    elif isinstance(e, httpx.HTTPError):
        why = f"didn't answer: {type(e).__name__}"
    else:
        why = sources.hide(str(e), settings, name)[:200]
    return Unavailable(f"{sources.SOURCES[name].title} {why}")


def librenms_devices(settings: Any) -> list[dict]:
    """LibreNMS's devices, read with the read token."""
    _check_librenms(settings)
    try:
        with limits.poll_client(settings, "librenms", timeout=30) as client:
            r = client.get(f"{settings.librenms_url.rstrip('/')}/api/v0/devices",
                           headers={"X-Auth-Token": settings.librenms_token})
            r.raise_for_status()
            body = r.json()
    except (httpx.HTTPError, ValueError, sources.BadCA) as e:
        raise _failed("librenms", e, settings) from None
    devices = body.get("devices") if isinstance(body, dict) else None
    if not isinstance(devices, list):
        raise Unavailable("LibreNMS answered without a devices list")
    return [d for d in devices if isinstance(d, dict)]


def address_book(settings: Any) -> AddressBook:
    """IPAM's address book, read live: --apply writes what IPAM says now, not
    what it said at the last poll, and a broken poller mustn't feed it."""
    _check_ipam(settings)
    book = AddressBook()
    try:
        with limits.poll_client(settings, "phpipam", timeout=15) as client:
            subnets = phpipam.get(client, settings, "subnets/")
            for _subnet, addresses in phpipam.fetch_addresses(client, settings, subnets):
                for a in addresses:
                    if isinstance(a, dict):
                        book.add(a.get("hostname"), a.get("ip"))
    except (httpx.HTTPError, ValueError, RuntimeError, sources.BadCA) as e:
        raise _failed("phpipam", e, settings) from None
    except (AttributeError, KeyError, TypeError):
        raise Unavailable("phpIPAM answered in a shape patchbay doesn't know") from None
    return book


# --- the one write ------------------------------------------------------------------

def write_token(environ: Mapping[str, str] | None = None) -> str | None:
    """The write token, from the command's own environment only."""
    value = ((os.environ if environ is None else environ).get(WRITE_TOKEN_VAR) or "").strip()
    return value or None


def _hide(text: str, settings: Any, token: str) -> str:
    text = sources.hide(text, settings, "librenms")
    return text.replace(token, "•••") if len(token) > 2 else text


def apply(rows: list[Row], settings: Any, token: str) -> list[tuple[Row, bool, str]]:
    """Set `overwrite_ip` on each device whose row writes. Nothing else is
    sent: no read, no other field, no other device."""
    _check_librenms(settings)
    if not token:
        raise Unavailable(f"--apply needs {WRITE_TOKEN_VAR}")
    if token == settings.librenms_token:
        raise Unavailable(f"{WRITE_TOKEN_VAR} is the token patchbay polls with: "
                          "keep that one read-only, and give this command its own")
    base = settings.librenms_url.rstrip("/")
    results = []
    try:
        with limits.page_client(settings, "librenms", timeout=30,
                                headers={"X-Auth-Token": token}) as client:
            for row in rows:
                if row.action not in WRITES or row.ipam is None:
                    continue
                # by id: LibreNMS reads an all-digit name as an id, another device's
                if row.device_id is None:
                    results.append((row, False, "LibreNMS gave no device_id"))
                    continue
                try:
                    r = client.patch(f"{base}/api/v0/devices/{row.device_id}",
                                     json={"field": FIELD, "data": row.ipam})
                except httpx.HTTPError as e:    # one device must not stop the rest
                    results.append((row, False, type(e).__name__))
                    continue
                try:
                    body = r.json()
                except ValueError:
                    body = {}
                ok = r.status_code == 200 and isinstance(body, dict) \
                    and body.get("status") == "ok"
                why = "" if ok else f"HTTP {r.status_code}: " + _hide(
                    str(body.get("message") if isinstance(body, dict) and body.get("message")
                        else r.text), settings, token)[:120]
                results.append((row, ok, why))
    except sources.BadCA as e:
        raise Unavailable(str(e)) from None
    return results


# --- compose extra_hosts ------------------------------------------------------------

SOURCE_ADDRESSES = ("librenms_url", "oxidized_url", "ipam_url", "unifi_url",
                    "opnsense_host", "pfsense_host", "vsphere_host")


def source_hosts(settings: Any) -> list[str]:
    """The hostnames of patchbay's configured sources, addresses left out."""
    out, have = [], vars(settings)
    for f in SOURCE_ADDRESSES:
        value = have.get(f)
        if not value:
            continue
        address = sources.split_login(value)[0]
        host = urlsplit(address if "//" in address else f"//{address}").hostname or ""
        if host and not _ip(host):
            out.append(host.rstrip(".").lower())
    return list(dict.fromkeys(out))


@dataclass
class Pin:
    name: str
    ip: str | None
    note: str = ""
    source: bool = False


def pins(settings: Any, devices: list[dict], book: AddressBook,
         dns: Mapping[str, frozenset[str]]) -> list[Pin]:
    """An address for each source's hostname, then each LibreNMS device's."""
    out: dict[str, Pin] = {}
    lib = {_name(d.get("hostname")): _ip(d.get("ip")) for d in devices}
    for name in source_hosts(settings):
        ip, note = choose(book.lookup(name), set(dns.get(name, ())))
        out[name] = Pin(name, ip, note or ("" if ip else "no IPAM record"), True)
    for d in sorted(devices, key=lambda d: _name(d.get("hostname"))):
        name = _name(d.get("hostname"))
        if not name or name in out or _ip(name):
            continue
        confirming = set(dns.get(str(d.get("hostname")), ())) | (
            {lib[name]} if lib.get(name) else set())
        ip, note = choose(book.lookup(name), confirming)
        out[name] = Pin(name, ip, note or ("" if ip else "no IPAM record"))
    return list(out.values())


def extra_hosts(found: list[Pin]) -> str:
    """Two blocks: the sources' names for patchbay's services, and the
    devices' names for LibreNMS and Oxidized. A device's name pinned in
    patchbay's services would answer pin-ips's own DNS lookup with IPAM's
    address, and confirm IPAM by itself."""
    def block(group: list[Pin]) -> list[str]:
        return ["extra_hosts:"] + [f'  {p.name}: "{p.ip}"' if p.ip
                                   else f"  # {p.name}: {p.note}" for p in group]

    out = ["# patchbay pin-ips --extra-hosts: addresses from IPAM.",
           "# For each patchbay service (patchbay, patchbay-poller): patchbay's sources.",
           *block([p for p in found if p.source])]
    devices = [p for p in found if not p.source]
    if devices:
        out += ["", "# For LibreNMS and Oxidized, never for patchbay's services: LibreNMS's",
                "# devices. In patchbay's, a device's name would confirm IPAM by itself.",
                *block(devices)]
    return "\n".join(out)


def _scalar(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    return text


def _uncomment(line: str) -> str:
    """`line` without a trailing comment, outside quotes."""
    quote_char = None
    for i, c in enumerate(line):
        if quote_char:
            if c == quote_char:
                quote_char = None
        elif c in "'\"":
            quote_char = c
        elif c == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i].rstrip()
    return line.rstrip()


def _entry(text: str) -> tuple[str, str] | None:
    """A list entry: HOST=IP or HOST:IP, with an IPv6 address in brackets or not."""
    text = _scalar(text)
    name, sep, ip = text.partition("=")
    if not sep:
        name, sep, ip = text.partition(":")
    return (name.strip(), ip.strip()) if sep else None


@dataclass
class Block:
    """One `extra_hosts:` block, and the service it is in (None if unknown)."""
    service: str | None
    entries: list[tuple[str, str]] = field(default_factory=list)


def _depth(line: str) -> int:
    return len(line) - len(line.lstrip())


def compose_blocks(text: str) -> tuple[list[str], list[Block], list[str]]:
    """The services of a compose file, each `extra_hosts:` block in it, and
    what couldn't be read. Not a YAML parser: it reads the block forms Compose
    documents (a list of HOST=IP or HOST:IP, or a map), written out in the
    file. An anchor, a merge, or the flow style is reported, not guessed."""
    services: list[str] = []
    blocks: list[Block] = []
    problems: list[str] = []
    lines = text.splitlines()
    in_services, service_depth, service = False, None, None
    i = 0
    while i < len(lines):
        line = _uncomment(lines[i])
        i += 1
        if not line.strip():
            continue
        depth = _depth(line)
        if depth == 0:
            in_services = bool(re.match(r"""^["']?services["']?\s*:\s*$""", line))
            service_depth = service = None
            continue
        if in_services:
            if service_depth is None:
                service_depth = depth
            if depth == service_depth:
                key = re.match(r"""^\s*["']?([^"':\s]+)["']?\s*:""", line)
                service = key[1] if key else None
                if service:
                    services.append(service)
                continue
        m = re.match(r"""^(\s*)["']?extra_hosts["']?\s*:\s*(.*)$""", line)
        if not m:
            continue
        indent, rest = len(m[1]), m[2].strip()
        if rest:
            problems.append(f"line {i}: extra_hosts written as {rest[:40]!r}, which "
                            "this check can't read: write it as a block")
            continue
        block = Block(service if in_services else None)
        while i < len(lines):
            raw = _uncomment(lines[i])
            if not raw.strip():
                i += 1
                continue
            item = raw.strip()
            # a list may sit at the key's own depth; a map's entries sit deeper
            if _depth(raw) < indent or (_depth(raw) == indent and not item.startswith("- ")):
                break
            i += 1
            if item.startswith("- "):
                got = _entry(item[2:])
            else:       # a map: HOST: IP. A hostname has no colon in it
                key, sep, value = item.partition(":")
                got = (_scalar(key), _scalar(value)) if sep else None
            if got is None or not got[0] or not _ip(got[1]):
                problems.append(f"line {i}: can't read {item[:60]!r}")
                continue
            block.entries.append((got[0].rstrip(".").lower(), _ip(got[1]) or ""))
        blocks.append(block)
    return services, blocks, problems


MISSING, MISPLACED, UNREADABLE = "missing", "misplaced", "unreadable"


@dataclass
class ComposeRow:
    service: str
    name: str
    file_ip: str | None
    ipam: str | None
    action: str
    note: str = ""

    @property
    def failing(self) -> bool:
        return self.action in (DRIFT, MISSING, CONFLICT, MISPLACED, UNREADABLE)


def compare_compose(text: str, found: list[Pin], book: AddressBook) -> list[ComposeRow]:
    """The file's entries against IPAM. Every entry IPAM has a record for must
    match it, more than once if it repeats. Each patchbay service (a service
    whose name starts with patchbay) must pin every source's hostname, and no
    LibreNMS device's: there it would confirm IPAM by itself. A file whose
    services this can't tell needs each source's name in some block."""
    services, blocks, problems = compose_blocks(text)
    rows = [ComposeRow("-", "-", None, None, UNREADABLE, p) for p in problems]
    expected = {p.name: p for p in found}
    patchbay = [s for s in dict.fromkeys(services) if s.lower().startswith("patchbay")]
    for b in blocks:
        where = b.service or "-"
        for name, ip in b.entries:
            p = expected.get(name)
            if p is None:
                cand, note = choose(book.lookup(name), {ip})
                p = Pin(name, cand, note or ("" if cand else "no IPAM record"))
            if b.service in patchbay and name in expected and not p.source:
                rows.append(ComposeRow(where, name, ip, p.ip, MISPLACED,
                                       "a LibreNMS device in a patchbay service: its "
                                       "lookup there would confirm IPAM by itself"))
            elif p.ip is None:
                ambiguous = p.note.startswith("IPAM has")
                rows.append(ComposeRow(where, name, ip, None,
                                       CONFLICT if ambiguous else NO_IPAM,
                                       p.note if ambiguous else ""))
            else:
                rows.append(ComposeRow(where, name, ip, p.ip,
                                       OK if ip == p.ip else DRIFT, p.note))
    sources_ = [p for p in found if p.source]
    groups = ({s: {n for b in blocks if b.service == s for n, _ in b.entries}
               for s in patchbay} if patchbay
              else {"-": {n for b in blocks for n, _ in b.entries}})
    for where, names in groups.items():
        for p in sources_:
            if p.name not in names:
                rows.append(ComposeRow(where, p.name, None, p.ip, MISSING, "; ".join(
                    filter(None, ("a source of patchbay's, not pinned here", p.note)))))
    if not blocks and not problems and not sources_:
        rows.append(ComposeRow("-", "-", None, None, MISSING,
                               "the file has no extra_hosts block"))
    return rows


def compose_table(rows: list[ComposeRow]) -> str:
    head = ("SERVICE", "COMPOSE NAME", "FILE", "IPAM", "ACTION", "NOTE")
    cells = [head] + [(r.service, r.name, r.file_ip or "-", r.ipam or "-", r.action, r.note)
                      for r in rows]
    widths = [max(len(c[i]) for c in cells) for i in range(len(head))]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(line, widths)).rstrip()
                     for line in cells)
