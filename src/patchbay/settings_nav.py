"""Settings in sections (#447): each section's page and URL, the old anchors
that lead to them, the search, and the short state that the overview's cards
and the section links show.

Settings used to be one long page, and other pages, upgrade notes, and
bookmarks link to its anchors (`/settings#backups`). Each anchor now belongs to
one section, at `/settings/<slug>`, and `url` turns an anchor into the address
that shows it. The section pages draw from the same context and the same
partials as before, so this module only says which part goes where.

The search reads the words that the page shows: settings_view's titles and
help for the settings with entries or one value, and a line or two here for
the sections that draw their own inputs (data sources, devices, logins,
sign-in, the settings file). Nothing here reads the database: `states` works
on the context that the page already built.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Mapping

from . import settings_view as view
from .attention import STALE_MIN
from .sources import SOURCES

log = logging.getLogger(__name__)

QUERY_MAX = 200         # characters of a search
RESULTS_MAX = 60
SNIPPET = 180           # characters of help text in a result


@dataclass(frozen=True)
class Section:
    """One page of Settings. `anchors` are the ids on it that a link may
    name, the first one the section itself; `tables` and `groups` are the
    settings_view tables and blocks of one-value settings that it shows."""
    slug: str
    group: str
    title: str
    description: str
    anchors: tuple[str, ...] = ()
    tables: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()
    # what the search finds in a section that draws its own inputs:
    # (anchor, title, words)
    items: tuple[tuple[str, str, str], ...] = field(default=())
    # the name on the section's tab (#586); `title` stays the page's heading
    short: str = ""


GROUPS = ("Data", "Your network", "Behavior", "Access")

SECTIONS: tuple[Section, ...] = (
    Section(
        "sources", "Data", "Data sources",
        "The tools patchbay reads from, the engines that the stack file runs, and the plugins "
        "that you installed.",
        ("sources", "live-sources", "opensources", "locked", "sourceslocked", "sourcesheld",
         "sourcesunlisted"),
        items=tuple(("sources", f"{s.title} source", f"Data source. {hint} Address, credential, "
                     "certificate check, Test connection.")
                    for s, hint in ((SOURCES[n], h) for n, h in (
                        ("librenms", "The monitoring engine's API token."),
                        ("oxidized", "The config backup engine."),
                        ("phpipam", "IPAM: addresses and names."),
                        ("unifi", "The wireless controller."),
                        ("opnsense", "The firewall's API key and secret."),
                        ("pfsense", "The firewall's REST API key."),
                        ("vsphere", "A vCenter or an ESXi host.")))),
        groups=("opnsense-leases",),
        short="Sources"),
    Section(
        "devices", "Data", "Devices",
        "The devices that the engines poll and back up, each one's config backup login, the "
        "neighbors that your switches hear, and the roles that you choose.",
        ("devices", "deviceslocked", "devicessignin", "neighbors", "neighborslocked",
         "neighborssignin", "adopt"),
        items=(("neighbors", "Discovered neighbors",
                "Devices that your switches hear over LLDP or CDP and that nothing monitors. "
                "The Topology map draws them as not monitored, except one that is only behind "
                "another device. Add or dismiss each one."),
               ("devices", "Add a device",
                "A switch, router, or other device, its address, and its SNMP credential. "
                "patchbay adds it to the monitoring engine with its address as the IP override."),
               ("devices", "Give a device a config backup login",
                "Pick a device's login and Oxidized model, or make a new login with its user "
                "name and password. Pause its backups."),
               ("devices", "Adopt devices",
                "Devices that the monitoring engine has and patchbay's list doesn't.")),
        tables=("device_roles",),
        short="Devices"),
    Section(
        "snmp", "Data", "SNMP credentials",
        "The communities and SNMPv3 users that devices share. A secret is encrypted with the "
        "key file and never shown again.",
        ("snmp_credentials",),
        items=(("snmp_credentials", "Add an SNMP credential",
                "Named, so that many devices can share one. SNMP v1, v2c community, or v3 user "
                "with authentication and privacy. Add a credential, delete one that no device "
                "uses."),
               ("snmp_credentials", "Change an SNMP credential's secret",
                "Change secret gives a credential a new community or new passwords. For one "
                "that devices use, the monitoring engine checks each device with the new "
                "secret and changes it there first, and the devices keep their history.")),
        short="SNMP"),
    Section(
        "logins", "Data", "Config backup logins",
        "The read-only logins that the config backup engine signs in to devices with, and the one "
        "place to change their passwords.",
        ("logins", "loginsengine", "loginsleft", "loginslocked", "hostkeys"),
        items=(("logins", "Add a config backup login",
                "The login, user name, and password that Oxidized uses to read a device's "
                "config over SSH. The engine's device list, router.db."),
               ("logins", "Change a login's password",
                "A new password or enable password for every device that uses the login."),
               ("logins", "Enable password",
                "A login's optional enable password, for privileged mode: the node's enable "
                "variable. enable_env for patchbay settings import."),
               ("logins", "Switch to patchbay's files",
                "A hand-written config and router.db: once the devices and their logins are "
                "here, patchbay keeps a copy of each file beside it and writes its own."),
               ("hostkeys", "SSH host keys",
                "Each device's recorded SSH host key fingerprint, known_hosts, a changed or "
                "refused key, and Forget key after a device was replaced.")),
        short="Logins"),
    Section(
        "cables", "Your network", "Cables and names",
        "What nothing can discover: cables, other names for a device, switches that can't "
        "report themselves, and management controllers.",
        ("cables", "live-conflicts", "conflicts"),
        tables=("cables", "aliases", "unmanaged_switches", "components"),
        short="Cables"),
    Section(
        "internet", "Your network", "Internet and capacity",
        "Your internet lines, where they arrive, and the lines that are slower than their port.",
        ("internet",), tables=("internet", "capacities"),
        short="Internet"),
    Section(
        "vlans", "Your network", "VLANs and the Routed map",
        "The VLANs that a trunk carries, and the order of networks on the Routed map.",
        ("vlan_filters",), tables=("vlan_filters", "routed_order"),
        short="VLANs"),
    Section(
        "panels", "Your network", "Patch panels",
        "How patchbay finds panel positions in your switches' port descriptions.",
        ("patch_panels",), tables=("patch_panels",),
        short="Panels"),
    Section(
        "addresses", "Behavior", "Address lists",
        "Which address scopes the pages, search, snapshots, and MCP show, and which drift "
        "judges.",
        ("addresses",), groups=("addresses",),
        short="Addresses"),
    Section(
        "polling", "Behavior", "Polling and updates",
        "How often patchbay polls, what it asks LibreNMS for, and whether it checks for new "
        "releases.",
        ("polling",), groups=("polling", "updates"),
        short="Polling"),
    Section(
        "backups", "Behavior", "Backups and snapshots",
        "Scheduled database backups, daily and alert snapshots, and how many config "
        "versions to keep.",
        ("backups", "live-backups", "live-share", "live-download"),
        groups=("backups", "snapshots", "alert-snapshots", "config-history"),
        short="Backups"),
    Section(
        "access", "Access", "Sign-in and MCP token",
        "The password that signs you in, and the token that an AI assistant opens /mcp with.",
        ("access", "session", "signout", "mcp"),
        items=(("access", "Password",
                "Change the sign-in password. Changing it signs out every other session. "
                "patchbay access set-password."),
               ("session", "Sign-in lifetime",
                "How long a sign-in lasts: 12 hours to 1 year, 30 days by default."),
               ("signout", "Sign out everywhere",
                "End every sign-in, in every browser and on every device, this one too."),
               ("mcp", "MCP token",
                "The bearer token that an AI assistant opens /mcp with. Create, replace, or "
                "revoke it.")),
        short="Sign-in"),
    Section(
        "file", "Access", "Settings file and history",
        "The settings file beside these settings, an export of them, and the recent changes.",
        ("file", "live-file", "settingsfile", "export", "live-export", "changes", "live-changes",
         "unusedlines"),
        items=(("file", "Settings file",
                "settings.toml: what differs from these settings, and importing it."),
               ("export", "Export these settings",
                "These settings as a settings file, without credentials and webhook URLs."),
               ("changes", "Recent changes",
                "History: who changed which setting, when, before and after."),
               ("file", "Lines that no longer do anything",
                "Env file lines that patchbay read only on its first start.")),
        short="File"),
)

BY_SLUG = {s.slug: s for s in SECTIONS}
# ids that rows and boxes on a section get: device-core1, snmp-public, ...
PREFIXES = {"device-": "devices", "neighbor-": "devices", "snmp-": "snmp", "login-": "logins",
            "managed-": "sources"}


def group_url(group: str) -> str:
    """Where a group's heading is on the overview (#539)."""
    return "/settings" + "#group-" + group.lower().replace(" ", "-")


