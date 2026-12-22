"""One style for clock times, durations, and sizes (#620)."""

import pytest

from patchbay import alert_view, attention, settings_nav
from patchbay.timefmt import local_time, local_zone

WINTER = 1797969240     # 2026-12-22 19:54 UTC
SUMMER = 1782158040     # 2026-06-22 19:54 UTC


def test_local_time_is_utc_without_a_zone(server_zone):
    server_zone("UTC")
    assert local_time(WINTER) == "2026-12-22 19:54 UTC"
    assert local_zone() == "UTC"
    assert local_time(None) == ""


def test_local_time_follows_the_zone_and_its_dst(server_zone):
    server_zone("America/New_York")
    assert local_time(WINTER) == "2026-12-22 14:54 EST"
    assert local_time(SUMMER) == "2026-06-22 15:54 EDT"
    assert local_time(SUMMER, "%H:%M") == "15:54 EDT"


def test_history_shows_a_stored_boot_time_in_local_time(server_zone):
    server_zone("America/New_York")
    assert (alert_view._shown_detail("booted at 2026-12-22 19:54 UTC")
            == "booted at 2026-12-22 14:54 EST")
    for other in (None, "", "rule off", "booted at some time"):
        assert alert_view._shown_detail(other) == other


@pytest.mark.parametrize("size,text", [
    (0, "0 bytes"), (999, "999 bytes"), (1000, "1.0 kB"), (999_949, "999.9 kB"),
    (999_950, "1.0 MB"), (1_146_880, "1.1 MB"), (2_500_000_000, "2.5 GB")])
def test_human_size(size, text):
    assert attention.human_size(size) == text


@pytest.mark.parametrize("seconds,text", [
    (300, "5 minutes"), ("300", "5 minutes"), (60, "minute"), (3600, "hour"),
    (7200, "2 hours"), (90, "90 seconds"), (1, "second"), ("soon", "soon seconds")])
def test_poll_interval_in_words(seconds, text):
    assert settings_nav._interval(seconds) == text


def test_mcp_pin_refusal_times_are_iso_utc(server_zone):
    mcp_server = pytest.importorskip("patchbay.mcp_server")
    server_zone("America/New_York")
    out = mcp_server._pin_refusal({"status": 403, "at": WINTER, "retry_at": WINTER + 60,
                                   "waiting": ["sw1"], "reason": "r", "fix": "f"})
    assert out.since == "2026-12-22T19:54:00+00:00"
    assert out.next_try == "2026-12-22T19:55:00+00:00"


@pytest.mark.parametrize("raw,shown", [
    ("2026-12-22 19:54:00 +0000", "2026-12-22 14:54 EST"),
    ("2026-12-22 19:54:00 UTC", "2026-12-22 14:54 EST"),
    ("a while ago", "a while ago")])
def test_config_node_page_shows_engine_times_in_local_time(
        server_zone, clean_env, tmp_path, monkeypatch, raw, shown):
    httpx = pytest.importorskip("httpx")
    web = pytest.importorskip("patchbay.web")
    from fastapi.testclient import TestClient

    server_zone("America/New_York")
    clean_env.setenv("PATCHBAY_DB", str(tmp_path / "test.db"))
    clean_env.setenv("OXIDIZED_URL", "http://oxi.example.net")

    def handler(request):
        if request.url.path == "/nodes.json":
            return httpx.Response(200, json=[{"name": "sw1", "full_name": "sw1"}])
        return httpx.Response(200, json=[{"oid": "a" * 40, "date": raw}])

    monkeypatch.setattr(web, "_ox_client", lambda settings: httpx.Client(
        transport=httpx.MockTransport(handler), base_url="http://oxi.example.net"))
    body = TestClient(web.app).get("/configs/sw1").text
    assert f'<td class="muted">{shown}</td>' in body
