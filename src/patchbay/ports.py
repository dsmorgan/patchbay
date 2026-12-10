"""Port-name classification, shared by the web UI and the normalizer."""

from __future__ import annotations

import re
from typing import Any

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


_M, _G = 1_000_000, 1_000_000_000

# The rates an interface name can rate a port at (#298). A figure a name
# yields outside this set is a coincidence of digits, not a rating.
LINK_TIERS = frozenset({10 * _M, 100 * _M, _G, 2_500 * _M, 5 * _G, 10 * _G,
                        25 * _G, 40 * _G, 50 * _G, 100 * _G, 200 * _G,
                        400 * _G, 800 * _G})

_SPELLED = {"fourhundred": 400 * _G, "twohundred": 200 * _G,
            "hundred": 100 * _G, "fifty": 50 * _G, "forty": 40 * _G,
            "twentyfive": 25 * _G, "ten": 10 * _G, "x": 10 * _G,
            "five": 5 * _G, "two": 2_500 * _M}
# "Gig", "Gigabit", "GigE", "GigabitEthernet", but not "gigantic"
_GIG = r"gig(?:abit)?(?:e|ethernet)?(?![a-z])"
# rules in precedence order; the first that matches a name rates it
_RATED: list[tuple[re.Pattern[str], Any]] = [
    # Cisco/Comware/Huawei words: TenGigabitEthernet1/0/1, TwentyFiveGigE1/0/1,
    # Ten-GigabitEthernet1/0/49, XGigabitEthernet0/0/1 (Huawei's 10G).
    # Cisco's TwoGigabitEthernet is a 2.5G multigigabit port.
    (re.compile(r"(?<![a-z])(fourhundred|twohundred|hundred|fifty|forty|"
                r"twentyfive|ten|five|two|x)-?" + _GIG, re.I),
     lambda m: _SPELLED[m.group(1).lower()]),
    # 10GigabitEthernet1/2/2 (FastIron), "82599 10 Gigabit Network Connection"
    (re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s?-?" + _GIG, re.I),
     lambda m: float(m.group(1)) * _G),
    (re.compile(r"(?<![a-z])fast-?ethernet", re.I), lambda m: 100 * _M),
    # the bare word, after the numbered forms: GigabitEthernet1/1/1,
    # "Unit: 1 Slot: 0 Port: 1 Gigabit - Level", "I210 Gigabit Network"
    (re.compile(r"(?<![\w.])" + _GIG, re.I), lambda m: _G),
    # tokens: "Port: 15 10G - Level" (M4300), 25GE1/0/1 (Huawei), 2.5GbE,
    # 10GBASE-T
    (re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s?g(?:bps|be|b|e)?(?:base[\w-]*)?"
                r"(?![a-z])", re.I),
     lambda m: float(m.group(1)) * _G),
    (re.compile(r"(?<![\w.])(\d+)\s?m(?:bps|b)?(?:base[\w-]*)?(?![a-z])", re.I),
     lambda m: int(m.group(1)) * _M),
    # 1000BASE-T, 100BASE-TX: the figure is Mbit/s
    (re.compile(r"(?<![\w.])(\d+)base-?[a-z]", re.I),
     lambda m: int(m.group(1)) * _M),
    # abbreviations, only where a name starts with one: Cisco's Te1/0/1 and
    # Juniper's xe-0/0/0. Juniper's et- (25G to 400G) and Cisco's Tw
    # (2.5G) vs Twe (25G) say too little or too easily mislead: left out.
    (re.compile(r"^(fa|gi|te|fo|hu)\d", re.I),
     lambda m: {"fa": 100 * _M, "gi": _G, "te": 10 * _G, "fo": 40 * _G,
                "hu": 100 * _G}[m.group(1).lower()]),
    (re.compile(r"^(fe|ge|xe)-\d", re.I),
     lambda m: {"fe": 100 * _M, "ge": _G, "xe": 10 * _G}[m.group(1).lower()]),
]

# a position, not a rate: Netgear's "Unit: 1 Slot: 0 Port: 10 Gigabit -
# Level" is port 10 at 1G, never 10 Gigabit
_POSITION = re.compile(r"\b(?:unit|slot|port):\s*\d+", re.I)


def rated_speed(*names: str | None) -> int | None:
    """The speed, in bit/s, that an interface name rates its port at:
    10G for TenGigabitEthernet1/0/1 or "Unit: 1 Slot: 0 Port: 15 10G -
    Level", or None when the name states none ("Management", "1/0/15",
    "ethernet1/1/10"). Takes the names in order of trust (ifDescr, then
    ifName) and answers from the first that states one. A rating is the
    port's class, not the module or cable in it (#298)."""
    for name in names:
        name = _POSITION.sub(" ", name or "")
        # the first rule that matches decides: "7 Gigabit" is no rating,
        # not a bare "Gigabit"
        v = next((round(bps(m)) for pat, bps in _RATED
                  if (m := pat.search(name))), None)
        if v in LINK_TIERS:
            return v
    return None


def best_speed(port: Any) -> int | None:
    """The fastest a port is known to run, in bit/s: the most of its
    negotiated speed, the speed it last ran at while up, and the speed
    its name rates it at. None when nothing is known. For choosing a
    spare port (#295): a down port's own speed is 0 or unknown."""
    def col(key: str) -> Any:
        try:
            return port[key]
        except (KeyError, IndexError):  # a row from an older database
            return None
    known = [v for v in (col("speed_bps"), col("last_speed_bps"),
                         col("rated_speed_bps")) if v]
    return max(known) if known else None
