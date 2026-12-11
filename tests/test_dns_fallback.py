"""patchbay reaches its own sources while DNS is down (#307).

The resolver under the wrapper is a fake that answers or fails per name, so
no test asks a real DNS server. Literal addresses go to the system's
resolver, which answers them without one.
"""

from __future__ import annotations

import datetime
import http.client
import http.server
import ipaddress
import json
import socket
import ssl
import threading
from types import SimpleNamespace

import httpx
import pytest

from patchbay import db as pdb
from patchbay import dns_fallback
from patchbay.config import load_settings

SRC = "librenms.example.net"


def _numeric(host, port, family=0, type=0, proto=0, flags=0):
    return dns_fallback._SYSTEM(host, port, family, type, proto, flags | socket.AI_NUMERICHOST)


@pytest.fixture()
def dns(monkeypatch, tmp_path):
    """The wrapper, installed over a fake resolver: `answers[name]` is the
    list of addresses DNS gives for the name; a name without one fails.
    `asked` records every name the fake was asked for."""
    answers: dict[str, list[str]] = {}
    asked: list[str] = []

    def fake(host, port, family=0, type=0, proto=0, flags=0):
        asked.append(host)
        if dns_fallback.ip_text(host):
            return _numeric(host, port, family, type, proto, flags)
        ips = answers.get(host)
        if not ips:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [i for ip in ips for i in _numeric(ip, port, family, type, proto, flags)]

    path = str(tmp_path / "dns.db")
    with pdb.connect(path) as c:
        pdb.init(c)
    dns_fallback.install()
    monkeypatch.setattr(dns_fallback, "_original", fake)
    settings = SimpleNamespace(librenms_url=f"https://{SRC}/", db_path=path,
                               oxidized_url="http://oxidized:8888",
                               ipam_url="https://192.0.2.6/api")
    dns_fallback.track(settings)
    return SimpleNamespace(answers=answers, asked=asked, path=path, settings=settings)


