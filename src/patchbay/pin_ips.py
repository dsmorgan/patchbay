"""Pin LibreNMS's monitoring to DNS's addresses (#304, #307, #309).

LibreNMS resolves each device's hostname for every ping and SNMP check unless
the device has an IP override (`overwrite_ip`). When the site's DNS server sits
behind the failure, every name stops resolving, and LibreNMS marks every device
down. This module looks up each LibreNMS device's name in DNS while DNS works,
plans which overrides to set to that address, and sets them.

The rules (pins.py has the words):

- DNS is the only source of an address. No answer: nothing is written, and
  an existing pin stays. Several: LibreNMS's current address if it is among
  them, else the lowest. IPAM's address is only shown beside it.
- An override that patchbay didn't write is the operator's: nothing
  automatic, and no Sync all, changes it. One that equals the DNS address is
  adopted as patchbay's. A device marked Don't pin is never written.
- `once`: a device without an override gets one; a pin is never changed by
  itself after that. `follow`: a pin that patchbay owns follows DNS. `off`:
  nothing is written, from anywhere.

Three callers, one plan: the poll's pin step (`poll_step`), the Ops Sync
requests (web.py), and `patchbay pin-ips`. Only they import this module:
never a collector, a page that only reads, or the MCP server
(tests/test_read_only.py).

patchbay never changes a network device, and neither does this. It sets one
LibreNMS device setting, `overwrite_ip`, through LibreNMS's API, with the token
patchbay polls with, the way `/ops/rediscover` asks LibreNMS to act.
"""

from __future__ import annotations

import ipaddress
import json
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any, Callable, Collection, Iterable, Mapping

import httpx

from . import db, dns_fallback, limits, pins, settings_store, sources
from .dns_fallback import AddressBook
from .words import counted
from .pins import (BY_ADDRESS, DIFFERS, DONT_PIN, FAILED, FOLLOW, NO_DNS, NOT_PINNED,
                   OPERATOR, PATCHBAY, PINNED, PINNED_NOW, REFUSED, Owned)

# the only LibreNMS field this module writes
FIELD = "overwrite_ip"
# all name lookups together: a poll must not wait on a resolver that hangs
DNS_TIMEOUT_S = 3.0
DNS_WORKERS = 16


class Unavailable(Exception):
    """A source the pin needs isn't set up or didn't answer."""


_ip = dns_fallback.ip_text
_name = dns_fallback.name_key
_sort_key = pins.sort_key


def usable(ip: str) -> bool:
    """Whether a DNS answer can be a device's address. A resolver that
    blocks a name answers 0.0.0.0, and a hosts file can give 127.0.0.1: a
    pin to either would have LibreNMS check itself, and the device would
    look up for good."""
    a = ipaddress.ip_address(ip)
    return not (a.is_loopback or a.is_unspecified or a.is_link_local or a.is_multicast)


def choose(answers: Iterable[str], current: str | None) -> str | None:
    """The address to pin from DNS's answers: LibreNMS's current one if it
    is among them, so a host with several doesn't flap, else the lowest.
    None when DNS has no answer."""
    answers = set(answers)
    if not answers:
        return None
    return current if current in answers else min(answers, key=_sort_key)


# --- DNS ------------------------------------------------------------------------

def _lookup(name: str) -> frozenset[str]:
    return dns_fallback.lookup(name)


def _resolve_once(names: list[str], timeout: float,
                  lookup: Callable[[str], frozenset[str]]) -> dict[str, frozenset[str]]:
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


