"""The update check (#331): the poller's daily read of the latest release,
the setting that turns it off, and what Ops shows. No test reaches GitHub:
conftest.py replaces `fetch`, and the one test of the request itself runs it
through a recording `httpx.MockTransport`."""

from __future__ import annotations

import argparse
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from patchbay import __version__, cli, db as pdb, update_check as uc
from patchbay import settings_store as store
from patchbay.config import load_settings

real_fetch = uc.fetch       # before conftest.py replaces it
DAY = uc.EVERY_S


# --- versions ------------------------------------------------------------------

def test_versions_compare_as_numbers():
    assert uc.parse_version("0.40.0") > uc.parse_version("0.4.0")
    assert uc.parse_version("v1.0.0") > uc.parse_version("0.99.99")
    assert uc.parse_version("0.10.0") > uc.parse_version("0.9.0")


@pytest.mark.parametrize("text", ["0.41.0-rc1", "v1", "1.2", "latest", "", " ", None, 7,
                                  "1.2.3.4", "1.2.x", "0.41.0+build"])
def test_anything_but_three_numbers_is_no_version(text):
    assert uc.parse_version(text) is None


@pytest.mark.parametrize("answer", [
    None, [], "v1.0.0", {}, {"tag_name": 7}, {"tag_name": "nightly"},
    {"tag_name": "v1.0.0", "draft": True}, {"tag_name": "v1.0.0", "prerelease": True},
    {"tag_name": "v1.0.0-rc1"}])
def test_a_malformed_draft_or_pre_release_answer_is_refused(answer):
    with pytest.raises(uc.BadAnswer):
        uc.release_tag(answer)


def test_a_release_gives_its_version():
    assert uc.release_tag({"tag_name": "v0.41.0", "draft": False, "prerelease": False}) == "0.41.0"


# --- the request ---------------------------------------------------------------

def test_the_request_is_one_bare_get_that_names_nothing(monkeypatch):
    seen: list[httpx.Request] = []

    def answer(request):
        seen.append(request)
        return httpx.Response(200, json={"tag_name": "v9.9.9"})

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: real(
        *a, **{**k, "transport": httpx.MockTransport(answer)}))
    assert uc.release_tag(real_fetch()) == "9.9.9"
    [r] = seen
    assert (r.method, str(r.url)) == (
        "GET", "https://api.github.com/repos/dsmorgan/patchbay/releases/latest")
    assert r.url.query == b"" and r.content == b""
    assert r.headers["user-agent"] == "patchbay"
    assert "cookie" not in r.headers and "authorization" not in r.headers
    assert set(r.headers) <= {"host", "accept", "accept-encoding", "connection", "user-agent"}
    assert __version__ not in "".join(r.headers.values())


@pytest.mark.parametrize("response", [
    httpx.Response(403, json={}), httpx.Response(302, headers={"location": "http://x.example.net/"}),
    httpx.Response(200, content=b"x" * (uc.MAX_BYTES + 1))])
def test_a_refusal_a_redirect_or_a_huge_answer_is_an_error(monkeypatch, response):
    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: real(
        *a, **{**k, "transport": httpx.MockTransport(lambda r: response)}))
    with pytest.raises(uc.BadAnswer):
        real_fetch()


# --- the poller's step ---------------------------------------------------------

@pytest.fixture
def settings(clean_env, tmp_path):
    with pdb.connect(str(tmp_path / "test.db")) as c:
        pdb.init(c)
    return load_settings()


def stored(settings) -> dict:
    with pdb.connect(settings.db_path) as c:
        return json.loads(pdb.get_state(c, uc.STATE_KEY))


def test_a_check_stores_the_tag_and_when(settings):
    uc.run(settings, lambda: {"tag_name": "v9.0.0"})
    s = stored(settings)
    assert s["latest"] == "9.0.0" and s["error"] is None and s["checked"] > 0


