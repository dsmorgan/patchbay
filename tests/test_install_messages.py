"""What a new stack install says (#672): an engine that waits for a login isn't
a failure, the stack's own engines don't count as sources to lose from an env
file, the log names the published port, and Podman gets Podman commands."""

import json
import logging
import socket

import httpx
import pytest
from fastapi.testclient import TestClient

from patchbay import (access, attention, auth, cli, config_backup as cb, db, managed, poll,
                      settings_store as st, sources, stack, stack_health)
from patchbay.collectors import available
from patchbay.config import environment, load_settings

CB_LINK = {"format": 1, "role": "config-backup", "engine": "oxidized",
           "address": "http://config-backup:8888"}
MONITOR_LINK = {"format": 1, "role": "monitor", "engine": "librenms", "account": "patchbay",
                "address": "http://monitor:8000", "token_id": 1, "token": "1|linktoken"}


@pytest.fixture()
def engines(clean_env, tmp_path):
    """Both engines as the stack runs them, with an empty configs folder."""
    link, cbl, configs = tmp_path / "link", tmp_path / "link-cb", tmp_path / "configs"
    for d in (link, cbl, configs):
        d.mkdir()
    (link / "monitor.json").write_text(json.dumps(MONITOR_LINK))
    (cbl / "config-backup.json").write_text(json.dumps(CB_LINK))
    clean_env.setattr(managed, "LINK_DIR", str(link))
    clean_env.setattr(managed, "CONFIG_BACKUP_DIR", str(cbl))
    clean_env.setattr(cb, "CONFIGS_DIR", str(configs))
    clean_env.setenv("PATCHBAY_AUTH", "password")
    clean_env.setenv("PATCHBAY_PASSWORD_HASH", auth.hash_password("pw"))
    clean_env.delenv("container", raising=False)
    return clean_env


@pytest.fixture()
def conn(engines):
    with db.connect(environment()["PATCHBAY_DB"]) as c:
        db.init(c)
        c.commit()
        st.ensure(c, environment())
        yield c


def _devices(conn, *names):
    st.change_devices(conn, environment(), "operator", lambda doc: {
        **doc, "devices": [{"name": n, "address": f"192.0.2.{i + 10}"} for i, n in enumerate(names)]})


def _logins(conn, entered=None):
    st.change_logins(conn, environment(), "operator", lambda doc, saved: ({
        **doc, "logins": [{"name": "switches", "user": "backup"}],
        "device_logins": [{"device": "sw1", "login": "switches", "model": "ios"}]},
        entered or {}))


def _refused(*a, **k):
    try:
        raise ConnectionRefusedError(61, "Connection refused")
    except OSError as e:
        raise httpx.ConnectError("[Errno 61] Connection refused") from e


def _unresolved(*a, **k):
    try:
        raise socket.gaierror(8, "nodename nor servname provided")
    except OSError as e:
        raise httpx.ConnectError("name or service not known") from e


def _waiting(conn):
    return cb.waiting(conn, environment(), load_settings())


# --- the engine that waits ---------------------------------------------------------

def test_what_the_engine_waits_for(conn):
    assert _waiting(conn) == cb.Waiting("Waiting for your first device", login=False)
    _devices(conn, "sw1")
    assert _waiting(conn).text == "Waiting for a login: no device has a config backup login yet"
    _logins(conn)
    assert _waiting(conn) == cb.Waiting(
        "Waiting for a login: switches has no saved password", login=True)
    _logins(conn, {"switches": "a-password"})
    assert _waiting(conn) is None          # there is a device to back up


def test_patchbay_never_calls_it_waiting_when_it_cant_tell(conn, engines, tmp_path):
    from pathlib import Path

    (Path(cb.CONFIGS_DIR) / "config").write_text("---\nmodel: ios\n")   # hand-written
    assert _waiting(conn) is None
    engines.setattr(cb, "CONFIGS_DIR", str(tmp_path / "gone"))
    assert _waiting(conn) is None


