"""Config parsing: malformed entries are skipped with warnings, never fatal.
The settings the database owns are in test_settings.py; here they come from
the environment, as on a first start."""

from patchbay.config import load_settings


def test_declarations_parse(clean_env):
    clean_env.setenv("PATCHBAY_LINKS", "sw1:1/0/1=host-a:eth0,sw1:1/0/2=tv")
    clean_env.setenv("PATCHBAY_CAPACITY", "sw1:1/0/16=3G,sw1:1/0/17=500M")
    clean_env.setenv("PATCHBAY_VLAN_FILTER", "sw1:1/0/11=1+24+73")
    clean_env.setenv("PATCHBAY_PANELS", r"Basement Panel:12=\[(\d+)\]")
    s = load_settings()
    assert s.links == [("sw1", "1/0/1", "host-a", "eth0"), ("sw1", "1/0/2", "tv", "?")]
    assert s.capacities == {("sw1", "1/0/16"): 3_000_000_000,
                            ("sw1", "1/0/17"): 500_000_000}
    assert s.vlan_filters == {("sw1", "1/0/11"): {1, 24, 73}}
    assert s.panels == [("Basement Panel", 12, r"\[(\d+)\]")]
    assert s.parse_warnings == ()


def test_malformed_entries_warn_not_crash(clean_env):
    # the colon-in-value-only case used to raise and kill every page
    clean_env.setenv("PATCHBAY_VLAN_FILTER", "sw1=1:24")
    clean_env.setenv("PATCHBAY_CAPACITY", "noport=3G,x:y=.G")
    clean_env.setenv("PATCHBAY_LINKS", "no-equals-here")
    s = load_settings()
    assert s.vlan_filters == {} and s.capacities == {} and s.links == []
    assert len(s.parse_warnings) == 4
    assert any("PATCHBAY_VLAN_FILTER" in w for w in s.parse_warnings)


def test_before_the_first_start_ops_values_fill_env_silence(clean_env, tmp_path):
    # what 0.29 and earlier stored from Ops, under what the env file sets
    import sqlite3

    from patchbay import db as pdb

    path = str(tmp_path / "test.db")
    c = sqlite3.connect(path)
    pdb.init(c)
    c.execute("INSERT INTO app_state (key, value) VALUES ('cfg:PATCHBAY_CAPACITY', "
              "'sw1:1/0/16=2.5G')")
    c.execute("INSERT INTO app_state (key, value) VALUES ('cfg:PATCHBAY_WAN_NAME', 'isp')")
    c.commit(); c.close()

    clean_env.setenv("PATCHBAY_WAN_NAME", "internet")  # env wins this one
    s = load_settings()
    assert s.capacities == {("sw1", "1/0/16"): 2_500_000_000}
    assert s.wan_name == "internet"
    assert s.configured == {"capacities", "internet"}


def test_auth_and_tls_defaults(clean_env):
    s = load_settings()
    assert s.auth_mode == "none" and s.tls_mode == "off"
    assert s.session_hours == 30 * 24 and s.session_hours_from == "default"   # #531


def test_an_unreadable_database_is_not_an_empty_one(clean_env, monkeypatch):
    from patchbay import config as cfg

    def boom(*a, **k):
        raise cfg.DeclarationReadError("database is locked")

    monkeypatch.setattr(cfg, "stored_settings", boom)
    clean_env.setenv("PATCHBAY_LINKS", "sw1:p1=nas:lan1")
    s = cfg.load_settings()
    assert s.declarations_readable is False
    assert s.links == []        # the env line may be one nothing has used for years
    assert (s.snapshot_keep, s.config_keep, s.alert_snapshot_keep) == (None, None, None)
    assert cfg.UNREADABLE in s.parse_warnings


def test_single_wan_needs_no_list_syntax(clean_env):
    clean_env.setenv("PATCHBAY_WAN_NAME", "Fiber")
    clean_env.setenv("PATCHBAY_WAN_PORT", "sw1:1/0/16")
    s = load_settings()
    assert s.wan_names == ("Fiber",) and s.wan_ports == (("sw1", "1/0/16"),)
    assert s.wan_pairing == (0,)
    assert s.wan_name == "Fiber" and s.wan_port == ("sw1", "1/0/16")
    assert s.parse_warnings == ()


def test_one_provider_over_several_ports(clean_env):
    # redundant circuits from one ISP: one cloud, two cables
    clean_env.setenv("PATCHBAY_WAN_NAME", "Fiber")
    clean_env.setenv("PATCHBAY_WAN_PORT", "sw1:1/0/16,sw1:1/0/17")
    s = load_settings()
    assert s.wan_names == ("Fiber",)
    assert s.wan_pairing == (0, 0)  # both ports land on the one provider
    assert s.parse_warnings == ()


def test_several_providers_pair_in_order(clean_env):
    clean_env.setenv("PATCHBAY_WAN_NAME", "Fiber,Cable")
    clean_env.setenv("PATCHBAY_WAN_PORT", "sw1:1/0/16,sw1:1/0/17,sw1:1/0/18")
    s = load_settings()
    assert s.wan_names == ("Fiber", "Cable")
    # the leftover third port joins the last provider named
    assert s.wan_pairing == (0, 1, 1)


