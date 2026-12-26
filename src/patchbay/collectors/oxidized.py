"""Oxidized collector: parse per-port VLAN membership out of device configs.

The running configs Oxidized backs up are the authoritative record of access
and trunk membership — richer than anything SNMP exposes on these switches.
Configs are read through `config_view.poll_reader`: the REST API, or the
managed engine's own files when patchbay writes its config (#357). They are
parsed in memory and DISCARDED: they contain secrets and must never land in
patchbay's database. Only the derived port/VLAN facts are stored.
"""

from __future__ import annotations

import re
import sqlite3

from ..config import Settings
from .. import db, source_kinds
from . import register
from ..config_view import (UNREAD_FAILED, UNREAD_NO_VLANS, UNREAD_NODES, UNREAD_NOT_FETCHED,
                           UNREAD_NOT_RUN, UNREAD_SHORT, ox_current, ox_node_time, ox_ts, poll_reader)
from ..normalize import canonical_name, retire_source_names, stored_name_resolver
from ..ports import port_kind
from ..sources import SOURCES
from ..words import counted

NAME = "oxidized"
# raw_payloads' endpoint for the names of the engine's nodes (#552)
NODE_NAMES = "node_names"
# the roles that say what VLANs a port carries (none); the others (mirror,
# LAG member, stacking, hidden VLANs) describe a port without saying it
VLAN_ROLES = ("routed", "no-vlan")


def _expand_range(a: str, b: str) -> list[str]:
    """FastIron 'ethe 1/2/1 to 1/2/3' — the range varies the last component."""
    pa, pb = a.rsplit("/", 1), b.rsplit("/", 1)
    if pa[0] != pb[0] or not (pa[1].isdigit() and pb[1].isdigit()):
        return [a, b]
    return [f"{pa[0]}/{i}" for i in range(int(pa[1]), int(pb[1]) + 1)]


def _ironware_ports(text: str, keyword: str = r"ethe(?:rnet)?\s+") -> list[str]:
    """The ports a FastIron list names: `ethe 1/1/1 to 1/1/3 ethe 1/1/9`."""
    ports: list[str] = []
    for pm in re.finditer(keyword + r"(\d+/\d+/\d+)(?:\s+to\s+(\d+/\d+/\d+))?", text):
        ports += _expand_range(pm.group(1), pm.group(2)) if pm.group(2) else [pm.group(1)]
    return ports