def test_only_a_refused_connection_is_expected():
    for fail, expected in ((_refused, True), (_unresolved, False)):
        with pytest.raises(httpx.ConnectError) as e:
            fail()
        assert cb.refused(e.value) is expected
    assert not cb.refused(httpx.ReadTimeout("slow"))


def _run_poll(conn, monkeypatch, reader):
    from patchbay.collectors import oxidized

    monkeypatch.setattr(oxidized, "poll_reader", reader)
    settings = load_settings()
    only = {"oxidized": available(settings)["oxidized"]}
    report = poll.Report()
    cycle = poll.run_cycle(conn, settings, only, report,
                           configured=list(available(settings)), full=True)
    return cycle, report.lines


def test_a_poll_of_a_waiting_engine_is_no_failure(conn, engines):
    _devices(conn, "sw1")
    cycle, lines = _run_poll(conn, engines, _refused)
    assert cycle.ok
    assert "[wait] oxidized: Waiting for a login: no device has a config backup login yet" in lines
    assert not any(l.startswith("[fail] oxidized") for l in lines)
    fresh = attention.source_freshness(conn, load_settings())
    assert "oxidized" not in fresh and "librenms" in fresh      # no stale alert, no old age


def test_any_other_error_still_fails(conn, engines):
    cycle, lines = _run_poll(conn, engines, _unresolved)
    assert not cycle.ok and any(l.startswith("[fail] oxidized") for l in lines)
    assert "oxidized" in attention.source_freshness(conn, load_settings())


def test_a_refused_connection_fails_once_a_device_has_a_login(conn, engines):
    _devices(conn, "sw1")
    _logins(conn, {"switches": "a-password"})
    cycle, lines = _run_poll(conn, engines, _refused)
    assert not cycle.ok and any(l.startswith("[fail] oxidized") for l in lines)


def test_data_from_before_stays_listed_while_it_waits(conn, engines):
    db.record_source_success(conn, "oxidized", db.now() - 7200, db.now() - 7200)
    conn.commit()
    _run_poll(conn, engines, _refused)
    assert attention.source_freshness(conn, load_settings())["oxidized"].stale


def _card(monkeypatch, conn, handler):
    def make(settings, name, base):
        return httpx.Client(transport=httpx.MockTransport(handler), base_url=base)
    monkeypatch.setattr(stack_health, "_client", make)
    settings = load_settings()
    return next(r for r in stack_health.rows(
        settings, ["[fail] oxidized: [Errno 61] Connection refused"],
        waiting=cb.waiting(conn, environment(), settings)) if r["role"] == "config-backup")


def test_ops_says_what_the_engine_waits_for(conn, engines):
    row = _card(engines, conn, _refused)
    assert row["state"] == "ok" and row["errors"] == [] and row["next"] is None
    assert row["parts"] == [{"name": "Nodes", "state": "ok",
                             "text": "no devices yet, so nothing to back up"}]
    _devices(conn, "sw1")
    row = _card(engines, conn, _refused)
    assert row["state"] == "waiting" and row["errors"] == [] and row["next"] is None
    assert row["parts"][0]["text"] == ("Waiting for a login: no device has a config backup "
                                       "login yet")
    row = _card(engines, conn, _unresolved)
    assert row["state"] == "fail" and row["errors"]


@pytest.fixture()
def client(conn):
    from patchbay import web

    with TestClient(web.app, follow_redirects=False) as c:
        c.cookies.set(auth.SESSION_COOKIE, auth.session_token(load_settings(), "operator"))
        yield c


