"""The alert engine (ADR-0003, Decision 1): who hears about what is wrong.

`attention.py` stays the single source of what is wrong; this module turns
its items into stateful alerts. Each poll, `run()` diffs the current item
set against the `alerts` table and walks each key through the lifecycle:

    raise    key present now, absent before -> row inserted as `pending`
    active   held for the rule's `for` polls (default 1, so the same cycle)
    clear    key absent now, present before -> row marked cleared, kept
    event    a one-shot rule: raised, active and cleared in one cycle

Silences (#62, silences.py) add one state. An item a silence covers is
still stored, as `silenced`, and nothing is sent about it while it is:

    silence  pending or active -> silenced; no clear is sent, because the
             condition did not end. Kuma reads only `active`, so the
             monitor stops being held down on the same poll.
    hold     silenced and still covered -> stays silenced, text refreshed
    expire   silenced and no longer covered, condition still holds -> the
             same row raises as new: raised_at and the `for` count restart
             and the one notification is a `raise`, never a clear first
    end      silenced and the condition ends -> cleared; the clear is sent
             only if a raise was sent before the silence, so a receiver
             is never left firing and never hears of an unannounced alert

Disabling a rule closes its open alerts on the next poll, by the same
rule: one a receiver heard about gets a clear whose detail says "rule
disabled" (the condition may still hold), and Kuma, which follows state,
is released on the same push. Re-enabling it replays no event that
happened while it was off.

An item may carry `sample_ts`, the time of the sample it judged (the port
canary). Then a poll counts toward `for` only when the sample is newer than
the last one counted: one bad sample read on two polls is one look.

Every transition lands in `alert_events`, which is the History tab. What
the engine decides to send comes back as `Notification`s, each naming the
transports it goes to; an alert records the ones its notes went to, and
its clear goes to exactly those (#184). The caller hands
them to `dispatch()` after the poll transaction commits, so an unreachable
receiver never holds the database. `transports.WebhookDispatcher` sends
them (#61); with no dispatcher given, they are dropped.

Like `attention.py`, this imports no web framework: the poller calls it.
"""
from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass, field
from typing import Protocol

from . import db, silences
from .attention import (CABLE_RETAIN_DAYS, CANARY_CLEAR, CANARY_FLOOR, CANARY_FOR,
                        CANARY_MULTIPLIER, CANARY_WARMUP_H, DEVICE_DOWN_ROLES,
                        DEVICE_STALE_S, DOWN_STATES, EVENT_WINDOW_S,
                        GATEWAY_LOSS_PCT, STALE_SOURCE_KEY, attention_items)
from .place import device_label
from .silences import describe

# History retention: a quarter covers "has this happened before?", and the
# count cap bounds a flapping rule that would otherwise fill 90 days.
EVENT_KEEP_DAYS = 90
EVENT_KEEP_MAX = 10_000


@dataclass(frozen=True)
class Rule:
    category: str
    event: bool = False        # one-shot: notify and clear in the same cycle
    params: dict = field(default_factory=lambda: {"for": 1, "remind": 0})
    route: str | None = None   # None = the default route; 'none' = nowhere
    summary: str = ""          # when it fires, for the Rules tab


# What the Rules tab calls each parameter, with its unit. The keys are stored.
PARAM_LABELS = {
    "for": "polls in a row before alerting",
    "remind": "remind every (minutes, 0 = never)",
    "roles": "device roles to watch",
    "retain_days": "keep watching a missing cable (days)",
    "loss": "warn above this packet loss (%)",
    "idle_is_down": "count an idle tunnel as down",
    "floor": "lowest error rate that alerts (per second)",
    "multiplier": "alert at (times the usual rate)",
    "clear": "clear below (times the usual rate)",
    "warmup_h": "hours to learn the usual rate",
}