def test_more_providers_than_ports_warns_and_drops(clean_env):
    clean_env.setenv("PATCHBAY_WAN_NAME", "Fiber,Cable,Starlink")
    clean_env.setenv("PATCHBAY_WAN_PORT", "sw1:1/0/16")
    s = load_settings()
    assert s.wan_names == ("Fiber",)      # only the one that can be placed
    assert any("Cable, Starlink" in w for w in s.parse_warnings)


def test_wan_defaults_and_malformed_port(clean_env):
    clean_env.setenv("PATCHBAY_WAN_PORT", "no-colon-here")
    s = load_settings()
    assert s.wan_names == ("internet",) and s.wan_ports == ()
    assert s.wan_port is None
    assert any("PATCHBAY_WAN_PORT" in w for w in s.parse_warnings)


def test_unmanaged_legacy_format(clean_env):
    # "dev:iface" without a label produces (None, dev, iface) tuples
    clean_env.setenv("PATCHBAY_UNMANAGED", "core1:1/0/12,edge1:ethernet1/1/5")
    s = load_settings()
    assert s.unmanaged == [(None, "core1", "1/0/12"), (None, "edge1", "ethernet1/1/5")]
    assert s.parse_warnings == ()


def test_unmanaged_label_format(clean_env):
    # "label=dev:iface" form carries the custom label through
    clean_env.setenv("PATCHBAY_UNMANAGED", "k8s-switch=core1:1/0/8,basement-switch=sw1:e1/1/5")
    s = load_settings()
    assert s.unmanaged == [("k8s-switch", "core1", "1/0/8"),
                           ("basement-switch", "sw1", "e1/1/5")]
    assert s.parse_warnings == ()


def test_unmanaged_mixed_and_malformed(clean_env):
    # legacy and labeled entries can coexist; a spec with no colon is skipped
    clean_env.setenv("PATCHBAY_UNMANAGED", "core1:1/0/8,k8s=sw1:e1/5,badentry")
    s = load_settings()
    assert s.unmanaged == [(None, "core1", "1/0/8"), ("k8s", "sw1", "e1/5")]
    assert len(s.parse_warnings) == 1
    assert "PATCHBAY_UNMANAGED" in s.parse_warnings[0]


def test_snapshot_at_validates_hhmm(clean_env):
    from patchbay.config import load_settings

    clean_env.setenv("PATCHBAY_SNAPSHOT_AT", "03:30")
    assert load_settings().snapshot_at == "03:30"
    clean_env.setenv("PATCHBAY_SNAPSHOT_AT", "quarter past three")
    s = load_settings()
    assert s.snapshot_at is None
    assert any("PATCHBAY_SNAPSHOT_AT" in w for w in s.parse_warnings)


def test_poll_interval(clean_env):
    from patchbay.config import POLL_INTERVAL_DEFAULT, load_settings

    assert load_settings().poll_interval == POLL_INTERVAL_DEFAULT == 300
    clean_env.setenv("PATCHBAY_POLL_INTERVAL", "45")
    assert load_settings().poll_interval == 45
    for bad in ("soon", "0", "-5", "nan", "inf"):
        clean_env.setenv("PATCHBAY_POLL_INTERVAL", bad)
        s = load_settings()
        assert s.poll_interval == 300, bad
        assert any(w.startswith("PATCHBAY_POLL_INTERVAL:") for w in s.parse_warnings), bad


def test_poll_interval_reads_the_env_file_without_loading_it(clean_env, tmp_path):
    import os

    from patchbay.config import environment, read_poll_interval

    env_file = tmp_path / ".env"
    env_file.write_text("PATCHBAY_POLL_INTERVAL=90\nLIBRENMS_TOKEN=t0ken\n")
    clean_env.setenv("PATCHBAY_ENV", str(env_file))
    assert read_poll_interval(environment()) == 90
    assert "LIBRENMS_TOKEN" not in os.environ           # a child poll re-reads the file
    clean_env.setenv("PATCHBAY_POLL_INTERVAL", "")      # compose passes unset as empty
    assert read_poll_interval(environment()) == 90
    clean_env.setenv("PATCHBAY_POLL_INTERVAL", "120")   # the environment wins
    assert read_poll_interval(environment()) == 120


def test_poll_interval_is_capped_at_a_day(clean_env):
    clean_env.setenv("PATCHBAY_POLL_INTERVAL", "86400")
    s = load_settings()
    assert s.poll_interval == 86400 and not s.parse_warnings
    for huge in ("86401", "1e30"):
        clean_env.setenv("PATCHBAY_POLL_INTERVAL", huge)
        s = load_settings()
        assert s.poll_interval == 86400
        assert any("over a day" in w for w in s.parse_warnings)


def test_vlan_filter_accepts_ranges_and_rejects_bad_terms(clean_env):
    clean_env.setenv("PATCHBAY_VLAN_FILTER",
                     "sw1:p1=1+10-12,sw1:p2=1-10x,sw1:p3=0-5,sw1:p4=abc")
    s = load_settings()
    assert s.vlan_filters == {("sw1", "p1"): {1, 10, 11, 12}}
    assert sum("PATCHBAY_VLAN_FILTER" in w for w in s.parse_warnings) == 3


def test_identity_alias_is_rejected(clean_env):
    clean_env.setenv("PATCHBAY_ALIASES", "fw1=fw1,bmc1=hyp1")
    s = load_settings()
    assert s.aliases == {"bmc1": "hyp1"}
    assert any("PATCHBAY_ALIASES" in w and "fw1=fw1" in w for w in s.parse_warnings)
