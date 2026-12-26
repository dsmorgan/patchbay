"""A router that runs as a VM under another name is one box on the maps (#773)."""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from patchbay import db, device_view, normalize
from patchbay.collectors.vsphere import VsphereCollector
from patchbay.routed import build_routed_graph
from patchbay.web import build_topology_graph
from tests.test_collectors import _VEthCard, _ns, _vs_host, _vs_settings, _vs_stub, _vs_vm
from tests.test_device_roles import Net
from tests.test_routed_drawing import Drawing

A, B, C, VRRP = "02000000aa01", "02000000aa02", "02000000bb01", "00005e000101"


class Site(Net):
    """LibreNMS's devices and vCenter's VMs, each polled through its collector."""

    def __init__(self, conn, env, monkeypatch):
        super().__init__(conn, env, monkeypatch)
        self.vs = _vs_settings(env)
        self.hosts = {n: _vs_host(n, portgroups=(("lan", 10), ("lab", 20)))
                      for n in ("hyp1", "hyp2")}
        self.vms = {}

    def router(self, name, macs, os_="vyos", type_="network", **kw):
        self.add(name, os_, type_, ports=list(macs), **kw)
        for p in self.devices[name]["ports"]:
            p["ifPhysAddress"] = macs[p["ifName"]]

    def vm(self, name, *macs, host="hyp1", ip=None):
        nics = [_VEthCard(":".join(m[i:i + 2] for i in range(0, 12, 2)), pg)
                for m, pg in zip(macs, ("lan", "lab"))]
        for i, nic in enumerate(nics, 1):
            nic.deviceInfo = _ns(label=f"Network adapter {i}")
        self.vms[name] = _vs_vm(name, self.hosts[host], nics=nics)
        self.vms[name].guest.ipAddress = ip

    def polls(self):
        """Three polls, with the same match after each source."""
        _vs_stub(self.monkeypatch, list(self.hosts.values()), list(self.vms.values()))
        seen = []
        for _ in range(3):
            self.poll()
            seen.append(device_view.router_vms(self.conn))
            VsphereCollector().collect(self.vs, self.conn)
            normalize.normalize(self.conn)
            seen.append(device_view.router_vms(self.conn))
        assert all(s == seen[1] for s in seen[1:])
        return seen[1]


def _fill(site):
    """`vyos` is the VM edge-vm, beside fw1, whose VM has its name."""
    c = site.conn
    site.router("vyos", {"eth0": A, "eth0.20": A, "eth1": B, "lo": "0" * 12}, ip="198.51.100.2")
    site.router("fw1", {"vtnet0": C}, "opnsense", "firewall", ip="198.51.100.1")
    site.vm("edge-vm", A, B, ip="198.51.100.2")
    site.vm("fw1", C)
    site.vm("web1", "02000000cc01", ip="198.51.100.21")
    for vid, name, cidr in ((10, "lan", "198.51.100.0/24"), (20, "lab", "203.0.113.0/24")):
        c.execute("INSERT INTO vlans (vid, name, source) VALUES (?, ?, 'test')", (vid, name))
        db.upsert_subnet(c, cidr=cidr, source="test", vlan=vid, description=name)
    assert site.polls() == {"vyos": ("edge-vm", "hyp1")}
    for dev, port, ip in (("vyos", "eth0", "198.51.100.2/24"), ("vyos", "eth1", "203.0.113.2/24"),
                          ("fw1", "vtnet0", "198.51.100.1/24")):
        c.execute("UPDATE interfaces SET ip = ? WHERE name = ? AND device_id = "
                  "(SELECT id FROM devices WHERE name = ?)", (ip, port, dev))
    db.set_state(c, "last_poll", json.dumps({"ts": db.now(), "report": []}))
    c.commit()


@pytest.fixture
def site(clean_env, tmp_path, monkeypatch):
    path = tmp_path / "test.db"
    clean_env.setenv("PATCHBAY_DB", str(path))
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    db.init(c)
    yield Site(c, clean_env, monkeypatch)
    c.close()


def _drawn(site):
    """Everything both maps draw."""
    routed = build_routed_graph(site.conn, site.settings)
    topology = build_topology_graph(site.conn, site.settings)
    return routed, topology


