"""The role that LibreNMS's word gives a device (#681), and everything that a
role switches on: the Overview, the map, the alerts, and the known cables."""
from __future__ import annotations

import json
import sqlite3

import httpx
import pytest

from patchbay import attention, db, known_cables, normalize, release
from patchbay.collectors.librenms import LibreNmsCollector, device_role
from patchbay.config import load_settings
from tests.test_collectors import _LnmsFake, _lnms_port, _lnms_routes
from tests.test_db_schema import RELEASES


@pytest.mark.parametrize("os_, type_, hardware, role", [
    ("ios", "network", "WS-C2960X-48TS-L", "switch"),
    ("iosxe", "network", "C9300-24T", "switch"),
    ("procurve", "network", None, "switch"),
    ("arubaos-cx", "network", None, "switch"),
    ("edgeswitch", "network", "USW-24", "switch"),
    ("netgear", "network", "M4300-16X", "switch"),
    ("ironware", "network", None, "switch"),
    ("somethingnew", "network", None, "switch"),       # no OS that patchbay knows
    ("routeros", "network", "CRS326-24G-2S+", "switch"),
    ("routeros", "network", "CSS610-8G-2S+", "switch"),
    ("routeros", "network", "RB5009UG+S+", "router"),
    ("routeros", "network", None, "router"),
    ("edgeos", "network", None, "router"),
    ("vyos", "network", None, "router"),
    ("iosxr", "network", None, "router"),
    ("fortigate", "firewall", None, "firewall"),
    ("panos", "firewall", None, "firewall"),
    ("opnsense", "firewall", None, "firewall"),
    ("freebsd", "server", "amd64", "firewall"),
    ("fortimail", "firewall", None, None),
    ("unifi", "wireless", "U6-Pro", "ap"),
    ("airos", "wireless", None, "ap"),
    # hosts keep having none
    ("linux", "server", None, None),
    ("vmware-esxi", "server", None, None),
    ("windows", "server", None, None),
    ("dsm", "storage", None, None),
    ("apc", "power", None, None),
    ("jetdirect", "printer", None, None),
    ("generic", "server", None, None),
    ("ping", "server", None, None),
    # the operator's own type wins over what patchbay knows of the OS
    ("freebsd", "storage", None, None),
    ("edgeos", "switch", None, "switch"),
    ("ios", "router", None, "router"),
    ("netgear", "server", None, None),
    ("fortimail", "network", None, "switch"),
    ("generic", "network", None, "switch"),
    ("ping", "Wireless", None, "ap"),
    # nothing said yet
    ("netgear", None, None, "switch"),
    ("freebsd", "", None, "firewall"),
    ("ios", None, None, None),
    (None, None, None, None),
])
def test_the_role_from_the_os_and_the_type(os_, type_, hardware, role):
    assert device_role({"os": os_, "type": type_, "hardware": hardware}) == role


class Net:
    """LibreNMS with the devices of `self.devices`, polled by `poll`."""

    def __init__(self, conn, env, monkeypatch):
        self.conn, self.monkeypatch, self.devices, self.links = conn, monkeypatch, {}, []
        env.setenv("LIBRENMS_URL", "http://librenms.example.net")
        env.setenv("LIBRENMS_TOKEN", "testtoken")
        self.settings = load_settings()
        monkeypatch.setattr(httpx, "Client", _LnmsFake)

    def add(self, name, os_, type_, *, up=True, ports=("1/0/1", "1/0/2"), ip=None):
        i = len(self.devices) + 1
        self.devices[name] = {"device_id": i, "sysName": name, "os": os_, "type": type_,
                              "status": int(up), "disabled": 0, "ip": ip,
                              "ports": [_lnms_port(i * 100 + n, p)
                                        for n, p in enumerate(ports)]}

    def collect(self):
        routes = _lnms_routes([], {d["device_id"]: d["ports"] for d in self.devices.values()},
                              links=self.links)
        routes["devices"] = (200, {"status": "ok", "devices": [
            {k: v for k, v in d.items() if k != "ports"} for d in self.devices.values()]})
        self.monkeypatch.setattr(_LnmsFake, "routes", routes)
        LibreNmsCollector().collect(self.settings, self.conn)

    def poll(self):
        self.collect()
        normalize.normalize(self.conn)

    def role(self, name):
        r = self.conn.execute("SELECT role FROM devices WHERE name = ?", (name,)).fetchone()
        return r and r["role"]

    def alerts(self):
        items, _ = attention.attention_items(self.conn, self.settings)
        return {i["key"] for i in items if i["rule"] in ("device-down", "link-down")}


