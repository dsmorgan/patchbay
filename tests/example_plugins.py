"""Example collector plugins (#641), written as someone outside this repository
would write them: only what docs/collectors.md documents, on made-up data.

`tests/test_plugin_contract.py` runs them, and checks that they import nothing
else and hold no SQL: patchbay's tables aren't part of the contract (#643).
"""
from __future__ import annotations

import sqlite3

from patchbay import db

# the adapters and NICs of the made-up network, for the tests to refer to
FW_NIC, APP_NIC = "02:00:00:00:20:01", "02:00:00:00:20:02"
HOST_NIC = "02:00:00:00:21:01"


class Plugin:
    """What the examples share. A real plugin declares its settings
    (example_settings_plugin.py), and reads its source over the network before
    the first write."""
    name = ""
    contract_version = 4
    settings_fields = ()


class ExampleController(Plugin):
    """A wireless controller: an access point, its uplink, and a client."""
    name = "example-wifi"
    kind = "controller"
    title = "Example WiFi"

    def collect(self, settings, conn: sqlite3.Connection) -> str:
        ap = db.upsert_device(conn, name="ap1", source=self.name, role="ap", status="up",
                              vendor="Example", model="EX-AP 6", os="exos 7.1",
                              mgmt_ip="192.0.2.31")
        db.upsert_interface(conn, device_id=ap, name="eth0", source=self.name,
                            oper_status="up", speed_bps=1_000_000_000)
        # the switch's neighbor, with the port as the controller words it
        db.upsert_link(conn, a_device="ap1", a_interface="eth0",
                       b_device="sw1", b_interface="1/0/3", source=self.name)
        # a switch that the controller hears of and nothing monitors
        db.upsert_link(conn, a_device="ap1", a_interface="eth1",
                       b_device="sw-attic", b_interface="Port 1", source=self.name)
        db.upsert_endpoint(conn, mac="02:00:00:00:30:01", source=self.name, ip="198.51.100.40",
                           hostname="phone", device="ap1", interface="home", vlan=30)
        db.save_sightings(conn, source=self.name, kind="client",
                          rows=[("02:00:00:00:30:01", "198.51.100.40", "phone")])
        db.save_vlans(conn, source=self.name, rows=[(30, "home")])
        # a phone that left the Wi-Fi leaves the access point too
        db.retire_clients(conn, source=self.name, keep=["02:00:00:00:30:01"])
        return "1 access point, 1 client"


class ExampleHypervisor(Plugin):
    """Two hosts. A firewall and an app server run on the first."""
    name = "example-virt"
    kind = "hypervisor"
    title = "Example Virt"

    def collect(self, settings, conn: sqlite3.Connection) -> str:
        for host, mac in (("vmhost1", HOST_NIC), ("vmhost2", "02:00:00:00:21:02")):
            host_id = db.upsert_device(conn, name=host, source=self.name, role="hypervisor",
                                       status="up", vendor="Example", model="EX-Server 1U",
                                       os="exvirt 9.0")
            db.upsert_interface(conn, device_id=host_id, name="nic0", source=self.name,
                                mac=mac, oper_status="up", speed_bps=10_000_000_000)
        # the switch port that the host's NIC last heard
        db.upsert_link(conn, a_device="vmhost1", a_interface="nic0",
                       b_device="sw1", b_interface="1/0/4", source=self.name)
        for vm, mac in (("fw1", FW_NIC), ("app1", APP_NIC)):
            # None: the VM is a device that another source reports, such as a
            # firewall. This poll only says where it runs, and the adapter from
            # a poll before that source came goes
            vm_id = db.upsert_vm(conn, name=vm, source=self.name, host="vmhost1", status="up")
            if vm_id is not None:
                db.upsert_interface(conn, device_id=vm_id, name="Network adapter 1",
                                    source=self.name, mac=mac, oper_status="up")
            db.retire_interfaces(conn, source=self.name, device=vm, prefix="Network adapter ",
                                 keep=["Network adapter 1"] if vm_id is not None else [])
        db.save_adapter_vlans(conn, source=self.name,
                              rows=[(FW_NIC, 20, "pg-20"), (APP_NIC, 30, "pg-30")])
        db.retire_devices(conn, source=self.name, keep=["vmhost1", "vmhost2", "fw1", "app1"])
        return "2 hosts, 2 VMs"


class ExampleFirewall(Plugin):
    """A firewall, about itself."""
    name = "example-fw"
    kind = "firewall"
    title = "Example Firewall"

    def collect(self, settings, conn: sqlite3.Connection) -> str:
        fw = db.upsert_device(conn, name="fw1.example.net", source=self.name, role="firewall",
                              status="up", vendor="Example", model="EX-FW", os="exfw 4.2",
                              mgmt_ip="192.0.2.1")
        for port, ip, mac in (("em0", "192.0.2.1/24", FW_NIC),
                              ("em1", "203.0.113.2/30", "02:00:00:00:22:01")):
            db.upsert_interface(conn, device_id=fw, name=port, source=self.name, ip=ip,
                                mac=mac, oper_status="up", speed_bps=1_000_000_000)
        db.save_subnets(conn, source=self.name, rows=[
            {"cidr": "192.0.2.0/24", "vlan": 20, "description": "servers"}])
        db.save_port_roles(conn, source=self.name,
                           rows=[("fw1.example.net", "em1", "routed", "WAN")])
        # patchbay stamps the secrets, and stores a config only when it changed
        db.save_config(conn, source=self.name, device="fw1.example.net", keep=settings.config_keep,
                       document={"hostname": "fw1", "users": [
                           {"name": "admin", "password": "made-up"}], "options": [
                           {"name": "snmp_community", "value": "made-up"}]})
        return "1 firewall"


