"""One pattern on every Settings section (#542): the Last poll cell of a data
source, the default tag on a single value, the section that says its title
once, the pill that opens each add form, a login's Edit, Sign out everywhere
in its own card, and sentence-case buttons."""

import html
import json
import re

import pytest

from patchbay import db as pdb, settings_nav as nav, sources
from patchbay.config import environment
from tests.test_settings import client, path, put, start  # noqa: F401
from tests.test_sources import ENV, LIBRENMS, TOKEN, env, opened  # noqa: F401


def cells(html: str, label: str) -> list[str]:
    """The text of each cell of a table column, tags and runs of space gone."""
    return [" ".join(re.sub(r"<[^>]+>", " ", m).split())
            for m in re.findall(rf'data-l="{label}">(.*?)</td>', html, re.S)]


def record(path, lines, ok=()):
    with pdb.connect(path) as c:
        pdb.init(c)
        for name, ago in ok:
            pdb.record_source_success(c, name, pdb.now() - ago - 30, pdb.now() - ago)
        pdb.set_state(c, "last_poll", json.dumps({"ts": pdb.now(), "lines": lines}))


# --- Last poll ------------------------------------------------------------------------

def test_a_source_that_polled_says_ok_and_how_long_ago(opened, client, clean_env):
    env(clean_env, LIBRENMS)
    start(opened)
    record(opened, ["[ok]   librenms: 3 devices"], ok=[("librenms", 180)])
    page = client.get("/settings/sources").text
    assert cells(page, "Last poll") == ["ok 3 min ago"]
    assert nav.states({"readable": True, "sources": {"failed": []}, "ages": {"librenms": 3},
                       **_rest()})["sources"]["text"] == "1 of 1 polling well"


def test_a_source_that_failed_says_what_and_links_to_ops(opened, client, clean_env):
    env(clean_env, {**LIBRENMS, "UNIFI_URL": ENV["UNIFI_URL"], "UNIFI_USER": "viewer",
                    "UNIFI_PASS": TOKEN})
    start(opened)
    # the line holds the credential, as a bug in a collector's message could make it
    record(opened, ["[ok]   librenms: 3 devices", f"[fail] unifi: 401 for {TOKEN} at the door"],
           ok=[("librenms", 60), ("unifi", 7200)])
    page = client.get("/settings/sources").text
    assert cells(page, "Last poll") == [
        "ok 1 min ago", "failed 401 for ••• at the door Ops"]
    assert TOKEN not in page
    assert 'href="/ops?tab=collect#lastpoll"' in page


def test_a_failed_poll_is_not_polling_well_whatever_the_age():
    state = nav.states({"readable": True, "sources": {"failed": ["unifi"], "rows": [],
                                                      "managed": [], "locked": {},
                                                      "locked_webhooks": {}},
                        "ages": {"librenms": 1, "unifi": 1}, **_rest()})["sources"]
    assert state == {"text": "1 of 2 polling well", "problems": 1, "tone": "warn"}


def test_a_source_never_polled_says_so(opened, client, clean_env):
    env(clean_env, LIBRENMS)
    start(opened)
    assert cells(client.get("/settings/sources").text, "Last poll") == ["never polled"]


def test_an_error_is_cut_short_and_never_empty(opened, client, clean_env):
    env(clean_env, LIBRENMS)
    start(opened)
    record(opened, [f"[fail] librenms: {'long ' * 100}"])
    got = cells(client.get("/settings/sources").text, "Last poll")[0]
    assert got.startswith("failed long long") and "…" in got and len(got) < 220


def _rest():
    return {"device_list": {"devices": [], "credentials": []}, "neighbor_list": {"shown": []},
            "logins": {"rows": [], "engine": type("E", (), {"state": "off", "quiet": True})()},
            "tables": [], "groups": [], "conflicts": [], "signin": {"mode": "password"},
            "mcp": {"exists": False, "env": False}, "file": {"found": False, "errors": []}}


# --- single values ---------------------------------------------------------------------

def test_a_value_in_use_shows_with_a_default_tag(client):
    page = client.get("/settings/polling").text
    form = page.split('id="live-poll_interval"')[1].split("</form>")[0]
    assert 'value="300"' in form and 'placeholder=' not in form
    assert re.search(r'<span class="tag[^"]*"[^>]*>default</span>', form)
    assert "Use the default" not in form


