"""DNS lookups for a page, with a time limit (#673).

**Add a device** and the neighbors list look up an address for a hostname,
or a name for an address. Nothing but a DNS query (or a read of /etc/hosts)
leaves patchbay for them, and nothing is sent to the address that comes back:
the page shows it, and only your **Add** saves it or gives it to the engine.

`socket.getaddrinfo` has no time limit, so each lookup runs on a thread of its
own, and the caller waits only so long. A thread that the resolver holds keeps
its slot until the resolver lets go: at most `SLOTS` lookups run at once in the
process, and when all are taken, a lookup is refused (`Busy`) rather than
queued behind a resolver that doesn't answer. A list takes at most
`LIST_SLOTS`, so one is left for **Look up**. Answers, and the lack of one, are
cached for a short while, so a page that lists many names doesn't ask again on
every load, and after a list ran out of time, lists use only the cache for
`QUIET_S`. **Look up** always asks again (`fresh`).

An answer is untrusted. An address that a device can't have (unspecified,
multicast, reserved), that would point the monitoring engine at itself or at
one link (loopback, link-local), or that hides an IPv4 address in a tunnel or
NAT64 prefix is never offered, and no more than `MAX_ADDRESSES` are. Neither is
one for a name of the stack's own containers, which the container network's DNS
answers (`own_name`).
"""

from __future__ import annotations

import ipaddress
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from . import dns_fallback, settings_store
from .dns_fallback import NoAnswer

TIMEOUT_S = 3.0             # one lookup that a person waits for
LIST_TIMEOUT_S = 2.0        # all the lookups of one list, together
SLOTS = 4                   # lookups at once, in the whole process
LIST_SLOTS = 3              # of those, the most that lists take
QUIET_S = 120.0             # after a list ran out of time, lists don't ask
TTL_S, NEGATIVE_TTL_S = 300.0, 60.0
CACHE_MAX = 512
MAX_ADDRESSES = 8


class Busy(Exception):
    """Every slot is taken by a lookup that hasn't finished."""


class TimedOut(Exception):
    """The resolver didn't answer in time."""


@dataclass
class _Job:
    done: threading.Event
    value: Any = None           # None when DNS didn't answer


_slots = threading.BoundedSemaphore(SLOTS)
_list_slots = threading.BoundedSemaphore(LIST_SLOTS)
_quiet_until = 0.0
_lock = threading.Lock()
_cache: dict[tuple[str, str], tuple[float, Any]] = {}
_flying: dict[tuple[str, str], _Job] = {}


def clear() -> None:
    global _quiet_until
    with _lock:
        _cache.clear()
        _quiet_until = 0.0


def _resolve(name: str) -> Iterable[str]:
    return dns_fallback.resolve(name)


def _reverse(ip: str) -> str:
    return dns_fallback.reverse(ip)


def _start(kind: str, key: str, *, fresh: bool = False, listing: bool = False) -> _Job:
    """The lookup of `key`: finished (cached, unless `fresh`), running, or
    started now. A listing's takes one of the lists' slots too."""
    with _lock:
        hit = None if fresh else _cache.get((kind, key))
        if hit and hit[0] > time.monotonic():
            job = _Job(threading.Event(), hit[1])
            job.done.set()
            return job
        if (job := _flying.get((kind, key))) is not None:
            return job
        held = (_list_slots, _slots) if listing else (_slots,)
        for n, slots in enumerate(held):
            if not slots.acquire(blocking=False):
                for taken in held[:n]:
                    taken.release()
                raise Busy
        job = _flying[(kind, key)] = _Job(threading.Event())

    ask = _resolve if kind == "forward" else _reverse

    def let_go() -> None:
        for slots in held:
            slots.release()

    def run() -> None:
        value: Any = None
        try:
            value = ask(key)
            value = sorted(value) if kind == "forward" else value or ""
        except Exception:       # a resolver's failure is no answer
            value = None
        finally:
            job.value = value
            with _lock:
                if len(_cache) >= CACHE_MAX:
                    _cache.clear()
                _cache[(kind, key)] = (
                    time.monotonic() + (TTL_S if job.value else NEGATIVE_TTL_S), job.value)
                _flying.pop((kind, key), None)
            job.done.set()
            let_go()

    try:
        threading.Thread(target=run, name="patchbay-lookup", daemon=True).start()
    except RuntimeError:        # the process can't start another thread
        with _lock:
            _flying.pop((kind, key), None)
        job.done.set()          # for a caller that joined it: no answer
        let_go()
        raise Busy from None
    return job