@pytest.fixture
def net(conn, clean_env, monkeypatch):
    return Net(conn, clean_env, monkeypatch)


def forget_roles(conn):
    """The database of an install from before #681: no such device had a role."""
    conn.execute("UPDATE devices SET role = NULL, role_guess = NULL")


@pytest.mark.parametrize("seen_as", ["fw1", "fw1.example.net"])
@pytest.mark.parametrize("own_last", [True, False])
def test_the_devices_own_source_wins_in_any_order(net, seen_as, own_last):
    """LibreNMS calls it a switch; its own API says firewall."""
    net.add(seen_as, "somethingnew", "network")

    def own():
        db.upsert_device(net.conn, name="fw1", source="opnsense", role="firewall",
                         status="up", os="opnsense 26.1")
    if own_last:                      # LibreNMS alone, before the firewall's source is set
        net.poll()
        assert net.role("fw1") == "switch"
        own()
    for step in ((net.collect, own) if own_last else (own, net.collect)) * 3:
        step()
        normalize.normalize(net.conn)
        assert net.role("fw1") == "firewall"
    # a poll in which its own source fails changes nothing
    net.poll()
    assert net.role("fw1") == "firewall"
    # nor does LibreNMS having no opinion
    net.devices[seen_as].update(os="linux", type="server")
    net.poll()
    assert net.role("fw1") == "firewall"
    assert net.conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0] == 1


@pytest.mark.parametrize("name", ["box1", "box1.example.net"])
def test_the_role_follows_librenms(net, name):
    net.add(name, "ios", "network")
    for type_, role in (("network", "switch"), ("firewall", "firewall"), ("wireless", "ap"),
                        ("server", None), ("network", "switch")):
        net.devices[name]["type"] = type_
        net.poll()
        net.poll()
        assert net.role("box1") == role


def test_a_vm_that_librenms_polls_as_a_firewall(net):
    """A firewall VM is the firewall. The VM's role comes back with the type."""
    def vsphere():
        db.upsert_vm(net.conn, name="vfw1", source="vsphere", host="vmhost1", status="up")
        normalize.normalize(net.conn)
    vsphere()
    assert net.role("vfw1") == "vm"
    net.add("vfw1.example.net", "fortigate", "firewall")
    net.add("vm2.example.net", "linux", "server")
    db.upsert_vm(net.conn, name="vm2", source="vsphere", host="vmhost1", status="up")
    for _ in range(2):
        net.poll()
        vsphere()
        assert net.role("vfw1") == "firewall" and net.role("vm2") == "vm"
    assert net.conn.execute("SELECT parent FROM devices WHERE name = 'vfw1'").fetchone()[0] == "vmhost1"
    net.devices["vfw1.example.net"]["type"] = "server"
    net.poll()
    vsphere()
    assert net.role("vfw1") == "vm"


def test_a_plugins_own_role_wins_over_the_type(net):
    db.upsert_device(net.conn, name="cam1", source="zz-cams", role="camera", status="up")
    net.add("cam1.example.net", "somethingnew", "network")
    net.poll()
    net.poll()
    assert net.role("cam1") == "camera"


def test_a_device_that_was_down_before_its_role_waits_until_it_comes_up(net):
    net.add("sw1", "ios", "network")
    net.add("sw2.example.net", "procurve", "network", up=False)
    net.poll()
    forget_roles(net.conn)
    net.poll()
    assert net.role("sw1") == net.role("sw2") == "switch"
    assert net.alerts() == set()
    net.poll()                        # and it stays quiet, poll after poll
    assert net.alerts() == set()
    # ...also when LibreNMS itself stops answering
    later = db.now() + attention.DEVICE_STALE_S + 600
    items = attention._device_down(net.conn, net.settings, later, checked := [])
    assert [i["key"] for i in items] == ["device:sw1"]
    # one that isn't listed is no all-clear
    attention._device_down(net.conn, net.settings, db.now(), checked)
    assert checked == []
    net.devices["sw2.example.net"]["status"] = 1
    net.poll()
    assert net.alerts() == set()
    net.devices["sw2.example.net"]["status"] = net.devices["sw1"]["status"] = 0
    net.poll()
    assert net.alerts() == {"device:sw1", "device:sw2"}


