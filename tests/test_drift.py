"""Drift's choice of who holds an address (#198): per-source address
sightings, ranked lease > static > arp > client among current ones, so a
Wi-Fi bridge that translates MACs neither steals the addresses behind it
nor loses its own. And the hostname drift compares (#205): the one the
device reported over DHCP with those sightings, never a controller's
alias, a reverse-DNS name, or a name IPAM lent."""

from __future__ import annotations

import httpx
import pytest

from patchbay import db
from patchbay.attention import drift_report
from patchbay.normalize import ENDPOINT_TTL, normalize

SETTINGS = type("S", (), {"ipam_url": None})()

BRIDGE = "02:00:5e:98:00:0a"          # a Wi-Fi client bridging a speaker mesh
PLAYERS = {"192.0.2.36": "02:00:5e:98:00:0b",
           "192.0.2.37": "02:00:5e:98:00:0c",
           "192.0.2.38": "02:00:5e:98:00:0d"}
BRIDGE_IP = "192.0.2.23"              # the bridge's own lease


class _Clock:
    """db.now() under the test's control: one poll is a few seconds."""
    def __init__(self, t: float = 1_700_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture()
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(db, "now", c)
    return c


class _Resp:
    status_code = 200
    text = ""

    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


def _ons_client(arp: list[dict], leases: list[dict]):
    class C:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False

        def get(self, url, **kw):
            if "get_arp" in url:
                return _Resp(arp)
            if "searchLease" in url:
                return _Resp({"rows": leases})
            if "overview" in url:
                return _Resp([])
            if "gateway" in url:
                return _Resp({"items": []})
            if "get_routes" in url:
                return _Resp([])
            return _Resp(None)
    return C


def _unifi_client(clients: list[dict]):
    class C:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False

        def post(self, url, **kw):
            return _Resp({"data": [], "meta": {"rc": "ok"}})

        def get(self, url, **kw):
            if "stat/sta" in url:
                return _Resp({"data": clients})
            return _Resp({"data": []})
    return C


def _poll(conn, clean_env, monkeypatch, clock, *, arp, leases, clients):
    """One poll: the firewall's ARP and leases, then, a second later, the
    wireless controller, as cmd_poll runs them."""
    from patchbay.collectors.opnsense import OpnsenseCollector
    from patchbay.collectors.unifi import UnifiCollector
    from patchbay.config import load_settings
    clean_env.setenv("OPNSENSE_HOST", "https://fw1.example.net")
    clean_env.setenv("OPNSENSE_API_KEY", "k")
    clean_env.setenv("OPNSENSE_API_SECRET", "s")
    clean_env.setenv("UNIFI_URL", "https://unifi.example.net:8443")
    clean_env.setenv("UNIFI_USER", "viewer")
    clean_env.setenv("UNIFI_PASS", "secret")
    settings = load_settings()
    monkeypatch.setattr(httpx, "Client", _ons_client(arp, leases))
    OpnsenseCollector().collect(settings, conn)
    clock.t += 1
    monkeypatch.setattr(httpx, "Client", _unifi_client(clients))
    UnifiCollector().collect(settings, conn)


def _bridge_poll(snooped: str):
    """The bridged mesh: ARP shows the bridge's MAC for its own address and
    every player's; each lease carries the holder's own MAC; the controller
    reports the bridge at whichever player address it snooped last."""
    arp = [{"mac": BRIDGE, "ip": ip} for ip in (BRIDGE_IP, *PLAYERS)]
    leases = [{"mac": BRIDGE, "address": BRIDGE_IP, "hostname": "bridge"}] + [
        {"mac": mac, "address": ip, "hostname": f"player-{ip.rsplit('.', 1)[1]}"}
        for ip, mac in PLAYERS.items()]
    clients = [{"mac": BRIDGE, "ip": snooped, "hostname": "bridge"}]
    return {"arp": arp, "leases": leases, "clients": clients}


def _document_the_mesh(conn):
    rows = [(BRIDGE_IP, "bridge", BRIDGE)] + [
        (ip, f"player-{ip.rsplit('.', 1)[1]}", mac) for ip, mac in PLAYERS.items()]
    conn.executemany(
        "INSERT INTO ipam_addresses (ip, hostname, mac, state) "
        "VALUES (?, ?, ?, 'used')", rows)


def test_a_lease_outranks_a_bridges_snooped_client_address(
        conn, clean_env, monkeypatch, clock):
    """#198, symptom 1: the controller reports the bridge at a player's
    address a second after the player's own lease was read. The lease
    holder is the address's holder; drift reports no MAC conflict there."""
    _document_the_mesh(conn)
    _poll(conn, clean_env, monkeypatch, clock, **_bridge_poll("192.0.2.37"))
    report = drift_report(conn, SETTINGS)
    assert report["conflicts"] == []
    assert report["in_sync"] == 4


def test_a_bridges_own_leased_address_stays_observed(
        conn, clean_env, monkeypatch, clock):
    """#198, symptom 2: the bridge's one endpoint row follows the snooped
    address, but its own lease still places it at its address, so drift
    doesn't list that address as documented but unseen."""
    _document_the_mesh(conn)
    _poll(conn, clean_env, monkeypatch, clock, **_bridge_poll("192.0.2.36"))
    report = drift_report(conn, SETTINGS)
    assert BRIDGE_IP not in {a["ip"] for a in report["unseen"]}
    # the controller's next snoop moves the bridge's row again; same answer
    clock.t += 300
    _poll(conn, clean_env, monkeypatch, clock, **_bridge_poll("192.0.2.38"))
    report = drift_report(conn, SETTINGS)
    assert report["conflicts"] == [] and report["unseen"] == []
    assert report["in_sync"] == 4


def _see(conn, clock, kind, mac, ip, *, source="test", at=None, hostname=None):
    t, clock.t = clock.t, (clock.t if at is None else at)
    db.save_sightings(conn, source=source, kind=kind, rows=[(mac, ip, hostname)])
    clock.t = t


def test_sightings_rank_lease_then_arp_then_client(conn, clock):
    """Among current sightings of one address the kind decides, not which
    source wrote a second later: a lease, then an ARP entry, then a
    wireless controller's client address."""
    ip = "192.0.2.50"
    conn.execute("INSERT INTO ipam_addresses (ip, mac, state) "
                 "VALUES (?, '02:00:5e:98:01:01', 'used')", (ip,))
    t = clock.t
    _see(conn, clock, "lease", "02:00:5e:98:01:01", ip, at=t)
    _see(conn, clock, "arp", "02:00:5e:98:01:02", ip, at=t + 30)
    _see(conn, clock, "client", "02:00:5e:98:01:03", ip, at=t + 60)

    def live_mac():
        conflicts = [c for c in drift_report(conn, SETTINGS)["conflicts"]
                     if c["kind"] == "mac"]
        return conflicts[0]["live"] if conflicts else "02:00:5e:98:01:01"

    assert live_mac() == "02:00:5e:98:01:01"
    conn.execute("DELETE FROM address_sightings WHERE kind = 'lease'")
    assert live_mac() == "02:00:5e:98:01:02"
    conn.execute("DELETE FROM address_sightings WHERE kind = 'arp'")
    assert live_mac() == "02:00:5e:98:01:03"


def test_a_previous_holders_sighting_loses_whatever_its_kind(conn, clock):
    """#185 still holds: a sighting older than the current ones by more
    than a few polls is a previous holder's, even a lease."""
    ip = "192.0.2.51"
    old, new = "02:00:5e:98:02:01", "02:00:5e:98:02:02"
    conn.execute("INSERT INTO ipam_addresses (ip, mac, state) "
                 "VALUES (?, ?, 'used')", (ip, new))
    _see(conn, clock, "lease", old, ip, at=clock.t - 2 * 86400)
    _see(conn, clock, "client", new, ip)
    report = drift_report(conn, SETTINGS)
    assert report["conflicts"] == [] and report["in_sync"] == 1
    # a stale endpoint row of the old holder doesn't count either
    db.upsert_endpoint(conn, mac=old, source="test", ip=ip)
    conn.execute("UPDATE endpoints SET last_seen = ? WHERE mac = ?",
                 (clock.t - 2 * 86400, old))
    assert drift_report(conn, SETTINGS)["conflicts"] == []


def test_a_mac_holds_every_address_it_is_sighted_at(conn, clock):
    """A bridge's MAC in ARP at several addresses is observed at each."""
    for ip in ("192.0.2.60", "192.0.2.61"):
        conn.execute("INSERT INTO ipam_addresses (ip, state) VALUES (?, 'used')", (ip,))
    db.save_sightings(conn, source="test", kind="arp",
                      rows=[(BRIDGE, "192.0.2.60"), (BRIDGE, "192.0.2.61")])
    report = drift_report(conn, SETTINGS)
    assert report["unseen"] == [] and report["in_sync"] == 2


def test_an_endpoint_row_without_sightings_still_counts(conn, clock):
    """Drift falls back to endpoint rows a source wrote without sightings
    (another collector, or rows from before the upgrade); a current
    sighting outranks one."""
    ip = "192.0.2.70"
    conn.execute("INSERT INTO ipam_addresses (ip, mac, state) "
                 "VALUES (?, '02:00:5e:98:03:01', 'used')", (ip,))
    db.upsert_endpoint(conn, mac="02:00:5e:98:03:02", source="other", ip=ip)
    assert [c["live"] for c in drift_report(conn, SETTINGS)["conflicts"]] == [
        "02:00:5e:98:03:02"]
    clock.t -= 10       # a lease read a few seconds before the other row
    _see(conn, clock, "lease", "02:00:5e:98:03:01", ip)
    assert drift_report(conn, SETTINGS)["conflicts"] == []


def test_save_sightings_drops_a_macs_old_addresses_for_its_own_rows(conn, clock):
    """A MAC a source lists again drops that source's sightings of it, of
    that kind, at addresses it no longer lists; a MAC it doesn't list keeps
    its sightings, like its endpoint row, until they age out."""
    a, b = "02:00:5e:98:04:01", "02:00:5e:98:04:02"
    db.save_sightings(conn, source="fw", kind="arp",
                      rows=[(a, "192.0.2.80"), (a, "192.0.2.81"), (b, "192.0.2.82")])
    db.save_sightings(conn, source="fw", kind="lease", rows=[(a, "192.0.2.80")])
    db.save_sightings(conn, source="wifi", kind="client", rows=[(a, "192.0.2.81")])
    clock.t += 300
    db.save_sightings(conn, source="fw", kind="arp", rows=[(a, "192.0.2.83")])
    rows = {(r["source"], r["kind"], r["mac"], r["ip"]) for r in conn.execute(
        "SELECT * FROM address_sightings")}
    assert rows == {("fw", "arp", a, "192.0.2.83"), ("fw", "arp", b, "192.0.2.82"),
                    ("fw", "lease", a, "192.0.2.80"),
                    ("wifi", "client", a, "192.0.2.81")}


def test_the_controller_flipping_a_clients_address_keeps_one_sighting(
        conn, clean_env, monkeypatch, clock):
    """The UniFi collector prunes its own client sightings: the bridge's
    snooped address moves, and the old one is gone."""
    _poll(conn, clean_env, monkeypatch, clock, **_bridge_poll("192.0.2.36"))
    clock.t += 300
    _poll(conn, clean_env, monkeypatch, clock, **_bridge_poll("192.0.2.37"))
    assert [(r["ip"], r["source"]) for r in conn.execute(
        "SELECT ip, source FROM address_sightings WHERE kind = 'client'")] == [
        ("192.0.2.37", "unifi")]
    assert {r["ip"] for r in conn.execute(
        "SELECT ip FROM address_sightings WHERE kind = 'arp' AND mac = ?",
        (BRIDGE,))} == {BRIDGE_IP, *PLAYERS}


def test_sightings_age_out_with_endpoints(conn, clock):
    db.save_sightings(conn, source="fw", kind="lease",
                      rows=[("02:00:5e:98:05:01", "192.0.2.90")])
    clock.t += ENDPOINT_TTL + 60
    db.save_sightings(conn, source="fw", kind="lease",
                      rows=[("02:00:5e:98:05:02", "192.0.2.91")])
    normalize(conn)
    assert [r["ip"] for r in conn.execute("SELECT ip FROM address_sightings")] == [
        "192.0.2.91"]


def test_an_upgraded_database_gains_the_sightings_table(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    c = sqlite3.connect(path)
    db.init(c)
    c.execute("DROP TABLE address_sightings")      # as a 0.27 database
    c.commit()
    db.init(c)
    assert c.execute("SELECT COUNT(*) FROM address_sightings").fetchone()[0] == 0
    c.close()


def test_opnsense_records_a_static_mapping_as_static_and_skips_ended_leases(
        conn, clean_env, monkeypatch, clock):
    """OPNsense's lease listing mixes static mappings with dynamic leases:
    a reservation ranks as `static`, below a lease, and a lease that is no
    longer active is no claim at all."""
    leases = [
        {"mac": "02:00:5e:98:06:01", "address": "192.0.2.100", "type": "static"},
        {"mac": "02:00:5e:98:06:02", "address": "192.0.2.101",
         "type": "dynamic", "state": "active"},
        {"mac": "02:00:5e:98:06:03", "address": "192.0.2.102",
         "type": "dynamic", "state": "expired"},
        {"mac": "02:00:5e:98:06:04", "address": "192.0.2.103"},
    ]
    _poll(conn, clean_env, monkeypatch, clock, arp=[], leases=leases, clients=[])
    assert {(r["mac"][-2:], r["kind"]) for r in conn.execute(
        "SELECT mac, kind FROM address_sightings")} == {
        ("01", "static"), ("02", "lease"), ("04", "lease")}


def test_a_lease_outranks_a_static_mapping_which_outranks_arp(conn, clock):
    ip = "192.0.2.110"
    conn.execute("INSERT INTO ipam_addresses (ip, mac, state) "
                 "VALUES (?, '02:00:5e:98:07:01', 'used')", (ip,))
    t = clock.t
    _see(conn, clock, "lease", "02:00:5e:98:07:01", ip, at=t)
    _see(conn, clock, "static", "02:00:5e:98:07:02", ip, at=t + 30)
    _see(conn, clock, "arp", "02:00:5e:98:07:03", ip, at=t + 60)
    assert drift_report(conn, SETTINGS)["conflicts"] == []
    conn.execute("DELETE FROM address_sightings WHERE kind = 'lease'")
    assert [c["live"] for c in drift_report(conn, SETTINGS)["conflicts"]
            if c["kind"] == "mac"] == ["02:00:5e:98:07:02"]


def test_an_unanswered_or_empty_listing_prunes_nothing(
        conn, clean_env, monkeypatch, clock):
    """A lease listing that 404s or comes back empty, and a controller
    client with no address, leave the earlier sightings alone."""
    _poll(conn, clean_env, monkeypatch, clock, **_bridge_poll("192.0.2.36"))
    before = conn.execute("SELECT COUNT(*) FROM address_sightings").fetchone()[0]
    clock.t += 300
    _poll(conn, clean_env, monkeypatch, clock, arp=[], leases=[],
          clients=[{"mac": BRIDGE, "hostname": "bridge"}])
    assert conn.execute(
        "SELECT COUNT(*) FROM address_sightings").fetchone()[0] == before


def test_pfsense_records_its_static_mappings(conn, clean_env, monkeypatch, clock):
    from patchbay.collectors.pfsense import PfsenseCollector
    from patchbay.config import load_settings

    class C:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False

        def get(self, url, **kw):
            data, code = None, 404
            if url.endswith("status/system"):
                data, code = {"pfsense_version": "2.8.0"}, 200
            elif url.endswith("services/dhcp_servers"):
                data, code = [{"interface": "opt1", "staticmap": [
                    {"mac": "02:D3:00:00:99:10", "ipaddr": "192.0.2.40",
                     "hostname": "nas-1"}]}], 200

            class R:
                status_code = code
                def raise_for_status(self_): assert code < 400
                def json(self_): return {"code": code, "data": data}
            return R()

    clean_env.setenv("PFSENSE_HOST", "https://fw2.example.net")
    clean_env.setenv("PFSENSE_API_KEY", "k")
    monkeypatch.setattr(httpx, "Client", C)
    PfsenseCollector().collect(load_settings(), conn)
    assert [tuple(r) for r in conn.execute(
        "SELECT mac, ip, kind, source, hostname FROM address_sightings")] == [
        ("02:d3:00:00:99:10", "192.0.2.40", "static", "pfsense", "nas-1")]


# --- the hostname drift compares (#205) -------------------------------------

MAC = "02:00:5e:98:20:01"
IP = "192.0.2.120"


def _document(conn, hostname, *, ip=IP, mac=MAC):
    conn.execute("INSERT INTO ipam_addresses (ip, hostname, mac, state) "
                 "VALUES (?, ?, ?, 'used')", (ip, hostname, mac))


def _hostname_conflicts(conn):
    return [(c["ip"], c["ipam"], c["live"])
            for c in drift_report(conn, SETTINGS)["conflicts"]
            if c["kind"] == "hostname"]


def test_a_controller_alias_is_not_compared(conn, clean_env, monkeypatch, clock):
    """The wireless controller's client `name` is the operator's alias for
    the device; its `hostname` is what the device sent over DHCP. With the
    MAC matching, IPAM holding the DHCP hostname is no conflict, and the
    alias stays the endpoint's display name."""
    _document(conn, "room-2")
    _poll(conn, clean_env, monkeypatch, clock, arp=[], leases=[], clients=[
        {"mac": MAC, "ip": IP, "name": "Upstairs thermostat", "hostname": "room-2"}])
    report = drift_report(conn, SETTINGS)
    assert report["conflicts"] == [] and report["in_sync"] == 1
    assert conn.execute("SELECT hostname FROM endpoints WHERE mac = ?",
                        (MAC,)).fetchone()[0] == "Upstairs thermostat"


def test_a_real_dhcp_hostname_mismatch_still_conflicts(
        conn, clean_env, monkeypatch, clock):
    """A device that reports another name than IPAM's conflicts, with the
    reported name as `live`: from its lease, or, with no lease, from the
    controller's DHCP hostname field, never from the alias."""
    _document(conn, "printer-1")
    _poll(conn, clean_env, monkeypatch, clock, arp=[],
          leases=[{"mac": MAC, "address": IP, "hostname": "scanner-7"}],
          clients=[{"mac": MAC, "ip": IP, "name": "Office printer"}])
    assert _hostname_conflicts(conn) == [(IP, "printer-1", "scanner-7")]
    ip2, mac2 = "192.0.2.121", "02:00:5e:98:20:02"
    _document(conn, "speaker-1", ip=ip2, mac=mac2)
    clock.t += 300
    _poll(conn, clean_env, monkeypatch, clock, arp=[], leases=[], clients=[
        {"mac": mac2, "ip": ip2, "name": "Kitchen speaker", "hostname": "speaker-9"}])
    assert (ip2, "speaker-1", "speaker-9") in _hostname_conflicts(conn)


def test_an_opnsense_static_mappings_hostname_is_compared(
        conn, clean_env, monkeypatch, clock):
    """A static mapping's hostname, from OPNsense's lease listing, is
    compared when no lease names the device."""
    _document(conn, "nvr-1")
    _poll(conn, clean_env, monkeypatch, clock, arp=[], clients=[], leases=[
        {"mac": MAC, "address": IP, "type": "static", "hostname": "nvr-2"}])
    assert _hostname_conflicts(conn) == [(IP, "nvr-1", "nvr-2")]


def test_a_truncated_dhcp_hostname_still_agrees(conn, clock):
    """The prefix tolerance stays: DHCP option 12 is often clipped."""
    _document(conn, "thermostat-hallway")
    _see(conn, clock, "lease", MAC, IP, hostname="thermostat-hall")
    assert _hostname_conflicts(conn) == []


def test_an_arp_reverse_dns_name_is_not_compared(
        conn, clean_env, monkeypatch, clock):
    """The name beside an ARP entry is a reverse-DNS lookup, not what the
    device reports, so an ARP sighting records none and drift compares
    nothing for an address only ARP sees."""
    _document(conn, "camera-1")
    _poll(conn, clean_env, monkeypatch, clock, leases=[], clients=[], arp=[
        {"mac": MAC, "ip": IP, "hostname": "old-camera.example.net"}])
    assert conn.execute("SELECT hostname FROM address_sightings").fetchone()[0] is None
    report = drift_report(conn, SETTINGS)
    assert report["conflicts"] == [] and report["in_sync"] == 1
    # save_sightings drops a name handed in with an arp row
    db.save_sightings(conn, source="test", kind="arp", rows=[(MAC, IP, "x")])
    assert {r[0] for r in conn.execute("SELECT hostname FROM address_sightings")} == {None}


def test_a_name_ipam_lent_is_not_compared(conn, clean_env, monkeypatch, clock):
    """IPAM lends its name to a nameless endpoint. Renamed in IPAM later,
    the lent name stayed on the endpoint and drift reported it as the live
    name: a conflict between IPAM's new name and its own old one."""
    from patchbay.collectors.phpipam import PhpIpamCollector
    from tests.test_collectors import FakeResponse, ShrinkingClient, _ipam_settings

    class Ipam(ShrinkingClient):
        name = "nas-old"

        def get(self, url, **kw):
            if url.endswith("/1/addresses/"):
                return FakeResponse([{"ip": IP, "hostname": self.name,
                                      "mac": MAC, "id": 9}])
            return super().get(url, **kw)

    settings = _ipam_settings(clean_env)
    monkeypatch.setattr(httpx, "Client", Ipam)
    db.upsert_endpoint(conn, mac=MAC, source="opnsense", ip=IP)
    db.save_sightings(conn, source="opnsense", kind="arp", rows=[(MAC, IP)])
    PhpIpamCollector().collect(settings, conn)
    assert conn.execute("SELECT hostname FROM endpoints").fetchone()[0] == "nas-old"
    Ipam.name = "nas-new"
    PhpIpamCollector().collect(settings, conn)
    assert drift_report(conn, settings)["conflicts"] == []


def test_no_reported_hostname_means_no_comparison(conn, clock):
    """A lease without a hostname, beside an endpoint whose display name
    came from elsewhere, compares no hostname: the MAC still is."""
    _document(conn, "sensor-1")
    db.upsert_endpoint(conn, mac=MAC, source="unifi", ip=IP, hostname="Garden sensor")
    _see(conn, clock, "lease", MAC, IP)
    report = drift_report(conn, SETTINGS)
    assert report["conflicts"] == [] and report["in_sync"] == 1
    conn.execute("DELETE FROM address_sightings")
    _see(conn, clock, "lease", "02:00:5e:98:20:09", IP)
    assert [c["kind"] for c in drift_report(conn, SETTINGS)["conflicts"]] == ["mac"]


def test_the_reported_hostname_is_the_leases_then_static_then_clients(conn, clock):
    """Per address, the holder's current lease names it first, then its
    static mapping, then the controller's DHCP hostname field."""
    _document(conn, "ipam-name")
    _see(conn, clock, "lease", MAC, IP, hostname="from-lease")
    _see(conn, clock, "static", MAC, IP, hostname="from-static")
    _see(conn, clock, "client", MAC, IP, hostname="from-client")
    assert _hostname_conflicts(conn) == [(IP, "ipam-name", "from-lease")]
    conn.execute("DELETE FROM address_sightings WHERE kind = 'lease'")
    assert _hostname_conflicts(conn) == [(IP, "ipam-name", "from-static")]
    conn.execute("DELETE FROM address_sightings WHERE kind = 'static'")
    assert _hostname_conflicts(conn) == [(IP, "ipam-name", "from-client")]
    # another MAC's name at the address, or a previous holder's, is not
    # the holder's
    conn.execute("DELETE FROM address_sightings")
    _see(conn, clock, "lease", MAC, IP)
    _see(conn, clock, "client", "02:00:5e:98:20:03", IP, hostname="neighbor")
    _see(conn, clock, "static", MAC, IP, hostname="long-gone",
         at=clock.t - 2 * 86400)
    assert _hostname_conflicts(conn) == []


def test_a_sighting_keeps_the_latest_reported_hostname(conn, clock):
    """Each poll's word replaces the last: a device that renames itself,
    or stops sending a name, updates its sighting."""
    _see(conn, clock, "lease", MAC, IP, hostname="first")
    _see(conn, clock, "lease", MAC, IP, hostname="second")
    assert conn.execute("SELECT hostname FROM address_sightings").fetchone()[0] == "second"
    _see(conn, clock, "lease", MAC, IP)
    assert conn.execute("SELECT hostname FROM address_sightings").fetchone()[0] is None
    # one listing naming an address twice keeps the copy with a name
    db.save_sightings(conn, source="test", kind="lease",
                      rows=[(MAC, IP, "named"), (MAC, IP, None), (MAC, IP, "")])
    assert conn.execute("SELECT hostname FROM address_sightings").fetchone()[0] == "named"


def test_an_upgraded_database_gains_the_sightings_hostname(tmp_path, clock):
    """A database created by #198's schema has no hostname column: init
    adds it, keeps the rows, and the next poll fills it."""
    import sqlite3
    c = sqlite3.connect(tmp_path / "old.db")
    db.init(c)
    c.executescript(
        "DROP TABLE address_sightings;"
        "CREATE TABLE address_sightings (mac TEXT NOT NULL, ip TEXT NOT NULL, "
        "kind TEXT NOT NULL, source TEXT NOT NULL, last_seen REAL NOT NULL, "
        "PRIMARY KEY (mac, ip, kind, source));")
    c.execute("INSERT INTO address_sightings VALUES (?, ?, 'lease', 'fw', ?)",
              (MAC, IP, clock.t))
    c.commit()
    db.init(c)
    assert [tuple(r) for r in c.execute(
        "SELECT mac, ip, kind, hostname FROM address_sightings")] == [
        (MAC, IP, "lease", None)]
    db.save_sightings(c, source="fw", kind="lease", rows=[(MAC, IP, "nas-1")])
    assert c.execute("SELECT hostname FROM address_sightings").fetchone()[0] == "nas-1"
    c.close()


# --- another port of the same host (#313) -----------------------------------
# A bond in balance-alb mode (Synology's Adaptive Load Balancing) answers ARP
# with whichever slave's MAC it picked for the peer, while IPAM records the
# bond's own MAC, the first slave's.

NAS_IP = "192.0.2.10"
BOND = "02:00:00:00:00:2c"            # the bond's MAC, as IPAM records it
SLAVE = "02:00:00:00:00:2d"           # the second NIC, which ARP shows


def _bonded(conn, *, cable=("declared", "nas1", "lan2"), ipam_host="nas1"):
    """IPAM: 192.0.2.10 is nas1 at the bond's MAC. The firewall's ARP has
    the second NIC there. sw1 learns the bond's MAC on 1/1/35 and the second
    NIC's on 1/1/36, whose cable is `cable` (source, far device, far port)."""
    conn.execute("INSERT INTO ipam_addresses (ip, hostname, mac, state) "
                 "VALUES (?, ?, ?, 'used')", (NAS_IP, ipam_host, BOND))
    sw = db.upsert_device(conn, name="sw1", source="test", role="switch", status="up")
    for port in ("1/1/35", "1/1/36", "1/1/40", "1/1/52"):
        db.upsert_interface(conn, device_id=sw, name=port, oper_status="up")
    _learn(conn, "sw1", "1/1/35", BOND)
    _learn(conn, "sw1", "1/1/36", SLAVE)
    if cable:
        db.upsert_link(conn, a_device="sw1", a_interface="1/1/36",
                       b_device=cable[1], b_interface=cable[2], source=cable[0])
    db.save_sightings(conn, source="opnsense", kind="arp", rows=[(SLAVE, NAS_IP)])


def _learn(conn, device, port, mac):
    conn.execute("INSERT INTO fdb (device, interface, mac) VALUES (?, ?, ?)",
                 (device, port, mac))


def _mac_conflicts(conn):
    return [(c["ip"], c["ipam"], c["live"])
            for c in drift_report(conn, SETTINGS)["conflicts"] if c["kind"] == "mac"]


def test_a_bonds_other_nic_is_the_same_host_not_a_conflict(conn, clock):
    """The switches learn the second NIC's MAC on a port whose declared
    cable leads to the host IPAM names: the address is in sync, listed as
    answered by another port of the same host."""
    _bonded(conn)
    report = drift_report(conn, SETTINGS)
    assert report["conflicts"] == [] and report["in_sync"] == 1
    assert [(s["ip"], s["hostname"], s["ipam"], s["live"], s["seen_at"])
            for s in report["same_host"]] == [
        (NAS_IP, "nas1", BOND, SLAVE, "sw1 1/1/36")]


def _managed_nas(conn, *, slave_mac=SLAVE):
    """nas1 as a device a collector polls, with its NICs' own MACs."""
    nas = db.upsert_device(conn, name="nas1", source="librenms", role="server", status="up")
    db.upsert_interface(conn, device_id=nas, name="lan1", mac=BOND, oper_status="up")
    db.upsert_interface(conn, device_id=nas, name="lan2", mac=slave_mac, oper_status="up")


@pytest.mark.parametrize("source", ["lldp", "unifi", "fdb-uplink"])
def test_a_cable_to_a_polled_device_that_lists_the_mac_counts(conn, clock, source):
    """A discovered cable counts when its far end is a device a collector
    polls under the host's name, whose own NICs hold both IPAM's MAC and
    the live one."""
    _bonded(conn, cable=(source, "nas1", "lan2"))
    _managed_nas(conn)
    assert _mac_conflicts(conn) == []
    assert [s["seen_at"] for s in drift_report(conn, SETTINGS)["same_host"]] == [
        "sw1 1/1/36"]


def test_an_impostor_sending_lldp_with_the_hosts_name_stays_a_conflict(conn, clock):
    """LLDP's system name is whatever the far end says it is. A device
    taking the address and advertising the documented host's name ties
    nothing: not to a host no collector polls, nor to a polled device that
    doesn't list both MACs as its own."""
    _bonded(conn, cable=("lldp", "nas1", "lan2"))
    assert _mac_conflicts(conn) == [(NAS_IP, BOND, SLAVE)]
    _managed_nas(conn, slave_mac="02:00:00:00:00:2e")
    assert _mac_conflicts(conn) == [(NAS_IP, BOND, SLAVE)]
    # nor a polled device with the host's name that lists the live MAC but
    # not IPAM's: a device's name can be its own claim (SNMP sysName)
    conn.execute("DELETE FROM devices WHERE name = 'nas1'")
    nas = db.upsert_device(conn, name="nas1", source="librenms", role="server")
    db.upsert_interface(conn, device_id=nas, name="lan2", mac=SLAVE, oper_status="up")
    assert _mac_conflicts(conn) == [(NAS_IP, BOND, SLAVE)]
    # nor does a name another collector writes for a device it infers
    conn.execute("DELETE FROM devices WHERE name = 'nas1'")
    db.upsert_device(conn, name="nas1", source="inference", role="unmanaged-switch")
    assert _mac_conflicts(conn) == [(NAS_IP, BOND, SLAVE)]


def test_the_host_matches_by_canonical_name_and_alias(conn, clock):
    """IPAM's name with its domain is the host, and so is an alias's target."""
    _bonded(conn, ipam_host="NAS1.example.net")
    assert drift_report(conn, SETTINGS)["same_host"]
    conn.execute("DELETE FROM links")
    db.upsert_link(conn, a_device="sw1", a_interface="1/1/36",
                   b_device="nas1ten24", b_interface="lan2", source="declared")
    assert _mac_conflicts(conn)
    conn.execute("INSERT INTO aliases (alias, canonical) VALUES ('nas1ten24', 'nas1')")
    assert _mac_conflicts(conn) == [] and drift_report(conn, SETTINGS)["same_host"]


def test_a_name_ipam_lent_ties_nothing(conn, clock):
    """The map draws a wired host on a port whose MAC has a name IPAM lent
    (fdb-host), here the name of the very record drift tests, lent by its
    address; an ARP entry's reverse-DNS name is the address's too. Neither
    ties the MAC to the host."""
    _bonded(conn, cable=None)
    db.upsert_endpoint(conn, mac=SLAVE, source="fdb", device="sw1", interface="1/1/36")
    db.upsert_endpoint(conn, mac=SLAVE, source="opnsense", ip=NAS_IP, hostname="nas1")
    assert _mac_conflicts(conn) == [(NAS_IP, BOND, SLAVE)]
    conn.execute("UPDATE endpoints SET hostname_lent = 1")
    assert _mac_conflicts(conn) == [(NAS_IP, BOND, SLAVE)]
    assert drift_report(conn, SETTINGS)["same_host"] == []


def test_an_impostor_with_the_hosts_dhcp_hostname_stays_a_conflict(conn, clock):
    """A DHCP hostname is whatever the client sends. A device placed alone
    on a port (the map's fdb-host cable) that calls itself nas1 over DHCP
    and takes nas1's address is not nas1."""
    _bonded(conn, cable=None)
    db.upsert_endpoint(conn, mac=SLAVE, source="fdb", device="sw1", interface="1/1/36")
    _see(conn, clock, "lease", SLAVE, NAS_IP, hostname="nas1")
    _see(conn, clock, "static", SLAVE, "198.51.100.10", hostname="nas1")
    assert _mac_conflicts(conn) == [(NAS_IP, BOND, SLAVE)]
    assert drift_report(conn, SETTINGS)["same_host"] == []


def test_a_mac_learned_behind_a_switch_with_its_own_table_still_counts(conn, clock):
    """The core learns the MAC on its uplink to sw1, whose table has the
    edge port: transit, not a second place the MAC lives."""
    _bonded(conn)
    core = db.upsert_device(conn, name="core1", source="test", role="switch", status="up")
    db.upsert_interface(conn, device_id=core, name="1/0/1", oper_status="up")
    db.upsert_link(conn, a_device="core1", a_interface="1/0/1",
                   b_device="sw1", b_interface="1/1/52", source="lldp")
    _learn(conn, "core1", "1/0/1", SLAVE)
    assert _mac_conflicts(conn) == [] and drift_report(conn, SETTINGS)["same_host"]


def test_these_stay_mac_conflicts(conn, clock):
    """A MAC also learned on another edge port, learned only on an uplink
    toward a switch whose table patchbay doesn't have, on a port whose
    cable leads to another device or to no one, a port that is down, or an
    address IPAM names no host for."""
    want = [(NAS_IP, BOND, SLAVE)]
    _bonded(conn)
    _learn(conn, "sw1", "1/1/40", SLAVE)              # a second edge port
    assert _mac_conflicts(conn) == want
    conn.execute("DELETE FROM fdb WHERE interface = '1/1/40'")
    db.upsert_link(conn, a_device="sw1", a_interface="1/1/40",
                   b_device="nas1", b_interface="lan1", source="declared")
    _learn(conn, "sw1", "1/1/40", SLAVE)              # both lead to nas1: fine
    assert _mac_conflicts(conn) == []
    conn.execute("DELETE FROM fdb WHERE interface = '1/1/40'")

    # only on an uplink toward a switch without a table of its own
    conn.execute("DELETE FROM fdb WHERE mac = ?", (SLAVE,))
    db.upsert_link(conn, a_device="sw1", a_interface="1/1/52",
                   b_device="sw9", b_interface="1", source="lldp")
    db.upsert_device(conn, name="sw9", source="test", role="switch", status="up")
    _learn(conn, "sw1", "1/1/52", SLAVE)
    assert _mac_conflicts(conn) == want
    # and an unmanaged switch behind an edge port
    conn.execute("DELETE FROM fdb WHERE mac = ?", (SLAVE,))
    db.upsert_link(conn, a_device="sw1", a_interface="1/1/40",
                   b_device="unmanaged@sw1:1/1/40", b_interface="?", source="fdb-inference")
    conn.execute("DELETE FROM links WHERE a_device = 'nas1' AND a_interface = 'lan1'")
    _learn(conn, "sw1", "1/1/40", SLAVE)
    assert _mac_conflicts(conn) == want
    conn.execute("DELETE FROM fdb WHERE mac = ?", (SLAVE,))
    _learn(conn, "sw1", "1/1/36", SLAVE)
    assert _mac_conflicts(conn) == []

    # the port's cable leads to another device
    conn.execute("UPDATE links SET a_device = 'nas9' WHERE a_device = 'nas1'")
    assert _mac_conflicts(conn) == want
    conn.execute("UPDATE links SET a_device = 'nas1' WHERE a_device = 'nas9'")

    # the port is down: its table is residue
    conn.execute("UPDATE interfaces SET oper_status = 'down' WHERE name = '1/1/36'")
    assert _mac_conflicts(conn) == want
    conn.execute("UPDATE interfaces SET oper_status = 'up' WHERE name = '1/1/36'")

    # IPAM names no host
    conn.execute("UPDATE ipam_addresses SET hostname = NULL")
    assert _mac_conflicts(conn) == want
    conn.execute("UPDATE ipam_addresses SET hostname = 'nas1'")
    assert _mac_conflicts(conn) == []


def test_no_cable_means_a_conflict(conn, clock):
    _bonded(conn, cable=None)
    assert _mac_conflicts(conn) == [(NAS_IP, BOND, SLAVE)]
    assert drift_report(conn, SETTINGS)["same_host"] == []


def test_the_documented_mac_must_still_be_on_the_network(conn, clock):
    """Another port of the host means the documented one is there too: with
    IPAM's MAC learned nowhere, the NIC may have been replaced, and IPAM's
    MAC is outdated."""
    _bonded(conn)
    conn.execute("DELETE FROM fdb WHERE mac = ?", (BOND,))
    assert _mac_conflicts(conn) == [(NAS_IP, BOND, SLAVE)]
    _learn(conn, "sw1", "1/1/35", BOND)
    conn.execute("UPDATE interfaces SET oper_status = 'down' WHERE name = '1/1/35'")
    assert _mac_conflicts(conn) == [(NAS_IP, BOND, SLAVE)]


def test_a_live_mac_that_names_another_host_stays_a_conflict(conn, clock):
    """A DHCP hostname can only keep a conflict: one naming another host
    keeps the MAC conflict beside the hostname conflict, which is
    unchanged. A clipped one still agrees."""
    _bonded(conn)
    _see(conn, clock, "lease", SLAVE, NAS_IP, hostname="scanner-7")
    report = drift_report(conn, SETTINGS)
    assert sorted((c["kind"], c["live"]) for c in report["conflicts"]) == [
        ("hostname", "scanner-7"), ("mac", SLAVE)]
    assert report["same_host"] == [] and report["in_sync"] == 0
    _see(conn, clock, "lease", SLAVE, NAS_IP, hostname="nas")
    report = drift_report(conn, SETTINGS)
    assert report["conflicts"] == [] and report["same_host"]


def test_a_vm_or_wireless_client_behind_the_host_stays_a_conflict(conn, clock):
    """A cable to the host carries every MAC behind it. A VM's vNIC, which
    a hypervisor lists as the VM's, a Wi-Fi client, and any port that also
    learns a MAC that isn't the host's own may be another device holding
    the address."""
    want = [(NAS_IP, BOND, SLAVE)]
    _bonded(conn)
    vm = db.upsert_device(conn, name="vm7", source="vsphere", role="vm", parent="nas1")
    db.upsert_interface(conn, device_id=vm, name="eth0", mac=SLAVE)
    assert _mac_conflicts(conn) == want
    conn.execute("DELETE FROM devices WHERE name = 'vm7'")
    assert _mac_conflicts(conn) == []
    _see(conn, clock, "client", SLAVE, "203.0.113.70")
    assert _mac_conflicts(conn) == want
    conn.execute("DELETE FROM address_sightings WHERE kind = 'client'")
    db.upsert_device(conn, name="ap1", source="unifi", role="ap", status="up")
    db.upsert_endpoint(conn, mac=SLAVE, source="unifi", device="ap1", interface="HouseNet")
    assert _mac_conflicts(conn) == want
    conn.execute("DELETE FROM endpoints")
    assert _mac_conflicts(conn) == []
    _learn(conn, "sw1", "1/1/36", "02:00:00:00:00:99")   # a guest on the bond
    assert _mac_conflicts(conn) == want
    conn.execute("DELETE FROM fdb WHERE mac = '02:00:00:00:00:99'")
    # the polled host's own NICs on the port are its own
    _managed_nas(conn)
    db.upsert_interface(conn, device_id=conn.execute(
        "SELECT id FROM devices WHERE name = 'nas1'").fetchone()[0],
        name="lan3", mac="02:00:00:00:00:2e")
    _learn(conn, "sw1", "1/1/36", "02:00:00:00:00:2e")
    assert _mac_conflicts(conn) == []


def test_lldp_by_port_description_needs_a_description_that_names_one_port(conn, clock):
    """LLDP can store a port by its description. One shared by two ports
    names neither, so it doesn't make the other port lead to the host."""
    _bonded(conn, cable=None)
    _managed_nas(conn)
    sw = conn.execute("SELECT id FROM devices WHERE name = 'sw1'").fetchone()[0]
    db.upsert_interface(conn, device_id=sw, name="1/1/36", description="nas lan2")
    db.upsert_link(conn, a_device="sw1", a_interface="nas lan2",
                   b_device="nas1", b_interface="lan2", source="lldp")
    assert _mac_conflicts(conn) == []
    db.upsert_interface(conn, device_id=sw, name="1/1/40", description="nas lan2")
    assert _mac_conflicts(conn) == [(NAS_IP, BOND, SLAVE)]


def test_a_port_cabled_to_the_host_and_a_switch_leads_elsewhere(conn, clock):
    _bonded(conn)
    core = db.upsert_device(conn, name="core1", source="test", role="switch", status="up")
    db.upsert_interface(conn, device_id=core, name="1/0/1", oper_status="up")
    _learn(conn, "core1", "1/0/9", "02:00:00:00:00:77")    # core1 has a table
    db.upsert_link(conn, a_device="sw1", a_interface="1/1/36",
                   b_device="core1", b_interface="1/0/1", source="lldp")
    assert _mac_conflicts(conn) == [(NAS_IP, BOND, SLAVE)]


def test_the_ipam_drift_alert_leaves_the_same_host_out(conn, clean_env, clock):
    from patchbay.attention import attention_items
    from patchbay.config import load_settings
    _bonded(conn)
    items = attention_items(conn, load_settings())[0]
    assert not [i for i in items if i["rule"] == "ipam-drift"]
    conn.execute("DELETE FROM links")
    items = attention_items(conn, load_settings())[0]
    assert [i["text"] for i in items if i["rule"] == "ipam-drift"] == [
        "1 IPAM conflict — records and the network disagree"]
