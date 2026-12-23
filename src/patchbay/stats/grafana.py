"""Grafana statistics adapter.

Queries a Prometheus-compatible datasource through Grafana's datasource proxy
(`/api/datasources/proxy/uid/<uid>/api/v1/...) with a read-only
service-account token, resolves patchbay device/interface names to exporter
labels, builds the PromQL for each graph type, and asks Grafana's `/render`
image endpoint for a rendered PNG from the configured dashboard.

The panel contract: dashboard UID from `settings.grafana_dashboard` (default
`patchbay`), panels 1-4 (bits/s, packets/s, percent, Celsius), textbox template
variable `expr` used as the panel target expression, and `title` used as the
panel title. Patchbay passes the full PromQL and series names via `var-expr`
and the device/interface name via `var-title`; the panel sets the legend from
the `series` label.
"""

from __future__ import annotations

import re
from urllib.parse import quote

import httpx

from .. import limits
from . import (
    DEVICE_GRAPH_TYPES,
    GRAPH_IMAGES,
    GraphSourceError,
    SettingSpec,
    SourceSpec,
    StatsBackend,
    register,
)

TOKEN_HEADERS = {"Accept": "application/json"}


def _need(ok: bool) -> None:
    if not ok:
        raise ValueError


def _uid_value(v) -> str:
    if not isinstance(v, str):
        raise ValueError("must be text in quotes")  # noqa: TRY004
    if any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF
           for c in v.strip()):
        raise ValueError("has a control character in it")
    if not v.strip():
        raise ValueError("is empty")
    v = v.strip()
    if len(v) > 128 or not re.fullmatch(r"[A-Za-z0-9_.-]+", v, re.ASCII):
        raise ValueError("must be a Grafana datasource UID, such as mimir")
    return v


def _probe(client: httpx.Client, s) -> None:
    r = client.get(f"{s.grafana_url.rstrip('/')}/api/datasources",
                   headers={"Authorization": f"Bearer {s.grafana_token}"})
    r.raise_for_status()
    _need(isinstance(r.json(), list))


def _configured(settings) -> bool:
    return bool(getattr(settings, "grafana_url", None)
                and getattr(settings, "grafana_token", None)
                and getattr(settings, "grafana_datasource", None))


def _base(settings) -> str:
    return settings.grafana_url.rstrip("/")


def _headers(settings) -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.grafana_token}", **TOKEN_HEADERS}


def _uid(settings) -> str:
    return quote(settings.grafana_datasource, safe="")


def _q(value: object) -> str:
    """A PromQL label value, quoted and escaped."""
    return (str(value).replace("\\", "\\\\").replace('"', '\\"')
            .replace("\n", "\\n").replace("\r", "\\r"))


def _sel(**labels: object) -> str:
    return ",".join(f'{k}="{_q(v)}"' for k, v in labels.items() if v is not None)


def _instant(settings, expr: str, timeout, *, client: httpx.Client | None = None):
    """The result list of an instant PromQL query through the datasource
    proxy. Empty on a successful empty answer; GraphSourceError on an HTTP or
    JSON failure."""
    url = f"{_base(settings)}/api/datasources/proxy/uid/{_uid(settings)}/api/v1/query"
    params = {"query": expr}
    if client is not None:
        r = client.get(url, params=params, headers=_headers(settings))
    else:
        with limits.page_client(settings, "grafana", timeout) as c:
            r = c.get(url, params=params, headers=_headers(settings))
    if r.status_code in (401, 403):
        raise GraphSourceError(f"Grafana refused the request (HTTP {r.status_code})")
    if r.status_code >= 500:
        raise GraphSourceError(f"Grafana answered with HTTP {r.status_code}")
    if r.status_code != 200:
        return []
    try:
        body = r.json()
    except ValueError:
        raise GraphSourceError("Grafana did not answer with JSON") from None
    if not isinstance(body, dict) or body.get("status") != "success":
        return []
    data = body.get("data")
    result = data.get("result") if isinstance(data, dict) else None
    return result if isinstance(result, list) else []