def parse_ironware(text: str) -> tuple[dict[int, str], list[tuple[str, int, bool]],
                                       list[tuple[str, str, str]]]:
    """FastIron vlan blocks -> ({vid: name}, [(interface, vid, tagged)],
    [(interface, role, detail)]).

    Ports untagged nowhere fall into the default VLAN implicitly, which the
    caller resolves against the interface table. `dual-mode N` on a port
    tagged in VLAN N makes N its untagged (native) VLAN. Roles beyond the
    mirror ones: `lag-member` for a port in a LAG (`lag ... ports ethe ...`,
    or an older `trunk ethe ...`), whose VLANs are the LAG's, and
    `stacking` for a stack port, which carries the stack, not VLANs (#295).
    A VLAN can name a LAG by its id (`tagged lag 1`, FastIron 8.0.61 and
    later): its member ports carry the VLAN. A LAG member that no VLAN line
    names carries the VLANs of its LAG's primary port (`primary-port`, or
    the first member listed), or of another member a VLAN line names; if no
    VLAN line names any member, its members are `vlans-hidden`, so the
    default-VLAN fill isn't taken as their VLANs.
    A standalone switch lists default `stack-port` lines that are data ports
    until stacking is on: they're stack ports only with `stack enable` or a
    second `stack unit`, and never one that a VLAN line names.
    """
    names: dict[int, str] = {}
    rows: list[tuple[str, int, bool]] = []
    roles: list[tuple[str, str, str]] = []
    dual: dict[str, int] = {}
    stack: list[str] = []
    lag_ids: dict[int, str] = {}                # LAG id -> name
    lag_ports: dict[str, list[str]] = {}        # LAG name -> member ports
    lag_primary: dict[str, str] = {}            # LAG name -> primary port
    lag_rows: list[tuple[int, int, bool]] = []  # (LAG id, VLAN, tagged)
    vid = None
    iface = None
    lag = None
    for line in text.splitlines():
        m = re.match(r"^vlan (\d+)(?: name (\S+))?", line)
        if m:
            vid = int(m.group(1))
            names[vid] = m.group(2) or ""
            iface = lag = None
            continue
        # global mirror-port designates the destination a source port copies to
        m = re.match(r"^mirror-port ethe(?:rnet)?\s+(\S+)", line)
        if m:
            roles.append((f"ethernet{m.group(1)}", "monitor-dst", "mirror destination"))
            continue
        m = re.match(r"^\s*stack-(?:port|trunk)\s+(.+)$", line)
        if m:
            stack += [f"ethernet{p}"
                      for p in _ironware_ports(m.group(1), r"(?:ethe(?:rnet)?\s+)?")]
            continue
        if not line.startswith(" "):
            vid = None
            m = re.match(r"^interface ethe(?:rnet)?\s+(\S+)", line)
            iface = f"ethernet{m.group(1)}" if m else None
            m = re.match(r'^lag\s+"?([^"\s]+)"?(?:.*\bid\s+(\d+))?', line)
            lag = m.group(1) if m else None
            if m and m.group(2):
                lag_ids[int(m.group(2))] = lag
            if m := re.match(r"^trunk\s+(?:switch\s+|server\s+)?(ethe.+)$", line):
                members = [f"ethernet{p}" for p in _ironware_ports(m.group(1))]
                lag_ports[f"trunk {len(lag_ports)}"] = members
                roles += [(p, "lag-member", "member of a trunk group") for p in members]
            continue
        if lag and (m := re.match(r"^\s+primary-port\s+(?:ethe(?:rnet)?\s+)?(\S+)", line)):
            lag_primary[lag] = f"ethernet{m.group(1)}"
            continue
        if lag and (m := re.match(r"^\s+ports\s+(.+)$", line)):
            members = [f"ethernet{p}" for p in _ironware_ports(m.group(1))]
            lag_ports.setdefault(lag, []).extend(members)
            roles += [(p, "lag-member", f"member of lag {lag}") for p in members]
            continue
        m = re.match(r"^ dual-mode\s+(\d+)\s*$", line)
        if m and iface:
            dual[iface] = int(m.group(1))
            continue
        m = re.match(r"^ monitor ethe(?:rnet)?\s+(\S+)(?:\s+(\S+))?", line)
        if m and iface:
            roles.append((iface, "monitor-src",
                          f"mirrored to ethernet{m.group(1)}"
                          + (f" ({m.group(2)})" if m.group(2) else "")))
            continue
        m = re.match(r"^ (tagged|untagged) (.+)$", line)
        if m and vid is not None:
            tagged = m.group(1) == "tagged"
            rows += [(f"ethernet{p}", vid, tagged) for p in _ironware_ports(m.group(2))]
            for lm in re.finditer(r"\blag\s+(\d+)(?:\s+to\s+(\d+))?", m.group(2)):
                first = int(lm.group(1))
                lag_rows += [(n, vid, tagged)
                             for n in range(first, int(lm.group(2) or first) + 1)]
    # a VLAN that names a LAG by id is on the LAG's member ports
    rows += [(p, v, t) for n, v, t in lag_rows for p in lag_ports.get(lag_ids.get(n, ""), [])]
    # dual-mode: the port's native VLAN, untagged, among the ones it tags
    rows = [(i, v, t and dual.get(i) != v) for i, v, t in rows]
    rows += [(i, v, False) for i, v in dual.items() if (i, v, False) not in rows]
    rows = list(dict.fromkeys(rows))
    # a LAG's members carry the same VLANs; the config may name only one
    by_port: dict[str, list[tuple[int, bool]]] = {}
    for i, v, t in rows:
        by_port.setdefault(i, []).append((v, t))
    for lag, members in lag_ports.items():
        src = next((p for p in (lag_primary.get(lag), *members) if p in by_port), None)
        if src is not None:
            rows += [(p, v, t) for p in members if p not in by_port for v, t in by_port[src]]
    named = {i for i, _, _ in rows}
    # stack ports only when stacking is on; a port a VLAN names is a data port
    if (re.search(r"^\s*stack enable\s*$", text, re.M)
            or len(set(re.findall(r"^stack unit (\d+)", text, re.M))) > 1):
        roles += [(p, "stacking", "a stack port") for p in stack if p not in named]
    # the default-VLAN fill would give a LAG member VLAN 1 alone, which may
    # not be what its LAG carries
    roles += [(i, "vlans-hidden", "a member of a LAG that no VLAN line names")
              for i, r, _ in roles if r == "lag-member" and i not in named]
    return names, rows, list(dict.fromkeys(roles))


