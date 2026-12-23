"""Statistics backend seam and the Grafana/Prometheus adapter."""

from __future__ import annotations

import dataclasses
import sqlite3
from urllib.parse import parse_qs

import httpx
import pytest

from patchbay import limits, stats
from patchbay.config import load_settings
from patchbay.stats import grafana

TOKEN = "FAKE-" + "tok3n-canary"


def _settings(clean_env, **overrides):
    return dataclasses.replace(
        load_settings(), stats_backend="grafana",
        grafana_url="https://grafana.example.net", grafana_token=TOKEN,
        grafana_datasource="mimir", grafana_dashboard="patchbay", **overrides)


def test_builtin_backends_register_and_selection_is_explicit():
    assert {"librenms", "grafana"} <= set(stats.BACKENDS)
    assert stats.DEFAULT_BACKEND == "librenms"


def test_librenms_remains_default_and_grafana_is_opt_in(clean_env):
    s = load_settings()
    assert s.stats_backend == "librenms"
    assert stats.backend_for(s).name == "librenms"
    assert stats.backend_for(dataclasses.replace(s, stats_backend="grafana")).name == "grafana"


def test_grafana_port_graph_resolves_device_and_renders_png(clean_env):
    s = _settings(clean_env)
    seen = []
    results = {
        'sysName{job="snmp"}': [{"metric": {"sysName": "AP Office",
                                             "device": "ap-office"}, "value": [0, "1"]}],
    }
    def handle(request):
        seen.append(request)
        if "/api/v1/query" in request.url.path:
            q = parse_qs(request.url.query.decode())["query"][0]
            if q.startswith("sysName"):
                return httpx.Response(200, json={"status": "success", "data": {"result": results[q]}})
            return httpx.Response(200, json={"status": "success", "data": {"result": [
                {"metric": {"device": "ap-office", "ifDescr": "eth0.1", "series": "In"},
                 "value": [0, "123"]}]}})
        return httpx.Response(200, headers={"Content-Type": "image/png"}, content=b"\x89PNG")

    client = httpx.Client(transport=httpx.MockTransport(handle))
    got = grafana._fetch_graph(s, "AP Office", "eth0.1", "port_bits", 24, 620, client=client)
    assert got == (b"\x89PNG", "image/png")
    queries = [parse_qs(r.url.query.decode())["query"][0]
               for r in seen if "/api/v1/query" in r.url.path]
    assert any(q == 'sysName{job="snmp"}' for q in queries)
    expr = next(q for q in queries if "ifHCInOctets" in q)
    assert 'device="ap-office"' in expr and 'ifDescr="eth0.1"' in expr
    assert "ifInOctets" in expr and 'series", "In"' in expr
    # Out is drawn below the axis (negative-Y), not in the same direction as In.
    assert '-1 * (' in expr and 'series", "Out"' in expr
    render_req = next(r for r in seen if r.url.path.startswith("/render/"))
    assert render_req.headers["Authorization"] == f"Bearer {TOKEN}"
    params = parse_qs(render_req.url.query.decode())
    assert params["panelId"] == ["1"]
    assert params["var-title"] == ["AP Office eth0.1"]
    assert params["var-expr"] == [expr]


def test_grafana_panels_and_units_follow_graph_type(clean_env):
    s = _settings(clean_env)
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, headers={"Content-Type": "image/png"},
                              content=b"PNG")

    client = httpx.Client(transport=httpx.MockTransport(handle))
    for gtype, panel in (("port_bits", "1"), ("port_upkts", "2"),
                          ("port_errors", "2"), ("device_processor", "3"),
                          ("device_temperature", "4")):
        grafana._render(s, "up", 24, 620, 20, panel_id=grafana.PANEL_IDS[gtype],
                        title="AP Office eth0.1", client=client)
        params = parse_qs(seen[-1].url.query.decode())
        assert params["panelId"] == [panel]
        assert params["var-title"] == ["AP Office eth0.1"]

    upkts = grafana._port_upkts("ap-office", "eth0.1", 24)
    assert '-1 *' in upkts and 'series", "Out"' in upkts


def test_grafana_titles_describe_health_graphs():
    assert grafana._title("opnsense", None, "device_processor") == "opnsense CPU utilization"
    assert grafana._title("opnsense", None, "device_mempool") == "opnsense memory utilization"
    assert grafana._title("opnsense", None, "device_storage") == "opnsense storage utilization"
    assert grafana._title("opnsense", None, "device_temperature") == "opnsense temperature"
    assert grafana._title("AP Office", "eth0.1", "port_bits") == "AP Office eth0.1"


