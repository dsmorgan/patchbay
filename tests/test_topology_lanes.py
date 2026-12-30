"""Where the tier lanes put things (#815): _topolanes.html's own functions, run
in Node on made-up networks, so these tests read the drawn geometry. They skip
where Node isn't installed."""
import itertools
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="needs Node to run the page's script")
SCRIPT = (Path(__file__).parents[1] / "src/patchbay/templates/_topolanes.html").read_text()
RANK = {"cloud": -1, "tunnel": -1, "firewall": 0, "router": 0, "switch": 1}
ROOM = 170          # what the chips need left of a column
RUN = SCRIPT + """
const { nodes, links, hide } = JSON.parse(require("fs").readFileSync(0, "utf8"));
laneColumns(nodes, links, new Set(["virtualized", "oob", "tunnel", "wan"]));
const by = Object.fromEntries(nodes.map(n => [n.name, n]));
links.forEach(l => { l.source = by[l.source]; l.target = by[l.target]; });
const vis = nodes.filter(n => !hide.includes(n.name));
const shown = links.filter(l => vis.includes(l.source) && vis.includes(l.target));
const out = laneLayout(vis, shown, Array(20).fill(%d),
                       n => ["cloud", "tunnel", "hypervisor"].includes(n.role) ? 60 : 48);
console.log(JSON.stringify({ ...out,
  nodes: vis.map(({ name, role, col, x, y, w, h }) => ({ name, role, col, x, y, w, h })),
  links: shown.map(l => ({ a: l.source.name, b: l.target.name, path: l.path, chip: l.chip,
                           pa: l.pa, pb: l.pb })) }));
""" % ROOM


class Lanes:
    def __init__(self, got):
        self.got, self.links = got, got["links"]
        self.at = {n["name"]: n for n in got["nodes"]}

    def box(self, name):
        n = self.at[name]
        half = n["w"] / 2 + (8 if n["role"] in ("cloud", "tunnel") else 0)
        return n["x"] - half, n["y"] - n["h"] / 2, n["x"] + half, n["y"] + n["h"] / 2


def draw(roles, links, hide=()):
    """roles: {name: role}; links: (a, b) or (a, b, kind)."""
    nodes = [{"name": n, "role": r, "rank": RANK.get(r, 2), "w": 150} for n, r in roles.items()]
    ls = [{"source": a, "target": b, "cls": k[0] if k else "lldp"} for a, b, *k in links]
    done = subprocess.run([NODE, "-e", RUN], capture_output=True, text=True, timeout=60,
                          input=json.dumps({"nodes": nodes, "links": ls, "hide": list(hide)}))
    assert done.returncode == 0, done.stderr
    return Lanes(json.loads(done.stdout))


def points(path):
    """Points along a path of M, H, V, C, and Q."""
    out, x, y = [], 0, 0
    for op, args in re.findall(r"([MHVCQ])([^MHVCQ]*)", path):
        v = [float(n) for n in re.findall(r"-?[\d.]+(?:e-?\d+)?", args)]
        ctrl = {"M": [v], "H": [[v[0], y]], "V": [[x, v[0]]]}.get(op) or [v[i:i + 2] for i in range(0, len(v), 2)]
        ps = [[x, y], *ctrl] if op != "M" else ctrl
        for i in range(41 if op != "M" else 1):
            t, q = i / 40, ps
            while len(q) > 1:
                q = [[a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t] for a, b in zip(q, q[1:])]
            out.append(q[0])
        x, y = ctrl[-1]
    return out


