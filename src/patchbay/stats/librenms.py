"""LibreNMS graph adapter: the existing /graph behavior, behind the registry."""

from __future__ import annotations

import sqlite3
from urllib.parse import quote

import httpx

from .. import db, limits
from . import GRAPH_IMAGES, StatsBackend, register

# LibreNMS ignores colour overrides for its classic RRD palette; graphs are
# SVG, so recolor on the way through to the patchbay palette. All three rrd
# slots per series (pale area, mid line, dark border) map to one tone: the
# legend square uses the dark slot, so anything less would disagree.
GRAPH_RECOLOR = {
    "#d7ffc7": "#58b9c3", "#90b040": "#58b9c3", "#608720": "#58b9c3",  # In
    "#e0e0ff": "#6d83c4", "#8080c0": "#6d83c4", "#606090": "#6d83c4",  # Out
    "#aa0000": "#cfa049",   # 95th-percentile line
    "#ff9999": "#46565c",   # major grid (rrd default red)
    "#a5a5a5": "#2f3b40",   # minor grid
    "#5e5e5e": "#556468",   # axes / ticks
    "#1f1f1f": "#2b383c",   # frame
    # health-graph series (LibreNMS's stock reds/oranges/mixed): remap onto
    # theme-adjacent hues, keeping every within-graph pairing distinct
    "#cc0000": "#58b9c3", "#008c00": "#6d83c4", "#4096ee": "#82aaff",
    "#aaaaaa": "#8fa0a5", "#008fea": "#82aaff", "#3cb371": "#7ec9a2",
    "#dc7201": "#cfa049", "#ffbe55": "#e0c084", "#36393d": "#556468",
    "#73880a": "#9aab4f", "#d01f3c": "#c76c8a", "#ff0084": "#d16ba5",
    # CPU-core gradient (oranges) -> teal-to-purple ramp
    "#e43c00": "#4db8c2", "#e74b00": "#5aa9cd", "#eb5b00": "#6d97d9",
    "#ef6a00": "#8285dd", "#f37900": "#9877d6", "#f78800": "#ad68c6",
}


def _recolor_svg(svg: str) -> str:
    import re

    def sub(m: re.Match[str]) -> str:
        try:
            hx = "#" + "".join(
                f"{round(float(p.strip().rstrip('%')) * 2.55):02x}"
                for p in m.group(1).split(","))
        except ValueError:
            return m.group(0)
        return GRAPH_RECOLOR.get(hx, m.group(0))

    return re.sub(r"rgb\(([\d.%, ]+)\)", sub, svg)


def _add_zero_line(svg: str) -> str:
    """rrdtool's zero grid line gets painted over by the area fills. The In
    area's polygon sits on zero, so its lowest edge IS the zero pixel row —
    redraw a line there, on top."""
    import re
    area = re.search(r'fill="#58b9c3" fill-opacity="1" d="([^"]+)"', svg)
    if not area:
        return svg
    # path data is strictly (cmd x y)*: odd-indexed numbers are the ys
    nums = re.findall(r"[-\d.]+", area.group(1))
    y0 = max(float(v) for v in nums[1::2])
    # the x-extent comes from the horizontal frame line (the one whose xs differ)
    for m in re.finditer(r'stroke="#2b383c"[^/]{0,300}?d="M ([\d.]+) [\d.]+ L ([\d.]+) [\d.]+', svg):
        x1, x2 = sorted(float(v) for v in m.groups())
        if x1 != x2:
            line = (f'<path fill="none" stroke-width="1" stroke="#6c7f85" '
                    f'd="M {x1} {y0} L {x2} {y0}"/>')
            return svg.replace("</svg>", line + "</svg>")
    return svg


