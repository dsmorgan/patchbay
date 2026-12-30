"""The v1 rule catalog (issue #60, ADR-0003 Decision 4): device down, link
down, gateway degraded, config changed, and snapshot failed, each as the
attention item it produces and the alert the engine makes of it, plus the
Rules tab that tunes them. Every model here is synthetic."""

from __future__ import annotations

import argparse
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from patchbay import alerting, attention, silences
from patchbay import db as pdb
from patchbay.config import load_settings


@pytest.fixture()
def settings(clean_env):
    return load_settings()


def _items(conn, settings, rule):
    return [i for i in attention.attention_items(conn, settings)[0] if i["rule"] == rule]


def _silence(conn, kind, scope):
    silences.add(conn, {"kind": kind, "scope": scope, "until": None, "reason": None,
                        "created_by": "t", "created_at": pdb.now()})


def _dev(conn, name, role, status="up", **kw):
    return pdb.upsert_device(conn, name=name, source="librenms", role=role,
                             status=status, **kw)


def _cable(conn, a, ai, b, bi, *, source="lldp", a_oper="up", b_oper="up"):
    for dev, iface, oper in ((a, ai, a_oper), (b, bi, b_oper)):
        did = conn.execute("SELECT id FROM devices WHERE name = ?", (dev,)).fetchone()[0]
        pdb.upsert_interface(conn, device_id=did, name=iface, oper_status=oper)
    pdb.upsert_link(conn, a_device=a, a_interface=ai, b_device=b, b_interface=bi,
                    source=source)


# --- device down -------------------------------------------------------------

def test_device_down_watches_roles_including_hypervisor(conn, settings):
    _dev(conn, "sw1", "switch", "down")
    _dev(conn, "hyp1", "hypervisor", "notResponding")
    _dev(conn, "ap1", "ap")
    _dev(conn, "vm1", "vm", "poweredOff")        # guests are not watched
    _dev(conn, "nas1", "host", "down")           # nor are hosts
    items = {i["key"]: i for i in _items(conn, settings, "device-down")}
    assert set(items) == {"device:sw1", "device:hyp1"}
    assert items["device:sw1"]["severity"] == "crit"
    assert items["device:sw1"]["category"] == "device"
    assert items["device:hyp1"]["text"] == "hypervisor hyp1 is notresponding"
    assert items["device:sw1"]["href"] == "/device/sw1"


def test_device_down_counts_stale_as_down(conn, settings):
    _dev(conn, "ap1", "ap")
    conn.execute("UPDATE devices SET last_seen = ?", (pdb.now() - 3 * 3600,))
    [it] = _items(conn, settings, "device-down")
    assert it["text"] == "ap ap1 has not been reported for 3 h"


def test_device_down_roles_parameter_and_silence(conn, clean_env):
    _dev(conn, "hyp1", "hypervisor", "down")
    _dev(conn, "sw1", "switch", "down")
    alerting.seed_rules(conn)
    conn.execute("UPDATE alert_rules SET params = ? WHERE name = 'device-down'",
                 (json.dumps({"for": 1, "roles": ["switch"]}),))
    assert [i["key"] for i in _items(conn, load_settings(), "device-down")] == ["device:sw1"]

    # still computed, but silenced (#62): the engine stores it, quietly
    _silence(conn, "device", "sw1")
    [it] = _items(conn, load_settings(), "device-down")
    assert it["silenced"]["scope"] == "sw1"


def test_overview_attention_lists_a_crit_device_item(clean_env, tmp_path):
    # #118: the most urgent alert is not the one the Overview omits. The device
    # line, its chip, and the count all show; the cards stay as they are.
    from tests.test_web import seed

    import patchbay.web as web

    seed(str(tmp_path / "test.db"))
    c = sqlite3.connect(str(tmp_path / "test.db"))
    c.execute("UPDATE devices SET status = 'down' WHERE name = 'sw1'")
    c.commit(); c.close()
    client = TestClient(web.app)
    body = client.get("/").text
    section = body[body.index('class="attention"'):]
    section = section[:section.index("</section>")]
    assert '<a href="/device/sw1">switch sw1 is down</a>' in section
    assert 'class="attn-chip crit"\n         href="/alerts?category=device">1 device</a>' in section
    assert "more →" not in section
    assert "All clear" not in section
    assert "switch sw1 is down" in client.get("/alerts").text

    # silenced, it leaves the box (and the chip) like any other item
    c = sqlite3.connect(str(tmp_path / "test.db"))
    c.row_factory = sqlite3.Row
    _silence(c, "device", "sw1")
    c.commit(); c.close()
    body = client.get("/").text
    assert "switch sw1 is down" not in body[body.index('class="attention"'):]


def test_overview_all_clear_claims_devices_it_checked(clean_env, tmp_path):
    from tests.test_web import seed

    import patchbay.web as web

    seed(str(tmp_path / "test.db"))
    body = TestClient(web.app).get("/").text
    assert "every watched device reporting" in body


def test_disabled_device_is_a_decision_not_an_alert(conn, settings):
    # LibreNMS admin-disabled: no device-down item, but its cables are still
    # inhibited, because disabled stays a down state for the engine
    _dev(conn, "sw1", "switch")
    _dev(conn, "sw2", "switch", "disabled")
    _cable(conn, "sw1", "1/0/9", "sw2", "1/0/1", a_oper="down")
    assert _items(conn, settings, "device-down") == []
    items = attention.attention_items(conn, settings)[0]
    assert [i["rule"] for i in items if i["rule"] == "link-down"] == ["link-down"]
    assert alerting.evaluate(conn, items) == []
    assert conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == 0


def _outage(conn, source, names, at):
    """`source` last succeeded at `at`, and last reported `names` then."""
    pdb.record_source_success(conn, source, at - 60, at)
    for n in names:
        conn.execute("UPDATE devices SET last_seen = ? WHERE name = ?", (at, n))


