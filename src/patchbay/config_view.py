"""What the /configs pages show, built without a web framework.

Config history has two sources. patchbay holds the revisions that a
collector stores (#23): the opnsense one pulls config.xml over the device
API, and a plugin can store any device's config (db.save_config, #643). Both
are redacted before they reach `config_revisions`. Oxidized holds
everything else, and patchbay proxies it live: its configs are never
stored here. Both merge into one /configs timeline.

Oxidized is read through one interface with two sides (#357): `ApiReader`,
its web API, for an Oxidized that you run yourself and for a managed engine
with a hand-written config; and `config_repo.RepoReader`, the managed
engine's own files, when patchbay writes the engine's config, which turns
the web listener off (`config_backup.reads_repo`). Both answer in the web
API's shapes, so everything below reads either one the same way.

The pages and the MCP config tools (ADR-0004) read both through the
functions here, so the two can't disagree about which revisions exist or
which one a change came from. Every config text patchbay shows, on the
pages, in a snapshot, or in an MCP answer, from either history, comes out
of `shown_text`, so no surface can show text another would redact (#182).
Nothing here writes: callers that may migrate the database (`db.init`) do
so before calling in. An Oxidized call takes a `connect(settings)` that
returns a reader (or an `httpx.Client`, which `as_reader` wraps), so the
web module keeps the seam its tests patch.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import sqlite3
import threading
import time
from collections.abc import Callable
from typing import Any
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

from . import config_backup, config_repo, db, limits, source_kinds
from .config_repo import NoConfig, RepoProblem
from .snapshot import scrub_config
from .timefmt import local_time

# cross-device "what changed" timeline: entries across every node, per node,
# and a wall-clock budget so one slow oxidized instance can't hang the page
OX_TIMELINE_LIMIT, OX_TIMELINE_PER_NODE, OX_TIMELINE_BUDGET = 50, 20, 8.0


class UnknownNode(LookupError):
    """The node is in neither patchbay's history nor Oxidized's node list."""


# --- the one way config text is shown (#182) ---------------------------------

# Scrubbed texts, kept per (digest of the input, keep_stamps) so paging
# through a stored history with a view or diff open doesn't rescrub a large
# config.xml on every click. Keyed by content, so an entry can't outlive the
# text it was made from; the bound keeps memory flat.
SHOWN_MAX = 16
_shown: dict[tuple[str, bool], tuple[str, int]] = {}
_shown_lock = threading.Lock()


def shown_text(text: str, keep_stamps: bool = False) -> tuple[str, int]:
    """(text, redactions): config text as patchbay shows it. The /configs
    pages, snapshots, and the MCP config tools all show config text
    through this, for patchbay's stored history and Oxidized's
    alike, so they apply the same redaction. Capture redacts only
    secret-bearing XML elements (to keyed stamps); this adds the
    scrubber's line rules, such as URL credentials and vendor secret
    lines. `redactions` counts what this call redacted.

    `keep_stamps` keeps the stored history's keyed stamps, so a rotated
    secret still reads as a changed line: only for the /configs pages,
    which never leave the host. Text that leaves it, a snapshot or an MCP
    answer, gets the constant placeholder instead, and otherwise reads the
    same."""
    key = (hashlib.sha256(text.encode()).hexdigest(), keep_stamps)
    with _shown_lock:
        hit = _shown.get(key)
    if hit is not None:
        return hit
    out = scrub_config(text, keep_stamps=keep_stamps)
    with _shown_lock:
        _shown.pop(key, None)           # re-insert: oldest first, for eviction
        _shown[key] = out
        while len(_shown) > SHOWN_MAX:
            del _shown[next(iter(_shown))]
    return out


def forget_shown_texts() -> None:
    """Drop the cached scrubbed texts, so each test starts from none."""
    with _shown_lock:
        _shown.clear()


# --- Oxidized (live proxy: configs are never stored here) --------------------

class ApiReader:
    """Oxidized's web API, in the reader interface that `config_repo.RepoReader`
    shares: nodes, versions, a version's text, and the current text. Wraps an
    httpx client; `base` prefixes each path for a client without a base URL."""

    history_cut = None      # the web API lists the whole history

    def __init__(self, client: httpx.Client, base: str = ""):
        self.client = client
        self.base = base

    @property
    def timeout(self):
        return self.client.timeout

    @timeout.setter
    def timeout(self, value) -> None:
        self.client.timeout = value

    def __enter__(self) -> "ApiReader":
        self.client.__enter__()
        return self

    def __exit__(self, *exc):
        return self.client.__exit__(*exc)

    def nodes(self) -> list[dict]:
        r = self.client.get(f"{self.base}/nodes.json")
        r.raise_for_status()
        return r.json()

    def versions(self, node: str) -> list[dict]:
        r = self.client.get(f"{self.base}/node/version.json", params={"node_full": node})
        r.raise_for_status()
        return r.json() or []

    def version_text(self, node: str, v: dict, num: int) -> str:
        """oxidized-web's view endpoint has varied a little across releases,
        so accept any of the shapes it's known to emit."""
        r = self.client.get(f"{self.base}/node/version/view.json", params={
            "node": node, "group": "", "oid": v.get("oid", ""),
            "date": str(v.get("date", "")), "num": num,
        })
        r.raise_for_status()
        data = r.json()

        def clean(text: str) -> str:
            # oxidized-web list items arrive with their own trailing newlines, so
            # a plain "\n".join doubled every blank line (issue #12); CRLF bodies
            # produced the same doubling on the string-shaped branches
            return text.replace("\r\n", "\n")

        if isinstance(data, str):
            return clean(data)
        if isinstance(data, list):
            return clean("".join(x if str(x).endswith("\n") else f"{x}\n" for x in map(str, data)))
        if isinstance(data, dict):
            for k in ("output", "config", "data", "blob", "text"):
                if isinstance(data.get(k), str):
                    return clean(data[k])
        raise RuntimeError(f"unexpected version/view response shape: {type(data).__name__}")

    def current_text(self, node: str) -> str | None:
        """The live config: the body of a 200. Another answer raises for an
        error status and is None otherwise."""
        r = self.client.get(f"{self.base}/node/fetch/{node}")
        if r.status_code == 200:
            return r.text
        r.raise_for_status()
        return None


