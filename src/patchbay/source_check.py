"""**Test connection** on Settings: one read from a source, with the address
and credential it would be polled with.

It sends what that source's collector sends first, so it needs the same
permission, and like the collectors it only reads. Its answer is one of this
module's own sentences: never the response, never the text of an exception,
which can quote the credential.

Each test runs in its own process, which `run` kills after `LIMIT_S`. The
libraries limit each step, not their sum, and a server that someone else
chose can stretch the steps: a header that never ends, a name with a hundred
dead addresses. Nothing in it can hold up the web server, and its memory goes
back when it ends. An answer can't be large either (`BODY_MAX`, and
`VSPHERE_MAX`, because pyVmomi uses about 65 times what it reads), nor
compressed, because a small one could then grow a thousandfold.
"""

from __future__ import annotations

import dataclasses
import io
import json
import logging
import os
import signal
import ssl
import subprocess
import sys
import threading
from typing import Any, Callable, Iterator

import httpx

from .collectors import opnsense, unifi, vsphere
from .config import Settings
from .sources import SOURCES, BadCA

LIMIT_S = 15.0
BODY_MAX = 10_000_000       # a large LibreNMS device list is a few megabytes
VSPHERE_MAX = 100_000       # signing in to vCenter takes about a tenth of it
MEMORY_MAX = 500_000_000    # for what grows anyway, such as XML entities. Linux only
_running = threading.BoundedSemaphore(2)
_log = logging.getLogger(__name__)


class Busy(Exception):
    """Too many tests are still running."""


class _Wrong(Exception):
    """An answer that isn't the source's. The text is for the operator."""


TOO_MUCH = "The server answered with far more data than expected."
COMPRESSED = ("The server compressed its answer, which patchbay asked it not to do. "
              "patchbay can't test this one, but can still poll it.")


BROKEN = "patchbay couldn't run the test. Its log says more."


class _Bounded(httpx.SyncByteStream):
    def __init__(self, stream: Any) -> None:
        self.stream = stream

    def __iter__(self) -> Iterator[bytes]:
        size = 0
        for chunk in self.stream:
            size += len(chunk)
            if size > BODY_MAX:
                raise _Wrong(TOO_MUCH)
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


class _Headers(io.BufferedReader):
    """http.client reads a response's headers, and nothing of its body, with
    readline."""

    def readline(self, *args: Any) -> bytes:
        line = super().readline(*args)
        if b"content-encoding" in line.lower() \
                and line.lower().split() != [b"content-encoding:", b"identity"]:
            raise _Wrong(COMPRESSED)
        return line


def _bound_tls(context: ssl.SSLContext) -> ssl.SSLContext:
    """`context`, whose connections together read at most VSPHERE_MAX, and
    refuse a compressed answer: pyVmomi has no limit, and would expand it."""
    size = 0

    class Socket(ssl.SSLSocket):
        def read(self, *args: Any) -> Any:
            nonlocal size
            got = super().read(*args)
            size += got if isinstance(got, int) else len(got)
            if size > VSPHERE_MAX:
                raise _Wrong(TOO_MUCH)
            return got

        def makefile(self, *args: Any, **kwargs: Any) -> Any:
            return _Headers(super().makefile(*args, **kwargs).detach())

    context.sslsocket_class = Socket
    return context


def _vsphere(s: Settings) -> None:
    from pyVim.connect import SmartStubAdapter
    from pyVmomi import vim

    # what SmartConnect does, which can't be told not to ask for compression
    stub = SmartStubAdapter(
        host=s.vsphere_host, sslContext=_bound_tls(vsphere.tls_context(s.verify_for("vsphere"))),
        acceptCompressedResponses=False)
    sessions = vim.ServiceInstance("ServiceInstance", stub).RetrieveContent().sessionManager
    sessions.Login(s.vsphere_user, s.vsphere_pass, None)
    sessions.Logout()