def home():
    """A small site: two switches, a firewall VM, devices on both switches, and
    hosts behind an unmanaged switch."""
    roles = {"isp": "cloud", "site-b": "tunnel", "fw1": "firewall", "rt1": "router",
             "sw1": "switch", "sw2": "switch", "hv1": "hypervisor", "hv2": "hypervisor",
             "bmc2": "host", "nas1": "host", "ap1": "ap", "ap2": "ap", "tv": "host",
             "closet": "unmanaged-switch", "den": "unmanaged-switch",
             "pc1": "host", "pc2": "host", "pc3": "host", "game": "host"}
    links = [("sw1", "isp", "wan"), ("fw1", "site-b", "tunnel"), ("fw1", "hv1", "virtualized"),
             ("rt1", "hv1", "virtualized"), ("sw1", "sw2"), ("hv1", "sw1"), ("hv1", "sw1"),
             ("hv1", "sw2"), ("hv2", "sw1"), ("hv2", "sw2"), ("sw2", "bmc2"), ("bmc2", "hv2", "oob"),
             ("sw1", "nas1"), ("sw2", "nas1"), ("sw2", "nas1"), ("ap1", "sw1"), ("ap2", "sw1"),
             ("sw2", "tv"), ("sw1", "closet"), ("sw2", "den"), ("closet", "pc1"),
             ("closet", "pc2"), ("closet", "pc3"), ("den", "game")]
    return roles, links


def many():
    """Eight switches on one core, two of them by two cables, 40 devices."""
    roles = {"isp1": "cloud", "isp2": "cloud", "fw1": "firewall", "core": "switch"}
    links = [("fw1", "isp1", "wan"), ("fw1", "isp2", "wan"), ("fw1", "core"), ("fw1", "core")]
    for i in range(1, 8):
        roles[f"sw{i}"] = "switch"
        links += [("core", f"sw{i}")] * (2 if i < 3 else 1)
        for j in range(5):
            roles[f"h{i}-{j}"] = "host"
            links.append((f"sw{i}", f"h{i}-{j}"))
    links += [("sw1", "sw2"), ("sw3", "h7-0"), ("core", "h1-0")]
    return roles, links


def no_switch():
    roles = {"isp": "cloud", "fw1": "firewall", "hv1": "hypervisor", "ap1": "ap", "pc": "host"}
    return roles, [("fw1", "isp", "wan"), ("fw1", "ap1"), ("fw1", "hv1")]


def pairs():
    """Cables inside a column, whose devices the switches put in the opposite
    order: two firewalls, and hosts behind two unmanaged switches."""
    roles = {"fw-a": "firewall", "fw-b": "firewall", "fw-c": "firewall",
             "sw1": "switch", "sw2": "switch", "sw3": "switch"}
    links = [("sw1", "sw2"), ("sw2", "sw3"), ("fw-a", "sw3"), ("fw-b", "sw2"), ("fw-c", "sw1"),
             ("fw-a", "fw-b"), ("fw-a", "fw-b"), ("fw-a", "fw-c")]
    for i in (1, 2, 3):
        roles |= {f"u{i}": "unmanaged-switch", f"z{4 - i}": "host"}
        links += [(f"sw{i}", f"u{i}"), (f"u{i}", f"z{4 - i}")]
    return roles, links + [("z1", "z2"), ("z1", "z3")]


@pytest.mark.parametrize("site", [home, many, no_switch, pairs])
def test_nothing_covers_anything(site):
    got = draw(*site())
    boxes = {n: got.box(n) for n in got.at}
    for (a, p), (b, q) in itertools.combinations(boxes.items(), 2):
        assert p[2] <= q[0] or q[2] <= p[0] or p[3] <= q[1] or q[3] <= p[1], (a, b)
    # no cable runs over a device, its own two included
    for link in got.links:
        for x, y in points(link["path"]):
            for n, (x0, y0, x1, y1) in boxes.items():
                edge = 2 if n in (link["a"], link["b"]) else 0
                assert not (x0 + edge < x < x1 - edge and y0 + edge < y < y1 - edge), (link, n)
    # each cable has a row of chips to itself, clear of every device
    rows = []
    for link in got.links:
        c = link["chip"]
        x1 = c["x"] + (ROOM / 2 if c.get("mid") else 0)
        row = (x1 - ROOM + 10, c["y"] - 8, x1, c["y"] + 8)
        for n, q in boxes.items():
            assert row[2] <= q[0] or q[2] <= row[0] or row[3] <= q[1] or q[3] <= row[1], (link, n)
        for other in rows:
            assert (row[2] <= other[0] or other[2] <= row[0]
                    or row[3] <= other[1] or other[3] <= row[1]), link
        rows.append(row)
    assert all(0 <= x0 and 40 <= y0 and x1 <= got.got["width"] and y1 <= got.got["height"]
               for x0, y0, x1, y1 in boxes.values())


