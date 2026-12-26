"""Collector units that run without a network: pure parsers, guard behavior,
and the phpIPAM fetch-before-delete atomicity — all against synthetic data."""

import ipaddress
import json
import os
import re
import time
from pathlib import Path

import httpx
import pytest

from patchbay import db as pdb
from patchbay.collectors.librenms import WRAPPED_SPEED, _descr, _speed
from patchbay.collectors.oxidized import VLAN_ROLES, parse_ironware, parse_netgear


# --- librenms helpers --------------------------------------------------------

def test_wrapped_ifspeed_unwraps():
    assert _speed(1410065408) == 10_000_000_000          # raw 32-bit wrap
    assert _speed(1410000000) == 10_000_000_000          # Mbps-rounded wrap
    assert _speed(1_000_000_000) == 1_000_000_000        # real value untouched
    assert _speed(None) is None
    assert 20_000_000_000 in WRAPPED_SPEED.values()


def test_vendor_default_descr_scrubbed():
    assert _descr("Unit: 1 Slot: 0 Port: 5 10G - Level") == ""
    assert _descr(None) == ""
    assert _descr("uplink to core [3]") == "uplink to core [3]"


_DOCS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs")


def _docs_privilege_rows() -> dict[str, str]:
    """Privilege → need, from the table in docs/configuration.md."""
    text = open(os.path.join(_DOCS, "configuration.md"), encoding="utf-8").read()
    section = text.split("### OPNsense API user privileges", 1)[1].split("\n### ", 1)[0]
    rows = re.findall(r"^\| ([^|]+?) \| (Required|Optional|Recommended) \|", section, re.M)
    return dict(rows)


def test_opnsense_403_notes_name_the_privilege():
    """A 403 should tell the operator what to tick under System → Access,
    not just that a privilege is missing somewhere."""
    from patchbay.collectors.opnsense import _forbidden_note

    assert "'Status: OpenVPN'" in _forbidden_note("openvpn/service/searchSessions")
    assert "'VPN: WireGuard: Status'" in _forbidden_note("wireguard/service/show")
    assert "'Diagnostics: ARP Table'" in _forbidden_note("diagnostics/interface/get_arp")
    # #188: the endpoints' own privileges, not write-capable or
    # unrestricted pages that don't unlock them
    assert "'Diagnostics: Configuration History'" in _forbidden_note("core/backup/download/this")
    assert "'Status: Interfaces'" in _forbidden_note("interfaces/overview/export")
    # unknown endpoints keep the generic hint
    assert "matching page privilege" in _forbidden_note("some/new/endpoint")


def test_opnsense_privilege_docs_table_matches_the_hints():
    """docs/configuration.md lists exactly the privileges the 403 hints
    name, with the same need, so the two can't drift (#188)."""
    from patchbay.collectors.opnsense import PRIVILEGES, _forbidden_note, privilege_table

    docs = _docs_privilege_rows()
    assert docs == {p.name: p.need for p in PRIVILEGES}
    text = open(os.path.join(_DOCS, "configuration.md"), encoding="utf-8").read()
    assert privilege_table() in text, "regenerate the table with privilege_table()"
    for p in PRIVILEGES:
        for path in p.paths:
            assert f"'{p.name}'" in _forbidden_note(path + "x")


def test_opnsense_privileges_never_name_an_admin_equivalent_grant():
    """Upstream marks these unrestricted, or they can change the firewall
    without unlocking anything patchbay reads (#188)."""
    from patchbay.collectors.opnsense import PRIVILEGES

    names = {p.name for p in PRIVILEGES}
    assert not names & {"System: Firmware", "All pages",
                        "System: Configuration: Backups",
                        "Diagnostics: Backup / Restore",
                        "Interfaces: Assign network ports"}


def test_ifname_echo_descr_scrubbed():
    """FastIron echoes the long-form port name as ifAlias when no comment is
    set — same port, different spelling, zero information."""
    assert _descr("GigabitEthernet1/1/10", "ethernet1/1/10") == ""
    assert _descr("10GigabitEthernet1/2/1", "ethernet1/2/1") == ""
    # a real comment survives, and so does a name that isn't this port's
    assert _descr("[1] bedroom4", "ethernet1/1/1") == "[1] bedroom4"
    assert _descr("GigabitEthernet1/1/9", "ethernet1/1/10") == "GigabitEthernet1/1/9"


# --- oxidized config parsers -------------------------------------------------

IRONWARE = """\
vlan 24 name mgmt
 tagged ethe 1/1/1 to 1/1/2
 untagged ethe 1/1/5
vlan 73
 tagged ethe 1/1/1
mirror-port ethernet 1/1/9
interface ethernet 1/1/5
 monitor ethe 1/1/9 both
"""


def test_parse_ironware():
    names, rows, roles = parse_ironware(IRONWARE)
    assert names == {24: "mgmt", 73: ""}
    assert ("ethernet1/1/1", 24, True) in rows
    assert ("ethernet1/1/2", 24, True) in rows
    assert ("ethernet1/1/5", 24, False) in rows
    assert ("ethernet1/1/1", 73, True) in rows
    assert ("ethernet1/1/9", "monitor-dst", "mirror destination") in roles
    assert [r for r in roles if r[1] == "monitor-src"] == [
        ("ethernet1/1/5", "monitor-src", "mirrored to ethernet1/1/9 (both)")]


def test_parse_ironware_dual_mode_lag_and_stack_ports():
    """#295: dual-mode's VLAN is the port's native one; LAG members and
    stack ports are marked."""
    names, rows, roles = parse_ironware("""\
stack unit 1
  module 1 icx7250-48p-poe-port-management-module
  module 2 icx7250-sfp-plus-8port-80g-module
  stack-trunk 1/2/1 to 1/2/2
  stack-port 1/2/1
  stack enable
!
vlan 1 name DEFAULT-VLAN by port
!
vlan 24 name srv by port
 tagged ethe 1/1/1 ethe 1/1/3 to 1/1/4
!
vlan 30 name iot by port
 tagged ethe 1/1/1 ethe 1/1/7 to 1/1/8
!
lag "hv1" dynamic id 1
 ports ethe 1/1/3 to 1/1/4
 primary-port 1/1/3
 deploy
!
trunk ethe 1/1/7 to 1/1/8
!
interface ethernet 1/1/1
 dual-mode 24
!
interface ethernet 1/1/2
 dual-mode 40
!
""")
    assert sorted(r for r in rows if r[0] in ("ethernet1/1/1", "ethernet1/1/2")) == [
        ("ethernet1/1/1", 24, False), ("ethernet1/1/1", 30, True),
        ("ethernet1/1/2", 40, False)]
    assert sorted(roles) == [
        ("ethernet1/1/3", "lag-member", "member of lag hv1"),
        ("ethernet1/1/4", "lag-member", "member of lag hv1"),
        ("ethernet1/1/7", "lag-member", "member of a trunk group"),
        ("ethernet1/1/8", "lag-member", "member of a trunk group"),
        ("ethernet1/2/1", "stacking", "a stack port"),
        ("ethernet1/2/2", "stacking", "a stack port")]


_ICX_STACK = """\
stack unit 1
  module 1 icx7150-24p-poe-port-management-module
  module 3 icx7150-4-sfp-plus-port-40g-module
  stack-port 1/3/1
  stack-port 1/3/3
{extra}!
vlan 1 name DEFAULT-VLAN by port
!
vlan 20 name servers by port
 tagged ethe 1/3/1
!
"""


@pytest.mark.parametrize("extra, stacking", [
    # a standalone switch lists its default stack ports: they're data ports
    ("", set()),
    # with stacking on they're stack ports, but not one that a VLAN names
    ("  stack enable\n", {"ethernet1/3/3"}),
    ("!\nstack unit 2\n  stack-port 2/3/1\n", {"ethernet1/3/3", "ethernet2/3/1"}),
], ids=["standalone", "stack-enable", "two-units"])
def test_parse_ironware_stack_ports_only_when_stacking_is_on(extra, stacking):
    """#295: an ICX lists `stack-port` lines before it's in a stack."""
    names, rows, roles = parse_ironware(_ICX_STACK.format(extra=extra))
    assert {r[0] for r in roles if r[1] == "stacking"} == stacking
    assert ("ethernet1/3/1", 20, True) in rows


def test_parse_ironware_vlans_that_name_a_lag_by_id():
    """#295: FastIron 8.0.61 and later name a LAG in a VLAN by its id; its
    members carry the VLAN. A member no VLAN names isn't left to the
    default-VLAN fill."""
    names, rows, roles = parse_ironware("""\
vlan 1 name DEFAULT-VLAN by port
!
vlan 20 name s by port
 tagged ethe 1/1/9 lag 1 to 2
!
vlan 30 name t by port
 untagged lag 1
!
lag up1 dynamic id 1
 ports ethe 1/2/1 to 1/2/2
 primary-port 1/2/1
 deploy
!
lag "up2" static id 2
 ports ethe 1/2/3
 deploy
!
lag up3 dynamic id 3
 ports ethe 1/2/4
 deploy
!
""")
    assert sorted(rows) == [
        ("ethernet1/1/9", 20, True), ("ethernet1/2/1", 20, True), ("ethernet1/2/1", 30, False),
        ("ethernet1/2/2", 20, True), ("ethernet1/2/2", 30, False), ("ethernet1/2/3", 20, True)]
    assert ("ethernet1/2/1", "lag-member", "member of lag up1") in roles
    assert ("ethernet1/2/3", "lag-member", "member of lag up2") in roles
    assert [r for r in roles if r[1] == "vlans-hidden"] == [
        ("ethernet1/2/4", "vlans-hidden", "a member of a LAG that no VLAN line names")]


@pytest.mark.parametrize("primary, named, carried", [
    # the VLAN lines name the primary port alone: its mates carry the same
    (" primary-port 1/1/6\n", "1/1/6", [(20, True), (30, False)]),
    # no primary-port line: the first member listed is the primary
    ("", "1/1/5", [(20, True), (30, False)]),
    # the primary isn't named, another member is
    (" primary-port 1/1/5\n", "1/1/7", [(20, True), (30, False)]),
])
def test_parse_ironware_lag_members_share_their_lags_vlans(primary, named, carried):
    """#295: an older FastIron lists a LAG's VLANs on its primary port, or
    on some members only; every member carries them."""
    names, rows, roles = parse_ironware(f"""\
vlan 1 name DEFAULT-VLAN by port
!
vlan 20 name s by port
 tagged ethe {named}
!
vlan 30 name t by port
 untagged ethe {named}
!
lag "hv2" dynamic id 4
 ports ethe 1/1/5 to 1/1/7
{primary} deploy
!
trunk ethe 1/1/11 to 1/1/12
!
""")
    for p in ("ethernet1/1/5", "ethernet1/1/6", "ethernet1/1/7"):
        assert sorted((v, t) for i, v, t in rows if i == p) == carried, p
    # a trunk group that no VLAN names: its members' VLANs aren't known
    assert sorted(r[0] for r in roles if r[1] == "vlans-hidden") == [
        "ethernet1/1/11", "ethernet1/1/12"]


@pytest.mark.parametrize("head, block, role", [
    ("", "addport lag 1", ("lag-member", "member of lag 1")),
    ("set gvrp adminmode\nset gvrp interfacemode", "", ("vlans-hidden", "GVRP")),
    ("set gvrp adminmode", "set gvrp interfacemode", ("vlans-hidden", "GVRP")),
    ("mvrp", "mvrp", ("vlans-hidden", "MVRP")),
    # GVRP and MVRP do nothing while they're off for the switch
    ("set gvrp interfacemode", "", None),
    ("", "set gvrp interfacemode", None),
    ("", "mvrp", None),
    ("switchport mode auto", "", ("vlans-hidden", "Auto-Trunk")),
    # Auto-Trunk leaves a port with its own VLAN settings alone
    ("switchport mode auto", "vlan pvid 24\nvlan participation include 24", None),
    ("stack\nstack-port 1/0/5 stack\nexit", "", ("stacking", "a stack port")),
])
def test_parse_netgear_marks_ports_whose_vlans_say_too_little(head, block, role):
    """#295: a LAG member has the LAG's VLANs, and a port can learn VLANs
    the config doesn't show; neither is a spare."""
    _, _, roles = parse_netgear(f"{head}\nvlan database\nvlan 24\nexit\n"
                                f"interface lag 1\nswitchport mode trunk\nexit\n"
                                f"interface 1/0/5\n{block}\nexit\n")
    assert [r for r in roles if r[1] not in VLAN_ROLES] == ([("1/0/5", *role)] if role else [])


NETGEAR = """\
vlan database
vlan 13,24
vlan name 13 "VM13"
exit
interface 1/0/3
switchport mode access
switchport access vlan 24
exit
interface 1/0/11
switchport mode trunk
exit
"""


def test_parse_netgear_bare_trunk_means_all_vlans():
    names, rows, _ = parse_netgear(NETGEAR)
    assert names[13] == "VM13" and 1 in names  # default VLAN implied
    assert ("1/0/3", 24, False) in rows
    # bare trunk: every existing VLAN tagged, native 1 untagged
    trunk = {(v, t) for i, v, t in rows if i == "1/0/11"}
    assert (13, True) in trunk and (24, True) in trunk and (1, False) in trunk


def _netgear_port(*lines):
    """The (vid, tagged) rows of one port, on a switch with VLANs 13, 24, 99."""
    _, rows, _ = parse_netgear("\n".join(
        ["vlan database", "vlan 13,24,99", "exit", "interface 1/0/5", *lines, "exit"]))
    assert {i for i, _, _ in rows} <= {"1/0/5"}
    return sorted((v, t) for _, v, t in rows)


@pytest.mark.parametrize("lines, want", [
    # an access port keeps the trunk and general settings from before
    (["switchport mode access", "switchport access vlan 99",
      "switchport trunk native vlan 24"], [(99, False)]),
    (["switchport mode access", "switchport access vlan 99",
      "switchport trunk allowed vlan 13,24"], [(99, False)]),
    (["switchport mode access", "switchport access vlan 99", "vlan pvid 24",
      "vlan participation include 13,24", "vlan tagging 13"], [(99, False)]),
    # access VLAN 1 is the default, so the config doesn't print it
    (["switchport mode access", "switchport trunk native vlan 24"], [(1, False)]),
    # a trunk keeps its access VLAN
    (["switchport mode trunk", "switchport access vlan 99"],
     [(1, False), (13, True), (24, True), (99, True)]),
    (["switchport mode trunk", "switchport access vlan 99",
      "switchport trunk native vlan 24", "switchport trunk allowed vlan 13,24"],
     [(13, True), (24, False)]),
    (["switchport mode trunk", "switchport trunk allowed vlan 13",
      "vlan pvid 24", "vlan participation include 24", "vlan tagging 99"],
     [(13, True)]),
    # general mode, the default, has settings of its own
    (["vlan pvid 24", "vlan participation include 13,24", "vlan tagging 13",
      "switchport access vlan 99", "switchport trunk native vlan 99"],
     [(13, True), (24, False)]),
    # its untagged VLAN is 1 unless a line says otherwise (#278)
    (["switchport access vlan 99"], [(1, False)]),
    (["switchport access vlan 99", "switchport trunk native vlan 99"], [(1, False)]),
    (["description 'spare'"], [(1, False)]),
    # but nothing is assumed for a routed port, or in a mode that isn't read
    (["routing", "ip address 192.0.2.1 255.255.255.0"], []),
    (["switchport mode private-vlan trunk promiscuous"], []),
    # a port's own GVRP or MVRP line does nothing while the switch has it off
    (["mvrp"], [(1, False)]), (["set gvrp interfacemode"], [(1, False)]),
    # private VLANs: untagged in the primary and the secondary ones
    (["switchport mode private-vlan host", "switchport private-vlan host-association 13 24",
      "vlan pvid 99"], [(13, False), (24, False)]),
    (["switchport mode private-vlan promiscuous", "switchport private-vlan mapping 13 24,99",
      "switchport private-vlan host-association 1 24"],
     [(13, False), (24, False), (99, False)]),
    (["switchport mode private-vlan promiscuous",
      "switchport private-vlan mapping 13 add 24,500"], [(13, False), (24, False)]),
    (["switchport mode private-vlan host", "switchport private-vlan mapping 13 24"], []),
    (["switchport mode access", "switchport access vlan 99",
      "switchport private-vlan host-association 13 24"], [(99, False)]),
])
def test_parse_netgear_reads_only_the_settings_of_the_ports_mode(lines, want):
    # the switch prints the settings of every mode, whichever one is on (#259)
    assert _netgear_port(*lines) == want
    # and the order of the lines doesn't matter
    assert _netgear_port(*reversed(lines)) == want


@pytest.mark.parametrize("lines, want", [
    # a trunk that doesn't allow its native VLAN discards untagged frames
    (["switchport trunk native vlan 24", "switchport trunk allowed vlan 13,99"],
     [(13, True), (99, True)]),
    (["switchport trunk allowed vlan 13"], [(13, True)]),
    (["switchport trunk allowed vlan 1,13"], [(1, False), (13, True)]),
    (["switchport trunk native vlan 24"], [(1, True), (13, True), (24, False), (99, True)]),
    # every form of the allowed list
    (["switchport trunk allowed vlan all"],
     [(1, False), (13, True), (24, True), (99, True)]),
    (["switchport trunk allowed vlan 1-4093"],
     [(1, False), (13, True), (24, True), (99, True)]),
    (["switchport trunk allowed vlan except 13,99"], [(1, False), (24, True)]),
    (["switchport trunk allowed vlan remove 1,13"], [(24, True), (99, True)]),
    (["switchport trunk allowed vlan 1,13", "switchport trunk allowed vlan add 24",
      "switchport trunk allowed vlan remove 13"], [(1, False), (24, True)]),
    (["switchport trunk allowed vlan none", "switchport trunk allowed vlan add 24"],
     [(24, True)]),
    (["switchport trunk allowed vlan 13", "switchport trunk allowed vlan 24"], [(24, True)]),
    # an empty list isn't the default, which is every VLAN
    (["switchport trunk allowed vlan none"], []), (["switchport trunk allowed vlan 0"], []),
    (["switchport trunk allowed vlan"], []),
    (["switchport trunk allowed vlan 500"], []),        # not in the VLAN database
])
def test_parse_netgear_trunk_lists(lines, want):
    """#266"""
    assert _netgear_port("switchport mode trunk", *lines) == want


@pytest.mark.parametrize("allowed", ["except 13", "remove 13", "1-4093", "all"])
def test_parse_netgear_without_a_vlan_database_doesnt_list_every_vlan(allowed):
    _, rows, _ = parse_netgear("interface 1/0/5\nswitchport mode trunk\n"
                               f"switchport trunk allowed vlan {allowed}\nexit\n")
    assert rows == []


@pytest.mark.parametrize("lines, want", [
    (["vlan participation include 13", "vlan tagging 13"], [(1, False), (13, True)]),
    (["vlan participation exclude 1", "vlan participation include 13", "vlan tagging 13"],
     [(13, True)]),
    # `auto` joins a VLAN only when the other end asks, over GVRP
    (["vlan participation auto 1", "vlan participation include 13", "vlan tagging 13"],
     [(13, True)]),
    (["vlan participation exclude 1", "vlan pvid 24", "vlan participation include 24"],
     [(24, False)]),
    (["vlan participation exclude 13", "vlan tagging 13,24"], [(1, False), (24, True)]),
    (["vlan participation exclude 13", "vlan participation include 13"],
     [(1, False), (13, False)]),
    (["vlan participation include 13,24", "vlan participation exclude 13"],
     [(1, False), (24, False)]),
    (["vlan participation exclude 24", "vlan participation include 24", "vlan tagging 24"],
     [(1, False), (24, True)]),
    (["vlan participation exclude 1"], []),
])
def test_parse_netgear_general_mode_exclusions(lines, want):
    """#266"""
    assert _netgear_port(*lines) == want
    assert _netgear_port("switchport mode general", *lines) == want


@pytest.mark.parametrize("text, want", [
    # any `interface` line ends the block before it, and so does `exit`
    ("interface 1/0/5\nvlan pvid 13\ninterface vlan 24\nvlan pvid 24\n", [("1/0/5", 13, False)]),
    ("interface 1/0/5\nvlan pvid 13\nexit\nvlan pvid 24\n", [("1/0/5", 13, False)]),
    # two blocks for one port are one port
    ("interface 1/0/5\nswitchport mode access\nexit\n"
     "interface 1/0/5\nswitchport access vlan 24\nexit\n", [("1/0/5", 24, False)]),
    ("interface 1/0/5\nswitchport mode access\nswitchport mode general\n"
     "vlan pvid 24\nexit\n", [("1/0/5", 24, False)]),
    # a range sets each of its ports, and a later block adds to one (#278)
    ("interface 1/0/5-1/0/7\nswitchport mode access\nswitchport access vlan 24\nexit\n"
     "interface 1/0/6\nswitchport access vlan 13\nexit\n",
     [("1/0/5", 24, False), ("1/0/6", 13, False), ("1/0/7", 24, False)]),
    # where a range ends on another unit, nothing says how many ports it has
    ("interface 1/0/5-2/0/7\nvlan pvid 24\nexit\n", []),
])
def test_parse_netgear_blocks(text, want):
    _, rows, _ = parse_netgear("vlan database\nvlan 13,24,99\nexit\n" + text)
    assert rows == want


@pytest.mark.parametrize("header, addport", [
    ("lag 1", "lag 1"), ("lag 1", "0/3/1"), ("lag 1", "3/1"), ("0/3/1", "0/3/1")])
def test_parse_netgear_a_lag_member_has_the_lags_vlans(header, addport):
    """#266: the member's own settings stay in the config, without effect."""
    _, rows, _ = parse_netgear(f"""\
vlan database
vlan 13,24,99
exit
interface 1/0/5
addport {addport}
switchport mode access
switchport access vlan 99
exit
interface 1/0/6
addport {addport}
exit
interface 1/0/7
addport lag 2
switchport mode access
switchport access vlan 99
exit
interface {header}
switchport mode trunk
switchport trunk allowed vlan 1,13
exit
""")
    assert sorted(r for r in rows if r[0] != header) == [
        ("1/0/5", 1, False), ("1/0/5", 13, True), ("1/0/6", 1, False), ("1/0/6", 13, True),
        ("1/0/7", 1, False)]        # lag 2 has no block, so it has the defaults
    assert not [r for r in rows if r[0].startswith("lag")]


def test_parse_netgear_private_vlan_mapping_edits():
    """#278. In a fixed order: `remove` takes from the lines before it."""
    mode = "switchport mode private-vlan promiscuous"
    edits = ["switchport private-vlan mapping 13 add 24,99",
             "switchport private-vlan mapping 13 remove 99"]
    assert _netgear_port(mode, *edits) == [(13, False), (24, False)]
    _, rows, _ = parse_netgear("\n".join(["interface 1/0/5", mode, *edits, "exit"]))
    assert sorted(rows) == [("1/0/5", 13, False), ("1/0/5", 24, False)]


@pytest.mark.parametrize("head, want", [
    ("", [("1/0/5", 1, False), ("1/0/6", 24, False)]),
    # Auto-Trunk can make the port a trunk for every VLAN
    ("switchport mode auto", [("1/0/6", 24, False)]),
    ('!System Description "M4350-24X4V"', [("1/0/6", 24, False)]),
    ('!System Description "M4350-24X4V"\nno switchport mode auto',
     [("1/0/5", 1, False), ("1/0/6", 24, False)]),
    ('!System Description "M4300-16X"', [("1/0/5", 1, False), ("1/0/6", 24, False)]),
    ('!System Description "M4250-10G2F-PoE+"', [("1/0/6", 24, False)]),
    # GVRP on every port once it's on; MVRP needs a line in the port's block too
    ("set gvrp adminmode\nset gvrp interfacemode", [("1/0/6", 24, False)]),
    ("set gvrp interfacemode", [("1/0/5", 1, False), ("1/0/6", 24, False)]),
    ("mvrp", [("1/0/5", 1, False), ("1/0/6", 24, False)]),
    # a stacking port has no VLANs
    ("stack\nstack-port 1/0/5 stack\nexit", [("1/0/6", 24, False)]),
    ("stack\nstack-port 1/0/5 ethernet\nexit",
     [("1/0/5", 1, False), ("1/0/6", 24, False)]),
])
def test_parse_netgear_assumes_the_default_vlan_only_when_certain(head, want):
    """#278"""
    _, rows, _ = parse_netgear(f"""\
{head}
vlan database
vlan 13,24
exit
interface 1/0/5
description 'spare'
exit
interface 1/0/6
switchport mode access
switchport access vlan 24
exit
""")
    assert rows == want


_ROUTED = [("1/0/5", "routed", "routing is on")]
_NO_VLAN = [("1/0/5", "no-vlan", "a trunk that allows no VLAN")]


@pytest.mark.parametrize("head, lines, roles, rows", [
    ("ip routing", ["routing", "ip address 192.0.2.1 255.255.255.0"], _ROUTED, []),
    # settings left over from before have no effect
    ("ip routing", ["routing", "switchport mode access", "switchport access vlan 24"],
     _ROUTED, []),
    ("ip routing", ["routing", "vlan pvid 24", "vlan participation include 24"], _ROUTED, []),
    ("ip routing", ["description 'spare'"], [], [(1, False)]),
    # not certain while the switch itself doesn't route
    ("", ["routing"], [], []),
    ("no ip routing", ["routing", "vlan pvid 24", "vlan participation include 24"],
     [], [(24, False)]),
    ("", ["switchport mode trunk", "switchport trunk allowed vlan"], _NO_VLAN, []),
    ("", ["switchport mode trunk", "switchport trunk allowed vlan none"], _NO_VLAN, []),
    # VLANs that the switch doesn't have
    ("", ["switchport mode trunk", "switchport trunk allowed vlan 500"], _NO_VLAN, []),
    ("", ["switchport mode trunk", "switchport trunk allowed vlan 24"], [], [(24, True)]),
    ("", ["switchport mode trunk"], [], [(1, False), (13, True), (24, True)]),
    # the trunk setting doesn't count in another mode
    ("", ["switchport trunk allowed vlan"], [], [(1, False)]),
    # Auto-Trunk is for ports in general mode
    ("switchport mode auto", ["switchport mode trunk", "switchport trunk allowed vlan"],
     _NO_VLAN, []),
    # the port can get VLANs that the config doesn't show
    ("mvrp", ["switchport mode trunk", "switchport trunk allowed vlan", "mvrp"], [], []),
    ("set gvrp adminmode\nset gvrp interfacemode", ["switchport mode trunk", "switchport trunk allowed vlan"],
     [], []),
    # unless the protocol is off
    ("", ["switchport mode trunk", "switchport trunk allowed vlan", "mvrp"], _NO_VLAN, []),
    ("stack\nstack-port 1/0/5 stack\nexit",
     ["switchport mode trunk", "switchport trunk allowed vlan"], [], []),
    # nothing is known of these
    ("mvrp", ["mvrp"], [], []),
    ("", ["switchport mode private-vlan host"], [], []),
])
def test_parse_netgear_ports_that_carry_no_vlan(head, lines, roles, rows):
    """#285: without rows, a port's VLANs are unknown, unless a role says that
    it has none."""
    _, got, got_roles = parse_netgear("\n".join(
        ["vlan database", "vlan 13,24", "exit", head, "interface 1/0/5", *lines, "exit"]))
    assert ([r for r in got_roles if r[1] in VLAN_ROLES],
            sorted((v, t) for _, v, t in got)) == (roles, rows)


def test_parse_netgear_an_empty_trunk_without_a_vlan_database():
    trunk = "interface 1/0/5\nswitchport mode trunk\nswitchport trunk allowed vlan {}\nexit\n"
    assert parse_netgear(trunk.format("")) == ({}, [], _NO_VLAN)
    # all but a few, and nothing says which of them exist
    assert parse_netgear(trunk.format("except 24")) == ({}, [], [])


@pytest.mark.parametrize("first", ["lag", "member"])
@pytest.mark.parametrize("header, addport", [
    ("lag 1", "lag 1"), ("lag 1", "0/3/1"), ("0/3/1", "0/3/1")])
@pytest.mark.parametrize("lines, head, role", [
    ("routing", "ip routing", ("routed", "routing is on, set on its LAG")),
    ("switchport mode trunk\nswitchport trunk allowed vlan", "",
     ("no-vlan", "a trunk that allows no VLAN, set on its LAG")),
    ("switchport mode trunk\nswitchport trunk allowed vlan", "set gvrp adminmode\nset gvrp interfacemode", None),
], ids=["routed", "no-vlan", "gvrp"])
def test_parse_netgear_a_lag_member_carries_no_vlan_if_its_lag_doesnt(
        first, header, addport, lines, head, role):
    # settings left over on the LAG don't count either
    old = "vlan pvid 24\nvlan participation include 24\n" if role else ""
    blocks = [f"interface {header}\n{lines}\n{old}exit\n",
              f"interface 1/0/5\naddport {addport}\nvlan pvid 24\n"
              "vlan participation include 24\nexit\n"]
    _, rows, roles = parse_netgear(
        f"vlan database\nvlan 24\nexit\n{head}\n"
        + "".join(blocks if first == "lag" else blocks[::-1]))
    # none for the LAG itself
    assert [r for r in roles if r[1] in VLAN_ROLES] == ([("1/0/5", *role)] if role else [])
    assert rows == []
    # #295: the member is marked, so it is never offered as a spare alone
    lag = header if header == addport else "lag 1"
    assert ("1/0/5", "lag-member", f"member of {lag}") in roles
    assert (("1/0/5", "vlans-hidden", "GVRP") in roles) == (role is None)


def test_parse_netgear_settings_stay_with_their_port():
    _, rows, _ = parse_netgear("""\
vlan database
vlan 13,24,99
exit
interface 1/0/5
switchport mode access
switchport access vlan 99
exit
interface 1/0/6
vlan pvid 24
vlan participation include 13,24
vlan tagging 13
exit
interface 1/0/7
description 'spare'
exit
interface 1/0/8
switchport mode access
exit
""")
    assert sorted(rows) == [("1/0/5", 99, False), ("1/0/6", 13, True),
                            ("1/0/6", 24, False), ("1/0/7", 1, False),
                            ("1/0/8", 1, False)]


def test_parse_netgear_monitor_session():
    # a SPAN destination is the one port whose cabling no protocol can report
    _, _, roles = parse_netgear(
        "monitor session 1 source vlan 1\n"
        "monitor session 1 source interface 1/0/7\n"
        "monitor session 1 destination interface 1/0/14\n"
        "monitor session 1 mode\n")
    assert ("1/0/14", "monitor-dst",
            "session 1 mirrors vlan 1, interface 1/0/7") in roles
    assert ("1/0/7", "monitor-src", "session 1 mirrored to 1/0/14") in roles


def test_parser_on_foreign_config_yields_nothing():
    names, rows, roles = parse_netgear("hostname something-else\nno vlans here\n")
    # collector then keeps last good data rather than wiping it
    assert names == {} and rows == [] and roles == []


# --- phpIPAM atomicity -------------------------------------------------------

class FakeResponse:
    def __init__(self, data):
        self._data = data
        self.status_code = 200

    def raise_for_status(self):
        pass

    def json(self):
        return {"success": True, "data": self._data}


class FlakyClient:
    """Serves vlans + subnets, then raises on the SECOND subnet's addresses."""

    def __init__(self, *a, **k):
        self.calls = 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url, **kw):
        if url.endswith("vlan/"):
            return FakeResponse([])
        if url.endswith("subnets/"):
            return FakeResponse([
                {"subnet": "192.0.2.0", "mask": "24", "id": 1, "sectionId": 1},
                {"subnet": "198.51.100.0", "mask": "24", "id": 2, "sectionId": 1},
            ])
        if "subnets/1/" in url:
            return FakeResponse([{"ip": "192.0.2.10", "hostname": "host-a"}])
        raise httpx.ReadTimeout("boom")  # subnet 2's addresses


def test_phpipam_failure_keeps_old_address_book(conn, clean_env, monkeypatch):
    from patchbay.collectors.phpipam import PhpIpamCollector
    from patchbay.config import load_settings

    conn.execute("INSERT INTO ipam_addresses (ip, hostname) VALUES ('192.0.2.9', 'old')")
    clean_env.setenv("IPAM_URL", "https://ipam.example/api")
    clean_env.setenv("IPAM_APP_ID", "app")
    clean_env.setenv("IPAM_TOKEN", "t")
    monkeypatch.setattr(httpx, "Client", FlakyClient)
    with pytest.raises(httpx.ReadTimeout):
        PhpIpamCollector().collect(load_settings(), conn)
    # the timeout struck during fetching — before the refresh DELETE ran
    rows = conn.execute("SELECT ip FROM ipam_addresses").fetchall()
    assert [r["ip"] for r in rows] == ["192.0.2.9"]


# --- vsphere prune guards ----------------------------------------------------

def test_vm_prune_semantics(conn):
    """The prune the vsphere collector runs, exercised directly: scoped to its
    own rows, catches orphans via role, never fires on an empty listing."""
    pdb.upsert_device(conn, name="vm-a", source="vsphere", role="vm", parent="hyp1")
    pdb.upsert_device(conn, name="vm-orphan", source="vsphere", role="vm")
    pdb.upsert_device(conn, name="fw1", source="opnsense", role="firewall",
                      parent="hyp1")
    seen = ["vm-a"]
    conn.execute(
        f"DELETE FROM devices WHERE source = 'vsphere' "
        f"AND (parent IS NOT NULL OR role = 'vm') "
        f"AND name NOT IN ({','.join('?' * len(seen))})", seen)
    left = {r[0] for r in conn.execute("SELECT name FROM devices")}
    assert left == {"vm-a", "fw1"}  # orphan pruned; other collector's row kept


# --- vsphere: retracting rows a better source supersedes ---------------------

def test_vsphere_retracts_its_labels_when_a_real_collector_appears(conn):
    """A firewall VM starts out known only to vCenter, so its NICs carry
    vCenter's generic labels. Once its own collector is configured, the real
    names arrive — and the generic rows must go, or the device page lists
    every NIC twice forever. This is the upgrade path the README recommends.
    """
    from patchbay import db as pdb

    # phase 1: only vCenter knows this guest, so it owns the interface rows
    vm_id = pdb.upsert_device(conn, name="fw1", source="vsphere", role="vm",
                              parent="hyp1", status="up")
    for i in (1, 2):
        pdb.upsert_interface(conn, device_id=vm_id, name=f"Network adapter {i}",
                             mac=f"00:50:56:00:00:0{i}")
    assert conn.execute("SELECT COUNT(*) FROM interfaces").fetchone()[0] == 2

    # phase 2: the firewall's own collector is configured and names them for real
    conn.execute("UPDATE devices SET role='firewall', source='opnsense' WHERE name='fw1'")
    pdb.upsert_interface(conn, device_id=vm_id, name="vmx0", mac="00:50:56:00:00:01")
    pdb.upsert_interface(conn, device_id=vm_id, name="vmx1", mac="00:50:56:00:00:02")

    # the collector's retraction, as it runs for a network-role guest
    for i in (1, 2):
        conn.execute(
            "DELETE FROM interfaces WHERE name = ? AND device_id = "
            "(SELECT id FROM devices WHERE name = ?)", (f"Network adapter {i}", "fw1"))

    names = sorted(r[0] for r in conn.execute("SELECT name FROM interfaces"))
    assert names == ["vmx0", "vmx1"], names


class ShrinkingClient:
    """Serves two subnets, then only the first — a subnet deleted in phpIPAM."""

    subnets = [
        {"subnet": "192.0.2.0", "mask": "24", "id": 1, "sectionId": 1},
        {"subnet": "198.51.100.0", "mask": "24", "id": 2, "sectionId": 1},
    ]

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url, **kw):
        if url.endswith("vlan/"):
            return FakeResponse([])
        if url.endswith("subnets/"):
            return FakeResponse(self.subnets)
        return FakeResponse([])


def test_phpipam_retires_subnets_it_stops_reporting(conn, clean_env, monkeypatch):
    """Subnets were upsert-only while the address book got a full refresh, so
    a subnet deleted in phpIPAM stayed on the VLAN pages and in drift forever.
    Caught by comparing a long-running database against a fresh install: the
    older one held three prefixes its own last poll had not reported."""
    from patchbay.collectors.phpipam import PhpIpamCollector
    from patchbay.config import load_settings

    clean_env.setenv("IPAM_URL", "https://ipam.example/api")
    clean_env.setenv("IPAM_APP_ID", "app")
    clean_env.setenv("IPAM_TOKEN", "t")
    monkeypatch.setattr(httpx, "Client", ShrinkingClient)

    PhpIpamCollector().collect(load_settings(), conn)
    assert {r[0] for r in conn.execute("SELECT cidr FROM subnets")} == {
        "192.0.2.0/24", "198.51.100.0/24"}

    # the second subnet is deleted in phpIPAM
    ShrinkingClient.subnets = ShrinkingClient.subnets[:1]
    try:
        PhpIpamCollector().collect(load_settings(), conn)
        assert {r[0] for r in conn.execute("SELECT cidr FROM subnets")} == {
            "192.0.2.0/24"}

        # a source that returns nothing is a hiccup, not a decommission: the
        # guard every other prune uses applies here too
        ShrinkingClient.subnets = []
        PhpIpamCollector().collect(load_settings(), conn)
        assert {r[0] for r in conn.execute("SELECT cidr FROM subnets")} == {
            "192.0.2.0/24"}
    finally:
        ShrinkingClient.subnets = [
            {"subnet": "192.0.2.0", "mask": "24", "id": 1, "sectionId": 1},
            {"subnet": "198.51.100.0", "mask": "24", "id": 2, "sectionId": 1},
        ]


def test_phpipam_never_prunes_another_sources_subnets(conn, clean_env, monkeypatch):
    """The prune is scoped by source. phpIPAM is the only writer today, but a
    site-specific or third-party collector writing subnets must not have them
    swept away by an unrelated IPAM poll."""
    from patchbay.collectors.phpipam import PhpIpamCollector
    from patchbay.config import load_settings

    pdb.upsert_subnet(conn, cidr="203.0.113.0/24", source="netbox")
    clean_env.setenv("IPAM_URL", "https://ipam.example/api")
    clean_env.setenv("IPAM_APP_ID", "app")
    clean_env.setenv("IPAM_TOKEN", "t")
    monkeypatch.setattr(httpx, "Client", ShrinkingClient)
    PhpIpamCollector().collect(load_settings(), conn)
    assert "203.0.113.0/24" in {r[0] for r in conn.execute("SELECT cidr FROM subnets")}


def test_opnsense_host_accepts_scheme_and_bare_hostname():
    """OPNSENSE_HOST is either a bare hostname (https assumed) or a full URL
    with scheme (PR #8: plain-HTTP management interfaces); the short device
    name must come out the same either way, with scheme and port stripped."""
    from patchbay.collectors.opnsense import base_and_name

    assert base_and_name("fw1.example.net") == ("https://fw1.example.net/api", "fw1")
    assert base_and_name("http://fw1.example.net") == ("http://fw1.example.net/api", "fw1")
    assert base_and_name("https://fw1.example.net:8443/") == ("https://fw1.example.net:8443/api", "fw1")
    # an address names the firewall whole, never by its first octet (#98)
    assert base_and_name("http://192.0.2.1") == ("http://192.0.2.1/api", "192.0.2.1")
    assert base_and_name("192.0.2.1:8443") == ("https://192.0.2.1:8443/api", "192.0.2.1")
    assert base_and_name("https://[2001:db8::1]:8443")[1] == "2001:db8::1"
    assert base_and_name("FW1.lab1") == ("https://FW1.lab1/api", "fw1")


# --- pfSense (PR #9) ---

class PfResponse:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status

    def raise_for_status(self):
        assert self.status_code < 400

    def json(self):
        return {"code": self.status_code, "data": self._data}


class PfClient:
    """Sanitized pfrest v2 shapes: one physical WAN, one VLAN sub-interface,
    one OpenVPN tunnel (skipped), gateways incl. a VPN one and an
    'unknown' one (passed through), and a DHCP static map. Class-level so a
    test can shrink the interface list between polls."""

    interfaces = [
        {"if": "igc0", "id": "wan", "descr": "WAN", "type": "dhcp",
         "ipaddr": "dhcp", "enable": True},
        {"if": "igc1.20", "id": "opt1", "descr": "servers",
         "ipaddr": "192.0.2.1", "enable": True},
        {"if": "ovpnc1", "id": "opt2", "descr": "vpn out", "type": "openvpn",
         "ipaddr": "198.51.100.77", "enable": True},
    ]
    fail_gateways = False

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url, **kw):
        if url.endswith("system/version"):
            return PfResponse({"version": "2.8.0-RELEASE"})
        if url.endswith("status/interfaces"):
            # pfrest v2 keys the physical name as "hwif", not "if" (PR #15)
            return PfResponse([
                {"hwif": "igc0", "name": "wan", "status": "up",
                 "macaddr": "02:d3:00:00:99:01",
                 "media": "1000baseT <full-duplex>", "ipaddr": "203.0.113.9",
                 "ipaddrv6": "2001:db8::9"},
                {"hwif": "igc1.20", "name": "opt1", "status": "up",
                 "macaddr": "02:d3:00:00:99:02"},
            ])
        if url.endswith("/interfaces"):
            return PfResponse(self.interfaces)
        if url.endswith("status/gateways"):
            if self.fail_gateways:
                return PfResponse(None, status=403)
            return PfResponse([
                {"name": "WAN_DHCP", "interface": "igc0", "status": "online",
                 "monitorip": "203.0.113.1", "loss": "0.0", "stddev": "1.2"},
                {"name": "HOME_VPNV4", "interface": "ovpnc1", "status": "online"},
                {"name": "WAN6_DHCP6", "interface": "igc0", "status": "unknown"},
            ])
        if url.endswith("services/dhcp_servers"):
            return PfResponse([{"interface": "opt1", "staticmap": [
                {"mac": "02:D3:00:00:99:10", "ipaddr": "192.0.2.40",
                 "hostname": "printer"}]}])
        return PfResponse(None, status=404)


def _pf_settings(clean_env):
    from patchbay.config import load_settings
    clean_env.setenv("PFSENSE_HOST", "https://fw2.example.net")
    clean_env.setenv("PFSENSE_API_KEY", "k")
    return load_settings()


def test_pfsense_poll_maps_the_model(conn, clean_env, monkeypatch):
    from patchbay.collectors.pfsense import PfsenseCollector

    monkeypatch.setattr(httpx, "Client", PfClient)
    summary = PfsenseCollector().collect(_pf_settings(clean_env), conn)
    assert "2 interfaces" in summary

    dev = conn.execute("SELECT * FROM devices WHERE name='fw2'").fetchone()
    assert dev["role"] == "firewall" and dev["os"] == "pfsense 2.8.0"

    names = {r[0] for r in conn.execute(
        "SELECT i.name FROM interfaces i JOIN devices d ON d.id=i.device_id "
        "WHERE d.name='fw2'")}
    assert names == {"igc0", "igc1.20"}          # the tunnel never lands
    wan = conn.execute(
        "SELECT * FROM interfaces i JOIN devices d ON d.id=i.device_id "
        "WHERE d.name='fw2' AND i.name='igc0'").fetchone()
    assert wan["speed_bps"] == 1_000_000_000     # from the media string
    assert wan["ip"] == "203.0.113.9"            # dhcp resolved from live status
    assert wan["mac"] == "02:d3:00:00:99:01"
    assert wan["ip6"] == "2001:db8::9"               # ipaddrv6 propagates (PR #15)
    assert dev["mgmt_ip"] == "fw2.example.net"       # the configured host, not '?'


    assert conn.execute("SELECT vid FROM port_vlans WHERE device='fw2' "
                        "AND interface='igc1.20'").fetchone()[0] == 20

    gws = {r["name"]: r["status"] for r in
           conn.execute("SELECT * FROM gateways WHERE source='pfsense'")}
    assert gws == {"WAN_DHCP": "up", "WAN6_DHCP6": "unknown", "HOME_VPNV4": "not monitored"}

    ep = conn.execute("SELECT * FROM endpoints WHERE mac='02:d3:00:00:99:10'").fetchone()
    assert ep["ip"] == "192.0.2.40" and ep["hostname"] == "printer"


@pytest.mark.parametrize("said, stored", [
    ("up", "up"), ("active", "up"), ("Associated", "up"), ("running", "up"), ("no carrier", "down"),
    ("down", "down"), ("wedged", "unknown"), ("", None)])
def test_pfsense_status_words_become_ours(conn, clean_env, monkeypatch, said, stored):
    from patchbay.collectors.pfsense import PfsenseCollector

    class Client(PfClient):
        def get(self, url, **kw):
            if url.endswith("status/interfaces"):
                return PfResponse([{"hwif": "igc0", "name": "wan", "status": said}])
            return super().get(url, **kw)
    monkeypatch.setattr(httpx, "Client", Client)
    PfsenseCollector().collect(_pf_settings(clean_env), conn)
    assert conn.execute("SELECT oper_status FROM interfaces WHERE name = 'igc0'"
                        ).fetchone()[0] == stored


def test_pfsense_retracts_a_removed_vlan_subinterface(conn, clean_env, monkeypatch):
    from patchbay.collectors.pfsense import PfsenseCollector

    monkeypatch.setattr(httpx, "Client", PfClient)
    s = _pf_settings(clean_env)
    PfsenseCollector().collect(s, conn)
    assert conn.execute("SELECT COUNT(*) FROM port_vlans WHERE device='fw2'").fetchone()[0] == 1
    monkeypatch.setattr(PfClient, "interfaces", PfClient.interfaces[:1])  # subif deleted
    PfsenseCollector().collect(s, conn)
    assert conn.execute("SELECT COUNT(*) FROM port_vlans WHERE device='fw2'").fetchone()[0] == 0


@pytest.mark.parametrize("host, name, mgmt", [
    ("https://192.0.2.9", "192.0.2.9", "192.0.2.9"),
    ("https://[2001:db8::9]:8443", "2001:db8::9", "2001:db8::9"),
    ("https://fw2.lab1", "fw2", "fw2.lab1")])
def test_pfsense_names_the_firewall_like_every_source(conn, clean_env, monkeypatch,
                                                     host, name, mgmt):
    """#98: an address-named pfSense became its first octet ("192")."""
    from patchbay.collectors.pfsense import PfsenseCollector
    from patchbay.config import load_settings
    clean_env.setenv("PFSENSE_HOST", host)
    clean_env.setenv("PFSENSE_API_KEY", "k")
    monkeypatch.setattr(httpx, "Client", PfClient)
    PfsenseCollector().collect(load_settings(), conn)
    dev = conn.execute("SELECT name, mgmt_ip FROM devices WHERE role='firewall'").fetchone()
    assert tuple(dev) == (name, mgmt)


def test_pfsense_by_address_inherits_its_first_octet_name(conn, clean_env, monkeypatch):
    from patchbay.collectors.pfsense import PfsenseCollector
    from patchbay.config import load_settings
    from patchbay.normalize import normalize
    _first_octet_leftovers(conn, "192", source="pfsense")
    clean_env.setenv("PFSENSE_HOST", "https://192.0.2.9")
    clean_env.setenv("PFSENSE_API_KEY", "k")
    monkeypatch.setattr(httpx, "Client", PfClient)
    PfsenseCollector().collect(load_settings(), conn)
    normalize(conn)
    assert get_names(conn) >= {"192.0.2.9"} and "192" not in get_names(conn)
    assert {r[0] for r in conn.execute("SELECT device FROM config_revisions")} == {"192.0.2.9"}
    assert {r[0] for r in conn.execute("SELECT name FROM positions")} == {"192.0.2.9"}


def test_pfsense_403_degrades_and_is_named(conn, clean_env, monkeypatch):
    from patchbay.collectors.pfsense import PfsenseCollector

    monkeypatch.setattr(httpx, "Client", PfClient)
    monkeypatch.setattr(PfClient, "fail_gateways", True)
    summary = PfsenseCollector().collect(_pf_settings(clean_env), conn)
    assert "403" in summary                       # named, not fatal
    assert "2 interfaces" in summary              # the rest still polled


def test_pfsense_accepts_the_first_round_env_name(clean_env):
    from patchbay.collectors.pfsense import PfsenseCollector
    from patchbay.config import load_settings
    clean_env.setenv("PFSENSE_HOST", "https://fw2.example.net")
    clean_env.setenv("PFSENSE_API_SECRET", "legacy")
    s = load_settings()
    assert PfsenseCollector().configured(s) and s.pfsense_api_key == "legacy"


def test_librenms_interface_macs_are_colon_delimited():
    """Issue #14: LibreNMS emits ifPhysAddress as bare hex; everything else
    in the model is colon-delimited, so format at ingestion."""
    from patchbay.collectors.librenms import _colon_mac

    assert _colon_mac("288088734256") == "28:80:88:73:42:56"
    assert _colon_mac("28:80:88:73:42:54") == "28:80:88:73:42:54"  # passthrough
    assert _colon_mac("") is None and _colon_mac(None) is None
    assert _colon_mac("not-a-mac") == "not-a-mac"  # never invent structure


# --- opnsense: tunnel skip, admin_status, speed, VLAN tag --------------------

def test_parse_line_rate():
    from patchbay.collectors.opnsense import _parse_line_rate
    assert _parse_line_rate({"line rate": "1000000000 bit/s"}) == 1_000_000_000
    assert _parse_line_rate({"line rate": "100000000 bit/s"}) == 100_000_000
    assert _parse_line_rate({}) is None
    assert _parse_line_rate({"line rate": ""}) is None
    assert _parse_line_rate({"line rate": "not a number bit/s"}) is None


class _OnsClient:
    """OPNsense API stub: two physical ifaces (one with no cable), one VLAN
    sub, two tunnel ifaces."""
    def __init__(self, *a, **k): pass
    def __enter__(self): return self
    def __exit__(self, *a): return False

    def get(self, url, **kw):
        class R:
            status_code = 200
            text = ""
            def raise_for_status(self_): pass
            def json(self_):
                if "firmware" in url:
                    return {"product_version": "24.7"}
                if "overview" in url:
                    return [
                        {"device": "igc0", "status": "up", "enabled": True,
                         "macaddr": "02:00:00:00:01:01",
                         "statistics": {"line rate": "1000000000 bit/s"}},
                        {"device": "igc0.20", "status": "up", "enabled": True,
                         "vlan_tag": "20", "statistics": {}},
                        # a NIC with no cable, as interfaces/overview/export
                        # gives it: `status` is ifconfig's own word whenever
                        # that isn't active or running (OverviewController's
                        # parseIfInfo, opnsense/core)
                        {"device": "igc1", "identifier": "opt2",
                         "description": "SPARE", "enabled": True,
                         "status": "no carrier",
                         "flags": ["up", "broadcast", "running", "simplex",
                                   "multicast"],
                         "macaddr": "02:00:00:00:01:02",
                         "media": "Ethernet autoselect",
                         "link_type": "none", "addr4": "", "addr6": "",
                         "vlan_tag": None, "statistics": {}},
                        {"device": "tun0",   "status": "up", "enabled": True},
                        {"device": "ovpnc1", "status": "up", "enabled": True},
                    ]
                if "gateway" in url:
                    return {"items": []}
                if "get_arp" in url or "getArp" in url:
                    return []
                if "get_routes" in url:
                    return [
                        {"destination": "default", "gateway": "203.0.113.1",
                         "netif": "igc0", "proto": "ipv4", "flags": "UGS"},
                        {"destination": "198.51.100.0/24", "gateway": "link#2",
                         "netif": "igc0.20", "proto": "ipv4", "flags": "U"},
                    ]
                if "searchLease" in url:
                    return {"rows": []}
                return None
        return R()


def _ons_settings(clean_env):
    from patchbay.config import load_settings
    clean_env.setenv("OPNSENSE_HOST", "https://fw1.example.net")
    clean_env.setenv("OPNSENSE_API_KEY", "k")
    clean_env.setenv("OPNSENSE_API_SECRET", "s")
    return load_settings()


def get_names(conn):
    return {r[0] for r in conn.execute("SELECT name FROM devices")}


def _first_octet_leftovers(conn, name, source="opnsense"):
    """What a firewall named after its first octet left behind before #98."""
    from patchbay import expected_tunnels
    pdb.upsert_device(conn, name=name, source=source, role="firewall")
    conn.execute("INSERT INTO tunnels (device, type, name, interface, source, "
                 "last_seen) VALUES (?, 'ipsec', 'site-c', NULL, ?, 0)", (name, source))
    conn.execute("INSERT INTO config_revisions (device, fetched_at, sha, text) "
                 "VALUES (?, 1, 'abc', 'cfg')", (name,))
    conn.execute("INSERT INTO positions (name, x, y) VALUES (?, 1, 2)", (name,))
    expected_tunnels.add(conn, name, "ipsec", "site-c")


def test_opnsense_by_address_inherits_its_first_octet_name(conn, clean_env, monkeypatch):
    """Review of #98: an OPNSENSE_HOST of 192.0.2.1 named the firewall "192".
    Upgraded, the history, pin and expected tunnels follow it to its new
    name, and nothing stays drawn under the old one."""
    from patchbay import expected_tunnels
    from patchbay.collectors.opnsense import OpnsenseCollector
    from patchbay.config import load_settings
    from patchbay.normalize import normalize
    _first_octet_leftovers(conn, "192")
    clean_env.setenv("OPNSENSE_HOST", "https://192.0.2.1")
    clean_env.setenv("OPNSENSE_API_KEY", "k")
    clean_env.setenv("OPNSENSE_API_SECRET", "s")
    monkeypatch.setattr(httpx, "Client", _OnsClient)
    OpnsenseCollector().collect(load_settings(), conn)
    normalize(conn)
    assert get_names(conn) == {"192.0.2.1"}
    assert {r[0] for r in conn.execute("SELECT device FROM config_revisions")} == {"192.0.2.1"}
    assert {r[0] for r in conn.execute("SELECT name FROM positions")} == {"192.0.2.1"}
    assert {e["device"] for e in expected_tunnels.load(conn)} == {"192.0.2.1"}
    assert {r[0] for r in conn.execute("SELECT device FROM tunnels")} <= {"192.0.2.1"}


def test_opnsense_tunnel_interfaces_skipped(conn, clean_env, monkeypatch):
    """tun/ovpn/gif/gre/ipsec/wg interfaces must never land as interface rows."""
    from patchbay.collectors.opnsense import OpnsenseCollector
    monkeypatch.setattr(httpx, "Client", _OnsClient)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    names = {r[0] for r in conn.execute(
        "SELECT i.name FROM interfaces i JOIN devices d ON d.id=i.device_id "
        "WHERE d.name='fw1'")}
    assert "tun0" not in names and "ovpnc1" not in names
    assert "igc0" in names and "igc0.20" in names


def test_opnsense_admin_status_and_speed(conn, clean_env, monkeypatch):
    """enabled=True → admin_status='up'; statistics line rate → speed_bps."""
    from patchbay.collectors.opnsense import OpnsenseCollector
    monkeypatch.setattr(httpx, "Client", _OnsClient)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    iface = conn.execute(
        "SELECT i.* FROM interfaces i JOIN devices d ON d.id=i.device_id "
        "WHERE d.name='fw1' AND i.name='igc0'").fetchone()
    assert iface["admin_status"] == "up"
    assert iface["speed_bps"] == 1_000_000_000


def test_opnsense_nic_with_no_carrier_reads_down(conn, clean_env, monkeypatch):
    """OPNsense reports a NIC with no link as "no carrier", not "down" (#209).
    Stored as given, it was neither up nor down: the link-down rule and
    known cables never saw the pulled cable. pfSense maps it the same way."""
    from patchbay.attention import PORT_DOWN_STATES
    from patchbay.collectors.opnsense import OpnsenseCollector
    monkeypatch.setattr(httpx, "Client", _OnsClient)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    rows = dict(conn.execute(
        "SELECT i.name, i.oper_status FROM interfaces i "
        "JOIN devices d ON d.id = i.device_id WHERE d.name = 'fw1'"))
    assert rows["igc1"] == "down" and rows["igc1"] in PORT_DOWN_STATES
    assert rows["igc0"] == "up"


@pytest.mark.parametrize("said, stored", [("associated", "up"), ("Active", "up"),
                                          ("no carrier", "down"), ("wedged", "unknown")])
def test_a_firewalls_own_status_words_become_ours(conn, clean_env, monkeypatch, said, stored):
    """A Wi-Fi port says "associated", and any other word must not fail the
    poll (#717)."""
    from patchbay.collectors import opnsense

    class Client(_OnsClient):
        def get(self, url, **kw):
            r = super().get(url, **kw)
            if "overview" in url:
                ports = [{**p, "status": said} for p in r.json()]
                r.json = lambda: ports
            return r
    monkeypatch.setattr(httpx, "Client", Client)
    opnsense.OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert conn.execute("SELECT oper_status FROM interfaces WHERE name = 'igc0'"
                        ).fetchone()[0] == stored


def test_opnsense_default_route_normalized(conn, clean_env, monkeypatch):
    """'default' is stored as 0.0.0.0/0 — it names the WAN exit interface
    for the routed view; reachability consumers skip /0 themselves."""
    from patchbay.collectors.opnsense import OpnsenseCollector
    monkeypatch.setattr(httpx, "Client", _OnsClient)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    row = conn.execute(
        "SELECT gateway, interface FROM routes WHERE device='fw1' "
        "AND destination='0.0.0.0/0'").fetchone()
    assert row is not None
    assert row["gateway"] == "203.0.113.1" and row["interface"] == "igc0"


def test_opnsense_vlan_tag_written_to_port_vlans(conn, clean_env, monkeypatch):
    """A VLAN sub-interface writes its vlan_tag to port_vlans."""
    from patchbay.collectors.opnsense import OpnsenseCollector
    monkeypatch.setattr(httpx, "Client", _OnsClient)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    row = conn.execute(
        "SELECT vid FROM port_vlans WHERE device='fw1' AND interface='igc0.20'"
    ).fetchone()
    assert row is not None and row["vid"] == 20


class _OnsClient403(_OnsClient):
    """Same stub, but the interfaces export is denied (missing privilege)."""
    def get(self, url, **kw):
        r = super().get(url, **kw)
        if "overview" in url:
            r.status_code = 403
        return r


def test_opnsense_403_on_export_keeps_port_vlans(conn, clean_env, monkeypatch):
    """A denied interfaces export must not wipe port_vlans rows that are
    still true — only a successful export owns the delete-then-insert."""
    from patchbay.collectors.opnsense import OpnsenseCollector
    monkeypatch.setattr(httpx, "Client", _OnsClient)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert conn.execute("SELECT COUNT(*) FROM port_vlans WHERE device='fw1'").fetchone()[0] == 1
    monkeypatch.setattr(httpx, "Client", _OnsClient403)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert conn.execute("SELECT COUNT(*) FROM port_vlans WHERE device='fw1'").fetchone()[0] == 1


class _OnsClientDenied(_OnsClient):
    """Same stub, but every endpoint answers 403 (a key with no grants)."""
    def get(self, url, **kw):
        r = super().get(url, **kw)
        r.status_code = 403
        return r


def test_opnsense_every_403_names_a_documented_privilege(conn, clean_env, monkeypatch):
    """With no grants, each refused read's note names a privilege from the
    docs table, and the firmware read adds no note at all: its only
    privilege is unrestricted, so the hint would push toward an
    admin-equivalent grant (#188)."""
    from patchbay.collectors.opnsense import OpnsenseCollector
    monkeypatch.setattr(httpx, "Client", _OnsClientDenied)
    summary = OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    notes = re.findall(r"([^\s;(]+): 403 \(grant '([^']+)'\)", summary)
    assert notes, summary
    assert "matching page privilege" not in summary
    assert "firmware" not in summary
    docs = _docs_privilege_rows()
    assert {name for _, name in notes} <= set(docs)
    # every fetch but the firmware read was refused and named
    assert {path.split("?")[0] for path, _ in notes} >= {
        "interfaces/overview/export", "routes/gateway/status",
        "diagnostics/interface/get_routes", "dhcpv4/leases/searchLease",
        "core/backup/download/this", "wireguard/service/show",
        "openvpn/service/searchSessions", "ipsec/sessions/searchPhase1"}


class _OnsClientNoFirmware(_OnsClient):
    """Same stub, but the firmware read answers `status`."""
    status = 404

    def get(self, url, **kw):
        r = super().get(url, **kw)
        if "firmware" in url:
            r.status_code = self.status
            def fail(self_=r):
                raise httpx.HTTPStatusError("denied", request=None, response=None)
            r.raise_for_status = fail
        return r


@pytest.mark.parametrize("status", [400, 403, 404])
def test_opnsense_firmware_read_costs_only_the_version(conn, clean_env, monkeypatch, status):
    """A refused or missing firmware read leaves the version unknown, even
    one read earlier, and the rest of the poll intact, with no note (#188)."""
    from patchbay.collectors.opnsense import OpnsenseCollector
    # a version read before the grant was removed must not stay behind
    monkeypatch.setattr(httpx, "Client", _OnsClient)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert conn.execute("SELECT os FROM devices WHERE name='fw1'").fetchone()["os"] == "opnsense 24.7"
    monkeypatch.setattr(_OnsClientNoFirmware, "status", status)
    monkeypatch.setattr(httpx, "Client", _OnsClientNoFirmware)
    summary = OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert "firmware" not in summary and "403" not in summary
    fw = conn.execute("SELECT os FROM devices WHERE name='fw1'").fetchone()
    assert fw is not None and fw["os"] is None
    names = {r[0] for r in conn.execute(
        "SELECT i.name FROM interfaces i JOIN devices d ON d.id=i.device_id "
        "WHERE d.name='fw1'")}
    assert "igc0" in names


def test_opnsense_stale_tunnel_rows_purged(conn, clean_env, monkeypatch):
    """Tunnel interface rows written before the filter existed are removed."""
    from patchbay import db
    from patchbay.collectors.opnsense import OpnsenseCollector
    monkeypatch.setattr(httpx, "Client", _OnsClient)
    dev_id = db.upsert_device(conn, name="fw1", source="opnsense",
                              role="firewall", status="up")
    db.upsert_interface(conn, device_id=dev_id, name="wg1")
    db.upsert_interface(conn, device_id=dev_id, name="ipsec3")
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    names = {r[0] for r in conn.execute(
        "SELECT i.name FROM interfaces i JOIN devices d ON d.id=i.device_id "
        "WHERE d.name='fw1'")}
    assert "wg1" not in names and "ipsec3" not in names
    assert "igc0" in names


class _OnsClientArpLeases(_OnsClient):
    """Base stub, plus an ARP table with one unresolved row and a lease
    listing one row longer than a page, so it takes a second page."""
    urls: list = []

    def get(self, url, **kw):
        _OnsClientArpLeases.urls.append(url)
        r = super().get(url, **kw)
        if "get_arp" in url:
            rows = [{"mac": "02:00:00:00:0A:01", "ip": "192.0.2.61",
                     "hostname": "printer.example.net", "intf": "igc0"},
                    {"mac": "(incomplete)", "ip": "192.0.2.62", "hostname": ""}]
            r.json = lambda: rows
        elif "searchLease" in url:
            page = int(re.search(r"current=(\d+)", url).group(1))
            # 500 a page, as the collector asks; the 501st lease is on page 2
            ids = range(500) if page == 1 else [500] if page == 2 else []
            rows = [{"mac": f"02:00:00:01:{i // 256:02x}:{i % 256:02x}",
                     "address": f"198.51.100.{i % 250}", "hostname": f"host{i}",
                     "type": "static" if i == 0 else "dynamic",
                     "state": "expired" if i == 1 else "active"} for i in ids]
            r.json = lambda: {"rows": rows, "rowCount": len(rows), "current": page}
        return r


def test_opnsense_arp_rows_become_endpoints_and_sightings(conn, clean_env, monkeypatch):
    """An ARP row gives an endpoint and an `arp` sighting; an unresolved
    `(incomplete)` row gives neither (#209)."""
    from patchbay.collectors.opnsense import OpnsenseCollector
    _OnsClientArpLeases.urls = []
    monkeypatch.setattr(httpx, "Client", _OnsClientArpLeases)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    ep = conn.execute("SELECT ip, hostname, source FROM endpoints "
                      "WHERE mac = '02:00:00:00:0a:01'").fetchone()
    assert tuple(ep) == ("192.0.2.61", "printer.example.net", "opnsense")
    assert conn.execute("SELECT COUNT(*) FROM endpoints WHERE ip = '192.0.2.62' "
                        "OR mac LIKE '%incomplete%'").fetchone()[0] == 0
    arp = conn.execute("SELECT mac, ip, hostname FROM address_sightings "
                       "WHERE kind = 'arp'").fetchall()
    assert [tuple(r) for r in arp] == [("02:00:00:00:0a:01", "192.0.2.61", None)]


def test_opnsense_reads_every_lease_page(conn, clean_env, monkeypatch):
    """searchLease pages at 500 rows: a full page asks for the next, a short
    one ends the walk. Two pages here, so lease 501 lands too (#209)."""
    from patchbay.collectors.opnsense import OpnsenseCollector
    _OnsClientArpLeases.urls = []
    monkeypatch.setattr(httpx, "Client", _OnsClientArpLeases)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    pages = [u.split("?", 1)[1] for u in _OnsClientArpLeases.urls if "searchLease" in u]
    assert pages == ["current=1&rowCount=500", "current=2&rowCount=500"]
    leased = conn.execute("SELECT COUNT(*) FROM endpoints "
                          "WHERE mac LIKE '02:00:00:01:%'").fetchone()[0]
    assert leased == 501
    last = conn.execute("SELECT ip, hostname FROM endpoints "
                        "WHERE mac = '02:00:00:01:01:f4'").fetchone()
    assert tuple(last) == ("198.51.100.0", "host500")
    kinds = dict(conn.execute("SELECT kind, COUNT(*) FROM address_sightings "
                              "WHERE mac LIKE '02:00:00:01:%' GROUP BY kind"))
    # lease 0 is a static mapping; lease 1 expired, so it claims nothing
    assert kinds == {"static": 1, "lease": 499}


# --- UniFi: USW collection, uplink links, wired-client FDB -------------------

_USW = {
    "type": "usw", "mac": "02:00:00:00:02:01",
    "name": "sw-access-01", "ip": "192.0.2.10",
    "model": "US-8-150W", "version": "6.5.59", "state": 1,
    "general_temperature": 52, "has_temperature": True,
    "port_table": [
        {"port_idx": 1, "name": "Port 1", "up": True,  "enable": True, "speed": 1000,
         "rx_bytes-r": 125000.0, "tx_bytes-r": 62500.0, "bytes-r": 187500.0},
        {"port_idx": 2, "name": "Port 2", "up": False, "enable": True, "speed": 0,
         "rx_bytes-r": 0.0, "tx_bytes-r": 0.0, "bytes-r": 0.0},
        {"port_idx": 9, "name": "SFP",    "up": True,  "enable": True, "speed": 1000,
         "rx_bytes-r": 250000.0, "tx_bytes-r": 250000.0, "bytes-r": 500000.0},
    ],
    "uplink": {"uplink_device_name": "sw-core-01", "uplink_remote_port": 3, "port_idx": 9},
}

_UAP = {
    "type": "uap", "mac": "02:00:00:00:03:01",
    "name": "ap-floor1", "ip": "192.0.2.20",
    "model": "UAP-AC-PRO", "version": "6.3.4", "state": 1,
    "general_temperature": 0, "has_temperature": False,
    "uplink": {
        "name": "eth0", "ifname": "eth0", "up": True, "speed": 1000,
        "rx_bytes-r": 50000.0, "tx_bytes-r": 25000.0,
        "uplink_device_name": "sw-access-01", "uplink_remote_port": 1,
    },
}

_WIRED_CLIENT = {
    "mac": "02:00:00:00:04:01", "ip": "192.0.2.50",
    "hostname": "workstation", "is_wired": True,
    "sw_mac": "02:00:00:00:02:01", "sw_port": 2,
}

_WIRELESS_CLIENT = {
    "mac": "02:00:00:00:04:02", "ap_mac": "02:00:00:00:03:01",
    "essid": "corp-wifi", "is_wired": False,
}


class _UnifiClient:
    """UniFi Network API stub: one USW, one AP, one wired and one wireless client."""
    def __init__(self, *a, **k): pass
    def __enter__(self): return self
    def __exit__(self, *a): return False

    def post(self, url, **kw):
        class R:
            status_code = 200
            def raise_for_status(self_): pass
            def json(self_): return {"data": [], "meta": {"rc": "ok"}}
        return R()

    def get(self, url, **kw):
        class R:
            status_code = 200
            def raise_for_status(self_): pass
            def json(self_):
                if "stat/device" in url:
                    return {"data": [_USW, _UAP]}
                if "stat/sta" in url:
                    return {"data": [_WIRED_CLIENT, _WIRELESS_CLIENT]}
                return {"data": []}
        return R()


def _unifi_settings(clean_env):
    from patchbay.config import load_settings
    clean_env.setenv("UNIFI_URL", "https://unifi.example.net:8443")
    clean_env.setenv("UNIFI_USER", "admin")
    clean_env.setenv("UNIFI_PASS", "secret")
    return load_settings()


def test_unifi_usw_collected_with_ports(conn, clean_env, monkeypatch):
    """USW devices land as role=switch with all port_table interfaces."""
    from patchbay.collectors.unifi import UnifiCollector
    monkeypatch.setattr(httpx, "Client", _UnifiClient)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    dev = conn.execute("SELECT * FROM devices WHERE name='sw-access-01'").fetchone()
    assert dev is not None and dev["role"] == "switch"
    port_names = {r[0] for r in conn.execute(
        "SELECT i.name FROM interfaces i JOIN devices d ON d.id=i.device_id "
        "WHERE d.name='sw-access-01'")}
    assert port_names == {"Port 1", "Port 2", "SFP"}


def test_unifi_switch_to_switch_uplink_link(conn, clean_env, monkeypatch):
    """USW uplink data writes a link from the local SFP port to the upstream switch."""
    from patchbay.collectors.unifi import UnifiCollector
    monkeypatch.setattr(httpx, "Client", _UnifiClient)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    row = conn.execute(
        "SELECT * FROM links WHERE "
        "(a_device='sw-access-01' AND a_interface='SFP') OR "
        "(b_device='sw-access-01' AND b_interface='SFP')").fetchone()
    assert row is not None


def test_unifi_ap_uplink_link(conn, clean_env, monkeypatch):
    """AP with uplink_device_name+uplink_remote_port writes a link to the switch."""
    from patchbay.collectors.unifi import UnifiCollector
    monkeypatch.setattr(httpx, "Client", _UnifiClient)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    row = conn.execute(
        "SELECT * FROM links WHERE "
        "(a_device='ap-floor1' OR b_device='ap-floor1')").fetchone()
    assert row is not None


def test_unifi_wired_client_fdb_row(conn, clean_env, monkeypatch):
    """Wired client with sw_mac+sw_port resolves to (switch, port_name) → fdb row."""
    from patchbay.collectors.unifi import UnifiCollector
    monkeypatch.setattr(httpx, "Client", _UnifiClient)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    row = conn.execute(
        "SELECT * FROM fdb WHERE mac='02:00:00:00:04:01'").fetchone()
    assert row is not None
    assert row["device"] == "sw-access-01"
    assert row["interface"] == "Port 2"
    assert row["source"] == "unifi"


def test_unifi_fdb_scoped_to_source(conn, clean_env, monkeypatch):
    """unifi poll replaces only its own fdb rows; librenms rows are untouched."""
    from patchbay.collectors.unifi import UnifiCollector
    conn.execute(
        "INSERT INTO fdb (device, interface, mac, source) "
        "VALUES ('sw-core-01', 'Port 5', '02:00:00:00:99:01', 'librenms')")
    monkeypatch.setattr(httpx, "Client", _UnifiClient)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    assert conn.execute(
        "SELECT COUNT(*) FROM fdb WHERE source='librenms'").fetchone()[0] == 1


class _UnifiRenamedPorts(_UnifiClient):
    """Controller where the upstream switch's ports carry custom names and
    the upstream switch appears LATER in the device list than its downstream."""
    def get(self, url, **kw):
        core = {
            "type": "usw", "mac": "02:00:00:00:02:99",
            "name": "sw-core-01", "ip": "192.0.2.11",
            "model": "US-24", "version": "6.5.59", "state": 1,
            "port_table": [
                {"port_idx": 1, "name": "to-ap-floor1", "up": True, "enable": True, "speed": 1000},
                {"port_idx": 3, "name": "to-access-01", "up": True, "enable": True, "speed": 1000},
            ],
        }
        class R:
            status_code = 200
            def raise_for_status(self_): pass
            def json(self_):
                if "stat/device" in url:
                    return {"data": [_USW, core]}   # downstream first
                if "stat/sta" in url:
                    return {"data": []}
                return {"data": []}
        return R()


def test_unifi_uplink_resolves_renamed_remote_port(conn, clean_env, monkeypatch):
    """The remote end of an uplink must use the upstream switch's actual port
    name, not an assumed 'Port N' — even when the upstream switch appears
    later in the device list."""
    from patchbay.collectors.unifi import UnifiCollector
    monkeypatch.setattr(httpx, "Client", _UnifiRenamedPorts)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    row = conn.execute(
        "SELECT * FROM links WHERE a_device='sw-access-01' OR b_device='sw-access-01'"
    ).fetchone()
    assert row is not None
    ends = {(row["a_device"], row["a_interface"]), (row["b_device"], row["b_interface"])}
    assert ("sw-core-01", "to-access-01") in ends, ends


class _UnifiEmptyClients(_UnifiClient):
    """Controller answering stat/sta with an empty list (transient hiccup)."""
    def get(self, url, **kw):
        r = super().get(url, **kw)
        if "stat/sta" in url:
            class R:
                status_code = 200
                def raise_for_status(self_): pass
                def json(self_): return {"data": []}
            return R()
        return r


def test_unifi_empty_client_list_keeps_fdb_rows(conn, clean_env, monkeypatch):
    """An empty stat/sta response must not wipe unifi fdb rows — same
    empty-response guard the librenms fdb path uses."""
    from patchbay.collectors.unifi import UnifiCollector
    monkeypatch.setattr(httpx, "Client", _UnifiClient)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    assert conn.execute(
        "SELECT COUNT(*) FROM fdb WHERE source='unifi'").fetchone()[0] == 1
    monkeypatch.setattr(httpx, "Client", _UnifiEmptyClients)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    assert conn.execute(
        "SELECT COUNT(*) FROM fdb WHERE source='unifi'").fetchone()[0] == 1


def test_fdb_cross_source_rows_coexist_and_die_independently(conn):
    """source is part of the fdb key: two collectors seeing the same MAC on
    the same port each own a row, and one source dropping the MAC must not
    delete the other source's still-true row."""
    conn.execute("INSERT OR IGNORE INTO fdb (device, interface, mac, source) "
                 "VALUES ('sw1', '1/0/2', '02:00:00:00:07:01', 'unifi')")
    conn.execute("INSERT OR IGNORE INTO fdb (device, interface, mac, source) "
                 "VALUES ('sw1', '1/0/2', '02:00:00:00:07:01', 'librenms')")
    assert conn.execute("SELECT COUNT(*) FROM fdb").fetchone()[0] == 2
    conn.execute("DELETE FROM fdb WHERE source = 'unifi'")
    left = conn.execute("SELECT source FROM fdb").fetchall()
    assert [r["source"] for r in left] == ["librenms"]


class _OnsClientEmptyExport(_OnsClient):
    """interfaces export answers 200 with an empty list."""
    def get(self, url, **kw):
        r = super().get(url, **kw)
        if "overview" in url:
            outer = self
            class E:
                status_code = 200
                def raise_for_status(self_): pass
                def json(self_): return []
            return E()
        return r


def test_opnsense_empty_export_keeps_port_vlans(conn, clean_env, monkeypatch):
    """A 200-with-empty-list interfaces export must not wipe port_vlans or
    run the tunnel purge — same stance as a denied export."""
    from patchbay.collectors.opnsense import OpnsenseCollector
    monkeypatch.setattr(httpx, "Client", _OnsClient)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert conn.execute("SELECT COUNT(*) FROM port_vlans WHERE device='fw1'").fetchone()[0] == 1
    monkeypatch.setattr(httpx, "Client", _OnsClientEmptyExport)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert conn.execute("SELECT COUNT(*) FROM port_vlans WHERE device='fw1'").fetchone()[0] == 1


# --- UniFi: MODEL_NAMES translation ------------------------------------------

class _UnifiRawModel(_UnifiClient):
    """Controller returning a known raw model code for the AP."""
    code = "U7PG2"

    def get(self, url, **kw):
        r = super().get(url, **kw)
        if "stat/device" in url:
            ap = dict(_UAP, model=self.code)
            class R:
                status_code = 200
                def raise_for_status(self_): pass
                def json(self_): return {"data": [_USW, ap]}
            return R()
        return r


def test_unifi_model_code_translated(conn, clean_env, monkeypatch):
    """Raw UniFi model codes are translated to display names via MODEL_NAMES."""
    from patchbay.collectors.unifi import UnifiCollector
    monkeypatch.setattr(httpx, "Client", _UnifiRawModel)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    dev = conn.execute("SELECT model FROM devices WHERE name='ap-floor1'").fetchone()
    assert dev is not None and dev["model"] == "AC Pro", dev


@pytest.mark.parametrize("code, was, name", [
    ("U7PIW", "AC In-Wall Pro", "U7 Pro Wall"),
    ("U7PROXG", "U7 Pro XGS", "U7 Pro XG"),
])
def test_a_corrected_unifi_model_name_replaces_the_stored_one(
        conn, clean_env, monkeypatch, code, was, name):
    """The wrong name was stored, and isn't a raw code that a merge drops (#245)."""
    from patchbay import normalize
    from patchbay.collectors import unifi
    monkeypatch.setattr(httpx, "Client", _UnifiRawModel)
    settings = _unifi_settings(clean_env)

    def model():
        unifi.UnifiCollector().collect(settings, conn)
        normalize.normalize(conn)
        return conn.execute("SELECT model FROM devices WHERE name='ap-floor1'").fetchone()[0]
    monkeypatch.setattr(_UnifiRawModel, "code", code)
    with monkeypatch.context() as m:
        m.setitem(unifi.MODEL_NAMES, code, was)
        assert model() == was
    assert model() == name


# --- LibreNMS: HARDWARE_ALIASES correction ------------------------------------

def _lnms_settings(clean_env):
    from patchbay.config import load_settings
    clean_env.setenv("LIBRENMS_URL", "http://librenms.example.net")
    clean_env.setenv("LIBRENMS_TOKEN", "testtoken")
    return load_settings()


class _LnmsClient:
    """LibreNMS API stub: one device with UAP-AC-Pro-Gen2 as hardware."""
    def __init__(self, *a, **k): pass
    def __enter__(self): return self
    def __exit__(self, *a): return False

    def get(self, url, **kw):
        class R:
            status_code = 200
            def raise_for_status(self_): pass
            def json(self_):
                if url.endswith("/devices"):
                    return {"devices": [{"device_id": 1, "sysName": "ap1",
                                         "hardware": "UAP-AC-Pro-Gen2",
                                         "os": "unifi", "status": 1,
                                         "disabled": 0, "serial": None,
                                         "ip": "192.0.2.20", "overwrite_ip": None}]}
                if "/ports" in url:
                    return {"ports": []}
                return {"links": [], "vlans": [], "ports_fdb": []}
        return R()


def test_librenms_hardware_alias_corrected(conn, clean_env, monkeypatch):
    """HARDWARE_ALIASES maps wrong sysDescr values to correct product names."""
    from patchbay.collectors.librenms import LibreNmsCollector
    monkeypatch.setattr(httpx, "Client", _LnmsClient)
    LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    dev = conn.execute("SELECT vendor, model FROM devices WHERE name='ap1'").fetchone()
    assert dev is not None and dev["model"] == "UAP-AC-Pro", dict(dev)
    assert dev["vendor"] is None


class _LnmsSwitchClient(_LnmsClient):
    """LibreNMS API stub: a switch, whose `hardware` is its model, and a
    host polled as a generic server, whose `hardware` is its CPU arch."""
    def get(self, url, **kw):
        r = super().get(url, **kw)
        if url.endswith("/devices"):
            devices = [{"device_id": 1, "sysName": "sw1", "hardware": "M4300-16X",
                        "os": "netgear", "status": 1, "disabled": 0,
                        "serial": None, "ip": "192.0.2.2", "overwrite_ip": None},
                       {"device_id": 2, "sysName": "hyp1", "hardware": "x86_64",
                        "os": "linux", "status": 1, "disabled": 0,
                        "serial": None, "ip": "192.0.2.30", "overwrite_ip": None}]
            r.json = lambda: {"devices": devices}
        return r


def test_librenms_hardware_is_the_model_not_the_vendor(conn, clean_env, monkeypatch):
    # LibreNMS's `hardware` names the model; it once landed in `vendor`,
    # so the MCP find tool read vendor "M4300-16X" and model null (#155)
    from patchbay.collectors.librenms import LibreNmsCollector
    from patchbay.normalize import normalize
    from patchbay.web import hardware
    # a row stored before the fix, and a hypervisor vSphere describes
    pdb.upsert_device(conn, name="sw1", source="librenms", vendor="M4300-16X")
    pdb.upsert_device(conn, name="hyp1", source="vsphere", vendor="ACME",
                      model="Rack1", role="hypervisor")
    monkeypatch.setattr(httpx, "Client", _LnmsSwitchClient)
    LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    normalize(conn)
    rows = {r["name"]: r for r in conn.execute(
        "SELECT name, vendor, model FROM devices WHERE name IN ('sw1', 'hyp1')")}
    assert (rows["sw1"]["vendor"], rows["sw1"]["model"]) == (None, "M4300-16X")
    # arch junk is no model: the hypervisor keeps vSphere's
    assert (rows["hyp1"]["vendor"], rows["hyp1"]["model"]) == ("ACME", "Rack1")
    # the pages show the same string as before the fix
    assert hardware(rows["sw1"]) == "M4300-16X"
    assert hardware(rows["hyp1"]) == "ACME Rack1"


def test_librenms_vendor_repair_touches_only_the_reporting_device(conn, clean_env,
                                                                  monkeypatch):
    from patchbay.collectors.librenms import LibreNmsCollector
    # the switch's pre-#155 row, merged under its short name while LibreNMS
    # names it by FQDN; and another device whose vendor happens to read
    # like the switch's hardware string
    pdb.upsert_device(conn, name="sw1", source="librenms", vendor="M4300-16X")
    pdb.upsert_device(conn, name="other1", source="vsphere", vendor="M4300-16X")
    pdb.upsert_device(conn, name="hyp1", source="vsphere", vendor="ACME")

    class FqdnClient(_LnmsSwitchClient):
        def get(self, url, **kw):
            r = super().get(url, **kw)
            if url.endswith("/devices"):
                devices = r.json()["devices"]
                devices[0] = {**devices[0], "sysName": "sw1.example.net"}
                r.json = lambda: {"devices": devices}
            return r

    monkeypatch.setattr(httpx, "Client", FqdnClient)
    LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    vendor = {r["name"]: r["vendor"] for r in conn.execute("SELECT name, vendor FROM devices")}
    assert vendor["sw1"] is None              # its own legacy copy, by short name
    assert vendor["other1"] == "M4300-16X"    # someone else's vendor stays
    assert vendor["hyp1"] == "ACME"           # not its own hardware string


class _LnmsRatesClient(_LnmsClient):
    """LibreNMS API stub: one switch whose ports listing answers with the
    columns asked for, the way get_device_ports selects them."""
    urls: list[str] = []
    port = {"port_id": 7, "ifName": "1/0/5", "ifIndex": 5, "ifOperStatus": "up",
            "ifAdminStatus": "up", "ifSpeed": 1_000_000_000,
            "ifInOctets_rate": 1000, "ifOutOctets_rate": 2000,
            "ifInErrors_rate": 0, "ifOutErrors_rate": 3,
            # ports_statistics columns: never selectable through this route
            "ifInDiscards_rate": 11, "ifOutDiscards_rate": 4200}

    def get(self, url, **kw):
        type(self).urls.append(url)
        outer = self

        class R:
            status_code = 200
            def raise_for_status(self_): pass
            def json(self_):
                if url.endswith("/devices"):
                    return {"devices": [{"device_id": 1, "sysName": "sw1",
                                         "os": "netgear", "status": 1,
                                         "disabled": 0}]}
                if "/ports?columns=" in url:
                    cols = url.split("columns=", 1)[1].split(",")
                    return {"ports": [{k: v for k, v in outer.port.items()
                                       if k in cols}]}
                return {"links": [], "vlans": [], "ports_fdb": [], "ip_addresses": []}
        return R()


def test_librenms_ports_query_stores_error_rates(conn, clean_env, monkeypatch):
    """#64: the ports query asks for the error rates, and the sample lands in
    rate_history per second beside the bit rates. It must not ask for the
    discard rates: LibreNMS keeps them in ports_statistics and refuses a
    ports listing that names a column `ports` lacks."""
    from patchbay.collectors.librenms import LibreNmsCollector
    _LnmsRatesClient.urls = []
    monkeypatch.setattr(httpx, "Client", _LnmsRatesClient)
    LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    [q] = [u for u in _LnmsRatesClient.urls if "/ports?columns=" in u]
    cols = q.split("columns=", 1)[1].split(",")
    assert {"ifInErrors_rate", "ifOutErrors_rate"} <= set(cols)
    assert not {"ifInDiscards_rate", "ifOutDiscards_rate"} & set(cols)
    row = conn.execute("SELECT * FROM rate_history WHERE interface = '1/0/5'").fetchone()
    assert (row["in_bps"], row["out_bps"]) == (8000, 16000)
    assert (row["in_errors"], row["out_errors"]) == (0.0, 3.0)
    assert (row["in_discards"], row["out_discards"]) == (None, None)


class _LnmsPollTimeClient(_LnmsRatesClient):
    """_LnmsRatesClient whose port answers `poll_time` when asked for it; a
    `strict` LibreNMS answers 422 to a request naming a column it lacks."""
    poll_time = 1_800_000_000
    strict = False

    def get(self, url, **kw):
        r = super().get(url, **kw)
        outer = self
        if "/ports?columns=" in url:
            cols = url.split("columns=", 1)[1].split(",")
            if "poll_time" in cols:
                if outer.strict:
                    r.status_code = 422
                    def boom(): raise httpx.HTTPStatusError(
                        "422", request=httpx.Request("GET", url),
                        response=httpx.Response(422))
                    r.raise_for_status = boom
                else:
                    body = r.json()
                    body["ports"][0]["poll_time"] = outer.poll_time
                    r.json = lambda: body
        return r


def _lnms_samples(conn):
    return conn.execute(
        "SELECT in_bps FROM rate_history WHERE interface = '1/0/5' "
        "ORDER BY ts, rowid").fetchall()


def test_librenms_two_polls_in_one_window_store_one_sample(conn, clean_env, monkeypatch):
    """#117: a second poll before LibreNMS has polled the port again reads the
    same figures; poll_time hasn't moved, so no second rate_history row."""
    from patchbay.collectors.librenms import LibreNmsCollector
    _LnmsPollTimeClient.urls, _LnmsPollTimeClient.strict = [], False
    _LnmsPollTimeClient.poll_time = 1_800_000_000
    monkeypatch.setattr(httpx, "Client", _LnmsPollTimeClient)
    monkeypatch.setattr(pdb, "now", lambda: 5000.0)
    LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    monkeypatch.setattr(pdb, "now", lambda: 5030.0)
    LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    assert [tuple(r) for r in _lnms_samples(conn)] == [(8000,)]
    # the interface row itself still refreshes: only the history is deduped
    assert conn.execute("SELECT in_bps FROM interfaces WHERE name = '1/0/5'"
                        ).fetchone()[0] == 8000


def test_librenms_poll_after_window_advances_stores_second_sample(conn, clean_env, monkeypatch):
    from patchbay.collectors.librenms import LibreNmsCollector
    _LnmsPollTimeClient.urls, _LnmsPollTimeClient.strict = [], False
    _LnmsPollTimeClient.poll_time = 1_800_000_000
    monkeypatch.setattr(httpx, "Client", _LnmsPollTimeClient)
    monkeypatch.setattr(pdb, "now", lambda: 5000.0)
    LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    _LnmsPollTimeClient.poll_time = 1_800_000_300
    monkeypatch.setattr(pdb, "now", lambda: 5300.0)
    LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    assert len(_lnms_samples(conn)) == 2


def test_librenms_dedup_survives_an_alias_rename(conn, clean_env, monkeypatch):
    """normalize moves rate_history to the alias target (here sw1 -> core1);
    the next poll in the same window reports sw1 again and must not store a
    duplicate, because the last poll_time is kept by port_id, not by name."""
    from patchbay.collectors.librenms import LibreNmsCollector
    from patchbay.normalize import normalize
    _LnmsPollTimeClient.urls, _LnmsPollTimeClient.strict = [], False
    _LnmsPollTimeClient.poll_time = 1_800_000_000
    monkeypatch.setattr(httpx, "Client", _LnmsPollTimeClient)
    LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    normalize(conn, seed_aliases={"sw1": "core1"})
    assert {r[0] for r in conn.execute("SELECT device FROM rate_history")} == {"core1"}
    LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    assert conn.execute("SELECT count(*) FROM rate_history").fetchone()[0] == 1
    # the next window still stores
    _LnmsPollTimeClient.poll_time = 1_800_000_300
    LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    assert conn.execute("SELECT count(*) FROM rate_history").fetchone()[0] == 2


@pytest.mark.parametrize("raw, window_dedup", [
    ("1800000000", True),                      # numeric string
    (1_800_000_000.0, True),
    ("2027-01-15 08:00:00", False),            # not a form the column returns
    ("", False),
    (-5, False),
])
def test_librenms_poll_time_forms(conn, clean_env, monkeypatch, raw, window_dedup):
    """poll_time is coerced once: a usable number dedups, anything else
    stores every poll as before instead of failing the collection."""
    from patchbay.collectors.librenms import LibreNmsCollector
    _LnmsPollTimeClient.urls, _LnmsPollTimeClient.strict = [], False
    _LnmsPollTimeClient.poll_time = raw
    monkeypatch.setattr(httpx, "Client", _LnmsPollTimeClient)
    for _ in range(2):
        LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    rows = _lnms_samples(conn)
    assert len(rows) == (1 if window_dedup else 2)


def test_librenms_poll_time_state_is_pruned_to_ports_seen(conn, clean_env, monkeypatch):
    import json
    from patchbay.collectors.librenms import LibreNmsCollector, POLL_TIMES_STATE_KEY
    pdb.set_state(conn, POLL_TIMES_STATE_KEY, json.dumps({"7": 1.0, "999": 2.0}))
    _LnmsPollTimeClient.urls, _LnmsPollTimeClient.strict = [], False
    _LnmsPollTimeClient.poll_time = 1_800_000_000
    monkeypatch.setattr(httpx, "Client", _LnmsPollTimeClient)
    LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    assert json.loads(pdb.get_state(conn, POLL_TIMES_STATE_KEY)) == {"7": 1_800_000_000.0}


def test_librenms_without_poll_time_stores_every_poll(conn, clean_env, monkeypatch):
    """A LibreNMS that refuses the poll_time column (422 on the request that
    names it) is asked again without it, and every poll stores a sample as
    before: nothing can say two polls share a window."""
    from patchbay.collectors.librenms import LibreNmsCollector
    _LnmsPollTimeClient.urls, _LnmsPollTimeClient.strict = [], True
    monkeypatch.setattr(httpx, "Client", _LnmsPollTimeClient)
    for t in (5000.0, 5030.0):
        monkeypatch.setattr(pdb, "now", lambda t=t: t)
        LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    assert [tuple(r) for r in _lnms_samples(conn)] == [(8000,), (8000,)]
    asked = [u for u in _LnmsPollTimeClient.urls if "/ports?columns=" in u]
    assert any("poll_time" in u for u in asked) and any("poll_time" not in u for u in asked)
    # once refused, the rest of that poll doesn't ask again (2 polls: 1 + 1)
    assert sum("poll_time" in u for u in asked) == 2


def test_librenms_poll_time_refusal_is_only_for_400_and_422(conn, clean_env, monkeypatch):
    """An auth failure on the ports request still raises: it is not a column
    problem, and retrying without poll_time would hide it."""
    from patchbay.collectors.librenms import LibreNmsCollector

    class Denied(_LnmsPollTimeClient):
        def get(self, url, **kw):
            r = super().get(url, **kw)
            if "/ports?columns=" in url:
                r.status_code = 401
                def boom(): raise httpx.HTTPStatusError(
                    "401", request=httpx.Request("GET", url),
                    response=httpx.Response(401))
                r.raise_for_status = boom
            return r
    monkeypatch.setattr(httpx, "Client", Denied)
    with pytest.raises(httpx.HTTPStatusError):
        LibreNmsCollector().collect(_lnms_settings(clean_env), conn)


# --- LibreNMS: a down port's last and rated speeds (#298) ----------------------

class _LnmsSpeedClient(_LnmsRatesClient):
    """_LnmsRatesClient whose port answers what's asked of `row`; it answers
    `status` to a request naming any column in `refuse`, as LibreNMS
    refuses a listing that names a column it doesn't take."""
    row: dict = {}
    refuse: frozenset = frozenset()
    status = 400                # what LibreNMS answers an unknown column

    def get(self, url, **kw):
        if "/ports?columns=" in url:
            type(self).port = {**_LnmsRatesClient.port, "poll_time": 1_800_000_000,
                               **type(self).row}
        r = super().get(url, **kw)
        if "/ports?columns=" in url:
            cols = set(url.split("columns=", 1)[1].split(","))
            if cols & type(self).refuse:
                r.status_code = code = type(self).status
                def boom(): raise httpx.HTTPStatusError(
                    str(code), request=httpx.Request("GET", url),
                    response=httpx.Response(code))
                r.raise_for_status = boom
        return r


def _speed_poll(conn, clean_env, monkeypatch, row, refuse=()):
    from patchbay.collectors.librenms import LibreNmsCollector
    _LnmsSpeedClient.urls, _LnmsSpeedClient.row = [], row
    _LnmsSpeedClient.refuse = frozenset(refuse)
    monkeypatch.setattr(httpx, "Client", _LnmsSpeedClient)
    LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    asked = [u.split("columns=", 1)[1].split(",")
             for u in _LnmsSpeedClient.urls if "/ports?columns=" in u]
    port = conn.execute("SELECT * FROM interfaces WHERE name = '1/0/5'").fetchone()
    return port, asked


def test_librenms_down_port_keeps_the_speed_it_ran_at(conn, clean_env, monkeypatch):
    """A down port reports ifSpeed 0; ifSpeed_prev is the speed before that
    change, and ifDescr names the port's class. One request asks for both,
    on top of poll_time."""
    port, asked = _speed_poll(conn, clean_env, monkeypatch, {
        "ifOperStatus": "down", "ifSpeed": 0, "ifSpeed_prev": 10_000_000_000,
        "ifDescr": "Unit: 1 Slot: 0 Port: 5 10G - Level"})
    assert [set(a) >= {"ifSpeed_prev", "ifDescr", "poll_time"} for a in asked] == [True]
    assert (port["speed_bps"], port["last_speed_bps"], port["rated_speed_bps"]) == (
        0, 10_000_000_000, 10_000_000_000)


def test_librenms_up_port_ignores_a_junk_previous_speed(conn, clean_env, monkeypatch):
    port, _ = _speed_poll(conn, clean_env, monkeypatch, {
        "ifSpeed_prev": 4_294_967_295, "ifDescr": "GigabitEthernet1/1/5"})
    assert (port["last_speed_bps"], port["rated_speed_bps"]) == (
        1_000_000_000, 1_000_000_000)


def test_librenms_down_port_without_a_previous_speed_keeps_patchbays(
        conn, clean_env, monkeypatch):
    """patchbay saw it up at 1G; down, LibreNMS's ifSpeed_prev is 0 (it
    changed again since, or the port flapped through 0): the 1G stands."""
    _speed_poll(conn, clean_env, monkeypatch, {"ifDescr": "1/0/5"})
    port, _ = _speed_poll(conn, clean_env, monkeypatch, {
        "ifOperStatus": "down", "ifSpeed": 0, "ifSpeed_prev": 0,
        "ifDescr": "1/0/5"})
    assert (port["last_speed_bps"], port["rated_speed_bps"]) == (1_000_000_000, 0)


def test_librenms_previous_speed_only_fills_a_gap(conn, clean_env, monkeypatch):
    """patchbay's own sighting wins: ifSpeed_prev is the value before
    ifSpeed last changed, which needn't be the speed the port went down
    at, so it never replaces a speed patchbay saw the port run at."""
    _speed_poll(conn, clean_env, monkeypatch, {"ifSpeed": 10_000_000_000})
    port, _ = _speed_poll(conn, clean_env, monkeypatch, {
        "ifOperStatus": "down", "ifSpeed": 0, "ifSpeed_prev": 1_000_000_000})
    assert port["last_speed_bps"] == 10_000_000_000


def test_librenms_stale_previous_speed_on_a_port_that_keeps_its_speed(
        conn, clean_env, monkeypatch):
    """A port that went 1G -> 10G holds ifSpeed_prev 1G. Down, it keeps
    reporting its nominal 10G, so ifSpeed never changed and ifSpeed_prev
    is still the old 1G: no "(was 1G)" from it."""
    port, _ = _speed_poll(conn, clean_env, monkeypatch, {
        "ifOperStatus": "down", "ifSpeed": 10_000_000_000,
        "ifSpeed_prev": 1_000_000_000})
    assert port["last_speed_bps"] is None


def test_librenms_rating_clears_only_when_ifdescr_answers(conn, clean_env, monkeypatch):
    _speed_poll(conn, clean_env, monkeypatch, {"ifDescr": "TenGigabitEthernet1/0/5"})
    # refused: no word on the rating, so the last one stands; ifSpeed_prev,
    # asked for on its own, still comes
    port, asked = _speed_poll(conn, clean_env, monkeypatch, {"ifDescr": "Management"},
                              refuse={"ifDescr"})
    assert port["rated_speed_bps"] == 10_000_000_000
    assert "ifDescr" not in asked[-1] and "ifSpeed_prev" in asked[-1]
    # answered, stating none: cleared
    port, _ = _speed_poll(conn, clean_env, monkeypatch, {"ifDescr": "Management"})
    assert port["rated_speed_bps"] == 0


@pytest.mark.parametrize("refuse, then", [
    ({"ifSpeed_prev"}, {"poll_time", "ifDescr"}),
    ({"ifDescr"}, {"poll_time", "ifSpeed_prev"}),
    ({"poll_time"}, {"ifSpeed_prev", "ifDescr"}),
    ({"ifSpeed_prev", "poll_time"}, {"ifDescr"}),
    ({"ifSpeed_prev", "ifDescr", "poll_time"}, set()),
])
@pytest.mark.parametrize("status", [400, 422])
def test_librenms_refused_speed_columns_degrade_to_the_old_listing(
        conn, clean_env, monkeypatch, refuse, then, status):
    """A LibreNMS that refuses a column refuses the whole listing (400; 422
    from some versions), without saying which here: patchbay asks again
    with fewer, and keeps every column it takes. The ports are stored as
    before."""
    from patchbay.collectors.librenms import PORTS_COLUMNS
    monkeypatch.setattr(_LnmsSpeedClient, "status", status)
    port, asked = _speed_poll(conn, clean_env, monkeypatch, {
        "ifOperStatus": "down", "ifSpeed": 0, "ifSpeed_prev": 10_000_000_000,
        "ifDescr": "TenGigabitEthernet1/0/5"}, refuse=refuse)
    # ifLastChange (#468) is asked for too, and this LibreNMS takes it
    extras = [set(a) - set(PORTS_COLUMNS.split(",")) - {"ifLastChange"}
              for a in asked]
    assert extras[0] == {"poll_time", "ifSpeed_prev", "ifDescr"}
    assert extras[-1] == then
    assert all(e & refuse for e in extras[:-1])
    assert port["oper_status"] == "down"
    assert port["last_speed_bps"] == (None if "ifSpeed_prev" in refuse
                                      else 10_000_000_000)
    assert port["rated_speed_bps"] == (None if "ifDescr" in refuse
                                       else 10_000_000_000)


def test_librenms_speed_columns_are_requested_on_top():
    """Like poll_time, never inside PORTS_COLUMNS, and each on its own; no
    ifHighSpeed, which the ports listing doesn't take."""
    from patchbay.collectors import librenms
    cols = librenms.PORTS_COLUMNS.split(",")
    assert librenms.SPEED_COLUMNS == ("ifSpeed_prev", "ifDescr")
    assert not set(librenms.SPEED_COLUMNS) & set(cols)
    assert "ifHighSpeed" not in cols + list(librenms.SPEED_COLUMNS)


# --- LibreNMS: discard rates from per-port statistics (#83) -------------------

class _LnmsStatsClient(_LnmsPollTimeClient):
    """_LnmsPollTimeClient that also answers the per-port statistics route,
    nesting the discard rates under the port's `statistics` relation; with
    `fail` set it answers 500 there."""
    fail = False

    def get(self, url, **kw):
        if "?with=statistics" not in url:
            return super().get(url, **kw)
        type(self).urls.append(url)
        outer = self

        class R:
            status_code = 500 if outer.fail else 200
            def raise_for_status(self_):
                if outer.fail:
                    raise httpx.HTTPStatusError(
                        "500", request=httpx.Request("GET", url),
                        response=httpx.Response(500))
            def json(self_):
                return {"status": "ok", "port": [{
                    "port_id": 7, "ifName": "1/0/5",
                    "statistics": {"port_id": 7, "ifInDiscards_rate": 11,
                                   "ifOutDiscards_rate": 4200}}]}
        return R()


def _discards_on(clean_env, value="on"):
    clean_env.setenv("PATCHBAY_LIBRENMS_DISCARDS", value)
    return _lnms_settings(clean_env)


def _stated_cable(conn, peer_role="switch", source="lldp"):
    """sw1 1/0/5 cabled to sw2 as a previous poll would have left it."""
    # another source's row: LibreNMS retires its own devices it doesn't list
    pdb.upsert_device(conn, name="sw2", source="unifi", role=peer_role)
    pdb.upsert_link(conn, a_device="sw1", a_interface="1/0/5",
                    b_device="sw2", b_interface="1/0/1", source=source)


def _stats_calls():
    return [u for u in _LnmsStatsClient.urls if "with=statistics" in u]


def _poll_stats(conn, settings, monkeypatch, *, poll_time=1_800_000_000, fail=False):
    from patchbay.collectors.librenms import LibreNmsCollector
    _LnmsStatsClient.urls, _LnmsStatsClient.strict = [], False
    _LnmsStatsClient.poll_time, _LnmsStatsClient.fail = poll_time, fail
    monkeypatch.setattr(httpx, "Client", _LnmsStatsClient)
    return LibreNmsCollector().collect(settings, conn)


def _discard_row(conn):
    return conn.execute(
        "SELECT in_errors, out_errors, in_discards, out_discards FROM rate_history "
        "WHERE interface = '1/0/5' ORDER BY ts DESC, rowid DESC").fetchone()


def test_librenms_discards_off_by_default_makes_no_statistics_call(
        conn, clean_env, monkeypatch):
    _stated_cable(conn)
    summary = _poll_stats(conn, _lnms_settings(clean_env), monkeypatch)
    assert _stats_calls() == []
    assert tuple(_discard_row(conn)) == (0.0, 3.0, None, None)
    assert "statistics" not in summary


def test_librenms_discards_on_reads_stated_infrastructure_ports(
        conn, clean_env, monkeypatch):
    import json
    from patchbay.collectors.librenms import STATISTICS_STATE_KEY
    _stated_cable(conn)
    summary = _poll_stats(conn, _discards_on(clean_env), monkeypatch)
    assert [u.split("/api/v0/", 1)[1] for u in _stats_calls()] == [
        "ports/7?with=statistics"]
    # errors from the listing, discards from the statistics, one sample
    assert tuple(_discard_row(conn)) == (0.0, 3.0, 11.0, 4200.0)
    assert conn.execute("SELECT COUNT(*) FROM rate_history").fetchone()[0] == 1
    assert summary.endswith(", 1 statistics call")
    state = json.loads(pdb.get_state(conn, STATISTICS_STATE_KEY))
    assert (state["on"], state["calls"], state["error"]) == (True, 1, None)


@pytest.mark.parametrize("peer_role, source", [
    ("server", "lldp"),            # a stated cable, but not to infrastructure
    (None, "declared"),            # role unknown
    ("switch", "fdb-uplink"),      # infrastructure, but only inferred
    ("switch", "vsphere-hint"),
])
def test_librenms_discards_skip_ports_without_a_stated_infra_cable(
        conn, clean_env, monkeypatch, peer_role, source):
    _stated_cable(conn, peer_role=peer_role, source=source)
    _poll_stats(conn, _discards_on(clean_env), monkeypatch)
    assert _stats_calls() == []
    assert _discard_row(conn)["in_discards"] is None


@pytest.mark.parametrize("role", ["ap", "firewall", "hypervisor", "Switch"])
def test_librenms_discards_cover_every_infra_peer_role(conn, clean_env, monkeypatch, role):
    _stated_cable(conn, peer_role=role, source="unifi")
    _poll_stats(conn, _discards_on(clean_env), monkeypatch)
    assert len(_stats_calls()) == 1


def test_librenms_discards_match_stored_names_in_canonical_form(
        conn, clean_env, monkeypatch):
    """The stored link and device rows are normalized ("sw1"); LibreNMS may
    report the sysName as an FQDN in any case."""
    _stated_cable(conn)
    conn.execute("UPDATE devices SET name = 'SW2.example.net' WHERE name = 'sw2'")

    class Fqdn(_LnmsStatsClient):
        def get(self, url, **kw):
            r = super().get(url, **kw)
            if url.endswith("/devices"):
                r.json = lambda: {"devices": [{"device_id": 1, "status": 1,
                                               "sysName": "SW1.example.net",
                                               "os": "netgear", "disabled": 0}]}
            return r
    _LnmsStatsClient.urls = []
    monkeypatch.setattr(httpx, "Client", Fqdn)
    from patchbay.collectors.librenms import LibreNmsCollector
    LibreNmsCollector().collect(_discards_on(clean_env), conn)
    assert len(_stats_calls()) == 1


def test_librenms_discards_reuse_the_poll_time_dedup(conn, clean_env, monkeypatch):
    """#117's dedup decides the call too: a second poll inside LibreNMS's
    polling window would store no sample, so it spends no statistics call."""
    _stated_cable(conn)
    settings = _discards_on(clean_env)
    _poll_stats(conn, settings, monkeypatch)
    summary = _poll_stats(conn, settings, monkeypatch)
    assert _stats_calls() == [] and summary.endswith(", 0 statistics calls")
    _poll_stats(conn, settings, monkeypatch, poll_time=1_800_000_300)
    assert len(_stats_calls()) == 1
    assert conn.execute("SELECT COUNT(*) FROM rate_history").fetchone()[0] == 2


def test_librenms_statistics_failure_keeps_the_collection(conn, clean_env, monkeypatch):
    """Discards are an extra: a refused statistics call stops the rest for
    this poll and says so, but the ports, links, and error rates still land."""
    import json
    from patchbay.collectors.librenms import STATISTICS_STATE_KEY
    _stated_cable(conn)
    summary = _poll_stats(conn, _discards_on(clean_env), monkeypatch, fail=True)
    assert "1 statistics call (stopped after HTTPStatusError" in summary
    assert tuple(_discard_row(conn)) == (0.0, 3.0, None, None)
    assert json.loads(pdb.get_state(conn, STATISTICS_STATE_KEY))["error"] == (
        "HTTPStatusError")


@pytest.mark.parametrize("body", [
    "html",                                  # a login or proxy page: not JSON
    {"status": "error", "message": "nope"},  # JSON of the wrong shape
    ["not", "a", "port"],
])
def test_librenms_statistics_bad_body_keeps_the_collection(
        conn, clean_env, monkeypatch, body):
    """A 200 whose body isn't the statistics answer must not fail the
    LibreNMS collection: non-JSON stops the statistics calls and says so,
    and the wrong shape just carries no rates."""
    import json
    from patchbay.collectors.librenms import LibreNmsCollector, STATISTICS_STATE_KEY

    class Bad(_LnmsStatsClient):
        def get(self, url, **kw):
            r = super().get(url, **kw)
            if "?with=statistics" in url:
                def parse():
                    if body == "html":
                        return json.loads("<html>sign in</html>")
                    return body
                r.json = parse
            return r
    _stated_cable(conn)
    _LnmsStatsClient.urls, _LnmsStatsClient.fail = [], False
    monkeypatch.setattr(httpx, "Client", Bad)
    summary = LibreNmsCollector().collect(_discards_on(clean_env), conn)
    assert tuple(_discard_row(conn)) == (0.0, 3.0, None, None)
    error = json.loads(pdb.get_state(conn, STATISTICS_STATE_KEY))["error"]
    if body == "html":
        assert "stopped after JSONDecodeError" in summary
        assert error == "JSONDecodeError"
    else:
        assert summary.endswith(", 1 statistics call") and error is None


def test_librenms_discards_resolve_a_merged_device_through_aliases(
        conn, clean_env, monkeypatch):
    """normalize merged LibreNMS's lnms-sw.lan into sw-core (a declared
    alias, a serial, another source's identity): the stored cable names
    sw-core, so the sysName has to resolve through the aliases table, chain
    collapsed, to qualify."""
    pdb.upsert_device(conn, name="sw2", source="unifi", role="switch")
    pdb.upsert_link(conn, a_device="sw-core", a_interface="1/0/5",
                    b_device="sw2", b_interface="1/0/1", source="lldp")
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES "
                 "('lnms-sw.lan', 'sw-mid'), ('sw-mid', 'sw-core')")

    class Merged(_LnmsStatsClient):
        def get(self, url, **kw):
            r = super().get(url, **kw)
            if url.endswith("/devices"):
                r.json = lambda: {"devices": [{"device_id": 1, "status": 1,
                                               "sysName": "lnms-sw.lan",
                                               "os": "netgear", "disabled": 0}]}
            return r
    from patchbay.collectors.librenms import LibreNmsCollector, _discard_targets
    assert _discard_targets(conn, [{"device_id": 1, "sysName": "lnms-sw.lan"}],
                            {1: [{"port_id": 7, "ifName": "1/0/5"}]}, {}) == [7]
    _LnmsStatsClient.urls, _LnmsStatsClient.fail = [], False
    monkeypatch.setattr(httpx, "Client", Merged)
    LibreNmsCollector().collect(_discards_on(clean_env), conn)
    assert len(_stats_calls()) == 1


def test_librenms_statistics_calls_happen_before_the_first_write(
        conn, clean_env, monkeypatch):
    from patchbay.collectors.librenms import LibreNmsCollector
    _stated_cable(conn)
    conn.commit()
    _LnmsStatsClient.urls, _LnmsStatsClient.fail = [], False
    monkeypatch.setattr(httpx, "Client", _no_io_in_transaction(_LnmsStatsClient, conn))
    LibreNmsCollector().collect(_discards_on(clean_env), conn)
    assert len(_stats_calls()) == 1 and conn.in_transaction


@pytest.mark.parametrize("body, rates", [
    ({"port": [{"statistics": {"ifInDiscards_rate": 1, "ifOutDiscards_rate": 2}}]},
     {"ifInDiscards_rate": 1.0, "ifOutDiscards_rate": 2.0}),
    ({"port": {"ifInDiscards_rate": "3.5"}}, {"ifInDiscards_rate": 3.5}),
    ({"port": [{"ports_statistics": [{"ifOutDiscards_rate": 0}]}]},
     {"ifOutDiscards_rate": 0.0}),
    ({"port": [{"statistics": {"ifInDiscards_rate": None,
                               "ifOutDiscards_rate": -1}}]}, {}),
    ({"port": [{"statistics": {"ifInDiscards_rate": "n/a",
                               "ifOutDiscards_rate": True}}]}, {}),
    ({"port": []}, {}),
    ({}, {}),
    ([], {}),
])
def test_librenms_discard_rates_parse_forms(body, rates):
    from patchbay.collectors.librenms import _discard_rates
    assert _discard_rates(body) == rates


def test_librenms_discards_setting_parses_like_a_flag(clean_env):
    from patchbay.config import load_settings
    assert load_settings().librenms_discards is False
    for word, on in (("on", True), ("YES", True), ("1", True), ("off", False),
                     ("0", False)):
        clean_env.setenv("PATCHBAY_LIBRENMS_DISCARDS", word)
        s = load_settings()
        assert s.librenms_discards is on, word
        assert not any(w.startswith("PATCHBAY_LIBRENMS_DISCARDS:")
                       for w in s.parse_warnings)
    clean_env.setenv("PATCHBAY_LIBRENMS_DISCARDS", "maybe")
    s = load_settings()
    assert s.librenms_discards is False
    assert any(w.startswith("PATCHBAY_LIBRENMS_DISCARDS: 'maybe'")
               for w in s.parse_warnings)


def test_librenms_discards_setting_is_editable_on_settings(clean_env):
    """What Settings saves counts, whatever the env file says."""
    from fastapi.testclient import TestClient
    import patchbay.web as web
    from patchbay.config import load_settings
    from tests.test_settings import set_value

    client = TestClient(web.app)
    assert set_value(client, "librenms_discards", "on").status_code == 200
    s = load_settings()
    assert s.librenms_discards is True
    assert "librenms_discards" in s.configured
    clean_env.setenv("PATCHBAY_LIBRENMS_DISCARDS", "off")
    assert load_settings().librenms_discards is True


def test_librenms_ports_columns_are_a_real_ports_listing():
    """poll_time is requested on top of PORTS_COLUMNS, never inside it."""
    from patchbay.collectors import librenms
    assert "poll_time" not in librenms.PORTS_COLUMNS.split(",")
    assert librenms.POLL_TIME_COLUMN == "poll_time"


def test_librenms_rate_sample_parses_every_counter():
    """A payload that does carry the discard rates (a later source, or a
    LibreNMS that moves them) maps each onto its own column."""
    from patchbay.collectors.librenms import _rate_sample
    assert _rate_sample({"ifInOctets_rate": 10, "ifInErrors_rate": 1,
                         "ifOutErrors_rate": 2, "ifInDiscards_rate": 3,
                         "ifOutDiscards_rate": 4}) == (80, None, 1.0, 2.0, 3.0, 4.0)
    assert _rate_sample({"ifOutDiscards_rate": 5}) == (
        None, None, None, None, None, 5.0)          # counters alone still sample
    assert _rate_sample({"ifName": "1/0/1"}) is None


# --- opnsense: firewall config history (#23) ---------------------------------

_CFG_XML = """<?xml version="1.0"?>
<opnsense>
  <revision>
    <username>root@192.0.2.9</username>
    <time>1756500000.1</time>
    <description>/firewall_rules.php made changes</description>
  </revision>
  <system><hostname>fw1</hostname></system>
  <cert><crt>FAKECERTB64</crt><prv>FAKEKEYB64</prv></cert>
  <user><password>$2y$10$fakehash</password><authorizedkeys>ssh-ed25519 FAKE</authorizedkeys></user>
  <filter><rule><descr>allow lan</descr></rule></filter>
</opnsense>
"""


def test_prepare_config_redacts_and_lifts_revision_meta():
    from patchbay.collectors.opnsense import prepare_config
    text, msg, author = prepare_config(_CFG_XML, b"test-key")
    for secret in ("FAKEKEYB64", "FAKECERTB64", "$2y$10$fakehash", "ssh-ed25519 FAKE"):
        assert secret not in text
    assert "redacted:" in text
    assert "<revision>" not in text
    assert "allow lan" in text                      # real content survives
    assert msg == "/firewall_rules.php made changes"
    assert author == "root@192.0.2.9"


def test_config_revision_noop_save_is_no_revision(conn):
    from patchbay.collectors.opnsense import save_config_revision
    assert save_config_revision(conn, "fw1", _CFG_XML) is True
    resaved = _CFG_XML.replace("1756500000.1", "1756500999.9").replace(
        "/firewall_rules.php made changes", "no-op save")
    assert save_config_revision(conn, "fw1", resaved) is False
    assert conn.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0] == 1


def test_config_revision_real_change_is_recorded(conn):
    from patchbay.collectors.opnsense import save_config_revision
    save_config_revision(conn, "fw1", _CFG_XML)
    changed = _CFG_XML.replace("allow lan", "allow lan and dmz").replace(
        "/firewall_rules.php made changes", "rule edited")
    assert save_config_revision(conn, "fw1", changed) is True
    rows = conn.execute("SELECT message FROM config_revisions "
                        "ORDER BY fetched_at DESC, id DESC").fetchall()
    assert len(rows) == 2 and rows[0]["message"] == "rule edited"


def test_config_revision_rotated_key_still_reads_as_change(conn):
    # a rotated private key must register as a change without being stored
    from patchbay.collectors.opnsense import save_config_revision
    save_config_revision(conn, "fw1", _CFG_XML)
    rotated = _CFG_XML.replace("FAKEKEYB64", "NEWFAKEKEY")
    assert save_config_revision(conn, "fw1", rotated) is True
    for r in conn.execute("SELECT text FROM config_revisions"):
        assert "FAKEKEYB64" not in r["text"] and "NEWFAKEKEY" not in r["text"]


def test_config_revisions_pruned_to_keep(conn, monkeypatch):
    from patchbay.collectors import opnsense as ons
    for i in range(5):
        ons.save_config_revision(
            conn, "fw1", _CFG_XML.replace("allow lan", f"rule {i}"), keep=3)
    assert conn.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0] == 3
    kept = [r["text"] for r in conn.execute(
        "SELECT text FROM config_revisions ORDER BY fetched_at, id")]
    assert "rule 4" in kept[-1]


def test_config_keep_applies_per_device(conn):
    from patchbay.collectors import opnsense as ons
    for dev in ("fw1", "fw2"):
        for i in range(4):
            ons.save_config_revision(
                conn, dev, _CFG_XML.replace("allow lan", f"rule {i}"), keep=2)
    for dev in ("fw1", "fw2"):
        assert conn.execute("SELECT COUNT(*) FROM config_revisions "
                            "WHERE device = ?", (dev,)).fetchone()[0] == 2


def test_config_keep_zero_is_unlimited(conn):
    from patchbay.collectors import opnsense as ons
    for i in range(60):
        ons.save_config_revision(
            conn, "fw1", _CFG_XML.replace("allow lan", f"rule {i}"), keep=0)
    assert conn.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0] == 60


def test_config_keep_default_and_first_start_env_over_ops(clean_env):
    import sqlite3
    from patchbay.config import load_settings
    assert load_settings().config_keep == 50
    assert "config_keep" not in load_settings().configured
    c = sqlite3.connect(os.environ["PATCHBAY_DB"])
    c.execute("CREATE TABLE app_state (key TEXT PRIMARY KEY, value TEXT)")
    c.execute("INSERT INTO app_state VALUES ('cfg:PATCHBAY_CONFIG_KEEP', '200')")
    c.commit()
    c.close()
    s = load_settings()
    assert s.config_keep == 200 and "config_keep" in s.configured
    clean_env.setenv("PATCHBAY_CONFIG_KEEP", "75")
    assert load_settings().config_keep == 75


@pytest.mark.parametrize("bad", ["lots", "-3", "2.5"])
def test_config_keep_bad_value_falls_back_with_warning(clean_env, bad):
    from patchbay.config import load_settings
    clean_env.setenv("PATCHBAY_CONFIG_KEEP", bad)
    s = load_settings()
    assert s.config_keep == 50
    assert any(w.startswith("PATCHBAY_CONFIG_KEEP:") for w in s.parse_warnings)


class _OnsClientWithConfig(_OnsClient):
    """Adds a config.xml response on the backup endpoint."""
    def get(self, url, **kw):
        r = super().get(url, **kw)
        if "backup/download" in url:
            class C:
                status_code = 200
                text = _CFG_XML
                def raise_for_status(self_): pass
            return C()
        return r


def test_opnsense_collect_stores_config_revision(conn, clean_env, monkeypatch):
    from patchbay.collectors.opnsense import OpnsenseCollector
    monkeypatch.setattr(httpx, "Client", _OnsClientWithConfig)
    summary = OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert "new config revision" in summary
    row = conn.execute("SELECT * FROM config_revisions WHERE device='fw1'").fetchone()
    assert row is not None and "FAKEKEYB64" not in row["text"]
    # raw config.xml must never land in raw_payloads
    for r in conn.execute("SELECT payload FROM raw_payloads"):
        assert "FAKEKEYB64" not in r["payload"]


def test_opnsense_collect_applies_config_keep_setting(conn, clean_env, monkeypatch):
    from patchbay.collectors.opnsense import OpnsenseCollector
    monkeypatch.setattr(httpx, "Client", _OnsClientWithConfig)
    for i in range(3):
        conn.execute("INSERT INTO config_revisions (device, fetched_at, sha, text) "
                     "VALUES ('fw1', ?, ?, 'x')", (i, f"old{i}"))
    clean_env.setenv("PATCHBAY_CONFIG_KEEP", "2")
    s = _ons_settings(clean_env)
    assert s.config_keep == 2
    OpnsenseCollector().collect(s, conn)
    assert conn.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0] == 2


def test_prepare_config_redacts_bare_key_and_unknown_long_blobs():
    # an ACME account key ships under a bare <key>; unknown plugins invent
    # more names, so any long base64 run is redacted by shape too
    from patchbay.collectors.opnsense import prepare_config
    blob = "QUJD" * 100  # 400 chars of base64-looking content
    raw = _CFG_XML.replace(
        "<filter>",
        f"<acme><account><key>{blob}</key></account></acme>"
        f"<mystery><widget>{blob}</widget></mystery><filter>")
    text, _, _ = prepare_config(raw, b"test-key")
    assert blob not in text
    assert text.count("redacted:") >= 6
    assert "allow lan" in text          # short real content untouched


def test_unifi_temperature_stored_when_sensed(conn, clean_env, monkeypatch):
    """#40: general_temperature lands as a device fact — but only where
    has_temperature says the sensor is real, and only while the device is
    up (stale liveness is omitted, not written)."""
    from patchbay.collectors.unifi import UnifiCollector, _temperature
    monkeypatch.setattr(httpx, "Client", _UnifiClient)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    t = {r["name"]: r["temperature"] for r in conn.execute(
        "SELECT name, temperature FROM devices")}
    assert t["sw-access-01"] == 52.0
    assert t["ap-floor1"] is None            # has_temperature: false
    assert _temperature({"general_temperature": 47}) == 47.0
    assert _temperature({"general_temperature": "junk"}) is None


def test_unifi_down_device_temperature_not_written(conn, clean_env, monkeypatch):
    """A non-up device's cached reading is stale liveness — omitted, and the
    last good value stands (upsert drops None)."""
    from patchbay.collectors.unifi import UnifiCollector

    class DownSwitch(_UnifiClient):
        def get(self, url, **kw):
            class R:
                status_code = 200
                def raise_for_status(self_): pass
                def json(self_):
                    if "stat/device" in url:
                        # the controller still relays the cached reading
                        return {"data": [{**_USW, "state": 0}, _UAP]}
                    return {"data": []}
            return R()

    monkeypatch.setattr(httpx, "Client", _UnifiClient)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    monkeypatch.setattr(httpx, "Client", DownSwitch)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    row = conn.execute("SELECT status, temperature FROM devices "
                       "WHERE name='sw-access-01'").fetchone()
    assert row["status"] != "up"
    assert row["temperature"] == 52.0        # last good reading stands


def test_unifi_switch_port_rates_stored(conn, clean_env, monkeypatch):
    """rx_bytes-r / tx_bytes-r from port_table land as in_bps / out_bps and
    a rate_history row is written for connected ports."""
    from patchbay.collectors.unifi import UnifiCollector
    monkeypatch.setattr(httpx, "Client", _UnifiClient)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    iface = conn.execute(
        "SELECT i.in_bps, i.out_bps FROM interfaces i "
        "JOIN devices d ON d.id=i.device_id "
        "WHERE d.name='sw-access-01' AND i.name='Port 1'").fetchone()
    assert iface is not None
    assert iface["in_bps"] == 125000 * 8      # bytes/s → bps
    assert iface["out_bps"] == 62500 * 8
    hist = conn.execute(
        "SELECT count(*) FROM rate_history "
        "WHERE device='sw-access-01' AND interface='Port 1'").fetchone()[0]
    assert hist >= 1


def test_unifi_ap_uplink_rates_stored(conn, clean_env, monkeypatch):
    """An AP's uplink carries the same rx_bytes-r / tx_bytes-r as a switch
    port (#53): stored on its uplink interface, sampled into rate_history."""
    from patchbay.collectors.unifi import UnifiCollector
    monkeypatch.setattr(httpx, "Client", _UnifiClient)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    iface = conn.execute(
        "SELECT i.in_bps, i.out_bps FROM interfaces i "
        "JOIN devices d ON d.id=i.device_id "
        "WHERE d.name='ap-floor1' AND i.name='eth0'").fetchone()
    assert iface["in_bps"] == 50000 * 8
    assert iface["out_bps"] == 25000 * 8
    hist = conn.execute(
        "SELECT count(*) FROM rate_history "
        "WHERE device='ap-floor1' AND interface='eth0'").fetchone()[0]
    assert hist >= 1


def test_save_raw_strips_credential_fields(conn):
    """raw_payloads is a debugging aid, never a credential store: any key
    whose name smells like a secret has its value dropped before storage."""
    import json as _json
    pdb.save_raw(conn, source="librenms", endpoint="devices", payload=[{
        "hostname": "sw1.example.lan", "community": "s3cret",
        "authpass": "p", "cryptopass": "c", "authlevel": "authPriv",
        "port": 161, "uplink_remote_port": 3,
    }, {"x_authkey": "k", "guest_token": "t", "syslog_key": "s", "name": "ap1"}])
    stored = _json.loads(conn.execute(
        "SELECT payload FROM raw_payloads").fetchone()["payload"])
    a, b = stored
    assert a["hostname"] == "sw1.example.lan"      # useful fields survive
    assert a["port"] == 161 and a["uplink_remote_port"] == 3
    for k in ("community", "authpass", "cryptopass"):
        assert a[k] == "<stripped>", k
    for k in ("x_authkey", "guest_token", "syslog_key"):
        assert b[k] == "<stripped>", k


def test_prepare_config_matches_secret_tags_as_substrings(conn):
    """Exact-tag matching let <rocommunity>, <sharedsecret>, <otp_seed>, and
    <varusersfreeradiuspassword> through — plugin tags merely *contain* the
    secret keyword. Innocent elements still survive."""
    from patchbay.collectors.opnsense import prepare_config
    raw = ("<opnsense><otp_seed>GEZDGNBVGY3TQOJQ</otp_seed>"
           "<rocommunity>notpublic</rocommunity>"
           "<sharedsecret>radiuspw</sharedsecret>"
           "<varusersfreeradiuspassword>frp</varusersfreeradiuspassword>"
           "<descr>allow lan</descr><hostname>fw1</hostname></opnsense>")
    text, _, _ = prepare_config(raw)
    for secret in ("GEZDGNBVGY3TQOJQ", "notpublic", "radiuspw", "frp"):
        assert secret not in text, secret
    assert "allow lan" in text and "fw1" in text


def test_prepare_config_redacts_mixed_case_pw_cdata_and_attributes():
    """#93: the IPsec PSK model stores its secret as <Key>, the LDAP server
    its bind password as <ldap_bindpw>; tag matching ignored case and had no
    `pw`. CDATA-wrapped values and secret elements with attributes leaked
    too. Ordinary elements next to them stay intact."""
    from patchbay.collectors.opnsense import prepare_config
    raw = ("<opnsense><IPsec><preSharedKeys>"
           '<preSharedKey uuid="0000-fake"><ident>peer.example</ident>'
           "<Key>FAKE-psk-value</Key><keyType>PSK</keyType></preSharedKey>"
           "</preSharedKeys></IPsec>"
           "<authserver><name>dir</name><host>192.0.2.10</host>"
           "<ldap_bindpw>FAKE-bind-pw</ldap_bindpw></authserver>"
           "<user><password><![CDATA[FAKE-<cdata>-pw]]></password></user>"
           '<cert><privkey type="rsa">FAKE-attr-key</privkey></cert>'
           "<wg><PSK>FAKE-upper-psk</PSK></wg>"
           "<openvpn><tls>FAKE-static-key</tls></openvpn>"
           "<x><widget>-----BEGIN EC PRIVATE KEY-----\nFAKEPEM\n"
           "-----END EC PRIVATE KEY-----</widget></x>"
           "<descr>allow lan</descr><hostname>fw1</hostname>"
           "<interface>lan</interface><Enabled>1</Enabled></opnsense>")
    text, _, _ = prepare_config(raw, b"test-key")
    for secret in ("FAKE-psk-value", "FAKE-bind-pw", "FAKE-<cdata>-pw",
                   "FAKE-attr-key", "FAKE-upper-psk", "FAKE-static-key",
                   "FAKEPEM"):
        assert secret not in text, secret
    assert '<privkey type="rsa">redacted:' in text   # attributes kept
    assert "<Key>redacted:" in text                   # tag case kept
    for keep in ("<ident>peer.example</ident>", "<host>192.0.2.10</host>",
                 "<descr>allow lan</descr>", "<hostname>fw1</hostname>",
                 "<interface>lan</interface>", "<Enabled>1</Enabled>",
                 "<name>dir</name>"):
        assert keep in text, keep


def test_prepare_config_is_idempotent():
    """Stored history is re-redacted under newer rules (#93): a second pass
    must leave every existing stamp where it is, or old revisions would diff
    against new ones on stamps alone."""
    from patchbay.collectors.opnsense import prepare_config
    raw = _CFG_XML.replace("<filter>", "<Key>FAKE-psk</Key><filter>")
    once, _, _ = prepare_config(raw, b"test-key")
    twice, _, _ = prepare_config(once, b"test-key")
    assert once == twice


def test_stored_stamps_are_keyed_per_install(conn):
    """A stamp is a guessing oracle for a low-entropy secret; keyed with a
    per-install secret, one read off /configs can't be tested offline."""
    import hashlib
    from patchbay.collectors.opnsense import save_config_revision
    save_config_revision(conn, "fw1", "<a><Key>FAKE-psk</Key></a>")
    text = conn.execute("SELECT text FROM config_revisions").fetchone()[0]
    unkeyed = hashlib.sha256(b"FAKE-psk").hexdigest()[:8]
    assert "<Key>redacted:" in text and unkeyed not in text
    assert len(pdb.redaction_key(conn)) == 64
    assert pdb.redaction_key(conn) == pdb.redaction_key(conn)   # stable


# a revision as the pre-#93 rules stored it: unkeyed stamps
# (sha256(content)[:8]), the IPsec PSK under <Key> in plain text
_PRE93_RAW = ("<opnsense><cert><prv>FAKEKEYB64</prv></cert>"
              "<Key>FAKE-psk</Key>"
              "<filter><rule><descr>{rule}</descr></rule></filter></opnsense>")


def _pre93_revision(conn, rule, fetched_at):
    import hashlib
    h = hashlib.sha256(b"FAKEKEYB64").hexdigest()[:8]
    text = _PRE93_RAW.format(rule=rule).replace("FAKEKEYB64", "redacted:" + h)
    conn.execute("INSERT INTO config_revisions (device, fetched_at, sha, text) "
                 "VALUES ('fw1', ?, ?, ?)",
                 (fetched_at, hashlib.sha256(text.encode()).hexdigest(), text))
    conn.execute("DELETE FROM app_state WHERE key = ?", (pdb.REDACTION_STATE,))
    return text


def test_init_reredacts_stored_revisions_once(conn):
    """#93: revisions stored under the old rules still held the IPsec PSK.
    db.init re-redacts them once: the secret leaves, the old stamps are
    keyed in place, sha is recomputed, and the version is recorded."""
    import hashlib
    from patchbay import redact
    old = _pre93_revision(conn, "allow lan", 1.0)
    assert "FAKE-psk" in old

    pdb.init(conn)
    text, sha = conn.execute("SELECT text, sha FROM config_revisions").fetchone()
    assert "FAKE-psk" not in text and "<Key>redacted:" in text
    assert redact.STAMP_RE.search(old).group(0) not in text   # stamp keyed
    assert sha == hashlib.sha256(text.encode()).hexdigest()
    assert pdb.get_state(conn, pdb.REDACTION_STATE) == str(redact.REDACTION_VERSION)

    # recorded: a later init leaves even an unredacted row alone
    conn.execute("UPDATE config_revisions SET text = '<Key>FAKE-later</Key>'")
    pdb.init(conn)
    assert conn.execute("SELECT text FROM config_revisions").fetchone()[0] \
        == "<Key>FAKE-later</Key>"


def test_init_reredacts_history_stored_under_the_previous_rules(conn):
    """A database recorded at version 2 holds keyed stamps and secrets the
    version 2 rules missed. db.init redacts those under the current rules,
    leaves the keyed stamps as they are (rekeying twice would make every
    secret look rotated next poll), and the next poll of the same config
    adds no revision."""
    from patchbay import redact
    from patchbay.collectors.opnsense import save_config_revision
    raw = ("<opnsense><Key>FAKE-psk</Key>"
           "<dns_example_api>0123456789abcdef0123456789abcdef</dns_example_api>"
           "</opnsense>")
    save_config_revision(conn, "fw1", raw)
    stamped = redact.stamp("FAKE-psk", pdb.redaction_key(conn))
    v2 = f"<opnsense><Key>{stamped}</Key>" + raw[len("<opnsense><Key>FAKE-psk</Key>"):]
    conn.execute("UPDATE config_revisions SET text = ?, sha = 'v2'", (v2,))
    pdb.set_state(conn, pdb.REDACTION_STATE, "2")

    pdb.init(conn)
    text = conn.execute("SELECT text FROM config_revisions").fetchone()[0]
    assert "0123456789abcdef" not in text and f"<Key>{stamped}</Key>" in text
    assert pdb.get_state(conn, pdb.REDACTION_STATE) == str(redact.REDACTION_VERSION)
    assert save_config_revision(conn, "fw1", raw) is False


def test_reredacted_history_matches_the_next_poll(conn):
    """The re-redacted latest revision must equal what the next poll of the
    same config stores, or every upgrade would add a spurious revision; and
    two old revisions of an unchanged key still share its stamp."""
    from patchbay.collectors.opnsense import save_config_revision
    _pre93_revision(conn, "allow lan2", 1.0)
    _pre93_revision(conn, "allow lan", 2.0)
    pdb.init(conn)
    texts = [r[0] for r in conn.execute(
        "SELECT text FROM config_revisions ORDER BY fetched_at")]
    for tag in ("prv", "Key"):
        a, b = (re.search(f"<{tag}>(redacted:\\w+)</{tag}>", t).group(1)
                for t in texts)
        assert a == b, tag
    assert save_config_revision(conn, "fw1", _PRE93_RAW.format(rule="allow lan")) is False
    assert conn.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0] == 2


def _expected_prv_stamp(conn):
    """What the <prv> stamp must read after exactly one rekey."""
    import hashlib
    from patchbay import redact
    legacy = hashlib.sha256(b"FAKEKEYB64").hexdigest()[:8]
    return "<prv>redacted:" + redact.rekey(legacy, pdb.redaction_key(conn)) + "</prv>"


def test_reredaction_skips_and_logs_a_row_it_cannot_redact(conn, monkeypatch, caplog):
    """One bad row must not fail every init forever: it is logged and left
    as stored, the rest are rewritten, and the version is recorded."""
    from patchbay import redact
    _pre93_revision(conn, "allow lan2", 1.0)
    _pre93_revision(conn, "allow lan", 2.0)
    conn.commit()
    real, calls = redact.redact_xml, []

    def flaky(text, key=None):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return real(text, key)

    monkeypatch.setattr(redact, "redact_xml", flaky)
    pdb.init(conn)
    texts = [r[0] for r in conn.execute("SELECT text FROM config_revisions ORDER BY id")]
    assert "FAKE-psk" in texts[0] and "FAKE-psk" not in texts[1]
    assert "could not be re-redacted" in caplog.text
    assert pdb.get_state(conn, pdb.REDACTION_STATE) == str(redact.REDACTION_VERSION)


def test_reredaction_is_one_transaction(conn, monkeypatch):
    """A failure after the rows are rewritten (recording the version) leaves
    every row as it was, so the next init retries the whole rewrite."""
    _pre93_revision(conn, "allow lan", 1.0)
    conn.commit()
    real = pdb.set_state

    def boom(c, key, value):
        if key == pdb.REDACTION_STATE:
            raise RuntimeError("boom")
        return real(c, key, value)

    monkeypatch.setattr(pdb, "set_state", boom)
    with pytest.raises(RuntimeError):
        pdb.init(conn)
    assert "FAKE-psk" in conn.execute("SELECT text FROM config_revisions").fetchone()[0]
    assert pdb.get_state(conn, pdb.REDACTION_STATE) is None
    monkeypatch.setattr(pdb, "set_state", real)
    pdb.init(conn)                                   # retried, once
    assert _expected_prv_stamp(conn) in conn.execute(
        "SELECT text FROM config_revisions").fetchone()[0]


def test_corrupt_redaction_version_redacts_but_never_rekeys(conn):
    """An unreadable version can't be trusted to mean "old": rekeying an
    already keyed stamp would make every secret look rotated next poll."""
    from patchbay import redact
    old = _pre93_revision(conn, "allow lan", 1.0)
    pdb.set_state(conn, pdb.REDACTION_STATE, "garbage")
    pdb.init(conn)
    text = conn.execute("SELECT text FROM config_revisions").fetchone()[0]
    assert "FAKE-psk" not in text                                 # redacted
    assert redact.STAMP_RE.search(old).group(0) in text           # not rekeyed
    assert pdb.get_state(conn, pdb.REDACTION_STATE) == str(redact.REDACTION_VERSION)


def test_concurrent_inits_rekey_exactly_once(tmp_path, monkeypatch):
    """Every request runs db.init, and so does the poller. Two that both
    read the old version before either commits must not both rekey: the
    second re-reads it under the write lock and stands down."""
    import sqlite3
    import threading
    import time
    from patchbay import redact
    path = str(tmp_path / "race.db")
    with pdb.connect(path) as c:
        pdb.init(c)
        _pre93_revision(c, "allow lan", 1.0)
    real = redact.redact_xml

    def slow(text, key=None):           # widen the window between the
        time.sleep(0.2)                 # version check and the commit
        return real(text, key)

    monkeypatch.setattr(redact, "redact_xml", slow)
    # timed: a thread that never arrives or never finishes fails the test
    # instead of hanging the suite
    barrier, errors = threading.Barrier(2, timeout=5), []

    def run():
        try:
            c = sqlite3.connect(path, timeout=10)
            barrier.wait()
            pdb.init(c)
            c.close()
        except Exception as e:  # surfaced below; a thread can't fail the test
            errors.append(e)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
        assert not t.is_alive(), "a migration is still running"
    assert not errors
    with pdb.connect(path) as c:
        assert _expected_prv_stamp(c) in c.execute(
            "SELECT text FROM config_revisions").fetchone()[0]


def test_pfsense_failed_calls_keep_last_good_rows(conn, clean_env, monkeypatch):
    """A 403/empty response is degraded visibility, not an empty network:
    gateways and port_vlans from the last good poll must survive it."""
    from patchbay.collectors.pfsense import PfsenseCollector

    monkeypatch.setattr(httpx, "Client", PfClient)
    s = _pf_settings(clean_env)
    PfsenseCollector().collect(s, conn)
    assert conn.execute("SELECT COUNT(*) FROM gateways WHERE source='pfsense'"
                        ).fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM port_vlans WHERE device='fw2'"
                        ).fetchone()[0] == 1
    monkeypatch.setattr(PfClient, "fail_gateways", True)
    monkeypatch.setattr(PfClient, "interfaces", [])   # 200 with empty body
    PfsenseCollector().collect(s, conn)
    assert conn.execute("SELECT COUNT(*) FROM gateways WHERE source='pfsense'"
                        ).fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM port_vlans WHERE device='fw2'"
                        ).fetchone()[0] == 1


def test_phpipam_empty_listing_keeps_address_book(conn, clean_env, monkeypatch):
    """subnets/ answering 404 (phpIPAM's 'no results') must not commit an
    empty address book — the fetch-before-delete guard's other half."""
    from patchbay.collectors.phpipam import PhpIpamCollector
    from patchbay.config import load_settings

    conn.execute("INSERT INTO ipam_addresses (ip, hostname) VALUES ('192.0.2.9', 'old')")
    clean_env.setenv("IPAM_URL", "https://ipam.example/api")
    clean_env.setenv("IPAM_APP_ID", "app")
    clean_env.setenv("IPAM_TOKEN", "t")

    class EmptyClient(FlakyClient):
        def get(self, url, **kw):
            if url.endswith("vlan/"):
                return FakeResponse([])
            if url.endswith("subnets/"):
                r = FakeResponse([])
                r.status_code = 404
                return r
            raise AssertionError("unexpected call")

    monkeypatch.setattr(httpx, "Client", EmptyClient)
    summary = PhpIpamCollector().collect(load_settings(), conn)
    assert "kept previous" in summary
    rows = [r["ip"] for r in conn.execute("SELECT ip FROM ipam_addresses")]
    assert rows == ["192.0.2.9"]


def test_phpipam_prunes_deleted_vlans_but_not_claimed_ones(conn, clean_env, monkeypatch):
    """A VLAN deleted from IPAM leaves the model — unless a device still
    claims it, in which case it just loses its IPAM documentation. An
    empty listing prunes nothing."""
    from patchbay.collectors.phpipam import PhpIpamCollector
    from patchbay.config import load_settings

    for vid in (10, 2001, 24):
        conn.execute("INSERT INTO vlans (vid, name, source) VALUES (?, 'x', 'phpipam')",
                     (vid,))
    conn.execute("INSERT INTO port_vlans VALUES ('sw1', '1/0/1', 24, 1, 'config')")
    clean_env.setenv("IPAM_URL", "https://ipam.example/api")
    clean_env.setenv("IPAM_APP_ID", "app")
    clean_env.setenv("IPAM_TOKEN", "t")

    class VlanClient(FlakyClient):
        listing = [{"number": "10", "name": "keep", "vlanId": "1"}]

        def get(self, url, **kw):
            if url.endswith("vlan/"):
                return FakeResponse(self.listing)
            if url.endswith("subnets/"):
                return FakeResponse([{"subnet": "192.0.2.0", "mask": "24",
                                      "id": 1, "sectionId": 1}])
            if "subnets/1/" in url:
                return FakeResponse([])
            raise AssertionError(url)

    monkeypatch.setattr(httpx, "Client", VlanClient)
    PhpIpamCollector().collect(load_settings(), conn)
    left = {r[0] for r in conn.execute("SELECT vid FROM vlans")}
    assert left == {10, 24}                 # 2001 pruned; claimed 24 survives

    monkeypatch.setattr(VlanClient, "listing", [])
    PhpIpamCollector().collect(load_settings(), conn)
    assert {r[0] for r in conn.execute("SELECT vid FROM vlans")} == {10, 24}


# --- audit round 4 (#41): liveness gates and pruning -------------------------

import sys
import types

_ns = types.SimpleNamespace


class _VEthCard:
    """Stands in for vim.vm.device.VirtualEthernetCard."""

    def __init__(self, mac, portgroup):
        self.macAddress = mac
        self.backing = _ns(deviceName=portgroup)
        self.deviceInfo = _ns(label="Network adapter 1")
        self.connectable = _ns(connected=True)


def _vs_host(name, state="connected", portgroups=(), pnic=(), vnic=(), hints=()):
    hints = list(hints)
    return _ns(
        name=name,
        runtime=_ns(connectionState=state),
        hardware=_ns(systemInfo=_ns(vendor="ACME", model="Rack1"),
                     cpuInfo=_ns(numCpuCores=8), memorySize=32 * 2 ** 30),
        config=_ns(
            product=_ns(version="8.0.2"),
            network=_ns(
                vnic=list(vnic), pnic=list(pnic),
                portgroup=[_ns(spec=_ns(name=pg, vlanId=vid))
                           for pg, vid in portgroups]),
        ),
        configManager=_ns(networkSystem=_ns(QueryNetworkHint=lambda: hints)),
    )


def _vs_vm(name, host, power="poweredOn", nics=()):
    return _ns(
        name=name,
        runtime=_ns(host=host, powerState=power),
        guest=_ns(ipAddress=None),
        config=_ns(template=False, guestFullName="FreeBSD 14",
                   hardware=_ns(device=list(nics))),
    )


def _vs_pnic(device, mac, speed_mb=None):
    """A host physical NIC; speed_mb None is a link that's down."""
    return _ns(device=device, mac=mac,
               linkSpeed=_ns(speedMb=speed_mb) if speed_mb else None)


def _vs_vmk(device, mac, ip, portgroup=None, dvpg=None):
    """A vmkernel port on a standard port group or a dvPortgroup key."""
    return _ns(device=device, portgroup=portgroup, spec=_ns(
        mac=mac, ip=_ns(ipAddress=ip),
        distributedVirtualPort=_ns(portgroupKey=dvpg) if dvpg else None))


def _vs_cdp(pnic, switch, port):
    return _ns(device=pnic, lldpInfo=None,
               connectedSwitchPort=_ns(devId=switch, portId=port))


def _vs_lldp(pnic, port, chassis, system_name=None):
    params = [_ns(key="System Name", value=system_name)] if system_name else []
    return _ns(device=pnic, connectedSwitchPort=None,
               lldpInfo=_ns(chassisId=chassis, portId=port, parameter=params))


def _vs_stub(monkeypatch, hosts, vms, dvpgs=()):
    """Install fake pyVim/pyVmomi modules serving the given inventory."""
    class _Vim:
        HostSystem = type("HostSystem", (), {})
        VirtualMachine = type("VirtualMachine", (), {})
        dvs = _ns(DistributedVirtualPortgroup=type("DVPG", (), {}))
        vm = _ns(device=_ns(VirtualEthernetCard=_VEthCard))

    def create_view(_root, kinds, _recurse):
        if kinds[0] is _Vim.HostSystem:
            return _ns(view=hosts)
        if kinds[0] is _Vim.VirtualMachine:
            return _ns(view=vms)
        return _ns(view=list(dvpgs))

    content = _ns(viewManager=_ns(CreateContainerView=create_view))
    content.rootFolder = None
    content.sessionManager = _ns(Login=lambda *a: None, Logout=lambda: None)
    _Vim.ServiceInstance = lambda name, stub: _ns(RetrieveContent=lambda: content)
    pyvim_connect = types.ModuleType("pyVim.connect")
    pyvim_connect.SmartStubAdapter = lambda **kw: _ns(DropConnections=lambda: None)
    pyvim = types.ModuleType("pyVim")
    pyvim.connect = pyvim_connect
    pyvmomi = types.ModuleType("pyVmomi")
    pyvmomi.vim = _Vim
    monkeypatch.setitem(sys.modules, "pyVim", pyvim)
    monkeypatch.setitem(sys.modules, "pyVim.connect", pyvim_connect)
    monkeypatch.setitem(sys.modules, "pyVmomi", pyvmomi)


def _vs_settings(clean_env):
    from patchbay.config import load_settings
    clean_env.setenv("VSPHERE_HOST", "vcenter.example.net")
    clean_env.setenv("VSPHERE_USER", "u")
    clean_env.setenv("VSPHERE_PASS", "p")
    return load_settings()


def test_vsphere_vm_status_gated_on_host_liveness(conn, clean_env, monkeypatch):
    """A notResponding host's VM powerState is a cached value: writing it with
    a fresh last_seen would let the merge prefer it over the device's own
    collector. Placement still lands (identity); status stays no-opinion."""
    from patchbay.collectors.vsphere import VsphereCollector
    pdb.upsert_device(conn, name="fw1", source="opnsense", role="firewall",
                      status="up")
    hyp_ok = _vs_host("hyp1")
    hyp_stale = _vs_host("hyp2", state="notResponding")
    vms = [_vs_vm("vm-live", hyp_ok, power="poweredOff"),
           _vs_vm("vm-cached", hyp_stale, power="poweredOff"),
           _vs_vm("fw1", hyp_stale, power="poweredOff")]
    _vs_stub(monkeypatch, [hyp_ok, hyp_stale], vms)
    VsphereCollector().collect(_vs_settings(clean_env), conn)
    st = {r["name"]: r["status"]
          for r in conn.execute("SELECT name, status FROM devices")}
    assert st["vm-live"] == "down"      # live host: powerState is the truth
    assert st["vm-cached"] is None      # cached report: no opinion written
    assert st["fw1"] == "up"            # own collector's status survives
    assert conn.execute("SELECT parent FROM devices WHERE name='fw1'"
                        ).fetchone()[0] == "hyp2"


def test_vsphere_vnic_vlans_refresh_replaces_stale_rows(conn, clean_env, monkeypatch):
    """vnic_vlans was upsert-only: a deleted VM's MAC (or a port group moved
    to untagged) lingered forever and kept re-emitting phantom port_vlans.
    Refresh-by-replace, scoped to this collector's rows."""
    from patchbay.collectors.vsphere import VsphereCollector
    conn.execute("INSERT INTO vnic_vlans (mac, vid, portgroup, source) VALUES "
                 "('02:00:00:00:0f:01', 99, 'PG99', 'vsphere')")
    conn.execute("INSERT INTO vnic_vlans (mac, vid, portgroup, source) VALUES "
                 "('02:00:00:00:0f:02', 12, 'other', 'not-vsphere')")
    hyp = _vs_host("hyp1", portgroups=[("PG13", 13)])
    vm = _vs_vm("vm-a", hyp, nics=[_VEthCard("02:00:00:00:0f:03", "PG13")])
    _vs_stub(monkeypatch, [hyp], [vm])
    VsphereCollector().collect(_vs_settings(clean_env), conn)
    rows = {r["mac"]: (r["vid"], r["source"])
            for r in conn.execute("SELECT * FROM vnic_vlans")}
    assert "02:00:00:00:0f:01" not in rows          # stale own row pruned
    assert rows["02:00:00:00:0f:02"] == (12, "not-vsphere")  # foreign row kept
    assert rows["02:00:00:00:0f:03"] == (13, "vsphere")


class _UnifiDownSwitch(_UnifiClient):
    """Same fixture devices, but the switch is reported down (cached
    port_table) and the AP heartbeat-missed."""

    def get(self, url, **kw):
        class R:
            status_code = 200
            def raise_for_status(self_): pass
            def json(self_):
                if "stat/device" in url:
                    return {"data": [dict(_USW, state=0), dict(_UAP, state=6)]}
                return {"data": []}
        return R()


def test_unifi_down_device_port_liveness_omitted(conn, clean_env, monkeypatch):
    """A non-up device's port_table is the controller's cache: oper/admin/
    speed must not overwrite the last good values (omitted means no opinion,
    same stance as vCenter's disconnected hosts)."""
    from patchbay.collectors.unifi import UnifiCollector
    monkeypatch.setattr(httpx, "Client", _UnifiClient)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    monkeypatch.setattr(httpx, "Client", _UnifiDownSwitch)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    sw = conn.execute("SELECT status FROM devices WHERE name='sw-access-01'"
                      ).fetchone()
    assert sw["status"] == "down"           # device liveness IS the report
    port = conn.execute(
        "SELECT i.oper_status, i.speed_bps, i.in_bps FROM interfaces i "
        "JOIN devices d ON d.id=i.device_id "
        "WHERE d.name='sw-access-01' AND i.name='Port 1'").fetchone()
    assert port["oper_status"] == "up"      # last good value stands
    assert port["speed_bps"] == 1_000_000_000
    assert port["in_bps"] is None         # rates are liveness too (#53): none now (#561)
    ap = conn.execute(
        "SELECT i.oper_status, i.mac, i.in_bps FROM interfaces i "
        "JOIN devices d ON d.id=i.device_id "
        "WHERE d.name='ap-floor1' AND i.name='eth0'").fetchone()
    assert ap["oper_status"] == "up"        # cached uplink state not written
    assert ap["in_bps"] is None           # nor its cached rate (#561)
    assert ap["mac"] == "02:00:00:00:03:01"  # identity still lands


class _UnifiNoDevices(_UnifiClient):
    def get(self, url, **kw):
        class R:
            status_code = 200
            def raise_for_status(self_): pass
            def json(self_): return {"data": []}
        return R()


def test_unifi_retires_devices_the_controller_forgot(conn, clean_env, monkeypatch):
    """An AP removed from the controller must leave the model; rows owned by
    other collectors (and non-ap/switch roles) are not unifi's to retire.
    An empty listing never prunes."""
    from patchbay.collectors.unifi import UnifiCollector
    pdb.upsert_device(conn, name="ap-old", source="unifi", role="ap")
    pdb.upsert_device(conn, name="ap-lnms", source="librenms", role="ap")
    monkeypatch.setattr(httpx, "Client", _UnifiClient)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    names = {r[0] for r in conn.execute("SELECT name FROM devices")}
    assert "ap-old" not in names
    assert {"ap-lnms", "sw-access-01", "ap-floor1"} <= names

    pdb.upsert_device(conn, name="ap-old", source="unifi", role="ap")
    monkeypatch.setattr(httpx, "Client", _UnifiNoDevices)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    assert conn.execute("SELECT COUNT(*) FROM devices WHERE name='ap-old'"
                        ).fetchone()[0] == 1


def test_unifi_retires_only_access_points_and_switches(conn, clean_env, monkeypatch):
    """The controller lists nothing else, so its silence says nothing about
    another device of its own."""
    from patchbay.collectors.unifi import UnifiCollector
    pdb.upsert_device(conn, name="gw1", source="unifi", role="router")
    monkeypatch.setattr(httpx, "Client", _UnifiClient)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    assert conn.execute("SELECT 1 FROM devices WHERE name = 'gw1'").fetchone()


class _LnmsFqdnClient(_LnmsClient):
    """ap1 plus a device LibreNMS names by FQDN."""

    def get(self, url, **kw):
        class R:
            status_code = 200
            def raise_for_status(self_): pass
            def json(self_):
                if url.endswith("/devices"):
                    return {"devices": [
                        {"device_id": 1, "sysName": "ap1",
                         "hardware": "UAP-AC-Pro-Gen2", "os": "unifi",
                         "status": 1, "disabled": 0, "serial": None,
                         "ip": "192.0.2.20", "overwrite_ip": None},
                        {"device_id": 2, "sysName": "core-sw1.example.net",
                         "hardware": "M4300", "os": "netgear",
                         "status": 1, "disabled": 0, "serial": None,
                         "ip": "192.0.2.21", "overwrite_ip": None}]}
                if "/ports" in url:
                    return {"ports": []}
                return {"links": [], "vlans": [], "ports_fdb": []}
        return R()


def test_librenms_retires_removed_devices(conn, clean_env, monkeypatch):
    """A device deleted from LibreNMS leaves the model. Post-normalize rows
    hold canonical (short) names while the listing may say FQDN — both forms
    must match. Other collectors' rows are untouched."""
    from patchbay.collectors.librenms import LibreNmsCollector
    pdb.upsert_device(conn, name="gone-sw", source="librenms", role="switch")
    pdb.upsert_device(conn, name="core-sw1", source="librenms", role="switch")
    pdb.upsert_device(conn, name="fw1", source="opnsense", role="firewall")
    monkeypatch.setattr(httpx, "Client", _LnmsFqdnClient)
    LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    names = {r[0] for r in conn.execute("SELECT name FROM devices")}
    assert "gone-sw" not in names
    assert {"core-sw1", "fw1", "ap1"} <= names


class _LnmsHearsGoneClient(_LnmsFqdnClient):
    """core-sw1 still hears gone-sw over LLDP on its port 1/0/9."""

    def get(self, url, **kw):
        r = super().get(url, **kw)
        if url.endswith("resources/links"):
            r.json = lambda: {"links": [{
                "local_device_id": 2, "local_port_name": "1/0/9",
                "remote_hostname": "gone-sw", "remote_port_name": "p9"}]}
        return r


def _link_rows(conn):
    return sorted(tuple(r) for r in conn.execute(
        "SELECT a_device, a_interface, b_device, b_interface, source FROM links"))


@pytest.mark.parametrize("client, heard", [(_LnmsFqdnClient, False),
                                           (_LnmsHearsGoneClient, True)])
def test_librenms_retiring_a_device_takes_its_link_rows(
        conn, clean_env, monkeypatch, client, heard):
    """#549: a device removed from the engine (Settings > Devices remove)
    takes its discovered link rows along, even one whose far end is a
    powered-off host, so it can't claim the port against a declared cable.
    A declared row stays, and so does a row that a live switch still
    reports in the same poll."""
    from patchbay.collectors.librenms import LibreNmsCollector
    pdb.upsert_device(conn, name="gone-sw", source="librenms", role="switch")
    pdb.upsert_device(conn, name="core-sw1", source="librenms", role="switch")
    pdb.upsert_device(conn, name="host1", source="vsphere", role="hypervisor",
                      status="notresponding")
    for a, ai, b, bi, src in (("gone-sw", "p1", "host1", "nic0", "lldp"),
                              ("gone-sw", "p2", "host1", "nic1", "declared"),
                              ("core-sw1", "1/0/1", "host1", "nic2", "lldp")):
        pdb.upsert_link(conn, a_device=a, a_interface=ai, b_device=b,
                        b_interface=bi, source=src)
    conn.execute("UPDATE links SET last_seen = last_seen - 86400")
    monkeypatch.setattr(httpx, "Client", client)
    LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    assert "gone-sw" not in get_names(conn)
    expected = [("core-sw1", "1/0/1", "host1", "nic2", "lldp"),
                ("gone-sw", "p2", "host1", "nic1", "declared")]
    if heard:
        # under LibreNMS's spelling until normalize folds it
        expected.append(("core-sw1.example.net", "1/0/9", "gone-sw", "p9", "lldp"))
    assert _link_rows(conn) == sorted(expected)


def test_unifi_retiring_a_device_takes_its_link_rows(conn, clean_env, monkeypatch):
    """#549: an AP the controller forgot takes its uplink row along."""
    from patchbay.collectors.unifi import UnifiCollector
    pdb.upsert_device(conn, name="ap-old", source="unifi", role="ap")
    pdb.upsert_link(conn, a_device="ap-old", a_interface="uplink",
                    b_device="sw-access-01", b_interface="Port 7", source="unifi")
    monkeypatch.setattr(httpx, "Client", _UnifiClient)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    assert "ap-old" not in get_names(conn)
    assert not any("ap-old" in (a, b) for a, _, b, _, _ in _link_rows(conn))
    assert _link_rows(conn), "the controller's live uplinks are still written"


class _LnmsVlanClient(_LnmsClient):
    vlans = [{"device_id": 1, "vlan_vlan": 22, "vlan_name": "lab"}]

    def get(self, url, **kw):
        outer = self

        class R:
            status_code = 200
            def raise_for_status(self_): pass
            def json(self_):
                if url.endswith("/devices"):
                    return {"devices": [{"device_id": 1, "sysName": "ap1",
                                         "hardware": None, "os": "unifi",
                                         "status": 1, "disabled": 0,
                                         "serial": None, "ip": "192.0.2.20",
                                         "overwrite_ip": None}]}
                if "/ports" in url:
                    return {"ports": []}
                if url.endswith("resources/vlans"):
                    return {"vlans": outer.vlans}
                return {"links": [], "vlans": [], "ports_fdb": []}
        return R()


def test_librenms_vlan_prune_claim_aware(conn, clean_env, monkeypatch):
    """A VLAN Q-BRIDGE stops reporting is pruned — but only librenms's own
    rows, never one a device still claims, and never on an empty listing."""
    from patchbay.collectors.librenms import LibreNmsCollector
    now = pdb.now()
    conn.executemany(
        "INSERT INTO vlans (vid, name, source, last_seen) VALUES (?, ?, ?, ?)",
        [(30, "stale", "librenms", now), (31, "claimed", "librenms", now),
         (40, "foreign", "oxidized", now)])
    conn.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                 "VALUES ('sw9', 'ethernet1/1/1', 31, 1, 'oxidized')")
    monkeypatch.setattr(httpx, "Client", _LnmsVlanClient)
    LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    left = {r[0] for r in conn.execute("SELECT vid FROM vlans")}
    assert left == {22, 31, 40}             # 30 pruned; claimed + foreign kept

    conn.execute("INSERT INTO vlans (vid, name, source, last_seen) "
                 "VALUES (30, 'stale', 'librenms', ?)", (now,))
    monkeypatch.setattr(_LnmsVlanClient, "vlans", [])
    LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    assert 30 in {r[0] for r in conn.execute("SELECT vid FROM vlans")}


class _LnmsFdbClient(_LnmsClient):
    """One switch with one port; the MAC table lists a MAC learned on it in
    two VLANs (by LibreNMS's internal vlan id) and once with no VLAN."""

    def get(self, url, **kw):
        class R:
            status_code = 200
            def raise_for_status(self_): pass
            def json(self_):
                if url.endswith("/devices"):
                    return {"devices": [{"device_id": 1, "sysName": "sw1",
                                         "hardware": "M4300", "os": "netgear",
                                         "status": 1, "disabled": 0,
                                         "serial": None, "ip": "192.0.2.21",
                                         "overwrite_ip": None}]}
                if "/ports" in url:
                    return {"ports": [{"port_id": 75, "ifName": "1/0/11",
                                       "ifIndex": 11, "ifAdminStatus": "up",
                                       "ifOperStatus": "up", "ifSpeed": 10000000000,
                                       "ifPhysAddress": None, "ifAlias": ""}]}
                if url.endswith("resources/vlans"):
                    return {"vlans": [{"device_id": 1, "vlan_id": 6, "vlan_vlan": 24},
                                      {"device_id": 1, "vlan_id": 7, "vlan_vlan": 73}]}
                if url.endswith("resources/fdb"):
                    return {"ports_fdb": [
                        {"port_id": 75, "mac_address": "00005e005373", "vlan_id": 6},
                        {"port_id": 75, "mac_address": "00005e005373", "vlan_id": 7},
                        {"port_id": 75, "mac_address": "00005e005374", "vlan_id": 0}]}
                return {"links": [], "vlans": [], "ports_fdb": []}
        return R()


def test_librenms_fdb_keeps_the_learned_vlan(conn, clean_env, monkeypatch):
    """A MAC learned on a trunk is one row per VLAN LibreNMS reports it in,
    mapped from LibreNMS's internal vlan id to the VLAN number; an entry
    with no VLAN lands as 0 = not reported."""
    from patchbay.collectors.librenms import LibreNmsCollector
    monkeypatch.setattr(httpx, "Client", _LnmsFdbClient)
    LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    rows = sorted((r["mac"], r["vlan"]) for r in conn.execute(
        "SELECT mac, vlan FROM fdb WHERE device = 'sw1' AND interface = '1/0/11'"))
    assert rows == [("00:00:5e:00:53:73", 24), ("00:00:5e:00:53:73", 73),
                    ("00:00:5e:00:53:74", 0)]


def _lnms_fdb_rows(conn, clean_env, monkeypatch, entries):
    """Collect `entries` as LibreNMS's MAC tables, for three switches with
    ports 11, 21, and 31, each 1/0/1; the rows as (device, MAC's last
    octet, VLAN)."""
    routes = _lnms_three_switches(
        (200, {"status": "ok", "ports": [_lnms_port(21, "1/0/1")]}))
    routes["resources/vlans"] = (200, {"status": "ok", "vlans": [
        {"device_id": 1, "vlan_id": 6, "vlan_vlan": 24},
        {"device_id": 2, "vlan_id": 8, "vlan_vlan": 24}]})
    routes["resources/fdb"] = (200, {"status": "ok", "ports_fdb": entries})
    _lnms_collect(conn, clean_env, monkeypatch, routes)
    return sorted((r["device"], r["mac"][-2:], r["vlan"]) for r in conn.execute(
        "SELECT device, mac, vlan FROM fdb"))


def _fdb_entry(dev, n, at=None, **kw):
    e = {"device_id": dev, "port_id": dev * 10 + 1,
         "mac_address": f"0200000000{n:02x}", **kw}
    return e if at is None else {**e, "updated_at": at}


def test_librenms_fdb_reads_the_vlan_number(conn, clean_env, monkeypatch):
    """LibreNMS 26.11.0 replaced its internal vlan_id with the VLAN number
    (#275). The number 6 is not the internal id 6, which is VLAN 24."""
    assert _lnms_fdb_rows(conn, clean_env, monkeypatch, [
        _fdb_entry(1, 1, vlan=6), _fdb_entry(1, 2, vlan="73"),
        _fdb_entry(1, 3, vlan=None), _fdb_entry(1, 4, vlan="x"),
        _fdb_entry(1, 5, vlan_id=6), _fdb_entry(1, 6, vlan=10**30),
    ]) == [("sw1", "01", 6), ("sw1", "02", 73), ("sw1", "03", 0),
           ("sw1", "04", 0), ("sw1", "05", 24), ("sw1", "06", 0)]


OLD, GRACE, LATE, NOW = (f"2026-01-{t}.000000Z" for t in (
    "01T00:00:00", "04T00:00:00", "04T00:00:01", "05T00:00:00"))


@pytest.mark.parametrize("entries, kept", [
    ([_fdb_entry(1, 1, OLD, vlan=20), _fdb_entry(1, 1, LATE, vlan=30)],
     [("sw1", "01", 30)]),
    # the answer has no order
    ([_fdb_entry(1, 1, LATE, vlan=30), _fdb_entry(1, 1, OLD, vlan=20)],
     [("sw1", "01", 30)]),
    # the new VLAN doesn't reach sw1, which has been read since
    ([_fdb_entry(1, 1, OLD, vlan=20), _fdb_entry(1, 9, LATE, vlan=20),
      _fdb_entry(2, 1, NOW, vlan=30)],
     [("sw1", "09", 20), ("sw2", "01", 30)]),
    # LibreNMS's own ids differ per switch: compare the numbers
    ([_fdb_entry(1, 1, OLD, vlan_id=6), _fdb_entry(1, 9, NOW, vlan_id=6),
      _fdb_entry(2, 1, NOW, vlan_id=8)],
     [("sw1", "01", 24), ("sw1", "09", 24), ("sw2", "01", 24)]),
    # quiet: seen nowhere else since
    ([_fdb_entry(1, 1, OLD, vlan=20), _fdb_entry(1, 9, NOW, vlan=20)],
     [("sw1", "01", 20), ("sw1", "09", 20)]),
    # an uplink saw it in the same VLAN: it's still behind sw1
    ([_fdb_entry(1, 1, OLD, vlan=20), _fdb_entry(1, 9, NOW, vlan=20),
      _fdb_entry(2, 1, NOW, vlan=20), _fdb_entry(2, 1, NOW, vlan=30)],
     [("sw1", "01", 20), ("sw1", "09", 20), ("sw2", "01", 20), ("sw2", "01", 30)]),
    ([_fdb_entry(2, 1, NOW, vlan=20), _fdb_entry(2, 1, NOW, vlan=30),
      _fdb_entry(1, 9, NOW, vlan=20), _fdb_entry(1, 1, OLD, vlan=20)],
     [("sw1", "01", 20), ("sw1", "09", 20), ("sw2", "01", 20), ("sw2", "01", 30)]),
    # sw1 hasn't been read for more than the grace time since
    ([_fdb_entry(1, 1, OLD, vlan=20), _fdb_entry(1, 9, GRACE, vlan=20),
      _fdb_entry(2, 1, NOW, vlan=30)],
     [("sw1", "01", 20), ("sw1", "09", 20), ("sw2", "01", 30)]),
    # sw1 has, but the MAC's newer sighting is within the grace time
    ([_fdb_entry(1, 1, OLD, vlan=20), _fdb_entry(1, 9, NOW, vlan=20),
      _fdb_entry(2, 1, GRACE, vlan=30)],
     [("sw1", "01", 20), ("sw1", "09", 20), ("sw2", "01", 30)]),
    # an entry without a VLAN is neither old nor proof
    ([_fdb_entry(1, 1, OLD, vlan=None), _fdb_entry(1, 1, NOW, vlan=30)],
     [("sw1", "01", 0), ("sw1", "01", 30)]),
    ([_fdb_entry(1, 1, OLD, vlan=20), _fdb_entry(1, 1, NOW, vlan=None)],
     [("sw1", "01", 0), ("sw1", "01", 20)]),
    # nor is one on a port that LibreNMS couldn't name proof
    ([_fdb_entry(1, 1, OLD, vlan=20), _fdb_entry(1, 1, NOW, vlan=30, port_id=0)],
     [("sw1", "01", 20)]),
    # an entry without a readable time stays, and proves nothing
    ([_fdb_entry(1, 1, vlan=20), _fdb_entry(1, 1, "x", vlan=21),
      _fdb_entry(1, 1, 5, vlan=22), _fdb_entry(1, 1, NOW, vlan=30)],
     [("sw1", "01", 20), ("sw1", "01", 21), ("sw1", "01", 22), ("sw1", "01", 30)]),
    # times without a zone compare with each other
    ([_fdb_entry(1, 1, "2026-01-01 00:00:00", vlan=20),
      _fdb_entry(1, 1, "2026-01-05 00:00:00", vlan=30)],
     [("sw1", "01", 30)]),
    # a value of the wrong type doesn't fail the poll
    ([_fdb_entry(1, 1, NOW, vlan=20, device_id=[1]),
      _fdb_entry(1, 2, NOW, vlan=20, mac_address=["x"])],
     [("sw1", "01", 20)]),
], ids=["same-switch", "order", "other-switch", "vlan-ids", "quiet", "uplink",
        "uplink-order",
        "unread-switch", "grace", "old-no-vlan", "new-no-vlan", "no-port",
        "no-time", "no-zone", "wrong-type"])
def test_librenms_fdb_skips_the_vlan_a_host_left(
        conn, clean_env, monkeypatch, entries, kept):
    """LibreNMS keeps MAC-table entries for days after the switch dropped
    them (#276)."""
    assert _lnms_fdb_rows(conn, clean_env, monkeypatch, entries) == kept


def test_librenms_fdb_marks_entries_the_switch_stopped_reporting(
        conn, clean_env, monkeypatch):
    """#429: an adapter last seen in VLAN 299 on two switches five and six
    days ago, then in VLAN 999 three days ago, while both switches keep
    reporting other MACs. Every row is stored with when LibreNMS saw it and
    marked aged; a quiet host that the switch still reports isn't."""
    z = lambda d, h=0: f"2026-01-{d:02d}T{h:02d}:00:00.000000Z"
    _lnms_fdb_rows(conn, clean_env, monkeypatch, [
        _fdb_entry(1, 1, "2025-12-30T00:00:00.000000Z", vlan=299),
        _fdb_entry(2, 1, "2025-12-31T00:00:00.000000Z", vlan=299),
        _fdb_entry(2, 1, z(1, 23), vlan=999),
        _fdb_entry(1, 2, z(5), vlan=20),           # sw1 read at NOW
        _fdb_entry(2, 2, z(5), vlan=20),
        _fdb_entry(1, 3, z(4, 12), vlan=20),       # quiet, still reported
    ])
    rows = {(r["device"], r["mac"][-2:], r["vlan"]): (r["seen_at"], r["aged"])
            for r in conn.execute("SELECT * FROM fdb")}
    assert rows == {
        ("sw1", "01", 299): ("2025-12-30T00:00:00+00:00", 1),
        ("sw2", "01", 299): ("2025-12-31T00:00:00+00:00", 1),
        ("sw2", "01", 999): ("2026-01-01T23:00:00+00:00", 1),
        ("sw1", "02", 20): ("2026-01-05T00:00:00+00:00", 0),
        ("sw2", "02", 20): ("2026-01-05T00:00:00+00:00", 0),
        ("sw1", "03", 20): ("2026-01-04T12:00:00+00:00", 0)}


class _OxClient:
    """Oxidized API stub: one FastIron switch whose config defines VLAN 22."""
    nodes = [{"name": "sw1.example.net", "full_name": "sw1.example.net",
              "model": "ironware", "last": {"status": "success"}}]
    config = "vlan 22 name lab\n tagged ethe 1/1/1\n"

    def __init__(self, *a, **k): pass
    def __enter__(self): return self
    def __exit__(self, *a): return False

    def get(self, url, **kw):
        outer = self

        class R:
            status_code = 200
            text = outer.config
            def raise_for_status(self_): pass
            def json(self_): return outer.nodes
        return R()


def _ox_settings(clean_env):
    from patchbay.config import load_settings
    clean_env.setenv("OXIDIZED_URL", "http://oxidized.example.net:8888")
    return load_settings()


def test_oxidized_port_vlans_delete_scoped_to_source(conn, clean_env, monkeypatch):
    """The rewrite must only clear oxidized's own rows for the device — a
    device-wide delete could remove another writer's rows."""
    from patchbay.collectors.oxidized import OxidizedCollector
    conn.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                 "VALUES ('sw1', 'old-port', 9, 1, 'oxidized')")
    conn.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                 "VALUES ('sw1', 'vmx1', 13, 0, 'vsphere')")
    monkeypatch.setattr(httpx, "Client", _OxClient)
    OxidizedCollector().collect(_ox_settings(clean_env), conn)
    rows = {(r["interface"], r["vid"], r["source"]) for r in
            conn.execute("SELECT * FROM port_vlans WHERE device='sw1'")}
    assert ("old-port", 9, "oxidized") not in rows      # own stale row gone
    assert ("vmx1", 13, "vsphere") in rows              # foreign row kept
    assert ("ethernet1/1/1", 22, "oxidized") in rows


def _ox_poll(conn, clean_env, monkeypatch, *nodes, aliases=None):
    """One Oxidized poll, with the merge. Each node is (name, model, config);
    a config of None is a failed backup."""
    from patchbay.collectors.oxidized import OxidizedCollector
    from patchbay.normalize import normalize

    class Client(_OxClient):
        def get(self, url, **kw):
            self.nodes = [{"name": n, "full_name": n, "model": model,
                           "last": {"status": "success" if text is not None else "no_connection"}}
                          for n, model, text in nodes]
            self.config = {n: text for n, _, text in nodes}.get(url.rsplit("/", 1)[-1])
            return super().get(url, **kw)
    monkeypatch.setattr(httpx, "Client", Client)
    OxidizedCollector().collect(_ox_settings(clean_env), conn)
    normalize(conn, aliases)


def _ox_netgear(*ports, extra=""):
    """A config with an access port per (port, VLAN)."""
    return "vlan database\nvlan 13,24,30\nexit\n" + extra + "".join(
        f"interface {p}\nswitchport mode access\nswitchport access vlan {v}\nexit\n"
        for p, v in ports)


def _port_vlans(conn):
    return sorted(tuple(r) for r in conn.execute(
        "SELECT device, interface, vid FROM port_vlans"))


def test_oxidized_stores_the_roles_that_keep_a_port_from_being_a_spare(
        conn, clean_env, monkeypatch):
    """#295: LAG members and ports with hidden VLANs are stored as roles,
    and a config with only such roles still reads as unparsed."""
    text = ("mvrp\nvlan database\nvlan 24\nexit\ninterface lag 1\nswitchport mode trunk\n"
            "exit\ninterface 1/0/7\naddport lag 1\nexit\ninterface 1/0/8\nmvrp\nexit\n")
    _ox_poll(conn, clean_env, monkeypatch, ("sw1", "netgear", text))
    assert sorted(tuple(r) for r in conn.execute(
        "SELECT interface, role, detail FROM port_roles WHERE device = 'sw1'")) == [
        ("1/0/7", "lag-member", "member of lag 1"), ("1/0/8", "vlans-hidden", "MVRP")]
    # nothing but roles that say nothing of VLANs: a dialect not read, so
    # the last good rows stay
    _ox_poll(conn, clean_env, monkeypatch, ("sw1", "netgear", "mvrp\ninterface 1/0/9\nmvrp\nexit\n"))
    assert ("1/0/7", 24) in {(r[0], r[1]) for r in conn.execute(
        "SELECT interface, vid FROM port_vlans WHERE device = 'sw1'")}


@pytest.mark.parametrize("name, aliases", [
    ("switch-a", {"switch-a": "sw1"}), ("198.51.100.7", {"198.51.100.7": "sw1"}),
    # an alias of an alias
    ("switch-a", {"switch-a": "switch-b", "switch-b": "sw1"}),
    ("SW1.example.net", {}),
], ids=["name", "address", "chain", "no alias"])
def test_oxidized_replaces_the_rows_of_a_switch_known_by_an_alias(
        conn, clean_env, monkeypatch, name, aliases):
    """#284: normalize had moved them to the device's own name, so the port
    showed its old VLAN next to the new one."""
    pdb.upsert_device(conn, name="sw1", source="librenms", role="switch", status="up")
    span = "monitor session 1 destination interface 1/0/9\n"
    poll = lambda text: _ox_poll(conn, clean_env, monkeypatch, (name, "netgear", text),
                                 aliases=aliases)
    roles = lambda: [tuple(r) for r in conn.execute("SELECT device, interface FROM port_roles")]
    poll(_ox_netgear(("1/0/5", 13), ("1/0/6", 30), extra=span))
    assert _port_vlans(conn) == [("sw1", "1/0/5", 13), ("sw1", "1/0/6", 30)]
    assert roles() == [("sw1", "1/0/9")]
    poll(_ox_netgear(("1/0/5", 24)))
    assert _port_vlans(conn) == [("sw1", "1/0/5", 24)]
    assert roles() == []
    assert [tuple(r) for r in conn.execute("SELECT device, vid FROM device_vlans")] == [
        ("sw1", 24)]
    poll("nothing that parses\n")               # no news: the last good rows stay
    poll(None)
    assert _port_vlans(conn) == [("sw1", "1/0/5", 24)]


@pytest.mark.parametrize("order", [1, -1])
def test_oxidized_two_nodes_of_one_device_keep_each_others_rows(
        conn, clean_env, monkeypatch, order):
    pdb.upsert_device(conn, name="sw1", source="librenms", role="switch", status="up")
    for vid in (13, 24):
        nodes = [("sw1", "netgear", _ox_netgear(("1/0/5", vid))),
                 ("sw1.example.net", "netgear", _ox_netgear(("2/0/5", vid))),
                 ("switch-b", "netgear", _ox_netgear(("3/0/5", vid)))]
        _ox_poll(conn, clean_env, monkeypatch, *nodes[::order], aliases={"switch-b": "sw1"})
        assert _port_vlans(conn) == [("sw1", f"{n}/0/5", vid) for n in (1, 2, 3)]


@pytest.mark.parametrize("failed", [None, "nothing that parses\n"])
@pytest.mark.parametrize("first, second", [
    ("sw1", "switch-b"), ("switch-b", "sw1"), ("sw1", "sw1.example.net")])
def test_oxidized_a_node_without_news_keeps_its_rows_on_a_shared_device(
        conn, clean_env, monkeypatch, first, second, failed):
    pdb.upsert_device(conn, name="sw1", source="librenms", role="switch", status="up")
    poll = lambda a, b: _ox_poll(conn, clean_env, monkeypatch, (first, "netgear", a),
                                 (second, "netgear", b), aliases={"switch-b": "sw1"})
    span = "monitor session 1 destination interface {}/0/9\n"
    poll(_ox_netgear(("1/0/5", 13), extra=span.format(1)),
         _ox_netgear(("2/0/5", 24), extra=span.format(2)))
    poll(failed, _ox_netgear(("2/0/5", 30), extra=span.format(2)))
    assert _port_vlans(conn) == [("sw1", "1/0/5", 13), ("sw1", "2/0/5", 30)]
    assert [r[0] for r in conn.execute(
        "SELECT interface FROM port_roles ORDER BY interface")] == ["1/0/9", "2/0/9"]
    assert [r[0] for r in conn.execute("SELECT vid FROM device_vlans ORDER BY vid")] == [13, 30]


def test_oxidized_rows_leave_a_device_that_no_node_is(conn, clean_env, monkeypatch):
    """An alias that led to the wrong switch, and a switch that left Oxidized."""
    from patchbay.normalize import normalize
    for sw in ("sw1", "sw2"):
        pdb.upsert_device(conn, name=sw, source="librenms", role="switch", status="up")
    conn.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                 "VALUES ('sw2', 'x', 99, 0, 'test')")
    foreign = ("sw2", "x", 99)
    text = _ox_netgear(("1/0/5", 13), extra="ip routing\ninterface 1/0/6\nrouting\nexit\n")
    poll = lambda target, *nodes: _ox_poll(conn, clean_env, monkeypatch, *nodes,
                                           aliases={"switch-a": target})
    node = ("switch-a", "netgear", text)
    roles = lambda: [tuple(r) for r in conn.execute("SELECT device, interface FROM port_roles")]
    poll("sw2", node)
    assert roles() == [("sw2", "1/0/6")]
    normalize(conn, {"switch-a": "sw1"})        # after another collector's turn
    poll("sw1", node)
    assert _port_vlans(conn) == [("sw1", "1/0/5", 13), foreign]
    assert roles() == [("sw1", "1/0/6")]
    assert not conn.execute("SELECT 1 FROM device_vlans WHERE device = 'sw2'").fetchall()
    poll("sw1")                                 # an empty list isn't news
    poll("sw1", ("switch-a", "netgear", None), ("sw9", "netgear", None))
    assert _port_vlans(conn) == [("sw1", "1/0/5", 13), foreign]
    poll("sw1", ("sw9", "netgear", None))
    assert _port_vlans(conn) == [foreign] and roles() == []


def test_oxidized_stores_the_routed_ports_of_a_switch_without_vlans(
        conn, clean_env, monkeypatch):
    poll = lambda text: _ox_poll(conn, clean_env, monkeypatch, ("sw1", "netgear", text))
    poll(_ox_netgear(("1/0/5", 24)))
    poll("monitor session 1 destination interface 1/0/9\n")     # says nothing of VLANs
    assert _port_vlans(conn) == [("sw1", "1/0/5", 24)]
    poll("vlan database\nexit\nip routing\ninterface 1/0/5\nrouting\nexit\n")
    assert _port_vlans(conn) == []
    assert [tuple(r) for r in conn.execute("SELECT interface, role FROM port_roles")] == [
        ("1/0/5", "routed")]


def _ox_backups(conn):
    """Each device's backup time as the pages read it: its oldest node's,
    None when a node's is unknown."""
    return sorted(tuple(r) for r in conn.execute(
        "SELECT device, source, CASE WHEN SUM(backed_up_at IS NULL) THEN NULL "
        "ELSE MIN(backed_up_at) END FROM config_backups GROUP BY device, source"))


def _ox_timed_poll(conn, clean_env, monkeypatch, *nodes, aliases=None):
    """An Oxidized poll whose nodes are (name, config, last): `last` is the
    node list's `last` object."""
    from patchbay.collectors.oxidized import OxidizedCollector
    from patchbay.normalize import normalize

    class Client(_OxClient):
        def get(self, url, **kw):
            self.nodes = [{"name": n, "full_name": n, "model": "netgear", "last": last}
                          for n, _, last in nodes]
            self.config = {n: text for n, text, _ in nodes}.get(url.rsplit("/", 1)[-1])
            return super().get(url, **kw)
    monkeypatch.setattr(httpx, "Client", Client)
    said = OxidizedCollector().collect(_ox_settings(clean_env), conn)
    normalize(conn, aliases)
    return said


_OX_D1, _OX_D2, _OX_D3 = ("2026-01-01 08:00:00 UTC", "2026-01-02 08:00:00 UTC",
                          "2026-01-03 08:00:00 UTC")
_OX_T1, _OX_T2, _OX_T3 = 1767254400.0, 1767340800.0, 1767427200.0
_OX_FAILED = {"status": "no_connection", "end": _OX_D3}


def _ox_ok(end=None):
    return {"status": "success", **({"end": end} if end else {})}


def test_oxidized_records_when_each_config_was_backed_up(conn, clean_env, monkeypatch):
    """#297: the VLANs are as old as the backup, Oxidized's last successful
    run, not as old as the poll that read it."""
    pdb.upsert_device(conn, name="sw1", source="librenms", role="switch", status="up")
    text = _ox_netgear(("1/0/5", 13))
    poll = lambda *nodes, aliases=None: _ox_timed_poll(conn, clean_env, monkeypatch,
                                                      *nodes, aliases=aliases)
    poll(("sw1", text, _ox_ok(_OX_D1)))
    assert _ox_backups(conn) == [("sw1", "oxidized", _OX_T1)]
    # a failed run, or a config that doesn't parse, keeps the rows and their time
    poll(("sw1", None, _OX_FAILED))
    poll(("sw1", "nothing that parses\n", _ox_ok(_OX_D2)))
    assert _ox_backups(conn) == [("sw1", "oxidized", _OX_T1)]
    poll(("sw1", text, _ox_ok(_OX_D2)))
    assert _ox_backups(conn) == [("sw1", "oxidized", _OX_T2)]
    # a node list without a time: unknown, never a guess
    poll(("sw1", text, _ox_ok()))
    assert _ox_backups(conn) == [("sw1", "oxidized", None)]
    # two nodes of one device read as old as the older backup
    poll(("sw1", text, _ox_ok(_OX_D2)),
         ("switch-b", _ox_netgear(("2/0/5", 13)), _ox_ok(_OX_D1)),
         aliases={"switch-b": "sw1"})
    assert _ox_backups(conn) == [("sw1", "oxidized", _OX_T1)]
    # switch-b keeps failing: its kept rows keep its time, sw1's moves on
    poll(("sw1", text, _ox_ok(_OX_D3)), ("switch-b", None, _OX_FAILED),
         aliases={"switch-b": "sw1"})
    assert _ox_backups(conn) == [("sw1", "oxidized", _OX_T1)]
    assert sorted(tuple(r) for r in conn.execute(
        "SELECT node, backed_up_at FROM config_backups")) == [
        ("sw1", _OX_T3), ("switch-b", _OX_T1)]
    # switch-b leaves Oxidized: its time goes
    poll(("sw1", text, _ox_ok(_OX_D3)), aliases={"switch-b": "sw1"})
    assert _ox_backups(conn) == [("sw1", "oxidized", _OX_T3)]
    # the device left Oxidized: its time goes with its rows
    poll(("sw9", None, _OX_FAILED), aliases={"switch-b": "sw1"})
    assert _ox_backups(conn) == [] and _port_vlans(conn) == []


def test_oxidized_doesnt_call_a_good_backup_unparseable(conn, clean_env, monkeypatch):
    """#724: patchbay reads VLANs from some models only."""
    from patchbay.collectors import oxidized

    monkeypatch.setattr(oxidized, "PARSERS", {})
    said = _ox_timed_poll(conn, clean_env, monkeypatch, ("sw1", "hostname sw1\n", _ox_ok(_OX_D1)))
    assert said == "1 config backed up, with no VLANs that patchbay reads"


def test_oxidized_says_what_is_true_when_it_read_no_vlans(conn, clean_env, monkeypatch):
    """#777: a device that never had VLANs isn't a fault, and after a restart
    the engine hasn't run a backup yet."""
    poll = lambda *nodes: _ox_timed_poll(conn, clean_env, monkeypatch, *nodes)
    assert poll(("sw1", "hostname sw1\n", _ox_ok(_OX_D1))) == (
        "1 config backed up, with no VLANs that patchbay reads")
    assert poll(("sw1", None, {"status": "never"})) == "no backup since the config backup engine started"
    said = poll(("sw1", _ox_netgear(("1/0/5", 13)), _ox_ok(_OX_D2)),
                ("sw2", "hostname sw2\n", _ox_ok(_OX_D2)))
    assert said.startswith("sw1: ") and "unreadable" not in said
    assert said.endswith("; no VLANs that patchbay reads in: sw2")
    said = poll(("sw1", _ox_netgear(("1/0/5", 13)), _ox_ok(_OX_D3)),
                *((f"sw{i}", f"hostname sw{i}\n", _ox_ok(_OX_D3)) for i in range(2, 9)))
    assert said.endswith("in: sw2, sw3, sw4, sw5, sw6 and 2 more")


def _ox_unread(conn):
    from patchbay import config_view
    return [(u["node"], u["device"], u["why"], u["at"])
            for u in config_view.unread_nodes(conn)]


def test_oxidized_says_why_it_couldnt_read_a_node(conn, clean_env, monkeypatch):
    """#613: three reasons, each with the time of the backup that couldn't be
    read; the last readable VLANs stay, and a good backup clears the reason."""
    pdb.upsert_device(conn, name="sw1", source="librenms", role="switch", status="up")
    text = _ox_netgear(("1/0/5", 13))
    poll = lambda *nodes: _ox_timed_poll(conn, clean_env, monkeypatch, *nodes)
    said = poll(("sw1", text, _ox_ok(_OX_D1)))
    assert _ox_unread(conn) == [] and "unreadable" not in said
    said = poll(("sw1", "nothing that parses\n", _ox_ok(_OX_D2)))
    assert _ox_unread(conn) == [("sw1", "sw1", "no_vlans", _OX_T2)]
    assert said.endswith("unreadable: sw1 (latest backup has no VLANs patchbay can read)")
    said = poll(("sw1", None, _ox_ok(_OX_D2)))
    assert _ox_unread(conn) == [("sw1", "sw1", "not_fetched", _OX_T2)]
    assert said == "no VLANs read; unreadable: sw1 (latest backup not fetched)"
    said = poll(("sw1", None, _OX_FAILED))
    assert _ox_unread(conn) == [("sw1", "sw1", "failed", _OX_T3)]
    assert "sw1 (last backup failed)" in said
    # the earlier VLANs and their time are untouched
    assert _port_vlans(conn) == [("sw1", "1/0/5", 13)]
    assert _ox_backups(conn) == [("sw1", "oxidized", _OX_T1)]
    # no config text or node variable reaches the stored reason
    row = conn.execute("SELECT payload FROM raw_payloads WHERE endpoint = 'unread_nodes' "
                       "ORDER BY id DESC LIMIT 1").fetchone()
    assert "nothing that parses" not in row[0]
    poll(("sw1", text, _ox_ok(_OX_D3)))
    assert _ox_unread(conn) == []


def test_oxidized_unread_reason_follows_an_alias_and_the_oldest_node(
        conn, clean_env, monkeypatch):
    """#613: the reason is found by node, as the backup rows are, after
    normalize moves them to the canonical device; of two nodes, the one whose
    kept backup is older."""
    from patchbay.config_view import unread_nodes
    from patchbay.device_view import config_backups

    pdb.upsert_device(conn, name="sw1", source="librenms", role="switch", status="up")
    poll = lambda *nodes: _ox_timed_poll(conn, clean_env, monkeypatch, *nodes,
                                         aliases={"switch-b": "sw1"})
    good = lambda n: _ox_netgear((f"{n}/0/5", 13))
    for _ in range(2):      # the first poll writes the alias
        poll(("sw1", good(1), _ox_ok(_OX_D1)), ("switch-b", good(2), _ox_ok(_OX_D1)))
    assert "unread" not in config_backups(conn, "sw1")["oxidized"]
    # only the alias node goes unreadable
    poll(("sw1", good(1), _ox_ok(_OX_D2)), ("switch-b", "nothing\n", _ox_ok(_OX_D2)))
    assert [(u["node"], u["device"]) for u in unread_nodes(conn)] == [("switch-b", "sw1")]
    assert config_backups(conn, "sw1")["oxidized"]["unread"]["why"] == "no_vlans"
    # both unreadable: switch-b's kept backup (D1) is older than sw1's (D2)
    poll(("sw1", good(1), _ox_ok(_OX_D2)), ("switch-b", None, _OX_FAILED))
    poll(("sw1", None, _ox_ok(_OX_D3)), ("switch-b", "nothing\n", _ox_ok(_OX_D3)))
    conn.execute("UPDATE config_backups SET backed_up_at = ? WHERE node = 'sw1'", (_OX_T2,))
    unread = config_backups(conn, "sw1")["oxidized"]["unread"]
    assert unread["why"] == "no_vlans"          # switch-b's, not sw1's not_fetched
    conn.execute("UPDATE config_backups SET backed_up_at = ? WHERE node = 'sw1'", (_OX_T1 - 1,))
    assert config_backups(conn, "sw1")["oxidized"]["unread"]["why"] == "not_fetched"


def test_oxidized_status_caps_the_unreadable_names_and_clears_on_no_nodes(
        conn, clean_env, monkeypatch):
    """#613"""
    nodes = [(f"sw{n}", None, _OX_FAILED) for n in range(1, 8)]
    said = _ox_timed_poll(conn, clean_env, monkeypatch, *nodes)
    assert said.count("(last backup failed)") == 5 and said.endswith(" and 2 more")
    assert len(_ox_unread(conn)) == 7
    # an empty node list is news too: nothing is unread
    _ox_timed_poll(conn, clean_env, monkeypatch)
    assert _ox_unread(conn) == []


def test_oxidized_a_failing_node_without_rows_doesnt_freeze_the_time(
        conn, clean_env, monkeypatch):
    """One switch in Oxidized twice, by short name and FQDN; the second
    entry never succeeds and never had rows. Every row is from the good
    node's latest backup."""
    pdb.upsert_device(conn, name="sw1", source="librenms", role="switch", status="up")
    text = _ox_netgear(("1/0/5", 13))
    for day in (_OX_D1, _OX_D2, _OX_D3):
        _ox_timed_poll(conn, clean_env, monkeypatch, ("sw1", text, _ox_ok(day)),
                       ("SW1.example.net", None, _OX_FAILED))
    assert _ox_backups(conn) == [("sw1", "oxidized", _OX_T3)]


def test_oxidized_kept_rows_without_a_time_make_it_unknown(conn, clean_env, monkeypatch):
    """switch-b's rows are from before the table and its backups fail now:
    sw1's fresh time isn't theirs."""
    pdb.upsert_device(conn, name="sw1", source="librenms", role="switch", status="up")
    poll = lambda *nodes: _ox_timed_poll(conn, clean_env, monkeypatch, *nodes,
                                         aliases={"switch-b": "sw1"})
    poll(("sw1", _ox_netgear(("1/0/5", 13)), _ox_ok(_OX_D1)),
         ("switch-b", _ox_netgear(("2/0/5", 13)), _ox_ok(_OX_D1)))
    conn.execute("DELETE FROM config_backups")      # as on a database from before #297
    poll(("sw1", _ox_netgear(("1/0/5", 13)), _ox_ok(_OX_D3)), ("switch-b", None, _OX_FAILED))
    assert _port_vlans(conn) == [("sw1", "1/0/5", 13), ("sw1", "2/0/5", 13)]
    assert _ox_backups(conn) == [("sw1", "oxidized", None)]
    # once switch-b backs up again, the time is known
    poll(("sw1", _ox_netgear(("1/0/5", 13)), _ox_ok(_OX_D3)),
         ("switch-b", _ox_netgear(("2/0/5", 13)), _ox_ok(_OX_D2)))
    assert _ox_backups(conn) == [("sw1", "oxidized", _OX_T2)]


def test_oxidized_fastiron_default_vlan_of_a_switch_known_by_an_alias(
        conn, clean_env, monkeypatch):
    """#284: the ports come from the device's own row."""
    sw = pdb.upsert_device(conn, name="sw1", source="librenms", role="switch", status="up")
    for n in (1, 2):
        pdb.upsert_interface(conn, device_id=sw, name=f"ethernet1/1/{n}")
    text = "vlan 1 name DEFAULT-VLAN by port\nvlan 22 name lab\n untagged ethe 1/1/1\n"
    for _ in range(2):      # the first poll writes the alias
        _ox_poll(conn, clean_env, monkeypatch, ("switch-a", "ironware", text),
                 aliases={"switch-a": "sw1"})
    assert _port_vlans(conn) == [("sw1", "ethernet1/1/1", 22), ("sw1", "ethernet1/1/2", 1)]


def test_oxidized_ip_named_nodes_stay_apart(conn, clean_env, monkeypatch):
    """#98: two nodes named by address both became device "192", and the
    second parse wiped the first's rows. Each keeps its whole address, the
    name LibreNMS gives the same switch."""
    from patchbay.collectors.oxidized import OxidizedCollector
    monkeypatch.setattr(_OxClient, "nodes", [
        {"name": ip, "full_name": ip, "model": "ironware",
         "last": {"status": "success"}} for ip in ("192.0.2.2", "192.0.2.3")])
    monkeypatch.setattr(httpx, "Client", _OxClient)
    OxidizedCollector().collect(_ox_settings(clean_env), conn)
    devs = {r[0] for r in conn.execute("SELECT DISTINCT device FROM port_vlans")}
    assert devs == {"192.0.2.2", "192.0.2.3"}


@pytest.mark.parametrize("nodes, heir", [
    (["192.0.2.2"], "192.0.2.2"),
    (["192.0.2.2", "192.0.2.3"], None)])
def test_oxidized_first_octet_rows_follow_or_go(conn, clean_env, monkeypatch,
                                                nodes, heir):
    """Rows an IP-named node wrote under its first octet before #98 move to
    its full name; with two nodes that both cut to it, nothing says whose
    they were, so they go."""
    from patchbay.collectors.oxidized import OxidizedCollector
    from patchbay.normalize import normalize
    conn.execute("INSERT INTO port_roles (device, interface, role, detail, source) "
                 "VALUES ('192', 'ethernet1/1/9', 'monitor-dst', NULL, 'oxidized')")
    conn.execute("INSERT INTO positions (name, x, y) VALUES ('192', 1, 2)")
    monkeypatch.setattr(_OxClient, "nodes", [
        {"name": ip, "full_name": ip, "model": "ironware",
         "last": {"status": "success"}} for ip in nodes])
    monkeypatch.setattr(httpx, "Client", _OxClient)
    OxidizedCollector().collect(_ox_settings(clean_env), conn)
    normalize(conn)
    for table, col in (("port_roles", "device"), ("positions", "name"),
                       ("port_vlans", "device")):
        assert "192" not in {r[0] for r in conn.execute(f"SELECT {col} FROM {table}")}
    pins = {r[0] for r in conn.execute("SELECT name FROM positions")}
    assert pins == ({heir} if heir else set())


def test_oxidized_dotted_name_never_takes_a_new_devices_name(conn, clean_env,
                                                           monkeypatch):
    """Review of #98: an Oxidized node "sw-3.2" cut to "sw-3" under the old
    rule, but that is no first octet. A LibreNMS switch just added as
    "SW-3" (not yet normalized) keeps its link and pin."""
    from patchbay.collectors.oxidized import OxidizedCollector
    from patchbay.normalize import normalize
    pdb.upsert_device(conn, name="SW-3", source="librenms", role="switch")
    pdb.upsert_link(conn, a_device="sw-3", a_interface="1/1/1", b_device="core",
                    b_interface="1/0/3", source="lldp")
    conn.execute("INSERT INTO positions (name, x, y) VALUES ('sw-3', 1, 2)")
    monkeypatch.setattr(_OxClient, "nodes", [
        {"name": "sw-3.2", "full_name": "sw-3.2", "model": "ironware",
         "last": {"status": "success"}}])
    monkeypatch.setattr(httpx, "Client", _OxClient)
    OxidizedCollector().collect(_ox_settings(clean_env), conn)
    normalize(conn)
    assert not conn.execute("SELECT * FROM aliases WHERE canonical = 'sw-3.2'").fetchall()
    assert {r[0] for r in conn.execute("SELECT name FROM positions")} == {"sw-3"}
    assert ("core", "1/0/3", "sw-3", "1/1/1", "lldp") in [
        tuple(r) for r in conn.execute(
            "SELECT a_device, a_interface, b_device, b_interface, source FROM links")]


def test_oxidized_vlan_prune_claim_aware(conn, clean_env, monkeypatch):
    """A VLAN removed from every parsed config is pruned — own rows only,
    claims protect it (including a skipped device's surviving port_vlans)."""
    from patchbay.collectors.oxidized import OxidizedCollector
    now = pdb.now()
    conn.executemany(
        "INSERT INTO vlans (vid, name, source, last_seen) VALUES (?, ?, ?, ?)",
        [(30, "stale", "oxidized", now), (31, "claimed", "oxidized", now),
         (40, "foreign", "phpipam", now)])
    # VLAN 31 belongs to a device whose config was skipped this run — its
    # surviving port_vlans row is the claim that protects it
    conn.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                 "VALUES ('sw2', 'ethernet2/1/1', 31, 1, 'oxidized')")
    monkeypatch.setattr(httpx, "Client", _OxClient)
    monkeypatch.setattr(_OxClient, "nodes", [*_OxClient.nodes, {
        "name": "sw2", "full_name": "sw2", "model": "ironware",
        "last": {"status": "no_connection"}}])
    OxidizedCollector().collect(_ox_settings(clean_env), conn)
    left = {r[0] for r in conn.execute("SELECT vid FROM vlans")}
    assert left == {22, 31, 40}             # 30 pruned; claimed + foreign kept


def test_oxidized_without_a_vlan_to_report_prunes_none(conn, clean_env, monkeypatch):
    """No config parsed: that says nothing about the VLANs."""
    from patchbay.collectors.oxidized import OxidizedCollector
    conn.execute("INSERT INTO vlans (vid, name, source, last_seen) VALUES (30, 'x', 'oxidized', 1)")
    monkeypatch.setattr(httpx, "Client", _OxClient)
    monkeypatch.setattr(_OxClient, "nodes", [{**_OxClient.nodes[0], "last": {
        "status": "no_connection"}}])
    OxidizedCollector().collect(_ox_settings(clean_env), conn)
    assert [r[0] for r in conn.execute("SELECT vid FROM vlans")] == [30]


# --- VPN tunnels (#42) -------------------------------------------------------

@pytest.mark.parametrize("name, stripped", [
    ("apiKey", True), ("securityKey", True), ("wpaKey", True), ("securityKeyId", True),
    ("apikey", True), ("authkey", True), ("inform_authkey", True), ("APIKEY", True),
    ("radiusPwd", True), ("wireguard_client_configuration_file", True),
    ("openvpn_configuration", True), ("wireguard_client_configuration_filename", False),
    ("keyboard", False), ("monkey", False), ("smartKeyboard", False), ("keepalive", False),
])
def test_scrub_payload_strips_credential_names_in_other_forms(name, stripped):
    from patchbay.db import _scrub_payload
    assert _scrub_payload({"site": [{name: "value"}]}) == {
        "site": [{name: "<stripped>" if stripped else "value"}]}


def test_scrub_payload_strips_hyphenated_key_fields(conn):
    from patchbay.db import _scrub_payload
    out = _scrub_payload({"public-key": "AAA", "preshared-key": "BBB",
                          "psk": "CCC", "endpoint": "192.0.2.200:51820",
                          "monkey": "notakey"})
    assert out["public-key"] == "<stripped>"
    assert out["preshared-key"] == "<stripped>"
    assert out["psk"] == "<stripped>"
    assert out["endpoint"] == "192.0.2.200:51820"
    assert out["monkey"] == "notakey"


def test_wg_status_thresholds():
    from patchbay.collectors.opnsense import WG_HANDSHAKE_FRESH, wg_status
    now = 1_800_000_000.0
    assert wg_status(None, now) == "down"
    assert wg_status(0, now) == "down"
    assert wg_status(now - 30, now) == "up"
    assert wg_status(now - WG_HANDSHAKE_FRESH - 1, now) == "idle"


class _OnsClientVpn(_OnsClient):
    """Adds WireGuard/OpenVPN/IPsec status payloads to the base stub."""
    wg_rows = None      # set per-test; None = endpoint answers nothing (404)

    def get(self, url, **kw):
        outer = self

        class R:
            status_code = 200
            text = ""
            def raise_for_status(self_): pass
            def json(self_):
                if "wireguard/service/show" in url:
                    return {"rows": outer.wg_rows} if outer.wg_rows is not None else None
                if "searchSessions" in url:
                    return {"rows": [
                        {"id": "1", "description": "roadwarrior",
                         "status": "connected", "real_address": "198.51.100.9:1194"},
                        {"id": "1", "description": "roadwarrior",
                         "status": "connected", "real_address": "198.51.100.10:1194"},
                    ]}
                if "searchPhase1" in url:
                    return {"rows": [
                        {"phase1desc": "site-c", "connected": True,
                         "remote-addrs": "203.0.113.77", "version": "2"},
                    ]}
                return None
        r = R()
        if any(s in url for s in ("wireguard/service/show",)) and outer.wg_rows is None:
            return super().get(url, **kw)
        if r.json() is not None or any(
                s in url for s in ("wireguard", "searchSessions", "searchPhase1")):
            return r
        return super().get(url, **kw)


def test_opnsense_collects_vpn_tunnels(conn, clean_env, monkeypatch):
    """All three types land as first-class tunnel rows; WireGuard peers are
    named instance · peer, status from handshake age; OpenVPN sessions fold
    per instance; no key material reaches the database."""
    import time
    from patchbay.collectors.opnsense import OpnsenseCollector
    monkeypatch.setattr(_OnsClientVpn, "wg_rows", [
        {"if": "wg1", "type": "interface", "name": "wg-home",
         "public-key": "FAKEPUBKEYAAA", "status": "up"},
        {"if": "wg1", "type": "peer", "name": "site-b",
         "public-key": "FAKEPUBKEYBBB", "endpoint": "192.0.2.200:51820",
         "allowed-ips": "172.16.44.0/24",
         "latest-handshake": time.time() - 30},
    ])
    monkeypatch.setattr(httpx, "Client", _OnsClientVpn)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    rows = {(r["type"], r["name"]): dict(r) for r in
            conn.execute("SELECT * FROM tunnels")}
    wg = rows[("wireguard", "wg-home · site-b")]
    assert wg["peer"] == "192.0.2.200:51820" and wg["interface"] == "wg1"
    assert wg["status"] == "up" and wg["detail"] == "allowed 172.16.44.0/24"
    # structured too: the routed view picks a shared wg0's peer by it (#98)
    assert wg["allowed_ips"] == "172.16.44.0/24"
    ov = rows[("openvpn", "roadwarrior")]
    assert ov["status"] == "up" and ov["detail"] == "2 sessions"
    sa = rows[("ipsec", "site-c")]
    assert sa["status"] == "up" and sa["peer"] == "203.0.113.77"
    assert sa["detail"] == "IKEv2"
    # no key material anywhere — tunnels or raw payloads
    for table in ("tunnels", "raw_payloads"):
        for r in conn.execute(f"SELECT * FROM {table}"):
            assert "FAKEPUBKEY" not in str(tuple(r))


def test_wireguard_allowed_ips_normalize_to_cidr_list():
    from patchbay.collectors.opnsense import _cidr_list
    assert _cidr_list("172.16.44.0/24, 172.16.45.0/24") == "172.16.44.0/24,172.16.45.0/24"
    assert _cidr_list(["172.16.44.0/24", "2001:db8:44::/64"]) == \
        "172.16.44.0/24,2001:db8:44::/64"
    assert _cidr_list("") is None and _cidr_list(None) is None


def test_opnsense_absent_tunnel_endpoints_keep_rows(conn, clean_env, monkeypatch):
    """A firewall without the endpoints (older release) answers nothing —
    previously collected tunnel rows must stand, and the poll must not
    fail."""
    from patchbay.collectors.opnsense import OpnsenseCollector
    conn.execute("INSERT INTO tunnels (device, type, name, status, source, "
                 "last_seen) VALUES ('fw1', 'wireguard', 'site-b', 'up', "
                 "'opnsense', ?)", (pdb.now(),))
    monkeypatch.setattr(httpx, "Client", _OnsClient)   # base stub: no VPN answers
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert conn.execute("SELECT COUNT(*) FROM tunnels").fetchone()[0] == 1


def test_opnsense_empty_tunnel_listing_prunes_own_rows(conn, clean_env, monkeypatch):
    """An answered-but-empty listing is the truth: stale rows of that type
    leave. Other devices' rows are not this collector's to prune."""
    from patchbay.collectors.opnsense import OpnsenseCollector
    conn.execute("INSERT INTO tunnels (device, type, name, status, source, "
                 "last_seen) VALUES ('fw1', 'wireguard', 'old-peer', 'up', "
                 "'opnsense', ?)", (pdb.now(),))
    conn.execute("INSERT INTO tunnels (device, type, name, status, source, "
                 "last_seen) VALUES ('fw9', 'wireguard', 'other-site', 'up', "
                 "'pfsense', ?)", (pdb.now(),))
    monkeypatch.setattr(_OnsClientVpn, "wg_rows", [])
    monkeypatch.setattr(httpx, "Client", _OnsClientVpn)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    left = {(r["device"], r["name"]) for r in conn.execute("SELECT * FROM tunnels")}
    assert ("fw1", "old-peer") not in left
    assert ("fw9", "other-site") in left
    # the answered openvpn/ipsec listings landed their rows normally
    assert ("fw1", "roadwarrior") in left and ("fw1", "site-c") in left


class _PfClientVpn(PfClient):
    """Adds a WireGuard VPN gateway and OpenVPN/IPsec status payloads."""

    def get(self, url, **kw):
        if url.endswith("status/gateways"):
            return PfResponse([
                {"name": "WAN_DHCP", "interface": "igc0", "status": "online",
                 "monitorip": "203.0.113.1", "loss": "0.0", "stddev": "1.2"},
                {"name": "WG_HOME_VPNV4", "interface": "tun_wg0",
                 "status": "online", "monitorip": "172.16.44.1", "loss": 0, "delay": 9.1},
                {"name": "HOME_VPNV4", "interface": "ovpnc1", "status": "online"},
            ])
        if url.endswith("status/openvpn/servers"):
            return PfResponse([{"name": "site-a", "conns": [{}, {}]}])
        if url.endswith("status/openvpn/clients"):
            return PfResponse([])
        if url.endswith("status/ipsec/sas"):
            return PfResponse([{"con_id": "con1", "state": "ESTABLISHED",
                                "remote_host": "203.0.113.5", "version": 2}])
        return super().get(url, **kw)


def test_pfsense_vpn_gateways_and_status_become_tunnels(conn, clean_env, monkeypatch):
    """The WireGuard gateway (pfrest's WG status says only that the
    interface is on) is also tunnel health; OpenVPN/IPsec come from their
    status endpoints. Every VPN gateway is a gateway too."""
    from patchbay.collectors.pfsense import PfsenseCollector
    monkeypatch.setattr(httpx, "Client", _PfClientVpn)
    PfsenseCollector().collect(_pf_settings(clean_env), conn)
    rows = {(r["type"], r["name"]): dict(r) for r in
            conn.execute("SELECT * FROM tunnels")}
    wg = rows[("wireguard", "WG_HOME_VPNV4")]
    assert wg["status"] == "up" and wg["interface"] == "tun_wg0"
    assert rows[("openvpn", "site-a")]["detail"] == "2 clients"
    assert rows[("ipsec", "con1")]["status"] == "up"
    gw_names = {r[0] for r in conn.execute("SELECT name FROM gateways")}
    assert gw_names == {"WAN_DHCP", "WG_HOME_VPNV4", "HOME_VPNV4"}
    assert ("wireguard", "HOME_VPNV4") not in rows


def test_pfsense_absent_vpn_status_endpoints_keep_rows(conn, clean_env, monkeypatch):
    """Base stub 404s the OpenVPN and IPsec listings: previously stored
    rows of those types survive the poll."""
    from patchbay.collectors.pfsense import PfsenseCollector
    conn.execute("INSERT INTO tunnels (device, type, name, status, source, "
                 "last_seen) VALUES ('fw2', 'openvpn', 'site-a', 'up', "
                 "'pfsense', ?)", (pdb.now(),))
    monkeypatch.setattr(httpx, "Client", PfClient)
    summary = PfsenseCollector().collect(_pf_settings(clean_env), conn)
    assert conn.execute("SELECT COUNT(*) FROM tunnels WHERE type='openvpn'"
                        ).fetchone()[0] == 1
    # #51: the package is there, and only lacks an endpoint
    assert "status/openvpn/servers: 404 (pfrest too old?)" in summary
    assert "status/ipsec/sas: 404 (pfrest too old?)" in summary
    assert "pfrest package missing" not in summary


def test_pfsense_core_404_names_the_package(conn, clean_env, monkeypatch):
    """A core endpoint (not a VPN status one) that 404s is pfrest missing
    or too old, and the note still says so."""
    from patchbay.collectors.pfsense import PfsenseCollector

    class NoDhcp(PfClient):
        def get(self, url, **kw):
            if url.endswith("services/dhcp_servers"):
                return PfResponse(None, status=404)
            return super().get(url, **kw)
    monkeypatch.setattr(httpx, "Client", NoDhcp)
    summary = PfsenseCollector().collect(_pf_settings(clean_env), conn)
    assert "services/dhcp_servers: 404 (pfrest package missing or outdated?)" in summary
    assert "2 interfaces" in summary              # the rest still polled


class _IpamAddresses(ShrinkingClient):
    """One documented address carrying a MAC and hostname."""

    def get(self, url, **kw):
        if url.endswith("/addresses/"):
            return FakeResponse([{"ip": "192.0.2.40", "hostname": "nas1.lan",
                                  "mac": "00:00:5e:00:53:40", "id": 9}])
        return super().get(url, **kw)


def test_phpipam_endpoints_are_identity_not_liveness(conn, clean_env, monkeypatch):
    """IPAM lends names; it never counts as a sighting. The old full-row
    upsert re-stamped last_seen every poll, so documented-but-gone hosts
    never aged out of the endpoint TTL and stale device attribution never
    cleared."""
    from patchbay.collectors.phpipam import PhpIpamCollector
    from patchbay.config import load_settings

    clean_env.setenv("IPAM_URL", "https://ipam.example/api")
    clean_env.setenv("IPAM_APP_ID", "app")
    clean_env.setenv("IPAM_TOKEN", "t")
    monkeypatch.setattr(httpx, "Client", _IpamAddresses)
    # a leftover doc-only row from the old behavior, and a real observation
    # that IPAM knows a name for
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:99", source="phpipam",
                        ip="192.0.2.99")
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:40", source="fdb")
    PhpIpamCollector().collect(load_settings(), conn)
    macs = {r[0] for r in conn.execute("SELECT mac FROM endpoints")}
    assert "00:00:5e:00:53:99" not in macs           # doc-only row retired
    row = conn.execute("SELECT hostname, source FROM endpoints "
                       "WHERE mac='00:00:5e:00:53:40'").fetchone()
    assert row["hostname"] == "nas1.lan"             # identity filled in
    assert row["source"] == "fdb"                    # the observer keeps the row


class _IpamOneNicTwoAddresses(ShrinkingClient):
    """NICs documented twice: a per-VLAN interface on each of two nets."""

    def get(self, url, **kw):
        if url.endswith("/1/addresses/"):
            return FakeResponse([
                {"ip": "192.0.2.40", "hostname": "nas1.lan",
                 "mac": "00:00:5e:00:53:40", "id": 9},
                {"ip": "192.0.2.50", "hostname": "nas2.lan",
                 "mac": "00:00:5e:00:53:50", "id": 11},
                {"ip": "192.0.2.60", "hostname": "nas3.lan",
                 "mac": "00:00:5e:00:53:60", "id": 13}])
        if url.endswith("/2/addresses/"):
            return FakeResponse([
                {"ip": "198.51.100.40", "hostname": "nas1ten.lan",
                 "mac": "00:00:5e:00:53:40", "id": 10},
                {"ip": "198.51.100.50", "hostname": "nas2ten.lan",
                 "mac": "00:00:5e:00:53:50", "id": 12}])
        return super().get(url, **kw)


def test_phpipam_lends_names_by_address_before_mac(conn, clean_env, monkeypatch):
    """One MAC can carry several documented addresses (a trunked storage
    box with an interface per VLAN). The exact address is the stronger
    match and goes first; MAC only fills what is left — and a name an
    earlier MAC-only lend got wrong is lent afresh by address."""
    from patchbay.collectors.phpipam import PhpIpamCollector
    from patchbay.config import load_settings

    clean_env.setenv("IPAM_URL", "https://ipam.example/api")
    clean_env.setenv("IPAM_APP_ID", "app")
    clean_env.setenv("IPAM_TOKEN", "t")
    monkeypatch.setattr(httpx, "Client", _IpamOneNicTwoAddresses)
    # (endpoints hold one row per MAC) nas1's NIC seen on the second net
    # with no name; nas2's NIC seen on the first net wearing the name the
    # old MAC-only lend handed it from the wrong row; nas3's NIC seen at an
    # address IPAM doesn't document at all
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:40", source="opnsense",
                        ip="198.51.100.40")
    conn.execute("INSERT INTO endpoints (mac, ip, hostname, hostname_lent, "
                 "source, last_seen) VALUES ('00:00:5e:00:53:50', '192.0.2.50', "
                 "'nas2ten.lan', 1, 'opnsense', ?)", (pdb.now(),))
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:60", source="fdb",
                        ip="203.0.113.9")
    PhpIpamCollector().collect(load_settings(), conn)
    got = {r["mac"][-2:]: r["hostname"] for r in conn.execute(
        "SELECT mac, hostname FROM endpoints")}
    assert got["40"] == "nas1ten.lan"   # exact address wins over the MAC's first row
    assert got["50"] == "nas2.lan"      # wrong MAC-lend healed
    assert got["60"] == "nas3.lan"      # MAC fallback still fills the rest


class _IpamRenames(ShrinkingClient):
    """One documented address whose IPAM name the test changes."""

    names = {"192.0.2.40": "nas-old.lan", "192.0.2.41": "cam-old.lan"}

    def get(self, url, **kw):
        if url.endswith("/1/addresses/"):
            return FakeResponse([
                {"ip": ip, "hostname": name, "id": i,
                 "mac": f"00:00:5e:00:53:{ip[-2:]}"}
                for i, (ip, name) in enumerate(self.names.items())])
        return super().get(url, **kw)


def _ep_names(conn):
    return {r["mac"][-2:]: r["hostname"] for r in conn.execute(
        "SELECT mac, hostname FROM endpoints")}


def test_phpipam_refreshes_the_names_it_lent(conn, clean_env, monkeypatch):
    """A name IPAM lent follows IPAM (#215): renamed there, the endpoint
    takes the new name at the next IPAM poll; with no name there, the lent
    one goes. Pages and find read the endpoint's name, so they kept the old
    one for good."""
    from patchbay.collectors.phpipam import PhpIpamCollector

    settings = _ipam_settings(clean_env)
    monkeypatch.setattr(_IpamRenames, "names", dict(_IpamRenames.names))
    monkeypatch.setattr(httpx, "Client", _IpamRenames)
    # nas: seen with an address IPAM documents; cam: seen by MAC only
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:40", source="opnsense",
                        ip="192.0.2.40")
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:41", source="fdb")
    PhpIpamCollector().collect(settings, conn)
    assert _ep_names(conn) == {"40": "nas-old.lan", "41": "cam-old.lan"}
    _IpamRenames.names.update({"192.0.2.40": "nas-new.lan",
                               "192.0.2.41": "cam-new.lan"})
    PhpIpamCollector().collect(settings, conn)
    assert _ep_names(conn) == {"40": "nas-new.lan", "41": "cam-new.lan"}
    # find reads the endpoint's name: the old one no longer finds it
    from patchbay import find
    assert find.find(conn, settings, "nas-old.lan")["endpoints"] == []
    assert [e["mac"] for e in find.find(conn, settings, "nas-new.lan")[
        "endpoints"]] == ["00:00:5e:00:53:40"]
    _IpamRenames.names.update({"192.0.2.40": "", "192.0.2.41": ""})
    PhpIpamCollector().collect(settings, conn)
    assert _ep_names(conn) == {"40": None, "41": None}


def test_phpipam_never_replaces_a_name_an_observer_reported(conn, clean_env,
                                                            monkeypatch):
    """IPAM refreshes only the names it lent. A name an observer reports
    stays through IPAM polls, and one reported over a lent name takes the
    row back from IPAM; an observer row with no name keeps the lent one."""
    from patchbay.collectors.phpipam import PhpIpamCollector

    settings = _ipam_settings(clean_env)
    monkeypatch.setattr(_IpamRenames, "names", dict(_IpamRenames.names))
    monkeypatch.setattr(httpx, "Client", _IpamRenames)
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:40", source="opnsense",
                        ip="192.0.2.40", hostname="nas-dhcp")
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:41", source="fdb")
    PhpIpamCollector().collect(settings, conn)
    assert _ep_names(conn) == {"40": "nas-dhcp", "41": "cam-old.lan"}
    # a poll that names no host leaves the lent name lent...
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:41", source="unifi",
                        ip="192.0.2.41")
    _IpamRenames.names["192.0.2.41"] = "cam-new.lan"
    PhpIpamCollector().collect(settings, conn)
    assert _ep_names(conn) == {"40": "nas-dhcp", "41": "cam-new.lan"}
    # ...and one that names it makes the name the observer's
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:41", source="unifi",
                        hostname="Garden camera")
    _IpamRenames.names.update({"192.0.2.40": "nas-x.lan",
                               "192.0.2.41": "cam-x.lan"})
    PhpIpamCollector().collect(settings, conn)
    assert _ep_names(conn) == {"40": "nas-dhcp", "41": "Garden camera"}


class _IpamMac(FlakyClient):
    """One documented host on VLAN 20, with the MAC address the test sets."""

    mac = None

    def get(self, url, **kw):
        if url.endswith("vlan/"):
            return FakeResponse([{"vlanId": "7", "number": "20", "name": "lab"}])
        if url.endswith("subnets/"):
            return FakeResponse([{"subnet": "192.0.2.0", "mask": "24", "id": 1,
                                  "sectionId": 1, "vlanId": "7"}])
        return FakeResponse([{"ip": "192.0.2.40", "hostname": "cam1", "id": 1,
                              "mac": self.mac}])


@pytest.mark.parametrize("typed", [
    "02:00:5e:00:53:4a", "02:00:5E:00:53:4A", " 02-00-5E-00-53-4A ", "0200.5e00.534a",
    "02005e00534a", "02005e-00534a", "0200-5e00-534a", "0200:5e00:534a"])
def test_phpipam_mac_matches_in_every_format_it_takes(conn, clean_env, monkeypatch, typed):
    """#281: Routed names a host that only a switch's MAC table shows by the
    MAC address in its IPAM record, and places it there."""
    from patchbay.attention import drift_report
    from patchbay.collectors.phpipam import PhpIpamCollector
    from patchbay.routed import build_routed_graph

    settings, mac = _ipam_settings(clean_env), "02:00:5e:00:53:4a"
    monkeypatch.setattr(_IpamMac, "mac", typed)
    monkeypatch.setattr(httpx, "Client", _IpamMac)
    pdb.upsert_device(conn, name="sw1", source="librenms", role="switch", status="up")
    conn.execute("INSERT INTO fdb (device, interface, mac, vlan) "
                 "VALUES ('sw1', '1/0/1', ?, 20)", (mac,))
    # a row from before the fix: each poll writes the address book again
    conn.execute("INSERT INTO ipam_addresses (ip, hostname, mac) "
                 "VALUES ('192.0.2.40', 'cam1', ?)", (typed.strip().lower(),))
    PhpIpamCollector().collect(settings, conn)
    assert [r[0] for r in conn.execute("SELECT mac FROM ipam_addresses")] == [mac]
    rail = next(r for r in build_routed_graph(conn, settings)["rails"] if r["key"] == "v20")
    assert (rail["host_names"], rail["unnamed"]) == (["cam1"], 0)
    pdb.upsert_endpoint(conn, mac=mac, source="opnsense", ip="192.0.2.40")
    drift = drift_report(conn, settings)
    assert (drift["conflicts"], drift["in_sync"]) == ([], 1)


@pytest.mark.parametrize("typed,stored", [
    (None, None), ("", None), ("  ", None), ("N/A", "N/A"),
    ("02:00:5e:00:53", "02:00:5e:00:53"),                       # too short
    ("02:00:5e:00:53:4a:00:01", "02:00:5e:00:53:4a:00:01"),     # EUI-64
    ("Dead Beef Cafe", "Dead Beef Cafe"),                       # 12 hex letters
    ("00-00-00-00-00-00", "00-00-00-00-00-00"),                 # no adapter's
])
def test_phpipam_keeps_what_is_no_mac(conn, clean_env, monkeypatch, typed, stored):
    from patchbay.collectors.phpipam import PhpIpamCollector

    monkeypatch.setattr(_IpamMac, "mac", typed)
    monkeypatch.setattr(httpx, "Client", _IpamMac)
    PhpIpamCollector().collect(_ipam_settings(clean_env), conn)
    assert [r[0] for r in conn.execute("SELECT mac FROM ipam_addresses")] == [stored]


def test_phpipam_kept_data_keeps_the_lent_names(conn, clean_env, monkeypatch):
    """An IPAM answer with no subnets keeps the last good address book, and
    the names lent from it with it."""
    from patchbay.collectors.phpipam import PhpIpamCollector

    settings = _ipam_settings(clean_env)
    monkeypatch.setattr(httpx, "Client", _IpamRenames)
    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:40", source="opnsense",
                        ip="192.0.2.40")
    PhpIpamCollector().collect(settings, conn)
    monkeypatch.setattr(_IpamRenames, "subnets", [])
    assert "kept previous data" in PhpIpamCollector().collect(settings, conn)
    assert _ep_names(conn) == {"40": "nas-old.lan"}


def test_unifi_clears_stale_ap_attribution(conn, clean_env, monkeypatch):
    """A client absent from the controller's current station list is no
    longer on any AP: the endpoint survives (ARP may still see it) but the
    AP attribution goes, so it stops counting as a wireless client."""
    from patchbay.collectors.unifi import UnifiCollector

    pdb.upsert_endpoint(conn, mac="00:00:5e:00:53:77", source="unifi",
                        ip="192.0.2.77", device="ap-floor1", interface="ssid-home")
    monkeypatch.setattr(httpx, "Client", _UnifiClient)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    row = conn.execute("SELECT device, interface FROM endpoints "
                       "WHERE mac='00:00:5e:00:53:77'").fetchone()
    assert row is not None
    assert row["device"] is None and row["interface"] is None


def test_unifi_clears_the_ap_of_a_client_now_listed_as_wired(conn, clean_env, monkeypatch):
    """A client that moved from Wi-Fi to a wire stays in the station list, so
    being listed doesn't keep it on the AP."""
    from patchbay.collectors.unifi import UnifiCollector

    mac = _WIRED_CLIENT["mac"]
    pdb.upsert_endpoint(conn, mac=mac, source="unifi", device="ap-floor1",
                        interface="corp-wifi")
    monkeypatch.setattr(httpx, "Client", _UnifiClient)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    row = conn.execute("SELECT device, interface, ip FROM endpoints WHERE mac = ?",
                       (mac,)).fetchone()
    assert tuple(row) == (None, None, "192.0.2.50")


def test_vsphere_records_hypervisor_specs(conn, clean_env, monkeypatch):
    """Cores and RAM are identity (#44): recorded from vCenter's cached
    hardware summary even for a host that isn't answering, and rendered as
    the card's mini-specs line."""
    from patchbay.collectors.vsphere import VsphereCollector
    from patchbay.web import specs
    _vs_stub(monkeypatch, [_vs_host("hyp1"), _vs_host("hyp2", state="notResponding")], [])
    VsphereCollector().collect(_vs_settings(clean_env), conn)
    rows = {r["name"]: r for r in conn.execute("SELECT * FROM devices")}
    assert rows["hyp1"]["cpus"] == 8 and rows["hyp1"]["mem_bytes"] == 32 * 2 ** 30
    assert rows["hyp2"]["cpus"] == 8                 # cached identity still lands
    assert specs(rows["hyp1"]) == "8c · 32 GB"
    assert specs({"cpus": None, "mem_bytes": None}) == ""
    assert specs({"cpus": 4, "mem_bytes": 0}) == "4c"


def test_snapshot_keep_bad_stored_spec_warns_and_prunes_nothing(clean_env):
    # a bad spec that 0.29 and earlier saved pruned nothing: the first start
    # must not swap in the default, which would
    import sqlite3
    from patchbay.config import load_settings
    from patchbay.retention import parse_keep_spec
    c = sqlite3.connect(os.environ["PATCHBAY_DB"])
    c.execute("CREATE TABLE app_state (key TEXT PRIMARY KEY, value TEXT)")
    c.execute("INSERT INTO app_state VALUES ('cfg:PATCHBAY_SNAPSHOT_KEEP', "
              "'30,12months')")
    c.commit()
    s = load_settings()
    assert "snapshot_keep" in s.configured
    assert s.snapshot_keep.everything
    assert any(w.startswith("PATCHBAY_SNAPSHOT_KEEP:") for w in s.parse_warnings)
    # a good stored spec parses like the env one
    c.execute("UPDATE app_state SET value = '7,6m,first' "
              "WHERE key = 'cfg:PATCHBAY_SNAPSHOT_KEEP'")
    c.commit()
    c.close()
    s = load_settings()
    assert s.snapshot_keep == parse_keep_spec("7,6m,first")
    assert not any(w.startswith("PATCHBAY_SNAPSHOT_KEEP:") for w in s.parse_warnings)


# --- UniFi: port error rates by delta (#70) -----------------------------------

def _usw_errors(rx, tx, state=1):
    import copy
    usw = copy.deepcopy(_USW)
    usw["state"] = state
    usw["port_table"][0]["rx_errors"] = rx
    usw["port_table"][0]["tx_errors"] = tx
    return usw


def _poll_unifi(conn, clean_env, monkeypatch, usw, ts):
    from patchbay.collectors.unifi import UnifiCollector

    class C(_UnifiClient):
        def get(self, url, **kw):
            r = super().get(url, **kw)
            if "stat/device" in url:
                class R:
                    status_code = 200
                    def raise_for_status(self_): pass
                    def json(self_): return {"data": [usw]}
                return R()
            return r
    monkeypatch.setattr(httpx, "Client", C)
    monkeypatch.setattr(pdb, "now", lambda: ts)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)


def _err_rows(conn):
    return conn.execute(
        "SELECT ts, in_errors, out_errors, in_discards, out_discards "
        "FROM rate_history WHERE device='sw-access-01' AND interface='Port 1' "
        "ORDER BY ts").fetchall()


def test_unifi_error_rate_by_delta(conn, clean_env, monkeypatch):
    _poll_unifi(conn, clean_env, monkeypatch, _usw_errors(100, 50), 1000.0)
    first = _err_rows(conn)
    assert [(r["in_errors"], r["out_errors"]) for r in first] == [(None, None)]
    _poll_unifi(conn, clean_env, monkeypatch, _usw_errors(400, 50), 1060.0)
    rows = _err_rows(conn)
    assert rows[1]["in_errors"] == pytest.approx(5.0)
    assert rows[1]["out_errors"] == pytest.approx(0.0)
    assert rows[1]["in_discards"] is None and rows[1]["out_discards"] is None


def test_unifi_error_counter_reset_drops_sample(conn, clean_env, monkeypatch):
    _poll_unifi(conn, clean_env, monkeypatch, _usw_errors(1000, 1000), 1000.0)
    _poll_unifi(conn, clean_env, monkeypatch, _usw_errors(5, 1060), 1060.0)
    last = _err_rows(conn)[-1]
    assert last["in_errors"] is None            # reset: no negative, no spike
    assert last["out_errors"] == pytest.approx(1.0)
    _poll_unifi(conn, clean_env, monkeypatch, _usw_errors(65, 1060), 1120.0)
    assert _err_rows(conn)[-1]["in_errors"] == pytest.approx(1.0)  # remembered


def test_unifi_error_rate_nonpositive_elapsed_dropped(conn, clean_env, monkeypatch):
    _poll_unifi(conn, clean_env, monkeypatch, _usw_errors(0, 0), 1000.0)
    _poll_unifi(conn, clean_env, monkeypatch, _usw_errors(99, 99), 1000.0)
    assert _err_rows(conn)[-1]["in_errors"] is None


def test_unifi_non_live_device_stores_no_error_rates(conn, clean_env, monkeypatch):
    _poll_unifi(conn, clean_env, monkeypatch, _usw_errors(0, 0), 1000.0)
    _poll_unifi(conn, clean_env, monkeypatch, _usw_errors(900, 900, state=0), 1060.0)
    assert len(_err_rows(conn)) == 1            # nothing from the down device
    # back up: starts fresh rather than averaging over the outage
    _poll_unifi(conn, clean_env, monkeypatch, _usw_errors(1000, 1000), 1120.0)
    assert _err_rows(conn)[-1]["in_errors"] is None


def test_unifi_error_rates_reach_port_canary(conn, clean_env, monkeypatch):
    from patchbay import attention
    t0 = 1_800_000_000.0
    _poll_unifi(conn, clean_env, monkeypatch, _usw_errors(0, 0), t0)
    _poll_unifi(conn, clean_env, monkeypatch, _usw_errors(60 * 500, 0), t0 + 60)
    items, _ = attention.attention_items(conn, _unifi_settings(clean_env))
    canary = [i for i in items if i["rule"] == "port-canary"]
    assert [i["key"] for i in canary] == [
        "port:canary:sw-access-01:Port 1:in_errors"]


def test_unifi_quick_repoll_stores_no_second_sample(conn, clean_env, monkeypatch):
    """#117: a poll seconds after another re-reads the controller's rolling
    rates and divides a counter delta by a tiny gap. No sample, and the error
    baseline stays at the stored sample, so the next real poll measures the
    whole gap."""
    _poll_unifi(conn, clean_env, monkeypatch, _usw_errors(0, 0), 1000.0)
    _poll_unifi(conn, clean_env, monkeypatch, _usw_errors(5, 0), 1002.0)
    assert len(_err_rows(conn)) == 1
    _poll_unifi(conn, clean_env, monkeypatch, _usw_errors(60, 0), 1060.0)
    rows = _err_rows(conn)
    assert len(rows) == 2 and rows[1]["in_errors"] == pytest.approx(1.0)
    # the AP uplink obeys the same gap
    n = lambda: conn.execute(
        "SELECT count(*) FROM rate_history WHERE interface = 'eth0'").fetchone()[0]
    after_ap = n()
    _poll_unifi(conn, clean_env, monkeypatch, _usw_errors(61, 0), 1065.0)
    assert n() == after_ap and len(_err_rows(conn)) == 2


def test_unifi_repoll_after_the_gap_stores_a_sample(conn, clean_env, monkeypatch):
    from patchbay.collectors.unifi import MIN_SAMPLE_GAP_S
    _poll_unifi(conn, clean_env, monkeypatch, _usw_errors(0, 0), 1000.0)
    _poll_unifi(conn, clean_env, monkeypatch, _usw_errors(0, 0), 1000.0 + MIN_SAMPLE_GAP_S)
    assert len(_err_rows(conn)) == 2


def test_unifi_error_rate_dropped_after_long_gap(conn, clean_env, monkeypatch):
    _poll_unifi(conn, clean_env, monkeypatch, _usw_errors(0, 0), 1000.0)
    _poll_unifi(conn, clean_env, monkeypatch, _usw_errors(900, 900), 1000.0 + 86400)
    last = _err_rows(conn)[-1]
    assert last["in_errors"] is None and last["out_errors"] is None
    _poll_unifi(conn, clean_env, monkeypatch, _usw_errors(960, 960), 1000.0 + 86460)
    assert _err_rows(conn)[-1]["in_errors"] == pytest.approx(1.0)


# --- UniFi: port discard rates by delta (#83) ---------------------------------

def _usw_drops(rx, tx, *, rx_err=0, tx_err=0, state=1):
    usw = _usw_errors(rx_err, tx_err, state=state)
    usw["port_table"][0]["rx_dropped"] = rx
    usw["port_table"][0]["tx_dropped"] = tx
    return usw


def test_unifi_discard_rate_by_delta(conn, clean_env, monkeypatch):
    """rx_dropped/tx_dropped ride the payload #70 already reads: no extra
    call, and the rates land beside the error rates in the same sample."""
    _poll_unifi(conn, clean_env, monkeypatch, _usw_drops(100, 10), 1000.0)
    assert [(r["in_discards"], r["out_discards"]) for r in _err_rows(conn)] == [
        (None, None)]
    _poll_unifi(conn, clean_env, monkeypatch,
                _usw_drops(700, 10, rx_err=60), 1060.0)
    last = _err_rows(conn)[-1]
    assert last["in_discards"] == pytest.approx(10.0)
    assert last["out_discards"] == pytest.approx(0.0)
    assert last["in_errors"] == pytest.approx(1.0)


def test_unifi_discard_counter_reset_and_gap_rules(conn, clean_env, monkeypatch):
    _poll_unifi(conn, clean_env, monkeypatch, _usw_drops(1000, 1000), 1000.0)
    _poll_unifi(conn, clean_env, monkeypatch, _usw_drops(5, 1060), 1060.0)
    last = _err_rows(conn)[-1]
    assert last["in_discards"] is None            # reset: no negative, no spike
    assert last["out_discards"] == pytest.approx(1.0)
    # a missed-poll gap is not a rate, and the next poll measures from it
    _poll_unifi(conn, clean_env, monkeypatch, _usw_drops(900, 900), 1060.0 + 86400)
    last = _err_rows(conn)[-1]
    assert last["in_discards"] is None and last["out_discards"] is None
    _poll_unifi(conn, clean_env, monkeypatch, _usw_drops(960, 900), 1120.0 + 86400)
    assert _err_rows(conn)[-1]["in_discards"] == pytest.approx(1.0)


def test_unifi_discards_keep_their_baseline_through_a_quick_repoll(
        conn, clean_env, monkeypatch):
    _poll_unifi(conn, clean_env, monkeypatch, _usw_drops(0, 0), 1000.0)
    _poll_unifi(conn, clean_env, monkeypatch, _usw_drops(5, 0), 1002.0)
    assert len(_err_rows(conn)) == 1
    _poll_unifi(conn, clean_env, monkeypatch, _usw_drops(120, 0), 1060.0)
    assert _err_rows(conn)[-1]["in_discards"] == pytest.approx(2.0)


def test_unifi_non_live_device_stores_no_discard_rates(conn, clean_env, monkeypatch):
    _poll_unifi(conn, clean_env, monkeypatch, _usw_drops(0, 0), 1000.0)
    _poll_unifi(conn, clean_env, monkeypatch, _usw_drops(900, 900, state=0), 1060.0)
    assert len(_err_rows(conn)) == 1
    _poll_unifi(conn, clean_env, monkeypatch, _usw_drops(1000, 1000), 1120.0)
    assert _err_rows(conn)[-1]["in_discards"] is None


def test_unifi_discard_flood_raises_no_canary(conn, clean_env, monkeypatch):
    from patchbay import alerting, attention
    t0 = 1_800_000_000.0
    for i in range(3):
        _poll_unifi(conn, clean_env, monkeypatch,
                    _usw_drops(i * 60 * 5000, i * 60 * 9000), t0 + i * 60)
        items, _ = attention.attention_items(conn, _unifi_settings(clean_env))
        assert [i for i in items if i["rule"] == "port-canary"] == []
        alerting.evaluate(conn, items, now=t0 + i * 60)
    assert _err_rows(conn)[-1]["in_discards"] == pytest.approx(5000.0)
    assert conn.execute("SELECT COUNT(*) FROM alerts "
                        "WHERE rule = 'port-canary'").fetchone()[0] == 0


class _OnsClientNoIscLeases(_OnsClient):
    """Base stub, but the ISC leases endpoint 404s (site on Dnsmasq)."""
    def get(self, url, **kw):
        if "searchLease" in url:
            class R404:
                status_code = 404
                text = ""
                def raise_for_status(self_):
                    raise httpx.HTTPStatusError(
                        "404", request=httpx.Request("GET", url),
                        response=httpx.Response(404))
                def json(self_): return {}
            return R404()
        return super().get(url, **kw)


def test_opnsense_missing_isc_leases_endpoint_does_not_fail_the_poll(conn, clean_env, monkeypatch):
    """A 404 from dhcpv4/leases/searchLease is 'no opinion' like the VPN
    plugin endpoints: the poll's other writes land, and endpoints written by
    earlier polls (or other sources) are left alone."""
    from patchbay.collectors.opnsense import OpnsenseCollector
    pdb.upsert_endpoint(conn, mac="02:00:00:00:09:09", source="opnsense",
                        ip="192.0.2.50", hostname="old-lease")
    monkeypatch.setattr(httpx, "Client", _OnsClientNoIscLeases)
    summary = OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert "interfaces" in summary
    assert conn.execute("SELECT COUNT(*) FROM interfaces WHERE name = 'igc0'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM routes").fetchone()[0] == 2
    row = conn.execute("SELECT hostname FROM endpoints WHERE mac = '02:00:00:00:09:09'").fetchone()
    assert row and row["hostname"] == "old-lease"
    assert conn.execute("SELECT 1 FROM raw_payloads WHERE endpoint = 'dhcpv4/leases'").fetchone() is None


def _dnsmasq_fixture(expires_in=3600):
    fx = json.loads((Path(__file__).parent / "fixtures" / "opnsense" /
                     "dnsmasq_leases.json").read_text())
    for row in fx["rows"]:
        if row.get("expire"):
            row["expire"] = int(time.time() + expires_in)
    return fx


class _OnsClientLeaseFallback(_OnsClient):
    """ISC 404s; Dnsmasq answers with the fixture shape."""
    calls: list[str] = []

    def get(self, url, **kw):
        if not any(p in url for p in ("leases", "searchLease")):
            return super().get(url, **kw)
        type(self).calls.append(url)
        if "searchLease" in url:
            return httpx.Response(404, request=httpx.Request("GET", url), json={})
        if "dnsmasq/leases/search" in url:
            fx = _dnsmasq_fixture()
            return httpx.Response(200, request=httpx.Request("GET", url), json=fx)
        return httpx.Response(404, request=httpx.Request("GET", url), json={})


def _assert_dnsmasq_leases(conn):
    eps = {r["mac"]: r for r in conn.execute("SELECT * FROM endpoints")}
    assert eps["02:00:00:00:10:01"]["hostname"] == "host-dynamic"
    # the IPv6 rows that follow the IPv4 lease must not overwrite its address
    assert eps["02:00:00:00:10:01"]["ip"] == "192.0.2.101"
    assert eps["02:00:00:00:10:02"]["hostname"] == "host-static"
    assert eps["02:00:00:00:10:03"]["hostname"] is None     # `*` is no name
    assert not conn.execute(
        "SELECT 1 FROM endpoints WHERE ip IN ('2001:db8::101', 'fe80::101')").fetchone()
    static = {(r["mac"], r["ip"]) for r in conn.execute(
        "SELECT * FROM address_sightings WHERE kind = 'static'")}
    lease = {(r["mac"], r["ip"]) for r in conn.execute(
        "SELECT * FROM address_sightings WHERE kind = 'lease'")}
    assert ("02:00:00:00:10:02", "192.0.2.102") in static
    assert ("02:00:00:00:10:01", "192.0.2.101") in lease
    # IPv6 leases stay in nic_addresses, out of address_sightings
    assert not any(ip in ("2001:db8::101", "fe80::101")
                   for _, ip in static | lease)
    v6_lease = {(r["mac"], r["ip"]) for r in conn.execute(
        "SELECT mac, ip FROM nic_addresses WHERE how = 'lease'")}
    assert ("02:00:00:00:10:01", "2001:db8::101") in v6_lease
    assert ("02:00:00:00:10:01", "fe80::101") in v6_lease
    assert ("02:00:00:00:10:01", "192.0.2.101") not in v6_lease


class _OnsClientBothLeaseBackends(_OnsClientLeaseFallback):
    """ISC answers with a static mapping, Dnsmasq with its leases."""

    def get(self, url, **kw):
        if "searchLease" in url:
            type(self).calls.append(url)
            return httpx.Response(200, request=httpx.Request("GET", url), json={
                "rows": [{"mac": "02:00:00:00:10:99",
                          "address": "192.0.2.199",
                          "hostname": "host-isc-static",
                          "type": "static", "state": "active"}],
                "total": 1})
        return super().get(url, **kw)


def test_opnsense_reads_both_lease_backends_when_both_are_on(
        conn, clean_env, monkeypatch):
    from patchbay.collectors.opnsense import OpnsenseCollector
    _OnsClientBothLeaseBackends.calls = []
    monkeypatch.setattr(httpx, "Client", _OnsClientBothLeaseBackends)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    _assert_dnsmasq_leases(conn)
    isc = conn.execute("SELECT hostname, ip FROM endpoints "
                       "WHERE mac = '02:00:00:00:10:99'").fetchone()
    assert tuple(isc) == ("host-isc-static", "192.0.2.199")
    assert any("dnsmasq/leases/search" in c for c in _OnsClientBothLeaseBackends.calls)


class _OnsClientExpiredLeases(_OnsClientLeaseFallback):
    """Dnsmasq answers with one expired row, one within the margin, and one
    that never expires."""

    def get(self, url, **kw):
        if "dnsmasq/leases/search" not in url:
            return super().get(url, **kw)
        now = time.time()
        rows = []
        for mac, address, expire in (
                ("02:00:00:00:11:01", "192.0.2.111", now - 600),
                ("02:00:00:00:11:02", "192.0.2.112", now - 60),
                ("02:00:00:00:11:03", "192.0.2.113", 0)):
            rows.append({"address": address, "hostname": f"h-{address[-3:]}",
                         "hwaddr": mac, "expire": int(expire), "lease_type": "dynamic",
                         "is_reserved": []})
        return httpx.Response(200, request=httpx.Request("GET", url),
                              json={"rows": rows, "total": len(rows)})


def test_opnsense_dnsmasq_expired_leases_are_skipped(conn, clean_env, monkeypatch):
    from patchbay.collectors.opnsense import OpnsenseCollector
    _OnsClientExpiredLeases.calls = []
    monkeypatch.setattr(httpx, "Client", _OnsClientExpiredLeases)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    macs = {r["mac"] for r in conn.execute("SELECT * FROM endpoints")}
    assert "02:00:00:00:11:01" not in macs
    assert {"02:00:00:00:11:02", "02:00:00:00:11:03"} <= macs


def test_opnsense_dnsmasq_25_7_is_reserved_strings():
    from patchbay.collectors.opnsense import DNSMASQ_LEASE_ENDPOINT, _lease_row
    base = {"address": "192.0.2.120", "hostname": "h",
            "hwaddr": "02:00:00:00:12:01", "expire": 0, "lease_type": "dynamic"}
    assert _lease_row({**base, "is_reserved": "0"},
                      DNSMASQ_LEASE_ENDPOINT)["type"] == "dynamic"
    assert _lease_row({**base, "is_reserved": "1"},
                      DNSMASQ_LEASE_ENDPOINT)["type"] == "static"


class _OnsClientIscStaticOnlyDnsmasqDenied(_OnsClientLeaseFallback):
    """ISC returns only static mappings; Dnsmasq is 403."""

    def get(self, url, **kw):
        if "searchLease" in url:
            type(self).calls.append(url)
            return httpx.Response(200, request=httpx.Request("GET", url), json={
                "rows": [{"mac": "02:00:00:00:10:98",
                          "address": "192.0.2.198",
                          "hostname": "host-isc-static-only",
                          "type": "static", "state": "active"}],
                "total": 1})
        if "dnsmasq/leases/search" in url:
            type(self).calls.append(url)
            return httpx.Response(403, request=httpx.Request("GET", url), json={})
        return _OnsClient.get(self, url, **kw)


def test_opnsense_lease_403_note_stays_when_isc_supplied_only_static(
        conn, clean_env, monkeypatch):
    from patchbay.collectors.opnsense import OpnsenseCollector
    _OnsClientIscStaticOnlyDnsmasqDenied.calls = []
    monkeypatch.setattr(httpx, "Client", _OnsClientIscStaticOnlyDnsmasqDenied)
    summary = OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert "403" in summary and "Dnsmasq" in summary


class _OnsClientIscListsDnsmasqMac(_OnsClientLeaseFallback):
    """ISC lists a static mapping for a MAC with a Dnsmasq IPv6 lease;
    Dnsmasq answers `status` with `rows`."""
    status = 200
    rows: list[dict] = []

    def get(self, url, **kw):
        if "searchLease" in url:
            return httpx.Response(200, request=httpx.Request("GET", url), json={
                "rows": [{"mac": "02:00:00:00:10:01", "address": "192.0.2.101",
                          "hostname": "host-dynamic",
                          "type": "static", "state": "active"}],
                "total": 1})
        if "dnsmasq/leases/search" in url:
            return httpx.Response(
                type(self).status, request=httpx.Request("GET", url),
                json={"rows": type(self).rows, "total": len(type(self).rows)})
        return super().get(url, **kw)


def _lease_addresses(conn):
    return {r["ip"] for r in conn.execute(
        "SELECT ip FROM nic_addresses "
        "WHERE how = 'lease' AND mac = '02:00:00:00:10:01'")}


@pytest.mark.parametrize("status", [403, 404])
def test_opnsense_unanswered_dnsmasq_keeps_ipv6_leases_of_a_mac_isc_lists(
        conn, clean_env, monkeypatch, status):
    from patchbay.collectors.opnsense import OpnsenseCollector
    monkeypatch.setattr(_OnsClientIscListsDnsmasqMac, "rows", _dnsmasq_fixture()["rows"])
    monkeypatch.setattr(httpx, "Client", _OnsClientIscListsDnsmasqMac)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert _lease_addresses(conn) == {"2001:db8::101", "fe80::101"}

    monkeypatch.setattr(_OnsClientIscListsDnsmasqMac, "status", status)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert _lease_addresses(conn) == {"2001:db8::101", "fe80::101"}


def test_opnsense_expired_ipv6_lease_is_retired_when_dnsmasq_answers(
        conn, clean_env, monkeypatch):
    """The expired row is the MAC's only Dnsmasq row."""
    from patchbay.collectors.opnsense import OpnsenseCollector
    v6 = [r for r in _dnsmasq_fixture()["rows"] if r["address"] == "2001:db8::101"]
    monkeypatch.setattr(_OnsClientIscListsDnsmasqMac, "rows", v6)
    monkeypatch.setattr(httpx, "Client", _OnsClientIscListsDnsmasqMac)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert _lease_addresses(conn) == {"2001:db8::101"}

    monkeypatch.setattr(_OnsClientIscListsDnsmasqMac, "rows",
                        [{**v6[0], "expire": int(time.time() - 600)}])
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert _lease_addresses(conn) == set()


def test_opnsense_dnsmasq_star_hostname_keeps_a_good_name(
        conn, clean_env, monkeypatch):
    from patchbay.collectors.opnsense import OpnsenseCollector
    pdb.upsert_endpoint(conn, mac="02:00:00:00:10:03", source="opnsense",
                        ip="192.0.2.50", hostname="good-name")
    _OnsClientLeaseFallback.calls = []
    monkeypatch.setattr(httpx, "Client", _OnsClientLeaseFallback)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    row = conn.execute("SELECT hostname FROM endpoints "
                       "WHERE mac = '02:00:00:00:10:03'").fetchone()
    assert row["hostname"] == "good-name"


def test_opnsense_dnsmasq_leases_fallback(conn, clean_env, monkeypatch):
    from patchbay.collectors.opnsense import OpnsenseCollector
    _OnsClientLeaseFallback.calls = []
    monkeypatch.setattr(httpx, "Client", _OnsClientLeaseFallback)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    _assert_dnsmasq_leases(conn)
    assert any("searchLease" in c for c in _OnsClientLeaseFallback.calls)
    assert any("dnsmasq/leases/search" in c for c in _OnsClientLeaseFallback.calls)


class _OnsClientEmptyIscLeases(_OnsClientLeaseFallback):
    """ISC answers 200 with an empty list, so the next backend is read."""

    def get(self, url, **kw):
        if "searchLease" in url:
            type(self).calls.append(url)
            return httpx.Response(200, request=httpx.Request("GET", url),
                                  json={"rows": [], "total": 0})
        return super().get(url, **kw)


def test_opnsense_empty_isc_answer_falls_back_to_dnsmasq(conn, clean_env, monkeypatch):
    from patchbay.collectors.opnsense import OpnsenseCollector
    _OnsClientEmptyIscLeases.calls = []
    monkeypatch.setattr(httpx, "Client", _OnsClientEmptyIscLeases)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    _assert_dnsmasq_leases(conn)
    assert any("searchLease" in c for c in _OnsClientEmptyIscLeases.calls)
    assert any("dnsmasq/leases/search" in c for c in _OnsClientEmptyIscLeases.calls)


def test_opnsense_lease_backend_settings_skip_disabled_endpoints(
        conn, clean_env, monkeypatch):
    from dataclasses import replace
    from patchbay.collectors.opnsense import OpnsenseCollector
    settings = replace(_ons_settings(clean_env), opnsense_dnsmasq_leases=False)
    _OnsClientLeaseFallback.calls = []
    monkeypatch.setattr(httpx, "Client", _OnsClientLeaseFallback)
    OpnsenseCollector().collect(settings, conn)
    assert any("searchLease" in c for c in _OnsClientLeaseFallback.calls)
    assert not any("dnsmasq/leases/search" in c for c in _OnsClientLeaseFallback.calls)
    assert conn.execute("SELECT COUNT(*) FROM endpoints WHERE mac = '02:00:00:00:10:01'").fetchone()[0] == 0


def test_opnsense_isc_lease_backend_can_be_turned_off(conn, clean_env, monkeypatch):
    from dataclasses import replace
    from patchbay.collectors.opnsense import OpnsenseCollector
    settings = replace(_ons_settings(clean_env), opnsense_isc_leases=False)
    _OnsClientLeaseFallback.calls = []
    monkeypatch.setattr(httpx, "Client", _OnsClientLeaseFallback)
    OpnsenseCollector().collect(settings, conn)
    _assert_dnsmasq_leases(conn)
    assert not any("searchLease" in c for c in _OnsClientLeaseFallback.calls)
    assert any("dnsmasq/leases/search" in c for c in _OnsClientLeaseFallback.calls)


class _OnsClientIscDeniedDnsmasq(_OnsClientLeaseFallback):
    """ISC returns 403; Dnsmasq supplies the leases."""

    def get(self, url, **kw):
        if "searchLease" in url:
            type(self).calls.append(url)
            return httpx.Response(403, request=httpx.Request("GET", url), json={})
        return super().get(url, **kw)


def test_opnsense_lease_403_note_is_quiet_when_dnsmasq_supplied_leases(
        conn, clean_env, monkeypatch):
    from patchbay.collectors.opnsense import OpnsenseCollector
    _OnsClientIscDeniedDnsmasq.calls = []
    monkeypatch.setattr(httpx, "Client", _OnsClientIscDeniedDnsmasq)
    summary = OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    _assert_dnsmasq_leases(conn)
    assert any("searchLease" in c for c in _OnsClientIscDeniedDnsmasq.calls)
    assert "403" not in summary


def test_opnsense_answered_empty_leases_still_leave_endpoints_alone(conn, clean_env, monkeypatch):
    """Lease-derived endpoints are upsert-only (nothing prunes them), so an
    empty answer behaves like a 404 here: the poll succeeds, rows stand."""
    from patchbay.collectors.opnsense import OpnsenseCollector
    pdb.upsert_endpoint(conn, mac="02:00:00:00:09:09", source="opnsense",
                        ip="192.0.2.50", hostname="old-lease")
    monkeypatch.setattr(httpx, "Client", _OnsClient)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert conn.execute("SELECT COUNT(*) FROM endpoints").fetchone()[0] == 1


# --- #109: no network I/O inside the write transaction ------------------------
# The caller's transaction takes SQLite's write lock at a collector's first
# write and holds it until the commit. A request made after that point kept
# every UI save (and the other process's poll) waiting on the lock for the
# length of the collection. Each built-in collector fetches, then writes.

def _no_io_in_transaction(client_cls, conn):
    class Guarded(client_cls):
        def get(self, *a, **k):
            assert not conn.in_transaction, "HTTP request inside the write transaction"
            return super().get(*a, **k)

        def post(self, *a, **k):
            assert not conn.in_transaction, "HTTP request inside the write transaction"
            return super().post(*a, **k)
    return Guarded


class _OxTwoNodes(_OxClient):
    nodes = [{"name": n, "full_name": n, "model": "ironware",
              "last": {"status": "success"}}
             for n in ("sw1.example.net", "sw2.example.net")]


def _ipam_settings(clean_env):
    from patchbay.config import load_settings
    clean_env.setenv("IPAM_URL", "https://ipam.example/api")
    clean_env.setenv("IPAM_APP_ID", "app")
    clean_env.setenv("IPAM_TOKEN", "t")
    return load_settings()


@pytest.mark.parametrize("name, client, settings", [
    ("librenms", "_LnmsFdbClient", _lnms_settings),
    ("unifi", "_UnifiClient", _unifi_settings),
    ("opnsense", "_OnsClientVpn", _ons_settings),
    ("opnsense", "_OnsClientWithConfig", _ons_settings),
    ("pfsense", "_PfClientVpn", _pf_settings),
    ("phpipam", "_IpamAddresses", _ipam_settings),
    ("oxidized", "_OxTwoNodes", _ox_settings),
])
def test_collectors_fetch_before_they_write(conn, clean_env, monkeypatch,
                                            name, client, settings):
    from patchbay.collectors import all_collectors

    # the previous collector's commit: each one starts outside a transaction
    pdb.upsert_device(conn, name="sw1", source="librenms")
    conn.commit()
    monkeypatch.setattr(httpx, "Client", _no_io_in_transaction(globals()[client], conn))
    all_collectors()[name].collect(settings(clean_env), conn)
    assert conn.in_transaction       # it did write, after every request


def test_vsphere_reads_vcenter_before_it_writes(conn, clean_env, monkeypatch):
    """pyVmomi fetches a managed object's property on access, so a walk
    of the inventory between writes is a vCenter round trip per access."""
    from patchbay.collectors.vsphere import VsphereCollector

    class Watched:
        def __init__(self, obj):
            object.__setattr__(self, "_obj", obj)

        def __getattr__(self, attr):
            assert not conn.in_transaction, f"vCenter read of {attr!r} mid-transaction"
            return getattr(self._obj, attr)

    hyp = _vs_host("hyp1", portgroups=[("PG13", 13)])
    vm = _vs_vm("vm-a", hyp, nics=[_VEthCard("02:00:00:00:0f:03", "PG13")])
    vm.runtime.host = Watched(hyp)
    _vs_stub(monkeypatch, [Watched(hyp)], [Watched(vm)])
    conn.commit()
    VsphereCollector().collect(_vs_settings(clean_env), conn)
    assert conn.in_transaction
    assert conn.execute("SELECT parent FROM devices WHERE name = 'vm-a'"
                        ).fetchone()[0] == "hyp1"


# --- removed gateways, hosts, VLANs leave (#127) ---------------------------

class _OnsGwClient(_OnsClient):
    gateways: list = []
    fail = False

    def get(self, url, **kw):
        if "gateway" in url:
            outer = self

            class R:
                status_code = 200
                text = ""
                def raise_for_status(self_):
                    if outer.fail:
                        raise httpx.HTTPStatusError("boom", request=None, response=None)
                def json(self_): return {"items": outer.gateways}
            return R()
        return super().get(url, **kw)


def test_opnsense_prunes_gateways_the_firewall_stops_reporting(conn, clean_env, monkeypatch):
    from patchbay.collectors.opnsense import OpnsenseCollector
    monkeypatch.setattr(httpx, "Client", _OnsGwClient)
    monkeypatch.setattr(_OnsGwClient, "gateways", [
        {"name": "WAN_OLD", "address": "192.0.2.1", "status_translated": "Offline"},
        {"name": "WAN_KEEP", "address": "192.0.2.2", "status_translated": "Online"}])
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    monkeypatch.setattr(_OnsGwClient, "gateways", [
        {"name": "WAN_KEEP", "address": "192.0.2.2", "status_translated": "Online"},
        {"name": "WAN_NEW", "address": "192.0.2.3", "status_translated": "Online"}])
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    names = {r[0] for r in conn.execute("SELECT name FROM gateways")}
    assert names == {"WAN_KEEP", "WAN_NEW"}


def test_opnsense_gateway_prune_skips_empty_listing_and_other_sources(conn, clean_env, monkeypatch):
    from patchbay.collectors.opnsense import OpnsenseCollector
    now = pdb.now()
    conn.executemany(
        "INSERT INTO gateways (name, address, status, source, last_seen) "
        "VALUES (?, '192.0.2.1', 'up', ?, ?)",
        [("WAN_A", "opnsense", now), ("WAN_PF", "pfsense", now)])
    monkeypatch.setattr(httpx, "Client", _OnsGwClient)
    monkeypatch.setattr(_OnsGwClient, "gateways", [])
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert {r[0] for r in conn.execute("SELECT name FROM gateways")} == {"WAN_A", "WAN_PF"}
    monkeypatch.setattr(_OnsGwClient, "gateways", [
        {"name": "WAN_B", "address": "192.0.2.2", "status_translated": "Online"}])
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert {r[0] for r in conn.execute("SELECT name FROM gateways")} == {"WAN_B", "WAN_PF"}


@pytest.mark.parametrize("raw, translated, word, state", [
    ("none", "Verbunden", "Online", "up"), ("down", "Getrennt", "Offline", "down"),
    ("delay", "Latenz", "Latency", "unknown"), ("loss", "Paketverlust", "Packetloss", "unknown"),
    ("delay+loss", "Latenz, Paketverlust", "Latency, Packetloss", "unknown"),
    ("something new", "Ausstehend", "Pending", "unknown")])
def test_opnsense_gateway_status_doesnt_depend_on_the_firewalls_language(
        conn, clean_env, monkeypatch, raw, translated, word, state):
    """#254: "Getrennt" raised no alert."""
    from patchbay.attention import attention_items, gateway_state
    from patchbay.collectors.opnsense import OpnsenseCollector
    monkeypatch.setattr(httpx, "Client", _OnsGwClient)
    monkeypatch.setattr(_OnsGwClient, "gateways", [
        {"name": "WAN", "address": "192.0.2.1", "status": raw, "loss": "0.0 %",
         "delay": "8.1 ms", "status_translated": translated}])
    settings = _ons_settings(clean_env)
    OpnsenseCollector().collect(settings, conn)
    assert conn.execute("SELECT status FROM gateways").fetchone()[0] == word
    assert gateway_state(word) == state
    alerts = [i["severity"] for i in attention_items(conn, settings)[0]
              if i["rule"] == "gateway-degraded"]
    assert alerts == (["crit"] if raw == "down" else [])


def test_opnsense_gateway_without_a_raw_status_keeps_the_translated_one():
    from patchbay.collectors.opnsense import _gateway_row
    assert _gateway_row({"address": "192.0.2.1", "status_translated": "Offline"}) == (
        "192.0.2.1", "Offline", None, None)


def test_opnsense_tells_an_unmonitored_gateway_from_a_healthy_one(conn, clean_env, monkeypatch):
    """#243: OPNsense answers `none`, "Online" for both, and `~` for no value.
    The raw status decides: the translated one is in the firewall's language."""
    from patchbay.collectors.opnsense import OpnsenseCollector

    def gw(name, status, translated, loss="~", delay="~", address="192.0.2.1"):
        return {"name": name, "address": address, "status": status, "loss": loss,
                "delay": delay, "stddev": delay, "monitor": "~",
                "status_translated": translated}

    monkeypatch.setattr(httpx, "Client", _OnsGwClient)
    monkeypatch.setattr(_OnsGwClient, "gateways", [
        gw("HEALTHY", "none", "Online", "0.0 %", "8.1 ms"),
        gw("UNMONITORED", "none", "Online"),
        gw("UNMONITORED_DE", "none", "Verbunden", address="~"),
        gw("NO_READING", "down", "Offline"),
        gw("FORCED", "force_down", "Offline (forced)"),
        gw("FORCED_DE", "force_down", "Getrennt (erzwungen)"),
        gw("LOSSY", "loss", "Packetloss", "12.0 %", "9.0 ms")])
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert {r["name"]: (r["address"], r["status"], r["loss"], r["delay"])
            for r in conn.execute("SELECT * FROM gateways")} == {
        "HEALTHY": ("192.0.2.1", "Online", "0.0 %", "8.1 ms"),
        "UNMONITORED": ("192.0.2.1", "not monitored", None, None),
        "UNMONITORED_DE": (None, "not monitored", None, None),
        "NO_READING": ("192.0.2.1", "Offline", None, None),
        "FORCED": ("192.0.2.1", "forced down", None, None),
        "FORCED_DE": ("192.0.2.1", "forced down", None, None),
        "LOSSY": ("192.0.2.1", "Packetloss", "12.0 %", "9.0 ms")}


def test_vsphere_retires_hosts_vcenter_no_longer_reports(conn, clean_env, monkeypatch):
    from patchbay.collectors.vsphere import VsphereCollector
    pdb.upsert_device(conn, name="fw1", source="opnsense", role="firewall")
    keep, gone = _vs_host("hyp1"), _vs_host("hyp2")
    _vs_stub(monkeypatch, [keep, gone], [])
    VsphereCollector().collect(_vs_settings(clean_env), conn)
    gid = conn.execute("SELECT id FROM devices WHERE name='hyp2'").fetchone()[0]
    pdb.upsert_interface(conn, device_id=gid, name="vmnic0", mac="02:00:00:00:07:01")
    pdb.upsert_link(conn, a_device="hyp2", a_interface="vmnic0", b_device="sw1",
                    b_interface="1/0/1", source="vsphere-hint")
    pdb.upsert_link(conn, a_device="hyp2", a_interface="vmnic0", b_device="sw1",
                    b_interface="1/0/1", source="lldp")
    _vs_stub(monkeypatch, [keep], [])
    VsphereCollector().collect(_vs_settings(clean_env), conn)
    assert {r[0] for r in conn.execute(
        "SELECT name FROM devices WHERE role='hypervisor'")} == {"hyp1"}
    assert conn.execute("SELECT COUNT(*) FROM interfaces WHERE device_id=?",
                        (gid,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM links WHERE source='vsphere-hint'"
                        ).fetchone()[0] == 0
    assert _link_rows(conn) == []                   # the switch's row too (#549)
    assert "fw1" in get_names(conn)                 # other sources untouched
    _vs_stub(monkeypatch, [], [])                   # empty listing: no wipe
    VsphereCollector().collect(_vs_settings(clean_env), conn)
    assert "hyp1" in get_names(conn)


def test_vsphere_retiring_a_vm_takes_its_link_rows(conn, clean_env, monkeypatch):
    """#549: a guest vCenter deleted takes its discovered link rows along."""
    from patchbay.collectors.vsphere import VsphereCollector
    host = _vs_host("hyp1")
    _vs_stub(monkeypatch, [host], [_vs_vm("vm-keep", host), _vs_vm("vm-gone", host)])
    VsphereCollector().collect(_vs_settings(clean_env), conn)
    for vm, port in (("vm-keep", "p1"), ("vm-gone", "p2")):
        pdb.upsert_link(conn, a_device="sw1", a_interface=port, b_device=vm,
                        b_interface="eth0", source="lldp")
    _vs_stub(monkeypatch, [host], [_vs_vm("vm-keep", host)])
    VsphereCollector().collect(_vs_settings(clean_env), conn)
    assert "vm-gone" not in get_names(conn)
    assert _link_rows(conn) == [("sw1", "p1", "vm-keep", "eth0", "lldp")]


# --- vCenter names vs canonical names, pnics, vmks, hints (#181) -----------

def _vs_poll(monkeypatch, clean_env, conn, hosts, vms, dvpgs=(), aliases=None):
    from patchbay.collectors.vsphere import VsphereCollector
    from patchbay.normalize import normalize
    _vs_stub(monkeypatch, hosts, vms, dvpgs)
    VsphereCollector().collect(_vs_settings(clean_env), conn)
    normalize(conn, aliases)
    return {r["name"]: r["id"] for r in conn.execute("SELECT name, id FROM devices")}


def _hints(conn):
    return sorted(tuple(r) for r in conn.execute(
        "SELECT a_device, a_interface, b_device, b_interface FROM links "
        "WHERE source = 'vsphere-hint'"))


def test_vsphere_host_pnics_and_vmks_split_identity_from_liveness(
        conn, clean_env, monkeypatch):
    """A connected host writes pnic speed and oper status; a notResponding
    one keeps its identity (MACs, addresses) but has no opinion on
    liveness, so the last good values stand. vmk0 lands with its MAC and
    address, and its port group's VLAN is recorded for its MAC."""
    from patchbay.collectors.vsphere import VsphereCollector
    pnics = [_vs_pnic("vmnic0", "02:00:00:00:0a:01", 10_000),
             _vs_pnic("vmnic1", "02:00:00:00:0a:02")]          # no link
    vmk = _vs_vmk("vmk0", "02:00:00:00:0a:10", "192.0.2.5", portgroup="Mgmt")

    def ports():
        return {r["name"]: (r["mac"], r["ip"], r["speed_bps"], r["oper_status"])
                for r in conn.execute(
                    "SELECT i.* FROM interfaces i JOIN devices d "
                    "ON d.id = i.device_id WHERE d.name = 'hyp1'")}

    _vs_stub(monkeypatch, [_vs_host("hyp1", portgroups=[("Mgmt", 10)],
                                    pnic=pnics, vnic=[vmk])], [])
    VsphereCollector().collect(_vs_settings(clean_env), conn)
    live = ports()
    assert live == {
        "vmnic0": ("02:00:00:00:0a:01", None, 10 ** 10, "up"),
        "vmnic1": ("02:00:00:00:0a:02", None, None, "down"),
        "vmk0": ("02:00:00:00:0a:10", "192.0.2.5", None, "up"),
    }
    assert conn.execute("SELECT mgmt_ip FROM devices WHERE name = 'hyp1'"
                        ).fetchone()[0] == "192.0.2.5"
    assert conn.execute("SELECT vid, portgroup FROM vnic_vlans WHERE mac = ?",
                        ("02:00:00:00:0a:10",)).fetchone()[:] == (10, "Mgmt")

    # the same host stops answering: vCenter still serves its cached config
    _vs_stub(monkeypatch, [_vs_host("hyp1", state="notResponding",
                                    portgroups=[("Mgmt", 10)],
                                    pnic=[_vs_pnic("vmnic0", "02:00:00:00:0a:01"),
                                          pnics[1]], vnic=[vmk])], [])
    VsphereCollector().collect(_vs_settings(clean_env), conn)
    assert ports() == live
    assert conn.execute("SELECT status FROM devices WHERE name = 'hyp1'"
                        ).fetchone()[0] == "notResponding"


def test_vsphere_hints_name_the_switch_port_behind_each_pnic(
        conn, clean_env, monkeypatch):
    """CDP gives the switch's device id; LLDP gives its System Name, else
    the chassis id. A host that isn't answering is never asked."""
    from patchbay.collectors.vsphere import VsphereCollector
    hints = [_vs_cdp("vmnic0", "sw1", "1/0/1"),
             _vs_lldp("vmnic1", "1/0/2", chassis="02:00:00:00:0c:01",
                      system_name="sw2"),
             _vs_lldp("vmnic2", "1/0/3", chassis="02:00:00:00:0c:03"),
             _vs_lldp("vmnic3", None, chassis="02:00:00:00:0c:04")]  # no port
    asleep = _vs_host("hyp2", state="notResponding",
                      hints=[_vs_cdp("vmnic0", "sw1", "1/0/9")])
    _vs_stub(monkeypatch, [_vs_host("hyp1", hints=hints), asleep], [])
    summary = VsphereCollector().collect(_vs_settings(clean_env), conn)
    assert _hints(conn) == [
        ("02:00:00:00:0c:03", "1/0/3", "hyp1", "vmnic2"),
        ("hyp1", "vmnic0", "sw1", "1/0/1"),
        ("hyp1", "vmnic1", "sw2", "1/0/2"),
    ]
    assert "3 uplink hints" in summary


def test_vsphere_dvportgroup_vlans_tag_vmks_and_guests(conn, clean_env, monkeypatch):
    """A distributed port group's VLAN reaches the NICs on it, and a trunk
    range is VGT (4095), like a standard group's 4095."""
    from patchbay.collectors.vsphere import VGT_TRUNK, _dvpg_vlan

    def dvpg(key, vlan_id):
        return _ns(key=key, config=_ns(defaultPortConfig=_ns(
            vlan=_ns(vlanId=vlan_id))))

    groups = [dvpg("dvpg-20", 20), dvpg("dvpg-trunk", [_ns(start=0, end=4094)]),
              dvpg("dvpg-empty", [])]
    assert [_dvpg_vlan(g) for g in groups] == [20, VGT_TRUNK, None]
    assert _dvpg_vlan(_ns()) is None

    card = _VEthCard("02:00:00:00:0f:05", None)
    card.backing = _ns(port=_ns(portgroupKey="dvpg-trunk"))
    hyp = _vs_host("hyp1", vnic=[_vs_vmk("vmk1", "02:00:00:00:0a:11",
                                         "192.0.2.6", dvpg="dvpg-20")])
    _vs_poll(monkeypatch, clean_env, conn, [hyp], [_vs_vm("vm-a", hyp, nics=[card])],
             dvpgs=groups)
    assert {r["mac"]: r["vid"] for r in conn.execute("SELECT * FROM vnic_vlans")} == {
        "02:00:00:00:0a:11": 20, "02:00:00:00:0f:05": VGT_TRUNK}


def test_vsphere_failed_connect_restores_the_socket_timeout(
        conn, clean_env, monkeypatch):
    """The 30 s default is process-wide (the web server runs polls from
    /ops), so a connect that fails must put the old value back."""
    import socket
    from patchbay.collectors.vsphere import VsphereCollector
    _vs_stub(monkeypatch, [], [])

    def refuse(**kw):
        raise OSError("connection refused")
    monkeypatch.setattr(sys.modules["pyVim.connect"], "SmartStubAdapter", refuse)
    before = socket.getdefaulttimeout()
    with pytest.raises(OSError):
        VsphereCollector().collect(_vs_settings(clean_env), conn)
    assert socket.getdefaulttimeout() == before


def test_vsphere_fqdn_names_keep_their_rows_across_polls(conn, clean_env, monkeypatch):
    """normalize stores "esx1" for vCenter's "esx1.example.net" and "web-01"
    for "Web-01". Retirement compared vCenter's spelling with the stored
    name, so every poll deleted the host and VM rows and the host's uplink
    hint, and re-created the rows (#181)."""
    sw = pdb.upsert_device(conn, name="sw1", source="librenms", role="switch")
    pdb.upsert_interface(conn, device_id=sw, name="1/0/1")
    nic = _vs_pnic("vmnic0", "02:00:00:00:0a:01", 10_000)
    heard = _vs_host("esx1.example.net", pnic=[nic],
                     hints=[_vs_cdp("vmnic0", "sw1", "1/0/1")])
    # IP-named hosts and version-named VMs must stay apart, as ever
    by_ip = [_vs_host("192.0.2.21"), _vs_host("192.0.2.22")]
    vms = [_vs_vm("Web-01", heard), _vs_vm("ubuntu-22.04", by_ip[0]),
           _vs_vm("ubuntu-22.10", by_ip[1])]
    first = _vs_poll(monkeypatch, clean_env, conn, [heard, *by_ip], vms)
    expected = {"sw1", "esx1", "web-01", "192.0.2.21", "192.0.2.22",
                "ubuntu-22.04", "ubuntu-22.10"}
    assert set(first) == expected
    assert _hints(conn) == [("esx1", "vmnic0", "sw1", "1/0/1")]

    # CDP is heard for ~60 s per advertisement, so the next poll is silent
    silent = _vs_host("esx1.example.net", pnic=[nic])
    vms[0] = _vs_vm("Web-01", silent)
    second = _vs_poll(monkeypatch, clean_env, conn, [silent, *by_ip], vms)
    assert second == first                          # same rows, same ids
    assert _hints(conn) == [("esx1", "vmnic0", "sw1", "1/0/1")]
    row = conn.execute("SELECT parent FROM devices WHERE name = 'web-01'").fetchone()
    assert row["parent"] == "esx1"
    hid = first["esx1"]
    assert conn.execute("SELECT speed_bps FROM interfaces WHERE device_id = ? "
                        "AND name = 'vmnic0'", (hid,)).fetchone()[0] == 10 ** 10

    # a host vCenter really stops reporting still leaves, hint and all
    _vs_poll(monkeypatch, clean_env, conn, by_ip, vms[1:])
    assert {"esx1", "web-01"}.isdisjoint(get_names(conn))
    assert _hints(conn) == []


def test_vsphere_ignores_aliases_the_first_dot_rule_left(conn, clean_env, monkeypatch):
    """A database last normalized before the first-dot rule was retired
    still holds its aliases ("192.0.2.21" -> "192") when the collector
    runs. They must not merge IP-named hosts or version-named VMs again,
    even for one poll."""
    pdb.upsert_device(conn, name="192", source="vsphere", role="hypervisor")
    pdb.upsert_device(conn, name="ubuntu-22", source="vsphere", role="vm",
                      parent="192")
    conn.executemany("INSERT INTO aliases (alias, canonical) VALUES (?, ?)", [
        ("192.0.2.21", "192"), ("192.0.2.22", "192"),
        ("ubuntu-22.04", "ubuntu-22"), ("ubuntu-22.10", "ubuntu-22")])
    hosts = [_vs_host(ip, hints=[_vs_cdp("vmnic0", "sw1", f"1/0/{i}")])
             for i, ip in ((1, "192.0.2.21"), (2, "192.0.2.22"))]
    vms = [_vs_vm("ubuntu-22.04", hosts[0]), _vs_vm("ubuntu-22.10", hosts[1])]
    names = _vs_poll(monkeypatch, clean_env, conn, hosts, vms)
    assert set(names) == {"192.0.2.21", "192.0.2.22", "ubuntu-22.04", "ubuntu-22.10"}
    assert _hints(conn) == [("192.0.2.21", "vmnic0", "sw1", "1/0/1"),
                            ("192.0.2.22", "vmnic0", "sw1", "1/0/2")]


def test_vsphere_leaves_another_collectors_row_to_the_merge(
        conn, clean_env, monkeypatch):
    """When LibreNMS owns "esx1", vCenter's "esx1.example.net" is still
    written under vCenter's name, and normalize merges the two by source
    priority (the collector contract): the row stays LibreNMS's."""
    pdb.upsert_device(conn, name="esx1", source="librenms", role="hypervisor",
                      vendor="ACME")
    hyp = _vs_host("esx1.example.net")
    for _ in range(2):
        names = _vs_poll(monkeypatch, clean_env, conn, [hyp], [_vs_vm("vm-a", hyp)])
        assert set(names) == {"esx1", "vm-a"}
        row = conn.execute("SELECT * FROM devices WHERE name = 'esx1'").fetchone()
        assert (row["source"], row["model"]) == ("librenms", "Rack1")
        assert conn.execute("SELECT parent FROM devices WHERE name = 'vm-a'"
                            ).fetchone()[0] == "esx1"


def test_vsphere_guest_named_in_another_case_stays_its_own_collectors(
        conn, clean_env, monkeypatch):
    """vCenter calls the firewall VM "FW1"; its own collector calls it
    "fw1". The guest must be recognized as that network device, so vCenter
    never adds "Network adapter N" rows beside vmx0 (#181)."""
    fw = pdb.upsert_device(conn, name="fw1", source="opnsense", role="firewall",
                           status="up")
    pdb.upsert_interface(conn, device_id=fw, name="vmx0",
                         mac="02:00:00:00:0f:03", oper_status="up")
    hyp = _vs_host("hyp1.example.net", portgroups=[("PG13", 13)])
    vm = _vs_vm("FW1", hyp, nics=[_VEthCard("02:00:00:00:0f:03", "PG13")])
    for _ in range(2):
        _vs_poll(monkeypatch, clean_env, conn, [hyp], [vm])
    row = conn.execute("SELECT * FROM devices WHERE name = 'fw1'").fetchone()
    assert (row["source"], row["role"], row["parent"]) == ("opnsense", "firewall", "hyp1")
    assert [r[0] for r in conn.execute(
        "SELECT name FROM interfaces WHERE device_id = ?", (row["id"],))] == ["vmx0"]
    assert conn.execute("SELECT vid FROM vnic_vlans WHERE mac = '02:00:00:00:0f:03'"
                        ).fetchone()[0] == 13


def _vs_nics(*numbers, macs=True):
    cards = [_VEthCard(f"02:00:00:00:0e:0{n}" if macs else None, "VM Network")
             for n in numbers]
    for n, card in zip(numbers, cards):
        card.deviceInfo = _ns(label=f"Network adapter {n}")
    return [_ns(key=100), *cards]       # a VM has a controller too


def _vs_rows(conn, dev):
    return sorted(r[0] for r in conn.execute(
        "SELECT i.name FROM interfaces i JOIN devices d ON d.id = i.device_id "
        "WHERE d.name = ?", (dev,)))


def test_vsphere_keeps_adapter_vlans_when_it_lists_nothing(conn, clean_env, monkeypatch):
    """No host and no VM is a vCenter that didn't answer, not an empty one."""
    pdb.save_adapter_vlans(conn, source="vsphere", rows=[("02:00:00:00:0e:01", 20, "pg")])
    _vs_poll(monkeypatch, clean_env, conn, [], [])
    assert conn.execute("SELECT COUNT(*) FROM vnic_vlans").fetchone()[0] == 1
    _vs_poll(monkeypatch, clean_env, conn, [_vs_host("esx1")], [])
    assert conn.execute("SELECT COUNT(*) FROM vnic_vlans").fetchone()[0] == 0


@pytest.mark.parametrize("vc_name", ["vm-a", "vm-a.example.net"])
@pytest.mark.parametrize("source", ["vsphere", "librenms"])
def test_vsphere_removed_adapter_leaves_the_vm(conn, clean_env, monkeypatch, vc_name, source):
    """#273: also on another collector's row for the VM, which keeps the
    interfaces that this collector reports."""
    hyp = _vs_host("hyp1")
    if source != "vsphere":
        pdb.upsert_device(conn, name="vm-a", source=source, status="up")
    poll = lambda nics: _vs_poll(monkeypatch, clean_env, conn, [hyp],
                                 [_vs_vm(vc_name, hyp, nics=nics),
                                  _vs_vm("vm-b", hyp, nics=_vs_nics(2))])
    ids = poll(_vs_nics(1, 2))
    pdb.upsert_interface(conn, device_id=ids["vm-a"], name="ens192", mac="02:00:00:00:0e:01")
    poll(_vs_nics(1, 2))
    assert _vs_rows(conn, "vm-a") == ["Network adapter 1", "Network adapter 2", "ens192"]
    poll(_vs_nics(1))
    assert _vs_rows(conn, "vm-a") == ["Network adapter 1", "ens192"]
    assert _vs_rows(conn, "vm-b") == ["Network adapter 2"]
    poll(_vs_nics())                    # the last one
    assert _vs_rows(conn, "vm-a") == ["ens192"]


@pytest.mark.parametrize("stored", [None, "librenms"])
@pytest.mark.parametrize("names", [("vm-a", "vm-a"), ("vm-a.example.net",) * 2,
                                   ("VM-A", "vm-a.example.net"), ("vm-a", "VM-A")])
@pytest.mark.parametrize("read", [True, False])
def test_vsphere_vms_that_share_a_name_keep_each_others_adapters(
        conn, clean_env, monkeypatch, stored, names, read):
    """In different folders, or apart only by domain or case: one device."""
    hyp = _vs_host("hyp1")
    if stored:
        pdb.upsert_device(conn, name="vm-a", source=stored, status="up")
    both = ["Network adapter 1", "Network adapter 2"]
    for order in (1, -1) * 2:
        vms = [_vs_vm(n, hyp, nics=_vs_nics(*nics))
               for n, nics in zip(names, ((1, 2), (1,)))][::order]
        for _ in range(2):
            _vs_poll(monkeypatch, clean_env, conn, [hyp], vms)
            assert _vs_rows(conn, "vm-a") == both
        if not read:        # vCenter can't read the one with two adapters
            vms[::order][0].config = None
            _vs_poll(monkeypatch, clean_env, conn, [hyp], vms)
            assert _vs_rows(conn, "vm-a") == both


def test_vsphere_keeps_the_adapters_it_has_no_news_of(conn, clean_env, monkeypatch):
    hyp = _vs_host("hyp1")
    vm = _vs_vm("vm-a", hyp, nics=_vs_nics(1, 2))
    both = ["Network adapter 1", "Network adapter 2"]
    _vs_poll(monkeypatch, clean_env, conn, [hyp], [vm])
    # vCenter can't read the VM: no hardware, or no config at all
    vm.config.hardware.device = []
    _vs_poll(monkeypatch, clean_env, conn, [hyp], [vm])
    assert _vs_rows(conn, "vm-a") == both
    vm.config = None
    _vs_poll(monkeypatch, clean_env, conn, [hyp], [vm])
    assert _vs_rows(conn, "vm-a") == both
    # an adapter without a MAC address is still an adapter
    vm = _vs_vm("vm-a", hyp, nics=_vs_nics(1, 2, macs=False))
    _vs_poll(monkeypatch, clean_env, conn, [hyp], [vm])
    assert _vs_rows(conn, "vm-a") == both


def test_vsphere_firewall_vm_keeps_no_removed_adapter(conn, clean_env, monkeypatch):
    """Written before the firewall's own collector was configured, and
    removed from the VM since."""
    fw = pdb.upsert_device(conn, name="fw1", source="opnsense", role="firewall",
                           status="up")
    for name in ("vmx0", "Network adapter 1", "Network adapter 2"):
        pdb.upsert_interface(conn, device_id=fw, name=name)
    hyp = _vs_host("hyp1")
    _vs_poll(monkeypatch, clean_env, conn, [hyp], [_vs_vm("FW1", hyp, nics=_vs_nics(1))])
    assert _vs_rows(conn, "fw1") == ["vmx0"]


def _vs_esx(name="esx1", pnics=(0, 1), vmks=(0, 1), **kw):
    """A host with vmnic<n> and vmk<n> for each number."""
    return _vs_host(
        name, portgroups=[("Storage", 20)],
        pnic=[_vs_pnic(f"vmnic{n}", f"02:00:00:00:0a:0{n}", 10_000) for n in pnics],
        vnic=[_vs_vmk(f"vmk{n}", f"02:00:00:00:0b:0{n}", f"192.0.2.1{n}", "Storage")
              for n in vmks], **kw)


_ESX_PORTS = ["vmk0", "vmk1", "vmnic0", "vmnic1"]


@pytest.mark.parametrize("vc_name", ["esx1", "ESX1", "esx1.example.net"])
@pytest.mark.parametrize("source", ["vsphere", "librenms"])
def test_vsphere_removed_port_leaves_the_host(conn, clean_env, monkeypatch, vc_name, source):
    """#279: with what refers to it, and also on another collector's row for
    the host. Another host's ports, and any other port, stay."""
    if source != "vsphere":
        pdb.upsert_device(conn, name="esx1", source=source, status="up")
    poll = lambda *hosts: _vs_poll(monkeypatch, clean_env, conn, hosts, [])
    hints = [_vs_cdp("vmnic0", "sw1", "1/0/1"), _vs_cdp("vmnic1", "sw1", "1/0/2")]
    other = _vs_esx("esx2")
    ids = poll(_vs_esx(vc_name, hints=hints), other)
    pdb.upsert_interface(conn, device_id=ids["esx1"], name="vSwitch0")
    poll(_vs_esx(vc_name), other)
    assert _vs_rows(conn, "esx1") == ["vSwitch0", *_ESX_PORTS]
    tagged = lambda: [r[0] for r in conn.execute(
        "SELECT interface FROM port_vlans WHERE device = 'esx1' ORDER BY interface")]
    assert tagged() == ["vmk0", "vmk1"]
    poll(_vs_esx(vc_name, pnics=[0], vmks=[0]), other)
    assert _vs_rows(conn, "esx1") == ["vSwitch0", "vmk0", "vmnic0"]
    assert _vs_rows(conn, "esx2") == _ESX_PORTS
    assert _hints(conn) == [("esx1", "vmnic0", "sw1", "1/0/1")]
    assert tagged() == ["vmk0"]


@pytest.mark.parametrize("vc_name", ["198.51.100.5", "Rack-Host.example.net"])
def test_vsphere_removed_port_of_a_host_known_by_an_alias_takes_its_cable(
        conn, clean_env, monkeypatch, vc_name):
    """#286: normalize had moved the cable to the device's own name."""
    from patchbay.normalize import canonical_name
    pdb.upsert_device(conn, name="esx1", source="librenms", status="up")
    other = _vs_esx("esx2", hints=[_vs_cdp("vmnic1", "sw1", "1/0/4")])
    poll = lambda *hosts: _vs_poll(monkeypatch, clean_env, conn, hosts, [],
                                   aliases={canonical_name(vc_name): "esx1", vc_name: "esx1"})
    far = ("esx2", "vmnic1", "sw1", "1/0/4")
    # the switch can sort before or after the host
    poll(_vs_esx(vc_name, hints=[_vs_cdp("vmnic0", "sw1", "1/0/1"),
                                 _vs_cdp("vmnic1", "core1", "1/0/2")]), other)
    poll(_vs_esx(vc_name), other)
    assert _hints(conn) == [("core1", "1/0/2", "esx1", "vmnic1"),
                            ("esx1", "vmnic0", "sw1", "1/0/1"), far]
    poll(_vs_esx(vc_name, pnics=[0]), other)
    assert _hints(conn) == [("esx1", "vmnic0", "sw1", "1/0/1"), far]
    poll(other)                                     # the host itself is removed
    assert _hints(conn) == [far]


@pytest.mark.parametrize("second, kept", [
    (_vs_esx("esx1"), True), (_vs_esx("esx1", state="notResponding"), True),
    (_vs_esx("esx1", pnics=[0]), False)], ids=["has it", "unread", "doesn't have it"])
@pytest.mark.parametrize("swap", [False, True])
def test_vsphere_cable_stays_while_another_host_of_the_device_has_the_port(
        conn, clean_env, monkeypatch, second, kept, swap):
    """Whichever of the two has the device's own name."""
    import copy
    first, second = "198.51.100.5", copy.deepcopy(second)
    if swap:
        first, second.name = second.name, first
    poll = lambda *hosts: _vs_poll(monkeypatch, clean_env, conn, hosts, [],
                                   aliases={"198.51.100.5": "esx1"})
    cable = ("esx1", "vmnic1", "sw1", "1/0/2")
    poll(_vs_esx(first, hints=[_vs_cdp("vmnic1", "sw1", "1/0/2")]), second)
    assert _hints(conn) == [cable]
    poll(_vs_esx(first, pnics=[0]), second)
    assert _hints(conn) == ([cable] if kept else [])


def test_vsphere_removed_usb_port_leaves_and_a_switchs_cable_stays(
        conn, clean_env, monkeypatch):
    esx = _vs_poll(monkeypatch, clean_env, conn, [_vs_esx()], [])["esx1"]
    pdb.upsert_interface(conn, device_id=esx, name="vusb0")
    pdb.upsert_link(conn, a_device="esx1", a_interface="vmnic1", b_device="sw1",
                    b_interface="1/0/2", source="lldp")
    _vs_poll(monkeypatch, clean_env, conn, [_vs_esx(pnics=[0])], [])
    assert _vs_rows(conn, "esx1") == ["vmk0", "vmk1", "vmnic0"]
    assert [r[0] for r in conn.execute("SELECT source FROM links")] == ["lldp"]


def test_vsphere_keeps_the_host_ports_it_has_no_news_of(conn, clean_env, monkeypatch):
    poll = lambda host: _vs_poll(monkeypatch, clean_env, conn, [host], [])
    poll(_vs_esx())
    unread = [_vs_esx(pnics=[0], vmks=[0], state="notResponding"),
              _vs_esx(pnics=[0], vmks=[0], state="disconnected"),
              _vs_esx(pnics=[]), _vs_esx(vmks=[]), _vs_esx(), _vs_esx()]
    unread[-2].config.network = None
    unread[-1].config = None
    for host in unread:
        poll(host)
        assert _vs_rows(conn, "esx1") == _ESX_PORTS


@pytest.mark.parametrize("field", [
    {"ifindex": 2}, {"admin_status": "up"}, {"description": ""}, {"ip6": "2001:db8::1"},
    {"in_bps": 0}, {"out_bps": 0}], ids=lambda f: next(iter(f)))
def test_vsphere_keeps_a_host_port_that_another_source_reports(
        conn, clean_env, monkeypatch, field):
    """LibreNMS names an ESXi host's ports as vCenter does."""
    esx = pdb.upsert_device(conn, name="esx1", source="librenms", status="up")
    pdb.upsert_interface(conn, device_id=esx, name="vmnic1", **field)
    for host in (_vs_esx("esx1.example.net"),
                 *[_vs_esx("esx1.example.net", pnics=[0], vmks=[0])] * 2):
        _vs_poll(monkeypatch, clean_env, conn, [host], [])
    assert _vs_rows(conn, "esx1") == ["vmk0", "vmnic0", "vmnic1"]


@pytest.mark.parametrize("stored", [None, "librenms"])
@pytest.mark.parametrize("state", ["connected", "notResponding"])
def test_vsphere_hosts_that_share_a_name_keep_each_others_ports(
        conn, clean_env, monkeypatch, stored, state):
    """Apart only by domain: one device."""
    if stored:
        pdb.upsert_device(conn, name="esx1", source=stored, status="up")
    both = [_vs_esx("esx1.a.example.net"),
            _vs_esx("esx1.b.example.net", pnics=[0], vmks=[0])]
    _vs_poll(monkeypatch, clean_env, conn, both, [])
    both[0].runtime.connectionState = state
    if state != "connected":            # what vCenter last knew isn't news
        both[0].config = None
    for order in (1, -1) * 2:
        _vs_poll(monkeypatch, clean_env, conn, both[::order], [])
        assert _vs_rows(conn, "esx1") == _ESX_PORTS


def test_oxidized_replaces_config_device_vlans_on_each_parse(conn, clean_env, monkeypatch):
    from patchbay.collectors.oxidized import OxidizedCollector
    monkeypatch.setattr(httpx, "Client", _OxClient)
    monkeypatch.setattr(_OxClient, "config",
                        "vlan 22 name lab\n tagged ethe 1/1/1\nvlan 30 name old\n"
                        " tagged ethe 1/1/2\n")
    OxidizedCollector().collect(_ox_settings(clean_env), conn)
    dv = lambda: {(r["vid"], r["source"]) for r in conn.execute(
        "SELECT * FROM device_vlans WHERE device='sw1'")}
    assert (30, "config") in dv()
    conn.execute("INSERT INTO device_vlans (device, vid, source) "
                 "VALUES ('sw1', 99, 'qbridge')")
    monkeypatch.setattr(_OxClient, "config", "vlan 22 name lab\n tagged ethe 1/1/1\n")
    OxidizedCollector().collect(_ox_settings(clean_env), conn)
    assert (30, "config") not in dv() and (22, "config") in dv()
    assert (99, "qbridge") in dv()                  # a live report survives
    assert conn.execute("SELECT COUNT(*) FROM vlans WHERE vid=30").fetchone()[0] == 0


def test_pfsense_gateway_delay_is_latency_not_jitter(conn, clean_env, monkeypatch):
    from patchbay.collectors.pfsense import PfsenseCollector

    class Client(PfClient):
        def get(self, url, **kw):
            if url.endswith("status/gateways"):
                return PfResponse([
                    {"name": "WAN_DHCP", "interface": "igc0", "status": "online",
                     "monitorip": "203.0.113.1", "delay": "12.3ms", "stddev": "0.4ms"}])
            return super().get(url, **kw)

    monkeypatch.setattr(httpx, "Client", Client)
    PfsenseCollector().collect(_pf_settings(clean_env), conn)
    assert conn.execute("SELECT delay FROM gateways WHERE name='WAN_DHCP'"
                        ).fetchone()[0] == "12.3ms"
    monkeypatch.setattr(httpx, "Client", PfClient)  # no delay field: stddev fallback
    PfsenseCollector().collect(_pf_settings(clean_env), conn)
    assert conn.execute("SELECT delay FROM gateways WHERE name='WAN_DHCP'"
                        ).fetchone()[0] == "1.2"


def test_pfsense_tells_an_unmonitored_gateway_from_a_healthy_one(conn, clean_env, monkeypatch):
    """#243: pfSense answers `online` for both. Only a monitored one has a
    reading, and 0 is one."""
    from patchbay.collectors.pfsense import PfsenseCollector

    def gw(name, status, loss, delay, substatus="none", monitorip="203.0.113.1"):
        return {"name": name, "srcip": "203.0.113.9", "monitorip": monitorip,
                "delay": delay, "stddev": delay, "loss": loss, "status": status,
                "substatus": substatus}

    class Client(PfClient):
        def get(self, url, **kw):
            if url.endswith("status/gateways"):
                return PfResponse([
                    gw("HEALTHY", "online", 0.0, 0.0),
                    gw("UNMONITORED", "online", None, None),
                    gw("NO_ADDRESS", "online", None, None, monitorip="none"),
                    gw("FORCED", "down", 0.0, 8.1, "force_down"),
                    gw("DOWN", "down", 100.0, 0.0, "highloss")])
            return super().get(url, **kw)

    monkeypatch.setattr(httpx, "Client", Client)
    PfsenseCollector().collect(_pf_settings(clean_env), conn)
    assert {r["name"]: (r["address"], r["status"], r["loss"], r["delay"])
            for r in conn.execute("SELECT * FROM gateways")} == {
        "HEALTHY": ("203.0.113.1", "up", "0.0", "0.0"),
        "UNMONITORED": ("203.0.113.1", "not monitored", None, None),
        "NO_ADDRESS": (None, "not monitored", None, None),
        "FORCED": ("203.0.113.1", "forced down", "0.0", "8.1"),
        "DOWN": ("203.0.113.1", "down", "100.0", "0.0")}


def test_opnsense_failed_gateway_fetch_prunes_nothing(conn, clean_env, monkeypatch):
    from patchbay.collectors.opnsense import OpnsenseCollector
    conn.execute("INSERT INTO gateways (name, address, status, source, last_seen) "
                 "VALUES ('WAN_A', '192.0.2.1', 'up', 'opnsense', ?)", (pdb.now(),))
    monkeypatch.setattr(httpx, "Client", _OnsGwClient)
    monkeypatch.setattr(_OnsGwClient, "gateways", [
        {"name": "WAN_B", "address": "192.0.2.2", "status_translated": "Online"}])
    monkeypatch.setattr(_OnsGwClient, "fail", True)
    with pytest.raises(Exception):
        OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert [r[0] for r in conn.execute("SELECT name FROM gateways")] == ["WAN_A"]


def test_config_keep_none_trims_nothing(conn):
    from patchbay.collectors import opnsense as ons
    for i in range(60):
        ons.save_config_revision(
            conn, "fw1", _CFG_XML.replace("allow lan", f"rule {i}"), keep=None)
    assert conn.execute("SELECT COUNT(*) FROM config_revisions").fetchone()[0] == 60


# --- LibreNMS: LLDP ingestion, failure handling, and listing shapes (#207) ----

# LibreNMS answers an empty listing (resources/links, vlans, fdb; a device's
# ports) with 404 and its api_error() envelope, not 200 with an empty list
def _lnms_empty(message="Links do not exist"):
    return 404, {"status": "error", "message": message}


class _LnmsFake:
    """LibreNMS API stub answering real httpx.Responses. `routes` maps a
    path under /api/v0/ (query dropped) to (status, body) or to an
    exception to raise; a path not listed answers LibreNMS's own 404."""
    routes: dict = {}

    def __init__(self, *a, **k): pass
    def __enter__(self): return self
    def __exit__(self, *a): return False

    def get(self, url, **kw):
        path = url.split("/api/v0/", 1)[1].split("?", 1)[0]
        ans = type(self).routes.get(
            path, _lnms_empty("This API route doesn't exist."))
        if isinstance(ans, Exception):
            raise ans
        status, body = ans
        req = httpx.Request("GET", url)
        if isinstance(body, str):
            return httpx.Response(status, text=body, request=req)
        return httpx.Response(status, json=body, request=req)


def _lnms_dev(device_id, name):
    return {"device_id": device_id, "sysName": name, "os": "netgear",
            "status": 1, "disabled": 0}


def _lnms_port(port_id, ifname, oper="up"):
    return {"port_id": port_id, "ifName": ifname, "ifOperStatus": oper,
            "ifAdminStatus": "up"}


def _lnms_routes(devices, ports, *, links=(), vlans=(), fdb=()):
    """routes for _LnmsFake: devices [(id, name)], ports {id: [port]}; an
    empty resource answers the way LibreNMS does, 404 with its envelope."""
    routes = {"devices": (200, {"status": "ok", "devices": [
        _lnms_dev(i, n) for i, n in devices]})}
    for i, p in ports.items():
        routes[f"devices/{i}/ports"] = ((200, {"status": "ok", "ports": p})
                                        if p else _lnms_empty("No ports found"))
    for key, path, rows in (("links", "resources/links", links),
                            ("vlans", "resources/vlans", vlans),
                            ("ports_fdb", "resources/fdb", fdb)):
        routes[path] = ((200, {"status": "ok", key: list(rows)}) if rows
                        else _lnms_empty())
    return routes


def _lnms_collect(conn, clean_env, monkeypatch, routes):
    from patchbay.collectors.librenms import LibreNmsCollector
    monkeypatch.setattr(_LnmsFake, "routes", routes)
    monkeypatch.setattr(httpx, "Client", _LnmsFake)
    return LibreNmsCollector().collect(_lnms_settings(clean_env), conn)


def _lldp_rows(conn):
    return {(r["a_device"], r["a_interface"], r["b_device"], r["b_interface"])
            for r in conn.execute("SELECT * FROM links WHERE source = 'lldp'")}


def test_librenms_keeps_which_protocol_heard_a_neighbor(conn, clean_env, monkeypatch):
    # sw2 passes srv1's CDP on (#678)
    link = {"local_device_id": 1, "local_port_id": 11}
    _lnms_collect(conn, clean_env, monkeypatch, _lnms_routes(
        [(1, "sw1")], {1: [_lnms_port(11, "1/0/1")]}, links=[
            {**link, "remote_hostname": "sw2", "remote_port": "1/0/2", "protocol": "lldp"},
            {**link, "remote_hostname": "srv1", "remote_port": "vmnic0", "protocol": "cdp"}]))
    assert {tuple(r) for r in conn.execute(
        "SELECT device, interface, neighbor, neighbor_interface, protocol "
        "FROM neighbor_reports")} == {
            ("sw1", "1/0/1", "sw2", "1/0/2", "lldp"),
            ("sw1", "1/0/1", "srv1", "vmnic0", "cdp")}
    from patchbay.normalize import normalize
    normalize(conn)
    assert _lldp_rows(conn) == {("sw1", "1/0/1", "sw2", "1/0/2")}


def test_librenms_lldp_links_are_ingested(conn, clean_env, monkeypatch):
    """Each LLDP row becomes a links row: the local port resolved through
    the ports listing (its id when the listing lacks it), the remote named
    by hostname or by LibreNMS device id, a MAC-address port id read as
    unknown, and a device's LLDP echo of itself dropped."""
    routes = _lnms_routes(
        [(1, "sw1"), (2, "sw2")],
        {1: [_lnms_port(11, "1/0/1"), _lnms_port(12, "1/0/2")],
         2: [_lnms_port(21, "ethernet1/1/1")]},
        links=[
            # a normal row: remote named by hostname and port name
            {"local_device_id": 1, "local_port_id": 11,
             "remote_hostname": "sw2", "remote_port": "ethernet1/1/2"},
            # the port-id TLV carries a MAC address: the port is unknown
            {"local_device_id": 1, "local_port_id": 12,
             "remote_hostname": "ap1.example.net",
             "remote_port": "02:00:00:00:00:aa"},
            # no hostname: the remote is the LibreNMS device it names
            {"local_device_id": 2, "local_port_id": 21,
             "remote_hostname": None, "remote_device_id": 1,
             "remote_port": "1/0/3"},
            # a port the ports listing doesn't carry: named by its id
            {"local_device_id": 2, "local_port_id": 99,
             "remote_hostname": "srv1", "remote_port": "eth0"},
            # a device's LLDP echo of its own port
            {"local_device_id": 1, "local_port_id": 11,
             "remote_hostname": "sw1", "remote_port": "1/0/1"},
        ])
    summary = _lnms_collect(conn, clean_env, monkeypatch, routes)
    assert "4 lldp links" in summary
    assert _lldp_rows(conn) == {
        ("sw1", "1/0/1", "sw2", "ethernet1/1/2"),
        ("ap1.example.net", "?", "sw1", "1/0/2"),
        ("sw1", "1/0/3", "sw2", "ethernet1/1/1"),
        ("srv1", "eth0", "sw2", "99"),
    }


def _lnms_three_switches(sw2_ports):
    """sw1, sw2 and sw3, one port and one FDB entry each, with an LLDP row
    from sw2; sw2's ports request answers `sw2_ports`."""
    routes = _lnms_routes(
        [(1, "sw1"), (2, "sw2"), (3, "sw3")],
        {1: [_lnms_port(11, "1/0/1")], 3: [_lnms_port(31, "1/0/1")]},
        links=[{"local_device_id": 2, "local_port_id": 21,
                "remote_hostname": "sw1", "remote_port": "1/0/1"}],
        fdb=[{"port_id": p, "mac_address": f"02000000000{p % 10}"}
             for p in (11, 21, 31)])
    routes["devices/2/ports"] = sw2_ports
    return routes


def _iface_status(conn):
    return {(r["device"], r["name"]): r["oper_status"] for r in conn.execute(
        "SELECT d.name AS device, i.name, i.oper_status FROM interfaces i "
        "JOIN devices d ON d.id = i.device_id")}


def test_librenms_one_failing_device_keeps_the_rest(conn, clean_env, monkeypatch):
    """One device's ports request failing skips that device, not the whole
    collection: the others refresh, the failed one keeps its interfaces and
    FDB rows from the last good poll, and the summary names it."""
    good = (200, {"status": "ok", "ports": [_lnms_port(21, "1/0/1")]})
    _lnms_collect(conn, clean_env, monkeypatch, _lnms_three_switches(good))
    assert _fdb_devices(conn) == ["sw1", "sw2", "sw3"]
    assert ("sw1", "1/0/1", "sw2", "1/0/1") in _lldp_rows(conn)

    routes = _lnms_three_switches(httpx.ReadTimeout("timed out"))
    routes["devices/1/ports"] = (200, {"status": "ok", "ports": [
        _lnms_port(11, "1/0/1", oper="down")]})
    routes["resources/fdb"] = (200, {"status": "ok", "ports_fdb": [
        {"port_id": 31, "mac_address": "020000000001"}]})
    conn.execute("DELETE FROM links")
    summary = _lnms_collect(conn, clean_env, monkeypatch, routes)

    assert "sw2" in summary and "ReadTimeout" in summary
    assert _iface_status(conn) == {("sw1", "1/0/1"): "down",
                                   ("sw2", "1/0/1"): "up",
                                   ("sw3", "1/0/1"): "up"}
    # sw1's and sw3's FDB rows are replaced; sw2's stand until it answers
    assert _fdb_devices(conn) == ["sw2", "sw3"]
    # an LLDP row from sw2 can't name its port without the listing: no
    # row under the port's numeric id
    assert _lldp_rows(conn) == set()


def test_librenms_every_device_failing_fails_the_poll(conn, clean_env, monkeypatch):
    routes = _lnms_three_switches(httpx.ReadTimeout("timed out"))
    for i in (1, 3):
        routes[f"devices/{i}/ports"] = httpx.ConnectError("refused")
    with pytest.raises(httpx.HTTPError):
        _lnms_collect(conn, clean_env, monkeypatch, routes)


def test_librenms_failing_device_summary_names_each_error(conn, clean_env,
                                                          monkeypatch):
    """A refused or malformed ports answer skips that device like a timeout,
    and the summary says which, with no URL."""
    routes = _lnms_routes(
        [(1, "sw1"), (2, "sw2"), (3, "sw3")],
        {1: [_lnms_port(11, "1/0/1")], 2: [_lnms_port(21, "1/0/1")],
         3: [_lnms_port(31, "1/0/1")]})
    routes["devices/1/ports"] = (500, {"status": "error", "message": "boom"})
    routes["devices/3/ports"] = (200, {"status": "ok", "ports": "none"})
    summary = _lnms_collect(conn, clean_env, monkeypatch, routes)
    assert summary.startswith("3 devices, 1 port")
    assert "sw1 (HTTP 500), sw3 (malformed answer)" in summary
    assert "librenms.example.net" not in summary


def _counting(monkeypatch):
    """Count _LnmsFake's requests."""
    calls = []
    real = _LnmsFake.get

    def get(self, url, **kw):
        calls.append(url)
        return real(self, url, **kw)
    monkeypatch.setattr(_LnmsFake, "get", get)
    return calls


def _lnms_switches(n):
    return _lnms_routes([(i, f"sw{i}") for i in range(1, n + 1)],
                        {i: [_lnms_port(i * 10, "1/0/1")] for i in range(1, n + 1)})


@pytest.mark.parametrize("error", [httpx.ConnectError("refused"),
                                   httpx.ConnectTimeout("timed out"),
                                   httpx.PoolTimeout("no connection")])
def test_librenms_unreachable_fails_at_once(conn, clean_env, monkeypatch, error):
    """LibreNMS unreachable after answering the device listing fails the
    poll on the first ports request, not after every device's timeout."""
    routes = _lnms_switches(20)
    for i in range(1, 21):
        routes[f"devices/{i}/ports"] = error
    calls = _counting(monkeypatch)
    with pytest.raises(type(error)):
        _lnms_collect(conn, clean_env, monkeypatch, routes)
    assert len(calls) == 2


def test_librenms_failures_in_a_row_fail_the_poll(conn, clean_env, monkeypatch):
    """Three ports requests failing in a row means LibreNMS stopped
    answering: the poll fails after the third, not after all twenty."""
    from patchbay.collectors.librenms import PORTS_FAILURES_IN_A_ROW
    routes = _lnms_switches(20)
    for i in range(2, 21):
        routes[f"devices/{i}/ports"] = httpx.ReadTimeout("timed out")
    calls = _counting(monkeypatch)
    with pytest.raises(httpx.ReadTimeout):
        _lnms_collect(conn, clean_env, monkeypatch, routes)
    assert len(calls) == 2 + PORTS_FAILURES_IN_A_ROW


def test_librenms_failures_apart_are_skipped(conn, clean_env, monkeypatch):
    """Failures with a success between them are separate devices failing."""
    routes = _lnms_switches(7)
    for i in (1, 2, 4, 5, 7):
        routes[f"devices/{i}/ports"] = httpx.ReadTimeout("timed out")
    summary = _lnms_collect(conn, clean_env, monkeypatch, routes)
    assert summary.startswith("7 devices, 2 ports")
    assert "sw1 (ReadTimeout), sw2 (ReadTimeout), sw4" in summary


def test_librenms_ping_only_devices_dont_hide_a_failed_poll(conn, clean_env,
                                                            monkeypatch):
    """With every device that has ports failing, the poll fails even when
    ping-only devices answered LibreNMS's empty 404."""
    routes = _lnms_routes([(1, "sw1"), (2, "printer1"), (3, "cam1")],
                          {1: [], 2: [], 3: []})
    routes["devices/1/ports"] = httpx.ReadTimeout("timed out")
    with pytest.raises(httpx.ReadTimeout):
        _lnms_collect(conn, clean_env, monkeypatch, routes)


def test_librenms_failed_poll_keeps_poll_time_dedup(conn, clean_env, monkeypatch):
    """A device that fails one poll and answers the next with the same
    poll_time stores no second rate sample: its last poll_time survives
    the failed poll."""
    port = {**_lnms_port(21, "1/0/9"), "ifInOctets_rate": 100,
            "ifOutOctets_rate": 200, "poll_time": 1_800_000_000}
    good = _lnms_switches(3)
    good["devices/2/ports"] = (200, {"status": "ok", "ports": [port]})
    _lnms_collect(conn, clean_env, monkeypatch, good)
    failing = dict(good, **{"devices/2/ports": httpx.ReadTimeout("timed out")})
    _lnms_collect(conn, clean_env, monkeypatch, failing)
    _lnms_collect(conn, clean_env, monkeypatch, good)
    assert conn.execute("SELECT COUNT(*) FROM rate_history "
                        "WHERE interface = '1/0/9'").fetchone()[0] == 1


def test_librenms_failed_device_keeps_fdb_under_its_stored_name(conn, clean_env,
                                                                monkeypatch):
    """normalize stores a merged device's FDB rows under its canonical
    name: a failed poll of that device keeps them there too."""
    good = (200, {"status": "ok", "ports": [_lnms_port(21, "1/0/1")]})
    _lnms_collect(conn, clean_env, monkeypatch, _lnms_three_switches(good))
    # what normalize leaves after sw2 merges under core2
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES ('sw2', 'core2')")
    conn.execute("UPDATE fdb SET device = 'core2' WHERE device = 'sw2'")
    routes = _lnms_three_switches(httpx.ReadTimeout("timed out"))
    _lnms_collect(conn, clean_env, monkeypatch, routes)
    assert _fdb_devices(conn) == ["core2", "sw1", "sw3"]


def _fdb_devices(conn):
    return sorted(r[0] for r in conn.execute(
        "SELECT device FROM fdb WHERE source = 'librenms'"))


def test_librenms_ping_only_device_has_no_ports(conn, clean_env, monkeypatch):
    """A device with no ports answers LibreNMS's empty 404: no failure."""
    routes = _lnms_routes([(1, "sw1"), (2, "printer1")],
                          {1: [_lnms_port(11, "1/0/1")], 2: []})
    summary = _lnms_collect(conn, clean_env, monkeypatch, routes)
    assert summary.startswith("2 devices, 1 port, 0 lldp links")
    assert "failed" not in summary


def test_librenms_empty_resources_read_as_empty(conn, clean_env, monkeypatch):
    """LibreNMS's 404 envelope on an empty resource listing is an empty
    answer: the poll succeeds, and the empty-response guards keep the
    VLAN and FDB rows of the last good poll."""
    conn.execute("INSERT INTO device_vlans (device, vid, source) "
                 "VALUES ('sw1', 20, 'librenms')")
    conn.execute("INSERT INTO fdb (device, interface, mac, source) "
                 "VALUES ('sw1', '1/0/1', '02:00:00:00:00:01', 'librenms')")
    routes = _lnms_routes([(1, "sw1")], {1: [_lnms_port(11, "1/0/1")]})
    summary = _lnms_collect(conn, clean_env, monkeypatch, routes)
    assert "0 lldp links, 0 vlan memberships, 0 fdb" in summary
    assert conn.execute("SELECT COUNT(*) FROM device_vlans").fetchone()[0] == 1
    assert _fdb_devices(conn) == ["sw1"]


@pytest.mark.parametrize("answer", [
    (404, "<html><body>404 Not Found</body></html>"),   # a proxy's page
    (404, {"error": "not found"}),                      # JSON, not LibreNMS's
    (404, ""),
], ids=["html", "foreign-json", "empty-body"])
def test_librenms_proxy_404_fails_the_poll(conn, clean_env, monkeypatch, answer):
    """A 404 on every endpoint, as a reverse proxy serves during
    maintenance, is a failed poll, not an empty network."""
    pdb.upsert_device(conn, name="sw1", source="librenms", status="up")
    monkeypatch.setattr(_LnmsFake, "get", lambda self, url, **kw: httpx.Response(
        answer[0], request=httpx.Request("GET", url),
        **({"text": answer[1]} if isinstance(answer[1], str)
           else {"json": answer[1]})))
    with pytest.raises(httpx.HTTPStatusError):
        _lnms_collect(conn, clean_env, monkeypatch, {})
    assert conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0] == 1


def test_librenms_bare_404_on_a_resource_fails_the_poll(conn, clean_env, monkeypatch):
    """Only LibreNMS's own envelope reads as empty: a 404 without it on a
    resource listing fails the poll instead of reading as no links."""
    routes = _lnms_routes([(1, "sw1")], {1: [_lnms_port(11, "1/0/1")]})
    routes["resources/links"] = (404, "<html>404 Not Found</html>")
    with pytest.raises(httpx.HTTPStatusError):
        _lnms_collect(conn, clean_env, monkeypatch, routes)


@pytest.mark.parametrize("path, body", [
    ("devices", {"status": "ok", "devices": {"1": _lnms_dev(1, "sw1")}}),
    ("devices", [_lnms_dev(1, "sw1")]),
    ("devices/1/ports", {"status": "ok", "ports": "none"}),
    ("resources/links", {"status": "ok", "links": {"count": 0}}),
    ("resources/vlans", {"status": "ok", "vlans": {"20": {"vlan_vlan": 20}}}),
    ("resources/fdb", {"status": "ok", "ports_fdb": "x"}),
    ("resources/fdb", {"status": "ok"}),
    ("devices", {}),                       # a 200 of {} is no empty answer
    ("resources/links", {}),
])
def test_librenms_malformed_listing_fails_the_poll(conn, clean_env, monkeypatch,
                                                   path, body):
    """A listing that isn't a list (an API shape change, a 200 error
    envelope) fails the poll before any write: the VLAN and FDB tables'
    replace-all refresh must not run on it."""
    conn.execute("INSERT INTO device_vlans (device, vid, source) "
                 "VALUES ('sw1', 20, 'librenms')")
    conn.execute("INSERT INTO fdb (device, interface, mac, source) "
                 "VALUES ('sw1', '1/0/1', '02:00:00:00:00:01', 'librenms')")
    routes = _lnms_routes([(1, "sw1")], {1: [_lnms_port(11, "1/0/1")]},
                          vlans=[{"device_id": 1, "vlan_vlan": 30}],
                          fdb=[{"port_id": 11, "mac_address": "020000000002"}])
    routes[path] = (200, body)
    with pytest.raises(ValueError):
        _lnms_collect(conn, clean_env, monkeypatch, routes)
    assert [r[0] for r in conn.execute("SELECT vid FROM device_vlans")] == [20]
    assert [r[0] for r in conn.execute("SELECT mac FROM fdb")] == ["02:00:00:00:00:01"]


# --- firewall collectors: a listing that isn't a list prunes nothing (#207) ---

class _OnsClientShapes(_OnsClient):
    """_OnsClient whose interfaces export and routes answer `shape`."""
    shape: object = {"rows": []}

    def get(self, url, **kw):
        r = super().get(url, **kw)
        if "overview" in url or "get_routes" in url:
            body = type(self).shape
            r.json = lambda: body
        return r


@pytest.mark.parametrize("shape", [{"rows": [{"device": "igc0"}]}, "error"])
def test_opnsense_non_list_answer_keeps_routes_and_port_vlans(conn, clean_env,
                                                              monkeypatch, shape):
    from patchbay.collectors.opnsense import OpnsenseCollector
    monkeypatch.setattr(httpx, "Client", _OnsClient)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert conn.execute("SELECT COUNT(*) FROM routes").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM port_vlans").fetchone()[0] == 1
    monkeypatch.setattr(_OnsClientShapes, "shape", shape)
    monkeypatch.setattr(httpx, "Client", _OnsClientShapes)
    summary = OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert conn.execute("SELECT COUNT(*) FROM routes").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM port_vlans").fetchone()[0] == 1
    assert "not a list" in summary
    # the answer that changed shape is kept for diagnosis
    last = conn.execute("SELECT payload FROM raw_payloads WHERE endpoint = "
                        "'routes' ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert json.loads(last) == shape


@pytest.mark.parametrize("shape", [{"items": []}, "error"])
def test_pfsense_non_list_answer_keeps_gateways_and_port_vlans(conn, clean_env,
                                                               monkeypatch, shape):
    from patchbay.collectors.pfsense import PfsenseCollector
    monkeypatch.setattr(httpx, "Client", PfClient)
    s = _pf_settings(clean_env)
    PfsenseCollector().collect(s, conn)
    pdb.save_tunnels(conn, device="fw2", source="pfsense", type_="wireguard",
                     rows=[{"name": "wg0", "status": "up"}])

    real_get = PfClient.get

    def get(self, url, **kw):
        if url.endswith("/interfaces") and "status" not in url \
                or url.endswith("status/gateways"):
            return PfResponse(shape)
        return real_get(self, url, **kw)
    monkeypatch.setattr(PfClient, "get", get)
    summary = PfsenseCollector().collect(s, conn)
    assert conn.execute("SELECT COUNT(*) FROM gateways WHERE source='pfsense'"
                        ).fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM port_vlans WHERE device='fw2'"
                        ).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM tunnels WHERE type='wireguard'"
                        ).fetchone()[0] == 1
    assert "not a list" in summary


# --- firewall VPN tunnel listings: a wrong-shape answer keeps them (#220) ---

def _tunnel_rows(conn, device):
    return {(r["type"], r["name"]) for r in conn.execute(
        "SELECT type, name FROM tunnels WHERE device = ?", (device,))}


@pytest.mark.parametrize("path, what", [
    ("wireguard/service/show", "wireguard"),
    ("searchSessions", "openvpn"),
    ("searchPhase1", "ipsec"),
])
@pytest.mark.parametrize("shape", [
    {"result": "failed"},            # a 200 error envelope, no rows
    {"rows": "none"},                # rows of another shape
    {"rows": {"0": {}}},
    [],                              # not a search answer at all
    "error",
    {},
])
def test_opnsense_wrong_shape_tunnel_listing_keeps_rows(conn, clean_env,
                                                        monkeypatch, path,
                                                        what, shape):
    """A VPN listing that answers without a list of rows keeps that type's
    last good tunnels and names the listing; the other types still refresh.
    OPNsense answers {"rows": []} for a service that is off, so only that
    prunes (test_opnsense_empty_tunnel_listing_prunes_own_rows)."""
    from patchbay.collectors.opnsense import OpnsenseCollector
    monkeypatch.setattr(_OnsClientVpn, "wg_rows", [
        {"if": "wg1", "type": "peer", "name": "site-b",
         "public-key": "FAKEPUBKEYBBB", "latest-handshake": 0}])
    monkeypatch.setattr(httpx, "Client", _OnsClientVpn)
    OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    before = _tunnel_rows(conn, "fw1")
    assert {t for t, _ in before} == {"wireguard", "openvpn", "ipsec"}
    # the other types answer empty this poll, so they prune
    conn.execute("UPDATE tunnels SET name = name || ' (old)'")

    class Shaped(_OnsClientVpn):
        def get(self, url, **kw):
            r = super().get(url, **kw)
            if path in url:
                r.json = lambda: shape
            elif any(s in url for s in ("wireguard/service/show",
                                        "searchSessions", "searchPhase1")):
                r.json = lambda: {"rows": [], "total": 0, "rowCount": 0,
                                  "current": 1}
            return r
    monkeypatch.setattr(httpx, "Client", Shaped)
    summary = OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    after = _tunnel_rows(conn, "fw1")
    assert after == {(t, n + " (old)") for t, n in before if t == what}
    assert f"{path}: not a list, kept the last good rows" in summary


@pytest.mark.parametrize("path, what", [
    ("status/openvpn/servers", "openvpn"),
    ("status/openvpn/clients", "openvpn"),
    ("status/ipsec/sas", "ipsec"),
])
@pytest.mark.parametrize("shape", [{"items": []}, "error", {}])
def test_pfsense_wrong_shape_tunnel_listing_keeps_rows(conn, clean_env,
                                                       monkeypatch, path,
                                                       what, shape):
    """pfSense's OpenVPN and IPsec status listings: an answer that isn't a
    list keeps that type's tunnels and names the listing, while an empty
    list still prunes the other type."""
    from patchbay.collectors.pfsense import PfsenseCollector
    monkeypatch.setattr(httpx, "Client", _PfClientVpn)
    s = _pf_settings(clean_env)
    PfsenseCollector().collect(s, conn)
    assert {("openvpn", "site-a"), ("ipsec", "con1")} <= _tunnel_rows(conn, "fw2")

    real_get = _PfClientVpn.get

    def get(self, url, **kw):
        if url.endswith(path):
            return PfResponse(shape)
        if url.endswith(("status/openvpn/servers", "status/openvpn/clients", "status/ipsec/sas")):
            return PfResponse([])
        return real_get(self, url, **kw)
    monkeypatch.setattr(_PfClientVpn, "get", get)
    summary = PfsenseCollector().collect(s, conn)
    kept = {r for r in _tunnel_rows(conn, "fw2") if r[0] != "wireguard"}
    assert kept == {("openvpn", "site-a") if what == "openvpn"
                    else ("ipsec", "con1")}
    assert f"api/v2/{path}: not a list, kept the last good rows" in summary


def test_type_listing_keeps_on_none_and_wrong_shape_only():
    from patchbay.collectors import type_listing
    notes: list[str] = []
    assert type_listing([], "a", notes) == []          # empty is an answer
    assert type_listing([{"x": 1}], "a", notes) == [{"x": 1}]
    assert type_listing({"rows": []}, "a", notes, key="rows") == []
    assert notes == []
    assert type_listing(None, "a", notes) is None      # refused: noted elsewhere
    assert type_listing(None, "a", notes, key="rows") is None
    assert notes == []
    for body, key in (({}, None), ("", None), ({"rows": []}, None),
                      ({}, "rows"), ({"rows": None}, "rows"),
                      ([], "rows"), ({"rows": {}}, "rows")):
        notes.clear()
        assert type_listing(body, "a", notes, key=key) is None
        assert notes == ["a: not a list, kept the last good rows"]


# --- uptime, reboots, and link changes (#468) -------------------------------

class _LnmsUptimeClient(_LnmsClient):
    """_LnmsClient with one switch whose uptime and port last-change ticks the
    test sets; None leaves the key out of the answer."""
    uptime = 86_400
    last_change = 4_320_000      # ifLastChange: 12 hours of ticks (1/100 s)
    last_polled = None

    def get(self, url, **kw):
        r = super().get(url, **kw)
        outer = self
        if url.endswith("/devices"):
            dev = {"device_id": 1, "sysName": "sw1", "hardware": "M4300-16X",
                   "os": "netgear", "status": 1, "disabled": 0, "serial": None,
                   "ip": "192.0.2.2", "overwrite_ip": None}
            if outer.uptime is not None:
                dev["uptime"] = outer.uptime
            if outer.last_polled is not None:
                dev["last_polled"] = outer.last_polled
            r.json = lambda: {"devices": [dev]}
        elif "/ports?columns=" in url:
            port = {"port_id": 7, "ifName": "1/0/5", "ifIndex": 5,
                    "ifAdminStatus": "up", "ifOperStatus": "up",
                    "ifSpeed": 1_000_000_000}
            if outer.last_change is not None:
                port["ifLastChange"] = outer.last_change
            r.json = lambda: {"ports": [port]}
        return r


def _lnms_uptime(conn, clean_env, monkeypatch, at, uptime, last_change=4_320_000):
    from patchbay.collectors.librenms import LibreNmsCollector
    _LnmsUptimeClient.uptime, _LnmsUptimeClient.last_change = uptime, last_change
    monkeypatch.setattr(httpx, "Client", _LnmsUptimeClient)
    monkeypatch.setattr(pdb, "now", lambda: at)
    LibreNmsCollector().collect(_lnms_settings(clean_env), conn)


def _reboots(conn):
    return conn.execute("SELECT * FROM alert_events WHERE event = 'rebooted' "
                        "ORDER BY id").fetchall()


def test_librenms_stores_boot_time_and_port_last_change(conn, clean_env, monkeypatch):
    _lnms_uptime(conn, clean_env, monkeypatch, 1_000_000.0, 86_400)
    boot = pdb.boot_info(conn, "sw1")["booted_at"]
    assert boot == 1_000_000.0 - 86_400
    # 43,200 s after boot: 12 hours of the device's 24
    assert conn.execute("SELECT last_change FROM interfaces WHERE name = '1/0/5'"
                        ).fetchone()[0] == boot + 43_200
    assert _reboots(conn) == []       # the first sight of a device is no reboot


def test_librenms_uptime_that_drops_is_one_reboot(conn, clean_env, monkeypatch):
    _lnms_uptime(conn, clean_env, monkeypatch, 1_000_000.0, 86_400)
    _lnms_uptime(conn, clean_env, monkeypatch, 1_000_300.0, 86_700)   # uptime grows
    assert _reboots(conn) == []
    _lnms_uptime(conn, clean_env, monkeypatch, 1_000_600.0, 120, None)
    _lnms_uptime(conn, clean_env, monkeypatch, 1_000_900.0, 420, None)
    (ev,) = _reboots(conn)
    assert (ev["rule"], ev["category"], ev["alert_id"]) == ("rebooted", "device", None)
    assert ev["text"] == "sw1 rebooted" and ev["ts"] == 1_000_600.0
    assert conn.execute("SELECT count(*) FROM alerts").fetchone()[0] == 0
    assert pdb.boot_info(conn, "sw1")["booted_at"] == 1_000_600.0 - 120


def test_librenms_a_missing_uptime_gives_no_reboot_and_keeps_last_change(
        conn, clean_env, monkeypatch):
    _lnms_uptime(conn, clean_env, monkeypatch, 1_000_000.0, 86_400)
    before = conn.execute("SELECT last_change FROM interfaces").fetchone()[0]
    for at, up in ((1_000_300.0, None), (1_000_600.0, 0)):
        _lnms_uptime(conn, clean_env, monkeypatch, at, up)
    assert _reboots(conn) == []
    # a poll with no uptime can't convert the ticks, and leaves the time
    assert conn.execute("SELECT last_change FROM interfaces").fetchone()[0] == before
    # and the uptime that returns is compared with the last good one
    _lnms_uptime(conn, clean_env, monkeypatch, 1_000_900.0, 87_000)
    assert _reboots(conn) == []


def test_librenms_a_wrapped_uptime_counter_is_no_reboot(conn, clean_env, monkeypatch):
    near_wrap = pdb.UPTIME_WRAP_S - 100
    _lnms_uptime(conn, clean_env, monkeypatch, 1_000_000.0, near_wrap)
    _lnms_uptime(conn, clean_env, monkeypatch, 1_000_300.0, 200)   # wrapped past 2**32
    assert _reboots(conn) == []
    _lnms_uptime(conn, clean_env, monkeypatch, 1_000_600.0, 5)     # a real restart
    assert len(_reboots(conn)) == 1


def test_librenms_ticks_past_the_uptime_give_no_last_change(conn, clean_env, monkeypatch):
    _lnms_uptime(conn, clean_env, monkeypatch, 1_000_000.0, 3_600, 3_600 * 100 * 5)
    assert conn.execute("SELECT last_change FROM interfaces").fetchone()[0] is None
    _lnms_uptime(conn, clean_env, monkeypatch, 1_000_300.0, 3_900, 0)   # none since boot
    assert conn.execute("SELECT last_change FROM interfaces").fetchone()[0] == (
        pdb.boot_info(conn, "sw1")["booted_at"])


def test_librenms_a_down_device_reports_no_boot_time(conn, clean_env, monkeypatch):
    class Down(_LnmsUptimeClient):
        def get(self, url, **kw):
            r = super().get(url, **kw)
            if url.endswith("/devices"):
                body = r.json()
                body["devices"][0]["status"] = 0
                r.json = lambda: body
            return r
    from patchbay.collectors.librenms import LibreNmsCollector
    monkeypatch.setattr(httpx, "Client", Down)
    LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    assert pdb.boot_info(conn, "sw1") is None


def test_librenms_refused_last_change_column_still_collects(conn, clean_env, monkeypatch):
    class Refuses(_LnmsUptimeClient):
        def get(self, url, **kw):
            r = super().get(url, **kw)
            if "/ports?columns=" in url and "ifLastChange" in url:
                def boom(): raise httpx.HTTPStatusError(
                    "422", request=httpx.Request("GET", url),
                    response=httpx.Response(422))
                r.status_code, r.raise_for_status = 422, boom
            elif "/ports?columns=" in url:
                body = r.json()
                body["ports"][0].pop("ifLastChange", None)
                r.json = lambda: body
            return r
    from patchbay.collectors.librenms import LibreNmsCollector
    monkeypatch.setattr(httpx, "Client", Refuses)
    LibreNmsCollector().collect(_lnms_settings(clean_env), conn)
    assert conn.execute("SELECT oper_status, last_change FROM interfaces"
                        ).fetchone()[:] == ("up", None)


def test_vsphere_boot_time_moving_forward_is_one_reboot(conn, clean_env, monkeypatch):
    from datetime import datetime, timezone
    from patchbay.collectors.vsphere import VsphereCollector
    booted = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
    for at, when in ((1_800_000_000.0, booted), (1_800_000_300.0, booted),
                     (1_800_000_600.0, booted.replace(day=14)), (1_800_000_900.0, booted.replace(day=14))):
        hyp = _vs_host("hyp1")
        hyp.runtime.bootTime = when
        _vs_stub(monkeypatch, [hyp], [])
        monkeypatch.setattr(pdb, "now", lambda at=at: at)
        VsphereCollector().collect(_vs_settings(clean_env), conn)
    (ev,) = _reboots(conn)
    assert ev["text"] == "hyp1 rebooted"
    assert pdb.boot_info(conn, "hyp1")["booted_at"] == booted.replace(day=14).timestamp()


def test_vsphere_without_a_boot_time_or_while_disconnected_records_none(
        conn, clean_env, monkeypatch):
    from datetime import datetime, timezone
    from patchbay.collectors.vsphere import VsphereCollector
    gone = _vs_host("hyp2", state="notResponding")
    gone.runtime.bootTime = datetime(2026, 12, 1, tzinfo=timezone.utc)
    _vs_stub(monkeypatch, [_vs_host("hyp1"), gone], [])
    VsphereCollector().collect(_vs_settings(clean_env), conn)
    assert conn.execute("SELECT count(*) FROM device_boot").fetchone()[0] == 0


def test_one_reboot_two_sources_is_one_event(conn):
    pdb.record_boot(conn, "sw1", "librenms", uptime_s=5000, ts=1000.0)
    pdb.record_boot(conn, "sw1", "vsphere", booted_at=1000.0 - 5000, ts=1000.0)
    pdb.record_boot(conn, "sw1", "librenms", uptime_s=60, ts=1200.0)
    pdb.record_boot(conn, "sw1", "vsphere", booted_at=1140.0, ts=1210.0)
    assert len(_reboots(conn)) == 1


def test_a_reboot_event_names_the_device_by_its_canonical_name(conn):
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES ('SW1.example.net', 'sw1')")
    pdb.record_boot(conn, "SW1.example.net", "librenms", uptime_s=5000, ts=1000.0)
    pdb.record_boot(conn, "SW1.example.net", "librenms", uptime_s=10, ts=1300.0)
    (ev,) = _reboots(conn)
    assert ev["key"] == "rebooted:sw1" and ev["href"] == "/device/sw1"
    assert pdb.boot_info(conn, "sw1")["booted_at"] == 1290.0


def test_two_devices_with_one_name_are_no_reboot_of_each_other(conn):
    """#468: rows are keyed by the source's own id, so two devices that share
    a name don't overwrite each other's boot time poll after poll."""
    for ts in (1000.0, 1300.0, 1600.0):
        pdb.record_boot(conn, "sw1", "librenms", ref=1, uptime_s=50_000 + ts, ts=ts)
        pdb.record_boot(conn, "sw1", "librenms", ref=2, uptime_s=900 + ts, ts=ts)
    assert _reboots(conn) == []
    assert conn.execute("SELECT count(*) FROM device_boot").fetchone()[0] == 2
    pdb.record_boot(conn, "sw1", "librenms", ref=2, uptime_s=20, ts=1900.0)
    assert len(_reboots(conn)) == 1


def test_an_uptime_that_dips_for_one_poll_is_no_reboot(conn):
    pdb.record_boot(conn, "sw1", "librenms", ref=1, uptime_s=86_400, ts=1_000_000.0)
    pdb.record_boot(conn, "sw1", "librenms", ref=1, uptime_s=86_000, ts=1_000_300.0)
    assert _reboots(conn) == []
    assert pdb.boot_info(conn, "sw1")["booted_at"] == 1_000_000.0 - 86_400
    pdb.record_boot(conn, "sw1", "librenms", ref=1, uptime_s=86_700, ts=1_000_600.0)
    assert _reboots(conn) == []
    pdb.record_boot(conn, "sw1", "librenms", ref=1, uptime_s=40, ts=1_000_900.0)
    assert len(_reboots(conn)) == 1


def test_librenms_boot_time_counts_from_last_polled(conn, clean_env, monkeypatch):
    _LnmsUptimeClient.last_polled = "2026-12-14T21:57:12.000000Z"
    try:
        polled = 1_797_285_432.0     # that instant, UTC
        _lnms_uptime(conn, clean_env, monkeypatch, polled + 200, 86_400)
        assert pdb.boot_info(conn, "sw1")["booted_at"] == polled - 86_400
        # polled again 5 minutes on with no new LibreNMS poll: the same boot
        _lnms_uptime(conn, clean_env, monkeypatch, polled + 500, 86_400)
        assert pdb.boot_info(conn, "sw1")["booted_at"] == polled - 86_400
        # no zone, or none at all: poll time stands
        _LnmsUptimeClient.last_polled = "2026-12-14 21:57:12"
        _lnms_uptime(conn, clean_env, monkeypatch, polled + 800, 87_000)
        assert abs(pdb.boot_info(conn, "sw1")["booted_at"] - (polled - 86_400)) < 900
    finally:
        _LnmsUptimeClient.last_polled = None


def _iso(t):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000Z")


def test_librenms_a_stalled_poller_then_a_reboot_is_one_reboot(conn, clean_env, monkeypatch):
    """#468: LibreNMS's API answers while its poller stalls for an hour, so
    its uptime and last_polled stand still; the device restarts 40 minutes
    before polling resumes. The frozen figure is one reading, judged
    against the time LibreNMS read it, not against patchbay's polls."""
    polled, up = 1_800_000_000.0, 23 * 86_400
    try:
        _LnmsUptimeClient.last_polled = _iso(polled)
        for at in range(0, 3_601, 300):     # the stall: the same figure
            _lnms_uptime(conn, clean_env, monkeypatch, polled + 60 + at, up)
        assert _reboots(conn) == []
        assert pdb.boot_info(conn, "sw1")["booted_at"] == polled - up
        resumed = polled + 3_900
        _LnmsUptimeClient.last_polled = _iso(resumed)
        _lnms_uptime(conn, clean_env, monkeypatch, resumed + 60, 2_400)
        assert len(_reboots(conn)) == 1
        assert pdb.boot_info(conn, "sw1")["booted_at"] == resumed - 2_400
        _LnmsUptimeClient.last_polled = _iso(resumed + 300)
        _lnms_uptime(conn, clean_env, monkeypatch, resumed + 360, 2_700)
        assert len(_reboots(conn)) == 1
    finally:
        _LnmsUptimeClient.last_polled = None


def test_librenms_a_clock_hours_behind_neither_hides_a_reboot_nor_shifts_times(
        conn, clean_env, monkeypatch):
    """#468: a last_polled 3 hours behind patchbay's poll is not taken as
    when the uptime was read; the poll time stands."""
    t0, up, behind = 1_800_000_000.0, 23 * 86_400, 3 * 3_600
    try:
        for i in range(3):
            at = t0 + 300 * i
            _LnmsUptimeClient.last_polled = _iso(at - behind - 30)
            _lnms_uptime(conn, clean_env, monkeypatch, at, up + 300 * i, 0)
        assert _reboots(conn) == []
        assert pdb.boot_info(conn, "sw1")["booted_at"] == t0 - up
        # ifLastChange 0: no change since boot, so the boot is the change
        assert conn.execute("SELECT last_change FROM interfaces").fetchone()[0] == t0 - up
        at = t0 + 900
        _LnmsUptimeClient.last_polled = _iso(at - behind - 30)
        _lnms_uptime(conn, clean_env, monkeypatch, at, 120, 0)
        (ev,) = _reboots(conn)
        assert pdb.boot_info(conn, "sw1")["booted_at"] == at - 120
        assert conn.execute("SELECT last_change FROM interfaces").fetchone()[0] == at - 120
    finally:
        _LnmsUptimeClient.last_polled = None


def test_a_source_time_counts_only_within_the_window_before_the_poll(conn):
    ts = 1_000_000.0
    for as_of, want in ((ts - 600, ts - 600), (ts - pdb.AS_OF_WINDOW_S, ts - pdb.AS_OF_WINDOW_S),
                        (ts - pdb.AS_OF_WINDOW_S - 1, ts), (ts + 5, ts),
                        (float("nan"), ts), (True, ts), (None, ts)):
        conn.execute("DELETE FROM device_boot")
        assert pdb.record_boot(conn, "sw1", "librenms", uptime_s=5_000,
                               as_of=as_of, ts=ts) == want - 5_000
        assert conn.execute("SELECT as_of FROM device_boot").fetchone()[0] == want


def test_a_restart_judged_a_dip_corrects_its_boot_time_on_the_next_poll(conn):
    """#468: a dip keeps the boot time but stores the reading, so the next
    poll compares with it; a restart misjudged as a dip (here, a source
    time accepted 28 minutes behind after one that wasn't) moves the boot
    time then, instead of staying weeks early until the uptime catches up."""
    ts = 1_000_000.0
    pdb.record_boot(conn, "sw1", "librenms", ref=1, uptime_s=86_400, ts=ts)
    lag = 1_700
    pdb.record_boot(conn, "sw1", "librenms", ref=1, uptime_s=1_200,
                    as_of=ts + 300 - lag, ts=ts + 300)
    assert _reboots(conn) == []
    assert pdb.boot_info(conn, "sw1")["booted_at"] == ts - 86_400
    pdb.record_boot(conn, "sw1", "librenms", ref=1, uptime_s=1_500,
                    as_of=ts + 600 - lag, ts=ts + 600)
    assert pdb.boot_info(conn, "sw1")["booted_at"] == ts + 600 - lag - 1_500
    assert _reboots(conn) == []


def test_an_uptime_that_dips_then_resumes_keeps_the_boot_time(conn):
    """A one-poll fallback to a smaller clock, stored as the reading, is no
    reboot and doesn't move the boot time when the larger clock returns."""
    ts = 1_000_000.0
    pdb.record_boot(conn, "sw1", "librenms", ref=1, uptime_s=86_400, ts=ts)
    pdb.record_boot(conn, "sw1", "librenms", ref=1, uptime_s=80_000, ts=ts + 300)
    pdb.record_boot(conn, "sw1", "librenms", ref=1, uptime_s=87_000, ts=ts + 600)
    pdb.record_boot(conn, "sw1", "librenms", ref=1, uptime_s=87_300, ts=ts + 900)
    assert _reboots(conn) == []
    assert pdb.boot_info(conn, "sw1")["booted_at"] == ts - 86_400


def test_a_lower_clock_for_several_polls_is_no_reboot(conn):
    """A lower clock that lasts two polls is no reboot. The boot time follows
    it while it lasts (the cost of a misjudged restart correcting on the next
    poll) and comes back, within BOOT_STICKY_S, when the larger one returns."""
    ts = 1_000_000.0
    for i, up in enumerate((86_400, 80_000, 80_300, 87_600)):
        pdb.record_boot(conn, "sw1", "librenms", ref=1, uptime_s=up, ts=ts + 300 * i)
    assert _reboots(conn) == []
    assert abs(pdb.boot_info(conn, "sw1")["booted_at"] - (ts - 86_400)) < pdb.BOOT_STICKY_S


def test_librenms_no_last_change_past_the_uptime_wrap(conn, clean_env, monkeypatch):
    """The listing's uptime is the most of three clocks and ifLastChange
    counts from sysUpTime only, which wraps: no telling the two apart."""
    _lnms_uptime(conn, clean_env, monkeypatch, 1_000_000.0, 86_400)
    before = conn.execute("SELECT last_change FROM interfaces").fetchone()[0]
    assert before is not None
    _lnms_uptime(conn, clean_env, monkeypatch, 1_000_300.0, pdb.UPTIME_WRAP_S + 5,
                 4_000_000)
    assert conn.execute("SELECT last_change FROM interfaces").fetchone()[0] == before


# --- every address of a host (#579) -----------------------------------------

def _addrs(conn, source=None):
    rows = conn.execute("SELECT mac, ip, how, source, nic FROM nic_addresses "
                        + ("WHERE source = ? " if source else "")
                        + "ORDER BY mac, ip", (source,) if source else ()).fetchall()
    return [tuple(r) for r in rows]


def _guest_nic(mac, key, ips=(), cfg=()):
    """A `guest.net` entry: the flat `ipAddress` list, and `ipConfig`'s
    addresses with their state."""
    return _ns(macAddress=mac, deviceConfigId=key, ipAddress=list(ips),
               ipConfig=_ns(ipAddress=[_ns(ipAddress=a, prefixLength=64, state=s)
                                       for a, s in cfg]))


def test_vsphere_records_every_guest_address_on_each_nic(conn, clean_env, monkeypatch):
    """#579: each VM NIC's guest addresses, IPv4 and IPv6, with the adapter's
    label; link-local stays with its scope and invalid ones are left out, and
    the VM's management address stays the guest's primary one."""
    from patchbay.collectors.vsphere import VsphereCollector
    hyp = _vs_host("hyp1", portgroups=[("PG13", 13)])
    card = _VEthCard("02:00:00:00:0f:21", "PG13")
    card.key = 4000
    vm = _vs_vm("vm1", hyp, nics=[card])
    vm.guest = _ns(ipAddress="192.0.2.21", net=[
        _guest_nic("02:00:00:00:0F:21", 4000,
                   ips=["192.0.2.21", "192.0.2.22", "fe80::21%eth0"],
                   cfg=[("2001:db8::21", "preferred"), ("2001:db8::bad", "invalid"),
                        ("192.0.2.21", "preferred")])])
    _vs_stub(monkeypatch, [hyp], [vm])
    summary = VsphereCollector().collect(_vs_settings(clean_env), conn)
    assert "4 guest addresses" in summary
    assert _addrs(conn) == [
        ("02:00:00:00:0f:21", "192.0.2.21", "guest", "vsphere", "Network adapter 1"),
        ("02:00:00:00:0f:21", "192.0.2.22", "guest", "vsphere", "Network adapter 1"),
        ("02:00:00:00:0f:21", "2001:db8::21", "guest", "vsphere", "Network adapter 1"),
        ("02:00:00:00:0f:21", "fe80::21", "guest", "vsphere", "Network adapter 1")]
    assert conn.execute("SELECT mgmt_ip FROM devices WHERE name = 'vm1'"
                        ).fetchone()[0] == "192.0.2.21"
    # the next poll's guest reports one address on the NIC: the rest go
    vm.guest = _ns(ipAddress="192.0.2.21", net=[
        _guest_nic("02:00:00:00:0f:21", 4000, ips=["192.0.2.21"])])
    VsphereCollector().collect(_vs_settings(clean_env), conn)
    assert [r[1] for r in _addrs(conn)] == ["192.0.2.21"]


def test_vsphere_without_guest_tools_records_no_address(conn, clean_env, monkeypatch):
    """A guest without tools reports no `net`: nothing is written, and the
    summary doesn't change."""
    from patchbay.collectors.vsphere import VsphereCollector
    hyp = _vs_host("hyp1")
    _vs_stub(monkeypatch, [hyp], [_vs_vm("vm1", hyp)])
    summary = VsphereCollector().collect(_vs_settings(clean_env), conn)
    assert "guest addresses" not in summary
    assert _addrs(conn) == []


def _unifi_v6(clients):
    class C(_UnifiClient):
        def get(self, url, **kw):
            r = super().get(url, **kw)
            if "stat/sta" in url:
                r.json = lambda: {"data": clients}
            return r
    return C


def test_unifi_records_a_clients_ipv6_addresses(conn, clean_env, monkeypatch):
    """#579: `ipv6_addresses`, where the controller reports them, as `client`
    rows; the endpoint keeps its IPv4 address and its sighting."""
    from patchbay.collectors.unifi import UnifiCollector
    client = {**_WIRELESS_CLIENT, "ip": "192.0.2.52",
              "ipv6_addresses": ["2001:db8::52", "fe80::52", "2001:DB8:0::5200"]}
    monkeypatch.setattr(httpx, "Client", _unifi_v6([_WIRED_CLIENT, client]))
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    assert _addrs(conn) == [
        ("02:00:00:00:04:02", "2001:db8::52", "client", "unifi", None),
        ("02:00:00:00:04:02", "2001:db8::5200", "client", "unifi", None),
        ("02:00:00:00:04:02", "fe80::52", "client", "unifi", None)]
    assert conn.execute("SELECT ip FROM endpoints WHERE mac = '02:00:00:00:04:02'"
                        ).fetchone()[0] == "192.0.2.52"
    # an empty list is the controller's answer: the client has none now
    monkeypatch.setattr(httpx, "Client", _unifi_v6(
        [_WIRED_CLIENT, {**client, "ipv6_addresses": []}]))
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    assert _addrs(conn) == []


def test_unifi_takes_the_clients_of_a_removed_ap_off_it(conn, clean_env, monkeypatch):
    """#656: one client is gone with the access point, one is on another now."""
    from patchbay.collectors.unifi import UnifiCollector
    ap2 = {**_UAP, "name": "ap-floor2", "mac": "02:00:00:00:06:56", "ip": "192.0.2.56"}
    moved = {**_WIRELESS_CLIENT, "mac": "02:00:00:00:06:57", "ip": "192.0.2.57"}

    def poll(devices, clients):
        class C(_UnifiClient):
            def get(self, url, **kw):
                r = super().get(url, **kw)
                if "stat/device" in url or "stat/sta" in url:
                    r.json = lambda: {"data": devices if "stat/device" in url else clients}
                return r
        monkeypatch.setattr(httpx, "Client", C)
        UnifiCollector().collect(_unifi_settings(clean_env), conn)
        return dict(conn.execute("SELECT mac, device FROM endpoints WHERE mac IN (?, ?)",
                                 (_WIRELESS_CLIENT["mac"], moved["mac"])).fetchall())
    assert set(poll([_USW, _UAP, ap2], [_WIRELESS_CLIENT, moved]).values()) == {_UAP["name"]}
    assert poll([_USW, ap2], [{**moved, "ap_mac": ap2["mac"]}]) == {
        _WIRELESS_CLIENT["mac"]: None, moved["mac"]: "ap-floor2"}


def test_unifi_without_ipv6_addresses_keeps_what_it_had(conn, clean_env, monkeypatch):
    """An older controller leaves the field out: that says nothing, so the
    rows stay until they age out."""
    from patchbay.collectors.unifi import UnifiCollector
    client = {**_WIRELESS_CLIENT, "ipv6_addresses": ["2001:db8::52"]}
    monkeypatch.setattr(httpx, "Client", _unifi_v6([client]))
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    monkeypatch.setattr(httpx, "Client", _UnifiClient)
    UnifiCollector().collect(_unifi_settings(clean_env), conn)
    assert [r[1] for r in _addrs(conn)] == ["2001:db8::52"]


class _OnsClientNdp(_OnsClient):
    """Base stub, plus an NDP table as `ndp -an` gives it: a global address,
    a link-local one with its zone, an octet without its leading zero, and
    an unresolved row. `status` answers get_ndp instead, when set."""
    status = 200
    urls: list = []

    def get(self, url, **kw):
        _OnsClientNdp.urls.append(url)
        r = super().get(url, **kw)
        if "get_ndp" in url or "getNdp" in url:
            r.status_code = _OnsClientNdp.status
            rows = [{"mac": "02:00:00:00:0a:01", "ip": "2001:db8::61", "intf": "igc0"},
                    {"mac": "02:00:00:00:0a:01", "ip": "fe80::61%igc0", "intf": "igc0"},
                    {"mac": "2:0:0:0:a:2", "ip": "2001:db8::62", "intf": "igc0"},
                    {"mac": "(incomplete)", "ip": "2001:db8::63", "intf": "igc0"}]
            r.json = lambda: rows
        return r


def test_opnsense_ndp_rows_become_listed_addresses_only(conn, clean_env, monkeypatch):
    """#579: the NDP table writes `ndp` rows, never an endpoint or a
    sighting, so drift, placement, and every count stay as before."""
    from patchbay.collectors.opnsense import OpnsenseCollector
    _OnsClientNdp.status, _OnsClientNdp.urls = 200, []
    monkeypatch.setattr(httpx, "Client", _OnsClientNdp)
    summary = OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert "403" not in summary
    assert _addrs(conn) == [("02:00:00:00:0a:01", "2001:db8::61", "ndp", "opnsense", None),
                            ("02:00:00:00:0a:01", "fe80::61", "ndp", "opnsense", None),
                            ("02:00:00:00:0a:02", "2001:db8::62", "ndp", "opnsense", None)]
    assert conn.execute("SELECT COUNT(*) FROM endpoints").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM address_sightings").fetchone()[0] == 0
    assert [u for u in _OnsClientNdp.urls if "Ndp" in u or "ndp" in u] == [
        "https://fw1.example.net/api/diagnostics/interface/get_ndp"]


def test_opnsense_ndp_refused_notes_the_privilege(conn, clean_env, monkeypatch):
    """A key without "Diagnostics: NDP Table" gets a 403: the poll notes the
    privilege, keeps the rows it had, and doesn't fail."""
    from patchbay.collectors.opnsense import OpnsenseCollector
    pdb.save_addresses(conn, source="opnsense", how="ndp",
                       rows=[("02:00:00:00:0a:01", "2001:db8::61")])
    _OnsClientNdp.status, _OnsClientNdp.urls = 403, []
    monkeypatch.setattr(httpx, "Client", _OnsClientNdp)
    summary = OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert ("diagnostics/interface/get_ndp: 403 (grant 'Diagnostics: NDP Table')"
            in summary)
    assert summary.count("get_ndp") == 1 and "getNdp" not in summary
    assert [r[1] for r in _addrs(conn)] == ["2001:db8::61"]


def test_opnsense_without_an_ndp_endpoint_has_no_opinion(conn, clean_env, monkeypatch):
    """A firewall without get_ndp answers 404: the camel-case name of 25.1
    is tried, then nothing is noted or written."""
    from patchbay.collectors.opnsense import OpnsenseCollector
    _OnsClientNdp.status, _OnsClientNdp.urls = 404, []
    monkeypatch.setattr(httpx, "Client", _OnsClientNdp)
    summary = OpnsenseCollector().collect(_ons_settings(clean_env), conn)
    assert "ndp" not in summary.lower()
    assert [u.rsplit("/", 1)[1] for u in _OnsClientNdp.urls
            if "dp" in u.rsplit("/", 1)[1].lower()] == ["get_ndp", "getNdp"]
    assert _addrs(conn) == []


def test_oxidized_never_says_that_an_untried_node_failed(conn, clean_env, monkeypatch):
    """#694: after a restore, no node has run yet."""
    pdb.upsert_device(conn, name="sw1", source="librenms", role="switch", status="up")
    never = {"status": "never"}
    poll = lambda *nodes: _ox_timed_poll(conn, clean_env, monkeypatch, *nodes)
    said = poll(("sw1", None, never))
    assert _ox_unread(conn) == [] and "failed" not in said
    poll(("sw1", _ox_netgear(("1/0/5", 13)), _ox_ok(_OX_D1)))
    said = poll(("sw1", None, never))
    assert _ox_unread(conn) == [("sw1", "sw1", "not_run", None)]
    assert said == "no backup since the config backup engine started"
    # beside one that did run, it's named once, and not as unreadable
    said = poll(("sw1", None, never), ("sw2", "hostname sw2\n", _ox_ok(_OX_D2)))
    assert said == ("1 config backed up, with no VLANs that patchbay reads; "
                    "no backup since the engine started: sw1")
    from patchbay import config_view
    assert config_view.unread_note("not_run") == (
        "The config backup engine hasn't run a backup of this device since it started, "
        "so these VLANs are from an earlier backup.")


# --- LibreNMS: interface addresses and the routed map (#758) ------------------

def _v4(port_id, address, prefix):
    return {"ipv4_address_id": 1, "ipv4_address": address, "ipv4_prefixlen": prefix,
            "ipv4_network_id": 1, "port_id": port_id, "context_name": ""}


def _v6(port_id, address, prefix):
    return {"ipv6_address_id": 1, "ipv6_address": ipaddress.ip_address(address).exploded,
            "ipv6_compressed": address, "ipv6_prefixlen": prefix, "ipv6_origin": "manual",
            "ipv6_network_id": 1, "port_id": port_id, "context_name": ""}


def _addr_routes(addresses, devices=None, ports=None):
    """r1 (VyOS), sw1 (a switch), and srv1 (a Linux host), with `addresses`
    as the answer to resources/ip/addresses (None: LibreNMS's empty answer)."""
    routes = _lnms_routes(
        devices or [(1, "r1.example.net"), (2, "sw1"), (3, "srv1")],
        ports or {1: [_lnms_port(11, "eth0"), _lnms_port(12, "eth1"), _lnms_port(13, "lo")],
                  2: [_lnms_port(21, "vlan10")],
                  3: [_lnms_port(31, "eth0"), _lnms_port(32, "docker0")]})
    for d, (os_, kind) in zip(routes["devices"][1]["devices"],
                              (("vyos", "network"), ("netgear", "network"), ("linux", "server"))):
        d.update(os=os_, type=kind)
    if addresses is not None:
        routes["resources/ip/addresses"] = (200, {
            "status": "ok", "ip_addresses": addresses, "count": len(addresses)})
    return routes


def _port_ips(conn, device=None):
    return {(r[0], r[1]): tuple(a for a in (r[2], r[3]) if a) for r in conn.execute(
        "SELECT d.name, i.name, i.ip, i.ip6 FROM interfaces i "
        "JOIN devices d ON d.id = i.device_id WHERE i.ip IS NOT NULL OR i.ip6 IS NOT NULL")
        if device in (None, r[0])}


def _poll_addresses(conn, clean_env, monkeypatch, addresses, *, aliases=None, **kw):
    from patchbay.normalize import normalize
    summary = _lnms_collect(conn, clean_env, monkeypatch, _addr_routes(addresses, **kw))
    normalize(conn, aliases)
    return summary


def test_librenms_stores_the_addresses_of_routers_only(conn, clean_env, monkeypatch):
    _poll_addresses(conn, clean_env, monkeypatch, [
        _v4(11, "192.0.2.2", 24), _v6(11, "2001:db8:1::2", 64), _v4(12, "198.51.100.1", 24),
        # name no network
        _v4(12, "169.254.1.1", 16), _v6(12, "fe80::1", 64), _v4(13, "127.0.0.1", 8),
        _v4(13, "203.0.113.1", 32), _v6(13, "2001:db8:ffff::1", 128), _v4(13, "bogus", 24),
        # a switch, a host, and its container bridge
        _v4(21, "192.0.2.3", 24), _v4(31, "192.0.2.4", 24), _v4(32, "172.17.0.1", 16)])
    assert _port_ips(conn) == {
        ("r1", "eth0"): ("192.0.2.2/24", "2001:db8:1::2/64"),
        ("r1", "eth1"): ("198.51.100.1/24",)}


def test_librenms_leaves_out_a_routers_container_bridge(conn, clean_env, monkeypatch):
    ports = {1: [_lnms_port(11, "eth0"), _lnms_port(12, "docker0")], 2: [], 3: []}
    _poll_addresses(conn, clean_env, monkeypatch, [
        _v4(11, "192.0.2.2", 24), _v4(12, "172.17.0.1", 16)], ports=ports)
    assert _port_ips(conn) == {("r1", "eth0"): ("192.0.2.2/24",)}


def test_librenms_addresses_follow_the_chosen_role(conn, clean_env, monkeypatch):
    conn.execute("INSERT INTO settings (setting, position, entry) VALUES "
                 "('device_roles', 0, ?)", (json.dumps({"device": "sw1", "role": "router"}),))
    _poll_addresses(conn, clean_env, monkeypatch, [_v4(21, "192.0.2.3", 24)])
    assert _port_ips(conn) == {("sw1", "vlan10"): ("192.0.2.3/24",)}


def test_librenms_picks_one_address_of_several_on_a_port(conn, clean_env, monkeypatch):
    # the one on a network that patchbay knows, else the lowest
    conn.execute("INSERT INTO subnets (cidr, source) VALUES ('198.51.100.0/24', 'phpipam')")
    rows = [_v4(11, "192.0.2.9", 24), _v4(11, "198.51.100.9", 24),
            _v4(12, "203.0.113.20", 24), _v4(12, "203.0.113.3", 24)]
    for order in (rows, rows[::-1]):
        _poll_addresses(conn, clean_env, monkeypatch, order)
        assert _port_ips(conn) == {("r1", "eth0"): ("198.51.100.9/24",),
                                ("r1", "eth1"): ("203.0.113.3/24",)}


def test_librenms_addresses_that_went_leave(conn, clean_env, monkeypatch):
    both = [_v4(11, "192.0.2.2", 24), _v6(11, "2001:db8:1::2", 64), _v4(12, "198.51.100.1", 24)]
    _poll_addresses(conn, clean_env, monkeypatch, both)
    _poll_addresses(conn, clean_env, monkeypatch, [_v4(11, "192.0.2.5", 24)])
    assert _port_ips(conn) == {("r1", "eth0"): ("192.0.2.5/24",)}
    # a new name for the same record keeps them
    _poll_addresses(conn, clean_env, monkeypatch, [_v4(11, "192.0.2.5", 24)],
                    devices=[(1, "r1"), (2, "sw1"), (3, "srv1")])
    assert _port_ips(conn) == {("r1", "eth0"): ("192.0.2.5/24",)}


@pytest.mark.parametrize("answer", [
    (404, "<html>404 Not Found</html>"), (500, {"status": "error"}), (200, "<html>sign in</html>"),
    (200, {"status": "ok"}), httpx.ReadTimeout("boom"),
    _lnms_empty("IP addresses do not exist"),
    (200, {"status": "ok", "ip_addresses": [], "count": 0}),
])
def test_librenms_keeps_addresses_when_it_cannot_list_them(conn, clean_env, monkeypatch, answer):
    _poll_addresses(conn, clean_env, monkeypatch, [_v4(11, "192.0.2.2", 24)])
    routes = _addr_routes(None)
    routes["resources/ip/addresses"] = answer
    summary = _lnms_collect(conn, clean_env, monkeypatch, routes)
    from patchbay.normalize import normalize
    normalize(conn)
    assert "3 devices" in summary
    failed = not isinstance(answer, tuple) or not (
        answer[0] == 404 and isinstance(answer[1], dict)
        or isinstance(answer[1], dict) and answer[1].get("ip_addresses") == [])
    assert ("addresses request failed" in summary) == failed
    assert _port_ips(conn) == {("r1", "eth0"): ("192.0.2.2/24",)}


def test_librenms_keeps_addresses_of_a_device_whose_ports_failed(conn, clean_env, monkeypatch):
    _poll_addresses(conn, clean_env, monkeypatch, [_v4(11, "192.0.2.2", 24)])
    routes = _addr_routes([_v4(31, "192.0.2.4", 24)])
    routes["devices/1/ports"] = httpx.ReadTimeout("boom")
    _lnms_collect(conn, clean_env, monkeypatch, routes)
    from patchbay.normalize import normalize
    normalize(conn)
    assert _port_ips(conn) == {("r1", "eth0"): ("192.0.2.2/24",)}


def _firewall_reports(conn, ports):
    """What a firewall source writes for r1: {port: (ip, ip6)}."""
    from patchbay.normalize import normalize
    dev = pdb.upsert_device(conn, name="r1", source="opnsense", role="firewall", status="up")
    for name, (ip, ip6) in ports.items():
        pdb.upsert_interface(conn, device_id=dev, name=name, source="opnsense", ip=ip, ip6=ip6)
    normalize(conn)


@pytest.mark.parametrize("firewall_first", [True, False])
def test_a_firewalls_own_addresses_win_over_librenms(conn, clean_env, monkeypatch,
                                                     firewall_first):
    # LibreNMS has one the same, one that is old, and one that the firewall
    # doesn't report
    stale = [_v4(11, "192.0.2.1", 24), _v4(12, "198.51.100.99", 24),
             _v6(12, "2001:db8:2::99", 64)]
    own = {"eth0": ("192.0.2.1/24", None), "eth1": ("198.51.100.1/24", None)}
    steps = [lambda: _firewall_reports(conn, own),
             lambda: _poll_addresses(conn, clean_env, monkeypatch, stale)]
    for step in (steps if firewall_first else steps[::-1]) * 3:
        step()
    _poll_addresses(conn, clean_env, monkeypatch, stale)
    assert _port_ips(conn, "r1") == {("r1", "eth0"): ("192.0.2.1/24",),
                                  ("r1", "eth1"): ("198.51.100.1/24",)}


def test_librenms_two_devices_under_one_name_keep_their_addresses(conn, clean_env, monkeypatch):
    def poll(second, ports={1: [_lnms_port(11, "eth0")], 2: [_lnms_port(21, "eth0")], 3: []}):
        both = [(1, "r1"), (2, "r1"), (3, "srv1")] if second else [(1, "r1"), (3, "srv1")]
        routes = _addr_routes([*first, *([_v4(21, second, 24)] if second else [])],
                              devices=both, ports=ports)
        for d in routes["devices"][1]["devices"][:len(both) - 1]:
            d.update(os="vyos", type="network")
        _lnms_collect(conn, clean_env, monkeypatch, routes)
        from patchbay.normalize import normalize
        normalize(conn)
        return _port_ips(conn)

    first = [_v4(11, "192.0.2.2", 24), _v6(11, "2001:db8:1::2", 64)]
    for _ in range(3):
        assert poll("192.0.2.3") == {("r1", "eth0"): ("192.0.2.3/24", "2001:db8:1::2/64")}
    first = [_v4(11, "192.0.2.20", 24), _v6(11, "2001:db8:1::20", 64)]
    assert poll("192.0.2.30") == {("r1", "eth0"): ("192.0.2.30/24", "2001:db8:1::20/64")}
    # the duplicate goes
    assert poll(None) == {("r1", "eth0"): ("192.0.2.20/24", "2001:db8:1::20/64")}
    first = [_v4(11, "192.0.2.21", 24)]
    assert poll(None) == {("r1", "eth0"): ("192.0.2.21/24",)}


@pytest.mark.parametrize("aliases", [{"opn": "r1"}, {"r1": "opn"}])
def test_a_firewall_under_another_name_connects_once(conn, clean_env, monkeypatch, aliases):
    from patchbay.normalize import normalize
    reported = [_v4(11, "192.0.2.1", 24), _v4(12, "198.51.100.99", 24)]
    for _ in range(3):
        _poll_addresses(conn, clean_env, monkeypatch, reported, aliases=aliases)
        dev = pdb.upsert_device(conn, name="opn", source="opnsense", role="firewall", status="up")
        pdb.upsert_interface(conn, device_id=dev, name="eth0", source="opnsense",
                             ip="192.0.2.1/24")
        normalize(conn, aliases)
    _poll_addresses(conn, clean_env, monkeypatch, reported, aliases=aliases)
    # an alias doesn't merge the two records: only the firewall's has addresses
    assert _port_ips(conn) == {("opn", "eth0"): ("192.0.2.1/24",)}


def test_a_firewall_with_a_domain_name_stays_the_gateway(conn, clean_env, monkeypatch):
    """A plugin calls it r1.lan, LibreNMS r1, with one address. Before LibreNMS
    polls again, it is the firewall's address, so a router that only LibreNMS
    reports, and that sorts first, isn't the gateway."""
    from patchbay.normalize import normalize
    from patchbay.routed import build_routed_graph
    pdb.upsert_subnet(conn, cidr="192.0.2.0/24", source="phpipam")
    devices = [(1, "r1"), (2, "a-rtr")]
    ports = {1: [_lnms_port(11, "eth0")], 2: [_lnms_port(21, "eth0")]}
    routes = _addr_routes([_v4(11, "192.0.2.1", 24), _v4(21, "192.0.2.2", 24)],
                          devices=devices, ports=ports)
    for d in routes["devices"][1]["devices"]:
        d.update(os="vyos", type="network")
    _lnms_collect(conn, clean_env, monkeypatch, routes)
    normalize(conn)
    dev = pdb.upsert_device(conn, name="r1.lan", source="test", role="firewall", status="up")
    pdb.upsert_interface(conn, device_id=dev, name="eth0", source="test", ip="192.0.2.1/24")

    class S:
        routed_order = ()
        wan_names = ()

    def gateway():
        [rail] = build_routed_graph(conn, S)["rails"]
        assert rail["routers"][0].startswith("r1")
        return rail["gateway"]

    assert gateway() == "192.0.2.1/24"      # also while the rows are apart
    normalize(conn)
    assert gateway() == "192.0.2.1/24"
    _lnms_collect(conn, clean_env, monkeypatch, routes)
    normalize(conn)
    assert gateway() == "192.0.2.1/24"


@pytest.mark.parametrize("rows", [
    [{"x": 1}], [{"port_id": [11], "ipv4_address": "192.0.2.9", "ipv4_prefixlen": 24}],
])
def test_librenms_malformed_addresses_keep_the_last_ones(conn, clean_env, monkeypatch, rows):
    _poll_addresses(conn, clean_env, monkeypatch, [_v4(11, "192.0.2.2", 24)])
    assert "3 devices" in _poll_addresses(conn, clean_env, monkeypatch, rows)
    assert _port_ips(conn) == {("r1", "eth0"): ("192.0.2.2/24",)}


def test_librenms_keeps_addresses_of_a_device_that_lists_no_ports(conn, clean_env, monkeypatch):
    _poll_addresses(conn, clean_env, monkeypatch, [_v4(11, "192.0.2.2", 24)])
    ports = {1: [], 2: [_lnms_port(21, "vlan10")], 3: []}
    _poll_addresses(conn, clean_env, monkeypatch, [_v4(21, "192.0.2.3", 24)], ports=ports)
    assert _port_ips(conn) == {("r1", "eth0"): ("192.0.2.2/24",)}
    # ...and they still go once the ports are back and the address isn't listed
    _poll_addresses(conn, clean_env, monkeypatch, [_v4(21, "192.0.2.3", 24)])
    assert _port_ips(conn) == {}


def test_librenms_addresses_follow_a_renamed_record(conn, clean_env, monkeypatch):
    from patchbay.device_rename import _move_record
    _poll_addresses(conn, clean_env, monkeypatch, [_v4(11, "192.0.2.2", 24)])
    _move_record(conn, "r1", "r9")
    _poll_addresses(conn, clean_env, monkeypatch, [_v4(11, "192.0.2.5", 24)],
                    devices=[(1, "r9"), (2, "sw1"), (3, "srv1")])
    assert _port_ips(conn) == {("r9", "eth0"): ("192.0.2.5/24",)}
