"""Settings in sections (#447): each section's page, the old anchors that lead
to them, the search, the state on the overview's cards, and the forms that
come back to the right section."""

import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from patchbay import settings_nav as nav, settings_view as view
from tests.test_settings import (AWKWARD, client, path, put, settings_text,  # noqa: F401
                                 stored)
from tests.test_settings_page import HOSTILE

TEMPLATES = Path(__file__).resolve().parent.parent / "src/patchbay/templates"
SAME = {"Origin": "http://testserver"}


# --- the sections cover the page ---------------------------------------------

def test_every_setting_is_on_one_section():
    assert sorted(t for s in nav.SECTIONS for t in s.tables) == sorted(view.TABLES)
    assert sorted(g for s in nav.SECTIONS for g in s.groups) == sorted(a for a, _, _ in view.GROUPS)
    assert {s.group for s in nav.SECTIONS} == set(nav.GROUPS)
    assert len({s.slug for s in nav.SECTIONS}) == len(nav.SECTIONS)
    for name in (*view.TABLES, *view.SINGLES, *view.OWN_SECTIONS, "sources", "mcp_token",
                 "password"):
        assert nav.setting_section(name) is not None, name


@pytest.mark.parametrize("section", nav.SECTIONS, ids=lambda s: s.slug)
def test_each_section_has_its_page(path, client, section):
    put(path, AWKWARD)
    r = client.get(f"/settings/{section.slug}")
    assert r.status_code == 200
    body = r.text
    assert f"<h1>{section.title}</h1>" in body
    row = body.split('id="live-setnav"')[1].split("</nav>")[0]
    assert f'<a class="on" href="/settings/{section.slug}" aria-current="page"' in row
    assert row.count('aria-current="page"') == 1
    assert f">{section.short}" in row and f'title="{section.group}: {section.title}' in row
    for t in section.tables:
        assert f'<section class="set" id="{t}"' in body
    for g in section.groups:
        assert f'<section class="set" id="{g}"' in body
    # and nothing of another section
    others = [x for x in nav.SECTIONS if x is not section]
    for t in (t for x in others for t in x.tables):
        assert f'<section class="set" id="{t}"' not in body
    assert section.anchors[0] in re.findall(r' id="([^"]+)"', body)


def test_a_section_that_doesnt_exist(client):
    assert client.get("/settings/nothing").status_code == 404
    assert client.get("/settings/device", params={"name": "x"}).status_code == 200   # still JSON


def test_the_overview_has_a_card_for_each_section(path, client):
    put(path, {"cables": [{"from": "sw1:1", "to": "nas"}]})
    body = client.get("/settings").text
    cards = re.findall(r'<a class="card setcard" href="(/settings/[a-z]+)">', body)
    assert cards == [f"/settings/{s.slug}" for s in nav.SECTIONS]
    assert "1 entry" in body
    # no section's form is on the overview
    assert "<section class=\"set\"" not in body


# --- old links ---------------------------------------------------------------

OLD = {"sources": "/settings/sources", "devices": "/settings/devices",
       "neighbors": "/settings/devices#neighbors", "snmp_credentials": "/settings/snmp",
       "logins": "/settings/logins", "cables": "/settings/cables",
       "aliases": "/settings/cables#aliases", "internet": "/settings/internet",
       "vlan_filters": "/settings/vlans", "routed_order": "/settings/vlans#routed_order",
       "patch_panels": "/settings/panels", "polling": "/settings/polling",
       "updates": "/settings/polling#updates", "backups": "/settings/backups",
       "snapshots": "/settings/backups#snapshots",
       "alert-snapshots": "/settings/backups#alert-snapshots",
       "config-history": "/settings/backups#config-history", "access": "/settings/access",
       "mcp": "/settings/access#mcp", "file": "/settings/file", "export": "/settings/file#export",
       "changes": "/settings/file#changes",
       "live-poll_interval": "/settings/polling#live-poll_interval"}


def test_every_old_anchor_has_a_section():
    assert {a: nav.url(a) for a in OLD} == OLD
    moved = nav.redirects()
    for anchor, to in OLD.items():
        assert moved[anchor] == to
    # a setting's name goes to it
    assert nav.url("backup_keep") == "/settings/backups#live-backup_keep"
    assert nav.url("device_logins") == "/settings/logins"
    assert nav.url("device-core1") == "/settings/devices#device-core1"
    assert nav.url("not-an-anchor") == "/settings"