def _addresses(host, port=443) -> list[str]:
    return [i[4][0] for i in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


def _save(dns, settings=None) -> list[str]:
    with pdb.connect(dns.path) as c:
        lines = dns_fallback.save(c, settings or dns.settings)
        c.commit()
    return lines


def _state(path) -> dict:
    with pdb.connect(path) as c:
        return dns_fallback.load(c)


# --- which names ---------------------------------------------------------------------

def test_only_the_sources_full_names_are_looked_after(clean_env):
    """A literal address needs no lookup, and a single-label name is usually
    a Compose service name, which Docker answers whatever the site's DNS
    does."""
    clean_env.setenv("LIBRENMS_URL", f"https://{SRC}")
    clean_env.setenv("LIBRENMS_TOKEN", "t")
    clean_env.setenv("OXIDIZED_URL", "http://user:pw@oxidized:8888")
    clean_env.setenv("IPAM_URL", "https://192.0.2.6/api")
    clean_env.setenv("IPAM_APP_ID", "a")
    clean_env.setenv("IPAM_TOKEN", "t")
    clean_env.setenv("VSPHERE_HOST", "VC.Example.NET.")
    clean_env.setenv("VSPHERE_USER", "u")
    clean_env.setenv("VSPHERE_PASS", "p")
    clean_env.setenv("OPNSENSE_HOST", "https://[2001:db8::1]:8443")
    clean_env.setenv("OPNSENSE_API_KEY", "k")
    clean_env.setenv("OPNSENSE_API_SECRET", "s")
    settings = load_settings()
    assert dns_fallback.source_hosts(settings) == {
        "librenms": SRC, "vsphere": "vc.example.net"}
    # load_settings tracks them; IPAM may stand in only where TLS is checked
    assert dns_fallback._hosts == {SRC: True, "vc.example.net": True}


# --- when it serves -------------------------------------------------------------------

def test_dns_answers_win_and_are_remembered(dns):
    dns.answers[SRC] = ["192.0.2.5"]
    assert _addresses(SRC) == ["192.0.2.5"]
    dns.answers[SRC] = ["198.51.100.5"]         # it moved: DNS is believed
    assert _addresses(SRC) == ["198.51.100.5"]
    assert _save(dns) == []
    assert _state(dns.path)["answers"][SRC]["ips"] == ["198.51.100.5"]


def test_a_failed_lookup_is_served_the_remembered_address(dns):
    dns.answers[SRC] = ["192.0.2.5"]
    _addresses(SRC)
    del dns.answers[SRC]
    assert _addresses(SRC) == ["192.0.2.5"]
    lines = _save(dns)
    assert lines == [f"[warn] DNS didn't answer for {SRC}: connected to 192.0.2.5, "
                     "the address it last resolved to"]
    assert _state(dns.path)["used"][SRC]["ip"] == "192.0.2.5"
    # DNS is back: the next lookup asks it, and the source leaves Ops
    dns.answers[SRC] = ["192.0.2.5"]
    _addresses(SRC)
    _save(dns)
    assert _state(dns.path)["used"] == {}


def test_other_names_are_never_recorded_or_served(dns):
    dns.answers["sw1.example.net"] = ["192.0.2.11"]
    assert _addresses("sw1.example.net") == ["192.0.2.11"]
    del dns.answers["sw1.example.net"]
    with pytest.raises(socket.gaierror):
        _addresses("sw1.example.net")
    with pytest.raises(socket.gaierror):       # a compose service name
        _addresses("oxidized")
    assert _addresses("192.0.2.6") == ["192.0.2.6"]
    _save(dns)
    assert _state(dns.path) == {"answers": {}, "used": {}}


def test_a_compose_service_name_that_resolves_is_left_alone(dns):
    dns.answers["oxidized"] = ["172.18.0.4"]
    assert _addresses("oxidized", 8888) == ["172.18.0.4"]
    _save(dns)
    assert _state(dns.path)["answers"] == {}


def test_other_errors_are_not_dns_failures(dns, monkeypatch):
    """Only gaierror: a resolver that raises anything else isn't saying the
    name has no answer."""
    dns.answers[SRC] = ["192.0.2.5"]
    _addresses(SRC)

    def broken(*a, **k):
        raise OSError("something else")

    monkeypatch.setattr(dns_fallback, "_original", broken)
    with pytest.raises(OSError, match="something else"):
        _addresses(SRC)


def _ipam(dns, *rows):
    with pdb.connect(dns.path) as c:
        c.executemany("INSERT INTO ipam_addresses (ip, hostname) VALUES (?, ?)", rows)
        c.commit()


def test_ipam_fills_in_when_nothing_was_remembered(dns):
    _ipam(dns, ("192.0.2.5", "LibreNMS.Example.NET."))
    assert _addresses(SRC) == ["192.0.2.5"]
    assert _save(dns) == [f"[warn] DNS didn't answer for {SRC}: connected to 192.0.2.5, "
                               "IPAM's address for it"]


def test_ipam_with_several_addresses_picks_none(dns):
    _ipam(dns, ("192.0.2.5", SRC), ("198.51.100.5", SRC))
    with pytest.raises(socket.gaierror):
        _addresses(SRC)


@pytest.mark.parametrize("name", ["librenms", "librenms.other.example.net"])
def test_ipam_must_record_exactly_the_name(dns, name):
    """Never a short name's record, or another domain's: whoever can edit
    IPAM must not be able to steer a source with a near match."""
    _ipam(dns, ("192.0.2.5", name))
    with pytest.raises(socket.gaierror):
        _addresses(SRC)


@pytest.mark.parametrize("settings", [
    {"librenms_url": f"http://{SRC}"},                          # plain HTTP
    {"librenms_url": f"{SRC}"},                                 # no scheme: not known HTTPS
    {"librenms_url": f"https://{SRC}", "check": False},        # the check is off
    {"librenms_url": f"https://{SRC}", "oxidized_url": f"http://{SRC}:8888"},  # one is HTTP
])
def test_without_checked_tls_ipam_never_stands_in(dns, settings):
    """Over plain HTTP, or with the certificate check off, an address from
    IPAM would get the source's credentials whoever answers there: only an
    address patchbay itself resolved may stand in."""
    check = settings.pop("check", True)
    s = SimpleNamespace(db_path=dns.path, check_for=lambda source: check, **settings)
    dns_fallback.track(s)
    assert dns_fallback._hosts == {SRC: False}
    _ipam(dns, ("192.0.2.5", SRC))
    with pytest.raises(socket.gaierror):
        _addresses(SRC)
    dns.answers[SRC] = ["192.0.2.7"]                # what DNS itself said earlier
    _addresses(SRC)
    del dns.answers[SRC]
    assert _addresses(SRC) == ["192.0.2.7"]


def test_a_firewall_or_vcenter_by_bare_name_is_https(dns):
    s = SimpleNamespace(db_path=dns.path, opnsense_host="fw1.example.net",
                        vsphere_host="vc.example.net:443", pfsense_host="http://fw2.example.net")
    assert dns_fallback.hosts_for(s) == {"fw1.example.net": True, "vc.example.net": True,
                                         "fw2.example.net": False}


def test_the_remembered_address_survives_a_restart(dns, monkeypatch):
    dns.answers[SRC] = ["192.0.2.5"]
    _addresses(SRC)
    _save(dns)
    fake = dns_fallback._original
    dns_fallback.uninstall()                    # the process ends: memory is gone
    assert dns_fallback._answers == {}
    dns_fallback.install()
    monkeypatch.setattr(dns_fallback, "_original", fake)
    dns_fallback.track(dns.settings)            # the new process reads its settings
    del dns.answers[SRC]
    assert _addresses(SRC) == ["192.0.2.5"]     # from the database


def test_a_name_that_is_no_longer_a_source_is_forgotten(dns):
    dns.answers[SRC] = ["192.0.2.5"]
    _addresses(SRC)
    _save(dns)
    moved = SimpleNamespace(librenms_url="https://nms2.example.net", db_path=dns.path)
    dns_fallback.track(moved)
    del dns.answers[SRC]
    with pytest.raises(socket.gaierror):
        _addresses(SRC)
    _save(dns, moved)
    assert _state(dns.path)["answers"] == {}


def test_a_settings_read_without_the_sources_keeps_them_tracked(dns, clean_env):
    """The auth gate reads the settings on every request with read_db=False,
    which has no sources: that must neither stop the fallback nor make the
    next save forget what it remembered."""
    clean_env.setenv("PATCHBAY_DB", dns.path)
    clean_env.setenv("LIBRENMS_URL", f"https://{SRC}")
    clean_env.setenv("LIBRENMS_TOKEN", "t")
    full = load_settings()
    dns.answers[SRC] = ["192.0.2.5"]
    _addresses(SRC)
    _save(dns, full)
    load_settings(read_db=False)
    del dns.answers[SRC]
    assert _addresses(SRC) == ["192.0.2.5"]
    _save(dns, full)
    assert _state(dns.path)["answers"][SRC]["ips"] == ["192.0.2.5"]


def test_a_newer_saved_answer_beats_this_process_older_one(dns):
    """Another process (the poller) saved a newer answer after DNS changed:
    an outage here serves that one, and this process's save keeps it."""
    dns.answers[SRC] = ["192.0.2.5"]
    _addresses(SRC)                                  # this process: the old one
    with pdb.connect(dns.path) as c:
        pdb.set_state(c, dns_fallback.STATE_KEY, json.dumps({"answers": {
            SRC: {"ips": ["198.51.100.5"], "at": pdb.now() + 60}}, "used": {}}))
        c.commit()
    del dns.answers[SRC]
    assert _addresses(SRC) == ["198.51.100.5"]
    _save(dns)
    assert _state(dns.path)["answers"][SRC]["ips"] == ["198.51.100.5"]


def test_a_damaged_saved_answer_is_no_answer(dns):
    with pdb.connect(dns.path) as c:
        pdb.set_state(c, dns_fallback.STATE_KEY, json.dumps({"answers": {SRC: ["x"]}}))
        c.commit()
    with pytest.raises(socket.gaierror):
        _addresses(SRC)


def test_the_pin_lookups_never_get_a_remembered_address(dns):
    """pin_ips compares DNS's answer with IPAM: an answer that came from
    IPAM, or from before the outage, would confirm IPAM by itself."""
    dns.answers[SRC] = ["192.0.2.5"]
    assert dns_fallback.lookup(SRC) == frozenset({"192.0.2.5"})
    _addresses(SRC)
    del dns.answers[SRC]
    assert dns_fallback.lookup(SRC) == frozenset()


def test_uninstalled_nothing_changes(monkeypatch):
    calls = []
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: calls.append(a) or [])
    dns_fallback.track(SimpleNamespace(librenms_url=f"https://{SRC}", db_path=None))
    assert socket.getaddrinfo(SRC, 443) == [] and calls


