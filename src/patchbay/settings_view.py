"""The Settings page (ADR-0005, build step 2): what each setting is called, the
inputs that edit it, and the edits themselves.

settings_store.py owns the stored shapes. This module puts words and inputs
on them, so nobody has to type `device:interface=device:interface`. An input
holds text. `fill` gives the text for a stored value and `read` turns it back,
so saving an entry without a change stores what was there.

Each edit (`save_row`, `delete_row`, `swap_rows`, `save_value`) is a function
of the stored doc for `settings_store.change` to run under its write lock. It
raises `Refused` and changes nothing, or returns the new doc.

Entries have no id of their own. `row_id` names one by its key and its whole
content, so an entry that changed since the page opened is no longer found.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from typing import Any, ClassVar

from . import chosen_roles
from . import settings_store as store
from .attention import human_speed
from .config import (
    ALERT_SNAPSHOT_COOLDOWN_DEFAULT,
    ALERT_SNAPSHOT_KEEP_DEFAULT,
    CONFIG_KEEP_DEFAULT,
    POLL_INTERVAL_DEFAULT,
)
from .device_view import seen_stale
from .normalize import canonical_name, declared_name_resolver, holds_name
from .ports import natural, port_kind
from .retention import DEFAULT_SPEC, parse_keep_spec
from .source_kinds import port_group_sources
from .stack import under_podman
from .words import ROLE_NAME, role_label

TEXT_MAX = 10_000       # characters in one input


class Refused(Exception):
    """An edit that wasn't made. `errors` says what to fix in each input. With
    `stale`, the entry or value changed since the page opened, and `now` is
    what is there instead: its id and text, or None when it is gone."""

    def __init__(self, message: str, errors: Mapping[str, str] | None = None, *,
                 stale: bool = False, now: dict | None = None) -> None:
        super().__init__(message)
        self.stale = stale
        self.detail = {"message": message, "errors": dict(errors or {}),
                       "stale": stale, "now": now}


class BadInput(ValueError):
    """One input's problem, as a sentence to show beside it."""

    def __init__(self, part: str, why: str) -> None:
        super().__init__(why)
        self.part, self.why = part, why


# --- the kinds of input --------------------------------------------------------
# `fill` gives the text of each part of an input for a stored value (None: not
# set). `read` gives the value for typed parts, None for "not set", or raises
# BadInput. What a value may hold is settings_store's to check.

class Text:
    parts: tuple[str, ...] = ("",)

    def fill(self, v: Any) -> dict[str, str]:
        return {"": "" if v is None else str(v)}

    def read(self, t: Mapping[str, str]) -> Any:
        return t[""].strip() or None


class Device(Text):
    """A device's name, picked or typed."""


class OtherName(Device):
    """A name that stands for a device, so it needn't be a device's own."""


class Network(Text):
    """A VLAN id or a network's name."""


class Port(Text):
    """`device:interface` as two inputs."""
    parts = ("device", "port")
    port_needed = True

    def fill(self, v):
        device, _, port = (v or "").partition(":")
        return {"device": device, "port": port}

    def read(self, t):
        device, port = t["device"].strip(), t["port"].strip()
        if ":" in device:
            raise BadInput("device", "A name here can't contain a colon.")
        if port and not device:
            raise BadInput("device", "Enter the device that has this port.")
        if device and not port and self.port_needed:
            raise BadInput("port", "Enter the port.")
        return (f"{device}:{port}" if port else device) or None


class FarEnd(Port):
    """The other end of a cable, whose port may be unknown."""
    port_needed = False


class Vlans(Text):
    def fill(self, v):
        return {"": ", ".join(map(str, v or ()))}

    def read(self, t):
        return re.split(r"[,\s]+", t[""].replace("–", "-").strip(", \t\n")) \
            if t[""].strip(", \t\n") else None


class Capacity(Text):
    parts = ("number", "unit")

    def fill(self, v):
        return {"number": (v or "")[:-1], "unit": (v or "G")[-1]}

    def read(self, t):
        number = t["number"].strip()
        if not number:
            return None
        try:
            return store.SETTINGS["capacities"].fields["capacity"](number + t["unit"])
        except ValueError:
            raise BadInput("number", "Enter a number, such as 3 or 2.5.") from None


class Whole(Text):
    def read(self, t):
        return store._number(t[""].strip()) if t[""].strip() else None


class Size(Whole):
    """A panel's size. Empty means patchbay works it out, stored as 0."""

    def fill(self, v):
        return {"": str(v or "")}

    def read(self, t):
        return super().read(t) or 0


class Pattern(Text):
    """How a port description gives a panel position: text with # where the
    number goes, or a regular expression for what that can't say."""
    parts = ("how", "text")
    NUMBER = r"(\d+)"

    def _regex(self, text: str) -> str:
        return self.NUMBER.join(re.sub(r"([\\.^$*+?{}\[\]|()])", r"\\\1", t)
                                for t in text.split("#"))

    def fill(self, v):
        if v is None:
            return {"how": "text", "text": "[#]"}
        text = re.sub(r"\\(.)", r"\1", v.replace(self.NUMBER, "#"))
        simple = text.count("#") == 1 and self._regex(text) == v
        return {"how": "text", "text": text} if simple else {"how": "regex", "text": v}

    def read(self, t):
        text = t["text"]
        if not text.strip():
            return None
        if t["how"] != "regex":
            if text.count("#") != 1:
                raise BadInput("text", "Put one # where the position number goes, such as [#].")
            return self._regex(text)
        try:
            store.SETTINGS["patch_panels"].fields["pattern"](text)
        except ValueError as e:
            raise BadInput("text", f"This {e}.") from None
        if not re.compile(text).groups:
            raise BadInput("text", r"Put the position number in parentheses, such as (\d+).")
        return text


