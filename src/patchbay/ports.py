"""Port-name classification, shared by the web UI and the normalizer."""

from __future__ import annotations

import re

_PORT_KINDS: list[tuple[str, re.Pattern[str]]] = [
    ("lag", re.compile(r"^(lag[ _]?\d|po\d|port-channel|trk\d|lg\d)", re.I)),
    ("vlan", re.compile(r"^(vlan|ve[ _]?\d|vl\d|.*\.\d+$)", re.I)),
    # hypervisor kernel/guest ports: they carry addresses and their MACs are
    # learned by switches, but they ride a vSwitch — no cable ends on one, so
    # they can't be a link's far end (see normalize._place_endpoints_and_infer)
    ("kernel", re.compile(r"^(vmk\d|vswif\d|Network adapter )", re.I)),
    ("virtual", re.compile(r"^(lo\d?|loopback|cpu|enc\d|pflog|pfsync|gif\d|gre\d|wg\d|ovpn|tun|tap)", re.I)),
]


def port_kind(name: str) -> str:
    for kind, pat in _PORT_KINDS:
        if pat.match(name or ""):
            return kind
    return "physical"


def natural(text: str) -> list:
    """A sort key that puts 1/0/9 before 1/0/10."""
    # a number by its length and digits: int() refuses a very long one
    return [(len(t.lstrip("0")), t.lstrip("0")) if i % 2 else t.lower()
            for i, t in enumerate(re.split(r"(\d+)", text))]