def _ask(kind: str, key: str, deadline: float, fresh: bool) -> Any:
    job = _start(kind, key, fresh=fresh)
    if not job.done.wait(max(0.0, deadline - time.monotonic())):
        raise TimedOut
    if job.value is None:
        raise NoAnswer
    return job.value


# --- names and addresses ----------------------------------------------------------

def hostname(text: Any) -> str | None:
    """`text` as a hostname to look up, or None: an address is none, and
    neither is digits and dots, which a resolver reads as an address."""
    if not isinstance(text, str) or settings_store.ipaddress_text(text.strip().rstrip(".")):
        return None
    try:
        name = settings_store.check_entry("devices", {"name": text, "address": "192.0.2.1"})["name"]
    except ValueError:
        return None
    labels = name.split(".")
    numeric = all(l.isdigit() or l.lower().startswith("0x") for l in labels)
    return None if numeric or labels[-1].isdigit() else name


# the names that the container network's own DNS answers: the stack's services
# and their aliases (compose.yaml and the Podman units, which a test compares
# with this list), and the host as a container sees it
_OWN = frozenset({
    "patchbay", "poller", "init", "monitor", "monitor-db", "monitor-cache", "monitor-poller",
    "config-backup", "debug-proxy", "librenms", "oxidized", "localhost", "host.docker.internal",
    "gateway.docker.internal", "host.containers.internal"})
# what follows a container's name when it is written with its network: Compose's
# <project>_default, the units' patchbay-default, and Podman's own domain. An
# underscore is in no DNS domain
_OWN_NETWORK = re.compile(r"[^.]*_[^.]*|[^.]*-(default|engines)|dns\.podman")


def own_name(name: str) -> bool:
    """Whether `name` is one of the stack's own containers, not a device: only
    as a bare name, or with the container network's name after it
    (monitor.patchbay_engines, monitor.patchbay-engines). monitor.example.net is a name like any other."""
    key = dns_fallback.name_key(name)
    label, dot, rest = key.partition(".")
    if dot and not _OWN_NETWORK.fullmatch(rest):
        return key in _OWN
    # what Compose calls the container: patchbay-monitor-1
    ours = re.fullmatch(r"patchbay[-_](.+?)([-_]\d+)?", label)
    return key in _OWN or label in _OWN or bool(ours and ours[1] in _OWN)


def _address(text: Any) -> str | None:
    """A looked-up address that a device can have, or None."""
    ip = _parsed(text)
    return str(ip) if ip is not None and usable(ip) else None


# IPv6 forms of an IPv4 address: 6to4, Teredo, and NAT64, the well-known prefix
# and the local one. The packet ends up at the IPv4 address, which can be anywhere
_HIDES_IPV4 = tuple(ipaddress.ip_network(n) for n in (
    "2002::/16", "2001::/32", "64:ff9b::/96", "64:ff9b:1::/48"))
_THIS_NETWORK = ipaddress.ip_network("0.0.0.0/8")


