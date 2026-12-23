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
    """What the examples share. A real plugin reads its settings in
    `configured`, and its source over the network before the first write."""
    name = ""
    contract_version = 2

    def configured(self, settings) -> bool:
        return True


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


class ExampleOld:
    """A plugin from before kinds: a name and the two methods, no more."""
    name = "example-old"

    def configured(self, settings) -> bool:
        return True

    def collect(self, settings, conn: sqlite3.Connection) -> str:
        db.upsert_device(conn, name="box1", source=self.name, role="switch", status="up",
                         vendor="Old", model="Old 1")
        db.upsert_link(conn, a_device="box1", a_interface="p1",
                       b_device="sw1", b_interface="1/0/6", source=self.name)
        return "1 device"