def _librenms_graph_candidates(conn, device: str) -> list[str] | None:
    """Names to ask LibreNMS for a patchbay device's graphs, best first; None
    when the device can't be resolved to exactly one known device.

    The cached LibreNMS device list is matched in fixed tiers, and the first
    tier that matches anything decides: hostname equal to the name (ignoring
    case), hostname equal once the DNS domain is dropped, then sysName equal
    either way. More than one device in the deciding tier means the name is
    ambiguous, and no graph beats the wrong device's graph. Disabled and
    ignored LibreNMS devices don't take part. With no match in LibreNMS's list,
    only a device patchbay itself knows (its name or an alias, in any letter
    case) is asked for by name."""
    import json as _json

    from ..normalize import canonical_name
    want = (device or "").strip().rstrip(".").lower()
    if not want:
        return None
    want_c = canonical_name(want)
    raw = conn.execute(
        "SELECT payload FROM raw_payloads WHERE source='librenms' AND "
        "endpoint='devices' ORDER BY fetched_at DESC LIMIT 1").fetchone()
    entries = []
    if raw:
        try:
            entries = [d for d in _json.loads(raw["payload"]) if isinstance(d, dict)]
        except ValueError:
            entries = []

    def flagged(v):
        return str(v).strip().lower() not in ("", "0", "false", "none")

    entries = [d for d in entries
               if not (flagged(d.get("disabled", 0)) or flagged(d.get("ignore", 0)))]

    def lower(v):
        return str(v).strip().rstrip(".").lower() if v else ""

    def dropped(v):
        return canonical_name(str(v)) if v else ""
    tiers = (
        lambda d: lower(d.get("hostname")) == want,
        lambda d: dropped(d.get("hostname")) == want_c,
        lambda d: lower(d.get("sysName")) == want or dropped(d.get("sysName")) == want_c,
    )
    for test in tiers:
        hits = [d for d in entries if test(d)]
        if not hits:
            continue
        if len({str(d.get("device_id", id(d))) for d in hits}) > 1:
            return None
        d = hits[0]
        cands: list[str] = []
        for n in (d.get("hostname"), d.get("sysName"), d.get("device_id")):
            n = str(n).strip() if n is not None else ""
            if n and n not in (".", "..") and n not in cands:
                cands.append(n)
        return cands or None
    name = conn.execute(
        "SELECT name FROM devices WHERE lower(name) = ? "
        "UNION SELECT canonical FROM aliases WHERE lower(alias) = ? "
        "UNION SELECT canonical FROM aliases WHERE lower(alias) = ? "
        "UNION SELECT name FROM devices WHERE lower(name) = ?",
        (want, want, want_c, want_c)).fetchone()
    if not name:
        return None
    name = name[0]
    cands = [name] + [r["alias"] for r in conn.execute(
        "SELECT alias FROM aliases WHERE canonical = ?", (name,))]
    return [c for c in cands if c and c not in (".", "..")]


def _configured(settings) -> bool:
    return bool(settings.librenms_url and settings.librenms_token)


def _fetch_graph(settings, device: str, iface: str | None, gtype: str,
                 hours: int = 24, w: int = 700,
                 timeout: float | httpx.Timeout = 20,
                 ) -> tuple[bytes | str, str] | None:
    if not _configured(settings):
        return None
    conn = sqlite3.connect(settings.db_path)
    conn.row_factory = sqlite3.Row
    try:
        db.init(conn)
        # patchbay names are canonical (sysName, no DNS domain); LibreNMS knows
        # devices by hostname (FQDN or IP) and sometimes sysName. Only ids that
        # LibreNMS itself reported are sent on, never the requested name, so
        # the proxy can't be pointed at an arbitrary LibreNMS device.
        cands = _librenms_graph_candidates(conn, device)
        if cands is None:
            return None
    finally:
        conn.close()
    with limits.page_client(settings, "librenms", timeout) as client:
        for cand in cands:
            if iface is None:
                # only render health graphs backed by actual sensors — the
                # image endpoint happily draws empty axes for absent data
                hr = client.get(
                    f"{settings.librenms_url.rstrip('/')}/api/v0/devices/"
                    f"{quote(cand, safe='')}/health/{gtype}",
                    headers={"X-Auth-Token": settings.librenms_token})
                try:
                    if hr.status_code != 200 or not hr.json().get("graphs"):
                        continue
                except ValueError:  # 200 + non-JSON (proxy error page)
                    continue
            path = (f"devices/{quote(cand, safe='')}/{gtype}" if iface is None
                    else f"devices/{quote(cand, safe='')}/ports/"
                         f"{quote(iface, safe='')}/{gtype}")
            r = client.get(
                f"{settings.librenms_url.rstrip('/')}/api/v0/{path}",
                params={"from": f"-{max(1, min(int(hours), 8760))}h",
                        "width": max(200, min(int(w), 1000)), "height": 220,
                        # LibreNMS forwards rrdtool color overrides — restyle
                        # the graph to the patchbay palette (dark card, light
                        # text) instead of rrdtool's white default
                        "bg": "1a2326ff", "canvas": "12191bff",
                        "font": "dde6e8ff", "frame": "2b383cff",
                        "arrow": "8fa0a5ff", "grid": "8fa0a540",
                        "mgrid": "8fa0a580",
                        "shadea": "1a2326ff", "shadeb": "1a2326ff"},
                headers={"X-Auth-Token": settings.librenms_token})
            ctype = r.headers.get("content-type", "").partition(";")[0].strip().lower()
            if r.status_code == 200 and ctype in GRAPH_IMAGES:
                body: bytes | str = r.content
                if ctype == "image/svg+xml":
                    body = _add_zero_line(_recolor_svg(r.text))
                return body, ctype
    return None


register(StatsBackend(
    name="librenms",
    title="LibreNMS",
    capabilities=frozenset({"graphs", "rates", "health"}),
    configured=_configured,
    fetch_graph=_fetch_graph,
    rrd_captions=True,
))