def _anchors() -> dict[str, Section]:
    out: dict[str, Section] = {}
    for s in SECTIONS:
        names = [*s.anchors, *s.tables, *(f"live-{t}" for t in s.tables), *s.groups]
        for g in view.GROUPS:
            if g[0] in s.groups:
                names += [f"live-{n}" for n in g[2]]
        for a in names:
            out.setdefault(a, s)
            if not a.startswith("live-"):
                out.setdefault(f"h-{a}", s)
    # a source's row is row-<source>; an entry's row is row-<hash>, which
    # names no setting, so it goes to the overview
    for name in SOURCES:
        out.setdefault(f"row-{name}", BY_SLUG["sources"])
    out.setdefault("h-snmp", BY_SLUG["snmp"])
    return out


ANCHORS = _anchors()


def section_of(anchor: str) -> Section | None:
    """The section that shows an anchor of the old page, or None."""
    if anchor in BY_SLUG:
        return BY_SLUG[anchor]
    if anchor in ANCHORS:
        return ANCHORS[anchor]
    # a setting's name: a table, a value, or one with a section of its own
    if (a := view.anchor(anchor)) in ANCHORS:
        return ANCHORS[a]
    return next((BY_SLUG[slug] for p, slug in PREFIXES.items() if anchor.startswith(p)), None)


