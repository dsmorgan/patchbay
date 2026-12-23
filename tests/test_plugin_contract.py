"""The plugin contract (#641, ADR-0008): what a collector says about itself,
what core does with it, and what patchbay refuses to load."""

from __future__ import annotations

import ast
import json
import re
import sqlite3
import types
from importlib import metadata
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from patchbay import (
    attention,
    collectors,
    device_view,
    known_cables,
    link_sources,
    neighbors,
    poll,
    routed,
    settings_view,
    snapshot,
    source_kinds,
    sources,
    spare_ports,
)
from patchbay import db as pdb
from patchbay import normalize as nm
from patchbay.config import load_settings
from tests import example_plugins as ex

ROOT = Path(__file__).parent.parent / "src" / "patchbay"
BUILT_IN = tuple(sources.SOURCES)


class Ep:
    """An installed plugin's entry point."""

    def __init__(self, obj, name=None):
        self.obj, self.name, self.value = obj, name or getattr(obj, "name", "x"), "example:plugin"

    def load(self):
        return self.obj() if callable(self.obj) and not isinstance(self.obj, type) else self.obj


@pytest.fixture()
def install(monkeypatch, clean_env):
    """install(plugin, ...) makes these the installed plugins; install() removes
    them all."""
    built_in = collectors.built_in_collectors()

    def do(*plugins):
        monkeypatch.setattr(collectors, "_REGISTRY", dict(built_in))
        monkeypatch.setattr(collectors, "_DECLARED", {})
        monkeypatch.setattr(collectors, "_PLUGINS", [])
        monkeypatch.setattr(collectors, "_discovered", False)
        monkeypatch.setattr(metadata, "entry_points", lambda group: [Ep(p) for p in plugins])
        return collectors.plugins()
    return do


@pytest.fixture()
def still(monkeypatch):
    """One time for a whole test, so two runs leave the same rows."""
    now = pdb.now()
    monkeypatch.setattr(pdb, "now", lambda: now)
    return now


def fresh(path) -> sqlite3.Connection:
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    pdb.init(c)
    return c


def network(conn) -> None:
    """What built-in sources say about the same network."""
    sw = pdb.upsert_device(conn, name="sw1", source="librenms", role="switch", status="up",
                           model="M1", mgmt_ip="192.0.2.2")
    for n in range(1, 9):
        pdb.upsert_interface(conn, device_id=sw, name=f"1/0/{n}", source="librenms",
                             oper_status="up", speed_bps=1_000_000_000)
    # a monitoring source knows the access point and a host by other names,
    # and phpIPAM has records of its own
    pdb.upsert_device(conn, name="ap1.example.net", source="librenms", role="ap",
                      model="linux box", os="linux")
    pdb.upsert_device(conn, name="AP1", source="phpipam", vendor="typed by hand",
                      model="typed by hand")
    pdb.upsert_device(conn, name="vmhost1.example.net", source="librenms",
                      model="some server", vendor="amd64")
    pdb.upsert_device(conn, name="FW1", source="phpipam", vendor="typed by hand")
    pdb.upsert_subnet(conn, cidr="198.51.100.0/24", source="phpipam", vlan=30)
    # five hosts behind one port: patchbay guesses an unmanaged switch there
    conn.executemany("INSERT INTO fdb (device, interface, mac, source) "
                     "VALUES ('sw1', '1/0/5', ?, 'librenms')",
                     [(f"02:00:00:00:50:0{n}",) for n in range(1, 6)])


def cycle(conn, *cols, settings=None):
    """One real poll of these collectors."""
    settings = settings or load_settings()
    by_name = {c.name: c for c in cols}
    report = poll.Report()
    done = poll.run_cycle(conn, settings, by_name, report, configured=list(by_name), full=True)
    assert done.ok, report.lines
    return report.lines


def poll_installed(conn):
    settings = load_settings()
    return cycle(conn, *collectors.available(settings).values(), settings=settings)


def links(conn, *cols) -> set[tuple]:
    return {tuple(r) for r in conn.execute(
        "SELECT a_device, a_interface, b_device, b_interface, source FROM links")}


def sources_at(conn, dev, port) -> set[str]:
    return {r[4] for r in links(conn) if (dev, port) in (r[:2], r[2:4])}


# --- the same treatment as a built-in source of the kind ------------------------------

def picture(conn, own: str, link: str) -> dict:
    """Everything that the rules by kind decide, with the source's own names
    replaced, so that two sources of one kind compare equal."""
    from patchbay import web

    s = load_settings()
    ls = link_sources.read(conn)
    graph = web.build_topology_graph(conn, s)
    colors = dict(ls.for_map(conn)["MAP_COLORS"])
    page = {n: device_view.device_page(conn, n, {}) for n in ("sw1", "ap1", "fw1", "vmhost1", "app1")}
    out = {
        "devices": [dict(r) for r in conn.execute("SELECT * FROM devices ORDER BY name")],
        "links": sorted(links(conn)),
        "known": sorted(tuple(r) for r in conn.execute("SELECT * FROM known_cables")),
        "port_vlans": sorted(tuple(r) for r in conn.execute(
            "SELECT device, interface, vid, tagged FROM port_vlans")),
        "edges": sorted((e["source"], e["target"], e["evidence"], ls.label(e["evidence"]),
                         colors.get(link_sources.map_class(e["evidence"])))
                        for e in graph["links"]),
        "zones": graph["zones"],
        "routed": routed.build_routed_graph(conn, s),
        "vlans": {n: {p: (v["mode"], v["text"], v["why"], v["untagged"])
                      for p, v in p_["port_vlans"].items()} for n, p_ in page.items() if p_},
        "neighbors": sorted(neighbors._heard(conn)),
        "cables": sorted(map(repr, spare_ports.Spares(conn).cables.items())),
        "ttl": [nm._past_ttl({"source": link, "last_seen": pdb.now() - h * 3600}, ls)
                for h in (1, 3, 23, 25)],
    }
    for d in out["devices"]:
        d.pop("id")
    text = json.dumps(out, sort_keys=True, default=str)
    for name in {own, link}:
        text = text.replace(f'"{name}"', '"OWN"').replace(f"'{name}'", "'OWN'")
        text = text.replace(f"reported by {name}", "reported by OWN")
    out = json.loads(text)
    # vSphere's box has its server's name, and a plugin's has its title
    assert out["routed"].pop("virt_name") in (None, "Example Virt")
    for zone in out["zones"]:
        if zone["kind"] == "cluster":
            assert zone.pop("label") in ("virtualization", "Example Virt")
    for rail in out["routed"]["rails"]:
        rail["sources"].sort()      # by name, so the order follows the name
    return out


@pytest.mark.parametrize("plugin, twin, twin_link", [
    (ex.ExampleController, "unifi", "unifi"),
    (ex.ExampleHypervisor, "vsphere", "vsphere-hint"),
    (ex.ExampleFirewall, "opnsense", "opnsense"),
    (ex.ExampleFirewall, "pfsense", "pfsense"),
])
def test_a_plugin_is_treated_as_the_built_in_source_of_its_kind(
        install, still, tmp_path, plugin, twin, twin_link):
    """One collection, once as an installed plugin and once under the built-in
    source's name: every rule by kind comes out the same."""
    other = [p for p in (ex.ExampleHypervisor, ex.ExampleFirewall) if p is not plugin]

    class Twin(plugin):
        name = twin

        def collect(self, settings, conn):
            out = super().collect(settings, conn)
            conn.execute("UPDATE OR REPLACE links SET source = ? WHERE source = ?", (twin_link, twin))
            return out

    a, b = fresh(tmp_path / "a.db"), fresh(tmp_path / "b.db")
    network(a), network(b)
    install(plugin(), *(p() for p in other))
    for _ in range(2):      # sources are read in order of name, so twice settles it
        poll_installed(a)
        cycle(b, Twin(), *(p() for p in other))
    got = picture(a, plugin.name, plugin.name)
    want = picture(b, twin, twin_link)
    for key in want:
        assert got[key] == want[key], key
    assert "OWN" in json.dumps(want)


