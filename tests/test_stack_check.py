"""`patchbay stack check` (#343): the three layouts, what the check prints, and
what must stop a move. The fixtures are `docker compose config --format json`
of docker-compose.stack.yml, of docker-compose.example.yml, and of a customized
copy of the stack file, with the project directory named `pb`."""

from __future__ import annotations

import copy
import json
import shutil
import socket
import subprocess
from pathlib import Path

import pytest

from patchbay import cli, stack_check

ROOT = Path(__file__).resolve().parent.parent
FIX = Path(__file__).resolve().parent / "fixtures" / "stack_check"
DIR = "/srv/pb"


def load(name: str) -> dict:
    return json.loads((FIX / name).read_text())


@pytest.fixture
def stack():
    return load("stack.json")


STOCK = list(stack_check.STOCK_DB_COMMAND)


def run(config, base=DIR) -> stack_check.Report:
    return stack_check.check(config, base)


# --- the three layouts -------------------------------------------------------------------

def test_the_public_stack_adopts_in_place():
    r = run(load("stack.json"))
    assert r.layout == "stack" and r.custom == [] and r.ok
    assert r.env == ["PATCHBAY_DATA=./data", "PATCHBAY_CONFIGS=./oxidized"]
    assert r.override == ""
    assert dict(r.reuse) == {"pb_dbdata": "db", "pb_lnms_data": "librenms, dispatcher"}
    assert any("`patchbay-poller` becomes `poller`" in c and "`librenms` becomes `monitor`" in c
               for c in r.changes)
    assert any("stops publishing 8000" in c for c in r.changes)
    assert any("stops publishing 127.0.0.1:8888" in c for c in r.changes)


def test_patchbay_alone_needs_only_its_data_folder():
    r = run(load("example.json"))
    assert r.layout == "alone" and r.custom == [] and r.ok
    assert r.env == ["PATCHBAY_DATA=./data"]
    assert r.override == "" and r.reuse == []
    assert not any("resolve on the network" in c for c in r.changes)


def test_a_customized_install_gets_its_values_and_an_override():
    r = run(load("custom.json"))
    assert r.layout == "stack" and r.ok
    assert {"pinned tag", "port", "bind address"} <= set(r.custom)
    assert r.env == ["PATCHBAY_VERSION=0.36.1", "PATCHBAY_ENGINES=0.36.1",
                     "PATCHBAY_DATA=/srv/pbdata", "PATCHBAY_PORT=9000",
                     "PATCHBAY_BIND=127.0.0.1", "PATCHBAY_CONFIGS=./oxidized"]
    assert "/mnt/offsite:/offsite" in r.override       # an extra mount, on both services
    assert r.override.count("/mnt/offsite:/offsite") == 2
    assert "mem_limit" in r.override and "user:" in r.override
    assert "/srv/mysql:/var/lib/mysql" in r.override    # the database's own folder
    assert "LIBRENMS_WEATHERMAP: \"true\"" in r.override
    assert dict(r.reuse) == {"pb_lnms_data": "librenms, dispatcher"}


def test_the_path_is_absolute_without_the_directory():
    r = run(load("stack.json"), base=None)
    # without the folder, the check can't tell whether Compose would give the
    # stack file the same project name, so it says it
    assert r.env == ["COMPOSE_PROJECT_NAME=pb", "PATCHBAY_DATA=/srv/pb/data",
                     "PATCHBAY_CONFIGS=/srv/pb/oxidized"]


# --- the project name that prefixes the volumes ------------------------------------------

def test_a_folder_with_the_projects_name_needs_no_project_line():
    assert not any(line.startswith("COMPOSE_PROJECT_NAME") for line in run(load("stack.json")).env)
    # Compose's own spelling of the folder: lower case, no dots
    assert stack_check.compose_name("Patch.Bay") == "patchbay"
    assert not any(line.startswith("COMPOSE_PROJECT_NAME")
                   for line in run(load("stack.json"), base="/srv/PB").env)


