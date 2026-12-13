"""The stack file (#337): the generator and its two outputs, the layout that
ADR-0006's amendment freezes, the init service's password, and what Ops says
about the file's revision.

The layout tests read `docker compose config --format json`, which is Compose's
own reading of each file with no .env, and skip where Compose isn't installed
(CI has it)."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from patchbay import __version__, cli, db as pdb, stack
from patchbay.config import load_settings

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "stack" / "compose.template.yaml"
FULL, APP = ROOT / "compose.yaml", ROOT / "compose.app.yaml"

_spec = importlib.util.spec_from_file_location("stack_file", ROOT / "scripts" / "stack_file.py")
gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen)

# ADR-0006, amendment: the keys of the optional .env
ENV_KEYS = {"PATCHBAY_VERSION", "PATCHBAY_ENGINES", "PATCHBAY_PORT", "PATCHBAY_BIND",
            "PATCHBAY_DATA", "PATCHBAY_CONFIGS", "PATCHBAY_SHARE", "TZ"}
PATCHBAY_IMAGE = "ghcr.io/dsmorgan/patchbay"
ENGINES = ("monitor", "monitor-poller", "monitor-db", "monitor-cache", "config-backup")


# --- the generator -----------------------------------------------------------------------

@pytest.mark.parametrize("variant, path", [("full", FULL), ("app", APP)])
def test_the_committed_files_are_what_the_template_makes(variant, path):
    assert path.read_text() == gen.render(variant, TEMPLATE.read_text()), (
        "run: PYTHONPATH=src python scripts/stack_file.py")


def test_check_passes_on_the_committed_files():
    assert gen.main(["--check"]) == 0


def test_check_fails_and_names_a_stale_file(monkeypatch, tmp_path, capsys):
    stale = tmp_path / "compose.yaml"
    stale.write_text("services: {}\n")
    monkeypatch.setitem(gen.OUTPUTS, "full", stale)
    assert gen.main(["--check"]) == 1
    assert "compose.yaml" in capsys.readouterr().err
    assert stale.read_text() == "services: {}\n"        # --check changes nothing


def test_the_default_tag_is_latest_before_1_0_then_the_major():
    assert gen.default_tag("0.36.0") == "latest"
    assert gen.default_tag("1.0.0") == "1"
    assert gen.default_tag("2.4.1") == "2"
    assert f":${{PATCHBAY_VERSION:-{gen.default_tag(__version__)}}}" in FULL.read_text()


def test_blocks_go_to_their_file_and_markers_to_neither():
    template = "a: 1\n#@ full\nb: 2\n#@ end\n  #@ app\nc: @REVISION@\n#@ end\nd: @TAG@\n"
    assert gen.render("full", template, "0.1.0", 7) == "a: 1\nb: 2\nd: latest\n"
    assert gen.render("app", template, "3.1.0", 7) == "a: 1\nc: 7\nd: 3\n"


@pytest.mark.parametrize("template", [
    "#@ full\na: 1\n",                  # no end
    "#@ end\n",                         # end without a block
    "#@ full\n#@ app\n#@ end\n",        # nested
    "#@ other\n#@ end\n",               # unknown marker
    "a: @NOPE@\n",                      # unknown placeholder
])
def test_a_malformed_template_is_refused(template):
    with pytest.raises(ValueError):
        gen.render("full", template)


# --- what the template may use -----------------------------------------------------------

def _variables(text: str) -> set[str]:
    return set(re.findall(r"\$\{([A-Z_][A-Z0-9_]*)", text))


def test_the_files_read_only_the_env_keys_of_the_layout():
    # MYSQL_PASSWORD is no key of the layout: the init service adopts an
    # existing install's, once
    assert _variables(FULL.read_text()) == ENV_KEYS | {"MYSQL_PASSWORD"}
    assert _variables(APP.read_text()) == ENV_KEYS - {"PATCHBAY_ENGINES", "PATCHBAY_CONFIGS"}


@pytest.mark.parametrize("feature", [
    r"start_interval",              # Engine 25
    r"!reset", r"!override",        # Compose 2.24.4
    r"env_file",                    # required: false is Compose 2.24
    r"^configs:", r"content:",      # inline configs content is Compose 2.23.1
    r"^include:", r"subpath", r"^name:",
])
def test_the_files_keep_to_the_compose_2_20_baseline(feature):
    for path in (FULL, APP):
        body = "\n".join(line.split("#", 1)[0] for line in path.read_text().splitlines())
        assert not re.search(feature, body, re.M), f"{path.name} uses {feature}"


@pytest.mark.parametrize("name", ["PATCHBAY_AUTH", "PATCHBAY_PASSWORD_HASH", "PATCHBAY_PASSWORD",
                                  "PATCHBAY_DB", "PATCHBAY_ENV"])
def test_the_files_leave_sign_in_and_paths_to_the_image(name):
    # #335: any of the first three turns setup off; the paths stay the image's,
    # the same for every service
    for path in (FULL, APP):
        assert f"{name}:" not in path.read_text() and f"{name}=" not in path.read_text()


# --- the layout, as Compose reads it -----------------------------------------------------

def _compose_json(path: Path, tmp_path: Path) -> dict:
    if not shutil.which("docker"):
        pytest.skip("docker isn't installed")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    shutil.copy(path, scratch / "compose.yaml")
    env = {k: v for k, v in os.environ.items()
           if k in ("PATH", "HOME", "DOCKER_CONFIG", "DOCKER_HOST", "XDG_RUNTIME_DIR")}
    try:
        out = subprocess.run(["docker", "compose", "config", "--format", "json"], cwd=scratch,
                             env=env, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        pytest.skip(f"docker compose didn't run: {e}")
    if out.returncode != 0 and "is not a docker command" in out.stderr:
        pytest.skip("docker compose isn't installed")
    assert out.returncode == 0, out.stderr
    assert "WARN" not in out.stderr, out.stderr
    return json.loads(out.stdout)


@pytest.fixture(scope="module")
def full(tmp_path_factory):
    return _compose_json(FULL, tmp_path_factory.mktemp("full"))


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    return _compose_json(APP, tmp_path_factory.mktemp("app"))


def _mounts(service: dict) -> dict[str, tuple[str, bool]]:
    """target -> (source, read-only)"""
    return {v["target"]: (v.get("source", ""), bool(v.get("read_only")))
            for v in service.get("volumes", [])}


def test_the_services_have_their_role_names(full, app):
    assert set(full["services"]) == {"patchbay", "poller", "init", *ENGINES}
    assert set(app["services"]) == {"patchbay", "poller"}


@pytest.mark.parametrize("which", ["full", "app"])
def test_only_patchbay_publishes_a_port(which, request):
    services = request.getfixturevalue(which)["services"]
    assert [n for n, s in services.items() if s.get("ports")] == ["patchbay"]
    (port,) = services["patchbay"]["ports"]
    assert (port["target"], str(port["published"]), port["host_ip"]) == (8080, "8113", "0.0.0.0")


@pytest.mark.parametrize("which", ["full", "app"])
def test_every_patchbay_service_names_the_revision_and_drops_privileges(which, request):
    services = request.getfixturevalue(which)["services"]
    mine = {n: s for n, s in services.items() if s["image"].startswith(PATCHBAY_IMAGE + ":")}
    assert {"patchbay", "poller"} <= set(mine)
    for name, s in mine.items():
        assert s["environment"]["PATCHBAY_STACK"] == str(stack.REVISION), name
        assert s["cap_drop"] == ["ALL"], name
        assert "no-new-privileges:true" in s["security_opt"], name
        assert s["environment"]["TZ"] == "UTC", name


def test_patchbay_joins_the_config_backup_engines_group(full, app):
    """The engine gives the configs volume back to 30000:30000 (mode 770) at
    every start, so the group is how patchbay reaches it in phase 4."""
    for name in ("patchbay", "poller"):
        assert full["services"][name]["group_add"] == ["30000"], name
        assert "group_add" not in app["services"][name], name
    assert "group_add" not in full["services"]["init"]


def test_the_images_share_one_default_tag(full):
    tag = gen.default_tag(__version__)
    s = full["services"]
    assert s["patchbay"]["image"] == s["poller"]["image"] == s["init"]["image"] == \
        f"{PATCHBAY_IMAGE}:{tag}"
    assert s["monitor"]["image"] == s["monitor-poller"]["image"] == \
        f"{PATCHBAY_IMAGE}-monitor:{tag}"
    assert s["config-backup"]["image"] == f"{PATCHBAY_IMAGE}-config-backup:{tag}"


def test_the_engines_storage_has_no_route_in_or_out(full):
    assert full["networks"]["engines"]["internal"] is True
    for name in ("monitor-db", "monitor-cache"):
        assert set(full["services"][name]["networks"]) == {"engines"}, name
    assert full["services"]["init"]["network_mode"] == "none"
    for name in ("patchbay", "poller", "config-backup"):
        assert set(full["services"][name].get("networks", {"default": None})) == {"default"}


def test_aliases_keep_the_old_names_resolving(full):
    s = full["services"]
    assert s["monitor"]["networks"]["default"]["aliases"] == ["librenms"]
    assert s["config-backup"]["networks"]["default"]["aliases"] == ["oxidized"]


def test_volumes_are_named_and_each_has_its_writers(full):
    assert set(full["volumes"]) == {"data", "share", "requests", "link", "configs",
                                    "engine-secrets", "dbdata", "lnms_data"}
    m = {name: _mounts(s) for name, s in full["services"].items()}
    for name in ("patchbay", "poller"):
        assert m[name]["/data"] == ("data", False)
        assert m[name]["/share"] == ("share", False)
        assert m[name]["/run/patchbay/requests"] == ("requests", False)    # #353: patchbay writes
        assert m[name]["/run/patchbay/link"] == ("link", True)             # the engine writes
        assert m[name]["/run/patchbay/configs"] == ("configs", False)
    assert m["monitor"]["/run/patchbay/requests"] == ("requests", True)
    assert "/run/patchbay/requests" not in m["monitor-poller"]
    assert m["monitor"]["/run/patchbay/link"] == ("link", False)
    assert m["monitor-poller"]["/run/patchbay/link"] == ("link", False)
    # engine-secrets: only the database, the monitoring engine, and init
    secrets_in = {n: mounts["/run/patchbay/engine"] for n, mounts in m.items()
                  if "/run/patchbay/engine" in mounts}
    assert secrets_in == {"init": ("engine-secrets", False),
                          "monitor": ("engine-secrets", False),
                          "monitor-poller": ("engine-secrets", True),
                          "monitor-db": ("engine-secrets", True)}
    assert m["config-backup"]["/home/oxidized/.config/oxidized"] == ("configs", False)
    assert m["monitor-db"]["/var/lib/mysql"] == ("dbdata", False)
    assert m["monitor"]["/data"] == m["monitor-poller"]["/data"] == ("lnms_data", False)
    assert set(m["init"]) == {"/run/patchbay/engine"}                      # and a tmpfs


def test_the_engines_read_the_password_that_init_writes(full):
    path = f"{stack.SECRETS_DIR}/{stack.DB_PASSWORD}"
    s = full["services"]
    assert s["monitor-db"]["environment"]["MARIADB_PASSWORD_FILE"] == path
    for name in ("monitor", "monitor-poller"):
        env = s[name]["environment"]
        assert env["DB_PASSWORD_FILE"] == path and "DB_PASSWORD" not in env
    assert s["monitor-db"]["depends_on"]["init"]["condition"] == "service_completed_successfully"
    assert s["init"]["entrypoint"] == ["patchbay", "stack", "init"]
    assert s["init"]["environment"]["MYSQL_PASSWORD"] == ""        # unset: init makes one


def test_the_app_file_has_only_data_and_share(app):
    assert set(app["volumes"]) == {"data", "share"}
    for name in ("patchbay", "poller"):
        assert set(_mounts(app["services"][name])) == {"/data", "/share"}


def test_a_path_in_the_env_file_makes_a_bind_mount(tmp_path):
    if not shutil.which("docker"):
        pytest.skip("docker isn't installed")
    shutil.copy(FULL, tmp_path / "compose.yaml")
    (tmp_path / ".env").write_text("PATCHBAY_DATA=./data\nPATCHBAY_CONFIGS=./oxidized\n"
                                   "PATCHBAY_VERSION=0.36.0\nPATCHBAY_BIND=127.0.0.1\n")
    out = subprocess.run(["docker", "compose", "config", "--format", "json"], cwd=tmp_path,
                         env={"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "")},
                         capture_output=True, text=True, timeout=60)
    if out.returncode != 0 and "is not a docker command" in out.stderr:
        pytest.skip("docker compose isn't installed")
    s = json.loads(out.stdout)["services"]
    data = next(v for v in s["patchbay"]["volumes"] if v["target"] == "/data")
    assert data["type"] == "bind" and data["source"] == str((tmp_path / "data").resolve())
    oxi = next(v for v in s["config-backup"]["volumes"]
               if v["target"] == "/home/oxidized/.config/oxidized")
    assert oxi["type"] == "bind"
    assert s["patchbay"]["image"] == f"{PATCHBAY_IMAGE}:0.36.0"
    assert s["monitor"]["image"].endswith(":" + gen.default_tag(__version__))   # engines apart
    assert s["patchbay"]["ports"][0]["host_ip"] == "127.0.0.1"


# --- the image ---------------------------------------------------------------------------

def test_the_image_owns_the_mount_points_that_patchbay_writes():
    """A new named volume takes the owner of the image's directory: without
    these, the quick start would need a chown."""
    text = (ROOT / "Dockerfile").read_text()
    for path, mode in (("/data", 700), ("/run/patchbay/requests", 700),
                       ("/run/patchbay/engine", 700), ("/share", 755)):   # a sync client reads it
        assert re.search(rf"mkdir -m {mode} [^\n]*{re.escape(path)}( |$)", text, re.M), path
        assert re.search(rf"chown patchbay:patchbay [^\n]*{re.escape(path)}( |$)", text, re.M), path
    assert "mkdir -m 755 /run/patchbay " in text
    for path in ("/run/patchbay/link", "/run/patchbay/configs"):    # the engines write these
        assert path not in text


def test_the_release_attaches_both_files():
    text = (ROOT / ".github" / "workflows" / "release.yml").read_text()
    assert "gh release upload \"$TAG\" compose.yaml compose.app.yaml" in text
    assert "scripts/stack_file.py --check" in text


# --- the revision ------------------------------------------------------------------------

@pytest.mark.parametrize("value, expected", [
    (None, None), ("", None), ("  ", None), ("1", 1), (" 2 ", 2), ("x", "x"), ("1.0", "1.0"),
    ("9999999", "9999999")])
def test_the_revision_comes_from_the_variable(value, expected):
    assert stack.revision({} if value is None else {"PATCHBAY_STACK": value}) == expected


def test_view_says_when_the_file_is_behind(monkeypatch):
    monkeypatch.setattr(stack, "REVISION", 3)
    v = stack.view({"PATCHBAY_STACK": "2"})
    assert v["behind"] and not v["newer"] and not v["unknown"]
    # the running release's file: the latest release's could name the next major
    assert v["commands"].splitlines() == [
        f"curl -fsSLO https://github.com/dsmorgan/patchbay/releases/download/v{__version__}"
        "/compose.yaml",
        "docker compose up -d"]
    assert v["commands_app"].splitlines()[0] == (
        f"curl -fsSL -o compose.yaml https://github.com/dsmorgan/patchbay/releases/download/"
        f"v{__version__}/compose.app.yaml")
    assert not stack.view({"PATCHBAY_STACK": "3"})["behind"]
    assert stack.view({"PATCHBAY_STACK": "4"})["newer"]
    assert stack.view({"PATCHBAY_STACK": "x"})["unknown"]
    assert stack.view({}) is None


def test_the_stop_command_names_the_poller_of_the_file_in_use():
    assert stack.stop_command({"PATCHBAY_STACK": "1"}) == "docker compose stop patchbay poller"
    assert stack.stop_command({}) == "docker compose stop patchbay patchbay-poller"


@pytest.fixture
def settings(clean_env, tmp_path):
    with pdb.connect(str(tmp_path / "test.db")) as c:
        pdb.init(c)
    return load_settings()


def _ops() -> str:
    import patchbay.web as web
    return " ".join(TestClient(web.app).get("/ops").text.split())


def test_ops_shows_the_commands_when_the_file_is_behind(settings, clean_env, monkeypatch):
    clean_env.setenv("PATCHBAY_STACK", "1")
    monkeypatch.setattr(stack, "REVISION", 2)
    page = _ops()
    assert "Your stack file is behind." in page
    assert "It is revision <span class=\"mono\">1</span>" in page
    assert stack.refresh()[0] in page and stack.refresh(app=True)[0] in page
    assert "docker compose up -d" in page


def test_ops_names_a_current_file_quietly(settings, clean_env):
    clean_env.setenv("PATCHBAY_STACK", str(stack.REVISION))
    page = _ops()
    assert "the one this release ships" in page and "is behind" not in page


def test_ops_accepts_a_later_revision(settings, clean_env):
    clean_env.setenv("PATCHBAY_STACK", str(stack.REVISION + 1))
    page = _ops()
    assert "later than revision" in page and "is behind" not in page


def test_ops_says_nothing_without_the_stack_file(settings):
    assert 'id="stack-file"' not in _ops()


# --- the init service --------------------------------------------------------------------

def _password(directory: Path) -> str:
    return (directory / stack.DB_PASSWORD).read_text()


def test_init_makes_a_password_once(tmp_path):
    said = stack.init(str(tmp_path), None)
    first = _password(tmp_path)
    assert re.fullmatch(r"[0-9a-f]{32}", first)
    assert stat.S_IMODE(os.stat(tmp_path / stack.DB_PASSWORD).st_mode) == 0o600
    assert first not in said and "new password" in said
    assert "kept" in stack.init(str(tmp_path), None)
    assert _password(tmp_path) == first
    assert os.listdir(tmp_path) == [stack.DB_PASSWORD]


def test_init_adopts_an_existing_installs_password(tmp_path):
    said = stack.init(str(tmp_path), "s3cret value!")
    assert _password(tmp_path) == "s3cret value!" and "s3cret" not in said
    assert "adopted MYSQL_PASSWORD" in said


def test_init_keeps_the_adopted_password_and_says_a_different_one_is_ignored(tmp_path):
    stack.init(str(tmp_path), "first")
    said = stack.init(str(tmp_path), "second")
    assert _password(tmp_path) == "first"
    assert "ignored" in said and "second" not in said and "first" not in said
    assert "ignored" not in stack.init(str(tmp_path), "first")


@pytest.mark.parametrize("adopt", [None, "", "   "])
def test_an_empty_mysql_password_is_no_password(tmp_path, adopt):
    stack.init(str(tmp_path), adopt)
    assert re.fullmatch(r"[0-9a-f]{32}", _password(tmp_path))


def test_init_replaces_an_empty_file_and_a_leftover_temporary_one(tmp_path):
    (tmp_path / stack.DB_PASSWORD).write_text("")
    (tmp_path / f"{stack.DB_PASSWORD}.tmp").write_text("half")
    stack.init(str(tmp_path), "pw")
    assert _password(tmp_path) == "pw"
    assert sorted(os.listdir(tmp_path)) == [stack.DB_PASSWORD]


def test_the_command_says_what_it_did(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(stack, "SECRETS_DIR", str(tmp_path))
    monkeypatch.setenv("MYSQL_PASSWORD", "from-env")
    assert cli.main(["stack", "init"]) == 0
    out = capsys.readouterr().out
    assert "adopted MYSQL_PASSWORD" in out and "from-env" not in out
    assert _password(tmp_path) == "from-env"


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes anywhere")
def test_the_command_explains_a_volume_it_cant_write(tmp_path, monkeypatch, capsys):
    locked = tmp_path / "engine"
    locked.mkdir(mode=0o500)
    monkeypatch.setattr(stack, "SECRETS_DIR", str(locked))
    monkeypatch.delenv("MYSQL_PASSWORD", raising=False)
    try:
        assert cli.main(["stack", "init"]) == 1
    finally:
        locked.chmod(0o700)
    err = capsys.readouterr().err
    assert "can't write" in err and "engine-secrets volume" in err