def _range(settings, expr: str, start: float, end: float, step: str,
           timeout, *, client: httpx.Client | None = None) -> list[dict]:
    """Sample series of a range query; used by tests and a future rate
    step. Returns the Prometheus result list."""
    url = (f"{_base(settings)}/api/datasources/proxy/uid/{_uid(settings)}"
           "/api/v1/query_range")
    params = {"query": expr, "start": start, "end": end, "step": step}
    if client is not None:
        r = client.get(url, params=params, headers=_headers(settings))
    else:
        with limits.page_client(settings, "grafana", timeout) as c:
            r = c.get(url, params=params, headers=_headers(settings))
    if r.status_code != 200:
        if r.status_code >= 500:
            raise GraphSourceError(f"Grafana answered with HTTP {r.status_code}")
        return []
    body = r.json()
    if not isinstance(body, dict) or body.get("status") != "success":
        return []
    data = body.get("data")
    result = data.get("result") if isinstance(data, dict) else None
    return result if isinstance(result, list) else []


def _name_matches(label_value: object, device: str) -> bool:
    if not label_value:
        return False
    from ..normalize import canonical_name

    wanted = canonical_name(device)
    if canonical_name(str(label_value)) == wanted:
        return True
    # exporter labels are often slugs where patchbay has spaces
    return canonical_name(str(label_value).replace("-", "_")).replace("_", " ") == \
        wanted.replace("_", " ")


def _resolve_snmp(settings, device: str, timeout, client=None) -> str | None:
    """The `device` label on the snmp job for a patchbay device name. Uses
    the sysName metric's human name so slugs need no per-site alias list."""
    for res in _instant(settings, 'sysName{job="snmp"}', timeout, client=client):
        m = res.get("metric") or {}
        if _name_matches(m.get("sysName"), device) or _name_matches(m.get("device"), device):
            return m.get("device")
    return None


def _resolve_omada(settings, device: str, timeout, client=None) -> str | None:
    """The macAddress label for an Omada device's omada-exporter metrics."""
    for res in _instant(settings, 'device_info{job="omada-exporter"}', timeout, client=client):
        m = res.get("metric") or {}
        if _name_matches(m.get("deviceName"), device):
            return m.get("macAddress")
    return None


def _resolve_opnsense(settings, device: str, timeout, client=None):
    """(instance, opnsense_instance) for an OPNsense target, or None."""
    from ..normalize import canonical_name

    for res in _instant(settings, 'node_uname_info{job="opnsense"}', timeout, client=client):
        m = res.get("metric") or {}
        nodename = m.get("nodename")
        if _name_matches(nodename, device):
            return m.get("instance"), canonical_name(str(nodename))
    return None


def _lrc(expr: str, series: str) -> str:
    return f'label_replace({expr}, "series", "{_q(series)}", "", "")'


def _rate_fallback(sel: str, m64: str | None, m32: str, by: str = "device,ifDescr") -> str:
    """Rate of the 64-bit counter when the device has it, else the 32-bit
    one, with one label set so `or` drops the fallback when 64-bit exists."""
    parts = []
    if m64:
        parts.append(f"max by ({by}) (rate({m64}{{{sel}}}[5m]))")
    parts.append(f"max by ({by}) (rate({m32}{{{sel}}}[5m]))")
    return f"({' or '.join(parts)})"


def _p95_step(hours: int) -> str:
    h = max(1, min(int(hours), 8760))
    if h <= 24:
        return "5m"
    if h <= 168:
        return "30m"
    if h <= 720:
        return "2h"
    return "1d"


def _port_bits(dev_label: str, iface: str, hours: int) -> str:
    sel = _sel(job="snmp", device=dev_label, ifDescr=iface)
    base = _rate_fallback(sel, "ifHCInOctets", "ifInOctets")
    in_ = _lrc(base + " * 8", "In")
    # TX below the axis (negative-Y), as the other dashboards draw it.
    out_ = _lrc("-1 * (" + _rate_fallback(sel, "ifHCOutOctets", "ifOutOctets") + " * 8)", "Out")
    h = max(1, min(int(hours), 8760))
    p95 = _lrc(
        f"quantile_over_time(0.95, {base}[{h}h:{_p95_step(hours)}]) * 8",
        "95th pct")
    return f"{in_} or {out_} or {p95}"


def _port_upkts(dev_label: str, iface: str, hours: int) -> str:
    sel = _sel(job="snmp", device=dev_label, ifDescr=iface)
    in_ = _lrc(_rate_fallback(sel, "ifHCInUcastPkts", "ifInUcastPkts"), "In")
    out_ = _lrc("-1 * " + _rate_fallback(sel, "ifHCOutUcastPkts", "ifOutUcastPkts"), "Out")
    return f"{in_} or {out_}"