@pytest.mark.parametrize("site", [home, many, no_switch, pairs])
def test_a_cable_ends_on_its_two_devices(site):
    got = draw(*site())
    for link in got.links:
        ps = points(link["path"])
        for name, (x, y) in itertools.product((link["a"], link["b"]), (ps[0], ps[-1])):
            x0, y0, x1, y1 = got.box(name)
            if x0 - 1 <= x <= x1 + 1 and y0 - 1 <= y <= y1 + 1:
                break
        else:
            raise AssertionError(link)
        starts = [n for n in (link["a"], link["b"])
                  if got.box(n)[0] - 1 <= ps[0][0] <= got.box(n)[2] + 1
                  and got.box(n)[1] - 1 <= ps[0][1] <= got.box(n)[3] + 1]
        ends = [n for n in (link["a"], link["b"])
                if got.box(n)[0] - 1 <= ps[-1][0] <= got.box(n)[2] + 1
                and got.box(n)[1] - 1 <= ps[-1][1] <= got.box(n)[3] + 1]
        assert {*starts, *ends} == {link["a"], link["b"]}, link


def test_columns_come_from_the_cables():
    got = draw(*home())
    col = {n: v["col"] for n, v in got.at.items()}
    assert col["isp"] == col["site-b"] == 0 and col["fw1"] == col["rt1"] == 1
    assert col["sw1"] == col["sw2"] == 2
    assert {col[n] for n in ("hv1", "hv2", "bmc2", "nas1", "ap1", "tv", "closet")} == {3}
    assert {col[n] for n in ("pc1", "pc2", "pc3", "game")} == {4}
    assert [b["name"] for b in got.got["bands"]] == [
        "Internet", "Edge", "Switches", "Devices", "Behind an unmanaged switch"]


def test_devices_sit_by_their_switches():
    y = {n: v["y"] for n, v in draw(*home()).at.items()}
    assert y["sw1"] < y["sw2"]                       # the internet lands on sw1
    only1, both, only2 = ("ap1", "ap2", "closet"), ("hv1", "hv2", "nas1"), ("tv", "den")
    assert max(y[n] for n in only1) < min(y[n] for n in both)
    assert max(y[n] for n in both) < min(y[n] for n in only2)
    assert y["hv2"] < y["bmc2"] < min(y[n] for n in only2 + ("nas1",))   # under its host


def test_a_filter_keeps_the_columns_and_an_empty_one_takes_no_room():
    roles, links = home()
    full = draw(roles, links)
    # the closet's hosts stay behind a switch that is hidden
    part = draw(roles, links, hide=["closet", "sw1", "sw2"])
    assert all(part.at[n]["col"] == full.at[n]["col"] for n in part.at)
    assert [b["name"] for b in part.got["bands"]] == [
        "Internet", "Edge", "Devices", "Behind an unmanaged switch"]
    assert part.got["width"] < full.got["width"]


def test_a_device_behind_something_else_says_so():
    got = draw({"sw1": "switch", "ap1": "ap", "ap2": "ap"}, [("sw1", "ap1"), ("ap1", "ap2")])
    assert got.got["bands"][-1]["name"] == "Behind another device"


def test_port_names_follow_their_own_end():
    got = draw({"sw1": "switch", "ap1": "ap"}, [("ap1", "sw1"), ("sw1", "ap1")])
    for link in got.links:
        x = {link["a"]: link["pa"][0], link["b"]: link["pb"][0]}
        assert x["sw1"] < x["ap1"], link
