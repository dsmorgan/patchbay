"""Who reports a cable: every `links.source` value, in tiers.

A cable's tier follows from the kind of source that reports it
(source_kinds.py), so nothing here lists a collector. `read(conn)` gives the
tiers, and every set built from them, for the sources that a database knows.

Precedence when two rows claim one port, strongest first: DEVICE, then a
controller, then a cable source, then a hint, then "fdb-uplink". DECLARED is
the operator's word and follows its own rules (normalize._check_declarations),
except that it always beats a cable source. "fdb-inference" loses to any other
cable.

The sets below differ on purpose; don't merge two because they look alike.
"""
from __future__ import annotations

import re
import sqlite3

from . import source_kinds
from .source_kinds import CABLE, CONTROLLER, HYPERVISOR, Kinds

# --- the tiers that are no collector's name ---

# a device's own discovery protocol: the strongest report of a cable. Any
# collector that reads one writes it
DEVICE = ("lldp",)
# the operator's cable from Settings
DECLARED = ("declared",)
# patchbay's own guesses from MAC tables. normalize rebuilds them from the
# same MACs, so they never count as a port already taken
INFERRED = ("fdb-uplink", "fdb-inference")

# not a `links` value: a cable that the link-down rule remembers (#79)
KNOWN_CABLE = "known-cable"

# --- the map's edges, which include some that are no `links` row ---

# edges that are not cables, so no cable or VLAN setting applies to them
NOT_CABLE = ("virtualized", "oob", "tunnel")
# the map also paints the internet line as no cable. Shortcuts don't count it
# here: an internet line has settings of its own
MAP_NOT_CABLE = NOT_CABLE + ("wan",)
# drawn dashed: the guesses, and a wired host found in a MAC table
MAP_INFERRED = INFERRED + ("fdb-host",)
# what the map's detail panel, the device page, and the snapshot call each
# reporter that is no collector
_LABELS = {
    **dict.fromkeys(DEVICE, "LLDP/CDP"), **dict.fromkeys(DECLARED, "declared"),
    **dict.fromkeys(MAP_INFERRED, "MAC table"), "virtualized": "VM on host",
    "wan": "WAN", "tunnel": "tunnel", "oob": "out-of-band"}

# Names that mean something other than a collector wherever the database
# stores a source, so no plugin may take one (collectors.register). Beside
# the values above: a MAC table's placements, the devices that patchbay
# infers, a VLAN that a trunk, a config, or a subnet implies, the two that only
# the routed view uses, patchbay's own config history, and the lines of the
# poll's report that name no source. A new word goes by the rule at
# collectors._NAME instead.
RESERVED = frozenset({
    *DEVICE, *DECLARED, *INFERRED, KNOWN_CABLE, *MAP_NOT_CABLE, *MAP_INFERRED,
    source_kinds.PORT_GROUP, "fdb", "inference", "trunk", "subnet", "route",
    "wan-interface", "config", "patchbay", "normalize", "alerting", "backup",
    "devices", "notify", "pin", "poll", "poller", "settings", "snapshot"})