def test_grafana_without_data_returns_none_without_rendering(clean_env):
    s = _settings(clean_env)
    seen = []

    def handle(request):
        seen.append(request)
        if "/api/v1/query" in request.url.path:
            q = parse_qs(request.url.query.decode())["query"][0]
            if q.startswith("sysName"):
                return httpx.Response(200, json={"status": "success", "data": {"result": [
                    {"metric": {"sysName": "AP Office", "device": "ap-office"}, "value": [0, "1"]}]}})
            return httpx.Response(200, json={"status": "success", "data": {"result": []}})
        return httpx.Response(500)

    client = httpx.Client(transport=httpx.MockTransport(handle))
    assert grafana._fetch_graph(s, "AP Office", "eth0.1", "port_bits", 24, 620, client=client) is None
    assert not any(r.url.path.startswith("/render/") for r in seen)


def test_grafana_health_uses_omada_and_opnsense_presets(clean_env):
    s = _settings(clean_env)
    seen = []

    def handle(request):
        seen.append(request)
        if "/api/v1/query" in request.url.path:
            q = parse_qs(request.url.query.decode())["query"][0]
            if q.startswith("device_info"):
                return httpx.Response(200, json={"status": "success", "data": {"result": [
                    {"metric": {"deviceName": "AP Office",
                                "macAddress": "34-60-F9-A9-C6-AC"}, "value": [0, "1"]}]}})
            if q.startswith("node_uname_info"):
                return httpx.Response(200, json={"status": "success", "data": {"result": [
                    {"metric": {"nodename": "opnsense", "instance": "192.0.2.1:9100"},
                     "value": [0, "1"]}]}})
            return httpx.Response(200, json={"status": "success", "data": {"result": [
                {"metric": {"x": "y"}, "value": [0, "42"]}]}})
        return httpx.Response(200, headers={"Content-Type": "image/png"}, content=b"PNG")

    client = httpx.Client(transport=httpx.MockTransport(handle))
    assert grafana._expr(s, "AP Office", None, "device_processor", 24, 20, client=client) == \
        'max by (macAddress) (cpu_usage{job="omada-exporter",macAddress="34-60-F9-A9-C6-AC"})'
    exprs = []
    for gtype in ("device_processor", "device_mempool", "device_storage", "device_temperature"):
        exprs.append(grafana._expr(s, "opnsense", None, gtype, 24, 20, client=client))
    assert "node_cpu_seconds_total" in exprs[0]
    assert "opnsense_memory_used_bytes" in exprs[1]
    assert "opnsense_disk_used_bytes" in exprs[2]
    assert "opnsense_temperature_celsius" in exprs[3]
    # a device with no health metrics gets no expression
    assert grafana._expr(s, "switch-rack", None, "device_temperature", 24, 20, client=client) is None


def test_grafana_render_errors_are_backend_errors(clean_env):
    s = _settings(clean_env)
    seen = []

    def handle(request):
        seen.append(request)
        if "/api/v1/query" in request.url.path:
            q = parse_qs(request.url.query.decode())["query"][0]
            if q.startswith("sysName"):
                return httpx.Response(200, json={"status": "success", "data": {"result": [
                    {"metric": {"sysName": "AP Office", "device": "ap-office"}, "value": [0, "1"]}]}})
            return httpx.Response(200, json={"status": "success", "data": {"result": [
                {"metric": {}, "value": [0, "1"]}]}})
        return httpx.Response(503, text="renderer down")

    client = httpx.Client(transport=httpx.MockTransport(handle))
    with pytest.raises(stats.GraphSourceError) as e:
        grafana._fetch_graph(s, "AP Office", "eth0.1", "port_bits", 24, 620, client=client)
    assert "503" in str(e.value)


def test_dispatcher_wraps_grafana_request_errors(clean_env, monkeypatch):
    s = _settings(clean_env)

    class Boom:
        def __enter__(self):
            raise httpx.ConnectError("refused")

        def __exit__(self, *a):
            pass

    monkeypatch.setattr(limits, "page_client", lambda *a, **k: Boom())
    with pytest.raises(stats.GraphSourceError) as e:
        stats.fetch_graph_image(s, "AP Office", "eth0.1", "port_bits")
    assert str(e.value) == "ConnectError"