def as_reader(client) -> "ApiReader | config_repo.RepoReader":
    """A reader as is; an httpx client (the seam the tests patch) as an ApiReader."""
    if isinstance(client, (ApiReader, config_repo.RepoReader)):
        return client
    return ApiReader(client)


def ox_client(settings) -> "ApiReader | config_repo.RepoReader":
    """The reader for the pages and the MCP tools: the managed engine's files
    when patchbay writes its config, else the web API at OXIDIZED_URL."""
    if config_backup.reads_repo(settings):
        return config_repo.RepoReader(former=settings.former_names)
    return ApiReader(limits.page_client(settings, "oxidized", timeout=15,
                                        base_url=settings.oxidized_url.rstrip("/")))


def poll_reader(settings, timeout: float = 20) -> "ApiReader | config_repo.RepoReader":
    """The reader for the poll: the same choice as `ox_client`, with the
    poll's limits on the web API."""
    if config_backup.reads_repo(settings):
        return config_repo.RepoReader(most=config_repo.BLOB_MAX, former=settings.former_names)
    return ApiReader(limits.poll_client(settings, "oxidized", timeout=timeout),
                     settings.oxidized_url.rstrip("/"))


def ox_nodes(client) -> list[dict]:
    return as_reader(client).nodes()


def ox_current(client, node: str) -> str | None:
    """A node's current config, or None when the reader has none for it or
    the web API answers with an error status: the poll and the snapshot
    skip that node."""
    try:
        return as_reader(client).current_text(node)
    except httpx.HTTPStatusError:
        return None


def ox_ts(date: str | None) -> float | None:
    """Parse an Oxidized version's `date` field into a sortable epoch time.
    Normally "%Y-%m-%d %H:%M:%S %z"; some setups/versions emit ISO 8601.
    The node list's times are Ruby's Time#to_s, which writes a UTC time
    with a literal "UTC" where the offset goes. None (missing or
    unparseable) so callers can push it to the end."""
    if not date:
        return None
    if date.endswith(" UTC"):
        date = date[:-4] + " +0000"
    try:
        return datetime.strptime(date, "%Y-%m-%d %H:%M:%S %z").timestamp()
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(date)
    except ValueError:
        return None
    # a time without an offset is UTC, as Oxidized's others are, never
    # this host's local time: the collector stores it (#297)
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()


def _ox_author(v: dict):
    author = v.get("author")
    if isinstance(author, dict):
        author = author.get("name") or author.get("email")
    return author


def ox_versions(client, node: str) -> list[dict]:
    """A node's versions as Oxidized lists them, newest first."""
    return as_reader(client).versions(node)


