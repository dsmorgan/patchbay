"""`patchbay healthcheck`, the image's HEALTHCHECK (#329): it asks /healthz
in the web container, with the web service's port and scheme, and passes in
the poller container, which has no listener."""

import http.server
import ssl
import subprocess
import threading

import pytest

from patchbay import cli, healthcheck


def proc_tree(tmp_path, *cmdlines):
    """A fake /proc with one process per command line."""
    for n, argv in enumerate(cmdlines, 1):
        d = tmp_path / str(n)
        d.mkdir()
        (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    (tmp_path / "self").mkdir()
    return str(tmp_path)


WEB = ["/app/.venv/bin/python", "/app/.venv/bin/patchbay", "web", "--host", "0.0.0.0",
       "--port", "8080"]
POLLER = ["/app/.venv/bin/python", "/app/.venv/bin/patchbay", "poller"]


def test_commands_finds_the_patchbay_subcommands(tmp_path):
    root = proc_tree(tmp_path, ["sh", "docker-entrypoint.sh"], WEB,
                     ["python", "-m", "patchbay", "poll"],
                     ["/usr/bin/patchbay", "--version"])
    assert healthcheck.commands(root) == [
        ["web", "--host", "0.0.0.0", "--port", "8080"], ["poll"]]


def test_the_role_is_web_poller_or_neither():
    assert healthcheck.role([["poll"], ["web", "--port", "1"]])[0] == "web"
    assert healthcheck.role([["poll"], ["poller"]])[0] == "poller"
    assert healthcheck.role([["poll"]]) == ("", [])


@pytest.mark.parametrize("words, want", [
    (["web"], ("127.0.0.1", 8080)),
    (["web", "--host", "0.0.0.0", "--port", "8080"], ("127.0.0.1", 8080)),
    (["web", "--host", "0.0.0.0", "--port", "8113"], ("127.0.0.1", 8113)),
    (["web", "--port=9000", "--host=::"], ("127.0.0.1", 9000)),
    (["web", "--host", "192.0.2.5"], ("192.0.2.5", 8080)),
    (["web", "--host", "2001:db8::5", "--port", "81"], ("[2001:db8::5]", 81)),
])
def test_listen_address_is_what_the_web_service_was_given(words, want):
    assert healthcheck.listen_address(words) == want


class Health(http.server.BaseHTTPRequestHandler):
    code = 200
    paths: list = []
    hosts: list = []

    def do_GET(self):
        Health.paths.append(self.path)
        Health.hosts.append(self.headers["Host"])
        self.send_response(Health.code)
        self.end_headers()
        self.wfile.write(b"ok" if Health.code == 200 else b"stale")

    def log_message(self, *a):
        pass


@pytest.fixture()
def server(tmp_path):
    Health.code, Health.paths, Health.hosts = 200, [], []
    servers = []

    def start(tls=False):
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Health)
        if tls:
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                 "-subj", "/CN=patchbay.example.net", "-keyout", str(tmp_path / "k.pem"),
                 "-out", str(tmp_path / "c.pem")], check=True, capture_output=True)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(tmp_path / "c.pem", tmp_path / "k.pem")
            httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        servers.append(httpd)
        return httpd.server_address[1]
    yield start
    for s in servers:
        s.shutdown()
        s.server_close()


def web(port):
    return [["web", "--host", "0.0.0.0", "--port", str(port)]]


def test_plain_http_web_is_healthy(server):
    ok, _ = healthcheck.check(web(server()), "off")
    assert ok and Health.paths == ["/healthz"]
    assert Health.hosts[0].startswith("127.0.0.1:")     # always on the allowlist


def test_a_stale_poller_makes_the_web_container_unhealthy(server):
    port = server()
    Health.code = 503
    ok, why = healthcheck.check(web(port), "off")
    assert not ok and "503" in why


def test_nothing_listening_is_unhealthy():
    ok, _ = healthcheck.check(web(1), "off")      # port 1: refused
    assert not ok


def test_tls_direct_with_a_self_signed_certificate_is_healthy(server):
    ok, why = healthcheck.check(web(server(tls=True)), "direct")
    assert ok, why


def test_tls_direct_does_not_speak_plain_http(server):
    ok, _ = healthcheck.check(web(server(tls=True)), "off")
    assert not ok


def test_the_poller_container_is_healthy_without_a_listener():
    ok, _ = healthcheck.check([["poller"], ["poll"]], "off")
    assert ok


def test_an_unknown_role_passes():
    ok, _ = healthcheck.check([["mcp"]], "off")
    assert ok


def test_the_subcommand_reads_tls_from_the_settings(server, clean_env, tmp_path, monkeypatch, capsys):
    port = server(tls=True)
    clean_env.setenv("PATCHBAY_TLS", "direct")
    monkeypatch.setattr(healthcheck, "commands", lambda *a: web(port))
    assert cli.main(["healthcheck"]) == 0
    monkeypatch.setattr(healthcheck, "commands", lambda *a: [["poller"]])
    assert cli.main(["healthcheck"]) == 0
    Health.code = 503
    monkeypatch.setattr(healthcheck, "commands", lambda *a: web(port))
    assert cli.main(["healthcheck"]) == 1
