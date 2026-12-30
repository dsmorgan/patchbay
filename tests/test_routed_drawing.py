"""What the routed view draws (#227): the internet uplink's lane, its
router's box, and the line to the cloud connect. The renderer is the page's
own script, run in Node with a stub DOM (routed_dom.js), so these tests read
the drawn geometry; they skip where Node isn't installed."""
import itertools
import json
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from patchbay import db as pdb

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="needs Node to run the page's script")


def _net(c, vid, name, cidr=None):
    c.execute("INSERT INTO vlans (vid, name, source) VALUES (?, ?, 'test')", (vid, name))
    if cidr:
        pdb.upsert_subnet(c, cidr=cidr, source="test", vlan=vid, description=name)


def _router(c, name, vids, wan_vid=None, gw="100.64.0.1", parent=None):
    """A firewall that routes `vids` and leaves through igb0, an untagged
    member of `wan_vid` (None: a port no lane knows)."""
    fw = pdb.upsert_device(c, name=name, source="test", role="firewall", status="up", parent=parent)
    for v in vids:
        pdb.upsert_interface(c, device_id=fw, name=f"igb{v}", ip=f"198.18.{v}.1/24")
    pdb.upsert_interface(c, device_id=fw, name="igb0", ip=gw.rsplit(".", 1)[0] + ".9/24")
    c.execute("INSERT INTO routes (device, destination, gateway, interface, proto, flags, "
              "source, last_seen) VALUES (?, '0.0.0.0/0', ?, 'igb0', 'ipv4', 'UGS', "
              "'test', ?)", (name, gw, pdb.now()))
    if wan_vid:
        c.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                  "VALUES (?, 'igb0', ?, 0, 'test')", (name, wan_vid))


def _site(c, guest=True, wan=True):
    """The reported case: a firewall VM routes five networks; below them an
    unrouted storage network, then the uplink."""
    for v in (10, 20, 30, 40, 50):
        _net(c, v, f"lan{v}", f"198.18.{v}.0/24")
    _net(c, 103, "storage", "198.18.103.0/24")
    if wan:
        _net(c, 199, "uplink")
    hv = pdb.upsert_device(c, name="hv1", source="test", role="hypervisor", status="up")
    pdb.upsert_interface(c, device_id=hv, name="vmk1", ip="198.18.103.11")
    _router(c, "fw1", (10, 20, 30, 40, 50), 199 if wan else None,
            parent="hv1" if guest else None)