def test_routed_has_the_router_on_the_hypervisor_and_no_vm(site):
    _fill(site)
    graph = _drawn(site)[0]
    assert [(r["name"], r["parent"]) for r in graph["routers"]] == [
        ("fw1", "hyp1"), ("vyos", "hyp1")]
    [box] = graph["hypervisors"]
    assert (box["guests"], box["groups"], box["off"]) == ([], {"v10": ["web1"]}, [])


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node to run the page's script")
def test_routed_draws_both_routers_inside_the_box(site):
    from fastapi.testclient import TestClient

    from patchbay import web
    _fill(site)
    page = TestClient(web.app).get("/routed").text
    [script] = [s for s in re.findall(r"<script>(.*?)</script>", page, re.S) if "const rg = " in s]
    done = subprocess.run(
        ["node", str(Path(__file__).with_name("routed_dom.js")), "?view=routes"],
        input=script, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    drawn = Drawing(json.loads(done.stdout), "lanes")
    assert "edge-vm" not in done.stdout
    [box] = drawn.virt
    assert len(drawn.routers) == 2
    assert all(box[0] <= u0 < u1 <= box[1] for u0, u1, _, _ in drawn.routers)


def test_topology_links_the_router_to_its_hypervisor(site):
    _fill(site)
    graph = _drawn(site)[1]
    # "hide offline & unlinked" goes by these links
    assert {(e["source"], e["target"]) for e in graph["links"]
            if e["evidence"] == "virtualized"} == {("fw1", "hyp1"), ("vyos", "hyp1")}
    assert {z["id"]: z["members"] for z in graph["zones"]} == {
        "hyp:hyp1": ["hyp1", "fw1", "vyos"], "cluster": ["hyp1", "fw1", "vyos", "hyp2"]}
    assert {n["name"]: n["parent"] for n in graph["nodes"]}["vyos"] == "hyp1"
    for name, n in (("vyos", 1), ("hyp1", 2), ("hyp2", 0)):     # the device page's
        assert len(device_view.virtualized_links(site.conn, name)) == n


def test_nothing_is_written(site):
    _fill(site)
    before = list(site.conn.iterdump())
    _drawn(site)
    assert list(site.conn.iterdump()) == before
    assert site.conn.execute("SELECT parent FROM devices WHERE name = 'vyos'").fetchone()[0] is None


def test_an_ha_pair_and_a_match_that_ends(site):
    for i, mac in ((1, A), (2, B)):
        site.router(f"r{i}", {"eth0": mac, "eth0v1": VRRP})
        site.vm(f"edge-{i}", mac, host=f"hyp{i}")
    assert site.polls() == {"r1": ("edge-1", "hyp1"), "r2": ("edge-2", "hyp2")}
    del site.vms["edge-1"]
    site.vm("edge-2", C)
    assert site.polls() == {}


@pytest.mark.parametrize("vms, routers", [
    ({"edge-vm": [A, C]}, {"vyos": {"eth0": A, "eth1": C}, "r2": {"eth0": B, "eth1": C}}),
    ({"edge-vm": [A], "edge-2": [B]}, {"vyos": {"eth0": A, "eth1": B}}),
    ({"edge-vm": [A], "edge-2": [B, C]}, {"vyos": {"eth0": A, "eth1": B}, "r2": {"eth0": C}}),
    ({"edge-vm": [A, C], "web1": [C]}, {"vyos": {"eth0": A}}),
    ({"edge-vm": [VRRP, "0" * 12]}, {"vyos": {"eth0v1": VRRP, "lo": "0" * 12}}),
    ({"vyos": [C], "edge-vm": [A]}, {"vyos": {"eth0": A}}),
], ids=["two routers", "two VMs", "a VM of two", "shared by VMs", "virtual", "own VM"])
def test_an_unclear_match_changes_nothing(site, monkeypatch, vms, routers):
    for name, macs in routers.items():
        site.router(name, macs)
    for name, macs in vms.items():
        site.vm(name, *macs)
    assert site.polls() == {}
    got = _drawn(site)
    monkeypatch.setattr(device_view, "router_vms", lambda conn: {})
    monkeypatch.setattr("patchbay.routed.router_vms", lambda conn: {})
    assert _drawn(site) == got


def test_a_vm_that_is_off_is_not_a_router_that_is_up(site):
    """A router that moved to hardware can have kept the MAC of its old VM."""
    _fill(site)
    c = site.conn
    c.execute("UPDATE devices SET status = 'poweredOff' WHERE name = 'edge-vm'")
    assert device_view.router_vms(c) == {}
    c.execute("UPDATE devices SET status = 'down' WHERE name = 'vyos'")
    assert device_view.router_vms(c) == {"vyos": ("edge-vm", "hyp1")}


def test_only_a_router_or_firewall_on_a_hypervisor(site):
    site.router("sw1", {"1/0/1": A}, "ios")
    site.vm("vsw", A)
    site.router("vyos", {"eth0": B})
    site.vm("edge-vm", B)
    site.vms["edge-vm"].runtime.host = None
    assert site.polls() == {}
    # the role that someone chose is the one that counts
    site.vms["edge-vm"].runtime.host = site.hosts["hyp1"]
    site.conn.execute("INSERT INTO settings (setting, position, entry) VALUES ('device_roles', 0, ?)",
                      (json.dumps({"device": "sw1", "role": "firewall"}),))
    assert site.polls() == {"sw1": ("vsw", "hyp1"), "vyos": ("edge-vm", "hyp1")}