def test_at_most_one_request_a_day(settings, monkeypatch):
    asked = []
    uc.run(settings, lambda: asked.append(1) or {"tag_name": "v9.0.0"})
    uc.run(settings, lambda: asked.append(1) or {"tag_name": "v9.0.0"})
    assert len(asked) == 1
    monkeypatch.setattr(pdb, "now", lambda: pdb.time.time() + DAY + 1)
    uc.run(settings, lambda: asked.append(1) or {"tag_name": "v9.1.0"})
    assert len(asked) == 2 and stored(settings)["latest"] == "9.1.0"


def test_a_failed_check_waits_a_day_and_keeps_the_last_release(settings, monkeypatch):
    uc.run(settings, lambda: {"tag_name": "v9.0.0"})
    monkeypatch.setattr(pdb, "now", lambda: pdb.time.time() + DAY + 1)

    def down():
        raise httpx.ConnectError("secret-host.example.net refused")

    uc.run(settings, down)
    s = stored(settings)
    assert s["latest"] == "9.0.0" and s["error"] == "patchbay couldn't reach GitHub"
    assert "secret" not in json.dumps(s)
    asked = []
    uc.run(settings, lambda: asked.append(1))
    assert asked == []


@pytest.mark.parametrize("fail, why", [
    (lambda: httpx.ReadTimeout("t"), "GitHub didn't answer in time"),
    (lambda: ValueError("not json"), "the answer wasn't JSON"),
    (lambda: uc.BadAnswer("GitHub answered 403"), "GitHub answered 403"),
    (lambda: RuntimeError("bug"), "the check failed (RuntimeError)")])
def test_each_failure_is_stored_and_never_raised(settings, fail, why):
    def raise_it():
        raise fail()

    uc.run(settings, raise_it)
    assert stored(settings)["error"] == why


def test_a_malformed_answer_is_a_stored_failure(settings):
    uc.run(settings, lambda: {"tag_name": "nightly"})
    assert stored(settings)["latest"] is None and stored(settings)["error"]


def test_turning_it_off_stops_requests_and_on_checks_at_the_next_poll(
        settings, monkeypatch, update_requests):
    uc.run(settings, lambda: {"tag_name": "v9.0.0"})       # checked just now
    _turn_off(settings)
    _poll(monkeypatch)
    assert update_requests == []
    assert "Last check" not in _ops(settings)               # no past check shown
    _turn_on(settings)
    _poll(monkeypatch)                                      # no wait for the day
    assert update_requests == [uc.URL]


def test_turning_it_off_during_a_check_keeps_its_answer_out(settings):
    """The poller read the setting as on; the person turns it off while the
    request is out: nothing is stored."""
    def answer_after_off():
        _turn_off(settings)
        return {"tag_name": "v9.0.0"}

    uc.run(settings, answer_after_off)
    with pdb.connect(settings.db_path) as c:
        assert pdb.get_state(c, uc.STATE_KEY) is None


def test_the_setting_is_read_again_before_each_request(settings):
    """A stale settings object that says on can't send once Settings says off."""
    _turn_off(settings)
    stale = type("S", (), {"update_check": True, "declarations_readable": True,
                           "db_path": settings.db_path})()
    uc.run(stale, lambda: pytest.fail("asked"))


def test_off_sends_nothing_and_stores_nothing(settings, update_requests):
    off = type("S", (), {"update_check": False, "declarations_readable": True,
                         "db_path": settings.db_path})()
    uc.run(off)
    uc.run(off, lambda: pytest.fail("asked"))
    with pdb.connect(settings.db_path) as c:
        assert pdb.get_state(c, uc.STATE_KEY) is None
    assert update_requests == []


def test_unreadable_settings_send_nothing(settings):
    s = type("S", (), {"update_check": True, "declarations_readable": False,
                       "db_path": settings.db_path})()
    uc.run(s, lambda: pytest.fail("asked"))


