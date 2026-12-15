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


# an out-of-band management port by its name: Arista's Management1, Nexus's
# mgmt0, a plain OOB, with an optional number or slot like 0/0
_MGMT = re.compile(r"^(?:management|mgmt|oob|out-of-band)[ _-]?\d*(?:[/.]\d+)*$", re.I)


def is_management(name: str) -> bool:
    """Whether a port is a device's out-of-band management port, by its name.
    Such a port isn't a data port: a cable moved to it carries no VLANs. A
    description says nothing here: it often names what a data port cables to."""
    return bool(_MGMT.match((name or "").strip()))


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
            "hundred": 100 * _G, "twentyfive": 25 * _G, "fifty": 50 * _G,
            "forty": 40 * _G, "ten": 10 * _G, "x": 10 * _G,
            "five": 5 * _G, "two": 2_500 * _M}
# "Gig", "Gigabit", "GigE", "GigabitEthernet", but not "gigantic"
_GIG = r"gig(?:abit)?(?:e|ethernet)?(?![a-z])"
# a figure that starts a word: not glued to a word, a decimal point, or a
# label's hyphen ("ether2-10G-uplink") or slash
_NUM = r"(?<![\w.\-/])(\d+(?:\.\d+)?)"
# rules in precedence order; the first that matches a name decides
_RATED: list[tuple[re.Pattern[str], Any]] = [
    # Cisco/Comware/Huawei words: TenGigabitEthernet1/0/1, TwentyFiveGigE1/0/1,
    # Comware's Ten-GigabitEthernet1/0/49 and Twenty-FiveGigE1/0/1, Huawei's
    # XGigabitEthernet0/0/1 (10G). Cisco's TwoGigabitEthernet is 2.5G. Longest
    # first, and never a word a hyphen joins to the one before: the Five of
    # Twenty-Five is no rating of its own. Nor a count's x: "4xGigabit".
    (re.compile(r"(?<![a-z\d])(?<![a-z]-)(four-?hundred|two-?hundred|hundred|"
                r"twenty-?five|fifty|forty|ten|five|two|x)-?" + _GIG, re.I),
     lambda m: _SPELLED[m.group(1).lower().replace("-", "")]),
    # 10GigabitEthernet1/2/2 (FastIron), "82599 10 Gigabit Network Connection"
    (re.compile(_NUM + r"\s?-?" + _GIG, re.I), lambda m: float(m.group(1)) * _G),
    (re.compile(r"(?<![a-z])fast-?ethernet", re.I), lambda m: 100 * _M),
    # the bare word, after the numbered forms: GigabitEthernet1/1/1,
    # "Slot: 0 Port: 1 Gigabit - Level", "I210 Gigabit Network", Comware's
    # M-GigabitEthernet0/0/0; not Cisco's virtual AppGigabitEthernet
    (_BARE_GIG := re.compile(r"(?:^m-|(?<![\w.\-]))" + _GIG, re.I), lambda m: _G),
    # media terms, which hand-written labels rarely use: 2.5GbE, 1/10GbE,
    # 10GBase-T
    (re.compile(_NUM + r"\s?g(?:be|base-?[a-z]\w*)(?![a-z\d])", re.I),
     lambda m: float(m.group(1)) * _G),
    # 1000BASE-T, 10/100/1000BASE-T, 100BaseTX: the figure is Mbit/s
    (re.compile(r"(?<![\w.\-])(\d+)base-?[a-z]", re.I),
     lambda m: int(m.group(1)) * _M),
    # bare figures ("10G", "100M") only where a label can't have put them:
    # the whole name, the start of a port path (Huawei's 25GE1/0/1), or
    # FASTPATH's "... 10G - Level". Elsewhere they're a label's ("10G
    # uplink", "ether2-10G-uplink", "5G NR modem") or a model's
    # ("X460G2-24x-10G4").
    (re.compile(r"^\s*(\d+(?:\.\d+)?)\s?(?:(?:ge|g)(?=[\d/])|(?:gbps|gb|ge|g)\s*$)",
                re.I), lambda m: float(m.group(1)) * _G),
    (re.compile(r"^\s*(\d+)\s?(?:mbps|mb|m)\s*$", re.I),
     lambda m: int(m.group(1)) * _M),
    (re.compile(_NUM + r"\s?([gm])\s*-\s*level\b", re.I),
     lambda m: float(m.group(1)) * (_G if m.group(2) in "gG" else _M)),
    # abbreviations, only where a name starts with one: Cisco's Te1/0/1 and
    # Juniper's xe-0/0/0. Juniper's et- (25G to 400G) and Cisco's Tw
    # (2.5G) vs Twe (25G) say too little or too easily mislead: left out.
    (re.compile(r"^(fa|gi|te|fo|hu)\d", re.I),
     lambda m: {"fa": 100 * _M, "gi": _G, "te": 10 * _G, "fo": 40 * _G,
                "hu": 100 * _G}[m.group(1).lower()]),
    (re.compile(r"^(fe|ge|xe)-\d", re.I),
     lambda m: {"fe": 100 * _M, "ge": _G, "xe": 10 * _G}[m.group(1).lower()]),
]