# The catalog (ADR-0003 Decision 4): every rule attention_items() runs. A
# new rule is one attention function and one row here, with tests. Severity
# is the item's own (slow link is crit or warn by speed); alert_rules.severity
# overrides it per site. Parameter defaults beyond `for` are attention.py's
# constants, so the rule and its catalog row cannot disagree.
RULES: dict[str, Rule] = {
    # hypervisor is watched by default (#60): a host powered off on purpose
    # is a silence, and a host that died unannounced takes its guests with it
    "device-down": Rule(
        category="device", params={"for": 1, "remind": 0, "roles": list(DEVICE_DOWN_ROLES)},
        summary="A device in a watched role reports a down state, or has not "
                "been reported for two hours. Held while the device's own "
                "source is stale and its stale-source alert can page: that "
                "alert then takes the device's severity and names it."),
    # a pulled cable keeps alerting after its link row expires (#79): the
    # known_cables record holds it until the port is up, the cable is
    # retired, or retain_days pass without it being seen up
    "link-down": Rule(
        category="link", params={"for": 1, "remind": 0, "retain_days": CABLE_RETAIN_DAYS},
        summary="A port on a stated cable (LLDP, UniFi, or declared) is down "
                "while its device is up, or its device stopped reporting it: "
                "a port that last read up counts once no source has reported "
                "it for two hours and two polls, while the rest of the device "
                "is reported. A cable between two infrastructure "
                "devices (switch, ap, firewall, router, hypervisor) still counts "
                "after nobody reports it, until its port is up again, it is "
                "retired from its alert, or the days set below pass without it "
                "being seen up. A cable to any other device clears when its report "
                "expires."),
    "gateway-degraded": Rule(
        category="gateway", params={"for": 1, "remind": 0, "loss": GATEWAY_LOSS_PCT},
        summary="Critical when the firewall reports a gateway down; warning "
                "when its packet loss is above the percentage below. Covers only "
                "gateways that the firewall monitors, and not one that "
                "someone marked as down there."),
    # informs on the attention list but routes nowhere (ADR-0003 Decision
    # 4): a legitimately slow port is a silence, not a page, and a config
    # change is news, not an incident
    "slow-link": Rule(
        category="link", route="none",
        summary="A link runs at 100M or slower."),
    "config-changed": Rule(
        category="config", event=True, params={}, route="none",
        summary="A device's stored configuration changed. Each change stays "
                f"on the Active tab for {EVENT_WINDOW_S // 3600} hours, then "
                "leaves on its own."),
    "ipam-drift": Rule(
        category="ipam", summary="IPAM records and the network disagree."),
    "librenms-pin": Rule(
        category="ipam",
        summary="While LibreNMS devices are pinned to their DNS addresses, the last poll "
                "left LibreNMS pins to fix: a pin that differs from DNS, a device DNS has no "
                "answer for, a write that failed, or DNS and IPAM giving different addresses; "
                "or LibreNMS refuses patchbay's writes, said once for every device waiting. "
                "Drift lists them with the reasons. It clears when a write succeeds and "
                "nothing is left to fix, or with the mode off."),
    "expected-tunnel-missing": Rule(
        category="tunnel", params={"for": 1, "remind": 0, "idle_is_down": True},
        summary="A tunnel declared on the Tunnels tab is absent, not up, or "
                "has not been reported for two hours. A WireGuard tunnel with a stale "
                "handshake (idle) counts as down, unless you set that to no below. "
                "A pfSense WireGuard tunnel whose gateway isn't monitored raises nothing: "
                "patchbay can't tell whether it's up."),
    "stale-source": Rule(
        category="source",
        summary="A configured data source has had no successful collection "
                "for 15 minutes, or has never had one. One alert per source."),
    "engine-empty": Rule(
        category="source",
        summary="The monitoring engine or the config backup engine that the stack "
                "runs listed no devices at the last poll, though Settings has some "
                "for it. One alert per engine."),
    "snapshot-failed": Rule(
        category="source", event=True, params={},
        summary="The daily, a manual, or an alert snapshot failed, or was not "
                "delivered off-host. Each failure stays on the Active tab for "
                f"{EVENT_WINDOW_S // 3600} hours, then leaves on its own."),
    # a port's error rate orders of magnitude above its own baseline (#64,
    # ADR-0003 Decision 5); `for` 2 so one bad sample is quiet. Discards are
    # collected but not judged (#83, #86)
    "port-canary": Rule(
        category="port",
        params={"for": CANARY_FOR, "remind": 0, "floor": CANARY_FLOOR,
                "multiplier": CANARY_MULTIPLIER, "clear": CANARY_CLEAR,
                "warmup_h": CANARY_WARMUP_H},
        summary="A port's error rate is at least the set multiple of its usual "
                "rate (95th percentile of the past week, less the last hour) "
                "and at least the lowest rate set below. It clears below the clear "
                "multiple. Until the port has enough hours of samples, only the "
                "lowest rate counts. Discard rates are collected but not judged."),
    "chosen-role-missing": Rule(
        category="device", route="none",
        summary="A role that you chose for a device names no device in patchbay, so it does "
                "nothing. The device probably has a new name. Checked only while every "
                "data source answers."),
    # an alert transport that failed three polls running (#61); routed by
    # default like any rule, which reaches the other transports when the
    # default is not the one that is failing
    "transport-failing": Rule(
        category="source",
        summary="An alert transport failed to deliver on three polls in a row."),
}

# A rule that is not in the catalog (a third-party or synthetic item) gets
# the plainest behavior rather than being dropped.
_DEFAULT_RULE = Rule(category="")

# Rules whose items an unreachable device would multiply: one unplugged
# switch is one alert, not one per cable (ADR-0003, fixed inhibition). The
# link-down rule names both cable ends in `ports` for this. A tunnel item
# is held while the firewall that terminates it is in down_devices (down or
# stale): the device alert already says so. A port canary names its one
# port, so a flood on a box that then dies holds, not clears.
_INHIBITED_BY_DOWN_DEVICE = {"link-down", "expected-tunnel-missing", "port-canary"}

# Rules whose items a stale source would multiply (#202): when a collector
# stops answering, every device it alone reports goes unreported, and one
# outage would page once per device, each blaming the device. The item
# names the stale source (attention._device_down) only where the
# stale-source item can carry the page, at the held item's severity
# (attention._hold_for_stale_sources). A device its source reports down
# is not held.
_INHIBITED_BY_STALE_SOURCE = {"device-down"}

# The clear detail for the pre-#183 stale-source summary (STALE_SOURCE_KEY)
_REPLACED = "replaced by one alert per source"

# where record_first_seen kept its timestamps before the alerts table; read
# once so an upgrade does not reset every item's "for" to new
_LEGACY_FIRST_SEEN = "alert_first_seen"


@dataclass(frozen=True)
class Notification:
    kind: str                  # raise | escalate | remind | clear | event
    key: str
    rule: str
    severity: str
    text: str
    href: str
    raised_at: float
    route: str | None
    detail: str = ""           # why, when the kind alone does not say
    noted_at: float = 0.0      # the poll that decided it: delivery order
    # the transport ids it goes to, decided with the note (#184): a clear's
    # are every transport the alert's raise, escalates, and reminds went
    # to. None (a note queued before #184): routed by `route` at dispatch.
    to: tuple[int, ...] | None = None