def test_a_controller_plugin_ranks_and_reads_as_a_controller(install, conn):
    network(conn)
    install(ex.ExampleController())
    poll_installed(conn)
    ap = conn.execute("SELECT * FROM devices WHERE name = 'ap1'").fetchone()
    # LibreNMS's fields win, except the model: the controller knows the hardware
    assert (ap["os"], ap["model"], ap["vendor"]) == ("exos 7.1", "EX-AP 6", "Example")
    assert ("ap1", "eth0", "sw1", "1/0/3", "example-wifi") in links(conn)
    ls = link_sources.read(conn)
    assert ls.label("example-wifi") == "controller" == ls.label("unifi")
    assert "name:sw-attic" in neighbors._heard(conn) or "sw-attic" in str(neighbors._heard(conn))
    # LLDP hears the same cable under the switch's own port name: one cable
    pdb.upsert_link(conn, a_device="ap1", a_interface="lan", b_device="sw1",
                    b_interface="1/0/3.0", source="lldp")
    nm.normalize(conn)
    between = [r for r in links(conn) if {r[0], r[2]} == {"ap1", "sw1"}]
    assert [r[4] for r in between] == ["lldp"]


def test_a_hypervisor_plugin_gives_its_guests_their_vlans(install, conn):
    network(conn)
    install(ex.ExampleHypervisor(), ex.ExampleFirewall())
    poll_installed(conn)
    # the port group's VLAN lands on the port that the firewall names
    assert [tuple(r) for r in conn.execute(
        "SELECT vid, tagged, source FROM port_vlans WHERE device = 'fw1' AND interface = 'em0'")
            ] == [(20, 0, source_kinds.PORT_GROUP)]
    view = device_view.port_vlan_views(conn, "fw1", [])[0]["em0"]
    assert view["why"] == device_view.WHERE_PORT_GROUP
    # Settings doesn't take it for the port's config
    assert settings_view.port_group_sources() == ("vsphere", source_kinds.PORT_GROUP)
    fw = conn.execute("SELECT * FROM devices WHERE name = 'fw1'").fetchone()
    assert (fw["role"], fw["parent"], fw["os"]) == ("firewall", "vmhost1", "exfw 4.2")
    g = routed.build_routed_graph(conn, load_settings())
    assert (g["virt_platform"], g["virt_name"]) == ("example-virt", "Example Virt")


def test_a_hypervisor_plugins_own_port_vlans_survive(install, conn):
    """Only the rows worked out from port groups are replaced on each pass."""
    class Bridges(ex.ExampleHypervisor):
        def collect(self, settings, conn):
            pdb.save_port_vlans(conn, source=self.name, rows=[("vmhost1", "nic0", 20, True)])
            return super().collect(settings, conn)

    network(conn)
    install(Bridges())
    poll_installed(conn)
    nm.normalize(conn)
    assert conn.execute("SELECT COUNT(*) FROM port_vlans WHERE source = 'example-virt'"
                        ).fetchone()[0] == 1
    # a VLAN whose port group is gone goes
    conn.execute("DELETE FROM vnic_vlans")
    nm.normalize(conn)
    assert {r[0] for r in conn.execute("SELECT source FROM port_vlans")} == {"example-virt"}


def test_pfsense_ranks_as_a_firewall(conn):
    """It was in no list, so a hypervisor's or IPAM's word won over it."""
    pdb.upsert_device(conn, name="fw1", source="pfsense", role="firewall", vendor="Netgate",
                      mgmt_ip="192.0.2.1")
    pdb.upsert_device(conn, name="fw1.example.net", source="phpipam", vendor="typed by hand",
                      mgmt_ip="192.0.2.99")
    nm.normalize(conn)
    d = conn.execute("SELECT * FROM devices").fetchall()
    assert [(r["source"], r["vendor"], r["mgmt_ip"]) for r in d] == [
        ("pfsense", "Netgate", "192.0.2.1")]


def test_the_merge_order():
    def src(name, kind):
        return name, source_kinds.Source(name, kind, name, name)

    kinds = source_kinds.Kinds(dict([
        src("zz-poller", "monitoring"), src("aa-poller", "monitoring"), src("a-wifi", "controller"),
        src("names", "dhcp-dns"), src("plc", "cable"), src("what", "other")]))
    names = ["what", "plc", "names", "phpipam", "vsphere", "pfsense", "opnsense", "a-wifi",
             "unifi", "zz-poller", "aa-poller", "librenms", "inference"]
    got = sorted(names, key=kinds.merge_rank)
    # a built-in source leads its kind, whatever a plugin is called
    assert got == ["librenms", "aa-poller", "zz-poller", "unifi", "a-wifi", "opnsense",
                   "pfsense", "vsphere", "phpipam", "names", "plc", "what", "inference"]
    # no order among the ones without a kind: the freshest record leads
    assert kinds.merge_rank("what") == kinds.merge_rank("inference") == kinds.merge_rank("no-such")


# --- a cable source -------------------------------------------------------------------

def ghosts(conn) -> list[str]:
    return [r[0] for r in conn.execute("SELECT name FROM devices WHERE source = 'inference'")]


def test_a_cable_source_replaces_a_guessed_switch(install, conn):
    network(conn)
    nm.normalize(conn)
    assert ghosts(conn) and "fdb-inference" in sources_at(conn, "sw1", "1/0/5")
    install(ex.ExampleCable())
    poll_installed(conn)
    assert ghosts(conn) == [] and sources_at(conn, "sw1", "1/0/5") == {"example-plc"}
    # link-down remembers it like any other stated cable
    assert (("plc-a", "eth0"), ("sw1", "1/0/5")) in known_cables.stated(conn)
    assert conn.execute("SELECT COUNT(*) FROM known_cables").fetchone()[0] == 2


@pytest.mark.parametrize("far", ["box:p1", "plc-a:eth0", "plc-a"])
def test_a_declared_cable_wins_over_a_cable_source(install, clean_env, tmp_path, far):
    """Whether it contradicts the source, or names the same cable."""
    clean_env.setenv("PATCHBAY_LINKS", f"sw1:1/0/5={far}")
    conn = fresh(tmp_path / "test.db")
    network(conn)
    pdb.upsert_device(conn, name="box", source="librenms", role="switch", status="up")
    install(ex.ExampleCable())
    for _ in range(2):      # and it holds from poll to poll
        poll_installed(conn)
        assert sources_at(conn, "sw1", "1/0/5") == {"declared"}
    want = ("plc-a", "eth0") if far.startswith("plc-a") else ("box", "p1")
    row = next(r for r in links(conn) if r[4] == "declared")
    # a declaration that leaves the far port open takes it from the source
    assert want in (row[:2], row[2:4])
    assert "example-plc" in sources_at(conn, "plc-a", "plc0")


def test_a_declared_cable_that_a_hint_confirms_still_wins(install, clean_env, tmp_path):
    clean_env.setenv("PATCHBAY_LINKS", "sw1:1/0/5=vmhost1:nic0")
    conn = fresh(tmp_path / "test.db")
    network(conn)
    install(ex.ExampleCable())
    for _ in range(2):
        pdb.upsert_link(conn, a_device="sw1", a_interface="1/0/5", b_device="vmhost1",
                        b_interface="nic0", source="vsphere-hint")
        poll_installed(conn)
        assert sources_at(conn, "sw1", "1/0/5") == {"vsphere-hint"}