class Flag(Text):
    """A checkbox. `default` is what it shows while the setting isn't set."""

    def __init__(self, default: bool = False) -> None:
        self.default = default

    def fill(self, v):
        return {"": "on" if (self.default if v is None else v) else ""}

    def read(self, t):
        return t[""] == "on"


class Choice(Text):
    """One of a few values, picked from a list: (value, words) pairs. With no
    value set, the default is the one picked."""

    def __init__(self, options: tuple[tuple[str, str], ...], default: str) -> None:
        self.options, self.default = options, default

    def fill(self, v):
        return {"": v or self.default}

    def read(self, t):
        if t[""] not in {v for v, _ in self.options}:
            raise BadInput("", "Pick one of the choices.")
        return t[""]


class Clock(Text):
    def fill(self, v):
        return {"": (v or "").zfill(5) if v else ""}      # "3:30" is a valid setting

    def read(self, t):
        return t[""].strip() or None


class Keep(Text):
    """Snapshot retention: how many days, weeks, months, and years."""
    TIERS: ClassVar[dict[str, str]] = {"daily": "d", "weekly": "w", "monthly": "m", "yearly": "y"}
    parts = ("all", *TIERS, "first")

    def fill(self, v):
        spec = parse_keep_spec(v or DEFAULT_SPEC)
        return {"all": "on" if spec.everything else "", "first": "on" if spec.first else "",
                **{t: "" if n is None else str(n)
                   for t, n in asdict(spec).items() if t in self.TIERS}}

    def read(self, t):
        if t["all"] == "on":
            return "0"
        terms = []
        for tier, unit in self.TIERS.items():
            n = t[tier].strip()
            if n and not re.fullmatch(r"\d{1,9}", n, re.ASCII):
                raise BadInput(tier, "Enter a whole number, or leave this empty.")
            if n:       # a bare 0 means every snapshot, so days say their unit there
                terms.append(n if unit == "d" and int(n) else n + unit)
        terms += ["first"] if t["first"] == "on" else []
        if not terms:
            raise BadInput("daily", "Enter at least one number, or keep every snapshot.")
        return ",".join(terms)


# --- the settings, in words ----------------------------------------------------

@dataclass(frozen=True)
class Field:
    label: str
    input: Text
    hint: str = ""


@dataclass(frozen=True)
class Table:
    """A setting with entries. `own_name` marks one that needs a device's own
    name, where the others also take an alias or a full DNS name."""
    title: str
    add: str
    help: str
    fields: dict[str, Field]
    order: str = ""
    own_name: bool = False


@dataclass(frozen=True)
class Single:
    title: str
    help: str
    input: Text
    default: str            # in words, for the button that goes back to it
    unit: str = ""
    label: str = ""         # a flag's checkbox, in what it does (#542)
    docs: str = ""          # where the rest is: a file of docs/ and its anchor (#542)


TABLES: dict[str, Table] = {
    "device_roles": Table(
        "Device roles", "Choose a role",
        "patchbay works out what each device is from what its sources say. If it can't, or gets "
        "it wrong, choose the role here. Your choice wins everywhere, on the maps and in the "
        "alerts too, and a backup keeps it. To go back to automatic, delete the entry. If one "
        "device is in patchbay under two names, only one of them can have a role: with two, the "
        "device is on the map, and alerts, twice.",
        {"device": Field("Device", Device()),
         "role": Field("Role", Choice((("switch", "Switch"), ("router", "Router"),
                                       ("firewall", "Firewall"), ("ap", "Access point"),
                                       ("hypervisor", "Hypervisor")), ""))}),
    "cables": Table(
        "Cables", "Add a cable",
        "Cables that nothing can discover, such as one to a device that reports nothing, a "
        "quiet member of a bond, or a mirror port. If you delete a cable here, it leaves the "
        "maps with the next poll.",
        {"from": Field("From", Port()),
         "to": Field("To", FarEnd(), "If you don't know the port at this end, leave it empty.")}),
    "aliases": Table(
        "Same device, different name", "Add a name",
        "A source can call a device by another name, such as its serial number or a second "
        "hostname. Say which device that is, and patchbay uses the device's own name wherever "
        "a cable, a neighbor, or an address has the other one. This doesn't merge two devices "
        "that your sources both report.",
        {"name": Field("Other name", OtherName()), "device": Field("Device", Device())},
        own_name=True),
    "unmanaged_switches": Table(
        "Unmanaged switches", "Add a switch",
        "Ports that lead to a switch that can't report itself. patchbay shows the switch even "
        "when it sees too few devices there to work it out.",
        {"port": Field("Plugged into", Port()), "name": Field("Name (optional)", Text())}),
    "components": Table(
        "Management controllers", "Add a controller",
        "A BMC, iDRAC, or CIMC, and the server it manages. Topology ties the two together.",
        {"component": Field("Controller", Device()), "part_of": Field("Server", Device())},
        own_name=True),
    "internet": Table(
        "Internet connections", "Add a connection",
        "Your internet providers, and the port where each line arrives. For a provider with "
        "two lines, add it twice, once for each port. With no port at all, the map attaches "
        "the internet to your firewall.",
        {"provider": Field("Provider", Text()),
         "port": Field("Arrives at", Port())},
        order="patchbay matches the lines, in this order, to the gateways your firewall reports.",
        own_name=True),
    "capacities": Table(
        "Lines slower than their port", "Add a line",
        "Ports whose real service is slower than the port, such as a 3 Gbit/s internet line on "
        "a 10 Gbit/s port. patchbay measures load against the real speed, and the map shows "
        "both.",
        {"port": Field("Port", Port()), "capacity": Field("Real speed", Capacity())},
        own_name=True),
    "vlan_filters": Table(
        "Trunks that carry only some VLANs", "Add a trunk",
        "patchbay reads which VLANs a port allows from your switches' config backups. For a "
        "trunk on a switch with no backup it can read (Config backup is off for it, or patchbay "
        "can't read that model's VLANs), patchbay assumes the trunk carries every VLAN, so "
        "list the ones it does carry here. You can also add a row to correct what patchbay "
        "read: a row here wins over the config.",
        {"port": Field("Trunk port", Port()),
         "vlans": Field("VLANs", Vlans(), "Separate them with commas. A range works too: "
                                          "1, 24, 30-39.")}),
    "patch_panels": Table(
        "Patch panels", "Add a panel",
        "patchbay reads panel positions from your switches' port descriptions. Say what a "
        "position looks like there. With no panel here, patchbay looks for a number in square "
        "brackets, such as [12].",
        {"name": Field("Name", Text()),
         "size": Field("Positions", Size(), "If you leave this empty, the panel ends at the "
                                            "highest position in use."),
         "pattern": Field("In port descriptions", Pattern(),
                          "Put # where the position number goes. For example, [#] finds 12 in "
                          "“nas1 lan1 [12]”.")},
        order="Patch panels opens with the first one."),
    "routed_order": Table(
        "Order on the Routed map", "Add a network",
        "These networks come first on the Routed map, in this order. The rest follow in the "
        "order patchbay works out.",
        {"network": Field("Network", Network(), "A VLAN number or a network's name.")},
        order="The first one is leftmost, or at the top, depending on the layout."),
}