def ox_history(client, nodes: list[dict],
               per_node: int | None = OX_TIMELINE_PER_NODE,
               budget: float = OX_TIMELINE_BUDGET
               ) -> tuple[list[dict], list[str], list[str]]:
    """(entries, problems, skipped): one GET /node/version.json?node_full=<node>
    per node, the same call the node page makes, merged newest first across
    every node. A node whose fetch fails is named in `problems` and
    contributes no rows: one bad or slow node must not blank the rest.
    Stops picking up further nodes once `budget` seconds have elapsed and
    names those in `skipped`; each node contributes at most `per_node`
    entries (None = all). Each entry also keeps the node's version list
    and its place in it (`versions`, `index`): `ox_version_row` turns
    those into what reading a version's text takes."""
    entries: list[dict] = []
    problems: list[str] = []
    skipped: list[str] = []
    start = time.monotonic()
    for n in nodes:
        name = n.get("name")
        if not name:
            continue
        if time.monotonic() - start > budget:
            skipped.append(name)
            continue
        try:
            raw = ox_versions(client, name)
        except Exception:
            problems.append(name)
            continue
        for i, v in enumerate(raw[:per_node]):
            oid = v.get("oid", "")
            prev = raw[i + 1].get("oid", "") if i + 1 < len(raw) else None
            date = v.get("date") or v.get("time")
            href = f"/configs/{quote(name, safe='')}?v={quote(oid, safe='')}"
            if prev:
                href += f"&prev={quote(prev, safe='')}"
            href += "#cfg"
            ts = ox_ts(date)
            entries.append({
                "node": name, "oid": oid, "prev": prev,
                "date": local_time(ts) or date,
                "ts": ts,
                "message": (v.get("message") or v.get("subject") or "").strip(),
                "author": _ox_author(v), "href": href,
                "versions": raw, "index": i,
            })
    entries.sort(key=lambda e: e["ts"] or 0, reverse=True)
    return entries, problems, skipped


def ox_version_text(client, node: str, v: dict, num: int) -> str:
    """Config text at a given version."""
    return as_reader(client).version_text(node, v, num)


def ox_problem(exc: BaseException) -> str:
    """Why Oxidized gave no answer, in words that carry no setting: an
    httpx error names the URL it tried, OXIDIZED_URL's value. A problem
    with the managed engine's files says itself, and names no secret."""
    if isinstance(exc, RepoProblem):
        return str(exc)
    if isinstance(exc, NoConfig):
        return "Oxidized holds no config for it yet"
    if isinstance(exc, OSError):    # httpx's own errors aren't: this is from its setup
        return "patchbay can't use the CA file that Oxidized is set up with"
    if isinstance(exc, limits.TooSlow):
        return "Oxidized took too long to answer"
    if isinstance(exc, limits.TooLarge):
        return "Oxidized answered with far more data than expected"
    if isinstance(exc, httpx.HTTPError):
        return "Oxidized was unreachable"
    if isinstance(exc, ValueError):
        # 200 with a body that is not JSON: a proxy or SSO login page
        return "Oxidized did not answer with JSON"
    return "Oxidized answered with an unexpected shape"


# --- patchbay-held history (#23): the configs that a collector stores, such as
# OPNsense's config.xml, redacted before storage. These nodes merge
# into the same /configs page and timeline as the Oxidized ones; the
# snapshot embeds the latest revision, scrubbed a second time on the way in.

def held_devices(conn: sqlite3.Connection) -> list[str]:
    return [r["device"] for r in conn.execute(
        "SELECT DISTINCT device FROM config_revisions ORDER BY device")]


def held_histories(conn: sqlite3.Connection) -> list[dict]:
    """One entry per device and source that stores its config: {device, source,
    method, model, ts}, where `method` names the source on a page and `ts` is
    the time of the newest revision."""
    kinds = source_kinds.read(conn)
    rows = conn.execute(
        "SELECT cr.device, cr.source, cr.fetched_at, substr(ltrim(cr.text), 1, 1) AS head "
        "FROM config_revisions cr JOIN (SELECT device, source, MAX(fetched_at) AS t "
        "  FROM config_revisions GROUP BY device, source) latest "
        "ON latest.device = cr.device AND latest.source IS cr.source AND latest.t = cr.fetched_at "
        "ORDER BY cr.device, cr.source").fetchall()
    found = {(r["device"], r["source"]): r for r in rows}
    several = {d for d, _ in found if sum(1 for x, _ in found if x == d) > 1}
    out = []
    for (device, source), r in found.items():
        # a row without a source is from before the column (#643)
        firewall = source is None or kinds.kind(source) == source_kinds.FIREWALL
        out.append({
            "device": device, "source": source,
            "method": "firewall API" if firewall and device not in several
            else kinds.title(source or db.FIRST_WRITERS["config_revisions"]),
            "model": {"<": "config.xml", "{": "JSON", "[": "JSON"}.get(r["head"], "text"),
            "ts": r["fetched_at"]})
    return out


