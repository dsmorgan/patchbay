"""Seed a fictional network into a fresh model, for demos and screenshots.

Nothing here describes a real site: names are invented, addresses come from
the RFC 5737/3849 documentation ranges, and every MAC is locally administered
(02:...). The seed writes the same raw evidence collectors would (devices,
interfaces, fdb, VLANs, subnets, config-parsed port membership, IPAM book,
gateways) and then runs the REAL normalizer over it — so inference, endpoint
placement, and link precedence are exercised, not faked.

What a viewer gets: a two-switch fabric with a firewall VM, two hypervisors
and their guests, three APs with wireless clients, an inferred unmanaged
switch, a declared cable to a NAS, a mirror port, a patch panel, spare
ports that carry the hypervisor uplinks' VLANs, IPAM drift findings of
every kind, a firewall config change, a switch config backup
three days old, 24h of sine-wave rate history for the load view, and
LibreNMS pins with each status the Ops panel shows.
Phase 6 shows too: an error-rate spike on one AP uplink that the port
canary has flagged, a silence, a declared tunnel, a transport, and a few
days of alert history, so every tab of /alerts has something on it. The
canary reads samples under 15 minutes old, so it leaves the Active tab
after that; running `patchbay demo` again restores it.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import sqlite3
from types import SimpleNamespace

from . import __version__, alerting, db, expected_tunnels, review, silences, sources, transports, update_check, upgrade_report
from .attention import attention_items
from .normalize import normalize

MARKER = "demo_seed"          # app_state key marking a DB as demo-generated

VLANS = [(1, "mgmt"), (20, "servers"), (30, "iot"), (40, "wifi"), (103, "iscsi"),
         # the internet uplink: a VLAN with no subnet record, discovered as
         # the WAN rail from the default route's exit interface
         (199, "uplink")]
SUBNETS = [
    ("192.0.2.0/24", 1, "management"),
    ("198.51.100.0/24", 20, "servers"),
    ("203.0.113.0/24", 30, "iot devices"),
    ("2001:db8:0:20::/64", 20, "servers v6"),
    # storage network: unrouted on purpose — the routed view's isolated rail
    ("2001:db8:0:103::/64", 103, "iscsi storage"),
    # IPAM-style aggregate: nothing attaches inside it directly, so the
    # routed view's participation filter keeps it off the rails
    ("2001:db8::/32", None, "site aggregate"),
]

# (name, role, vendor, model, os, mgmt_ip, parent)
DEVICES = [
    ("fw1", "firewall", "Deciso", "DEC750", "opnsense 26.1", "192.0.2.1", "hyp1"),
    ("core1", "switch", "Exemplar", "ES-2400X", "exos 9.2", "192.0.2.2", None),
    ("edge1", "switch", "Exemplar", "ES-1200", "exos 9.2", "192.0.2.3", None),
    ("hyp1", "hypervisor", "Supermicro", "X12SPi-TF", "esxi 8.0.3", "192.0.2.10", None),
    ("hyp2", "hypervisor", "Supermicro", "X12SPi-TF", "esxi 8.0.3", "192.0.2.11", None),
    ("ap-attic", "ap", "UbiFi", "AP-6-Pro", "7.0.66", "192.0.2.31", None),
    ("ap-den", "ap", "UbiFi", "AP-6-Lite", "7.0.66", "192.0.2.32", None),
    ("ap-garage", "ap", "UbiFi", "AP-6-Lite", "7.0.66", "192.0.2.33", None),
    # multi-homed on purpose: the routed view's hardest cases (rim dots,
    # pass-under, attachment lines) need a NAS with three legs and
    # hypervisors with storage legs on the public demo (ADR-0002)
    ("nas1", "host", "BoxCo", "NS-424", "nasos 5.2", "192.0.2.21", None),
]

VMS = ["vm-web1", "vm-db1", "vm-git", "vm-media", "vm-backup", "vm-monitor"]

# core1 ports patched through the wall panel: description carries "[n]"
PANEL_RUNS = {1: "hyp1 vmnic0 [1]", 2: "hyp2 vmnic0 [2]", 3: "edge1 uplink [3]",
              5: "den wall jack [5]", 6: "attic AP [6]", 8: "garage AP [8]",
              10: "nas1 lan1 [10]", 12: "office drop [12]"}

LLDP = [  # (a_dev, a_if, b_dev, b_if)
    ("core1", "1/0/1", "hyp1", "vmnic0"),
    ("core1", "1/0/2", "hyp2", "vmnic0"),
    ("core1", "1/0/3", "edge1", "e1/0/1"),
    ("edge1", "e1/0/2", "ap-attic", "eth0"),
    ("edge1", "e1/0/3", "ap-den", "eth0"),
    ("edge1", "e1/0/4", "ap-garage", "eth0"),
]

DECLARED_LINKS = [("edge1", "e1/0/10", "nas1", "lan1")]

WIFI_CLIENTS = [  # (hostname, ip, ap, ssid, vlan)
    ("laptop-kay", "203.0.113.40", "ap-den", "HouseNet", 40),
    ("phone-sam", "203.0.113.41", "ap-den", "HouseNet", 40),
    ("tablet-liv", "203.0.113.42", "ap-attic", "HouseNet", 40),
    ("thermostat", "203.0.113.50", "ap-garage", "IoT", 30),
    ("doorbell", "203.0.113.51", "ap-garage", "IoT", 30),
]

# behind the unmanaged switch on edge1 e1/0/8 (5 MACs, no LLDP -> inferred)
BASEMENT = [("tv-basement", "203.0.113.60"), ("console", "203.0.113.61"),
            ("printer", "192.0.2.61"), ("pi-hole", "192.0.2.62"),
            ("shelly-plug", "203.0.113.62")]

IPAM = [  # (ip, hostname, state) — the "documented" side of drift
    ("192.0.2.1", "fw1", "used"), ("192.0.2.2", "core1", "used"),
    ("192.0.2.3", "edge1", "used"), ("192.0.2.10", "hyp1", "used"),
    ("192.0.2.11", "hyp2", "used"), ("192.0.2.21", "nas1", "used"),
    ("198.51.100.11", "vm-web1", "used"), ("198.51.100.12", "vm-db1", "used"),
    ("198.51.100.13", "vm-git", "used"),
    # drift: documented as web-staging, but the live host answers as vm-media
    ("198.51.100.14", "web-staging", "used"),
    # drift: reserved in IPAM yet a live endpoint uses it (decommission gone wrong)
    ("192.0.2.62", "old-scanner", "reserved"),
    # drift: a fixed asset IPAM still documents that nothing observes
    ("192.0.2.45", "old-nvr", "used"),
    ("203.0.113.50", "thermostat", "dhcp"), ("203.0.113.51", "doorbell", "dhcp"),
]


# Phase 6 (#119). The canary's port: ap-garage's uplink, one of the seeded
# links that already has a day of rate samples.
CANARY_PORT = ("edge1", "e1/0/4")
# The tunnel the firewall reports above, declared as expected.
EXPECTED_TUNNEL = ("fw1", "wireguard", "site-b · wg-peer")
# The demo's one transport. Its host is under .invalid (RFC 2606): it can
# never resolve. It is also disabled, so a poll's dispatch sends nothing to
# it. The Test button ignores that and does try, and fails at DNS. The
# history below reads as if the transport had been on, which is only a story.
TRANSPORT = ("demo-webhook", "generic",
             "https://alerts.example.invalid/patchbay/hooks/demo")
H = 3600.0


def _mac(n: int) -> str:
    return f"02:d3:{(n >> 24) & 255:02x}:{(n >> 16) & 255:02x}:{(n >> 8) & 255:02x}:{n & 255:02x}"


def seed(conn: sqlite3.Connection, *, rnd: random.Random | None = None) -> str:
    rnd = rnd or random.Random(11)   # deterministic: same demo every run
    db.init(conn)
    # one item, so the demo's Ops page shows the To review panel
    review.add(conn, "demo:upgrade-note", "outside", "Example upgrade note",
               "A note about an upgrade appears here until you dismiss it.",
               release=__version__)
    review.add(conn, "demo:upgrade-report", "report", *upgrade_report.sample(),
               release=__version__)
    now = db.now()
    macs = iter(range(0x100, 0x2000, 7))
    mac_of: dict[str, str] = {}

    def mk_mac(key: str) -> str:
        mac_of.setdefault(key, _mac(next(macs)))
        return mac_of[key]

    # hypervisor mini-specs (#44): cores and RAM, as vCenter reports them
    hyp_specs = {"hyp1": (16, 128 * 2 ** 30), "hyp2": (24, 192 * 2 ** 30)}
    ids: dict[str, int] = {}
    # who would report each role: a real source name, never "demo", so the
    # pages that say who reported something have a word for it
    reporter = {"firewall": "opnsense", "ap": "unifi"}
    for name, role, vendor, model, os_, ip, parent in DEVICES:
        cpus, mem = hyp_specs.get(name, (None, None))
        ids[name] = db.upsert_device(
            conn, name=name, source=reporter.get(role, "librenms"), role=role, vendor=vendor,
            model=model, os=os_, mgmt_ip=ip, parent=parent, status="up",
            cpus=cpus, mem_bytes=mem)
    for i, vm in enumerate(VMS):
        vid = db.upsert_device(
            conn, name=vm, source="vsphere", role="vm", status="up",
            parent="hyp1" if i % 2 == 0 else "hyp2",
            mgmt_ip=f"198.51.100.{11 + i}", os="debian 13")
        db.upsert_interface(conn, device_id=vid, name="Network adapter 1",
                            mac=mk_mac(vm), oper_status="up")

    for vid_, vname in VLANS:
        conn.execute("INSERT OR REPLACE INTO vlans (vid, name, source, last_seen) "
                     "VALUES (?, ?, 'librenms', ?)", (vid_, vname, now))
    for cidr, vid_, descr in SUBNETS:
        db.upsert_subnet(conn, cidr=cidr, source="phpipam", vlan=vid_, description=descr)

    # firewall interfaces: routed view of VLAN membership (one leg per subnet).
    # The WAN address keeps its prefix, as OPNsense reports it: IPAM leaves
    # the carrier's /30 undocumented, and the routed view reads it from here
    for iface, ip in (("vmx0", "100.64.10.2/30"), ("vmx1", "192.0.2.1"),
                      ("vmx2", "198.51.100.1"), ("vmx3", "203.0.113.1")):
        db.upsert_interface(conn, device_id=ids["fw1"], name=iface, ip=ip,
                            ip6="2001:db8:0:20::1" if iface == "vmx2" else None,
                            mac=mk_mac(f"fw1:{iface}"), oper_status="up",
                            speed_bps=10_000_000_000)
    # the guest can't see its own tag — the hypervisor's port group can
    conn.execute("INSERT OR REPLACE INTO vnic_vlans (mac, vid, portgroup, source) "
                 "VALUES (?, 20, 'pg-servers', 'vsphere')", (mac_of["fw1:vmx2"],))
    # WAN: vmx0 is an untagged member of the uplink VLAN, and the default
    # route leaves on it — that's how the routed view finds the uplink rail
    conn.execute("INSERT OR REPLACE INTO port_vlans VALUES "
                 "('fw1', 'vmx0', 199, 0, 'config')")
    for dest, gw, proto in (("0.0.0.0/0", "100.64.10.1", "ipv4"),
                            ("::/0", "fe80::1%vmx0", "ipv6")):
        conn.execute("INSERT OR REPLACE INTO routes (device, destination, "
                     "gateway, interface, proto, flags, source, last_seen) "
                     "VALUES ('fw1', ?, ?, 'vmx0', ?, 'UGS', 'opnsense', ?)",
                     (dest, gw, proto, now))
    # a WireGuard tunnel to a second site (#42): the tunnel node draws
    # beside the internet cloud, and the site-b subnet hangs off it via
    # the route through wg1
    db.save_tunnels(conn, device="fw1", source="opnsense", type_="wireguard",
                    rows=[{"name": "site-b · wg-peer", "peer": "192.0.2.200:51820",
                           "interface": "wg1", "status": "up",
                           "last_handshake": now - 45,
                           "detail": "allowed 172.16.44.0/24"}])
    conn.execute("INSERT OR REPLACE INTO routes (device, destination, "
                 "gateway, interface, proto, flags, source, last_seen) "
                 "VALUES ('fw1', '172.16.44.0/24', NULL, 'wg1', 'ipv4', "
                 "'UGS', 'opnsense', ?)", (now,))

    # switches: full port complement, descriptions carry the panel tags
    for dev, prefix, count, speed in (("core1", "1/0/", 24, 10_000_000_000),
                                      ("edge1", "e1/0/", 12, 2_500_000_000)):
        for n in range(1, count + 1):
            iface = f"{prefix}{n}"
            up = any(l[0] == dev and l[1] == iface or l[2] == dev and l[3] == iface
                     for l in LLDP) or (dev, iface) in {("edge1", "e1/0/8"),
                                                        ("edge1", "e1/0/10"),
                                                        ("core1", "1/0/24")}
            db.upsert_interface(
                conn, device_id=ids[dev], name=iface, mac=mk_mac(f"{dev}:{iface}"),
                oper_status="up" if up else "down", admin_status="up",
                speed_bps=speed if up else None,
                # what each port's ifDescr rates it at, and one spare that
                # last ran at 1G (#298)
                rated_speed_bps=speed,
                last_speed_bps=(1_000_000_000 if (dev, iface) == ("core1", "1/0/20")
                                else None),
                description=PANEL_RUNS.get(n) if dev == "core1" else None)
    # hypervisor NICs + vmkernel; vmk1 is the storage leg (multi-homed on
    # the routed view, home = the faster storage network)
    for i, hyp in enumerate(("hyp1", "hyp2")):
        for iface in ("vmnic0", "vmnic1", "vmk0", "vmk1"):
            ip = (f"192.0.2.{10 + i}" if iface == "vmk0" else None)
            ip6 = (f"2001:db8:0:103::{10 + i}" if iface == "vmk1" else None)
            db.upsert_interface(conn, device_id=ids[hyp], name=iface,
                                mac=mk_mac(f"{hyp}:{iface}"),
                                oper_status="up" if iface != "vmnic1" else "down",
                                ip=ip, ip6=ip6,
                                speed_bps=10_000_000_000 if iface.startswith("vmnic") else None)
    # nas1: three legs — mgmt, servers (fast, its home rail), and storage
    for iface, ip, ip6, speed in (
            ("lan1", "192.0.2.21", None, 1_000_000_000),
            ("lan2", "198.51.100.21", None, 10_000_000_000),
            ("lan3", None, "2001:db8:0:103::21", 10_000_000_000)):
        db.upsert_interface(conn, device_id=ids["nas1"], name=iface,
                            mac=mk_mac(f"nas1:{iface}"), oper_status="up",
                            ip=ip, ip6=ip6, speed_bps=speed)
    for ap, *_ in [d for d in DEVICES if d[1] == "ap"]:
        db.upsert_interface(conn, device_id=ids[ap], name="eth0", mac=mk_mac(f"{ap}:eth0"),
                            oper_status="up", speed_bps=2_500_000_000,
                            description="uplink")

    # config-parsed VLAN membership: trunks between fabric, access at the edge
    # ...and spares (#295): core1 1/0/21 carries every VLAN like the
    # hypervisor uplinks, edge1 e1/0/11 too at 2.5G, from edge1's old backup
    trunk_ports = [("core1", "1/0/1"), ("core1", "1/0/2"), ("core1", "1/0/3"),
                   ("edge1", "e1/0/1"), ("core1", "1/0/21"), ("edge1", "e1/0/11")]
    for dev, iface in trunk_ports:
        for vid_, _ in VLANS:
            conn.execute("INSERT OR REPLACE INTO port_vlans VALUES (?, ?, ?, ?, 'oxidized')",
                         (dev, iface, vid_, 0 if vid_ == 1 else 1))
    for dev, iface, vid_ in (("edge1", "e1/0/2", 40), ("edge1", "e1/0/3", 40),
                             ("edge1", "e1/0/4", 40), ("edge1", "e1/0/8", 30),
                             ("edge1", "e1/0/10", 20), ("core1", "1/0/12", 1),
                             ("edge1", "e1/0/6", 40)):
        conn.execute("INSERT OR REPLACE INTO port_vlans VALUES (?, ?, ?, 0, 'oxidized')",
                     (dev, iface, vid_))
    # hyp2's dark storage uplink (vmnic1 to core1 1/0/4) and an exact spare
    # for it; 1/0/21 is a superset of it
    for iface in ("1/0/4", "1/0/22"):
        for vid_ in (1, 20, 103):
            conn.execute("INSERT OR REPLACE INTO port_vlans VALUES "
                         "('core1', ?, ?, ?, 'oxidized')", (iface, vid_, int(vid_ != 1)))
    # a device carries the VLANs on its ports, as the config collector records;
    # normalize floods them on from there
    conn.execute("INSERT OR IGNORE INTO device_vlans (device, vid, source) "
                 "SELECT device, vid, 'config' FROM port_vlans")
    # the mirror port: configured as a SPAN destination, cabled to a probe
    conn.execute("INSERT OR REPLACE INTO port_roles VALUES "
                 "('core1', '1/0/24', 'monitor-dst', 'session 1 mirrors 1/0/1', 'oxidized')")
    conn.execute("INSERT OR REPLACE INTO port_roles VALUES "
                 "('core1', '1/0/1', 'monitor-src', 'session 1 mirrored to 1/0/24', 'oxidized')")
    # when those configs were backed up (#297): edge1's backups have
    # failed for three days, so its VLANs read as old
    conn.executemany("INSERT OR REPLACE INTO config_backups "
                     "(device, source, node, backed_up_at) VALUES (?, 'oxidized', ?, ?)",
                     [("core1", "core1", now - 2 * 3600), ("edge1", "edge1", now - 3 * 86400)])

    for a_dev, a_if, b_dev, b_if in LLDP:
        db.upsert_link(conn, a_device=a_dev, a_interface=a_if,
                       b_device=b_dev, b_interface=b_if, source="lldp")
    db.upsert_link(conn, a_device="hyp2", a_interface="vmnic1",
                   b_device="core1", b_interface="1/0/4", source="vsphere-hint")

    # each VM's adapter sits on the servers port group
    for vm in VMS:
        conn.execute("INSERT OR REPLACE INTO vnic_vlans (mac, vid, portgroup, source) "
                     "VALUES (?, 20, 'pg-servers', 'vsphere')", (mac_of[vm],))
    # switch learning tables: VMs behind their hypervisor uplinks, the
    # basement crowd behind one quiet port (5 MACs + no LLDP -> inferred
    # unmanaged switch), wired NAS behind its declared port
    for i, vm in enumerate(VMS):
        port = "1/0/1" if i % 2 == 0 else "1/0/2"
        conn.execute("INSERT OR REPLACE INTO fdb (device, interface, mac, source) "
                     "VALUES ('core1', ?, ?, 'librenms')", (port, mac_of[vm]))
    for host, _ip in BASEMENT:
        conn.execute("INSERT OR REPLACE INTO fdb (device, interface, mac, source) "
                     "VALUES ('edge1', 'e1/0/8', ?, 'librenms')", (mk_mac(host),))
    conn.execute("INSERT OR REPLACE INTO fdb (device, interface, mac, source) "
                 "VALUES ('edge1', 'e1/0/10', ?, 'librenms')", (mk_mac("nas1"),))

    # address books: live endpoints (ARP/leases/wifi) + the documented IPAM side
    for host, ip in BASEMENT:
        db.upsert_endpoint(conn, mac=mk_mac(host), source="opnsense",
                           ip=ip, hostname=host)
    db.upsert_endpoint(conn, mac=mk_mac("nas1"), source="opnsense",
                       ip="192.0.2.21", hostname="nas1")
    for i, vm in enumerate(VMS):
        db.upsert_endpoint(conn, mac=mac_of[vm], source="opnsense",
                           ip=f"198.51.100.{11 + i}", hostname=vm)
    for host, ip, ap, ssid, vlan in WIFI_CLIENTS:
        db.upsert_endpoint(conn, mac=mk_mac(host), source="unifi", ip=ip,
                           hostname=host, device=ap, interface=ssid, vlan=vlan)
    # drift: a live device nobody documented, and one answering from outside
    # every known subnet
    db.upsert_endpoint(conn, mac=mk_mac("mystery"), source="opnsense",
                       ip="192.0.2.77", hostname="esp32-a1b2c3")
    db.upsert_endpoint(conn, mac=mk_mac("stray"), source="opnsense",
                       ip="198.18.0.9", hostname="lab-bench")
    # ...and the same listings as address sightings, with the hostname each
    # device has over DHCP, which drift compares with IPAM's (#205)
    db.save_sightings(conn, source="opnsense", kind="lease", rows=[
        *((mk_mac(host), ip, host) for host, ip in BASEMENT),
        (mk_mac("nas1"), "192.0.2.21", "nas1"),
        *((mac_of[vm], f"198.51.100.{11 + i}", vm) for i, vm in enumerate(VMS)),
        (mk_mac("mystery"), "192.0.2.77", "esp32-a1b2c3"),
        (mk_mac("stray"), "198.18.0.9", "lab-bench")])
    db.save_sightings(conn, source="unifi", kind="client", rows=[
        (mk_mac(host), ip, host) for host, ip, *_ in WIFI_CLIENTS])
    # every further address the sources report (#579), which the pages list
    # behind a row's "+N": a VM's second address and its IPv6 ones from its
    # guest tools, a laptop's IPv6 from the controller, and the NAS's and
    # the VM's from the firewall's NDP table
    web1 = mac_of[VMS[0]]
    db.save_addresses(conn, source="vsphere", how="guest", rows=[
        (web1, ip, "Network adapter 1") for ip in (
            "198.51.100.11", "198.51.100.40", "2001:db8:0:20::11", "2001:db8:0:20::4011")])
    db.save_addresses(conn, source="unifi", how="client", rows=[
        (mk_mac("laptop-kay"), "2001:db8:0:40::a40")])
    db.save_addresses(conn, source="opnsense", how="ndp", rows=[
        (mk_mac("nas1"), "2001:db8:0:103::21"), (web1, "2001:db8:0:20::11")])
    for ip, host, state in IPAM:
        conn.execute(
            "INSERT OR REPLACE INTO ipam_addresses (ip, hostname, state, last_seen, source) "
            "VALUES (?, ?, ?, ?, 'phpipam')", (ip, host, state, now))

    conn.execute("INSERT OR REPLACE INTO gateways "
                 "(name, address, status, loss, delay, source, last_seen) "
                 "VALUES ('WAN_GW', '100.64.10.1', 'Online', '0.0 %', "
                 "'8.1 ms', 'opnsense', ?)", (now,))

    # firewall config history (#23): a baseline and one change two hours
    # ago, so /configs has a diff and the config-changed rule has an event
    # long enough that the MCP config_diff tool shows the change rather
    # than withholding a small file
    head = """<opnsense>
  <system>
    <hostname>fw1</hostname>
    <domain>example.net</domain>
    <timezone>Etc/UTC</timezone>
    <dnsserver>192.0.2.53</dnsserver>
    <user>
      <name>admin</name>
      <password>$2y$10$demoDemoDemoDemoDemoDeuQ1fictionalHashValue0000000</password>
    </user>
  </system>
  <interfaces>
    <wan><if>vmx0</if><ipaddr>100.64.10.2</ipaddr><subnet>30</subnet></wan>
    <lan><if>vmx1</if><ipaddr>198.51.100.1</ipaddr><subnet>24</subnet></lan>
    <opt1><descr>iot</descr><if>vmx2</if><ipaddr>192.0.2.1</ipaddr><subnet>24</subnet></opt1>
    <opt2><descr>guest</descr><if>vmx3</if><ipaddr>203.0.113.1</ipaddr><subnet>24</subnet></opt2>
  </interfaces>
  <gateways>
    <gateway_item><name>WAN_GW</name><gateway>100.64.10.1</gateway></gateway_item>
  </gateways>
  <filter>
    <rule><descr>lan to any</descr><interface>lan</interface></rule>
    <rule><descr>iot to dns only</descr><interface>opt1</interface></rule>
