"""Reach patchbay's own sources while DNS is down (#307).

When the site's DNS server sits behind the part of the network that failed,
every source's hostname stops resolving and every poll fails, just when the
maps matter most. patchbay remembers the addresses its sources' hostnames
resolved to. When a lookup of one of those hostnames fails
(`socket.gaierror`), it connects to the last address it resolved, or else
to the one address IPAM records for the name.

It works below the sources' clients. httpx (through httpcore) and pyVmomi
(through http.client) both connect with `socket.create_connection`, which
looks names up with `socket.getaddrinfo`; `install` wraps that one function.
Only the address changes: each client still sends the hostname for TLS (SNI
and the certificate check) and in the `Host` header, because it takes them
from the URL, not from the answer.

The rules:

- Only a source's own connection to its own hostname (`Scope`): a source's
  client enters its scope just while it connects (limits' clients, and
  vSphere's fetch). Any other lookup in the process, of any name, is DNS's
  alone: an alert webhook, sign-in, or a Settings "Test connection" to the
  same host gets no remembered or IPAM address.
- Only names with a dot: a literal address needs no lookup, and a
  single-label name is usually a Compose service name, which Docker's own
  DNS answers whatever the site's DNS does.
- Only on `socket.gaierror`. When DNS answers, its answer is used, always.
- IPAM's address only over HTTPS with the certificate checked, on the
  source's own port, and only the one address IPAM records under exactly
  the name: anyone who can edit IPAM could otherwise point a source, and
  its credentials, at a host of their own.
- The answers live in `app_state` (`save`, after each poll), so a restart
  during an outage still has them.
"""

from __future__ import annotations

import contextlib
import contextvars
import ipaddress
import json
import socket
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Iterator, Mapping
from urllib.parse import urlsplit

from . import readonly, sources

STATE_KEY = "remembered_addresses"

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
    for source, spec in sources.SOURCES.items():
        host = _host(have.get(spec.address))
        if host and "." in host and not ip_text(host):
            out[source] = host
    return out


def _host(value: Any) -> str:
    if not isinstance(value, str) or not value:
        return ""
    address = sources.split_login(value)[0]
    try:
        return name_key(urlsplit(address if "//" in address else f"//{address}").hostname)
    except ValueError:
        return ""


# a bare host means HTTPS to these collectors (opnsense.base_and_name,
# pfsense's collect, pyVmomi); the others' addresses are URLs
BARE_IS_HTTPS = frozenset({"opnsense", "pfsense", "vsphere"})


def _scheme(settings: Any, source: str) -> str:
    address = sources.split_login(vars(settings).get(sources.SOURCES[source].address) or "")[0]
    if "://" in address:
        return address.partition("://")[0].lower()
    return "https" if source in BARE_IS_HTTPS else ""


def _checked_tls(settings: Any, source: str) -> bool:
    """Whether patchbay reaches `source` over HTTPS with its certificate
    checked (a CA file is checked too): then only a server that holds a
    certificate for the name can answer, whatever address the name led to."""
    check = settings.check_for(source) if hasattr(settings, "check_for") else False
    return _scheme(settings, source) == "https" and check is not False


def _port(settings: Any, source: str) -> int | None:
    address = sources.split_login(vars(settings).get(sources.SOURCES[source].address) or "")[0]
    try:
        port = urlsplit(address if "//" in address else f"//{address}").port
    except ValueError:
        return None
    return port or {"https": 443, "http": 80}.get(_scheme(settings, source))


@dataclass(frozen=True)
class Scope:
    """One source's connections, as its client makes them: the fallback
    serves only this hostname, and IPAM's address only if `ipam`, which
    also needs the connection's own port to be `port`."""
    source: str
    host: str
    port: int | None
    ipam: bool
    db_path: str | None

    def plain(self) -> "Scope":
        """The same, for a request that isn't HTTPS (a redirect, say)."""
        return Scope(self.source, self.host, self.port, False, self.db_path)


def scope_for(settings: Any, source: str) -> Scope | None:
    """`source`'s scope under `settings`, the ones its client was made with;
    None when it has no hostname to look after."""
    host = source_hosts(settings).get(source) if source in sources.SOURCES else None
    if not host:
        return None
    return Scope(source, host, _port(settings, source), _checked_tls(settings, source),
                 getattr(settings, "db_path", None))