def test_an_unusable_database_never_raises(clean_env, tmp_path):
    uc.run(type("S", (), {"update_check": True, "declarations_readable": True,
                          "db_path": str(tmp_path / "no" / "such" / "x.db")})(),
           lambda: pytest.fail("asked"))


# --- the poll, the setting, Ops ------------------------------------------------

class _Collector:
    def configured(self, settings):
        return True

    def collect(self, settings, conn):
        pdb.upsert_device(conn, name="sw1", source="a")
        return "1 device"


def _poll(monkeypatch):
    monkeypatch.setattr(cli, "available", lambda s: {"a": _Collector()})
    assert cli.cmd_poll(argparse.Namespace(source=None)) == 0


def test_the_poller_checks_when_on_by_default(settings, monkeypatch, update_requests):
    assert settings.update_check is True
    _poll(monkeypatch)
    assert update_requests == [uc.URL]


def _turn_off(settings):
    from tests.test_settings import put, stored as saved

    put(settings.db_path, {**saved(settings.db_path).doc, "update_check": False})


def _turn_on(settings):
    from tests.test_settings import put, stored as saved

    put(settings.db_path, {**saved(settings.db_path).doc, "update_check": True})


def test_the_poller_sends_no_request_when_the_setting_is_off(settings, monkeypatch,
                                                              update_requests):
    _turn_off(settings)
    assert load_settings().update_check is False
    _poll(monkeypatch)
    assert update_requests == []
    with pdb.connect(settings.db_path) as c:
        assert pdb.get_state(c, uc.STATE_KEY) is None


def test_the_web_poll_button_never_asks(settings, update_requests, monkeypatch):
    import patchbay.web as web
    from patchbay import collectors

    monkeypatch.setattr(collectors, "available", lambda s: {"a": _Collector()})
    assert TestClient(web.app).post("/ops/poll").status_code == 200
    assert update_requests == []


def test_the_setting_is_on_unless_turned_off_on_settings(settings):
    import patchbay.web as web
    from tests.test_settings import set_value

    client = TestClient(web.app)
    box = client.get("/settings/polling").text.split('id="l-update_check"')[1].split("</label>")[0]
    assert "checked" in box         # on while nothing is set
    assert set_value(client, "update_check", "").status_code == 200
    assert load_settings().update_check is False
    assert set_value(client, "update_check", "on").status_code == 200
    assert load_settings().update_check is True
    assert set_value(client, "update_check", None).status_code == 200
    assert load_settings().update_check is True


def _ops(settings, **state) -> str:
    import patchbay.web as web

    if state:
        with pdb.connect(settings.db_path) as c:
            pdb.set_state(c, uc.STATE_KEY, json.dumps(state))
    return TestClient(web.app).get("/ops").text


def test_ops_names_a_newer_release_and_the_command(settings):
    page = _ops(settings, checked=pdb.now() - 120, latest="0.99.0", error=None)
    flat = page.replace("&amp;", "&")
    assert "0.99.0" in page and uc.UPGRADE_LINE in flat
    assert "PATCHBAY_VERSION=0.99.0" in page and "PATCHBAY_ENGINES=0.99.0" in page
    assert flat.count("<details") == 3 and page.count('<span class="muted">(default)</span>') == 1 and "(detected)" not in page and 'data-install="pinned" open' in page
    assert 'data-install="podman" open' not in page and 'data-install="latest" open' not in page
    assert "systemctl --user start patchbay" in page   # collapsed, still there
    assert __version__ in page and "Last check for a newer release: 2 min ago" in page


@pytest.mark.parametrize("latest", [__version__, "0.0.1"])
def test_ops_shows_the_version_alone_when_up_to_date(settings, latest):
    page = _ops(settings, checked=pdb.now(), latest=latest, error=None)
    assert "is available" not in page and uc.UPGRADE_LINE not in page.replace("&amp;", "&")
    assert "you run the latest release" in page