def _backend_names():
    from . import stats

    default = stats.DEFAULT_BACKEND
    return [default, *sorted(n for n in stats.BACKENDS if n != default)]


def _default_backend():
    from . import stats

    return stats.DEFAULT_BACKEND


def _backend_choices():
    from . import stats

    return tuple((n, stats.BACKENDS[n].title) for n in _backend_names())


SINGLES: dict[str, Single] = {
    "poll_interval": Single(
        "Time between polls",
        "How long the poller waits after a poll before the next one starts, from 1 second to a "
        "day (86400). The health check reports a problem after three of these without a poll.",
        Whole(), f"{POLL_INTERVAL_DEFAULT:g}", "seconds", docs="settings.md#choose-how-often-patchbay-polls"),
    "librenms_discards": Single(
        "Collect discard rates from LibreNMS",
        "Costs one more LibreNMS request in each poll for every port on a known cable. patchbay "
        "stores the rates, and no page or alert uses them yet.",
        Flag(), "off", label="Collect discard rates",
        docs="settings.md#other-polling-options"),
    "stats_backend": Single(
        "Statistics backend",
        "Where device graphs and, when opted in, port rates come from. LibreNMS keeps the "
        "current behavior; Grafana queries its datasource proxy and renders graphs.",
        Choice(_backend_choices(), _default_backend()), "LibreNMS",
        docs="settings.md#statistics-backend"),
    "stats_rate_poll": Single(
        "Poll port rates from the statistics backend",
        "Opt-in: in each poll, write per-port bit rates, errors and discards from the "
        "statistics backend into the load view and port canaries. Off keeps the existing "
        "collectors' rates.", Flag(), "off", label="Poll port rates from the backend",
        docs="settings.md#statistics-backend"),
    "librenms_pin_ips": Single(
        "Pin LibreNMS devices to their DNS addresses",
        "So a DNS outage doesn't mark every device down. Once sets each missing pin one time. "
        "Follow DNS keeps a pin that patchbay set in step with DNS. Off writes nothing to "
        "LibreNMS. The LibreNMS token, under Data sources, must be allowed to edit devices.",
        Choice((("once", "Once"), ("follow", "Follow DNS"), ("off", "Off")), "once"),
        "once", docs="dns-outage.md#pin-modes"),
    "update_check": Single(
        "Check for new releases",
        "Once a day, the poller asks GitHub for the latest release, and Ops says when it is newer "
        "than yours. The Check now button on Ops asks once more, on request. The request sends nothing about your install. When this is off, patchbay "
        "sends no request.", Flag(default=True), "on", label="Check for new releases",
        docs="upgrade.md#know-when-a-new-release-is-out"),
    "opnsense_isc_leases": Single(
        "Query ISC DHCPv4 leases",
        "Ask the OPNsense ISC DHCPv4 plugin for leases. Turn this off when the firewall "
        "does not run ISC DHCPv4, so patchbay does not call its endpoint or note a "
        "missing privilege for it.", Flag(default=True), "on",
        label="Query ISC DHCPv4 leases",
        docs="opnsense.md#dhcp-leases"),
    "opnsense_dnsmasq_leases": Single(
        "Query Dnsmasq leases",
        "Ask the OPNsense Dnsmasq service for leases. Turn this off when the firewall "
        "does not run Dnsmasq, so patchbay does not call its endpoint or note a "
        "missing privilege for it.", Flag(default=True), "on",
        label="Query Dnsmasq leases",
        docs="opnsense.md#dhcp-leases"),
    "backup_schedule": Single(
        "Back up the database every day",
        "The poller backs up the database once a day into the backups folder in the data "
        "directory. The file holds your settings and your credentials, encrypted with the key "
        "file.", Flag(default=True), "on", label="Back up every day",
        docs="backup.md#change-the-daily-backup"),
    "backup_at": Single(
        "Daily backup at",
        "Local time where patchbay runs, set by TZ (UTC if unset). A backup that fails is tried again an "
        "hour later.", Clock(), "03:00", docs="backup.md#change-the-daily-backup"),
    "backup_keep": Single(
        "Scheduled backups to keep",
        "patchbay deletes the oldest scheduled backups past this number, and never a backup "
        "that an upgrade took or that you wrote. 0 keeps all of them.",
        Whole(), "7", "backups", docs="backup.md#change-the-daily-backup"),
    "snapshot_at": Single(
        "Daily snapshot at",
        "Local time where patchbay runs, set by TZ (UTC if unset). With no time, patchbay takes no daily snapshot, and "
        "you can still take one on Snapshots.", Clock(), "no daily snapshot",
        docs="snapshots.md#take-a-snapshot"),
    "snapshot_keep": Single(
        "Snapshots to keep",
        "patchbay keeps the first snapshot of each day, week, month, and year you count here, "
        "and always the newest one. 0 keeps every one. To skip a kind, leave it empty.",
        Keep(), DEFAULT_SPEC, docs="snapshots.md#retention"),
    "snapshot_share": Single(
        "Deliver snapshot copies to the share",
        "Copies each snapshot to the share, with the same folders and names, so a sync client "
        "on another host can read it. In the stack file, the share is /share. To choose the "
        "folder, set PATCHBAY_SHARE in the .env file next to compose.yaml to a folder that your "
        "sync client reads, then run docker compose up -d. Backups never go there.",
        Flag(), "off", label="Copy snapshots to the share",
        docs="snapshots.md#copy-snapshots-off-the-host"),
    "alert_snapshot": Single(
        "Take a snapshot on a critical alert",
        "After the poll that raises a critical alert, or that makes an alert critical.",
        Flag(), "off", label="Snapshot when an alert turns critical",
        docs="snapshots.md#take-a-snapshot-on-a-critical-alert"),
    "alert_snapshot_cooldown": Single(
        "Wait between alert snapshots",
        "At most one alert snapshot in this time, whatever raised it. 0 means no wait.",
        Whole(), f"{ALERT_SNAPSHOT_COOLDOWN_DEFAULT}", "minutes", docs="snapshots.md#take-a-snapshot-on-a-critical-alert"),
    "alert_snapshot_keep": Single(
        "Alert snapshots to keep",
        "patchbay keeps the newest ones, apart from your other snapshots. 0 keeps all of them.",
        Whole(), f"{ALERT_SNAPSHOT_KEEP_DEFAULT}", "snapshots", docs="snapshots.md#take-a-snapshot-on-a-critical-alert"),
    "config_keep": Single(
        "Config versions to keep",
        "For each device whose config patchbay stores, such as a firewall. The poll that stores a new version deletes the oldest ones past "
        "this number. 0 keeps all of them.", Whole(), f"{CONFIG_KEEP_DEFAULT}", "versions",
        docs="config-backup.md#config-history"),
}

