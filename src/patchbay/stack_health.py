"""Stack health (#352): what **Ops** shows of the engines that the stack file
runs, and the support bundle that collects it.

The first of the plan's four levels of troubleshooting (docs/plan/install-lifecycle.md):
one row for each engine, with its version, when it last did its work, and its
last error. patchbay has no Docker socket and doesn't join the engines'
internal network, so every fact here comes from an engine's own API (the
monitoring engine through the managed token, the config backup engine through
its REST API) or from the files that the engines share with patchbay. An
engine's API doesn't report everything: a part it can't tell (the monitoring
engine's cache) says so instead of showing a guess.

Reading only. Nothing here holds a secret: the token reaches one request
header, and every message passes `sources.hide` before it is kept.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from typing import Any, Mapping

import httpx

from . import (__version__, backup_state, config_backup, config_repo, config_view, db, limits, managed, redact,
               rotation, sources, stack)
from .attention import human_age
from .words import counted

BUNDLE_FORMAT = 1
PROBE_TIMEOUT_S = 4.0
# LibreNMS polls each device every five minutes: past this, its poller is
# not keeping up (or has stopped)
POLLER_STALE_MIN = 30
ERRORS_SHOWN = 8
# how long after an add on Settings the engine may still not have polled any device
FIRST_POLL_GRACE = 900
# app_state: the adds and removals that devices.py marked (devices.mark)
BUSY_KEY = "devices_busy"
# a poll reads the engine's list some time before patchbay stores it
LIST_LAG_S = 120

# the next level of troubleshooting, by role: what to run where the stack
# file is, and the Podman unit's equivalent (docs/plan/install-lifecycle.md#troubleshoot)
NEXT = {
    "monitor": ("docker compose ps\ndocker compose logs monitor monitor-poller",
                "journalctl --user -u patchbay-monitor -u patchbay-monitor-poller -e"),
    "config-backup": ("docker compose ps\ndocker compose logs config-backup",
                      "journalctl --user -u patchbay-config-backup -e"),
}
WORST = {"ok": 0, "warn": 1, "fail": 2}
# "unknown" is what patchbay doesn't check or the engine doesn't say: it is
# neither healthy nor a problem, so it has no rank in WORST (#618)
NO_CACHE = ("Cache", "unknown", "the engine's API doesn't report it")


def _client(settings: Any, name: str, base: str) -> httpx.Client:
    """Replaced in tests."""
    return limits.page_client(settings, name, timeout=httpx.Timeout(PROBE_TIMEOUT_S),
                              base_url=base.rstrip("/"))


def _text(value: Any, most: int = 80) -> str | None:
    """A short, printable piece of an engine's answer, or None."""
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return None
    out = "".join(c for c in str(value) if c.isprintable()).strip()
    return out[:most] or None


def _ago(ts: float | None, now: float) -> str | None:
    return None if ts is None else human_age(max(0, (now - ts) / 60))


def _part(name: str, state: str, text: str, logins: bool = False) -> dict:
    """`logins`: the text's way out is Settings > Logins."""
    return {"name": name, "state": state, "text": text, **({"logins": True} if logins else {})}


def _local_time(raw: Any) -> float | None:
    """LibreNMS 26.x writes `last_polled` as ISO 8601 UTC; older ones as
    'YYYY-MM-DD HH:MM:SS' in the engine's time zone, which the stack file sets
    to patchbay's (TZ)."""
    return db.polled_time(raw, local=True)


def _problem(e: Exception, settings: Any, source: str) -> str:
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        extra = {401: " (the token was refused: rotate it on Ops, or check the engine's logs)",
                 403: " (this account isn't permitted to read that: check the account's role "
                      "in the engine)"}.get(code, "")
        return f"the API answered HTTP {code}{extra}"
    if isinstance(e, httpx.DecodingError):
        return "the API's answer was too large or couldn't be decoded"
    if isinstance(e, httpx.TimeoutException):
        return "the API didn't answer in time"
    if isinstance(e, httpx.TransportError):
        return "the API can't be reached"
    if isinstance(e, ValueError):
        return "the API's answer isn't what patchbay expects"
    return sources.hide(f"{type(e).__name__}: {e}", settings, source)[:200]


