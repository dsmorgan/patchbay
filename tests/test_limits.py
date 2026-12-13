"""How long a source may take and how much it may send (#237), against servers
of this test's own."""

import gzip
import json
import socket
import threading
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from patchbay import config_view, limits, poll
from patchbay import db as pdb
from patchbay.collectors import available
from patchbay.config import load_settings
from tests.test_settings import client, path  # noqa: F401
from tests.test_sources import DRIPS, OK, drip, serve_raw, stub, tls, vcenter  # noqa: F401

DRIPS = {**DRIPS, "until it hangs up": drip(OK + b"\r\n", b" ")}
del DRIPS["silence"]


class Checks:
    """The one thing that a client needs from the settings."""
    def verify_for(self, name):
        return False


def polls():
    return limits.poll_client(Checks(), "librenms", timeout=20)


def sends(*answers):
    """A server that gives these answers on each connection, in turn, and the
    connections it had."""
    had = []

    def answer(s):
        had.append(s)
        s.sendall(answers[(len(had) - 1) % len(answers)])
    return f"http://127.0.0.1:{serve_raw(answer)}", had


def body(data, *headers):
    return b"".join((OK, *(h + b"\r\n" for h in headers),
                     b"Content-Length: %d\r\n\r\n" % len(data), data))


# --- time -----------------------------------------------------------------------

@pytest.mark.parametrize("secure", [False, True])
@pytest.mark.parametrize("how", DRIPS)
def test_an_answer_that_trickles_ends_in_time(path, monkeypatch, how, secure):
    monkeypatch.setattr(limits, "ANSWER_S", 0.5)
    port = serve_raw(DRIPS[how], tls(path) if secure else None)
    began = time.monotonic()
    with polls() as c, pytest.raises(limits.TooSlow, match="no complete answer within 0.5 seconds"):
        c.get(f"http{'s' * secure}://127.0.0.1:{port}")
    assert 0.4 < time.monotonic() - began < 3


def test_a_pages_timeout_is_for_the_whole_answer():
    with limits.page_client(Checks(), "oxidized", timeout=20) as c:
        c.timeout = httpx.Timeout(0.5, connect=3.0)     # as the pages set it
        with pytest.raises(limits.TooSlow, match="within 0.5 seconds"):
            c.get(f"http://127.0.0.1:{serve_raw(DRIPS['body'])}")


def test_many_slow_answers_end_in_time_too(monkeypatch):
    monkeypatch.setattr(limits, "POLL_S", 0.6)

    def slow(s):
        time.sleep(0.1)
        s.sendall(body(b"[]"))
    url, n = f"http://127.0.0.1:{serve_raw(slow)}", 0
    with polls() as c:
        with pytest.raises(limits.TooSlow, match="didn't finish within 0.01 minutes"):
            while n < 50:
                c.get(url)
                n += 1
        with pytest.raises(limits.TooSlow):     # and nothing more is sent
            c.get(url)
    assert 1 < n < 7


def test_one_late_answer_leaves_the_next_alone(monkeypatch):
    """The timer of one request must not end another, on the same connection or
    a new one."""
    monkeypatch.setattr(limits, "ANSWER_S", 0.4)
    url, had = sends(body(b"[1]"))
    with polls() as c:
        for _ in range(4):
            assert c.get(url).json() == [1]
            time.sleep(0.15)                    # past the first one's limit
        assert len(set(had)) == 1               # one connection did them all
        with pytest.raises(limits.TooSlow):
            c.get(f"http://127.0.0.1:{serve_raw(DRIPS['body'])}")
        assert c.get(url).json() == [1]
        with pytest.raises(httpx.ConnectError):
            c.get("http://127.0.0.1:9")
        time.sleep(0.5)
        assert c.get(url).json() == [1]
    assert not [t for t in threading.enumerate() if isinstance(t, threading.Timer)
                and not t.finished.is_set()]


# --- size -----------------------------------------------------------------------

def test_an_answer_over_the_limit_fails_whole(monkeypatch):
    monkeypatch.setattr(limits, "POLL_MAX", 1000)
    with polls() as c:
        for size, fits in ((1000, True), (1001, False)):
            data = b"x" * size
            for answer in (body(data), OK + b"\r\n" + data,
                           body(gzip.compress(data), b"Content-Encoding: gzip")):
                def once(s, answer=answer):
                    s.sendall(answer)
                    s.shutdown(socket.SHUT_RDWR)
                url = f"http://127.0.0.1:{serve_raw(once)}"
                if fits:
                    assert c.get(url).content == data
                else:
                    with pytest.raises(limits.TooLarge, match="larger than 0.001 MB"):
                        c.get(url)