# --- TLS keeps the hostname -------------------------------------------------------------

def _certificate(folder, name: str) -> tuple[str, str]:
    """A self-signed certificate for `name` alone (not 127.0.0.1), and its key."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization as ser
    from cryptography.hazmat.primitives.asymmetric import ec

    k, now = ec.generate_private_key(ec.SECP256R1()), datetime.datetime.now(datetime.UTC)
    subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, name)])
    c = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
         .public_key(k.public_key()).serial_number(1)
         .not_valid_before(now - datetime.timedelta(1))
         .not_valid_after(now + datetime.timedelta(1))
         .add_extension(x509.BasicConstraints(True, None), True)
         .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), False)
         .sign(k, hashes.SHA256()))
    cert, key = folder / f"{name}.pem", folder / f"{name}-key.pem"
    cert.write_bytes(c.public_bytes(ser.Encoding.PEM))
    key.write_bytes(k.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8,
                                    ser.NoEncryption()))
    return str(cert), str(key)


@pytest.fixture()
def tls_server(tmp_path):
    """An HTTPS server on 127.0.0.1 whose certificate names SRC, recording
    the SNI name and Host header of each request."""
    cert, key = _certificate(tmp_path, SRC)
    seen: dict[str, list] = {"sni": [], "host": []}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen["host"].append(self.headers.get("Host"))
            body = b'{"status": "ok"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    context.sni_callback = lambda sock, name, ctx: seen["sni"].append(name)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield SimpleNamespace(port=server.server_address[1], cert=cert, seen=seen,
                          folder=tmp_path)
    server.shutdown()
    server.server_close()


def _remember(dns, ip="127.0.0.1"):
    dns.answers[SRC] = [ip]
    _addresses(SRC)
    del dns.answers[SRC]


def test_httpx_keeps_the_hostname_for_tls_and_host(dns, tls_server):
    """What every collector but vSphere's sends through (httpcore)."""
    _remember(dns)
    with httpx.Client(verify=ssl.create_default_context(cafile=tls_server.cert)) as client:
        r = client.get(f"https://{SRC}:{tls_server.port}/api/v0/system")
    assert r.json() == {"status": "ok"}
    assert tls_server.seen["sni"] == [SRC]
    assert tls_server.seen["host"] == [f"{SRC}:{tls_server.port}"]


