"""The pages' words (#622): names, not stored values."""
from patchbay import silences
from patchbay.attention import CATEGORIES
from patchbay.words import counted, role_label


def test_counted_and_role_labels():
    assert [counted(1, "port"), counted(0, "port")] == ["1 port", "0 ports"]
    assert counted(2, "switch", "switches") == "2 switches"
    assert role_label("ap") == "access point" and role_label(None) == "unknown role"


def test_a_silence_reads_by_name_and_stores_the_key():
    row = silences.parse({"kind": "category", "scope": "Links"}, now=0, created_by="op",
                         categories=set(CATEGORIES), labels=CATEGORIES)
    assert row["scope"] == "link"
    assert silences.label(row, {}, CATEGORIES) == "category links"
    assert silences.describe(row) == "category link"       # history and MCP
    by_key = {"kind": "key", "scope": "ipam:conflicts"}
    assert silences.label(by_key, {"ipam:conflicts": "2 IPAM conflicts"}, CATEGORIES) \
        == "alert: 2 IPAM conflicts"
    assert silences.shown_detail("alert ipam:conflicts: known", "ipam:conflicts",
                                 CATEGORIES) == "this alert: known"