def _json(client: httpx.Client, path: str, headers: dict | None = None) -> Any:
    r = client.get(path, headers=headers or {})
    r.raise_for_status()
    return r.json()


def expected(conn: sqlite3.Connection, env: Mapping[str, str], settings: Any) -> dict[str, int]:
    """role -> how many devices each engine of the stack should list (#694):
    for monitoring, the devices on Settings with an SNMP credential that
    aren't paused; for config backups, those that patchbay writes to the
    engine's device list. An engine that the stack doesn't run has none."""
    from . import settings_store
    from .vault import Vault

    roles = {m.role for m in getattr(settings, "managed", ()) if m.state == "polled"}
    if not roles:
        return {}
    try:
        stored = settings_store.read(conn)
    except (sqlite3.Error, settings_store.DeclarationReadError):
        return {}
    out = {}
    if "monitor" in roles:
        out["monitor"] = sum("snmp" in d and d.get("polling") != "paused"
                             for d in stored.doc.get("devices", ()))
    if "config-backup" in roles:
        out["config-backup"] = len(config_backup.nodes(
            stored.doc, stored.login_secrets, Vault(env))[0])
    return out


def lost_text(n: int) -> str:
    return f"no devices, but Settings lists {counted(n, 'device')} for it"


def lost(conn: sqlite3.Connection, env: Mapping[str, str], settings: Any
         ) -> tuple[dict[str, int], list[tuple[str, str, int]]]:
    """For the Overview and the alerts, from what the last poll stored:
    role -> the devices that each engine should list (`expected`), for those
    whose list patchbay has read, and (role, source, devices) for each engine
    that listed none of them (#694). A list from before patchbay last added a
    device, or wrote the config backup engine's list, says nothing."""
    from . import db
    from .collectors.oxidized import NODE_NAMES

    want = expected(conn, env, settings)
    try:
        busy = json.loads(db.get_state(conn, BUSY_KEY) or "{}")
        added = max([e["done"] for e in busy.values()
                     if isinstance(e, dict) and isinstance(e.get("done"), (int, float))],
                    default=None)
    except (ValueError, AttributeError):
        added = None
    checked: dict[str, int] = {}
    found = []
    for role, source, endpoint in (("monitor", "librenms", "devices"),
                                   ("config-backup", "oxidized", NODE_NAMES)):
        n = want.get(role)
        if not n:
            continue
        row = conn.execute(
            "SELECT payload, fetched_at FROM raw_payloads WHERE source = ? AND endpoint = ? "
            "ORDER BY fetched_at DESC, rowid DESC LIMIT 1", (source, endpoint)).fetchone()
        if row is None:
            continue
        changed = (added + LIST_LAG_S if added is not None else None
                   ) if role == "monitor" else config_backup.list_written()
        if changed is not None and changed > row[1] or db.before_restore(conn, row[1]):
            continue
        checked[role] = n
        if row[0] == "[]":
            found.append((role, source, n))
    return checked, found