class Dispatcher(Protocol):
    def send(self, notes: list[Notification]) -> None: ...


class NullDispatcher:
    """Drops every notification. `transports.WebhookDispatcher` implements
    the same `send`."""

    def send(self, notes: list[Notification]) -> None:
        return None


def seed_rules(conn: sqlite3.Connection, catalog: dict[str, Rule] = RULES) -> None:
    """Insert catalog defaults for rules the table lacks. Existing rows are
    the site's edits and are never overwritten; a rule added in a later
    release appears on the next poll."""
    for name, rule in catalog.items():
        conn.execute(
            "INSERT OR IGNORE INTO alert_rules (name, params, route) VALUES (?, ?, ?)",
            (name, json.dumps(rule.params), rule.route))


# Re-notification interval, in minutes, kept in a rule's params as `remind`
# (0 = never). A year is the ceiling the form accepts; the engine reads
# whatever is stored without trusting it (see `remind_minutes`).
REMIND_MAX_MIN = 525_600


def remind_minutes(raw) -> float | None:
    """The stored `remind` as minutes, or None for never. A missing, zero,
    negative, non-numeric, or non-finite value means never: a damaged row
    must not stop the engine (the `attention.rule_params` doctrine)."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        minutes = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return minutes if math.isfinite(minutes) and minutes > 0 else None


def _remind_shown(raw) -> int | float:
    """What the Rules tab shows for a stored value: whole minutes, or 0."""
    minutes = remind_minutes(raw)
    if minutes is None:
        return 0
    return int(minutes) if minutes == int(minutes) else minutes


SEVERITIES = ("crit", "warn", "info")
_RANK = {"info": 1, "warn": 2, "crit": 3}


def rule_settings(conn: sqlite3.Connection,
                  catalog: dict[str, Rule] = RULES) -> list[dict]:
    """What the Rules tab shows: each catalog rule with its stored enable,
    severity override, and route, and the parameters a site can edit (the
    catalog's own keys) at their effective values. Read-only: a rule with
    no stored row shows its catalog defaults (the poll and every save seed
    the rows), so a GET never needs SQLite's write lock (#109)."""
    config = _config(conn, catalog)
    out = []
    for name, rule in catalog.items():
        cfg = config.get(name, {})
        stored = cfg.get("params", {})
        out.append({
            "name": name, "category": rule.category, "event": rule.event,
            "summary": rule.summary,
            "enabled": cfg.get("enabled", True), "severity": cfg.get("severity"),
            "route": cfg.get("route", rule.route),
            "params": {k: (_remind_shown(stored.get(k, v)) if k == "remind"
                           else stored.get(k, v))
                       for k, v in rule.params.items()},
        })
    return out


def _parse_param(key: str, default, raw: str):
    """One form value, read as the type of the catalog default. The checks
    are the ones a rule needs to keep running: a role list that watches
    nothing is a disabled rule, which the enable box already says."""
    raw = raw.strip()
    name = PARAM_LABELS.get(key, key)
    if isinstance(default, list):
        roles = [r.strip().lower() for r in raw.split(",") if r.strip()]
        if not roles:
            raise ValueError(f"{name}: name at least one, or disable the rule")
        return roles
    if isinstance(default, bool):   # before int: bool subclasses int
        v = raw.lower()
        if v in ("1", "true", "on", "yes"):
            return True
        if v in ("0", "false", "off", "no"):
            return False
        raise ValueError(f"{name}: yes or no")
    if key == "remind":
        try:
            n = int(raw)
        except ValueError:
            raise ValueError(f"{name}: whole minutes, 0 for never") from None
        if not 0 <= n <= REMIND_MAX_MIN:
            raise ValueError(f"{name}: 0 (never) to {REMIND_MAX_MIN} minutes")
        return n
    if isinstance(default, int):
        try:
            n = int(raw)
        except ValueError:
            raise ValueError(f"{name}: a whole number") from None
        if n < 1:
            raise ValueError(f"{name}: at least 1")
        return n
    if isinstance(default, float):
        try:
            x = float(raw.rstrip("% "))
        except ValueError:
            raise ValueError(f"{name}: a number") from None
        if not 0 <= x <= 100:
            raise ValueError(f"{name}: a percentage from 0 to 100")
        return x
    return raw


def update_rule(conn: sqlite3.Connection, name: str, form: dict[str, str],
                catalog: dict[str, Rule] = RULES) -> None:
    """Apply one Rules-tab form: enabled, severity override, and the rule's
    parameters. The route is not edited here (the Transports tab owns it),
    and stored keys the form does not carry are kept.
    Raises KeyError for an unknown rule and ValueError for a bad value,
    before writing anything."""
    rule = catalog[name]
    severity = (form.get("severity") or "").strip() or None
    if severity is not None and severity not in SEVERITIES:
        raise ValueError(f"severity: one of {', '.join(SEVERITIES)}, or the rule's own")
    parsed = {k: _parse_param(k, v, form[f"param_{k}"])
              for k, v in rule.params.items() if f"param_{k}" in form}
    seed_rules(conn, catalog)
    row = conn.execute("SELECT params FROM alert_rules WHERE name = ?", (name,)).fetchone()
    try:
        params = json.loads(row["params"] or "{}")
    except ValueError:
        params = {}
    if not isinstance(params, dict):
        params = {}
    params.update(parsed)
    # switching a rule on stamps the moment: an event that happened while it
    # was off is not replayed as news (attention._apply_rule_settings)
    enabled = 1 if form.get("enabled") else 0
    conn.execute("UPDATE alert_rules SET enabled_at = CASE WHEN ? = 1 AND enabled = 0 "
                 "THEN ? ELSE enabled_at END, enabled = ?, severity = ?, params = ? "
                 "WHERE name = ?",
                 (enabled, db.now(), enabled, severity, json.dumps(params), name))


def _config(conn: sqlite3.Connection, catalog: dict[str, Rule]) -> dict[str, dict]:
    """Effective per-rule settings: catalog defaults under the stored row."""
    out = {}
    for r in conn.execute("SELECT * FROM alert_rules"):
        try:
            params = json.loads(r["params"] or "{}")
        except ValueError:
            params = {}
        if not isinstance(params, dict):   # `null` or `[]`: damaged, not fatal
            params = {}
        out[r["name"]] = {"enabled": bool(r["enabled"]), "severity": r["severity"],
                          "params": params, "route": r["route"]}
    return out


def _rule_for(name: str, catalog: dict[str, Rule], config: dict[str, dict]) -> dict:
    rule = catalog.get(name, _DEFAULT_RULE)
    cfg = config.get(name, {})
    params = {**rule.params, **cfg.get("params", {})}
    try:
        for_polls = max(1, int(params.get("for") or 1))
    except (TypeError, ValueError):
        for_polls = 1
    return {
        "enabled": cfg.get("enabled", True),
        "severity": cfg.get("severity"),
        "for": for_polls,
        "remind": remind_minutes(params.get("remind")),
        "event": rule.event,
        "route": cfg.get("route", rule.route),
    }


def down_devices(conn: sqlite3.Connection, now: float) -> set[str]:
    """Devices that are not on the network: a down state, or stale. The same
    definition the rail's device totals use, so inhibition and the counts
    agree about which boxes are gone."""
    cutoff = now - DEVICE_STALE_S
    return {r["name"] for r in conn.execute("SELECT name, status, last_seen FROM devices")
            if (r["last_seen"] or 0) < cutoff
            or (r["status"] or "").lower() in DOWN_STATES}


def paused_devices(conn: sqlite3.Connection, now: float) -> set[str]:
    """The down devices whose polling is paused (the engine's disable flag,
    #552) and that are not stale: the ones the rail counts as paused, not
    down. The engine holds alerts at them as at any down device (#575)."""
    cutoff = now - DEVICE_STALE_S
    return {r["name"] for r in conn.execute("SELECT name, status, last_seen FROM devices")
            if (r["last_seen"] or 0) >= cutoff
            and (r["status"] or "").lower() == "disabled"}


def held_by(item: dict, down: set[str]) -> list[str]:
    """The down devices that hold `item` back, sorted: empty unless the
    rule is one an unreachable device would multiply. Items name their
    ports as `ports: [(device, interface), ...]`."""
    if item.get("rule") not in _INHIBITED_BY_DOWN_DEVICE:
        return []
    return sorted({dev for dev, _ in item.get("ports") or () if dev in down})


def held_by_source(item: dict) -> str | None:
    """The stale source that holds `item` back (#202), or None: set only on
    a device-down item whose device went unreported while its own source
    was stale. Items name it as `stale_source`."""
    if item.get("rule") not in _INHIBITED_BY_STALE_SOURCE:
        return None
    return item.get("stale_source") or None


def inhibited(item: dict, down: set[str]) -> bool:
    """Fixed rules: a link-down item at a port of a down device says nothing
    the device's own alert does not, and a device-down item for a device
    its stale source stopped reporting says nothing the stale-source alert
    does not."""
    return bool(held_by(item, down)) or held_by_source(item) is not None


def held_text(item: dict, down: set[str],
              paused: set[str] | frozenset[str] = frozenset()) -> str:
    """"held: sw1 is down", "held: sw1 is paused", or "held: librenms is
    stale" for an item the engine holds, else "": the tag the Active tab and
    Overview show, so the gap between their count and the rail badge (the
    engine's count) reads as a rule, not a mismatch. A device in `paused`
    reads as paused, as the rail and the device page show it (#575)."""
    source = held_by_source(item)
    if source is not None:
        return f"held: {source} is stale"
    devs = held_by(item, down)
    if not devs:
        return ""
    parts = []
    for state, names in (("down", [d for d in devs if d not in paused]),
                         ("paused", [d for d in devs if d in paused])):
        if names:
            verb = "is" if len(names) == 1 else "are"
            parts.append(f"{', '.join(device_label(n) for n in names)} {verb} {state}")
    return "held: " + " and ".join(parts)


def _about(item: dict) -> str:
    """What an item is about, as stored in `alerts.about`: the `devices` and
    `ports` a silence matches on (silences.covers). The row keeps them so
    the rail badge can apply a silence saved between polls (#153). It keeps
    the stale source that holds a device-down item too (#202), so the badge
    holds it as the engine does: only a poll can find a source fresh again,
    and that poll rewrites `about`."""
    about = {"devices": sorted(set(item.get("devices") or ())),
             "ports": [list(p) for p in item.get("ports") or ()]}
    if held_by_source(item) is not None:
        about["stale_source"] = item["stale_source"]
    return json.dumps(about)


def _keep_about(conn, row_id: int, about: str) -> None:
    """Refresh a row's `about` on a path that otherwise leaves the row alone
    (a fired event, a held alert); a no-op write when it is current."""
    conn.execute("UPDATE alerts SET about = ? WHERE id = ? AND about IS NOT ?",
                 (about, row_id, about))


def _event(conn, alert_id, ts, event, a, detail=None):
    conn.execute(
        "INSERT INTO alert_events (alert_id, ts, event, key, rule, category, "
        "severity, text, href, detail) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (alert_id, ts, event, a["key"], a["rule"], a["category"], a["severity"],
         a["text"], a["href"], detail))


