"""Source freshness (#183): each configured source's last successful
collection, which the top bar, /ops, the stale-source rule, and MCP
`freshness` all read. Synthetic sources only."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3

import pytest
from fastapi.testclient import TestClient

from patchbay import alerting, attention, collectors, db
from patchbay.normalize import normalize

DAY = 86400.0


class _Source:
    def __init__(self, name, *, configured=True, fail=False):
        self.name, self._configured, self.fail = name, configured, fail

    def configured(self, settings):
        return self._configured

    def collect(self, settings, conn):
        db.save_raw(conn, source=self.name, endpoint="x", payload=[])
        if self.fail:
            raise RuntimeError("source down")
        return "ok"


@pytest.fixture()
def sources(monkeypatch):
    """Install fake collectors; returns a setter taking _Source objects."""
    def install(*srcs):
        reg = {s.name: s for s in srcs}
        monkeypatch.setattr(collectors, "all_collectors", lambda: dict(reg))
        monkeypatch.setattr(collectors, "available",
                            lambda settings: {n: c for n, c in reg.items()
                                              if c.configured(settings)})
    return install


SETTINGS = object()   # the fake collectors never read it


def _succeeded(conn, source, at):
    db.record_source_success(conn, source, at - 5, at)


def _stale_items(conn, now):
    items, _ = attention.attention_items(conn, _settings(), now=now)
    return {i["key"]: i["text"] for i in items if i["rule"] == "stale-source"}


def _settings():
    from types import SimpleNamespace
    return SimpleNamespace(ipam_url=None, aliases={}, unmanaged=set())


def _notes(conn, now):
    items, _ = attention.attention_items(conn, _settings(), now=now)
    return [(n.kind, n.key) for n in alerting.evaluate(conn, items, now=now)
            if n.rule == "stale-source"]


def test_a_source_down_for_eight_days_stays_stale_and_alerting(conn, sources):
    sources(_Source("librenms"), _Source("opnsense"))
    now = db.now()
    _succeeded(conn, "librenms", now - 60)
    _succeeded(conn, "opnsense", now - 8 * DAY)
    # its last payload, older than the 7 days housekeeping keeps
    conn.execute("INSERT INTO raw_payloads (source, endpoint, fetched_at, payload) "
                 "VALUES ('opnsense', 'x', ?, '[]')", (now - 8 * DAY,))
    assert _notes(conn, now - 60) == [("raise", "source:stale:opnsense")]
    normalize(conn)    # housekeeping prunes the payload
    assert conn.execute("SELECT COUNT(*) FROM raw_payloads").fetchone()[0] == 0

    fresh = attention.source_freshness(conn, SETTINGS, now=now)
    assert list(fresh) == ["librenms", "opnsense"]
    assert fresh["opnsense"].stale and round(fresh["opnsense"].age_minutes / 1440) == 8
    assert not fresh["librenms"].stale
    assert _stale_items(conn, now) == {"source:stale:opnsense":
                                       "stale source: opnsense (8 d)"}
    assert _notes(conn, now) == []     # still firing: no clear
    assert conn.execute("SELECT state FROM alerts WHERE key = ?",
                        ("source:stale:opnsense",)).fetchone()[0] == "active"


def test_a_configured_source_that_never_succeeded_is_listed_and_stale(conn, sources):
    sources(_Source("librenms"), _Source("oxidized"))
    now = db.now()
    _succeeded(conn, "librenms", now - 60)
    fresh = attention.source_freshness(conn, SETTINGS, now=now)
    assert fresh["oxidized"] == attention.SourceFreshness(
        source="oxidized", started=None, finished=None, age_minutes=None, stale=True)
    assert attention.source_ages(conn, SETTINGS) == {
        "librenms": pytest.approx(1.0, abs=0.2), "oxidized": None}
    assert _stale_items(conn, now) == {"source:stale:oxidized":
                                       "stale source: oxidized (never succeeded)"}


def test_two_stale_sources_raise_and_clear_independently(conn, sources):
    sources(_Source("librenms"), _Source("unifi"), _Source("vsphere"))
    t0 = db.now()
    _succeeded(conn, "librenms", t0 - 60)
    _succeeded(conn, "unifi", t0 - 60)
    _succeeded(conn, "vsphere", t0 - 3600)
    assert _notes(conn, t0) == [("raise", "source:stale:vsphere")]
    # a second source going stale is news of its own
    _succeeded(conn, "unifi", t0 - 1800)
    assert _notes(conn, t0 + 300) == [("raise", "source:stale:unifi")]
    # one recovering clears only itself
    _succeeded(conn, "vsphere", t0 + 590)
    assert _notes(conn, t0 + 600) == [("clear", "source:stale:vsphere")]
    assert set(_stale_items(conn, t0 + 600)) == {"source:stale:unifi"}
    _succeeded(conn, "unifi", t0 + 890)
    _succeeded(conn, "librenms", t0 + 890)
    assert _notes(conn, t0 + 900) == [("clear", "source:stale:unifi")]


def test_a_key_silence_holds_one_source_only(conn, sources):
    from patchbay import silences
    sources(_Source("librenms"), _Source("phpipam"))
    now = db.now()
    _succeeded(conn, "phpipam", now - 3600)
    _succeeded(conn, "librenms", now - 60)
    silences.add(conn, {"kind": "key", "scope": "source:stale:phpipam",
                        "until": None, "reason": "known", "created_by": "op",
                        "created_at": now})
    assert _notes(conn, now) == []
    _succeeded(conn, "librenms", now - 2400)    # librenms stalls too
    assert _notes(conn, now + 300) == [("raise", "source:stale:librenms")]


def test_a_removed_source_drops_out_at_once(conn, sources):
    sources(_Source("librenms"), _Source("phpipam", configured=False))
    now = db.now()
    _succeeded(conn, "librenms", now - 60)
    _succeeded(conn, "phpipam", now - 3600)
    assert list(attention.source_freshness(conn, SETTINGS, now=now)) == ["librenms"]
    assert _stale_items(conn, now) == {}


def test_with_nothing_configured_the_recorded_sources_are_listed(conn, sources):
    # the demo, or an MCP server pointed at a copy of the database
    sources(_Source("librenms", configured=False))
    now = db.now()
    _succeeded(conn, "unifi", now - 60)
    conn.execute("INSERT INTO raw_payloads (source, endpoint, fetched_at, payload) "
                 "VALUES ('opnsense', 'x', ?, '[]')", (now - 120,))
    fresh = attention.source_freshness(conn, SETTINGS, now=now)
    assert list(fresh) == ["opnsense", "unifi"]
    assert attention.source_freshness(conn, None, now=now) == fresh
    # a payload with no record (a database from before #183) says when,
    # but not when that collection began
    assert fresh["opnsense"].started is None and fresh["opnsense"].age_minutes == 2.0
    assert fresh["unifi"].started == now - 65


def test_the_pre_183_summary_alert_clears_once_as_replaced(conn, sources):
    sources(_Source("librenms"), _Source("vsphere"))
    t0 = db.now()
    _succeeded(conn, "librenms", t0 - 60)
    _succeeded(conn, "vsphere", t0 - 3600)
    # what an older version left open and announced
    conn.execute(
        "INSERT INTO alerts (key, rule, category, severity, state, polls, raised_at, "
        "active_at, last_notified_at, text, href) VALUES ('source:stale', "
        "'stale-source', 'source', 'warn', 'active', 3, ?, ?, ?, "
        "'stale source: vsphere (50 min)', '/ops')", (t0 - 900, t0 - 900, t0 - 900))
    items, _ = attention.attention_items(conn, _settings(), now=t0)
    notes = [n for n in alerting.evaluate(conn, items, now=t0)
             if n.rule == "stale-source"]
    assert [(n.kind, n.key, n.detail) for n in notes] == [
        ("raise", "source:stale:vsphere", ""),
        ("clear", "source:stale", "replaced by one alert per source")]
    assert _notes(conn, t0 + 300) == []
    assert _notes(conn, t0 + 600) == []


def _open_legacy_summary(conn, at):
    """The aggregate alert an older version left open and announced."""
    conn.execute(
        "INSERT INTO alerts (key, rule, category, severity, state, polls, raised_at, "
        "active_at, last_notified_at, text, href) VALUES ('source:stale', "
        "'stale-source', 'source', 'warn', 'active', 3, ?, ?, ?, "
        "'stale source: vsphere (50 min)', '/ops')", (at, at, at))


def test_the_pre_183_summary_stays_open_until_its_replacement_is_active(
        conn, sources):
    # with `for` 3 the per-source alert is pending for two polls; the old
    # one holds Kuma down meanwhile and clears on the poll the new one raises
    sources(_Source("librenms"), _Source("vsphere"))
    conn.execute("INSERT INTO alert_rules (name, params) VALUES "
                 "('stale-source', '{\"for\": 3}')")
    t0 = db.now()
    _succeeded(conn, "vsphere", t0 - 3600)
    _open_legacy_summary(conn, t0 - 900)
    for i in range(2):
        _succeeded(conn, "librenms", t0 + i * 300 - 60)
        assert _notes(conn, t0 + i * 300) == []
        assert {r[0] for r in conn.execute(
            "SELECT key FROM alerts WHERE state = 'active'")} == {"source:stale"}
    _succeeded(conn, "librenms", t0 + 540)
    assert _notes(conn, t0 + 600) == [("raise", "source:stale:vsphere"),
                                      ("clear", "source:stale")]


def test_the_pre_183_summary_clears_once_when_nothing_is_stale(conn, sources):
    sources(_Source("librenms"))
    t0 = db.now()
    _succeeded(conn, "librenms", t0 - 60)
    _open_legacy_summary(conn, t0 - 900)
    assert _notes(conn, t0) == [("clear", "source:stale")]
    assert _notes(conn, t0 + 300) == []


def test_a_process_configuring_nothing_lists_what_the_poll_configured(
        conn, sources):
    # `patchbay mcp` with only PATCHBAY_DB: the poller's list, a source
    # that never succeeded included and a removed one left out
    sources(_Source("librenms", configured=False))
    now = db.now()
    _succeeded(conn, "librenms", now - 60)
    _succeeded(conn, "phpipam", now - 9 * DAY)      # removed since
    db.save_configured_sources(conn, ["librenms", "oxidized"])
    fresh = attention.source_freshness(conn, SETTINGS, now=now)
    assert list(fresh) == ["librenms", "oxidized"]
    assert fresh["oxidized"].stale and fresh["oxidized"].age_minutes is None
    assert db.saved_configured_sources(conn) == ["librenms", "oxidized"]


def test_a_record_ahead_of_the_clock_reads_as_just_now(conn, sources):
    sources(_Source("librenms"))
    now = db.now()
    _succeeded(conn, "librenms", now + 7200)
    f = attention.source_freshness(conn, SETTINGS, now=now)["librenms"]
    assert f.age_minutes == 0.0 and not f.stale


def test_the_poll_records_success_only_for_a_collection_that_landed(
        clean_env, sources, tmp_path):
    from patchbay import cli
    sources(_Source("a-down", fail=True), _Source("b-up"))
    before = db.now()
    assert cli.cmd_poll(argparse.Namespace(source=None)) == 1
    with db.connect(str(tmp_path / "test.db")) as c:
        rec = db.source_successes(c)
        fresh = attention.source_freshness(c, SETTINGS)
    assert set(rec) == {"b-up"}
    with db.connect(str(tmp_path / "test.db")) as c:
        assert db.saved_configured_sources(c) == ["a-down", "b-up"]
    assert before <= rec["b-up"]["started"] <= rec["b-up"]["finished"] <= db.now()
    # the failing source's rolled-back payload doesn't vouch for it either
    assert fresh["a-down"].age_minutes is None and fresh["a-down"].stale
    assert not fresh["b-up"].stale


def test_ops_poll_records_success_too(clean_env, sources, tmp_path):
    import patchbay.web as web
    sources(_Source("a-down", fail=True), _Source("b-up"))
    r = TestClient(web.app).post("/ops/poll")
    assert r.status_code == 200, r.text
    with db.connect(str(tmp_path / "test.db")) as c:
        assert set(db.source_successes(c)) == {"b-up"}
        assert db.saved_configured_sources(c) == ["a-down", "b-up"]


def test_the_header_names_a_source_that_never_collected(clean_env, sources, tmp_path):
    import patchbay.web as web
    sources(_Source("b-up"), _Source("oxidized"))
    c = sqlite3.connect(tmp_path / "test.db")
    c.row_factory = sqlite3.Row
    db.init(c)
    _succeeded(c, "b-up", db.now() - 60)
    c.commit()
    c.close()
    html = TestClient(web.app).get("/alerts").text
    assert "1 source never collected" in html
    assert "oxidized never" in html            # the per-source tooltip
    assert 'data-never="1"' in html
    # with a poll on record, the poll time leads and the count stays
    c = sqlite3.connect(tmp_path / "test.db")
    _polled(c, db.now() - 60)
    c.commit()
    c.close()
    html = TestClient(web.app).get("/alerts").text
    assert _header(html) == "polled 1 min ago · 1 source never collected"


# --- the header: poll time and data age apart (#290) ------------------------

def _polled(conn, at):
    """A last-poll record that finished at `at`, as save_last_poll writes it."""
    db.set_state(conn, "last_poll", json.dumps({"ts": at, "lines": [], "complete": False}))


def _header(html):
    """The header's age readout as the operator reads it: text only,
    without the data part the page renders hidden for the live tick."""
    seg = html[html.index('<span id="agespan"'):html.index('<button type="button" id="autoref"')]
    seg = re.sub(r'<span id="datapart" hidden>.*?</a></span>', "", seg, flags=re.S)
    return " ".join(re.sub(r"<[^>]+>", " ", seg).split()).replace("( ", "(").replace(" )", ")")


def _part(html, id_):
    """The opening tag of one part of the readout."""
    m = re.search(r'<[^>]*id="%s"[^>]*>' % id_, html)
    return m and m.group(0)


def _header_page(tmp_path, polled_ago_s, ages_s, record=None):
    import patchbay.web as web
    c = sqlite3.connect(tmp_path / "test.db")
    c.row_factory = sqlite3.Row
    db.init(c)
    now = db.now()
    for name, ago in ages_s.items():
        _succeeded(c, name, now - ago)
    if polled_ago_s is not None:
        _polled(c, now - polled_ago_s)
    if record is not None:
        db.set_state(c, "last_poll", record)
    c.commit()
    c.close()
    r = TestClient(web.app).get("/alerts")
    assert r.status_code == 200, r.text
    return r.text


def test_a_recent_poll_with_a_stale_source_reads_as_stale_data(clean_env, sources, tmp_path):
    """The outage #290 came from: the poller keeps polling, one source
    keeps failing. The poll time is recent and not stale; the data age is."""
    sources(_Source("a-down"), _Source("b-up"))
    html = _header_page(tmp_path, 120, {"a-down": 3600, "b-up": 120})
    assert _header(html) == "polled 2 min ago · 1 source stale (oldest 1 h)"
    assert "last polled" not in html
    assert 'class=""' in _part(html, "pollspan")
    data = _part(html, "dataspan")
    assert 'href="/ops"' in data and 'class="stale"' in data
    assert "a-down 1 h" in html and "b-up 2 min" in html   # the per-source tooltip


def test_an_overdue_poll_reads_as_stale(clean_env, sources, tmp_path):
    """A poller that stopped: the poll time itself is stale, and so is the
    data it last brought."""
    sources(_Source("a"), _Source("b"))
    late = (attention.STALE_MIN + 25) * 60
    html = _header_page(tmp_path, late, {"a": late, "b": late + 300})
    assert _header(html) == "polled 40 min ago · 2 sources stale (oldest 45 min)"
    assert 'class="stale"' in _part(html, "pollspan")
    assert 'class="stale"' in _part(html, "dataspan")


def test_a_long_poll_interval_moves_the_overdue_line(clean_env, sources, tmp_path):
    """Polling every 20 min, a poll 25 min ago is on time: overdue is two
    intervals then, not STALE_MIN. The data age keeps STALE_MIN."""
    clean_env.setenv("PATCHBAY_POLL_INTERVAL", "1200")
    sources(_Source("a"))
    html = _header_page(tmp_path, 25 * 60, {"a": 25 * 60})
    assert _header(html) == "polled 25 min ago · 1 source stale (oldest 25 min)"
    assert 'class=""' in _part(html, "pollspan")
    assert 'data-poll-stale="40.0"' in html
    html = _header_page(tmp_path, 41 * 60, {"a": 41 * 60})
    assert 'class="stale"' in _part(html, "pollspan")


def test_all_sources_fresh_keeps_the_header_compact(clean_env, sources, tmp_path):
    sources(_Source("a"), _Source("b"))
    html = _header_page(tmp_path, 180, {"a": 180, "b": 300})
    assert _header(html) == "polled 3 min ago"
    assert 'class=""' in _part(html, "pollspan")
    assert 'data-poll-stale="15"' in html
    # the data part waits hidden for the live tick, with the ages it needs
    assert '<span id="datapart" hidden>' in html
    assert "data-ages='[3.0, 5.0]'" in html
    # the live tick between reloads keeps the same wording, and the refresh
    # check takes its baseline from the rendered poll
    assert '$("pollmin")' in html and 'data-poll="3.0"' in html
    assert "data-poll-ts=" in html and "span.dataset.pollTs" in html


def test_the_poll_ts_in_the_page_is_the_one_the_refresh_check_reads(
        clean_env, sources, tmp_path):
    import patchbay.web as web
    sources(_Source("a"))
    html = _header_page(tmp_path, 60, {"a": 60})
    ts = TestClient(web.app).get("/api/freshness").json()["last_poll"]
    assert f'data-poll-ts="{ts!r}"' in html


def test_with_no_poll_on_record_the_data_age_stands_in(clean_env, sources, tmp_path):
    sources(_Source("a"), _Source("b"))
    html = _header_page(tmp_path, None, {"a": 120, "b": 300})
    assert _header(html) == "data 5 min old"
    assert _part(html, "pollspan") is None
    html = _header_page(tmp_path, None, {"a": 120, "b": 3600})
    assert _header(html) == "1 source stale (oldest 1 h)"


@pytest.mark.parametrize("record", [
    "[1]", json.dumps({"ts": "x"}), "not json", json.dumps({"ts": True}),
    '{"ts": -Infinity}', '{"ts": Infinity}', '{"ts": NaN}'])
def test_an_unreadable_poll_record_falls_back_to_the_data_age(
        clean_env, sources, tmp_path, record):
    sources(_Source("a"))
    html = _header_page(tmp_path, None, {"a": 120}, record=record)
    assert _header(html) == "data 2 min old"


@pytest.mark.parametrize("raw", ['{"ts": -Infinity}', '{"ts": Infinity}', '{"ts": NaN}'])
def test_a_non_finite_poll_time_is_unreadable(conn, raw):
    db.set_state(conn, "last_poll", raw)
    assert db.last_poll_ts(conn) is None
    assert db.last_poll_started(conn) is None


def test_the_poll_age_reads_the_last_poll_time(conn):
    now = db.now()
    assert attention.poll_age(None, now=now) is None    # before the first poll
    assert attention.poll_age(now - 90, now=now) == 1.5
    assert attention.poll_age(now + 600, now=now) == 0.0   # a clock stepped back


def test_unreadable_records_are_ignored(conn):
    db.set_state(conn, db.SOURCE_SUCCESS, "not json")
    assert db.source_successes(conn) == {}
    db.set_state(conn, db.SOURCE_SUCCESS,
                 '{"a": {"finished": "x"}, "b": [], "c": {"finished": 5, "started": true}}')
    assert db.source_successes(conn) == {"c": {"finished": 5}}


def test_mcp_freshness_lists_a_failing_and_a_never_succeeded_source(
        clean_env, sources, tmp_path):
    from patchbay import mcp_server
    sources(_Source("librenms"), _Source("opnsense"), _Source("oxidized"))
    c = sqlite3.connect(tmp_path / "test.db")
    c.row_factory = sqlite3.Row
    db.init(c)
    _succeeded(c, "librenms", db.now() - 60)
    _succeeded(c, "opnsense", db.now() - 8 * DAY)
    c.commit()
    c.close()
    out = mcp_server.freshness()
    got = {s.source: (s.stale, s.age_minutes is None, s.last_success is None)
           for s in out.sources}
    assert got == {"librenms": (False, False, False), "opnsense": (True, False, False),
                   "oxidized": (True, True, True)}


# --- the header on every page (#597) -----------------------------------------

def test_every_page_carries_the_poll_time_and_auto_refresh(clean_env, sources, tmp_path):
    """The top bar's poll time, stale count and auto-refresh toggle come from
    the shell context, so no page can leave them out. Walks every HTML page
    route that takes no path parameter, plus one drill-down of each kind, as
    a signed-in visitor over HTTPS (/backups takes both)."""
    import patchbay.web as web
    from fastapi.responses import HTMLResponse
    from fastapi.routing import APIRoute
    from patchbay import auth
    from patchbay.config import load_settings

    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password("pw"))
    sources(_Source("b-up"))
    c = sqlite3.connect(tmp_path / "test.db")
    c.row_factory = sqlite3.Row
    db.init(c)
    _succeeded(c, "b-up", db.now() - 60)
    _polled(c, db.now() - 120)
    db.upsert_device(c, name="sw1", source="b-up", role="switch", status="up")
    c.commit()
    c.close()
    paths = sorted(r.path for r in web.app.routes
                   if isinstance(r, APIRoute) and "GET" in r.methods
                   and r.response_class is HTMLResponse and "{" not in r.path
                   and r.path != web.wizard.BASE and not r.path.startswith("/ops/stack"))
    must = {"/", "/alerts", "/ports", "/clients", "/guests", "/topology", "/routed",
            "/vlans", "/drift", "/patchpanel", "/ops", "/backups", "/snapshots",
            "/settings", "/configs"}
    assert must <= set(paths), must - set(paths)
    client = TestClient(web.app, base_url="https://testserver", follow_redirects=False)
    client.cookies.set(auth.SESSION_COOKIE, auth.session_token(load_settings(), "operator"))
    seen = []
    for path in paths + ["/configs/sw1", "/device/sw1", "/settings/sources"]:
        r = client.get(path)
        if r.status_code != 200 or "<header>" not in r.text:
            assert path not in must, (path, r.status_code)
            continue
        seen.append(path)
        assert 'id="autoref"' in r.text, path
        assert "polled" in _header(r.text), path
    assert must <= set(seen), must - set(seen)


def test_a_fragment_skips_the_header_queries(clean_env, monkeypatch):
    import patchbay.web as web
    calls = []
    real = web._header
    monkeypatch.setattr(web, "_header", lambda *a, **k: calls.append(1) or real(*a, **k))
    client = TestClient(web.app)
    assert client.get("/ops/stack-health").status_code == 200
    assert calls == []
    assert client.get("/alerts").status_code == 200 and calls


def test_an_open_address_list_holds_the_reload(clean_env):
    import patchbay.web as web
    html = TestClient(web.app).get("/guests").text
    held = html[html.index("const held = () =>"):]
    assert 'document.querySelector(".addrs.open")' in held[:400]