def _monitor(settings: Any, now: float, added: float | None = None, expect: int = 0) -> dict:
    """The monitoring engine, through LibreNMS's API: its version and database
    from /system, its poller from the newest `last_polled` of its devices.
    The API says nothing of the cache (Redis), so the row says that. `added`:
    when Settings last added a device (FIRST_POLL_GRACE, #683)."""
    out: dict = {"version": None, "parts": [], "last_work": None, "problems": []}
    auth = {"X-Auth-Token": settings.librenms_token}
    try:
        with _client(settings, "librenms", settings.librenms_url) as client:
            system = _json(client, "/api/v0/system", auth)
            info = (system.get("system") or [{}])[0] if isinstance(system, dict) else {}
            info = info if isinstance(info, dict) else {}
            out["version"] = _text(info.get("local_ver"))
            db_ver = _text(info.get("database_ver") or info.get("mysql_ver"))
            schema = _text(info.get("db_schema"))
            out["parts"].append(_part(
                "Database", "ok", "answers" + (f" ({db_ver})" if db_ver else "")
                + (f", schema {schema}" if schema else "")))
            try:
                body = _json(client, "/api/v0/devices?type=all", auth)
            except httpx.HTTPStatusError as e:
                if e.response.status_code != 404:       # 404: no devices yet
                    out["problems"].append(_problem(e, settings, "librenms"))
                    out["parts"] += [_part("Poller", "fail", "not known: the device list failed"),
                                     _part(*NO_CACHE)]
                    return out
                body = {"devices": []}
            except Exception as e:
                out["problems"].append(_problem(e, settings, "librenms"))
                out["parts"] += [_part("Poller", "fail", "not known: the device list failed"),
                                 _part(*NO_CACHE)]
                return out
    except Exception as e:                        # the row says why, whatever it was
        out["problems"].append(_problem(e, settings, "librenms"))
        out["parts"].append(_part("Database", "fail", "not known: the API didn't answer"))
        out["parts"].append(_part("Poller", "fail", "not known: the API didn't answer"))
        out["parts"].append(_part(*NO_CACHE))
        return out
    devices = body.get("devices") if isinstance(body, dict) else None
    times = [t for t in (_local_time(d.get("last_polled")) for d in devices or []
                         if isinstance(d, dict) and str(d.get("disabled")) != "1") if t is not None]
    if not devices and expect:
        out["parts"].append(_part("Poller", "warn", lost_text(expect)))
        out["problems"].append(f"the engine has {lost_text(expect)}: patchbay adds them again "
                               "at the next poll, and Settings > Devices says why if it can't")
    elif not devices:
        out["idle"] = True
        out["parts"].append(_part("Poller", "ok", "no devices, so nothing to poll"))
    elif not times and added is not None and 0 <= now - added < FIRST_POLL_GRACE:
        out["parts"].append(_part("Poller", "waiting", "polls the first device within a few minutes"))
    elif not times:
        out["parts"].append(_part("Poller", "warn", "no device has been polled yet"))
    else:
        newest = max(times)
        out["last_work"] = newest
        age = max(0, (now - newest) / 60)
        if age > POLLER_STALE_MIN:
            out["parts"].append(_part("Poller", "warn", f"the newest device poll is {human_age(age)} old"))
            out["problems"].append(f"the poller hasn't polled a device in {human_age(age)}")
        else:
            out["parts"].append(_part("Poller", "ok", f"polled a device {human_age(age)} ago"))
    out["parts"].append(_part(*NO_CACHE))
    return out


def _config_backup(settings: Any, now: float,
                   waiting: config_backup.Waiting | None = None,
                   backups: Mapping[str, "backup_state.State"] | None = None,
                   expect: int = 0) -> dict:
    """The config backup engine, through Oxidized's REST API: its version and
    its nodes, whose newest successful run is its last work. When patchbay
    writes the engine's config, its web listener is off, and the nodes come
    from the engine's files (#357), which don't say its version: the image
    records that in its link file (#595), which also fills in a build whose
    API has no /version."""
    out: dict = {"version": None, "parts": [], "last_work": None, "problems": []}
    if config_backup.reads_repo(settings):
        try:
            with config_repo.RepoReader() as reader:
                nodes = reader.nodes()
        except config_repo.RepoProblem as e:
            out["problems"].append(str(e))
            out["parts"].append(_part("Nodes", "fail", "not known: patchbay can't read the "
                                                       "engine's files"))
            return out
        out["version"] = managed.read_config_backup_version()
        return _config_backup_nodes(out, nodes, now, config_backup.list_written(),
                                    backups, expect, writes=True)
    try:
        with _client(settings, "oxidized", settings.oxidized_url) as client:
            nodes = _json(client, "/nodes.json")
            try:
                r = client.get("/version")
                r.raise_for_status()
                found = re.search(r"\d+(?:\.\d+)+", r.text[:200])
                out["version"] = found.group(0) if found else None
            except httpx.HTTPError:
                pass                                     # older builds have no /version
    except Exception as e:
        # with no device to back up, the engine waits with no listener (#672)
        if waiting and config_backup.refused(e):
            out["version"] = managed.read_config_backup_version()
            if not waiting.login:
                return _config_backup_nodes(out, [])
            if waiting.broken:          # a fault, and its text has the way out
                out["fault"] = True
                out["parts"].append(_part("Nodes", "warn", waiting.text, logins=True))
                return out
            out["waiting"] = True
            out["parts"].append(_part("Nodes", "waiting", waiting.text, logins=True))
            return out
        out["problems"].append(_problem(e, settings, "oxidized"))
        out["parts"].append(_part("Nodes", "fail", "not known: the API didn't answer"))
        return out
    out["version"] = out["version"] or managed.read_config_backup_version()
    return _config_backup_nodes(out, nodes, expect=expect)


