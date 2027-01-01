"""patchbay web UI — Phase 2: health dashboard + device drill-down.

Server-rendered, reads the SQLite model the collectors maintain. Run with
`patchbay web` (or uvicorn patchbay.web:app).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import ipaddress
import json
import logging
import math
import os
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from importlib import resources
from pathlib import Path
from typing import Any, Iterable, Mapping
from urllib.parse import quote, urlencode

import httpx
from markupsafe import Markup, escape

from fastapi import Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect

from . import addresses, alert_view, alerting, db, expected_tunnels, known_cables, link_sources, silences, source_kinds, transports
from . import access, config, mcp_token, readonly, rotation
from . import devices as managed_devices
from . import neighbors, snmp_rotation, wizard
from .dns_fallback import name_key
from .normalize import canonical_name
from . import backup_state, chosen_roles, config_backup, config_view, device_form, device_view, dns_fallback, limits, name_lookup, routed, settings_nav, settings_store, settings_view, shortcuts
from . import (managed, pins, premigrate, review, scheduled_backup, source_check, source_view, sources, spare_ports,
               stack, stack_health, update_check, upgrade_notes)
from .attention import (CATEGORIES, DEVICE_ROLES, default_routes, device_dot, device_dot_title, DEVICE_STALE_S, EVENT_WINDOW_S, OVERVIEW_ROLES,
                        device_status_word,
                        PORT_DOWN_STATES, STALE_MIN,
                        current_gateways, device_totals, drift_report, gateway_devices,
                        gateway_totals,
                        gateway_state, human_age, human_size, human_speed, ip_sort_key, ipam_link,
                        link_speed_bps, other_devices, poll_age, source_ages, speed_tier, worst_count)
from .config import (POLL_INTERVAL_DEFAULT, UNREADABLE, environment, load_settings,
                     stored_settings)
from .place import device_label, unmanaged_label
from .timefmt import local_time, local_zone
from .words import counted, role_label
from .normalize import (Aliases, no_vlan_ports, resolve_declarations, stored_name_resolver,
                        unmanaged_feeds)

TEMPLATES_DIR = Path(__file__).parent / "templates"

from .ports import port_kind
from .vault import WEBHOOK, KeyProblem, Vault, is_sealed, key_file

from . import mcp_server
from contextlib import asynccontextmanager


@asynccontextmanager
async def _lifespan(_app):
    # the MCP endpoint's session manager (ADR-0004) lives as long as the app
    async with mcp_server.http_endpoint.run():
        yield


app = FastAPI(title="patchbay", lifespan=_lifespan)


BUSY_TEXT = db.BUSY_TEXT
_is_busy = db.is_busy


def _busy_response(request: Request) -> Response:
    """503 with Retry-After, in the shape the caller reads (auth.refuse)."""
    return auth.refuse(request, BUSY_TEXT, 503, {"Retry-After": "5"})


@app.exception_handler(sqlite3.OperationalError)
async def _database_busy(request: Request, exc: sqlite3.OperationalError):
    """A write that waited out the busy timeout is a retry, not a crash:
    503 says so (#109). A database that is gone (#716) is one too, with
    its own text. Any other database error stays a 500."""
    if isinstance(exc, db.Missing):
        return auth.refuse(request, db.MISSING_TEXT, 503)
    if _is_busy(exc):
        return _busy_response(request)
    raise exc


# the headings of the error page (#619), by status
_ERROR_HEADINGS = {403: "You can't open this page", 404: "Page not found",
                   409: "That can't be done right now", 503: "Not available right now"}


def _wants_page(request: Request) -> bool:
    """A person's browser asked for a page: it takes HTML and never asked for
    JSON. Scripts, the pages' own fetch() calls (`*/*`), and the addresses
    that answer to programs keep JSON."""
    takes = set()       # the media types in Accept; q=0 refuses one
    for part in request.headers.get("accept", "").lower().split(","):
        name, *params = (p.strip() for p in part.split(";"))
        q = next((p[2:] for p in params if p.startswith("q=")), "1")
        if q.strip("0."):
            takes.add(name)
    path = auth.route_path(request)
    return ("text/html" in takes and "application/json" not in takes
            and path.partition("/")[2].partition("/")[0] not in ("api", "healthz", "metrics")
            and not auth.is_mcp(path))


def _database_locked(path: str) -> bool:
    """Whether one short read finds the database locked."""
    try:
        conn = db.open_plain(path, 1)
        try:
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        finally:
            conn.close()
    except sqlite3.Error as e:
        return _is_busy(e)
    return False


def _error_page(request: Request, status: int, detail: str) -> Response:
    """A refusal as a page in the shell (#619). Someone who isn't signed in
    gets no rail and no message: the message can name a device. So does
    anyone while the database is busy, and then nothing more reads it: each
    read would wait out its own timeout."""
    settings = load_settings(read_db=False)
    busy = _database_locked(settings.db_path)
    if busy:
        request.scope["patchbay.no_reads"] = True
    bare = bool(busy or settings.setup or settings.signin_unreadable
                or (settings.auth_mode != "none" and not getattr(request.state, "auth", None)))
    if detail in ("Not Found", "Method Not Allowed"):
        message = "There is no page at this address." if status == 404 else ""
    else:       # "patchbay" is never capitalized
        message = detail if detail.startswith("patchbay") else detail[:1].upper() + detail[1:]
    response = templates.TemplateResponse(request, "error.html", {
        "heading": _ERROR_HEADINGS.get(status, "Something went wrong"),
        "message": "" if bare else message, "bare": bare}, status_code=status)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(StarletteHTTPException)
async def _refused_form(request: Request, exc: StarletteHTTPException):
    """A refusal of a Settings form that the browser posted is a page with
    the message, not the JSON that a script reads (#554), and so is any
    refusal of a page that a browser asked for (#619). The Settings page's
    own script posts JSON and still gets JSON."""
    from fastapi.exception_handlers import http_exception_handler
    from starlette.concurrency import run_in_threadpool

    form = request.headers.get("content-type", "").startswith(
        ("application/x-www-form-urlencoded", "multipart/form-data"))
    if not isinstance(exc.detail, str) or exc.status_code < 400:
        return await http_exception_handler(request, exc)
    if request.method == "POST" and form and request.url.path.startswith("/settings/"):
        response = _login_refused(request, exc.status_code, exc.detail, heading="Nothing changed")
    elif _wants_page(request):
        response = await run_in_threadpool(_error_page, request, exc.status_code, exc.detail)
    else:
        return await http_exception_handler(request, exc)
    response.headers.update(exc.headers or {})
    return response


def _alert_badge(conn) -> dict | None:
    """The Alerts rail entry's count (#118) and its worst severity, or None
    at zero. `alerting.open_count` says what it counts and how that differs
    from the Active tab."""
    by_sev = alerting.open_count(conn)
    n = sum(by_sev.values())
    if not n:
        return None
    sev = next((s for s in ("crit", "warn") if by_sev.get(s)), "info")
    return {"n": n, "sev": sev, "crit": by_sev.get("crit", 0),
            "warn": by_sev.get("warn", 0)}


def _shell_context(request: Request) -> dict:
    """Context every page gets: the rail's totals (#46, #567), the
    Alerts count (#118) and the top bar's ages (#597). One aggregate read each per render — the rail is
    on every page, so neither can depend on which handler built the page,
    and neither may fail the page (a missing table reads as nothing)."""
    ctx = {"totals": None, "gateway_totals": None, "alert_badge": None}
    if request.scope.get("patchbay.no_reads"):
        return ctx
    try:
        conn = _conn()
    except Exception:
        return ctx
    try:
        for key, read in (("totals", device_totals), ("gateway_totals", gateway_totals),
                          ("alert_badge", _alert_badge)):
            try:
                ctx[key] = read(conn)
            except sqlite3.Error:
                pass
        # The top bar's poll time, data age and auto-refresh toggle (#597).
        # Here, not in each handler, so no page can forget them. Decided on
        # the sign-in result, not the path: only when setup is done and the
        # visitor is signed in (or sign-in is off). Anyone else gets no
        # source detail.
        settings = load_settings()
        # A fragment (a template named _*) never shows the top bar.
        page = not str(request.scope.get("patchbay.template", "")).startswith("_")
        # an unreadable sign-in mode reads "none": it says nothing about who asks
        if page and not settings.setup and not settings.signin_unreadable and (
                settings.auth_mode == "none" or getattr(request.state, "auth", None)):
            try:
                ctx.update(_header(conn, settings))
            except sqlite3.Error:
                pass
        return ctx
    finally:
        conn.close()


class _Templates(Jinja2Templates):
    def TemplateResponse(self, request, name, *args, **kwargs):
        # the context processor reads which template is rendering (#597)
        request.scope["patchbay.template"] = name
        return super().TemplateResponse(request, name, *args, **kwargs)


templates = _Templates(directory=str(TEMPLATES_DIR),
                       context_processors=[_shell_context])


def _build_version() -> str:
    """What's actually running, shown in the page header so 'which version is
    the NAS on?' has an answer.

    A tagged release is just its version: `0.3.0`. Anything else leads with
    the release number and appends the build that produced it —
    `0.3.0+01e851e`, plus `-dirty` when a checkout has uncommitted changes —
    because between tags the version alone can't distinguish two builds, and
    the commit alone doesn't say which release you're near. CI stamps release
    images with the bare version and branch images with the short SHA (via
    PATCHBAY_BUILD); a checkout asks its own git.
    """
    import os

    from . import __version__

    # 'dev' is the Dockerfile's ARG placeholder, not an answer. Rendering it
    # put the word "dev" beside the name for anyone who built the image
    # without passing GIT_SHA, which reads as unfinished software.
    build = os.environ.get("PATCHBAY_BUILD")
    if not build or build == "dev":
        try:
            import subprocess

            # git runs what its variables name, and this process's environment
            # holds what load_settings copied from the env file (#664)
            own = {k: os.environ[k] for k in ("PATH", "HOME") if k in os.environ}

            def _git(*args: str) -> str:
                return subprocess.run(
                    ["git", "-C", str(Path(__file__).parent), *args], env=own,
                    capture_output=True, text=True, timeout=3).stdout.strip()

            build = _git("rev-parse", "--short", "HEAD")
            if build:
                dirty = bool(_git("status", "--porcelain"))
                # a clean checkout sitting exactly on its own release tag IS
                # the release — same rule as a CI release image
                if not dirty and _git("describe", "--tags",
                                      "--exact-match") == f"v{__version__}":
                    return __version__
                if dirty:
                    build += "-dirty"
        except Exception:
            build = ""
    if not build:
        return __version__
    # A build stamp that already names the version replaces it rather than
    # doubling it: CI's release stamp PATCHBAY_BUILD=0.3.0 renders bare, and
    # an explicit 0.3.0+abc123 renders as given.
    return build if build.startswith(__version__) else f"{__version__}+{build}"


BUILD = _build_version()
templates.env.globals["BUILD"] = BUILD
# which commands a page shows: the Podman units' or Compose's (#672)
templates.env.globals["under_podman"] = lambda: stack.under_podman(os.environ)
# in the stack, `patchbay` commands run in the container, not on the host
templates.env.globals["in_stack"] = lambda: (stack.revision(os.environ) is not None
                                             or stack.under_podman(os.environ))


def settings_link(text: str, section: str) -> Markup:
    """Text that sends someone to Settings, with that word as a link to the
    section. The rest can quote the network, so it is escaped."""
    return escape(text).replace("on Settings", Markup(
        'on <a href="{}">Settings</a>').format(settings_nav.url(section)))


templates.env.filters["settings_link"] = settings_link


def code(text: str) -> Markup:
    """An engine message's `command` as code, the rest escaped."""
    return Markup(re.sub(r"`([^`]+)`", r'<span class="mono">\1</span>', str(escape(text))))


templates.env.filters["code"] = code
templates.env.filters["role_label"] = role_label
templates.env.filters["counted"] = counted
# `titles` has the plugins' titles, by source (source_kinds.Kinds.titles)
templates.env.filters["source_title"] = lambda name, titles=None: (titles or {}).get(name) or getattr(
    sources.SOURCES.get(name), "title", name)
templates.env.filters["silence_detail"] = lambda detail, key: silences.shown_detail(detail, key, CATEGORIES)
# the address of a part of Settings, by the anchor that the single page had (#447)
templates.env.globals["settings_url"] = settings_nav.url
templates.env.globals["public_address"] = name_lookup.public_address
templates.env.globals["group_url"] = settings_nav.group_url
templates.env.filters["speed"] = human_speed
# where an inferred unmanaged switch hangs, not its stored name (#584)
templates.env.filters["devlabel"] = device_label
templates.env.filters["age"] = human_age


def ago(ts) -> str:
    """How long ago an epoch time was, as human_age words it (#468)."""
    return human_age(max(0, (db.now() - ts) / 60)) if ts else ""


templates.env.filters["stamp"] = local_time
templates.env.filters["size"] = human_size
templates.env.globals["local_zone"] = local_zone
templates.env.filters["ago"] = ago
templates.env.filters["best_address"] = addresses.best
templates.env.globals["ADDRESS_SCOPES"] = db.ADDRESS_SCOPES


def reading(value: str, unit: str) -> str:
    """A gateway's delay or loss with its unit: pfSense can give a bare number."""
    try:
        float(value)
    except ValueError:
        return value
    return f"{value} {unit}"


templates.env.filters["reading"] = reading
# a device's dot color, from the state the rail counts with (#577)
templates.env.filters["dot"] = device_dot
templates.env.filters["dot_title"] = device_dot_title
templates.env.filters["status_word"] = device_status_word


def hardware(d) -> str:
    """Best identity string for a device: vendor and model, with CPU-arch
    placeholders left out (rows stored before #155 carry LibreNMS's model,
    or a server's arch, as the vendor). The vendor is dropped when the
    model already says it: "ACME Rack1", not "ACME ACME Rack1"."""
    junk = {"amd64", "x86_64", "i386", "generic"}
    vendor, model = (v if v and v.lower() not in junk else None
                     for v in (d["vendor"], d["model"]))
    if vendor and model and (model.lower() == vendor.lower()
                             or model.lower().startswith(vendor.lower() + " ")):
        vendor = None
    return " ".join(v for v in (vendor, model) if v)


templates.env.filters["hw"] = hardware


def specs(d) -> str:
    """The hardware mini-specs line (#44): "8c · 32 GB" when both the core
    count and memory are known, else whichever is, else "". Hypervisors are
    the only devices that report them so far."""
    keys = d.keys() if hasattr(d, "keys") else ()
    cpus = d["cpus"] if "cpus" in keys else None
    mem = d["mem_bytes"] if "mem_bytes" in keys else None
    parts = []
    if cpus:
        parts.append(f"{cpus}c")
    if mem:
        gb = mem / 2 ** 30
        parts.append(f"{gb:.0f} GB" if gb >= 4 else f"{gb:.1f} GB")
    return " · ".join(parts)


templates.env.filters["specs"] = specs

# role icons: the standard diagram vocabulary, drawn as 18x18 stroke paths
# (opposing arrows = switch, the same arrows circled = router, bricks =
#  firewall, layers = hypervisor, radio arcs = AP, a box with ports = unmanaged
#  switch, network jack = wired host). Judge a drawing at 18 pixels: detail
#  under 2 pixels runs together (#288)
# — shared by the topology map, its legend, and the device cards
ICONS = {
    "switch": "M3 6h11 M14 6l-2.5-2.5 M14 6l-2.5 2.5 M15 12H4 M4 12l2.5-2.5 M4 12l2.5 2.5",
    "unmanaged-switch": "M2 5h14v8H2z M5.6 9h.01 M9 9h.01 M12.4 9h.01",
    "router": "M2 9a7 7 0 0014 0A7 7 0 002 9z M5 6.6h6.8 M11.8 6.6L10 4.8 M11.8 6.6L10 8.4 "
              "M13 11.4H6.2 M6.2 11.4L8 9.6 M6.2 11.4L8 13.2",
    "firewall": "M1 3h16v12H1z M1 9h16 M9 3v6 M5 9v6 M13 9v6",
    "hypervisor": "M9 2l7 3.5L9 9 2 5.5z M2 9l7 3.5 7-3.5 M2 12.5L9 16l7-3.5",
    "ap": "M7.8 13.4a1.2 1.2 0 102.4 0 1.2 1.2 0 10-2.4 0 "
          "M5.5 10a5 5 0 017 0 M3 7a8.5 8.5 0 0112 0",
    "host": "M3 3h12v8.5h-3v3H6v-3H3z",
    # a globe: a firewall's way out (#767), on the Overview and the rail
    "gateway": "M2 9a7 7 0 0014 0A7 7 0 002 9z M2 9h14 "
               "M9 2C5.5 5.5 5.5 12.5 9 16 M9 2c3.5 3.5 3.5 10.5 0 14",
    "tunnel": "M5 8V6a4 4 0 018 0v2 M3 8h12v7H3z M9 11v2",
    # a discovered neighbor that nothing monitors yet (#551): a ring with a plus
    "neighbor": "M2 9a7 7 0 0014 0A7 7 0 002 9z M9 5.8v6.4 M5.8 9h6.4",
}
templates.env.globals["ICONS"] = ICONS
templates.env.globals["worst_count"] = worst_count

# The nav rail (base.html renders it). Groups are named for the question a
# page answers, not the mechanism behind it — a rule borrowed from EQDeeps'
# ADR-017: "Network" is what's out there and how it's wired; "Records" is
# what the documentation says and whether the network agrees. A new page
# lands in the group whose question it answers; one that fits neither is the
# signal for a third heading, not a longer list. How patchbay itself is set
# up and fed is a utility (NAV_FOOT), and sits in the rail's foot beside
# sign-out rather than among the views. Which entry is lit comes from the
# request path, so drill-downs keep their section lit.
NAV = [
    ("Network", [
        ("/", "Overview", "overview",
         "Every device, live: switches, routers, firewalls, access points, and hypervisors with their VMs"),
        ("/alerts", "Alerts", "alerts",
         "Everything the checks flag, in one filterable list — and since when"),
        ("/topology", "Topology", "topology",
         "How it's wired: the physical map, with VLAN and load overlays"),
        ("/routed", "Routed", "routed",
         "What can reach what: networks as rails, who routes them, and the hosts that stand in several"),
        ("/vlans", "VLANs", "vlans",
         "Every VLAN and subnet — who routes it, who carries it, what's live in it"),
        ("/patchpanel", "Patch panels", "patchpanel",
         "Panel positions and the switch ports behind them"),
    ]),
    ("Records", [
        ("/drift", "Drift", "drift",
         "IPAM against what the network actually shows"),
        ("/configs", "Configs", "configs",
         "Device configuration history and diffs"),
        ("/snapshots", "Snapshots", "snapshots",
         "Break-glass copies of the whole picture: what is kept, and where it is delivered"),
    ]),
]
NAV_FOOT = [
    ("/ops", "Ops", "ops",
     "Engines, polls, pins, and your env file"),
    ("/settings", "Settings", "settings",
     "What patchbay can't discover about your network, and how patchbay behaves"),
]
templates.env.globals["NAV"] = NAV
templates.env.globals["NAV_FOOT"] = NAV_FOOT

# rail glyphs on the same 18x18 stroke grid as the role icons, so the two
# sets sit together; each is chosen for the question its page answers
# (a wired graph for topology, a tag for VLANs, a panel of ports, a "not equal"
# sign for drift, a file for configs, a gear for settings, a pulse for ops)
NAV_ICONS = {
    "overview": "M2 2h5.5v5.5H2z M10.5 2H16v5.5h-5.5z M2 10.5h5.5V16H2z M10.5 10.5H16V16h-5.5z",
    # the rail's totals, not pages (#651)
    "devices": ICONS["switch"],
    "gateways": ICONS["gateway"],
    "vms": "M2 3h14v9H2z M9 12v3 M5.5 15h7",
    "topology": "M7.2 3.5a1.8 1.8 0 103.6 0 1.8 1.8 0 10-3.6 0 "
                "M1.7 14.5a1.8 1.8 0 103.6 0 1.8 1.8 0 10-3.6 0 "
                "M12.7 14.5a1.8 1.8 0 103.6 0 1.8 1.8 0 10-3.6 0 "
                "M8.2 5.1 4.3 12.9 M9.8 5.1l3.9 7.8 M5.3 14.5h7.4",
    "routed": "M7.5 3a1.5 1.5 0 103 0 1.5 1.5 0 10-3 0 "
              "M9 4.5V16 M7.9 4.1 3.5 8.5V16 M10.1 4.1l4.4 4.4V16",
    "vlans": "M2 2.5h6.5l7.5 7.5-6.5 6.5L2 9z M4.6 5.8a.7.7 0 101.4 0 .7.7 0 10-1.4 0",
    "patchpanel": "M2.5 5.5h13a1 1 0 011 1v5a1 1 0 01-1 1h-13a1 1 0 01-1-1v-5a1 1 0 011-1z "
                  "M4.5 8v2 M7.5 8v2 M10.5 8v2 M13.5 8v2",
    "drift": "M3 6.5h12 M3 11.5h12 M12 2.5 6 15.5",
    "configs": "M4 1.5h7l4 4v11H4z M11 1.5v4h4 M6.5 9h5 M6.5 12h5",
    "snapshots": "M2 4.5h14v3H2z M3.5 7.5h11V15h-11z M7 10.5h4",
    "ops": "M1.5 9H5l2.4-6 3.6 12 2.4-6h3.1",
    "settings": "M7.82 3.63 7.97 1.77 10.03 1.77 10.18 3.63 11.97 4.37 13.38 3.16 14.84 4.62 13.63 "
                "6.03 14.37 7.82 16.23 7.97 16.23 10.03 14.37 10.18 13.63 11.97 14.84 13.38 13.38 "
                "14.84 11.97 13.63 10.18 14.37 10.03 16.23 7.97 16.23 7.82 14.37 6.03 13.63 4.62 "
                "14.84 3.16 13.38 4.37 11.97 3.63 10.18 1.77 10.03 1.77 7.97 3.63 7.82 4.37 6.03 3.16 "
                "4.62 4.62 3.16 6.03 4.37z M6.7 9a2.3 2.3 0 104.6 0 2.3 2.3 0 10-4.6 0",
    "signout": "M7 2.5H3.5v13H7 M11 12.5 14.5 9 11 5.5 M6.5 9H14",
    "chevrons-left": "M10 4L5.5 9 10 14 M15 4l-4.5 5 4.5 5",
    "chevrons-right": "M8 4l4.5 5L8 14 M3 4l4.5 5L3 14",
    "pin": "M6 2h6 M9 2v4 M7 6h4l2 4H5z M9 10v6",
    "alerts": "M9 2.2a4.8 4.8 0 014.8 4.8v3.4l1.7 2.4H2.5l1.7-2.4V7A4.8 4.8 0 019 2.2z "
              "M7.2 15.2a1.9 1.9 0 003.6 0",
}
templates.env.globals["NAV_ICONS"] = NAV_ICONS

from fastapi.staticfiles import StaticFiles

app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")

from . import auth


def _gate(request: Request):
    # env-only settings: nothing the gate reads is a stored declaration, so
    # it never waits on SQLite (the session secret is cached after first use)
    return auth.gate(request, load_settings(read_db=False))


@app.middleware("http")
async def auth_gate(request: Request, call_next):
    # in a worker thread: the env file read and, on a process's first
    # signed-in request, the session secret's database read must not stall
    # the event loop (#109). Settings are re-read per request, so a changed
    # allowlist or auth setting still takes effect without a restart.
    from starlette.concurrency import run_in_threadpool

    try:
        intercept = await run_in_threadpool(_gate, request)
    except sqlite3.OperationalError as e:
        # a cold session-secret cache reads the database; a poll's commit
        # can hold it past the timeout, and that is a retry, not a 500
        if not _is_busy(e) and not isinstance(e, db.Missing):
            raise
        intercept = await _database_busy(request, e)
    response = intercept if intercept else await call_next(request)
    auth.forbid_framing(response)  # every response, refusals included
    return response


app.include_router(auth.build_router(templates, load_settings))
# the MCP endpoint: auth.gate answers 404/401 before a request gets here
app.router.add_route(auth.MCP_PATH, mcp_server.http_endpoint,
                     include_in_schema=False)


# Pages that wait for a source while they load have threads of their own. All
# other requests, /healthz and the sign-in check included, share 40: a slow
# source would otherwise take them all. More pages than this wait their turn.
# The MCP tools aren't among them: they need a token, and run on the 40.
_source_threads = ThreadPoolExecutor(10, thread_name_prefix="patchbay-source")


def waits_for_source(page):
    """Run a page's function on `_source_threads`."""
    @functools.wraps(page)
    async def wait(*args, **kwargs):
        return await asyncio.get_running_loop().run_in_executor(
            _source_threads, functools.partial(page, *args, **kwargs))
    return wait


def _conn() -> sqlite3.Connection:
    settings = load_settings()
    conn = db.open_plain(settings.db_path)
    conn.row_factory = sqlite3.Row
    # Not optional, and not only for reads: /ops runs a full poll and normalize
    # on this connection, and the pragma is per-connection. Without it, a
    # device retired from the ops page left its interface rows behind while the
    # identical poll from the CLI cleaned up after itself -- two code paths
    # with different integrity guarantees, which is the worst kind.
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


templates.env.globals["HELD_WHY"] = (
    "Held while one of its devices is down or paused, or its source is stale. "
    "The rail's Alerts count leaves it out, unless it was already open.")
# the map's source lists (_topomap.html, pages and snapshots), as edge classes.
# What depends on the sources comes with each page: LinkSources.for_map
templates.env.globals.update(
    MAP_NOT_CABLE=[link_sources.map_class(s) for s in link_sources.MAP_NOT_CABLE],
    MAP_INFERRED=[link_sources.map_class(s) for s in link_sources.MAP_INFERRED])
templates.env.globals["STALE_MIN"] = STALE_MIN   # the top bar uses the same threshold
templates.env.globals["EVENT_WINDOW_H"] = EVENT_WINDOW_S // 3600


def _backups_wait(conn: sqlite3.Connection, settings) -> str | None:
    """What the top bar says when config backups wait for someone to act on
    a login (#672), or None. No device yet, and backups that the user paused,
    ask nothing of anyone. A password that can't be read is a fault, which the
    source's own staleness shows."""
    from . import config_backup

    if not db.waiting_sources(conn):
        return None
    found = config_backup.waiting(conn, environment(), settings)
    if not found or not found.login or found.paused or found.broken:
        return None
    return found.text


def _header(conn: sqlite3.Connection, settings) -> dict:
    """What base.html's top bar shows (#290): each source's data age, and
    apart from it, when the last poll finished. A poll is overdue past
    STALE_MIN, or two poll intervals when the interval is longer, so a
    long interval doesn't turn a healthy poller stale every cycle. Data
    age stays on STALE_MIN."""
    ts = db.last_poll_ts(conn)
    return {"ages": source_ages(conn, settings), "poll_ts": ts,
            "backups_wait": _backups_wait(conn, settings),
            "poll_age": poll_age(ts),
            "poll_stale_min": max(STALE_MIN, 2 * settings.poll_interval / 60)}


def _own_sources(settings) -> list[str]:
    """The configured sources that the stack doesn't run."""
    from .collectors import available

    return sorted(set(available(settings)) - {m.source for m in settings.managed
                                              if m.state == "polled"})


def _own_controller(settings) -> bool:
    """Whether one of those is a controller, which has switches of its own."""
    from .collectors import all_collectors

    return any(source_kinds.kind_of(all_collectors()[n]) == source_kinds.CONTROLLER
               for n in _own_sources(settings))


def _first_switch(conn: sqlite3.Connection, settings) -> str | None:
    """Why the Overview of an install whose stack runs the monitoring engine is
    still empty (#683): "none", no switch was added yet, "controller", setup's
    answer is UniFi, and no controller was added yet (#687), or "new", the
    engine reads the first one now. None when something else is the reason."""
    if not wizard.runs_monitor(settings):
        return None
    try:
        if not settings_store.read(conn).doc.get("devices"):
            if _own_controller(settings):
                return None         # that is what to look at
            state = wizard.read(conn)
            return ("controller" if state and state.runs == "controller" and not state.finished
                    else "none")
    except settings_store.DeclarationReadError:
        return None
    added = managed_devices.last_added(conn)
    return "new" if added and db.now() - added < stack_health.FIRST_POLL_GRACE else None


def _names(names: list[str]) -> str:
    """"a", "a and b", "a, b, and c", or "a, b, and 3 more"."""
    if len(names) > 3:
        names = [*names[:2], f"{len(names) - 2} more"]
    if len(names) < 3:
        return " and ".join(names)
    return f"{', '.join(names[:-1])}, and {names[-1]}"


def _unread(conn: sqlite3.Connection, settings) -> dict[str, list[str]]:
    """devices.unread for this install, {} when the settings can't be read."""
    try:
        stored = settings_store.read(conn)
    except settings_store.DeclarationReadError:
        return {}
    ts = db.last_poll_ts(conn)
    overdue = ts is not None and poll_age(ts) > max(STALE_MIN, 2 * settings.poll_interval / 60)
    return managed_devices.unread(conn, stored, settings, overdue)


def _not_read(conn: sqlite3.Connection, settings) -> dict | None:
    """What _unread.html says on the Overview and the map (#727): the added
    devices that neither shows yet, and why. None when there are none."""
    found = _unread(conn, settings)
    if not any(found.values()):
        return None
    return {**{k: {"names": _names(v), "n": len(v)} for k, v in found.items() if v},
            "minutes": max(1, math.ceil(settings.poll_interval / 60)),
            "two_polls": max(1, math.ceil(2 * settings.poll_interval / 60))}


def _with_breakdown(what: str, counts: Mapping[str, int]) -> str:
    """An Overview tooltip: what a number counted, then each part's share,
    largest first. With no parts, no dash."""
    parts = ", ".join(f"{name} {n}" for name, n in
                      sorted(counts.items(), key=lambda x: -x[1]))
    return f"{what} — {parts}" if parts else what


def _attention_summary(items: list[dict]) -> list[dict]:
    """Per-category counts for the strip, severity = the worst in the
    category, in CATEGORIES order so the strip is stable across polls."""
    out = []
    for cat, label in CATEGORIES.items():
        group = [i for i in items if i["category"] == cat]
        if group:
            sevs = {i["severity"] for i in group}
            out.append({"cat": cat, "label": label, "n": len(group),
                        "sev": next((s for s in ("crit", "warn") if s in sevs), "info")})
    return out


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    conn = _conn()
    try:
        db.init(conn)
        settings = load_settings()
        # Device items are listed too (#118): the cards below show state, but
        # a crit device item is the most urgent line the box can carry. A
        # silenced item is known and fine; /alerts lists it on its own tab.
        exceptions, _, checked = alert_view.alert_lists(conn, settings)
        attn_summary = _attention_summary(exceptions)
        # held ones last: the cables of a switch that is down must not push
        # out what else is wrong (#817)
        paging, held = alert_view.split_held(conn, exceptions)
        exceptions = paging + held
        gateways = current_gateways(conn)

        def cards(section: str, order: str) -> list:
            roles = OVERVIEW_ROLES[section]      # what the rail counts too (#567)
            return conn.execute(
                f"SELECT * FROM devices WHERE role IN ({','.join('?' * len(roles))}) "
                f"ORDER BY {order}", roles).fetchall()

        fabric = cards("fabric", "role, name")
        # the host of one whose VM has another name, as the maps place it (#827)
        vm_of = device_view.router_vms(conn)
        fabric = [{**dict(d), "parent": vm_of[d["name"]][1]} if d["name"] in vm_of else d
                  for d in fabric]
        aps = cards("aps", "status != 'up', name")
        hypervisors = cards("hypervisors", "name")
        # anything with a parent lives on a hypervisor — including guests
        # whose role got promoted (a virtualized firewall is still a VM here).
        # vms_by_host groups by devices.parent for the folded-in VM table;
        # orphan_vms is a parent that isn't a hypervisor on this page, so a
        # guest never silently disappears.
        others = other_devices(conn)
        # up only because an SNMP error is an answer to LibreNMS (#695)
        named = stored_name_resolver(conn)
        silent = {named(r["hostname"]) for r in (managed_devices.engine_devices(conn) or {}).values()
                  if r.get("hostname") and managed_devices.gave_nothing(r)}
        hyp_names = {h["name"] for h in hypervisors}
        vms_by_host: dict[str, list] = {}
        orphan_vms: list = []
        for v in conn.execute(
                "SELECT * FROM devices WHERE (parent IS NOT NULL OR role = 'vm') "
                "AND role IS NOT 'unmanaged-switch' ORDER BY status != 'up', name"):
            target = (vms_by_host.setdefault(v["parent"], []) if v["parent"] in hyp_names
                      else orphan_vms)
            target.append(v)
        # every headline number says what it counted, so nobody has to guess
        # what "93 ports" is a count of
        per_device: dict[str, int] = {}
        # the devices that "all ports" lists, so the two counts agree (#618)
        fabric_names = {d["name"] for d in fabric}
        for r in conn.execute(
                "SELECT d.name AS dev, i.name AS iface FROM interfaces i "
                "JOIN devices d ON d.id = i.device_id"):
            if r["dev"] in fabric_names and port_kind(r["iface"]) == "physical":
                per_device[r["dev"]] = per_device.get(r["dev"], 0) + 1
        ep_by_source = {r["source"]: r["n"] for r in conn.execute(
            "SELECT source, COUNT(*) AS n FROM endpoints GROUP BY source")}
        # a MAC-table row whose placement was withdrawn (#164) is on no port,
        # and one no switch has reported for a while isn't live (#569)
        ep_live = conn.execute(
            "SELECT COUNT(*) FROM endpoints WHERE source = 'fdb' "
            "AND device IS NOT NULL AND last_seen >= ?",
            (db.now() - DEVICE_STALE_S,)).fetchone()[0]
        counts = {
            "ports": sum(per_device.values()),
            "endpoints": conn.execute("SELECT COUNT(*) FROM endpoints").fetchone()[0],
            "subnets": conn.execute("SELECT COUNT(*) FROM subnets").fetchone()[0],
            "vlans": conn.execute("SELECT COUNT(*) FROM vlans").fetchone()[0],
        }
        detail = {
            "ports": _with_breakdown(
                f"physical ports on {counted(len(per_device), 'device')}, logical ones "
                "(VLAN, LAG, loopback, vmkernel) excluded", per_device),
            "endpoints": _with_breakdown("distinct MAC addresses known to any source",
                                         ep_by_source),
            "subnets": "subnets from IPAM and the firewall's own interfaces",
            "vlans": "VLAN IDs seen in any switch config, VLAN database, or IPAM",
        }
        sub = {
            "ports": f"on {counted(len(per_device), 'device')}",
            "endpoints": f"{ep_live} live on switch ports",
        }
        # A first run has nothing to show. Say why, and what to do about it —
        # a page of zeros with empty headings reads as broken software, and
        # the one useful message ("no collectors configured") is in the
        # poller's log, which is not where anyone looks first.
        import os

        from .collectors import available

        onboarding = None
        if not (fabric or aps or hypervisors or others or orphan_vms):
            # an engine with no devices says nothing about why the page is empty (#687)
            configured = _own_sources(settings) or sorted(available(settings))
            onboarding = {
                "configured": configured,
                "env_path": os.environ.get("PATCHBAY_ENV", ".env"),
                "editable": sources.editable(environment()),
                "polled": bool(db.get_state(conn, "last_poll")),
                # the stack's own engine has nothing to read until you add a switch (#683)
                "engine": _first_switch(conn, settings),
                "setup": wizard.pending(conn),
            }
        not_read = _not_read(conn, settings)
        if not_read and onboarding and onboarding["engine"] == "new":
            if "problem" in not_read:
                onboarding = None       # the line says why the page is empty
            else:
                not_read.pop("waiting", None)       # the box above says it
                if not {"adding", "failing"} & not_read.keys():
                    not_read = None
        return templates.TemplateResponse(request, "dashboard.html", {
            "gateways": gateways, "gateway_on": gateway_devices(conn, gateways),
            "fabric": fabric, "aps": aps, "silent": silent,
            "hypervisors": hypervisors, "vms_by_host": vms_by_host,
            "orphan_vms": orphan_vms, "others": others,
            "roles": {d["name"]: links.role(d["name"]) for d in others} if others and (
                links := shortcuts.for_page(conn, environment())) else {},
            # every address of each guest, behind its "+N" (#579)
            "guest_addrs": addresses.for_guests(
                conn, [*orphan_vms, *(v for vs in vms_by_host.values() for v in vs)]),
            "exceptions": exceptions, "checked": checked, "alerts_held": len(held),
            "attn_summary": attn_summary,
            "counts": counts, "detail": detail, "sub": sub,
            "onboarding": onboarding,
            "not_read": not_read,
        })
    finally:
        conn.close()


@app.get("/alerts", response_class=HTMLResponse)
def alerts(request: Request, category: str | None = None,
           severity: str | None = None, tab: str = "active"):
    """The alerts page (issue #28, ADR-0003 Decision 8). Active is the full
    attention list with how long each item has been firing; History is the
    alert engine's event log. Tab and filters are URL state, like the map.
    Active computes the rules live rather than reading the alerts table, so
    it matches the Overview even before the first poll has run. Silenced
    lists the items a silence covers, beside the silence; Silences edits
    them (#62)."""
    if tab not in ("active", "history", "rules", "tunnels", "transports",
                   "silenced", "silences"):
        tab = "active"
    conn = _conn()
    try:
        db.init(conn)
        settings = load_settings()
        items, silenced, checked = alert_view.alert_lists(conn, settings)
        shown = [it for it in items
                 if (not category or it["category"] == category)
                 and (not severity or it["severity"] == severity)]
        history = (alert_view.alert_history(conn, category=category,
                                            severity=severity)
                   if tab == "history" else [])
        rules = alerting.rule_settings(conn) if tab == "rules" else []
        alert_snap = _alert_snapshot_view(settings) if tab == "rules" else None
        links = shortcuts.for_page(conn, environment()) if tab == "active" else None
        for r in rules:   # "default (kuma, warn+)" rather than the stored "1:warn"
            r["route_label"] = transports.route_label(conn, r["route"])
        return templates.TemplateResponse(request, "alerts.html", {
            "rules": rules, "severities": alerting.SEVERITIES,
            "param_labels": alerting.PARAM_LABELS,
            "alert_snapshot": alert_snap,
            "items": shown, "total": len(items), "checked": checked,
            "shortcuts": links.alerts(shown) if links else {},
            "attn_summary": _attention_summary(items),
            "category": category, "severity": severity, "tab": tab,
            "history": history, "history_cap": alert_view.ALERT_HISTORY_ROWS,
            "categories": CATEGORIES,
            **({"expected": expected_tunnels.load(conn),
                "tunnel_types": expected_tunnels.TYPES}
               if tab == "tunnels" else {}),
            "silenced_items": silenced, "silence_kinds": silences.KINDS,
            "durations": silences.DURATIONS, "default_hours": silences.DEFAULT_HOURS,
            **(transports.page_context(conn) if tab == "transports" else {}),
            **(silences.page_context(conn, categories=CATEGORIES, items=items + silenced)
               if tab == "silences" else {}),
        })
    finally:
        conn.close()


async def _form(request: Request) -> dict[str, str]:
    from urllib.parse import parse_qs

    # parsed by hand, like /configs/{node}/delete: python-multipart is not a
    # dependency, and these forms are plain urlencoded fields
    body = (await request.body()).decode("utf-8", "replace")
    return {k: v[0].strip() for k, v in parse_qs(body, keep_blank_values=True).items()}


async def _rule_form(request: Request) -> dict[str, str]:
    from urllib.parse import parse_qs

    return {k: v[-1] for k, v in parse_qs(
        (await request.body()).decode("utf-8", "replace"), keep_blank_values=True).items()}


# Routes that touch SQLite are plain `def`, so FastAPI runs them in its
# threadpool: a write that waits out the busy timeout while a poll commits
# then stalls one worker thread, not the event loop and every other request
# (#109). The body is read by an async dependency (_form and friends), the
# one part that has to await.

@app.post("/alerts/rules/{name}")
def alerts_rule_update(name: str, form: dict[str, str] = Depends(_rule_form)):
    """Save one rule from the Rules tab (ADR-0003 Decision 2: the database is
    the authority, no env involvement). A plain form post, answered with a
    redirect back to the tab so a reload never resubmits."""
    from urllib.parse import quote

    from fastapi.responses import RedirectResponse

    if name not in alerting.RULES:
        raise HTTPException(404, f"unknown rule: {name}")
    conn = _conn()
    try:
        db.init(conn)
        try:
            alerting.update_rule(conn, name, form)
        except ValueError as e:
            raise HTTPException(400, f"{name}: {e}")
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse(f"/alerts?tab=rules#rule-{quote(name)}", status_code=303)


# -- expected tunnels (#63): declarations only, never keys -----------------

@app.post("/alerts/tunnels")
def expected_tunnel_add(f: dict[str, str] = Depends(_form)):
    from fastapi.responses import RedirectResponse

    conn = _conn()
    try:
        db.init(conn)
        try:
            expected_tunnels.add(conn, f.get("device", ""), f.get("type", ""),
                                 f.get("name", ""))
        except ValueError as e:
            raise HTTPException(400, str(e))
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse("/alerts?tab=tunnels", status_code=303)


@app.post("/alerts/tunnels/remove")
def expected_tunnel_remove(f: dict[str, str] = Depends(_form)):
    from fastapi.responses import RedirectResponse

    conn = _conn()
    try:
        db.init(conn)
        expected_tunnels.remove(conn, f.get("device", ""), f.get("type", ""),
                                f.get("name", ""))
        conn.commit()
    finally:
        conn.close()
    return RedirectResponse("/alerts?tab=tunnels", status_code=303)


# -- alert transports and routes (#61) --------------------------------------
# Plain forms, like everything on /alerts (ADR-0003 Decision 8); the
# cross-origin POST guard in auth.py covers them. A transport URL is
# write-only from here: the page shows it masked and never echoes it back.

def _to_transports():
    from fastapi.responses import RedirectResponse

    return RedirectResponse("/alerts?tab=transports", status_code=303)


def _transport_fields(f: dict[str, str], *, url_required: bool) -> tuple[str, str, str]:
    name, kind, url = f.get("name", ""), f.get("kind", ""), f.get("url", "")
    if not name or len(name) > 64:
        raise HTTPException(400, "a transport needs a name of at most 64 characters")
    if kind not in transports.PRESETS:
        raise HTTPException(400, f"kind must be one of: {', '.join(transports.PRESETS)}")
    if url or url_required:
        # the message names the problem, never the URL
        why = transports.validate_url(url)
        if why:
            raise HTTPException(400, why)
    return name, kind, url


def _seal_webhook(conn: sqlite3.Connection, url: str, tid: int | None = None) -> str:
    """A webhook URL as the database stores it. Takes the write lock first:
    the first secret someone enters after the key file was lost makes a new
    one, and two of those must agree on it. `tid` is the transport whose URL
    it replaces."""
    vault = Vault(environment())
    try:
        conn.execute("BEGIN IMMEDIATE")
        was = conn.execute("SELECT url FROM alert_transports WHERE id = ?", (tid,)).fetchone()
        settings_store.check_new_key(conn, environment(), again=bool(was) and is_sealed(was[0]))
        vault.create()
        return vault.seal(WEBHOOK, url)
    except KeyProblem as e:
        raise HTTPException(409, f"Nothing was saved, because patchbay can't encrypt the URL. {e}")


@app.post("/alerts/transports")
def transport_add(f: dict[str, str] = Depends(_form)):
    name, kind, url = _transport_fields(f, url_required=True)
    conn = _conn()
    try:
        db.init(conn)
        conn.commit()
        sealed = _seal_webhook(conn, url)
        try:
            conn.execute("INSERT INTO alert_transports (name, kind, url) VALUES (?, ?, ?)",
                         (name, kind, sealed))
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"a transport named {name} already exists")
        conn.commit()
    finally:
        conn.close()
    return _to_transports()


@app.post("/alerts/transports/{tid}")
def transport_edit(tid: int, f: dict[str, str] = Depends(_form)):
    # a blank URL keeps the stored one: the form never holds the secret
    name, kind, url = _transport_fields(f, url_required=False)
    conn = _conn()
    try:
        db.init(conn)
        if not conn.execute("SELECT 1 FROM alert_transports WHERE id = ?", (tid,)).fetchone():
            raise HTTPException(404, "no such transport")
        conn.commit()
        sealed = _seal_webhook(conn, url, tid) if url else None
        try:
            conn.execute("UPDATE alert_transports SET name = ?, kind = ? WHERE id = ?",
                         (name, kind, tid))
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"a transport named {name} already exists")
        if sealed:
            # a new receiver starts with a clean record
            conn.execute("UPDATE alert_transports SET url = ?, failures = 0, "
                         "last_error = NULL, last_result = NULL WHERE id = ?", (sealed, tid))
        conn.commit()
    finally:
        conn.close()
    return _to_transports()


@app.post("/alerts/transports/{tid}/enabled")
def transport_enable(tid: int, f: dict[str, str] = Depends(_form)):
    on = f.get("enabled") == "1"
    conn = _conn()
    try:
        db.init(conn)
        # re-enabling starts the three-strike count over
        conn.execute("UPDATE alert_transports SET enabled = ?, failures = 0 WHERE id = ?",
                     (int(on), tid))
        conn.commit()
    finally:
        conn.close()
    return _to_transports()


@app.post("/alerts/transports/{tid}/test")
def transport_test(tid: int):
    conn = _conn()
    try:
        db.init(conn)
        ok, _ = transports.send_test(conn, tid)
        if not ok and not conn.execute(
                "SELECT 1 FROM alert_transports WHERE id = ?", (tid,)).fetchone():
            raise HTTPException(404, "no such transport")
        conn.commit()
    finally:
        conn.close()
    return _to_transports()


@app.post("/alerts/transports/{tid}/delete")
def transport_delete(tid: int):
    conn = _conn()
    try:
        db.init(conn)
        conn.execute("DELETE FROM alert_transports WHERE id = ?", (tid,))
        # routes that named it, as `id:sev` or a bare `id`, fall back to the
        # default rather than pointing at nothing
        prefix = f"{tid}:"
        conn.execute("UPDATE alert_rules SET route = NULL "
                     "WHERE route = ? OR substr(route, 1, ?) = ?",
                     (str(tid), len(prefix), prefix))
        raw = db.get_state(conn, transports.DEFAULT_ROUTE_KEY) or ""
        if raw == str(tid) or raw.startswith(prefix):
            conn.execute("DELETE FROM app_state WHERE key = ?", (transports.DEFAULT_ROUTE_KEY,))
        # SQLite reuses the highest INTEGER PRIMARY KEY once it is deleted,
        # so the next transport could take this id: its queued retries go
        # now, in the same transaction, or that transport would inherit them
        transports.drop_outbox(conn, tid)
        # ...nor be sent the clears of alerts this one heard about (#184)
        transports.forget_receiver(conn, tid)
        conn.commit()
    finally:
        conn.close()
    return _to_transports()


@app.post("/alerts/routes")
def alert_routes(f: dict[str, str] = Depends(_form)):
    """The default route, each rule's route, and the link base, in one form."""

    def valid(raw: str) -> bool:
        return raw == "none" or isinstance(transports.parse_route(raw), transports.Route)

    conn = _conn()
    try:
        db.init(conn)
        alerting.seed_rules(conn)
        default = f.get("default", "")
        if default and not valid(default):
            raise HTTPException(400, "bad default route")
        if default:
            db.set_state(conn, transports.DEFAULT_ROUTE_KEY, default)
        else:
            conn.execute("DELETE FROM app_state WHERE key = ?", (transports.DEFAULT_ROUTE_KEY,))
        for name in transports.rule_routes(conn):
            if f"route:{name}" not in f:
                continue
            raw = f[f"route:{name}"]
            if raw and not valid(raw):
                raise HTTPException(400, f"bad route for {name}")
            conn.execute("UPDATE alert_rules SET route = ? WHERE name = ?", (raw or None, name))
        base = f.get("link_base", "")
        if base and transports.validate_url(base):
            raise HTTPException(400, "the link base must be an http(s) URL")
        if base:
            db.set_state(conn, transports.LINK_BASE_KEY, base.rstrip("/"))
        else:
            conn.execute("DELETE FROM app_state WHERE key = ?", (transports.LINK_BASE_KEY,))
        conn.commit()
    finally:
        conn.close()
    return _to_transports()


# -- silences (#62) ------------------------------------------------------------
# Plain forms, covered by the cross-origin POST guard in auth.py like the
# rest of /alerts. Every value is validated before anything is written.

def _silence_categories() -> set[str]:
    return set(CATEGORIES) | {r.category for r in alerting.RULES.values() if r.category}


def _silence_back(f: dict[str, str]):
    from fastapi.responses import RedirectResponse

    # a fixed map, never the posted value: the form says which tab it came
    # from, and a redirect must not go anywhere a form field names
    back = {"active": "/alerts", "silences": "/alerts?tab=silences"}
    return RedirectResponse(back.get(f.get("back", ""), "/alerts?tab=silences"),
                            status_code=303)


def _author(request: Request, settings) -> str:
    """Who a silence or a settings change is recorded as: the OIDC identity
    when the site signs in that way, else "operator"."""
    who = getattr(request.state, "auth", None) if settings.auth_mode == "oidc" else None
    return who or settings_store.OPERATOR


@app.post("/alerts/silences")
def silence_add(request: Request, f: dict[str, str] = Depends(_form)):
    """Add a silence, from the Silences tab or an Active row's button."""
    settings = load_settings()
    try:
        row = silences.parse(f, now=db.now(), created_by=_author(request, settings),
                             categories=_silence_categories(), labels=CATEGORIES)
    except ValueError as e:
        raise HTTPException(400, str(e))
    conn = _conn()
    try:
        db.init(conn)
        silences.add(conn, row)
        conn.commit()
    finally:
        conn.close()
    return _silence_back(f)


@app.post("/alerts/silences/{sid}/delete")
def silence_delete(sid: int, f: dict[str, str] = Depends(_form)):
    """Delete a silence. What it covered returns to the Active tab and the
    rail badge at once (#153); the next poll raises it as new if the
    condition still holds."""
    conn = _conn()
    try:
        db.init(conn)
        if not silences.delete(conn, sid):
            raise HTTPException(404, "no such silence")
        conn.commit()
    finally:
        conn.close()
    return _silence_back(f)


# -- retire a cable (#79) -------------------------------------------------------
# A known cable holds its link-down alert after the link row expires; this is
# how the operator says it was removed on purpose. Validated before any write.

CABLE_FIELDS = ("a_device", "a_interface", "b_device", "b_interface")


@app.post("/alerts/cables/retire")
def cable_retire(f: dict[str, str] = Depends(_form)):
    """Retire one cable from its link-down row: the known_cables record is
    tombstoned, so the rule stops evaluating it, and its open alert clears
    with History detail "cable retired": a clear is sent only if the raise
    was, the same rule as a silence. A declared cable is
    refused: deleting it on Settings is how a declaration is retired."""
    from fastapi.responses import RedirectResponse

    vals = [f.get(k, "") for k in CABLE_FIELDS]
    if not all(vals) or any(len(v) > silences.SCOPE_MAX or not v.isprintable()
                            for v in vals):
        raise HTTPException(400, "a cable needs both ends: a_device, a_interface, "
                                 "b_device, b_interface")
    ends = known_cables.ends_of(*vals)
    conn = _conn()
    try:
        db.init(conn)
        if "declared" in known_cables.stated(conn).get(ends, ()):
            raise HTTPException(400, "you added this cable on Settings: to retire it, "
                                     "delete it there")
        now = db.now()
        if not known_cables.retire(conn, ends, now):
            raise HTTPException(404, "no such cable")
        notes = alerting.clear_settled(conn, known_cables.link_down_key(ends),
                                       "cable retired", now)
        conn.commit()
    finally:
        conn.close()
    if notes:
        # after commit, as /ops/poll does: a receiver that heard the raise
        # hears the clear; a failed send is queued for the next poll's retry
        try:   # a sync route: this already runs in a worker thread
            alerting.dispatch(notes,
                              transports.WebhookDispatcher(load_settings().db_path))
        except Exception as e:   # the retirement stands; only the send failed
            import logging
            logging.getLogger(__name__).warning(
                "retire cable: clear dispatch failed: %s", type(e).__name__)
    return RedirectResponse("/alerts", status_code=303)


TOPO_ROLES = device_view.TOPO_ROLES
RANK = {"cloud": -1, "tunnel": -1, "firewall": 0, "router": 0, "switch": 1,
        "hypervisor": 2, "ap": 2, "unmanaged-switch": 2, "host": 2, "neighbor": 2}


# the implicit patch panel when PATCHBAY_PANELS is unset: [n] tags, sized by
# the highest position seen (size 0 = no declared size)
DEFAULT_PANELS = [("panel", 0, r"\[(\d+)\]")]


TUNNEL_TYPE_LABEL = {"wireguard": "WireGuard", "openvpn": "OpenVPN",
                     "ipsec": "IPsec", "vpn": "VPN"}


def _busier(*readings: float | None) -> float | None:
    """The larger of the readings that exist, or None when none does."""
    have = [r for r in readings if r is not None]
    return max(have) if have else None


# what an edge carries for the MCP links tool but the map never reads:
# topology_json leaves these out, so the page's graph stays as drawn
EDGE_FACTS = ("evidence", "a_interface", "b_interface", "a_port_status",
              "b_port_status", "speed_bps")


def _settings_devices(conn: sqlite3.Connection) -> list[dict]:
    """The device list of Settings, for what the neighbor list counts as
    known (neighbors.known); empty when the settings can't be read."""
    try:
        doc, _ = settings_store.effective(settings_store.read(conn), environment())
    except Exception:       # a map must draw whatever the settings say
        return []
    return list(doc.get("devices", ()))


def build_topology_graph(conn: sqlite3.Connection, settings, *,
                         peaks: bool = True, neighbors_too: bool = True) -> dict:
    """Build the topology graph: `nodes`, `links` (edges), `vlans`,
    `zones`, and `peak_ready` (whether any 24h peak samples exist).
    Shared by /topology, the snapshot generator, and the MCP `links` and
    `find` tools; the pages embed it through `topology_json`. Each edge
    also carries the EDGE_FACTS: who reported it (`evidence`), the raw
    interface names behind its labels, those ports' last reported status,
    and the port speed in bit/s.
    peaks=False skips the 24 h peak read, the costliest query here, for a
    caller that needs only what is drawn (`find`, #208): every edge's peak
    is then None and `peak_ready` False. neighbors_too=False leaves out the
    discovered neighbors that nothing monitors (#551), for a caller that
    needs only the devices and hosts."""
    # declared unmanaged and VLAN-filter ports, under the names normalize
    # resolved them to (an FQDN or alias reaches its device, #126)
    unmanaged, _, vlan_filters = resolve_declarations(
        conn, settings.unmanaged, None, settings.vlan_filters)
    settings = dataclasses.replace(settings, unmanaged=unmanaged,
                                   vlan_filters=vlan_filters)
    devs = device_view.as_shown(conn, conn.execute(
        f"SELECT * FROM devices WHERE role IN ({','.join('?' * len(TOPO_ROLES))}) "
        "ORDER BY name", TOPO_ROLES))
    vm_of = device_view.router_vms(conn)
    devs = [{**dict(d), "parent": vm_of[d["name"]][1]} if d["name"] in vm_of else d
            for d in devs]
    names = {d["name"] for d in devs}
    aliases = Aliases(conn)
    raw_edges = [dict(r) for r in conn.execute("SELECT * FROM links").fetchall()]
    for e in raw_edges:
        # an alias entered since the last poll, which is when normalize
        # resolves a declared cable's ends
        for end in ("a_device", "b_device"):
            if e["source"] == "declared" and e[end] not in names:
                e[end] = aliases.target(e[end]) or e[end]
    raw_edges = [e for e in raw_edges if e["a_device"] in names and e["b_device"] in names]
    # firewalls virtualized on a hypervisor hang off it (e.g. fw1 on vmhost2)
    raw_edges.extend(device_view.virtualized_links(conn))

    import json
    import re as _re

    # subtitles / badges
    subs: dict[str, str] = {}
    # one count for every AP, not a query per AP (#208)
    clients = {r[0]: r[1] for r in conn.execute(
        "SELECT device, COUNT(*) FROM endpoints WHERE device IS NOT NULL "
        "GROUP BY device")}
    for d in devs:
        n = d["name"]
        if d["role"] == "ap":
            subs[n] = counted(clients.get(n, 0), "client")
        elif d["role"] == "hypervisor":
            up, tot = conn.execute(
                "SELECT SUM(status='up'), COUNT(*) FROM devices WHERE parent=?", (n,)).fetchone()
            vm = f"{up or 0}/{counted(tot or 0, 'VM')}"
            subs[n] = f"{d['mgmt_ip']} · {vm}" if d["mgmt_ip"] else vm
        elif d["role"] == "unmanaged-switch":
            m = _re.search(r"(\d+) MACs", d["model"] or "")
            subs[n] = f"{m.group(1)} MACs" if m else "unknown MACs"
        else:
            subs[n] = d["mgmt_ip"] or d["role"]

    # port description tags mark patch-panel positions (PATCHBAY_PANELS
    # patterns, default "[4]") — carry them onto the map labels: "1/0/6 [4]"
    panel_pats = [_re.compile(p) for _, _, p in (settings.panels or DEFAULT_PANELS)]
    panel_tag: dict[tuple[str, str], str] = {}
    for r in conn.execute(
            "SELECT d.name AS dev, i.name AS iface, i.description AS descr "
            "FROM interfaces i JOIN devices d ON d.id = i.device_id "
            "WHERE i.description IS NOT NULL"):
        for rx in panel_pats:
            m = rx.search(r["descr"] or "")
            if m:
                panel_tag[(r["dev"], r["iface"])] = m.group(0)
                break

    def lab(dev: str, iface: str) -> str:
        if iface in ("?", ""):
            return ""
        tag = panel_tag.get((dev, iface))
        return f"{iface} {tag}" if tag else iface

    # utilization divides by the declared service capacity where one
    # exists (a 10G port carrying a 3G circuit), else the port speed;
    # in either case it's the busier direction — full duplex gives each
    # direction the whole capacity, so a link maxes at 100%, not 200%. A
    # reading over the capacity (a burst past a provisioned rate, a poll's
    # clock jitter) shows as 100% (#302)
    def cap_of(key: tuple[str, str], spd: int) -> int:
        return settings.capacities.get(key) or spd

    # a down or stale device's stored rates are its last good readings:
    # its ports give no current utilization (device_view.device_liveness),
    # and nor does a stale port of a live one (#491), as on the device page
    speed_of: dict[tuple[str, str], int] = {}
    util_of: dict[tuple[str, str], float] = {}
    for r in conn.execute(
            "SELECT d.name AS dev, d.status, d.last_seen, i.name AS iface, "
            "i.speed_bps, i.in_bps, i.out_bps, i.last_seen AS port_seen "
            "FROM interfaces i JOIN devices d ON d.id = i.device_id "
            "WHERE i.speed_bps > 0"):
        key = (r["dev"], r["iface"])
        speed_of[key] = r["speed_bps"]
        rates = [v for v in (r["in_bps"], r["out_bps"]) if v is not None]
        if rates and device_view.device_liveness(r)["live"] \
                and not device_view.seen_stale(r["port_seen"]):
            util_of[key] = min(100.0, round(
                max(rates) / cap_of(key, r["speed_bps"]) * 100, 1))
    # peak over the last 24h of poll samples (only as good as poll cadence)
    peak_of: dict[tuple[str, str], float] = {}
    for key, pk in (db.port_peaks(conn, db.now() - 86400) if peaks else {}).items():
        spd = speed_of.get(key)
        if spd:
            # never above 100%, like the current figure: a provisioned rate
            # below the port's speed, or a sample a little over the speed,
            # is a full link (#302)
            peak_of[key] = min(100.0, round(pk / cap_of(key, spd) * 100, 1))

    import math

    def edge_speed(e: dict) -> tuple[float, str, str]:
        """(stroke width, human label, slow-tier class) from the slowest
        known end's port speed. Sub-1G links get 1G's width — the *label
        color* tells the story (amber ≤100M, red ≤10M), not a hairline
        stroke. The lowest declared capacity shows in the label only when
        it is below that speed."""
        a = (e["a_device"], e["a_interface"])
        b = (e["b_device"], e["b_interface"])
        bps = link_speed_bps(speed_of.get(a), speed_of.get(b))
        if not bps:
            # a cable whose speed we can't read — a declared link to a
            # powered-off host, say — is still a cable: draw it at the same
            # floor as 1G. A hairline would read as "slow", not "off"; the
            # chip says down when a port reports it (the edge's `down`).
            return 4.2, "", ""
        label = human_speed(bps)
        cap = link_speed_bps(settings.capacities.get(a),
                             settings.capacities.get(b))
        if cap and cap < bps:
            label = f"{label} ({human_speed(cap)})"
        width = max(4.2, min(1.0 + math.log10(bps / 1e8) * 3.2, 9.0))
        tier = speed_tier(bps)
        return round(width, 1), label, tier

    # VLAN membership per node: Q-BRIDGE tables where a switch reports
    # them, else the VLAN of the subnet its shown IP lives in
    dv: dict[str, set[int]] = {}
    for r in conn.execute("SELECT device, vid FROM device_vlans"):
        dv.setdefault(r["device"], set()).add(r["vid"])
    subnet_nets = []
    for r in conn.execute("SELECT cidr, vlan FROM subnets WHERE vlan IS NOT NULL"):
        try:
            subnet_nets.append((ipaddress.ip_network(r["cidr"], strict=False), r["vlan"]))
        except ValueError:
            pass

    def vlans_of_ip(ip: str | None) -> set[int]:
        try:
            a = ipaddress.ip_address(ip or "")
        except ValueError:
            return set()
        return {vid for net, vid in subnet_nets if a in net}

    # unmanaged switches sit on access ports: their VLAN is whatever the
    # operator declared for the feeding port, else what the endpoints
    # behind them prove by their addresses
    unm_vlans: dict[str, set[int]] = {}
    for r in conn.execute(
            "SELECT e.device, e.ip FROM endpoints e "
            "JOIN devices d ON d.name = e.device "
            "WHERE d.role = 'unmanaged-switch' AND e.ip IS NOT NULL"):
        unm_vlans.setdefault(r["device"], set()).update(vlans_of_ip(r["ip"]))
    # a firewall is a member of every VLAN it holds an address in — the
    # routed view of membership (its NICs are untagged; tagging happens
    # upstream on the vSwitch/switch)
    fw_if_vlans: dict[str, set[int]] = {}
    for r in conn.execute(
            "SELECT d.name AS dev, i.ip, i.ip6 FROM interfaces i "
            "JOIN devices d ON d.id = i.device_id "
            "WHERE d.role = 'firewall' AND (i.ip IS NOT NULL OR i.ip6 IS NOT NULL)"):
        for addr in (r["ip"], r["ip6"]):
            if addr:
                fw_if_vlans.setdefault(r["dev"], set()).update(
                    vlans_of_ip(addr.split("/")[0]))
    # per-port membership parsed out of backed-up configs — the strongest
    # evidence short of an operator declaration
    pv_all: dict[tuple[str, str], set[int]] = {}
    pv_untagged: dict[tuple[str, str], set[int]] = {}
    for r in conn.execute("SELECT device, interface, vid, tagged FROM port_vlans"):
        k = (r["device"], r["interface"])
        pv_all.setdefault(k, set()).add(r["vid"])
        if not r["tagged"]:
            pv_untagged.setdefault(k, set()).add(r["vid"])
    no_vlan = {k: r["role"] for k, r in no_vlan_ports(conn).items()}
    pv_all.update((k, set()) for k in no_vlan)

    def port_vids(k: tuple[str, str] | None) -> set[int] | None:
        """The VLANs that a port passes: the operator's word, else its
        config's. Empty if it carries none, None if nothing says."""
        return settings.vlan_filters.get(k) or pv_all.get(k)

    def no_vlans(*ports: tuple[str, str]) -> list[int] | None:
        """An edge's answer when no VLAN is left on it: an empty list if one
        of its ports carries none, else None, which the map reads as
        unknown."""
        return [] if any(port_vids(k) == set() for k in ports) else None

    monitor_ports = {(r["device"], r["interface"]): r["detail"] for r in conn.execute(
        "SELECT device, interface, detail FROM port_roles WHERE role = 'monitor-dst'")}

    def port_mode(k: tuple[str, str]) -> str | None:
        """Normalized across vendors: any tagged membership = trunk (incl.
        M4300 'general' mode / FastIron dual), untagged-only = access. A
        mirror destination outranks both — it isn't carrying its VLANs, it's
        transmitting copies of someone else's. A routed port is neither."""
        if k in monitor_ports:
            return "monitor"
        if k not in pv_all:
            return None
        if k in no_vlan:
            return "routed" if no_vlan[k] == "routed" else "trunk"
        return "trunk" if pv_all[k] - pv_untagged.get(k, set()) else "access"

    saved = {r["name"]: (r["x"], r["y"])
             for r in conn.execute("SELECT * FROM positions").fetchall()}
    # unmanaged switch -> feeding port, from its link; a custom-labeled
    # declaration names the port itself, so a named node keeps the
    # auto-named form's VLAN chips
    unm_feed = {**unmanaged_feeds(conn),
                **{label: (dev, iface)
                   for label, dev, iface in settings.unmanaged if label}}
    def mk_node(d) -> dict:
        # unmanaged switches get a compact label; full identity in tooltip.
        # Custom-named nodes (no "@") show their actual name.
        label = (d["name"] if d["role"] != "unmanaged-switch"
                 or not d["name"].startswith("unmanaged@") else "unmanaged")
        if d["role"] == "unmanaged-switch" and \
                ("@" in d["name"] or d["name"] in unm_feed):
            # a switch behind this port sees everything the port passes,
            # tagged included (e.g. a closet switch fed native 1 + tagged 22)
            feed = unm_feed.get(d["name"])
            vl = port_vids(feed)
            if vl is None:
                vl = unm_vlans.get(d["name"], set())
        else:
            vl = dv.get(d["name"], set()) | vlans_of_ip(d["mgmt_ip"])
            vl |= fw_if_vlans.get(d["name"], set())
        sp = specs(d) if d["role"] == "hypervisor" else ""
        seen = (round((db.now() - d["last_seen"]) / 60) if d["last_seen"] else None)
        return {
            "name": d["name"], "label": label,
            # the detail panel (#45) reads these; the map itself doesn't
            "mgmt": d["mgmt_ip"], "hw": hardware(d), "os": d["os"],
            "parent": d["parent"], "seen": seen,
            # card layout (#44): a 24px icon chip inset 8px on the left,
            # text from x=40, and 18px on the right for the corner LED
            "w": max(len(label) * 7.6, len(subs[d["name"]]) * 6.6, len(sp) * 6.2) + 58,
            "sub": subs[d["name"]], "status": d["status"] or "unknown",
            "dot": device_dot(d),
            "specs": sp,
            "role": d["role"], "rank": RANK[d["role"]],
            "title": (f"{device_label(d['name'])} · {d['model']}"
                      if d["role"] == "unmanaged-switch" else d["name"]),
            # "unmanaged switch on sw1 1/0/8" for an inferred one (#584); the
            # name stays the key everything matches on
            "where": unmanaged_label(d["name"]),
            "vlans": sorted(vl),
            "px": saved.get(d["name"], (None, None))[0],
            "py": saved.get(d["name"], (None, None))[1],
        }

    nodes = [mk_node(d) for d in devs]
    # switches and hypervisors are the fabric tier — one shared width so
    # the core of the map reads as a tier, not a size comparison
    fabric = [n for n in nodes if n["role"] in ("switch", "hypervisor")]
    for n in fabric:
        n["w"] = max(f["w"] for f in fabric)
    # internet clouds, hung off the firewall's WAN gateway state. One node per
    # named provider; every declared landing port becomes its own edge, so a
    # provider delivered over two circuits shows two cables to one cloud.
    gws = conn.execute(
        "SELECT * FROM gateways WHERE name LIKE 'WAN%' "
        "AND COALESCE(address, '') NOT LIKE 'fe80%' "
        "AND last_seen >= ? ORDER BY name", (db.now() - DEVICE_STALE_S,)).fetchall()
    # the one with the way out, when a source says, then one whose source wrote
    # these gateways, then a stated role before one worked out from LibreNMS
    # (#681), then the first by name
    exits = {d["device"] for d in default_routes(conn)}
    reporters = {g["source"] for g in gws}
    fw = min((dict(d) for d in devs if d["role"] == "firewall"),
             key=lambda d: (d["name"] not in exits, d["source"] not in reporters,
                            bool(d.get("role_guess")), d["name"]), default=None)
    on_map = {d["name"] for d in devs}
    # provider index -> the ports it lands on
    landings: dict[int, list[tuple[str, str]]] = {}
    for port_i, name_i in enumerate(settings.wan_pairing):
        port = settings.wan_ports[port_i]
        if port[0] in on_map:
            landings.setdefault(name_i, []).append(port)
    undeclared = not landings
    if undeclared and fw and gws:
        # nothing declared, but the firewall reports a live WAN gateway: hang
        # the cloud off the firewall itself, right for the common "modem
        # straight into the WAN NIC" case. With neither, patchbay has no
        # evidence the internet exists and draws no cloud.
        landings = {0: [(fw["name"], "WAN")]}
    # the "WAN" above names no real port: its VLAN is that of the port the
    # firewall's default route leaves on
    wan_exit = {(d["device"], "WAN"): (d["device"], d["interface"] or "")
                for d in default_routes(conn)} if undeclared else {}
    # each landing device's WAN port VLANs, added to its node only once the
    # cables are worked out: a cable without port config unions its two
    # nodes' VLANs, and the WAN's must not spread onto the LAN
    wan_node_vids: dict[str, set[int]] = {}

    def wan_port_vids(k: tuple[str, str]) -> list[int]:
        if not undeclared:
            return sorted(port_vids(k) or ())
        # found by the default route, not named by the operator: only the
        # port's own untagged VLAN. A trunk's tagged ones are the LAN's
        own = settings.vlan_filters.get(k) or pv_untagged.get(k, set())
        return sorted(own) if len(own) == 1 else []

    for name_i, ports in sorted(landings.items()):
        keys = [wan_exit.get(p, p) for p in ports]
        wan_vids = [wan_port_vids(k) for k in keys]
        # the landing device is in its WAN port's VLAN, so the VLAN view
        # reaches the cloud through it
        for (dev_name, _), vids in zip(ports, wan_vids):
            wan_node_vids.setdefault(dev_name, set()).update(vids)
        wan_name = settings.wan_names[name_i]
        # gateways pair with circuits in order, and a provider shows its first
        # circuit's; a single-gateway firewall lends its status to the first
        # provider only, and the rest report what patchbay actually knows,
        # which is nothing
        gw_i = settings.wan_pairing.index(name_i) if settings.wan_pairing else 0
        gw = gws[gw_i] if gw_i < len(gws) else None
        sub = f"{gw['name']} {gw['status']}" if gw else "no gateway reported"
        nodes.append({
            "name": wan_name, "role": "cloud", "rank": -1,
            "w": max(len(wan_name), len(sub)) * 7.2 + 34,
            "sub": sub,
            "status": gateway_state(gw["status"]) if gw else "unknown",
            # the internet lives on whatever VLAN its landing ports carry
            "vlans": sorted(set().union(*wan_vids)),
            "px": saved.get(wan_name, (None, None))[0],
            "py": saved.get(wan_name, (None, None))[1],
        })
        # the link's VLANs are the WAN port's own (#618): the cloud end has
        # none, so a trunk's union would show the firewall's inside VLANs
        for (dev_name, iface), key, vids in zip(ports, keys, wan_vids):
            raw_edges.append({"a_device": dev_name, "a_interface": iface,
                              "b_device": wan_name, "b_interface": "",
                              "source": "wan", "vlans": vids or no_vlans(key)})

    # VPN tunnels (#42): first-class egress nodes, dashed and type-labeled,
    # distinct from the provider cloud even though the encrypted transport
    # rides it. One node per tunnel, hung off the firewall that terminates
    # it; tunnel interfaces themselves stay out of the port model.
    for tun in conn.execute("SELECT * FROM tunnels ORDER BY device, type, name"):
        if tun["device"] not in on_map:
            continue
        tlabel = TUNNEL_TYPE_LABEL.get(tun["type"], "VPN")
        # the visible sub is the type alone so the oval keeps the provider
        # cloud's footprint; the peer endpoint lives in the hover title
        node_id = f"vpn:{tun['type']}:{tun['name']}"
        nodes.append({
            "name": node_id, "label": tun["name"], "role": "tunnel", "rank": -1,
            # +54 not +34: the padlock icon sits inside the right edge and
            # needs clearance the icon-less cloud doesn't
            "w": max(len(tun["name"]), len(tlabel)) * 7.2 + 54,
            "sub": tlabel,
            # as a gateway's: this one has a dot of its own, and a space in it
            "status": ("unmonitored" if tun["status"] == db.GATEWAY_UNMONITORED
                       else tun["status"] or "unknown"),
            "title": f"{tlabel} tunnel · {tun['name']}"
                     + (f" · peer {tun['peer']}" if tun["peer"] else "")
                     + (f" · {tun['detail']}" if tun["detail"] else ""),
            "vlans": [],
            "px": saved.get(node_id, (None, None))[0],
            "py": saved.get(node_id, (None, None))[1],
        })
        tkey = (tun["device"], tun["interface"] or "")
        raw_edges.append({"a_device": tkey[0], "a_interface": tkey[1],
                          "b_device": node_id, "b_interface": "",
                          "source": "tunnel",   # its own port's VLANs, as "wan"
                          "vlans": sorted(port_vids(tkey) or ()) or no_vlans(tkey)})

    # named wired hosts on the ports of switches, routers, and firewalls (behind the 'wired hosts' toggle).
    # A host is keyed by canonical short hostname — aliases fold interface
    # hostnames (e.g. nas1ten24 -> nas1) into one box, and every distinct
    # switch port it's seen on becomes its own edge (multi-homed NAS etc.)
    switch_names = {d["name"] for d in devs if d["role"] in ("switch",)}
    gateway_names = {d["name"] for d in devs if d["role"] in ("firewall", "router")}
    dev_names = {n["name"] for n in nodes}
    hosts: dict[str, dict] = {}

    def host_port(short: str, dev: str, iface: str) -> dict:
        h = hosts.setdefault(short, {"ips": [], "ports": {}, "direct": False,
                                     "live": False, "seen": None})
        if dev in switch_names or dev in gateway_names:
            h["direct"] = True  # vs. only reachable via an unmanaged switch
        # who reported the cable: a MAC table, unless the operator
        # declared it (the declared pass below upgrades it)
        return h["ports"].setdefault((dev, iface), {"blab": "", "ips": [],
                                                    "source": "fdb-host"})

    # a wired host stays placed for ENDPOINT_TTL, but its LED is up only
    # while some evidence is current: a placement its source still sees
    # (find's stale flag reads False) on a port that isn't down, or a
    # declared cable on a port a live switch reports up. Otherwise it is
    # unknown, not down: a quiet host and a gone one look alike
    from .find import stale_judge

    placement_stale = stale_judge(conn, settings)
    # every device, not only the map's: a wired host can have ports of its own
    live_devs = {d["name"] for d in conn.execute(
        "SELECT name, status, last_seen FROM devices")
        if device_view.device_liveness(d)["live"]}
    port_oper: dict[tuple[str, str], str | None] = {}
    # ports no source has reported for 2 hours (device_view.port_stale,
    # #491): their status is their last, so it neither lights a host nor
    # marks a cable down
    stale_ports: set[tuple[str, str]] = set()
    for r in conn.execute(
            "SELECT d.name AS dev, i.name AS iface, i.oper_status, i.last_seen "
            "FROM interfaces i JOIN devices d ON d.id = i.device_id"):
        port_oper[(r["dev"], r["iface"])] = r["oper_status"]
        if device_view.port_stale(r):
            stale_ports.add((r["dev"], r["iface"]))

    unmanaged_names = {d["name"] for d in devs if d["role"] == "unmanaged-switch"}
    fed = device_view.fed_switches(conn)

    def host_port_live(dev: str, iface: str | None) -> bool:
        """Whether the port a host sits on can vouch for it now. Behind an
        unmanaged switch, a managed port that feeds the switch stands in;
        with no known feed, the unmanaged switch's own row. A host on a
        stale port isn't lit: its LED reads unknown, not down."""
        if iface is None:
            return fed.get(dev, dev in live_devs)
        return device_view.port_vouches(dev in live_devs, port_oper.get((dev, iface)),
                                        stale=(dev, iface) in stale_ports)

    for r in conn.execute(
            "SELECT hostname, ip, device, interface, source, last_seen FROM endpoints "
            "WHERE hostname IS NOT NULL ORDER BY hostname"):
        # a gateway can have a switch in it. Its Wi-Fi's names are no ports (#686)
        on_switch = (r["interface"] and r["interface"] != "?"
                     and (r["device"] in switch_names or r["device"] in gateway_names
                          and (r["device"], r["interface"]) in port_oper))
        # named devices behind an unmanaged switch hang off its box
        # (their port there is unknowable — it's unmanaged)
        behind_unmanaged = r["device"] in unmanaged_names
        if not (on_switch or behind_unmanaged):
            continue
        short = aliases.host(r["hostname"])
        if short in dev_names:
            continue  # already a first-class device on the map
        port = host_port(short, r["device"], r["interface"] if on_switch else "?")
        h = hosts[short]
        if r["last_seen"] is not None:
            h["seen"] = max(h["seen"] or 0, r["last_seen"])
        if placement_stale(r["source"], r["last_seen"]) is False \
                and host_port_live(r["device"], r["interface"] if on_switch else None):
            h["live"] = True
        if r["ip"]:
            if r["ip"] not in hosts[short]["ips"]:
                hosts[short]["ips"].append(r["ip"])
            if r["ip"] not in port["ips"]:
                port["ips"].append(r["ip"])
    # operator-declared cables to hosts: quiet bond members (Synology
    # balance-alb secondaries etc.) never show in FDB, but the operator
    # knows they're plugged — PATCHBAY_LINKS="edge1:ethernet1/1/30=nas1:lan2"
    for r in conn.execute("SELECT * FROM links WHERE source = 'declared'"):
        for dv, di, hv, hi in ((r["a_device"], r["a_interface"], r["b_device"], r["b_interface"]),
                               (r["b_device"], r["b_interface"], r["a_device"], r["a_interface"])):
            if (dv in switch_names or dv in gateway_names) and hv not in dev_names:
                short = aliases.target(hv) or hv
                if short in dev_names:
                    continue  # a cable between two devices, drawn above
                port = host_port(short, dv, di)
                port["source"] = "declared"
                if hi and hi != "?":
                    port["blab"] = hi
                # a stale port's last "up" isn't a report (#491)
                if dv in live_devs and port_oper.get((dv, di)) == "up" \
                        and (dv, di) not in stale_ports:
                    hosts[short]["live"] = True
    for short, h in sorted(hosts.items()):
        # per-port VLAN reach: a declared filter is the answer; otherwise
        # the subnets of the IPs actually seen on that port
        port_vlans: dict[tuple[str, str], set[int]] = {}
        vl: set[int] = set()
        for pkey, p in h["ports"].items():
            pv = port_vids(pkey)
            if pv is None:
                pv = set().union(set(), *(vlans_of_ip(ip) for ip in p["ips"]))
            port_vlans[pkey] = pv
            vl |= pv
        for ip in h["ips"]:
            vl |= vlans_of_ip(ip)
        sub = (h["ips"][0] if len(h["ips"]) == 1
               else f"{len(h['ips'])} addresses" if h["ips"] else "wired host")
        nodes.append({
            "name": short, "role": "host", "rank": 2,
            "viaUn": not h["direct"],
            "w": max(len(short) * 7.6 + 26, len(sub) * 6.6) + 48,
            "sub": sub, "status": "up" if h["live"] else "unknown",
            "seen": (None if h["seen"] is None
                     else round((db.now() - h["seen"]) / 60)),
            "vlans": sorted(vl),
            "px": saved.get(short, (None, None))[0],
            "py": saved.get(short, (None, None))[1],
        })
        for (hdev, hiface), p in sorted(h["ports"].items()):
            raw_edges.append({"a_device": hdev, "a_interface": hiface,
                              "b_device": short, "b_interface": p["blab"],
                              "source": p["source"], "host": True,
                              "vlans": sorted(port_vlans[(hdev, hiface)])
                              or no_vlans((hdev, hiface))})

    # neighbors that switches hear and nothing monitors (#551): one node each,
    # with the cables the monitored switches report, so the map shows what is
    # plugged in. The same list as Settings > Devices, so a dismissed one isn't
    # drawn; one whose name is already a node (a wired host) keeps that node
    taken = {canonical_name(name_key(n["name"])) for n in nodes}
    # one that you added keeps its box until a poll has read it (#727)
    pending = {n: "problem" if why == "problem" else "waiting"
               for why, found in (_unread(conn, settings) if neighbors_too else {}).items()
               for n in found}
    listed = [d for d in _settings_devices(conn) if d.get("name") not in pending]
    waited = {canonical_name(name_key(n)): state for n, state in pending.items()}
    for nb in (neighbors.drawn(conn, listed) if neighbors_too else ()):
        cables = [c for c in nb["cables"] if c["device"] in on_map]
        if not cables or canonical_name(name_key(nb["name"])) in taken:
            continue
        taken.add(canonical_name(name_key(nb["name"])))
        added = waited.get(canonical_name(name_key(nb["name"])))
        said = {"waiting": "added, not read yet", "problem": "added, can't be read"}.get(added)
        sub = said or nb.get("platform") or nb["address"] or "not monitored"
        nodes.append({
            **({"added": added} if added else {}),
            "name": nb["name"], "role": "neighbor", "rank": RANK["neighbor"],
            "key": nb["key"], "label": nb["name"][:40] + ("…" if len(nb["name"]) > 40 else ""),
            "w": max(min(len(nb["name"]), 41) * 7.6 + 26, min(len(sub), 41) * 6.6) + 48,
            "sub": sub, "status": "unmonitored",
            "title": f"{nb['name']} · discovered neighbor, "
                     + (said or "not monitored"),
            "seen": round((db.now() - nb["last_seen"]) / 60) if nb["last_seen"] else None,
            "vlans": [],
            "px": saved.get(nb["name"], (None, None))[0],
            "py": saved.get(nb["name"], (None, None))[1],
        })
        for c in cables:
            raw_edges.append({"a_device": c["device"], "a_interface": c["port"],
                              "b_device": nb["name"],
                              "b_interface": c["remote_port"] or "",
                              "source": c["source"], "neighbor": True,
                              # nothing says what VLANs the far end carries
                              "vlans": None})

    # declared component pairs (BMC <-> server) become dotted oob edges;
    # both must be nodes on the map for the tie to render
    node_names_final = {n["name"] for n in nodes}
    for comp, owner in settings.related:
        comp = aliases.target(comp) or comp
        owner = aliases.target(owner) or owner
        if comp in node_names_final and owner in node_names_final:
            raw_edges.append({"a_device": comp, "a_interface": "",
                              "b_device": owner, "b_interface": "",
                              "source": "oob"})

    def port_status(key: tuple[str, str]) -> str | None:
        """The port's last reported status, current only while its device
        is live, which the device's node shows. A wired host's node goes by
        its MAC instead, so its own port counts only while its device is
        live. A stale port has none: its last is not current (#491)."""
        on = key[0] in on_map or key[0] in live_devs
        return (port_oper.get(key) or None) if on and key not in stale_ports else None

    node_vlanset = {n["name"]: set(n.get("vlans", [])) for n in nodes}
    edges = []
    for e in raw_edges:
        sw, slabel, slowtier = edge_speed(e)
        if e["source"] == "virtualized":
            sw = 2.5  # containment must stay readable
        elif e["source"] == "oob":
            sw, slabel = 2.0, "oob"
        a_key, b_key = (e["a_device"], e["a_interface"]), (e["b_device"], e["b_interface"])
        # both ends of a cable read the same wire through different windows
        # (a UniFi rolling rate, a five-minute SNMP average), so when both
        # report, the edge shows the busier reading: a burst one poller
        # caught must not hide behind the other's average (#53)
        util = _busier(util_of.get(a_key), util_of.get(b_key))
        putil = _busier(peak_of.get(a_key), peak_of.get(b_key))
        if "vlans" in e:  # host, internet, and tunnel edges answer per port
            evlans = e["vlans"]
        else:
            # a trunk passes whatever either side carries, minus any
            # declared per-port filter
            sa, sb = node_vlanset.get(e["a_device"]), node_vlanset.get(e["b_device"])
            ev = (sa or set()) | (sb or set())
            for k, far in ((a_key, b_key), (b_key, a_key)):
                f = port_vids(k)
                if f == set() and no_vlan.get(k) == "routed":
                    # a router on an access port: the cable is in that VLAN
                    f = settings.vlan_filters.get(far) or pv_untagged.get(far, set())
                if f is not None:
                    ev &= f
            evlans = sorted(ev) or no_vlans(a_key, b_key)
        mon = monitor_ports.get(a_key) or monitor_ports.get(b_key)
        bps = link_speed_bps(speed_of.get(a_key), speed_of.get(b_key))
        edges.append({
            "source": e["a_device"], "target": e["b_device"],
            "alab": lab(e["a_device"], e["a_interface"]),
            "blab": lab(e["b_device"], e["b_interface"]),
            "amode": port_mode(a_key), "bmode": port_mode(b_key),
            # the first class is the reporter (the legend's color); a
            # wired host's edge, by MAC table or declared, also reads host
            "cls": link_sources.map_class(e["source"]) + (f" {slowtier}" if slowtier else "")
                   + (" monitor" if mon else "") + (" host" if e.get("host") else "")
                   + (" neighbor" if e.get("neighbor") else ""),
            "sw": sw, "speed": slabel, "util": util, "putil": putil,
            # a live device says its end is down, in the link-down rule's
            # states; that rule skips a port shut on purpose, the map doesn't.
            # A stale end's last word isn't a report (#491)
            "down": any(k[0] in live_devs and k not in stale_ports
                        and (port_oper.get(k) or "").lower() in PORT_DOWN_STATES
                        for k in (a_key, b_key)),
            "vlans": evlans,
            "note": f"port mirror · {mon}" if mon else None,
            "evidence": e["source"], "a_interface": e["a_interface"],
            "b_interface": e["b_interface"], "a_port_status": port_status(a_key),
            "b_port_status": port_status(b_key), "speed_bps": bps,
        })
    for n in nodes:
        if n["name"] in wan_node_vids:
            n["vlans"] = sorted({*n["vlans"], *wan_node_vids[n["name"]]})
    vlan_names = {r["vid"]: r["name"] for r in conn.execute("SELECT vid, name FROM vlans")}
    present_vlans = sorted({v for n in nodes for v in n.get("vlans", [])})
    vlan_opts = [{"vid": v, "name": vlan_names.get(v)} for v in present_vlans]
    # derived group containers (#47): a hypervisor with the guests that are
    # nodes here (a virtualized firewall, a router VM), and — when the
    # hypervisors belong to one platform — a cluster zone around them all,
    # named after the vSphere server, if any, like the routed view's box. Computed
    # from devices.parent, never drawn by hand; the client draws a padded
    # hull behind the members and pulls them together. A hypervisor with
    # no guest on the map has nothing to contain and gets no zone.
    zones: list[dict] = []
    hyps = [d for d in devs if d["role"] == "hypervisor"]
    hyp_kids: dict[str, list[str]] = {}
    for hy in hyps:
        kids = sorted(d["name"] for d in devs
                      if d["parent"] == hy["name"] and d["name"] in node_names_final)
        hyp_kids[hy["name"]] = kids
        if kids:
            zones.append({"id": f"hyp:{hy['name']}", "kind": "hyp",
                          "label": hy["name"], "members": [hy["name"], *kids]})
    platforms, platform_name = routed.virtualization(hyps, source_kinds.read(conn), settings)
    if len(hyps) > 1 and platforms:
        zones.append({"id": "cluster", "kind": "cluster",
                      "label": platform_name or "virtualization",
                      "members": [m for hy in hyps
                                  for m in (hy["name"], *hyp_kids[hy["name"]])]})
    return {"nodes": nodes, "links": edges, "vlans": vlan_opts, "zones": zones,
            "peak_ready": bool(peak_of)}


def topology_json(graph: dict) -> str:
    """The topology graph as the map's script-safe JSON: what it draws,
    without `peak_ready` (a template flag) or the EDGE_FACTS."""
    # names/labels come from the network (LLDP sysnames, client names) —
    # escape script-breaking chars so a hostile advertisement can't XSS
    return _script_safe_json({
        "nodes": graph["nodes"],
        "links": [{k: v for k, v in e.items() if k not in EDGE_FACTS}
                  for e in graph["links"]],
        "vlans": graph["vlans"], "zones": graph["zones"]})


def _script_safe_json(obj) -> str:
    """JSON for embedding inside a <script> element: every graph that
    reaches a template's `| safe` goes through here, because names and
    descriptions come from the network and from IPAM free text."""
    return (json.dumps(obj)
            .replace("&", "\\u0026").replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


@app.get("/routed", response_class=HTMLResponse)
def routed_page(request: Request):
    settings = load_settings()
    conn = _conn()
    try:
        db.init(conn)
        graph = routed.build_routed_graph(conn, settings)
        links = shortcuts.for_page(conn, environment())
        return templates.TemplateResponse(request, "routed.html", {
            "graph_json": _script_safe_json(graph),
            "shortcuts_json": _script_safe_json(links and links.routed(graph)),
            "source_titles": source_kinds.read(conn).titles,
        })
    finally:
        conn.close()


@app.get("/topology", response_class=HTMLResponse)
def topology(request: Request):
    settings = load_settings()
    conn = _conn()
    try:
        db.init(conn)
        graph = build_topology_graph(conn, settings)
        links = shortcuts.for_page(conn, environment())
        not_read = _not_read(conn, settings)
        return templates.TemplateResponse(request, "topology.html", {
            "not_read": not_read,
            # the very first switch takes the engine a while: as the Overview says it
            "first_switch": "problem" not in (not_read or {})
                            and not conn.execute("SELECT 1 FROM devices LIMIT 1").fetchone()
                            and _first_switch(conn, settings) == "new",
            "graph_json": topology_json(graph),
            "shortcuts_json": _script_safe_json(links and links.topology(graph)),
            "peak_ready": graph["peak_ready"],
            # what an empty map says: nothing read yet, or nothing to place
            "unplaced": 0 if graph["nodes"] else len(other_devices(conn)),
            **link_sources.read(conn).for_map(conn),
        })
    finally:
        conn.close()


@app.post("/api/positions")
async def save_position(request: Request):
    try:
        body = await request.json()
        name, x, y = body.get("name"), body.get("x"), body.get("y")
        if x is not None:
            x, y = float(x), float(y)
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(400, "bad body")
    if not isinstance(name, str) or len(name) > 200:
        raise HTTPException(400, "bad name")

    def write() -> None:  # sqlite work off the event loop: a busy DB
        conn = _conn()    # must not block the server (#109)
        try:
            db.init(conn)
            if x is None or y is None:
                conn.execute("DELETE FROM positions WHERE name = ?", (name,))
            else:
                conn.execute("INSERT OR REPLACE INTO positions (name, x, y) VALUES (?, ?, ?)",
                             (name, x, y))
            conn.commit()
        finally:
            conn.close()

    import anyio
    await anyio.to_thread.run_sync(write)
    return {"ok": True}


@app.get("/api/freshness")
def api_freshness():
    """One fact for the base shell's refresh script: when the last poll
    finished (epoch seconds, null before the first poll ever). Pages reload
    when this advances rather than on a blind timer — see base.html."""
    conn = _conn()
    try:
        db.init(conn)
        ts = db.last_poll_ts(conn)
    finally:
        conn.close()
    return {"last_poll": ts}


# When this process started: /healthz gives a database that has never been
# polled this long (three poll intervals) before it calls the poller dead.
_STARTED = time.time()

# The last poll time /healthz read, per database path (#206). A read that
# meets a busy database (a poll committing) answers from this instead of
# from _STARTED, which reads as stale once the app has run three intervals.
_HEALTHZ_SEEN: dict[str, float] = {}
# ...and the poll interval read with it
_HEALTHZ_INTERVAL: dict[str, float] = {}


@app.api_route("/healthz", methods=["GET", "HEAD"], response_class=PlainTextResponse)
def healthz():
    """Is the poller alive? 200 "ok" when the last poll finished within three
    poll intervals, otherwise 503 "stale" (#111). Unauthenticated so a monitor
    needs no credentials, so it says nothing else: no version, counts, or
    timestamps. Read-only on its own connection, and a plain `def` so it runs
    in the thread pool rather than on the event loop.

    A busy database is not a dead poller: a read that times out behind a
    write answers from the last time it read. If it never has, a held write
    lock means a writer is running, so the first busy read starts the clock
    instead (#206). Only a missing
    database or poll record falls back to the startup grace period."""
    # env-only fields: the stored settings would wait 10 s on that same lock,
    # so the interval comes from this read instead, and its 1 s
    settings = load_settings(read_db=False)
    if settings.setup:
        # A new install that waits for its first password has no source to
        # poll and nothing wrong, so the image's health check (#329) doesn't
        # call it unhealthy, and an orchestrator doesn't restart it, and with
        # it the setup code, in a loop (#335).
        return PlainTextResponse("ok", headers={"Cache-Control": "no-store"})
    ts, changed, busy = None, 0, False
    try:
        conn = readonly.connect(settings.db_path, 1)
        try:
            conn.execute("BEGIN")     # one wait on the lock, not one per read
            row = conn.execute("SELECT value FROM app_state WHERE key = 'last_poll'"
                               ).fetchone()
            with contextlib.suppress(settings_store.DeclarationReadError):
                _HEALTHZ_INTERVAL[settings.db_path] = settings_store.effective(
                    settings_store.read(conn), environment())[0].get(
                        "poll_interval", POLL_INTERVAL_DEFAULT)
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'settings_history'"
                            ).fetchone():
                # a shorter interval can't make the poll before it late
                changed = conn.execute("SELECT MAX(ts) FROM settings_history "
                                       "WHERE setting = 'poll_interval'").fetchone()[0] or 0
        finally:
            conn.close()
        ts = json.loads(row[0]).get("ts") if row else None
    except sqlite3.OperationalError as e:
        busy = _is_busy(e)  # otherwise no database yet: nothing polled
    except (sqlite3.Error, ValueError, AttributeError, TypeError):
        pass  # an unreadable record: nothing polled
    if busy:
        # never read yet: a held lock means a writer is running, so the clock
        # starts now, and a lock that never clears still turns stale
        ts = _HEALTHZ_SEEN.setdefault(settings.db_path, time.time())
    elif isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(ts):
        ts = _HEALTHZ_SEEN[settings.db_path] = max(ts, changed)
    else:
        ts = _STARTED  # never polled: the grace period runs from startup
    limit = 3 * _HEALTHZ_INTERVAL.get(settings.db_path, POLL_INTERVAL_DEFAULT)
    fresh = time.time() - ts <= limit
    return PlainTextResponse("ok" if fresh else "stale",
                             status_code=200 if fresh else 503,
                             headers={"Cache-Control": "no-store"})


@app.post("/api/positions/reset")
def reset_positions():
    conn = _conn()
    try:
        db.init(conn)
        conn.execute("DELETE FROM positions")
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


PANEL_FILL_MAX = 512  # most empty positions a patch panel page will list


@app.get("/patchpanel", response_class=HTMLResponse)
def patchpanel(request: Request, panel: str | None = None):
    import re as _re

    panels = load_settings().panels or DEFAULT_PANELS
    sel = panel if panel in {p[0] for p in panels} else panels[0][0]
    _, size, pattern = next(p for p in panels if p[0] == sel)
    rx = _re.compile(pattern)
    conn = _conn()
    try:
        db.init(conn)
        rows = []
        for r in conn.execute(
                "SELECT d.name AS dev, i.name AS iface, i.description AS descr, "
                "i.oper_status, i.speed_bps, i.last_seen FROM interfaces i "
                "JOIN devices d ON d.id = i.device_id WHERE i.description IS NOT NULL"):
            m = rx.search(r["descr"] or "")
            # a pattern without a numeric capture group matches nothing useful
            if m and m.groups() and (m.group(1) or "").isdigit():
                rows.append({"port": int(m.group(1)), "dev": r["dev"],
                             "iface": r["iface"], "descr": r["descr"],
                             "oper": r["oper_status"], "speed": r["speed_bps"],
                             # no source reports it lately (#491): its status
                             # and speed are its last
                             "stale": device_view.seen_stale(r["last_seen"]),
                             "seen": r["last_seen"]})
        # surface gaps: a panel position no switch port claims is a fact worth
        # seeing (unpatched jack, dead slot, or a run whose description lost
        # its tag). A declared size also surfaces trailing empty positions.
        # An absurd position number (a typo'd description) must not build a
        # page-sized table: fill gaps only up to PANEL_FILL_MAX; ports past
        # it still show, unfilled.
        have = {r["port"] for r in rows}
        top = min(max([size, *have]) if (have or size) else 0, PANEL_FILL_MAX)
        rows += [{"port": n, "dev": None, "iface": None, "descr": None,
                  "oper": None, "speed": None, "stale": False, "seen": None}
                 for n in range(1, top + 1) if n not in have]
        rows.sort(key=lambda r: (r["port"], r["dev"] or ""))
        return templates.TemplateResponse(request, "patchpanel.html",
                                          {"rows": rows,
                                           "panels": [p[0] for p in panels],
                                           "sel": sel, "size": size})
    finally:
        conn.close()


@app.get("/vlans", response_class=HTMLResponse)
def vlans(request: Request):
    conn = _conn()
    try:
        db.init(conn)
        def parsed(ips) -> list:
            # parsed once, not once per subnet (#208)
            out = []
            for ip in ips:
                try:
                    out.append(ipaddress.ip_address(ip))
                except ValueError:
                    pass
            return out

        # every address a MAC holds, not only the one its endpoint row
        # keeps (#208): address_sightings has the rest (#198)
        live_ips = list(set(parsed(r["ip"] for r in conn.execute(
            "SELECT ip FROM endpoints WHERE ip IS NOT NULL "
            "UNION SELECT ip FROM address_sightings"))))
        ipam_ips = parsed(r["ip"] for r in conn.execute("SELECT ip FROM ipam_addresses"))

        def in_net(cidr: str, ips: list) -> int:
            try:
                net = ipaddress.ip_network(cidr, strict=False)
            except ValueError:
                return 0
            return sum(1 for a in ips if a in net)

        carriers: dict[int, list[dict]] = {}
        for r in conn.execute(
                "SELECT device, vid, source FROM device_vlans ORDER BY source != 'trunk' DESC, device"):
            carriers.setdefault(r["vid"], []).append(
                {"name": r["device"], "assumed": r["source"] == "trunk"})

        # a subnet is routed if a firewall owns an address inside it
        fw_addrs = []
        for r in conn.execute(
                "SELECT d.name dev, i.description descr, i.ip, i.ip6 "
                "FROM interfaces i JOIN devices d ON d.id = i.device_id "
                "WHERE d.role = 'firewall' AND (i.ip IS NOT NULL OR i.ip6 IS NOT NULL)"):
            for addr in (r["ip"], r["ip6"]):
                if not addr:
                    continue
                try:
                    fw_addrs.append((ipaddress.ip_address(addr.split("/")[0]),
                                     f"{addr.split('/')[0]} ({r['descr'] or r['dev']})"))
                except ValueError:
                    pass

        # ...and routed if a router carries a route covering it, even when no
        # local address sits inside (delegated IPv6 prefixes reach via a
        # next-hop downstream — "isolated" was always wrong for those)
        route_nets = []
        for r in conn.execute(
                "SELECT destination, gateway, interface, flags FROM routes"):
            # B/R flags are discard routes — the null route covering the unused
            # part of a delegated prefix says traffic is DROPPED, not delivered
            if any(f in (r["flags"] or "") for f in "BR"):
                continue
            try:
                rn = ipaddress.ip_network(r["destination"], strict=False)
            except ValueError:
                continue
            if rn.prefixlen == 0:
                # a default route covers everything; it can't say a subnet
                # is *reachable*
                continue
            route_nets.append((rn, r["gateway"], r["interface"]))

        def routed_by(cidr: str) -> str | None:
            try:
                net = ipaddress.ip_network(cidr, strict=False)
            except ValueError:
                return None
            own = next((label for a, label in fw_addrs if a in net), None)
            if own:
                return own
            # longest-prefix match wins: the specific route for a delegated
            # prefix is a better answer than the aggregate that contains it
            covering = [(rn, gw, iface) for rn, gw, iface in route_nets
                        if rn.version == net.version and rn.prefixlen <= net.prefixlen
                        and net.subnet_of(rn)]
            if not covering:
                return None
            rn, gw, iface = max(covering, key=lambda x: x[0].prefixlen)
            if gw and not gw.startswith("link#"):
                return f"via {gw.split('%')[0]} ({iface})" if iface else f"via {gw}"
            return f"on {iface}" if iface else "routed"
        subnets_by_vlan: dict[int | None, list] = {}
        for r in conn.execute("SELECT * FROM subnets ORDER BY cidr"):
            subnets_by_vlan.setdefault(r["vlan"], []).append(r)

        rows = []
        mapped_nets = []
        for v in conn.execute("SELECT * FROM vlans ORDER BY vid").fetchall():
            subs = subnets_by_vlan.pop(v["vid"], [])
            for s in subs:
                try:
                    mapped_nets.append(ipaddress.ip_network(s["cidr"], strict=False))
                except ValueError:
                    pass
            rows.append({
                "vid": v["vid"], "name": v["name"], "devices": carriers.get(v["vid"], []),
                "subnets": [{"cidr": s["cidr"], "descr": s["description"],
                             "live": in_net(s["cidr"], live_ips),
                             "ipam": in_net(s["cidr"], ipam_ips),
                             "routed": routed_by(s["cidr"])} for s in subs],
            })
        # subnets whose VLAN is unmapped (or maps to an unknown VLAN id).
        # A supernet that contains mapped subnets is an aggregate — it has no
        # VLAN of its own by design, so it's a footnote, not a finding.
        def n_mapped_inside(cidr: str) -> int:
            try:
                net = ipaddress.ip_network(cidr, strict=False)
            except ValueError:
                return 0
            return sum(1 for m in mapped_nets
                       if m.version == net.version and m != net and m.subnet_of(net))

        orphans, aggregates = [], []
        for vid, group in subnets_by_vlan.items():
            for s in group:
                inside = n_mapped_inside(s["cidr"])
                if inside:
                    aggregates.append({"cidr": s["cidr"], "descr": s["description"],
                                       "n": inside})
                else:
                    orphans.append({"cidr": s["cidr"], "descr": s["description"], "vlan": vid,
                                    "live": in_net(s["cidr"], live_ips),
                                    "ipam": in_net(s["cidr"], ipam_ips),
                                    "routed": routed_by(s["cidr"])})
        return templates.TemplateResponse(request, "vlans.html", {
            "vlans": rows, "orphans": orphans, "aggregates": aggregates,
        })
    finally:
        conn.close()




@app.get("/drift", response_class=HTMLResponse)
def drift(request: Request):
    settings = load_settings()
    conn = _conn()
    try:
        db.init(conn)
        report = drift_report(conn, settings)
        at = report["pin_checked_at"]
        refusal = report["pin_refusal"]
        if refusal is not None:
            left = refusal["retry_at"] - db.now()
            refusal = {**refusal, "ago": human_age(max(0, (db.now() - refusal["at"]) / 60)),
                       "retry": human_age(left / 60) if left > 0 else None}
        return templates.TemplateResponse(request, "drift.html", {
            **report, "pin_refusal": refusal,
            "pin_age": human_age(max(0, (db.now() - at) / 60)) if at is not None else None,
        })
    finally:
        conn.close()


# --- operator actions: on-demand poll + LibreNMS rediscovery ----------------

def _json_state(conn, key: str):
    import json as _json

    raw = db.get_state(conn, key)
    try:
        return _json.loads(raw) if raw else None
    except ValueError:
        return None


def _seconds(x: float) -> str:
    return f"{x:.1f} s" if x < 100 else f"{x:,.0f} s"


def _poll_cost(conn, sources: list[str]) -> list[dict]:
    """Per-source poll time for /ops (#83): the last collect() and the
    median of the recent successful ones, plus what LibreNMS spent on
    statistics calls, so the cost of PATCHBAY_LIBRENMS_DISCARDS (#86) and a
    slow source show without a shell. Configured sources only, and only
    once they have polled."""
    from statistics import median

    from .collectors.librenms import NAME as LIBRENMS, STATISTICS_STATE_KEY

    times = db.poll_times(conn)
    stats = _json_state(conn, STATISTICS_STATE_KEY)
    out = []
    for src in sources:
        e = times.get(src)
        if not isinstance(e, dict) or not isinstance(e.get("last"), (int, float)):
            continue
        recent = [x for x in e.get("recent") or [] if isinstance(x, (int, float))]
        # the median per mode (#83): what a setting costs, read directly
        by_mode = e.get("by_mode") if isinstance(e.get("by_mode"), dict) else {}
        modes = []
        for mode, mode_times in sorted(by_mode.items()):
            mode_times = [x for x in mode_times or [] if isinstance(x, (int, float))]
            if mode_times:
                n = len(mode_times)
                modes.append(f"{mode}: {_seconds(median(mode_times))} "
                             f"({n} {'poll' if n == 1 else 'polls'})")
        note = ""
        if src == LIBRENMS and isinstance(stats, dict):
            note = (f"discards on · {counted(stats.get('calls', 0), 'statistics call')}"
                    if stats.get("on") else "discards off")
            if stats.get("on") and stats.get("error"):
                note += f" · stopped after {stats['error']}"
        out.append({"source": src, "last": _seconds(e["last"]),
                    "failed": e.get("ok") is False,
                    "median": _seconds(median(recent)) if recent else "—",
                    "n": len(recent), "note": note,
                    "modes": "median by mode · " + ", ".join(modes)
                             if modes else ""})
    return out


def _config_keep_text(s) -> str:
    """Effective per-device config revision keep, and whether it's the default."""
    if s.config_keep is None:
        return "everything this cycle (stored setting unreadable)"
    value = "unlimited" if s.config_keep == 0 else str(s.config_keep)
    return f"{value} per device" + _or_default(s, "config_keep")


def _or_default(s, name: str) -> str:
    return "" if name in s.configured else " · default"


def _alert_snapshot_view(s) -> dict:
    """Snapshot on critical (#66) as the pages state it: the flag, the
    cooldown and keep count, and one line saying all three."""
    cooldown = (f"at most one per {s.alert_snapshot_cooldown} min"
                if s.alert_snapshot_cooldown else "no cooldown")
    keep = (f"keeps the newest {s.alert_snapshot_keep}"
            if s.alert_snapshot_keep else "keeps all")  # None: none pruned
    return {"on": s.alert_snapshot, "cooldown": s.alert_snapshot_cooldown,
            "keep": s.alert_snapshot_keep,
            "text": f"on · {cooldown} · {keep}" if s.alert_snapshot else "off"}


def _env_config(s) -> list[tuple[str, list[tuple[str, str]]]]:
    """What only the env file sets, as patchbay understood it, without
    secrets. Settings has the rest (#262)."""
    return [
        ("serving", [
            ("PATCHBAY_DB", s.db_path),
            ("PATCHBAY_KEY_FILE", key_file(environment())),
            ("PATCHBAY_TLS_VERIFY (outbound)",
             {True: "on", False: "off"}.get(s.tls_verify, str(s.tls_verify))),
            ("PATCHBAY_TLS", s.tls_mode +
             (f" · cert {s.tls_cert} · key {s.tls_key}" if s.tls_mode == "direct" else "")),
            ("PATCHBAY_AUTH", s.auth_mode +
             (f" · a sign-in lasts {access.lifetime_text(s.session_hours)}"
              + {"env": " (PATCHBAY_SESSION_HOURS)", "stored": " (Settings)",
                 "default": ""}[s.session_hours_from]
              if s.auth_mode != "none" else "") +
             (" · password kept in the database" if s.auth_mode == "password"
              and not access.env_lock(environment()) else "")),
            (sources.OVERRIDE, "on · anyone who can open patchbay can edit sources"
             if sources.open_to_all(environment())
             else "no effect · sign-in is on" if sources.signed_in(environment()) else "off"),
            ("PATCHBAY_ALLOWED_HOSTS", "any host" if s.allowed_hosts is None
             else ", ".join(s.allowed_hosts) or "loopback only (no usable entry)"),
            # whether the endpoint is on, never the token
            ("PATCHBAY_MCP_TOKEN", {"env": "set · /mcp answers",
                                    "stored": "created on Settings · /mcp answers",
                                    None: "— · /mcp off"}[auth.mcp_token_source(s)]),
            ("PATCHBAY_MCP_CONFIG_DIFFS", "on · config_diff returns scrubbed diffs"
             if s.mcp_config_diffs else "off · no config text leaves"),
        ]),
        ("snapshots", [
            ("PATCHBAY_SNAPSHOT_DIR", s.snapshot_dir),
            ("PATCHBAY_SNAPSHOT_DELIVER_DIR",
             s.snapshot_deliver_dir if s.snapshot_deliver_from == "env" else "—"),
        ]),
    ]


def _settings_file_view(conn: sqlite3.Connection, doc: dict, env) -> dict:
    """The settings file beside the stored settings (ADR-0005 rule 1): what
    importing it would change. Reading it never changes anything."""
    if "sources" not in doc and settings_store.starts_empty(conn, env):
        doc = {**doc, "sources": []}        # an import can add the first ones
    view = {"path": settings_store.settings_file(env), "found": False,
            "errors": [], "changes": []}
    try:
        file = settings_store.site_file(env)
    except settings_store.BadSettings as e:
        return {**view, "errors": e.errors}
    if file is None:
        return view
    changes = settings_store.diff(doc, settings_store.with_file(doc, file))
    locked = not sources.editable(env)      # offered with the rest, one would refuse them all
    # devices and SNMP credentials reach the engine: only `patchbay settings
    # import` takes them from a file (#354)
    return {**view, "found": True,
            "changes": [c for c in changes if not (locked and c.setting in settings_store.SOURCE_SETTINGS)
                        and c.setting not in settings_store.DEVICE_SETTINGS],
            "devices_ignored": any(c.setting in settings_store.DEVICE_SETTINGS for c in changes),
            "sources_ignored": "sources" in file and "sources" not in doc,
            "sources_locked": locked and any(c.setting in settings_store.SOURCE_SETTINGS
                                             for c in changes)}


SETTINGS_HISTORY_SHOWN = 20


def _mcp_token_view(conn: sqlite3.Connection, settings, env) -> dict:
    """The MCP token control (#340): who sets the token, and when a token
    made here was created. Never the token or its hash."""
    held = mcp_token.read(conn)
    return {"env": bool(settings.mcp_token), "signed_in": sources.signed_in(env),
            "exists": held is not None, "version": mcp_token.version(held),
            "created": local_time(held[1]) if held and held[1] else None}


def _backup_ago(view: dict) -> dict:
    return {**view, "ago_text": None if view["ago"] is None else human_age(view["ago"])}


def _backups_view(conn: sqlite3.Connection, settings, env) -> dict:
    """The Backups section's status (#341): the schedule, the last backup,
    and whether this page offers a download."""
    found = scheduled_backup.downloadable(premigrate.backup_dir(settings.db_path))
    return {**_backup_ago(scheduled_backup.view(conn, settings)),
            "signed_in": sources.signed_in(env), "count": len(found),
            # the newest of any kind, as Ops has it
            "newest_ago": human_age(max(0, round((time.time() - found[0]["mtime"]) / 60)))
            if found else None}


BACKUP_KINDS = {"scheduled": "scheduled", "on-demand": "Back up now",
                "upgrade": "before an upgrade", "manual": "patchbay backup"}
# what Back up now came to, by the word in `?backup=` (scheduled_backup.Refused)
BACKUP_NOTES = {
    "running": "A backup was already running, so patchbay didn't start another. This page "
               "lists it once it's done.",
    "full": "patchbay made no backup: the disk that holds its data folder is full, or almost full. "
            "Free some space, then try again.",
    "folder": "patchbay made no backup: it can't write to the backups folder. Check the folder's "
              "owner and permissions, then try again.",
    "shared": "patchbay made no backup: the backups folder is inside the folder that snapshots "
              "are delivered to, which a sync client reads. Move one of them.",
    "failed": "patchbay made no backup. Try again in a minute. If it fails again, the web "
              "service's log says why.",
}


def _password_in_backup(conn: sqlite3.Connection, env) -> bool:
    """Whether a backup has the password that signs you in: not one from the env file."""
    return access.env_lock(env) is None and access.read(conn).has_password


def _backup_now_view(conn: sqlite3.Connection, settings, env, asked: str | None) -> dict:
    """**Back up now** on Ops and on setup's last screen (#698): the newest
    backup, what it holds of the changes so far, and how the last try went."""
    folder = premigrate.backup_dir(settings.db_path)
    newest = next(iter(scheduled_backup.downloadable(folder)), None)
    if newest:
        newest.update(kind_text=BACKUP_KINDS[newest["kind"]], when=local_time(newest["mtime"]),
                      ago=human_age(max(0, round((time.time() - newest["mtime"]) / 60))),
                      holds=scheduled_backup.holds(conn, folder, newest["name"]))
    password = _password_in_backup(conn, env)
    return {"signed_in": sources.signed_in(env), "newest": newest, "dir": folder,
            "password": password, "env_password": settings.auth_mode == "password" and not password,
            "mode": scheduled_backup.mode(settings), "problem": BACKUP_NOTES.get(asked or ""),
            "made": asked == "done" and bool(newest) and newest["kind"] == "on-demand"}


def _share_view(settings, env) -> dict:
    """The Snapshots section's note on delivery (#342): what sets the
    folder, and whether the share exists."""
    return {"from": settings.snapshot_deliver_from, "dir": settings.snapshot_deliver_dir,
            "on": settings.snapshot_share, "mounted": config.share_mounted(),
            "env_dir": env.get("PATCHBAY_SNAPSHOT_DELIVER_DIR") or None,
            "env_file": env.get("PATCHBAY_ENV", ".env")}


def _signin_view(settings, env, https: bool = True) -> dict:
    """The password control (#335): who owns the password, and whether a
    signed-in session may change it. Never the password or its hash. And
    the sign-in lifetime (#531): its value, who sets it, and the choices."""
    on = settings.auth_mode in ("password", "oidc")
    hours = settings.session_hours
    return {"locked": access.env_lock(env), "mode": settings.auth_mode,
            "changeable": access.env_lock(env) is None and settings.auth_mode == "password",
            "on": on, "hours": hours, "lifetime": access.lifetime_text(hours),
            "lifetime_from": settings.session_hours_from,
            "lifetime_var": access.LIFETIME_VAR,
            "choices": [(h, access.lifetime_text(h)) for h in access.SESSION_PRESETS],
            "plain_http": on and not https and hours > access.SESSION_PLAIN_HTTP_MAX}


def _read_settings_page(view: dict) -> None:
    """Fill the Settings page's context from the database. Raises when it
    can't all be read: half the settings would pass for all of them."""
    from . import adopt, login_view

    env = environment()
    conn = _conn()
    try:
        db.init(conn)
        stored = settings_store.read(conn)
        doc, notes = settings_store.effective(stored, env)
        known = settings_view.Known(conn)
        file = _settings_file_view(conn, doc, env)
        # a first start that can't use its file imports nothing, so these
        # settings are incomplete, and no save can succeed until it's fixed
        blocked = not stored.seeded and bool(file["errors"])
        settings = load_settings()
        view.update(
            readable=True, blocked=blocked, editable=not blocked,
            tables=settings_view.tables(doc, known), groups=settings_view.groups(doc),
            devices=known.device_choices(), networks=known.network_choices(),
            left_out=settings_view.left_out(stored.skipped if stored.seeded else notes),
            conflicts=_json_state(conn, "declaration_conflicts") or [],
            sources=source_view.page(conn, stored, doc, env, settings, blocked),
            logins=login_view.page(conn, stored, doc, env, settings, blocked),
            device_list=managed_devices.page(conn, stored, doc, settings,
                                             sources.signed_in(env) and not blocked, env),
            systems=managed_devices.systems(conn),
            neighbor_list=neighbors.page(conn, doc, bool(settings.vsphere_host)),
            snmp_change=snmp_rotation.view(conn),
            adopt=adopt.page(conn, doc, settings, sources.signed_in(env) and not blocked),
            unused=settings_store.unused_lines(env) if stored.seeded else [],
            unused_sources=settings_store.unused_lines(env, sources.VARS)
            if "sources" in stored.doc else [],
            env_file=env.get("PATCHBAY_ENV", ".env"),
            mcp=_mcp_token_view(conn, settings, env),
            backups=_backups_view(conn, settings, env),
            share=_share_view(settings, env),
            signin=_signin_view(settings, env, view.get("https", True)),
            file=file, export=None if blocked else settings_store.to_toml(doc),
            changes=settings_store.history(conn, SETTINGS_HISTORY_SHOWN,
                                           settings_view.value_text),
            wizard_open=wizard.pending(conn),
            wizard_stopped=_wizard_stopped(conn),
            poll_lines=stack_health.poll_lines(conn))
        state = wizard.read(conn)
        view["wizard_left"] = [] if state is None or state.finished else [
            wizard.TITLES[s] for s in wizard.steps(settings, state.runs)
            if s not in _screens_done(state, view)]
        login_view.suggest(view["logins"], view["systems"])
    finally:
        conn.close()


def _wizard_stopped(conn) -> bool:
    """Setup was stopped (#457), not finished: Settings still links to it."""
    state = wizard.read(conn)
    return state is not None and state.dismissed and not state.finished


def _saved(step: str, view: Mapping[str, Any]) -> bool:
    """Whether something that this setup screen is for is saved. `view`:
    _read_settings_page's."""
    devices = view.get("device_list", {}).get("devices", ())
    if step == "device":
        return bool(devices)
    if step == "neighbors":     # one more device, or a neighbor that you dismissed
        neighbors_ = view.get("neighbor_list", {})
        return len(devices) > 1 or bool(neighbors_.get("dismissed") or neighbors_.get("forgotten"))
    return source_view.controller_saved(view.get("sources", {}).get("rows", ()))


def _screen_saved(step: str) -> bool:
    """Whether something that this setup screen is for is saved, now or from an
    earlier visit. Next without it counts as skipped."""
    view: dict = {}
    with contextlib.suppress(sqlite3.Error, settings_store.DeclarationReadError):
        _read_settings_page(view)
    return _saved(step, view)


def _screens_done(state: wizard.State, view: Mapping[str, Any]) -> dict[str, str]:
    """The screens that you went on from or skipped, and the ones that have what
    they are for, also when you left setup right after: a switch, or a
    controller that patchbay has read. A switch or controller that is saved wins
    over a recorded skip. `view`: _read_settings_page's."""
    has = {"device": any(not d["nothing"] for d in view.get("device_list", {}).get("devices", ())),
           "controller": source_view.controller_read(view.get("sources", {}).get("rows", ()))}
    added = {s: wizard.DONE for s, how in state.steps.items()
             if how == wizard.SKIPPED and s in has and _saved(s, view)}
    return {**{s: wizard.DONE for s, there in has.items() if there}, **state.steps, **added}


def _settings_view(request: Request, page: str, section: settings_nav.Section | None = None,
                   ) -> dict:
    """The context of a Settings page (#447): every section's, so that each
    page's links and the overview's cards can say how each one stands."""
    view: dict = {"readable": False, "editable": False, "title_of": settings_view.title,
                  "asked": settings_view.asked(request.query_params),
                  "value_text": settings_view.value_text, "singles": settings_view.SINGLES,
                  "settings_page": page, "section": section,
                  "nav_groups": settings_nav.nav(), "search_index": settings_nav.index_for_page(),
                  "settings_script": page != "search", "show_export_note": page == "overview"}
    view["password_note"] = PASSWORD_NOTES.get(request.query_params.get("password", ""))
    view["session_note"] = SESSION_NOTES.get(request.query_params.get("session", ""))
    view["https"] = auth.served_over_https(request, load_settings(read_db=False))
    # corrupt, or locked past the timeout: say so, and show no settings
    # rather than none
    with contextlib.suppress(sqlite3.Error, settings_store.DeclarationReadError):
        _read_settings_page(view)
    view["section_states"] = settings_nav.states(view)
    return view


def _section_for_query(request: Request) -> str | None:
    """Where a link that still names the single page's query goes: the section
    of the entry that it opens (shortcuts.py), or of the note a form left."""
    q = request.query_params
    for key in ("add", "show"):
        if (s := settings_nav.setting_section(q.get(key, ""))) is not None:
            return s.slug
    if "password" in q or "session" in q:
        return "access"
    if "logins" in q:
        return "logins"
    return None


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    """The overview: a card for each section (#447). A link with a query from
    the single page that Settings used to be goes to its section."""
    if (slug := _section_for_query(request)) is not None:
        return _see(f"/settings/{slug}?{request.url.query}")
    view = _settings_view(request, "overview")
    view.update(moved=settings_nav.redirects(), prefixes=settings_nav.PREFIXES)
    return templates.TemplateResponse(request, "settings.html", view)


@app.get("/settings/search", response_class=HTMLResponse)
def settings_search(request: Request, q: str = ""):
    """Find a setting by its name or description (#447): a plain GET, so it
    works without a script."""
    q = q[:settings_nav.QUERY_MAX]
    view = _settings_view(request, "search")
    view.update(query=q, results=settings_nav.search(q))
    return templates.TemplateResponse(request, "settings_search.html", view)


# The setup wizard (#358): what a new install asks after its first password.
# Every screen is a part of Settings, drawn from the same context
# (_read_settings_page), and every form on it posts to a Settings route with
# `next`, the screen to come back to. These routes only show the screens and
# remember how far you got (wizard.py). They take a signed-in session: the
# wizard comes after the password, never with the setup code alone.

def _wizard_session(request: Request) -> None:
    if not _signed_in(request, load_settings(read_db=False)):
        raise HTTPException(403, "The setup wizard takes a signed-in session.")


def _wizard_state() -> wizard.State | None:
    conn = _conn()
    try:
        db.init(conn)
        return wizard.read(conn)
    except sqlite3.Error:
        raise HTTPException(409, "patchbay can't read its database. Try again.")
    finally:
        conn.close()


def _see(where: str) -> Response:
    return Response(status_code=303, headers={"Location": where, "Cache-Control": "no-store"})


def _done_with_wizard() -> Response:
    return _see("/settings")


def _key_file_view(env) -> dict:
    """The key file's place in the container, and the commands that copy it
    out (decision 9: no download). The service is `patchbay` in the stack
    file, and so is the container in the Podman units."""
    path = os.path.abspath(key_file(env))
    return {"path": path, "exists": Vault(env).exists(),
            "docker": f"docker compose cp patchbay:{path} ./patchbay.key",
            "podman": f"podman cp patchbay:{path} ./patchbay.key"}


def _in_setup(back: str | None) -> str | None:
    """The setup screen that posted a form, when `back` (_back) is one and setup is
    open: the answer is that screen, with what happened in its own step (#677)."""
    step = (back or "").rpartition("/")[2]
    if step not in wizard.STEPS:
        return None
    state = _wizard_state()
    if state is None or state.finished or step not in wizard.steps(load_settings(), state.runs):
        return None
    return step


def _added(view: dict, name: str | None) -> dict | None:
    """The device that `?added=` names, from the list: a link can't put words
    on the page."""
    return next((d for d in view.get("device_list", {}).get("devices", ())
                 if d["name"] == name), None)


def _older_tries(view: Mapping[str, Any]) -> list[str]:
    """The devices whose last try was before the login was saved, so that it
    says nothing about the new one. A device that the engine holds back has
    no try of its own: for it, the engine gets a while to read the list. A
    model that the engine lacks is judged from the list as it is now, so it
    is said at once (#699)."""
    written = config_backup.list_written()
    if written is None:
        return []

    def older(s) -> bool:
        if s.state == backup_state.WAITING and s.why.kind == "model":
            return False
        if s.state != backup_state.FAILED or s.end is None:
            return db.now() - written < 120
        # For a few seconds after a save, the engine hasn't read the list: a run
        # that it stops for its time then began before the save, too
        stopped = s.why.kind == "timeout" and s.why.fix == "device"
        lead = backup_state.RUN_LIMIT_S if stopped and db.now() - written < 30 else 0
        return s.end - lead <= written

    return [name for name, b in view.get("logins", {}).get("by_device", {}).items()
            if (s := b["state"]) and s.bad and older(s)]


def _unproven(view: Mapping[str, Any]) -> None:
    """Right after a login is saved, a success from before the engine's list was
    written says nothing about it: that device waits for its next try, until
    the engine says which ones it changed."""
    written = config_backup.list_written()
    if written is None or db.now() - written >= 120:
        return
    for b in view.get("logins", {}).get("by_device", {}).values():
        s = b["state"]
        if (s and s.state == backup_state.OK and s.end is not None and s.end <= written
                and not b["paused"]):
            b.update(state=dataclasses.replace(s, state=backup_state.AGAIN),
                     label=backup_state.LABELS[backup_state.AGAIN])


def _wizard_backup(request: Request, settings, env) -> dict | None:
    with contextlib.suppress(sqlite3.Error), db.connect(settings.db_path) as conn:
        return _backup_now_view(conn, settings, env, request.query_params.get("backup"))
    return None


# how long after an add the neighbors screen polls by itself, and the pause between its polls
LOOK_S, LOOK_EVERY_S = 600, 30


def _looking(settings) -> dict[str, int] | None:
    """Whether the neighbors screen still polls by itself (#727), and in how
    many seconds it starts and stops. The server says so, because each poll
    reloads the page: `left` runs from the newest add, and `wait` from the last
    poll's end, whoever asked for it."""
    with contextlib.suppress(sqlite3.Error), db.connect(settings.db_path) as conn:
        added, polled = managed_devices.last_added(conn), db.last_poll_ts(conn)
        if added is not None and (left := int(added + LOOK_S - db.now())) > 0:
            wait = 0 if polled is None else int(polled + LOOK_EVERY_S - db.now()) + 1
            return {"left": left, "wait": min(max(wait, 0), LOOK_EVERY_S)}
    return None


def _wizard_page(request: Request, step: str, status: int = 200, **extra) -> Response:
    """A setup screen. `extra` says what a form on it came to (#677): `part`,
    the step that it belongs to ("snmp", "switch", or "login"), `error` or
    `said`, and what the form needs to show again."""
    settings = load_settings()
    state = _wizard_state() or wizard.State()
    order = wizard.steps(settings, state.runs)
    view: dict = {"readable": False, "editable": False, "title_of": settings_view.title,
                  "asked": None, "value_text": settings_view.value_text,
                  "singles": settings_view.SINGLES}
    with contextlib.suppress(sqlite3.Error, settings_store.DeclarationReadError):
        _read_settings_page(view)
    if step == "neighbors":
        _look_up_neighbors(view)
        view["looking"] = _looking(settings)
    if step == "controller" and view["readable"]:
        view["controller"] = source_view.controller(view["sources"], view["poll_lines"],
                                                    state.unread)
        # whether what was typed there would be lost: it differs from what is saved (#700)
        was = (view["controller"]["row"] or {}).get("inputs", {})
        typed = extra.get("typed")
        view["lost"] = bool(typed) and not extra.get("saved") and bool(
            extra.get("retype") or any(v != was.get(k, "") for k, v in typed.items()))
    env = environment()
    backups_group = next((g for g in view.get("groups", ()) if g["anchor"] == "backups"), None)
    view.update(
        step=step, order=order, titles=wizard.TITLES, next=wizard.path(step),
        seen=_screens_done(state, view), runs=state.runs or "switches",
        # only an engine that the stack runs can take a switch
        asks=step == order[0] and wizard.runs_monitor(settings),
        stack_monitor=wizard.runs_monitor(settings),
        devices_href="#devices", wizard_base=wizard.BASE,
        monitor=next((m for m in settings.managed if m.role == "monitor"), None),
        backup_item=next((v for v in backups_group["items"] if v["name"] == "backup_schedule"),
                         None) if backups_group else None,
        backup_dir=premigrate.backup_dir(settings.db_path), key=_key_file_view(env),
        backup_now=_wizard_backup(request, settings, env) if step == "finish" else None,
        poll_minutes=max(1, round(settings.poll_interval / 60)),
        added=_added(view, request.query_params.get("added")),
        setup_said=request.query_params.get("saved"), **extra)
    if view["setup_said"] == "login":
        _unproven(view)
    view["older"] = _older_tries(view) if view["setup_said"] == "login" else []
    # a way to the logins that stays in setup: the first screen holds them (#672)
    for row in view.get("sources", {}).get("managed", ()):
        if row.get("poll") and "device" in order:
            row["poll"]["href"] = wizard.path("device") + "#logins"
    if view.get("login_typed") and view["readable"]:
        from . import login_view
        view["login_retry"] = login_view.retry(view["login_typed"], view["logins"],
                                               view.get("login_errors"), view.get("error") or "")
        view["retype"] = any(v for k in ("password", "enable") for v in view["login_typed"].get(k, ()))
    response = templates.TemplateResponse(request, "wizard.html", view, status_code=status)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get(wizard.BASE)
def wizard_start(request: Request, _: None = Depends(_wizard_session)):
    """Pick up where you left off: the first screen you haven't seen."""
    state = _wizard_state()
    if state is None or state.finished:
        return _done_with_wizard()
    return _see(wizard.path(wizard.resume(state, wizard.steps(load_settings(), state.runs))))


@app.get(wizard.BASE + "/{step}", response_class=HTMLResponse)
def wizard_screen(request: Request, step: str, _: None = Depends(_wizard_session)):
    if step not in wizard.STEPS:
        raise HTTPException(404, "There is no such setup screen.")
    state = _wizard_state()
    if state is None or state.finished:
        return _done_with_wizard()
    if step not in wizard.steps(load_settings(), state.runs):
        # one that this network doesn't need, or the device screens, with engines that you
        # run yourself
        return _see(wizard.BASE)
    polled = request.query_params.get("poll") if step == "neighbors" else None
    return _wizard_page(request, step, poll_result=polled if polled in ("done", "busy") else None)


def _wizard_post(request: Request) -> None:
    if not auth.same_site(request):
        raise HTTPException(403, "The request doesn't say where it came from.")


@app.post(wizard.BASE + "/dismiss")
def wizard_dismiss(request: Request, _: None = Depends(_wizard_session)):
    """Stop offering setup without finishing it (#457): Settings drops
    "Continue setup" and keeps a link to the wizard."""
    _wizard_post(request)
    conn = _conn()
    try:
        db.init(conn)
        wizard.dismiss(conn)
    except sqlite3.Error:
        raise HTTPException(409, "patchbay can't write to its database. Try again.")
    finally:
        conn.close()
    return _see("/settings")


@app.post(wizard.BASE + "/network")
def wizard_network(request: Request, _: None = Depends(_wizard_session),
                   f: dict[str, str] = Depends(_form)):
    """What runs the network (#687): it decides which screens there are. You
    can change the answer until you finish, and it changes nothing else."""
    _wizard_post(request)
    runs = f.get("runs", "")
    if runs not in wizard.ORDERS:
        raise HTTPException(400, "That isn't an answer to the question.")
    view: dict = {}
    try:
        conn = _conn()
        try:
            db.init(conn)
            if not wizard.answer(conn, runs):
                return _done_with_wizard()
        finally:
            conn.close()
        with contextlib.suppress(settings_store.DeclarationReadError):
            _read_settings_page(view)
    except sqlite3.Error:
        raise HTTPException(409, "patchbay can't write to its database. Try again.")
    seen = _screens_done(_wizard_state() or wizard.State(), view)
    return _see(wizard.path(wizard.answered(seen, wizard.steps(load_settings(), runs))))


@app.post(wizard.BASE + "/poll")
def wizard_poll(request: Request, _: None = Depends(_wizard_session)):
    """Poll now, on the neighbors screen (#457): the poll that Ops runs, then
    back to the screen. The engine is not asked anything: the poll reads what
    the engines already have."""
    _wizard_post(request)
    state = _wizard_state()
    if state is None or state.finished:
        return _done_with_wizard()
    try:
        _run_poll()
        how = "done"
    except HTTPException as e:
        if e.status_code not in (409, 503):
            raise
        how = "busy"
    return _see(wizard.path("neighbors") + f"?poll={how}")


@app.post(wizard.BASE + "/{step}")
def wizard_move(request: Request, step: str, _: None = Depends(_wizard_session),
                f: dict[str, str] = Depends(_form)):
    """Go on from a screen (`go`: next or finish), or leave the last one for
    now (skip). Finishing takes the confirmation that you saved the key file,
    once there is one."""
    if step not in wizard.STEPS:
        raise HTTPException(404, "There is no such setup screen.")
    _wizard_post(request)
    state = _wizard_state()
    if state is None or state.finished:
        return _done_with_wizard()
    order = wizard.steps(load_settings(), state.runs)
    go = f.get("go", "")
    if go not in ("next", "skip", "finish") or step not in order:
        raise HTTPException(400, "That isn't a step of the setup.")
    # a switch or device that was looked up or refused, and no script asked
    if step in wizard.DEVICE_STEPS and f.get("unsaved"):
        typed = {k: f.get(k, "") for k in ("host", "name", "address", "snmp", "neighbor",
                                          "neighbor_name")}
        return _wizard_page(request, step, typed=typed, part="switch", unsaved_go=go)
    # the controller's form isn't saved, and no script asked (#700)
    if step == "controller" and f.get("unsaved"):
        typed = {k: f[k] for k in ("address", "site", "verify", "ca_file", "user") if k in f}
        typed["address"] = sources.split_login(typed.get("address", ""))[0]
        return _wizard_page(request, step, typed=typed, unsaved_go=go, retype="retype" in f)
    if go == "finish":
        if step != order[-1]:
            raise HTTPException(400, "Setup finishes on its last screen.")
        if Vault(environment()).exists() and f.get("key_saved") != "yes":
            return _wizard_page(request, step, 400, key_error=(
                "Nothing changed. Copy the key file first, then confirm that you saved it."))
    how = wizard.DONE if go == "next" and _screen_saved(step) else wizard.SKIPPED
    conn = _conn()
    try:
        db.init(conn)
        if go == "finish":
            moved = wizard.finish(conn)
        else:
            moved = wizard.record(conn, step, how)
    except sqlite3.Error:
        raise HTTPException(409, "patchbay can't write to its database. Try again.")
    finally:
        conn.close()
    if not moved:
        return _done_with_wizard()
    if go == "finish":
        return _see("/topology")
    following = wizard.after(step, order)
    # skipping the last screen leaves the setup open: Settings links back
    return _see(wizard.path(following) if following else "/")


SOURCE_EDIT_LOCKED = (
    "\n\nSwitching edits a data source, and patchbay doesn't allow that while sign-in "
    "is off. To switch, turn on sign-in, or set PATCHBAY_OPEN_SOURCE_EDITING=on in your "
    "env file for the change and turn it off afterward. Until then, leave this item open: Keep the source closes it for good.")


def _review_editable(items: list) -> list:
    """While sources can't be edited, a review item whose choice ends in a
    source edit says what to do instead, and has no button for the edit. The
    route still refuses (ADR-0005 rule 4): this only stops offering a button
    that can't work."""
    if sources.editable(environment()):
        return items
    out = []
    for it in items:
        if managed.choice_source(it.get("choice")):
            it = {**it, "body": it["body"] + SOURCE_EDIT_LOCKED,
                  "options": [o for o in it["options"] or () if o["id"] != managed.SWITCH]}
        out.append(it)
    return out


# the tabs of Ops, as `/ops?tab=...` (#587); Status is the page without a tab
OPS_TABS = ("status", "collect", "pins", "env")


@app.get("/ops", response_class=HTMLResponse)
def ops(request: Request):
    from .collectors import available

    settings = load_settings()
    readable = settings.declarations_readable
    last_poll = None
    header: dict = {"ages": {}}
    poll_cost: list = []
    reached: list = []
    titles: dict[str, str] = {}
    pin_panel = None
    update = None
    backup = None
    backup_now = None
    review_items: list = []
    conn = None
    try:
        conn = _conn()
        db.init(conn)
        conn.commit()   # init may have added review items for this upgrade
        update = update_check.view(conn, settings)
        backup = _backup_ago(scheduled_backup.view(conn, settings))
        backup_now = _backup_now_view(conn, settings, environment(),
                                      request.query_params.get("backup"))
        if managed.offer(conn, settings):
            conn.commit()
        review_items = _review_editable(
            review.active(conn, settings, {**upgrade_notes.CHECKS, **managed.CHECKS}))
        last_poll = _json_state(conn, "last_poll")
        # the sources the last poll reached by a remembered address (#307)
        reached = [{**r, "ago": human_age(max(0, round((db.now() - r["at"]) / 60)))
                    if isinstance(r["at"], (int, float)) else None,
                    "title": sources.SOURCES[r["source"]].title}
                   for r in dns_fallback.reached(dns_fallback.load(conn), settings)]
        if last_poll:
            try:
                last_poll["ago"] = round((db.now() - last_poll["ts"]) / 60)
                last_poll["failed"] = any(l.startswith("[fail]") for l in last_poll["lines"])
                last_poll["warned"] = any(l.startswith("[warn]") for l in last_poll["lines"])
            except (ValueError, KeyError, TypeError, AttributeError):
                last_poll = None
        header = _header(conn, settings)
        poll_cost = _poll_cost(conn, sorted(available(settings)))
        titles = source_kinds.read(conn).titles
        pin_panel = _pins_view(conn, settings)
    except sqlite3.Error:
        # corrupt or locked past the timeout: still render
        readable = False
        last_poll, header, poll_cost, reached = None, {"ages": {}}, [], []
        pin_panel = None
    finally:
        if conn is not None:
            conn.close()
    tab = request.query_params.get("tab", "status")
    if tab not in OPS_TABS or (tab == "pins" and not pin_panel):
        tab = "status"
    return templates.TemplateResponse(request, "ops.html", {
        "tab": tab,
        "sources": sorted(available(settings)), **header,
        "config": _env_config(settings),
        # Settings lists the values that the first start couldn't import
        "warnings": [w for w in settings.parse_warnings
                     if w != UNREADABLE and not settings_store.left_out_of(w)],
        "unreadable": not readable,
        "last_poll": last_poll,
        "poll_cost": poll_cost,
        "source_titles": titles,
        "reached": reached,
        "pins": pin_panel,
        "update": update,
        # read from the process, so it shows even when the database can't be read
        "stack": _stack_view(),
        # the engines' credentials (#353): read from the shared volumes
        "rotation": rotation.view(settings.auth_mode in ("password", "oidc")),
        # the engines the stack runs (#352); the panel fills in after the page, as
        # asking each engine takes a moment
        "stack_health": bool(settings.managed),
        "bundle_allowed": sources.signed_in(environment()),
        # the engine's database refuses its password (#404): the reset to run
        "engine_db": rotation.db_refused(),
        "rotation_note": ROTATION_NOTES.get(request.query_params.get("rotated", "")),
        "backup": backup,
        "backup_now": backup_now,
        "review_items": review_items,
        # open UI + any Host accepted: a web page the operator visits can
        # rebind its own name to this address and drive the UI
        "host_exposed": settings.auth_mode == "none" and settings.allowed_hosts is None,
        "oidc_tls_unverified": auth.oidc_tls_unverified(settings),
        "oidc_anyone": auth.oidc_anyone(settings),
    })


def _backup_download_gate(request: Request) -> None:
    """The backup pages and the download take a signed-in session (#341): with
    sign-in off, nobody is known, and the file holds secrets. A browser says
    where a request came from; a link from another site is refused."""
    if not sources.signed_in(environment()):
        raise HTTPException(403, "Sign-in is off, so patchbay offers no download. The backups "
                                 "are in the backups folder of the data directory.")


def _backup_same_site(request: Request) -> None:
    if request.headers.get("sec-fetch-site") not in (None, "same-origin", "none"):
        raise HTTPException(403, "The request came from another site.")


@app.get("/backups", response_class=HTMLResponse)
def backups_page(request: Request, _: None = Depends(_backup_download_gate)):
    settings = load_settings(read_db=False)
    folder = premigrate.backup_dir(settings.db_path)
    found = scheduled_backup.downloadable(folder)
    password = False
    with contextlib.suppress(sqlite3.Error), db.connect(settings.db_path) as conn:
        password = _password_in_backup(conn, environment())
        for b in found[:1]:
            b["early"] = scheduled_backup.holds(conn, folder, b["name"]) == "none"
    secure = auth.served_over_https(request, settings)
    response = templates.TemplateResponse(request, "backups.html", {
        "backups": [{**b, "when": local_time(b["mtime"]),
                     "kind_text": BACKUP_KINDS[b["kind"]]} for b in found],
        "password": password, "secure": secure, "key_file": key_file(environment())})
    response.headers["Cache-Control"] = "no-store"
    return response


def _backup_now_gate(request: Request) -> None:
    """The download's rule, and a form of this site: the file holds secrets,
    and each one takes room on the disk."""
    if not sources.signed_in(environment()):
        raise HTTPException(403, "Sign-in is off, so patchbay makes no backup from here. Run "
                                 "patchbay backup on the host instead.")
    if not auth.same_site(request):
        raise HTTPException(403, "The request doesn't say where it came from.")


@app.post("/backups/now")
def backups_now(_: None = Depends(_backup_now_gate), f: dict[str, str] = Depends(_form)):
    """**Back up now** (#698), then back to Ops or to setup's last screen. A
    plain `def`: other pages answer from other threads while it runs."""
    try:
        scheduled_backup.take_now(load_settings())
        how = "done"
    except scheduled_backup.Refused as e:
        how = e.why
    last = wizard.path("finish")
    return _see(f"{last if f.get('next') == last else '/ops'}?backup={how}#backups")


@app.get("/backups/download")
def backups_download(request: Request, name: str = "", _: None = Depends(_backup_download_gate),
                     __: None = Depends(_backup_same_site)):
    """Send one backup from the backup folder, by its name alone. Only the
    names `scheduled_backup.kind_of` accepts, as regular files in the folder."""
    path = scheduled_backup.path_for(
        premigrate.backup_dir(load_settings(read_db=False).db_path), name)
    if path is None:
        raise HTTPException(404, "That isn't a backup patchbay offers.")
    return FileResponse(path, media_type="application/octet-stream", filename=name,
                        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


def _stack_view() -> dict | None:
    """What Ops shows about the stack file. A file that mounts `link` but not
    `link-config-backup` is older than the config backup engine's own link
    file (#408): patchbay can't poll Oxidized from it, so Ops says so (#411)."""
    view = stack.view(environment())
    if view is not None:
        # the image has both folders of its own, so only a mount counts
        view["no_backup_link"] = (os.path.ismount(managed.LINK_DIR)
                                  and not os.path.ismount(managed.CONFIG_BACKUP_DIR))
    return view


@app.get("/ops/stack-health", response_class=HTMLResponse)
@waits_for_source
def ops_stack_health(request: Request):
    """The Stack health panel (#352), as a fragment that Ops loads after the
    page: each engine's API answers in its own time. Empty without managed
    engines."""
    settings = load_settings()
    lines = waiting = backups = added = expect = None
    try:
        with contextlib.closing(_conn()) as conn:
            lines = stack_health.poll_lines(conn)
            added = managed_devices.last_added(conn)
            waiting = config_backup.waiting(conn, environment(), settings)
            backups = backup_state.read(conn, environment(), settings)
            expect = stack_health.expected(conn, environment(), settings)
    except sqlite3.Error:
        pass
    found = stack_health.rows(settings, lines, waiting=waiting, backups=backups, added=added,
                              expect=expect)
    response = templates.TemplateResponse(request, "_stack_health.html", {
        "rows": found, "bundle_allowed": sources.signed_in(environment()),
        # the monitoring engine's card holds its credentials (#587)
        "rotation": rotation.view(settings.auth_mode in ("password", "oidc")),
        "engine_db": rotation.db_refused(),
        "rotated": request.query_params.get("rotated", "") in ROTATION_NOTES})
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/ops/support-bundle")
@waits_for_source
def ops_support_bundle(request: Request, _: None = Depends(_backup_download_gate),
                       __: None = Depends(_backup_same_site)):
    """The support bundle (#352), for a signed-in session only: versions, the
    stack revision, health, recent errors, and the settings as the export on
    Settings shows them. No credential, token, or config text."""
    settings = load_settings()
    env = environment()
    try:
        with contextlib.closing(_conn()) as conn:
            db.init(conn)
            doc, _notes = settings_store.effective(settings_store.read(conn), env)
            lines = stack_health.poll_lines(conn)
            waiting = config_backup.waiting(conn, env, settings)
            backups = backup_state.read(conn, env, settings)
            added = managed_devices.last_added(conn)
            expect = stack_health.expected(conn, env, settings)
    except sqlite3.Error:
        raise HTTPException(503, db.BUSY_TEXT)
    # the engines answer after the database is closed
    # scrubbed before to_toml, which quotes what it writes, and again as a whole
    report = stack_health.bundle(settings, lines, env, settings_store.to_toml(
        stack_health.scrub(doc, settings)), waiting=waiting, backups=backups, added=added,
        expect=expect)
    name = time.strftime("patchbay-support-%Y%m%d-%H%M%S.json", time.gmtime())
    return Response(json.dumps(report, indent=2, ensure_ascii=False) + "\n",
                    media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{name}"',
                             "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


PIN_MODE_TEXT = {
    pins.ONCE: "each device without an override gets one, once; patchbay never changes a "
               "pin by itself after that",
    pins.FOLLOW: "a pin patchbay set follows its DNS address when that changes",
    pins.OFF: "patchbay never writes to LibreNMS",
}


def _pins_view(conn: sqlite3.Connection, settings) -> dict | None:
    """The LibreNMS pins panel on /ops (#309): the mode, the last run, a
    refusal, and every device the last pin step saw. None without LibreNMS
    and without a saved list."""
    mode = settings.librenms_pin_ips
    librenms = bool(settings.librenms_url and settings.librenms_token)
    state = db.pin_state(conn)
    if not librenms and state is None:
        return None
    now = db.now()

    def ago(at) -> str | None:
        return human_age(max(0, (now - at) / 60)) if isinstance(at, (int, float)) else None

    on = mode in pins.WRITING
    # Don't pin as the database has it now: a poll that was running when it
    # changed saved its list from before
    marked = {i for i, o in pins.owned(conn).items() if o.dont_pin}
    devices = []
    for d in (state or {}).get("devices", []) if on else []:
        if (d.get("device_id") in marked) != bool(d.get("dont_pin")):
            d = {**d, "dont_pin": d.get("device_id") in marked}
            if d["dont_pin"]:
                d["status"], d["note"] = pins.DONT_PIN, ""
        problems = {p["problem"] for p in pins.to_fix(d)}
        devices.append({**d, "sync": pins.can_sync(d, replace_operator=True),
                        "fix": bool(problems),
                        "status_fix": d.get("status") in problems
                        or d.get("status") == pins.REFUSED,
                        "ipam_differs": pins.DNS_IPAM in problems})
    ref = pins.refusal(conn) if on else None
    refused = None
    if ref is not None:
        left = ref["at"] + pins.RETRY_S - now
        refused = {"ago": ago(ref["at"]), "status": ref.get("status"),
                   "retry": human_age(left / 60) if left > 0 else None}
    return {"mode": mode, "mode_text": PIN_MODE_TEXT.get(mode, ""), "on": on,
            "librenms": librenms, "can_sync": librenms and on,
            "age": ago((state or {}).get("at")) if on else None,
            "ipam": bool((state or {}).get("ipam")), "devices": devices,
            "pending": sum(pins.can_sync(d) for d in devices),
            "fix": sum(d["fix"] for d in devices), "refused": refused}


ROTATION_NOTES = {
    rotation.TOKEN: "Asked the monitoring engine for a new API token.",
    rotation.DB_PASSWORD: "Asked the monitoring engine for a new database password. "
                          "It applies at the engine's next start.",
}


@app.post("/ops/rotate")
async def ops_rotate(request: Request):
    """Ask the managed monitoring engine to rotate its API token or its
    database password (#353, ADR-0007). Takes a signed-in session and a form
    post from this site: with sign-in off, nobody is known, and
    PATCHBAY_OPEN_SOURCE_EDITING doesn't open it. The response says nothing
    secret: no file holds one."""
    from starlette.concurrency import run_in_threadpool

    settings = await run_in_threadpool(load_settings, read_db=False)
    who = getattr(request.state, "auth", None)
    if settings.auth_mode not in ("password", "oidc") or not who or who == "-":
        raise HTTPException(403, "Sign-in is off, so patchbay can't rotate the engine's "
                                 "credentials from here.")
    if not auth.same_site(request):
        raise HTTPException(403, "The request doesn't say where it came from.")
    kind = (await _form(request)).get("kind", "")
    if kind not in rotation.KINDS:
        raise HTTPException(400, "That isn't a credential patchbay can rotate.")

    def store() -> None:
        with db.connect(settings.db_path) as conn:
            conn.execute("PRAGMA busy_timeout = 30000")
            rotation.ask(conn, kind, _author(request, settings))
    try:
        await run_in_threadpool(store)
    except rotation.Unavailable:
        raise HTTPException(409, "This install has no monitoring engine that the stack "
                                 "file runs, so there is nothing to rotate.")
    except OSError as e:
        raise HTTPException(503, f"patchbay couldn't write the request: "
                                 f"{e.strerror or type(e).__name__}. Nothing changed.")
    except sqlite3.Error:
        raise HTTPException(503, db.BUSY_TEXT)
    return Response(status_code=303, headers={
        "Location": f"/ops?rotated={kind}#engine-credentials", "Cache-Control": "no-store"})


@app.post("/ops/snapshot")
def ops_snapshot():
    """Generate a break-glass snapshot on demand (phase 5)."""
    from .snapshot import write_snapshot

    settings = load_settings()
    if not _ops_lock.acquire(blocking=False):
        raise HTTPException(409, "an ops action is already running — wait for it")
    from .snapshot import DeliveryError

    try:
        t0 = db.now()
        delivered = None
        try:
            path = write_snapshot(settings)
        except DeliveryError as e:
            _record_snapshot_failure(settings, e, kind="undelivered")
            delivered = f"[warn] written locally, delivery failed: {e}"
            path = e.path    # write_snapshot sets it: the local file is safe
        lines = [f"[ok]   snapshot: {path} "
                 f"({path.stat().st_size / 1e6:.1f} MB in {db.now() - t0:.0f}s)"]
        if delivered:
            lines.append(delivered)
        elif settings.snapshot_deliver_dir:
            lines.append(f"[ok]   delivered to {settings.snapshot_deliver_dir}")
        lines.append("[ok]   patchbay-latest.html updated — download from the link below")
        return {"lines": lines}
    except Exception as e:
        _record_snapshot_failure(settings, e)
        raise HTTPException(500, f"snapshot failed: {e}")
    finally:
        _ops_lock.release()


def _record_snapshot_failure(settings, error, *, kind: str = "failed") -> None:
    """Leave the failure where the snapshot-failed rule reads it. Best
    effort: the operator already sees this error in the response, and a
    locked database must not replace it with a different one."""
    try:
        with db.connect(settings.db_path) as conn:
            db.init(conn)
            db.record_snapshot_failure(conn, error, kind=kind, trigger="manual")
    except sqlite3.Error:
        pass


@app.get("/ops/snapshot/latest")
def ops_snapshot_latest():
    settings = load_settings()
    p = Path(settings.snapshot_dir) / "patchbay-latest.html"
    if not p.exists():
        raise HTTPException(404, "no snapshot generated yet")
    return Response(p.read_bytes(), media_type="text/html", headers={
        "Content-Disposition": 'attachment; filename="patchbay-snapshot.html"'})


PAGE_SIZE = 25


def _paginate(items: list, raw: str | None, size: int = PAGE_SIZE) -> dict:
    """Slice an already-sorted list into one page. A missing, non-numeric or
    out-of-range page clamps to a valid one rather than erroring."""
    pages = max(1, -(-len(items) // size))
    try:
        page = int(raw) if raw is not None else 1
    except ValueError:
        page = 1
    page = min(max(page, 1), pages)
    return {"items": items[(page - 1) * size: page * size], "page": page,
            "pages": pages, "total": len(items),
            # newest first, so "newer" is the lower page number
            "newer": page - 1 if page > 1 else None,
            "older": page + 1 if page < pages else None}


@app.get("/snapshots", response_class=HTMLResponse)
def snapshots(request: Request):
    """Kept break-glass snapshots: what is on disk, and where they go. The
    live UI's action button posts to /ops/snapshot (unchanged); this page
    just lists and serves what that leaves behind."""
    from . import demo
    from .retention import alert_stamp_of, classify, stamp_of
    from .snapshot import snapshot_files, snapshot_size

    settings = load_settings()
    spec = settings.snapshot_keep
    d = Path(settings.snapshot_dir)
    found = []
    # every year folder (#222), plus any file an upgrade hasn't moved yet
    files = snapshot_files(d)
    # the same selection pruning runs, so the tier shown is the reason a
    # file survives; on an unparsed spec nothing is pruned, so no tier is
    # claimed either
    kept, _ = classify(files, spec) if spec else ({}, [])
    for name, p in files.items():
        ts = stamp_of(name)  # None for alert copies
        if ts is None or (size := snapshot_size(d, p)) is None:
            continue
        found.append({
            "name": name,
            "when": local_time(ts.timestamp()),
            "ts": ts,
            "tiers": kept.get(name, ()),
            "size_mb": round(size / 1e6, 1),
            "href": f"/snapshots/{name}",
        })
    found.sort(key=lambda s: s["ts"], reverse=True)
    conn = _conn()
    try:
        db.init(conn)
        is_demo = db.get_state(conn, demo.MARKER) == "1"
        header = _header(conn, settings)
        # alert snapshots (#66) beside the tiers, not inside them: their own
        # list, each with the alerts that took it, from the sidecar record
        from .snapshot import alert_log

        log = alert_log(conn)
    finally:
        conn.close()
    alert_found = []
    for name, p in files.items():
        ts = alert_stamp_of(name)
        if ts is None or (size := snapshot_size(d, p)) is None:
            continue
        # the sidecar is keyed by file name, which the year folder leaves alone
        entry = log.get(name) or {}
        alert_found.append({
            "name": name, "when": local_time(ts.timestamp()), "ts": ts,
            "alerts": entry.get("alerts") or [], "more": entry.get("more") or 0,
            "size_mb": round(size / 1e6, 1),
            "href": f"/snapshots/{name}",
        })
    alert_found.sort(key=lambda s: s["ts"], reverse=True)
    pager = _paginate(found, request.query_params.get("page"))
    return templates.TemplateResponse(request, "snapshots.html", {
        "snapshots": pager["items"], "pager": pager, "pager_base": "/snapshots?",
        "latest": {"exists": (d / "patchbay-latest.html").exists(),
                   "href": "/snapshots/patchbay-latest.html"},
        "settings_view": {"dir": settings.snapshot_dir,
                           "deliver_dir": settings.snapshot_deliver_dir,
                           "at": settings.snapshot_at, "keep": spec,
                           "keep_warnings": [
                               w for w in settings.parse_warnings
                               if w.startswith("PATCHBAY_SNAPSHOT_KEEP:") or w == UNREADABLE]},
        "alert_snapshots": alert_found, "alert_cfg": _alert_snapshot_view(settings),
        "is_demo": is_demo,
        **header,
    })


_SNAPSHOT_FILE = re.compile(r"patchbay-(?:\d{8}-\d{6}(?:-alert)?|latest)\.html")


@app.get("/snapshots/{name}")
def snapshot_file(name: str):
    """Serve one kept snapshot as a download. The filename allowlist admits
    no separators, so a %2F-smuggled '../' or year folder cannot match it:
    the year folder comes from the name (#222). read_snapshot() refuses a
    path whose symlinks lead out of its folder, defense in depth against
    the same class of mistake."""
    from .snapshot import read_snapshot

    settings = load_settings()
    body = (read_snapshot(Path(settings.snapshot_dir), name)
            if _SNAPSHOT_FILE.fullmatch(name) else None)
    if body is None:
        raise HTTPException(404, "no such snapshot")
    return Response(body, media_type="text/html", headers={
        "Content-Disposition": f'attachment; filename="{name}"'})


@app.post("/snapshots/{name}/delete")
def snapshot_delete(name: str):
    """Targeted removal of one kept snapshot — the file here and its
    delivered twin, each in its year folder, plus any copy an upgrade left
    at the top level, and a year folder this empties. Same filename
    allowlist as serving; deleting patchbay-latest.html is allowed (the
    next snapshot recreates it)."""
    from fastapi.responses import RedirectResponse

    from .snapshot import remove_snapshot

    settings = load_settings()
    if not _SNAPSHOT_FILE.fullmatch(name):
        raise HTTPException(404, "no such snapshot")
    remove_snapshot(Path(settings.snapshot_dir), name)
    if settings.snapshot_deliver_dir:
        # best effort: an unreachable share must not fail the local delete
        try:
            remove_snapshot(Path(settings.snapshot_deliver_dir), name)
        except OSError:
            pass
    return RedirectResponse("/snapshots", status_code=303)


async def _body_text(request: Request) -> str:
    return (await request.body()).decode("utf-8", "replace")


@app.post("/configs/{node}/delete")
def config_revision_delete(node: str, body: str = Depends(_body_text)):
    """Targeted removal of stored config history: one revision
    (form field v=oid) or every revision for the device (v=all). Only
    patchbay-held history — Oxidized's lives in its own git."""
    from fastapi.responses import RedirectResponse
    from urllib.parse import parse_qs

    # parsed by hand: starlette's form() wants python-multipart even for a
    # plain urlencoded body, and this one field isn't worth a dependency
    want = (parse_qs(body).get("v") or [""])[0]
    conn = _conn()
    try:
        db.init(conn)
        if node not in _db_config_devices(conn):
            raise HTTPException(404, "no stored history for this device")
        if want == "all":
            conn.execute("DELETE FROM config_revisions WHERE device = ?", (node,))
        elif want.isdigit():
            conn.execute("DELETE FROM config_revisions WHERE device = ? AND id = ?",
                         (node, int(want)))
        else:
            raise HTTPException(400, "v must be a revision id or 'all'")
        remaining = conn.execute(
            "SELECT COUNT(*) FROM config_revisions WHERE device = ?",
            (node,)).fetchone()[0]
        conn.commit()
    finally:
        conn.close()
    from urllib.parse import quote
    dest = f"/configs/{quote(node, safe='')}" if remaining else "/configs"
    return RedirectResponse(dest, status_code=303)


def _change_settings(request: Request, edit, settles=(),
                     change=settings_store.change) -> list[settings_store.Change]:
    """settings_store.change for a request, recorded under who signed in.
    Nothing is ever written over settings that couldn't be read."""
    with _saving_settings() as (conn, env):
        return change(conn, env, _author(request, load_settings(read_db=False)), edit, settles)


@contextlib.contextmanager
def _saving_settings():
    """The database and the environment to change settings with, and the
    answers to what can go wrong."""
    env = environment()
    conn = _conn()
    try:
        db.init(conn)
        yield conn, env
    except settings_store.SourcesLocked as e:
        raise HTTPException(403, f"Nothing was saved. {e}")
    except KeyProblem as e:
        raise HTTPException(409, f"Nothing was saved, because patchbay can't encrypt credentials "
                                 f"yet. {e}")
    except settings_store.BadSettings as e:
        raise HTTPException(409, f"Fix {settings_store.settings_file(env)} first. "
                                 + ". ".join(e.errors))
    except (sqlite3.Error, settings_store.DeclarationReadError) as e:
        if isinstance(e, sqlite3.OperationalError) and _is_busy(e):
            raise       # 503: try again
        raise HTTPException(409, "couldn't read the settings from the database, "
                                 "so saving is off until it is readable")
    finally:
        conn.close()


async def _settings_body(request: Request) -> dict:
    """What the Settings page posts: a JSON object."""
    try:
        body = await request.json()
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        raise HTTPException(400, "Nothing was saved: the request isn't one this page sends.")
    return body


def _edited_setting(body: dict, kinds: dict) -> str:
    name = body.get("setting")
    if not isinstance(name, str) or name not in kinds:
        raise HTTPException(400, "Nothing was saved: that isn't a setting you can change here.")
    return name


def _edit_settings(request: Request, edit, settles=(),
                   change=settings_store.change) -> list[settings_store.Change]:
    """_change_settings for one of settings_view's edits: a refusal becomes
    an answer the page shows beside the field, and nothing is written."""
    try:
        return _change_settings(request, edit, settles, change)
    except settings_view.Refused as e:
        raise HTTPException(409 if e.stale else 400, e.detail)


# The Settings page's edits. An entry is named by its id on the page, which
# holds its content: one that changed since is refused, never overwritten.

@app.post("/settings/entry")
def settings_entry(request: Request, body: dict = Depends(_settings_body)):
    """Add an entry, or with an `id`, change it."""
    name, saved = _edited_setting(body, settings_view.TABLES), []

    def holder(switch: str) -> str | None:
        with contextlib.closing(_conn()) as conn:
            return settings_view.name_holder(conn, switch)

    def edit(doc: dict) -> dict:
        doc, rid = settings_view.save_row(doc, name, str(body.get("id") or "") or None,
                                          body.get("inputs"), holder)
        saved.append(rid)
        return doc

    _edit_settings(request, edit)
    return {"ok": True, "id": saved[0]}


@app.post("/settings/entry/delete")
def settings_entry_delete(request: Request, body: dict = Depends(_settings_body)):
    name = _edited_setting(body, settings_view.TABLES)
    _edit_settings(request, lambda doc: settings_view.delete_row(
        doc, name, str(body.get("id"))))
    return {"ok": True}


@app.post("/settings/entry/swap")
def settings_entry_swap(request: Request, body: dict = Depends(_settings_body)):
    """Move an entry past its neighbor, where the order means something."""
    name = _edited_setting(body, {n: t for n, t in settings_view.TABLES.items()
                                  if settings_store.SETTINGS[n].ordered})
    _edit_settings(request, lambda doc: settings_view.swap_rows(
        doc, name, str(body.get("first")), str(body.get("second"))))
    return {"ok": True}


@app.post("/settings/value")
def settings_value(request: Request, body: dict = Depends(_settings_body)):
    """Change a setting with one value. Without `inputs`, use the default."""
    name = _edited_setting(body, settings_view.SINGLES)
    _edit_settings(request, lambda doc: settings_view.save_value(
        doc, name, str(body.get("id")), body.get("inputs")))
    return {"ok": True}


# Config backup logins (#356). Device credentials take a signed-in session,
# and PATCHBAY_OPEN_SOURCE_EDITING doesn't open them (ADR-0007). Plain form
# posts, like /ops/rotate: the answer to a save is the page again.

LOGIN_SETTINGS = ("logins", "device_logins")
LOGINS_TAKE_SIGN_IN = ("Config backup logins take sign-in, so they can't be changed while "
                       "sign-in is off.")


def _signed_in(request: Request, settings) -> bool:
    who = getattr(request.state, "auth", None)
    return settings.auth_mode in ("password", "oidc") and bool(who) and who != "-"


FORM_MAX = 1_000_000


async def _bounded_body(request: Request, limit: int = FORM_MAX) -> bytes:
    """The request body, refused as too large before it is all read: by its
    Content-Length, and while streaming for a body that doesn't say."""
    too_large = HTTPException(413, "Nothing was saved: the form is too large.")
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise too_large
    body = bytearray()
    try:
        async for chunk in request.stream():
            body += chunk
            if len(body) > limit:
                raise too_large
    except ClientDisconnect:        # a lookup that the page canceled, or a closed tab: no error
        raise HTTPException(400, "Nothing was saved: the request was cut off.") from None
    return bytes(body)


async def _login_editor(request: Request) -> dict[str, list[str]]:
    """The posted form, each field's values unstripped (a space can be part
    of a password), once the request is from a signed-in session on this
    site."""
    from urllib.parse import parse_qs

    from starlette.concurrency import run_in_threadpool

    settings = await run_in_threadpool(load_settings, read_db=False)
    if not _signed_in(request, settings):
        raise HTTPException(403, LOGINS_TAKE_SIGN_IN)
    if not auth.same_site(request):
        raise HTTPException(403, "The request doesn't say where it came from.")
    body = await _bounded_body(request)
    return parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)


def _login_refused(request: Request, status: int, message: str, form=None,
                   back: str | None = None, heading: str = "Login not saved",
                   errors: Mapping[str, str] | None = None) -> Response:
    """A refused change to the logins, answered as a page that says why.
    With `form`, the page holds the login form again as it was typed, without
    its passwords. The message is patchbay's own words, never a password: no
    refusal quotes one."""
    from . import login_view

    if step := _in_setup(back):
        return _wizard_page(request, step, status, part="login", error=message, login_typed=form,
                            login_errors=errors)
    shown = retry = None
    if form is not None:
        conn = _conn()
        try:
            db.init(conn)
            stored = settings_store.read(conn)
            doc, _ = settings_store.effective(stored, environment())
            shown = login_view.page(conn, stored, doc, environment(), load_settings(), False)
            login_view.suggest(shown, managed_devices.systems(conn))
            retry = login_view.retry(form, shown, errors, message)
        except Exception:
            shown = retry = None        # the message alone, with the way back
        finally:
            conn.close()
    response = templates.TemplateResponse(
        request, "login_refused.html",
        {"heading": heading, "error": message, "back": back, "logins": shown, "retry": retry,
         "form": form is not None},
        status_code=status)
    response.headers["Cache-Control"] = "no-store"
    return response


def _login_change(request: Request, edit, back: str | None = None, form=None,
                  heading: str = "Login not saved") -> Response:
    """Save a change to the logins, then write the engine's files at once,
    so the engine needn't wait for the next poll. `back`: the setup wizard's
    screen that posted it (#358). A refusal answers with the page again, and
    with `form`, the form as typed (#554), which also has the yes for each
    internet address (`_confirmed_public`)."""
    from . import config_backup

    settings = load_settings(read_db=False)
    try:
        with _saving_settings() as (conn, env):
            settings_store.change_logins(conn, env, _author(request, settings), _confirmed_public(
                edit, (form or {}).get("confirm_public", ())))
            # the poll writes them too, and says why it can't. The change is
            # saved by now, so nothing here may turn the answer into an error
            try:
                config_backup.write(conn, env, load_settings())
            except Exception as e:
                import logging
                logging.getLogger(__name__).warning("config backup engine: %s",
                                                    type(e).__name__)
    except settings_view.Refused as e:
        return _login_refused(request, 409 if e.stale else 400, str(e),
                              None if e.stale else form, back, heading, e.detail["errors"])
    except HTTPException as e:
        if e.status_code == 503 or not isinstance(e.detail, str):
            raise
        return _login_refused(request, e.status_code, e.detail, form, back, heading)
    where = f"{back}?saved=login#logins" if back else "/settings/logins?logins=saved"
    return Response(status_code=303, headers={"Location": where,
                                              "Cache-Control": "no-store"})


def _confirmed_public(edit, confirmed: Iterable[str]):
    """`edit` of the logins, refused when it would send a password to a device
    at an internet address that none went to before, unless that address is in
    `confirmed`, the form's `confirm_public` (#673). Every save here that can
    enter a login's password or give a device a login goes through this:
    _login_change, _device_login_change, and devices_add."""
    from . import login_view

    def checked(doc, saved):
        new, entered = edit(doc, saved)
        login_view.confirm_public(doc, saved, new, entered, set(confirmed), Vault(environment()))
        return new, entered
    return checked


@app.post("/settings/logins")
def settings_logins(request: Request, form: dict = Depends(_login_editor)):
    """Add a config backup login, or with `old` and `rid`, change it."""
    from . import login_view

    return _login_change(request, lambda doc, saved: login_view.save(
        doc, saved, form, Vault(environment())), _back(form.get("next", [""])[0]), form)


@app.post("/settings/logins/delete")
def settings_logins_delete(request: Request, form: dict = Depends(_login_editor)):
    from . import login_view

    name, rid = (form.get(k, [""])[0] for k in ("name", "rid"))
    return _login_change(request, lambda doc, saved: login_view.remove(doc, saved, name, rid),
                         heading="Login not deleted")


@app.post("/settings/logins/switch")
def settings_logins_switch(request: Request, form: dict = Depends(_login_editor)):
    """Switch a hand-written config backup engine to patchbay's files
    (#470), once the devices and their logins are on Settings. The review
    changes nothing; posted with `confirmed` and the review's id, it asks
    config_backup to keep a copy of each hand-written file beside it and
    write patchbay's in its place. Neither step reads what the hand-written
    files say."""
    from . import config_backup

    def answer(status: int = 200, **view) -> Response:
        response = templates.TemplateResponse(request, "switch.html", view, status_code=status)
        response.headers["Cache-Control"] = "no-store"
        return response

    env, settings = environment(), load_settings()
    conn = _conn()
    try:
        db.init(conn)
        now = config_backup.status(conn, env, settings)
    except (sqlite3.Error, settings_store.DeclarationReadError):
        raise HTTPException(409, "patchbay can't read its settings. Try again.")
    finally:
        conn.close()
    if now.state != "hand-written":
        return answer(409, error="Nothing changed. " + {
            "off": "This install has no config backup engine that the stack file runs.",
            "unreachable": now.why or "patchbay can't reach the engine's folder.",
        }.get(now.state, "The config backup engine's files are patchbay's already."))
    if not now.listed:
        return answer(409, error=(
            "Nothing changed. patchbay's list would have no device, and the engine would "
            "back up nothing. Add the devices and their logins on Settings first."), engine=now)
    confirmed = (form.get("confirmed") or [""])[0] == "yes"
    if confirmed and (form.get("plan") or [""])[0] != now.switch_id():
        return answer(409, engine=now, error=(
            "The engine's files or patchbay's devices changed since you opened the review. "
            "Nothing changed. Review it again."))
    if not confirmed:
        return answer(engine=now, engine_repo=config_backup.ENGINE_REPO)
    # the request stays until a write has kept the files: a write that fails
    # here leaves it for the next one, the poll's included
    try:
        conn = _conn()
        try:
            config_backup.ask_keep(conn)
            written = config_backup.write(conn, env, load_settings())
        finally:
            conn.close()
    except Exception as e:
        logging.getLogger(__name__).warning("config backup engine: %s", type(e).__name__)
        written = config_backup.Status("unreachable", "patchbay couldn't write the engine's "
                                                      "files yet. Each poll tries again.")
    return answer(done=True, written=written)


@app.post("/settings/logins/host-key/forget")
def settings_host_key_forget(request: Request, form: dict = Depends(_login_editor)):
    """Ask the config backup engine to forget the SSH host key that it
    recorded for one device (#425), as after the device was replaced. The
    engine records the key that the device presents next, or, with the
    fingerprint that the page showed with the device's warning, only a key
    with that fingerprint (#460). patchbay itself sends nothing to the
    device."""
    from . import host_keys

    name = (form.get("device") or [""])[0]
    fingerprint = (form.get("fingerprint") or [""])[0]
    settings = load_settings(read_db=False)
    try:
        with _saving_settings() as (conn, env):
            host_keys.forget(conn, load_settings(), name, _author(request, settings),
                             fingerprint)
    except host_keys.Unavailable as e:
        return _login_refused(request, 409, f"The key wasn't forgotten: {e}",
                              heading="Key not forgotten")
    except OSError as e:
        return _login_refused(request, 503, "The key wasn't forgotten: patchbay couldn't write "
                                            f"the request ({e.strerror or type(e).__name__}).",
                              heading="Key not forgotten")
    except HTTPException as e:
        if not isinstance(e.detail, str):
            raise
        return _login_refused(request, e.status_code, e.detail, heading="Key not forgotten")
    said = "expecting" if fingerprint else "forgotten"
    return Response(status_code=303, headers={"Location": f"/settings/logins?hostkey={said}#hostkeys",
                                              "Cache-Control": "no-store"})


# The data sources. Every route here asks _source_editor first: hiding the
# buttons is no protection (ADR-0005 rule 4).

def _source_editor() -> None:
    """Refuse a request that would edit a source, or connect to one with what
    someone typed, unless they signed in or the operator opted out."""
    if not sources.editable(environment()):
        raise HTTPException(403, "Data sources are read-only while sign-in is off.")


def _source_body(_: None = Depends(_source_editor),
                 body: dict = Depends(_settings_body)) -> tuple:
    name = body.get("source")
    if not isinstance(name, str) or not source_view.known(name):
        raise HTTPException(400, "Nothing was saved: that isn't a data source.")
    return name, str(body.get("id") or ""), body.get("inputs")


@contextlib.contextmanager
def _rule_5(name: str):
    """Answer rule 5's refusal beside the inputs to fill in again."""
    try:
        yield
    except settings_store.NeedsCredential:
        raise HTTPException(400, source_view.needs_again(name).detail) from None


@app.post("/settings/source")
def settings_source(request: Request, sent: tuple = Depends(_source_body)):
    """Add a source, or with an `id`, change it. An empty credential input
    keeps the saved one, where rule 5 allows that."""
    _save_source(request, *sent)
    return {"ok": True}


def _save_source(request: Request, name: str, rid: str, typed: Any) -> None:
    held = [m.source for m in load_settings().managed if m.state == "polled" or m.starting]
    with _rule_5(name):
        _edit_settings(request, lambda doc, saved: source_view.save(
            doc, saved, name, rid, typed, Vault(environment()), held),
                       change=settings_store.change_sources)


@app.post("/settings/source/delete")
def settings_source_delete(request: Request, sent: tuple = Depends(_source_body)):
    name, rid, _ = sent
    _edit_settings(request, lambda doc, saved: source_view.remove(doc, saved, name, rid),
                   change=settings_store.change_sources)
    return {"ok": True}


@app.post("/settings/source/start")
def settings_source_start(request: Request, _: None = Depends(_source_editor),
                          body: dict = Depends(_settings_body)):
    """Move the sources to the database without the ones this service can't
    find or move: someone decided to, about the ones that the page named."""
    names = body.get("without")
    if not isinstance(names, list) or not names \
            or not all(isinstance(n, str) and n in sources.SOURCES for n in names):
        raise HTTPException(400, "Nothing was saved: the request isn't one this page sends.")
    with _saving_settings() as (conn, env):
        settings_store.start_without(conn, env, _author(request, load_settings(read_db=False)),
                                     names)
    return {"ok": True}


@app.post("/settings/source/test")
def settings_source_test(sent: tuple = Depends(_source_body)):
    """**Test connection**: one read with what is typed. Saves nothing."""
    ok, text = _test_source(*sent)
    return {"ok": True, "connected": ok, "message": text}


def _test_source(name: str, rid: str, typed: Any) -> tuple[bool, str]:
    if not source_view.testable(name):
        raise HTTPException(400, "Nothing was tested: this plugin doesn't offer a connection test.")
    settings, env = load_settings(), environment()
    if not settings.declarations_readable:
        raise HTTPException(409, "patchbay can't read its settings. Try again.")
    try:
        with _rule_5(name):
            stored = stored_settings(settings.db_path)
            fields = source_view.candidate(stored, env, name, rid, typed, settings)
        return source_check.run(name, dataclasses.replace(settings, **fields))
    except settings_view.Refused as e:
        # the page's words for a save don't fit a test
        raise HTTPException(409 if e.stale else 400, {
            **e.detail, "message": e.detail["message"].replace(
                settings_view.FIX, "Nothing was tested. Fix what's marked, and test again.")})
    except settings_store.SourcesLocked as e:
        raise HTTPException(403, str(e))
    except settings_store.DeclarationReadError:
        raise HTTPException(409, "patchbay can't read its settings. Try again.")
    except source_check.Busy:
        raise HTTPException(429, "Other tests are still running. Try again in a few seconds.")


async def _controller_form(request: Request, _: None = Depends(_wizard_session),
                           __: None = Depends(_source_editor)) -> dict[str, str]:
    """Setup's controller form, unstripped: a space can be part of a password."""
    from urllib.parse import parse_qs

    _wizard_post(request)
    body = await _bounded_body(request)
    return {k: v[-1] for k, v in parse_qs(body.decode("utf-8", "replace"),
                                          keep_blank_values=True).items()}


@app.post("/settings/source/controller")
def settings_source_controller(request: Request, f: dict[str, str] = Depends(_controller_form)):
    """Setup's controller screen (#687): **Test connection**, or save and read
    it at once, as a plain form post. The save is /settings/source's and the
    test is /settings/source/test's, with the same rules for the credential.
    After a save, the test comes first: its answer says what is wrong in
    words, and a controller that refuses the sign-in isn't asked twice."""
    name = source_view.SETUP_SOURCE
    if _in_setup(_back(f.get("next"))) != "controller":
        raise HTTPException(409, "Nothing was saved: setup is finished, or you changed what runs "
                                 "your network. Add the controller on Settings, under Data sources.")
    shown = {k: f[k] for k in ("address", "site", "verify", "ca_file",
                                *source_view.PARTS[name]) if k in f}

    shown["address"], login = sources.split_login(shown.get("address", "").strip())

    def again(status: int = 200, **view) -> Response:
        typed = {k: v for k, v in shown.items() if k != "password"}
        return _wizard_page(request, "controller", status, typed=typed,
                            retype=bool(f.get("password")) and not view.get("saved"), **view)

    if login is not None:       # never back in a page
        return again(400, error="Nothing was saved or sent.", errors={
            "address": "Enter the user name and the password in their own fields, not in the "
                       "address. patchbay took them out of it."})
    rid = f.get("rid", "")
    try:
        typed = source_view.with_the_rest(stored_settings(load_settings().db_path).doc, name, shown)
        if f.get("go") == "test":
            ok, text = _test_source(name, rid, typed)
            return again(tested=ok, said=text)
        _save_source(request, name, rid, typed)
    except settings_store.DeclarationReadError:
        return again(409, error="Nothing was saved: patchbay can't read its settings. Try again.")
    except HTTPException as e:
        detail = e.detail if isinstance(e.detail, dict) else {"message": str(e.detail)}
        return again(e.status_code, error=detail["message"], errors=detail.get("errors") or {})
    try:
        ok, text = source_check.run(name, load_settings())
    except source_check.Busy:
        ok, text = True, ""         # the poll finds out
    if not ok:
        _remember_unread(text)
        return again(saved=True, error=text)
    try:
        _run_poll()
    except HTTPException as e:
        if e.status_code not in (409, 503):
            raise           # another poll is running: the screen says that the next one reads it
    return _see(wizard.path("controller"))


def _remember_unread(why: str) -> None:
    """For a reload of setup's controller screen. This answer says it anyway."""
    with contextlib.suppress(sqlite3.Error, settings_store.DeclarationReadError):
        conn = _conn()
        try:
            wizard.couldnt_read(
                conn, source_view.controller_saved_as(settings_store.read(conn)), why)
        finally:
            conn.close()


# Devices and their SNMP credentials (#354, ADR-0007). Every route takes a
# signed-in session and a form post from this site, as rotation does:
# PATCHBAY_OPEN_SOURCE_EDITING opens none of them. And each writes only while
# the stack runs the monitoring engine (managed_devices.managed).

def _device_editor(request: Request) -> None:
    settings = load_settings(read_db=False)
    who = getattr(request.state, "auth", None)
    if settings.auth_mode not in ("password", "oidc") or not who or who == "-":
        raise HTTPException(403, "Sign-in is off, so devices and SNMP credentials can't be "
                                 "changed here.")
    if not auth.same_site(request):
        raise HTTPException(403, "The request doesn't say where it came from.")


def _device_settings():
    """Settings, when patchbay may write devices to the monitoring engine."""
    settings = load_settings()
    if not settings.declarations_readable:
        raise HTTPException(409, "patchbay can't read its settings. Try again.")
    if not managed_devices.managed(settings):
        raise HTTPException(409, "patchbay adds devices only to a monitoring engine that the "
                                 "stack file runs. Add them to your LibreNMS in its own UI.")
    return settings


def _back(raw: str | None) -> str | None:
    """Where a Settings form goes back to when the setup wizard showed it
    (#358): one of the wizard's screens, never another address."""
    return wizard.safe_return(raw)


def _device_page(request: Request, status: int = 200, part: str = "", **view) -> Response:
    """What a change to the devices came to. A form that setup shows gets its
    screen back, with the answer in the step `part` (#677)."""
    if part and (step := _in_setup(view.get("back"))):
        return _wizard_page(request, step, status, part=part, **{
            k: v for k, v in view.items() if k not in ("back", "next", "dv", "logins")})
    # reached from the setup wizard: its steps stay on the page (#673)
    if view.get("back"):
        state = _wizard_state() or wizard.State()
        view = {"step": view["back"].rpartition("/")[2],
                "order": wizard.steps(load_settings(), state.runs),
                "titles": wizard.TITLES, "seen": state.steps, "wizard_base": wizard.BASE, **view}
    response = templates.TemplateResponse(request, "device_action.html",
                                          {"heading": "Devices", "back": None, **view},
                                          status_code=status)
    response.headers["Cache-Control"] = "no-store"
    return response


def _device_change(request: Request, edit, entered=None) -> str | None:
    """settings_store.change_devices for a request. Returns why it was
    refused, or None."""
    try:
        with _saving_settings() as (conn, env):
            settings_store.change_devices(conn, env, _author(request, load_settings(read_db=False)),
                                          edit, entered)
    except settings_store.DevicesRefused as e:
        return str(e)
    return None


# the inputs of an SNMP credential that a level uses, beyond name, version, and note
SNMP_USES = {"v2c": (), "noAuthNoPriv": ("user", "level"),
             "authNoPriv": ("user", "level", "auth_protocol"),
             "authPriv": ("user", "level", "auth_protocol", "privacy_protocol")}


# what an add form keeps while you add a credential for it (#695): the device, and the
# credential that it had, `again`. No secret
AGAIN = ("again", "host", "name", "address", "note", "login", "model", "login_name", "login_user", "snmp")


def _add_again(device: Mapping[str, str]) -> dict[str, str]:
    """The form that adds a device again, from what it was. Adding it is another
    request, through every check of an add."""
    return device_form.settle({**device, "host": device.get("host") or device["address"]}).form


@app.post("/settings/devices/credential")
def devices_credential_add(request: Request, _: None = Depends(_device_editor),
                           f: dict[str, str] = Depends(_rule_form)):
    """Add a named SNMP credential. Its secret is encrypted, and never shown
    again. A credential is added and removed, never changed."""
    _device_settings()
    back = _back(f.get("next"))
    typed = {k: v.strip() for k, v in f.items()
             if k in ("name", "version", "user", "level", "auth_protocol", "privacy_protocol",
                      "note")}

    # the add form that was beside this one, for a device to add again (#695)
    device = {k: f.get(f"add_{k}", "").strip() for k in AGAIN} if f.get("add_again") else None
    fix = f.get("for", "").strip()      # a device whose credential this is to replace

    def refused(why: str, at: str = "", **view) -> Response:
        error = f"Nothing was saved. {why}"
        typed["for"] = fix
        if device:
            view |= _refill_device(_add_again(device), back)
        shown = {} if device or _in_setup(back) else _refill({}, ())      # setup's screen has it all
        if _in_setup(back) or shown or view.get("typed"):
            view["snmp_typed"] = {**typed, "at": at, "why": error}
        part = "switch" if device and back == wizard.path("neighbors") else "snmp"
        return _device_page(request, 400, part=part, heading="SNMP credential not added",
                            back=back, error=error, **shown, **view)

    uses = SNMP_USES.get("v2c" if typed.get("version") == "v2c" else typed.get("level", ""), ())
    entry = {k: v for k, v in typed.items()
             if k in ("name", "version", "note", *uses) and (v or k not in ("note",))}
    try:
        entry = settings_store.check_entry("snmp_credentials", entry)
    except ValueError as e:
        bad = isinstance(e, settings_store.BadField)
        return refused(f"The credential's {e}." if bad else f"The credential {e}.",
                       e.field if bad else "")
    secret = {p: f.get(p, "") for p in settings_store.snmp_parts(entry)}
    try:
        settings_store.check_snmp_secret(entry, secret)
    except settings_store.BadField as e:
        return refused(f"{SNMP_LABELS[e.field]} {e.why}.", e.field)

    def edit(doc: dict) -> dict:
        have = doc.get("snmp_credentials", [])
        if any(e["name"] == entry["name"] for e in have):
            raise settings_store.DevicesRefused(
                f"There is an SNMP credential called {entry['name']} already. Pick another name, or "
                "select Change secret to give that one a new secret.")
        return {**doc, "snmp_credentials": [*have, entry]}

    if why := _device_change(request, edit, {entry["name"]: secret}):
        return refused(why, snmp_same=entry["name"])
    if device:
        return _device_page(request, part="switch", heading="Add it again", back=back,
                            said=f"Saved the SNMP credential {entry['name']}.",
                            **_refill_device(_add_again({**device, "snmp": entry["name"]}), back))
    if fix and not back:        # back to what it is for, which says the next step
        return _see(settings_nav.url("devices"))
    return Response(status_code=303, headers={"Location": f"{back}?saved=snmp#devices" if back
                                              else settings_nav.url("snmp_credentials")})


@app.post("/settings/devices/credential/remove")
def devices_credential_remove(request: Request, _: None = Depends(_device_editor),
                              f: dict[str, str] = Depends(_form)):
    """Remove an SNMP credential that no device uses, with its secret."""
    _device_settings()
    name = f.get("name", "")

    def edit(doc: dict) -> dict:
        have = doc.get("snmp_credentials", [])
        if not any(e["name"] == name for e in have):
            raise settings_store.DevicesRefused("That SNMP credential is gone already.")
        users = [d["name"] for d in doc.get("devices", ()) if d.get("snmp") == name]
        if users:
            raise settings_store.DevicesRefused(
                f"Devices use it: {', '.join(users)}. Delete them first.")
        # read again under the write lock: a change asked for since counts
        if why := _snmp_waits(name):
            raise settings_store.DevicesRefused(why)
        return {**doc, "snmp_credentials": [e for e in have if e["name"] != name]}

    if why := _device_change(request, edit):
        return _device_page(request, 409, heading="SNMP credential not deleted",
                            error=f"Nothing was deleted. {why}")
    return Response(status_code=303, headers={"Location": settings_nav.url("snmp_credentials")})


# while the monitoring engine changes a credential's secret (#415)
SNMP_BUSY = ("The monitoring engine is changing the secret of the SNMP credential {name}. Wait "
             "until it ends, on Settings under SNMP credentials.")
SNMP_LABELS = managed_devices.PART_LABELS


def _snmp_busy() -> str | None:
    """The SNMP credential whose new secret the engine is changing, or None."""
    conn = _conn()
    try:
        return snmp_rotation.busy(conn)
    except sqlite3.Error:
        raise HTTPException(409, "patchbay can't read its settings. Try again.")
    finally:
        conn.close()


def _snmp_waits(name: str) -> str | None:
    """Why the SNMP credential `name` can't change or go now: the engine is
    changing its secret, or giving it to a device (#748). None when it can."""
    conn = _conn()
    try:
        p = snmp_rotation.pending(conn)
    except sqlite3.Error:
        raise HTTPException(409, "patchbay can't read its settings. Try again.")
    finally:
        conn.close()
    return snmp_rotation.wait_text(p) if p and p["credential"] == name else None


def _snmp_page(request: Request, status: int = 200, back: str | None = None, **view) -> Response:
    if step := _in_setup(back):
        return _wizard_page(request, step, status, part="snmp", **view)
    response = templates.TemplateResponse(request, "snmp_rotate.html",
                                          {"heading": "SNMP credentials", **view},
                                          status_code=status)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/settings/devices/credential/rotate")
def devices_credential_rotate(request: Request, _: None = Depends(_device_editor),
                              f: dict[str, str] = Depends(_rule_form)):
    """A new secret for an SNMP credential (#415). Without `step=save`, the
    answer is the form. For a credential that devices use, the monitoring
    engine checks each device with the new secret and changes it there
    first, through its own script (snmp_rotation.py): this waits for its
    answer, and patchbay saves the secret only once the engine says done. A
    credential that no device uses saves it at once. No answer shows the
    secret."""
    settings = _device_settings()
    name, back = f.get("name", ""), _back(f.get("next"))
    conn = _conn()
    try:
        db.init(conn)
        stored = settings_store.read(conn)
        doc, was = stored.doc, stored.snmp_secrets.get(name)
        waiting = snmp_rotation.pending(conn)
    except (sqlite3.Error, settings_store.DeclarationReadError):
        raise HTTPException(409, "patchbay can't read its settings. Try again.")
    finally:
        conn.close()
    entry = next((e for e in doc.get("snmp_credentials", ()) if e["name"] == name), None)
    if entry is None:
        return _snmp_page(request, 409, back=back, heading="Secret not changed",
                          error="That SNMP credential is gone.")
    parts = settings_store.snmp_parts(entry)
    if not parts:
        return _snmp_page(request, 409, back=back, heading="Secret not changed",
                          error=f"The SNMP credential {name} has no secret to change.")
    users = snmp_rotation.users(doc, name)
    if f.get("step") != "save":
        return _snmp_page(request, back=back, heading=f"New secret for {name}", users=users,
                          waiting=waiting, form={"name": name, "parts": parts,
                                                 "labels": SNMP_LABELS,
                                                 "keeps": was is not None and len(parts) > 1})
    given = {p: f.get(p, "") for p in parts}
    if not users:
        try:
            given = settings_store.fill_snmp_secret(Vault(environment()), stored, entry, given)
        except KeyProblem:
            return _snmp_page(request, 409, back=back, heading="Secret not changed",
                              error=f"Nothing was saved. {settings_store.ENTER_EACH}")
        if why := _unused_secret(request, name, given, was):
            return _snmp_page(request, 409, back=back, heading="Secret not changed",
                              error=f"Nothing was saved. {why}")
        return _snmp_page(request, back=back, heading="Secret changed",
                          said=f"Saved the new secret of {name}. No device uses it, so the "
                               "monitoring engine had nothing to change.")
    env = environment()
    conn = _conn()
    try:
        nonce = snmp_rotation.ask(conn, env, _author(request, load_settings(read_db=False)),
                                  name, given)
        ended = snmp_rotation.wait(conn, nonce)
    except snmp_rotation.Refused as e:
        return _snmp_page(request, 409, back=back, heading="Secret not changed", error=f"Nothing changed. {e}")
    except rotation.Unavailable:
        return _snmp_page(request, 409, back=back, heading="Secret not changed",
                          error="Nothing changed. patchbay can't reach the monitoring engine's "
                                "requests folder, or the engine hasn't written its link file.")
    except KeyProblem as e:
        return _snmp_page(request, 409, back=back, heading="Secret not changed",
                          error=f"Nothing changed, because patchbay can't encrypt the secret. {e}")
    except OSError as e:
        return _snmp_page(request, 503, back=back, heading="Secret not changed",
                          error=f"Nothing changed. patchbay couldn't write the request: "
                                f"{e.strerror or type(e).__name__}.")
    except sqlite3.Error:
        raise HTTPException(503, db.BUSY_TEXT)
    finally:
        conn.close()
    if ended is None:
        return _snmp_page(request, 202, back=back, heading="Secret change under way",
                          said=f"The monitoring engine is still checking the devices that use "
                               f"{name}. patchbay saves the new secret once the engine says it's "
                               "done, at the latest at the next poll. Settings shows how it ends.")
    if ended["state"] == "done":
        return _snmp_page(request, back=back, heading="Secret changed", reason=ended["reason"],
                          said=f"The monitoring engine changed the secret of {name} for the "
                               "devices that use it, and patchbay saved it.")
    if ended["state"] == "unsaved":
        return _snmp_page(request, 409, back=back, heading="Secret changed in the engine only",
                          reason=ended["reason"],
                          error=f"The monitoring engine changed the secret of {name}, and "
                                "patchbay didn't save it.")
    return _snmp_page(request, 409, back=back, heading="Secret not changed", reason=ended["reason"],
                      error=f"The monitoring engine kept the old secret of {name}, and so did "
                            "patchbay.")


def _secret_changed(name: str, was: tuple[str, str] | None) -> str | None:
    """Why a save stops when the secret of the SNMP credential `name` isn't the
    one that the request read, `was` (sealed, revision): another tab saved one.
    An edit calls it, under the write lock."""
    conn = _conn()
    try:
        now = settings_store.read(conn).snmp_secrets.get(name)
    finally:
        conn.close()
    return None if now == was else (
        f"The secret of the SNMP credential {name} changed meanwhile, in another tab for example.")


def _unused_secret(request: Request, name: str, given: dict[str, str],
                   was: tuple[str, str] | None) -> str | None:
    """Save the new secret of an SNMP credential that no device uses and whose
    secret is still `was`, both checked again under the write lock. Returns why
    it was refused, or None."""
    def edit(doc: dict) -> dict:
        if why := _secret_changed(name, was):
            raise settings_store.DevicesRefused(f"{why} Try again.")
        if why := _snmp_waits(name):
            raise settings_store.DevicesRefused(why)
        if not any(e["name"] == name for e in doc.get("snmp_credentials", ())):
            raise settings_store.DevicesRefused("That SNMP credential is gone.")
        if snmp_rotation.users(doc, name):
            raise settings_store.DevicesRefused("A device uses it now. Open Change secret again.")
        return doc
    return _device_change(request, edit, {name: given})


# the add form's boxes for a new secret of its SNMP credential, after the device
# didn't answer with the saved one (#683)
NEW_SECRET = {part: f"new_{part}" for part in SNMP_LABELS}
AS_TYPED = ("password", "enable", *NEW_SECRET.values())


def _device_fields(form: Mapping[str, list[str]]) -> dict[str, str]:
    """A device's form, each field stripped but its passwords and secrets
    (#552): a space can be part of one. `confirm_public` keeps every address that it
    has, with spaces between."""
    return {k: v[0] if k in AS_TYPED else
            " ".join(v) if k == "confirm_public" else v[0].strip() for k, v in form.items()}


async def _device_form(request: Request) -> dict[str, str]:
    from urllib.parse import parse_qs

    body = (await _bounded_body(request)).decode("utf-8", "replace")
    return _device_fields(parse_qs(body, keep_blank_values=True))


def _write_backup_files() -> None:
    """Write the config backup engine's files now, after a change to its
    devices, so the engine needn't wait for the next poll. The change is
    saved by then: nothing here may turn the answer into an error, and the
    poll writes them too, and says why it can't."""
    try:
        conn = _conn()
        try:
            config_backup.write(conn, environment(), load_settings())
        finally:
            conn.close()
    except Exception as e:
        logging.getLogger(__name__).warning("config backup engine: %s", type(e).__name__)


@contextlib.contextmanager
def _device_busy(name: str):
    """Keep the poll's restore step off the device while Settings changes it
    in the engine and on patchbay's list (devices.mark). An add puts what the
    engine found in the dict that this yields."""
    did: dict = {}

    def mark(done: bool) -> None:
        conn = _conn()
        try:
            if not done and (why := managed_devices.device_rename.waits(conn, [name])):
                raise HTTPException(409, why)
            managed_devices.mark(conn, name, done, did.get("found"))
        finally:
            conn.close()
    try:
        mark(False)
    except sqlite3.Error:
        raise HTTPException(409, "patchbay can't write to its database. Try again.")
    try:
        yield did
    finally:
        try:
            mark(True)
        except sqlite3.Error:
            logging.getLogger(__name__).warning(
                "devices: couldn't record that Settings changed %s", name)


def _refill(f: dict[str, str], fields: tuple[str, ...], **view) -> dict:
    """What a device's form needs to show again, with what was typed. Only
    `fields` go back to the browser: never a password. `retype` says that one
    was there, and that the form still asks for it."""
    from . import login_view

    try:
        conn = _conn()
        try:
            db.init(conn)
            stored = settings_store.read(conn)
            settings, env = load_settings(), environment()
            doc, _ = settings_store.effective(stored, env)
            dv = managed_devices.page(conn, stored, doc, settings, True, env)
            logins = login_view.page(conn, stored, doc, env, settings, False)
            login_view.suggest(logins, managed_devices.systems(conn))
        finally:
            conn.close()
    except Exception as e:  # the message alone, with the way back
        logging.getLogger(__name__).warning("device form not refilled: %s", type(e).__name__)
        return {}
    known = any(r["name"] == f.get("login") and r["state"] in ("saved", "partly")
                for r in logins["rows"])
    return {"typed": {k: f.get(k, "") for k in fields}, "dv": dv, "logins": logins,
            "retype": bool(f.get("password") or f.get("enable")) and not known, **view}


# a device's config backup login, on both of its forms: never a password
LOGIN_FIELDS = ("login", "model", "login_name", "login_user", "confirm_public")


def _refill_device(f: dict[str, str], back: str | None, at: str = "", why: str = "",
                   **view) -> dict:
    """The add form again. `neighbor` is the discovered neighbor that it adds
    (#683). It keeps the boxes for a new SNMP secret until the add works."""
    if f.get("new_secret"):
        view.setdefault("fix", _new_secret_boxes(f["new_secret"]))
        view["fix_again"] = any(f.get(k) for k in NEW_SECRET.values())
    shown = _refill(f, ("host", "name", "address", "snmp", "note", "pick", "neighbor",
                       "neighbor_name", "again",
                       *device_form.MARKERS, *LOGIN_FIELDS), next=back, **view)
    if shown:       # adding again a device that gave nothing (#695): the credential that it had
        shown["again"] = next((c for c in shown["dv"]["credentials"]
                               if c["name"] == f.get("again")), None)
    # an error goes beside its field (#683), if the form shows that one
    if shown and at and (at not in NEW_SECRET.values() or shown.get("fix")) and (
            at != "snmp" or len(shown["dv"]["usable"]) > 1):
        shown["typed"] |= {"at": at, "why": why}
    return shown


def _new_secret_boxes(name: str) -> dict | None:
    """What the add form needs to take a new secret for the SNMP credential
    `name` (#683), or None when it has none or a device uses it: then only
    Change secret changes it, which has the engine check each device first."""
    conn = _conn()
    try:
        doc = settings_store.read(conn).doc
    except (sqlite3.Error, settings_store.DeclarationReadError):
        return None
    finally:
        conn.close()
    entry = next((e for e in doc.get("snmp_credentials", ()) if e["name"] == name), None)
    if entry is None or snmp_rotation.users(doc, name):
        return None
    parts = settings_store.snmp_parts(entry)
    return {"name": name, "labels": [(NEW_SECRET[p], SNMP_LABELS[p]) for p in parts]} \
        if parts else None


def _saved_secret(name: str, env) -> tuple[tuple[str, str] | None, dict[str, str] | None]:
    """An SNMP credential's saved row (sealed, revision), and the secret in it."""
    conn = _conn()
    try:
        stored = settings_store.read(conn)
    finally:
        conn.close()
    return stored.snmp_secrets.get(name), settings_store.snmp_secret(Vault(env), stored, name)


def _login_field(errors: Mapping[str, str], device: str, f: Mapping[str, str]) -> str:
    """The box of a device's form that a refused login is about, or an empty one."""
    from . import login_view
    new = f.get("login") == login_view.NEW
    return next((box for part, box in (
        ("Name", "login_name" if new else ""), ("User name", "login_user" if new else ""),
        (device, "model"), ("Password", "password"), ("Enable password", "enable"))
        if part in errors), "")


# the engine has the device and patchbay's list doesn't: the poll reads the engine's list
ADOPT_LATER = "You can adopt it on Settings, under Devices, after the next poll."


def _why_unsaved(text: str) -> str:
    """A refusal's reason, for a page on which something else was saved."""
    for start in ("Nothing was saved: ", "Nothing was saved. ", "Nothing was saved, because "):
        if text.startswith(start):
            text = text[len(start):]
            return text[:1].upper() + text[1:] if start.endswith("because ") else text
    return text


@app.post("/settings/devices/add")
def devices_add(request: Request, _: None = Depends(_device_editor),
                f: dict[str, str] = Depends(_device_form)):
    """Add a device to the monitoring engine, with its address as the IP
    override and a saved SNMP credential, and then to patchbay's list. The
    page shows what the engine found, or its error. Nothing is saved unless
    the engine took it. With a config backup login (#552), the login, its
    model, and a new login's password are saved in the same change: they are
    checked before the engine is asked."""
    from . import login_view

    settings = _device_settings()
    back = _back(f.get("next"))
    adding = not f.get("do") and not f.get("use")
    # the one gate to the engine: unless the form says one address, which you gave
    # or have seen for this device, the page comes back and nothing is sent (#673)
    settled = device_form.settle(f)
    f = settled.form

    def refused(status: int, error: str, at: str = "", **view) -> Response:
        return _device_page(request, status, part="switch", heading="Device not added", back=back,
                            error=error, **_refill_device(f, back, at, error, **view))

    if settled.error:
        return refused(400, f"Nothing was saved. {settled.error}", settled.at)
    if not settled.ready:
        return _device_page(request, 409 if settled.ask and adding else 200, part="switch",
                            heading="Add a device", back=back,
                            **_refill_device(f, back, lookup=settled))
    raw = {k: f[k] for k in ("name", "address", "snmp", "note") if f.get(k)}
    if not raw.get("snmp"):
        return refused(400, "Nothing was saved. Pick an SNMP credential.", "snmp")
    try:
        entry = settings_store.check_entry("devices", raw)
    except ValueError as e:
        at = e.field if isinstance(e, settings_store.BadField) else ""
        return refused(400, f"Nothing was saved. The device's {e}.",
                       at if at in ("name", "address", "snmp") else "")
    if why := settings_store.engine_name_problem(entry["name"]):
        return refused(400, f"Nothing was saved. {why}", "name")
    env = environment()
    conn = _conn()
    try:
        db.init(conn)
        stored = settings_store.read(conn)
    except (sqlite3.Error, settings_store.DeclarationReadError):
        raise HTTPException(409, "patchbay can't read its settings. Try again.")
    finally:
        conn.close()
    doc = stored.doc
    credential = next((e for e in doc.get("snmp_credentials", ()) if e["name"] == entry["snmp"]),
                      None)
    busy = _snmp_busy()
    others = list(doc.get("devices", ()))
    why, at = ("That SNMP credential is gone." if credential is None else
               SNMP_BUSY.format(name=busy) if busy == entry["snmp"] else None), ""
    if why is None:
        why = (settings_store.first_problem({**doc, "devices": [*others, entry]})
               or next((f"There is a device called {entry['name']} already."
                        for d in others if d["name"] == entry["name"]), None))
        at = "" if why is None else (
            "name" if any(entry["name"].lower() in (n.lower() for n in (d["name"], *d.get("was", ())))
                          for d in others) else
            "address" if any(d["address"] == entry["address"] for d in others) else "")
    # a new secret for the credential, from the boxes that a refused add shows (#683)
    fresh = {p: f.get(k, "") for p, k in NEW_SECRET.items()
             if credential and p in settings_store.snmp_parts(credential)}
    fixing = any(f.get(k) for k in NEW_SECRET.values())
    if why is None and fixing:
        if f.get("new_secret") != entry["snmp"]:
            why = (f"The new secret is for the SNMP credential {f.get('new_secret')}, and you picked "
                   f"{entry['snmp']}. Pick one of them, and enter the secret again.")
        elif snmp_rotation.users(doc, entry["snmp"]):
            why = "A device uses that SNMP credential now. Change its secret on Settings."
        else:       # one part alone: the other one stays as saved (#695)
            try:
                fresh = settings_store.fill_snmp_secret(Vault(env), stored, credential, fresh)
            except KeyProblem:
                why = settings_store.ENTER_EACH
                at = next(NEW_SECRET[p] for p, v in fresh.items() if not v)
            if why is None and not all(fresh.values()):
                why = "That SNMP credential has no saved secret, so enter each password."
        secret = fresh
    else:
        secret = None
    if why is None and not fixing:
        try:
            secret = settings_store.snmp_secret(Vault(env), stored, credential["name"])
        except KeyProblem as e:
            why = f"patchbay can't read the SNMP credential's secret. {e}"
        if secret is None and settings_store.snmp_parts(credential) and why is None:
            why = "That SNMP credential has no saved secret. Add a new one."
    login, vault = login_view.login_of(f), Vault(env)
    wants = bool(f.get("login"))        # a new login without a name is refused, not skipped
    # the credential goes to this address, and a login's password goes there and to the
    # login's other devices: each one on the internet takes a yes for that very address (#673)
    address, confirmed = entry["address"], f.get("confirm_public", "").split()
    ask = [f"{address} is an address on the internet, and the device's credentials go to it. If "
           "it is your device, select the box under the address"] if (
               name_lookup.public(address) and address not in confirmed) else []
    # `seen`: an import can have given a login to the device before it was on the list
    with_login = _confirmed_public(lambda doc, saved: login_view.give(
        doc, saved, entry["name"], {**f, "seen": address}, vault), [*confirmed, address])
    if why is None and wants:
        try:        # what the save checks again, before the engine is asked
            with_login({**doc, "devices": [*doc.get("devices", ()), entry]},
                       stored.login_secrets)
        except login_view.Internet as e:
            ask.append(e.why)
        except settings_view.Refused as e:
            why = f"Its config backup login: {_why_unsaved(str(e))}"
            at = _login_field(e.detail["errors"], entry["name"], f)
        except KeyProblem as e:
            why = f"patchbay can't read the login's saved password. {e}"
    if why:
        return refused(409, f"Nothing was saved. {why}", at)
    if ask:
        return refused(409, f"Nothing was saved. {'. '.join(ask)}, and add the device again.",
                       "confirm_public" if name_lookup.public(address) and address not in confirmed
                       else "")

    def edit(doc: dict) -> dict:
        # read again under the write lock: a change asked for since the check
        # above didn't name this device, so the engine may keep its old secret
        if _snmp_busy() == entry["snmp"]:
            raise settings_store.DevicesRefused(SNMP_BUSY.format(name=entry["snmp"]))
        # a secret that another tab saved since isn't the one that the engine has now
        if why := _secret_changed(entry["snmp"], was):
            raise settings_store.DevicesRefused(
                f"{why} {ADOPT_LATER}")
        return {**doc, "devices": [*doc.get("devices", []), entry]}

    kept, was = "Nothing was saved.", stored.snmp_secrets.get(entry["snmp"])
    if fixing:
        # as Change secret does for a credential that no device uses. The address has its
        # yes by now, so the new secret goes nowhere that the saved one couldn't
        try:
            why = _unused_secret(request, entry["snmp"], fresh, was)
            if not why:
                was, mine = _saved_secret(entry["snmp"], env)
                if mine != fresh:
                    why = (f"The secret of the SNMP credential {entry['snmp']} changed meanwhile, "
                           "in another tab for example. Try again.")
        except HTTPException as e:
            why = _why_unsaved(str(e.detail))
        if why:
            return refused(409, f"Nothing was saved. {why}")
        kept = f"patchbay saved the new secret of {entry['snmp']}, and didn't add the device."
    unsaved = None      # why the login wasn't saved with the device
    with _device_busy(entry["name"]) as did:
        try:
            found = managed_devices.add(settings, entry, credential, secret or {})
        except managed_devices.EngineError as e:
            # a wrong community is corrected here, beside the error
            silent = managed_devices.unanswered(e, entry)
            f["new_secret"] = entry["snmp"] if silent == "SNMP" else ""
            for k in NEW_SECRET.values():
                f.pop(k, None)
            at = {"ICMP": "address", "SNMP": next(iter(
                NEW_SECRET[p] for p in settings_store.snmp_parts(credential)), "")}.get(silent, "")
            return refused(502, f"{kept} {managed_devices.refusal(e, entry, credential)}", at,
                           snmp_in_use=bool(f["new_secret"]) and any(
                               d.get("snmp") == entry["snmp"] for d in doc.get("devices", ())))
        try:
            if wants:
                try:
                    with _saving_settings() as (conn, env):
                        settings_store.change_devices_logins(
                            conn, env, _author(request, load_settings(read_db=False)),
                            lambda doc, saved: with_login(edit(doc), saved))
                    why = None
                except settings_store.DevicesRefused as e:
                    why = str(e)
                except (settings_view.Refused, HTTPException) as e:
                    # the login changed since the check: the device goes on the list alone
                    unsaved = (e.fact if isinstance(e, login_view.Internet) else str(
                        e.detail if isinstance(e, HTTPException) else e))
                    unsaved = _why_unsaved(unsaved)
                    why = _device_change(request, edit)
            else:
                why = _device_change(request, edit)
        except HTTPException as e:
            why = _why_unsaved(str(e.detail))
        except sqlite3.OperationalError as e:
            if not _is_busy(e):
                raise
            # the engine has it now: say so, rather than a bare "try again"
            why = f"patchbay's database was busy. {ADOPT_LATER}"
        if not why:
            did["found"] = found
    if why:
        return _device_page(request, 409, part="switch", heading="Device added to the engine only", back=back,
                            error=f"The monitoring engine added {entry['name']}, but patchbay "
                                  f"couldn't add it to its own list. {why}", found=found,
                            adopt_later=ADOPT_LATER in why)
    if wants and not unsaved:
        _write_backup_files()
    if not unsaved and _in_setup(back):
        # the screen says what was added, and the next step is on it
        return _see(f"{back}?{urlencode({'added': entry['name']})}"
                    f"#{'devices' if back == wizard.path('device') else 'neighbors'}")
    nothing = None
    if managed_devices.gave_nothing(found):
        rows = _refill({}, ()).get("dv", {}).get("devices", ())
        nothing = next((d for d in rows if d["name"] == entry["name"] and d["nothing"]),
                       {**entry, "nothing": {"cause": managed_devices.likely_cause(credential)}})
    said = "" if nothing else (f"Added {entry['name']} at {entry['address']} to the monitoring "
                               "engine, which monitors it by that address.")
    if wants and not unsaved:
        said += (f" The config backup engine signs in to it with the login {login} next. "
                 "Settings > Devices says how its first backup went.")
    return _device_page(request, part="switch", back=back, said=said.strip(),
                        heading="Added, without details" if nothing else "Device added",
                        found=None if nothing else found, nothing=nothing,
                        error=f"Its config backup login wasn't saved: {unsaved} Give it one "
                              "on Settings, under Devices." if unsaved else None)


@app.post("/settings/devices/remove")
def devices_remove(request: Request, _: None = Depends(_device_editor),
                   f: dict[str, str] = Depends(_form)):
    """Remove a device from the monitoring engine, and then from patchbay's
    list. Without `confirmed`, the answer is the confirmation, which says
    what the engine deletes with it. With `again` (#695), the add form follows,
    with the device's name and address, which is how setup corrects a wrong
    credential. On Settings, Edit does (#748)."""
    settings = _device_settings()
    name, again, back = f.get("name", ""), f.get("again") == "yes", _back(f.get("next"))
    conn = _conn()
    try:
        db.init(conn)
        doc = settings_store.read(conn).doc
        device = next((d for d in doc.get("devices", ()) if d["name"] == name), None)
        # one that you add again keeps its role
        roles = _roles_of(conn, doc, device) if device and not again else []
        traversal = _traversal_of(conn, doc, device) if device and not again else []
    except (sqlite3.Error, settings_store.DeclarationReadError):
        raise HTTPException(409, "patchbay can't read its settings. Try again.")
    finally:
        conn.close()
    if device is None:
        return _device_page(request, 409, heading="Device not deleted", back=back,
                            error="That device isn't on the list anymore.")
    login = next((e for e in doc.get("device_logins", ()) if e["device"] == name), None)
    if f.get("confirmed") != "yes":
        return _device_page(request, heading=f"Delete {name}?", confirm=device, back=back, again=again,
                            login=login["login"] if login else None, roles=roles,
                            deletes=managed_devices.DELETES)

    def edit(doc: dict) -> dict:
        # and its config backup login (#356): a login names devices on the list
        return {**doc, "devices": [d for d in doc.get("devices", []) if d["name"] != name],
                **({"device_logins": [e for e in doc["device_logins"] if e["device"] != name]}
                   if "device_logins" in doc else {}),
                **({"device_roles": [e for e in doc["device_roles"]
                                     if e["device"] not in {r["device"] for r in roles}]}
                   if roles else {}),
                **({"device_traversal": [e for e in doc["device_traversal"]
                                         if e["device"] not in {r["device"] for r in traversal}]}
                   if traversal else {})}

    with _device_busy(name):
        try:
            had = managed_devices.remove(settings, name)
        except managed_devices.EngineError as e:
            return _device_page(request, 502, heading="Device not deleted", back=back,
                                error=f"Nothing was deleted. {e}")
        why = _device_change(request, edit)
        conn = _conn()
        try:        # a change of its credential that the engine still checks (#748)
            snmp_rotation.forget_device(conn, name)
        except sqlite3.Error:       # it ends as unsaved or failed at a poll
            logging.getLogger(__name__).warning("devices: a change of %s waits still", name)
        finally:
            conn.close()
    if why:
        return _device_page(request, 409, heading="Device deleted from the engine only", back=back,
                            error=f"The monitoring engine deleted {name}, but patchbay couldn't "
                                  f"delete it from its own list, so the next poll adds it again. "
                                  f"{why} Try again.")
    said = (f"Deleted {name} from patchbay and from the monitoring engine." if had else
            f"Deleted {name} from patchbay. The monitoring engine didn't have it.")
    if not again:
        return _device_page(request, heading="Device deleted", back=back, said=said)
    form = {"again": device.get("snmp", ""), "name": name, "address": device["address"],
            "note": device.get("note", "")}
    if login:
        said += (f" The config backup login {login['login']} is still saved: give it to the device "
                 "again.")
        form |= {"login": login["login"], "model": login["model"]}
    form = _add_again(form)
    view = _refill_device(form, back)
    if was := view.get("again"):
        fits = was["higher"] if was["higher"] else [was["name"]]
        view["typed"]["snmp"] = fits[0] if len(fits) == 1 else ""
        if not was["v3"]:       # another community may be all that it needs
            view["fix"] = _new_secret_boxes(was["name"])
            view["snmp_in_use"] = bool(was["used"])
    return _device_page(request, part="switch", heading="Add it again", back=back, said=said, **view)


def _roles_of(conn: sqlite3.Connection, doc: dict, device: dict) -> list[dict]:
    """The chosen roles (#697) of `device`, an entry of patchbay's list, by the
    name of its record. Not one that another device of the list goes by too."""
    have = managed_devices.engine_devices(conn) or {}
    resolve = chosen_roles.resolver(conn)

    def record(d: dict) -> str:
        return managed_devices.known_as(d["name"], have.get(dns_fallback.name_key(d["name"]), {}),
                                        resolve)

    mine = record(device)
    if any(record(d) == mine for d in doc.get("devices", ()) if d["name"] != device["name"]):
        return []
    return [e for e in doc.get("device_roles", ()) if resolve(e["device"]) == mine]


def _traversal_of(conn: sqlite3.Connection, doc: dict, device: dict) -> list[dict]:
    """This device's pass-through settings, by its record name."""
    have = managed_devices.engine_devices(conn) or {}
    resolve = chosen_roles.resolver(conn)

    def record(d: dict) -> str:
        return managed_devices.known_as(d["name"], have.get(dns_fallback.name_key(d["name"]), {}),
                                        resolve)

    mine = record(device)
    if any(record(d) == mine for d in doc.get("devices", ()) if d["name"] != device["name"]):
        return []
    return [e for e in doc.get("device_traversal", ()) if resolve(e["device"]) == mine]


def _devices_back(name: str, said: str) -> Response:
    """Back to the device's row on Settings > Devices, which says what changed."""
    return Response(status_code=303, headers={
        "Location": f"/settings/devices?{said}#device-{quote(name, safe='')}",
        "Cache-Control": "no-store"})


@app.post("/settings/devices/polling")
def devices_polling(request: Request, _: None = Depends(_device_editor),
                    f: dict[str, str] = Depends(_form)):
    """Pause or resume the monitoring engine's polling of a device (#552),
    with the engine's own disable flag, so the device, its graphs, and its
    history stay. The engine first, then patchbay's list: a device that the
    engine lacks is saved as it is, and the restore step adds it again
    paused."""
    settings = _device_settings()
    name, to = f.get("name", ""), f.get("to", "")
    paused = to == "paused"
    heading = "Polling not paused" if paused else "Polling not resumed"
    if to not in ("paused", "on"):
        return _device_page(request, 400, heading=heading,
                            error="Nothing changed: the request isn't one this page sends.")
    conn = _conn()
    try:
        db.init(conn)
        doc = settings_store.read(conn).doc
    except (sqlite3.Error, settings_store.DeclarationReadError):
        raise HTTPException(409, "patchbay can't read its settings. Try again.")
    finally:
        conn.close()
    device = next((d for d in doc.get("devices", ()) if d["name"] == name), None)
    if device is None or "snmp" not in device:
        return _device_page(request, 409, heading=heading, error=(
            "Nothing changed: that device isn't on the list anymore." if device is None else
            "Nothing changed: the monitoring engine doesn't monitor that device, since it has "
            "no SNMP credential."))

    def edit(doc: dict) -> dict:
        if not any(d["name"] == name for d in doc.get("devices", ())):
            raise settings_store.DevicesRefused("That device isn't on the list anymore.")
        return {**doc, "devices": [
            ({k: v for k, v in d.items() if k != "polling"} | ({"polling": "paused"} if paused
                                                              else {}))
            if d["name"] == name else d for d in doc.get("devices", [])]}

    with _device_busy(name):
        try:
            there = managed_devices.set_polling(settings, name, paused)
        except managed_devices.EngineError as e:
            return _device_page(request, 502, heading=heading, error=f"Nothing changed. {e}")
        why = _device_change(request, edit)
    if why:
        return _device_page(request, 409, heading=heading, error=(
            f"The monitoring engine {'paused' if paused else 'resumed'} its polling of {name}, "
            f"but patchbay couldn't save that. {why} Try again."))
    # the engine lacks it: the restore step adds it again, paused or not
    return _devices_back(name, f"polling={to}" if there else f"polling={to}-later")


def _device_login_change(request: Request, name: str, edit, heading: str,
                         said: str, typed: dict[str, str] | None = None) -> Response:
    """Save a change to a device's config backup login on Settings >
    Devices (#552), then write the engine's files at once. A refusal says
    why, and with `typed`, shows the form again with the boxes that the
    picked login needs (#637), so it works without a script too. It never
    holds a password."""
    back = _back((typed or {}).get("next"))

    def refused(status: int, error: str, again: bool = True, errors=None) -> Response:
        shown = _refill(typed, LOGIN_FIELDS, login_for=name) if again and typed else {}
        if shown and (at := _login_field(errors or {}, name, typed)):
            shown["typed"] |= {"at": at, "why": error}
        return _device_page(request, status, part="login", back=back, heading=heading, error=error,
                            **shown)

    try:
        with _saving_settings() as (conn, env):
            settings_store.change_logins(
                conn, env, _author(request, load_settings(read_db=False)), _confirmed_public(
                    edit, (typed or {}).get("confirm_public", "").split()))
    except settings_view.Refused as e:
        return refused(409 if e.stale else 400, str(e), not e.stale, e.detail["errors"])
    except HTTPException as e:
        if e.status_code == 503 or not isinstance(e.detail, str):
            raise
        return refused(e.status_code, e.detail)
    _write_backup_files()
    return _see(f"{back}?saved=login#logins") if back else _devices_back(name, said)


# what Edit (#748) holds beside the login's fields. `was_` is what the form showed
EDIT_FIELDS = ("name", "snmp", "note", *LOGIN_FIELDS)


@app.post("/settings/devices/edit")
def devices_edit(request: Request, _: None = Depends(_device_editor),
                 f: dict[str, str] = Depends(_device_form)):
    """Change a device's name (#747), SNMP credential, config backup login and
    model, and note, in one form (#748). Only what differs from what the form
    showed counts, so another tab's change to the rest stays. Everything is
    checked first. Then the monitoring engine gets the credential, if that
    changed, through its own script, which checks that the device answers
    (snmp_rotation.ask_device); this waits for its answer, and saves the rest
    only after a yes. An answer that comes later is recorded by the poll, and
    then the page has said that the rest isn't saved. A new name goes the same
    way: the engine and the list get it first, and the rest is saved for the
    new name. A name and a credential take two saves, because the engine finds
    the device by its name while it checks the credential."""
    from . import login_view

    settings = _device_settings()
    name, env = f.get("device", ""), environment()
    conn = _conn()
    try:
        db.init(conn)
        stored = settings_store.read(conn)
    except (sqlite3.Error, settings_store.DeclarationReadError):
        raise HTTPException(409, "patchbay can't read its settings. Try again.")
    finally:
        conn.close()
    doc = stored.doc
    device = next((d for d in doc.get("devices", ()) if d["name"] == name), None)
    if device is None:
        now = next((d["name"] for d in doc.get("devices", ()) if name in d.get("was", ())), None)
        return _device_page(request, 409, heading="Device not saved", error=(
            f"Nothing was saved. {name} is called {now} now. Open Edit on {now} again." if now else
            "Nothing was saved. That device isn't on the list anymore."))

    def changed(*fields: str) -> bool:
        return any(k in f and f[k] != f.get(f"was_{k}", "") for k in fields)

    snmp, note = f.get("snmp", ""), f.get("note", "")
    new_snmp = changed("snmp") and snmp != device.get("snmp")
    new_name, renamed = f.get("name", "").strip() if changed("name") else name, False
    new_note = changed("note") and note != device.get("note", "")
    typed_login = changed("login", "model") and bool(f.get("login") or f.get("was_login")) or any(
        f.get(k) for k in ("password", "enable", "confirm_public"))

    def refused(status: int, error: str, at: str = "", heading: str = "Device not saved") -> Response:
        # what nobody changed shows as it is now, not as it was when the form opened
        shown = _refill(f, EDIT_FIELDS)
        row = next((d for d in shown.get("dv", {}).get("devices", ()) if d["name"] == name), None)
        if row is None:
            return _device_page(request, status, heading=heading, error=error)
        typed, now = shown["typed"], shown["logins"]["by_device"].get(name) or {}
        if renamed or not changed("name"):
            typed["name"] = name
        if not changed("snmp"):
            typed["snmp"] = row.get("snmp", "")
        if not changed("note"):
            typed["note"] = row.get("note", "")
        if not typed_login:
            typed |= {"login": now.get("login", ""), "model": now.get("model") or typed["model"]}
        if at:
            typed |= {"at": at, "why": error}
        return _device_page(request, status, heading=heading, error=error, editing=row, **shown)

    # no form gives a credential or a password to another address than it showed
    if f.get("seen") != device["address"]:
        return refused(409, f"Nothing was saved. The address of {name} changed after you opened the "
                            f"page. It is {device['address']} now. If that is right, save again.")
    if new_snmp and "snmp" not in device:
        return refused(409, "Nothing was saved. The monitoring engine doesn't monitor that device, "
                            "since it has no SNMP credential.")
    if new_snmp and name_lookup.public(device["address"]) and (
            f.get("confirm_snmp") != device["address"]):
        return refused(409, f"Nothing was saved. {device['address']} is an address on the internet, "
                            "and the SNMP credential goes to it. If it is your device, select the "
                            "box, and save again.", "confirm_snmp")
    if new_name != name:
        try:
            new_name = settings_store.check_entry("devices", {**device, "name": new_name})["name"]
        except ValueError as e:
            return refused(400, f"Nothing was saved. The device's {e}.", "name")
    if new_name != name and new_snmp:
        return refused(409, "Nothing was saved. Change the name and the SNMP credential in two "
                            "saves, one after the other: the monitoring engine finds the device by "
                            "its name while it checks the credential.", "name")
    if new_note:
        try:
            settings_store.check_entry("devices", {**device, "note": note} if note else device)
        except ValueError as e:
            return refused(400, f"Nothing was saved. The device's {e}.", "note")

    def with_login(doc: dict, saved) -> tuple[dict, dict]:
        """`doc` with what the form says of the login. Nothing changes for a
        login that nobody touched, but one that waits for its password: a save
        with no other change is the yes that its form asks for."""
        mine = next((e for e in doc.get("device_logins", ()) if e["device"] == name), {})
        as_shown = (mine.get("login", ""), mine.get("model", "")) == (
            f.get("was_login", ""), f.get("was_model", ""))
        if "login" not in f or not typed_login and (new_snmp or new_note or not mine or not as_shown):
            return doc, {}
        return login_view.give(doc, saved, name, f, Vault(env))

    checked = _confirmed_public(with_login, f.get("confirm_public", "").split())
    try:        # what the save checks again, before the engine is asked
        new, entered = checked(doc, stored.login_secrets)
    except settings_view.Refused as e:
        return refused(409 if e.stale else 400, str(e),
                       _login_field(e.detail["errors"], name, f))
    except KeyProblem as e:
        return refused(409, f"Nothing was saved. patchbay can't read the login's saved password. {e}")
    new_login = bool(entered) or new.get("device_logins", []) != doc.get("device_logins", [])
    if not (new_name != name or new_snmp or new_note or new_login):
        return _devices_back(name, "edit=same")

    if new_name != name:
        conn = _conn()
        try:
            managed_devices.rename(conn, settings, env, _author(request, load_settings(
                read_db=False)), name, new_name)
        except settings_store.DevicesRefused as e:
            return refused(409, f"Nothing was saved. {e}", "name")
        except managed_devices.RenameOpen as e:
            return refused(502, str(e) + (" Your other changes on this form aren't saved. Save them "
                                          "again after that." if new_note or new_login else ""),
                           heading="Rename under way")
        except managed_devices.EngineError as e:
            return refused(502, f"Nothing was saved. {e}", "name")
        except sqlite3.Error:
            raise HTTPException(503, db.BUSY_TEXT)
        finally:
            conn.close()
        name, renamed = new_name, True      # for the rest, too
        _write_backup_files()
    if new_snmp:
        rest = " Your other changes on this form aren't saved." if new_note or new_login else ""
        conn = _conn()
        try:
            nonce = snmp_rotation.ask_device(conn, env, _author(request, load_settings(
                read_db=False)), name, snmp, f.get("was_snmp", ""), device["address"])
            ended = snmp_rotation.wait(conn, nonce)
        except snmp_rotation.Refused as e:
            return refused(409, f"Nothing was saved. {e}", "snmp")
        except rotation.Unavailable:
            return refused(409, "Nothing was saved. patchbay can't reach the monitoring engine's "
                                "requests folder, or the engine hasn't written its link file.")
        except OSError as e:
            return refused(503, "Nothing was saved. patchbay couldn't write the request: "
                                f"{e.strerror or type(e).__name__}.")
        except sqlite3.Error:
            raise HTTPException(503, db.BUSY_TEXT)
        finally:
            conn.close()
        if ended is None:
            return refused(202, f"The monitoring engine is still checking {name} with the SNMP "
                                f"credential {snmp}. If the device answers, patchbay saves the "
                                "credential at the next poll at the latest, and Settings > Devices "
                                f"shows how it ended.{rest}" + (" Save them again after that."
                                                                if rest else ""),
                           heading="Check under way")
        if ended["state"] == "failed":
            return refused(409, f"Nothing was saved. {ended['reason']}", "snmp")
        if ended["state"] != "done":
            return refused(409, f"{ended['reason']}{rest}", "snmp",
                           heading="SNMP credential changed in the engine only")

    if new_note or new_login:
        def edit(doc: dict, saved) -> tuple[dict, dict]:
            if not any(d["name"] == name for d in doc.get("devices", ())):
                raise settings_store.DevicesRefused("That device isn't on the list anymore.")
            doc, entered = checked(doc, saved)
            if new_note:
                doc = {**doc, "devices": [
                    {k: v for k, v in d.items() if k != "note"} | ({"note": note} if note else {})
                    if d["name"] == name else d for d in doc["devices"]]}
            return doc, entered

        why, at, status = None, "", 409
        try:
            with _saving_settings() as (conn, env):
                settings_store.change_devices_logins(
                    conn, env, _author(request, load_settings(read_db=False)), edit)
        except settings_store.DevicesRefused as e:
            why = str(e)
        except settings_view.Refused as e:
            why, at = _why_unsaved(str(e)), _login_field(e.detail["errors"], name, f)
        except HTTPException as e:
            why, status = _why_unsaved(str(e.detail)), e.status_code
        except sqlite3.OperationalError as e:
            if not (new_snmp or renamed) or not _is_busy(e):
                raise
            why, status = "patchbay's database was busy. Try again.", 503
        if why:
            return refused(status, (
                f"{name} has the SNMP credential {snmp} now. Your other changes aren't saved. "
                if new_snmp else f"The device is called {name} now. Your other changes aren't saved. "
                if renamed else "Nothing was saved. ") + why, at,
                heading="Only the SNMP credential was saved" if new_snmp else
                "Only the name was saved" if renamed else "Device not saved")
        if new_login:
            _write_backup_files()
    return _devices_back(name, "edit=saved" + ("&snmp=changed" if new_snmp else "")
                         + ("&renamed=yes" if renamed else ""))


@app.post("/settings/devices/backup")
def devices_backup(request: Request, form: dict = Depends(_login_editor)):
    """Pause or resume the config backups of a device (#552): patchbay leaves
    it out of the engine's device list and keeps its login, so resuming
    takes no password."""
    from . import login_view

    name, to = ((form.get(k) or [""])[0].strip() for k in ("name", "to"))
    heading = "Backups not paused" if to == "paused" else "Backups not resumed"
    if to not in ("paused", "on"):
        return _device_page(request, 400, heading=heading,
                            error="Nothing changed: the request isn't one this page sends.")
    return _device_login_change(request, name, lambda doc, saved: login_view.pause(
        doc, name, to == "paused"), heading, f"backup={to}")


@app.post("/settings/devices/login")
def devices_login(request: Request, form: dict = Depends(_login_editor)):
    """Give a device a config backup login and its model, or a new login
    (#637), or take its login away (#552). A device new to a login gets the
    login's saved password (#746)."""
    from . import login_view

    f = _device_fields(form)
    name = f.get("device", "")
    return _device_login_change(request, name, lambda doc, saved: login_view.give(
        doc, saved, name, f, Vault(environment())), "Login not saved", "login=saved", f)


# Neighbors that switches hear and nothing monitors yet (#355). The add goes
# through /settings/devices/add. A dismissal is patchbay's own state, never
# sent to the engine, but it takes the same signed-in session and the same
# managed engine as the add it belongs to.

@app.post("/settings/devices/neighbors/dismiss")
def neighbors_dismiss(request: Request, _: None = Depends(_device_editor),
                      f: dict[str, str] = Depends(_form)):
    _device_settings()
    return _neighbor_change(request, f, lambda conn, key, name, who:
                            neighbors.dismiss(conn, key, name, who))


@app.post("/settings/devices/neighbors/restore")
def neighbors_restore(request: Request, _: None = Depends(_device_editor),
                      f: dict[str, str] = Depends(_form)):
    _device_settings()
    return _neighbor_change(request, f, lambda conn, key, name, who:
                            neighbors.restore(conn, key))


def _neighbor_change(request: Request, f: dict[str, str], change) -> Response:
    conn = _conn()
    try:
        db.init(conn)
        if not change(conn, f.get("key", ""), f.get("name", ""),
                      _author(request, load_settings(read_db=False))):
            return _device_page(request, 400, part="switch", heading="Neighbor not changed",
                                back=_back(f.get("next")),
                                error="That isn't a neighbor name, address, or MAC.")
    except sqlite3.Error:
        raise HTTPException(409, "patchbay can't write to its database. Try again.")
    finally:
        conn.close()
    return Response(status_code=303,
                    headers={"Location": _back(f.get("next")) or settings_nav.url("neighbors")})


# Adoption (#359): devices that the monitoring engine has and patchbay
# doesn't. A review changes nothing; the form it shows, posted with
# `confirmed`, saves. Nothing is written to the engine, whoever runs it.

async def _adopt_form(request: Request) -> dict[str, list[str]]:
    """The posted form, each field's values unstripped (a secret can have a
    space), from a signed-in session on this site: adoption saves device
    credentials, which take sign-in (ADR-0007)."""
    from urllib.parse import parse_qs

    from starlette.concurrency import run_in_threadpool

    settings = await run_in_threadpool(load_settings, read_db=False)
    if not _signed_in(request, settings):
        raise HTTPException(403, "Sign-in is off, so devices can't be adopted here.")
    if not auth.same_site(request):
        raise HTTPException(403, "The request doesn't say where it came from.")
    body = await _bounded_body(request)
    return parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)


def _adopt_page(request: Request, status: int = 200, **view) -> Response:
    response = templates.TemplateResponse(request, "adopt.html", view, status_code=status)
    response.headers["Cache-Control"] = "no-store"
    return response


def _adopt_stored(env) -> settings_store.Stored:
    conn = _conn()
    try:
        db.init(conn)
        return settings_store.read(conn)
    except (sqlite3.Error, settings_store.DeclarationReadError):
        raise HTTPException(409, "patchbay can't read its settings. Try again.")
    finally:
        conn.close()


def _adopt_save(request: Request, adoption) -> str | None:
    """Save an adoption. Returns why it was refused, or None."""
    try:
        with _saving_settings() as (conn, env):
            settings_store.change_devices(
                conn, env, _author(request, load_settings(read_db=False)), adoption.edit,
                adoption.snmp)
    except settings_store.DevicesRefused as e:
        return str(e)
    return None


@app.post("/settings/devices/adopt/engine")
def devices_adopt_engine(request: Request, form: dict = Depends(_adopt_form)):
    """Adopt devices from the monitoring engine that patchbay polls: the
    managed one or a LibreNMS that you run yourself. Reads its device list
    (one GET) for the SNMP credentials, and writes nothing to it."""
    from . import adopt

    settings = load_settings()
    if not settings.declarations_readable:
        raise HTTPException(409, "patchbay can't read its settings. Try again.")
    picked = list(dict.fromkeys(form.get("pick", [])))
    source = ("the monitoring engine" if adopt.monitor_managed(settings) else "your LibreNMS")
    if not picked:
        return _adopt_page(request, 400, heading="Nothing to adopt",
                           error="Nothing was saved. Select the devices to adopt.")
    try:
        rows = adopt.read_engine(settings)
    except adopt.Unreadable as e:
        return _adopt_page(request, 502, heading="Devices not adopted",
                           error=f"Nothing was saved. {e}")
    env = environment()
    stored = _adopt_stored(env)
    plan = adopt.engine_plan(rows, stored.doc, picked)
    adopt.propose(plan, stored, Vault(env))
    view = {"heading": f"Adopt devices from {source}", "kind": "engine", "plan": plan,
            "picked": picked, "managed": adopt.monitor_managed(settings), "source": source,
            "versions": settings_store.SNMP_VERSIONS, "auth": settings_store.SNMP_AUTH,
            "privacy": settings_store.SNMP_PRIVACY, "texts": [adopt.snmp_text(g.shape)
                                                             for g in plan.groups]}
    confirmed = adopt._one(form, "confirmed") == "yes"
    if confirmed and adopt._one(form, "plan") != plan.id():
        return _adopt_page(request, 409, **view, error=adopt.STALE)
    if not confirmed or not plan.devices:
        return _adopt_page(request, **view)
    try:
        adoption = adopt.engine_apply(plan, rows, picked, stored, Vault(env), form)
    except settings_view.Refused as e:
        return _adopt_page(request, 400, **view, error=str(e), errors=e.detail["errors"],
                           typed={k: v[0] for k, v in form.items()
                                  if k.startswith(("name.", "auth_protocol.", "privacy_protocol."))})
    if why := _adopt_save(request, adoption):
        return _adopt_page(request, 409, **view, error=f"Nothing was saved. {why}")
    return _adopt_page(request, heading="Devices adopted", done=True, said=(
        f"Added {adoption.count} device{'s' if adoption.count != 1 else ''} from {source} to "
        "patchbay's list. " + ("The engine has them already, so nothing changed there. From now "
                               "on, patchbay adds each one again where the engine lacks it."
                               if view["managed"] else
                               "patchbay only read your LibreNMS: nothing changed there.")))


def _mcp_token_editor(request: Request, expect: str = "") -> None:
    """Create and revoke take a signed-in session: with sign-in off, nobody
    is known, and the env variable stays the way (ADR-0005 amendment)."""
    env = environment()
    if not sources.signed_in(env):
        raise HTTPException(403, "Sign-in is off, so the MCP token can't be changed here. "
                                 "Set PATCHBAY_MCP_TOKEN in the env file.")
    if load_settings(read_db=False).mcp_token:
        raise HTTPException(409, "The env file sets the MCP token, so Settings can't change it.")
    # a form post carries Origin or Sec-Fetch-Site from every browser; the
    # global check lets a post with neither through, and these two don't
    if not request.headers.get("origin") \
            and request.headers.get("sec-fetch-site") not in ("same-origin", "none"):
        raise HTTPException(403, "The request doesn't say where it came from.")
    conn = _conn()
    try:
        seen = mcp_token.version(mcp_token.read(conn)) if _has_app_state(conn) else ""
    finally:
        conn.close()
    if expect != seen:
        raise HTTPException(409, "The token changed since you opened Settings. Reload it and try again.")


PASSWORD_NOTES = {
    "changed": ("ok", "The password is changed. Every other session is signed out."),
    "wrong": ("bad", "The current password is wrong. Nothing changed."),
    "busy": ("bad", "Too many attempts. Try again in a minute."),
    "mismatch": ("bad", "The two new passwords differ. Nothing changed."),
    "short": ("bad", f"The new password needs at least {access.MIN_LENGTH} characters. Nothing changed."),
    "long": ("bad", f"The new password can have at most {access.MAX_LENGTH} characters. Nothing changed."),
}


@app.post("/settings/password")
async def settings_password(request: Request):
    """Change the password, from a signed-in session that knows the current
    one (#335). The page has no way to turn sign-in off or to set a password
    without the current one: a forgotten password is `patchbay access
    set-password`. Changing the hash ends every other session, and this one
    gets a fresh cookie."""
    from urllib.parse import parse_qs

    from starlette.concurrency import run_in_threadpool

    env = await run_in_threadpool(environment)
    settings = await run_in_threadpool(load_settings, read_db=False)
    if lock := access.env_lock(env):
        raise HTTPException(409, f"The env file sets {lock}, so Settings can't change the password.")
    who = getattr(request.state, "auth", None)
    if settings.auth_mode != "password" or not who or who == "-":
        raise HTTPException(403, "Sign-in is off, so there is no password to change here. "
                                 "Run `patchbay access set-password` to turn it on.")
    if not auth.same_site(request):
        raise HTTPException(403, "The request doesn't say where it came from.")
    form = {k: v[0] for k, v in parse_qs((await request.body()).decode("utf-8", "replace"),
                                         keep_blank_values=True).items()}

    def back(code: str) -> Response:
        return Response(status_code=303, headers={
            "Location": f"/settings/access?password={code}", "Cache-Control": "no-store"})

    if not await auth.login_slot():     # the sign-in page's brake on wrong guesses
        return back("busy")
    if not await run_in_threadpool(auth.check_password, settings, form.get("current", "")):
        await asyncio.sleep(auth.LOGIN_DELAY)
        return back("wrong")
    new = form.get("new", "")
    problem = ("short" if len(new) < access.MIN_LENGTH else "long" if len(new) > access.MAX_LENGTH
               else "mismatch" if new != form.get("again") else None)
    if problem:
        return back(problem)

    def store() -> None:
        with db.connect(settings.db_path) as conn:
            conn.execute("PRAGMA busy_timeout = 30000")
            access.set_password(conn, _author(request, settings), auth.hash_password(new))
    await run_in_threadpool(store)
    fresh = await run_in_threadpool(load_settings, read_db=False)
    response = back("changed")
    await run_in_threadpool(auth.set_session, response, request, fresh, "operator")
    return response


SESSION_NOTES = {
    "saved": ("ok", "Saved. A sign-in older than the new lifetime ends at its next request, "
                    "and stays ended if you choose a longer one later."),
    "unchanged": ("ok", "That is the lifetime already. Nothing changed."),
}


async def _session_editor(request: Request) -> tuple[Any, str]:
    """The sign-in lifetime and Sign out everywhere take a signed-in session
    (#531): with sign-in off there is none to change or end. Like the
    password, a form post must say where it came from. Returns the settings
    and who."""
    from starlette.concurrency import run_in_threadpool

    settings = await run_in_threadpool(load_settings, read_db=False)
    who = getattr(request.state, "auth", None)
    if settings.auth_mode not in ("password", "oidc") or not who or who == "-":
        raise HTTPException(403, "Sign-in is off, so there is no sign-in to change here.")
    if not auth.same_site(request):
        raise HTTPException(403, "The request doesn't say where it came from.")
    return settings, who


def _session_back(code: str) -> Response:
    return Response(status_code=303, headers={
        "Location": f"/settings/access?session={code}#session", "Cache-Control": "no-store"})


@app.post("/settings/session-lifetime")
async def settings_session_lifetime(request: Request):
    """Choose how long a sign-in lasts (#531), from the choices on the page.
    PATCHBAY_SESSION_HOURS, when set, owns it. Nothing renews a sign-in,
    this browser's included: a lifetime shorter than this browser's sign-in
    ends it too, and a stolen cookie can't extend itself by a choice."""
    from urllib.parse import parse_qs

    from starlette.concurrency import run_in_threadpool

    settings, _who = await _session_editor(request)
    env = await run_in_threadpool(environment)
    if access.lifetime_lock(env):
        raise HTTPException(409, f"The env file sets {access.LIFETIME_VAR}, so Settings can't "
                                 "change the sign-in lifetime.")
    form = parse_qs((await request.body()).decode("utf-8", "replace"))
    try:
        hours = int((form.get("hours") or [""])[0])
    except ValueError:
        hours = 0
    if hours not in access.SESSION_PRESETS:
        raise HTTPException(400, "Choose one of the lifetimes on the page.")
    if settings.session_hours_from == "stored" and hours == settings.session_hours:
        return _session_back("unchanged")

    def store() -> None:
        with db.connect(settings.db_path) as conn:
            conn.execute("PRAGMA busy_timeout = 30000")
            access.set_session_hours(conn, _author(request, settings), hours,
                                     settings.session_hours)
    await run_in_threadpool(store)
    return _session_back("saved")


@app.post("/settings/sign-out-everywhere")
async def settings_sign_out_everywhere(request: Request):
    """End every sign-in (#531), this browser's too: a new session generation
    changes every session's fingerprint. The cookie is cleared and the
    browser goes to the sign-in page; nothing renews a sign-in."""
    from starlette.concurrency import run_in_threadpool

    settings, _who = await _session_editor(request)

    def store() -> None:
        with db.connect(settings.db_path) as conn:
            conn.execute("PRAGMA busy_timeout = 30000")
            access.sign_out_everywhere(conn, _author(request, settings))
    await run_in_threadpool(store)
    response = Response(status_code=303, headers={
        "Location": "/login?note=everywhere", "Cache-Control": "no-store"})
    response.delete_cookie(auth.SESSION_COOKIE)
    return response


def _has_app_state(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'app_state'").fetchone() is not None


@app.post("/settings/mcp-token", response_class=HTMLResponse)
def settings_mcp_token_create(request: Request, _: None = Depends(_mcp_token_editor)):
    """Make a token and show it, once, on this response. The page that
    shows it is never cached and can't be opened again."""
    with _saving_settings() as (conn, _env):
        token = mcp_token.create(conn, _author(request, load_settings(read_db=False)))
    response = templates.TemplateResponse(request, "mcp_token.html", {"token": token})
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/settings/mcp-token/revoke")
def settings_mcp_token_revoke(request: Request, _: None = Depends(_mcp_token_editor)):
    with _saving_settings() as (conn, _env):
        mcp_token.revoke(conn, _author(request, load_settings(read_db=False)))
    return Response(status_code=303, headers={"Location": settings_nav.url("mcp")})


@app.post("/settings/dismiss")
def settings_dismiss(request: Request, body: dict = Depends(_settings_body)):
    """Take one value that the first start couldn't import off the list."""
    line = body.get("line")
    if not isinstance(line, str) or not settings_store.left_out_of(line):
        raise HTTPException(400, "That isn't on the list.")
    _change_settings(request, lambda doc: doc, settles=[line])
    return {"ok": True}


@app.get("/settings/device")
def settings_device(name: str = ""):
    """What the page's editor says about a device name, and its ports."""
    conn = _conn()
    try:
        db.init(conn)
        return settings_view.lookup(conn, name)
    finally:
        conn.close()


@app.post("/settings/import")
def settings_import(request: Request, body: dict = Depends(_settings_body)):
    """Import the picked differences between the settings file and the
    database (ADR-0005 rule 1). Each pick names one exact difference, so a
    file or a setting that changed since the page was drawn is refused."""
    picks = body.get("picks")
    if not isinstance(picks, list) or not picks or not all(isinstance(p, str) for p in picks):
        raise HTTPException(400, "Select at least one entry to import.")
    env = environment()

    def edit(doc: dict) -> dict:
        file = settings_store.site_file(env)
        want = settings_store.with_file(doc, file or {})
        offered = {c.id: c for c in settings_store.diff(doc, want)}
        if file is None or any(p not in offered for p in picks):
            raise HTTPException(409, "The file or the settings changed since you opened "
                                     "this page. Reload it, and then select again.")
        if (any(offered[p].setting in LOGIN_SETTINGS for p in picks)
                and not _signed_in(request, load_settings(read_db=False))):
            raise HTTPException(403, f"Nothing was imported. {LOGINS_TAKE_SIGN_IN}")
        return settings_store.merge(doc, want, [offered[p] for p in picks])

    try:
        # someone who may edit sources may import them, under the same rules:
        # no credential comes with the file
        changes = (_change_settings(request, lambda doc, saved: (edit(doc), {}),
                                    change=settings_store.change_sources)
                   if sources.editable(env) else _change_settings(request, edit))
    except settings_store.NeedsCredential as e:
        raise HTTPException(409, f"Nothing was imported. The file changes where patchbay sends "
                                 f"the saved credential for {sources.title(e.source)}, or "
                                 "how it checks the server. Make that change under Data sources, "
                                 "and enter the credential there.")
    return {"ok": True, "imported": len(changes)}


@app.get("/settings/export/settings.toml")
def settings_export():
    """The settings file as a download (#541): the text that the Settings
    file page previews, from the same function, so the same redaction. Behind
    the sign-in gate like the page; GET only, and never cached."""
    env = environment()
    conn = None
    try:
        conn = _conn()
        db.init(conn)
        stored = settings_store.read(conn)
        doc, _notes = settings_store.effective(stored, env)
        if not stored.seeded and _settings_file_view(conn, doc, env)["errors"]:
            raise HTTPException(409, "Export unavailable: fix the settings file first.")
        text = settings_store.to_toml(doc)
    except (sqlite3.Error, settings_store.DeclarationReadError):
        raise HTTPException(503, "patchbay couldn't read the settings.",
                            headers={"Retry-After": "5"})
    finally:
        if conn is not None:
            conn.close()
    return Response(text, media_type="application/toml; charset=utf-8", headers={
        "Content-Disposition": 'attachment; filename="settings.toml"',
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@app.get("/settings/{slug}", response_class=HTMLResponse)
def settings_section(request: Request, slug: str):
    """One section of Settings (#447). Registered after every other route
    under /settings, so that none of theirs reads as a section. A link that
    opens an entry of a setting on another section goes there."""
    section = settings_nav.BY_SLUG.get(slug)
    if section is None:
        raise HTTPException(404, "Settings has no such section.")
    asked = settings_view.asked(request.query_params)
    if asked and asked["setting"] not in section.tables:
        return _see(f"/settings/{settings_nav.setting_section(asked['setting']).slug}"
                    f"?{request.url.query}")
    view = _settings_view(request, "section", section)
    if section.slug == "devices":
        _look_up_neighbors(view)
    return templates.TemplateResponse(request, "settings_section.html", view)


def _look_up_neighbors(view: dict) -> None:
    """Ask DNS for the neighbors' addresses (#673), on the two pages that list
    them, and only for someone who can add one: never from the map, which
    reads the same list."""
    if view.get("device_list", {}).get("editable"):
        neighbors.look_up(view["neighbor_list"])


# one operator action at a time: repeated clicks (or a scripted hammering)
# must not stack full poll cycles onto the threadpool and the SQLite file
import threading

_ops_lock = threading.Lock()


def _run_poll(source: str | None = None) -> list[str]:
    """One poll cycle on request, what /ops/poll and the setup wizard's
    **Poll now** (#457) run: raises 409 when an action or a poll is running."""
    from contextlib import ExitStack

    from . import poll
    from .collectors import available

    settings = load_settings()
    collectors = available(settings)
    if source:
        collectors = {n: c for n, c in collectors.items() if n == source}
        if not collectors:
            raise HTTPException(404, f"unknown or unconfigured source: {source}")
    if not _ops_lock.acquire(blocking=False):
        raise HTTPException(409, "an ops action is already running — wait for it")
    report = poll.Report()
    owner = db.lease_owner("web")
    heartbeat = ExitStack()
    claimed = False
    conn = _conn()
    try:
        db.init(conn)
        # _ops_lock covers this process; the lease covers the scheduled
        # poller too, a separate process (#109). Answer now rather than
        # hold the request open for a poll that is already running.
        answer = db.claim_poll_lease(conn, owner)
        if answer == db.LEASE_HELD:
            raise HTTPException(409, "a poll is already running — wait for it")
        if answer == db.LEASE_BUSY:
            raise HTTPException(503, BUSY_TEXT, headers={"Retry-After": "5"})
        claimed = True
        heartbeat.enter_context(db.lease_heartbeat(settings.db_path, owner))
        settings = poll.current_settings(conn, report, settings_store.WEB)
        # a source changed since the request came in
        collectors = {n: c for n, c in available(settings).items() if not source or n == source}
        # the same cycle `patchbay poll` runs (#206)
        cycle = poll.run_cycle(conn, settings, collectors, report,
                               configured=list(available(settings)),
                               full=not source, service=settings_store.WEB, asked=True)
    finally:
        try:
            heartbeat.close()
            if claimed:   # never wait on the write lock for a lease not ours
                db.release_poll_lease(conn, owner)
        finally:
            conn.close()
            _ops_lock.release()
    if not cycle.ran:
        return report.lines
    # after commit: a receiver never holds the database or the lock
    poll.deliver(settings, cycle.notes, report)
    _save_last_poll(report.lines, cycle.started)   # now with the dispatch and snapshot lines
    return report.lines


@app.post("/ops/poll")
def ops_poll(source: str | None = None):
    return {"lines": _run_poll(source)}


@app.post("/ops/update-check")
def ops_update_check():
    """**Check now** on Ops: ask GitHub for the latest release, at most once a
    minute (a repeat answers from the stored check). 409 when the check is off."""
    try:
        return {"lines": update_check.check_now(load_settings())}
    except update_check.Refused as e:
        raise HTTPException(409, str(e))
    except sqlite3.Error:
        raise HTTPException(503, BUSY_TEXT, headers={"Retry-After": "5"})


def _save_last_poll(lines: list[str], started: float | None = None) -> None:
    conn = _conn()
    try:
        db.save_last_poll(conn, lines, started)
        conn.commit()
    except sqlite3.Error:
        pass   # the response still carries every line
    finally:
        conn.close()


@app.post("/ops/rediscover")
def ops_rediscover():
    """Queue a LibreNMS rediscovery for every device it monitors — the slow
    evidence (FDB snapshots, xDP neighbor tables) refreshes on discovery,
    not on the 5-minute poll."""
    from urllib.parse import quote

    settings = load_settings()
    if "librenms" in settings.unusable:
        raise HTTPException(409, "patchbay can't read the saved credential for LibreNMS: "
                                 "enter it again on Settings")
    if not (settings.librenms_url and settings.librenms_token):
        raise HTTPException(404, "librenms not configured")
    if not _ops_lock.acquire(blocking=False):
        raise HTTPException(409, "an ops action is already running — wait for it")
    lines = []
    try:
        with limits.page_client(settings, "librenms", timeout=30,
                                headers={"X-Auth-Token": settings.librenms_token}) as client:
            base = settings.librenms_url.rstrip("/")
            # LibreNMS down, or refusing the token, is a clear 502 for the
            # Ops pane, not a bare 500 it can't parse (#207)
            try:
                r = client.get(f"{base}/api/v0/devices")
                r.raise_for_status()
            except httpx.HTTPStatusError as e:
                raise HTTPException(
                    502, f"librenms answered HTTP {e.response.status_code} "
                         "to the device listing — check the URL and token")
            except httpx.HTTPError as e:
                raise HTTPException(
                    502, f"librenms unreachable: {type(e).__name__}")
            try:
                body = r.json()
            except ValueError:
                raise HTTPException(502, "librenms answered with non-JSON — proxy or auth issue?")
            devs = body.get("devices") if isinstance(body, dict) else None
            if not isinstance(devs, list):
                raise HTTPException(502, "librenms answered without a devices list")
            for d in devs:
                h = d.get("hostname") if isinstance(d, dict) else None
                if not h:
                    continue
                try:
                    r = client.get(f"{base}/api/v0/devices/{quote(str(h), safe='')}/discover")
                    ok = r.status_code == 200
                    lines.append(f"[{'ok' if ok else 'fail'}] {h}: " + (
                        "rediscovery queued" if ok
                        else sources.hide(r.text, settings, "librenms")[:80]))
                except httpx.HTTPError as e:  # one device must not abort the rest
                    lines.append(f"[fail] {h}: {type(e).__name__}")
    except sources.BadCA as e:
        raise HTTPException(502, str(e))
    finally:
        _ops_lock.release()
    return {"lines": lines}


# --- LibreNMS pins (#309): Sync all, a device's Sync, and Don't pin ---------------

def _pin_request(body) -> tuple[int | None, list]:
    """A Sync request's device (None: Sync all) and the changes it confirms."""
    if not isinstance(body, dict):
        raise HTTPException(400, "Nothing was written: the request isn't one Ops sends.")
    device_id, changes = body.get("device_id"), body.get("changes", [])
    if device_id is not None and (not isinstance(device_id, int) or isinstance(device_id, bool)):
        raise HTTPException(400, "Nothing was written: no such device.")
    if not isinstance(changes, list) or not all(isinstance(c, dict) for c in changes):
        raise HTTPException(400, "Nothing was written: the request isn't one Ops sends.")
    return device_id, changes


def _pins_open(settings) -> None:
    """A Sync is refused while the mode is off, as for every write."""
    if settings.librenms_pin_ips not in pins.WRITING:
        raise HTTPException(409, "Pin LibreNMS devices to their DNS addresses is off on "
                                 "Settings, so patchbay writes nothing to LibreNMS.")
    if "librenms" in settings.unusable:
        raise HTTPException(409, "patchbay can't read the saved credential for LibreNMS: "
                                 "enter it again on Settings")
    if not (settings.librenms_url and settings.librenms_token):
        raise HTTPException(404, "librenms not configured")


@app.post("/ops/pins/plan")
def ops_pins_plan(body: Any = Body(None)):
    """What a Sync would write, read live from LibreNMS and DNS: shown for
    you to confirm, and nothing written."""
    from . import pin_ips

    device_id, _ = _pin_request(body)
    settings = load_settings()
    _pins_open(settings)
    if not _ops_lock.acquire(blocking=False):
        raise HTTPException(409, "an ops action is already running — wait for it")
    try:
        devices = pin_ips.librenms_devices(settings)
        conn = _conn()
        try:
            db.init(conn)
            _, chosen = pin_ips.sync_plan(conn, settings, devices, device_id)
        finally:
            conn.close()
    except pin_ips.Unavailable as e:
        raise HTTPException(502, sources.hide(str(e), settings, "librenms"))
    finally:
        _ops_lock.release()
    return {"changes": [pin_ips.change(r) for r in chosen]}


@app.post("/ops/pins/sync")
def ops_pins_sync(body: Any = Body(None)):
    """Write the changes you confirmed that still hold: the same device,
    override, and DNS address, read live again. Sync all never replaces an
    operator's override; a device's own Sync does, and the pin becomes
    patchbay's. Holds the poll lease, so a poll's pin step never runs
    beside it."""
    from contextlib import ExitStack

    from . import pin_ips

    device_id, confirmed = _pin_request(body)
    wanted = {(c.get("device_id"), c.get("from"), c.get("to")) for c in confirmed}
    settings = load_settings()
    _pins_open(settings)
    if not _ops_lock.acquire(blocking=False):
        raise HTTPException(409, "an ops action is already running — wait for it")
    owner = db.lease_owner("web")
    heartbeat = ExitStack()
    claimed = False
    conn = _conn()
    try:
        db.init(conn)
        answer = db.claim_poll_lease(conn, owner)
        if answer == db.LEASE_HELD:
            raise HTTPException(409, "a poll is running — wait for it, then sync")
        if answer == db.LEASE_BUSY:
            raise HTTPException(503, BUSY_TEXT, headers={"Retry-After": "5"})
        claimed = True
        heartbeat.enter_context(db.lease_heartbeat(settings.db_path, owner))
        try:
            devices = pin_ips.librenms_devices(settings)
            rows, chosen = pin_ips.sync_plan(conn, settings, devices, device_id)
            todo = [r for r in chosen
                    if (r.device_id, r.override, r.target) in wanted]
            results = pin_ips.sync(conn, settings, rows, todo)
        except pin_ips.Unavailable as e:
            raise HTTPException(502, sources.hide(str(e), settings, "librenms"))
    finally:
        try:
            heartbeat.close()
            if claimed:
                db.release_poll_lease(conn, owner)
        finally:
            conn.close()
            _ops_lock.release()
    lines = []
    for r in results:
        if r.skipped:
            lines.append(f"[skip] {r.row.hostname}: marked Don't pin")
        elif r.ok:
            lines.append(f"[ok]   {r.row.hostname}: overwrite_ip set to {r.row.target}")
        else:
            lines.append(f"[fail] {r.row.hostname}: {r.why}")
    stale = len(wanted) - len(todo)
    if stale:
        lines.append(f"[skip] {stale} changed since you confirmed: nothing written for "
                     f"{'it' if stale == 1 else 'them'}. Sync again to see them.")
    return {"lines": lines or ["Nothing to write."]}


@app.post("/ops/review/dismiss")
def ops_review_dismiss(body: Any = Body(None)):
    """Dismiss a review item for good. An item that waits for a choice stays
    until you choose. Writes only to patchbay's own database."""
    item_id = body.get("id") if isinstance(body, dict) else None
    if not isinstance(item_id, int) or isinstance(item_id, bool):
        raise HTTPException(400, "Nothing was saved: the request isn't one Ops sends.")
    conn = _conn()
    try:
        db.init(conn)
        if not review.dismiss(conn, item_id):
            raise HTTPException(409, "That item is already dismissed, is gone, or waits for "
                                     "a choice.")
        conn.commit()
    finally:
        conn.close()
    return {"lines": ["Dismissed."]}


@app.post("/ops/review/choose")
def ops_review_choose(request: Request, body: Any = Body(None)):
    """Answer a review item that waits for a choice: the behavior it holds
    back starts. Writes only to patchbay's own database."""
    item_id = body.get("id") if isinstance(body, dict) else None
    option = body.get("option") if isinstance(body, dict) else None
    if (not isinstance(item_id, int) or isinstance(item_id, bool)
            or not isinstance(option, str) or len(option) > 100):
        raise HTTPException(400, "Nothing was saved: the request isn't one Ops sends.")
    conn = _conn()
    try:
        db.init(conn)
        item = review.get(conn, item_id)
        if (item and item["choice"] == scheduled_backup.CHOICE and item["dismissed"] is None
                and option in ("on", "off")):
            # the answer is the setting, so Settings shows what the poller does.
            # Written first, on its own connection: a setting that fails leaves
            # the item open to answer again, and answering twice is harmless.
            _change_settings(request, lambda doc: {**doc, "backup_schedule": option == "on"})
        source = managed.choice_source(item["choice"] if item else None)
        if (source and item["dismissed"] is None and option == managed.SWITCH):
            _switch_to_managed(request, source)
        name = review.choose(conn, item_id, option)
        if name is None:
            raise HTTPException(409, "That choice isn't open: the item is closed, is gone, "
                                     "or doesn't offer that option.")
        conn.commit()
    finally:
        conn.close()
    return {"lines": [f"Saved: {option}."]}


def _switch_to_managed(request: Request, name: str) -> None:
    """Remove a source entry that points at a built-in engine, so patchbay
    reads the engine from the link volume. Written first, like the backup
    choice: a refusal leaves the item open. An entry that is already gone is
    what the operator asked for."""
    _source_editor()
    if name == "librenms":      # never trade a working entry for an engine patchbay can't read
        try:
            managed.read_link()
        except managed.LinkProblem as e:
            raise HTTPException(409, f"Nothing was changed: {e}.")

    def edit(doc, saved):
        entry = next((e for e in doc.get("sources", ()) if e["source"] == name), None)
        if entry is None:
            return doc, {}
        if not managed.points_at_built_in(name, entry["address"]):
            raise settings_view.Refused("That source changed and no longer points at the "
                                        "built-in engine, so it stays.", stale=True)
        return source_view.remove(doc, saved, name, source_view.source_id(entry, saved))

    _edit_settings(request, edit, change=settings_store.change_sources)


@app.post("/ops/pins/dont-pin")
def ops_pins_dont_pin(body: Any = Body(None)):
    """Mark a LibreNMS device Don't pin, or clear it: patchbay never writes
    to a marked device, in any mode or Sync. Changes nothing in LibreNMS."""
    if not isinstance(body, dict):
        raise HTTPException(400, "Nothing was saved: the request isn't one Ops sends.")
    device_id, hostname, on = body.get("device_id"), body.get("hostname"), body.get("on")
    if (not isinstance(device_id, int) or isinstance(device_id, bool)
            or not isinstance(hostname, str) or not hostname or len(hostname) > 300
            or not isinstance(on, bool)):
        raise HTTPException(400, "Nothing was saved: the request isn't one Ops sends.")
    conn = _conn()
    try:
        db.init(conn)
        pins.set_dont_pin(conn, device_id, hostname, on)
        conn.commit()
    finally:
        conn.close()
    return {"lines": [f"{hostname}: {'marked' if on else 'no longer'} Don't pin"]}


# --- LibreNMS graph proxy (phase 4.5): the token stays server-side, so ------
# --- LibreNMS itself never needs to be visited or exposed --------------------

GRAPH_IMAGES = {"image/svg+xml", "image/png", "image/gif", "image/jpeg", "image/webp"}
GRAPH_TYPES = {"port_bits", "port_upkts", "port_errors"}
DEVICE_GRAPH_TYPES = {"device_processor", "device_mempool",
                      "device_storage", "device_temperature"}

# LibreNMS hardcodes the classic RRD palette regardless of the colours=
# scheme, and ignores grid-color overrides. The graphs are SVG, so the proxy
# recolors on the way through: In = teal, Out = hypervisor blue — one tone
# per direction so the plot and its legend square match exactly — the 95th-
# percentile line goes amber (so grey grid can't bury it), and rrdtool's
# red major grid joins the theme's greys.
# all three rrd slots per series (pale area, mid line, dark border) map to
# ONE tone: the legend square is painted with the dark slot, so anything
# less makes the legend disagree with the plot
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

    def sub(m: "re.Match[str]") -> str:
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


class GraphSourceError(Exception):
    """LibreNMS could not be reached or answered unusably (connection error,
    timeout, undecodable body, redirect loop). Distinct
    from "no such graph" (None) so a caller can stop asking and say why."""


def fetch_graph_image(settings, device: str, iface: str | None, gtype: str,
                      hours: int = 24, w: int = 700,
                      timeout: float | httpx.Timeout = 20,
                      ) -> tuple[bytes | str, str] | None:
    """(body, content-type) for a LibreNMS-rendered graph, recolored to the
    patchbay palette. None when LibreNMS is unconfigured or has no such graph;
    GraphSourceError when it is configured but unreachable.
    Shared by the /graph proxy and the snapshot generator."""
    try:
        return _fetch_graph_image(settings, device, iface, gtype, hours, w, timeout)
    except (httpx.RequestError, sources.BadCA) as e:    # connect/read/timeout, decoding, redirects
        raise GraphSourceError(type(e).__name__) from e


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
    from .normalize import canonical_name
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


def _fetch_graph_image(settings, device, iface, gtype, hours, w, timeout):
    if not (settings.librenms_url and settings.librenms_token):
        return None
    conn = _conn()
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
    from urllib.parse import quote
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


@app.get("/graph")
@waits_for_source
def graph(device: str, iface: str | None = None, gtype: str = "port_bits",
          hours: int = 24, w: int = 700):
    if iface is None:
        if gtype not in DEVICE_GRAPH_TYPES:
            raise HTTPException(400, f"device graph type must be one of {sorted(DEVICE_GRAPH_TYPES)}")
    elif gtype not in GRAPH_TYPES:
        raise HTTPException(400, f"graph type must be one of {sorted(GRAPH_TYPES)}")
    settings = load_settings()
    try:
        got = fetch_graph_image(settings, device, iface, gtype, hours, w)
    except GraphSourceError:
        raise HTTPException(502, "LibreNMS is unreachable")
    if got is None:
        raise HTTPException(404, "no graph for this port")
    body, ctype = got
    # an SVG can carry a script. An <img> never runs it, but someone can open
    # this URL, and patchbay's own pages take credentials
    return Response(body, media_type=ctype, headers={
        "Cache-Control": "max-age=120", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'; "
                                   "frame-ancestors 'none'"})


# --- config history: built in config_view, shared with the MCP config
# tools (ADR-0004). The Oxidized client stays a name here, the seam the
# page and snapshot tests patch; the snapshot reads _ox_client and _ox_nodes.

_ox_client = config_view.ox_client
_ox_nodes = config_view.ox_nodes
_db_config_devices = config_view.held_devices


OXIDIZED_LOCKED = ("patchbay can't read the saved credential for Oxidized. Enter it again on "
                   "Settings, or put the right key file back.")


def _no_oxidized(settings) -> str:
    return (OXIDIZED_LOCKED if "oxidized" in settings.unusable
            else "Oxidized isn't set up as a data source")


@app.get("/configs", response_class=HTMLResponse)
@waits_for_source
def configs(request: Request):
    settings = load_settings()
    error, problems, skipped, history_cut, waits = None, [], [], None, None
    conn = _conn()
    try:
        db.init(conn)
        held = config_view.held_overview(conn)
        unread = {u["node"]: u for u in config_view.unread_nodes(conn)}
        # how each device of the managed engine stands, and where to fix it (#682)
        states = backup_state.read(conn, environment(), settings) or {}
    finally:
        conn.close()
    nodes, entries = held["nodes"], held["entries"]
    if not settings.declarations_readable:
        error = "patchbay can't read its settings. Reload this page to try again."
    elif "oxidized" in settings.unusable:
        error = OXIDIZED_LOCKED
    elif not settings.oxidized_url and not nodes:
        error = "unconfigured"
    elif settings.oxidized_url:
        ox = config_view.oxidized_overview(
            settings, held["canon"], connect=_ox_client,
            held={n["name"] for n in nodes}, unread=unread)
        nodes += [{**n, "state": states.get(n["name"])} for n in ox["nodes"]]
        entries += ox["entries"]
        problems, skipped = ox["problems"], ox["skipped"]
        history_cut = ox["cut"]
        if ox["error"] is not None:
            # an engine that only waits for a login isn't unreachable (#672)
            conn = _conn()
            try:
                waits = config_backup.waiting_for(conn, environment(), settings, ox["error"])
            finally:
                conn.close()
        if ox["error"] is not None and not waits:
            error = sources.hide(str(ox["error"]), settings, "oxidized")  # httpx errors echo the full URL
    entries, truncated = config_view.merged_timeline(entries)
    devices = config_view.device_rows(nodes, held["canon"])
    return templates.TemplateResponse(request, "configs.html", {
        "devices": devices, "error": error,
        "histories": config_view.name_histories(entries, devices),
        # the managed engine's files have no address to name (#357)
        "oxidized_url": ("" if config_backup.reads_repo(settings)
                         else sources.split_login(settings.oxidized_url or "")[0]),
        "entries": entries, "problems": problems, "skipped": skipped,
        "truncated": truncated, "keep_text": _config_keep_text(settings),
        "budget": config_view.OX_TIMELINE_BUDGET,
        "history_cut": history_cut, "waits": waits,
    })


def _pager_base(node: str, want, prev, src=None) -> str:
    """Pager link prefix that keeps an open view/diff while paging."""
    q = {k: v for k, v in (("src", src), ("v", want), ("prev", prev)) if v}
    return f"/configs/{quote(node, safe='')}?" + (urlencode(q) + "&" if q else "")


@app.get("/configs/{node}", response_class=HTMLResponse)
@waits_for_source
def config_node(request: Request, node: str):
    """One node's config history. A name can have two: the revisions
    patchbay stores, and Oxidized backups (#166). The stored one opens by
    default; ?src=oxidized opens Oxidized's, and ?src=patchbay pins the
    stored one. Otherwise a ?v= revision patchbay can't hold (stored ids
    are whole numbers, Oxidized's commit ids hex) resolves against
    Oxidized, the way config_diff resolves (device, revision), so one
    revision id opens the same version in both."""
    settings = load_settings()
    want = request.query_params.get("v")        # oid to view ("current" = live)
    prev = request.query_params.get("prev")     # older oid => show a diff
    src = request.query_params.get("src")       # patchbay | oxidized | None

    # patchbay-held history resolves first — it's local and cheap
    conn = _conn()
    try:
        db.init(conn)
        label = config_view.canonical_label(node, config_view.canon_names(conn))
        held = config_view.held_node(conn, node, want, prev)
    finally:
        conn.close()
    ox = None
    also: bool | None = False    # Oxidized lists the node too; None = no answer
    asked = False                # whether Oxidized was already asked
    missing = None               # (revision, why) when a lookup found nothing
    if held is not None and settings.oxidized_url:
        lookup = (src != "patchbay" and bool(want) and want != "current"
                  and not want.isdigit())
        if src == "oxidized" or lookup:
            asked = True
            try:
                ox = config_view.oxidized_node(
                    settings, node, want, prev, connect=_ox_client,
                    timeout=None if src == "oxidized" else config_view.OX_LISTS_TIMEOUT)
                also = True if ox["listed"] else None
            except config_view.UnknownNode:
                if src == "oxidized":
                    raise HTTPException(404, f"unknown oxidized node: {node}")
            # a revision neither history holds stays on the stored one
            if src != "oxidized" and (ox is None or ox["text"] is None
                                      and ox["diff_lines"] is None):
                missing = (want[:10], "Oxidized gave no answer"
                           if ox is not None and ox["error"] is not None
                           else "neither the stored history nor Oxidized has it")
                ox = None
    if held is not None and ox is None:
        if src == "oxidized":
            raise HTTPException(503, _no_oxidized(settings))
        # say whether Oxidized has this node too: its versions are a click away
        if settings.oxidized_url and not asked:
            also = config_view.ox_lists(settings, node, connect=_ox_client)
        oids = {v["oid"] for v in held["versions"]}
        shown = held["want"] if held["want"] in oids else None
        pager = _paginate(held["versions"], request.query_params.get("page"))
        return templates.TemplateResponse(request, "confignode.html", {
            "node": node, "label": label, "versions": pager["items"],
            "pager": pager,
            # paging keeps what's open, and drops a revision that isn't here
            "pager_base": _pager_base(node, shown, prev if shown and prev in oids
                                      else None,
                                      "patchbay" if src == "patchbay" else None),
            "text": held["text"],
            "diff_lines": held["diff_lines"], "want": held["want"], "prev": prev,
            # stored text is scrubbed on the way to the page too (#182)
            "redacted": held["redacted"], "redacted_prev": held["redacted_prev"],
            "error": None, "db_held": True, "source": "patchbay",
            "other_source": also, "ox_links": False, "missing": missing,
        })

    if ox is None:
        if not settings.oxidized_url:
            raise HTTPException(503, _no_oxidized(settings))
        try:
            ox = config_view.oxidized_node(settings, node, want, prev, connect=_ox_client)
        except config_view.UnknownNode:
            raise HTTPException(404, f"unknown oxidized node: {node}")
    both = held is not None
    error = None if ox["error"] is None else sources.hide(str(ox["error"]), settings, "oxidized")
    pager = _paginate(ox["versions"], request.query_params.get("page"))
    return templates.TemplateResponse(request, "confignode.html", {
        "node": node, "label": label, "versions": pager["items"],
        "pager": pager,
        "pager_base": _pager_base(node, want, prev, "oxidized" if both else None),
        "text": ox["text"],
        "diff_lines": ox["diff_lines"], "want": want, "prev": prev, "error": error,
        # Oxidized text is scrubbed on the way to the page (#179)
        "redacted": ox["redacted"], "redacted_prev": ox["redacted_prev"],
        "source": "oxidized", "other_source": both,
        # every link on the page keeps to Oxidized's history
        "ox_links": both,
        "history_cut": ox["cut"],
    })


# --- aggregate views (issue #26): every list is per-device on its own page;
# these answer "show me every up port / active client / running guest"
# without a device-by-device tour. Filtered state lives in the URL
# (?state=all), consistent with the map. Row cells come from the same
# _ui.html macros the per-device tables use, so the two cannot drift.

def _qs(hide_down: bool, hide_unseen: bool, **extra: str) -> str:
    """The query string that carries the port filters (#500) along a link."""
    q = {**extra, **{k: "1" for k, v in (("hide_down", hide_down),
                                         ("hide_unseen", hide_unseen)) if v}}
    return "?" + urlencode(q) if q else ""


@app.get("/ports", response_class=HTMLResponse)
def all_ports(request: Request, state: str | None = None,
              hide_down: str | None = None, hide_unseen: str | None = None):
    show_all = state == "all"
    hide_down, hide_unseen = hide_down == "1", hide_unseen == "1"
    conn = _conn()
    try:
        db.init(conn)
        settings = load_settings()
        groups, n_total, n_up, n_listed, n_view = [], 0, 0, 0, 0
        can_down = can_unseen = False
        roles = OVERVIEW_ROLES["fabric"]      # what the Overview counts too (#618)
        for d in conn.execute(
                f"SELECT * FROM devices WHERE role IN ({','.join('?' * len(roles))}) "
                "ORDER BY name", roles):
            ports = [p for p in conn.execute(
                "SELECT * FROM interfaces WHERE device_id = ? ORDER BY ifindex, name",
                (d["id"],)) if port_kind(p["name"]) == "physical"]
            n_total += len(ports)
            # ports no source has reported lately (#485): their status is
            # their last, so none counts as up
            stale = {p["name"] for p in ports if device_view.port_stale(p)}
            up = [p for p in ports if p["oper_status"] == "up" and p["name"] not in stale]
            n_up += len(up)
            shown = ports if show_all else up
            n_view += len(shown)
            # a filter is worth offering only if it takes a port out of this view
            can_down = can_down or any(device_view.port_filtered(p, True, False) for p in shown)
            can_unseen = can_unseen or any(device_view.port_filtered(p, False, True) for p in shown)
            shown = [p for p in shown if not device_view.port_filtered(
                p, hide_down, hide_unseen)]
            n_listed += len(shown)
            if not shown:
                continue
            pv, pr = device_view.port_vlan_views(conn, d["name"], shown)
            eps = {r["interface"]: r["n"] for r in conn.execute(
                "SELECT interface, COUNT(*) AS n FROM endpoints "
                "WHERE device = ? GROUP BY interface", (d["name"],))}
            groups.append({
                "dev": d["name"], "ports": shown, "pv": pv, "pr": pr,
                "eps": eps, "stale": stale,
                "caps": {i: c for (dv, i), c in settings.capacities.items()
                         if dv == d["name"]},
            })
        return templates.TemplateResponse(request, "allports.html", {
            "groups": groups, "show_all": show_all,
            "n_total": n_total, "n_up": n_up, "n_listed": n_listed, "n_view": n_view,
            # the heading's count against the ports that the view lists
            "port_filtered": n_listed != n_view,
            "state_chips": [
                {"label": f"up ({n_up})", "on": not show_all,
                 "href": "/ports" + _qs(hide_down, hide_unseen)},
                {"label": f"all ({n_total})", "on": show_all,
                 "href": "/ports" + _qs(hide_down, hide_unseen, state="all")}],
            "filter_chips": device_view.port_filter_chips(
                "/ports", {"state": "all"} if show_all else {},
                hide_down, hide_unseen,
                offer={k for k, can in (("hide_down", can_down),
                                        ("hide_unseen", can_unseen)) if can}),
        })
    finally:
        conn.close()


@app.get("/clients", response_class=HTMLResponse)
def all_clients(request: Request, state: str | None = None):
    show_all = state == "all"
    conn = _conn()
    try:
        db.init(conn)
        ap_names = [r["name"] for r in conn.execute(
            "SELECT name FROM devices WHERE role = 'ap' ORDER BY name")]
        rows, n_total, n_active = [], 0, 0
        others = db.wifi_off_aps(conn)      # a gateway with Wi-Fi in it (#686)
        if ap_names or others:
            marks = ",".join("?" * len(ap_names))
            marks_other = ",".join("?" * len(others))
            now = db.now()
            for e in conn.execute(
                    f"SELECT * FROM endpoints WHERE device IN ({marks}) "
                    f"OR mac IN ({marks_other}) ORDER BY device, hostname",
                    (*ap_names, *others)):
                n_total += 1
                # active = seen within the same freshness window the top bar
                # applies to sources; a departed client's row lingers with an
                # aging last_seen until evidence retirement catches it
                mins = (now - e["last_seen"]) / 60 if e["last_seen"] else None
                active = mins is not None and mins <= STALE_MIN
                n_active += active
                if show_all or active:
                    rows.append({"e": e, "mins": mins, "active": active})
        return templates.TemplateResponse(request, "allclients.html", {
            "rows": rows, "show_all": show_all,
            "n_total": n_total, "n_active": n_active,
            # every address of each client, behind its "+N" (#579)
            "addrs": addresses.for_endpoints(conn, [r["e"] for r in rows]),
        })
    finally:
        conn.close()


@app.get("/guests", response_class=HTMLResponse)
def all_guests(request: Request, state: str | None = None):
    show_all = state == "all"
    conn = _conn()
    try:
        db.init(conn)
        # everything with a parent — including guests whose role got promoted
        # (a virtualized firewall is still a VM here), same rule the Overview
        # fold-in applies — and a VM whose host nobody reported. The rail
        # counts a promoted one as a device (#567), so the page names those.
        guests = conn.execute(
            "SELECT * FROM devices WHERE (parent IS NOT NULL OR role = 'vm') "
            "AND role IS NOT 'unmanaged-switch' "
            "ORDER BY parent IS NULL, parent, status != 'up', name").fetchall()
        n_total = len(guests)
        n_running = sum(1 for g in guests if g["status"] == "up")
        shown = guests if show_all else [g for g in guests if g["status"] == "up"]
        return templates.TemplateResponse(request, "allguests.html", {
            "guests": shown, "show_all": show_all,
            # every address of each guest, behind its "+N" (#579)
            "addrs": addresses.for_guests(conn, shown),
            "n_total": n_total, "n_running": n_running,
            "as_devices": [g["name"] for g in shown if g["role"] in DEVICE_ROLES],
        })
    finally:
        conn.close()


def _map_name(conn: sqlite3.Connection, settings, d) -> str | None:
    """What the topology calls a device, or None if it doesn't draw it (#697): one
    with no role is there only as a wired host, and a guest seldom is."""
    if d["role"] in TOPO_ROLES:
        return d["name"]
    graph = build_topology_graph(conn, settings, peaks=False, neighbors_too=False)
    return next((n["name"] for n in graph["nodes"] if n["role"] == "host"
                 and n["name"].lower() == d["name"].lower()), None)


@app.get("/device/{name:path}", response_class=HTMLResponse)
def device(request: Request, name: str):
    # :path converter — inferred switch names embed interface names ("1/0/8")
    conn = _conn()
    try:
        db.init(conn)  # a fresh DB must 404 cleanly, not "no such table"
        settings = load_settings()
        qp = request.query_params
        hide_down, hide_unseen = qp.get("hide_down") == "1", qp.get("hide_unseen") == "1"
        show_all = qp.get("all") == "1"
        page = device_view.device_page(conn, name, settings.capacities,
                                       show_all=show_all)
        if page is None:
            canonical = device_view.alias_target(conn, name)
            if canonical:
                from fastapi.responses import RedirectResponse
                # keep ?all=1: any spelling of the name now redirects
                query = request.url.query
                return RedirectResponse(f"/device/{quote(canonical, safe='')}"
                                        + (f"?{query}" if query else ""))
            raise HTTPException(404, f"unknown device: {name}")
        links = shortcuts.for_page(conn, environment())
        spares = spare_ports.for_device(conn, page, settings)
        page = device_view.filter_page_ports(page, hide_down, hide_unseen)
        here = "/device/" + quote(page["d"]["name"], safe="")
        return templates.TemplateResponse(request, "device.html", {
            **page, "shortcuts": links and links.device(page), "tunnel_labels": TUNNEL_TYPE_LABEL, "now": db.now(),
            "map_name": _map_name(conn, settings, page["d"]),
            "no_page": device_view.without_page(
                conn, (x[end] for x in page["links"] for end in ("a_device", "b_device"))),
            "spares": spares, "link_label": link_sources.read(conn).label,
            "filter_chips": device_view.port_filter_chips(
                here, {"all": "1"} if show_all else {}, hide_down, hide_unseen),
            # relative: the query string alone, on whichever path got here
            "idle_href": _qs(hide_down, hide_unseen, all="1"),
            "idle_off_href": _qs(hide_down, hide_unseen) or "?",
        })
    finally:
        conn.close()