def _note(kind: str, a, raised_at: float, route, now: float,
          detail: str = "", *, to) -> Notification:
    return Notification(kind=kind, key=a["key"], rule=a["rule"], severity=a["severity"],
                        text=a["text"] or "", href=a["href"] or "",
                        raised_at=raised_at, route=route, detail=detail,
                        noted_at=now, to=tuple(sorted(to)))


def receivers_of(raw) -> set[int] | None:
    """`alerts.receivers` as a set of transport ids; None when there is no
    usable record (a row from before #184, or a damaged value)."""
    if raw is None:
        return None
    try:
        got = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(got, list) or not all(
            isinstance(t, int) and not isinstance(t, bool) for t in got):
        return None
    return set(got)


def _router(conn: sqlite3.Connection):
    # transports imports this module for Notification; import it late
    from .transports import Router
    return Router.load(conn)


def _heard(row, route_to, rule: dict) -> set[int]:
    """The transports an open alert's notes went to. A row a receiver heard
    about but that has no record (raised before #184) falls back to
    today's route and its queued notes (`Router.legacy`), once: the caller
    stores it, and from then on the record, not the route, decides who
    hears the clear."""
    got = receivers_of(row["receivers"])
    if got is not None:
        return got
    if row["last_notified_at"] is None:
        return set()
    return route_to.legacy(row["key"], rule["route"])