def test_settings_and_ops_show_the_wait_with_a_link(client, conn, engines):
    _devices(conn, "sw1")
    _run_poll(conn, engines, _refused)
    engines.setattr(stack_health, "_client", lambda settings, name, base: httpx.Client(
        transport=httpx.MockTransport(_refused), base_url=base))
    for path in ("/settings/sources", "/ops/stack-health"):
        page = client.get(path).text
        assert "Waiting for a login: no device has a config backup login yet" in page
        assert 'href="/settings/logins">Settings &gt; Logins</a>' in page
    _logins(conn, {"switches": "a-password"})
    assert "Waiting for a login" not in client.get("/settings/sources").text


# --- sources that an env file never had -----------------------------------------------

def _polls(conn, env=None):
    """What a poll records of its sources, as poll.run_cycle does."""
    settings = load_settings()
    st.record_managed_only(conn, settings)
    db.save_configured_sources(conn, available(settings))
    conn.commit()


def test_engines_of_the_stack_alone_are_nothing_to_hold(conn):
    for _ in range(3):
        _polls(conn)
    assert st.why_not_moved(conn, environment()) is None
    assert st.starts_empty(conn, environment())


def test_the_first_poll_counts_even_before_it_ends(conn):
    st.record_managed_only(conn, load_settings())
    db.record_source_success(conn, "librenms", db.now())
    conn.commit()           # the data is in, the poll's record isn't yet
    assert st.why_not_moved(conn, environment()) is None


def test_a_source_of_the_pollers_env_file_is_still_caught(conn, engines):
    """The poller has LIBRENMS_URL, the web service doesn't: also after a
    Poll from the web service, which sees the managed engine only."""
    engines.setenv("LIBRENMS_URL", "http://librenms.example.net")
    engines.setenv("LIBRENMS_TOKEN", "t")
    _polls(conn)
    engines.delenv("LIBRENMS_URL")
    engines.delenv("LIBRENMS_TOKEN")
    for _ in range(3):
        held = st.why_not_moved(conn, environment(), {"librenms", "oxidized"})
        assert held and held.without == ("librenms",)
        _polls(conn)


def test_a_record_from_an_earlier_release_keeps_holding(conn):
    db.save_configured_sources(conn, ["librenms", "oxidized"])
    conn.commit()
    _polls(conn)
    assert st.why_not_moved(conn, environment()).without == ("librenms", "oxidized")


def test_a_typed_address_of_the_built_in_engine_isnt_the_stacks_alone(conn, engines):
    engines.setenv("OXIDIZED_URL", "http://config-backup:8888")
    _polls(conn)
    engines.delenv("OXIDIZED_URL")
    assert st.why_not_moved(conn, environment()).without == ("oxidized",)


def test_the_start_log_uses_the_words_of_settings(conn, engines, capsys):
    db.save_configured_sources(conn, ["librenms"])
    conn.commit()
    cli._start_settings()
    err = capsys.readouterr().err
    assert "[warn] Your built-in sources are still in your env file. patchbay has polled" in err
    assert "go on with the managed engine" in err


def test_a_new_install_logs_nothing_about_an_env_file(conn, capsys):
    _polls(conn)
    cli._start_settings()
    assert "env file" not in capsys.readouterr().err


# --- the port in the log --------------------------------------------------------------

def _running_line(scheme="http"):
    record = logging.LogRecord("uvicorn.error", logging.INFO, "", 0,
                               "Uvicorn running on %s://%s:%d (Press CTRL+C to quit)",
                               (scheme, "0.0.0.0", 8080), None)
    record.color_message = "coloured %s://%s:%d"
    return record


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_the_stacks_log_names_the_published_port(clean_env, scheme):
    record = _running_line(scheme)
    assert cli._PublishedPort().filter(record)
    assert record.getMessage() == (
        f"patchbay is listening. Open {scheme}://<this host>:8113 (8080 is only inside the "
        "container; if you published another port than 8113, use yours)")
    assert not hasattr(record, "color_message")


