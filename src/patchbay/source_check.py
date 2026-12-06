"""**Test connection** on Settings: one read from a source, with the address
and credential it would be polled with.

It sends what that source's collector sends first, so it needs the same
permission, and like the collectors it only reads. Its answer is one of this
module's own sentences: never the response, never the text of an exception,
which can quote the credential.

`LIMIT_S` bounds the whole test. httpx limits each step, not their sum, and
pyVmomi each read, so the test runs in a thread that the caller stops waiting
for. The thread then ends on its own: an answer is cut off at the limit or at
`BODY_MAX`.
"""

from __future__ import annotations

import ssl
import threading
import time
from typing import Any, Callable, Iterator

import httpx

from .collectors import opnsense, unifi, vsphere
from .config import Settings
from .sources import SOURCES

LIMIT_S = 15.0
BODY_MAX = 20_000_000       # a large LibreNMS device list is a few megabytes
_running = threading.BoundedSemaphore(4)


class Busy(Exception):
    """Too many tests are still running."""


class _Wrong(Exception):
    """An answer that isn't the source's. The text is for the operator."""


class _Late(Exception):
    pass


class _Bounded(httpx.SyncByteStream):
    def __init__(self, stream: Any, deadline: float) -> None:
        self.stream, self.deadline = stream, deadline

    def __iter__(self) -> Iterator[bytes]:
        size = 0
        for chunk in self.stream:
            size += len(chunk)
            if time.monotonic() > self.deadline:
                raise _Late
            if size > BODY_MAX:
                raise _Wrong("The server answered with far more data than expected.")
            yield chunk

    def close(self) -> None:
        self.stream.close()


# --- one read from each source ---------------------------------------------------

def _json(r: httpx.Response) -> Any:
    r.raise_for_status()
    return r.json()


def _need(ok: bool) -> None:
    if not ok:
        raise ValueError


def _librenms(client: httpx.Client, s: Settings) -> None:
    body = _json(client.get(f"{s.librenms_url.rstrip('/')}/api/v0/devices",
                            headers={"X-Auth-Token": s.librenms_token}))
    _need(isinstance(body, dict) and isinstance(body.get("devices"), list))


def _oxidized(client: httpx.Client, s: Settings) -> None:
    _need(isinstance(_json(client.get(f"{s.oxidized_url.rstrip('/')}/nodes.json")), list))


def _phpipam(client: httpx.Client, s: Settings) -> None:
    r = client.get(f"{s.ipam_url.rstrip('/')}/{s.ipam_app_id}/subnets/",
                   headers={"token": s.ipam_token})
    if r.status_code == 404:        # its "no results", in its own envelope
        body = r.json() if "json" in r.headers.get("content-type", "") else None
        if not (isinstance(body, dict) and "success" in body):
            r.raise_for_status()
        return
    body = _json(r)
    _need(isinstance(body, dict) and "success" in body)
    if not body["success"]:
        raise _Wrong("phpIPAM answered, and refused the request. Check the app ID and the token.")


def _unifi(client: httpx.Client, s: Settings) -> None:
    unifi.sign_in(client, s)
    body = _json(client.get(f"{s.unifi_url.rstrip('/')}/api/s/default/stat/device"))
    _need(isinstance(body, dict) and isinstance(body.get("data"), list))


def _opnsense(client: httpx.Client, s: Settings) -> None:
    base, _ = opnsense.base_and_name(s.opnsense_host)
    _need(isinstance(_json(client.get(f"{base}/interfaces/overview/export",
                                      auth=(s.opnsense_api_key, s.opnsense_api_secret))),
                     (list, dict)))


def _pfsense(client: httpx.Client, s: Settings) -> None:
    host = s.pfsense_host.rstrip("/")
    body = _json(client.get(f"{host if '://' in host else f'https://{host}'}/api/v2/status/system",
                            headers={"x-api-key": s.pfsense_api_key}))
    _need(isinstance(body, dict) and "data" in body)


PROBES: dict[str, Callable[[httpx.Client, Settings], None]] = {
    "librenms": _librenms, "oxidized": _oxidized, "phpipam": _phpipam,
    "unifi": _unifi, "opnsense": _opnsense, "pfsense": _pfsense,
}