def _dump(heard: set[int]) -> str:
    return json.dumps(sorted(heard))


def evaluate(conn: sqlite3.Connection, items: list[dict], *,
             now: float | None = None,
             catalog: dict[str, Rule] = RULES) -> list[Notification]:
    """Diff `items` against the open alerts and apply the lifecycle. Returns
    the notifications due this cycle; nothing is sent here. The caller owns
    the transaction, the same contract as the collectors."""
    now = db.now() if now is None else now
    seed_rules(conn, catalog)
    config = _config(conn, catalog)
    down = down_devices(conn, now)
    legacy = _legacy_first_seen(conn)
    notes: list[Notification] = []

    open_ = {r["key"]: r for r in conn.execute(
        "SELECT * FROM alerts WHERE state != 'cleared'")}
    seen: set[str] = set()
    held: set[str] = set()
    route_to = _router(conn)
    # who heard each open alert (#184). A row from before the record gets
    # today's routing stored now, on the first poll after the upgrade.
    heard: dict[str, set[int]] = {}
    stored: set[str] = set()   # keys whose row holds a record
    for key, row in open_.items():
        heard[key] = _heard(row, route_to, _rule_for(row["rule"], catalog, config))
        if receivers_of(row["receivers"]) is not None:
            stored.add(key)
        elif row["last_notified_at"] is not None:
            conn.execute("UPDATE alerts SET receivers = ? WHERE id = ?",
                         (_dump(heard[key]), row["id"]))
            stored.add(key)

    def tell(kind: str, a, raised_at: float, route, row_id: int | None = None) -> None:
        """Queue one note to the transports its route reaches now, and add
        them to the alert's receivers. A note that reaches nobody is
        recorded too, so its clear does not fall back to the route."""
        key = a["key"]
        to = route_to(key, route, a["severity"])
        notes.append(_note(kind, a, raised_at, route, now, to=to))
        if row_id is None:
            return
        mine = heard.setdefault(key, set())
        if key not in stored or not set(to) <= mine:
            mine |= set(to)
            stored.add(key)
            conn.execute("UPDATE alerts SET receivers = ? WHERE id = ?",
                         (_dump(mine), row_id))

    for it in items:
        key = it["key"]
        # two rows can yield one key (a link reported by two sources); the
        # second must not insert a second open alert and abort the cycle
        if key in seen or key in held:
            continue
        name = it.get("rule") or it["category"]
        rule = _rule_for(name, catalog, config)
        if not rule["enabled"]:
            continue
        silence = it.get("silenced")
        if silence:
            # checked before inhibition: an operator's silence must release
            # a Kuma monitor even while a down device holds the item
            seen.add(key)
            _silenced(conn, it, name, rule, open_.get(key), silence, now)
            continue
        if inhibited(it, down):
            # neither raised nor cleared: when the device or source returns,
            # a condition that still holds picks up where it was. Its open
            # row still learns what it is about, for the badge's match.
            held.add(key)
            if key in open_:
                _keep_about(conn, open_[key]["id"], _about(it))
            continue
        seen.add(key)
        a = {"key": key, "rule": name, "category": it["category"],
             "severity": rule["severity"] or it["severity"],
             "text": it.get("text"), "href": it.get("href")}

        if rule["event"]:
            # a one-shot key fires once; the rule keys each occurrence
            # uniquely, and a repeat of a fired key is the same occurrence.
            # Dedupe reads `alerts`, whose cleared rows prune at 90 days, so
            # a key reused across occurrences would fire again after that.
            fired = conn.execute("SELECT id, active_at FROM alerts WHERE key = ?",
                                 (key,)).fetchone()
            if fired:
                _keep_about(conn, fired["id"], _about(it))
                if fired["active_at"] is None:
                    # silenced when it fired, since unsilenced: visible again,
                    # and never replayed as news. `active_at` is what marks it
                    # visible, so the rail badge follows the silence both ways.
                    conn.execute("UPDATE alerts SET active_at = ? WHERE id = ?",
                                 (now, fired["id"]))
                continue
            # it happened when it happened, not when this poll read it
            at = it.get("at") or now
            cur = conn.execute(
                "INSERT INTO alerts (key, rule, category, severity, state, polls, "
                "raised_at, active_at, cleared_at, last_notified_at, text, href, about) "
                "VALUES (?,?,?,?, 'cleared', 1, ?,?,?,?,?,?,?)",
                (key, name, a["category"], a["severity"], at, now, now, now,
                 a["text"], a["href"], _about(it)))
            for ev in ("raised", "active", "cleared"):
                _event(conn, cur.lastrowid, now, ev, a)
            tell("event", a, at, rule["route"])
            continue

        row = open_.get(key)
        if row is not None and row["state"] == "silenced":
            # the silence expired or was removed while the condition held:
            # it raises as new on the same row, so the receiver hears one
            # raise and no clear for a condition that never ended. A pending
            # re-raise keeps last_notified_at: a receiver that heard the
            # first raise must still hear the clear if it ends before `for`.
            state = "active" if rule["for"] <= 1 else "pending"
            conn.execute(
                "UPDATE alerts SET severity=?, text=?, href=?, polls=1, state=?, "
                "raised_at=?, active_at=?, last_notified_at=?, sample_ts=?, about=? "
                "WHERE id=?",
                (a["severity"], a["text"], a["href"], state, now,
                 now if state == "active" else None,
                 now if state == "active" else row["last_notified_at"],
                 it.get("sample_ts"), _about(it), row["id"]))
            _event(conn, row["id"], now, "raised", a, "silence ended")
            if state == "active":
                _event(conn, row["id"], now, "active", a)
                tell("raise", a, now, rule["route"], row["id"])
            continue
        if row is None:
            raised = legacy.get(key, now)
            state = "active" if rule["for"] <= 1 else "pending"
            cur = conn.execute(
                "INSERT INTO alerts (key, rule, category, severity, state, polls, "
                "raised_at, active_at, last_notified_at, text, href, sample_ts, about) "
                "VALUES (?,?,?,?,?, 1, ?,?,?,?,?,?,?)",
                (key, name, a["category"], a["severity"], state, raised,
                 now if state == "active" else None,
                 now if state == "active" else None, a["text"], a["href"],
                 it.get("sample_ts"), _about(it)))
            _event(conn, cur.lastrowid, now, "raised", a)
            if state == "active":
                _event(conn, cur.lastrowid, now, "active", a)
                tell("raise", a, raised, rule["route"], cur.lastrowid)
            continue

        # still firing: refresh what the item says now (a stale source's
        # age, a slow link's tier) and count the poll toward `for`. An item
        # that names its sample counts only a sample newer than the last
        # one counted: the same sample read again is not a second poll.
        sample = it.get("sample_ts")
        fresh = sample is None or row["sample_ts"] is None or sample > row["sample_ts"]
        sample = sample if fresh else row["sample_ts"]
        polls = row["polls"] + (1 if fresh else 0)
        state, active_at, notified = row["state"], row["active_at"], row["last_notified_at"]
        if state == "pending" and polls >= rule["for"]:
            state, active_at, notified = "active", now, now
            _event(conn, row["id"], now, "active", a)
            tell("raise", a, row["raised_at"], rule["route"], row["id"])
        elif (state == "active"
              and _RANK.get(a["severity"], 0) > _RANK.get(row["severity"], 0)):
            # a rise (a lossy gateway going down) is news the receiver has
            # not had; a drop is not, and waits for the clear
            notified = now
            _event(conn, row["id"], now, "escalated", a,
                   f"{row['severity']} -> {a['severity']}")
            tell("escalate", a, row["raised_at"], rule["route"], row["id"])
        elif (state == "active" and rule["remind"]
              and now - (notified or active_at or now) >= rule["remind"] * 60):
            notified = now
            tell("remind", a, row["raised_at"], rule["route"], row["id"])
        conn.execute(
            "UPDATE alerts SET severity=?, text=?, href=?, polls=?, state=?, "
            "active_at=?, last_notified_at=?, sample_ts=?, about=? WHERE id=?",
            (a["severity"], a["text"], a["href"], polls, state, active_at,
             notified, sample, _about(it), row["id"]))

    # The pre-#183 stale-source summary stays open while a per-source
    # alert that replaces it is still pending (a `for` above 1), so a
    # receiver and Kuma see no gap between the two
    pending_split = conn.execute(
        "SELECT 1 FROM alerts WHERE rule = 'stale-source' AND key LIKE ? "
        "AND state = 'pending'", (f"{STALE_SOURCE_KEY}:%",)).fetchone()
    for key, row in open_.items():
        if key in seen or key in held:
            continue
        if key == STALE_SOURCE_KEY and pending_split:
            continue
        conn.execute("UPDATE alerts SET state='cleared', cleared_at=? WHERE id=?",
                     (now, row["id"]))
        rule = _rule_for(row["rule"], catalog, config)
        # An alert no receiver heard about (silenced or pending from the
        # start) clears as history, not news. One that was announced before
        # a silence, or before a pending re-raise, gets its clear: otherwise
        # a receiver that heard the raise would be left firing forever. A
        # disabled rule says nothing about the condition, which may still
        # hold, so its clear says why: "rule disabled", not fixed. The clear
        # goes to every transport that heard the alert, whatever its route
        # and severity say now (#184): a raise at crit on a crit-only route
        # clears from warn, and a route changed meanwhile still closes the
        # receiver the raise reached.
        # The pre-#183 stale-source summary closes once, after the upgrade,
        # on the poll where every source still stale has raised under its
        # own key. Its clear says it was replaced, not fixed.
        retired = key == STALE_SOURCE_KEY
        announced = row["last_notified_at"] is not None
        if not announced:
            detail = (_REPLACED if retired
                      else "rule disabled" if not rule["enabled"]
                      else "silenced" if row["state"] == "silenced" else "never active")
            _event(conn, row["id"], now, "cleared", row, detail)
            continue
        detail = (_REPLACED if retired
                  else "" if rule["enabled"] else "rule disabled")
        _event(conn, row["id"], now, "cleared", row, detail or None)
        notes.append(_note("clear", row, row["raised_at"], rule["route"], now, detail,
                           to=heard.get(key, set())))

    if legacy:
        conn.execute("DELETE FROM app_state WHERE key = ?", (_LEGACY_FIRST_SEEN,))
    return notes


