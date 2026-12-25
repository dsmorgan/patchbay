"""An added device that no poll has read yet is named on the Overview and the
map, and its neighbor keeps its box until then (#727)."""

import dataclasses
import json

import pytest

from patchbay import db, devices, mcp_server, stack_health, web
from tests.test_neighbors import heard
from tests.test_setup_flow import add, added, credential, text
from tests.test_wizard import client, stack  # noqa: F401

PAGES = ("/", "/topology")
WAITING = "sw1.example.net is added. It appears once the monitoring engine has read it, usually within 5 minutes."
PROBLEM = "is added, but patchbay hasn't been able to read it"


def said(ui, where):
    return text(ui.get(where).text)


def add_two(ui):
    """A switch that a poll has read, then one more."""
    added(ui)
    read(ui.path, "sw1.example.net", "192.0.2.10")
    assert add(ui, name="sw2.example.net", address="192.0.2.11").status_code == 303


def engine_row(path, name, at=None, **row):
    with db.connect(path) as c:
        c.execute("INSERT INTO raw_payloads (source, endpoint, fetched_at, payload) VALUES (?, ?, ?, ?)",
                  ("librenms", "devices", at or db.now() + devices.LIST_LAG_S + 5,
                   json.dumps([{"hostname": name, "device_id": 1, **row}])))
        c.commit()


def later(monkeypatch, seconds):
    now = db.now() + seconds
    monkeypatch.setattr(db, "now", lambda: now)


@pytest.fixture()
def ui(client, stack):  # noqa: F811
    client.path = stack.path
    return client


def read(path, name, ip=None, role="switch"):
    """As a poll stores a device that it has read."""
    with db.connect(path) as c:
        db.upsert_device(c, name=name, source="librenms", role=role, status="up", mgmt_ip=ip)
        c.commit()


@pytest.mark.parametrize("names,line", [
    (["a"], "a"), (["a", "b"], "a and b"), (["a", "b", "c"], "a, b, and c"),
    (["a", "b", "c", "d", "e"], "a, b, and 3 more")])
def test_a_long_list_of_names_is_shortened(names, line):
    assert web._names(names) == line


def test_an_added_switch_is_named_until_a_poll_has_read_it(ui):
    add_two(ui)
    for where in PAGES:
        page = said(ui, where)
        assert "sw2.example.net is added. It appears once the monitoring engine has read it, usually within 5 minutes." in page
        assert "sw1.example.net is added" not in page
    read(ui.path, "sw2.example.net", "192.0.2.11")
    for where in PAGES:
        assert "is added" not in said(ui, where)


def test_the_line_uses_the_poll_interval(ui, monkeypatch):
    add_two(ui)
    real = web.load_settings
    monkeypatch.setattr(web, "load_settings", lambda *a, **k: dataclasses.replace(
        real(*a, **k), poll_interval=90.0))
    for where in PAGES:
        assert "within 2 minutes." in said(ui, where)


def test_all_clear_doesnt_stand_alone(ui):
    add_two(ui)
    with db.connect(ui.path) as c:
        db.save_last_poll(c, [], db.now())
        c.commit()
    page = said(ui, "/")
    if "All clear" in page:
        assert "All clear for what patchbay has read" in page


def test_the_first_switch_keeps_its_sentence(ui):
    added(ui)
    page = said(ui, "/")
    assert "is reading your switch for the first time" in page and "once the monitoring engine has read" not in page
    page = said(ui, "/topology")
    assert "is reading your switch for the first time. The map fills in" in page
    assert "once the monitoring engine has read" not in page


def test_a_neighbor_keeps_its_box_until_a_poll_has_read_it(ui):
    credential(ui)
    read(ui.path, "core.example.net")
    with db.connect(ui.path) as c:
        heard(c, "core.example.net", "Gi0/2", "access.example.net")
        c.commit()
    box = '"role": "neighbor"'
    assert box in ui.get("/topology").text
    assert add(ui, name="access.example.net", address="192.0.2.12").status_code == 303
    page = ui.get("/topology").text
    assert box in page and "access.example.net is added" in text(page)
    assert "added, not read yet" in page
    read(ui.path, "access.example.net", "192.0.2.12")
    page = ui.get("/topology").text
    assert box not in page and "is added" not in text(page)


@pytest.mark.parametrize("row", [
    {"status": 0, "last_polled": "2026-01-01 00:00:00", "os": "ios"},      # down
    {"status": 1, "os": "generic", "sysName": "sw1.example.net"}])          # gave nothing
def test_one_that_the_engine_cant_read_points_to_its_status(ui, row):
    added(ui)
    engine_row(ui.path, "sw1.example.net", **row)
    for where in PAGES:
        page = said(ui, where)
        assert PROBLEM in page and "once the monitoring engine has read" not in page
    assert 'href="/settings/devices"' in ui.get("/topology").text


@pytest.mark.parametrize("row", [None, {"status": 0, "last_polled": None, "os": "ios"}])
def test_waiting_ends_when_no_poll_reads_it(ui, monkeypatch, row):
    added(ui)
    if row:
        engine_row(ui.path, "sw1.example.net", **row)
    later(monkeypatch, stack_health.FIRST_POLL_GRACE + 1)
    page = said(ui, "/topology")
    assert PROBLEM in page and "once the monitoring engine has read" not in page