def _backend_singles() -> dict[str, Single]:
    """The one-value settings that each statistics backend declares."""
    from . import stats

    out: dict[str, Single] = {}
    for backend in stats.BACKENDS.values():
        for spec in backend.settings:
            if spec.name in SINGLES or spec.name in out:
                raise ValueError(f"duplicate settings name from a statistics backend: {spec.name}")
            if spec.kind == "flag":
                inp: Text = Flag(default=bool(spec.default))
                default = "on" if spec.default else "off"
            else:
                inp = Text()
                default = "" if spec.default is None else str(spec.default)
            out[spec.name] = Single(spec.title, spec.help, inp, default,
                                    label=spec.label, docs=spec.docs)
    return out


SINGLES.update(_backend_singles())


def _statistics_names() -> tuple[str, ...]:
    from . import stats

    return ("stats_backend",
            *(spec.name for backend in stats.BACKENDS.values() for spec in backend.settings),
            "stats_rate_poll")


# the anchor and heading of each block of one-value settings
GROUPS = (
    ("polling", "Polling", ("poll_interval", "librenms_discards", "librenms_pin_ips")),
    ("statistics", "Statistics", _statistics_names()),
    ("updates", "Updates", ("update_check",)),
    ("backups", "Backups", ("backup_schedule", "backup_at", "backup_keep")),
    ("snapshots", "Snapshots", ("snapshot_at", "snapshot_keep", "snapshot_share")),
    ("alert-snapshots", "Alert snapshots",
     ("alert_snapshot", "alert_snapshot_cooldown", "alert_snapshot_keep")),
    ("config-history", "Config history", ("config_keep",)),
    ("opnsense-leases", "OPNsense DHCP leases",
     ("opnsense_isc_leases", "opnsense_dnsmasq_leases")),
)