def _vsphere(s: Settings) -> None:
    from pyVim.connect import Disconnect, SmartConnect

    # its own timeout, not the process-wide one that the collector sets: this
    # runs in the web server
    si = SmartConnect(host=s.vsphere_host, user=s.vsphere_user, pwd=s.vsphere_pass,
                      sslContext=vsphere.tls_context(s.verify_for("vsphere")),
                      httpConnectionTimeout=LIMIT_S)
    Disconnect(si)


def _probe(name: str, settings: Settings, deadline: float) -> None:
    if name == "vsphere":
        return _vsphere(settings)

    def bound(r: httpx.Response) -> None:
        r.stream = _Bounded(r.stream, deadline)

    with httpx.Client(verify=settings.verify_for(name), timeout=LIMIT_S,
                      follow_redirects=False, event_hooks={"response": [bound]}) as client:
        PROBES[name](client, settings)


# --- what happened, in words ---------------------------------------------------------

def _causes(e: BaseException | None) -> Iterator[BaseException]:
    while e is not None:
        yield e
        e = e.__cause__ or e.__context__


def explain(name: str, e: Exception) -> str:
    title, chain = SOURCES[name].title, list(_causes(e))
    kinds = {k.__name__ for c in chain for k in type(c).__mro__}
    if isinstance(e, _Wrong):
        return str(e)
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        if code in (401, 403) or name == "unifi" and code == 400:
            return (f"The server answered, and refused the credential (HTTP {code}). Check it, "
                    "and what it has permission to read.")
        if 300 <= code < 400:
            return (f"The server sends patchbay to another address (HTTP {code}), and patchbay "
                    "doesn't follow. Enter the final address, such as https instead of http.")
        if code == 404:
            return f"A server answered, but not with {title} (HTTP 404). Check the address."
        return f"The server answered with an error (HTTP {code})."
    if "InvalidLogin" in kinds:
        return "The server answered, and refused the credential."
    if "SSLCertVerificationError" in kinds or any(
            "CERTIFICATE_VERIFY_FAILED" in str(c) for c in chain):
        return ("patchbay doesn't trust the server's certificate. Use a CA file that covers it, "
                "or the name that's in the certificate.")
    if "SSLError" in kinds or any("[SSL" in str(c) for c in chain):
        return "The server doesn't answer with HTTPS there. Check the port, and http or https."
    if "TimeoutException" in kinds or "TimeoutError" in kinds or isinstance(e, _Late):
        return f"No complete answer within {LIMIT_S:g} seconds."
    if "gaierror" in kinds or any("Name or service" in str(c) or "nodename" in str(c)
                                  for c in chain):
        return "patchbay can't find a server with that name."
    if "ConnectError" in kinds or "ConnectionRefusedError" in kinds:
        return "patchbay can't connect. Check the address and the port."
    if isinstance(e, ValueError):       # not JSON, or not the source's
        return f"A server answered, but not the way {title} does. Check the address."
    return f"The test failed ({type(e).__name__})."


def run(name: str, settings: Settings) -> tuple[bool, str]:
    """Whether the source answers, and a sentence about it."""
    try:
        verify = settings.verify_for(name)
        if isinstance(verify, str):
            ssl.create_default_context(cafile=verify)
    except (OSError, ValueError):
        return False, "patchbay can't use that CA file."
    if not _running.acquire(blocking=False):
        raise Busy
    out: list[tuple[bool, str]] = []

    def work() -> None:
        try:
            _probe(name, settings, time.monotonic() + LIMIT_S)
            out.append((True, f"Connected. {SOURCES[name].title} answered."))
        except Exception as e:      # every failure is an answer, none is a crash
            out.append((False, explain(name, e)))
        finally:
            _running.release()

    worker = threading.Thread(target=work, name="patchbay-source-check", daemon=True)
    worker.start()
    worker.join(LIMIT_S + 1)
    return out[0] if out else (False, f"No complete answer within {LIMIT_S:g} seconds.")
