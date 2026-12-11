"""Reach patchbay's own sources while DNS is down (#307).

When the site's DNS server sits behind the part of the network that failed,
every source's hostname stops resolving and every poll fails, just when the
maps matter most. patchbay remembers the addresses its sources' hostnames
resolved to. When a lookup of one of those hostnames fails
(`socket.gaierror`), it connects to the last address it resolved, or else
to the one address IPAM records for the name.

It works below every client patchbay uses. httpx (through httpcore) and
pyVmomi (through http.client) both connect with `socket.create_connection`,
which looks names up with `socket.getaddrinfo`; `install` wraps that one
function. Only the address changes: each client still sends the hostname for
TLS (SNI and the certificate check) and in the `Host` header, because it
takes them from the URL, not from the answer.

The rules:

- Only the configured sources' hostnames (`track`), and only names with a
  dot: a literal address needs no lookup, and a single-label name is
  usually a Compose service name, which Docker's own DNS answers whatever
  the site's DNS does. Nothing is recorded or served for any other name.
- Only on `socket.gaierror`. When DNS answers, its answer is used, always.
- The answers live in `app_state` (`save`, after each poll), so a restart
  during an outage still has them.
"""

from __future__ import annotations

import ipaddress
import json
import socket
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Mapping
from urllib.parse import urlsplit

from . import sources

STATE_KEY = "remembered_addresses"

# the field of Settings that holds each built-in source's address
SOURCE_ADDRESSES = {"librenms": "librenms_url", "oxidized": "oxidized_url",
                    "phpipam": "ipam_url", "unifi": "unifi_url",
                    "opnsense": "opnsense_host", "pfsense": "pfsense_host",
                    "vsphere": "vsphere_host"}

REMEMBERED, IPAM = "remembered", "IPAM"


# --- addresses and names ----------------------------------------------------------

def ip_text(value: Any) -> str | None:
    """`value` as an address in its usual spelling, or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return str(ipaddress.ip_address(value.strip().strip("[]").split("%")[0]))
    except ValueError:
        return None


def name_key(value: Any) -> str:
    """A hostname as patchbay compares it: lowercase, without a trailing dot."""
    return value.strip().rstrip(".").lower() if isinstance(value, str) else ""


@dataclass
class AddressBook:
    """IPAM's addresses by hostname, case and a trailing dot ignored."""
    by_name: dict[str, set[str]] = field(default_factory=dict)

    def add(self, hostname: Any, ip: Any) -> None:
        name, addr = name_key(hostname), ip_text(ip)
        if name and addr:
            self.by_name.setdefault(name, set()).add(addr)

    def lookup(self, hostname: str) -> set[str]:
        """The addresses IPAM records for `hostname`. A full name matches
        itself, or failing that a bare short name in IPAM; a short name
        matches itself, or failing that every full name that starts with it.
        A full name never matches another domain's: sw1.a.example.net and
        sw1.b.example.net are different hosts."""
        name = name_key(hostname)
        if not name:
            return set()
        if name in self.by_name:
            return set(self.by_name[name])
        short, dot, _ = name.partition(".")
        if dot:
            return set(self.by_name.get(short, ()))
        return {a for n, addrs in self.by_name.items()
                if n.partition(".")[0] == name for a in addrs}


def ipam_book(conn: sqlite3.Connection) -> AddressBook:
    """IPAM's address book as the last phpIPAM poll stored it."""
    book = AddressBook()
    for hostname, ip in conn.execute(
            "SELECT hostname, ip FROM ipam_addresses WHERE hostname IS NOT NULL"):
        book.add(hostname, ip)
    return book


def source_hosts(settings: Any) -> dict[str, str]:
    """Each configured source's hostname, by source: the names this module
    looks after. A literal address and a name without a dot are left out."""
    out, have = {}, vars(settings)
    for source, attr in SOURCE_ADDRESSES.items():
        value = have.get(attr)
        if not value:
            continue
        address = sources.split_login(value)[0]
        try:
            host = urlsplit(address if "//" in address else f"//{address}").hostname or ""
        except ValueError:
            continue
        host = name_key(host)
        if host and "." in host and not ip_text(host):
            out[source] = host
    return out


# --- DNS without the fallback -------------------------------------------------------

def lookup(name: str) -> frozenset[str]:
    """What DNS (and /etc/hosts) answers for `name` now, never a remembered
    address: pin_ips compares this answer with IPAM, and an answer that came
    from IPAM would confirm IPAM by itself. No answer is an empty set."""
    resolve = _original if _original is not None else socket.getaddrinfo
    if resolve is _getaddrinfo:
        resolve = _SYSTEM
    try:
        infos = resolve(name, None, 0, socket.SOCK_STREAM)
    except (OSError, UnicodeError):     # gaierror is an OSError: no answer
        return frozenset()
    return frozenset(a for info in infos if (a := ip_text(str(info[4][0]))))


# --- what this process knows ----------------------------------------------------------

_SYSTEM = socket.getaddrinfo        # as this module found it
_lock = threading.Lock()
_original: Any = None               # socket.getaddrinfo, while installed
_hosts: frozenset[str] = frozenset()
_db_path: str | None = None
_answers: dict[str, dict] = {}      # host -> {"ips": [...], "at": ts}, this process's
_events: dict[str, dict] = {}       # host -> the last lookup: answered, or served


def track(settings: Any) -> None:
    """Look after `settings`' sources from now on: load_settings calls this,
    so an address changed on Settings counts at the next lookup."""
    global _hosts, _db_path
    hosts = frozenset(source_hosts(settings).values())
    with _lock:
        _hosts, _db_path = hosts, getattr(settings, "db_path", None)