# how long after the device list changed a node may still lack its first run
FIRST_BACKUP_GRACE = 3600


def _config_backup_nodes(out: dict, nodes: Any, now: float = 0.0,
                         listed: float | None = None,
                         backups: Mapping[str, "backup_state.State"] | None = None,
                         expect: int = 0, writes: bool = False) -> dict:
    """The Nodes part and the last work, from the engine's node list. A node
    that never ran is no problem for FIRST_BACKUP_GRACE after `listed`, when
    the list last changed. BACKUPS (backup_state.read) knows more of each
    device of the managed engine (#682): then its word counts, and `fixes`
    says why each one that needs a look has no good backup."""
    nodes = [n for n in nodes if isinstance(n, dict)] if isinstance(nodes, list) else []
    if not nodes and expect:
        out["parts"].append(_part("Nodes", "warn", lost_text(expect)))
        # patchbay leaves a list that someone wrote by hand alone
        out["problems"].append(f"the engine has {lost_text(expect)}" + (
            ": the next poll writes its device list again" if writes else ""))
        return out
    if not nodes:
        out["idle"] = True
        out["parts"].append(_part("Nodes", "ok", "no devices, so nothing to back up"))
        return out
    young = listed is not None and 0 <= now - listed < FIRST_BACKUP_GRACE
    status = [((n.get("last") or {}).get("status") or n.get("status")) for n in nodes]
    pending = [n for n, st in zip(nodes, status) if young and st in (None, "never")]
    failing = [n for n, st in zip(nodes, status) if st != "success" and n not in pending]
    again = False       # one whose login changed, which waits for another try
    if backups:
        known = [(n, backups.get(str(n.get("name")))) for n in nodes]
        pending = [n for n, b in known if (b.state in (backup_state.FIRST, backup_state.AGAIN)
                                           if b else n in pending)]
        failing = [n for n, b in known if (b.bad if b else n in failing)]
        again = any(b and b.state == backup_state.AGAIN for _, b in known)
        out["fixes"] = [b for _, b in known if b and b.bad]
    done = [t for t in (config_view.ox_ts(str(config_view.ox_node_time(n)))
                        if config_view.ox_node_time(n) else None
                        for n in nodes if n not in failing and n not in pending) if t is not None]
    out["last_work"] = max(done) if done else None
    state = "warn" if failing else "ok"
    good = len(nodes) - len(failing) - len(pending)
    first = "the first backup hasn't run yet"
    if len(pending) == len(nodes):
        text = (f"{'waiting for the next try' if again else first} "
                f"({counted(len(nodes), 'device')})")
    else:
        text = (f"{good} of {len(nodes)} backed up"
                + (f", {len(pending)} waiting for a {'' if again else 'first '}backup" if pending else "")
                + (f", {len(failing)} without a good backup" if failing else ""))
    out["parts"].append(_part("Nodes", state, text))
    if failing:
        out["problems"].append(f"{len(failing)} of {counted(len(nodes), 'device')} "
                               f"{'has' if len(failing) == 1 else 'have'} no good backup"
                               + ("" if out.get("fixes") else " (see Configs for which)"))
    return out


