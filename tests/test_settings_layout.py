"""Settings layout fixes (#539): what the markup carries so that the page fits
a narrow screen, and the words of the boxes that the audit found missing."""

import re

from tests.test_managed import add_before_the_stack, link  # noqa: F401
from tests.test_devices import V2C, engine, form_credential, signed_in  # noqa: F401
from tests.test_mcp_token import _create
from tests.test_settings import add_cable, client, path, stored  # noqa: F401
from tests.test_sources import opened  # noqa: F401


def cells(html, table_class):
    """Each <td> of each row of the tables with this class, but the actions' cell."""
    out = []
    for table in re.findall(rf'<table class="{table_class}[^"]*".*?</table>', html, re.S):
        for tag in re.findall(r"<td\b[^>]*>", table):
            if 'class="acts"' not in tag and "edrow" not in tag and "colspan" not in tag:
                out.append(tag)
    return out


def test_every_cell_of_a_table_of_entries_says_what_it_holds(client):
    add_cable(client, "core1:1/0/3", "hyp1")
    tags = cells(client.get("/settings/cables").text, "rows cols")
    assert tags and all("data-l=" in t for t in tags), tags
    assert 'data-l="From"' in tags[0] and any('data-l="Note"' in t for t in tags)


def test_the_cells_of_the_other_tables_say_what_they_hold(client, link, opened):  # noqa: F811
    link()
    for page, klass in (("sources", "rows managed"), ("devices", "rows"), ("snmp", "rows")):
        html = client.get(f"/settings/{page}").text
        tags = cells(html, klass)
        assert all("data-l=" in t for t in tags), (page, tags)


def test_a_chip_holds_a_short_name_and_the_rest_is_beside_it(client, link, opened):  # noqa: F811
    link()
    add_before_the_stack(client, "librenms", address="https://librenms.example.net",
                         token="FAKE-typed-token")
    html = client.get("/settings/sources").text
    chip = re.search(r'<span class="tag warn">([^<]*)</span>', html)
    assert chip and chip.group(1) == "not used"
    assert "a LibreNMS source below takes its place" in html


def test_a_librenms_source_that_replaces_the_stacks_engine_is_named_on_devices_and_snmp(
        client, link, opened):  # noqa: F811
    link()
    add_before_the_stack(client, "librenms", address="https://librenms.example.net",
                         token="FAKE-typed-token")
    for page in ("devices", "snmp"):
        html = client.get(f"/settings/{page}").text
        assert "your LibreNMS source replaces the stack&#39;s monitoring engine" in html, page
        assert "the stack doesn&#39;t run your monitoring engine" not in html, page


def test_snmp_without_a_stack_engine_says_why_it_has_no_actions(client):
    html = client.get("/settings/snmp").text
    assert "Read-only: the stack doesn&#39;t run your monitoring engine" in html


def test_the_snmp_form_marks_the_fields_for_each_version_and_level(signed_in, engine):
    html = signed_in.get("/settings/snmp").text
    assert 'class="devform snmpform edbox"' in html
    form = html.split('class="devform snmpform edbox"')[1].split("</form>")[0]
    assert re.search(r'class="in only-v2">Community', form)
    assert 'class="ins only-v3">' in form and "need-auth" in form and "need-priv" in form
    assert '<option value="v3">v3</option>' in form


def test_the_form_that_adds_a_device_has_no_placeholder_that_looks_like_a_device(signed_in, engine):
    form_credential(signed_in, V2C)
    html = signed_in.get("/settings/devices").text
    assert 'placeholder="core1.example.net"' not in html
    assert 'placeholder="e.g. new-switch.example.net"' in html


def test_revoking_the_token_asks_first(signed_in):
    _create(signed_in)
    html = signed_in.get("/settings/access").text
    form = re.search(r'<form[^>]*mcp-token/revoke[^>]*>', html).group(0)
    assert "return confirm(" in form and "Revoke the token?" in form


def test_the_password_commands_are_in_code_blocks(client):
    html = client.get("/settings/access").text
    assert "<pre>patchbay access set-password</pre>" in html
    assert "<pre>docker compose exec patchbay patchbay access set-password</pre>" in html


def test_the_lifetime_select_sizes_to_its_choices(signed_in):
    html = signed_in.get("/settings/access").text
    assert re.search(r'<label class="in fit">A sign-in lasts', html)


def test_the_conflict_box_says_below_not_on_settings(client, monkeypatch):
    from patchbay import web
    text = ("core1:1/0/3 is declared to hyp1, but is reported connected to edge1:e1/0/1 - the "
            "observation wins; change or delete the cable on Settings")
    real = web.templates.get_template("_settings_table.html")
    html = real.render(t={"name": "cables", "table": web.settings_view.TABLES["cables"],
                          "rows": [], "ordered": False, "blank": {}}, conflicts=[text],
                       editable=False)
    assert "change or delete the cable below" in html and "cable on Settings" not in html


def test_the_overview_pluralizes_one_disagreement():
    from patchbay import settings_nav
    state = settings_nav._cables({"conflicts": ["x"], "tables": [], "device_list": {}})
    assert "1 disagrees with the network" in state["text"]


def test_a_group_crumb_links_to_its_place_on_the_overview(client):
    html = client.get("/settings/cables").text
    assert 'href="/settings#group-your-network"' in html
    assert 'id="group-your-network"' in client.get("/settings").text


def test_the_overview_reserves_the_crumb_line(client):
    assert 'class="breadcrumb" aria-hidden="true"' in client.get("/settings").text


def test_the_hidden_label_resets_the_padding_that_scrolled_the_column(client):
    css = client.get("/settings").text
    rule = re.search(r"\.sr \{([^}]*)\}", css).group(1)
    for reset in ("padding: 0", "border: 0", "white-space: nowrap"):
        assert reset in rule


def test_the_empty_sources_table_says_where_the_sources_are_while_they_stay_in_the_env_file(client):
    html = client.get("/settings/sources").text
    assert "None yet." in html or "still reads its sources from your env file" in html
