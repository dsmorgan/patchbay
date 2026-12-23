"""What a new stack install says (#672): an engine that waits for a login isn't
a failure, the stack's own engines don't count as sources to lose from an env
file, the log names the published port, and Podman gets Podman commands."""

import json
import logging
import os
import socket
import sqlite3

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
        "Waiting for a login: the login switches has no saved password", login=True)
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
        "patchbay is ready on port 8113 (8080 is only inside the container)")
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


# -- what another service's environment gave stays held (#672 review) --------

def _own_librenms(env):
    env.setenv("LIBRENMS_URL", "http://librenms.example.net")
    env.setenv("LIBRENMS_TOKEN", "t")


def _no_librenms(env):
    env.delenv("LIBRENMS_URL", raising=False)
    env.delenv("LIBRENMS_TOKEN", raising=False)


def _unifi(env):
    env.setenv("UNIFI_URL", "https://unifi.example.net")
    env.setenv("UNIFI_API_KEY", "k")


def test_the_pollers_librenms_holds_before_its_first_poll(conn, engines):
    """The web Poll button runs first; the poller has only started, before
    anyone set a password."""
    engines.setenv("PATCHBAY_AUTH", "none")
    _polls(conn)                        # the web service, which lacks it
    _own_librenms(engines)
    st.ensure(conn, environment())      # the poller's start
    _no_librenms(engines)
    engines.setenv("PATCHBAY_AUTH", "password")
    held = st.why_not_moved(conn, environment())
    assert held and held.without == ("librenms",)
    assert not st.starts_empty(conn, environment())


def test_the_pollers_start_moves_its_own_librenms(conn, engines):
    """The same with the password set: the poller's start moves it."""
    _polls(conn)
    _own_librenms(engines)
    st.ensure(conn, environment())
    assert [e["source"] for e in st.read(conn).doc["sources"]] == ["librenms"]


def test_the_poller_cant_move_without_what_web_had(conn, engines):
    """Web has LibreNMS and UniFi in env, the poller only UniFi, and the
    poller polls the managed LibreNMS before anyone sets a password."""
    engines.setenv("PATCHBAY_AUTH", "none")
    _own_librenms(engines)
    _unifi(engines)
    st.ensure(conn, environment())      # web starts
    _no_librenms(engines)
    st.ensure(conn, environment())      # the poller starts
    _polls(conn)
    engines.setenv("PATCHBAY_AUTH", "password")
    st.ensure(conn, environment())      # the poller's next poll
    assert "sources" not in st.read(conn).doc
    assert st.why_not_moved(conn, environment()).without == ("librenms",)


def test_a_missing_link_file_doesnt_make_an_env_source_the_stacks(conn, engines, tmp_path):
    _own_librenms(engines)
    st.ensure(conn, environment())      # the poller
    _no_librenms(engines)
    link = tmp_path / "link" / "monitor.json"
    saved = link.read_text()
    link.unlink()
    _polls(conn)                        # a web poll without the engine
    link.write_text(saved)
    _polls(conn)                        # and one with it
    db.record_source_success(conn, "librenms", db.now())
    db.save_configured_sources(conn, ["librenms"])
    conn.commit()
    assert st.why_not_moved(conn, environment()).without == ("librenms",)


def test_a_typed_engine_address_is_noted_by_the_poll_too(conn, engines):
    engines.setenv("OXIDIZED_URL", "http://config-backup:8888")
    st.record_managed_only(conn, load_settings())
    conn.commit()
    assert st._names_in(conn, st.ENV_SOURCES) == {"oxidized"}


def test_a_busy_database_moves_nothing(conn, engines):
    _unifi(engines)
    other = db.connect(environment()["PATCHBAY_DB"])
    with other as holder:
        holder.execute("BEGIN IMMEDIATE")
        conn.execute("PRAGMA busy_timeout = 0")
        with pytest.raises(sqlite3.OperationalError):
            st.ensure(conn, environment())
        holder.rollback()
    conn.rollback()
    assert "sources" not in st.read(conn).doc


def test_going_on_without_a_source_clears_what_was_noted(conn, engines):
    engines.setenv("PATCHBAY_AUTH", "none")
    _own_librenms(engines)
    st.ensure(conn, environment())
    _polls(conn)
    _no_librenms(engines)
    engines.setenv("PATCHBAY_AUTH", "password")
    _unifi(engines)
    held = st.why_not_moved(conn, environment())
    assert held and held.without == ("librenms",)
    st.start_without(conn, environment(), "operator", held.without)
    assert "unifi" in [e["source"] for e in st.read(conn).doc["sources"]]
    assert st._names_in(conn, st.ENV_SOURCES) == set()


# -- a password that can't be read, and the pages that show a wait ------------

def _lose_the_key(env):
    os.remove(st.Vault(environment()).path)