def test_grafana_source_probe_reads_datasources(clean_env, monkeypatch):
    from patchbay import source_check
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=[{"uid": "mimir", "type": "prometheus"}])

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: real(
        *a, **{**k, "transport": httpx.MockTransport(handler)}))
    s = dataclasses.replace(load_settings(), grafana_url="https://grafana.example.net",
                            grafana_token=TOKEN)
    ok, text = source_check.check("grafana", s)
    assert ok and seen[0].url.path == "/api/datasources"
    assert seen[0].headers["Authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in text


def test_grafana_queries_do_not_leak_token_into_errors(clean_env):
    s = _settings(clean_env)
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(401, json={"message": "bad " + TOKEN})

    client = httpx.Client(transport=httpx.MockTransport(handle))
    with pytest.raises(stats.GraphSourceError) as e:
        grafana._fetch_graph(s, "AP Office", "eth0.1", "port_bits", 24, 620, client=client)
    assert TOKEN not in str(e.value) and "401" in str(e.value)


def test_grafana_rate_collection_writes_only_known_interfaces(clean_env, tmp_path):
    from patchbay import db
    from patchbay.collectors import grafana as collector_mod

    s = _settings(clean_env, stats_rate_poll=True)
    conn = sqlite3.connect(str(tmp_path / "rates.db"))
    conn.row_factory = sqlite3.Row
    db.init(conn)
    dev_id = db.upsert_device(conn, name="AP Office", source="omada", role="ap")
    db.upsert_interface(conn, device_id=dev_id, name="eth0.1", source="omada",
                        oper_status="up", speed_bps=1_000_000_000)
    conn.commit()

    seen = []

    def handle(request):
        seen.append(request)
        assert request.method == "GET"
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        q = parse_qs(request.url.query.decode())["query"][0]
        if q.startswith("sysName"):
            res = [{"metric": {"sysName": "AP Office", "device": "ap-office"},
                    "value": [0, "1"]}]
        elif "ifHCInOctets" in q or "ifInOctets" in q:
            res = [{"metric": {"device": "ap-office", "ifDescr": "eth0.1"},
                    "value": [0, "800"]},
                   {"metric": {"device": "ap-office", "ifDescr": "veth0"},
                    "value": [0, "999"]}]
        elif "ifHCOutOctets" in q or "ifOutOctets" in q:
            res = [{"metric": {"device": "ap-office", "ifDescr": "eth0.1"},
                    "value": [0, "400"]}]
        elif "ifInErrors" in q:
            res = [{"metric": {"device": "ap-office", "ifDescr": "eth0.1"},
                    "value": [0, "0.5"]}]
        elif "ifOutErrors" in q:
            res = [{"metric": {"device": "ap-office", "ifDescr": "eth0.1"},
                    "value": [0, "1.5"]}]
        elif "ifInDiscards" in q:
            res = [{"metric": {"device": "ap-office", "ifDescr": "eth0.1"},
                    "value": [0, "2"]}]
        elif "ifOutDiscards" in q:
            res = [{"metric": {"device": "ap-office", "ifDescr": "eth0.1"},
                    "value": [0, "3"]}]
        elif "ifHighSpeed" in q or "ifSpeed" in q:
            res = [{"metric": {"device": "ap-office", "ifDescr": "eth0.1"},
                    "value": [0, "1000000000"]}]
        elif "ifOperStatus" in q:
            res = [{"metric": {"device": "ap-office", "ifDescr": "eth0.1"},
                    "value": [0, "1"]},
                   {"metric": {"device": "ap-office", "ifDescr": "veth0"},
                    "value": [0, "1"]}]
        else:
            res = []
        return httpx.Response(200, json={"status": "success", "data": {"result": res}})

    client = httpx.Client(transport=httpx.MockTransport(handle))
    ports, samples = grafana._rates_written(conn, s, 20, client=client)
    assert (ports, samples) == (1, 1)
    conn.commit()
    row = conn.execute("SELECT in_bps, out_bps, speed_bps, oper_status FROM interfaces "
                       "WHERE device_id=? AND name='eth0.1'", (dev_id,)).fetchone()
    assert row["in_bps"] == 800 and row["out_bps"] == 400
    assert row["speed_bps"] == 1_000_000_000 and row["oper_status"] == "up"
    hist = conn.execute("SELECT in_bps, out_bps, in_errors, out_errors, in_discards, "
                        "out_discards FROM rate_history").fetchall()
    assert len(hist) == 1 and hist[0]["out_errors"] == 1.5
    # the unknown veth0 was not added as an interface
    assert conn.execute("SELECT COUNT(*) FROM interfaces WHERE name='veth0'").fetchone()[0] == 0
    # opt-in collector only appears when enabled
    assert not collector_mod.grafana.configured(
        dataclasses.replace(s, stats_rate_poll=False))
    assert collector_mod.grafana.configured(s)
    conn.close()