@pytest.mark.parametrize("rival, wins", [("lldp", "lldp"), ("unifi", "unifi"),
                                         ("vsphere-hint", "example-plc"),
                                         ("fdb-uplink", "example-plc")])
def test_where_a_cable_source_ranks(install, conn, rival, wins):
    network(conn)
    pdb.upsert_device(conn, name="other1", source="librenms", role="switch", status="up")
    pdb.upsert_link(conn, a_device="sw1", a_interface="1/0/5", b_device="other1",
                    b_interface="p1", source=rival)
    install(ex.ExampleCable())
    poll_installed(conn)
    assert sources_at(conn, "sw1", "1/0/5") == {wins}


def test_the_map_names_and_colors_a_cable_source(install, clean_env, tmp_path):
    from patchbay import web

    conn = fresh(tmp_path / "test.db")
    network(conn)
    install(ex.ExampleCable())
    poll_installed(conn)
    conn.commit()
    client = TestClient(web.app)
    page = client.get("/topology").text
    assert ".edge.src-example-plc { stroke: var(--r-router); }" in page
    assert "reported by Example Powerline" in page
    assert '"src-example-plc": "Example Powerline"' in page
    assert '"cls": "src-example-plc' in page
    assert "Example Powerline</td>" in client.get("/device/plc-a").text.replace("\n", "")
    assert "Example Powerline" in client.get("/ops?tab=collect").text


def test_a_cable_sources_pass_through_places_the_hosts(install, conn):
    """The guessed switch goes, and its hosts are at the far adapter."""
    network(conn)
    nm.normalize(conn)
    assert len(ghosts(conn)) == 1
    install(ex.ExampleCable())
    for _ in range(2):
        poll_installed(conn)
        assert ghosts(conn) == []
        assert {tuple(r) for r in conn.execute(
            "SELECT device, interface FROM endpoints WHERE mac LIKE '02:00:00:00:50:%'")
                } == {("plc-b", "eth0")}
    assert conn.execute("SELECT COUNT(*) FROM endpoints WHERE device = 'plc-b'").fetchone()[0] == 5


@pytest.mark.parametrize("kind", ["cable", "hypervisor"])
def test_a_pass_through_lasts_two_hours_whatever_the_kind(install, conn, kind):
    """A hypervisor's hint lasts a day, and its pass-through doesn't."""
    network(conn)
    cycle(conn, plugin(kind=kind))
    for hours, left in ((1.9, 1), (2.1, 0)):
        conn.execute("UPDATE passthroughs SET last_seen = ?", (pdb.now() - hours * 3600,))
        nm.normalize(conn)
        assert conn.execute("SELECT COUNT(*) FROM passthroughs").fetchone()[0] == left


def test_the_legend_leaves_out_a_cable_source_without_links(install, conn):
    network(conn)
    install(ex.ExampleCable())
    poll_installed(conn)
    assert link_sources.read(conn).for_map(conn)["MAP_CABLE_TITLES"] == ["Example Powerline"]
    conn.execute("DELETE FROM links WHERE source = 'example-plc'")
    assert link_sources.read(conn).for_map(conn)["MAP_CABLE_TITLES"] == []


@pytest.mark.parametrize("sources_, label, platform", [
    (("vsphere", "vsphere"), "vc", "vsphere"),
    (("example-virt", "example-virt"), "Example Virt", "example-virt"),
    (("vsphere", "example-virt"), "virtualization", None)])
def test_the_virtualization_box_names_no_platform_when_there_are_two(
        conn, clean_env, sources_, label, platform):
    from patchbay import web

    clean_env.setenv("VSPHERE_HOST", "vc.example.net")
    conn.execute("INSERT INTO source_kinds VALUES ('example-virt', 'hypervisor', 'Example Virt')")
    for n, source in enumerate(sources_):
        pdb.upsert_device(conn, name=f"h{n}", source=source, role="hypervisor", status="up")
    settings = load_settings()
    g = routed.build_routed_graph(conn, settings)
    assert (g["virt_name"] or "virtualization", g["virt_platform"]) == (label, platform)
    zones = web.build_topology_graph(conn, settings)["zones"]
    assert [z["label"] for z in zones if z["kind"] == "cluster"] == [label]


def test_two_cable_sources_on_one_port_both_stay(conn):
    """As documented: patchbay has no way to tell which one is right."""
    class Other(ex.ExampleCable):
        name = "example-bridge"
        near = ("bridge-a", "eth0")

    network(conn)
    cycle(conn, ex.ExampleCable(), Other())
    assert sources_at(conn, "sw1", "1/0/5") == {"example-plc", "example-bridge"}


# --- the database without the plugin --------------------------------------------------

def test_everything_reads_the_same_without_the_plugins(install, still, clean_env, tmp_path,
                                                       monkeypatch):
    from patchbay import web

    conn = fresh(tmp_path / "test.db")
    network(conn)
    install(ex.ExampleController(), ex.ExampleHypervisor(), ex.ExampleFirewall(),
            ex.ExampleCable(), ex.ExampleOther())
    poll_installed(conn)
    conn.commit()
    client = TestClient(web.app)
    pages = ("/topology", "/routed", "/device/sw1", "/device/fw1", "/vlans")

    def seen():
        # the header names the sources that are set up, which these no longer are
        monkeypatch.setattr(web, "source_ages", lambda *a, **k: {})
        graph = web.build_topology_graph(conn, load_settings())
        return (web.topology_json(graph), routed.build_routed_graph(conn, load_settings()),
                [re.search(r"<main.*</main>", client.get(p).text, re.S)[0] for p in pages],
                snapshot.generate(load_settings()))
    with_plugins = seen()
    assert install() == []
    assert seen() == with_plugins
    # ... and so does a pass over the copy
    before = links(conn), [dict(r) for r in conn.execute("SELECT * FROM devices ORDER BY id")]
    nm.normalize(conn)
    assert (links(conn), [dict(r) for r in conn.execute("SELECT * FROM devices ORDER BY id")]) == before


def test_a_database_from_the_previous_release_works(conn, install):
    """It has no table: a reader that can't migrate goes by the built-in kinds
    and the plugins' names, and the next start adds the table."""
    conn.execute("DROP TABLE source_kinds")
    pdb.upsert_link(conn, a_device="a", a_interface="1", b_device="b", b_interface="1",
                    source="example-plc")
    ls = link_sources.read(conn)
    assert ls.controller == ("omada", "unifi") and ls.hint == ("vsphere-hint",) and ls.cable == ()
    assert ls.label("example-plc") == "example-plc"
    assert ls.for_map(conn)["MAP_LABELS"]["src-example-plc"] == "example-plc"
    pdb.init(conn)
    install(ex.ExampleCable())
    poll_installed(conn)
    assert link_sources.read(conn).cable == ("example-plc",)


def test_the_kind_is_stored_only_with_a_poll_that_landed(install, conn):
    class Fails(ex.ExampleCable):
        def collect(self, settings, conn):
            super().collect(settings, conn)
            raise RuntimeError("gone")

    settings = load_settings()
    poll.run_cycle(conn, settings, {"example-plc": Fails()}, poll.Report(),
                   configured=["example-plc"], full=True)
    assert source_kinds.read(conn).kind("example-plc") == "other"
    cycle(conn, ex.ExampleCable())
    assert source_kinds.read(conn).kind("example-plc") == "cable"
    # a later version of the plugin can change its mind

    class Later(ex.ExampleCable):
        kind, title = "other", None
    cycle(conn, Later())
    kinds = source_kinds.read(conn)
    assert (kinds.kind("example-plc"), kinds.title("example-plc")) == ("other", "example-plc")