def _silenced(conn, it: dict, name: str, rule: dict, row, silence: dict,
              now: float) -> None:
    """One silenced item: stored and marked, never notified."""
    a = {"key": it["key"], "rule": name, "category": it["category"],
         "severity": rule["severity"] or it["severity"],
         "text": it.get("text"), "href": it.get("href")}
    why = describe(silence) + (f": {silence['reason']}" if silence.get("reason") else "")
    if rule["event"]:
        # a one-shot fires once whether or not anyone hears it, so a later
        # unsilence does not replay an occurrence that is already past
        fired = conn.execute("SELECT id, active_at FROM alerts WHERE key = ?",
                             (it["key"],)).fetchone()
        if fired:
            _keep_about(conn, fired["id"], _about(it))
            if fired["active_at"] is not None:   # silenced after it fired
                conn.execute("UPDATE alerts SET active_at = NULL WHERE id = ?",
                             (fired["id"],))
            return
        # stamped when it happened, as an unsilenced event is: the badge's
        # 24-hour window and the rule's switch-on test read raised_at, and
        # the tab reads the same moment from the item (#153)
        cur = conn.execute(
            "INSERT INTO alerts (key, rule, category, severity, state, polls, "
            "raised_at, cleared_at, text, href, about) "
            "VALUES (?,?,?,?, 'cleared', 1, ?,?,?,?,?)",
            (it["key"], name, a["category"], a["severity"], it.get("at") or now, now,
             a["text"], a["href"], _about(it)))
        _event(conn, cur.lastrowid, now, "silenced", a, why)
        _event(conn, cur.lastrowid, now, "cleared", a, "silenced")
        return
    if row is None:
        cur = conn.execute(
            "INSERT INTO alerts (key, rule, category, severity, state, polls, "
            "raised_at, text, href, about) VALUES (?,?,?,?, 'silenced', 1, ?,?,?,?)",
            (it["key"], name, a["category"], a["severity"], now, a["text"], a["href"],
             _about(it)))
        _event(conn, cur.lastrowid, now, "silenced", a, why)
        return
    conn.execute("UPDATE alerts SET severity=?, text=?, href=?, polls=?, "
                 "state='silenced', about=? WHERE id=?",
                 (a["severity"], a["text"], a["href"], row["polls"] + 1, _about(it),
                  row["id"]))
    if row["state"] != "silenced":
        _event(conn, row["id"], now, "silenced", a, why)