def canonical_label(name: str, canon: set[str]) -> str:
    """Display name for a config node. Oxidized inventories often enroll by
    FQDN while patchbay's canonical device names are the short first label;
    show the canonical name when it matches a known device so /configs reads
    like every other page. The full node name stays in every URL — that's
    the key Oxidized answers to."""
    short = name.split(".", 1)[0]
    return short if short != name and short.lower() in canon else name


def node_page(node: str, oxidized: bool = False) -> str:
    """A node's /configs page. `oxidized` picks its Oxidized history when
    patchbay also holds history under the same name: without it, the page
    opens the history patchbay holds."""
    return f"/configs/{quote(node, safe='')}" + ("?src=oxidized" if oxidized else "")


# the config backup engine's nodes that patchbay couldn't read VLANs from
# at its last poll (#613): the collector stores each one's name, device,
# reason and backup time as a raw payload, never a config's text
UNREAD_NODES = "unread_nodes"
# the reasons, as the collector stores them
UNREAD_FAILED, UNREAD_NOT_FETCHED, UNREAD_NO_VLANS = "failed", "not_fetched", "no_vlans"
UNREAD_NOT_RUN = "not_run"     # the engine hasn't tried it, as after a restore (#694)
UNREAD_SHORT = {UNREAD_FAILED: "last backup failed",
                UNREAD_NOT_FETCHED: "latest backup not fetched",
                UNREAD_NO_VLANS: "latest backup has no VLANs patchbay can read",
                UNREAD_NOT_RUN: "no backup since the engine started"}


def unread_note(why: str | None, when: str | None = None) -> str | None:
    """What an unread node means for the VLANs patchbay shows for its
    device, as a sentence, or None for a reason it doesn't know (#613).
    `when` is the time of the backup that couldn't be read."""
    at = f" ({when})" if when else ""
    return {
        UNREAD_FAILED: f"The last backup failed{at}, so these VLANs are from an earlier backup.",
        UNREAD_NOT_FETCHED: f"patchbay couldn't fetch the latest backup{at}, so these VLANs "
                            "are from an earlier backup.",
        UNREAD_NO_VLANS: f"patchbay couldn't read VLANs from the latest backup{at}, "
                         "so these VLANs are from an earlier backup.",
        UNREAD_NOT_RUN: "The config backup engine hasn't run a backup of this device since it "
                        "started, so these VLANs are from an earlier backup.",
    }.get(why or "")


def unread_reason(why: str | None, when: str | None = None) -> str | None:
    """The reason alone, to follow a backup's time on one line (#613)."""
    at = f" ({when})" if when else ""
    return {
        UNREAD_FAILED: f"The last backup failed{at}.",
        UNREAD_NOT_FETCHED: f"patchbay couldn't fetch the latest backup{at}.",
        UNREAD_NO_VLANS: f"patchbay couldn't read VLANs from the latest backup{at}.",
        UNREAD_NOT_RUN: "The config backup engine hasn't run a backup of this device since it "
                        "started.",
    }.get(why or "")


def unread_nodes(conn: sqlite3.Connection) -> list[dict]:
    """The nodes patchbay couldn't read at the last poll of the config backup
    engine: {node, device, why, at (epoch or None), when (local time or None)}.
    Empty before a poll has stored them, or on a database from before #613."""
    row = conn.execute("SELECT payload FROM raw_payloads WHERE source = 'oxidized' "
                       "AND endpoint = ? ORDER BY fetched_at DESC, rowid DESC LIMIT 1",
                       (UNREAD_NODES,)).fetchone()
    try:
        items = json.loads(row[0]) if row else []
    except ValueError:
        return []
    out = []
    for i in items if isinstance(items, list) else []:
        if not (isinstance(i, dict) and isinstance(i.get("node"), str)
                and isinstance(i.get("device"), str) and i.get("why") in UNREAD_SHORT):
            continue
        at = i.get("at") if isinstance(i.get("at"), (int, float)) else None
        out.append({"node": i["node"], "device": i["device"], "why": i["why"], "at": at,
                    "when": local_time(at) or None})
    return out


def canon_names(conn: sqlite3.Connection) -> set[str]:
    return {r["name"].lower() for r in conn.execute("SELECT name FROM devices")}