def test_a_password_that_cant_be_read_is_a_fault_not_a_wait(conn, engines, monkeypatch):
    _devices(conn, "sw1")
    _logins(conn, {"switches": "s3cret-pw"})
    _lose_the_key(engines)
    found = cb.waiting(conn, environment(), load_settings())
    assert found and found.broken
    assert "can't read the saved password of the login switches" in found.text
    lines = _run_poll(conn, monkeypatch, _refused)[1]
    assert any(l.startswith("[fail] oxidized: patchbay can't read") for l in lines)
    assert "oxidized" not in db.waiting_sources(conn)
    card = _card(monkeypatch, conn, _refused)
    assert card["state"] == "warn" and card["next"]
    assert any(p["logins"] and p["state"] == "warn" for p in card["parts"])


def test_paused_backups_say_only_that(conn):
    _devices(conn, "sw1")
    _logins(conn, {"switches": "s3cret-pw"})
    st.change_logins(conn, environment(), "operator", lambda doc, saved: (
        {**doc, "device_logins": [{**e, "paused": True} for e in doc["device_logins"]]}, {}))
    found = _waiting(conn)
    assert found.text == "Backups are paused for every device" and found.paused


def _nodes(*statuses, age):
    now = 1_000_000.0
    nodes = [{"name": f"sw{i}", "status": s, "time": "never"} for i, s in enumerate(statuses)]
    out = stack_health._config_backup_nodes(
        {"parts": [], "problems": [], "last_work": None}, nodes, now, now - age)
    return out["parts"][0], out["problems"]


def test_the_first_backup_not_run_yet_is_no_problem():
    part, problems = _nodes("never", age=60)
    assert part == {"name": "Nodes", "state": "ok",
                    "text": "the first backup hasn't run yet (1 device)"}
    assert not problems
    part, problems = _nodes("success", "never", age=60)
    assert part["text"] == "1 of 2 backed up, 1 waiting for a first backup" and not problems


@pytest.mark.parametrize("status, age", [("never", 7200), ("no_connection", 60)])
def test_a_backup_that_is_late_or_failed_warns(status, age):
    part, problems = _nodes(status, age=age)
    assert part["state"] == "warn"
    assert problems == ["1 of 1 device has no good backup (see Configs for which)"]


def _engine_waits(conn, monkeypatch):
    _devices(conn, "sw1")
    _run_poll(conn, monkeypatch, _refused)


def test_configs_and_the_top_bar_say_what_it_waits_for(conn, client, monkeypatch):
    from patchbay import web

    _engine_waits(conn, monkeypatch)
    monkeypatch.setattr(web, "_ox_client", _refused)
    page = client.get("/configs").text
    assert "Waiting for a login: no device has a config backup login yet" in page
    assert "Oxidized unreachable" not in page
    assert "config backups are waiting for a login" in page


def test_the_top_bar_asks_nothing_without_a_device(conn, client, monkeypatch):
    _run_poll(conn, monkeypatch, _refused)
    assert "config backups are waiting" not in client.get("/configs").text


def test_the_snapshot_and_mcp_say_what_it_waits_for(conn, monkeypatch):
    from patchbay import config_view, mcp_server, snapshot, web

    _engine_waits(conn, monkeypatch)
    monkeypatch.setattr(web, "_ox_client", _refused)
    html = snapshot.generate(load_settings())
    assert "Waiting for a login: no device has a config backup login yet." in html
    assert "configs unavailable" not in html
    monkeypatch.setattr(config_view, "ox_nodes", _refused)
    answer = mcp_server.config_changes()
    assert answer.oxidized == "waiting"
    assert answer.oxidized_problem.startswith("Waiting for a login:")


def test_the_wizard_keeps_login_links_in_setup(conn, client, monkeypatch):
    _devices(conn, "sw1")
    _logins(conn)
    _run_poll(conn, monkeypatch, _refused)
    db.set_state(conn, "setup_wizard", json.dumps({"steps": {}, "finished": False}))
    conn.commit()
    first = client.get("/setup/wizard/device")
    assert first.status_code == 200 and "Edit the login switches" in first.text
    last = client.get("/setup/wizard/finish").text
    assert 'href="/setup/wizard/device#logins"' in last
    assert 'href="/settings/logins"' not in last.split("<main", 1)[-1]


def test_podman_isnt_told_about_patchbay_data(conn, client, engines):
    from patchbay import web

    db.set_state(conn, "setup_wizard", json.dumps({"steps": {}, "finished": False}))
    conn.commit()
    assert "PATCHBAY_DATA" in client.get("/setup/wizard/finish").text
    engines.setenv("container", "podman")
    assert "PATCHBAY_DATA" not in client.get("/setup/wizard/finish").text


@pytest.mark.parametrize("stacked", [True, False])
def test_the_bare_command_shows_only_outside_the_stack(clean_env, stacked):
    from patchbay import web

    if stacked:
        clean_env.setenv("PATCHBAY_STACK", "2")
    else:
        clean_env.delenv("container", raising=False)
    for changeable in (True, False):
        html = web.templates.env.get_template("_settings_access.html").render(
            signin={"changeable": changeable, "on": False}, password_note=None, session_note=None,
            env_file=".env", mcp={}, signed_in=True)
        assert ("<pre>patchbay access set-password</pre>" in html) is not stacked