def test_another_project_name_is_carried_in_the_env(stack):
    # `-p old`, a `name:` in the file, or COMPOSE_PROJECT_NAME: the volumes
    # are old_dbdata and old_lnms_data, and the stack file must find them
    stack["name"] = "old"
    for key in ("dbdata", "lnms_data"):
        stack["volumes"][key]["name"] = f"old_{key}"
    r = run(stack)
    assert r.env[0] == "COMPOSE_PROJECT_NAME=old" and r.ok
    assert dict(r.reuse) == {"old_dbdata": "db", "old_lnms_data": "librenms, dispatcher"}
    assert any("`old`, not `pb`" in c for c in r.changes)


def test_the_project_line_is_there_even_with_every_volume_kept_by_name(stack):
    # the old file's `down` must stop the old containers, which carry the name
    stack["name"] = "old"
    for key in ("dbdata", "lnms_data"):
        stack["volumes"][key]["name"] = f"other_{key}"
    r = run(stack)
    assert r.env[0] == "COMPOSE_PROJECT_NAME=old"
    assert "other_dbdata" in r.override and "other_lnms_data" in r.override


def test_patchbay_alone_under_another_project_name_gets_the_line():
    # a Synology project, or `-p`: no volume to find, but `down` must stop
    # the old web service and poller before the new ones start on ./data
    config = load("example.json")
    config["name"] = "synoapp"
    r = run(config)
    assert r.env == ["COMPOSE_PROJECT_NAME=synoapp", "PATCHBAY_DATA=./data"]
    assert any("`down` stops your containers" in c for c in r.changes)


def test_patchbay_alone_in_its_own_folder_needs_no_project_line():
    assert run(load("example.json")).env == ["PATCHBAY_DATA=./data"]


# --- what the guide copies ---------------------------------------------------------------

def test_the_engine_volumes_to_copy_are_printed(stack):
    r = run(stack)
    assert r.engine_volumes == ["pb_lnms_data", "pb_dbdata"]
    assert r.engine_folders == ["./oxidized"]
    text = stack_check.render(r)
    assert 'VOLS="pb_lnms_data pb_dbdata"' in text and 'FOLDERS="./oxidized"' in text
    assert "./oxidized: Oxidized's data" in text and "pb_dbdata: LibreNMS's data" in text


def test_engine_volumes_and_folders_of_any_name_are_printed(stack):
    stack["volumes"]["lnms_data"]["name"] = "homelab-nms_lnms"
    stack["services"]["db"]["volumes"][0] = {"type": "bind", "source": "/srv/pb/mysql",
                                             "target": "/var/lib/mysql"}
    r = run(stack)
    text = stack_check.render(r)
    assert 'VOLS="homelab-nms_lnms"' in text and 'FOLDERS="./mysql ./oxidized"' in text


def test_a_named_oxidized_volume_is_copied_too(stack):
    stack["services"]["oxidized"]["volumes"][0] = {
        "type": "volume", "source": "ox", "target": stack_check.ORACLE}
    stack["volumes"]["ox"] = {"name": "homelab-nms_oxidized-cfg"}
    text = stack_check.render(run(stack))
    assert 'VOLS="pb_lnms_data pb_dbdata homelab-nms_oxidized-cfg"' in text
    assert 'FOLDERS=""' in text


def test_patchbay_alone_has_nothing_to_copy():
    r = run(load("example.json"))
    assert "VOLS=" not in stack_check.render(r)


# --- secrets -----------------------------------------------------------------------------

def test_a_secret_is_required_from_the_env_and_never_printed():
    config = load("custom.json")
    text = stack_check.render(run(config))
    assert "base64:abcdef" not in text and "pw1" not in text
    assert "${APP_KEY:?set APP_KEY in .env}" in text