def test_a_refused_device_points_to_its_status(ui):
    credential(ui)
    assert add(ui, name="sw1.example.net", address="192.0.2.10").status_code == 303
    with db.connect(ui.path) as c:
        db.set_state(c, devices.BUSY_KEY, "{}")
        db.set_state(c, devices.STATE_KEY,
                     json.dumps({"sw1.example.net": {"at": db.now(), "why": "refused"}}))
        c.commit()
    assert PROBLEM in said(ui, "/topology")


@pytest.mark.parametrize("how", ["failed", "stopped"])
def test_failing_polls_point_to_ops(ui, monkeypatch, how):
    add_two(ui)
    with db.connect(ui.path) as c:
        if how == "failed":
            db.record_poll_time(c, "librenms", 1.0, ok=False)
        else:
            db.set_state(c, "last_poll", json.dumps({"ts": db.now() - 3600, "lines": []}))
        c.commit()
    for where in PAGES:
        page = said(ui, where)
        assert "sw2.example.net is added, but polling is failing" in page
        assert "once the monitoring engine has read" not in page
    assert 'href="/ops"' in ui.get("/topology").text


@pytest.mark.parametrize("how", ["paused", "deleted"])
def test_a_paused_or_deleted_device_has_no_line(ui, how):
    add_two(ui)
    if how == "paused":
        r = ui.post("/settings/devices/polling", headers={"sec-fetch-site": "same-origin"},
                        data={"name": "sw2.example.net", "to": "paused"})
    else:
        r = ui.post("/settings/devices/remove", headers={"sec-fetch-site": "same-origin"},
                        data={"name": "sw2.example.net", "confirmed": "yes"})
    assert r.status_code < 400
    for where in PAGES:
        assert "is added" not in said(ui, where), r.text


def test_an_install_without_a_managed_engine_has_no_line(ui, stack):  # noqa: F811
    add_two(ui)
    (stack.link / "monitor.json").unlink()
    for where in PAGES:
        assert "is added" not in said(ui, where)


def test_the_name_that_the_switch_reports_counts_as_it(ui):
    credential(ui)
    assert add(ui, name="sw-by-host.example.net", address="192.0.2.10").status_code == 303
    engine_row(ui.path, "sw-by-host.example.net", status=1, os="ios", sysName="SW1-reported")
    read(ui.path, "SW1-reported")
    for where in PAGES:
        assert "is added" not in said(ui, where)


@pytest.mark.parametrize("role", [None, "switch"])
def test_one_that_was_read_and_goes_down_has_no_line(ui, role):
    added(ui)
    read(ui.path, "sw1.example.net", "192.0.2.10", role=role)
    engine_row(ui.path, "sw1.example.net", status=0, last_polled="2026-01-01 00:00:00", os="linux")
    for where in PAGES:
        assert "is added" not in said(ui, where)


@pytest.mark.parametrize("why,note", [
    ("waiting", "added, not read yet"), ("problem", "added, can't be read")])
def test_the_box_of_an_added_neighbor_says_so_everywhere(ui, monkeypatch, why, note):
    credential(ui)
    read(ui.path, "core.example.net")
    with db.connect(ui.path) as c:
        heard(c, "core.example.net", "Gi0/2", "access.example.net")
        c.commit()
    assert add(ui, name="access.example.net", address="192.0.2.12").status_code == 303
    if why == "problem":
        later(monkeypatch, stack_health.FIRST_POLL_GRACE + 1)
    page = ui.get("/topology").text
    assert f'"added": "{why}"' in page and f'"sub": "{note}"' in page
    # the panel's own words and its link: a browser shows them on a click
    assert 'd.added ? "/settings/devices"' in page
    assert "See it under Settings > Devices" in page
    found = mcp_server.links()
    assert [e.note for e in found.links] == [f"discovered neighbor, {note}"]


def test_one_that_the_engine_lacks_takes_two_polls(ui):
    added(ui)
    read(ui.path, "sw1.example.net", "192.0.2.10")
    assert add(ui, name="sw2.example.net", address="192.0.2.11").status_code == 303
    with db.connect(ui.path) as c:
        db.set_state(c, devices.BUSY_KEY, "{}")    # as a settings import leaves it
        c.commit()
    for where in PAGES:
        assert ("sw2.example.net is added. It appears once the monitoring engine has read it, usually within 10 minutes."
                in said(ui, where))


def test_a_first_switch_that_gave_nothing_has_one_message(ui):
    added(ui)
    with db.connect(ui.path) as c:
        db.set_state(c, devices.BUSY_KEY, json.dumps({"sw1.example.net": {
            "at": db.now(), "done": db.now(), "found": {"os": "generic", "nothing": "yes"}}}))
        c.commit()
    for where in PAGES:
        page = said(ui, where)
        assert PROBLEM in page and "for the first time" not in page


def test_no_empty_line_box(ui):
    added(ui)
    assert 'class="not-read"' not in ui.get("/").text