_ALL_VIDS = frozenset(range(1, 4094))      # what an M4300 trunk can allow


def _vids(s: str) -> set[int]:
    out: set[int] = set()
    for part in s.replace(",", " ").split():
        if "-" in part:
            a, b = part.split("-", 1)
            if a.isdigit() and b.isdigit() and int(b) - int(a) < 4096:
                out |= set(range(int(a), int(b) + 1))
        elif part.isdigit():
            out.add(int(part))
    return out


def _netgear_monitor(text: str) -> list[tuple[str, str, str]]:
    """M4300 SPAN sessions:

      monitor session 1 source vlan 1
      monitor session 1 destination interface 1/0/14

    A destination port transmits copies of the source traffic. It doesn't
    forward, learn, or advertise, so no discovery protocol can ever say what
    it's plugged into — only a declaration can.
    """
    srcs: dict[str, list[str]] = {}
    dsts: dict[str, str] = {}
    for m in re.finditer(r"^\s*monitor session (\d+) (source|destination) "
                         r"(vlan|interface) (\S+)", text, re.M):
        sess, side, kind, what = m.groups()
        if side == "destination" and kind == "interface":
            dsts[sess] = what
        elif side == "source":
            srcs.setdefault(sess, []).append(f"{kind} {what}")
    roles: list[tuple[str, str, str]] = []
    for sess, port in dsts.items():
        what = ", ".join(srcs.get(sess, [])) or "no source configured"
        roles.append((port, "monitor-dst", f"session {sess} mirrors {what}"))
    for sess, sources in srcs.items():
        for s in sources:
            if s.startswith("interface "):
                roles.append((s.removeprefix("interface "), "monitor-src",
                              f"session {sess} mirrored to "
                              f"{dsts.get(sess, 'an unconfigured port')}"))
    return roles


def _netgear_ports(line: str) -> list[str]:
    """The ports that a line of an M4300 config opens a block for: one, a LAG,
    or a range on one unit (`interface 1/0/1-1/0/4`)."""
    m = re.fullmatch(r"interface (?:(lag \d+)|(\d+/\d+/)(\d+)(?:-(\d+/\d+/)(\d+))?)", line)
    if not m:
        return []
    lag, unit, first, last_unit, last = m.groups()
    if lag:
        return [lag]
    if last_unit not in (None, unit) or int(last or first) - int(first) > 999:
        return []
    return [f"{unit}{n}" for n in range(int(first), int(last or first) + 1)]


def _netgear_auto_trunk(text: str) -> bool:
    """Whether Auto-Trunk is on: a port in general mode, with default settings,
    can then become a trunk for every VLAN, which the config doesn't show. It's
    off by default on the M4300, and on by default on the M4250 and M4350."""
    if m := re.search(r"^\s*(no )?switchport mode auto\s*$", text, re.M):
        return not m.group(1)
    return bool(re.search(r"^!.*\bM4[23]50\b", text, re.M))