def resolve(names: Iterable[str], timeout: float | None = None,
            lookup: Callable[[str], frozenset[str]] | None = None
            ) -> dict[str, frozenset[str]]:
    """What the host's resolver answers for each name, /etc/hosts included,
    within `timeout` seconds for all of them. A name with no answer gets one
    more try with its own `timeout`, since one lost UDP packet makes the
    system resolver wait about 5 seconds, past the limit (#467): the call
    takes 2 x `timeout` at most, and a name that fails both tries has no
    answer, an empty set, never an error. A resolver can't be interrupted, so
    a lookup still waiting is left to a daemon thread, which doesn't hold up
    the poll or the command's exit."""
    lookup = lookup or _lookup
    timeout = DNS_TIMEOUT_S if timeout is None else timeout
    names = list(dict.fromkeys(n for n in names if n))
    found = _resolve_once(names, timeout, lookup)
    missed = [n for n in names if not found[n]]
    if missed:
        found.update(_resolve_once(missed, timeout, lookup))
    return found


# --- the plan ---------------------------------------------------------------------

@dataclass
class Row:
    hostname: str
    device_id: int | None
    librenms_ip: str | None
    override: str | None        # LibreNMS's override: an address, or its text if not one
    dns: list[str]
    ipam: list[str] | None      # None: phpIPAM isn't set up
    target: str | None          # the DNS address to pin
    owner: str | None           # PATCHBAY, OPERATOR, or None: no override
    dont_pin: bool
    status: str
    write: bool                 # the poll's step writes it, in this mode
    note: str = ""
    adopted: bool = False       # an override equal to DNS, now patchbay's
    had_dns: bool = False       # DNS has answered for this name, now or before

    def state(self) -> dict:
        d = asdict(self)
        d.pop("write")
        d.pop("adopted")
        return d

    @property
    def syncable(self) -> bool:
        """Sync all, and pin-ips --apply, write it."""
        return pins.can_sync(self.state())

    @property
    def resyncable(self) -> bool:
        """The device's own Sync writes it, an operator's override included."""
        return pins.can_sync(self.state(), replace_operator=True)


def _device_id(raw: Any) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return int(raw) if isinstance(raw, str) and raw.isdigit() else None


def plan_row(device: Mapping[str, Any], dns: Mapping[str, frozenset[str]],
             book: AddressBook | None, owned: Mapping[int, Owned], mode: str,
             listed: Mapping[str, str] | None = None,
             had: Collection[str] = ()) -> Row:
    """`listed`: the address of each device on Settings, by name. `had`: the
    names that DNS has answered for before."""
    hostname = str(device.get("hostname") or "")
    device_id = _device_id(device.get("device_id"))
    librenms_ip = _ip(device.get("ip"))
    raw = device.get("overwrite_ip")
    override = _ip(raw) or (str(raw).strip() if isinstance(raw, str) and raw.strip() else None)
    answers = sorted(dns.get(hostname, frozenset()), key=_sort_key)
    ipam = None if book is None else sorted(book.lookup(hostname), key=_sort_key)
    mine = owned.get(device_id) if device_id is not None else None
    target = choose([a for a in answers if usable(a)], override or librenms_ip)
    dont = bool(mine and mine.dont_pin)

    # a device marked Don't pin adopts nothing: unmarked later, an override
    # the operator set must still be theirs
    adopted = False
    if override is None:
        owner = None
    elif mine is not None and mine.ip == override:
        owner = PATCHBAY
    elif override == target and not dont:
        owner, adopted = PATCHBAY, True
    else:
        owner = OPERATOR

    def row(status: str, write: bool = False, note: str = "") -> Row:
        return Row(hostname, device_id, librenms_ip, override, answers, ipam, target, owner,
                   dont, status, write, note, adopted, bool(answers) or _name(hostname) in had)

    if dont:
        return row(DONT_PIN)
    if _ip(hostname):
        return row(BY_ADDRESS, note="LibreNMS monitors it by address")
    # added on Settings by address, under a name that DNS never had (#694):
    # patchbay wrote that address, and there is nothing to fix. A name that
    # DNS had and lost is still NO_DNS
    given = _ip((listed or {}).get(_name(hostname)))
    if not answers and override and override == given and _name(hostname) not in had:
        return row(BY_ADDRESS, note="added by address, and DNS has no answer for its name")
    if target is None:
        why = [f"DNS gives only {', '.join(answers)}, which can't be a device's"
               if answers else "", "the pin stays as it is" if override else ""]
        return row(NO_DNS, note="; ".join(filter(None, why)))
    if override is None:
        return row(NOT_PINNED, write=mode in pins.WRITING)
    if override == target:
        return row(PINNED)
    if owner == PATCHBAY:
        if mode == FOLLOW:
            return row(NOT_PINNED, write=True, note=f"DNS now gives {target}")
        return row(DIFFERS, note="patchbay set it; in once mode it stays until you Sync")
    why = "the override isn't an address" if _ip(override) is None else \
        "an override patchbay didn't set"
    return row(DIFFERS, note=why)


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