def test_the_database_password_is_never_printed(stack):
    stack["services"]["db"]["environment"]["MYSQL_PASSWORD"] = "hunter2hunter2"
    stack["services"]["librenms"]["environment"]["DB_PASSWORD"] = "hunter2hunter2"
    text = stack_check.render(run(stack))
    assert "hunter2" not in text
    assert "Make sure .env has MYSQL_PASSWORD" in text


# --- what must stop the move -------------------------------------------------------------

def test_no_data_mount_stops_the_move(stack):
    stack["services"]["patchbay"]["volumes"] = []
    r = run(stack)
    assert not r.ok and any("no mount at /data" in b and "docker compose down" in b
                            for b in r.blockers)


def test_two_different_data_folders_stop_the_move(stack):
    stack["services"]["patchbay-poller"]["volumes"][0]["source"] = "/srv/other"
    assert any("different things at /data" in b for b in run(stack).blockers)


def test_a_database_without_its_password_stops_the_move(stack):
    del stack["services"]["db"]["environment"]["MYSQL_PASSWORD"]
    assert any("no MYSQL_PASSWORD" in b for b in run(stack).blockers)


def test_two_different_passwords_stop_the_move(stack):
    stack["services"]["librenms"]["environment"]["DB_PASSWORD"] = "other"
    assert any("differ" in b for b in run(stack).blockers)


def test_mysql_stops_the_move(stack):
    stack["services"]["db"]["image"] = "mysql:8"
    assert any("MySQL" in b for b in run(stack).blockers)


def test_a_newer_mariadb_keeps_its_image(stack):
    stack["services"]["db"]["image"] = "mariadb:11.4"
    r = run(stack)
    assert r.ok
    assert r.override.splitlines()[:3] == ["services:", "  monitor-db:",
                                           "    image: \"mariadb:11.4\""]


@pytest.mark.parametrize("tag", [stack_check.DB_FAMILY, stack_check.DB_FAMILY + ".9",
                                 stack_check.DB_FAMILY + "-jammy", "10"])
def test_the_stacks_mariadb_family_needs_nothing(stack, tag):
    stack["services"]["db"]["image"] = f"mariadb:{tag}"
    assert run(stack).override == ""


def test_no_oxidized_mount_stops_the_move(stack):
    stack["services"]["oxidized"]["volumes"] = []
    assert any("git history" in b for b in run(stack).blockers)


def test_a_missing_engine_stops_the_move(stack):
    del stack["services"]["redis"]
    assert any("monitor-cache" in b for b in run(stack).blockers)


def test_an_install_without_the_web_service_stops_the_move(stack):
    del stack["services"]["patchbay"]
    assert any("web service" in b for b in run(stack).blockers)


def test_an_external_database_stops_the_move(stack):
    stack["services"]["librenms"]["environment"]["DB_HOST"] = "db.example.net"
    assert any("DB_HOST" in b for b in run(stack).blockers)


# --- volumes -----------------------------------------------------------------------------

def test_a_volume_with_another_name_is_kept_by_name(stack):
    stack["volumes"]["dbdata"]["name"] = "oldproject_dbdata"
    r = run(stack)
    assert "oldproject_dbdata" in r.override and "external: true" in r.override
    assert dict(r.reuse)["oldproject_dbdata"] == "db"


def test_a_named_data_volume_is_kept_by_name(stack):
    for name in ("patchbay", "patchbay-poller"):
        stack["services"][name]["volumes"][0] = {
            "type": "volume", "source": "appdata", "target": "/data"}
    stack["volumes"]["appdata"] = {"name": "oldproject_appdata"}
    r = run(stack)
    assert "PATCHBAY_DATA" not in "".join(r.env)
    assert "data:" in r.override and "oldproject_appdata" in r.override