def test_a_time_shows_its_default_time(client):
    form = client.get("/settings/backups").text.split('id="live-backup_at"')[1].split("</form>")[0]
    assert 'type="time"' in form and 'value="03:00"' in form and ">default</span>" in form
    other = client.get("/settings/backups").text.split('id="live-snapshot_at"')[1].split("</form>")[0]
    assert 'value=""' in other and "default: no daily snapshot" in other


def test_a_stored_value_has_no_default_tag(client, path):
    start(path)
    assert client.post("/settings/value", json={"setting": "poll_interval", "id": _vid(client),
                                                 "inputs": {"value": "120"}}).status_code == 200
    form = client.get("/settings/polling").text.split('id="live-poll_interval"')[1].split("</form>")[0]
    assert 'value="120"' in form and ">default</span>" not in form
    assert "Use the default (300 seconds)" in " ".join(form.split())


def _vid(client):
    page = client.get("/settings/polling").text.split('id="live-poll_interval"')[1]
    return re.search(r'data-id="([^"]*)"', page).group(1)


def test_a_checkbox_says_what_it_does(client):
    page = client.get("/settings/polling").text + client.get("/settings/backups").text
    assert "> On</label>" not in page
    for words in ("Collect discard rates", "Check for new releases", "Back up every day",
                  "Copy snapshots to the share", "Snapshot when an alert turns critical"):
        assert f"> {words}</label>" in page


def test_help_is_short_and_links_to_the_docs(client):
    page = client.get("/settings/polling").text
    assert page.count("More in the docs") >= 3
    assert "blob/main/docs/deployment.md#keep-monitoring-through-a-dns-outage" in page


# --- one card, one title -------------------------------------------------------------------

@pytest.mark.parametrize("slug", ["sources", "snmp", "logins", "panels"])
def test_a_section_with_one_card_says_its_title_once(client, slug):
    page = client.get(f"/settings/{slug}").text
    section = nav.BY_SLUG[slug]
    assert re.search(r'<h3 id="h-[a-z_]+" class="sr">', page)       # read aloud, not drawn
    assert html.escape(section.description, quote=False).replace("'", "&#39;") in page


def test_a_section_with_several_cards_keeps_each_title(client):
    page = client.get("/settings/polling").text
    assert 'id="h-polling">Polling</h3>' in page and 'id="h-updates">Updates</h3>' in page


def test_sign_out_everywhere_has_a_card_and_an_outlined_danger_button(clean_env, path):
    from fastapi.testclient import TestClient
    from patchbay import auth, web
    from patchbay.config import load_settings
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password("pw"))
    with TestClient(web.app, follow_redirects=False) as c:
        c.cookies.set(auth.SESSION_COOKIE, auth.session_token(load_settings(), "operator"))
        page = c.get("/settings/access").text
    card = page.split('<section class="set" id="signout"')[1].split("</section>")[0]
    assert '<button type="submit" class="go danger">Sign out everywhere</button>' in card
    assert "<h4>" not in card and "lk del" not in card


def test_the_sign_out_card_has_no_button_while_sign_in_is_off(client):
    card = client.get("/settings/access").text.split('id="signout"')[1].split("</section>")[0]
    assert "no sign-in to end" in card and "<button" not in card


# --- the backups card ----------------------------------------------------------------------

def test_download_a_backup_is_at_the_top_of_the_card(clean_env, path):
    from fastapi.testclient import TestClient
    from patchbay import auth, web
    from patchbay.config import load_settings
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password("pw"))
    with TestClient(web.app, follow_redirects=False) as c:
        c.cookies.set(auth.SESSION_COOKIE, auth.session_token(load_settings(), "operator"))
        card = c.get("/settings/backups").text.split('id="h-backups">Backups</h3>')[1]
    card = card.split("</section>")[0]
    assert card.index("Download a backup") < card.index('data-setting="backup_schedule"')
    assert card.count("Download a backup") == 1


# --- sentence case ---------------------------------------------------------------------------

def test_buttons_on_ops_and_alerts_are_sentence_case(client, path):
    start(path)
    ops = client.get("/ops?tab=collect").text
    assert ">Poll all sources<" in ops and ">Rediscover (LibreNMS)<" in ops
    alerts = client.get("/alerts?tab=silences").text + client.get("/alerts?tab=transports").text
    for old in (">add<", ">save<", ">delete<", ">remove<", ">end now<", "<summary>add a"):
        assert old not in alerts
    assert "Add a silence" in alerts and "Add a transport" in alerts
