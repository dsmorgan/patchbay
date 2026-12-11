"""Keep LibreNMS's monitoring pinned to IPAM's addresses (#304, #307).

LibreNMS resolves each device's hostname for every ping and SNMP check unless
the device has an IP override (`overwrite_ip`). When the site's DNS server sits
behind the failure, every name stops resolving, and LibreNMS marks every device
down. This module compares, for each LibreNMS device, the address IPAM records
for its name with the address LibreNMS last resolved, its override, and what
DNS answers now, plans what to pin, and pins it.

Two callers, one plan: the poll's pin step (`poll_step`), which runs only
while the setting "Keep LibreNMS devices pinned to IPAM addresses" is on, and
`patchbay pin-ips`, which prints the plan and with `--apply` writes it once.

patchbay never changes a network device, and neither does this. It sets one
LibreNMS device setting, `overwrite_ip`, through LibreNMS's API, with the token
patchbay polls with, the way `/ops/rediscover` asks LibreNMS to act. Only those
two callers import this module: never a collector, a page, or the MCP server
(tests/test_read_only.py).
"""

from __future__ import annotations

import ipaddress
import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

import httpx

from . import db, dns_fallback, limits, sources
from .collectors import phpipam
from .dns_fallback import AddressBook

# the only LibreNMS field this module writes
FIELD = "overwrite_ip"
# all name lookups together: the pin must work while DNS is down, which is
# when it matters, and a poll must not wait on a resolver that hangs
DNS_TIMEOUT_S = 3.0
DNS_WORKERS = 16

# actions: what a write sends, and what can't be pinned
SET, OK, DRIFT, CONFLICT, UNCONFIRMED, NO_IPAM = (
    "set", "ok", "drift", "conflict", "unconfirmed", "no IPAM record")
WRITES = (SET, DRIFT)
# a write LibreNMS refused (401, 403), or that failed otherwise: the row's
# action when the poll step saves it
REFUSED, FAILED = "write refused", "write failed"


class Unavailable(Exception):
    """A source the pin needs isn't set up or didn't answer."""


# --- addresses and names ------------------------------------------------------

_ip = dns_fallback.ip_text
_name = dns_fallback.name_key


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
    return dns_fallback.lookup(name)