def test_the_certificate_is_still_checked_against_the_hostname(dns, tls_server):
    """A certificate for another name fails, though the address is right:
    the check is the hostname's, never the address's."""
    other, _ = _certificate(tls_server.folder, "other.example.net")
    _remember(dns)
    with httpx.Client(verify=ssl.create_default_context(cafile=other)) as client:
        with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
            client.get(f"https://{SRC}:{tls_server.port}/")


def test_http_client_keeps_the_hostname_too(dns, tls_server):
    """pyVmomi's path to vCenter (http.client)."""
    _remember(dns)
    conn = http.client.HTTPSConnection(
        SRC, tls_server.port, timeout=10,
        context=ssl.create_default_context(cafile=tls_server.cert))
    try:
        conn.request("GET", "/sdk")
        assert conn.getresponse().status == 200
    finally:
        conn.close()
    assert tls_server.seen["sni"] == [SRC]
    assert tls_server.seen["host"] == [f"{SRC}:{tls_server.port}"]


# --- Ops ------------------------------------------------------------------------------

def test_ops_names_the_source_reached_through_a_remembered_address(clean_env):
    import html

    from fastapi.testclient import TestClient

    import patchbay.web as web

    clean_env.setenv("LIBRENMS_URL", f"https://{SRC}")
    clean_env.setenv("LIBRENMS_TOKEN", "t")
    path = load_settings().db_path
    with pdb.connect(path) as c:
        pdb.init(c)
        pdb.set_state(c, dns_fallback.STATE_KEY, json.dumps({"answers": {}, "used": {
            SRC: {"ok": False, "ip": "192.0.2.5", "from": "remembered",
                  "at": pdb.now() - 120}}}))
        c.commit()
    page = html.unescape(TestClient(web.app).get("/ops").text)
    assert "Reached through a remembered address" in page
    assert "LibreNMS: DNS didn't answer for" in page and "192.0.2.5" in page
    assert "the address it last resolved to" in page and "(2 min ago)" in page


