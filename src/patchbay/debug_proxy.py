"""The stack file's `debug-proxy` service (#339): a forwarder that lets you
open the monitoring engine's own UI from the Docker host while you
troubleshoot.

It listens on one fixed port and forwards it to one fixed engine on the
Compose network:

    8000 -> librenms:8000   the monitoring engine's UI

The config backup engine has no listener to forward to (#357): when
patchbay writes its config, Oxidized's web API, which has no
authentication, is off, and patchbay reads the engine's files instead.

Nothing about the target is configurable, so the proxy can't be pointed
anywhere else. The stack file publishes the port on `127.0.0.1` of the
host only, and only while the `debug` profile's service runs. The proxy sees
no patchbay data, so it is no way around patchbay's sign-in. LibreNMS has its
own login.

A loopback port isn't private on every engine: before Docker Engine 28, a
host on the same network segment as the Docker host can reach a port that
Docker publishes on 127.0.0.1, and send it any Host header it likes. So the
proxy forwards nothing without a password: HTTP Basic, user `debug`, with a
password drawn from `secrets` at each start and printed once to the proxy's
own log (`docker compose logs debug-proxy`). It is compared in constant time
and removed from the request before it goes on (the engine uses its own
session cookie or token, never this header).

Before the password, the proxy guards the browser against DNS rebinding: a
page that you open can make its own host name resolve to 127.0.0.1 and then
read the engine through the published port. A browser sends that page's
host name in the Host header, so the proxy forwards nothing unless Host is
exactly `localhost`, `127.0.0.1`, or `[::1]` with the port the connection
came in on (421 otherwise). It refuses a request that the browser marks as
cross-site (403), and a head that parses two ways (400).

Each connection carries one request: the proxy reads and checks its head,
forwards it with `Connection: close` and exactly the body its Content-Length
names, relays the answer, and closes. Every request a browser or a program
sends is checked, not only a connection's first. The proxy stops by itself
after `LIFETIME` seconds, so a forgotten proxy doesn't stay open.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hmac
import re
import secrets
import signal
import sys
import time

# (listen port, engine host, engine port): the whole list
ROUTES: tuple[tuple[int, str, int], ...] = (
    (8000, "librenms", 8000),
)
USER = "debug"
BIND = "0.0.0.0"                # inside the container; the stack file publishes on 127.0.0.1
CONNECT_TIMEOUT = 5.0
HEAD_TIMEOUT = 10.0             # for a request's head to arrive
IDLE_TIMEOUT = 300.0            # a body or an answer that stops moving this long ends
MAX_HEAD = 32768               # localhost cookies of every local service come along
MAX_PENDING = 128               # per route: connections whose head isn't checked yet
MAX_CONNECTIONS = 64            # per route: requests forwarded at once
LIFETIME = 2 * 60 * 60          # seconds; restart: "no" keeps it stopped after that
LOG_EVERY = 10.0                # seconds between two notes of the same refusal
LINGER = 2.0                    # seconds to read and drop what a client still sends
_CHUNK = 65536
_NAMES = ("localhost", "127.0.0.1", "[::1]")

# the proxy's own credential and the hop-by-hop headers: never forwarded. The
# proxy sends its own `Connection: close`.
_DROP = frozenset({"authorization", "proxy-authorization", "connection", "keep-alive",
                   "proxy-connection", "upgrade", "te"})

# a bare LF or CR, or a NUL: the engines may read a line end where this check
# doesn't, so such a head is refused rather than parsed
_ODD_BYTES = re.compile(rb"(?<!\r)\n|\r(?!\n)|\x00")

_REASONS = {400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
            411: "Length Required", 421: "Misdirected Request",
            431: "Request Header Fields Too Large", 502: "Bad Gateway",
            503: "Service Unavailable"}


class Refused(Exception):
    def __init__(self, status: int):
        super().__init__(status)
        self.status = status


def allowed_hosts(port: int) -> set[str]:
    return {f"{n}:{port}" for n in _NAMES}


def new_password() -> str:
    """About 128 random bits, in characters that a terminal copies whole."""
    return secrets.token_urlsafe(16)


def _authorized(values: list[str], expected: bytes) -> bool:
    if len(values) != 1:
        return False
    scheme, _, token = values[0].strip().partition(" ")
    if scheme.lower() != "basic":
        return False
    try:
        got = base64.b64decode(token.strip(), validate=True)
    except (binascii.Error, ValueError):
        return False
    return hmac.compare_digest(got, expected)


def screen(head: bytes, port: int, expected: bytes) -> tuple[bytes, int]:
    """Check a request head that arrived on `port`; return the head to forward
    and the length of the body that follows it, or raise Refused with the
    status to answer.

    400: not an HTTP request head, a bare LF or CR, a request target that
    isn't a path, or a body length that can be read two ways. 411: a chunked
    body. 421: not exactly one Host, or a Host that doesn't name this
    listener on the loopback address. 403: the browser says the request comes
    from another site (`Sec-Fetch-Site` other than `same-origin` or `none`, or
    an `Origin` that isn't this listener). 401: no `Authorization: Basic`
    with `expected` (`user:password`).

    The checks that protect the browser come before the password, so a
    rebound page gets a 421, not a sign-in prompt under its own name."""
    if _ODD_BYTES.search(head):
        raise Refused(400)
    lines = head.decode("latin-1").split("\r\n")
    request = lines[0].split(" ")
    if (len(request) != 3 or not request[2].startswith("HTTP/")
            or not (request[1].startswith("/") or request[1] == "*")):
        raise Refused(400)
    seen: dict[str, list[str]] = {}
    keep: list[str] = [lines[0]]
    for line in lines[1:]:
        if not line:
            break
        name, sep, value = line.partition(":")
        if not sep or name != name.strip() or not name:
            raise Refused(400)
        seen.setdefault(name.lower(), []).append(value.strip())
        if name.lower() not in _DROP:
            keep.append(line)
    lengths = seen.get("content-length", [])
    if len(lengths) > 1 or (lengths and not re.fullmatch(r"[0-9]{1,15}", lengths[0])):
        raise Refused(400)
    hosts = [v.lower() for v in seen.get("host", [])]
    if len(hosts) != 1 or hosts[0] not in allowed_hosts(port):
        raise Refused(421)
    if any(v.lower() not in ("same-origin", "none") for v in seen.get("sec-fetch-site", [])):
        raise Refused(403)
    if any(v.lower() not in {f"http://{h}" for h in allowed_hosts(port)}
           for v in seen.get("origin", [])):
        raise Refused(403)
    if not _authorized(seen.get("authorization", []), expected):
        raise Refused(401)
    if "transfer-encoding" in seen:
        raise Refused(411)
    keep.append("Connection: close")
    return ("\r\n".join(keep) + "\r\n\r\n").encode("latin-1"), int(lengths[0]) if lengths else 0


class _Notes:
    """Refusals go to the log at most once per LOG_EVERY seconds per kind, so
    a host that hammers the port can't fill the Docker host's disk."""

    def __init__(self) -> None:
        self._last: dict[tuple[int, int], float] = {}
        self._count: dict[tuple[int, int], int] = {}

    def refused(self, listen: int, status: int) -> None:
        key = (listen, status)
        self._count[key] = self._count.get(key, 0) + 1
        now = time.monotonic()
        if key in self._last and now - self._last[key] < LOG_EVERY:
            return
        n = self._count.pop(key)
        self._last[key] = now
        what = "a request" if n == 1 else f"{n} requests"
        print(f"debug-proxy: refused {what} on :{listen} ({status})",
              file=sys.stderr, flush=True)


async def _read_head(reader: asyncio.StreamReader) -> bytes | None:
    """Everything up to and including the blank line, across reads; None when
    the client closes first or sends too slowly. A head over MAX_HEAD raises
    Refused(431)."""
    try:
        return await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT)
    except asyncio.LimitOverrunError:
        raise Refused(431) from None
    except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError, OSError):
        return None


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                length: int | None) -> None:
    """`length` bytes (or, with None, everything until the end); raises when
    either side fails or nothing moves for IDLE_TIMEOUT, and when the reader
    ends before `length`."""
    left = length
    while left is None or left > 0:
        data = await asyncio.wait_for(
            reader.read(_CHUNK if left is None else min(_CHUNK, left)), IDLE_TIMEOUT)
        if not data:
            if left:
                raise ConnectionError("the client closed before the end of its body")
            return
        writer.write(data)
        await asyncio.wait_for(writer.drain(), IDLE_TIMEOUT)
        if left is not None:
            left -= len(data)


async def _relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                 up_reader: asyncio.StreamReader, up_writer: asyncio.StreamWriter,
                 length: int) -> None:
    """The body up, the answer down. The answer's end, or a failure on either
    side, ends both; a body that arrives whole waits for the answer."""
    body = asyncio.ensure_future(_copy(reader, up_writer, length))
    answer = asyncio.ensure_future(_copy(up_reader, writer, None))
    try:
        done, _ = await asyncio.wait({body, answer}, return_when=asyncio.FIRST_COMPLETED)
        if answer not in done and body.exception() is None:
            await answer
    except (ConnectionError, OSError, asyncio.TimeoutError):
        pass
    finally:
        for t in (body, answer):
            t.cancel()
        await asyncio.gather(body, answer, return_exceptions=True)


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()


async def _linger(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """End our side, then read and drop what the client still sends, for at
    most LINGER seconds: closing with unread bytes resets the connection, and
    a reset can reach the client before the answer it hasn't read yet (a 401
    to a POST, say)."""
    loop = asyncio.get_running_loop()
    end = loop.time() + LINGER
    with contextlib.suppress(Exception):
        if writer.can_write_eof():
            writer.write_eof()
        while (left := end - loop.time()) > 0:
            if not await asyncio.wait_for(reader.read(_CHUNK), left):
                break


async def _answer(writer: asyncio.StreamWriter, status: int, listen: int) -> None:
    extra = ""
    if status == 401:
        text = (f"debug-proxy: sign in as {USER} with the password on the last "
                "\"sign in\" line of `docker compose logs debug-proxy`; it is new at "
                "each start\n")
        extra = 'WWW-Authenticate: Basic realm="patchbay debug-proxy", charset="UTF-8"\r\n'
    elif status == 431:
        text = ("debug-proxy: the request's headers are too long; clear this "
                "site's cookies and try again\n")
    elif status == 411:
        text = "debug-proxy: send the body with a Content-Length, not chunked\n"
    elif status == 502:
        text = "debug-proxy: the engine isn't answering; see `docker compose ps`\n"
    elif status == 503:
        text = "debug-proxy: too many connections at once; try again\n"
    else:
        text = (f"debug-proxy: open this page as http://localhost:{listen}/ "
                f"or http://127.0.0.1:{listen}/\n")
    body = text.encode()
    with contextlib.suppress(Exception):
        writer.write((f"HTTP/1.1 {status} {_REASONS[status]}\r\n{extra}"
                      f"Content-Type: text/plain; charset=utf-8\r\n"
                      f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
                      ).encode() + body)
        await asyncio.wait_for(writer.drain(), CONNECT_TIMEOUT)


def _handler(listen: int, host: str, port: int, expected: bytes, notes: _Notes):
    # A connection holds a pending place only while its head arrives, and a
    # forwarding slot only once its head passed every check, so connections
    # that never send a head can't take the slots of signed-in requests.
    pending = asyncio.Semaphore(MAX_PENDING)
    slots = asyncio.Semaphore(MAX_CONNECTIONS)

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        answered = False
        try:
            if pending.locked():
                return
            refused = None
            async with pending:
                try:
                    head = await _read_head(reader)
                    if head is None:
                        return
                    forward, length = screen(head, listen, expected)
                except Refused as r:
                    refused = r.status
            # answered outside the pending place, so a refused client that
            # lingers doesn't keep another from sending its head
            answered = True
            if refused:
                notes.refused(listen, refused)
                await _answer(writer, refused, listen)
                return
            if slots.locked():
                await _answer(writer, 503, listen)
                return
            async with slots:
                try:
                    up_reader, up_writer = await asyncio.wait_for(
                        asyncio.open_connection(host, port), CONNECT_TIMEOUT)
                except (OSError, asyncio.TimeoutError) as e:
                    print(f"debug-proxy: can't reach {host}:{port}: {str(e) or 'timed out'}",
                          file=sys.stderr, flush=True)
                    await _answer(writer, 502, listen)
                    return
                try:
                    up_writer.write(forward)
                    await asyncio.wait_for(up_writer.drain(), IDLE_TIMEOUT)
                    await _relay(reader, writer, up_reader, up_writer, length)
                except (ConnectionError, OSError, asyncio.TimeoutError):
                    pass
                finally:
                    await _close(up_writer)
        finally:
            if answered:
                await _linger(reader, writer)
            await _close(writer)
    return handle


async def serve(routes=None, bind: str | None = None, lifetime: float | None = LIFETIME,
                password: str | None = None) -> None:
    routes = ROUTES if routes is None else routes
    bind = BIND if bind is None else bind
    if password is None:
        password = new_password()
    expected = f"{USER}:{password}".encode()
    notes = _Notes()
    servers = [await asyncio.start_server(
        _handler(listen, host, port, expected, notes), bind, listen, limit=MAX_HEAD)
        for listen, host, port in routes]
    for listen, host, port in routes:
        print(f"debug-proxy: :{listen} -> {host}:{port}", flush=True)
    print(f"debug-proxy: sign in as user {USER} with password {password} "
          "(a new password at each start)", flush=True)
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