def _port_errors(dev_label: str, iface: str, hours: int) -> str:
    sel = _sel(job="snmp", device=dev_label, ifDescr=iface)
    parts = []
    for metric, series in (("ifInErrors", "Errors In"), ("ifOutErrors", "Errors Out"),
                           ("ifInDiscards", "Discards In"),
                           ("ifOutDiscards", "Discards Out")):
        base = f"max by (device,ifDescr) (rate({metric}{{{sel}}}[5m]))"
        parts.append(_lrc(base, series))
    return " or ".join(parts)


def _omada_mac_series(mac: str, metric: str) -> str:
    sel = _sel(job="omada-exporter", macAddress=mac)
    return f"max by (macAddress) ({metric}{{{sel}}})"


def _opnsense_processor(instance: str) -> str:
    sel = _sel(job="opnsense", instance=instance, mode="idle")
    return f"100 * (1 - avg by (instance) (rate(node_cpu_seconds_total{{{sel}}}[5m])))"


def _opnsense_mempool(opnsense_instance: str) -> str:
    sel = _sel(job="opnsense-exporter", opnsense_instance=opnsense_instance)
    used = f"sum by (opnsense_instance) (opnsense_memory_used_bytes{{{sel}}})"
    total = f"sum by (opnsense_instance) (opnsense_memory_total_bytes{{{sel}}})"
    return f"100 * ({used} / {total})"


def _opnsense_storage(opnsense_instance: str) -> str:
    sel = _sel(job="opnsense-exporter", opnsense_instance=opnsense_instance)
    used = (f"sum by (opnsense_instance) (opnsense_disk_used_bytes{{{sel},"
            "type!~\"tmpfs|devfs\"})")
    total = (f"sum by (opnsense_instance) (opnsense_disk_total_bytes{{{sel},"
             "type!~\"tmpfs|devfs\"})")
    return f"100 * ({used} / {total})"


def _opnsense_temperature(opnsense_instance: str) -> str:
    sel = _sel(job="opnsense-exporter", opnsense_instance=opnsense_instance)
    return f"max by (opnsense_instance) (opnsense_temperature_celsius{{{sel}}})"


def _health_expr(settings, device: str, gtype: str, timeout, client=None) -> str | None:
    mac = _resolve_omada(settings, device, timeout, client=client)
    if mac:
        if gtype == "device_processor":
            return _omada_mac_series(mac, "cpu_usage")
        if gtype == "device_mempool":
            return _omada_mac_series(mac, "memory_usage")
        return None
    opn = _resolve_opnsense(settings, device, timeout, client=client)
    if opn:
        instance, opnsense_instance = opn
        if instance is None:
            return None
        if gtype == "device_processor":
            return _opnsense_processor(instance)
        if gtype == "device_mempool":
            return _opnsense_mempool(opnsense_instance)
        if gtype == "device_storage":
            return _opnsense_storage(opnsense_instance)
        if gtype == "device_temperature":
            return _opnsense_temperature(opnsense_instance)
    return None


def _expr(settings, device: str, iface: str | None, gtype: str, hours: int,
          timeout, client=None) -> str | None:
    if gtype in DEVICE_GRAPH_TYPES:
        if iface is not None:
            return None
        return _health_expr(settings, device, gtype, timeout, client=client)
    if iface is None:
        return None
    dev_label = _resolve_snmp(settings, device, timeout, client=client)
    if not dev_label:
        return None
    if gtype == "port_bits":
        return _port_bits(dev_label, iface, hours)
    if gtype == "port_upkts":
        return _port_upkts(dev_label, iface, hours)
    if gtype == "port_errors":
        return _port_errors(dev_label, iface, hours)
    return None


PANEL_IDS = {
    "port_bits": "1",          # bits/s (Bps)
    "port_upkts": "2",         # packets/s (pps)
    "port_errors": "2",        # packets/s (pps)
    "device_processor": "3",  # percent
    "device_mempool": "3",    # percent
    "device_storage": "3",    # percent
    "device_temperature": "4",  # Celsius
}

GRAPH_TITLES = {
    "device_processor": "CPU utilization",
    "device_mempool": "memory utilization",
    "device_storage": "storage utilization",
    "device_temperature": "temperature",
}


def _title(device: str, iface: str | None, gtype: str) -> str:
    if gtype in GRAPH_TITLES:
        return f"{device} {GRAPH_TITLES[gtype]}"
    return f"{device} {iface}" if iface else device