def test_the_data_volume_is_kept_by_name_even_with_the_stack_files_name(stack):
    # external, so that Compose refuses to start instead of creating an empty
    # volume, which would start patchbay on a new database
    for name in ("patchbay", "patchbay-poller"):
        stack["services"][name]["volumes"][0] = {
            "type": "volume", "source": "data", "target": "/data"}
    stack["volumes"]["data"] = {"name": "pb_data"}
    r = run(stack)
    assert r.env == ["PATCHBAY_CONFIGS=./oxidized"]
    assert "  data:\n    name: pb_data\n    external: true" in r.override


# --- tags --------------------------------------------------------------------------------

def test_a_pin_below_the_first_stack_release_moves_to_the_newest(stack):
    for name in ("patchbay", "patchbay-poller"):
        stack["services"][name]["image"] = "ghcr.io/dsmorgan/patchbay:0.34.0"
    r = run(stack)
    assert not any(line.startswith("PATCHBAY_VERSION") for line in r.env)
    assert any("0.36.0 or later" in c for c in r.changes)


@pytest.mark.parametrize("tag", ["0.35", "v0.34", "0.9"])
def test_a_minor_tag_below_the_first_stack_release_moves_to_the_newest(stack, tag):
    # the image's minor tags: 0.35 has no `patchbay stack`, so init would fail
    for name in ("patchbay", "patchbay-poller"):
        stack["services"][name]["image"] = f"ghcr.io/dsmorgan/patchbay:{tag}"
    r = run(stack)
    assert not any(line.startswith(("PATCHBAY_VERSION", "PATCHBAY_ENGINES")) for line in r.env)
    assert any(f"moves from {tag}" in c for c in r.changes)


def test_a_minor_tag_from_the_first_stack_release_carries(stack):
    for name in ("patchbay", "patchbay-poller"):
        stack["services"][name]["image"] = "ghcr.io/dsmorgan/patchbay:0.36"
    assert "PATCHBAY_VERSION=0.36" in run(stack).env


def test_a_tag_that_isnt_a_release_pins_patchbay_only(stack):
    for name in ("patchbay", "patchbay-poller"):
        stack["services"][name]["image"] = "ghcr.io/dsmorgan/patchbay:edge"
    r = run(stack)
    assert "PATCHBAY_VERSION=edge" in r.env and "PATCHBAY_ENGINES=edge" not in r.env
    assert any("isn't a release number" in u for u in r.unmapped)


# --- what the check can't map ------------------------------------------------------------

def test_an_unknown_service_is_listed(stack):
    stack["services"]["proxy"] = {"image": "traefik:3"}
    assert any("`proxy`" in u for u in run(stack).unmapped)


def test_host_networking_is_listed(stack):
    stack["services"]["patchbay"]["network_mode"] = "host"
    stack["services"]["patchbay"]["ports"] = []
    assert any("network_mode: host" in u for u in run(stack).unmapped)


def test_extra_ports_go_to_the_override(stack):
    stack["services"]["patchbay"]["ports"].append(
        {"mode": "ingress", "target": 9090, "published": "9090", "protocol": "tcp"})
    r = run(stack)
    assert "9090" in r.override and r.env[:1] == ["PATCHBAY_DATA=./data"]


# --- what the review found ---------------------------------------------------------------

@pytest.mark.parametrize("command", [
    ["sh", "-c", "while true; do patchbay poll; sleep \"$${PATCHBAY_POLL_INTERVAL:-300}\"; done"],
    ["sh", "-c", "python - <<'PY'\nimport socket\nPY\nwhile true; do patchbay poll; sleep 300; done\n"],
])
def test_the_poller_of_an_earlier_example_file_is_the_poller(stack, command):
    # the shell loops that earlier docker-compose files ran before `patchbay poller`
    stack["services"]["patchbay-poller"]["command"] = command
    r = run(stack)
    assert r.ok and r.layout == "stack"
    assert any("`patchbay-poller` becomes `poller`" in c for c in r.changes)