def plan(devices: list[dict], dns: Mapping[str, frozenset[str]], book: AddressBook | None,
         owned: Mapping[int, Owned], mode: str, listed: Mapping[str, str] | None = None,
         had: Collection[str] = ()) -> list[Row]:
    rows = [plan_row(d, dns, book, owned, mode, listed, had)
            for d in devices if _name(d.get("hostname"))]
    return sorted(rows, key=lambda r: _name(r.hostname))


def table(rows: list[Row]) -> str:
    """The plan, for pin-ips: APPLY is what --apply writes."""
    head = ("DEVICE", "OVERRIDE", "OWNER", "DNS", "IPAM", "STATUS", "APPLY", "NOTE")
    cells = [head] + [(r.hostname, r.override or "-", r.owner or "-",
                       ", ".join(r.dns) or "no answer",
                       "-" if r.ipam is None else ", ".join(r.ipam) or "no record",
                       r.status, f"set {r.target}" if r.syncable else "-", r.note)
                      for r in rows]
    widths = [max(len(c[i]) for c in cells) for i in range(len(head))]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(line, widths)).rstrip()
                     for line in cells)


def summary(rows: list[Row]) -> str:
    counts: dict[str, int] = {}
    for r in rows:
        counts[r.status] = counts.get(r.status, 0) + 1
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


def _failed(name: str, e: Exception, settings: Any) -> Unavailable:
    if isinstance(e, httpx.HTTPStatusError):
        why = f"answered HTTP {e.response.status_code}"
    elif isinstance(e, httpx.HTTPError):
        why = f"didn't answer: {type(e).__name__}"
    else:
        why = sources.hide(str(e), settings, name)[:200]
    return Unavailable(f"{sources.SOURCES[name].title} {why}")


def librenms_devices(settings: Any) -> list[dict]:
    """LibreNMS's devices, read live: a Sync writes what LibreNMS has now."""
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


def ipam_book(conn: sqlite3.Connection, settings: Any) -> AddressBook | None:
    """IPAM's address book as the last phpIPAM poll stored it, only to show
    beside DNS. None when phpIPAM isn't set up."""
    if not (settings.ipam_url and settings.ipam_app_id and settings.ipam_token):
        return None
    return dns_fallback.ipam_book(conn)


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


def listed_addresses(conn: sqlite3.Connection) -> dict[str, str]:
    """name -> address for each device on Settings. Empty when the settings
    can't be read: then every DNS failure shows."""
    try:
        doc = settings_store.read(conn).doc
    except (sqlite3.Error, settings_store.DeclarationReadError):
        return {}
    return {_name(d["name"]): d["address"] for d in doc.get("devices", ())}


def answered(conn: sqlite3.Connection) -> set[str]:
    """The names that DNS has answered for before: each one that patchbay
    pinned, and each one that the last pin step remembers."""
    names = {_name(r[0]) for r in conn.execute(
        "SELECT hostname FROM librenms_pins WHERE pinned_ip IS NOT NULL")}
    for d in (db.pin_state(conn) or {}).get("devices", ()):
        if d.get("had_dns") or d.get("dns"):
            names.add(_name(d.get("hostname")))
    return names


# --- the one write ------------------------------------------------------------------

REFUSING = (401, 403)


@dataclass
class Result:
    row: Row
    ok: bool
    why: str = ""
    refused: bool = False       # LibreNMS refused the token (401, 403)
    status: int | None = None   # LibreNMS's HTTP status
    skipped: bool = False       # marked Don't pin while the write waited