def clear_settled(conn: sqlite3.Connection, key: str, detail: str,
                  now: float | None = None,
                  catalog: dict[str, Rule] = RULES) -> list[Notification]:
    """Clear one open alert because the operator settled it (a retired
    cable, #79), not because the condition ended. The silence rule applies:
    an alert a receiver heard about (last_notified_at set) gets its clear,
    or a generic receiver would stay firing; one never announced clears as
    history only. Returns the notification due, for the caller to dispatch
    after commit; empty when nothing is open under `key` or nothing is due."""
    now = db.now() if now is None else now
    row = conn.execute("SELECT * FROM alerts WHERE key = ? AND state != 'cleared'",
                       (key,)).fetchone()
    if row is None:
        return []
    conn.execute("UPDATE alerts SET state='cleared', cleared_at=? WHERE id=?",
                 (now, row["id"]))
    _event(conn, row["id"], now, "cleared", row, detail)
    if row["last_notified_at"] is None:
        return []
    rule = _rule_for(row["rule"], catalog, _config(conn, catalog))
    return [_note("clear", row, row["raised_at"], rule["route"], now, detail,
                  to=_heard(row, _router(conn), rule))]


def _legacy_first_seen(conn: sqlite3.Connection) -> dict[str, float]:
    raw = db.get_state(conn, _LEGACY_FIRST_SEEN)
    try:
        seen = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return seen if isinstance(seen, dict) else {}


def run(conn: sqlite3.Connection, settings, *, now: float | None = None) -> list[Notification]:
    """The poll-path entry: evaluate the attention rules and apply the
    lifecycle. A savepoint keeps a bug here from committing half a diff or
    discarding the poll's data; the caller commits and then dispatches."""
    conn.execute("SAVEPOINT alerting")
    try:
        items, _ = attention_items(conn, settings, now=now)
        notes = evaluate(conn, items, now=now)
        conn.execute("RELEASE alerting")
    except Exception:
        conn.execute("ROLLBACK TO alerting")
        conn.execute("RELEASE alerting")
        raise
    return notes


def dispatch(notes: list[Notification], dispatcher: Dispatcher | None = None) -> None:
    """Hand the cycle's notifications to the transports. Called after the
    poll transaction commits; route `none` never leaves the process, except
    a clear for receivers that heard the alert before its rule was routed
    nowhere (#184). The
    dispatcher runs even when nothing is due: a Kuma transport pushes its
    state every cycle, which is what makes it a dead-man switch."""
    (dispatcher or NullDispatcher()).send(
        [n for n in notes if n.route != "none" or n.to])