def test_a_new_device_that_is_down_alerts_at_once(net):
    net.add("sw1", "ios", "network", up=False)
    net.poll()
    assert net.alerts() == {"device:sw1"}


def test_a_device_that_librenms_lost_neither_alerts_nor_keeps_its_role(net):
    net.add("sw1", "ios", "network")
    net.add("sw2", "ios", "network")
    net.add("sw3", "ios", "network")
    net.poll()
    # another source owns this record, so LibreNMS can't retire it
    net.conn.execute("UPDATE devices SET source = 'zz-other' WHERE name = 'sw3'")
    del net.devices["sw2"], net.devices["sw3"]
    net.poll()
    assert net.role("sw1") == "switch"
    assert net.conn.execute("SELECT 1 FROM devices WHERE name = 'sw2'").fetchone() is None
    assert net.role("sw3") is None
    net.conn.execute("UPDATE devices SET last_seen = 0 WHERE name = 'sw3'")
    assert net.alerts() == set()


def test_a_cable_pulled_before_the_role_stays_quiet(net):
    """The known-cables memory (#79) is for infrastructure, so an old record
    starts to count the moment its device becomes that."""
    for n in ("sw1", "sw2", "sw3"):
        net.add(n, "ios", "network")
    net.poll()
    for far, port in (("sw2", "1/0/1"), ("sw3", "1/0/2")):
        db.upsert_link(net.conn, a_device="sw1", a_interface=port, b_device=far,
                       b_interface="1/0/1", source="lldp")
    known_cables.record(net.conn, db.now())
    # both cables are out: one was forgotten, one its switch still states
    net.conn.execute("DELETE FROM links WHERE a_device = 'sw2' OR b_device = 'sw2'")
    for p in net.devices["sw1"]["ports"]:
        p["ifOperStatus"] = "down"
    net.links = [{"local_device_id": 1, "local_port_id": 101, "local_port_name": "1/0/2",
                  "remote_hostname": "sw3", "remote_port": "1/0/1"}]
    forget_roles(net.conn)
    net.poll()
    assert net.alerts() == {"link-down:sw1:1/0/2:sw3:1/0/1"}   # as before the role
    # with its role, the memory works from here on
    net.links = []
    net.conn.execute("DELETE FROM links")
    net.poll()
    assert net.alerts() == {"link-down:sw1:1/0/2:sw3:1/0/1"}


def test_a_polled_server_stays_the_host_it_was(net):
    """nas1 and srv1 are hosts on switch ports: no node of their own, no
    alert, no count."""
    from patchbay.web import build_topology_graph

    net.add("sw1", "ios", "network", ports=("Gi0/1", "Gi0/2", "Gi0/3"))
    net.add("nas1.example.net", "dsm", "storage", ports=("eth0",))
    net.add("srv1.example.net", "linux", "server", up=False, ports=("eth0",))
    net.add("ups1.example.net", "apc", "power", ports=("eth0",))
    net.poll()
    for n, host in enumerate(("nas1", "srv1", "ups1"), 1):
        db.upsert_endpoint(net.conn, mac=f"02:00:00:00:00:0{n}", source="fdb", device="sw1",
                           interface=f"Gi0/{n}", hostname=host, ip=f"192.0.2.{n}")
    graph = build_topology_graph(net.conn, net.settings)
    assert {(n["name"], n["role"]) for n in graph["nodes"]} == {
        ("sw1", "switch"), ("nas1", "host"), ("srv1", "host"), ("ups1", "host")}
    assert {(e["source"], e["alab"], e["target"]) for e in graph["links"]} == {
        ("sw1", "Gi0/1", "nas1"), ("sw1", "Gi0/2", "srv1"), ("sw1", "Gi0/3", "ups1")}
    assert net.alerts() == set()
    assert attention.device_totals(net.conn)["total"] == 1
    assert [d["name"] for d in attention.other_devices(net.conn)] == ["nas1", "srv1", "ups1"]


@pytest.mark.parametrize("own", ["fw9", "aa1"])
def test_the_internet_hangs_off_the_firewall_that_reports_it(net, own):
    """A second firewall that only LibreNMS knows sorts first by name, and has
    no gateways of its own."""
    from patchbay.web import build_topology_graph

    net.add("ab1", "fortigate", "firewall")
    net.poll()
    db.upsert_device(net.conn, name=own, source="opnsense", role="firewall", status="up")
    net.conn.execute("INSERT INTO gateways (name, address, status, source, last_seen) "
                     "VALUES ('WAN_DHCP', '198.51.100.1', 'Online', 'opnsense', ?)", (db.now(),))
    graph = build_topology_graph(net.conn, net.settings)
    assert [e["source"] for e in graph["links"] if e["evidence"] == "wan"] == [own]