def test_a_kind_from_a_later_release_reads_as_other(conn):
    conn.execute("INSERT INTO source_kinds VALUES ('x', 'overlay', 'X')")
    assert source_kinds.read(conn).kind("x") == "other"
    # and a stored row never changes a built-in source
    conn.execute("INSERT INTO source_kinds VALUES ('unifi', 'cable', 'Mine')")
    assert source_kinds.read(conn).sources["unifi"] == source_kinds.built_in()["unifi"]


# --- a plugin without a kind ----------------------------------------------------------

def test_a_plugin_without_a_kind_is_other(install, conn):
    network(conn)
    pdb.upsert_device(conn, name="box1.example.net", source="phpipam", vendor="typed by hand")
    assert install(ex.ExampleOther())[0]["error"] == ""
    poll_installed(conn)
    kinds = source_kinds.read(conn)
    assert (kinds.kind("example-other"), kinds.title("example-other")) == ("other", "example-other")
    # last in a merge, as before: phpIPAM's vendor wins, and it fills the gap
    box = conn.execute("SELECT * FROM devices WHERE name = 'box1'").fetchone()
    assert (box["vendor"], box["model"]) == ("typed by hand", "Other 1")
    # its cable is on the map under its name, and in no tier
    ls = link_sources.read(conn)
    assert sources_at(conn, "sw1", "1/0/6") == {"example-other"}
    assert ls.label("example-other") == "example-other"
    assert "example-other" not in (*ls.stated, *ls.over_inferred_switch, *ls.by_trust)
    assert dict(ls.for_map(conn)["MAP_COLORS"]) == {
        "vspherehint": "--r-hyp", "omada": "--r-ap", "unifi": "--r-ap"}


def test_a_plugin_without_a_kind_still_reports_port_groups(install, conn):
    class Other(ex.ExampleHypervisor):
        name, kind = "other-virt", None

    network(conn)
    install(Other(), ex.ExampleFirewall())
    poll_installed(conn)
    assert conn.execute("SELECT vid FROM port_vlans WHERE device = 'fw1' AND interface = 'em0'"
                        ).fetchone()[0] == 20


# --- what patchbay refuses to load ----------------------------------------------------

def plugin(**attrs):
    return type("P", (ex.ExampleCable,), attrs)()


@pytest.mark.parametrize("attrs, why", [
    *(({"name": n}, "is a built-in source's") for n in BUILT_IN),
    *(({"name": n}, "lowercase letters") for n in (
        "UniFi", "a b", " plc", "plc\n", "9plc", "-plc", "p_lc", "plç", "a" * 41, "p<c>")),
    ({"configured": "x"}, "its configured isn't a method"),
    ({"settings_fields": None}, "it has no settings_fields. A plugin that needs no settings"),
    *(({"contract_version": v}, f"it was written for version {v} of the plugin contract, and this "
       f"patchbay needs version {collectors.OLDEST_VERSION} or later. Install a newer version")
      for v in (1, 2, 3)),
    ({"collect": "x"}, "it has no collect() method"),
    *(({"name": n}, "means something else") for n in sorted(link_sources.RESERVED)),
    ({"name": "vsphere-hint"}, "means something else"),
    ({"contract_version": collectors.CONTRACT_VERSION + 1},
     f"it needs version {collectors.CONTRACT_VERSION + 1} of the plugin contract"),
    ({"contract_version": "2"}, "isn't a whole number"),
    ({"contract_version": True}, "isn't a whole number"),
    ({"contract_version": 0}, "isn't a whole number"),
    ({"kind": "router"}, "isn't one that patchbay knows"),
    ({"kind": ["cable"]}, "isn't one that patchbay knows"),
    ({"name": ""}, "it has no name"),
    ({"name": None}, "it has no name"),
])
def test_a_plugin_that_must_not_load(install, attrs, why):
    before = dict(collectors.built_in_collectors())
    found = install(plugin(**attrs), ex.ExampleController())
    assert why in found[0]["error"] and found[0]["collector"] == ""
    # the built-in sources and the other plugin stay
    assert collectors.all_collectors() == before | {"example-wifi": collectors.all_collectors()["example-wifi"]}


def test_a_plugin_from_before_versions_gets_the_message_not_a_crash(install):
    """It has a name and two methods, and reads its own variables."""
    class Old:
        name = "example-old"

        def configured(self, settings):
            raise AssertionError("never asked")
        collect = configured
    assert "written for version 1 of the plugin contract" in install(Old())[0]["error"]
    assert "example-old" not in collectors.available(load_settings())


def test_a_plugin_without_settings_is_polled_once_its_installed(install):
    install(ex.ExampleCable(), plugin(name="acme", configured=lambda self, settings: False))
    assert list(collectors.available(load_settings())) == ["example-plc"]


def test_every_word_that_patchbay_stores_as_a_source_is_reserved():
    """`source = 'config'` in SQL, or source="fdb" in a call: no plugin may
    have such a name."""
    words = set()
    for path in ROOT.rglob("*.py"):
        words |= set(re.findall(r"""source\s*(?:=|!=)\s*['"]([a-z][a-z0-9-]*)['"]""",
                                path.read_text()))
    assert {"config", "patchbay", "trunk", "lldp"} <= words
    assert words <= link_sources.RESERVED | NAMES


@pytest.mark.parametrize("error", [RuntimeError("token hunter2"), SystemExit("token hunter2")])
@pytest.mark.parametrize("where", ["configured", "factory", "import"])
def test_a_plugin_that_raises_stops_nothing(install, clean_env, tmp_path, monkeypatch, caplog,
                                            capsys, error, where):
    from patchbay import cli, web

    monkeypatch.setattr(collectors, "_CHECK_LOGGED", set())

    def fail(*args):
        raise error
    bad = plugin(configured=lambda self, settings: fail()) if where == "configured" else fail
    conn = fresh(tmp_path / "test.db")
    install(bad, ex.ExampleController())
    if where == "import":
        monkeypatch.setattr(Ep, "load", lambda self: fail() if self.obj is bad else self.obj)
    assert list(collectors.available(load_settings())) == ["example-wifi"]
    assert attention.configured_sources(load_settings()) == ["example-wifi"]
    monkeypatch.setattr("sys.argv", ["patchbay", "poll"])
    assert not cli.main()
    assert conn.execute("SELECT 1 FROM devices WHERE name = 'ap1'").fetchone()
    client = TestClient(web.app)
    texts = [client.get(p) for p in ("/", "/ops", "/settings/sources")]
    assert [r.status_code for r in texts] == [200] * 3
    assert type(error).__name__ in texts[-1].text
    seen = caplog.text + "".join(capsys.readouterr()) + "".join(r.text for r in texts)
    assert "hunter2" not in seen
    assert caplog.text.count(type(error).__name__ + "\n") == 1     # once, not per page


@pytest.mark.parametrize("returning", [False, True])
def test_a_source_is_there_during_its_own_first_poll(install, clean_env, conn, returning):
    """The stored list is the last poll's, which doesn't have it yet (#643)."""
    install()

    def rows(self, settings, conn):
        return str(pdb.save_gateways(conn, source=self.name, rows=[{"name": "WAN", "status": self.name}]))
    cols = {n: plugin(name=n, collect=rows) for n in ("acme-a", "acme-b")}

    def poll_all(*names):
        poll.run_cycle(conn, load_settings(), {n: cols[n] for n in names}, poll.Report(),
                       configured=list(names), full=True)
        return [r[0] for r in conn.execute("SELECT source FROM gateways")]
    if returning:
        assert poll_all("acme-a") == ["acme-a"]
        conn.execute("DELETE FROM gateways")
    assert poll_all("acme-b") == ["acme-b"]
    conn.execute("DELETE FROM gateways")
    # b runs after a, and must not take over what a has just stored
    assert [poll_all("acme-a", "acme-b") for _ in range(2)] == [["acme-a"]] * 2
    assert poll_all("acme-b") == ["acme-a"]     # the last list still has it
    assert poll_all("acme-b") == ["acme-b"]     # now it's gone