class _NetgearPort:
    """The VLAN settings in one interface block of an M4300, for every mode.
    What each line means is from Netgear's M4300 CLI manual."""

    def __init__(self) -> None:
        self.mode = "general"
        self.pvid: dict[str, int] = {}          # mode -> its untagged VLAN
        self.allowed: set[int] | None = None    # trunk: None is the default, all
        self.member: set[int] = set()           # general: `include`
        self.out: set[int] = set()              # general: `exclude`, or `auto` (GVRP only)
        self.tagging: set[int] = set()          # general
        self.private: dict[str, set[int]] = {}  # private VLAN mode -> its VLANs
        self.plain = True       # False: not certain to be in VLAN 1 by default
        self.hidden = False     # True: can be in VLANs that the config doesn't show
        self.hidden_why = ""
        self.learns = ""        # "GVRP" or "MVRP": on if the switch has it on
        self.routing = False
        self.lag: str | None = None

    def read(self, s: str) -> None:
        if m := re.fullmatch(r"switchport mode (access|trunk|general)", s):
            self.mode = m.group(1)
        elif m := re.fullmatch(r"switchport mode private-vlan (host|promiscuous)", s):
            self.mode = m.group(1)
        elif s == "routing":
            self.routing, self.plain = True, False
        elif s in ("mvrp", "set gvrp interfacemode"):
            # it learns VLANs from its neighbor, if the protocol is on globally
            self.learns = "MVRP" if s == "mvrp" else "GVRP"
        elif s.startswith("switchport mode "):
            # in a mode not read here
            self.hidden, self.plain = True, False
            self.hidden_why = f"in a mode patchbay doesn't read ({s})"
        elif m := re.fullmatch(r"switchport private-vlan host-association (\d+) (\d+)", s):
            self.private["host"] = {int(m.group(1)), int(m.group(2))}
        elif m := re.fullmatch(r"switchport private-vlan mapping (\d+)(?: (add|remove))?(?: (.+))?", s):
            vids = self.private.setdefault("promiscuous", set())
            if m.group(2) == "remove":
                vids -= _vids(m.group(3) or "")
            else:
                vids |= {int(m.group(1))} | _vids(m.group(3) or "")
        elif m := re.fullmatch(r"addport (lag \d+|[\d/]+)", s):
            self.lag = m.group(1)
        elif m := re.fullmatch(r"vlan participation (include|exclude|auto) (.+)", s):
            vids = _vids(m.group(2))
            self.member -= vids
            self.out -= vids
            (self.member if m.group(1) == "include" else self.out).update(vids)
        elif m := re.fullmatch(r"vlan tagging (.+)", s):
            self.tagging |= _vids(m.group(1))
        elif m := re.fullmatch(r"switchport trunk allowed vlan(?: (add|remove|except))?(?: (.+))?", s):
            how, vids = m.group(1), _vids(m.group(2) or "")
            before = _ALL_VIDS if self.allowed is None else self.allowed
            if m.group(2) == "all":
                self.allowed = None
            else:       # a list replaces the one before, and can be empty
                self.allowed = (before | vids if how == "add" else before - vids
                                if how == "remove" else _ALL_VIDS - vids
                                if how == "except" else vids)
        elif m := re.fullmatch(r"(vlan pvid|switchport access vlan|switchport trunk native vlan)"
                               r" (\d+)", s):
            mode = {"vlan pvid": "general", "switchport access vlan": "access"}.get(
                m.group(1), "trunk")
            self.pvid[mode] = int(m.group(2))

    def no_vlan(self, existing: set[int], ip_routing: bool) -> tuple[str, str] | None:
        """(role, why) if it's certain that the port carries no VLAN (#285):
        `vlans` can also be empty because nothing here says what they are."""
        if self.routing and ip_routing:
            return "routed", "routing is on"
        if (self.mode == "trunk" and not self.hidden and self.allowed is not None
                and not (self.allowed & existing if existing else self.allowed)):
            return "no-vlan", "a trunk that allows no VLAN"
        return None

    def vlans(self, existing: set[int], configured: bool = False) -> list[tuple[int, bool]]:
        """(VLAN, tagged) for the mode that's on. `existing` is the VLAN database.
        `configured` shows the default VLAN even if no line here sets a VLAN."""
        if self.mode in ("host", "promiscuous"):
            vids = self.private.get(self.mode, set())
            return [(v, False) for v in (vids & existing if existing else vids)]
        member, tagged = set(), set()
        if self.mode == "general":
            member, tagged = self.member, self.tagging - self.out
        elif self.mode == "trunk":
            tagged = existing if self.allowed is None else self.allowed
        if existing:
            member, tagged = member & existing, tagged & existing
        elif len(tagged) > len(_ALL_VIDS) // 2:
            tagged = set()      # all but a few, and nothing says which exist
        untagged = self.pvid.get(self.mode)
        if untagged is None and 1 in existing and (
                configured or self.plain or self.mode == "access" or member or tagged):
            # untagged VLAN 1 is the default in every mode, and the config
            # doesn't print defaults (#278). Don't guess it, though: a port
            # with rows passes only those VLANs on the map, one without any
            # passes them all
            untagged = 1
        # the switch discards untagged frames on a trunk that doesn't allow its
        # native VLAN, and a general port is never in a VLAN it's excluded from
        if (self.mode == "trunk" and self.allowed is not None and untagged not in self.allowed
                or self.mode == "general" and untagged in self.out):
            untagged = None
        return [(v, v in tagged and v != untagged)
                for v in member | tagged | ({untagged} if untagged else set())]