def _notes(notes):
    return sorted((n.kind, n.severity, n.key) for n in notes)


def test_source_outage_is_one_page_not_one_per_device(conn, settings):
    # #202: LibreNMS stops answering. Every device it alone reports goes
    # unreported; the stale source is the one page, its devices are held.
    for n in ("rtr1", "sw-core", "sw-lab"):
        _dev(conn, n, "router" if n == "rtr1" else "switch")
    _dev(conn, "sw-gone", "switch", "down")       # down before the outage
    pdb.upsert_device(conn, name="ap1", source="unifi", role="ap", status="up")
    pdb.upsert_device(conn, name="ap-gone", source="unifi", role="ap", status="up")
    now = pdb.now()
    pdb.record_source_success(conn, "librenms", now - 60, now)
    pdb.record_source_success(conn, "unifi", now - 60, now)
    alerting.evaluate(conn, attention.attention_items(conn, settings, now=now)[0],
                      now=now)
    assert [a["key"] for a in conn.execute("SELECT key FROM alerts")] == [
        "device:sw-gone"]

    later = now + 2.5 * 3600
    _outage(conn, "librenms", ("rtr1", "sw-core", "sw-lab", "sw-gone"), now)
    # UniFi keeps answering, but stopped listing one AP: that is the AP's
    _outage(conn, "unifi", ("ap1",), later - 60)
    conn.execute("UPDATE devices SET last_seen = ? WHERE name = 'ap-gone'", (now,))
    items = attention.attention_items(conn, settings, now=later)[0]
    down = {i["key"]: i for i in items if i["rule"] == "device-down"}
    assert set(down) == {"device:rtr1", "device:sw-core", "device:sw-lab",
                         "device:sw-gone", "device:ap-gone"}
    assert down["device:sw-core"]["stale_source"] == "librenms"
    assert "stale_source" not in down["device:ap-gone"]
    assert "stale_source" not in down["device:sw-gone"]   # its source said down
    assert alerting.held_text(down["device:sw-core"], set()) == "held: librenms is stale"
    [carrier] = [i for i in items if i["rule"] == "stale-source"]
    assert carrier["text"] == "stale source: librenms (2 h), holding rtr1, sw-core, sw-lab"
    # the one page carries the worst of what it holds
    assert _notes(alerting.evaluate(conn, items, now=later)) == [
        ("raise", "crit", "device:ap-gone"),
        ("raise", "crit", "source:stale:librenms")]
    # the alert already open when its source went quiet is kept as it was
    rows = {r["key"]: r for r in conn.execute("SELECT * FROM alerts")}
    assert rows["device:sw-gone"]["state"] == "active"
    assert "device:sw-core" not in rows

    # LibreNMS answers again, except for sw-lab: now that one is sw-lab's
    back = later + 300
    _outage(conn, "librenms", ("rtr1", "sw-core", "sw-gone"), back)
    _outage(conn, "unifi", ("ap1",), back)
    conn.execute("UPDATE devices SET status = 'up' WHERE name = 'sw-gone'")
    items = attention.attention_items(conn, settings, now=back)[0]
    assert not [i for i in items if i.get("stale_source")]
    assert _notes(alerting.evaluate(conn, items, now=back)) == [
        ("clear", "crit", "device:sw-gone"),
        ("clear", "crit", "source:stale:librenms"),
        ("raise", "crit", "device:sw-lab")]


def test_a_firewall_that_is_its_own_source_still_pages_crit(conn, settings):
    # the firewall runs the API its collector reads: when it dies, the
    # stale source is the one page, and it is critical and names the box
    pdb.upsert_device(conn, name="fw1", source="opnsense", role="firewall", status="up")
    now = pdb.now()
    _outage(conn, "opnsense", ("fw1",), now)
    items = attention.attention_items(conn, settings, now=now + 20 * 60)[0]
    assert _notes(alerting.evaluate(conn, items, now=now + 20 * 60)) == [
        ("raise", "warn", "source:stale:opnsense")]
    later = now + 2.5 * 3600
    items = attention.attention_items(conn, settings, now=later)[0]
    notes = alerting.evaluate(conn, items, now=later)
    assert [(n.kind, n.severity, n.key, n.text) for n in notes] == [
        ("escalate", "crit", "source:stale:opnsense",
         "stale source: opnsense (2 h), holding fw1")]


def _librenms_outage(conn):
    """sw1 and sw2, both LibreNMS's alone, unreported for 2.5 h because
    LibreNMS is: the time to judge at."""
    _dev(conn, "sw1", "switch")
    _dev(conn, "sw2", "switch")
    now = pdb.now()
    _outage(conn, "librenms", ("sw1", "sw2"), now)
    alerting.seed_rules(conn)
    return now + 2.5 * 3600


@pytest.mark.parametrize("change", [
    "UPDATE alert_rules SET enabled = 0 WHERE name = 'stale-source'",
    "UPDATE alert_rules SET route = 'none' WHERE name = 'stale-source'",
    "UPDATE alert_rules SET severity = 'warn' WHERE name = 'stale-source'",
    "INSERT INTO alert_silences (kind, scope, until, created_by, created_at) "
    "VALUES ('category', 'source', NULL, 't', 0)",
])
def test_no_hold_when_the_stale_source_alert_cannot_carry_the_page(conn, settings, change):
    # disabled, routed nowhere, pinned below crit, or silenced: the
    # devices page for themselves, as they did before the hold
    later = _librenms_outage(conn)
    conn.execute(change)
    items = attention.attention_items(conn, settings, now=later)[0]
    assert not [i for i in items if i.get("stale_source")]
    keys = {k for _, sev, k in _notes(alerting.evaluate(conn, items, now=later))
            if sev == "crit"}
    assert keys == {"device:sw1", "device:sw2"}


