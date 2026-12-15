"""Hide down / Hide not seen on the device page and All ports (#500): two
query parameters, each its own toggle, combined with ?all=1 and ?state=all."""

import os
import re
import sqlite3
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from patchbay import db as pdb

SW = {"up": "1/0/1", "down": "1/0/2", "stale_up": "1/0/3", "stale_down": "1/0/4"}


@pytest.fixture()
def client(clean_env, tmp_path):
    import patchbay.web as web
    c = sqlite3.connect(str(tmp_path / "test.db"))
    c.row_factory = sqlite3.Row
    pdb.init(c)
    sid = pdb.upsert_device(c, name="sw1", source="librenms", role="switch",
                            status="up", mgmt_ip="192.0.2.2")
    for name, status in ((SW["up"], "up"), (SW["down"], "down"),
                         (SW["stale_up"], "up"), (SW["stale_down"], "down")):
        pdb.upsert_interface(c, device_id=sid, name=name, oper_status=status,
                             speed_bps=1_000_000_000)
    pdb.upsert_interface(c, device_id=sid, name="Vlan10", oper_status="down")
    c.execute("UPDATE interfaces SET last_seen = last_seen - 4 * 3600 "
              "WHERE name IN (?, ?)", (SW["stale_up"], SW["stale_down"]))
    c.commit(); c.close()
    return TestClient(web.app)


def _rows(html: str) -> set[str]:
    return set(re.findall(r'<tr id="port-([^"]+)"', html))


def _all_ports_rows(html: str) -> set[str]:
    return {m for m in re.findall(r'<td class="mono"><a href="/device/sw1" title[^>]*>([^<]+)</a>', html)}


def _chips(html: str) -> dict[str, tuple[bool, str]]:
    return {label: ("on" in cls.split(), href.replace("&amp;", "&"))
            for cls, href, label in re.findall(
                r'<a class="fchip ?([^"]*)" href="([^"]*)">((?:Hide )[^<]+)</a>', html)}


COMBOS = [
    ("", {"up", "down", "stale_up", "stale_down"}),
    ("hide_down=1", {"up", "stale_up"}),
    ("hide_unseen=1", {"up", "down"}),
    ("hide_down=1&hide_unseen=1", {"up"}),
]


@pytest.mark.parametrize("q,keep", COMBOS)
def test_device_page_combinations(client, q, keep):
    html = client.get("/device/sw1?" + q).text
    assert _rows(html) == {SW[k] for k in keep}      # Vlan10 stays hidden (down logical)
    if q:
        assert f"Ports — {len(keep)} of {4}" in html
    else:
        assert "Ports — 4" in html and " of 4" not in html


@pytest.mark.parametrize("q,keep", COMBOS)
def test_device_page_combines_with_show_all(client, q, keep):
    html = client.get("/device/sw1?all=1&" + q).text
    # ?all=1 lists the logical Vlan10 (down), which Hide down takes away again
    want = {SW[k] for k in keep} | ({"Vlan10"} if "hide_down" not in q else set())
    assert _rows(html) == want
    chips = _chips(html)
    for href_q in (chips["Hide down"][1], chips["Hide not seen"][1]):
        assert parse_qs(urlparse(href_q).query)["all"] == ["1"]


def test_device_chips_toggle_each_other_independently(client):
    chips = _chips(client.get("/device/sw1?hide_down=1").text)
    assert chips["Hide down"][0] and not chips["Hide not seen"][0]
    # Hide down's link turns it off; Hide not seen's link adds to it
    assert chips["Hide down"][1] == "/device/sw1"
    assert parse_qs(urlparse(chips["Hide not seen"][1]).query) == {
        "hide_down": ["1"], "hide_unseen": ["1"]}


def test_device_show_all_link_keeps_filters(client):
    html = client.get("/device/sw1?hide_down=1").text
    link = re.search(r'<a href="([^"]*)">show all</a>', html).group(1).replace("&amp;", "&")
    assert parse_qs(urlparse(link).query) == {"all": ["1"], "hide_down": ["1"]}
    # relative: no scheme, host, or path of its own
    assert link.startswith("?")


