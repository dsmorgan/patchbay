"""The `patchbay` entry points run through `cli.main`, as the image's CMD and
the compose files call them: the refusals that keep `web` from serving a
misconfigured site, the guard that keeps `demo` off a polled database, and
`show` and `snapshot`. `poll`, `poller`, and `backup` have their own files."""

from __future__ import annotations

import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from patchbay import cli
from patchbay import db as pdb


@pytest.fixture()
def no_serve(monkeypatch):
    """`web` must refuse before it serves: a refusal that regressed would
    otherwise start uvicorn and hang the test."""
    def serve(*a, **k):
        raise AssertionError("patchbay web started serving")
    monkeypatch.setitem(sys.modules, "uvicorn",
                        types.SimpleNamespace(run=serve, Server=serve, Config=serve))


def _web(capsys) -> tuple[int, str]:
    rc = cli.main(["web", "--host", "127.0.0.1", "--port", "8080"])
    return rc, capsys.readouterr().err


def test_web_refuses_an_unknown_auth_mode(clean_env, no_serve, capsys):
    clean_env.setenv("PATCHBAY_AUTH", "ldap")
    rc, err = _web(capsys)
    assert rc == 2
    assert "PATCHBAY_AUTH='ldap'" in err and "none, password, or oidc" in err


def test_web_refuses_password_mode_without_a_password(clean_env, no_serve, capsys):
    clean_env.setenv("PATCHBAY_AUTH", "password")
    rc, err = _web(capsys)
    assert rc == 2
    assert "PATCHBAY_PASSWORD_HASH" in err


def test_web_refuses_oidc_and_names_each_missing_setting(clean_env, no_serve, capsys):
    clean_env.setenv("PATCHBAY_AUTH", "oidc")
    clean_env.setenv("PATCHBAY_OIDC_CLIENT_ID", "patchbay")
    clean_env.setenv("PATCHBAY_OIDC_AUTH_URL", "https://idp.example.net/authorize")
    rc, err = _web(capsys)
    assert rc == 2
    assert "PATCHBAY_OIDC_CLIENT_SECRET" in err and "PATCHBAY_OIDC_TOKEN_URL" in err
    assert "PATCHBAY_OIDC_CLIENT_ID" not in err and "PATCHBAY_OIDC_AUTH_URL" not in err


def test_web_refuses_an_unknown_tls_mode(clean_env, no_serve, capsys):
    clean_env.setenv("PATCHBAY_TLS", "proxy")
    rc, err = _web(capsys)
    assert rc == 2
    assert "PATCHBAY_TLS='proxy'" in err and "off or direct" in err


def test_web_refuses_direct_tls_without_readable_pem_files(clean_env, no_serve,
                                                           capsys, tmp_path):
    clean_env.setenv("PATCHBAY_TLS", "direct")
    rc, err = _web(capsys)
    assert rc == 2 and "PATCHBAY_TLS_CERT" in err
    cert = tmp_path / "cert.pem"
    cert.write_text("not checked here")
    clean_env.setenv("PATCHBAY_TLS_CERT", str(cert))
    clean_env.setenv("PATCHBAY_TLS_KEY", str(tmp_path / "missing.pem"))
    rc, err = _web(capsys)
    assert rc == 2 and "PATCHBAY_TLS_KEY" in err


def _polled_db(path) -> None:
    """A database a real poll built: no demo marker."""
    with pdb.connect(str(path)) as c:
        pdb.init(c)
        pdb.upsert_device(c, name="polled-sw9", source="librenms")


def _devices(path) -> set[str]:
    with pdb.connect(str(path)) as c:
        return {r[0] for r in c.execute("SELECT name FROM devices")}


def test_demo_never_overwrites_a_polled_database_without_force(clean_env, tmp_path, capsys):
    path = tmp_path / "patchbay.db"
    _polled_db(path)
    assert cli.main(["demo", "--db", str(path)]) == 2
    assert "not a demo database" in capsys.readouterr().err
    assert _devices(path) == {"polled-sw9"}         # left as it was
    assert cli.main(["demo", "--db", str(path), "--force"]) == 0
    assert "polled-sw9" not in _devices(path)
    with pdb.connect(str(path)) as c:
        from patchbay import demo
        assert pdb.get_state(c, demo.MARKER) == "1"


def test_demo_guards_a_file_that_is_not_a_database(clean_env, tmp_path, capsys):
    path = tmp_path / "notes.db"
    precious = "precious, and not SQLite\n" * 100
    path.write_text(precious)
    assert cli.main(["demo", "--db", str(path)]) == 2
    assert path.read_text() == precious


def test_demo_rewrites_its_own_database(clean_env, tmp_path, capsys):
    path = tmp_path / "demo.db"
    assert cli.main(["demo", "--db", str(path)]) == 0
    first = _devices(path)
    assert first
    assert cli.main(["demo", "--db", str(path)]) == 0   # a demo DB needs no --force
    assert _devices(path) == first
    assert f"demo network written to {path}" in capsys.readouterr().out


def test_show_prints_a_table(clean_env, tmp_path, capsys):
    path = tmp_path / "test.db"
    with pdb.connect(str(path)) as c:
        pdb.init(c)
        pdb.upsert_device(c, name="core1", source="librenms", mgmt_ip="192.0.2.1")
    clean_env.setenv("PATCHBAY_DB", str(path))
    assert cli.main(["show", "devices"]) == 0
    out, err = capsys.readouterr()
    assert out.split() == ["core1", "192.0.2.1", "-", "-", "librenms"]
    assert "(1 devices)" in err


def test_show_rejects_an_unknown_table(clean_env, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["show", "secrets"])
    assert e.value.code == 2


def test_snapshot_reports_a_failed_delivery(clean_env, tmp_path, monkeypatch, capsys):
    from patchbay import snapshot

    def write(settings, out):
        raise snapshot.DeliveryError("share offline")
    monkeypatch.setattr(snapshot, "write_snapshot", write)
    assert cli.main(["snapshot"]) == 1
    assert "delivery failed: share offline" in capsys.readouterr().err


def test_main_restores_the_umask_after_a_refusal(clean_env, no_serve, capsys):
    clean_env.setenv("PATCHBAY_AUTH", "ldap")
    old = os.umask(0o022)
    try:
        assert cli.main(["web"]) == 2
        assert os.umask(0o022) == 0o022
    finally:
        os.umask(old)


def test_snapshot_without_the_web_extra_names_it(clean_env, tmp_path):
    """#657: it ended in a traceback. markupsafe comes with the extra's jinja2."""
    code = ("import sys; sys.modules['markupsafe'] = None; "
            "from patchbay import cli; sys.exit(cli.main(['snapshot']))")
    r = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True,
                       env={"PATH": os.environ.get("PATH", ""), "PATCHBAY_ENV": os.devnull,
                            "PATCHBAY_DB": str(tmp_path / "patchbay.db"),
                            "PYTHONPATH": str(Path(cli.__file__).parents[1])}, timeout=60)
    assert r.returncode == 2, r.stderr
    assert "needs the web extra" in r.stderr and "patchbay[web] @ git+" in r.stderr
    assert "Traceback" not in r.stderr