def test_many_answers_that_fit_have_a_limit_together(monkeypatch):
    """Each was within the limit, and a collector keeps them all."""
    monkeypatch.setattr(limits, "POLL_MAX", 1000)
    monkeypatch.setattr(limits, "POLL_TOTAL", 3000)
    data = b"x" * 1000
    for answer in (body(data), body(gzip.compress(data), b"Content-Encoding: gzip")):
        url, had = sends(answer)
        with polls() as c:
            for _ in range(3):
                assert c.get(url).content == data
            for _ in range(2):
                with pytest.raises(limits.TooLarge, match="more than 0.003 MB in all"):
                    c.get(url)
            assert len(had) == 4        # the last one wasn't sent
        with polls() as c:              # the next poll starts over
            assert c.get(url).content == data


def test_a_compressed_answer_is_expanded_only_to_the_limit(monkeypatch):
    monkeypatch.setattr(limits, "POLL_MAX", 1_000_000)
    bomb = gzip.compress(b" " * 100_000_000)
    url, _ = sends(body(bomb, b"Content-Encoding: gzip"))
    tracemalloc.start()
    try:
        with polls() as c, pytest.raises(limits.TooLarge):
            c.get(url)
        assert tracemalloc.get_traced_memory()[1] < 5_000_000
    finally:
        tracemalloc.stop()


def test_compressed_answers_read_as_before():
    data = json.dumps(list(range(50_000))).encode()
    url, had = sends(body(gzip.compress(data), b"Content-Encoding: GZip"))
    with polls() as c:
        for _ in range(3):
            assert c.get(url).json()[-1] == 49_999
    assert len(set(had)) == 1       # read to its end, so the connection is reused
    # not a compression: some servers put the character set there
    with polls() as c:
        assert c.get(sends(body(b"[1]", b"Content-Encoding: UTF-8"))[0]).json() == [1]
        assert c.get(sends(body(b"", b"Content-Encoding: gzip"))[0]).content == b""


@pytest.mark.parametrize("answer, error", [
    (body(gzip.compress(gzip.compress(b"[]")), b"Content-Encoding: gzip, gzip"), limits.Compressed),
    (body(b"x", b"Content-Encoding: br"), limits.Compressed),
    (body(gzip.compress(b"hostname sw1\n" * 1000)[:-20], b"Content-Encoding: gzip"),
     httpx.DecodingError),
    (body(b"not gzip", b"Content-Encoding: gzip"), httpx.DecodingError),
])
def test_an_answer_that_cant_be_expanded_fails(answer, error):
    with polls() as c, pytest.raises(error):
        c.get(sends(answer)[0])


# --- a poll ---------------------------------------------------------------------

def run(db_path):
    report = poll.Report()
    with pdb.connect(db_path) as conn:
        pdb.init(conn)
        settings = load_settings()
        cycle = poll.run_cycle(conn, settings, available(settings), report,
                               configured=list(available(settings)), full=True)
        return cycle, report.lines, [tuple(r) for r in conn.execute(
            "SELECT name, status FROM devices")]


@pytest.mark.parametrize("bad, says", [
    (DRIPS["body"], "no complete answer within 1 seconds"),
    (lambda s: s.sendall(body(b"[" + b" " * 300_000 + b"]")), "larger than 0.2 MB"),
    (lambda s: s.sendall(body(gzip.compress(b"[" + b" " * 300_000 + b"]"),
                              b"Content-Encoding: gzip")), "larger than 0.2 MB"),
])
def test_one_bad_source_fails_alone_and_keeps_its_data(clean_env, path, monkeypatch, bad, says):
    monkeypatch.setattr(limits, "ANSWER_S", 1.0)
    monkeypatch.setattr(limits, "POLL_MAX", 200_000)
    now = {"answer": lambda s: s.sendall(body(json.dumps({"devices": [
        {"device_id": 1, "hostname": "sw1", "status": 1, "os": "ios"}], "ports": [],
        "links": [], "vlans": [], "ports_fdb": []}).encode()))}
    ipam = []

    def phpipam(s):
        ipam.append(s)
        s.sendall(body(json.dumps({"success": True, "data": []}).encode()))
    clean_env.setenv("LIBRENMS_URL", f"http://127.0.0.1:{serve_raw(lambda s: now['answer'](s))}")
    clean_env.setenv("LIBRENMS_TOKEN", "t")
    clean_env.setenv("IPAM_URL", f"http://127.0.0.1:{serve_raw(phpipam)}/api")
    clean_env.setenv("IPAM_APP_ID", "app")
    clean_env.setenv("IPAM_TOKEN", "t")
    cycle, lines, devices = run(path)
    assert cycle.ok and devices == [("sw1", "up")], lines

    ran = []
    real = poll.alerting.run
    monkeypatch.setattr(poll.alerting, "run", lambda *a: ran.append(1) or real(*a))
    now["answer"], before, began = bad, len(ipam), time.monotonic()
    cycle, lines, devices = run(path)
    assert time.monotonic() - began < 5 and not cycle.ok and cycle.ran
    assert [line[:16] for line in lines if line.startswith("[fail]")] == ["[fail] librenms:"]
    assert any(says in line for line in lines), lines
    assert any(line.startswith("[ok]   phpipam") for line in lines) and len(ipam) > before
    assert any(line.startswith("[ok]   normalize") for line in lines) and ran
    assert devices == [("sw1", "up")]