def held_versions(conn: sqlite3.Connection, device: str) -> list[dict]:
    """A device's stored revisions, newest first. `prev` is the revision before
    it from the same source: two sources' configs of one device don't compare."""
    rows = conn.execute(
        "SELECT id, fetched_at, message, author, source FROM config_revisions "
        "WHERE device = ? ORDER BY fetched_at DESC, id DESC", (device,)).fetchall()
    prev: list[str | None] = []
    older: dict[str | None, str] = {}
    for r in reversed(rows):
        prev.append(older.get(r["source"]))
        older[r["source"]] = str(r["id"])
    prev.reverse()
    return [{
        "oid": str(r["id"]), "num": i + 1,
        "date": local_time(r["fetched_at"]),
        "ts": r["fetched_at"],
        "message": r["message"] or "", "author": r["author"],
        "source": r["source"], "prev": prev[i],
    } for i, r in enumerate(rows)]


def held_text(conn: sqlite3.Connection, oid: str,
              keep_stamps: bool = False) -> tuple[str, int]:
    """(text, redactions): a stored revision through `shown_text`."""
    row = conn.execute("SELECT text FROM config_revisions WHERE id = ?",
                       (int(oid),)).fetchone()
    return shown_text(row[0], keep_stamps)


def held_timeline(conn: sqlite3.Connection,
                  per_node: int | None = OX_TIMELINE_PER_NODE) -> list[dict]:
    entries = []
    methods = {(h["device"], h["source"]): h["method"] for h in held_histories(conn)}
    for device in held_devices(conn):
        for v in held_versions(conn, device)[:per_node]:
            href = f"/configs/{quote(device, safe='')}?v={v['oid']}"
            if v["prev"]:
                href += f"&prev={v['prev']}"
            href += "#cfg"
            entries.append({"node": device, "label": device,
                            "page": node_page(device),
                            "oid": v["oid"], "prev": v["prev"],
                            "date": v["date"], "ts": v["ts"],
                            "message": v["message"], "author": v["author"],
                            "data_source": v["source"], "href": href,
                            "method": methods.get((device, v["source"]))})
    return entries


# --- /configs ---------------------------------------------------------------

def held_overview(conn: sqlite3.Connection) -> dict:
    """/configs' patchbay-held half: {nodes, entries, canon}. `canon` is the
    set of device names the Oxidized half labels its nodes against."""
    nodes = []
    mgmt_ips = dict(conn.execute(
        "SELECT name, mgmt_ip FROM devices WHERE mgmt_ip IS NOT NULL"))
    for h in held_histories(conn):
        device = h["device"]
        nodes.append({"name": device, "label": device, "page": node_page(device),
                      "ip": mgmt_ips.get(device), "method": h["method"],
                      "model": h["model"], "group": "api", "held": True,
                      "status": "success", "time": local_time(h["ts"]) or None})
    return {"nodes": nodes, "entries": held_timeline(conn), "canon": canon_names(conn)}


def ox_node_time(n: dict):
    """When Oxidized last backed the node up, as its node list says it:
    the last run's end, else the node's own time fields."""
    last = n.get("last") or {}
    return last.get("end") or n.get("time") or n.get("mtime")


def ox_node_row(n: dict, canon: set[str]) -> dict:
    """One Oxidized node as /configs' device table lists it."""
    last = n.get("last") or {}
    name = n.get("name") or ""
    raw_time = ox_node_time(n)
    return {
        "name": name, "label": canonical_label(name, canon),
        "ip": n.get("ip"),
        "model": n.get("model"), "group": n.get("group"),
        "status": last.get("status") or n.get("status") or "never",
        "time": (local_time(ox_ts(str(raw_time))) or raw_time if raw_time else None),
    }