def test_an_old_anchor_lands_where_it_points(path, client):
    put(path, AWKWARD)
    for anchor, to in OLD.items():
        page, _, at = to.partition("#")
        assert f' id="{at or anchor}"' in client.get(page).text, anchor


def test_the_overview_sends_an_old_bookmark_on(client):
    body = client.get("/settings").text
    moved = json.loads(body.split('id="setmoved">')[1].split("</script>")[0])
    assert moved == nav.redirects()
    script = body.split('id="setmoved">')[1].split("</script>")[1]
    assert "location.replace(to)" in script and "location.hash" in script


def test_every_link_to_settings_names_a_section():
    for f in TEMPLATES.glob("*.html"):
        text = f.read_text(encoding="utf-8")
        assert 'href="/settings#' not in text, f.name
        for anchor in re.findall(r"settings_url\('([^']+)'\)", text):
            assert nav.url(anchor) != "/settings", (f.name, anchor)
    for f in Path(TEMPLATES.parent).glob("*.py"):
        assert not re.search(r'"/settings#', f.read_text(encoding="utf-8")), f.name


def test_a_link_with_the_old_query_goes_to_its_section(client):
    at = TestClient(client.app, follow_redirects=False)
    r = at.get("/settings?add=capacities&port.device=sw1")
    assert r.status_code == 303 and r.headers["location"] == \
        "/settings/internet?add=capacities&port.device=sw1"
    assert at.get("/settings?show=cables&entry=x").headers["location"] == \
        "/settings/cables?show=cables&entry=x"
    assert at.get("/settings?password=changed").headers["location"] == \
        "/settings/access?password=changed"
    # a section that doesn't have the setting sends the link on
    assert at.get("/settings/polling?add=aliases&name=x").headers["location"] == \
        "/settings/cables?add=aliases&name=x"
    assert at.get("/settings/cables?add=aliases&name=x").status_code == 200


# --- forms come back to their section -------------------------------------------

def test_the_forms_come_back_to_their_section():
    """Each POST's own test asserts where it goes: test_access (password),
    test_config_backup (logins), test_devices (SNMP credentials),
    test_neighbors (dismiss, restore), test_mcp_token (revoke), test_wizard.
    This one makes sure that no Location in web.py still names the single
    page."""
    import patchbay.web as web
    source = Path(web.__file__).read_text(encoding="utf-8")
    found = re.findall(r'"Location": ([^,}]+)', source)
    assert len(found) >= 6
    for where in found:
        assert "/settings#" not in where and "/settings?" not in where, where


def test_a_row_or_a_box_of_the_old_page_goes_to_its_section():
    for anchor, slug in (("device-core1", "devices"), ("neighbor-3", "devices"),
                         ("snmp-public", "snmp"), ("login-1", "logins"),
                         ("managed-monitor", "sources"), ("row-librenms", "sources"),
                         ("h-snmp", "snmp"), ("h-cables", "cables"), ("leftout", None),
                         ("row-0123abcd", None), ("", None)):
        s = nav.section_of(anchor)
        assert (s.slug if s else None) == slug, anchor
        assert nav.url(anchor) == (f"/settings/{slug}#{anchor}" if slug else "/settings"), anchor
    assert {p: s for p, s in nav.PREFIXES.items()} == {
        "device-": "devices", "neighbor-": "devices", "snmp-": "snmp", "login-": "logins",
        "managed-": "sources"}


def test_every_search_result_lands_on_an_element(path, client):
    put(path, AWKWARD)
    pages = {s.slug: client.get(f"/settings/{s.slug}").text for s in nav.SECTIONS}
    for e in nav.INDEX:
        assert f' id="{e.anchor}"' in pages[e.section.slug], e


# --- the search --------------------------------------------------------------

@pytest.mark.parametrize("section", nav.SECTIONS, ids=lambda s: s.slug)
def test_the_search_finds_a_setting_of_each_section(client, section):
    entry = next(e for e in nav.INDEX if e.section is section and e.title != section.title) \
        if any(e.section is section and e.title != section.title for e in nav.INDEX) \
        else next(e for e in nav.INDEX if e.section is section)
    word = max(re.findall(r"[A-Za-z]{4,}", entry.title), key=len)
    found = nav.search(word)
    assert entry.href in [r["href"] for r in found], (word, entry.title)
    body = client.get("/settings/search", params={"q": word}).text
    assert f'href="{entry.href}"' in body
    page, _, anchor = entry.href.partition("#")
    assert f' id="{anchor}"' in client.get(page).text