def _wan_firewall(net):
    from patchbay.web import build_topology_graph

    graph = build_topology_graph(net.conn, net.settings)
    return [e["source"] for e in graph["links"] if e["evidence"] == "wan"]


def test_the_internet_hangs_off_the_firewall_whose_source_wrote_the_gateways(net):
    """A firewall that saves no default route, as a pfSense whose way out isn't
    known: nothing says which firewall has it. A second firewall sorts first by name, and its role is stated too."""
    db.upsert_device(net.conn, name="aa1", source="unifi", role="firewall", status="up")
    db.upsert_device(net.conn, name="fw9", source="pfsense", role="firewall", status="up")
    db.save_gateways(net.conn, source="pfsense", rows=[
        {"name": "WAN_DHCP", "address": "198.51.100.1", "status": "online"}])
    assert _wan_firewall(net) == ["fw9"]


def test_the_default_route_goes_before_the_source_of_the_gateways(net):
    db.upsert_device(net.conn, name="aa1", source="pfsense", role="firewall", status="up")
    db.upsert_device(net.conn, name="fw9", source="opnsense", role="firewall", status="up")
    db.save_gateways(net.conn, source="pfsense", rows=[
        {"name": "WAN_DHCP", "address": "198.51.100.1", "status": "online"}])
    assert _wan_firewall(net) == ["aa1"]
    db.save_routes(net.conn, source="opnsense", rows=[
        {"device": "fw9", "destination": "0.0.0.0/0", "gateway": "198.51.100.1"}])
    assert _wan_firewall(net) == ["fw9"]


def _own_firewall(net, address="192.0.2.1", name="192.0.2.1", role="firewall"):
    """A firewall as its own source reports it: named by the address it is set
    up with."""
    db.upsert_device(net.conn, name=name, source="opnsense", role=role, status="up",
                     mgmt_ip=address)
    normalize.normalize(net.conn)


@pytest.mark.parametrize("type_, os_", [("firewall", "opnsense"), ("server", "freebsd")])
@pytest.mark.parametrize("own_first", [True, False])
def test_one_box_under_two_names_is_shown_once(net, own_first, type_, os_):
    net.add("opnsense.example.net", os_, type_, ip="192.0.2.1")
    if own_first:
        _own_firewall(net)
    else:
        net.poll()
        assert net.role("opnsense") == "firewall"
        _own_firewall(net)          # takes the guess back at once
    for step in (lambda: None, net.poll, lambda: _own_firewall(net), net.poll):
        step()
        assert (net.role("192.0.2.1"), net.role("opnsense")) == ("firewall", None)
    net.collect()                   # not even until the normalize that follows
    assert net.role("opnsense.example.net") is None and net.role("opnsense") is None
    normalize.normalize(net.conn)
    # listed apart, and it neither counts nor alerts
    assert [d["name"] for d in attention.other_devices(net.conn)] == ["opnsense"]
    assert attention.device_totals(net.conn)["total"] == 1
    net.conn.execute("UPDATE devices SET status = 'down'")
    assert net.alerts() == {"device:192.0.2.1"}
    # its own record goes: LibreNMS's stands in from the next poll on
    net.conn.execute("DELETE FROM devices WHERE name = '192.0.2.1'")
    net.poll()
    assert net.role("opnsense") == "firewall"


def _not_reported_lately(net, name="192.0.2.1"):
    net.conn.execute("UPDATE devices SET last_seen = last_seen - ? WHERE name = ?",
                     (attention.DEVICE_STALE_S + 60, name))


def test_a_firewall_that_took_the_address_of_another(net):
    """Nothing removes the old one's record when its source is gone."""
    _own_firewall(net)
    net.add("edge1", "fortigate", "firewall", ip="192.0.2.1")
    net.poll()
    assert net.role("edge1") is None
    _not_reported_lately(net)
    net.poll()
    assert net.role("edge1") == "firewall"
    assert net.alerts() == {"device:192.0.2.1"}         # until someone deletes it
    net.devices["edge1"]["status"] = 0
    net.poll()
    assert net.alerts() == {"device:192.0.2.1", "device:edge1"}


