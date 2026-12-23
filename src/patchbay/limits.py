"""How long a data source may take to answer, and how much it may send (#237).

The libraries limit each step, such as the wait for the next piece of data,
not their sum, and nothing about size. A source that keeps sending a little
would hold up the polls of every source, and one that sends far too much would
use up the memory. Every request to a source goes through one of these:

- `poll_client`, for the collectors
- `page_client`, for what someone waits for: pages, graphs, snapshots, and the
  MCP tools
- `bound_tls`, for pyVmomi, which doesn't use httpx

An answer over a limit fails. It is never cut short: half a list would look
like removed devices.
"""

from __future__ import annotations

import contextlib
import io
import socket
import ssl
import threading
import time
import zlib
from typing import Any, Callable, Iterator

import httpx

from . import dns_fallback

ANSWER_S = 60.0             # one answer, during a poll
POLL_S = 600.0              # all of one source's answers, during a poll
POLL_MAX = 50_000_000       # bytes, uncompressed: a large MAC table is a few million
POLL_TOTAL = 100_000_000    # all of one source's answers: a collector keeps them until it writes
PAGE_MAX = 10_000_000


class TooSlow(httpx.ReadTimeout):
    """The answer isn't complete, and its time is up."""


class TooLarge(httpx.DecodingError):
    """The answer is larger than any that patchbay expects."""


class Compressed(httpx.DecodingError):
    """The answer is compressed in a way that patchbay didn't ask for."""


def _too_large(most: int) -> TooLarge:
    return TooLarge(f"the answer is larger than {most / 1e6:g} MB")


class Clock:
    """When the current answer, and everything from this source, must be done,
    and how much the source may send in all."""

    def __init__(self, answer_s: float | None, total_s: float | None,
                 total: int | None = None) -> None:
        self.total, self.got = total, 0
        self.answer_s, self.total_s = answer_s, total_s
        self.end = float("inf") if total_s is None else time.monotonic() + total_s
        self.why = ""
        self.until = self.end

    def start(self, answer_s: float | None = None) -> float:
        """A request is about to go out. Returns the seconds it has."""
        self.count(0)
        now, most = time.monotonic(), answer_s or self.answer_s or float("inf")
        if now + most < self.end:
            self.until, self.why = now + most, f"no complete answer within {most:g} seconds"
        else:
            self.until = self.end
            self.why = f"didn't finish within {(self.total_s or 0) / 60:g} minutes"
        return self.left()

    def left(self) -> float:
        """The seconds until the limit, or TooSlow."""
        left = self.until - time.monotonic()
        if left <= 0:
            raise TooSlow(self.why)
        return left

    def count(self, size: int) -> None:
        """The source sent this much more, uncompressed. TooLarge if it's too much."""
        self.got += size
        if self.total is not None and self.got > self.total:
            raise TooLarge(f"sent more than {self.total / 1e6:g} MB in all")


# --- httpx ----------------------------------------------------------------------

class _Watch:
    """Ends a client's request in time. httpx can't: its timeout starts over with
    each read. So a timer shuts the connection down, which ends the read that
    waits on it. A client sends one request at a time."""

    def __init__(self, clock: Clock, most: int,
                 scope: dns_fallback.Scope | None = None) -> None:
        self.clock, self.most = clock, most
        # the DNS fallback, for this client's own connections only (#307)
        self.scope, self.https, self.reach = scope, False, None
        self.lock = threading.Lock()
        self.timer: threading.Timer | None = None
        self.sock: Any = None           # of the latest connection, which httpx may reuse
        self.late = False

    def request(self, request: httpx.Request) -> None:
        self.done()
        timeout = request.extensions.get("timeout", {})
        left = self.clock.start(None if self.clock.answer_s else timeout.get("read"))
        # while it connects, there is nothing yet for the timer to shut down
        request.extensions["timeout"] = {**timeout, "connect": min(
            left, timeout.get("connect") or left)}
        request.extensions["trace"] = self.trace
        self.https = request.url.scheme == "https"
        timer = threading.Timer(left, lambda: self.stop(timer))
        timer.daemon = True
        with self.lock:
            self.timer, self.late = timer, False
        timer.start()

    def trace(self, event: str, info: dict[str, Any]) -> None:
        if event.endswith(".connect_tcp.started"):
            self.reach = dns_fallback.enter(self.scope, self.https)
            return
        if event.endswith((".connect_tcp.complete", ".connect_tcp.failed")):
            dns_fallback.leave(self.reach)
            self.reach = None
        if event.endswith((".connect_tcp.complete", ".start_tls.complete")):
            with self.lock:
                self.sock = info["return_value"].get_extra_info("socket")
                if self.late:
                    self.hang_up()
        elif event.endswith(".failed"):
            self.check()                # in place of the error that hanging up caused
            if event.endswith(("connect_tcp.failed", "start_tls.failed", "headers.failed")):
                self.done()

    def stop(self, timer: threading.Timer) -> None:
        with self.lock:
            if self.timer is timer:     # not one for an earlier request
                self.late = True
                self.hang_up()

    def hang_up(self) -> None:
        if self.sock is not None:
            with contextlib.suppress(OSError):
                # not SSLSocket's own, which a read in another thread wouldn't survive
                socket.socket.shutdown(self.sock, socket.SHUT_RDWR)

    def check(self) -> None:
        if self.late:
            raise TooSlow(self.clock.why)

    def done(self) -> None:
        with self.lock:
            if self.timer is not None:
                self.timer.cancel()
                self.timer = None

    def response(self, response: httpx.Response) -> None:
        if response.is_closed:          # a test's: it was never on the network
            return self.done()
        # others aren't compression, whatever the server means by them
        how = [e for e in (e.strip().lower() for e in
                           response.headers.get("content-encoding", "").split(","))
               if e in ("gzip", "deflate", "br", "zstd")]
        if how not in ([], ["gzip"]):
            self.done()
            raise Compressed("the answer is compressed in a way that patchbay didn't ask for")
        if how:     # _Body expands it: httpx would do so without a limit
            del response.headers["content-encoding"]
        response.stream = _Body(response.stream, self, bool(how))