def test_ops_compares_numbers_not_text(settings, monkeypatch):
    monkeypatch.setattr(uc, "__version__", "0.4.0")
    assert "is available" in _ops(settings, checked=pdb.now(), latest="0.40.0", error=None)


def test_ops_says_when_the_last_check_failed(settings):
    page = _ops(settings, checked=pdb.now() - 3600, latest=None,
                error="patchbay couldn't reach GitHub")
    assert "1 h ago" in page and "it failed: patchbay couldn" in page
    assert "is available" not in page


def test_ops_before_any_check(settings):
    assert "hasn't checked for a newer release yet" in " ".join(_ops(settings).split()).replace(
        "&#39;", "'")


def test_ops_with_the_check_off_shows_the_version_alone(settings):
    _turn_off(settings)
    page = _ops(settings, checked=pdb.now(), latest="0.99.0", error=None)
    assert "is available" not in page and "99.0.0" not in page
    assert "Last check" not in page and "hasn't checked" not in page
    assert __version__ in page


def test_the_demo_shows_an_install_that_is_up_to_date(clean_env, tmp_path, update_requests):
    from patchbay import demo

    with pdb.connect(str(tmp_path / "demo.db")) as c:
        pdb.init(c)
        demo.seed(c)
        view = uc.view(c, load_settings())
    assert not view["newer"] and view["error"] is None and view["checked_ago"] == 0
    assert update_requests == []


def test_a_slow_answer_is_cut_off(monkeypatch):
    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: real(
        *a, **{**k, "transport": httpx.MockTransport(
            lambda r: httpx.Response(200, json={"tag_name": "v9.9.9"}))}))
    monkeypatch.setattr(uc, "DEADLINE_S", -1.0)
    with pytest.raises(uc.BadAnswer, match="too slowly"):
        real_fetch()


def _view(tmp_path, monkeypatch, running, latest, env):
    from types import SimpleNamespace

    monkeypatch.setattr(uc, "__version__", running)
    with pdb.connect(str(tmp_path / "t.db")) as c:
        pdb.init(c)
        pdb.set_state(c, uc.STATE_KEY, json.dumps({"checked": pdb.now(), "latest": latest, "error": None}))
        return uc.view(c, SimpleNamespace(update_check=True), env=env)


def test_docker_view_keeps_the_compose_line(tmp_path, monkeypatch):
    v = _view(tmp_path, monkeypatch, "0.40.0", "0.41.0", {})
    assert v["newer"] and v["podman"] is False and v["guidance"] is None
    by = {i["key"]: i for i in v["installs"]}
    assert [k for k, i in by.items() if i["open"]] == ["pinned"]
    assert by["latest"]["command"] == by["pinned"]["command"] == uc.UPGRADE_LINE
    assert by["pinned"]["env"].splitlines() == ["PATCHBAY_VERSION=0.41.0", "PATCHBAY_ENGINES=0.41.0"]
    assert by["latest"]["env"] == ""


def test_podman_view_has_the_bundle_steps(tmp_path, monkeypatch):
    v = _view(tmp_path, monkeypatch, "0.40.0", "0.41.0", {"container": "podman"})
    by = {i["key"]: i for i in v["installs"]}
    assert v["podman"] and v["guidance"] is None and "docker compose" not in by["podman"]["command"]
    assert [k for k, i in by.items() if i["open"]] == ["podman"]
    lines = by["podman"]["command"].splitlines()
    assert lines[0] == "VERSION=0.41.0" and "v$VERSION/patchbay-quadlet.tar.gz" in lines[2]
    assert lines[4] == "systemctl --user stop patchbay && \\" and lines[5].startswith("rm -f ")
    assert all(line.endswith(" && \\") for line in lines[1:-1])
    assert lines[-2:] == ["systemctl --user daemon-reload && \\", "systemctl --user start patchbay"]
    assert "docs/podman.md#upgrade" in v["guide"]