def poll_lines(conn: sqlite3.Connection) -> list[str]:
    """The last poll's lines. They passed `sources.hide` when they were written."""
    from . import db
    try:
        record = json.loads(db.get_state(conn, "last_poll") or "{}")
    except (ValueError, sqlite3.Error):
        return []
    lines = record.get("lines") if isinstance(record, dict) else None
    return [l for l in lines or [] if isinstance(l, str)]


def _poll_errors(lines: list[str], source: str) -> list[str]:
    """The `[fail]` and `[warn]` lines about one source."""
    return [l[:300] for l in lines if l.startswith(("[fail]", "[warn]"))
            and l.split(None, 1)[-1].startswith(f"{source}:")][:ERRORS_SHOWN]


def rows(settings: Any, lines: list[str] | None = None, now: float | None = None,
         probe: bool = True, waiting: config_backup.Waiting | None = None,
         backups: Mapping[str, "backup_state.State"] | None = None,
         added: float | None = None,
         expect: Mapping[str, int] | None = None) -> list[dict]:
    """One row for each engine that the stack file runs, or [] when it runs
    none. Calls each engine's API once (`probe=False` skips that). `waiting`:
    config_backup.waiting, so that an engine with nothing to do yet doesn't
    read as broken. `backups`: backup_state.read, for the reasons (#682).
    `added`: devices.last_added, for the engine's first poll of a device (#683).
    `expect`: what `expected` says, for an engine that lost its devices."""
    now = time.time() if now is None else now
    out = []
    for m in getattr(settings, "managed", ()):
        found: dict = {}
        row: dict = {"role": m.role, "source": m.source, "title": m.title, "managed": m.state,
                     "state": "ok", "version": None, "last_work": None, "last_work_ago": None,
                     "parts": [], "errors": [], "fixes": [], "next": None,
                     "idle": False}      # it has no devices (#687)
        if m.state == "waiting" and m.starting:
            row.update(state="waiting", parts=[_part("Connection", "waiting", (
                m.why or "").removeprefix(f"the {m.title.lower()} is "))])
        elif m.state == "waiting":
            row.update(state="fail", errors=[m.why or "the engine hasn't told patchbay how to reach it"])
        elif m.state == "shadowed":
            row.update(state="unknown", parts=[_part(
                "Connection", "unknown", "patchbay polls the source entry that you typed, so it doesn't "
                "check this engine")])
        elif probe:
            n = (expect or {}).get(m.role, 0)
            found = (_monitor(settings, now, added, n) if m.role == "monitor"
                     else _config_backup(settings, now, waiting, backups, n))
            polled = _poll_errors(lines or [], m.source)
            if waiting and m.role == "config-backup" and not found["problems"]:
                # what the last poll said while the engine had no listener
                polled = [l for l in polled
                          if "Connection refused" not in l and waiting.text not in l]
            row.update(fixes=found.get("fixes", []), version=found["version"], parts=found["parts"], last_work=found["last_work"],
                       idle=found.get("idle", False),
                       last_work_ago=_ago(found["last_work"], now),
                       errors=[*found["problems"], *polled])
            worst = max([WORST.get(p["state"], 0) for p in found["parts"]] + [0])
            if polled:
                worst = max(worst, 1)
            row["state"] = {0: "ok", 1: "warn", 2: "fail"}[worst]
            if found.get("waiting") and not worst:
                row["state"] = "waiting"
        # the engine's log says nothing about a password that patchbay can't read
        if row["state"] in ("warn", "fail") and (row["errors"] or not found.get("fault")):
            docker, podman = NEXT[m.role]
            row["next"] = {"docker": docker, "podman": podman}
        out.append(row)
    return out