# Settings with a section of their own (login_view.py and devices.py have
# their inputs): their name on the page, and the section's id.
OWN_SECTIONS = {
    "logins": ("Config backup logins", "logins"),
    "device_logins": ("Config backup logins", "logins"),
    store.LOGIN_SECRET: ("Config backup logins", "logins"),
    "devices": ("Devices", "devices"),
    "snmp_credentials": ("SNMP credentials", "snmp_credentials"),
    store.SNMP_SECRET: ("SNMP credentials", "snmp_credentials"),
}


def title(name: str) -> str:
    """A setting's name on the page; anything else as it is."""
    if name in (*store.SOURCE_SETTINGS, store.CREDENTIAL):       # source_view.py has their inputs
        return "Data sources"
    if name == "mcp_token":
        return "MCP token"
    if name == "password":
        return "Password"
    if name == "session_lifetime":
        return "Sign-in lifetime"
    if name == "sessions":
        return "Sign-ins"
    if name == "engine_credential":
        return "Engine credentials"
    if name in OWN_SECTIONS:
        return OWN_SECTIONS[name][0]
    known = TABLES.get(name) or SINGLES.get(name)
    return known.title if known else name


def anchor(name: str) -> str:
    if name in OWN_SECTIONS:
        return OWN_SECTIONS[name][1]
    if name in store.SOURCE_SETTINGS:       # one section shows both
        return "sources"
    return next((a for a, _, names in GROUPS if name in names), name)


def value_text(name: str, value: Any) -> str:
    """A setting's value or entry in a line, for history and differences."""
    if value is None and name in SINGLES:
        return f"the default, {default_text(name)}"
    text = store.describe(name, value)
    if name == "snapshot_keep" and text:
        return parse_keep_spec(text).describe()
    unit = SINGLES[name].unit if name in SINGLES else ""
    return f"{text} {unit}" if text and unit else text


# --- which entry ----------------------------------------------------------------

def _hash(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:16]


def row_ids(name: str, entries: list[dict]) -> list[str]:
    """An id for each entry: its key, then its content. Identical entries,
    which a settings file can hold, are told apart by their count."""
    seen: Counter = Counter()
    out = []
    for e in entries:
        content = _hash(name, sorted(e.items()))
        seen[content] += 1
        out.append(f"{_hash(name, store.SETTINGS[name].key(e))}-{content}-{seen[content]}")
    return out


def value_id(name: str, doc: Mapping[str, Any]) -> str:
    return _hash(name, doc.get(name))


def _find(doc: Mapping[str, Any], name: str, rid: str) -> tuple[list[dict], int]:
    """The setting's entries and the index of one, or Refused as stale."""
    entries = list(doc.get(name, ()))
    ids = row_ids(name, entries)
    if rid in ids:
        return entries, ids.index(rid)
    # an entry with the same key is this one, changed; with several, who knows
    same = [i for i, other in enumerate(ids) if other.partition("-")[0] == rid.partition("-")[0]]
    if len(same) != 1:
        raise Refused("This entry was changed or deleted after you opened the page.", stale=True)
    raise Refused("This entry changed after you opened the page.", stale=True,
                  now={"id": ids[same[0]], "text": value_text(name, entries[same[0]])})


# --- the edits -------------------------------------------------------------------

def _typed(typed: Any, prefix: str, kind: Text) -> dict[str, str]:
    out = {}
    for part in kind.parts:
        text = typed.get(input_name(prefix, part), "") if isinstance(typed, dict) else None
        if not isinstance(text, str):
            raise Refused("Nothing was saved: the request isn't one this page sends.")
        if len(text) > TEXT_MAX:
            raise BadInput(part, f"This is longer than {TEXT_MAX} characters.")
        out[part] = text
    return out


def input_name(field: str, part: str) -> str:
    return f"{field}.{part}" if part else field


FIX = "Nothing was saved. Fix what's marked, and save again."


def read_entry(name: str, typed: Mapping[str, str]) -> dict:
    """The entry that the typed inputs spell, or Refused naming each input to
    fix."""
    spec, errors, raw = store.SETTINGS[name], {}, {}
    for f, field in {**TABLES[name].fields, "note": Field("Note", Text())}.items():
        kind = field.input
        try:
            value = kind.read(_typed(typed, f, kind))
            if value is not None:
                raw[f] = spec.fields[f](value) if f in spec.fields else value
            elif f in spec.fields and f not in spec.optional:
                raise BadInput(kind.parts[0] if f != "pattern" else "text", "Fill this in.")
        except BadInput as e:
            errors[input_name(f, e.part)] = e.why
        except ValueError as e:     # settings_store's own check
            errors[input_name(f, kind.parts[0])] = f"This {e}."
    if not errors:
        try:
            return store._check_entry(spec, raw)
        except ValueError as e:
            f = e.field if isinstance(e, store.BadField) else list(spec.fields)[-1]
            why = e.why if isinstance(e, store.BadField) else str(e)
            part = (TABLES[name].fields[f].input if f in TABLES[name].fields else Text()).parts[0]
            errors[input_name(f, part)] = f"This {why}."
    raise Refused(FIX, errors)


