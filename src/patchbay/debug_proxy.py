"""The stack file's `debug-proxy` service (#339): a forwarder that lets you
open the engines' own UIs from the Docker host while you troubleshoot.

It listens on two fixed ports and forwards each to one fixed engine on the
Compose network:

    8000 -> librenms:8000   the monitoring engine's UI
    8888 -> oxidized:8888   the config backup engine's REST API

Nothing about the targets is configurable, so the proxy can't be pointed
anywhere else. The stack file publishes both ports on `127.0.0.1` of the
host only, and only while the `debug` profile's service runs. The proxy is a
plain TCP pipe: it reads no request, adds no credential, and sees no patchbay
data, so it is no way around patchbay's sign-in (it opens the engines' own
pages, which have their own).
"""

from __future__ import annotations

import asyncio
import contextlib
import sys

# (listen port, engine host, engine port): the whole list
ROUTES: tuple[tuple[int, str, int], ...] = (
    (8000, "librenms", 8000),
    (8888, "oxidized", 8888),
)
CONNECT_TIMEOUT = 5.0
MAX_CONNECTIONS = 64            # per route; a debugging session needs a handful
_CHUNK = 65536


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


def _handler(host: str, port: int, slots: asyncio.Semaphore):
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if slots.locked():
            await _close(writer)
            return
        async with slots:
            try:
                up_reader, up_writer = await asyncio.wait_for(
                    asyncio.open_connection(host, port), CONNECT_TIMEOUT)
            except (OSError, asyncio.TimeoutError) as e:
                print(f"debug-proxy: can't reach {host}:{port}: {e or 'timed out'}",
                      file=sys.stderr, flush=True)
                await _close(writer)
                return
            try:
                await asyncio.gather(_pipe(reader, up_writer), _pipe(up_reader, writer))
            finally:
                await _close(up_writer)
                await _close(writer)
    return handle


async def serve(routes=ROUTES, bind: str = "0.0.0.0") -> None:
    servers = [await asyncio.start_server(
        _handler(host, port, asyncio.Semaphore(MAX_CONNECTIONS)), bind, listen)
        for listen, host, port in routes]
    for listen, host, port in routes:
        print(f"debug-proxy: :{listen} -> {host}:{port}", flush=True)
    await asyncio.gather(*(s.serve_forever() for s in servers))


def run() -> int:
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass
    return 0