# --- DNS without the fallback -------------------------------------------------------

class NoAnswer(Exception):
    """DNS didn't answer, or answered with an error: that says nothing about
    whether the name exists."""


# what the resolver raises for "there is none", an answer like any other
_NONE = frozenset({socket.EAI_NONAME, getattr(socket, "EAI_NODATA", socket.EAI_NONAME),
                   getattr(socket, "EAI_ADDRFAMILY", socket.EAI_NONAME)})


def _none_or_raise(e: Exception) -> None:
    if isinstance(e, OSError) and not (isinstance(e, socket.gaierror) and e.errno in _NONE):
        raise NoAnswer from e


def lookup(name: str) -> frozenset[str]:
    """What DNS (and /etc/hosts) answers for `name` now, never a remembered
    address: pin_ips pins LibreNMS devices to this answer (#309), and an
    answer from IPAM or from before an outage would become a pin. No answer
    is an empty set."""
    try:
        return resolve(name)
    except NoAnswer:
        return frozenset()


def resolve(name: str) -> frozenset[str]:
    """`lookup`, but it raises NoAnswer when DNS didn't answer (#673): an empty
    set says that the name has no address."""
    ask = _original if _original is not None else socket.getaddrinfo
    if ask is _getaddrinfo:
        ask = _SYSTEM
    try:
        infos = ask(name, None, 0, socket.SOCK_STREAM)
    except (OSError, UnicodeError) as e:     # gaierror is an OSError
        _none_or_raise(e)
        return frozenset()
    return frozenset(a for info in infos if (a := ip_text(str(info[4][0]))))


def reverse(ip: str) -> str:
    """The name that reverse DNS (or /etc/hosts) gives `ip`, or "" when it
    has none. Raises NoAnswer. It blocks as long as the resolver does: bound
    it (name_lookup)."""
    try:
        addr = ipaddress.ip_address(ip)
        sockaddr = (str(addr), 0) if addr.version == 4 else (str(addr), 0, 0, 0)
        return socket.getnameinfo(sockaddr, socket.NI_NAMEREQD)[0]
    except (OSError, UnicodeError, ValueError) as e:
        _none_or_raise(e)
        return ""


# --- what this process knows ----------------------------------------------------------

_SYSTEM = socket.getaddrinfo        # as this module found it
_lock = threading.Lock()
_original: Any = None               # socket.getaddrinfo, while installed
_scope: contextvars.ContextVar[Scope | None] = contextvars.ContextVar(
    "patchbay_dns_scope", default=None)
_answers: dict[str, dict] = {}      # host -> {"ips": [...], "at": ts}, this process's
_events: dict[str, dict] = {}       # host -> the last lookup: answered, or served


def enter(scope: Scope | None, https: bool = True) -> contextvars.Token:
    """From now until `leave`, lookups in this thread are `scope`'s source
    connecting. `https`: whether this request is; IPAM stays out if not."""
    return _scope.set(scope if scope is None or https else scope.plain())


def leave(token: contextvars.Token | None) -> None:
    if token is not None:
        _scope.reset(token)


@contextlib.contextmanager
def connecting(scope: Scope | None) -> Iterator[None]:
    """For a client that limits doesn't make (pyVmomi)."""
    token = enter(scope)
    try:
        yield
    finally:
        leave(token)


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


def _in_scope(host: Any) -> Scope | None:
    """The scope this lookup belongs to: a source connecting to its own
    hostname. None for every other lookup."""
    scope = _scope.get()
    if scope is None:
        return None
    if isinstance(host, bytes):
        try:
            host = host.decode("ascii")
        except UnicodeDecodeError:
            return None
    return scope if name_key(host) == scope.host else None


def _port_of(port: Any) -> int | None:
    try:
        return int(port)
    except (TypeError, ValueError):
        return None


def _addresses(infos: list) -> list[str]:
    """The addresses in a getaddrinfo answer, an IPv6 scope kept."""
    return sorted({str(info[4][0]) for info in infos if ip_text(str(info[4][0]))})