def url(anchor: str) -> str:
    """The address of an anchor: its section's page, with the anchor unless
    it is the section itself. Anything unknown goes to the overview."""
    s = section_of(anchor)
    if s is None:
        return "/settings"
    if anchor in view.SINGLES:
        anchor = f"live-{anchor}"           # a value's own form
    elif anchor not in ANCHORS and not any(anchor.startswith(p) for p in PREFIXES):
        anchor = view.anchor(anchor)        # a setting's name
    if anchor in (s.slug, s.anchors[0]):
        return f"/settings/{s.slug}"
    return f"/settings/{s.slug}#{anchor}"


def setting_section(name: str) -> Section | None:
    """The section that shows a setting, by its name in settings_store."""
    own = {"sources": "sources", "plugins": "sources", "mcp_token": "access", "password": "access",
           "session_lifetime": "access", "sessions": "access"}
    return BY_SLUG[own[name]] if name in own else section_of(view.anchor(name))


def redirects() -> dict[str, Any]:
    """What the overview's script sends an old `/settings#anchor` to."""
    out = {a: url(a) for a in ANCHORS}
    out.update({s.slug: f"/settings/{s.slug}" for s in SECTIONS})
    out.update({n: url(n) for n in (*view.TABLES, *view.SINGLES)})
    return out


def nav() -> list[dict[str, Any]]:
    """The sections, in their groups, for the row of tabs."""
    return [{"name": g, "sections": [s for s in SECTIONS if s.group == g]} for g in GROUPS]


# --- the search ---------------------------------------------------------------

@dataclass(frozen=True)
class Entry:
    section: Section
    anchor: str
    title: str
    text: str
    also: str = ""          # more words that find it, such as its block's heading

    @property
    def href(self) -> str:
        return f"/settings/{self.section.slug}#{self.anchor}"


def _index() -> tuple[Entry, ...]:
    out: list[Entry] = []
    for s in SECTIONS:
        out.append(Entry(s, s.anchors[0], s.title, s.description))
        for name in s.tables:
            t = view.TABLES[name]
            labels = ", ".join(f.label for f in t.fields.values())
            out.append(Entry(s, name, t.title, f"{t.help} {t.add}: {labels}."))
        for anchor, heading, names in view.GROUPS:
            if anchor not in s.groups:
                continue
            for n in names:
                v = view.single(n)
                out.append(Entry(s, f"live-{n}", v.title, v.help, heading))
        for anchor, title, words in s.items:
            out.append(Entry(s, anchor, title, words))
    return tuple(out)


INDEX = _index()


def _words(q: str) -> list[str]:
    return [w for w in q.lower()[:QUERY_MAX].split() if w]


def search(q: str) -> list[dict[str, Any]]:
    """The settings whose name or description has every word of `q`, the
    ones whose name has them first, in the order of the sections."""
    words = _words(q)
    if not words:
        return []
    hits = []
    for i, e in enumerate(INDEX):
        title = e.title.lower()
        whole = f"{title} {e.text.lower()} {e.also.lower()}"
        if all(w in whole for w in words):
            hits.append((not all(w in title for w in words), i, e))
    hits.sort(key=lambda h: (h[0], h[1]))
    return [{"entry": e, "href": e.href, "title": marks(e.title, words),
             "text": marks(snippet(e.text, words), words)}
            for _, _, e in hits[:RESULTS_MAX]]