def _hides_ipv4(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return ip.version == 6 and any(ip in n for n in _HIDES_IPV4)


def _parsed(address: Any) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        ip = ipaddress.ip_address(str(address).split("%")[0])
    except ValueError:
        return None
    return getattr(ip, "ipv4_mapped", None) or ip


def usable(address: Any) -> bool:
    """Whether patchbay offers `address` for a device without your typing it."""
    ip = _parsed(address)
    return ip is not None and possible(address) and not _hides_ipv4(ip)


def possible(address: Any) -> bool:
    """Whether **Add a device** takes `address` at all: no device has one that
    is for many, for this host, for one link, or for nobody."""
    ip = _parsed(address)
    return ip is not None and (_hides_ipv4(ip) or not (
        ip in _THIS_NETWORK or ip.is_unspecified or ip.is_multicast or ip.is_loopback
        or ip.is_link_local or ip.is_reserved))


def public(address: str) -> bool:
    """Whether `address` is one on the internet, or can lead there: one that
    hides an IPv4 address counts. 100.64.0.0/10, which carriers and VPNs use
    inside their own networks, doesn't."""
    ip = _parsed(address)
    return ip is not None and (ip.is_global or _hides_ipv4(ip))


def public_address(text: Any) -> str:
    """`text` in an address's usual spelling when it is one on the internet
    that a device can have, or "": what a form asks you to confirm."""
    ip = settings_store.ipaddress_text(str(text or "").strip())
    return ip if ip and possible(ip) and public(ip) else ""


@dataclass(frozen=True)
class Answer:
    addresses: tuple[str, ...]     # IPv4 first, at most MAX_ADDRESSES
    unusable: bool = False         # DNS answered, only with addresses left out


def _answer(found: Iterable[str]) -> Answer:
    found = list(found)
    good = sorted({a for f in found if (a := _address(f))},
                  key=lambda a: (ipaddress.ip_address(a).version,
                                 int(ipaddress.ip_address(a))))
    return Answer(tuple(good[:MAX_ADDRESSES]), bool(found) and not good)


def addresses(name: str, timeout: float = TIMEOUT_S, fresh: bool = False) -> Answer:
    """The addresses of `name` (a `hostname`). Raises Busy, TimedOut, or
    NoAnswer. `fresh`: ask DNS, whatever the cache holds."""
    return _answer(_ask("forward", name, time.monotonic() + timeout, fresh))


def name_of(address: str, timeout: float = TIMEOUT_S, fresh: bool = False) -> str | None:
    """The name that reverse DNS gives `address`, only if that name resolves
    back to it: anyone who runs the reverse zone can write any name there.
    Raises Busy, TimedOut, or NoAnswer."""
    if not usable(address):
        return None
    deadline = time.monotonic() + timeout
    name = hostname(_ask("reverse", address, deadline, fresh))
    if name is None or own_name(name):
        return None
    back = _ask("forward", name, deadline, fresh)
    return name if address in {_address(a) for a in back} else None


def many(names: Iterable[str], timeout: float = LIST_TIMEOUT_S) -> dict[str, Answer]:
    """`addresses` for each of `names` that answers within `timeout`, all
    together. The rest are left out: the page offers to look each one up."""
    global _quiet_until
    if time.monotonic() < _quiet_until:
        with _lock:
            hits = {n: _cache.get(("forward", n)) for n in names}
        return {n: _answer(h[1]) for n, h in hits.items()
                if h and h[0] > time.monotonic() and h[1] is not None}
    deadline = time.monotonic() + timeout
    waiting, jobs = list(dict.fromkeys(names)), {}
    while waiting and time.monotonic() < deadline:
        try:
            jobs[waiting[0]] = _start("forward", waiting[0], listing=True)
            waiting.pop(0)
        except Busy:
            time.sleep(0.02)
    got = {name: _answer(job.value) for name, job in jobs.items()
           if job.done.wait(max(0.0, deadline - time.monotonic())) and job.value is not None}
    if waiting or any(not job.done.is_set() for job in jobs.values()):
        with _lock:
            _quiet_until = time.monotonic() + QUIET_S
    return got