def oxidized_overview(settings, canon: set[str],
                      connect: Callable[..., Any] = ox_client,
                      held: set[str] | frozenset[str] = frozenset(),
                      unread: dict[str, dict] | None = None) -> dict:
    """/configs' Oxidized half: {nodes, entries, problems, skipped, error,
    cut}, where `cut` says why the engine's history, read from its files,
    stopped short (config_repo.CUT_CAP or CUT_MERGE), or is None.
    The timeline reads at most OX_TIMELINE_PER_NODE versions per node
    within OX_TIMELINE_BUDGET: `problems` names the nodes whose history
    failed, and `skipped` the ones left unread when time ran out, the
    nodes config_changes counts as unread for time. An unreachable Oxidized is a
    state, not a crash: `error` holds the exception, and the nodes read
    before it stay. A node patchbay also holds history for (`held`) links
    to its Oxidized history with ?src=oxidized. `unread` maps the nodes whose
    latest backup patchbay couldn't read to `unread_nodes` entries (#613)."""
    out: dict = {"nodes": [], "entries": [], "problems": [], "skipped": [],
                 "error": None, "cut": None}
    try:
        with connect(settings) as client:
            raw_nodes = ox_nodes(client)
            for n in raw_nodes:
                row = ox_node_row(n, canon)
                u = (unread or {}).get(n.get("full_name") or n.get("name") or "")
                row["unread"] = u and {"short": UNREAD_SHORT[u["why"]],
                                       "note": unread_note(u["why"], u["when"])}
                row["page"] = node_page(row["name"], row["name"] in held)
                out["nodes"].append(row)
            entries, problems, skipped = ox_history(client, raw_nodes)
            out["cut"] = getattr(client, "history_cut", None)
            for e in entries:
                e["label"] = canonical_label(e["node"], canon)
                both = e["node"] in held
                e["page"] = node_page(e["node"], both)
                if both:
                    e["href"] = e["href"].replace("#cfg", "&src=oxidized#cfg")
            out["problems"] = [canonical_label(p, canon) for p in problems]
            out["skipped"] = [canonical_label(p, canon) for p in skipped]
            out["entries"] = entries
    except Exception as exc:
        out["error"] = exc
    return out


def backup_dot(status: str | None) -> str:
    """The status dot class for a backup status."""
    return ("up" if status == "success"
            else "down" if status in ("no_connection", "fail") else "unknown")


# the same for a device of the managed engine (backup_state.State.state, #682)
STATE_DOT = {"ok": "up", "first": "unknown", "again": "unknown", "waiting": "down",
             "failed": "down"}


def failure(status: str | None) -> str | None:
    """A failed run in words (#682), for an Oxidized whose web API says only
    its status, or None for one that didn't fail."""
    from . import backup_state

    if status not in ("no_connection", "timelimit", "fail"):
        return None
    why = backup_state.reason(status)
    return f"{why.short[:1].upper()}{why.short[1:]}. {why.more}".rstrip()


_DOT_RANK = {"up": 0, "unknown": 1, "down": 2}


def device_rows(nodes: list[dict], canon: set[str]) -> list[dict]:
    """/configs' device table: one row per device, however many things back
    it up (#582). `nodes` are the held rows and the Oxidized rows; the ones
    whose canonical name is the same device share a row, so a firewall that
    patchbay holds history for as "fw1" and Oxidized lists as
    "fw1.example.net" reads as one device. Each row lists its backups, the
    ones that patchbay stores first, each with its own time, status, and history page; the
    row's dot is the worst status of them."""
    rows: dict[str, dict] = {}
    for n in nodes:
        label = n.get("label") or canonical_label(n["name"], canon)
        row = rows.setdefault(label.lower(), {"label": label, "ip": None,
                                              "backups": []})
        row["ip"] = row["ip"] or n.get("ip")
        row["backups"].append({
            "method": n.get("method", "firewall API") if n.get("held") else "config backup engine",
            "api": bool(n.get("held")),
            # two nodes can share a canonical name: say which this is
            "node": n["name"] if n["name"] != label else None,
            "model": n.get("model"), "time": n.get("time"),
            "status": n.get("status"), "page": n["page"],
            "unread": n.get("unread"), "state": n.get("state"),
            "failed": None if n.get("held") or n.get("state") else failure(n.get("status")),
            "dot": (STATE_DOT[n["state"].state] if n.get("state")
                    else backup_dot(n.get("status")))})
    out = list(rows.values())
    for row in out:
        row["backups"].sort(key=lambda b: not b["api"])    # stable: API first
        row["dot"] = max((b["dot"] for b in row["backups"]), key=_DOT_RANK.get)
        row["page"] = row["backups"][0]["page"]
    return out


def name_histories(entries: list[dict], devices: list[dict]) -> bool:
    """Give each entry of a device that more than one source backs up `history`,
    the name that device_rows has for its source. True if any has one."""
    several = {d["label"].lower() for d in devices
               if len({b["method"] for b in d["backups"]}) > 1}
    for e in entries:
        e["history"] = (e.get("method") or "config backup engine"
                        if (e["label"] or e["node"]).lower() in several else None)
    return any(e["history"] for e in entries)