def _refused(status: int) -> str:
    return (f"LibreNMS refused the write (HTTP {status}): its API token may not "
            "edit devices")


def apply(rows: list[Row], settings: Any,
          skip: Callable[[Row], bool] | None = None) -> list[Result]:
    """Set `overwrite_ip` to the DNS address on each of `rows`, which the
    caller picked, with the token patchbay polls with. Nothing else is sent:
    no read, no other field, no other device. `skip`, asked just before each
    write, leaves out a device marked Don't pin meanwhile. A device that
    LibreNMS answers with an error doesn't stop the rest. Once LibreNMS
    refuses the token (401 or 403), or doesn't answer at all, the rest
    aren't sent: it would refuse each of them too, or keep the poll waiting
    on each."""
    todo = [row for row in rows if row.target is not None and not row.dont_pin]
    if not todo:
        return []
    _check_librenms(settings)
    token = settings.librenms_token
    base = settings.librenms_url.rstrip("/")
    results: list[Result] = []
    refusal, halt, code = "", "", None
    try:
        with limits.poll_client(settings, "librenms", timeout=30) as client:
            for row in todo:
                if refusal or halt:
                    results.append(Result(row, False, refusal or halt, bool(refusal), code))
                    continue
                # by id: LibreNMS reads an all-digit name as an id, another device's
                if row.device_id is None:
                    results.append(Result(row, False, "LibreNMS gave no device_id"))
                    continue
                if skip is not None and skip(row):
                    results.append(Result(row, False, skipped=True))
                    continue
                try:
                    r = client.patch(f"{base}/api/v0/devices/{row.device_id}",
                                     json={"field": FIELD, "data": row.target},
                                     headers={"X-Auth-Token": token})
                except httpx.HTTPError as e:
                    halt = f"LibreNMS didn't answer: {type(e).__name__}"
                    results.append(Result(row, False, halt))
                    continue
                if r.status_code in REFUSING:
                    refusal, code = _refused(r.status_code), r.status_code
                    results.append(Result(row, False, refusal, True, code))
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
                results.append(Result(row, ok, why, status=r.status_code))
    except sources.BadCA as e:
        raise Unavailable(str(e)) from None
    return results


def record(conn: sqlite3.Connection, rows: list[Row], results: list[Result],
           written: str) -> None:
    """Keep what a plan and its writes leave: each adopted override and
    each written one as patchbay's, each row's new status (`written` for a
    write that LibreNMS took), and whether LibreNMS refuses the writes. A
    write it took clears a refusal; a refusal starts the day's wait again."""
    for r in rows:
        if r.adopted and r.device_id is not None and r.override:
            pins.record(conn, r.device_id, r.hostname, r.override)
    for res in results:
        row = res.row
        if res.skipped:
            row.dont_pin, row.status, row.note = True, DONT_PIN, ""
        elif res.ok:
            pins.record(conn, row.device_id, row.hostname, row.target)
            row.override, row.owner, row.status, row.note = row.target, PATCHBAY, written, ""
        else:
            row.status, row.note = (REFUSED if res.refused else FAILED), res.why
    refused = next((r for r in results if r.refused), None)
    if refused is not None:
        pins.note_refusal(conn, refused.status, refused.why)
    elif any(r.ok for r in results):
        pins.clear_refusal(conn)


# --- the poll's pin step ------------------------------------------------------------

@dataclass
class Step:
    """What one pin step did: the lines for the poll report, and the state
    that Ops, Drift, and the attention item read (db.PIN_STATE_KEY)."""
    lines: list[str]
    state: dict


def _hours(seconds: float) -> str:
    h = max(1, round(seconds / 3600))
    return f"{h} {'hour' if h == 1 else 'hours'}"