@pytest.mark.parametrize("checks", [True, False])
def test_a_check_that_no_longer_runs_isnt_broken(monkeypatch, checks):
    """A plugin whose settings someone clears is turned off, not broken."""
    monkeypatch.setattr(collectors, "_CHECK_LOGGED", {"acme"})
    declared = types.SimpleNamespace(fields=("url",), checks=checks)
    monkeypatch.setattr(collectors, "declaration", lambda c: declared)
    settings = types.SimpleNamespace(plugins={} if checks else {"acme": {}})
    assert collectors.check_configured("acme", object(), settings) == (not checks, None)
    assert collectors.failed_checks() == frozenset()


@pytest.mark.parametrize("loaded_before", [True, False])
@pytest.mark.parametrize("how", ["configured", "import", "refused"])
def test_a_broken_plugin_gets_its_rows_back(install, clean_env, monkeypatch, conn, how,
                                            loaded_before):
    """A plugin that fails to load, or whose configured() raises, wasn't
    removed (#643). One that was, or that says it's turned off, was."""
    monkeypatch.setattr(collectors, "_CHECK_LOGGED", set())
    works = [True]

    def check(self, settings):
        return works[0] if isinstance(works[0], bool) else 1 / 0

    def gateways(status):
        return lambda self, settings, conn: str(pdb.save_gateways(conn, source=self.name, rows=[
            {"name": "WAN", "status": status}]))
    # its entry point has another name than the plugin
    a = plugin(name="acme-a", configured=check, collect=gateways("a"))
    b = plugin(name="acme-b", collect=gateways("b"))

    def poll_all():
        settings = load_settings()
        cols = {n: c for n, c in collectors.available(settings).items() if n.startswith("acme")}
        poll.run_cycle(conn, settings, cols, poll.Report(), configured=list(cols), full=True)
        return [tuple(r) for r in conn.execute("SELECT status, source FROM gateways")]

    def reinstall(first):
        install()
        monkeypatch.setattr(collectors, "_discovered", False)
        monkeypatch.setattr(metadata, "entry_points", lambda group: [*first, Ep(b)])

    reinstall([Ep(a, "first")])
    assert poll_all() == [("a", "acme-a")]
    if not loaded_before:
        conn.execute("DELETE FROM app_state WHERE key = ?", (poll.PLUGIN_NAMES,))
    if how == "configured":
        works[0] = None
    elif how == "import":
        def fail():
            raise ImportError("x")
        reinstall([Ep(fail, "first")])
    else:
        reinstall([Ep(plugin(name="acme-a", contract_version=99), "first")])
    assert [poll_all() for _ in range(3)] == [[("a", "acme-a")]] * 3
    works[0] = True
    reinstall([Ep(a, "first")])
    assert [poll_all() for _ in range(2)] == [[("a", "acme-a")]] * 2
    if how == "configured":
        works[0] = False                    # turned off
    else:
        reinstall([])                       # removed
    assert [poll_all() for _ in range(2)][1] == [("b", "acme-b")]


def test_a_plugin_cant_write_as_another_source(install, conn):
    def collect(self, settings, conn):
        pdb.save_mac_table(conn, source="librenms", rows=[])
        return ""
    settings = load_settings()
    pdb.save_mac_table(conn, source="librenms", rows=[
        {"device": "sw1", "interface": "p", "mac": ex.APP_NIC}])
    conn.commit()
    p, report = plugin(collect=collect), poll.Report()
    assert not poll.run_cycle(conn, settings, {p.name: p}, report, configured=[p.name], full=True).ok
    assert "own name, example-plc" in " ".join(report.lines)
    assert conn.execute("SELECT COUNT(*) FROM fdb").fetchone()[0] == 1


def test_a_plugin_that_exits_while_it_collects_fails_alone(
        install, clean_env, tmp_path, monkeypatch, caplog, capsys):
    from patchbay import alerting, cli, web

    def collect(self, settings, conn):
        pdb.upsert_device(conn, name="half-done", source=self.name)
        raise SystemExit(message)

    message = "token hunter2"      # not in the traceback's source line
    ran = []
    run = alerting.run
    monkeypatch.setattr(alerting, "run", lambda *a, **k: ran.append(1) or run(*a, **k))
    conn = fresh(tmp_path / "test.db")
    # it's polled before example-wifi
    install(plugin(collect=collect, poll_mode=collect), ex.ExampleController())
    monkeypatch.setattr("sys.argv", ["patchbay", "poll"])
    assert cli.main() == 1
    assert ran == [1]
    names = {r[0] for r in conn.execute("SELECT name FROM devices")}
    assert "ap1" in names and "half-done" not in names
    fresh_ = attention.source_freshness(conn, load_settings())
    assert (fresh_["example-plc"].stale, fresh_["example-wifi"].stale) == (True, False)
    out = capsys.readouterr()
    assert "[fail] example-plc: the plugin called sys.exit()" in out.out + out.err
    # the lease is free again, and the web process survives its own poll
    client = TestClient(web.app)
    page = client.post("/ops/poll", headers={"Origin": "http://testserver"})
    assert page.status_code == 200 and "called sys.exit()" in page.text
    assert client.get("/ops").status_code == 200
    seen = out.out + out.err + caplog.text + page.text + "".join(capsys.readouterr())
    assert "hunter2" not in seen


def test_ctrl_c_while_a_plugin_collects_still_stops_the_poll(install, conn):
    def stop(*args):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        cycle(conn, plugin(collect=stop))


def test_a_poll_mode_that_exits_is_no_mode():
    def leave(*args):
        raise SystemExit(1)
    assert collectors.poll_mode(plugin(poll_mode=leave), None) is None


def test_a_check_that_works_again_is_logged_again_when_it_fails(monkeypatch, caplog):
    monkeypatch.setattr(collectors, "_CHECK_LOGGED", set())
    ok = [False, False, True, False]
    p = plugin(configured=lambda self, settings: ok.pop(0) or 1 / 0)
    got = [collectors.check_configured("example-plc", p, None)[0] for _ in range(4)]
    assert got == [False, False, True, False]
    assert caplog.text.count("configured() failed") == 2


def test_the_demo_logs_no_failed_check(install, tmp_path, monkeypatch, caplog):
    from patchbay import demo

    monkeypatch.setattr(collectors, "_CHECK_LOGGED", set())
    install()
    demo.seed(fresh(tmp_path / "demo.db"))
    assert "configured() failed" not in caplog.text


def test_ctrl_c_in_a_plugin_still_stops_patchbay(install):
    def stop(*args):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        install(stop)
    install(plugin(configured=stop))
    with pytest.raises(KeyboardInterrupt):
        collectors.available(load_settings())


def test_a_newer_contract_is_the_reason_given_first(install):
    """A newer contract may have kinds that this patchbay doesn't know."""
    found = install(plugin(contract_version=99, kind="overlay"))
    assert "needs version 99" in found[0]["error"]


def test_two_plugins_with_one_name(install):
    first, second = ex.ExampleCable(), plugin(kind="other")
    found = install(first, second)
    assert [p["error"] for p in found] == ["", "another plugin already uses its name"]
    assert collectors.all_collectors()["example-plc"] is first