def test_a_device_gone_before_the_outage_is_not_held(conn, settings):
    # sw2 dropped out of LibreNMS 100 min before LibreNMS stopped answering:
    # the outage doesn't explain it, so it pages for itself
    later = _librenms_outage(conn)
    conn.execute("UPDATE devices SET last_seen = last_seen - 6000 WHERE name = 'sw2'")
    items = attention.attention_items(conn, settings, now=later)[0]
    down = {i["key"]: i for i in items if i["rule"] == "device-down"}
    assert down["device:sw1"]["stale_source"] == "librenms"
    assert "stale_source" not in down["device:sw2"]
    assert _notes(alerting.evaluate(conn, items, now=later)) == [
        ("raise", "crit", "device:sw2"),
        ("raise", "crit", "source:stale:librenms")]


def test_a_device_its_fresh_source_reports_down_is_not_held(conn, settings):
    # the hold is for silence, not for a source's own word that a box is down
    _dev(conn, "sw1", "switch", "down")
    pdb.record_source_success(conn, "librenms", pdb.now() - 60)
    [it] = _items(conn, settings, "device-down")
    assert "stale_source" not in it
    assert [n.key for n in alerting.evaluate(conn, [it])] == ["device:sw1"]


# --- link down ---------------------------------------------------------------

def test_link_down_one_item_per_stated_cable(conn, settings):
    _dev(conn, "sw1", "switch")
    _dev(conn, "ap1", "ap")
    _dev(conn, "hyp1", "hypervisor")
    _cable(conn, "sw1", "1/0/2", "ap1", "eth0", a_oper="down", b_oper="down")
    # the same cable from a declaration: still one item
    pdb.upsert_link(conn, a_device="ap1", a_interface="eth0", b_device="sw1",
                    b_interface="1/0/2", source="declared")
    # an inferred cable going quiet says nothing reliable about a cable
    _cable(conn, "sw1", "1/0/3", "hyp1", "vmnic1", source="fdb-uplink", a_oper="down")
    [it] = _items(conn, settings, "link-down")
    assert it["key"] == "link-down:ap1:eth0:sw1:1/0/2"
    assert (it["category"], it["severity"]) == ("link", "warn")
    assert it["ports"] == [("ap1", "eth0"), ("sw1", "1/0/2")]
    assert "ap1 eth0, sw1 1/0/2 reports down" in it["text"]


def test_link_down_skips_admin_down_and_silenced(conn, clean_env):
    _dev(conn, "sw1", "switch")
    _dev(conn, "ap1", "ap")
    _cable(conn, "sw1", "1/0/2", "ap1", "eth0", a_oper="down")
    conn.execute("UPDATE interfaces SET admin_status = 'down' WHERE name = '1/0/2'")
    assert _items(conn, load_settings(), "link-down") == []

    conn.execute("UPDATE interfaces SET admin_status = 'up' WHERE name = '1/0/2'")
    assert len(_items(conn, load_settings(), "link-down")) == 1
    _silence(conn, "port", "sw1:1/0/2")
    [it] = _items(conn, load_settings(), "link-down")
    assert it["silenced"]["kind"] == "port"


def test_down_switch_is_one_alert_not_one_per_cable(conn, settings):
    _dev(conn, "core1", "switch")
    _dev(conn, "edge1", "switch")
    _dev(conn, "ap1", "ap")
    _cable(conn, "core1", "1/0/3", "edge1", "e1/0/1")
    _cable(conn, "edge1", "e1/0/2", "ap1", "eth0")
    now = pdb.now()
    alerting.evaluate(conn, attention.attention_items(conn, settings)[0], now=now)

    # edge1 dies: its uplink on core1 and the AP's port both go down
    conn.execute("UPDATE devices SET status = 'down' WHERE name = 'edge1'")
    conn.execute("UPDATE interfaces SET oper_status = 'down' "
                 "WHERE name IN ('1/0/3', 'eth0')")
    items = attention.attention_items(conn, settings)[0]
    assert {i["rule"] for i in items} >= {"device-down", "link-down"}
    notes = alerting.evaluate(conn, items, now=now + 300)
    assert [(n.kind, n.key, n.severity) for n in notes] == [
        ("raise", "device:edge1", "crit")]


# --- the done-when, on the demo model ------------------------------------------

def test_demo_ap_down_then_its_switch_down(clean_env, tmp_path):
    from patchbay import demo

    c = sqlite3.connect(str(tmp_path / "demo.db"))
    c.row_factory = sqlite3.Row
    demo.seed(c)
    s = load_settings()
    alerting.run(c, s)                    # the healthy baseline poll

    c.execute("UPDATE devices SET status = 'down' WHERE name = 'ap-attic'")
    c.execute("UPDATE interfaces SET oper_status = 'down' WHERE name = 'e1/0/2'")
    raised = [(n.key, n.severity) for n in alerting.run(c, s) if n.kind == "raise"]
    assert raised == [("device:ap-attic", "crit")]   # within one poll

    c.execute("UPDATE devices SET status = 'up' WHERE name = 'ap-attic'")
    c.execute("UPDATE interfaces SET oper_status = 'up' WHERE name = 'e1/0/2'")
    alerting.run(c, s)
    # the switch goes: every cable on it reads down from the far end too
    c.execute("UPDATE devices SET status = 'down' WHERE name = 'edge1'")
    c.execute("UPDATE interfaces SET oper_status = 'down' WHERE name = '1/0/3' "
              "OR (name = 'eth0' AND device_id IN "
              "(SELECT id FROM devices WHERE role = 'ap'))")
    raised = [(n.key, n.severity) for n in alerting.run(c, s) if n.kind == "raise"]
    assert raised == [("device:edge1", "crit")]
    c.close()


# --- gateway degraded --------------------------------------------------------