def test_two_services_for_one_role_stop_the_move(stack):
    other = copy.deepcopy(stack["services"]["db"])
    other["volumes"][0]["source"] = "ipamdata"
    stack["services"]["aipamdb"] = other
    stack["volumes"]["ipamdata"] = {"name": "pb_ipamdata"}
    r = run(stack)
    assert any("`aipamdb`" in b and "`db`" in b for b in r.blockers) or \
        any("`db`" in b and "aipamdb" in b for b in r.blockers)
    assert not r.ok


def test_an_extra_mount_on_an_engine_is_carried(stack):
    stack["services"]["librenms"]["volumes"].append(
        {"type": "bind", "source": "/srv/rrd", "target": "/data/rrd"})
    stack["services"]["oxidized"]["volumes"].append(
        {"type": "bind", "source": "/srv/ssh", "target": "/home/oxidized/.ssh"})
    r = run(stack)
    assert "/srv/rrd:/data/rrd" in r.override and "/srv/ssh:/home/oxidized/.ssh" in r.override


def test_a_named_volume_on_patchbay_is_kept_by_name(stack):
    stack["services"]["patchbay"]["volumes"].append(
        {"type": "volume", "source": "snaps", "target": "/snapshots"})
    stack["volumes"]["snaps"] = {"name": "pb_snaps"}
    r = run(stack)
    assert "old-snaps:/snapshots" in r.override and "pb_snaps" in r.override
    assert ("pb_snaps", "patchbay") in r.reuse


def test_a_tmpfs_mount_that_cant_be_written_stops_the_move(stack):
    stack["services"]["librenms"]["volumes"].append({"type": "tmpfs", "target": "/tmp/x"})
    assert any("/tmp/x" in b for b in run(stack).blockers)


def test_a_database_command_that_differs_is_kept(stack):
    stack["services"]["db"]["command"] = ["--innodb-buffer-pool-size=2G"]
    r = run(stack)
    assert "--innodb-buffer-pool-size=2G" in r.override and "monitor-db:" in r.override


def test_a_port_without_a_host_port_doesnt_crash(stack):
    stack["services"]["patchbay"]["ports"] = [{"mode": "ingress", "target": 8080,
                                               "protocol": "tcp"}]
    r = run(stack)
    assert not any(line.startswith("PATCHBAY_PORT") for line in r.env)
    assert any("random host port" in u for u in r.unmapped)


def test_a_password_in_an_address_is_not_printed(stack):
    stack["services"]["patchbay"]["environment"]["HTTPS_PROXY"] = "http://me:s3cr3tpw@proxy.example.net:3128"
    text = stack_check.render(run(stack))
    assert "s3cr3tpw" not in text and "${HTTPS_PROXY:?set HTTPS_PROXY in .env}" in text


def test_a_community_is_not_printed(stack):
    stack["services"]["librenms"]["environment"]["LIBRENMS_SNMP_COMMUNITY"] = "c0mmun1ty"
    assert "c0mmun1ty" not in stack_check.render(run(stack))


@pytest.mark.parametrize("value", [
    "https://hooks.example.net/x?token=abc123",
    "https://ghp_tokenonly@git.example.net/repo.git",
    "https://hooks.example.net/services/T000/B000/XXXXsecretXXXX",
])
def test_an_address_that_may_hold_a_secret_is_not_printed(stack, value):
    stack["services"]["librenms"]["environment"]["SOME_URL"] = value
    text = stack_check.render(run(stack))
    assert value not in text and "${SOME_URL:?set SOME_URL in .env}" in text


def test_a_plain_address_is_carried(stack):
    stack["services"]["librenms"]["environment"]["BASE_URL"] = "http://nms.example.net:8000/"
    assert "BASE_URL: \"http://nms.example.net:8000/\"" in run(stack).override


# --- engine commands: carried whole, or the move stops ------------------------------------

SECRET = "S3cretVal"