def _probe(name: str, settings: Settings) -> None:
    if name == "vsphere":
        return _vsphere(settings)

    def bound(r: httpx.Response) -> None:
        if r.headers.get("content-encoding", "identity").strip().lower() != "identity":
            raise _Wrong(COMPRESSED)
        r.stream = _Bounded(r.stream)

    with httpx.Client(verify=settings.verify_for(name), timeout=LIMIT_S,
                      headers={"Accept-Encoding": "identity"},
                      follow_redirects=False, event_hooks={"response": [bound]}) as client:
        PROBES[name](client, settings)


# --- what happened, in words ---------------------------------------------------------

def _late() -> str:
    return f"No complete answer within {LIMIT_S:g} seconds."


def _causes(e: BaseException | None) -> Iterator[BaseException]:
    while e is not None:
        yield e
        e = e.__cause__ or e.__context__


def explain(name: str, e: Exception) -> str:
    title, chain = SOURCES[name].title, list(_causes(e))
    # pyVmomi's are called vim.fault.InvalidLogin and so on
    kinds = {k.__name__.rpartition(".")[2] for c in chain for k in type(c).__mro__}
    ours = next((c for c in chain if isinstance(c, (_Wrong, BadCA))), None)
    if isinstance(ours, _Wrong):
        return str(ours)
    if isinstance(ours, BadCA):
        return "patchbay can't use that CA file."
    if "FileNotFoundError" in kinds:
        return "patchbay can't find the CA file in PATCHBAY_TLS_VERIFY."
    if "MemoryError" in kinds:
        return TOO_MUCH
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
    if "TimeoutException" in kinds or "TimeoutError" in kinds:
        return _late()
    if "gaierror" in kinds or any("Name or service" in str(c) or "nodename" in str(c)
                                  for c in chain):
        return "patchbay can't find a server with that name."
    if "ConnectError" in kinds or "ConnectionRefusedError" in kinds:
        return "patchbay can't connect. Check the address and the port."
    # not JSON, or not the source's. pyVmomi raises a plain Exception for that
    if isinstance(e, ValueError) or type(e) is Exception:
        return f"A server answered, but not the way {title} does. Check the address."
    return f"The test failed ({type(e).__name__})."


def check(name: str, settings: Settings) -> tuple[bool, str]:
    """Whether the source answers, and a sentence about it. No limit on time."""
    try:
        _probe(name, settings)
    except Exception as e:      # every failure is an answer, none is a crash
        return False, explain(name, e)
    return True, f"Connected. {SOURCES[name].title} answered."


# --- its own process --------------------------------------------------------------------

def run(name: str, settings: Settings) -> tuple[bool, str]:
    """`check` in a process that gets this one source, through a pipe: other
    users of the host can see a command line."""
    if not _running.acquire(blocking=False):
        raise Busy
    try:
        ask = {f: vars(settings)[f] for f in SOURCES[name].vars}
        ask["tls_verify"] = settings.tls_verify
        ask["source_verify"] = {k: v for k, v in settings.source_verify.items() if k == name}
        # this process's own path and -P: without them, Python would import what
        # it finds in the working directory first
        done = subprocess.run([sys.executable, "-P", "-m", "patchbay.source_check"],
                              env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))},
                              input=json.dumps([name, ask]).encode(), stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=LIMIT_S)
        if done.returncode:
            _log.warning("a connection test ended with exit code %d", done.returncode)
            return False, BROKEN
        ok, text = json.loads(done.stdout)
        return ok, text
    except subprocess.TimeoutExpired:       # and run has killed it
        return False, _late()
    except (OSError, ValueError) as e:
        _log.warning("could not run a connection test: %s", type(e).__name__)
        return False, BROKEN
    finally:
        _running.release()


def main() -> None:
    if hasattr(signal, "alarm"):        # in case the web server is gone by then
        signal.alarm(int(LIMIT_S) + 5)
    if sys.platform == "linux":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_MAX, MEMORY_MAX))
    name, ask = json.load(sys.stdin)
    blank = dict.fromkeys(f.name for f in dataclasses.fields(Settings))
    print(json.dumps(check(name, Settings(**{**blank, **ask}))))


if __name__ == "__main__":
    main()