def _gw(conn, name, status, loss, age=0):
    conn.execute("INSERT OR REPLACE INTO gateways (name, address, status, loss, "
                 "delay, source, last_seen) VALUES (?, '192.0.2.254', ?, ?, "
                 "'5 ms', 'opnsense', ?)", (name, status, loss, pdb.now() - age))


def test_gateway_down_is_crit_and_loss_is_warn(conn, settings):
    _gw(conn, "WAN_GW", "Offline", "100.0 %")
    _gw(conn, "WAN2_GW", "Packetloss", "12.0 %")
    _gw(conn, "WAN3_GW", "Online", "1.0 %")
    _gw(conn, "WAN6_GW", "pending", None)       # no data yet: no opinion
    _gw(conn, "OLD_GW", "down", "100 %", age=3 * 3600)   # stale-source's to say
    got = {i["key"]: i["severity"] for i in _items(conn, settings, "gateway-degraded")}
    assert got == {"gateway:WAN_GW": "crit", "gateway:WAN2_GW": "warn"}


def test_unmonitored_gateway_raises_nothing_and_isnt_vouched_for(conn, settings):
    """#243: nothing checks it, so it's neither a fault nor up."""
    def vouched():
        return [c for c in attention.attention_items(conn, settings)[1] if "gateway" in c]

    _gw(conn, "WAN_GW", "Offline", "100.0 %")
    now = pdb.now()
    alerting.evaluate(conn, _items(conn, settings, "gateway-degraded"), now=now)
    assert conn.execute("SELECT state FROM alerts").fetchone()[0] == "active"
    assert vouched() == ["gateways up"]

    # monitoring turned off: the open alert clears as any other does
    _gw(conn, "WAN_GW", pdb.GATEWAY_UNMONITORED, None)
    assert _items(conn, settings, "gateway-degraded") == []
    notes = alerting.evaluate(conn, [], now=now + 300)
    assert [n.kind for n in notes] == ["clear"]
    assert vouched() == []

    _gw(conn, "WAN2_GW", "Online", "0.0 %")
    assert vouched() == ["monitored gateways up"]


def test_a_gateway_forced_down_raises_nothing_and_isnt_vouched_for(conn, settings):
    """Someone marked it as down in the firewall, on purpose."""
    def vouched():
        return [c for c in attention.attention_items(conn, settings)[1] if "gateway" in c]

    now = pdb.now()
    _gw(conn, "WAN_GW", "Offline", "100.0 %")
    alerting.evaluate(conn, _items(conn, settings, "gateway-degraded"), now=now)
    _gw(conn, "WAN_GW", pdb.GATEWAY_FORCED_DOWN, "100.0 %")     # the loss doesn't count either
    assert _items(conn, settings, "gateway-degraded") == [] and vouched() == []
    assert [n.kind for n in alerting.evaluate(conn, [], now=now + 300)] == ["clear"]
    _gw(conn, "WAN2_GW", "Offline", "100.0 %")
    assert [i["key"] for i in _items(conn, settings, "gateway-degraded")] == ["gateway:WAN2_GW"]
    assert vouched() == ["gateways up, except any forced down"]
    _gw(conn, "WAN3_GW", pdb.GATEWAY_UNMONITORED, None)
    assert vouched() == ["monitored gateways up, except any forced down"]


def test_gateway_loss_threshold_and_severity_rise(conn, settings):
    _gw(conn, "WAN_GW", "Online", "8 %")
    alerting.seed_rules(conn)
    conn.execute("UPDATE alert_rules SET params = '{\"loss\": 10}' "
                 "WHERE name = 'gateway-degraded'")
    assert _items(conn, settings, "gateway-degraded") == []

    conn.execute("UPDATE alert_rules SET params = '{}' WHERE name = 'gateway-degraded'")
    now = pdb.now()
    alerting.evaluate(conn, _items(conn, settings, "gateway-degraded"), now=now)
    _gw(conn, "WAN_GW", "Offline", "100 %")
    notes = alerting.evaluate(conn, _items(conn, settings, "gateway-degraded"),
                              now=now + 300)
    # the rise is news: exactly one notification, at the new severity
    assert [(n.kind, n.severity) for n in notes] == [("escalate", "crit")]
    [a] = conn.execute("SELECT * FROM alerts").fetchall()   # one alert, risen
    assert (a["key"], a["severity"], a["state"]) == ("gateway:WAN_GW", "crit", "active")
    assert a["last_notified_at"] == now + 300

    # a drop back to lossy is not: it waits for the clear
    _gw(conn, "WAN_GW", "Online", "8 %")
    assert alerting.evaluate(conn, _items(conn, settings, "gateway-degraded"),
                             now=now + 600) == []
    assert conn.execute("SELECT severity FROM alerts").fetchone()[0] == "warn"


# --- config changed (event) ---------------------------------------------------

def _rev(conn, device, age, sha, msg=None):
    conn.execute("INSERT INTO config_revisions (device, fetched_at, sha, message, "
                 "author, text) VALUES (?, ?, ?, ?, 'admin', 'x')",
                 (device, pdb.now() - age, sha, msg))


def test_config_changed_fires_once_per_revision(conn, settings):
    _rev(conn, "fw1", 7200, "a" * 64)
    assert _items(conn, settings, "config-changed") == []    # a baseline, not a change
    _rev(conn, "fw1", 60, "b" * 64, "opened 443")
    [it] = _items(conn, settings, "config-changed")
    assert it["key"].startswith("config:fw1:") and it["key"].endswith(":" + "b" * 12)
    assert (it["category"], it["severity"]) == ("config", "info")
    assert it["text"] == "fw1 config changed: opened 443 — admin"
    assert it["href"] == "/configs/fw1"

    notes = alerting.evaluate(conn, _items(conn, settings, "config-changed"))
    assert [(n.kind, n.route) for n in notes] == [("event", "none")]   # informs only
    assert alerting.evaluate(conn, _items(conn, settings, "config-changed")) == []

    # a revert to the first state is a new occurrence, though its hash repeats
    _rev(conn, "fw1", 0, "a" * 64)
    assert [n.kind for n in alerting.evaluate(
        conn, _items(conn, settings, "config-changed"))] == ["event"]