def poll_step(conn: sqlite3.Connection, settings: Any, since: float) -> Step:
    """Pin LibreNMS's devices to DNS, from the device list that this poll's
    LibreNMS collection stored at or after `since`, the poll's start. The
    caller runs it only while the mode isn't off, after the collection
    landed, with no transaction open: it waits on DNS and on LibreNMS. It
    commits what it records. Unavailable when the collection kept older
    data; a refused or failed write is in the state, never an exception.
    After LibreNMS refuses a write, the step sends none for a day."""
    newest = conn.execute(
        "SELECT MAX(fetched_at) FROM raw_payloads "
        "WHERE source = 'librenms' AND endpoint = 'devices'").fetchone()[0]
    if newest is None or newest < since:
        raise Unavailable("skipped, because LibreNMS's device list isn't from this poll")
    mode = settings.librenms_pin_ips
    devices = stored_devices(conn)
    book = ipam_book(conn, settings)
    dns = resolve(str(d.get("hostname") or "") for d in devices)
    rows = plan(devices, dns, book, pins.owned(conn), mode,
                listed_addresses(conn), answered(conn))
    todo = [r for r in rows if r.write]
    now = db.now()
    ref = pins.refusal(conn)
    results: list[Result] = []
    lines: list[str] = []
    if todo and pins.paused(ref, now):
        wait = _hours(ref["at"] + pins.RETRY_S - now)
        for r in todo:
            r.status, r.note = REFUSED, f"writes paused for {wait}: LibreNMS refused them"
        lines.append(f"[ok]   pin: {len(todo)} waiting, since LibreNMS refused the last "
                     f"write: next try in {wait} (see Ops)")
    elif todo:
        results = apply(todo, settings, skip=lambda r: pins.dont_pin(conn, r.device_id))
    record(conn, rows, results, PINNED_NOW)
    conn.commit()
    wrote = sum(r.ok for r in results)
    fix = pins.fix_list(r.state() for r in rows)
    lines.insert(0, f"[ok]   pin: {counted(len(rows), 'LibreNMS device')}, {wrote} pinned now, "
                    f"{len(fix)} to fix (see Ops > LibreNMS pins)")
    refusals = sorted({r.why for r in results if not r.ok and r.why})
    lines += [f"[warn] pin: {why}" + ("; patchbay tries again in a day (see Ops)"
                                      if why.startswith("LibreNMS refused") else "")
              for why in refusals]
    return Step(lines, {"at": now, "mode": mode, "ipam": book is not None,
                        "devices": [r.state() for r in rows]})


# --- a Sync from Ops, and pin-ips --apply -----------------------------------------------

def sync_plan(conn: sqlite3.Connection, settings: Any, devices: list[dict],
              device_id: int | None = None) -> tuple[list[Row], list[Row]]:
    """Every row, read live, and the ones a Sync would write: for Sync all
    (`device_id` None), each unpinned device and each patchbay pin that
    differs from DNS; for one device, that device, replacing an operator's
    override too. Never one marked Don't pin, or without a DNS answer."""
    dns = resolve(str(d.get("hostname") or "") for d in devices)
    rows = plan(devices, dns, ipam_book(conn, settings), pins.owned(conn),
                settings.librenms_pin_ips, listed_addresses(conn), answered(conn))
    if device_id is None:
        return rows, [r for r in rows if r.syncable]
    return rows, [r for r in rows if r.device_id == device_id and r.resyncable]


def change(row: Row) -> dict:
    """One write as Ops shows it before you confirm it."""
    return {"device_id": row.device_id, "hostname": row.hostname, "from": row.override,
            "to": row.target, "owner": row.owner}


def sync(conn: sqlite3.Connection, settings: Any, rows: list[Row], chosen: list[Row]
         ) -> list[Result]:
    """Write `chosen` now, whatever a refusal's wait, and keep what that
    leaves, committed: the owners, the refusal, and the rows in the saved
    list."""
    results = apply(chosen, settings, skip=lambda r: pins.dont_pin(conn, r.device_id))
    record(conn, rows, results, PINNED)
    pins.update_state(conn, [r.row.state() for r in results])
    conn.commit()
    return results