class ExampleIpam(Plugin):
    """An address manager: the networks, VLANs, and addresses it documents."""
    name = "example-ipam"
    kind = "ipam"
    title = "Example IPAM"
    addresses = ({"ip": "198.51.100.40", "hostname": "kays-phone", "mac": "02-00-00-00-30-01",
                  "subnet": "198.51.100.0/24", "state": "dhcp"},
                 {"ip": "198.51.100.41", "hostname": "printer", "subnet": "198.51.100.0/24",
                  "description": "second floor", "state": "used"})

    def collect(self, settings, conn: sqlite3.Connection) -> str:
        db.save_vlans(conn, source=self.name, rows=[(30, "users")])
        db.save_subnets(conn, source=self.name, rows=[
            {"cidr": "198.51.100.0/24", "vlan": 30, "description": "users"}])
        db.save_ipam_addresses(conn, source=self.name, rows=self.addresses)
        return f"1 network, {len(self.addresses)} addresses"


class ExampleCable(Plugin):
    """A powerline pair, plugged into a switch port that patchbay would
    otherwise guess an unmanaged switch on."""
    name = "example-plc"
    kind = "cable"
    title = "Example Powerline"
    near = ("plc-a", "eth0")

    def collect(self, settings, conn: sqlite3.Connection) -> str:
        for name in ("plc-a", "plc-b"):
            box = db.upsert_device(conn, name=name, source=self.name, role="switch", status="up")
            for port in ("eth0", "plc0"):
                db.upsert_interface(conn, device_id=box, name=port, source=self.name,
                                    oper_status="up")
        db.upsert_link(conn, a_device="plc-a", a_interface="plc0",
                       b_device="plc-b", b_interface="plc0", source=self.name)
        db.upsert_link(conn, a_device=self.near[0], a_interface=self.near[1],
                       b_device="sw1", b_interface="1/0/5", source=self.name)
        # the hosts that sw1 learns on that port are behind the other adapter
        db.save_passthroughs(conn, source=self.name,
                             rows=[("plc-a", "eth0", "plc-b", "eth0")])
        return "1 pair"


class ExampleDhcp(Plugin):
    """A DHCP and DNS server: its leases, reservations, DNS records, and ranges."""
    name = "example-dhcp"
    kind = "dhcp-dns"
    title = "Example DHCP"
    # (MAC, address, the name that the client sent)
    leases = (("02:00:00:00:30:01", "198.51.100.40", "phone"),)
    # (MAC, address, the name that someone typed)
    reservations = (("02:00:00:00:30:02", "198.51.100.10", "printer"),)
    # (name, address)
    records = (("nas", "198.51.100.11"), ("printer", "198.51.100.10"))

    def collect(self, settings, conn: sqlite3.Connection) -> str:
        db.save_subnets(conn, source=self.name, rows=[
            {"cidr": "198.51.100.0/24", "description": "users"}])
        for mac, ip, name in self.leases:
            db.upsert_endpoint(conn, mac=mac, source=self.name, ip=ip, hostname=name)
        db.save_sightings(conn, source=self.name, kind="lease", rows=self.leases)
        db.save_sightings(conn, source=self.name, kind="static", rows=self.reservations)
        # one row per address: a reservation, or else a DNS record, or else a
        # lease, which says only that the address is handed out
        book = {ip: {"ip": ip, "state": "dhcp"} for _, ip, _ in self.leases}
        book |= {ip: {"ip": ip, "state": "used", "hostname": name} for name, ip in self.records}
        book |= {ip: {"ip": ip, "state": "reserved", "hostname": name, "mac": mac}
                 for mac, ip, name in self.reservations}
        db.save_ipam_addresses(conn, source=self.name, rows=list(book.values()))
        return f"{len(self.leases)} leases, {len(book)} addresses"


class ExampleCounters(Plugin):
    """A switch that reports totals, which two polls turn into rates."""
    name = "example-counters"
    kind = "monitoring"
    title = "Example Counters"

    def read(self) -> tuple[float, dict[str, int]]:
        """When the source read its counters, and the bytes that each port
        received since the switch started."""
        return 1_800_000_000.0, {"p1": 0}

    def collect(self, settings, conn: sqlite3.Connection) -> str:
        at, received = self.read()
        last = db.load_state(conn, source=self.name) or {"at": 0, "received": {}}
        seconds = at - last["at"]
        sw = db.upsert_device(conn, name="sw2", source=self.name, role="switch", status="up")
        for port, total in received.items():
            before = last["received"].get(port)
            # no rate at the first poll, after a restart, or after a long gap
            known = before is not None and total >= before and 0 < seconds <= 900
            rate = round((total - before) * 8 / seconds) if known else None
            db.upsert_interface(conn, device_id=sw, name=port, source=self.name,
                                oper_status="up", in_bps=rate, reports_rates=True)
            db.record_rates(conn, "sw2", port, in_bps=rate)
        db.save_state(conn, source=self.name, value={"at": at, "received": received})
        return f"{len(received)} ports"


class ExampleOther(Plugin):
    """A plugin that sets no kind and no title."""
    name = "example-other"

    def collect(self, settings, conn: sqlite3.Connection) -> str:
        db.upsert_device(conn, name="box1", source=self.name, role="switch", status="up",
                         vendor="Other", model="Other 1")
        db.upsert_link(conn, a_device="box1", a_interface="p1",
                       b_device="sw1", b_interface="1/0/6", source=self.name)
        return "1 device"