def snippet(text: str, words: list[str]) -> str:
    """The help text around the first word that matched, about SNIPPET long."""
    if len(text) <= SNIPPET:
        return text
    at = min((p for w in words if (p := text.lower().find(w)) >= 0), default=0)
    start = max(0, text.rfind(" ", 0, max(0, at - SNIPPET // 3)) + 1)
    end = text.find(" ", start + SNIPPET)
    part = text[start:] if end < 0 else text[start:end]
    return ("…" if start else "") + part + ("…" if end >= 0 else "")


def marks(text: str, words: list[str]) -> list[tuple[str, bool]]:
    """`text` in pieces, each marked if it is a word of the search, for the
    template to escape and wrap: never markup in the text itself."""
    if not words:
        return [(text, False)]
    pattern = re.compile("|".join(re.escape(w) for w in sorted(set(words), key=len,
                                                              reverse=True)), re.I)
    out, at = [], 0
    for m in pattern.finditer(text):
        if m.start() > at:
            out.append((text[at:m.start()], False))
        out.append((m.group(), True))
        at = m.end()
    if at < len(text):
        out.append((text[at:], False))
    return out


def index_for_page() -> list[dict[str, str]]:
    """The index as the page's own script reads it, to offer matches as you
    type. The no-script search is the results page."""
    return [{"s": e.section.title, "t": e.title, "d": f"{e.text} {e.also}".strip(), "h": e.href}
            for e in INDEX]


# --- each section's state -------------------------------------------------------

def _state(text: str, problems: int = 0, tone: str = "") -> dict[str, Any]:
    """`tone`: "ok", "warn", "info", or "" for nothing to say. `problems` is
    what the section's link badges (#541): how many things need attention,
    and nothing at all when none do."""
    return {"text": text, "problems": problems, "tone": tone}


def _n(count: int, one: str, many: str | None = None) -> str:
    return f"{count} {one if count == 1 else (many or one + 's')}"


def _entries(v: Mapping[str, Any], names: tuple[str, ...]) -> int:
    return sum(len(t["rows"]) for t in v.get("tables", ()) if t["name"] in names)


def _value(v: Mapping[str, Any], name: str) -> dict[str, Any] | None:
    return next((i for g in v.get("groups", ()) for i in g["items"] if i["name"] == name), None)


def states(v: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Each section's state, in a few words, from the page's own context:
    what the overview's cards and the section links say. Empty when the page
    couldn't read the settings. A section whose part of the context isn't
    what this expects says nothing, rather than closing every page."""
    if not v.get("readable"):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for slug, how in _STATES.items():
        try:
            out[slug] = how(v)
        except (KeyError, TypeError, AttributeError, ValueError):
            log.warning("settings: no state for the %s section", slug, exc_info=True)
    return out


def _sources(v: Mapping[str, Any]) -> dict[str, Any]:
    src = v["sources"]
    ages = v.get("ages") or {}
    failed = set(src.get("failed") or ())
    # polling well: the data is fresh, and the last poll didn't say the source failed (#542)
    well = sum(1 for n, a in ages.items() if a is not None and a <= STALE_MIN and n not in failed)
    if src.get("locked") or src.get("locked_webhooks"):
        return _state("credentials unreadable", 1, "warn")
    if ages:
        return _state(f"{well} of {len(ages)} polling well", len(ages) - well,
                      "ok" if well == len(ages) else "warn")
    n = len(src["rows"]) + len(src["managed"])
    return _state(_n(n, "source")) if n else _state("none yet", 0, "warn")


def _devices(v: Mapping[str, Any]) -> dict[str, Any]:
    dv, nb = v["device_list"], v.get("neighbor_list") or {}
    missing = sum(1 for d in dv["devices"] if d["missing"])
    heard = len(nb.get("shown", ()))
    roles = sum(len(t["rows"]) for t in v["tables"] if t["name"] == "device_roles")
    parts = [_n(len(dv["devices"]), "device")] if dv["devices"] or not roles else []
    if roles:
        parts.append(_n(roles, "chosen role"))
    if missing:
        parts.append(f"{missing} not in the engine")
    if heard:
        parts.append(f"{heard} suggested")
    return _state(", ".join(parts), missing,
                  "warn" if missing else "info" if heard else "")


def _snmp(v: Mapping[str, Any]) -> dict[str, Any]:
    credentials = v["device_list"]["credentials"]
    change = (v.get("snmp_change") or {}).get("pending")
    if change:      # a new secret that the engine is changing (#415)
        return _state(f"changing the secret of {change['credential']}",
                      0, "info")
    needs = sum(1 for c in credentials if c["needs"] and not c["saved"])
    return _state(_n(len(credentials), "credential")
                  + (f", {needs} without a secret" if needs else ""),
                  needs, "warn" if needs else "")


def _logins(v: Mapping[str, Any]) -> dict[str, Any]:
    lg = v["logins"]
    unsaved = sum(1 for r in lg["rows"] if r["state"] != "saved")
    engine = lg["engine"]
    trouble = engine.state in ("unreachable", "hand-written") and not engine.quiet
    return _state(_n(len(lg["rows"]), "login")
                  + (f", {unsaved} without a password" if unsaved else "")
                  + (", engine files not written" if trouble else ""),
                  unsaved + trouble, "warn" if unsaved or trouble else "")


def _cables(v: Mapping[str, Any]) -> dict[str, Any]:
    conflicts = len(v.get("conflicts") or ())
    verb = "disagrees" if conflicts == 1 else "disagree"
    n = _entries(v, BY_SLUG["cables"].tables)
    return _state(_n(n, "entry", "entries")
                  + (f", {conflicts} {verb} with the network" if conflicts else ""),
                  conflicts, "warn" if conflicts else "")


def _internet(v: Mapping[str, Any]) -> dict[str, Any]:
    lines = next((t for t in v["tables"] if t["name"] == "internet"), {"rows": []})["rows"]
    off_map = sum(1 for r in lines if any(c.get("warn") for c in r["cells"]))
    n = _entries(v, BY_SLUG["internet"].tables)
    return _state(_n(len(lines), "line") + (f", {off_map} not on the map" if off_map else ""),
                  off_map, "warn" if off_map else "")


def _vlans(v: Mapping[str, Any]) -> dict[str, Any]:
    n = _entries(v, BY_SLUG["vlans"].tables)
    return _state(_n(n, "entry", "entries"))


def _panels(v: Mapping[str, Any]) -> dict[str, Any]:
    n = _entries(v, ("patch_panels",))
    return _state(_n(n, "panel") if n else "looks for [12]")


def _interval(seconds: Any) -> str:
    """A poll interval in words: "5 minutes", "minute", "90 seconds"."""
    try:
        n = int(seconds)
    except (TypeError, ValueError):
        return f"{seconds} seconds"
    for size, unit in ((3600, "hour"), (60, "minute"), (1, "second")):
        if n and n % size == 0:
            k = n // size
            return unit if k == 1 else f"{k} {unit}s"
    return f"{n} seconds"


def _addresses(v: Mapping[str, Any]) -> dict[str, Any]:
    shown = _value(v, "address_scopes")
    judged = _value(v, "address_drift_scopes")
    if not shown or not judged:
        return _state("")
    n_shown = sum(1 for text in shown["inputs"].values() if text)
    n_judged = sum(1 for text in judged["inputs"].values() if text)
    total = len(shown["inputs"])
    return _state(f"{n_shown} of {total} scopes shown, {n_judged} judged")


def _polling(v: Mapping[str, Any]) -> dict[str, Any]:
    poll = _value(v, "poll_interval")
    every = (poll["inputs"][""] or poll["single"].default) if poll else ""
    updates = _value(v, "update_check")
    return _state(f"every {_interval(every)}"
                  + ("" if not updates or updates["inputs"][""] else ", no update check"))


def _backups(v: Mapping[str, Any]) -> dict[str, Any]:
    b = v.get("backups") or {}
    if b.get("tried") and not b.get("ok"):
        return _state("last scheduled backup failed", 1, "warn")
    if b.get("mode") == "off":
        return _state("scheduled backups off", 1, "warn")
    if b.get("newest_ago") or b.get("tried"):
        return _state(f"last backup {b.get('newest_ago') or b.get('ago_text')} ago", 0, "ok")
    return _state("daily backups on")


def _access(v: Mapping[str, Any]) -> dict[str, Any]:
    si, mcp = v["signin"], v["mcp"]
    on = si["mode"] not in ("none", "", None)
    lasts = f", lasts {si['lifetime']}" if si.get("lifetime") else ""
    return _state((f"sign-in on{lasts}" if on else "sign-in off")
                  + (", MCP token set" if mcp["exists"] or mcp["env"] else ""),
                  0, "" if on else "warn")


def _file(v: Mapping[str, Any]) -> dict[str, Any]:
    f = v["file"]
    if f.get("errors"):
        return _state("patchbay can't use the file", len(f["errors"]), "warn")
    if f.get("changes"):
        return _state(f"the file differs: {_n(len(f['changes']), 'difference')}",
                      0, "info")
    return _state("the file matches", 0, "ok") if f.get("found") else _state("no settings file")


_STATES = {"sources": _sources, "devices": _devices, "snmp": _snmp, "logins": _logins,
           "cables": _cables, "internet": _internet, "vlans": _vlans, "panels": _panels,
           "addresses": _addresses, "polling": _polling, "backups": _backups,
           "access": _access, "file": _file}