def test_config_changed_leaves_the_list_after_a_day(conn, settings):
    _rev(conn, "fw1", 3 * 86400, "a" * 64)
    _rev(conn, "fw1", 2 * 86400, "b" * 64)
    assert _items(conn, settings, "config-changed") == []


def test_event_items_show_their_own_age(conn, settings):
    _rev(conn, "fw1", 7200, "a" * 64)
    _rev(conn, "fw1", 3600, "b" * 64)
    items = _items(conn, settings, "config-changed")
    alerting.evaluate(conn, items)
    attention.stamp_first_seen(conn, items)
    assert items[0]["first_seen"] == pytest.approx(pdb.now() - 3600, abs=5)


def _active_row(page, text):
    """The Active-tab row that links `text`, or None when it is not shown."""
    for row in page.split("<tr class=\"row\">")[1:]:
        if f">{text}</a>" in row:
            return row.split("</tr>")[0]
    return None


def test_event_row_says_when_it_leaves_the_active_tab(clean_env, tmp_path, monkeypatch):
    # #154: an event has nothing to clear it, so its row says it is an event
    # and how long it has left; a condition's row carries no such label, and
    # the event still drops off at 24 hours
    from tests.test_web import seed

    import patchbay.web as web

    t = {"now": 1_800_000_000.0}
    monkeypatch.setattr(pdb, "now", lambda: t["now"])
    seed(str(tmp_path / "test.db"))
    c = sqlite3.connect(str(tmp_path / "test.db"))
    c.execute("UPDATE devices SET status = 'down', last_seen = ? WHERE name = 'sw1'",
              (t["now"],))
    _rev(c, "fw1", 30 * 3600, "a" * 64)                  # the baseline
    _rev(c, "fw1", 18 * 3600, "b" * 64, "opened 443")    # the change, 18 h ago
    c.commit(); c.close()
    client = TestClient(web.app)

    page = client.get("/alerts").text
    event = _active_row(page, "fw1 config changed: opened 443 — admin")
    assert event is not None and "18 h" in event
    assert " · event · leaves in 6 h</span>" in event
    assert "stays on this tab for 24 hours after it happens" in event
    condition = _active_row(page, "switch sw1 is down")
    assert condition is not None and "leaves in" not in condition

    t["now"] += 6 * 3600 - 30 * 60                       # 30 minutes left
    event = _active_row(client.get("/alerts").text,
                        "fw1 config changed: opened 443 — admin")
    assert event is not None and "leaves in 30 min" in event

    t["now"] += 30 * 60 - 20                             # 20 seconds left
    event = _active_row(client.get("/alerts").text,
                        "fw1 config changed: opened 443 — admin")
    assert event is not None and "leaves in 1 min" in event

    t["now"] += 21                                       # past 24 hours: gone
    page = client.get("/alerts").text
    assert _active_row(page, "fw1 config changed: opened 443 — admin") is None
    assert "leaves in" not in page


@pytest.mark.parametrize("mins, text", [
    (0, "0 min"), (59.4, "59 min"), (59.6, "1 h"), (90, "2 h"),
    (47.4 * 60, "47 h"), (47.6 * 60, "48 h"), (48 * 60, "2 d"), (3 * 1440, "3 d")])
def test_durations_round_before_they_pick_the_unit(mins, text):
    # #154 review: 59.6 minutes is 1 h, not 60 min. Attention lists use the
    # same words as the rest of the UI (#620)
    assert attention.human_age(mins) == text


def test_event_rule_summaries_name_the_window(clean_env):
    import patchbay.web as web

    page = TestClient(web.app).get("/alerts?tab=rules").text
    for rule in ("config-changed", "snapshot-failed"):
        form = page[page.index(f'id="rule-{rule}"'):]
        summary = form[:form.index("</form>")]
        assert "stays on the Active tab for 24 hours, then leaves on its own" in summary
    form = page[page.index('id="rule-device-down"'):]
    assert "Active tab for" not in form[:form.index("</form>")]


# --- snapshot failed (event) --------------------------------------------------

def test_snapshot_failure_record_fires_one_event_each(conn, settings):
    pdb.record_snapshot_failure(conn, "disk full")
    pdb.record_snapshot_failure(conn, "share offline", kind="undelivered")
    items = _items(conn, settings, "snapshot-failed")
    assert [i["text"] for i in items] == [
        "daily snapshot not delivered: share offline", "daily snapshot failed: disk full"]
    assert {(i["category"], i["severity"]) for i in items} == {("source", "warn")}
    assert len({i["key"] for i in items}) == 2
    notes = alerting.evaluate(conn, items)
    assert [n.kind for n in notes] == ["event", "event"]
    assert all(n.route is None for n in notes)        # the default route pages
    assert alerting.evaluate(conn, _items(conn, settings, "snapshot-failed")) == []


