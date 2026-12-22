"""Who reports a cable: every `links.source` value, in tiers.

A collector that reports links adds its source to one tier here (see
docs/collectors.md), and every list built from that tier picks it up.

Precedence when two rows claim one port, strongest first: DEVICE, then
CONTROLLER, then HINT, then "fdb-uplink". DECLARED is the operator's word
and follows its own rules (normalize._check_declarations). "fdb-inference"
loses to any other cable.

The sets below differ on purpose; don't merge two because they look alike.
"""
from __future__ import annotations

# --- the tiers ---

# a device's own discovery protocol: the strongest report of a cable
DEVICE = ("lldp",)
# a controller relaying what its devices discovered. It labels ports its own
# way, so normalize also matches these to DEVICE rows by device pair (#56)
CONTROLLER = ("unifi",)
# a hypervisor's passing report of the switch port behind a NIC
HINT = ("vsphere-hint",)
# the operator's cable from Settings
DECLARED = ("declared",)
# a powerline adapter's PLC link, from an out-of-tree collector
POWERLINE = ("powerline",)
# patchbay's own guesses from MAC tables. normalize rebuilds them from the
# same MACs, so they never count as a port already taken
INFERRED = ("fdb-uplink", "fdb-inference")

# not a `links` value: a cable that the link-down rule remembers (#79)
KNOWN_CABLE = "known-cable"

# --- the sets built from them ---

# discovery protocols, direct or relayed. These name neighbors, outrank a
# hint, and keep a cable's link-down memory when its declaration is removed
DISCOVERY = DEVICE + CONTROLLER
# seen on the network now, hints included. A declaration is checked against
# these, and one of these wins the draw over it
OBSERVED = DISCOVERY + HINT
# states a cable rather than infers one, so it is remembered for link-down.
# No HINT: a hint comes and goes while the cable stays
STATED = DISCOVERY + DECLARED
# STATED, plus what link-down already remembers (spare_ports)
STATED_OR_REMEMBERED = STATED + (KNOWN_CABLE,)
# a port one of these claims gets no "fdb-uplink" row
OVER_UPLINK = OBSERVED + DECLARED
# a port one of these claims has no inferred unmanaged switch on it
OVER_INFERRED_SWITCH = OVER_UPLINK + ("fdb-uplink",) + POWERLINE
# most trusted first, for a port with more than one cable on record
# (spare_ports). DECLARED ranks above HINT here: this picks what to show,
# and drops nothing
BY_TRUST = (STATED_OR_REMEMBERED + HINT + INFERRED + ("fdb", "inference"))

# --- the map's edges, which include some that are no `links` row ---

# edges that are not cables, so no cable or VLAN setting applies to them
NOT_CABLE = ("virtualized", "oob", "tunnel")
# the map also paints the internet line as no cable. Shortcuts don't count it
# here: an internet line has settings of its own
MAP_NOT_CABLE = NOT_CABLE + ("wan",)
# drawn dashed: the guesses, and a wired host found in a MAC table
MAP_INFERRED = INFERRED + ("fdb-host",)
# what the map's detail panel, the device page, and the snapshot call each reporter
MAP_LABELS = {
    **dict.fromkeys(DEVICE, "LLDP/CDP"), **dict.fromkeys(CONTROLLER, "controller"),
    **dict.fromkeys(HINT, "hypervisor"), **dict.fromkeys(DECLARED, "declared"),
    **dict.fromkeys(MAP_INFERRED, "MAC table"), "virtualized": "VM on host",
    **dict.fromkeys(POWERLINE, "powerline"),
    "wan": "WAN", "tunnel": "tunnel", "oob": "out-of-band"}


def label(source: str) -> str:
    """A reporter as the map, the device page, and the snapshot name it."""
    return MAP_LABELS.get(source, source)


def map_class(source: str) -> str:
    """The CSS class of a map edge from this source."""
    return source.replace("-", "")


def marks(sources: tuple[str, ...]) -> str:
    """The SQL placeholders for `source IN (...)`; pass `sources` as parameters."""
    return ",".join("?" * len(sources))