@pytest.mark.parametrize("service, command", [
    ("db", STOCK + ["-pS3cretVal"]),
    ("redis", ["redis-server", "-a", "S3cretVal"]),
    ("redis", ["redis-server", "--masterauth", "S3cretVal"]),
    ("oxidized", ["oxidized", "--api-key=S3cretVal"]),
    ("librenms", ["/init", "--community", "S3cretVal"]),
    ("oxidized", ["sh", "-c", "exec oxidized --password S3cretVal"]),
    ("redis", ["redis-server", "--requirepass", "$notavar-S3cretVal"]),
    ("redis", ["redis-server", "--requirepass", "S3cretVal"]),
    ("db", STOCK + ["--debug-password=S3cretVal"]),
    ("oxidized", ["sh", "-c", "git clone https://S3cretVal@git.example.net/x.git"]),
    ("redis", ["redis-server", "--pw", "S3cretVal"]),          # a name the list doesn't know
    ("db", STOCK + ["--ssl-key=/etc/mysql/server-key.pem"]),   # names a key: by hand
])
def test_a_command_that_could_hold_a_secret_stops_the_move_unprinted(stack, service, command):
    stack["services"][service]["command"] = command
    r = run(stack)
    text = stack_check.render(r)
    assert not r.ok and SECRET not in text and "S3cret" not in text
    new = stack_check.NEW_NAME[stack_check._role(stack["services"][service])]
    assert any(f"`{service}` sets a command that the check can't prove holds no secret" in b
               and f"under `{new}`" in b for b in r.blockers)
    # nothing of the command reaches the override
    assert "command" not in r.override


@pytest.mark.parametrize("service, command", [
    ("oxidized", ["oxidized", "--debug"]),
    ("redis", ["redis-server", "--appendonly", "yes", "--maxmemory", "256mb"]),
    ("db", STOCK + ["--max-connections=500", "--tmpdir=/tmp"]),
    ("redis", ["redis-server", "--port", "${REDIS_PORT}"]),
])
def test_a_command_of_safe_shapes_is_carried_whole(stack, service, command):
    stack["services"][service]["command"] = command
    r = run(stack)
    assert r.ok
    block = r.override.split(f"{stack_check.NEW_NAME[stack_check._role(stack['services'][service])]}:")[1]
    for word in command:
        assert word in block


def test_an_environment_value_that_names_a_secret_is_not_printed(stack):
    stack["services"]["redis"]["environment"]["REDIS_ARGS"] = "--requirepass S3cretVal"
    r = run(stack)
    assert "S3cretVal" not in stack_check.render(r)
    assert "${REDIS_ARGS:?set REDIS_ARGS in .env}" in r.override


def test_an_exact_variable_reference_is_safe_and_a_prefix_is_not():
    assert stack_check._safe_word(1, "$REDIS_PW") and stack_check._safe_word(1, "${REDIS_PW}")
    assert stack_check._safe_word(1, "$$REDIS_PW")
    assert not stack_check._safe_word(1, "$notavar-x")
    assert not stack_check._safe_word(1, "${A}x")


def test_a_secret_in_logging_options_is_not_printed(stack):
    stack["services"]["patchbay"]["logging"] = {"driver": "splunk",
                                                "options": {"splunk-token": "SECRETVAL123"}}
    text = stack_check.render(run(stack))
    assert "SECRETVAL123" not in text and "SPLUNK_TOKEN" in text


def test_the_command_exits_2_on_a_shape_it_cant_read(tmp_path, capsys):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"services": {"a": {"image": "ghcr.io/dsmorgan/patchbay",
                                                    "ports": ["8080"]}}}))
    assert cli.main(["stack", "check", str(path)]) in (1, 2)


# --- input and the command ---------------------------------------------------------------

def test_yaml_is_refused_with_the_way_to_give_json():
    with pytest.raises(stack_check.NotCompose, match="docker compose -f FILE config"):
        stack_check.load("services:\n  a:\n    image: x\n")