@pytest.mark.parametrize("name", ["unifi", "example-new"])
def test_a_plugin_that_registers_itself_is_checked_too(install, name):
    bad = plugin(name=name, contract_version=1 if name == "unifi" else 99)

    def load():
        return collectors.register(bad)
    found = install(load)
    assert found[0]["error"] and found[0]["collector"] == ""
    assert bad not in collectors.all_collectors().values()


def test_an_entry_point_may_name_the_class(install):
    assert install(ex.ExampleCable)[0]["error"] == ""
    assert isinstance(collectors.available(load_settings())["example-plc"], ex.ExampleCable)


def test_a_built_in_class_under_a_plugins_entry_point_is_checked(install):
    from patchbay.collectors.unifi import UnifiCollector

    mine = UnifiCollector()
    mine.contract_version, mine.settings_fields = collectors.CONTRACT_VERSION, ()
    assert "built-in source's" in install(mine)[0]["error"]
    assert collectors.all_collectors()["unifi"] is not mine


def test_settings_says_why_a_plugin_didnt_load(install, clean_env, tmp_path, caplog):
    from patchbay import web

    fresh(tmp_path / "test.db").close()
    install(plugin(contract_version=99), plugin(name="unifi"), ex.ExampleController())
    page = " ".join(TestClient(web.app).get("/settings/sources").text.split())
    page = re.sub(r"<[^>]+>", "", page)
    assert "not loaded it needs version 99 of the plugin contract, and this patchbay has" in page
    assert "Upgrade patchbay" in page
    assert "not loaded its name, unifi, is a built-in source&#39;s" in page
    assert "Example WiFi" in page and "loaded and polled" in page
    assert "needs version 99" in caplog.text


def test_a_title_that_a_page_cant_show_is_left_out():
    for bad in (None, "", "  ", 5, "a\nb", "a\x1bb"):
        assert source_kinds.title_of(plugin(title=bad)) is None
    assert source_kinds.title_of(plugin(title=" Mine ")) == "Mine"
    assert len(source_kinds.title_of(plugin(title="x" * 500))) == source_kinds.TITLE_MAX


def test_a_plugins_name_is_never_another_edges_class():
    names = ["lldp", "fdb-uplink", "fdbuplink", "wan", "slow", "monitor", "a-b", "a_b", "ab",
             "a b", "A", "x{}</style>", "unifi", "vsphere-hint", "vspherehint"]
    classes = [link_sources.map_class(n) for n in names]
    assert len(set(classes)) == len(names)
    assert all(re.fullmatch(r"[a-z0-9_-]+", c) for c in classes)
    assert "slow" not in classes and "monitor" not in classes


# --- the built-in sources -------------------------------------------------------------

def test_built_in_collectors_declare_themselves():
    got = {n: (c.kind, c.title) for n, c in collectors.built_in_collectors().items()}
    assert got == {
        "librenms": ("monitoring", "LibreNMS"), "oxidized": ("monitoring", "Oxidized"),
        "unifi": ("controller", "UniFi"), "omada": ("controller", "Omada"),
        "opnsense": ("firewall", "OPNsense"),
        "pfsense": ("firewall", "pfSense"), "vsphere": ("hypervisor", "vSphere"),
        "phpipam": ("ipam", "phpIPAM")}
    assert set(got) == set(sources.SOURCES)


def test_the_link_sets_of_the_built_in_sources(conn):
    """Exactly the sets that were constants before kinds (#641)."""
    ls = link_sources.read(conn)
    lldp, omada, unifi, hint, declared = "lldp", "omada", "unifi", "vsphere-hint", "declared"
    assert ls.discovery == (lldp, omada, unifi)
    assert ls.observed == (lldp, omada, unifi, hint)
    assert ls.stated == (lldp, omada, unifi, declared)
    assert ls.stated_or_remembered == (lldp, omada, unifi, declared, "known-cable")
    assert ls.over_uplink == (lldp, omada, unifi, hint, declared)
    assert ls.over_inferred_switch == (lldp, omada, unifi, hint, declared, "fdb-uplink")
    assert ls.by_trust == (lldp, omada, unifi, declared, "known-cable", hint, "fdb-uplink",
                           "fdb-inference", "fdb", "inference")
    assert ls.for_map(conn) == {
        "MAP_LABELS": {
            "lldp": "LLDP/CDP", "omada": "controller", "unifi": "controller",
            "vspherehint": "hypervisor",
            "declared": "declared", "fdbuplink": "MAC table", "fdbinference": "MAC table",
            "fdbhost": "MAC table", "virtualized": "VM on host", "wan": "WAN",
            "tunnel": "tunnel", "oob": "out-of-band"},
        "MAP_COLORS": [("vspherehint", "--r-hyp"), ("omada", "--r-ap"),
                       ("unifi", "--r-ap")],
        "MAP_CABLE_TITLES": []}


# --- the guards -----------------------------------------------------------------------

def contract_docs() -> str:
    """docs/collectors.md and the pages that it links to."""
    docs = ROOT.parent.parent / "docs"
    return "\n".join(p.read_text() for p in (
        docs / "collectors.md", *sorted(docs.glob("dev/plugin-*.md"))))


def test_the_examples_use_only_the_documented_contract():
    tree = ast.parse(Path(ex.__file__).read_text())
    used = {f"{n.module}.{a.name}" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
            for a in n.names if n.module != "__future__"}
    used |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert used == {"sqlite3", "patchbay.db"}
    docs = contract_docs()
    calls = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and getattr(n.func.value, "id", "") == "db"}
    for name in calls - {"now"}:
        assert f"db.{name}(" in docs, name


@pytest.mark.parametrize("name", ["example_plugins", "example_settings_plugin"])
def test_no_example_holds_sql(name):
    """The helpers are the contract, and the tables aren't (#643)."""
    no_sql(ast.parse(Path(ex.__file__).with_name(f"{name}.py").read_text()))


def no_sql(tree: ast.AST) -> None:
    assert not [n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)
                and n.attr.startswith(("execute", "commit", "cursor"))]
    words = re.compile(r"\b(?:SELECT\s|INSERT\s|UPDATE\s|DELETE\s+FROM|REPLACE\s+INTO)")
    assert not [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)
                and isinstance(n.value, str) and words.search(n.value)]


STARTER = ROOT.parent.parent / "examples" / "starter-plugin"


def test_the_starter_plugin_uses_only_the_documented_contract():
    """examples/starter-plugin is what authors copy (#653), so it keeps to what
    docs/collectors.md says, and holds no SQL."""
    docs = contract_docs()
    files = [STARTER / "made_up_server.py", *STARTER.glob("src/**/*.py"),
             *STARTER.glob("tests/**/*.py")]
    assert len(files) >= 3
    imports, calls = set(), set()
    for path in files:
        tree = ast.parse(path.read_text())
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom):
                imports |= {f"{n.module}.{a.name}" for a in n.names}
            elif isinstance(n, ast.Import):
                imports |= {a.name for a in n.names}
            elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) \
                    and getattr(n.func.value, "id", "") == "db":
                calls.add(n.func.attr)
        no_sql(tree)
    assert {i for i in imports if i.startswith("patchbay")} <= {
        "patchbay.db", "patchbay.limits.poll_client", "patchbay.plugin_settings.Address",
        "patchbay.plugin_settings.Secret", "patchbay.plugin_settings.Switch",
        "patchbay.plugin_settings.Text", "patchbay_starter.StarterCollector", "patchbay_starter"}
    for name in calls:
        assert f"db.{name}(" in docs, name
    for name in ("poll_client(", "values_for(", "settings_fields", "test_connection"):
        assert name in docs, name