def test_an_outage_of_one_box_under_two_names_alerts_once(net):
    net.add("opnsense.example.net", "opnsense", "firewall", ip="192.0.2.1")
    box = net.devices["opnsense.example.net"]
    for _ in range(2):                  # the second outage is like the first
        net.poll()
        _own_firewall(net)
        assert net.alerts() == set() and net.role("opnsense") is None
        box["status"] = 0               # neither source reaches it
        net.poll()
        assert net.alerts() == set()
        _not_reported_lately(net)
        for _ in range(3):
            net.poll()
            assert net.alerts() == {"device:192.0.2.1"}
        box["status"] = 1


def test_the_same_address_in_another_spelling(net):
    net.add("opnsense", "opnsense", "firewall", ip="2001:db8::1")
    _own_firewall(net, address="2001:0DB8:0:0::1", name="fw1")
    net.poll()
    assert net.role("opnsense") is None


@pytest.mark.parametrize("ours, theirs, role", [
    (None, None, "firewall"),
    ("", "", "firewall"),
    ("192.0.2.1", None, "firewall"),
    ("192.0.2.1", "192.0.2.10", "firewall"),
    ("192.0.2.1", "gw.example.net", "firewall"),       # set up by name: no address
    ("127.0.0.1", "127.0.0.1", "firewall"),
    ("192.0.2.1", "192.0.2.1", "vm"),
    ("192.0.2.1", "192.0.2.1", "unmanaged-switch"),
])
@pytest.mark.parametrize("own_first", [True, False])
def test_what_is_no_second_record_keeps_the_guess(net, own_first, ours, theirs, role):
    net.add("edge1", "fortigate", "firewall", ip=ours)
    for _ in range(2):
        for step in ((lambda: _own_firewall(net, theirs, "other1", role)), net.poll)[
                ::1 if own_first else -1]:
            step()
    assert (net.role("edge1"), net.role("other1")) == ("firewall", role)


@pytest.mark.parametrize("ports", [("eth0",), ("eth0", "eth1")])
@pytest.mark.parametrize("reported", ["office", "office.example.net"])
@pytest.mark.parametrize("os_, type_, role", [("linux", "server", None), ("ios", "network", "switch")])
def test_a_device_under_the_name_of_an_unmanaged_switch(net, reported, os_, type_, role, ports):
    """#795: a server has no role, so it kept the switch's, and its cable."""
    net.add("sw1", "ios", "network", ip="192.0.2.1")
    net.collect()
    declared = [("office", "sw1", "1/0/5")]
    normalize.normalize(net.conn, declared_unmanaged=declared)
    assert net.role("office") == "unmanaged-switch"
    net.add(reported, os_, type_, ip="192.0.2.7", ports=ports)
    for _ in range(3):
        net.collect()
        normalize.normalize(net.conn, declared_unmanaged=declared)
        assert net.role("office") == role
        assert net.role("unmanaged@sw1:1/0/5") == "unmanaged-switch"
        assert {frozenset((r["a_device"], r["b_device"])) for r in net.conn.execute(
            "SELECT a_device, b_device FROM links")} == {frozenset(("sw1", "unmanaged@sw1:1/0/5"))}


def test_two_devices_that_only_librenms_knows_at_one_address(net):
    """Both guesses stand: neither is a source's word."""
    net.add("sw1", "ios", "network", ip="192.0.2.1")
    net.add("sw2", "ios", "network", ip="192.0.2.1")
    net.poll()
    net.poll()
    assert net.role("sw1") == net.role("sw2") == "switch"


def test_an_upgrade_marks_the_roles_that_librenms_gave(tmp_path):
    c = sqlite3.connect(tmp_path / "old.db")
    c.row_factory = sqlite3.Row
    db.init(c)
    for name, os_, role in (("sw1", "netgear", "switch"), ("sw2", "ironware", "switch"),
                            ("fw1", "freebsd", "firewall"), ("fw2", "opnsense 26.1", "firewall"),
                            ("sw3", "unifi 7.4", "switch"), ("srv1", "linux", None)):
        db.upsert_device(c, name=name, source="librenms", os=os_, role=role)
    c.execute("ALTER TABLE devices DROP COLUMN role_guess")
    db.set_state(c, release.STATE_KEY, "0.49.0")
    c.commit()
    db.init(c)
    assert {r["name"] for r in c.execute("SELECT name FROM devices WHERE role_guess")} == {
        "sw1", "sw2", "fw1"}
    c.close()