def _render(settings, expr: str, hours: int, w: int, timeout,
            client: httpx.Client | None = None,
            panel_id: str = "1", title: str | None = None):
    """Ask Grafana's image renderer for a panel of the configured dashboard,
    with the PromQL in the dashboard's `expr` template variable and the
    device/interface name in its `title` variable."""
    dash = quote(settings.grafana_dashboard, safe="")
    path = f"/render/d-solo/{dash}/{dash}"
    params = {
        "panelId": panel_id,
        "from": f"now-{max(1, min(int(hours), 8760))}h",
        "to": "now",
        "var-expr": expr,
        "width": max(200, min(int(w), 1000)),
        "height": "220",
        "theme": "dark",
    }
    if title:
        params["var-title"] = title
    headers = {"Authorization": f"Bearer {settings.grafana_token}"}
    if client is not None:
        r = client.get(f"{_base(settings)}{path}", params=params, headers=headers)
    else:
        with limits.page_client(settings, "grafana", timeout) as c:
            r = c.get(f"{_base(settings)}{path}", params=params, headers=headers)
    if r.status_code in (401, 403):
        raise GraphSourceError(f"Grafana refused the request (HTTP {r.status_code})")
    if r.status_code >= 500:
        raise GraphSourceError(f"Grafana answered with HTTP {r.status_code}")
    if r.status_code != 200:
        return None
    ctype = r.headers.get("content-type", "").partition(";")[0].strip().lower()
    if ctype not in GRAPH_IMAGES:
        return None
    return r.content, ctype


def _fetch_graph(settings, device: str, iface: str | None, gtype: str,
                 hours: int = 24, w: int = 700,
                 timeout: float | httpx.Timeout = 20,
                 *, client: httpx.Client | None = None):
    if not _configured(settings):
        return None
    expr = _expr(settings, device, iface, gtype, hours, timeout, client=client)
    if not expr:
        return None
    # like LibreNMS's sensor check: don't render empty axes when a device has
    # no such data
    if not _instant(settings, expr, timeout, client=client):
        return None
    return _render(settings, expr, hours, w, timeout,
                   panel_id=PANEL_IDS.get(gtype, "1"),
                   title=_title(device, iface, gtype), client=client)




