"""`patchbay healthcheck`: what the image's HEALTHCHECK runs (#329).

One image runs two services. The web service listens and answers /healthz;
the poller has no listener. The check works out which one this container
runs from the process list (the command line is what differs, and it is
true however the container was started), then asks the web service's own
/healthz on the port and with the scheme it was started with. In the
poller container it passes without a request: /healthz reports the
poller's liveness, and a container that has no listener must not be called
unhealthy for that. Standard library only, so the image needs no curl."""

from __future__ import annotations

import os
import ssl
import sys
import urllib.error
import urllib.request

from .config import load_settings

DEFAULT_PORT = 8080
WILDCARD_HOSTS = {"", "0.0.0.0", "::", "[::]"}
TIMEOUT_S = 5


def commands(proc: str = "/proc") -> list[list[str]]:
    """The `patchbay <subcommand> ...` command lines running here: the words
    from `patchbay` (or `-m patchbay`) on. Linux only; elsewhere, none."""
    found: list[list[str]] = []
    try:
        pids = sorted(p for p in os.listdir(proc) if p.isdigit())
    except OSError:
        return found
    for pid in pids:
        try:
            with open(f"{proc}/{pid}/cmdline", "rb") as f:
                argv = f.read().decode("utf-8", "replace").split("\0")[:-1]
        except OSError:
            continue        # it exited, or isn't ours to read
        for i, word in enumerate(argv[:-1]):
            if os.path.basename(word) == "patchbay" and not argv[i + 1].startswith("-"):
                found.append(argv[i + 1:])
                break
    return found


def role(cmds: list[list[str]]) -> tuple[str, list[str]]:
    """("web", its words), ("poller", ...), or ("", []) for neither."""
    for want in ("web", "poller"):
        for words in cmds:
            if words[0] == want:
                return want, words
    return "", []


def listen_address(words: list[str]) -> tuple[str, int]:
    """The host and port `patchbay web` was given, as a client reaches them:
    a wildcard bind is reached by loopback."""
    host, port = "0.0.0.0", DEFAULT_PORT
    rest = iter(words[1:])
    for w in rest:
        name, eq, value = w.partition("=")
        if name not in ("--host", "--port"):
            continue
        if not eq:
            value = next(rest, "")
        if name == "--host":
            host = value
        else:
            try:
                port = int(value)
            except ValueError:
                pass
    if host in WILDCARD_HOSTS:
        host = "127.0.0.1"
    elif ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return host, port


def check(cmds: list[list[str]], tls_mode: str) -> tuple[bool, str]:
    """(healthy, why). A container whose command isn't `patchbay web` or
    `patchbay poller` (a shell wrapper, a custom entry) passes: this check
    has nothing it can ask, and a new way to fail would be a new way to be
    wrong. Give such a container a `healthcheck:` of its own."""
    kind, words = role(cmds)
    if kind != "web":
        return True, f"{kind or 'no web service'}: nothing listens here"
    host, port = listen_address(words)
    scheme = "https" if tls_mode == "direct" else "http"
    url = f"{scheme}://{host}:{port}/healthz"
    context = None
    if scheme == "https":
        # the loopback check asks this process and no one else, and the
        # certificate is for the name people use, so it can't match
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    # PATCHBAY_ALLOWED_HOSTS always allows loopback names, so send one even
    # when the service is bound to another address
    request = urllib.request.Request(url, headers={"Host": f"127.0.0.1:{port}"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S, context=context):
            return True, f"{url}: ok"
    except urllib.error.HTTPError as e:     # a 503 is the poller's silence
        return False, f"{url}: HTTP {e.code}"
    except (OSError, ValueError) as e:
        return False, f"{url}: {e}"


def run() -> int:
    healthy, why = check(commands(), load_settings(read_db=False).tls_mode)
    print(why, file=sys.stdout if healthy else sys.stderr)
    return 0 if healthy else 1