class LinkSources:
    """The link sources that a database knows, by tier, and the sets that the
    rules use. With only built-in sources, each is what it always was."""

    def __init__(self, kinds: Kinds) -> None:
        self.kinds = kinds

        def tier(kind: str) -> tuple[str, ...]:
            return tuple(s.link_source for s in kinds.of(kind))

        # a controller relaying what its devices discovered. It labels ports
        # its own way, so normalize also matches these to DEVICE rows by
        # device pair (#56)
        self.controller = tier(CONTROLLER)
        # a hypervisor's passing report of the switch port behind a NIC
        self.hint = tier(HYPERVISOR)
        # gear that works as a cable, naming the ports at its ends. It knows
        # its own ends, but a port of someone else's switch only at second
        # hand, so a discovery protocol on that port outranks it. It outranks
        # a hint: the gear is there for as long as it's set up, and a hint
        # can have come through it, naming the switch beyond.
        self.cable = tier(CABLE)

        # --- the sets built from them ---

        # discovery protocols, direct or relayed: these name neighbors. No
        # cable source: its ends are gear that it reports, not neighbors
        # that something heard
        self.discovery = DEVICE + self.controller
        # a source states these cables, rather than passing on a hint. They
        # outrank a hint, and keep a cable's link-down memory when its
        # declaration is removed
        self.reported = self.discovery + self.cable
        # seen on the network now, hints included. A declaration is checked
        # against these, and one of these wins the draw over it. No cable
        # source: the operator's cable wins over one, so one never
        # contradicts a declaration or stands in for it
        self.observed = self.discovery + self.hint
        # states a cable rather than infers one, so it is remembered for
        # link-down. No hint: a hint comes and goes while the cable stays
        self.stated = self.discovery + DECLARED + self.cable
        # stated, plus what link-down already remembers (spare_ports)
        self.stated_or_remembered = self.stated + (KNOWN_CABLE,)
        # a port one of these claims gets no "fdb-uplink" row
        self.over_uplink = self.observed + DECLARED + self.cable
        # a port one of these claims has no inferred unmanaged switch on it
        self.over_inferred_switch = self.over_uplink + ("fdb-uplink",)
        # most trusted first, for a port with more than one cable on record
        # (spare_ports). DECLARED ranks above a hint here: this picks what to
        # show, and drops nothing
        self.by_trust = (self.stated_or_remembered + self.hint + INFERRED
                         + ("fdb", "inference"))

        # what the pages call each reporter. A controller and a hypervisor go
        # by their kind, which is what the map's legend names; any other
        # source goes by its title. A built-in source of another kind writes
        # no link of its own, so it needs no label.
        self.labels = {
            **dict.fromkeys(self.controller, "controller"),
            **dict.fromkeys(self.hint, "hypervisor"), **_LABELS}
        for s in kinds.sources.values():
            if not s.built_in:
                self.labels.setdefault(s.link_source, s.title)

    def label(self, source: str) -> str:
        """A reporter as the map, the device page, and the snapshot name it."""
        return self.labels.get(source, source)

    def for_map(self, conn: sqlite3.Connection | None = None) -> dict:
        """What _topomap.html needs to color, label, and explain an edge by its
        reporter: the template's MAP_* variables. With `conn`, a plugin that
        hasn't polled since patchbay stored kinds still gets its name, and the
        legend leaves out a cable source without links: a source's row outlives
        a plugin that was removed."""
        found = [] if conn is None else [r[0] for r in conn.execute(
            "SELECT DISTINCT source FROM links ORDER BY source")]
        labels = {**self.labels, **{s: s for s in found if s not in self.labels}}
        return {
            "MAP_LABELS": {map_class(s): t for s, t in labels.items()},
            # the edge colors of the evidence view
            "MAP_COLORS": [(map_class(s), color) for sources, color in (
                (self.hint, "--r-hyp"), (self.controller, "--r-ap"),
                (self.cable, "--r-router")) for s in sources],
            "MAP_CABLE_TITLES": [self.label(s) for s in self.cable
                                 if conn is None or s in found]}


def read(conn: sqlite3.Connection) -> LinkSources:
    """The link sources that this database knows."""
    return LinkSources(source_kinds.read(conn))


def map_class(source: str) -> str:
    """The CSS class of a map edge from this source. A plugin's name can hold
    anything, and must not turn into another reporter's class or into one that
    the map uses for something else, such as `slow`."""
    if source in RESERVED or any(source in (s.name, s.link_source)
                                 for s in source_kinds.built_in().values()):
        return source.replace("-", "")
    return "src-" + re.sub(r"[^a-z0-9-]", lambda m: f"_{ord(m[0]):x}_", source)


def marks(sources: tuple[str, ...]) -> str:
    """The SQL placeholders for `source IN (...)`; pass `sources` as parameters."""
    return ",".join("?" * len(sources))
