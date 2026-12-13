"""The stack file's `debug-proxy` service (#339): a forwarder that lets you
open the engines' own UIs from the Docker host while you troubleshoot.

It listens on two fixed ports and forwards each to one fixed engine on the
Compose network:

    8000 -> librenms:8000   the monitoring engine's UI
    8888 -> oxidized:8888   the config backup engine's REST API

Nothing about the targets is configurable, so the proxy can't be pointed
anywhere else. The stack file publishes both ports on `127.0.0.1` of the
host only, and only while the `debug` profile's service runs. The proxy adds
no credential and sees no patchbay data, so it is no way around patchbay's
sign-in. LibreNMS has its own login; Oxidized's web API has none.

Because Oxidized has no sign-in, the proxy guards against DNS rebinding: a
page that you open in a browser can make its own host name resolve to
127.0.0.1 and then read the engines through the published port. A browser
sends that page's host name in the Host header, so the proxy reads the head
of the first request on each connection (a browser opens a new connection for
each host name, so the first is the one that matters) and forwards nothing
unless Host is exactly `localhost`, `127.0.0.1`, or `[::1]` with the port
the connection came in on (421 otherwise). It also refuses a request that the
browser marks as cross-site (403), and a head that parses two ways (400). It also stops by itself after `LIFETIME` seconds, so
a forgotten proxy doesn't stay open.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import signal
import sys

# (listen port, engine host, engine port): the whole list
ROUTES: tuple[tuple[int, str, int], ...] = (
    (8000, "librenms", 8000),
    (8888, "oxidized", 8888),
)
CONNECT_TIMEOUT = 5.0
HEAD_TIMEOUT = 10.0             # for the first request's head to arrive
MAX_HEAD = 16384
MAX_CONNECTIONS = 64            # per route; a debugging session needs a handful
LIFETIME = 2 * 60 * 60          # seconds; restart: "no" keeps it stopped after that
_CHUNK = 65536
_NAMES = ("localhost", "127.0.0.1", "[::1]")


# a bare LF or CR, or a NUL: the engines may read a line end where this check
# doesn't, so such a head is refused rather than parsed
_ODD_BYTES = re.compile(rb"(?<!\r)\n|\r(?!\n)|\x00")


def allowed_hosts(port: int) -> set[str]:
    return {f"{n}:{port}" for n in _NAMES}


def check_head(head: bytes, port: int) -> int | None:
    """None when the head is one the proxy forwards; else the status to
    answer. 400: not an HTTP request head, a bare LF or CR, or a request
    target that isn't a path. 421: not exactly one Host header, or a Host
    that doesn't name this listener on the loopback address. 403: the
    browser says the request comes from another site (`Sec-Fetch-Site`
    other than `same-origin` or `none`, or an `Origin` that isn't this
    listener), which no page of yours should send to a debugging port."""
    if _ODD_BYTES.search(head):
        return 400
    lines = head.decode("latin-1").split("\r\n")
    request = lines[0].split(" ")
    if (len(request) != 3 or not request[2].startswith("HTTP/")
            or not (request[1].startswith("/") or request[1] == "*")):
        return 400
    seen: dict[str, list[str]] = {}
    for line in lines[1:]:
        if not line:
            break
        name, sep, value = line.partition(":")
        if not sep or name != name.strip() or not name:
            return 400
        seen.setdefault(name.lower(), []).append(value.strip().lower())
    hosts = seen.get("host", [])
    if len(hosts) != 1 or hosts[0] not in allowed_hosts(port):
        return 421
    if any(v not in ("same-origin", "none") for v in seen.get("sec-fetch-site", [])):
        return 403
    if any(v not in {f"http://{h}" for h in allowed_hosts(port)}
           for v in seen.get("origin", [])):
        return 403
    return None


async def _read_head(reader: asyncio.StreamReader) -> bytes | None:
    """Everything up to and including the blank line, across reads; None when
    the client closes first, or sends too much or too slowly."""
    try:
        return await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT)
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError,
            asyncio.TimeoutError, ConnectionError, OSError):
        return None


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(_CHUNK):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        with contextlib.suppress(Exception):
            if writer.can_write_eof():
                writer.write_eof()


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()


def _handler(listen: int, host: str, port: int, slots: asyncio.Semaphore):
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if slots.locked():
            await _close(writer)
            return
        async with slots:
            head = await _read_head(reader)
            if head is None:
                await _close(writer)
                return
            refused = check_head(head, listen)
            if refused:
                print(f"debug-proxy: refused a request on :{listen} ({refused})",
                      file=sys.stderr, flush=True)
                reason = {400: "Bad Request", 403: "Forbidden"}.get(refused, "Misdirected Request")
                body = (f"debug-proxy: open this page as http://localhost:{listen}/ "
                        f"or http://127.0.0.1:{listen}/\n").encode()
                with contextlib.suppress(Exception):
                    writer.write((f"HTTP/1.1 {refused} {reason}\r\nContent-Type: text/plain\r\n"
                                  f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
                                  ).encode() + body)
                    await writer.drain()
                await _close(writer)
                return
            try:
                up_reader, up_writer = await asyncio.wait_for(
                    asyncio.open_connection(host, port), CONNECT_TIMEOUT)
            except (OSError, asyncio.TimeoutError) as e:
                print(f"debug-proxy: can't reach {host}:{port}: {e or 'timed out'}",
                      file=sys.stderr, flush=True)
                await _close(writer)
                return
            try:
                up_writer.write(head)
                await up_writer.drain()
                await asyncio.gather(_pipe(reader, up_writer), _pipe(up_reader, writer))
            except (ConnectionError, OSError):
                pass
            finally:
                await _close(up_writer)
                await _close(writer)
    return handle


async def serve(routes=ROUTES, bind: str = "0.0.0.0", lifetime: float | None = LIFETIME) -> None:
    servers = [await asyncio.start_server(
        _handler(listen, host, port, asyncio.Semaphore(MAX_CONNECTIONS)), bind, listen,
        limit=MAX_HEAD)
        for listen, host, port in routes]
    for listen, host, port in routes:
        print(f"debug-proxy: :{listen} -> {host}:{port}", flush=True)
    try:
        await asyncio.wait_for(
            asyncio.gather(*(s.serve_forever() for s in servers)), lifetime)
    except asyncio.TimeoutError:
        print("debug-proxy: stopping after its time limit; open it again if you "
              "still need it", flush=True)
    finally:
        for s in servers:
            s.close()


def run() -> int:
    """PID 1 in its container ignores SIGTERM unless something handles it, so
    `docker compose rm -sf` would wait out the kill timeout."""
    async def main() -> None:
        task = asyncio.ensure_future(serve())
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, task.cancel)
        with contextlib.suppress(asyncio.CancelledError):
            await task
    asyncio.run(main())
    return 0