def _getaddrinfo(host: Any, port: Any, family: int = 0, type: int = 0,
                 proto: int = 0, flags: int = 0) -> list:
    real = _original or _SYSTEM
    scope = _in_scope(host)
    if scope is None:
        return real(host, port, family, type, proto, flags)
    name = scope.host
    try:
        infos = real(host, port, family, type, proto, flags)
    except socket.gaierror:
        served = _serve(real, scope, port, family, type, proto, flags)
        if served is None:
            raise
        return served
    ips, now = _addresses(infos), time.time()
    with _lock:
        if ips:
            _answers[name] = {"ips": ips, "at": now}
        _events[name] = {"ok": True, "at": now}
    return infos


def _newer(a: Mapping | None, b: Mapping | None) -> Mapping | None:
    """Of two remembered answers, the one resolved last."""
    def at(e: Mapping | None) -> float:
        v = e.get("at") if isinstance(e, Mapping) else None
        return float(v) if isinstance(v, (int, float)) else float("-inf")
    if not isinstance(a, Mapping):
        return b if isinstance(b, Mapping) else None
    return b if isinstance(b, Mapping) and at(b) > at(a) else a


def _serve(real, scope: Scope, port, family, type, proto, flags) -> list | None:
    """The remembered address for the scope's name, or IPAM's where it may
    stand in, as getaddrinfo would answer; None when patchbay has neither."""
    name = scope.host
    ipam_ok = scope.ipam and scope.port is not None and _port_of(port) == scope.port
    with _lock:
        mine = _answers.get(name)
    stored, ipam = _stored(scope.db_path, name, ipam_ok)
    # another process may have saved a newer answer than this one's own
    last = _newer(mine, stored) or {}
    ips = last.get("ips")
    candidates = [(ip, REMEMBERED) for ip in ips if isinstance(ip, str) and ip_text(ip)] \
        if isinstance(ips, list) else []
    if not candidates and ipam_ok and len(ipam) == 1:     # several: nothing picks one
        candidates = [(ipam[0], IPAM)]
    for ip, where in candidates:
        try:
            infos = real(ip, port, family, type, proto, flags | socket.AI_NUMERICHOST)
        except (OSError, UnicodeError):    # another family than the one asked for
            continue
        with _lock:
            _events[name] = {"ok": False, "ip": ip, "from": where, "at": time.time()}
        return infos
    return None


def _stored(path: str | None, name: str, ipam_ok: bool) -> tuple[dict | None, list[str]]:
    """The saved answer for `name`, and, if IPAM may stand in, the addresses
    IPAM records under exactly that name: never a short name's or another
    domain's. Read only after a lookup fails, on a connection of its own."""
    if not path:
        return None, []
    try:
        conn = readonly.connect(path, 1.0)
    except (sqlite3.Error, ValueError, OSError):
        return None, []
    try:
        row = conn.execute("SELECT value FROM app_state WHERE key = ?",
                           (STATE_KEY,)).fetchone()
        entry = _parse(row[0] if row else None)["answers"].get(name)
        ipam = sorted({a for (ip,) in conn.execute(
            "SELECT ip FROM ipam_addresses WHERE lower(rtrim(trim(hostname), '.')) = ?",
            (name,)) if (a := ip_text(ip))}) if ipam_ok else []
        return (entry if isinstance(entry, dict) else None), ipam
    except sqlite3.Error:
        return None, []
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
    `used`, each host whose source's last lookup was served a remembered
    or IPAM address."""
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (STATE_KEY,)).fetchone()
    return _parse(row[0] if row else None)


def save(conn: sqlite3.Connection, settings: Any) -> list[str]:
    """Merge this process's answers into the saved state, inside the
    caller's transaction, and say which sources were reached through a
    remembered address. Hosts that aren't `settings`' sources (the cycle's
    own, never whatever another thread loaded last) are dropped, and an
    answer saved since this process resolved the name stays."""
    state = load(conn)
    hosts = set(source_hosts(settings).values())
    with _lock:
        answers, events = dict(_answers), dict(_events)
        _events.clear()         # each lookup is reported once
    for host, answer in answers.items():
        state["answers"][host] = _newer(state["answers"].get(host), answer)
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