def save_row(doc: Mapping[str, Any], name: str, rid: str | None,
             typed: Mapping[str, str], holder: Callable[[str], str | None] = lambda _: None,
             ) -> tuple[dict[str, Any], str]:
    """The doc with one entry added (no `rid`) or replaced, and its new id.
    `holder` is name_holder: an unmanaged switch can't take a device's name."""
    spec = store.SETTINGS[name]
    new = read_entry(name, typed)
    entries, at = _find(doc, name, rid) if rid else (list(doc.get(name, ())), None)

    def same(a: dict, b: dict) -> bool:
        return (spec.key(a) == spec.key(b) if spec.unique
                else all(a.get(f) == b.get(f) for f in spec.fields))

    # one saved before its name was taken can still change its port or note
    if name == "unmanaged_switches" and "name" in new and (
            at is None or entries[at].get("name") != new["name"]) and (
            who := holder(new["name"])):
        raise Refused(FIX, {"name": f"This is the name of {who}. Enter a different one."})
    if at is None or not same(entries[at], new):
        for i, e in enumerate(entries):
            if i != at and same(e, new):
                f, field = next(iter(TABLES[name].fields.items()))
                raise Refused(FIX, {input_name(f, field.input.parts[0]):
                                    f"There's already an entry for this: {value_text(name, e)}."})
    if at is None:
        at = len(entries)
        entries.append(new)
    else:
        # a field that a newer release added isn't on this page: keep it
        extra = {f: v for f, v in entries[at].items() if f not in spec.fields and f != "note"}
        entries[at] = {**extra, **new}
    return {**doc, name: entries}, row_ids(name, entries)[at]


def delete_row(doc: Mapping[str, Any], name: str, rid: str) -> dict[str, Any]:
    entries, at = _find(doc, name, rid)
    del entries[at]
    return {**doc, name: entries}


def swap_rows(doc: Mapping[str, Any], name: str, first: str, second: str) -> dict[str, Any]:
    """Two neighbors in the other order. The page names both, so a list that
    changed since it opened isn't reordered by someone who hasn't seen it."""
    entries = list(doc.get(name, ()))
    ids = row_ids(name, entries)
    if first not in ids or ids[ids.index(first) + 1:][:1] != [second]:
        raise Refused("The list changed after you opened the page, so nothing moved.", stale=True)
    i = ids.index(first)
    entries[i], entries[i + 1] = entries[i + 1], entries[i]
    return {**doc, name: entries}


def save_value(doc: Mapping[str, Any], name: str, was: str,
               typed: Mapping[str, str] | None) -> dict[str, Any]:
    """The doc with a one-value setting changed, or without it (`typed` is
    None, or an empty input): the default."""
    if was != value_id(name, doc):
        raise Refused("This setting changed after you opened the page.", stale=True, now={
            "id": value_id(name, doc),
            "text": value_text(name, doc.get(name))})
    if typed is None:
        return {**doc, name: None}
    kind = SINGLES[name].input
    try:
        value = kind.read(_typed(typed, "value", kind))
        return {**doc, name: None if value is None else store.SETTINGS[name].check(value)}
    except BadInput as e:
        raise Refused(FIX, {input_name("value", e.part): e.why}) from None
    except ValueError as e:
        why = "Enter a time, such as 03:30." if isinstance(kind, Clock) else f"This {e}."
        raise Refused(FIX, {"value": why}) from None


# --- what patchbay knows -----------------------------------------------------------

# which devices a picker offers first: those that have ports to name
ROLE_ORDER = ("switch", "router", "firewall", "hypervisor", "ap", "host")


def name_holder(conn: sqlite3.Connection, name: str) -> str | None:
    """What keeps an unmanaged switch you add from using `name`,
    or None when the name is free."""
    held = holds_name(conn, name)
    if held is None:
        return None
    return f"another device ({role_label(held['role'])})" if held["role"] else "another device"


