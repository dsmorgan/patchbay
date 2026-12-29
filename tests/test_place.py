"""An inferred unmanaged switch reads "unmanaged switch on sw1 1/0/8", not
`unmanaged@sw1:1/0/8 ?` (#584), while the stored name stays the key that
links, alerts, and silences match on. Every model here is synthetic."""

from __future__ import annotations

import pytest

from patchbay import attention, silences
from patchbay import db as pdb
from patchbay.attention import drift_report
from patchbay.config import load_settings
from patchbay.place import device_label, place, unmanaged_label

UNM = "unmanaged@sw1:1/0/8"
READS = "unmanaged switch on sw1 1/0/8"


def test_label_names_the_switch_and_port_it_hangs_from():
    assert unmanaged_label(UNM) == READS
    assert device_label(UNM) == READS
    assert device_label("sw1") == "sw1"
    assert unmanaged_label("closet-switch") is None     # a declared label reads as itself
    assert unmanaged_label("unmanaged@") is None
    assert unmanaged_label(None) is None


def test_a_feeder_named_by_its_mac_and_a_port_with_a_colon():
    mac = "02:00:00:00:00:a1"
    assert unmanaged_label(f"unmanaged@{mac}:p9") == f"unmanaged switch on {mac} p9"
    assert place(f"unmanaged@{mac}:p9", "?") == f"unmanaged switch on {mac} p9"
    assert unmanaged_label("unmanaged@sw1:1:2") == "unmanaged switch on sw1 1:2"


@pytest.mark.parametrize("port", ["", "?"])
def test_place_drops_the_unknown_port(port):
    assert place(UNM, port) == READS


def test_place_keeps_every_other_end():
    assert place("sw1", "1/0/8") == "sw1 1/0/8"
    assert place("sw1", "") == "sw1"
    assert place("closet-switch", "?") == "closet-switch ?"
    assert place(UNM, "g1") == f"{READS} g1"


def _dev(conn, name, role, status="up"):
    return pdb.upsert_device(conn, name=name, source="librenms", role=role, status=status)


def _cable_to_unmanaged(conn, *, sw_oper="up"):
    sw = _dev(conn, "sw1", "switch")
    pdb.upsert_interface(conn, device_id=sw, name="1/0/8", oper_status=sw_oper,
                         speed_bps=100_000_000)
    _dev(conn, UNM, "unmanaged-switch")
    pdb.upsert_link(conn, a_device="sw1", a_interface="1/0/8", b_device=UNM,
                    b_interface="?", source="fdb-uplink")


@pytest.fixture()
def settings(clean_env):
    return load_settings()


def test_slow_link_text_names_the_switch_and_keeps_the_key(conn, settings):
    _cable_to_unmanaged(conn)
    [it] = [i for i in attention.attention_items(conn, settings)[0]
            if i["rule"] == "slow-link"]
    assert it["text"] == f"sw1 1/0/8 ↔ {READS} runs at 100M"
    assert "?" not in it["text"]
    assert it["key"] == f"link:sw1:1/0/8:{UNM}:?"
    assert it["ports"] == [("sw1", "1/0/8"), (UNM, "?")]
    assert it["href"] == "/topology?focus=sw1"


def test_a_silence_made_on_the_old_scopes_still_covers_the_item(conn, settings):
    _cable_to_unmanaged(conn)
    [it] = [i for i in attention.attention_items(conn, settings)[0]
            if i["rule"] == "slow-link"]
    scopes = silences.scopes_for(it)
    assert ("key", f"link:sw1:1/0/8:{UNM}:?") in scopes
    assert ("port", f"{UNM}:?") in scopes
    assert ("device", UNM) in scopes
    for kind, scope in (("key", it["key"]), ("port", f"{UNM}:?"), ("device", UNM)):
        silences.add(conn, {"kind": kind, "scope": scope, "until": None,
                            "reason": None, "created_by": "t",
                            "created_at": pdb.now()})
    silences.apply(conn, [it], pdb.now())
    assert it["silenced"] is not None


def test_link_down_text_and_key(conn, settings):
    _cable_to_unmanaged(conn, sw_oper="down")
    items = [i for i in attention.attention_items(conn, settings)[0]
             if i["rule"] == "link-down"]
    for it in items:
        assert "?" not in it["text"] and "unmanaged@" not in it["text"]
        assert READS in it["text"]
        assert UNM in it["key"]