def test_the_search_reads_descriptions_and_every_word(client):
    # a word only in the help text of Daily backup at
    assert "/settings/backups#live-backup_at" in [r["href"] for r in nav.search("tried again")]
    # and the heading of a value's block, which its text doesn't repeat
    assert "/settings/polling#live-update_check" in [r["href"] for r in nav.search("updates")]
    assert nav.search("backup snapshot share") and all(
        "backup" in (r["entry"].title + r["entry"].text).lower() for r in nav.search("backup"))
    assert nav.search("") == [] and nav.search("   ") == []
    assert nav.search("zzzz-nothing") == []
    # the names come first
    first = nav.search("token")[0]["entry"]
    assert "token" in first.title.lower()


def test_the_results_page_works_without_a_script(client):
    body = client.get("/settings/search", params={"q": "backup"}).text
    assert re.search(r'<form class="setfind" method="get" action="/settings/search"', body)
    assert "<mark>" in body and 'href="/settings/backups#live-backup_schedule"' in body
    assert re.search(r"\d+ settings\s+match", body)
    assert "Nothing matches" in client.get("/settings/search", params={"q": "qqqq"}).text


def test_a_hostile_search_is_text(client):
    body = client.get("/settings/search", params={"q": HOSTILE + " x" * 500}).text
    assert "<img src=x" not in body and "&lt;img" in body
    assert len(nav._words("x " * 1000)) == nav.QUERY_MAX // 2


def test_the_page_carries_the_index_for_the_script(client):
    body = client.get("/settings/cables").text
    index = json.loads(body.split('id="setindex">')[1].split("</script>")[0])
    assert index == nav.index_for_page() and len(index) == len(nav.INDEX)
    assert {"s", "t", "d", "h"} == set(index[0])


# --- the state of each section ----------------------------------------------------

def test_each_section_says_how_it_stands(path, client, clean_env):
    put(path, {"cables": [{"from": "sw1:1", "to": "nas"}, {"from": "sw1:2", "to": "tv"}],
               "internet": [{"provider": "Fiber"}, {"provider": "Cable"}],
               "patch_panels": [{"name": "p", "size": 0, "pattern": r"\[(\d+)\]"}],
               "poll_interval": 120, "update_check": False})
    body = client.get("/settings").text
    for words in ("2 entries", "2 lines, 1 not on the map", "1 panel",
                  "every 2 minutes, no update check", "sign-in off", "no settings file",
                  "0 devices", "0 credentials", "0 logins"):
        assert words in body, words
    nav_part = client.get("/settings/cables").text.split('id="live-setnav"')[1].split("</nav>")[0]
    assert '<span class="tabn">' in nav_part              # the line that isn't on the map
    assert '<span aria-hidden="true">1</span>' in nav_part  # badges are problem counts (#541)


def test_a_page_that_cant_read_the_settings_has_no_state(client):
    assert nav.states({"readable": False}) == {}


def test_the_state_from_freshness_and_backups():
    base = {"readable": True, "sources": {"rows": [], "managed": [], "locked": {},
                                          "locked_webhooks": {}},
            "device_list": {"devices": [{"missing": False}, {"missing": True}],
                            "credentials": [{"needs": True, "saved": False}]},
            "neighbor_list": {"shown": [1, 2, 3]},
            "logins": {"rows": [], "engine": type("E", (), {"state": "off", "quiet": True})()},
            "tables": [], "groups": [], "conflicts": [],
            "signin": {"mode": "password"}, "mcp": {"exists": True, "env": False},
            "file": {"found": True, "changes": [], "errors": []}}
    got = nav.states({**base, "ages": {"librenms": 3, "unifi": 90, "vsphere": None},
                      "backups": {"tried": True, "ok": False, "mode": "on"}})
    assert got["sources"] == {"text": "1 of 3 polling well", "problems": 2, "tone": "warn"}
    assert got["devices"]["text"] == "2 devices, 1 not in the engine, 3 suggested"
    assert got["snmp"]["tone"] == "warn"
    assert got["backups"]["text"] == "last scheduled backup failed"
    assert got["access"]["text"] == "sign-in on, MCP token set"
    assert got["file"]["text"] == "the file matches"
    got = nav.states({**base, "ages": {"librenms": 3}, "backups": {"mode": "off"}})
    assert got["sources"]["tone"] == "ok" and got["backups"]["text"] == "scheduled backups off"