class Known:
    """The devices, ports, and networks that patchbay has discovered: what
    the pickers offer, and what an entry's names are checked against."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._resolve = declared_name_resolver(conn)
        self._role_of = chosen_roles.resolver(conn)
        self.doubled = chosen_roles.doubled(conn)
        self._ids = {r[0]: r[1] for r in conn.execute("SELECT name, id FROM devices")}
        self._hosts: dict[str, str] = {}
        for name, ip in conn.execute("SELECT hostname, ip FROM endpoints "
                                     "WHERE hostname IS NOT NULL AND hostname != ''"):
            self._hosts.setdefault(canonical_name(name), ip or "")
        self._ports: dict[str, set[str]] = {}

    def config_vlans(self, device: str, port: str) -> set[int]:
        """The VLANs a port's backed-up config (or the firewall) says it
        carries, tagged or not, as the VLAN filter compares them. Empty:
        nothing says. The port needn't be in `interfaces`: filters match
        port_vlans by its names."""
        made = port_group_sources()
        return {r[0] for r in self._conn.execute(
            "SELECT vid FROM port_vlans WHERE device = ? AND interface = ? "
            "AND source NOT IN (SELECT value FROM json_each(?))",
            (device, port, json.dumps(list(made))))}

    def own_name(self, name: str, *, role: bool = False) -> str | None:
        """The name patchbay has for what someone calls `name`, or None. `role`:
        in a device role, which finds its device its own way."""
        own = (self._role_of if role else self._resolve)(name)
        if own in self._ids:
            return own
        return next((n for n in (own, canonical_name(own), canonical_name(name))
                     if n in self._hosts), None)

    def holder(self, name: str) -> str | None:
        return name_holder(self._conn, name)

    def ports(self, device: str) -> set[str]:
        """Every port of a device, by its own name."""
        if device not in self._ports:
            self._ports[device] = {r[0] for r in self._conn.execute(
                "SELECT name FROM interfaces WHERE device_id = ?", (self._ids.get(device),))}
        return self._ports[device]

    def is_host(self, name: str) -> bool:
        return name not in self._ids

    def device_choices(self) -> list[dict[str, Any]]:
        out = []
        for r in self._conn.execute(
                "SELECT name, role, model, mgmt_ip FROM devices WHERE source != 'inference'"):
            rank = ROLE_ORDER.index(r[1]) if r[1] in ROLE_ORDER else len(ROLE_ORDER)
            out.append((rank, natural(r[0]), {
                "v": r[0], "d": " · ".join(x for x in (ROLE_NAME.get(r[1], r[1]), r[2] or r[3]) if x)}))
        out += [(len(ROLE_ORDER) + 1, natural(n), {
            "v": n, "d": " · ".join(x for x in ("seen on the network", ip) if x), "host": True})
            for n, ip in self._hosts.items() if n not in self._ids]
        return [c for *_, c in sorted(out, key=lambda o: o[:2])]

    def port_choices(self, device: str) -> list[dict[str, str]]:
        """The ports a cable can end on, and trunk bundles."""
        rows = [r for r in self._conn.execute(
            "SELECT name, oper_status, speed_bps, description, last_seen FROM interfaces "
            "WHERE device_id = ?", (self._ids.get(device),))
            if r[0] != "?" and port_kind(r[0]) in ("physical", "lag")]
        out = []
        for name, status, speed, description, seen in sorted(rows, key=lambda r: natural(r[0])):
            if seen_stale(seen):
                # no source reports it lately (#491): its last status is no
                # word about now
                status, speed = "not seen", None
            out.append({"v": name, "d": " · ".join(x for x in (
                status, human_speed(speed) if speed and status == "up" else "",
                description) if x)})
        return out

    def network_choices(self) -> list[dict[str, Any]]:
        vlans: dict[int, str] = {}
        others = []
        for vid, name in self._conn.execute("SELECT vid, name FROM vlans"):
            vlans[vid] = name or ""
        for cidr, vid, name in self._conn.execute(
                "SELECT cidr, vlan, description FROM subnets ORDER BY cidr"):
            if vid is not None:
                vlans[vid] = vlans.get(vid) or name or ""
            else:
                others.append({"v": name or cidr, "d": cidr if name else ""})
        return [{"v": str(v), "d": n, "vlan": True} for v, n in sorted(vlans.items())] + others


def lookup(conn: sqlite3.Connection, name: str) -> dict[str, Any]:
    """What the editor says about a typed device name, and its ports."""
    known = Known(conn)
    own = known.own_name(name.strip()) if name.strip() else None
    return {"name": own, "host": bool(own) and known.is_host(own),
            "ports": known.port_choices(own) if own else [],
            "all_ports": sorted(known.ports(own)) if own else []}


# --- the page ------------------------------------------------------------------------

def _cell(kind: Text, value: Any, known: Known, networks: dict[str, str],
          own_name: bool, role: bool = False) -> dict[str, Any]:
    """One field of an entry: its text, and a note on a name that patchbay
    doesn't know. That is no mistake by itself: people declare what patchbay
    can't discover."""
    if value is None:
        return {"text": ""}
    if isinstance(kind, Port):
        t = kind.fill(value)
        cell = {"text": t["device"], "port": t["port"]}
        own = known.own_name(t["device"])
        if own is None:
            return {**cell, "tag": "not discovered"}
        # a host goes by its own name on the maps, whatever the setting
        if own != t["device"] and (own_name or known.is_host(own)):
            return {**cell, "tag": f"patchbay calls it {own}", "warn": True}
        if t["port"] and known.ports(own) and t["port"] not in known.ports(own):
            return {**cell, "tag": "port not discovered"}
        return cell
    if isinstance(kind, Device) and not isinstance(kind, OtherName):
        own = known.own_name(value, role=role)
        if own and own != value and own_name:
            return {"text": value, "tag": f"patchbay calls it {own}", "warn": True}
        return {"text": value, **({} if own else {"tag": "not discovered"})}
    if isinstance(kind, Network):
        if value.lower() not in networks:
            return {"text": value, "tag": "not discovered"}
        return {"text": value, "more": networks[value.lower()]}
    if isinstance(kind, Choice):
        return {"text": dict(kind.options).get(value, value)}
    if isinstance(kind, Capacity):
        return {"text": f"{value[:-1]} {value[-1]}bit/s"}
    if isinstance(kind, Size):
        return {"text": str(value) if value else "automatic"}
    if isinstance(kind, Pattern):
        t = kind.fill(value)
        return {"text": t["text"], "mono": True,
                **({"more": "regular expression"} if t["how"] == "regex" else {})}
    return {"text": kind.fill(value)[""]}


def vlan_text(ids) -> str:
    """VLAN ids as the editor takes them: 1, 24, 30-39."""
    out, run = [], []
    for v in sorted(set(ids)) + [None]:
        if run and v == run[-1] + 1:
            run.append(v)
            continue
        if run:
            out.append(str(run[0]) if len(run) == 1 else
                       (f"{run[0]}, {run[1]}" if len(run) == 2 else f"{run[0]}-{run[-1]}"))
        run = [v] if v is not None else []
    return ", ".join(out)


def _vlan_mark(e: Mapping[str, Any], known: Known) -> dict[str, str] | None:
    """What a VLAN filter says about itself: whether the row repeats the
    config's VLANs. Information only: nothing here deletes a row. A name or
    port that patchbay doesn't know gets the cell's tag, not a mark."""
    t = Port().fill(e.get("port"))
    own = known.own_name(t["device"])
    if own is None:
        return None
    config = known.config_vlans(own, t["port"])
    if not config:
        return None
    mine = {v for term in e.get("vlans") or () for v in store.vlan_range(term) or ()}
    if mine == config:
        return {"kind": "same", "text": "Same as the switch's config: you can delete this row"}
    return {"kind": "differs",
            "text": f"Differs from the switch's config (config: {vlan_text(config)})"}