"""
    tail = """    <rule><descr>guest to wan only</descr><interface>opt2</interface></rule>
    <rule><descr>block iot to lan</descr><interface>opt1</interface></rule>
  </filter>
  <nat>
    <outbound><mode>automatic</mode></outbound>
  </nat>
  <dnsmasq>
    <enable>1</enable>
    <domain>example.net</domain>
  </dnsmasq>
  <syslog>
    <remote>198.51.100.20</remote>
  </syslog>
</opnsense>
"""
    for age, middle, msg in (
            (3 * 86400, "", "demo: initial capture"),
            (2 * 3600, "    <rule><descr>wan to vm-web1:443</descr>"
                       "<interface>wan</interface></rule>\n",
             "demo: publish vm-web1 on 443")):
        text = head + middle + tail
        conn.execute(
            "INSERT INTO config_revisions (device, fetched_at, sha, message, "
            "author, text, source) VALUES ('fw1', ?, ?, ?, 'demo', ?, 'opnsense')",
            (now - age, hashlib.sha256(text.encode()).hexdigest(), msg, text))

    # 24h of samples for every live link end: the load view's peak column.
    # A sine day (quiet at night, busy evenings) + jitter reads believably.
    live_ports = [(l[0], l[1]) for l in LLDP] + [(l[2], l[3]) for l in LLDP]
    # the firewall's VLAN interfaces too: the routed view's load mode reads
    # the router's per-network legs from them
    live_ports += [("fw1", i) for i in ("vmx0", "vmx1", "vmx2", "vmx3")]
    conn.executemany(
        "INSERT INTO rate_history (device, interface, ts, in_bps, out_bps) "
        "VALUES (?, ?, ?, ?, ?)",
        [(dev, iface, now - s * 300,
          int(cap * load * rnd.uniform(0.6, 1.0)),
          int(cap * load * rnd.uniform(0.2, 0.5)))
         for dev, iface in live_ports
         for cap in [2_500_000_000 if dev.startswith(("ap", "edge")) else 10_000_000_000]
         for s in range(288)
         for load in [0.04 + 0.3 * max(0.0, math.sin((now - s * 300) % 86400
                                                     / 86400 * math.pi))]])
    conn.executemany(
        "UPDATE interfaces SET in_bps = ?, out_bps = ? "
        "WHERE name = ? AND device_id = (SELECT id FROM devices WHERE name = ?)",
        [(int(2e8 * rnd.uniform(0.2, 1.5)), int(8e7 * rnd.uniform(0.2, 1.5)),
          iface, dev) for dev, iface in live_ports])

    demo_sources = ("librenms", "oxidized", "phpipam", "unifi", "opnsense", "vsphere")
    for src in demo_sources:
        db.save_raw(conn, source=src, endpoint="demo", payload={"demo": True})
        db.record_source_success(conn, src, now)
    db.save_configured_sources(conn, list(demo_sources))

    # the real engine derives the rest: endpoint placement from fdb, the
    # unmanaged-switch inference, declared links, guest VLAN resolution
    summary = normalize(conn, declared_links=DECLARED_LINKS)
    _seed_pins(conn, now)
    _seed_alerts(conn, now)
    db.save_last_poll(conn, [
        "[ok]   demo: fictional network seeded — nothing here is real",
        f"[ok]   normalize: {summary}"], started=now)
    db.set_state(conn, MARKER, "1")
    # the demo never asks GitHub: Ops shows an install that is up to date
    db.set_state(conn, update_check.STATE_KEY, json.dumps(
        {"checked": db.now(), "latest": __version__, "error": None}))
    return summary


# LibreNMS pins (#309), as the last pin step left them: (hostname, DNS,
# IPAM, override, owner, status, note). Every status the Ops panel shows
# but "pinned this poll", which a refusal in the same run rules out: an
# override the operator set, a name DNS doesn't answer, a device marked
# Don't pin, DNS and IPAM giving different addresses, and writes LibreNMS
# refused 3 hours ago.
PINS = [
    ("ap-attic.example.net", ["192.0.2.31"], [], "192.0.2.31", "patchbay", "pinned", ""),
    ("ap-den.example.net", [], [], None, None, "no DNS answer", ""),
    ("ap-garage.example.net", ["192.0.2.33"], [], None, None, "write refused",
     "writes paused for 21 hours: LibreNMS refused them"),
    ("core1.example.net", ["192.0.2.2"], ["192.0.2.2"], "192.0.2.2", "patchbay", "pinned", ""),
    ("edge1.example.net", ["192.0.2.3"], ["192.0.2.3"], "192.0.2.3", "patchbay", "pinned", ""),
    ("fw1.example.net", ["192.0.2.1"], ["192.0.2.1"], "192.0.2.1", "patchbay", "pinned", ""),
    ("hyp1.example.net", ["192.0.2.10"], ["192.0.2.10"], "198.51.100.10", "operator",
     "differs from DNS", "an override patchbay didn't set"),
    ("hyp2.example.net", ["192.0.2.11"], ["192.0.2.11"], "192.0.2.11", "patchbay", "pinned", ""),
    ("nas1.example.net", ["192.0.2.21", "198.51.100.21"], ["192.0.2.21"], "192.0.2.21",
     "patchbay", "pinned", ""),
    ("printer.example.net", ["192.0.2.61"], [], "192.0.2.61", "operator", "don't pin", ""),
    ("web-staging.example.net", ["198.51.100.24"], ["198.51.100.14"], "198.51.100.24",
     "patchbay", "pinned", ""),
    ("192.0.2.62", [], [], None, None, "monitored by address",
     "LibreNMS monitors it by address"),
]


def _seed_pins(conn: sqlite3.Connection, now: float) -> None:
    import json

    from . import pins

    devices = []
    for i, (host, dns, ipam, override, owner, status, note) in enumerate(PINS, 1):
        dont = status == pins.DONT_PIN
        target = dns[0] if dns else None
        devices.append({"hostname": host, "device_id": i, "librenms_ip": dns[0] if dns else None,
                        "override": override, "dns": dns, "ipam": ipam, "target": target,
                        "owner": owner, "dont_pin": dont, "status": status, "note": note})
        if owner == pins.PATCHBAY:
            pins.record(conn, i, host, override)
        if dont:
            pins.set_dont_pin(conn, i, host, True)
    db.set_state(conn, db.PIN_STATE_KEY, json.dumps(
        {"at": now - 240, "mode": pins.ONCE, "ipam": True, "devices": devices}))
    db.set_state(conn, pins.REFUSAL_KEY, json.dumps(
        {"at": now - 3 * H, "status": 403,
         "why": "LibreNMS refused the write (HTTP 403): its API token may not edit devices"}))


def _seed_alerts(conn: sqlite3.Connection, now: float) -> None:
    """Phase 6: the alerts a few days of this network would have left, made
    by the real engine so the lifecycle rows are the ones a poll writes.

    The port canary is live data: an error-rate spike on one port, over a
    week of its quiet samples. Everything else is history the engine walks
    through with the clock set back, plus the declarations a site makes: a
    transport, an expected tunnel, and a silence. Nothing here is sent
    anywhere; the demo runs no poller."""
    rnd = random.Random(119)   # its own stream: the network above is untouched
    _seed_canary_samples(conn, now, rnd)

    name, kind, url = TRANSPORT
    conn.execute("INSERT INTO alert_transports (name, kind, url, enabled) "
                 "VALUES (?, ?, ?, 0)", (name, kind, url))
    expected_tunnels.add(conn, *EXPECTED_TUNNEL)

    # no site settings, and no source set up: the rules judge the seeded model
    # and nothing else
    bare = SimpleNamespace(**{
        field: None for s in sources.SOURCES.values() for field in s.vars})
    live, _ = attention_items(conn, bare, now=now)
    ipam = next(i for i in live if i["rule"] == "ipam-drift")
    canary = next(i for i in live if i["rule"] == "port-canary")
    ap_down = {"rule": "device-down", "key": "device:ap-garage", "category": "device",
               "severity": "crit", "text": "ap ap-garage is down",
               "href": "/device/ap-garage", "devices": ["ap-garage"]}
    gw = {"rule": "gateway-degraded", "key": "gateway:WAN_GW", "category": "gateway",
          "href": "/", "devices": ["WAN_GW"]}
    steps = [
        (now - 52 * H, [ap_down]),
        (now - 51.5 * H, []),
        (now - 30 * H, [{**gw, "severity": "warn",
                         "text": "gateway WAN_GW loses 14 % (threshold 10 %)"}]),
        (now - 29.5 * H, [{**gw, "severity": "crit",
                           "text": "gateway WAN_GW is Offline"}]),
        (now - 28.5 * H, []),
        (now - 20 * H, [ipam]),
        # one sample over the bar is quiet: the canary needs two
        (now - 300, [ipam, {**canary, "sample_ts": now - 300}]),
    ]
    sent = None
    for at, items in steps:
        sent = _step(conn, items, at) or sent

    # the silence arrives, and the engine's next look finds the IPAM item
    # covered while the canary has its second sample
    silences.add(conn, {
        "kind": "key", "scope": ipam["key"], "until": now + 3 * 86400,
        "reason": "web-staging is being retired; IPAM catches up when the "
                  "migration closes",
        "created_by": "demo", "created_at": now - 120})
    items, _ = attention_items(conn, bare, now=now)
    sent = _step(conn, items, now) or sent
    if sent is not None:
        conn.execute("UPDATE alert_transports SET last_sent_at = ?, "
                     "last_result = 'HTTP 200' WHERE name = ?", (sent, name))


def _step(conn: sqlite3.Connection, items: list[dict], at: float) -> float | None:
    """One engine cycle at `at`, then the delivery events the transport
    would have recorded for what it decided to send. Returns `at` when
    something was sent."""
    notes = alerting.evaluate(conn, items, now=at)
    default = transports.default_route(conn)
    sent = False
    for n in notes:
        route = transports.resolve(n.route, default)
        if route is None or not transports.meets(n.severity, route):
            continue
        row = conn.execute("SELECT id, category, href FROM alerts WHERE key = ? "
                           "ORDER BY id DESC LIMIT 1", (n.key,)).fetchone()
        conn.execute(
            "INSERT INTO alert_events (alert_id, ts, event, key, rule, category, "
            "severity, text, href, detail) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (row["id"], at, "notified", n.key, n.rule, row["category"], n.severity,
             n.text, n.href, TRANSPORT[0]))
        sent = True
    return at if sent else None


def _seed_canary_samples(conn: sqlite3.Connection, now: float,
                         rnd: random.Random) -> None:
    """A week of 5-minute samples for the canary's port. The newest day
    already has rows (the load view's); they gain error rates, and the days
    before them are added. The last three samples are a flood: the rate is
    thousands of times the port's own baseline."""
    dev, iface = CANARY_PORT
    cap = 2_500_000_000

    flood = [(912.4, 0.2), (640.8, 0.1), (388.2, 0.1)]   # newest sample first

    def counters(s: int) -> tuple[float, float]:
        return flood[s] if s < len(flood) else (
            round(rnd.uniform(0.0, 0.4), 3), round(rnd.uniform(0.0, 0.1), 3))

    for s in range(288):
        in_err, out_err = counters(s)
        conn.execute("UPDATE rate_history SET in_errors = ?, out_errors = ? "
                     "WHERE device = ? AND interface = ? AND ts = ?",
                     (in_err, out_err, dev, iface, now - s * 300))
    for s in range(288, 288 * 6 + 144):
        ts = now - s * 300
        load = 0.04 + 0.3 * max(0.0, math.sin(ts % 86400 / 86400 * math.pi))
        in_err, out_err = counters(s)
        db.record_rates(conn, dev, iface, ts=ts,
                        in_bps=int(cap * load * rnd.uniform(0.6, 1.0)),
                        out_bps=int(cap * load * rnd.uniform(0.2, 0.5)),
                        in_errors=in_err, out_errors=out_err)