def _made_by_0_50(path):
    """A database that 0.50.0 made, with a switch whose role is worked out."""
    c = sqlite3.connect(path)
    c.executescript(RELEASES["0.50.0"].read_text(encoding="utf-8"))
    c.execute("INSERT INTO devices (name, os, role, source) "
              "VALUES ('sw1', 'ironware', 'switch', 'librenms')")
    db.set_state(c, release.STATE_KEY, "0.50.0")
    c.commit()
    c.close()


def _start(path, before="", do=None):
    """Run init as a start does, with `do` called once, just before the first
    statement that begins with `before`. Returns the guess stored for sw1."""
    waiting = [do] if do else []

    class Conn(sqlite3.Connection):
        def execute(self, sql, *args):
            if waiting and sql.startswith(before):
                waiting.pop()()
            return super().execute(sql, *args)

    c = sqlite3.connect(path, timeout=0, factory=Conn)
    try:
        db.init(c)
        assert not waiting, f"nothing ran {before}"
        return c.execute("SELECT role_guess FROM devices WHERE name = 'sw1'").fetchone()[0]
    finally:
        c.close()


def test_an_upgrade_cut_off_before_the_marks_makes_them_at_the_next_start(tmp_path):
    def stop():
        raise KeyboardInterrupt

    _made_by_0_50(tmp_path / "whole.db")
    _made_by_0_50(tmp_path / "cut.db")
    with pytest.raises(KeyboardInterrupt):
        _start(tmp_path / "cut.db", "UPDATE devices SET role_guess", stop)
    assert _start(tmp_path / "cut.db") == _start(tmp_path / "whole.db") == 1


def test_a_start_that_finds_the_roles_marked_by_another_leaves_them(tmp_path):
    """The other start finished after this one looked, and a source has stated
    the role since."""
    path = tmp_path / "old.db"
    _made_by_0_50(path)

    def other():
        assert _start(path) == 1
        c = sqlite3.connect(path)
        c.execute("UPDATE devices SET role_guess = NULL")
        c.commit()
        c.close()

    assert _start(path, "BEGIN IMMEDIATE", other) is None


def test_a_lock_fails_the_start_that_marks_roles_and_the_next_one_does_it(tmp_path):
    path = tmp_path / "old.db"
    _made_by_0_50(path)
    poll = sqlite3.connect(path)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        _start(path, "BEGIN IMMEDIATE", lambda: poll.execute("BEGIN IMMEDIATE"))
    assert "role_guess" not in {r[1] for r in poll.execute("PRAGMA table_info(devices)")}
    poll.rollback()
    poll.close()
    assert _start(path) == 1


@pytest.fixture
def page(clean_env, tmp_path, monkeypatch):
    """The web app on the database that `fill(net)` writes."""
    from fastapi.testclient import TestClient

    from patchbay import web
    path = tmp_path / "test.db"
    clean_env.setenv("PATCHBAY_DB", str(path))

    def open_(fill):
        c = sqlite3.connect(path)
        c.row_factory = sqlite3.Row
        db.init(c)
        n = Net(c, clean_env, monkeypatch)
        fill(n)
        n.poll()
        db.set_state(c, "last_poll", json.dumps({"ts": db.now(), "report": []}))
        c.commit()
        c.close()
        return TestClient(web.app)
    return open_


def test_overview_and_topology_show_a_switch_of_any_make(page):
    client = page(lambda n: (n.add("sw1", "ios", "network"), n.add("nas1", "dsm", "storage")))
    body = client.get("/").text
    assert "Nothing to show yet" not in body
    assert 'class="card switch"' in body and 'href="/device/sw1"' in body
    assert "Other monitored devices" in body and 'href="/device/nas1"' in body
    assert '<details class="others" id="other">' in body
    topo = client.get("/topology").text
    assert '"name": "sw1"' in topo and '"name": "nas1"' not in topo


def test_a_poll_with_only_servers_isnt_an_empty_one(page):
    client = page(lambda n: n.add("srv1", "linux", "server"))
    body = client.get("/").text
    assert "Nothing to show yet" not in body and "returned no devices" not in body
    assert '<details class="others" id="other" open>' in body and 'href="/device/srv1"' in body
    topo = client.get("/topology").text
    assert "patchbay read 1 device that it can't place on the map" in topo
    assert "No devices yet" not in topo