# --- the wizard still shares the partials --------------------------------------------

def test_no_second_copy_of_a_form():
    for form in ("_snmp_credential_form.html", "_device_add_form.html", "_login_form.html",
                 "_settings_sources.html", "_backups_status.html"):
        users = [f.name for f in TEMPLATES.glob("*.html") if form in f.read_text(encoding="utf-8")]
        assert "wizard.html" in users and any(u.startswith("_settings_") or u == "settings_section.html"
                                              for u in users), form
    # the add form only: rotate and remove post to longer paths (#415)
    for action in ("/settings/devices/credential\"", "/settings/devices/add", "/settings/logins\""):
        holders = [f.name for f in TEMPLATES.glob("*.html")
                   if f'action="{action}' in f.read_text(encoding="utf-8")]
        assert all(h.startswith("_") or h == "adopt.html" for h in holders), (action, holders)


def test_the_section_link_keeps_its_query_safe(client):
    """A shortcut's query reaches the section as it was, and the page reads it
    only through settings_view.asked."""
    r = client.get("/settings?" + "add=cables&from.device=" + "%3Cimg%20src%3Dx%3E")
    assert urlsplit(str(r.url)).path == "/settings/cables"
    assert "<img src=x>" not in r.text


def test_search_snippets_follow_how_patchbay_runs(monkeypatch):
    """The share setting's help names Compose or the Podman units (#521); the
    search index holds the text that fits the run, not the Compose one."""
    def share_text():
        return next(e.text for e in nav._index() if e.anchor == "live-snapshot_share")

    monkeypatch.setenv("container", "oci")
    assert "compose.yaml" in share_text() and "Send snapshots to a host folder" not in share_text()
    monkeypatch.setenv("container", "podman")
    assert "Send snapshots to a host folder" in share_text() and "compose.yaml" not in share_text()


# --- badges count problems only (#541) -----------------------------------------

def _ctx(**over):
    base = {"readable": True,
            "sources": {"rows": [], "managed": [], "locked": {}, "locked_webhooks": {}},
            "device_list": {"devices": [{"missing": False}], "credentials": []},
            "neighbor_list": {"shown": []},
            "logins": {"rows": [], "engine": type("E", (), {"state": "off", "quiet": True})()},
            "tables": [{"name": "internet", "rows": [{"cells": [{}]}]}], "groups": [],
            "conflicts": [], "signin": {"mode": "password"}, "mcp": {"exists": False, "env": False},
            "file": {"found": True, "changes": [], "errors": []},
            "backups": {"mode": "on"}, "ages": {"librenms": 3}}
    base.update(over)
    return base


def _problems(ctx):
    return {slug: st["problems"] for slug, st in nav.states(ctx).items()}


def test_no_section_badges_when_nothing_needs_attention():
    assert set(_problems(_ctx()).values()) == {0}


@pytest.mark.parametrize("slug, over, count", [
    ("sources", {"ages": {"a": 3, "b": 999, "c": None}}, 2),
    ("sources", {"sources": {"rows": [], "managed": [], "locked": {"x": 1}, "locked_webhooks": {}}}, 1),
    ("devices", {"device_list": {"devices": [{"missing": True}, {"missing": True}, {"missing": False}],
                                 "credentials": []}}, 2),
    ("snmp", {"device_list": {"devices": [], "credentials": [
        {"needs": True, "saved": False}, {"needs": True, "saved": True}]}}, 1),
    ("logins", {"logins": {"rows": [{"state": "saved"}, {"state": "none"}],
                           "engine": type("E", (), {"state": "off", "quiet": True})()}}, 1),
    ("cables", {"conflicts": [1, 2, 3]}, 3),
    ("internet", {"tables": [{"name": "internet", "rows": [
        {"cells": [{"warn": True}]}, {"cells": [{}]}]}]}, 1),
    ("backups", {"backups": {"tried": True, "ok": False, "mode": "on"}}, 1),
    ("file", {"file": {"found": True, "changes": [], "errors": ["bad", "worse"]}}, 2),
])
def test_a_section_badges_its_problems(slug, over, count):
    assert _problems(_ctx(**over))[slug] == count
    assert _problems(_ctx())[slug] == 0