def test_drift_seen_at_names_the_switch_for_a_host_behind_it(conn):
    conn.execute("INSERT INTO ipam_addresses (ip, hostname, mac, state) "
                 "VALUES ('192.0.2.50', 'nas1', '02:00:5e:98:00:50', 'used')")
    pdb.upsert_endpoint(conn, mac="02:00:5e:98:00:60", source="opnsense",
                        ip="192.0.2.51", device=UNM, interface="?")
    report = drift_report(conn, type("S", (), {"ipam_url": None})())
    [e] = [e for e in report["undocumented"] + report["external"] if e["ip"] == "192.0.2.51"]
    assert e["seen_at"] == READS


def test_pages_say_where_the_unmanaged_switch_hangs(clean_env, tmp_path):
    import sqlite3
    from urllib.parse import quote

    from fastapi.testclient import TestClient

    from patchbay.web import app

    db_path = str(tmp_path / "test.db")
    clean_env.setenv("PATCHBAY_DB", db_path)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    pdb.init(c)
    _cable_to_unmanaged(c)
    c.commit()
    c.close()
    client = TestClient(app)
    page = client.get(f"/device/{quote(UNM, safe='')}")
    assert page.status_code == 200
    assert f"<title>{READS} " in page.text
    assert f"/ {READS}</nav>" in page.text
    assert f"{READS}</div>" in page.text
    cabled = page.text.split("<h2>Cabled to</h2>")[1].split("</table>")[0]
    assert READS in cabled and "?" not in cabled
    # the link to the device keeps the stored name
    assert f'href="/device/{quote(UNM, safe="/")}"' in client.get("/device/sw1").text
    # a host behind it: the snapshot's Endpoints row says where, with no "?"
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    pdb.upsert_endpoint(c, mac="02:00:5e:98:00:60", source="opnsense",
                        ip="192.0.2.51", device=UNM, interface="?")
    c.commit()
    c.close()
    from patchbay import snapshot
    from patchbay.config import load_settings as ls
    snap = snapshot.generate(ls())
    row = snap.split("192.0.2.51")[1].split("</tr>")[0]
    assert READS in row and "?" not in row and '<td class="mono">-</td>' in row


def test_held_text_and_mcp_labels(conn, settings):
    from patchbay import alerting

    item = {"rule": "link-down", "ports": [(UNM, "?")]}
    assert alerting.held_text(item, {UNM}) == f"held: {READS} is down"
    from patchbay import mcp_server as m
    assert m.unmanaged_label(UNM) == READS
    link = m.TopologyLink.model_fields
    assert "a_label" in link and "b_label" in link
    assert m.DeviceInfo.model_fields["label"].default is None


def test_a_far_end_without_a_page_is_no_link(clean_env, tmp_path):
    """Your own cable can end at a name that is no device; its page would
    be "Page not found". Another name for a device still leads to it."""
    import sqlite3

    from fastapi.testclient import TestClient

    from patchbay.web import app

    db_path = str(tmp_path / "test.db")
    clean_env.setenv("PATCHBAY_DB", db_path)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    pdb.init(c)
    for name in ("sw1", "sw2"):
        pdb.upsert_device(c, name=name, source="test", role="switch", status="up")
    c.execute("INSERT INTO aliases (alias, canonical) VALUES ('core', 'sw2'), "
              "('old', 'core'), ('gone', 'nas9')")
    for n, far in enumerate(("nas1", "gone", "old", "core", "sw2"), 1):
        pdb.upsert_link(c, a_device="sw1", a_interface=f"1/0/{n}", b_device=far,
                        b_interface="lan1", source="declared")
    c.commit()
    c.close()
    client = TestClient(app)
    page = client.get("/device/sw1").text
    cabled = page.split("<h2>Cabled to</h2>")[1].split("</table>")[0]
    for far in ("nas1", "gone"):
        assert far in cabled and f"/device/{far}" not in cabled
        assert client.get(f"/device/{far}").status_code == 404
    for far in ("old", "core", "sw2"):
        assert f'href="/device/{far}"' in cabled
        assert client.get(f"/device/{far}").status_code == 200