# a position, not a rate: FASTPATH's "Unit: 1 Slot: 0 Port: 10 Gigabit -
# Level" is port 10 at 1G, never 10 Gigabit
_POSITION = re.compile(r"\b(?:unit|slot|port):\s*\d+(?:/\d+)*", re.I)
# ...and without the colon, unless a count comes first: "Dual Port 10
# Gigabit", "2-Port 10 Gigabit" and "2 port 10 Gigabit" are NICs with two
# 10G ports
_POSITION_BARE = re.compile(
    r"(?<!dual[ -])(?<!quad[ -])(?<!single[ -])(?<!\d[ -])(?<!\d)"
    r"\b(?:unit|slot|port)\s*\d+(?:/\d+)*", re.I)
# names that state no rating whatever words they hold: a model and a port
# number (Extreme EXOS's "X460G2-24x-10G4 Port 2", D-Link's "DGS-1210-28
# Port 10"), and Cisco ASA's "Adaptive Security Appliance '<nameif>'
# interface", whose nameif is a label someone chose
_STATES_NONE = re.compile(r"\bport\s*:?\s*\d+(?:/\d+)*\s*$|^adaptive security "
                          r"appliance '", re.I)


def link_rate(bps: Any) -> int | None:
    """`bps` if it can be a link's rate, else None: a whole number of
    Mbit/s, up to 800G. Turns away 0, junk such as 4294967295 (the 32-bit
    ceiling), and anything that isn't a number."""
    if isinstance(bps, float) and bps.is_integer():
        bps = int(bps)  # a JSON source's 1e9
    if not isinstance(bps, int) or isinstance(bps, bool):
        return None
    return bps if 0 < bps <= 800 * _G and bps % _M == 0 else None


def rated_speed(*names: str | None) -> int | None:
    """The speed, in bit/s, that an interface name rates its port at:
    10G for TenGigabitEthernet1/0/1 or "Unit: 1 Slot: 0 Port: 15 10G -
    Level", or None when the name states none ("Management", "1/0/15",
    "ethernet1/1/10"). Takes the names in order of trust (ifDescr, then
    ifName) and answers from the first that states one. A rating is the
    port's class, not the module or cable in it (#298). A wrong rating is
    worse than none, so anything doubtful states none."""
    for name in names:
        if not name or _STATES_NONE.search(name):
            continue
        name, bare = _POSITION.sub(" ", name), 0
        # again, until nothing goes: "Slot 1 Port 10" leaves "Port 10"
        # behind "1 ", which reads as a count until "Slot 1" is gone
        while n := _POSITION_BARE.subn(" ", name)[1]:
            name, bare = _POSITION_BARE.sub(" ", name), bare + n
        # the first rule that matches decides: "7 Gigabit" is no rating,
        # not a bare "Gigabit"
        pat, v = next(((pat, round(bps(m))) for pat, bps in _RATED
                       if (m := pat.search(name))), (None, None))
        # "Port 10 Gigabit Ethernet": port 10 at 1G, or a 10G port someone
        # numbered? Doubt states none
        if bare and pat is _BARE_GIG:
            continue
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