def test_the_file_differing_is_not_a_problem():
    got = _problems(_ctx(file={"found": True, "changes": [1, 2], "errors": []}))
    assert got["file"] == 0


def test_the_nav_shows_only_problem_counts(path, client):
    put(path, {"cables": [{"from": "sw1:1", "to": "nas"}], "poll_interval": 120})
    nav_part = client.get("/settings/cables").text.split('id="live-setnav"')[1].split("</nav>")[0]
    assert 'class="tabn' not in nav_part and ">120 s<" not in nav_part
    put(path, {"internet": [{"provider": "Fiber"}, {"provider": "Cable"}]})
    nav_part = client.get("/settings/cables").text.split('id="live-setnav"')[1].split("</nav>")[0]
    assert len(re.findall(r'class="tabn"', nav_part)) == 1


def test_settings_is_one_row_of_tabs(client):
    """#586: no inner rail or Sections menu; Overview, the sections by short name, a divider
    between the groups, and the search at the row's right end, outside the scrolling tabs."""
    body = client.get("/settings/cables").text
    assert 'class="setnav"' not in body and 'id="setmenu"' not in body
    assert "setlink" not in body and "Sections menu" not in body
    bar = body.split('<div class="tabbar">')[1].split('<div class="settings">')[0]
    tabs = bar.split("</nav>")[0]
    names = re.findall(r'<a class="[^"]*" href="(/settings[^"]*)"[^>]*>([A-Za-z-]+)', tabs)
    assert names == [("/settings", "Overview"),
                     *((f"/settings/{s.slug}", s.short) for s in nav.SECTIONS)]
    assert tabs.count('class="sep"') == len(nav.GROUPS)
    assert bar.index('class="tabs"') < bar.index('class="setfind"')
    assert 'class="setfind"' not in tabs
    assert 'id="setfind-q"' in bar.split("</nav>")[1]


def test_the_short_names_are_short_and_distinct():
    shorts = [s.short for s in nav.SECTIONS]
    assert all(shorts) and len(set(shorts)) == len(shorts)
    assert shorts == ["Sources", "Devices", "SNMP", "Logins", "Cables", "Internet", "VLANs",
                      "Panels", "Polling", "Statistics", "Backups", "Sign-in", "File"]


def test_overview_and_search_mark_their_tab(client):
    row = client.get("/settings").text.split('id="live-setnav"')[1].split("</nav>")[0]
    assert re.search(r'<a class="on" href="/settings"\s+aria-current="page"', row)
    row = client.get("/settings/search", params={"q": "backup"}).text.split('id="live-setnav"')[1].split("</nav>")[0]
    assert 'aria-current' not in row and 'class="on"' not in row


# --- the export download (#541) -----------------------------------------------------

def test_the_download_is_the_preview(path, client):
    import html
    put(path, {"cables": [{"from": "sw1:1", "to": "nas"}], "poll_interval": 120})
    r = client.get("/settings/export/settings.toml")
    assert r.status_code == 200
    assert r.headers["content-disposition"] == 'attachment; filename="settings.toml"'
    assert r.headers["cache-control"] == "no-store"
    page = client.get("/settings/file").text
    preview = page.split('id="export-text"')[1].split(">", 1)[1].split("</pre>")[0]
    assert html.unescape(preview) == r.text and "poll_interval = 120" in r.text
    assert 'href="/settings/export/settings.toml"' in page and "Download settings.toml" in page
    assert client.post("/settings/export/settings.toml", headers=SAME).status_code == 405


def test_the_download_needs_sign_in(path, client, clean_env):
    put(path, {"poll_interval": 120})
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD", "test-password")
    r = TestClient(client.app, follow_redirects=False).get("/settings/export/settings.toml")
    assert r.status_code == 303 and "poll_interval" not in r.text


def test_only_the_settings_frame_has_the_full_width_content(client):
    """#586: the shared Settings styles keep the reading cap; the tab frame lifts it."""
    from pathlib import Path
    tpl = Path(nav.__file__).parent / "templates"
    # the pages that share the styles (wizard, adopt, switch, ...) keep the cap
    assert ".settings { max-width: 940px; }" in (tpl / "_settings_style.html").read_text()
    assert "max-width: none" not in (tpl / "_settings_style.html").read_text()
    frame = client.get("/settings/cables").text
    assert ".setframe .settings { max-width: none; }" in frame