def bundle(settings: Any, lines: list[str], env: dict, settings_toml: str | None,
           now: float | None = None, probe: bool = True,
           waiting: config_backup.Waiting | None = None,
           backups: Mapping[str, "backup_state.State"] | None = None,
           added: float | None = None,
           expect: Mapping[str, int] | None = None) -> dict:
    """The support bundle: what someone needs to help, and nothing that
    grants access. It holds versions, the stack revision, the health rows,
    recent errors, and the settings as the Settings export shows them
    (`settings_toml`, from `settings_store.to_toml`, which has no field for a
    credential). It never holds a credential, a token, config text, or a
    device's config, and every string passes `scrub`. patchbay can only
    remove what it knows as a credential: a note that you typed into a
    setting ships as it is, so read the file before you share it."""
    now = time.time() if now is None else now
    health = rows(settings, lines, now, probe, waiting, backups, added, expect)
    state = stack.view(env)
    doc = {
        "format": BUNDLE_FORMAT,
        "made": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "patchbay": __version__,
        "stack": None if state is None else {k: state[k] for k in
                                             ("revision", "ships", "behind", "newer", "unknown")},
        "engines": [{k: r[k] for k in ("role", "title", "managed", "state", "version", "parts",
                                       "errors")}
                    | {"last_work_ago": r["last_work_ago"],
                       # why each device has no good backup (#682): patchbay's words
                       "backups": [f"{b.name}: {b.text}" for b in r["fixes"]]}
                    for r in health],
        "rotation": {kind: {"state": (rotation.status(kind) or {}).get("state")}
                     for kind in rotation.KINDS} if rotation.available() else None,
        "poll_errors": [l[:300] for l in lines if l.startswith(("[fail]", "[warn]"))][:ERRORS_SHOWN * 3],
        "settings": settings_toml,
    }
    return scrub(doc, settings)


SECRET_MIN = 4      # a shorter one would take words out of the bundle


def _secrets(settings: Any) -> set[str]:
    """Every credential value that the loaded settings hold, the plugins'
    included, and the link file's token: the bundle replaces each wherever it
    turns up."""
    found = sources.plugin_secret_values(settings)      # by declaration (#644)
    for name, value in vars(settings).items():
        low = name.lower()
        if isinstance(value, str) and not low.endswith(("_file", "_path")) \
                and any(w in low for w in ("token", "pass", "secret", "key", "hash", "community")):
            found.add(value)
    try:
        found.add(managed.read_link().token)
    except managed.LinkProblem:
        pass
    return found


def scrub(value: Any, settings: Any) -> Any:
    """`value` with every known credential replaced, in every string."""
    cover = sources.coverer(_secrets(settings), "[removed]", SECRET_MIN)

    def walk(v: Any) -> Any:
        if isinstance(v, str):
            v = cover(v)
            return redact.hide_userinfo(v) or v
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [walk(x) for x in v]
        return v
    return walk(value)


def awaited(conn: sqlite3.Connection, doc: Mapping[str, Any], settings: Any) -> bool:
    """Whether the monitoring engine that the stack runs still lacks a device of
    patchbay's list (`doc`), or hasn't polled it yet, as of the last poll: a new
    or restored engine gets them one by one. Reads patchbay's database only."""
    from .dns_fallback import name_key

    if not any(m.role == "monitor" and m.state == "polled"
               for m in getattr(settings, "managed", ())):
        return False
    row = conn.execute(
        "SELECT payload FROM raw_payloads WHERE source = 'librenms' AND endpoint = 'devices' "
        "ORDER BY fetched_at DESC, rowid DESC LIMIT 1").fetchone()
    try:
        listed = json.loads(row[0]) if row else []
    except ValueError:
        listed = []
    have = {name_key(d.get("hostname")): d for d in listed if isinstance(d, dict)} \
        if isinstance(listed, list) else {}
    return any((there := have.get(name_key(d["name"]))) is None
               or d.get("polling") != "paused" and "last_polled" in there and not there["last_polled"]
               for d in doc.get("devices", ()) if "snmp" in d)