def install() -> None:
    """Wrap socket.getaddrinfo in this process. Idempotent. The poll and the
    web UI install it; tests that do call `uninstall`."""
    global _original
    with _lock:
        if _original is None and socket.getaddrinfo is not _getaddrinfo:
            _original = socket.getaddrinfo
            socket.getaddrinfo = _getaddrinfo


def uninstall() -> None:
    global _original
    with _lock:
        if _original is not None:
            if socket.getaddrinfo is _getaddrinfo:     # not something patched over it
                socket.getaddrinfo = _original
            _original = None
        _answers.clear()
        _events.clear()


def _tracked(host: Any) -> str | None:
    if isinstance(host, bytes):
        try:
            host = host.decode("ascii")
        except UnicodeDecodeError:
            return None
    name = name_key(host)
    with _lock:
        return name if name in _hosts else None


def _getaddrinfo(host: Any, port: Any, family: int = 0, type: int = 0,
                 proto: int = 0, flags: int = 0) -> list:
    real = _original or _SYSTEM
    name = _tracked(host)
    if name is None:
        return real(host, port, family, type, proto, flags)
    try:
        infos = real(host, port, family, type, proto, flags)
    except socket.gaierror:
        served = _serve(real, name, port, family, type, proto, flags)
        if served is None:
            raise
        return served
    ips = sorted({a for info in infos if (a := ip_text(str(info[4][0])))})
    now = time.time()
    with _lock:
        if ips:
            _answers[name] = {"ips": ips, "at": now}
        _events[name] = {"ok": True, "at": now}
    return infos


def _serve(real, name: str, port, family, type, proto, flags) -> list | None:
    """The remembered address for `name`, or IPAM's, as getaddrinfo would
    answer for it; None when patchbay has neither."""
    with _lock:
        mine = _answers.get(name)
    candidates = [(ip, REMEMBERED) for ip in (mine or {}).get("ips", [])]
    if not candidates:
        stored, book = _stored(name)
        candidates = [(ip, REMEMBERED) for ip in stored]
        ipam = book.lookup(name) if book else set()
        if not candidates and len(ipam) == 1:      # several: nothing picks one
            candidates = [(next(iter(ipam)), IPAM)]
    for ip, where in candidates:
        try:
            infos = real(ip, port, family, type, proto, flags | socket.AI_NUMERICHOST)
        except (OSError, UnicodeError):    # another family than the one asked for
            continue
        with _lock:
            _events[name] = {"ok": False, "ip": ip, "from": where, "at": time.time()}
        return infos
    return None


def _stored(name: str) -> tuple[list[str], AddressBook | None]:
    """The saved answer for `name`, and IPAM's address book, from the
    database. Read only after a lookup fails, on a connection of its own."""
    with _lock:
        path = _db_path
    if not path:
        return [], None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return [], None
    try:
        row = conn.execute("SELECT value FROM app_state WHERE key = ?",
                           (STATE_KEY,)).fetchone()
        entry = _parse(row[0] if row else None)["answers"].get(name) or {}
        return [ip for ip in entry.get("ips", []) if ip_text(ip)], ipam_book(conn)
    except sqlite3.Error:
        return [], None
    finally:
        conn.close()


# --- what persists ----------------------------------------------------------------------

def _parse(raw: str | None) -> dict[str, dict]:
    try:
        doc = json.loads(raw) if raw else {}
    except ValueError:
        doc = {}
    doc = doc if isinstance(doc, dict) else {}
    return {k: v if isinstance(v := doc.get(k), dict) else {} for k in ("answers", "used")}


def load(conn: sqlite3.Connection) -> dict[str, dict]:
    """The saved state: `answers`, each tracked host's last DNS answer, and
    `used`, each host whose last lookup in a poll was served a remembered
    or IPAM address."""
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (STATE_KEY,)).fetchone()
    return _parse(row[0] if row else None)


def save(conn: sqlite3.Connection) -> list[str]:
    """Merge this process's answers into the saved state, inside the
    caller's transaction, and say which sources were reached through a
    remembered address. Hosts no longer tracked are dropped."""
    state = load(conn)
    with _lock:
        hosts, answers, events = _hosts, dict(_answers), dict(_events)
        _events.clear()         # each lookup is reported once
    state["answers"].update(answers)
    for host, event in events.items():
        if event.get("ok"):
            state["used"].pop(host, None)
        else:
            state["used"][host] = event
    state = {k: {h: v for h, v in entries.items() if h in hosts}
             for k, entries in state.items()}
    conn.execute("INSERT INTO app_state (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (STATE_KEY, json.dumps(state, sort_keys=True)))
    return [f"[warn] DNS didn't answer for {host}: connected to {e['ip']}, "
            + ("the address it last resolved to" if e.get("from") == REMEMBERED
               else "IPAM's address for it")
            for host, e in sorted(events.items()) if not e.get("ok")]


def reached(state: Mapping[str, dict], settings: Any) -> list[dict]:
    """For Ops: each source whose last lookup in a poll was served a
    remembered or IPAM address."""
    out = []
    for source, host in source_hosts(settings).items():
        e = state.get("used", {}).get(host)
        if isinstance(e, dict) and ip_text(e.get("ip")):
            out.append({"source": source, "host": host, "ip": e["ip"],
                        "from": e.get("from") or REMEMBERED, "at": e.get("at")})
    return out