def merged_timeline(entries: list[dict]) -> tuple[list[dict], bool]:
    """Both halves newest first, at most OX_TIMELINE_LIMIT: (entries, truncated)."""
    entries = sorted(entries, key=lambda e: e["ts"] or 0, reverse=True)
    if len(entries) > OX_TIMELINE_LIMIT:
        return entries[:OX_TIMELINE_LIMIT], True
    return entries, False


# --- /configs/{node} --------------------------------------------------------

def diff_lines(old: str, new: str, old_label: str, new_label: str) -> list[tuple[str, str]]:
    """A unified diff (three lines of context) as (class, line) pairs:
    add, del, hunk, or ctx. The ---/+++ file headers are the first two
    lines of a non-empty diff and read as ctx; after them a line is
    classed by its first character alone, so an added "++x" is an add."""
    out = []
    for i, ln in enumerate(difflib.unified_diff(
            old.splitlines(), new.splitlines(),
            fromfile=old_label, tofile=new_label, lineterm="")):
        cls = ("ctx" if i < 2 else
               "add" if ln.startswith("+") else
               "del" if ln.startswith("-") else
               "hunk" if ln.startswith("@@") else "ctx")
        out.append((cls, ln))
    return out


def held_node(conn: sqlite3.Connection, node: str, want: str | None,
              prev: str | None) -> dict | None:
    """/configs/{node} for a patchbay-held node, or None when patchbay holds
    no history for it. `want` is the revision to view ("current" = the
    newest), and `prev` an older one to diff it against. Text and diffs
    keep the stored stamps (see `shown_text`); `redacted` and
    `redacted_prev` count what showing them redacted, as on an Oxidized
    node."""
    if node not in held_devices(conn):
        return None
    versions = held_versions(conn, node)
    # say which source each version is from, when there's more than one
    methods = {h["source"]: h["method"] for h in held_histories(conn) if h["device"] == node}
    for v in versions:
        v["method"] = methods.get(v["source"]) if len(methods) > 1 else None
    by_oid = {v["oid"]: v for v in versions}
    text, diff = None, None
    redacted = redacted_prev = None
    if want == "current" and versions:
        want = versions[0]["oid"]
    if want and want in by_oid:
        new, redacted = held_text(conn, want, keep_stamps=True)
        if prev and prev in by_oid:
            old, redacted_prev = held_text(conn, prev, keep_stamps=True)
            diff = diff_lines(old, new, f"rev {prev}", f"rev {want}")
        else:
            text = new
    return {"versions": versions, "text": text, "diff_lines": diff,
            "redacted": redacted, "redacted_prev": redacted_prev,
            "want": want, "prev": prev}


def ox_version_row(raw: list[dict], i: int) -> dict:
    """Version `i` of a node's Oxidized list, as the node page lists it."""
    v = raw[i]
    date = v.get("date") or v.get("time")
    return {
        "oid": v.get("oid", ""), "num": i + 1,
        # `date` stays as Oxidized wrote it (it goes back to their API, and
        # MCP parses it); `shown` is the page's
        "date": date, "shown": local_time(ox_ts(str(date or ""))) or date,
        "message": (v.get("message") or v.get("subject") or "").strip(),
        "author": _ox_author(v),
        "prev": raw[i + 1].get("oid", "") if i + 1 < len(raw) else None,
        # the file of a version from before the device was renamed (#747)
        **({"path": v["path"]} if v.get("path") else {}),
    }


# How long a stored-history node page waits on Oxidized: to learn whether
# Oxidized also backs the node up, and to look up a revision patchbay
# doesn't hold. The page itself needs nothing from Oxidized. The first is
# also the limit for each whole answer (limits.page_client).
OX_LISTS_TIMEOUT = httpx.Timeout(5.0, connect=3.0)

# Oxidized's node names, kept briefly per OXIDIZED_URL so paging through a
# node's versions doesn't refetch the whole node list on every click
OX_NAMES_TTL = 60.0
_ox_names: dict[str, tuple[float, frozenset]] = {}


def _cached_names(settings) -> frozenset | None:
    hit = _ox_names.get(settings.oxidized_url)
    if hit is not None and time.monotonic() - hit[0] < OX_NAMES_TTL:
        return hit[1]
    return None


def _fetch_names(settings, client) -> frozenset:
    names = frozenset(n.get("name") for n in ox_nodes(client))
    _ox_names[settings.oxidized_url] = (time.monotonic(), names)
    return names


def forget_ox_names() -> None:
    """Drop the cached node names, so each test starts from none."""
    _ox_names.clear()