def resolve(names: Iterable[str], timeout: float | None = None,
            lookup: Callable[[str], frozenset[str]] | None = None
            ) -> dict[str, frozenset[str]]:
    """What the host's resolver answers for each name, /etc/hosts included,
    within `timeout` seconds for all of them. A name that fails or takes
    longer has no answer: an empty set, never an error. A resolver can't be
    interrupted, so a lookup still waiting is left to a daemon thread, which
    doesn't hold up the poll or the command's exit."""
    lookup = lookup or _lookup
    timeout = DNS_TIMEOUT_S if timeout is None else timeout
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
    def stuck(self) -> bool:
        """A device that can't be pinned: its sources disagree, nothing
        confirms IPAM, or IPAM has no record and nobody pinned it by hand.
        Each is left alone and listed on Drift while the setting is on."""
        return self.action in (CONFLICT, UNCONFIRMED) or (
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
    if answers and ipam not in answers:
        # DNS answers, and not with IPAM's address. LibreNMS agreeing isn't
        # enough: its last address can be an override echoed back
        why = ("DNS gives another address, though LibreNMS agrees with IPAM"
               if librenms_ip == ipam else
               "LibreNMS and DNS give other addresses" if librenms_ip else
               "DNS gives another address")
        return row(CONFLICT, ipam, "; ".join(filter(None, (note, why))))
    if ipam in confirming:
        return row(DRIFT if override else SET, ipam, note)
    if librenms_ip:
        return row(CONFLICT, ipam, "; ".join(filter(None, (
            note, "LibreNMS gives another address, and DNS has no answer"))))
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


# --- the sources, for the command ----------------------------------------------------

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
    """LibreNMS's devices, read live."""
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

REFUSING = (401, 403)


@dataclass
class Result:
    row: Row
    ok: bool
    why: str = ""
    refused: bool = False       # LibreNMS refused the token (401, 403)


def _refused(status: int) -> str:
    return (f"LibreNMS refused the write (HTTP {status}): its API token may not "
            "edit devices")


def apply(rows: list[Row], settings: Any) -> list[Result]:
    """Set `overwrite_ip` on each device whose row writes, with the token
    patchbay polls with. Nothing else is sent: no read, no other field, no
    other device. A device that LibreNMS answers with an error doesn't stop
    the rest. Once LibreNMS refuses the token (401 or 403), or doesn't
    answer at all, the rest aren't sent: it would refuse each of them too,
    or keep the poll waiting on each."""
    todo = [row for row in rows if row.action in WRITES and row.ipam is not None]
    if not todo:
        return []
    _check_librenms(settings)
    token = settings.librenms_token
    base = settings.librenms_url.rstrip("/")
    results: list[Result] = []
    refusal, halt = "", ""
    try:
        with limits.poll_client(settings, "librenms", timeout=30) as client:
            for row in todo:
                if refusal or halt:
                    results.append(Result(row, False, refusal or halt, bool(refusal)))
                    continue
                # by id: LibreNMS reads an all-digit name as an id, another device's
                if row.device_id is None:
                    results.append(Result(row, False, "LibreNMS gave no device_id"))
                    continue
                try:
                    r = client.patch(f"{base}/api/v0/devices/{row.device_id}",
                                     json={"field": FIELD, "data": row.ipam},
                                     headers={"X-Auth-Token": token})
                except httpx.HTTPError as e:
                    halt = f"LibreNMS didn't answer: {type(e).__name__}"
                    results.append(Result(row, False, halt))
                    continue
                if r.status_code in REFUSING:
                    refusal = _refused(r.status_code)
                    results.append(Result(row, False, refusal, True))
                    continue
                try:
                    body = r.json()
                except ValueError:
                    body = {}
                ok = r.status_code == 200 and isinstance(body, dict) \
                    and body.get("status") == "ok"
                why = "" if ok else f"LibreNMS answered HTTP {r.status_code}: " + \
                    sources.hide(str(body.get("message") if isinstance(body, dict)
                                     and body.get("message") else r.text),
                                 settings, "librenms")[:120]
                results.append(Result(row, ok, why))
    except sources.BadCA as e:
        raise Unavailable(str(e)) from None
    return results


# --- the poll's pin step ------------------------------------------------------------

def stored_devices(conn: sqlite3.Connection) -> list[dict]:
    """LibreNMS's device list as this poll's LibreNMS collection stored it:
    the pin step reads what the collector fetched, not LibreNMS again."""
    row = conn.execute(
        "SELECT payload FROM raw_payloads WHERE source = 'librenms' AND endpoint = 'devices' "
        "ORDER BY fetched_at DESC, rowid DESC LIMIT 1").fetchone()
    try:
        devices = json.loads(row[0]) if row else []
    except ValueError:
        devices = []
    return [d for d in devices if isinstance(d, dict)] if isinstance(devices, list) else []


def stuck_entry(row: Row, why: str = "", refused: bool = False) -> dict:
    """A device that can't be pinned, as the pin state keeps it for Drift."""
    reason = why or row.note or {
        CONFLICT: "the sources disagree",
        UNCONFIRMED: "neither DNS nor LibreNMS confirms IPAM",
        NO_IPAM: "IPAM has no record for the name",
    }.get(row.action, "")
    return {"hostname": row.hostname,
            "action": (REFUSED if refused else FAILED) if why else row.action,
            "reason": reason, "ipam": row.ipam, "librenms_ip": row.librenms_ip,
            "override": row.override}


@dataclass
class Step:
    """What one pin step did: the lines for the poll report, and the state
    that Drift and the attention item read (db.PIN_STATE_KEY)."""
    lines: list[str]
    state: dict


def poll_step(conn: sqlite3.Connection, settings: Any, since: float) -> Step:
    """Pin LibreNMS's devices to IPAM, from what this poll collected: the
    device list from LibreNMS's collection, and IPAM's address book from
    phpIPAM's, both stored at or after `since`, the poll's start. The caller
    runs it only while the setting is on, after both collections landed,
    with no transaction open: it waits on DNS and LibreNMS. Unavailable when
    either collection kept older data; nothing for a refused or failed
    write, each of which is in the state."""
    newest = conn.execute(
        "SELECT MAX(fetched_at) FROM raw_payloads "
        "WHERE source = 'librenms' AND endpoint = 'devices'").fetchone()[0]
    if newest is None or newest < since:
        raise Unavailable("skipped, because LibreNMS's device list isn't from this poll")
    book_at = conn.execute("SELECT MAX(last_seen) FROM ipam_addresses").fetchone()[0]
    if book_at is None or book_at < since:
        raise Unavailable("skipped, because phpIPAM's address book isn't from this poll: "
                          "it answered with no subnets, and patchbay kept the last one")
    devices = stored_devices(conn)
    book = dns_fallback.ipam_book(conn)
    dns = resolve(str(d.get("hostname") or "") for d in devices)
    rows = plan(devices, book, dns)
    results = apply(rows, settings)
    failed = {id(r.row): r for r in results if not r.ok}
    stuck = [stuck_entry(r) for r in rows if r.stuck]
    stuck += [stuck_entry(r, failed[id(r)].why, failed[id(r)].refused)
              for r in rows if id(r) in failed]
    stuck.sort(key=lambda e: _name(e["hostname"]))
    wrote = sum(r.ok for r in results)
    lines = [f"[ok]   pin: {len(rows)} LibreNMS devices, {wrote} pinned now, "
             f"{len(stuck)} left as they are (see Drift)"]
    refusals = sorted({r.why for r in results if not r.ok})
    lines += [f"[warn] pin: {why}" for why in refusals]
    return Step(lines, {"at": db.now(), "devices": len(rows), "stuck": stuck})