class _Body(httpx.SyncByteStream):
    """An answer's body, expanded, within the limits."""

    def __init__(self, stream: Any, watch: _Watch, gzip: bool) -> None:
        self.stream, self.watch, self.gzip = stream, watch, gzip

    def __iter__(self) -> Iterator[bytes]:
        left, most = self.watch.most, self.watch.most
        unzip = zlib.decompressobj(zlib.MAX_WBITS | 16) if self.gzip else None
        got = False
        for chunk in self.stream:
            got = got or bool(chunk)
            ended = unzip is not None and unzip.eof     # read on, to reuse the connection
            if unzip is not None and not ended:
                try:
                    chunk = unzip.decompress(chunk, left + 1)
                except zlib.error as e:
                    raise httpx.DecodingError(f"the answer isn't valid gzip: {e}") from e
            left -= len(chunk)
            if left < 0:
                raise _too_large(most)
            self.watch.clock.count(len(chunk))
            if not ended:
                yield chunk
        # without a length, a connection that was shut down looks like the end
        self.watch.check()
        if unzip is not None and got and not unzip.eof:
            raise httpx.DecodingError("the answer ends too early")

    def close(self) -> None:
        self.watch.done()
        self.stream.close()


def _client(settings: Any, name: str, timeout: float | httpx.Timeout, clock: Clock,
            most: int, **more: Any) -> httpx.Client:
    watch = _Watch(clock, most, dns_fallback.scope_for(settings, name))
    return httpx.Client(
        verify=settings.verify_for(name), timeout=timeout,
        headers={"Accept-Encoding": "gzip", **more.pop("headers", {})},
        event_hooks={"request": [watch.request], "response": [watch.response]}, **more)


def poll_client(settings: Any, name: str, timeout: float) -> httpx.Client:
    """For the poll of source `name`. `timeout` is for each step. Use it in one
    thread: it watches one request at a time."""
    return _client(settings, name, timeout, Clock(ANSWER_S, POLL_S, POLL_TOTAL),
                   POLL_MAX)


def for_a_test(answer_s: float, most: int) -> None:
    """Hold every later poll_client of this process to these limits. Only the
    process that tests a plugin's connection calls it (source_check.py)."""
    global ANSWER_S, POLL_S, POLL_MAX, POLL_TOTAL
    ANSWER_S = POLL_S = answer_s
    POLL_MAX = POLL_TOTAL = most


def page_client(settings: Any, name: str, timeout: float | httpx.Timeout,
                **more: Any) -> httpx.Client:
    """For something that someone waits for. The read timeout is also the limit
    for the whole answer."""
    return _client(settings, name, timeout, Clock(None, None), PAGE_MAX, **more)


# --- pyVmomi --------------------------------------------------------------------

class _Headers(io.BufferedReader):
    """http.client reads a response's headers, and nothing of its body, with
    readline."""

    def readline(self, *args: Any) -> bytes:
        line = super().readline(*args)
        if b"content-encoding" in line.lower() \
                and line.lower().split() != [b"content-encoding:", b"identity"]:
            raise Compressed("the answer is compressed, which patchbay asked it not to be")
        return line


def bound_tls(context: ssl.SSLContext, most: int, clock: Clock | None = None,
              step_s: float = 30.0) -> ssl.SSLContext:
    """`context`, whose connections read at most `most` for each answer, within
    the limits on `clock`, and refuse a compressed one: pyVmomi has no limits,
    and would expand it."""
    class Socket(ssl.SSLSocket):
        size = 0

        def send(self, *args: Any) -> int:      # a request: the next answer starts
            self.size = 0
            if clock is not None:
                self.settimeout(min(step_s, clock.start()))
            return super().send(*args)

        def read(self, *args: Any) -> Any:
            if clock is not None:
                self.settimeout(min(step_s, clock.left()))
            try:
                got = super().read(*args)
            except TimeoutError:
                # the read's own timeout, or what was left on the clock
                if clock is not None and clock.until - time.monotonic() < 0.1:
                    raise TooSlow(clock.why) from None
                raise
            size = got if isinstance(got, int) else len(got)
            self.size += size
            if self.size > most:
                raise _too_large(most)
            if clock is not None:
                clock.count(size)
            return got

        def makefile(self, *args: Any, **kwargs: Any) -> Any:
            return _Headers(super().makefile(*args, **kwargs).detach())

    context.sslsocket_class = Socket
    return context
