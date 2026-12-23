"""What kind of source each collector is, and what to call it (ADR-0008, #641).

A core rule that depends on who reported something goes by the source's kind,
never by its name, so a plugin gets the same treatment as a built-in source of
its kind. A collector declares its kind. Each poll that lands stores it
(`record`), so a page, a snapshot, or a copy of the database reads the same
without the plugin installed. A built-in source's kind always comes from the
code, so a database from before the table existed needs no migration.

`tests/test_plugin_contract.py` fails when core code compares a source with a
built-in name, apart from the cases that it lists with their reasons.
"""
from __future__ import annotations

import functools
import sqlite3
from dataclasses import dataclass
from typing import Any, Mapping

MONITORING = "monitoring"       # polls the devices themselves, or reads their configs
CONTROLLER = "controller"       # manages its own access points and switches
FIREWALL = "firewall"           # a firewall or router, about itself
HYPERVISOR = "hypervisor"       # hosts, their VMs, and the port groups between them
IPAM = "ipam"                   # the documented addresses
DHCP_DNS = "dhcp-dns"           # a DHCP or DNS server
CABLE = "cable"                 # gear that works as a cable: powerline, MoCA, a bridge
OTHER = "other"                 # anything else, and a collector that doesn't say

# Every kind, strongest first for a merge: when two sources describe one
# device, the first one's fields win and the others fill its gaps. OTHER
# ranks last, with what has no kind at all, such as an inferred switch.
KINDS = (MONITORING, CONTROLLER, FIREWALL, HYPERVISOR, IPAM, DHCP_DNS, CABLE, OTHER)

# `port_vlans.source` for a VLAN that the normalizer works out from a plugin's
# port group (vnic_vlans). Not the plugin's own name: the normalizer replaces
# these rows on every pass, and must never delete one that the plugin wrote.
PORT_GROUP = "port-group"

TITLE_MAX = 40


@dataclass(frozen=True)
class Source:
    """One source. `link_source` is the `links.source` value of its cables:
    its name, except for vSphere, whose rows have always said vsphere-hint."""
    name: str
    kind: str
    title: str
    link_source: str
    built_in: bool = False


def kind_of(collector: Any) -> str:
    """The kind that a collector declares, or OTHER."""
    if known := _declared(collector):
        return known.kind
    kind = getattr(collector, "kind", None)
    return kind if isinstance(kind, str) and kind in KINDS else OTHER


def title_of(collector: Any) -> str | None:
    """The title that a collector declares, or None if it has none that a page
    can show."""
    known = _declared(collector)
    return known.title if known else clean_title(getattr(collector, "title", None))


def _declared(collector: Any) -> Any:
    """What a loaded plugin declared: never read again from the plugin."""
    from .collectors import declaration

    return declaration(collector)


def clean_title(title: Any) -> str | None:
    if not isinstance(title, str) or not title.strip() or not title.isprintable():
        return None
    return title.strip()[:TITLE_MAX]


@functools.lru_cache(maxsize=1)
def built_in() -> Mapping[str, Source]:
    """The built-in sources, as their collectors declare them."""
    from .collectors import built_in_collectors

    return {name: Source(name, kind_of(c), title_of(c) or name,
                         getattr(c, "link_source", name), built_in=True)
            for name, c in sorted(built_in_collectors().items())}


def port_group_source(source: str) -> str:
    """The `port_vlans.source` of a VLAN worked out from `source`'s port group."""
    known = built_in().get(source)
    return source if known and known.kind == HYPERVISOR else PORT_GROUP


def port_group_sources() -> tuple[str, ...]:
    """Every value that port_group_source can return."""
    return (*(s.name for s in built_in().values() if s.kind == HYPERVISOR), PORT_GROUP)


class Kinds:
    """The sources that a database knows: the built-in ones, and each plugin
    whose poll has landed in it."""

    def __init__(self, stored: Mapping[str, Source] | None = None) -> None:
        self.sources = {**(stored or {}), **built_in()}

    def kind(self, source: str | None) -> str:
        known = self.sources.get(source or "")
        return known.kind if known else OTHER

    def title(self, source: str) -> str:
        known = self.sources.get(source)
        return known.title if known else source

    @property
    def titles(self) -> dict[str, str]:
        return {name: s.title for name, s in sorted(self.sources.items())}

    def of(self, kind: str) -> list[Source]:
        """The sources of one kind, built-in ones first, then by name."""
        return sorted((s for s in self.sources.values() if s.kind == kind),
                      key=lambda s: (not s.built_in, s.name))

    def merge_rank(self, source: str | None) -> tuple[int, bool, str]:
        """Where a source's record stands when records of one device merge,
        the strongest first. Two sources of one kind need an order that holds
        from poll to poll, or the merged record would flip between them: a
        built-in source first, then by name. OTHER keeps no order of its own,
        so the caller's tie-break, the freshest record, decides there."""
        kind = self.kind(source)
        if kind == OTHER:
            return len(KINDS), False, ""
        return KINDS.index(kind), not self.sources[source].built_in, source


def read(conn: sqlite3.Connection) -> Kinds:
    """The sources that this database knows. A reader that doesn't migrate
    (the MCP server) may open a file without the table."""
    try:
        rows = conn.execute("SELECT source, kind, title FROM source_kinds").fetchall()
    except sqlite3.OperationalError as e:
        if "no such table" not in str(e):
            raise
        rows = []
    return Kinds({r[0]: Source(r[0], r[1] if r[1] in KINDS else OTHER, r[2] or r[0], r[0])
                  for r in rows})


def record(conn: sqlite3.Connection, name: str, collector: Any) -> None:
    """Store what a collector declares, in its collection's own transaction
    and before the normalize pass that reads it. Never commits. The row stays
    when the plugin goes: what it reported can outlive it."""
    known = built_in().get(name)
    kind, title = (known.kind, known.title) if known else (
        kind_of(collector), title_of(collector))
    conn.execute(
        "INSERT INTO source_kinds (source, kind, title) VALUES (?, ?, ?) "
        "ON CONFLICT (source) DO UPDATE SET kind = excluded.kind, title = excluded.title",
        (name, kind, title))