def parse_netgear(text: str) -> tuple[dict[int, str], list[tuple[str, int, bool]],
                                      list[tuple[str, str, str]]]:
    """M4300 running-config, both dialects:

      vlan database                      interface 1/0/3
      vlan 13,14,21-24,73                 switchport mode access
      vlan name 13 "VM13"                 switchport access vlan 73
                                         interface 1/0/11
      interface 1/0/16                    switchport mode trunk
       vlan participation include 24      switchport trunk native vlan 13
       vlan pvid 24                       switchport trunk allowed vlan 1,24,73
       vlan tagging 24

    'Trunk Allowed VLANs 1-4093' is the factory default meaning "everything
    that exists", so allowed/tagged sets are clipped to the VLAN database.

    A port keeps the settings of all three modes (access, trunk, and general,
    the default, which the `vlan` lines configure), and the config prints them
    whichever mode is on. Only those of the port's mode count (#259), and a
    member of a LAG has the LAG's VLANs, not its own (#266). A private VLAN port
    is untagged in its primary and secondary VLANs.

    A port that carries no VLAN gets a role instead of rows: `routed` (`routing`
    on the port or its LAG) or `no-vlan` (a trunk that allows none). Its other
    VLAN settings have no effect. `routing` counts only with `ip routing`, the
    setting for the whole switch: the manual doesn't say what the port does
    without it.
    """
    names: dict[int, str] = {}
    existing: set[int] = set()
    for m in re.finditer(r"^\s*vlan ([\d,\- ]+)\s*$", text, re.M):
        existing |= _vids(m.group(1))
    if existing:
        existing.add(1)  # the default VLAN exists even if the database omits it
    for m in re.finditer(r'^\s*vlan name (\d+) "?([^"\n]*)"?\s*$', text, re.M):
        names[int(m.group(1))] = m.group(2)
    for v in existing:
        names.setdefault(v, "")

    ports: dict[str, _NetgearPort] = {}     # and LAGs, as "lag 1"
    block: list[_NetgearPort] = []
    every = ""          # a protocol set outside a block is for every port
    on: set[str] = set()    # GVRP and MVRP do nothing until they're on globally
    for line in text.splitlines():
        s = line.strip()
        # M4300 blocks aren't indented; they close with `exit`
        if s == "exit" or s.startswith("interface "):
            block = [ports.setdefault(p, _NetgearPort()) for p in _netgear_ports(s)]
        elif not block and s == "set gvrp interfacemode":
            every = "GVRP"
        elif not block and s in ("set gvrp adminmode", "mvrp"):
            on.add("GVRP" if "gvrp" in s else "MVRP")
        for port in block:
            port.read(s)

    stacking = set(re.findall(r"^\s*stack-port (\S+) stack\s*$", text, re.M))
    auto_trunk = _netgear_auto_trunk(text)
    for name, port in ports.items():
        learns = port.learns or every
        if learns in on and not port.hidden:
            port.hidden, port.hidden_why = True, learns
        port.hidden = port.hidden or name in stacking
        port.plain = port.plain and not port.hidden and not auto_trunk
    ip_routing = bool(re.search(r"^\s*ip routing\s*$", text, re.M))
    rows: list[tuple[str, int, bool]] = []
    roles = _netgear_monitor(text)
    for name, port in ports.items():
        if name.startswith("lag "):
            continue        # its VLANs show on its members
        physical = bool(re.fullmatch(r"\d+/0/\d+", name))     # slot 0
        lag = None
        if port.lag:
            # the LAG by the name in `addport`, or by its number: 0/3/1 is lag 1.
            # One without a block has only default settings: untagged VLAN 1.
            lag_name = port.lag if port.lag in ports else f"lag {re.split('[ /]', port.lag)[-1]}"
            lag = ports.get(port.lag) or ports.get(lag_name) or _NetgearPort()
            if physical:
                # its VLANs are the LAG's: alone it's no spare (#295)
                roles.append((name, "lag-member", f"member of {lag_name}"))
        # the VLANs below may not be all it carries (#295)
        own = lag or port
        if physical and name in stacking:
            roles.append((name, "stacking", "a stack port"))
        elif physical and own.hidden:
            roles.append((name, "vlans-hidden", own.hidden_why or "GVRP"))
        elif (physical and auto_trunk and own.mode == "general"
              and not (own.pvid or own.member or own.tagging or own.out)):
            roles.append((name, "vlans-hidden", "Auto-Trunk"))
        none = own.no_vlan(existing, ip_routing)
        if none:
            if physical:
                roles.append((name, none[0], none[1] + (", set on its LAG" if lag else "")))
        elif lag:
            rows += [(name, v, tagged) for v, tagged in lag.vlans(existing, configured=True)]
        else:
            rows += [(name, v, tagged) for v, tagged in port.vlans(existing)]
    return names, rows, roles