def test_device_hide_idle_link_is_relative(client):
    html = client.get("/device/sw1?all=1&hide_down=1").text
    assert re.search(r'<a href="\?hide_down=1">hide idle logical ports</a>', html)
    html = client.get("/device/sw1?all=1").text
    assert re.search(r'<a href="\?">hide idle logical ports</a>', html)


def test_device_no_params_shows_no_filter_state(client):
    html = client.get("/device/sw1").text
    chips = _chips(html)
    assert not any(on for on, _ in chips.values())
    assert chips["Hide down"][1] == "/device/sw1?hide_down=1"


def test_every_port_filtered_out_keeps_the_heading(client):
    c = sqlite3.connect(os.environ["PATCHBAY_DB"])
    c.execute("UPDATE interfaces SET oper_status = 'down'")
    c.commit(); c.close()
    html = client.get("/device/sw1?hide_down=1").text
    assert "Ports — 0 of 4" in html and _rows(html) == set()
    assert "Hide down" in html


@pytest.mark.parametrize("q,state,keep", [
    ("", "", {"up"}),
    ("hide_down=1", "", {"up"}),
    ("hide_unseen=1", "", {"up"}),
    ("", "all", {"up", "down", "stale_up", "stale_down"}),
    ("hide_down=1", "all", {"up", "stale_up"}),
    ("hide_unseen=1", "all", {"up", "down"}),
    ("hide_down=1&hide_unseen=1", "all", {"up"}),
])
def test_all_ports_combinations(client, q, state, keep):
    url = "/ports?" + "&".join(x for x in (q, f"state={state}" if state else "") if x)
    html = client.get(url).text
    assert _all_ports_rows(html) == {SW[k] for k in keep}
    # the count is against the ports the view lists: the up view lists one
    if state == "all" and q:
        assert f"Ports — {len(keep)} of 4" in html
    else:
        assert "Ports —" not in html


def test_all_ports_up_view_offers_no_chip_that_changes_nothing(client):
    # every port in the up view is up and seen: neither filter can take one out
    html = client.get("/ports").text
    assert _chips(html) == {} and "Ports —" not in html
    # an active toggle stays, so it can be turned off
    chips = _chips(client.get("/ports?hide_down=1").text)
    assert list(chips) == ["Hide down"] and chips["Hide down"][0]
    # the all view offers both
    assert set(_chips(client.get("/ports?state=all").text)) == {"Hide down", "Hide not seen"}


def test_all_ports_chips_carry_state_and_filters(client):
    html = client.get("/ports?state=all&hide_down=1").text
    chips = _chips(html)
    assert chips["Hide down"][0] and chips["Hide down"][1] == "/ports?state=all"
    assert parse_qs(urlparse(chips["Hide not seen"][1]).query) == {
        "state": ["all"], "hide_down": ["1"], "hide_unseen": ["1"]}
    up_link = re.search(r'href="([^"]*)">up \(', html).group(1)
    all_link = re.search(r'href="([^"]*)">all \(', html).group(1).replace("&amp;", "&")
    assert up_link == "/ports?hide_down=1" and all_link == "/ports?state=all&hide_down=1"


def test_all_ports_empty_after_filter_says_so(client):
    c = sqlite3.connect(os.environ["PATCHBAY_DB"])
    c.execute("UPDATE interfaces SET oper_status = 'down'")
    c.commit(); c.close()
    html = client.get("/ports?state=all&hide_down=1").text
    assert "No ports match these filters" in html and "Ports — 0 of 4" in html


def test_a_device_with_only_idle_logical_ports_has_no_zero_of_zero(client):
    c = sqlite3.connect(os.environ["PATCHBAY_DB"])
    c.execute("DELETE FROM interfaces WHERE name != 'Vlan10'")
    c.commit(); c.close()
    html = client.get("/device/sw1?hide_down=1").text
    assert "0 of 0" not in html and "<h2>Ports" in html
    assert "click one for its traffic graph" not in html
    assert "hidden (idle logical)" in html
