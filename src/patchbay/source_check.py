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

A plugin that declares settings can offer a test of its own (#644): its
`test_connection` runs in that process, with only its own settings, and with
the same limits on its `limits.poll_client`. Whatever it returns or prints is
dropped, and what it raises is read for its class only.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from types import MappingProxyType
from typing import Any

import httpx

from . import limits, sources
from .collectors import (
    PLUGIN_ERRORS,
    entry_point_of,
    load_one,
    omada,
    opnsense,
    unifi,
    vsphere,
)
from .config import Settings
from .plugin_settings import Values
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
# the poll asks vCenter the same
VSPHERE_COMPRESSED = ("The server compressed its answer, which patchbay asked it not to do. "
                      "If there's a proxy in front of vCenter, turn off compression there.")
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


def _unifi(client: httpx.Client, s: Settings) -> str:
    body, site = unifi.read_devices(client, unifi.sign_in(client, s), s)
    _need(isinstance(body, dict) and isinstance(body.get("data"), list))
    return f" for the site {site}" if site != "default" else ""


def _omada(client: httpx.Client, s: Settings) -> None:
    omada.probe(client, s)


def _opnsense(client: httpx.Client, s: Settings) -> None:
    base, _ = opnsense.base_and_name(s.opnsense_host)
    _need(isinstance(_json(client.get(f"{base}/interfaces/overview/export",
                                      auth=(s.opnsense_api_key, s.opnsense_api_secret))),
                     (list, dict)))


def _pfsense(client: httpx.Client, s: Settings) -> None:
    host = s.pfsense_host.rstrip("/")
    body = _json(client.get(f"{host if '://' in host else f'https://{host}'}/api/v2/status/interfaces",
                            headers={"x-api-key": s.pfsense_api_key}))
    _need(isinstance(body, dict) and "data" in body)


PROBES: dict[str, Callable[[httpx.Client, Settings], None]] = {
    "librenms": _librenms, "oxidized": _oxidized, "phpipam": _phpipam,
    "unifi": _unifi, "omada": _omada, "opnsense": _opnsense,
    "pfsense": _pfsense,
}


def _vsphere(s: Settings) -> None:
    from pyVim.connect import SmartStubAdapter
    from pyVmomi import vim

    # what SmartConnect does, which can't be told not to ask for compression
    stub = SmartStubAdapter(
        host=s.vsphere_host, sslContext=limits.bound_tls(
            vsphere.tls_context(s.verify_for("vsphere")), VSPHERE_MAX),
        acceptCompressedResponses=False)
    sessions = vim.ServiceInstance("ServiceInstance", stub).RetrieveContent().sessionManager
    sessions.Login(s.vsphere_user, s.vsphere_pass, None)
    sessions.Logout()


def _probe(name: str, settings: Settings) -> str | None:
    """Raises unless the source answers. Returns what to add to "answered"."""
    if name == "vsphere":
        return _vsphere(settings)

    def bound(r: httpx.Response) -> None:
        if r.headers.get("content-encoding", "identity").strip().lower() != "identity":
            raise _Wrong(COMPRESSED)
        r.stream = _Bounded(r.stream)

    with httpx.Client(verify=settings.verify_for(name), timeout=LIMIT_S,
                      headers={"Accept-Encoding": "identity"},
                      follow_redirects=False, event_hooks={"response": [bound]}) as client:
        return PROBES[name](client, settings)


# --- what happened, in words ---------------------------------------------------------

def _late() -> str:
    return (f"No complete answer within {LIMIT_S:g} seconds. Check the address and the port, and "
            "that no firewall between patchbay and the server blocks it.")


def _causes(e: BaseException | None) -> Iterator[BaseException]:
    while e is not None:
        yield e
        e = e.__cause__ or e.__context__


def _over_plain_http(e: BaseException) -> bool:
    """Whether `e` is httpx's, about a request over http://."""
    try:
        return e.request.url.scheme == "http"     # type: ignore[attr-defined]
    except (AttributeError, RuntimeError):      # not httpx's, or without a request
        return False


def _wants_https(response: httpx.Response) -> bool:
    """Whether a 400 says that plain HTTP reached an HTTPS port, as Tomcat,
    nginx, and Go each do in its body. UniFi's 400 for a wrong password
    doesn't."""
    try:
        said = response.text[:500]
    except httpx.StreamError:
        return False
    return "HTTPS" in said or "TLS" in said


def explain(name: str, e: BaseException, title: str) -> str:
    chain = list(_causes(e))
    # pyVmomi's are called vim.fault.InvalidLogin and so on
    kinds = {k.__name__.rpartition(".")[2] for c in chain for k in type(c).__mro__}
    ours = next((c for c in chain if isinstance(c, (_Wrong, unifi.Refused, limits.TooLarge,
                                                     limits.Compressed, BadCA))), None)
    if isinstance(ours, (_Wrong, unifi.Refused)) and name in SOURCES:    # a plugin's could say anything
        return str(ours)
    if isinstance(ours, limits.TooLarge):
        return TOO_MUCH
    if isinstance(ours, limits.Compressed):
        return VSPHERE_COMPRESSED if name in SOURCES else COMPRESSED
    if isinstance(ours, BadCA):
        return "patchbay can't use that CA file."
    if "FileNotFoundError" in kinds:
        return "patchbay can't find the CA file in PATCHBAY_TLS_VERIFY."
    if "MemoryError" in kinds:
        return TOO_MUCH
    # http:// to a port that takes HTTPS: the server hangs up, or says 400 (#700). Said, never
    # retried: a second try would send the credential again, somewhere nobody typed
    plain = any(_over_plain_http(c) for c in chain)
    if plain and kinds & {"ReadError", "WriteError", "RemoteProtocolError"}:
        return ("The server closed the connection without an answer. If that port takes HTTPS, "
                "start the address with https:// instead of http://.")
    answer = next((c for c in chain if isinstance(c, httpx.HTTPStatusError)), None)
    if answer is not None:
        code = answer.response.status_code
        if code == 400 and plain and _wants_https(answer.response):
            return ("The server answered with an error (HTTP 400). If that port takes HTTPS, "
                    "start the address with https:// instead of http://.")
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
    if isinstance(e, omada.UnknownSite):
        return "The controller has no site with that name."
    if isinstance(e, omada.MultipleSites):
        return ("The controller has more than one site. Enter the site name or ID "
                "on the Omada source.")
    if isinstance(e, omada.OmadaError):
        if e.code in omada._AUTH_ERRS:
            return ("The server answered, and refused the credential. Check it, "
                    "and what it has permission to read.")
        return f"A server answered, but not the way {title} does. Check the address."
    if "SSLCertVerificationError" in kinds or any(
            "CERTIFICATE_VERIFY_FAILED" in str(c) for c in chain):
        if name == "unifi":     # it signs its own unless someone changed that (#687)
            return ("patchbay doesn't trust the controller's certificate. Most controllers at "
                    "home sign their own: under Certificate check, pick off: accept any "
                    "certificate. Then nothing proves which server gets the password. To keep "
                    "the check, pick on, with a CA file, and enter the name that's in the "
                    "certificate.")
        return ("patchbay doesn't trust the server's certificate. Enter the name that's in the "
                "certificate, and under Certificate check, pick on, with a CA file, for the CA "
                "that signed it. If it is self-signed and you have no CA file, pick off: accept "
                "any certificate. Then nothing proves which server gets the credential.")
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


def check(name: str, settings: Settings, entry_point: str = "",
          title: str = "") -> tuple[bool, str]:
    """Whether the source answers, and a sentence about it. No limit on time.
    A plugin has an entry point, to load it alone, and its title comes along."""
    title = title or SOURCES[name].title
    what = None
    try:
        if name in SOURCES:
            what = _probe(name, settings)
        else:
            limits.for_a_test(LIMIT_S, BODY_MAX)
            load_one(entry_point, name).test_connection(settings)
    except PLUGIN_ERRORS as e:      # every failure is an answer, none is a crash
        return False, explain(name, e, title)
    return True, f"Connected. {title} answered{what or ''}."


# --- its own process --------------------------------------------------------------------

# what a plugin's process needs of this one's environment. The rest can hold
# the credentials of other sources, and of patchbay itself
_ENV = re.compile(r"PATH|HOME|USER|LANG|LC_.*|TZ|TMPDIR|TEMP|TMP|SYSTEMROOT|VIRTUAL_ENV|"
                  r"LD_LIBRARY_PATH|DYLD_.*|SSL_CERT_(FILE|DIR)|OPENSSL_.*|(HTTPS?|ALL|NO)_PROXY", re.IGNORECASE)


def _asked(name: str, settings: Settings) -> tuple[dict, dict[str, str], str]:
    """What the test's process gets: the source's own settings, its
    environment, and a plugin's entry point."""
    if name in SOURCES:
        fields = (*SOURCES[name].vars, *SOURCES[name].extra)
        return {f: vars(settings)[f] for f in fields}, dict(os.environ), ""
    mine = settings.plugins[name]
    return ({"plugins": {name: {"values": dict(mine.values), "secrets": mine.secrets}}},
            {k: v for k, v in os.environ.items() if _ENV.fullmatch(k)}
            | {"PATCHBAY_ENV": os.devnull},
            entry_point_of(name))


def run(name: str, settings: Settings) -> tuple[bool, str]:
    """`check` in a process that gets this one source, through a pipe: other
    users of the host can see a command line."""
    if not _running.acquire(blocking=False):
        raise Busy
    try:
        ask, env, entry_point = _asked(name, settings)
        ask["tls_verify"] = settings.tls_verify
        ask["source_verify"] = {k: v for k, v in settings.source_verify.items() if k == name}
        # this process's own path and -P: without them, Python would import what
        # it finds in the working directory first
        done = subprocess.run([sys.executable, "-P", "-m", "patchbay.source_check"],
                              env={**env, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))},
                              input=json.dumps(
                                  [name, ask, entry_point, sources.title(name)]).encode(),
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=LIMIT_S)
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
    try:
        name, ask, entry_point, title = json.load(sys.stdin)
    except (ValueError, TypeError):
        return
    # the answer goes where nothing that a plugin prints can
    answer = os.fdopen(os.dup(1), "w")
    os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
    ask["plugins"] = {n: Values(MappingProxyType(v["values"]), tuple(v["secrets"]))
                      for n, v in ask.get("plugins", {}).items()}
    blank = dict.fromkeys(f.name for f in dataclasses.fields(Settings))
    answer.write(json.dumps(check(name, Settings(**{**blank, **ask}), entry_point, title)))
    answer.flush()


if __name__ == "__main__":
    main()