def test_ops_says_nothing_while_dns_answers(clean_env):
    from fastapi.testclient import TestClient

    import patchbay.web as web

    clean_env.setenv("LIBRENMS_URL", f"https://{SRC}")
    clean_env.setenv("LIBRENMS_TOKEN", "t")
    assert "Reached through a remembered address" not in TestClient(web.app).get("/ops").text


def test_a_poll_saves_the_answers(dns, clean_env, monkeypatch):
    """`patchbay poll` installs the wrapper and saves what it learned with
    the poll record; the poll report says when a source was reached
    through a remembered address."""
    import argparse

    from patchbay import cli, poll

    class Reads:
        name = "librenms"

        def configured(self, settings):
            return True

        def collect(self, settings, conn):
            socket.getaddrinfo(SRC, 443)
            return "read"

    clean_env.setenv("PATCHBAY_DB", dns.path)
    clean_env.setenv("LIBRENMS_URL", f"https://{SRC}")
    clean_env.setenv("LIBRENMS_TOKEN", "t")
    monkeypatch.setattr(cli, "available", lambda s: {"librenms": Reads()})
    lines: list[str] = []
    monkeypatch.setattr(poll, "print_line", lambda line, err: lines.append(line))
    dns.answers[SRC] = ["192.0.2.5"]
    assert cli.cmd_poll(argparse.Namespace(source=None)) == 0
    assert _state(dns.path)["answers"][SRC]["ips"] == ["192.0.2.5"]
    del dns.answers[SRC]
    assert cli.cmd_poll(argparse.Namespace(source=None)) == 0
    assert any(f"DNS didn't answer for {SRC}: connected to 192.0.2.5" in line
               for line in lines)
    assert _state(dns.path)["used"][SRC]["from"] == "remembered"


def test_ipaddress_spelling_is_kept_simple():
    assert dns_fallback.ip_text("[2001:DB8::1]") == str(ipaddress.ip_address("2001:db8::1"))
    assert dns_fallback.ip_text("fe80::1%eth0") == "fe80::1"
    assert dns_fallback.ip_text("sw1") is None