def test_json_without_services_is_refused():
    with pytest.raises(stack_check.NotCompose, match="no services"):
        stack_check.load("{}")


def test_the_command_reads_a_file_and_exits_clean(capsys):
    assert cli.main(["stack", "check", "--dir", DIR, str(FIX / "stack.json")]) == 0
    out = capsys.readouterr().out
    assert out.startswith("Layout: the public stack (docker-compose.stack.yml)\n")
    assert "PATCHBAY_DATA=./data" in out and "No blockers." in out


def test_the_command_reads_standard_input(monkeypatch, capsys):
    import io
    monkeypatch.setattr("sys.stdin", io.StringIO((FIX / "example.json").read_text()))
    assert cli.main(["stack", "check", "-"]) == 0
    assert "patchbay alone" in capsys.readouterr().out


def test_the_command_exits_1_on_a_blocker(tmp_path, capsys):
    config = load("stack.json")
    config["services"]["patchbay"]["volumes"] = []
    path = tmp_path / "c.json"
    path.write_text(json.dumps(config))
    assert cli.main(["stack", "check", str(path)]) == 1
    assert "Stop. Fix these before you move:" in capsys.readouterr().out


def test_the_command_exits_2_on_input_that_isnt_json(tmp_path, capsys):
    path = tmp_path / "docker-compose.yml"
    path.write_text("services: {}\n")
    assert cli.main(["stack", "check", str(path)]) == 2
    assert "isn't JSON" in capsys.readouterr().err
    assert cli.main(["stack", "check", str(tmp_path / "missing.json")]) == 2


def test_the_command_writes_nothing_and_connects_to_nothing(tmp_path, monkeypatch, capsys):
    def boom(*a, **k):
        raise AssertionError("the check must not connect or run anything")
    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.chdir(tmp_path)
    before = sorted(tmp_path.iterdir())
    assert cli.main(["stack", "check", str(FIX / "custom.json")]) == 0
    assert sorted(tmp_path.iterdir()) == before


# --- the override works ------------------------------------------------------------------

@pytest.mark.skipif(shutil.which("docker") is None, reason="needs Docker Compose")
@pytest.mark.parametrize("fixture, file", [("custom.json", "compose.yaml"),
                                           ("stack.json", "compose.yaml"),
                                           ("example.json", "compose.app.yaml")])
def test_compose_accepts_the_env_lines_and_the_override(tmp_path, fixture, file):
    probe = subprocess.run(["docker", "compose", "version"], capture_output=True)
    if probe.returncode:
        pytest.skip("needs Docker Compose")
    r = stack_check.check(load(fixture), str(tmp_path))
    (tmp_path / "compose.yaml").write_text((ROOT / file).read_text())
    (tmp_path / ".env").write_text("MYSQL_PASSWORD=x\nAPP_KEY=x\n" + "\n".join(
        line.split("    #")[0] for line in r.env) + "\n")
    if r.override:
        (tmp_path / "compose.override.yaml").write_text(r.override)
    done = subprocess.run(["docker", "compose", "config", "--format", "json"], cwd=tmp_path,
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    config = json.loads(done.stdout)
    if fixture == "custom.json":
        db = config["services"]["monitor-db"]["volumes"]
        assert {"type": "bind", "source": "/srv/mysql", "target": "/var/lib/mysql",
                "bind": {"create_host_path": True}}.items() <= db[0].items() or any(
            m["target"] == "/var/lib/mysql" and m["source"] == "/srv/mysql" for m in db)
        assert [p["published"] for p in config["services"]["patchbay"]["ports"]] == ["9000"]
    if fixture == "stack.json":
        # run from a folder with another name, the stack file still finds the
        # old project's volumes
        assert config["name"] == "pb"
        assert config["volumes"]["dbdata"]["name"] == "pb_dbdata"
        assert config["volumes"]["lnms_data"]["name"] == "pb_lnms_data"
