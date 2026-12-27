"""The maps fit the window (#231). The layout itself is browser-verified;
these pin what it stands on: the pages that fit their one map, the frame both
maps share, and the script that keeps a view switch from resizing the map."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import patchbay

HOLD = Path(patchbay.__file__).parent / "templates" / "_hold_heights.html"


@pytest.fixture()
def client(clean_env):
    import patchbay.web as web
    return TestClient(web.app)


def test_only_the_map_pages_fit_the_window(client):
    for page in ("/topology", "/routed"):
        t = client.get(page).text
        assert '<main class="onemap">' in t, page
        # the frame grows into what the rest leaves, and has a minimum
        assert re.search(r"main\.onemap \{ display: flex; flex-direction: column", t)
        assert re.search(r"main\.onemap > \.mapwrap \{ flex: 1 [^}]*height: auto; "
                         r"min-height: \d+px", t)
    for page in ("/", "/vlans", "/ops"):
        assert "<main>" in client.get(page).text, page


def test_both_maps_sit_in_the_shared_frame(client, tmp_path):
    topo, routed = client.get("/topology").text, client.get("/routed").text
    assert re.search(r'<div class="mapwrap">\s*<svg id="topo">', topo)
    assert '<div id="routedwrap" class="mapwrap"><svg id="routed">' in routed
    # the snapshot draws both on one long page, so there the frame keeps a
    # height of its own
    from patchbay.config import load_settings
    from patchbay.snapshot import write_snapshot
    snap = write_snapshot(load_settings(), str(tmp_path / "s.html")).read_text()
    assert "<main>" in snap
    assert snap.count('class="mapwrap"') == 2
    assert re.search(r"\.mapwrap \{[^}]*height: \d+vh; min-height: \d+px", snap)


def test_the_legend_is_above_each_map_and_the_tips_are_under_it(client, tmp_path):
    """#792: both maps put them in the same place, on the pages and in a
    snapshot."""
    from patchbay.config import load_settings
    from patchbay.snapshot import write_snapshot
    snap = write_snapshot(load_settings(), str(tmp_path / "s.html")).read_text()
    for body, maps in ((client.get("/topology").text, (("toolbar", "legend", "topo"),)),
                       (client.get("/routed").text, (("rtool", "rlegend", "routed"),)),
                       (snap, (("toolbar", "legend", "topo"), ("rtool", "rlegend", "routed")))):
        at = []
        for toolbar, legend, svg in maps:
            at += [body.index(f'id="{toolbar}"'), body.index(f'id="{legend}"'),
                   body.index(f'<svg id="{svg}"')]
            at.append(body.index('<p class="maphint">', at[-1]))
        assert at == sorted(at)
        assert body.count('<p class="maphint">') == len(maps)
        assert body.count("  .legend {") == 1       # one rule for both
    # and Topology keeps room for the note that a picked VLAN adds
    assert "applyLegend(true);\n  });\n  applyLegend();" in snap


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node to run the script")
def test_every_view_gets_the_tallest_views_height():
    """Each element keeps its own tallest view's height, measured without the
    height an earlier call gave it, the current view is left showing, and the
    page is where it was scrolled to: without the held heights it can be too
    short to scroll, and the browser then jumps to the top."""
    script = HOLD.read_text() + """
    const heights = { a: [34, 97], b: [74, 60], c: [34, 118.5] };
    let shown = null;
    globalThis.window = { scrollX: 0, scrollY: 20, scrollTo(x, y) { this.scrollY = y; } };
    const el = i => ({ style: { minHeight: "900px" }, getBoundingClientRect() {
      window.scrollY = 0;
      return { height: Math.max(heights[shown][i], parseFloat(this.style.minHeight) || 0) }; } });
    const els = [el(0), el(1)];
    holdHeights(els, ["a", "b", "c"], "a", v => shown = v);
    console.log(JSON.stringify([shown, window.scrollY, ...els.map(e => e.style.minHeight)]));
    """
    out = subprocess.run(["node", "-"], input=script, capture_output=True, text=True,
                         timeout=60, check=True).stdout
    assert json.loads(out) == ["a", 20, "74px", "118.5px"]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node to run the script")
def test_topology_keeps_an_internet_provider_that_is_down():
    """**hide offline & unlinked** is on by default, and hid the one thing that
    said why the internet was gone."""
    page = (HOLD.parent / "_topomap.html").read_text()
    script = "\n".join([
        re.search(r"const CORE_ROLES = .*;", page)[0], re.search(r"const OFF_STATUS = .*;", page)[0],
        re.search(r"function baseVisible\(n\) \{.*?\n\}", page, re.S)[0], """
    const state = { hideoff: true }, degree = { isp: 1, ap1: 1 };
    const shows = (name, role) => baseVisible({ name, role, status: "down" });
    console.log(JSON.stringify([shows("isp", "cloud"), shows("ap1", "ap"), shows("isp2", "cloud")]));
    """])
    out = subprocess.run(["node", "-"], input=script, capture_output=True, text=True,
                         timeout=60, check=True).stdout
    assert json.loads(out) == [True, False, False]      # the last has no link