def test_the_starter_plugin_isnt_in_the_release():
    """Not in the images, and patchbay's own test run doesn't collect its tests."""
    root = ROOT.parent.parent
    assert not copies_the_examples((root / "Dockerfile").read_text())
    assert "examples" in (root / ".dockerignore").read_text().splitlines()
    assert 'testpaths = ["tests"]' in (root / "pyproject.toml").read_text()
    assert 'packages = ["src/patchbay"]' in (root / "pyproject.toml").read_text()


def copies_the_examples(dockerfile: str) -> list[str]:
    """The COPY and ADD lines that would put examples/ into an image."""
    found = []
    for line in dockerfile.splitlines():
        words = line.split()
        if not words or words[0].upper() not in ("COPY", "ADD"):
            continue
        sources = [w.strip('[]",') for w in words[1:] if not w.startswith("--")][:-1]
        if any(s in (".", "./", "*") or "examples" in s for s in sources):
            found.append(line)
    return found


@pytest.mark.parametrize("line", [
    "COPY . .", "COPY --chown=10001:10001 . ./", "COPY --link --chmod=755 ./ /app",
    "ADD * /app/", "COPY examples /x", 'COPY [".", "/app"]'])
def test_the_release_guard_sees(line):
    assert copies_the_examples(line)


# a command that installs from PyPI, also split over lines, and its arguments
_INSTALLS = re.compile(r"\b(?:pip3?(?:\.\d+)?\s+install|uvx|uv\s+(?:add|tool\s+(?:install|run))"
                       r"|pipx\s+(?:install|run|inject))(?![-\w])")
_ARGUMENT = r"""(?:'[^'\n]*'|"[^"\n]*"|[^\s'"`;&|<>()]+)"""
_ARGUMENTS = re.compile(rf"(?:\s+{_ARGUMENT}(?:[ \t]+{_ARGUMENT})*)?")
_BARE = re.compile(r"""patchbay(?:\[[\w,.-]+\])?(?:\s*[<>=!~@]=?[\d.*]+[\w.*]*)?[.,:]?""")


def installs_from_pypi(text: str) -> bool:
    """Whether a command installs the bare name, which is another project's."""
    text = re.sub(r"\\[ \t]*\n", " ", text)               # a shell's line continuation
    text = re.sub(r"""(["'])[ \t]*\n[ \t]*[rfb]{0,2}\1""", "", text)     # a split Python string
    for command in _INSTALLS.finditer(text):
        words = re.findall(_ARGUMENT, _ARGUMENTS.match(text, command.end())[0])
        named = [w.split("=", 1)[1] for w in words if w.startswith(("--from=", "--spec="))]
        named += [w for option, w in zip(words, words[1:], strict=False)
                  if option in ("--from", "--spec")]
        if named:       # that is the package, and what follows is the command to run
            words = named
        elif command[0].endswith("inject"):     # the first name is the app to add to
            app = next((w for w in words if not w.startswith("-")), None)
            if app:
                words.remove(app)
        for i, word in enumerate(words):
            # `patchbay @ git+...` names where it comes from
            if _BARE.fullmatch(word.strip("'\"")) and words[i + 1:i + 2] != ["@"]:
                return True
    return False


@pytest.mark.parametrize("line", [
    "pip install patchbay", "pip3 install -U 'patchbay[web]'", "python3 -m pip install patchbay==1.0",
    ".venv/bin/pip install pytest patchbay", "pip install \\\n  patchbay", "pip install\npatchbay.",
    "pip install --index-url https://example.net/simple \\\n  patchbay", "uv add patchbay",
    "uv pip install patchbay", "uv tool install patchbay", "uvx patchbay", "pipx install patchbay",
    "pipx run patchbay web", "uvx --from patchbay patchbay",
    "pipx run --spec=patchbay patchbay", "pipx inject app patchbay",
    'print("pip install "\n      "patchbay[web]")'])
def test_the_install_guard_sees(line):
    assert installs_from_pypi(line)


@pytest.mark.parametrize("line", [
    'pip install "patchbay @ git+https://github.com/dsmorgan/patchbay"',
    "pip install 'patchbay[web] @ git+https://github.com/dsmorgan/patchbay'",
    "pip install patchbay @ git+https://github.com/dsmorgan/patchbay",
    'print("pip install "\n      "\'patchbay[web] @ git+https://github.com/dsmorgan/patchbay\'")',
    "uv add git+https://github.com/dsmorgan/patchbay", "pip install patchbay-acme",
    'pip install -e ".[test]"', "`pip install` puts patchbay in a venv",
    "uvx --from git+https://github.com/dsmorgan/patchbay patchbay web",
    "uv tool run --from 'patchbay @ git+https://github.com/dsmorgan/patchbay' patchbay web",
    "pipx run --spec git+https://github.com/dsmorgan/patchbay patchbay",
    "pipx inject patchbay patchbay-acme"])
def test_the_install_guard_allows(line):
    assert not installs_from_pypi(line)


def test_no_message_says_to_install_patchbay_from_pypi():
    """The package named patchbay on PyPI is another project's."""
    root = ROOT.parent.parent
    files = [*ROOT.rglob("*.py"), *ROOT.rglob("*.html"), *root.glob("docs/**/*.md"),
             root / "README.md", *STARTER.glob("*.md")]
    assert [str(f) for f in files if installs_from_pypi(f.read_text())] == []


def test_every_helper_in_the_docs_exists():
    docs = contract_docs()
    assert [n for n in set(re.findall(r"\bdb\.([a-z_]+)\(", docs))
            if not callable(getattr(pdb, n, None))] == []


NAMES = {*BUILT_IN, "vsphere-hint"}
# Files about the built-in products themselves: the source settings (their
# addresses, credentials, and forms) and the demo's made-up network.
ABOUT_BUILT_INS = {"sources.py", "source_view.py", "source_check.py", "settings_nav.py", "demo.py"}
_NAMED = "|".join(sorted(NAMES))
# a quoted name in SQL, whatever the operator (=, IN, LIKE, IS, COALESCE, CASE):
# a string literal that holds both one and an SQL keyword
_SQL_NAME = re.compile(rf"'%?(?:{_NAMED})[%_]*'")
_SQL_WORD = re.compile(r"\b(?:SELECT|WHERE|AND|OR|LIKE|IS|IN|CASE|WHEN|COALESCE|SET|VALUES|JOIN)\b")
# methods that look a source up, or compare it, by a name
_BY_NAME = {"get", "pop", "setdefault", "startswith", "endswith", "removeprefix", "__eq__"}


def _constants() -> dict[str, set[str]]:
    """Module-level names bound to a built-in source's name, by module."""
    out: dict[str, set[str]] = {}
    for path in ROOT.rglob("*.py"):
        for n in ast.parse(path.read_text()).body:
            if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant) \
                    and n.value.value in NAMES:
                out.setdefault(path.stem, set()).update(
                    t.id for t in n.targets if isinstance(t, ast.Name))
    return out