def test_a_major_step_shows_guidance_and_no_install_steps(settings, monkeypatch):
    monkeypatch.setattr(uc, "__version__", "1.4.0")
    from patchbay import release
    monkeypatch.setattr(release, "LAST_MINOR", {})
    page = _ops(settings, checked=pdb.now(), latest="3.0.0", error=None)
    assert "one major version ahead" in page and "<details class=\"install\"" not in page


@pytest.mark.parametrize("running,latest,last,names", [
    ("1.4.0", "2.0.0", None, "the last 1.x release"),
    ("1.4.0", "2.0.0", 6, "1.6 first"),
    ("1.4.0", "3.0.0", None, "last 1.x release, then to 2.x"),
])
def test_a_next_major_names_what_to_install_first(monkeypatch, running, latest, last, names):
    from patchbay import release
    monkeypatch.setattr(release, "LAST_MINOR", {} if last is None else {1: last})
    assert names in uc.major_guidance(running, latest)


def test_a_next_major_from_the_last_minor_or_from_0x_is_plain(monkeypatch):
    from patchbay import release
    monkeypatch.setattr(release, "LAST_MINOR", {1: 6})
    assert uc.major_guidance("1.6.2", "2.0.0") is None
    assert uc.major_guidance("0.42.0", "1.0.0") is None
    assert uc.major_guidance("1.4.0", "1.5.0") is None


def test_ops_shows_guidance_not_a_command_for_a_next_major(settings, monkeypatch):
    monkeypatch.setattr(uc, "__version__", "1.4.0")
    page = _ops(settings, checked=pdb.now(), latest="2.0.0", error=None)
    block = page.split('id="version"')[1].split("</h2>")[1].split("Last check")[0]
    assert "2.0.0" in block and "the last 1.x release" in block
    assert "<pre" not in block and "docker compose" not in block


def test_ops_shows_podman_steps_under_podman(settings, monkeypatch):
    monkeypatch.setenv("container", "podman")
    page = _ops(settings, checked=pdb.now(), latest="0.99.0", error=None)
    assert "VERSION=0.99.0" in page and "patchbay-quadlet.tar.gz" in page
    assert 'data-install="podman" open' in page and 'data-install="pinned" open' not in page
    assert "docs/podman.md#upgrade" in page


def test_a_next_major_with_no_last_minor_in_the_table_names_the_last_release(monkeypatch):
    """LAST_MINOR has no entry before 1.0 ships: the guidance says so in words
    and never builds a version from None (#521)."""
    from patchbay import release
    monkeypatch.setattr(release, "LAST_MINOR", {})
    text = uc.major_guidance("1.2.0", "2.0.0")
    assert "the last 1.x release" in text and "None" not in text
    monkeypatch.setattr(release, "LAST_MINOR", {1: 4})
    assert "Install 1.4 first" in uc.major_guidance("1.2.0", "2.0.0")
    assert uc.major_guidance("1.4.0", "2.0.0") is None


# --- #611: ages in human units, and Check now ---------------------------------

def test_ops_shows_a_long_age_in_hours_and_days(settings):
    page = _ops(settings, checked=pdb.now() - 833 * 60, latest=__version__, error=None)
    assert "Last check for a newer release: 14 h ago" in page
    assert "833 min" not in page    # not a bare 833: the page shows the build's commit too
    page = _ops(settings, checked=pdb.now() - 3 * 86400, latest=__version__, error=None)
    assert "Last check for a newer release: 3 d ago" in page


def test_the_age_filter_reads_minutes_in_hours(clean_env):
    import patchbay.web as web

    assert web.templates.env.from_string("{{ m | age }} ago").render(m=600) == "10 h ago"


def test_ops_has_a_check_now_button_only_while_checking_is_on(settings):
    page = _ops(settings, checked=pdb.now(), latest=__version__, error=None)
    assert 'id="check-now"' in page and 'data-url="/ops/update-check"' in page
    _turn_off(settings)
    page = _ops(settings)
    assert 'id="check-now"' not in page and "check for new releases is off" in page