def test_outside_the_stack_uvicorn_keeps_its_line(clean_env):
    logger = logging.getLogger("uvicorn.error")
    before = list(logger.filters)
    cli._name_the_published_port()
    assert logger.filters == before
    clean_env.setenv("PATCHBAY_STACK", "2")
    try:
        cli._name_the_published_port()
        cli._name_the_published_port()
        assert len(logger.filters) == len(before) + 1
    finally:
        logger.filters[:] = before


def test_other_lines_pass(clean_env):
    record = logging.LogRecord("uvicorn.error", logging.INFO, "", 0,
                               "Application startup complete.", (), None)
    assert cli._PublishedPort().filter(record)
    assert record.getMessage() == "Application startup complete."


# --- Podman ---------------------------------------------------------------------------

def test_podman_pages_name_no_compose_command(client, conn, engines):
    engines.setattr(stack_health, "_client", lambda settings, name, base: httpx.Client(
        transport=httpx.MockTransport(_unresolved), base_url=base))
    docker = client.get("/ops/stack-health").text
    assert "docker compose ps" in docker and "journalctl --user" in docker
    engines.setenv("container", "podman")
    podman = client.get("/ops/stack-health").text
    assert "journalctl --user -u patchbay-config-backup -e" in podman
    assert "docker compose" not in podman


def _password_block(**signin):
    from patchbay import web

    env = web.templates.env
    template = env.get_template("_settings_access.html")
    return "".join(template.blocks) or template.render(
        signin={"choices": [], **signin}, password_note=None, session_note=None,
        mcp={"env": False, "signed_in": False, "exists": False}, env_file=".env")


@pytest.mark.parametrize("changeable", [True, False])
def test_the_set_password_command_fits_the_runtime(clean_env, changeable):
    docker = "docker compose exec patchbay patchbay access set-password"
    assert docker in _password_block(changeable=changeable)
    clean_env.setenv("container", "podman")
    said = _password_block(changeable=changeable)
    assert "podman exec -it patchbay patchbay access set-password" in said
    assert "docker compose" not in said


def test_podman_shows_only_the_units_engine_credential_commands(clean_env):
    from patchbay import rotation, web

    def block():
        return web.templates.env.get_template("_engine_credentials.html").render(
            engine_db={"ago": None, "reset": rotation.RESET, "reset_units": rotation.RESET_UNITS},
            rotation={"signed_in": True, "token": None, "db": None,
                      "restart": rotation.RESTART, "restart_units": rotation.RESTART_UNITS})

    assert "docker compose restart monitor" in block() and "docker compose stop" in block()
    clean_env.setenv("container", "podman")
    said = block()
    assert "systemctl --user restart patchbay-monitor" in said
    assert "podman run --rm -i" in said and "docker compose" not in said


def test_podman_wizard_setup_and_old_stack_file(clean_env, tmp_path):
    from patchbay import web

    assert stack.update_again({}) == ("Download the stack file of this release again, then run "
                                      "`docker compose up -d`.")
    said = stack.update_again({"container": "podman"})
    assert "systemctl --user restart patchbay" in said and "docker" not in said
    env = web.templates.env
    for podman, want in (("", "docker compose logs patchbay"), ("podman", "podman logs patchbay")):
        clean_env.setenv("container", podman)
        source = env.loader.get_source(env, "setup.html")[0]
        line = source[source.index("container log ("):source.index("and choose a password")]
        assert want in env.from_string(line).render()


def test_podman_setup_lines_in_the_log(clean_env, capsys):
    clean_env.setenv("PATCHBAY_STACK", "2")
    clean_env.setenv("container", "podman")
    clean_env.setattr(access, "issue_code", lambda conn: "4F7K-92QM")
    import types
    cli._announce_setup(types.SimpleNamespace(
        setup=True, db_path=environment()["PATCHBAY_DB"], tls_mode="off"), 8080)
    out = capsys.readouterr().out
    assert "PublishPort=" in out and "PATCHBAY_PORT" not in out
    assert "podman exec -it patchbay patchbay access set-password" in out