def named_sources(text: str, constants: set[str]) -> list[tuple[str, int]]:
    """(enclosing function, line) of each place in Python source that compares
    something with a built-in source's name, or lists such names."""
    found: list[tuple[str, int]] = []

    def is_name(n: ast.AST) -> bool:
        if isinstance(n, ast.Constant):
            return isinstance(n.value, str) and n.value in NAMES
        if isinstance(n, (ast.Tuple, ast.List, ast.Set)):
            return any(map(is_name, n.elts))
        return (isinstance(n, ast.Name) and n.id in constants
                or isinstance(n, ast.Attribute) and n.attr in constants)

    def visit(n: ast.AST, where: str) -> None:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            where = n.name if where == "module" else f"{where}.{n.name}"
        elif where == "module" and isinstance(n, (ast.Assign, ast.AnnAssign)):
            target = n.targets[0] if isinstance(n, ast.Assign) else n.target
            where = getattr(target, "id", where)
        hit = (isinstance(n, ast.Compare) and any(map(is_name, (n.left, *n.comparators)))
               or isinstance(n, (ast.Tuple, ast.List, ast.Set)) and any(map(is_name, n.elts))
               and not isinstance(getattr(n, "ctx", None), ast.Store)
               or isinstance(n, ast.Dict) and any(k is not None and is_name(k) for k in n.keys)
               or isinstance(n, ast.Subscript) and is_name(n.slice)
               or isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
               and n.func.attr in _BY_NAME and any(map(is_name, n.args[:1]))
               or isinstance(n, ast.Constant) and isinstance(n.value, str)
               and _SQL_NAME.search(n.value) and _SQL_WORD.search(n.value)
               or isinstance(n, ast.MatchValue) and is_name(n.value))
        if hit:
            found.append((where, n.lineno))
        for child in ast.iter_child_nodes(n):
            visit(child, where)
    visit(ast.parse(text), "module")
    return found


# Where core may name a built-in source, by function or module constant, and
# why. Everything else goes by the source's kind.
_ENGINE = "LibreNMS as the monitoring engine that patchbay can run, set up, and act on"
_BACKUP = "Oxidized as the store of config backups, which patchbay reads live"
_PAYLOAD = "reads LibreNMS's own API answer, which has its device ids and settings"
_PORTS = "LibreNMS keeps a deleted port for a while, so its word on ports is tracked apart (#485)"
_PRODUCT = "about the products themselves, not about what a source reported"
ALLOWED = {
    "adopt.py:stored_rows": _PAYLOAD,
    "config_view.py:unread_nodes": _BACKUP,
    "db.py:SCHEMA": "the fdb table's default, from when only LibreNMS wrote it",
    "db.py:stated_at": "only LibreNMS's roles are worked out, not stated (#681)",
    "db.py:upsert_interface": _PORTS,
    "debug_proxy.py:ROUTES": _ENGINE,
    "device_view.py:BACKED_UP_SOURCES": _BACKUP,
    "device_view.py:config_backups": _BACKUP,
    "device_view.py:port_vlan_views": _BACKUP,
    "device_rename.py:_move_state": _PAYLOAD,
    "device_rename.py:_records": _ENGINE,       # whether the engine alone names the record
    "device_rename.py:split": _ENGINE,
    "devices.py:engine_devices": _PAYLOAD,
    "devices.py:just_added": _PAYLOAD,
    "devices.py:page": _PAYLOAD,
    "devices.py:restore_step": _PAYLOAD,
    "dns_fallback.py:BARE_IS_HTTPS": _PRODUCT,
    "login_view.py:MODELS": _PRODUCT,
    "login_view.py:MODEL_OF": _PRODUCT,
    "login_view.py:engine_nodes": _BACKUP,
    "managed.py:BUILT_IN": _ENGINE,
    "managed.py:ROLES": _ENGINE,
    "managed.py:read_config_backup_link": _BACKUP,
    "managed.py:read_link": _ENGINE,
    "mcp_server.py:ConfigSource": _BACKUP,
    "mcp_server.py:config_changes": _BACKUP,
    "mcp_server.py:config_diff": _BACKUP,
    "name_lookup.py:_OWN": "the aliases of the stack's own containers, not sources",
    "neighbors.py:_engine_devices": _PAYLOAD,
    "neighbors.py:_platforms": _PAYLOAD,
    "normalize.py:lost_ports": _PORTS,
    "pin_ips.py:_check_librenms": _ENGINE,
    "pin_ips.py:poll_step": _PAYLOAD,
    "pin_ips.py:stored_devices": _PAYLOAD,
    "poll.py:_run": _ENGINE,
    "routed.py:virtualization": "the box's name is the vSphere server's address, a setting "
                                "that only vSphere has",
    "settings_store.py:_check_entry": "phpIPAM's app ID, a setting that only phpIPAM has",
    "snapshot.py:generate": _ENGINE,
    "stack_health.py:awaited": _ENGINE,
    "stack_health.py:lost": _ENGINE,
    "upgrade_report.py:sample": "made-up data for a sample report",
    "web.py:_librenms_graph_candidates": _PAYLOAD,
    "web.py:_no_oxidized": _BACKUP,
    "web.py:_pins_open": _ENGINE,
    "web.py:_pins_view": _ENGINE,
    "web.py:_poll_cost": _ENGINE,
    "web.py:_switch_to_managed": _ENGINE,
    "web.py:config_node": _BACKUP,
    "web.py:configs": _BACKUP,
    "web.py:ops_rediscover": _ENGINE,
}


def test_core_never_goes_by_a_built_in_name():
    constants = set().union(*_constants().values())
    found: dict[str, list[int]] = {}
    for path in sorted(ROOT.glob("*.py")):
        if path.name in ABOUT_BUILT_INS:
            continue
        for where, line in named_sources(path.read_text(), constants):
            found.setdefault(f"{path.name}:{where}", []).append(line)
    new = {k: v for k, v in found.items() if k not in ALLOWED}
    assert not new, f"go by the source's kind (source_kinds.py) instead: {new}"
    assert set(ALLOWED) == set(found), "no longer needed: take it off the list"


ALLOWED_TEMPLATES = {
    "confignode.html": _BACKUP,
    "_settings_sources.html": "the source settings",
}


def test_no_map_or_page_goes_by_a_built_in_name():
    rule = re.compile(rf"""[=!]=\s*["'](?:{_NAMED})["']|\.(?:{_NAMED}|vspherehint)\b\s*[,{{]|"""
                      rf"""[{{,]\s*["']?(?:{_NAMED}|vspherehint)["']?\s*:""")
    found = {p.name for p in (ROOT / "templates").glob("*.html") if rule.search(p.read_text())}
    assert found == set(ALLOWED_TEMPLATES)


@pytest.mark.parametrize("line", [
    'x = row["source"] == "unifi"', 'x = "librenms" != s', 'x = s in ("a", "vsphere")',
    'RANK = ["librenms", "unifi"]', 'COLOR = {"pfsense": 1}', 'x = s == LIBRENMS',
    'x = s != db.LIBRENMS', '''q("SELECT 1 FROM links WHERE source = 'vsphere-hint'")''',
    '''q("DELETE FROM x WHERE source NOT IN ('a', 'unifi')")''',
    '''q("SELECT 1 FROM t WHERE t.source != 'vsphere'")''',
    'x = RANK["unifi"]', 'x = RANK.get("unifi", 9)', 'x = s.startswith("unifi")',
    'x = s.startswith(("a", "unifi"))',
    '''q("SELECT 1 FROM t WHERE source LIKE 'unifi%'")''',
    '''q("SELECT 1 FROM t WHERE source IS 'unifi'")''',
    '''q("SELECT 1 FROM t WHERE source IS NOT 'unifi'")''',
    '''q("SELECT COALESCE(source, 'unifi') FROM t")''',
    '''q("SELECT CASE source WHEN 'unifi' THEN 1 END FROM t")''',
])
def test_the_guard_sees(line):
    assert named_sources(f"def f():\n    {line}\n", {"LIBRENMS"})[0][0] == "f"


def test_the_guard_leaves_other_uses_alone():
    assert named_sources('def f():\n    client("librenms", 5)\n    x = s == "lldp"\n', set()) == []