def _role_mark(other: str | None) -> dict[str, str] | None:
    """What a device role says about itself, when `other` is the same device."""
    return other and {"kind": "differs", "text": f"Same device as {other}, so it's on the map and "
                                                 "alerts twice. Delete this entry"}


def default_text(name: str) -> str:
    s = SINGLES[name]
    if name == "snapshot_keep":
        return parse_keep_spec(s.default).describe()
    return f"{s.default} {s.unit}".strip()


def tables(doc: Mapping[str, Any], known: Known) -> list[dict[str, Any]]:
    """Each setting with entries, ready to draw."""
    networks: dict[str, str] = {}       # each name a network goes by, and what to add to it
    for c in known.network_choices():
        networks.setdefault(c["v"].lower(), c["d"])
        if c.get("vlan") and c["d"]:
            networks.setdefault(c["d"].lower(), "")
    landed = any("port" in e for e in doc.get("internet", ()))
    out = []
    for name, t in TABLES.items():
        ordered, entries = store.SETTINGS[name].ordered, doc.get(name, [])
        rows = []
        for rid, e in zip(row_ids(name, entries), entries, strict=True):
            cells = [_cell(f.input, e.get(k), known, networks, t.own_name,
                           role=name == "device_roles")
                     for k, f in t.fields.items()]
            if name == "internet" and "port" not in e and (landed or e is not entries[0]):
                cells[1] = {"text": "", "tag": "not on the map: add its port", "warn": True}
            if name == "unmanaged_switches" and "name" in e and (who := known.holder(e["name"])):
                cells[1] |= {"tag": f"not used: {who} has this name", "warn": True}
            inputs = {input_name(k, p): text for k, f in t.fields.items()
                      for p, text in f.input.fill(e.get(k)).items()}
            rows.append({"id": rid, "cells": cells, "note": e.get("note", ""),
                         "mark": _vlan_mark(e, known) if name == "vlan_filters" else
                         _role_mark(known.doubled(e["device"])) if name == "device_roles" else None,
                         "text": value_text(name, {k: v for k, v in e.items() if k != "note"}),
                         "inputs": {**inputs, "note": e.get("note", "")}})
        if not ordered:
            rows.sort(key=lambda r: [natural(f"{c['text']} {c.get('port', '')}")
                                     for c in r["cells"]])
        blank = {input_name(k, p): text for k, f in t.fields.items()
                 for p, text in f.input.fill(None).items()}
        out.append({"name": name, "table": t, "ordered": ordered, "rows": rows, "blank": blank})
    return out


# What a link from another page can fill in (shortcuts.py makes them). Anyone
# can make one and get you to open it, so it names what you were looking at,
# and no more: never a data source, a single value, or a note.
LINKED: dict[str, tuple[str, ...]] = {
    "device_roles": ("device",),
    "cables": ("from.device", "from.port"),
    "aliases": ("name", "device"),
    "unmanaged_switches": ("port.device", "port.port"),
    "internet": (),
    "capacities": ("port.device", "port.port"),
    "vlan_filters": ("port.device", "port.port"),
    "routed_order": ("network",),
}
LINKED_MAX = 300        # characters in one value


def asked(query: Mapping[str, str]) -> dict[str, Any] | None:
    """What a link to Settings asks for: `add` opens the editor for a new entry
    with some inputs filled in, and `show` points at one entry. The page saves
    nothing until someone presses Save. None: an ordinary visit."""
    if (name := query.get("add")) in LINKED:
        return {"setting": name, "inputs": {f: query[f][:LINKED_MAX] for f in LINKED[name]
                                            if f in query}}
    if (name := query.get("show")) in TABLES:
        return {"setting": name, "entry": query.get("entry", "")[:LINKED_MAX]}
    return None


SHARE_HELP_PODMAN = (
    "Copies each snapshot to the share, with the same folders and names, so a sync client "
    "on another host can read it. In the Podman units, the share is /share, which is "
    "a volume. To use a folder on the host instead, see Send snapshots to a host folder in the "
    "Podman guide. Backups never go there.")


def single(name: str) -> Single:
    """A setting with one value, with the help that fits how patchbay runs: the
    share setting names the Compose .env, or the units' drop-in under Podman."""
    s = SINGLES[name]
    if name == "snapshot_share" and under_podman(os.environ):
        return replace(s, help=SHARE_HELP_PODMAN)
    return s


def groups(doc: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The settings with one value, ready to draw."""
    return [{"anchor": a, "title": heading, "items": [
        {"name": n, "single": single(n), "kind": type(SINGLES[n].input).__name__.lower(),
         "id": value_id(n, doc), "set": n in doc, "default": default_text(n),
         "inputs": SINGLES[n].input.fill(doc.get(n))} for n in names]}
        for a, heading, names in GROUPS]


def left_out(skipped: list[str]) -> list[dict[str, str]]:
    """What the first start couldn't import, each with the setting it is for."""
    out = []
    for line in skipped:
        name = store.left_out_of(line)
        if name:
            out.append({"line": line, "title": title(name), "anchor": anchor(name)})
    return out