PARSERS = {"ironware": parse_ironware, "netgear": parse_netgear}


class OxidizedCollector:
    name = NAME
    # it reads what the switches themselves are configured to do
    kind = source_kinds.MONITORING
    title = SOURCES[NAME].title

    def configured(self, settings: Settings) -> bool:
        return bool(settings.oxidized_url)

    def collect(self, settings: Settings, conn: sqlite3.Connection) -> str:
        parsed = []
        vlans: list[tuple[int, str | None]] = []
        # every config is fetched before the first write: the caller's
        # transaction holds SQLite's write lock from then on (#109)
        configs: dict[str, str] = {}
        with poll_reader(settings) as reader:
            nodes = reader.nodes()
            for node in nodes:
                model = (node.get("model") or "").lower()
                status = (node.get("last") or {}).get("status") or node.get("status")
                if model not in PARSERS or status != "success":
                    continue
                full = node.get("full_name") or node.get("name")
                text = ox_current(reader, full)
                if text is not None:
                    configs[full] = text

        # the write phase: no network I/O from here on
        # the nodes' names alone, never a node's variables (an enable
        # password can be one): Settings lists them while the engine runs on
        # its own files (#552)
        db.save_raw(conn, source=NAME, endpoint=NODE_NAMES, payload=sorted(
            {str(n.get("full_name") or n.get("name")) for n in nodes
             if isinstance(n, dict) and (n.get("full_name") or n.get("name"))}))
        # before #98 an IP-named node was cut to its first octet; hand
        # that name's rows to the node's full name (when only one node
        # cut to it)
        renames: dict[str, set[str]] = {}
        for node in nodes:
            n = node.get("name") or node.get("full_name") or ""
            renames.setdefault(n.split(".")[0].lower(), set()).add(canonical_name(n))
        retire_source_names(conn, NAME, renames)
        resolve = stored_name_resolver(conn)
        found = []
        # when each parsed node's config was backed up (#297): the end of
        # Oxidized's last successful run, which the config fetched is the
        # result of. Keyed by node, as a device's VLANs are as old as the
        # oldest of its nodes' configs.
        backed_up: dict[str, tuple[str, float | None]] = {}   # node -> (dev, time)
        unread_nodes: dict[str, str] = {}                     # node -> dev
        # why each could not be read, and when that backup ran (#613)
        unread_why: dict[str, tuple[str, float | None]] = {}
        listed_nodes: set[str] = set()
        listed: set[str] = set()    # every node's name, and its device's
        unread: set[str] = set()    # the same, of the nodes without news
        for node in nodes:
            # the same name every other source's row merges under: an
            # IP-named node stays whole instead of becoming its octet
            dev = canonical_name(node.get("name") or node.get("full_name") or "")
            listed |= {dev, resolve(dev)}
            model = (node.get("model") or "").lower()
            parser = PARSERS.get(model)
            status = (node.get("last") or {}).get("status") or node.get("status")
            if parser is None:
                continue
            full = node.get("full_name") or node.get("name")
            listed_nodes.add(full)
            if status != "success" or full not in configs:
                unread |= {dev, resolve(dev)}
                unread_nodes[full] = dev
                raw = ox_node_time(node)
                if status in (None, "never"):   # it hasn't failed (#694)
                    unread_why[full] = (UNREAD_NOT_RUN, None)
                else:
                    unread_why[full] = (UNREAD_FAILED if status != "success"
                                        else UNREAD_NOT_FETCHED,
                                        ox_ts(str(raw)) if raw else None)
                continue
            # config text parsed, then dropped
            names, rows, roles = parser(configs[full])
            if not rows and not names and all(r not in VLAN_ROLES for _, r, _ in roles):
                # a fetched config that parses to nothing is a dialect the
                # parser doesn't understand (firmware change, truncated
                # backup) — keep the last good membership, don't wipe it.
                # A switch whose ports are all routed can have no VLAN.
                unread |= {dev, resolve(dev)}
                unread_nodes[full] = dev
                raw = ox_node_time(node)
                unread_why[full] = (UNREAD_NO_VLANS, ox_ts(str(raw)) if raw else None)
                continue
            if model == "ironware" and 1 in names:
                # FastIron: ports untagged in no VLAN sit in the default VLAN
                untagged_elsewhere = {i for i, v, t in rows if not t and v != 1}
                physical = [x[0] for x in conn.execute(
                    "SELECT DISTINCT i.name FROM interfaces i "
                    "JOIN devices d ON d.id = i.device_id WHERE d.name IN (?, ?)",
                    (dev, resolve(dev))) if port_kind(x[0]) == "physical"]
                rows += [(p, 1, False) for p in physical
                         if p not in untagged_elsewhere
                         and not any(r0 == p and v0 == 1 for r0, v0, _ in rows)]
            found.append((dev, names, rows, roles))
            raw = ox_node_time(node)
            backed_up[full] = (dev, ox_ts(str(raw)) if raw else None)
        # From here, port_vlans, port_roles, config_backups, and the VLANs that
        # a config proves are written by hand (#643). Two nodes can be one
        # device, and one of them can have no news: the ports that go, the
        # backup times, and "has any row left" follow from each other across
        # the four tables. db's helpers replace a source's rows device by
        # device, and only Oxidized would use more than that.
        # what the last poll left is under the name that normalize moved it
        # to, if `dev` is an alias (#284). Every delete comes before the first
        # write: two nodes can be one device. If one of them has no news, its
        # last good rows stay: only the ports that the other reports go.
        stale: dict[str, set[str] | None] = {}      # name -> ports, None for all
        for d, _, rows, roles in found:
            for dev in {d, resolve(d)}:
                if dev in unread:
                    stale.setdefault(dev, set()).update(r[0] for r in (*rows, *roles))
                else:
                    stale[dev] = None
        # a device that no node is: its switch left Oxidized, or the alias that
        # led here was wrong and has been corrected since
        if nodes:
            stale.update((r[0], None) for r in conn.execute(
                "SELECT device FROM port_vlans WHERE source = ? "
                "UNION SELECT device FROM port_roles WHERE source = ? "
                "UNION SELECT device FROM config_backups WHERE source = ?",
                (NAME, NAME, NAME)).fetchall() if r[0] not in listed)
        for dev, ports in stale.items():
            # source-scoped: a device-only delete could remove rows another
            # writer owns if parsers and firewall/vsphere sources ever
            # overlap on a device name
            if ports is None:
                conn.execute("DELETE FROM config_backups WHERE device = ? AND source = ?",
                             (dev, NAME))
            for table in ("port_vlans", "port_roles"):
                if ports is None:
                    conn.execute(f"DELETE FROM {table} WHERE device = ? AND source = ?",
                                 (dev, NAME))
                else:
                    conn.executemany(
                        f"DELETE FROM {table} WHERE device = ? AND source = ? "
                        "AND interface = ?", [(dev, NAME, p) for p in ports])
            # config evidence replaces prior trunk *assumptions* and prior
            # config rows (a VLAN deleted from the config must leave the
            # device), but never a live Q-BRIDGE report, for this device
            conn.execute("DELETE FROM device_vlans WHERE device = ? AND (source = 'trunk' "
                         "OR source = 'config' AND vid NOT IN "
                         "(SELECT vid FROM port_vlans WHERE device = ? AND source = ?))",
                         (dev, dev, NAME))
        # a node without news whose rows outlived the deletes above keeps
        # them, and so its backup time; one whose rows all went has none
        kept = {n for n, dev in unread_nodes.items() if conn.execute(
            "SELECT 1 FROM port_vlans WHERE source = ? AND device IN (?, ?) "
            "UNION ALL SELECT 1 FROM port_roles WHERE source = ? AND device IN (?, ?) "
            "LIMIT 1", (NAME, dev, resolve(dev), NAME, dev, resolve(dev))).fetchone()}
        # a node that never ran, with no earlier VLANs, has nothing to say
        unread_why = {n: w for n, w in unread_why.items()
                      if n in kept or w[0] != UNREAD_NOT_RUN}
        # names, reasons and times only, never a config (#613): the pages
        # say why a device's VLANs are old
        db.save_raw(conn, source=NAME, endpoint=UNREAD_NODES, payload=[
            {"node": n, "device": resolve(unread_nodes[n]), "why": w, "at": at}
            for n, (w, at) in sorted(unread_why.items())])
        for dev, names, rows, roles in found:
            for iface, role, detail in roles:
                conn.execute(
                    "INSERT OR REPLACE INTO port_roles "
                    "(device, interface, role, detail, source) VALUES (?, ?, ?, ?, ?)",
                    (dev, iface, role, detail, NAME))
            for iface, vid, tag in rows:
                conn.execute(
                    "INSERT OR REPLACE INTO port_vlans (device, interface, vid, tagged, source) "
                    "VALUES (?, ?, ?, ?, ?)", (dev, iface, vid, int(tag), NAME))
                conn.execute(
                    "INSERT OR IGNORE INTO device_vlans (device, vid, source) "
                    "VALUES (?, ?, 'config')", (dev, vid))
            vlans += [(vid, vname or None) for vid, vname in names.items() if vid]
            monitors = sum(role.startswith("monitor-") for _, role, _ in roles)
            parsed.append(f"{dev}: {counted(len(rows), 'port/vlan row')}"
                          + (f", {counted(monitors, 'monitor port')}" if monitors else ""))
        if nodes:       # an empty list isn't news
            conn.executemany("DELETE FROM config_backups WHERE source = ? AND node = ?",
                             [(NAME, r[0]) for r in conn.execute(
                                 "SELECT DISTINCT node FROM config_backups WHERE source = ?",
                                 (NAME,)).fetchall() if r[0] not in listed_nodes])
        for node, (dev, at) in backed_up.items():
            # a time Oxidized doesn't give is stored as unknown, never guessed
            conn.execute("DELETE FROM config_backups WHERE source = ? AND node = ?",
                         (NAME, node))
            conn.execute("INSERT INTO config_backups (device, source, node, backed_up_at) "
                         "VALUES (?, ?, ?, ?)", (dev, NAME, node, at))
        for node, dev in unread_nodes.items():
            if node not in kept:
                conn.execute("DELETE FROM config_backups WHERE source = ? AND node = ?",
                             (NAME, node))
            elif not conn.execute("SELECT 1 FROM config_backups WHERE source = ? "
                                  "AND node = ?", (NAME, node)).fetchone():
                # rows from before #297: how old they are is unknown
                conn.execute("INSERT INTO config_backups (device, source, node, "
                             "backed_up_at) VALUES (?, ?, ?, NULL)", (dev, NAME, node))
        # prune VLANs no parsed config defines any more: this source's rows
        # only, never one something still claims (a skipped or unparseable
        # device keeps its port_vlans rows, and those claims protect its
        # VLANs here). Guarded on a non-empty union across parsed configs.
        db.save_vlans(conn, source=NAME, rows=vlans or None)
        statuses = [(n.get("last") or {}).get("status") or n.get("status") for n in nodes]
        good = statuses.count("success")
        # a backup without VLANs from a node that never had any isn't a fault,
        # and nor is one that hasn't run yet
        def names(why: str) -> list[str]:
            return sorted(n for n, (w, _) in unread_why.items() if w == why)

        def some(items: list[str]) -> str:
            return ", ".join(items[:5]) + (
                f" and {len(items) - 5} more" if len(items) > 5 else "")

        plain = [n for n in names(UNREAD_NO_VLANS) if n not in kept]
        waiting = names(UNREAD_NOT_RUN)
        faults = sorted((n, w) for n, (w, _) in unread_why.items()
                        if n not in plain and n not in waiting)
        if not parsed and statuses and all(s in (None, "never") for s in statuses):
            said, waiting = "no backup since the config backup engine started", []
        elif parsed:
            said = "; ".join(parsed)
            if plain:
                said += "; no VLANs that patchbay reads in: " + some(plain)
        elif good and not faults:
            said = f"{counted(good, 'config')} backed up, with no VLANs that patchbay reads"
        else:
            said = "no VLANs read"
        if waiting:
            said += "; no backup since the engine started: " + some(waiting)
        if faults:
            said += "; unreadable: " + some([f"{n} ({UNREAD_SHORT[w]})" for n, w in faults])
        return said


register(OxidizedCollector())