@pytest.fixture()
def draw(clean_env, tmp_path):
    """draw(seed, axis, snapshot=False): the seeded site as a Drawing."""
    def run(seed, axis="lanes", snapshot=False):
        c = sqlite3.connect(str(tmp_path / "test.db"))
        c.row_factory = sqlite3.Row
        pdb.init(c)
        seed(c)
        c.commit(); c.close()
        if snapshot:
            from patchbay.config import load_settings
            from patchbay.snapshot import write_snapshot
            page = write_snapshot(load_settings(), str(tmp_path / "s.html")).read_text()
        else:
            import patchbay.web as web
            page = TestClient(web.app).get("/routed").text
        [script] = [s for s in re.findall(r"<script>(.*?)</script>", page, re.S)
                    if "const rg = " in s]
        done = subprocess.run(
            [NODE, str(Path(__file__).with_name("routed_dom.js")),
             "?axis=v" if axis == "v" else "?view=routes"],
            input=script, capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        return Drawing(json.loads(done.stdout), axis)
    return run


class Drawing:
    """The drawn elements in lane space: u along the lanes toward the
    internet, v across them, whichever way the page lays them out."""

    def __init__(self, els, axis):
        self.els, self.vertical = els, axis == "v"

    def _uv(self, x, y):
        return (-float(y), float(x)) if self.vertical else (float(x), float(y))

    def lane(self, name):
        """(v, the u the lane ends at)."""
        [a] = [e["attrs"] for e in self.els if e["tag"] == "line" and "rail" in e["cls"]
               and e["title"].startswith(name + " ")]
        u, v = self._uv(a["x2"], a["y2"])
        return v, u

    def _boxes(self, parent):
        out = []
        for e in self.els:
            if e["tag"] == "rect" and e["parent"] == parent and "lpill" not in e["cls"]:
                x, y, w, h = (float(e["attrs"][k]) for k in ("x", "y", "width", "height"))
                (u0, v0), (u1, v1) = self._uv(x, y), self._uv(x + w, y + h)
                out.append((min(u0, u1), max(u0, u1), v0, v1))
        return out

    @property
    def routers(self):
        return self._boxes("router")

    @property
    def virt(self):
        return self._boxes("spanbox")

    @property
    def dots(self):
        """The routers' dots: {(u, v): tooltip}."""
        return {self._uv(e["attrs"]["cx"], e["attrs"]["cy"]): e["title"]
                for e in self.els if e["tag"] == "circle" and e["parent"] == "router"}

    @property
    def drops(self):
        """Each default route's line to its cloud, as its points."""
        def points(a):
            return (a["points"] if "points" in a
                    else "{x1},{y1} {x2},{y2}".format(**a)).split()
        return [[self._uv(*p.split(",")) for p in points(e["attrs"])]
                for e in self.els if "defroute" in e["cls"]]


    def load(self):
        """The load view's legs and numbers, as (u0, u1, v0, v1). A number is
        taken as six characters wide, the most that a percentage needs."""
        legs, numbers = [], []
        for e in self.els:
            a = e["attrs"]
            if "legseg" in e["cls"]:
                (u0, v), (u1, _) = self._uv(a["x1"], a["y1"]), self._uv(a["x2"], a["y2"])
                legs.append((u0 - 3.5, u1, v - 3.5, v + 3.5))   # its round cap
            elif "legload" in e["cls"]:
                x, y, w = float(a["x"]), float(a["y"]), 36
                x -= w / 2 if a.get("text-anchor") == "middle" else 0
                (u0, v0), (u1, v1) = self._uv(x, y - 9), self._uv(x + w, y + 1)
                numbers.append((min(u0, u1), max(u0, u1), min(v0, v1), max(v0, v1)))
        return legs, numbers

    @property
    def families(self):
        """{"VLAN 10": the class of its v4 chip and of its v6 one}."""
        out = {}
        for e in self.els:
            if e["tag"] == "rect" and "famchip" in e["cls"]:
                vlan = re.search(r"VLAN \d+", e["group"]).group()
                out.setdefault(vlan, []).append(e["cls"][1] if e["cls"][1:] else None)
        return out

    @property
    def clouds(self):
        """{router: (its cloud's v, the u its near edge is at)}."""
        out = {}
        for e in self.els:
            if "cloud" in e["cls"]:
                u, v = self._uv(e["attrs"]["cx"], e["attrs"]["cy"])
                out[e["group"].split(":")[0]] = (
                    v, u - float(e["attrs"]["ry" if self.vertical else "rx"]))
        return out


def _joined(d, router, box, drop, lane):
    """The lane ends at the box with a dot there, and the drop runs from the
    box's far edge on the same lane to that router's cloud."""
    v, end = d.lane(lane)
    near, far, v0, v1 = box
    assert v0 < v < v1
    assert "internet uplink on igb0" in d.dots[(near, v)]
    assert end >= near                  # a shared lane runs on to the next router
    assert drop[0] == (far, v)
    cloud_v, cloud_near = d.clouds[router]
    assert drop[-1] == (cloud_near - 4, cloud_v)


@pytest.mark.parametrize("axis", ["lanes", "v"])
@pytest.mark.parametrize("guest", [True, False])
def test_uplink_lane_router_and_cloud_connect(draw, axis, guest):
    d = draw(lambda c: _site(c, guest), axis)
    [box], [drop] = d.routers, d.drops
    _joined(d, "fw1", box, drop, "uplink")
    assert d.lane("uplink")[1] == box[0]
    # the storage lane the box now passes stops short of it, with no dot
    v, end = d.lane("storage")
    assert box[2] < v < box[3] and end < box[0]
    assert len(d.dots) == 6 and v not in {p[1] for p in d.dots}
    if guest:                           # the virtualization box still encloses it
        [virt] = d.virt
        assert virt[0] < box[0] and box[1] < virt[1]
        assert virt[2] < box[2] and box[3] < virt[3]


def test_uplink_connects_in_the_snapshot(draw):
    d = draw(_site, snapshot=True)
    _joined(d, "fw1", d.routers[0], d.drops[0], "uplink")


@pytest.mark.parametrize("axis", ["lanes", "v"])
@pytest.mark.parametrize("wan2", [199, 200])
def test_two_routers_each_connect_to_their_uplink(draw, axis, wan2):
    # on one uplink network, then on two
    def seed(c):
        _site(c, guest=False)
        for v in (60, 70):
            _net(c, v, f"lan{v}", f"198.18.{v}.0/24")
        if wan2 == 200:
            _net(c, 200, "second")
        _router(c, "fw2", (60, 70), wan2, gw="100.64.0.1" if wan2 == 199 else "100.65.0.1")
    d = draw(seed, axis)
    (a, b), (da, db_) = d.routers, d.drops
    _joined(d, "fw1", a, da, "uplink")
    _joined(d, "fw2", b, db_, "uplink" if wan2 == 199 else "second")
    assert da[-1] != db_[-1]            # a cloud each
    assert a[1] < b[0]                  # overlapping spans, so a column each


def _shared(a, b):
    """Whether two lines of straight runs along u or v overlap anywhere but
    at a point."""
    for p, q in zip(a, a[1:]):
        for r, s in zip(b, b[1:]):
            for i in (0, 1):            # both runs at one u, or both at one v
                if p[i] == q[i] == r[i] == s[i]:
                    j = 1 - i
                    if (min(max(p[j], q[j]), max(r[j], s[j]))
                            > max(min(p[j], q[j]), min(r[j], s[j]))):
                        return True
    return False


@pytest.mark.parametrize("axis", ["lanes", "v"])
@pytest.mark.parametrize("wans", [(201, 202, 203, 204), (204, 202, 203, 201)])
def test_lines_from_neighboring_uplinks_never_run_together(draw, axis, wans):
    def seed(c):
        for i, wan in enumerate(wans, 1):
            _net(c, i * 10, f"lan{i}", f"198.18.{i * 10}.0/24")
            _net(c, wan, f"up{wan}")
            _router(c, f"fw{i}", (i * 10,), wan, gw=f"100.{64 + i}.0.1")
    d = draw(seed, axis)
    for i, wan in enumerate(wans):
        _joined(d, f"fw{i + 1}", d.routers[i], d.drops[i], f"up{wan}")
    assert not any(_shared(a, b) for a, b in itertools.combinations(d.drops, 2))


@pytest.mark.parametrize("axis", ["lanes", "v"])
def test_routers_on_adjacent_lanes_never_overlap(draw, axis):
    # fw1's uplink is the lane beside fw2's first network
    def seed(c):
        for v in (10, 30, 40, 50):
            _net(c, v, f"lan{v}", f"198.18.{v}.0/24")
        _net(c, 35, "uplink"); _net(c, 60, "second")
        _router(c, "fw1", (10, 30), 35)
        _router(c, "fw2", (40, 50), 60, gw="100.65.0.1")
    a, b = draw(seed, axis).routers
    assert a[1] < b[0] or b[1] < a[0] or a[3] < b[2] or b[3] < a[2]


@pytest.mark.parametrize("axis", ["lanes", "v"])
def test_default_without_a_lane_leaves_the_routers_middle(draw, axis):
    d = draw(lambda c: _site(c, wan=False), axis)
    [(near, far, v0, v1)], [drop] = d.routers, d.drops
    assert {p[1] for p in drop} == {(v0 + v1) / 2} and drop[0][0] == far
    assert len(d.dots) == 5 and not any("uplink" in t for t in d.dots.values())
    assert v1 < d.lane("storage")[0]    # nothing stretches the box


@pytest.mark.parametrize("axis", ["lanes", "v"])
@pytest.mark.parametrize("guest", [True, False])
@pytest.mark.parametrize("bare", [1, 2])
def test_a_router_without_a_known_network_covers_no_other_box(draw, axis, guest, bare):
    def seed(c):
        _site(c, guest=guest)
        for i in range(bare):
            pdb.upsert_device(c, name=f"rtr{i}", source="test", role="router", status="up",
                              parent="hv1" if guest else None)
    d = draw(seed, axis)
    boxes = d.routers
    assert len(boxes) == 1 + bare
    for a, b in itertools.combinations(boxes, 2):
        assert a[1] <= b[0] or b[1] <= a[0] or a[3] < b[2] or b[3] < a[2]
    # past every lane, so no line runs through one
    last = max(d.lane(f"lan{v}")[0] for v in (10, 20, 30, 40, 50))
    assert sum(box[2] > last for box in boxes) == bare


def test_only_a_host_with_a_page_opens_one(draw):
    """nas1 is known only by its addresses, so a double-click must not lead
    to "Page not found"; srv1 is a device."""
    def seed(c):
        _site(c)
        srv = pdb.upsert_device(c, name="srv1", source="test", role="host", status="up")
        for n, v in enumerate((10, 20), 1):
            pdb.upsert_interface(c, device_id=srv, name=f"eth{n}", ip=f"198.18.{v}.30/24")
            # a documentation MAC: a locally administered one never joins two networks
            pdb.upsert_endpoint(c, mac=f"00:00:5e:00:53:{n:02}", source="test",
                                ip=f"198.18.{v}.41", hostname="nas1")
    opens = {e["title"].split("\n")[0]: e["opens"] for e in draw(seed).els
             if e["tag"] == "g" and e["title"]}
    assert opens["srv1"] == "/device/srv1"
    assert opens["nas1"] is None


@pytest.mark.parametrize("monitored", [False, True])
def test_the_virtualization_box_opens_a_page_only_if_it_has_one(draw, clean_env, monitored):
    """The box has the vSphere server's name, which is a device only when a
    source reports the server itself."""
    clean_env.setenv("VSPHERE_HOST", "vcsa.example.net")

    def seed(c):
        _site(c)
        pdb.upsert_device(c, name="hv1", source="vsphere", role="hypervisor", status="up")
        if monitored:
            pdb.upsert_device(c, name="vcsa", source="test", role="host", status="up")
    [box] = [e for e in draw(seed).els if e["tag"] == "g" and e["title"].startswith("vcsa")]
    assert box["opens"] == ("/device/vcsa" if monitored else None)


@pytest.mark.parametrize("axis", ["lanes", "v"])
@pytest.mark.parametrize("guest", [True, False])
def test_load_legs_and_numbers_stay_clear_of_the_other_routers(draw, axis, guest):
    def seed(c):                        # both route lan10, so a column each (#810)
        _site(c, guest)
        _net(c, 60, "lan60", "198.18.60.0/24")
        _router(c, "a-router-with-a-long-name", (10, 60), parent="hv1" if guest else None)
    d = draw(seed, axis)
    boxes = d.routers
    assert len(boxes) == 2 and max(b[0] for b in boxes) > min(b[1] for b in boxes)
    legs, numbers = d.load()
    assert len(legs) == 7 and len(numbers) >= 7
    for u0, u1, v0, v1 in legs + numbers:
        for near, far, top, bottom in boxes:
            assert u1 <= near or u0 >= far or v1 <= top or v0 >= bottom


@pytest.mark.parametrize("axis", ["lanes", "v"])
def test_each_network_says_which_address_families_it_has(draw, axis):
    def seed(c):                        # (#812)
        _site(c)
        pdb.upsert_subnet(c, cidr="2001:db8:10::/64", source="test", vlan=10)
        _net(c, 60, "six", "2001:db8:60::/64")
        _net(c, 70, "none")
        _router(c, "fw2", ())
        pdb.upsert_interface(c, device_id=pdb.upsert_device(c, name="fw2", source="test"),
                             name="igb60", ip="2001:db8:60::1/64")
        for v in (60, 70):              # a switch carries both, so both are drawn
            c.execute("INSERT INTO port_vlans (device, interface, vid, tagged, source) "
                      "VALUES ('fw2', 'igb1', ?, 1, 'test')", (v,))
    d = draw(seed, axis)
    assert d.families["VLAN 10"] == ["has4", "has6"]
    assert d.families["VLAN 20"] == ["has4", None]
    assert d.families["VLAN 60"] == [None, "has6"]
    assert "VLAN 70" not in d.families  # no subnet known: nothing to say
    # only the network with both has a second line, and the two touch: the
    # IPv6 one is 3 wide, over one half of a lane that is 6 wide
    [six] = [e["attrs"] for e in d.els if "rail6" in e["cls"]]
    v, _ = d.lane("lan10")
    assert d._uv(six["x1"], six["y1"])[1] == v + 1.5