def test_reenabling_an_event_rule_replays_nothing_from_while_it_was_off(
        conn, settings, monkeypatch):
    # #110: a failure while snapshot-failed was disabled is not news 20 h
    # later; one after the rule is back on is, raised at its own time
    t = {"now": 1_800_000_000.0}
    monkeypatch.setattr(pdb, "now", lambda: t["now"])
    alerting.update_rule(conn, "snapshot-failed", {})            # off
    pdb.record_snapshot_failure(conn, "disk full")
    assert alerting.evaluate(conn, _items(conn, settings, "snapshot-failed"),
                             now=t["now"]) == []
    t["now"] += 20 * 3600
    alerting.update_rule(conn, "snapshot-failed", {"enabled": "1"})
    assert _items(conn, settings, "snapshot-failed") == []        # hidden too
    assert alerting.evaluate(conn, attention.attention_items(conn, settings, now=t["now"])[0],
                             now=t["now"]) == []
    t["now"] += 60
    pdb.record_snapshot_failure(conn, "share offline")
    t["now"] += 240
    [n] = [n for n in alerting.evaluate(
        conn, attention.attention_items(conn, settings, now=t["now"])[0], now=t["now"])
        if n.rule == "snapshot-failed"]
    assert (n.kind, n.raised_at) == ("event", t["now"] - 240)
    # saving the form again while on keeps the stamp
    stamp = conn.execute("SELECT enabled_at FROM alert_rules WHERE name = 'snapshot-failed'"
                         ).fetchone()[0]
    t["now"] += 600
    alerting.update_rule(conn, "snapshot-failed", {"enabled": "1"})
    assert conn.execute("SELECT enabled_at FROM alert_rules WHERE name = 'snapshot-failed'"
                        ).fetchone()[0] == stamp


def test_snapshot_failure_record_is_capped(conn):
    for i in range(pdb.SNAPSHOT_FAILURES_KEEP + 5):
        pdb.record_snapshot_failure(conn, f"e{i}")
    kept = pdb.snapshot_failures(conn)
    assert len(kept) == pdb.SNAPSHOT_FAILURES_KEEP
    assert kept[-1]["error"] == f"e{pdb.SNAPSHOT_FAILURES_KEEP + 4}"
    pdb.set_state(conn, pdb.SNAPSHOT_FAILURES, "not json")
    assert pdb.snapshot_failures(conn) == []


def test_poll_records_a_failed_daily_snapshot(clean_env, tmp_path, monkeypatch):
    from patchbay import cli, snapshot

    class Quiet:
        def collect(self, settings, conn):
            return "nothing"

    def boom(settings, *a, **kw):
        raise RuntimeError("renderer crashed")

    monkeypatch.setattr(cli, "available", lambda s: {"quiet": Quiet()})
    monkeypatch.setattr(snapshot, "due_today", lambda conn, s: True)
    monkeypatch.setattr(snapshot, "write_snapshot", boom)
    assert cli.cmd_poll(argparse.Namespace(source=None)) == 1

    with pdb.connect(str(tmp_path / "test.db")) as c:
        [f] = pdb.snapshot_failures(c)
        assert (f["kind"], f["trigger"], f["error"]) == ("failed", "daily",
                                                        "renderer crashed")


def test_ops_snapshot_records_failure(clean_env, tmp_path, monkeypatch):
    import patchbay.web as web
    from patchbay import snapshot

    def boom(settings, *a, **kw):
        raise RuntimeError("renderer crashed")

    monkeypatch.setattr(snapshot, "write_snapshot", boom)
    client = TestClient(web.app)
    assert client.post("/ops/snapshot").status_code == 500
    with pdb.connect(str(tmp_path / "test.db")) as c:
        [f] = pdb.snapshot_failures(c)
        assert (f["kind"], f["trigger"]) == ("failed", "manual")


# --- the catalog and the Rules tab ---------------------------------------------

def test_catalog_defaults_per_adr(conn):
    alerting.seed_rules(conn)
    rows = {r["name"]: r for r in conn.execute("SELECT * FROM alert_rules")}
    assert json.loads(rows["device-down"]["params"]) == {
        "for": 1, "remind": 0,
        "roles": ["switch", "ap", "firewall", "router", "hypervisor"]}
    assert json.loads(rows["gateway-degraded"]["params"]) == {
        "for": 1, "remind": 0, "loss": 5.0}
    assert json.loads(rows["link-down"]["params"]) == {
        "for": 1, "remind": 0, "retain_days": 30}
    # config changed and slow link inform without paging
    assert {n for n, r in rows.items() if r["route"] == "none"} == {
        "config-changed", "slow-link", "chosen-role-missing"}
    assert alerting.RULES["config-changed"].event
    assert alerting.RULES["snapshot-failed"].event


def _seed(tmp_path):
    with pdb.connect(str(tmp_path / "test.db")) as c:
        pdb.init(c)
        alerting.seed_rules(c)


