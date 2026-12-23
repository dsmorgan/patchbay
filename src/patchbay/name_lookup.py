"""DNS lookups for a page, with a time limit (#673).

**Add a device** and the neighbors list look up an address for a hostname,
or a name for an address. Nothing but a DNS query (or a read of /etc/hosts)
leaves patchbay for them, and nothing is sent to the address that comes back:
the page shows it, and only your **Add** saves it or gives it to the engine.

`socket.getaddrinfo` has no time limit, so each lookup runs on a thread of its
own, and the caller waits only so long. A thread that the resolver holds keeps
its slot until the resolver lets go: at most `SLOTS` lookups run at once in the
process, and when all are taken, a lookup is refused (`Busy`) rather than
queued behind a resolver that doesn't answer. Answers, and the lack of one,
are cached for a short while, so a page that lists many names doesn't ask
again on every load.

An answer is untrusted. An address that a device can't have (unspecified,
multicast, reserved), or that would point the monitoring engine at itself or
at one link (loopback, link-local), is never offered, and no more than
`MAX_ADDRESSES` are.
"""

from __future__ import annotations

import ipaddress
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from . import dns_fallback, settings_store

TIMEOUT_S = 3.0             # one lookup that a person waits for
LIST_TIMEOUT_S = 2.0        # all the lookups of one list, together
SLOTS = 4                   # lookups at once, in the whole process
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
    value: Any = None


_slots = threading.BoundedSemaphore(SLOTS)
_lock = threading.Lock()
_cache: dict[tuple[str, str], tuple[float, Any]] = {}
_flying: dict[tuple[str, str], _Job] = {}


def clear() -> None:
    with _lock:
        _cache.clear()


def _resolve(name: str) -> Iterable[str]:
    return dns_fallback.lookup(name)


def _reverse(ip: str) -> str:
    return dns_fallback.reverse(ip)


def _start(kind: str, key: str) -> _Job:
    """The lookup of `key`: finished (cached), running, or started now."""
    with _lock:
        hit = _cache.get((kind, key))
        if hit and hit[0] > time.monotonic():
            job = _Job(threading.Event(), hit[1])
            job.done.set()
            return job
        if (job := _flying.get((kind, key))) is not None:
            return job
        slots = _slots
        if not slots.acquire(blocking=False):
            raise Busy
        job = _flying[(kind, key)] = _Job(threading.Event())

    ask = _resolve if kind == "forward" else _reverse

    def run() -> None:
        value: Any = None
        try:
            value = ask(key)
            value = sorted(value) if kind == "forward" else value
        except Exception:       # a resolver's failure is no answer
            value = None
        finally:
            job.value = value or ([] if kind == "forward" else "")
            with _lock:
                if len(_cache) >= CACHE_MAX:
                    _cache.clear()
                _cache[(kind, key)] = (
                    time.monotonic() + (TTL_S if job.value else NEGATIVE_TTL_S), job.value)
                _flying.pop((kind, key), None)
            job.done.set()
            slots.release()

    threading.Thread(target=run, name="patchbay-lookup", daemon=True).start()
    return job


def _ask(kind: str, key: str, deadline: float) -> Any:
    job = _start(kind, key)
    if not job.done.wait(max(0.0, deadline - time.monotonic())):
        raise TimedOut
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


def _address(text: Any) -> str | None:
    """A looked-up address that a device can have, or None."""
    try:
        ip = ipaddress.ip_address(str(text).split("%")[0])
    except ValueError:
        return None
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return str(ip) if usable(ip) else None


def usable(address: Any) -> bool:
    """Whether patchbay offers `address` for a device without your typing it."""
    try:
        ip = ipaddress.ip_address(str(address))
    except ValueError:
        return False
    return not (ip.is_unspecified or ip.is_multicast or ip.is_loopback
                or ip.is_link_local or ip.is_reserved)


def public(address: str) -> bool:
    """Whether `address` is one on the internet."""
    try:
        ip = ipaddress.ip_address(str(address).split("%")[0])
    except ValueError:
        return False
    return (getattr(ip, "ipv4_mapped", None) or ip).is_global


def public_address(text: Any) -> str:
    """`text` in an address's usual spelling when it is one on the internet,
    or "": what a form asks you to confirm."""
    ip = settings_store.ipaddress_text(str(text or "").strip())
    return ip if ip and public(ip) else ""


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


def addresses(name: str, timeout: float = TIMEOUT_S) -> Answer:
    """The addresses of `name` (a `hostname`). Raises Busy or TimedOut."""
    return _answer(_ask("forward", name, time.monotonic() + timeout))


def name_of(address: str, timeout: float = TIMEOUT_S) -> str | None:
    """The name that reverse DNS gives `address`, only if that name resolves
    back to it: anyone who runs the reverse zone can write any name there.
    Raises Busy or TimedOut."""
    if not usable(address):
        return None
    deadline = time.monotonic() + timeout
    name = hostname(_ask("reverse", address, deadline))
    if name is None:
        return None
    back = _ask("forward", name, deadline)
    return name if address in {_address(a) for a in back} else None


def many(names: Iterable[str], timeout: float = LIST_TIMEOUT_S) -> dict[str, Answer]:
    """`addresses` for each of `names` that answers within `timeout`, all
    together. The rest are left out: the page offers to look each one up."""
    deadline = time.monotonic() + timeout
    waiting, jobs = list(dict.fromkeys(names)), {}
    while waiting and time.monotonic() < deadline:
        try:
            jobs[waiting[0]] = _start("forward", waiting[0])
            waiting.pop(0)
        except Busy:
            time.sleep(0.02)
    return {name: _answer(job.value) for name, job in jobs.items()
            if job.done.wait(max(0.0, deadline - time.monotonic()))}