# Oxidized revision text, scrubbed, kept briefly per (OXIDIZED_URL, node,
# oid) so paging through a node's versions with a view or diff open doesn't
# refetch and rescrub it on every click. A revision's text never changes
# under its oid; the bound keeps a long session's memory flat.
OX_TEXTS_TTL = 60.0
OX_TEXTS_MAX = 16
_ox_texts: dict[tuple[str, str, str], tuple[float, str, int]] = {}
# sync routes run in a threadpool: two pages may fill or evict at once
_ox_texts_lock = threading.Lock()


def ox_scrubbed_text(settings, client, node: str,
                     v: dict) -> tuple[str, int]:
    """(text, redactions): version `v` of `node` (an `ox_version_row`)
    through `shown_text`. Oxidized's own filters miss secret formats the
    scrubber knows, so no Oxidized text is shown without it."""
    key = (settings.oxidized_url, node, v["oid"])
    with _ox_texts_lock:
        hit = _ox_texts.get(key)
    if hit is not None and time.monotonic() - hit[0] < OX_TEXTS_TTL:
        return hit[1], hit[2]
    # fetch and scrub outside the lock: one slow node mustn't stall the rest
    text, redacted = shown_text(ox_version_text(client, node, v, v["num"]))
    with _ox_texts_lock:
        _ox_texts.pop(key, None)        # re-insert: oldest first, for eviction
        _ox_texts[key] = (time.monotonic(), text, redacted)
        while len(_ox_texts) > OX_TEXTS_MAX:
            del _ox_texts[next(iter(_ox_texts))]
    return text, redacted


def forget_ox_texts() -> None:
    """Drop the cached revision texts, so each test starts from none."""
    with _ox_texts_lock:
        _ox_texts.clear()


def ox_lists(settings, node: str,
             connect: Callable[..., Any] = ox_client) -> bool | None:
    """Whether Oxidized's node list names `node`: True, False, or None when
    Oxidized gave no answer to tell by. Answers from the cached list when
    it's fresh, and waits OX_LISTS_TIMEOUT otherwise."""
    names = _cached_names(settings)
    if names is None:
        try:
            with connect(settings) as client:
                client.timeout = OX_LISTS_TIMEOUT
                names = _fetch_names(settings, client)
        except Exception:
            return None
    return node in names


def oxidized_node(settings, node: str, want: str | None, prev: str | None,
                  connect: Callable[..., Any] = ox_client,
                  timeout: httpx.Timeout | None = None) -> dict:
    """/configs/{node} for an Oxidized node: {versions, text, diff_lines,
    redacted, redacted_prev, error, listed, cut}. Text and diffs are scrubbed
    (`redacted` counts the redactions in the version shown, and
    `redacted_prev` in the one a diff compares it with). Raises
    UnknownNode when Oxidized doesn't list it: the path segment never
    reaches their API unvalidated. A node the cached
    list names skips the node list; one it doesn't refetches it, so a node
    enrolled a moment ago opens. Any other failure is `error`, with the
    versions read before it; `listed` says whether Oxidized named the node
    before that. `timeout` replaces the client's own."""
    versions: list[dict] = []
    text, diff, error, listed, cut = None, None, None, False, None
    redacted = redacted_prev = None
    try:
        with connect(settings) as client:
            if timeout is not None:
                client.timeout = timeout
            known = _cached_names(settings)
            if known is None or node not in known:
                known = _fetch_names(settings, client)
            if node not in known:
                raise UnknownNode(node)
            listed = True
            raw = ox_versions(client, node)
            cut = getattr(client, "history_cut", None)
            for i in range(len(raw)):
                versions.append(ox_version_row(raw, i))
            by_oid = {v["oid"]: v for v in versions}
            if want == "current":
                current = as_reader(client).current_text(node)
                if current is None:
                    raise NoConfig(node)
                # the live config has no oid to cache it under
                text, redacted = shown_text(current)
            elif want and want in by_oid:
                new, n_new = ox_scrubbed_text(settings, client, node, by_oid[want])
                if prev and prev in by_oid:
                    # diff the scrubbed texts: a secret whose value alone
                    # changed leaves no line, and a new one shows redacted
                    old, n_old = ox_scrubbed_text(settings, client, node, by_oid[prev])
                    diff = diff_lines(old, new, prev[:10], want[:10])
                    redacted, redacted_prev = n_new, n_old
                else:
                    text, redacted = new, n_new
    except UnknownNode:
        raise
    except Exception as exc:
        error = exc
    return {"versions": versions, "text": text, "diff_lines": diff,
            "redacted": redacted, "redacted_prev": redacted_prev, "error": error,
            "listed": listed, "cut": cut}