def open_count(conn: sqlite3.Connection, now: float | None = None) -> dict[str, int]:
    """The rail badge's number (#118): the engine's own rows with the
    operator's current settings applied, cheap reads of small tables — never
    an `attention_items` run, since the rail renders on every page. Returns
    {severity: n}, empty when nothing counts. It counts what the engine
    pages about, and lists what the Active tab does:

    - open alerts, pending and active;
    - one-shot events (config-changed, snapshot-failed) inside the tab's
      window, which the engine stores as already cleared. An event older
      than its rule's last switch-on is hidden, as `_apply_rule_settings`
      hides it.

    Three settings apply at read time, so the badge moves with the tab when
    you change one between polls:

    - silences (#153): each row is matched against the live silences by
      `silences.apply`, the code the Active tab uses, on the key, category,
      and the devices and ports the poll stored in `about`. A silence you
      add, delete, or that expires counts at once, for open alerts and
      events alike. A silenced row that no silence covers any more counts
      again unless a down device or a stale source holds it, because that
      is what the next poll does with it (`evaluate` re-raises it, or holds
      it);
    - a rule switched off leaves the count at once;
    - the severity override applies, as on the tab.

    What remains different, by design or by timing:

    - an item the engine holds while its device is down (`held_by`) or
      its source is stale (`held_by_source`) is on the tab, tagged "held",
      and not in the count. An alert that was already open when the hold
      began is in both, because the engine keeps it as it was;
    - anything only the attention rules can decide waits for the next
      poll: a new item, a condition that ends, a rule switched on, and a
      rule parameter changed show on the tab first;
    - an event whose source row was deleted stays counted until its
      24-hour window ends;
    - a row stored before `about` existed keeps the last poll's answer,
      except that a key or category silence added since applies at once.
      The first poll after the upgrade stores `about` on every open row
      whose item is still listed, held ones included, and on every event
      row whose item is.

    Two selects joined by UNION ALL: open rows come through the partial
    index on `state != 'cleared'`, events through the index on `raised_at`,
    so cleared history never costs a scan. The silences read happens only
    when a row is in either."""
    now = db.now() if now is None else now
    events = tuple(n for n, r in RULES.items() if r.event)
    marks = ",".join("?" * len(events))
    cols = ("COALESCE(NULLIF(r.severity, ''), a.severity) AS sev, a.key, a.rule, "
            "a.category, a.state, a.active_at, a.about "
            "FROM alerts a LEFT JOIN alert_rules r ON r.name = a.rule ")
    rows = conn.execute(
        f"SELECT {cols}"
        " WHERE a.state != 'cleared' AND COALESCE(r.enabled, 1) = 1"
        " UNION ALL"
        f" SELECT {cols}"
        f" WHERE a.state = 'cleared' AND a.raised_at >= ? AND a.rule IN ({marks})"
        "  AND a.raised_at >= COALESCE(r.enabled_at, 0)"
        "  AND COALESCE(r.enabled, 1) = 1",
        (now - EVENT_WINDOW_S, *events)).fetchall()
    if not rows:
        return {}
    items = [_badge_item(r) for r in rows]
    silences.apply(conn, items, now)
    down: set[str] | None = None
    out: dict[str, int] = {}
    for r, it in zip(rows, items):
        if it["about"] is None:
            # stored before #153: device and port silences are the poll's
            counts = (not it["silenced"]
                      and (r["state"] in ("pending", "active")
                           or (r["state"] == "cleared" and r["active_at"] is not None)))
        elif it["silenced"]:
            counts = False
        elif r["state"] == "silenced":
            if down is None:
                down = down_devices(conn, now)
            counts = not inhibited(it, down)
        else:
            counts = True
        if counts:
            out[r["sev"]] = out.get(r["sev"], 0) + 1
    return out


def _badge_item(row) -> dict:
    """An alert row as the item fields a silence matches on (silences.covers)
    and inhibition reads (held_by, held_by_source)."""
    try:
        about = json.loads(row["about"]) if row["about"] else None
    except ValueError:
        about = None
    if not isinstance(about, dict):
        about = None
    source = (about or {}).get("stale_source")
    return {"key": row["key"], "rule": row["rule"], "category": row["category"],
            "about": about,
            "devices": (about or {}).get("devices") or [],
            "stale_source": source if isinstance(source, str) else None,
            "ports": [p for p in (about or {}).get("ports") or ()
                      if isinstance(p, list) and len(p) == 2]}


def prune_history(conn: sqlite3.Connection, now: float | None = None) -> None:
    """Retention for the history: events older than EVENT_KEEP_DAYS go, then
    all but the newest EVENT_KEEP_MAX. Cleared alerts age out on the same
    window; an open alert is never pruned, however old. A silence that
    expired that long ago goes too: it no longer explains any history."""
    cutoff = (db.now() if now is None else now) - EVENT_KEEP_DAYS * 86400
    conn.execute("DELETE FROM alert_events WHERE ts < ?", (cutoff,))
    conn.execute(
        "DELETE FROM alert_events WHERE id NOT IN "
        "(SELECT id FROM alert_events ORDER BY ts DESC, id DESC LIMIT ?)",
        (EVENT_KEEP_MAX,))
    conn.execute("DELETE FROM alerts WHERE state = 'cleared' AND cleared_at < ?",
                 (cutoff,))
    conn.execute("DELETE FROM alert_silences WHERE until IS NOT NULL AND until < ?",
                 (cutoff,))