def test_rules_tab_lists_and_saves(clean_env, tmp_path):
    import patchbay.web as web

    client = TestClient(web.app)
    page = client.get("/alerts?tab=rules").text
    for name in alerting.RULES:
        assert f'action="/alerts/rules/{name}"' in page
    assert 'value="switch, ap, firewall, router, hypervisor"' in page
    assert "nowhere (listed under Alerts only)" in page    # read-only route
    # #578: Save is in the footer row of every rule card, after the route
    for card in page.split('<form class="rule"')[1:]:
        card = card.split("</form>")[0]
        assert card.count('type="submit"') == 1
        foot = card.split('<div class="rule-foot">', 1)[1]
        assert "rule-route" in foot and 'type="submit"' in foot

    _seed(tmp_path)          # as a poll does; the GET above never writes
    with pdb.connect(str(tmp_path / "test.db")) as c:
        c.execute("UPDATE alert_rules SET params = '{\"for\": 1, \"remind\": 3600}' "
                  "WHERE name = 'device-down'")
    r = client.post("/alerts/rules/device-down", data={
        "enabled": "1", "severity": "warn", "param_for": "2",
        "param_roles": "Switch, ap"}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"].startswith("/alerts?tab=rules")
    with pdb.connect(str(tmp_path / "test.db")) as c:
        row = c.execute("SELECT * FROM alert_rules WHERE name = 'device-down'").fetchone()
        assert (row["enabled"], row["severity"]) == (1, "warn")
        assert json.loads(row["params"]) == {"for": 2, "remind": 3600,
                                             "roles": ["switch", "ap"]}
        assert row["route"] is None                    # routes are not edited here

    # an unchecked box disables; an empty severity returns to the rule's own
    client.post("/alerts/rules/device-down", data={
        "severity": "", "param_for": "2", "param_roles": "switch"})
    with pdb.connect(str(tmp_path / "test.db")) as c:
        row = c.execute("SELECT * FROM alert_rules WHERE name = 'device-down'").fetchone()
        assert (row["enabled"], row["severity"]) == (0, None)


@pytest.mark.parametrize("form", [
    {"param_for": "0"}, {"param_for": "soon"}, {"param_roles": " , "},
    {"severity": "panic"},
])
def test_rules_tab_rejects_bad_values_without_writing(clean_env, tmp_path, form):
    import patchbay.web as web

    client = TestClient(web.app)
    _seed(tmp_path)                                  # as a poll does
    r = client.post("/alerts/rules/device-down", data={"enabled": "1", **form})
    assert r.status_code == 400
    with pdb.connect(str(tmp_path / "test.db")) as c:
        row = c.execute("SELECT * FROM alert_rules WHERE name = 'device-down'").fetchone()
        assert row["severity"] is None and json.loads(row["params"])["for"] == 1


def test_rules_tab_gateway_loss_and_unknown_rule(clean_env, tmp_path):
    import patchbay.web as web

    client = TestClient(web.app)
    assert client.post("/alerts/rules/gateway-degraded", data={
        "enabled": "1", "param_loss": "12.5 %"}).status_code == 200
    assert client.post("/alerts/rules/gateway-degraded", data={
        "enabled": "1", "param_loss": "150"}).status_code == 400
    with pdb.connect(str(tmp_path / "test.db")) as c:
        assert json.loads(c.execute("SELECT params FROM alert_rules WHERE "
                                    "name = 'gateway-degraded'").fetchone()[0])["loss"] == 12.5
    assert client.post("/alerts/rules/no-such-rule", data={}).status_code == 404


def test_disabled_rule_hides_everywhere_and_override_applies_everywhere(
        clean_env, tmp_path):
    from tests.test_web import seed

    import patchbay.web as web

    seed(str(tmp_path / "test.db"))
    with pdb.connect(str(tmp_path / "test.db")) as c:
        c.execute("UPDATE devices SET status = 'down' WHERE name = 'sw1'")
    client = TestClient(web.app)
    client.post("/alerts/rules/device-down", data={
        "enabled": "1", "severity": "warn", "param_for": "1",
        "param_roles": "switch"})
    with pdb.connect(str(tmp_path / "test.db")) as c:
        [it] = _items(c, load_settings(), "device-down")
        assert it["severity"] == "warn"                 # the attention list
        [n] = alerting.evaluate(c, [it])
        assert n.severity == "warn"                     # and the alert
    assert "warning" in client.get("/alerts?category=device").text

    client.post("/alerts/rules/device-down", data={
        "severity": "", "param_for": "1", "param_roles": "switch"})
    assert "switch sw1 is down" not in client.get("/alerts").text
    assert client.post("/ops/poll").status_code == 200
    with pdb.connect(str(tmp_path / "test.db")) as c:
        assert c.execute("SELECT state FROM alerts WHERE key = 'device:sw1'"
                         ).fetchone()[0] == "cleared"   # disabling clears it


def test_disabling_a_rule_clears_its_alerts_and_says_why(conn, settings):
    # #110: a receiver that heard the raise hears a clear that names the
    # cause, or a generic receiver would stay firing for a hidden rule
    _dev(conn, "ap1", "ap", "down")
    [n] = alerting.evaluate(conn, attention.attention_items(conn, settings)[0])
    assert (n.kind, n.key) == ("raise", "device:ap1")

    conn.execute("UPDATE alert_rules SET enabled = 0 WHERE name = 'device-down'")
    [n] = alerting.evaluate(conn, attention.attention_items(conn, settings)[0])
    assert (n.kind, n.key, n.detail) == ("clear", "device:ap1", "rule disabled")
    [a] = conn.execute("SELECT state FROM alerts").fetchall()
    assert a["state"] == "cleared"
    assert conn.execute("SELECT detail FROM alert_events WHERE event = 'cleared'"
                        ).fetchone()[0] == "rule disabled"


def test_disabling_a_rule_clears_an_unannounced_alert_silently(conn, settings):
    conn.execute("INSERT INTO alert_rules (name, params) VALUES ('device-down', ?)",
                 (json.dumps({"for": 3}),))
    _dev(conn, "ap1", "ap", "down")
    assert alerting.evaluate(conn, attention.attention_items(conn, settings)[0]) == []
    conn.execute("UPDATE alert_rules SET enabled = 0 WHERE name = 'device-down'")
    assert alerting.evaluate(conn, attention.attention_items(conn, settings)[0]) == []
    assert conn.execute("SELECT detail FROM alert_events WHERE event = 'cleared'"
                        ).fetchone()[0] == "rule disabled"


def test_rules_tab_remind_field_on_stateful_rules_only(clean_env, tmp_path):
    import re

    import patchbay.web as web

    client = TestClient(web.app)
    page = client.get("/alerts?tab=rules").text
    assert "remind every (minutes, 0 = never)" in page
    for name, rule in alerting.RULES.items():
        form = re.search(rf'<form class="rule" id="rule-{name}".*?</form>', page, re.S)[0]
        assert ('name="param_remind"' in form) == (not rule.event), name


def test_rules_tab_saves_remind_in_minutes_and_zero_clears_it(clean_env, tmp_path):
    import patchbay.web as web

    client = TestClient(web.app)
    _seed(tmp_path)                                  # as a poll does
    url = "/alerts/rules/device-down"
    r = client.post(url, data={"enabled": "1", "param_for": "1", "param_remind": "90",
                               "param_roles": "switch"}, follow_redirects=False)
    assert r.status_code == 303
    with pdb.connect(str(tmp_path / "test.db")) as c:
        assert json.loads(c.execute("SELECT params FROM alert_rules WHERE "
                                    "name = 'device-down'").fetchone()[0])["remind"] == 90
    assert 'name="param_remind"\n             value="90"' in client.get(
        "/alerts?tab=rules").text.split('id="rule-device-down"')[1]
    client.post(url, data={"enabled": "1", "param_remind": "0"})
    with pdb.connect(str(tmp_path / "test.db")) as c:
        assert json.loads(c.execute("SELECT params FROM alert_rules WHERE "
                                    "name = 'device-down'").fetchone()[0])["remind"] == 0


@pytest.mark.parametrize("bad", ["-1", "1.5", "1h", "", "525601"])
def test_rules_tab_rejects_bad_remind_without_writing(clean_env, tmp_path, bad):
    import patchbay.web as web

    client = TestClient(web.app)
    _seed(tmp_path)                                  # as a poll does
    r = client.post("/alerts/rules/device-down",
                    data={"enabled": "1", "param_remind": bad})
    assert r.status_code == 400
    with pdb.connect(str(tmp_path / "test.db")) as c:
        assert json.loads(c.execute("SELECT params FROM alert_rules WHERE "
                                    "name = 'device-down'").fetchone()[0])["remind"] == 0


def test_rules_tab_shows_never_for_a_damaged_stored_remind(clean_env, tmp_path):
    import patchbay.web as web

    client = TestClient(web.app)
    _seed(tmp_path)                                  # as a poll does
    with pdb.connect(str(tmp_path / "test.db")) as c:
        c.execute("UPDATE alert_rules SET params = '{\"remind\": \"1h\"}' "
                  "WHERE name = 'device-down'")
        c.execute("UPDATE alert_rules SET params = 'null' WHERE name = 'ipam-drift'")
    page = client.get("/alerts?tab=rules")
    assert page.status_code == 200
    assert 'name="param_remind"\n             value="0"' in page.text.split(
        'id="rule-device-down"')[1]


# --- hrefs carry device names (#128) -----------------------------------------

ODD = "Sw #1 a?b&c"
ODD_Q = "Sw%20%231%20a%3Fb%26c"


def test_item_hrefs_encode_device_names(conn, settings):
    _dev(conn, ODD, "switch", "down")
    _dev(conn, "ap1", "ap")
    _cable(conn, ODD, "1/0/2", "ap1", "eth0", a_oper="down", b_oper="down")
    _rev(conn, ODD, 7200, "a" * 64)
    _rev(conn, ODD, 60, "b" * 64)
    items = attention.attention_items(conn, settings)[0]
    hrefs = {i["rule"]: i["href"] for i in items}
    assert hrefs["device-down"] == f"/device/{ODD_Q}"
    assert hrefs["link-down"] == f"/topology?focus={ODD_Q}"
    assert hrefs["config-changed"] == f"/configs/{ODD_Q}"


@pytest.mark.parametrize("slow_end", ["eth0", "1/0/2"])
def test_slow_link_uses_the_slowest_known_end_regardless_of_order(conn, settings, slow_end):
    """A link's speed doesn't depend on which end is the row's first: the
    slow reading wins whether the AP or the switch reports it."""
    _dev(conn, "ap1", "ap")
    _dev(conn, "sw1", "switch")
    _cable(conn, "ap1", "eth0", "sw1", "1/0/2")
    conn.execute("UPDATE interfaces SET speed_bps = 1000000000")
    conn.execute("UPDATE interfaces SET speed_bps = 100000000 WHERE name = ?", (slow_end,))
    [it] = _items(conn, settings, "slow-link")
    assert it["text"] == "ap1 eth0 ↔ sw1 1/0/2 runs at 100M"


def test_link_speed_bps_is_symmetric():
    for a, b in ((100_000_000, 1_000_000_000), (None, 1_000_000_000),
                 (0, 1_000_000_000), (None, None), (0, None), (0, 0), (None, 0)):
        assert attention.link_speed_bps(a, b) == attention.link_speed_bps(b, a)
    assert attention.link_speed_bps(100_000_000, 1_000_000_000) == 100_000_000
    assert attention.link_speed_bps(None, 1_000_000_000) == 1_000_000_000
    assert attention.link_speed_bps(0, None) is None
    assert attention.link_speed_bps(0, 0) is None
    assert attention.link_speed_bps(None, 0) is None


def test_slow_link_href_encodes_device_name(conn, settings):
    _dev(conn, ODD, "switch")
    _dev(conn, "ap1", "ap")
    _cable(conn, ODD, "1/0/2", "ap1", "eth0")
    conn.execute("UPDATE interfaces SET speed_bps = 10000000 WHERE name = '1/0/2'")
    [it] = _items(conn, settings, "slow-link")
    assert it["href"] == f"/topology?focus={ODD_Q}"


def test_overview_and_alerts_links_for_an_odd_name_resolve(clean_env, tmp_path):
    from patchbay.web import app

    db_path = str(tmp_path / "test.db")
    clean_env.setenv("PATCHBAY_DB", db_path)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    pdb.init(c)
    _dev(c, ODD, "switch", "down")
    c.commit()
    c.close()
    client = TestClient(app)
    body = client.get("/").text
    assert f'href="/device/{ODD_Q}"' in body
    assert client.get(f"/device/{ODD_Q}").status_code == 200
    assert f'href="/device/{ODD_Q}"' in client.get("/alerts").text


def test_rules_tab_body_that_is_not_utf8_is_a_bad_value(clean_env, tmp_path):
    import patchbay.web as web

    client = TestClient(web.app)
    _seed(tmp_path)
    r = client.post("/alerts/rules/device-down", content=b"enabled=1&param_for=\xff",
                    headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 400