def test_check_now_asks_stores_and_answers(settings):
    asked = []
    lines = uc.check_now(settings, lambda: asked.append(1) or {"tag_name": "v9.0.0"})
    assert len(asked) == 1 and lines == ["[ok]   the latest release is 9.0.0"]
    assert stored(settings)["latest"] == "9.0.0"


def test_check_now_stores_a_failure_and_says_so(settings):
    def down():
        raise httpx.ConnectError("x")

    lines = uc.check_now(settings, down)
    assert lines == ["[warn] the check failed: patchbay couldn't reach GitHub"]
    assert stored(settings)["error"] == "patchbay couldn't reach GitHub"


def test_check_now_does_not_ask_again_within_a_minute(settings, monkeypatch):
    asked = []
    get = lambda: asked.append(1) or {"tag_name": "v9.0.0"}
    uc.check_now(settings, get)
    lines = uc.check_now(settings, get)
    assert len(asked) == 1 and "doesn't ask again within a minute" in lines[0]
    assert lines[-1] == "[ok]   the latest release is 9.0.0"
    monkeypatch.setattr(pdb, "now", lambda: pdb.time.time() + uc.MIN_NOW_S + 1)
    uc.check_now(settings, get)
    assert len(asked) == 2


def test_check_now_runs_one_at_a_time(settings):
    assert uc._now_lock.acquire(blocking=False)
    try:
        with pytest.raises(uc.Refused, match="already running"):
            uc.check_now(settings, lambda: {"tag_name": "v9.0.0"})
    finally:
        uc._now_lock.release()


def test_check_now_refuses_when_checking_is_off(settings, update_requests):
    _turn_off(settings)
    with pytest.raises(uc.Refused, match="turned off"):
        uc.check_now(load_settings(), lambda: {"tag_name": "v9.0.0"})
    assert update_requests == []


def test_the_check_now_endpoint(settings, monkeypatch):
    import patchbay.web as web

    monkeypatch.setattr(uc, "fetch", lambda: {"tag_name": "v9.0.0"})
    client = TestClient(web.app)
    r = client.post("/ops/update-check")
    assert r.status_code == 200 and r.json()["lines"] == ["[ok]   the latest release is 9.0.0"]
    assert "9.0.0" in client.get("/ops").text
    _turn_off(settings)
    r = client.post("/ops/update-check")
    assert r.status_code == 409 and "turned off" in r.json()["detail"]


def test_the_check_now_endpoint_rejects_a_cross_origin_post(settings, update_requests):
    import patchbay.web as web

    r = TestClient(web.app).post("/ops/update-check", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403 and update_requests == []


def test_the_check_now_endpoint_needs_a_sign_in(clean_env, update_requests):
    from patchbay import auth
    import patchbay.web as web

    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password("pw"))
    assert TestClient(web.app).post("/ops/update-check").status_code == 401
    assert update_requests == []


def test_a_failed_check_now_leaves_the_schedule_alone(settings):
    uc.run(settings, lambda: {"tag_name": "v9.0.0"})
    first = stored(settings)["checked"]
    with pdb.connect(settings.db_path) as c:   # the day has passed: the poller is due
        old = {**stored(settings), "checked": first - DAY - 5, "attempted": first - DAY - 5}
        pdb.set_state(c, uc.STATE_KEY, json.dumps(old))

    def down():
        raise httpx.ConnectError("x")

    uc.check_now(settings, down)
    s = stored(settings)
    assert s["checked"] == first - DAY - 5 and s["error"] and s["latest"] == "9.0.0"
    assert s["attempted"] >= first
    with pdb.connect(settings.db_path) as c:
        assert uc.due(uc.state(c), pdb.now())       # the poller still checks next poll
        assert uc.view(c, settings)["checked_ago"] == 0
    asked = []
    uc.check_now(settings, lambda: asked.append(1))   # within a minute of the attempt
    assert asked == []