def _rates_written(conn, settings, timeout, client=None) -> tuple[int, int]:
    """One poll's rate sample collection: query every snmp interface's
    current rates, resolve only interfaces patchbay already knows (so
    container/virtual interfaces never enter), and write current rates plus
    rate_history. Returns (ports, samples)."""
    from .. import db
    from ..normalize import canonical_name

    rows = conn.execute(
        "SELECT d.id AS id, d.name AS dev, i.name AS iface FROM interfaces i "
        "JOIN devices d ON d.id = i.device_id").fetchall()
    by_device: dict[str, tuple[int, str, dict[str, str]]] = {}
    for r in rows:
        key = canonical_name(r["dev"])
        if key not in by_device:
            by_device[key] = (r["id"], r["dev"], {})
        by_device[key][2][r["iface"].casefold()] = r["iface"]

    def query(expr: str):
        return _instant(settings, expr, timeout, client=client)

    sysname = query('sysName{job="snmp"}')
    if not sysname:
        return 0, 0
    label_to_device: dict[str, tuple[int, str, dict[str, str]]] = {}
    for res in sysname:
        m = res.get("metric") or {}
        label = m.get("device")
        if not label:
            continue
        found = None
        for dev_id, dev_name, ifaces in by_device.values():
            if _name_matches(m.get("sysName"), dev_name) or _name_matches(label, dev_name):
                found = (dev_id, dev_name, ifaces)
                break
        if found:
            label_to_device[label] = found

    exprs = {
        "in_bps": ("(max by (device,ifDescr) (rate(ifHCInOctets{job=\"snmp\"}[5m])) or "
                   "max by (device,ifDescr) (rate(ifInOctets{job=\"snmp\"}[5m]))) * 8"),
        "out_bps": ("(max by (device,ifDescr) (rate(ifHCOutOctets{job=\"snmp\"}[5m])) or "
                    "max by (device,ifDescr) (rate(ifOutOctets{job=\"snmp\"}[5m]))) * 8"),
        "in_errors": "max by (device,ifDescr) (rate(ifInErrors{job=\"snmp\"}[5m]))",
        "out_errors": "max by (device,ifDescr) (rate(ifOutErrors{job=\"snmp\"}[5m]))",
        "in_discards": "max by (device,ifDescr) (rate(ifInDiscards{job=\"snmp\"}[5m]))",
        "out_discards": "max by (device,ifDescr) (rate(ifOutDiscards{job=\"snmp\"}[5m]))",
        "speed": ("(max by (device,ifDescr) (ifHighSpeed{job=\"snmp\"} * 1000000) or "
                  "max by (device,ifDescr) (ifSpeed{job=\"snmp\"}))"),
        "oper": "max by (device,ifDescr) (ifOperStatus{job=\"snmp\"})",
    }
    values: dict[str, dict[tuple[str, str], float]] = {}
    for key, expr in exprs.items():
        table: dict[tuple[str, str], float] = {}
        for res in query(expr):
            m = res.get("metric") or {}
            dev, iface = m.get("device"), m.get("ifDescr")
            if not dev or not iface:
                continue
            try:
                table[(dev, iface)] = float(res["value"][1])
            except (KeyError, IndexError, TypeError, ValueError):
                continue
        values[key] = table

    ports = samples = 0
    seen = set()
    for key in sorted(set().union(*(v.keys() for v in values.values()))):
        label, iface = key
        found = label_to_device.get(label)
        if not found:
            continue
        dev_id, dev_name, ifaces = found
        real_iface = ifaces.get(iface.casefold())
        oper = values["oper"].get(key)
        if real_iface is None or oper not in (1.0, 2.0):
            continue
        seen.add((dev_name, real_iface))
        ports += 1
        speed = values["speed"].get(key)
        speed_bps = int(speed) if speed and speed > 0 else None
        if oper == 2.0:
            db.upsert_interface(conn, device_id=dev_id, name=real_iface,
                                source="grafana", reports_rates=True,
                                oper_status="down", in_bps=None, out_bps=None)
            continue
        in_bps = values["in_bps"].get(key)
        out_bps = values["out_bps"].get(key)
        in_err = values["in_errors"].get(key)
        out_err = values["out_errors"].get(key)
        in_disc = values["in_discards"].get(key)
        out_disc = values["out_discards"].get(key)
        db.upsert_interface(
            conn, device_id=dev_id, name=real_iface, source="grafana",
            reports_rates=True, oper_status="up", speed_bps=speed_bps,
            in_bps=None if in_bps is None else round(in_bps),
            out_bps=None if out_bps is None else round(out_bps),
        )
        if db.record_rates(
                conn, dev_name, real_iface,
                in_bps=None if in_bps is None else round(in_bps),
                out_bps=None if out_bps is None else round(out_bps),
                in_errors=in_err, out_errors=out_err,
                in_discards=in_disc, out_discards=out_disc,
                speed_bps=speed_bps):
            samples += 1
    return ports, samples


def _collect_rates(settings, conn) -> str:
    if not _configured(settings):
        raise RuntimeError("Grafana is not configured")
    ports, samples = _rates_written(conn, settings, 20)
    if not ports:
        return "no snmp port rates matched patchbay interfaces"
    return f"{ports} ports, {samples} rate samples"


register(StatsBackend(
    name="grafana",
    title="Grafana",
    capabilities=frozenset({"graphs", "health", "rates"}),
    configured=_configured,
    fetch_graph=_fetch_graph,
    collect_rates=_collect_rates,
    probe=_probe,
    settings=(
        SettingSpec(
            name="grafana_datasource", default=None, check=_uid_value,
            title="Grafana datasource UID",
            help="The UID of the Prometheus-compatible datasource in Grafana, such as "
                 "mimir or victoriametrics."),
        SettingSpec(
            name="grafana_dashboard", default="patchbay", check=_uid_value,
            title="Grafana dashboard UID",
            help="The dashboard that holds the graph panel, rendered through Grafana's "
                 "image renderer. The default is the patchbay dashboard."),
    ),
    source=SourceSpec(
        title="Grafana", address="grafana_url",
        parts={"token": "grafana_token"},
        vars={"grafana_url": (), "grafana_token": ()},
        part_labels={"token": ("Service account token", True)},
        example="https://grafana.example.net",
        hint="Create a read-only service-account token. The datasource UID is set under "
             "Settings, Statistics.",
        search="Graphs via Grafana's datasource proxy and renderer.",
        url=True,
    ),
))