# --- vSphere --------------------------------------------------------------------

def vsphere(clean_env, host):
    clean_env.setenv("VSPHERE_HOST", host)
    clean_env.setenv("VSPHERE_USER", "u")
    clean_env.setenv("VSPHERE_PASS", "p")
    clean_env.setenv("PATCHBAY_TLS_VERIFY", "false")
    settings = load_settings()
    return available(settings)["vsphere"], settings


@pytest.mark.parametrize("how", [h for h in DRIPS if h != "hints"])  # http.client takes it for the answer
@pytest.mark.parametrize("limit", ["ANSWER_S", "POLL_S"])
def test_a_vcenter_that_trickles_ends_in_time(clean_env, conn, path, monkeypatch, how, limit):
    monkeypatch.setattr(limits, limit, 0.6)
    collector, settings = vsphere(clean_env, f"127.0.0.1:{serve_raw(DRIPS[how], tls(path))}")
    began, before = time.monotonic(), socket.getdefaulttimeout()
    with pytest.raises(limits.TooSlow):
        collector.collect(settings, conn)
    assert time.monotonic() - began < 3 and socket.getdefaulttimeout() == before


def test_a_large_vcenter_answer_fails(clean_env, conn, vcenter, monkeypatch):
    from patchbay.collectors import vsphere as module

    monkeypatch.setattr(module, "ANSWER_MAX", 20_000)
    vcenter.grow = lambda b: b + b" " * 20_000
    collector, settings = vsphere(clean_env, vcenter.host)
    with pytest.raises(limits.TooLarge):
        collector.collect(settings, conn)
    monkeypatch.setattr(module, "ANSWER_MAX", 10_000_000)
    monkeypatch.setattr(limits, "POLL_TOTAL", 30_000)      # one answer fits, not two
    with pytest.raises(limits.TooLarge, match="in all"):
        collector.collect(settings, conn)
    vcenter.grow, vcenter.late = gzip.compress, {"Content-Encoding": "gzip"}
    with pytest.raises(limits.Compressed):
        collector.collect(settings, conn)


# --- pages ----------------------------------------------------------------------

def test_healthz_answers_while_pages_wait_for_a_source(clean_env, client, path, monkeypatch):
    """Each page used to hold one of the 40 threads that all requests share."""
    real = config_view.ox_client

    def impatient(settings):
        c = real(settings)
        c.timeout = 1.5
        return c
    from patchbay import web
    monkeypatch.setattr(web, "_ox_client", impatient)
    clean_env.setenv("OXIDIZED_URL", f"http://127.0.0.1:{serve_raw(DRIPS['body'])}")
    # A start migrates before it serves (premigrate.prepare, under the lock);
    # 45 requests that each run init on a new file would race the ADD COLUMNs.
    with pdb.connect(path) as conn:
        pdb.init(conn)
    with client, ThreadPoolExecutor(45) as many:        # one event loop for them all
        assert client.get("/healthz").status_code in (200, 503)
        pages = [many.submit(client.get, "/configs") for _ in range(45)]
        time.sleep(0.3)
        for url in ("/healthz", "/"):
            began = time.monotonic()
            client.get(url)
            assert time.monotonic() - began < 0.8, url
        assert not all(p.done() for p in pages)
        for p in pages:
            assert p.result().status_code == 200
            assert "no complete answer within 1.5 seconds" in p.result().text


def test_oxidized_problems_say_which_limit():
    assert "too long" in config_view.ox_problem(limits.TooSlow("x"))
    assert "far more data" in config_view.ox_problem(limits.TooLarge("x"))
